"""Finance steps 1 and 2: what each call earned us and cost us (call_finance, migrations/0017),
written by the agent with the call; the backfill of older calls; that customers never see it (the
dashboard role cannot read the table); and the loss guard (migrations/0018): a charged call that
lost money is alerted once, with why. Needs the laptop's Postgres (dev/compose.yaml); makes and
drops its own database. No network, no paid request.

    python test_finance.py
"""

import asyncio
import json
import logging
import os
import sys
import tempfile
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import psycopg  # noqa: E402

import warnings  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import finance as finance_tool, import_employee, web  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import settings  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from test_employee_import import example_employee  # noqa: E402
from voice_agent import call_cost, call_records, finance, pricing  # noqa: E402
from voice_agent.call_cost import Use  # noqa: E402

NUMBER = "+918000000001"
OWNER = "owner@example.com"
# Round numbers: line Rs 1/min, STT Rs 0.50/min, Bulbul Rs 3 and Cartesia Rs 5 per 1,000 characters,
# the LLM Rs 20 in / Rs 5 cached / Rs 200 out per 1M tokens; Groq in dollars at Rs 90.
RATES = {"as_of": "2026-12-12", "usd_to_inr": 90, "gst_percent": 18,
         "line": {"vobiz": {"rupees_per_minute": 1.0, "increment_s": 1}},
         "stt": {"sarvam:saaras:v4": {"rupees_per_minute": 0.5}},
         "tts": {"sarvam:bulbul:v3": {"rupees_per_1k_characters": 3.0},
                 "cartesia:sonic-3.6": {"rupees_per_1k_characters": 5.0},
                 "cartesia:sonic-3": {"rupees_per_1k_characters": None}},
         "llm": {"sarvam:qwen38-27b": {"rupees_per_1m_input": 20, "rupees_per_1m_cached": 5, "rupees_per_1m_output": 200},
                 "groq:openai/gpt-oss-120b": {"usd_per_1m_input": 1.0, "usd_per_1m_cached": 0.5,
                                              "usd_per_1m_output": 2.0}}}
failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


# A 2-minute call: line 2 min = Rs 2, STT 120 s = Rs 1, 1,000 Bulbul characters = Rs 3,
# 100k input (40k cached) + 1k output = Rs 1.20 + 0.20 + 0.20 = Rs 1.60. Before GST Rs 7.60.
USES = (Use("line", "vobiz", billed_minutes=2), Use("stt", "sarvam:saaras:v4", audio_seconds=120),
        Use("tts", "sarvam:bulbul:v3", characters=1000),
        Use("llm", "sarvam:qwen38-27b", input_tokens=100_000, cached_tokens=40_000, output_tokens=1000, estimated=True))


