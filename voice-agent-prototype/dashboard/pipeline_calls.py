"""The Pipeline, part 4 (26 Dec 2026, the MayInKrish pilot; migrations/0052): the AI's follow-up calls, by rule.

    lines = await calls_once(db, now)    # the dashboard's worker: the rules' to-dos made, their calls queued, the
                                          # calls that came to nothing closed
    view = await calls_view(db, session) # the Pipeline's Calls page

Each rule makes an AI to-do (pipeline_tasks, owner 'ai') once for what it is about (pipeline_tasks.ref):
  - first call: a person the team adds (dashboard/pipeline.py add_person);
  - call again: a call under 30 seconds, called back once the next morning (pipeline.decide);
  - interest follow-up: the brochure went on WhatsApp and they are still Waiting for reply 24 hours later;
  - resume reminder: Interested, and no resume 2 days after they were asked for it;
  - batch reminder: the day before an enrolled student's batch starts (a call, and a WhatsApp reminder);
  - feedback: 7 days after their batch started (until 14 days after);
  - meeting reminder: the day before an HOD's meeting (a call, and a WhatsApp reminder).
A rule switched off (workspaces.pipeline_rules) makes nothing, and its waiting to-dos are not called.

An AI call to-do is queued (pipeline_queue_call) as an outbound call with purpose 'pipeline', by the employee of the
person's last call (or the first live one with a number), and the dialer (dashboard/dialer.py) places it like any
other: in the business's calling hours, one at a time, three tries two hours apart, while there is credit, and only
to the pilot's test numbers. A reminder is not called after the day it was for (call_by).

What came of it: a call they spoke on is sorted by dashboard/pipeline.py sort_call (the to-do done, the timeline,
the next step); a call not reached after its last try closes its to-do here, and moves them on (Call again and
first calls: No response; a reminder not reached: a to-do for the team).
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from dashboard import activity, ai_skip, pipeline
from dashboard.auth import Session
from dashboard.db import Database
from dashboard.leads import mask

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Rule:
    key: str
    label: str
    when: str


RULES = (
    Rule("first_call", "First call", "Someone the team adds: the AI calls them to introduce the training."),
    Rule("short_callback", "Call again", "A call under 30 seconds: the AI calls back once, the next morning."),
    Rule("interest_followup", "Interest follow-up",
         "The brochure went on WhatsApp and there's no reply after 24 hours: the AI calls once to ask."),
    Rule("resume_chase", "Resume reminder",
         "Interested, but no resume 2 days after we asked: the AI calls once to remind them."),
    Rule("batch_reminder", "Batch reminder",
         "The day before an enrolled student's batch starts: a reminder call and a WhatsApp reminder."),
    Rule("feedback", "Feedback call",
         "7 days after their batch started: the AI asks how it's going (0 to 10, and why)."),
    Rule("meeting_reminder", "Meeting reminder",
         "The day before an HOD's meeting: a reminder call and a WhatsApp reminder."),
)
STEPS = {r.key: r for r in RULES}
CALL_KINDS = tuple(STEPS)
CONVERSATION = ("first_call", "short_callback", "interest_followup")  # sorted like any call they make
FOLLOWUP_AFTER = timedelta(hours=24)
RESUME_AFTER = timedelta(hours=48)
FEEDBACK_FROM_DAYS, FEEDBACK_UNTIL_DAYS = 7, 14
QUEUE_AT_ONCE = 30
INDIA = ZoneInfo("Asia/Kolkata")

# Not reached after the last try: where it leaves them, and what the team is asked to do.
NOT_REACHED = {
    "first_call": ({"new"}, "no_response", None),
    "short_callback": ({"call_again", "new"}, "no_response", None),
    "interest_followup": ({"waiting_reply"}, "no_response", None),
    "resume_chase": (set(), "", "Resume reminder call not answered: ask for the resume another way"),
    "batch_reminder": (set(), "", "Batch reminder call not answered: tell them about the start"),
    "meeting_reminder": (set(), "", "Meeting reminder call not answered: confirm the meeting with the HOD"),
    "feedback": (set(), "", None),
}


def rule_on(rules: dict | None, key: str) -> bool:
    return (rules or {}).get(key) is not False


def local_midnight(day, tz: ZoneInfo) -> datetime:
    return datetime.combine(day, time(0, 0), tzinfo=tz)


def spoken_day(day) -> str:
    return f"{day:%A} {day.day} {day:%B}"


def spoken_at(at: datetime, tz: ZoneInfo) -> str:
    local = at.astimezone(tz)
    hour = local.hour % 12 or 12
    clock = f"{hour}" if local.minute == 0 else f"{hour}:{local.minute:02d}"
    return f"{spoken_day(local.date())} at {clock} {'am' if local.hour < 12 else 'pm'}"


# ------------------------------------------------------------------ the rules


async def _make(q, person: dict, kind: str, title: str, due: datetime, ref: str) -> bool:
    """A rule's to-do, once for what it is about; a line on their timeline. False if it was made before."""
    if await q.one("SELECT 1 AS yes FROM pipeline_tasks WHERE workspace_id = %(ws)s AND person_id = %(p)s"
                   " AND kind = %(k)s AND ref = %(r)s", p=person["id"], k=kind, r=ref):
        return False
    made = await q.one("INSERT INTO pipeline_tasks (workspace_id, person_id, kind, title, owner, due_at, ref)"
                       " VALUES (%(ws)s, %(p)s, %(k)s, %(t)s, 'ai', %(d)s, %(r)s)"
                       " ON CONFLICT (person_id, kind) WHERE status = 'open' DO NOTHING RETURNING id",
                       p=person["id"], k=kind, t=title[:200], d=due, r=ref)
    if made is None:
        return False
    await q.execute("INSERT INTO pipeline_events (workspace_id, person_id, kind, summary) VALUES (%(ws)s, %(p)s,"
                    " 'rule', %(s)s)", p=person["id"], s=f"Planned: {title}."[:600])
    await pipeline.refresh_summary(q, person["id"])
    return True


