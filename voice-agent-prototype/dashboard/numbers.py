"""Getting a phone number (Phase 5c): the numbers for sale, at our price (buying: number_buy.py).

    price = load_number_price()                      # pricing.json "number_price"
    page = await available(vobiz, price, search="80", page=1, kind="landline")

    python -m dashboard.numbers inventory [digits]   # the same list in a terminal: ./deploy.sh vobiz-numbers

The page (/numbers, behind NUMBERS=1) lists what Vobiz has for sale (dashboard/vobiz_api.py: a
sample list, or Vobiz's own with VOBIZ_INVENTORY=live) at what the workspace would pay, in two
tabs, Landline and Mobile (each series' "type").

pricing.json "number_price" (amounts in paise; voice_agent/assets/pricing.json):
    mode               "series", "flat" or "vobiz_plus_margin"
    series             by the two digits after +91: {"80": {"name", "type", "monthly_paise", "setup_paise"},
                       "92": {"type": "mobile", "hidden": true}, ...}; type "landline" (the default) or
                       "mobile". A series not listed, or hidden, is not offered.
                       Since 12 Dec 2026: 80 (Karnataka) ₹749 a month, 79 (Gujarat) ₹849, ₹0 setup;
                       92 (mobile) hidden. Final prices: no GST is added on top.
    flat               {"monthly_paise", "setup_paise"}: every number at one price.
    vobiz_plus_margin  {"monthly_margin_paise", "monthly_margin_percent", "setup_margin_paise",
                       "setup_margin_percent"}: Vobiz's fee, plus the percent, plus the amount,
                       rounded up to a whole rupee. Only fees in INR are priced; others not offered.
    vobiz_fee_unit     how to read Vobiz's monthly_fee and setup_fee: "rupees" (500 is ₹500) or
                       "paise" (50000 is ₹500). Rupees: the live inventory on 12 Dec 2026 had 500 and
                       600 a month, 100 to set up, in INR.
    vobiz_gst_percent  the GST we pay on Vobiz's fees (18), for the safety rule below.
    grace_days         how long a number's rent may stay unpaid before it is up for release (7)

The safety rule, in every mode: a number is never offered when Vobiz's monthly fee plus GST is
more than our monthly price, or its setup and first month plus GST are more than our first month
(our setup and monthly price). A number whose fees aren't known can't be checked, so it isn't
offered either.
"""

from __future__ import annotations

import asyncio
import json
import math
import sys
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path

from dashboard import vobiz_api
from dashboard.vobiz_api import InventoryNumber, VobizError
from voice_agent import pricing
from voice_agent.pricing import PricingError, rupees

MODES = ("series", "flat", "vobiz_plus_margin")
KINDS = ("landline", "mobile")
FEE_UNITS = ("rupees", "paise")
PER_PAGE = 25
MAX_PERCENT = Decimal(500)
_cache: dict[Path, tuple[float, "NumberPrice"]] = {}


@dataclass(frozen=True)
class Series:
    name: str
    monthly: int  # paise
    setup: int
    hidden: bool = False
    kind: str = "landline"


@dataclass(frozen=True)
class NumberPrice:
    mode: str
    flat_monthly: int
    flat_setup: int
    monthly_margin: int
    monthly_percent: Decimal
    setup_margin: int
    setup_percent: Decimal
    fee_unit: str
    series: dict = None  # "80" -> Series
    gst_percent: Decimal = Decimal(18)
    grace_days: int = 7

    def series_of(self, e164: str) -> Series | None:
        return (self.series or {}).get(e164[3:5]) if e164.startswith("+91") else None


@dataclass(frozen=True)
class Quote:
    monthly: int  # paise: what the workspace pays a month
    setup: int  # paise: once, when the number is bought
    vobiz_monthly: int | None  # paise: what Vobiz charges us, when known
    vobiz_setup: int | None
    name: str = ""  # the series' name, when priced by series

    @property
    def first_month(self) -> int:
        return self.setup + self.monthly


