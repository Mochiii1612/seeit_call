"""Finance step 5: our wallets at Vobiz, Sarvam and Cartesia (dashboard/wallets.py, migrations/0019).
How long each lasts, when it is warned or urgent, what to top up by when; the number renewals and
whether the Vobiz wallet covers them; the balances entered by hand; the dashboard's hourly check,
which alerts each level once a day; and that the dashboard can't read the tables themselves.
Needs the laptop's Postgres (dev/compose.yaml); makes and drops its own database. Vobiz is the mock:
no network, no paid request.

    python test_wallets.py
"""

import asyncio
import io
import json
import logging
import os
import sys
import tempfile
import time
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import psycopg  # noqa: E402
from psycopg.rows import dict_row  # noqa: E402

import warnings  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

import httpx  # noqa: E402

from dashboard import cartesia_api, finance as finance_tool, import_employee, wallets  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.vobiz_api import MockVobiz, Vobiz, VobizError  # noqa: E402
from dashboard.wallets import Wallet, WalletRules, assess  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import settings  # noqa: E402
from test_employee_import import example_employee  # noqa: E402
from voice_agent import call_cost  # noqa: E402

NUMBER = "+918000000001"  # Example Solar's, set up by hand: ours
STRANGER = "+918000000999"  # in our Vobiz account, not in Callvilo
OWNER = "owner@example.com"
# Line Rs 1/min, Bulbul Rs 3 and Cartesia Rs 5 per 1,000 characters; a Cartesia credit Rs 0.005.
RATES = {"as_of": "2026-12-13", "usd_to_inr": 90, "gst_percent": 18,
         "wallets": {"cartesia": {"rupees_per_credit": 0.005, "credits_per_character": 1}},
         "line": {"vobiz": {"rupees_per_minute": 1.0, "increment_s": 1}},
         "stt": {"sarvam:saaras:v4": {"rupees_per_minute": 0.5}},
         "tts": {"sarvam:bulbul:v3": {"rupees_per_1k_characters": 3.0},
                 "cartesia:sonic-3.6": {"rupees_per_1k_characters": 5.0}},
         "llm": {"sarvam:qwen38-27b": {"rupees_per_1m_input": 20, "rupees_per_1m_output": 200}}}
