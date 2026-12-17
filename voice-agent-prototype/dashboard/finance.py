"""The finance tool, in a terminal (./deploy.sh finance), until the Phase 5b admin area has a page
for it (docs/HANDOFF.md). Admin only: customers never see costs or margins. Runs on the server as
the postgres user (call_finance is closed to the dashboard), ADMIN_DATABASE_URL default the local
socket.

    report      (the default) revenue, cost by provider, margin and margin a minute for today, the
                last 7 days and the last 30 (India time); the loss-making calls of the 30 days with
                why; and each workspace's profit over the 30 days (calls, number rent and purchases
                against call costs, Vobiz's number fees and the dashboard's own AI use)
    backfill    a call_finance row for every call that has none (calls from before 0017), worked
                out from its usage_log rows at today's rates (rates.json) and its charge, if any.
                Marked backfilled. Safe to run again: a call with a row is skipped.
    losses [days]  the charged calls of the last `days` (30) that cost us more than they were
                charged, with why; and, while calls go uncharged (CREDITS off), the ones that would
                have lost money at their list price
    wallets     only the report's first two sections: our wallets at Vobiz, Sarvam and Cartesia
                (how long each lasts, what to top up by when: dashboard/wallets.py), and every
                number in our Vobiz account with its owner, next renewal and whether the wallet
                covers it
    balance sarvam <rupees>                    what our Sarvam wallet holds now (seen on its dashboard)
    balance cartesia <credits> <YYYY-MM-DD>    our Cartesia credits left now, and when the plan renews
                Neither has a balance API: the wallet check takes the newest entry, less the usage
                measured since. Entries are kept (provider_balances).

The report reads Vobiz (GET only: the balance and our number list) with the dashboard's settings,
which ./deploy.sh finance passes in; without them Vobiz shows as not readable.
"""

from __future__ import annotations

import os
import sys
from collections import defaultdict
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

import asyncio

import psycopg
from psycopg.rows import dict_row

from dashboard import wallets
from dashboard.wallets import DASHBOARD_KINDS, dashboard_model
from voice_agent import call_cost, finance
from voice_agent.pricing import call_charge, load_pricing


def not_charged_of(call: dict, charge: int, seconds: float) -> str:
    if charge > 0:
        return ""
    if call["outcome"] == "no_credit":
        return "no_credit"
    if call["outcome"] == "closed":
        return "closed"
    if seconds <= 0:
        return "not_connected"
    if call["employee_version_id"] is None:
        return "fallback"
    return "credits_off"


def backfill(conn) -> dict:
    rates = call_cost.load_rates()
    pricing = load_pricing()
    calls = conn.execute(
        "SELECT c.id, c.workspace_id, c.started_at, c.ended_at, c.duration_s, c.outcome, c.employee_version_id,"
        " coalesce((SELECT -sum(l.amount_paise) FROM credit_ledger l WHERE l.call_id = c.id"
        "           AND l.kind = 'call_charge'), 0)::int AS charge"
        " FROM calls c WHERE NOT EXISTS (SELECT 1 FROM call_finance f WHERE f.call_id = c.id)"
        " ORDER BY c.started_at").fetchall()
    uses: dict = defaultdict(list)
    if calls:
        for u in conn.execute(
                "SELECT call_id, kind, model, input_tokens, cached_tokens, output_tokens, characters, audio_seconds,"
                " billed_minutes, estimated FROM usage_log WHERE call_id = ANY(%s) ORDER BY id",
                ([c["id"] for c in calls],)):
            uses[u["call_id"]].append(call_cost.Use(
                u["kind"].removeprefix("call_"), u["model"], u["input_tokens"], u["cached_tokens"],
                u["output_tokens"], u["characters"], float(u["audio_seconds"]), float(u["billed_minutes"]),
                u["estimated"]))
    done = {"calls": 0, "without_usage": 0}
    for c in calls:
        seconds = ((c["ended_at"] - c["started_at"]).total_seconds() if c["ended_at"]
                   else float(c["duration_s"] or 0))
        mine = uses.get(c["id"], [])
        backend = "cartesia" if any(u.model.startswith("cartesia") for u in mine if u.part == "tts") else "sarvam"
        row = finance.finance_row(seconds=seconds, uses=mine, revenue_paise=c["charge"],
                                  list_price_paise=call_charge(pricing, seconds, backend),
                                  tier=pricing.tier_of(backend), not_charged=not_charged_of(c, c["charge"], seconds),
                                  rates=rates)
        conn.execute(finance.INSERT, finance.insert_params(c["workspace_id"], c["id"], c["started_at"], row,
                                                           backfilled=True))
        done["calls"] += 1
        done["without_usage"] += not mine
    conn.commit()
    return done


