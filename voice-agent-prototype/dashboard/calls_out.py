"""Calls out (Phase 9b): the callback queue, its hours and the do-not-call list (CALLS_OUT).

    found = await calls_out.overview(db, session, tz)            # the page
    error = await calls_out.save_hours(db, session, fields, ip)   # hours, days, tries
    await calls_out.switch(db, session, True, ip)                 # callbacks on or off

A caller who asks for a call back on a call (the lead's outcome call_back) joins the queue by
itself once the owner has turned callbacks on: a trigger on leads does it (migrations/0024), so
nothing here or in the agent can skip the checks. Their own call is the consent: the queue keeps
which call, when, and the time they gave. Callers from before callbacks were on were told the team
would call, so they never join it.

Reminders (Phase 9d) have their own switch: once on, each booking made from then on whose visit is
tomorrow gets a reminder call (queue_reminders, migrations/0027), in the same hours, with the same tries.

Placing the calls is the dialer's (dashboard/dialer.py, OUTBOUND): off, this shows what would be called
and when; live, calls go out inside the hours. Each try's result is on the row.

The do-not-call list: a caller who asks not to be called again goes on it after the call (the
agent's notes, voice_agent/details.py DO_NOT_CALL), or the team adds a number. A number on it is
never queued, and its waiting calls come off the queue.
"""

from __future__ import annotations

import uuid
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from dashboard import activity
from dashboard.auth import Session, normalize_phone
from dashboard.db import Database
from dashboard.leads import mask

EARLIEST, LATEST = time(9, 0), time(20, 30)  # the last call starts by 8:30 PM, so a 10-minute one ends by 9 PM
MIN_HOURS = timedelta(hours=1)
DEFAULTS = {"callbacks_on": False, "on_since": None, "reminders_on": False, "reminders_since": None, "from_time": time(10, 0), "to_time": time(19, 0),
            "days": [1, 2, 3, 4, 5, 6], "max_attempts": 3, "retry_gap_min": 120}
DAY_NAMES = {1: "Mon", 2: "Tue", 3: "Wed", 4: "Thu", 5: "Fri", 6: "Sat", 7: "Sun"}
GAPS = {30: "30 minutes", 60: "1 hour", 120: "2 hours", 240: "4 hours", 1440: "1 day"}
ATTEMPTS = (1, 2, 3)
STATUSES = {"queued": "Waiting", "calling": "Calling", "done": "Called back", "gave_up": "Gave up",
            "cancelled": "Cancelled"}
REMINDER_STATUSES = {**STATUSES, "done": "Reminded"}
KINDS = ("callbacks", "reminders")
FINISHED_LIMIT = 50
WAITING_LIMIT = 200


def can_edit(session: Session) -> bool:
    return session.can("owner", "manager")


def clock(t: time) -> str:
    """10:00 -> "10 am", 18:30 -> "6:30 pm"."""
    hour = t.hour % 12 or 12
    return (f"{hour}" if t.minute == 0 else f"{hour}:{t.minute:02d}") + (" am" if t.hour < 12 else " pm")


def days_text(days) -> str:
    """{1..5} -> "Mon to Fri", {1, 3, 5} -> "Mon, Wed, Fri", all -> "Every day"."""
    days = sorted(set(days))
    if len(days) == 7:
        return "Every day"
    if len(days) > 2 and days == list(range(days[0], days[-1] + 1)):
        return f"{DAY_NAMES[days[0]]} to {DAY_NAMES[days[-1]]}"
    return ", ".join(DAY_NAMES[d] for d in days)


def _time(text: str) -> time | None:
    try:
        hour, minute = (int(part) for part in (text or "").strip().split(":"))
        return time(hour, minute)
    except ValueError:
        return None


