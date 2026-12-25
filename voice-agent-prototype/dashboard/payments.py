"""Paying for credits online: Razorpay Standard Checkout on Numbers & credits (the payments track, 21 Dec 2026).

    razorpay = Razorpay(settings.razorpay_key_id, settings.razorpay_key_secret)
    order = await start(db, razorpay, session, prices, minutes, number)      # POST /billing/pay
    ...the page opens Razorpay's checkout with order["order_id"]; the person pays...
    done = await confirm(db, razorpay, session, prices, order_id, payment_id, signature, today, ip)
                                                                             # POST /billing/pay/verify

1. start    The amount is worked out here, never taken from the page: the cart's minutes at pricing.json's
            one price a minute, plus the first month (setup and rent) of a number for sale when one is in
            the cart, priced fresh from Vobiz by the caller. At least ₹1 (Razorpay's least) and
            pricing.json's min_topup; at most MAX_PAISE. Razorpay makes the order (POST /v1/orders) and it
            is kept in payment_orders (migrations/0045), status 'created'.
2. confirm  Razorpay's signature, HMAC-SHA256 of "<order_id>|<payment_id>" with the key secret, must match,
            or nothing is credited. Then Razorpay is asked for the payment itself: it must be this order's,
            for its amount, in rupees, and captured (an authorized one is captured here; one that failed is
            refused). Then, in one transaction, credit_razorpay_payment() writes the top-up (and at cost
            its fee), marks the order paid and takes any number rent now covered, and Activity says
            "Credits added". A payment confirmed twice is credited once.

Only the key id reaches the page. The secret signs nothing the page sees and stays in the dashboard's
environment (RAZORPAY_KEY_SECRET, dashboard/config.py).

3. webhook  A payment whose page was closed before step 2 is still credited: Razorpay calls
            POST /razorpay/webhook (payment.captured, order.paid), signed with RAZORPAY_WEBHOOK_SECRET
            (X-Razorpay-Signature, HMAC-SHA256 of the raw body). The payment must be captured, for its
            order's amount; then the same credit_razorpay_payment() credits it, once, whichever of the page
            and the webhook comes first. Without the webhook secret, such a payment waits for
            ./deploy.sh add-credits.
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import date

import httpx
import psycopg

from dashboard.auth import Session
from dashboard.db import Database
from voice_agent import pricing
from voice_agent.pricing import rupees

log = logging.getLogger(__name__)
API = "https://api.razorpay.com/v1"
TIMEOUT_S = 15.0
LEAST_PAISE = 100  # Razorpay's smallest order: ₹1
MAX_PAISE = 5_00_000_00  # ₹5,00,000 a payment
MOST_MINUTES = 100_000
ORDER_ID_RE = re.compile(r"order_[A-Za-z0-9]{6,40}")
PAYMENT_ID_RE = re.compile(r"pay_[A-Za-z0-9]{6,40}")
SIGNATURE_RE = re.compile(r"[0-9a-f]{64}")
REFUSALS = {
    "no_order": "We don’t have that payment on record. Reload the page and try again.",
    "paid_other": "This order was already paid. Reload the page to see your balance.",
}


class PayRefused(Exception):
    """Nothing was credited; the message is for the person paying, status for the page."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


class GatewayError(Exception):
    """Razorpay refused a request or could not be reached. auth: it refused our keys."""

    def __init__(self, message: str, *, auth: bool = False) -> None:
        super().__init__(message)
        self.auth = auth


