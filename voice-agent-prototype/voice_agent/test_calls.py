"""Browser test calls (hire flow v2, part 7c): the owner talks to an employee's draft from the
dashboard, through this agent, before it goes live or before its changes are published.

The dashboard (dashboard/test_calls.py) freezes the draft like a version into test_calls and
gives the page a one-use token that lasts a minute. The page opens the agent's /test-call/ws
with it (exotel_app.py), behind Caddy on the dashboard's own address. Here:

    call = await claim(url, token)        # None: unknown, used or expired; the socket is refused
    router = TestRouter(router, call)     # what LoopbackCall asks for its employee
    ...the call runs, as on a phone line (telephony.BrowserTelephony)...
    await finish(url, call, seconds, reason, transcript_of(bus.calls[...]))

A campaign practice call (Phase 10b) is a test call that carries the campaign's script and a
sample contact (test_calls.campaign): the agent opens and notes it as it will the campaign's calls
(voice_agent/outbound.py, purpose 'campaign'), with the same END_CALL ending.

A test call is not a call: no record in calls or leads, no recording, no credit, no calendar,
no caller memory. It ends after its max_seconds (3 minutes, or what the workspace has left of
its 10 a day), as a phone call ends after MAX_CALL_MINUTES.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from dataclasses import dataclass, replace
from urllib.parse import urlsplit

from voice_agent import agent_db, campaign_script
from voice_agent.outbound import Outbound
from voice_agent.call_records import Route
from voice_agent.routing import Picked, Router

log = logging.getLogger(__name__)
PATH = "/test-call/ws"  # Caddy: app.callvilo.tech handle /test-call/* -> the agent
TIMEOUT_S = 3.0
TOKEN_CHARS = (32, 128)  # a token's length: anything else is refused unread
MAX_TURNS = 60


@dataclass(frozen=True)
class TestCall:
    id: str
    workspace_id: object
    employee_id: object
    max_seconds: int
    version: dict  # as employee_versions has it: settings, system_prompt, fact_ids, greeting_clip, n
    facts: list[dict]
    placed: Outbound | None = None  # a campaign practice call: its script and sample contact

    @property
    def short(self) -> str:
        return str(self.id)[:8]


def token_hash(token: str) -> bytes:
    return hashlib.sha256(token.encode()).digest()


async def claim(url: str, token: str) -> TestCall | None:
    """The token's test call, claimed so it cannot be used again; None if there is none."""
    if not (TOKEN_CHARS[0] <= len(token) <= TOKEN_CHARS[1]) or not token.isascii():
        return None

    async def look() -> TestCall | None:
        conn = await agent_db.connect(url, TIMEOUT_S)
        try:
            async with conn.transaction():
                row = await (await conn.execute("SELECT * FROM test_call_claim(%s)", (token_hash(token),))).fetchone()
            if row is None:
                return None
            async with conn.transaction():
                await agent_db.enter_workspace(conn, row["workspace_id"])
                facts = await (await conn.execute(
                    "SELECT f.* FROM unnest(%s::uuid[]) WITH ORDINALITY AS v(id, n) JOIN facts f ON f.id = v.id "
                    "WHERE f.enabled ORDER BY v.n", (row["fact_ids"] or [],))).fetchall()
        finally:
            await conn.close()
        version = {"id": None, "n": 0, "settings": row["settings"], "system_prompt": row["system_prompt"],
                   "fact_ids": row["fact_ids"], "greeting_clip": row["greeting_clip"]}
        return TestCall(str(row["id"]), row["workspace_id"], row["employee_id"], row["max_seconds"], version, facts,
                        practice(row))

    return await asyncio.wait_for(look(), TIMEOUT_S)


def practice(row: dict) -> Outbound | None:
    """A campaign practice call's script and sample contact, as a campaign call; None for an ordinary
    test call, or one whose campaign part can't be read (it runs as an ordinary test call)."""
    data = row.get("campaign")
    if not isinstance(data, dict) or not isinstance(data.get("script"), dict):
        return None
    kind = data.get("kind") if data.get("kind") in campaign_script.PLAYBOOKS else "sales"
    try:
        script = campaign_script.from_json(data["script"], kind)
        who = data.get("contact") if isinstance(data.get("contact"), dict) else {}
        fields = who.get("fields") if isinstance(who.get("fields"), dict) else {}
        contact = campaign_script.Contact(name=campaign_script.spoken_name(who.get("name")),
                                          related_on=str(who.get("related_on") or "")[:40],
                                          fields={str(k)[:40]: str(v)[:120] for k, v in list(fields.items())[:15]})
    except Exception as exc:  # noqa: BLE001 - a bad script must not stop the call
        log.warning("test call %s: its campaign script was not read (%s)", str(row.get("id"))[:8], type(exc).__name__)
        return None
    return Outbound(id="", workspace_id=row["workspace_id"], employee_id=row["employee_id"], to_number="",
                    purpose="campaign", consent_at=None, name=contact.name, language=script.language,
                    script=script, contact=contact)


