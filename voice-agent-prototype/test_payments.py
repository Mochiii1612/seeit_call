"""Paying for credits online (dashboard/payments.py, migrations/0045): Razorpay's keys in the settings, the
order priced on the server, the checkout's signature, the payment checked with Razorpay before anything is
credited, credited once, and the Numbers & credits page's Pay button and Content-Security-Policy. Razorpay
is faked (httpx.MockTransport): no network, no money. Needs the laptop's Postgres (dev/compose.yaml); makes
and drops its own database.

    python test_payments.py
"""

import asyncio
import base64
import hashlib
import hmac
import json
import secrets
import sys
import tempfile
import uuid
import warnings
from datetime import date
from pathlib import Path

from call_fakes import REAL_PRICING, FakeLLM  # noqa: F401,E402  (sets fake keys first)

import httpx  # noqa: E402
import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import number_buy, numbers, payments  # noqa: E402
from dashboard.auth import Session  # noqa: E402
from dashboard.config import ConfigError, load_dashboard_settings  # noqa: E402
from dashboard.db import Database  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.vobiz_api import MockVobiz, Vobiz  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import ORIGIN, SECRET, settings, sign_in  # noqa: E402
from voice_agent import pricing  # noqa: E402

KEY_ID = "rzp_test_FakeKey12345"  # made up: Razorpay is faked below
KEY_SECRET = "FakeSecret0123456789abcd"
KEYS = {"RAZORPAY_KEY_ID": KEY_ID, "RAZORPAY_KEY_SECRET": KEY_SECRET}
HOOK_SECRET = "Fake-webhook-secret-42"
failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def sign(order_id: str, payment_id: str, secret: str = KEY_SECRET) -> str:
    return hmac.new(secret.encode(), f"{order_id}|{payment_id}".encode(), hashlib.sha256).hexdigest()


class FakeRazorpay:
    """Razorpay's orders and payments API in memory, behind httpx.MockTransport."""

    def __init__(self) -> None:
        self.orders: dict[str, dict] = {}
        self.payments: dict[str, dict] = {}
        self.calls: list[tuple[str, str]] = []
        self.refuse_keys = False
        self.down = False

    def client(self) -> payments.Razorpay:
        return payments.Razorpay(KEY_ID, KEY_SECRET, transport=httpx.MockTransport(self.handle))

    def handle(self, request: httpx.Request) -> httpx.Response:
        self.calls.append((request.method, request.url.path))
        if self.down:
            raise httpx.ConnectError("down", request=request)
        expected = "Basic " + base64.b64encode(f"{KEY_ID}:{KEY_SECRET}".encode()).decode()
        if self.refuse_keys or request.headers.get("authorization") != expected:
            return httpx.Response(401, json={"error": {"code": "BAD_REQUEST_ERROR", "description": "Authentication failed"}})
        path = request.url.path
        if request.method == "POST" and path == "/v1/orders":
            body = json.loads(request.content)
            order = {"id": "order_" + secrets.token_hex(7), "amount": body["amount"], "currency": body["currency"],
                     "receipt": body["receipt"], "notes": body["notes"], "status": "created"}
            self.orders[order["id"]] = order
            return httpx.Response(200, json=order)
        if path.startswith("/v1/payments/"):
            pid = path.split("/")[3]
            paid = self.payments.get(pid)
            if paid is None:
                return httpx.Response(400, json={"error": {"description": "The id provided does not exist"}})
            if request.method == "POST" and path.endswith("/capture"):
                paid["status"] = "captured"
            return httpx.Response(200, json=paid)
        return httpx.Response(404, json={"error": {"description": "no such route"}})

    def pay(self, order_id: str, *, status: str = "captured", amount: int | None = None) -> str:
        """A payment of the order, as the checkout would make it; its id."""
        pid = "pay_" + secrets.token_hex(7)
        order = self.orders[order_id]
        self.payments[pid] = {"id": pid, "order_id": order_id, "amount": order["amount"] if amount is None else amount,
                              "currency": "INR", "status": status}
        return pid


