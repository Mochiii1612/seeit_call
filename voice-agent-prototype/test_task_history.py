"""Phase 2c-3: dashboard/task_history.py, the tenant-scoped read side of task_runs. Real PostgreSQL (a throwaway database), the real
dashboard role and its row-level security; rows are written directly for exact timestamps, plus a few through the real recorder.

  every hooked capability; succeeded, failed, uncertain and the other outcomes; filters; ordering and keyset pagination (ties, rows arriving
  between pages, both directions); timestamps; two workspaces and what a forged id or a borrowed cursor finds; missing records; a locked and
  a missing table; bad input (no database touched); nothing sensitive in what is returned; the registry; no writes; the cost of a page.
"""
import asyncio
import json
import re
import statistics
import sys
import time
import uuid
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path

warnings.filterwarnings("ignore")

import psycopg  # noqa: E402

from dashboard import task_history as th, task_runs  # noqa: E402
from dashboard.db import Database  # noqa: E402
from dashboard.task_runs import Recorder, TaskRun  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from voice_agent import capabilities  # noqa: E402

failures = 0
ROOT = Path(__file__).resolve().parent


_TOUCHES = re.compile(r"(ALTER\s+TABLE|DROP\s+TABLE|TRUNCATE|CREATE\s+POLICY\s+\w+\s+ON|DROP\s+POLICY\s+(IF\s+EXISTS\s+)?\w+\s+ON|CREATE\s+TRIGGER\s+\w+\s+\w+(\s+\w+)*\s+ON|DROP\s+TRIGGER\s+(IF\s+EXISTS\s+)?\w+\s+ON|GRANT\s[^;]*\sON|REVOKE\s[^;]*\sON)\s+(public\.)?task_runs\b", re.I)


# the test drops task_runs while call deletion (0086/0087) is still applied, on purpose: the rollback file refuses that order unless told
OVERRIDE = "SET callvilo.rollback_override = 'on';\n"


def later_migrations_changing_task_runs(folder) -> list[str]:
    """Migrations after 0086 that change task_runs' structure, policies, triggers or privileges (comments ignored). A later migration that only
    reads or updates its rows inside a function (0087's call deletion anonymises a deleted call's rows, under the owner right 0086 gave it) does not."""
    out = []
    for path in sorted(folder.glob("*.sql")):
        if path.name[:4] > "0086":
            text = "\n".join(line.split("--", 1)[0] for line in path.read_text(encoding="utf-8").splitlines())
            if _TOUCHES.search(text):
                out.append(path.name)
    return out
BASE = datetime(2026, 12, 1, 6, 0, 0, tzinfo=timezone.utc)
SEQ = iter(range(1, 10_000_000))


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:500]}" if detail != "" and not ok else ""))


def workspace(urls, name):
    with psycopg.connect(urls.admin, autocommit=True) as c:
        return c.execute("INSERT INTO workspaces (name) VALUES (%s) RETURNING id", (name,)).fetchone()[0]


def put(urls, ws, cap, kind, status="succeeded", category=None, *, at=BASE, subject=None, attempt=1, due=None, summary="done", detail=None, ms=120):
    """One row, straight into the table (finished at `at`)."""
    if status == "succeeded":
        category, detail = None, None
    with psycopg.connect(urls.admin, autocommit=True) as c:
        return c.execute(
            "INSERT INTO task_runs (workspace_id, capability_id, subject_kind, subject_id, attempt_no, scheduled_for, started_at, finished_at,"
            " duration_ms, status, error_category, result_summary, error_detail, dedupe_key) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)"
            " RETURNING id", (ws, cap, kind, subject, attempt, due, at - timedelta(milliseconds=ms), at, ms, status, category, summary, detail,
                              f"k:{next(SEQ)}")).fetchone()[0]


def clear(urls):
    with psycopg.connect(urls.admin, autocommit=True) as c:
        c.execute("DELETE FROM task_runs")


