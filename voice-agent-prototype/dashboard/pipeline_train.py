"""The Pipeline's "Train the AI" page (25 Dec 2026, the MayInKrish pilot; migrations/0049).

    view = await page(db, session, employee_id, today)          # the page: an employee's words, batches
    await save_instructions(db, session, employee_id, text, ip)   # the large box: kept, each save remembered
    await restore(db, session, employee_id, saved_id, ip)          # an earlier save back in the box
    await use_placement_script(db, session, employee_id, ip)       # the employee runs the placement job
    error = await save_batch(db, session, fields, ip, batch_id=None)   # add or change a batch
    await delete_batch(db, session, batch_id, ip)
    n = await add_samples(db, session, today, ip)                  # sample batches, marked SAMPLE

Only for a workspace with the Pipeline on (workspaces.pipeline, set by ./deploy.sh pipeline). The owner's words
and the batches reach callers only when the employee is published, like every other change to it: a version's
prompt is frozen (dashboard/employees.py publish, dashboard/compose.py). Only the owner or a manager changes
anything here; every change is in the activity log.
"""

from __future__ import annotations

import json
import uuid
from datetime import date, timedelta

from dashboard import activity, catalogue, compose, onboarding, pipeline
from dashboard.auth import Session
from dashboard.db import Database
from voice_agent import outbound

PLACEMENT_JOB = "education_placement"
HISTORY_SHOWN = 10
MAX_BATCHES = 40
MODES = (("offline", "In class"), ("online", "Online"), ("both", "In class or online"))


class Refused(ValueError):
    """Why something on the page was refused, in words for the owner."""


def can_edit(session: Session) -> bool:
    return session.can("owner", "manager")


async def enabled(q) -> bool:
    row = await q.one("SELECT pipeline FROM workspaces WHERE id = %(ws)s")
    return bool(row and row["pipeline"])


def _uuid(raw: str | None) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(raw))
    except (TypeError, ValueError):
        return None


def starter_text(business: str, city: str) -> str:
    """A starting point for the large box, from what the client's website says (mayinkrish.com, read 25 Dec
    2026) and the pilot's decisions; every line the client must confirm is marked [CONFIRM]."""
    name = business or "our institute"
    place = city or "our city"
    return f"""About us
{name} is a workforce and engineering solutions company in {place}. We run placement training for students and campus training for colleges, and we help companies hire.
Our results, as our website says them: 600+ students placed, in 10+ companies, and the highest package so far is 6.5 lakh a year. [CONFIRM]
Companies we work with include Hyundai, Renault, Ford, LG, CADFEM and DesignTech. [CONFIRM which of them hired our students before saying so]

For students
We train students in technical skills with practical projects, and get them ready for interviews: aptitude, communication and resume preparation are part of every course.
Fees and payment terms are explained only by our team: if they ask about the fee, upfront payment, discounts or instalments, never give an amount or confirm any terms. Say our team will call them and explain the fee details and conditions.
If they are interested, ask whether we may send the brochure on WhatsApp, and tell them to send their resume there.

For colleges (HODs and placement officers)
We run campus training at the college, planned around each college's departments and students: technical training, practical projects, industry readiness and career development.
Offer a meeting with our team at the college, on a day that suits them, and send the college brochure on WhatsApp.

How to talk
Be warm and confident, like a counsellor who wants the student to succeed. Keep each answer short. Speak Telugu or English, as the caller does.
"""


SAMPLE_BATCHES = (  # (course, days from today it starts, timing, mode, seats, left); the first has started already
    ("Full Stack Java", -5, "Monday to Saturday, 10 am to 1 pm", "offline", 30, 0),
    ("Full Stack Java", 12, "Monday to Saturday, 10 am to 1 pm", "offline", 30, 7),
    ("Python and Data Analytics", 9, "Monday to Friday, 2 pm to 5 pm", "both", 25, 11),
    ("CAD: AutoCAD, CATIA and SolidWorks", 16, "Monday to Saturday, 9 am to 12 noon", "offline", 20, 5),
    ("CAE with ANSYS", 23, "Weekends, 10 am to 4 pm", "offline", 15, 9),
    ("Embedded Systems and IoT", 30, "Monday to Friday, 4 pm to 7 pm", "both", 25, 18),
    ("PCB Design", 37, "Weekends, 10 am to 1 pm", "online", 20, 14),
)


