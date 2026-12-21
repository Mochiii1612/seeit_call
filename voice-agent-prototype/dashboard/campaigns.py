"""Campaigns (Phase 10a): the lists of people a business asks its AI employee to call (CAMPAIGNS).

    found = await campaigns.listing(db, session)                     # the Campaigns tab
    cid, error = await campaigns.create(db, session, fields, ip)      # name, kind, employee, the list's source
    error = await campaigns.upload(db, session, cid, name, data, ip)  # a .csv or .xlsx of up to 500 contacts
    error = await campaigns.set_columns(db, session, cid, fields, ip) # which column is the phone, name, date
    page = await campaigns.page(db, session, cid, today)              # a campaign, its contacts, its script
    error, queued = await campaigns.start(db, session, cid, now, tz, ip, enabled)  # Phase 10c: its calls queued
    error = await campaigns.set_state(db, session, cid, "pause" | "resume" | "stop", ip, enabled)

The script (what the calls say and aim for, Phase 10b) is dashboard/campaign_scripts.py.

Calling (Phase 10c, CAMPAIGN_CALLS). Start queues one call per contact that may be called from the
business's ordinary number (migrations/0032 start_campaign); the dialer (dashboard/dialer.py) places
them like callbacks, inside the business's calling hours (Calls out), one call at a time, callbacks
and reminders first, with the same tries and gap. An enquiry's call must be made within its 7 days
(call_by), else it is given up. Pause holds the calls; Stop cancels those still waiting. A campaign
with nothing left to call is finished. Contacts that need a 140-series number are never queued.

An upload is read, each line checked and
kept (migrations/0029): a line whose phone is not an Indian mobile number, a number already on the
list, or one on the do-not-call list is left out, with the reason shown.

Which calls need a 140-series number. TRAI's amendment of the TCCCPR (press release 11/2025, 12 Feb
2025) bars ordinary 10-digit numbers from telemarketing: promotional calls come from the 140 series.
Its consent rules: consent for an ongoing transaction lasts 7 days; a customer's, for as long as the
contract or service lasts. So a contact needs a 140-series number (needs_140) if the campaign sells or
promotes (sales, win-back, offers: PROMOTIONAL), if the owner says the list is not their own enquiries
or customers ("other"), or if it is their enquiries and the enquiry is older than CONSENT_DAYS or
undated. The rest (reminders, payment due, renewals, feedback, recent enquiries, current customers)
may come from the business's ordinary number. Our carrier is confirming the details in writing.
Only the second kind is ever queued (start), and only with CAMPAIGN_CALLS on.
"""

from __future__ import annotations

import csv
import io
import json
import re
import uuid
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from dashboard import activity, calls_out, campaign_scripts
from dashboard.auth import Session
from dashboard.db import Database
from dashboard.leads import NOT_LEADS, _cell, mask, mask_in_text
from dashboard.phones import normalize_phone
from voice_agent.pricing import rupees

MAX_CONTACTS = 500
MAX_FILE_BYTES = 2 * 1024 * 1024
MAX_XLSX_UNPACKED = 25 * 1024 * 1024  # what a 2 MB .xlsx may unpack to (a zip bomb is refused)
MAX_COLUMNS = 30
MAX_CELL_CHARS = 200
MAX_FIELDS = 15  # the other columns kept with each contact, for the agent to use later
MAX_FIELD_KEY = 40
MAX_FIELD_VALUE = 120
CONSENT_DAYS = 7
NAME_CHARS = 80

# What a campaign is for: (its name, what the calls do, PROMOTIONAL or not). In this order on the page.
KINDS = {
    "sales": ("Sales", "Call people about what you sell. Your AI employee asks a few questions and books a visit, "
                       "demo or quote for your team to close."),
    "follow_up": ("Follow up enquiries", "Call people who enquired in the last 7 days and turn the enquiry into a "
                                         "booking."),
    "reminder": ("Reminders and confirmations", "Confirm, move or cancel bookings your customers already have."),
    "payment": ("Payment due", "Remind customers politely of a payment due, and note when they'll pay."),
    "renewal": ("Renewal or re-order", "Ask current customers to renew, or to order again."),
    "win_back": ("Win back past customers", "Call customers who stopped buying, and invite them back."),
    "feedback": ("Feedback", "Ask customers how it went: a score from 0 to 10, and why."),
    "offer": ("Offers and events", "Tell people about an offer or an event, and note who's interested."),
}
PROMOTIONAL = frozenset({"sales", "win_back", "offer"})
SOURCES = {
    "enquiries": "People who enquired with us",
    "customers": "Our current customers",
    "opted_in": "People who agreed to get calls from us",
    "other": "Another list (bought, collected elsewhere, or not sure)",
}
SKIPPED = {"bad_number": "Invalid phone number", "duplicate": "Duplicate contact", "do_not_call": "On the do-not-call list"}
# A bad_number with nothing in the number's cell is a missing one, said apart from an invalid one
# (21 Dec 2026): the stored reason stays "bad_number".
MISSING_NUMBER = "Missing phone number"
SKIP_ORDER = ("Invalid phone number", "Duplicate contact", MISSING_NUMBER, "On the do-not-call list")


def skip_reason(skipped: str, raw_number: str | None) -> str:
    """Why a contact is left out, as the pages say it."""
    if skipped == "bad_number" and not (raw_number or "").strip():
        return MISSING_NUMBER
    return SKIPPED[skipped]
# Column roles, and the header words that suggest each (lower case, matched as parts of the header).
# Company and source (19 Dec 2026 designs) are kept with each contact under those names, for the
# agent and the results; the other columns under their own headers.
ROLES = ("number", "name", "company", "source", "date")
ROLE_LABELS = {"number": "Phone number", "name": "Name", "company": "Company", "source": "Source",
               "date": "Last dealt with you (enquiry, purchase or visit)"}
ROLE_FIELDS = {"company": "Company", "source": "Source"}  # the key each is kept under in a contact's fields
HEADER_WORDS = {
    "number": ("phone", "mobile", "mob", "number", "contact", "cell", "whatsapp", "ph no", "ph.", "no."),
    "name": ("name",),
    "company": ("company", "business", "firm", "shop", "organisation", "organization"),
    "source": ("source", "channel", "campaign", "came from", "lead from", "medium"),
    "date": ("date", "enquir", "inquir", "visit", "purchase", "bought", "joined", "created", "booked", "last"),
}


class TableError(ValueError):
    """An upload that can't be read as a list of contacts; the message is for the owner."""


def can_edit(session: Session) -> bool:
    return session.can("owner", "manager")


def can_export_full(session: Session) -> bool:
    """Who may download a report with customers' full phone numbers (21 Dec 2026): the owner only,
    and only by asking for it and confirming (the report is masked for everyone otherwise)."""
    return session.can("owner")


async def log_full_export(db: Database, session: Session, campaign_name: str, people: int, ip: str | None,
                          campaign_id: uuid.UUID | None = None) -> None:
    """A full-numbers report is recorded before it is handed over: who, which campaign, how many."""
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await activity.add(q, session, "campaign.exported_full", target=campaign_name,
                           after=f"{people} full phone numbers", ip=ip)


# ------------------------------------------------------------------ reading the file

def read_table(filename: str, data: bytes) -> tuple[list[str], list[list[str]]]:
    """(the header, the rows) of an uploaded .csv or .xlsx, each cell trimmed text; blank rows dropped.
    A first row that holds a phone number is data, not a header: the columns are then "Column 1" on."""
    name = (filename or "").lower()
    if not data:
        raise TableError("That file is empty.")
    if len(data) > MAX_FILE_BYTES:
        raise TableError("That file is over 2 MB. A list of 500 contacts is far smaller: check it's the right file.")
    if name.endswith(".xls"):
        raise TableError("Old Excel files (.xls) can't be read. In Excel, choose Save As, then .xlsx or CSV.")
    if name.endswith(".xlsx") or data[:4] == b"PK\x03\x04":
        table = _xlsx_rows(data)
    elif name.endswith((".csv", ".txt")) or not name:
        table = _csv_rows(data)
    else:
        raise TableError("Upload a .csv or .xlsx file (from Excel or Google Sheets: File, then Download or Save As).")
    rows = [[" ".join(str(c or "").split())[:MAX_CELL_CHARS] for c in row[:MAX_COLUMNS]] for row in table]
    rows = [row for row in rows if any(row)]
    if not rows:
        raise TableError("No contacts found in that file.")
    width = max(len(row) for row in rows)
    rows = [row + [""] * (width - len(row)) for row in rows]
    if any(normalize_phone(cell) for cell in rows[0]):
        header = [f"Column {i + 1}" for i in range(width)]
    else:
        header, rows = [cell or f"Column {i + 1}" for i, cell in enumerate(rows[0])], rows[1:]
    if not rows:
        raise TableError("That file has a header row but no contacts under it.")
    if len(rows) > MAX_CONTACTS:
        raise TableError(f"That file has {len(rows)} contacts. A campaign takes up to {MAX_CONTACTS}: split the list "
                         "into smaller files, one campaign each.")
    return header, rows


