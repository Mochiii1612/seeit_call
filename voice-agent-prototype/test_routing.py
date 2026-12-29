"""Routing by the dialled number (ROUTING=db, voice_agent/routing.py): the number's live employee
answers; whenever Postgres is slow (with no last answer), down or has nothing live for it, the
call is CLOSED: the closed line, never EMPLOYEE answering (17 Dec 2026: a paused number was
answered by the server's own solar employee). Answers are cached. Needs the laptop's Postgres (dev/compose.yaml); makes and drops its own database.
Fakes for the phone line (call_fakes.py): no network, no API key, no real call.

    python test_routing.py
"""

import asyncio
import json
import logging
import os
import shutil
import socket
import sys
import threading
import tempfile
import time
import wave
from datetime import datetime, timedelta, timezone
from pathlib import Path

import numpy as np

from call_fakes import LOG, FakeLLM, phone_call  # noqa: E402  (sets fake keys first)

import psycopg  # noqa: E402

import exotel_app  # noqa: E402
from dashboard import import_employee  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from test_employee_import import example_employee  # noqa: E402
from voice_agent.language import SUPPORTED
from voice_agent.config import load_settings  # noqa: E402
from voice_agent.employee import load_employee  # noqa: E402
from voice_agent import agent_db, goodbye, resample, routing  # noqa: E402
from voice_agent.routing import Router  # noqa: E402
from voice_agent.tts_backend import make_tts  # noqa: E402
from voice_agent.tts_sarvam import SarvamTTS  # noqa: E402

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
    check("its business name (and short form) and areas, from the version (frozen at import), are its keyterms: "
          "each once, blanks dropped", picked.employee.stt_keyterms == ("Example Solar", "Example", "Old Town", "Lake View Colony"), picked.employee.stt_keyterms)
    check("and the route names its workspace, number, employee and version",
          (picked.route.workspace_id, picked.route.phone_number_id, picked.route.employee_id, picked.route.version_id)
          == (ids["workspace_id"], ids["phone_number_id"], ids["employee_id"], ids["version_id"]))
    with psycopg.connect(urls.admin) as conn:
        loaded = conn.execute("SELECT loaded_at FROM employee_versions WHERE id = %s", (ids["version_id"],)).fetchone()[0]
    check("the first load stamps the version's loaded_at (the Instructions tab's 'in calls since')", loaded is not None)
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

    print("\nnobody answers: the call is closed (the closed line), never EMPLOYEE")
    unknown = await router().pick("+918000009999")
    check("a number Postgres does not know: closed, in EMPLOYEE's voice (its clips only, no greeting)",
          unknown.closed and not unknown.from_database and unknown.employee is trana
          and unknown.prompt == b"" and unknown.how == "closed: number not in Postgres", unknown.how)
    blank = await router().pick("")
    check("no dialled number at all: closed", blank.closed and blank.how == "closed: no dialled number", blank.how)
    no_clip = await Router(urls.agent, fallback=trana, fallback_prompt=b"TRANA", settings=settings,
                           clip=lambda path: None).pick(NUMBER)
    check("its greeting is not recorded (never synthesized during a call): closed",
          no_clip.closed and "greeting" in no_clip.how and no_clip.route is not None, no_clip.how)
    with psycopg.connect(urls.admin) as conn:
        conn.execute("UPDATE employees SET status = 'paused' WHERE id = %s", (ids["employee_id"],))
    paused = await router().pick(NUMBER)
    check("its employee is paused: closed, in its own voice; the call is still the workspace's (for the record)",
          paused.closed and not paused.from_database and paused.how == "closed: employee paused"
          and paused.employee.business == "Example Solar" and paused.prompt == b""
          and paused.route.workspace_id == ids["workspace_id"], paused.how)
    paused_router = router()
    await paused_router.pick(NUMBER)
    check("  a closed answer is kept briefly (FAILED_CACHE_S), so a resumed employee answers within seconds",
          paused_router._cache[agent_db.e164(NUMBER)][0] - time.monotonic() <= paused_router.failed_cache_s)
    with psycopg.connect(urls.admin) as conn:
        conn.execute("UPDATE employees SET status = 'live' WHERE id = %s", (ids["employee_id"],))
        conn.execute("UPDATE workspaces SET status = 'paused' WHERE id = %s", (ids["workspace_id"],))
    closed = await router().pick(NUMBER)
    check("its workspace is paused: closed", closed.closed and not closed.from_database, closed.how)
    with psycopg.connect(urls.admin) as conn:
        conn.execute("UPDATE workspaces SET status = 'active' WHERE id = %s", (ids["workspace_id"],))

    down = router(url=f"postgresql://callvilo_agent@127.0.0.1:{closed_port()}/none")
    started = time.perf_counter()
    first = await down.pick(NUMBER)
    took = time.perf_counter() - started
    check(f"Postgres is down: closed at once ({took * 1000:.0f} ms)", first.closed and took < 1.0, first.how)
    started = time.perf_counter()
    await down.pick(NUMBER)
    check("and while it stays down, calls do not each try again (FAILED_CACHE_S)",
          down.lookups == 1 and time.perf_counter() - started < 0.01, down.lookups)

    hang = await asyncio.start_server(lambda rd, wr: asyncio.sleep(3600), "127.0.0.1", 0)
    slow = router(url=f"postgresql://callvilo_agent@127.0.0.1:{hang.sockets[0].getsockname()[1]}/none", timeout_s=0.3)
    started = time.perf_counter()
    late = await slow.pick(NUMBER)
    took = time.perf_counter() - started
    check(f"Postgres accepts but never answers: closed after the time limit ({took:.2f} s)",
          late.closed and late.how == "closed: Postgres timed out" and 0.25 < took < 0.6, (late.how, took))

    print("\nkept warm, and the last answer when Postgres is slow (14 Dec 2026)")
    hanging = f"postgresql://callvilo_agent@127.0.0.1:{hang.sockets[0].getsockname()[1]}/none"
    warm = router()
    check("routed_numbers(): the active numbers, for the agent", await warm.numbers() == [agent_db.e164(NUMBER)],
          await warm.numbers())
    task = asyncio.create_task(warm.keep_warm(every_s=0.05))
    for _ in range(100):
        if warm.lookups >= 2:
            break
        await asyncio.sleep(0.02)
    task.cancel()
    before = warm.lookups
    started = time.perf_counter()
    found = await warm.pick(NUMBER)
    check(f"looked up in the background, again and again; a call finds it cached "
          f"({(time.perf_counter() - started) * 1000:.2f} ms)", before >= 2 and found.from_database
          and warm.lookups == before, (before, warm.lookups))
    warm.url, warm.timeout_s = hanging, 0.3
    warm._cache.clear()
    started = time.perf_counter()
    stale = await warm.pick(NUMBER)
    check(f"Postgres slow on a call: its last answer from Postgres, not EMPLOYEE ({time.perf_counter() - started:.2f} s)",
          stale.from_database and stale.employee.business == "Example Solar", stale.how)
    number = agent_db.e164(NUMBER)
    warm._last_good[number] = (time.monotonic() - routing.LAST_GOOD_S - 1, warm._last_good[number][1])
    warm._cache.clear()
    old_answer = await warm.pick(NUMBER)
    check("  a last answer over a day old: closed", old_answer.closed
          and old_answer.how == "closed: Postgres timed out", old_answer.how)
    cold = router(url=hanging, timeout_s=0.3)
    check("  never answered from Postgres: closed", (await cold.pick(NUMBER)).closed)
    down_warm = router(url=f"postgresql://callvilo_agent@127.0.0.1:{closed_port()}/none")
    task = asyncio.create_task(down_warm.keep_warm(every_s=0.02))
    await asyncio.sleep(0.15)
    check("keeping warm with Postgres down: carries on, raises nothing", not task.done())
    task.cancel()
    hang.close()

    print("\ntold at once: the next call hears a move, a pause or a resume (17 Dec 2026)")
    told = router()  # its cache would keep an answer CACHE_S (a minute): only the notice can change it sooner
    listening = asyncio.create_task(told.listen())
    first = await told.pick(NUMBER)
    await asyncio.sleep(0.3)  # LISTEN in place

    async def next_call(want, within_s: float = 3.0):
        """What the next call gets, once `want(picked)` holds or `within_s` has passed; and how long that took."""
        started = time.perf_counter()
        while True:
            got = await told.pick(NUMBER)
            if want(got) or time.perf_counter() - started > within_s:
                return got, time.perf_counter() - started
            await asyncio.sleep(0.02)

    with psycopg.connect(urls.admin) as conn:
        conn.execute("UPDATE employees SET status = 'paused' WHERE id = %s", (ids["employee_id"],))
    got, took = await next_call(lambda p: p.closed)
    check(f"paused on the dashboard: the next call gets the closed line ({took:.2f} s, not a minute)",
          first.from_database and got.closed and got.how == "closed: employee paused" and took < 2, (got.how, took))
    with psycopg.connect(urls.admin) as conn:
        conn.execute("UPDATE employees SET status = 'live' WHERE id = %s", (ids["employee_id"],))
    got, took = await next_call(lambda p: p.from_database)
    check(f"  resumed: answered again ({took:.2f} s)", got.from_database and took < 2, (got.how, took))
    with psycopg.connect(urls.admin) as conn:
        conn.execute("UPDATE phone_numbers SET employee_id = NULL WHERE id = %s", (ids["phone_number_id"],))
    got, took = await next_call(lambda p: p.closed)
    check(f"the number moved off its employee: the next call no longer reaches it ({took:.2f} s)",
          got.closed and got.how == "closed: no live employee on the number" and took < 2, (got.how, took))
    with psycopg.connect(urls.admin) as conn:
        conn.execute("UPDATE phone_numbers SET employee_id = %s WHERE id = %s",
                     (ids["employee_id"], ids["phone_number_id"]))
    got, took = await next_call(lambda p: p.from_database)
    check(f"  moved back: its employee answers the next call ({took:.2f} s)", got.from_database and took < 2,
          (got.how, took))
    listening.cancel()
    deaf = router(url=f"postgresql://callvilo_agent@127.0.0.1:{closed_port()}/none")
    deaf_task = asyncio.create_task(deaf.listen(retry_s=0.02))
    await asyncio.sleep(0.15)
    check("listening with Postgres down: carries on, tries again, raises nothing", not deaf_task.done())
    deaf_task.cancel()

    print("\nat the start of a call")
    call, wire = phone_call(FakeLLM(), employee=trana)
    call.router = router()
    await call.pick_employee(NUMBER)
    check("the call takes the routed employee, its greeting, opening language (any of the six after it, 28 Dec) "
          "and locality rule",
          call.routed and call.employee.business == "Example Solar" and call._prompt_24k != b""
          and call.languages.default == call.employee.languages[0] and call.languages.supported == SUPPORTED
          and call.location.private == (not call.employee.keeps_locality), call.employee.id)
    call2, _ = phone_call(FakeLLM(), employee=trana)
    call2.router = down
    await call2.pick_employee(NUMBER)
    check("with Postgres down the call is closed: Trana's voice for the closed line only, nothing routed",
          call2.closed and not call2.routed and call2.employee is trana and call2.route is None)
    for c in (call, call2):
        for task in c._tasks:
            task.cancel()

    await caller_memory_lookup(urls, ids, router)
    await own_voice(urls, ids, settings, trana)


