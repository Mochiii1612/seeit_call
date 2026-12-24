"""Auto-release of a customer's unpaid number (24 Dec 2026; design: docs/NUMBER_RELEASE.md).

Vobiz renews a number every 30 days from its purchase time, charges the renewal even into a negative wallet,
and at zero stops every call on every number. It never releases a number by itself. So a number a customer
bought (phone_numbers.rent_cycle_days = 30, migrations/0048) is timed from its Vobiz renewal (vobiz_renews_at):

    renewal - 48 h   the rent is due (it is taken from the credits whenever they cover it). Unpaid, the
                     number keeps answering, and the red countdown in the menu shows (everyone in the
                     workspace sees it); the owner is emailed once.
    renewal - 6 h    still unpaid: the release goes to Vobiz (standard, never immediate: pending for 24 h,
                     cancellable, and no renewal is charged while pending). Calls stop. Owner emailed, Activity,
                     we are alerted.
    + 24 h           paid in the meantime (a top-up takes the rent): the release is cancelled (Vobiz refunds
                     its fee) and the number re-attached to our Application: back for the rent alone, no
                     penalty. Not paid: the number is gone for good (status released); rent paid too late is
                     given back.

AUTO_RELEASE (dashboard/config.py): off (the 6 PM rent stop, as before), alert (a dry run: everything above
but nothing is sent to Vobiz; we get a "would release" alert instead) or live. Our own numbers (no
rent_cycle_days) are never touched. Reminders 7, 3 and 1 days before stay in dashboard/rent_notices.py.

    await auto_release.run(db, vobiz, prices, mode, mailer, url, alert, now)    # every EVERY_S
    await auto_release.refresh(db, vobiz.reader)                                 # every REFRESH_EVERY_S
    auto_release.countdown(numbers, balance_paise, prices, now, mode)            # the menu's red box
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from dashboard.db import Database
from dashboard.rent_notices import first_name, pretty
from dashboard.vobiz_api import Unclear, VobizError
from voice_agent.pricing import Pricing, rupees

log = logging.getLogger(__name__)
INDIA = ZoneInfo("Asia/Kolkata")
DUE_BEFORE = timedelta(hours=48)  # the rent falls due this long before Vobiz renews
RELEASE_BEFORE = timedelta(hours=6)  # still unpaid this long before: released (time to retry a slow call)
WINDOW = timedelta(hours=24)  # Vobiz's pending_release: cancellable until then
CYCLE_DAYS = 30
EVERY_S = 300
REFRESH_EVERY_S = 3600
ALREADY_RENEWED = timedelta(days=20)  # Vobiz's next renewal this much later than ours: it renewed already
MODES = ("off", "alert", "live")


def when(moment: datetime) -> str:
    """'Sun 27 Dec, 9:10 PM', India time."""
    at = moment.astimezone(INDIA)
    return f"{at:%a} {at.day} {at:%b}, {at:%I:%M %p}".replace(" 0", " ")


def is_unpaid(number: dict) -> bool:
    """The rent for the coming renewal hasn't been taken: the next payment's date is on or before it."""
    renews = number.get("vobiz_renews_at")
    paid = number.get("rent_paid_until")
    return renews is not None and paid is not None and paid <= renews.astimezone(INDIA).date()


# ---------------------------------------------------------------------- the menu's red box

def countdown(numbers: list[dict], balance_paise: int, prices: Pricing | None, now: datetime,
              mode: str = "live") -> dict | None:
    """The red countdown for the menu, or None. `numbers` are the workspace's active ones with their rent
    columns. A released number still in its 24 h comes first, then the soonest unpaid one past its due time
    whose rent the balance doesn't cover (when it does, the next run takes the rent within minutes)."""
    if mode == "off":
        return None
    default = prices.number_rent if prices else 0
    for n in sorted((n for n in numbers if n.get("release_sent_at")), key=lambda n: n["release_sent_at"]):
        ends = n["release_sent_at"] + WINDOW
        if now < ends:
            rent = n.get("monthly_rent_paise") or default
            return {"stage": "stopped", "e164": n["e164"], "number": pretty(n["e164"]), "deadline": ends,
                    "deadline_iso": ends.astimezone(timezone.utc).isoformat(), "deadline_text": when(ends),
                    "released_text": when(n["release_sent_at"]), "rent": rent,
                    "title": "Number stopped", "lead": f"Pay {rupees(rent)} to get {pretty(n['e164'])} back"}
    due = [n for n in numbers if n.get("rent_cycle_days") and not n.get("release_sent_at") and is_unpaid(n)
           and now >= n["vobiz_renews_at"] - DUE_BEFORE]
    for n in sorted(due, key=lambda n: n["vobiz_renews_at"]):
        rent = n.get("monthly_rent_paise") or default
        if balance_paise >= rent:
            continue
        release = n["vobiz_renews_at"] - RELEASE_BEFORE
        return {"stage": "due" if now < release else "late", "e164": n["e164"], "number": pretty(n["e164"]),
                "deadline": release, "deadline_iso": release.astimezone(timezone.utc).isoformat(),
                "deadline_text": when(release), "due_text": when(n["vobiz_renews_at"] - DUE_BEFORE),
                "renews_text": when(n["vobiz_renews_at"]), "rent": rent, "short": max(0, rent - balance_paise),
                "title": "Rent unpaid", "lead": f"{pretty(n['e164'])} is released in"}
    return None