def units() -> None:
    print("a call's row, worked out (voice_agent/finance.py)")
    row = finance.finance_row(seconds=119.2, uses=USES, revenue_paise=1000, list_price_paise=1000, tier="standard",
                              not_charged="", rates=RATES)
    check("costs by provider, with 18% GST: Vobiz Rs 2.36, Sarvam Rs 6.6080", row.costs["vobiz"] == Decimal("236.0000")
          and row.costs["sarvam"] == Decimal("660.8000") and row.costs["cartesia"] == 0, row.costs)
    check("the total and the margin: Rs 8.968 cost, Rs 1.032 margin on Rs 10",
          row.cost_paise == Decimal("896.8") and row.margin_paise == Decimal("103.2"), (row.cost_paise, row.margin_paise))
    check("seconds rounded up, estimated part flagged, complete, the rates' date",
          row.seconds == 120 and row.estimated and row.complete and row.rates_as_of == "2026-12-12")
    check("the parts before GST and the usage behind them, for the loss reasons",
          row.parts["before_gst_rupees"]["tts"] == 3.0 and row.parts["tts_characters"] == 1000
          and row.parts["llm_input_tokens"] == 100_000 and row.parts["line_minutes"] == 2, row.parts)
    cart = finance.finance_row(seconds=60, uses=(Use("tts", "cartesia:sonic-3.6", characters=1000),
                                                 Use("llm", "groq:openai/gpt-oss-120b", input_tokens=1_000_000)),
                               revenue_paise=0, list_price_paise=700, tier="premium", not_charged="credits_off",
                               rates=RATES)
    check("Cartesia and Groq (dollars at Rs 90) under their own names",
          cart.costs["cartesia"] == Decimal("590.0000") and cart.costs["groq"] == Decimal("10620.0000"), cart.costs)
    gap = finance.finance_row(seconds=60, uses=(Use("tts", "cartesia:sonic-3", characters=500),), revenue_paise=0,
                              list_price_paise=500, tier="standard", not_charged="credits_off", rates=RATES)
    check("a part with no rate: left out, the row marked incomplete", not gap.complete and gap.cost_paise == 0)
    blank = finance.finance_row(seconds=60, uses=(), revenue_paise=0, list_price_paise=500, tier="standard",
                                not_charged="credits_off", rates=RATES)
    check("a call that talked with no usage at all: cost not known, incomplete", not blank.complete)
    check("no GST in rates.json: 18% by default", finance.gst_percent({}) == 18)
    for bad in ({"gst_percent": 120}, {"gst_percent": "x"}, {"gst_percent": True}):
        try:
            finance.gst_percent(bad)
            check(f"a bad GST is refused: {bad}", False)
        except ValueError:
            check(f"a bad GST is refused: {bad}", True)
    try:
        finance.finance_row(seconds=60, uses=(), revenue_paise=500, list_price_paise=500, tier="standard",
                            not_charged="credits_off", rates=RATES)
        check("revenue with a not-charged reason is refused", False)
    except ValueError:
        check("revenue with a not-charged reason is refused", True)
    check("the real rates.json has GST 18% and every provider maps",
          finance.gst_percent(call_cost.load_rates()) == 18
          and {finance.provider_of(Use("x", m)) for m in ("vobiz", "sarvam:bulbul:v3", "cartesia:sonic-3.6",
                                                         "groq:openai/gpt-oss-120b", "exotel")}
          == {"vobiz", "sarvam", "cartesia", "groq", "other"})
    check("pricing.json: the minimum top-up is Rs 100", pricing.load_pricing().min_topup == 10000)

    print("\nwhy a call lost money (finance.loss_reasons)")
    heavy = {"before_gst_rupees": {"line": 0.6, "stt": 0.5, "tts": 4.5, "llm": 2.0, "details": 0.05},
             "tts_characters": 1500, "llm_input_tokens": 90_000, "models": ["vobiz", "sarvam:bulbul:v3"]}
    why = finance.loss_reasons(seconds=60, tier="standard", revenue_paise=500, cost_paise=948, cost_estimated=True,
                               gst_percent=18, parts=heavy)
    check("a talkative minute: the voice first (characters a minute), then AI replies (tokens), then the estimate",
          len(why) == 3 and why[0].startswith("voice ₹5.31 a minute (1500 characters a minute")
          and why[1].startswith("AI replies ₹2.36 a minute (90,000 tokens") and "estimated" in why[2], why)
    short = finance.loss_reasons(seconds=12, tier="standard", revenue_paise=100, cost_paise=120, cost_estimated=False,
                                 gst_percent=18, parts={"before_gst_rupees": {"line": 0.2, "details": 0.5}})
    check("a 12 s call: named as short, with the after-call notes' cost",
          short[0].startswith("a short call (12 s)") and "₹0.59" in short[0], short)
    cart = finance.loss_reasons(seconds=60, tier="standard", revenue_paise=500, cost_paise=600, cost_estimated=False,
                                gst_percent=18, parts={"before_gst_rupees": {"tts": 1.5},
                                                       "models": ["cartesia:sonic-3.6"]})
    check("a Cartesia voice at the standard price is named", "a Cartesia voice charged at the standard price" in cart)
    plain = finance.loss_reasons(seconds=60, tier="standard", revenue_paise=500, cost_paise=510, cost_estimated=False,
                                 gst_percent=18, parts={"before_gst_rupees": {"line": 0.6, "stt": 0.5, "tts": 1.8,
                                                                              "llm": 0.6, "details": 0.8}})
    check("nothing out of the ordinary: the biggest part is named", plain == [
        "no single part out of the ordinary; the biggest was voice ₹2.12 of ₹5.10"], plain)
    line = finance.loss_line({"workspace": "Shop", "started_at": datetime(2026, 12, 12, 8, 0, tzinfo=timezone.utc),
                              "seconds": 75, "tier": "standard", "revenue_paise": 625, "cost_paise": Decimal("700.5"),
                              "cost_estimated": False, "gst_percent": 18, "parts": heavy})
    check("the alert's line: workspace, India time, length, the money, why",
          line.startswith("Shop, 12 Dec 13:30, 1 min 15 s standard: charged ₹6.25, cost ₹7.01 with GST, lost ₹0.76."
                          " Why: voice"), line)


