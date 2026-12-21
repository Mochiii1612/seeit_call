"""Leads, conversations and the lead list's CSV, read under row-level security (dashboard/db.py).

A lead is a caller the employee spoke to: what they said about themselves (leads.fields, by
the employee's field keys), the call's outcome and whether the team has dealt with it (done).
Each lead has its call: when, how long, the transcript, the summary and the recording.
Written by the phone agent after each call (voice_agent/call_records.py).

A field the caller did not confirm when the agent read it back, or corrected, is marked "Check
this" (leads.field_checks, check_note): the name and area are what the speech recognition gets
wrong most. A caller who was only asking or not interested, and confirmed neither their name
nor their area, is not a lead at all; their call is under Conversations only.
"""

from __future__ import annotations

import re
import csv
import io
import json
import uuid
from datetime import datetime, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from dashboard import activity
from dashboard.auth import Session
from dashboard.db import Database
from voice_agent import campaign_script, templates
from voice_agent.style import LANGUAGE_NAMES

OUTCOMES = {"booked": "Booked", "call_back": "Call back", "just_asking": "Just asking",
            "not_interested": "Not interested", "wrong_number": "Wrong number",
            "no_credit": "Missed – no credit",  # no_credit: the busy line played (CREDITS=1, migrations/0012)
            "closed": "Missed – employee paused"}  # closed: the closed line played (migrations/0039); a call, never a lead
LIST_LIMIT = 200
LIST_FIELDS = 3  # the fields after the name shown as columns in the list
SEARCH_CHARS = 60
# Why a field is marked "Check this", by its leads.field_checks entry (voice_agent/details.py).
CHECK_NOTES = {"unconfirmed": "Not confirmed by the caller: it may be misheard",
               "corrected": "The caller corrected this on the call: it may still be misheard"}


def check_note(lead: dict | None, key: str) -> str:
    """Why `key` of `lead` needs checking, or "" if it does not (or the lead has no checks)."""
    if not lead or not (lead.get("fields") or {}).get(key):
        return ""
    return CHECK_NOTES.get((lead.get("field_checks") or {}).get(key, ""), "")


def outcome_label(code: str) -> str:
    return OUTCOMES.get(code, "Not noted")


def mask(phone: str) -> str:
    """+919800000567 -> +91 98••• ••567: enough to tell callers apart in a list."""
    if phone.startswith("+91") and len(phone) == 13:
        return f"+91 {phone[3:5]}••• ••{phone[-3:]}"
    return phone[:-4] + "••••" if len(phone) > 6 else phone


# An Indian mobile number as it turns up inside free text (a call's summary, a detail someone gave):
# +91 98765 43210, 98765-43210, 9876543210. Not inside a longer run of digits.
PHONE_IN_TEXT = re.compile(r"(?<!\d)(?:\+?91[\s-]?)?([6-9]\d{4})[\s-]?(\d{5})(?!\d)")


def mask_in_text(text: object) -> str:
    """The text with any mobile number in it masked like the lists mask them (+91 98••• ••210). A spreadsheet
    shouldn't carry in a summary what the page masks in its Phone column (21 Dec 2026)."""
    if text is None:
        return ""
    return PHONE_IN_TEXT.sub(lambda m: mask("+91" + m.group(1) + m.group(2)), str(text))


def pretty(phone: str) -> str:
    if phone.startswith("+91") and len(phone) == 13:
        return f"+91 {phone[3:8]} {phone[8:]}"
    return phone


def when(at: datetime | None, tz: ZoneInfo, now: datetime | None = None) -> str:
    """9:05 am today, Yesterday, 6 Dec, 6 Dec 2025."""
    if at is None:
        return ""
    now = (now or datetime.now(tz)).astimezone(tz)
    at = at.astimezone(tz)
    clock = f"{at:%I:%M}".lstrip("0") + f" {at:%p}".lower()
    if at.date() == now.date():
        return f"{clock} today"
    if at.date() == (now - timedelta(days=1)).date():
        return "Yesterday"
    return f"{at.day} {at:%b}" + ("" if at.year == now.year else f" {at.year}")


def length(seconds: int | None) -> str:
    if seconds is None:
        return ""
    minutes, s = divmod(int(seconds), 60)
    return f"{minutes} min {s} s" if minutes else f"{s} s"


SPAN_MATCH_S = (1.0, 1.5)  # an agent stretch starting this long before or after a reply's at_ms is its audio
CALLER_LEAD_S = 0.5  # a caller's turn lights at least this long before Sarvam finalised it ...
CALLER_MAX_S = 8.0  # ... and at most this long before
CALLER_GUESS_S = 2.0  # with no timeline: how long before its final a caller's turn lights


def play_starts(turns: list[dict], in_starts_at: float = 0.0,
                spans: list[tuple[float, float]] = ()) -> list[float]:
    """For the Conversation page's player: the second of the recording at which each turn begins.

    An agent turn's at_ms is about when its audio began; the timeline's stretch (spans) says
    exactly. A caller turn's at_ms is when Sarvam finalised their words, after they stopped
    talking, so it begins where the agent's audio before it ended (between CALLER_LEAD_S and
    CALLER_MAX_S before at_ms), or CALLER_GUESS_S before at_ms with no timeline. The recording's
    second 0 is the call's second in_starts_at. Never earlier than the turn before."""
    out: list[float] = []
    agent_end: float | None = None
    for turn in turns:
        at = max(0, int(turn.get("at_ms") or 0)) / 1000
        if turn.get("speaker") == "agent":
            span = next((s for s in spans if at - SPAN_MATCH_S[0] <= s[0] <= at + SPAN_MATCH_S[1]), None)
            start, agent_end = (span[0], span[1]) if span else (at, None)
        else:
            guess = agent_end if agent_end is not None else at - CALLER_GUESS_S
            start = min(max(guess, at - CALLER_MAX_S), at - CALLER_LEAD_S)
            agent_end = None
        start = max(0.0, start - in_starts_at)
        out.append(round(max(start, out[-1] if out else 0.0), 2))
    return out


def clock(ms: int) -> str:
    s = max(0, int(ms)) // 1000
    return f"{s // 60}:{s % 60:02d}"


def language(code: str) -> str:
    """"te-IN" or "te" -> "Telugu"; an unknown code as it is, in capitals."""
    code = (code or "").strip()
    return LANGUAGE_NAMES.get(code.split("-")[0].lower(), code.upper())


def _like(text: str) -> str:
    text = text.strip()[:SEARCH_CHARS]
    return "%" + text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


async def fields_of(q) -> list[dict]:
    """The workspace's detail fields, each key once, in its employees' order."""
    rows = await q.all("SELECT f.key, f.label FROM employee_fields f JOIN employees e ON e.id = f.employee_id"
                       " WHERE f.workspace_id = %(ws)s ORDER BY e.created_at, f.position")
    seen: dict[str, dict] = {}
    for row in rows:
        seen.setdefault(row["key"], row)
    return list(seen.values())


# The filters the Leads and Conversations lists take (and pass on to a call's page, so the list
# beside it is the same list): search, outcome, employee, a time range, the order, and for leads
# only the ones not marked done; for conversations, incoming or outgoing (dir, 14 Dec 2026), and
# only the calls that became leads (lead, the Calendar's "Became leads", 15 Dec 2026).
RANGES = {"": "Any time", "today": "Today", "7d": "Last 7 days", "30d": "Last 30 days", "90d": "Last 90 days"}
RANGE_DAYS = {"7d": 7, "30d": 30, "90d": 90}
SORTS = {"": "Newest first", "oldest": "Oldest first", "name": "Name, A to Z"}
DIRECTIONS = {"": "Incoming and outgoing", "in": "Incoming", "out": "Outgoing"}
# Leads only (17 Dec 2026, the Leads page as designed): the stage tabs (All, New, Follow-up, Booked,
# Closed) and a place a lead gave (area), matched on any of the workspace's place fields.
STAGES = {"": "All leads", "new": "New", "follow": "Follow-up", "booked": "Booked", "closed": "Closed"}
NEW_DAYS = 7  # a lead is New for this long, and the stat cards compare this many days with the ones before
FILTERS = ("q", "outcome", "employee", "range", "sort", "open", "dir", "lead", "stage", "area")
NO_FILTERS = dict.fromkeys(FILTERS, "")


