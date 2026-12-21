"""Campaigns (Phase 10a): lists of people for the AI employee to call, uploaded and checked. Starting
one and placing its calls (10c) is test_campaign_calls.py.

  - reading the upload: .csv (any of , ; tab |, a byte-order mark, Windows text, with or without a
    header row) and .xlsx (read with the standard library: shared and inline text, phone numbers
    stored as numbers, dates as Excel day numbers); too big, too many, empty, .xls or another kind,
    and a zip bomb are refused with a message for the owner;
  - which column is the phone, the name and the date, from what is in them; the owner may change it;
  - each contact: left out if not an Indian mobile number, the same number again, or on the
    do-not-call list; the other columns kept;
  - which calls need a 140-series number (TRAI, Feb 2025): sales, win-back and offers; a list that
    isn't the business's own; enquiries older than 7 days, or undated;
  - over HTTP: the flag, the tabs, making a campaign (the owner's word about the list is required),
    uploading, changing columns, deleting; numbers masked on the page; owners and managers change
    it, viewers look; another workspace sees none of it.

No network, no paid request. Needs the laptop's Postgres (dev/compose.yaml).

    python test_campaigns.py
"""

import io
import re
import sys
import warnings
import zipfile
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import campaigns  # noqa: E402
from dashboard.campaigns import TableError  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import ORIGIN, post, settings, sign_in  # noqa: E402

failures = 0
IST = ZoneInfo("Asia/Kolkata")
TODAY = datetime.now(IST).date()


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:300]}" if detail != "" and not ok else ""))


def refused(filename: str, data: bytes, why: str) -> bool:
    try:
        campaigns.read_table(filename, data)
    except TableError as exc:
        return why in str(exc)
    return False


