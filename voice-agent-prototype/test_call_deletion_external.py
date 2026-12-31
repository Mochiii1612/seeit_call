"""Call deletion, hardening: what the first pass left to a later one (on top of test_call_deletion.py, which it reuses for the world).

  a lead's details: protected unless the call is KNOWN to have made them (legacy, hand-made, WhatsApp, edited by a person)
  Google Calendar: the event made from the lead is deleted or rewritten without the call's information, read back, with a revoked connection,
                   a missing event, tries, leases that run out, a change Google does not really make
  Google Sheets:   the Pipeline's sheet rewritten from the database and READ BACK; unrelated rows intact; a revoked or missing connection
  the report:      what is deleted, pending, failed, or cannot be recalled; never "deleted" for a WhatsApp message or a server log
  the database:    every function's definer rights and search path, who may claim and report which step, the steps' leases
Real PostgreSQL, the real agent writer, a fake Google Calendar, a fake Google Sheets, a fake Supabase, real files. Test data only.
"""
import asyncio
import json
import sys
import tempfile
import time
import uuid
import warnings
from pathlib import Path
from urllib.parse import unquote, urlsplit

warnings.filterwarnings("ignore")

import httpx  # noqa: E402
import psycopg  # noqa: E402

import test_dashboard_calendar as T  # noqa: E402  (its settings, secrets and constants)
from dashboard import call_deletion as cd, gcal, pipeline_sheet  # noqa: E402
from dashboard.db import Database  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from test_call_deletion import World  # noqa: E402
from voice_agent import call_cleanup  # noqa: E402

failures = 0
ROOT = Path(__file__).resolve().parent
CAL = "callvilo-cal@group.calendar.google.com"
SHEET = "sheet-1"


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:600]}" if detail != "" and not ok else ""))


class FakeCalendar:
    """Google Calendar: the token endpoint and an event's GET, PATCH and DELETE, with failures on demand."""

    def __init__(self) -> None:
        self.events: dict[tuple[str, str], dict] = {}
        self.revoked = False
        self.unreachable = 0
        self.fail_patch = 0
        self.ignore_patch = False       # answers 200 and changes nothing
        self.requests: list[str] = []

    def put(self, event_id: str, **fields) -> None:
        self.events[(CAL, event_id)] = {"id": event_id, "status": "confirmed", "summary": "Call back: Ravi, Lake View",
                                        "description": "Phone: +91 98000 00001\nBudget: 1,900 rupees\n\nAsked about solar.\n\nAgreed on a call answered by Swathi (Callvilo).\n"
                                                       "The conversation: https://app.callvilo.tech/conversations/abc",
                                        "start": {"dateTime": "2027-01-05T10:00:00+05:30"}, "end": {"dateTime": "2027-01-05T10:30:00+05:30"}, **fields}

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requests.append(f"{request.method} {url.split('?')[0].rsplit('/', 1)[-1]}")
        if url.startswith("https://oauth2.googleapis.com/token"):
            return httpx.Response(400, json={"error": "invalid_grant"}) if self.revoked else httpx.Response(200, json={"access_token": "ya29.test", "expires_in": 3599})
        if self.unreachable:
            self.unreachable -= 1
            raise httpx.ConnectError("no route")
        parts = urlsplit(url).path.removeprefix("/calendar/v3").split("/")      # ['', 'calendars', cal, 'events', id]
        key = (unquote(parts[2]), unquote(parts[4]))
        event = self.events.get(key)
        if request.method == "GET":
            return httpx.Response(200, json=event) if event else httpx.Response(404, json={})
        if request.method == "PATCH":
            if self.fail_patch:
                self.fail_patch -= 1
                return httpx.Response(500, json={})
            if event is None:
                return httpx.Response(404, json={})
            if not self.ignore_patch:
                event.update(json.loads(request.content))
            return httpx.Response(200, json=event)
        if request.method == "DELETE":
            return httpx.Response(204) if self.events.pop(key, None) is not None else httpx.Response(404, json={})
        return httpx.Response(500, json={})