@dataclass(frozen=True)
class Razorpay:
    """Razorpay's REST API, with our keys (HTTP basic auth). transport: httpx.MockTransport in tests."""
    key_id: str
    key_secret: str
    transport: httpx.AsyncBaseTransport | None = None

    def __repr__(self) -> str:  # never the secret
        return f"Razorpay({self.key_id!r})"

    async def _call(self, method: str, path: str, body: dict | None = None) -> dict:
        try:
            async with httpx.AsyncClient(base_url=API, auth=(self.key_id, self.key_secret), timeout=TIMEOUT_S,
                                         transport=self.transport) as client:
                r = await client.request(method, path, json=body)
        except httpx.HTTPError as exc:
            raise GatewayError(f"{method} {path}: {type(exc).__name__}") from None
        if r.status_code == 401:
            raise GatewayError(f"{method} {path}: Razorpay refused our keys (401)", auth=True)
        if r.status_code >= 400:
            try:
                why = r.json().get("error", {}).get("description", "")
            except ValueError:
                why = ""
            raise GatewayError(f"{method} {path}: {r.status_code} {why[:200]}")
        try:
            return r.json()
        except ValueError:
            raise GatewayError(f"{method} {path}: an answer that isn't JSON") from None

    async def create_order(self, amount_paise: int, receipt: str, notes: dict[str, str]) -> dict:
        return await self._call("POST", "/orders", {"amount": amount_paise, "currency": "INR",
                                                     "receipt": receipt, "notes": notes})

    async def payment(self, payment_id: str) -> dict:
        return await self._call("GET", f"/payments/{payment_id}")

    async def capture(self, payment_id: str, amount_paise: int) -> dict:
        return await self._call("POST", f"/payments/{payment_id}/capture",
                                {"amount": amount_paise, "currency": "INR"})

    def signature_ok(self, order_id: str, payment_id: str, signature: str) -> bool:
        """Razorpay's checkout signature: HMAC-SHA256 of "<order_id>|<payment_id>" with the key secret, in hex."""
        expected = hmac.new(self.key_secret.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, signature)


def least_credit(prices: pricing.Pricing, testing: bool = False) -> int:
    """The least credit (paise) one payment may buy: pricing.json's min_topup, or ₹1 (Razorpay's least) for a
    workspace in PAY_TEST_WORKSPACES, trying Pay with real money."""
    return LEAST_PAISE if testing else max(LEAST_PAISE, prices.min_topup)


