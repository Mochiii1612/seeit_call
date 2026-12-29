"""Lists from Excel for the Pipeline (P4, 28 Dec 2026; migrations/0062_pipeline_upload.sql).

The owner: "create the basic details of the Excel, like what should be in it for students and for college HODs or
placement officers; downloadable; they fill it and upload it in its place; and outbound calling should be different
for both". So the People page offers two sheets:

    Students   Name*, Phone*, College, Branch, Year of passing, Course interested, City, Email, Notes
    Colleges   Name*, Phone*, Role* (HOD / Placement officer / Principal), College*, Department, City, Email,
               Number of students, Notes

each downloaded as an .xlsx (made here with the standard library: a header row, one example row, a "How to fill"
sheet) and taken back, as .xlsx or .csv, in its own box. An upload adds people waiting to be called (ready_to_call):
nothing is dialled until the team presses Start calling for that sheet, which opens each one's First call to-do for
the automatic calls (dashboard/pipeline_calls.py: calling hours, test numbers only during the pilot, credit). Rows
that can't be used are reported, each with its row number and why; none are half-added.
"""

from __future__ import annotations

import io
import json
import re
import zipfile
from dataclasses import dataclass
from datetime import datetime, timezone
from xml.sax.saxutils import escape

from dashboard import activity, ai_skip, campaigns, credits, pipeline, pipeline_live, pipeline_train
from dashboard.auth import Session
from dashboard.db import Database
from dashboard.leads import mask
from dashboard.phones import normalize_phone
from voice_agent import pricing

Refused = pipeline.Refused
MAX_ROWS = campaigns.MAX_CONTACTS  # 500 a sheet
# The example rows' numbers (98765 43210 / 43211): a row kept with only its name changed must never be dialled,
# the numbers belong to strangers (29 Dec 2026: "Ravi, 98765 43210" was uploaded)
EXAMPLE_PHONES = frozenset({"+919876543210", "+919876543211"})
MAX_TEST_NUMBERS = 50  # as on the Overview (pipeline.set_pilot_numbers)
TYPICAL_CALL_S = 180  # the estimate on Start calling: a first call of about 3 minutes
SHOWN_SKIPS = 50  # rows not added, listed on the page


@dataclass(frozen=True)
class Column:
    key: str
    header: str
    required: bool = False
    limit: int = 120
    names: tuple[str, ...] = ()  # other headings people give it
    example: str = ""
    help: str = ""


STUDENT_COLUMNS = (
    Column("name", "Name", True, 120, ("full name", "student name", "student"), "Example: Ravi Kumar",
           "The student's name."),
    Column("phone", "Phone", True, 20, ("mobile", "mobile number", "phone number", "contact", "contact number",
                                        "whatsapp", "whatsapp number", "number"), "98765 43210",
           "An Indian mobile number: 10 digits, with or without +91."),
    Column("college", "College", False, 160, ("college name", "institute"), "ABC Engineering College", ""),
    Column("branch", "Branch", False, 120, ("department", "dept", "stream", "specialisation", "specialization"), "ECE",
           ""),
    Column("year_of_passing", "Year of passing", False, 20, ("year", "passing year", "yop", "batch", "graduation year"),
           "2026", ""),
    Column("interest", "Course interested", False, 160, ("course", "interest", "course interested in", "interested in"),
           "Python and Data Analytics", "A course name from your Train page, if they have one in mind."),
    Column("city", "City", False, 80, ("town", "place", "location"), "Ongole", ""),
    Column("email", "Email", False, 120, ("email id", "mail", "email address"), "", ""),
    Column("notes", "Notes", False, 300, ("note", "remarks", "comments"), "Delete this example row",
           "Anything the team should know. The AI doesn't read it out."),
)
COLLEGE_COLUMNS = (
    Column("name", "Name", True, 120, ("full name", "contact name", "person", "contact person"), "Example: Dr. K. Rao",
           "The person to call."),
    Column("phone", "Phone", True, 20, STUDENT_COLUMNS[1].names, "98765 43211", STUDENT_COLUMNS[1].help),
    Column("role", "Role", True, 40, ("designation", "position", "title"), "HOD",
           "HOD, Placement officer or Principal: the AI speaks to each a little differently."),
    Column("college", "College", True, 160, ("college name", "institute"), "ABC Engineering College", ""),
    Column("department", "Department", False, 120, ("dept", "branch"), "Mechanical", ""),
    Column("city", "City", False, 80, ("town", "place", "location"), "Ongole", ""),
    Column("email", "Email", False, 120, ("email id", "mail", "email address"), "", ""),
    Column("students_count", "Number of students", False, 20, ("students", "no of students", "student count",
                                                               "strength"), "120", "In their department or year."),
    Column("notes", "Notes", False, 300, ("note", "remarks", "comments"), "Delete this example row",
           STUDENT_COLUMNS[-1].help),
)
SHEETS = {"students": STUDENT_COLUMNS, "colleges": COLLEGE_COLUMNS}
SHEET_TITLES = {"students": "Students", "colleges": "Colleges"}

