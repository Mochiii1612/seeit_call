"""Paid requests, counted per workspace per day (India time), and logged (usage_log, migration 0006).

    meter = Meter(db, session, limit=50)
    if not await meter.allowed():          # today's requests < the limit?
        raise LimitReached(meter.limit)
    ... the request ...
    await meter.record("facts", model="qwen38-27b", input_tokens=812, output_tokens=240)

Every request the assistant makes (dashboard/assistant.py) and every greeting recording
(dashboard/clips.py) goes through one, so one workspace cannot spend without bound: the limit
is ASSISTANT_DAILY_LIMIT (50 a day if unset). The stand-ins (ASSISTANT=fake, GREETING_CLIPS=fake)
count too, so a laptop behaves as production would. Two requests at the same moment may both
pass the check; the limit can be passed by one or two, not more.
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
    def __init__(self, limit: int) -> None:
        super().__init__(f"This workspace has used today's {limit} assistant requests. They start again at midnight.")
        self.limit = limit


@dataclass
class Meter:
    db: Database
    session: Session
    limit: int

    async def used_today(self) -> int:
        async with self.db.workspace(self.session.workspace_id, self.session.user_id) as q:
            row = await q.one("SELECT count(*) AS n FROM usage_log WHERE workspace_id = %(ws)s"
                              " AND at >= date_trunc('day', now() AT TIME ZONE %(tz)s) AT TIME ZONE %(tz)s",
                              tz=DAY_TZ)
        return row["n"]

    async def allowed(self) -> bool:
        return await self.used_today() < self.limit

    async def check(self) -> None:
        if not await self.allowed():
            log.info("usage: workspace %s reached its daily limit (%d)", self.session.workspace_id, self.limit)
            raise LimitReached(self.limit)

    async def record(self, kind: str, *, model: str = "", input_tokens: int = 0, output_tokens: int = 0,
                     characters: int = 0, ok: bool = True) -> None:
        async with self.db.workspace(self.session.workspace_id, self.session.user_id) as q:
            await q.execute("INSERT INTO usage_log (workspace_id, user_id, kind, model, input_tokens, output_tokens,"
                            " characters, ok) VALUES (%(ws)s, %(user)s, %(kind)s, %(model)s, %(i)s, %(o)s, %(c)s, %(ok)s)",
                            user=self.session.user_id, kind=kind, model=model[:60], i=input_tokens, o=output_tokens,
                            c=characters, ok=ok)
        log.info("usage: %s %s in=%d out=%d chars=%d %s (workspace %s)", kind, model or "-", input_tokens,
                 output_tokens, characters, "ok" if ok else "failed", self.session.workspace_id)
