"""The Pipeline's lists from Excel (P4, 28 Dec 2026; dashboard/pipeline_upload.py).

Offline: the Students and Colleges sheets to download (a real .xlsx: headings, an example row that is ignored, every
cell text), reading them back (other headings people use, numbers written every way, the example row, rows without a
name or a mobile number, a number twice, a college contact's role), and the files refused whole (the wrong sheet in a
box, a heading missing, too many rows).

Then against a throwaway database: the sheet downloads; an upload adds people waiting to be called and says which
rows weren't added and why (already on the list, asked not to be called); nothing is called until Start calling,
which opens the first call of the test numbers only (the rest keep waiting during the pilot); a college contact's
role is kept and shown; the ones not called can be taken off again; another workspace sees none of it. P5: the
first-call scripts on Train the AI (saved, reset), and a placement officer's first call carrying the role and the
business's college script to the agent.

No network, no API key, no paid request, nobody dialled. Needs the laptop's Postgres (dev/compose.yaml).

    python test_pipeline_upload.py
"""

import asyncio
import io
import sys
import warnings
import zipfile
from datetime import datetime, timedelta, timezone

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import campaigns, pipeline, pipeline_calls as pc, pipeline_upload as pu  # noqa: E402
from dashboard.db import Database  # noqa: E402
from test_pipeline_calls import weekday_at  # noqa: E402
from voice_agent import outbound  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import post, settings, sign_in  # noqa: E402

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:400]}" if detail != "" and not ok else ""))


def xlsx(which: str, rows: list[list[str]]) -> bytes:
    """The downloaded sheet with these rows typed under the example row (as the team fills it)."""
    _, data = pu.sheet_file(which)
    head = [(c.header + (" *" if c.required else ""), 1) for c in pu.SHEETS[which]]
    example = [(c.example, 2) for c in pu.SHEETS[which]]
    out = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(data)) as src, zipfile.ZipFile(out, "w") as dst:
        for info in src.infolist():
            text = src.read(info.filename)
            if info.filename == "xl/worksheets/sheet1.xml":
                text = pu._sheet_xml([head, example] + [[(cell, 0) for cell in row] for row in rows],
                                     [20] * len(head), True).encode()
            dst.writestr(info.filename, text)
    return out.getvalue()


def refused(which: str, name: str, data: bytes) -> str:
    try:
        pu.read_sheet(which, name, data)
    except pipeline.Refused as exc:
        return str(exc)
    return ""


