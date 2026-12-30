"""CallWriter.track never gets in the way of call records (voice_agent/call_records.py): it steps aside while more than
TRACK_SKIP_IF_WAITING records are waiting, a circuit breaker opens after TRACK_BREAKER_FAILS failures in a row and stays
open for TRACK_BREAKER_PAUSE_S, then ONE attempt decides: success closes it, failure reopens it. Queue-pressure skips,
breaker skips and failures are counted apart.

The first half uses stand-ins for write() and write_action_runs(), so every case is exact and quick. The second half uses
the real CallWriter against a throwaway Postgres with the action_runs table locked (tracking hung), at a rate that overflows
the queue without the guard (the control run switches the guard off), and checks that no call, lead or charge is lost and that
tracking resumes once the table is available. Needs the laptop's Postgres (dev/compose.yaml). Nothing paid.

    python test_writer_tracking_guard.py
"""

import asyncio
import os
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from call_fakes import FakeLLM  # noqa: E402,F401  (sets fake keys first)

import psycopg  # noqa: E402

from dashboard import import_employee  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from test_employee_import import example_employee  # noqa: E402
from voice_agent import action_tracking as at  # noqa: E402
from voice_agent import call_records  # noqa: E402
from voice_agent.call_records import CallWriter, record_from  # noqa: E402

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:400]}" if detail != "" and not ok else ""))


class Stand:
    """Stand-ins for the two database calls, with scripted tracking results."""

    def __init__(self, script=None):
        self.script = list(script or [])  # per tracking attempt: "ok", "fail" or "hang"; then `default`
        self.default = "ok"
        self.attempts = 0
        self.primary = []

    async def write(self, url, record):
        if getattr(record, "primary_fails", False):
            raise RuntimeError("postgres refused")
        self.primary.append(record.provider_call_id)
        return "written: stand-in"

    async def runs(self, url, record, written_ms):
        self.attempts += 1
        what = self.script.pop(0) if self.script else self.default
        if what == "hang":
            await asyncio.sleep(3600)
        if what == "fail":
            raise RuntimeError("table locked")
        return "action runs: 3 written"


def rec(n: int, tracked: bool = True, **kw):
    return SimpleNamespace(provider_call_id=f"R{n}", actions=(1,) if tracked else (), tracked=tracked, **kw)


class Patched:
    def __init__(self, stand, **consts):
        self.stand, self.consts, self.saved = stand, consts, {}

    def __enter__(self):
        for name, value in {"write": self.stand.write, "write_action_runs": self.stand.runs, **self.consts}.items():
            self.saved[name] = getattr(call_records, name)
            setattr(call_records, name, value)
        return self

    def __exit__(self, *exc):
        for name, value in self.saved.items():
            setattr(call_records, name, value)


async def settle(writer, seconds: float = 20.0):
    await asyncio.wait_for(writer.queue.join(), seconds)


async def one_at_a_time(writer, records):
    for r in records:
        writer.submit(r)
        await settle(writer)


