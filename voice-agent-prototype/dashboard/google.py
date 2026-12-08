"""Signing in with Google ("Continue with Google"): OpenID Connect's authorization-code flow,
run by this server, with PKCE. Scopes openid, email and profile only; Google charges nothing.

    url, flow_cookie = start(settings)                         # GET /login/google: off to Google
    flow = read_flow(settings.secret, flow_cookie)             # back at /login/google/callback
    who = await finish(settings, exchange, flow, code)         # Google's verified identity
    result = await auth.google_user(db, who)                   # the user it is here (auth.py)

No Google script runs on our pages, so the Content-Security-Policy stays 'self'. The browser
goes to Google and comes back to DASHBOARD_URL/login/google/callback with a one-time code. The
server swaps the code for an ID token, sending the client secret and the PKCE verifier.

The flow cookie lasts FLOW_TTL_S, is HttpOnly and SameSite=Lax, so it comes back with
Google's redirect. It holds the state, nonce and verifier, signed with CALLVILO_SECRET. A
callback whose state is not the one this browser started with is refused, so no one can
sign someone else in to the wrong account.

The ID token comes straight from Google's token endpoint over TLS, so its signature needs no
check (OpenID Connect Core 3.1.3.7; Google's guide says the same). Its issuer, audience,
expiry, nonce and email_verified are checked.

Tests use a fake exchange (no network); HttpTokenExchange takes an httpx transport for them.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from dataclasses import dataclass
from typing import Protocol
from urllib.parse import urlencode

import httpx

from dashboard.config import DashboardSettings

log = logging.getLogger(__name__)

AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
ISSUERS = ("https://accounts.google.com", "accounts.google.com")
SCOPES = "openid email profile"
FLOW_TTL_S = 600
CLOCK_SKEW_S = 120
MAX_FLOW_COOKIE = 600
MAX_CODE_CHARS = 2000

FAILED = "Signing in with Google didn't work. Please try again, or use your mobile number."
UNVERIFIED = ("Your Google account's email address isn't verified. Verify it with Google, "
              "or use your mobile number.")


class GoogleError(Exception):
    """Signing in with Google failed; the message is shown on the sign-in page."""


@dataclass(frozen=True)
class GoogleIdentity:
    sub: str
    email: str
    name: str
    first_name: str = ""  # given_name; it names the workspace made on the first sign-in


@dataclass(frozen=True)
class Flow:
    state: str
    nonce: str
    verifier: str


def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def code_challenge(verifier: str) -> str:
    """PKCE S256."""
    return _b64(hashlib.sha256(verifier.encode()).digest())


def _sign(secret: bytes, payload: str) -> str:
    return _b64(hmac.new(secret, b"google-flow:" + payload.encode(), hashlib.sha256).digest())


def start(settings: DashboardSettings, now: float | None = None) -> tuple[str, str]:
    """Google's sign-in URL, and the flow cookie's value."""
    state, nonce, verifier = secrets.token_urlsafe(24), secrets.token_urlsafe(24), secrets.token_urlsafe(48)
    issued = int(time.time() if now is None else now)
    payload = _b64(json.dumps({"s": state, "n": nonce, "v": verifier, "t": issued}, separators=(",", ":")).encode())
    query = urlencode({
        "client_id": settings.google_client_id,
        "redirect_uri": settings.google_redirect_uri,
        "response_type": "code",
        "scope": SCOPES,
        "state": state,
        "nonce": nonce,
        "code_challenge": code_challenge(verifier),
        "code_challenge_method": "S256",
        "prompt": "select_account",
    })
    return f"{AUTH_URL}?{query}", f"{payload}.{_sign(settings.secret, payload)}"


def read_flow(secret: bytes, cookie: str | None, now: float | None = None) -> Flow | None:
    """The flow this browser started, or None if there is none, it was altered or it is too old."""
    if not cookie or len(cookie) > MAX_FLOW_COOKIE or "." not in cookie:
        return None
    payload, signature = cookie.rsplit(".", 1)
    if not hmac.compare_digest(signature.encode(), _sign(secret, payload).encode()):
        return None
    try:
        data = json.loads(_unb64(payload))
        age = (time.time() if now is None else now) - int(data["t"])
        flow = Flow(str(data["s"]), str(data["n"]), str(data["v"]))
    except (ValueError, KeyError, TypeError):
        return None
    return flow if 0 <= age <= FLOW_TTL_S else None


class TokenExchange(Protocol):
    async def __call__(self, code: str, verifier: str) -> dict: ...


class HttpTokenExchange:
    """Swaps the one-time code for tokens at Google's token endpoint (free)."""

    def __init__(self, settings: DashboardSettings, transport: httpx.AsyncBaseTransport | None = None):
        self.settings = settings
        self.transport = transport

    async def __call__(self, code: str, verifier: str) -> dict:
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "code_verifier": verifier,
            "client_id": self.settings.google_client_id,
            "client_secret": self.settings.google_client_secret,
            "redirect_uri": self.settings.google_redirect_uri,
        }
        try:
            async with httpx.AsyncClient(timeout=10, transport=self.transport) as client:
                response = await client.post(TOKEN_URL, data=form, headers={"Accept": "application/json"})
        except httpx.HTTPError as exc:
            log.warning("google: token endpoint unreachable: %s", type(exc).__name__)
            raise GoogleError(FAILED) from None
        if response.status_code != 200:
            try:
                reason = str(response.json().get("error", ""))[:60]
            except ValueError:
                reason = ""
            log.warning("google: token endpoint said %s %s", response.status_code, reason)
            raise GoogleError(FAILED)
        try:
            tokens = response.json()
        except ValueError:
            raise GoogleError(FAILED) from None
        return tokens if isinstance(tokens, dict) else {}


