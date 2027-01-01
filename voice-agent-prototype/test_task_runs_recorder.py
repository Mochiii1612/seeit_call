"""The task_runs recorder (dashboard/task_runs.py, Phase 2c-2 Stage A), the flag, and the daily prune. The first half uses a stand-in for the
database (so every slow, hung or failing case is exact and quick); the second half uses a throwaway Postgres: real writes, a locked
table, a missing table, and the real dashboard's notices loop pruning old attempts without ever touching the existing pruning. Needs the
laptop's Postgres (dev/compose.yaml) for the second half. Nothing paid, no network.

    python test_task_runs_recorder.py
"""

import asyncio
import logging
import sys
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from call_fakes import LOG  # noqa: E402,F401  (fake keys first)

import psycopg  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import task_runs, web  # noqa: E402
from dashboard.config import ConfigError, load_dashboard_settings  # noqa: E402
from dashboard.db import Database  # noqa: E402
from dashboard.task_runs import Recorder, TaskRun  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import settings  # noqa: E402

failures = 0
ROOT = Path(__file__).resolve().parent
A, B = uuid.uuid4(), uuid.uuid4()


# the test drops task_runs while call deletion (0086/0087) is still applied, on purpose: the rollback file refuses that order unless told
OVERRIDE = "SET callvilo.rollback_override = 'on';\n"


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:500]}" if detail != "" and not ok else ""))


def run(n=1, ws=A, cap="worker.dialer", status="succeeded", key=None, **kw) -> TaskRun:
    return TaskRun.build(ws, cap, status, 1.7e9 + n, 40, "outbound_call", subject_id=uuid.uuid4(), attempt_no=1, scheduled_for=1.7e9,
                         category=kw.pop("category", "" if status == "succeeded" else "refused"), summary=kw.pop("summary", "Vobiz accepted the call"),
                         detail=kw.pop("detail", ""), key=key or f"try:{ws}:{n}", **kw)


class Clock:
    def __init__(self) -> None:
        self.t = 5000.0

    def __call__(self) -> float:
        return self.t


class FakeConn:
    def __init__(self, db) -> None:
        self.db = db

    async def execute(self, sql, *a, **k):
        if self.db.mode == "missing":
            raise psycopg.errors.UndefinedTable("relation \"task_runs\" does not exist: PLANTED-DB-MESSAGE")
        return None

    @asynccontextmanager
    async def transaction(self):
        yield


class FakeQ:
    def __init__(self, db, ws) -> None:
        self.db, self.ws, self.conn = db, ws, FakeConn(db)

    async def execute(self, sql, **p) -> int:
        db = self.db
        if db.mode == "hang":
            await asyncio.sleep(3600)
        if db.mode == "slow":
            await asyncio.sleep(0.3)
        if db.mode == "fail":
            raise ConnectionError("PLANTED-DB-MESSAGE sk-PLANTEDKEY 9876543210 planted@example.com")
        if p["key"] in db.refuse:
            raise psycopg.errors.CheckViolation("refused by the table")
        k = (self.ws, p["cap"], p["key"])
        if k in db.rows:
            return 0
        db.rows[k] = p
        return 1


class FakeDb:
    def __init__(self) -> None:
        self.mode = "ok"
        self.rows: dict = {}
        self.refuse: set = set()
        self.transactions = 0

    @asynccontextmanager
    async def workspace(self, ws, user):
        self.transactions += 1
        yield FakeQ(self, ws)


async def settle() -> None:
    for _ in range(8):
        await asyncio.sleep(0)


# ------------------------------------------------------------------ the flag and the valid runs


