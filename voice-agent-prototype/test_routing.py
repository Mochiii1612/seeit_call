"""Routing by the dialled number (ROUTING=db, voice_agent/routing.py): the number's live employee
answers; EMPLOYEE answers whenever Postgres is slow, down or has nothing live for it; answers
are cached. Needs the laptop's Postgres (dev/compose.yaml); makes and drops its own database.
Fakes for the phone line (call_fakes.py): no network, no API key, no real call.

    python test_routing.py
"""

import asyncio
import os
import socket
import sys
import tempfile
import time
from pathlib import Path

from call_fakes import FakeLLM, phone_call  # noqa: E402  (sets fake keys first)

import psycopg  # noqa: E402

import exotel_app  # noqa: E402
from dashboard import import_employee  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from test_employee_import import example_employee  # noqa: E402
from voice_agent.config import load_settings  # noqa: E402
from voice_agent.employee import load_employee  # noqa: E402
from voice_agent.routing import Router  # noqa: E402

NUMBER = "+918000000001"
failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:300]}" if detail != "" and not ok else ""))


def closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


async def main_async(urls, ids, settings, trana) -> None:
    def router(url=urls.agent, **kw):
        return Router(url, fallback=trana, fallback_prompt=b"TRANA", settings=settings, clip=exotel_app.recorded_clip, **kw)

    print("the dialled number's employee")
    r = router()
    picked = await r.pick(NUMBER)
    check("its live version answers, with its own greeting clip", picked.from_database
          and picked.employee.business == "Example Solar" and picked.prompt != b"TRANA", picked.how)
    check("and the route names its workspace, number, employee and version",
          (picked.route.workspace_id, picked.route.phone_number_id, picked.route.employee_id, picked.route.version_id)
          == (ids["workspace_id"], ids["phone_number_id"], ids["employee_id"], ids["version_id"]))
    started = time.perf_counter()
    again = await r.pick("08000000001")  # the same number, as a provider may write it
    took = (time.perf_counter() - started) * 1000
    check(f"the next call to it is answered from the cache ({took:.2f} ms), however the number is written",
          again is picked and r.lookups == 1, r.lookups)
    quick = router(cache_s=0.05)
    await quick.pick(NUMBER)
    await asyncio.sleep(0.1)
    await quick.pick(NUMBER)
    check("after CACHE_S it asks Postgres again (an edit reaches calls within a minute)", quick.lookups == 2)

    print("\nEMPLOYEE answers instead")
    unknown = await router().pick("+918000009999")
    check("a number Postgres does not know", not unknown.from_database and unknown.employee is trana
          and unknown.prompt == b"TRANA" and unknown.how == "number not in Postgres", unknown.how)
    blank = await router().pick("")
    check("no dialled number at all", not blank.from_database and blank.how == "no dialled number", blank.how)
    no_clip = await Router(urls.agent, fallback=trana, fallback_prompt=b"TRANA", settings=settings,
                           clip=lambda path: None).pick(NUMBER)
    check("its greeting is not recorded (never synthesized during a call)",
          not no_clip.from_database and "greeting" in no_clip.how and no_clip.route is not None, no_clip.how)
    with psycopg.connect(urls.admin) as conn:
        conn.execute("UPDATE employees SET status = 'paused' WHERE id = %s", (ids["employee_id"],))
    paused = await router().pick(NUMBER)
    check("its employee is paused; the call is still the workspace's (for the record)",
          not paused.from_database and paused.how == "employee not live"
          and paused.route.workspace_id == ids["workspace_id"], paused.how)
    with psycopg.connect(urls.admin) as conn:
        conn.execute("UPDATE employees SET status = 'live' WHERE id = %s", (ids["employee_id"],))
        conn.execute("UPDATE workspaces SET status = 'paused' WHERE id = %s", (ids["workspace_id"],))
    closed = await router().pick(NUMBER)
    check("its workspace is paused", not closed.from_database, closed.how)
    with psycopg.connect(urls.admin) as conn:
        conn.execute("UPDATE workspaces SET status = 'active' WHERE id = %s", (ids["workspace_id"],))

    down = router(url=f"postgresql://callvilo_agent@127.0.0.1:{closed_port()}/none")
    started = time.perf_counter()
    first = await down.pick(NUMBER)
    took = time.perf_counter() - started
    check(f"Postgres is down: at once ({took * 1000:.0f} ms)", not first.from_database and took < 1.0, first.how)
    started = time.perf_counter()
    await down.pick(NUMBER)
    check("and while it stays down, calls do not each try again (FAILED_CACHE_S)",
          down.lookups == 1 and time.perf_counter() - started < 0.01, down.lookups)

    hang = await asyncio.start_server(lambda rd, wr: asyncio.sleep(3600), "127.0.0.1", 0)
    slow = router(url=f"postgresql://callvilo_agent@127.0.0.1:{hang.sockets[0].getsockname()[1]}/none", timeout_s=0.3)
    started = time.perf_counter()
    late = await slow.pick(NUMBER)
    took = time.perf_counter() - started
    check(f"Postgres accepts but never answers: EMPLOYEE after the time limit ({took:.2f} s)",
          not late.from_database and late.how == "Postgres timed out" and 0.25 < took < 0.6, (late.how, took))
    hang.close()

    print("\nat the start of a call")
    call, wire = phone_call(FakeLLM(), employee=trana)
    call.router = router()
    await call.pick_employee(NUMBER)
    check("the call takes the routed employee, its greeting, languages and locality rule",
          call.routed and call.employee.business == "Example Solar" and call._prompt_24k != b""
          and call.languages.supported == call.employee.languages
          and call.location.private == (not call.employee.keeps_locality), call.employee.id)
    call2, _ = phone_call(FakeLLM(), employee=trana)
    call2.router = down
    await call2.pick_employee(NUMBER)
    check("with Postgres down the call is Trana's, exactly as with routing off",
          not call2.routed and call2.employee is trana and call2.route is None)
    for c in (call, call2):
        for task in c._tasks:
            task.cancel()


def main() -> None:
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        example_employee(Path(tmp))
        os.environ["EMPLOYEES_DIR"] = tmp
        settings = load_settings()
        ids = import_employee.load(urls.admin, import_employee.export("examplesolar"),
                                   owner_email="owner@example.com", number=NUMBER)
        asyncio.run(main_async(urls, ids, settings, load_employee(settings, "default")))
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