def xlsx(rows: list[list], *, shared_strings: bool = True, doctype: bool = False) -> bytes:
    """A minimal .xlsx: text as shared strings (or inline), numbers as numbers."""
    strings: list[str] = []
    out_rows = []
    for r, row in enumerate(rows, start=1):
        cells = []
        for c, value in enumerate(row):
            ref = f"{chr(65 + c)}{r}"
            if isinstance(value, (int, float)):
                cells.append(f'<c r="{ref}"><v>{value}</v></c>')
            elif shared_strings:
                strings.append(str(value))
                cells.append(f'<c r="{ref}" t="s"><v>{len(strings) - 1}</v></c>')
            else:
                cells.append(f'<c r="{ref}" t="inlineStr"><is><t>{value}</t></is></c>')
        out_rows.append(f'<row r="{r}">{"".join(cells)}</row>')
    ns = 'xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"'
    rel = 'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"'
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/workbook.xml", f'<workbook {ns} {rel}><sheets><sheet name="Leads" sheetId="1" r:id="rId1"/></sheets></workbook>')
        zf.writestr("xl/_rels/workbook.xml.rels",
                    '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                    '<Relationship Id="rId1" Target="worksheets/sheet1.xml" Type="x"/></Relationships>')
        head = '<!DOCTYPE x [<!ENTITY a "b">]>' if doctype else ""
        zf.writestr("xl/worksheets/sheet1.xml", f'{head}<worksheet {ns}><sheetData>{"".join(out_rows)}</sheetData></worksheet>')
        if shared_strings:
            zf.writestr("xl/sharedStrings.xml",
                        f'<sst {ns}>' + "".join(f"<si><t>{s}</t></si>" for s in strings) + "</sst>")
    return buf.getvalue()


def reading() -> None:
    print("reading the upload")
    header, rows = campaigns.read_table("leads.csv", b"Name,Mobile\nRavi,98765 43210\n,\nAsha,9123456789\n")
    check(".csv with a header: the header, then the rows, blank ones dropped",
          header == ["Name", "Mobile"] and rows == [["Ravi", "98765 43210"], ["Asha", "9123456789"]], (header, rows))
    header, rows = campaigns.read_table("x.csv", b"Ravi;9876543210;Nellore\nAsha;9123456789;Kavali\n")
    check("semicolons, and no header (the first row has a phone number): Column 1 on, nothing lost",
          header == ["Column 1", "Column 2", "Column 3"] and len(rows) == 2 and rows[0][1] == "9876543210", (header, rows))
    header, rows = campaigns.read_table("x.csv", "﻿Name\tPhone\nRavi\t9876543210\n".encode("utf-8"))
    check("tabs, and Excel's byte-order mark", header == ["Name", "Phone"] and rows == [["Ravi", "9876543210"]], header)
    header, rows = campaigns.read_table("x.csv", "Name,Phone\nJosé,9876543210\n".encode("cp1252"))
    check("Windows text (not UTF-8) still reads", rows == [["José", "9876543210"]], rows)
    header, rows = campaigns.read_table("x.csv", b"Name,Phone,City\nRavi,9876543210\n")
    check("short rows are padded", rows == [["Ravi", "9876543210", ""]], rows)
    header, rows = campaigns.read_table("x.csv", b"Name,Phone\n  Ravi   Kumar ,9876543210\n")
    check("spaces tidied", rows[0][0] == "Ravi Kumar", rows)

    check("empty: refused", refused("x.csv", b"", "empty"))
    check("only blank lines: refused", refused("x.csv", b"\n,,\n\n", "No contacts"))
    check("a header and nothing under it: refused", refused("x.csv", b"Name,Phone\n", "no contacts under it"))
    big = "Name,Phone\n" + "".join(f"P{i},98{i:08d}\n" for i in range(501))
    check("501 contacts: refused, with the count and the limit",
          refused("x.csv", big.encode(), "has 501 contacts. A campaign takes up to 500"))
    ok = "Name,Phone\n" + "".join(f"P{i},98{i:08d}\n" for i in range(500))
    check("500 contacts: fine", len(campaigns.read_table("x.csv", ok.encode())[1]) == 500)
    check("over 2 MB: refused", refused("x.csv", b"x" * (campaigns.MAX_FILE_BYTES + 1), "over 2 MB"))
    check("an old .xls: refused, with what to do", refused("x.xls", b"\xd0\xcf\x11\xe0", "Save As"))
    check("a .pdf: refused", refused("x.pdf", b"%PDF-1.4", "Upload a .csv or .xlsx"))

    print("\n.xlsx files")
    serial = (date(2026, 12, 10) - date(1899, 12, 30)).days
    header, rows = campaigns.read_table("leads.xlsx", xlsx([["Customer name", "Mobile", "Enquiry date"],
                                                            ["Ravi", 9876543210, serial], ["Asha", "+91 91234 56789", ""]]))
    check("shared text, a phone stored as a number (all its digits), a date as a day number",
          header == ["Customer name", "Mobile", "Enquiry date"] and rows[0] == ["Ravi", "9876543210", str(serial)]
          and rows[1][:2] == ["Asha", "+91 91234 56789"], (header, rows))
    check("  that day number is 10 Dec 2026", campaigns.parse_date(rows[0][2]) == date(2026, 12, 10))
    header, rows = campaigns.read_table("x.xlsx", xlsx([["Name", "Phone"], ["Ravi", "9876543210"]], shared_strings=False))
    check("inline text", rows == [["Ravi", "9876543210"]], rows)
    header, rows = campaigns.read_table("x.xlsx", xlsx([["Name", "Phone"], ["Ravi", 9.87654321e9]]))
    check("9.87654321E9 is 9876543210", rows[0][1] == "9876543210", rows)
    check("an .xlsx named .csv is still read as one", campaigns.read_table("x.csv", xlsx([["Name", "Phone"], ["R", 9876543210]]))[1]
          == [["R", "9876543210"]])
    check("a broken .xlsx: refused", refused("x.xlsx", b"PK\x03\x04broken", "couldn't be read"))
    check("XML with a DOCTYPE (entity tricks): refused", refused("x.xlsx", xlsx([["a", "b"]], doctype=True), "couldn't be read"))
    bomb = io.BytesIO()
    with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("xl/worksheets/sheet1.xml", b"<a>" + b" " * (campaigns.MAX_XLSX_UNPACKED + 10) + b"</a>")
    check(f"a small file that unpacks to over {campaigns.MAX_XLSX_UNPACKED // 2**20} MB: refused",
          len(bomb.getvalue()) < campaigns.MAX_FILE_BYTES and refused("x.xlsx", bomb.getvalue(), "too big once opened"))


def columns() -> None:
    print("\nwhich column is which")
    header = ["Sr", "Company name", "Customer name", "Contact", "Enquiry date", "City"]
    rows = [["1", "Sun Traders", "Ravi", "98765 43210", "10/12/2026", "Nellore"],
            ["2", "Moon Co", "Asha", "9123456789", "11-12-2026", "Kavali"],
            ["3", "", "Kiran", "not given", "", "Ongole"]]
    cols = campaigns.detect_columns(header, rows)
    check("the phone from what is in it (header 'Contact'), the person's name before the company's, the date",
          cols == {"number": 3, "name": 2, "company": 1, "source": None, "date": 4}, cols)
    cols = campaigns.detect_columns(["A", "B"], [["Ravi", "9876543210"], ["Asha", "9123456789"]])
    check("no headers to go by: the phone still found, no name guessed", cols == {"number": 1, "name": None, "company": None, "source": None, "date": None}, cols)
    check("no column of mobile numbers: none", campaigns.detect_columns(["Name", "Phone"], [["Ravi", "040 2345 6789"],
                                                                                           ["Asha", "12345"]])["number"] is None)
    check("dates as people write them", [campaigns.parse_date(x) for x in (
        "05/12/2026", "5 Dec 2026", "2026-12-05", "05-12-2026 10:30", "Dec 5, 2026", "05.12.2026", "5-Dec-26")]
        == [date(2026, 12, 5)] * 7)
    check("day first, as in India: 03/04/2026 is 3 April", campaigns.parse_date("03/04/2026") == date(2026, 4, 3))
    check("not dates: none", [campaigns.parse_date(x) for x in ("hello", "", "12345", "99/99/2026")] == [None] * 4)
    check("the owner's choice of columns, checked",
          campaigns.columns_from_form({"col_number": "1", "col_name": "0", "col_date": ""}, 3)
          == {"number": 1, "name": 0, "company": None, "source": None, "date": None}
          and campaigns.columns_from_form({"col_number": "", "col_name": "0"}, 3) is None
          and campaigns.columns_from_form({"col_number": "1", "col_name": "1"}, 3) is None
          and campaigns.columns_from_form({"col_number": "7"}, 3) is None
          and campaigns.columns_from_form({"col_number": "x"}, 3) is None)

    print("\neach contact")
    header = ["Name", "Phone", "Date", "City", "Product"]
    rows = [["Ravi", "98765 43210", "10/12/2026", "Nellore", "3 kW"], ["Asha", "9123456789", "", "", ""],
            ["Ravi again", "+91 98765-43210", "", "", ""], ["Kiran", "040 23456789", "", "", ""],
            ["Meena", "9000000001", "", "Ongole", ""]]
    out = campaigns.contacts_from(header, rows, {"number": 1, "name": 0, "date": 2}, {"+919123456789"})
    check("numbered from 1 in the list's order", [c["row_n"] for c in out] == [1, 2, 3, 4, 5])
    check("kept, on the do-not-call list, the same number again, not a mobile number, kept",
          [c["skipped"] for c in out] == ["", "do_not_call", "duplicate", "bad_number", ""], [c["skipped"] for c in out])
    check("the number as +91 and ten digits; what was typed kept for the ones left out",
          out[0]["number"] == "+919876543210" and out[3]["number"] is None and out[3]["raw_number"] == "040 23456789")
    check("the other columns kept, empty ones not", out[0]["fields"] == {"City": "Nellore", "Product": "3 kW"}
          and out[1]["fields"] == {} and out[0]["related_on"] == date(2026, 12, 10))
    many = campaigns.contacts_from([f"C{i}" for i in range(25)] + ["Phone"], [["v"] * 25 + ["9876543210"]],
                                   {"number": 25, "name": None, "date": None}, set())
    check(f"at most {campaigns.MAX_FIELDS} other columns", len(many[0]["fields"]) == campaigns.MAX_FIELDS)

    print("\nwhich calls need a 140-series number")
    old, recent = TODAY - timedelta(days=8), TODAY - timedelta(days=7)
    cases = (("sales", "customers", recent, "A sales or promotional call"),
             ("win_back", "customers", recent, "A sales or promotional call"),
             ("offer", "opted_in", recent, "A sales or promotional call"),
             ("feedback", "other", recent, "Not your own enquiries or customers"),
             ("follow_up", "enquiries", old, "Enquired more than 7 days ago"),
             ("follow_up", "enquiries", None, "No enquiry date in the list"),
             ("follow_up", "enquiries", recent, ""),
             ("reminder", "customers", None, ""), ("payment", "customers", old, ""), ("renewal", "opted_in", None, ""))
    for kind, source, when, why in cases:
        got = campaigns.needs_140(kind, source, when, TODAY)
        check(f"{kind}, {source}, {'no date' if when is None else f'{(TODAY - when).days} days ago'}: "
              f"{why or 'from the ordinary number'}", got == why, got)
    check("every kind is a known one, and the promotional ones are kinds",
          campaigns.PROMOTIONAL <= set(campaigns.KINDS) and len(campaigns.KINDS) == 8)


def db(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        cursor = admin.execute(sql, args)
        return cursor.fetchall() if cursor.description else None


def multipart(fields: dict, filename: str, data: bytes) -> tuple[bytes, str]:
    boundary = "----callvilo-test-boundary"
    parts = [f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode() for k, v in fields.items()]
    parts.append(f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="{filename}"\r\n'
                 f"Content-Type: application/octet-stream\r\n\r\n".encode() + data + b"\r\n")
    return b"".join(parts) + f"--{boundary}--\r\n".encode(), f"multipart/form-data; boundary={boundary}"


def upload(client: TestClient, cid: str, filename: str, data: bytes):
    body, kind = multipart({"csrf": client.cookies.get("cv_csrf")}, filename, data)
    return client.post(f"/calls-out/campaigns/{cid}/upload", content=body, headers={"content-type": kind, "origin": ORIGIN})


def pages() -> None:
    sender = FakeSender()
    with throwaway_database() as urls:
        def app(**extra):
            return create_app(settings(urls.dashboard, **{"CALLS_OUT": "1", "CAMPAIGNS": "1", **extra}), sender=sender,
                              watch_notices=False)

        print("\nthe flag")
        with TestClient(app(CAMPAIGNS="0", CALLS_OUT="0"), follow_redirects=False) as off:
            sign_in(off, sender, "9800000083")  # each client its own number: a code can't be re-sent within 30 s
            check("off (and Calls out off): no tab, no link, the page is a 404",
                  off.get("/calls-out/campaigns").status_code == 404 and 'href="/calls-out"' not in off.get("/").text)
        with TestClient(app(CALLS_OUT="0"), follow_redirects=False) as only:
            sign_in(only, sender, "9800000084")
            check("on with Calls out off: the sidebar link goes to Campaigns, and no tabs",
                  'href="/calls-out/campaigns" title="Outbound campaigns"' in only.get("/").text
                  and only.get("/calls-out").headers.get("location") == "/calls-out/campaigns"
                  and "callout-tabs" not in only.get("/calls-out/campaigns").text
                  and "callout-switch" not in only.get("/calls-out/campaigns").text)
            text = only.get("/calls-out/campaigns").text
            check("  the Calling hours card is on Campaigns, saving back to it",
                  'id="hours-heading">Calling hours<' in text and 'name="back" value="campaigns"' in text
                  and "Test calls go out when you press the button." in text)
            hours = {"from_time": "11:00", "to_time": "18:00", "day_1": "1", "day_3": "1", "max_attempts": "2",
                     "retry_gap_min": "60"}
            r = post(only, "/calls-out/hours", {**hours, "back": "campaigns"})
            ws_only = db(urls, "SELECT workspace_id FROM memberships m JOIN users u ON u.id = m.user_id"
                               " WHERE u.phone = '+919800000084'")[0][0]
            saved = db(urls, "SELECT to_char(from_time, 'HH24:MI'), to_char(to_time, 'HH24:MI'), days, max_attempts,"
                             " retry_gap_min FROM callout_settings WHERE workspace_id = %s", ws_only)
            check("  saved from there: back on Campaigns, and kept", r.status_code == 303
                  and r.headers["location"] == "/calls-out/campaigns?done=hours#hours"
                  and saved == [("11:00", "18:00", [1, 3], 2, 60)], (r.status_code, r.headers.get("location"), saved))
            text = only.get("/calls-out/campaigns?done=hours").text
            check("  shown as saved", "Calling hours saved." in text and 'value="11:00"' in text)
            r = post(only, "/calls-out/hours", {**hours, "to_time": "23:30", "back": "campaigns"})
            check("  outside the allowed hours: refused on the Campaigns page", r.status_code == 400
                  and 'id="list-heading"' in r.text and 'class="field-error"' in r.text)
            check("  the callbacks tab's own form stays off while callbacks are off",
                  post(only, "/calls-out/hours", hours).status_code == 404)

        with TestClient(app(), follow_redirects=False) as client:
            sign_in(client, sender, "9800000081")
            ws = db(urls, "SELECT workspace_id FROM memberships m JOIN users u ON u.id = m.user_id"
                          " WHERE u.phone = '+919800000081'")[0][0]
            emp = db(urls, "INSERT INTO employees (workspace_id, name, status) VALUES (%s, 'Swathi', 'live') RETURNING id",
                     ws)[0][0]

            print("\nthe Campaigns tab")
            text = client.get("/calls-out/campaigns").text
            check("both tabs, Campaigns lit; says nothing is called yet; New campaign opens its first step",
                  'href="/calls-out/campaigns" aria-current="page"' in text and 'href="/calls-out">' in text
                  and "No calls are made yet." in text and 'href="/calls-out/campaigns/new"' in text)
            text = client.get("/calls-out/campaigns/new").text
            check("  stage 1: all 8 purposes as tiles (Payment due too) and the employees to choose from",
                  text.count('type="radio" name="kind" value="') == 8 and 'value="payment"' in text
                  and all(label in text for label, _ in campaigns.KINDS.values()) and "Swathi" in text
                  and 'aria-current="step"' in text and "Review" in text)
            check("  sales, win-back and offers marked as needing a 140 number", text.count("(needs a 140 number)") == 3)
            names = re.findall(r'class="hs-name">([^<]+)<', text)
            check("  the bar shows the nine stages; Running and Results are not links",
                  names == ["Setup", "Upload", "Columns", "Eligibility", "Script", "Practice", "Review", "Running", "Results"]
                  and "?step=running" not in text and "?step=results" not in text, names)
            check("  an About card says what outbound campaigns do", "About outbound campaigns" in text)
            check("  Callbacks and reminders shows the tabs too",
                  'href="/calls-out" aria-current="page"' in client.get("/calls-out").text)

            print("\nmaking a campaign")
            good = {"name": "December follow-ups", "kind": "follow_up", "list_source": "enquiries", "declare": "1",
                    "employee_id": str(emp)}
            r = post(client, "/calls-out/campaigns", {**good, "declare": ""})
            check("without the owner's word about the list: refused, and the form keeps what was typed",
                  r.status_code == 400 and "Tick the box" in r.text and 'value="December follow-ups"' in r.text)
            for change, why in (({"name": " "}, "Give the campaign a name"), ({"kind": "spam"}, "what the calls are for"),
                                ({"list_source": "x"}, "where the list"), ({"employee_id": "not-an-id"}, "one of your AI")):
                r = post(client, "/calls-out/campaigns", {**good, **change})
                check(f"refused: {why}", r.status_code == 400 and why in r.text)
            other_ws = db(urls, "INSERT INTO workspaces (name) VALUES ('Other') RETURNING id")[0][0]
            stranger = db(urls, "INSERT INTO employees (workspace_id, name) VALUES (%s, 'Not yours') RETURNING id",
                          other_ws)[0][0]
            r = post(client, "/calls-out/campaigns", {**good, "employee_id": str(stranger)})
            check("another workspace's employee: refused", r.status_code == 400 and "one of your AI" in r.text)
            r = post(client, "/calls-out/campaigns", good)
            cid = r.headers.get("location", "").rsplit("/", 1)[-1].split("?")[0]
            check("made: on to its Upload step", r.status_code == 303 and r.headers["location"].startswith("/calls-out/campaigns/")
                  and r.headers["location"].endswith("?step=upload"))
            check("  stored with the owner's word, who and when, and logged",
                  db(urls, "SELECT name, kind, list_source, employee_id, declared_by IS NOT NULL, declared_at IS NOT NULL,"
                           " status FROM campaigns WHERE id = %s", cid)
                  == [("December follow-ups", "follow_up", "enquiries", emp, True, True, "draft")]
                  and db(urls, "SELECT action FROM activity_log WHERE workspace_id = %s AND action LIKE 'campaign.%%'", ws)
                  == [("campaign.created",)])
            page = client.get(f"/calls-out/campaigns/{cid}").text
            check("its page opens at the Upload step: the upload form, the date asked for", 'type="file"' in page
                  and "Upload your contact list" in page and "The enquiry date: only the last 7 days" in page)
            check("  Columns and Eligibility can't be opened before a list is in",
                  "Upload your contact list" in client.get(f"/calls-out/campaigns/{cid}?step=columns").text)

            print("\nuploading its list")
            db(urls, "INSERT INTO do_not_call (workspace_id, number, source) VALUES (%s, '+919000000005', 'team')", ws)
            fresh, stale = (TODAY - timedelta(days=2)).strftime("%d/%m/%Y"), (TODAY - timedelta(days=30)).strftime("%d/%m/%Y")
            listing = (f"Customer name,Mobile number,Enquiry date,City\n"
                       f"Ravi,98765 43210,{fresh},Nellore\nAsha,9123456789,{stale},Kavali\nKiran,9000000003,,\n"
                       f"Meena,12345,{fresh},\nRavi twice,+91 98765 43210,{fresh},\nBlocked,9000000005,{fresh},\n").encode()
            r = upload(client, cid, "leads.csv", listing)
            check("uploaded: back to the Upload step, the file shown", r.status_code == 303
                  and r.headers["location"].endswith("?step=upload&done=uploaded")
                  and "leads.csv" in client.get(r.headers["location"]).text)
            page = client.get(f"/calls-out/campaigns/{cid}?step=eligibility").text
            check("6 contacts: 1 from your number, 2 need a 140 number, 2 skipped, 1 on do-not-call",
                  'Total contacts' in page and '>6</text>' in page and 'id="count-ready">1<' in page
                  and 'id="count-140">2<' in page and 'id="count-skipped">2<' in page, page[page.find("cw-legend"):][:900])
            check("  the reasons, counted", all(w in page for w in (
                "<span>Enquired more than 7 days ago</span><strong>1</strong>", "<span>No enquiry date in the list</span><strong>1</strong>",
                "<span>Invalid phone number</span><strong>1</strong>", "<span>Duplicate contact</span><strong>1</strong>",
                "<span>Missing phone number</span><strong>0</strong>",
                "<span>On the do-not-call list</span><strong>1</strong>")), page[page.find("cw-skips"):][:1500])
            check("  numbers masked on the page, never in full", "+91 98••• ••210" in page and "9876543210" not in page
                  and "98765 43210" not in page and "Nellore" in page)
            check("  the columns found: Mobile number, Customer name, Enquiry date",
                  db(urls, "SELECT columns FROM campaigns WHERE id = %s", cid)[0][0]
                  == {"number": 1, "name": 0, "company": None, "source": None, "date": 2})
            check("  stored, with the workspace, and logged with the counts",
                  db(urls, "SELECT count(*), count(*) FILTER (WHERE skipped = ''), count(DISTINCT workspace_id)"
                           " FROM campaign_contacts WHERE campaign_id = %s", cid) == [(6, 3, 1)]
                  and db(urls, "SELECT after FROM activity_log WHERE action = 'campaign.uploaded'")
                  == [("3 contacts kept, 3 left out",)])
            r = upload(client, cid, "notes.pdf", b"%PDF")
            check("a file that isn't a list: the page again, with why", r.status_code == 400 and "Upload a .csv or .xlsx" in r.text)
            r = upload(client, cid, "x.csv", b"Name,Phone\nRavi,040 2345 6789\n")
            check("a list with no mobile numbers: refused, the old list kept", r.status_code == 400
                  and "No column of mobile numbers" in r.text
                  and db(urls, "SELECT count(*) FROM campaign_contacts WHERE campaign_id = %s", cid) == [(6,)])

            print("\nchanging the columns")
            r = post(client, f"/calls-out/campaigns/{cid}/columns", {"col_number": "1", "col_name": "3", "col_date": ""})
            check("the name from City, no date: read again, on to Eligibility", r.status_code == 303
                  and r.headers["location"].endswith("?step=eligibility&done=columns")
                  and db(urls, "SELECT name, related_on FROM campaign_contacts WHERE campaign_id = %s AND row_n = 1", cid)
                  == [("Nellore", None)])
            page = client.get(f"/calls-out/campaigns/{cid}?step=eligibility").text
            check("  without dates, every enquiry needs a 140 number", 'id="count-ready">0<' in page and 'id="count-140">3<' in page)
            r = post(client, f"/calls-out/campaigns/{cid}/columns", {"col_number": "1", "col_name": "1"})
            check("  one column for two things: refused", r.status_code == 400 and "a different column for each" in r.text)
            post(client, f"/calls-out/campaigns/{cid}/columns", {"col_number": "1", "col_name": "0", "col_date": "2"})

            print("\nan .xlsx list, and a sales campaign")
            r = post(client, "/calls-out/campaigns", {**good, "name": "Solar offer", "kind": "sales", "list_source": "customers"})
            sales = r.headers["location"].rsplit("/", 1)[-1].split("?")[0]
            r = upload(client, sales, "customers.xlsx", xlsx([["Name", "Phone"], ["Ravi", 9876543210], ["Asha", 9123456789]]))
            page = client.get(f"/calls-out/campaigns/{sales}?step=eligibility").text
            check("read; sales calls all need a 140 number, whoever is on the list",
                  r.status_code == 303 and 'id="count-140">2<' in page and "A sales or promotional call" in page)
            print("\nmissing and invalid phone numbers, said apart (21 Dec 2026)")
            check("skip_reason: a blank cell is a missing number, anything else bad_number an invalid one",
                  campaigns.skip_reason("bad_number", "") == "Missing phone number"
                  and campaigns.skip_reason("bad_number", "  ") == "Missing phone number"
                  and campaigns.skip_reason("bad_number", "12345") == "Invalid phone number"
                  and campaigns.skip_reason("duplicate", "9876543210") == "Duplicate contact"
                  and campaigns.skip_reason("do_not_call", "9876543210") == "On the do-not-call list")
            r = post(client, "/calls-out/campaigns", {**good, "name": "Gaps"})
            gaps = r.headers["location"].rsplit("/", 1)[-1].split("?")[0]
            upload(client, gaps, "gaps.csv", f"Name,Mobile,Enquiry date\nRavi,9876543210,{fresh}\nNo number,,{fresh}\nShort,12345,{fresh}\nAsha,9123456789,{fresh}\n".encode())
            page = client.get(f"/calls-out/campaigns/{gaps}?step=eligibility").text
            check("a list with a blank and a short number: each counted under its own reason, all skipped ones listed",
                  "<span>Missing phone number</span><strong>1</strong>" in page and "<span>Invalid phone number</span><strong>1</strong>" in page
                  and "Skipped contacts (2)" in page and "<td>Missing phone number" not in page and "Missing phone number" in page)
            page = client.get(f"/calls-out/campaigns/{gaps}?step=upload").text
            check("the upload step shows the file's card with Replace and Remove (and no drop zone)",
                  "gaps.csv" in page and "4 rows" in page and "2 kept" in page and "2 left out" in page and "Replace file" in page
                  and "Remove file" in page and "cw-drop-zone" not in page and f"/calls-out/campaigns/{gaps}/list/clear" in page)
            r = post(client, f"/calls-out/campaigns/{gaps}/list/clear", {})
            page = client.get(f"/calls-out/campaigns/{gaps}?step=upload").text
            check("removing the file: the card goes, the drop zone is back",
                  r.status_code == 303 and "cw-drop-zone" in page and "Replace file" not in page)
            post(client, f"/calls-out/campaigns/{gaps}/delete", {})
            listing_page = client.get("/calls-out/campaigns").text
            check("the list of campaigns: both, newest first, with their counts",
                  listing_page.index("Solar offer") < listing_page.index("December follow-ups") and "3 of 6" in listing_page
                  and "2 of 2" in listing_page)

            print("\nchanging its name or type (15 Dec 2026)")
            page = client.get(f"/calls-out/campaigns/{cid}?step=setup").text
            check("the Setup step offers it, with what was chosen",
                  f'action="/calls-out/campaigns/{cid}/edit"' in page and 'value="December follow-ups"' in page
                  and re.search(r'value="follow_up"[^>]*checked', page) and '<option value="enquiries" selected>' in page
                  and f'href="/calls-out/campaigns/{cid}?step=setup">Change name or type</a>'
                  in client.get("/calls-out/campaigns").text)
            declared = db(urls, "SELECT declared_at FROM campaigns WHERE id = %s", cid)[0][0]
            db(urls, "UPDATE campaigns SET script = '{\"goal\": \"x\"}' WHERE id = %s", cid)
            same = {"name": "  December   follow-ups (2) ", "kind": "follow_up", "list_source": "enquiries"}
            r = post(client, f"/calls-out/campaigns/{cid}/edit", same)
            check("renamed without the tick: saved, tidied, the owner's word and the script kept",
                  r.status_code == 303 and r.headers["location"].endswith("?step=setup&done=edited")
                  and db(urls, "SELECT name, declared_at, script FROM campaigns WHERE id = %s", cid)
                  == [("December follow-ups (2)", declared, {"goal": "x"})]
                  and "Campaign changed." in client.get(r.headers["location"]).text)
            r = post(client, f"/calls-out/campaigns/{cid}/edit", {**same, "kind": "sales"})
            check("a new type without the tick: refused, the Setup step again with what was typed",
                  r.status_code == 400 and "Tick the box" in r.text and re.search(r'value="sales"[^>]*checked', r.text)
                  and db(urls, "SELECT kind FROM campaigns WHERE id = %s", cid) == [("follow_up",)])
            r = post(client, f"/calls-out/campaigns/{cid}/edit", {**same, "kind": "sales", "declare": "1"})
            page = client.get(f"/calls-out/campaigns/{cid}?step=eligibility").text
            check("  with it: the new type, its script starts afresh, the owner's word stored anew",
                  r.status_code == 303 and db(urls, "SELECT kind, script, declared_at > %s FROM campaigns WHERE id = %s",
                                              declared, cid) == [("sales", {}, True)])
            check("  and every contact now needs a 140 number", 'id="count-ready">0<' in page and 'id="count-140">3<' in page)
            for change, why in (({"name": ""}, "Give the campaign a name"), ({"kind": "spam"}, "what the calls are for"),
                                ({"list_source": "x"}, "where the list")):
                r = post(client, f"/calls-out/campaigns/{cid}/edit", {**same, "declare": "1", **change})
                check(f"  refused: {why}", r.status_code == 400 and why in r.text)
            post(client, f"/calls-out/campaigns/{cid}/edit", {**same, "name": "December follow-ups", "declare": "1"})
            check("  changed back, and logged", db(urls, "SELECT name, kind FROM campaigns WHERE id = %s", cid)
                  == [("December follow-ups", "follow_up")]
                  and db(urls, "SELECT count(*) FROM activity_log WHERE action = 'campaign.edited'") == [(3,)])
            db(urls, "UPDATE campaigns SET status = 'running' WHERE id = %s", cid)
            page = client.get(f"/calls-out/campaigns/{cid}?step=running").text
            bar = page[page.find('class="hs cw-steps"'):page.find("</nav>", page.find('class="hs cw-steps"'))]
            check("a started campaign: ?step=running is no step; the bar has Running lit, Setup to Review done and fixed",
                  "Campaign in progress" in page and re.search(r'is-now"[^>]*>\s*<span class="hs-link">[\s\S]*?hs-name">Running<', bar)
                  and bar.count("is-done") == 7 and "<a " not in bar, bar[:400])
            r = post(client, f"/calls-out/campaigns/{cid}/edit", {**same, "declare": "1"})
            check("  once it has started: refused", r.status_code == 400 and "has started" in r.text)
            db(urls, "UPDATE campaigns SET status = 'draft' WHERE id = %s", cid)

            print("\nwho may change it")
            db(urls, "UPDATE memberships SET role = 'viewer' WHERE workspace_id = %s", ws)
            page = client.get(f"/calls-out/campaigns/{cid}?step=eligibility").text
            check("a viewer sees the list, with no forms", "+91 98••• ••210" in page
                  and 'type="file"' not in client.get(f"/calls-out/campaigns/{cid}?step=upload").text
                  and "Delete this campaign" not in page and "New campaign" not in client.get("/calls-out/campaigns").text)
            check("  and is refused if they post", post(client, "/calls-out/campaigns", good).status_code == 403
                  and upload(client, cid, "x.csv", listing).status_code == 403
                  and post(client, f"/calls-out/campaigns/{cid}/delete", {}).status_code == 403
                  and post(client, f"/calls-out/campaigns/{cid}/columns", {"col_number": "1"}).status_code == 403
                  and post(client, f"/calls-out/campaigns/{cid}/edit", {"name": "x", "kind": "follow_up",
                                                                         "list_source": "enquiries"}).status_code in (400, 403)
                  and db(urls, "SELECT name FROM campaigns WHERE id = %s", cid) == [("December follow-ups",)])
            db(urls, "UPDATE memberships SET role = 'owner' WHERE workspace_id = %s", ws)
            check("no CSRF token: refused", post(client, "/calls-out/campaigns", good, csrf=False).status_code == 403)

            print("\nanother workspace sees none of it")
            with TestClient(app(), follow_redirects=False) as outsider:
                sign_in(outsider, sender, "9800000082")
                got = (f"/calls-out/campaigns/{cid}" not in outsider.get("/calls-out/campaigns").text,
                       outsider.get(f"/calls-out/campaigns/{cid}").status_code,
                       upload(outsider, cid, "x.csv", listing).status_code,
                       post(outsider, f"/calls-out/campaigns/{cid}/delete", {}).status_code)
                check("its tab lists none; the campaign's page, an upload to it: 404; deleting it: refused",
                      got == (True, 404, 404, 403), got)
            with psycopg.connect(urls.dashboard) as conn:
                conn.execute("SELECT set_config('app.workspace_id', gen_random_uuid()::text, false)")
                seen = [conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("campaigns", "campaign_contacts")]
            check("campaigns, campaign_contacts: none from the database either", seen == [0, 0], seen)
            check("a started campaign's list can't be changed", (
                db(urls, "UPDATE campaigns SET status = 'running' WHERE id = %s", sales) is None
                and upload(client, sales, "x.csv", listing).status_code == 400
                and post(client, f"/calls-out/campaigns/{sales}/delete", {}).status_code == 403))
            db(urls, "UPDATE campaigns SET status = 'draft' WHERE id = %s", sales)

            print("\ndeleting")
            r = post(client, f"/calls-out/campaigns/{cid}/delete", {})
            check("deleted with its list, and logged", r.status_code == 303
                  and db(urls, "SELECT count(*) FROM campaign_contacts WHERE campaign_id = %s", cid) == [(0,)]
                  and db(urls, "SELECT count(*) FROM campaigns WHERE id = %s", cid) == [(0,)]
                  and ("campaign.deleted",) in db(urls, "SELECT action FROM activity_log WHERE workspace_id = %s", ws))
            db(urls, "DELETE FROM employees WHERE id = %s", emp)
            check("an employee deleted: the campaign stays, with no employee",
                  db(urls, "SELECT employee_id FROM campaigns WHERE id = %s", sales) == [(None,)]
                  and "No employee chosen" in client.get("/calls-out/campaigns").text)


def main() -> None:
    reading()
    columns()
    pages()
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