async def pieces() -> None:
    print("queue pressure: tracking steps aside while more than 5 records are waiting")
    stand = Stand()
    with Patched(stand):
        w = CallWriter("x")
        w.start()
        for i in range(20):
            w.submit(rec(i))
        await settle(w)
        s = w.track_stats()
        check("every call record is written", len(stand.primary) == 20 and w.written == 20 and w.dropped == 0, (len(stand.primary), w.written, w.dropped))
        check("the 14 that had more than 5 waiting behind them were skipped, the last 6 tracked", s["skipped_queue"] == 14 and stand.attempts == 6 and s["written"] == 6, s)
        check("a pressure skip is not a failure and does not open the breaker", s["failed"] == 0 and s["skipped_breaker"] == 0 and not s["breaker_open"], s)
        w.submit(rec(99))
        await settle(w)
        check("with the backlog gone, tracking is back at once", stand.attempts == 7, stand.attempts)
        await w.stop()

    print("\nthe breaker opens after 3 failures in a row")
    stand = Stand(["fail"] * 10)
    with Patched(stand):
        w = CallWriter("x")
        w.start()
        await one_at_a_time(w, [rec(i) for i in range(6)])
        s = w.track_stats()
        check("three attempts, three failures, then the rest are skipped by the breaker", stand.attempts == 3 and s["failed"] == 3 and s["skipped_breaker"] == 3
              and s["breaker_open"], (stand.attempts, s))
        check("all six call records were written", len(stand.primary) == 6 and w.written == 6 and w.dropped == 0)
        check("no queue skips: the three kinds are counted apart", s["skipped_queue"] == 0)
        await w.stop()

    print("\na success in between resets the count")
    stand = Stand(["fail", "fail", "ok", "fail", "fail", "ok"])
    with Patched(stand):
        w = CallWriter("x")
        w.start()
        await one_at_a_time(w, [rec(i) for i in range(6)])
        s = w.track_stats()
        check("fail, fail, ok, fail, fail, ok: never three in a row, so never open", stand.attempts == 6 and s["failed"] == 4 and s["written"] == 2
              and not s["breaker_open"] and s["skipped_breaker"] == 0, s)
        stand.script = ["fail"] * 3
        await one_at_a_time(w, [rec(10 + i) for i in range(4)])
        s = w.track_stats()
        check("then three in a row open it", s["breaker_open"] and s["failed"] == 7 and s["skipped_breaker"] == 1, s)
        await w.stop()

    print("\nafter the pause: one attempt, and its result decides")
    stand = Stand(["fail"] * 3 + ["ok"])
    with Patched(stand, TRACK_BREAKER_PAUSE_S=0.4):
        w = CallWriter("x")
        w.start()
        await one_at_a_time(w, [rec(i) for i in range(4)])
        check("open: three attempts, the fourth skipped", stand.attempts == 3 and w.track_stats()["skipped_breaker"] == 1)
        await asyncio.sleep(0.5)
        await one_at_a_time(w, [rec(20)])
        s = w.track_stats()
        check("the pause is over: one attempt is made and it succeeds", stand.attempts == 4 and s["written"] == 1 and not s["breaker_open"], s)
        await one_at_a_time(w, [rec(21), rec(22)])
        check("and tracking is normal again", stand.attempts == 6 and w.track_stats()["written"] == 3 and w.track_stats()["skipped_breaker"] == 1)
        await w.stop()
    stand = Stand(["fail"] * 3 + ["fail", "ok"])
    with Patched(stand, TRACK_BREAKER_PAUSE_S=0.4):
        w = CallWriter("x")
        w.start()
        await one_at_a_time(w, [rec(i) for i in range(3)])
        await asyncio.sleep(0.5)
        await one_at_a_time(w, [rec(30), rec(31), rec(32)])
        s = w.track_stats()
        check("a failed recovery attempt reopens it at once: the next two are skipped", stand.attempts == 4 and s["failed"] == 4
              and s["skipped_breaker"] == 2 and s["breaker_open"], (stand.attempts, s))
        await asyncio.sleep(0.5)
        await one_at_a_time(w, [rec(33), rec(34)])
        s = w.track_stats()
        check("after another pause one more attempt succeeds and it is closed", stand.attempts == 6 and not s["breaker_open"] and s["written"] == 2, (stand.attempts, s))
        await w.stop()
    stand = Stand(["fail"] * 3 + ["fail"])
    with Patched(stand, TRACK_BREAKER_PAUSE_S=0.4):
        w = CallWriter("x")
        w.start()
        await one_at_a_time(w, [rec(i) for i in range(3)])
        await asyncio.sleep(0.5)
        for i in range(3):
            w.submit(rec(40 + i))
        await settle(w)
        check("three records arriving together after the pause: one attempt (the try), the other two skipped", stand.attempts == 4
              and w.track_stats()["skipped_breaker"] == 2, (stand.attempts, w.track_stats()))
        await w.stop()

    print("\ntracking that hangs delays the call records only until the breaker opens")
    stand = Stand()
    stand.default = "hang"
    with Patched(stand, TRACK_TIMEOUT_S=0.2):
        w = CallWriter("x")
        w.start()
        began = time.monotonic()
        await one_at_a_time(w, [rec(i) for i in range(12)])
        took = time.monotonic() - began
        s = w.track_stats()
        check("12 records, 3 timeouts of 0.2 s, 9 skipped", stand.attempts == 3 and s["failed"] == 3 and s["skipped_breaker"] == 9, (stand.attempts, s))
        check("all written, in about the time of the three timeouts, not twelve", len(stand.primary) == 12 and took < 1.2, took)
        began = time.monotonic()
        await w.stop(1.0)
        check("and the writer still stops promptly", time.monotonic() - began < 1.5)

    print("\nnothing changes when tracking is off, or when the call record itself fails")
    stand = Stand()
    with Patched(stand):
        w = CallWriter("x")
        w.start()
        await one_at_a_time(w, [rec(i, tracked=False) for i in range(10)])
        s = w.track_stats()
        check("untracked records: tracking is never asked, nothing counted", stand.attempts == 0 and set(s.values()) <= {0, False} and w.written == 10, (stand.attempts, s))
        await one_at_a_time(w, [rec(100 + i, primary_fails=(i % 2 == 0)) for i in range(8)])
        s = w.track_stats()
        check("a call record that fails is counted as dropped, not as a tracking failure, and tracking is not tried for it",
              w.dropped == 4 and s["failed"] == 0 and stand.attempts == 4 and w.written == 14, (w.dropped, s, stand.attempts, w.written))
        await w.stop()

    print("\nthe queue is still bounded and submit() still never waits")
    stand = Stand()
    with Patched(stand):
        w = CallWriter("x")
        w.start()
        began = time.perf_counter()
        accepted = sum(w.submit(rec(i)) for i in range(500))
        took = (time.perf_counter() - began) * 1000
        check("500 at once: at most the queue's 100 are accepted, the rest counted as dropped", accepted == 100 and w.dropped == 400, (accepted, w.dropped))
        check("in milliseconds", took < 50, took)
        await settle(w)
        await w.stop()