class Spy:
    """A database that counts how it is used (and can refuse to be used)."""

    def __init__(self, db, refuse=False):
        self.db, self.refuse, self.opened = db, refuse, 0

    def workspace(self, *a, **k):
        assert not self.refuse, "the database must not be touched for a question that is not valid"
        self.opened += 1
        return self.db.workspace(*a, **k)


async def every_capability(db, urls, ws) -> None:
    print("\nevery hooked capability, and every kind of outcome")
    clear(urls)
    ids = {}
    plan = [("worker.dialer", "outbound_call"), ("schedule.callback_at_agreed_time", "outbound_call"), ("schedule.visit_reminder", "outbound_call"),
            ("schedule.pipeline_follow_ups", "outbound_call"), ("worker.low_credit_emails", "credit_alert"), ("worker.google_calendar", "lead")]
    for i, (cap, kind) in enumerate(plan):
        ids[cap] = put(urls, ws, cap, kind, subject=uuid.uuid4(), at=BASE + timedelta(minutes=i), summary=f"{cap} done")
    page = await th.history(db, ws)
    got = {e.capability_id for e in page.items}
    check("one row per hooked capability, all six returned, newest first", page.ok and got == set(task_runs.HOOKED) == {c for c, _ in plan}
          and [e.capability_id for e in page.items] == [c for c, _ in reversed(plan)], [e.capability_id for e in page.items])
    names = {c.id: c.name for c in capabilities.ENTRIES}
    check("each carries its name in the capability registry, and a task identity of capability / subject kind / subject",
          all(e.capability == names[e.capability_id] and e.task_id == f"{e.capability_id}/{e.subject_kind}/{e.subject_id}" for e in page.items))
    check("the registry's six are described, in the table's order", [d.id for d in th.capabilities()] == list(task_runs.CAPABILITIES))

    clear(urls)
    sid = uuid.uuid4()
    outcomes = [("succeeded", None, "Google has the event"), ("failed", "refused", "the relay refused"), ("failed", "unclear", "outcome unknown"),
                ("failed", "provider_error", "an error answer"), ("failed", "token_revoked", "access refused"), ("failed", "send_failed", "not sent"),
                ("failed", "internal_error", "an error of ours"), ("failed", "no_recipient", "bad address"), ("timed_out", "timeout", "no answer"),
                ("skipped", "no_recipient", "no address"), ("cancelled", "internal_error", "stopped")]
    for i, (status, category, text) in enumerate(outcomes):
        put(urls, ws, "worker.low_credit_emails", "credit_alert", status, category, at=BASE + timedelta(minutes=i), summary=text, detail="class Boom" if status != "succeeded" else None)
    page = await th.history(db, ws, limit=50)
    seen = [(e.status, e.error_category) for e in reversed(page.items)]
    check("every status and category comes back exactly as stored, in order, nothing reclassified", seen == [(s, c) for s, c, _ in outcomes], seen)
    check("a success has no category and no detail; every other outcome says why", all((e.error_category is None and e.detail == "") == (e.status == "succeeded") for e in page.items))
    unclear = [e for e in page.items if e.uncertain]
    check("uncertain is the table's 'unclear' and nothing else: one row", len(unclear) == 1 and unclear[0].error_category == "unclear" and unclear[0].status == "failed")

    print("\nfilters")
    async def ask(**k):
        p = await th.history(db, ws, limit=50, **k)
        assert p.ok, p
        return p.items
    check("by status", {e.status for e in await ask(statuses=["timed_out", "skipped"])} == {"timed_out", "skipped"} and len(await ask(statuses="cancelled")) == 1)
    check("by category", {e.error_category for e in await ask(categories=["refused", "send_failed"])} == {"refused", "send_failed"})
    check("uncertain only / not uncertain", len(await ask(uncertain=True)) == 1 and len(await ask(uncertain=False)) == len(outcomes) - 1)
    check("by capability (none of this one's rows are the dialer's)", await ask(capabilities=["worker.dialer"]) == () and len(await ask(capabilities="worker.low_credit_emails")) == len(outcomes))
    check("by subject kind", len(await ask(subject_kind="credit_alert")) == len(outcomes) and await ask(subject_kind="lead") == ())
    check("combined: failed and uncertain", [e.error_category for e in await ask(statuses=["failed"], uncertain=True)] == ["unclear"])
    check("since is inclusive, until is exclusive, on the finish time", [e.summary for e in await ask(since=BASE + timedelta(minutes=9), until=BASE + timedelta(minutes=10))] == ["no address"]
          and len(await ask(since=BASE + timedelta(minutes=9))) == 2 and len(await ask(until=BASE)) == 0)
    subject = uuid.uuid4()
    put(urls, ws, "worker.google_calendar", "lead", subject=subject, at=BASE + timedelta(hours=1), attempt=1)
    put(urls, ws, "worker.google_calendar", "lead", "failed", "unclear", subject=subject, at=BASE + timedelta(hours=2), attempt=2, summary="outcome unknown")
    both = await ask(subject_kind="lead", subject_id=subject)
    check("by subject: both tries at one lead, newest first, with the same task identity", [e.attempt_no for e in both] == [2, 1] and len({e.task_id for e in both}) == 1, both)
    check("the subject id as text works too", len(await ask(subject_id=str(subject))) == 2)