def filters_of(params) -> dict:
    """The list filters in a query string or form, each checked: anything unknown is dropped."""
    get = params.get
    employee = (get("employee") or "").strip()
    try:
        employee = str(uuid.UUID(employee)) if employee else ""
    except ValueError:
        employee = ""
    return {"q": (get("q") or "").strip()[:SEARCH_CHARS],
            "outcome": get("outcome") if get("outcome") in OUTCOMES else "",
            "employee": employee,
            "range": get("range") if get("range") in RANGES else "",
            "sort": get("sort") if get("sort") in SORTS else "",
            "open": "1" if get("open") == "1" else "",
            "dir": get("dir") if get("dir") in DIRECTIONS else "",
            "lead": "1" if get("lead") == "1" else "",
            "stage": get("stage") if get("stage") in STAGES else "",
            "area": " ".join((get("area") or "").split())[:SEARCH_CHARS]}


def since(range_key: str, tz: ZoneInfo, now: datetime | None = None) -> datetime | None:
    """The start of a time range in the workspace's time zone: Today from midnight, the last N
    days from midnight N-1 days ago; None for any time."""
    if range_key not in RANGE_DAYS and range_key != "today":
        return None
    midnight = (now or datetime.now(tz)).astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    return midnight - timedelta(days=RANGE_DAYS.get(range_key, 1) - 1)


def filtered(filters: dict) -> bool:
    """Whether a list is narrowed (the order alone does not narrow it)."""
    return any(filters.get(k) for k in FILTERS if k != "sort")


async def lead_list(db: Database, session: Session, filters: dict | None = None, *, tz: ZoneInfo | None = None,
                    limit: int = LIST_LIMIT) -> dict:
    """The leads that pass `filters` (filters_of), newest first unless sorted otherwise, with the
    columns to show, the workspace's totals for the stat cards and this week's counts."""
    f = {**NO_FILTERS, **(filters or {})}
    start = since(f["range"], tz or ZoneInfo("Asia/Kolkata"))
    order = {"oldest": "coalesce(c.started_at, l.created_at) ASC",
             "name": "lower(nullif(l.fields->>'name', '')) ASC NULLS LAST, coalesce(c.started_at, l.created_at) DESC"
             }.get(f["sort"], "coalesce(c.started_at, l.created_at) DESC")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        fields = await fields_of(q)
        places = place_keys(fields)
        rows = await q.all(
            "SELECT l.id, l.call_id, l.wa_chat_id, l.caller_number, l.fields, l.field_checks, l.outcome, l.done,"
            " l.created_at, l.callback_at, l.employee_id, e.name AS employee_name, e.voice AS employee_voice,"
            " e.template_key,"
            " coalesce(c.summary, w.summary) AS summary, c.started_at, c.duration_s, c.language,"
            " c.recording_path IS NOT NULL AND c.recording_path <> '' AS has_recording"
            " FROM leads l LEFT JOIN calls c ON c.id = l.call_id"
            " LEFT JOIN whatsapp_chats w ON w.workspace_id = l.workspace_id AND w.id = l.wa_chat_id"
            " LEFT JOIN employees e ON e.workspace_id = l.workspace_id AND e.id = l.employee_id"
            " WHERE l.workspace_id = %(ws)s AND (%(outcome)s = '' OR l.outcome = %(outcome)s)" + SHOWN_L +
            " AND (%(search)s = '' OR l.caller_number ILIKE %(like)s OR l.fields::text ILIKE %(like)s"
            "      OR c.summary ILIKE %(like)s OR w.summary ILIKE %(like)s)"
            " AND (%(emp)s::uuid IS NULL OR l.employee_id = %(emp)s::uuid)"
            " AND (%(start)s::timestamptz IS NULL OR coalesce(c.started_at, l.created_at) >= %(start)s::timestamptz)"
            " AND (NOT %(open)s OR NOT l.done)"
            " AND (%(stage)s = '' OR (%(stage)s = 'new' AND l.created_at >= %(new_since)s)"
            "      OR (%(stage)s = 'follow' AND l.outcome = 'call_back' AND NOT l.done)"
            "      OR (%(stage)s = 'booked' AND l.outcome = 'booked') OR (%(stage)s = 'closed' AND l.done))"
            " AND (%(area)s = '' OR EXISTS (SELECT 1 FROM jsonb_each_text(l.fields) kv"
            "      WHERE kv.key = ANY(%(places)s) AND lower(kv.value) = lower(%(area)s)))"
            f" ORDER BY {order} LIMIT %(limit)s",
            outcome=f["outcome"], search=f["q"], like=_like(f["q"]), emp=f["employee"] or None, start=start,
            open=bool(f["open"]), limit=limit, stage=f["stage"], area=f["area"], places=places,
            new_since=datetime.now(tz or ZoneInfo("Asia/Kolkata")) - timedelta(days=NEW_DAYS))
        week = await q.all("SELECT outcome, count(*) AS n FROM leads WHERE workspace_id = %(ws)s" + SHOWN +
                           " AND created_at > now() - interval '7 days' GROUP BY outcome")
        totals = await q.one(
            "SELECT count(*) AS total, count(*) FILTER (WHERE outcome = 'booked') AS booked,"
            " count(*) FILTER (WHERE outcome = 'call_back' AND NOT done) AS call_back,"
            " count(*) FILTER (WHERE NOT done) AS open FROM leads WHERE workspace_id = %(ws)s" + SHOWN)
        employees = await q.all("SELECT id, name FROM employees WHERE workspace_id = %(ws)s AND hire_step = 'done'"
                                " ORDER BY created_at")
    counts = {row["outcome"]: row["n"] for row in week}
    return {"leads": rows, "columns": [f for f in fields if f["key"] != "name"][:LIST_FIELDS],
            "all_fields": fields, "week_total": sum(counts.values()), "week": counts, "totals": totals,
            "employees": employees, "limited": len(rows) >= limit}


async def conversation(db: Database, session: Session, call_id: str) -> dict | None:
    """One call: its row, transcript, lead (if the caller spoke), fields, and who answered."""
    try:
        call_uuid = uuid.UUID(call_id)
    except ValueError:
        return None
    async with db.workspace(session.workspace_id, session.user_id) as q:
        call = await q.one(f"SELECT c.*, e.name AS employee_name, e.voice AS employee_voice, {WHY_CALLED} AS why_called,"
                           " o.appointment_at,"
                           " g.kind AS campaign_kind, g.script AS campaign_script, g.name AS campaign_name,"
                           " g.id AS campaign_id"
                           " FROM calls c LEFT JOIN employees e ON e.id = c.employee_id"
                           " LEFT JOIN outbound_calls o ON o.workspace_id = c.workspace_id AND o.result_call_id = c.id"
                           " LEFT JOIN campaigns g ON g.workspace_id = o.workspace_id AND g.id = o.campaign_id"
                           " WHERE c.workspace_id = %(ws)s AND c.id = %(id)s", id=call_uuid)
        if call is None:
            return None
        turns = await q.all("SELECT n, speaker, text, language, at_ms, interrupted, guards FROM transcript_turns"
                            " WHERE workspace_id = %(ws)s AND call_id = %(id)s ORDER BY n", id=call_uuid)
        lead = await q.one("SELECT * FROM leads WHERE workspace_id = %(ws)s AND call_id = %(id)s", id=call_uuid)
        asked = await q.all("SELECT turn_n FROM unanswered_questions WHERE workspace_id = %(ws)s AND call_id = %(id)s",
                            id=call_uuid)
        fields = await fields_of(q) + campaign_fields(call)
        charged = await q.one("SELECT -amount_paise AS paise, note FROM credit_ledger WHERE workspace_id = %(ws)s"
                              " AND call_id = %(id)s AND kind = 'call_charge'", id=call_uuid)
    unanswered = {row["turn_n"] for row in asked}
    for turn in turns:
        turn["clock"] = clock(turn["at_ms"])
        if turn["speaker"] == "agent" and turn["interrupted"]:
            turn["note"] = ("The caller talked over this; it stopped and listened" if turn["text"]
                            else "The caller talked over this before it began; it stopped and listened")
        elif turn["n"] in unanswered:
            turn["note"] = "It had no fact for this, so it said it didn't know"
        else:
            turn["note"] = ""
    return {"call": call, "turns": turns, "lead": lead, "fields": fields, "charge": charge_of(charged)}


