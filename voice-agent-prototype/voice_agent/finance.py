"""What a call earned us and what it cost us: one call_finance row (migrations/0017). Admin only:
customers see what they were charged, never our costs or margin.

    row = finance_row(seconds=95, uses=record.usage, revenue_paise=792, list_price_paise=792,
                      tier="standard", not_charged="")
    await insert(conn_or_cursor, workspace_id, call_id, started_at, row)

Costs are the call's usage (voice_agent/call_cost.py) priced with rates.json as it is when the
call ends, by provider, INCLUDING GST (rates.json gst_percent, 18): we are not GST-registered, so
the GST on every provider's bill is a cost. Revenue is what the workspace was charged: our prices
(pricing.json) are final, with no GST inside them. A part with no rate is left out of the cost and
the row says so (cost_complete false).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from zoneinfo import ZoneInfo

from voice_agent import call_cost

PROVIDERS = ("vobiz", "sarvam", "cartesia", "groq", "other")
NOT_CHARGED = {"": "charged", "credits_off": "credits off", "no_credit": "no credit (busy line)",
               "fallback": "answered by the fallback employee", "not_connected": "never connected",
               "pricing_error": "pricing.json unusable", "closed": "closed (employee paused)"}
DEFAULT_GST_PERCENT = Decimal("18")
_PLACES = Decimal("0.0001")
INDIA = ZoneInfo("Asia/Kolkata")


def provider_of(use: call_cost.Use) -> str:
    """Who bills for a use: the line's model is its provider ("vobiz"), the rest "<provider>:<model>"."""
    name = (use.model.split(":", 1)[0] if ":" in use.model else use.model).lower()
    return name if name in PROVIDERS else "other"


def gst_percent(rates: dict) -> Decimal:
    value = rates.get("gst_percent", DEFAULT_GST_PERCENT)
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)) or not 0 <= Decimal(str(value)) <= 100:
        raise ValueError("rates.json: gst_percent must be a number from 0 to 100")
    return Decimal(str(value))


@dataclass(frozen=True)
class FinanceRow:
    seconds: int
    tier: str
    revenue_paise: int
    list_price_paise: int
    not_charged: str
    costs: dict  # provider -> paise incl. GST (Decimal)
    gst_percent: Decimal
    complete: bool
    estimated: bool
    rates_as_of: str
    parts: dict = field(default_factory=dict)

    @property
    def cost_paise(self) -> Decimal:
        return sum(self.costs.values(), Decimal(0))

    @property
    def margin_paise(self) -> Decimal:
        return Decimal(self.revenue_paise) - self.cost_paise