def _business(employee: dict | None, workspace: dict) -> str:
    """The business's name for the starting text: the employee's own, else the workspace's unless it is one sign-up
    made up ("Asha's workspace"); "" for neither."""
    for name in ((employee or {}).get("business_name") or "", workspace["name"] or ""):
        name = compose.clean_line(name, 80)
        if name and not onboarding.is_default_name(name):
            return name
    return ""


async def _employees(q) -> list[dict]:
    return await q.all("SELECT id, name, job_type, status, live_version_id, instructions, business_name, updated_at"
                       " FROM employees WHERE workspace_id = %(ws)s ORDER BY created_at")


async def page(db: Database, session: Session, employee_id: str | None, today: date) -> dict | None:
    """What the page shows; None when the Pipeline is off for this workspace."""
    async with db.workspace(session.workspace_id, session.user_id) as q:
        if not await enabled(q):
            return None
        workspace = await q.one("SELECT name, city FROM workspaces WHERE id = %(ws)s")
        staff = await _employees(q)
        chosen = next((e for e in staff if str(e["id"]) == str(employee_id)), None) or \
            next((e for e in staff if e["job_type"] == PLACEMENT_JOB), None) or (staff[0] if staff else None)
        history = await q.all(
            "SELECT h.id, h.saved_at, length(h.text) AS chars, coalesce(u.name, '') AS who FROM employee_instructions h"
            " LEFT JOIN users u ON u.id = h.saved_by WHERE h.workspace_id = %(ws)s AND h.employee_id = %(e)s"
            " ORDER BY h.saved_at DESC LIMIT %(n)s", e=chosen["id"], n=HISTORY_SHOWN) if chosen else []
        live_prompt = await q.one("SELECT v.system_prompt, v.n, v.published_at FROM employee_versions v"
                                  " WHERE v.workspace_id = %(ws)s AND v.id = %(v)s",
                                  v=chosen["live_version_id"]) if chosen and chosen["live_version_id"] else None
        batches = await q.all("SELECT * FROM pipeline_batches WHERE workspace_id = %(ws)s ORDER BY starts_on, course")
        call_scripts = await scripts(q)
        saved_timings = (await q.one("SELECT pipeline_timings FROM workspaces WHERE id = %(ws)s"))["pipeline_timings"]
        facts = (await q.one("SELECT count(*) AS n FROM facts WHERE workspace_id = %(ws)s AND employee_id = %(e)s"
                             " AND enabled", e=chosen["id"]))["n"] if chosen else 0
        pilot_calls = (await q.one("SELECT count(DISTINCT call_id) AS n FROM pipeline_events WHERE workspace_id = %(ws)s"
                                   " AND call_id IS NOT NULL AND at >= now() - interval '7 days'"))["n"]
        # what changed here since the live version: the words (compared below), the batches and the job
        since = live_prompt["published_at"] if live_prompt else None
        changed = {r["action"] for r in await q.all(
            "SELECT DISTINCT action FROM activity_log WHERE workspace_id = %(ws)s AND at > %(since)s"
            " AND (action LIKE 'batch.%%' OR (action = 'employee.job' AND target = %(name)s))",
            since=since, name=chosen["name"])} if since and chosen else set()
    for b in batches:
        b["closed"] = b["starts_on"] <= today
        b["starts_text"] = compose.date_words(b["starts_on"])
        b["mode_text"] = dict(MODES).get(b["mode"], b["mode"])
    text = chosen["instructions"] if chosen else ""
    live_business = compose.sections(live_prompt["system_prompt"]).get("Business", "") if live_prompt else ""
    live_words = live_business.removeprefix(compose.BUSINESS_LEAD).strip()
    in_live = live_prompt is not None and compose.instructions_block(text) == live_words
    pending = ([] if not chosen or not live_prompt else
               (["your instructions"] if text and not in_live else [])
               + (["the courses and batches"] if any(a.startswith("batch.") for a in changed) else [])
               + (["the placement script"] if "employee.job" in changed else []))
    coming = sum(1 for b in batches if not b["closed"])
    ready = bool(chosen and chosen["status"] == "live" and live_prompt and chosen["job_type"] == PLACEMENT_JOB
                 and text and in_live)
    return {"facts": facts, "pilot_calls": pilot_calls, "pending": pending, "coming": coming, "ai_ready": ready,
            "confirm_left": text.count("[CONFIRM"),
            "next_n": (live_prompt["n"] + 1) if live_prompt else 1,
            "employees": staff, "employee": chosen, "instructions": text, "chars": len(text),
            "max_chars": compose.INSTRUCTIONS_MAX, "history": history, "batches": batches, "modes": MODES,
            "placement": bool(chosen and chosen["job_type"] == PLACEMENT_JOB),
            "live": live_prompt, "in_live": in_live,
            "starter": starter_text(_business(chosen, workspace), compose.clean_line(workspace["city"] or "", 80)),
            "can_edit": can_edit(session), "sample_count": sum(1 for b in batches if b["sample"]),
            "call_scripts": call_scripts, "max_script": outbound.MAX_SCRIPT,
            "timings": timing_rows(saved_timings)}