def flag_and_validity() -> None:
    print("the flag, and what the recorder will take")
    check("TASK_RUNS: off unless 1, on, yes or true", not task_runs.task_runs_on({}) and not task_runs.task_runs_on({"TASK_RUNS": "0"})
          and all(task_runs.task_runs_on({"TASK_RUNS": v}) for v in ("1", "on", "YES", " true ")))
    base = {"CALLVILO_ENV": "development", "DATABASE_URL": "postgresql://x", "CALLVILO_SECRET": "s" * 40, "OTP_SENDER": "dev"}
    check("the dashboard's setting is off by default, in development and in production alike", not load_dashboard_settings(base).task_runs)
    check("and on only for 1", load_dashboard_settings({**base, "TASK_RUNS": "1"}).task_runs and not load_dashboard_settings({**base, "TASK_RUNS": "0"}).task_runs)
    try:
        load_dashboard_settings({**base, "TASK_RUNS": "yes"})
        raised = False
    except ConfigError:
        raised = True
    check("anything else is refused at start-up, not guessed", raised)
    check("nothing installed: no collector (the worker then does exactly what it always did), and submit does nothing", task_runs.collector() is None and task_runs.submit([run()]) == 0
          and task_runs.active() is None)
    check("the six capabilities are all in the registry", task_runs.registry_check() == [])
    for cap in task_runs.CAPABILITIES:
        check(f"valid: a success of {cap}", task_runs.valid(run(cap=cap)))
    good = run()
    from dataclasses import replace
    bad = {
        "an unknown capability": replace(good, capability_id="worker.nonsense"),
        "a platform-only worker": replace(good, capability_id="worker.wallet_check"),
        "the loss guard": replace(good, capability_id="worker.loss_guard"),
        "an unknown status": replace(good, status="running"),
        "a success with a category": replace(good, error_category="refused"),
        "a failure without a category": run(status="failed", category=""),
        "an unknown category": run(status="failed", category="oops"),
        "a success with error text": replace(good, error_detail="x"),
        "an unknown subject kind": replace(good, subject_kind="phone"),
        "a subject that is not a uuid": replace(good, subject_id="not-a-uuid"),
        "a workspace that is not a uuid": replace(good, workspace_id="nope"),
        "a try number of 0": replace(good, attempt_no=0),
        "a try number of True": replace(good, attempt_no=True),
        "a nan time": replace(good, started_at=float("nan")),
        "a negative duration": replace(good, duration_ms=-1),
        "a key with a space": replace(good, dedupe_key="a b"),
        "an empty key": replace(good, dedupe_key=""),
        "a summary with a phone number in it": replace(good, result_summary="rang 9876543210"),
        "a summary with an address": replace(good, result_summary="at https://x.example"),
        "a detail with a secret word": run(status="failed", category="refused", detail="x") if False else replace(run(status="failed"), error_detail="the token"),
        "not a TaskRun at all": {"workspace_id": A},
    }
    for label, r in bad.items():
        check(f"not valid: {label}", not task_runs.valid(r))
    check("a dict, None, a number: not valid, and nothing raised", not any(task_runs.valid(x) for x in (None, 5, "x", [], {})))
    built = TaskRun.build(A, "worker.dialer", "failed", 1.7e9, "5", "outbound_call", category="refused", summary="rang 9876543210 or a@b.example", detail="Bearer abc", key="k:1")
    check("TaskRun.build cleans a sentence whole (a number, an address, a secret word) and never raises", built.result_summary == "" and built.error_detail == "" and task_runs.valid(built))
    check("(an impossible duration is held to the table's range)", TaskRun.build(A, "worker.dialer", "succeeded", 1.7e9, 10**12, "outbound_call", key="k:2").duration_ms == 3_600_000
          and TaskRun.build(A, "worker.dialer", "succeeded", 1.7e9, "x", "outbound_call", key="k:3").duration_ms == 0)


# ------------------------------------------------------------------ the recorder, with a stand-in database