def _paise(value, what: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise PricingError(f"pricing: number_price.{what} must be a whole number of paise")
    return value


def _percent(value, what: str) -> Decimal:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise PricingError(f"pricing: number_price.{what} must be a number")
    percent = Decimal(str(value))
    if not 0 <= percent <= MAX_PERCENT:
        raise PricingError(f"pricing: number_price.{what} must be from 0 to {MAX_PERCENT}")
    return percent


def parse_number_price(raw: dict) -> NumberPrice:
    section = raw.get("number_price")
    if not isinstance(section, dict):
        raise PricingError("pricing: number_price is missing")
    mode = section.get("mode")
    if mode not in MODES:
        raise PricingError(f"pricing: number_price.mode must be one of {', '.join(MODES)}")
    unit = section.get("vobiz_fee_unit", "rupees")
    if unit not in FEE_UNITS:
        raise PricingError(f"pricing: number_price.vobiz_fee_unit must be one of {', '.join(FEE_UNITS)}")
    flat = section.get("flat") or {}
    margin = section.get("vobiz_plus_margin") or {}
    if not isinstance(flat, dict) or not isinstance(margin, dict):
        raise PricingError("pricing: number_price.flat and vobiz_plus_margin must be objects")
    if mode == "flat" and "monthly_paise" not in flat:
        raise PricingError("pricing: number_price.flat needs monthly_paise")
    price = NumberPrice(
        mode=mode, flat_monthly=_paise(flat.get("monthly_paise", 0), "flat.monthly_paise"),
        flat_setup=_paise(flat.get("setup_paise", 0), "flat.setup_paise"),
        monthly_margin=_paise(margin.get("monthly_margin_paise", 0), "vobiz_plus_margin.monthly_margin_paise"),
        monthly_percent=_percent(margin.get("monthly_margin_percent", 0), "vobiz_plus_margin.monthly_margin_percent"),
        setup_margin=_paise(margin.get("setup_margin_paise", 0), "vobiz_plus_margin.setup_margin_paise"),
        setup_percent=_percent(margin.get("setup_margin_percent", 0), "vobiz_plus_margin.setup_margin_percent"),
        fee_unit=unit)
    if mode == "flat" and price.flat_monthly == 0:
        raise PricingError("pricing: number_price.flat.monthly_paise must be above 0")
    raw_series = section.get("series") or {}
    if not isinstance(raw_series, dict):
        raise PricingError("pricing: number_price.series must be an object, by the digits after +91")
    series = {}
    for key, rule in raw_series.items():
        if not (isinstance(key, str) and len(key) == 2 and key.isdigit()) or not isinstance(rule, dict):
            raise PricingError(f"pricing: number_price.series.{key} must be two digits with an object")
        hidden = rule.get("hidden", False)
        if not isinstance(hidden, bool):
            raise PricingError(f"pricing: number_price.series.{key}.hidden must be true or false")
        if not hidden and "monthly_paise" not in rule:
            raise PricingError(f"pricing: number_price.series.{key} needs monthly_paise, or hidden")
        monthly = _paise(rule.get("monthly_paise", 0), f"series.{key}.monthly_paise")
        if not hidden and monthly == 0:
            raise PricingError(f"pricing: number_price.series.{key}.monthly_paise must be above 0")
        kind = rule.get("type", "landline")
        if kind not in KINDS:
            raise PricingError(f"pricing: number_price.series.{key}.type must be one of {', '.join(KINDS)}")
        series[key] = Series(name=str(rule.get("name") or "")[:40], monthly=monthly,
                             setup=_paise(rule.get("setup_paise", 0), f"series.{key}.setup_paise"), hidden=hidden,
                             kind=kind)
    if mode == "series" and not any(not x.hidden for x in series.values()):
        raise PricingError("pricing: number_price.mode is series, but no series has a price")
    gst = _percent(section.get("vobiz_gst_percent", 18), "vobiz_gst_percent")
    grace = section.get("grace_days", 7)
    if isinstance(grace, bool) or not isinstance(grace, int) or not 0 <= grace <= 60:
        raise PricingError("pricing: number_price.grace_days must be a whole number of days, 0 to 60")
    return NumberPrice(**{**price.__dict__, "series": series, "gst_percent": gst, "grace_days": grace})


def load_number_price(path: Path | str | None = None) -> NumberPrice:
    """pricing.json's number_price, read again when the file changes. Raises PricingError or OSError."""
    path = Path(path or pricing.PRICING_FILE)
    mtime = path.stat().st_mtime
    hit = _cache.get(path)
    if hit is None or hit[0] != mtime:
        hit = _cache[path] = (mtime, parse_number_price(json.loads(path.read_text(encoding="utf-8"))))
    return hit[1]


def fee_paise(fee: Decimal | None, currency: str, unit: str) -> int | None:
    """One of Vobiz's fees in paise, or None when it can't be read as rupees."""
    if fee is None or currency != "INR":
        return None
    try:
        value = fee * 100 if unit == "rupees" else fee
        return int(value.to_integral_value(rounding="ROUND_CEILING"))
    except (InvalidOperation, ValueError):
        return None


def _with_margin(fee: int, percent: Decimal, amount: int) -> int:
    """fee + percent + amount, rounded up to a whole rupee (in paise)."""
    total = Decimal(fee) * (1 + percent / 100) + amount
    return int(math.ceil(total / 100)) * 100


def safe(price: NumberPrice, q: Quote) -> bool:
    """The safety rule: Vobiz's fees plus GST never more than what the workspace pays, for a month
    or for the first month (setup included). Unknown fees can't be checked: not safe."""
    if q.vobiz_monthly is None or q.vobiz_setup is None:
        return False
    with_gst = 1 + price.gst_percent / 100
    return (Decimal(q.vobiz_monthly) * with_gst <= q.monthly
            and Decimal(q.vobiz_setup + q.vobiz_monthly) * with_gst <= q.first_month)


def quote(price: NumberPrice, number: InventoryNumber) -> Quote | None:
    """What the workspace would pay for this number, or None when it is not offered."""
    vm = fee_paise(number.monthly_fee, number.currency, price.fee_unit)
    vs = fee_paise(number.setup_fee, number.currency, price.fee_unit)
    if price.mode == "series":
        rule = price.series_of(number.e164)
        if rule is None or rule.hidden:
            return None
        q = Quote(monthly=rule.monthly, setup=rule.setup, vobiz_monthly=vm, vobiz_setup=vs, name=rule.name)
    elif price.mode == "flat":
        q = Quote(monthly=price.flat_monthly, setup=price.flat_setup, vobiz_monthly=vm, vobiz_setup=vs)
    elif vm is None:
        return None
    else:
        q = Quote(monthly=_with_margin(vm, price.monthly_percent, price.monthly_margin),
                  setup=_with_margin(vs or 0, price.setup_percent, price.setup_margin),
                  vobiz_monthly=vm, vobiz_setup=vs)
    return q if safe(price, q) else None


def kind_of(price: NumberPrice, e164: str) -> str:
    rule = price.series_of(e164)
    return rule.kind if rule else ("mobile" if e164[3:4] in "6789" else "landline")


def offered_kinds(price: NumberPrice) -> set[str]:
    """The tabs with something in them: in series mode, the types of the series with a price."""
    if price.mode != "series":
        return set(KINDS)
    return {r.kind for r in price.series.values() if not r.hidden}


async def available(vobiz: vobiz_api.Vobiz, price: NumberPrice | None, *, search: str = "", page: int = 1,
                    kind: str = "landline") -> dict:
    """What /numbers shows: {"numbers": [{e164, region, quote}], "page", "pages", "total", "source", "error"}."""
    out = {"numbers": [], "page": page, "pages": 1, "total": 0, "source": vobiz.inventory_mode, "error": "",
           "not_offered": 0, "none_of_kind": False}
    if price is None:
        out["error"] = "Prices can’t be worked out right now, so no numbers are shown."
        return out
    if kind not in offered_kinds(price):
        out["none_of_kind"] = True
        return out
    # Vobiz leaves out the series that would not be shown here anyway, so its total is right.
    exclude = tuple(sorted("91" + key for key, r in (price.series or {}).items()
                           if price.mode == "series" and (r.hidden or r.kind != kind)))
    try:
        result = await vobiz.inventory(country="IN", search=search, page=page, per_page=PER_PAGE, exclude=exclude)
    except VobizError as exc:
        out["error"] = f"Couldn’t load the numbers for sale: {exc}."
        return out
    for n in result.items:
        q = quote(price, n)
        if q is None or kind_of(price, n.e164) != kind:
            out["not_offered"] += 1
            continue
        out["numbers"].append({"e164": n.e164, "region": q.name or n.region, "quote": q})
    out.update(page=result.page, pages=result.pages, total=result.total, source=result.source)
    return out


# ---------------------------------------------------------------------- the terminal listing

async def _print_inventory(search: str) -> int:
    from dashboard.config import ConfigError, load_dashboard_settings
    try:
        settings = load_dashboard_settings()
    except ConfigError as exc:
        print(f"  the dashboard's settings: {exc}", file=sys.stderr)
        return 1
    vobiz = vobiz_api.make_vobiz(settings)
    try:
        price = load_number_price()
    except (PricingError, OSError, ValueError) as exc:
        print(f"  pricing.json: {exc}", file=sys.stderr)
        price = None
    print(f"  inventory: {vobiz.inventory_mode}{' (sample numbers, not real)' if vobiz.inventory_mode == 'mock' else ' (Vobiz, read-only)'}"
          f"; writer (buys, attaches, releases): {vobiz.writes_mode}"
          + (f"; price: {price.mode}, Vobiz fees read as {price.fee_unit}, safety rule with {price.gst_percent}% GST"
             if price else ""))
    try:
        result = await vobiz.inventory(country="IN", search=search, page=1, per_page=PER_PAGE)
    except VobizError as exc:
        print(f"  {exc}", file=sys.stderr)
        return 1
    print(f"  {result.total} number(s) for sale{f' with {search} in them' if search else ''}; the first {len(result.items)}:")
    print(f"    {'number':<16} {'region':<16} {'Vobiz a month':>14} {'Vobiz setup':>12}   {'we charge':>18}")
    for n in result.items:
        q = quote(price, n) if price else None
        ours = f"{rupees(q.monthly)}/mo + {rupees(q.setup)}" if q else "not offered"
        fee = lambda v: "-" if v is None else f"{v} {n.currency}"
        print(f"    {n.e164:<16} {n.region[:16]:<16} {fee(n.monthly_fee):>14} {fee(n.setup_fee):>12}   {ours:>18}")
    return 0


def main(argv: list[str]) -> int:
    if len(argv) < 1 or argv[0] != "inventory" or len(argv) > 2:
        print("usage: python -m dashboard.numbers inventory [digits]", file=sys.stderr)
        return 2
    return asyncio.run(_print_inventory(vobiz_api.clean_search(argv[1] if len(argv) == 2 else "")))


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
