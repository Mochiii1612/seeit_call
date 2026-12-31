"""The Pipeline, part 5 (26 Dec 2026, the MayInKrish pilot; migrations/0053): the lists in a live Google Sheet.

    url, cookie = start(settings, session, full_numbers)        # POST /pipeline/sheet/connect: off to Google
    flow = read_flow(settings.secret, cookie)                    # back at /pipeline/sheet/callback
    email = await connect(db, settings, api, session, flow, code)
    lines = await sync_all(db, settings, api)                    # the dashboard's worker, every SYNC_EVERY_S

The owner (or a manager) connects a Google account on the Pipeline's Overview. Callvilo makes one spreadsheet in that
account's Drive ("<business>: Callvilo Pipeline") with a tab per list (TABS), and from then on rewrites the tabs when
the lists change (a hash of what would be written, kept in pipeline_sheets.rows_hash: an unchanged minute sends
nothing). The sheet is the Pipeline's copy: what is typed into it is overwritten, and nothing is read back.

Scope: drive.file only (openid and email to show the account): Callvilo can open only the files it made, never the
rest of the Drive. The same OAuth client as "Continue with Google" and Google Calendar (dashboard/google.py,
dashboard/gcal.py), with its own redirect: DASHBOARD_URL/pipeline/sheet/callback (to be added to the client's
redirect URIs, with the Sheets API enabled in its Google Cloud project).

Phone numbers are masked (+91 98••• ••567, and any number inside a summary) unless the owner ticked "show full
numbers" when connecting: who ticked it and when are kept and logged. Values are written RAW: a cell that starts with
"=" stays text, never a formula.

The refresh token is sealed like the calendar's (AES-GCM, a key from CALLVILO_SECRET under its own label, bound to the
workspace). Google refusing it (access removed, or 7 days passed while the app is in Testing), or the sheet deleted,
marks the connection 'broken' with why: the Overview asks to connect again (a new sheet when the old one is gone).

Tests use httpx.MockTransport (no network); see test_pipeline_sheet.py.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import secrets
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import quote, urlencode
from zoneinfo import ZoneInfo

import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from dashboard import activity, google, pipeline
from dashboard.auth import Session
from dashboard.config import DashboardSettings
from dashboard.db import Database
from dashboard.leads import mask, mask_in_text, pretty

log = logging.getLogger(__name__)

SCOPE = "https://www.googleapis.com/auth/drive.file"
SCOPES = f"openid email {SCOPE}"
API = "https://sheets.googleapis.com/v4/spreadsheets"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
SYNC_EVERY_S = 60
TOKEN_LABEL = b"callvilo google sheet refresh tokens v1"
SEALED_VERSION = b"\x01"
CAN_CONNECT = ("owner", "manager")
MAX_ROWS = 2000  # per tab
CALLS_SHOWN = 500

FAILED = "Connecting Google Sheets didn't work. Please try again."
MISSING_SCOPE = ("Google didn't give Callvilo permission to make the sheet. Connect again and tick the box on "
                 "Google's screen.")
BROKEN = "Google stopped Callvilo's access to the sheet. Connect it again."
GONE = "The sheet was deleted in Google Drive. Connect again to make a new one."
UNREADABLE = "The saved connection can't be read any more. Connect Google Sheets again."

TABS = ("Interested", "Deciding", "Call again", "Enrolled", "Closed", "Colleges", "To-do", "All calls")
STUDENT_TABS = {"Interested": ("interested", "resume_pending", "resume_received", "qualified"),
                "Deciding": ("decision_pending",), "Call again": ("contact_attempted", "new"),
                "Enrolled": ("enrolled",), "Closed": ("not_interested", "lost", "wrong_number")}
STUDENT_HEAD = ["Name", "Phone", "List", "College", "Branch", "Year of passing", "Wants", "WhatsApp", "Resume", "Batch",
                "Last call", "Next step", "Summary", "Open in Callvilo"]
HOD_HEAD = ["Name", "Phone", "List", "College", "Meeting", "WhatsApp", "Last call", "Next step", "Summary",
            "Open in Callvilo"]
TODO_HEAD = ["Who", "Phone", "To-do", "Priority", "Why", "For", "Due", "Open in Callvilo"]
CALLS_HEAD = ["When", "Who", "Phone", "Call", "Summary", "Open in Callvilo"]


class SheetError(Exception):
    """Google said no, or could not be reached; the message can be shown to the owner."""


class Revoked(SheetError):
    """Google refused the refresh token: the connection has to be made again."""


class SheetGone(SheetError):
    """The sheet is not there any more (deleted in Drive)."""


# ------------------------------------------------------------------ the sealed token


def _key(secret: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=TOKEN_LABEL).derive(secret)


def seal(secret: bytes, workspace_id, token: str) -> bytes:
    nonce = os.urandom(12)
    return SEALED_VERSION + nonce + AESGCM(_key(secret)).encrypt(nonce, token.encode(), str(workspace_id).encode())


def unseal(secret: bytes, workspace_id, sealed: bytes) -> str | None:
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
    full_numbers: bool


def _sign(secret: bytes, payload: str) -> str:
    return google._b64(hmac.new(secret, b"sheet-flow:" + payload.encode(), hashlib.sha256).digest())


def redirect_uri(settings: DashboardSettings) -> str:
    return settings.dashboard_url + "/pipeline/sheet/callback"


def start(settings: DashboardSettings, session: Session, full_numbers: bool, now: float | None = None) -> tuple[str, str]:
    """Google's consent URL for the sheet, and the flow cookie (who started it, where, and the numbers choice)."""
    state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    data = {"s": state, "n": nonce, "v": verifier, "w": str(session.workspace_id), "u": str(session.user_id),
            "f": 1 if full_numbers else 0, "t": int(time.time() if now is None else now)}
    payload = google._b64(json.dumps(data, separators=(",", ":")).encode())
    query = urlencode({
        "client_id": settings.google_client_id, "redirect_uri": redirect_uri(settings), "response_type": "code",
        "scope": SCOPES, "state": state, "nonce": nonce, "code_challenge": google.code_challenge(verifier),
        "code_challenge_method": "S256", "access_type": "offline", "prompt": "consent",
        "include_granted_scopes": "true"})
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
        flow = Flow(str(d["s"]), str(d["n"]), str(d["v"]), str(d["w"]), str(d["u"]), bool(d["f"]))
    except (ValueError, KeyError, TypeError):
        return None
    return flow if 0 <= age <= google.FLOW_TTL_S else None