def identity(id_token: str, *, client_id: str, nonce: str, now: float | None = None) -> GoogleIdentity:
    """Who the ID token says signed in, after checking it was meant for us, now, in this flow."""
    now = time.time() if now is None else now

    def refuse(reason: str, message: str = FAILED):
        log.warning("google: ID token refused: %s", reason)
        raise GoogleError(message)

    parts = id_token.split(".") if isinstance(id_token, str) else []
    if len(parts) != 3:
        refuse("not a JWT")
    try:
        claims = json.loads(_unb64(parts[1]))
    except ValueError:
        refuse("unreadable claims")
    if not isinstance(claims, dict):
        refuse("unreadable claims")
    if claims.get("iss") not in ISSUERS:
        refuse("issuer")
    audiences = claims.get("aud") if isinstance(claims.get("aud"), list) else [claims.get("aud")]
    if client_id not in audiences or (len(audiences) > 1 and claims.get("azp") != client_id):
        refuse("audience")
    try:
        expires, issued = float(claims["exp"]), float(claims.get("iat", now))
    except (KeyError, TypeError, ValueError):
        refuse("no expiry")
    if expires + CLOCK_SKEW_S < now or issued - CLOCK_SKEW_S > now:
        refuse("expired or not yet valid")
    if not hmac.compare_digest(str(claims.get("nonce", "")).encode(), nonce.encode()):
        refuse("nonce")
    sub = claims.get("sub")
    if not isinstance(sub, str) or not re.fullmatch(r"[0-9A-Za-z_-]{1,255}", sub):
        refuse("subject")
    email = claims.get("email")
    if not isinstance(email, str) or not re.fullmatch(r"[^@\s]+@[^@\s]+", email.strip()) or len(email) > 254:
        refuse("no email")
    if claims.get("email_verified") not in (True, "true"):
        refuse("email not verified", UNVERIFIED)
    name = claims.get("name") if isinstance(claims.get("name"), str) else ""
    first = claims.get("given_name") if isinstance(claims.get("given_name"), str) else ""
    return GoogleIdentity(sub=sub, email=email.strip(), name=name.strip()[:100],
                          first_name=(first.strip() or (name.split() or [""])[0])[:100])


async def finish(settings: DashboardSettings, exchange: TokenExchange, flow: Flow, code: str) -> GoogleIdentity:
    if not code or len(code) > MAX_CODE_CHARS:
        raise GoogleError(FAILED)
    tokens = await exchange(code, flow.verifier)
    id_token = tokens.get("id_token")
    if not isinstance(id_token, str):
        log.warning("google: no ID token in the token response")
        raise GoogleError(FAILED)
    return identity(id_token, client_id=settings.google_client_id, nonce=flow.nonce)