# The follow-up timings (P5, migrations/0069): what the owner sees for each, and its unit. pipeline.TIMINGS has the
# default and the limits.
TIMING_TEXT = {"call_again_hour": ("Call back after a missed or short call", "The next day at", "hour"),
               "interest_followup_hours": ("No reply to the brochure", "Call after", "hours"),
               "resume_chase_hours": ("No resume after we asked", "Remind after", "hours"),
               "feedback_days": ("Feedback after a batch starts", "Call after", "days")}


def timing_rows(saved: dict | None) -> list[dict]:
    now = pipeline.timings(saved)
    return [{"key": k, "title": title, "lead": lead, "unit": unit, "value": now[k],
             "default": pipeline.TIMINGS[k][0], "low": pipeline.TIMINGS[k][1], "high": pipeline.TIMINGS[k][2],
             "own": now[k] != pipeline.TIMINGS[k][0],
             "hours": [(h, f"{h % 12 or 12} {'am' if h < 12 else 'pm'}") for h in range(pipeline.TIMINGS[k][1],
                                                                                   pipeline.TIMINGS[k][2] + 1)]
             if unit == "hour" else []}
            for k, (title, lead, unit) in TIMING_TEXT.items()]


async def save_timings(db: Database, session: Session, fields: dict, ip: str | None) -> str:
    """Keeps the follow-up timings (only those not Callvilo's default); used from the rules' next look, no publish.
    Returns "timings_saved", "timings_reset" or "same"."""
    if not can_edit(session):
        raise Refused("Only the workspace's owner or a manager can change the follow-up timings.")
    own: dict[str, int] = {}
    if not fields.get("reset"):
        for key, (title, _, unit) in TIMING_TEXT.items():
            default, low, high = pipeline.TIMINGS[key]
            raw = str(fields.get(key, "")).strip()
            try:
                value = int(raw) if raw else default
            except ValueError:
                raise Refused(f"{title}: give a whole number.") from None
            if not low <= value <= high:
                span = (f"between {low} and {high} {unit}" if unit != "hour"
                        else f"between {low % 12 or 12} am and {high % 12 or 12} pm")
                raise Refused(f"{title}: choose {span}.")
            if value != default:
                own[key] = value
    async with db.workspace(session.workspace_id, session.user_id) as q:
        if not await enabled(q):
            raise Refused("The Pipeline is off for this workspace.")
        was = (await q.one("SELECT pipeline_timings FROM workspaces WHERE id = %(ws)s"))["pipeline_timings"] or {}
        if pipeline.timings(was) == pipeline.timings(own):
            return "same"
        await q.execute("UPDATE workspaces SET pipeline_timings = %(t)s::jsonb WHERE id = %(ws)s", t=json.dumps(own))
        await activity.add(q, session, "pipeline.timings", target="Follow-up timings",
                           before=", ".join(f"{k} {v}" for k, v in sorted(was.items()))[:200] or "Callvilo's",
                           after=", ".join(f"{k} {v}" for k, v in sorted(own.items()))[:200] or "Callvilo's", ip=ip)
    return "timings_saved" if own else "timings_reset"


SCRIPT_KINDS = {"student": "Students", "college": "Colleges"}


