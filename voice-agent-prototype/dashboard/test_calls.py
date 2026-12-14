"""Browser test calls (hire flow v2, part 7c; TEST_CALLS): an owner or a manager talks to an
employee from its page, before it goes live or before its changes are published.

start() freezes the employee's draft as a version would be (employees._composed: its settings,
prompt and enabled facts, with its greeting clip recorded first if it is new) into test_calls,
with the SHA-256 of a one-use token that lasts a minute. The page opens the agent's
/test-call/ws with the token (voice_agent/test_calls.py), which claims it and runs the call.

Free to the business: up to TEST_SECONDS_A_DAY of test calls a day per workspace (India days),
at most TEST_SECONDS_A_CALL each, one at a time. Only recording a new greeting counts as an AI
action, as when publishing. Test calls are kept 7 days (prune_test_calls, migrations/0021) and
never appear in Conversations, Leads or Performance.
"""

from __future__ import annotations

import hashlib
import json
import secrets
from dataclasses import dataclass

from dashboard import employees
from dashboard.auth import Session
from dashboard.clips import ClipError, Recorder
from dashboard.db import Database
from dashboard.usage import DAY_TZ, LimitReached, Meter

TEST_SECONDS_A_CALL = 180
TEST_SECONDS_A_DAY = 600
MIN_SECONDS = 20  # less left today than this: no call is started
TOKEN_LIFE_S = 60  # the page opens the socket at once; a token unused this long is dead
STALE_S = 60  # a call claimed and never ended (the agent restarted) stops blocking the next this long after its limit
SHOWN = 5  # test calls listed on the employee page
PATH = "/test-call/ws"  # the agent's socket on the dashboard's address (deploy/Caddyfile; voice_agent/test_calls.PATH)

# What today's test calls have used: an ended call its seconds; one still running (or that never
# reported its end) its whole limit; one whose token is still waiting its whole limit too.
USED_TODAY = """
SELECT coalesce(sum(CASE WHEN ended_at IS NOT NULL THEN seconds
                         WHEN claimed_at IS NOT NULL OR expires_at > now() THEN max_seconds
                         ELSE 0 END), 0)::integer AS used,
       bool_or(ended_at IS NULL AND (
           (claimed_at IS NULL AND expires_at > now())
           OR (claimed_at IS NOT NULL AND claimed_at > now() - make_interval(secs => max_seconds + %(stale)s))
       )) AS busy
FROM test_calls
WHERE workspace_id = %(ws)s AND created_at >= date_trunc('day', now() AT TIME ZONE %(tz)s) AT TIME ZONE %(tz)s
"""


@dataclass(frozen=True)
class Started:
    id: str
    token: str
    max_seconds: int