def hours_from_form(fields) -> tuple[dict | None, str]:
    """The hours, days and tries in a form, checked; (None, why) if any is not allowed."""
    start, end = _time(fields.get("from_time", "")), _time(fields.get("to_time", ""))
    if start is None or end is None:
        return None, "Choose the hours as a start and an end time."
    if start < EARLIEST or end > LATEST:
        return None, f"Calls can only be made between {clock(EARLIEST)} and {clock(LATEST)}."
    if datetime.combine(datetime.min, end) - datetime.combine(datetime.min, start) < MIN_HOURS:
        return None, "Leave at least an hour between the start and the end."
    days = [d for d in DAY_NAMES if fields.get(f"day_{d}") == "1"]  # a checkbox each: day_1 (Mon) .. day_7
    if not days:
        return None, "Choose at least one day."
    try:
        attempts, gap = int(fields.get("max_attempts", "")), int(fields.get("retry_gap_min", ""))
    except ValueError:
        return None, "Choose how many tries, and how far apart."
    if attempts not in ATTEMPTS or gap not in GAPS:
        return None, "Choose how many tries, and how far apart."
    return {"from_time": start, "to_time": end, "days": days, "max_attempts": attempts, "retry_gap_min": gap}, ""


def window_start(at: datetime, s: dict, tz: ZoneInfo) -> datetime | None:
    """The first moment at or after `at` inside the calling hours and days (in the workspace's
    time zone); None if no day is allowed."""
    local = at.astimezone(tz)
    for ahead in range(8):
        day = local.date() + timedelta(days=ahead)
        if day.isoweekday() not in s["days"]:
            continue
        start = datetime.combine(day, s["from_time"], tzinfo=tz)
        end = datetime.combine(day, s["to_time"], tzinfo=tz)
        if ahead == 0:
            if local >= end:
                continue
            return max(local, start)
        return start
    return None


def next_try(row: dict, s: dict, now: datetime, tz: ZoneInfo) -> datetime | None:
    """When a waiting call would next be tried: not before it is due, nor before the gap after its
    last try, nor outside the hours. None once it has had all its tries."""
    if row["status"] != "queued" or row["attempts"] >= s["max_attempts"]:
        return None
    earliest = max(row["due_at"], now)
    if row["attempts"] and row["last_try_at"]:
        earliest = max(earliest, row["last_try_at"] + timedelta(minutes=s["retry_gap_min"]))
    return window_start(earliest, s, tz)


def when(at: datetime | None, tz: ZoneInfo, now: datetime) -> str:
    """"Today 6 pm", "Tomorrow 10:30 am", "Mon 15 Dec 11 am"."""
    if at is None:
        return ""
    local, today = at.astimezone(tz), now.astimezone(tz).date()
    t = clock(local.time().replace(second=0, microsecond=0))
    if local.date() == today:
        return f"Today {t}"
    if local.date() == today + timedelta(days=1):
        return f"Tomorrow {t}"
    return f"{local:%a} {local.day} {local:%b} {t}"


async def _settings(q) -> dict:
    row = await q.one("SELECT callbacks_on, on_since, reminders_on, reminders_since, from_time, to_time, days,"
                      " max_attempts, retry_gap_min"
                      " FROM callout_settings WHERE workspace_id = %(ws)s")
    return {**DEFAULTS, **(row or {})}


