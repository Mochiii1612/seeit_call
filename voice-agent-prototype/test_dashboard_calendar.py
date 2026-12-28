"""Google Calendar (dashboard/gcal.py, migrations/0013): connecting it from Settings, the sealed
token, the busy times the agent reads (voice_agent/booking.py read_diary, as callvilo_agent),
agreed callbacks added as events (once each, with the caller's full number), a deleted Callvilo
calendar made again, a revoked connection, disconnecting, who may do it, and the booking hours
on an employee's Settings tab. Drives the real app over HTTP against a throwaway database.
Google is faked with httpx.MockTransport: no network, nothing sent to Google. Needs the
laptop's Postgres (dev/compose.yaml); runs here only, before a push (deploy.sh LOCAL_TESTS).

    python test_dashboard_calendar.py
"""

import asyncio
import base64
import json
import sys
import uuid
import warnings
from datetime import datetime, timedelta, timezone
from urllib.parse import parse_qs, urlsplit

import httpx
import psycopg
from psycopg.rows import dict_row

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import gcal  # noqa: E402
from dashboard.config import load_dashboard_settings  # noqa: E402
from dashboard.db import Database  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.seed import seed  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import post, sign_in  # noqa: E402
from voice_agent.booking import read_call_hours, read_diary  # noqa: E402

failures = 0
SECRET = "s" * 40
CLIENT_ID = "1234567890-abcdefghijklmnop.apps.googleusercontent.com"
CLIENT_SECRET = "GOCSPX-test_only_not_a_real_secret"
REFRESH = "1//refresh-token-that-must-never-be-stored-plain"
OWNER, VIEWER = "9800011111", "9800022222"
CALLER = "+919876543210"
GOOGLE_EMAIL = "owner@example.com"


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:400]}" if detail != "" and not ok else ""))


