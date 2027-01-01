"""The dialer's task_runs hook (dashboard/dialer.py note_attempt, Phase 2c-2 Stage B), against a throwaway Postgres and the real dial_once.

What it proves: an attempt is recorded when Vobiz has ANSWERED (or not), never when a call is merely claimed; each of the outcomes is
recorded as what it was; a refused try that is given back and tried again is two attempts; nothing is recorded in mock mode, while the
wallet holds dialling, or when the pass is cancelled mid-call; the record exists even when the bookkeeping after it fails; nothing of the
number or of a provider's words is stored; the queue row and what dial_once returns are the same with the flag on and off; and a slow,
locked or missing table never touches the dialler. Needs the laptop's Postgres (dev/compose.yaml). Nothing paid, no network.

    python test_task_runs_dialer.py
"""

import asyncio
import re
import sys
import time
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path

import psycopg
from fastapi.testclient import TestClient

import test_outbound as T  # noqa: E402  (its fixtures: a business, a lead, a Monday morning, the dialler's settings)
from dashboard import dialer, task_runs, web  # noqa: E402
from dashboard.db import Database  # noqa: E402
from dashboard.task_runs import Recorder  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import settings  # noqa: E402
from voice_agent import capabilities  # noqa: E402

failures = 0
ROOT = Path(__file__).resolve().parent
NUMBERS = iter(range(900, 990))


# the test drops task_runs while call deletion (0086/0087) is still applied, on purpose: the rollback file refuses that order unless told
OVERRIDE = "SET callvilo.rollback_override = 'on';\n"


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:500]}" if detail != "" and not ok else ""))


class Live(dialer.MockCalls):
    """Vobiz's Make a Call in memory, as a real line: a call placed stays 'calling' until Vobiz or the agent ends it."""
    mode = "live"


def new_lead(urls, ws, emp, due=None, tidy=True):
    """A queued call-back due Monday 10:00. Earlier calls still open are closed first, so each scenario has the queue to itself (the claim
    would otherwise sweep and re-claim a row that has been 'calling' for hours of this test's pretend clock)."""
    if tidy:
        T.db(urls, "UPDATE outbound_calls SET status = 'cancelled', closed_at = now() WHERE closed_at IS NULL")
    number = f"+91980000{next(NUMBERS):04d}"
    _, lead_id, queued = T.lead(urls, ws, emp, number, due or T.mon(10))
    return str(queued), number


def domain(urls, oid):
    return T.db(urls, "SELECT status, attempts, result, provider_call_id <> '' FROM outbound_calls WHERE id = %s", oid)[0]


def runs(urls, oid=None):
    sql = ("SELECT capability_id, status, error_category, result_summary, error_detail, attempt_no, scheduled_for, duration_ms, subject_kind,"
           " subject_id::text, dedupe_key FROM task_runs" + (" WHERE subject_id = %s" if oid else "") + " ORDER BY created_at, id")
    return T.db(urls, sql, *([oid] if oid else []))


async def write(db, attempts) -> Recorder:
    rec = Recorder(db, flush_timeout_s=3.0)
    rec.submit(attempts)
    if rec._inflight is not None:
        await rec._inflight
    return rec


async def one_pass(urls, db, s, calls, now, guard=None):
    attempts: list = []
    try:
        out = await dialer.dial_once(db, calls, s, None, now=now, guard=guard, attempts=attempts)
    except BaseException as exc:  # noqa: BLE001
        return attempts, exc, None
    return attempts, None, out


