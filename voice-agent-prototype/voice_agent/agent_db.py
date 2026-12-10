"""The phone agent's Postgres settings, and what its two Postgres features share.

Both features are off unless switched on, and the agent answers exactly as before without them:

    CALLS_TO_PG=1       after each call, write it to Postgres (voice_agent/call_records.py): the
                        call, its transcript, the lead and unanswered questions, for the
                        customer dashboard. Also asks the post-call request for a summary and an
                        outcome, and deletes call data and recordings after 90 days.
    ROUTING=db          pick who answers by the dialled number (voice_agent/routing.py), falling
                        back to EMPLOYEE when Postgres is slow, down, or has no live employee for it.
    CREDITS=1           charge calls to the workspace's credits (voice_agent/pricing.py): a call its
                        own employee answered gets a call_charge row with its record; a workspace
                        with no credit left has its callers hear the busy line, and their numbers
                        go to Leads as "Missed – no credit"; number rent is taken once a day.
                        Needs CALLS_TO_PG=1 and ROUTING=db. Off: calls are not charged and every
                        call is answered, as before.
    AGENT_DATABASE_URL  the callvilo_agent role's connection. On the server it is in
                        /opt/trana/data/agent-db.env (root:trana 640), written by
                        deploy/dashboard_setup.sh, never by ./deploy.sh env.

A flag set without AGENT_DATABASE_URL is reported at start-up and treated as off: a setting
must never stop the agent answering.
"""

from __future__ import annotations

import logging
import os
import re
from dataclasses import dataclass, field

import psycopg
from psycopg.rows import dict_row

log = logging.getLogger(__name__)
CONNECT_TIMEOUT_S = 3


@dataclass(frozen=True)
class AgentDbSettings:
    url: str = field(default="", repr=False)  # holds a password
    calls_to_pg: bool = False
    routing: bool = False
    credits: bool = False


def load_agent_db_settings(environ: dict[str, str] | None = None) -> AgentDbSettings:
    e = os.environ if environ is None else environ
    url = (e.get("AGENT_DATABASE_URL") or "").strip()
    calls = (e.get("CALLS_TO_PG") or "").strip() == "1"
    routing = (e.get("ROUTING") or "").strip().lower() == "db"
    credits = (e.get("CREDITS") or "").strip() == "1"
    if (calls or routing or credits) and not url:
        log.error("CALLS_TO_PG/ROUTING/CREDITS are set but AGENT_DATABASE_URL is not: all stay off")
        return AgentDbSettings()
    if credits and not (calls and routing):
        log.error("CREDITS=1 needs CALLS_TO_PG=1 and ROUTING=db: calls are not charged")
        credits = False
    return AgentDbSettings(url=url, calls_to_pg=calls, routing=routing, credits=credits)


async def connect(url: str, timeout_s: float = CONNECT_TIMEOUT_S) -> psycopg.AsyncConnection:
    return await psycopg.AsyncConnection.connect(url, connect_timeout=max(1, int(timeout_s)),
                                                 row_factory=dict_row, autocommit=False)


async def enter_workspace(conn: psycopg.AsyncConnection, workspace_id) -> None:
    """Row-level security admits this transaction to one workspace (migrations/0001)."""
    await conn.execute("SELECT set_config('app.workspace_id', %s, true)", (str(workspace_id),))


def e164(number: str) -> str:
    """A dialled or calling number as +<country><number>, the way phone_numbers.e164 holds it;
    "" if it is not a number. Indian numbers come in many shapes (918000000000, 08000000000,
    8000000000, +91 80000 00000); a number with another country code keeps it."""
    raw = (number or "").strip()
    digits = re.sub(r"\D", "", raw)
    if not digits:
        return ""
    if raw.startswith("+") or raw.startswith("00"):
        digits = digits[2:] if raw.startswith("00") else digits
        return f"+{digits}" if 8 <= len(digits) <= 15 else ""
    if len(digits) == 10 and digits[0] != "0":
        return f"+91{digits}"
    if len(digits) == 11 and digits[0] == "0":
        return f"+91{digits[1:]}"
    if len(digits) == 12 and digits.startswith("91"):
        return f"+{digits}"
    return f"+{digits}" if 8 <= len(digits) <= 15 else ""
