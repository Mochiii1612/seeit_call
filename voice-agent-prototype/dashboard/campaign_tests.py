"""Test calls from a campaign's page: real calls to the first few people on its list, with its script.

    error, n = await campaign_tests.start(db, session, campaign_id, placer, now, tz, ip)
    rows = await campaign_tests.of_campaign(db, session, campaign_id)     # the page's Test calls card

For trying a script on a handful of people who agreed to it (the owner's own testers), before a
campaign is started: the dashboard places the calls itself, one at a time, without the dialer
(OUTBOUND) and without charges (CREDITS), the way ./deploy.sh outbound-test does
(dashboard/outbound_test.py). Each is an ordinary campaign call to the agent (voice_agent/outbound.py:
the campaign's script, the contact's row, a booking if its goal is one), and its record closes its
row as any call's does. Only for workspaces we switch on (workspaces.campaign_tests,
./deploy.sh campaign-tests), because the calls cost us and nobody is charged for them.

Each run calls the first MAX_CONTACTS people who may be called from the ordinary number (not those
who need a 140 number, nor promotional campaigns), between 9 AM and 8:30 PM in the business's time
zone, one try each. place_campaign_test() (migrations/0035) refuses the rest: the do-not-call list,
an employee not live, a call already being made, 20 test calls a day. A run follows each call until
its row closes (the hang-up callback, or the agent's record) or FOLLOW_S passes, then places the next.
A restart of the dashboard ends a run; the calls not yet placed simply aren't.
"""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from dashboard import activity, calls_out, campaigns, dialer
from dashboard.auth import Session
from dashboard.db import Database
from dashboard.leads import mask
from dashboard.vobiz_api import Unclear, VobizError

log = logging.getLogger(__name__)
MAX_CONTACTS = 5
FOLLOW_S = 15 * 60  # the longest a test call is followed: ringing, then the longest script (10 min) and more
POLL_S = 2.0
GAP_S = 5.0  # between one call ending and the next being placed
STATES = {"calling": "Ringing or talking", "done": "Reached", "gave_up": "Not answered", "cancelled": "Not placed",
          "queued": "Not placed"}


@dataclass
class Placer:
    """What places a test call: Vobiz (LiveCalls) or, on a laptop, a mock that dials nobody; the
    answer and hang-up URLs; and our Vobiz wallet's guard (None: not checked here)."""

    calls: object
    answer_url: str
    dashboard_url: str
    secret: str
    guard: object | None = None


_running: dict[str, asyncio.Task] = {}  # workspace id -> its run, one at a time


async def enabled(q) -> bool:
    row = await q.one("SELECT campaign_tests FROM workspaces WHERE id = %(ws)s")
    return bool(row and row["campaign_tests"])


def running(workspace_id) -> bool:
    task = _running.get(str(workspace_id))
    return task is not None and not task.done()


