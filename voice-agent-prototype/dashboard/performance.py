"""Performance: how a workspace's AI employees are doing, over a period (Phase 4).

Read under row-level security (dashboard/db.py), from what the phone agent writes after each
call (voice_agent/call_records.py); nothing here is stored.

    calls answered      calls in the period (each call in Postgres is one the employee answered)
    leads created       those calls that made a lead (Leads); conversion = leads / calls
    average call        calls.duration_s, the calls that have one
    cost per call       the calls' usage_log rows priced at today's rates (rates.json), as the
                        Conversation page does; owners and managers only. Calls from before usage
                        was recorded have none and are left out of the average.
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

The period: today, the last 7 or 30 days (today included), or custom dates, at most MAX_DAYS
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
from dashboard.leads import OUTCOMES, cost_of

PERIODS = {"today": "Today", "7d": "Last 7 days", "30d": "Last 30 days", "custom": "Custom dates"}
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
    if key in ("today", "7d", "30d"):
        days = {"today": 1, "7d": 7, "30d": 30}[key]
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
            "SELECT c.id, c.started_at, c.duration_s, c.outcome, (l.id IS NOT NULL) AS lead"
            " FROM calls c LEFT JOIN leads l ON l.workspace_id = c.workspace_id AND l.call_id = c.id"
            " WHERE c.workspace_id = %(ws)s AND c.started_at >= %(start)s AND c.started_at < %(end)s"
            " AND (%(emp)s::uuid IS NULL OR c.employee_id = %(emp)s::uuid)", **scope)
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
        used = []
        if see_costs and calls:
            used = await q.all("SELECT call_id, kind, model, input_tokens, cached_tokens, output_tokens, characters,"
                               " audio_seconds, billed_minutes, estimated FROM usage_log WHERE workspace_id = %(ws)s"
                               " AND call_id = ANY(%(ids)s) ORDER BY id", ids=[c["id"] for c in calls])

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

    shown = [(code, label) for code, label in OUTCOMES.items()] + ([("", "Not noted")] if outcomes.get("") else [])
    outcome_rows = [{"code": code, "label": label, "n": outcomes.get(code, 0),
                     "pct": round(100 * outcomes.get(code, 0) / total) if total else 0} for code, label in shown]

    cost = None
    if see_costs:
        by_call: dict = {}
        for row in used:
            by_call.setdefault(row["call_id"], []).append(row)
        priced = [cost_of(rows) for rows in by_call.values()]
        priced = [p for p in priced if p is not None]
        cost = {"calls": len(priced), "unpriced": total - len(priced),
                "average": fmean(p.total for p in priced) if priced else None,
                "total": sum(p.total for p in priced),
                "estimated": any(p.estimated for p in priced),
                "complete": all(p.complete for p in priced)}

    groups = group_questions(asked)
    names = {e["id"]: e["name"] for e in employees}
    one = (names.get(eid) if eid else employees[0]["name"] if len(employees) == 1 else None)
    return {
        "period": period, "employees": employees, "employee": str(eid) if eid else "", "employee_name": one,
        "ever": ever["any"], "calls": total, "leads": leads,
        "conversion": round(100 * leads / total) if total else None,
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