ROLES = {"hod": "hod", "head of department": "hod", "head of the department": "hod", "head": "hod",
         "placement officer": "placement_officer", "placement": "placement_officer", "tpo": "placement_officer",
         "training and placement officer": "placement_officer", "training placement officer": "placement_officer",
         "placement coordinator": "placement_officer", "principal": "principal", "director": "principal"}
ROLE_NAMES = {"hod": "HOD", "placement_officer": "Placement officer", "principal": "Principal"}


def _heading(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", (text or "").lower()).split())


def _key_of(columns: tuple[Column, ...], heading: str) -> str:
    h = _heading(heading)
    for c in columns:
        if h == _heading(c.header) or h in c.names:
            return c.key
    return ""


def role_of(text: str) -> str:
    """'HOD', 'Head of Department', 'TPO', 'Placement Officer', 'Principal' -> hod / placement_officer /
    principal; '' for anything else."""
    h = _heading(text)
    return ROLES.get(h) or ROLES.get(h.replace(" ", ""), "")


# ------------------------------------------------------------------ the sheet to download


def _cell(ref: str, text: str, style: int = 0) -> str:
    s = f' s="{style}"' if style else ""
    if not text:
        return f'<c r="{ref}"{s}/>'
    return f'<c r="{ref}"{s} t="inlineStr"><is><t xml:space="preserve">{escape(text)}</t></is></c>'


def _letter(i: int) -> str:
    out = ""
    i += 1
    while i:
        i, r = divmod(i - 1, 26)
        out = chr(65 + r) + out
    return out


def _sheet_xml(rows: list[list[tuple[str, int]]], widths: list[int], freeze: bool) -> str:
    cols = "".join(f'<col min="{i + 1}" max="{i + 1}" width="{w}" customWidth="1"/>' for i, w in enumerate(widths))
    pane = ('<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft"'
            ' state="frozen"/></sheetView></sheetViews>') if freeze else ""
    body = "".join(f'<row r="{r + 1}">' + "".join(_cell(f"{_letter(c)}{r + 1}", text, style)
                                                   for c, (text, style) in enumerate(row)) + "</row>"
                   for r, row in enumerate(rows))
    return ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'{pane}<cols>{cols}</cols><sheetData>{body}</sheetData></worksheet>')