def campaign_fields(call: dict) -> list[dict]:
    """A campaign call's questions, as fields: its lead's answers are campaign_q1... (voice_agent/outbound.py
    campaign_details), labelled with the campaign's questions as they are now."""
    if not call.get("campaign_kind"):
        return []
    script = campaign_script.from_json(call.get("campaign_script") or {}, call["campaign_kind"])
    return [{"key": f"campaign_q{n}", "label": q} for n, q in enumerate(script.questions, 1)]


AT_COST = ", at cost"  # the end of an at-cost call_charge's note (voice_agent/call_records.py)


def charge_of(row: dict | None) -> dict | None:
    """What the workspace was charged for a call (its call_charge row): rupees and what for, e.g.
    "1 min 35 s, Starter voice at ₹5 a minute". With billing at cost, the total the call took from
    the credit and its length and voice, never its parts: our costs by provider and margin stay admin
    only (call_finance). None if it was not charged."""
    if row is None:
        return None
    what = (row["note"] or "").removeprefix("Call, ")
    return {"rupees": row["paise"] / 100, "what": what.removesuffix(AT_COST), "at_cost": what.endswith(AT_COST)}


async def set_done(db: Database, session: Session, call_id: str, done: bool, ip: str | None) -> bool:
    """Marks the call's lead done (or not); logged. False if there is no such lead, or the
    user may not (viewers only look)."""
    if not session.can("owner", "manager"):
        return False
    try:
        call_uuid = uuid.UUID(call_id)
    except ValueError:
        return False
    async with db.workspace(session.workspace_id, session.user_id) as q:
        lead = await q.one("SELECT id, done, caller_number, fields FROM leads WHERE workspace_id = %(ws)s"
                           " AND call_id = %(id)s FOR UPDATE", id=call_uuid)
        if lead is None:
            return False
        if lead["done"] == done:
            return True
        await q.execute("UPDATE leads SET done = %(done)s, done_at = CASE WHEN %(done)s THEN now() END,"
                        " done_by = CASE WHEN %(done)s THEN %(user)s::uuid END"
                        " WHERE workspace_id = %(ws)s AND id = %(id)s", done=done, user=session.user_id, id=lead["id"])
        name = (lead["fields"] or {}).get("name") or mask(lead["caller_number"])
        await activity.add(q, session, "lead.done" if done else "lead.reopened", target=name, ip=ip)
    return True


async def move_callback(db: Database, session: Session, call_id: str, at: datetime, ip: str | None) -> bool:
    """Moves the call's lead's call-back to `at` (Home's Snooze and Reschedule); logged. False if
    there is no such lead, or the user may not."""
    if not session.can("owner", "manager"):
        return False
    try:
        call_uuid = uuid.UUID(call_id)
    except ValueError:
        return False
    async with db.workspace(session.workspace_id, session.user_id) as q:
        lead = await q.one("SELECT id, caller_number, fields FROM leads WHERE workspace_id = %(ws)s"
                           " AND call_id = %(id)s FOR UPDATE", id=call_uuid)
        if lead is None:
            return False
        await q.execute("UPDATE leads SET callback_at = %(at)s WHERE workspace_id = %(ws)s AND id = %(id)s",
                        at=at, id=lead["id"])
        name = (lead["fields"] or {}).get("name") or mask(lead["caller_number"])
        await activity.add(q, session, "lead.edited", target=name, after="call-back time", ip=ip)
    return True


async def move_callbacks(db: Database, session: Session, since: datetime, until: datetime, at: datetime,
                         ip: str | None) -> int | None:
    """Moves every call-back not done and due between `since` and `until` to `at` (Home's
    "Reschedule all"); logged once. How many moved; None if the user may not."""
    if not session.can("owner", "manager"):
        return None
    async with db.workspace(session.workspace_id, session.user_id) as q:
        moved = await q.all("UPDATE leads SET callback_at = %(at)s WHERE workspace_id = %(ws)s AND NOT done"
                            " AND callback_at >= %(a)s AND callback_at < %(b)s RETURNING id", at=at, a=since, b=until)
        if moved:
            await activity.add(q, session, "lead.edited", target=f"{len(moved)} stale call-backs",
                               after="call-back time", ip=ip)
    return len(moved)


# Not leads (17 Dec 2026, the owner's word): a wrong number or someone not interested is a call,
# not a lead. Such calls are only in Conversations; the agent no longer makes them leads
# (voice_agent/call_records.is_lead), and the Leads page, its cards and counts leave out the ones
# made before (and a campaign's, kept for its answers).
NOT_LEADS = ("wrong_number", "not_interested")
SHOWN = " AND coalesce(outcome, '') NOT IN ('wrong_number', 'not_interested')"
SHOWN_L = SHOWN.replace("coalesce(outcome", "coalesce(l.outcome")
EDITABLE_OUTCOMES = ("booked", "call_back", "just_asking", "not_interested", "wrong_number")
FIELD_CHARS = 200


def callback_from(text: str, tz: ZoneInfo) -> tuple[datetime | None, bool]:
    """A datetime-local value ("2026-12-15T10:30") in the workspace's time zone; (None, True) when
    empty, (None, False) when it can't be read."""
    text = (text or "").strip()
    if not text:
        return None, True
    try:
        return datetime.fromisoformat(text).replace(tzinfo=tz), True
    except ValueError:
        return None, False


async def edit_lead(db: Database, session: Session, call_id: str, form: dict, tz: ZoneInfo,
                    ip: str | None) -> str:
    """The lead's details, outcome and call-back time as the owner corrected them; "" when saved,
    else why not. The call and what was said are never changed."""
    if not session.can("owner", "manager"):
        return "Only the owner or a manager can change a lead."
    try:
        call_uuid = uuid.UUID(call_id)
    except ValueError:
        return "No such lead."
    outcome = form.get("lead_outcome", "")
    callback, readable = callback_from(form.get("lead_callback_at", ""), tz)
    if not readable:
        return "That call-back time couldn't be read. Pick a date and a time."
    async with db.workspace(session.workspace_id, session.user_id) as q:
        lead = await q.one("SELECT id, fields, outcome, callback_at, calendar_state FROM leads"
                           " WHERE workspace_id = %(ws)s AND call_id = %(id)s FOR UPDATE", id=call_uuid)
        if lead is None:
            return "No such lead."
        # One of the five, or what the call already noted (none, or out of credit), kept as it was.
        if outcome not in EDITABLE_OUTCOMES:
            if outcome != (lead["outcome"] or ""):
                return "Choose what came of the call."
            outcome = lead["outcome"]
        keys = [f["key"] for f in await fields_of(q)] + [k for k in (lead["fields"] or {}) if k]
        fields = dict(lead["fields"] or {})
        for key in dict.fromkeys(keys):
            if f"field_{key}" in form:
                value = " ".join(form[f"field_{key}"].split())[:FIELD_CHARS]
                if value:
                    fields[key] = value
                else:
                    fields.pop(key, None)
        changed = [k for k in set(fields) | set(lead["fields"] or {}) if fields.get(k) != (lead["fields"] or {}).get(k)]
        moved = callback != lead["callback_at"]
        # A corrected detail is checked now: its "Check this" goes.
        await q.execute("UPDATE leads SET fields = %(fields)s::jsonb, outcome = %(outcome)s, callback_at = %(cb)s,"
                        " field_checks = field_checks - %(changed)s::text[]"
                        " WHERE workspace_id = %(ws)s AND id = %(id)s",
                        id=lead["id"], fields=json.dumps(fields, ensure_ascii=False), outcome=outcome,
                        cb=callback, changed=changed)
        what = [w for w, did in (("details", changed), ("outcome", outcome != lead["outcome"]),
                                 ("call-back time", moved)) if did]
        if what:
            await activity.add(q, session, "lead.edited", target=fields.get("name") or "a lead",
                               after=", ".join(what), ip=ip)
    return ""