LOSS_SQL = ("SELECT f.*, w.name AS workspace FROM call_finance f JOIN workspaces w ON w.id = f.workspace_id"
            " WHERE f.started_at > now() - make_interval(days => %s) AND {revenue} > 0 AND f.cost_paise > {revenue}"
            " ORDER BY f.started_at DESC")


def losses(conn, days: int) -> dict:
    """{"charged": rows that lost money, "uncharged": rows that would have at list price}, each with
    its line (finance.loss_line)."""
    charged = conn.execute(LOSS_SQL.format(revenue="f.revenue_paise"), (days,)).fetchall()
    would = conn.execute(LOSS_SQL.format(revenue="f.list_price_paise"), (days,)).fetchall()
    would = [r for r in would if r["revenue_paise"] == 0]
    for r in would:  # priced as if charged at the list price
        r["line"] = finance.loss_line({**r, "revenue_paise": r["list_price_paise"]})
    for r in charged:
        r["line"] = finance.loss_line(r)
    return {"charged": charged, "uncharged": would}


def print_losses(found: dict, days: int) -> None:
    print(f"  charged calls that cost more than they were charged, last {days} days: {len(found['charged'])}")
    for r in found["charged"]:
        print(f"    {r['line']}")
    if found["uncharged"]:
        print(f"\n  not charged (credits off, no credit, fallback), but over their list price: {len(found['uncharged'])}")
        for r in found["uncharged"]:
            print(f"    {r['line']} [{finance.NOT_CHARGED[r['not_charged']]}]")


# ---------------------------------------------------------------------------- the report

INDIA = ZoneInfo("Asia/Kolkata")
PERIODS = (("today", "Today", 1), ("7d", "7 days", 7), ("30d", "30 days", 30))
DEFAULT_NUMBER_MONTHLY_RUPEES = 500  # Vobiz's fee for a number with no order (set up by hand), 12 Dec 2026


def period_start(key: str, now: datetime) -> datetime:
    """The start of a period in India time: today from midnight; 7 and 30 days counting today."""
    days = dict((k, d) for k, _, d in PERIODS)[key]
    midnight = now.astimezone(INDIA).replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight - timedelta(days=days - 1)


def _number_fee_paise(rates: dict) -> Decimal:
    entry = ((rates.get("numbers") or {}).get("vobiz") or {})
    return Decimal(str(entry.get("rupees_per_month", DEFAULT_NUMBER_MONTHLY_RUPEES))) * 100


def calls_in(conn, start: datetime, workspace=None, tier: str | None = None) -> dict:
    by_provider = ", ".join(f"coalesce(sum(cost_{p}_paise), 0) AS cost_{p}" for p in finance.PROVIDERS)
    return conn.execute(
        "SELECT count(*) AS calls, count(*) FILTER (WHERE revenue_paise > 0) AS charged,"
        " coalesce(sum(seconds), 0) AS seconds, coalesce(sum(revenue_paise), 0) AS revenue,"
        " coalesce(sum(list_price_paise), 0) AS list_price, coalesce(sum(cost_paise), 0) AS cost,"
        f" {by_provider},"
        " count(*) FILTER (WHERE revenue_paise > 0 AND cost_paise > revenue_paise) AS losses,"
        " count(*) FILTER (WHERE NOT cost_complete) AS incomplete"
        " FROM call_finance WHERE started_at >= %(start)s AND (%(ws)s::uuid IS NULL OR workspace_id = %(ws)s::uuid)"
        " AND (%(tier)s::text IS NULL OR tier = %(tier)s::text)",
        {"start": start, "ws": workspace, "tier": tier}).fetchone()


TIERS = (("standard", "Standard voice (Sarvam)"), ("premium", "Premium voice (Cartesia)"))


def fees_in(conn, start: datetime) -> dict:
    """Callvilo's top-up fees (billing at cost: 'topup_fee' rows, negative) since start, paise by workspace."""
    return {r["workspace_id"]: Decimal(r["paise"]) for r in conn.execute(
        "SELECT workspace_id, -sum(amount_paise) AS paise FROM credit_ledger WHERE kind = 'topup_fee'"
        " AND created_at >= %s GROUP BY 1", (start,))}


