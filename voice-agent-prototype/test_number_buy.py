"""Buying a phone number with credits (Phase 5c, dashboard/number_buy.py, migrations/0016), on the mock
Vobiz: the pages (confirm, buy, order status), each step of the purchase and each way it can fail
(wallet low or unreadable, number taken, an answer lost after the purchase went through, our
number list unreadable, the Application refusing), restart recovery, one number per workspace,
refunds, the admin tool (dashboard/numbers_admin.py) and overdue rent. Needs the laptop's Postgres
(dev/compose.yaml); makes and drops its own database. No request leaves this machine.

    python test_number_buy.py
"""

import asyncio
import io
import os
import sys
import time
import uuid
import warnings
from contextlib import redirect_stderr, redirect_stdout
from datetime import date, timedelta
from decimal import Decimal

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import number_buy, numbers, numbers_admin  # noqa: E402
from dashboard.auth import Session  # noqa: E402
from dashboard.db import Database  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.vobiz_api import MockVobiz, NotInInventory, Unclear, Vobiz, VobizError  # noqa: E402
from dashboard.wallets import WalletRules  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import ORIGIN, settings, sign_in  # noqa: E402

failures = 0
FIRST = "+918047090000"  # the mock's first 80-series number: ₹749 a month, ₹0 setup; Vobiz ₹500 + ₹100


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def mock_number(i: int) -> str:
    return f"+9180{47090000 + i * 7:08d}"


class World:
    def __init__(self, urls):
        self.urls = urls
        self.phone = 9800000100

    def admin(self):
        return psycopg.connect(self.urls.admin, autocommit=True)

    def workspace(self, *, credit_paise: int = 100000, live: bool = True) -> dict:
        """A workspace with an owner, a live employee and credits."""
        self.phone += 1
        with self.admin() as a:
            user = a.execute("INSERT INTO users (phone, name) VALUES (%s, 'Asha Rao') RETURNING id",
                             (f"+91{self.phone}",)).fetchone()[0]
        ws = uuid.uuid4()
        with self.admin() as a:
            a.execute("INSERT INTO workspaces (id, name) VALUES (%s, %s)", (ws, f"Shop {self.phone}"))
            a.execute("INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'owner')", (ws, user))
        with self.admin() as a:
            emp = a.execute("INSERT INTO employees (workspace_id, name) VALUES (%s, 'Swathi') RETURNING id", (ws,)).fetchone()[0]
            ver = a.execute("INSERT INTO employee_versions (workspace_id, employee_id, n, settings, system_prompt)"
                            " VALUES (%s, %s, 1, '{}', 'p') RETURNING id", (ws, emp)).fetchone()[0]
            if live:
                a.execute("UPDATE employees SET live_version_id = %s, status = 'live' WHERE id = %s", (ver, emp))
            if credit_paise:
                a.execute("INSERT INTO credit_ledger (workspace_id, kind, amount_paise, note) VALUES (%s, 'topup', %s, 't')",
                          (ws, credit_paise))
        return {"ws": ws, "user": user, "employee": emp, "phone": str(self.phone)}

    def balance(self, ws) -> int:
        with self.admin() as a:
            return a.execute("SELECT coalesce(sum(amount_paise), 0) FROM credit_ledger WHERE workspace_id = %s",
                             (ws,)).fetchone()[0]

    def order(self, order_id) -> dict:
        with self.admin() as a:
            a.row_factory = psycopg.rows.dict_row
            return a.execute("SELECT * FROM number_orders WHERE id = %s", (order_id,)).fetchone()

    def actions(self, ws) -> list[str]:
        with self.admin() as a:
            return [r[0] for r in a.execute("SELECT action FROM activity_log WHERE workspace_id = %s AND action LIKE 'number.%%'"
                                            " ORDER BY at, id", (ws,))]


def session_of(w: dict) -> Session:
    return Session(id=uuid.uuid4(), user_id=w["user"], phone=None, name="Asha Rao", workspace_id=w["ws"], role="owner")