def offline() -> None:
    print("the sheets to download")
    for which in ("students", "colleges"):
        name, data = pu.sheet_file(which)
        header, rows = campaigns.read_table(name, data)
        check(f"the {which} sheet: an .xlsx with its headings (* must be filled) and one example row",
              name == f"{pu.SHEET_TITLES[which]} sheet.xlsx" and header == [c.header + (" *" if c.required else "")
                                                                          for c in pu.SHEETS[which]]
              and len(rows) == 1 and rows[0][0].startswith("Example"), (header, rows))
        check("  read back as it is: nothing in it, nothing wrong", pu.read_sheet(which, name, data) == ([], []))
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            check("  a How to fill sheet; every cell text (a phone number keeps its digits)",
                  "How to fill" in zf.read("xl/workbook.xml").decode()
                  and 'numFmtId="49"' in zf.read("xl/styles.xml").decode())
    check("the students' columns as agreed", [c.header for c in pu.STUDENT_COLUMNS] == [
        "Name", "Phone", "College", "Branch", "Year of passing", "Course interested", "City", "Email", "Notes"])
    check("the colleges' columns as agreed", [c.header for c in pu.COLLEGE_COLUMNS] == [
        "Name", "Phone", "Role", "College", "Department", "City", "Email", "Number of students", "Notes"]
        and [c.header for c in pu.COLLEGE_COLUMNS if c.required] == ["Name", "Phone", "Role", "College"])

    print("\nreading a filled sheet")
    people, skipped = pu.read_sheet("students", "s.xlsx", xlsx("students", [
        ["Sita Devi", "98765 00001", "ABC College", "CSE", "2026", "Python and Data Analytics", "Ongole", "", ""],
        ["", "9876500002"],
        ["Bad number", "12345"],
        ["Ravi", "+91 98765-00001"],
        ["Example: another", "9876500009"],
        ["Ravi", "98765 43210"],
        ["Mani", "919876500003"]]))
    check("the people: names, numbers as +91, details kept; the example row ignored",
          [(p["name"], p["phone"], p["row"]) for p in people] == [("Sita Devi", "+919876500001", 3),
                                                                  ("Mani", "+919876500003", 9)]
          and people[0]["interest"] == "Python and Data Analytics" and people[0]["city"] == "Ongole", people)
    check("  the rest, each with its row and why", skipped == [(4, "No name"), (5, "Not a 10-digit mobile number"),
                                                               (6, "This number is in the file twice"),
        (8, "That's the example number from the sheet: put the person's own number")], skipped)
    people, skipped = pu.read_sheet("students", "s.csv", b"Student Name,Mobile Number,Course\nKiran,9876500004,Java\n")
    check("a CSV with other headings people use", [(p["name"], p["phone"], p.get("interest")) for p in people]
          == [("Kiran", "+919876500004", "Java")] and not skipped, people)
    people, skipped = pu.read_sheet("colleges", "c.xlsx", xlsx("colleges", [
        ["Dr. K. Rao", "9876500011", "Head of Department", "ABC College", "Mechanical", "Ongole", "", "120"],
        ["Mr. Prasad", "9876500012", "T.P.O", "ABC College"],
        ["Mrs. Lakshmi", "9876500013", "Principal", "XYZ College"],
        ["Mr. Teja", "9876500014", "Lecturer", "ABC College"],
        ["Mr. Ravi", "9876500015", "HOD", ""]]))
    check("college contacts: their role read however it's written", [(p["name"], p["role"]) for p in people] == [
        ("Dr. K. Rao", "hod"), ("Mr. Prasad", "placement_officer"), ("Mrs. Lakshmi", "principal")]
          and people[0]["students_count"] == "120", people)
    check("  a role we don't know, a missing college: not added, saying why", skipped == [
        (6, "Role must be HOD, Placement officer or Principal"), (7, "No college")], skipped)

    print("\nfiles refused whole")
    check("the Colleges sheet in the Students box", "Upload it in the Colleges box" in refused(
          "students", "c.xlsx", xlsx("colleges", [["A", "9876500011", "HOD", "C"]])))
    check("the Students sheet in the Colleges box", "Upload it in the Students box" in refused(
          "colleges", "s.xlsx", xlsx("students", [["A", "9876500011"]])))
    check("no Phone column", "no Phone column" in refused("students", "x.csv", b"Name,City\nA,B\n"))
    # 29 Dec 2026: a phone number typed over the Name heading in A1
    typed_over = refused("students", "x.csv", "+91 84389 07419,Phone,Course\nAnu,9876500004,Java\n".encode())
    check("a heading typed over: says which cell and what to type back",
          "A1 has “+91 84389 07419” where “Name” should be" in typed_over
          and "Type “Name” back in A1" in typed_over, typed_over)
    no_headings = refused("students", "x.csv", b"Anu,9876500004,Java\nRavi,9876500005,CAD\n")
    check("  no heading row at all: the plain message, not 'A1 has Anu'",
          "no Name or Phone column" in no_headings and "A1 has" not in no_headings, no_headings)
    check("over 500 rows", "more than 500 rows" in refused(
          "students", "x.csv", b"Name,Phone\n" + b"".join(b"A,98765%05d\n" % n for n in range(501))))
    check("not a sheet", "Upload a .csv or .xlsx" in refused("students", "x.pdf", b"%PDF-1.4"))