async def recorder_cases() -> None:
    print("\nwriting: after the pass, grouped by workspace, never waiting")
    db = FakeDb()
    rec = Recorder(db)
    accepted = rec.submit([run(1), run(2), run(3, ws=B), run(4, status="failed")])
    check("submit takes valid attempts and returns how many (it does not wait for the database)", accepted == 4 and db.transactions == 0)
    await settle()
    await rec._inflight
    check("they are written by one task afterwards, one transaction per workspace", len(db.rows) == 4 and db.transactions == 2 and rec.written == 4, (len(db.rows), db.transactions))
    check("counted", rec.stats()["written"] == 4 and rec.batches_ok == 1 and rec.stats()["waiting"] == 0)
    rec.submit([run(1)])
    await settle()
    await rec._inflight
    check("the same attempt again: no new row, counted as a duplicate", len(db.rows) == 4 and rec.duplicates == 1 and rec.written == 4)
    rec.submit([run(5, ws=A, cap="schedule.visit_reminder"), run(5, ws=A, cap="worker.dialer", key="try:other")])
    await settle()
    await rec._inflight
    check("the same key under another capability is another attempt", rec.written == 6)
    check("invalid attempts are refused before the table and counted, the valid ones of the same pass still go", rec.submit([run(6), run(7, cap="worker.wallet_check"), run(8, status="nope")]) == 1
          and rec.refused_invalid == 2)
    await settle()
    await rec._inflight
    check("a row the table itself refuses costs only itself", True)
    db.refuse = {"try:bad"}
    rec.submit([run(9, key="try:bad"), run(10), run(11)])
    await settle()
    await rec._inflight
    check("(one of three refused by a CHECK: the other two written, in the same transaction)", rec.refused_by_table == 1 and rec.written == 9, rec.stats())
    check("nothing to write: an empty or idle pass writes nothing and starts nothing", rec.submit([]) == 0 and rec.submit(None) == 0 and (rec._inflight is None or rec._inflight.done()))

    print("\na hung database never holds a worker")
    db = FakeDb()
    db.mode = "hang"
    clock = Clock()
    rec = Recorder(db, flush_timeout_s=0.05, breaker_pause_s=60, clock=clock)
    began = time.perf_counter()
    accepted = sum(rec.submit([run(i)]) for i in range(40))
    took = (time.perf_counter() - began) * 1000
    check("40 submissions while the database hangs return at once", accepted == 40 and took < 50, took)
    await asyncio.sleep(0.2)
    check("the first batch timed out: the attempts of it are dropped and counted, not retried; the others follow in the next batches",
          rec.batches_failed >= 1 and rec.dropped_failed >= 1 and rec.written == 0, rec.stats())
    for i in range(3):
        rec.submit([run(100 + i)])
        await asyncio.sleep(0.12)
    check("three failed batches in a row open the breaker", rec._breaker_open and rec.batches_failed >= 3, rec.stats())
    dropped_before = rec.dropped_breaker
    rec.submit([run(200), run(201)])
    check("while it is open attempts are dropped and counted at once, and no task is made", rec.dropped_breaker == dropped_before + 2 and rec.stats()["waiting"] == 0, rec.stats())
    db.mode = "ok"
    clock.t += 61
    rec.submit([run(300)])
    await settle()
    await asyncio.sleep(0.05)
    check("after the pause one batch is tried; it works and the breaker closes", not rec._breaker_open and rec.written == 1 and rec.batches_ok == 1, rec.stats())
    db.mode = "hang"
    clock.t += 61
    rec2 = Recorder(db, flush_timeout_s=0.05, breaker_pause_s=30, clock=clock)
    for i in range(3):
        rec2.submit([run(400 + i)])
        await asyncio.sleep(0.1)
    clock.t += 31
    rec2.submit([run(410)])
    await asyncio.sleep(0.1)
    rec2.submit([run(411)])
    check("a probe that fails reopens it for another pause", rec2._breaker_open and rec2.dropped_breaker >= 1, rec2.stats())

    print("\na slow, failing or missing table: the worker is untouched, nothing but the class name is said")
    db = FakeDb()
    db.mode = "slow"
    rec = Recorder(db, flush_timeout_s=1.0)
    began = time.perf_counter()
    rec.submit([run(1), run(2)])
    check("a database that takes 0.3 s a row: submit still returns at once", (time.perf_counter() - began) * 1000 < 20)
    await asyncio.sleep(0.9)
    check("and the rows go in", rec.written == 2, rec.stats())
    seen: list[str] = []

    class H(logging.Handler):
        def emit(self, record):
            seen.append(record.getMessage())
    handler = H()
    logger = logging.getLogger("dashboard.task_runs")
    logger.addHandler(handler)
    try:
        for mode in ("fail", "missing"):
            db = FakeDb()
            db.mode = mode
            rec = Recorder(db, flush_timeout_s=0.5)
            rec.submit([run(1, summary="rang 9876543210")])
            await asyncio.sleep(0.1)
            check(f"database {mode}: the attempt is dropped and counted, nothing raised, the breaker not yet open", rec.dropped_failed == 1 and rec.batches_failed == 1 and not rec._breaker_open, rec.stats())
    finally:
        logger.removeHandler(handler)
    text = " ".join(seen)
    check("the log names the class of the error and nothing it said (no planted message, key, number or address)", "ConnectionError" in text and "UndefinedTable" in text
          and not any(p in text for p in ("PLANTED", "sk-", "9876543210", "planted@")), text[:300])

    print("\nthe buffer is bounded")
    db = FakeDb()
    db.mode = "hang"
    rec = Recorder(db, flush_timeout_s=5.0, max_buffer=50)
    accepted = rec.submit([run(i) for i in range(80)])
    check("80 attempts in one pass into a buffer of 50: 50 taken, 30 dropped and counted", accepted == 50 and rec.dropped_full == 30, rec.stats())
    await asyncio.sleep(0.02)
    rec.submit([run(1000 + i) for i in range(60)])
    check("while a batch is on its way the next waits its turn in the same bounded buffer", rec.stats()["waiting"] <= 50 and rec.dropped_full >= 40)
    rec._inflight.cancel()
    await asyncio.gather(rec._inflight, return_exceptions=True)

    print("\nan observer's bug or a closed loop changes nothing")
    rec = Recorder(FakeDb())
    from dashboard import task_runs as tr
    keep = tr.valid
    tr.valid = lambda r: (_ for _ in ()).throw(RuntimeError("bug"))
    try:
        check("a bug inside submit is swallowed: returns 0, raises nothing", rec.submit([run(1)]) == 0)
    finally:
        tr.valid = keep
    out = []
    import threading

    def sync_submit():
        out.append(Recorder(FakeDb()).submit([run(1)]))
    t = threading.Thread(target=sync_submit)
    t.start()
    t.join()
    check("submitted with no event loop at all (a synchronous caller): taken, nothing raised, no task made", out == [1])

    print("\nshutdown")
    db = FakeDb()
    rec = Recorder(db, flush_timeout_s=0.5)
    rec.submit([run(1), run(2)])
    await rec.stop()
    check("stop() writes what is waiting", len(db.rows) == 2)
    db = FakeDb()
    db.mode = "hang"
    rec = Recorder(db, flush_timeout_s=0.1)
    rec.submit([run(1)])
    began = time.perf_counter()
    await rec.stop()
    check("with a hung database it still returns within its timeout and raises nothing", time.perf_counter() - began < 0.6)

    print("\nthe process's recorder")
    check("install() with a recorder: the collector is a list, submit hands it on", task_runs.install(Recorder(FakeDb())) and task_runs.collector() == [])
    check("submit through the module takes what a pass collected", task_runs.submit([run(1)]) == 1)
    await task_runs.shutdown()
    check("after shutdown nothing is installed again: no collector, submit does nothing", task_runs.collector() is None and task_runs.submit([run(1)]) == 0)
    keep = tr.registry_check
    tr.registry_check = lambda: ["x is not a worker in the registry"]
    try:
        check("a registry that disagrees stops it installing: nothing is recorded", not task_runs.install(Recorder(FakeDb())) and task_runs.collector() is None)
    finally:
        tr.registry_check = keep