class FakeSheets:
    """Google Sheets: the token endpoint, the tab list, and clear / write / read of ranges. Google gives rows back with trailing blanks trimmed."""

    def __init__(self) -> None:
        self.tabs: dict[str, list[list[str]]] = {}
        self.revoked = False
        self.drop_writes = False
        self.writes = 0

    @staticmethod
    def tab(range_: str) -> str:
        return range_.split("'!")[0].lstrip("'")

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith("https://oauth2.googleapis.com/token"):
            return httpx.Response(400, json={"error": "invalid_grant"}) if self.revoked else httpx.Response(200, json={"access_token": "ya29.sheet", "expires_in": 3599})
        path = urlsplit(url).path.removeprefix("/v4/spreadsheets/")
        if request.method == "GET" and path == SHEET:
            return httpx.Response(200, json={"sheets": [{"properties": {"title": t}} for t in pipeline_sheet.TABS]})
        if request.method == "POST" and path.endswith("values:batchClear"):
            for r in json.loads(request.content)["ranges"]:
                self.tabs[self.tab(r)] = []
            return httpx.Response(200, json={})
        if request.method == "POST" and path.endswith("values:batchUpdate"):
            self.writes += 1
            if not self.drop_writes:
                for d in json.loads(request.content)["data"]:
                    self.tabs[self.tab(d["range"])] = d["values"]
            return httpx.Response(200, json={})
        if request.method == "GET" and path.endswith("values:batchGet"):
            ranges = request.url.params.get_list("ranges")
            return httpx.Response(200, json={"valueRanges": [{"values": pipeline_sheet.trimmed(self.tabs.get(self.tab(r), []))} for r in ranges]})
        return httpx.Response(500, json={})


class Setup:
    def __init__(self, world: World, urls) -> None:
        self.w, self.urls = world, urls
        self.settings = T.settings(urls.dashboard)
        self.cal, self.sheets = FakeCalendar(), FakeSheets()
        self.calendar_api = gcal.GoogleCalendarApi(self.settings, transport=httpx.MockTransport(self.cal))
        self.sheet_api = pipeline_sheet.SheetsApi(self.settings, transport=httpx.MockTransport(self.sheets))
        with world.admin() as c:
            c.execute("INSERT INTO calendar_connections (workspace_id, google_email, calendar_id, refresh_token, connected_at) VALUES (%s, %s, %s, %s, now() - interval '30 days')",
                      (world.ws, T.GOOGLE_EMAIL, CAL, gcal.seal(self.settings.secret, world.ws, "refresh-ok")))
            c.execute("INSERT INTO pipeline_sheets (workspace_id, google_email, spreadsheet_id, refresh_token) VALUES (%s, %s, %s, %s)",
                      (world.ws, T.GOOGLE_EMAIL, SHEET, pipeline_sheet.seal(self.settings.secret, world.ws, "refresh-ok")))

    def event_for(self, call: dict, **fields) -> str:
        event_id = "cv" + call["lead"].hex
        self.cal.put(event_id, **fields)
        with self.w.admin() as c:
            c.execute("UPDATE leads SET calendar_state = 'added', calendar_event_id = %s WHERE id = %s", (event_id, call["lead"]))
        return event_id

    async def finish(self, db, rounds=3) -> None:
        for _ in range(rounds):
            await cd.process_storage(db, self.w.store, self.w.fetched)
            await cd.process_calendar(db, self.settings, self.calendar_api)
            await cd.process_sheet(db, self.settings, self.sheet_api)
            await call_cleanup.Cleaner(self.urls.agent, self.w.root, store=self.w.store, ops_store=self.w.ops, bus=self.w.bus).run_once()

    def due_now(self) -> None:
        self.w.due_now()
        with self.w.admin() as c:
            c.execute("UPDATE call_cleanups SET calendar_next_at = now(), sheet_next_at = now(), calendar_lease_until = NULL, sheet_lease_until = NULL")

    def step(self, call) -> tuple:
        return self.w.rows("SELECT calendar_state, calendar_action, sheet_state, state, calendar_attempts, sheet_attempts, last_error FROM call_cleanups WHERE call_ref = %s", call["id"])[0]


# ---------------------------------------------------------------------------------------------------------------------- scenarios