def _csv_rows(data: bytes) -> list[list[str]]:
    for encoding in ("utf-8-sig", "cp1252"):
        try:
            text = data.decode(encoding)
            break
        except UnicodeDecodeError:
            continue
    else:  # pragma: no cover - cp1252 decodes nearly anything; latin-1 decodes everything
        text = data.decode("latin-1")
    sample = text[:4096]
    try:
        dialect = csv.Sniffer().sniff(sample, delimiters=",;\t|")
    except csv.Error:
        dialect = csv.excel
    try:
        return list(csv.reader(io.StringIO(text), dialect))
    except csv.Error:
        raise TableError("That CSV file couldn't be read. Open it in Excel or Google Sheets and save it again.") from None


_NS = {"m": "http://schemas.openxmlformats.org/spreadsheetml/2006/main"}
_REL = "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"


def _xml(zf: zipfile.ZipFile, name: str) -> ET.Element:
    raw = zf.read(name)
    if b"<!DOCTYPE" in raw[:2048].upper():
        raise TableError("That Excel file couldn't be read. Save it again as .xlsx or CSV.")
    return ET.fromstring(raw)


def _xlsx_rows(data: bytes) -> list[list[str]]:
    """The first sheet of an .xlsx, read with the standard library: shared and inline text, numbers
    (a phone number stored as a number keeps all its digits), booleans and formulas' results."""
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
        if sum(info.file_size for info in zf.infolist()) > MAX_XLSX_UNPACKED:
            raise TableError("That Excel file is too big once opened. Save the list as CSV and upload that.")
        names = set(zf.namelist())
        sheet = _first_sheet(zf, names)
        shared = []
        if "xl/sharedStrings.xml" in names:
            for item in _xml(zf, "xl/sharedStrings.xml").findall("m:si", _NS):
                shared.append("".join(t.text or "" for t in item.iter(f"{{{_NS['m']}}}t")))
        rows: list[list[str]] = []
        for row in _xml(zf, sheet).iter(f"{{{_NS['m']}}}row"):
            cells: dict[int, str] = {}
            for cell in row.findall("m:c", _NS):
                col = _column_index(cell.get("r", ""), len(cells))
                kind, value = cell.get("t", ""), cell.find("m:v", _NS)
                if kind == "s" and value is not None:
                    text = shared[int(value.text)] if (value.text or "").isdigit() and int(value.text) < len(shared) else ""
                elif kind == "inlineStr":
                    text = "".join(t.text or "" for t in cell.iter(f"{{{_NS['m']}}}t"))
                elif kind == "b":
                    text = "yes" if (value is not None and value.text == "1") else "no"
                else:
                    text = _number_text(value.text if value is not None else "")
                if col < MAX_COLUMNS:
                    cells[col] = text
            if cells:
                rows.append([cells.get(i, "") for i in range(max(cells) + 1)])
            if len(rows) > MAX_CONTACTS + 50:
                break  # read_table says how many is too many; no need to read them all
        return rows
    except TableError:
        raise
    except (zipfile.BadZipFile, KeyError, ET.ParseError, ValueError):
        raise TableError("That Excel file couldn't be read. Save it again as .xlsx or CSV.") from None


def _first_sheet(zf: zipfile.ZipFile, names: set[str]) -> str:
    try:
        book = _xml(zf, "xl/workbook.xml")
        first = book.find("m:sheets/m:sheet", _NS)
        rels = _xml(zf, "xl/_rels/workbook.xml.rels")
        for rel in rels:
            if first is not None and rel.get("Id") == first.get(_REL):
                target = rel.get("Target", "").lstrip("/")
                target = target if target.startswith("xl/") else f"xl/{target}"
                if target in names:
                    return target
    except KeyError:
        pass
    sheets = sorted(n for n in names if n.startswith("xl/worksheets/") and n.endswith(".xml"))
    if not sheets:
        raise TableError("That Excel file has no sheet in it.")
    return sheets[0]


def _column_index(ref: str, fallback: int) -> int:
    letters = re.match(r"[A-Z]+", ref or "")
    if not letters:
        return fallback
    n = 0
    for ch in letters.group():
        n = n * 26 + ord(ch) - 64
    return n - 1


def _number_text(text: str) -> str:
    """Excel's stored number as people wrote it: 9876543210.0 and 9.87654321E9 are 9876543210."""
    text = (text or "").strip()
    try:
        value = float(text)
    except ValueError:
        return text
    if value.is_integer() and abs(value) < 1e15:
        return str(int(value))
    return text


# ------------------------------------------------------------------ what each column is

DATE_FORMATS = ("%Y-%m-%d", "%d-%m-%Y", "%d/%m/%Y", "%d.%m.%Y", "%d/%m/%y", "%d-%m-%y", "%d %b %Y", "%d %B %Y",
                "%d-%b-%Y", "%d-%b-%y", "%b %d, %Y", "%B %d, %Y", "%b %d %Y", "%d %b, %Y", "%Y/%m/%d")


def parse_date(text: str) -> date | None:
    """A date as Indian lists write it (day first: 05/12/2026 is 5 December), with or without a time
    after it, or an Excel date number (a serial day, as an .xlsx stores dates)."""
    text = " ".join((text or "").replace(",", ", ").split()).replace(" ,", ",")
    if not text:
        return None
    if re.fullmatch(r"\d{5}(\.\d+)?", text):
        serial = float(text)
        if 20000 <= serial <= 80000:  # 1954 to 2119
            return date(1899, 12, 30) + timedelta(days=int(serial))
        return None
    candidates = [text]
    if " " in text:
        candidates.append(text.split(" ")[0])  # "05/12/2026 10:30"
        candidates.append(" ".join(text.split(" ")[:3]))  # "5 Dec 2026 10:30 am"
    if "T" in text:
        candidates.append(text.split("T")[0])
    for candidate in candidates:
        for fmt in DATE_FORMATS:
            try:
                return datetime.strptime(candidate, fmt).date()
            except ValueError:
                continue
    return None


def _share(rows: list[list[str]], col: int, test) -> float:
    values = [row[col] for row in rows if col < len(row) and row[col]]
    return sum(1 for v in values if test(v)) / len(values) if values else 0.0


def detect_columns(header: list[str], rows: list[list[str]]) -> dict[str, int | None]:
    """Which column holds the phone number, the name and the date, from what is in them and their
    headers: the phone, the column most of whose values are Indian mobile numbers; the date, the one
    most of whose values are dates (one named like a date first); the name, one with "name" in its
    header and no numbers or dates in it. None where none fits."""
    def named(col: int, role: str) -> bool:
        words = header[col].lower()
        return any(w in words for w in HEADER_WORDS[role])

    cols = range(len(header))
    phones = {c: _share(rows, c, normalize_phone) for c in cols}
    number = max(cols, key=lambda c: (phones[c], named(c, "number")), default=None)
    if number is not None and phones[number] < 0.5:
        number = None
    dates = {c: _share(rows, c, parse_date) for c in cols if c != number}
    dated = [c for c in dates if dates[c] >= 0.5]
    when = max(dated, key=lambda c: (named(c, "date") and header[c].lower() != "name", dates[c]), default=None)
    names = [c for c in cols if c not in (number, when) and named(c, "name") and phones[c] < 0.2
             and _share(rows, c, parse_date) < 0.2]
    # A person's name before a company's or a shop's ("Customer name" before "Company name"), then the first.
    name = min(names, key=lambda c: (any(w in header[c].lower() for w in ("company", "business", "firm", "shop")), c),
               default=None)
    taken = {number, when, name}
    company = next((c for c in cols if c not in taken and named(c, "company") and phones[c] < 0.2), None)
    taken.add(company)
    source = next((c for c in cols if c not in taken and named(c, "source") and phones[c] < 0.2
                   and _share(rows, c, parse_date) < 0.2), None)
    return {"number": number, "name": name, "company": company, "source": source, "date": when}


def columns_from_form(fields, width: int) -> dict[str, int | None] | None:
    """The column chosen for each role in a form ("" for none); None if a choice isn't a column, the
    phone has none, or two roles share one."""
    out: dict[str, int | None] = {}
    for role in ROLES:
        raw = (fields.get(f"col_{role}") or "").strip()
        if raw == "":
            out[role] = None
            continue
        if not raw.isdigit() or int(raw) >= width:
            return None
        out[role] = int(raw)
    chosen = [c for c in out.values() if c is not None]
    if out["number"] is None or len(chosen) != len(set(chosen)):
        return None
    return out


