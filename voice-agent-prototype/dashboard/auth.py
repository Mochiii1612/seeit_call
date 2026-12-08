"""Signing in with a phone number and a 6-digit code, or with Google, and the sessions that follow.

    result = await request_code(db, sender, secret, "+919800000000", ip)   # sends a code
    result = await verify_code(db, secret, "+919800000000", "123456")      # -> the user's id
    token = await create_session(db, result.user_id, ip, user_agent)       # the cookie's value
    session = await load_session(db, token)                                # on every request

Codes: 6 random digits, valid CODE_TTL_S, MAX_ATTEMPTS tries each, a new one at most every
RESEND_AFTER_S, and at most SENDS_PER_PHONE_HOUR per number and SENDS_PER_IP_HOUR per
address an hour. Only an HMAC of phone and code is stored (CALLVILO_SECRET is the key), so
the table cannot be read back into codes. A new code cancels the earlier ones.

Sessions: the cookie holds a random token; the database keeps its SHA-256 only. They last
SESSION_DAYS from the last visit. A user's workspace is checked against their memberships on
every request, so a removed member loses access at once.

Verifying a code makes the user if the number is new: that is sign-up. A user who belongs to
no workspace yet sees a page saying so; making a workspace on sign-up is not built yet.

Google (google.py checks the token; google_user() here finds the user): a Google account is
the user already linked to it; else, once, the user with the same verified email (an admin
set it, seed --owner-email); else a new user. A user with no verified phone is asked once for
a mobile number (save_contact_phone). It is NOT verified, so it never signs in or links to
anything: phone codes sign in to users.phone only.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
import uuid
from dataclasses import dataclass, field

from dashboard.db import Database, Identity
from dashboard.google import GoogleIdentity
from dashboard.otp import OtpSender, SenderUnavailable
from dashboard.phones import normalize_phone, pretty_phone  # noqa: F401 (used as auth.*)

CODE_DIGITS = 6
CODE_TTL_S = 300
RESEND_AFTER_S = 30
MAX_ATTEMPTS = 5
SENDS_PER_PHONE_HOUR = 5
SENDS_PER_IP_HOUR = 20
SESSION_DAYS = 30
SEEN_EVERY_S = 3600  # how often a session's last visit is written
MAX_TOKEN_CHARS = 100


# ------------------------------------------------------------------ codes


def code_hash(secret: bytes, phone: str, code: str) -> bytes:
    return hmac.new(secret, f"{phone}:{code}".encode(), hashlib.sha256).digest()


@dataclass
class SendResult:
    ok: bool
    message: str = ""
    wait_s: int = 0  # how long until another code may be sent


@dataclass
class VerifyResult:
    user_id: uuid.UUID | None
    message: str = ""


async def _lock_phone(q: Identity, phone: str) -> None:
    """One sign-in step per number at a time, so two requests cannot both pass a limit."""
    await q.execute("SELECT pg_advisory_xact_lock(hashtext(%(phone)s))", phone=phone)


async def seconds_until_resend(db: Database, phone: str) -> int:
    async with db.identity() as q:
        row = await q.one("SELECT extract(epoch FROM now() - created_at) AS age FROM otp_challenges "
                          "WHERE phone = %(phone)s ORDER BY created_at DESC LIMIT 1", phone=phone)
    return 0 if row is None else max(0, RESEND_AFTER_S - int(row["age"]))


async def request_code(db: Database, sender: OtpSender, secret: bytes, phone: str, ip: str | None) -> SendResult:
    code = f"{secrets.randbelow(10 ** CODE_DIGITS):0{CODE_DIGITS}d}"
    async with db.identity() as q:
        await _lock_phone(q, phone)
        recent = await q.one(
            "SELECT count(*) FILTER (WHERE phone = %(phone)s) AS by_phone,"
            "       count(*) FILTER (WHERE ip = %(ip)s) AS by_ip,"
            "       extract(epoch FROM now() - max(created_at) FILTER (WHERE phone = %(phone)s)) AS age"
            "  FROM otp_challenges WHERE created_at > now() - interval '1 hour'"
            "   AND (phone = %(phone)s OR ip = %(ip)s)", phone=phone, ip=ip)
        if recent["age"] is not None and recent["age"] < RESEND_AFTER_S:
            wait = RESEND_AFTER_S - int(recent["age"])
            return SendResult(False, f"Please wait {wait} seconds before asking for another code.", wait)
        if recent["by_phone"] >= SENDS_PER_PHONE_HOUR or (ip and recent["by_ip"] >= SENDS_PER_IP_HOUR):
            return SendResult(False, "Too many codes asked for. Please try again in an hour.")
        await q.execute("UPDATE otp_challenges SET consumed_at = now() WHERE phone = %(phone)s AND consumed_at IS NULL",
                        phone=phone)
        row = await q.one("INSERT INTO otp_challenges (phone, code_hash, ip, expires_at) "
                          "VALUES (%(phone)s, %(hash)s, %(ip)s, now() + make_interval(secs => %(ttl)s)) RETURNING id",
                          phone=phone, hash=code_hash(secret, phone, code), ip=ip, ttl=CODE_TTL_S)
    # Sent after the commit: a provider that fails still counts towards the limits, so retrying
    # cannot hammer it. The failed code is cancelled.
    try:
        await sender.send(phone, code)
    except SenderUnavailable as exc:
        async with db.identity() as q:
            await q.execute("UPDATE otp_challenges SET consumed_at = now() WHERE id = %(id)s", id=row["id"])
        return SendResult(False, str(exc))
    return SendResult(True, wait_s=RESEND_AFTER_S)


async def verify_code(db: Database, secret: bytes, phone: str, code: str) -> VerifyResult:
    code = re.sub(r"\s", "", code or "")
    if not re.fullmatch(rf"[0-9]{{{CODE_DIGITS}}}", code):
        return VerifyResult(None, f"Enter the {CODE_DIGITS}-digit code.")
    async with db.identity() as q:
        await _lock_phone(q, phone)
        ch = await q.one("SELECT id, code_hash, attempts, expires_at > now() AS live FROM otp_challenges "
                         "WHERE phone = %(phone)s AND consumed_at IS NULL ORDER BY created_at DESC LIMIT 1",
                         phone=phone)
        if ch is None or not ch["live"]:
            return VerifyResult(None, "That code has expired. Ask for a new one.")
        if ch["attempts"] >= MAX_ATTEMPTS:
            return VerifyResult(None, "Too many wrong tries. Ask for a new code.")
        if not hmac.compare_digest(bytes(ch["code_hash"]), code_hash(secret, phone, code)):
            tries = (await q.one("UPDATE otp_challenges SET attempts = attempts + 1 WHERE id = %(id)s "
                                 "RETURNING attempts", id=ch["id"]))["attempts"]
            left = MAX_ATTEMPTS - tries
            if left <= 0:
                await q.execute("UPDATE otp_challenges SET consumed_at = now() WHERE id = %(id)s", id=ch["id"])
                return VerifyResult(None, "Too many wrong tries. Ask for a new code.")
            return VerifyResult(None, f"That code isn't right. {left} {'try' if left == 1 else 'tries'} left.")
        await q.execute("UPDATE otp_challenges SET consumed_at = now() WHERE id = %(id)s", id=ch["id"])
        user = await q.one("INSERT INTO users (phone, last_login_at) VALUES (%(phone)s, now()) "
                           "ON CONFLICT (phone) DO UPDATE SET last_login_at = now() RETURNING id", phone=phone)
    return VerifyResult(user["id"])


# ------------------------------------------------------------------ Google

LINKED_ELSEWHERE = ("That email address is already linked to a different Google account. "
                    "Sign in with that account, or use your mobile number.")


async def google_user(db: Database, who: GoogleIdentity) -> VerifyResult:
    """The user a verified Google identity signs in as: linked, linked now by email, or new."""
    async with db.identity() as q:
        # One sign-in per address at a time, so two tabs cannot both make the user.
        await q.execute("SELECT pg_advisory_xact_lock(hashtext(%(key)s))", key="google:" + who.email.lower())
        user = await q.one("SELECT id FROM users WHERE google_sub = %(sub)s", sub=who.sub)
        if user is None:
            same_email = await q.one("SELECT id, google_sub FROM users WHERE lower(email) = lower(%(email)s)",
                                     email=who.email)
            if same_email is not None and same_email["google_sub"] is not None:
                return VerifyResult(None, LINKED_ELSEWHERE)  # never re-pointed: no takeover
            if same_email is not None:
                user = await q.one("UPDATE users SET google_sub = %(sub)s WHERE id = %(id)s RETURNING id",
                                   sub=who.sub, id=same_email["id"])
            else:
                user = await q.one("INSERT INTO users (email, google_sub, name) VALUES (%(email)s, %(sub)s, %(name)s) "
                                   "RETURNING id", email=who.email, sub=who.sub, name=who.name)
        await q.execute("UPDATE users SET last_login_at = now(), "
                        "name = CASE WHEN name = '' THEN %(name)s ELSE name END WHERE id = %(id)s",
                        name=who.name, id=user["id"])
    return VerifyResult(user["id"])


async def save_contact_phone(db: Database, user_id: uuid.UUID, phone: str) -> None:
    """The mobile number asked for once after a Google sign-up. Not verified; set once only."""
    async with db.identity(user_id) as q:
        await q.execute("UPDATE users SET contact_phone = %(phone)s "
                        "WHERE id = %(user)s AND phone IS NULL AND contact_phone IS NULL", phone=phone, user=user_id)


# ------------------------------------------------------------------ sessions


def token_hash(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


@dataclass
class Session:
    id: uuid.UUID
    user_id: uuid.UUID
    phone: str | None  # verified (signed in with a code); None for a Google-only user
    name: str
    workspace_id: uuid.UUID | None  # None: the user belongs to no workspace
    role: str | None
    workspaces: list[dict] = field(default_factory=list)  # [{"workspace_id", "role"}]
    email: str | None = None
    contact_phone: str | None = None  # asked for once after a Google sign-up; not verified

    def can(self, *roles: str) -> bool:
        return self.role in roles

    @property
    def needs_mobile(self) -> bool:
        """Signed up with Google and not yet asked for a mobile number."""
        return self.phone is None and self.contact_phone is None

    @property
    def who(self) -> str:
        """How the signed-in person is shown: their verified number, else their email."""
        return pretty_phone(self.phone) if self.phone else (self.email or "")


async def create_session(db: Database, user_id: uuid.UUID, ip: str | None, user_agent: str) -> str:
    token = secrets.token_urlsafe(32)
    async with db.identity(user_id) as q:
        first = await q.one("SELECT workspace_id FROM memberships WHERE user_id = %(user)s "
                            "ORDER BY created_at LIMIT 1", user=user_id)
        await q.execute("INSERT INTO sessions (token_hash, user_id, workspace_id, expires_at, ip, user_agent) "
                        "VALUES (%(hash)s, %(user)s, %(ws)s, now() + make_interval(days => %(days)s), %(ip)s, %(ua)s)",
                        hash=token_hash(token), user=user_id, ws=first["workspace_id"] if first else None,
                        days=SESSION_DAYS, ip=ip, ua=(user_agent or "")[:300])
    return token


async def load_session(db: Database, token: str | None) -> Session | None:
    if not token or len(token) > MAX_TOKEN_CHARS:
        return None
    async with db.identity() as q:
        row = await q.one(
            "SELECT s.id, s.user_id, s.workspace_id, u.phone, u.name, u.email, u.contact_phone,"
            "       s.last_seen_at < now() - make_interval(secs => %(every)s) AS stale"
            "  FROM sessions s JOIN users u ON u.id = s.user_id"
            " WHERE s.token_hash = %(hash)s AND s.expires_at > now()", hash=token_hash(token), every=SEEN_EVERY_S)
        if row is None:
            return None
        if row["stale"]:
            await q.execute("UPDATE sessions SET last_seen_at = now(), "
                            "expires_at = now() + make_interval(days => %(days)s) WHERE id = %(id)s",
                            days=SESSION_DAYS, id=row["id"])
    async with db.identity(row["user_id"]) as q:
        memberships = await q.all("SELECT workspace_id, role FROM memberships WHERE user_id = %(user)s "
                                  "ORDER BY created_at", user=row["user_id"])
        current = next((m for m in memberships if m["workspace_id"] == row["workspace_id"]),
                       memberships[0] if memberships else None)
        workspace_id = current["workspace_id"] if current else None
        if workspace_id != row["workspace_id"]:
            await q.execute("UPDATE sessions SET workspace_id = %(ws)s WHERE id = %(id)s", ws=workspace_id, id=row["id"])
    return Session(id=row["id"], user_id=row["user_id"], phone=row["phone"], name=row["name"],
                   workspace_id=workspace_id, role=current["role"] if current else None, workspaces=memberships,
                   email=row["email"], contact_phone=row["contact_phone"])


async def end_session(db: Database, token: str | None) -> None:
    if token and len(token) <= MAX_TOKEN_CHARS:
        async with db.identity() as q:
            await q.execute("DELETE FROM sessions WHERE token_hash = %(hash)s", hash=token_hash(token))


async def prune(db: Database) -> None:
    """Expired sessions, and codes more than a day old (the hourly limits need only an hour)."""
    async with db.identity() as q:
        await q.execute("DELETE FROM sessions WHERE expires_at < now()")
        await q.execute("DELETE FROM otp_challenges WHERE created_at < now() - interval '1 day'")
