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


DAY_FILTERS = ("q", "outcome", "employee", "dir")  # the list filters a day's calls take


def day_url(state: dict, path: str = "/calendar/day", **changes: object) -> str:
    """A link from a Calendar day to itself with some of `state` changed (d, tab, hour, show, the
    DAY_FILTERS, before, p): what is unset, "all", or the calls tab is left out of the link."""
    merged = {**state, **changes}
    params = {k: v for k, v in merged.items()
              if v not in (None, "", "all") and not (k == "tab" and v == "calls")}
    return path + "?" + urlencode(params)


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
    return {"id": row["id"], "call_id": row["call_id"], "at": at, "time": clock(at), "day": day_name(at, now.date()),
            "name": fields.get("name") or leads.mask(row["caller_number"] or "") or "Caller",
            "said": fields.get("callback_time") or "", "area": fields.get("locality") or "",
            "outcome": row["outcome"] or "call_back", "done": row["done"],
            "overdue": at < now and not row["done"], "employee_id": row["employee_id"],
            "status": "done" if row["done"] else ("overdue" if at < now else (row["outcome"] or "call_back"))}


CELL_CHIPS = 2  # names shown in an hour of the week grid; past that, the hour shows its count
OVERDUE_SHOWN = 5  # names in the overdue strip; the rest are on the overdue page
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


async def month(db: Database, session: Session, tz: ZoneInfo, first: date, now: datetime | None = None) -> dict:
    """The month from `first` (a 1st): each day's calls, how many became leads, its call-backs and
    how many of those are overdue, and a shade for how busy it was; the month's totals; and, while
    it is this month, the overdue call-backs."""
    now = (now or datetime.now(tz)).astimezone(tz)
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
        missed = await _overdue(q, now) if current else []
        names = await _names(q) if missed else {}
    calls_on = {r["d"]: r for r in calls}
    backs_on = {r["d"]: r for r in backs}
    shade = heat([calls_on[d]["n"] + (backs_on[d]["n"] if d in backs_on else 0) for d in calls_on]
                 + [backs_on[d]["n"] for d in backs_on if d not in calls_on])
    weeks, d = [], monday(first)
    while d < end:
        week = []
        for _ in range(7):
            c, b = calls_on.get(d, {}), backs_on.get(d, {})
            n_calls, n_backs = c.get("n", 0), b.get("n", 0)
            week.append({"date": d, "num": d.day, "in": first <= d < end, "today": d == today, "future": d > today,
                         "weekend": d.weekday() >= 5, "calls": n_calls, "leads": c.get("leads", 0),
                         "backs": n_backs, "late": b.get("late", 0),
                         "heat": shade(n_calls + n_backs) if first <= d < end else 0})
            d += timedelta(days=1)
        weeks.append(week)
    overdue = [_block(r, tz, now) for r in missed]
    for o in overdue:
        o["employee"] = names.get(o["employee_id"], "")
    return {
        "view": "month", "first": first, "label": f"{first:%B %Y}", "month_value": f"{first:%Y-%m}",
        "prev": _month_add(first, -1), "next": end, "this_month": today.replace(day=1), "weeks": weeks,
        "totals": {"calls": sum(r["n"] for r in calls), "leads": sum(r["leads"] for r in calls),
                   "backs": sum(r["n"] for r in backs), "late": sum(r["late"] for r in backs)},
        "overdue": overdue, "overdue_shown": OVERDUE_SHOWN,
        "week_link": monday(today if current else first), "day_link": today if current else first,
    }


async def week(db: Database, session: Session, tz: ZoneInfo, start: date, now: datetime | None = None) -> dict:
    """The DAYS from `start` (a Monday) by the hour: each hour's calls and call-backs as counts,
    with the call-backs' names where an hour has no more than CELL_CHIPS; and, this week, the
    overdue call-backs."""
    now = (now or datetime.now(tz)).astimezone(tz)
    first = datetime.combine(start, time(0), tz)
    span = {"a": first, "b": first + timedelta(days=DAYS), "tz": str(tz)}
    async with db.workspace(session.workspace_id, session.user_id) as q:
        call_cells = await q.all(
            "SELECT (started_at AT TIME ZONE %(tz)s)::date AS d, extract(hour FROM started_at AT TIME ZONE %(tz)s)::int AS h,"
            " count(*) AS n FROM calls WHERE workspace_id = %(ws)s AND started_at >= %(a)s AND started_at < %(b)s"
            " GROUP BY 1, 2", **span)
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
        missed = await _overdue(q, now) if this_week else []
        names = await _names(q)
    days = [start + timedelta(days=i) for i in range(DAYS)]
    calls_at = {(r["d"], r["h"]): r["n"] for r in call_cells}
    backs_at = {(r["d"], r["h"]): r for r in back_cells}
    blocks = [_block(r, tz, now) for r in named]
    for b in blocks:
        b["employee"] = names.get(b["employee_id"], "")
    shade = heat([calls_at.get(k, 0) + (backs_at[k]["n"] if k in backs_at else 0) for k in set(calls_at) | set(backs_at)])
    active = [h for _, h in set(calls_at) | set(backs_at)]
    hours = []
    for h in range(min([9] + active), max([18] + active) + 1):
        cells = []
        for d in days:
            n_calls, back = calls_at.get((d, h), 0), backs_at.get((d, h), {})
            n_backs = back.get("n", 0)
            cells.append({"date": d, "hour": h, "calls": n_calls, "backs": n_backs, "late": back.get("late", 0),
                          "names": [b for b in blocks if b["at"].date() == d and b["at"].hour == h],
                          "heat": shade(n_calls + n_backs)})
        hours.append({"h": h, "label": hour_label(start, h, tz), "cells": cells})
    overdue = [_block(r, tz, now) for r in missed]
    for o in overdue:
        o["employee"] = names.get(o["employee_id"], "")
    per_day = [{"calls": sum(n for (d, _), n in calls_at.items() if d == day),
                "backs": sum(r["n"] for (d, _), r in backs_at.items() if d == day),
                "late": sum(r["late"] for (d, _), r in backs_at.items() if d == day)} for day in days]
    return {
        "view": "week", "hours": hours, "overdue": overdue, "overdue_shown": OVERDUE_SHOWN,
        "days": [{"date": d, "dow": f"{d:%a}", "num": d.day, "month": f"{d:%b}", "today": d == now.date(),
                  "weekend": d.weekday() >= 5, **per_day[i]} for i, d in enumerate(days)],
        "total": sum(r["n"] for r in back_cells), "calls_total": sum(calls_at.values()),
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
