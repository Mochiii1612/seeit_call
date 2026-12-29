"""The Pipeline, part 5 (26 Dec 2026, the MayInKrish pilot): the lists in a live Google Sheet.

Against a throwaway database, Google faked with httpx.MockTransport (no network, nothing sent to Google): the Overview
offers Connect Google Sheet (owner or manager only); off to Google asking for drive.file only (and email), offline,
with PKCE; back: a wrong state, a cancel and an unticked box refused; connected: one sheet made with the eight tabs,
the token sealed (never stored plain); the first sync writes every tab RAW, phone numbers masked (also inside a
summary) unless full numbers were chosen (who and when kept, logged); an unchanged minute writes nothing, a change
writes again; a tab deleted in the sheet is made again; Google refusing the token, or the sheet deleted, marks it
broken and the Overview says why; connecting again with the same account keeps the sheet (a new one if it's gone);
disconnect revokes the token and forgets it, the sheet staying in their Drive.

    python test_pipeline_sheet.py
"""

import asyncio
import base64
import json
import sys
import warnings
from datetime import datetime, timezone
from urllib.parse import parse_qs, urlsplit

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import httpx  # noqa: E402
import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import pipeline_sheet as ps  # noqa: E402
from dashboard.config import load_dashboard_settings  # noqa: E402
from dashboard.db import Database  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import SECRET, post, sign_in  # noqa: E402
from test_pipeline_people import call  # noqa: E402

failures = 0
CLIENT_ID = "1234567890-abcdefghijklmnop.apps.googleusercontent.com"
CLIENT_SECRET = "GOCSPX-test_only_not_a_real_secret"
REFRESH = "1//sheet-refresh-token-that-must-never-be-stored-plain"
EMAIL = "owner@example.com"


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:400]}" if detail != "" and not ok else ""))


