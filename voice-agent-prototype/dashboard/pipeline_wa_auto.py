"""WhatsApp after a call, by its outcome, and what became of the messages (29 Dec 2026, the Live Campaign Monitor's
phase 3).

The rules: after a call is sorted (pipeline.sort_call), the AI's WhatsApp to-dos it planned (the course details,
the course list, the brochure, the resume request) go only if the owner hasn't switched WhatsApp off for the
call's outcome (pipeline_outcomes). The switches are in workspaces.pipeline_rules as "wa_<outcome>": false, next to
the call rules (a rule not named is on). Outcomes that never get a message (not interested, a wrong number) or
that get none from these rules (no answer, busy, a short call: the calls are tried again) are shown but can't be
switched. Who may be messaged at all (said yes to WhatsApp, a test number, no STOP) is unchanged: pipeline_whatsapp.

The tracking: every WhatsApp the AI sent to a run's people since the run began, counted by what Meta last said of
it (whatsapp_messages.status, which never goes back: dashboard/whatsapp.py STATUS_ORDER), plus the AI's WhatsApp
to-dos still waiting. A message Meta accepted is "sent" until Meta says delivered: it is never counted as delivered.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass

from dashboard import activity, pipeline, pipeline_outcomes
from dashboard.auth import Session
from dashboard.db import Database

Refused = pipeline.Refused


@dataclass(frozen=True)
class WaRule:
    outcome: str
    sends: str
    switchable: bool = True


WA_RULES = (
    WaRule("interested", "A student: the details of the courses they asked about (or the course list) and the resume"
                         " request. An HOD: the college brochure."),
    WaRule("needs_counselling", "What they asked about, so they can decide: the course details or the course list"
                                " (an HOD: the college brochure)."),
    WaRule("callback_requested", "If they talked about the courses: the details or the course list. The call back"
                                 " itself follows the call rules."),
    WaRule("fee_enquiry", "The course details or the course list. The fee is never sent or said: your team calls"
                          " back with it (a to-do)."),
    WaRule("brochure_requested", "The brochure, or the details of the course they asked about."),
    WaRule("not_interested", "Never: no more messages to them.", False),
    WaRule("wrong_number", "Never: the number isn't theirs.", False),
    WaRule("short_call", "None: the AI calls again the next morning (call rules).", False),
    WaRule("no_answer", "None: the call is tried again. A \"we tried to call you\" WhatsApp needs its own approved"
                        " message, not set up.", False),
    WaRule("busy", "None: the call is tried again.", False),
    WaRule("invalid_number", "None: the number doesn't exist.", False),
    WaRule("failed", "None: the call couldn't be placed.", False),
)
BY_OUTCOME = {r.outcome: r for r in WA_RULES}
SWITCHABLE = tuple(r.outcome for r in WA_RULES if r.switchable)
SENDS = pipeline.SENT_ONCE  # the AI's WhatsApp to-dos a call can open
RECENT_SHOWN = 8
VERSION = re.compile(r"_v\d+_[0-9a-f]{6}$")


def key(outcome: str) -> str:
    return f"wa_{outcome}"


def sends_after(rules: dict | None, outcome: str) -> bool:
    """Whether the AI's WhatsApps planned by a call with this outcome go out."""
    rule = BY_OUTCOME.get(outcome)
    return rule is None or not rule.switchable or (rules or {}).get(key(outcome)) is not False


def hold(d: pipeline.Decision, outcome: str, rules: dict | None) -> list[str]:
    """Takes the AI's WhatsApp to-dos out of `d` when WhatsApp is off for this outcome; the titles taken out."""
    if sends_after(rules, outcome):
        return []
    held = [t.title for t in d.tasks if t.owner == "ai" and t.kind in SENDS]
    d.tasks = [t for t in d.tasks if not (t.owner == "ai" and t.kind in SENDS)]
    return held


def rules_view(rules: dict | None) -> list[dict]:
    return [{"outcome": r.outcome, "label": pipeline_outcomes.label(r.outcome),
             "tone": pipeline_outcomes.OUTCOMES[r.outcome][1], "sends": r.sends, "switchable": r.switchable,
             "on": sends_after(rules, r.outcome)} for r in WA_RULES]


async def view(db: Database, session: Session) -> dict:
    async with db.workspace(session.workspace_id, session.user_id) as q:
        row = await q.one("SELECT pipeline_rules FROM workspaces WHERE id = %(ws)s")
    return {"wa_rules": rules_view((row or {}).get("pipeline_rules"))}