def amount_of(prices: pricing.Pricing | None, minutes_text: str, number_paise: int = 0, amount_text: str = "",
              testing: bool = False) -> tuple[int, int]:
    """(minutes, paise) for the cart, or PayRefused: a pack's minutes at one price a minute, or the owner's own
    amount in whole rupees (amount_text; minutes is then the whole minutes it covers, for the record), plus a
    number's first month. testing: PAY_TEST_WORKSPACES, from ₹1."""
    if prices is None or not prices.one_rate:
        raise PayRefused("Paying online isn’t available for your rates yet. Contact us to add credits.", 409)
    rate = prices.one_rate
    least_paise = least_credit(prices, testing)
    amount = (amount_text or "").strip().removeprefix("₹").replace(",", "").strip()
    if amount and not (minutes_text or "").strip():  # a pack's minutes, when sent, win over the amount box
        if not amount.isdigit() or not least_paise <= int(amount) * 100 <= MOST_MINUTES * rate:
            raise PayRefused(f"Type an amount of at least {rupees(least_paise)}, in whole rupees.")
        credit = int(amount) * 100
        minutes = credit // rate
    else:
        least = max(1, -(-least_paise // rate))
        text = (minutes_text or "").strip()
        if not text.isdigit() or not least <= int(text) <= MOST_MINUTES:
            raise PayRefused(f"Pick at least {least:,} minutes ({rupees(least * rate)}).")
        minutes = int(text)
        credit = minutes * rate
    paise = credit + max(0, number_paise)
    if paise < least_paise:
        raise PayRefused(f"The least you can pay is {rupees(least_paise)}.")
    if paise > MAX_PAISE:
        raise PayRefused(f"One payment can be at most {rupees(MAX_PAISE)}. Pick fewer minutes.")
    return minutes, paise


async def start(db: Database, razorpay: Razorpay, session: Session, prices: pricing.Pricing | None,
                minutes_text: str, number: tuple[str, int] | None = None, amount_text: str = "",
                testing: bool = False) -> dict:
    """Makes the Razorpay order for the cart and keeps it. number: (e164, its first month in paise), priced
    by the caller from Vobiz. amount_text: the owner's own amount in rupees, in place of minutes. testing:
    the workspace is in PAY_TEST_WORKSPACES (from ₹1). Returns what the page's checkout needs, the key id
    but never the secret."""
    minutes, paise = amount_of(prices, minutes_text, number[1] if number else 0, amount_text, testing)
    credit_paise = paise - (number[1] if number else 0)
    _, fee = pricing.topup_split(prices, paise)
    receipt = f"cv_{secrets.token_hex(8)}"  # Razorpay allows 40 characters
    notes = {"workspace": str(session.workspace_id), "minutes": str(minutes)}
    if number:
        notes["number"] = number[0]
    try:
        made = await razorpay.create_order(paise, receipt, notes)
    except GatewayError as exc:
        log.error("payments: Razorpay order not made: %s", exc)
        if exc.auth:
            raise PayRefused("Online payment isn’t set up right on our side. Please contact us.", 502) from None
        raise PayRefused("We couldn’t reach our payment provider. Please try again in a minute.", 502) from None
    order_id = str(made.get("id", ""))
    if not ORDER_ID_RE.fullmatch(order_id) or made.get("amount") != paise or made.get("currency") != "INR":
        log.error("payments: Razorpay's order answer is not the order asked for: %r", {k: made.get(k) for k in
                                                                                      ("id", "amount", "currency")})
        raise PayRefused("We couldn’t start the payment. Please try again.", 502)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await q.execute("INSERT INTO payment_orders (workspace_id, razorpay_order_id, amount_paise, fee_paise, minutes,"
                        " number_e164, created_by) VALUES (%(ws)s, %(order)s, %(paise)s, %(fee)s, %(minutes)s,"
                        " %(number)s, %(user)s)", order=order_id, paise=paise, fee=fee, minutes=minutes,
                        number=number[0] if number else "", user=session.user_id)
    log.info("payments: order %s made, %s for %d minutes%s", order_id, rupees(paise), minutes,
             f" and {number[0]}" if number else "")
    return {"key": razorpay.key_id, "order_id": order_id, "amount": paise, "currency": "INR",
            "description": (f"{rupees(credit_paise)} of call credit" if minutes * prices.one_rate != credit_paise
                            or not (minutes_text or "").strip()
                            else f"{minutes:,} minutes of calls") + (" and a phone number" if number else "")}


async def confirm(db: Database, razorpay: Razorpay, session: Session, prices: pricing.Pricing | None,
                  order_id: str, payment_id: str, signature: str, today: date, ip: str | None) -> dict:
    """Credits a payment the checkout says succeeded, once it is proven, or PayRefused (nothing credited).
    Returns {"credited": False when it was credited already, "balance", "number": the cart's number or ""}."""
    order_id, payment_id, signature = ((x or "").strip() for x in (order_id, payment_id, signature))
    if not (order_id and payment_id and signature):
        raise PayRefused("The payment's details are missing. If money was taken, contact us with the time you paid.")
    if not (ORDER_ID_RE.fullmatch(order_id) and PAYMENT_ID_RE.fullmatch(payment_id) and SIGNATURE_RE.fullmatch(signature)):
        raise PayRefused("Those aren’t a payment's details.")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        order = await q.one("SELECT * FROM payment_orders WHERE workspace_id = %(ws)s AND razorpay_order_id = %(o)s",
                            o=order_id)
    if order is None:
        raise PayRefused(REFUSALS["no_order"], 404)
    if not razorpay.signature_ok(order_id, payment_id, signature):
        log.warning("payments: wrong signature for order %s, payment %s: not credited", order_id, payment_id)
        raise PayRefused("This payment couldn’t be confirmed, so no credits were added. If money was taken, "
                         "contact us with the time you paid.")
    if order["status"] != "paid":
        await _captured(razorpay, order, payment_id)
    try:
        credited, balance = await _credit(db, session.workspace_id, session.user_id,
                                          session.name or session.email or session.who or "Someone", order, payment_id,
                                          prices, today, ip, "Paid online (Razorpay)")
    except psycopg.errors.RaiseException as exc:
        reason = (exc.diag.message_primary or "").strip()
        log.warning("payments: order %s, payment %s not credited: %s", order_id, payment_id, reason)
        raise PayRefused(REFUSALS.get(reason, "This payment couldn’t be added. Please contact us."), 409) from None
    return {"credited": credited, "balance": balance, "number": order["number_e164"]}


async def _credit(db: Database, ws, user_id, actor: str, order: dict, payment_id: str, prices: pricing.Pricing | None,
                  today: date, ip: str | None, how: str) -> tuple[bool, int]:
    """(credited: False when this payment was credited already, the balance after), in one transaction:
    credit_razorpay_payment() and, when it credited, "Credits added" in Activity. Raises the function's
    psycopg.errors.RaiseException (no_order, paid_other)."""
    credit = order["amount_paise"] - order["fee_paise"]
    fee_note = (f"Callvilo fee, {prices.fee_percent}% of {rupees(order['amount_paise'])}"
                if prices is not None and order["fee_paise"] else f"Callvilo fee on {rupees(order['amount_paise'])}")
    async with db.workspace(ws, user_id) as q:
        row = await q.one("SELECT credit_razorpay_payment(%(o)s, %(p)s, %(note)s, %(fee_note)s, %(today)s, %(rent)s)"
                          " AS credited, %(ws)s::uuid AS ws", o=order["razorpay_order_id"], p=payment_id,
                          note=f"Paid online, Razorpay {payment_id}", fee_note=fee_note, today=today,
                          rent=prices.number_rent if prices is not None else None)
        if row["credited"]:
            await q.execute(
                "INSERT INTO activity_log (workspace_id, user_id, actor, action, target, after, ip)"
                " VALUES (%(ws)s, %(user)s, %(actor)s, 'credits.added', %(target)s, %(after)s, %(ip)s)",
                user=user_id, actor=actor[:120],
                target=f"+{rupees(credit)}" + (f" ({rupees(order['amount_paise'])} paid, "
                                               f"{rupees(order['fee_paise'])} fee)" if order["fee_paise"] else ""),
                after=how, ip=ip)
        balance = await q.one("SELECT coalesce(sum(amount_paise), 0) AS paise FROM credit_ledger WHERE workspace_id = %(ws)s")
    if row["credited"]:
        log.info("payments: %s credited from order %s (payment %s; %s)", rupees(credit), order["razorpay_order_id"],
                 payment_id, how)
    return bool(row["credited"]), int(balance["paise"])


async def _captured(razorpay: Razorpay, order: dict, payment_id: str) -> None:
    """Razorpay's own word that the payment is this order's, for its amount, and captured; captures an
    authorized one. PayRefused otherwise."""
    try:
        paid = await razorpay.payment(payment_id)
        if paid.get("order_id") != order["razorpay_order_id"] or paid.get("amount") != order["amount_paise"] \
                or paid.get("currency") != "INR":
            log.error("payments: payment %s is not order %s's amount: %r", payment_id, order["razorpay_order_id"],
                      {k: paid.get(k) for k in ("order_id", "amount", "currency", "status")})
            raise PayRefused("This payment doesn’t match your order, so no credits were added. Please contact us.")
        if paid.get("status") == "authorized":
            paid = await razorpay.capture(payment_id, order["amount_paise"])
    except GatewayError as exc:
        log.error("payments: payment %s not checked with Razorpay: %s", payment_id, exc)
        raise PayRefused("We couldn’t check the payment with our provider just now, so the credits aren’t added "
                         "yet. Contact us with the time you paid and we’ll add them.", 502) from None
    if paid.get("status") != "captured":
        log.warning("payments: payment %s is %r, not captured: not credited", payment_id, paid.get("status"))
        raise PayRefused("The payment didn’t go through, so no credits were added. Please try again.")


# ---------------------------------------------------------------------- receipts

METHODS = {"upi": "UPI", "card": "Card", "netbanking": "Net banking", "wallet": "Wallet", "emi": "EMI",
           "paylater": "Pay later", "cardless_emi": "Cardless EMI", "bank_transfer": "Bank transfer"}


async def receipt(db: Database, session: Session, payment_id: str) -> dict | None:
    """A paid order of the session's workspace, by its Razorpay payment id, for its receipt (Credit history's
    Receipt link): the order, the workspace's name and city, and who started the payment. None when there is none."""
    payment_id = (payment_id or "").strip()
    if not PAYMENT_ID_RE.fullmatch(payment_id):
        return None
    async with db.workspace(session.workspace_id, session.user_id) as q:
        return await q.one(
            "SELECT o.*, w.name AS workspace_name, w.city, u.name AS by_name, u.email AS by_email"
            " FROM payment_orders o JOIN workspaces w ON w.id = o.workspace_id"
            " LEFT JOIN users u ON u.id = o.created_by"
            " WHERE o.workspace_id = %(ws)s AND o.razorpay_payment_id = %(p)s AND o.status = 'paid'", p=payment_id)


def receipt_number(order: dict) -> str:
    """The receipt's number: the day it was paid and the start of the order's own id, e.g. CV-20261225-4F2A9C."""
    return f"CV-{order['paid_at']:%Y%m%d}-{str(order['id']).replace('-', '')[:6].upper()}"


def method_label(paid: dict) -> str:
    """How Razorpay says it was paid, for the receipt: "UPI", "Card ending 4242", "Net banking (HDFC)"; "" unknown.
    Never the UPI id or a full card number."""
    method = str(paid.get("method") or "")
    label = METHODS.get(method, "")
    card = paid.get("card") if isinstance(paid.get("card"), dict) else {}
    last4 = str(card.get("last4") or "")
    if method == "card" and re.fullmatch(r"[0-9]{4}", last4):
        network = str(card.get("network") or "").strip()
        return f"{network + ' card' if re.fullmatch(r'[A-Za-z ]{2,30}', network) else 'Card'} ending {last4}"
    extra = str(paid.get("bank") or paid.get("wallet") or "")
    if method in ("netbanking", "wallet") and re.fullmatch(r"[A-Za-z0-9_]{2,20}", extra):
        return f"{label} ({extra.upper() if method == 'netbanking' else extra.title()})"
    return label


# ---------------------------------------------------------------------- the webhook

def webhook_signed(secret: str, body: bytes, header: str | None) -> bool:
    """Whether X-Razorpay-Signature is the HMAC-SHA256, in hex, of the raw body under the webhook secret."""
    if not secret or not header:
        return False
    expected = hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), header.strip().lower().encode())