def token_hash(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


def minutes_text(seconds: int) -> str:
    """'3 minutes', '1 minute 30 seconds', '40 seconds'."""
    minutes, rest = divmod(max(0, int(seconds)), 60)
    parts = ([f"{minutes} minute{'s' if minutes != 1 else ''}"] if minutes else []) + \
            ([f"{rest} second{'s' if rest != 1 else ''}"] if rest or not minutes else [])
    return " ".join(parts)


async def left_today(db: Database, session: Session) -> int:
    async with db.workspace(session.workspace_id, session.user_id) as q:
        row = await q.one(USED_TODAY, tz=DAY_TZ, stale=STALE_S)
    return max(0, TEST_SECONDS_A_DAY - row["used"])


async def start(db: Database, session: Session, employee_id: str, *, recorder: Recorder,
                meter: Meter | None = None, campaign: dict | None = None, campaign_id=None,
                longest: int = TEST_SECONDS_A_CALL) -> Started:
    """A test call of the employee as it is now, ready for the agent. Refused, saying why: not
    an editor, not ready, one already running, nothing left today, or its greeting can't be had.
    With `campaign` ({"kind", "script", "contact"}: dashboard/campaign_scripts.py), a practice call
    of that campaign, at most `longest` seconds."""
    eid = employees._editable(session, employee_id)
    if recorder.mode == "off":
        raise employees.Refused("Test calls are off here: greetings aren't recorded (GREETING_CLIPS).")
    try:
        async with db.workspace(session.workspace_id, session.user_id) as q:
            _, version, _ = await employees._composed(q, eid)
    except employees.Refused as exc:  # compose's "Before it can go live, it needs ...": the same for a test
        raise employees.Refused(str(exc).replace("Before it can go live,", "Before a test call,")) from None
    try:  # outside the transaction, as publishing does: it can take a few seconds
        clip = await recorder.clip_for(eid, version["settings"], meter)
    except (LimitReached, ClipError) as exc:
        raise employees.Refused(str(exc)) from None
    token = secrets.token_urlsafe(32)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        # One start at a time per workspace, so two tabs can't both take today's last minutes.
        await q.execute("SELECT pg_advisory_xact_lock(hashtext('test_calls:' || %(ws)s::text))")
        _, version, facts = await employees._composed(q, eid)
        used = await q.one(USED_TODAY, tz=DAY_TZ, stale=STALE_S)
        if used["busy"]:
            raise employees.Refused("A test call is already running in this workspace. End it first, or try again"
                                    " in a minute.")
        left = TEST_SECONDS_A_DAY - used["used"]
        if left < MIN_SECONDS:
            raise employees.Refused(f"Today's {TEST_SECONDS_A_DAY // 60} minutes of test calls are used up. They"
                                    " start again at midnight.")
        seconds = min(TEST_SECONDS_A_CALL, longest, left)
        row = await q.one("INSERT INTO test_calls (workspace_id, employee_id, started_by, token_hash, expires_at,"
                          " max_seconds, settings, system_prompt, fact_ids, greeting_clip, campaign, campaign_id)"
                          " VALUES (%(ws)s, %(id)s, %(user)s, %(hash)s, now() + make_interval(secs => %(life)s),"
                          " %(seconds)s, %(settings)s, %(prompt)s, %(facts)s, %(clip)s, %(campaign)s::jsonb,"
                          " %(campaign_id)s) RETURNING id",
                          id=eid, user=session.user_id, hash=token_hash(token), life=TOKEN_LIFE_S, seconds=seconds,
                          settings=json.dumps(version["settings"]), prompt=version["prompt"],
                          facts=[f["id"] for f in facts], clip=clip,
                          campaign=json.dumps(campaign, ensure_ascii=False) if campaign is not None else None,
                          campaign_id=campaign_id)
    return Started(str(row["id"]), token, seconds)


async def recent(db: Database, session: Session, employee_id: str) -> list[dict]:
    """The employee's latest test calls that were answered, newest first, with what was said."""
    eid = employees._uuid(employee_id)
    if eid is None:
        return []
    async with db.workspace(session.workspace_id, session.user_id) as q:
        rows = await q.all("SELECT id, created_at, claimed_at, ended_at, seconds, end_reason, transcript"
                           " FROM test_calls WHERE workspace_id = %(ws)s AND employee_id = %(id)s"
                           " AND claimed_at IS NOT NULL ORDER BY created_at DESC LIMIT %(n)s", id=eid, n=SHOWN)
    return [shown(r) for r in rows]


async def one(db: Database, session: Session, employee_id: str, call_id: str) -> dict | None:
    eid, cid = employees._uuid(employee_id), employees._uuid(call_id)
    if eid is None or cid is None:
        return None
    async with db.workspace(session.workspace_id, session.user_id) as q:
        row = await q.one("SELECT id, created_at, claimed_at, ended_at, seconds, end_reason, transcript"
                          " FROM test_calls WHERE workspace_id = %(ws)s AND employee_id = %(id)s AND id = %(call)s",
                          id=eid, call=cid)
    return shown(row) if row else None


async def of_campaign(db: Database, session: Session, campaign_id) -> list[dict]:
    """A campaign's latest practice calls that were answered, newest first, with what was said."""
    async with db.workspace(session.workspace_id, session.user_id) as q:
        rows = await q.all("SELECT id, created_at, claimed_at, ended_at, seconds, end_reason, transcript"
                           " FROM test_calls WHERE workspace_id = %(ws)s AND campaign_id = %(id)s"
                           " AND claimed_at IS NOT NULL ORDER BY created_at DESC LIMIT %(n)s", id=campaign_id, n=SHOWN)
    return [shown(r) for r in rows]


def shown(row: dict) -> dict:
    said = row["transcript"] if isinstance(row["transcript"], dict) else {}
    turns = [t for t in said.get("turns") or [] if isinstance(t, dict)]
    return {"id": str(row["id"]), "at": row["created_at"], "ended": row["ended_at"] is not None,
            "seconds": row["seconds"], "length": minutes_text(row["seconds"] or 0) if row["ended_at"] else "",
            "turns": turns, "noted": [n for n in said.get("noted") or [] if isinstance(n, dict)]}