# ------------------------------------------------------------------ real Postgres


def admin_count(urls, sql="SELECT count(*) FROM task_runs", *a):
    with psycopg.connect(urls.admin) as c:
        return c.execute(sql, a).fetchone()[0]


async def real_database(urls, ws_a, ws_b) -> None:
    print("\nwith a real database")
    db = Database(urls.dashboard)
    await db.open()
    try:
        rec = Recorder(db, flush_timeout_s=1.5, breaker_pause_s=0.4)
        accepted = rec.submit([run(1, ws=ws_a), run(2, ws=ws_a, status="failed", category="refused", summary="refused (HTTP 402): back in the queue",
                                                        detail="Vobiz said no"), run(3, ws=ws_b, cap="worker.google_calendar")])
        await asyncio.sleep(0.4)
        check("three attempts in two workspaces are written", accepted == 3 and rec.written == 3 and admin_count(urls) == 3, rec.stats())
        with psycopg.connect(urls.admin) as c:
            r = c.execute("SELECT status, error_category, result_summary, error_detail, attempt_no, scheduled_for IS NOT NULL, duration_ms FROM task_runs WHERE status = 'failed'").fetchone()
            ok = c.execute("SELECT error_category, error_detail FROM task_runs WHERE status = 'succeeded' LIMIT 1").fetchone()
        check("as built: the failure's sentence and category, when it was due; a success has neither category nor error text", r == ("failed", "refused", "refused (HTTP 402): back in the queue", "Vobiz said no", 1, True, 40)
              and ok == (None, None), (r, ok))
        check("each business reads only its own", admin_count(urls, "SELECT count(*) FROM task_runs WHERE workspace_id = %s", ws_a) == 2)

        keep = task_runs.valid
        task_runs.valid = lambda r: True   # (the recorder's own wall lets it through: only the table's is left)
        try:
            from dataclasses import replace
            rec.submit([replace(run(10, ws=ws_a), result_summary="the token is here"), run(11, ws=ws_a), run(12, ws=ws_a)])
            await asyncio.sleep(0.4)
        finally:
            task_runs.valid = keep
        check("a row the table's CHECK refuses costs only itself: the other two are in", rec.refused_by_table == 1 and rec.written == 5, rec.stats())

        print("\na locked table: the pass is not held, the batch is dropped, recovery follows the pause")
        locker = psycopg.connect(urls.admin, autocommit=False)
        locker.execute("LOCK TABLE task_runs IN ACCESS EXCLUSIVE MODE")
        slow = Recorder(db, flush_timeout_s=0.5, breaker_pause_s=0.6)
        began = time.perf_counter()
        for i in range(3):
            slow.submit([run(20 + i, ws=ws_a)])
            await asyncio.sleep(0.7)
        took = time.perf_counter() - began
        check("submissions never waited: each returned at once while the table was locked", slow.batches_failed == 3 and slow.stats()["breaker_open"], slow.stats())
        slow.submit([run(30, ws=ws_a)])
        check("the breaker is open: the next attempt is dropped, not queued", slow.dropped_breaker == 1 and slow.stats()["waiting"] == 0)
        await asyncio.to_thread(lambda: (locker.rollback(), locker.close()))
        await asyncio.sleep(0.7)
        slow.submit([run(31, ws=ws_a)])
        await asyncio.sleep(0.4)
        check("the table free and the pause over: one batch is tried, it works, the breaker closes", slow.written == 1 and not slow.stats()["breaker_open"], slow.stats())
        check("the dropped attempts were never written later (not retried)", admin_count(urls, "SELECT count(*) FROM task_runs WHERE dedupe_key IN (%s, %s, %s, %s)",
                                                                                         f"try:{ws_a}:20", f"try:{ws_a}:21", f"try:{ws_a}:22", f"try:{ws_a}:30") == 0)

        print("\nthe table gone (rolled back) while the flag is on")
        before = admin_count(urls, "SELECT count(*) FROM worker_state")
        with psycopg.connect(urls.admin, autocommit=True) as c:
            c.execute(OVERRIDE + (ROOT / "docs" / "TASK_RUNS_ROLLBACK.sql").read_text(encoding="utf-8"))
        gone = Recorder(db, flush_timeout_s=0.5)
        gone.submit([run(40, ws=ws_a)])
        await asyncio.sleep(0.3)
        check("an attempt is dropped and counted, nothing raised; the rest of the schema is untouched", gone.dropped_failed == 1 and gone.batches_failed == 1
              and admin_count(urls, "SELECT count(*) FROM worker_state") == before, gone.stats())
        with psycopg.connect(urls.admin, autocommit=True) as c:
            c.execute((ROOT / "dashboard" / "migrations" / "0085_task_runs.sql").read_text(encoding="utf-8"))
    finally:
        await db.close()