async def leads_are_protected(w: World, db) -> None:
    print("\n1. a lead's details: protected unless the call is KNOWN to have made them")
    details = [{"key": "name", "label": "Name", "value": "Meera"}, {"key": "locality", "label": "Area", "value": "Hill Road"}]
    fresh = await w.call(caller="919800001001", details=details)
    legacy = await w.call(caller="919800001002", details=details, callback_at=time.time() + 3 * 86400)
    with w.admin() as c:   # a lead as 0087 found it: nothing records where its details came from
        c.execute("UPDATE leads SET call_derived = false WHERE id = %s", (legacy["lead"],))
    by_hand = await w.call(caller="919800001003", details=details)
    with w.admin() as c:   # the conversation page's "add a lead" button: the dashboard's role makes the lead, for a call that has none
        c.execute("DELETE FROM leads WHERE id = %s", (by_hand["lead"],))
    with psycopg.connect(w.urls.dashboard, autocommit=True) as d:
        d.execute("SELECT set_config('app.workspace_id', %s, false), set_config('app.user_id', %s, false)", (str(w.ws), str(w.owner.user_id)))
        made = d.execute("INSERT INTO leads (workspace_id, call_id, caller_number, fields, outcome, call_derived) VALUES (%s, %s, '+919800001003', %s, 'call_back', true) RETURNING id",
                         (w.ws, by_hand["id"], json.dumps({"name": "Typed by the owner", "locality": "Typed Area"}))).fetchone()[0]
    wa = await w.call(caller="919800001004", details=details)
    with w.admin() as c:
        number = c.execute("INSERT INTO whatsapp_numbers (workspace_id, phone_number_id, waba_id, token, connected_via) VALUES (%s, '1234567890', '9876543210', '\\x00', 'admin') RETURNING id", (w.ws,)).fetchone()[0]
        chat = c.execute("INSERT INTO whatsapp_chats (workspace_id, number_id, user_id) VALUES (%s, %s, 'chat-1') RETURNING id", (w.ws, number)).fetchone()[0]
        c.execute("UPDATE leads SET wa_chat_id = %s WHERE id = %s", (chat, wa["lead"]))
    edited = await w.call(caller="919800001005", details=details, callback_at=time.time() + 3 * 86400)
    with psycopg.connect(w.urls.dashboard, autocommit=True) as d:
        d.execute("SELECT set_config('app.workspace_id', %s, false), set_config('app.user_id', %s, false)", (str(w.ws), str(w.owner.user_id)))
        d.execute("UPDATE leads SET fields = jsonb_set(fields, '{name}', '\"Meera Rao\"') WHERE id = %s", (edited["lead"],))
    marks = {n: w.rows("SELECT call_derived FROM leads WHERE id = %s", lid)[0][0] for n, lid in (("agent", fresh["lead"]), ("owner-made", made), ("whatsapp", wa["lead"]))}
    check("who made a lead is noted at the moment it is made: the phone agent's is call-derived; one made by the dashboard's role is not, even when it tries to say so", marks == {"agent": True, "owner-made": False, "whatsapp": True}, marks)
    check("a lead that existed before (call_derived false) is read as 'unknown', never as the call's", w.rows("SELECT call_derived FROM leads WHERE id = %s", legacy["lead"])[0][0] is False)
    snap = {n: w.rows("SELECT fields, outcome, callback_at FROM leads WHERE id = %s", lid)[0] for n, lid in (("legacy", legacy["lead"]), ("made", made), ("wa", wa["lead"]))}
    for call in (fresh, legacy, by_hand, wa, edited):
        await cd.delete_call(db, w.owner, call["id"])
    after = {n: w.rows("SELECT fields, outcome, callback_at, call_id FROM leads WHERE id = %s", lid)[0] for n, lid in (("fresh", fresh["lead"]), ("legacy", legacy["lead"]), ("made", made), ("wa", wa["lead"]), ("edited", edited["lead"]))}
    check("a legacy lead (provenance unknown): every detail, the outcome and the call-back time are KEPT; only the link to the call is cut",
          after["legacy"][:3] == snap["legacy"] and after["legacy"][3] is None and "Hill Road" in repr(after["legacy"]), after["legacy"])
    check("a lead the owner made by hand for a call: kept whole, whatever the call said", after["made"][:3] == snap["made"] and after["made"][0]["name"] == "Typed by the owner", after["made"])
    check("a lead from a WhatsApp chat: kept whole (its details are the chat's)", after["wa"][:3] == snap["wa"] and after["wa"][3] is None, after["wa"])
    check("a lead the phone agent made, nobody touched: what only the call put there is gone (details, outcome); the lead is kept", after["fresh"][0] == {} and after["fresh"][1] == "" and after["fresh"][3] is None, after["fresh"])
    check("a lead the agent made and a person then edited: the person's name stays, the area the call gave is gone", after["edited"][0] == {"name": "Meera Rao"} and after["edited"][3] is None, after["edited"])
    check("no lead was deleted by any of this: five calls, five leads kept", w.rows("SELECT count(*) FROM leads WHERE id = ANY(%s)", [fresh["lead"], legacy["lead"], made, wa["lead"], edited["lead"]])[0][0] == 5)
    check("a plain INSERT cannot forge the mark from the dashboard's role or the superuser's (only the agent's role sets it)", w.rows("SELECT call_derived FROM leads WHERE id = %s", made)[0][0] is False)


