"""A workspace's AI employees: hiring one, what it knows, editing it, and putting it live.

All under row-level security (dashboard/db.py), in the signed-in user's workspace. Owners and
managers change things; viewers look. Every change is logged (dashboard/activity.py).

An employee is edited freely; what calls use is its live version (employee_versions), which
"Go live" and then "Publish changes" add, built by dashboard/compose.py. Versions are never
changed: the dashboard role may only add them. An employee whose row changed after its live
version was published has changes not yet live.

Going live records the employee's greeting (dashboard/clips.py) when GREETING_CLIPS is on;
paid requests count against the workspace's daily limit (dashboard/usage.py). Nothing here
puts an employee on a phone number (Phase 5) or places a call.

Each employee has its own business name (what callers hear it called; employees.business_name,
set at hire step 2 and prefilled from the website's title when it is read), and the areas it
serves (service_areas, Sarvam keyterms on the line when STT_KEYTERMS is on). A new employee
starts with the workspace's name, unless that is one sign-up made up ("Asha's workspace"):
then its opening line says compose.BUSINESS_PLACEHOLDER until the owner names the business.

Hire flow v2 (hire_flow 2, migration 0020): create_described() makes the draft from the owner's
description (a knowledge source of kind 'owner'), apply_draft() puts the checked draft in
(dashboard/drafting.py: facts with the words they came from, and "needs your answer"
questions, fact_gaps), answer_gaps() turns the owner's answers into facts.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import date, datetime

from dashboard import (activity, business, catalogue, compose, drafting, industries, knowledge_health, onboarding,
                       performance)
from dashboard.assistant import FactDraft, risk
from dashboard.clips import ClipError, Recorder
from dashboard.auth import Session
from dashboard.compose import clean_line
from dashboard.db import Database, Scoped
from dashboard.usage import LimitReached, Meter
from voice_agent import language as speech_language
from voice_agent import prices
from voice_agent.booking import Hours

EDITORS = ("owner", "manager")
MANUAL_SOURCE = "Added by you"
STALE_READ_MINUTES = 10  # a website read still "reading" after this was lost (a restart): failed
STALE_DRAFT_MINUTES = 10  # likewise a draft still being written


class Refused(Exception):
    """Why the change was not made, in words for the person who asked."""


def _uuid(value: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


def can_edit(session: Session) -> bool:
    return session.can(*EDITORS)


def field_key(label: str, taken: set[str]) -> str:
    """A field's key from its label: "Roof type" -> roof_type, unique among `taken`."""
    base = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")[:32] or "detail"
    if not base[0].isalpha():
        base = "d_" + base
    key, n = base, 2
    while key in taken:
        key, n = f"{base[:36]}_{n}", n + 1
    return key


async def _employee(q: Scoped, employee_id: uuid.UUID, lock: bool = False) -> dict | None:
    return await q.one("SELECT * FROM employees WHERE workspace_id = %(ws)s AND id = %(id)s"
                       + (" FOR UPDATE" if lock else ""), id=employee_id)


async def _touch(q: Scoped, employee_id: uuid.UUID) -> None:
    await q.execute("UPDATE employees SET updated_at = clock_timestamp() WHERE workspace_id = %(ws)s AND id = %(id)s",
                    id=employee_id)


def _editable(session: Session, employee_id: str) -> uuid.UUID:
    if not can_edit(session):
        raise Refused("Only the workspace's owner or a manager can change its employees.")
    eid = _uuid(employee_id)
    if eid is None:
        raise Refused("No such employee in this workspace.")
    return eid


# ------------------------------------------------------------------ reading

# What an employee is shown as. "live" is kept for one that answers a phone number: published,
# not paused, with an active number. Published with no number it is "ready" (its stored status
# is still 'live', which routing and ./deploy.sh assign-number need), never shown as live.
STATE_NAMES = {"live": "Live", "ready": "Ready: needs a phone number", "paused": "Paused", "draft": "Draft"}


def shown_state(status: str, hire_step: str, number: str | None) -> str:
    if hire_step != "done":
        return "draft"
    if status == "paused":
        return "paused"
    return "live" if number else "ready"



async def employee_list(db: Database, session: Session) -> list[dict]:
    async with db.workspace(session.workspace_id, session.user_id) as q:
        rows = await q.all(
            "SELECT e.id, e.name, e.status, e.hire_step, e.job_type, e.languages, e.voice, e.created_at,"
            " (SELECT p.e164 FROM phone_numbers p WHERE p.workspace_id = %(ws)s AND p.employee_id = e.id"
            "    AND p.status = 'active' ORDER BY p.created_at LIMIT 1) AS number,"
            " (SELECT r.created_at FROM number_requests r WHERE r.workspace_id = %(ws)s AND r.employee_id = e.id"
            "    AND r.status = 'open') AS number_requested,"
            " (SELECT count(*) FROM facts f WHERE f.workspace_id = %(ws)s AND f.employee_id = e.id AND f.enabled) AS facts,"
            # For the employee's card: today in the workspace's own time zone, this week the last 7 days.
            " (SELECT count(*) FROM calls c WHERE c.workspace_id = %(ws)s AND c.employee_id = e.id"
            "    AND c.started_at >= (date_trunc('day', now() AT TIME ZONE w.timezone) AT TIME ZONE w.timezone))"
            "    AS calls_today,"
            " (SELECT max(c.started_at) FROM calls c WHERE c.workspace_id = %(ws)s AND c.employee_id = e.id) AS last_call,"
            " (SELECT count(*) FROM leads l WHERE l.workspace_id = %(ws)s AND l.employee_id = e.id"
            "    AND l.created_at > now() - interval '7 days') AS leads_week,"
            " (SELECT count(*) FROM leads l WHERE l.workspace_id = %(ws)s AND l.employee_id = e.id"
            "    AND l.outcome = 'booked' AND l.created_at > now() - interval '7 days') AS booked_week"
            " FROM employees e JOIN workspaces w ON w.id = e.workspace_id"
            " WHERE e.workspace_id = %(ws)s ORDER BY e.created_at")
    for row in rows:
        row["job"] = catalogue.job(row["job_type"])
        row["state"] = shown_state(row["status"], row["hire_step"], row["number"])
        speaker = (row["voice"] or {}).get("speaker", "")
        row["voice_name"] = catalogue.voice(speaker).name if speaker else ""
        row["voice_key"] = speaker
    return rows


# The live employee page's Overview (18 Dec 2026 designs): this week against the one before, calls a
# day, how calls ended, and a few plain observations drawn from them by rules (no model, nothing paid).
TREND_DAYS = 14
OUTCOME_GROUPS = (("lead", "Leads", ("booked", "call_back")), ("asking", "Questions answered", ("just_asking",)),
                  ("other", "Not interested / wrong number", ("not_interested", "wrong_number")),
                  ("missed", "Missed", ("no_credit", "closed")), ("none", "Not noted", ("",)))


def change(now: int, before: int) -> dict:
    """This week against last: {'pct': whole percent or None (nothing last week), 'up': bool}."""
    if not before:
        return {"pct": None, "up": now > 0, "same": now == 0}
    pct = round((now - before) * 100 / before)
    return {"pct": abs(pct), "up": pct > 0, "same": pct == 0}


async def overview(db: Database, session: Session, employee_id: str, timezone: str) -> dict:
    """The Overview's figures for one employee, the days in the workspace's own time zone."""
    eid = _uuid(employee_id)
    if eid is None:
        return {}
    async with db.workspace(session.workspace_id, session.user_id) as q:
        week = await q.one(
            "SELECT count(*) FILTER (WHERE c.started_at > now() - interval '7 days') AS calls,"
            " count(*) FILTER (WHERE c.started_at <= now() - interval '7 days') AS calls_before,"
            " avg(c.duration_s) FILTER (WHERE c.started_at > now() - interval '7 days'"
            "   AND c.outcome NOT IN ('closed', 'no_credit')) AS avg_s,"
            " count(*) FILTER (WHERE c.started_at > now() - interval '7 days'"
            "   AND c.outcome IN ('closed', 'no_credit')) AS missed"
            " FROM calls c WHERE c.workspace_id = %(ws)s AND c.employee_id = %(id)s"
            " AND c.started_at > now() - interval '14 days'", id=eid)
        leads_ = await q.one(
            "SELECT count(*) FILTER (WHERE l.created_at > now() - interval '7 days') AS leads,"
            " count(*) FILTER (WHERE l.created_at <= now() - interval '7 days') AS leads_before,"
            " count(*) FILTER (WHERE l.outcome = 'booked' AND l.created_at > now() - interval '7 days') AS booked,"
            " count(*) FILTER (WHERE l.outcome = 'booked' AND l.created_at <= now() - interval '7 days') AS booked_before,"
            " count(*) FILTER (WHERE l.outcome = 'call_back' AND l.created_at > now() - interval '7 days') AS callbacks,"
            " count(*) FILTER (WHERE l.outcome = 'call_back' AND l.created_at <= now() - interval '7 days')"
            "   AS callbacks_before,"
            " count(*) FILTER (WHERE NOT l.done AND l.created_at > now() - interval '7 days') AS open"
            " FROM leads l WHERE l.workspace_id = %(ws)s AND l.employee_id = %(id)s"
            " AND l.created_at > now() - interval '14 days'", id=eid)
        days = await q.all(
            "SELECT (c.started_at AT TIME ZONE %(tz)s)::date AS day, count(*) AS n FROM calls c"
            " WHERE c.workspace_id = %(ws)s AND c.employee_id = %(id)s"
            " AND c.started_at > (date_trunc('day', now() AT TIME ZONE %(tz)s) AT TIME ZONE %(tz)s)"
            "   - make_interval(days => %(back)s) GROUP BY 1", id=eid, tz=timezone, back=TREND_DAYS - 1)
        ended = await q.all("SELECT c.outcome, count(*) AS n FROM calls c WHERE c.workspace_id = %(ws)s"
                            " AND c.employee_id = %(id)s AND c.started_at > now() - interval '7 days' GROUP BY 1", id=eid)
        hours = await q.all("SELECT extract(hour FROM c.started_at AT TIME ZONE %(tz)s)::int AS h, count(*) AS n"
                            " FROM calls c WHERE c.workspace_id = %(ws)s AND c.employee_id = %(id)s"
                            " AND c.started_at > now() - interval '7 days' GROUP BY 1 ORDER BY 2 DESC, 1 LIMIT 1",
                            id=eid, tz=timezone)
        spoken = await q.all("SELECT c.language, count(*) AS n FROM calls c WHERE c.workspace_id = %(ws)s"
                             " AND c.employee_id = %(id)s AND c.language <> ''"
                             " AND c.started_at > now() - interval '7 days' GROUP BY 1 ORDER BY 2 DESC", id=eid)
        open_gaps = (await q.one("SELECT count(*) AS n FROM fact_gaps WHERE workspace_id = %(ws)s"
                                 " AND employee_id = %(id)s AND status = 'open'", id=eid))["n"]
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo
    today = datetime.now(ZoneInfo(timezone)).date()
    per_day = {r["day"]: r["n"] for r in days}
    trend = [{"day": today - timedelta(days=i), "n": per_day.get(today - timedelta(days=i), 0)}
             for i in range(TREND_DAYS - 1, -1, -1)]
    top = _axis_top(max([d["n"] for d in trend] + [1]))
    for d in trend:
        d["pct"] = round(d["n"] * 100 / top)
    counts = {r["outcome"]: r["n"] for r in ended}
    total = sum(counts.values())
    groups, start = [], 0.0
    for key, label, codes in OUTCOME_GROUPS:
        n = sum(counts.get(c, 0) for c in codes)
        if n:
            share = n * 100 / total
            groups.append({"key": key, "label": label, "n": n, "pct": round(share), "from": start, "to": start + share})
            start += share
    kpis = [
        {"key": "calls", "label": "Calls", "icon": "phone", "n": week["calls"], **change(week["calls"], week["calls_before"])},
        {"key": "leads", "label": "Leads", "icon": "users", "n": leads_["leads"],
         **change(leads_["leads"], leads_["leads_before"])},
        {"key": "booked", "label": "Bookings", "icon": "calendar", "n": leads_["booked"],
         **change(leads_["booked"], leads_["booked_before"])},
        {"key": "callbacks", "label": "Call-backs", "icon": "callback", "n": leads_["callbacks"],
         **change(leads_["callbacks"], leads_["callbacks_before"])},
    ]
    # Insights (last 7 days): a label and its value, always the same five rows, "Not enough calls
    # yet" where a figure would mean nothing. Rules over the numbers above; nothing is paid for.
    quiet = "Not enough calls yet"
    busiest = (f"{_clock(hours[0]['h'])} – {_clock(hours[0]['h'] + 1)} ({hours[0]['n']} call"
               f"{'' if hours[0]['n'] == 1 else 's'})") if hours and total >= 3 else quiet
    spoken_total = sum(r["n"] for r in spoken)
    main_language = ", ".join(f"{_language(r['language'])} ({round(r['n'] * 100 / spoken_total)}%)"
                              for r in spoken[:3]) if spoken and total >= 3 else quiet
    secs = int(week["avg_s"]) if week["avg_s"] else 0
    insights = [
        {"icon": "clock", "label": "Busiest hour", "value": busiest},
        {"icon": "globe", "label": "Main language", "value": main_language},
        {"icon": "clock", "label": "Average call length", "value": f"{secs // 60}m {secs % 60:02d}s" if secs else quiet},
        {"icon": "callback", "label": "Follow-ups needed",
         "value": (f"{leads_['open']} contact{'' if leads_['open'] == 1 else 's'} (call-back or re-engage)"
                   if leads_["open"] else "None waiting"), "href": f"/leads?employee={eid}" if leads_["open"] else ""},
        {"icon": "question", "label": "Open knowledge questions",
         "value": (f"{open_gaps} question{'' if open_gaps == 1 else 's'} that need your answer"
                   if open_gaps else "None: every question has an answer"),
         "href": f"/employees/{eid}?tab=knowledge#needs" if open_gaps else ""},
    ]
    return {"kpis": kpis, "trend": trend, "trend_total": sum(d["n"] for d in trend), "outcomes": groups,
            "outcomes_total": total, "insights": insights, "missed": week["missed"],
            "axis": [{"v": v, "pct": round(v * 100 / top)} for v in _ticks(top)]}