def by_voice(conn, start: datetime) -> dict:
    """One voice tier's calls since start, a minute: each provider's cost, the cost in all, the list price,
    the margin at list price and the margin charged. None a minute when it had no minutes."""
    out = {}
    for tier, _ in TIERS:
        c = calls_in(conn, start, tier=tier)
        minutes = Decimal(c["seconds"]) / 60

        def per_min(paise):
            return Decimal(paise) / minutes if minutes else None
        out[tier] = {**c, "minutes": minutes,
                     **{f"cost_{p}_per_min": per_min(c[f"cost_{p}"]) for p in finance.PROVIDERS},
                     "cost_per_min": per_min(c["cost"]), "list_per_min": per_min(c["list_price"]),
                     "list_margin_per_min": per_min(Decimal(c["list_price"]) - c["cost"]),
                     "list_margin": Decimal(c["list_price"]) - c["cost"],
                     "call_margin_per_min": per_min(Decimal(c["revenue"]) - c["cost"])}
    return out


def numbers_in(conn, start: datetime, now: datetime, rates: dict, gst: Decimal) -> dict:
    """Per workspace: what numbers earned us (rent and purchases, less refunds) and what Vobiz's fees
    for them come to over the period (each number's monthly fee spread over 30 days, plus the setup
    fee of a number bought in it), with GST."""
    earned = {r["workspace_id"]: Decimal(r["paise"]) for r in conn.execute(
        "SELECT workspace_id, -sum(amount_paise) AS paise FROM credit_ledger WHERE created_at >= %s"
        " AND (kind IN ('number_rent', 'number_purchase') OR (kind = 'refund' AND number_order_id IS NOT NULL))"
        " GROUP BY 1", (start,))}
    fallback = _number_fee_paise(rates)
    cost: dict = defaultdict(Decimal)
    for n in conn.execute(
            "SELECT p.workspace_id, coalesce(p.rented_from::timestamptz, p.created_at) AS since, p.released_at,"
            " o.vobiz_monthly_fee_paise AS monthly, o.vobiz_setup_fee_paise AS setup, o.bought_at"
            " FROM phone_numbers p LEFT JOIN LATERAL (SELECT * FROM number_orders o WHERE o.phone_number_id = p.id"
            "   ORDER BY o.created_at DESC LIMIT 1) o ON true"
            " WHERE p.released_at IS NULL OR p.released_at > %s", (start,)):
        begin, end = max(start, n["since"]), min(now, n["released_at"] or now)
        days = Decimal(max(0.0, (end - begin).total_seconds()) / 86400)
        monthly = Decimal(n["monthly"]) if n["monthly"] is not None else fallback
        cost[n["workspace_id"]] += monthly * days / 30 * gst
        if n["setup"] and n["bought_at"] and n["bought_at"] >= start:
            cost[n["workspace_id"]] += Decimal(n["setup"]) * gst
    return {"earned": earned, "cost": dict(cost)}


def dashboard_ai_in(conn, start: datetime, rates: dict, gst: Decimal) -> dict:
    """Per workspace: the dashboard's own paid requests (assistant, greeting recordings), with GST."""
    out: dict = defaultdict(Decimal)
    for u in conn.execute("SELECT workspace_id, kind, model, input_tokens, output_tokens, characters FROM usage_log"
                          " WHERE call_id IS NULL AND ok AND at >= %s", (start,)):
        part = DASHBOARD_KINDS.get(u["kind"])
        if part is None:
            continue
        rupees = call_cost.rupees_for(call_cost.Use(part, dashboard_model(u["model"]), input_tokens=u["input_tokens"],
                                                    output_tokens=u["output_tokens"], characters=u["characters"]), rates)
        out[u["workspace_id"]] += Decimal(str(rupees or 0)) * 100 * gst
    return dict(out)


