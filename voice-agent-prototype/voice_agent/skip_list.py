"""Calls the AI doesn't answer (22 Dec 2026): a caller on the business's list (Settings > "Numbers the AI
doesn't answer", dashboard/ai_skip.py, migrations/0047) is refused before the call is answered.

    skips = SkipList(url)
    if await skips.skips(dialled="+918064265528", caller="919848012345"):
        return vobiz.busy_xml()     # the caller hears busy; Vobiz bills nothing for an unanswered call

The dialled number's list comes from Postgres (ai_skip_list(), as callvilo_agent) and is kept CACHE_S, so
a number added on the dashboard is refused from the next call after that, within CACHE_S. Whatever goes
wrong (Postgres slow, down, refusing), the call is answered as before: a missed refusal is better than a
lost customer. The look-up waits TIMEOUT_S at most, and a failure is remembered FAILED_CACHE_S, so calls
don't each wait while Postgres is down.
"""

from __future__ import annotations

import asyncio
import logging
import time

from voice_agent import agent_db

log = logging.getLogger(__name__)
CACHE_S = 30.0
FAILED_CACHE_S = 15.0
TIMEOUT_S = 0.8


class SkipList:
    def __init__(self, url: str, *, clock=time.monotonic, fetch=None) -> None:
        self.url = url
        self.clock = clock
        self.fetch = fetch or self._fetch  # tests give their own
        self._cache: dict[str, tuple[float, frozenset[str]]] = {}

    async def _fetch(self, dialled: str) -> frozenset[str]:
        conn = await agent_db.connect(self.url, timeout_s=TIMEOUT_S)
        try:
            cur = await conn.execute("SELECT * FROM ai_skip_list(%s) AS number", (dialled,))
            rows = await cur.fetchall()
            await conn.commit()
        finally:
            await conn.close()
        return frozenset(r["number"] for r in rows)

    async def numbers(self, dialled: str) -> frozenset[str]:
        """The dialled number's list; empty when it can't be had in time."""
        now = self.clock()
        cached = self._cache.get(dialled)
        if cached is not None and cached[0] > now:
            return cached[1]
        try:
            found = await asyncio.wait_for(self.fetch(dialled), TIMEOUT_S)
            self._cache[dialled] = (now + CACHE_S, found)
        except Exception as exc:  # noqa: BLE001 - the call is answered as before
            log.warning("skip list: not read for %s (%s: %s); the AI answers", dialled, type(exc).__name__, exc)
            found = cached[1] if cached is not None else frozenset()
            self._cache[dialled] = (now + FAILED_CACHE_S, found)
        return found

    async def skips(self, dialled: str, caller: str) -> bool:
        """Whether the call from `caller` to `dialled` is on the business's list."""
        dialled, caller = agent_db.e164(dialled), agent_db.e164(caller)
        if not dialled or not caller:
            return False
        return caller in await self.numbers(dialled)


def masked(number: str) -> str:
    """For the log: all but the last 3 digits hidden."""
    digits = "".join(c for c in number or "" if c.isdigit())
    return f"…{digits[-3:]}" if len(digits) > 3 else "?"
