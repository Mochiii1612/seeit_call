"""An AI employee's instructions, for every business (29 Dec 2026, AI Employee 2.0 phase 1; migrations/0075).

    view = await view(db, session, employee_id, which="live", language="te")   # the Instructions tab
    await save_business(db, session, text, summary, ip)          # the business's, shared by all its employees
    await restore_business(db, session, saved_id, ip)
    await save_employee(db, session, employee_id, text, summary, ip)   # this employee's own
    await restore_employee(db, session, employee_id, saved_id, ip)

What the model is told has layers (voice_agent/effective_prompt.py SECTION_LAYERS): Callvilo's (the job template's
tested wording: read-only), the rules every AI employee follows (UNIVERSAL_RULES: read-only), the business's
instructions, this employee's own (with its steps and details), and what the agent adds on each call (facts,
the language, a returning caller, call-back hours, the time, the reminder). The tab shows them all, built by the
same code the agent runs.

Nothing typed here reaches a call until it is published (dashboard/employees.py publish): a version's prompt is
frozen, and the agent loads the version (voice_agent/routing.py stamps employee_versions.loaded_at), so the tab can
say whether the live version is really in calls yet. Every save is kept, with a note of what changed, and an
earlier one can be put back; publishing never overwrites a version, it adds one.
"""

from __future__ import annotations

import difflib
import uuid
from datetime import datetime, timezone

from dashboard import activity, compose, employees, knowledge_health
from dashboard.auth import Session
from dashboard.db import Database
from voice_agent import booking
from voice_agent.effective_prompt import call_layers, prompt_layers
from voice_agent.language import SUPPORTED

HISTORY_SHOWN = 10
SUMMARY_MAX = 200
DIFF_MAX_LINES = 400
LOADING_GRACE_S = 120  # a version this new and not yet loaded is "being loaded", not a problem


class Refused(ValueError):
    """Why a change was refused, in words for the owner."""


def can_edit(session: Session) -> bool:
    return session.can("owner", "manager")


def _uuid(raw) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(raw))
    except (TypeError, ValueError):
        return None


def _clean(text: str) -> str:
    return (text or "").replace("\r\n", "\n").replace("\r", "\n").strip()


def _summary(text: str) -> str:
    return compose.clean_line(text or "", SUMMARY_MAX)


# ------------------------------------------------------------------ saving


async def _business_row(q, lock: bool = False) -> dict:
    return await q.one("SELECT name, instructions, instructions_at FROM workspaces WHERE id = %(ws)s"
                       + (" FOR UPDATE" if lock else ""))


async def save_business(db: Database, session: Session, text: str, summary: str, ip: str | None) -> bool:
    """Keeps the business's instructions (all its AI employees, at each one's next publish) and this save;
    False when they are what it had already."""
    if not can_edit(session):
        raise Refused("Only the workspace's owner or a manager can change the instructions.")
    text = _clean(text)
    if len(text) > compose.COMPANY_MAX:
        raise Refused(f"That is {len(text):,} characters; the most is {compose.COMPANY_MAX:,}. Shorten it: every AI "
                      "employee reads it on every reply, so a long text slows all their calls.")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        row = await _business_row(q, lock=True)
        if row["instructions"] == text:
            return False
        await q.execute("UPDATE workspaces SET instructions = %(t)s, instructions_at = now() WHERE id = %(ws)s", t=text)
        await q.execute("INSERT INTO business_instructions (workspace_id, text, summary, saved_by)"
                        " VALUES (%(ws)s, %(t)s, %(s)s, %(user)s)", t=text, s=_summary(summary), user=session.user_id)
        await activity.add(q, session, "business.instructions", target=row["name"],
                           after=f"{len(text):,} characters" + (f": {_summary(summary)}" if summary else ""), ip=ip)
    return True


async def restore_business(db: Database, session: Session, saved_id: str, ip: str | None) -> None:
    sid = _uuid(saved_id)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        saved = await q.one("SELECT text, saved_at FROM business_instructions WHERE workspace_id = %(ws)s"
                            " AND id = %(id)s", id=sid) if sid else None
    if saved is None:
        raise Refused("That saved version is no longer there.")
    await save_business(db, session, saved["text"], f"Put back the save of {saved['saved_at']:%-d %b %Y, %H:%M} UTC", ip)


