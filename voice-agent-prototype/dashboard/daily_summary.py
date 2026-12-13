"""The daily summary to ALERT_EMAIL (Phase 8a): once a day from 9 AM India time, and only when
something waits for us: open "connect a number" requests, numbers stopped for unpaid rent, number
orders not finished. Claimed in notices_sent (migrations/0023) before it is sent, so two dashboards or
a restart never send it twice; a failed send gives the claim back.

    sent = await daily_summary.send_if_due(db, mailer, to, now)

Each alert still goes out the moment it happens (dashboard/web.py admin_alert): this is the list of
what is still open, so nothing waits unseen because one email was missed.
"""

from __future__ import annotations

import logging
from datetime import datetime, time
from zoneinfo import ZoneInfo

from dashboard.db import Database

log = logging.getLogger(__name__)
INDIA = ZoneInfo("Asia/Kolkata")
SEND_FROM = time(9, 0)
HEADINGS = {"request": ("Asked us to connect a number", "./deploy.sh numbers-admin requests, then ./deploy.sh assign-number"),
            "stopped": ("Stopped answering: rent unpaid", "it answers again once paid; give it up with ./deploy.sh numbers-admin release"),
            "order": ("Number orders not finished", "./deploy.sh numbers-admin list")}


def waited(since: datetime, now: datetime) -> str:
    hours = max(0, int((now - since).total_seconds() // 3600))
    return f"{hours} h" if hours < 48 else f"{hours // 24} days"


def body_of(rows: list[dict], now: datetime) -> tuple[str, str]:
    """(subject, body) for what waits."""
    counts = {kind: sum(1 for r in rows if r["kind"] == kind) for kind in HEADINGS}
    parts = [f"{n} {'request' if k == 'request' else 'stopped number' if k == 'stopped' else 'order'}{'' if n == 1 else 's'}"
             for k, n in counts.items() if n]
    subject = f"Callvilo daily: {', '.join(parts)}"
    lines = [f"What waits for us on {now.astimezone(INDIA):%A %d %B}:"]
    for kind, (heading, how) in HEADINGS.items():
        mine = [r for r in rows if r["kind"] == kind]
        if not mine:
            continue
        lines += ["", f"{heading} ({len(mine)}): {how}"]
        lines += [f"  - {r['workspace']}: {r['what']}, {waited(r['since'], now)} ago" for r in mine]
    return subject, "\n".join(lines) + "\n"


async def send_if_due(db: Database, mailer, to: str, now: datetime | None = None) -> bool:
    """Sends today's summary if it is 9 AM or later, it has not gone yet and something waits."""
    now = (now or datetime.now(INDIA)).astimezone(INDIA)
    if not (mailer.enabled and to) or now.time() < SEND_FROM:
        return False
    async with db.identity() as q:
        rows = await q.all("SELECT * FROM summary_waiting()")
    if not rows:
        return False
    key = f"summary:{now.date()}"
    async with db.identity() as q:
        claimed = await q.one("SELECT claim_notice(%(k)s) AS fresh", k=key)
    if not (claimed and claimed["fresh"]):
        return False
    subject, body = body_of(rows, now)
    try:
        await mailer.send(to, subject, body)
    except Exception as exc:  # noqa: BLE001
        log.warning("daily summary not emailed: %s: %s", type(exc).__name__, str(exc)[:200])
        async with db.identity() as q:
            await q.execute("SELECT unclaim_notice(%(k)s)", k=key)
        return False
    log.info("daily summary emailed: %s", subject)
    return True
