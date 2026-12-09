"""Paid requests, counted per workspace per day (India time), and logged (usage_log, migration 0006).

    meter = Meter(db, session, limit=50, unpaid_limit=15)
    await meter.check()                     # LimitReached when today's requests reach the limit
    ... the request ...
    await meter.record("facts", model="qwen38-27b", input_tokens=812, output_tokens=240)
    await meter.left()                      # what the hire screens show: "N AI actions left today"

Every request the assistant makes (dashboard/assistant.py) and every greeting recording
(dashboard/clips.py) goes through one, so one workspace cannot spend without bound. A workspace
that has never topped up its credits may make ASSISTANT_DAILY_LIMIT_UNPAID (15 if unset) a day;
from its first top-up (a 'topup' row in credit_ledger), ASSISTANT_DAILY_LIMIT (50 if unset).
Only requests that worked count (usage_log.ok): one that failed or that the provider refused
(Sarvam out of credit, a reply with no answer in it, a recording that couldn't be saved) is
logged with ok = false and gives the action back, so the owner doesn't pay for our failures.
Calls' own usage rows (kind call_*, with a call_id: what a call used, for its cost, migration
0007) are in the same table and are never counted: a busy phone line does not use up the
owner's AI actions.
The stand-ins (ASSISTANT=fake, GREETING_CLIPS=fake) count too, so a laptop behaves as production
would. Two requests at the same moment may both pass the check; the limit can be passed by one
or two, not more.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from dashboard.auth import Session
from dashboard.db import Database

log = logging.getLogger(__name__)

KINDS = ("facts", "draft", "rewrite", "greeting")
DAY_TZ = "Asia/Kolkata"


class LimitReached(RuntimeError):
    def __init__(self, limit: int, paid_limit: int | None = None) -> None:
        message = f"This workspace has used today's {limit} AI actions. They start again at midnight."
        if paid_limit is not None and paid_limit > limit:  # before the workspace's first top-up
            message += f" After your first credit top-up, it's {paid_limit} a day."
        super().__init__(message)
        self.limit = limit


@dataclass
class Meter:
    db: Database
    session: Session
    limit: int  # a day, from the workspace's first credit top-up
    unpaid_limit: int | None = None  # a day before it; None: `limit` either way

    async def today(self) -> tuple[int, int, bool]:
        """(requests that worked today, today's limit, whether the workspace has topped up)."""
        async with self.db.workspace(self.session.workspace_id, self.session.user_id) as q:
            row = await q.one("SELECT (SELECT count(*) FROM usage_log WHERE workspace_id = %(ws)s AND ok"
                              "  AND call_id IS NULL"
                              "  AND at >= date_trunc('day', now() AT TIME ZONE %(tz)s) AT TIME ZONE %(tz)s) AS n,"
                              " EXISTS (SELECT 1 FROM credit_ledger WHERE workspace_id = %(ws)s"
                              "  AND kind = 'topup' AND amount_paise > 0) AS paid", tz=DAY_TZ)
        paid = row["paid"]
        return row["n"], self.limit if paid or self.unpaid_limit is None else self.unpaid_limit, paid

    async def used_today(self) -> int:
        return (await self.today())[0]

    async def left(self) -> int:
        used, limit, _ = await self.today()
        return max(0, limit - used)

    async def allowed(self) -> bool:
        return await self.left() > 0

    async def check(self) -> None:
        used, limit, paid = await self.today()
        if used >= limit:
            log.info("usage: workspace %s reached its daily limit (%d, %s)", self.session.workspace_id, limit,
                     "topped up" if paid else "not topped up yet")
            raise LimitReached(limit, None if paid else self.limit)

    async def record(self, kind: str, *, model: str = "", input_tokens: int = 0, output_tokens: int = 0,
                     characters: int = 0, ok: bool = True) -> None:
        async with self.db.workspace(self.session.workspace_id, self.session.user_id) as q:
            await q.execute("INSERT INTO usage_log (workspace_id, user_id, kind, model, input_tokens, output_tokens,"
                            " characters, ok) VALUES (%(ws)s, %(user)s, %(kind)s, %(model)s, %(i)s, %(o)s, %(c)s, %(ok)s)",
                            user=self.session.user_id, kind=kind, model=model[:60], i=input_tokens, o=output_tokens,
                            c=characters, ok=ok)
        log.info("usage: %s %s in=%d out=%d chars=%d %s (workspace %s)", kind, model or "-", input_tokens,
                 output_tokens, characters, "ok" if ok else "failed", self.session.workspace_id)
