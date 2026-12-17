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


def parse_employee(text: str) -> str:
    """The ?employee= AI employee's id, or "" (everyone) for anything that is not one."""
    try:
        return str(uuid.UUID(text))
    except (TypeError, ValueError, AttributeError):
        return ""


def _emp(employee: str, column: str = "employee_id") -> str:
    """The SQL narrowing a query to one AI employee (%(emp)s), or nothing for everyone."""
    return f" AND {column} = %(emp)s" if employee else ""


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
                show: str = "all", employee: str = "", sel: date | None = None) -> dict:
    """The month from `first` (a 1st): each day's calls, how many became leads, its call-backs and
    how many of those are overdue, and a shade for how busy it was; and the month's totals. `show` (SHOWS) picks what the days are shaded by
    and where they open. `employee` narrows it to one AI employee's calls and leads; `sel` is the day
    chosen beside the month (Calendar 17 Dec 2026), ringed. Each day also counts its booked visits
    (appointments, with the name when there is one) apart from its other call-backs."""
    now = (now or datetime.now(tz)).astimezone(tz)
    show = parse_show(show)
    today, end = now.date(), _month_add(first, 1)
    span = {"a": datetime.combine(first, time(0), tz), "b": datetime.combine(end, time(0), tz), "tz": str(tz),
            "emp": employee or None}
    async with db.workspace(session.workspace_id, session.user_id) as q:
        calls = await q.all(
            "SELECT (c.started_at AT TIME ZONE %(tz)s)::date AS d, count(*) AS n, count(l.id) AS leads"
            " FROM calls c LEFT JOIN leads l ON l.call_id = c.id"
            " WHERE c.workspace_id = %(ws)s AND c.started_at >= %(a)s AND c.started_at < %(b)s"
            + _emp(employee, "c.employee_id") + " GROUP BY 1", **span)
        backs = await q.all(
            "SELECT (callback_at AT TIME ZONE %(tz)s)::date AS d, count(*) AS n,"
            " count(*) FILTER (WHERE NOT done AND callback_at < %(now)s) AS late,"
            " count(*) FILTER (WHERE outcome = 'booked') AS appts,"
            " count(*) FILTER (WHERE NOT done AND callback_at < %(now)s AND outcome IS DISTINCT FROM 'booked') AS late_cb,"
            " min(nullif(fields->>'name', '')) FILTER (WHERE outcome = 'booked') AS appt_name FROM leads"
            " WHERE workspace_id = %(ws)s AND callback_at >= %(a)s AND callback_at < %(b)s" + _emp(employee)
            + " GROUP BY 1", **span, now=now)
        current = first <= today < end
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
            appts = b.get("appts", 0)
            week.append({"date": d, "num": d.day, "in": first <= d < end, "today": d == today, "future": d > today,
                         "weekend": d.weekday() >= 5, "calls": n_calls, "leads": c.get("leads", 0),
                         "backs": n_backs, "late": b.get("late", 0), "appts": appts,
                         "appt_name": (b.get("appt_name") or "") if appts == 1 else "",
                         "cbs": n_backs - appts - b.get("late_cb", 0), "sel": d == sel,
                         "heat": shade(measure(d)) if first <= d < end else 0,
                         "href": _day_href(d, show, backs_first=d > today and n_backs > 0),
                         "calls_href": _day_href(d, "leads" if show == "leads" else "all"),
                         "backs_href": _day_href(d, "backs"), "late_href": _day_href(d, "overdue")})
            d += timedelta(days=1)
        weeks.append(week)
    return {
        "view": "month", "show": show, "first": first, "label": f"{first:%B %Y}", "month_value": f"{first:%Y-%m}",
        "prev": _month_add(first, -1), "next": end, "this_month": today.replace(day=1), "weeks": weeks,
        "totals": {"calls": sum(r["n"] for r in calls), "leads": sum(r["leads"] for r in calls),
                   "backs": sum(r["n"] for r in backs), "late": sum(r["late"] for r in backs)},
        "week_link": monday(today if current else first), "day_link": today if current else first,
    }


