"""Signing in to the dashboard: phone OTP (and the allowlist sender), sessions, the workspace
made on the first sign-in and renaming it (Settings), and what a signed-in user can reach.
Drives the real app (dashboard/web.py) over HTTP against a throwaway database, with a fake
code sender: no SMS, no network. Needs the laptop's Postgres (dev/compose.yaml); runs here
only, before a push (deploy.sh LOCAL_TESTS).

    python test_dashboard_auth.py
"""

import asyncio
import io
import logging
import sys
import warnings

import psycopg

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import auth, onboarding  # noqa: E402
from dashboard.config import ConfigError, load_dashboard_settings  # noqa: E402
from dashboard.otp import AllowlistSender, FakeSender, SenderUnavailable, make_sender  # noqa: E402
from dashboard_app import HideQueryStrings  # noqa: E402
from dashboard.seed import EXAMPLE_NAME, EXAMPLE_WORKSPACE_ID, seed  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app, rupees  # noqa: E402

failures = 0
ORIGIN = "http://testserver"
SECRET = "s" * 40


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def settings(url: str, **extra):
    return load_dashboard_settings({"CALLVILO_ENV": "development", "DATABASE_URL": url, "CALLVILO_SECRET": SECRET,
                                    "OTP_SENDER": "dev", **extra})


def post(client: TestClient, path: str, data: dict, *, csrf: bool = True, origin: str = ORIGIN):
    token = client.cookies.get("cv_csrf")
    if token is None:
        client.get("/login")
        token = client.cookies.get("cv_csrf")
    body = {**data, **({"csrf": token} if csrf else {})}
    return client.post(path, data=body, headers={"origin": origin})


def sign_in(client: TestClient, sender: FakeSender, phone: str) -> None:
    post(client, "/login/send", {"phone": phone})
    code = sender.last_code(auth.normalize_phone(phone))
    post(client, "/login/verify", {f"d{i + 1}": d for i, d in enumerate(code)})


def pure() -> None:
    print("phone numbers")
    for raw, expected in [("9800012345", "+919800012345"), ("+91 98000 12345", "+919800012345"),
                          ("098000-12345", "+919800012345"), ("919800012345", "+919800012345"),
                          ("00919800012345", "+919800012345"), ("5800012345", None), ("98000", None),
                          ("+1 415 555 0100", None), ("", None), ("9800012345x", None)]:
        check(f"{raw!r} -> {expected}", auth.normalize_phone(raw) == expected, auth.normalize_phone(raw))
    check("shown as +91 98000 12345", auth.pretty_phone("+919800012345") == "+91 98000 12345")

    print("\nmoney")
    for paise, shown in [(0, "₹0"), (50000, "₹500"), (12345600, "₹1,23,456"), (1234567800, "₹1,23,45,678"),
                         (-500, "-₹5"), (150, "₹1.50")]:
        check(f"{paise} paise -> {shown}", rupees(paise) == shown, rupees(paise))

    print("\nsettings")
    base = {"DATABASE_URL": "postgresql://x@127.0.0.1/db", "CALLVILO_SECRET": SECRET}
    cases = [
        ("production refuses the dev sender (it prints codes)", {**base, "OTP_SENDER": "dev"}),
        ("production needs a secret of 32+ characters", {"DATABASE_URL": "postgresql://x@127.0.0.1/db"}),
        ("production refuses cookies without Secure", {**base, "COOKIE_SECURE": "0"}),
        ("no database, no start", {"CALLVILO_SECRET": SECRET}),
    ]
    for label, env in cases:
        try:
            load_dashboard_settings(env)
            check(label, False)
        except ConfigError as exc:
            check(label, SECRET not in str(exc))
    prod = load_dashboard_settings(base)
    check("production by default: codes disabled, secure cookies",
          prod.production and prod.otp_sender == "disabled" and prod.cookie_secure)

    print("\nthe allowlist sender (the server, before an SMS provider)")
    for label, env in [("allowlist with no numbers is refused", {**base, "OTP_SENDER": "allowlist"}),
                       ("a number that is not an Indian mobile is refused",
                        {**base, "OTP_SENDER": "allowlist", "OTP_ALLOWLIST": "98000 12345, 12345"})]:
        try:
            load_dashboard_settings(env)
            check(label, False)
        except ConfigError as exc:
            check(label, "12345" in str(exc) or "at least one" in str(exc), str(exc))
    allow = load_dashboard_settings({**base, "OTP_SENDER": "allowlist", "OTP_ALLOWLIST": "98000 12345 , +91 90000 00002"})
    check("is allowed in production, numbers written any usual way",
          allow.production and allow.otp_allowlist == {"+919800012345", "+919000000002"})
    out = io.StringIO()
    sender = AllowlistSender(allow.otp_allowlist, out=out)
    check("make_sender picks it", make_sender(allow).name == "allowlist")
    asyncio.run(sender.send("+919800012345", "123456"))
    check("an allowed number's code is written to the journal (stderr), nowhere else",
          out.getvalue().strip() == "[allowlist sign-in code] +919800012345: 123456")
    try:
        asyncio.run(sender.send("+919811111111", "654321"))
        check("any other number is refused", False)
    except SenderUnavailable as exc:
        check("any other number is refused, saying so, and its code is written nowhere",
              "can't be sent to this number" in str(exc) and "654321" not in out.getvalue())

    print("\nthe workspace a new user gets")
    check("named after their first name", onboarding.workspace_name("  Asha ") == "Asha's workspace")
    check("'My workspace' when no name is known", onboarding.workspace_name("") == "My workspace"
          and onboarding.workspace_name(None) == "My workspace" and onboarding.workspace_name("\x07") == "My workspace")
    long = onboarding.workspace_name("A" * 300)
    check("a very long first name still makes a valid name", onboarding.check_name(long) is None, len(long))

    print("\nthe access log")
    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d',
                               ("127.0.0.1:5", "GET", "/login/google/callback?state=s&code=4/one-time", "1.1", 303), None)
    HideQueryStrings().filter(record)
    check("keeps the path, never the query string (Google's one-time code)",
          record.getMessage() == '127.0.0.1:5 - "GET /login/google/callback?… HTTP/1.1" 303', record.getMessage())