def admin(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        cur = conn.execute(sql, args)
        return cur.fetchall() if cur.description else []


def run(urls, step):
    async def go():
        database = Database(urls.dashboard)
        await database.open()
        try:
            return await step(database)
        finally:
            await database.close()
    return asyncio.run(go())


def upload(client, which: str, name: str, data: bytes):
    return client.post("/pipeline/upload", data={"csrf": client.cookies.get("cv_csrf"), "which": which},
                       files={"file": (name, data, "application/octet-stream")})


def flow(urls) -> None:
    sender = FakeSender()
    app = create_app(settings(urls.dashboard), sender=sender, watch_whatsapp=False, watch_notices=False,
                     watch_pipeline=False)
    with TestClient(app, follow_redirects=False) as client:
        sign_in(client, sender, "9800000094")
        ws = admin(urls, "SELECT m.workspace_id FROM memberships m JOIN users u ON u.id = m.user_id"
                         " WHERE u.phone = '+919800000094'")[0][0]
        pilot = ["+919800000601", "+919800000602", "+919800000603", "+919800000604"]
        admin(urls, "UPDATE workspaces SET name = 'Example Placements', pipeline = true, pipeline_since = now(),"
                    " pilot_numbers = %s WHERE id = %s", pilot, ws)
        admin(urls, "INSERT INTO pipeline_people (workspace_id, phone, name, kind) VALUES (%s, '+919800000609', 'Old',"
                    " 'hod')", ws)
        admin(urls, "INSERT INTO do_not_call (workspace_id, number, source) VALUES (%s, '+919800000608', 'caller')", ws)

        print("\nthe People page")
        r = client.get("/pipeline/sheets/students.xlsx")
        check("the Students sheet downloads", r.status_code == 200 and r.content[:2] == b"PK"
              and "Students%20sheet.xlsx" in r.headers["content-disposition"], r.status_code)
        check("  an unknown sheet: back to People", client.get("/pipeline/sheets/other.xlsx").status_code == 303)
        text = client.get("/pipeline/people").text
        check("the page: Lists from Excel, both sheets, nobody waiting", "Lists from Excel" in text
              and "/pipeline/sheets/colleges.xlsx" in text and text.count("Nobody waiting to be called") == 2)

        r = upload(client, "students", "batch1.xlsx", xlsx("students", [
            ["Sita", "9800000601", "ABC College", "ECE", "2026", "PCB Design", "Ongole"],
            ["Ravi", "9800000602"],
            ["Not a tester", "9800000699"],
            ["Old one", "9800000609"],
            ["Said no", "9800000608"],
            ["", "9800000607"]]))
        check("an upload: 3 added, the rest said with why", r.status_code == 200 and "3 of 6 rows added" in r.text
              and "Row 6: Old one: On your list as a college contact" in r.text and "Row 7: Said no: Asked not to be called"
              in r.text and "Row 8: No name" in r.text, r.text[r.text.find("Lists from"):][:1500])
        rows = admin(urls, "SELECT phone, source, ready_to_call, interest, fields->>'city' FROM pipeline_people"
                           " WHERE workspace_id = %s AND source = 'upload' ORDER BY phone", ws)
        check("  they wait, from the upload, with their details", rows == [
            ("+919800000601", "upload", True, "PCB Design", "Ongole"), ("+919800000602", "upload", True, "", None),
            ("+919800000699", "upload", True, "", None)], rows)
        check("  nothing called: no to-do opened", admin(urls, "SELECT count(*) FROM pipeline_tasks WHERE workspace_id"
                                                         " = %s", ws)[0][0] == 0)
        check("  recorded", admin(urls, "SELECT sheet, rows, added, jsonb_array_length(skipped) FROM pipeline_uploads")
              == [("students", 6, 3, 3)])
        text = client.get("/pipeline/people").text
        check("the page: 3 wait, 2 are test numbers, Start calling 2, the estimate", "<strong>3</strong> people wait"
              in text and "2 are test numbers" in text and "Start calling 2" in text and "Waiting for Start calling"
              in text and "About ₹" in text, text[text.find("Lists from"):][:2500])
        r = upload(client, "students", "c.xlsx", xlsx("colleges", [["A", "9800000603", "HOD", "C"]]))
        check("the wrong sheet: refused, saying where it goes", r.status_code == 400
              and "Upload it in the Colleges box" in r.text)

        print("\nStart calling")
        r = post(client, "/pipeline/start-calling", {"which": "students"})
        check("Start calling: the 2 test numbers' first calls, 1 left waiting", r.status_code == 303
              and "done=started&n=2&left=1" in r.headers["location"], r.headers.get("location"))
        got = admin(urls, "SELECT p.phone, t.kind, t.owner, t.status, t.title, p.ready_to_call FROM pipeline_tasks t"
                          " JOIN pipeline_people p ON p.id = t.person_id WHERE t.workspace_id = %s ORDER BY p.phone", ws)
        check("  a First call to-do for the AI each; no longer waiting", got == [
            ("+919800000601", "first_call", "ai", "open", "First call: introduce the training and placement", False),
            ("+919800000602", "first_call", "ai", "open", "First call: introduce the training and placement", False)],
              got)
        text = client.get("/pipeline/people?done=calling&n=2&left=1").text
        check("  the page says so; the one not a test number still waits", "Calling started for 2 people" in text
              and "1 still wait" in text and "<strong>1</strong> person waits" in text and "none of them is" not in text)
        students = text.split('id="list-students"', 1)[1].split('id="list-colleges"', 1)[0]
        check("  a button still: Start calling 1, adding it to the test numbers (29 Dec 2026)",
              "it isn&#39;t one yet" in students or "it isn't one yet" in students, students[:0])
        check("  ", "Start calling 1 (adds it to the test numbers)" in students and 'name="add_tests" value="1"'
              in students, students[students.find("plx-list-ready"):][:1500])
        r = post(client, "/pipeline/start-calling", {"which": "students"})
        check("  without adding: nobody to call now, saying why", r.status_code == 400
              and "Nobody on this list can be called" in r.text)
        r = post(client, "/pipeline/start-calling", {"which": "students", "add_tests": "1"})
        check("  with adding: called, nobody left", r.status_code == 303
              and "done=started&n=1&left=0" in r.headers["location"], r.headers.get("location"))
        pilot, = admin(urls, "SELECT pilot_numbers FROM workspaces WHERE id = %s", ws)[0]
        got = admin(urls, "SELECT t.kind, t.status FROM pipeline_tasks t JOIN pipeline_people p ON p.id = t.person_id"
                          " WHERE p.phone = '+919800000699'")
        check("  it is a test number now, with its First call", "+919800000699" in pilot
              and got == [("first_call", "open")], (pilot, got))
        check("  logged", admin(urls, "SELECT count(*) FROM activity_log WHERE action ="
                                      " 'pipeline.pilot_numbers' AND after LIKE %s", "%1 added from the Students list%")[0][0] == 1)

        print("\ncalls held by our Vobiz wallet (29 Dec 2026)")
        app.state.templates.env.globals["calls_held"] = lambda: True
        text = client.get("/pipeline/people?done=calling&n=1&left=0").text
        check("the People page: Calls are on hold, nothing lost", "Calls are on hold." in text
              and "They are on hold for now" in text and "within 5 minutes of a top-up" in text, text[:0])
        text = client.get("/pipeline").text
        check("  Overview: the note on Up next for the AI", "Calls are on hold." in text, text[:0])
        app.state.templates.env.globals["calls_held"] = lambda: False
        text = client.get("/pipeline").text
        check("  dialling: no note", "Calls are on hold." not in text, text[:0])

        print("\nsomeone already called, uploaded again (29 Dec 2026: the user, testing)")
        admin(urls, "UPDATE pipeline_tasks SET status = 'done' WHERE workspace_id = %s", ws)
        r = upload(client, "students", "again.csv", b"Name,Phone\nSita again,9800000601\n")
        check("added again: waits to be called, the page says so", "1 of 1 row added" in r.text
              and "1 was already on your list and will be called again" in r.text, r.text[r.text.find("plx-report"):][:600])
        name, ready = admin(urls, "SELECT name, ready_to_call FROM pipeline_people WHERE phone = '+919800000601'")[0]
        check("  the same person, details kept, waiting", (name, ready) == ("Sita", True), (name, ready))
        r = post(client, "/pipeline/start-calling", {"which": "students"})
        got = admin(urls, "SELECT count(*) FROM pipeline_tasks t JOIN pipeline_people p ON p.id = t.person_id"
                          " WHERE p.phone = '+919800000601' AND t.kind = 'first_call' AND t.status = 'open'")[0][0]
        check("  Start calling: a new call for them", "n=1" in r.headers.get("location", "") and got == 1,
              (r.headers.get("location"), got))

        print("\nthe colleges")
        r = upload(client, "colleges", "colleges.csv",
                   b"Name,Phone,Role,College,Department,Number of students\n"
                   b"Mr. Prasad,9800000603,Placement Officer,ABC College,,300\n"
                   b"Dr. Rao,9800000604,HOD,ABC College,Mechanical,60\n")
        check("a Colleges sheet as CSV: both added", "2 of 2 rows added" in r.text, r.text[:0])
        r = post(client, "/pipeline/start-calling", {"which": "colleges"})
        got = dict(admin(urls, "SELECT p.phone, t.title FROM pipeline_tasks t JOIN pipeline_people p ON p.id ="
                               " t.person_id WHERE p.kind = 'hod' AND t.workspace_id = %s", ws))
        check("  their first calls, by role", got == {
            "+919800000603": "First call: introduce the campus training and placements",
            "+919800000604": "First call: introduce the campus training"}, got)
        pid, = admin(urls, "SELECT id FROM pipeline_people WHERE phone = '+919800000603'")[0]
        text = client.get(f"/pipeline/people/{pid}").text
        check("  the person page: role, college, students, from an uploaded sheet", "<dt>Role</dt><dd>Placement officer"
              in text and "ABC College" in text and "<dd>300</dd>" in text and "An uploaded sheet" in text, text[:0])
        rao, = admin(urls, "SELECT branch FROM pipeline_people WHERE phone = '+919800000604'")[0]
        check("  the department kept as the HOD's department", rao == "Mechanical")
        text = client.get("/pipeline/people?kind=hod").text
        check("  the People list: Placement officer and HOD", "Placement officer</td>" in text and ">HOD</td>" in text)

        print("\nP5: the first-call scripts")
        emp = admin(urls, "INSERT INTO employees (workspace_id, name, status) VALUES (%s, 'Karthik', 'live') RETURNING id",
                    ws)[0][0]
        admin(urls, "INSERT INTO phone_numbers (workspace_id, e164, employee_id) VALUES (%s, '+918000000001', %s)", ws, emp)
        text = client.get("/pipeline/train").text
        check("Train the AI: both scripts, Callvilo's wording in each", "First-call scripts" in text
              and text.count("Callvilo&#39;s wording</span>") == 2 and "A placement officer: offer placement training"
              in text, text[:0])
        mine = "1. Ask which branches they head.\n2. Offer a free demo class for their students."
        r = post(client, "/pipeline/train/call-script", {"kind": "college", "script": mine})
        check("the colleges' script changed: saved, no publish needed", r.status_code == 303
              and "done=script_saved" in r.headers["location"] and admin(
                  urls, "SELECT pipeline_scripts->>'college' FROM workspaces WHERE id = %s", ws)[0][0] == mine,
              r.headers.get("location"))
        check("  the same again: nothing changed", "done=same" in post(
              client, "/pipeline/train/call-script", {"kind": "college", "script": mine}).headers["location"])
        check("  too long: refused, the text kept", post(client, "/pipeline/train/call-script",
              {"kind": "student", "script": "x" * 3100}).status_code == 400)

        async def calls(d):
            return await pc.calls_once(d, weekday_at(datetime.now(timezone.utc) + timedelta(days=1), 11))
        queued = run(urls, calls)
        oid = (admin(urls, "SELECT id FROM outbound_calls WHERE to_number = '+919800000603'") or [[queued]])[0][0]
        admin(urls, "UPDATE outbound_calls SET status = 'calling' WHERE id = %s", oid)
        got = asyncio.run(outbound.answered(urls.agent, str(oid), "CALL-P5"))
        note = outbound.note(got, "Example Placements")
        text, _ = outbound.opening(got, "Karthik", "Example Placements", "en")
        check("the placement officer's first call: the role reaches the agent; its opening and note fit it; the "
              "business's college script", got.person.get("role") == "placement_officer"
              and "placement training for your college's students" in text
              and "the placement officer of a college" in note and "Offer a free demo class" in note
              and "Students: 300" in note, (got.person, note))
        r = post(client, "/pipeline/train/call-script", {"kind": "college", "reset": "1", "script": mine})
        check("  Use Callvilo's wording: back to it", "done=script_reset" in r.headers["location"] and admin(
              urls, "SELECT pipeline_scripts FROM workspaces WHERE id = %s", ws)[0][0] == {})

        print("\nthe wrong file")
        # an example number already on a list (uploaded before 29 Dec 2026) is never put on the test numbers
        admin(urls, "INSERT INTO pipeline_people (workspace_id, kind, name, phone, source, ready_to_call)"
                    " VALUES (%s, 'student', 'Ravi', '+919876543210', 'upload', true)", ws)
        r = post(client, "/pipeline/start-calling", {"which": "students", "add_tests": "1"})
        check("the example number waiting: never called, saying what to do", r.status_code == 400
              and "example number" in r.text and "+919876543210" not in admin(
                  urls, "SELECT pilot_numbers FROM workspaces WHERE id = %s", ws)[0][0], r.text[:0])
        upload(client, "students", "wrong.csv", b"Name,Phone\nWrong One,9800000698\n")
        r = post(client, "/pipeline/upload/clear", {"which": "students"})
        check("taken off: only the ones not called", r.status_code == 303 and "n=2" in r.headers["location"]
              and admin(urls, "SELECT count(*) FROM pipeline_people WHERE workspace_id = %s AND source = 'upload'",
                        ws)[0][0] == 5, r.headers.get("location"))

        print("\nanother workspace")
        with psycopg.connect(urls.dashboard, autocommit=False) as conn:
            conn.execute("SELECT set_config('app.workspace_id', %s, true)", ("00000000-0000-0000-0000-00000000abcd",))
            seen = conn.execute("SELECT (SELECT count(*) FROM pipeline_uploads), (SELECT count(*) FROM"
                                " pipeline_people)").fetchone()
        check("sees no uploads and no people", seen == (0, 0), seen)


def main() -> int:
    offline()
    with throwaway_database() as urls:
        flow(urls)
    print(f"\n{'all passed' if not failures else f'{failures} FAILED'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
