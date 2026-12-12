"""Buying a phone number with credits (Phase 5c, the flow of 12 Dec 2026).

    view = await standing(db, session)                           # their number, open order, employees
    offer = await prepare(vobiz, price, e164)                    # still for sale, and at what price
    order_id = await place(db, vobiz, price, session, e164, employee_id, ip)
    await process(db, vobiz, price, order_id, workspace_id, alert)   # in the background

Our Vobiz master account owns every number; a workspace has at most one, inbound only. The steps,
each recorded on the order (number_orders, migrations/0016) before the next one starts:

  1. place    Vobiz is asked again whether the number is for sale and at what fee; our price is
              worked out again (dashboard/numbers.py, with the safety rule); then, in one
              transaction, the credits (setup + first month) are taken: place_number_order().
              Activity: "number.ordered". Status 'paid'.
  2. wallet   our Vobiz wallet must hold Vobiz's setup + monthly fee plus GST, and still keep the
              wallet floor (₹50) plus the renewals of our numbers due in the next 3 days (with GST;
              dashboard/wallets.py). If not, or if it or our number list can't be read: 'held'
              (held_reason 'wallet'), and we are alerted. Credits stay taken.
  3. buy      status 'buying' is written FIRST, then the purchase is sent, once. Vobiz says 404:
              not for sale any more, refunded. Any other failure: after SETTLE_S, our number list
              on Vobiz says whether it is ours. Ours: on to 4. Not ours: refunded. List unreadable:
              'held' ('unclear'), alerted, credits kept until an admin checks it.
  4. attach   on our Application (VOBIZ_APP_ID): retried, it changes nothing when repeated, and a
              new number takes about 2 minutes to register at Vobiz. Still failing: stays 'bought'
              with the error, alerted; an admin re-runs it.
  5. done     complete_number_order(): the number goes on the order's employee (so calls to it
              reach them with ROUTING=db), its rent is the order's monthly price, next due a month
              from today. Activity: "number.bought". Status 'assigned'.

A restarted dashboard carries on with orders left 'paid', 'buying' or 'bought' (resume()); 'held'
ones wait for an admin (./deploy.sh numbers-admin).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from datetime import datetime
from decimal import Decimal
from zoneinfo import ZoneInfo

import psycopg

from dashboard import numbers, wallets
from dashboard.auth import Session
from dashboard.db import Database
from dashboard.vobiz_api import NotInInventory, Unclear, Vobiz, VobizError, E164_RE
from voice_agent.pricing import rupees

log = logging.getLogger(__name__)
INDIA = ZoneInfo("Asia/Kolkata")
SETTLE_S = 10.0  # before looking for a number whose purchase answer was lost
ATTACH_TRIES = 6
ATTACH_WAIT_S = 30.0
OPEN = ("paid", "held", "buying", "bought")
REFUSALS = {
    "one_number": "Your workspace already has a phone number. For now each workspace has one.",
    "order_open": "A number is already being set up for your workspace.",
    "taken": "Someone else has just taken that number. Please pick another.",
    "employee": "Pick one of your live employees to answer the number.",
    "no_credit": "Your credits don’t cover this number yet. Add credits, then try again.",
    "bad_price": "That number can’t be priced right now.",
}
STATUS_TEXT = {
    "paid": ("Setting up your number", "We’ve taken the credits and are getting the number from our provider."),
    "buying": ("Setting up your number", "Getting the number from our provider."),
    "bought": ("Almost ready", "The number is ours; we’re connecting it to your employee. This can take a few minutes."),
    "held": ("Setting up your number", "This one needs a moment from our team. We’ll finish it, or give your "
             "credits back if we can’t."),
    "assigned": ("Your number is ready", "Calls to it now reach your employee."),
    "refunded": ("We couldn’t get that number", "Your credits are back in your balance. Please pick another number."),
    "cancelled": ("Cancelled", "This order was cancelled."),
}


class BuyRefused(Exception):
    """The number can't be bought; the message is for the person buying."""


def today():
    return datetime.now(INDIA).date()


def pretty(e164: str) -> str:
    return f"+91 {e164[3:8]} {e164[8:]}" if e164.startswith("+91") and len(e164) == 13 else e164


# ---------------------------------------------------------------------- what the workspace has

