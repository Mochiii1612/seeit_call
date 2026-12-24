"""Number rent, as the owner hears about it (Phase 8b), with credits on (CREDITS=1):

    sent = await rent_notices.remind(db, mailer, prices, url, now)        # 7, 3 and 1 days before
    stopped = await rent_notices.stop_unpaid(db, mailer, prices, url, now, alert)   # 6 PM on the day

The rent itself is taken by the agent's daily run (voice_agent/credits.py, charge_number_rent in
migrations/0012) and by every top-up (./deploy.sh add-credits). This module only:

  - reminds the owner, by email, when a number's rent date is 7, 3 or 1 days away and the balance
    does not cover it (one email per stage; a day missed while the dashboard was down is made up at
    the next stage). An owner whose balance covers the rent is not bothered.
  - stops a number whose rent is still unpaid at 6 PM India time on its rent date: callers hear the
    busy line, as with no credit, and their numbers are kept under Leads (the agent's routing reads
    phone_numbers.rent_stopped_at). It first takes any rent the balance covers, so a number is never
    stopped only because the agent's rent run comes later in the day. The owner is emailed, Activity
    gets a line and we are alerted. Nothing is released: an admin decides that (numbers-admin release),
    since Vobiz charges a release fee (₹700 on new numbers, more than a month's rent).
  - Paying (a top-up whose rent run takes the rent) starts it answering again by itself (the trigger
    in migrations/0023).

A number with no rent date (ours, set up by hand) is never reminded or stopped.
"""

from __future__ import annotations

import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from dashboard.db import Database
from voice_agent.pricing import Pricing, rupees

log = logging.getLogger(__name__)
INDIA = ZoneInfo("Asia/Kolkata")
STAGES = (7, 3, 1)  # days before the rent date


def stage_of(days_left: int) -> int | None:
    """The reminder a number `days_left` from its rent date is due: 7 (from 7 down to 4 days),
    3 (3 and 2) or 1 (1 and the day itself); None further out."""
    for stage in sorted(STAGES):
        if days_left <= stage:
            return stage
    return None


def pretty(e164: str) -> str:
    return f"+91 {e164[3:8]} {e164[8:]}" if e164.startswith("+91") and len(e164) == 13 else e164


def first_name(row: dict) -> str:
    return (row.get("owner_name") or "").split(" ")[0] or "there"


def when(days_left: int) -> str:
    return "today" if days_left <= 0 else "tomorrow" if days_left == 1 else f"in {days_left} days"


def release_text(renews_at) -> tuple[str, str]:
    """A bought number's (due, release) times as text, India time (dashboard/auto_release.py)."""
    from dashboard import auto_release  # here: auto_release imports this module
    return (auto_release.when(renews_at - auto_release.DUE_BEFORE),
            auto_release.when(renews_at - auto_release.RELEASE_BEFORE))


def reminder_email(row: dict, url: str) -> tuple[str, str]:
    rent, balance = int(row["rent_paise"]), int(row["balance_paise"])
    short = max(0, rent - balance)
    who = f" ({row['employee']}'s number)" if row.get("employee") else ""
    subject = f"{row['workspace']}: rent for {pretty(row['e164'])} is due {when(int(row['days_left']))}"
    if row.get("rent_cycle_days") and row.get("vobiz_renews_at") and row.get("auto_release"):
        due, release = release_text(row["vobiz_renews_at"])
        body = (f"Hi {first_name(row)},\n\n"
                f"The rent of {rupees(rent)} for {pretty(row['e164'])}{who} (every 30 days) is due on {due} (India time). "
                f"Your Callvilo credit is {rupees(balance)}, so {rupees(short)} more is needed.\n\n"
                f"If it isn't paid by {release}, the number is released: it stops answering, and you then have 24 "
                f"hours to pay and get it back. After that it is gone for good.\n\n"
                f"Top up from Numbers & credits: {url}/billing\n\n— Callvilo\n")
        return subject, body
    body = (f"Hi {first_name(row)},\n\n"
            f"The monthly rent of {rupees(rent)} for {pretty(row['e164'])}{who} is due on "
            f"{row['rent_date']:%d %B}. Your Callvilo credit is {rupees(balance)}, so {rupees(short)} more is needed.\n\n"
            f"If the rent can't be taken by 6 PM that day, the number stops answering: callers hear a busy "
            f"message, and their numbers are kept under Leads. It answers again as soon as the rent is paid.\n\n"
            f"Top up from Numbers & credits: {url}/billing\n\n— Callvilo\n")
    return subject, body


def stopped_email(row: dict, url: str) -> tuple[str, str]:
    rent = int(row["rent_paise"])
    subject = f"{row['workspace']}: {pretty(row['e164'])} has stopped answering, rent unpaid"
    body = (f"Hi {first_name(row)},\n\n"
            f"The rent of {rupees(rent)} for {pretty(row['e164'])} was due on {row['rent_date']:%d %B} and your "
            f"credit ({rupees(int(row['balance_paise']))}) doesn't cover it, so the number has stopped answering. "
            f"Callers hear a busy message; their numbers are kept under Leads as missed calls.\n\n"
            f"Top up and it answers again within a few minutes: {url}/billing\n\n"
            f"If the rent stays unpaid, the number may be given up and can't be got back.\n\n— Callvilo\n")
    return subject, body