def b64(data: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()


class FakeGoogle:
    """Google's token endpoint and the Sheets requests Callvilo makes."""

    def __init__(self) -> None:
        self.nonce = ""
        self.scope = f"openid email {ps.SCOPE}"
        self.revoked = False
        self.sheets: dict[str, dict[str, list]] = {}  # spreadsheet id -> tab -> rows
        self.made = 0
        self.writes = 0
        self.revokes: list[str] = []
        self.options: list[str] = []

    def id_token(self) -> str:
        now = int(datetime.now(timezone.utc).timestamp())
        claims = {"iss": "https://accounts.google.com", "aud": CLIENT_ID, "sub": "1093", "email": EMAIL,
                  "email_verified": True, "nonce": self.nonce, "iat": now, "exp": now + 3600}
        return f"{b64({'alg': 'RS256'})}.{b64(claims)}.c2ln"

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.startswith("https://oauth2.googleapis.com/token"):
            form = parse_qs(request.content.decode())
            if form["grant_type"] == ["authorization_code"]:
                if form.get("redirect_uri") != ["http://127.0.0.1:8090/pipeline/sheet/callback"]:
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
        path = urlsplit(url).path.removeprefix("/v4/spreadsheets")
        if request.method == "POST" and path == "":
            self.made += 1
            sid = f"sheet{self.made}"
            body = json.loads(request.content)
            self.sheets[sid] = {s["properties"]["title"]: [] for s in body["sheets"]}
            self.frozen = all(s["properties"]["gridProperties"]["frozenRowCount"] == 1 for s in body["sheets"])
            self.title = body["properties"]["title"]
            return httpx.Response(200, json={"spreadsheetId": sid})
        sid = path.strip("/").split("/")[0].split(":")[0]
        if sid not in self.sheets:
            return httpx.Response(404, json={"error": {"status": "NOT_FOUND"}})
        tabs = self.sheets[sid]
        if request.method == "GET":
            return httpx.Response(200, json={"sheets": [{"properties": {"title": t}} for t in tabs]})
        body = json.loads(request.content)
        if path.endswith(":batchUpdate") and "/values" not in path:
            for r in body["requests"]:
                tabs[r["addSheet"]["properties"]["title"]] = []
            return httpx.Response(200, json={})
        if path.endswith("/values:batchClear"):
            for r in body["ranges"]:
                tab = r.split("'")[1]
                if tab not in tabs:
                    return httpx.Response(400, json={"error": {"status": "INVALID_ARGUMENT"}})
                tabs[tab] = []
            return httpx.Response(200, json={})
        if path.endswith("/values:batchUpdate"):
            self.options.append(body["valueInputOption"])
            self.writes += 1
            for d in body["data"]:
                tabs[d["range"].split("'")[1]] = d["values"]
            return httpx.Response(200, json={})
        return httpx.Response(500, json={"error": "unexpected"})


def settings(url: str):
    return load_dashboard_settings({"CALLVILO_ENV": "development", "DATABASE_URL": url, "CALLVILO_SECRET": SECRET,
                                    "OTP_SENDER": "dev", "GOOGLE_CLIENT_ID": CLIENT_ID,
                                    "GOOGLE_CLIENT_SECRET": CLIENT_SECRET})


def admin(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        cur = conn.execute(sql, args)
        return cur.fetchall() if cur.description else []


def flow(urls) -> None:
    fake, sender = FakeGoogle(), FakeSender()
    config = settings(urls.dashboard)
    api = ps.SheetsApi(config, transport=httpx.MockTransport(fake))

    def sync(force=False):
        async def go():
            d = Database(urls.dashboard)
            await d.open()
            try:
                return await ps.sync_all(d, config, api)
            finally:
                await d.close()
        return asyncio.run(go())

    def app():
        return create_app(config, sender=sender, sheet_api=api, watch_pipeline=False, watch_whatsapp=False,
                          watch_notices=False, sync_calendars=False)

    with TestClient(app(), follow_redirects=False) as owner, TestClient(app(), follow_redirects=False) as viewer:
        sign_in(owner, sender, "9800000094")
        ws = admin(urls, "SELECT m.workspace_id FROM memberships m JOIN users u ON u.id = m.user_id"
                         " WHERE u.phone = '+919800000094'")[0][0]
        admin(urls, "UPDATE workspaces SET name = 'Example Placements', pipeline = true, pipeline_since = now(),"
                    " pilot_numbers = '{+919800000601}' WHERE id = %s", ws)
        user = admin(urls, "INSERT INTO users (phone) VALUES ('+919800000095') RETURNING id")[0][0]
        admin(urls, "INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'viewer')", ws, user)
        sign_in(viewer, sender, "9800000095")
        call(urls, ws, "+919800000601", 80, "call_back", fields={"name": "Ravi", "interest": "Java",
                                                                  "whatsapp_ok": "yes"},
             summary="Wants Java; his friend's number is 9876543210.")
        call(urls, ws, "+919800000602", 80, "just_asking", fields={"name": "=HYPERLINK(\"x\")", "whatsapp_ok": "yes"})
        call(urls, ws, "+919800000603", 90, "just_asking", fields={"name": "Dr. K. Rao", "caller_type": "HOD",
                                                                    "college": "RISE"})

        async def sort():
            from dashboard import pipeline
            d = Database(urls.dashboard)
            await d.open()
            try:
                return await pipeline.sort_once(d)
            finally:
                await d.close()
        asyncio.run(sort())

        print("the Overview, before connecting")
        page = owner.get("/pipeline").text
        check("a Connect Google Sheet button, and the full numbers choice (off)", "Connect Google Sheet" in page
              and 'name="full_numbers"' in page and 'name="full_numbers" value="1" checked' not in page)
        check("  a viewer is told only the owner or a manager can", "Only the workspace's owner or a manager can connect"
              in viewer.get("/pipeline").text)
        check("  a viewer can't start it", post(viewer, "/pipeline/sheet/connect", {}).status_code == 403)

        print("\noff to Google")
        r = post(owner, "/pipeline/sheet/connect", {})
        q = {k: v[0] for k, v in parse_qs(urlsplit(r.headers.get("location", "")).query).items()}
        check("to Google's consent screen, asking for drive.file only (and email)", r.status_code == 303
              and set(q.get("scope", "").split()) == {"openid", "email", ps.SCOPE}, q)
        check("  offline, with consent, PKCE, back to /pipeline/sheet/callback", q.get("access_type") == "offline"
              and q.get("prompt") == "consent" and q.get("code_challenge_method") == "S256"
              and q.get("redirect_uri") == "http://127.0.0.1:8090/pipeline/sheet/callback", q)
        r = owner.get("/pipeline/sheet/callback?state=wrong&code=abc")
        check("back: another state refused", r.status_code == 400 and "expired or was started elsewhere" in r.text)
        r = owner.get(f"/pipeline/sheet/callback?error=access_denied&state={q['state']}")
        check("  cancelled on Google's screen: said so", r.status_code == 400 and "was cancelled" in r.text)
        r = post(owner, "/pipeline/sheet/connect", {})
        q = {k: v[0] for k, v in parse_qs(urlsplit(r.headers["location"]).query).items()}
        policy = owner.get("/pipeline").headers["content-security-policy"]
        check("  the page lets its Connect form go on to Google (form-action covers the redirect)",
              r.headers["location"].startswith("https://accounts.google.com/")
              and "form-action 'self' https://accounts.google.com;" in policy, policy)
        fake.nonce, fake.scope = q["nonce"], "openid email"
        r = owner.get(f"/pipeline/sheet/callback?state={q['state']}&code=abc")
        check("  the Drive box left unticked: asked to tick it", r.status_code == 400 and "tick the box" in r.text)
        r = post(owner, "/pipeline/sheet/connect", {})
        q = {k: v[0] for k, v in parse_qs(urlsplit(r.headers["location"]).query).items()}
        fake.nonce, fake.scope = q["nonce"], f"openid email {ps.SCOPE}"
        r = owner.get(f"/pipeline/sheet/callback?state={q['state']}&code=abc")
        check("connected: back to the Overview", r.status_code == 303 and r.headers["location"]
              == "/pipeline?done=sheet#sheet", (r.status_code, r.text[-300:]))
        row = admin(urls, "SELECT google_email, spreadsheet_id, refresh_token, full_numbers, rows_hash FROM pipeline_sheets")
        check("one sheet made, named for the business, the eight tabs, header rows frozen", fake.made == 1
              and list(fake.sheets["sheet1"]) == list(ps.TABS) and fake.frozen
              and fake.title == "Example Placements: Callvilo Pipeline" and row[0][:2] == (EMAIL, "sheet1"), row)
        check("  the token sealed, never plain", REFRESH.encode() not in bytes(row[0][2])
              and ps.unseal(SECRET.encode(), ws, row[0][2]) == REFRESH)
        check("  written at once (connecting syncs), RAW: nothing runs as a formula", fake.writes == 1
              and fake.options == ["RAW"], fake.writes)
        tabs = fake.sheets["sheet1"]
        ravi = tabs["Interested"][1]
        check("the Interested tab: Ravi, his number masked, also the one inside the summary",
              tabs["Interested"][0] == ps.STUDENT_HEAD and ravi[0] == "Ravi" and ravi[1] == "+91 98••• ••601"
              and "9876543210" not in ravi[12] and "+91 98••• ••210" in ravi[12] and ravi[2] == "Interested"
              and ravi[13].startswith("http://127.0.0.1:8090/pipeline/people/"), ravi)
        check("  a name that looks like a formula is written as it is (RAW)",
              tabs["Deciding"][1][0] == '=HYPERLINK("x")', tabs["Deciding"])
        check("  the HOD on Colleges; to-dos and calls on theirs", tabs["Colleges"][1][0] == "Dr. K. Rao"
              and tabs["Colleges"][1][3] == "RISE" and len(tabs["To-do"]) > 2 and len(tabs["All calls"]) == 4, tabs["Colleges"])
        check("  the To-do tab: each to-do with its priority (High / Medium / Low)", tabs["To-do"][0] == ps.TODO_HEAD
              and all(r[3] in ("High", "Medium", "Low") for r in tabs["To-do"][1:]), tabs["To-do"])
        page = owner.get("/pipeline").text
        check("the Overview: the account, Open the sheet, masked numbers, Disconnect", EMAIL in page
              and "https://docs.google.com/spreadsheets/d/sheet1/edit" in page and "masked" in page
              and "Disconnect" in page, page[:0])

        print("\nthe sync")
        sync()
        check("nothing changed: nothing written", fake.writes == 1, fake.writes)
        call(urls, ws, "+919800000604", 10, "just_asking", fields={"name": "Kiran"})
        asyncio.run(sort())
        sync()
        check("a new call: written again, Kiran on Call again", fake.writes == 2
              and any(r[0] == "Kiran" for r in fake.sheets["sheet1"]["Call again"]), fake.writes)
        del fake.sheets["sheet1"]["To-do"]
        call(urls, ws, "+919800000605", 10, "just_asking", fields={"name": "Gita"})
        asyncio.run(sort())
        sync()
        check("a tab deleted in the sheet: made again and written", "To-do" in fake.sheets["sheet1"]
              and len(fake.sheets["sheet1"]["To-do"]) > 1 and fake.writes == 3)

        print("\nfull numbers, chosen when connecting")
        r = post(owner, "/pipeline/sheet/connect", {"full_numbers": "1"})
        q = {k: v[0] for k, v in parse_qs(urlsplit(r.headers["location"]).query).items()}
        fake.nonce = q["nonce"]
        owner.get(f"/pipeline/sheet/callback?state={q['state']}&code=abc")
        row = admin(urls, "SELECT spreadsheet_id, full_numbers, full_numbers_by IS NOT NULL, full_numbers_at IS NOT NULL"
                          " FROM pipeline_sheets")
        check("the same account again: the same sheet; full numbers on, who and when kept", fake.made == 1
              and row == [("sheet1", True, True, True)], row)
        check("  logged", admin(urls, "SELECT after FROM activity_log WHERE action = 'pipeline.sheet_connected'"
                                      " ORDER BY at DESC LIMIT 1") == [("full phone numbers",)])
        ravi = fake.sheets["sheet1"]["Interested"][1]
        check("  written with the full numbers", ravi[1] == "+91 98000 00601" and "9876543210" in ravi[12], ravi)

        print("\nwhen it breaks")
        fake.revoked = True
        call(urls, ws, "+919800000606", 10, "just_asking", fields={"name": "Uma"})
        asyncio.run(sort())
        lines = sync()
        check("Google refuses the token: broken, the Overview asks to connect again", admin(
              urls, "SELECT status, problem FROM pipeline_sheets") == [("broken", ps.BROKEN)]
              and "Connect it again" in owner.get("/pipeline").text, lines)
        check("  broken: not tried again every minute", sync() == [])
        fake.revoked = False
        del fake.sheets["sheet1"]
        r = post(owner, "/pipeline/sheet/connect", {})
        q = {k: v[0] for k, v in parse_qs(urlsplit(r.headers["location"]).query).items()}
        fake.nonce = q["nonce"]
        owner.get(f"/pipeline/sheet/callback?state={q['state']}&code=abc")
        check("connecting again after the sheet was deleted: a new sheet", fake.made == 2 and admin(
              urls, "SELECT spreadsheet_id, status, full_numbers FROM pipeline_sheets") == [("sheet2", "connected", False)])
        del fake.sheets["sheet2"]
        call(urls, ws, "+919800000607", 10, "just_asking", fields={"name": "Hari"})
        asyncio.run(sort())
        sync()
        check("  the sheet deleted later: broken, saying so", admin(urls, "SELECT status, problem FROM pipeline_sheets")
              == [("broken", ps.GONE)])

        print("\ndisconnect")
        check("a viewer can't", post(viewer, "/pipeline/sheet/disconnect", {}).status_code == 403)
        r = post(owner, "/pipeline/sheet/disconnect", {})
        check("the owner can: Google told to revoke the token, the connection forgotten", r.status_code == 303
              and fake.revokes == [REFRESH] and admin(urls, "SELECT count(*) FROM pipeline_sheets") == [(0,)], r.status_code)


def main() -> int:
    with throwaway_database() as urls:
        flow(urls)
    print(f"\n{'all passed' if not failures else f'{failures} FAILED'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