async def start(db: Database, session: Session, campaign_id: str, placer: Placer | None, now: datetime,
                tz: ZoneInfo, ip: str | None) -> tuple[str, int]:
    """Starts a run of test calls: ("", how many will be called), else (why not, 0)."""
    if not campaigns.can_edit(session):
        return "Only the workspace's owner or a manager can make test calls.", 0
    cid = campaigns._id(campaign_id)
    if cid is None:
        return "That campaign doesn't exist.", 0
    if placer is None:
        return "Test calls can't be placed from here yet.", 0
    local = now.astimezone(tz).time()
    if not calls_out.EARLIEST <= local <= calls_out.LATEST:
        return (f"Test calls go out between {calls_out.clock(calls_out.EARLIEST)} and "
                f"{calls_out.clock(calls_out.LATEST)}, your time."), 0
    if running(session.workspace_id):
        return "Test calls are already being made. Wait for them to finish.", 0
    async with db.workspace(session.workspace_id, session.user_id) as q:
        if not await enabled(q):
            return "Test calls aren't switched on for this workspace.", 0
        campaign = await q.one("SELECT * FROM campaigns WHERE workspace_id = %(ws)s AND id = %(id)s", id=cid)
        if campaign is None:
            return "That campaign doesn't exist.", 0
        if campaign["kind"] in campaigns.PROMOTIONAL:
            return "Sales, win-back and offer calls need a 140-series number, which isn't available yet.", 0
        if not campaign["script"]:
            return "Read the script through and save it before test calls.", 0
        contacts = await q.all("SELECT id, name, related_on FROM campaign_contacts WHERE workspace_id = %(ws)s"
                               " AND campaign_id = %(id)s AND skipped = '' ORDER BY row_n", id=cid)
        today = now.astimezone(tz).date()
        chosen = [c for c in contacts
                  if not campaigns.needs_140(campaign["kind"], campaign["list_source"], c["related_on"], today)]
        chosen = chosen[:MAX_CONTACTS]
        if not chosen:
            return "No one on the list can be called from your number. Upload a list first.", 0
        await activity.add(q, session, "campaign.tested", target=campaign["name"], after=f"{len(chosen)} to call",
                           ip=ip)
    if placer.guard is not None and (why := await placer.guard.blocked()):
        log.warning("campaign tests: held: %s", why)
        return "Our phone account can't place calls just now. We've been told; try again later.", 0
    task = asyncio.create_task(run(db, session.workspace_id, cid, [c["id"] for c in chosen], placer))
    _running[str(session.workspace_id)] = task
    return "", len(chosen)


async def run(db: Database, workspace_id, campaign_id, contact_ids: list, placer: Placer) -> list[str]:
    """Places each call and follows it to its end, one at a time; what became of each (for the log)."""
    out = []
    try:
        for n, contact in enumerate(contact_ids):
            if n:
                await asyncio.sleep(GAP_S)
            oid = await place(db, workspace_id, campaign_id, contact, placer)
            if oid is None:
                out.append("not placed")
                continue
            out.append(await follow(db, oid))
    except asyncio.CancelledError:
        raise
    except Exception as exc:  # noqa: BLE001 - a run ends; the next one starts afresh
        log.warning("campaign tests: run ended: %s: %s", type(exc).__name__, str(exc)[:200])
    log.info("campaign tests %s: %s", str(campaign_id)[:8], ", ".join(out))
    return out


async def place(db: Database, workspace_id, campaign_id, contact_id, placer: Placer) -> str | None:
    """One call: its row (place_campaign_test), then Vobiz. The row's id, or None if not placed."""
    try:
        async with db.workspace(workspace_id, None) as q:
            row = await q.one("SELECT * FROM place_campaign_test(%(ws)s, %(id)s, %(k)s)", id=campaign_id, k=contact_id)
    except Exception as exc:  # noqa: BLE001 - the function says why
        log.info("campaign tests: not placed: %s", str(exc).splitlines()[0][:200])
        return None
    oid = str(row["id"])
    body = dialer.request_body(
        from_e164=row["from_number"], to_e164=row["to_number"], answer_url=f"{placer.answer_url}?oc={oid}",
        hangup_url=f"{placer.dashboard_url.rstrip('/')}{dialer.HANGUP_PATH}/{oid}/{dialer.token(placer.secret, oid)}")
    try:
        request_uuid = await placer.calls.make_call(body)
    except dialer.NotPlaced as exc:
        async with db.identity() as q:
            await q.one("SELECT outbound_not_placed(%(id)s, %(why)s, false) AS s", id=oid, why=f"Test: {exc}")
        return None
    except (Unclear, VobizError) as exc:  # it may have gone out: followed, never placed twice
        log.warning("campaign tests %s: unclear whether placed: %s", oid[:8], exc)
        return oid
    async with db.identity() as q:
        await q.one("SELECT outbound_placed(%(id)s, %(uuid)s) AS ok", id=oid, uuid=request_uuid)
    if getattr(placer.calls, "mode", "") == "mock":  # a laptop: nobody was dialled, so nobody answers
        async with db.identity() as q:
            await q.one("SELECT outbound_hangup(%(id)s) AS s", id=oid)
    return oid