async def outcomes(urls, db, s, ws, emp) -> None:
    print("each outcome is recorded as what it was, after Vobiz has answered")
    oid, number = new_lead(urls, ws, emp)
    seen = {}

    class Probe(Live):
        async def make_call(self, body):
            seen["at_call"] = domain(urls, oid)[:2]
            seen["list_then"] = list(seen["attempts"])
            return await super().make_call(body)

    seen["attempts"] = []
    attempts = seen["attempts"]
    out = await dialer.dial_once(db, Probe(), s, None, now=T.mon(11), attempts=attempts)
    check("while the request is being made the row is only CLAIMED (calling, try 1) and nothing is noted yet", seen["at_call"] == ("calling", 1) and seen["list_then"] == [])
    check("once Vobiz has accepted it, one attempt is noted", len(attempts) == 1 and attempts[0].status == "succeeded", attempts)
    rec = await write(db, attempts)
    row = runs(urls, oid)
    check("written after the pass: a success, try 1, under the rule that scheduled it (a call-back), with when it was due",
          len(row) == 1 and row[0][:3] == ("schedule.callback_at_agreed_time", "succeeded", None) and row[0][5] == 1
          and row[0][6] == T.mon(10) and row[0][8:10] == ("outbound_call", oid), row)
    check("its sentence is ours, fixed: 'Vobiz accepted the call (try 1)', no error text", row[0][3] == "Vobiz accepted the call (try 1)" and row[0][4] is None)
    check("what became of the call is not copied: the queue row is still the record (calling, with Vobiz's request id)", domain(urls, oid) == ("calling", 1, "", True), domain(urls, oid))
    check("one pass, one attempt: running the pass again claims nothing and adds nothing", await one_pass(urls, db, s, Live(), T.mon(11, 5)) == ([], None, []) and len(runs(urls, oid)) == 1)
    check("the recorder took exactly it", rec.written == 1 and rec.refused_invalid == 0)

    print("\na refusal that is given back and tried again is TWO attempts (the queue's own count goes back to 0)")
    oid2, _ = new_lead(urls, ws, emp)
    attempts, exc, out = await one_pass(urls, db, s, Live(fail=[dialer.NotPlaced("Our Vobiz balance is too low to call", retry=True)]), T.mon(12))
    await write(db, attempts)
    row = runs(urls, oid2)
    check("refused, ours to fix: failed / refused, 'back in the queue, the try does not count', the reason in our words",
          len(row) == 1 and row[0][1:3] == ("failed", "refused") and "back in the queue" in row[0][3] and row[0][4] == "our provider balance was too low", row)
    check("the queue row went back (queued, 0 tries) exactly as without tracking", domain(urls, oid2)[:2] == ("queued", 0))
    attempts, exc, out = await one_pass(urls, db, s, Live(), T.mon(12) + timedelta(minutes=10))
    await write(db, attempts)
    row = runs(urls, oid2)
    check("the next pass: another attempt, try 1 again (the same number), another row", len(row) == 2 and [r[5] for r in row] == [1, 1] and row[0][10] != row[1][10]
          and [r[1] for r in row] == ["failed", "succeeded"], row)

    print("\nrefused for good, unclear, and an unexpected error")
    oid3, _ = new_lead(urls, ws, emp)
    attempts, exc, out = await one_pass(urls, db, s, Live(fail=[dialer.NotPlaced("Vobiz would not place the call (HTTP 400)", retry=False)]), T.mon(13))
    await write(db, attempts)
    row = runs(urls, oid3)[0]
    check("refused for good: failed / refused, 'given up', the HTTP code, not the provider's words", row[1:3] == ("failed", "refused") and "given up" in row[3] and row[4] == "the provider answered HTTP 400")
    check("the queue row is given up, as without tracking", domain(urls, oid3)[0] == "gave_up")
    for message, detail in (("Vobiz did not answer", "no usable answer from the provider"), ("Vobiz answered HTTP 503", "the provider answered HTTP 503")):
        oid4, _ = new_lead(urls, ws, emp)
        attempts, exc, out = await one_pass(urls, db, s, Live(fail=[dialer.Unclear(message)]), T.mon(14))
        await write(db, attempts)
        row = runs(urls, oid4)[0]
        check(f"unclear ({message!r}): failed / unclear, 'may have gone out, so it is not sent again'", row[1:3] == ("failed", "unclear") and "not sent again" in row[3] and row[4] == detail, row)
        check("  and the queue row is left calling, exactly as without tracking (the hang-up callback or the sweep ends it)", domain(urls, oid4)[:2] == ("calling", 1))
    oid5, _ = new_lead(urls, ws, emp)
    attempts, exc, out = await one_pass(urls, db, s, Live(fail=[RuntimeError("PLANTED-MESSAGE sk-PLANTEDKEY 9876543210 a@b.example")]), T.mon(15))
    check("an unexpected error is raised exactly as before (dial_once raises it) ...", isinstance(exc, RuntimeError) and "PLANTED" in str(exc))
    await write(db, attempts)
    row = runs(urls, oid5)[0]
    check("... and it is noted: failed / internal_error, the class name only", row[1:3] == ("failed", "internal_error") and row[4] == "RuntimeError" and "PLANTED" not in repr(row), row)