def finance_row(*, seconds: float, uses, revenue_paise: int, list_price_paise: int, tier: str, not_charged: str,
                rates: dict | None = None) -> FinanceRow:
    """The row for one call. Raises ValueError/OSError if rates.json is unusable."""
    if not_charged not in NOT_CHARGED or (revenue_paise > 0) != (not_charged == ""):
        raise ValueError(f"finance: revenue {revenue_paise} does not fit not_charged={not_charged!r}")
    rates = rates if rates is not None else call_cost.load_rates()
    gst = gst_percent(rates)
    with_gst = 1 + gst / 100
    costs = {p: Decimal(0) for p in PROVIDERS}
    by_part: dict[str, float] = {}
    usage = {"tts_characters": 0, "llm_input_tokens": 0, "llm_cached_tokens": 0, "llm_output_tokens": 0,
             "stt_seconds": 0.0, "line_minutes": 0.0, "models": []}
    complete, estimated = True, False
    for use in uses:
        rupees = call_cost.rupees_for(use, rates)
        estimated = estimated or use.estimated
        if use.model and use.model not in usage["models"]:
            usage["models"].append(use.model)
        if use.part == "tts":
            usage["tts_characters"] += use.characters
        elif use.part in ("llm", "details"):
            usage["llm_input_tokens"] += use.input_tokens
            usage["llm_cached_tokens"] += use.cached_tokens
            usage["llm_output_tokens"] += use.output_tokens
        elif use.part == "stt":
            usage["stt_seconds"] += use.audio_seconds
        elif use.part == "line":
            usage["line_minutes"] += use.billed_minutes
        if rupees is None:
            complete = False
            continue
        by_part[use.part] = round(by_part.get(use.part, 0.0) + rupees, 4)
        costs[provider_of(use)] += (Decimal(str(rupees)) * 100 * with_gst).quantize(_PLACES, ROUND_HALF_UP)
    whole = max(0, int(-(-seconds // 1))) if seconds and seconds > 0 else 0
    if not uses and whole > 0:
        complete = False  # no usage recorded for a call that talked: its cost is not known
    return FinanceRow(seconds=whole, tier=tier, revenue_paise=revenue_paise, list_price_paise=list_price_paise,
                      not_charged=not_charged, costs=costs, gst_percent=gst, complete=complete, estimated=estimated,
                      rates_as_of=str(rates.get("as_of", ""))[:20], parts={"before_gst_rupees": by_part, **usage})


INSERT = ("INSERT INTO call_finance (workspace_id, call_id, started_at, seconds, tier, revenue_paise, list_price_paise,"
          " not_charged, cost_vobiz_paise, cost_sarvam_paise, cost_cartesia_paise, cost_groq_paise, cost_other_paise,"
          " cost_paise, gst_percent, cost_complete, cost_estimated, rates_as_of, parts, backfilled)"
          " VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)")


def insert_params(workspace_id, call_id, started_at, row: FinanceRow, *, backfilled: bool = False) -> tuple:
    return (workspace_id, call_id, started_at, row.seconds, row.tier, row.revenue_paise, row.list_price_paise,
            row.not_charged, *(row.costs[p] for p in PROVIDERS), row.cost_paise, row.gst_percent, row.complete,
            row.estimated, row.rates_as_of, json.dumps(row.parts), backfilled)


def paise_text(paise) -> str:
    """₹ to the paisa for a report: Decimal or int paise -> "₹3.31"; negative -> "-₹0.42"."""
    value = (Decimal(str(paise)) / 100).quantize(Decimal("0.01"), ROUND_HALF_UP)
    return ("-" if value < 0 else "") + f"₹{abs(value):,.2f}"


# ---------------------------------------------------------------------------- the loss guard

# What a minute of each part usually costs us, with GST (30 days to 12 Dec 2026: line Rs 0.69,
# speech recognition Rs 0.54, voice Rs 1.69, AI replies Rs 0.35). Over these, a part is named
# as a reason a call lost money. The after-call notes are one request a call, whatever its length.
USUAL_PER_MINUTE = {"line": 0.80, "stt": 0.70, "tts": 2.20, "llm": 0.80}
PART_NAMES = {"line": "phone line", "stt": "speech recognition", "tts": "voice", "llm": "AI replies",
              "details": "after-call notes"}
SHORT_CALL_S = 30
USUAL_VOICE_CHARS = 600  # characters a minute (about 435 on average)


def loss_reasons(*, seconds: int, tier: str, revenue_paise: int, cost_paise, cost_estimated: bool,
                 gst_percent, parts: dict) -> list[str]:
    """Why a call cost more than it was charged, in words, most telling first."""
    minutes = max(seconds, 1) / 60
    gst = 1 + float(gst_percent) / 100
    before = parts.get("before_gst_rupees") or {}
    with_gst = {part: rupees * gst for part, rupees in before.items()}
    reasons = []
    if seconds < SHORT_CALL_S:
        fixed = with_gst.get("details", 0.0)
        reasons.append(f"a short call ({seconds} s): costs that come with every call (after-call notes "
                       f"₹{fixed:.2f}) against a ₹{revenue_paise / 100:.2f} charge")
    if tier == "standard" and any(m.startswith("cartesia") for m in parts.get("models", [])):
        reasons.append("a Cartesia voice charged at the standard price")
    for part in ("tts", "llm", "line", "stt"):
        per = with_gst.get(part, 0.0) / minutes
        if per <= USUAL_PER_MINUTE[part]:
            continue
        if part == "tts":
            chars = parts.get("tts_characters", 0) / minutes
            reasons.append(f"voice ₹{per:.2f} a minute ({chars:.0f} characters a minute; usually under "
                           f"{USUAL_VOICE_CHARS})")
        elif part == "llm":
            tokens = parts.get("llm_input_tokens", 0) / minutes
            reasons.append(f"AI replies ₹{per:.2f} a minute ({tokens:,.0f} tokens sent a minute)")
        else:
            reasons.append(f"{PART_NAMES[part]} ₹{per:.2f} a minute (usually under ₹{USUAL_PER_MINUTE[part]:.2f})")
    if cost_estimated:
        reasons.append("AI tokens partly estimated (a reply cut short), so the cost may be a little high")
    if not reasons and with_gst:
        part, rupees = max(with_gst.items(), key=lambda kv: kv[1])
        reasons.append(f"no single part out of the ordinary; the biggest was {PART_NAMES.get(part, part)} "
                       f"₹{rupees:.2f} of ₹{float(cost_paise) / 100:.2f}")
    return reasons


def loss_line(row: dict) -> str:
    """One loss-making call for an alert or a report: where, when, how long, the money, why."""
    s = int(row["seconds"])
    loss = Decimal(str(row["cost_paise"])) - row["revenue_paise"]
    when = row["started_at"].astimezone(INDIA).strftime("%d %b %H:%M")
    return (f"{row['workspace']}, {when}, {s // 60} min {s % 60} s {row['tier']}: charged "
            f"{paise_text(row['revenue_paise'])}, cost {paise_text(row['cost_paise'])} with GST, lost "
            f"{paise_text(loss)}. Why: " + "; ".join(loss_reasons(
                seconds=s, tier=row["tier"], revenue_paise=row["revenue_paise"], cost_paise=row["cost_paise"],
                cost_estimated=row["cost_estimated"], gst_percent=row["gst_percent"], parts=row["parts"] or {})))
