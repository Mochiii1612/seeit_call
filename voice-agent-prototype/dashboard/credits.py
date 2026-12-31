"""A workspace's credits, as its owner and managers see them (the Numbers & credits page, the
sidebar card, Home's banner), and the low-credit emails.

    page = await credits.overview(db, session, filters, tz)     # balance, ledger, numbers, rates
    warning = credits.warning(balance_paise, prices)             # the banner, or None
    await credits.send_alerts(db, mailer, prices)                # every few minutes, in the lifespan

Money is the owner's and managers' business: a viewer sees no balance, no banner and no
ledger (MONEY_ROLES). The balance is always the sum of the workspace's credit_ledger rows,
never a stored total; rows are only ever added (migrations/0001, 0012): top-ups by
./deploy.sh add-credits (dashboard/add_credits.py), call charges by the agent
(voice_agent/call_records.py), rent by charge_number_rent() (voice_agent/credits.py), and a
new workspace's trial credit (pricing.json trial_credit_paise) by start_trial().

Low credit (pricing.json low_credit_paise, ₹100 and ₹25): a banner on Home and in the sidebar
while the balance is at or under a threshold, and one email to the owner per threshold per
day, India time (claim_credit_alerts() records each before it is sent, so two dashboards, or
a restart, never send it twice). A workspace that has never had credit is not emailed. The
emails go through a pluggable sender (dashboard/mailer.py): printed on a laptop, off on the
server until a provider is chosen; while it is off nothing is claimed, so turning it on later
does not swallow a day's warning.
"""

from __future__ import annotations

import csv
import io
import logging
import re
import time as clock
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from dashboard.attempt_outcomes import email_attempt
from dashboard.auth import Session
from dashboard.db import Database
from dashboard.leads import mask
from voice_agent.pricing import Pricing, rupees

log = logging.getLogger(__name__)
MONEY_ROLES = ("owner", "manager")
INDIA = ZoneInfo("Asia/Kolkata")
LEDGER_LIMIT = 500
KINDS = {"topup": "Top-up", "topup_fee": "Callvilo fee", "call_charge": "Call", "number_rent": "Number rent", "adjustment": "Adjustment",
         "refund": "Refund", "number_purchase": "New number"}
KIND_FILTERS = {"": "Everything", "topup": "Top-ups", "call_charge": "Calls", "number_rent": "Number rent"}
DATE_RE = re.compile(r"\d{4}-\d{2}-\d{2}")


def can_see_money(session: Session) -> bool:
    return session.can(*MONEY_ROLES)


def warning(balance_paise: int, prices: Pricing | None) -> dict | None:
    """The low-credit banner for a balance, or None: {"tone": "empty" | "low", "text": ...}."""
    if balance_paise <= 0:
        return {"tone": "empty", "title": "No credit left",
                "text": "Callers hear “we’re busy, we’ll call you back” and the call ends. "
                        "Their numbers are kept under Leads as “Missed – no credit”."}
    for threshold in sorted((prices.low_credit if prices else ()), ):
        if balance_paise <= threshold:
            return {"tone": "low", "title": f"Only {rupees(balance_paise)} of credit left",
                    "text": f"Under {rupees(threshold)}. When it runs out, callers hear a busy message instead "
                            "of your AI employee."}
    return None


def filters_of(params) -> dict:
    """The ledger's filters, from the query string: from / to (YYYY-MM-DD) and kind."""
    def day(key: str) -> str:
        value = (params.get(key) or "").strip()
        if DATE_RE.fullmatch(value):
            try:
                date.fromisoformat(value)
                return value
            except ValueError:
                pass
        return ""
    kind = (params.get("kind") or "").strip()
    out = {"from": day("from"), "to": day("to"), "kind": kind if kind in KIND_FILTERS else ""}
    if out["from"] and out["to"] and out["from"] > out["to"]:
        out["from"], out["to"] = out["to"], out["from"]
    return out


def query_of(filters: dict) -> str:
    parts = [f"{k}={v}" for k, v in filters.items() if v]
    return ("?" + "&".join(parts)) if parts else ""


async def balance(db: Database, session: Session) -> int:
    async with db.workspace(session.workspace_id, session.user_id) as q:
        row = await q.one("SELECT coalesce(sum(amount_paise), 0) AS paise FROM credit_ledger WHERE workspace_id = %(ws)s")
    return int(row["paise"])


