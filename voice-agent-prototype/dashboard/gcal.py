"""Google Calendar: the owner connects their Google account once, in Settings, and then

  * a "Callvilo" calendar is made in it, and every callback or visit agreed on a call
    (leads.callback_at) is added there as an event, with the caller's name, number and area;
  * when the owner is busy (their main calendar and the Callvilo one) is read every SYNC_EVERY_S
    into calendar_busy, for the phone agent to offer only free times (BOOKING=1,
    voice_agent/booking.py). The agent never talks to Google, and cannot read the token.

    url, cookie = start(settings, session)                    # GET /settings/calendar/connect
    flow = read_flow(settings.secret, cookie)                  # back at /settings/calendar/callback
    email = await connect(db, settings, api, session, flow, code)
    await sync_all(db, settings, api)                          # every SYNC_EVERY_S, and after connecting

Scopes: calendar.app.created (make the Callvilo calendar, and add and change events in it only)
and calendar.freebusy (when the owner is busy, never what their events are), plus openid and
email to show which account is connected. The same OAuth client as "Continue with Google"
(dashboard/google.py), with its own redirect: DASHBOARD_URL/settings/calendar/callback.

The refresh token is sealed with AES-GCM under a key derived from CALLVILO_SECRET (HKDF, its
own label), bound to the workspace: a row copied to another workspace does not open. Changing
CALLVILO_SECRET makes every connection unreadable: each shows "connect again".

Google refusing the token (the owner removed Callvilo's access, or 7 days passed while the app
is in Testing) marks the connection 'broken': Settings asks to connect again, the agent stops
offering times (no fresh busy times), and agreed callbacks wait to be added until it is back.

Tests use httpx.MockTransport (no network); see test_dashboard_calendar.py.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import os
import secrets
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import quote, urlencode

import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from dashboard import activity, attempt_outcomes, google
from dashboard.auth import Session
from dashboard.config import DashboardSettings
from dashboard.db import Database
from dashboard.leads import pretty
from voice_agent.booking import Hours

log = logging.getLogger(__name__)

SCOPE_CREATED = "https://www.googleapis.com/auth/calendar.app.created"
SCOPE_FREEBUSY = "https://www.googleapis.com/auth/calendar.freebusy"
SCOPES = f"openid email {SCOPE_CREATED} {SCOPE_FREEBUSY}"
API = "https://www.googleapis.com/calendar/v3"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
CALENDAR_NAME = "Callvilo"
TIMEZONE = "Asia/Kolkata"
SYNC_EVERY_S = 120
SYNC_DAYS = 15  # busy times read ahead: more than the longest booking window (booking.MAX_AHEAD_DAYS)
EVENT_TRIES = 3
EVENTS_PER_SYNC = 20
MAX_BUSY = 500
PAST_GRACE = timedelta(hours=12)  # a callback further in the past than this is not added
TOKEN_LABEL = b"callvilo google calendar refresh tokens v1"
SEALED_VERSION = b"\x01"
CAN_CONNECT = ("owner", "manager")

FAILED = "Connecting Google Calendar didn't work. Please try again."
MISSING_SCOPES = ("Google didn't give Callvilo both calendar permissions. Connect again and tick both boxes "
                  "on Google's screen.")
BROKEN = "Google stopped Callvilo's access to the calendar. Connect it again."
UNREADABLE = "The saved connection can't be read any more. Connect Google Calendar again."


class CalendarError(Exception):
    """Google said no, or could not be reached; the message can be shown to the owner."""


class Unreachable(CalendarError):
    """Google gave no answer (the network failed or timed out): whether the request reached it is not known. A CalendarError as ever, with
    the same message, so every `except CalendarError` behaves as before; the subclass only lets the attempt record tell this from an answer."""


class Revoked(CalendarError):
    """Google refused the refresh token: the connection has to be made again."""


class CalendarGone(CalendarError):
    """The Callvilo calendar is not there any more (the owner deleted it)."""


# ------------------------------------------------------------------ the sealed token


def _key(secret: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=TOKEN_LABEL).derive(secret)


def seal(secret: bytes, workspace_id, token: str) -> bytes:
    nonce = os.urandom(12)
    return SEALED_VERSION + nonce + AESGCM(_key(secret)).encrypt(nonce, token.encode(), str(workspace_id).encode())


def unseal(secret: bytes, workspace_id, sealed: bytes) -> str | None:
    """The token, or None if it was sealed with another key, for another workspace, or altered."""
    sealed = bytes(sealed or b"")
    if len(sealed) < 30 or sealed[:1] != SEALED_VERSION:
        return None
    try:
        return AESGCM(_key(secret)).decrypt(sealed[1:13], sealed[13:], str(workspace_id).encode()).decode()
    except (InvalidTag, ValueError):
        return None


# ------------------------------------------------------------------ connecting


@dataclass(frozen=True)
class Flow:
    state: str
    nonce: str
    verifier: str
    workspace_id: str
    user_id: str


def _sign(secret: bytes, payload: str) -> str:
    return google._b64(hmac.new(secret, b"calendar-flow:" + payload.encode(), hashlib.sha256).digest())


def redirect_uri(settings: DashboardSettings) -> str:
    return settings.dashboard_url + "/settings/calendar/callback"


def start(settings: DashboardSettings, session: Session, now: float | None = None) -> tuple[str, str]:
    """Google's consent URL for the calendar, and the flow cookie: who started it, in which workspace."""
    state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    data = {"s": state, "n": nonce, "v": verifier, "w": str(session.workspace_id), "u": str(session.user_id),
            "t": int(time.time() if now is None else now)}
    payload = google._b64(json.dumps(data, separators=(",", ":")).encode())
    query = urlencode({
        "client_id": settings.google_client_id,
        "redirect_uri": redirect_uri(settings),
        "response_type": "code",
        "scope": SCOPES,
        "state": state,
        "nonce": nonce,
        "code_challenge": google.code_challenge(verifier),
        "code_challenge_method": "S256",
        "access_type": "offline",  # a refresh token, to read the calendar between visits
        "prompt": "consent",  # and a new one every time, even for an account that connected before
        "include_granted_scopes": "true",
    })
    return f"{google.AUTH_URL}?{query}", f"{payload}.{_sign(settings.secret, payload)}"