def report(conn, now: datetime | None = None) -> dict:
    """Everything the report shows, as numbers (paise, Decimal); print_report() lays it out."""
    now = now or datetime.now(INDIA)
    rates = call_cost.load_rates()
    gst = 1 + finance.gst_percent(rates) / 100
    periods = {}
    for key, label, _ in PERIODS:
        start = period_start(key, now)
        c = calls_in(conn, start)
        nums = numbers_in(conn, start, now, rates, gst)
        ai = dashboard_ai_in(conn, start, rates, gst)
        minutes = Decimal(c["seconds"]) / 60
        numbers_earned, numbers_cost = sum(nums["earned"].values(), Decimal(0)), sum(nums["cost"].values(), Decimal(0))
        ai_cost = sum(ai.values(), Decimal(0))
        fees = sum(fees_in(conn, start).values(), Decimal(0))
        call_margin = Decimal(c["revenue"]) - c["cost"]
        periods[key] = {
            "label": label, "start": start, **c, "minutes": minutes,
            "numbers_earned": numbers_earned, "numbers_cost": numbers_cost, "ai_cost": ai_cost, "fees": fees,
            "revenue_all": Decimal(c["revenue"]) + numbers_earned + fees,
            "cost_all": c["cost"] + numbers_cost + ai_cost,
            "margin": Decimal(c["revenue"]) + numbers_earned + fees - c["cost"] - numbers_cost - ai_cost,
            "call_margin": call_margin,
            "call_margin_per_min": call_margin / minutes if minutes else None,
            "list_margin": Decimal(c["list_price"]) - c["cost"],
            "list_margin_per_min": (Decimal(c["list_price"]) - c["cost"]) / minutes if minutes else None,
            "cost_per_min": c["cost"] / minutes if minutes else None,
            "voices": by_voice(conn, start),
        }
    start = period_start("30d", now)
    nums = numbers_in(conn, start, now, rates, gst)
    ai = dashboard_ai_in(conn, start, rates, gst)
    fees = fees_in(conn, start)
    names = {r["id"]: r["name"] for r in conn.execute("SELECT id, name FROM workspaces")}
    rows = {r["workspace_id"]: r for r in conn.execute(
        "SELECT workspace_id, count(*) AS calls, coalesce(sum(seconds), 0) AS seconds,"
        " coalesce(sum(revenue_paise), 0) AS revenue, coalesce(sum(list_price_paise), 0) AS list_price,"
        " coalesce(sum(cost_paise), 0) AS cost FROM call_finance WHERE started_at >= %s GROUP BY 1", (start,))}
    workspaces = []
    for ws in set(rows) | set(nums["earned"]) | set(nums["cost"]) | set(ai) | set(fees):
        r = rows.get(ws, {"calls": 0, "seconds": 0, "revenue": 0, "list_price": 0, "cost": Decimal(0)})
        earned = Decimal(r["revenue"]) + nums["earned"].get(ws, Decimal(0)) + fees.get(ws, Decimal(0))
        spent = r["cost"] + nums["cost"].get(ws, Decimal(0)) + ai.get(ws, Decimal(0))
        workspaces.append({"workspace": names.get(ws, str(ws)[:8]), "calls": r["calls"],
                           "minutes": Decimal(r["seconds"]) / 60, "call_revenue": Decimal(r["revenue"]),
                           "number_revenue": nums["earned"].get(ws, Decimal(0)), "fees": fees.get(ws, Decimal(0)),
                           "call_cost": r["cost"],
                           "number_cost": nums["cost"].get(ws, Decimal(0)), "ai_cost": ai.get(ws, Decimal(0)),
                           "profit": earned - spent,
                           "profit_at_list": Decimal(r["list_price"]) + nums["earned"].get(ws, Decimal(0))
                           + fees.get(ws, Decimal(0)) - spent})
    workspaces.sort(key=lambda w: w["profit"])
    return {"now": now, "gst_percent": finance.gst_percent(rates), "rates_as_of": rates.get("as_of", ""),
            "periods": periods, "workspaces": workspaces, "losses": losses(conn, 30)}


def print_voices(cols: list[dict], row) -> None:
    """The calls split by voice tier, a minute: what each provider cost, the list price and the margin."""
    print("\n  By voice, a minute (cost with GST; list price = what the minutes would be charged):")
    for tier, title in TIERS:
        vs = [c["voices"][tier] for c in cols]
        print(f"  {title}")
        row("  Calls / minutes", [f"{v['calls']} / {v['minutes']:.1f}" for v in vs])
        if not any(v["calls"] for v in vs):
            continue
        for prov in finance.PROVIDERS:
            if any(v[f"cost_{prov}"] for v in vs):
                row(f"  Cost a minute: {prov.capitalize() if prov != 'other' else 'other'}",
                    [_money(v[f"cost_{prov}_per_min"]) for v in vs])
        row("  Cost a minute in all", [_money(v["cost_per_min"]) for v in vs])
        row("  List price a minute", [_money(v["list_per_min"]) for v in vs])
        row("  Margin a minute at list price", [_money(v["list_margin_per_min"]) for v in vs])
        if any(v["charged"] for v in vs):
            row("  Margin a minute charged", [_money(v["call_margin_per_min"]) for v in vs])