STYLES = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
          '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
          '<fonts count="3"><font><sz val="11"/><name val="Calibri"/></font>'
          '<font><b/><sz val="11"/><color rgb="FFFFFFFF"/><name val="Calibri"/></font>'
          '<font><i/><sz val="11"/><color rgb="FF6B7280"/><name val="Calibri"/></font></fonts>'
          '<fills count="3"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/>'
          '</fill><fill><patternFill patternType="solid"><fgColor rgb="FF2B55E6"/></patternFill></fill></fills>'
          '<borders count="1"><border/></borders><cellStyleXfs count="1"><xf/></cellStyleXfs>'
          '<cellXfs count="4"><xf numFmtId="49" applyNumberFormat="1"/>'
          '<xf numFmtId="49" fontId="1" fillId="2" applyFont="1" applyFill="1" applyNumberFormat="1"/>'
          '<xf numFmtId="49" fontId="2" applyFont="1" applyNumberFormat="1"/>'
          '<xf numFmtId="0" fontId="1" fillId="2" applyFont="1" applyFill="1"/></cellXfs></styleSheet>')


def sheet_file(which: str) -> tuple[str, bytes]:
    """(filename, .xlsx) of the sheet to fill in: the headings (a * on the ones that must be filled), one example
    row (ignored if left in), and a How to fill sheet. Every cell is text, so Excel keeps a phone number's digits."""
    columns = SHEETS[which]
    title = SHEET_TITLES[which]
    head = [(c.header + (" *" if c.required else ""), 1) for c in columns]
    example = [(c.example, 2) for c in columns]
    widths = [max(16, min(40, max(len(c.example), len(c.header)) + 6)) for c in columns]
    how = [[("Column", 3), ("Must be filled", 3), ("What to write", 3)]]
    how += [[(c.header, 0), ("Yes" if c.required else "", 0), (c.help or "", 0)] for c in columns]
    how += [[("", 0)], [(f"One person a row, at most {MAX_ROWS} rows. Keep the headings in the first row.", 0)],
            [("Rows whose name starts with \"Example\" are ignored.", 0)],
            [("Upload it on the Pipeline's People page, in the " + title + " box. Nobody is called until you "
              "press Start calling.", 0)]]
    files = {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.'
            'spreadsheetml.sheet.main+xml"/>'
            '<Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-'
            'officedocument.spreadsheetml.worksheet+xml"/>'
            '<Override PartName="/xl/worksheets/sheet2.xml" ContentType="application/vnd.openxmlformats-'
            'officedocument.spreadsheetml.worksheet+xml"/>'
            '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.'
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
            f'<sheet name="{title}" sheetId="1" r:id="rId1"/><sheet name="How to fill" sheetId="2" r:id="rId2"/>'
            '</sheets></workbook>'),
        "xl/_rels/workbook.xml.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
            'worksheet" Target="worksheets/sheet1.xml"/>'
            '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
            'worksheet" Target="worksheets/sheet2.xml"/>'
            '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/'
            'styles" Target="styles.xml"/></Relationships>'),
        "xl/styles.xml": STYLES,
        "xl/worksheets/sheet1.xml": _sheet_xml([head, example], widths, True),
        "xl/worksheets/sheet2.xml": _sheet_xml(how, [22, 16, 70], True),
    }
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, text in files.items():
            zf.writestr(name, text)
    return f"{title} sheet.xlsx", out.getvalue()


# ------------------------------------------------------------------ reading what comes back