# ------------------------------------------------------------------ real Postgres


def make(prefix: str, n: int):
    t0 = time.time() - 120
    call = {"id": f"{prefix}-{n:04d}", "caller": "919800000001", "callee": "08000000001", "started": t0, "ended": t0 + 75,
            "turns": [{"n": 1, "at": t0 + 6, "transcript": "Do you do rooftop solar?", "language": "en", "reply": "Yes."}],
            "details": [{"key": "name", "label": "Name", "value": "Ravi"}]}
    acts = (at.ActionRun(at.WEB_SEARCH, "succeeded", t0 + 7, 600, result_summary="3 result(s)", turn_no=1, dedupe_key="search:1:1"),)
    return record_from(call, provider="vobiz", greeting="Hello.", language="en", end_reason="x", outcome="call_back",
                       version_used=True, charge=True, actions=acts, tracked=True)


def counts(urls, prefix: str):
    with psycopg.connect(urls.admin) as c:
        like = prefix + "-%"
        return (c.execute("SELECT count(*) FROM calls WHERE provider_call_id LIKE %s", (like,)).fetchone()[0],
                c.execute("SELECT count(*) FROM leads l JOIN calls k ON k.id = l.call_id WHERE k.provider_call_id LIKE %s", (like,)).fetchone()[0],
                c.execute("SELECT count(*) FROM credit_ledger g JOIN calls k ON k.id = g.call_id WHERE g.kind = 'call_charge' AND k.provider_call_id LIKE %s", (like,)).fetchone()[0],
                c.execute("SELECT count(*) FROM action_runs a JOIN calls k ON k.id = a.call_id WHERE k.provider_call_id LIKE %s", (like,)).fetchone()[0])


