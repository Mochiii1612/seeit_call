"""Task runs, phase 2c-2 stage C3: the Calendar connect route's first sync, and Stage C finished.

The route /settings/calendar/callback runs gcal.sync_one once right after connecting. It now hands that sync a collector and submits what was
noted afterwards, also when sync_one raised. Nothing is recorded at the route itself and connect() is not an attempt. These tests drive the
REAL route (OAuth flow, session, cookie) against a scripted fake Google, with the real recorder and a real PostgreSQL:

  a good connect with a lead to add; a failed first sync; revoked access; no answer; an exception out of sync_one (still submitted);
  the callback and the scheduled loop adding the same event at the same moment; the same list handed over twice, and by two instances;
  two workspaces kept apart (and RLS); a locked and a missing table; TASK_RUNS off; the registry, the docs and deploy.sh.
"""
import asyncio
import json
import sys
import time
import uuid
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

warnings.filterwarnings("ignore")

import httpx  # noqa: E402
import psycopg  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

import test_dashboard_calendar as T  # noqa: E402  (its fake Google, fixtures and settings)
from dashboard import gcal, task_runs  # noqa: E402
from dashboard.config import load_dashboard_settings  # noqa: E402
from dashboard.db import Database  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.seed import seed  # noqa: E402
from dashboard.task_runs import Recorder  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import sign_in  # noqa: E402
from voice_agent import capabilities  # noqa: E402

failures = 0
ROOT = Path(__file__).resolve().parent
CAPABILITY = "worker.google_calendar"
FUTURE = timedelta(days=1)  # a lead is only added if it was made after the connection: this one is dated just after the connect


# the test drops task_runs while call deletion (0086/0087) is still applied, on purpose: the rollback file refuses that order unless told
OVERRIDE = "SET callvilo.rollback_override = 'on';\n"


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:600]}" if detail != "" and not ok else ""))


class Google(T.FakeGoogle):
    """The fake Google, scripted per operation: exchange (the code for the first tokens, never scripted here), refresh, busy, add, create.
    A script item is a (status, body) pair or an exception to raise; `slow` holds an operation back (the answer comes late)."""

    def __init__(self) -> None:
        super().__init__()
        self.script: dict[str, list] = {}
        self.ops: list[str] = []
        self.slow: dict[str, float] = {}

    @staticmethod
    def operation(request: httpx.Request) -> str:
        url = str(request.url)
        if url.startswith("https://oauth2.googleapis.com/token"):
            return "exchange" if b"authorization_code" in request.content else "refresh"
        path = urlsplit(url).path.removeprefix("/calendar/v3")
        return "busy" if path == "/freeBusy" else "add" if path.endswith("/events") else "create" if path == "/calendars" and request.method == "POST" else "other"

    async def __call__(self, request: httpx.Request) -> httpx.Response:  # type: ignore[override]
        op = self.operation(request)
        self.ops.append(op)
        if self.slow.get(op):
            await asyncio.sleep(self.slow[op])
        queue = self.script.get(op)
        if queue:
            item = queue.pop(0)
            if isinstance(item, BaseException):
                raise item
            return httpx.Response(item[0], json=item[1])
        return super().__call__(request)


def config_for(url: str, flag: str):
    return load_dashboard_settings({"CALLVILO_ENV": "development", "DATABASE_URL": url, "CALLVILO_SECRET": T.SECRET, "OTP_SENDER": "dev",
                                    "GOOGLE_CLIENT_ID": T.CLIENT_ID, "GOOGLE_CLIENT_SECRET": T.CLIENT_SECRET, "TASK_RUNS": flag})


def rows(urls, ws=None):
    sql = ("SELECT capability_id, status, error_category, result_summary, subject_kind, subject_id::text, attempt_no, dedupe_key, workspace_id::text"
           " FROM task_runs" + (" WHERE workspace_id = %s" if ws else "") + " ORDER BY created_at, id")
    with psycopg.connect(urls.admin) as c:
        return c.execute(sql, [ws] if ws else []).fetchall()


def wait_rows(urls, ws, count, seconds=5.0):
    end = time.time() + seconds
    while time.time() < end:
        got = rows(urls, ws)
        if len(got) >= count:
            return got
        time.sleep(0.05)
    return rows(urls, ws)


def reset(urls) -> None:
    gcal._READ_NOTED.clear()
    with psycopg.connect(urls.admin, autocommit=True) as c:
        c.execute("DELETE FROM task_runs")
        c.execute("DELETE FROM calendar_connections")
        c.execute("DELETE FROM leads")