async def _send_once(db: Database, mailer, key: str, to: str | None, subject: str, body: str) -> bool:
    """Claims `key`, then sends; a failed send gives the claim back, so the next look tries again."""
    if not to:
        log.warning("rent: %s not emailed, the workspace's owner has no email address", key.split(":")[0])
        return False
    async with db.identity() as q:
        claimed = await q.one("SELECT claim_notice(%(k)s) AS fresh", k=key)
    if not (claimed and claimed["fresh"]):
        return False
    try:
        await mailer.send(to, subject, body)
        return True
    except Exception as exc:  # noqa: BLE001 - one owner's email must not stop the others
        log.warning("rent: %s not emailed: %s: %s", key.split(":")[0], type(exc).__name__, str(exc)[:200])
        async with db.identity() as q:
            await q.execute("SELECT unclaim_notice(%(k)s)", k=key)
        return False


async def remind(db: Database, mailer, prices: Pricing, url: str, now: datetime | None = None,
                 auto_release: bool = False) -> int:
    """Emails the reminders due now; returns how many were sent. Nothing while email is off. With
    auto_release, a bought number's reminder gives its release time instead of the 6 PM stop."""
    if not mailer.enabled:
        return 0
    today = (now or datetime.now(INDIA)).astimezone(INDIA).date()
    async with db.identity() as q:
        rows = await q.all("SELECT * FROM rent_coming(%(today)s, %(within)s, %(rent)s)",
                           today=today, within=max(STAGES), rent=prices.number_rent)
    sent = 0
    for row in rows:
        stage = stage_of(int(row["days_left"]))
        if stage is None:
            continue
        subject, body = reminder_email({**row, "auto_release": auto_release}, url)
        if await _send_once(db, mailer, f"rent-soon:{row['number_id']}:{row['rent_date']}:{stage}",
                            row["owner_email"], subject, body):
            sent += 1
    return sent


async def stop_unpaid(db: Database, mailer, prices: Pricing, url: str, now: datetime | None = None,
                      alert=None, skip_cycled: bool = False) -> list[dict]:
    """Stops the numbers unpaid past 6 PM on their rent date; returns them. Each is written to its
    workspace's Activity, emailed to its owner (when email is on) and alerted to us. With skip_cycled
    (auto-release on), a bought number is left to dashboard/auto_release.py: it answers until released."""
    now = now or datetime.now(INDIA)
    async with db.identity() as q:
        rows = await q.all("SELECT * FROM stop_unpaid_numbers(%(now)s, %(rent)s, '18:00', %(skip)s)",
                           now=now, rent=prices.number_rent, skip=skip_cycled)
    for row in rows:
        async with db.workspace(row["workspace_id"], None) as q:
            await q.execute("INSERT INTO activity_log (workspace_id, actor, action, target, after)"
                            " VALUES (%(ws)s, 'Callvilo', 'number.rent_stopped', %(target)s, %(after)s)",
                            target=pretty(row["e164"]),
                            after=f"rent of {rupees(int(row['rent_paise']))} due {row['rent_date']:%d %b} unpaid")
        if mailer.enabled:
            subject, body = stopped_email(row, url)
            await _send_once(db, mailer, f"rent-stopped:{row['number_id']}:{row['rent_date']}",
                             row["owner_email"], subject, body)
        if alert is not None:
            await alert(f"{row['e164']} ({row['workspace']}) stopped answering: rent of {rupees(int(row['rent_paise']))}"
                        f" due {row['rent_date']} unpaid (balance {rupees(int(row['balance_paise']))}). It answers again"
                        " once paid; to give it up: ./deploy.sh numbers-admin release")
    return rows


def warning(numbers: list[dict], balance_paise: int, prices: Pricing | None, today,
            auto_release: bool = False) -> dict | None:
    """The banner on Home and Numbers & credits about rent, or None: a stopped number first, then the
    nearest rent date in the next 7 days that the balance doesn't cover. With auto_release, a bought
    number's banner gives its release time instead of the 6 PM stop."""
    default = prices.number_rent if prices else 0
    if auto_release:
        released = [n for n in numbers if n.get("release_sent_at")]
        if released:
            n = released[0]
            from dashboard import auto_release as ar
            return {"tone": "empty", "title": f"{pretty(n['e164'])} has stopped: rent unpaid",
                    "text": f"Pay its rent of {rupees(n['monthly_rent_paise'] or default)} by "
                            f"{ar.when(n['release_sent_at'] + ar.WINDOW)} and it comes back; after that it's gone for good."}
    stopped = [n for n in numbers if n.get("rent_stopped_at")]
    if stopped:
        n = stopped[0]
        rent = n["monthly_rent_paise"] or default
        return {"tone": "empty", "title": f"{pretty(n['e164'])} has stopped answering",
                "text": f"Its rent of {rupees(rent)} is unpaid, so callers hear a busy message. "
                        "Top up and it answers again within a few minutes."}
    for n in sorted(numbers, key=lambda n: n["rent_paid_until"]):
        rent = n["monthly_rent_paise"] or default
        days = (n["rent_paid_until"] - today).days
        if 0 <= days <= max(STAGES) and balance_paise < rent and auto_release and n.get("rent_cycle_days") \
                and n.get("vobiz_renews_at"):
            due, release = release_text(n["vobiz_renews_at"])
            return {"tone": "low", "title": f"Rent of {rupees(rent)} for {pretty(n['e164'])} is due {due}",
                    "text": f"Your balance doesn't cover it. If it isn't paid by {release}, the number is released "
                            "and stops answering."}
        if 0 <= days <= max(STAGES) and balance_paise < rent:
            return {"tone": "low", "title": f"Rent of {rupees(rent)} for {pretty(n['e164'])} is due {when(days)}",
                    "text": f"Your balance doesn't cover it. If it isn't paid by 6 PM on {n['rent_paid_until']:%d %b}, "
                            "the number stops answering until it is."}
    return None