async def scripts(q) -> list[dict]:
    """The first-call scripts (P5, migrations/0063): each the business's own words, or Callvilo's."""
    row = await q.one("SELECT pipeline_scripts FROM workspaces WHERE id = %(ws)s")
    own = (row or {}).get("pipeline_scripts") or {}
    return [{"kind": k, "title": title, "text": own.get(k) or outbound.FIRST_CALL_SCRIPTS[k], "own": bool(own.get(k)),
             "original": outbound.FIRST_CALL_SCRIPTS[k]} for k, title in SCRIPT_KINDS.items()]


async def save_script(db: Database, session: Session, kind: str, text: str, ip: str | None) -> str:
    """Keeps a first-call script; Callvilo's again when emptied or reset. Used from the next call (no publish).
    Returns "script_saved", "script_reset" or "same"."""
    if not can_edit(session):
        raise Refused("Only the workspace's owner or a manager can change the call scripts.")
    if kind not in SCRIPT_KINDS:
        raise Refused("Choose the students' or the colleges' script.")
    clean = outbound.clean_script(text)
    if len(str(text or "").strip()) > outbound.MAX_SCRIPT:
        raise Refused(f"Keep the script under {outbound.MAX_SCRIPT:,} characters: a short script makes a better call.")
    if clean == outbound.FIRST_CALL_SCRIPTS[kind]:
        clean = ""
    async with db.workspace(session.workspace_id, session.user_id) as q:
        if not await enabled(q):
            raise Refused("The Pipeline is off for this workspace.")
        row = await q.one("SELECT pipeline_scripts FROM workspaces WHERE id = %(ws)s")
        own = dict((row or {}).get("pipeline_scripts") or {})
        if (own.get(kind) or "") == clean:
            return "same"
        if clean:
            own[kind] = clean
        else:
            own.pop(kind, None)
        await q.execute("UPDATE workspaces SET pipeline_scripts = %(s)s::jsonb WHERE id = %(ws)s", s=json.dumps(own))
        await activity.add(q, session, "pipeline.call_script", target=f"The {SCRIPT_KINDS[kind].lower()}' first-call"
                           " script", after="Callvilo's wording" if not clean else f"{len(clean)} characters", ip=ip)
    return "script_saved" if clean else "script_reset"


async def _editable(q, session: Session, employee_id: str) -> dict:
    if not can_edit(session):
        raise Refused("Only the workspace's owner or a manager can train the AI.")
    if not await enabled(q):
        raise Refused("The Pipeline is not on for this workspace.")
    eid = _uuid(employee_id)
    employee = await q.one("SELECT id, name, instructions, job_type FROM employees WHERE workspace_id = %(ws)s"
                           " AND id = %(id)s FOR UPDATE", id=eid) if eid else None
    if employee is None:
        raise Refused("No such employee in this workspace.")
    return employee


async def save_instructions(db: Database, session: Session, employee_id: str, text: str, ip: str | None) -> bool:
    """Keeps the owner's words as the employee's draft instructions, and remembers this save; False when they
    are what it had already. Refused when too long."""
    text = (text or "").replace("\r\n", "\n").strip()
    if len(text) > compose.INSTRUCTIONS_MAX:
        raise Refused(f"That is {len(text):,} characters; the most is {compose.INSTRUCTIONS_MAX:,}. Shorten it: a "
                      "long text makes every reply on the call slower.")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        employee = await _editable(q, session, employee_id)
        if employee["instructions"] == text:
            return False
        await q.execute("UPDATE employees SET instructions = %(t)s WHERE workspace_id = %(ws)s AND id = %(id)s",
                        t=text, id=employee["id"])
        await q.execute("INSERT INTO employee_instructions (workspace_id, employee_id, text, saved_by)"
                        " VALUES (%(ws)s, %(id)s, %(t)s, %(user)s)", id=employee["id"], t=text, user=session.user_id)
        await activity.add(q, session, "employee.instructions", target=employee["name"],
                           after=f"{len(text):,} characters", ip=ip)
    return True


