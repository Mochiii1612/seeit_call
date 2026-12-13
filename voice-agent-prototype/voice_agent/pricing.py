"""What Callvilo charges a workspace, from its credits: the prices live in config, not code.

    prices = load_pricing()                      # voice_agent/assets/pricing.json, or PRICING_FILE
    paise = call_charge(prices, 95, "sarvam")    # a 95 s call in a standard voice: 792 paise

pricing.json (all amounts in paise, 100 paise = ₹1):
    call_per_minute_paise       {"standard": 500, "premium": 700}: ₹5 and ₹7 a minute, billed per
                                second (a call is charged seconds × rate / 60, rounded up to a paisa)
    premium_voice_backends      the TTS backends whose voices are premium (["cartesia"]); every other
                                voice is standard
    number_rent_per_month_paise ₹649 a month for a phone number, charged from credits on its rent date
    trial_credit_paise          credit a new workspace starts with (0: none)
    low_credit_paise            the balances that warn the owner ([10000, 2500]: ₹100 and ₹25)

Credits live in credit_ledger, one row per top-up, call charge or month of rent: the balance is
always the sum of a workspace's rows, never a stored total (migrations/0001, 0012). The file is
read again when it changes, so a new price applies from the next call without a restart.
"""

from __future__ import annotations

import json
import math
import os
from dataclasses import dataclass
from pathlib import Path

PRICING_FILE = Path(os.getenv("PRICING_FILE") or Path(__file__).resolve().parent / "assets" / "pricing.json")
TIERS = ("standard", "premium")
TIER_NAMES = {"standard": "Starter", "premium": "Premium"}  # what customers see: Sarvam voices are Starter, Cartesia Premium
_cache: dict[Path, tuple[float, "Pricing"]] = {}


class PricingError(ValueError):
    """pricing.json is missing something, or has an amount that makes no sense."""


@dataclass(frozen=True)
class Pricing:
    per_minute: dict  # tier -> paise a minute
    premium_backends: frozenset[str]
    number_rent: int  # paise a month
    trial_credit: int  # paise
    low_credit: tuple[int, ...]  # paise, highest first
    min_topup: int = 10000  # paise: the smallest top-up a customer may pay (the payments track)

    def tier_of(self, voice_backend: str) -> str:
        return "premium" if (voice_backend or "").lower() in self.premium_backends else "standard"


def _paise(value, what: str, *, allow_zero: bool = True) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0 or (value == 0 and not allow_zero):
        raise PricingError(f"pricing: {what} must be a whole number of paise{'' if allow_zero else ' above 0'}")
    return value


def parse(raw: dict) -> Pricing:
    per_minute = raw.get("call_per_minute_paise") or {}
    if set(per_minute) != set(TIERS):
        raise PricingError(f"pricing: call_per_minute_paise needs exactly {', '.join(TIERS)}")
    low = raw.get("low_credit_paise", [])
    if not isinstance(low, list):
        raise PricingError("pricing: low_credit_paise must be a list of amounts")
    return Pricing(
        per_minute={tier: _paise(per_minute[tier], f"call_per_minute_paise.{tier}", allow_zero=False) for tier in TIERS},
        premium_backends=frozenset(str(b).lower() for b in raw.get("premium_voice_backends", [])),
        number_rent=_paise(raw.get("number_rent_per_month_paise", 0), "number_rent_per_month_paise"),
        trial_credit=_paise(raw.get("trial_credit_paise", 0), "trial_credit_paise"),
        low_credit=tuple(sorted({_paise(x, "low_credit_paise", allow_zero=False) for x in low}, reverse=True)),
        min_topup=_paise(raw.get("min_topup_paise", 10000), "min_topup_paise", allow_zero=False))


def load_pricing(path: Path | str | None = None) -> Pricing:
    """pricing.json, read again when it changes. Raises PricingError (or OSError) if it is unusable."""
    path = Path(path or PRICING_FILE)
    mtime = path.stat().st_mtime
    hit = _cache.get(path)
    if hit is None or hit[0] != mtime:
        hit = _cache[path] = (mtime, parse(json.loads(path.read_text(encoding="utf-8"))))
    return hit[1]


def call_charge(pricing: Pricing, seconds: float, voice_backend: str) -> int:
    """What a call of `seconds` in a voice of `voice_backend` costs the workspace, in paise:
    billed per second, rounded up to a whole paisa. 0 for a call that never connected."""
    whole = max(0, math.ceil(seconds - 1e-9)) if seconds and seconds > 0 else 0
    if whole == 0:
        return 0
    return math.ceil(whole * pricing.per_minute[pricing.tier_of(voice_backend)] / 60)


def rupees(paise: int) -> str:
    """₹ with Indian digit grouping: 12345600 paise -> ₹1,23,456; 79250 -> ₹792.50; -500 -> -₹5."""
    sign = "-" if paise < 0 else ""
    whole, part = divmod(abs(int(paise)), 100)
    digits = str(whole)
    if len(digits) > 3:
        head, tail = digits[:-3], digits[-3:]
        groups = []
        while len(head) > 2:
            groups.insert(0, head[-2:])
            head = head[:-2]
        digits = ",".join(([head] if head else []) + groups) + "," + tail
    return f"{sign}₹{digits}" + (f".{part:02d}" if part else "")
