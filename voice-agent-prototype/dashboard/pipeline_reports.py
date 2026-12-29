"""Reports (29 Dec 2026, the Live Campaign Monitor's phase 6): the Pipeline's calling, WhatsApp and bookings over a
date range, filtered, and downloaded; and each person's journey on their page.

Everything is counted from the records, never estimated:
  calls      pipeline_call_outcomes: every AI try (answered or not) and every call a person made to us, with its
             outcome. The employee is the run's (an AI call) or the call's (one they made to us).
  WhatsApp   the AI's messages to the people in the report, by what WhatsApp last said of them (sent is never
             counted as delivered; read ones are delivered too).
  bookings   pipeline_bookings of the people in the report made since the range began (a booking a few days after
             the call still counts for it).
The filters: a date range (the workspace's days), a run, an AI employee, a call outcome (only calls with it, and
their people), the latest WhatsApp status of a person in the range, a booking status (a person with one).

    f = parse(request.query_params, today)
    data = await report(db, session, f, page=1)
    text = csv_text(data)                 # the contacts, numbers masked
    name, data = xlsx(data)               # contacts, calls, by day (three sheets)
    steps = await journey(q, person, tz)  # the person page's Journey
"""
from __future__ import annotations

import csv
import io
import re
import uuid
import zipfile
from collections import Counter, defaultdict
from dataclasses import dataclass, replace
from datetime import date, datetime, time, timedelta
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

from dashboard import pipeline, pipeline_bookings, pipeline_outcomes, pipeline_upload, pipeline_wa_auto
from dashboard.auth import Session
from dashboard.db import Database
from dashboard.leads import _cell, mask

MAX_DAYS = 366
DEFAULT_DAYS = 7
PAGE_SIZE = 50
BY_DAY_UP_TO = 31  # longer ranges are shown by week
REACHED = ("talked", "short")  # picked up
UNREACHED = ("no_answer", "busy", "invalid_number", "failed", "short_call")
WA_STATES = {"delivered": "Delivered", "read": "Read", "sent": "Sent, not delivered", "failed": "Failed",
             "sending": "Being sent", "none": "No WhatsApp"}
BOOKED_COUNSELLING = ("confirmed", "rescheduled", "completed", "no_show")
BOOKED_MEETING = ("booked", "completed", "follow_up")
UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


@dataclass(frozen=True)
class Filters:
    start: date
    end: date  # inclusive
    run: str = ""
    employee: str = ""
    outcome: str = ""
    wa: str = ""
    booking: str = ""  # "track:status" or "none"

    def query(self, **change) -> dict:
        """The filters as the page's query string (those set)."""
        f = replace(self, **change) if change else self
        return {k: v for k, v in (("from", f.start.isoformat()), ("to", f.end.isoformat()), ("run", f.run),
                                  ("employee", f.employee), ("outcome", f.outcome), ("wa", f.wa),
                                  ("booking", f.booking)) if v}


def _date(raw, default: date) -> date:
    try:
        return date.fromisoformat(str(raw or "")[:10])
    except ValueError:
        return default


def parse(qp, today: date) -> Filters:
    """The filters from the query string; anything not understood falls back to its default."""
    end = _date(qp.get("to"), today)
    start = _date(qp.get("from"), end - timedelta(days=DEFAULT_DAYS - 1))
    if start > end:
        start, end = end, start
    if (end - start).days >= MAX_DAYS:
        start = end - timedelta(days=MAX_DAYS - 1)
    tracks = {f"{t}:{s}" for t, statuses in pipeline_bookings.STATUSES.items() for s in statuses}
    run, employee = str(qp.get("run") or ""), str(qp.get("employee") or "")
    return Filters(start, end, run if UUID.match(run) else "", employee if UUID.match(employee) else "",
                   qp.get("outcome") if qp.get("outcome") in pipeline_outcomes.OUTCOMES else "",
                   qp.get("wa") if qp.get("wa") in WA_STATES else "",
                   qp.get("booking") if qp.get("booking") in tracks | {"none"} else "")


def pct(part: int, whole: int) -> int | None:
    return round(100 * part / whole) if whole else None