CALLER = "+919000000001"  # made up


async def caller_memory_lookup(urls, ids, router) -> None:
    print("\na caller who has called before (CALLER_MEMORY)")
    route = (await router().pick(NUMBER)).route
    check("a number with no earlier calls: nothing", await router().past(route, CALLER) is None)
    now = datetime.now(timezone.utc)
    with psycopg.connect(urls.admin) as conn:
        for n, (ago, summary, fields, checks, callback, done) in enumerate((
                (timedelta(days=1), "Wanted a callback tomorrow at 6 PM.",
                 {"name": "Parthi", "locality": "Nellore", "monthly_bill": "2000"}, {"name": "unconfirmed"},
                 now + timedelta(hours=8), False),
                (timedelta(days=2), "", {"name": "Partha", "roof_type": "concrete", "callback_time": "today at 11 AM",
                                         "visit_date": "tomorrow"}, {}, None, False),
                (timedelta(days=200), "Long ago.", {"ownership": "own"}, {}, None, False))):
            call_id = conn.execute(
                "INSERT INTO calls (workspace_id, provider, provider_call_id, direction, from_number, started_at, summary)"
                " VALUES (%s, 'vobiz', %s, 'inbound', %s, %s, %s) RETURNING id",
                (ids["workspace_id"], f"memory-{n}", CALLER, now - ago, summary)).fetchone()[0]
            conn.execute("INSERT INTO leads (workspace_id, call_id, caller_number, fields, field_checks, callback_at, done,"
                         " created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)",
                         (ids["workspace_id"], call_id, CALLER, json.dumps(fields), json.dumps(checks), callback, done,
                          now - ago))
    past = await router().past(route, "09000000001")  # as a provider may write it
    check("its calls of the last 90 days, the latest first", past is not None and past.calls == 2
          and past.last_summary == "Wanted a callback tomorrow at 6 PM.", past)
    check("a time given on an earlier day ('today at 11 AM') is never known: it meant that day (18 Dec 2026)",
          past is not None and "callback_time" not in past.known and "visit_date" not in past.known,
          past and past.known)
    check("each detail's latest value, and its check", past is not None
          and past.known == {"name": "Parthi", "locality": "Nellore", "monthly_bill": "2000", "roof_type": "concrete"}
          and past.checks == {"name": "unconfirmed"}, past and (past.known, past.checks))
    check("the call back that is due", past is not None and past.callback_at is not None)
    check("another number knows nothing of it", await router().past(route, "+919000000002") is None)
    hang = await asyncio.start_server(lambda rd, wr: asyncio.sleep(3600), "127.0.0.1", 0)
    slow = router(url=f"postgresql://callvilo_agent@127.0.0.1:{hang.sockets[0].getsockname()[1]}/none")
    started = time.perf_counter()
    try:
        await slow.past(route, CALLER)
        failed = False
    except Exception:  # noqa: BLE001
        failed = True
    took = time.perf_counter() - started
    check(f"Postgres that never answers: it gives up ({took:.1f} s) and the call goes on without it",
          failed and took < 2.5, took)
    hang.close()

    call, _ = phone_call(FakeLLM(), employee=router().fallback)
    call.router = router()
    await call.pick_employee(NUMBER)
    await call.recall(CALLER)
    check("on the call: the note, with what is known and the call back",
          "CALLER WHO HAS CALLED BEFORE" in call.past_note and "Parthi" in call.past_note
          and "due to call them back" in call.past_note, call.past_note)
    check("  and the log line names no value, only which details", any(
        "caller memory: 2 earlier call(s)" in line and "Parthi" not in line for line in LOG.lines[-3:]), LOG.lines[-3:])
    for task in call._tasks:
        task.cancel()