def config() -> None:
    print("the settings")
    base = {"CALLVILO_ENV": "development", "DATABASE_URL": "postgresql:///x", "CALLVILO_SECRET": SECRET}
    on = load_dashboard_settings({**base, **KEYS})
    check("both keys: Pay is on", on.pay_on and on.razorpay_key_id == KEY_ID)
    check("the secret is not in the settings' repr", KEY_SECRET not in repr(on))
    check("neither: Pay is off", not load_dashboard_settings(base).pay_on)
    ws_id = "0b5e7c1a-2f4d-4e8a-9c3b-1d2e3f4a5b6c"
    check("PAY_TEST_WORKSPACES: workspace ids, from ₹1",
          load_dashboard_settings({**base, "PAY_TEST_WORKSPACES": f" {ws_id.upper()} ,"}).pay_test_workspaces == {ws_id})
    try:
        load_dashboard_settings({**base, "PAY_TEST_WORKSPACES": "my-workspace"})
        check("PAY_TEST_WORKSPACES refuses what isn't a workspace id", False)
    except ConfigError:
        check("PAY_TEST_WORKSPACES refuses what isn't a workspace id", True)
    for label, extra in (("only the key id", {"RAZORPAY_KEY_ID": KEY_ID}),
                         ("only the secret", {"RAZORPAY_KEY_SECRET": KEY_SECRET}),
                         ("a key id that isn't one", {**KEYS, "RAZORPAY_KEY_ID": "key_123456789"}),
                         ("a secret that isn't one", {**KEYS, "RAZORPAY_KEY_SECRET": "short"}),
                         ("a test key in production", {**KEYS, "CALLVILO_ENV": "production", "CALLVILO_SECRET": "s" * 40,
                                                       "OTP_SENDER": "disabled"})):
        try:
            load_dashboard_settings({**base, **extra})
            check(f"refused: {label}", False)
        except ConfigError as exc:
            check(f"refused: {label}", KEY_SECRET not in str(exc))
    check("a Razorpay client's repr has no secret", KEY_SECRET not in repr(payments.Razorpay(KEY_ID, KEY_SECRET)))

    print("\nthe signature")
    rp = payments.Razorpay(KEY_ID, KEY_SECRET)
    good = sign("order_abc123", "pay_def456")
    check("HMAC-SHA256 of order_id|payment_id with the secret", rp.signature_ok("order_abc123", "pay_def456", good))
    check("refused: another payment's", not rp.signature_ok("order_abc123", "pay_def457", good))
    check("refused: signed with another secret",
          not rp.signature_ok("order_abc123", "pay_def456", sign("order_abc123", "pay_def456", "x" * 24)))

    print("\nthe amount, worked out on the server")
    prices = pricing.load_pricing()
    check("minutes at one price a minute", payments.amount_of(prices, "250") == (250, 250 * prices.one_rate))
    check("plus a number's first month", payments.amount_of(prices, "100", 74900) == (100, 100 * prices.one_rate + 74900))
    check("your own amount in rupees: ₹150 is ₹150 of credit, 30 whole minutes on the order",
          payments.amount_of(prices, "", 0, "150") == (150 // 5 if prices.one_rate == 500 else 15000 // prices.one_rate, 15000))
    check("  ₹153: ₹153 exactly, not rounded to minutes", payments.amount_of(prices, "", 0, "153")[1] == 15300)
    check("  with a number's first month", payments.amount_of(prices, "", 74900, "200")[1] == 20000 + 74900)
    check("  a pack's minutes win over the amount box", payments.amount_of(prices, "250", 0, "150")[1] == 250 * prices.one_rate)
    check("  a test workspace (PAY_TEST_WORKSPACES) may pay ₹1", payments.amount_of(prices, "", 0, "1", testing=True) == (0, 100))
    for label, text, testing in (("under ₹100 for a customer", "99", False), ("₹0 even for a test workspace", "0", True),
                                 ("not whole rupees", "150.50", False), ("not a number", "abc", False),
                                 ("negative", "-5", False), ("over one payment's most", "50000001", False)):
        try:
            payments.amount_of(prices, "", 0, text, testing=testing)
            check(f"refused: own amount {label}", False)
        except payments.PayRefused as exc:
            check(f"refused: own amount {label}", exc.status == 400 and "whole rupees" in str(exc))
    for label, text in (("under the least top-up", "19"), ("not a number", "abc"), ("negative", "-5"),
                        ("over one payment's most", "100001"), ("nothing", "")):
        try:
            payments.amount_of(prices, text)
            check(f"refused: {label}", False)
        except payments.PayRefused as exc:
            check(f"refused: {label}", exc.status == 400)


class World:
    def __init__(self, urls) -> None:
        self.urls = urls
        self.phone = 9800000200

    def admin(self):
        return psycopg.connect(self.urls.admin, autocommit=True)

    def workspace(self) -> dict:
        self.phone += 1
        ws = uuid.uuid4()
        with self.admin() as a:
            user = a.execute("INSERT INTO users (phone, name) VALUES (%s, 'Asha Rao') RETURNING id",
                             (f"+91{self.phone}",)).fetchone()[0]
            a.execute("INSERT INTO workspaces (id, name) VALUES (%s, %s)", (ws, f"Shop {self.phone}"))
            a.execute("INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'owner')", (ws, user))
        return {"ws": ws, "user": user, "phone": str(self.phone)}

    def member(self, ws, role: str) -> str:
        self.phone += 1
        with self.admin() as a:
            user = a.execute("INSERT INTO users (phone) VALUES (%s) RETURNING id", (f"+91{self.phone}",)).fetchone()[0]
            a.execute("INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, %s)", (ws, user, role))
        return str(self.phone)

    def balance(self, ws) -> int:
        with self.admin() as a:
            return a.execute("SELECT coalesce(sum(amount_paise), 0) FROM credit_ledger WHERE workspace_id = %s",
                             (ws,)).fetchone()[0]

    def rows(self, sql: str, *args) -> list[tuple]:
        with self.admin() as a:
            return a.execute(sql, args).fetchall()


def post(client: TestClient, path: str, data: dict, *, csrf: bool = True):
    body = {**data, **({"csrf": client.cookies.get("cv_csrf")} if csrf else {})}
    return client.post(path, data=body, headers={"origin": ORIGIN})


def pages(world: World) -> None:
    sender = FakeSender()
    fake = FakeRazorpay()
    w = world.workspace()
    ws = w["ws"]
    prices = pricing.load_pricing()

    print("\nthe Numbers & credits page")
    with TestClient(create_app(settings(world.urls.dashboard), sender=sender), follow_redirects=False) as off:
        sign_in(off, sender, world.member(ws, "manager"))  # the owner signs in below: one code each 30 s
        r = off.get("/billing")
        check("no keys: Pay stays off, saying payment is coming soon", 'id="pay"' in r.text and "disabled" in
              r.text.split('id="pay"')[0][-200:] + r.text.split('id="pay"')[1][:120] and "coming soon" in r.text
              and "checkout.razorpay.com" not in r.text, r.text[-300:])
        check("and the page loads nothing from Razorpay", "razorpay" not in r.headers["content-security-policy"])
        check("POST /billing/pay is not there", post(off, "/billing/pay", {"minutes": "250"}).status_code == 404)

    def app():  # an app runs once
        return create_app(settings(world.urls.dashboard, **KEYS), sender=sender, razorpay=fake.client())

    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, w["phone"])
        r = client.get("/billing")
        csp = r.headers["content-security-policy"]
        check("keys set: Pay is on, with Razorpay's checkout script", "data-pay" in r.text
              and '<script src="https://checkout.razorpay.com/v1/checkout.js" defer></script>' in r.text
              and "coming soon" not in r.text.split('id="add-credits"')[-1], r.text[-400:])
        check("the page has no secret", KEY_SECRET not in r.text)
        check("its CSP lets in Razorpay's script, frame and reports, and still 'self'",
              "script-src 'self' https://checkout.razorpay.com https://api.razorpay.com" in csp
              and "frame-src 'self' https://api.razorpay.com" in csp
              and "connect-src 'self' https://api.razorpay.com https://lumberjack.razorpay.com" in csp
              and "style-src 'self';" in csp and "frame-ancestors 'none'" in csp, csp)
        check("other pages keep the CSP as it was", "razorpay" not in client.get("/settings").headers["content-security-policy"])

        print("\nPOST /billing/pay: the order")
        check("refused without the form's token (403)", post(client, "/billing/pay", {"minutes": "250"}, csrf=False).status_code == 403)
        r = post(client, "/billing/pay", {"minutes": "5"})
        check("refused: too few minutes (400), and Razorpay isn't asked", r.status_code == 400 and not fake.calls
              and "at least" in r.json()["error"], r.text)
        r = post(client, "/billing/pay", {"minutes": "250", "amount": "100"})
        order = r.json()
        check("an order for 250 minutes at ₹5: ₹1,250, priced here (an amount sent is ignored)",
              r.status_code == 200 and order["amount"] == 125000 and order["currency"] == "INR"
              and order["key"] == KEY_ID and fake.orders[order["order_id"]]["amount"] == 125000, r.text)
        check("the answer has no secret", KEY_SECRET not in r.text)
        kept = world.rows("SELECT amount_paise, minutes, status, number_e164 FROM payment_orders WHERE razorpay_order_id = %s",
                          order["order_id"])
        check("the order is kept: 'created'", kept == [(125000, 250, "created", "")], kept)
        r = post(client, "/billing/pay", {"minutes": "", "amount": "153"})
        check("your own amount: an order for ₹153 exactly, 30 whole minutes kept on it, described as credit",
              r.status_code == 200 and r.json()["amount"] == 15300 and r.json()["description"] == "₹153 of call credit"
              and world.rows("SELECT minutes FROM payment_orders WHERE razorpay_order_id = %s", r.json()["order_id"]) == [(30,)],
              r.text)
        r = post(client, "/billing/pay", {"minutes": "", "amount": "1"})
        check("₹1 refused for a workspace that isn't a test one", r.status_code == 400 and "₹100" in r.json()["error"], r.text)
        page = client.get("/billing?amount=153").text
        check("the cart keeps your amount: ₹153, about 30 min, total ₹153",
              'name="amount"' in page and 'value="153"' in page and "about 30 min" in page
              and '<dd id="sum-total">₹153</dd>' in page, page[-300:])
        testing = create_app(settings(world.urls.dashboard, **KEYS, PAY_TEST_WORKSPACES=str(w["ws"])), sender=sender,
                             razorpay=fake.client())
        with TestClient(testing, follow_redirects=False, cookies=dict(client.cookies)) as tester:
            r = post(tester, "/billing/pay", {"minutes": "", "amount": "1"})
            check("a test workspace (PAY_TEST_WORKSPACES): a ₹1 order", r.status_code == 200 and r.json()["amount"] == 100, r.text)
            check("  its page says from ₹1", "any amount from ₹1." in tester.get("/billing").text)

        e164 = MockVobiz().numbers[0].e164
        mock = MockVobiz()
        _, quote = asyncio.run(number_buy.prepare(Vobiz(reader=mock, writer=mock), numbers.load_number_price(), e164))
        r = post(client, "/billing/pay", {"minutes": "100", "number": e164})
        check("with a number for sale: its first month is added", r.status_code == 200
              and r.json()["amount"] == 100 * prices.one_rate + quote.first_month, r.text)
        with_number = r.json()["order_id"]
        r = post(client, "/billing/pay", {"minutes": "100", "number": "+919999999999"})
        check("a number not for sale: refused (409), saying to remove it", r.status_code == 409
              and "Remove it" in r.json()["error"], r.text)

        fake.refuse_keys = True
        before = len(world.rows("SELECT 1 FROM payment_orders"))
        r = post(client, "/billing/pay", {"minutes": "250"})
        check("Razorpay refuses our keys: 502, and nothing kept", r.status_code == 502 and "set up right" in r.json()["error"]
              and len(world.rows("SELECT 1 FROM payment_orders")) == before, r.text)
        fake.refuse_keys, fake.down = False, True
        r = post(client, "/billing/pay", {"minutes": "250"})
        check("Razorpay can't be reached: 502, try again", r.status_code == 502 and "try again" in r.json()["error"], r.text)
        fake.down = False

        print("\nPOST /billing/pay/verify: crediting")
        oid = order["order_id"]
        start = world.balance(ws)
        r = post(client, "/billing/pay/verify", {"razorpay_order_id": oid, "razorpay_payment_id": ""})
        check("missing fields: 400, nothing credited", r.status_code == 400 and world.balance(ws) == start, r.text)
        pid = fake.pay(oid, status="authorized")
        r = post(client, "/billing/pay/verify", {"razorpay_order_id": oid, "razorpay_payment_id": pid,
                                                  "razorpay_signature": sign(oid, pid, "y" * 24)})
        check("a wrong signature: 400, nothing credited, Razorpay not even asked",
              r.status_code == 400 and world.balance(ws) == start and fake.payments[pid]["status"] == "authorized"
              and "couldn’t be confirmed" in r.json()["error"], r.text)
        other = fake.pay(oid, amount=100)
        r = post(client, "/billing/pay/verify", {"razorpay_order_id": oid, "razorpay_payment_id": other,
                                                  "razorpay_signature": sign(oid, other)})
        check("signed, but Razorpay says another amount: 400, nothing credited",
              r.status_code == 400 and world.balance(ws) == start, r.text)
        failed = fake.pay(oid, status="failed")
        r = post(client, "/billing/pay/verify", {"razorpay_order_id": oid, "razorpay_payment_id": failed,
                                                  "razorpay_signature": sign(oid, failed)})
        check("signed, but the payment failed: 400, nothing credited", r.status_code == 400 and world.balance(ws) == start
              and "didn’t go through" in r.json()["error"], r.text)

        good = {"razorpay_order_id": oid, "razorpay_payment_id": pid, "razorpay_signature": sign(oid, pid)}
        r = post(client, "/billing/pay/verify", good)
        check("proven: an authorized payment is captured, then ₹1,250 credited", r.status_code == 200
              and r.json()["credited"] and fake.payments[pid]["status"] == "captured"
              and world.balance(ws) == start + 125000 and r.json()["balance"] == start + 125000, r.text)
        check("and the page goes back to Numbers & credits, saying so", r.json()["next"] == "/billing?paid=1#ledger-title"
              and "Payment received" in client.get(r.json()["next"].split("#")[0]).text)
        ledger = world.rows("SELECT kind, amount_paise, payment_ref, actor, note FROM credit_ledger WHERE workspace_id = %s"
                            " AND actor = 'razorpay'", ws)
        check("one top-up row, with the payment's id", ledger == [("topup", 125000, pid, "razorpay",
                                                                  f"Paid online, Razorpay {pid}")], ledger)
        check("the order is 'paid' with it", world.rows("SELECT status, razorpay_payment_id FROM payment_orders"
                                                        " WHERE razorpay_order_id = %s", oid) == [("paid", pid)])
        act = world.rows("SELECT actor, target, after FROM activity_log WHERE workspace_id = %s AND action = 'credits.added'", ws)
        check("Activity: Credits added, by who paid", act == [("Asha Rao", "+₹1,250", "Paid online (Razorpay)")], act)

        print("\nthe receipt")
        page = client.get("/billing").text
        check("Credit history: the top-up has a Receipt link", f'href="/billing/receipts/{pid}" data-receipt' in page
              and 'id="receipt-dialog"' in page, page[-600:])
        fake.payments[pid].update(method="card", card={"last4": "4242", "network": "Visa"}, vpa="asha@okbank")
        r = client.get(f"/billing/receipts/{pid}")
        number = world.rows("SELECT 'CV-' || to_char(paid_at, 'YYYYMMDD') || '-' || upper(left(replace(id::text, '-', ''), 6))"
                            " FROM payment_orders WHERE razorpay_payment_id = %s", pid)[0][0]
        check("its page: Paid, the receipt number, ₹1,250, 250 minutes, who paid, how, the payment id",
              r.status_code == 200 and "Payment receipt" in r.text and number in r.text and "₹1,250" in r.text
              and "250 minutes of calls" in r.text and "Asha Rao" in r.text and "Visa card ending 4242, through Razorpay" in r.text
              and pid in r.text and "not a tax invoice" in r.text and "data-print" in r.text, r.text[-1500:])
        check("  never the UPI id or the key secret", "asha@okbank" not in r.text and KEY_SECRET not in r.text)
        part = client.get(f"/billing/receipts/{pid}", headers={"X-Part": "receipt"})
        check("X-Part: receipt gives the receipt alone, for the window over the page", part.status_code == 200
              and part.text.lstrip().startswith(("{#", "<article")) is not None and '<article class="receipt"' in part.text
              and "<html" not in part.text and "sidebar" not in part.text, part.text[:300])
        before = len(fake.calls)
        client.get(f"/billing/receipts/{pid}")
        check("  Razorpay is asked how it was paid once, then it is remembered", len(fake.calls) == before)
        check("an unknown payment id: 404", client.get("/billing/receipts/pay_UNKNOWN12345").status_code == 404)
        check("not a payment id: 404", client.get("/billing/receipts/order_ABC123456").status_code == 404)
        r = post(client, "/billing/pay/verify", good)
        check("confirmed again: credited once", r.status_code == 200 and not r.json()["credited"]
              and world.balance(ws) == start + 125000, r.text)
        again = fake.pay(oid)
        r = post(client, "/billing/pay/verify", {"razorpay_order_id": oid, "razorpay_payment_id": again,
                                                  "razorpay_signature": sign(oid, again)})
        check("a second payment of a paid order: refused (409), not credited", r.status_code == 409
              and world.balance(ws) == start + 125000, r.text)

        npid = fake.pay(with_number)
        r = post(client, "/billing/pay/verify", {"razorpay_order_id": with_number, "razorpay_payment_id": npid,
                                                  "razorpay_signature": sign(with_number, npid)})
        check("a cart with a number: credited, then on to buying it with the credits", r.status_code == 200
              and r.json()["next"].startswith("/numbers/buy?e164=%2B"), r.text)

    print("\nwho may pay")
    w2 = world.workspace()
    viewer = world.member(ws, "viewer")
    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, viewer)
        check("a viewer: 403", post(client, "/billing/pay", {"minutes": "250"}).status_code == 403)
        check("  nor its receipts (403)", client.get(f"/billing/receipts/{pid}").status_code == 403)
    with TestClient(app(), follow_redirects=False) as client:
        sign_in(client, sender, w2["phone"])
        spid = fake.pay(with_number)
        r = post(client, "/billing/pay/verify", {"razorpay_order_id": with_number, "razorpay_payment_id": spid,
                                                  "razorpay_signature": sign(with_number, spid)})
        check("another workspace's order: 404, nothing credited to either", r.status_code == 404
              and world.balance(w2["ws"]) == 0, r.text)
        check("another workspace's receipt: 404", client.get(f"/billing/receipts/{pid}").status_code == 404)