INDIA = wallets.INDIA
failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def units() -> None:
    print("the levels (dashboard/wallets.py)")
    now = datetime(2026, 12, 13, 12, 0, tzinfo=INDIA)
    rules = WalletRules()

    def rupees(balance, per_day, **kw) -> Wallet:
        return assess(Wallet("sarvam", "rupees", None if balance is None else Decimal(balance),
                             None if per_day is None else Decimal(per_day), **kw), rules, now)

    w = rupees("300", "10")
    check("30 days left: ok, nothing to top up", (w.level, w.days_left, w.topup) == ("ok", Decimal("30.0"), None),
          (w.level, w.days_left, w.topup))
    w = rupees("65", "10")
    check("6.5 days left: warn; top up to 30 days (₹300 - ₹65 = ₹235, rounded up to ₹500) within 3 days",
          (w.level, w.topup, w.within_days) == ("warn", Decimal(500), 3), (w.level, w.topup, w.within_days))
    check("its line says so", wallets.topup_line(w) == "top up ₹500.00 within 3 days", wallets.topup_line(w))
    w = rupees("70", "30")
    check("2.3 days left: urgent, top up now", (w.level, w.within_days) == ("urgent", 0) and "now" in wallets.topup_line(w),
          (w.level, w.within_days))
    w = rupees("49.99", None)
    check("under the ₹50 floor, nothing used: urgent all the same", w.level == "urgent"
          and any("₹50 floor" in r for r in w.reasons) and w.days_left is None, (w.level, w.reasons))
    w = rupees("1000", "1", entered_at=now - timedelta(days=31))
    check("an entry 31 days old: stale, enter it again", w.level == "stale" and "enter it again" in w.reasons[0], w.reasons)
    w = rupees(None, "1")
    check("no entry: stale, no balance", w.level == "stale" and w.reasons == ["no balance entered yet"], w.reasons)
    v = assess(Wallet("vobiz", "rupees", Decimal("580"), Decimal("10"), renewals=Decimal("590")), rules, now)
    check("Vobiz that can't pay the renewals due soon: urgent, even with 58 days left",
          v.level == "urgent" and any("renewals" in r for r in v.reasons), v.reasons)
    check("its top-up covers the floor and the renewals at least: max(₹300, ₹640) - ₹580, up to ₹500",
          v.topup == Decimal(500), v.topup)
    v = assess(Wallet("vobiz", "rupees", None, None, error="Vobiz could not be read (VobizError: down)"), rules, now)
    check("Vobiz unreadable: unknown, with why", v.level == "unknown" and "down" in v.reasons[0], v.reasons)
    c = assess(Wallet("cartesia", "credits", Decimal("9000"), Decimal("1000"), rupees_per_unit=Decimal("0.005")), rules, now)
    check("Cartesia's floor is ₹50 in credits: 10,000 at ₹0.005; 9,000 is under it",
          c.floor == 10000 and c.level == "urgent", (c.floor, c.level))
    check("credits shown with their rupees", c.amount(c.balance) == "9,000 credits (₹45.00)", c.amount(c.balance))
    c = assess(Wallet("cartesia", "credits", Decimal("15000"), Decimal("1000"), rupees_per_unit=Decimal("0.005"),
                      renews_on=date(2026, 12, 31)), rules, now)
    check("15 days of credits, the plan renews in 18: warned it runs out first; top up in 10,000s",
          c.level == "warn" and any("before the plan renews" in r for r in c.reasons) and c.topup == 20000,
          (c.level, c.reasons, c.topup))
    text = wallets.alert_text(c)
    check("the alert line: who, level, balance, days, reasons, top-up, where to look",
          text.startswith("Cartesia wallet WARN: 15,000 credits") and "15.0 days left" in text
          and "Top up 20,000 credits" in text and "./deploy.sh finance" in text, text)

    print("\nthe renewals")
    from dashboard.vobiz_api import OwnedNumber
    owned = [OwnedNumber("+911", "active", "", date(2026, 12, 15), Decimal(500), "INR"),
             OwnedNumber("+912", "pending_release", "", date(2026, 12, 14), Decimal(500), "INR"),
             OwnedNumber("+913", "active", "", None, None, "INR")]
    r = wallets.renewals_of(owned, Decimal("1.18"))
    check("a number being released doesn't renew; one with no fee given counts ₹500; with GST",
          [(x.e164, x.rupees) for x in r] == [("+911", Decimal("590.00")), ("+913", Decimal("590.00"))], r)
    check("due within 3 days counts, a date not given doesn't",
          wallets.renewals_due(r, date(2026, 12, 13), 3) == Decimal("590.00")
          and wallets.renewals_due(r, date(2026, 12, 13), 1) == 0)
    from dashboard.vobiz_api import parse_owned
    got = parse_owned({"items": [{"e164": "+918064265528", "status": "active", "next_billing_date": "2027-01-02T15:40:38.510826Z"},
                                 {"e164": "+918064265529", "status": "active", "next_billing_date": "2027-01-02T20:00:00Z"},
                                 {"e164": "+918064265530", "status": "active", "next_billing_date": "2027-01-02"}]})
    check("Vobiz's billing time (UTC) read as an India date: 15:40Z is 2 Jan, 20:00Z is 3 Jan",
          [o.next_billing for o in got] == [date(2027, 1, 2), date(2027, 1, 3), date(2027, 1, 2)], got)
    check("a purchase must leave the floor plus the renewals due", wallets.purchase_floor(rules, r, date(2026, 12, 13))
          == Decimal("640.00"))