async def rules_for(q, ws: dict, now: datetime) -> list[str]:
    """The rules' new to-dos in one workspace (its transaction)."""
    tz = ZoneInfo(ws["timezone"] or "Asia/Kolkata")
    rules = ws["pipeline_rules"] or {}
    today = now.astimezone(tz).date()
    tomorrow = today + timedelta(days=1)
    lines: list[str] = []

    def said(person, what):
        lines.append(f"rule {what} for {mask(person['phone'])}")

    if rule_on(rules, "interest_followup"):
        for p in await q.all("SELECT * FROM pipeline_people WHERE workspace_id = %(ws)s AND segment = 'waiting_reply'"
                             " AND kind = 'student' AND NOT no_contact AND brochure_sent_at <= %(t)s",
                             t=now - FOLLOWUP_AFTER):
            if await _make(q, p, "interest_followup", "Follow-up call: did they see the brochure, are they interested?",
                           now, ""):
                said(p, "interest_followup")
    if rule_on(rules, "resume_chase"):
        for p in await q.all("SELECT * FROM pipeline_people WHERE workspace_id = %(ws)s AND segment = 'interested'"
                             " AND kind = 'student' AND NOT no_contact AND resume_at IS NULL"
                             " AND resume_asked_at <= %(t)s", t=now - RESUME_AFTER):
            if await _make(q, p, "resume_chase", "Reminder call: send the resume on WhatsApp", now, ""):
                said(p, "resume_chase")
    batch_people = await q.all(
        "SELECT p.*, b.course, b.starts_on FROM pipeline_people p JOIN pipeline_batches b ON b.id = p.batch_id"
        " AND b.workspace_id = p.workspace_id WHERE p.workspace_id = %(ws)s AND p.segment = 'enrolled'"
        " AND NOT p.no_contact AND b.starts_on BETWEEN %(old)s AND %(tomorrow)s",
        old=today - timedelta(days=FEEDBACK_UNTIL_DAYS), tomorrow=tomorrow)
    for p in batch_people:
        ref = f"{p['batch_id']}:{p['starts_on']:%Y-%m-%d}"
        if p["starts_on"] == tomorrow and rule_on(rules, "batch_reminder"):
            if await _make(q, p, "batch_reminder", f"Reminder call: the {p['course']} batch starts tomorrow", now, ref):
                said(p, "batch_reminder")
            if p["whatsapp_ok"] is True:
                await _make(q, p, "wa_batch_reminder", f"WhatsApp reminder: the {p['course']} batch starts tomorrow",
                            now, ref)
        if (today - timedelta(days=FEEDBACK_UNTIL_DAYS) < p["starts_on"] <= today - timedelta(days=FEEDBACK_FROM_DAYS)
                and rule_on(rules, "feedback")):
            if await _make(q, p, "feedback", f"Feedback call: how is the {p['course']} batch going?", now, ref):
                said(p, "feedback")
    if rule_on(rules, "meeting_reminder"):
        for p in await q.all("SELECT * FROM pipeline_people WHERE workspace_id = %(ws)s AND kind = 'hod'"
                             " AND segment = 'hod_meeting' AND NOT no_contact AND meeting_at >= %(a)s"
                             " AND meeting_at < %(b)s", a=local_midnight(tomorrow, tz),
                             b=local_midnight(tomorrow + timedelta(days=1), tz)):
            ref = p["meeting_at"].astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
            at = spoken_at(p["meeting_at"], tz)
            if await _make(q, p, "meeting_reminder", f"Reminder call: the meeting is tomorrow, {at}", now, ref):
                said(p, "meeting_reminder")
            if p["whatsapp_ok"] is True:
                await _make(q, p, "wa_meeting_reminder", f"WhatsApp reminder: the meeting is tomorrow, {at}", now, ref)
    return lines