def hook_body(event: str, order_id: str, payment_id: str, amount: int, *, status: str = "captured") -> bytes:
    """A webhook as Razorpay sends it (the parts we read, and some we don't)."""
    entity = {"id": payment_id, "entity": "payment", "order_id": order_id, "amount": amount, "currency": "INR",
              "status": status, "method": "upi"}
    body = {"entity": "event", "account_id": "acc_Fake123", "event": event, "contains": ["payment"],
            "payload": {"payment": {"entity": entity}}, "created_at": 1766300000}
    if event == "order.paid":
        body["contains"].append("order")
        body["payload"]["order"] = {"entity": {"id": order_id, "amount": amount, "status": "paid"}}
    return json.dumps(body).encode()


def send_hook(client: TestClient, body: bytes, secret: str = HOOK_SECRET, signature: str | None = None):
    sig = signature if signature is not None else hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return client.post("/razorpay/webhook", content=body,
                       headers={"content-type": "application/json", "x-razorpay-signature": sig})


def webhook(world: World) -> None:
    print("\nthe webhook (payment.captured, order.paid)")
    base = {"CALLVILO_ENV": "development", "DATABASE_URL": "postgresql:///x", "CALLVILO_SECRET": SECRET}
    for label, extra in (("a webhook secret without the keys", {"RAZORPAY_WEBHOOK_SECRET": HOOK_SECRET}),
                         ("a webhook secret with a space", {**KEYS, "RAZORPAY_WEBHOOK_SECRET": "has a space in it"})):
        try:
            load_dashboard_settings({**base, **extra})
            check(f"refused: {label}", False)
        except ConfigError:
            check(f"refused: {label}", True)
    check("its secret is not in the settings' repr",
          HOOK_SECRET not in repr(load_dashboard_settings({**base, **KEYS, "RAZORPAY_WEBHOOK_SECRET": HOOK_SECRET})))

    sender = FakeSender()
    fake = FakeRazorpay()
    w = world.workspace()
    ws = w["ws"]

    def order(paise: int = 50000) -> str:
        oid = "order_" + secrets.token_hex(7)
        fake.orders[oid] = {"id": oid, "amount": paise, "currency": "INR"}
        with world.admin() as a:
            a.execute("INSERT INTO payment_orders (workspace_id, razorpay_order_id, amount_paise, minutes, created_by)"
                      " VALUES (%s, %s, %s, 100, %s)", (ws, oid, paise, w["user"]))
        return oid

    with TestClient(create_app(settings(world.urls.dashboard, **KEYS), sender=sender, razorpay=fake.client()),
                    follow_redirects=False) as off:
        check("no webhook secret: 404", send_hook(off, hook_body("payment.captured", "order_x1234567",
                                                                  "pay_x1234567", 100)).status_code == 404)

    app = create_app(settings(world.urls.dashboard, **KEYS, RAZORPAY_WEBHOOK_SECRET=HOOK_SECRET), sender=sender,
                     razorpay=fake.client())
    with TestClient(app, follow_redirects=False) as client:
        oid = order()
        pid = fake.pay(oid)
        body = hook_body("payment.captured", oid, pid, 50000)
        start = world.balance(ws)
        r = send_hook(client, body, secret="Another-secret-entirely")
        check("signed with another secret: 400, nothing credited", r.status_code == 400 and world.balance(ws) == start)
        check("no signature: 400", send_hook(client, body, signature="").status_code == 400)
        check("the body changed after signing: 400", send_hook(client, body[:-1] + b" }",
                                                               signature=hmac.new(HOOK_SECRET.encode(), body,
                                                                                  hashlib.sha256).hexdigest()).status_code == 400)

        r = send_hook(client, body)
        check("payment.captured, the page never came back: ₹500 credited", r.status_code == 200
              and world.balance(ws) == start + 50000, r.text)
        check("the order is 'paid' with the payment", world.rows("SELECT status, razorpay_payment_id FROM payment_orders"
                                                                 " WHERE razorpay_order_id = %s", oid) == [("paid", pid)])
        act = world.rows("SELECT actor, target, after FROM activity_log WHERE workspace_id = %s AND action = 'credits.added'", ws)
        check("Activity: Credits added by Callvilo, confirmed by Razorpay",
              act == [("Callvilo", "+₹500", "Paid online (Razorpay), confirmed by Razorpay")], act)
        ledger = world.rows("SELECT created_by FROM credit_ledger WHERE workspace_id = %s AND payment_ref = %s", ws, pid)
        check("the top-up is the payer's (created_by)", ledger == [(w["user"],)], ledger)
        r = send_hook(client, body)
        check("the same webhook again: 200, credited once", r.status_code == 200 and world.balance(ws) == start + 50000)

        sign_in(client, sender, w["phone"])
        r = post(client, "/billing/pay/verify", {"razorpay_order_id": oid, "razorpay_payment_id": pid,
                                                  "razorpay_signature": sign(oid, pid)})
        check("then the page confirms it too: ok, not credited again", r.status_code == 200 and not r.json()["credited"]
              and world.balance(ws) == start + 50000, r.text)

        oid2 = order(30000)
        pid2 = fake.pay(oid2)
        r = post(client, "/billing/pay/verify", {"razorpay_order_id": oid2, "razorpay_payment_id": pid2,
                                                  "razorpay_signature": sign(oid2, pid2)})
        r2 = send_hook(client, hook_body("order.paid", oid2, pid2, 30000))
        check("the page first, then order.paid: credited once", r.status_code == 200 and r2.status_code == 200
              and world.balance(ws) == start + 80000, (r.text, world.balance(ws) - start))

        oid3 = order(20000)
        pid3 = fake.pay(oid3)
        r = send_hook(client, hook_body("order.paid", oid3, pid3, 20000))
        check("order.paid on its own credits too", r.status_code == 200 and world.balance(ws) == start + 100000)

        before = world.balance(ws)
        oid4 = order(40000)
        for label, b in (("another amount", hook_body("payment.captured", oid4, "pay_Amount1234", 100)),
                         ("not captured", hook_body("payment.captured", oid4, "pay_Status1234", 40000, status="authorized")),
                         ("an order that isn't ours", hook_body("payment.captured", "order_NotOurs123", "pay_Other1234", 40000)),
                         ("another event", hook_body("payment.failed", oid4, "pay_Failed1234", 40000, status="failed")),
                         ("a payment with no order", json.dumps({"event": "payment.captured", "payload": {"payment": {
                             "entity": {"id": "pay_NoOrder123", "amount": 40000, "currency": "INR",
                                        "status": "captured"}}}}).encode()),
                         ("not JSON", b"not json")):
            r = send_hook(client, b)
            check(f"{label}: 200 (sending it again won't help), nothing credited",
                  r.status_code == 200 and world.balance(ws) == before, r.status_code)
        check("and that order is still waiting", world.rows("SELECT status FROM payment_orders WHERE razorpay_order_id = %s",
                                                            oid4) == [("created",)])
        paid_twice = fake.pay(oid3)
        r = send_hook(client, hook_body("payment.captured", oid3, paid_twice, 20000))
        check("a second payment of a paid order: 200, not credited (we're alerted to refund one)",
              r.status_code == 200 and world.balance(ws) == before)
        r = client.post("/razorpay/webhook", content=b"x" * (65 * 1024),
                        headers={"x-razorpay-signature": "0" * 64})
        check("too big: 413", r.status_code == 413, r.status_code)