async def ordering(db, urls, ws) -> None:
    print("\nordering and pagination")
    clear(urls)
    same = BASE + timedelta(hours=1)
    made = []
    for i in range(120):  # 12 distinct times, ten rows at each: the id breaks every tie
        made.append(put(urls, ws, "worker.dialer", "outbound_call", subject=uuid.uuid4(), at=same + timedelta(seconds=i // 10), attempt=1 + i % 3))
    walked, cursor, pages = [], None, 0
    while True:
        page = await th.history(db, ws, limit=25, cursor=cursor)
        assert page.ok
        walked += [e.id for e in page.items]
        pages += 1
        cursor = page.next_cursor
        if cursor is None:
            break
    check("a walk in pages of 25 reads every row once: 120 rows, no repeat, none missing, in 5 pages", len(walked) == 120 and len(set(walked)) == 120 and set(walked) == {str(i) for i in made} and pages == 5, (len(walked), pages))
    full = await th.history(db, ws, limit=200)
    check("newest first, by finish time, then id (descending); the walk and one big page agree", [e.id for e in full.items] == walked
          and all((a.finished_at, a.id) >= (b.finished_at, b.id) for a, b in zip(full.items, full.items[1:])))
    check("a page of exactly the rows left has no next page", (await th.history(db, ws, limit=120)).next_cursor is None and (await th.history(db, ws, limit=119)).next_cursor is not None)
    old = []
    cursor = None
    while True:
        page = await th.history(db, ws, limit=40, cursor=cursor, newest_first=False)
        old += [e.id for e in page.items]
        cursor = page.next_cursor
        if cursor is None:
            break
    check("oldest first is the exact reverse, paged the same way", old == walked[::-1], (len(old),))
    first = await th.history(db, ws, limit=10)
    for _ in range(5):  # attempts arrive between the two pages
        put(urls, ws, "worker.dialer", "outbound_call", subject=uuid.uuid4(), at=same + timedelta(hours=1))
    second = await th.history(db, ws, limit=10, cursor=first.next_cursor)
    check("rows that arrive between pages neither repeat nor shift what was already shown (the next page continues where the cursor was)",
          [e.id for e in first.items] + [e.id for e in second.items] == walked[:20])
    check("a limit over the maximum is cut to it; one is allowed", len((await th.history(db, ws, limit=10_000)).items) == min(125, th.MAX_LIMIT) and len((await th.history(db, ws, limit=1)).items) == 1)
    check("the default is 50", len((await th.history(db, ws)).items) == th.DEFAULT_LIMIT)

    print("\ntimestamps")
    clear(urls)
    due = BASE
    rid = put(urls, ws, "schedule.callback_at_agreed_time", "outbound_call", subject=uuid.uuid4(), at=BASE + timedelta(minutes=3, microseconds=123456), due=due, ms=1500)
    early = put(urls, ws, "schedule.visit_reminder", "outbound_call", subject=uuid.uuid4(), at=BASE - timedelta(minutes=1), due=BASE, ms=10)
    none = put(urls, ws, "worker.google_calendar", "workspace", subject=ws, at=BASE + timedelta(hours=1), due=None)
    page = await th.history(db, ws)
    by = {e.id: e for e in page.items}
    e = by[str(rid)]
    check("every time is a timezone-aware UTC datetime, started before finished, microseconds kept", all(x.tzinfo is not None and x.utcoffset() == timedelta(0) for x in (e.started_at, e.finished_at, e.scheduled_for))
          and e.started_at <= e.finished_at and e.finished_at.microsecond == 123456 and e.duration_ms == 1500)
    check("late_s is how long after it was due it finished; never negative; none when nothing was scheduled", e.late_s == 180 and by[str(early)].late_s == 0 and by[str(none)].late_s is None and by[str(none)].scheduled_for is None)
    d = e.as_dict()
    check("as_dict is plain JSON with ISO times ending in Z", json.loads(json.dumps(d))["finished_at"] == "2026-12-01T06:03:00.123456Z" and d["scheduled_for"] == "2026-12-01T06:00:00Z" and d["late_s"] == 180, d)
    check("a workspace-level attempt has the identity 'capability/workspace/id'", by[str(none)].task_id == f"worker.google_calendar/workspace/{ws}")


async def isolation(db, urls, ws, other) -> None:
    print("\ntwo businesses")
    clear(urls)
    mine = [put(urls, ws, "worker.dialer", "outbound_call", subject=uuid.uuid4(), at=BASE + timedelta(minutes=i)) for i in range(3)]
    theirs_subject = uuid.uuid4()
    theirs = [put(urls, other, "worker.dialer", "outbound_call", subject=theirs_subject if i == 0 else uuid.uuid4(), at=BASE + timedelta(minutes=10 + i)) for i in range(7)]
    a, b = await th.history(db, ws, limit=50), await th.history(db, other, limit=50)
    check("each business reads its own rows and no others", {e.id for e in a.items} == {str(i) for i in mine} and {e.id for e in b.items} == {str(i) for i in theirs})
    check("the other business's subject id finds nothing here (and an empty page is a successful one)", (await th.history(db, ws, subject_id=theirs_subject)).items == () and (await th.history(db, ws, subject_id=theirs_subject)).ok)
    check("the other business's run id finds nothing through get(); its own is found", (await th.get(db, ws, theirs[0])).items == () and (await th.get(db, ws, theirs[0])).ok
          and [e.id for e in (await th.get(db, ws, mine[0])).items] == [str(mine[0])])
    big = await th.history(db, other, limit=3)
    borrowed = await th.history(db, ws, limit=50, cursor=big.next_cursor)
    check("a cursor from the other business holds no workspace: used here it still shows only this business's rows", borrowed.ok and {e.id for e in borrowed.items} <= {str(i) for i in mine}, borrowed)
    check("a workspace id that does not exist, or a random one, reads nothing", (await th.history(db, uuid.uuid4())).items == () and (await th.history(db, uuid.uuid4())).ok)
    check("counts are per business", (await th.counts(db, ws)).total == 3 and (await th.counts(db, other)).total == 7)
    async with db.workspace(ws, None) as q:
        leak = await q.all("SELECT id FROM task_runs WHERE workspace_id <> %(ws)s")
    check("row security under the reader: the dashboard role, scoped to one business, cannot see the other's rows at all", leak == [])
    check("the reader never returns a workspace id or an internal dedupe key", all("workspace_id" not in e.as_dict() and "dedupe_key" not in e.as_dict() for e in a.items)
          and not any(k in json.dumps([e.as_dict() for e in a.items]) for k in (str(ws), str(other), "k:")))


async def missing_and_failures(db, urls, ws) -> None:
    print("\nmissing records")
    clear(urls)
    empty = await th.history(db, ws)
    check("no rows: an empty page that is ok, with no next page", empty.ok and empty.items == () and empty.next_cursor is None and empty.reason == "")
    check("an id that never existed is an empty page, ok", (await th.get(db, ws, uuid.uuid4())).ok and (await th.get(db, ws, uuid.uuid4())).items == ())
    c = await th.counts(db, ws)
    check("counts of nothing: zero, ok", c.ok and c.total == 0 and c.by_capability == {} and c.uncertain == 0)
    saved = task_runs.HOOKED
    put(urls, ws, "worker.dialer", "outbound_call", subject=uuid.uuid4())
    put(urls, ws, "worker.google_calendar", "lead", subject=uuid.uuid4())
    try:
        task_runs.HOOKED = frozenset({"worker.dialer"})
        shown = await th.history(db, ws)
        check("only hooked capabilities are read: a capability nothing records never appears, and cannot be asked for", [e.capability_id for e in shown.items] == ["worker.dialer"]
              and (await th.history(db, ws, capabilities=["worker.google_calendar"])).reason == "bad_request" and (await th.counts(db, ws)).total == 1)
    finally:
        task_runs.HOOKED = saved

    print("\nbad input never reaches the database")
    spy = Spy(db, refuse=True)
    bad = {"an unknown capability": dict(capabilities=["worker.wallet_checks"]), "a platform-only capability": dict(capabilities="schedule.retention"),
           "no capabilities at all": dict(capabilities=[]), "an unknown status": dict(statuses=["ok"]), "an unknown category": dict(categories=["boom"]),
           "an unknown subject kind": dict(subject_kind="call"), "a subject id that is not an id": dict(subject_id="12345"), "a limit of 0": dict(limit=0),
           "a limit that is text": dict(limit="10"), "a limit that is a boolean": dict(limit=True), "uncertain that is text": dict(uncertain="yes"),
           "a naive datetime": dict(since=datetime(2026, 1, 1)), "a time that is text": dict(until="2026-01-01"), "a cursor that is not ours": dict(cursor="not-a-cursor"),
           "a cursor that is huge": dict(cursor="A" * 5000), "a cursor with a bad id": dict(cursor=th.encode_cursor(BASE, uuid.uuid4())[:-4] + "!!!!"),
           "a capability list that is a number": dict(capabilities=5)}
    for label, kwargs in bad.items():
        page = await th.history(spy, ws, **kwargs)
        check(f"{label}: bad_request, no rows, nothing raised", not page.ok and page.reason == "bad_request" and page.items == ())
    check("a workspace that is not an id: bad_request", (await th.history(spy, "not-an-id")).reason == "bad_request" and (await th.get(spy, ws, "x")).reason == "bad_request"
          and (await th.counts(spy, ws, since=datetime(2026, 1, 1))).reason == "bad_request")

    print("\nthe database fails")
    put(urls, ws, "worker.dialer", "outbound_call", subject=uuid.uuid4())
    locker = psycopg.connect(urls.admin, autocommit=False)
    locker.execute("LOCK TABLE task_runs IN ACCESS EXCLUSIVE MODE")
    began = time.perf_counter()
    page = await th.history(db, ws)
    took = time.perf_counter() - began
    got, cnt = await th.get(db, ws, uuid.uuid4()), await th.counts(db, ws)
    locker.rollback()
    locker.close()
    check("the table locked: an empty page that says 'unavailable', within the read limit, nothing raised", not page.ok and page.reason == "unavailable" and page.items == () and took < th.READ_TIMEOUT_S + 1.0, (page, took))
    check("get and counts say the same", not got.ok and got.reason == "unavailable" and not cnt.ok and cnt.reason == "unavailable")
    check("and once the lock is gone the history is readable again (nothing stuck)", (await th.history(db, ws)).ok and len((await th.history(db, ws)).items) == 3)
    with psycopg.connect(urls.admin, autocommit=True) as c:
        c.execute(OVERRIDE + (ROOT / "docs" / "TASK_RUNS_ROLLBACK.sql").read_text(encoding="utf-8"))
    gone = await th.history(db, ws)
    check("the table missing (TASK_RUNS never migrated or rolled back): 'unavailable', not an error", not gone.ok and gone.reason == "unavailable" and gone.items == ())
    with psycopg.connect(urls.admin, autocommit=True) as c:
        c.execute((ROOT / "dashboard" / "migrations" / "0085_task_runs.sql").read_text(encoding="utf-8"))
    check("and readable again once it is back", (await th.history(db, ws)).ok)

    class Broken:
        def workspace(self, *a, **k):
            raise ConnectionError("the pool is closed: postgresql://user:hunter2@10.0.0.1/db")
    secret = await th.history(Broken(), ws)
    check("any other failure of the database layer is also 'unavailable', and its text is nowhere in the page", not secret.ok and secret.reason == "unavailable" and "hunter2" not in repr(secret))


async def real_rows_and_privacy(db, urls, ws) -> None:
    print("\nwhat is returned is safe, and rows written by the real recorder read back as written")
    clear(urls)
    rec = Recorder(db, flush_timeout_s=3.0)
    now = time.time()
    lead = uuid.uuid4()
    runs = [TaskRun.build(ws, "worker.google_calendar", "failed", now - 5, 840, "lead", subject_id=lead, attempt_no=2, category="unclear",
                          summary="outcome unknown (try 2 of 3): Google gave no answer, so the event may or may not have been added", detail="Unreachable",
                          key=f"event:{lead}:{int(now * 1e6)}"),
            TaskRun.build(ws, "worker.low_credit_emails", "failed", now - 3, 90, "credit_alert", category="refused",
                          summary="the mail relay refused it: owner@example.com +919876543210 sk-PLANTED", detail="password hunter2", key="credit:50000:2026-12-31"),
            TaskRun.build(ws, "worker.dialer", "succeeded", now - 1, 300, "outbound_call", subject_id=uuid.uuid4(), attempt_no=1, scheduled_for=now - 60,
                          summary="the provider accepted the call", key=f"try:{uuid.uuid4()}:{int(now * 1e6)}")]
    rec.submit(runs)
    if rec._inflight is not None:
        await rec._inflight
    page = await th.history(db, ws)
    by = {e.capability_id: e for e in page.items}
    check("three rows written by the recorder read back with the same status, category, try and subject", len(page.items) == 3 and by["worker.google_calendar"].status == "failed"
          and by["worker.google_calendar"].error_category == "unclear" and by["worker.google_calendar"].uncertain and by["worker.google_calendar"].attempt_no == 2
          and by["worker.google_calendar"].subject_id == str(lead) and by["worker.dialer"].status == "succeeded" and by["worker.dialer"].late_s is not None, page)
    dump = json.dumps([e.as_dict() for e in page.items])
    check("no address, number, secret or password reached the page (the recorder dropped those sentences whole; the table would refuse them)",
          not any(x in dump for x in ("owner@", "9876543210", "PLANTED", "hunter2", "sk-", "://")), dump)
    check("the fields are the closed set: no dedupe key, workspace id, event id, provider text", set(page.items[0].as_dict()) == set(th.TaskEvent.__dataclass_fields__)
          and "event:" not in dump and "credit:" not in dump and "cv" + lead.hex not in dump)
    row = {"id": uuid.uuid4(), "capability_id": "worker.dialer", "subject_kind": "outbound_call", "subject_id": None, "attempt_no": 1, "scheduled_for": None,
           "started_at": BASE, "finished_at": BASE, "duration_ms": 1, "status": "failed", "error_category": "refused",
           "result_summary": "called +919876543210 for owner@example.com via https://x.example sk-LIVE", "error_detail": "Bearer abcdef 12345678"}
    shown = th._event(row, {"worker.dialer": "Dial"})
    check("as a second wall, a sentence the table's rules would refuse is shown as empty even if it were stored", shown.summary == "" and shown.detail == "", shown)
    check("a row of a capability the reader does not read is dropped, not shown", th._event({**row, "capability_id": "worker.wallet_checks"}, {"worker.dialer": "Dial"}) is None)
    c = await th.counts(db, ws)
    check("counts: by capability and status, with the uncertain ones", c.ok and c.total == 3 and c.by_capability["worker.google_calendar"] == {"failed": 1} and c.by_capability["worker.dialer"] == {"succeeded": 1} and c.uncertain == 1, c)


async def cost(db, urls, ws) -> None:
    print("\nwhat a read costs (measured here, on this laptop)")
    clear(urls)
    caps = list(task_runs.CAPABILITIES)
    with psycopg.connect(urls.admin, autocommit=True) as c:
        c.execute("INSERT INTO task_runs (workspace_id, capability_id, subject_kind, subject_id, attempt_no, started_at, finished_at, duration_ms, status,"
                  " error_category, result_summary, dedupe_key) SELECT %s, (%s::text[])[1 + g %% 6], 'outbound_call', gen_random_uuid(), 1,"
                  " now() - (g || ' seconds')::interval - interval '1 second', now() - (g || ' seconds')::interval, 100,"
                  " CASE WHEN g %% 5 = 0 THEN 'failed' ELSE 'succeeded' END, CASE WHEN g %% 5 = 0 THEN 'unclear' END, 'done', 'bulk:' || g"
                  " FROM generate_series(1, 20000) g", (ws, caps))
        c.execute("ANALYZE task_runs")
    spy = Spy(db)
    times = []
    for _ in range(25):
        began = time.perf_counter()
        page = await th.history(spy, ws)
        times.append((time.perf_counter() - began) * 1000)
    page_ms = statistics.median(times)
    check("a page is one database transaction (one query for the rows, with limit + 1 to know there is more)", spy.opened == 25 and len(page.items) == 50 and page.next_cursor, (spy.opened, len(page.items)))
    walk = []
    cursor = page.next_cursor
    for _ in range(10):
        began = time.perf_counter()
        nxt = await th.history(db, ws, cursor=cursor)
        walk.append((time.perf_counter() - began) * 1000)
        cursor = nxt.next_cursor
    filtered = []
    for _ in range(15):
        began = time.perf_counter()
        await th.history(db, ws, capabilities=["worker.google_calendar"], uncertain=True)
        filtered.append((time.perf_counter() - began) * 1000)
    began = time.perf_counter()
    c = await th.counts(db, ws)
    counts_ms = (time.perf_counter() - began) * 1000
    async with db.workspace(ws, None) as q:
        plan = "\n".join(r["QUERY PLAN"] for r in await q.all("EXPLAIN SELECT " + th.COLUMNS + " FROM task_runs WHERE workspace_id = %(ws)s AND capability_id = ANY(%(c)s)"
                                                              " ORDER BY finished_at DESC, id DESC LIMIT 51", c=caps))
    print(f"    first page of 50 from 20,000 rows: median {page_ms:.1f} ms; deep pages {statistics.median(walk):.1f} ms; filtered {statistics.median(filtered):.1f} ms; counts {counts_ms:.1f} ms")
    check("a page, a deep page and a filtered page each take milliseconds, not a scan of the table", page_ms < 100 and statistics.median(walk) < 100 and statistics.median(filtered) < 150 and c.total == 20000, (page_ms, statistics.median(walk)))
    check("the page query is served by an index on (workspace, finished_at), not a sequential scan", "Seq Scan" not in plan and "task_runs_" in plan, plan)


def static_checks() -> None:
    print("\nthe module, the registry, the docs and deploy.sh")
    source = (ROOT / "dashboard" / "task_history.py").read_text(encoding="utf-8")
    code = "\n".join(line for line in source.splitlines() if not line.lstrip().startswith("#"))
    check("the reader only reads: no INSERT, UPDATE, DELETE, TRUNCATE, DROP, ALTER or CREATE in it", not any(w in code.upper().replace("SET LOCAL", "") for w in ("INSERT ", "UPDATE ", "DELETE ", "TRUNCATE", "DROP ", "ALTER ", "CREATE ")))
    check("it takes no workspace from a filter: the only workspace in its SQL is the scoped one", "workspace_id = %(ws)s" in code and '"ws"' not in code and "workspace_id =" not in code.replace("workspace_id = %(ws)s", ""))
    migrations = sorted(p.name for p in (ROOT / "dashboard" / "migrations").glob("*.sql"))
    check("no later migration changes task_runs (its table, policies, triggers or privileges): the call-deletion migrations only anonymise rows inside a function", later_migrations_changing_task_runs(ROOT / "dashboard" / "migrations") == [], later_migrations_changing_task_runs(ROOT / "dashboard" / "migrations"))
    claims = {e.id for e in capabilities.ENTRIES if "task_runs" in e.records_in}
    check("registry parity: the entries that record in task_runs are exactly the hooked capabilities, and exactly what the reader describes", claims == set(task_runs.HOOKED) == {d.id for d in th.capabilities()} and len(claims) == 6)
    mentions = {e.id for e in capabilities.ENTRIES if "TASK_RUNS" in e.tracking}
    check("no other capability's text claims it is recorded: the only extra mention points the Calendar sync entry at worker.google_calendar",
          mentions - claims == {"schedule.calendar_and_sheet_sync"} and "worker.google_calendar" in capabilities.REGISTRY["schedule.calendar_and_sheet_sync"].tracking
          and "task_runs" not in capabilities.REGISTRY["schedule.calendar_and_sheet_sync"].records_in)
    check("each of the six says what is and is not recorded, and that it is readable through task_history", all("task_history" in th_d.recorded and "not" in th_d.recorded.lower() for th_d in th.capabilities()), [d.id for d in th.capabilities() if "task_history" not in d.recorded])
    check("the dialer's entries say what is not recorded: mock mode, a held pass, a cancelled pass", all(all(w in capabilities.REGISTRY[c].tracking for w in ("mock mode", "wallet guard", "cancelled")) for c in
          ("worker.dialer", "schedule.callback_at_agreed_time", "schedule.visit_reminder", "schedule.pipeline_follow_ups")))
    docs = (ROOT / "docs" / "TASK_RUNS.md").read_text(encoding="utf-8")
    for needle in ("Phase 2c-3", "## Reading the history (Phase 2c-3)", "dashboard/task_history.py", "next_cursor", "unavailable", "bad_request"):
        check(f"docs/TASK_RUNS.md says: {needle}", needle in docs, needle)
    deploy = (ROOT / "deploy.sh").read_text(encoding="utf-8")
    listed = deploy.split("LOCAL_TESTS=(", 1)[1].split(")", 1)[0].split()
    check("deploy.sh runs this test", "test_task_history" in listed and (ROOT / "test_task_history.py").exists(), listed[-4:])


def main() -> None:
    with throwaway_database() as urls:
        ws, other = workspace(urls, "History Co"), workspace(urls, "Other Co")

        async def go():
            db = Database(urls.dashboard)
            await db.open()
            try:
                await every_capability(db, urls, ws)
                await ordering(db, urls, ws)
                await isolation(db, urls, ws, other)
                await missing_and_failures(db, urls, ws)
                await real_rows_and_privacy(db, urls, ws)
                await cost(db, urls, ws)
            finally:
                await db.close()
        asyncio.run(go())
        static_checks()
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
