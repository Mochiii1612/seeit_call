"""Getting a phone number (Phase 5c), step 1: the settings, number prices from pricing.json, the
mock Vobiz, the live client that can only read the inventory (against a fake transport: no
request leaves this machine), the read-only /numbers page behind NUMBERS, and the tables of
migration 0015. Needs the laptop's Postgres (dev/compose.yaml); makes and drops its own database.

    python test_numbers.py
"""

import asyncio
import io
import json
import logging
import os
import sys
import tempfile
import warnings
from contextlib import redirect_stdout
from datetime import date
from decimal import Decimal
from pathlib import Path

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import httpx  # noqa: E402
import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import numbers, onboarding, vobiz_api  # noqa: E402
from dashboard.config import ConfigError, load_dashboard_settings  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.vobiz_api import (InventoryNumber, LiveReader, LiveWriter, MockVobiz, NotInInventory, Unclear,  # noqa: E402
                                 Vobiz, VobizError,
                                 make_vobiz)
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import SECRET, settings, sign_in  # noqa: E402
from voice_agent import pricing  # noqa: E402

AUTH_ID = "MA_TEST1234"
TOKEN = "tok_" + "x" * 28
failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def refused(fn) -> str:
    try:
        fn()
    except (ConfigError, pricing.PricingError, ValueError) as exc:
        return str(exc) or "refused"
    return ""


def config() -> None:
    print("settings")
    base = {"DATABASE_URL": "postgresql://x@127.0.0.1/db", "CALLVILO_SECRET": SECRET}
    prod = {**base, "CALLVILO_ENV": "production", "DASHBOARD_URL": "https://app.callvilo.tech"}
    dev = {**base, "CALLVILO_ENV": "development"}
    s = load_dashboard_settings(prod)
    check("production: the page off, sample inventory, mock writes",
          (s.numbers_on, s.vobiz_inventory, s.vobiz_api) == (False, "mock", "mock"))
    check("a laptop: the page on", load_dashboard_settings(dev).numbers_on)
    check("NUMBERS=1 turns it on in production", load_dashboard_settings({**prod, "NUMBERS": "1"}).numbers_on)
    check("NUMBERS=yes is refused", "NUMBERS" in refused(lambda: load_dashboard_settings({**dev, "NUMBERS": "yes"})))
    check("live inventory without the keys is refused, saying which command",
          "vobiz-key" in refused(lambda: load_dashboard_settings({**prod, "VOBIZ_INVENTORY": "live"})))
    live = load_dashboard_settings({**prod, "VOBIZ_INVENTORY": "live", "VOBIZ_AUTH_ID": AUTH_ID,
                                    "VOBIZ_AUTH_TOKEN": TOKEN, "VOBIZ_APP_ID": "app-123"})
    check("live inventory with the keys", (live.vobiz_inventory, live.vobiz_auth_id, live.vobiz_app_id)
          == ("live", AUTH_ID, "app-123"))
    check("the token is never in the settings' repr", TOKEN not in repr(live) and "database_url" not in repr(live))
    check("VOBIZ_API=live without live inventory is refused",
          "VOBIZ_INVENTORY=live" in refused(lambda: load_dashboard_settings({**prod, "VOBIZ_API": "live"})))
    keys = {"VOBIZ_INVENTORY": "live", "VOBIZ_AUTH_ID": AUTH_ID, "VOBIZ_AUTH_TOKEN": TOKEN}
    check("VOBIZ_API=live without the Application ID is refused",
          "VOBIZ_APP_ID" in refused(lambda: load_dashboard_settings({**prod, **keys, "VOBIZ_API": "live"})))
    both = load_dashboard_settings({**prod, **keys, "VOBIZ_API": "live", "VOBIZ_APP_ID": "90282933118426794"})
    check("both live with the Application", (both.vobiz_inventory, both.vobiz_api, both.vobiz_app_id)
          == ("live", "live", "90282933118426794"))
    check("the wallet rules: ₹50 floor, warn 7 days, urgent 3, top up to 30, stale 30, renewals 5 days",
          (both.wallet_floor_rupees, both.wallet_warn_days, both.wallet_urgent_days, both.wallet_topup_days,
           both.wallet_stale_days, both.wallet_renewal_days) == (50, 7, 3, 30, 30, 5))
    kept = load_dashboard_settings({**prod, "WALLET_FLOOR_RUPEES": "75", "WALLET_RENEWAL_DAYS": "7"})
    check("they can be set, and they reach the buyer", (make_vobiz(kept).wallet_rules.floor_rupees,
          make_vobiz(kept).wallet_rules.renewal_days, make_vobiz(both).wallet_rules.floor_rupees) == (75, 7, 50))
    check("a floor that isn't whole rupees is refused",
          "WALLET_FLOOR_RUPEES" in refused(lambda: load_dashboard_settings({**prod, "WALLET_FLOOR_RUPEES": "-5"})))
    check("a warning window of 0 days is refused",
          "WALLET_WARN_DAYS" in refused(lambda: load_dashboard_settings({**prod, "WALLET_WARN_DAYS": "0"})))
    check("a numbers alert address must be one", bool(refused(lambda: load_dashboard_settings({**prod, "NUMBER_ALERT_EMAIL": "x"}))))
    check("ALERT_EMAIL is the admin alerts' address; NUMBER_ALERT_EMAIL, its older name, still works",
          (load_dashboard_settings({**prod, "ALERT_EMAIL": "a@b.in"}).alert_email,
           load_dashboard_settings({**prod, "NUMBER_ALERT_EMAIL": "c@d.in"}).alert_email) == ("a@b.in", "c@d.in"))
    check("a sub-account's Auth ID (SA_) is refused as the master one",
          "MA_" in refused(lambda: load_dashboard_settings({**prod, "VOBIZ_AUTH_ID": "SA_TEST1234"})))
    check("a token with spaces is refused", refused(lambda: load_dashboard_settings({**prod, "VOBIZ_AUTH_TOKEN": "a b" * 9})))
    check("an Application ID with a slash is refused",
          refused(lambda: load_dashboard_settings({**prod, "VOBIZ_APP_ID": "../x"})))
    check("VOBIZ_INVENTORY=sandbox is refused",
          refused(lambda: load_dashboard_settings({**prod, "VOBIZ_INVENTORY": "sandbox"})))