# ---------------------------------------------------------------------- emails

def due_email(row: dict, url: str) -> tuple[str, str]:
    release = row["renews_at"] - RELEASE_BEFORE
    rent, balance = int(row["rent_paise"]), int(row["balance_paise"])
    who = f" ({row['employee']}'s number)" if row.get("employee") else ""
    subject = f"{row['workspace']}: pay the rent for {pretty(row['e164'])} by {when(release)}"
    body = (f"Hi {first_name(row)},\n\n"
            f"The rent of {rupees(rent)} for {pretty(row['e164'])}{who} is due now, and your Callvilo credit is "
            f"{rupees(balance)}, so {rupees(max(0, rent - balance))} more is needed. The number keeps answering for now.\n\n"
            f"If it isn't paid by {when(release)} (India time), the number is released: it stops answering, and "
            f"callers can't reach you on it. You then have 24 hours to pay and get it back, for the rent alone. "
            f"After that it is gone for good: it can't be got back, and a new number means paying its setup and "
            f"first 30 days again.\n\n"
            f"Top up from Numbers & credits: {url}/billing\n\n— Callvilo\n")
    return subject, body


def released_email(row: dict, url: str, sent_at: datetime) -> tuple[str, str]:
    ends = sent_at + WINDOW
    rent = int(row["rent_paise"])
    subject = f"{row['workspace']}: {pretty(row['e164'])} has stopped, rent unpaid"
    body = (f"Hi {first_name(row)},\n\n"
            f"The rent of {rupees(rent)} for {pretty(row['e164'])} wasn't paid, so the number has been released and "
            f"has stopped answering.\n\n"
            f"Pay by {when(ends)} (India time) and it comes back within a few minutes, for the rent alone: there is "
            f"no penalty. After that it is gone for good and can't be got back.\n\n"
            f"Top up from Numbers & credits: {url}/billing\n\n— Callvilo\n")
    return subject, body


def back_email(row: dict) -> tuple[str, str]:
    subject = f"{row['workspace']}: {pretty(row['e164'])} is answering again"
    body = (f"Hi {first_name(row)},\n\nThanks for paying. {pretty(row['e164'])} is yours again and is answering "
            f"calls as before.\n\n— Callvilo\n")
    return subject, body


def gone_email(row: dict, refunded: int) -> tuple[str, str]:
    subject = f"{row['workspace']}: {pretty(row['e164'])} has been given up"
    back = f" The {rupees(refunded)} taken after it stopped has been put back in your credit." if refunded else ""
    body = (f"Hi {first_name(row)},\n\nThe rent for {pretty(row['e164'])} wasn't paid within 24 hours of it "
            f"stopping, so the number has been given up and can't be got back.{back}\n\n"
            f"You can choose a new number on Numbers & credits.\n\n— Callvilo\n")
    return subject, body


# ---------------------------------------------------------------------- the watcher

class _Run:
    def __init__(self, db: Database, mailer, alert, url: str) -> None:
        self.db, self.mailer, self.alert, self.url = db, mailer, alert, url

    async def once(self, key: str) -> bool:
        """True the first time `key` is seen (claim_notice, migrations/0023), restarts included."""
        async with self.db.identity() as q:
            row = await q.one("SELECT claim_notice(%(k)s) AS fresh", k=key[:200])
        return bool(row and row["fresh"])

    async def activity(self, ws, action: str, e164: str, after: str) -> None:
        async with self.db.workspace(ws, None) as q:
            await q.execute("INSERT INTO activity_log (workspace_id, actor, action, target, after)"
                            " VALUES (%(ws)s, 'Callvilo', %(a)s, %(t)s, %(after)s)", a=action, t=pretty(e164), after=after[:200])

    async def mail(self, row: dict, subject: str, body: str) -> None:
        if not (self.mailer.enabled and row.get("owner_email")):
            return
        try:
            await self.mailer.send(row["owner_email"], subject, body)
        except Exception as exc:  # noqa: BLE001 - the release itself must go on
            log.warning("auto-release: email not sent: %s: %s", type(exc).__name__, str(exc)[:200])

    async def tell(self, text: str) -> None:
        if self.alert is not None:
            await self.alert(text)