def _money(paise) -> str:
    return "—" if paise is None else finance.paise_text(paise)


def print_report(r: dict) -> None:
    p = r["periods"]
    cols = [p[k] for k, _, _ in PERIODS]
    print(f"  Finance, {r['now'].astimezone(INDIA):%d %b %Y %H:%M} India time. Admin only. Costs include "
          f"{r['gst_percent']:g}% GST (we are not GST-registered); call costs at the rates of the day each call "
          f"ended (rates.json now: {r['rates_as_of']}).\n")

    def row(label: str, values) -> None:
        print(f"  {label:<34}" + "".join(f"{v:>14}" for v in values))

    row("", [c["label"] for c in cols])
    row("Calls", [str(c["calls"]) for c in cols])
    row("  charged", [str(c["charged"]) for c in cols])
    row("Minutes", [f"{c['minutes']:.1f}" for c in cols])
    row("Revenue: calls", [_money(c["revenue"]) for c in cols])
    row("Revenue: numbers (rent, purchases)", [_money(c["numbers_earned"]) for c in cols])
    row("Revenue: top-up fees", [_money(c["fees"]) for c in cols])
    for prov in finance.PROVIDERS:
        if any(c[f"cost_{prov}"] for c in cols):
            row(f"Cost: calls, {prov.capitalize() if prov != 'other' else 'other'}", [_money(c[f"cost_{prov}"]) for c in cols])
    row("Cost: calls in all", [_money(c["cost"]) for c in cols])
    row("Cost: numbers (Vobiz fees)", [_money(c["numbers_cost"]) for c in cols])
    row("Cost: dashboard AI", [_money(c["ai_cost"]) for c in cols])
    row("Margin (everything)", [_money(c["margin"]) for c in cols])
    row("Calls: cost a minute", [_money(c["cost_per_min"]) for c in cols])
    row("Calls: margin a minute", [_money(c["call_margin_per_min"]) for c in cols])
    row("Calls at list price: margin", [_money(c["list_margin"]) for c in cols])
    row("Calls at list price: a minute", [_money(c["list_margin_per_min"]) for c in cols])
    row("Loss-making charged calls", [str(c["losses"]) for c in cols])
    row("Calls with a cost not known", [str(c["incomplete"]) for c in cols])
    if not any(c["charged"] for c in cols):
        print("\n  No call has been charged (CREDITS is off): 'at list price' is what the calls would have"
              " been charged (pricing.json's price a minute, or at cost what they cost, with pricing.json's billing).")
    print_voices(cols, row)
    print()
    print_losses(r["losses"], 30)
    print("\n  Workspaces, last 30 days (least profitable first):")
    head = ("Workspace", "Calls", "Min", "Calls ₹", "Numbers ₹", "Fees ₹", "Call cost", "Number cost", "AI cost",
            "Profit", "At list")
    print("  " + f"{head[0]:<24}" + "".join(f"{h:>12}" for h in head[1:]))
    for w in r["workspaces"]:
        print("  " + f"{w['workspace'][:23]:<24}" + "".join(f"{v:>12}" for v in (
            str(w["calls"]), f"{w['minutes']:.1f}", _money(w["call_revenue"]), _money(w["number_revenue"]),
            _money(w["fees"]), _money(w["call_cost"]), _money(w["number_cost"]), _money(w["ai_cost"]), _money(w["profit"]),
            _money(w["profit_at_list"]))))
    if not r["workspaces"]:
        print("    none")


# ---------------------------------------------------------------------------- wallets (step 5)