def record(cid: str, seconds: float, **kw) -> call_records.CallRecord:
    now = time.time()
    return call_records.CallRecord(
        provider="vobiz", provider_call_id=cid, direction="inbound", from_number="+919000000123", to_number=NUMBER,
        started_at=now - seconds, ended_at=now, language="en", languages=("en",), end_reason="caller hung up",
        recording_path="", summary="", outcome=kw.pop("outcome", "just_asking"),
        turns=(call_records.Turn("agent", "Namaste!"), call_records.Turn("caller", "Hello")),
        caller_spoke=True, usage=kw.pop("usage", USES), **kw)


def rows(admin_url: str) -> dict:
    with psycopg.connect(admin_url) as conn:
        found = conn.execute(
            "SELECT c.provider_call_id, f.* FROM call_finance f LEFT JOIN calls c ON c.id = f.call_id").fetchall()
        names = [d.name for d in conn.execute("SELECT * FROM call_finance LIMIT 0").description]
    return {r[0]: dict(zip(names, r[1:])) for r in found}


async def written(urls, ids) -> None:
    print("\nwritten by the agent with the call (voice_agent/call_records.py)")
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        admin.execute("INSERT INTO credit_ledger (workspace_id, kind, amount_paise, note, actor)"
                      " VALUES (%s, 'topup', 100000, 'test', 'admin')", (ids["workspace_id"],))
    out = await call_records.write(urls.agent, record("CALL-PAID", 119.2, version_used=True, charge=True,
                                                      voice_backend="sarvam"))
    got = rows(urls.admin)["CALL-PAID"]
    check("a charged call: revenue = its charge (Rs 10 for 120 s at Rs 5), list price the same",
          got["revenue_paise"] == 1000 and got["list_price_paise"] == 1000 and got["not_charged"] == "", got)
    check("its costs by provider with GST, total, and the log line shows cost and margin (admin journal only)",
          got["cost_vobiz_paise"] == Decimal("236") and got["cost_sarvam_paise"] == Decimal("660.8")
          and got["cost_paise"] == Decimal("896.8") and got["gst_percent"] == 18
          and "cost ₹8.97 with GST, margin ₹1.03" in out, (got, out))
    check("not backfilled; the usage summary is stored", not got["backfilled"] and got["parts"]["tts_characters"] == 1000)
    await call_records.write(urls.agent, record("CALL-FREE", 60, version_used=True, charge=False, voice_backend="cartesia"))
    await call_records.write(urls.agent, record("CALL-FALLBACK", 60, version_used=False, charge=True))
    await call_records.write(urls.agent, record("CALL-BUSY", 5, version_used=True, charge=True, no_credit=True))
    all_rows = rows(urls.admin)
    check("credits off: no revenue, the premium list price (Rs 7 a minute), why",
          all_rows["CALL-FREE"]["revenue_paise"] == 0 and all_rows["CALL-FREE"]["list_price_paise"] == 700
          and all_rows["CALL-FREE"]["tier"] == "premium" and all_rows["CALL-FREE"]["not_charged"] == "credits_off",
          all_rows["CALL-FREE"])
    check("the fallback employee answered: not charged, says so", all_rows["CALL-FALLBACK"]["not_charged"] == "fallback")
    check("the busy line: not charged, no credit", all_rows["CALL-BUSY"]["not_charged"] == "no_credit")
    again = await call_records.write(urls.agent, record("CALL-PAID", 119.2, version_used=True, charge=True))
    check("a record written twice: one row", again == "already written" and len(rows(urls.admin)) == 4)
    check("the uncharged and the profitable are no losses", all(r["cost_paise"] <= r["revenue_paise"] or r["revenue_paise"] == 0
                                                             for r in rows(urls.admin).values()))

    real = call_cost.RATES_FILE
    broken = Path(tempfile.mkdtemp()) / "rates.json"
    broken.write_text(json.dumps({**RATES, "gst_percent": "lots"}))
    call_cost.RATES_FILE = broken
    try:
        out = await call_records.write(urls.agent, record("CALL-NORATES", 30, version_used=True, charge=True))
    finally:
        call_cost.RATES_FILE = real
    with psycopg.connect(urls.admin) as conn:
        written_call = conn.execute("SELECT count(*) FROM calls WHERE provider_call_id = 'CALL-NORATES'").fetchone()[0]
        charged = conn.execute("SELECT count(*) FROM credit_ledger l JOIN calls c ON c.id = l.call_id"
                               " WHERE c.provider_call_id = 'CALL-NORATES'").fetchone()[0]
    check("rates.json unusable: the call is still written and charged, only its finance row is missing",
          written_call == 1 and charged == 1 and "CALL-NORATES" not in rows(urls.admin), out)

    print("\ncustomers never see it")
    for role, url in (("dashboard", urls.dashboard), ("agent", urls.agent)):
        try:
            with psycopg.connect(url) as conn:
                conn.execute("SELECT count(*) FROM call_finance").fetchone()
            check(f"the {role} role cannot read call_finance", False)
        except psycopg.errors.InsufficientPrivilege:
            check(f"the {role} role cannot read call_finance", True)
    try:
        with psycopg.connect(urls.dashboard) as conn:
            conn.execute("INSERT INTO call_finance (workspace_id, started_at, seconds, tier, revenue_paise,"
                         " list_price_paise, not_charged, cost_paise, gst_percent, cost_complete, cost_estimated)"
                         " VALUES (%s, now(), 1, 'standard', 0, 0, 'credits_off', 0, 18, true, false)",
                         (ids["workspace_id"],))
        check("nor write it", False)
    except psycopg.errors.InsufficientPrivilege:
        check("nor write it", True)

    print("\nthe loss guard (migrations/0018)")
    LOSSY = (Use("line", "vobiz", billed_minutes=1), Use("tts", "sarvam:bulbul:v3", characters=2000),
             Use("llm", "sarvam:qwen38-27b", input_tokens=150_000, output_tokens=500))
    out = await call_records.write(urls.agent, record("CALL-LOSS", 60, version_used=True, charge=True,
                                                      voice_backend="sarvam", usage=LOSSY))
    check("the agent's log line says it was a loss", "A LOSS" in out, out)
    with psycopg.connect(urls.dashboard) as conn:
        claimed = conn.execute("SELECT workspace, revenue_paise, cost_paise, seconds FROM claim_loss_alerts(20)").fetchall()
        conn.commit()
        again = conn.execute("SELECT * FROM claim_loss_alerts(20)").fetchall()
        conn.commit()
    check("the dashboard claims it (and only it: the profitable call is not a loss), once",
          len(claimed) == 1 and claimed[0][1] == 500 and claimed[0][2] > 500 and again == [], (claimed, again))
    with psycopg.connect(urls.admin, row_factory=psycopg.rows.dict_row) as conn:
        found = finance_tool.losses(conn, 30)
    check("./deploy.sh finance losses: the charged loss, with why",
          len(found["charged"]) == 1 and "Why: voice" in found["charged"][0]["line"], found["charged"])
    await call_records.write(urls.agent, record("CALL-LOSS-2", 60, version_used=True, charge=True,
                                                voice_backend="sarvam", usage=LOSSY))
    seen = []

    class Catch(logging.Handler):
        def emit(self, rec):
            seen.append(rec.getMessage())
    handler = Catch()
    logging.getLogger("dashboard.web").addHandler(handler)
    level = logging.getLogger("dashboard.web").level
    logging.getLogger("dashboard.web").setLevel(logging.INFO)
    real_every = web.LOSS_WATCH_S
    web.LOSS_WATCH_S = 0.05
    try:
        with TestClient(create_app(settings(urls.dashboard), watch_numbers=False)):
            for _ in range(60):
                if any("finance alert:" in m for m in seen):
                    break
                await asyncio.sleep(0.05)
    finally:
        web.LOSS_WATCH_S = real_every
        logging.getLogger("dashboard.web").removeHandler(handler)
        logging.getLogger("dashboard.web").setLevel(level)
    alerts = [m for m in seen if "finance alert:" in m]
    check("the dashboard's loss guard alerts the new loss once, with the workspace and why",
          len(alerts) == 1 and "a charged call cost us more than it was charged" in alerts[0]
          and "Why: voice" in alerts[0] and "not emailed: needs EMAIL_SENDER and ALERT_EMAIL" in " ".join(seen),
          seen[-6:])

    print("\nafter the call is gone (90-day retention)")
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        admin.execute("DELETE FROM calls WHERE provider_call_id = 'CALL-FREE'")
        left = admin.execute("SELECT call_id, revenue_paise, list_price_paise FROM call_finance"
                             " WHERE list_price_paise = 700").fetchone()
    check("the finance row stays, without the call", left is not None and left[0] is None and left[2] == 700, left)