async def standing(db: Database, session: Session) -> dict:
    """Their number (active or paused), their order under way, their live employees, their balance."""
    async with db.workspace(session.workspace_id, session.user_id) as q:
        number = await q.one("SELECT p.e164, p.status, e.name AS employee FROM phone_numbers p"
                             " LEFT JOIN employees e ON e.workspace_id = p.workspace_id AND e.id = p.employee_id"
                             " WHERE p.workspace_id = %(ws)s AND p.status IN ('active', 'paused')"
                             " ORDER BY p.created_at LIMIT 1")
        order = await q.one("SELECT id, e164, status FROM number_orders WHERE workspace_id = %(ws)s"
                            " AND status = ANY(%(open)s) ORDER BY created_at DESC LIMIT 1", open=list(OPEN))
        employees = await q.all("SELECT id, name FROM employees WHERE workspace_id = %(ws)s AND status = 'live'"
                                " AND live_version_id IS NOT NULL ORDER BY created_at")
        balance = await q.one("SELECT coalesce(sum(amount_paise), 0) AS paise FROM credit_ledger WHERE workspace_id = %(ws)s")
    return {"number": number, "order": order, "employees": employees, "balance": int(balance["paise"])}


def why_not(vobiz: Vobiz, view: dict) -> str:
    """Why this workspace can't buy a number now, or "" when it can."""
    if not vobiz.can_buy:
        return "Buying numbers isn’t switched on yet."
    if view["number"]:
        return REFUSALS["one_number"]
    if view["order"]:
        return REFUSALS["order_open"]
    if not view["employees"]:
        return "Put an employee live first: the number needs someone to answer it."
    return ""


async def prepare(vobiz: Vobiz, price: numbers.NumberPrice | None, e164: str):
    """(the number as Vobiz has it now, our quote), or BuyRefused. Asks Vobiz fresh."""
    if not E164_RE.fullmatch(e164 or ""):
        raise BuyRefused("That isn’t a phone number.")
    if price is None:
        raise BuyRefused(REFUSALS["bad_price"])
    try:
        found = await vobiz.reader.find(e164)
    except VobizError:
        raise BuyRefused("We couldn’t check that number with our provider just now. Please try again.") from None
    if found is None:
        raise BuyRefused(REFUSALS["taken"])
    quote = numbers.quote(price, found)
    if quote is None:
        raise BuyRefused("That number isn’t available to buy.")
    return found, quote


# ---------------------------------------------------------------------- 1. place

async def place(db: Database, vobiz: Vobiz, price: numbers.NumberPrice | None, session: Session, e164: str,
                employee_id: str, ip: str | None) -> uuid.UUID:
    if not vobiz.can_buy:
        raise BuyRefused("Buying numbers isn’t switched on yet.")
    try:
        employee = uuid.UUID(employee_id)
    except (ValueError, TypeError):
        raise BuyRefused(REFUSALS["employee"]) from None
    found, quote = await prepare(vobiz, price, e164)
    try:
        async with db.workspace(session.workspace_id, session.user_id) as q:
            row = await q.one(
                "SELECT place_number_order(%(e164)s, %(region)s, %(mode)s, %(monthly)s, %(setup)s, %(vm)s, %(vs)s,"
                " %(employee)s, %(user)s) AS id, %(ws)s::uuid AS ws",
                e164=e164, region=quote.name or found.region, mode="flat" if price.mode != "vobiz_plus_margin" else price.mode,
                monthly=quote.monthly, setup=quote.setup, vm=quote.vobiz_monthly, vs=quote.vobiz_setup,
                employee=employee, user=session.user_id)
            await q.execute("INSERT INTO activity_log (workspace_id, user_id, actor, action, target, after, ip)"
                            " VALUES (%(ws)s, %(user)s, %(actor)s, 'number.ordered', %(target)s, %(after)s, %(ip)s)",
                            user=session.user_id, actor=(session.name or session.email or session.who or "Someone")[:120],
                            target=pretty(e164), after=f"{rupees(quote.first_month)} from credits", ip=ip)
    except psycopg.errors.RaiseException as exc:
        reason = (exc.diag.message_primary or "").strip()
        raise BuyRefused(REFUSALS.get(reason, "That number can’t be bought right now.")) from None
    except psycopg.errors.UniqueViolation:
        raise BuyRefused(REFUSALS["taken"]) from None
    log.info("numbers: order %s placed for %s, %s from credits", str(row["id"])[:8], e164, rupees(quote.first_month))
    return row["id"]