async def overview(db: Database, session: Session, filters: dict, tz: ZoneInfo, *,
                   limit: int = LEDGER_LIMIT) -> dict:
    """Everything the Numbers & credits page shows."""
    start = datetime.combine(date.fromisoformat(filters["from"]), time(), tz) if filters["from"] else None
    end = datetime.combine(date.fromisoformat(filters["to"]) + timedelta(days=1), time(), tz) if filters["to"] else None
    now = datetime.now(tz)
    month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        totals = await q.one(
            "SELECT coalesce(sum(amount_paise), 0) AS balance,"
            " coalesce(-sum(amount_paise) FILTER (WHERE kind = 'call_charge' AND created_at >= %(month)s), 0) AS calls_month,"
            " count(*) FILTER (WHERE kind = 'call_charge' AND created_at >= %(month)s) AS calls_month_n,"
            " coalesce(-sum(amount_paise) FILTER (WHERE kind = 'number_rent' AND created_at >= %(month)s), 0) AS rent_month,"
            " max(created_at) FILTER (WHERE kind = 'topup') AS last_topup_at"
            " FROM credit_ledger WHERE workspace_id = %(ws)s", month=month)
        rows = await q.all(
            "SELECT * FROM (SELECT l.id, l.kind, l.amount_paise, l.note, l.created_at, l.call_id, l.actor, l.payment_ref,"
            "   sum(l.amount_paise) OVER (ORDER BY l.created_at, l.id) AS balance_after,"
            "   c.from_number, c.duration_s, e.name AS employee_name, p.e164"
            " FROM credit_ledger l"
            " LEFT JOIN calls c ON c.workspace_id = l.workspace_id AND c.id = l.call_id"
            " LEFT JOIN employees e ON e.workspace_id = c.workspace_id AND e.id = c.employee_id"
            " LEFT JOIN phone_numbers p ON p.workspace_id = l.workspace_id AND p.id = l.phone_number_id"
            " WHERE l.workspace_id = %(ws)s) x"
            " WHERE (%(start)s::timestamptz IS NULL OR created_at >= %(start)s)"
            "   AND (%(end)s::timestamptz IS NULL OR created_at < %(end)s)"
            "   AND (%(kind)s = '' OR kind = %(kind)s OR (%(kind)s = 'topup' AND kind = 'topup_fee'))"
            " ORDER BY created_at DESC, id DESC LIMIT %(limit)s",
            start=start, end=end, kind=filters["kind"], limit=limit + 1)
        numbers = await q.all(
            "SELECT p.e164, p.status, p.monthly_rent_paise, p.rent_paid_until, p.rent_due_since, p.rented_from,"
            " p.rent_stopped_at, p.rent_cycle_days, p.vobiz_renews_at, p.release_sent_at,"
            " e.name AS employee_name, e.id AS employee_id"
            " FROM phone_numbers p LEFT JOIN employees e ON e.workspace_id = p.workspace_id AND e.id = p.employee_id"
            " WHERE p.workspace_id = %(ws)s AND p.status <> 'released' ORDER BY p.created_at")
    limited = len(rows) > limit
    rows = rows[:limit]
    for row in rows:
        row["what"] = KINDS.get(row["kind"], row["kind"])
        row["detail"] = detail(row)
    return {"balance": int(totals["balance"]), "calls_month": int(totals["calls_month"]),
            "calls_month_n": totals["calls_month_n"], "rent_month": int(totals["rent_month"]),
            "last_topup_at": totals["last_topup_at"], "rows": rows, "limited": limited, "numbers": numbers,
            "month_name": f"{now:%B}"}


def detail(row: dict) -> str:
    """The ledger row's description: who called and for how long, which number's rent, the note."""
    if row["kind"] == "call_charge":
        parts = [p for p in (row.get("employee_name"), mask(row.get("from_number") or "")) if p]
        note = (row.get("note") or "").removeprefix("Call, ").removesuffix(", at cost")  # billing at cost: the total only
        return " · ".join(parts + ([note] if note else [])) or "A call (since deleted, after 90 days)"
    return row.get("note") or ""


def number_state(number: dict, prices: Pricing | None, today: date) -> dict:
    """How a number's rent stands, for the page: {"label", "tone", "rent", "next"}."""
    rent = number["monthly_rent_paise"] or (prices.number_rent if prices else 0)
    if number["status"] == "paused":
        return {"label": "Paused", "tone": "quiet", "rent": rent, "next": number["rent_paid_until"]}
    if number.get("release_sent_at") is not None:
        from dashboard import auto_release  # a released number in its 24 h (dashboard/auto_release.py)
        return {"label": f"Stopped: pay by {auto_release.when(number['release_sent_at'] + auto_release.WINDOW)}"
                         " to keep it", "tone": "stopped", "rent": rent, "next": number["rent_paid_until"]}
    if number.get("rent_stopped_at") is not None:
        return {"label": "Not answering: rent unpaid", "tone": "stopped", "rent": rent,
                "next": number["rent_due_since"] or number["rent_paid_until"]}
    if number["rent_due_since"] is not None:
        return {"label": f"Rent due since {number['rent_due_since']:%d %b}", "tone": "due", "rent": rent,
                "next": number["rent_due_since"]}
    if number["rent_paid_until"] is None:
        return {"label": "Active", "tone": "live", "rent": rent, "next": None}
    return {"label": "Active", "tone": "live", "rent": rent, "next": number["rent_paid_until"]}