async def hung_load(urls, prefix: str, **consts):
    """8 records a second for 8 s into a queue of 20, with the action_runs table locked the whole time."""
    old = {k: getattr(call_records, k) for k in consts}
    for k, v in consts.items():
        setattr(call_records, k, v)
    w = CallWriter(urls.agent, queue_max=20)
    w.start()
    locker = psycopg.connect(urls.admin, autocommit=False)
    locker.execute("LOCK TABLE action_runs IN ACCESS EXCLUSIVE MODE")
    began = time.monotonic()
    try:
        for i in range(64):
            await asyncio.sleep(max(0.0, began + i / 8 - time.monotonic()))
            w.submit(make(prefix, i))
        waiting = w.queue.qsize()
    finally:
        await asyncio.to_thread(lambda: (locker.rollback(), locker.close()))
    await settle(w, 60)
    return w, waiting, old


async def real_load(urls) -> None:
    print("\nthe real writer, the table locked, 8 records a second for 8 s into a queue of 20 (tracking limit 0.5 s)")
    fast = dict(TRACK_TIMEOUT_S=0.5, TRACK_BREAKER_PAUSE_S=2.0)
    w, waiting, old = await hung_load(urls, "CTL", **fast, TRACK_SKIP_IF_WAITING=10**9, TRACK_BREAKER_FAILS=10**9)
    for k, v in old.items():
        setattr(call_records, k, v)
    calls, leads, charges, _ = counts(urls, "CTL")
    await w.stop()
    print(f"    control (guard switched off): {calls} of 64 call records written, {64 - calls} dropped at the full queue")
    check("control: without the guard this load overflows the queue and loses call records", calls < 64 and w.dropped == 64 - calls, (calls, w.dropped))

    w, waiting, old = await hung_load(urls, "GRD", **fast)
    for k, v in old.items():
        setattr(call_records, k, v)
    calls, leads, charges, runs = counts(urls, "GRD")
    s = w.track_stats()
    print(f"    guarded: {calls} of 64 written; tracking {s}")
    check("guarded: every call record, lead and charge is written, none dropped", (calls, leads, charges) == (64, 64, 64) and w.dropped == 0 and w.written == 64, (calls, leads, charges, w.dropped))
    check("the three counts are separate and add up: failures, breaker skips and queue skips", s["failed"] >= 3 and s["skipped_breaker"] > 0 and s["written"] == 0
          and s["failed"] + s["skipped_breaker"] + s["skipped_queue"] == 64, s)
    check("the queue stayed well inside its bound", waiting <= 6, waiting)
    check("the breaker is open at the end (the table was locked throughout)", s["breaker_open"])

    print("\nthe table becomes available again")
    await asyncio.sleep(fast["TRACK_BREAKER_PAUSE_S"] + 0.2)  # the breaker's pause (as it was when it opened)
    for i in range(100, 106):
        w.submit(make("GRD", i))
        await settle(w)
    s = w.track_stats()
    calls, leads, charges, runs = counts(urls, "GRD")
    check("one attempt after the pause, it succeeds, and the breaker closes", not s["breaker_open"] and s["written"] == 6, s)
    check("the later calls have their action runs (two each: the search and the record's own), the earlier ones none", runs == 12, runs)
    check("and nothing was lost: 70 calls, 70 leads, 70 charges", (calls, leads, charges) == (70, 70, 70), (calls, leads, charges))
    await w.stop()


def main() -> None:
    asyncio.run(pieces())
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        example_employee(Path(tmp))
        os.environ["EMPLOYEES_DIR"] = tmp
        ids = import_employee.load(urls.admin, import_employee.export("examplesolar"), owner_email="o@example.com", number="+918000000001")
        with psycopg.connect(urls.admin, autocommit=True) as c:
            c.execute("INSERT INTO credit_ledger (workspace_id, kind, amount_paise, note, actor) VALUES (%s, 'adjustment', 90000000, 't', 'admin')",
                      (ids["workspace_id"],))
        asyncio.run(real_load(urls))
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
