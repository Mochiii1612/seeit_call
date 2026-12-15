"""Our Cartesia credits, read from Cartesia: GET https://api.cartesia.ai/balance with an admin API key
(CARTESIA_ADMIN_API_KEY, in the server's dashboard.env only: ./deploy.sh cartesia-admin-key).

    reader = cartesia_api.reader_of(settings)        # None without a key
    b = await reader.balance()                       # Balance(credits=1250000, as_of=datetime(...))

The answer (docs.cartesia.ai/api-reference/usage/balance, Cartesia-Version 2026-08-14) is
{"remaining_credits": int, "remaining_agent_cents": int, "as_of": "2026-11-09T18:00:00.000Z"}. Only the
model credits matter here (the voice our employees speak with); the voice-agent balance is Cartesia's
own agents, which we don't use. The wallet check (dashboard/wallets.py) uses the credits read now, and
falls back to the figure entered by hand (./deploy.sh provider-balance cartesia) when the read fails;
the plan's renewal date still comes from that entry, since Cartesia's answer has none.

    python -m dashboard.cartesia_api     # with the dashboard's settings: reads it once and prints it

Tests use httpx.MockTransport (no network): test_wallets.py.
"""

from __future__ import annotations

import asyncio
import re
import sys
from dataclasses import dataclass
from datetime import datetime

import httpx

URL = "https://api.cartesia.ai/balance"
VERSION = "2026-08-14"  # the only Cartesia-Version the endpoint takes
KEY_RE = re.compile(r"sk_car_admin_[A-Za-z0-9_.~+/=-]{8,200}")
TIMEOUT_S = 10.0


class CartesiaError(Exception):
    """Cartesia could not be read, or its answer was not what its docs say."""


@dataclass(frozen=True)
class Balance:
    credits: int
    as_of: datetime


class CartesiaReader:
    def __init__(self, key: str, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.key = key
        self.transport = transport

    async def balance(self) -> Balance:
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=self.transport) as client:
                r = await client.get(URL, headers={"Authorization": f"Bearer {self.key}", "Cartesia-Version": VERSION})
        except httpx.HTTPError as exc:
            raise CartesiaError(f"no answer ({type(exc).__name__})") from None
        if r.status_code in (401, 403):
            raise CartesiaError(f"the admin key was refused (HTTP {r.status_code})")
        if r.status_code != 200:
            raise CartesiaError(f"HTTP {r.status_code}")
        try:
            data = r.json()
            credits = data["remaining_credits"]
            as_of = datetime.fromisoformat(str(data["as_of"]).replace("Z", "+00:00"))
        except (ValueError, KeyError, TypeError):
            raise CartesiaError("an answer without remaining_credits and as_of") from None
        if not isinstance(credits, int) or isinstance(credits, bool) or as_of.tzinfo is None:
            raise CartesiaError("an answer without remaining_credits and as_of")
        return Balance(credits=credits, as_of=as_of)


def reader_of(settings) -> CartesiaReader | None:
    """A reader when the dashboard has the admin key; None otherwise (the entered figure is used)."""
    key = getattr(settings, "cartesia_admin_key", "")
    return CartesiaReader(key) if key else None


def main() -> int:
    from dashboard.config import ConfigError, load_dashboard_settings
    try:
        reader = reader_of(load_dashboard_settings())
    except ConfigError as exc:
        print(f"  the dashboard's settings are not usable: {exc}")
        return 1
    if reader is None:
        print("  no CARTESIA_ADMIN_API_KEY (./deploy.sh cartesia-admin-key)")
        return 1
    try:
        b = asyncio.run(reader.balance())
    except CartesiaError as exc:
        print(f"  Cartesia could not be read: {exc}")
        return 1
    print(f"  Cartesia: {b.credits:,} credits left (as of {b.as_of:%d %b %Y %H:%M} UTC)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
