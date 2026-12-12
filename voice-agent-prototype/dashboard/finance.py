"""The finance tool, in a terminal (./deploy.sh finance), until the Phase 5b admin area has a page
for it (docs/HANDOFF.md). Admin only: customers never see costs or margins. Runs on the server as
the postgres user (call_finance is closed to the dashboard), ADMIN_DATABASE_URL default the local
socket.

    backfill    a call_finance row for every call that has none (calls from before 0017), worked
                out from its usage_log rows at today's rates (rates.json) and its charge, if any.
                Marked backfilled. Safe to run again: a call with a row is skipped.
    losses [days]  the charged calls of the last `days` (30) that cost us more than they were
                charged, with why; and, while calls go uncharged (CREDITS off), the ones that would
                have lost money at their list price
"""

from __future__ import annotations

import os
import sys
from collections import defaultdict

import psycopg
from psycopg.rows import dict_row

from voice_agent import call_cost, finance
from voice_agent.pricing import call_charge, load_pricing


def not_charged_of(call: dict, charge: int, seconds: float) -> str:
    if charge > 0:
        return ""
    if call["outcome"] == "no_credit":
        return "no_credit"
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


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] not in ("backfill", "losses"):
        print(__doc__)
        return 2
    days = 30
    if argv[0] == "losses" and len(argv) > 1:
        if not argv[1].isdigit() or not 1 <= int(argv[1]) <= 400:
            print("  usage: losses [days, 1-400]", file=sys.stderr)
            return 2
        days = int(argv[1])
    with psycopg.connect(os.getenv("ADMIN_DATABASE_URL") or "postgresql:///callvilo", row_factory=dict_row) as conn:
        if argv[0] == "backfill":
            done = backfill(conn)
            print(f"  backfilled {done['calls']} call(s)"
                  + (f", {done['without_usage']} with no usage recorded (cost unknown, marked incomplete)"
                     if done["without_usage"] else ""))
        else:
            print_losses(losses(conn, days), days)
    return 0


if __name__ == "__main__":
    sys.exit(main())