async def _employee_row(q, employee_id, lock: bool = False) -> dict:
    eid = _uuid(employee_id)
    row = await q.one("SELECT id, name, instructions FROM employees WHERE workspace_id = %(ws)s AND id = %(id)s"
                      + (" FOR UPDATE" if lock else ""), id=eid) if eid else None
    if row is None:
        raise Refused("No such employee in this workspace.")
    return row


async def save_employee(db: Database, session: Session, employee_id: str, text: str, summary: str,
                        ip: str | None) -> bool:
    """Keeps this employee's own instructions (its draft until published) and this save; False when they are
    what it had already."""
    if not can_edit(session):
        raise Refused("Only the workspace's owner or a manager can change the instructions.")
    text = _clean(text)
    if len(text) > compose.INSTRUCTIONS_MAX:
        raise Refused(f"That is {len(text):,} characters; the most is {compose.INSTRUCTIONS_MAX:,}. Shorten it: a "
                      "long text makes every reply on the call slower.")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        employee = await _employee_row(q, employee_id, lock=True)
        if employee["instructions"] == text:
            return False
        await q.execute("UPDATE employees SET instructions = %(t)s WHERE workspace_id = %(ws)s AND id = %(id)s",
                        t=text, id=employee["id"])
        await q.execute("INSERT INTO employee_instructions (workspace_id, employee_id, text, summary, saved_by)"
                        " VALUES (%(ws)s, %(id)s, %(t)s, %(s)s, %(user)s)", id=employee["id"], t=text,
                        s=_summary(summary), user=session.user_id)
        await activity.add(q, session, "employee.instructions", target=employee["name"],
                           after=f"{len(text):,} characters" + (f": {_summary(summary)}" if summary else ""), ip=ip)
    return True


async def restore_employee(db: Database, session: Session, employee_id: str, saved_id: str, ip: str | None) -> None:
    sid = _uuid(saved_id)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        employee = await _employee_row(q, employee_id)
        saved = await q.one("SELECT text, saved_at FROM employee_instructions WHERE workspace_id = %(ws)s"
                            " AND employee_id = %(e)s AND id = %(id)s", e=employee["id"], id=sid) if sid else None
    if saved is None:
        raise Refused("That saved version is no longer there.")
    await save_employee(db, session, employee_id, saved["text"],
                        f"Put back the save of {saved['saved_at']:%-d %b %Y, %H:%M} UTC", ip)


# ------------------------------------------------------------------ the tab


def diff_lines(before: str, after: str) -> list[dict]:
    """What publishing would change, line by line: {"kind": "add" | "del" | "gap", "text"}; [] when nothing."""
    out = []
    for line in difflib.unified_diff(before.splitlines(), after.splitlines(), lineterm="", n=1):
        if line.startswith(("---", "+++")):
            continue
        if line.startswith("@@"):
            out.append({"kind": "gap", "text": "…"})
        elif line.startswith("+"):
            out.append({"kind": "add", "text": line[1:]})
        elif line.startswith("-"):
            out.append({"kind": "del", "text": line[1:]})
        else:
            out.append({"kind": "same", "text": line[1:]})
        if len(out) >= DIFF_MAX_LINES:
            out.append({"kind": "gap", "text": "… and more"})
            break
    return out


def sync_state(employee: dict, live: dict | None, now: datetime) -> dict:
    """Whether calls use the live version: {"key", "text"} with key in_calls / loading / not_loaded / paused /
    none."""
    if live is None:
        return {"key": "none", "text": "Not published yet: no call uses these instructions."}
    if employee["status"] == "paused":
        return {"key": "paused", "text": f"Version {live['n']} is published, but the employee is paused: it takes no calls."}
    if live["loaded_at"] is not None:
        return {"key": "in_calls", "text": f"Version {live['n']} is in calls", "since": live["loaded_at"]}
    if (now - live["published_at"]).total_seconds() < LOADING_GRACE_S:
        return {"key": "loading", "text": f"Version {live['n']} is published; the phone line is loading it."}
    return {"key": "not_loaded", "text": f"Version {live['n']} is published, but the phone line hasn't loaded it yet: "
                                         "it loads when its number is next called, or within a few minutes."}


async def _call_hours(q) -> str:
    row = await q.one("SELECT from_time, to_time, days FROM callout_settings WHERE workspace_id = %(ws)s")
    if row is None:
        return booking.call_hours_note(*booking.CALL_HOURS_DEFAULT)
    days = tuple(sorted(d - 1 for d in row["days"] if 1 <= d <= 7)) or booking.CALL_HOURS_DEFAULT[0]
    return booking.call_hours_note(days, row["from_time"], row["to_time"])