async def at_cost(world: World) -> None:
    print("\nbilling at cost: the fee fixed when the order was made")
    fake = FakeRazorpay()
    w = world.workspace()
    oid = "order_" + secrets.token_hex(7)
    fake.orders[oid] = {"id": oid, "amount": 10000, "currency": "INR"}
    with world.admin() as a:
        a.execute("INSERT INTO payment_orders (workspace_id, razorpay_order_id, amount_paise, fee_paise, created_by)"
                  " VALUES (%s, %s, 10000, 3000, %s)", (w["ws"], oid, w["user"]))
    pid = fake.pay(oid)
    db = Database(world.urls.dashboard)
    await db.open()
    try:
        session = Session(id=uuid.uuid4(), user_id=w["user"], phone=None, name="Asha Rao", workspace_id=w["ws"], role="owner")
        done = await payments.confirm(db, fake.client(), session, pricing.load_pricing(), oid, pid, sign(oid, pid),
                                      date.today(), None)
    finally:
        await db.close()
    rows = world.rows("SELECT kind, amount_paise FROM credit_ledger WHERE workspace_id = %s ORDER BY created_at", w["ws"])
    check("₹100 paid: a top-up of ₹100 and a fee of ₹30, ₹70 of credit", rows == [("topup", 10000), ("topup_fee", -3000)]
          and done["balance"] == 7000, rows)
    try:
        with world.admin() as a:
            a.execute("INSERT INTO credit_ledger (workspace_id, kind, amount_paise, payment_ref, actor) VALUES"
                      " (%s, 'topup', 10000, %s, 'razorpay')", (w["ws"], pid))
        check("the ledger refuses a payment twice", False)
    except psycopg.errors.UniqueViolation:
        check("the ledger refuses a payment twice", True)
    try:
        with psycopg.connect(world.urls.dashboard, autocommit=True) as d:
            d.execute("SELECT set_config('app.workspace_id', %s, false)", (str(w["ws"]),))
            d.execute("UPDATE payment_orders SET status = 'paid' WHERE workspace_id = %s", (w["ws"],))
        check("the dashboard can't mark an order paid itself", False)
    except psycopg.errors.InsufficientPrivilege:
        check("the dashboard can't mark an order paid itself", True)


def main() -> None:
    # The cart, and so Pay, is there with one price a minute for every voice (the real pricing.json's ₹5);
    # call_fakes' prices are ₹5 and ₹7.
    with tempfile.TemporaryDirectory() as tmp:
        one_rate = Path(tmp) / "pricing.json"
        raw = json.loads(REAL_PRICING.read_text())
        one_rate.write_text(json.dumps({**raw, "billing": "per_minute",
                                        "call_per_minute_paise": {"standard": 500, "premium": 500}}))
        pricing.PRICING_FILE = one_rate
        config()
        with throwaway_database() as urls:
            world = World(urls)
            pages(world)
            webhook(world)
            asyncio.run(at_cost(world))
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
