"""Onboarding: a signed-in user with no workspace names their business and its city; that
makes the workspace, with them as its owner.

    result = await create_workspace(db, user_id, "Example Solar", "Sampletown")

Only for a user who belongs to no workspace: a second submit, or a member of one, makes
nothing (one at a time per user: db.new_workspace). Members of an existing business join by
being added by its owner, not here.
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from dataclasses import dataclass

from dashboard.db import Database

NAME_CHARS = (2, 80)
CITY_CHARS = (2, 60)


@dataclass
class Created:
    workspace_id: uuid.UUID | None
    errors: dict[str, str]


def clean(text: str) -> str:
    """One line of text as typed: no control characters, single spaces."""
    text = re.sub(r"\s+", " ", text or "")  # tabs and line breaks are spaces first
    return "".join(ch for ch in text if unicodedata.category(ch)[0] != "C").strip()


def check(name: str, city: str) -> dict[str, str]:
    errors = {}
    if not NAME_CHARS[0] <= len(name) <= NAME_CHARS[1]:
        errors["name"] = f"Enter your business's name ({NAME_CHARS[0]} to {NAME_CHARS[1]} characters)."
    if not CITY_CHARS[0] <= len(city) <= CITY_CHARS[1]:
        errors["city"] = f"Enter the city your business is in ({CITY_CHARS[0]} to {CITY_CHARS[1]} characters)."
    return errors


async def create_workspace(db: Database, user_id: uuid.UUID, name: str, city: str) -> Created:
    name, city = clean(name), clean(city)
    errors = check(name, city)
    if errors:
        return Created(None, errors)
    async with db.new_workspace(user_id) as q:
        # The user's own memberships are readable (members_read); the new workspace has none yet.
        member = await q.one("SELECT workspace_id FROM memberships WHERE user_id = %(user)s "
                             "AND workspace_id <> %(ws)s LIMIT 1", user=user_id)
        if member is not None:
            return Created(None, {})  # already in a business: nothing to make
        await q.execute("INSERT INTO workspaces (id, name, city) VALUES (%(ws)s, %(name)s, %(city)s)",
                        name=name, city=city)
        await q.execute("INSERT INTO memberships (workspace_id, user_id, role) VALUES (%(ws)s, %(user)s, 'owner')",
                        user=user_id)
        return Created(q.workspace_id, {})