def clock(seconds: float | None) -> str:
    if not seconds:
        return "—"
    s = int(round(seconds))
    return f"{s // 60}:{s % 60:02d}"


def _bounds(f: Filters, tz: ZoneInfo) -> tuple[datetime, datetime]:
    return (datetime.combine(f.start, time.min, tz), datetime.combine(f.end + timedelta(days=1), time.min, tz))


def _booking_word(b: dict) -> str:
    return f"{pipeline_bookings.ONE[b['track']]}: {pipeline_bookings.label(b['track'], b['status'])}"


async def _rows(q, f: Filters, tz: ZoneInfo) -> dict:
    """The records the report is made of, before the people filters."""
    a, b = _bounds(f, tz)
    calls = await q.all(
        "SELECT o.id, o.person_id, o.run_id, o.direction, o.status, o.outcome, o.started_at, o.duration_s,"
        " o.hangup_cause, coalesce(r.employee_id, c.employee_id) AS employee_id, e.name AS employee_name"
        " FROM pipeline_call_outcomes o"
        " LEFT JOIN pipeline_runs r ON r.id = o.run_id AND r.workspace_id = o.workspace_id"
        " LEFT JOIN calls c ON c.id = o.call_id AND c.workspace_id = o.workspace_id"
        " LEFT JOIN employees e ON e.id = coalesce(r.employee_id, c.employee_id) AND e.workspace_id = o.workspace_id"
        " WHERE o.workspace_id = %(ws)s AND o.started_at >= %(a)s AND o.started_at < %(b)s"
        " AND (%(run)s::uuid IS NULL OR o.run_id = %(run)s::uuid)"
        " AND (%(emp)s::uuid IS NULL OR coalesce(r.employee_id, c.employee_id) = %(emp)s::uuid)"
        " ORDER BY o.started_at, o.created_at", a=a, b=b, run=f.run or None, emp=f.employee or None)
    ids = list({c["person_id"] for c in calls})
    people = {p["id"]: p for p in await q.all(
        "SELECT id, name, phone, kind, segment, college, created_at FROM pipeline_people"
        " WHERE workspace_id = %(ws)s AND id = ANY(%(p)s)", p=ids)} if ids else {}
    messages = await q.all(
        "SELECT p.id AS person_id, m.status, m.error, m.at, m.template, m.kind, m.filename"
        " FROM whatsapp_messages m JOIN whatsapp_chats ch ON ch.id = m.chat_id AND ch.workspace_id = m.workspace_id"
        " JOIN pipeline_people p ON p.workspace_id = m.workspace_id AND p.phone = ch.phone"
        " WHERE m.workspace_id = %(ws)s AND m.direction = 'out' AND m.author = 'ai' AND p.id = ANY(%(p)s)"
        " AND m.at >= %(a)s AND m.at < %(b)s ORDER BY m.at", p=ids, a=a, b=b) if ids else []
    bookings = await q.all(
        "SELECT person_id, track, status, at, created_at, updated_at FROM pipeline_bookings"
        " WHERE workspace_id = %(ws)s AND person_id = ANY(%(p)s) AND created_at >= %(a)s"
        " ORDER BY updated_at", p=ids, a=a) if ids else []
    return {"calls": calls, "people": people, "messages": messages, "bookings": bookings}