def read_sheet(which: str, filename: str, data: bytes) -> tuple[list[dict], list[tuple[int, str]]]:
    """(the people in an uploaded sheet, [(row number, why not)]). Refused for a file that can't be used at all:
    not a sheet, the wrong sheet, a heading that must be there missing, too many rows."""
    columns = SHEETS[which]
    try:
        header, rows = campaigns.read_table(filename, data)
    except campaigns.TableError as exc:
        text = str(exc)
        if text.startswith("That file has") and "contacts" in text:
            text = f"That file has more than {MAX_ROWS} rows. Split it into files of {MAX_ROWS} or fewer."
        raise Refused(text.replace("contacts", "people")) from None
    keys = [_key_of(columns, h) for h in header]
    if which == "students" and any(_key_of(COLLEGE_COLUMNS, h) == "role" for h in header):
        raise Refused("This looks like the Colleges sheet (it has a Role column). Upload it in the Colleges box.")
    missing = [c.header for c in columns if c.required and c.key not in keys]
    if missing:
        hint = (" Is this the Students sheet? Upload it in the Students box." if which == "colleges"
                and "Role" in missing else f" Download the {SHEET_TITLES[which]} sheet and keep its headings.")
        # 29 Dec 2026: a heading typed over (a number in A1) said only "no Name or Phone column"; say which cell
        # and what to type back. A first row holding a phone number reads as data (headings "Column 1" on), so
        # look at that row itself; only when the row's other headings are ours (a heading row, one typed over).
        first = rows[0] if rows and header == [f"Column {i + 1}" for i in range(len(header))] else header
        first_keys = [_key_of(columns, h) for h in first]
        for n, c in enumerate(columns):
            typed = first[n].strip() if n < len(first) else ""
            if (c.required and c.key not in first_keys and typed and not first_keys[n] and n < 26
                    and any(k for k in first_keys)):
                cell = f"{chr(65 + n)}1"
                raise Refused(f"The first row must keep the headings: {cell} has “{typed[:40]}” where “{c.header}”"
                              f" should be. Type “{c.header}” back in {cell}, and put the people from row 2 down.")
        raise Refused(f"This file has no {' or '.join(missing)} column." + hint)
    limits = {c.key: c.limit for c in columns}
    people, skipped, seen = [], [], set()
    for n, row in enumerate(rows, start=2):
        found = {}
        for key, cell in zip(keys, row):
            if key and cell and not found.get(key):
                found[key] = cell[:limits[key]]
        if _heading(found.get("name", "")).startswith("example"):
            continue
        if not found.get("name"):
            skipped.append((n, "No name"))
            continue
        phone = normalize_phone(found.get("phone", ""))
        if phone is None:
            skipped.append((n, "Not a 10-digit mobile number" if found.get("phone") else "No phone number"))
            continue
        if phone in EXAMPLE_PHONES:
            skipped.append((n, "That's the example number from the sheet: put the person's own number"))
            continue
        if phone in seen:
            skipped.append((n, "This number is in the file twice"))
            continue
        if which == "colleges":
            role = role_of(found.get("role", ""))
            if not role:
                skipped.append((n, "Role must be HOD, Placement officer or Principal"))
                continue
            if not found.get("college"):
                skipped.append((n, "No college"))
                continue
            found["role"] = role
        seen.add(phone)
        found["phone"] = phone
        found["row"] = n
        people.append(found)
    return people, skipped


