"""The Calendar worker's task_runs hook (dashboard/gcal.py note_event and note_read, dashboard/attempt_outcomes.py, Phase 2c-2 Stage C2), with the
real sync_one and sync_all against Google faked at the HTTP level (httpx.MockTransport, the same fake Google as test_dashboard_calendar.py) and a
throwaway Postgres.

What it proves: an event add is recorded when Google has ANSWERED (or not), before the lead is marked; a definite refusal is told from an answer
that never came (the event may then exist: the next try finds it with HTTP 409, on its fixed id); revoked access is its own outcome and stops the
pass as before; the three-try limit is untouched; a read that failed is recorded once an hour for each stage and kind of failure, so one kind never
hides another; a good read, a connection already broken and a lead never tried are not recorded; the same logical add is never recorded twice by one
pass, while a repeat that really happened (the lead update failed after Google took the event; two syncs overlapping) is a second attempt; the
return values, the leads, the connection and the requests made to Google are the same with the flag on and off; nothing of a token, an event or a
person is stored; and a slow, locked or missing table never touches the sync. Needs the laptop's Postgres (dev/compose.yaml). Nothing paid, no network.

    python test_task_runs_calendar.py
"""

import asyncio
import json
import sys
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import psycopg
from fastapi.testclient import TestClient

import test_dashboard_calendar as T  # noqa: E402  (its fake Google and fixtures)
from dashboard import attempt_outcomes, gcal, task_runs, web  # noqa: E402
from dashboard.db import Database  # noqa: E402
from dashboard.task_runs import Recorder  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from voice_agent import capabilities  # noqa: E402

failures = 0
ROOT = Path(__file__).resolve().parent
CALENDAR = "cal1@group.calendar.google.com"
NAMES = iter(range(1, 999))


# the test drops task_runs while call deletion (0086/0087) is still applied, on purpose: the rollback file refuses that order unless told
OVERRIDE = "SET callvilo.rollback_override = 'on';\n"


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:500]}" if detail != "" and not ok else ""))


class Google(T.FakeGoogle):
    """The fake Google with a script: per operation (refresh, busy, add, create), what the next calls do instead of the normal answer: a
    (status, body) pair, an exception to raise (no answer), or ("stored", exception): the event is stored and THEN the answer is lost."""

    def __init__(self) -> None:
        super().__init__()
        self.script: dict[str, list] = {}
        self.ops: list[str] = []
        self.calendars.add(CALENDAR)

    @staticmethod
    def operation(request: httpx.Request) -> str:
        url = str(request.url)
        if url.startswith("https://oauth2.googleapis.com/token"):
            return "refresh"
        path = urlsplit(url).path.removeprefix("/calendar/v3")
        return "busy" if path == "/freeBusy" else "add" if path.endswith("/events") else "create" if path == "/calendars" and request.method == "POST" else "other"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        op = self.operation(request)
        self.ops.append(op)
        queue = self.script.get(op)
        if queue:
            item = queue.pop(0)
            if isinstance(item, BaseException):
                raise item
            if item[0] == "stored":
                event = json.loads(request.content)
                self.events[event["id"]] = {**event, "calendar": CALENDAR}
                raise item[1]
            return httpx.Response(item[0], json=item[1])
        return super().__call__(request)


def business(urls, name=None):
    name = name or f"Cal Solar {next(NAMES)}"
    config = T.settings(urls.dashboard)
    with psycopg.connect(urls.admin, autocommit=True) as c:
        ws = c.execute("INSERT INTO workspaces (name) VALUES (%s) RETURNING id", (name,)).fetchone()[0]
        emp = c.execute("INSERT INTO employees (workspace_id, name, status) VALUES (%s, 'Swathi', 'live') RETURNING id", (ws,)).fetchone()[0]
        c.execute("INSERT INTO calendar_connections (workspace_id, google_email, calendar_id, refresh_token, connected_at)"
                  " VALUES (%s, %s, %s, %s, now() - interval '1 day')", (ws, T.GOOGLE_EMAIL, CALENDAR, gcal.seal(config.secret, ws, T.REFRESH)))
    return ws, emp