async def not_attempts(urls, db, s, ws, emp) -> None:
    print("\nwhat is NOT an attempt is not recorded")
    before = len(runs(urls))
    oid, _ = new_lead(urls, ws, emp)
    attempts, exc, out = await one_pass(urls, db, s, dialer.MockCalls(), T.mon(16))
    check("mock mode (nobody is dialled): no attempt, the queue behaves as ever", attempts == [] and exc is None and domain(urls, oid)[0] in ("queued", "gave_up"), (attempts, domain(urls, oid)))

    class Held:
        why = "our Vobiz wallet holds less than it must keep"

        async def blocked(self):
            return self.why

        def alert_due(self):
            return False
    oid, _ = new_lead(urls, ws, emp)
    attempts, exc, out = await one_pass(urls, db, s, Live(), T.mon(17), guard=Held())
    check("the wallet holds dialling: nothing is claimed, nothing noted, the call waits in the queue", attempts == [] and out and out[0][0] == "wallet" and domain(urls, oid)[:2] == ("queued", 0), (out, domain(urls, oid)))

    class Cancel(Live):
        async def make_call(self, body):
            raise asyncio.CancelledError

    attempts, exc, out = await one_pass(urls, db, s, Cancel(), T.mon(18))
    check("a pass cancelled in the middle of a call: CancelledError goes on, nothing is noted (a claim is not an attempt)", isinstance(exc, asyncio.CancelledError) and attempts == [], (exc, attempts))
    check("and the queue row is left claimed (calling), as without tracking: the 20-minute sweep's to end", domain(urls, oid)[:2] == ("calling", 1))
    check("none of these wrote a row", len(runs(urls)) == before)

    print("\nthe record exists even when the bookkeeping after it fails")
    oid, _ = new_lead(urls, ws, emp)

    class Guard:
        def __init__(self, q):
            self.q = q

        async def one(self, sql, **p):
            if "outbound_placed" in sql:
                raise ConnectionError("the database went away")
            return await self.q.one(sql, **p)

        def __getattr__(self, name):
            return getattr(self.q, name)

    class Wrapped:
        def __init__(self, inner):
            self.inner = inner

        def workspace(self, *a, **k):
            return self.inner.workspace(*a, **k)

        @asynccontextmanager
        async def identity(self, *a, **k):
            async with self.inner.identity(*a, **k) as q:
                yield Guard(q)
    attempts: list = []
    try:
        await dialer.dial_once(Wrapped(db), Live(), s, None, now=T.mon(19), attempts=attempts)
        raised = None
    except ConnectionError as exc:
        raised = exc
    check("Vobiz accepted the call, then the queue update failed: dial_once raises as before, and the attempt that really happened is in the list",
          isinstance(raised, ConnectionError) and len(attempts) == 1 and attempts[0].status == "succeeded", (raised, attempts))
    await write(db, attempts)
    check("and it is written after the pass", len(runs(urls, oid)) == 1)


async def rules_and_equivalence(urls, db, s, ws, emp) -> None:
    print("\nthe rule that scheduled the call, and when it was due, are read from its queue row")
    rec_before = len(runs(urls))
    made = {}
    for purpose, cap in (("reminder", "schedule.visit_reminder"), ("campaign", "worker.dialer"), ("callback", "schedule.callback_at_agreed_time"),
                         ("pipeline", "schedule.pipeline_follow_ups")):
        try:
            extra = {"reminder": ", appointment_at", "pipeline": ", pipeline_step", "campaign": ""}.get(purpose, "")
            vals = {"reminder": ", now() + interval '1 day'", "pipeline": ", 'first_call'", "campaign": ""}.get(purpose, "")
            made[purpose] = T.db(urls, f"INSERT INTO outbound_calls (workspace_id, to_number, purpose, status, due_at, consent_at, consent_said{extra}) VALUES"
                                       f" (%s, %s, %s, 'calling', now() - interval '3 hours', now(), 'x'{vals}) RETURNING id", ws, f"+9198000{next(NUMBERS):05d}", purpose)[0][0]
        except psycopg.Error as exc:   # a purpose that needs more of the queue row than this fixture builds
            made[purpose] = None
            print(f"    (not built: {purpose}: {type(exc).__name__})")
    attempts = [task_runs.TaskRun.build(ws, "worker.dialer", "succeeded", time.time(), 5, "outbound_call", subject_id=oid, attempt_no=1,
                                        summary="Vobiz accepted the call (try 1)", key=f"try:{oid}:1", resolve="outbound_call") for oid in made.values() if oid]
    await write(db, attempts)
    for purpose, cap in (("reminder", "schedule.visit_reminder"), ("campaign", "worker.dialer"), ("callback", "schedule.callback_at_agreed_time"),
                         ("pipeline", "schedule.pipeline_follow_ups")):
        if made.get(purpose):
            row = runs(urls, str(made[purpose]))
            check(f"a '{purpose}' call is recorded under {cap}, with the time it was due", len(row) == 1 and row[0][0] == cap and row[0][6] is not None, row)
    ghost = task_runs.TaskRun.build(ws, "worker.dialer", "succeeded", time.time(), 5, "outbound_call", subject_id="00000000-0000-0000-0000-0000000000aa", attempt_no=1,
                                    summary="Vobiz accepted the call (try 1)", key="try:ghost:1", resolve="outbound_call")
    rec = await write(db, [ghost])
    check("a queue row already pruned: the attempt is still recorded, under the dialler, with no due time", rec.written == 1 and runs(urls, "00000000-0000-0000-0000-0000000000aa")[0][0] == "worker.dialer"
          and runs(urls, "00000000-0000-0000-0000-0000000000aa")[0][6] is None)
    del rec_before

    print("\nthe flag off, or the list on: the queue and what dial_once returns are the same")
    result = {}
    for label, use_list in (("flag off (no list)", False), ("flag on (a list)", True)):
        states, shape, placed = [], [], 0
        for hour, fail in ((15, None), (16, dialer.NotPlaced("Vobiz would not place the call (HTTP 400)", retry=False)), (17, dialer.Unclear("Vobiz did not answer"))):
            oid, _ = new_lead(urls, ws, emp)   # (a business is called one call at a time: one lead, one pass)
            calls = Live(fail=[fail])
            attempts = [] if use_list else None
            out = await dialer.dial_once(db, calls, s, None, now=T.mon(hour, 30 if use_list else 0), attempts=attempts)
            states.append(domain(urls, oid)[:2] + (domain(urls, oid)[3],))
            shape += sorted(re.sub(r"[0-9a-f]{8}-[0-9a-f-]+|mock-[0-9a-f-]+|Vobiz request [0-9a-f]+", "ID", what) for _, what in out)
            placed += len(calls.placed)
        result[label] = (states, shape, placed)
    check("(and the pass really did work: one placed, one given up, one unclear, in each)", all({st[0] for st in result[k][0]} == {"calling", "gave_up"} and result[k][2] == 1 for k in result), result)
    check("the same three rows end in the same states, with the same return strings and the same requests sent", result["flag off (no list)"] == result["flag on (a list)"], result)