async def with_db(world: World, fn):
    db = Database(world.urls.dashboard)
    await db.open()
    try:
        return await fn(db)
    finally:
        await db.close()


def pages(world: World) -> None:
    print("buying through the pages (mock Vobiz)")
    w = world.workspace()
    sender = FakeSender()
    mock = MockVobiz()
    vobiz = Vobiz(reader=mock, writer=mock, app_id="mock-app")
    app = create_app(settings(world.urls.dashboard, NUMBERS="1"), sender=sender, vobiz=vobiz)
    with TestClient(app, follow_redirects=False) as client:
        sign_in(client, sender, w["phone"])
        text = client.get("/numbers").text
        check("the list has Buy links", f'href="/numbers/buy?e164=%2B918047090000"' in text and ">Buy<" in text, text[-500:])
        confirm = client.get("/numbers/buy", params={"e164": FIRST}).text
        check("confirm: the price, what is taken now, who answers, the balance",
              "Buy for ₹749" in confirm and 'id="pay-now">₹749<' in confirm and "Swathi" in confirm and "₹1,000" in confirm)
        check("confirm: no GST on top", "no GST is added" in confirm)
        r = client.post("/numbers/buy", data={"e164": FIRST, "employee": str(w["employee"])}, headers={"origin": ORIGIN})
        check("a POST without the CSRF token is refused", r.status_code == 403)
        token = client.cookies.get("cv_csrf")
        r = client.post("/numbers/buy", data={"e164": FIRST, "employee": str(w["employee"]), "csrf": token},
                        headers={"origin": ORIGIN})
        where = r.headers.get("location", "")
        check("bought: to the order's page", r.status_code == 303 and where.startswith("/numbers/orders/"), where)
        order_id = where.rsplit("/", 1)[-1]
        for _ in range(50):
            if world.order(order_id)["status"] in ("assigned", "refunded", "held"):
                break
            time.sleep(0.1)
        o = world.order(order_id)
        check("the order went all the way: assigned", o["status"] == "assigned", o["status"])
        page = client.get(where).text
        check("its page says the number is ready", "Your number is ready" in page and 'http-equiv="refresh"' not in page)
        with world.admin() as a:
            p = a.execute("SELECT employee_id, status, monthly_rent_paise, rent_paid_until, provider_ref, rented_from"
                          " FROM phone_numbers WHERE e164 = %s", (FIRST,)).fetchone()
            led = a.execute("SELECT kind, amount_paise, phone_number_id IS NOT NULL, actor FROM credit_ledger"
                            " WHERE workspace_id = %s AND kind = 'number_purchase'", (w["ws"],)).fetchall()
        today = number_buy.today()
        with world.admin() as a:
            cycle = a.execute("SELECT rent_cycle_days, vobiz_renews_at BETWEEN now() + interval '29 days' AND now() + interval '30 days'"
                              " FROM phone_numbers WHERE e164 = %s", (FIRST,)).fetchone()
        check("the number is on the employee, active, at ₹749 every 30 days, rent next due in 28 days (2 days before Vobiz renews)",
              p is not None and (p[0], p[1], p[2], p[3]) == (w["employee"], "active", 74900, today + timedelta(days=28)), p)
        check("  rent every 30 days, timed from Vobiz's renewal (purchase + 30 days until Vobiz's own time is read)",
              cycle == (30, True), cycle)
        check("the Application recorded on it", p is not None and p[4] == "mock-app" and p[5] == today, p)
        check("credits: ₹749 taken once, linked to the number", led == [("number_purchase", -74900, True, "number")]
              and world.balance(w["ws"]) == 100000 - 74900, led)
        check("on Vobiz: bought once and on our Application",
              [c for c in mock.calls if c[0] == "purchase"] == [("purchase", FIRST)] and mock.owned[FIRST]["app_id"] == "mock-app")
        check("Activity: ordered, bought from Vobiz, ready", world.actions(w["ws"]) ==
              ["number.ordered", "number.purchased", "number.bought"], world.actions(w["ws"]))
        text = client.get("/numbers").text
        check("now the list says they have their number, and offers no Buy", "Your number: +91 80470 90000" in text
              and ">Buy<" not in text)
        r = client.get("/numbers/buy", params={"e164": mock_number(1)})
        check("one number per workspace: the confirm page sends them back saying so",
              r.status_code == 303 and "already+has+a+phone+number" in r.headers["location"])
        billing = client.get("/billing").text
        check("Numbers & credits: the number, and the purchase in the history", "+91 80470 90000" in billing
              and "New number" in billing)
        check("someone else's order page is not found", client.get(f"/numbers/orders/{uuid.uuid4()}").status_code == 404)

    viewer_phone = "9800000999"
    with world.admin() as a:
        u = a.execute("INSERT INTO users (phone) VALUES (%s) RETURNING id", ("+91" + viewer_phone,)).fetchone()[0]
        a.execute("INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'viewer')", (w["ws"], u))
    with TestClient(create_app(settings(world.urls.dashboard, NUMBERS="1"), sender=sender, vobiz=vobiz),
                    follow_redirects=False) as viewer:
        sign_in(viewer, sender, viewer_phone)
        token = viewer.cookies.get("cv_csrf")
        r = viewer.post("/numbers/buy", data={"e164": mock_number(2), "employee": str(w["employee"]), "csrf": token},
                        headers={"origin": ORIGIN})
        check("a viewer can't buy (403)", r.status_code == 403)

    w2 = world.workspace()
    live_reader_mock_writer = Vobiz(reader=MockVobiz(), writer=MockVobiz(), app_id="x", production=True)
    with TestClient(create_app(settings(world.urls.dashboard, NUMBERS="1"), sender=sender, vobiz=live_reader_mock_writer),
                    follow_redirects=False) as client:
        sign_in(client, sender, w2["phone"])
        text = client.get("/numbers").text
        check("buying off (sample numbers in production): says so, no Buy", "isn’t switched on yet" in text
              and ">Buy<" not in text)
        token = client.cookies.get("cv_csrf")
        client.post("/numbers/buy", data={"e164": mock_number(3), "employee": str(w2["employee"]), "csrf": token},
                    headers={"origin": ORIGIN})
        check("and a POST anyway takes nothing", world.balance(w2["ws"]) == 100000)