# ---------------------------------------------------------------------- 2-5. process

async def _order(db: Database, ws, order_id) -> dict | None:
    async with db.workspace(ws, None) as q:
        return await q.one("SELECT * FROM number_orders WHERE workspace_id = %(ws)s AND id = %(id)s", id=order_id)


async def _set(db: Database, ws, order_id, **fields) -> None:
    sets = ", ".join(f"{k} = %({k})s" for k in fields)
    async with db.workspace(ws, None) as q:
        await q.execute(f"UPDATE number_orders SET {sets}, updated_at = now() WHERE workspace_id = %(ws)s AND id = %(id)s",
                        id=order_id, **fields)


async def _activity(db: Database, ws, action: str, target: str, after: str = "") -> None:
    async with db.workspace(ws, None) as q:
        await q.execute("INSERT INTO activity_log (workspace_id, actor, action, target, after)"
                        " VALUES (%(ws)s, 'Callvilo', %(action)s, %(target)s, %(after)s)",
                        action=action, target=target[:200], after=after[:200])


async def refund(db: Database, ws, order: dict, reason: str) -> bool:
    async with db.workspace(ws, None) as q:
        row = await q.one("SELECT refund_number_order(%(id)s, %(reason)s) AS ok, %(ws)s::uuid AS ws",
                          id=order["id"], reason=reason)
    if row and row["ok"]:
        await _activity(db, ws, "number.refunded", pretty(order["e164"]),
                        f"{rupees(order['monthly_price_paise'] + order['setup_price_paise'])} back to credits")
        log.info("numbers: order %s refunded (%s)", str(order["id"])[:8], reason)
    return bool(row and row["ok"])


async def _hold(db: Database, ws, order: dict, reason: str, text: str, alert) -> str:
    await _set(db, ws, order["id"], status="held", held_reason=reason, error=text[:300])
    await alert(f"order {str(order['id'])[:8]} for {order['e164']} is held: {text}")
    return "held"


def purchase_cost(price: numbers.NumberPrice, order: dict) -> Decimal:
    """Rupees Vobiz takes from our wallet for the number: its setup + monthly fee, plus GST."""
    fees = Decimal((order["vobiz_setup_fee_paise"] or 0) + (order["vobiz_monthly_fee_paise"] or 0)) / 100
    return (fees * (1 + price.gst_percent / 100)).quantize(Decimal("0.01"))


def wallet_needed(price: numbers.NumberPrice, order: dict, keep: Decimal) -> Decimal:
    """Rupees our Vobiz wallet must hold before a purchase: its cost, plus what must stay in it
    (wallets.purchase_floor: the floor and the renewals due soon)."""
    return purchase_cost(price, order) + keep