def seed(urls, ws) -> None:
    """Two days ago a call: 70 min on the line (Rs 70) and 7,000 Cartesia characters. Yesterday a greeting:
    7,000 Bulbul characters (Rs 21). Ten days ago, outside the 7: a greeting of 100,000 (Rs 300).
    Entered 3 days ago: Sarvam Rs 100, Cartesia 20,000 credits renewing in 10 days."""
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        call = admin.execute(
            "INSERT INTO calls (workspace_id, provider, provider_call_id, direction, from_number, to_number, started_at,"
            " ended_at, duration_s) VALUES (%s, 'vobiz', 'W-1', 'inbound', '', '', now() - interval '2 days',"
            " now() - interval '2 days' + interval '70 minutes', 4200) RETURNING id", (ws,)).fetchone()[0]
        admin.execute("INSERT INTO usage_log (workspace_id, call_id, kind, model, characters, billed_minutes, ok, at) VALUES"
                      " (%s, %s, 'call_line', 'vobiz', 0, 70, true, now() - interval '2 days'),"
                      " (%s, %s, 'call_tts', 'cartesia:sonic-3.6', 7000, 0, true, now() - interval '2 days')",
                      (ws, call, ws, call))
        admin.execute("INSERT INTO usage_log (workspace_id, kind, model, characters, ok, at) VALUES"
                      " (%s, 'greeting', 'bulbul:v3', 7000, true, now() - interval '1 day'),"
                      " (%s, 'greeting', 'bulbul:v3', 100000, true, now() - interval '10 days'),"
                      " (%s, 'greeting', 'bulbul:v3', 5000, false, now() - interval '1 day')", (ws, ws, ws))
        admin.execute("INSERT INTO provider_balances (provider, amount, unit, entered_at) VALUES"
                      " ('sarvam', 500, 'rupees', now() - interval '20 days'),"
                      " ('sarvam', 100, 'rupees', now() - interval '3 days')")
        admin.execute("INSERT INTO provider_balances (provider, amount, unit, renews_on, entered_at) VALUES"
                      " ('cartesia', 20000, 'credits', (now() AT TIME ZONE 'Asia/Kolkata')::date + 10, now() - interval '3 days')")


def mock_vobiz(wallet: str) -> MockVobiz:
    today = datetime.now(INDIA).date()
    m = MockVobiz(wallet_rupees=Decimal(wallet))
    m.owned[NUMBER] = {"app_id": "x", "status": "active", "fee": Decimal("500"), "next_billing": today + timedelta(days=2)}
    m.owned[STRANGER] = {"app_id": "", "status": "active", "fee": Decimal("500"), "next_billing": today + timedelta(days=20)}
    m.owned["+918000000998"] = {"app_id": "", "status": "pending_release", "fee": Decimal("500"),
                                "next_billing": today + timedelta(days=1)}
    return m


def gathered(urls) -> None:
    print("\nmeasured from the database (migrations/0019)")
    with psycopg.connect(urls.admin, row_factory=dict_row) as conn:
        found = finance_tool.wallet_report(conn, mock_vobiz("700"), WalletRules())
        out = io.StringIO()
        with redirect_stdout(out):
            finance_tool.print_wallets(found)
    v, s, c = (found["wallets"][p] for p in ("vobiz", "sarvam", "cartesia"))
    # Vobiz: calls Rs 70 x 1.18 / 7 = 11.80 a day; rent 2 x Rs 590 / 30 = 39.33 a day.
    check("Vobiz: the API's balance; a day: calls with GST + rent over 30 days; renewals due in 3 days ₹590",
          v.balance == 700 and round(v.per_day, 2) == Decimal("51.13") and v.renewals == Decimal("590.00")
          and v.level == "ok", (v.balance, v.per_day, v.renewals, v.level))
    check("Sarvam: the newest entry (₹100, 3 days ago) less ₹21 since, before GST; ₹3 a day (the failed request "
          "and the one 10 days ago not counted)", s.balance == Decimal("79") and s.per_day == Decimal("3")
          and s.level == "ok" and "entered 3 days ago" in s.source, (s.balance, s.per_day, s.source))
    check("Cartesia: 20,000 credits less 7,000 characters since; 1,000 a day; 13 days, renews in 10: ok",
          c.balance == 13000 and c.per_day == 1000 and c.level == "ok", (c.balance, c.per_day, c.level, c.reasons))
    nums = {n["e164"]: n for n in found["numbers"]}
    check("renewals: ours and the one not in Callvilo; the one being released left out",
          set(nums) == {NUMBER, STRANGER}, list(nums))
    check("owners: ours on Example Solar (no order), ours not in Callvilo",
          nums[NUMBER]["owner"] == "ours (on Example Solar)" and nums[STRANGER]["owner"] == "ours, not in Callvilo",
          [n["owner"] for n in nums.values()])
    # ₹700 - 2 days of calls (₹23.60) - ₹590 = ₹86.40; then 20 days (₹236) and both renewals: short by ₹716.
    check("covered: the first with ₹86.40 left; the second not, short by ₹716",
          nums[NUMBER]["left_after"] == Decimal("86.40") and nums[STRANGER]["left_after"] == Decimal("-716.00"),
          [n["left_after"] for n in nums.values()])
    text = out.getvalue()
    check("printed: each wallet, its source, days left, the floor in credits, the renewals and the purchase rule",
          all(x in text for x in ("Vobiz", "Sarvam", "Cartesia", "read from Vobiz now", "entered 3 days ago",
                                  "days left", "floor ₹50 = 10,000 credits", "Number renewals",
                                  "NOT COVERED (short by ₹716.00)", "a number purchase must leave ₹640.00"))
          and "no end in sight" not in text, text)

    with psycopg.connect(urls.admin, row_factory=dict_row) as conn:
        broke = finance_tool.wallet_report(conn, mock_vobiz("580"), WalletRules())
        blind = finance_tool.wallet_report(conn, MockVobiz(fail={"wallet": VobizError("no answer")}), WalletRules())
        none = finance_tool.wallet_report(conn, None, WalletRules(), "VOBIZ_INVENTORY is mock")
    v = broke["wallets"]["vobiz"]
    check("₹580 can't pay the ₹590 due in 2 days: urgent; top up to 30 days (₹1,534 - ₹580, up to ₹1,000) now",
          v.level == "urgent" and v.within_days == 0 and v.topup == Decimal(1000), (v.level, v.topup, v.reasons))
    check("Vobiz unreadable: unknown, the renewals not known", blind["wallets"]["vobiz"].level == "unknown"
          and blind["numbers"] == [], blind["wallets"]["vobiz"].reasons)
    check("no live reader here: says why", "VOBIZ_INVENTORY is mock" in none["wallets"]["vobiz"].error)