async def overview(db: Database, session: Session, tz: ZoneInfo, now: datetime | None = None) -> dict:
    """The Calls out page: the settings, the calls waiting (soonest first), the last finished ones,
    the do-not-call list, and the callers who asked before callbacks were on."""
    now = now or datetime.now(tz)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        s = await _settings(q)
        rows = await q.all(
            "SELECT o.id, o.to_number, o.status, o.due_at, o.attempts, o.last_try_at, o.consent_call_id,"
            " o.consent_at, o.consent_said, o.purpose, o.appointment_at, o.result, o.closed_at, o.created_at, o.result_call_id,"
            " l.fields->>'name' AS name, e.name AS employee_name"
            " FROM outbound_calls o LEFT JOIN leads l ON l.id = o.lead_id"
            " LEFT JOIN employees e ON e.workspace_id = o.workspace_id AND e.id = o.employee_id"
            " WHERE o.workspace_id = %(ws)s AND o.status IN ('queued', 'calling') AND o.purpose IN ('callback', 'reminder')"
            " ORDER BY o.due_at LIMIT %(limit)s", limit=WAITING_LIMIT)
        finished = await q.all(
            "SELECT o.id, o.to_number, o.status, o.due_at, o.attempts, o.consent_call_id, o.consent_at,"
            " o.consent_said, o.purpose, o.appointment_at, o.result, o.closed_at, o.result_call_id, l.fields->>'name' AS name,"
            " e.name AS employee_name"
            " FROM outbound_calls o LEFT JOIN leads l ON l.id = o.lead_id"
            " LEFT JOIN employees e ON e.workspace_id = o.workspace_id AND e.id = o.employee_id"
            " WHERE o.workspace_id = %(ws)s AND o.status NOT IN ('queued', 'calling') AND o.purpose IN ('callback', 'reminder')"
            " ORDER BY o.closed_at DESC LIMIT %(limit)s", limit=FINISHED_LIMIT)
        blocked = await q.all("SELECT number, source, call_id, added_at FROM do_not_call WHERE workspace_id = %(ws)s"
                              " ORDER BY added_at DESC")
        earlier = await q.one(
            "SELECT count(*) AS n FROM leads l WHERE l.workspace_id = %(ws)s AND l.outcome = 'call_back'"
            " AND NOT l.done AND l.created_at > now() - interval '30 days'"
            " AND NOT EXISTS (SELECT 1 FROM outbound_calls o WHERE o.workspace_id = %(ws)s AND o.lead_id = l.id)")
    for row in rows:
        row["paused"] = not s["reminders_on" if row["purpose"] == "reminder" else "callbacks_on"]
        row["next"] = next_try(row, s, now, tz) if not row["paused"] else None
        row["next_text"] = when(row["next"], tz, now)
        row["due_text"] = when(row["due_at"], tz, now)
        row["overdue"] = row["due_at"] < now - timedelta(hours=1)
    for row in rows + finished:
        row["who"] = row["name"] or mask(row["to_number"])
        row["number"] = mask(row["to_number"])
        row["asked_text"] = when(row["consent_at"], tz, now)
        row["status_text"] = (REMINDER_STATUSES if row["purpose"] == "reminder" else STATUSES).get(row["status"], row["status"])
        row["visit_text"] = when(row["appointment_at"], tz, now) if row["appointment_at"] else ""
    for row in finished:
        row["closed_text"] = when(row["closed_at"], tz, now)
    for row in blocked:
        row["shown"] = mask(row["number"])
        row["added_text"] = when(row["added_at"], tz, now)
    return {"calls_settings": s, "waiting": rows, "finished": finished, "blocked": blocked,
            "earlier_callbacks": earlier["n"],
            "hours_text": f"{days_text(s['days'])}, {clock(s['from_time'])} to {clock(s['to_time'])}",
            "can_edit": can_edit(session)}


async def hours(db: Database, session: Session) -> dict:
    """The Calling hours card on its own (Calls out's Campaigns tab shows it too)."""
    async with db.workspace(session.workspace_id, session.user_id) as q:
        s = await _settings(q)
    return {"calls_settings": s, "hours_text": f"{days_text(s['days'])}, {clock(s['from_time'])} to {clock(s['to_time'])}"}


async def switch(db: Database, session: Session, on: bool, ip: str | None, kind: str = "callbacks") -> bool:
    """Turns callbacks (or reminders, Phase 9d) on or off; logged. False if the user may not."""
    if not can_edit(session) or kind not in KINDS:
        return False
    async with db.workspace(session.workspace_id, session.user_id) as q:
        if kind == "reminders":
            await q.execute(
                "INSERT INTO callout_settings (workspace_id, reminders_on, reminders_since, updated_by)"
                " VALUES (%(ws)s, %(on)s, CASE WHEN %(on)s THEN now() END, %(user)s)"
                " ON CONFLICT (workspace_id) DO UPDATE SET reminders_on = EXCLUDED.reminders_on,"
                " reminders_since = CASE WHEN EXCLUDED.reminders_on"
                " THEN coalesce(callout_settings.reminders_since, now()) END,"
                " updated_at = now(), updated_by = EXCLUDED.updated_by",
                on=on, user=session.user_id)
            await activity.add(q, session, "reminders.on" if on else "reminders.off", ip=ip)
            return True
        await q.execute(
            "INSERT INTO callout_settings (workspace_id, callbacks_on, on_since, updated_by)"
            " VALUES (%(ws)s, %(on)s, CASE WHEN %(on)s THEN now() END, %(user)s)"
            " ON CONFLICT (workspace_id) DO UPDATE SET callbacks_on = EXCLUDED.callbacks_on,"
            " on_since = CASE WHEN EXCLUDED.callbacks_on THEN coalesce(callout_settings.on_since, now()) END,"
            " updated_at = now(), updated_by = EXCLUDED.updated_by",
            on=on, user=session.user_id)
        await activity.add(q, session, "callouts.on" if on else "callouts.off", ip=ip)
    return True