async def calendar_cleanup(w: World, db, x: Setup) -> None:
    print("\n2. the Google Calendar event")
    other_event = "cv-someone-elses-appointment"
    x.cal.put(other_event, summary="Dentist", description="Check-up at 4", start={"dateTime": "2027-01-06T16:00:00+05:30"})
    calls = {n: await w.call(caller=f"91980000{n:04d}") for n in (2001, 2002, 2003, 2004, 2005)}
    # a: the booking was the call's alone -> the event goes
    event_a = x.event_for(calls[2001])
    # b: a person set the call-back time -> the booking stands; the call's information leaves the event
    with w.admin() as c:
        c.execute("UPDATE leads SET callback_by_team = true, callback_at = now() + interval '2 days' WHERE id = %s", (calls[2002]["lead"],))
    event_b = x.event_for(calls[2002], start={"dateTime": "2027-01-07T11:30:00+05:30"})
    # c: a lead from before: unknown provenance -> protected -> redact, never delete
    with w.admin() as c:
        c.execute("UPDATE leads SET call_derived = false WHERE id = %s", (calls[2003]["lead"],))
    event_c = x.event_for(calls[2003])
    # d: the owner already deleted the event in Google
    calls_d = calls[2004]
    x.event_for(calls_d)
    x.cal.events.pop((CAL, "cv" + calls_d["lead"].hex))
    for key in (2001, 2002, 2003, 2004):
        r = await cd.delete_call(db, w.owner, calls[key]["id"])
        check(f"the lead of call {key} had an event: the calendar step is recorded as pending, not skipped", r.calendar == "pending")
    a_action, b_action, c_action = (x.step(calls[k])[1] for k in (2001, 2002, 2003))
    check("the action is decided in the transaction: delete when the booking was only the call's; redact when a person set it or its source is unknown", (a_action, b_action, c_action) == ("delete", "redact", "redact"), (a_action, b_action, c_action))
    before_other = dict(x.cal.events[(CAL, other_event)])
    await cd.process_calendar(db, x.settings, x.calendar_api)
    check("a: the event made from the call is deleted in Google, and the lead no longer says it has one", (CAL, event_a) not in x.cal.events
          and w.rows("SELECT calendar_state, calendar_event_id FROM leads WHERE id = %s", calls[2001]["lead"])[0] == ("", ""), x.cal.events.keys())
    ev = x.cal.events[(CAL, event_b)]
    check("b: the event stays at its time, with the call's phone number, details, summary, link and mention of the call gone: a generic description", ev["description"] == gcal.KEPT_DESCRIPTION
          and ev["start"] == {"dateTime": "2027-01-07T11:30:00+05:30"} and not any(s in json.dumps(ev) for s in ("98000", "1,900", "Asked about", "conversations/", "answered by")), ev)
    check("b: the lead keeps its call-back time and still says it has the event", w.rows("SELECT calendar_state, calendar_event_id FROM leads WHERE id = %s", calls[2002]["lead"])[0] == ("added", event_b))
    evc = x.cal.events[(CAL, event_c)]
    check("c: a lead of unknown provenance is never deleted from the calendar: its event is cleaned and stays", evc["description"] == gcal.KEPT_DESCRIPTION and evc["summary"].startswith("Call back: "), evc)
    check("d: an event the owner already deleted is not an error: nothing of the call is left there, the step is done", x.step(calls[2004])[0] == "done")
    check("another appointment in the same calendar, not made from any call, is untouched", x.cal.events[(CAL, other_event)] == before_other)
    check("the other appointments in that calendar and the other leads' events are the only ones changed: three deleted or cleaned, one untouched", len([k for k in x.cal.events if k[1] in (event_b, event_c, other_event)]) == 3)
    await x.finish(db, rounds=3)
    s = await cd.status(db, w.owner, calls[2001]["id"])
    check("every step done (storage, agent, calendar): only now 'fully deleted'", s.complete and s.calendar == "done", s)

    print("\n   failures: revoked, unreachable, a change Google does not make, a connection that is gone")
    revoked = calls[2005]
    x.event_for(revoked)
    await cd.delete_call(db, w.owner, revoked["id"])
    x.cal.revoked = True
    done, failed = await cd.process_calendar(db, x.settings, x.calendar_api)
    st = x.step(revoked)
    check("OAuth access revoked: the step fails by the class of the failure only, is waiting to be tried again, and the deletion is NOT complete", (done, failed) == (0, 1) and st[0] == "pending" and st[6] == "Revoked" and st[3] == "cleaning", st)
    for _ in range(6):
        x.due_now()
        await cd.process_calendar(db, x.settings, x.calendar_api)
    s = await cd.status(db, w.owner, revoked["id"])
    check("six failures: the step is 'failed' and the deletion says 'cleanup failed', never complete", s.calendar == "failed" and s.state == "cleanup_failed" and not s.complete, s)
    x.cal.revoked = False
    x.due_now()
    check("a failed step is not claimed again on its own", await cd.process_calendar(db, x.settings, x.calendar_api) == (0, 0))
    again = await cd.retry(db, w.owner, revoked["id"])
    check("after the connection is good again, a retry from an owner or manager puts it back", again.calendar == "pending", again)
    await x.finish(db, rounds=3)
    check("and then it completes: the event is gone, and the deletion is complete", (CAL, "cv" + revoked["lead"].hex) not in x.cal.events and (await cd.status(db, w.owner, revoked["id"])).complete)

    flaky = await w.call(caller="919800002010")
    evf = x.event_for(flaky)
    with w.admin() as c:
        c.execute("UPDATE leads SET callback_by_team = true, callback_at = now() + interval '2 days' WHERE id = %s", (flaky["lead"],))
    await cd.delete_call(db, w.owner, flaky["id"])
    x.cal.unreachable = 1
    await cd.process_calendar(db, x.settings, x.calendar_api)
    check("Google not answering: tried again later, class name only", x.step(flaky)[0] == "pending" and x.step(flaky)[6] == "Unreachable", x.step(flaky))
    x.due_now()
    x.cal.fail_patch = 1
    await cd.process_calendar(db, x.settings, x.calendar_api)
    check("Google answering with an error: tried again later", x.step(flaky)[0] == "pending" and x.step(flaky)[4] == 2, x.step(flaky))
    x.due_now()
    x.cal.ignore_patch = True
    await cd.process_calendar(db, x.settings, x.calendar_api)
    check("Google answering 'ok' without changing the event is NOT taken for success: the read-back finds the old description and fails the step", x.step(flaky)[0] == "pending"
          and x.step(flaky)[6] == "Unverified" and "Asked about" in x.cal.events[(CAL, evf)]["description"], x.step(flaky))
    x.due_now()
    x.cal.ignore_patch = False
    await x.finish(db, rounds=3)
    check("and when it does work, the step completes and the event is clean", x.cal.events[(CAL, evf)]["description"] == gcal.KEPT_DESCRIPTION and (await cd.status(db, w.owner, flaky["id"])).complete)

    gone = await w.call(caller="919800002011")
    x.event_for(gone)
    await cd.delete_call(db, w.owner, gone["id"])
    with w.admin() as c:
        saved = c.execute("SELECT * FROM calendar_connections").fetchall()
        c.execute("DELETE FROM calendar_connections")
    await cd.process_calendar(db, x.settings, x.calendar_api)
    st = x.step(gone)
    check("the owner disconnected the calendar: the event cannot be reached, so the step fails honestly (the copy is in their Google account) and is not complete", st[0] == "pending" and st[6] == "NotConnected"
          and not (await cd.status(db, w.owner, gone["id"])).complete, st)
    with w.admin() as c:
        c.execute("INSERT INTO calendar_connections (workspace_id, google_email, calendar_id, refresh_token, connected_at) VALUES (%s, %s, %s, %s, now())",
                  (w.ws, T.GOOGLE_EMAIL, CAL, gcal.seal(x.settings.secret, w.ws, "refresh-ok")))
    x.due_now()
    await x.finish(db, rounds=3)
    check("reconnected: the next try completes it", (await cd.status(db, w.owner, gone["id"])).complete and (CAL, "cv" + gone["lead"].hex) not in x.cal.events)
    del saved


