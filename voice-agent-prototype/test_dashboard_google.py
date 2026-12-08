"""Signing in with Google, and the workspace made on the first sign-in. Drives the real
app (dashboard/web.py) over HTTP against a throwaway database. Google's token endpoint is
faked: no network, nothing sent to Google. Needs the laptop's Postgres (dev/compose.yaml);
runs here only, before a push (deploy.sh LOCAL_TESTS).

    python test_dashboard_google.py
"""

import asyncio
import base64
import json
import sys
import time
import warnings
from urllib.parse import parse_qs, urlsplit

import httpx
import psycopg

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import auth, google  # noqa: E402
from dashboard.config import ConfigError, load_dashboard_settings  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.seed import EXAMPLE_NAME, seed  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402

failures = 0
ORIGIN = "http://testserver"
SECRET = "s" * 40
CLIENT_ID = "1234567890-abcdefghijklmnop.apps.googleusercontent.com"
CLIENT_SECRET = "GOCSPX-test_only_not_a_real_secret"
seen: list[str] = []  # every response the browser got, to look for the client secret in


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def settings(url: str, google_on: bool = True, **extra):
    env = {"CALLVILO_ENV": "development", "DATABASE_URL": url, "CALLVILO_SECRET": SECRET, "OTP_SENDER": "dev", **extra}
    if google_on:
        env |= {"GOOGLE_CLIENT_ID": CLIENT_ID, "GOOGLE_CLIENT_SECRET": CLIENT_SECRET}
    return load_dashboard_settings(env)


def b64(data: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(data).encode()).rstrip(b"=").decode()


def jwt(claims: dict) -> str:
    return f"{b64({'alg': 'RS256', 'kid': 'test'})}.{b64(claims)}.c2lnbmF0dXJl"


class FakeGoogle:
    """Google's token endpoint: answers the code with an ID token for the account the test picks."""

    def __init__(self):
        self.claims: dict = {}
        self.fail = False
        self.verifiers: list[str] = []

    async def __call__(self, code: str, verifier: str) -> dict:
        self.verifiers.append(verifier)
        if self.fail:
            raise google.GoogleError(google.FAILED)
        return {"id_token": jwt(self.claims), "access_token": "unused", "token_type": "Bearer"}


def keep(r):
    seen.append(r.text + "\n" + "\n".join(f"{k}: {v}" for k, v in r.headers.items()))
    return r


def post(client: TestClient, path: str, data: dict):
    token = client.cookies.get("cv_csrf")
    if token is None:
        keep(client.get("/login"))
        token = client.cookies.get("cv_csrf")
    return keep(client.post(path, data={**data, "csrf": token}, headers={"origin": ORIGIN}))


def google_sign_in(client: TestClient, fake: FakeGoogle, *, sub: str, email: str, state: str | None = None,
                   **claims):
    """Press "Continue with Google", be that account at Google, come back. Returns the callback's response."""
    start = keep(client.get("/login/google"))
    query = parse_qs(urlsplit(start.headers["location"]).query)
    now = int(time.time())
    fake.claims = {"iss": "https://accounts.google.com", "aud": CLIENT_ID, "azp": CLIENT_ID, "sub": sub,
                   "email": email, "email_verified": True, "name": "Test Person", "nonce": query["nonce"][0],
                   "iat": now, "exp": now + 3600, **claims}
    fake.challenge = query["code_challenge"][0]
    return keep(client.get("/login/google/callback", params={"state": state or query["state"][0], "code": "4/test"}))


def users(admin) -> int:
    return admin.execute("SELECT count(*) FROM users").fetchone()[0]