def lead(urls, ws, emp, name="Anil Rao"):
    with psycopg.connect(urls.admin, autocommit=True) as c:
        return T.add_lead(c, ws, emp, datetime.now(timezone.utc) + timedelta(days=2), name)


def lead_state(urls, lead_id):
    with psycopg.connect(urls.admin) as c:
        return c.execute("SELECT calendar_state, calendar_tries, calendar_event_id <> '' FROM leads WHERE id = %s", (lead_id,)).fetchone()


def connection(urls, ws):
    with psycopg.connect(urls.admin) as c:
        return c.execute("SELECT status, problem <> '', synced_at IS NOT NULL FROM calendar_connections WHERE workspace_id = %s", (ws,)).fetchone()


def runs(urls, ws=None, subject=None):
    sql = ("SELECT capability_id, status, error_category, result_summary, error_detail, attempt_no, subject_kind, subject_id::text, scheduled_for, dedupe_key"
           " FROM task_runs WHERE true" + (" AND workspace_id = %s" if ws else "") + (" AND subject_id = %s" if subject else "") + " ORDER BY created_at, id")
    with psycopg.connect(urls.admin) as c:
        return c.execute(sql, [x for x in (ws, subject) if x]).fetchall()


async def write(db, attempts) -> Recorder:
    rec = Recorder(db, flush_timeout_s=3.0)
    rec.submit(attempts)
    if rec._inflight is not None:
        await rec._inflight
    return rec


class World:
    def __init__(self, urls, db) -> None:
        self.urls, self.db = urls, db
        self.fake = Google()
        self.config = T.settings(urls.dashboard)
        self.api = gcal.GoogleCalendarApi(self.config, transport=httpx.MockTransport(self.fake))
        self.tick = 0

    def now(self, hours=0):
        self.tick += 1
        return datetime.now(timezone.utc) + timedelta(hours=hours, microseconds=self.tick * 7)

    async def sync(self, ws, attempts, hours=0, db=None):
        return await gcal.sync_one(db or self.db, self.config, self.api, ws, self.now(hours), attempts)