async def delete_lead(db: Database, session: Session, call_id: str, ip: str | None) -> bool:
    """Deletes the call's lead (the call and its transcript stay), cancelling a callback still
    waiting for it; logged. False if there is none, or the user may not."""
    if not session.can("owner", "manager"):
        return False
    try:
        call_uuid = uuid.UUID(call_id)
    except ValueError:
        return False
    async with db.workspace(session.workspace_id, session.user_id) as q:
        lead = await q.one("SELECT id, fields, caller_number FROM leads WHERE workspace_id = %(ws)s"
                           " AND call_id = %(id)s FOR UPDATE", id=call_uuid)
        if lead is None:
            return False
        await q.execute("UPDATE outbound_calls SET status = 'cancelled', closed_at = now(), closed_by = %(user)s,"
                        " result = 'Its lead was deleted' WHERE workspace_id = %(ws)s AND lead_id = %(id)s"
                        " AND status = 'queued'", id=lead["id"], user=session.user_id)
        await q.execute("DELETE FROM leads WHERE workspace_id = %(ws)s AND id = %(id)s", id=lead["id"])
        await activity.add(q, session, "lead.deleted",
                           target=(lead["fields"] or {}).get("name") or mask(lead["caller_number"] or ""), ip=ip)
    return True


_CALLS_FROM = (" FROM calls c LEFT JOIN leads l ON l.call_id = c.id"
               " LEFT JOIN employees e ON e.workspace_id = c.workspace_id AND e.id = c.employee_id"
               " LEFT JOIN outbound_calls o ON o.workspace_id = c.workspace_id AND o.result_call_id = c.id")


def _calls_where(f: dict, start: datetime | None, end: datetime | None) -> tuple[str, dict]:
    """The WHERE of every list of calls (Conversations, a Calendar day, its hour counts): the
    filters `f` and the time span [start, end), either end open when None."""
    return ((" WHERE c.workspace_id = %(ws)s AND (%(outcome)s = '' OR c.outcome = %(outcome)s)"
             " AND (%(dir)s = '' OR c.direction = %(dir)s)"
             " AND (%(lead)s = '' OR l.id IS NOT NULL)"
             " AND (%(search)s = '' OR c.from_number ILIKE %(like)s OR c.summary ILIKE %(like)s"
             "      OR l.fields::text ILIKE %(like)s)"
             " AND (%(emp)s::uuid IS NULL OR c.employee_id = %(emp)s::uuid)"
             " AND (%(start)s::timestamptz IS NULL OR c.started_at >= %(start)s::timestamptz)"
             " AND (%(end)s::timestamptz IS NULL OR c.started_at < %(end)s::timestamptz)"),
            {"outcome": f["outcome"], "search": f["q"], "like": _like(f["q"]), "emp": f["employee"] or None,
             "start": start, "end": end, "dir": {"in": "inbound", "out": "outbound"}.get(f["dir"], ""),
             "lead": f.get("lead") or ""})


async def calls_list(db: Database, session: Session, filters: dict | None = None, *, tz: ZoneInfo | None = None,
                     limit: int = LIST_LIMIT, between: tuple[datetime, datetime] | None = None,
                     before: tuple[datetime, uuid.UUID] | None = None) -> list[dict]:
    """The calls that pass `filters` (filters_of; "open" does not apply), newest first unless
    sorted otherwise. With `between`, only the calls in that span (the Calendar's day: its range
    filter and order do not apply, it is always newest first), and with `before`, a (started_at, id)
    cursor, only those after it in that order: a page of a long day costs what the first does."""
    f = {**NO_FILTERS, **(filters or {})}
    if between:
        start, end = between
        order = "c.started_at DESC, c.id DESC"
    else:
        start, end = since(f["range"], tz or ZoneInfo("Asia/Kolkata")), None
        order = {"oldest": "c.started_at ASC",
                 "name": "lower(nullif(l.fields->>'name', '')) ASC NULLS LAST, c.started_at DESC"
                 }.get(f["sort"], "c.started_at DESC")
    where, params = _calls_where(f, start, end)
    if before:
        where += " AND (c.started_at, c.id) < (%(bt)s, %(bid)s)"
        params.update(bt=before[0], bid=before[1])
    async with db.workspace(session.workspace_id, session.user_id) as q:
        return await q.all(
            "SELECT c.id, c.from_number, c.started_at, c.duration_s, c.language, c.outcome, c.summary, c.employee_id,"
            " c.direction, e.name AS employee_name, l.fields->>'name' AS name, (l.id IS NOT NULL) AS lead,"
            f" {WHY_CALLED} AS why_called" + _CALLS_FROM + where + f" ORDER BY {order} LIMIT %(limit)s",
            **params, limit=limit)


async def calls_by_hour(db: Database, session: Session, filters: dict, between: tuple[datetime, datetime],
                        tz: ZoneInfo) -> dict[int, int]:
    """How many calls that pass `filters` began in each hour of `between` (the workspace's
    clock): the Calendar day's hour bar and its true totals, however many pages the list is."""
    where, params = _calls_where({**NO_FILTERS, **filters}, *between)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        rows = await q.all("SELECT extract(hour FROM c.started_at AT TIME ZONE %(tz)s)::int AS h, count(*) AS n"
                           + _CALLS_FROM + where + " GROUP BY 1", **params, tz=str(tz))
    return {r["h"]: r["n"] for r in rows}


# Why an outgoing call was made (14 Dec 2026), from its row in the callback queue (outbound_calls,
# migrations/0024): 'callback' (the caller asked to be called back), 'reminder' (of a booked
# visit, 0027) or 'test' (./deploy.sh outbound-test, 0028, which notes itself in consent_said).
# '' for an incoming call, or an outgoing one with no queue row.
WHY_CALLED = ("CASE WHEN o.id IS NULL THEN '' WHEN o.consent_said LIKE 'Test call%%' THEN 'test'"
              " ELSE o.purpose END")
WHY_CALLED_LABELS = {"callback": "a call back they asked for", "reminder": "a reminder of their visit",
                     "test": "a test call", "campaign": "a campaign call"}


def why_called(code: str) -> str:
    return WHY_CALLED_LABELS.get(code or "", "")


async def calls_summary(db: Database, session: Session, calls: list[dict]) -> dict:
    """The Conversations page's cards for the calls listed: how many, how many became leads,
    their average length, and (owners and managers) what they were charged."""
    lengths = [c["duration_s"] for c in calls if c["duration_s"] is not None]
    out = {"calls": len(calls), "leads": sum(1 for c in calls if c["lead"]),
           "average_s": round(sum(lengths) / len(lengths)) if lengths else None,
           "talk_s": sum(lengths), "charged": None}
    out["conversion"] = round(100 * out["leads"] / out["calls"]) if out["calls"] else None
    if session.can("owner", "manager") and calls:
        async with db.workspace(session.workspace_id, session.user_id) as q:
            row = await q.one("SELECT count(*) AS calls, coalesce(-sum(amount_paise), 0) AS paise FROM credit_ledger"
                              " WHERE workspace_id = %(ws)s AND kind = 'call_charge' AND call_id = ANY(%(ids)s)",
                              ids=[c["id"] for c in calls])
        out["charged"] = {"total": row["paise"] / 100, "calls": row["calls"]}
    return out


def list_query(source: str, filters: dict | None = None, day: str = "") -> str:
    """The query a call's page is opened with from a list, so its side list is that list:
    "?from=leads" and the filters from Leads; "?from=calendar&d=" and the filters from a Calendar
    day; the filters alone from Conversations."""
    params = ({"from": "leads"} if source == "leads" else
              {"from": "calendar", "d": day} if source == "calendar" and day else {})
    f = filters_of(filters or {})
    if source != "leads":
        f["open"] = f["stage"] = f["area"] = ""
    params.update({k: v for k, v in f.items() if v})
    return "?" + urlencode(params) if params else ""