def vobiz_and_rules():
    """The Vobiz reader (None unless the dashboard's settings say VOBIZ_INVENTORY=live) and the wallet
    rules, from the dashboard's settings when they load; and why Vobiz can't be read, if it can't."""
    from dashboard.config import ConfigError, load_dashboard_settings
    from dashboard.vobiz_api import make_vobiz
    try:
        settings = load_dashboard_settings()
    except ConfigError as exc:
        return None, wallets.WalletRules(), f"the dashboard's settings did not load ({exc})"
    vobiz = make_vobiz(settings)
    if vobiz.inventory_mode != "live":
        return None, wallets.rules_of(settings), "VOBIZ_INVENTORY is mock"
    return vobiz.reader, wallets.rules_of(settings), ""


def cartesia_reader():
    """The Cartesia reader (dashboard/cartesia_api.py), when the dashboard's settings have its admin key."""
    from dashboard import cartesia_api
    from dashboard.config import ConfigError, load_dashboard_settings
    try:
        return cartesia_api.reader_of(load_dashboard_settings())
    except ConfigError:
        return None


def wallet_report(conn, reader, rules: wallets.WalletRules, why_not: str = "", now: datetime | None = None,
                  cartesia=None) -> dict:
    """Our wallets (wallets.gather) and every number in our Vobiz account: its owner in Callvilo, its
    next renewal with GST, and whether the wallet covers it, counting the renewals due before it and
    the calls' Vobiz spend a day until then."""
    now = now or datetime.now(INDIA)
    rates = call_cost.load_rates()
    gst = 1 + finance.gst_percent(rates) / 100

    async def rows(sql: str, params: dict) -> list[dict]:
        return conn.execute(sql, params).fetchall()

    found = asyncio.run(wallets.gather(rows, reader, rates, gst, rules, now, cartesia_reader=cartesia))
    vobiz = found["wallets"]["vobiz"]
    if reader is None and why_not:
        vobiz.error = f"Vobiz not read: {why_not}"
        wallets.assess(vobiz, rules, now)
    owners = {r["e164"]: r for r in conn.execute(
        "SELECT p.e164, p.status, w.name AS workspace,"
        " EXISTS (SELECT 1 FROM number_orders o WHERE o.phone_number_id = p.id) AS bought"
        " FROM phone_numbers p JOIN workspaces w ON w.id = p.workspace_id WHERE p.status <> 'released'")}
    calls_a_day = (vobiz.per_day or Decimal(0)) - sum((r.rupees for r in found["renewals"]), Decimal(0)) / 30
    due_before, numbers = Decimal(0), []
    for r in found["renewals"]:
        o = owners.get(r.e164)
        owner = ("ours, not in Callvilo" if o is None else f"{o['workspace']}" if o["bought"]
                 else f"ours (on {o['workspace']})")
        due_before += r.rupees
        if vobiz.balance is None or r.due is None:
            covered = None
        else:
            days = max(0, (r.due - found["today"]).days)
            covered = vobiz.balance - calls_a_day * days - due_before
        numbers.append({"e164": r.e164, "owner": owner, "due": r.due, "rupees": r.rupees, "status": r.status,
                        "left_after": covered})
    return {**found, "numbers": numbers, "rules": rules, "now": now}


def print_wallets(r: dict) -> None:
    rules = r["rules"]
    print(f"  Provider wallets, {r['now'].astimezone(INDIA):%d %b %Y %H:%M} India time. Spend a day is the last "
          f"{wallets.SPEND_DAYS} days' average. Warn under {rules.warn_days} days left; urgent under "
          f"{rules.urgent_days} days or ₹{rules.floor_rupees}; top-ups aim at {rules.topup_days} days.")
    for w in r["wallets"].values():
        print(f"\n    {w.name:<9} {w.amount(w.balance)}" + (f"   [{w.level.upper()}]" if w.level != "ok" else "   [ok]"))
        if w.source:
            print(f"              {w.source}")
        if w.per_day is not None and not w.error:
            left = (f": {w.days_left} days left" if w.days_left is not None
                    else "" if w.balance is None else ": nothing used, so no end in sight")
            print(f"              spends {w.amount(w.per_day)} a day ({w.detail}){left}")
        if w.unit == "credits":
            print(f"              floor ₹{rules.floor_rupees} = {w.floor:,} credits at ₹{w.rupees_per_unit} a credit")
        if w.provider == "vobiz" and not w.error:
            print(f"              number renewals due in the next {rules.renewal_days} days: {wallets.money(w.renewals)};"
                  f" a number purchase must leave {wallets.money(rules.floor_rupees + w.renewals)} in it")
        for reason in w.reasons:
            print(f"              ! {reason}")
        if w.topup is not None:
            print(f"              -> {wallets.topup_line(w)}")
        if w.provider in ("sarvam", "cartesia") and (w.balance is None or w.level == "stale"):
            how = "sarvam <rupees>" if w.provider == "sarvam" else "cartesia <credits> <renewal YYYY-MM-DD>"
            print(f"              enter it: ./deploy.sh provider-balance {how}")
    print("\n  Number renewals (our Vobiz account, read now; amounts with GST; 'left after' counts the"
          " renewals before it and the calls' Vobiz spend a day until then):")
    if r["wallets"]["vobiz"].error:
        print(f"    not known: {r['wallets']['vobiz'].error}")
        return
    if not r["numbers"]:
        print("    none")
    for n in r["numbers"]:
        due = f"{n['due']:%d %b %Y}" if n["due"] else "not given"
        if n["left_after"] is None:
            cover = "unknown"
        elif n["left_after"] >= 0:
            cover = f"covered ({wallets.money(n['left_after'])} left after)"
        else:
            cover = f"NOT COVERED (short by {wallets.money(-n['left_after'])})"
        print(f"    {n['e164']:<15} {n['owner'][:30]:<31} renews {due:<12} {wallets.money(n['rupees']):>10}   {cover}")