def contacts_from(header: list[str], rows: list[list[str]], cols: dict[str, int | None],
                  blocked: set[str]) -> list[dict]:
    """One contact for each row, numbered from 1 in the list's order: its number (None if not a mobile
    number), name, date, the other columns, and why it is left out ("" if it isn't)."""
    out, seen = [], set()
    cols = {role: cols.get(role) for role in ROLES}  # a campaign's columns from before company and source
    others = [c for c in range(len(header)) if c not in cols.values()][:MAX_FIELDS]
    named = [(ROLE_FIELDS[role], cols[role]) for role in ROLE_FIELDS if cols[role] is not None]
    for n, row in enumerate(rows, start=1):
        raw = row[cols["number"]] if cols["number"] is not None else ""
        number = normalize_phone(raw)
        if number is None:
            skipped = "bad_number"
        elif number in seen:
            skipped = "duplicate"
        elif number in blocked:
            skipped = "do_not_call"
        else:
            skipped = ""
        if number is not None:
            seen.add(number)
        fields = {key: row[c][:MAX_FIELD_VALUE] for key, c in named if c < len(row) and row[c]}
        fields.update({header[c][:MAX_FIELD_KEY]: row[c][:MAX_FIELD_VALUE] for c in others
                       if c < len(row) and row[c] and header[c][:MAX_FIELD_KEY] not in fields})
        out.append({"row_n": n, "number": number, "raw_number": raw[:40],
                    "name": (row[cols["name"]] if cols["name"] is not None else "")[:NAME_CHARS],
                    "related_on": parse_date(row[cols["date"]]) if cols["date"] is not None else None,
                    "fields": fields, "skipped": skipped})
    return out


def needs_140(kind: str, source: str, related_on: date | None, today: date) -> str:
    """Why a contact can only be called from a 140-series number; "" if the business's ordinary number
    may call them (see the module's notes)."""
    if kind in PROMOTIONAL:
        return "A sales or promotional call"
    if source == "other":
        return "Not your own enquiries or customers"
    if source == "enquiries":
        if related_on is None:
            return "No enquiry date in the list"
        if (today - related_on).days > CONSENT_DAYS:
            return f"Enquired more than {CONSENT_DAYS} days ago"
    return ""


# ------------------------------------------------------------------ the database

async def employees_of(q) -> list[dict]:
    return await q.all("SELECT id, name, status FROM employees WHERE workspace_id = %(ws)s ORDER BY lower(name)")


async def listing(db: Database, session: Session) -> dict:
    """The Campaigns tab: the workspace's campaigns, newest first, with their contact counts, and the
    employees one may be given to."""
    async with db.workspace(session.workspace_id, session.user_id) as q:
        rows = await q.all(
            "SELECT c.id, c.name, c.kind, c.status, c.list_source, c.created_at, c.file_name, e.name AS employee_name,"
            " count(k.id) AS contacts, count(k.id) FILTER (WHERE k.skipped = '') AS usable"
            " FROM campaigns c LEFT JOIN employees e ON e.workspace_id = c.workspace_id AND e.id = c.employee_id"
            " LEFT JOIN campaign_contacts k ON k.campaign_id = c.id"
            " WHERE c.workspace_id = %(ws)s GROUP BY c.id, e.name ORDER BY c.created_at DESC")
        staff = await employees_of(q)
    for row in rows:
        row["kind_name"] = KINDS[row["kind"]][0]
        row["promotional"] = row["kind"] in PROMOTIONAL
    return {"campaigns": rows, "employees": staff, "can_edit": can_edit(session)}


async def create(db: Database, session: Session, fields, ip: str | None) -> tuple[str | None, str]:
    """A new campaign, with the owner's word about the list; (its id, "") or (None, why not)."""
    if not can_edit(session):
        return None, "Only the workspace's owner or a manager can make a campaign."
    name = " ".join((fields.get("name") or "").split())[:NAME_CHARS]
    kind, source = fields.get("kind", ""), fields.get("list_source", "")
    if not name:
        return None, "Give the campaign a name, so your team can tell it from others."
    if kind not in KINDS:
        return None, "Choose what the calls are for."
    if source not in SOURCES:
        return None, "Say where the list of contacts comes from."
    if fields.get("declare") != "1":
        return None, "Tick the box to confirm you may call these people about this."
    async with db.workspace(session.workspace_id, session.user_id) as q:
        employee = None
        if fields.get("employee_id"):
            try:
                wanted = uuid.UUID(fields["employee_id"])
            except ValueError:
                return None, "Choose one of your AI employees."
            found = await q.one("SELECT id FROM employees WHERE workspace_id = %(ws)s AND id = %(id)s", id=wanted)
            if found is None:
                return None, "Choose one of your AI employees."
            employee = found["id"]
        row = await q.one(
            "INSERT INTO campaigns (workspace_id, name, kind, employee_id, list_source, declared_by, declared_at,"
            " created_by) VALUES (%(ws)s, %(name)s, %(kind)s, %(emp)s, %(source)s, %(user)s, now(), %(user)s)"
            " RETURNING id", name=name, kind=kind, emp=employee, source=source, user=session.user_id)
        await activity.add(q, session, "campaign.created", target=name,
                           after=f"{KINDS[kind][0]}; list: {SOURCES[source]}", ip=ip)
    return str(row["id"]), ""


def _id(campaign_id: str) -> uuid.UUID | None:
    try:
        return uuid.UUID(campaign_id)
    except ValueError:
        return None


async def _campaign(q, cid: uuid.UUID) -> dict | None:
    return await q.one("SELECT * FROM campaigns WHERE workspace_id = %(ws)s AND id = %(id)s", id=cid)


async def _store(q, campaign: dict, header: list[str], rows: list[list[str]], cols: dict[str, int | None]) -> list[dict]:
    """Replaces the campaign's contacts with the file's, read with `cols`."""
    blocked = {r["number"] for r in await q.all("SELECT number FROM do_not_call WHERE workspace_id = %(ws)s")}
    contacts = contacts_from(header, rows, cols, blocked)
    await q.execute("DELETE FROM campaign_contacts WHERE workspace_id = %(ws)s AND campaign_id = %(id)s",
                    id=campaign["id"])
    await q.execute(
        "INSERT INTO campaign_contacts (workspace_id, campaign_id, row_n, name, number, raw_number, related_on,"
        " fields, skipped)"
        " SELECT %(ws)s, %(id)s, r.row_n, r.name, r.number, r.raw_number, r.related_on, r.fields, r.skipped"
        " FROM jsonb_to_recordset(%(rows)s::jsonb) AS r(row_n int, name text, number text, raw_number text,"
        " related_on date, fields jsonb, skipped text)",
        id=campaign["id"],
        rows=json.dumps([{**c, "related_on": c["related_on"].isoformat() if c["related_on"] else None}
                         for c in contacts], ensure_ascii=False))
    return contacts


def summary_of(contacts: list[dict]) -> str:
    left = sum(1 for c in contacts if c["skipped"])
    return f"{len(contacts) - left} contacts kept" + (f", {left} left out" if left else "")


async def upload(db: Database, session: Session, campaign_id: str, filename: str, data: bytes,
                 ip: str | None) -> str:
    """Reads an uploaded list into a draft campaign (its contacts replaced); "" when done, else why not."""
    if not can_edit(session):
        return "Only the workspace's owner or a manager can change a campaign."
    cid = _id(campaign_id)
    if cid is None:
        return "That campaign doesn't exist."
    try:
        header, rows = read_table(filename, data)
    except TableError as exc:
        return str(exc)
    cols = detect_columns(header, rows)
    if cols["number"] is None:
        return ("No column of mobile numbers found in that file. Check the list has a phone number column "
                "(10-digit Indian mobile numbers), then upload it again.")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        campaign = await _campaign(q, cid)
        if campaign is None:
            return "That campaign doesn't exist."
        if campaign["status"] != "draft":
            return "This campaign has started, so its list can't be changed."
        contacts = await _store(q, campaign, header, rows, cols)
        await q.execute(
            "UPDATE campaigns SET file_name = %(file)s, file_rows = %(table)s::jsonb, columns = %(cols)s::jsonb"
            " WHERE workspace_id = %(ws)s AND id = %(id)s",
            id=cid, file=(filename or "list")[-120:], table=json.dumps({"header": header, "rows": rows}, ensure_ascii=False),
            cols=json.dumps(cols))
        await activity.add(q, session, "campaign.uploaded", target=campaign["name"], after=summary_of(contacts), ip=ip)
    return ""