def privacy_and_registry(urls) -> None:
    print("\nwhat the table holds, and what the registry says")
    dump = repr(T.db(urls, "SELECT * FROM task_runs"))
    dialled = [r[0] for r in T.db(urls, "SELECT to_number FROM outbound_calls")] + [r[0] for r in T.db(urls, "SELECT from_number FROM outbound_calls WHERE from_number <> ''")]
    leaked = [n for n in dialled if n.lstrip("+") in dump or n in dump]
    check("no phone number we dialled or dialled from, address, provider message or planted secret is anywhere in task_runs",
          len(dialled) > 5 and not leaked and not any(p in dump for p in ("PLANTED", "sk-", "a@b.example", "9876543210", "mock-", "request_uuid")), leaked)
    claims = {e.id for e in capabilities.ENTRIES if "task_runs" in e.records_in}
    dialer_four = {"worker.dialer", "schedule.callback_at_agreed_time", "schedule.visit_reminder", "schedule.pipeline_follow_ups"}
    check("the registry says the four dialer capabilities are noted in task_runs, and its claims are exactly the ones hooked so far",
          dialer_four <= claims and claims == set(task_runs.HOOKED) and claims <= set(task_runs.CAPABILITIES), claims)
    check("each says what is and is not recorded", all("a claim is not an attempt" in capabilities.REGISTRY[c].tracking for c in dialer_four))


async def real_loop(urls, ws, emp) -> None:
    print("\nthe real dashboard loop")
    saved = dialer.DIAL_EVERY_S
    dialer.DIAL_EVERY_S = 0.2
    results = {}
    try:
        for flag in ("0", "1"):
            oid, _ = new_lead(urls, ws, emp, due=T.mon(10))
            calls = Live()
            calls.mode = "mock"   # (so that the app builds no wallet guard, which a live line with no Vobiz keys would; it is live again below)
            app = create_app(settings(urls.dashboard, OUTBOUND="mock", DASHBOARD_URL="https://app.example", OUTBOUND_ANSWER_URL=T.ANSWER, TASK_RUNS=flag), calls=calls,
                             watch_numbers=False, watch_wallets=False, watch_releases=False, watch_notices=False, watch_whatsapp=False, watch_pipeline=False, watch_losses=False)
            calls.mode = "live"
            # dial_once reads the real clock here: the lead is due on a past Monday, so the pass needs the business hours; the loop is
            # exercised through a patched clock instead
            real = dialer.dial_once

            async def at_monday(*a, **k):
                k["now"] = T.mon(11)
                return await real(*a, **k)
            dialer.dial_once = at_monday
            try:
                with TestClient(app) as client:
                    await asyncio.sleep(1.5)
                    placed = bool(calls.placed)
                    active = task_runs.active()
            finally:
                dialer.dial_once = real
            results[flag] = (placed, domain(urls, oid)[:2], len(runs(urls, oid)), active is not None)
    finally:
        dialer.DIAL_EVERY_S = saved
    check("flag off: the call is placed, the row is claimed, no recorder, no attempt row", results["0"] == (True, ("calling", 1), 0, False), results["0"])
    check("flag on: the same call placed, the same row state, one attempt recorded after the pass, a recorder installed", results["1"] == (True, ("calling", 1), 1, True), results["1"])