async def week(db: Database, session: Session, tz: ZoneInfo, start: date, now: datetime | None = None,
               show: str = "all", employee: str = "") -> dict:
    """The DAYS from `start` (a Monday) by the hour: each hour's calls and call-backs as counts,
    with the call-backs' names where an hour has no more than CELL_CHIPS. `show` (SHOWS) picks what the hours are shaded by and what they show."""
    now = (now or datetime.now(tz)).astimezone(tz)
    show = parse_show(show)
    first = datetime.combine(start, time(0), tz)
    span = {"a": first, "b": first + timedelta(days=DAYS), "tz": str(tz), "emp": employee or None}
    async with db.workspace(session.workspace_id, session.user_id) as q:
        call_cells = await q.all(
            "SELECT (c.started_at AT TIME ZONE %(tz)s)::date AS d,"
            " extract(hour FROM c.started_at AT TIME ZONE %(tz)s)::int AS h, count(*) AS n, count(l.id) AS leads"
            " FROM calls c LEFT JOIN leads l ON l.call_id = c.id"
            " WHERE c.workspace_id = %(ws)s AND c.started_at >= %(a)s AND c.started_at < %(b)s"
            + _emp(employee, "c.employee_id") + " GROUP BY 1, 2", **span)
        back_cells = await q.all(
            "SELECT (callback_at AT TIME ZONE %(tz)s)::date AS d, extract(hour FROM callback_at AT TIME ZONE %(tz)s)::int AS h,"
            " count(*) AS n, count(*) FILTER (WHERE NOT done AND callback_at < %(now)s) AS late FROM leads"
            " WHERE workspace_id = %(ws)s AND callback_at >= %(a)s AND callback_at < %(b)s" + _emp(employee)
            + " GROUP BY 1, 2", **span, now=now)
        named = await q.all(
            "SELECT * FROM (SELECT id, call_id, callback_at, outcome, done, fields, caller_number, employee_id,"
            " count(*) OVER (PARTITION BY date_trunc('hour', callback_at AT TIME ZONE %(tz)s)) AS cell_n FROM leads"
            " WHERE workspace_id = %(ws)s AND callback_at >= %(a)s AND callback_at < %(b)s" + _emp(employee) + ") x"
            " WHERE cell_n <= %(chips)s ORDER BY callback_at", **span, chips=CELL_CHIPS)
        this_week = start == monday(now.date())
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
        "view": "week", "show": show, "hours": hours,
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


# The Calendar as designed (17 Dec 2026): four cards over the month, the chosen day beside it as a
# timeline of its calls and call-backs, and under it the call-backs that need someone: overdue,
# due today, upcoming. Each narrowed to one AI employee when the page is.
AGENDA = 30  # events in the chosen day's timeline; past that, the day's own log has them all
ATTENTION = 8  # rows in each of Needs your attention's tabs
UPCOMING_DAYS = 7  # how far ahead Upcoming looks
APPT_DAYS = 30  # the Appointments booked card counts this many days, against as many before