def backfilled(urls, ids) -> None:
    print("\nthe backfill of older calls (./deploy.sh finance backfill)")
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        ws = ids["workspace_id"]
        version = admin.execute("SELECT live_version_id FROM employees WHERE workspace_id = %s LIMIT 1", (ws,)).fetchone()[0]
        old = admin.execute(
            "INSERT INTO calls (workspace_id, employee_version_id, provider, provider_call_id, direction, from_number,"
            " to_number, started_at, ended_at, duration_s) VALUES (%s, %s, 'vobiz', 'CALL-OLD', 'inbound', '', '',"
            " now() - interval '3 days', now() - interval '3 days' + interval '120 seconds', 120) RETURNING id",
            (ws, version)).fetchone()[0]
        admin.execute(
            "INSERT INTO usage_log (workspace_id, call_id, kind, model, characters, billed_minutes, ok) VALUES"
            " (%s, %s, 'call_line', 'vobiz', 0, 2, true), (%s, %s, 'call_tts', 'cartesia:sonic-3.6', 1000, 0, true)",
            (ws, old, ws, old))
        admin.execute(
            "INSERT INTO calls (workspace_id, provider, provider_call_id, direction, from_number, to_number,"
            " started_at, ended_at, duration_s) VALUES (%s, 'vobiz', 'CALL-ANCIENT', 'inbound', '', '',"
            " now() - interval '20 days', now() - interval '20 days' + interval '30 seconds', 30)", (ws,))
    real = call_cost.RATES_FILE
    path = Path(tempfile.mkdtemp()) / "rates.json"
    path.write_text(json.dumps(RATES))
    call_cost.RATES_FILE = path
    try:
        os.environ["ADMIN_DATABASE_URL"] = urls.admin
        with psycopg.connect(urls.admin, row_factory=psycopg.rows.dict_row) as conn:
            done = finance_tool.backfill(conn)
            again = finance_tool.backfill(conn)
    finally:
        call_cost.RATES_FILE = real
    got = rows(urls.admin)
    check("the two older calls and the one written without a row filled in, a second run fills none",
          done == {"calls": 3, "without_usage": 1} and "CALL-NORATES" in got
          and again == {"calls": 0, "without_usage": 0}, (done, again))
    o = got["CALL-OLD"]
    check("an older call: premium (its voice was Cartesia), credits off, Rs 2 line + Rs 5 voice with GST, backfilled",
          o["tier"] == "premium" and o["list_price_paise"] == 1400 and o["not_charged"] == "credits_off"
          and o["cost_paise"] == Decimal("826") and o["backfilled"], o)
    a = got["CALL-ANCIENT"]
    check("one with no usage and no employee version: the fallback, cost unknown",
          a["not_charged"] == "fallback" and not a["cost_complete"] and a["cost_paise"] == 0, a)


