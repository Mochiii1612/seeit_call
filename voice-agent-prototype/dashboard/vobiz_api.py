"""Talking to Vobiz's REST API about phone numbers (Phase 5c): a mock for everything, and a live
client that can only read the inventory.

    vobiz = make_vobiz(settings)                     # VOBIZ_INVENTORY, VOBIZ_API
    page = await vobiz.inventory(search="80")        # numbers for sale: mock or live, read-only
    sub = await vobiz.writes.create_subaccount(...)  # mock only, until a later step is approved

Two switches, in /opt/callvilo/dashboard.env (dashboard/config.py):

    VOBIZ_INVENTORY  mock (the default): a fixed list of sample numbers, no request.
                     live: GET /api/v1/Account/{auth_id}/inventory/numbers with the master Auth ID
                     and Auth Token (./deploy.sh vobiz-key). That is the only request this file can
                     send: LiveInventory has no other method, so live mode cannot make a sub-account,
                     start a KYC session or buy a number.
    VOBIZ_API        mock only, for now: sub-accounts, KYC and purchases go to MockVobiz. A live
                     writer comes in a later step, behind its own approval.

Docs read 12 Dec 2026: https://www.vobiz.ai/docs/account-phone-number/list-inventory-numbers.md and
https://www.vobiz.ai/docs/api-reference/authentication.md. Headers X-Auth-ID and X-Auth-Token;
query country, search (part of the E.164 number), exclude, page, per_page (at most 100); answer
{"items": [...], "page", "per_page", "total"}, each item with e164, region, setup_fee, monthly_fee,
currency. The fees' unit is one of the questions put to Vobiz: pricing.json number_price
vobiz_fee_unit says how to read them (dashboard/numbers.py).

The request quota is shared by the whole Vobiz account, the phone line's included, so live
answers are kept CACHE_S seconds and a page asks for one page of numbers at a time.
"""

from __future__ import annotations

import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

import httpx

log = logging.getLogger(__name__)
BASE_URL = "https://api.vobiz.ai/api/v1"
TIMEOUT_S = 10.0
CACHE_S = 60.0
MAX_PER_PAGE = 100
AUTH_ID_RE = re.compile(r"MA_[A-Za-z0-9]{4,64}")
TOKEN_RE = re.compile(r"[A-Za-z0-9_.\-]{16,200}")
APP_ID_RE = re.compile(r"[A-Za-z0-9_\-]{4,80}")
SEARCH_RE = re.compile(r"[0-9]{0,12}")
COUNTRY_RE = re.compile(r"[A-Z]{2}")


class VobizError(RuntimeError):
    """Vobiz could not be asked, or answered something unusable. The message is safe to show."""


@dataclass(frozen=True)
class InventoryNumber:
    e164: str
    region: str
    monthly_fee: Decimal | None  # in `currency`, as Vobiz gave it (see vobiz_fee_unit)
    setup_fee: Decimal | None
    currency: str
    voice: bool = True