async def on_webhook(db: Database, payload: dict, prices: pricing.Pricing | None, today: date) -> tuple[str, str]:
    """A signed webhook from Razorpay: payment.captured or order.paid credits the payment's order, if it is
    one of ours and still unpaid (the page may have confirmed it first: then nothing more is done). Returns
    (what happened, for the journal, "" when nothing; an alert for us, "" when none). Anything Razorpay
    sending again can't fix is answered as handled, so it is not sent again; the database being down
    raises, so Razorpay tries again later."""
    event = payload.get("event") if isinstance(payload, dict) else None
    if event not in ("payment.captured", "order.paid"):
        return "", ""
    try:
        paid = payload["payload"]["payment"]["entity"]
    except (KeyError, TypeError):
        return "", f"Razorpay {event} with no payment in it: ignored"
    payment_id, order_id = str(paid.get("id") or ""), str(paid.get("order_id") or "")
    if not (PAYMENT_ID_RE.fullmatch(payment_id) and ORDER_ID_RE.fullmatch(order_id)):
        return f"{event} {payment_id or '?'}: not a payment of an order, ignored", ""
    async with db.identity() as q:
        found = await q.one("SELECT payment_order_workspace(%(o)s) AS ws", o=order_id)
    ws = found["ws"] if found else None
    if ws is None:
        return f"{event} {payment_id}: order {order_id} isn't one of ours, ignored", ""
    async with db.workspace(ws, None) as q:
        order = await q.one("SELECT * FROM payment_orders WHERE workspace_id = %(ws)s AND razorpay_order_id = %(o)s",
                            o=order_id)
    if paid.get("status") != "captured" or paid.get("amount") != order["amount_paise"] or paid.get("currency") != "INR":
        return "", (f"Razorpay {event}: payment {payment_id} of order {order_id} is {paid.get('status')!r},"
                    f" {paid.get('amount')} {paid.get('currency')}, not the order's {order['amount_paise']} INR"
                    " captured: not credited. Check it in the Razorpay dashboard.")
    try:
        credited, _ = await _credit(db, ws, order["created_by"], "Callvilo", order, payment_id, prices, today, None,
                                    "Paid online (Razorpay), confirmed by Razorpay")
    except psycopg.errors.RaiseException as exc:
        reason = (exc.diag.message_primary or "").strip()
        return "", (f"Razorpay {event}: payment {payment_id} of order {order_id} not credited ({reason}): the order"
                    " was paid by another payment. Refund one of them from the Razorpay dashboard.")
    return (f"{event} {payment_id}: order {order_id} credited" if credited
            else f"{event} {payment_id}: order {order_id} was credited already"), ""

