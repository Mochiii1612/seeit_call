"""The Calendar page: the calls taken and made, and when the team is to call each lead back.

The phone agent works an agreed call-back time out after the call ("రేపు సాయంత్రం" on a Wednesday
-> Thursday 18:00; voice_agent/details.py, CALLBACK) and writes it to leads.callback_at.

Built for a workspace with thousands of calls a day, the way call-record consoles are: counts
first, names last. A month of days, each with its calls and call-backs and a shade for how busy
it was (month); a week by the hour, with names only where an hour has a couple of call-backs
(week); and a day's own log, its calls and its call-backs, a page of PAGE at a time with true
totals by the hour (day). Every count is made in SQL; no page loads a whole range of rows.

Read under row-level security, like every other page (dashboard/db.py).
"""

from __future__ import annotations

import uuid
from datetime import date, datetime, time, timedelta
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

from dashboard import leads
from dashboard.auth import Session
from dashboard.db import Database

DAYS = 7
UPCOMING = 8  # in the Coming up list
OVERDUE_DAYS = 7  # a callback missed longer ago than this is left off Coming up


def _month_add(first: date, n: int) -> date:
    """The 1st of the month `n` months after the month of `first` (a 1st)."""
    k = first.year * 12 + first.month - 1 + n
    return date(k // 12, k % 12 + 1, 1)


def monday(day: date) -> date:
    return day - timedelta(days=day.weekday())


def parse_start(text: str, today: date) -> date:
    """The ?from= date's Monday; this week's for anything that is not a date."""
    try:
        return monday(date.fromisoformat(text))
    except (TypeError, ValueError):
        return monday(today)


def parse_month(text: str, today: date) -> date:
    """The ?m=2026-12 month's 1st; this month's for anything that is not a month."""
    try:
        return date.fromisoformat(f"{text}-01") if len(text or "") == 7 else today.replace(day=1)
    except ValueError:
        return today.replace(day=1)


def parse_day(text: str, today: date) -> date:
    try:
        return date.fromisoformat(text)
    except (TypeError, ValueError):
        return today


def parse_hour(text: str) -> int | None:
    return int(text) if (text or "").isdigit() and int(text) < 24 else None


def parse_cursor(text: str) -> tuple[datetime, uuid.UUID] | None:
    """A page's place in a day's list, "<when, ISO with its offset>_<id>"; None if it is not one."""
    at, _, row_id = (text or "").rpartition("_")
    try:
        when, ident = datetime.fromisoformat(at), uuid.UUID(row_id)
    except ValueError:
        return None
    return (when, ident) if when.tzinfo else None


def cursor_of(when: datetime, row_id: object) -> str:
    return f"{when.isoformat()}_{row_id}"


DAY_FILTERS = ("q", "outcome", "employee", "dir", "lead")  # the list filters a day's calls take


def day_url(state: dict, path: str = "/calendar/day", **changes: object) -> str:
    """A link from a Calendar day to itself with some of `state` changed (d, tab, hour, show, the
    DAY_FILTERS, before, p): what is unset, "all", or the calls tab is left out of the link."""
    merged = {**state, **changes}
    params = {k: v for k, v in merged.items()
              if v not in (None, "", "all") and not (k == "tab" and v == "calls")}
    return path + "?" + urlencode(params)


# What the month and week count and shade by (?show=): everything (calls and call-backs), the
# calls that became leads, the call-backs, or the overdue ones. "all" is left out of links.
SHOWS = (("all", "Calls"), ("leads", "Became leads"), ("backs", "Call-backs"), ("overdue", "Overdue"))


def parse_show(text: str) -> str:
    return text if text in dict(SHOWS) else "all"


def show_url(path: str, show: str, week: date | None = None, **params: object) -> str:
    """A month (m=) or week (`week`, its Monday) link with the ?show= filter."""
    if week:
        params["from"] = week.isoformat()
    params = {k: v for k, v in {**params, "show": show}.items() if v not in (None, "", "all")}
    return path + ("?" + urlencode(params) if params else "")


def _day_href(on: date, show: str, hour: int | None = None, backs_first: bool = False) -> str:
    """Where a day (or one hour of it) opens for the month's or week's filter: its calls, only
    those that became leads, its call-backs, or only the overdue ones."""
    tab = "backs" if show in ("backs", "overdue") or (show == "all" and backs_first) else "calls"
    return day_url({"d": on.isoformat(), "hour": hour, "tab": tab,
                    "show": "overdue" if show == "overdue" else None, "lead": "1" if show == "leads" else None})


def _measure(show: str, calls: int, leads_n: int, backs: int, late: int) -> int:
    """The number a cell is shaded by, for the filter."""
    return {"leads": leads_n, "backs": backs, "overdue": late}.get(show, calls + backs)


def clock(at: datetime) -> str:
    """"6:00 pm", "10:30 am"."""
    return f"{at:%I:%M}".lstrip("0") + f" {at:%p}".lower()


def day_name(at: datetime, today: date) -> str:
    """"Today", "Tomorrow", "Yesterday", else "Fri 12 Dec"."""
    gap = (at.date() - today).days
    return {0: "Today", 1: "Tomorrow", -1: "Yesterday"}.get(gap, f"{at:%a} {at.day} {at:%b}")


# The lead fields that say what a caller wanted, for a call-back's reason (Home's Callback queue).
REASON_KEYS = ("need", "requirement", "service", "product", "interest", "course", "problem", "enquiry", "purpose")


def _reason(fields: dict) -> str:
    for key, value in fields.items():
        if value and isinstance(value, str) and any(word in key.lower() for word in REASON_KEYS):
            return value
    return ""


def _block(row: dict, tz: ZoneInfo, now: datetime) -> dict:
    at = row["callback_at"].astimezone(tz)
    fields = row["fields"] or {}
    return {"id": row["id"], "call_id": row["call_id"], "at": at, "time": clock(at), "day": day_name(at, now.date()),
            "name": fields.get("name") or leads.mask(row["caller_number"] or "") or "Caller",
            "said": fields.get("callback_time") or "", "area": fields.get("locality") or "", "reason": _reason(fields),
            "outcome": row["outcome"] or "call_back", "done": row["done"], "number": row["caller_number"] or "",
            "overdue": at < now and not row["done"], "employee_id": row["employee_id"],
            "status": "done" if row["done"] else ("overdue" if at < now else (row["outcome"] or "call_back"))}


CELL_CHIPS = 2  # names shown in an hour of the week grid; past that, the hour shows its count
NEXT_LATE, NEXT_SOON = 3, 2  # Next to call: the latest missed call-backs, then the next due today
PAGE = 100  # rows of a day's list a page
HEAT = 5  # shades of busy, in the month and the week
STATUSES = (("booked", "Visit booked"), ("call_back", "Call back"), ("overdue", "Overdue"), ("done", "Done"))
# Each status as SQL, the same as _block's "status": done, overdue (its time passed), else its outcome.
_STATUS_SQL = {"done": "done", "overdue": "NOT done AND callback_at < %(now)s",
               "booked": "NOT done AND callback_at >= %(now)s AND outcome = 'booked'",
               "call_back": "NOT done AND callback_at >= %(now)s AND coalesce(nullif(outcome, ''), 'call_back') = 'call_back'"}
_COLUMNS = "SELECT id, call_id, callback_at, outcome, done, fields, caller_number, employee_id FROM leads"


async def _names(q) -> dict:
    return {r["id"]: r["name"] for r in await q.all("SELECT id, name FROM employees WHERE workspace_id = %(ws)s")}


async def _overdue(q, now: datetime) -> list[dict]:
    """The call-backs whose time passed in the last OVERDUE_DAYS and that are not marked done."""
    return await q.all(_COLUMNS + " WHERE workspace_id = %(ws)s AND NOT done AND callback_at >= %(a)s"
                       " AND callback_at < %(now)s ORDER BY callback_at", a=now - timedelta(days=OVERDUE_DAYS), now=now)


def _when(at: datetime, now: datetime) -> str:
    """"Missed 25 min ago", "Missed 3 h ago", "Missed yesterday, 6:00 pm"; "Due in 20 min", "Due 4:30 pm"."""
    minutes = int(abs((now - at).total_seconds()) // 60)
    if at < now:
        if minutes < 60:
            return f"Missed {max(minutes, 1)} min ago"
        if at.date() == now.date():
            return f"Missed {minutes // 60} h ago"
        day = day_name(at, now.date())
        return f"Missed {day.lower() if day == 'Yesterday' else day}, {clock(at)}"
    return f"Due in {max(minutes, 1)} min" if minutes < 60 else f"Due {clock(at)}"


async def _next_to_call(q, tz: ZoneInfo, now: datetime) -> dict:
    """The Calendar's Next to call: how many call-backs are overdue (missed in the last
    OVERDUE_DAYS, not done) and how many more are due later today, and the few to call first:
    the latest missed (the callers who still remember asking), then the next due today. Each
    with what the call was about and the number to call."""
    end = datetime.combine(now.date() + timedelta(days=1), time(0), tz)
    span = {"a": now - timedelta(days=OVERDUE_DAYS), "now": now, "end": end}
    counts = await q.one(
        "SELECT count(*) FILTER (WHERE callback_at < %(now)s) AS late, count(*) FILTER (WHERE callback_at >= %(now)s) AS soon"
        " FROM leads WHERE workspace_id = %(ws)s AND NOT done AND callback_at >= %(a)s AND callback_at < %(end)s", **span)
    late = await q.all(_COLUMNS + " WHERE workspace_id = %(ws)s AND NOT done AND callback_at >= %(a)s"
                       " AND callback_at < %(now)s ORDER BY callback_at DESC LIMIT %(n)s", **span, n=NEXT_LATE + NEXT_SOON)
    soon = await q.all(_COLUMNS + " WHERE workspace_id = %(ws)s AND NOT done AND callback_at >= %(now)s"
                       " AND callback_at < %(end)s ORDER BY callback_at LIMIT %(n)s", **span, n=NEXT_LATE + NEXT_SOON)
    room = NEXT_LATE + NEXT_SOON
    rows = late[:max(NEXT_LATE, room - len(soon))]
    rows += soon[:room - len(rows)]
    about = {r["id"]: r for r in await q.all(
        "SELECT c.id, c.summary, e.name AS employee FROM calls c"
        " LEFT JOIN employees e ON e.workspace_id = c.workspace_id AND e.id = c.employee_id"
        " WHERE c.workspace_id = %(ws)s AND c.id = ANY(%(ids)s)", ids=[r["call_id"] for r in rows if r["call_id"]])}
    items = []
    for r in rows:
        b = _block(r, tz, now)
        call = about.get(r["call_id"], {})
        items.append({**b, "when": _when(b["at"], now), "phone": r["caller_number"] or "",
                      "summary": call.get("summary") or "", "employee": call.get("employee") or ""})
    return {"late": counts["late"], "soon": counts["soon"], "items": items}


def heat(values: list[int]):
    """A shade, 0 to HEAT, for a count among `values`: by where it falls among the busy ones (its
    quantile), so one very busy day does not leave every other day pale. Counts of HEAT or less
    throughout (a quiet workspace) get a shade a call."""
    busy = sorted(v for v in values if v)
    if not busy:
        return lambda v: 0
    if busy[-1] <= HEAT:
        return lambda v: min(v, HEAT)
    cuts = [busy[len(busy) * k // HEAT] for k in range(1, HEAT)]
    return lambda v: 1 + sum(v >= c for c in cuts) if v else 0


def hour_label(on: date, h: int, tz: ZoneInfo) -> str:
    """"9 am", "12 pm"."""
    return clock(datetime.combine(on, time(h), tz)).replace(":00", "")


def _groups(items: list[dict], label) -> list[dict]:
    """`items` in runs of the same label(item), in order: [{label, items}]."""
    groups: list[dict] = []
    for item in items:
        name = label(item)
        if not groups or groups[-1]["label"] != name:
            groups.append({"label": name, "items": []})
        groups[-1]["items"].append(item)
    return groups


def _listing(blocks: list[dict], show: str, group) -> dict:
    """Counts by status, the blocks of the status `show` (all if it is not one), grouped by `group`."""
    counts = {key: sum(b["status"] == key for b in blocks) for key, _ in STATUSES}
    show = show if show in counts else "all"
    shown = [b for b in blocks if show == "all" or b["status"] == show]
    return {"show": show, "total": len(blocks), "shown": len(shown), "groups": _groups(shown, group),
            "filters": [{"key": "all", "label": "All", "n": len(blocks)}]
                       + [{"key": k, "label": label, "n": counts[k]} for k, label in STATUSES]}


async def month(db: Database, session: Session, tz: ZoneInfo, first: date, now: datetime | None = None,
                show: str = "all") -> dict:
    """The month from `first` (a 1st): each day's calls, how many became leads, its call-backs and
    how many of those are overdue, and a shade for how busy it was; the month's totals; and, while
    it is this month, who to call next (_next_to_call). `show` (SHOWS) picks what the days are shaded by
    and where they open."""
    now = (now or datetime.now(tz)).astimezone(tz)
    show = parse_show(show)
    today, end = now.date(), _month_add(first, 1)
    span = {"a": datetime.combine(first, time(0), tz), "b": datetime.combine(end, time(0), tz), "tz": str(tz)}
    async with db.workspace(session.workspace_id, session.user_id) as q:
        calls = await q.all(
            "SELECT (c.started_at AT TIME ZONE %(tz)s)::date AS d, count(*) AS n, count(l.id) AS leads"
            " FROM calls c LEFT JOIN leads l ON l.call_id = c.id"
            " WHERE c.workspace_id = %(ws)s AND c.started_at >= %(a)s AND c.started_at < %(b)s GROUP BY 1", **span)
        backs = await q.all(
            "SELECT (callback_at AT TIME ZONE %(tz)s)::date AS d, count(*) AS n,"
            " count(*) FILTER (WHERE NOT done AND callback_at < %(now)s) AS late FROM leads"
            " WHERE workspace_id = %(ws)s AND callback_at >= %(a)s AND callback_at < %(b)s GROUP BY 1", **span, now=now)
        current = first <= today < end
        next_up = await _next_to_call(q, tz, now) if current else None
    calls_on = {r["d"]: r for r in calls}
    backs_on = {r["d"]: r for r in backs}
    def measure(d: date) -> int:
        c, b = calls_on.get(d, {}), backs_on.get(d, {})
        return _measure(show, c.get("n", 0), c.get("leads", 0), b.get("n", 0), b.get("late", 0))

    shade = heat([measure(d) for d in set(calls_on) | set(backs_on)])
    weeks, d = [], monday(first)
    while d < end:
        week = []
        for _ in range(7):
            c, b = calls_on.get(d, {}), backs_on.get(d, {})
            n_calls, n_backs = c.get("n", 0), b.get("n", 0)
            week.append({"date": d, "num": d.day, "in": first <= d < end, "today": d == today, "future": d > today,
                         "weekend": d.weekday() >= 5, "calls": n_calls, "leads": c.get("leads", 0),
                         "backs": n_backs, "late": b.get("late", 0),
                         "heat": shade(measure(d)) if first <= d < end else 0,
                         "href": _day_href(d, show, backs_first=d > today and n_backs > 0)})
            d += timedelta(days=1)
        weeks.append(week)
    return {
        "view": "month", "show": show, "first": first, "label": f"{first:%B %Y}", "month_value": f"{first:%Y-%m}",
        "prev": _month_add(first, -1), "next": end, "this_month": today.replace(day=1), "weeks": weeks,
        "totals": {"calls": sum(r["n"] for r in calls), "leads": sum(r["leads"] for r in calls),
                   "backs": sum(r["n"] for r in backs), "late": sum(r["late"] for r in backs)},
        "next_up": next_up,
        "week_link": monday(today if current else first), "day_link": today if current else first,
    }


async def week(db: Database, session: Session, tz: ZoneInfo, start: date, now: datetime | None = None,
               show: str = "all") -> dict:
    """The DAYS from `start` (a Monday) by the hour: each hour's calls and call-backs as counts,
    with the call-backs' names where an hour has no more than CELL_CHIPS; and, this week, the
    overdue call-backs. `show` (SHOWS) picks what the hours are shaded by and what they show."""
    now = (now or datetime.now(tz)).astimezone(tz)
    show = parse_show(show)
    first = datetime.combine(start, time(0), tz)
    span = {"a": first, "b": first + timedelta(days=DAYS), "tz": str(tz)}
    async with db.workspace(session.workspace_id, session.user_id) as q:
        call_cells = await q.all(
            "SELECT (c.started_at AT TIME ZONE %(tz)s)::date AS d,"
            " extract(hour FROM c.started_at AT TIME ZONE %(tz)s)::int AS h, count(*) AS n, count(l.id) AS leads"
            " FROM calls c LEFT JOIN leads l ON l.call_id = c.id"
            " WHERE c.workspace_id = %(ws)s AND c.started_at >= %(a)s AND c.started_at < %(b)s GROUP BY 1, 2", **span)
        back_cells = await q.all(
            "SELECT (callback_at AT TIME ZONE %(tz)s)::date AS d, extract(hour FROM callback_at AT TIME ZONE %(tz)s)::int AS h,"
            " count(*) AS n, count(*) FILTER (WHERE NOT done AND callback_at < %(now)s) AS late FROM leads"
            " WHERE workspace_id = %(ws)s AND callback_at >= %(a)s AND callback_at < %(b)s GROUP BY 1, 2", **span, now=now)
        named = await q.all(
            "SELECT * FROM (SELECT id, call_id, callback_at, outcome, done, fields, caller_number, employee_id,"
            " count(*) OVER (PARTITION BY date_trunc('hour', callback_at AT TIME ZONE %(tz)s)) AS cell_n FROM leads"
            " WHERE workspace_id = %(ws)s AND callback_at >= %(a)s AND callback_at < %(b)s) x"
            " WHERE cell_n <= %(chips)s ORDER BY callback_at", **span, chips=CELL_CHIPS)
        this_week = start == monday(now.date())
        next_up = await _next_to_call(q, tz, now) if this_week else None
        names = await _names(q)
    days = [start + timedelta(days=i) for i in range(DAYS)]
    calls_at = {(r["d"], r["h"]): r["n"] for r in call_cells}
    leads_at = {(r["d"], r["h"]): r["leads"] for r in call_cells}
    backs_at = {(r["d"], r["h"]): r for r in back_cells}
    blocks = [_block(r, tz, now) for r in named]
    for b in blocks:
        b["employee"] = names.get(b["employee_id"], "")
    def measure(k: tuple) -> int:
        b = backs_at.get(k, {})
        return _measure(show, calls_at.get(k, 0), leads_at.get(k, 0), b.get("n", 0), b.get("late", 0))

    shade = heat([measure(k) for k in set(calls_at) | set(backs_at)])
    active = [h for _, h in set(calls_at) | set(backs_at)]
    hours = []
    for h in range(min([9] + active), max([18] + active) + 1):
        cells = []
        for d in days:
            n_calls, back = calls_at.get((d, h), 0), backs_at.get((d, h), {})
            n_backs = back.get("n", 0)
            chips = [b for b in blocks if b["at"].date() == d and b["at"].hour == h
                     and (show != "overdue" or b["overdue"])]
            cells.append({"date": d, "hour": h, "calls": n_calls, "leads": leads_at.get((d, h), 0),
                          "backs": n_backs, "late": back.get("late", 0),
                          "names": [] if show == "leads" else chips,
                          "heat": shade(measure((d, h))), "href": _day_href(d, show, h),
                          "calls_href": _day_href(d, "all", h), "backs_href": _day_href(d, "backs", h)})
        hours.append({"h": h, "label": hour_label(start, h, tz), "cells": cells})
    per_day = [{"calls": sum(n for (d, _), n in calls_at.items() if d == day),
                "leads": sum(n for (d, _), n in leads_at.items() if d == day),
                "backs": sum(r["n"] for (d, _), r in backs_at.items() if d == day),
                "late": sum(r["late"] for (d, _), r in backs_at.items() if d == day)} for day in days]
    return {
        "view": "week", "show": show, "hours": hours, "next_up": next_up,
        "days": [{"date": d, "dow": f"{d:%a}", "num": d.day, "month": f"{d:%b}", "today": d == now.date(),
                  "weekend": d.weekday() >= 5, "href": _day_href(d, show), **per_day[i]} for i, d in enumerate(days)],
        "total": sum(r["n"] for r in back_cells), "calls_total": sum(calls_at.values()),
        "totals": {"calls": sum(calls_at.values()), "leads": sum(leads_at.values()),
                   "backs": sum(r["n"] for r in back_cells), "late": sum(r["late"] for r in back_cells)},
        "start": start, "prev": start - timedelta(days=7), "next": start + timedelta(days=7),
        "this_week": monday(now.date()), "month_link": start.replace(day=1),
        "day_link": now.date() if this_week else start,
        "range": f"{days[0].day} {days[0]:%b} – {days[-1].day} {days[-1]:%b %Y}",
    }


async def day(db: Database, session: Session, tz: ZoneInfo, on: date, *, tab: str = "calls", show: str = "all",
              hour: int | None = None, filters: dict | None = None, cursor: str = "", page: int = 1,
              now: datetime | None = None) -> dict:
    """One day's log: its calls (tab "calls", newest first, with the list filters) or its
    call-backs (tab "backs", in time order, by status), PAGE at a time from `cursor`, narrowed to
    one `hour` if given; how many there are in each hour (the hour bar) and in all."""
    now = (now or datetime.now(tz)).astimezone(tz)
    tab = tab if tab in ("calls", "backs") else "calls"
    filters = {**leads.NO_FILTERS, **(filters or {}), "range": "", "sort": "", "open": ""}
    start = datetime.combine(on, time(0), tz)
    whole = (start, start + timedelta(days=1))
    span = (datetime.combine(on, time(hour), tz), datetime.combine(on, time(hour), tz) + timedelta(hours=1)) \
        if hour is not None else whole
    place = parse_cursor(cursor)
    page = page if place and page > 1 else 1
    async with db.workspace(session.workspace_id, session.user_id) as q:
        counts = await q.one(
            "SELECT (SELECT count(*) FROM calls WHERE workspace_id = %(ws)s AND started_at >= %(a)s AND started_at < %(b)s)"
            " AS calls, (SELECT count(*) FROM leads WHERE workspace_id = %(ws)s AND callback_at >= %(a)s"
            " AND callback_at < %(b)s) AS backs", a=whole[0], b=whole[1])
    out = {"mode": "day", "on": on, "title": f"{on:%A} {on.day} {on:%B %Y}", "day_label": day_name(start, now.date()),
           "week": monday(on), "month": on.replace(day=1), "prev": on - timedelta(days=1), "next": on + timedelta(days=1),
           "tab": tab, "tab_counts": counts, "hour": hour, "page": page, "first_n": (page - 1) * PAGE + 1,
           "call_filters": filters, "show": "all", "next_cursor": "", "today": now.date()}

    if tab == "calls":
        by_hour = await leads.calls_by_hour(db, session, filters, whole, tz)
        rows = await leads.calls_list(db, session, filters, between=span, before=place, limit=PAGE + 1)
        more, rows = len(rows) > PAGE, rows[:PAGE]
        for r in rows:
            r["at"] = r["started_at"].astimezone(tz)
            r["time"] = clock(r["at"])
        groups = _groups(rows, lambda r: r["at"].hour)
        for g in groups:
            g["hour"], g["n"], g["label"] = g["label"], by_hour.get(g["label"], 0), hour_label(on, g["label"], tz)
        out.update(groups=groups, shown=len(rows),
                   total=by_hour.get(hour, 0) if hour is not None else sum(by_hour.values()),
                   next_cursor=cursor_of(rows[-1]["started_at"], rows[-1]["id"]) if more else "")
    else:
        show = show if show in _STATUS_SQL else "all"
        status = f" AND ({_STATUS_SQL[show]})" if show != "all" else ""
        after = " AND (callback_at, id) > (%(at)s, %(aid)s)" if place else ""
        at, aid = place or (None, None)
        async with db.workspace(session.workspace_id, session.user_id) as q:
            by_hour = {r["h"]: r["n"] for r in await q.all(
                "SELECT extract(hour FROM callback_at AT TIME ZONE %(tz)s)::int AS h, count(*) AS n FROM leads"
                " WHERE workspace_id = %(ws)s AND callback_at >= %(a)s AND callback_at < %(b)s" + status + " GROUP BY 1",
                a=whole[0], b=whole[1], tz=str(tz), now=now)}
            tally = await q.one(
                "SELECT count(*) AS n_all, " + ", ".join(f"count(*) FILTER (WHERE {sql}) AS {k}" for k, sql in _STATUS_SQL.items())
                + " FROM leads WHERE workspace_id = %(ws)s AND callback_at >= %(a)s AND callback_at < %(b)s",
                a=span[0], b=span[1], now=now)
            rows = await q.all(_COLUMNS + " WHERE workspace_id = %(ws)s AND callback_at >= %(a)s AND callback_at < %(b)s"
                               + status + after + " ORDER BY callback_at, id LIMIT %(n)s",
                               a=span[0], b=span[1], now=now, at=at, aid=aid, n=PAGE + 1)
            names = await _names(q)
        more, rows = len(rows) > PAGE, rows[:PAGE]
        blocks = [_block(r, tz, now) for r in rows]
        for b in blocks:
            b["employee"] = names.get(b["employee_id"], "")
        groups = _groups(blocks, lambda b: b["at"].hour)
        for g in groups:
            g["hour"], g["n"], g["label"] = g["label"], by_hour.get(g["label"], 0), hour_label(on, g["label"], tz)
        out.update(groups=groups, shown=len(blocks), show=show,
                   total=tally[show] if show != "all" else tally["n_all"],
                   filters=[{"key": "all", "label": "All", "n": tally["n_all"]}]
                           + [{"key": k, "label": label, "n": tally[k]} for k, label in STATUSES],
                   next_cursor=cursor_of(rows[-1]["callback_at"], rows[-1]["id"]) if more else "")
    shade = heat(list(by_hour.values()))
    out["hour_bar"] = [{"h": h, "label": hour_label(on, h, tz), "n": n, "heat": shade(n)} for h, n in sorted(by_hour.items())]
    out["day_total"] = sum(by_hour.values())
    return out


async def overdue_all(db: Database, session: Session, tz: ZoneInfo, now: datetime | None = None) -> dict:
    """Every call-back whose agreed time passed in the last OVERDUE_DAYS and that is not done, by day."""
    now = (now or datetime.now(tz)).astimezone(tz)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        rows = await _overdue(q, now)
        names = await _names(q)
    blocks = [_block(r, tz, now) for r in rows]
    for b in blocks:
        b["employee"] = names.get(b["employee_id"], "")
    return {**_listing(blocks, "all", lambda b: b["day"]), "title": "Overdue call-backs", "mode": "overdue",
            "week": monday(now.date()), "month": now.date().replace(day=1)}


async def coming_up(db: Database, session: Session, tz: ZoneInfo, n: int = 5,
                    now: datetime | None = None) -> list[dict]:
    """Home's "Call back next": the next `n` call-backs not marked done, overdue ones first."""
    now = (now or datetime.now(tz)).astimezone(tz)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        rows = await q.all(_COLUMNS + " WHERE workspace_id = %(ws)s AND NOT done AND callback_at >= %(a)s"
                           " ORDER BY callback_at LIMIT %(n)s", a=now - timedelta(days=OVERDUE_DAYS), n=n)
    return [_block(r, tz, now) for r in rows]


STALE_DAYS = 3  # an overdue call-back older than this is stale: Home folds it apart from the due ones
HOME_ROWS = 5  # Home's due call-backs; the stale ones show as many, folded
SNOOZE_HOUR = 10  # "Tomorrow 10 am"
# Home's order: overdue, then due within a day, then later; then the readiest caller (a booked
# visit, then an asked-for call-back, then the rest), then who gave the most details; then the time.
_READY_ORDER = (" ORDER BY CASE WHEN callback_at < %(now)s THEN 0 WHEN callback_at < %(now)s + interval '1 day' THEN 1"
                " ELSE 2 END, CASE outcome WHEN 'booked' THEN 0 WHEN 'call_back' THEN 1 ELSE 2 END,"
                " (SELECT count(*) FROM jsonb_object_keys(coalesce(fields, '{}'::jsonb))) DESC, callback_at")


def relative(at: datetime, now: datetime) -> str:
    """"7 days overdue", "3 h overdue", "25 min overdue"; "in 20 min", "in 2 h", "Tomorrow, 6:00 pm"."""
    seconds = (at - now).total_seconds()
    minutes = int(abs(seconds) // 60)
    if seconds < 0:
        if minutes < 60:
            return f"{max(minutes, 1)} min overdue"
        if minutes < 24 * 60:
            return f"{minutes // 60} h overdue"
        days = minutes // (24 * 60)
        return f"{days} day{'' if days == 1 else 's'} overdue"
    if minutes < 60:
        return f"in {max(minutes, 1)} min"
    if minutes < 6 * 60:
        return f"in {minutes // 60} h"
    return f"{day_name(at, now.date())}, {clock(at)}"


async def home_callbacks(db: Database, session: Session, tz: ZoneInfo, n: int = HOME_ROWS,
                         now: datetime | None = None) -> dict:
    """Home's Call backs: the due ones (overdue up to STALE_DAYS, then upcoming), most urgent and
    readiest first; the stale ones (overdue STALE_DAYS to OVERDUE_DAYS) apart; and their counts."""
    now = (now or datetime.now(tz)).astimezone(tz)
    stale_from, oldest = now - timedelta(days=STALE_DAYS), now - timedelta(days=OVERDUE_DAYS)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        soon = await q.all(_COLUMNS + " WHERE workspace_id = %(ws)s AND NOT done AND callback_at >= %(a)s"
                           + _READY_ORDER + " LIMIT %(n)s", a=stale_from, now=now, n=n)
        stale = await q.all(_COLUMNS + " WHERE workspace_id = %(ws)s AND NOT done AND callback_at >= %(a)s"
                            " AND callback_at < %(b)s" + _READY_ORDER + " LIMIT %(n)s",
                            a=oldest, b=stale_from, now=now, n=n)
        counts = await q.one(
            "SELECT count(*) FILTER (WHERE callback_at >= %(b)s) AS soon,"
            " count(*) FILTER (WHERE callback_at < %(b)s) AS stale,"
            " count(*) FILTER (WHERE callback_at < %(now)s) AS overdue"
            " FROM leads WHERE workspace_id = %(ws)s AND NOT done AND callback_at >= %(a)s",
            a=oldest, b=stale_from, now=now)

    def row(r: dict) -> dict:
        b = _block(r, tz, now)
        pick = b["at"] if b["at"] > now else snooze_until("tomorrow", tz, now)  # Pick a time starts in the future
        return {**b, "when": relative(b["at"], now), "at_input": f"{pick:%Y-%m-%dT%H:%M}"}
    return {"soon": [row(r) for r in soon], "stale": [row(r) for r in stale],
            "soon_total": counts["soon"], "stale_total": counts["stale"], "overdue_total": counts["overdue"]}


def snooze_until(choice: str, tz: ZoneInfo, now: datetime | None = None) -> datetime | None:
    """A snooze button's new time: "1h" an hour from now (to the next 5 minutes), "tomorrow" 10 am tomorrow."""
    now = (now or datetime.now(tz)).astimezone(tz)
    if choice == "1h":
        later = now + timedelta(hours=1)
        return later.replace(second=0, microsecond=0) + timedelta(minutes=-later.minute % 5)
    if choice == "tomorrow":
        return datetime.combine(now.date() + timedelta(days=1), time(SNOOZE_HOUR), tz)
    return None