async def view(db: Database, session: Session, employee_id: str, *, which: str = "", language: str = "",
               now: datetime | None = None) -> dict | None:
    """Everything the Instructions tab shows; None if the employee is not in this workspace."""
    now = now or datetime.now(timezone.utc)
    eid = _uuid(employee_id)
    if eid is None:
        return None
    async with db.workspace(session.workspace_id, session.user_id) as q:
        employee = await q.one("SELECT id, name, instructions, live_version_id, status, languages, updated_at"
                               " FROM employees WHERE workspace_id = %(ws)s AND id = %(id)s", id=eid)
        if employee is None:
            return None
        business = await _business_row(q)
        live = await q.one("SELECT id, n, settings, system_prompt, fact_ids, greeting_clip, published_at, loaded_at"
                           " FROM employee_versions WHERE workspace_id = %(ws)s AND id = %(id)s",
                           id=employee["live_version_id"]) if employee["live_version_id"] else None
        live_facts = await q.all(
            "SELECT f.* FROM unnest(%(ids)s::uuid[]) WITH ORDINALITY AS v(id, n) JOIN facts f ON f.id = v.id"
            " AND f.workspace_id = %(ws)s WHERE f.enabled ORDER BY v.n", ids=live["fact_ids"]) if live else []
        try:
            _, draft, _ = await employees._composed(q, eid)
            draft_error = ""
        except employees.Refused as exc:
            draft, draft_error = None, str(exc)
        draft_facts = await q.all("SELECT * FROM facts WHERE workspace_id = %(ws)s AND employee_id = %(id)s"
                                  " AND enabled ORDER BY position, created_at", id=eid)
        if draft is not None:  # what the next publish would freeze: as employees._composed picks them
            draft_facts = knowledge_health.on_calls(draft_facts, draft["settings"].get("price_policy", "say"),
                                                    knowledge_health.today())
        history = await q.all(
            "SELECT i.id, i.saved_at, i.summary, length(i.text) AS chars, u.name AS by_name FROM employee_instructions i"
            " LEFT JOIN users u ON u.id = i.saved_by WHERE i.workspace_id = %(ws)s AND i.employee_id = %(id)s"
            " ORDER BY i.saved_at DESC LIMIT %(n)s", id=eid, n=HISTORY_SHOWN)
        business_history = await q.all(
            "SELECT b.id, b.saved_at, b.summary, length(b.text) AS chars, u.name AS by_name FROM business_instructions b"
            " LEFT JOIN users u ON u.id = b.saved_by WHERE b.workspace_id = %(ws)s"
            " ORDER BY b.saved_at DESC LIMIT %(n)s", n=HISTORY_SHOWN)
        sharing = (await q.one("SELECT count(*) AS n FROM employees WHERE workspace_id = %(ws)s"
                               " AND hire_step = 'done'"))["n"]
        call_hours = await _call_hours(q)
    draft_prompt = draft["prompt"] if draft else ""
    changed = bool(live and draft and draft_prompt != live["system_prompt"])
    which = which if which in ("live", "draft") else ("live" if live else "draft")
    if which == "live" and live is None:
        which = "draft"
    shown = live if which == "live" else ({"settings": draft["settings"], "system_prompt": draft_prompt} if draft else None)
    languages = list(employee["languages"] or [])
    language = language if language in SUPPORTED and language in languages else (languages[0] if languages else "en")
    layers, notes, notes_error = [], [], ""
    if shown is not None:
        layers = prompt_layers(shown["system_prompt"])
        try:
            notes = call_layers(shown, live_facts if which == "live" else draft_facts, language,
                                call_hours=call_hours, now=now)
        except (ValueError, KeyError, OSError) as exc:  # a version its template can no longer read
            notes_error = f"The notes added on a call can't be shown for this version ({type(exc).__name__})."
    return {
        "employee": employee, "business": business, "live": live, "which": which, "language": language,
        "languages": languages, "layers": layers, "notes": notes, "notes_error": notes_error,
        "prompt_chars": len(shown["system_prompt"]) if shown else 0,
        "changed": changed, "diff": diff_lines(live["system_prompt"], draft_prompt) if changed else [],
        "draft_error": draft_error, "sync": sync_state(employee, live, now),
        "history": history, "business_history": business_history, "sharing": sharing,
        "can_edit": can_edit(session), "employee_max": compose.INSTRUCTIONS_MAX, "business_max": compose.COMPANY_MAX,
    }