async def leases_and_claims(w: World, db, x: Setup) -> None:
    print("\n3. leases that run out, and two workers at once")
    calls = []
    for i in range(4):
        c = await w.call(caller=f"91980000300{i}")
        x.event_for(c)
        await cd.delete_call(db, w.owner, c["id"])
        calls.append(c)
    mine = await cd._claim(db, "calendar", 10)
    check("a claim takes every due row and leases it (a worker that dies halfway holds it for five minutes)", len(mine) >= 4 and all(r["calendar_action"] in ("delete", "redact") for r in mine))
    check("the claimed rows are not handed to a second worker while the lease holds", await cd._claim(db, "calendar", 10) == [])
    with w.admin() as c:
        c.execute("UPDATE call_cleanups SET calendar_lease_until = now() - interval '1 second' WHERE calendar_state = 'working'")
    again = await cd._claim(db, "calendar", 10)
    check("a lease that has run out is claimed again, and the step simply starts over (every step is safe to repeat)", {r["id"] for r in again} == {r["id"] for r in mine})
    for r in again:
        await cd._report(db, r, "calendar", True, "")
    check("reporting a step that is done, twice, changes nothing", await cd._report(db, again[0], "calendar", False, "Boom") is None and w.rows("SELECT calendar_state FROM call_cleanups WHERE id = %s", again[0]["id"])[0][0] == "done")
    # eight claimers at once for fresh rows: each row goes to exactly one
    fresh = []
    for i in range(6):
        c = await w.call(caller=f"91980000310{i}")
        x.event_for(c)
        await cd.delete_call(db, w.owner, c["id"])
        fresh.append(c)
    got = await asyncio.gather(*[cd._claim(db, "calendar", 2) for _ in range(5)])
    ids = [r["id"] for rows in got for r in rows]
    check("five workers claiming at the same time: no row goes to two of them", len(ids) == len(set(ids)) and len(ids) >= 6, (len(ids), len(set(ids))))
    for rows in got:
        for r in rows:
            await cd._report(db, r, "calendar", True, "")
    await x.finish(db, rounds=3)
    del calls