# ------------------------------------------------------------------ queueing the calls


async def _wait(q, task_id, why: str) -> None:
    await q.execute("UPDATE pipeline_tasks SET last_error = %(e)s WHERE workspace_id = %(ws)s AND id = %(id)s"
                    " AND last_error <> %(e)s", e=why[:300], id=task_id)


async def _drop(q, task: dict, why: str) -> None:
    await q.execute("UPDATE pipeline_tasks SET status = 'cancelled', result = %(r)s, done_at = now()"
                    " WHERE workspace_id = %(ws)s AND id = %(id)s AND status = 'open'", r=why[:400], id=task["id"])
    await q.execute("INSERT INTO pipeline_events (workspace_id, person_id, kind, summary) VALUES (%(ws)s, %(p)s,"
                    " 'rule', %(s)s)", p=task["person_id"], s=f"{STEPS[task['kind']].label}: {why}."[:600])
    await pipeline.refresh_summary(q, task["person_id"])


async def _blocked(q, task: dict, pilot: list[str]) -> str:
    if task["no_contact"]:
        return "Not called: they asked not to be contacted"
    if await q.one("SELECT 1 AS yes FROM do_not_call WHERE workspace_id = %(ws)s AND number = %(p)s", p=task["phone"]):
        return "Not called: on the do-not-call list"
    if await ai_skip.skips(q, task["phone"]):
        return "Not called: on the list the AI doesn't answer"
    if task["phone"] not in (pilot or []):
        return "Not called: not one of the pilot's test numbers"
    return ""