async def set_columns(db: Database, session: Session, campaign_id: str, fields, ip: str | None) -> str:
    """Reads the kept file again with the columns the owner chose; "" when done, else why not."""
    if not can_edit(session):
        return "Only the workspace's owner or a manager can change a campaign."
    cid = _id(campaign_id)
    if cid is None:
        return "That campaign doesn't exist."
    async with db.workspace(session.workspace_id, session.user_id) as q:
        campaign = await _campaign(q, cid)
        if campaign is None or not campaign["file_rows"]:
            return "Upload the list first."
        if campaign["status"] != "draft":
            return "This campaign has started, so its list can't be changed."
        header, rows = campaign["file_rows"]["header"], campaign["file_rows"]["rows"]
        cols = columns_from_form(fields, len(header))
        if cols is None:
            return "Choose the phone number's column, and a different column for each."
        contacts = await _store(q, campaign, header, rows, cols)
        await q.execute("UPDATE campaigns SET columns = %(cols)s::jsonb WHERE workspace_id = %(ws)s AND id = %(id)s",
                        id=cid, cols=json.dumps(cols))
        await activity.add(q, session, "campaign.columns", target=campaign["name"], after=summary_of(contacts), ip=ip)
    return ""


async def update(db: Database, session: Session, campaign_id: str, fields, ip: str | None) -> str:
    """A campaign's name, kind and list source changed before it starts; "" when saved, else why not.
    A new list source needs the owner's word again (who and when are stored anew)."""
    if not can_edit(session):
        return "Only the workspace's owner or a manager can change a campaign."
    cid = _id(campaign_id)
    if cid is None:
        return "That campaign doesn't exist."
    name = " ".join((fields.get("name") or "").split())[:NAME_CHARS]
    kind, source = fields.get("kind", ""), fields.get("list_source", "")
    if not name:
        return "Give the campaign a name."
    if kind not in KINDS:
        return "Choose what the calls are for."
    if source not in SOURCES:
        return "Say where the list of contacts comes from."
    async with db.workspace(session.workspace_id, session.user_id) as q:
        campaign = await _campaign(q, cid)
        if campaign is None:
            return "That campaign doesn't exist."
        if campaign["status"] != "draft":
            return "This campaign has started, so only its script can change (pause it first)."
        new_source = source != campaign["list_source"]
        if (new_source or kind != campaign["kind"]) and fields.get("declare") != "1":
            return "Tick the box to confirm you may call these people about this."
        employee = campaign["employee_id"]
        if "employee_id" in fields:  # the Setup step chooses who calls (19 Dec 2026 designs)
            wanted = _id(fields.get("employee_id") or "")
            found = await q.one("SELECT id FROM employees WHERE workspace_id = %(ws)s AND id = %(id)s",
                                id=wanted) if wanted else None
            if fields.get("employee_id") and found is None:
                return "Choose one of your AI employees."
            employee = found["id"] if found else None
        changed = [w for w, did in (("name", name != campaign["name"]), ("what the calls are for", kind != campaign["kind"]),
                                    ("who is on the list", new_source), ("who calls", employee != campaign["employee_id"]))
                   if did]
        if not changed:
            return ""
        await q.execute(
            "UPDATE campaigns SET name = %(name)s, kind = %(kind)s, list_source = %(source)s, employee_id = %(emp)s,"
            " script = CASE WHEN kind = %(kind)s THEN script ELSE '{}' END,"
            " declared_by = CASE WHEN %(again)s THEN %(user)s ELSE declared_by END,"
            " declared_at = CASE WHEN %(again)s THEN now() ELSE declared_at END"
            " WHERE workspace_id = %(ws)s AND id = %(id)s",
            id=cid, name=name, kind=kind, source=source, emp=employee, again=fields.get("declare") == "1",
            user=session.user_id)
        await activity.add(q, session, "campaign.edited", target=name, after=", ".join(changed), ip=ip)
    return ""


async def clear_list(db: Database, session: Session, campaign_id: str, ip: str | None) -> str:
    """Takes a draft campaign's list away (the Upload step's bin), to upload another; "" when done."""
    if not can_edit(session):
        return "Only the workspace's owner or a manager can change a campaign."
    cid = _id(campaign_id)
    if cid is None:
        return "That campaign doesn't exist."
    async with db.workspace(session.workspace_id, session.user_id) as q:
        campaign = await _campaign(q, cid)
        if campaign is None:
            return "That campaign doesn't exist."
        if campaign["status"] != "draft":
            return "This campaign has started, so its list can't be changed."
        await q.execute("DELETE FROM campaign_contacts WHERE workspace_id = %(ws)s AND campaign_id = %(id)s", id=cid)
        await q.execute("UPDATE campaigns SET file_name = '', file_rows = NULL, columns = '{}'"
                        " WHERE workspace_id = %(ws)s AND id = %(id)s", id=cid)
        await activity.add(q, session, "campaign.uploaded", target=campaign["name"], after="List removed", ip=ip)
    return ""


async def delete(db: Database, session: Session, campaign_id: str, ip: str | None) -> bool:
    """Deletes a campaign that hasn't started, with its list; logged. False if it may not."""
    cid = _id(campaign_id)
    if cid is None or not can_edit(session):
        return False
    async with db.workspace(session.workspace_id, session.user_id) as q:
        campaign = await _campaign(q, cid)
        if campaign is None or campaign["status"] not in ("draft", "finished", "stopped"):
            return False
        await q.execute("DELETE FROM campaigns WHERE workspace_id = %(ws)s AND id = %(id)s", id=cid)
        await activity.add(q, session, "campaign.deleted", target=campaign["name"], ip=ip)
    return True


# The steps a draft campaign goes through (19 Dec 2026 designs), each its own page (?step=).
STEPS = {"setup": "Setup", "upload": "Upload", "columns": "Columns", "eligibility": "Eligibility",
         "script": "Script", "practice": "Practice", "review": "Review"}
# The journey as the progress bar shows it (21 Dec 2026): the draft's seven steps, then the two
# a started campaign is in. Running and Results are never pages of ?step=: they are what a
# campaign that has been started shows, so a draft cannot open them.
STAGES = {**STEPS, "running": "Running", "results": "Results"}
NEEDS_LIST = ("columns", "eligibility")


def step_states(campaign: dict, script_saved: bool, practised: bool) -> dict[str, bool]:
    """Which steps are done: setup once it exists, the list's three once a list is in, the script
    once saved, practice once a practice call was made. Review is never "done"."""
    listed = bool(campaign["file_name"])
    return {"setup": True, "upload": listed, "columns": listed, "eligibility": listed,
            "script": script_saved, "practice": practised, "review": False}


def first_step(campaign: dict, script_saved: bool) -> str:
    """Where a draft opens: its list first, then its script, then the review."""
    if not campaign["file_name"]:
        return "upload"
    return "review" if script_saved else "script"


async def page(db: Database, session: Session, campaign_id: str, today: date,
               credits_on: bool = False, tz: ZoneInfo | None = None, outcomes: dict | None = None) -> dict | None:
    """A campaign, its contacts (numbers masked) with what each may be called from, the counts, and
    the file's columns; None if there is no such campaign here."""
    cid = _id(campaign_id)
    if cid is None:
        return None
    async with db.workspace(session.workspace_id, session.user_id) as q:
        campaign = await q.one(
            "SELECT c.*, e.name AS employee_name FROM campaigns c"
            " LEFT JOIN employees e ON e.workspace_id = c.workspace_id AND e.id = c.employee_id"
            " WHERE c.workspace_id = %(ws)s AND c.id = %(id)s", id=cid)
        if campaign is None:
            return None
        contacts = await q.all(
            "SELECT id, row_n, name, number, raw_number, related_on, fields, skipped FROM campaign_contacts"
            " WHERE workspace_id = %(ws)s AND campaign_id = %(id)s ORDER BY row_n", id=cid)
        script = await campaign_scripts.view(q, campaign)
        calls = await calls_of(q, campaign) if campaign["status"] != "draft" else None
        results = (await results_of(q, campaign, tz or ZoneInfo("Asia/Kolkata"), outcomes or {})
                   if campaign["status"] != "draft" else None)
        line = await _line_of(q, campaign["employee_id"]) if campaign["employee_id"] else None
        hours = await hours_of(q)
        optouts = await optouts_of(q)
        # What the credit covers, for those who see money (Phase 10d): drafts priced as they stand.
        money = None
        if credits_on and can_edit(session) and campaign["status"] in ("draft", "running", "paused"):
            reserve = campaign["reserve_paise"] if campaign["status"] != "draft" \
                else await campaign_scripts.reserve(q, campaign)
            money = {"balance": await balance_of(q), "reserve": reserve or 0}
    counts = {"total": len(contacts), "ready": 0, "needs_140": 0, "skipped": 0, "dnc": 0, "left_out": 0}
    reasons: dict[str, int] = {}
    for c in contacts:
        c["shown"] = mask(c["number"]) if c["number"] else (c["raw_number"] or "(empty)")
        if c["skipped"]:
            c["state"], c["why"] = "skipped", skip_reason(c["skipped"], c["raw_number"])
            counts["skipped"] += 1
            counts["dnc" if c["skipped"] == "do_not_call" else "left_out"] += 1
            reasons[c["why"]] = reasons.get(c["why"], 0) + 1
            continue
        why = needs_140(campaign["kind"], campaign["list_source"], c["related_on"], today)
        c["state"], c["why"] = ("needs_140", why) if why else ("ready", "")
        counts[c["state"]] += 1
        if why:
            reasons[why] = reasons.get(why, 0) + 1
        if calls is not None:
            c["call"] = calls["by_contact"].get(c["id"])
    table = campaign["file_rows"] or {}
    campaign["kind_name"], campaign["kind_text"] = KINDS[campaign["kind"]]
    campaign["promotional"] = campaign["kind"] in PROMOTIONAL
    campaign["source_text"] = SOURCES[campaign["list_source"]]
    return {"campaign": campaign, "contacts": contacts, "counts": counts, "reasons": reasons,
            "header": table.get("header") or [], "columns": campaign["columns"] or {},
            "can_edit": can_edit(session), "script": script, "calls": calls, "results": results,
            "skipped_reasons": {why: reasons.get(why, 0) for why in SKIP_ORDER},
            "needs_140_reasons": {why: n for why, n in reasons.items() if why not in SKIP_ORDER},
            "line": mask(line["e164"]) if line else "", "hours": hours,
            "money": coverage(money["balance"], money["reserve"],
                              calls["counts"]["queued"] + calls["counts"]["calling"] if calls else counts["ready"])
            if money else None,
            "optouts": {"count": optouts, "over": optouts >= OPTOUT_LIMIT, "limit": OPTOUT_LIMIT, "days": OPTOUT_DAYS}}