async def sheet_cleanup(w: World, db, x: Setup) -> None:
    print("\n4. the Pipeline's Google Sheet")
    keep = await w.call(caller="919800004001")
    gone = await w.call(caller="919800004002")
    quiet = await w.call(caller="919800004003")
    with w.admin() as c:
        c.execute("DELETE FROM pipeline_events WHERE call_id = %s", (quiet["id"],))
    line = await pipeline_sheet.sync_one(db, x.settings, x.sheet_api, w.ws, force=True)
    before = {t: [list(r) for r in rows] for t, rows in x.sheets.tabs.items()}
    check("the sheet holds both calls under 'All calls' before", len(before["All calls"]) >= 3 and line.endswith("rows)"), (line, len(before["All calls"])))
    r = await cd.delete_call(db, w.owner, gone["id"])
    r_quiet = await cd.delete_call(db, w.owner, quiet["id"])
    check("a call the sheet listed makes the sheet step pending; a call it never listed does not need one", r.sheet == "pending" and r_quiet.sheet == "not_required", (r.sheet, r_quiet.sheet))
    other_rows = {t: rows for t, rows in before.items() if t != "All calls"}
    done, failed = await cd.process_sheet(db, x.settings, x.sheet_api)
    after = x.sheets.tabs
    check("the sheet step: rewritten from the database and read back; the deleted call's line is gone", (done, failed) == (1, 0) and len(after["All calls"]) == len(before["All calls"]) - 1, (done, failed))
    check("the other call's line, and every other tab (people, colleges, to-do), are exactly as they were", all(after[t] == rows for t, rows in other_rows.items())
          and any("Talked about the course" in " ".join(row) for row in after["All calls"]), [t for t in other_rows if after[t] != other_rows[t]])
    async with db.workspace(w.ws, None) as q:
        expected = await pipeline_sheet.tables(q, False, x.settings.dashboard_url, __import__("zoneinfo").ZoneInfo("Asia/Kolkata"))
    check("what is in the sheet equals what the database says it should hold, cell for cell (that is the check the step is done on)", pipeline_sheet.same(expected, after))
    writes = x.sheets.writes
    # the sheet's own sync got there first: the step finds it already clean and writes nothing more
    third = await w.call(caller="919800004004")
    await pipeline_sheet.sync_one(db, x.settings, x.sheet_api, w.ws, force=True)
    await cd.delete_call(db, w.owner, third["id"])
    await pipeline_sheet.sync_one(db, x.settings, x.sheet_api, w.ws)
    writes = x.sheets.writes
    await cd.process_sheet(db, x.settings, x.sheet_api)
    check("if the sheet's own next sync already wrote it, the step checks, finds it clean and does not write again", x.sheets.writes == writes and x.step(third)[2] == "done", (x.sheets.writes, writes, x.step(third)))
    await x.finish(db, rounds=2)

    print("\n   failures")
    bad = await w.call(caller="919800004010")
    await pipeline_sheet.sync_one(db, x.settings, x.sheet_api, w.ws, force=True)
    await cd.delete_call(db, w.owner, bad["id"])
    x.sheets.revoked = True
    await cd.process_sheet(db, x.settings, x.sheet_api)
    check("access revoked: the step fails by class name, is waiting to be tried again, and the deletion is not complete", x.step(bad)[2] == "pending" and x.step(bad)[6] == "Revoked" and not (await cd.status(db, w.owner, bad["id"])).complete, x.step(bad))
    x.sheets.revoked = False
    x.sheets.drop_writes = True
    x.due_now()
    await cd.process_sheet(db, x.settings, x.sheet_api)
    check("a write that Google accepts and does not keep is NOT taken for success: the read-back does not match, so the step fails", x.step(bad)[2] == "pending" and x.step(bad)[6] == "Unverified", x.step(bad))
    for _ in range(6):
        x.due_now()
        await cd.process_sheet(db, x.settings, x.sheet_api)
    check("six failures: 'cleanup failed', never complete", (await cd.status(db, w.owner, bad["id"])).state == "cleanup_failed")
    x.sheets.drop_writes = False
    await cd.retry(db, w.manager, bad["id"])
    await x.finish(db, rounds=3)
    check("after a retry, with the sheet working again, it completes", (await cd.status(db, w.owner, bad["id"])).complete)
    lost = await w.call(caller="919800004011")
    await pipeline_sheet.sync_one(db, x.settings, x.sheet_api, w.ws, force=True)
    await cd.delete_call(db, w.owner, lost["id"])
    with w.admin() as c:
        c.execute("DELETE FROM pipeline_sheets")
    await cd.process_sheet(db, x.settings, x.sheet_api)
    check("the sheet was disconnected: the copy in the owner's Drive cannot be reached, so the step fails honestly and the deletion is not complete", x.step(lost)[2] == "pending" and x.step(lost)[6] == "NotConnected"
          and not (await cd.status(db, w.owner, lost["id"])).complete, x.step(lost))