async def _employee(q, phone: str):
    """Who calls: the employee of their last call, if it is live with a number; else the first live one with one."""
    row = await q.one(
        "SELECT e.id FROM employees e WHERE e.workspace_id = %(ws)s AND e.status = 'live'"
        " AND EXISTS (SELECT 1 FROM phone_numbers n WHERE n.workspace_id = e.workspace_id AND n.employee_id = e.id"
        "             AND n.status = 'active' AND n.rent_stopped_at IS NULL)"
        " ORDER BY (e.id = (SELECT c.employee_id FROM calls c WHERE c.workspace_id = %(ws)s"
        "                   AND (c.from_number = %(p)s OR c.to_number = %(p)s) ORDER BY c.started_at DESC LIMIT 1))"
        " IS TRUE DESC, e.created_at LIMIT 1", p=phone)
    return row["id"] if row else None


def call_by(task: dict, tz: ZoneInfo) -> datetime | None:
    """The last moment a reminder is worth making: the start of the batch's day, the meeting's time."""
    if task["kind"] == "batch_reminder" and task.get("starts_on"):
        return local_midnight(task["starts_on"], tz)
    if task["kind"] == "meeting_reminder" and task.get("meeting_at"):
        return task["meeting_at"]
    return None


async def queue_for(q, ws: dict, now: datetime) -> list[str]:
    """The AI's call to-dos that are due, queued for the dialer (in one workspace's transaction)."""
    tz = ZoneInfo(ws["timezone"] or "Asia/Kolkata")
    rules = ws["pipeline_rules"] or {}
    tasks = await q.all(
        "SELECT t.id, t.kind, t.person_id, t.due_at, t.title, p.phone, p.no_contact, p.meeting_at, b.starts_on"
        " FROM pipeline_tasks t JOIN pipeline_people p ON p.id = t.person_id AND p.workspace_id = t.workspace_id"
        " LEFT JOIN pipeline_batches b ON b.id = p.batch_id AND b.workspace_id = p.workspace_id"
        " WHERE t.workspace_id = %(ws)s AND t.status = 'open' AND t.owner = 'ai' AND t.kind = ANY(%(k)s)"
        " AND coalesce(t.due_at, t.created_at) <= %(now)s"
        " AND NOT EXISTS (SELECT 1 FROM outbound_calls o WHERE o.workspace_id = %(ws)s AND o.pipeline_task_id = t.id)"
        " ORDER BY coalesce(t.due_at, t.created_at) LIMIT %(n)s", k=list(CALL_KINDS), now=now, n=QUEUE_AT_ONCE)
    if tasks:
        await q.execute("INSERT INTO callout_settings (workspace_id) VALUES (%(ws)s) ON CONFLICT DO NOTHING")
    lines = []
    for t in tasks:
        who = mask(t["phone"])
        if not rule_on(rules, t["kind"]):
            await _wait(q, t["id"], "Waiting: this rule is switched off")
            continue
        if why := await _blocked(q, t, ws["pilot_numbers"]):
            await _drop(q, t, why)
            lines.append(f"{t['kind']} for {who}: {why}")
            continue
        last = call_by(t, tz)
        if last is not None and last <= now:
            await _drop(q, t, "Not called: too late, the day it was for has come")
            continue
        employee = await _employee(q, t["phone"])
        if employee is None:
            await _wait(q, t["id"], "Waiting: no live AI employee with a phone number")
            continue
        made = (await q.one("SELECT pipeline_queue_call(%(ws)s, %(t)s, %(e)s, %(d)s, %(by)s) AS id", t=t["id"], e=employee,
                            d=t["due_at"] or now, by=last))["id"]
        if made is None:
            await _wait(q, t["id"], "Waiting: another call to this number is waiting")
            continue
        await q.execute("UPDATE pipeline_tasks SET last_error = '' WHERE workspace_id = %(ws)s AND id = %(id)s",
                        id=t["id"])
        lines.append(f"{t['kind']} for {who}: queued")
    return lines


# ------------------------------------------------------------------ calls that came to nothing