# ------------------------------------------------------------------ Google's API


class SheetsApi:
    """The few requests Callvilo makes to Google for the sheet; all free. `transport` is for the tests."""

    def __init__(self, settings: DashboardSettings, transport: httpx.AsyncBaseTransport | None = None):
        self.settings = settings
        self.transport = transport

    async def _send(self, method: str, url: str, *, what: str, access: str = "", **kwargs) -> httpx.Response:
        headers = {"Accept": "application/json"}
        if access:
            headers["Authorization"] = f"Bearer {access}"
        try:
            async with httpx.AsyncClient(timeout=15, transport=self.transport) as client:
                return await client.request(method, url, headers=headers, **kwargs)
        except httpx.HTTPError as exc:
            log.warning("sheet: %s: Google unreachable: %s", what, type(exc).__name__)
            raise SheetError("Google Sheets couldn't be reached. It will be tried again.") from None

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

    def _check(self, response: httpx.Response, what: str) -> dict:
        if response.status_code == 404:
            raise SheetGone(GONE)
        if response.status_code in (401, 403):
            raise Revoked(BROKEN)
        if response.status_code != 200:
            log.warning("sheet: %s: Google said %s %s", what, response.status_code, self._reason(response))
            raise SheetError("Google Sheets didn't answer properly. It will be tried again.")
        try:
            body = response.json()
        except ValueError:
            body = {}
        return body if isinstance(body, dict) else {}

    async def exchange(self, code: str, verifier: str) -> dict:
        response = await self._send("POST", google.TOKEN_URL, what="code exchange", data={
            "grant_type": "authorization_code", "code": code, "code_verifier": verifier,
            "client_id": self.settings.google_client_id, "client_secret": self.settings.google_client_secret,
            "redirect_uri": redirect_uri(self.settings)})
        if response.status_code != 200:
            log.warning("sheet: code exchange: Google said %s %s", response.status_code, self._reason(response))
            raise SheetError(FAILED)
        try:
            tokens = response.json()
        except ValueError:
            raise SheetError(FAILED) from None
        return tokens if isinstance(tokens, dict) else {}

    async def refresh(self, refresh_token: str) -> str:
        response = await self._send("POST", google.TOKEN_URL, what="refresh", data={
            "grant_type": "refresh_token", "refresh_token": refresh_token,
            "client_id": self.settings.google_client_id, "client_secret": self.settings.google_client_secret})
        if response.status_code in (400, 401) and self._reason(response) in ("invalid_grant", "unauthorized_client"):
            raise Revoked(BROKEN)
        if response.status_code != 200:
            log.warning("sheet: refresh: Google said %s %s", response.status_code, self._reason(response))
            raise SheetError("Google didn't answer properly. It will be tried again.")
        access = (response.json() or {}).get("access_token")
        if not isinstance(access, str) or not access:
            raise SheetError("Google didn't answer properly. It will be tried again.")
        return access

    async def create(self, access: str, title: str) -> str:
        """A new spreadsheet with the tabs (each with its header row frozen); its id."""
        body = {"properties": {"title": title[:100], "timeZone": "Asia/Kolkata"},
                "sheets": [{"properties": {"title": t, "gridProperties": {"frozenRowCount": 1}}} for t in TABS]}
        response = await self._send("POST", API, what="create", access=access, json=body)
        sheet_id = self._check(response, "create").get("spreadsheetId")
        if not isinstance(sheet_id, str) or not sheet_id:
            raise SheetError("Google didn't let Callvilo make the sheet. Please try again.")
        return sheet_id

    async def tabs(self, access: str, sheet_id: str) -> list[str]:
        response = await self._send("GET", f"{API}/{quote(sheet_id, safe='')}", what="read tabs", access=access,
                                    params={"fields": "sheets.properties.title"})
        return [str((s.get("properties") or {}).get("title")) for s in self._check(response, "read tabs").get("sheets") or []]

    async def add_tabs(self, access: str, sheet_id: str, titles: list[str]) -> None:
        requests = [{"addSheet": {"properties": {"title": t, "gridProperties": {"frozenRowCount": 1}}}} for t in titles]
        response = await self._send("POST", f"{API}/{quote(sheet_id, safe='')}:batchUpdate", what="add tabs",
                                    access=access, json={"requests": requests})
        self._check(response, "add tabs")

    async def write(self, access: str, sheet_id: str, tables: dict[str, list[list[str]]]) -> None:
        """Each tab emptied, then written from A1 (RAW: nothing is run as a formula)."""
        sid = quote(sheet_id, safe="")
        ranges = [f"'{t}'!A1:Z{MAX_ROWS + 1}" for t in tables]
        self._check(await self._send("POST", f"{API}/{sid}/values:batchClear", what="clear", access=access,
                                     json={"ranges": ranges}), "clear")
        data = [{"range": f"'{t}'!A1", "values": rows} for t, rows in tables.items()]
        self._check(await self._send("POST", f"{API}/{sid}/values:batchUpdate", what="write", access=access,
                                     json={"valueInputOption": "RAW", "data": data}), "write")

    async def read(self, access: str, sheet_id: str, tabs: list[str]) -> dict[str, list[list[str]]]:
        """What is in each tab now (call deletion reads the sheet back to check it). {tab: rows}."""
        sid = quote(sheet_id, safe="")
        ranges = [f"'{t}'!A1:Z{MAX_ROWS + 1}" for t in tabs]
        response = await self._send("GET", f"{API}/{sid}/values:batchGet", what="read", access=access,
                                    params=[("ranges", r) for r in ranges] + [("majorDimension", "ROWS")])
        got = self._check(response, "read").get("valueRanges") or []
        return {t: [[str(c) for c in row] for row in ((got[i] if i < len(got) else {}).get("values") or [])] for i, t in enumerate(tabs)}

    async def revoke(self, token: str) -> None:
        try:
            await self._send("POST", REVOKE_URL, what="revoke", data={"token": token})
        except SheetError:
            pass  # best effort: the row is deleted whatever Google says