async def reporting(w: World, db, x: Setup) -> None:
    print("\n5. what a person is told")
    now = cd.Deletion("deleted", "database_deleted", "pending", "pending", "pending", "pending")
    rep = {r.key: r for r in cd.external_report(now)}
    check("right after the commit: deleted from Callvilo; the rest pending; WhatsApp and server logs cannot be recalled", rep["callvilo"].state == "deleted" and rep["recordings"].state == "pending" and rep["calendar"].state == "pending"
          and rep["sheet"].state == "pending" and rep["whatsapp"].state == "cannot_recall" and rep["logs"].state == "cannot_recall", rep)
    done = {r.key: r for r in cd.external_report(cd.Deletion("already_deleted", "fully_deleted", "done", "done", "not_required", "not_required"))}
    check("everything done: recordings deleted, no calendar event or sheet to clean, and STILL the two copies that cannot be recalled are said so", done["recordings"].state == "deleted" and done["calendar"].state == "not_applicable"
          and done["sheet"].state == "not_applicable" and done["whatsapp"].state == "cannot_recall" and done["logs"].state == "cannot_recall")
    failed = {r.key: r for r in cd.external_report(cd.Deletion("already_deleted", "cleanup_failed", "done", "failed", "failed", "done"))}
    check("a failed step is reported as failed, with what to do", failed["recordings"].state == "failed" and failed["calendar"].state == "failed" and "retry" in failed["calendar"].detail.lower() and failed["sheet"].state == "deleted")
    mixed = {r.key: r for r in cd.external_report(cd.Deletion("already_deleted", "cleanup_in_progress", "done", "pending", "done", "working"))}
    check("recordings count as deleted only when BOTH the storage and the agent's step are done", mixed["recordings"].state == "pending" and mixed["calendar"].state == "deleted" and mixed["sheet"].state == "pending")
    every = [r for d in (now, cd.Deletion("x", "fully_deleted", "done", "done", "done", "done"), cd.Deletion("x", "cleanup_failed", "failed", "failed", "failed", "failed")) for r in cd.external_report(d)]
    check("whatever the state, the WhatsApp and server-log entries never say 'deleted', and never claim a recall", all(r.state == "cannot_recall" and "cannot" in r.detail.lower() and "deleted" not in r.label.lower() for r in every if r.key in ("whatsapp", "logs")))
    check("no report is made for a call that was never deleted", cd.external_report(cd.Deletion("not_found")) == [] and cd.external_report(cd.Deletion("refused")) == [])
    wording = " ".join(r.label + " " + r.detail for r in every)
    check("the wording carries no number, address, id or provider text", not any(s in wording for s in ("@", "://", "919", "CALL-", "sheet-1", CAL)))
    call = await w.call(caller="919800005001")
    r = await cd.delete_call(db, w.owner, call["id"])
    live = {i.key: i.state for i in cd.external_report(r)}
    check("from a real deletion: deleted from Callvilo at once, the recording pending until the workers have run", live["callvilo"] == "deleted" and live["recordings"] == "pending", live)
    await x.finish(db, rounds=3)
    fin = {i.key: i.state for i in cd.external_report(await cd.status(db, w.owner, call["id"]))}
    check("and after them: the recording deleted, the rest not applicable, and the two that cannot be recalled still said so", fin == {"callvilo": "deleted", "recordings": "deleted", "calendar": "not_applicable", "sheet": "not_applicable",
                                                                                                                       "whatsapp": "cannot_recall", "logs": "cannot_recall"}, fin)