def n(fee, setup="0", currency="INR", e164="+918047090000") -> InventoryNumber:
    return InventoryNumber(e164=e164, region="Karnataka", monthly_fee=None if fee is None else Decimal(fee),
                           setup_fee=None if setup is None else Decimal(setup), currency=currency)


def prices() -> None:
    print("\nnumber prices (pricing.json number_price)")
    real = json.loads(pricing.PRICING_FILE.read_text(encoding="utf-8"))
    price = numbers.parse_number_price(real)
    check("pricing.json: by series, Vobiz fees read as rupees, 18% GST in the safety rule",
          (price.mode, price.fee_unit, price.gst_percent) == ("series", "rupees", 18), price)
    check("the agent's own reading of pricing.json is unchanged", pricing.parse(real).number_rent == 74900)
    q = numbers.quote(price, n("500", "100"))
    check("80 series (Karnataka), at Vobiz's ₹500 + ₹100 setup: ₹749 a month, ₹0 setup",
          (q.monthly, q.setup, q.name, q.vobiz_monthly, q.vobiz_setup) == (74900, 0, "Karnataka", 50000, 10000), q)
    q = numbers.quote(price, n("600", "100", e164="+917947090000"))
    check("79 series (Gujarat), at Vobiz's ₹600 + ₹100 setup: ₹849 a month, ₹0 setup",
          (q.monthly, q.setup, q.name) == (84900, 0, "Gujarat"), q)
    check("92 series (mobile): hidden", numbers.quote(price, n("1000", "100", e164="+919247090000")) is None)
    check("a series not listed (22, Mumbai): not offered", numbers.quote(price, n("500", "100", e164="+912247090000")) is None)

    print("\nthe safety rule: Vobiz's fees + 18% never more than ours")
    check("monthly: ₹634 + 18% = ₹748.12 ≤ ₹749: offered", numbers.quote(price, n("634", "0")) is not None)
    check("monthly: ₹635 + 18% = ₹749.30 > ₹749: not offered", numbers.quote(price, n("635", "0")) is None)
    check("first month: (₹134 setup + ₹500) + 18% = ₹748.12 ≤ ₹749 + ₹0: offered",
          numbers.quote(price, n("500", "134")) is not None)
    check("first month: (₹135 setup + ₹500) + 18% = ₹749.30 > ₹749: not offered", numbers.quote(price, n("500", "135")) is None)
    check("79: (₹100 + ₹600) + 18% = ₹826 ≤ ₹849: offered; at ₹620 + ₹100 (₹849.60): not",
          numbers.quote(price, n("600", "100", e164="+917947090001")) is not None
          and numbers.quote(price, n("620", "100", e164="+917947090001")) is None)
    check("a fee that isn't known can't be checked: not offered",
          numbers.quote(price, n(None, "0")) is None and numbers.quote(price, n("500", None)) is None)
    check("a fee in USD can't be checked: not offered", numbers.quote(price, n("5", currency="USD")) is None)
    no_gst = numbers.parse_number_price({"number_price": {**real["number_price"], "vobiz_gst_percent": 0}})
    check("vobiz_gst_percent 0: ₹749 at Vobiz's ₹749 is offered", numbers.quote(no_gst, n("749", "0")) is not None)

    flat = numbers.parse_number_price({"number_price": {"mode": "flat", "flat": {"monthly_paise": 64900, "setup_paise": 0}}})
    q = numbers.quote(flat, n("500", "0", e164="+912247090000"))
    check("flat: every series at one price", (q.monthly, q.setup) == (64900, 0), q)
    check("flat: the safety rule too ((₹100 + ₹500) + 18% = ₹708 > ₹649)", numbers.quote(flat, n("500", "100")) is None)
    real_flat = numbers.parse_number_price({**json.loads(pricing.PRICING_FILE.read_text(encoding="utf-8")),
                                            "number_price": {**json.loads(pricing.PRICING_FILE.read_text(encoding="utf-8"))["number_price"], "mode": "flat"}})
    q = numbers.quote(real_flat, n("500", "100"))
    check("pricing.json's flat price (₹749) covers Vobiz's ₹500 + ₹100 setup + 18% GST (₹708) in month 1",
          q is not None and q.first_month == 74900 and q.monthly == 74900, q)

    margin = numbers.parse_number_price({"number_price": {
        "mode": "vobiz_plus_margin", "vobiz_plus_margin": {"monthly_margin_paise": 2000, "monthly_margin_percent": 30,
                                                           "setup_margin_paise": 0, "setup_margin_percent": 10}}})
    q = numbers.quote(margin, n("500", "99"))
    check("margin: ₹500 + 30% + ₹20 = ₹670 a month; ₹99 + 10% rounds up to ₹109",
          (q.monthly, q.setup) == (67000, 10900), q)
    check("margin: rounds up to a whole rupee", numbers.quote(margin, n("333.33", "0")).monthly == 45400)
    check("margin: no setup fee stays ₹0", numbers.quote(margin, n("500", "0")).setup == 0)
    check("margin: no fee, not offered", numbers.quote(margin, n(None)) is None)
    thin = numbers.parse_number_price({"number_price": {"mode": "vobiz_plus_margin",
                                                         "vobiz_plus_margin": {"monthly_margin_percent": 10}}})
    check("margin under 18%: the safety rule hides it", numbers.quote(thin, n("500", "0")) is None)
    paise = numbers.parse_number_price({"number_price": {"mode": "flat", "flat": {"monthly_paise": 64900},
                                                         "vobiz_fee_unit": "paise"}})
    check("fees read as paise: 50000 is ₹500", numbers.quote(paise, n("50000")).vobiz_monthly == 50000)

    for label, raw in [("no number_price", {}),
                       ("an unknown mode", {"number_price": {"mode": "free"}}),
                       ("flat without its price", {"number_price": {"mode": "flat"}}),
                       ("flat at ₹0", {"number_price": {"mode": "flat", "flat": {"monthly_paise": 0}}}),
                       ("rupees as a fraction", {"number_price": {"mode": "flat", "flat": {"monthly_paise": 649.5}}}),
                       ("a negative margin", {"number_price": {"mode": "vobiz_plus_margin",
                                                               "vobiz_plus_margin": {"monthly_margin_percent": -5}}}),
                       ("an unknown fee unit", {"number_price": {"mode": "flat", "flat": {"monthly_paise": 1},
                                                                 "vobiz_fee_unit": "dollars"}}),
                       ("a series of one digit", {"number_price": {"mode": "series", "series": {"8": {"monthly_paise": 1}}}}),
                       ("a series without a price", {"number_price": {"mode": "series", "series": {"80": {"name": "x"}}}}),
                       ("a series at ₹0", {"number_price": {"mode": "series", "series": {"80": {"monthly_paise": 0}}}}),
                       ("series mode with every series hidden",
                        {"number_price": {"mode": "series", "series": {"92": {"hidden": True}}}}),
                       ("hidden as a word", {"number_price": {"mode": "series", "series": {"80": {"monthly_paise": 1,
                                                                                                  "hidden": "no"}}}}),
                       ("GST over 500%", {"number_price": {**real["number_price"], "vobiz_gst_percent": 900}})]:
        check(f"refused: {label}", bool(refused(lambda raw=raw: numbers.parse_number_price(raw))))
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "pricing.json"
        cheaper = {**real["number_price"], "series": {**real["number_price"]["series"],
                                                      "80": {"name": "Karnataka", "monthly_paise": 69900}}}
        path.write_text(json.dumps({**real, "number_price": cheaper}))
        first = numbers.load_number_price(path).series["80"].monthly
        path.write_text(json.dumps(real))
        os.utime(path, (1, 1))
        check("read again when the file changes",
              (first, numbers.load_number_price(path).series["80"].monthly) == (69900, 74900))