async def isolation(urls, ws, emp) -> None:
    print("\na locked or missing table never touches the dialler")
    db = Database(urls.dashboard)
    await db.open()
    s = T.dial_settings(urls)
    try:
        locker = psycopg.connect(urls.admin, autocommit=False)
        locker.execute("LOCK TABLE task_runs IN ACCESS EXCLUSIVE MODE")
        oid, _ = new_lead(urls, ws, emp)
        began = time.perf_counter()
        attempts, exc, out = await one_pass(urls, db, s, Live(), T.mon(17))
        took = (time.perf_counter() - began) * 1000
        rec = Recorder(db, flush_timeout_s=0.4)
        began = time.perf_counter()
        rec.submit(attempts)
        submit_ms = (time.perf_counter() - began) * 1000
        check("table locked: the call is placed and the pass returns normally; handing the attempt over takes no time at all", exc is None and domain(urls, oid)[:2] == ("calling", 1) and submit_ms < 20, (exc, submit_ms))
        await asyncio.sleep(0.8)
        check("the write times out after the pass and is counted, the attempt dropped, nothing raised", rec.batches_failed == 1 and rec.dropped_failed == 1 and rec.written == 0, rec.stats())
        await asyncio.to_thread(lambda: (locker.rollback(), locker.close()))
        with psycopg.connect(urls.admin, autocommit=True) as c:
            c.execute(OVERRIDE + (ROOT / "docs" / "TASK_RUNS_ROLLBACK.sql").read_text(encoding="utf-8"))
        oid, _ = new_lead(urls, ws, emp)
        attempts, exc, out = await one_pass(urls, db, s, Live(), T.mon(18))
        rec = await write(db, attempts)
        check("table gone: the call is placed, the pass is normal, the attempt is dropped and counted", exc is None and domain(urls, oid)[:2] == ("calling", 1) and rec.dropped_failed == 1, rec.stats())
        with psycopg.connect(urls.admin, autocommit=True) as c:
            c.execute((ROOT / "dashboard" / "migrations" / "0085_task_runs.sql").read_text(encoding="utf-8"))
    finally:
        await db.close()


def cost() -> None:
    print("\nwhat the hook costs on the pass (measured here)")
    row = {"id": "11111111-2222-3333-4444-555555555555", "workspace_id": "66666666-7777-8888-9999-000000000000", "attempts": 1}
    now = T.mon(11)
    n = 20000
    attempts: list = []
    began = time.perf_counter()
    for _ in range(n):
        dialer.note_attempt(attempts, Live(), row, now, 1.7e9, time.monotonic(), None)
    on_us = (time.perf_counter() - began) / n * 1e6
    began = time.perf_counter()
    for _ in range(n):
        dialer.note_attempt(None, Live(), row, now, 1.7e9, time.monotonic(), None)
    off_us = (time.perf_counter() - began) / n * 1e6
    print(f"    noting one attempt: {on_us:.1f} microseconds with the flag on, {off_us:.2f} off; a call takes a network round trip to Vobiz (tens to hundreds of milliseconds)")
    check("a few microseconds per placed call, nothing when off", on_us < 100 and off_us < 5 and len(attempts) == n, (on_us, off_us))


def main() -> None:
    with throwaway_database() as urls:
        ws, emp = T.business(urls, "Dial Solar", "+918047090003")
        s = T.dial_settings(urls)

        async def go():
            db = Database(urls.dashboard)
            await db.open()
            try:
                await outcomes(urls, db, s, ws, emp)
                await not_attempts(urls, db, s, ws, emp)
                await rules_and_equivalence(urls, db, s, ws, emp)
                privacy_and_registry(urls)
            finally:
                await db.close()
            await real_loop(urls, ws, emp)
            await isolation(urls, ws, emp)
        asyncio.run(go())
        cost()
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