# ------------------------------------------------------------------ calling (Phase 10c)

# What became of each contact's call, as the campaign page says it (outbound_calls.status).
CALL_STATES = {"queued": "Waiting", "calling": "Calling now", "done": "Reached", "gave_up": "Not reached",
               "cancelled": "Not called"}
STATE_VERBS = {"pause": ("running",), "resume": ("paused",), "stop": ("running", "paused")}


def call_by(source: str, related_on: date | None, tz: ZoneInfo) -> datetime | None:
    """The last moment an enquiry may be called from the ordinary number: the end of its 7th day
    (needs_140 counts whole days), in the business's time zone. None for other lists."""
    if source != "enquiries" or related_on is None:
        return None
    return datetime.combine(related_on + timedelta(days=CONSENT_DAYS + 1), time(0), tz)


async def _line_of(q, employee_id) -> dict | None:
    return await q.one("SELECT e164 FROM phone_numbers WHERE workspace_id = %(ws)s AND employee_id = %(e)s"
                       " AND status = 'active' AND rent_stopped_at IS NULL ORDER BY created_at LIMIT 1",
                       e=employee_id)


async def balance_of(q) -> int:
    row = await q.one("SELECT coalesce(sum(amount_paise), 0) AS paise FROM credit_ledger WHERE workspace_id = %(ws)s")
    return int(row["paise"])


