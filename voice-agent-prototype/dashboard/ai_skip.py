"""Numbers the AI doesn't answer (22 Dec 2026; migrations/0047): one list per workspace, on Settings.

    rows = await listed(db, session, tz)
    added, error = await add(db, session, "98480 12345\\n+91 90000 11111", "Family", ip)
    await remove(db, session, "+919848012345", ip)
    await skips(q, "+919848012345")        # in a workspace transaction: is this number on the list?

Everyone not on the list is answered as before, a new number included. A WhatsApp chat with a listed
number gets no AI reply and is left for the team (dashboard/whatsapp_brain.py); a call from one is refused
before it is answered, so the caller hears busy (voice_agent/skip_list.py). Only the owner or a manager
changes the list; each change is in the activity log, with the number masked.
"""

from __future__ import annotations

import re
from zoneinfo import ZoneInfo

from dashboard import activity
from dashboard.auth import Session
from dashboard.db import Database
from dashboard.leads import mask
from dashboard.phones import normalize_phone

MAX_NUMBERS = 1000  # on one workspace's list
MAX_AT_ONCE = 200  # in one paste
NOTE_CHARS = 60
SPLIT = re.compile(r"[\n,;]+")


def can_edit(session: Session) -> bool:
    return session.can("owner", "manager")


def parse(text: str) -> tuple[list[str], list[str]]:
    """(the numbers, each once, as +91 and ten digits; what wasn't a number) from pasted text: one number a
    line, or numbers separated by commas or semicolons."""
    numbers, bad = [], []
    for part in SPLIT.split(text or ""):
        part = part.strip()
        if not part:
            continue
        number = normalize_phone(part)
        if number is None:
            bad.append(part[:30])
        elif number not in numbers:
            numbers.append(number)
    return numbers, bad


async def skips(q, number: str) -> bool:
    """Whether `number` is on the list of the workspace `q` is in."""
    if not number:
        return False
    row = await q.one("SELECT 1 AS yes FROM ai_skip_numbers WHERE workspace_id = %(ws)s AND number = %(n)s", n=number)
    return row is not None


async def listed(db: Database, session: Session, tz: ZoneInfo) -> list[dict]:
    """The list, newest first, numbers masked for the page (the owner knows them by the note)."""
    async with db.workspace(session.workspace_id, session.user_id) as q:
        rows = await q.all("SELECT number, note, added_at FROM ai_skip_numbers WHERE workspace_id = %(ws)s"
                           " ORDER BY added_at DESC, number")
    for row in rows:
        row["shown"] = mask(row["number"])
        row["added_text"] = row["added_at"].astimezone(tz).strftime("%d %b %Y").lstrip("0")
    return rows


async def add(db: Database, session: Session, text: str, note: str, ip: str | None) -> tuple[int, str]:
    """Adds the numbers in `text` (parse) with one note for them all; (how many were new, "" or why
    nothing was added)."""
    if not can_edit(session):
        return 0, "Only the workspace's owner or a manager can change this list."
    numbers, bad = parse(text)
    if bad:
        shown = ", ".join(f"“{b}”" for b in bad[:3]) + (" and more" if len(bad) > 3 else "")
        return 0, f"{shown} {'is' if len(bad) == 1 else 'are'}n't a 10-digit mobile number. Nothing was added."
    if not numbers:
        return 0, "Type at least one mobile number."
    if len(numbers) > MAX_AT_ONCE:
        return 0, f"Add at most {MAX_AT_ONCE} numbers at a time."
    note = " ".join((note or "").split())[:NOTE_CHARS]
    async with db.workspace(session.workspace_id, session.user_id) as q:
        have = (await q.one("SELECT count(*) AS n FROM ai_skip_numbers WHERE workspace_id = %(ws)s"))["n"]
        if have + len(numbers) > MAX_NUMBERS:
            return 0, f"The list holds at most {MAX_NUMBERS} numbers; it has {have}."
        added = 0
        for number in numbers:
            added += await q.execute(
                "INSERT INTO ai_skip_numbers (workspace_id, number, note, added_by)"
                " VALUES (%(ws)s, %(n)s, %(note)s, %(user)s) ON CONFLICT DO NOTHING",
                n=number, note=note, user=session.user_id)
        if added:
            target = mask(numbers[0]) if added == 1 else f"{added} numbers"
            await activity.add(q, session, "ai_skip.added", target=target, ip=ip)
    return added, ""


async def remove(db: Database, session: Session, number: str, ip: str | None) -> bool:
    """Takes a number off the list: the AI answers it again."""
    if not can_edit(session):
        return False
    async with db.workspace(session.workspace_id, session.user_id) as q:
        gone = await q.execute("DELETE FROM ai_skip_numbers WHERE workspace_id = %(ws)s AND number = %(n)s",
                               n=number)
        if gone:
            await activity.add(q, session, "ai_skip.removed", target=mask(number), ip=ip)
    return bool(gone)