def csv_text(rows: list[dict], tz: ZoneInfo) -> str:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Date", "Time", "Type", "Details", "Amount (Rs)", "Balance after (Rs)"])
    for row in rows:
        at = row["created_at"].astimezone(tz)
        writer.writerow([f"{at:%Y-%m-%d}", f"{at:%H:%M}", row["what"], safe_cell(row["detail"]),
                         f"{row['amount_paise'] / 100:.2f}", f"{row['balance_after'] / 100:.2f}"])
    return out.getvalue()


def safe_cell(text: str) -> str:
    """A spreadsheet must not run a cell as a formula (=, +, -, @ at the start)."""
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


# ---------------------------------------------------------------------- the trial credit

async def start_trial(q, prices: Pricing | None) -> bool:
    """A new workspace's free credit, once (start_trial(), migrations/0012). Inside the
    transaction that made the workspace; nothing when pricing.json gives none."""
    amount = prices.trial_credit if prices else 0
    if amount <= 0:
        return False
    row = await q.one("SELECT start_trial(%(amount)s) AS ok, %(ws)s::uuid AS ws", amount=amount)
    return bool(row and row["ok"])


# ---------------------------------------------------------------------- low-credit emails

def alert_email(alert: dict, dashboard_url: str) -> tuple[str, str]:
    """(subject, body) of the low-credit email."""
    balance = int(alert["balance_paise"])
    name = (alert.get("owner_name") or "").split(" ")[0] or "there"
    if balance <= 0:
        subject = f"{alert['workspace']}: no credit left, callers are hearing a busy message"
        lead = ("Your Callvilo credit has run out. Callers now hear “we’re busy, we’ll call you "
                "back” and the call ends; their numbers are kept under Leads as “Missed – no credit”.")
    else:
        subject = f"{alert['workspace']}: only {rupees(balance)} of credit left"
        lead = (f"Your Callvilo credit is down to {rupees(balance)} (under {rupees(int(alert['threshold_paise']))}). "
                "When it runs out, callers will hear a busy message instead of your AI employee.")
    body = (f"Hi {name},\n\n{lead}\n\nTop up from Numbers & credits: {dashboard_url}/billing\n\n"
            "You get this email at most once a day for each low-credit level.\n— Callvilo\n")
    return subject, body


def note_email(attempts: list | None, mailer, alert, day: date, began_at: float, began: float, error: BaseException | None,
               no_address: bool = False) -> None:
    """TASK_RUNS: one finished low-credit email attempt, noted in memory right after the send returned or raised (or was skipped for want of
    an address), for the pass's caller to hand to the recorder. Only for a mailer that really sends (SMTP): the print mailer writes to a
    log and the disabled one never gets here. The claim is not an attempt and is not what is noted. Never raises, never changes the send."""
    if attempts is None or getattr(mailer, "name", "") != "smtp":
        return
    try:
        attempts.append(email_attempt(alert["workspace_id"], int(alert["threshold_paise"]), day, began_at, began, error, no_address=no_address))
    except Exception:  # noqa: BLE001 - recording is only a record
        pass


async def send_alerts(db: Database, mailer, prices: Pricing, dashboard_url: str, now: datetime | None = None,
                      attempts: list | None = None) -> int:
    """Claims today's low-credit alerts and emails each owner once; returns how many were sent.
    Nothing is claimed while the sender is off. `attempts` (TASK_RUNS, dashboard/task_runs.py): a list the finished send attempts are
    appended to; None leaves everything as it was. A claim whose send fails is not given back (as before): that is not changed here."""
    if not mailer.enabled or not prices.low_credit:
        return 0
    today = (now or datetime.now(INDIA)).astimezone(INDIA).date()
    async with db.identity() as q:
        alerts = await q.all("SELECT * FROM claim_credit_alerts(%(thresholds)s, %(today)s)",
                             thresholds=list(prices.low_credit), today=today)
    sent = 0
    for alert in alerts:
        if not alert["owner_email"]:
            log.warning("low credit in workspace %s (%s): its owner has no email address, not warned",
                        alert["workspace_id"], rupees(int(alert["balance_paise"])))
            note_email(attempts, mailer, alert, today, clock.time(), clock.monotonic(), None, no_address=True)
            continue
        subject, body = alert_email(alert, dashboard_url)
        began_at, began = clock.time(), clock.monotonic()
        try:
            await mailer.send(alert["owner_email"], subject, body)
            sent += 1
            note_email(attempts, mailer, alert, today, began_at, began, None)
        except Exception as exc:  # noqa: BLE001 - one owner's email must not stop the others
            log.warning("low-credit email for workspace %s not sent: %s: %s", alert["workspace_id"],
                        type(exc).__name__, str(exc)[:200])
            note_email(attempts, mailer, alert, today, began_at, began, exc)
    return sent