def build(rows: dict, f: Filters, tz: ZoneInfo) -> dict:
    """The report from its records and the filters (pure: the tests call it too)."""
    calls = [c for c in rows["calls"] if not f.outcome or c["outcome"] == f.outcome]
    by_msgs = defaultdict(list)
    for m in rows["messages"]:
        by_msgs[m["person_id"]].append(m)
    by_book = defaultdict(list)
    for b in rows["bookings"]:
        by_book[b["person_id"]].append(b)

    def keep(pid) -> bool:
        msgs = by_msgs.get(pid, [])
        if f.wa == "none" and msgs or f.wa and f.wa != "none" and (not msgs or msgs[-1]["status"] != f.wa):
            return False
        books = by_book.get(pid, [])
        if f.booking == "none":
            return not books
        if f.booking:
            track, status = f.booking.split(":", 1)
            return any(b["track"] == track and b["status"] == status for b in books)
        return True

    pids = {c["person_id"] for c in calls}
    pids = {p for p in pids if keep(p)}
    calls = [c for c in calls if c["person_id"] in pids]
    messages = [m for m in rows["messages"] if m["person_id"] in pids]
    bookings = [b for b in rows["bookings"] if b["person_id"] in pids]

    # who reached what
    talked = {c["person_id"] for c in calls if c["status"] == "talked"}
    interested = {c["person_id"] for c in calls if c["outcome"] == "interested"}
    counselled = {b["person_id"] for b in bookings if b["track"] == "counselling" and b["status"] in BOOKED_COUNSELLING}
    met = {b["person_id"] for b in bookings if b["track"] == "meeting" and b["status"] in BOOKED_MEETING}
    admitted = {b["person_id"] for b in bookings if b["track"] == "admission" and b["status"] == "confirmed"}
    picked = [c for c in calls if c["status"] in REACHED]
    lengths = [c["duration_s"] for c in calls if c["status"] == "talked" and c["duration_s"]]
    kpis = {"tries": len(calls), "people": len(pids), "picked": len(picked), "reach": pct(len(picked), len(calls)),
            "talked": len(talked), "interested": len(interested), "interest_rate": pct(len(interested), len(talked)),
            "counselling": len(counselled | met), "counselling_rate": pct(len(counselled | met), len(interested)),
            "admissions": len(admitted), "admission_rate": pct(len(admitted), len(interested)),
            "avg": clock(sum(lengths) / len(lengths)) if lengths else "—"}
    base = len(pids)
    funnel = []
    for label, n, of, of_what in (("Called", len(pids), None, ""), ("Talked", len(talked), len(pids), "of those called"),
                                  ("Interested", len(interested), len(talked), "of those who talked"),
                                  ("Counselling or meeting booked", len(counselled | met), len(interested),
                                   "of the interested"),
                                  ("Admission confirmed", len(admitted), len(interested), "of the interested")):
        share = pct(n, of) if of is not None else None
        funnel.append({"label": label, "n": n, "note": f"{share}% {of_what}" if share is not None else "",
                       "bar": round(100 * n / base, 1) if base else 0})

    # WhatsApp
    states = Counter(m["status"] for m in messages)
    reasons = Counter(re.sub(r"\s+", " ", m["error"] or "No reason given").strip()[:120]
                      for m in messages if m["status"] == "failed")
    wa = {"attempted": len(messages), "delivered": states["delivered"] + states["read"], "read": states["read"],
          "sent": states["sent"], "failed": states["failed"], "sending": states["sending"],
          "delivery_rate": pct(states["delivered"] + states["read"], len(messages)),
          "read_rate": pct(states["read"], states["delivered"] + states["read"]),
          "reasons": reasons.most_common(5),
          "by_message": Counter(pipeline_wa_auto.title(m) for m in messages).most_common(8)}

    # by day (or week)
    weekly = (f.end - f.start).days + 1 > BY_DAY_UP_TO
    buckets: dict = {}
    d = f.start
    while d <= f.end:
        k = d - timedelta(days=d.weekday()) if weekly else d
        buckets.setdefault(k, {"tries": 0, "picked": 0, "talked": 0, "interested": 0, "lengths": []})
        d += timedelta(days=1)
    for c in calls:
        day = c["started_at"].astimezone(tz).date()
        k = day - timedelta(days=day.weekday()) if weekly else day
        if k not in buckets:
            continue
        x = buckets[k]
        x["tries"] += 1
        x["picked"] += c["status"] in REACHED
        x["talked"] += c["status"] == "talked"
        x["interested"] += c["outcome"] == "interested"
        if c["status"] == "talked" and c["duration_s"]:
            x["lengths"].append(c["duration_s"])
    top = max([x["tries"] for x in buckets.values()] + [1])
    days = [{"day": k, "label": (f"w/c {k.day} {k:%b}" if weekly else f"{k:%a} {k.day} {k:%b}"),
             "tries": x["tries"], "picked": x["picked"], "talked": x["talked"], "interested": x["interested"],
             "reach": pct(x["picked"], x["tries"]), "avg": clock(sum(x["lengths"]) / len(x["lengths"]))
             if x["lengths"] else "—", "h_tries": round(100 * x["tries"] / top, 1),
             "h_talked": round(100 * x["talked"] / top, 1)} for k, x in sorted(buckets.items())]

    # by employee
    emp: dict = {}
    for c in calls:
        key = str(c["employee_id"] or "")
        e = emp.setdefault(key, {"name": c["employee_name"] or "Not known", "tries": 0, "picked": 0, "talked": set(),
                                 "interested": set(), "people": set(), "lengths": []})
        e["tries"] += 1
        e["picked"] += c["status"] in REACHED
        e["people"].add(c["person_id"])
        if c["status"] == "talked":
            e["talked"].add(c["person_id"])
            if c["duration_s"]:
                e["lengths"].append(c["duration_s"])
        if c["outcome"] == "interested":
            e["interested"].add(c["person_id"])
    employees = sorted(({"name": e["name"], "tries": e["tries"], "people": len(e["people"]),
                         "reach": pct(e["picked"], e["tries"]), "talked": len(e["talked"]),
                         "interested": len(e["interested"]), "interest_rate": pct(len(e["interested"]), len(e["talked"])),
                         "booked": len(e["people"] & (counselled | met | admitted)),
                         "avg": clock(sum(e["lengths"]) / len(e["lengths"])) if e["lengths"] else "—"}
                        for e in emp.values()), key=lambda e: -e["tries"])

    # failed and unanswered calls
    unreached = [c for c in calls if c["outcome"] in UNREACHED]
    why = Counter(c["outcome"] for c in unreached)
    failed = {"total": len(unreached), "share": pct(len(unreached), len(calls)),
              "reasons": [{"key": k, "label": pipeline_outcomes.label(k), "n": why[k], "pct": pct(why[k], len(calls))}
                          for k in UNREACHED if why[k]],
              "causes": Counter((c["hangup_cause"] or "").replace("_", " ").capitalize()
                                for c in unreached if c["hangup_cause"]).most_common(6)}
    hours: dict = defaultdict(lambda: [0, 0])
    for c in calls:
        if c["direction"] == "outbound":
            h = c["started_at"].astimezone(tz).hour
            hours[h][0] += 1
            hours[h][1] += c["status"] in REACHED
    failed["hours"] = [{"hour": f"{h % 12 or 12} {'am' if h < 12 else 'pm'}", "tries": t, "picked": p,
                        "reach": pct(p, t)} for h, (t, p) in sorted(hours.items())]

    # each person
    last_call = {}
    tries = Counter()
    for c in calls:
        last_call[c["person_id"]] = c
        tries[c["person_id"]] += 1
    contacts = []
    for pid in pids:
        p = rows["people"].get(pid)
        if p is None:
            continue
        c = last_call[pid]
        msgs, books = by_msgs.get(pid, []), by_book.get(pid, [])
        contacts.append({
            "id": pid, "name": p["name"] or "", "phone": mask(p["phone"]), "kind": "HOD" if p["kind"] == "hod" else "Student",
            "college": p["college"] or "", "list": pipeline._label(p["segment"]), "tries": tries[pid],
            "outcome": pipeline_outcomes.label(c["outcome"]), "outcome_key": c["outcome"],
            "tone": pipeline_outcomes.OUTCOMES.get(c["outcome"], ("", "quiet"))[1], "last_at": c["started_at"],
            "employee": c["employee_name"] or "", "wa": WA_STATES.get(msgs[-1]["status"], msgs[-1]["status"]) if msgs else "",
            "wa_key": msgs[-1]["status"] if msgs else "none",
            "booking": _booking_word(books[-1]) if books else ""})
    contacts.sort(key=lambda r: r["last_at"], reverse=True)
    dist = pipeline_outcomes.distribution([c["outcome"] for c in calls])
    return {"kpis": kpis, "funnel": funnel, "wa": wa, "days": days, "weekly": weekly, "employees": employees,
            "failed": failed, "contacts": contacts, "calls": calls, "people": rows["people"], "dist": dist,
            "dist_total": len(calls)}