async def steps(world: World) -> None:
    print("\neach step, and how it fails")
    alerts: list[str] = []

    async def alert(text):
        alerts.append(text)
    price = numbers.load_number_price()

    async def placed(w, mock, e164, **kw):
        vobiz = Vobiz(reader=mock, writer=mock, app_id="mock-app")

        async def go(db):
            oid = await number_buy.place(db, vobiz, price, session_of(w), e164, str(w["employee"]), None)
            status = await number_buy.process(db, vobiz, price, oid, w["ws"], alert, settle_s=0, attach_wait_s=0, **kw)
            return oid, status
        return await with_db(world, go)

    async def refused(w, mock, e164, employee=None):
        vobiz = Vobiz(reader=mock, writer=mock, app_id="mock-app")

        async def go(db):
            try:
                await number_buy.place(db, vobiz, price, session_of(w), e164, employee or str(w["employee"]), None)
            except number_buy.BuyRefused as exc:
                return str(exc)
            return ""
        return await with_db(world, go)

    w = world.workspace(credit_paise=50000)
    check("not enough credit: refused, nothing taken", "don’t cover" in await refused(w, MockVobiz(), mock_number(4))
          and world.balance(w["ws"]) == 50000)
    w = world.workspace(live=False)
    check("no live employee: refused", "live employees" in await refused(w, MockVobiz(), mock_number(4)))
    w = world.workspace()
    check("a number not for sale: refused", "Someone else" in await refused(w, MockVobiz(), "+919999999999"))
    check("a 92-series number (hidden): refused", "isn’t available" in await refused(w, MockVobiz(), "+919247090000"))
    dear = MockVobiz()
    dear.numbers[5] = dear.numbers[5].__class__(e164=dear.numbers[5].e164, region="Karnataka", monthly_fee=Decimal("640"),
                                                setup_fee=Decimal("0"), currency="INR")
    check("Vobiz's fee went up past the safety rule: refused when re-checked",
          "isn’t available" in await refused(w, dear, mock_number(5)))

    print("\nour Vobiz wallet")
    w = world.workspace()
    poor = MockVobiz(wallet_rupees=Decimal("700"))  # needs (100 + 500) x 1.18 = ₹708, + the ₹50 floor
    oid, status = await placed(w, poor, mock_number(6))
    check("under setup + month + GST (₹708): held, alerted, credits kept, nothing bought",
          status == "held" and world.order(oid)["held_reason"] == "wallet" and "₹758.00 is needed" in alerts[-1]
          and world.balance(w["ws"]) == 100000 - 74900 and not poor.owned, (status, alerts[-1:]))
    thin = world.workspace()
    short = MockVobiz(wallet_rupees=Decimal("757.99"))  # covers the number, not the ₹50 floor after it
    tid, status = await placed(thin, short, mock_number(19))
    check("enough for the number but not the ₹50 floor after it: held, nothing bought",
          status == "held" and not short.owned and "₹50 kept: the ₹50 floor" in alerts[-1], alerts[-1:])
    short.wallet_rupees = Decimal("758")
    vobiz = Vobiz(reader=short, writer=short, app_id="mock-app")
    status = await with_db(world, lambda db: number_buy.process(db, vobiz, price, tid, thin["ws"], alert, retry_held=True,
                                                               settle_s=0, attach_wait_s=0))
    check("exactly cost + floor: bought (the mock takes the fees before GST)", status == "assigned" and short.wallet_rupees == 158,
          (status, short.wallet_rupees))
    # Our other numbers' renewals due in the next 5 days must stay covered too (₹500 + GST = ₹590).
    soon = world.workspace()
    renewing = MockVobiz(wallet_rupees=Decimal("1465.99"))
    renewing.owned["+918047000001"] = {"app_id": "x", "status": "active", "fee": Decimal("500"),
                                       "next_billing": number_buy.today() + timedelta(days=2)}
    sid, status = await placed(soon, renewing, "+917947090007")  # 79-series: (100 + 600) x 1.18 = ₹826
    check("a renewal due in 2 days must stay covered: ₹826 + ₹50 + ₹590 = ₹1,466 needed, ₹1,465.99 held",
          status == "held" and "₹1466.00 is needed" in alerts[-1] and "₹640.00 kept" in alerts[-1], alerts[-1:])
    renewing.owned["+918047000001"]["next_billing"] = number_buy.today() + timedelta(days=6)
    vobiz = Vobiz(reader=renewing, writer=renewing, app_id="mock-app")
    status = await with_db(world, lambda db: number_buy.process(db, vobiz, price, sid, soon["ws"], alert, retry_held=True,
                                                               settle_s=0, attach_wait_s=0))
    check("a renewal 6 days off doesn't count (5 days): the same wallet buys it", status == "assigned", status)
    nil = world.workspace()
    bare = MockVobiz(wallet_rupees=Decimal("826"))  # a 79-series number: (100 + 600) x 1.18
    vobiz = Vobiz(reader=bare, writer=bare, app_id="mock-app", wallet_rules=WalletRules(floor_rupees=0))

    async def no_floor(db):
        oid = await number_buy.place(db, vobiz, price, session_of(nil), "+917947090021", str(nil["employee"]), None)
        return await number_buy.process(db, vobiz, price, oid, nil["ws"], alert, settle_s=0, attach_wait_s=0)
    check("the floor is configurable: at 0, ₹826 buys a 79-series number", await with_db(world, no_floor) == "assigned")
    poor.wallet_rupees = Decimal("5000")
    vobiz = Vobiz(reader=poor, writer=poor, app_id="mock-app")
    status = await with_db(world, lambda db: number_buy.process(db, vobiz, price, oid, w["ws"], alert, retry_held=True,
                                                               settle_s=0, attach_wait_s=0))
    check("topped up, an admin rechecks: bought and assigned", status == "assigned" and mock_number(6) in poor.owned)
    w = world.workspace()
    blind = MockVobiz(fail={"wallet": VobizError("Vobiz did not answer")})
    oid, status = await placed(w, blind, mock_number(7))
    check("the wallet can't be read: held, not bought", status == "held" and not blind.owned
          and "could not be read" in world.order(oid)["error"])

    print("\nthe purchase")
    w = world.workspace()
    taken = MockVobiz(fail={"purchase": NotInInventory("number not found in inventory")})
    oid, status = await placed(w, taken, mock_number(8))
    check("taken by someone between placing and buying (404): refunded in full", status == "refunded"
          and world.balance(w["ws"]) == 100000 and world.actions(w["ws"])[-1] == "number.refunded")
    with world.admin() as a:
        rows = a.execute("SELECT kind, amount_paise FROM credit_ledger WHERE number_order_id = %s ORDER BY created_at",
                         (oid,)).fetchall()
    check("the ledger: the purchase, then its refund", rows == [("number_purchase", -74900), ("refund", 74900)], rows)
    again = await with_db(world, lambda db: number_buy.refund(db, w["ws"], world.order(oid), "again"))
    check("refunding twice gives nothing more", again is False and world.balance(w["ws"]) == 100000)

    w = world.workspace()
    lost = MockVobiz(after={"purchase": Unclear("Vobiz did not answer")})
    oid, status = await placed(w, lost, mock_number(9))
    check("the answer lost, but it went through: found in our number list, assigned, bought ONCE",
          status == "assigned" and [c for c in lost.calls if c[0] == "purchase"] == [("purchase", mock_number(9))])
    w = world.workspace()
    failed = MockVobiz(fail={"purchase": Unclear("Vobiz answered HTTP 500")})
    oid, status = await placed(w, failed, mock_number(10))
    check("a 500 and not in our number list: refunded, the purchase not sent again", status == "refunded"
          and len([c for c in failed.calls if c[0] == "purchase"]) == 1 and world.balance(w["ws"]) == 100000)
    w = world.workspace()
    # The first read of our number list is the wallet check's (renewals due); the second, after the purchase.
    dark = MockVobiz(fail={"purchase": Unclear("Vobiz did not answer"), "owned": [None, VobizError("Vobiz did not answer")]})
    oid, status = await placed(w, dark, mock_number(11))
    check("no answer, and our number list unreadable: held (unclear), credits kept, alerted",
          status == "held" and world.order(oid)["held_reason"] == "unclear" and world.balance(w["ws"]) == 100000 - 74900
          and "may or may not" in alerts[-1])
    vobiz = Vobiz(reader=dark, writer=dark, app_id="mock-app")
    status = await with_db(world, lambda db: number_buy.process(db, vobiz, price, oid, w["ws"], alert, retry_held=True,
                                                               settle_s=0, attach_wait_s=0))
    check("an admin rechecks: not ours, refunded, and still never sent twice", status == "refunded"
          and len([c for c in dark.calls if c[0] == "purchase"]) == 1)

    print("\nthe Application")
    w = world.workspace()
    stuck = MockVobiz()

    async def refuse(e164, app_id):
        raise VobizError("Vobiz says the number is not in our account yet")
    stuck.attach = refuse
    oid, status = await placed(w, stuck, mock_number(12), attach_tries=3)
    check("the Application keeps refusing: stays bought, with the error, alerted; no number on the employee yet",
          status == "bought" and "not on our Vobiz Application" in world.order(oid)["error"] and "not on the Application" in alerts[-1])
    del stuck.attach
    vobiz = Vobiz(reader=stuck, writer=stuck, app_id="mock-app")
    resumed = await with_db(world, lambda db: number_buy.resume(db, vobiz, lambda: price, alert))
    check("a restart carries it on: attached and assigned, without buying again",
          resumed >= 1 and world.order(oid)["status"] == "assigned"
          and len([c for c in stuck.calls if c[0] == "purchase"]) == 1)

    print("\nafter a restart")
    for owned, expect in ((True, "assigned"), (False, "refunded")):
        w = world.workspace()
        m = MockVobiz()
        vobiz = Vobiz(reader=m, writer=m, app_id="mock-app")
        e164 = mock_number(13 if owned else 14)
        oid = await with_db(world, lambda db: number_buy.place(db, vobiz, price, session_of(w), e164, str(w["employee"]), None))
        with world.admin() as a:
            a.execute("UPDATE number_orders SET status = 'buying' WHERE id = %s", (oid,))
        if owned:
            await m.purchase(e164)
        m.calls.clear()
        await with_db(world, lambda db: number_buy.resume(db, vobiz, lambda: price, alert))
        check(f"left 'buying', {'ours' if owned else 'not ours'} on Vobiz: {expect}, the purchase never resent",
              world.order(oid)["status"] == expect and not [c for c in m.calls if c[0] == "purchase"],
              (world.order(oid)["status"], m.calls))

    print("\none at a time")
    a1, a2 = world.workspace(), world.workspace()
    m = MockVobiz()
    vobiz = Vobiz(reader=m, writer=m, app_id="mock-app")
    first = await with_db(world, lambda db: number_buy.place(db, vobiz, price, session_of(a1), mock_number(15),
                                                             str(a1["employee"]), None))
    check("a second order while the first is under way: refused", "being set up" in await refused(a1, m, mock_number(16)))
    check("another workspace, the same number while its order is open: refused",
          "Someone else" in await refused(a2, m, mock_number(15)))
    check("an employee of another workspace: refused", "live employees" in await refused(a2, m, mock_number(17),
                                                                                       str(a1["employee"])))
    with world.admin() as a:
        busy = a.execute("SELECT count(*) FROM credit_ledger WHERE workspace_id = %s AND kind = 'number_purchase'",
                         (a1["ws"],)).fetchone()[0]
    check("and only one charge for the first", busy == 1 and first is not None)

    print("\nwhat the dashboard role may do")
    with psycopg.connect(world.urls.dashboard) as conn:
        conn.execute("SELECT set_config('app.workspace_id', %s, false)", (str(a1["ws"]),))
        conn.commit()
        for sql in ("UPDATE number_orders SET monthly_price_paise = 1",
                    "INSERT INTO credit_ledger (workspace_id, kind, amount_paise) VALUES "
                    f"('{a1['ws']}', 'refund', 100000)"):
            try:
                conn.execute(sql)
                check(f"may not: {sql[:48]}", False)
            except psycopg.errors.InsufficientPrivilege:
                check(f"may not: {sql[:48]}", True)
            conn.rollback()
        n = conn.execute("UPDATE number_orders SET error = 'x' WHERE workspace_id <> %s", (a1["ws"],)).rowcount
        conn.rollback()
        check("may not touch another workspace's orders (0 rows)", n == 0, n)