async def events(world, urls) -> None:
    print("an event add is recorded when Google has answered, before the lead is marked")
    ws, emp = business(urls)
    l1 = lead(urls, ws, emp)
    attempts: list = []
    did = await world.sync(ws, attempts)
    check("Google took it: one succeeded attempt, 'Google has the event', try 1", len(attempts) == 1 and attempts[0].status == "succeeded" and attempts[0].attempt_no == 1
          and attempts[0].result_summary == "Google has the event", attempts)
    await write(world.db, attempts)
    row = runs(urls, ws)
    check("written after the pass: the Calendar worker's capability, a lead, try 1, no due time, a fixed key with the lead and the pass's time",
          len(row) == 1 and row[0][:3] == ("worker.google_calendar", "succeeded", None) and row[0][5:9] == (1, "lead", str(l1), None) and row[0][9].startswith(f"event:{l1}:"), row)
    check("the lead says the same as ever: added, try 1, with an event id; sync_one returned the same dictionary", lead_state(urls, l1) == ("added", 1, True) and did == {"busy": 0, "added": 1, "failed": 0})
    check("a good READ is not recorded (synced_at is the record): the sync read busy times and wrote nothing about it", len(row) == 1 and connection(urls, ws)[2])

    print("\nGoogle already has it: HTTP 409 on the event's fixed id")
    ws, emp = business(urls)
    l2 = lead(urls, ws, emp)
    world.fake.events["cv" + l2.hex] = {"id": "cv" + l2.hex}
    attempts = []
    await world.sync(ws, attempts)
    check("409 counts as added, as before, and is a succeeded attempt: 'Google has the event' (it does not say it was added now)", len(attempts) == 1 and attempts[0].status == "succeeded"
          and lead_state(urls, l2) == ("added", 1, True))

    print("\nthe Callvilo calendar was deleted (404): made again, then added; a second 404 is a refusal")
    ws, emp = business(urls)
    l3 = lead(urls, ws, emp)
    world.fake.script["add"] = [(404, {"error": {"status": "NOT_FOUND"}})]
    attempts = []
    await world.sync(ws, attempts)
    check("one attempt, succeeded, and it says the calendar was made again first", len(attempts) == 1 and attempts[0].status == "succeeded" and "made again" in attempts[0].result_summary
          and "create" in world.fake.ops, (attempts, world.fake.ops[-5:]))
    ws, emp = business(urls)
    l4 = lead(urls, ws, emp)
    world.fake.script["add"] = [(404, {"error": {"status": "NOT_FOUND"}}), (404, {"error": {"status": "NOT_FOUND"}})]
    attempts = []
    did = await world.sync(ws, attempts)
    check("404 twice: a refusal, failed / provider_error; the lead has one try, as before", len(attempts) == 1 and (attempts[0].status, attempts[0].error_category) == ("failed", "provider_error")
          and lead_state(urls, l4) == ("", 1, False) and did["failed"] == 1, (attempts, lead_state(urls, l4)))

    print("\nother answers from Google")
    for label, answer, expect in (("a server error (500)", (500, {"error": "boom"}), ("failed", "provider_error")),
                                  ("a bad request (400)", (400, {"error": {"status": "INVALID_ARGUMENT"}}), ("failed", "provider_error")),
                                  ("401 with another reason", (401, {"error": {"status": "SOMETHING_ELSE"}}), ("failed", "provider_error")),
                                  ("403 quota (not a revocation)", (403, {"error": {"status": "RESOURCE_EXHAUSTED"}}), ("failed", "provider_error")),
                                  ("401 UNAUTHENTICATED: access revoked", (401, {"error": {"status": "UNAUTHENTICATED"}}), ("failed", "token_revoked")),
                                  ("403 PERMISSION_DENIED: access revoked", (403, {"error": {"status": "PERMISSION_DENIED"}}), ("failed", "token_revoked"))):
        ws, emp = business(urls)
        lid = lead(urls, ws, emp)
        world.fake.script["add"] = [answer]
        attempts = []
        await world.sync(ws, attempts)
        got = (attempts[0].status, attempts[0].error_category) if len(attempts) == 1 else attempts
        check(f"{label}: {expect[0]} / {expect[1]}", got == expect, got)
        revoked = expect[1] == "token_revoked"
        check("  " + ("the connection is marked broken, as before" if revoked else "the lead has one try and the connection stays connected, as before"),
              (connection(urls, ws)[0] == "broken") == revoked and lead_state(urls, lid)[1] == (0 if revoked else 1), (connection(urls, ws), lead_state(urls, lid)))

    print("\nrevoked access stops the pass: leads not reached were never tried, so they are not recorded")
    ws, emp = business(urls)
    first, second = lead(urls, ws, emp, "First"), lead(urls, ws, emp, "Second")
    world.fake.script["add"] = [(401, {"error": {"status": "UNAUTHENTICATED"}})]
    attempts = []
    before = world.fake.ops.count("add")
    await world.sync(ws, attempts)
    check("one attempt (the first lead's), and Google was asked once", len(attempts) == 1 and world.fake.ops.count("add") == before + 1, (attempts, world.fake.ops.count("add") - before))
    attempts = []
    await world.sync(ws, attempts)
    check("the connection is broken, so the next pass does nothing at all: no request, no attempt", attempts == [] and world.fake.ops.count("add") == before + 1)
    del first, second

    print("\nno answer from Google: the outcome is unknown, never 'definitely failed'")
    for label, err in (("a refused connection", httpx.ConnectError("PLANTED-CONNECT")), ("a read timeout", httpx.ReadTimeout("PLANTED-TIMEOUT")),
                       ("a connect timeout", httpx.ConnectTimeout("PLANTED-CT"))):
        ws, emp = business(urls)
        lid = lead(urls, ws, emp)
        world.fake.script["add"] = [err]
        attempts = []
        await world.sync(ws, attempts)
        check(f"{label}: failed / unclear, 'may or may not have been added'; the lead has one try as before", len(attempts) == 1 and (attempts[0].status, attempts[0].error_category) == ("failed", "unclear")
              and "may or may not" in attempts[0].result_summary and lead_state(urls, lid) == ("", 1, False), (attempts, lead_state(urls, lid)))
    print("   ... and when the event WAS created and only the answer was lost, the next try finds it")
    ws, emp = business(urls)
    lid = lead(urls, ws, emp)
    world.fake.script["add"] = [("stored", httpx.ReadTimeout("PLANTED-LOST"))]
    first: list = []
    await world.sync(ws, first)
    second: list = []
    await world.sync(ws, second)
    check("first attempt unclear, second succeeded (409: Google already had it): two attempts, one event, the lead added", [a.error_category for a in first + second] == ["unclear", ""]
          and [a.status for a in first + second] == ["failed", "succeeded"] and lead_state(urls, lid) == ("added", 2, True) and sum(1 for k in world.fake.events if k == "cv" + lid.hex) == 1,
          (first, second))
    await write(world.db, first + second)
    check("both are recorded, as two rows with different keys", len(runs(urls, ws, str(lid))) == 2 and len({r[9] for r in runs(urls, ws, str(lid))}) == 2)

    print("\nthree failed attempts, and the fourth that never comes")
    ws, emp = business(urls)
    lid = lead(urls, ws, emp)
    world.fake.script["add"] = [(500, {}), (500, {}), (500, {})]
    attempts = []
    for _ in range(3):
        await world.sync(ws, attempts)
    check("three attempts: try 1, 2, 3, all failed / provider_error; the third says it is given up", [a.attempt_no for a in attempts] == [1, 2, 3]
          and all(a.error_category == "provider_error" for a in attempts) and "given up" in attempts[2].result_summary and "given up" not in attempts[1].result_summary,
          [(a.attempt_no, a.result_summary) for a in attempts])
    check("the lead is 'failed' after the third, exactly as before (the three-try limit is unchanged)", lead_state(urls, lid) == ("failed", 3, False))
    attempts = []
    before = world.fake.ops.count("add")
    await world.sync(ws, attempts)
    check("a fourth pass tries nothing: no request to Google, no attempt", attempts == [] and world.fake.ops.count("add") == before)


