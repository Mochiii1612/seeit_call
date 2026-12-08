"""The dashboard's pages: sign-in, and the app shell (sidebar and a page per section).

Server-rendered HTML (Jinja2, autoescaped), one stylesheet, one small script; no build step,
nothing loaded from another site (Content-Security-Policy: 'self' only).

Every form POST carries a CSRF token that must match the cv_csrf cookie (double submit), and
a POST from another origin is refused. Cookies are HttpOnly and SameSite; in production they
are Secure and __Host- prefixed.

Phase 1 builds the sign-in (a phone code, or Google: google.py) and the shell. The sections
behind the sidebar links say which phase builds them.
"""

from __future__ import annotations

import hmac
import ipaddress
import logging
import secrets
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit
from zoneinfo import ZoneInfo

import psycopg
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from psycopg_pool import PoolTimeout

from dashboard import auth, google, onboarding
from dashboard.config import DashboardSettings
from dashboard.db import Database
from dashboard.otp import OtpSender, make_sender

log = logging.getLogger(__name__)
HERE = Path(__file__).resolve().parent
MAX_FORM_BYTES = 8192
LOGIN_COOKIE_S = 900  # the number being signed in, between sending the code and entering it

# The sidebar: (path, label) per group; a group of None has no heading.
NAV = (
    (None, (("/", "Home"),)),
    ("AI employees", (("/employees", "All employees"), ("/hire", "Hire an employee"))),
    ("Results", (("/leads", "Leads"), ("/conversations", "Conversations"), ("/performance", "Performance"))),
    ("Workspace", (("/billing", "Numbers & credits"), ("/settings", "Settings"))),
)
# The sections not built yet, and the phase of the plan that builds each.
LATER = {
    "/employees": ("All employees", "Phase 3"),
    "/hire": ("Hire an employee", "Phase 3"),
    "/leads": ("Leads", "Phase 2"),
    "/conversations": ("Conversations", "Phase 2"),
    "/performance": ("Performance", "Phase 4"),
    "/billing": ("Numbers & credits", "Phase 5"),
    "/settings": ("Settings", "a later phase"),
}
SECURITY_HEADERS = {
    "Content-Security-Policy": ("default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
                                "font-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
    "X-Frame-Options": "DENY",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
}


def rupees(paise: int) -> str:
    """₹ with Indian digit grouping: 12345600 paise -> ₹1,23,456."""
    sign = "-" if paise < 0 else ""
    whole, part = divmod(abs(int(paise)), 100)
    digits = str(whole)
    if len(digits) > 3:
        head, tail = digits[:-3], digits[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        digits = ",".join(([head] if head else []) + groups) + "," + tail
    return f"{sign}₹{digits}" + (f".{part:02d}" if part else "")


def initials(name: str) -> str:
    words = [w for w in name.split() if w[:1].isalnum()]
    return ("".join(w[0] for w in words[:2]) or "?").upper()


def create_app(settings: DashboardSettings, *, db: Database | None = None, sender: OtpSender | None = None,
               google_exchange: google.TokenExchange | None = None) -> FastAPI:
    db = db or Database(settings.database_url)
    sender = sender or make_sender(settings)
    if settings.google_enabled and google_exchange is None:
        google_exchange = google.HttpTokenExchange(settings)
    prefix = "__Host-" if settings.cookie_secure else ""
    SESSION, CSRF, LOGIN = f"{prefix}cv_session", f"{prefix}cv_csrf", f"{prefix}cv_login"
    GOOGLE = f"{prefix}cv_google"  # the Google sign-in under way: state, nonce, PKCE verifier

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        await db.open()
        try:
            await auth.prune(db)
        except (psycopg.Error, PoolTimeout):
            log.warning("could not prune old sessions and codes: the database is not reachable yet")
        log.info("dashboard: %s, sign-in codes sent by %s, Google sign-in %s", settings.env, sender.name,
                 "on" if settings.google_enabled else "off")
        yield
        await db.close()

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")
    templates.env.filters["rupees"] = rupees
    templates.env.filters["pretty_phone"] = auth.pretty_phone
    templates.env.globals["google_enabled"] = settings.google_enabled

    @app.middleware("http")
    async def headers(request: Request, call_next):
        response = await call_next(request)
        for name, value in SECURITY_HEADERS.items():
            response.headers.setdefault(name, value)
        if not request.url.path.startswith("/static/"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.exception_handler(PoolTimeout)
    @app.exception_handler(psycopg.OperationalError)
    async def database_down(request: Request, exc: Exception) -> Response:
        log.error("database unavailable: %s", type(exc).__name__)
        return Response("The dashboard can't reach its database right now. Please try again in a minute.\n",
                        status_code=503, media_type="text/plain")

    # ------------------------------------------------------------------ helpers

    def cookie(response: Response, name: str, value: str, max_age: int | None, samesite: str = "lax") -> None:
        response.set_cookie(name, value, max_age=max_age, path="/", httponly=True,
                            secure=settings.cookie_secure, samesite=samesite)

    def csrf_token(request: Request) -> str:
        token = request.cookies.get(CSRF, "")
        if 20 <= len(token) <= 100:
            return token
        if not hasattr(request.state, "csrf"):  # one new token per request, set as a cookie by render()
            request.state.csrf = secrets.token_urlsafe(24)
        return request.state.csrf

    def render(request: Request, name: str, context: dict, status: int = 200) -> Response:
        token = csrf_token(request)
        response = templates.TemplateResponse(request, name, {**context, "csrf": token}, status_code=status)
        if request.cookies.get(CSRF) != token:
            cookie(response, CSRF, token, None, samesite="strict")
        return response

    async def form(request: Request) -> dict[str, str] | None:
        """The POSTed form, or None if it is too big or fails the CSRF and origin checks."""
        origin = request.headers.get("origin")
        if origin and origin != "null" and urlsplit(origin).netloc != request.headers.get("host"):
            return None
        body = await request.body()
        if len(body) > MAX_FORM_BYTES:
            return None
        fields = dict(parse_qsl(body.decode("utf-8", "replace"), keep_blank_values=True))
        expected = request.cookies.get(CSRF, "")
        if not expected or not hmac.compare_digest(fields.get("csrf", "").encode(), expected.encode()):
            return None
        return fields

    def drop_cookie(response: Response, name: str, samesite: str = "lax") -> None:
        response.delete_cookie(name, path="/", secure=settings.cookie_secure, httponly=True, samesite=samesite)

    def forbidden() -> Response:
        return Response("This form has expired. Go back, reload the page and try again.\n",
                        status_code=403, media_type="text/plain")

    def client_ip(request: Request) -> str | None:
        """The caller's address (Caddy's X-Forwarded-For, trusted by dashboard_app.py), if it is one."""
        try:
            return str(ipaddress.ip_address(request.client.host)) if request.client else None
        except ValueError:
            return None

    async def signed_in(request: Request) -> auth.Session | None:
        return await auth.load_session(db, request.cookies.get(SESSION))

    async def shell(request: Request, session: auth.Session, path: str) -> dict:
        """What every page inside the app needs: the workspace, its balance, the sidebar."""
        async with db.workspace(session.workspace_id, session.user_id) as q:
            workspace = await q.one("SELECT name, city, timezone FROM workspaces WHERE id = %(ws)s")
            balance = await q.one("SELECT coalesce(sum(amount_paise), 0) AS paise FROM credit_ledger "
                                  "WHERE workspace_id = %(ws)s")
        now = datetime.now(ZoneInfo(workspace["timezone"]))
        return {"session": session, "workspace": workspace, "initials": initials(workspace["name"]),
                "balance_paise": balance["paise"], "nav": NAV, "path": path,
                "today": f"{now:%A}, {now.day} {now:%B}"}

    async def page(request: Request, path: str, name: str, extra: dict | None = None) -> Response:
        session = await signed_in(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        if session.needs_mobile:
            return RedirectResponse("/welcome", status_code=303)
        if session.workspace_id is None:
            return RedirectResponse("/start", status_code=303)
        return render(request, name, {**await shell(request, session, path), **(extra or {})})

    # ------------------------------------------------------------------ health

    @app.get("/health")
    async def health() -> JSONResponse:
        ok = await db.ping()
        return JSONResponse({"ok": ok, "db": ok}, status_code=200 if ok else 503)

    # ------------------------------------------------------------------ sign-in

    @app.get("/login")
    async def login(request: Request) -> Response:
        if await signed_in(request):
            return RedirectResponse("/", status_code=303)
        return render(request, "login.html", {"step": "phone", "phone_input": ""})

    @app.post("/login/send")
    async def login_send(request: Request) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        phone = auth.normalize_phone(fields.get("phone", ""))
        if phone is None:
            return render(request, "login.html", {"step": "phone", "phone_input": fields.get("phone", "")[:20],
                                                  "error": "Enter a 10-digit Indian mobile number."}, 400)
        result = await auth.request_code(db, sender, settings.secret, phone, client_ip(request))
        if not result.ok and not result.wait_s:
            return render(request, "login.html", {"step": "phone", "phone_input": phone[3:],
                                                  "error": result.message}, 429)
        response = RedirectResponse("/login/code", status_code=303)
        cookie(response, LOGIN, phone, LOGIN_COOKIE_S, samesite="strict")
        return response

    @app.get("/login/code")
    async def login_code(request: Request) -> Response:
        phone = auth.normalize_phone(request.cookies.get(LOGIN, ""))
        if phone is None:
            return RedirectResponse("/login", status_code=303)
        return render(request, "login.html", {"step": "code", "phone": phone,
                                              "wait_s": await auth.seconds_until_resend(db, phone)})

    @app.post("/login/resend")
    async def login_resend(request: Request) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        phone = auth.normalize_phone(request.cookies.get(LOGIN, ""))
        if phone is None:
            return RedirectResponse("/login", status_code=303)
        result = await auth.request_code(db, sender, settings.secret, phone, client_ip(request))
        context = {"step": "code", "phone": phone, "wait_s": await auth.seconds_until_resend(db, phone)}
        if not result.ok:
            return render(request, "login.html", {**context, "error": result.message}, 429)
        return render(request, "login.html", {**context, "notice": "A new code is on its way."})

    @app.post("/login/verify")
    async def login_verify(request: Request) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        phone = auth.normalize_phone(request.cookies.get(LOGIN, ""))
        if phone is None:
            return RedirectResponse("/login", status_code=303)
        code = fields.get("code") or "".join(fields.get(f"d{i}", "") for i in range(1, auth.CODE_DIGITS + 1))
        result = await auth.verify_code(db, settings.secret, phone, code)
        if result.user_id is None:
            return render(request, "login.html", {"step": "code", "phone": phone, "error": result.message,
                                                  "wait_s": await auth.seconds_until_resend(db, phone)}, 400)
        return await signed_in_as(request, result.user_id)

    async def signed_in_as(request: Request, user_id) -> Response:
        token = await auth.create_session(db, user_id, client_ip(request), request.headers.get("user-agent", ""))
        response = RedirectResponse("/", status_code=303)
        cookie(response, SESSION, token, auth.SESSION_DAYS * 86400)
        drop_cookie(response, LOGIN, "strict")
        drop_cookie(response, GOOGLE)
        return response

    @app.get("/login/change")
    async def login_change() -> Response:
        response = RedirectResponse("/login", status_code=303)
        drop_cookie(response, LOGIN, "strict")
        return response

    # ------------------------------------------------------------------ sign-in with Google

    @app.get("/login/google")
    async def login_google(request: Request) -> Response:
        if not settings.google_enabled:
            return Response("Not found\n", status_code=404, media_type="text/plain")
        url, flow = google.start(settings)
        response = RedirectResponse(url, status_code=303)
        # Lax, not Strict: it must come back with Google's redirect to the callback.
        cookie(response, GOOGLE, flow, google.FLOW_TTL_S, samesite="lax")
        return response

    @app.get("/login/google/callback")
    async def login_google_callback(request: Request) -> Response:
        if not settings.google_enabled:
            return Response("Not found\n", status_code=404, media_type="text/plain")

        def failed(message: str) -> Response:
            response = render(request, "login.html", {"step": "phone", "phone_input": "", "error": message}, 400)
            drop_cookie(response, GOOGLE)
            return response

        params = request.query_params
        if params.get("error"):
            cancelled = params.get("error") == "access_denied"
            return failed("Signing in with Google was cancelled." if cancelled else google.FAILED)
        flow = google.read_flow(settings.secret, request.cookies.get(GOOGLE))
        if flow is None or not hmac.compare_digest(params.get("state", "").encode(), flow.state.encode()):
            return failed("That Google sign-in has expired or was started elsewhere. Please try again.")
        try:
            who = await google.finish(settings, google_exchange, flow, params.get("code", ""))
        except google.GoogleError as exc:
            return failed(str(exc))
        result = await auth.google_user(db, who)
        if result.user_id is None:
            return failed(result.message)
        return await signed_in_as(request, result.user_id)

    # ------------------------------------------------------------------ a mobile number, asked once

    @app.get("/welcome")
    async def welcome(request: Request) -> Response:
        session = await signed_in(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        if not session.needs_mobile:
            return RedirectResponse("/", status_code=303)
        return render(request, "welcome.html", {"session": session, "phone_input": ""})

    @app.post("/welcome")
    async def welcome_save(request: Request) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session = await signed_in(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        if not session.needs_mobile:
            return RedirectResponse("/", status_code=303)
        phone = auth.normalize_phone(fields.get("phone", ""))
        if phone is None:
            return render(request, "welcome.html", {"session": session, "phone_input": fields.get("phone", "")[:20],
                                                    "error": "Enter a 10-digit Indian mobile number."}, 400)
        await auth.save_contact_phone(db, session.user_id, phone)
        return RedirectResponse("/", status_code=303)

    @app.post("/logout")
    async def logout(request: Request) -> Response:
        if await form(request) is None:
            return forbidden()
        await auth.end_session(db, request.cookies.get(SESSION))
        response = RedirectResponse("/login", status_code=303)
        drop_cookie(response, SESSION)
        return response

    # ------------------------------------------------------------------ a new business

    async def start_page(request: Request) -> tuple[auth.Session | None, Response | None]:
        """The signed-in user who may make a workspace, or where they should be instead."""
        session = await signed_in(request)
        if session is None:
            return None, RedirectResponse("/login", status_code=303)
        if session.needs_mobile:
            return None, RedirectResponse("/welcome", status_code=303)
        if session.workspace_id is not None:
            return None, RedirectResponse("/", status_code=303)
        return session, None

    @app.get("/start")
    async def start(request: Request) -> Response:
        session, elsewhere = await start_page(request)
        if elsewhere:
            return elsewhere
        return render(request, "start.html", {"session": session, "name": "", "city": "", "errors": {}})

    @app.post("/start")
    async def start_save(request: Request) -> Response:
        fields = await form(request)
        if fields is None:
            return forbidden()
        session, elsewhere = await start_page(request)
        if elsewhere:
            return elsewhere
        result = await onboarding.create_workspace(db, session.user_id, fields.get("name", ""), fields.get("city", ""))
        if result.errors:
            return render(request, "start.html", {"session": session, "errors": result.errors,
                                                  "name": fields.get("name", "")[:100],
                                                  "city": fields.get("city", "")[:100]}, 400)
        return RedirectResponse("/", status_code=303)

    # ------------------------------------------------------------------ the app

    @app.get("/")
    async def home(request: Request) -> Response:
        return await page(request, "/", "home.html")

    def later(path: str, title: str, phase: str):
        async def view(request: Request) -> Response:
            return await page(request, path, "later.html", {"title": title, "phase": phase})
        view.__name__ = f"later_{path.strip('/')}"
        return view

    for path, (title, phase) in LATER.items():
        app.get(path)(later(path, title, phase))

    return app