async def settle_for(q, now: datetime) -> list[str]:
    """Queued calls whose to-do was closed meanwhile are cancelled; to-dos whose call was given up or cancelled are
    closed, and their person moved on."""
    await q.execute(
        "UPDATE outbound_calls o SET status = 'cancelled', closed_at = now(), result = 'The to-do was closed'"
        " WHERE o.workspace_id = %(ws)s AND o.purpose = 'pipeline' AND o.status = 'queued'"
        " AND NOT EXISTS (SELECT 1 FROM pipeline_tasks t WHERE t.workspace_id = %(ws)s AND t.id = o.pipeline_task_id"
        "                 AND t.status = 'open')")
    lines = []
    rows = await q.all(
        "SELECT o.id, o.status, o.result, o.attempts, o.result_call_id, t.id AS task_id, t.kind, t.person_id"
        " FROM outbound_calls o JOIN pipeline_tasks t ON t.id = o.pipeline_task_id AND t.workspace_id = o.workspace_id"
        " WHERE o.workspace_id = %(ws)s AND o.purpose = 'pipeline' AND t.status = 'open'"
        " AND (o.status IN ('gave_up', 'cancelled')"
        "      OR (o.status = 'done' AND EXISTS (SELECT 1 FROM pipeline_events e WHERE e.workspace_id = %(ws)s"
        "                                        AND e.call_id = o.result_call_id)))")
    for r in rows:
        label = STEPS[r["kind"]].label if r["kind"] in STEPS else r["kind"]
        if r["status"] == "done":  # talked, and the call was sorted: its to-do is done (a safety net)
            await q.execute("UPDATE pipeline_tasks SET status = 'done', result = 'Talked to them', done_at = now()"
                            " WHERE workspace_id = %(ws)s AND id = %(id)s AND status = 'open'", id=r["task_id"])
            continue
        if r["status"] == "cancelled":
            await q.execute("UPDATE pipeline_tasks SET status = 'cancelled', result = %(r)s, done_at = now()"
                            " WHERE workspace_id = %(ws)s AND id = %(id)s AND status = 'open'",
                            r=f"The call was cancelled: {r['result']}"[:400], id=r["task_id"])
            await q.execute("INSERT INTO pipeline_events (workspace_id, person_id, kind, summary) VALUES (%(ws)s,"
                            " %(p)s, 'rule', %(s)s)", p=r["person_id"], s=f"{label}: the call was cancelled.")
            await pipeline.refresh_summary(q, r["person_id"])
            continue
        await q.execute("UPDATE pipeline_tasks SET status = 'done', result = %(r)s, done_at = now()"
                        " WHERE workspace_id = %(ws)s AND id = %(id)s AND status = 'open'",
                        r=f"Not reached: {r['result']}"[:400], id=r["task_id"])
        moves, segment, team = NOT_REACHED.get(r["kind"], (set(), "", None))
        person = await q.one("SELECT segment FROM pipeline_people WHERE workspace_id = %(ws)s AND id = %(id)s",
                             id=r["person_id"])
        moved = ""
        if segment and person and person["segment"] in moves:
            await q.execute("UPDATE pipeline_people SET segment = %(s)s, updated_at = now() WHERE workspace_id = %(ws)s"
                            " AND id = %(id)s", s=segment, id=r["person_id"])
            moved = f" Now: {pipeline.SEGMENTS[segment][0]}."
        if team:
            await pipeline._open_task(q, r["person_id"], pipeline.TaskPlan(f"team_{r['kind']}", team, "team", now))
        await q.execute("INSERT INTO pipeline_events (workspace_id, person_id, kind, summary) VALUES (%(ws)s, %(p)s,"
                        " 'rule', %(s)s)", p=r["person_id"],
                        s=f"{label}: not reached ({r['result'] or 'no answer'}).{moved}"[:600])
        await pipeline.refresh_summary(q, r["person_id"])
        lines.append(f"{r['kind']}: not reached{moved}")
    return lines