async def save(db: Database, session: Session, on: set[str], ip: str | None) -> None:
    """The owner's switches: every switchable outcome not in `on` is off. The call rules are left as they are."""
    if not pipeline.can_edit(session):
        raise Refused("Only the workspace's owner or a manager can change the WhatsApp rules.")
    off = {key(o): False for o in SWITCHABLE if o not in on}
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await pipeline._on(q)
        await q.execute("UPDATE workspaces SET pipeline_rules = (pipeline_rules - %(keys)s::text[]) || %(off)s::jsonb"
                        " WHERE id = %(ws)s", keys=[key(o) for o in SWITCHABLE], off=json.dumps(off))
        names = [pipeline_outcomes.label(o) for o in SWITCHABLE if o not in on]
        await activity.add(q, session, "pipeline.whatsapp_rules", target="WhatsApp after a call",
                           after=("off after: " + ", ".join(names)) if names else "on after every outcome", ip=ip)


# ------------------------------------------------------------------ what became of a run's messages


def title(m: dict) -> str:
    from dashboard import pipeline_whatsapp  # its template names (it imports the Pipeline's other parts)
    base = VERSION.sub("", m.get("template") or "")
    if base in pipeline_whatsapp.TITLES_SHOWN:
        return pipeline_whatsapp.TITLES_SHOWN[base]
    if m.get("kind") == "document":
        return m.get("filename") or "A document"
    if m.get("template"):
        return "An approved message"
    return "A reply in the chat"


STATE = {"sending": ("Being sent", "info"), "sent": ("Sent, not delivered yet", "info"),
         "delivered": ("Delivered", "ok"), "read": ("Read", "ok"), "failed": ("Failed", "no")}


async def run_messages(q, run: dict, person_ids: list, tz) -> dict:
    """Counts and the latest of the WhatsApps the AI sent to `person_ids` since the run began (until the list's
    next run began), and its WhatsApp to-dos for them still waiting. In the run's workspace transaction."""
    later = await q.one("SELECT min(started_at) AS at FROM pipeline_runs WHERE workspace_id = %(ws)s"
                        " AND sheet = %(s)s AND started_at > %(at)s", s=run["sheet"], at=run["started_at"])
    until = later["at"] if later else None
    rows = await q.all(
        "SELECT m.id, m.status, m.error, m.kind, m.template, m.filename, m.at, p.id AS person_id, p.name, p.phone"
        " FROM whatsapp_messages m"
        " JOIN whatsapp_chats c ON c.id = m.chat_id AND c.workspace_id = m.workspace_id"
        " JOIN pipeline_people p ON p.workspace_id = m.workspace_id AND p.phone = c.phone"
        " WHERE m.workspace_id = %(ws)s AND m.direction = 'out' AND m.author = 'ai' AND p.id = ANY(%(p)s)"
        " AND m.at >= %(since)s AND (%(until)s::timestamptz IS NULL OR m.at < %(until)s)"
        " ORDER BY m.at DESC, m.created_at DESC", p=person_ids, since=run["started_at"], until=until)
    waiting = await q.all(
        "SELECT t.id, t.title, t.due_at, t.last_error, t.tries, p.id AS person_id, p.name, p.phone"
        " FROM pipeline_tasks t JOIN pipeline_people p ON p.id = t.person_id AND p.workspace_id = t.workspace_id"
        " WHERE t.workspace_id = %(ws)s AND t.owner = 'ai' AND t.status = 'open' AND t.kind = ANY(%(k)s)"
        " AND t.person_id = ANY(%(p)s) ORDER BY coalesce(t.due_at, t.created_at)", k=list(SENDS), p=person_ids)
    by = {s: sum(1 for r in rows if r["status"] == s) for s in ("sending", "sent", "delivered", "read", "failed")}
    counts = {
        "pending": len(waiting) + by["sending"],
        "sent": by["sent"],  # accepted by WhatsApp, not delivered yet: never counted as delivered
        "delivered": by["delivered"] + by["read"],  # on their phone (read ones included)
        "read": by["read"],
        "failed": by["failed"],
    }
    counts["attempted"] = len(rows) + len(waiting)
    recent = []
    for r in rows[:RECENT_SHOWN]:
        state, tone = STATE.get(r["status"], (r["status"], "info"))
        recent.append({"who": r["name"] or pipeline.mask(r["phone"]), "person_id": r["person_id"], "what": title(r),
                       "state": state, "tone": tone, "error": (r["error"] or "")[:160] if r["status"] == "failed" else "",
                       "at": r["at"]})
    return {"counts": counts, "recent": recent, "more": max(0, len(rows) - RECENT_SHOWN),
            "waiting": [{"who": w["name"] or pipeline.mask(w["phone"]), "person_id": w["person_id"], "what": w["title"],
                         "why": w["last_error"] or "", "due": w["due_at"]} for w in waiting[:5]]}


def pct(part: int, whole: int) -> int | None:
    return round(100 * part / whole) if whole else None