async def restore(db: Database, session: Session, employee_id: str, saved_id: str, ip: str | None) -> None:
    sid = _uuid(saved_id)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        employee = await _editable(q, session, employee_id)
        saved = await q.one("SELECT text, saved_at FROM employee_instructions WHERE workspace_id = %(ws)s"
                            " AND employee_id = %(e)s AND id = %(id)s", e=employee["id"], id=sid) if sid else None
        if saved is None:
            raise Refused("That saved version is no longer there.")
    await save_instructions(db, session, employee_id, saved["text"], ip)


async def use_placement_script(db: Database, session: Session, employee_id: str, ip: str | None) -> None:
    """The employee runs the placement job from now on: its template, steps, details and things never to say
    become the job's starting point (its name, voice, languages, opening line, facts and words stay)."""
    job = catalogue.job(PLACEMENT_JOB)
    draft = catalogue.starting_point(job)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        employee = await _editable(q, session, employee_id)
        if employee["job_type"] == PLACEMENT_JOB:
            return
        await q.execute("UPDATE employees SET job_type = %(job)s, template_key = %(t)s, industry = %(i)s,"
                        " steps = %(steps)s, never_say = %(never)s WHERE workspace_id = %(ws)s AND id = %(id)s",
                        job=job.key, t=job.template, i=job.industry, steps=json.dumps(draft.steps),
                        never=draft.never_say[:catalogue.LIMITS["rules"]], id=employee["id"])
        await q.execute("DELETE FROM employee_fields WHERE workspace_id = %(ws)s AND employee_id = %(id)s",
                        id=employee["id"])
        for n, f in enumerate(draft.fields[:catalogue.LIMITS["fields"]]):
            await q.execute("INSERT INTO employee_fields (workspace_id, employee_id, key, label, ask, required, position,"
                            " noted) VALUES (%(ws)s, %(id)s, %(key)s, %(label)s, %(ask)s, %(req)s, %(n)s, %(noted)s)",
                            id=employee["id"], key=f["key"], label=f["label"], ask=f["ask"],
                            req=bool(f["required"]) and not f.get("noted"), n=n, noted=bool(f.get("noted")))
        await activity.add(q, session, "employee.job", target=employee["name"], after=job.title, ip=ip)


def _batch_values(fields: dict) -> dict:
    course = compose.clean_line(fields.get("course", ""), 80)
    if not course:
        raise Refused("Give the course's name.")
    try:
        starts = date.fromisoformat((fields.get("starts_on") or "").strip())
    except ValueError:
        raise Refused("Give the date the batch starts.") from None
    mode = fields.get("mode", "offline")
    if mode not in dict(MODES):
        mode = "offline"
    try:
        total = int(fields.get("seats_total") or 0)
        left = int(fields.get("seats_left") or 0)
    except ValueError:
        raise Refused("Seats are whole numbers.") from None
    if not (0 <= left <= total <= 10000):
        raise Refused("Seats left can't be more than the seats in the batch.")
    return {"course": course, "starts_on": starts, "timing": compose.clean_line(fields.get("timing", ""), 80),
            "mode": mode, "seats_total": total, "seats_left": left, "note": compose.clean_line(fields.get("note", ""), 200)}


async def save_batch(db: Database, session: Session, fields: dict, ip: str | None, batch_id: str | None = None) -> None:
    """Adds a batch, or changes one (its SAMPLE mark goes once the owner changes it)."""
    if not can_edit(session):
        raise Refused("Only the workspace's owner or a manager can change the batches.")
    values = _batch_values(fields)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        if not await enabled(q):
            raise Refused("The Pipeline is not on for this workspace.")
        if batch_id is None:
            if (await q.one("SELECT count(*) AS n FROM pipeline_batches WHERE workspace_id = %(ws)s"))["n"] >= MAX_BATCHES:
                raise Refused(f"At most {MAX_BATCHES} batches: delete the old ones first.")
            await q.execute("INSERT INTO pipeline_batches (workspace_id, course, starts_on, timing, mode, seats_total,"
                            " seats_left, note) VALUES (%(ws)s, %(course)s, %(starts_on)s, %(timing)s, %(mode)s,"
                            " %(seats_total)s, %(seats_left)s, %(note)s)", **values)
            what = "batch.added"
        else:
            bid = _uuid(batch_id)
            row = await q.one("UPDATE pipeline_batches SET course = %(course)s, starts_on = %(starts_on)s,"
                              " timing = %(timing)s, mode = %(mode)s, seats_total = %(seats_total)s,"
                              " seats_left = %(seats_left)s, note = %(note)s, sample = false"
                              " WHERE workspace_id = %(ws)s AND id = %(id)s RETURNING id", id=bid, **values) if bid else None
            if row is None:
                raise Refused("That batch is no longer there.")
            what = "batch.edited"
        await activity.add(q, session, what, target=values["course"],
                           after=f"starts {compose.date_words(values['starts_on'])}", ip=ip)