def overdue_and_admin(world: World) -> None:
    print("\noverdue rent, and the admin tool")
    w = world.workspace()
    with world.admin() as a:
        a.execute("INSERT INTO phone_numbers (workspace_id, e164, employee_id, monthly_rent_paise, rent_paid_until, rent_due_since)"
                  " VALUES (%s, '+918047099999', %s, 74900, %s, %s)",
                  (w["ws"], w["employee"], date.today() - timedelta(days=10), date.today() - timedelta(days=10)))
    with psycopg.connect(world.urls.dashboard) as conn:
        rows = conn.execute("SELECT e164, rent_due_since FROM overdue_numbers(%s, 7)", (date.today(),)).fetchall()
        none = conn.execute("SELECT e164 FROM overdue_numbers(%s, 30)", (date.today(),)).fetchall()
    check("unpaid 10 days, 7 days' grace: up for release", ("+918047099999", date.today() - timedelta(days=10)) in rows)
    check("with 30 days' grace: not yet", ("+918047099999",) not in none)

    env = {"CALLVILO_ENV": "development", "DATABASE_URL": world.urls.dashboard, "ADMIN_DATABASE_URL": world.urls.admin}
    saved = dict(os.environ)
    os.environ.update(env)

    def run(*args, vobiz=None) -> tuple[int, str]:
        out, err = io.StringIO(), io.StringIO()
        real = numbers_admin.make_vobiz
        if vobiz is not None:
            numbers_admin.make_vobiz = lambda s: vobiz
        try:
            with redirect_stdout(out), redirect_stderr(err):
                code = asyncio.run(numbers_admin.main_async(list(args)))
        finally:
            numbers_admin.make_vobiz = real
        return code, out.getvalue() + err.getvalue()
    try:
        m = MockVobiz(wallet_rupees=Decimal("2500"))
        code, text = run("list", vobiz=Vobiz(reader=m, writer=m, app_id="mock-app"))
        check("list: the wallet and what a purchase must leave in it (the ₹50 floor + renewals due)", code == 0
              and "₹2500" in text and "UNDER THE FLOOR" not in text and "a purchase must leave ₹" in text
              and "(₹50 floor + renewals due in 5 days)" in text, text[:400])
        check("list: every number with its workspace and rent; overdue ones up for release",
              "+918047099999" in text and f"Shop {w['phone']}" in text and "UP FOR RELEASE" in text
              and "+918047090000" in text, text)
        check("list: a number we have that Vobiz doesn't says so", "not on Vobiz!" in text)
        check("list: orders held, and refunded this week", "(wallet)" in text and "refunded" in text, text[-800:])
        code, text = run("release", "+918047099999", vobiz=Vobiz(reader=m, writer=m, app_id="mock-app"))
        check("release without the confirmation: refused", code == 1 and "not confirmed" in text)
        code, text = run("release", "+918047099999", "yes", vobiz=Vobiz(reader=m, writer=m, app_id="mock-app"))
        check("release of a number Vobiz says isn't ours: refused, nothing changed", code == 1
              and "did not release" in text)
        m.owned["+918047099999"] = {"app_id": "mock-app", "status": "active", "fee": Decimal("500"), "next_billing": None}
        code, text = run("release", "+91 80470 99999", "yes", vobiz=Vobiz(reader=m, writer=m, app_id="mock-app"))
        with world.admin() as a:
            p = a.execute("SELECT status, employee_id, released_at IS NOT NULL FROM phone_numbers WHERE e164 = '+918047099999'").fetchone()
        check("release, confirmed: released at Vobiz, off the workspace, in its Activity", code == 0
              and m.owned["+918047099999"]["status"] == "pending_release" and p == ("released", None, True)
              and world.actions(w["ws"])[-1] == "number.released", (code, text, p))
        held = world.workspace()
        hm = MockVobiz(wallet_rupees=Decimal("1"))
        vobiz = Vobiz(reader=hm, writer=hm, app_id="mock-app")
        price = numbers.load_number_price()

        async def hold(db):
            oid = await number_buy.place(db, vobiz, price, session_of(held), mock_number(18), str(held["employee"]), None)
            await number_buy.process(db, vobiz, price, oid, held["ws"], lambda t: asyncio.sleep(0))
            return oid
        oid = asyncio.run(with_db(world, hold))
        hm.owned[mock_number(18)] = {"app_id": "", "status": "active", "fee": Decimal("500"), "next_billing": None}
        code, text = run("refund", str(oid)[:8], vobiz=vobiz)
        check("refund when the number IS in our Vobiz account: refused", code == 1 and "IS in our Vobiz account" in text)
        del hm.owned[mock_number(18)]
        code, text = run("refund", str(oid)[:8], vobiz=vobiz)
        check("refund when it isn't: refunded", code == 0 and world.order(oid)["status"] == "refunded"
              and world.balance(held["ws"]) == 100000, text)
        code, text = run("refund", "1234", vobiz=vobiz)
        check("an order named by fewer than 8 characters: refused", code == 1)
    finally:
        os.environ.clear()
        os.environ.update(saved)


def main() -> None:
    with throwaway_database() as urls:
        world = World(urls)
        pages(world)
        asyncio.run(steps(world))
        overdue_and_admin(world)
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