def sheet_url(sheet_id: str) -> str:
    return f"https://docs.google.com/spreadsheets/d/{quote(sheet_id, safe='')}/edit"


# ------------------------------------------------------------------ the owner's connection


async def connection(db: Database, session: Session) -> dict | None:
    """The workspace's sheet, for the Overview (never the token)."""
    async with db.workspace(session.workspace_id, session.user_id) as q:
        row = await q.one("SELECT google_email, spreadsheet_id, full_numbers, status, problem, connected_at, synced_at"
                          " FROM pipeline_sheets WHERE workspace_id = %(ws)s")
    if row is None:
        return None
    return {**row, "url": sheet_url(row["spreadsheet_id"]) if row["spreadsheet_id"] else ""}


def granted(tokens: dict) -> bool:
    return SCOPE in set(str(tokens.get("scope") or "").split())


async def connect(db: Database, settings: DashboardSettings, api: SheetsApi, session: Session, flow: Flow, code: str,
                  ip: str | None = None) -> str:
    """Swaps the code for tokens, makes the sheet (or keeps the one there, same account) and saves the connection.
    Returns the Google address; SheetError says what went wrong."""
    if str(session.workspace_id) != flow.workspace_id or str(session.user_id) != flow.user_id:
        raise SheetError("That connection was started in another workspace or by someone else. Please try again.")
    if not session.can(*CAN_CONNECT):
        raise SheetError("Only the workspace's owner or a manager can connect Google Sheets.")
    if not code or len(code) > google.MAX_CODE_CHARS:
        raise SheetError(FAILED)
    tokens = await api.exchange(code, flow.verifier)
    if not granted(tokens):
        raise SheetError(MISSING_SCOPE)
    refresh_token, access = tokens.get("refresh_token"), tokens.get("access_token")
    if not isinstance(refresh_token, str) or not refresh_token or not isinstance(access, str) or not access:
        log.warning("sheet: the token response had no refresh token")
        raise SheetError(FAILED)
    try:
        who = google.identity(tokens.get("id_token") or "", client_id=settings.google_client_id, nonce=flow.nonce)
    except google.GoogleError:
        raise SheetError(FAILED) from None
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await pipeline._on(q)
        before = await q.one("SELECT google_email, spreadsheet_id FROM pipeline_sheets WHERE workspace_id = %(ws)s")
        ws = await q.one("SELECT name FROM workspaces WHERE id = %(ws)s")
    sheet_id = ""
    if before and before["spreadsheet_id"] and before["google_email"].lower() == who.email.lower():
        try:
            await api.tabs(access, before["spreadsheet_id"])
            sheet_id = before["spreadsheet_id"]
        except SheetGone:
            sheet_id = ""
    sheet_id = sheet_id or await api.create(access, f"{ws['name']}: Callvilo Pipeline")
    sealed = seal(settings.secret, session.workspace_id, refresh_token)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await q.execute(
            "INSERT INTO pipeline_sheets (workspace_id, google_email, spreadsheet_id, refresh_token, full_numbers,"
            " full_numbers_by, full_numbers_at, connected_by) VALUES (%(ws)s, %(email)s, %(sheet)s, %(token)s, %(full)s,"
            " CASE WHEN %(full)s THEN %(user)s::uuid END, CASE WHEN %(full)s THEN now() END, %(user)s)"
            " ON CONFLICT (workspace_id) DO UPDATE SET google_email = EXCLUDED.google_email,"
            " spreadsheet_id = EXCLUDED.spreadsheet_id, refresh_token = EXCLUDED.refresh_token,"
            " full_numbers = EXCLUDED.full_numbers, full_numbers_by = EXCLUDED.full_numbers_by,"
            " full_numbers_at = EXCLUDED.full_numbers_at, status = 'connected', problem = '', rows_hash = '',"
            " connected_by = EXCLUDED.connected_by, connected_at = now()",
            email=who.email, sheet=sheet_id, token=sealed, full=flow.full_numbers, user=session.user_id)
        await activity.add(q, session, "pipeline.sheet_connected", target=f"Google Sheet: {who.email}",
                           after="full phone numbers" if flow.full_numbers else "masked phone numbers", ip=ip)
    return who.email


