"""Our wallets at the providers (finance step 5): how long each lasts and when to top it up. Admin
only: customers never see any of it.

    Vobiz     the balance from its API (GET /balance/INR, read-only), and the renewals of the numbers
              in our account (GET /numbers: next billing date and monthly fee). Its debits include GST,
              so its spend is counted with GST.
    Sarvam    no balance API: the newest balance entered by hand (./deploy.sh provider-balance sarvam
              <rupees>), less the usage measured since (calls and the dashboard's own requests),
              priced with rates.json BEFORE GST (we pay the GST when buying credits, not out of them).
    Cartesia  credits read from Cartesia now (GET /balance with an admin key: dashboard/cartesia_api.py,
              ./deploy.sh cartesia-admin-key). Without the key, or when the read fails, the credits
              entered by hand (./deploy.sh provider-balance cartesia <credits> <YYYY-MM-DD>), less the
              characters spoken since (1 credit each); a failed read is said, and is at least stale.
              The plan's renewal date comes from the entry either way (Cartesia's answer has none).
              Rupees at rates.json wallets.cartesia.rupees_per_credit.

Spend a day is the last 7 days' average. Levels (WalletRules, dashboard.env):

    urgent   under WALLET_FLOOR_RUPEES (₹50; Cartesia: that many rupees' worth of credits), or under
             WALLET_URGENT_DAYS (3) days left; Vobiz also when it can't pay the number renewals due in
             the next WALLET_RENEWAL_DAYS (5) days
    warn     under WALLET_WARN_DAYS (7) days left; Cartesia also when its credits run out before the
             plan renews
    stale    a Sarvam or Cartesia entry older than WALLET_STALE_DAYS (30), or none yet (not Cartesia
             when it was read from Cartesia); Cartesia also when its admin key is set but the read failed
    unknown  Vobiz could not be read

A warning says "top up X within N days": X brings the balance to WALLET_TOPUP_DAYS (30) days of spend
(at least the floor plus the renewals due), rounded up (₹500; 10,000 credits); N is the days until
it would turn urgent. The same rule (the floor plus the renewals due) is what a number purchase must
leave in the Vobiz wallet (dashboard/number_buy.py). Alerts, never an automatic action.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from zoneinfo import ZoneInfo

from voice_agent import call_cost

INDIA = ZoneInfo("Asia/Kolkata")
PROVIDERS = ("vobiz", "sarvam", "cartesia")
NAMES = {"vobiz": "Vobiz", "sarvam": "Sarvam", "cartesia": "Cartesia"}
LEVELS = ("ok", "stale", "unknown", "warn", "urgent")  # least to most pressing
SPEND_DAYS = 7
DEFAULT_NUMBER_MONTHLY_RUPEES = Decimal(500)  # a number whose monthly fee Vobiz didn't give
DEFAULT_RUPEES_PER_CREDIT = Decimal("0.0045")
RENEWING = ("active", "pending_purchase", "blocked")  # pending_release and released are not renewed
# The dashboard's own paid requests (usage_log rows without a call), by kind: which part they price as.
DASHBOARD_KINDS = {"facts": "llm", "draft": "llm", "rewrite": "llm", "greeting": "tts"}


@dataclass(frozen=True)
class WalletRules:
    floor_rupees: int = 50
    warn_days: int = 7
    urgent_days: int = 3
    topup_days: int = 30
    stale_days: int = 30
    renewal_days: int = 5  # Vobiz: the number renewals due this soon must be covered (card top-ups take up to 48 h)


def rules_of(settings) -> WalletRules:
    return WalletRules(**{k: getattr(settings, f"wallet_{k}") for k in WalletRules.__dataclass_fields__
                          if hasattr(settings, f"wallet_{k}")})


def dashboard_model(model: str) -> str:
    """The dashboard logs bare model names ("bulbul:v3", "qwen38-27b", "sonic-3.6"): with their provider."""
    if model.split(":", 1)[0] in ("vobiz", "sarvam", "cartesia", "groq", "exotel"):
        return model
    if model.startswith("sonic"):
        return f"cartesia:{model}"
    return f"sarvam:{model}"  # Bulbul voices and the assistant's chat model are Sarvam's


def use_of(row: dict) -> call_cost.Use | None:
    """A wallet_usage() row as a Use: a call's part ('call_tts' -> tts), or the dashboard's own kind."""
    kind = row["kind"]
    part = kind.removeprefix("call_") if kind.startswith("call_") else DASHBOARD_KINDS.get(kind)
    if part is None:
        return None
    if part == "details":
        part = "llm"
    model = row["model"] if kind.startswith("call_") else dashboard_model(row["model"])
    return call_cost.Use(part, model, input_tokens=int(row["input_tokens"] or 0),
                         cached_tokens=int(row["cached_tokens"] or 0), output_tokens=int(row["output_tokens"] or 0),
                         characters=int(row["characters"] or 0), audio_seconds=float(row["audio_seconds"] or 0),
                         billed_minutes=float(row["billed_minutes"] or 0))


def provider_of(use: call_cost.Use) -> str:
    return (use.model.split(":", 1)[0] if ":" in use.model else use.model).lower()


@dataclass
class Spent:
    rupees: dict = field(default_factory=dict)  # provider -> Decimal, before GST
    characters: dict = field(default_factory=dict)  # provider -> int (TTS characters)
    unpriced: int = 0  # uses with no rate (not counted)


def spent(rows: list[dict], rates: dict) -> Spent:
    out = Spent()
    for row in rows:
        use = use_of(row)
        if use is None:
            continue
        prov = provider_of(use)
        if use.part == "tts":
            out.characters[prov] = out.characters.get(prov, 0) + use.characters
        rupees = call_cost.rupees_for(use, rates)
        if rupees is None:
            out.unpriced += 1
            continue
        out.rupees[prov] = out.rupees.get(prov, Decimal(0)) + Decimal(str(rupees))
    return out


@dataclass(frozen=True)
class Renewal:
    e164: str
    due: date | None
    rupees: Decimal  # with GST
    status: str


def renewals_of(owned, gst: Decimal) -> list[Renewal]:
    """The numbers in our Vobiz account that renew, each with its monthly fee and GST, soonest first."""
    out = [Renewal(o.e164, o.next_billing, ((o.monthly_fee if o.monthly_fee is not None
                                              else DEFAULT_NUMBER_MONTHLY_RUPEES) * gst).quantize(Decimal("0.01")),
                   o.status)
           for o in owned if o.status in RENEWING]
    return sorted(out, key=lambda r: (r.due or date.max, r.e164))


def renewals_due(renewals: list[Renewal], today: date, days: int) -> Decimal:
    """What the renewals due by today + days come to (a date already past counts: it is due)."""
    return sum((r.rupees for r in renewals if r.due is not None and r.due <= today + timedelta(days=days)), Decimal(0))


@dataclass
class Wallet:
    provider: str
    unit: str  # "rupees" or "credits"
    balance: Decimal | None
    per_day: Decimal | None  # in the unit
    rupees_per_unit: Decimal = Decimal(1)
    source: str = ""
    entered_at: datetime | None = None
    renews_on: date | None = None
    renewals: Decimal = Decimal(0)  # Vobiz: rupees due in the next renewal_days days
    detail: str = ""  # what the spend is made of
    error: str = ""
    level: str = "ok"
    reasons: list = field(default_factory=list)
    days_left: Decimal | None = None
    topup: Decimal | None = None
    within_days: int | None = None
    floor: Decimal = Decimal(0)  # in the unit

    @property
    def name(self) -> str:
        return NAMES[self.provider]

    def amount(self, value: Decimal | None) -> str:
        return money(value, self.unit, self.rupees_per_unit)


def money(value, unit: str = "rupees", per_unit: Decimal = Decimal(1)) -> str:
    if value is None:
        return "unknown"
    if unit == "credits":
        return f"{int(value):,} credits (₹{value * per_unit:,.2f})"
    return f"₹{Decimal(value):,.2f}"


def age(entered_at: datetime, now: datetime) -> str:
    days = (now - entered_at).total_seconds() / 86400
    if days < 1:
        hours = int(days * 24)
        return "less than an hour ago" if hours < 1 else f"{hours} h ago"
    return f"{int(days)} day{'s' if int(days) != 1 else ''} ago"


def _raise(level: str, new: str) -> str:
    return new if LEVELS.index(new) > LEVELS.index(level) else level


def assess(w: Wallet, rules: WalletRules, now: datetime) -> Wallet:
    """Sets level, reasons, days left and the top-up on w (and returns it)."""
    w.floor = (Decimal(rules.floor_rupees) / w.rupees_per_unit).quantize(Decimal(1), rounding=ROUND_CEILING)
    if w.error:
        w.level, w.reasons = "unknown", [w.error]
        return w
    if w.entered_at is not None and now - w.entered_at > timedelta(days=rules.stale_days):
        w.level = _raise(w.level, "stale")
        w.reasons.append(f"the balance was entered {age(w.entered_at, now)}: enter it again")
    if w.balance is None:
        w.level = _raise(w.level, "stale")
        w.reasons.append("no balance entered yet")
        return w
    if w.per_day:
        w.days_left = (w.balance / w.per_day).quantize(Decimal("0.1"))
    if w.balance < w.floor:
        w.level = _raise(w.level, "urgent")
        w.reasons.append(f"under the ₹{rules.floor_rupees} floor"
                         + (f" ({w.floor:,} credits)" if w.unit == "credits" else ""))
    if w.renewals and w.balance < w.renewals:
        w.level = _raise(w.level, "urgent")
        w.reasons.append(f"can't pay the number renewals due in the next {rules.renewal_days} days "
                         f"({money(w.renewals)})")
    if w.days_left is not None and w.days_left < rules.urgent_days:
        w.level = _raise(w.level, "urgent")
        w.reasons.append(f"{w.days_left} days left (under {rules.urgent_days})")
    elif w.days_left is not None and w.days_left < rules.warn_days:
        w.level = _raise(w.level, "warn")
        w.reasons.append(f"{w.days_left} days left (under {rules.warn_days})")
    if w.renews_on is not None and w.per_day:
        until = Decimal(max(0, (w.renews_on - now.astimezone(INDIA).date()).days))
        if w.balance < w.per_day * until:
            w.level = _raise(w.level, "warn")
            w.reasons.append(f"runs out before the plan renews on {w.renews_on:%d %b}")
    if w.level in ("warn", "urgent"):
        target = max((w.per_day or 0) * rules.topup_days, w.floor + w.renewals / w.rupees_per_unit)
        step = Decimal(10_000) if w.unit == "credits" else Decimal(500)
        need = max(target - w.balance, Decimal(1))
        w.topup = (need / step).to_integral_value(rounding=ROUND_CEILING) * step
        if w.level == "urgent" or w.days_left is None:
            w.within_days = 0
        else:
            w.within_days = max(0, math.floor(w.days_left - rules.urgent_days))
    return w


def topup_line(w: Wallet) -> str:
    if w.topup is None:
        return ""
    when = "now" if not w.within_days else f"within {w.within_days} day{'s' if w.within_days != 1 else ''}"
    return f"top up {w.amount(w.topup)} {when}"


def alert_text(w: Wallet) -> str:
    """One line for the journal and the email."""
    bits = [f"{w.name} wallet {w.level.upper()}: {w.amount(w.balance)}"]
    if w.days_left is not None:
        bits.append(f"{w.days_left} days left at {w.amount(w.per_day)} a day")
    bits += w.reasons
    line = "; ".join(bits)
    if w.topup is not None:
        line += f". {topup_line(w).capitalize()}"
    return line + ". (./deploy.sh finance)"


# ---------------------------------------------------------------------------- gathering

async def gather(rows, vobiz_reader, rates: dict, gst: Decimal, rules: WalletRules, now: datetime,
                 cartesia_reader=None) -> dict:
    """Every provider's Wallet, assessed, and Vobiz's renewals. `rows(sql, params)` is an async
    function returning dicts (the dashboard's role or a superuser); `vobiz_reader` and
    `cartesia_reader` (dashboard/cartesia_api.py) may be None."""
    usage_7d = spent(await rows("SELECT * FROM wallet_usage(%(since)s)",
                                {"since": now - timedelta(days=SPEND_DAYS)}), rates)
    entries = {r["provider"]: r for r in await rows("SELECT * FROM latest_provider_balances()", {})}
    wallets: dict[str, Wallet] = {}
    today = now.astimezone(INDIA).date()

    # Vobiz
    renewals: list[Renewal] = []
    vobiz = Wallet("vobiz", "rupees", None, None, source="read from Vobiz now")
    line = usage_7d.rupees.get("vobiz", Decimal(0)) * gst / SPEND_DAYS
    if vobiz_reader is None:
        vobiz.error = "Vobiz is not readable here (VOBIZ_INVENTORY is mock)"
    else:
        try:
            wallet = await vobiz_reader.wallet()
            vobiz.balance = Decimal(wallet.available)
            renewals = renewals_of(await vobiz_reader.owned_numbers(), gst)
        except Exception as exc:  # noqa: BLE001 - VobizError, or anything else: the check must not stop
            vobiz.error = f"Vobiz could not be read ({type(exc).__name__}: {exc})"
            vobiz.balance = None
    rent = sum((r.rupees for r in renewals), Decimal(0)) / 30
    vobiz.per_day = line + rent
    vobiz.renewals = renewals_due(renewals, today, rules.renewal_days)
    vobiz.detail = f"calls {money(line)}, number rent {money(rent)}, with GST"
    wallets["vobiz"] = vobiz

    # Sarvam
    e = entries.get("sarvam")
    sarvam = Wallet("sarvam", "rupees", None, usage_7d.rupees.get("sarvam", Decimal(0)) / SPEND_DAYS,
                    detail="speech, voice and AI, before GST")
    if e is not None:
        since = spent(await rows("SELECT * FROM wallet_usage(%(since)s)", {"since": e["entered_at"]}), rates)
        used = since.rupees.get("sarvam", Decimal(0))
        sarvam.balance, sarvam.entered_at = Decimal(e["amount"]) - used, e["entered_at"]
        sarvam.source = (f"{money(e['amount'])} entered {age(e['entered_at'], now)} "
                         f"({e['entered_at'].astimezone(INDIA):%d %b %H:%M}), less {money(used)} used since")
    wallets["sarvam"] = sarvam

    # Cartesia
    entry = ((rates.get("wallets") or {}).get("cartesia") or {})
    per_credit = Decimal(str(entry.get("rupees_per_credit") or DEFAULT_RUPEES_PER_CREDIT))
    per_char = Decimal(str(entry.get("credits_per_character") or 1))
    e = entries.get("cartesia")
    cartesia = Wallet("cartesia", "credits", None, Decimal(usage_7d.characters.get("cartesia", 0)) * per_char / SPEND_DAYS,
                      rupees_per_unit=per_credit, detail="characters spoken")
    renews = f"; the plan renews on {e['renews_on']:%d %b %Y}" if e is not None and e["renews_on"] else ""
    read, failed = None, ""
    if cartesia_reader is not None:
        try:
            read = await cartesia_reader.balance()
        except Exception as exc:  # noqa: BLE001 - CartesiaError, or anything else: the check must not stop
            failed = f"Cartesia could not be read ({exc})"
    if read is not None:
        cartesia.balance, cartesia.renews_on = Decimal(read.credits), (e["renews_on"] if e is not None else None)
        cartesia.source = f"read from Cartesia now (as of {read.as_of.astimezone(INDIA):%d %b %H:%M}){renews}"
    elif failed and e is None:
        cartesia.error = failed
    elif e is not None:
        since = spent(await rows("SELECT * FROM wallet_usage(%(since)s)", {"since": e["entered_at"]}), rates)
        used = Decimal(since.characters.get("cartesia", 0)) * per_char
        cartesia.balance, cartesia.entered_at, cartesia.renews_on = Decimal(e["amount"]) - used, e["entered_at"], e["renews_on"]
        cartesia.source = (f"{int(e['amount']):,} credits entered {age(e['entered_at'], now)} "
                           f"({e['entered_at'].astimezone(INDIA):%d %b %H:%M}), less {int(used):,} used since"
                           + renews)
        if failed:  # the key is set but didn't work: said, and at least stale, so that it is alerted
            cartesia.source = f"{failed}; the figure entered by hand instead: {cartesia.source}"
            cartesia.level = "stale"
            cartesia.reasons.append(f"{failed}: check the admin key (./deploy.sh cartesia-admin-key)")
    wallets["cartesia"] = cartesia

    for w in wallets.values():
        assess(w, rules, now)
    return {"wallets": wallets, "renewals": renewals, "today": today}


def purchase_floor(rules: WalletRules, renewals: list[Renewal], today: date) -> Decimal:
    """What a number purchase must leave in the Vobiz wallet: the floor plus the renewals due soon."""
    return Decimal(rules.floor_rupees) + renewals_due(renewals, today, rules.renewal_days)