async def calls_once(db: Database, now: datetime | None = None) -> list[str]:
    """One look in every Pipeline workspace: settle, run the rules, queue what is due. A log line each."""
    now = now or datetime.now(timezone.utc)
    async with db.identity() as q:
        spaces = await q.all("SELECT workspace_id FROM pipeline_rule_workspaces()")
    lines: list[str] = []
    for s in spaces:
        try:
            async with db.workspace(s["workspace_id"], None) as q:
                ws = await q.one("SELECT timezone, pilot_numbers, pipeline_rules FROM workspaces WHERE id = %(ws)s")
                lines += await settle_for(q, now)
                lines += await rules_for(q, ws, now)
                lines += await queue_for(q, ws, now)
        except Exception as exc:  # noqa: BLE001 - the next workspace still goes
            log.warning("pipeline calls: a workspace not done: %s: %s", type(exc).__name__, str(exc)[:200])
    return lines


# ------------------------------------------------------------------ the page and the team's actions


STATUS_TEXT = {"queued": "Waiting for its time", "calling": "Calling now", "done": "Talked",
               "gave_up": "Not reached", "cancelled": "Cancelled"}


async def calls_view(db: Database, session: Session, now: datetime | None = None) -> dict:
    now = now or datetime.now(timezone.utc)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        ws = await pipeline._on(q)
        tz = ZoneInfo(ws["timezone"] or "Asia/Kolkata")
        rules_row = await q.one("SELECT pipeline_rules FROM workspaces WHERE id = %(ws)s")
        hours = await q.one("SELECT from_time, to_time, days, max_attempts, retry_gap_min FROM callout_settings"
                            " WHERE workspace_id = %(ws)s")
        waiting = await q.all(
            "SELECT t.id, t.kind, t.title, t.due_at, t.last_error, p.id AS person_id, p.name, p.phone,"
            " o.status AS call_status, o.due_at AS call_due, o.attempts"
            " FROM pipeline_tasks t JOIN pipeline_people p ON p.id = t.person_id AND p.workspace_id = t.workspace_id"
            " LEFT JOIN outbound_calls o ON o.workspace_id = t.workspace_id AND o.pipeline_task_id = t.id"
            " WHERE t.workspace_id = %(ws)s AND t.status = 'open' AND t.owner = 'ai' AND t.kind = ANY(%(k)s)"
            " ORDER BY coalesce(t.due_at, t.created_at) LIMIT 100", k=list(CALL_KINDS))
        recent = await q.all(
            "SELECT o.pipeline_step, o.status, o.result, o.closed_at, o.attempts, o.result_call_id, p.id AS person_id,"
            " p.name, p.phone FROM outbound_calls o"
            " LEFT JOIN pipeline_tasks t ON t.id = o.pipeline_task_id AND t.workspace_id = o.workspace_id"
            " LEFT JOIN pipeline_people p ON p.id = t.person_id AND p.workspace_id = o.workspace_id"
            " WHERE o.workspace_id = %(ws)s AND o.purpose = 'pipeline' AND o.status NOT IN ('queued', 'calling')"
            " ORDER BY o.closed_at DESC LIMIT 30")
    rules = rules_row["pipeline_rules"] or {}
    for w in waiting:
        w["who"] = w["name"] or mask(w["phone"])
        w["step"] = STEPS[w["kind"]].label
        if w["call_status"] == "calling":
            w["state"] = "Calling now"
        elif w["call_status"] == "queued":
            w["state"] = (f"Queued for {_when(w['call_due'], tz)}" if w["call_due"] > now else "Queued: in calling hours")
            if w["attempts"]:
                w["state"] += f", try {w['attempts'] + 1} next"
        elif not rule_on(rules, w["kind"]):
            w["state"] = "Waiting: this rule is switched off"
        elif w["last_error"]:
            w["state"] = w["last_error"]
        else:
            w["state"] = f"Due {_when(w['due_at'], tz)}" if w["due_at"] and w["due_at"] > now else "Due now"
    for r in recent:
        r["who"] = r["name"] or (mask(r["phone"]) if r["phone"] else "—")
        r["step"] = STEPS[r["pipeline_step"]].label if r["pipeline_step"] in STEPS else r["pipeline_step"]
        r["state"] = STATUS_TEXT.get(r["status"], r["status"])
        r["when"] = _when(r["closed_at"], tz) if r["closed_at"] else ""
    return {"rules": [{"key": r.key, "label": r.label, "when": r.when, "on": rule_on(rules, r.key)} for r in RULES],
            "hours": hours, "waiting": waiting, "recent": recent, "pilot_count": len(ws["pilot_numbers"] or [])}