def record_balance(conn, args: list[str]) -> str:
    """balance sarvam <rupees> | balance cartesia <credits> <YYYY-MM-DD>: a new provider_balances row."""
    from datetime import date
    usage = "usage: balance sarvam <rupees> | balance cartesia <credits> <renewal YYYY-MM-DD>"
    if not args or args[0] not in ("sarvam", "cartesia"):
        raise ValueError(usage)
    provider, rest = args[0], args[1:]
    try:
        amount = Decimal(rest[0]) if rest else None
    except ArithmeticError:
        amount = None
    if amount is None or not amount.is_finite() or not 0 <= amount <= 100_000_000 or amount != round(amount, 2):
        raise ValueError(usage)
    renews = None
    if provider == "sarvam":
        if len(rest) != 1:
            raise ValueError(usage)
    else:
        if len(rest) != 2 or amount != int(amount):
            raise ValueError(usage)
        try:
            renews = date.fromisoformat(rest[1])
        except ValueError:
            raise ValueError(usage) from None
        if renews < datetime.now(INDIA).date():
            raise ValueError(f"the renewal date {renews} has passed: give the next one")
    conn.execute("INSERT INTO provider_balances (provider, amount, unit, renews_on) VALUES (%s, %s, %s, %s)",
                 (provider, amount, "rupees" if provider == "sarvam" else "credits", renews))
    conn.commit()
    shown = wallets.money(amount) if provider == "sarvam" else f"{int(amount):,} credits, renewing {renews:%d %b %Y}"
    return f"  {wallets.NAMES[provider]}: {shown} saved as of now; the wallet check counts usage from here"


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    argv = argv or ["report"]
    if argv[0] not in ("report", "backfill", "losses", "wallets", "balance"):
        print(__doc__)
        return 2
    days = 30
    if argv[0] == "losses" and len(argv) > 1:
        if not argv[1].isdigit() or not 1 <= int(argv[1]) <= 400:
            print("  usage: losses [days, 1-400]", file=sys.stderr)
            return 2
        days = int(argv[1])
    with psycopg.connect(os.getenv("ADMIN_DATABASE_URL") or "postgresql:///callvilo", row_factory=dict_row) as conn:
        if argv[0] in ("report", "wallets"):
            reader, rules, why_not = vobiz_and_rules()
            print_wallets(wallet_report(conn, reader, rules, why_not, cartesia=cartesia_reader()))
            if argv[0] == "report":
                print("\n" + "-" * 100 + "\n")
                print_report(report(conn))
        elif argv[0] == "balance":
            try:
                print(record_balance(conn, argv[1:]))
            except ValueError as exc:
                print(f"  {exc}; nothing saved", file=sys.stderr)
                return 2
        elif argv[0] == "backfill":
            done = backfill(conn)
            print(f"  backfilled {done['calls']} call(s)"
                  + (f", {done['without_usage']} with no usage recorded (cost unknown, marked incomplete)"
                     if done["without_usage"] else ""))
        else:
            print_losses(losses(conn, days), days)
    return 0


if __name__ == "__main__":
    sys.exit(main())
