"""Number rent, taken from a workspace's credits once a day (CREDITS=1, voice_agent/agent_db.py).

    await charge_rent(url)                 # every active number whose rent date has come
    await rent_forever(url)                # in the agent's lifespan: now, then once a day

charge_number_rent() (migrations/0012) does the work in Postgres, as one transaction: a month
of rent (pricing.json number_rent_per_month_paise, or the number's own monthly_rent_paise) is
taken on the number's rent date when the balance covers it, one number_rent row per month, so a
retry charges nothing twice. When it does not, the number is marked rent due and keeps
answering: nothing is released. A number with no rent date (every number from before 0012,
until one is set) is not charged.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime
from zoneinfo import ZoneInfo

from voice_agent import agent_db, task_observe
from voice_agent.pricing import load_pricing

log = logging.getLogger(__name__)
INDIA = ZoneInfo("Asia/Kolkata")
RENT_EVERY_S = 24 * 3600


def today_in_india(now: datetime | None = None):
    return (now or datetime.now(INDIA)).astimezone(INDIA).date()


async def charge_rent(url: str, today=None) -> dict:
    """Runs charge_number_rent() for today (India time): {"months_charged", "numbers_due"}."""
    rent = load_pricing().number_rent
    conn = await agent_db.connect(url)
    try:
        row = await (await conn.execute("SELECT * FROM charge_number_rent(%s, %s)",
                                        (today or today_in_india(), rent))).fetchone()
        await conn.commit()
        return dict(row)
    finally:
        await conn.close()


async def rent_forever(url: str, every_s: float = RENT_EVERY_S) -> None:
    """Charges rent now, then once every `every_s`. Failures are logged and retried next time."""
    while True:
        try:
            async with task_observe.watch("worker.agent_number_rent") as w:  # TASK_OBSERVE: notes the pass, changes nothing
                done = await asyncio.wait_for(charge_rent(url), 60)
                w.add(done["months_charged"])
                level = logging.WARNING if done["numbers_due"] else logging.INFO
                log.log(level, "rent: %d month(s) charged from credits, %d number(s) with rent due",
                        done["months_charged"], done["numbers_due"])
        except Exception as exc:  # noqa: BLE001
            log.warning("rent: not charged this time: %s: %s", type(exc).__name__, str(exc)[:200])
        await asyncio.sleep(every_s)