def database_review(w: World) -> None:
    print("\n6. the database: definer rights, search paths, who may do what")
    with w.admin() as c:
        fns = {r[0]: (r[1], r[2]) for r in c.execute("SELECT p.proname, p.prosecdef, coalesce(p.proconfig::text, '') FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace WHERE n.nspname = 'public'"
                                                      " AND p.proname IN ('delete_call', 'call_deletion_status', 'call_deletion_retry', 'call_cleanup_claim', 'call_cleanup_report', 'call_cleanup_rollup',"
                                                      " 'calls_refuse_tombstoned', 'leads_note_provenance', 'leads_note_call_derived', 'task_runs_limit_update')").fetchall()}
        definers = {"delete_call", "call_deletion_status", "call_deletion_retry", "call_cleanup_claim", "call_cleanup_report", "calls_refuse_tombstoned"}
        execs = {f: {r: c.execute("SELECT has_function_privilege(%s, p.oid, 'EXECUTE') FROM pg_proc p WHERE p.proname = %s", (r, f)).fetchone()[0] for r in ("callvilo_dashboard", "callvilo_agent", "public")} for f in fns}
        rls = c.execute("SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname IN ('call_tombstones', 'call_cleanups')").fetchall()
        grants = c.execute("SELECT grantee, table_name FROM information_schema.role_table_grants WHERE table_name IN ('call_tombstones', 'call_cleanups') AND grantee IN ('callvilo_dashboard', 'callvilo_agent', 'PUBLIC')").fetchall()
    check("all ten objects exist; the six that act with the owner's rights are SECURITY DEFINER and the four others are not", set(fns) >= definers and len(fns) == 10 and all((fns[f][0] is True) == (f in definers) for f in fns), fns)
    check("every one of them has a pinned search path (pg_catalog first, no public)", all("search_path=pg_catalog, pg_temp" in v[1] for v in fns.values()), {f: v[1] for f, v in fns.items()})
    check("the five callable helpers and the tombstone guard: no EXECUTE for PUBLIC", all(execs[f]["public"] is False for f in definers))
    check("delete, status, retry: the dashboard's role only; the claim and report helpers: the two workers; the guard and the rollup: nobody calls them", execs["delete_call"] == {"callvilo_dashboard": True, "callvilo_agent": False, "public": False}
          and execs["call_deletion_retry"]["callvilo_agent"] is False and execs["call_cleanup_claim"] == {"callvilo_dashboard": True, "callvilo_agent": True, "public": False}
          and execs["call_cleanup_report"]["callvilo_agent"] is True and not any(execs["calls_refuse_tombstoned"][r] for r in ("callvilo_dashboard", "callvilo_agent", "public")))
    check("forced row-level security on both tables, and no grant to anyone", all(r[1] and r[2] for r in rls) and len(rls) == 2 and grants == [], (rls, grants))
    with psycopg.connect(w.urls.agent, autocommit=True) as a, psycopg.connect(w.urls.dashboard, autocommit=True) as d:
        def refused(conn, sql, *args) -> bool:
            try:
                conn.execute(sql, args)
                return False
            except psycopg.errors.InsufficientPrivilege:
                return True
        check("the agent's role: not the calendar step, not the sheet step, not the storage step", all(refused(a, "SELECT * FROM call_cleanup_claim(%s, 1)", s) for s in ("calendar", "sheet", "storage")))
        check("the dashboard's role: not the agent's step; and no step it makes up", refused(d, "SELECT * FROM call_cleanup_claim('agent', 1)") and refused(d, "SELECT * FROM call_cleanup_claim('everything', 1)")
              and refused(d, "SELECT call_cleanup_report(%s, 'agent', true, '')", uuid.uuid4()))
        check("nobody can report a step for a row it did not claim: a report on a step that is not 'working' changes nothing", d.execute("SELECT call_cleanup_report(%s, 'calendar', true, '')", (uuid.uuid4(),)).fetchone()[0] is None)
    check("the lead mark is a trigger the agent's role cannot skip, and the anonymising guard on task_runs is still there", w.rows("SELECT count(*) FROM pg_trigger WHERE tgname IN ('leads_call_derived', 'leads_provenance', 'task_runs_anonymise_only', 'calls_no_resurrection') AND NOT tgisinternal")[0][0] == 4)


async def go(w: World, urls) -> None:
    db = Database(urls.dashboard)
    await db.open()
    try:
        x = Setup(w, urls)
        await leads_are_protected(w, db)
        await calendar_cleanup(w, db, x)
        await leases_and_claims(w, db, x)
        await sheet_cleanup(w, db, x)
        await reporting(w, db, x)
        database_review(w)
    finally:
        await db.close()


def main() -> None:
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        world = World(urls, Path(tmp))
        asyncio.run(go(world, urls))
    print("\nthe docs and deploy.sh")
    docs = (ROOT / "docs" / "CALL_DELETION.md").read_text(encoding="utf-8")
    for needle in ("Protected leads", "Google Calendar event", "Google Sheet", "Server logs", "cannot be recalled", "call_derived"):
        check(f"docs/CALL_DELETION.md says: {needle}", needle in docs, needle)
    deploy = (ROOT / "deploy.sh").read_text(encoding="utf-8")
    check("deploy.sh runs this test", "test_call_deletion_external" in deploy.split("LOCAL_TESTS=(", 1)[1].split(")", 1)[0].split())
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