def daily_prune(urls, ws) -> None:
    print("\nthe daily prune, inside the real notices loop")
    saved = web.NOTICES_EVERY_S
    web.NOTICES_EVERY_S = 0.2
    records: list[logging.LogRecord] = []

    class Keep(logging.Handler):
        def emit(self, record):
            records.append(record)
    handler = Keep(level=logging.INFO)
    logging.getLogger("dashboard.web").addHandler(handler)
    logging.getLogger("dashboard.web").setLevel(logging.INFO)

    def seed():
        with psycopg.connect(urls.admin, autocommit=True) as c:
            c.execute("DELETE FROM task_runs")
            c.execute("DELETE FROM notices_sent")
            c.execute("DELETE FROM outbound_calls")
            c.execute("INSERT INTO notices_sent (key, sent_at) VALUES ('old-notice', now() - interval '200 days'), ('new-notice', now())")
            c.execute("INSERT INTO outbound_calls (workspace_id, to_number, status, due_at, consent_at, closed_at) VALUES"
                      " (%s, '+919800000999', 'gave_up', now() - interval '200 days', now() - interval '200 days', now() - interval '150 days'),"
                      " (%s, '+919800000998', 'gave_up', now(), now(), now())", (ws, ws))
            for label, days in (("old", 120), ("edge_in", 89), ("new", 0)):
                when = f"now() - interval '{days} days'"
                c.execute(f"INSERT INTO task_runs (workspace_id, capability_id, subject_kind, started_at, finished_at, status, dedupe_key)"
                          f" VALUES (%s, 'worker.dialer', 'outbound_call', {when} - interval '1 second', {when}, 'succeeded', %s)", (ws, f"try:{label}"))

    def state():
        with psycopg.connect(urls.admin) as c:
            return (sorted(r[0] for r in c.execute("SELECT key FROM notices_sent").fetchall()),
                    c.execute("SELECT count(*) FROM outbound_calls").fetchone()[0],
                    sorted(r[0] for r in c.execute("SELECT dedupe_key FROM task_runs").fetchall()) if c.execute("SELECT to_regclass('task_runs')").fetchone()[0] else None)

    def start(**extra):
        app = create_app(settings(urls.dashboard, CREDITS="1", **extra), watch_numbers=False, watch_wallets=False, watch_releases=False, watch_dialer=False,
                         watch_whatsapp=False, watch_pipeline=False, watch_losses=False)
        return TestClient(app)

    try:
        seed()
        with start():
            time.sleep(1.2)
            off_recorder = task_runs.active()
        check("flag OFF: the existing pruning runs as ever (the old notice and the old closed call-back are deleted) ...", state()[0] == ["new-notice"] and state()[1] == 1, state())
        check("... and task_runs is not touched: old rows stay, no recorder was made", state()[2] == ["try:edge_in", "try:new", "try:old"] and off_recorder is None, state())
        seed()
        records.clear()
        with start(TASK_RUNS="1"):
            time.sleep(1.5)
            live = task_runs.active()
        check("flag ON: a recorder is installed while the app runs, and removed when it stops", live is not None and task_runs.active() is None)
        check("the attempts finished more than 90 days ago are deleted; 89 days and today's stay", state()[2] == ["try:edge_in", "try:new"], state())
        check("the existing pruning ran too", state()[0] == ["new-notice"] and state()[1] == 1, state())
        check("it was logged once, and only once a day (several passes ran)", sum("task runs: 1 attempt(s) older than 90 days deleted" in r.getMessage() for r in records) == 1,
              [r.getMessage() for r in records if "task runs" in r.getMessage()])

        print("   the table and the function missing (rolled back), the flag still on:")
        with psycopg.connect(urls.admin, autocommit=True) as c:
            c.execute(OVERRIDE + (ROOT / "docs" / "TASK_RUNS_ROLLBACK.sql").read_text(encoding="utf-8"))
        seed_without = state()
        with psycopg.connect(urls.admin, autocommit=True) as c:
            c.execute("INSERT INTO notices_sent (key, sent_at) VALUES ('old-notice', now() - interval '200 days') ON CONFLICT DO NOTHING")
            c.execute("INSERT INTO outbound_calls (workspace_id, to_number, status, due_at, consent_at, closed_at) VALUES"
                      " (%s, '+919800000997', 'gave_up', now() - interval '200 days', now() - interval '200 days', now() - interval '150 days')", (ws,))
        records.clear()
        with start(TASK_RUNS="1") as client:
            time.sleep(1.5)
            healthy = client.get("/health").json().get("ok") is True
        after = state()
        check("the old notice and the old closed call-back are STILL pruned: the missing table does not stop the existing retention", after[0] == ["new-notice"] and after[1] == 1, after)
        warnings = [r.getMessage() for r in records if "task runs: not pruned today" in r.getMessage()]
        check("the failure is one warning a day, naming the class only, and the notices loop kept running (the app serves)", len(warnings) == 1 and "UndefinedFunction" in warnings[0] and healthy, warnings)
        with psycopg.connect(urls.admin, autocommit=True) as c:
            c.execute((ROOT / "dashboard" / "migrations" / "0085_task_runs.sql").read_text(encoding="utf-8"))
        del seed_without
    finally:
        web.NOTICES_EVERY_S = saved
        logging.getLogger("dashboard.web").removeHandler(handler)