async def report(db: Database, session: Session, f: Filters, page: int = 1) -> dict:
    async with db.workspace(session.workspace_id, session.user_id) as q:
        ws = await pipeline._on(q)
        tz = ZoneInfo(ws["timezone"] or "Asia/Kolkata")
        rows = await _rows(q, f, tz)
        runs = await q.all("SELECT id, sheet, state, people, started_at FROM pipeline_runs WHERE workspace_id = %(ws)s"
                           " ORDER BY started_at DESC LIMIT 50")
        employees = await q.all("SELECT id, name FROM employees WHERE workspace_id = %(ws)s ORDER BY name")
    data = build(rows, f, tz)
    pages = max(1, -(-len(data["contacts"]) // PAGE_SIZE))
    page = min(max(1, page), pages)
    sheet_names = {"students": "Students", "colleges": "Colleges"}
    choices = {
        "runs": [(str(r["id"]), f"{sheet_names.get(r['sheet'], r['sheet'])} · "
                                f"{r['started_at'].astimezone(tz):%-d %b, %-I:%M %p} · {r['people']} people")
                 for r in runs],
        "employees": [(str(e["id"]), e["name"]) for e in employees],
        "outcomes": [(k, v[0]) for k, v in pipeline_outcomes.OUTCOMES.items()],
        "wa": list(WA_STATES.items()),
        "bookings": [(f"{t}:{s}", f"{pipeline_bookings.ONE[t]}: {label}")
                     for t, statuses in pipeline_bookings.STATUSES.items() for s, (label, _) in statuses.items()]
        + [("none", "No booking")]}
    return {**data, "f": f, "tz": tz, "page": page, "pages": pages, "choices": choices,
            "shown": data["contacts"][(page - 1) * PAGE_SIZE: page * PAGE_SIZE],
            "range": f"{f.start.day} {f.start:%b %Y} to {f.end.day} {f.end:%b %Y}"}


# ------------------------------------------------------------------ downloads


CONTACT_HEAD = ["Name", "Phone", "Student or HOD", "College", "List", "Calls", "Last outcome", "Last call",
                "AI employee", "WhatsApp", "Booking"]


def _contact_row(r: dict, tz: ZoneInfo) -> list[str]:
    return [r["name"], r["phone"], r["kind"], r["college"], r["list"], str(r["tries"]), r["outcome"],
            f"{r['last_at'].astimezone(tz):%Y-%m-%d %H:%M}", r["employee"], r["wa"] or "None", r["booking"] or "None"]


def csv_text(data: dict) -> str:
    """The contacts of the report, one a row (numbers masked, as on the page)."""
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(CONTACT_HEAD)
    for r in data["contacts"]:
        writer.writerow([_cell(v) for v in _contact_row(r, data["tz"])])
    return out.getvalue()


def _sheet(rows: list[list[str]], widths: list[int]) -> str:
    return pipeline_upload._sheet_xml([[(h, 1) for h in rows[0]]] + [[(v, 0) for v in r] for r in rows[1:]],
                                      widths, True)


def xlsx(data: dict) -> tuple[str, bytes]:
    """(filename, .xlsx): the contacts, every call, and the days (all cells text: Excel keeps them as written)."""
    tz, f = data["tz"], data["f"]
    contacts = [CONTACT_HEAD] + [_contact_row(r, tz) for r in data["contacts"]]
    calls = [["When", "Name", "Phone", "Direction", "What happened", "Outcome", "Length", "Hang-up cause", "AI employee"]]
    for c in data["calls"]:
        p = data["people"].get(c["person_id"]) or {}
        calls.append([f"{c['started_at'].astimezone(tz):%Y-%m-%d %H:%M}", p.get("name") or "", mask(p.get("phone") or ""),
                      "AI call" if c["direction"] == "outbound" else "They called", c["status"].replace("_", " "),
                      pipeline_outcomes.label(c["outcome"]), clock(c["duration_s"]) if c["duration_s"] else "",
                      c["hangup_cause"] or "", c["employee_name"] or ""])
    days = [["Week of" if data["weekly"] else "Day", "Calls", "Picked up", "Talked", "Interested", "Pick-up %",
             "Average talk"]]
    days += [[d["day"].isoformat(), str(d["tries"]), str(d["picked"]), str(d["talked"]), str(d["interested"]),
              "" if d["reach"] is None else f"{d['reach']}%", d["avg"]] for d in data["days"]]
    sheets = [("Contacts", contacts, [22, 18, 14, 28, 22, 8, 20, 18, 16, 20, 30]),
              ("Calls", calls, [18, 22, 18, 12, 14, 20, 10, 22, 16]),
              ("By week" if data["weekly"] else "By day", days, [14, 10, 12, 10, 12, 12, 14])]
    files = {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.'
            'spreadsheetml.sheet.main+xml"/>'
            + "".join(f'<Override PartName="/xl/worksheets/sheet{n}.xml" ContentType="application/vnd.openxmlformats-'
                      'officedocument.spreadsheetml.worksheet+xml"/>' for n in range(1, len(sheets) + 1))
            + '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.'
            'spreadsheetml.styles+xml"/></Types>'),
        "_rels/.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
            'officeDocument" Target="xl/workbook.xml"/></Relationships>'),
        "xl/workbook.xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
            'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets>'
            + "".join(f'<sheet name="{escape(name)}" sheetId="{n}" r:id="rId{n}"/>'
                      for n, (name, _, _) in enumerate(sheets, 1)) + '</sheets></workbook>'),
        "xl/_rels/workbook.xml.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            + "".join(f'<Relationship Id="rId{n}" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
                      f'relationships/worksheet" Target="worksheets/sheet{n}.xml"/>' for n in range(1, len(sheets) + 1))
            + f'<Relationship Id="rId{len(sheets) + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/'
            'relationships/styles" Target="styles.xml"/></Relationships>'),
        "xl/styles.xml": pipeline_upload.STYLES,
    }
    for n, (_, rows, widths) in enumerate(sheets, 1):
        files[f"xl/worksheets/sheet{n}.xml"] = _sheet(rows, widths)
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return f"Pipeline report {f.start.isoformat()} to {f.end.isoformat()}.xlsx", out.getvalue()