def tone(path: Path, hz: float, seconds: float = 0.6) -> bytes:
    """A 24 kHz clip that is recognisably this one, written at `path`."""
    t = np.arange(int(24000 * seconds)) / 24000
    pcm = np.rint(5000 * np.sin(2 * np.pi * hz * t)).astype("<i2").tobytes()
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(24000)
        w.writeframes(pcm)
    return pcm


async def own_voice(urls, ids, settings, trana) -> None:
    print("\nits own voice (the voice its owner picked), with that voice's nudges and goodbyes")
    with psycopg.connect(urls.admin) as conn:
        v2 = conn.execute(
            "INSERT INTO employee_versions (workspace_id, employee_id, n, settings, system_prompt, fact_ids,"
            " greeting_clip, published_by) SELECT workspace_id, employee_id, 2, settings ||"
            " '{\"voice\": {\"backend\": \"sarvam\", \"speaker\": \"rahul\"}}', system_prompt, fact_ids,"
            " greeting_clip, published_by FROM employee_versions WHERE id = %s RETURNING id",
            (ids["version_id"],)).fetchone()[0]
        conn.execute("UPDATE employees SET live_version_id = %s WHERE id = %s", (v2, ids["employee_id"]))

    real_assets = goodbye.ASSET_DIR
    with tempfile.TemporaryDirectory() as tmp:
        assets = Path(tmp)
        # The shared set (priya's) only: not the speakers' own sets beside it (rahul's is in the repo).
        shutil.copytree(real_assets / "sarvam", assets / "sarvam",
                        ignore=lambda folder, names: [n for n in names if (Path(folder) / n).is_dir()])
        goodbye.ASSET_DIR = assets
        exotel_app.goodbye_at.cache_clear()
        warnings = []
        handler = logging.Handler()
        handler.emit = lambda record: warnings.append(record.getMessage())
        logging.getLogger("voice_agent.employee_db").addHandler(handler)
        try:
            def router():
                return Router(urls.agent, fallback=trana, fallback_prompt=b"TRANA", settings=settings,
                              clip=exotel_app.recorded_clip, rates=exotel_app.line_rates(), warm=exotel_app.load_goodbyes)

            picked = await router().pick(NUMBER)
            e = picked.employee
            check("version 2 speaks as rahul, Bulbul's own pace and pauses (as its greeting was recorded)",
                  picked.from_database and (e.voice.backend, e.voice.speaker, e.voice.pace, e.voice.pauses)
                  == ("sarvam", "rahul", 1.0, "tight"), e.voice)
            check("  its replies are synthesized in that voice", "speaker rahul" in make_tts(settings, voice=e.voice).label)
            check("no rahul set yet: the shared set's nudges, and a warning naming the command to record it",
                  e.clips == "sarvam" and picked.nudge == exotel_app.recorded_clip(assets / "sarvam" / "phone_nudge.wav")
                  and any("generate_goodbyes.py --speaker rahul" in w for w in warnings), (e.clips, warnings))

            rahul = assets / "sarvam" / "rahul"
            nudge = tone(rahul / "phone_nudge.wav", 300)
            nudge_te = tone(rahul / "phone_nudge_te.wav", 320)
            bye = tone(rahul / "goodbye_en.wav", 340)
            (rahul / "voice.json").write_text('{"label": "%s"}\n' % SarvamTTS("", "rahul").label)
            warnings.clear()
            before = resample.conversions
            picked = await router().pick(NUMBER)
            e = picked.employee
            check("rahul's own set recorded: its nudges, in English and Telugu, and no warning",
                  e.clips == "sarvam/rahul" and picked.nudge == nudge and picked.nudges.get("te") == nudge_te
                  and not warnings, (e.clips, sorted(picked.nudges), warnings))
            check("  its goodbye is rahul's, already at 8 kHz", exotel_app.goodbye_at("en", 8000, "sarvam/rahul")
                  == resample.resample_pcm(bye, 24000, 8000))
            check("  a language its set lacks has no goodbye of its own (the call falls back to English)",
                  exotel_app.goodbye_at("kn", 8000, "sarvam/rahul") is None)
            converted = resample.conversions - before
            check("  its greeting and nudges are at 8 kHz from the lookup: the two new nudges converted, the "
                  "greeting kept from the last lookup (the cache goes by what a clip holds)",
                  all(resample.cached_at_rate(pcm, 24000, 8000) is not None
                      for pcm in (picked.prompt, nudge, nudge_te)) and converted == 2, converted)

            call, _ = phone_call(FakeLLM(), employee=trana)
            call.router = router()
            await call.pick_employee(NUMBER)
            before = resample.conversions
            loop_thread = threading.get_ident()
            real, seen = resample.resample_pcm, []
            resample.resample_pcm = lambda *a: (seen.append(threading.get_ident()), real(*a))[1]
            try:
                await resample.at_rate(call._prompt_24k, 24000, 8000)
                await resample.at_rate(call._nudges_24k["te"], 24000, 8000)
            finally:
                resample.resample_pcm = real
            check("the call takes its nudges; at the call, nothing is converted again (and never on the loop)",
                  call._nudge_24k == nudge and call._nudges_24k.get("te") == nudge_te and call.employee.clips ==
                  "sarvam/rahul" and resample.conversions == before and loop_thread not in seen)
            for task in call._tasks:
                task.cancel()
        finally:
            goodbye.ASSET_DIR = real_assets
            exotel_app.goodbye_at.cache_clear()
            logging.getLogger("voice_agent.employee_db").removeHandler(handler)

    with psycopg.connect(urls.admin) as conn:
        conn.execute("UPDATE employees SET live_version_id = %s WHERE id = %s", (ids["version_id"], ids["employee_id"]))
    picked = await Router(urls.agent, fallback=trana, fallback_prompt=b"TRANA", settings=settings,
                          clip=exotel_app.recorded_clip).pick(NUMBER)
    check("a version that names no voice (imported from files) speaks in .env's, as before",
          picked.from_database and picked.employee.voice == exotel_app.load_employee(settings, "default").voice
          and picked.employee.clips == settings.tts_backend, picked.employee.voice)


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