async def mock() -> None:
    print("\nthe mock Vobiz")
    m = MockVobiz()
    page = await m.inventory(per_page=10)
    check("sample numbers, a page at a time", len(page.items) == 10 and page.total == 45 and page.pages == 5
          and page.source == "mock", (len(page.items), page.total))
    found = await m.inventory(search="9179")
    check("search: digits in the number", found.total == 20 and all(x.e164.startswith("+9179") for x in found.items))
    check("the series as Vobiz has them: 80 Karnataka ₹500 + ₹100, 79 Gujarat ₹600 + ₹100, 92",
          {(x.e164[3:5], x.region, x.monthly_fee, x.setup_fee) for x in m.numbers}
          == {("80", "Karnataka", 500, 100), ("79", "Gujarat", 600, 100), ("92", "92 Series", 1000, 100)})
    check("only India", (await m.inventory(country="US")).total == 0)
    check("the last page is short", len((await m.inventory(page=5, per_page=10)).items) == 5)
    e164 = page.items[0].e164
    check("find: a number for sale", (await m.find(e164)).e164 == e164)
    await m.purchase(e164)
    check("bought: ours, the wallet down by setup + month (₹600)",
          (await m.owned_one(e164)) is not None and m.wallet_rupees == 9400)
    await m.attach(e164, "app-123")
    check("put on the Application", (await m.owned_one(e164)).application_id == "app-123")
    check("a bought number leaves the inventory", (await m.inventory()).total == 44 and await m.find(e164) is None)
    try:
        await m.purchase(e164)
        check("it can't be bought twice: not in inventory", False)
    except NotInInventory:
        check("it can't be bought twice: not in inventory", True)
    m.wallet_rupees = Decimal("50")
    try:
        await m.purchase(page.items[1].e164)
        check("an empty wallet: unclear (Vobiz's 500), and not bought", False)
    except Unclear:
        check("an empty wallet: unclear (Vobiz's 500), and not bought", await m.owned_one(page.items[1].e164) is None)
    await m.release(e164)
    check("released: pending release at Vobiz", (await m.owned_one(e164)).status == "pending_release")
    check("the inventory leaves out excluded series", (await m.inventory(exclude=("9192", "9179"))).total == 19)