def page_query(filters: dict, **changes: str) -> str:
    """A list page's own query string with some filters changed ("" removes one)."""
    f = {**filters_of(filters), **changes}
    params = {k: v for k, v in f.items() if v}
    return "?" + urlencode(params) if params else ""


async def side_list(db: Database, session: Session, source: str, filters: dict | None = None,
                    tz: ZoneInfo | None = None, between: tuple[datetime, datetime] | None = None) -> list[dict]:
    """The list beside a call's page (Conversations or Leads, as it was opened from, with that
    page's filters), each item {id, name, at, summary, outcome, duration_s}. Leads without a
    call are left out: they have no page to open."""
    if source == "leads":
        listing = await lead_list(db, session, filters, tz=tz)
        return [{"id": row["call_id"], "name": (row["fields"] or {}).get("name") or "Caller",
                 "at": row["started_at"] or row["created_at"], "summary": row["summary"] or "",
                 "outcome": row["outcome"] or "", "duration_s": row["duration_s"], "lead": True,
                 "named": bool((row["fields"] or {}).get("name"))}
                for row in listing["leads"] if row["call_id"]]
    return [{"id": row["id"], "name": row["name"] or mask(row["from_number"] or "") or "Unknown number",
             "at": row["started_at"], "summary": row["summary"] or "", "outcome": row["outcome"] or "",
             "duration_s": row["duration_s"], "lead": bool(row["lead"]), "named": bool(row["name"])}
            for row in await calls_list(db, session, filters, tz=tz, between=between if source == "calendar" else None)]


def neighbours(items: list[dict], call_id: str) -> tuple[dict | None, dict | None]:
    """(the newer call, the older call) beside `call_id` in a side list."""
    ids = [str(item["id"]) for item in items]
    if call_id not in ids:
        return None, None
    i = ids.index(call_id)
    return (items[i - 1] if i > 0 else None), (items[i + 1] if i + 1 < len(items) else None)


def _cell(value: object) -> str:
    """A CSV cell that a spreadsheet will not run as a formula."""
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in ("=", "+", "-", "@", "\t", "\r") else text


def csv_text(listing: dict, tz: ZoneInfo, full_numbers: bool = False) -> str:
    """The Leads download. Numbers are masked (the Phone column, and any number inside a detail or the
    summary) unless `full_numbers`: the owner's explicit, confirmed, logged request (web.py /leads-full.csv)."""
    out = io.StringIO()
    writer = csv.writer(out)
    fields = listing["all_fields"]
    shown = (lambda v: "" if v is None else str(v)) if full_numbers else mask_in_text
    writer.writerow(["When", "Phone"] + [f["label"] for f in fields] + ["Check this", "Outcome", "Summary", "Done"])
    for lead in listing["leads"]:
        at = (lead["started_at"] or lead["created_at"]).astimezone(tz)
        values = lead["fields"] or {}
        # The phone number is E.164 from the agent (+ and digits only), so it is written as it is.
        writer.writerow([f"{at:%Y-%m-%d %H:%M}", lead["caller_number"] if full_numbers else mask(lead["caller_number"] or "")]
                        + [_cell(shown(values.get(f["key"], ""))) for f in fields]
                        + [", ".join(f["label"] for f in fields if check_note(lead, f["key"]))]
                        + [outcome_label(lead["outcome"]) if lead["outcome"] else "", _cell(shown(lead["summary"] or "")),
                           "yes" if lead["done"] else "no"])
    return out.getvalue()


def calls_csv_text(calls: list[dict], tz: ZoneInfo, full_numbers: bool = False) -> str:
    """The Conversations (and a Calendar day's) download, masked the same way unless `full_numbers`."""
    out = io.StringIO()
    writer = csv.writer(out)
    shown = (lambda v: "" if v is None else str(v)) if full_numbers else mask_in_text
    writer.writerow(["When", "Phone", "Name", "Employee", "Length (s)", "Language", "Outcome", "Summary", "Direction"])
    for c in calls:
        writer.writerow([f"{c['started_at'].astimezone(tz):%Y-%m-%d %H:%M}", c["from_number"] if full_numbers else mask(c["from_number"] or ""),
                         _cell(shown(c["name"] or "")), _cell(c["employee_name"] or ""),
                         "" if c["duration_s"] is None else c["duration_s"],
                         language(c["language"]), outcome_label(c["outcome"]) if c["outcome"] else "",
                         _cell(shown(c["summary"] or "")),
                         "Outgoing" if c.get("direction") == "outbound" else "Incoming"])
    return out.getvalue()


async def today(db: Database, session: Session, tz: ZoneInfo) -> dict:
    """Home's counts: calls since midnight, leads since midnight, calls booked since midnight,
    call-backs not done yet, and callers missed since midnight: those who heard the busy line for
    want of credit (no_credit), the closed line because the employee was paused (closed), or the
    call-back line because a paid service failed (calls.failure)."""
    start = datetime.now(tz).replace(hour=0, minute=0, second=0, microsecond=0)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        calls = await q.one("SELECT count(*) AS n, count(*) FILTER (WHERE outcome IN ('no_credit', 'closed') OR failure <> '')"
                            " AS missed,"
                            " count(*) FILTER (WHERE outcome = 'booked') AS booked"
                            " FROM calls WHERE workspace_id = %(ws)s AND started_at >= %(start)s", start=start)
        new = await q.one("SELECT count(*) AS n FROM leads WHERE workspace_id = %(ws)s AND created_at >= %(start)s",
                          start=start)
        back = await q.one("SELECT count(*) AS n FROM leads WHERE workspace_id = %(ws)s AND outcome = 'call_back'"
                           " AND NOT done")
    return {"calls": calls["n"], "leads": new["n"], "call_back": back["n"], "missed": calls["missed"],
            "booked": calls["booked"]}


async def failing(db: Database, session: Session) -> dict | None:
    """Home's red warning, or None: the workspace's latest call failed because a paid service
    stopped serving the phone agent (calls.failure, e.g. "Sarvam credit exhausted"; written by
    the agent, voice_agent/failures.py). It shows until a call goes through again; `calls` is
    how many have failed since the last one that did, `since` when the first of them came in."""
    async with db.workspace(session.workspace_id, session.user_id) as q:
        last = await q.one("SELECT failure, started_at FROM calls WHERE workspace_id = %(ws)s"
                           " ORDER BY started_at DESC LIMIT 1")
        if last is None or not last["failure"]:
            return None
        run = await q.one(
            "SELECT count(*) AS n, min(started_at) AS since FROM calls WHERE workspace_id = %(ws)s"
            " AND failure <> '' AND started_at > coalesce((SELECT max(started_at) FROM calls"
            " WHERE workspace_id = %(ws)s AND failure = ''), '-infinity')")
    return {"headline": last["failure"], "calls": run["n"], "since": run["since"], "last": last["started_at"]}


# ---------------------------------------------------------------- what the call picked up, in its words
# Each detail the lead holds is found again in the transcript and marked there, by kind: who the caller
# is, where, what they need, money, and when. Money, times and sizes said on the call are marked too,
# even when no field holds them. The page shows them as chips above the transcript, each leading to the
# turn it was said in, and underlines them in the turns (in the kind's colour).
KINDS = {"person": "Person", "place": "Place", "need": "Need", "money": "Money", "time": "When", "detail": "Detail"}
_KIND_OF_KEY = (("person", ("name",)), ("place", ("locality", "area", "address", "city", "village", "pincode", "location")),
                ("money", ("bill", "budget", "price", "amount", "salary", "fee")),
                ("time", ("time", "date", "day", "when", "slot")),
                ("need", ("need", "requirement", "service", "product", "interest", "course", "problem")))
