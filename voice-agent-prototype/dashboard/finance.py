"""The finance tool, in a terminal (./deploy.sh finance), until the Phase 5b admin area has a page
for it (docs/HANDOFF.md). Admin only: customers never see costs or margins. Runs on the server as
the postgres user (call_finance is closed to the dashboard), ADMIN_DATABASE_URL default the local
socket.

    backfill    a call_finance row for every call that has none (calls from before 0017), worked
                out from its usage_log rows at today's rates (rates.json) and its charge, if any.
                Marked backfilled. Safe to run again: a call with a row is skipped.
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


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] not in ("backfill",):
        print(__doc__)
        return 2
    with psycopg.connect(os.getenv("ADMIN_DATABASE_URL") or "postgresql:///callvilo", row_factory=dict_row) as conn:
        done = backfill(conn)
        print(f"  backfilled {done['calls']} call(s)"
              + (f", {done['without_usage']} with no usage recorded (cost unknown, marked incomplete)"
                 if done["without_usage"] else ""))
    return 0


if __name__ == "__main__":
    sys.exit(main())