async def save_hours(db: Database, session: Session, fields, ip: str | None) -> str:
    """Saves the hours, days and tries; "" when saved, else why not."""
    if not can_edit(session):
        return "Only the workspace's owner or a manager can change this."
    values, error = hours_from_form(fields)
    if values is None:
        return error
    async with db.workspace(session.workspace_id, session.user_id) as q:
        before = await _settings(q)
        await q.execute(
            "INSERT INTO callout_settings (workspace_id, from_time, to_time, days, max_attempts, retry_gap_min,"
            " updated_by) VALUES (%(ws)s, %(from_time)s, %(to_time)s, %(days)s, %(max_attempts)s, %(retry_gap_min)s,"
            " %(user)s) ON CONFLICT (workspace_id) DO UPDATE SET from_time = EXCLUDED.from_time,"
            " to_time = EXCLUDED.to_time, days = EXCLUDED.days, max_attempts = EXCLUDED.max_attempts,"
            " retry_gap_min = EXCLUDED.retry_gap_min, updated_at = now(), updated_by = EXCLUDED.updated_by",
            user=session.user_id, **values)
        await activity.add(q, session, "callouts.hours",
                           before=f"{days_text(before['days'])}, {clock(before['from_time'])}-{clock(before['to_time'])}",
                           after=f"{days_text(values['days'])}, {clock(values['from_time'])}-{clock(values['to_time'])}"
                                 f", {values['max_attempts']} tries, {GAPS[values['retry_gap_min']]} apart", ip=ip)
    return ""


async def cancel(db: Database, session: Session, call_id: str, ip: str | None) -> bool:
    """Takes a waiting call off the queue; logged. False if there is no such call waiting, or the
    user may not."""
    if not can_edit(session):
        return False
    try:
        cid = uuid.UUID(call_id)
    except ValueError:
        return False
    async with db.workspace(session.workspace_id, session.user_id) as q:
        row = await q.one(
            "UPDATE outbound_calls o SET status = 'cancelled', closed_at = now(), closed_by = %(user)s,"
            " result = 'Cancelled by your team' WHERE o.workspace_id = %(ws)s AND o.id = %(id)s AND o.status = 'queued'"
            " RETURNING o.to_number, (SELECT l.fields->>'name' FROM leads l WHERE l.id = o.lead_id) AS name",
            id=cid, user=session.user_id)
        if row is None:
            return False
        await activity.add(q, session, "callout.cancelled", target=row["name"] or mask(row["to_number"]), ip=ip)
    return True


def number_of(raw: str) -> str | None:
    """A typed Indian mobile number as +E.164 ("98765 43210", "098765-43210", "+91 98765 43210"), as
    sign-in reads one; None if it is not one."""
    return normalize_phone(raw or "")


async def block(db: Database, session: Session, raw: str, ip: str | None) -> str:
    """Puts a number on the do-not-call list (its waiting calls come off the queue); "" when done,
    else why not."""
    if not can_edit(session):
        return "Only the workspace's owner or a manager can change this."
    number = number_of(raw)
    if number is None:
        return "That doesn't look like a phone number. Type the 10-digit mobile number."
    async with db.workspace(session.workspace_id, session.user_id) as q:
        added = await q.execute("INSERT INTO do_not_call (workspace_id, number, source, added_by)"
                                " VALUES (%(ws)s, %(number)s, 'team', %(user)s) ON CONFLICT DO NOTHING",
                                number=number, user=session.user_id)
        if added:
            await activity.add(q, session, "dnc.added", target=mask(number), ip=ip)
    return ""


async def unblock(db: Database, session: Session, number: str, ip: str | None) -> bool:
    """Takes a number off the do-not-call list; logged. Calls it had are not put back."""
    if not can_edit(session):
        return False
    async with db.workspace(session.workspace_id, session.user_id) as q:
        gone = await q.execute("DELETE FROM do_not_call WHERE workspace_id = %(ws)s AND number = %(number)s",
                               number=number)
        if gone:
            await activity.add(q, session, "dnc.removed", target=mask(number), ip=ip)
    return bool(gone)