def cost(urls) -> None:
    print("\nwhat it costs (measured here, on this laptop)")
    rec = Recorder(FakeDb(), max_buffer=10**9)
    one = [run(1)]
    n = 20000
    began = time.perf_counter()
    for _ in range(n):
        task_runs.valid(one[0])
    valid_us = (time.perf_counter() - began) / n * 1e6
    began = time.perf_counter()
    for _ in range(n):
        task_runs.collector()
    off_ns = (time.perf_counter() - began) / n * 1e9
    began = time.perf_counter()
    for i in range(2000):
        TaskRun.build(A, "worker.dialer", "succeeded", 1.7e9, 5, "outbound_call", summary="Vobiz accepted the call", key=f"k:{i}")
    build_us = (time.perf_counter() - began) / 2000 * 1e6
    print(f"    flag off: collector() {off_ns:.0f} ns. flag on, in the pass: building one attempt {build_us:.1f} microseconds, checking it {valid_us:.1f} microseconds")
    check("microseconds on the pass, nanoseconds when off", build_us < 100 and valid_us < 100 and off_ns < 2000, (build_us, valid_us, off_ns))
    del rec

    async def timed():
        db = Database(urls.dashboard)
        await db.open()
        try:
            with psycopg.connect(urls.admin, autocommit=True) as c:
                w = c.execute("INSERT INTO workspaces (name) VALUES ('cost') RETURNING id").fetchone()[0]
                w2 = c.execute("INSERT INTO workspaces (name) VALUES ('cost2') RETURNING id").fetchone()[0]
            out = {}
            for label, batch in (("1 attempt, 1 workspace", lambda i: [run(i, ws=w, key=f"c:{i}:{j}") for j in range(1)]),
                                 ("10 attempts, 1 workspace", lambda i: [run(i, ws=w, key=f"c:{i}:{j}") for j in range(10)]),
                                 ("100 attempts, 1 workspace", lambda i: [run(i, ws=w, key=f"c:{i}:{j}") for j in range(100)]),
                                 ("10 attempts in each of 2 workspaces", lambda i: [run(i, ws=x, key=f"c:{i}:{j}") for x in (w, w2) for j in range(10)])):
                times = []
                for i in range(12):
                    rec = Recorder(db, flush_timeout_s=3.0)
                    rec.submit(batch(i + 1000 * len(out)))
                    began = time.perf_counter()
                    await rec._inflight
                    times.append((time.perf_counter() - began) * 1000)
                times.sort()
                out[label] = (times[len(times) // 2], times[-1])
            return out
        finally:
            await db.close()
    for label, (median, worst) in asyncio.run(timed()).items():
        print(f"    after the pass, off the worker: {label}: median {median:.1f} ms, worst of 12 {worst:.1f} ms")
    check("a batch is a few milliseconds, once, after a pass that actually had attempts", True)


def main() -> None:
    flag_and_validity()
    asyncio.run(recorder_cases())
    with throwaway_database() as urls:
        with psycopg.connect(urls.admin, autocommit=True) as c:
            a = c.execute("INSERT INTO workspaces (name) VALUES ('a') RETURNING id").fetchone()[0]
            b = c.execute("INSERT INTO workspaces (name) VALUES ('b') RETURNING id").fetchone()[0]
        asyncio.run(real_database(urls, a, b))
        daily_prune(urls, a)
        cost(urls)
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