def lead_state(urls, lead_id):
    with psycopg.connect(urls.admin) as c:
        return c.execute("SELECT calendar_state, calendar_tries FROM leads WHERE id = %s", (lead_id,)).fetchone()


def connection(urls, ws):
    with psycopg.connect(urls.admin) as c:
        return c.execute("SELECT status FROM calendar_connections WHERE workspace_id = %s", (ws,)).fetchone()


def add_lead(urls, ws, emp, name="Anil Rao"):
    with psycopg.connect(urls.admin, autocommit=True) as c:
        return T.add_lead(c, ws, emp, datetime.now(timezone.utc) + timedelta(days=2), name, created_at=datetime.now(timezone.utc) + FUTURE)


def callback(owner: TestClient, fake: Google):
    """The whole flow through the real routes: start, then come back from Google with the code."""
    r = owner.get("/settings/calendar/connect")
    q = {k: v[0] for k, v in parse_qs(urlsplit(r.headers["location"]).query).items()}
    fake.nonce = q["nonce"]
    return owner.get(f"/settings/calendar/callback?state={q['state']}&code=abc")


def second_workspace(urls, name, fake_secret_config):
    with psycopg.connect(urls.admin, autocommit=True) as c:
        ws = c.execute("INSERT INTO workspaces (name) VALUES (%s) RETURNING id", (name,)).fetchone()[0]
        emp = c.execute("INSERT INTO employees (workspace_id, name, status) VALUES (%s, 'Swathi', 'live') RETURNING id", (ws,)).fetchone()[0]
        c.execute("INSERT INTO calendar_connections (workspace_id, google_email, calendar_id, refresh_token, connected_at)"
                  " VALUES (%s, %s, 'cal-b@group.calendar.google.com', %s, now() - interval '1 day')",
                  (ws, T.GOOGLE_EMAIL, gcal.seal(fake_secret_config.secret, ws, T.REFRESH)))
    return ws, emp