async def import_sheet(db: Database, session: Session, which: str, filename: str, data: bytes,
                       ip: str | None) -> dict:
    """Adds the sheet's people (waiting for Start calling; someone already on the list waits to be called again,
    "again" of "added") and records the upload: {"added", "again", "rows", "skipped":
    [(row, name or number, why)]}."""
    if not pipeline.can_edit(session):
        raise Refused("Only the workspace's owner or a manager can upload lists.")
    if which not in SHEETS:
        raise Refused("Choose the Students or the Colleges box.")
    if not data:
        raise Refused("Choose a file first.")
    people, bad = read_sheet(which, filename, data)
    skipped = [(n, "", why) for n, why in bad]
    added = again = 0
    kind = "student" if which == "students" else "hod"
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await pipeline._on(q)
        have = {r["phone"]: r for r in await q.all(
            "SELECT id, phone, kind, no_contact FROM pipeline_people WHERE workspace_id = %(ws)s"
            " AND phone = ANY(%(p)s)", p=[p["phone"] for p in people])}
        blocked = {r["number"] for r in await q.all("SELECT number FROM do_not_call WHERE workspace_id = %(ws)s"
                                                     " AND number = ANY(%(p)s)", p=[p["phone"] for p in people])}
        for p in people:
            who = p["name"]
            if p["phone"] in blocked or await ai_skip.skips(q, p["phone"]) or have.get(p["phone"], {}).get("no_contact"):
                skipped.append((p["row"], who, "Asked not to be called"))
                continue
            if p["phone"] in have:
                # 29 Dec 2026 (the user, testing): someone already on the list, called or not, waits to be called
                # again; their details and lists stay as they are
                old = have[p["phone"]]
                if old["kind"] != kind:
                    skipped.append((p["row"], who, "On your list as a college contact: upload them in the Colleges box"
                                    if old["kind"] == "hod" else "On your list as a student: upload them in the"
                                    " Students box"))
                    continue
                await q.execute("UPDATE pipeline_people SET ready_to_call = true, updated_at = now()"
                                " WHERE workspace_id = %(ws)s AND id = %(id)s", id=old["id"])
                await pipeline._team_event(q, session, old["id"], f"In the {SHEET_TITLES[which]} sheet again"
                                           f" ({_safe_name(filename)}), uploaded by {session.name or 'the team'}:"
                                           " waits for Start calling.")
                added += 1
                again += 1
                continue
            extra = {k: p[k] for k in ("city", "email", "notes", "students_count") if p.get(k)}
            row = await q.one(
                "INSERT INTO pipeline_people (workspace_id, phone, name, kind, role, college, branch, year_of_passing,"
                " interest, fields, source, ready_to_call, segment, contact_type) VALUES (%(ws)s, %(p)s, %(n)s, %(k)s,"
                " %(role)s, %(c)s, %(b)s, %(y)s, %(i)s, %(f)s::jsonb, 'upload', true, %(seg)s, %(ct)s)"
                " ON CONFLICT (workspace_id, phone) DO NOTHING RETURNING id",
                seg=pipeline.list_for(kind, "new"), ct="college" if kind == "hod" else "student",
                p=p["phone"], n=p["name"], k=kind, role=p.get("role", ""), c=p.get("college", ""),
                b=p.get("branch") or p.get("department", ""), y=p.get("year_of_passing", ""), i=p.get("interest", ""),
                f=json.dumps(extra))
            if row is None:
                skipped.append((p["row"], who, "Already on your list"))
                continue
            await pipeline._team_event(q, session, row["id"], f"Added from the {SHEET_TITLES[which]} sheet"
                                       f" ({_safe_name(filename)}) by {session.name or 'the team'}.")
            await pipeline.refresh_summary(q, row["id"])
            added += 1
        skipped.sort()
        await q.execute("INSERT INTO pipeline_uploads (workspace_id, sheet, filename, rows, added, skipped, uploaded_by)"
                        " VALUES (%(ws)s, %(s)s, %(f)s, %(r)s, %(a)s, %(k)s::jsonb, %(u)s)", s=which,
                        f=_safe_name(filename), r=len(people) + len(bad), a=added,
                        k=json.dumps([{"row": n, "who": w, "why": y} for n, w, y in skipped[:200]]), u=session.user_id)
        await activity.add(q, session, "pipeline.uploaded", target=f"The {SHEET_TITLES[which]} sheet",
                           after=f"{added} added, {len(skipped)} not", ip=ip)
    return {"sheet": which, "added": added, "again": again, "rows": len(people) + len(bad),
            "skipped": skipped[:SHOWN_SKIPS],
            "more_skipped": max(0, len(skipped) - SHOWN_SKIPS)}


def _safe_name(filename: str) -> str:
    return re.sub(r"[^\w .()-]", "", (filename or "").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]).strip()[:160] or "a file"


# ------------------------------------------------------------------ waiting, and Start calling