def read_flow(secret: bytes, cookie: str | None, now: float | None = None) -> Flow | None:
    if not cookie or len(cookie) > 800 or "." not in cookie:
        return None
    payload, signature = cookie.rsplit(".", 1)
    if not hmac.compare_digest(signature.encode(), _sign(secret, payload).encode()):
        return None
    try:
        d = json.loads(google._unb64(payload))
        age = (time.time() if now is None else now) - int(d["t"])
        flow = Flow(str(d["s"]), str(d["n"]), str(d["v"]), str(d["w"]), str(d["u"]))
    except (ValueError, KeyError, TypeError):
        return None
    return flow if 0 <= age <= google.FLOW_TTL_S else None


# ------------------------------------------------------------------ Google's API


def _when(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class GoogleCalendarApi:
    """The few requests Callvilo makes to Google; all free. `transport` is for the tests."""

    def __init__(self, settings: DashboardSettings, transport: httpx.AsyncBaseTransport | None = None):
        self.settings = settings
        self.transport = transport

    async def _send(self, method: str, url: str, *, what: str, access: str = "", **kwargs) -> httpx.Response:
        headers = {"Accept": "application/json"}
        if access:
            headers["Authorization"] = f"Bearer {access}"
        try:
            async with httpx.AsyncClient(timeout=10, transport=self.transport) as client:
                return await client.request(method, url, headers=headers, **kwargs)
        except httpx.HTTPError as exc:
            log.warning("calendar: %s: Google unreachable: %s", what, type(exc).__name__)
            raise Unreachable("Google Calendar couldn't be reached. It will be tried again.") from None

    @staticmethod
    def _reason(response: httpx.Response) -> str:
        try:
            body = response.json()
        except ValueError:
            return ""
        error = body.get("error") if isinstance(body, dict) else ""
        if isinstance(error, dict):
            return str(error.get("status") or error.get("message") or "")[:60]
        return str(error or "")[:60]

    async def exchange(self, code: str, verifier: str) -> dict:
        response = await self._send("POST", google.TOKEN_URL, what="code exchange", data={
            "grant_type": "authorization_code", "code": code, "code_verifier": verifier,
            "client_id": self.settings.google_client_id, "client_secret": self.settings.google_client_secret,
            "redirect_uri": redirect_uri(self.settings)})
        if response.status_code != 200:
            log.warning("calendar: code exchange: Google said %s %s", response.status_code, self._reason(response))
            raise CalendarError(FAILED)
        try:
            tokens = response.json()
        except ValueError:
            raise CalendarError(FAILED) from None
        return tokens if isinstance(tokens, dict) else {}

    async def refresh(self, refresh_token: str) -> str:
        response = await self._send("POST", google.TOKEN_URL, what="refresh", data={
            "grant_type": "refresh_token", "refresh_token": refresh_token,
            "client_id": self.settings.google_client_id, "client_secret": self.settings.google_client_secret})
        if response.status_code in (400, 401) and self._reason(response) in ("invalid_grant", "unauthorized_client"):
            raise Revoked(BROKEN)
        if response.status_code != 200:
            log.warning("calendar: refresh: Google said %s %s", response.status_code, self._reason(response))
            raise CalendarError("Google Calendar didn't answer properly. It will be tried again.")
        access = (response.json() or {}).get("access_token")
        if not isinstance(access, str) or not access:
            raise CalendarError("Google Calendar didn't answer properly. It will be tried again.")
        return access

    async def create_calendar(self, access: str) -> str:
        response = await self._send("POST", f"{API}/calendars", what="create calendar", access=access, json={
            "summary": CALENDAR_NAME, "timeZone": TIMEZONE,
            "description": "Callbacks and visits agreed on calls answered by your Callvilo AI employees."})
        calendar_id = (response.json() or {}).get("id") if response.status_code == 200 else None
        if not isinstance(calendar_id, str) or not calendar_id:
            log.warning("calendar: create calendar: Google said %s %s", response.status_code, self._reason(response))
            raise CalendarError("Google didn't let Callvilo make its calendar. Please try again.")
        return calendar_id

    async def has_calendar(self, access: str, calendar_id: str) -> bool:
        response = await self._send("GET", f"{API}/calendars/{quote(calendar_id, safe='')}", what="find calendar",
                                    access=access)
        return response.status_code == 200

    async def busy(self, access: str, calendar_ids: list[str], start: datetime, end: datetime
                   ) -> list[tuple[datetime, datetime]]:
        response = await self._send("POST", f"{API}/freeBusy", what="free/busy", access=access, json={
            "timeMin": _when(start), "timeMax": _when(end), "timeZone": TIMEZONE,
            "items": [{"id": c} for c in calendar_ids if c]})
        if response.status_code in (401, 403):
            raise Revoked(BROKEN)
        if response.status_code != 200:
            log.warning("calendar: free/busy: Google said %s %s", response.status_code, self._reason(response))
            raise CalendarError("Google Calendar didn't answer properly. It will be tried again.")
        out = []
        for calendar in ((response.json() or {}).get("calendars") or {}).values():
            for period in (calendar or {}).get("busy") or []:
                try:
                    a = datetime.fromisoformat(str(period["start"]).replace("Z", "+00:00"))
                    b = datetime.fromisoformat(str(period["end"]).replace("Z", "+00:00"))
                except (KeyError, TypeError, ValueError):
                    continue
                if b > a and a.tzinfo is not None:
                    out.append((a, b))
        return sorted(out)[:MAX_BUSY]

    async def add_event(self, access: str, calendar_id: str, event: dict) -> str:
        """The event's id. One with this id already there (an earlier try that was not recorded) counts as added."""
        response = await self._send("POST", f"{API}/calendars/{quote(calendar_id, safe='')}/events",
                                    what="add event", access=access, json=event)
        if response.status_code == 409:
            return event["id"]
        if response.status_code == 404:
            raise CalendarGone("The Callvilo calendar was deleted.")
        if response.status_code in (401, 403) and self._reason(response) in ("UNAUTHENTICATED", "PERMISSION_DENIED"):
            raise Revoked(BROKEN)
        if response.status_code != 200:
            log.warning("calendar: add event: Google said %s %s", response.status_code, self._reason(response))
            raise CalendarError("Google Calendar didn't take the event.")
        return str((response.json() or {}).get("id") or event["id"])

    # ---- call deletion (dashboard/call_deletion.py): look at, change and remove an event made from a call. Nothing else uses these.

    def _event_url(self, calendar_id: str, event_id: str) -> str:
        return f"{API}/calendars/{quote(calendar_id, safe='')}/events/{quote(event_id, safe='')}"

    def _refused(self, response: httpx.Response) -> None:
        if response.status_code in (401, 403) and self._reason(response) in ("UNAUTHENTICATED", "PERMISSION_DENIED"):
            raise Revoked(BROKEN)

    async def get_event(self, access: str, calendar_id: str, event_id: str) -> dict | None:
        """The event, or None if it is not there (deleted, or cancelled, which Google keeps for a while)."""
        response = await self._send("GET", self._event_url(calendar_id, event_id), what="read event", access=access)
        if response.status_code in (404, 410):
            return None
        self._refused(response)
        if response.status_code != 200:
            log.warning("calendar: read event: Google said %s %s", response.status_code, self._reason(response))
            raise CalendarError("Google Calendar didn't answer properly. It will be tried again.")
        body = response.json() if response.content else {}
        if not isinstance(body, dict) or body.get("status") == "cancelled":
            return None
        return body

    async def patch_event(self, access: str, calendar_id: str, event_id: str, changes: dict) -> bool:
        """Changes only the fields given (the time is not touched). False if the event is not there."""
        response = await self._send("PATCH", self._event_url(calendar_id, event_id), what="change event", access=access, json=changes)
        if response.status_code in (404, 410):
            return False
        self._refused(response)
        if response.status_code != 200:
            log.warning("calendar: change event: Google said %s %s", response.status_code, self._reason(response))
            raise CalendarError("Google Calendar didn't take the change.")
        return True

    async def delete_event(self, access: str, calendar_id: str, event_id: str) -> bool:
        """Removes the event. False if it was already gone (not an error: it is what was asked for)."""
        response = await self._send("DELETE", self._event_url(calendar_id, event_id), what="delete event", access=access)
        if response.status_code in (404, 410):
            return False
        self._refused(response)
        if response.status_code not in (200, 204):
            log.warning("calendar: delete event: Google said %s %s", response.status_code, self._reason(response))
            raise CalendarError("Google Calendar didn't delete the event.")
        return True

    async def revoke(self, token: str) -> None:
        try:
            await self._send("POST", REVOKE_URL, what="revoke", data={"token": token})
        except CalendarError:
            pass  # best effort: the row is deleted whatever Google says


# ------------------------------------------------------------------ the owner's connection


async def connection(db: Database, session: Session) -> dict | None:
    """The workspace's connection, for Settings and the Calendar page (never the token)."""
    async with db.workspace(session.workspace_id, session.user_id) as q:
        row = await q.one("SELECT google_email, calendar_id, status, problem, connected_at, synced_at"
                          " FROM calendar_connections WHERE workspace_id = %(ws)s")
        if row is None:
            return None
        added = await q.one("SELECT count(*) FILTER (WHERE calendar_state = 'added') AS added,"
                            " count(*) FILTER (WHERE calendar_state = 'failed') AS failed FROM leads"
                            " WHERE workspace_id = %(ws)s")
    return {**row, "added": added["added"], "failed": added["failed"]}


def granted(tokens: dict) -> bool:
    scopes = set(str(tokens.get("scope") or "").split())
    return SCOPE_CREATED in scopes and SCOPE_FREEBUSY in scopes


async def connect(db: Database, settings: DashboardSettings, api: GoogleCalendarApi, session: Session,
                  flow: Flow, code: str, ip: str | None = None) -> str:
    """Swaps the code for tokens, makes (or finds) the Callvilo calendar and saves the
    connection. Returns the Google address connected; CalendarError says what went wrong."""
    if str(session.workspace_id) != flow.workspace_id or str(session.user_id) != flow.user_id:
        raise CalendarError("That connection was started in another workspace or by someone else. Please try again.")
    if not session.can(*CAN_CONNECT):
        raise CalendarError("Only the workspace's owner or a manager can connect Google Calendar.")
    if not code or len(code) > google.MAX_CODE_CHARS:
        raise CalendarError(FAILED)
    tokens = await api.exchange(code, flow.verifier)
    if not granted(tokens):
        raise CalendarError(MISSING_SCOPES)
    refresh_token, access = tokens.get("refresh_token"), tokens.get("access_token")
    if not isinstance(refresh_token, str) or not refresh_token or not isinstance(access, str) or not access:
        log.warning("calendar: the token response had no refresh token")
        raise CalendarError(FAILED)
    try:
        who = google.identity(tokens.get("id_token") or "", client_id=settings.google_client_id, nonce=flow.nonce)
    except google.GoogleError:
        raise CalendarError(FAILED) from None
    async with db.workspace(session.workspace_id, session.user_id) as q:
        before = await q.one("SELECT google_email, calendar_id FROM calendar_connections WHERE workspace_id = %(ws)s")
    same = before is not None and before["google_email"].lower() == who.email.lower() and before["calendar_id"]
    calendar_id = before["calendar_id"] if same and await api.has_calendar(access, before["calendar_id"]) else ""
    calendar_id = calendar_id or await api.create_calendar(access)
    sealed = seal(settings.secret, session.workspace_id, refresh_token)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await q.execute(
            "INSERT INTO calendar_connections (workspace_id, google_email, calendar_id, refresh_token, connected_by)"
            " VALUES (%(ws)s, %(email)s, %(cal)s, %(token)s, %(user)s)"
            " ON CONFLICT (workspace_id) DO UPDATE SET google_email = EXCLUDED.google_email,"
            " calendar_id = EXCLUDED.calendar_id, refresh_token = EXCLUDED.refresh_token, status = 'connected',"
            " problem = '', connected_by = EXCLUDED.connected_by,"
            # The same account again keeps its start, so callbacks agreed while it was broken are added now.
            " connected_at = CASE WHEN lower(calendar_connections.google_email) = lower(EXCLUDED.google_email)"
            "                     THEN calendar_connections.connected_at ELSE now() END",
            email=who.email, cal=calendar_id, token=sealed, user=session.user_id)
        await activity.add(q, session, "calendar.connected", target=f"Google Calendar: {who.email}", ip=ip)
    return who.email


async def disconnect(db: Database, settings: DashboardSettings, api: GoogleCalendarApi, session: Session,
                     ip: str | None = None) -> None:
    """Revokes Callvilo's access with Google (best effort) and forgets the connection and the
    busy times. The Callvilo calendar and its events stay in the owner's Google account."""
    if not session.can(*CAN_CONNECT):
        raise CalendarError("Only the workspace's owner or a manager can disconnect Google Calendar.")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        row = await q.one("SELECT google_email, refresh_token FROM calendar_connections WHERE workspace_id = %(ws)s")
        if row is None:
            return
        await q.execute("DELETE FROM calendar_busy WHERE workspace_id = %(ws)s")
        await q.execute("DELETE FROM calendar_connections WHERE workspace_id = %(ws)s")
        await activity.add(q, session, "calendar.disconnected", target=f"Google Calendar: {row['google_email']}", ip=ip)
    token = unseal(settings.secret, session.workspace_id, row["refresh_token"])
    if token:
        await api.revoke(token)


# ------------------------------------------------------------------ keeping it in step


KEPT_DESCRIPTION = "An appointment kept in your Callvilo calendar."


def redacted_event(lead: dict | None) -> dict:
    """What an event made from a call keeps once that call is deleted (call deletion): the appointment, with its title from what the lead now
    holds and a description of one fixed sentence. No phone number, no details, no summary, no link to the conversation, no mention of the call.
    Only the title and the description: the event's time is not in it, so it is not changed."""
    fields = (lead or {}).get("fields") or {}
    name = str(fields.get("name") or "").strip()
    area = str(fields.get("locality") or "").strip()
    visit = bool(lead) and lead.get("outcome") == "booked"
    title = f"{'Visit' if visit else 'Call back'}: {name}" + (f", {area}" if area else "") if name else "Appointment"
    return {"summary": title[:200], "description": KEPT_DESCRIPTION}


def event_for(lead: dict, dashboard_url: str) -> dict:
    """The Google Calendar event for a lead's agreed callback or visit."""
    fields = lead["fields"] or {}
    name = str(fields.get("name") or "").strip() or "Caller"
    area = str(fields.get("locality") or "").strip()
    visit = lead["outcome"] == "booked"
    title = f"{'Visit' if visit else 'Call back'}: {name}" + (f", {area}" if area else "")
    lines = []
    if lead["caller_number"]:
        lines.append(f"Phone: {pretty(lead['caller_number'])}")
    for key, value in fields.items():
        if key not in ("name", "locality") and value:
            lines.append(f"{key.replace('_', ' ').capitalize()}: {value}")
    if lead.get("summary"):
        lines.append("")
        lines.append(str(lead["summary"]))
    lines.append("")
    lines.append(f"Agreed on a call answered by {lead.get('employee') or 'your AI employee'} (Callvilo).")
    if lead["call_id"]:
        lines.append(f"The conversation: {dashboard_url}/conversations/{lead['call_id']}")
    hours = Hours.from_json(lead.get("booking"))
    start = lead["callback_at"]
    return {
        # Ours, from the lead: a retry after an add that was not recorded finds it there (409), not a twin.
        "id": "cv" + uuid.UUID(str(lead["id"])).hex,
        "summary": title[:200],
        "description": "\n".join(lines)[:4000],
        "start": {"dateTime": start.isoformat(), "timeZone": TIMEZONE},
        "end": {"dateTime": (start + timedelta(minutes=hours.slot)).isoformat(), "timeZone": TIMEZONE},
        "reminders": {"useDefault": True},
    }


async def _mark(db: Database, workspace_id, **values) -> None:
    sets = ", ".join(f"{k} = %({k})s" for k in values)
    async with db.workspace(workspace_id, None) as q:
        await q.execute(f"UPDATE calendar_connections SET {sets} WHERE workspace_id = %(ws)s", **values)


_READ_NOTED: set[tuple] = set()  # (workspace, stage, kind, hour) of the failed reads already noted: the same one again is not noted again


def _kind(error) -> str | None:
    """What kind of failure `error` was, for the attempt record (None: no failure)."""
    if error is None:
        return None
    return ("revoked" if isinstance(error, Revoked) else "unreachable" if isinstance(error, Unreachable)
            else "gone" if isinstance(error, CalendarGone) else "provider" if isinstance(error, CalendarError) else "internal")


def note_event(attempts: list | None, workspace_id, lead: dict, now: datetime, began_at: float, began: float, error, recreated: bool = False) -> None:
    """TASK_RUNS: one finished event-add attempt, noted in memory right after Google answered (or did not), before the lead is marked, for the
    caller to hand to the recorder after its pass. Never raises and never changes what sync_one does."""
    if attempts is None:
        return
    try:
        attempts.append(attempt_outcomes.calendar_event_attempt(workspace_id, lead["id"], lead["calendar_tries"] + 1, EVENT_TRIES, now, began_at, began,
                                                                _kind(error), error, recreated))
    except Exception:  # noqa: BLE001 - recording is only a record
        pass


def note_read(attempts: list | None, workspace_id, stage: str, error, now: datetime, began_at: float, began: float) -> None:
    """TASK_RUNS: a FAILED read (refreshing the access, reading the busy times), at most once an hour for each stage and kind of failure (a
    different stage or kind is a different key and is noted too; one that keeps failing for hours is noted once an hour). A good read is not
    noted: calendar_connections.synced_at is that record. Never raises."""
    if attempts is None:
        return
    try:
        kind, hour = _kind(error), int(now.timestamp()) // 3600
        key = (str(workspace_id), stage, kind, hour)
        if key in _READ_NOTED:
            return
        if len(_READ_NOTED) > 2000:
            _READ_NOTED.difference_update({k for k in _READ_NOTED if k[3] != hour})
        _READ_NOTED.add(key)
        attempts.append(attempt_outcomes.calendar_read_attempt(workspace_id, stage, kind, error, hour, began_at, began))
    except Exception:  # noqa: BLE001
        pass


async def sync_one(db: Database, settings: DashboardSettings, api: GoogleCalendarApi, workspace_id,
                   now: datetime | None = None, attempts: list | None = None) -> dict:
    """Reads the owner's busy times and adds the new callbacks, for one workspace. No transaction
    is held while Google is asked. Returns what it did, for the log and the tests.
    `attempts` (TASK_RUNS, dashboard/task_runs.py): a list the finished attempts are appended to (each event add, and a read that failed);
    None leaves everything as it was."""
    now = now or datetime.now(timezone.utc)
    did = {"busy": 0, "added": 0, "failed": 0}
    async with db.workspace(workspace_id, None) as q:
        row = await q.one("SELECT calendar_id, refresh_token, status, connected_at FROM calendar_connections"
                          " WHERE workspace_id = %(ws)s")
        if row is None or row["status"] != "connected":
            return did
        leads = await q.all(
            "SELECT l.id, l.call_id, l.caller_number, l.fields, l.outcome, l.callback_at, l.calendar_tries,"
            " c.summary, e.name AS employee, e.booking FROM leads l"
            " LEFT JOIN calls c ON c.id = l.call_id LEFT JOIN employees e ON e.id = l.employee_id"
            " WHERE l.workspace_id = %(ws)s AND l.callback_at IS NOT NULL AND l.calendar_state = ''"
            " AND l.created_at >= %(since)s AND l.callback_at > %(past)s ORDER BY l.created_at LIMIT %(n)s",
            since=row["connected_at"], past=now - PAST_GRACE, n=EVENTS_PER_SYNC)
    token = unseal(settings.secret, workspace_id, row["refresh_token"])
    if token is None:
        await _mark(db, workspace_id, status="broken", problem=UNREADABLE)
        return did
    calendar_id = row["calendar_id"]
    stage, began_at, began = "refresh", time.time(), time.monotonic()
    try:
        access = await api.refresh(token)
        stage, began_at, began = "busy", time.time(), time.monotonic()
        # The main calendar only: the Callvilo calendar holds the bookings, which the agent counts
        # from leads, so a slot that takes several callers is not filled by the first (booking.py).
        busy = await api.busy(access, ["primary"], now, now + timedelta(days=SYNC_DAYS))
    except Revoked as exc:
        note_read(attempts, workspace_id, stage, exc, now, began_at, began)
        log.warning("calendar: workspace %s: Google refused the token; marked for reconnecting", str(workspace_id)[:8])
        await _mark(db, workspace_id, status="broken", problem=str(exc))
        return did
    except CalendarError as exc:
        note_read(attempts, workspace_id, stage, exc, now, began_at, began)
        await _mark(db, workspace_id, problem=str(exc))
        return did
    results: list[tuple[uuid.UUID, str, str, int]] = []  # lead, state, event id, tries
    for lead in leads:
        event = event_for(lead, settings.dashboard_url)
        began_at, began, recreated = time.time(), time.monotonic(), False
        try:
            try:
                event_id = await api.add_event(access, calendar_id, event)
            except CalendarGone:  # the owner deleted it: a new one, as on connecting
                recreated = True
                calendar_id = await api.create_calendar(access)
                await _mark(db, workspace_id, calendar_id=calendar_id)
                event_id = await api.add_event(access, calendar_id, event)
            note_event(attempts, workspace_id, lead, now, began_at, began, None, recreated)  # Google has it: noted before the lead is marked
            results.append((lead["id"], "added", event_id, lead["calendar_tries"] + 1))
            did["added"] += 1
        except Revoked as exc:
            note_event(attempts, workspace_id, lead, now, began_at, began, exc, recreated)
            await _mark(db, workspace_id, status="broken", problem=str(exc))
            break
        except CalendarError as exc:
            note_event(attempts, workspace_id, lead, now, began_at, began, exc, recreated)
            tries = lead["calendar_tries"] + 1
            results.append((lead["id"], "failed" if tries >= EVENT_TRIES else "", "", tries))
            did["failed"] += 1
        except Exception as exc:  # noqa: BLE001 - not Google's doing: noted, and raised exactly as before
            note_event(attempts, workspace_id, lead, now, began_at, began, exc, recreated)
            raise
    async with db.workspace(workspace_id, None) as q:
        await q.execute("DELETE FROM calendar_busy WHERE workspace_id = %(ws)s")
        if busy:
            await q.execute("INSERT INTO calendar_busy (workspace_id, starts_at, ends_at)"
                            " SELECT %(ws)s, a, b FROM unnest(%(a)s::timestamptz[], %(b)s::timestamptz[]) AS t(a, b)",
                            a=[a for a, _ in busy], b=[b for _, b in busy])
        for lead_id, state, event_id, tries in results:
            await q.execute("UPDATE leads SET calendar_state = %(state)s, calendar_event_id = %(event)s,"
                            " calendar_tries = %(tries)s WHERE workspace_id = %(ws)s AND id = %(id)s",
                            state=state, event=event_id, tries=tries, id=lead_id)
        await q.execute("UPDATE calendar_connections SET synced_at = %(now)s, problem = ''"
                        " WHERE workspace_id = %(ws)s AND status = 'connected'", now=now)
    did["busy"] = len(busy)
    return did


async def sync_all(db: Database, settings: DashboardSettings, api: GoogleCalendarApi,
                   now: datetime | None = None, attempts: list | None = None) -> int:
    """Every connected workspace, one after another; one failing does not stop the rest. `attempts`: see sync_one."""
    async with db.identity() as q:
        ids = [r["ws"] for r in await q.all("SELECT ws FROM calendar_workspaces() AS ws")]
    for workspace_id in ids:
        try:
            did = await sync_one(db, settings, api, workspace_id, now, attempts)
            if did["added"] or did["failed"]:
                log.info("calendar: workspace %s: %d event(s) added, %d not yet", str(workspace_id)[:8],
                         did["added"], did["failed"])
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the next workspace, and the next round
            log.warning("calendar: workspace %s not synced: %s: %s", str(workspace_id)[:8], type(exc).__name__,
                        str(exc)[:200])
    return len(ids)