def filename(f: Filters, ext: str) -> str:
    return f"Pipeline report {f.start.isoformat()} to {f.end.isoformat()}.{ext}"


# ------------------------------------------------------------------ a person's journey


async def journey(q, person: dict, tz: ZoneInfo) -> list[dict]:
    """The steps from being added to an admission (a meeting, for an HOD): each with when it happened, or not yet.
    In the workspace's transaction."""
    pid = person["id"]
    outcomes = await q.all("SELECT direction, status, outcome, started_at, duration_s FROM pipeline_call_outcomes"
                           " WHERE workspace_id = %(ws)s AND person_id = %(p)s ORDER BY started_at", p=pid)
    tried = await q.one("SELECT min(coalesce(o.last_try_at, o.created_at)) AS at FROM outbound_calls o"
                        " JOIN pipeline_tasks t ON t.id = o.pipeline_task_id AND t.workspace_id = o.workspace_id"
                        " WHERE o.workspace_id = %(ws)s AND t.person_id = %(p)s AND o.attempts > 0", p=pid)
    messages = await q.all(
        "SELECT m.status, m.at, m.template, m.kind, m.filename FROM whatsapp_messages m"
        " JOIN whatsapp_chats ch ON ch.id = m.chat_id AND ch.workspace_id = m.workspace_id"
        " WHERE m.workspace_id = %(ws)s AND ch.phone = %(phone)s AND m.direction = 'out' AND m.author = 'ai'"
        " ORDER BY m.at", phone=person["phone"])
    bookings = await q.all("SELECT track, status, at, created_at, updated_at FROM pipeline_bookings"
                           " WHERE workspace_id = %(ws)s AND person_id = %(p)s ORDER BY created_at", p=pid)

    def when(at) -> str:
        return f"{at.astimezone(tz):%-d %b, %-I:%M %p}" if at else ""

    steps = []

    def step(label: str, at, detail: str = "", done: bool | None = None) -> None:
        steps.append({"label": label, "at": at, "when": when(at), "detail": detail,
                      "done": at is not None if done is None else done})

    def changed(b, now_in) -> object:
        """When a booking reached a status: known only while it is still in it (its last change)."""
        return b["updated_at"] if b and b["status"] in now_in else None

    if person["source"] == "team":
        step("Added", person["created_at"], "Added by the team or from an upload")
    else:
        # a person sorted after their call (an older call sorted later) has a later created_at than the call
        first = await q.one("SELECT min(c.started_at) AS at FROM pipeline_events e JOIN calls c ON c.id = e.call_id"
                            " AND c.workspace_id = e.workspace_id WHERE e.workspace_id = %(ws)s AND e.person_id = %(p)s",
                            p=pid)
        step("Called us first", min([x for x in (person["created_at"], first["at"] if first else None) if x]),
             "Their first call to us")
    first_out = next((o for o in outcomes if o["direction"] == "outbound"), None)
    first_try = min([x for x in (tried["at"] if tried else None, first_out["started_at"] if first_out else None) if x],
                    default=None)
    step("First AI call", first_try, "")
    first_talk = next((o for o in outcomes if o["status"] == "talked"), None)
    # calls sorted before outcomes were kept (migrations/0072): a call of SHORT_S or more on the timeline
    older = await q.one("SELECT c.started_at, c.duration_s FROM pipeline_events e JOIN calls c ON c.id = e.call_id"
                        " AND c.workspace_id = e.workspace_id WHERE e.workspace_id = %(ws)s AND e.person_id = %(p)s"
                        " AND c.duration_s >= %(s)s ORDER BY c.started_at LIMIT 1", p=pid, s=pipeline.SHORT_S)
    if older and (first_talk is None or older["started_at"] < first_talk["started_at"]):
        step("Talked", older["started_at"], clock(older["duration_s"]))
    else:
        step("Talked", first_talk["started_at"] if first_talk else None,
             f"{clock(first_talk['duration_s'])} · {pipeline_outcomes.label(first_talk['outcome'])}" if first_talk else "")
    first_yes = next((o for o in outcomes if o["outcome"] == "interested"), None)
    step("Showed interest", first_yes["started_at"] if first_yes else None, "")
    first_wa = next((m for m in messages if m["status"] != "failed"), None)
    step("WhatsApp sent", first_wa["at"] if first_wa else None, pipeline_wa_auto.title(first_wa) if first_wa else "")
    read = next((m for m in messages if m["status"] == "read"), None)
    step("WhatsApp read", read["at"] if read else None, pipeline_wa_auto.title(read) if read else "")

    def booked(track: str, statuses) -> dict | None:
        return next((b for b in bookings if b["track"] == track and b["status"] in statuses), None)

    def at_text(b) -> str:
        return f"For {when(b['at'])}" if b and b["at"] else ""
    if person["kind"] == "hod":
        b = booked("meeting", BOOKED_MEETING)
        step("Meeting booked", changed(b, ("booked",)), at_text(b), b is not None)
        b = booked("meeting", ("completed",))
        step("Meeting completed", changed(b, ("completed",)), "", b is not None)
    else:
        b = booked("counselling", ("requested", "pending") + BOOKED_COUNSELLING)
        step("Counselling requested", b["created_at"] if b else None, "")
        b = booked("counselling", BOOKED_COUNSELLING)
        step("Counselling booked", changed(b, ("confirmed", "rescheduled")), at_text(b), b is not None)
        b = booked("counselling", ("completed",))
        step("Counselling completed", changed(b, ("completed",)), "", b is not None)
        b = booked("admission", ("confirmed",))
        step("Admission confirmed", changed(b, ("confirmed",)), "", b is not None)
    return steps


async def person_journey(db: Database, session: Session, person: dict) -> list[dict]:
    async with db.workspace(session.workspace_id, session.user_id) as q:
        ws = await q.one("SELECT timezone FROM workspaces WHERE id = %(ws)s")
        return await journey(q, person, ZoneInfo((ws or {}).get("timezone") or "Asia/Kolkata"))