class TestRouter:
    """Stands in for the Router on a test call: the frozen draft answers, whatever is dialled,
    built exactly as a published version is (routing.Router._build: its clips, its voice). If it
    cannot be built, the call is closed (the closed line, then it ends), as on a phone call, and the
    log says why."""

    credits = False  # never charged
    booking = False  # never offers or books the owner's real free times

    def __init__(self, router: Router, call: TestCall) -> None:
        self.router = router
        self.call = call
        self.picked: Picked | None = None

    async def pick(self, dialled: str) -> Picked:
        route = Route(self.call.workspace_id, None, self.call.employee_id, None)
        picked = await asyncio.to_thread(self.router._build, self.call.version, self.call.facts, route)
        if picked.from_database:
            # how stays "database": LoopbackCall.pick_employee takes the employee only from one.
            picked = replace(picked, employee=replace(picked.employee, id=f"test:{self.call.short}"))
        log.info("test call %s: %s answers (%s)", self.call.short, picked.employee.id, picked.how)
        self.picked = picked
        return picked

    async def past(self, route, caller: str):
        return None  # a test caller has no history


def turns_of(call: dict | None) -> list[dict]:
    """What was said, from the ops view of the call: [{"caller": ..., "agent": ...}, ...]."""
    out = []
    for turn in (call or {}).get("turns", [])[:MAX_TURNS]:
        caller, agent = str(turn.get("transcript") or "").strip(), str(turn.get("reply") or "").strip()
        if caller or agent:
            out.append({"caller": caller[:1000], "agent": agent[:2000]})
    return out


def transcript_of(call: dict | None) -> dict:
    """What test_calls.transcript keeps: the turns, and the details the employee noted."""
    noted = [{"label": str(d.get("label") or d.get("key") or "")[:80], "value": str(d["value"])[:300]}
             for d in (call or {}).get("details") or [] if d.get("value") not in (None, "")]
    return {"turns": turns_of(call), "noted": noted[:30]}


def origin_allowed(origin: str, host: str, extra: str = "") -> bool:
    """The page that opened the socket: the agent's own address (Caddy serves the dashboard and
    /test-call/ on one name), or one listed in TEST_CALL_ORIGINS (comma separated, for local runs).
    The token is what lets a call in; this only keeps other sites' pages from using one."""
    if not origin or origin == "null":
        return False
    allowed = {o.strip().rstrip("/") for o in extra.split(",") if o.strip()}
    return origin.rstrip("/") in allowed or urlsplit(origin).netloc == host


async def forward_turns(call_id: str, send, bus) -> None:
    """The transcript to the page as it changes: {"event": "turns", "turns": [...]}."""
    queue: asyncio.Queue[str] = asyncio.Queue(maxsize=200)
    bus._subscribers.add(queue)
    last = None
    try:
        while True:
            message = json.loads(await queue.get())
            call = message.get("call") or {}
            if call.get("id") != call_id:
                continue
            turns = turns_of(call)
            if turns != last:
                last = turns
                await send(json.dumps({"event": "turns", "turns": turns}, ensure_ascii=False))
    finally:
        bus._subscribers.discard(queue)


async def finish(url: str, call: TestCall, seconds: float, reason: str, said: dict) -> bool:
    """The test call's end, written once. False if Postgres could not be reached in time."""
    async def write() -> bool:
        conn = await agent_db.connect(url, TIMEOUT_S)
        try:
            async with conn.transaction():
                row = await (await conn.execute("SELECT test_call_end(%s, %s, %s, %s::jsonb) AS done",
                                                (call.id, int(round(seconds)), reason[:200],
                                                 json.dumps(said, ensure_ascii=False)))).fetchone()
            return bool(row and row["done"])
        finally:
            await conn.close()

    try:
        return await asyncio.wait_for(write(), TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 - the call is over either way
        log.warning("test call %s: its end could not be written (%s)", call.short, type(exc).__name__)
        return False