async def reads(world, urls) -> None:
    print("\na read that failed: recorded once an hour for each stage and kind of failure")
    gcal._READ_NOTED.clear()
    ws, emp = business(urls)
    rows = lambda: [r for r in runs(urls, ws) if r[6] == "workspace"]  # noqa: E731
    h = lambda k: k  # noqa: E731
    base = world.now()
    for _ in range(4):
        world.fake.script["busy"] = [(500, {})]
        attempts: list = []
        await gcal.sync_one(world.db, world.config, world.api, ws, base + timedelta(seconds=len(rows()) + _), attempts)
        await write(world.db, attempts)
    got = rows()
    check("four passes in one hour, the busy read answering 500 each time: ONE row (failed / provider_error), the others not even handed over",
          len(got) == 1 and got[0][1:3] == ("failed", "provider_error") and "reading the busy times" in got[0][3] and got[0][9].startswith("read:busy:provider:"), got)
    check("it is about the workspace, with no try number, and the connection stays connected with the problem noted, as before", got[0][6:8] == ("workspace", str(ws)) and got[0][5] is None
          and connection(urls, ws)[:2] == ("connected", True))
    for label, stage_script, kind_key in (("refresh: no answer", ("refresh", [httpx.ReadTimeout("PLANTED")]), "read:refresh:unreachable:"),
                                          ("refresh: an answer that is an error", ("refresh", [(500, {})]), "read:refresh:provider:"),
                                          ("busy: no answer", ("busy", [httpx.ConnectError("PLANTED")]), "read:busy:unreachable:"),
                                          ("busy: access revoked (401)", ("busy", [(401, {})]), "read:busy:revoked:"),
                                          ("refresh: invalid_grant", ("refresh", [(400, {"error": "invalid_grant"})]), "read:refresh:revoked:")):
        op, script = stage_script
        world.fake.script[op] = script
        with psycopg.connect(urls.admin, autocommit=True) as c:
            c.execute("UPDATE calendar_connections SET status = 'connected', problem = '' WHERE workspace_id = %s", (ws,))
        attempts = []
        await gcal.sync_one(world.db, world.config, world.api, ws, base + timedelta(seconds=30), attempts)
        await write(world.db, attempts)
        check(f"{label}: recorded on its own in the same hour, not hidden by the others", any(r[9].startswith(kind_key) for r in rows()), [r[9] for r in rows()])
    keys = [r[9] for r in rows()]
    check("six different failures in the hour: six rows, each its own key; and the same failure again adds none (bounded)", len(keys) == 6 and len(set(keys)) == 6, keys)
    unreachable = [r for r in rows() if r[9].startswith("read:busy:unreachable")][0]
    revoked = [r for r in rows() if "revoked" in r[9]][0]
    check("no answer is timed_out / timeout; revoked access is failed / token_revoked, and each says which step", unreachable[1:3] == ("timed_out", "timeout") and revoked[1:3] == ("failed", "token_revoked")
          and "reading the busy times" in unreachable[3] and "the connection must be remade" in revoked[3], (unreachable, revoked))
    world.fake.script["busy"] = [(500, {})]
    with psycopg.connect(urls.admin, autocommit=True) as c:
        c.execute("UPDATE calendar_connections SET status = 'connected', problem = '' WHERE workspace_id = %s", (ws,))
    attempts = []
    await gcal.sync_one(world.db, world.config, world.api, ws, base + timedelta(hours=1, seconds=40), attempts)
    await write(world.db, attempts)
    check("an hour later the same failure is recorded again (one row an hour at most)", len(rows()) == 7, len(rows()))
    gcal._READ_NOTED.clear()
    world.fake.script["busy"] = [(500, {})]
    attempts = []
    await gcal.sync_one(world.db, world.config, world.api, ws, base + timedelta(hours=1, seconds=50), attempts)
    await write(world.db, attempts)
    check("(a restart forgets what was noted; the table's own key still keeps the hour to one row)", len(rows()) == 7, len(rows()))
    world.fake.script.pop("busy", None)
    attempts = []
    await gcal.sync_one(world.db, world.config, world.api, ws, base + timedelta(hours=2, seconds=5), attempts)
    await write(world.db, attempts)
    check("a good read in between records nothing", attempts == [] and len(rows()) == 7, (attempts, len(rows())))

    print("\nwhat never executed is not recorded")
    ws, emp = business(urls)
    with psycopg.connect(urls.admin, autocommit=True) as c:
        c.execute("UPDATE calendar_connections SET refresh_token = %s WHERE workspace_id = %s", (b"\x01garbage", ws))
    attempts = []
    ops = len(world.fake.ops)
    await world.sync(ws, attempts)
    check("a saved connection that cannot be read: the connection is marked broken as before, Google is not asked, nothing is recorded (no operation ran)",
          attempts == [] and len(world.fake.ops) == ops and connection(urls, ws)[0] == "broken")
    ws, emp = business(urls)
    with psycopg.connect(urls.admin, autocommit=True) as c:
        c.execute("UPDATE calendar_connections SET status = 'broken' WHERE workspace_id = %s", (ws,))
    attempts = []
    await world.sync(ws, attempts)
    check("a connection that is not connected: no pass, no attempt", attempts == [])