def coverage(balance: int, reserve: int, count: int) -> dict:
    """What the credit covers (Phase 10d): at least `covers` calls of `count`, each up to `reserve`."""
    covers = min(count, balance // reserve) if reserve > 0 else count
    return {"balance": balance, "reserve": reserve, "count": count, "covers": max(0, covers),
            "all": reserve <= 0 or balance // reserve >= count}


OPTOUT_LIMIT, OPTOUT_DAYS = 5, 10  # as migrations/0034 campaign_optouts and the claim count them (TRAI's bar)
OPTOUT_WHY = (f"{OPTOUT_LIMIT} people your campaigns reached asked not to be called in the last {OPTOUT_DAYS} days. "
              "Read your scripts and lists through, then tick the box to confirm you have.")


async def optouts_of(q) -> int:
    """People reached by the business's campaign calls who asked not to be called (Phase 10e): in the
    last 10 days, since the owner last confirmed reviewing them."""
    return int((await q.one("SELECT campaign_optouts(%(ws)s, now()) AS n"))["n"])


async def _reviewed(q, ticked: bool) -> str:
    """At the opt-out limit: "" once the owner ticks that they reviewed (the count starts again), else why not."""
    if await optouts_of(q) < OPTOUT_LIMIT:
        return ""
    if not ticked:
        return OPTOUT_WHY
    await q.execute("INSERT INTO callout_settings (workspace_id, optouts_reviewed_at) VALUES (%(ws)s, now())"
                    " ON CONFLICT (workspace_id) DO UPDATE SET optouts_reviewed_at = now()")
    return ""


def short_of_credit(balance: int, reserve: int) -> str:
    return (f"Add credit first: one call can cost up to {rupees(reserve)} and you have {rupees(max(balance, 0))}."
            if balance < reserve else "")


async def start(db: Database, session: Session, campaign_id: str, now: datetime, tz: ZoneInfo, ip: str | None,
                enabled: bool, credits_on: bool = False, reviewed: bool = False) -> tuple[str, int]:
    """Starts a draft campaign: ("", how many calls were queued), else (why not, 0). With CREDITS on,
    only while the balance covers at least one call (its reserve, Phase 10d)."""
    if not enabled:
        return "Campaign calls aren't switched on yet.", 0
    if not can_edit(session):
        return "Only the workspace's owner or a manager can start a campaign.", 0
    cid = _id(campaign_id)
    if cid is None:
        return "That campaign doesn't exist.", 0
    async with db.workspace(session.workspace_id, session.user_id) as q:
        campaign = await q.one("SELECT * FROM campaigns WHERE workspace_id = %(ws)s AND id = %(id)s FOR UPDATE", id=cid)
        if campaign is None:
            return "That campaign doesn't exist.", 0
        if campaign["status"] != "draft":
            return "This campaign has already started.", 0
        employee = (await q.one("SELECT id, name, status FROM employees WHERE workspace_id = %(ws)s AND id = %(e)s",
                                e=campaign["employee_id"])) if campaign["employee_id"] else None
        if employee is None:
            return "Choose the AI employee who makes the calls (under Script).", 0
        if employee["status"] != "live":
            return f"{employee['name']} isn't live. Publish {employee['name']} first.", 0
        if await _line_of(q, employee["id"]) is None:
            return f"{employee['name']} has no working phone number to call from.", 0
        if not campaign["script"]:
            return "Read the script through and save it before starting.", 0
        contacts = await q.all("SELECT id, related_on FROM campaign_contacts WHERE workspace_id = %(ws)s"
                               " AND campaign_id = %(id)s AND skipped = '' ORDER BY row_n", id=cid)
        today = now.astimezone(tz).date()
        rows = [{"contact_id": str(c["id"]),
                 "call_by": (by.isoformat() if (by := call_by(campaign["list_source"], c["related_on"], tz)) else None)}
                for c in contacts if not needs_140(campaign["kind"], campaign["list_source"], c["related_on"], today)]
        if not rows:
            if campaign["kind"] in PROMOTIONAL:
                return "Sales, win-back and offer calls need a 140-series number, which isn't available yet.", 0
            return "No one on the list can be called from your number. Upload a list first.", 0
        if why := await _reviewed(q, reviewed):
            return why, 0
        reserve = await campaign_scripts.reserve(q, campaign)
        if credits_on:
            if reserve is None:
                return "Our prices can't be read just now, so nothing was started. Try again in a minute.", 0
            if why := short_of_credit(await balance_of(q), reserve):
                return why, 0
        # The calling hours, days and tries are the business's (Calls out): its defaults until changed.
        await q.execute("INSERT INTO callout_settings (workspace_id) VALUES (%(ws)s) ON CONFLICT DO NOTHING")
        queued = (await q.one("SELECT start_campaign(%(ws)s, %(id)s, %(user)s, %(rows)s::jsonb) AS n", id=cid,
                              user=session.user_id, rows=json.dumps(rows)))["n"]
        await q.execute("UPDATE campaigns SET reserve_paise = %(r)s WHERE workspace_id = %(ws)s AND id = %(id)s",
                        id=cid, r=reserve or 0)
        await activity.add(q, session, "campaign.started", target=campaign["name"],
                           after=f"{queued} to call", ip=ip)
    return "", queued


async def set_state(db: Database, session: Session, campaign_id: str, verb: str, ip: str | None,
                    enabled: bool, credits_on: bool = False, reviewed: bool = False) -> str:
    """Pause, resume or stop a started campaign; "" when done, else why not. Stopping cancels the
    calls still waiting (one being made now ends as it would). With CREDITS on, resuming needs credit
    for one more call (its reserve, worked out again: Phase 10d)."""
    if verb not in STATE_VERBS:
        return "Nothing to do."
    if verb == "resume" and not enabled:
        return "Campaign calls aren't switched on."
    if not can_edit(session):
        return "Only the workspace's owner or a manager can change a campaign."
    cid = _id(campaign_id)
    if cid is None:
        return "That campaign doesn't exist."
    async with db.workspace(session.workspace_id, session.user_id) as q:
        campaign = await q.one("SELECT * FROM campaigns WHERE workspace_id = %(ws)s AND id = %(id)s FOR UPDATE", id=cid)
        if campaign is None:
            return "That campaign doesn't exist."
        if campaign["status"] not in STATE_VERBS[verb]:
            return f"This campaign is {campaign['status']}: it can't be {verb}d now." if verb != "stop" \
                else f"This campaign is {campaign['status']}: there is nothing to stop."
        reserve = campaign["reserve_paise"]
        if verb == "resume":
            fresh = await campaign_scripts.reserve(q, campaign)
            if credits_on and fresh is None:
                return "Our prices can't be read just now. Try again in a minute."
            reserve = fresh if fresh is not None else reserve
            if credits_on and (why := short_of_credit(await balance_of(q), reserve)):
                return why
            if why := await _reviewed(q, reviewed):  # after the credit check: a refused resume keeps the count
                return why
        status = {"pause": "paused", "resume": "running", "stop": "stopped"}[verb]
        await q.execute("UPDATE campaigns SET status = %(s)s, paused_reason = %(why)s, reserve_paise = %(r)s,"
                        " finished_at = CASE WHEN %(s)s = 'stopped' THEN now() ELSE finished_at END"
                        " WHERE workspace_id = %(ws)s AND id = %(id)s", s=status, id=cid, r=reserve,
                        why="owner" if verb == "pause" else "")
        cancelled = 0
        if verb == "stop":
            rows = await q.all("UPDATE outbound_calls SET status = 'cancelled', closed_at = now(), closed_by = %(user)s,"
                               " result = 'The campaign was stopped' WHERE workspace_id = %(ws)s AND campaign_id = %(id)s"
                               " AND status = 'queued' RETURNING id", id=cid, user=session.user_id)
            cancelled = len(rows)
        await activity.add(q, session, f"campaign.{status if verb != 'resume' else 'resumed'}", target=campaign["name"],
                           after=f"{cancelled} calls cancelled" if verb == "stop" else "", ip=ip)
    return ""


async def calls_of(q, campaign: dict) -> dict:
    """A started campaign's calls: each contact's (by contact id) and the counts."""
    rows = await q.all(
        "SELECT o.contact_id, o.status, o.attempts, o.result, o.result_call_id, o.closed_at, l.outcome, l.fields"
        " FROM outbound_calls o LEFT JOIN leads l ON l.workspace_id = o.workspace_id AND l.call_id = o.result_call_id"
        " WHERE o.workspace_id = %(ws)s AND o.campaign_id = %(id)s AND o.consent_said NOT LIKE 'Test call%%'",
        id=campaign["id"])
    by_contact = {}
    counts = {"queued": 0, "calling": 0, "done": 0, "gave_up": 0, "cancelled": 0, "total": len(rows)}
    outcomes: dict[str, int] = {}
    for r in rows:
        counts[r["status"]] += 1
        if r["status"] == "done" and r["outcome"]:
            outcomes[r["outcome"]] = outcomes.get(r["outcome"], 0) + 1
        state = CALL_STATES[r["status"]]
        if r["status"] == "queued" and r["attempts"]:
            state = ("Tried once" if r["attempts"] == 1 else f"Tried {r['attempts']} times") + ", will try again"
        r["state_text"] = state
        if r["contact_id"]:
            by_contact[r["contact_id"]] = r
    counts["optouts"] = (await q.one(
        "SELECT count(*) AS n FROM do_not_call d JOIN outbound_calls o ON o.workspace_id = d.workspace_id"
        " AND o.result_call_id = d.call_id WHERE d.workspace_id = %(ws)s AND d.source = 'caller'"
        " AND o.campaign_id = %(id)s", id=campaign["id"]))["n"]
    counts["left"] = counts["queued"] + counts["calling"]
    counts["finished"] = counts["done"] + counts["gave_up"] + counts["cancelled"]
    return {"by_contact": by_contact, "counts": counts, "outcomes": outcomes}


async def hours_of(q) -> str:
    """When the business's calls go out and how often each is tried (Calls out's settings, or their
    defaults): "Mon to Sat, 10 am to 7 pm; up to 3 tries each, 2 hours apart"."""
    s = await q.one("SELECT from_time, to_time, days, max_attempts, retry_gap_min FROM callout_settings"
                    " WHERE workspace_id = %(ws)s") or calls_out.DEFAULTS
    gap = calls_out.GAPS.get(s["retry_gap_min"]) or f"{s['retry_gap_min']} minutes"
    tries = "1 try each" if s["max_attempts"] == 1 else f"up to {s['max_attempts']} tries each, {gap} apart"
    return f"{calls_out.days_text(s['days'])}, {calls_out.clock(s['from_time'])} to {calls_out.clock(s['to_time'])}; {tries}"


# ------------------------------------------------------------------ progress and results (19 Dec 2026 designs)

# How interested a person sounded, worked out from how the call ended (the owner's choice, 19 Dec:
# by rules, nothing paid; works for calls made before it too).
INTEREST = {"booked": "High", "call_back": "Medium", "just_asking": "Low"}
# The results table's tabs (21 Dec 2026): everyone, then each kind of outcome. "calls" is the old
# name of "all" (a link to ?tab=calls still works).
RESULT_TABS = {"all": "All contacts", "leads": "Leads", "not_interested": "Not interested", "dnc": "Do-not-call",
               "not_reached": "Not reached"}
TAB_ALIASES = {"calls": "all"}
ACTIVITY_SHOWN = 10
QUEUE_SHOWN = 5
KEY_RESPONSE_CHARS = 90
# Where each person on the list stands, one of these and no other (the doughnut's slices, in this order).
CATEGORIES = {"lead": "Leads", "not_interested": "Not interested", "dnc": "Do-not-call",
              "answered": "Answered, no lead", "not_reached": "Not reached", "waiting": "Not called yet"}


def interest_of(outcome: str | None, opted_out: bool = False) -> str:
    return "" if opted_out else INTEREST.get(outcome or "", "")


def next_step_of(row: dict, tz: ZoneInfo) -> str:
    """What happens next for one person on the list, as the results table says it."""
    if row["opted_out"]:
        return "Added to do-not-call"
    if row["status"] == "queued":
        return "Will try again" if row["attempts"] else "Waiting to be called"
    if row["status"] == "calling":
        return "On the call now"
    if row["status"] == "cancelled":
        return "Not called"
    if row["status"] == "gave_up":
        return "No answer after every try"
    if row["lead_done"]:
        return "Done"
    when = ""
    if row["callback_at"]:
        at = row["callback_at"].astimezone(tz)
        when = f" {at.day} {at:%b}, {at.hour % 12 or 12}{f':{at.minute:02d}' if at.minute else ''} {'am' if at.hour < 12 else 'pm'}"
    return {"booked": "Booked" + (" for" + when if when else ""),
            "call_back": "Call back" + when,
            "just_asking": "Follow up",
            "not_interested": "None", "wrong_number": "None"}.get(row["outcome"] or "", "Follow up" if row["lead_id"] else "")


def outcome_text(row: dict, outcomes: dict) -> str:
    if row["opted_out"]:
        return "Not interested"
    if row["status"] == "done":
        return outcomes.get(row["outcome"] or "", "") or ("Lead" if row["lead_id"] else "Answered")
    if row["status"] == "gave_up" or (row["status"] == "queued" and row["attempts"]):
        return "Not answered"
    return CALL_STATES[row["status"]]


def category_of(row: dict) -> str:
    """Where one person stands. Opting out comes first, then a real lead (a lead record whose outcome
    isn't "not interested" or "wrong number": the Leads page's own rule), then not interested, then
    anyone else who answered; anyone tried and not reached (given up, waiting for the next try, or
    whose next try was cancelled when the campaign stopped); anyone not yet called, or not called
    at all because the campaign was stopped."""
    if row["opted_out"]:
        return "dnc"
    if row["status"] == "done":
        if row["lead_id"] and (row["outcome"] or "") not in NOT_LEADS:
            return "lead"
        if (row["outcome"] or "") == "not_interested":
            return "not_interested"
        return "answered"
    if row["status"] == "gave_up" or (row["status"] in ("queued", "cancelled") and row["attempts"]):
        return "not_reached"
    return "waiting"


def key_response_of(row: dict) -> str:
    """What the call came to, in the person's own terms where there is one: the call's summary, else
    the dialer's note ("No answer after every try"); empty if neither exists."""
    text = " ".join(((row["summary"] or "") if row["status"] == "done" else (row["result"] or "")).split())
    if not text and row["status"] == "done":
        text = " ".join((row["result"] or "").split())
    return text if len(text) <= KEY_RESPONSE_CHARS else text[:KEY_RESPONSE_CHARS - 1].rstrip() + "…"


def due_text(due_at: datetime, now: datetime, tz: ZoneInfo) -> str:
    """When a waiting call is due: "Next in line" once its time has come (it goes out in calling
    hours), else "From 3:40 pm" (with the day if it isn't today)."""
    if due_at <= now:
        return "Next in line"
    at = due_at.astimezone(tz)
    clock = f"{at.hour % 12 or 12}{f':{at.minute:02d}' if at.minute else ''} {'am' if at.hour < 12 else 'pm'}"
    return f"From {clock}" if at.date() == now.astimezone(tz).date() else f"From {at.day} {at:%b}, {clock}"


def try_text(attempts: int, tries: int) -> str:
    return "First call" if not attempts else f"Try {attempts + 1} of {tries}"


async def results_of(q, campaign: dict, tz: ZoneInfo, outcomes: dict) -> dict:
    """A started campaign's people: each one's call, outcome, interest and next step, newest call
    first; the counts for the cards and the tabs; and the latest calls for Live activity."""
    rows = await q.all(
        "SELECT o.id, o.contact_id, o.to_number, o.status, o.attempts, o.last_try_at, o.closed_at, o.result,"
        " o.result_call_id, o.due_at, o.created_at, k.name, k.fields AS contact_fields, l.id AS lead_id, l.outcome, l.callback_at,"
        " l.done AS lead_done, l.fields AS lead_fields, c.started_at AS call_at, c.duration_s, c.summary,"
        " EXISTS (SELECT 1 FROM do_not_call d WHERE d.workspace_id = o.workspace_id AND d.call_id = o.result_call_id"
        "   AND d.source = 'caller') AS opted_out"
        " FROM outbound_calls o"
        " LEFT JOIN campaign_contacts k ON k.workspace_id = o.workspace_id AND k.id = o.contact_id"
        " LEFT JOIN leads l ON l.workspace_id = o.workspace_id AND l.call_id = o.result_call_id"
        " LEFT JOIN calls c ON c.workspace_id = o.workspace_id AND c.id = o.result_call_id"
        " WHERE o.workspace_id = %(ws)s AND o.campaign_id = %(id)s AND o.consent_said NOT LIKE 'Test call%%'",
        id=campaign["id"])
    settings = await q.one("SELECT max_attempts FROM callout_settings WHERE workspace_id = %(ws)s")
    tries = (settings or calls_out.DEFAULTS)["max_attempts"]
    for r in rows:
        r["shown"] = mask(r["to_number"])
        r["at"] = r["call_at"] or r["last_try_at"]
        r["outcome_text"] = outcome_text(r, outcomes)
        r["interest"] = interest_of(r["outcome"], r["opted_out"]) if r["status"] == "done" else ""
        r["next_step"] = next_step_of(r, tz)
        r["tried"] = r["attempts"] > 0 or r["status"] in ("calling", "done", "gave_up")
        r["category"] = category_of(r)
        r["key_response"] = key_response_of(r)
    rows.sort(key=lambda r: (r["at"] is None, -(r["at"].timestamp() if r["at"] else 0), r["name"] or ""))
    made = [r for r in rows if r["tried"]]
    reached = sum(1 for r in rows if r["status"] == "done")
    by_category = {key: sum(1 for r in rows if r["category"] == key) for key in CATEGORIES}
    leads = by_category["lead"]
    not_reached = by_category["not_reached"]
    opted = by_category["dnc"]
    not_interested = by_category["not_interested"]
    pct = lambda n, of: round(100 * n / of) if of else 0  # noqa: E731
    activity = []
    for r in [r for r in rows if r["last_try_at"] or r["call_at"]][:ACTIVITY_SHOWN]:
        if r["opted_out"]:
            text, tone = "Not interested · Added to do-not-call", "bad"
        elif r["status"] == "done":
            text, tone = ("Answered · Lead added" if r["lead_id"] else "Answered"), "good"
        elif r["status"] == "calling":
            text, tone = "Calling now", "now"
        elif r["status"] == "queued":
            text, tone = f"Not answered · Try {r['attempts']}/{tries}", "warn"
        else:
            text, tone = "Not answered · no more tries", "warn"
        activity.append({"at": r["at"], "who": r["name"], "shown": r["shown"], "text": text, "tone": tone,
                         "call_id": r["result_call_id"]})
    # What the monitor's progress chart shows: every call on the list, by where it stands now.
    on_call = sum(1 for r in rows if r["status"] == "calling")
    progress = {"reached": reached, "not_answered": sum(1 for r in rows if r["status"] == "gave_up"),
                "retrying": sum(1 for r in rows if r["status"] == "queued" and r["attempts"]),
                "on_call": on_call,
                "waiting": sum(1 for r in rows if r["status"] == "queued" and not r["attempts"]),
                "not_called": sum(1 for r in rows if r["status"] == "cancelled")}
    # The next calls, in the order the dialer takes them (campaigns.sql claim_due_callbacks: due, then made).
    waiting = sorted((r for r in rows if r["status"] == "queued"), key=lambda r: (r["due_at"], r["created_at"]))
    now = datetime.now(tz)
    queue = [{"name": r["name"], "shown": r["shown"], "try": try_text(r["attempts"], tries),
              "due": due_text(r["due_at"], now, tz), "retry": bool(r["attempts"])} for r in waiting[:QUEUE_SHOWN]]
    return {"rows": rows, "activity": activity, "tries": tries, "progress": progress, "queue": queue,
            "queued": len(waiting), "categories": by_category,
            "cards": {"total": len(rows), "made": len(made), "reached": reached, "reached_pct": pct(reached, len(made)),
                      "reached_of_all": pct(reached, len(rows)), "leads": leads, "leads_pct": pct(leads, reached),
                      "leads_of_all": pct(leads, len(rows)), "not_interested": not_interested,
                      "not_interested_pct": pct(not_interested, len(rows)),
                      "not_reached": not_reached, "not_reached_pct": pct(not_reached, len(made)),
                      "not_reached_of_all": pct(not_reached, len(rows)), "dnc": opted, "dnc_pct": pct(opted, len(rows))},
            "tabs": {"all": len(rows), "leads": leads, "not_interested": not_interested, "dnc": opted,
                     "not_reached": by_category["not_reached"]}}


def results_shown(results: dict, tab: str, search: str) -> list[dict]:
    """The results table's rows for one tab, and a search by name or number."""
    rows = results["rows"]
    tab = TAB_ALIASES.get(tab, tab)
    if tab in ("leads", "not_interested", "dnc", "not_reached"):
        key = {"leads": "lead"}.get(tab, tab)
        rows = [r for r in rows if r["category"] == key]
    words = " ".join(search.split()).lower()
    if words:
        digits = re.sub(r"\D", "", words)
        rows = [r for r in rows if words in (r["name"] or "").lower() or (len(digits) >= 3 and digits in r["to_number"])]
    return rows


def export_csv(campaign: dict, results: dict, questions: tuple[str, ...], tz: ZoneInfo, full_numbers: bool = False) -> str:
    """The Results page's report: one line per person on the list, with what they answered. The
    numbers are masked unless `full_numbers` (the owner's explicit, confirmed, logged request)."""
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Name", "Phone", "Status", "Outcome", "Key response", "Interest", "Next step", "Call time",
                     "Call length (s)", *questions])
    for r in results["rows"]:
        # What a person typed or said (their name from the list, the call's summary, their answers) goes
        # through _cell: a spreadsheet would run one that starts with = + - or @ as a formula.
        shown = (lambda v: "" if v is None else str(v)) if full_numbers else mask_in_text  # a number said in words stays masked too
        answers = [_cell(shown((r["lead_fields"] or {}).get(f"campaign_q{i}") or "")) for i in range(1, len(questions) + 1)]
        writer.writerow([_cell(shown(r["name"] or "")), r["to_number"] if full_numbers else r["shown"], CALL_STATES[r["status"]],
                         r["outcome_text"], _cell(shown(r["key_response"])), r["interest"], r["next_step"],
                         r["at"].astimezone(tz).strftime("%Y-%m-%d %H:%M") if r["at"] else "",
                         r["duration_s"] if r["duration_s"] is not None else "", *answers])
    return out.getvalue()


