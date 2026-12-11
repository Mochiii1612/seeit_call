"""The Calendar page: when the team is to call each lead back, as the caller agreed on the call.

The phone agent works the agreed time out after the call ("రేపు సాయంత్రం" on a Wednesday ->
Thursday 18:00; voice_agent/details.py, CALLBACK) and writes it to leads.callback_at. Here they
are laid out as a grid, a row per AI employee (the one that took the call) and a column per
day, a week at a time from a Monday, and as a "Coming up" list: the next ones, with the
ones whose time has passed and that are not marked done first ("Overdue").

Read under row-level security, like every other page (dashboard/db.py).
"""

from __future__ import annotations

from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from dashboard import catalogue
from dashboard.auth import Session
from dashboard.db import Database
from dashboard.leads import mask

DAYS = 7
UPCOMING = 8  # in the Coming up list
OVERDUE_DAYS = 7  # a callback missed longer ago than this is left off Coming up


def monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def parse_start(text: str, today: date) -> date:
    """The ?from= date's Monday; this week's for anything that is not a date."""
    try:
        return monday(date.fromisoformat(text))
    except (TypeError, ValueError):
        return monday(today)


def clock(at: datetime) -> str:
    """"6:00 pm", "10:30 am"."""
    return f"{at:%I:%M}".lstrip("0") + f" {at:%p}".lower()


def day_name(at: datetime, today: date) -> str:
    """"Today", "Tomorrow", "Yesterday", else "Fri 12 Dec"."""
    gap = (at.date() - today).days
    return {0: "Today", 1: "Tomorrow", -1: "Yesterday"}.get(gap, f"{at:%a} {at.day} {at:%b}")


def _block(row: dict, tz: ZoneInfo, now: datetime) -> dict:
    at = row["callback_at"].astimezone(tz)
    fields = row["fields"] or {}
    return {"call_id": row["call_id"], "at": at, "time": clock(at), "day": day_name(at, now.date()),
            "name": fields.get("name") or mask(row["caller_number"] or "") or "Caller",
            "said": fields.get("callback_time") or "", "area": fields.get("locality") or "",
            "outcome": row["outcome"] or "call_back", "done": row["done"],
            "overdue": at < now and not row["done"], "employee_id": row["employee_id"]}


async def coming_up(db: Database, session: Session, tz: ZoneInfo, n: int = 5,
                    now: datetime | None = None) -> list[dict]:
    """Home's "Call back next": the next `n` call-backs not marked done, overdue ones first (the
    same list as the Calendar page's Coming up)."""
    now = (now or datetime.now(tz)).astimezone(tz)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        rows = await q.all(
            "SELECT call_id, callback_at, outcome, done, fields, caller_number, employee_id FROM leads"
            " WHERE workspace_id = %(ws)s AND NOT done AND callback_at >= %(a)s ORDER BY callback_at LIMIT %(n)s",
            a=now - timedelta(days=OVERDUE_DAYS), n=n)
    return [_block(r, tz, now) for r in rows]


async def calendar(db: Database, session: Session, tz: ZoneInfo, start: date,
                   now: datetime | None = None) -> dict:
    """The grid for the DAYS from `start` (a Monday) and the Coming up list."""
    now = (now or datetime.now(tz)).astimezone(tz)
    first = datetime.combine(start, time(0), tz)
    last = first + timedelta(days=DAYS)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        people = await q.all("SELECT id, name, status, job_type FROM employees WHERE workspace_id = %(ws)s"
                             " AND hire_step = 'done' ORDER BY created_at")
        rows = await q.all(
            "SELECT call_id, callback_at, outcome, done, fields, caller_number, employee_id FROM leads"
            " WHERE workspace_id = %(ws)s AND callback_at >= %(a)s AND callback_at < %(b)s ORDER BY callback_at",
            a=first, b=last)
        soon = await q.all(
            "SELECT call_id, callback_at, outcome, done, fields, caller_number, employee_id FROM leads"
            " WHERE workspace_id = %(ws)s AND NOT done AND callback_at >= %(a)s ORDER BY callback_at LIMIT %(n)s",
            a=now - timedelta(days=OVERDUE_DAYS), n=UPCOMING)
    days = [start + timedelta(days=i) for i in range(DAYS)]
    blocks = [_block(r, tz, now) for r in rows]
    known = {p["id"] for p in people}
    lines = [{"id": p["id"], "name": p["name"], "state": "live" if p["status"] == "live" else "paused",
              "job": (catalogue.job(p["job_type"]).title if catalogue.job(p["job_type"]) else p["job_type"])}
             for p in people]
    if any(b["employee_id"] not in known for b in blocks):  # its employee was deleted
        lines.append({"id": None, "name": "No employee", "state": "paused", "job": "Its employee was removed"})
    for line in lines:
        mine = [b for b in blocks if (b["employee_id"] if b["employee_id"] in known else None) == line["id"]]
        line["cells"] = [[b for b in mine if b["at"].date() == d] for d in days]
    return {
        "days": [{"date": d, "dow": f"{d:%a}", "num": d.day, "month": f"{d:%b}", "today": d == now.date(),
                  "weekend": d.weekday() >= 5} for d in days],
        "lines": lines, "total": len(blocks),
        "upcoming": [_block(r, tz, now) for r in soon],
        "start": start, "prev": start - timedelta(days=7), "next": start + timedelta(days=7),
        "this_week": monday(now.date()),
        "range": f"{days[0].day} {days[0]:%b} – {days[-1].day} {days[-1]:%b %Y}",
    }