_SAID = (("money", r"₹\s?\d[\d,]*|\b\d[\d,]*\s?(?:rupees|rs\.?)\b|\b(?:one|two|three|four|five|six|seven|eight|nine|ten)"
                   r"(?:\s(?:thousand|hundred|lakh))+(?:\s(?:rupees))?"),
         ("time", r"\b(?:today|tomorrow|tonight|day after tomorrow|next week|this week|(?:mon|tues|wednes|thurs|fri|satur|sun)day)"
                  r"\b(?:\s(?:morning|afternoon|evening|night))?(?:\s(?:at|around|by)\s\d{1,2}(?::\d\d)?\s?(?:am|pm)?)?"
                  r"|\b\d{1,2}(?::\d\d)?\s?(?:am|pm|a\.m\.|p\.m\.)(?!\w)|\b(?:after|before|around)\s\d{1,2}\b"),
         ("need", r"\b\d+(?:\.\d+)?\s?kw\b"))


def kind_of(key: str) -> str:
    key = key.lower()
    for kind, words in _KIND_OF_KEY:
        if any(w in key for w in words):
            return kind
    return "detail"


def _variants(value: str, kind: str) -> list[str]:
    """Ways a stored value may have been said: as stored, without "rupees", its digits with and
    without commas, and for a person each part of the name."""
    value = value.strip()
    out = [value]
    bare = re.sub(r"\s*(rupees|rs\.?|₹)\s*", " ", value, flags=re.I).strip()
    out.append(bare)
    digits = re.sub(r"[^\d]", "", bare)
    if digits and len(digits) >= 2 and re.fullmatch(r"[\d,\s₹]*", bare):
        out += [digits, f"{int(digits):,}"]
    if kind == "person":
        out += [p for p in re.split(r"\s+", value) if len(p) >= 3]
    return [v for v in dict.fromkeys(out) if len(v) >= 2]


def highlight(turns: list[dict], lead: dict | None, fields: list[dict]) -> list[dict]:
    """Marks each turn: turn["parts"] is its text as [{"text", "kind", "label"}] (kind None for plain
    text). Returns the chips: each detail held, its kind, and the turn it was first said in (or None)."""
    held = [(f["key"], f["label"], str((lead or {}).get("fields", {}).get(f["key"]) or "").strip()) for f in fields]
    held = [(k, label, v) for k, label, v in held if v]
    chips = [{"key": k, "label": label, "value": v, "kind": kind_of(k), "turn": None} for k, label, v in held]
    patterns = []  # (regex, kind, label, chip)
    for chip in chips:
        for v in sorted(_variants(chip["value"], chip["kind"]), key=len, reverse=True):
            patterns.append((re.compile(r"(?<!\w)" + re.escape(v) + r"(?!\w)", re.I), chip["kind"], chip["label"], chip))
    patterns += [(re.compile(rx, re.I), kind, KINDS[kind], None) for kind, rx in _SAID]
    for turn in turns:
        text = turn.get("text") or ""
        spans: list[tuple[int, int, str, str]] = []
        for rx, kind, label, chip in patterns:
            for m in rx.finditer(text):
                a, b = m.span()
                if a == b or any(a < y and x < b for x, y, *_ in spans):
                    continue
                spans.append((a, b, kind, label))
                if chip is not None and chip["turn"] is None and turn.get("speaker") == "caller":
                    chip["turn"] = turn["n"]
        parts, at = [], 0
        for a, b, kind, label in sorted(spans):
            if a > at:
                parts.append({"text": text[at:a], "kind": None, "label": ""})
            parts.append({"text": text[a:b], "kind": kind, "label": label})
            at = b
        if at < len(text):
            parts.append({"text": text[at:], "kind": None, "label": ""})
        turn["parts"] = parts
    for chip in chips:  # the agent saying it back counts when the caller never said it
        if chip["turn"] is None:
            chip["turn"] = next((t["n"] for t in turns for rx, _, _, c in patterns
                                 if c is chip and rx.search(t.get("text") or "")), None)
    return chips


# ------------------------------------------------------------------ the Leads page as designed (17 Dec 2026)
# Four stat cards with a fortnight's sparkline, the stage tabs' counts, the places leads gave (the
# Location menu), each row's enquiry, and the panel beside the list: one lead's summary, details,
# next action, recording, conversation and timeline. A lead's own actions there go by its id, so a
# lead added by hand (no call) has them too.

SPARK_DAYS = 14  # days the stat cards read: this week and the one before
# Intent shown on a lead's summary, by its outcome.
INTENT = {"booked": ("High intent", "high"), "call_back": ("High intent", "high"),
          "just_asking": ("Medium intent", "medium"), "not_interested": ("Low intent", "low")}
# A status chip's icon, by outcome.
OUTCOME_ICONS = {"booked": "check", "call_back": "callback", "just_asking": "question", "not_interested": "x-circle",
                 "wrong_number": "alert", "no_credit": "coins", "closed": "pause"}
# What a lead asked about, as a kind and its icon: its employee's template's kinds
# (voice_agent/templates.enquiry_kinds: the solar template's own "Solar installation" and "Subsidy &
# finance", every other business's the general ones), the first with one of its words in what they said.
_ABOUT = re.compile(r"^(?:the caller\s+)?(?:asked|enquired|called|wanted|wants|was asking|asking|enquiring)"
                    r"\s+(?:about|for|to know about)\s+", re.I)
MANUAL_KEYS = {"need": "Enquiry", "area": "Area", "note": "Note"}  # a lead added by hand: its own field keys
NAME_CHARS = 80


def place_keys(fields: list[dict]) -> list[str]:
    """The keys a lead's place is under: the workspace's place fields, and a hand-added lead's area."""
    return list(dict.fromkeys([f["key"] for f in fields if kind_of(f["key"]) == "place"] + ["area"]))


def _keys_of_kind(lead: dict, fields: list[dict], kind: str) -> list[str]:
    values = lead.get("fields") or {}
    keys = [f["key"] for f in fields] + list(values)
    return [k for k in dict.fromkeys(keys) if values.get(k) and kind_of(k) == kind and k != "note"]


def place_of(lead: dict, fields: list[dict]) -> str:
    keys = _keys_of_kind(lead, fields, "place")
    return (lead.get("fields") or {})[keys[0]] if keys else ""


def place_key_of(lead: dict, fields: list[dict]) -> str:
    """The key place_of read (for its "Check this"), or ""."""
    keys = _keys_of_kind(lead, fields, "place")
    return keys[0] if keys else ""


def money_of(lead: dict, fields: list[dict]) -> str:
    """The first sum the lead gave, as ₹: "1,700 to 2,000 rupees" -> "₹1,700 – ₹2,000", with
    "/ month" for a monthly one (a bill)."""
    keys = _keys_of_kind(lead, fields, "money")
    if not keys:
        return ""
    raw = str((lead.get("fields") or {})[keys[0]])
    sums = re.findall(r"\d[\d,]*(?:\.\d+)?", raw)
    text = " – ".join(f"₹{n}" for n in sums[:2]) if sums else raw
    label = next((f["label"] for f in fields if f["key"] == keys[0]), keys[0]).lower()
    return text + (" / month" if sums and ("month" in label or "bill" in label or "month" in raw.lower()) else "")


def _clause(text: str) -> str:
    text = _ABOUT.sub("", text.strip())
    text = re.sub(r"^(?:a|an|the)\s+", "", text, flags=re.I).strip()
    return text[:1].upper() + text[1:]


def enquiry(lead: dict, fields: list[dict]) -> dict:
    """What a lead asked about, for the list's Enquiry column and the panel's Enquiry type: its kind
    as the title ("Solar installation", "Quotation", "General enquiry"), what exactly under it (what
    they need, or the summary's first part), and the kind's icon."""
    values = lead.get("fields") or {}
    clauses = [_clause(c) for c in re.split(r"[;.]\s+|[;.]$", lead.get("summary") or "") if c.strip()]
    need = _keys_of_kind(lead, fields, "need")
    details = [str(values[k]) for k in _keys_of_kind(lead, fields, "detail")]
    what = str(values[need[0]]) if need else (clauses[0] if clauses else (details[0] if details else ""))
    words = f"{what} {' '.join(clauses[:1])}".lower()
    kinds = templates.enquiry_kinds(lead.get("template_key") or None)
    title, icon = next(((kind, icon) for kind, icon, keys in kinds if any(k in words for k in keys)),
                       ("General enquiry", "question"))
    return {"title": title, "sub": what[:1].upper() + what[1:], "icon": icon}