def b64(data: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()


class FakeGoogle:
    """Google's token endpoint and the four Calendar requests Callvilo makes."""

    def __init__(self) -> None:
        self.nonce = ""
        self.scope = f"openid email {gcal.SCOPE_CREATED} {gcal.SCOPE_FREEBUSY}"
        self.revoked = False
        self.calendars: set[str] = set()
        self.made = 0
        self.events: dict[str, dict] = {}  # event id -> event
        self.busy: list[tuple[datetime, datetime]] = []
        self.busy_asked: list[list[str]] = []  # the calendars of each free/busy request
        self.revokes: list[str] = []
        self.requests: list[str] = []

    def id_token(self) -> str:
        now = int(datetime.now(timezone.utc).timestamp())
        claims = {"iss": "https://accounts.google.com", "aud": CLIENT_ID, "sub": "1093", "email": GOOGLE_EMAIL,
                  "email_verified": True, "nonce": self.nonce, "iat": now, "exp": now + 3600}
        return f"{b64({'alg': 'RS256'})}.{b64(claims)}.c2ln"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        self.requests.append(f"{request.method} {url.split('?')[0]}")
        if url.startswith("https://oauth2.googleapis.com/token"):
            form = parse_qs(request.content.decode())
            if form["grant_type"] == ["authorization_code"]:
                if form.get("redirect_uri") != ["http://127.0.0.1:8090/settings/calendar/callback"]:
                    return httpx.Response(400, json={"error": "redirect_uri_mismatch"})
                return httpx.Response(200, json={"access_token": "ya29.first", "refresh_token": REFRESH,
                                                 "scope": self.scope, "id_token": self.id_token()})
            if self.revoked or form.get("refresh_token") != [REFRESH]:
                return httpx.Response(400, json={"error": "invalid_grant"})
            return httpx.Response(200, json={"access_token": "ya29.fresh", "expires_in": 3599})
        if url.startswith("https://oauth2.googleapis.com/revoke"):
            self.revokes.append(parse_qs(request.content.decode())["token"][0])
            return httpx.Response(200)
        assert request.headers.get("authorization", "").startswith("Bearer ya29."), "no access token"
        path = urlsplit(url).path.removeprefix("/calendar/v3")
        if request.method == "POST" and path == "/calendars":
            self.made += 1
            cid = f"cal{self.made}@group.calendar.google.com"
            self.calendars.add(cid)
            return httpx.Response(200, json={"id": cid, "summary": json.loads(request.content)["summary"]})
        if request.method == "GET" and path.startswith("/calendars/"):
            return httpx.Response(200 if path.split("/")[2].replace("%40", "@") in self.calendars else 404, json={})
        if path == "/freeBusy":
            body = json.loads(request.content)
            ids = [i["id"] for i in body["items"]]
            self.busy_asked.append(ids)
            return httpx.Response(200, json={"calendars": {i: {"busy": [
                {"start": a.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"),
                 "end": b.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")} for a, b in self.busy]
                if i == "primary" else []} for i in ids}})
        if request.method == "POST" and path.endswith("/events"):
            cid = path.split("/")[2].replace("%40", "@")
            if cid not in self.calendars:
                return httpx.Response(404, json={"error": {"status": "NOT_FOUND"}})
            event = json.loads(request.content)
            if event["id"] in self.events:
                return httpx.Response(409, json={"error": {"status": "ALREADY_EXISTS"}})
            self.events[event["id"]] = {**event, "calendar": cid}
            return httpx.Response(200, json={"id": event["id"]})
        return httpx.Response(500, json={"error": "unexpected"})


def settings(url: str):
    return load_dashboard_settings({"CALLVILO_ENV": "development", "DATABASE_URL": url, "CALLVILO_SECRET": SECRET,
                                    "OTP_SENDER": "dev", "GOOGLE_CLIENT_ID": CLIENT_ID,
                                    "GOOGLE_CLIENT_SECRET": CLIENT_SECRET})


def add_lead(admin: psycopg.Connection, ws, employee_id, callback_at: datetime, name: str, created_at=None) -> uuid.UUID:
    call_id = admin.execute(
        "INSERT INTO calls (workspace_id, employee_id, provider, provider_call_id, direction, from_number, to_number,"
        " started_at, summary, outcome) VALUES (%s, %s, 'vobiz', %s, 'inbound', %s, '+918000000001', now(),"
        " 'Wants a site survey for a 3 kW system.', 'booked') RETURNING id",
        (ws, employee_id, uuid.uuid4().hex, CALLER)).fetchone()[0]
    return admin.execute(
        "INSERT INTO leads (workspace_id, call_id, employee_id, caller_number, fields, outcome, callback_at, created_at)"
        " VALUES (%s, %s, %s, %s, %s, 'booked', %s, coalesce(%s, now())) RETURNING id",
        (ws, call_id, employee_id, CALLER, json.dumps({"name": name, "locality": "Lake View Colony",
                                                       "monthly_bill": "1,900 rupees"}), callback_at,
         created_at)).fetchone()[0]


def run() -> None:
    with throwaway_database() as urls:
        ws = seed(urls.admin, owner_phone=f"+91{OWNER}")
        with psycopg.connect(urls.admin, autocommit=True) as admin:
            viewer = admin.execute("INSERT INTO users (phone) VALUES (%s) RETURNING id", (f"+91{VIEWER}",)).fetchone()[0]
            admin.execute("INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'viewer')", (ws, viewer))
            employee_id = admin.execute(
                "INSERT INTO employees (workspace_id, name, status, job_type, business_name, languages)"
                " VALUES (%s, 'Swathi', 'live', 'solar_enquiry', 'Example Solar', '{te,en}') RETURNING id",
                (ws,)).fetchone()[0]
            old_lead = add_lead(admin, ws, employee_id, datetime.now(timezone.utc) + timedelta(days=1), "Before",
                                created_at=datetime.now(timezone.utc) - timedelta(days=2))
        fake = FakeGoogle()
        config = settings(urls.dashboard)
        api = gcal.GoogleCalendarApi(config, transport=httpx.MockTransport(fake))
        sender = FakeSender()
        def app():  # one each: a TestClient runs the app's start-up and its own database pool
            return create_app(config, sender=sender, calendar_api=api, sync_calendars=False)

        with TestClient(app(), follow_redirects=False) as owner, TestClient(app(), follow_redirects=False) as watcher:
            sign_in(owner, sender, OWNER)
            sign_in(watcher, sender, VIEWER)

            print("Settings, before connecting")
            page = owner.get("/settings").text
            check("a Connect Google Calendar button", 'href="/settings/calendar/connect"' in page, page[-1500:])
            check("a viewer is told only the owner or a manager can",
                  "Only the workspace's owner or a manager can connect" in watcher.get("/settings").text)
            check("a viewer can't start it", watcher.get("/settings/calendar/connect").status_code == 403)

            print("\noff to Google")
            r = owner.get("/settings/calendar/connect")
            where = urlsplit(r.headers.get("location", ""))
            q = {k: v[0] for k, v in parse_qs(where.query).items()}
            check("to Google's consent screen", r.status_code == 303 and where.netloc == "accounts.google.com", r.headers)
            check("asking for the two calendar permissions, and email", set(q.get("scope", "").split()) ==
                  {"openid", "email", gcal.SCOPE_CREATED, gcal.SCOPE_FREEBUSY}, q.get("scope"))
            check("offline, with consent every time (a refresh token)", q.get("access_type") == "offline"
                  and q.get("prompt") == "consent", q)
            check("coming back to /settings/calendar/callback",
                  q.get("redirect_uri") == "http://127.0.0.1:8090/settings/calendar/callback", q.get("redirect_uri"))
            check("with PKCE", q.get("code_challenge_method") == "S256" and len(q.get("code_challenge", "")) > 40)
            fake.nonce = q["nonce"]

            print("\nback from Google")
            r = owner.get(f"/settings/calendar/callback?state=wrong&code=abc")
            check("another state is refused", r.status_code == 400 and "expired or was started elsewhere" in r.text)
            r = owner.get(f"/settings/calendar/callback?error=access_denied&state={q['state']}")
            check("cancelled on Google's screen: said so", r.status_code == 400 and "was cancelled" in r.text)
            # The cookie went with the failures; start again.
            q = {k: v[0] for k, v in parse_qs(urlsplit(owner.get("/settings/calendar/connect")
                                                       .headers["location"]).query).items()}
            fake.nonce, fake.scope = q["nonce"], f"openid email {gcal.SCOPE_FREEBUSY}"
            r = owner.get(f"/settings/calendar/callback?state={q['state']}&code=abc")
            check("a calendar box left unticked: asked to tick both", r.status_code == 400 and "tick both" in r.text,
                  r.text[-600:])
            q = {k: v[0] for k, v in parse_qs(urlsplit(owner.get("/settings/calendar/connect")
                                                       .headers["location"]).query).items()}
            fake.nonce, fake.scope = q["nonce"], f"openid email {gcal.SCOPE_CREATED} {gcal.SCOPE_FREEBUSY}"
            tomorrow = (datetime.now(timezone.utc) + timedelta(days=1)).replace(hour=5, minute=30, second=0,
                                                                              microsecond=0)  # 11:00 IST
            fake.busy = [(tomorrow, tomorrow + timedelta(hours=1))]
            r = owner.get(f"/settings/calendar/callback?state={q['state']}&code=abc")
            check("connected: back to Settings", r.status_code == 303
                  and r.headers["location"] == "/settings?calendar=connected#calendar", (r.status_code, r.text[-400:]))
            check("a Callvilo calendar was made", fake.made == 1 and "POST https://www.googleapis.com/calendar/v3/calendars"
                  in fake.requests, fake.requests)
            page = owner.get("/settings?calendar=connected").text
            check("Settings shows the account and a Disconnect button", GOOGLE_EMAIL in page
                  and "/settings/calendar/disconnect" in page and "Google Calendar connected." in page)

            print("\nthe stored connection")
            with psycopg.connect(urls.admin, row_factory=dict_row) as admin:
                row = admin.execute("SELECT * FROM calendar_connections WHERE workspace_id = %s", (ws,)).fetchone()
                busy = admin.execute("SELECT starts_at, ends_at FROM calendar_busy WHERE workspace_id = %s",
                                     (ws,)).fetchall()
                acts = [r["action"] for r in admin.execute("SELECT action FROM activity_log WHERE workspace_id = %s",
                                                           (ws,)).fetchall()]
            check("the refresh token is not stored as it is", REFRESH.encode() not in bytes(row["refresh_token"]))
            check("it opens with the key, for this workspace only",
                  gcal.unseal(config.secret, ws, row["refresh_token"]) == REFRESH
                  and gcal.unseal(config.secret, uuid.uuid4(), row["refresh_token"]) is None
                  and gcal.unseal(b"t" * 40, ws, row["refresh_token"]) is None)
            check("the account, the calendar, synced just now", row["google_email"] == GOOGLE_EMAIL
                  and row["calendar_id"] == "cal1@group.calendar.google.com" and row["synced_at"] is not None, row)
            check("the busy time read straight away", [(b["starts_at"], b["ends_at"]) for b in busy] == fake.busy, busy)
            check("on the Activity page's log", "calendar.connected" in acts, acts)

            print("\nwhat the phone agent may read")
            with psycopg.connect(urls.agent, row_factory=dict_row) as agent:
                agent.execute("SELECT set_config('app.workspace_id', %s, false)", (str(ws),))
                try:
                    agent.execute("SELECT refresh_token FROM calendar_connections").fetchall()
                    check("the agent can't read the token", False)
                except psycopg.errors.InsufficientPrivilege:
                    check("the agent can't read the token", True)
                    agent.rollback()
                agent.execute("SELECT set_config('app.workspace_id', %s, false)", (str(ws),))

            async def diary_for(workspace):
                conn = await psycopg.AsyncConnection.connect(urls.agent, row_factory=dict_row)
                try:
                    async with conn.transaction():
                        await conn.execute("SELECT set_config('app.workspace_id', %s, true)", (str(workspace),))
                        return await read_diary(conn, workspace, employee_id, datetime.now(timezone.utc))
                finally:
                    await conn.close()

            diary, why = asyncio.run(diary_for(ws))
            check("the agent reads the busy times and the booking hours", diary is not None
                  and list(diary.busy) == fake.busy and diary.hours.slot == 30, (diary, why))
            check("busy times come from the main calendar only, not the Callvilo calendar of bookings",
                  fake.busy_asked and all(ids == ["primary"] for ids in fake.busy_asked), fake.busy_asked)
            check("its free times leave out the busy hour",
                  diary is not None and tomorrow not in diary.free(datetime.now(timezone.utc)))
            diary, why = asyncio.run(diary_for(uuid.uuid4()))
            check("another workspace: nothing (row-level security)", diary is None and why == "no calendar connected", why)

            # 28 Dec 2026: with no free times, the agent agrees a call back only inside the calling hours.
            async def hours_for(workspace):
                conn = await psycopg.AsyncConnection.connect(urls.agent, row_factory=dict_row)
                try:
                    async with conn.transaction():
                        await conn.execute("SELECT set_config('app.workspace_id', %s, true)", (str(workspace),))
                        return await read_call_hours(conn, workspace)
                finally:
                    await conn.close()

            note = asyncio.run(hours_for(ws))
            check("no calling hours saved: the defaults, Mon-Sat 10 am to 7 pm",
                  "Mon–Sat, 10:00 am to 7:00 pm" in note and "Never agree a time outside them" in note, note)
            check("  'any time' is the team's to pick, offered once and agreed on a yes (28 Dec: 'you call any time')",
                  "never they you" in note and "ask once if it suits them" in note
                  and "agree it only after they say yes" in note, note)
            with psycopg.connect(urls.admin, autocommit=True) as admin:
                admin.execute("INSERT INTO callout_settings (workspace_id, from_time, to_time, days)"
                              " VALUES (%s, '11:00', '18:30', '{1,3,5}')", (ws,))
            note = asyncio.run(hours_for(ws))
            check("the agent reads the workspace's own calling hours", "Mon, Wed, Fri, 11:00 am to 6:30 pm" in note, note)
            check("  not another workspace's (row-level security): it gets the defaults",
                  "Mon–Sat, 10:00 am" in asyncio.run(hours_for(uuid.uuid4())))
            with psycopg.connect(urls.admin, autocommit=True) as admin:
                admin.execute("DELETE FROM callout_settings WHERE workspace_id = %s", (ws,))

            print("\nagreed callbacks become events")

            async def sync(now=None):
                db = Database(urls.dashboard)
                await db.open()
                try:
                    return await gcal.sync_one(db, config, api, ws, now)
                finally:
                    await db.close()

            visit_at = (datetime.now(timezone.utc) + timedelta(days=2)).replace(second=0, microsecond=0)
            with psycopg.connect(urls.admin, autocommit=True) as admin:
                lead = add_lead(admin, ws, employee_id, visit_at, "Anil Rao")
            did = asyncio.run(sync())
            event = fake.events.get("cv" + lead.hex, {})
            check("the new lead's visit was added, once", did["added"] == 1 and len(fake.events) == 1, (did, fake.events))
            check("not the lead from before the connection", "cv" + old_lead.hex not in fake.events)
            check("titled with the name and area", event.get("summary") == "Visit: Anil Rao, Lake View Colony", event)
            check("the caller's full number and what they want in it",
                  "Phone: +91 98765 43210" in event.get("description", "")
                  and "Monthly bill: 1,900 rupees" in event.get("description", "")
                  and "Wants a site survey" in event.get("description", ""), event.get("description"))
            check("a link to the conversation", "/conversations/" in event.get("description", ""))
            start = datetime.fromisoformat(event["start"]["dateTime"])
            end = datetime.fromisoformat(event["end"]["dateTime"])
            check("at the agreed time, for the employee's slot length", start == visit_at
                  and end - start == timedelta(minutes=30), (start, end))
            check("in the Callvilo calendar", event.get("calendar") == "cal1@group.calendar.google.com")
            asyncio.run(sync())
            check("the next sync adds nothing again", len(fake.events) == 1, len(fake.events))
            with psycopg.connect(urls.admin, autocommit=True) as admin:
                admin.execute("UPDATE leads SET calendar_state = '' WHERE id = %s", (lead,))
            asyncio.run(sync())
            with psycopg.connect(urls.admin) as admin:
                state = admin.execute("SELECT calendar_state, calendar_event_id FROM leads WHERE id = %s",
                                      (lead,)).fetchone()
            check("an add that was not recorded: Google's 'already there' counts as added, no twin",
                  len(fake.events) == 1 and state == ("added", "cv" + lead.hex), state)

            print("\nthe Callvilo calendar deleted in Google")
            fake.calendars.clear()
            with psycopg.connect(urls.admin, autocommit=True) as admin:
                second = add_lead(admin, ws, employee_id, visit_at + timedelta(hours=3), "Meena")
            asyncio.run(sync())
            with psycopg.connect(urls.admin) as admin:
                cal = admin.execute("SELECT calendar_id FROM calendar_connections WHERE workspace_id = %s",
                                    (ws,)).fetchone()[0]
            check("a new one is made and the event goes there", fake.made == 2 and cal == "cal2@group.calendar.google.com"
                  and fake.events.get("cv" + second.hex, {}).get("calendar") == cal, (fake.made, cal))

            print("\nthe booking hours")
            check("on the employee's Behaviour tab", 'id="booking"' in owner.get(f"/employees/{employee_id}?tab=behaviour").text)
            form = {"on": "1", "day_0": "1", "day_2": "1", "day_4": "1", "start": "09:00", "end": "13:00", "slot": "60",
                    "ahead": "3", "notice": "120", "per_slot": "4"}
            with psycopg.connect(urls.admin) as admin:
                before = admin.execute("SELECT updated_at FROM employees WHERE id = %s", (employee_id,)).fetchone()[0]
            r = post(owner, f"/employees/{employee_id}/booking", form)
            with psycopg.connect(urls.admin) as admin:
                booking, after = admin.execute("SELECT booking, updated_at FROM employees WHERE id = %s",
                                               (employee_id,)).fetchone()
            check("saved", r.status_code == 303 and booking == {"on": True, "days": [0, 2, 4], "start": "09:00",
                                                                 "end": "13:00", "slot": 60, "ahead": 3, "notice": 120,
                                                                 "per_slot": 4},
                  (r.status_code, booking))
            check("live at once: the employee is not marked as having unpublished changes", before == after)
            r = post(owner, f"/employees/{employee_id}/booking", {**form, "start": "14:00"})
            check("closing before opening is refused, saying why", r.status_code == 303
                  and "closing+time+must+be+after" in r.headers["location"].replace("%20", "+"), r.headers.get("location"))
            r = post(owner, f"/employees/{employee_id}/booking", {k: v for k, v in form.items() if not k.startswith("day_")})
            check("no days at all is refused", "at+least+one+day" in r.headers["location"].replace("%20", "+"))
            check("a viewer can't change them", post(watcher, f"/employees/{employee_id}/booking", form).status_code == 403)

            print("\nGoogle stops the access (removed in Google, or 7 days in Testing)")
            fake.revoked = True
            asyncio.run(sync())
            page = owner.get("/settings").text
            check("Settings asks to connect again", "Connect again" in page and "stopped Callvilo" in page, page[-1500:])
            diary, why = asyncio.run(diary_for(ws))
            check("and the agent offers no times (asks, as before)", diary is None and why == "calendar disconnected", why)
            check("the Calendar page says so", "connecting again" in owner.get("/calendar").text)

            print("\na connection started in another workspace")
            flow = gcal.Flow("s", "n", "v", str(uuid.uuid4()), "u")

            async def foreign():
                db = Database(urls.dashboard)
                await db.open()
                try:
                    from dashboard import auth
                    session = await auth.load_session(db, owner.cookies.get("cv_session"))
                    await gcal.connect(db, config, api, session, flow, "abc")
                    return ""
                except gcal.CalendarError as exc:
                    return str(exc)
                finally:
                    await db.close()

            check("is refused", "another workspace" in asyncio.run(foreign()))

            print("\ndisconnecting")
            fake.revoked = False
            check("a viewer can't", post(watcher, "/settings/calendar/disconnect", {}).status_code == 403)
            r = post(owner, "/settings/calendar/disconnect", {})
            with psycopg.connect(urls.admin) as admin:
                left = admin.execute("SELECT (SELECT count(*) FROM calendar_connections), (SELECT count(*) FROM calendar_busy)"
                                     ).fetchone()
            check("the connection and busy times are gone", r.status_code == 303 and left == (0, 0), (r.status_code, left))
            check("and Google was asked to revoke the token", fake.revokes == [REFRESH], fake.revokes)
            check("Settings offers to connect again", 'href="/settings/calendar/connect"' in owner.get("/settings").text)


if __name__ == "__main__":
    run()
    print(f"\n{'all passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)