async def process(db: Database, vobiz: Vobiz, price: numbers.NumberPrice, order_id, ws, alert, *,
                  settle_s: float = SETTLE_S, attach_tries: int = ATTACH_TRIES, attach_wait_s: float = ATTACH_WAIT_S,
                  retry_held: bool = False) -> str:
    """Takes the order as far as it can go; returns its status. Never sends a purchase twice."""
    order = await _order(db, ws, order_id)
    if order is None:
        return "missing"
    e164 = order["e164"]
    if order["status"] == "held" and retry_held:
        # An admin asked: a wallet hold goes back to the wallet check; an unclear one is checked.
        order["status"] = "paid" if order["held_reason"] == "wallet" else "buying"

    if order["status"] == "paid":
        try:
            wallet = await vobiz.reader.wallet()
            due = wallets.renewals_of(await vobiz.reader.owned_numbers(), 1 + price.gst_percent / 100)
        except VobizError as exc:
            return await _hold(db, ws, order, "wallet", f"our Vobiz wallet or number list could not be read: {exc}", alert)
        rules = vobiz.wallet_rules
        keep = wallets.purchase_floor(rules, due, datetime.now(wallets.INDIA).date())
        need = wallet_needed(price, order, keep)
        if wallet.currency not in ("INR", "") or wallet.available < need:
            return await _hold(db, ws, order, "wallet", f"our Vobiz wallet has ₹{wallet.available}, ₹{need} is needed "
                               f"(₹{purchase_cost(price, order)} setup + month + GST, and ₹{keep} kept: the "
                               f"₹{rules.floor_rupees} floor and our numbers' renewals due in {rules.renewal_days} days): "
                               "top it up, then ./deploy.sh numbers-admin recheck", alert)
        await _set(db, ws, order_id, status="buying", held_reason="", error="")  # before the request: never resent
        try:
            await vobiz.writer.purchase(e164)
        except NotInInventory:
            await refund(db, ws, order, "no longer for sale at Vobiz")
            return "refunded"
        except VobizError as exc:
            log.warning("numbers: purchase of %s for order %s: %s; checking our number list", e164,
                        str(order_id)[:8], exc)
            if isinstance(exc, Unclear):
                await asyncio.sleep(settle_s)
            order["status"] = "buying"
        else:
            order["status"] = "verified"

    if order["status"] == "buying":
        try:
            mine = await vobiz.reader.owned_one(e164)
        except VobizError as exc:
            return await _hold(db, ws, order, "unclear", f"the purchase may or may not have gone through, and our "
                               f"number list could not be read ({exc}): check it, then numbers-admin recheck", alert)
        if mine is None:
            await refund(db, ws, order, "not bought: not in our Vobiz number list")
            return "refunded"
        order["status"] = "verified"

    if order["status"] == "verified":
        await _set(db, ws, order_id, status="bought", held_reason="", error="", bought_at=datetime.now(INDIA))
        await _activity(db, ws, "number.purchased", pretty(e164), "bought from Vobiz")
        log.info("numbers: %s bought for order %s", e164, str(order_id)[:8])
        order["status"] = "bought"

    if order["status"] == "bought":
        problem = ""
        for attempt in range(attach_tries):
            try:
                await vobiz.writer.attach(e164, vobiz.app_id)
                problem = ""
                break
            except VobizError as exc:
                problem = str(exc)
                if attempt + 1 < attach_tries:
                    await asyncio.sleep(attach_wait_s)
        if problem:
            await _set(db, ws, order_id, error=f"not on our Vobiz Application yet: {problem}"[:300])
            await alert(f"order {str(order_id)[:8]}: {e164} is bought but not on the Application: {problem}")
            return "bought"
        async with db.workspace(ws, None) as q:
            await q.one("SELECT complete_number_order(%(id)s, %(app)s, %(today)s) AS number_id, %(ws)s::uuid AS ws",
                        id=order_id, app=vobiz.app_id, today=today())
            employee = await q.one("SELECT e.name FROM number_orders o JOIN employees e ON e.workspace_id = o.workspace_id"
                                   " AND e.id = o.employee_id WHERE o.workspace_id = %(ws)s AND o.id = %(id)s", id=order_id)
        await _activity(db, ws, "number.bought", pretty(e164),
                        f"answered by {employee['name']}" if employee else "ready")
        log.info("numbers: %s is live for order %s", e164, str(order_id)[:8])
        return "assigned"
    return order["status"]


async def resume(db: Database, vobiz: Vobiz, price_of, alert) -> int:
    """After a restart: carries on with every order left 'paid', 'buying' or 'bought'."""
    async with db.identity() as q:
        rows = await q.all("SELECT * FROM open_number_orders()")
    for row in rows:
        try:
            price = price_of()
            if price is None:
                await alert(f"order {str(row['id'])[:8]} not resumed: pricing.json is unusable")
                continue
            await process(db, vobiz, price, row["id"], row["workspace_id"], alert)
        except Exception as exc:  # noqa: BLE001 - one order must not stop the others
            log.warning("numbers: order %s not resumed: %s: %s", str(row["id"])[:8], type(exc).__name__, str(exc)[:200])
    return len(rows)


async def order_view(db: Database, session: Session, order_id: str) -> dict | None:
    try:
        oid = uuid.UUID(order_id)
    except ValueError:
        return None
    async with db.workspace(session.workspace_id, session.user_id) as q:
        order = await q.one("SELECT o.id, o.e164, o.status, o.monthly_price_paise, o.setup_price_paise, o.created_at,"
                            " e.name AS employee FROM number_orders o"
                            " LEFT JOIN employees e ON e.workspace_id = o.workspace_id AND e.id = o.employee_id"
                            " WHERE o.workspace_id = %(ws)s AND o.id = %(id)s", id=oid)
    if order is None:
        return None
    order["title"], order["text"] = STATUS_TEXT.get(order["status"], ("", ""))
    order["working"] = order["status"] in ("paid", "buying", "bought")
    return order