async def refresh(db: Database, reader) -> int:
    """Reads Vobiz's renewal time of each bought number; returns how many changed."""
    async with db.identity() as q:
        rows = await q.all("SELECT * FROM cycled_numbers()")
    if not rows:
        return 0
    owned = {o.e164: o for o in await reader.owned_numbers()}
    changed = 0
    for r in rows:
        o = owned.get(r["e164"])
        if o is not None and o.next_billing_at is not None and o.next_billing_at != r["renews_at"]:
            async with db.identity() as q:
                done = await q.one("SELECT set_vobiz_renewal(%(n)s, %(at)s) AS ok", n=r["e164"], at=o.next_billing_at)
            changed += bool(done and done["ok"])
    return changed


async def _release(run: _Run, db: Database, vobiz, row: dict, now: datetime) -> str:
    """Sends one release, after checking the number with Vobiz. Returns what happened."""
    e164, renews = row["e164"], row["renews_at"]
    try:
        fresh = await vobiz.reader.owned_one(e164)
    except VobizError as exc:
        log.warning("auto-release: %s not checked with Vobiz: %s", e164, exc)
        return "unchecked"
    if fresh is None:
        if await run.once(f"release-missing:{row['number_id']}:{renews:%Y%m%d}"):
            await run.tell(f"{e164} ({row['workspace']}): rent unpaid and due for release, but it isn't in our Vobiz account."
                           " Nothing sent: check it (./deploy.sh numbers-admin)")
        return "missing"
    if fresh.status == "pending_release":
        async with db.identity() as q:
            await q.execute("SELECT release_sent(%(id)s, %(at)s)", id=row["number_id"], at=now)
        return "already"
    if fresh.status != "active":
        if await run.once(f"release-status:{row['number_id']}:{renews:%Y%m%d}:{fresh.status}"):
            await run.tell(f"{e164} ({row['workspace']}): due for release but Vobiz has it as {fresh.status!r}; nothing sent")
        return "status"
    later = fresh.next_billing_at
    if later is not None and later != renews:
        async with db.identity() as q:
            await q.execute("SELECT set_vobiz_renewal(%(n)s, %(at)s)", n=e164, at=later)
        if later - renews < ALREADY_RENEWED and later - RELEASE_BEFORE > now:
            return "not yet"  # our time was an estimate: Vobiz renews later than we thought
    try:
        await vobiz.writer.release(e164)
    except Unclear:
        try:
            fresh = await vobiz.reader.owned_one(e164)
        except VobizError:
            fresh = None
        if fresh is None or fresh.status != "pending_release":
            log.warning("auto-release: %s: no clear answer from Vobiz; tried again in %d s", e164, EVERY_S)
            return "unclear"
    except VobizError as exc:
        if await run.once(f"release-refused:{row['number_id']}:{renews:%Y%m%d}:{now:%Y%m%d%H}"):
            await run.tell(f"{e164} ({row['workspace']}): Vobiz refused the release ({exc}); tried again every"
                           f" {EVERY_S // 60} min. It renews {when(renews)}")
        return "refused"
    async with db.identity() as q:
        await q.execute("SELECT release_sent(%(id)s, %(at)s)", id=row["number_id"], at=now)
    await run.activity(row["workspace_id"], "number.release_sent", e164,
                       f"rent of {rupees(int(row['rent_paise']))} unpaid; get it back by paying before {when(now + WINDOW)}")
    await run.mail(row, *released_email(row, run.url, now))
    await run.tell(f"{e164} ({row['workspace']}) RELEASED at Vobiz (pending 24 h): rent of {rupees(int(row['rent_paise']))}"
                   f" unpaid, balance {rupees(int(row['balance_paise']))}. Paid by {when(now + WINDOW)}, it is taken back"
                   " by itself")
    return "released"