# ------------------------------------------------------------------ one contact's page (21 Dec 2026)

# How a call attempt is labelled on a contact's timeline: (the words, the tone the page colours it by).
ATTEMPT_TONES = {"answered": "Answered", "lead": "Lead", "not_interested": "Not interested", "dnc": "Do-not-call",
                 "no_answer": "No answer", "busy": "Busy", "retry": "Retry scheduled", "calling": "On a call now",
                 "waiting": "First call scheduled", "stopped": "Not called", "other": "Call"}
CONTACT_PROFILE_SKIP = ("company", "source")  # shown on their own lines, not among the other details


def stamp(at: datetime | None, tz: ZoneInfo) -> str:
    """21 Dec 2026, 3:24 pm."""
    if at is None:
        return ""
    at = at.astimezone(tz)
    return f"{at.day} {at:%b %Y}, {at.hour % 12 or 12}:{at.minute:02d} {'am' if at.hour < 12 else 'pm'}"


def duration_text(seconds: int | None) -> str:
    if seconds is None:
        return ""
    return f"{seconds // 60}m {seconds % 60:02d}s" if seconds >= 60 else f"{seconds}s"


def email_of(fields: dict) -> str:
    """The contact's email as the list gave it: the first value with an @ under a key that says mail."""
    for key, value in fields.items():
        if "mail" in key.lower() and "@" in str(value):
            return str(value)
    return ""