async def failures_and_overlap(world, urls) -> None:
    print("\nGoogle accepts the event but the local update fails: the attempt that happened is recorded, the retry is a second attempt")
    ws, emp = business(urls)
    lid = lead(urls, ws, emp)

    class Guard:
        def __init__(self, q):
            self.q = q

        async def execute(self, sql, **p):
            if sql.lstrip().upper().startswith("UPDATE LEADS"):
                raise ConnectionError("the database went away")
            return await self.q.execute(sql, **p)

        def __getattr__(self, name):
            return getattr(self.q, name)

    class Wrapped:
        def __init__(self, inner):
            self.inner = inner

        @asynccontextmanager
        async def workspace(self, *a, **k):
            async with self.inner.workspace(*a, **k) as q:
                yield Guard(q)

        def identity(self, *a, **k):
            return self.inner.identity(*a, **k)
    attempts: list = []
    try:
        await world.sync(ws, attempts, db=Wrapped(world.db))
        raised = None
    except ConnectionError as exc:
        raised = exc
    check("sync_one raises as before; the event is in Google; the attempt that really happened is in the list; the lead is not marked", isinstance(raised, ConnectionError)
          and len(attempts) == 1 and attempts[0].status == "succeeded" and ("cv" + lid.hex) in world.fake.events and lead_state(urls, lid) == ("", 0, False), (raised, attempts))
    second: list = []
    await world.sync(ws, second)
    check("the next pass asks Google again: 409, 'already there', a second succeeded attempt, the lead added; still ONE event in Google",
          len(second) == 1 and second[0].status == "succeeded" and lead_state(urls, lid) == ("added", 1, True) and sum(1 for k in world.fake.events if k == "cv" + lid.hex) == 1)
    await write(world.db, attempts + second)
    check("two rows with different keys (two real attempts), not one collapsed", len(runs(urls, ws, str(lid))) == 2)

    print("\ntwo syncs of the same workspace overlapping")
    ws, emp = business(urls)
    lid = lead(urls, ws, emp)
    gate = asyncio.Event()
    arrived = []

    class Meeting(gcal.GoogleCalendarApi):
        async def add_event(self, access, calendar_id, event):
            arrived.append(1)
            if len(arrived) < 2:
                await gate.wait()
            else:
                gate.set()
            return await super().add_event(access, calendar_id, event)
    api = Meeting(world.config, transport=httpx.MockTransport(world.fake))
    mine, theirs = [], []
    a = gcal.sync_one(world.db, world.config, api, ws, world.now(), mine)
    b = gcal.sync_one(world.db, world.config, api, ws, world.now(), theirs)
    await asyncio.gather(a, b)
    check("both were inside add_event at once: one got the event in, the other a 409 (still 'Google has the event'): two attempts, both succeeded, ONE event, the lead added",
          len(mine) == 1 and len(theirs) == 1 and mine[0].status == theirs[0].status == "succeeded" and sum(1 for k in world.fake.events if k == "cv" + lid.hex) == 1
          and lead_state(urls, lid)[0] == "added", (mine, theirs))
    await write(world.db, mine + theirs)
    check("recorded as two rows (two real attempts at different moments), and handing the SAME list over twice adds nothing", len(runs(urls, ws, str(lid))) == 2)
    await write(world.db, mine + theirs)
    check("(the key is the attempt's own)", len(runs(urls, ws, str(lid))) == 2)