def _axis_top(biggest: int) -> int:
    """The top of the calls-a-day chart: the next of 5, 10, 20, 40, 50, 100, 200, 400, 500... above the busiest day."""
    for step in (5, 10, 20, 40, 50):
        if biggest <= step:
            return step
    magnitude = 10 ** (len(str(biggest)) - 1)
    return next(m * magnitude for m in (1, 2, 4, 5, 10) if m * magnitude >= biggest)


def _ticks(top: int) -> list[int]:
    return [round(top * i / 4) for i in range(5)] if top % 4 == 0 else [0, top // 2, top] if top % 2 == 0 else [0, top]


def _clock(h: int) -> str:
    h %= 24
    return f"{12 if h % 12 == 0 else h % 12}:00 {'AM' if h < 12 else 'PM'}"


def _language(code: str) -> str:
    return catalogue.language_name(code.split("-")[0]) if code else "Unknown"


async def load(db: Database, session: Session, employee_id: str, *, require_test_call: bool = False) -> dict | None:
    """One employee with everything its pages show; None if it is not in this workspace.
    `require_test_call`: test calls are on, so its first go-live waits for one (compose.FACT_TOPICS)."""
    eid = _uuid(employee_id)
    if eid is None:
        return None
    async with db.workspace(session.workspace_id, session.user_id) as q:
        # The sources first: each statement here sees what was committed when it ran, and a website
        # read commits its facts, the business name and status 'ready' together (finish_source). Read
        # after the sources, the employee and its facts are never older than a 'ready' shown beside them.
        await q.execute("UPDATE knowledge_sources SET status = 'failed',"
                        " error = 'Reading stopped part-way. Try again.' WHERE workspace_id = %(ws)s"
                        " AND employee_id = %(id)s AND status = 'pending'"
                        " AND created_at < now() - make_interval(mins => %(stale)s)", id=eid, stale=STALE_READ_MINUTES)
        await q.execute("UPDATE employees SET draft_error = 'Writing the draft stopped part-way. Try again.'"
                        " WHERE workspace_id = %(ws)s AND id = %(id)s AND hire_step = 'drafting' AND draft_error = ''"
                        " AND draft_started_at < now() - make_interval(mins => %(stale)s)", id=eid,
                        stale=STALE_DRAFT_MINUTES)
        sources = await q.all("SELECT * FROM knowledge_sources WHERE workspace_id = %(ws)s AND employee_id = %(id)s"
                              " ORDER BY created_at DESC", id=eid)
        employee = await _employee(q, eid)
        if employee is None:
            return None
        fields = await q.all("SELECT * FROM employee_fields WHERE workspace_id = %(ws)s AND employee_id = %(id)s"
                             " ORDER BY position, key", id=eid)
        facts = await q.all("SELECT * FROM facts WHERE workspace_id = %(ws)s AND employee_id = %(id)s"
                            " ORDER BY position, created_at", id=eid)
        gaps = await q.all("SELECT * FROM fact_gaps WHERE workspace_id = %(ws)s AND employee_id = %(id)s"
                           " ORDER BY position, created_at", id=eid)
        versions = await q.all("SELECT v.id, v.n, v.published_at, v.greeting_clip, v.snapshot IS NOT NULL AS has_snapshot,"
                               " u.name AS by_name, u.email AS by_email"
                               " FROM employee_versions v LEFT JOIN users u ON u.id = v.published_by"
                               " WHERE v.workspace_id = %(ws)s AND v.employee_id = %(id)s ORDER BY v.n DESC", id=eid)
        number = await q.one("SELECT e164 FROM phone_numbers WHERE workspace_id = %(ws)s AND employee_id = %(id)s"
                             " AND status = 'active' ORDER BY created_at LIMIT 1", id=eid)
        workspace = await q.one("SELECT name, city, instructions, instructions_at, price_policy, industry, profile"
                                " FROM workspaces WHERE id = %(ws)s")
        # What the business offers that reaches this employee's calls (30 Dec 2026, phase 4).
        offered = await q.one("SELECT count(*) FILTER (WHERE status = 'approved') AS approved,"
                              " count(*) FILTER (WHERE status = 'draft') AS drafts FROM offerings"
                              " WHERE workspace_id = %(ws)s AND (employee_id IS NULL OR employee_id = %(id)s)", id=eid)
        # Questions callers asked on its calls that it couldn't answer, or (kind 'price') the price of an employee
        # that never says one, not yet answered or dismissed (29 Dec 2026, phase 2).
        asked = await q.all(
            "SELECT u.id, u.question, u.kind, u.call_id, u.employee_id, '' AS employee_name,"
            " coalesce(c.started_at, u.created_at) AS at"
            " FROM unanswered_questions u LEFT JOIN calls c ON c.workspace_id = u.workspace_id AND c.id = u.call_id"
            " WHERE u.workspace_id = %(ws)s AND u.employee_id = %(id)s AND NOT u.dismissed AND u.resolved_fact_id IS NULL"
            " AND u.created_at > now() - interval '60 days' ORDER BY at DESC, u.id LIMIT 300", id=eid)
        taken = await _names_taken(q, eid)
        topics, tested = await _readiness(q, eid, employee, facts, require_test_call)
    live = next((v for v in versions if v["id"] == employee["live_version_id"]), None)
    enabled = sum(1 for f in facts if f["enabled"])
    policy = prices.policy_of(employee["price_policy"], workspace["price_policy"])
    on = knowledge_health.today()
    unapproved = knowledge_health.unapproved_ids(sources, employee["live_version_id"] is not None)
    facts = [{**f, "state": knowledge_health.fact_state(f, policy, on, unapproved)} for f in facts]
    call_questions = performance.group_questions([a for a in asked if a["kind"] != "price"])
    price_questions = [a for a in asked if a["kind"] == "price"]
    return {
        "employee": employee, "fields": fields, "facts": facts, "sources": sources, "versions": versions,
        "gaps": gaps, "open_gaps": sum(1 for g in gaps if g["status"] == "open"),
        "live": live, "number": number["e164"] if number else None, "job": catalogue.job(employee["job_type"]),
        "state": shown_state(employee["status"], employee["hire_step"], number["e164"] if number else None),
        "voice": catalogue.voice((employee["voice"] or {}).get("speaker", "")),
        "enabled_facts": enabled, "flagged_facts": sum(1 for f in facts if f["flagged"] and f["enabled"]),
        "reading": any(s["status"] == "pending" for s in sources),
        "unpublished": bool(live and ((employee["updated_at"] > live["published_at"]
                                       and (employee["draft_clean_at"] is None
                                            or employee["updated_at"] > employee["draft_clean_at"]))
                                      # the business's shared instructions changed after it was published
                                      or (workspace["instructions_at"] is not None
                                          and workspace["instructions_at"] > live["published_at"]))),
        "missing": compose.check(employee, fields, workspace, enabled, topics=topics, tested=tested),
        # The go-live checklist, ticked (None once it has gone live: it is never held back again).
        "checklist": (compose.checklist(employee, fields, workspace, enabled, topics, tested)
                      if topics is not None else None),
        "workspace_name": workspace["name"], "workspace_city": workspace["city"],
        "name_options": name_options(taken),
        "price_policy": policy, "own_price_policy": employee["price_policy"],
        "business_price_policy": workspace["price_policy"],
        "call_questions": call_questions, "price_questions": price_questions,
        # The business profile and offerings (phase 4) and the fact topics its industry suggests.
        "offered": offered, "profile_filled": bool(compose.profile_block(workspace["profile"])),
        "topic_choices": industries.topics_for(workspace["industry"] or (catalogue.job(employee["job_type"]).industry
                                                                          if catalogue.job(employee["job_type"]) else "")),
        "health": knowledge_health.health(facts, sources, len(call_questions), len(price_questions), policy, on,
                                          datetime.now(knowledge_health.INDIA), eid, unapproved),
        "unapproved": unapproved,
    }


# ------------------------------------------------------------------ hiring


async def create(db: Database, session: Session, job_key: str, language: str, *,
                 draft: catalogue.Draft | None = None, words: str = "") -> uuid.UUID:
    """A draft employee doing `job_key` in `language`, from the job's starting point (or the
    assistant's draft of the owner's own words). Its next step is "your business"."""
    if not can_edit(session):
        raise Refused("Only the workspace's owner or a manager can hire an employee.")
    job = catalogue.job(job_key)
    if job is None or not job.available:
        raise Refused("That job can't be hired yet.")
    spoken = catalogue.languages(job)
    if language not in spoken:
        language = spoken[0]
    draft = draft or catalogue.starting_point(job)
    voice = catalogue.VOICES[0]
    async with db.workspace(session.workspace_id, session.user_id) as q:
        workspace = await q.one("SELECT name, city FROM workspaces WHERE id = %(ws)s")
        name = catalogue.name_suggestions(voice.key, await _names_taken(q))[0]
        business = "" if onboarding.is_default_name(workspace["name"]) else clean_line(
            workspace["name"], catalogue.LIMITS["business"])
        row = await q.one(
            "INSERT INTO employees (workspace_id, name, template_key, job_type, direction, languages, voice,"
            " opening_line, steps, never_say, status, industry, description, hire_step, business_name)"
            " VALUES (%(ws)s, %(name)s, %(template)s, %(job)s, 'inbound', %(languages)s, %(voice)s, %(opening)s,"
            " %(steps)s, %(never)s, 'draft', %(industry)s, %(words)s, 'business', %(business)s) RETURNING id",
            name=name, template=job.template, job=job.key, business=business,
            languages=[language] + [code for code in spoken if code != language],
            voice=json.dumps({"backend": voice.backend, "speaker": voice.key}),
            opening=catalogue.opening_line(job, language, business or compose.BUSINESS_PLACEHOLDER,
                                           workspace["city"]),
            steps=json.dumps(draft.steps), never=draft.never_say[:catalogue.LIMITS["rules"]],
            industry=job.industry, words=clean_line(words, catalogue.LIMITS["description"]))
        taken: set[str] = set()
        for n, field in enumerate(draft.fields[:catalogue.LIMITS["fields"]]):
            key = field.get("key") or field_key(field["label"], taken)
            taken.add(key)
            await q.execute("INSERT INTO employee_fields (workspace_id, employee_id, key, label, ask, required, position,"
                            " noted) VALUES (%(ws)s, %(id)s, %(key)s, %(label)s, %(ask)s, %(required)s, %(n)s, %(noted)s)",
                            id=row["id"], key=key, label=field["label"], ask=field.get("ask", ""),
                            required=bool(field.get("required")) and not field.get("noted"), n=n,
                            noted=bool(field.get("noted")))
        await activity.add(q, session, "employee.started", target=name, after=job.title)
    return row["id"]


MIN_DESCRIPTION_CHARS = 10


async def create_described(db: Database, session: Session, words: str, *, site_url: str = "",
                           doc: tuple[str, list[dict]] | None = None) -> uuid.UUID:
    """Hire flow v2: a draft employee from the owner's description of the business and the job
    (and their website, read next; and a document they gave, `doc`: its file name and passages,
    read already), at its 'drafting' step. The draft itself is apply_draft's."""
    if not can_edit(session):
        raise Refused("Only the workspace's owner or a manager can hire an employee.")
    words = clean_line(words, catalogue.LIMITS["description"])
    if len(words) < MIN_DESCRIPTION_CHARS:
        raise Refused("Say in a sentence or two what your business does and what this employee should do.")
    doc_text = " ".join(str(p["text"]) for p in doc[1][:30]) if doc else ""
    job = catalogue.enquiry_job(catalogue.match_industry(f"{words} {doc_text}".strip()))
    spoken = catalogue.languages(job)
    named = [code for code in drafting.languages_named(words) if code in spoken]
    languages = named + [code for code in spoken if code not in named]
    start = catalogue.starting_point(job)
    voice = catalogue.VOICES[0]
    async with db.workspace(session.workspace_id, session.user_id) as q:
        workspace = await q.one("SELECT name, city FROM workspaces WHERE id = %(ws)s")
        name = catalogue.name_suggestions(voice.key, await _names_taken(q))[0]
        business = "" if onboarding.is_default_name(workspace["name"]) else clean_line(
            workspace["name"], catalogue.LIMITS["business"])
        row = await q.one(
            "INSERT INTO employees (workspace_id, name, template_key, job_type, direction, languages, voice,"
            " opening_line, steps, never_say, status, industry, description, hire_step, business_name, hire_flow,"
            " draft_started_at, unknown_action)"
            " VALUES (%(ws)s, %(name)s, %(template)s, %(job)s, 'inbound', %(languages)s, %(voice)s, %(opening)s,"
            " %(steps)s, %(never)s, 'draft', %(industry)s, %(words)s, 'drafting', %(business)s, 2, now(), 'message')"
            " RETURNING id",
            name=name, template=job.template, job=job.key, business=business, languages=languages,
            voice=json.dumps({"backend": voice.backend, "speaker": voice.key}),
            opening=catalogue.opening_line(job, languages[0], business or compose.BUSINESS_PLACEHOLDER,
                                           workspace["city"]),
            steps=json.dumps(start.steps), never=start.never_say[:catalogue.LIMITS["rules"]],
            industry=job.industry, words=words)
        await _put_fields(q, row["id"], start.fields)
        await q.execute("INSERT INTO knowledge_sources (workspace_id, employee_id, kind, status, fetched_at, passages)"
                        " VALUES (%(ws)s, %(id)s, 'owner', 'ready', now(), %(passages)s)", id=row["id"],
                        passages=json.dumps([{"text": words, "source": drafting.OWNER_LABEL}]))
        if site_url:
            await q.execute("INSERT INTO knowledge_sources (workspace_id, employee_id, kind, url)"
                            " VALUES (%(ws)s, %(id)s, 'website', %(url)s)", id=row["id"], url=site_url[:300])
        if doc:
            await q.execute("INSERT INTO knowledge_sources (workspace_id, employee_id, kind, filename, status, fetched_at,"
                            " passages) VALUES (%(ws)s, %(id)s, 'file', %(filename)s, 'ready', now(), %(passages)s)",
                            id=row["id"], filename=doc[0][:120], passages=json.dumps(_kept(doc[1]), ensure_ascii=False))
        await activity.add(q, session, "employee.started", target=name,
                           after=f"Described by the owner, with {doc[0][:120]}" if doc else "Described by the owner")
    return row["id"]


async def _put_fields(q: Scoped, eid: uuid.UUID, fields: list[dict]) -> None:
    """The details to collect, in place of the ones it had."""
    await q.execute("DELETE FROM employee_fields WHERE workspace_id = %(ws)s AND employee_id = %(id)s", id=eid)
    taken: set[str] = set()
    for n, field in enumerate(fields[:catalogue.LIMITS["fields"]]):
        key = field.get("key") or field_key(field["label"], taken)
        if key in taken:
            key = field_key(field["label"], taken)
        taken.add(key)
        await q.execute("INSERT INTO employee_fields (workspace_id, employee_id, key, label, ask, required, position,"
                        " noted) VALUES (%(ws)s, %(id)s, %(key)s, %(label)s, %(ask)s, %(required)s, %(n)s, %(noted)s)",
                        id=eid, key=key, label=field["label"], ask=field.get("ask", ""),
                        required=bool(field.get("required")) and not field.get("noted"), n=n,
                        noted=bool(field.get("noted")))


async def drafting_inputs(db: Database, session: Session, employee_id: str) -> dict | None:
    """What a draft is made from: the owner's words, their website (its source row, and the
    passages read before, for a draft that is redone), the city. None if it is not a v2 draft here."""
    eid = _uuid(employee_id)
    if eid is None:
        return None
    async with db.workspace(session.workspace_id, session.user_id) as q:
        employee = await _employee(q, eid)
        if employee is None or employee["hire_flow"] != 2 or employee["hire_step"] == "done":
            return None
        owner = await q.one("SELECT id FROM knowledge_sources WHERE workspace_id = %(ws)s AND employee_id = %(id)s"
                            " AND kind = 'owner' ORDER BY created_at DESC LIMIT 1", id=eid)
        site = await q.one("SELECT id, url, status, passages, title FROM knowledge_sources WHERE workspace_id = %(ws)s"
                           " AND employee_id = %(id)s AND kind = 'website' ORDER BY created_at DESC LIMIT 1", id=eid)
        files = await q.all("SELECT id, filename, passages FROM knowledge_sources WHERE workspace_id = %(ws)s"
                            " AND employee_id = %(id)s AND kind = 'file' AND status = 'ready' ORDER BY created_at", id=eid)
        workspace = await q.one("SELECT city FROM workspaces WHERE id = %(ws)s")
    return {"id": eid, "words": employee["description"], "owner_id": owner["id"] if owner else None, "site": site,
            "files": files, "city": workspace["city"]}


def _kept(passages: list[dict]) -> list[dict]:
    """The passages a source keeps, to check a draft's facts against: as many as a draft reads,
    within the column's size."""
    kept, size = [], 0
    for p in passages[:drafting.MAX_PASSAGES]:
        item = {"text": str(p["text"])[:1200], "source": str(p["source"])[:120]}
        size += len(json.dumps(item, ensure_ascii=False))
        if size > 350_000:
            break
        kept.append(item)
    return kept


async def site_read(db: Database, session: Session, source_id: uuid.UUID, passages: list[dict], pages: int,
                    title: str = "") -> None:
    """A website read for a draft: its passages kept, to check the draft's facts against, and the
    business's name as the site gives it, for a draft made again later."""
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await q.execute("UPDATE knowledge_sources SET status = 'ready', fetched_at = now(), pages_read = %(pages)s,"
                        " passages = %(passages)s, title = %(title)s, error = '' WHERE workspace_id = %(ws)s"
                        " AND id = %(id)s", pages=pages, passages=json.dumps(_kept(passages), ensure_ascii=False),
                        title=clean_line(title, catalogue.LIMITS["business"]), id=source_id)


async def apply_draft(db: Database, session: Session, employee_id: uuid.UUID, draft: drafting.EmployeeDraft, *,
                      site_title: str = "") -> int:
    """Puts a checked draft in and moves it to review; returns how many facts it kept. A draft
    that is redone replaces the facts the last one drafted (not those the owner added, answered
    or changed) and its open questions; the name, voice and business name the owner set stay."""
    async with db.workspace(session.workspace_id, session.user_id) as q:
        employee = await _employee(q, employee_id, lock=True)
        if employee is None or employee["hire_flow"] != 2 or employee["hire_step"] == "done":
            return 0
        workspace = await q.one("SELECT name, city FROM workspaces WHERE id = %(ws)s")
        job = draft.job
        business = employee["business_name"]
        if not business or business == workspace["name"] or onboarding.is_default_name(business):
            business = draft.business_name or clean_line(site_title, catalogue.LIMITS["business"]) or business
        name = employee["name"]
        filled = (draft.greeting.replace("{name}", name).replace("{business}", business or compose.BUSINESS_PLACEHOLDER)
                  if draft.greeting else "")
        opening = clean_line(filled, catalogue.LIMITS["opening"]) if "{" not in filled else ""
        opening = opening or catalogue.opening_line(job, draft.languages[0], business or compose.BUSINESS_PLACEHOLDER,
                                                    workspace["city"])
        steps = [{"title": t, "body": b} for t, b in job.steps]
        if draft.job_line:
            steps.insert(1, {"title": "What this job is for", "body": draft.job_line})
        await q.execute(
            "UPDATE employees SET job_type = %(job)s, template_key = %(template)s, industry = %(industry)s,"
            " languages = %(languages)s, opening_line = %(opening)s, steps = %(steps)s, never_say = %(never)s,"
            " business_name = %(business)s, hire_step = 'review', draft_error = '', updated_at = clock_timestamp()"
            " WHERE workspace_id = %(ws)s AND id = %(id)s",
            id=employee_id, job=job.key, template=job.template, industry=job.industry, languages=draft.languages,
            opening=opening, steps=json.dumps(steps[:catalogue.LIMITS["steps"]]),
            never=draft.never_say[:catalogue.LIMITS["rules"]], business=business)
        await _put_fields(q, employee_id, draft.fields)
        # The last draft's own facts and questions go; what the owner wrote, answered or changed stays.
        await q.execute("DELETE FROM facts WHERE workspace_id = %(ws)s AND employee_id = %(id)s AND NOT edited"
                        " AND source_kind IN ('owner', 'website', 'file')", id=employee_id)
        await q.execute("DELETE FROM fact_gaps WHERE workspace_id = %(ws)s AND employee_id = %(id)s"
                        " AND status <> 'answered'", id=employee_id)
        kept = await q.all("SELECT lower(text) AS t, coalesce(max(position), 0) AS last FROM facts"
                           " WHERE workspace_id = %(ws)s AND employee_id = %(id)s GROUP BY 1", id=employee_id)
        existing = {row["t"] for row in kept}
        # A drafted fact the owner changed stands for the words it came from: drafting them again
        # would put the old version back beside theirs.
        changed = {row["q"] for row in await q.all(
            "SELECT lower(source_quote) AS q FROM facts WHERE workspace_id = %(ws)s AND employee_id = %(id)s"
            " AND edited AND source_quote <> ''", id=employee_id)}
        position = max((row["last"] for row in kept), default=0)
        room = catalogue.LIMITS["facts"] - len(existing)
        added: dict = {}
        for fact in draft.facts:
            if sum(added.values()) >= room or fact.text.lower() in existing or fact.quote.lower() in changed:
                continue
            existing.add(fact.text.lower())
            position += 1
            await q.execute(
                "INSERT INTO facts (workspace_id, employee_id, source_id, topic, text, enabled, flagged, flag_reason,"
                " source_note, source_kind, source_quote, position, created_by) VALUES (%(ws)s, %(id)s, %(source)s,"
                " %(topic)s, %(text)s, %(on)s, %(flagged)s, %(why)s, %(note)s, %(kind)s, %(quote)s, %(position)s,"
                " %(user)s)",
                id=employee_id, source=fact.source.source_id, topic=fact.topic, text=fact.text, on=fact.enabled,
                flagged=bool(fact.flag), why=fact.flag, note=fact.source.label, kind=fact.source.kind,
                quote=fact.quote, position=position, user=session.user_id)
            added[fact.source.source_id] = added.get(fact.source.source_id, 0) + 1
        for source_id, n in added.items():
            if source_id is not None:
                await q.execute("UPDATE knowledge_sources SET facts_found = %(n)s WHERE workspace_id = %(ws)s"
                                " AND id = %(id)s", n=n, id=source_id)
        answered = {row["topic"] for row in await q.all(
            "SELECT topic FROM fact_gaps WHERE workspace_id = %(ws)s AND employee_id = %(id)s AND status = 'answered'",
            id=employee_id)}
        for n, (topic, question) in enumerate(draft.gaps):
            if topic in answered and topic in drafting.CORE_TOPICS:
                continue  # answered before the draft was redone
            await q.execute("INSERT INTO fact_gaps (workspace_id, employee_id, topic, question, position)"
                            " VALUES (%(ws)s, %(id)s, %(topic)s, %(question)s, %(n)s)",
                            id=employee_id, topic=topic, question=question, n=n)
    return sum(added.values())


async def fail_draft(db: Database, session: Session, employee_id: uuid.UUID, message: str) -> None:
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await q.execute("UPDATE employees SET draft_error = %(error)s WHERE workspace_id = %(ws)s AND id = %(id)s"
                        " AND hire_step = 'drafting'", error=clean_line(message, 300) or "The draft failed.",
                        id=employee_id)


async def redraft(db: Database, session: Session, employee_id: str, words: str | None = None) -> None:
    """Back to 'drafting', with the owner's description as changed: the caller then drafts again."""
    eid = _editable(session, employee_id)
    if words is not None:
        words = clean_line(words, catalogue.LIMITS["description"])
        if len(words) < MIN_DESCRIPTION_CHARS:
            raise Refused("Say in a sentence or two what your business does and what this employee should do.")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        employee = await _employee(q, eid, lock=True)
        if employee is None or employee["hire_flow"] != 2 or employee["hire_step"] == "done":
            raise Refused("This draft can't be redone.")
        if employee["hire_step"] == "drafting" and not employee["draft_error"]:
            raise Refused("It is still drafting. Wait for it to finish.")
        words = employee["description"] if words is None else words
        await q.execute("UPDATE employees SET description = %(words)s, hire_step = 'drafting', draft_error = '',"
                        " draft_started_at = now() WHERE workspace_id = %(ws)s AND id = %(id)s", words=words, id=eid)
        await q.execute("UPDATE knowledge_sources SET passages = %(passages)s WHERE workspace_id = %(ws)s"
                        " AND employee_id = %(id)s AND kind = 'owner'", id=eid,
                        passages=json.dumps([{"text": words, "source": drafting.OWNER_LABEL}]))


async def answer_gaps(db: Database, session: Session, employee_id: str, form: dict[str, str]) -> int:
    """"Needs your answer": answer_<id> filled in becomes a fact (the gap answered); skip=<id>
    leaves it to "take a message"; unskip=<id> asks again. Returns how many were answered."""
    eid = _editable(session, employee_id)
    answered = 0
    async with db.workspace(session.workspace_id, session.user_id) as q:
        employee = await _employee(q, eid, lock=True)
        if employee is None:
            raise Refused("No such employee in this workspace.")
        gaps = await q.all("SELECT * FROM fact_gaps WHERE workspace_id = %(ws)s AND employee_id = %(id)s", id=eid)
        for gap in gaps:
            key = str(gap["id"])
            answer = clean_line(form.get(f"answer_{key}", ""), catalogue.LIMITS["fact"] - 40)
            if answer and gap["status"] != "answered":
                text = drafting.answer_fact(gap["topic"], gap["question"], answer)
                count = await q.one("SELECT count(*) AS n, coalesce(max(position), 0) AS last FROM facts"
                                    " WHERE workspace_id = %(ws)s AND employee_id = %(id)s", id=eid)
                if count["n"] >= catalogue.LIMITS["facts"]:
                    raise Refused(f"An employee can have at most {catalogue.LIMITS['facts']} facts.")
                why, _ = risk(text)
                fact = await q.one(
                    "INSERT INTO facts (workspace_id, employee_id, topic, text, enabled, flagged, flag_reason,"
                    " source_note, source_kind, source_quote, position, created_by) VALUES (%(ws)s, %(id)s, %(topic)s,"
                    " %(text)s, true, %(flagged)s, %(why)s, 'Your answer', 'answer', %(quote)s, %(position)s, %(user)s)"
                    " RETURNING id", id=eid, topic=gap["topic"], text=text, flagged=bool(why), why=why, quote=answer,
                    position=count["last"] + 1, user=session.user_id)
                await q.execute("UPDATE fact_gaps SET status = 'answered', fact_id = %(fact)s"
                                " WHERE workspace_id = %(ws)s AND id = %(gid)s", fact=fact["id"], gid=gap["id"])
                answered += 1
            elif form.get("skip") == key and gap["status"] == "open":
                await q.execute("UPDATE fact_gaps SET status = 'skipped' WHERE workspace_id = %(ws)s AND id = %(gid)s",
                                gid=gap["id"])
            elif form.get("unskip") == key and gap["status"] == "skipped":
                await q.execute("UPDATE fact_gaps SET status = 'open' WHERE workspace_id = %(ws)s AND id = %(gid)s",
                                gid=gap["id"])
        if answered:
            await _touch(q, eid)
    return answered


async def _names_taken(q: Scoped, but=None) -> set[str]:
    """The names the workspace's other employees have."""
    rows = await q.all("SELECT name FROM employees WHERE workspace_id = %(ws)s AND id IS DISTINCT FROM %(but)s", but=but)
    return {row["name"] for row in rows}


def name_options(taken: set[str]) -> dict[str, list[str]]:
    """Three names per kind of voice, none of them taken: what Review offers."""
    return {g: catalogue.name_suggestions(next(v.key for v in catalogue.VOICES if v.gender == g), taken)
            for g in catalogue.NAMES}


async def set_step(db: Database, session: Session, employee_id: str, step: str) -> None:
    eid = _editable(session, employee_id)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await q.execute("UPDATE employees SET hire_step = %(step)s WHERE workspace_id = %(ws)s AND id = %(id)s"
                        " AND hire_step <> 'done'", step=step, id=eid)


# Hiring's steps after the draft (18 Dec 2026 designs), in order. hire_step is the furthest one reached:
# the owner can go back to any step before it, and forward to the next.
HIRE_STEPS = ("review", "test", "number", "publish")


def furthest(current: str, step: str) -> str:
    """The later of two of HIRE_STEPS (a step outside them, e.g. 'drafting', stays as it is)."""
    if current not in HIRE_STEPS or step not in HIRE_STEPS:
        return current
    return max(current, step, key=HIRE_STEPS.index)


async def advance(db: Database, session: Session, employee_id: str, step: str) -> None:
    """Moves a draft on to `step` of HIRE_STEPS, unless it has been there already."""
    eid = _editable(session, employee_id)
    if step not in HIRE_STEPS:
        raise Refused("No such step.")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        employee = await _employee(q, eid, lock=True)
        if employee is None or employee["hire_step"] not in HIRE_STEPS:
            return
        later = furthest(employee["hire_step"], step)
        if later != employee["hire_step"]:
            await q.execute("UPDATE employees SET hire_step = %(step)s WHERE workspace_id = %(ws)s AND id = %(id)s",
                            step=later, id=eid)


async def plan_number(db: Database, session: Session, employee_id: str, e164: str, *, move: bool = False) -> None:
    """The Phone number step's pick, put on the employee when it is published (a number on a draft would be
    answered by no one). `e164` "" forgets the pick. Refused if it isn't one of the workspace's numbers
    that is free (or, with `move`, that another of its employees answers)."""
    eid = _editable(session, employee_id)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        if e164:
            row = await q.one("SELECT employee_id FROM phone_numbers WHERE workspace_id = %(ws)s AND e164 = %(n)s"
                              " AND status = 'active'", n=e164)
            if row is None:
                raise Refused("That number isn't one of this workspace's.")
            if row["employee_id"] is not None and not move:
                raise Refused("Another employee answers that number. Choose “Move a number” to move it here.")
            if row["employee_id"] is None:
                move = False
        await q.execute("UPDATE employees SET hire_number = %(n)s, hire_number_move = %(move)s"
                        " WHERE workspace_id = %(ws)s AND id = %(id)s", n=e164, move=bool(e164 and move), id=eid)


async def save_city(db: Database, session: Session, city: str, ip: str | None) -> None:
    """The city the business is in (the workspace's). The business's name is the employee's
    own now (save, "business_name"); the workspace's name is changed in Settings."""
    if not session.can("owner"):
        raise Refused("Only the workspace's owner can change the business's city.")
    city = clean_line(city, 60)
    if len(city) < 2:
        raise Refused("Enter the city the business is in.")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        before = await q.one("SELECT city FROM workspaces WHERE id = %(ws)s FOR UPDATE")
        if before["city"] != city:
            await q.execute("UPDATE workspaces SET city = %(city)s WHERE id = %(ws)s", city=city)
            await activity.add(q, session, "workspace.city", before=before["city"], after=city, ip=ip)


def parse_areas(text: str) -> list[str]:
    """"Areas you serve" as typed (one per line, or separated by commas): each once, tidied.
    Refused beyond LIMITS["areas"]."""
    out: list[str] = []
    for area in re.split(r"[\n,;]+", text or ""):
        area = clean_line(area, catalogue.LIMITS["area"])
        if area and area.casefold() not in {a.casefold() for a in out}:
            out.append(area)
    if len(out) > catalogue.LIMITS["areas"]:
        raise Refused(f"Up to {catalogue.LIMITS['areas']} areas: you listed {len(out)}. Keep the ones callers name most.")
    return out


# ------------------------------------------------------------------ knowledge


async def new_source(db: Database, session: Session, employee_id: str, kind: str, *, url: str = "",
                     filename: str = "") -> uuid.UUID:
    eid = _editable(session, employee_id)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        if await _employee(q, eid) is None:
            raise Refused("No such employee in this workspace.")
        if kind == "website" and await q.one("SELECT 1 AS busy FROM knowledge_sources WHERE workspace_id = %(ws)s"
                                             " AND employee_id = %(id)s AND status = 'pending'"
                                             " AND created_at > now() - make_interval(mins => %(stale)s)",
                                             id=eid, stale=STALE_READ_MINUTES):
            raise Refused("It is still reading. Wait for it to finish, then try again.")
        row = await q.one("INSERT INTO knowledge_sources (workspace_id, employee_id, kind, url, filename)"
                          " VALUES (%(ws)s, %(id)s, %(kind)s, %(url)s, %(filename)s) RETURNING id",
                          id=eid, kind=kind, url=url[:300], filename=filename[:120])
    return row["id"]


async def finish_source(db: Database, session: Session, source_id: uuid.UUID, drafts: list[FactDraft],
                        pages: int = 0, title: str = "") -> int:
    """Adds the facts read from a source, after the ones already there; returns how many.
    `title`: the business's name as its website gives it (knowledge.site_title), made the
    employee's business name if it has none of its own yet (none, the workspace's or one
    sign-up made up); its opening line follows."""
    async with db.workspace(session.workspace_id, session.user_id) as q:
        source = await q.one("SELECT employee_id FROM knowledge_sources WHERE workspace_id = %(ws)s AND id = %(id)s",
                             id=source_id)
        if source is None:
            return 0
        eid = source["employee_id"]
        existing = {row["t"] for row in await q.all(
            "SELECT lower(text) AS t FROM facts WHERE workspace_id = %(ws)s AND employee_id = %(id)s", id=eid)}
        count = (await q.one("SELECT count(*) AS n, coalesce(max(position), 0) AS last FROM facts"
                             " WHERE workspace_id = %(ws)s AND employee_id = %(id)s", id=eid))
        room = catalogue.LIMITS["facts"] - count["n"]
        added, position = 0, count["last"]
        for draft in drafts:
            if added >= room or draft.text.lower() in existing:
                continue
            existing.add(draft.text.lower())
            position += 1
            added += 1
            await q.execute("INSERT INTO facts (workspace_id, employee_id, source_id, text, enabled, flagged, flag_reason,"
                            " source_note, position, created_by) VALUES (%(ws)s, %(id)s, %(source)s, %(text)s, %(on)s,"
                            " %(flagged)s, %(why)s, %(note)s, %(position)s, %(user)s)",
                            id=eid, source=source_id, text=draft.text, on=draft.enabled, flagged=bool(draft.flag),
                            why=draft.flag, note=draft.source, position=position, user=session.user_id)
        await _name_from_site(q, eid, title)
        await q.execute("UPDATE knowledge_sources SET status = 'ready', fetched_at = now(), pages_read = %(pages)s,"
                        " facts_found = %(n)s, error = '' WHERE workspace_id = %(ws)s AND id = %(id)s",
                        pages=pages, n=added, id=source_id)
        await _touch(q, eid)
    return added


async def _name_from_site(q: Scoped, eid: uuid.UUID, title: str) -> None:
    title = clean_line(title, catalogue.LIMITS["business"])
    if len(title) < 2:
        return
    row = await q.one("SELECT e.business_name, e.opening_line, w.name AS workspace FROM employees e"
                      " JOIN workspaces w ON w.id = e.workspace_id WHERE e.workspace_id = %(ws)s AND e.id = %(id)s"
                      " FOR UPDATE OF e", id=eid)
    current = row["business_name"] if row else None
    if row is None or current == title or (current and current != row["workspace"]
                                           and not onboarding.is_default_name(current)):
        return  # the owner's own name for it stays
    await q.execute("UPDATE employees SET business_name = %(name)s, opening_line = %(opening)s"
                    " WHERE workspace_id = %(ws)s AND id = %(id)s", id=eid, name=title,
                    opening=compose.renamed_opening(row["opening_line"], current, title))


async def fail_source(db: Database, session: Session, source_id: uuid.UUID, error: str) -> None:
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await q.execute("UPDATE knowledge_sources SET status = 'failed', error = %(error)s"
                        " WHERE workspace_id = %(ws)s AND id = %(id)s", error=error[:300], id=source_id)


async def save_facts(db: Database, session: Session, employee_id: str, form: dict[str, str]) -> None:
    """The facts list as submitted: on_<id> ticked, text_<id> its (possibly edited) words, topic_<id> what it is
    about and until_<id> its last valid day (YYYY-MM-DD, blank for none); delete=<id> when a fact's own Delete
    button sent it, check=<id> its "Mark checked" (check=all: every fact on calls)."""
    eid = _editable(session, employee_id)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        facts = await q.all("SELECT id, text, enabled, topic, expires_on FROM facts WHERE workspace_id = %(ws)s"
                            " AND employee_id = %(id)s", id=eid)
        changed = False
        for fact in facts:
            key = str(fact["id"])
            if f"text_{key}" not in form:
                continue  # not on the page that was sent
            text = clean_line(form[f"text_{key}"], catalogue.LIMITS["fact"]) or fact["text"]
            on = form.get(f"on_{key}") == "1"
            topic = form.get(f"topic_{key}", fact["topic"] or "")
            topic = topic if topic in industries.ALL_TOPICS else (fact["topic"] or "")
            until = _day(form[f"until_{key}"]) if f"until_{key}" in form else fact["expires_on"]
            if (text, on, topic, until) == (fact["text"], fact["enabled"], fact["topic"] or "", fact["expires_on"]):
                continue
            changed = True
            if text != fact["text"]:
                why, _ = risk(text)
                await q.execute("UPDATE facts SET text = %(text)s, enabled = %(on)s, flagged = %(flagged)s,"
                                " flag_reason = %(why)s, edited = true, topic = %(topic)s, expires_on = %(until)s,"
                                " verified_at = NULL, verified_by = NULL, updated_at = now()"
                                " WHERE workspace_id = %(ws)s AND id = %(fid)s",
                                text=text, on=on, flagged=bool(why), why=why, topic=topic, until=until, fid=fact["id"])
            else:
                await q.execute("UPDATE facts SET enabled = %(on)s, topic = %(topic)s, expires_on = %(until)s,"
                                " updated_at = now() WHERE workspace_id = %(ws)s AND id = %(fid)s",
                                on=on, topic=topic, until=until, fid=fact["id"])
        checked = form.get("check", "")
        if checked:  # "Mark checked": the owner has read it and it is true today (a changed text needs it again)
            ids = [f["id"] for f in facts if f["enabled"]] if checked == "all" else [_uuid(checked)]
            n = (await q.one("WITH done AS (UPDATE facts SET verified_at = now(), verified_by = %(user)s"
                             " WHERE workspace_id = %(ws)s AND employee_id = %(id)s AND id = ANY(%(ids)s) RETURNING 1)"
                             " SELECT count(*) AS n FROM done", id=eid, ids=[i for i in ids if i], user=session.user_id))["n"]
            if n:
                name = (await _employee(q, eid))["name"]
                await activity.add(q, session, "fact.checked", target=f"{name}: {n} fact{'' if n == 1 else 's'}")
        gone = _uuid(form.get("delete", "")) if form.get("delete") else None
        if gone is not None:  # the fact's own "Delete": the rest of the list is saved with it
            deleted = await q.one("DELETE FROM facts WHERE workspace_id = %(ws)s AND employee_id = %(id)s"
                                  " AND id = %(fid)s RETURNING text", id=eid, fid=gone)
            if deleted is not None:
                changed = True
                name = (await _employee(q, eid))["name"]
                await activity.add(q, session, "fact.deleted", target=f"{name}: {deleted['text'][:80]}")
        if changed:
            await _touch(q, eid)
            name = (await _employee(q, eid))["name"]
            await activity.add(q, session, "employee.edited", target=f"{name}: knowledge")


def _day(text: str) -> date | None:
    """A "valid until" day from a date box, None when blank or not a date."""
    try:
        return date.fromisoformat((text or "").strip()[:10])
    except ValueError:
        return None


async def set_price_policy(db: Database, session: Session, employee_id: str, own: str, business: str | None,
                           ip: str | None = None) -> None:
    """How it talks about prices (voice_agent/prices.py): `own` for this employee ('' = the business's), and, when
    given, `business` for every employee of the workspace. Each reaches calls at the employee's next publish."""
    eid = _editable(session, employee_id)
    if own not in ("", *prices.POLICIES) or (business is not None and business not in prices.POLICIES):
        raise Refused("Pick one of the price rules.")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        employee = await _employee(q, eid, lock=True)
        if employee is None:
            raise Refused("No such employee in this workspace.")
        workspace = await q.one("SELECT price_policy FROM workspaces WHERE id = %(ws)s FOR UPDATE")
        if business is not None and business != workspace["price_policy"]:
            await q.execute("UPDATE workspaces SET price_policy = %(p)s WHERE id = %(ws)s", p=business)
            # every employee that follows the business's rule has a change to publish
            await q.execute("UPDATE employees SET updated_at = now() WHERE workspace_id = %(ws)s AND price_policy = ''")
            await activity.add(q, session, "business.prices", before=prices.NAMES[workspace["price_policy"]],
                               after=prices.NAMES[business], ip=ip)
        if own != employee["price_policy"]:
            await q.execute("UPDATE employees SET price_policy = %(p)s WHERE workspace_id = %(ws)s AND id = %(id)s",
                            p=own, id=eid)
            await _touch(q, eid)
            await activity.add(q, session, "employee.prices", target=employee["name"],
                               before=prices.NAMES.get(employee["price_policy"], "The business's rule"),
                               after=prices.NAMES.get(own, "The business's rule"), ip=ip)


async def dismiss_questions(db: Database, session: Session, employee_id: str, ids: tuple[uuid.UUID, ...]) -> int:
    """Questions from its calls the owner has dealt with (or a price question the team has called back)."""
    eid = _editable(session, employee_id)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        return (await q.one("WITH done AS (UPDATE unanswered_questions SET dismissed = true WHERE workspace_id = %(ws)s"
                            " AND employee_id = %(id)s AND id = ANY(%(ids)s) AND NOT dismissed RETURNING 1)"
                            " SELECT count(*) AS n FROM done", id=eid, ids=list(ids)))["n"]


async def reorder_facts(db: Database, session: Session, employee_id: str, order: list[str]) -> None:
    """The facts in the order given (their ids, as dropped on the Knowledge tab). Ids that aren't this
    employee's are ignored, and facts not named keep their place after the named ones."""
    eid = _editable(session, employee_id)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        facts = await q.all("SELECT id FROM facts WHERE workspace_id = %(ws)s AND employee_id = %(id)s"
                            " ORDER BY position, created_at", id=eid)
        mine = {str(f["id"]): f["id"] for f in facts}
        named = [mine[i] for i in dict.fromkeys(order) if i in mine]
        rest = [f["id"] for f in facts if f["id"] not in named]
        before = [f["id"] for f in facts]
        if named + rest == before:
            return
        for place, fid in enumerate(named + rest, 1):
            await q.execute("UPDATE facts SET position = %(place)s WHERE workspace_id = %(ws)s AND id = %(fid)s",
                            place=place, fid=fid)
        await _touch(q, eid)


async def add_fact(db: Database, session: Session, employee_id: str, text: str, *,
                   answers: tuple[uuid.UUID, ...] = (), topic: str = "", keywords: tuple[str, ...] = ()) -> uuid.UUID:
    """Adds a fact the owner wrote; returns its id. `answers`: unanswered questions of this
    employee that the fact answers (Performance's "Add the answer"), marked resolved with it.
    Calls use it once the employee is published."""
    eid = _editable(session, employee_id)
    text = clean_line(text, catalogue.LIMITS["fact"])
    if len(text) < 5:
        raise Refused("Write the fact as a sentence.")
    why, _ = risk(text)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        employee = await _employee(q, eid, lock=True)
        if employee is None:
            raise Refused("No such employee in this workspace.")
        count = await q.one("SELECT count(*) AS n, coalesce(max(position), 0) AS last FROM facts"
                            " WHERE workspace_id = %(ws)s AND employee_id = %(id)s", id=eid)
        if count["n"] >= catalogue.LIMITS["facts"]:
            raise Refused(f"An employee can have at most {catalogue.LIMITS['facts']} facts.")
        fact = await q.one("INSERT INTO facts (workspace_id, employee_id, text, enabled, flagged, flag_reason, source_note,"
                           " source_kind, position, created_by, topic, keywords, verified_at, verified_by)"
                           " VALUES (%(ws)s, %(id)s, %(text)s, true, %(flagged)s, %(why)s,"
                           " %(note)s, %(kind)s, %(position)s, %(user)s, %(topic)s, %(keywords)s, now(), %(user)s) RETURNING id",
                           id=eid, text=text, flagged=bool(why), why=why, kind="answer" if answers else "manual",
                           note=MANUAL_SOURCE, position=count["last"] + 1, user=session.user_id,
                           topic=topic if topic in industries.ALL_TOPICS else "", keywords=list(keywords)[:12])
        if answers:
            await q.execute("UPDATE unanswered_questions SET resolved_fact_id = %(fact)s WHERE workspace_id = %(ws)s"
                            " AND employee_id = %(id)s AND id = ANY(%(ids)s) AND resolved_fact_id IS NULL",
                            fact=fact["id"], id=eid, ids=list(answers))
        await _touch(q, eid)
        await activity.add(q, session, "employee.edited", target=f"{employee['name']}: knowledge", after=text)
    return fact["id"]


# ------------------------------------------------------------------ editing


def _rules(form: dict[str, str], current: list[str]) -> list[str]:
    """The never-say rules as submitted: rule_<n> kept (unless remove_rule=<n>), new_rule added."""
    removed = form.get("remove_rule", "")
    rules = []
    for n, rule in enumerate(current):
        if str(n) == removed:
            continue
        rules.append(clean_line(form.get(f"rule_{n}", rule), catalogue.LIMITS["rule"]))
    new = clean_line(form.get("new_rule", ""), catalogue.LIMITS["rule"])
    if new:
        rules.append(new)
    seen: list[str] = []
    for rule in rules:
        if rule and rule.lower() not in (r.lower() for r in seen):
            seen.append(rule)
    return seen[:catalogue.LIMITS["rules"]]


def _steps(form: dict[str, str], current: list[dict]) -> list[dict]:
    removed = form.get("remove_step", "")
    steps = []
    for n in range(len(current)):
        if str(n) == removed:
            continue
        title = clean_line(form.get(f"step_title_{n}", current[n].get("title", "")), catalogue.LIMITS["title"])
        body = clean_line(form.get(f"step_body_{n}", current[n].get("body", "")), catalogue.LIMITS["body"])
        steps.append({"title": title, "body": body})
    if form.get("action") == "add_step":
        steps.append({"title": "", "body": ""})
    else:
        steps = [s for s in steps if s["title"] or s["body"]]
    return steps[:catalogue.LIMITS["steps"]]


async def _fields(q: Scoped, eid: uuid.UUID, form: dict[str, str]) -> bool:
    """mode_<key>: required, optional, noted (noted from the call, never asked) or off (removed); label_<key>,
    ask_<key>; new_label adds one."""
    fields = await q.all("SELECT key, label, ask, required, noted FROM employee_fields WHERE workspace_id = %(ws)s"
                         " AND employee_id = %(id)s ORDER BY position, key", id=eid)
    changed = False
    keep = []
    for field in fields:
        mode = form.get(f"mode_{field['key']}")
        if mode is None:
            keep.append(field)
            continue
        if mode == "off":
            await q.execute("DELETE FROM employee_fields WHERE workspace_id = %(ws)s AND employee_id = %(id)s"
                            " AND key = %(key)s", id=eid, key=field["key"])
            changed = True
            continue
        label = clean_line(form.get(f"label_{field['key']}", field["label"]), catalogue.LIMITS["label"]) or field["label"]
        ask = clean_line(form.get(f"ask_{field['key']}", field["ask"]), catalogue.LIMITS["ask"])
        required, noted = mode == "required", mode == "noted"
        if (label, ask, required, noted) != (field["label"], field["ask"], field["required"], field["noted"]):
            await q.execute("UPDATE employee_fields SET label = %(label)s, ask = %(ask)s, required = %(required)s,"
                            " noted = %(noted)s WHERE workspace_id = %(ws)s AND employee_id = %(id)s AND key = %(key)s",
                            label=label, ask=ask, required=required, noted=noted, id=eid, key=field["key"])
            changed = True
        keep.append(field)
    label = clean_line(form.get("new_label", ""), catalogue.LIMITS["label"])
    if label:
        if len(keep) >= catalogue.LIMITS["fields"]:
            raise Refused(f"An employee can collect at most {catalogue.LIMITS['fields']} details.")
        key = field_key(label, {f["key"] for f in fields})
        await q.execute("INSERT INTO employee_fields (workspace_id, employee_id, key, label, ask, required, position,"
                        " noted) VALUES (%(ws)s, %(id)s, %(key)s, %(label)s, %(ask)s, %(required)s, %(n)s, %(noted)s)",
                        id=eid, key=key, label=label, ask=clean_line(form.get("new_ask", ""), catalogue.LIMITS["ask"]),
                        required=form.get("new_mode") == "required", n=len(fields) + 1,
                        noted=form.get("new_mode") == "noted")
        changed = True
    return changed


SECTIONS = {"review": "review", "draft": "review", "script": "call script", "rules": "calling rules", "details": "details to collect",
            "voice": "voice and language", "settings": "settings", "business": "business name",
            "knowledge": "areas you serve"}


def line_language(text: str) -> str:
    """The language an opening line is in: its script's ("te", "hi", "ta", ...), Telugu in Latin
    letters (voice_agent/language.py ROMANISED), else "en"."""
    script = speech_language.script_of(text)
    if script != "en":
        return script
    return "te" if speech_language.romanised_share(text, "te") >= 0.2 else "en"


async def save(db: Database, session: Session, employee_id: str, section: str, form: dict[str, str]) -> str | None:
    """Saves one form: the review step, or a tab of the employee's page. Returns the language code its
    opening line was switched to (a voice save that made it open in a language its line isn't in:
    the template's greeting in that language), else None."""
    eid = _editable(session, employee_id)
    if section not in SECTIONS:
        raise Refused("Nothing to save there.")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        employee = await _employee(q, eid, lock=True)
        if employee is None:
            raise Refused("No such employee in this workspace.")
        updates: dict[str, object] = {}
        switched = None
        if form.get("pick_name"):  # one of Review's suggested names
            form = {**form, "name": form["pick_name"]}
        if "name" in form:
            name = clean_line(form["name"], catalogue.LIMITS["name"])
            if not name:
                raise Refused("Give the employee a name.")
            updates["name"] = name
        if "opening_line" in form:
            opening = clean_line(form["opening_line"], catalogue.LIMITS["opening"])
            if not opening:
                raise Refused("Write the opening line it says when it answers.")
            updates["opening_line"] = opening
        if "business_name" in form:
            business = clean_line(form["business_name"], catalogue.LIMITS["business"])
            if len(business) < 2:
                raise Refused("Enter the business's name: what callers hear it called.")
            updates["business_name"] = business
            if business != employee["business_name"] and "opening_line" not in form:
                renamed = compose.renamed_opening(employee["opening_line"], employee["business_name"], business)
                if renamed != employee["opening_line"]:
                    updates["opening_line"] = renamed
        if "areas" in form:
            updates["service_areas"] = parse_areas(form["areas"])
        elif form.get("add_area", "").strip() or "remove_area" in form:  # the chips: one added, or one removed by its place
            kept = list(employee["service_areas"] or [])
            if "remove_area" in form:
                updates["service_areas"] = [a for i, a in enumerate(kept) if str(i) != form["remove_area"]]
            else:
                updates["service_areas"] = parse_areas(",".join([*kept, form["add_area"]]))
        if "voice" in form:
            chosen = catalogue.voice(form["voice"])
            updates["voice"] = json.dumps({"backend": chosen.backend, "speaker": chosen.key})
            # A suggested name the owner left as it was follows the voice: a male voice gets a
            # man's name. A name they typed or picked is theirs, whatever the voice.
            old = catalogue.voice((employee["voice"] or {}).get("speaker", "")).gender
            new = catalogue.voice(form["voice"]).gender
            if (section in ("review", "draft") and new != old and not form.get("pick_name")
                    and updates.get("name", employee["name"]) == employee["name"]
                    and catalogue.suggested_name(employee["name"]) == old):
                updates["name"] = catalogue.name_suggestions(form["voice"], await _names_taken(q, eid))[0]
        if form.get("unknown_action") in ("confirm", "message"):
            updates["unknown_action"] = form["unknown_action"]
        if section in ("review", "draft", "script", "rules") and ("new_rule" in form or "remove_rule" in form
                                                        or any(k.startswith("rule_") for k in form)):
            updates["never_say"] = _rules(form, list(employee["never_say"]))
        if section in ("script", "draft") and (any(k.startswith("step_") for k in form) or form.get("action") == "add_step"
                                              or "remove_step" in form):
            updates["steps"] = json.dumps(_steps(form, list(employee["steps"])))
        if form.get("strictness") in catalogue.STRICTNESS:
            updates["script_strictness"] = form["strictness"]
        if form.get("script_style") in catalogue.STYLES:
            updates["script_style"] = form["script_style"]
        if section == "voice" or (section == "draft" and "primary" in form):
            spoken = catalogue.languages(catalogue.job(employee["job_type"])) or tuple(employee["languages"])
            chosen = [code for code in spoken if form.get(f"lang_{code}") == "1"]
            primary = form.get("primary") if form.get("primary") in chosen else (chosen[0] if chosen else "")
            if not chosen:
                raise Refused("Choose at least one language.")
            updates["languages"] = [primary] + [code for code in chosen if code != primary]
            # It opens in `primary`, so its opening line must be in it (18 Dec 2026: Telugu chosen, and
            # callers still heard "Hi, this is the Power Astra company assistant"): an opening line in
            # another language becomes the template's greeting in this one, and the page says so.
            # Not where the owner types the line in the same form (the review): that is theirs.
            line = employee["opening_line"] or ""
            job = catalogue.job(employee["job_type"])
            if "opening_line" not in form and job is not None and job.template and line_language(line) != primary:
                workspace = await q.one("SELECT name, city FROM workspaces WHERE id = %(ws)s")
                business = compose.business_name(employee, workspace) or compose.BUSINESS_PLACEHOLDER
                updates["opening_line"] = catalogue.opening_line(job, primary, business,
                                                                 clean_line(workspace.get("city", ""), 80))
                switched = primary
        fields_changed = await _fields(q, eid, form) if section in ("review", "draft", "details") else False
        before = {key: employee[key] for key in updates}
        normal = {k: (json.loads(v) if isinstance(v, str) and k in ("voice", "steps") else v) for k, v in updates.items()}
        if any(normal[k] != before[k] for k in updates):
            sets = ", ".join(f"{key} = %({key})s" for key in updates)
            await q.execute(f"UPDATE employees SET {sets}, updated_at = clock_timestamp()"
                            " WHERE workspace_id = %(ws)s AND id = %(id)s", id=eid, **updates)
        elif fields_changed:
            await _touch(q, eid)
        else:
            return None
        if employee["hire_step"] == "done":
            what = ("business name" if normal.get("business_name", employee["business_name"]) != employee["business_name"]
                    else SECTIONS[section])
            await activity.add(q, session, "employee.edited", target=f"{normal.get('name', employee['name'])}: {what}")
    return switched


def parse_booking(form: dict[str, str]) -> Hours:
    """The booking hours form as Hours; Refused when it does not make sense."""
    days = tuple(d for d in range(7) if form.get(f"day_{d}") == "1")
    start, end = form.get("start", ""), form.get("end", "")
    hours = Hours.from_json({"on": form.get("on") == "1", "days": list(days), "start": start, "end": end,
                             "slot": _int(form.get("slot")), "ahead": _int(form.get("ahead")),
                             "notice": _int(form.get("notice")), "per_slot": _int(form.get("per_slot"))})
    if hours.on and not days:
        raise Refused("Choose at least one day it can book.")
    if (f"{hours.start:%H:%M}", f"{hours.end:%H:%M}") != (start, end):
        raise Refused("The closing time must be after the opening time.")
    return hours


def _int(text: str | None) -> int | None:
    return int(text) if (text or "").isdigit() else None


async def save_booking(db: Database, session: Session, employee_id: str, form: dict[str, str]) -> None:
    """The hours it may book in (voice_agent/booking.py). Live at once: not part of a version, so
    the employee is not marked as having unpublished changes."""
    eid = _editable(session, employee_id)
    hours = parse_booking(form)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        employee = await _employee(q, eid, lock=True)
        if employee is None:
            raise Refused("No such employee in this workspace.")
        before = Hours.from_json(employee["booking"])
        if before == hours:
            return
        await q.execute("UPDATE employees SET booking = %(booking)s WHERE workspace_id = %(ws)s AND id = %(id)s",
                        booking=json.dumps(hours.to_json()), id=eid)
        await activity.add(q, session, "employee.edited", target=f"{employee['name']}: booking hours",
                           before=before.summary() if before.on else "Off", after=hours.summary() if hours.on else "Off")


async def propose(db: Database, session: Session, employee_id: str, steps: list[dict], note: str) -> None:
    eid = _editable(session, employee_id)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await q.execute("UPDATE employees SET proposed_steps = %(steps)s, proposal_note = %(note)s"
                        " WHERE workspace_id = %(ws)s AND id = %(id)s", steps=json.dumps(steps), note=note[:1000], id=eid)


async def settle_proposal(db: Database, session: Session, employee_id: str, keep: bool) -> None:
    eid = _editable(session, employee_id)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        employee = await _employee(q, eid, lock=True)
        if employee is None or employee["proposed_steps"] is None:
            return
        if keep:
            await q.execute("UPDATE employees SET steps = proposed_steps, proposed_steps = NULL, proposal_note = '',"
                            " updated_at = clock_timestamp() WHERE workspace_id = %(ws)s AND id = %(id)s", id=eid)
            if employee["hire_step"] == "done":
                await activity.add(q, session, "employee.edited", target=f"{employee['name']}: call script",
                                   after=employee["proposal_note"])
        else:
            await q.execute("UPDATE employees SET proposed_steps = NULL, proposal_note = ''"
                            " WHERE workspace_id = %(ws)s AND id = %(id)s", id=eid)


# ------------------------------------------------------------------ going live


async def _readiness(q, eid, employee: dict, facts: list[dict], require_test_call: bool
                     ) -> tuple[set[str] | None, bool | None]:
    """The go-live checklist's inputs (dashboard/compose.py FACT_TOPICS): the topics its enabled facts
    speak to, and whether the owner has had a test call with it (None: test calls are off). (None, None)
    for an employee that has gone live before: the checklist holds back only the first go-live."""
    if employee.get("live_version_id") is not None:
        return None, None
    topics: set[str] = set()
    for fact in facts:
        if fact.get("enabled", True):
            topics |= {fact.get("topic") or ""} | drafting.topics_in(fact.get("text") or "")
    tested = None
    if require_test_call:
        tested = (await q.one(
            "SELECT count(*) AS n FROM test_calls WHERE workspace_id = %(ws)s AND employee_id = %(id)s"
            " AND ended_at IS NOT NULL AND seconds >= %(secs)s"
            " AND jsonb_array_length(coalesce(transcript->'turns', '[]'::jsonb)) > 0",
            id=eid, secs=compose.TEST_CALL_SECONDS))["n"] > 0
    return topics, tested


async def _composed(q, eid, *, ready_checks: bool = False, require_test_call: bool = False
                    ) -> tuple[dict, dict, list[dict]]:
    """(the employee, its version settings and prompt, its enabled facts); Refused if not ready.
    `ready_checks`: going live, so the go-live checklist applies (its first go-live only); a test
    call's draft is composed without it."""
    employee = await _employee(q, eid, lock=True)
    if employee is None:
        raise Refused("No such employee in this workspace.")
    workspace = await q.one("SELECT name, city, pipeline, instructions, price_policy, profile, offer_label, offer_fields,"
                            " industry FROM workspaces WHERE id = %(ws)s")
    workspace = {**workspace, **business.offer_setup(workspace)}
    fields = await q.all("SELECT key, label, ask, required, noted FROM employee_fields WHERE workspace_id = %(ws)s"
                         " AND employee_id = %(id)s ORDER BY position, key", id=eid)
    # The Pipeline's batches (25 Dec 2026) are the workspace's, spoken of only by its employees on the placement job
    # (29 Dec 2026): a solar or clinic employee in a Pipeline workspace never offers a course.
    batches = (await q.all("SELECT course, starts_on, timing, mode, seats_total, seats_left, note FROM pipeline_batches"
                           " WHERE workspace_id = %(ws)s ORDER BY starts_on, course")
               if workspace["pipeline"] and employee["job_type"] == compose.PLACEMENT_JOB else [])
    facts = await q.all("SELECT id, topic, text, enabled, expires_on, source_id FROM facts WHERE workspace_id = %(ws)s"
                        " AND employee_id = %(id)s AND enabled ORDER BY position, created_at", id=eid)
    files = await q.all("SELECT id, kind, approved_at FROM knowledge_sources WHERE workspace_id = %(ws)s"
                        " AND employee_id = %(id)s AND kind = 'file'", id=eid)
    # Only what reaches calls is frozen into the version: not a fact past its valid-until day, nor one with a price
    # for an employee that never says prices (29 Dec 2026, dashboard/knowledge_health.py).
    facts = knowledge_health.on_calls(facts, prices.policy_of(employee["price_policy"], workspace["price_policy"]),
                                      knowledge_health.today(),
                                      knowledge_health.unapproved_ids(files, employee["live_version_id"] is not None))
    topics, tested = (await _readiness(q, eid, employee, facts, require_test_call) if ready_checks
                      else (None, None))
    # What the business offers (30 Dec 2026): approved, for every employee or for this one.
    offerings = await q.all("SELECT name, category, description, details, status FROM offerings WHERE workspace_id = %(ws)s"
                            " AND status = 'approved' AND (employee_id IS NULL OR employee_id = %(id)s)"
                            " ORDER BY position, created_at", id=eid)
    try:
        settings, prompt = compose.compose(employee, fields, workspace, len(facts), topics=topics, tested=tested,
                                           batches=batches, offerings=offerings)
    except compose.NotReady as exc:
        raise Refused(str(exc)) from None
    return employee, {"settings": settings, "prompt": prompt}, facts


# What a version keeps of the draft, to put it back with discard(): the employee's own settings, its
# details to collect and its facts, exactly as they were when it was published.
SNAPSHOT_SQL = (
    "SELECT (SELECT jsonb_build_object('name', e.name, 'business_name', e.business_name, 'opening_line', e.opening_line,"
    "   'languages', to_jsonb(e.languages), 'voice', e.voice, 'steps', e.steps, 'never_say', to_jsonb(e.never_say),"
    "   'script_strictness', e.script_strictness, 'script_style', e.script_style, 'unknown_action', e.unknown_action,"
    "   'service_areas', to_jsonb(e.service_areas), 'instructions', e.instructions)"
    "  FROM employees e WHERE e.workspace_id = %(ws)s AND e.id = %(id)s) AS employee,"
    " (SELECT coalesce(jsonb_agg(to_jsonb(f) ORDER BY f.position, f.key), '[]'::jsonb) FROM employee_fields f"
    "  WHERE f.workspace_id = %(ws)s AND f.employee_id = %(id)s) AS fields,"
    " (SELECT coalesce(jsonb_agg(to_jsonb(x) ORDER BY x.position, x.created_at), '[]'::jsonb) FROM facts x"
    "  WHERE x.workspace_id = %(ws)s AND x.employee_id = %(id)s) AS facts")


async def discard(db: Database, session: Session, employee_id: str, ip: str | None, version: int | None = None) -> int:
    """Puts the draft back to the live version: the employee's settings, its details to collect and its
    facts as they were when it was published (not its booking hours: they apply at once and are not part of a
    version); what was added since is removed, what was removed comes back. Returns the version's number. Refused for a version published before versions kept a copy."""
    eid = _editable(session, employee_id)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        employee = await _employee(q, eid, lock=True)
        if employee is None:
            raise Refused("No such employee in this workspace.")
        # `version`: an earlier version to go back to (30 Dec 2026, phase 5): its copy becomes the draft, to publish
        # as the next version; none, the live one (Discard changes).
        if version is not None and employee["live_version_id"]:
            live = await q.one("SELECT n, published_at, snapshot FROM employee_versions WHERE workspace_id = %(ws)s"
                               " AND employee_id = %(id)s AND n = %(n)s", id=eid, n=version)
            if live is None:
                raise Refused("No such version.")
        else:
            live = await q.one("SELECT n, published_at, snapshot FROM employee_versions WHERE workspace_id = %(ws)s"
                               " AND id = %(v)s", v=employee["live_version_id"]) if employee["live_version_id"] else None
        if live is None:
            raise Refused("Only an employee that has gone live has a version to go back to.")
        if not live["snapshot"]:
            raise Refused(f"Version {live['n']} was published before changes could be discarded. Publish once more, "
                          "and Discard will work for the changes after it.")
        snap = live["snapshot"]
        await q.execute(
            "UPDATE employees e SET name = r.name, business_name = r.business_name, opening_line = r.opening_line,"
            " languages = r.languages, voice = r.voice, steps = r.steps, never_say = r.never_say,"
            " script_strictness = r.script_strictness, script_style = r.script_style, unknown_action = r.unknown_action,"
            " service_areas = r.service_areas, instructions = coalesce(r.instructions, e.instructions), proposed_steps = NULL, proposal_note = '', draft_clean_at = clock_timestamp()"
            " FROM jsonb_populate_record(NULL::employees, %(emp)s::jsonb) r WHERE e.workspace_id = %(ws)s AND e.id = %(id)s",
            id=eid, emp=json.dumps(snap["employee"]))
        await q.execute("DELETE FROM employee_fields WHERE workspace_id = %(ws)s AND employee_id = %(id)s", id=eid)
        await q.execute("INSERT INTO employee_fields SELECT (jsonb_populate_record(NULL::employee_fields,"
                        " jsonb_build_object('noted', false) || x)).*"  # a version from before 0067 has no 'noted'
                        " FROM jsonb_array_elements(%(rows)s::jsonb) x WHERE x->>'workspace_id' = %(ws)s::text", rows=json.dumps(snap["fields"]))
        ids = [f["id"] for f in snap["facts"]]
        await q.execute("DELETE FROM facts WHERE workspace_id = %(ws)s AND employee_id = %(id)s AND NOT (id::text = ANY(%(ids)s))",
                        id=eid, ids=ids)
        await q.execute(
            "UPDATE facts f SET topic = r.topic, text = r.text, keywords = r.keywords, pinned = r.pinned, enabled = r.enabled,"
            " flagged = r.flagged, flag_reason = r.flag_reason, fact_key = r.fact_key, source_note = r.source_note,"
            " position = r.position, source_kind = r.source_kind, source_quote = r.source_quote, edited = r.edited"
            " FROM (SELECT (jsonb_populate_record(NULL::facts, x)).* FROM jsonb_array_elements(%(rows)s::jsonb) x) r"
            " WHERE f.workspace_id = %(ws)s AND f.employee_id = %(id)s AND f.id = r.id",
            id=eid, rows=json.dumps(snap["facts"]))
        # A fact deleted since comes back (with its source and author only if they still exist).
        await q.execute(
            "INSERT INTO facts SELECT (jsonb_populate_record(NULL::facts, jsonb_set(jsonb_set(x, '{source_id}',"
            "   coalesce((SELECT to_jsonb(s.id) FROM knowledge_sources s WHERE s.workspace_id = %(ws)s"
            "     AND s.id::text = x->>'source_id'), 'null'::jsonb)), '{created_by}',"
            "   coalesce((SELECT to_jsonb(u.id) FROM users u WHERE u.id::text = x->>'created_by'), 'null'::jsonb)))).*"
            " FROM jsonb_array_elements(%(rows)s::jsonb) x"
            " WHERE NOT EXISTS (SELECT 1 FROM facts f WHERE f.workspace_id = %(ws)s AND f.id::text = x->>'id')",
            rows=json.dumps(snap["facts"]))
        # A question answered by a fact that is gone is waiting for an answer again.
        await q.execute("UPDATE fact_gaps SET status = 'open' WHERE workspace_id = %(ws)s AND employee_id = %(id)s"
                        " AND status = 'answered' AND fact_id IS NULL", id=eid)
        if version is not None:  # an earlier version: a change to publish, unlike Discard
            await q.execute("UPDATE employees SET updated_at = clock_timestamp() + interval '1 millisecond',"
                            " draft_clean_at = NULL WHERE workspace_id = %(ws)s AND id = %(id)s", id=eid)
        await activity.add(q, session, "employee.restored" if version is not None else "employee.discarded",
                           target=employee["name"], after=f"back to version {live['n']}", ip=ip)
    return live["n"]


async def publish(db: Database, session: Session, employee_id: str, ip: str | None, *,
                  recorder: Recorder | None = None, meter: Meter | None = None,
                  require_test_call: bool = False) -> int:
    """Freezes the employee as a new version and makes it the live one; returns its number.
    Refused, saying what is missing, if it is not ready. With a recorder, the version names
    its greeting clip, recorded first (outside the transaction) if its line or voice is new."""
    eid = _editable(session, employee_id)
    clip = ""
    if recorder is not None and recorder.mode != "off":
        async with db.workspace(session.workspace_id, session.user_id) as q:
            _, version, _ = await _composed(q, eid, ready_checks=True, require_test_call=require_test_call)
        try:
            clip = await recorder.clip_for(eid, version["settings"], meter)
        except (LimitReached, ClipError) as exc:
            raise Refused(str(exc)) from None
    async with db.workspace(session.workspace_id, session.user_id) as q:
        employee, version, facts = await _composed(q, eid, ready_checks=True, require_test_call=require_test_call)
        settings, prompt = version["settings"], version["prompt"]
        if recorder is not None and recorder.mode != "off":
            try:
                path, stored = recorder.paths(eid, settings)
            except ClipError as exc:  # its voice became one that can't be recorded meanwhile
                raise Refused(str(exc)) from None
            if stored != clip or not path.exists():  # changed while its greeting was recorded
                raise Refused("The employee changed while it was being published. Publish again.")
        n = (await q.one("SELECT coalesce(max(n), 0) + 1 AS n FROM employee_versions WHERE workspace_id = %(ws)s"
                         " AND employee_id = %(id)s", id=eid))["n"]
        # With no clip (GREETING_CLIPS=off), routing (ROUTING=db) answers its number with the
        # EMPLOYEE fallback.
        snapshot = await q.one(SNAPSHOT_SQL, id=eid)
        row = await q.one("INSERT INTO employee_versions (workspace_id, employee_id, n, settings, system_prompt,"
                          " fact_ids, greeting_clip, published_by, snapshot) VALUES (%(ws)s, %(id)s, %(n)s, %(settings)s,"
                          " %(prompt)s, %(facts)s, %(clip)s, %(user)s, %(snapshot)s::jsonb) RETURNING id, published_at",
                          id=eid, n=n, settings=json.dumps(settings), prompt=prompt,
                          facts=[f["id"] for f in facts], clip=clip, user=session.user_id,
                          snapshot=json.dumps({k: snapshot[k] for k in ("employee", "fields", "facts")}))
        await q.execute("UPDATE employees SET live_version_id = %(version)s, hire_step = 'done', updated_at = %(at)s,"
                        " status = CASE WHEN status = 'paused' THEN 'paused' ELSE 'live' END"
                        " WHERE workspace_id = %(ws)s AND id = %(id)s", version=row["id"], at=row["published_at"],
                        id=eid)
        if employee["live_version_id"] is None:  # its first go-live: the documents read while hiring are approved
            await q.execute("UPDATE knowledge_sources SET approved_at = now(), approved_by = %(user)s"
                            " WHERE workspace_id = %(ws)s AND employee_id = %(id)s AND kind = 'file'"
                            " AND approved_at IS NULL", id=eid, user=session.user_id)
        await activity.add(q, session, "employee.live" if n == 1 else "employee.published", target=employee["name"],
                           after=f"version {n}", ip=ip)
    return n


async def approve_document(db: Database, session: Session, employee_id: str, source_id: str, approve: bool,
                           ip: str | None = None) -> None:
    """An uploaded document approved (its facts may reach calls at the next publish) or taken back."""
    eid = _editable(session, employee_id)
    sid = _uuid(source_id)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        doc = await q.one("SELECT filename, approved_at FROM knowledge_sources WHERE workspace_id = %(ws)s"
                          " AND employee_id = %(id)s AND id = %(s)s AND kind = 'file'", id=eid, s=sid) if sid else None
        if doc is None:
            raise Refused("No such document for this employee.")
        if (doc["approved_at"] is not None) == approve:
            return
        await q.execute("UPDATE knowledge_sources SET approved_at = CASE WHEN %(a)s THEN now() END,"
                        " approved_by = CASE WHEN %(a)s THEN %(user)s::uuid END"
                        " WHERE workspace_id = %(ws)s AND id = %(s)s", s=sid, a=approve, user=session.user_id)
        await _touch(q, eid)
        await activity.add(q, session, "document.approved" if approve else "document.unapproved",
                           target=doc["filename"], ip=ip)


async def set_status(db: Database, session: Session, employee_id: str, status: str, ip: str | None) -> None:
    eid = _editable(session, employee_id)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        employee = await _employee(q, eid, lock=True)
        if employee is None or employee["live_version_id"] is None:
            raise Refused("Only an employee that has gone live can be paused or resumed.")
        if employee["status"] == status:
            return
        await q.execute("UPDATE employees SET status = %(status)s WHERE workspace_id = %(ws)s AND id = %(id)s",
                        status=status, id=eid)
        await activity.add(q, session, "employee.paused" if status == "paused" else "employee.resumed",
                           target=employee["name"], ip=ip)


async def deletion(db: Database, session: Session, employee_id: str) -> dict | None:
    """What deleting an employee would remove and keep, for the confirmation page; None if
    there is no such employee here."""
    eid = _editable(session, employee_id)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        employee = await _employee(q, eid)
        if employee is None:
            return None
        number = await q.one("SELECT e164, status FROM phone_numbers WHERE workspace_id = %(ws)s AND employee_id = %(id)s"
                             " ORDER BY status <> 'active', created_at LIMIT 1", id=eid)
        kept = await q.one("SELECT (SELECT count(*) FROM calls WHERE workspace_id = %(ws)s AND employee_id = %(id)s) AS calls,"
                           " (SELECT count(*) FROM leads WHERE workspace_id = %(ws)s AND employee_id = %(id)s) AS leads",
                           id=eid)
        facts = await q.one("SELECT count(*) AS n FROM facts WHERE workspace_id = %(ws)s AND employee_id = %(id)s", id=eid)
    # Answering calls: published, not paused, on an active number. A ready one (no number) can go.
    live = (employee["status"] == "live" and employee["live_version_id"] is not None
            and number is not None and number["status"] == "active")
    return {"employee": employee, "live": live, "draft": employee["live_version_id"] is None,
            "number": number["e164"] if number else "", "calls": kept["calls"], "leads": kept["leads"],
            "facts": facts["n"]}


async def delete(db: Database, session: Session, employee_id: str, ip: str | None) -> str:
    """Deletes an employee that is not answering calls (a draft, a paused one, or one with no
    active phone number), with its versions, knowledge and facts. Its calls and leads stay,
    without its name; its phone number, if it had one, is freed. Logged. Returns its name ("" if it was already gone)."""
    eid = _editable(session, employee_id)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        employee = await _employee(q, eid, lock=True)
        if employee is None:
            return ""
        answering = await q.one("SELECT 1 AS yes FROM phone_numbers WHERE workspace_id = %(ws)s"
                                " AND employee_id = %(id)s AND status = 'active' LIMIT 1", id=eid)
        if employee["status"] == "live" and employee["live_version_id"] is not None and answering:
            raise Refused(f"{employee['name']} is answering calls. Pause {employee['name']} first, then delete.")
        await q.execute("DELETE FROM employees WHERE workspace_id = %(ws)s AND id = %(id)s", id=eid)
        await activity.add(q, session, "employee.deleted" if employee["live_version_id"] is None
                           else "employee.removed", target=employee["name"], ip=ip)
    return employee["name"]


async def delete_draft(db: Database, session: Session, employee_id: str, ip: str | None) -> None:
    """The hire pages' "Discard this draft"."""
    await delete(db, session, employee_id, ip)
