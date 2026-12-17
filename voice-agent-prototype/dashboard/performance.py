"""Performance: how a workspace's AI employees are doing, over a period (Phase 4).

Read under row-level security (dashboard/db.py), from what the phone agent writes after each
call (voice_agent/call_records.py); nothing here is stored.

    calls answered      calls in the period (each call in Postgres is one the employee answered)
    leads created       those calls that made a lead (Leads); conversion = leads / calls
    average call        calls.duration_s, the calls that have one
    charge per call     what the charged calls were charged (credit_ledger call_charge rows);
                        owners and managers only. Never what a call cost us: customers do not see
                        our costs or margins (admin only, call_finance).
    reply speed         the median gap between a caller's turn and the reply after it in the
                        transcript. The agent writes a reply's at_ms as the caller turn's plus the
                        turn's measured total (end of speech, as the speech recognition reports
                        it, to the reply's first audio sent to the line), so the gap is that
                        measure; a turn without timings has a gap of 0 and is left out.
    per day, per hour   in the workspace's time zone
    outcomes            calls.outcome from the post-call request ("" = not noted)
    questions           unanswered_questions not dismissed or answered yet, grouped when they are
                        near-duplicates of each other (same words, a different order or a few more,
                        or the same text spelt slightly differently). "Add the answer" adds a fact
                        to that employee and marks the group's questions answered by it
                        (employees.add_fact); calls use it once the employee is published.

    compared            calls, leads, conversion and average call against the period of the same
                        length just before it ("+3 vs the 7 days before")
    funnel              calls → talked 30 s or more → became leads → booked, each as a share of calls
    languages           calls.language, the language each call mostly ran in
    leaderboard         per hired employee: calls, leads, conversion, average call, charged
    live                calls in the last hour and the last 24 hours, whatever the period

The period: today, the last 7, 30 or 90 days (today included), or custom dates, at most MAX_DAYS
(calls are kept 90 days).
"""

from __future__ import annotations

import re
import unicodedata
import uuid
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta
from difflib import SequenceMatcher
from statistics import fmean
from zoneinfo import ZoneInfo

from dashboard.auth import Session
from dashboard.db import Database
from dashboard.leads import OUTCOMES

PERIODS = {"today": "Today", "7d": "Last 7 days", "30d": "Last 30 days", "90d": "Last 90 days",
           "custom": "Custom dates"}
TALKED_S = 30  # a call this long or longer was a conversation, not a hang-up or a wrong number
DEFAULT_PERIOD = "7d"
MAX_DAYS = 92
GROUPS_SHOWN = 15
MAX_ANSWERS = 500  # questions one "Add the answer" may mark answered
MAX_GAP_MS = 20_000  # a longer gap between a caller's turn and the reply is not a reply speed
# Words that say nothing about what was asked, left out when questions are compared.
STOPWORDS = frozenset("""a an the do does did you your yours is are was were be been am can could will would shall
should may might i me my we us our of for to in on at by with from it its this that these those and or but so if
please sir madam ji hai haan ok okay what how which who where when tell know there any have has had give get""".split())


@dataclass(frozen=True)
class Period:
    key: str
    first: date  # both days included
    last: date

    @property
    def days(self) -> int:
        return (self.last - self.first).days + 1

    def bounds(self, tz: ZoneInfo) -> tuple[datetime, datetime]:
        return (datetime.combine(self.first, time(0), tz), datetime.combine(self.last + timedelta(days=1), time(0), tz))

    def label(self) -> str:
        if self.key != "custom":
            return PERIODS[self.key]
        return day_label(self.first) if self.days == 1 else f"{day_label(self.first)} – {day_label(self.last)}"

    def phrase(self) -> str:
        """For "No calls …": today, in the last 7 days, between 1 Dec and 8 Dec."""
        if self.key == "today":
            return "today"
        if self.key != "custom":
            return f"in the {PERIODS[self.key].lower()}"
        return f"on {day_label(self.first)}" if self.days == 1 else f"between {day_label(self.first)} and {day_label(self.last)}"


