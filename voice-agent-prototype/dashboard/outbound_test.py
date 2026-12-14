"""One real test callback, placed by hand: ./deploy.sh outbound-test runs it on the server with the
dashboard's settings. It reads two lines on stdin, our number to call from and the number to call (the
operator's own phone), and places one call through Vobiz exactly as the dialer would (dashboard/dialer.py),
without OUTBOUND or CREDITS being on:

    printf '+9180...\\n+9198...\\n' | python -m dashboard.outbound_test

place_test_call() (migrations/0028) makes the queue row, already 'calling'; Vobiz rings the number; when
it is answered the agent takes the call as a callback (voice_agent/outbound.py), and the hang-up
callback or the call's record closes the row. This follows the row for a few minutes and says what
happened.
"""

from __future__ import annotations

import asyncio
import sys
import time

from dashboard import dialer
from dashboard.auth import normalize_phone
from dashboard.config import ConfigError, load_dashboard_settings
from dashboard.db import Database
from dashboard.vobiz_api import E164_RE, Unclear, VobizError

FOLLOW_S = 6 * 60  # how long to follow the call after placing it
POLL_S = 2.0


def number(raw: str, *, ours: bool) -> str | None:
    """Our number as +E.164, or a typed Indian mobile."""
    raw = (raw or "").strip()
    if ours:
        return raw if E164_RE.fullmatch(raw) else None
    return normalize_phone(raw)


async def place(db: Database, calls, settings, from_e164: str, to_e164: str, say=print) -> str | None:
    """Places the call; returns its queue id, or None if it was not placed."""
    try:
        async with db.identity() as q:
            row = await q.one("SELECT place_test_call(%(f)s, %(t)s) AS id", f=from_e164, t=to_e164)
    except Exception as exc:  # noqa: BLE001 - the function says why
        say(f"  not placed: {str(exc).splitlines()[0][:200]}")
        return None
    oid = str(row["id"])
    body = dialer.request_body(
        from_e164=from_e164, to_e164=to_e164, answer_url=f"{settings.outbound_answer_url}?oc={oid}",
        hangup_url=f"{settings.dashboard_url.rstrip('/')}{dialer.HANGUP_PATH}/{oid}/{dialer.token(settings.secret, oid)}")
    try:
        request_uuid = await calls.make_call(body)
    except dialer.NotPlaced as exc:
        async with db.identity() as q:
            await q.one("SELECT outbound_not_placed(%(id)s, %(why)s, false) AS s", id=oid, why=f"Test: {exc}")
        say(f"  Vobiz did not place it: {exc}")
        return None
    except (Unclear, VobizError) as exc:
        say(f"  unclear whether Vobiz placed it ({exc}); the row is freed after 20 minutes. Queue id {oid[:8]}")
        return oid
    async with db.identity() as q:
        await q.one("SELECT outbound_placed(%(id)s, %(uuid)s) AS ok", id=oid, uuid=request_uuid)
    say(f"  placed: Vobiz request {request_uuid[:8]}, queue id {oid[:8]}. Your phone should ring now.")
    return oid


async def follow(db: Database, oid: str, *, seconds: float = FOLLOW_S, poll_s: float = POLL_S, say=print) -> tuple:
    """Says each change of the row (answered, closed) until it closes or `seconds` pass; returns its end."""
    seen = None
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        async with db.identity() as q:
            row = await q.one("SELECT status, answered_at IS NOT NULL AS answered, result FROM outbound_test_row(%(id)s) AS r",
                              id=oid)
        now = (row["status"], row["answered"], row["result"]) if row else None
        if now != seen:
            seen = now
            if now is None:
                say("  the row is gone")
                return seen
            status, answered, result = now
            say(f"  {status}{', answered' if answered else ''}{f': {result}' if result else ''}")
            if status not in ("queued", "calling"):
                return seen
        await asyncio.sleep(poll_s)
    say("  still not finished; see ./deploy.sh logs")
    return seen


async def main_async(lines: list[str]) -> int:
    try:
        settings = load_dashboard_settings()
    except ConfigError as exc:
        print(f"  the dashboard's settings are not usable: {exc}")
        return 1
    if not (settings.vobiz_auth_id and settings.vobiz_auth_token):
        print("  no Vobiz keys (./deploy.sh vobiz-key)")
        return 1
    if not settings.outbound_answer_url:
        print("  no OUTBOUND_ANSWER_URL (./deploy.sh outbound-url)")
        return 1
    from_e164 = number(lines[0] if lines else "", ours=True)
    to_e164 = number(lines[1] if len(lines) > 1 else "", ours=False)
    if from_e164 is None or to_e164 is None:
        print("  give our number as +91..., then a 10-digit Indian mobile to call")
        return 1
    db = Database(settings.database_url)
    await db.open()
    try:
        calls = dialer.LiveCalls(settings.vobiz_auth_id, settings.vobiz_auth_token)
        oid = await place(db, calls, settings, from_e164, to_e164)
        if oid is None:
            return 1
        await follow(db, oid)
    finally:
        await db.close()
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main_async(sys.stdin.read().splitlines())))