def late_by(at: datetime, now: datetime) -> str:
    """How long ago `at` passed: "25 min", "10 hr 24 min", "2 days 3 hr" (and, turned round, how
    long until it comes: late_by(now, at))."""
    minutes = max(int((now - at).total_seconds() // 60), 1)
    if minutes < 60:
        return f"{minutes} min"
    if minutes < 24 * 60:
        hours, rest = divmod(minutes, 60)
        return f"{hours} hr {rest} min" if rest else f"{hours} hr"
    days, rest = divmod(minutes, 24 * 60)
    return f"{days} day{'' if days == 1 else 's'}" + (f" {rest // 60} hr" if rest // 60 else "")


def duration(seconds: int | None) -> str:
    """"37 s", "4 min 5 s", "12 min"."""
    seconds = int(seconds or 0)
    if seconds < 60:
        return f"{seconds} s"
    minutes, rest = divmod(seconds, 60)
    return f"{minutes} min {rest} s" if rest and minutes < 10 else f"{minutes} min"


_BACK_ROWS = ("SELECT l.id, l.call_id, l.callback_at, l.outcome, l.done, l.fields, l.caller_number, l.employee_id,"
              " c.summary, e.name AS employee_name, e.voice AS employee_voice FROM leads l"
              " LEFT JOIN calls c ON c.workspace_id = l.workspace_id AND c.id = l.call_id"
              " LEFT JOIN employees e ON e.workspace_id = l.workspace_id AND e.id = l.employee_id"
              " WHERE l.workspace_id = %(ws)s")


def _back(row: dict, tz: ZoneInfo, now: datetime) -> dict:
    """A call-back for the chosen day and Needs your attention: _block's, with what the call was
    about, who took it, how late it is, and where it opens (its call, else the lead on Leads)."""
    b = _block(row, tz, now)
    return {**b, "summary": row["summary"] or b["reason"] or "", "employee": row["employee_name"] or "",
            "employee_voice": row["employee_voice"] or "", "appt": b["outcome"] == "booked",
            "late_by": late_by(b["at"], now) if b["overdue"] else "", "when": f"{b['day']}, {b['time']}",
            "due": "" if b["overdue"] or b["done"] else "In " + late_by(now, b["at"]),
            "href": f"/conversations/{row['call_id']}?from=leads" if row["call_id"] else f"/leads?sel={row['id']}"}


async def day_agenda(db: Database, session: Session, tz: ZoneInfo, on: date, employee: str = "",
                     now: datetime | None = None) -> dict:
    """The day chosen beside the month: its calls and its call-backs (visits booked apart) counted,
    and the first AGENDA of them in time order, as one timeline."""
    now = (now or datetime.now(tz)).astimezone(tz)
    start = datetime.combine(on, time(0), tz)
    span = {"a": start, "b": start + timedelta(days=1), "emp": employee or None, "n": AGENDA}
    async with db.workspace(session.workspace_id, session.user_id) as q:
        counts = await q.one(
            "SELECT (SELECT count(*) FROM calls c WHERE c.workspace_id = %(ws)s AND c.started_at >= %(a)s"
            " AND c.started_at < %(b)s" + _emp(employee, "c.employee_id") + ") AS calls,"
            " (SELECT count(*) FILTER (WHERE outcome IS DISTINCT FROM 'booked') FROM leads WHERE workspace_id = %(ws)s"
            " AND callback_at >= %(a)s AND callback_at < %(b)s" + _emp(employee) + ") AS backs,"
            " (SELECT count(*) FILTER (WHERE outcome = 'booked') FROM leads WHERE workspace_id = %(ws)s"
            " AND callback_at >= %(a)s AND callback_at < %(b)s" + _emp(employee) + ") AS appts", **span)
        calls = await q.all(
            "SELECT c.id, c.started_at, c.duration_s, c.direction, c.from_number, c.to_number, c.outcome,"
            " l.fields->>'name' AS name FROM calls c"
            " LEFT JOIN leads l ON l.workspace_id = c.workspace_id AND l.call_id = c.id"
            " WHERE c.workspace_id = %(ws)s AND c.started_at >= %(a)s AND c.started_at < %(b)s"
            + _emp(employee, "c.employee_id") + " ORDER BY c.started_at LIMIT %(n)s", **span)
        backs = await q.all(_BACK_ROWS + " AND l.callback_at >= %(a)s AND l.callback_at < %(b)s"
                            + _emp(employee, "l.employee_id") + " ORDER BY l.callback_at LIMIT %(n)s", **span)
    events = []
    for c in calls:
        at = c["started_at"].astimezone(tz)
        out = c["direction"] == "outbound"
        events.append({"kind": "call", "at": at, "time": clock(at), "out": out,
                       "title": f"{'Outgoing' if out else 'Incoming'} call · {duration(c['duration_s'])}",
                       "name": c["name"] or "", "number": (c["to_number"] if out else c["from_number"]) or "",
                       "outcome": c["outcome"] or "", "href": f"/conversations/{c['id']}?from=calendar&d={on.isoformat()}"})
    for r in backs:
        b = _back(r, tz, now)
        events.append({**b, "kind": "back",
                       "title": ("Appointment" if b["appt"] else "Callback") + (" (Overdue)" if b["overdue"] else "")})
    events.sort(key=lambda e: e["at"])
    shown = events[:AGENDA]
    return {"on": on, "title": f"{on:%A}, {on.day} {on:%B %Y}", "today": on == now.date(), "counts": counts,
            "events": shown, "more": counts["calls"] + counts["backs"] + counts["appts"] - len(shown),
            "href": day_url({"d": on.isoformat()})}


async def attention(db: Database, session: Session, tz: ZoneInfo, employee: str = "",
                    now: datetime | None = None) -> dict:
    """Needs your attention: the call-backs not done that were missed (in the last OVERDUE_DAYS),
    are due later today, or are due in the UPCOMING_DAYS after; how many of each and the first
    ATTENTION, the most overdue and the soonest first."""
    now = (now or datetime.now(tz)).astimezone(tz)
    tomorrow = datetime.combine(now.date() + timedelta(days=1), time(0), tz)
    spans = {"overdue": (now - timedelta(days=OVERDUE_DAYS), now, "ASC"), "today": (now, tomorrow, "ASC"),
             "upcoming": (tomorrow, tomorrow + timedelta(days=UPCOMING_DAYS), "ASC")}
    tabs = []
    async with db.workspace(session.workspace_id, session.user_id) as q:
        for key, (a, b, order) in spans.items():
            where = " AND NOT l.done AND l.callback_at >= %(a)s AND l.callback_at < %(b)s" + _emp(employee, "l.employee_id")
            n = (await q.one("SELECT count(*) AS n FROM leads l WHERE l.workspace_id = %(ws)s" + where,
                             a=a, b=b, emp=employee or None))["n"]
            rows = await q.all(_BACK_ROWS + where + f" ORDER BY l.callback_at {order} LIMIT %(n)s",
                               a=a, b=b, emp=employee or None, n=ATTENTION)
            tabs.append({"key": key, "n": n, "rows": [_back(r, tz, now) for r in rows]})
    return {"tabs": tabs, "total": sum(t["n"] for t in tabs), "today": now.date()}


async def calendar_cards(db: Database, session: Session, tz: ZoneInfo, employee: str = "",
                         now: datetime | None = None) -> list[dict]:
    """The four cards over the Calendar, as on Home and Leads: today's call-backs (done and to
    go), the overdue ones, the visits booked in the last APPT_DAYS against the APPT_DAYS before,
    and the calls of the last 7 days against the 7 before; each with its last 7 days as a wave."""
    from dashboard.performance import percent_change, wave
    now = (now or datetime.now(tz)).astimezone(tz)
    today = now.date()
    week = [today - timedelta(days=6 - i) for i in range(7)]
    midnight = datetime.combine(today, time(0), tz)
    span = {"tz": str(tz), "emp": employee or None, "now": now, "today": midnight,
            "tomorrow": midnight + timedelta(days=1), "wk": midnight - timedelta(days=13),
            "appt": midnight - timedelta(days=2 * APPT_DAYS - 1), "late": now - timedelta(days=OVERDUE_DAYS)}
    async with db.workspace(session.workspace_id, session.user_id) as q:
        calls = {r["d"]: r["n"] for r in await q.all(
            "SELECT (started_at AT TIME ZONE %(tz)s)::date AS d, count(*) AS n FROM calls"
            " WHERE workspace_id = %(ws)s AND started_at >= %(wk)s" + _emp(employee) + " GROUP BY 1", **span)}
        booked = {r["d"]: r["n"] for r in await q.all(
            "SELECT (created_at AT TIME ZONE %(tz)s)::date AS d, count(*) AS n FROM leads"
            " WHERE workspace_id = %(ws)s AND outcome = 'booked' AND created_at >= %(appt)s" + _emp(employee)
            + " GROUP BY 1", **span)}
        backs = {r["d"]: r for r in await q.all(
            "SELECT (callback_at AT TIME ZONE %(tz)s)::date AS d, count(*) AS n,"
            " count(*) FILTER (WHERE NOT done AND callback_at < %(now)s) AS late FROM leads"
            " WHERE workspace_id = %(ws)s AND callback_at >= %(wk)s AND callback_at < %(tomorrow)s" + _emp(employee)
            + " GROUP BY 1", **span)}
        now_counts = await q.one(
            "SELECT count(*) FILTER (WHERE callback_at >= %(today)s AND callback_at < %(tomorrow)s) AS today,"
            " count(*) FILTER (WHERE done AND callback_at >= %(today)s AND callback_at < %(tomorrow)s) AS done,"
            " count(*) FILTER (WHERE NOT done AND callback_at >= %(late)s AND callback_at < %(now)s) AS late"
            " FROM leads WHERE workspace_id = %(ws)s AND callback_at >= %(late)s" + _emp(employee), **span)

    def total(counts: dict, days: int, back: int = 0) -> int:
        first = today - timedelta(days=days * (back + 1) - 1)
        return sum(n for d, n in counts.items() if first <= d <= first + timedelta(days=days - 1))

    to_go = now_counts["today"] - now_counts["done"]
    calls_now, calls_before = total(calls, 7), total(calls, 7, 1)
    appts_now, appts_before = total(booked, APPT_DAYS), total(booked, APPT_DAYS, 1)
    day_href = day_url({"d": today.isoformat(), "tab": "backs"})
    return [
        {"label": "Today's callbacks", "n": now_counts["today"], "href": day_href, "icon": "callback", "tone": "green",
         "note": f"{now_counts['done']} done · {to_go} to go" if now_counts["today"] else "None due today",
         "wave": wave([backs.get(d, {}).get("n", 0) for d in week])},
        {"label": "Overdue callbacks", "n": now_counts["late"], "href": "/calendar/overdue", "icon": "alert",
         "tone": "red", "note": "Needs your attention" if now_counts["late"] else "All caught up",
         "wave": wave([backs.get(d, {}).get("late", 0) for d in week])},
        {"label": "Appointments booked", "n": appts_now, "href": "/leads?stage=booked", "icon": "calendar",
         "tone": "violet", "change": percent_change(appts_now, appts_before), "vs": "vs last month",
         "note": "" if appts_before else f"Last {APPT_DAYS} days", "wave": wave([booked.get(d, 0) for d in week])},
        {"label": "Total calls", "n": calls_now, "href": "/conversations", "icon": "phone", "tone": "green",
         "change": percent_change(calls_now, calls_before), "note": "" if calls_before else "Last 7 days",
         "wave": wave([calls.get(d, 0) for d in week])},
    ]


def callback_default(on: date, tz: ZoneInfo, now: datetime | None = None) -> dict:
    """What the Schedule callback form starts with: the chosen day (today if that has passed) at
    10 am, or today at the next whole hour once 10 am has gone; the earliest date it takes."""
    now = (now or datetime.now(tz)).astimezone(tz)
    day = max(on, now.date())
    at = datetime.combine(day, time(10), tz)
    if at <= now:
        at = (now + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    return {"date": f"{at:%Y-%m-%d}", "time": f"{at:%H:%M}", "min": f"{now:%Y-%m-%d}"}