def vobiz_page(items: list[dict], total: int | None = None) -> dict:
    return {"items": items, "page": 1, "per_page": 25, "total": len(items) if total is None else total}


async def live() -> None:
    print("\nthe live inventory (a fake transport: nothing leaves this machine)")
    seen: list[httpx.Request] = []
    answer = {"status": 200, "body": vobiz_page([
        {"id": "n1", "e164": "+918047011111", "region": "Bengaluru", "monthly_fee": 500.0, "setup_fee": 0.0,
         "currency": "INR", "account_id": "MA_SECRETACCOUNT", "capabilities": {"voice": True, "sms": False}},
        {"id": "n2", "e164": "+914071022222", "region": "Hyderabad", "monthly_fee": 450, "setup_fee": 100,
         "currency": "INR"},
        {"id": "n3", "e164": "+911171033333", "region": "Delhi", "monthly_fee": 500, "currency": "INR", "is_blocked": True},
        {"id": "n4", "e164": "not a number", "region": "x"},
        {"id": "n5", "e164": "+912271044444", "region": "Mumbai", "monthly_fee": 500, "voice_enabled": False},
        {"id": "n6", "e164": "+918047066666", "region": "Karnataka", "monthly_fee": 500, "is_spam": True},
        {"id": "n7", "e164": "+919247077777", "region": "92 Series", "monthly_fee": 1000, "setup_fee": 100,
         "currency": "INR", "minimum_commitment_months": 6}], total=60)}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if isinstance(answer["status"], Exception):
            raise answer["status"]
        return httpx.Response(answer["status"], json=answer["body"])

    clock = [1000.0]
    inv = LiveReader(AUTH_ID, TOKEN, transport=httpx.MockTransport(handler), clock=lambda: clock[0])
    page = await inv.inventory(search="80", per_page=500)
    r = seen[-1]
    check("GET /api/v1/Account/{auth_id}/inventory/numbers", r.method == "GET"
          and str(r.url).startswith(f"https://api.vobiz.ai/api/v1/Account/{AUTH_ID}/inventory/numbers?"), str(r.url))
    check("with X-Auth-ID and X-Auth-Token", r.headers.get("x-auth-id") == AUTH_ID and r.headers.get("x-auth-token") == TOKEN)
    check("country IN, the digits, at most 100 a page", dict(r.url.params) == {"country": "IN", "page": "1",
                                                                              "per_page": "100", "search": "80"},
          dict(r.url.params))
    check("keeps usable numbers only: no blocked, spam, voice-less, minimum-commitment or malformed ones",
          [x.e164 for x in page.items] == ["+918047011111", "+914071022222"], [x.e164 for x in page.items])
    check("fees as Decimals, currency kept", (page.items[1].monthly_fee, page.items[1].setup_fee, page.items[1].currency)
          == (Decimal("450"), Decimal("100"), "INR"))
    check("Vobiz's own account id is not kept", "MA_SECRET" not in repr(page))
    check("total from Vobiz", page.total == 60 and page.source == "live")
    before = len(seen)
    await inv.inventory(search="80", per_page=500)
    check(f"asked again within {vobiz_api.CACHE_S:.0f} s: answered from memory", len(seen) == before)
    clock[0] += vobiz_api.CACHE_S + 1
    await inv.inventory(search="80", per_page=500)
    check("after that, asked again", len(seen) == before + 1)
    check("only GETs were ever sent", {x.method for x in seen} == {"GET"})
    public = {name for name in dir(inv) if not name.startswith("_")}
    check("the reader's methods only read", public == {"inventory", "find", "wallet", "owned_numbers", "owned_one", "mode"},
          public)

    logs = io.StringIO()
    handler_ = logging.StreamHandler(logs)
    logging.getLogger("dashboard.vobiz_api").addHandler(handler_)
    for status, words in [(401, "refused"), (403, "refused"), (429, "too many"), (500, "HTTP 500"),
                          (httpx.ConnectTimeout("slow"), "did not answer")]:
        answer["status"] = status
        clock[0] += vobiz_api.CACHE_S + 1
        try:
            await inv.inventory(search="9")
            check(f"{status}: an error", False)
        except VobizError as exc:
            check(f"{status}: \"{exc}\"", words in str(exc) and TOKEN not in str(exc), str(exc))
    answer["status"], answer["body"] = 200, ["not", "a", "page"]
    clock[0] += vobiz_api.CACHE_S + 1
    try:
        await inv.inventory()
        check("an answer that isn't a page: an error", False)
    except VobizError:
        check("an answer that isn't a page: an error", True)
    logging.getLogger("dashboard.vobiz_api").removeHandler(handler_)
    check("the token is never logged", TOKEN not in logs.getvalue() and "vobiz inventory" in logs.getvalue())
    try:
        await inv.inventory(search="80; DROP")
        check("a search that isn't digits is refused before any request", False)
    except VobizError:
        check("a search that isn't digits is refused before any request", True)
    check("the search box keeps digits only", vobiz_api.clean_search("+91 80-47 abc") == "918047")
    check("its repr never shows the token", TOKEN not in repr(inv))
    check("a master Auth ID is required", bool(refused(lambda: LiveReader("SA_TEST1234", TOKEN))))

    s = load_dashboard_settings({"CALLVILO_ENV": "development", "DATABASE_URL": "postgresql://x@h/db",
                                 "VOBIZ_INVENTORY": "live", "VOBIZ_AUTH_ID": AUTH_ID, "VOBIZ_AUTH_TOKEN": TOKEN})
    v = make_vobiz(s, transport=httpx.MockTransport(handler))
    check("VOBIZ_INVENTORY=live: the reader is live, the writer mock: buying off",
          (v.inventory_mode, v.writes_mode, v.can_buy) == ("live", "mock", False) and isinstance(v.writer, MockVobiz))
    m = make_vobiz(load_dashboard_settings({"CALLVILO_ENV": "development", "DATABASE_URL": "postgresql://x@h/db"}))
    check("by default both are mock: buying on, on a laptop", (m.inventory_mode, m.writes_mode, m.can_buy)
          == ("mock", "mock", True))
    p = make_vobiz(load_dashboard_settings({"CALLVILO_ENV": "production", "DATABASE_URL": "postgresql://x@h/db",
                                            "CALLVILO_SECRET": SECRET, "DASHBOARD_URL": "https://app.callvilo.tech"}))
    check("both mock in production: buying off (sample numbers aren't for sale)", not p.can_buy)
    lw = make_vobiz(load_dashboard_settings({"CALLVILO_ENV": "development",
                                             "DATABASE_URL": "postgresql://x@h/db", "VOBIZ_INVENTORY": "live",
                                             "VOBIZ_API": "live", "VOBIZ_AUTH_ID": AUTH_ID, "VOBIZ_AUTH_TOKEN": TOKEN,
                                             "VOBIZ_APP_ID": "90282933118426794"}), transport=httpx.MockTransport(handler))
    check("both live with an Application: buying on", lw.can_buy and isinstance(lw.writer, LiveWriter)
          and lw.app_id == "90282933118426794")