async def ready_view(db: Database, session: Session) -> dict:
    """For the People page: per sheet, how many wait to be called, how many of them Start calling would call now
    (the pilot's test numbers), the estimate, and the last upload."""
    async with db.workspace(session.workspace_id, session.user_id) as q:
        ws = await pipeline._on(q)
        pilot = list(ws["pilot_numbers"] or [])
        rows = {r["kind"]: r for r in await q.all(
            "SELECT kind, count(*) AS waiting, count(*) FILTER (WHERE phone = ANY(%(pilot)s)) AS callable"
            " FROM pipeline_people WHERE workspace_id = %(ws)s AND ready_to_call AND NOT no_contact GROUP BY kind",
            pilot=pilot)}
        last = {r["sheet"]: r for r in await q.all(
            "SELECT DISTINCT ON (sheet) sheet, filename, rows, added, created_at FROM pipeline_uploads"
            " WHERE workspace_id = %(ws)s ORDER BY sheet, created_at DESC")}
        balance = await campaigns.balance_of(q) if credits.can_see_money(session) else None
        voice = await q.one("SELECT voice FROM employees WHERE workspace_id = %(ws)s AND job_type = %(j)s"
                            " ORDER BY created_at LIMIT 1", j=pipeline_train.PLACEMENT_JOB)
    each = _call_estimate(str(((voice or {}).get("voice") or {}).get("backend", "")))
    sheets = []
    for which, kind in (("students", "student"), ("colleges", "hod")):
        r = rows.get(kind) or {"waiting": 0, "callable": 0}
        sheets.append({"which": which, "title": SHEET_TITLES[which], "waiting": r["waiting"],
                       "callable": r["callable"], "held": r["waiting"] - r["callable"], "last": last.get(which),
                       "estimate": each * r["callable"] if each is not None else None,
                       "columns": [c.header + (" *" if c.required else "") for c in SHEETS[which]]})
    return {"sheets": sheets, "balance": balance, "each": each, "pilot": bool(pilot)}


def _call_estimate(backend: str) -> int | None:
    """Paise for a typical first call (about 3 minutes) at the voice's rate; None without pricing.json."""
    try:
        return pricing.call_charge(pricing.load_pricing(), TYPICAL_CALL_S, backend)
    except (pricing.PricingError, OSError, ValueError):
        return None