@dataclass(frozen=True)
class InventoryPage:
    items: tuple[InventoryNumber, ...]
    page: int
    per_page: int
    total: int
    source: str  # "mock" or "live"

    @property
    def pages(self) -> int:
        return max(1, -(-self.total // self.per_page)) if self.per_page else 1


def clean_search(text: str) -> str:
    """The digits to look for in a number, at most 12; anything else is dropped."""
    return re.sub(r"[^0-9]", "", text or "")[:12]


def _fee(value) -> Decimal | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        fee = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return fee if fee.is_finite() and fee >= 0 else None


def parse_inventory(body: object, *, page: int, per_page: int, source: str) -> InventoryPage:
    """Vobiz's answer as an InventoryPage, keeping only what the page shows (never account ids)."""
    if not isinstance(body, dict) or not isinstance(body.get("items"), list):
        raise VobizError("Vobiz answered without a list of numbers")
    items = []
    for raw in body["items"]:
        if not isinstance(raw, dict):
            continue
        e164 = str(raw.get("e164") or "").strip()
        if not re.fullmatch(r"\+[1-9][0-9]{7,14}", e164):
            continue
        if raw.get("is_blocked") is True or raw.get("is_spam") is True or raw.get("voice_enabled") is False:
            continue
        # A minimum rental period (the 92 series: 6 months on 12 Dec 2026) is a cost we can't pass on.
        months = raw.get("minimum_commitment_months")
        if isinstance(months, int) and not isinstance(months, bool) and months > 0:
            continue
        caps = raw.get("capabilities") if isinstance(raw.get("capabilities"), dict) else {}
        items.append(InventoryNumber(
            e164=e164, region=str(raw.get("region") or "")[:80],
            monthly_fee=_fee(raw.get("monthly_fee")), setup_fee=_fee(raw.get("setup_fee")),
            currency=str(raw.get("currency") or "").upper()[:3], voice=caps.get("voice", True) is not False))
    total = body.get("total")
    total = total if isinstance(total, int) and total >= 0 else len(items)
    return InventoryPage(items=tuple(items), page=page, per_page=per_page, total=total, source=source)


# ---------------------------------------------------------------------- the mock

# Sample numbers: not real ones, and the page says so whenever they are shown. The series, regions
# and fees are as Vobiz's live inventory had them on 12 Dec 2026 (fees in rupees, INR).
_MOCK_SERIES = (("80", "Karnataka", "500", "100", 20), ("79", "Gujarat", "600", "100", 20),
                ("92", "92 Series", "1000", "100", 5))


def mock_inventory_numbers() -> tuple[InventoryNumber, ...]:
    return tuple(InventoryNumber(e164=f"+91{series}{47090000 + i * 7:08d}", region=region, monthly_fee=Decimal(fee),
                                 setup_fee=Decimal(setup), currency="INR")
                 for series, region, fee, setup, count in _MOCK_SERIES for i in range(count))


@dataclass
class MockVobiz:
    """Vobiz in memory: the inventory, and the writes later steps will need. No request, no money.

    The writes keep state here only, so a test can follow a number from inventory to assigned.
    A sub-account's auth token is never returned: the real one would be thrown away too.
    """
    numbers: list[InventoryNumber] = field(default_factory=lambda: list(mock_inventory_numbers()))
    subaccounts: dict[str, dict] = field(default_factory=dict)  # SA_… -> {"name", "email", "kyc"}
    owned: dict[str, dict] = field(default_factory=dict)  # e164 -> {"sub_auth_id", "app_id"}
    calls: list[tuple] = field(default_factory=list)  # what was asked, for the tests
    mode = "mock"

    async def inventory(self, *, country: str = "IN", search: str = "", page: int = 1,
                        per_page: int = 25) -> InventoryPage:
        self.calls.append(("inventory", country, search, page, per_page))
        per_page = max(1, min(per_page, MAX_PER_PAGE))
        page = max(1, page)
        found = [n for n in self.numbers if n.e164 not in self.owned and country == "IN"
                 and (not search or search in n.e164)]
        start = (page - 1) * per_page
        return InventoryPage(items=tuple(found[start:start + per_page]), page=page, per_page=per_page,
                             total=len(found), source="mock")

    async def create_subaccount(self, *, name: str, email: str) -> str:
        """A customer_use sub-account; returns its Auth ID (SA_…). Its token is not kept."""
        if not email:
            raise VobizError("a customer_use sub-account needs an email address")
        sub = "SA_" + secrets.token_hex(8).upper()
        self.subaccounts[sub] = {"name": name, "email": email, "kyc": "not_started"}
        self.calls.append(("create_subaccount", name))
        return sub

    async def kyc_status(self, sub_auth_id: str) -> str:
        return self._sub(sub_auth_id)["kyc"]

    async def set_kyc(self, sub_auth_id: str, status: str) -> None:
        """For tests: what Vobiz's KYC would decide."""
        self._sub(sub_auth_id)["kyc"] = status

    async def purchase(self, e164: str, *, sub_auth_id: str) -> None:
        self._sub(sub_auth_id)
        if e164 in self.owned or not any(n.e164 == e164 for n in self.numbers):
            raise VobizError("number not found in inventory")
        self.owned[e164] = {"sub_auth_id": sub_auth_id, "app_id": ""}
        self.calls.append(("purchase", e164, sub_auth_id))

    async def assign_application(self, e164: str, app_id: str) -> None:
        if e164 not in self.owned:
            raise VobizError("number not owned by the account")
        self.owned[e164]["app_id"] = app_id
        self.calls.append(("assign_application", e164, app_id))

    async def release(self, e164: str) -> None:
        if self.owned.pop(e164, None) is None:
            raise VobizError("number not owned by the account")
        self.calls.append(("release", e164))

    def _sub(self, sub_auth_id: str) -> dict:
        if sub_auth_id not in self.subaccounts:
            raise VobizError("no such sub-account")
        return self.subaccounts[sub_auth_id]


# ---------------------------------------------------------------------- live, read-only

class LiveInventory:
    """Vobiz's inventory, read with the master keys. Has no method that changes anything."""
    mode = "live"

    def __init__(self, auth_id: str, auth_token: str, *, base_url: str = BASE_URL,
                 transport: httpx.AsyncBaseTransport | None = None, clock=time.monotonic) -> None:
        if not AUTH_ID_RE.fullmatch(auth_id or ""):
            raise ValueError("a Vobiz master Auth ID starts with MA_")
        if not TOKEN_RE.fullmatch(auth_token or ""):
            raise ValueError("that does not look like a Vobiz Auth Token")
        self._auth_id = auth_id
        self._headers = {"X-Auth-ID": auth_id, "X-Auth-Token": auth_token, "Accept": "application/json"}
        self._base = base_url.rstrip("/")
        self._transport = transport
        self._clock = clock
        self._cache: dict[tuple, tuple[float, InventoryPage]] = {}

    def __repr__(self) -> str:  # never the token
        return f"LiveInventory({self._auth_id[:5]}…)"

    async def inventory(self, *, country: str = "IN", search: str = "", page: int = 1,
                        per_page: int = 25) -> InventoryPage:
        if not COUNTRY_RE.fullmatch(country) or not SEARCH_RE.fullmatch(search):
            raise VobizError("not a country code or digits to search for")
        page, per_page = max(1, int(page)), max(1, min(int(per_page), MAX_PER_PAGE))
        key = (country, search, page, per_page)
        hit = self._cache.get(key)
        if hit is not None and self._clock() - hit[0] < CACHE_S:
            return hit[1]
        params = {"country": country, "page": page, "per_page": per_page}
        if search:
            params["search"] = search
        url = f"{self._base}/Account/{self._auth_id}/inventory/numbers"
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=self._transport) as client:
                r = await client.get(url, params=params, headers=self._headers)
        except httpx.HTTPError as exc:
            log.warning("vobiz inventory: no answer (%s)", type(exc).__name__)
            raise VobizError("Vobiz did not answer") from None
        if r.status_code in (401, 403):
            log.warning("vobiz inventory: %s, the Auth ID or token was refused", r.status_code)
            raise VobizError("Vobiz refused the Auth ID and token (./deploy.sh vobiz-key)")
        if r.status_code == 429:
            log.warning("vobiz inventory: 429, rate limited")
            raise VobizError("Vobiz says too many requests; try again in a minute")
        if r.status_code != 200:
            log.warning("vobiz inventory: HTTP %s", r.status_code)
            raise VobizError(f"Vobiz answered HTTP {r.status_code}")
        try:
            body = r.json()
        except ValueError:
            raise VobizError("Vobiz answered something that is not JSON") from None
        result = parse_inventory(body, page=page, per_page=per_page, source="live")
        self._cache[key] = (self._clock(), result)
        return result


# ---------------------------------------------------------------------- what the dashboard uses

@dataclass
class Vobiz:
    """The inventory (mock or live) and the writer (mock, for now)."""
    reader: MockVobiz | LiveInventory
    writes: MockVobiz

    @property
    def inventory_mode(self) -> str:
        return self.reader.mode

    @property
    def writes_mode(self) -> str:
        return self.writes.mode

    async def inventory(self, **kw) -> InventoryPage:
        return await self.reader.inventory(**kw)


def make_vobiz(settings, *, transport: httpx.AsyncBaseTransport | None = None) -> Vobiz:
    mock = MockVobiz()
    if settings.vobiz_inventory == "live":
        return Vobiz(reader=LiveInventory(settings.vobiz_auth_id, settings.vobiz_auth_token, transport=transport),
                     writes=mock)
    return Vobiz(reader=mock, writes=mock)