def _when(at: datetime | None, tz: ZoneInfo) -> str:
    if at is None:
        return ""
    local = at.astimezone(tz)
    hour = local.hour % 12 or 12
    return f"{local.day} {local:%b}, {hour}:{local.minute:02d} {'am' if local.hour < 12 else 'pm'}"


async def save_rules(db: Database, session: Session, on: set[str], ip: str | None) -> None:
    if not pipeline.can_edit(session):
        raise pipeline.Refused("Only the workspace's owner or a manager can change the rules.")
    off = {r.key: False for r in RULES if r.key not in on}
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await pipeline._on(q)
        await q.execute("UPDATE workspaces SET pipeline_rules = %(r)s::jsonb WHERE id = %(ws)s", r=json.dumps(off))
        await activity.add(q, session, "pipeline.rules", target="Automatic calls",
                           after=", ".join(STEPS[k].label for k in off) + " off" if off else "all on", ip=ip)


async def call_now(db: Database, session: Session, person_id: str, step: str, ip: str | None) -> None:
    """The team's "Call now": one of the AI's calls to this person, due at once (for trying the calls out). It is
    placed like the rules' calls: in calling hours, only to a test number, while there is credit."""
    if not pipeline.can_edit(session):
        raise pipeline.Refused("Only the workspace's owner or a manager can ask for a call.")
    if step not in STEPS:
        raise pipeline.Refused("Choose which call the AI makes.")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        ws = await pipeline._on(q)
        person = await pipeline._person(q, person_id)
        if person["no_contact"]:
            raise pipeline.Refused("They asked not to be contacted.")
        if person["phone"] not in (ws["pilot_numbers"] or []):
            raise pipeline.Refused("During the pilot the AI calls only the test numbers.")
        if step == "batch_reminder" and not person["batch_id"]:
            raise pipeline.Refused("Mark them enrolled in a batch first.")
        if step == "meeting_reminder" and not person["meeting_at"]:
            raise pipeline.Refused("Set the meeting's time first.")
        now = datetime.now(timezone.utc)
        moved = await q.one("UPDATE pipeline_tasks SET due_at = %(now)s WHERE workspace_id = %(ws)s"
                            " AND person_id = %(p)s AND kind = %(k)s AND status = 'open' RETURNING id",
                            p=person["id"], k=step, now=now)
        if moved:
            await q.execute("UPDATE outbound_calls SET due_at = %(now)s WHERE workspace_id = %(ws)s"
                            " AND pipeline_task_id = %(t)s AND status = 'queued'", t=moved["id"], now=now)
        else:
            await q.execute("INSERT INTO pipeline_tasks (workspace_id, person_id, kind, title, owner, due_at, ref)"
                            " VALUES (%(ws)s, %(p)s, %(k)s, %(t)s, 'ai', %(now)s, %(r)s)", p=person["id"], k=step,
                            t=f"{STEPS[step].label} (asked for by {session.name or 'the team'})"[:200], now=now,
                            r=f"team:{now:%Y%m%dT%H%M%S}")
        await pipeline._team_event(q, session, person["id"], f"Asked the AI to call now: {STEPS[step].label}.")
        await pipeline.refresh_summary(q, person["id"])
        await activity.add(q, session, "pipeline.call_now", target=person["name"] or mask(person["phone"]),
                           after=STEPS[step].label, ip=ip)