async def follow(db: Database, oid: str, seconds: float = FOLLOW_S) -> str:
    """Waits for the row to close; its status (or "still open")."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        async with db.identity() as q:
            row = await q.one("SELECT status FROM outbound_test_row(%(id)s) AS r", id=oid)
        if row is None or row["status"] not in ("queued", "calling"):
            return row["status"] if row else "gone"
        await asyncio.sleep(POLL_S)
    return "still open"


async def view(db: Database, session: Session, campaign_id) -> dict | None:
    """The page's Test calls card: None unless the workspace is switched on."""
    async with db.workspace(session.workspace_id, session.user_id) as q:
        if not await enabled(q):
            return None
    rows = await of_campaign(db, session, campaign_id)
    return {"rows": rows, "running": running(session.workspace_id) or any(r["status"] == "calling" for r in rows),
            "max": MAX_CONTACTS}


async def of_campaign(db: Database, session: Session, campaign_id) -> list[dict]:
    """A campaign's test calls, newest first: who, what became of it, and its conversation."""
    async with db.workspace(session.workspace_id, session.user_id) as q:
        rows = await q.all(
            "SELECT o.id, o.to_number, o.status, o.answered_at, o.result, o.result_call_id, o.created_at,"
            " k.name, l.outcome, l.fields FROM outbound_calls o"
            " LEFT JOIN campaign_contacts k ON k.id = o.contact_id"
            " LEFT JOIN leads l ON l.workspace_id = o.workspace_id AND l.call_id = o.result_call_id"
            " WHERE o.workspace_id = %(ws)s AND o.campaign_id = %(id)s AND o.consent_said LIKE 'Test call%%'"
            " ORDER BY o.created_at DESC LIMIT 20", id=campaign_id)
    for r in rows:
        r["shown"] = mask(r["to_number"])
        r["state"] = "Talking" if r["status"] == "calling" and r["answered_at"] else STATES.get(r["status"], r["status"])
    return rows


# ------------------------------------------------------------------ ./deploy.sh campaign-tests on|off

def switch(admin_url: str, email: str, workspace_ref: str, on: bool) -> str:
    """Turns a workspace's test calls on or off (as a superuser: the dashboard's own code never can);
    logged in its activity. Returns the workspace's name. Raises add_credits.Refused."""
    import psycopg
    from psycopg.rows import dict_row

    from dashboard.add_credits import owned, pick
    with psycopg.connect(admin_url, row_factory=dict_row) as conn:
        workspace = pick(owned(conn, email), workspace_ref)
        conn.execute("SELECT set_config('app.workspace_id', %s, true)", (str(workspace["id"]),))
        conn.execute("UPDATE workspaces SET campaign_tests = %s WHERE id = %s", (on, workspace["id"]))
        conn.execute("INSERT INTO activity_log (workspace_id, actor, action, target, after)"
                     " VALUES (%s, 'Callvilo', 'campaign.tests', 'Test calls', %s)",
                     (workspace["id"], "on" if on else "off"))
    return workspace["name"]


def main() -> int:
    """Reads the owner's email, the workspace (its name, or "-" if they own one) and on/off on stdin."""
    import os
    import sys

    from dashboard.add_credits import Refused, read_lines
    email, workspace, state = read_lines(3)
    if state not in ("on", "off"):
        print("  say on or off. Nothing was changed.", file=sys.stderr)
        return 1
    try:
        name = switch(os.getenv("ADMIN_DATABASE_URL", "postgresql:///callvilo"), email, workspace, state == "on")
    except Refused as exc:
        print(f"  Refused: {exc}. Nothing was changed.", file=sys.stderr)
        return 1
    print(f"  Test calls are {state} for {name}" + (": the button shows on its campaigns' pages. Each test call is a"
          " real call we pay for." if state == "on" else "."))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