async def live_writes() -> None:
    print("\nthe live writer and reader: the requests Vobiz documents (a fake transport)")
    seen: list[httpx.Request] = []
    replies = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        status, body = replies.get((request.method, request.url.path), (200, {}))
        return httpx.Response(status, json=body)

    t = httpx.MockTransport(handler)
    w = LiveWriter(AUTH_ID, TOKEN, transport=t)
    r = LiveReader(AUTH_ID, TOKEN, transport=t)
    base = f"/api/v1/Account/{AUTH_ID}"
    replies[("POST", base + "/numbers/purchase-from-inventory")] = (200, {"message": "Number purchased successfully",
                                                                         "number": {"e164": "+918047011111"}})
    await w.purchase("+918047011111")
    req = seen[-1]
    check("purchase: POST purchase-from-inventory, {e164, currency INR}, with the keys",
          req.method == "POST" and req.url.path == base + "/numbers/purchase-from-inventory"
          and json.loads(req.content) == {"e164": "+918047011111", "currency": "INR"}
          and req.headers["x-auth-token"] == TOKEN)
    replies[("POST", base + "/numbers/purchase-from-inventory")] = (404, {"error": "not_found"})
    try:
        await w.purchase("+918047011111")
        check("purchase 404: not in inventory", False)
    except NotInInventory:
        check("purchase 404: not in inventory", True)
    for status in (500, 502):
        replies[("POST", base + "/numbers/purchase-from-inventory")] = (status, {"error": "internal_server_error"})
        try:
            await w.purchase("+918047011111")
            check(f"purchase {status}: unclear", False)
        except Unclear:
            check(f"purchase {status}: unclear (check our list, never resend)", True)
    replies[("POST", base + "/numbers/purchase-from-inventory")] = (200, {"number": {"e164": "+910000000000"}})
    try:
        await w.purchase("+918047011111")
        check("purchase answered with another number: unclear", False)
    except Unclear:
        check("purchase answered with another number: unclear", True)
    purchases = [x for x in seen if x.url.path.endswith("purchase-from-inventory")]
    check("each purchase call sent exactly one request (no retries inside)", len(purchases) == 5, len(purchases))
    await w.attach("+918047011111", "90282933118426794")
    req = seen[-1]
    check("attach: POST numbers/%2B…/application {application_id}", req.method == "POST"
          and req.url.raw_path.decode() == base + "/numbers/%2B918047011111/application"
          and json.loads(req.content) == {"application_id": "90282933118426794"}, req.url.raw_path)
    replies[("DELETE", base + "/numbers/+918047011111")] = (200, {"status": "pending_release", "release_fee": 700})
    done = await w.release("+918047011111")
    req = seen[-1]
    check("release: DELETE numbers/%2B… (standard, not immediate), its fee read", req.method == "DELETE"
          and req.url.raw_path.decode() == base + "/numbers/%2B918047011111" and "immediate" not in str(req.url)
          and done == {"status": "pending_release", "release_fee": 700}, (req.url.raw_path, done))
    replies[("GET", base + "/balance/INR")] = (200, {"currency": "INR", "balance": 3500.5, "available_balance": 3400.25})
    wallet = await r.wallet()
    check("wallet: GET balance/INR, the available balance", seen[-1].url.path == base + "/balance/INR"
          and wallet.available == Decimal("3400.25") and wallet.currency == "INR")
    replies[("GET", base + "/numbers")] = (200, {"items": [
        {"e164": "+918064265528", "status": "active", "application_id": "90282933118426794",
         "next_billing_date": "2027-01-02T15:40:38.510826Z", "monthly_fee": 500, "currency": "INR",
         "release_fee": 0}], "total": 1})
    mine = await r.owned_one("+918064265528")
    check("our number: GET numbers?search=+…, its Application, next billing date and release fee",
          seen[-1].url.params.get("search") == "+918064265528" and mine.application_id == "90282933118426794"
          and mine.next_billing == date(2027, 1, 2) and mine.release_fee == 0)
    check("a number not in our list: None", await r.owned_one("+918000000000") is None)
    check("the reader sent only GETs", {x.method for x in seen if x.url.path.endswith(("/balance/INR", "/numbers"))
                                         and x.method != "POST"} == {"GET"})