def main() -> None:
    with throwaway_database() as urls:
        ws = seed(urls.admin, owner_phone=f"+91{T.OWNER}")
        with psycopg.connect(urls.admin, autocommit=True) as c:
            emp = c.execute("INSERT INTO employees (workspace_id, name, status, job_type, business_name, languages)"
                            " VALUES (%s, 'Swathi', 'live', 'solar_enquiry', 'Example Solar', '{te,en}') RETURNING id", (ws,)).fetchone()[0]
        config = config_for(urls.dashboard, "1")
        sender = FakeSender()
        fake = Google()

        def app(cfg=config, loop=False):
            api = gcal.GoogleCalendarApi(cfg, transport=httpx.MockTransport(fake))
            return create_app(cfg, sender=sender, calendar_api=api, sync_calendars=loop, watch_numbers=False, watch_wallets=False,
                              watch_releases=False, watch_dialer=False, watch_whatsapp=False, watch_pipeline=False, watch_losses=False,
                              watch_notices=False)

        # ------------------------------------------------------------------ the route, flag on
        with TestClient(app(), follow_redirects=False) as owner:
            sign_in(owner, sender, T.OWNER)
            session_cookies = dict(owner.cookies)
            recorder = task_runs.active()
            check("TASK_RUNS on: the app installed the recorder", recorder is not None)

            print("\n1. a good connect, with a lead to add")
            reset(urls)
            lid = add_lead(urls, ws, emp)
            r = callback(owner, fake)
            got = wait_rows(urls, ws, 1)
            check("connected: back to Settings, as ever", r.status_code == 303 and r.headers["location"] == "/settings?calendar=connected#calendar", (r.status_code, r.headers))
            check("the first sync added the event and marked the lead, as ever", lead_state(urls, lid) == ("added", 1) and sum(1 for e in fake.events if e == "cv" + lid.hex) == 1)
            check("ONE row: that event add, a lead, try 1, succeeded, the Calendar capability", len(got) == 1 and got[0][:2] == (CAPABILITY, "succeeded") and got[0][4] == "lead"
                  and got[0][5] == str(lid) and got[0][6] == 1 and got[0][7].startswith(f"event:{lid}:"), got)
            check("connect() is not recorded: no workspace-level row, nothing for the OAuth exchange, the calendar made or the connection", all(x[4] == "lead" for x in got) and "exchange" in fake.ops)

            print("\n1b. a good connect with nothing to add: good reads are not recorded")
            reset(urls)
            r = callback(owner, fake)
            time.sleep(0.5)
            check("connected, and no row at all", r.status_code == 303 and rows(urls, ws) == [], rows(urls, ws))

            print("\n2. the first sync fails: an answer that is an error")
            for stage, script, category, step in (("busy", [(500, {})], "provider_error", "busy"),):
                reset(urls)
                fake.script["busy"] = list(script)
                r = callback(owner, fake)
                got = wait_rows(urls, ws, 1)
                check("still connected and back to Settings: the route's handling is unchanged (sync_one marks the problem and returns)", r.status_code == 303
                      and r.headers["location"].endswith("calendar=connected#calendar") and connection(urls, ws) == ("connected",), (r.status_code, r.headers))
                check("one workspace-level read row: failed / provider_error, step and kind in its key, no try number",
                      len(got) == 1 and got[0][:3] == (CAPABILITY, "failed", category) and got[0][4] == "workspace" and got[0][5] == str(ws) and got[0][6] is None
                      and got[0][7].startswith(f"read:{step}:"), got)

            print("\n3. revoked access")
            reset(urls)
            fake.script["refresh"] = [(400, {"error": "invalid_grant"})]
            r = callback(owner, fake)
            got = wait_rows(urls, ws, 1)
            check("a read refused as revoked: the connection is broken as before, the route still answers connected", r.status_code == 303 and connection(urls, ws) == ("broken",), (r.status_code, connection(urls, ws)))
            check("recorded as failed / token_revoked, step 'refresh', the workspace", len(got) == 1 and got[0][1:3] == ("failed", "token_revoked") and got[0][7].startswith("read:refresh:"), got)
            reset(urls)
            lid = add_lead(urls, ws, emp)
            fake.script["add"] = [(401, {"error": {"status": "UNAUTHENTICATED"}})]
            r = callback(owner, fake)
            got = wait_rows(urls, ws, 1)
            check("an event add refused as revoked: failed / token_revoked on the lead, the connection broken, the lead not marked", len(got) == 1 and got[0][1:3] == ("failed", "token_revoked")
                  and got[0][4] == "lead" and connection(urls, ws) == ("broken",) and lead_state(urls, lid)[0] == "", (got, lead_state(urls, lid)))

            print("\n4. no answer (timeouts)")
            reset(urls)
            lid = add_lead(urls, ws, emp)
            fake.script["add"] = [httpx.ReadTimeout("slow")]
            r = callback(owner, fake)
            got = wait_rows(urls, ws, 1)
            check("an event add with no answer: failed / unclear, 'may or may not have been added'; the lead has one try, as ever",
                  len(got) == 1 and got[0][1:3] == ("failed", "unclear") and "may or may not" in got[0][3] and lead_state(urls, lid) == ("", 1) and r.status_code == 303, (got, lead_state(urls, lid)))
            reset(urls)
            fake.script["busy"] = [httpx.ConnectTimeout("slow")]
            r = callback(owner, fake)
            got = wait_rows(urls, ws, 1)
            check("a busy read with no answer: timed_out / timeout, step 'busy'", len(got) == 1 and got[0][1:3] == ("timed_out", "timeout") and got[0][7].startswith("read:busy:") and r.status_code == 303, got)

            print("\n5. an exception out of sync_one: the route logs and carries on, and what was noted is still submitted")
            reset(urls)
            lid = add_lead(urls, ws, emp)
            fake.script["add"] = [RuntimeError("boom with +919876543210 and owner@example.com")]
            r = callback(owner, fake)
            got = wait_rows(urls, ws, 1)
            with psycopg.connect(urls.admin) as c:
                detail = repr(c.execute("SELECT error_detail FROM task_runs").fetchall())
            check("the route still redirects to connected (existing handling: the loop tries again)", r.status_code == 303 and r.headers["location"] == "/settings?calendar=connected#calendar", (r.status_code, r.headers))
            check("the attempt that really happened is recorded after the exception: failed / internal_error, the class name only",
                  len(got) == 1 and got[0][1:3] == ("failed", "internal_error") and "RuntimeError" in detail and "boom" not in repr(got) and "9876543210" not in repr(got) and "@" not in repr(got), got)
            check("the lead is not marked (as before) and the next scheduled pass adds it", lead_state(urls, lid) == ("", 0))

            print("\n6. the callback and the scheduled worker, in the same workspace, adding the same event at the same moment")
            reset(urls)
            lid = add_lead(urls, ws, emp)
            with psycopg.connect(urls.admin, autocommit=True) as c:
                c.execute("INSERT INTO calendar_connections (workspace_id, google_email, calendar_id, refresh_token, connected_at)"
                          " VALUES (%s, %s, 'cal-old@group.calendar.google.com', %s, now() - interval '1 day')", (ws, T.GOOGLE_EMAIL, gcal.seal(config.secret, ws, T.REFRESH)))
            fake.calendars.add("cal-old@group.calendar.google.com")
            fake.slow["add"] = 1.0
            saved = gcal.SYNC_EVERY_S
            gcal.SYNC_EVERY_S = 0.2
            try:
                with TestClient(app(loop=True), follow_redirects=False) as owner2:
                    owner2.cookies.update(session_cookies)  # the same signed-in session (another sign-in would be an OTP resend)
                    end = time.time() + 5
                    while time.time() < end and "add" not in fake.ops:
                        time.sleep(0.02)  # the scheduled pass is now inside its add
                    started = "add" in fake.ops
                    r = callback(owner2, fake)  # reconnecting while it is in flight
                    got = wait_rows(urls, ws, 2, seconds=8)
                    time.sleep(0.6)
                    got = rows(urls, ws)
            finally:
                gcal.SYNC_EVERY_S = saved
                fake.slow.clear()
            adds = [x for x in got if x[4] == "lead"]
            check("the scheduled pass was inside its add when the callback began", started)
            check("both are recorded as their own attempts (different keys), both succeeded; Google holds ONE event; the lead is added once",
                  len(adds) >= 2 and len({x[7] for x in adds}) == len(adds) and all(x[1] == "succeeded" for x in adds)
                  and sum(1 for e in fake.events if e == "cv" + lid.hex) == 1 and lead_state(urls, lid)[0] == "added" and r.status_code == 303, (adds, lead_state(urls, lid)))

        # ------------------------------------------------------------------ one list twice, two instances, isolation
        print("\n7. the same list handed over twice; and by two instances")

        async def dedupe_and_isolation():
            db = Database(urls.dashboard)
            await db.open()
            try:
                reset(urls)
                other_ws, other_emp = second_workspace(urls, "Other Co", config)
                lead_a = add_lead(urls, ws, emp)
                lead_b = add_lead(urls, other_ws, other_emp, "Someone Else")
                with psycopg.connect(urls.admin, autocommit=True) as c:
                    c.execute("INSERT INTO calendar_connections (workspace_id, google_email, calendar_id, refresh_token, connected_at)"
                              " VALUES (%s, %s, 'cal-a@group.calendar.google.com', %s, now() - interval '1 day')", (ws, T.GOOGLE_EMAIL, gcal.seal(config.secret, ws, T.REFRESH)))
                fake.calendars.update({"cal-a@group.calendar.google.com", "cal-b@group.calendar.google.com"})
                api = gcal.GoogleCalendarApi(config, transport=httpx.MockTransport(fake))
                attempts: list = []
                await gcal.sync_one(db, config, api, ws, None, attempts)
                attempts_b: list = []
                await gcal.sync_one(db, config, api, other_ws, None, attempts_b)
                one, two = Recorder(db, flush_timeout_s=3.0), Recorder(db, flush_timeout_s=3.0)  # two dashboard instances
                for rec, batch in ((one, attempts), (one, attempts), (two, attempts), (two, attempts_b)):
                    rec.submit(batch)
                    if rec._inflight is not None:
                        await rec._inflight
                got = rows(urls)
                mine, theirs = rows(urls, ws), rows(urls, other_ws)
                check("handed over twice by one instance and by a second one: the table's unique key keeps ONE row for the attempt (the database decides)",
                      len(mine) == 1 and len(attempts) == 1, (mine, len(attempts)))
                check("the second instance's copies were counted as duplicates, not errors", two.duplicates >= 1 and one.duplicates >= 1 and one.batches_failed == 0 and two.batches_failed == 0, (one.stats(), two.stats()))
                check("each workspace holds only its own row, about its own lead", len(theirs) == 1 and theirs[0][5] == str(lead_b) and mine[0][5] == str(lead_a) and len(got) == 2, got)
                async with db.workspace(other_ws, None) as q:
                    seen = await q.all("SELECT subject_id::text AS s FROM task_runs WHERE workspace_id = %(ws)s")
                    blind = await q.all("SELECT subject_id FROM task_runs WHERE workspace_id <> %(ws)s")
                check("row security: a workspace reads its own rows and none of the other's", [x["s"] for x in seen] == [str(lead_b)] and blind == [], (seen, blind))
            finally:
                await db.close()

        asyncio.run(dedupe_and_isolation())

        # ------------------------------------------------------------------ a database failure at submission
        print("\n8. the table locked, then gone, while the route submits")
        with TestClient(app(), follow_redirects=False) as owner:
            owner.cookies.update(session_cookies)
            recorder = task_runs.active()
            reset(urls)
            lid = add_lead(urls, ws, emp)
            locker = psycopg.connect(urls.admin, autocommit=False)
            locker.execute("LOCK TABLE task_runs IN ACCESS EXCLUSIVE MODE")
            began = time.perf_counter()
            r = callback(owner, fake)
            took = time.perf_counter() - began
            time.sleep(2.2)  # past the recorder's own 1.5 s limit
            locker.rollback()
            locker.close()
            check("table locked: the route answers as ever, quickly, and the event was added", r.status_code == 303 and lead_state(urls, lid) == ("added", 1) and took < 4, (r.status_code, took))
            check("the batch was dropped and counted, nothing written, nothing raised", recorder.dropped_failed >= 1 and rows(urls, ws) == [], recorder.stats())
            with psycopg.connect(urls.admin, autocommit=True) as c:
                c.execute(OVERRIDE + (ROOT / "docs" / "TASK_RUNS_ROLLBACK.sql").read_text(encoding="utf-8"))
            reset_ok = True
            try:
                with psycopg.connect(urls.admin, autocommit=True) as c:
                    c.execute("DELETE FROM calendar_connections")
                    c.execute("DELETE FROM leads")
                lid = add_lead(urls, ws, emp, "Second")
                before = recorder.dropped_failed
                r = callback(owner, fake)
                time.sleep(1.0)
                check("table gone: the route answers as ever, the lead is added, the batch is dropped and counted", r.status_code == 303 and lead_state(urls, lid) == ("added", 1)
                      and recorder.dropped_failed > before, (r.status_code, recorder.stats()))
            finally:
                with psycopg.connect(urls.admin, autocommit=True) as c:
                    c.execute((ROOT / "dashboard" / "migrations" / "0085_task_runs.sql").read_text(encoding="utf-8"))
            del reset_ok

        # ------------------------------------------------------------------ the flag off
        print("\n9. TASK_RUNS off: the route is the route it was")
        with TestClient(app(config_for(urls.dashboard, "0")), follow_redirects=False) as owner:
            owner.cookies.update(session_cookies)
            reset(urls)
            lid = add_lead(urls, ws, emp)
            fake.script["busy"] = [(500, {})]
            r = callback(owner, fake)
            time.sleep(0.5)
            check("no recorder, the same redirect, the lead handled as before (the busy read failed, the add went ahead), no row", task_runs.active() is None and r.status_code == 303
                  and lead_state(urls, lid) == ("", 0) and rows(urls) == [], (task_runs.active(), r.status_code, lead_state(urls, lid), rows(urls)))

    # ---------------------------------------------------------------------- the registry, the docs and deploy.sh
    print("\n10. the registry, the documentation, deploy.sh")
    claims = {e.id for e in capabilities.ENTRIES if "task_runs" in e.records_in}
    check("the registry's claims are exactly the hooked capabilities, the three Stage C ones among them", claims == set(task_runs.HOOKED)
          and {"worker.dialer", "worker.low_credit_emails", CAPABILITY} <= claims and len(claims) == 6, claims)
    notes = capabilities.REGISTRY[CAPABILITY].tracking
    check("the Calendar note says the connect route's first sync is recorded, and that connecting itself is not", "connect" in notes.lower() and "first sync" in notes.lower(), notes)
    check("no capability outside the table's six is claimed", claims <= set(task_runs.CAPABILITIES), claims)
    docs = (ROOT / "docs" / "TASK_RUNS.md").read_text(encoding="utf-8")
    for needle in ("Stages A, B, C1, C2 and C3", "## The low-credit email (Stage C1)", "## The Google Calendar worker (Stage C2)", "## The Calendar connect route (Stage C3)", "## Duplicates and failure isolation",
                   "## Stage C at a glance", "failed` / `unclear`", "token_revoked", "read:{step}:{kind}:{hour}", "credit:{threshold in paise}:{India day}", "## Known gaps (accepted)"):
        check(f"docs/TASK_RUNS.md says: {needle}", needle in docs, needle)
    deploy = (ROOT / "deploy.sh").read_text(encoding="utf-8")
    listed = deploy.split("LOCAL_TESTS=(", 1)[1].split(")", 1)[0].split()
    check("deploy.sh runs every Stage A-C test", all(t in listed for t in ("test_task_runs_db", "test_task_runs_recorder", "test_task_runs_dialer", "test_task_runs_email",
                                                                         "test_task_runs_calendar", "test_task_runs_calendar_connect")), listed[-8:])
    check("every test file named in deploy.sh exists", all((ROOT / f"{t}.py").exists() for t in listed if t.startswith("test_task_runs")))

    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