async def equivalence_and_isolation(world, urls) -> None:
    print("\nthe flag off (no list) and on (a list): the same returns, leads, connection and requests to Google")
    scripts = [("success", {}), ("a 409", {"pre": True}), ("500 then success", {"add": [(500, {})]}), ("no answer", {"add": [httpx.ReadTimeout("x")]}),
               ("revoked", {"add": [(401, {"error": {"status": "UNAUTHENTICATED"}})]}), ("busy fails", {"busy": [(500, {})]}), ("refresh invalid_grant", {"refresh": [(400, {"error": "invalid_grant"})]})]
    seen = {}
    for label, use_list in (("no list", False), ("a list", True)):
        outcome = []
        for name, plan in scripts:
            gcal._READ_NOTED.clear()
            ws, emp = business(urls)
            lid = lead(urls, ws, emp)
            if plan.get("pre"):
                world.fake.events["cv" + lid.hex] = {"id": "cv" + lid.hex}
            world.fake.script = {k: list(v) for k, v in plan.items() if k != "pre"}
            ops_before = len(world.fake.ops)
            did = await world.sync(ws, [] if use_list else None)
            outcome.append((name, did, lead_state(urls, lid), connection(urls, ws)[:2], world.fake.ops[ops_before:]))
        seen[label] = outcome
    check("seven scripted syncs: identical in every respect except the list", seen["no list"] == seen["a list"], [(a, b) for a, b in zip(seen["no list"], seen["a list"]) if a != b][:1])
    world.fake.script = {}

    print("\na slow, locked or missing table never touches the sync")
    ws, emp = business(urls)
    lid = lead(urls, ws, emp)
    locker = psycopg.connect(urls.admin, autocommit=False)
    locker.execute("LOCK TABLE task_runs IN ACCESS EXCLUSIVE MODE")
    attempts: list = []
    began = time.perf_counter()
    did = await world.sync(ws, attempts)
    took = time.perf_counter() - began
    rec = Recorder(world.db, flush_timeout_s=0.4)
    began = time.perf_counter()
    rec.submit(attempts)
    handed = (time.perf_counter() - began) * 1000
    check("table locked: the event is added and the lead marked as ever, and handing the attempt over takes no time", did["added"] == 1 and lead_state(urls, lid)[0] == "added" and handed < 20 and took < 3, (did, handed, took))
    await asyncio.sleep(0.8)
    check("the write times out after the sync, counted and dropped; nothing raised", rec.batches_failed == 1 and rec.dropped_failed == 1 and rec.written == 0, rec.stats())
    await asyncio.to_thread(lambda: (locker.rollback(), locker.close()))
    with psycopg.connect(urls.admin, autocommit=True) as c:
        c.execute(OVERRIDE + (ROOT / "docs" / "TASK_RUNS_ROLLBACK.sql").read_text(encoding="utf-8"))
    ws, emp = business(urls)
    lid = lead(urls, ws, emp)
    attempts = []
    did = await world.sync(ws, attempts)
    rec = await write(world.db, attempts)
    check("table gone: the sync is the same, and the attempt is dropped and counted", did["added"] == 1 and lead_state(urls, lid)[0] == "added" and rec.dropped_failed == 1, rec.stats())
    with psycopg.connect(urls.admin, autocommit=True) as c:
        c.execute((ROOT / "dashboard" / "migrations" / "0085_task_runs.sql").read_text(encoding="utf-8"))