def flow(urls) -> None:
    seed(urls.admin)
    admin = psycopg.connect(urls.admin, autocommit=True)
    sender = FakeSender()
    app = create_app(settings(urls.dashboard), sender=sender)
    with TestClient(app, follow_redirects=False) as client:
        print("\nsigning in")
        check("/health says the database is reachable", client.get("/health").json() == {"ok": True, "db": True})
        r = client.get("/")
        check("signed out, / goes to /login", r.status_code == 303 and r.headers["location"] == "/login")
        r = client.get("/login")
        page = r.text
        check("the sign-in page is served, with a form token cookie", r.status_code == 200 and client.cookies.get("cv_csrf"))
        check("it is built for phones (viewport) and has no inline style or script (the CSP allows none)",
              'name="viewport"' in page and "style=" not in page and "<script>" not in page)
        check("security headers are set", "frame-ancestors 'none'" in r.headers.get("content-security-policy", "")
              and r.headers.get("x-content-type-options") == "nosniff")
        check("a POST without the form token is refused", post(client, "/login/send", {"phone": "9800012345"},
                                                                csrf=False).status_code == 403)
        check("a POST from another site is refused", post(client, "/login/send", {"phone": "9800012345"},
                                                           origin="https://evil.example").status_code == 403)
        r = post(client, "/login/send", {"phone": "12345"})
        check("a number that is not an Indian mobile is refused", r.status_code == 400 and "10-digit" in r.text)
        check("and nothing was sent", sender.sent == [])

        phone = "+919800012345"
        r = post(client, "/login/send", {"phone": "98000 12345"})
        check("a mobile number gets a code and goes on to the code step",
              r.status_code == 303 and r.headers["location"] == "/login/code" and sender.sent[-1][0] == phone)
        code = sender.last_code(phone)
        check("the code is 6 digits", len(code) == 6 and code.isdigit())
        stored = admin.execute("SELECT code_hash FROM otp_challenges WHERE phone = %s", (phone,)).fetchone()[0]
        check("only an HMAC of the code is stored", code.encode() not in bytes(stored) and len(bytes(stored)) == 32)
        r = client.get("/login/code")
        check("the code step names the number", r.status_code == 200 and "+91 98000 12345" in r.text)
        r = post(client, "/login/resend", {})
        check("asking again at once is refused, with the wait", r.status_code == 429 and "wait" in r.text)

        wrong = "000000" if code != "000000" else "111111"
        r = post(client, "/login/verify", {"code": wrong})
        check("a wrong code says how many tries are left", r.status_code == 400 and "4 tries left" in r.text)
        r = post(client, "/login/verify", {f"d{i + 1}": d for i, d in enumerate(code)})
        check("the right code signs in", r.status_code == 303 and r.headers["location"] == "/")
        token = client.cookies.get("cv_session")
        set_cookie = r.headers.get("set-cookie", "").lower()
        check("the session cookie is HttpOnly and SameSite", "httponly" in set_cookie and "samesite=lax" in set_cookie)
        stored = admin.execute("SELECT token_hash FROM sessions").fetchone()[0]
        check("only a hash of the session token is stored", token and token.encode() not in bytes(stored))
        check("signing in made the user", admin.execute("SELECT count(*) FROM users WHERE phone = %s",
                                                        (phone,)).fetchone()[0] == 1)
        user = admin.execute("SELECT id FROM users WHERE phone = %s", (phone,)).fetchone()[0]
        mine = admin.execute("SELECT w.id, w.name, m.role FROM workspaces w JOIN memberships m "
                             "ON m.workspace_id = w.id WHERE m.user_id = %s", (user,)).fetchall()
        check("and a workspace of their own, with them as owner: 'My workspace' (no name known)",
              [row[1:] for row in mine] == [("My workspace", "owner")], mine)
        r = client.get("/")
        check("Home is the next page, nothing asked in between", r.status_code == 200 and "Namaste, My workspace" in r.text)

        print("\nrenaming the workspace (Settings)")
        r = client.get("/settings")
        check("Settings has the workspace's name, to rename", r.status_code == 200 and "Rename workspace" in r.text
              and 'value="My workspace"' in r.text and 'href="/settings" aria-current="page"' in r.text
              and "style=" not in r.text)
        for label, name in [("an empty name", " "), ("a name that is too long", "x" * 81)]:
            r = post(client, "/settings/workspace", {"name": name})
            check(f"{label} is refused, saying why", r.status_code == 400 and "2 to 80" in r.text
                  and 'aria-invalid="true"' in r.text)
        check("a rename without the form token is refused",
              post(client, "/settings/workspace", {"name": "Sneaky"}, csrf=False).status_code == 403)
        check("as is one from another site", post(client, "/settings/workspace", {"name": "Sneaky"},
                                                  origin="https://evil.example").status_code == 403)
        r = post(client, "/settings/workspace", {"name": "  Delta\tOpticals\x07 "})
        check("a new name is saved", r.status_code == 303 and r.headers["location"] == "/settings?saved=1")
        check("tidied (spaces, no control characters)", admin.execute(
            "SELECT name FROM workspaces WHERE id = %s", (mine[0][0],)).fetchone()[0] == "Delta Opticals")
        r = client.get("/settings?saved=1")
        check("and shown, in the sidebar too", "Workspace renamed." in r.text and "Delta Opticals" in r.text
              and "My workspace" not in r.text)
        admin.execute("UPDATE memberships SET role = 'manager' WHERE user_id = %s", (user,))
        r = client.get("/settings")
        check("a member who is not the owner sees the name but no form",
              r.status_code == 200 and "Delta Opticals" in r.text and "Rename workspace" not in r.text)
        r = post(client, "/settings/workspace", {"name": "Taken Over"})
        check("and cannot rename it", r.status_code == 400 and "Only the workspace" in r.text and admin.execute(
            "SELECT name FROM workspaces WHERE id = %s", (mine[0][0],)).fetchone()[0] == "Delta Opticals")
        admin.execute("DELETE FROM memberships WHERE user_id = %s", (user,))

        print("\nthe app shell")
        admin.execute("INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'owner')",
                      (EXAMPLE_WORKSPACE_ID, user))
        r = client.get("/")
        check("added to Example Solar, Home shows it", r.status_code == 200 and f"Namaste, {EXAMPLE_NAME}" in r.text)
        for label in ("All employees", "Hire an employee", "Leads", "Conversations", "Performance",
                      "Numbers &amp; credits", "Settings", "₹0", "Calls aren’t charged yet"):  # CREDITS off
            check(f"the sidebar has {label!r}", label in r.text)
        check("Home is marked as the current page", 'href="/" aria-current="page"' in r.text)
        r = client.get("/billing")
        check("Numbers & credits (Phase 5a): the owner sees the balance",
              r.status_code == 200 and 'id="balance"' in r.text and 'href="/billing" aria-current="page"' in r.text)
        admin.execute("INSERT INTO credit_ledger (workspace_id, kind, amount_paise) VALUES (%s, 'topup', 50000)",
                      (EXAMPLE_WORKSPACE_ID,))
        check("the credits card shows the ledger's balance", "₹500" in client.get("/").text)

        print("\na second business")
        beta = admin.execute("INSERT INTO workspaces (name) VALUES ('Beta Clinic') RETURNING id").fetchone()[0]
        other = FakeSender()
        with TestClient(create_app(settings(urls.dashboard), sender=other), follow_redirects=False) as client_b:
            sign_in(client_b, other, "9000000002")
            user_b = admin.execute("SELECT id FROM users WHERE phone = '+919000000002'").fetchone()[0]
            admin.execute("DELETE FROM memberships WHERE user_id = %s", (user_b,))  # its own, from sign-up
            admin.execute("INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'owner')", (beta, user_b))
            page_b = client_b.get("/").text
            check("its owner sees their own workspace", "Namaste, Beta Clinic" in page_b and EXAMPLE_NAME not in page_b)
            admin.execute("UPDATE sessions SET workspace_id = %s WHERE user_id = %s", (EXAMPLE_WORKSPACE_ID, user_b))
            page_b = client_b.get("/").text
            check("a session pointed at someone else's workspace falls back to their own",
                  "Beta Clinic" in page_b and EXAMPLE_NAME not in page_b and "₹500" not in page_b)

        print("\nlosing access, and signing out")
        admin.execute("DELETE FROM memberships WHERE user_id = %s", (user,))
        r = client.get("/")
        check("a removed member loses the workspace at once, and is given one of their own",
              r.status_code == 200 and EXAMPLE_NAME not in r.text and "My workspace" in r.text)
        r = post(client, "/logout", {})
        check("signing out ends the session", r.status_code == 303 and
              admin.execute("SELECT count(*) FROM sessions WHERE user_id = %s", (user,)).fetchone()[0] == 0)
        client.cookies.set("cv_session", token)
        check("the old cookie no longer works", client.get("/").status_code == 303)

        print("\ncodes that must not work")
        client.cookies.delete("cv_session")
        client.cookies.set("cv_login", phone)  # as if the number were still being signed in
        r = post(client, "/login/verify", {"code": code})
        check("a used code cannot sign in again", r.status_code == 400 and "expired" in r.text and
              client.cookies.get("cv_session") is None)
        admin.execute("DELETE FROM otp_challenges")  # clear the resend wait and the hourly count
        post(client, "/login/send", {"phone": phone})
        fresh = sender.last_code(phone)
        admin.execute("UPDATE otp_challenges SET expires_at = now() - interval '1 second' WHERE consumed_at IS NULL")
        r = post(client, "/login/verify", {"code": fresh})
        check("an expired code is refused", r.status_code == 400 and "expired" in r.text)
        admin.execute("DELETE FROM otp_challenges")
        post(client, "/login/send", {"phone": phone})
        fresh = sender.last_code(phone)
        bad = "000000" if fresh != "000000" else "111111"
        for _ in range(auth.MAX_ATTEMPTS):
            r = post(client, "/login/verify", {"code": bad})
        check("five wrong tries use up the code", "Too many wrong tries" in r.text)
        r = post(client, "/login/verify", {"code": fresh})
        check("after which even the right one is refused", r.status_code == 400)

        admin.execute("DELETE FROM otp_challenges")
        admin.execute("INSERT INTO otp_challenges (phone, code_hash, expires_at, created_at, consumed_at) "
                      "SELECT %s, '\\x00', now(), now() - interval '10 minutes', now() FROM generate_series(1, %s)",
                      (phone, auth.SENDS_PER_PHONE_HOUR))
        sent_before = len(sender.sent)
        r = post(client, "/login/send", {"phone": phone})
        check(f"more than {auth.SENDS_PER_PHONE_HOUR} codes an hour to one number is refused",
              r.status_code == 429 and "Too many" in r.text and len(sender.sent) == sent_before)

        admin.execute("DELETE FROM otp_challenges")
        sender.fail = True
        r = post(client, "/login/send", {"phone": phone})
        check("a sender that cannot send says so", r.status_code == 429 and "could not be sent" in r.text)
        check("and its code is cancelled", admin.execute(
            "SELECT count(*) FROM otp_challenges WHERE consumed_at IS NULL").fetchone()[0] == 0)
    admin.close()

    print("\nproduction cookies")
    prod = load_dashboard_settings({"DATABASE_URL": urls.dashboard, "CALLVILO_SECRET": SECRET})
    with TestClient(create_app(prod, sender=FakeSender()), follow_redirects=False) as client:
        header = client.get("/login").headers.get("set-cookie", "")
        check("are __Host- prefixed and Secure", header.startswith("__Host-cv_csrf=") and "secure" in header.lower(), header)


def main() -> None:
    pure()
    with throwaway_database() as urls:
        flow(urls)
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