def day_label(day: date) -> str:
    return f"{day.day} {day:%b}"


def _date(text: str) -> date | None:
    try:
        return date.fromisoformat(text.strip())
    except ValueError:
        return None


def period_of(key: str, first: str, last: str, today: date) -> tuple[Period, str]:
    """The period asked for, and an error to show if the dates could not be used as given."""
    if key in ("today", "7d", "30d", "90d"):
        days = {"today": 1, "7d": 7, "30d": 30, "90d": 90}[key]
        return Period(key, today - timedelta(days=days - 1), today), ""
    if key != "custom":
        return period_of(DEFAULT_PERIOD, "", "", today)
    start, end = _date(first or ""), _date(last or "")
    if start is None or end is None:
        return period_of(DEFAULT_PERIOD, "", "", today)[0], "Pick both a start and an end date."
    if start > end:
        start, end = end, start
    error = ""
    if end > today:
        end = today
        start = min(start, end)
    if (end - start).days + 1 > MAX_DAYS:
        start = end - timedelta(days=MAX_DAYS - 1)
        error = f"Showing the last {MAX_DAYS} days of that range: calls are kept for 90 days."
    return Period("custom", start, end), error


# ------------------------------------------------------------------ questions


def words(text: str) -> tuple[str, ...]:
    """A question's words for comparing: lower case, without punctuation, symbols or words that
    say nothing (STOPWORDS); a plural 's' dropped. Works across scripts: the vowel signs of
    Telugu or Hindi are kept inside their words."""
    cleaned = "".join(" " if unicodedata.category(ch)[0] in "PSZC" else ch for ch in text.casefold())
    out = []
    for word in cleaned.split():
        if word in STOPWORDS:
            continue
        if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        out.append(word)
    return tuple(out)


def similar(a: tuple[str, ...], b: tuple[str, ...]) -> bool:
    """Near-duplicates: most of their words shared (at least two, or all of them when one is
    a single word), or the same words spelt slightly differently."""
    if not a or not b:
        return a == b
    sa, sb = set(a), set(b)
    shared = len(sa & sb)
    if shared and shared / len(sa | sb) >= 0.5 and (shared >= 2 or len(sa | sb) == 1):
        return True
    return SequenceMatcher(None, " ".join(a), " ".join(b)).ratio() >= 0.85


def group_questions(rows: list[dict]) -> list[dict]:
    """The questions (newest first) grouped by employee and near-duplicates: each group's most
    asked wording, how many times, and the ids to mark answered. Most asked first."""
    groups: list[dict] = []
    for row in rows:
        key = words(row["question"])
        for g in groups:
            if g["employee_id"] == row["employee_id"] and similar(g["words"], key):
                break
        else:
            g = {"employee_id": row["employee_id"], "employee_name": row["employee_name"], "words": key,
                 "ids": [], "texts": Counter(), "latest": row["at"]}
            groups.append(g)
        g["ids"].append(row["id"])
        g["texts"][" ".join(row["question"].split())] += 1
    for g in groups:
        # The wording asked most; between equals, the newest (rows come newest first).
        g["text"] = g["texts"].most_common(1)[0][0]
        g["n"] = len(g["ids"])
    groups.sort(key=lambda g: (-g["n"], -g["latest"].timestamp()))
    return groups


# ------------------------------------------------------------------ charts


def nice_ceiling(value: int) -> int:
    """The top of a chart's scale: up to 4 as it is, then the next of 5, 10, 20, 25, 50, 100, …"""
    if value <= 4:
        return max(1, value)
    scale = 1
    while True:
        for step in (5, 10, 20, 25):
            if value <= step * scale:
                return step * scale
        scale *= 10