async def disconnect(db: Database, api: SheetsApi, settings: DashboardSettings, session: Session,
                     ip: str | None = None) -> None:
    """Revokes Callvilo's access with Google (best effort) and forgets the connection. The sheet stays in their
    Drive, no longer updated."""
    if not session.can(*CAN_CONNECT):
        raise SheetError("Only the workspace's owner or a manager can disconnect Google Sheets.")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        row = await q.one("SELECT google_email, refresh_token FROM pipeline_sheets WHERE workspace_id = %(ws)s")
        if row is None:
            return
        await q.execute("DELETE FROM pipeline_sheets WHERE workspace_id = %(ws)s")
        await activity.add(q, session, "pipeline.sheet_disconnected", target=f"Google Sheet: {row['google_email']}",
                           ip=ip)
    token = unseal(settings.secret, session.workspace_id, row["refresh_token"])
    if token:
        await api.revoke(token)


# ------------------------------------------------------------------ what is written


def _at(value: datetime | None, tz: ZoneInfo, with_time: bool = True) -> str:
    if value is None:
        return ""
    local = value.astimezone(tz)
    hour = local.hour % 12 or 12
    text = f"{local.day} {local:%b} {local.year}"
    return text + (f", {hour}:{local.minute:02d} {'am' if local.hour < 12 else 'pm'}" if with_time else "")