def cli() -> None:
    print("\nthe terminal listing (./deploy.sh vobiz-numbers)")
    env = {"CALLVILO_ENV": "development", "DATABASE_URL": "postgresql://x@h/db"}
    saved = dict(os.environ)
    os.environ.update(env)
    try:
        out = io.StringIO()
        with redirect_stdout(out):
            code = numbers.main(["inventory", "8047"])
    finally:
        os.environ.clear()
        os.environ.update(saved)
    text = out.getvalue()
    check("mock: says so, and lists the sample numbers at our price", code == 0 and "inventory: mock (sample numbers" in text
          and "20 number(s) for sale with 8047" in text and "₹749/mo + ₹0" in text and "500 INR" in text
          and "18% GST" in text, text)
    check("a wrong command: usage", numbers.main(["buy", "+918047090000"]) == 2)


def pages(urls) -> None:
    print("\nthe Get a number page")
    sender = FakeSender()
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        ws = asyncio.run(_workspace(urls))
        for phone, role in (("+919800000002", "viewer"), ("+919800000003", "manager"), ("+919800000004", "manager")):
            user = admin.execute("INSERT INTO users (phone) VALUES (%s) RETURNING id", (phone,)).fetchone()[0]
            admin.execute("INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, %s)", (ws, user, role))

    with TestClient(create_app(settings(urls.dashboard, NUMBERS="0"), sender=sender), follow_redirects=False) as off:
        sign_in(off, sender, "9800000003")
        check("NUMBERS=0: /numbers is not there", off.get("/numbers").status_code == 404)
        check("and Numbers & credits has no link to it", 'href="/numbers"' not in off.get("/billing").text)

    sample = MockVobiz()
    with TestClient(create_app(settings(urls.dashboard, NUMBERS="1"), sender=sender,
                               vobiz=Vobiz(reader=sample, writer=sample)), follow_redirects=False) as client:
        check("signed out: to the sign-in page", client.get("/numbers").headers.get("location") == "/login")
        sign_in(client, sender, "9800000001")
        check("Numbers & credits links to it", 'href="/numbers"' in client.get("/billing").text)
        text = client.get("/numbers").text
        check("sample numbers say they aren't real", "Sample numbers" in text and "aren’t real" in text)
        check("no live employee: no Buy buttons, and it says why", "Put an employee live first" in text
              and ">Buy<" not in text and 'action="/numbers"' in text)
        check("Landline and Mobile tabs", 'href="/numbers?type=mobile"' in text and 'aria-current="page">Landline' in text)
        asked = len(sample.calls)
        mobile = client.get("/numbers", params={"type": "mobile"}).text
        check("Mobile: none offered for now (92 hidden), without asking Vobiz", "No mobile numbers for now" in mobile
              and "number-row" not in mobile and len(sample.calls) == asked)
        check("Landline: Vobiz is asked to leave the 92 series out", sample.calls[asked - 1][-1] == ("9192",),
              sample.calls[asked - 1])
        check("the numbers, with the series' name and our price", "+91 80470 90000" in text and "Karnataka" in text
              and "<strong>₹749</strong> every 30 days" in text and "No setup fee" in text and "<strong>₹849</strong>" in text)
        check("says no GST is added", "no GST is added" in text)
        check("25 a page, and a way to the next", text.count('class="number-row"') == 25 and "page=2" in text
              and "Page 1 of 2" in text and "type=landline" in text)
        second = client.get("/numbers", params={"page": "2"}).text
        check("page 2: the rest of Gujarat, and no 92-series mobile numbers",
              second.count('class="number-row"') == 15 and "+91 92" not in second, second.count('class="number-row"'))
        found = client.get("/numbers", params={"q": "+91 79"}).text
        check("search by digits (the rest is dropped)", found.count('class="number-row"') == 20
              and 'value="9179"' in found and "Gujarat" in found and "Karnataka" not in found,
              found.count('class="number-row"'))
        check("sidebar: under Numbers & credits", 'aria-current="page"' in text and "/billing" in text)
        none = client.get("/numbers", params={"q": "000000000000"}).text
        check("no match says so", "No numbers with 000000000000 in them" in none)
        check("a page number that isn't one is ignored", client.get("/numbers", params={"page": "x"}).status_code == 200)

    class Broken:
        mode = "live"

        async def inventory(self, **kw):
            raise VobizError("Vobiz did not answer")

    with TestClient(create_app(settings(urls.dashboard, NUMBERS="1"), sender=sender,
                               vobiz=Vobiz(reader=Broken(), writer=MockVobiz())), follow_redirects=False) as client:
        sign_in(client, sender, "9800000004")
        text = client.get("/numbers").text
        check("Vobiz down: says so, no sample banner", "Couldn’t load" in text
              and "Vobiz did not answer" in text and "Sample numbers" not in text)

    with TestClient(create_app(settings(urls.dashboard, NUMBERS="1"), sender=sender), follow_redirects=False) as viewer:
        sign_in(viewer, sender, "9800000002")
        r = viewer.get("/numbers")
        check("a viewer: 403, no numbers", r.status_code == 403 and "Only owners and managers" in r.text
              and "number-row" not in r.text)

    print("\nthe tables (migration 0015)")
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        admin.execute("INSERT INTO vobiz_subaccounts (workspace_id, sub_auth_id) VALUES (%s, 'SA_ABCD1234')", (ws,))
        cols = {r[0] for r in admin.execute("SELECT column_name FROM information_schema.columns "
                                            "WHERE table_name = 'vobiz_subaccounts'")}
        check("no column for a sub-account's token", not any("token" in c or "secret" in c for c in cols), cols)
        try:
            admin.execute("INSERT INTO vobiz_subaccounts (workspace_id, sub_auth_id) VALUES (%s, 'MA_ABCD1234')", (ws,))
            check("only an SA_ id is a sub-account", False)
        except psycopg.errors.Error:
            check("only an SA_ id is a sub-account", True)
        admin.execute("INSERT INTO number_orders (workspace_id, e164, price_mode, monthly_price_paise) "
                      "VALUES (%s, '+918047090000', 'flat', 64900)", (ws,))
        try:
            admin.execute("INSERT INTO number_orders (workspace_id, e164, price_mode, monthly_price_paise) "
                          "VALUES (%s, '+918047090000', 'flat', 64900)", (ws,))
            check("one open order per number", False)
        except psycopg.errors.UniqueViolation:
            check("one open order per number", True)
    with psycopg.connect(urls.dashboard) as conn:
        conn.execute("SELECT set_config('app.workspace_id', %s, false)", (str(ws),))
        check("the dashboard reads its own orders", conn.execute("SELECT count(*) FROM number_orders").fetchone()[0] == 1)
        conn.commit()
        for sql in ("INSERT INTO number_orders (workspace_id, e164, price_mode, monthly_price_paise) "
                    f"VALUES ('{ws}', '+914071000000', 'flat', 1)",
                    "UPDATE number_orders SET monthly_price_paise = 0",
                    f"INSERT INTO vobiz_subaccounts (workspace_id, sub_auth_id) VALUES ('{ws}', 'SA_ZZZZ9999')",
                    "UPDATE vobiz_subaccounts SET kyc_status = 'verified'"):
            try:
                conn.execute(sql)
                check(f"the dashboard may not: {sql.split('(')[0].strip()[:40]}", False)
            except psycopg.errors.InsufficientPrivilege:
                check(f"the dashboard may not: {sql.split('(')[0].strip()[:40]}", True)
            conn.rollback()


async def _workspace(urls):
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        user = admin.execute("INSERT INTO users (phone) VALUES ('+919800000001') RETURNING id").fetchone()[0]
    from dashboard.db import Database
    db = Database(urls.dashboard)
    await db.open()
    try:
        return await onboarding.ensure_workspace(db, user, "Example Solar")
    finally:
        await db.close()


def main() -> None:
    config()
    prices()
    asyncio.run(mock())
    asyncio.run(live())
    asyncio.run(live_writes())
    cli()
    with throwaway_database() as urls:
        pages(urls)
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