def bars(values: list[tuple[int, int]], labels: list[str], ticks: set[int], top: int) -> dict:
    """A bar chart: per bar the heights (0-100, of `top`) of its two stacked parts, the first at
    the bottom, with a gap between them; whether its label is shown under the chart."""
    out = []
    for i, ((low, high), label) in enumerate(zip(values, labels)):
        h_low = max(100 * low / top, 1.5) if low else 0
        h_high = max(100 * high / top, 1.5) if high else 0
        gap = 1.5 if low and high else 0
        out.append({"low_y": round(100 - h_low, 2), "low_h": round(h_low, 2),
                    "high_y": round(max(0.0, 100 - h_low - gap - h_high), 2), "high_h": round(h_high, 2),
                    "label": label, "low": low, "high": high, "tick": i in ticks})
    return {"bars": out, "top": top, "half": top / 2 if top % 2 == 0 else None}


def hour_label(hour: int) -> str:
    h = hour % 12 or 12
    return f"{h} {'am' if hour < 12 else 'pm'}"


def change(now: float | None, before: float | None, unit: str = "") -> dict | None:
    """A KPI card's comparison with the period before: {"text": "+3", "dir": "up"|"down"|"same"},
    or None when there is nothing to compare with."""
    if now is None or before is None:
        return None
    diff = round(now - before)
    if unit == "s":
        text = f"{'+' if diff > 0 else '−' if diff < 0 else ''}{abs(diff)} s"
    elif unit == "pt":
        text = f"{'+' if diff > 0 else '−' if diff < 0 else ''}{abs(diff)} pt"
    else:
        text = f"{'+' if diff > 0 else '−' if diff < 0 else ''}{abs(diff)}"
    return {"text": "No change" if diff == 0 else text, "dir": "up" if diff > 0 else "down" if diff < 0 else "same"}


def seconds_text(ms: float | None) -> str:
    if ms is None:
        return "—"
    return f"{ms / 1000:.1f} s"


# ------------------------------------------------------------------ the page


async def employees_of(q) -> list[dict]:
    """The workspace's hired employees, for the filter."""
    return await q.all("SELECT id, name FROM employees WHERE workspace_id = %(ws)s AND hire_step = 'done'"
                       " ORDER BY created_at")


def employee_filter(value: str, employees: list[dict]) -> uuid.UUID | None:
    try:
        wanted = uuid.UUID(value)
    except (ValueError, TypeError):
        return None
    return wanted if any(e["id"] == wanted for e in employees) else None