def cartesia_reader(status: int = 200, body: object = None, seen: list | None = None):
    """A CartesiaReader against httpx.MockTransport: no network."""
    def answer(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(status, json=body if body is not None else
                              {"remaining_credits": 250000, "remaining_agent_cents": 4210, "as_of": "2026-12-15T04:30:00Z"})
    return cartesia_api.CartesiaReader("sk_car_admin_" + "x" * 20, transport=httpx.MockTransport(answer))


class Broken:
    async def balance(self):
        raise cartesia_api.CartesiaError("the admin key was refused (HTTP 401)")


def cartesia(urls) -> None:
    print("\nCartesia read from Cartesia (GET /balance, an admin key)")
    seen = []
    b = asyncio.run(cartesia_reader(seen=seen).balance())
    check("read: the credits and when; the admin key as a bearer, Cartesia-Version 2026-08-14",
          b.credits == 250000 and b.as_of == datetime(2026, 12, 15, 4, 30, tzinfo=b.as_of.tzinfo)
          and str(seen[0].url) == "https://api.cartesia.ai/balance"
          and seen[0].headers["authorization"] == "Bearer sk_car_admin_" + "x" * 20
          and seen[0].headers["cartesia-version"] == "2026-08-14", (b, seen[0].headers if seen else None))
    refused = []
    for label, reader in (("401", cartesia_reader(401, {"error": "no"})), ("500", cartesia_reader(500, {})),
                          ("no credits", cartesia_reader(200, {"as_of": "2026-12-15T04:30:00Z"})),
                          ("credits not a whole number", cartesia_reader(200, {"remaining_credits": "5", "as_of": "2026-12-15T04:30:00Z"})),
                          ("no time zone", cartesia_reader(200, {"remaining_credits": 5, "as_of": "2026-12-15T04:30:00"}))):
        try:
            asyncio.run(reader.balance())
        except cartesia_api.CartesiaError as exc:
            refused.append((label, str(exc)))
    check("anything else: CartesiaError, saying what", len(refused) == 5 and "refused (HTTP 401)" in refused[0][1], refused)

    class S:
        cartesia_admin_key = ""
    check("no key in the settings: no reader (the entered figure is used)", cartesia_api.reader_of(S()) is None)
    from dashboard.config import ConfigError, load_dashboard_settings
    base = {"CALLVILO_ENV": "development", "DATABASE_URL": "postgresql://x@127.0.0.1/x", "CALLVILO_SECRET": "s" * 40,
            "OTP_SENDER": "dev"}
    good = load_dashboard_settings({**base, "CARTESIA_ADMIN_API_KEY": "sk_car_admin_abcdEFGH1234"})
    try:
        load_dashboard_settings({**base, "CARTESIA_ADMIN_API_KEY": "sk_car_abcdEFGH1234"})
        bad = False
    except ConfigError as exc:
        bad = "admin key" in str(exc)
    check("the setting: an admin key kept out of repr; a normal key refused",
          good.cartesia_admin_key == "sk_car_admin_abcdEFGH1234" and "sk_car_admin" not in repr(good) and bad)

    with psycopg.connect(urls.admin, row_factory=dict_row) as conn:
        live = finance_tool.wallet_report(conn, mock_vobiz("700"), WalletRules(), cartesia=cartesia_reader())
        broke = finance_tool.wallet_report(conn, mock_vobiz("700"), WalletRules(), cartesia=Broken())
        out = io.StringIO()
        with redirect_stdout(out):
            finance_tool.print_wallets(live)
    c = live["wallets"]["cartesia"]
    renew = (datetime.now(INDIA).date() + timedelta(days=10))
    check("with the key: Cartesia's figure, not the one entered; the plan's renewal from the entry; ok",
          c.balance == 250000 and c.entered_at is None and c.renews_on == renew and c.level == "ok"
          and c.source.startswith("read from Cartesia now (as of 15 Dec 10:00)") and "renews on" in c.source,
          (c.balance, c.source, c.level, c.reasons))
    check("  printed so", "read from Cartesia now" in out.getvalue(), out.getvalue())
    c = broke["wallets"]["cartesia"]
    check("the read fails: the entered figure (20,000 less 7,000), said, and stale so it is alerted",
          c.balance == 13000 and c.level == "stale" and c.source.startswith("Cartesia could not be read (the admin key "
          "was refused (HTTP 401)); the figure entered by hand instead: 20,000 credits entered")
          and any("cartesia-admin-key" in r for r in c.reasons), (c.balance, c.level, c.source, c.reasons))

    async def no_rows(sql, params):
        return []
    found = asyncio.run(wallets.gather(no_rows, None, RATES, Decimal("1.18"), WalletRules(), datetime.now(INDIA),
                                       cartesia_reader=Broken()))
    c = found["wallets"]["cartesia"]
    check("  and with nothing entered either: unknown, saying why", c.level == "unknown"
          and c.reasons == ["Cartesia could not be read (the admin key was refused (HTTP 401))"], (c.level, c.reasons))
    found = asyncio.run(wallets.gather(no_rows, None, RATES, Decimal("1.18"), WalletRules(), datetime.now(INDIA),
                                       cartesia_reader=cartesia_reader()))
    check("  read with nothing entered: Cartesia's figure, no renewal date, never stale",
          found["wallets"]["cartesia"].balance == 250000 and found["wallets"]["cartesia"].renews_on is None
          and found["wallets"]["cartesia"].level == "ok", found["wallets"]["cartesia"].reasons)


def entered(urls) -> None:
    print("\nentering a balance (./deploy.sh provider-balance)")
    with psycopg.connect(urls.admin, row_factory=dict_row) as conn:
        said = finance_tool.record_balance(conn, ["sarvam", "1250.50"])
        renew = (datetime.now(INDIA).date() + timedelta(days=20)).isoformat()
        said2 = finance_tool.record_balance(conn, ["cartesia", "80000", renew])
        refused = []
        for args in (["sarvam"], ["sarvam", "-1"], ["sarvam", "12.345"], ["sarvam", "nan"], ["sarvam", "10", "x"],
                     ["cartesia", "80000"], ["cartesia", "1.5", renew], ["cartesia", "100", "2020-01-01"],
                     ["cartesia", "100", "soon"], ["groq", "5"]):
            try:
                finance_tool.record_balance(conn, args)
            except ValueError:
                refused.append(args)
        latest = {r["provider"]: r for r in conn.execute("SELECT * FROM latest_provider_balances()")}
    check("saved, and said so", "₹1,250.50 saved" in said and "80,000 credits" in said2, (said, said2))
    check("anything else refused, nothing saved", len(refused) == 10, refused)
    check("the newest entry is the one used", latest["sarvam"]["amount"] == Decimal("1250.50")
          and latest["cartesia"]["amount"] == 80000 and str(latest["cartesia"]["renews_on"]) == renew, latest)


def closed(urls) -> None:
    print("\nthe dashboard's way in")
    with psycopg.connect(urls.dashboard, autocommit=True, row_factory=dict_row) as dash:
        for table in ("provider_balances", "wallet_alerts"):
            try:
                dash.execute(f"SELECT count(*) FROM {table}")
                check(f"the dashboard can't read {table}", False)
            except psycopg.errors.InsufficientPrivilege:
                check(f"the dashboard can't read {table}", True)
        usage = dash.execute("SELECT * FROM wallet_usage(now() - interval '7 days')").fetchall()
        check("it can run wallet_usage: usage only, no workspace or call", usage and set(usage[0]) == {
            "kind", "model", "input_tokens", "cached_tokens", "output_tokens", "characters", "audio_seconds",
            "billed_minutes"}, usage[:1])
        first = dash.execute("SELECT claim_wallet_alert('sarvam', 'warn', 'x') AS f").fetchone()["f"]
        again = dash.execute("SELECT claim_wallet_alert('sarvam', 'warn', 'x') AS f").fetchone()["f"]
        worse = dash.execute("SELECT claim_wallet_alert('sarvam', 'urgent', 'x') AS f").fetchone()["f"]
        check("an alert is claimed once a day per level; a worse level still goes", (first, again, worse) == (True, False, True))
        try:
            dash.execute("INSERT INTO provider_balances (provider, amount, unit) VALUES ('sarvam', 1, 'rupees')")
            check("the dashboard can't enter a balance", False)
        except psycopg.errors.InsufficientPrivilege:
            check("the dashboard can't enter a balance", True)


def watched(urls) -> None:
    print("\nthe dashboard's hourly check")
    records: list[logging.LogRecord] = []

    class Keep(logging.Handler):
        def emit(self, record):
            records.append(record)

    keep = Keep(level=logging.INFO)
    logging.getLogger("dashboard.web").addHandler(keep)
    logging.getLogger("dashboard.web").setLevel(logging.INFO)
    m = mock_vobiz("580")
    m.mode = "live"  # as if VOBIZ_INVENTORY=live
    try:
        for _ in range(2):  # a restart the same day alerts nothing new
            app = create_app(settings(urls.dashboard), vobiz=Vobiz(reader=m, writer=MockVobiz(), app_id="mock-app"),
                             watch_numbers=False, watch_losses=False, watch_wallets=True)
            with TestClient(app):
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline and not any("wallets:" in r.getMessage() and "checked every" in
                                                              r.getMessage() for r in records):
                    time.sleep(0.05)
                time.sleep(1.0)
    finally:
        logging.getLogger("dashboard.web").removeHandler(keep)
    alerts = [r.getMessage() for r in records if r.getMessage().startswith("wallet alert:")]
    check("Vobiz urgent alerted once over two starts, in the journal", len([a for a in alerts if "Vobiz" in a]) == 1
          and "URGENT" in alerts[0] and "renewals" in alerts[0], alerts)
    check("nothing for the wallets that are fine", not [a for a in alerts if "Sarvam" in a], alerts)
    check("the start-up line says what is checked", any("wallets: checked every 60 min (Vobiz read from its API" in
                                                        r.getMessage() for r in records))
    calls = [c for c in m.calls if c[0] not in ("wallet", "owned")]
    check("read only: nothing but the balance and our number list asked", calls == [], calls)


def main() -> None:
    units()
    real = call_cost.RATES_FILE
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        example_employee(Path(tmp))
        os.environ["EMPLOYEES_DIR"] = tmp
        ids = import_employee.load(urls.admin, import_employee.export("examplesolar"), owner_email=OWNER, number=NUMBER)
        path = Path(tmp) / "rates.json"
        path.write_text(json.dumps(RATES))
        call_cost.RATES_FILE = path
        try:
            seed(urls, ids["workspace_id"])
            gathered(urls)
            cartesia(urls)
            closed(urls)
            watched(urls)
            entered(urls)
        finally:
            call_cost.RATES_FILE = real
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