def follow_up(at: datetime | None, tz: ZoneInfo, now: datetime | None = None) -> tuple[str, str]:
    """A call-back as two lines: ("Tomorrow", "5:30 PM"), ("Tue, 15 Dec", "5:00 PM")."""
    if at is None:
        return "", ""
    now = (now or datetime.now(tz)).astimezone(tz)
    at = at.astimezone(tz)
    days = (at.date() - now.date()).days
    day = {0: "Today", 1: "Tomorrow", -1: "Yesterday"}.get(days, f"{at:%a}, {at.day} {at:%b}")
    if days not in (0, 1, -1) and at.year != now.year:
        day += f" {at.year}"
    return day, f"{at:%I:%M}".lstrip("0") + f" {at:%p}"


async def board(db: Database, session: Session, tz: ZoneInfo, fields: list[dict]) -> dict:
    """The stat cards, the stage tabs' counts and the Location menu's places."""
    today = datetime.now(tz).date()
    first = today - timedelta(days=SPARK_DAYS - 1)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        days = await q.all(
            "SELECT d::date AS day, count(l.id) AS total, count(l.id) FILTER (WHERE l.outcome = 'booked') AS booked,"
            " count(l.id) FILTER (WHERE l.outcome = 'call_back') AS backs"
            " FROM generate_series(%(first)s::date, %(last)s::date, interval '1 day') d"
            " LEFT JOIN leads l ON l.workspace_id = %(ws)s AND (l.created_at AT TIME ZONE %(tz)s)::date = d::date"
            + SHOWN_L + " GROUP BY d ORDER BY d", first=first, last=today, tz=str(tz))
        stages = await q.one(
            "SELECT count(*) AS total, count(*) FILTER (WHERE created_at >= %(new_since)s) AS new,"
            " count(*) FILTER (WHERE outcome = 'call_back' AND NOT done) AS follow,"
            " count(*) FILTER (WHERE outcome = 'booked') AS booked, count(*) FILTER (WHERE done) AS closed"
            " FROM leads WHERE workspace_id = %(ws)s" + SHOWN, new_since=datetime.now(tz) - timedelta(days=NEW_DAYS))
        places = await q.all("SELECT min(kv.value) AS place FROM leads l, jsonb_each_text(l.fields) kv"
                             " WHERE l.workspace_id = %(ws)s AND kv.key = ANY(%(keys)s) AND kv.value <> ''" + SHOWN_L +
                             " GROUP BY lower(kv.value) ORDER BY 1 LIMIT 60", keys=place_keys(fields))
    # The cards as on Home (performance.home): this week's days as a wave, against the week before.
    from dashboard.performance import percent_change, wave
    col = {k: [int(d[k]) for d in days] for k in ("total", "booked", "backs")}
    week = lambda k, back=0: sum(col[k][len(col[k]) - NEW_DAYS * (back + 1):len(col[k]) - NEW_DAYS * back or None])
    last7 = lambda k: col[k][-NEW_DAYS:]
    cards = [
        {"label": "Total leads", "n": stages["total"], "href": "/leads", "icon": "users", "tone": "green",
         "change": percent_change(week("total"), week("total", 1)), "wave": wave(last7("total"))},
        {"label": "Needs follow-up", "n": stages["follow"], "href": "/leads?stage=follow", "icon": "phone",
         "tone": "orange", "note": "Requires your attention" if stages["follow"] else "All caught up",
         "wave": wave(last7("backs"))},
        {"label": "Appointments booked", "n": stages["booked"], "href": "/leads?stage=booked", "icon": "calendar",
         "tone": "violet", "change": percent_change(week("booked"), week("booked", 1)), "wave": wave(last7("booked"))},
        {"label": "New enquiries", "n": stages["new"], "href": "/leads?stage=new", "icon": "star4",
         "tone": "green", "note": "This week", "wave": wave(last7("total"))},
    ]
    return {"cards": cards, "stage_counts": stages, "places": [p["place"] for p in places]}


async def lead_detail(db: Database, session: Session, lead_id: str, tz: ZoneInfo) -> dict | None:
    """One lead for the panel beside the list: the lead and its call (summary, language, recording,
    who answered), the call's first turns and what happened to it, in order."""
    try:
        lead_uuid = uuid.UUID(lead_id)
    except ValueError:
        return None
    async with db.workspace(session.workspace_id, session.user_id) as q:
        lead = await q.one(
            "SELECT l.*, e.name AS employee_name, e.voice AS employee_voice, e.template_key,"
            " coalesce(c.summary, w.summary) AS summary,"
            " c.started_at, c.duration_s, c.language, c.direction,"
            " c.recording_path IS NOT NULL AND c.recording_path <> '' AS has_recording, u.name AS done_by_name"
            " FROM leads l LEFT JOIN calls c ON c.id = l.call_id"
            " LEFT JOIN whatsapp_chats w ON w.workspace_id = l.workspace_id AND w.id = l.wa_chat_id"
            " LEFT JOIN employees e ON e.workspace_id = l.workspace_id AND e.id = l.employee_id"
            " LEFT JOIN users u ON u.id = l.done_by"
            " WHERE l.workspace_id = %(ws)s AND l.id = %(id)s", id=lead_uuid)
        if lead is None:
            return None
        turns = await q.all("SELECT speaker, text, at_ms FROM transcript_turns WHERE workspace_id = %(ws)s"
                            " AND call_id = %(id)s AND text <> '' ORDER BY n LIMIT 40",
                            id=lead["call_id"]) if lead["call_id"] else []
    events = []
    if lead["call_id"] and lead["started_at"]:
        how = "The AI called them back" if lead["direction"] == "outbound" else "Called in"
        events.append((lead["started_at"], "phone", f"{how}{' · ' + length(lead['duration_s']) if lead['duration_s'] else ''}"))
    elif lead["wa_chat_id"]:
        events.append((lead["created_at"], "whatsapp", "Messaged on WhatsApp"))
    if lead["call_id"] or lead["wa_chat_id"]:
        events.append((lead["created_at"], "leads", f"Lead noted by {lead['employee_name'] or 'the AI employee'}"))
    else:
        events.append((lead["created_at"], "plus", "Added by hand"))
    if lead["callback_at"]:
        events.append((lead["callback_at"], "calendar", "Call back due"))
    if lead["done"] and lead["done_at"]:
        events.append((lead["done_at"], "check", f"Marked done{' by ' + lead['done_by_name'] if lead['done_by_name'] else ''}"))
    events.sort(key=lambda e: e[0])
    lead["timeline"] = [{"at": f"{follow_up(at, tz)[0]}, {follow_up(at, tz)[1]}", "icon": icon, "text": text}
                        for at, icon, text in events]
    for turn in turns:
        turn["clock"] = clock(turn["at_ms"] or 0)
    lead["turns"] = turns
    return lead


async def _lead_row(q, lead_id: str) -> dict | None:
    try:
        lead_uuid = uuid.UUID(lead_id)
    except ValueError:
        return None
    return await q.one("SELECT id, done, caller_number, fields FROM leads WHERE workspace_id = %(ws)s"
                       " AND id = %(id)s FOR UPDATE", id=lead_uuid)


async def set_done_by_id(db: Database, session: Session, lead_id: str, done: bool, ip: str | None) -> bool:
    """set_done for any lead, by its own id (a lead added by hand has no call); logged."""
    if not session.can("owner", "manager"):
        return False
    async with db.workspace(session.workspace_id, session.user_id) as q:
        lead = await _lead_row(q, lead_id)
        if lead is None:
            return False
        if lead["done"] != done:
            await q.execute("UPDATE leads SET done = %(done)s, done_at = CASE WHEN %(done)s THEN now() END,"
                            " done_by = CASE WHEN %(done)s THEN %(user)s::uuid END"
                            " WHERE workspace_id = %(ws)s AND id = %(id)s", done=done, user=session.user_id,
                            id=lead["id"])
            name = (lead["fields"] or {}).get("name") or mask(lead["caller_number"])
            await activity.add(q, session, "lead.done" if done else "lead.reopened", target=name, ip=ip)
    return True