def privacy(urls) -> None:
    print("\nwhat the table holds")
    with psycopg.connect(urls.admin) as c:
        dump = repr(c.execute("SELECT * FROM task_runs").fetchall())
        n = c.execute("SELECT count(*) FROM task_runs").fetchone()[0]
    leaked = [x for x in (T.REFRESH, "ya29.", "Anil Rao", "First", "Second", T.CALLER, T.GOOGLE_EMAIL, "Lake View", CALENDAR, "cal1@", "Bearer", "PLANTED", "owner@", "1,900")
              if x in dump]
    check("no token, access, caller, name, address, area, calendar id, event description or Google email is anywhere in task_runs", n > 10 and not leaked, (n, leaked))
    with psycopg.connect(urls.admin) as c:
        ids = ["cv" + r[0].hex for r in c.execute("SELECT id FROM leads").fetchall()]
    check("no event id: the fixed 'cv…' id of an event appears nowhere either", bool(ids) and not any(i in dump for i in ids))


def unreachable(urls) -> None:
    print("\nthe Unreachable subclass")
    check("Unreachable is a CalendarError: every existing 'except CalendarError' still catches it", issubclass(gcal.Unreachable, gcal.CalendarError) and not issubclass(gcal.Revoked, gcal.Unreachable)
          and not issubclass(gcal.CalendarGone, gcal.Unreachable))

    async def raised():
        api = gcal.GoogleCalendarApi(T.settings(urls.dashboard), transport=httpx.MockTransport(lambda r: (_ for _ in ()).throw(httpx.ConnectError("x"))))
        try:
            await api.refresh("token")
        except gcal.CalendarError as exc:
            return type(exc), str(exc)
    kind, message = asyncio.run(raised())
    check("a network failure raises Unreachable with the SAME message as before", kind is gcal.Unreachable and message == "Google Calendar couldn't be reached. It will be tried again.", (kind, message))

    async def answered():
        api = gcal.GoogleCalendarApi(T.settings(urls.dashboard), transport=httpx.MockTransport(lambda r: httpx.Response(500, json={})))
        try:
            await api.refresh("token")
        except gcal.CalendarError as exc:
            return type(exc), str(exc)
    kind, message = asyncio.run(answered())
    check("an answer that is an error is still a plain CalendarError, with its own message unchanged", kind is gcal.CalendarError and message == "Google Calendar didn't answer properly. It will be tried again.", (kind, message))
    claims = {e.id for e in capabilities.ENTRIES if "task_runs" in e.records_in}
    mine = capabilities.REGISTRY["worker.google_calendar"]
    check("the registry says the Calendar worker is noted in task_runs, what is and is not recorded, and its claims equal HOOKED", claims == set(task_runs.HOOKED) and "worker.google_calendar" in claims
          and all(w in mine.tracking for w in ("HTTP 409", "uncertain", "A good read is not recorded", "once an hour")), mine.tracking)


