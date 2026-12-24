"""Talking to Vobiz's REST API about phone numbers (Phase 5c): a mock for everything, a live reader
(read-only) and a live writer (buys, attaches and releases numbers).

    vobiz = make_vobiz(settings)                      # VOBIZ_INVENTORY, VOBIZ_API
    page = await vobiz.reader.inventory(search="80")  # numbers for sale
    n = await vobiz.reader.find("+918047090000")      # still for sale? (fresh, never cached)
    wallet = await vobiz.reader.wallet()              # our master account's balance, INR
    mine = await vobiz.reader.owned_one(e164)         # is it ours now? (after an unclear purchase)
    await vobiz.writer.purchase(e164)                 # POST purchase-from-inventory
    await vobiz.writer.attach(e164, app_id)           # POST numbers/{e164}/application
    await vobiz.writer.release(e164)                  # DELETE numbers/{e164} (standard: cancellable 24 h)

Our Vobiz master account owns every number (no sub-accounts, no customer KYC). Two switches, in
/opt/callvilo/dashboard.env (dashboard/config.py):

    VOBIZ_INVENTORY  mock (sample numbers, no request) or live: the reader, GET requests only
                     (inventory, our numbers, the wallet). LiveReader has no method that sends
                     anything else.
    VOBIZ_API        mock or live: the writer. Live spends our Vobiz wallet, so it needs live
                     inventory too and VOBIZ_APP_ID (./deploy.sh vobiz-api live).

Buying is offered only when both are live, or both mock off production (Vobiz.can_buy): live
inventory with a mock writer would charge a customer for a number nobody bought.

Docs read 12 Dec 2026 (https://www.vobiz.ai/docs/...): account-phone-number/list-inventory-numbers,
list-account-phone-numbers, purchase-from-inventory, unrent-number; applications/attach-number;
account/balance; api-reference/authentication. Headers X-Auth-ID and X-Auth-Token. Fees are in
rupees (the live inventory: 500 a month, 100 setup, INR). Purchase: 404 "number not found in
inventory" (taken), and a failed wallet debit "currently surfaces as a 500" and is rolled back; no
idempotency key, so a purchase is never sent twice: the caller checks owned_one() instead.

The request quota is shared by the whole Vobiz account, the phone line's included, so inventory
pages are kept CACHE_S seconds.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo
from decimal import Decimal, InvalidOperation
from urllib.parse import quote

import httpx

from dashboard.wallets import WalletRules, rules_of

log = logging.getLogger(__name__)
BASE_URL = "https://api.vobiz.ai/api/v1"
INDIA = ZoneInfo("Asia/Kolkata")
TIMEOUT_S = 10.0
WRITE_TIMEOUT_S = 30.0
CACHE_S = 60.0
MAX_PER_PAGE = 100
MAX_OWNED_PAGES = 20
AUTH_ID_RE = re.compile(r"MA_[A-Za-z0-9]{4,64}")
TOKEN_RE = re.compile(r"[A-Za-z0-9_.\-]{16,200}")
APP_ID_RE = re.compile(r"[A-Za-z0-9_\-]{4,80}")
SEARCH_RE = re.compile(r"[0-9]{0,12}")
COUNTRY_RE = re.compile(r"[A-Z]{2}")
E164_RE = re.compile(r"\+[1-9][0-9]{7,14}")
PREFIX_RE = re.compile(r"[0-9]{2,8}")


class VobizError(RuntimeError):
    """Vobiz said no, or answered something unusable. The message is safe to show."""


class NotInInventory(VobizError):
    """Purchase: Vobiz says the number is not for sale (bought by someone, or never stocked)."""


class Unclear(VobizError):
    """No answer, or a server error: whether it happened is not known. Check, never resend."""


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


@dataclass(frozen=True)
class OwnedNumber:
    e164: str
    status: str  # active, pending_purchase, pending_release, released, blocked
    application_id: str
    next_billing: date | None
    monthly_fee: Decimal | None
    currency: str
    release_fee: Decimal | None = None  # what Vobiz charges to give it back (₹700 on new numbers, 12 Dec)
    next_billing_at: datetime | None = None  # the renewal's exact time (UTC; auto-release times from it)


@dataclass(frozen=True)
class Wallet:
    available: Decimal  # rupees we can spend (available_balance, else balance)
    currency: str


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


def _day(value) -> date | None:
    """The India date of a Vobiz timestamp. next_billing_date is a UTC time (purchase time + 30 days,
    e.g. 2027-01-02T15:40:38Z, seen 13 Dec 2026), so its UTC date can be a day early for India."""
    if not value:
        return None
    text = str(value).strip()
    try:
        if len(text) > 10:
            moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if moment.tzinfo is not None:
                return moment.astimezone(INDIA).date()
            return moment.date()
        return date.fromisoformat(text)
    except ValueError:
        return None


def _moment(value) -> datetime | None:
    """A Vobiz timestamp as an aware time (a time without a zone is UTC, as Vobiz's are); None for a bare
    date or anything unreadable: a release is never timed from a guess."""
    text = str(value or "").strip()
    if len(text) <= 10:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def parse_owned(body: object) -> list[OwnedNumber]:
    if not isinstance(body, dict) or not isinstance(body.get("items"), list):
        raise VobizError("Vobiz answered without a list of our numbers")
    out = []
    for raw in body["items"]:
        if isinstance(raw, dict) and E164_RE.fullmatch(str(raw.get("e164") or "")):
            out.append(OwnedNumber(e164=raw["e164"], status=str(raw.get("status") or "")[:20],
                                   application_id=str(raw.get("application_id") or "")[:80],
                                   next_billing=_day(raw.get("next_billing_date")),
                                   monthly_fee=_fee(raw.get("monthly_fee")),
                                   currency=str(raw.get("currency") or "").upper()[:3],
                                   release_fee=_fee(raw.get("release_fee")),
                                   next_billing_at=_moment(raw.get("next_billing_date"))))
    return out


def parse_wallet(body: object) -> Wallet:
    if not isinstance(body, dict):
        raise VobizError("Vobiz answered without a balance")
    amount = _fee(body.get("available_balance"))
    if amount is None:
        amount = _fee(body.get("balance"))
    if amount is None:
        raise VobizError("Vobiz answered without a balance")
    return Wallet(available=amount, currency=str(body.get("currency") or "").upper()[:3])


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
    """Vobiz in memory: reader and writer at once. No request, no money.

    fail: {"purchase" | "attach" | "release" | "wallet" | "owned": exception} raises it once, before
    the step (a list: one entry per call, None to answer that call); after: {"purchase": exception} raises it once AFTER the purchase went through (an
    answer lost on the way back), for the tests.
    """
    numbers: list[InventoryNumber] = field(default_factory=lambda: list(mock_inventory_numbers()))
    owned: dict[str, dict] = field(default_factory=dict)  # e164 -> {"app_id", "status", "fee", "next_billing"}
    wallet_rupees: Decimal = Decimal("10000")
    fail: dict = field(default_factory=dict)
    after: dict = field(default_factory=dict)
    calls: list[tuple] = field(default_factory=list)  # what was asked, for the tests
    mode = "mock"

    def _maybe_fail(self, step: str) -> None:
        exc = self.fail.pop(step, None)
        if isinstance(exc, list):
            if len(exc) > 1:
                self.fail[step] = exc[1:]
            exc = exc[0] if exc else None
        if exc is not None:
            raise exc

    async def inventory(self, *, country: str = "IN", search: str = "", page: int = 1, per_page: int = 25,
                        exclude: tuple[str, ...] = ()) -> InventoryPage:
        self.calls.append(("inventory", country, search, page, per_page, tuple(exclude)))
        per_page = max(1, min(per_page, MAX_PER_PAGE))
        page = max(1, page)
        found = [n for n in self.numbers if n.e164 not in self.owned and country == "IN"
                 and (not search or search in n.e164) and not any(n.e164[1:].startswith(x) for x in exclude)]
        start = (page - 1) * per_page
        return InventoryPage(items=tuple(found[start:start + per_page]), page=page, per_page=per_page,
                             total=len(found), source="mock")

    async def find(self, e164: str) -> InventoryNumber | None:
        self.calls.append(("find", e164))
        return next((n for n in self.numbers if n.e164 == e164 and e164 not in self.owned), None)

    async def wallet(self) -> Wallet:
        self.calls.append(("wallet",))
        self._maybe_fail("wallet")
        return Wallet(available=self.wallet_rupees, currency="INR")

    async def owned_numbers(self) -> list[OwnedNumber]:
        self.calls.append(("owned",))
        self._maybe_fail("owned")
        return [OwnedNumber(e164=k, status=v["status"], application_id=v["app_id"], next_billing=v["next_billing"],
                            monthly_fee=v["fee"], currency="INR", release_fee=Decimal("700"),
                            next_billing_at=v.get("renews_at"))
                for k, v in self.owned.items()]

    async def owned_one(self, e164: str) -> OwnedNumber | None:
        return next((o for o in await self.owned_numbers() if o.e164 == e164), None)

    async def purchase(self, e164: str) -> None:
        self.calls.append(("purchase", e164))
        self._maybe_fail("purchase")
        n = next((n for n in self.numbers if n.e164 == e164), None)
        if n is None or e164 in self.owned:
            raise NotInInventory("number not found in inventory")
        cost = (n.setup_fee or 0) + (n.monthly_fee or 0)
        if self.wallet_rupees < cost:
            raise Unclear("Vobiz answered HTTP 500")  # as Vobiz does: rolled back
        self.wallet_rupees -= cost
        self.owned[e164] = {"app_id": "", "status": "active", "fee": n.monthly_fee, "next_billing": None}
        exc = self.after.pop("purchase", None)
        if exc is not None:
            raise exc

    async def attach(self, e164: str, app_id: str) -> None:
        self.calls.append(("attach", e164, app_id))
        self._maybe_fail("attach")
        if e164 not in self.owned:
            raise VobizError("Vobiz says the number is not in our account")
        self.owned[e164]["app_id"] = app_id

    async def release(self, e164: str) -> dict:
        self.calls.append(("release", e164))
        self._maybe_fail("release")
        if e164 not in self.owned:
            raise VobizError("Vobiz says the number is not in our account")
        self.owned[e164]["status"] = "pending_release"
        return {"status": "pending_release", "release_fee": None}

    async def cancel_release(self, e164: str) -> None:
        self.calls.append(("cancel_release", e164))
        self._maybe_fail("cancel_release")
        if self.owned.get(e164, {}).get("status") != "pending_release":
            raise VobizError("Vobiz says the number is not pending release")
        self.owned[e164]["status"] = "active"
        self.owned[e164]["app_id"] = ""


# ---------------------------------------------------------------------- live

class _Http:
    def __init__(self, auth_id: str, auth_token: str, *, base_url: str = BASE_URL,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        if not AUTH_ID_RE.fullmatch(auth_id or ""):
            raise ValueError("a Vobiz master Auth ID starts with MA_")
        if not TOKEN_RE.fullmatch(auth_token or ""):
            raise ValueError("that does not look like a Vobiz Auth Token")
        self._auth_id = auth_id
        self._headers = {"X-Auth-ID": auth_id, "X-Auth-Token": auth_token, "Accept": "application/json"}
        self._base = f"{base_url.rstrip('/')}/Account/{auth_id}"
        self._transport = transport

    def __repr__(self) -> str:  # never the token
        return f"{type(self).__name__}({self._auth_id[:5]}…)"

    async def _request(self, method: str, path: str, *, what: str, params=None, body=None,
                       timeout: float = TIMEOUT_S) -> tuple[int, object]:
        """(status, JSON body or None). No answer at all is Unclear."""
        try:
            async with httpx.AsyncClient(timeout=timeout, transport=self._transport) as client:
                r = await client.request(method, self._base + path, params=params, json=body, headers=self._headers)
        except httpx.HTTPError as exc:
            log.warning("vobiz %s: no answer (%s)", what, type(exc).__name__)
            raise Unclear("Vobiz did not answer") from None
        try:
            payload = r.json()
        except ValueError:
            payload = None
        if r.status_code >= 400:
            log.warning("vobiz %s: HTTP %s", what, r.status_code)
        return r.status_code, payload

    @staticmethod
    def _plain_error(status: int) -> VobizError:
        if status in (401, 403):
            return VobizError("Vobiz refused the Auth ID and token (./deploy.sh vobiz-key)")
        if status == 429:
            return VobizError("Vobiz says too many requests; try again in a minute")
        if status >= 500:
            return Unclear(f"Vobiz answered HTTP {status}")
        return VobizError(f"Vobiz answered HTTP {status}")


class LiveReader(_Http):
    """Vobiz read with the master keys: GET requests only. No method here changes anything."""
    mode = "live"

    def __init__(self, auth_id: str, auth_token: str, *, clock=time.monotonic, **kw) -> None:
        super().__init__(auth_id, auth_token, **kw)
        self._clock = clock
        self._cache: dict[tuple, tuple[float, InventoryPage]] = {}

    async def _get(self, path: str, params: dict, what: str):
        status, body = await self._request("GET", path, params=params, what=what)
        if status != 200:
            raise self._plain_error(status)
        if body is None:
            raise VobizError("Vobiz answered something that is not JSON")
        return body

    async def inventory(self, *, country: str = "IN", search: str = "", page: int = 1, per_page: int = 25,
                        exclude: tuple[str, ...] = ()) -> InventoryPage:
        if (not COUNTRY_RE.fullmatch(country) or not SEARCH_RE.fullmatch(search)
                or not all(PREFIX_RE.fullmatch(x) for x in exclude)):
            raise VobizError("not a country code or digits to search for")
        page, per_page = max(1, int(page)), max(1, min(int(per_page), MAX_PER_PAGE))
        key = (country, search, page, per_page, tuple(exclude))
        hit = self._cache.get(key)
        if hit is not None and self._clock() - hit[0] < CACHE_S:
            return hit[1]
        params = {"country": country, "page": page, "per_page": per_page}
        if search:
            params["search"] = search
        if exclude:
            params["exclude"] = ",".join(exclude)
        result = parse_inventory(await self._get("/inventory/numbers", params, "inventory"),
                                 page=page, per_page=per_page, source="live")
        self._cache[key] = (self._clock(), result)
        return result

    async def find(self, e164: str) -> InventoryNumber | None:
        """The number, if it is still for sale: asked fresh, never from the cache."""
        if not E164_RE.fullmatch(e164):
            raise VobizError("not a phone number")
        body = await self._get("/inventory/numbers", {"country": "IN", "search": e164[1:], "page": 1,
                                                      "per_page": MAX_PER_PAGE}, "inventory")
        page = parse_inventory(body, page=1, per_page=MAX_PER_PAGE, source="live")
        return next((n for n in page.items if n.e164 == e164), None)

    async def wallet(self) -> Wallet:
        return parse_wallet(await self._get("/balance/INR", {}, "balance"))

    async def owned_numbers(self) -> list[OwnedNumber]:
        """Every number our account has (all pages, up to MAX_OWNED_PAGES of 100)."""
        out: list[OwnedNumber] = []
        for page in range(1, MAX_OWNED_PAGES + 1):
            body = await self._get("/numbers", {"page": page, "per_page": MAX_PER_PAGE}, "numbers")
            items = parse_owned(body)
            out += items
            total = body.get("total") if isinstance(body, dict) else None
            if not items or not isinstance(total, int) or len(out) >= total:
                break
        return out

    async def owned_one(self, e164: str) -> OwnedNumber | None:
        if not E164_RE.fullmatch(e164):
            raise VobizError("not a phone number")
        body = await self._get("/numbers", {"search": e164, "page": 1, "per_page": MAX_PER_PAGE}, "numbers")
        return next((o for o in parse_owned(body) if o.e164 == e164), None)


class LiveWriter(_Http):
    """Spends our Vobiz wallet: buys, attaches and releases numbers. Each is sent once; never retried here."""
    mode = "live"

    async def purchase(self, e164: str) -> None:
        if not E164_RE.fullmatch(e164):
            raise VobizError("not a phone number")
        status, body = await self._request("POST", "/numbers/purchase-from-inventory", what="purchase",
                                           body={"e164": e164, "currency": "INR"}, timeout=WRITE_TIMEOUT_S)
        if status == 200:
            got = body.get("number") if isinstance(body, dict) else None
            if isinstance(got, dict) and got.get("e164") not in (None, e164):
                raise Unclear("Vobiz answered with a different number")
            return
        if status == 404:
            raise NotInInventory("Vobiz says the number is no longer for sale")
        raise self._plain_error(status)

    async def attach(self, e164: str, app_id: str) -> None:
        if not E164_RE.fullmatch(e164) or not APP_ID_RE.fullmatch(app_id or ""):
            raise VobizError("not a phone number or Application ID")
        status, _ = await self._request("POST", f"/numbers/{quote(e164, safe='')}/application", what="attach",
                                        body={"application_id": app_id}, timeout=WRITE_TIMEOUT_S)
        if status == 200:
            return
        if status == 404:
            raise VobizError("Vobiz says the number is not in our account yet, or the Application is unknown")
        raise self._plain_error(status)

    async def release(self, e164: str) -> dict:
        """Standard release: pending for 24 h (cancellable), then gone. Vobiz charges a release fee."""
        if not E164_RE.fullmatch(e164):
            raise VobizError("not a phone number")
        status, body = await self._request("DELETE", f"/numbers/{quote(e164, safe='')}", what="release",
                                           timeout=WRITE_TIMEOUT_S)
        if status in (200, 204):
            body = body if isinstance(body, dict) else {}
            return {"status": str(body.get("status") or "pending_release"), "release_fee": body.get("release_fee")}
        if status == 403:
            raise VobizError("Vobiz says our account does not own this number")
        raise self._plain_error(status)

    async def cancel_release(self, e164: str) -> None:
        """Takes back a standard release within its 24 h (Vobiz refunds the release fee). The number then
        needs attaching to our Application again."""
        if not E164_RE.fullmatch(e164):
            raise VobizError("not a phone number")
        status, _ = await self._request("POST", f"/numbers/{quote(e164, safe='')}/cancel-release", what="cancel release",
                                        timeout=WRITE_TIMEOUT_S)
        if status in (200, 204):
            return
        if status in (400, 404, 409):
            raise VobizError(f"Vobiz would not cancel the release (HTTP {status}): too late, or not pending")
        raise self._plain_error(status)


# ---------------------------------------------------------------------- what the dashboard uses

@dataclass
class Vobiz:
    reader: MockVobiz | LiveReader
    writer: MockVobiz | LiveWriter
    app_id: str = ""
    production: bool = False
    # What a purchase must leave in our wallet (the floor plus the renewals due soon): live calls and
    # our other numbers' renewals draw on the same balance (dashboard/wallets.py).
    wallet_rules: WalletRules = field(default_factory=WalletRules)

    @property
    def inventory_mode(self) -> str:
        return self.reader.mode

    @property
    def writes_mode(self) -> str:
        return self.writer.mode

    @property
    def can_buy(self) -> bool:
        """Both live (with an Application to attach to), or both mock and not in production."""
        if self.reader.mode == "live" and self.writer.mode == "live":
            return bool(self.app_id)
        return self.reader.mode == "mock" and self.writer.mode == "mock" and not self.production

    async def inventory(self, **kw) -> InventoryPage:
        return await self.reader.inventory(**kw)


def make_vobiz(settings, *, transport: httpx.AsyncBaseTransport | None = None) -> Vobiz:
    mock = MockVobiz()
    keys = (settings.vobiz_auth_id, settings.vobiz_auth_token)
    reader = LiveReader(*keys, transport=transport) if settings.vobiz_inventory == "live" else mock
    writer = LiveWriter(*keys, transport=transport) if settings.vobiz_api == "live" else mock
    return Vobiz(reader=reader, writer=writer, app_id=settings.vobiz_app_id or ("mock-app" if writer is mock else ""),
                 production=settings.production, wallet_rules=rules_of(settings))