def attempt_tone(call: dict) -> str:
    """How one answered call ended, from its records: opting out, then what its lead says, then the
    call's own outcome (no credit, closed line), else just answered. A call whose records say it was
    busy is shown as busy (the dialer doesn't record that apart today, so it appears only if written)."""
    said = f"{call.get('end_reason') or ''} {call.get('failure') or ''}".lower()
    if call["opted_out"]:
        return "dnc"
    if call["lead_outcome"] in ("booked", "call_back", "just_asking"):
        return "lead"
    if call["lead_outcome"] == "not_interested":
        return "not_interested"
    if "busy" in said:
        return "busy"
    return "answered" if not call["outcome"] else "other"


async def contact_of(db: Database, session: Session, campaign_id: str, contact_id: str, tz: ZoneInfo,
                     outcomes: dict, tab: str = "all", search: str = "") -> dict | None:
    """One person on a campaign's list: who they are, where they stand, every call made to them
    (the records the agent wrote, then what the dialer knows of the other tries), and the people on
    either side of them in the results' own order. None if there is no such campaign or contact here."""
    cid, kid = _id(campaign_id), _id(contact_id)
    if cid is None or kid is None:
        return None
    async with db.workspace(session.workspace_id, session.user_id) as q:
        campaign = await q.one(
            "SELECT c.*, e.name AS employee_name, e.id AS employee_uuid FROM campaigns c"
            " LEFT JOIN employees e ON e.workspace_id = c.workspace_id AND e.id = c.employee_id"
            " WHERE c.workspace_id = %(ws)s AND c.id = %(id)s", id=cid)
        contact = await q.one("SELECT * FROM campaign_contacts WHERE workspace_id = %(ws)s AND campaign_id = %(c)s"
                              " AND id = %(k)s", c=cid, k=kid) if campaign else None
        if campaign is None or contact is None:
            return None
        results = await results_of(q, campaign, tz, outcomes) if campaign["status"] != "draft" else None
        row = next((r for r in results["rows"] if r["contact_id"] == kid), None) if results else None
        number = contact["number"]
        records = []
        if row is not None and number:
            records = await q.all(
                "SELECT c.id, c.started_at, c.duration_s, c.direction, c.end_reason, c.failure, c.summary, c.outcome,"
                " c.recording_path, e.name AS employee_name, l.id AS lead_id, l.outcome AS lead_outcome, l.callback_at,"
                " EXISTS (SELECT 1 FROM do_not_call d WHERE d.workspace_id = c.workspace_id AND d.call_id = c.id"
                "   AND d.source = 'caller') AS opted_out"
                " FROM calls c LEFT JOIN employees e ON e.workspace_id = c.workspace_id AND e.id = c.employee_id"
                " LEFT JOIN leads l ON l.workspace_id = c.workspace_id AND l.call_id = c.id"
                " WHERE c.workspace_id = %(ws)s AND c.direction = 'outbound' AND (c.id = %(res)s OR ("
                "   (c.from_number = %(n)s OR c.to_number = %(n)s) AND c.started_at >= %(since)s"
                "   AND NOT EXISTS (SELECT 1 FROM outbound_calls o2 WHERE o2.workspace_id = c.workspace_id"
                "     AND o2.result_call_id = c.id AND o2.id <> %(oid)s)))"
                " ORDER BY c.started_at", res=row["result_call_id"], n=number, oid=row["id"],
                since=(campaign["started_at"] or campaign["created_at"]) - timedelta(minutes=5))
    # The neighbours: the results' own order, for the tab and search the page was opened from.
    tab = TAB_ALIASES.get(tab, tab)
    tab = tab if tab in RESULT_TABS else "all"
    shown = results_shown(results, tab, search) if results else []
    ids = [r["contact_id"] for r in shown]
    if kid not in ids:  # not in that tab any more: the whole list
        tab, shown = "all", (results["rows"] if results else [])
        ids = [r["contact_id"] for r in shown]
    at = ids.index(kid) if kid in ids else None
    near = lambda i: ({"id": str(shown[i]["contact_id"]), "name": shown[i]["name"] or "No name"}  # noqa: E731
                      if i is not None and 0 <= i < len(shown) else None)
    # The attempts, each from a record that exists.
    attempts = []
    for call in records:
        tone = attempt_tone(call)
        attempts.append({"call_id": str(call["id"]), "tone": tone, "label": ATTEMPT_TONES[tone],
                         "when": stamp(call["started_at"], tz), "at": call["started_at"],
                         "duration": duration_text(call["duration_s"]), "employee": call["employee_name"] or "",
                         "summary": " ".join((call["summary"] or "").split()),
                         "lead_outcome": outcomes.get(call["lead_outcome"] or "", ""), "recorded": True})
    unrecorded = max(0, row["attempts"] - len(attempts) - (1 if row["status"] == "calling" else 0)) if row else 0
    numbered = row is not None and unrecorded == 0
    for n, a in enumerate(attempts, 1):
        a["number"] = n if numbered else None
    extra = []
    if unrecorded:
        later = row["last_try_at"] is not None and (not attempts or row["last_try_at"] > attempts[-1]["at"])
        extra.append({"call_id": "", "tone": "no_answer", "label": ATTEMPT_TONES["no_answer"], "recorded": False, "number": None,
                      "when": stamp(row["last_try_at"], tz) if later else "", "at": row["last_try_at"],
                      "duration": "", "employee": campaign["employee_name"] or "", "lead_outcome": "",
                      "summary": f"{unrecorded} {'try' if unrecorded == 1 else 'tries'} where nobody answered. "
                                 "The dialer keeps how many, not the time of each.",
                      "first": not later and bool(attempts)})
    timeline = [a for a in extra if a["first"]] + attempts + [a for a in extra if not a["first"]] if extra else attempts
    nxt = None
    if row is not None:
        if row["status"] == "calling":
            nxt = {"tone": "calling", "label": ATTEMPT_TONES["calling"], "text": "A call to them is under way now."}
        elif row["status"] == "queued":
            tone = "retry" if row["attempts"] else "waiting"
            nxt = {"tone": tone, "label": ATTEMPT_TONES[tone], "text":
                   f"{try_text(row['attempts'], results['tries'])}. {due_text(row['due_at'], datetime.now(tz), tz)}."}
        elif row["status"] == "gave_up":
            nxt = {"tone": "no_answer", "label": "No more tries", "text": row["result"] or "No answer after every try."}
        elif row["status"] == "cancelled":
            nxt = {"tone": "stopped", "label": ATTEMPT_TONES["stopped"], "text": row["result"] or "The campaign was stopped."}
    fields = contact["fields"] or {}
    skipped = SKIPPED.get(contact["skipped"] or "", "")
    if contact["skipped"] == "bad_number":
        skipped = skip_reason("bad_number", contact["raw_number"])
    return {"campaign": {"id": str(campaign["id"]), "name": campaign["name"], "status": campaign["status"],
                         "kind_name": KINDS[campaign["kind"]][0], "employee_name": campaign["employee_name"] or "",
                         "employee_id": campaign["employee_uuid"], "source_text": SOURCES[campaign["list_source"]]},
            "contact": {"id": str(contact["id"]), "name": contact["name"] or "", "row_n": contact["row_n"],
                        "shown": mask(number) if number else (contact["raw_number"] or "(no number)"),
                        "email": email_of(fields), "company": fields.get("Company", ""), "source": fields.get("Source", ""),
                        "related_on": contact["related_on"],
                        "others": {k: v for k, v in fields.items() if k not in ("Company", "Source")
                                   and not ("mail" in k.lower() and "@" in str(v))},
                        "skipped": skipped},
            "row": row, "attempts": timeline, "next": nxt, "records": len(attempts), "numbered": numbered,
            "tries": results["tries"] if results else None,
            "tab": tab, "search": search, "position": (at + 1) if at is not None else None, "of": len(shown),
            "previous": near(at - 1) if at is not None else None, "following": near(at + 1) if at is not None else None,
            "last_contacted": stamp(row["at"], tz) if row and row["tried"] else ""}