async def delete_batch(db: Database, session: Session, batch_id: str, ip: str | None) -> None:
    if not can_edit(session):
        raise Refused("Only the workspace's owner or a manager can change the batches.")
    bid = _uuid(batch_id)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        row = await q.one("DELETE FROM pipeline_batches WHERE workspace_id = %(ws)s AND id = %(id)s RETURNING course",
                          id=bid) if bid else None
        if row:
            await activity.add(q, session, "batch.deleted", target=row["course"], ip=ip)


async def add_samples(db: Database, session: Session, today: date, ip: str | None) -> int:
    """Sample batches, marked SAMPLE, for a workspace that has none yet; how many were added."""
    if not can_edit(session):
        raise Refused("Only the workspace's owner or a manager can change the batches.")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        if not await enabled(q):
            raise Refused("The Pipeline is not on for this workspace.")
        if (await q.one("SELECT count(*) AS n FROM pipeline_batches WHERE workspace_id = %(ws)s"))["n"]:
            raise Refused("There are batches already: sample ones are only for an empty list.")
        for course, days, timing, mode, total, left in SAMPLE_BATCHES:
            await q.execute("INSERT INTO pipeline_batches (workspace_id, course, starts_on, timing, mode, seats_total,"
                            " seats_left, sample) VALUES (%(ws)s, %(c)s, %(d)s, %(t)s, %(m)s, %(total)s, %(left)s, true)",
                            c=course, d=today + timedelta(days=days), t=timing, m=mode, total=total, left=left)
        await activity.add(q, session, "batch.samples", target="Batches", after=f"{len(SAMPLE_BATCHES)} sample batches",
                           ip=ip)
    return len(SAMPLE_BATCHES)


def switch(admin_url: str, email: str, workspace_ref: str, on: bool) -> str:
    """./deploy.sh pipeline on|off: a workspace's Pipeline section (as a superuser: the dashboard's own code never
    can); logged in its activity. Returns the workspace's name. Raises add_credits.Refused."""
    import psycopg
    from psycopg.rows import dict_row

    from dashboard.add_credits import owned, pick
    with psycopg.connect(admin_url, row_factory=dict_row) as conn:
        workspace = pick(owned(conn, email), workspace_ref)
        conn.execute("SELECT set_config('app.workspace_id', %s, true)", (str(workspace["id"]),))
        # Calls are sorted from when it is switched on (dashboard/pipeline.py): none from while it was off.
        conn.execute("UPDATE workspaces SET pipeline_since = CASE WHEN %s AND NOT pipeline THEN now()"
                     " ELSE pipeline_since END, pipeline = %s WHERE id = %s", (on, on, workspace["id"]))
        conn.execute("INSERT INTO activity_log (workspace_id, actor, action, target, after)"
                     " VALUES (%s, 'Callvilo', 'pipeline.switched', 'Pipeline', %s)",
                     (workspace["id"], "on" if on else "off"))
    return workspace["name"]


def main() -> int:
    """Reads the owner's email, the workspace (its name, or "-" if they own one) and on/off on stdin."""
    import os
    import sys

    from dashboard.add_credits import Refused as Refusal, read_lines
    email, workspace, state = read_lines(3)
    if state not in ("on", "off"):
        print("  say on or off. Nothing was changed.", file=sys.stderr)
        return 1
    try:
        name = switch(os.getenv("ADMIN_DATABASE_URL", "postgresql:///callvilo"), email, workspace, state == "on")
    except Refusal as exc:
        print(f"  Refused: {exc}. Nothing was changed.", file=sys.stderr)
        return 1
    print(f"  The Pipeline is {state} for {name}" + (": its menu shows Pipeline, with Train the AI." if state == "on"
                                                   else "."))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