async def _settle(run: _Run, db: Database, vobiz, row: dict, now: datetime, mode: str) -> str:
    """A released number in its 24 h: paid, take the release back; time up, it is gone."""
    e164, ends = row["e164"], row["sent_at"] + WINDOW
    if row["paid"] and now < ends:
        if mode != "live":
            if await run.once(f"release-paid-manual:{row['number_id']}:{row['sent_at']:%Y%m%d%H%M}"):
                await run.tell(f"{e164} ({row['workspace']}) was paid while released, but AUTO_RELEASE is {mode}:"
                               " cancel the release at Vobiz by hand")
            return "manual"
        try:
            try:
                await vobiz.writer.cancel_release(e164)
            except VobizError:
                fresh = await vobiz.reader.owned_one(e164)  # cancelled already, and only the attach failed?
                if fresh is None or fresh.status != "active":
                    raise
            await vobiz.writer.attach(e164, row["app_id"] or vobiz.app_id)
        except VobizError as exc:
            if await run.once(f"cancel-failed:{row['number_id']}:{now:%Y%m%d%H}"):
                await run.tell(f"{e164} ({row['workspace']}) is paid but its release couldn't be taken back ({exc});"
                               f" tried again every {EVERY_S // 60} min until {when(ends)}")
            return "retry"
        async with db.identity() as q:
            await q.execute("SELECT release_cancelled(%(id)s)", id=row["number_id"])
        await run.activity(row["workspace_id"], "number.release_cancelled", e164, "rent paid: answering again")
        await run.mail(row, *back_email(row))
        await run.tell(f"{e164} ({row['workspace']}): paid within 24 h, release cancelled and number re-attached")
        return "back"
    if now < ends:
        return "waiting"
    async with db.identity() as q:
        got = await q.one("SELECT release_finished(%(id)s) AS back", id=row["number_id"])
    refunded = int(got["back"]) if got else 0
    await run.activity(row["workspace_id"], "number.released", e164,
                       "not paid within 24 h of stopping" + (f"; {rupees(refunded)} rent given back" if refunded else ""))
    await run.mail(row, *gone_email(row, refunded))
    await run.tell(f"{e164} ({row['workspace']}): not paid within 24 h, released for good"
                   + (f"; {rupees(refunded)} rent given back" if refunded else ""))
    return "gone"


async def run(db: Database, vobiz, prices: Pricing, mode: str, mailer, url: str, alert=None,
              now: datetime | None = None) -> dict:
    """One look: due emails, releases (or, in alert mode, "would release" alerts), and the released numbers'
    24 h. Returns {what happened: [e164, ...]}."""
    if mode not in MODES:
        raise ValueError(f"AUTO_RELEASE must be one of {MODES}")
    out: dict[str, list[str]] = {}
    if mode == "off":
        return out
    now = now or datetime.now(timezone.utc)
    r = _Run(db, mailer, alert, url)
    async with db.identity() as q:
        rows = await q.all("SELECT * FROM release_unpaid(%(now)s, %(rent)s, %(due)s)",
                           now=now, rent=prices.number_rent, due=DUE_BEFORE)
    for row in rows:
        renews = row["renews_at"]
        release = renews - RELEASE_BEFORE
        stamp = f"{row['number_id']}:{renews.astimezone(timezone.utc):%Y%m%d%H%M}"
        if await r.once(f"release-due:{stamp}"):
            await r.activity(row["workspace_id"], "number.rent_due", row["e164"],
                             f"rent of {rupees(int(row['rent_paise']))} unpaid: released {when(release)} unless paid")
            await r.mail(row, *due_email(row, url))
        if now < release:
            out.setdefault("due", []).append(row["e164"])
            continue
        if mode == "alert":
            if await r.once(f"would-release:{stamp}"):
                await r.tell(f"DRY RUN (AUTO_RELEASE=alert): would release {row['e164']} ({row['workspace']}) now: rent of"
                             f" {rupees(int(row['rent_paise']))} unpaid, balance {rupees(int(row['balance_paise']))},"
                             f" Vobiz renews it {when(renews)}. Nothing sent to Vobiz")
            out.setdefault("would release", []).append(row["e164"])
            continue
        what = await _release(r, db, vobiz, row, now)
        out.setdefault(what, []).append(row["e164"])
    async with db.identity() as q:
        pending = await q.all("SELECT * FROM releases_pending()")
    just = set(out.get("released", []) + out.get("already", []))
    for row in pending:
        if row["e164"] in just:
            continue  # released in this very look: its 24 h have only begun
        what = await _settle(r, db, vobiz, row, now, mode)
        out.setdefault(what, []).append(row["e164"])
    return out