def pure() -> None:
    print("settings")
    base = {"CALLVILO_ENV": "development", "DATABASE_URL": "postgresql://x@127.0.0.1/db", "CALLVILO_SECRET": SECRET}
    for label, env in [
        ("a client ID without its secret is refused", {**base, "GOOGLE_CLIENT_ID": CLIENT_ID}),
        ("a secret without its client ID is refused", {**base, "GOOGLE_CLIENT_SECRET": CLIENT_SECRET}),
        ("a client ID that is not Google's is refused",
         {**base, "GOOGLE_CLIENT_ID": "abc", "GOOGLE_CLIENT_SECRET": CLIENT_SECRET}),
        ("production refuses an http:// dashboard address",
         {**base, "CALLVILO_ENV": "production", "OTP_SENDER": "disabled", "DASHBOARD_URL": "http://app.example"}),
    ]:
        try:
            load_dashboard_settings(env)
            check(label, False)
        except ConfigError as exc:
            check(label, CLIENT_SECRET not in str(exc))
    on = load_dashboard_settings({**base, "GOOGLE_CLIENT_ID": CLIENT_ID, "GOOGLE_CLIENT_SECRET": CLIENT_SECRET})
    check("both set: Google is on, coming back to DASHBOARD_URL/login/google/callback",
          on.google_enabled and on.google_redirect_uri == "http://127.0.0.1:8090/login/google/callback")
    check("the settings never print the client secret, the signing key or the database URL",
          CLIENT_SECRET not in repr(on) and SECRET not in repr(on) and "postgresql" not in repr(on))
    prod = load_dashboard_settings({"DATABASE_URL": "postgresql://x@127.0.0.1/db", "CALLVILO_SECRET": SECRET})
    check("production comes back to https://app.callvilo.tech, and Google is off until configured",
          prod.google_redirect_uri == "https://app.callvilo.tech/login/google/callback" and not prod.google_enabled)

    print("\nthe flow cookie")
    url, cookie = google.start(on, now=1000)
    flow = google.read_flow(on.secret, cookie, now=1000 + google.FLOW_TTL_S)
    query = parse_qs(urlsplit(url).query)
    check("it holds this sign-in's state and nonce", flow is not None and [flow.state] == query["state"]
          and [flow.nonce] == query["nonce"])
    check("and the PKCE verifier behind the challenge Google is sent (S256)",
          flow is not None and [google.code_challenge(flow.verifier)] == query["code_challenge"]
          and flow.verifier not in url)
    check("it is refused after 10 minutes", google.read_flow(on.secret, cookie, now=1001 + google.FLOW_TTL_S) is None)
    payload, signature = cookie.rsplit(".", 1)
    forged = b64({"s": "mine", "n": "x", "v": "y", "t": 1000}) + "." + signature
    check("altered, it is refused", google.read_flow(on.secret, forged, now=1000) is None)
    check("signed with another key, it is refused", google.read_flow(b"k" * 40, cookie, now=1000) is None)
    check("rubbish is refused", google.read_flow(on.secret, "x.y", now=1000) is None
          and google.read_flow(on.secret, None) is None)

    print("\nthe ID token")
    now = time.time()
    good = {"iss": "accounts.google.com", "aud": CLIENT_ID, "sub": "1001", "email": "a@example.com",
            "email_verified": True, "nonce": "n1", "iat": now, "exp": now + 3600, "name": "A"}

    def accepted(**changes) -> bool:
        try:
            google.identity(jwt({**good, **changes}), client_id=CLIENT_ID, nonce="n1", now=now)
            return True
        except google.GoogleError:
            return False

    check("a good one is accepted (either issuer spelling)", accepted() and accepted(iss="https://accounts.google.com"))
    check("several audiences: only with azp = our client", accepted(aud=[CLIENT_ID, "other"], azp=CLIENT_ID)
          and not accepted(aud=[CLIENT_ID, "other"], azp="other"))
    for label, change in [("another app's", {"aud": "999-other.apps.googleusercontent.com"}),
                          ("another issuer's", {"iss": "https://evil.example"}),
                          ("an expired", {"exp": now - 600}), ("a future", {"iat": now + 600}),
                          ("another sign-in's (nonce)", {"nonce": "n2"}), ("an unverified email's",
                                                                           {"email_verified": False}),
                          ("an email-less", {"email": None}), ("a subject-less", {"sub": None})]:
        check(f"{label} is refused", not accepted(**change))
    try:
        google.identity(jwt({**good, "email_verified": False}), client_id=CLIENT_ID, nonce="n1", now=now)
    except google.GoogleError as exc:
        check("an unverified email says so", "isn't verified" in str(exc))

    def first_name(**changes) -> str:
        return google.identity(jwt({**good, **changes}), client_id=CLIENT_ID, nonce="n1", now=now).first_name

    check("the first name is Google's given_name", first_name(given_name="Mary Ann", name="Mary Ann Example")
          == "Mary Ann")
    check("else the name's first word, else nothing", first_name(given_name=None, name="Ravi Example") == "Ravi"
          and first_name(given_name=None, name=None) == "")

    print("\nGoogle's token endpoint (a fake transport, no network)")
    sent = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        if b"code=bad" in request.content:
            return httpx.Response(400, json={"error": "invalid_grant"})
        return httpx.Response(200, json={"id_token": "x.y.z"})

    exchange = google.HttpTokenExchange(on, transport=httpx.MockTransport(handler))
    tokens = asyncio.run(exchange("4/abc", "verifier-1"))
    form = parse_qs(sent[0].content.decode())
    check("the code is swapped at Google's token endpoint, by POST", sent[0].method == "POST"
          and str(sent[0].url) == google.TOKEN_URL and tokens == {"id_token": "x.y.z"})
    check("with the verifier, our client, its secret and the same redirect URI",
          form == {"grant_type": ["authorization_code"], "code": ["4/abc"], "code_verifier": ["verifier-1"],
                   "client_id": [CLIENT_ID], "client_secret": [CLIENT_SECRET],
                   "redirect_uri": ["http://127.0.0.1:8090/login/google/callback"]}, form)
    try:
        asyncio.run(exchange("bad", "v"))
        check("a refused code is an error", False)
    except google.GoogleError as exc:
        check("a refused code is an error, with a message for the person", str(exc) == google.FAILED)

    def down(request):
        raise httpx.ConnectError("no route")

    try:
        asyncio.run(google.HttpTokenExchange(on, transport=httpx.MockTransport(down))("4/abc", "v"))
        check("Google unreachable is an error", False)
    except google.GoogleError:
        check("Google unreachable is an error, not a crash", True)