async def done_many(db: Database, session: Session, lead_ids: list[str], ip: str | None) -> int | None:
    """Marks the chosen leads done (the list's ticked rows); logged once. How many; None if the user may not."""
    if not session.can("owner", "manager"):
        return None
    ids = []
    for raw in lead_ids[:LIST_LIMIT]:
        try:
            ids.append(uuid.UUID(raw))
        except ValueError:
            continue
    if not ids:
        return 0
    async with db.workspace(session.workspace_id, session.user_id) as q:
        done = await q.all("UPDATE leads SET done = true, done_at = now(), done_by = %(user)s::uuid"
                           " WHERE workspace_id = %(ws)s AND id = ANY(%(ids)s) AND NOT done RETURNING id",
                           ids=ids, user=session.user_id)
        if done:
            await activity.add(q, session, "lead.done", target=f"{len(done)} leads", ip=ip)
    return len(done)


async def move_callback_by_id(db: Database, session: Session, lead_id: str, at: datetime, ip: str | None) -> bool:
    """move_callback for any lead, by its own id; logged."""
    if not session.can("owner", "manager"):
        return False
    async with db.workspace(session.workspace_id, session.user_id) as q:
        lead = await _lead_row(q, lead_id)
        if lead is None:
            return False
        await q.execute("UPDATE leads SET callback_at = %(at)s WHERE workspace_id = %(ws)s AND id = %(id)s",
                        at=at, id=lead["id"])
        name = (lead["fields"] or {}).get("name") or mask(lead["caller_number"])
        await activity.add(q, session, "lead.edited", target=name, after="call-back time", ip=ip)
    return True


async def add_lead(db: Database, session: Session, form: dict, tz: ZoneInfo, ip: str | None) -> tuple[str, str]:
    """A lead the team adds by hand (Add lead): (error, "") or ("", its id). It has no call, so the
    callback queue never dials it (queue_callback skips a lead without call_id): only people call it."""
    from dashboard.phones import normalize_phone
    if not session.can("owner", "manager"):
        return "Only the owner or a manager can add a lead.", ""
    name = " ".join((form.get("name") or "").split())[:NAME_CHARS]
    phone = normalize_phone(form.get("phone") or "")
    if not name:
        return "Write their name.", ""
    if phone is None:
        return "That phone number doesn't look right: ten digits, starting 6 to 9.", ""
    outcome = form.get("outcome", "")
    if outcome and (outcome not in EDITABLE_OUTCOMES or outcome in NOT_LEADS):
        return "Choose a status.", ""
    callback, readable = callback_from(form.get("callback_at", ""), tz)
    if not readable:
        return "That follow-up time couldn't be read. Pick a date and a time.", ""
    fields = {"name": name}
    for key in MANUAL_KEYS:
        value = " ".join((form.get(key) or "").split())[:FIELD_CHARS]
        if value:
            fields[key] = value
    async with db.workspace(session.workspace_id, session.user_id) as q:
        row = await q.one("INSERT INTO leads (workspace_id, caller_number, fields, outcome, callback_at)"
                          " VALUES (%(ws)s, %(phone)s, %(fields)s::jsonb, %(outcome)s, %(cb)s) RETURNING id",
                          phone=phone, fields=json.dumps(fields, ensure_ascii=False), outcome=outcome, cb=callback)
        await activity.add(q, session, "lead.added", target=name, ip=ip)
    return "", str(row["id"])


SCHEDULE_KINDS = {"call_back": "Callback", "booked": "Appointment / visit"}


async def schedule_callback(db: Database, session: Session, form: dict, tz: ZoneInfo, ip: str | None,
                            now: datetime | None = None) -> tuple[str, str, str]:
    """The Calendar's Schedule callback (17 Dec 2026): a call-back (or a visit) on a date and time
    for someone; (error, "", "") or ("", the lead's id, "added" or "moved"). A number with an open
    lead already gets that lead's time moved, not a second lead; a visit marks it booked, and a
    call-back leaves its outcome as it was (so it never newly becomes one the AI dials back). Else
    a lead is added as Add lead does: no call, so no AI ever dials it."""
    from dashboard.phones import normalize_phone
    if not session.can("owner", "manager"):
        return "Only the owner or a manager can schedule a call-back.", "", ""
    now = (now or datetime.now(tz)).astimezone(tz)
    day, clock_text = (form.get("callback_date") or "").strip(), (form.get("callback_time") or "").strip()
    at, readable = callback_from(f"{day}T{clock_text}" if day and clock_text else "", tz)
    if at is None or not readable:
        return "Pick a date and a time.", "", ""
    if at < now - timedelta(minutes=5):
        return "That time has passed. Pick one from now on.", "", ""
    kind = form.get("kind") if form.get("kind") in SCHEDULE_KINDS else "call_back"
    name = " ".join((form.get("name") or "").split())[:NAME_CHARS]
    phone = normalize_phone(form.get("phone") or "")
    if not name:
        return "Write their name.", "", ""
    if phone is None:
        return "That phone number doesn't look right: ten digits, starting 6 to 9.", "", ""
    async with db.workspace(session.workspace_id, session.user_id) as q:
        open_lead = await q.one(
            "SELECT id, outcome, fields FROM leads WHERE workspace_id = %(ws)s AND caller_number = %(phone)s"
            " AND NOT done AND coalesce(outcome, '') NOT IN ('wrong_number', 'not_interested')"
            " ORDER BY created_at DESC LIMIT 1", phone=phone)
        if open_lead is not None:
            fields = dict(open_lead["fields"] or {})
            fields.setdefault("name", name)
            for key in MANUAL_KEYS:
                value = " ".join((form.get(key) or "").split())[:FIELD_CHARS]
                if value and not fields.get(key):
                    fields[key] = value
            await q.execute("UPDATE leads SET callback_at = %(at)s, fields = %(fields)s::jsonb,"
                            " outcome = CASE WHEN %(kind)s = 'booked' THEN 'booked' ELSE outcome END"
                            " WHERE workspace_id = %(ws)s AND id = %(id)s",
                            at=at, fields=json.dumps(fields, ensure_ascii=False), kind=kind, id=open_lead["id"])
            await activity.add(q, session, "lead.edited", target=fields.get("name") or name,
                               after="call-back time" if kind == "call_back" else "visit booked", ip=ip)
            return "", str(open_lead["id"]), "moved"
    error, lead_id = await add_lead(db, session, {**{k: form.get(k, "") for k in ("name", "phone", *MANUAL_KEYS)},
                                                  "outcome": kind, "callback_at": f"{at:%Y-%m-%dT%H:%M}"}, tz, ip)
    return error, lead_id, "" if error else "added"


def mask_short(phone: str) -> str:
    """+919800000567 -> +91 98•••567: the Leads page's compact mask."""
    if phone.startswith("+91") and len(phone) == 13:
        return f"+91 {phone[3:5]}•••{phone[-3:]}"
    return mask(phone)


WAVE_BARS = 46


def wave(seed: str, n: int = WAVE_BARS) -> list[dict]:
    """A recording's waveform as drawn on the Conversation page's player: bar heights made up from the call's id
    (the same every time), louder in the middle, for an SVG 3 units a bar and 28 high."""
    import random
    rnd = random.Random(seed)
    bars, last = [], 0.5
    for i in range(n):
        middle = 1 - abs(i - n / 2) / (n / 2) * 0.55
        last = max(0.15, min(1.0, last * 0.45 + rnd.random() * 0.75 * middle))
        h = round(4 + last * 24, 1)
        bars.append({"x": i * 3, "y": round((28 - h) / 2, 1), "h": h})
    return bars


def stopwatch(seconds: int | None) -> str:
    """277 -> "04:37"."""
    m, s = divmod(int(seconds or 0), 60)
    return f"{m:02d}:{s:02d}"