def reported(urls, ids) -> None:
    print("\nthe report (./deploy.sh finance)")
    ws = ids["workspace_id"]
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        # A greeting recorded by the dashboard (Rs 3 + GST), and a month of number rent taken.
        admin.execute("INSERT INTO usage_log (workspace_id, kind, model, characters, ok)"
                      " VALUES (%s, 'greeting', 'bulbul:v3', 1000, true)", (ws,))
        admin.execute("INSERT INTO credit_ledger (workspace_id, kind, amount_paise, rent_period, note, actor)"
                      " SELECT %s, 'number_rent', -64900, date_trunc('month', now())::date, 'rent', 'rent'", (ws,))
        # Billing at cost: a ₹100 top-up and its ₹30 Callvilo fee (dashboard/add_credits.py).
        admin.execute("INSERT INTO credit_ledger (workspace_id, kind, amount_paise, note, actor) VALUES"
                      " (%s, 'topup', 10000, 'UPI', 'admin'), (%s, 'topup_fee', -3000, 'Callvilo fee', 'admin')", (ws, ws))
    real = call_cost.RATES_FILE
    path = Path(tempfile.mkdtemp()) / "rates.json"
    path.write_text(json.dumps({**RATES, "numbers": {"vobiz": {"rupees_per_month": 300}}}))
    call_cost.RATES_FILE = path
    try:
        with psycopg.connect(urls.admin, row_factory=psycopg.rows.dict_row) as conn:
            r = finance_tool.report(conn)
            total = conn.execute("SELECT count(*) AS n, sum(revenue_paise) AS rev, sum(cost_paise) AS cost"
                                 " FROM call_finance WHERE started_at > now() - interval '29 days'").fetchone()
            import io
            from contextlib import redirect_stdout
            out = io.StringIO()
            with redirect_stdout(out):
                finance_tool.print_report(r)
    finally:
        call_cost.RATES_FILE = real
    m = r["periods"]["30d"]
    check("30 days: every call, its revenue and cost as stored", m["calls"] == total["n"]
          and m["revenue"] == total["rev"] and m["cost"] == total["cost"], (m["calls"], m["revenue"], m["cost"], total))
    check("cost by provider adds up to the calls' cost",
          sum(m[f"cost_{p}"] for p in finance.PROVIDERS) == m["cost"])
    check("numbers: the month of rent is revenue; Vobiz's fee for the number is a cost (Rs 300 a month here)",
          m["numbers_earned"] == 64900 and 0 < m["numbers_cost"] < Decimal(30000) * Decimal("1.18"), m["numbers_cost"])
    check("the dashboard's greeting recording: Rs 3 + GST", m["ai_cost"] == Decimal("354"), m["ai_cost"])
    check("top-up fees (billing at cost) are our revenue: ₹30", m["fees"] == 3000, m["fees"])
    check("the margin: everything earned (calls, numbers, fees) less everything spent",
          m["margin"] == m["revenue"] + m["numbers_earned"] + m["fees"] - m["cost"] - m["numbers_cost"] - m["ai_cost"])
    # Within a millionth of a paisa: the prorated number rent has 28 digits, summed in another order here.
    check("the workspaces' profits add up to the 30 days' margin",
          abs(sum(w["profit"] for w in r["workspaces"]) - m["margin"]) < Decimal("0.000001"),
          ([w["profit"] for w in r["workspaces"]], m["margin"]))
    check("today is within 7 days, within 30", r["periods"]["today"]["calls"] <= r["periods"]["7d"]["calls"]
          <= m["calls"] and r["periods"]["7d"]["calls"] < m["calls"])
    v = m["voices"]
    check("by voice: the tiers' calls, minutes, costs and list prices add up to the period's",
          v["standard"]["calls"] + v["premium"]["calls"] == m["calls"]
          and v["standard"]["seconds"] + v["premium"]["seconds"] == m["seconds"]
          and v["standard"]["cost"] + v["premium"]["cost"] == m["cost"]
          and v["standard"]["list_price"] + v["premium"]["list_price"] == m["list_price"]
          and all(v[k]["calls"] for k in ("standard", "premium")), v)
    check("by voice: a tier's provider costs a minute add up to its cost a minute",
          all(abs(sum(v[k][f"cost_{p}_per_min"] for p in finance.PROVIDERS) - v[k]["cost_per_min"]) < Decimal("0.000001")
              and abs(v[k]["list_margin_per_min"] - (v[k]["list_per_min"] - v[k]["cost_per_min"])) < Decimal("0.000001")
              for k in ("standard", "premium")), v)
    text = out.getvalue()
    check("printed by voice: both tiers with their cost and margin a minute",
          all(s in text for s in ("By voice, a minute", "Standard voice (Sarvam)", "Premium voice (Cartesia)",
                                  "Margin a minute at list price", "List price a minute")), text[-1600:])
    check("printed: the three periods, margin a minute, the losses, the workspaces",
          all(s in text for s in ("Today", "7 days", "30 days", "Calls: margin a minute", "Loss-making charged calls",
                                  "Workspaces, last 30 days", "Example Solar", "Cost: calls, Sarvam",
                                  "Revenue: top-up fees", "Fees ₹")), text[:600])


def main() -> None:
    units()
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        example_employee(Path(tmp))
        os.environ["EMPLOYEES_DIR"] = tmp
        ids = import_employee.load(urls.admin, import_employee.export("examplesolar"), owner_email=OWNER, number=NUMBER)
        real = call_cost.RATES_FILE
        path = Path(tmp) / "rates.json"
        path.write_text(json.dumps(RATES))
        call_cost.RATES_FILE = path
        try:
            asyncio.run(written(urls, ids))
        finally:
            call_cost.RATES_FILE = real
        backfilled(urls, ids)
        reported(urls, ids)
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