def real_loop(urls) -> None:
    print("\nthe real Calendar loop, TASK_RUNS off and on")
    saved = gcal.SYNC_EVERY_S
    gcal.SYNC_EVERY_S = 0.3
    results = {}
    try:
        for flag in ("0", "1"):
            gcal._READ_NOTED.clear()
            ws, emp = business(urls)
            lid = lead(urls, ws, emp)
            fake = Google()
            config = T.settings(urls.dashboard)
            from dashboard.config import load_dashboard_settings
            config = load_dashboard_settings({"CALLVILO_ENV": "development", "DATABASE_URL": urls.dashboard, "CALLVILO_SECRET": T.SECRET, "OTP_SENDER": "dev",
                                              "GOOGLE_CLIENT_ID": T.CLIENT_ID, "GOOGLE_CLIENT_SECRET": T.CLIENT_SECRET, "TASK_RUNS": flag})
            api = gcal.GoogleCalendarApi(config, transport=httpx.MockTransport(fake))
            app = create_app(config, calendar_api=api, watch_numbers=False, watch_wallets=False, watch_releases=False, watch_dialer=False,
                             watch_whatsapp=False, watch_pipeline=False, watch_losses=False, watch_notices=False)
            with TestClient(app):
                time.sleep(1.6)
                active = task_runs.active() is not None
            results[flag] = (lead_state(urls, lid)[0], len(runs(urls, ws, str(lid))), active, sum(1 for e in fake.events if e == "cv" + uuid.UUID(str(lid)).hex))
    finally:
        gcal.SYNC_EVERY_S = saved
    check("flag off: the loop adds the event, marks the lead, makes no recorder and no row", results["0"] == ("added", 0, False, 1), results["0"])
    check("flag on: the same, one attempt recorded after the pass (the lead is not tried again: no second row), a recorder while it runs", results["1"] == ("added", 1, True, 1), results["1"])


def cost(urls) -> None:
    print("\nwhat the hooks cost (measured here, on this laptop)")
    lead_row = {"id": "11111111-2222-3333-4444-555555555555", "calendar_tries": 0}
    now = datetime.now(timezone.utc)
    n = 20000
    attempts: list = []
    began = time.perf_counter()
    for _ in range(n):
        gcal.note_event(attempts, "66666666-7777-8888-9999-000000000000", lead_row, now, 1.7e9, time.monotonic(), None)
    event_us = (time.perf_counter() - began) / n * 1e6
    began = time.perf_counter()
    for _ in range(n):
        gcal.note_event(None, "66666666-7777-8888-9999-000000000000", lead_row, now, 1.7e9, time.monotonic(), None)
    off_us = (time.perf_counter() - began) / n * 1e6
    seen_read: list = []
    began = time.perf_counter()
    for i in range(n):
        gcal.note_read(seen_read, "66666666-7777-8888-9999-000000000000", "busy", gcal.CalendarError("x"), now, 1.7e9, time.monotonic())
    read_us = (time.perf_counter() - began) / n * 1e6
    print(f"    noting an event add {event_us:.1f} microseconds (flag on), {off_us:.2f} (off); a failed read {read_us:.2f} microseconds once noted (the same failure again returns at once, only one list entry: "
          f"{len(seen_read)}); a Google request takes tens to hundreds of milliseconds")
    check("microseconds on the pass; a failing read is noted once, not every pass", event_us < 100 and off_us < 5 and len(seen_read) == 1 and read_us < 20, (event_us, off_us, read_us, len(seen_read)))


def main() -> None:
    with throwaway_database() as urls:
        async def go():
            db = Database(urls.dashboard)
            await db.open()
            try:
                world = World(urls, db)
                await events(world, urls)
                await reads(world, urls)
                await failures_and_overlap(world, urls)
                await asyncio.to_thread(privacy, urls)
                await equivalence_and_isolation(world, urls)
            finally:
                await db.close()
        asyncio.run(go())
        unreachable(urls)
        real_loop(urls)
        cost(urls)
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