async def tables(q, full_numbers: bool, base_url: str, tz: ZoneInfo) -> dict[str, list[list[str]]]:
    """Every tab's rows, header first, as the sheet is to show them (in the workspace's transaction)."""
    phone = (lambda p: pretty(p or "")) if full_numbers else (lambda p: mask(p or ""))
    text = (lambda t: str(t or "")) if full_numbers else mask_in_text
    link = lambda kind, pid: f"{base_url.rstrip('/')}/pipeline/people/{pid}"  # noqa: E731
    people = await q.all(
        "SELECT p.*, b.course AS batch_course, b.starts_on AS batch_starts,"
        " (SELECT t.title FROM pipeline_tasks t WHERE t.workspace_id = %(ws)s AND t.person_id = p.id"
        "  AND t.status = 'open' ORDER BY t.due_at NULLS LAST, t.created_at LIMIT 1) AS next_step"
        " FROM pipeline_people p LEFT JOIN pipeline_batches b ON b.id = p.batch_id AND b.workspace_id = p.workspace_id"
        " WHERE p.workspace_id = %(ws)s ORDER BY p.last_call_at DESC NULLS LAST, p.created_at DESC LIMIT %(n)s",
        n=MAX_ROWS * 4)
    out: dict[str, list[list[str]]] = {}
    for tab, segments in STUDENT_TABS.items():
        rows = [STUDENT_HEAD]
        for p in people:
            if p["kind"] != "student" or p["segment"] not in segments:
                continue
            rows.append([p["name"] or "", phone(p["phone"]), pipeline.SEGMENTS[p["segment"]][0], p["college"] or "",
                         p["branch"] or "", p["year_of_passing"] or "", p["interest"] or "",
                         "" if p["whatsapp_ok"] is None else "Yes" if p["whatsapp_ok"] else "No",
                         "Yes" if p["resume_at"] else "", (f"{p['batch_course']}, {_at(p['batch_starts'], tz, False)}"
                                                           if p["batch_course"] else ""),
                         _at(p["last_call_at"], tz), p["next_step"] or "", text(p["summary"]), link("p", p["id"])])
        out[tab] = rows[:MAX_ROWS + 1]
    rows = [HOD_HEAD]
    for p in people:
        if p["kind"] == "hod":
            rows.append([p["name"] or "", phone(p["phone"]), pipeline.SEGMENTS[p["segment"]][0], p["college"] or "",
                         _at(p["meeting_at"], tz), "" if p["whatsapp_ok"] is None else "Yes" if p["whatsapp_ok"] else "No",
                         _at(p["last_call_at"], tz), p["next_step"] or "", text(p["summary"]), link("p", p["id"])])
    out["Colleges"] = rows[:MAX_ROWS + 1]
    todo = await q.all(
        f"SELECT t.title, t.owner, t.due_at, t.reason, {pipeline.PRIORITY_SQL} AS priority, p.id AS person_id,"
        " p.name, p.phone FROM pipeline_tasks t"
        " JOIN pipeline_people p ON p.id = t.person_id AND p.workspace_id = t.workspace_id"
        f" WHERE t.workspace_id = %(ws)s AND t.status = 'open' ORDER BY t.owner DESC, {pipeline.PRIORITY_ORDER},"
        " t.due_at NULLS LAST, t.created_at LIMIT %(n)s", n=MAX_ROWS, now=datetime.now(timezone.utc))
    out["To-do"] = [TODO_HEAD] + [[t["name"] or "", phone(t["phone"]), t["title"], t["priority"].capitalize(),
                                   text(t["reason"]), "Team" if t["owner"] == "team" else "AI", _at(t["due_at"], tz),
                                   link("p", t["person_id"])] for t in todo]
    calls = await q.all(
        "SELECT e.at, e.summary, p.id AS person_id, p.name, p.phone FROM pipeline_events e"
        " JOIN pipeline_people p ON p.id = e.person_id AND p.workspace_id = e.workspace_id"
        " WHERE e.workspace_id = %(ws)s AND e.kind = 'call' ORDER BY e.at DESC LIMIT %(n)s", n=CALLS_SHOWN)
    out["All calls"] = [CALLS_HEAD] + [[_at(c["at"], tz), c["name"] or "", phone(c["phone"]),
                                        "Outgoing" if (c["summary"] or "").startswith("Outgoing") else "Incoming",
                                        text(c["summary"]), link("p", c["person_id"])] for c in calls]
    return {t: out[t] for t in TABS}


