"""A workspace for every signed-in user, made for them on their first sign-in, and renaming it.

    await ensure_workspace(db, user_id, workspace_name("Asha"))   # "Asha's workspace", them as owner
    errors = await rename_workspace(db, session, "Example Solar")

Sign-up asks nothing: a new Google user gets "<first name>'s workspace" and goes straight to
Home; a user with no name known (a phone sign-up) gets "My workspace". They rename it in
Settings. A user who already belongs to a workspace gets nothing new (one at a time per user:
db.new_workspace). Members of an existing business join by being added by its owner.
"""

from __future__ import annotations

import logging
import re
import unicodedata
import uuid

from dashboard import activity, credits
from dashboard.auth import Session
from dashboard.db import Database
from voice_agent.pricing import PricingError, load_pricing

log = logging.getLogger(__name__)

NAME_CHARS = (2, 80)
FIRST_NAME_CHARS = 40  # so "<first name>'s workspace" always fits NAME_CHARS
UNNAMED = "My workspace"


def clean(text: str) -> str:
    """One line of text as typed: no control characters, single spaces."""
    text = re.sub(r"\s+", " ", text or "")  # tabs and line breaks are spaces first
    return "".join(ch for ch in text if unicodedata.category(ch)[0] != "C").strip()


def workspace_name(first_name: str | None) -> str:
    first = clean(first_name or "")[:FIRST_NAME_CHARS].strip()
    return f"{first}'s workspace" if first else UNNAMED


def is_default_name(name: str) -> bool:
    """Whether `name` is one sign-up made up ("Asha's workspace", "My workspace"), not a
    business's: an employee may not tell callers it works for one."""
    name = " ".join((name or "").split())
    return name == UNNAMED or name.endswith(("'s workspace", "\u2019s workspace"))


def check_name(name: str) -> str | None:
    if not NAME_CHARS[0] <= len(name) <= NAME_CHARS[1]:
        return f"Enter a name of {NAME_CHARS[0]} to {NAME_CHARS[1]} characters."
    return None


async def ensure_workspace(db: Database, user_id: uuid.UUID, name: str) -> uuid.UUID | None:
    """Makes `name`, with the user as its owner, unless they already belong to a workspace.
    Returns the new workspace's id, or None if nothing was made."""
    name = clean(name)
    if check_name(name):
        name = UNNAMED
    async with db.new_workspace(user_id) as q:
        # The user's own memberships are readable (members_read); the new workspace has none yet.
        member = await q.one("SELECT workspace_id FROM memberships WHERE user_id = %(user)s "
                             "AND workspace_id <> %(ws)s LIMIT 1", user=user_id)
        if member is not None:
            return None
        await q.execute("INSERT INTO workspaces (id, name) VALUES (%(ws)s, %(name)s)", name=name)
        await q.execute("INSERT INTO memberships (workspace_id, user_id, role) VALUES (%(ws)s, %(user)s, 'owner')",
                        user=user_id)
        # Its free credit, if pricing.json gives one (trial_credit_paise; 0 by default).
        try:
            prices = load_pricing()
        except (PricingError, OSError, ValueError) as exc:
            log.error("new workspace: no trial credit, pricing.json is unusable: %s", exc)
            prices = None
        await credits.start_trial(q, prices)
        return q.workspace_id


async def rename_workspace(db: Database, session: Session, name: str, ip: str | None = None) -> str | None:
    """Renames the session's workspace; owners only; logged. Returns an error to show, or None."""
    if not session.can("owner"):
        return "Only the workspace's owner can rename it."
    name = clean(name)
    if error := check_name(name):
        return error
    async with db.workspace(session.workspace_id, session.user_id) as q:
        before = await q.one("SELECT name FROM workspaces WHERE id = %(ws)s FOR UPDATE")
        if before and before["name"] != name:
            await q.execute("UPDATE workspaces SET name = %(name)s WHERE id = %(ws)s", name=name)
            await activity.add(q, session, "workspace.renamed", before=before["name"], after=name, ip=ip)
    return None