async def start_calling(db: Database, session: Session, which: str, ip: str | None,
                        add_tests: bool = False) -> tuple[int, int, str]:
    """(called, still waiting, the run): opens the First call to-do of everyone from this sheet waiting to be called (only
    the test numbers during the pilot; the rest keep waiting). The automatic calls make them in calling hours.
    add_tests: first put everyone waiting on the test numbers (the owner's or a manager's choice, logged), so all
    of them are called (29 Dec 2026: the button was missing when nobody uploaded was a test number)."""
    if not pipeline.can_edit(session):
        raise Refused("Only the workspace's owner or a manager can start the calls.")
    if which not in SHEETS:
        raise Refused("Choose the Students or the Colleges list.")
    kind = "student" if which == "students" else "hod"
    now = datetime.now(timezone.utc)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        ws = await pipeline._on(q)
        pilot = list(ws["pilot_numbers"] or [])
        if add_tests:
            more = [r["phone"] for r in await q.all(
                "SELECT phone FROM pipeline_people WHERE workspace_id = %(ws)s AND kind = %(k)s AND ready_to_call"
                " AND NOT no_contact AND NOT (phone = ANY(%(pilot)s)) AND NOT (phone = ANY(%(examples)s))"
                " ORDER BY created_at, id", k=kind, pilot=pilot, examples=list(EXAMPLE_PHONES))]
            if len(pilot) + len(more) > MAX_TEST_NUMBERS:
                raise Refused(f"That would make {len(pilot) + len(more)} test numbers; the pilot allows"
                              f" {MAX_TEST_NUMBERS}. Remove some on the Overview, or upload fewer people.")
            if more:
                pilot += more
                await q.execute("UPDATE workspaces SET pilot_numbers = %(n)s WHERE id = %(ws)s", n=pilot)
                await activity.add(q, session, "pipeline.pilot_numbers", target="Test numbers",
                                   after=f"{len(pilot)} ({len(more)} added from the {SHEET_TITLES[which]} list)", ip=ip)
        people = await q.all("SELECT id, name, phone, role FROM pipeline_people WHERE workspace_id = %(ws)s"
                             " AND kind = %(k)s AND ready_to_call AND NOT no_contact AND phone = ANY(%(pilot)s)"
                             " ORDER BY created_at, id FOR UPDATE", k=kind, pilot=pilot)
        if not people:
            if add_tests and (await q.one(
                    "SELECT count(*) AS n FROM pipeline_people WHERE workspace_id = %(ws)s AND kind = %(k)s"
                    " AND ready_to_call AND phone = ANY(%(examples)s)", k=kind, examples=list(EXAMPLE_PHONES)))["n"]:
                raise Refused("The one waiting has the sheet's example number (98765 43210), which is never called."
                              " Press Remove the ones not called, then upload the sheet with real numbers.")
            raise Refused("Nobody on this list can be called now." + (
                " During the pilot only the test numbers are called: add them on the Overview." if not pilot
                or (await q.one("SELECT count(*) AS n FROM pipeline_people WHERE workspace_id = %(ws)s AND kind = %(k)s"
                                " AND ready_to_call", k=kind))["n"] else ""))
        # Live calling (29 Dec 2026): the calls are one run of this list; a running run gets them added
        run_id = await pipeline_live.run_for(q, session, which, len(people))
        for p in people:
            what = {"hod": "campus training", "placement_officer": "campus training and placements",
                    "principal": "campus training"}.get(p["role"], "training and placement")
            await q.execute("UPDATE pipeline_people SET ready_to_call = false, updated_at = now()"
                            " WHERE workspace_id = %(ws)s AND id = %(id)s", id=p["id"])
            await pipeline._open_task(q, p["id"], pipeline.TaskPlan("first_call", f"First call: introduce the {what}",
                                                                    "ai", now))
            await q.execute("UPDATE pipeline_tasks SET run_id = %(r)s WHERE workspace_id = %(ws)s AND person_id = %(p)s"
                            " AND kind = 'first_call' AND status = 'open' AND run_id IS NULL", r=run_id, p=p["id"])
            await pipeline._team_event(q, session, p["id"], f"Calling started by {session.name or 'the team'}.")
            await pipeline.refresh_summary(q, p["id"])
        left = (await q.one("SELECT count(*) AS n FROM pipeline_people WHERE workspace_id = %(ws)s AND kind = %(k)s"
                            " AND ready_to_call AND NOT no_contact", k=kind))["n"]
        await activity.add(q, session, "pipeline.start_calling", target=f"The {SHEET_TITLES[which]} list",
                           after=f"{len(people)} to call" + (f", {left} waiting" if left else ""), ip=ip)
    return len(people), left, run_id


async def clear_waiting(db: Database, session: Session, which: str, ip: str | None) -> int:
    """Takes everyone from this sheet who hasn't been called yet off the list (a wrong upload)."""
    if not pipeline.can_edit(session):
        raise Refused("Only the workspace's owner or a manager can change the lists.")
    if which not in SHEETS:
        raise Refused("Choose the Students or the Colleges list.")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await pipeline._on(q)
        gone = await q.all("DELETE FROM pipeline_people p WHERE p.workspace_id = %(ws)s AND p.kind = %(k)s"
                           " AND p.ready_to_call AND p.source = 'upload'"
                           " AND NOT EXISTS (SELECT 1 FROM pipeline_tasks t WHERE t.workspace_id = %(ws)s"
                           "                 AND t.person_id = p.id)"
                           " AND NOT EXISTS (SELECT 1 FROM pipeline_events e WHERE e.workspace_id = %(ws)s"
                           "                 AND e.person_id = p.id AND e.kind <> 'team')"
                           " RETURNING p.phone", k="student" if which == "students" else "hod")
        await activity.add(q, session, "pipeline.cleared_upload", target=f"The {SHEET_TITLES[which]} list",
                           after=f"{len(gone)} removed", ip=ip)
    return len(gone)


def skipped_text(skipped: list) -> list[str]:
    return [f"Row {n}{': ' + (mask(w) if w.startswith('+') else w) if w else ''}: {why}" for n, w, why in skipped]