def flow(urls) -> None:
    seed(urls.admin)
    admin = psycopg.connect(urls.admin, autocommit=True)

    print("\nthe users table")
    for label, sql in [("a user needs a phone or an email", "INSERT INTO users (name) VALUES ('nobody')"),
                       ("an email belongs to one user, whatever its case",
                        "INSERT INTO users (email) VALUES ('dup@example.com'), ('DUP@example.com')")]:
        try:
            admin.execute(sql)
            check(label, False)
        except psycopg.errors.IntegrityError:
            check(label, True)

    print("\nwithout a Google client")
    with TestClient(create_app(settings(urls.dashboard, google_on=False), sender=FakeSender()),
                    follow_redirects=False) as client:
        page = client.get("/login").text
        check("the sign-in page has no Google button, and the phone form as before",
              "Continue with Google" not in page and "Send OTP" in page)
        check("and the Google routes are not there", client.get("/login/google").status_code == 404
              and client.get("/login/google/callback?state=x&code=y").status_code == 404)

    fake, sender = FakeGoogle(), FakeSender()
    app = create_app(settings(urls.dashboard), sender=sender, google_exchange=fake)
    with TestClient(app, follow_redirects=False) as client:
        print("\nthe sign-in page")
        page = keep(client.get("/login")).text
        check("Continue with Google, and a small link to use a phone number instead",
              0 <= page.find('href="/login/google"') < page.find('href="/login?with=phone"')
              and "Use phone number instead" in page and "Send OTP" not in page)
        page = keep(client.get("/login?with=phone")).text
        check("which shows the phone form, with a way back to Google",
              "Send OTP" in page and 'href="/login"' in page and "Use Google instead" in page)
        check("no inline style or script, and no Google script (the CSP stays 'self')",
              "style=" not in page and "<script>" not in page and "accounts.google.com" not in page
              and "gsi/client" not in page)
        r = keep(client.get("/login/google"))
        target = urlsplit(r.headers["location"])
        query = parse_qs(target.query)
        check("the button goes to Google's sign-in", r.status_code == 303
              and f"{target.scheme}://{target.netloc}{target.path}" == google.AUTH_URL)
        check("asking for openid, email and profile only", query["scope"] == ["openid email profile"])
        check("for our client, coming back to our callback, with state, nonce and an S256 challenge",
              query["client_id"] == [CLIENT_ID] and query["response_type"] == ["code"]
              and query["redirect_uri"] == ["http://127.0.0.1:8090/login/google/callback"]
              and query["code_challenge_method"] == ["S256"] and query["state"] and query["nonce"])
        cookie_header = r.headers.get("set-cookie", "").lower()
        check("the flow cookie is HttpOnly, SameSite=Lax (it must come back from Google) and lasts 10 minutes",
              cookie_header.startswith("cv_google=") and "httponly" in cookie_header and "samesite=lax" in cookie_header
              and "max-age=600" in cookie_header, cookie_header)

        print("\ncallbacks that must not sign anyone in")
        before = users(admin)
        r = google_sign_in(client, fake, sub="2001", email="new@example.com", state="someone-elses-state")
        check("another sign-in's state is refused", r.status_code == 400 and "started elsewhere" in r.text
              and client.cookies.get("cv_session") is None)
        client.cookies.delete("cv_google")
        r = keep(client.get("/login/google/callback", params={"state": query["state"][0], "code": "4/x"}))
        check("a callback this browser did not start is refused", r.status_code == 400
              and client.cookies.get("cv_session") is None)
        r = keep(client.get("/login/google/callback", params={"error": "access_denied"}))
        check("Cancel at Google comes back to the sign-in page, saying so", r.status_code == 400
              and "cancelled" in r.text and "Continue with Google" in r.text)
        for label, claims in [("an unverified Google email", {"email_verified": False}),
                              ("a token for another app", {"aud": "999-x.apps.googleusercontent.com"}),
                              ("an expired token", {"exp": int(time.time()) - 600}),
                              ("a token from another sign-in (nonce)", {"nonce": "replayed"})]:
            r = google_sign_in(client, fake, sub="2001", email="new@example.com", **claims)
            check(f"{label} is refused", r.status_code == 400 and client.cookies.get("cv_session") is None)
        fake.fail = True
        r = google_sign_in(client, fake, sub="2001", email="new@example.com")
        check("Google refusing the code is shown, not a crash", r.status_code == 400 and "try again, or use your mobile number" in r.text)
        fake.fail = False
        check("and none of them made a user", users(admin) == before)

        print("\na new Google account")
        r = google_sign_in(client, fake, sub="2001", email="new@example.com", name="Asha Example", given_name="Asha")
        check("signs in and goes home", r.status_code == 303 and r.headers["location"] == "/"
              and client.cookies.get("cv_session"))
        check("with the PKCE verifier sent to Google matching the challenge",
              google.code_challenge(fake.verifiers[-1]) == fake.challenge)
        check("the flow cookie is cleared", client.cookies.get("cv_google") is None)
        row = admin.execute("SELECT id, phone, email, google_sub, name, contact_phone FROM users "
                            "WHERE google_sub = '2001'").fetchone()
        check("one user: Google's email, name and id; no phone, and no contact number asked for",
              row is not None and row[1:] == (None, "new@example.com", "2001", "Asha Example", None), row)
        new_user = row[0]
        owned = admin.execute("SELECT w.name, m.role FROM memberships m JOIN workspaces w ON w.id = m.workspace_id "
                              "WHERE m.user_id = %s", (new_user,)).fetchall()
        check("and a workspace of their own, named after their first name, with them as owner",
              owned == [("Asha's workspace", "owner")], owned)
        r = keep(client.get("/"))
        check("Home is the very next page: nothing asked in between", r.status_code == 200
              and "Namaste, Asha" in r.text and "Asha&#39;s workspace" in r.text, r.status_code)
        check("the old in-between pages are gone", client.get("/welcome").status_code == 404
              and client.get("/start").status_code == 404)
        r = keep(client.get("/login/google"))
        check("Start free again while signed in goes home, not to Google",
              r.status_code == 303 and r.headers["location"] == "/")
        post(client, "/logout", {})

        r = google_sign_in(client, fake, sub="2001", email="new@example.com", given_name="Asha")
        check("the same Google account again is the same user, with the same one workspace",
              r.status_code == 303 and admin.execute(
                  "SELECT count(*) FROM users WHERE google_sub = '2001'").fetchone()[0] == 1
              and admin.execute("SELECT count(*) FROM memberships WHERE user_id = %s", (new_user,)).fetchone()[0] == 1)
        post(client, "/logout", {})

        r = google_sign_in(client, fake, sub="2002", email="noname@example.com", name=None, given_name=None)
        check("no name from Google: 'My workspace'", r.status_code == 303 and admin.execute(
            "SELECT w.name FROM memberships m JOIN workspaces w ON w.id = m.workspace_id JOIN users u ON u.id = m.user_id "
            "WHERE u.google_sub = '2002'").fetchone() == ("My workspace",))
        post(client, "/logout", {})

        print("\na phone sign-up")
        client.cookies.clear()
        keep(client.get("/login?with=phone"))
        post(client, "/login/send", {"phone": "98000 55555"})
        r = post(client, "/login/verify", {"code": sender.last_code("+919800055555")})
        check("signs in and goes home", r.status_code == 303 and r.headers["location"] == "/")
        r = keep(client.get("/"))
        phone_user = admin.execute("SELECT id FROM users WHERE phone = '+919800055555'").fetchone()[0]
        check("its own user, in a workspace of its own ('My workspace'), not the Google user's",
              phone_user != new_user and r.status_code == 200 and "My workspace" in r.text
              and "Asha" not in r.text)
        post(client, "/logout", {})

        print("\nlinking by verified email")
        seed(urls.admin, owner_email="Owner@Example.com")
        owner = admin.execute("SELECT id FROM users WHERE email = 'Owner@Example.com'").fetchone()[0]
        before = users(admin)
        r = google_sign_in(client, fake, sub="3001", email="owner@example.com", name="Owner Person")
        check("a Google account with an owner's email signs in as that owner (case ignored)", r.status_code == 303
              and users(admin) == before and admin.execute(
                  "SELECT google_sub FROM users WHERE id = %s", (owner,)).fetchone()[0] == "3001")
        r = keep(client.get("/"))
        check("and goes straight to that workspace; no second one is made", r.status_code == 200
              and EXAMPLE_NAME in r.text and admin.execute(
                  "SELECT count(*) FROM memberships WHERE user_id = %s", (owner,)).fetchone()[0] == 1)
        post(client, "/logout", {})

        r = google_sign_in(client, fake, sub="3002", email="owner@example.com")
        check("a second Google account with the same email is refused: the link is never moved",
              r.status_code == 400 and "different Google account" in r.text and client.cookies.get("cv_session") is None
              and admin.execute("SELECT google_sub FROM users WHERE id = %s", (owner,)).fetchone()[0] == "3001")

        admin.execute("UPDATE users SET email = 'phone.person@example.com' WHERE id = %s", (phone_user,))
        r = google_sign_in(client, fake, sub="4001", email="phone.person@example.com")
        check("a phone user with that email gets Google as a second way in", r.status_code == 303 and admin.execute(
            "SELECT google_sub, phone FROM users WHERE id = %s", (phone_user,)).fetchone() == ("4001", "+919800055555"))
        check("and keeps their one workspace", keep(client.get("/")).status_code == 200 and admin.execute(
            "SELECT count(*) FROM memberships WHERE user_id = %s", (phone_user,)).fetchone()[0] == 1)
        post(client, "/logout", {})

    print("\nproduction")
    prod = load_dashboard_settings({"DATABASE_URL": urls.dashboard, "CALLVILO_SECRET": SECRET,
                                    "GOOGLE_CLIENT_ID": CLIENT_ID, "GOOGLE_CLIENT_SECRET": CLIENT_SECRET})
    with TestClient(create_app(prod, sender=FakeSender(), google_exchange=FakeGoogle()), follow_redirects=False,
                    base_url="https://testserver") as client:
        r = keep(client.get("/login/google"))
        header = r.headers.get("set-cookie", "")
        check("the flow cookie is __Host- prefixed and Secure", header.startswith("__Host-cv_google=")
              and "secure" in header.lower(), header)
        check("and Google is told to come back to https://app.callvilo.tech",
              parse_qs(urlsplit(r.headers["location"]).query)["redirect_uri"]
              == ["https://app.callvilo.tech/login/google/callback"])
    admin.close()

    check(f"the client secret is in none of the {len(seen)} responses (pages, headers, redirects)",
          not any(CLIENT_SECRET in text for text in seen))


def main() -> None:
    pure()
    with throwaway_database() as urls:
        flow(urls)
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