def trimmed(rows: list[list[str]]) -> list[list[str]]:
    """Rows as Google gives them back: a row loses its empty trailing cells and the tab its empty trailing rows."""
    out = [list(r) for r in rows]
    for r in out:
        while r and r[-1] == "":
            r.pop()
    while out and not out[-1]:
        out.pop()
    return out


def same(expected: dict[str, list[list[str]]], got: dict[str, list[list[str]]]) -> bool:
    return all(trimmed(rows) == trimmed(got.get(tab) or []) for tab, rows in expected.items())


def fingerprint(data: dict[str, list[list[str]]]) -> str:
    return hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()


# ------------------------------------------------------------------ the sync


async def _mark(db: Database, workspace_id, **values) -> None:
    sets = ", ".join(f"{k} = %({k})s" for k in values)
    async with db.workspace(workspace_id, None) as q:
        await q.execute(f"UPDATE pipeline_sheets SET {sets} WHERE workspace_id = %(ws)s", **values)


async def sync_one(db: Database, settings: DashboardSettings, api: SheetsApi, workspace_id, force: bool = False) -> str:
    """Writes the workspace's sheet if its lists changed since the last write. A line for the log."""
    async with db.workspace(workspace_id, None) as q:
        row = await q.one("SELECT * FROM pipeline_sheets WHERE workspace_id = %(ws)s")
        if row is None or row["status"] != "connected" or not row["spreadsheet_id"]:
            return ""
        place = await q.one("SELECT timezone FROM workspaces WHERE id = %(ws)s")
        data = await tables(q, row["full_numbers"], settings.dashboard_url,
                            ZoneInfo(place["timezone"] or "Asia/Kolkata"))
    digest = fingerprint(data)
    if digest == row["rows_hash"] and not force:
        await _mark(db, workspace_id, synced_at=datetime.now(timezone.utc))
        return ""
    token = unseal(settings.secret, workspace_id, row["refresh_token"])
    if token is None:
        await _mark(db, workspace_id, status="broken", problem=UNREADABLE)
        return f"sheet {str(workspace_id)[:8]}: token unreadable"
    try:
        access = await api.refresh(token)
        have = await api.tabs(access, row["spreadsheet_id"])
        missing = [t for t in TABS if t not in have]
        if missing:  # a tab renamed or deleted in the sheet: made again
            await api.add_tabs(access, row["spreadsheet_id"], missing)
        await api.write(access, row["spreadsheet_id"], data)
    except (Revoked, SheetGone) as exc:
        await _mark(db, workspace_id, status="broken", problem=str(exc)[:300])
        return f"sheet {str(workspace_id)[:8]}: broken ({exc})"
    except SheetError as exc:
        await _mark(db, workspace_id, problem=str(exc)[:300])
        return f"sheet {str(workspace_id)[:8]}: not written ({exc})"
    await _mark(db, workspace_id, rows_hash=digest, synced_at=datetime.now(timezone.utc), problem="")
    return f"sheet {str(workspace_id)[:8]}: written ({sum(len(r) - 1 for r in data.values())} rows)"


async def sync_all(db: Database, settings: DashboardSettings, api: SheetsApi) -> list[str]:
    async with db.identity() as q:
        spaces = await q.all("SELECT workspace_id FROM pipeline_sheet_workspaces()")
    lines = []
    for s in spaces:
        try:
            if line := await sync_one(db, settings, api, s["workspace_id"]):
                lines.append(line)
        except Exception as exc:  # noqa: BLE001 - the next workspace still goes
            log.warning("sheet: a workspace not synced: %s: %s", type(exc).__name__, str(exc)[:200])
    return lines