async def report(db: Database, session: Session, tz: ZoneInfo, period: Period, employee: str = "") -> dict:
    """Everything the Performance page shows for `period` and one employee ("" = all)."""
    start, end = period.bounds(tz)
    see_costs = session.can("owner", "manager")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        employees = await employees_of(q)
        eid = employee_filter(employee, employees)
        scope = {"start": start, "end": end, "emp": eid}
        ever = await q.one("SELECT EXISTS (SELECT 1 FROM calls WHERE workspace_id = %(ws)s) AS any")
        calls = await q.all(
            "SELECT c.id, c.started_at, c.duration_s, c.outcome, c.language, c.employee_id, (l.id IS NOT NULL) AS lead"
            " FROM calls c LEFT JOIN leads l ON l.workspace_id = c.workspace_id AND l.call_id = c.id"
            " WHERE c.workspace_id = %(ws)s AND c.started_at >= %(start)s AND c.started_at < %(end)s"
            " AND (%(emp)s::uuid IS NULL OR c.employee_id = %(emp)s::uuid)", **scope)
        before = await q.one(
            "SELECT count(*) AS calls, count(l.id) AS leads, avg(c.duration_s) AS average_s"
            " FROM calls c LEFT JOIN leads l ON l.workspace_id = c.workspace_id AND l.call_id = c.id"
            " WHERE c.workspace_id = %(ws)s AND c.started_at >= %(pstart)s AND c.started_at < %(start)s"
            " AND (%(emp)s::uuid IS NULL OR c.employee_id = %(emp)s::uuid)",
            pstart=start - (end - start), **scope)
        live = await q.one(
            "SELECT count(*) FILTER (WHERE started_at > now() - interval '1 hour') AS hour,"
            " count(*) FILTER (WHERE started_at > now() - interval '24 hours') AS day"
            " FROM calls WHERE workspace_id = %(ws)s AND started_at > now() - interval '24 hours'"
            " AND (%(emp)s::uuid IS NULL OR employee_id = %(emp)s::uuid)", **scope)
        speed = await q.one(
            "SELECT percentile_cont(0.5) WITHIN GROUP (ORDER BY gap) AS median, count(*) AS n FROM ("
            " SELECT t.speaker, lag(t.speaker) OVER w AS before, t.at_ms - lag(t.at_ms) OVER w AS gap"
            " FROM transcript_turns t JOIN calls c ON c.workspace_id = t.workspace_id AND c.id = t.call_id"
            " WHERE t.workspace_id = %(ws)s AND c.started_at >= %(start)s AND c.started_at < %(end)s"
            " AND (%(emp)s::uuid IS NULL OR c.employee_id = %(emp)s::uuid)"
            " WINDOW w AS (PARTITION BY t.call_id ORDER BY t.n)) x"
            " WHERE speaker = 'agent' AND before = 'caller' AND gap > 0 AND gap <= %(cap)s", cap=MAX_GAP_MS, **scope)
        asked = await q.all(
            "SELECT u.id, u.question, u.employee_id, e.name AS employee_name, coalesce(c.started_at, u.created_at) AS at"
            " FROM unanswered_questions u"
            " LEFT JOIN calls c ON c.workspace_id = u.workspace_id AND c.id = u.call_id"
            " LEFT JOIN employees e ON e.workspace_id = u.workspace_id AND e.id = u.employee_id"
            " WHERE u.workspace_id = %(ws)s AND NOT u.dismissed AND u.resolved_fact_id IS NULL"
            " AND coalesce(c.started_at, u.created_at) >= %(start)s AND coalesce(c.started_at, u.created_at) < %(end)s"
            " AND (%(emp)s::uuid IS NULL OR u.employee_id = %(emp)s::uuid)"
            " ORDER BY at DESC, u.id", **scope)
        charges = []
        if see_costs and calls:
            charges = await q.all("SELECT call_id, -amount_paise AS paise FROM credit_ledger WHERE workspace_id = %(ws)s"
                                  " AND kind = 'call_charge' AND call_id = ANY(%(ids)s)", ids=[c["id"] for c in calls])

    total = len(calls)
    leads = sum(1 for c in calls if c["lead"])
    lengths = [c["duration_s"] for c in calls if c["duration_s"] is not None]

    per_day = {period.first + timedelta(days=i): [0, 0] for i in range(period.days)}
    per_hour = [0] * 24
    outcomes = Counter()
    for c in calls:
        at = c["started_at"].astimezone(tz)
        day = per_day.setdefault(at.date(), [0, 0])
        day[0 if c["lead"] else 1] += 1
        per_hour[at.hour] += 1
        outcomes[c["outcome"] if c["outcome"] in OUTCOMES else ""] += 1

    days = sorted(per_day.items())
    n = len(days)
    day_chart = bars([(v[0], v[1]) for _, v in days], [day_label(d) for d, _ in days],
                     set(range(n)) if n <= 7 else {0, n // 2, n - 1},
                     nice_ceiling(max((sum(v) for _, v in days), default=0)))
    hour_chart = bars([(c, 0) for c in per_hour], [f"{hour_label(h)} – {hour_label((h + 1) % 24)}" for h in range(24)],
                      {0, 6, 12, 18}, nice_ceiling(max(per_hour)))
    for h, bar in enumerate(hour_chart["bars"]):
        bar["label_short"] = hour_label(h)
    for d, bar in zip(days, day_chart["bars"]):
        bar["label_short"] = bar["label"]
    busiest = max(range(24), key=lambda h: (per_hour[h], -h)) if total else None

    # "Missed – no credit" (the busy line, CREDITS=1) and "Missed – employee paused" only when they
    # happened: not a 0 row for everyone.
    shown = ([(code, label) for code, label in OUTCOMES.items()
              if code not in ("no_credit", "closed") or outcomes.get(code)]
             + ([("", "Not noted")] if outcomes.get("") else []))
    outcome_rows = [{"code": code, "label": label, "n": outcomes.get(code, 0),
                     "pct": round(100 * outcomes.get(code, 0) / total) if total else 0} for code, label in shown]

    # What calls were charged (credits), never what they cost us: that is admin only (call_finance).
    cost = None
    cost_by_call: dict = {}
    if see_costs:
        cost_by_call = {row["call_id"]: row["paise"] / 100 for row in charges}
        charged = list(cost_by_call.values())
        cost = {"calls": len(charged), "uncharged": total - len(charged),
                "average": fmean(charged) if charged else None, "total": sum(charged)}

    # Compared with the period of the same length just before.
    prior_conversion = round(100 * before["leads"] / before["calls"]) if before["calls"] else None
    conversion = round(100 * leads / total) if total else None
    compared = {
        "calls": change(total, before["calls"]) if before["calls"] or total else None,
        "leads": change(leads, before["leads"]) if before["calls"] or total else None,
        "conversion": change(conversion, prior_conversion, "pt"),
        "average_s": change(round(fmean(lengths)) if lengths else None,
                            float(before["average_s"]) if before["average_s"] is not None else None, "s"),
    }
    before_text = ("vs yesterday" if period.days == 1 else f"vs the {period.days} days before")

    talked = sum(1 for c in calls if (c["duration_s"] or 0) >= TALKED_S)
    booked = sum(1 for c in calls if c["outcome"] == "booked")
    funnel = [{"label": "Calls answered", "n": total},
              {"label": f"Talked {TALKED_S} s or more", "n": talked},
              {"label": "Became leads", "n": leads},
              {"label": "Booked", "n": booked}]
    for step in funnel:
        step["pct"] = round(100 * step["n"] / total) if total else 0

    spoken = Counter(c["language"] or "" for c in calls)
    languages = [{"code": code, "n": n, "pct": round(100 * n / total) if total else 0}
                 for code, n in sorted(spoken.items(), key=lambda kv: (-kv[1], kv[0]))]

    board = []
    for e in employees:
        mine = [c for c in calls if c["employee_id"] == e["id"]]
        if eid and e["id"] != eid:
            continue
        lens = [c["duration_s"] for c in mine if c["duration_s"] is not None]
        n_leads = sum(1 for c in mine if c["lead"])
        priced_mine = [cost_by_call[c["id"]] for c in mine if c["id"] in cost_by_call]
        board.append({"id": e["id"], "name": e["name"], "calls": len(mine), "leads": n_leads,
                      "conversion": round(100 * n_leads / len(mine)) if mine else None,
                      "average_s": round(fmean(lens)) if lens else None,
                      "cost": sum(priced_mine) if priced_mine else None})
    board.sort(key=lambda row: (-row["calls"], -row["leads"], row["name"]))
    top_calls = max((row["calls"] for row in board), default=0)
    for row in board:
        row["share"] = round(100 * row["calls"] / top_calls) if top_calls else 0

    groups = group_questions(asked)
    names = {e["id"]: e["name"] for e in employees}
    one = (names.get(eid) if eid else employees[0]["name"] if len(employees) == 1 else None)
    return {
        "period": period, "employees": employees, "employee": str(eid) if eid else "", "employee_name": one,
        "ever": ever["any"], "calls": total, "leads": leads,
        "conversion": conversion, "compared": compared, "before_text": before_text,
        "funnel": funnel, "languages": languages, "board": board,
        "live": {"hour": live["hour"], "day": live["day"]},
        "per_day_average": total / period.days,
        "average_s": round(fmean(lengths)) if lengths else None,
        "reply_ms": float(speed["median"]) if speed and speed["median"] is not None else None,
        "replies": speed["n"] if speed else 0,
        "cost": cost, "see_costs": see_costs,
        "day_chart": day_chart, "days": days, "hour_chart": hour_chart, "per_hour": per_hour,
        "busiest": busiest, "outcomes": outcome_rows,
        "questions": groups[:GROUPS_SHOWN], "more_questions": max(0, len(groups) - GROUPS_SHOWN),
        "questions_asked": len(asked), "many_employees": len(employees) > 1 and eid is None,
    }


def answer_ids(text: str) -> tuple[uuid.UUID, ...]:
    """The question ids an "Add the answer" form names (space or comma separated)."""
    out = []
    for part in re.split(r"[\s,]+", text.strip())[:MAX_ANSWERS]:
        try:
            out.append(uuid.UUID(part))
        except ValueError:
            continue
    return tuple(dict.fromkeys(out))


# ------------------------------------------------------------------ Home's numbers (16 Dec 2026)

HOME_RANGES = {"7d": 7, "30d": 30, "90d": 90}


def percent_change(now: int, before: int, fewer_is_better: bool = False) -> dict | None:
    """A Home card's change against the 7 days before, as a percentage ("+22%"), or None when the
    7 days before had none to compare with. `good` says whether to show it in green."""
    if not before:
        return None
    pct = round(100 * (now - before) / before)
    direction = "up" if pct > 0 else "down" if pct < 0 else "same"
    good = direction == "same" or (direction == "down") == fewer_is_better
    return {"text": "No change" if pct == 0 else f"{'+' if pct > 0 else '−'}{abs(pct)}%", "dir": direction, "good": good}


def wave(values: list[int], width: int = 120, height: int = 48) -> dict:
    """A Home card's soft wave: the trend of `values` (each day eased with its neighbours, ¼ ½ ¼, so one
    busy day is a hill rather than a spike), a smooth line through them (Catmull-Rom as cubic Béziers)
    on a width × height box, between a quarter and three quarters of its height, as SVG path data
    for the line and the area under it. The card's title has the exact numbers."""
    n = len(values)
    eased = [0.25 * values[max(i - 1, 0)] + 0.5 * values[i] + 0.25 * values[min(i + 1, n - 1)] for i in range(n)]
    top = max(eased) or 1
    points = [(round(width * i / (n - 1), 2), round(height * 0.78 - (height * 0.5) * v / top, 2)) for i, v in enumerate(eased)]
    line = f"M{points[0][0]},{points[0][1]}"
    for i in range(n - 1):
        p0, p1, p2 = points[max(i - 1, 0)], points[i], points[i + 1]
        p3 = points[min(i + 2, n - 1)]
        c1 = (round(p1[0] + (p2[0] - p0[0]) / 6, 2), round(p1[1] + (p2[1] - p0[1]) / 6, 2))
        c2 = (round(p2[0] - (p3[0] - p1[0]) / 6, 2), round(p2[1] - (p3[1] - p1[1]) / 6, 2))
        line += f" C{c1[0]},{c1[1]} {c2[0]},{c2[1]} {p2[0]},{p2[1]}"
    return {"line": line, "area": f"{line} L{width},{height} L0,{height} Z", "values": values}


async def home(db: Database, session: Session, tz: ZoneInfo, range_key: str = "7d") -> dict:
    """Home's numbers. The cards: the last 7 days (today included) against the 7 before them:
    calls answered (calls minus missed ones), new leads (by when the lead was made, from calls or
    WhatsApp), bookings (calls ended booked) and missed callers (the busy line for want of credit,
    or the call-back line when a paid service failed: leads.today's definition). The funnel: those 7
    days' answered calls, the ones that made a lead, and the ones booked. The chart: calls per day
    over `range_key` (7, 30 or 90 days), those that made a lead apart from the rest."""
    days = HOME_RANGES.get(range_key, 7)
    range_key = range_key if range_key in HOME_RANGES else "7d"
    today = datetime.now(tz).date()
    end = datetime.combine(today + timedelta(days=1), time(0), tz)
    week = datetime.combine(today - timedelta(days=6), time(0), tz)
    week_before = week - timedelta(days=7)
    chart_first = today - timedelta(days=days - 1)
    first = min(week_before, datetime.combine(chart_first, time(0), tz))
    async with db.workspace(session.workspace_id, session.user_id) as q:
        calls = await q.all(
            "SELECT c.started_at, c.outcome, (c.outcome IN ('no_credit', 'closed') OR c.failure <> '') AS missed,"
            " (l.id IS NOT NULL) AS lead"
            " FROM calls c LEFT JOIN leads l ON l.workspace_id = c.workspace_id AND l.call_id = c.id"
            " WHERE c.workspace_id = %(ws)s AND c.started_at >= %(first)s AND c.started_at < %(end)s",
            first=first, end=end)
        made_at = [r["created_at"] for r in await q.all(
            "SELECT created_at FROM leads WHERE workspace_id = %(ws)s AND created_at >= %(before)s AND created_at < %(end)s",
            before=week_before, end=end)]
        made = {"now": sum(1 for at in made_at if at >= week), "before": sum(1 for at in made_at if at < week)}

    def tally(rows: list[dict]) -> dict:
        answered = [c for c in rows if not c["missed"]]
        return {"answered": len(answered), "missed": sum(1 for c in rows if c["missed"]),
                "booked": sum(1 for c in answered if c["outcome"] == "booked"),
                "from_calls": sum(1 for c in answered if c["lead"])}

    now = tally([c for c in calls if c["started_at"] >= week])
    before = tally([c for c in calls if week_before <= c["started_at"] < week])
    # Each card's wave: its own number, day by day over the 7 days (oldest first).
    week_days = [today - timedelta(days=6 - i) for i in range(7)]
    daily = {key: dict.fromkeys(week_days, 0) for key in ("answered", "leads", "booked", "missed")}
    for c in calls:
        day = c["started_at"].astimezone(tz).date()
        if day in daily["answered"]:
            if c["missed"]:
                daily["missed"][day] += 1
            else:
                daily["answered"][day] += 1
                daily["booked"][day] += c["outcome"] == "booked"
    for at in made_at:
        day = at.astimezone(tz).date()
        if day in daily["leads"]:
            daily["leads"][day] += 1
    cards = {
        "answered": {"n": now["answered"], "change": percent_change(now["answered"], before["answered"])},
        "leads": {"n": made["now"], "change": percent_change(made["now"], made["before"])},
        "booked": {"n": now["booked"], "change": percent_change(now["booked"], before["booked"])},
        "missed": {"n": now["missed"], "change": percent_change(now["missed"], before["missed"], fewer_is_better=True)},
    }
    for key, card in cards.items():
        card["wave"] = wave([daily[key][d] for d in week_days])
    funnel = [
        {"label": "Calls answered", "n": now["answered"], "note": "", "icon": "phone"},
        {"label": "Became leads", "n": now["from_calls"], "icon": "leads",
         "note": f"{round(100 * now['from_calls'] / now['answered'])}% of calls" if now["answered"] else ""},
        {"label": "Booked", "n": now["booked"], "icon": "calendar",
         "note": f"{round(100 * now['booked'] / now['from_calls'])}% of leads" if now["from_calls"] else ""},
    ]

    per_day = {chart_first + timedelta(days=i): [0, 0] for i in range(days)}
    for c in calls:
        day = c["started_at"].astimezone(tz).date()
        if day in per_day and not c["missed"]:
            per_day[day][0 if c["lead"] else 1] += 1
    ordered = sorted(per_day.items())
    step = {7: 1, 30: 5, 90: 15}[days]
    ticks = {i for i in range(days) if (days - 1 - i) % step == 0}
    chart = bars([(v[0], v[1]) for _, v in ordered], [day_label(d) for d, _ in ordered], ticks,
                 nice_ceiling(max((sum(v) for _, v in ordered), default=0)))
    for bar in chart["bars"]:
        bar["label_short"] = bar["label"]
    return {"cards": cards, "funnel": funnel, "chart": chart, "range": range_key,
            "chart_calls": sum(sum(v) for _, v in ordered)}
