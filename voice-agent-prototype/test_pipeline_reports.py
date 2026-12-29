"""Reports and each person's journey (29 Dec 2026, the Live Campaign Monitor's phase 6; dashboard/pipeline_reports.py).

Offline: the filters from a query string (defaults to the last 7 days; dates swapped, a range longer than a year cut,
anything unknown dropped); a range longer than a month is shown by week.

Against a throwaway database: calls of two runs (two AI employees), an incoming call, WhatsApps and bookings, and an
old call outside the range; the page counts calls, pick-ups, people who talked, the interested, counselling and
admissions from the records, the outcomes, the WhatsApps by what WhatsApp said (sent isn't delivered), the
unconnected calls and why, each day and each employee; each filter (a run, an employee, an outcome, a WhatsApp status,
a booking status, a date range) narrows it; the CSV and the Excel file carry the same people, numbers masked, a
formula in a name not run; a person's page shows their journey with times; another workspace sees none of it.

No network, no API key, no paid request, nobody dialled or messaged. Needs the laptop's Postgres (dev/compose.yaml).

    python test_pipeline_reports.py
"""

import csv
import io
import sys
import warnings
import zipfile
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import pipeline_reports as rep  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import settings, sign_in  # noqa: E402

failures = 0
INDIA = timezone(timedelta(hours=5, minutes=30))


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:600]}" if detail != "" and not ok else ""))


def admin(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        cur = conn.execute(sql, args)
        return cur.fetchall() if cur.description else []


def offline() -> None:
    print("offline: the filters")
    today = date(2026, 12, 29)
    f = rep.parse({}, today)
    check("by default the last 7 days", (f.start, f.end) == (date(2026, 12, 23), today) and not f.run)
    f = rep.parse({"from": "2026-12-28", "to": "2026-12-01", "outcome": "interested", "wa": "read",
                   "booking": "admission:confirmed", "run": "x' OR 1=1", "employee": "nope"}, today)
    check("dates swapped, the known filters kept, the rest dropped", (f.start, f.end) == (date(2026, 12, 1),
          date(2026, 12, 28)) and f.outcome == "interested" and f.wa == "read" and f.booking == "admission:confirmed"
          and f.run == "" and f.employee == "", f)
    f = rep.parse({"from": "2020-01-01", "to": "2026-12-29", "outcome": "nonsense", "booking": "x:y"}, today)
    check("at most a year; an unknown outcome or booking dropped", (f.end - f.start).days == rep.MAX_DAYS - 1
          and f.outcome == "" and f.booking == "")
    check("the query string carries the filters set", rep.Filters(date(2026, 12, 1), date(2026, 12, 2),
                                                                  outcome="busy").query()
          == {"from": "2026-12-01", "to": "2026-12-02", "outcome": "busy"})
    rows = {"calls": [], "people": {}, "messages": [], "bookings": []}
    data = rep.build(rows, rep.Filters(date(2026, 11, 1), date(2026, 12, 29)), INDIA)
    check("two months: by week", data["weekly"] and len(data["days"]) <= 10 and data["kpis"]["tries"] == 0)


def flow(urls) -> None:
    sender = FakeSender()
    conf = settings(urls.dashboard)
    app = create_app(conf, sender=sender, watch_whatsapp=False, watch_notices=False, watch_pipeline=False)
    now = datetime.now(INDIA)
    today = now.date()
    with TestClient(app, follow_redirects=False) as client:
        sign_in(client, sender, "9800000071")
        ws = admin(urls, "SELECT m.workspace_id FROM memberships m JOIN users u ON u.id = m.user_id"
                         " WHERE u.phone = '+919800000071'")[0][0]
        admin(urls, "UPDATE workspaces SET pipeline = true, pipeline_since = now(), timezone = 'Asia/Kolkata'"
                    " WHERE id = %s", ws)
        karthik = admin(urls, "INSERT INTO employees (workspace_id, name, status, job_type) VALUES (%s, 'Karthik',"
                              " 'live', 'education_placement') RETURNING id", ws)[0][0]
        swathi = admin(urls, "INSERT INTO employees (workspace_id, name, status, job_type) VALUES (%s, 'Swathi',"
                             " 'live', 'education_placement') RETURNING id", ws)[0][0]
        run1 = admin(urls, "INSERT INTO pipeline_runs (workspace_id, sheet, people, employee_id, started_at) VALUES"
                           " (%s, 'students', 5, %s, now() - interval '2 days') RETURNING id", ws, karthik)[0][0]
        run2 = admin(urls, "INSERT INTO pipeline_runs (workspace_id, sheet, people, employee_id, started_at) VALUES"
                           " (%s, 'colleges', 1, %s, now() - interval '1 hour') RETURNING id", ws, swathi)[0][0]

        def person(n, name, kind="student", college=""):
            return admin(urls, "INSERT INTO pipeline_people (workspace_id, phone, name, kind, segment, college, source)"
                               " VALUES (%s, %s, %s, %s, 'new', %s, 'team') RETURNING id",
                         ws, f"+9198000007{n:02d}", name, kind, college)[0][0]
        anu, bala, chitra, dev, esha = (person(1, "Anu"), person(2, "=HYPERLINK(\"x\")"), person(3, "Chitra"),
                                        person(4, "Dev"), person(5, "Esha"))
        rao = person(6, "Dr. Rao", "hod", "SVEC")
        old = person(7, "Old")

        def outcome(pid, run, status, out, hours_ago, secs=None, cause="", direction="outbound"):
            admin(urls, "INSERT INTO pipeline_call_outcomes (workspace_id, person_id, run_id, direction, status, outcome,"
                        " auto_outcome, started_at, duration_s, hangup_cause) VALUES (%s, %s, %s, %s, %s, %s, %s,"
                        " now() - %s * interval '1 hour', %s, %s)", ws, pid, run, direction, status, out, out,
                  hours_ago, secs, cause)
        outcome(anu, run1, "no_answer", "no_answer", 30, cause="NO_ANSWER")
        outcome(anu, run1, "talked", "interested", 20, 125)
        outcome(bala, run1, "talked", "not_interested", 20, 45)
        outcome(chitra, run1, "busy", "busy", 20, cause="USER_BUSY")
        outcome(dev, run1, "invalid", "invalid_number", 20, cause="UNALLOCATED_NUMBER")
        outcome(esha, run1, "talked", "interested", 2, 95)
        outcome(rao, run2, "talked", "interested", 0.5, 200)
        outcome(old, run1, "talked", "interested", 24 * 20, 60)  # weeks ago: outside the range
        # a call Esha made to us, answered by Swathi
        call = admin(urls, "INSERT INTO calls (workspace_id, provider, provider_call_id, direction, from_number,"
                           " to_number, started_at, ended_at, duration_s, employee_id) VALUES (%s, 'vobiz', 'in-1',"
                           " 'inbound', '+919800000705', '+918000000000', now() - interval '1 hour',"
                           " now() - interval '58 minutes', 120, %s) RETURNING id", ws, swathi)[0][0]
        admin(urls, "INSERT INTO pipeline_call_outcomes (workspace_id, person_id, call_id, direction, status, outcome,"
                    " auto_outcome, started_at, duration_s) VALUES (%s, %s, %s, 'inbound', 'talked',"
                    " 'needs_counselling', 'needs_counselling', now() - interval '1 hour', 120)", ws, esha, call)

        num = admin(urls, "INSERT INTO whatsapp_numbers (workspace_id, phone_number_id, waba_id, token, connected_via)"
                          " VALUES (%s, '1234567', '7654321', '\\x00', 'admin') RETURNING id", ws)[0][0]

        def msg(pid_phone, status, hours_ago, template="placement_course_list", error=""):
            chat = admin(urls, "INSERT INTO whatsapp_chats (workspace_id, number_id, user_id, phone) VALUES"
                               " (%s, %s, %s, %s) ON CONFLICT DO NOTHING RETURNING id", ws, num, pid_phone[1:], pid_phone)
            chat = chat[0][0] if chat else admin(urls, "SELECT id FROM whatsapp_chats WHERE phone = %s", pid_phone)[0][0]
            admin(urls, "INSERT INTO whatsapp_messages (workspace_id, chat_id, wamid, direction, author, kind, body,"
                        " status, error, template, at) VALUES (%s, %s, gen_random_uuid()::text, 'out', 'ai', 'template',"
                        " 'x', %s, %s, %s, now() - %s * interval '1 hour')", ws, chat, status, error, template, hours_ago)
        msg("+919800000701", "delivered", 19, "placement_student_brochure")
        msg("+919800000701", "read", 18, "placement_resume_request")
        msg("+919800000705", "sent", 1.5)
        msg("+919800000706", "failed", 0.4, "placement_college_brochure", "131049: Meta's limit on marketing messages")

        def booking(pid, track, status, hours_ago=1, at=None):
            admin(urls, "INSERT INTO pipeline_bookings (workspace_id, person_id, track, status, at, created_at,"
                        " updated_at) VALUES (%s, %s, %s, %s, %s, now() - %s * interval '1 hour',"
                        " now() - %s * interval '1 hour')", ws, pid, track, status, at, hours_ago, hours_ago / 2)
        booking(anu, "counselling", "completed", 10)
        booking(anu, "admission", "confirmed", 4)
        booking(esha, "counselling", "requested", 0.5)
        booking(rao, "meeting", "booked", 0.3, now + timedelta(days=2))

        print("\nthe page")
        page = client.get("/pipeline/reports").text

        def kpi(label):
            part = page.split(f'<span class="plx-kpi-label">{label}</span>', 1)[1] if label in page else ""
            return part.split('<span class="plx-kpi-value">', 1)[1].split("<", 1)[0] if part else ""
        got = {k: kpi(k) for k in ("Calls", "Talked", "Interested", "Counselling or meeting", "Admissions")}
        check("calls, people who talked, interested, booked, admitted: from the records, the old call left out",
              got == {"Calls": "8", "Talked": "4", "Interested": "3", "Counselling or meeting": "2", "Admissions": "1"},
              got)
        check("  picked up: 5 of 8", "62% picked up" in page, page[:0])
        check("  the Reports tab is on", 'href="/pipeline/reports"' in page and "Reports" in page)
        wa = page.split('id="rep-wa-heading"', 1)[1].split("</section>", 1)[0]
        tiles = {n: wa.split(f"<span>{n}</span>", 1)[0].rsplit("<strong>", 1)[-1].split("<", 1)[0]
                 for n in ("Sent", "Delivered", "Read", "Not delivered yet", "Failed")}
        check("WhatsApp: delivered counts read ones, sent isn't delivered, the failure's reason",
              tiles == {"Sent": "4", "Delivered": "2", "Read": "1", "Not delivered yet": "1", "Failed": "1"}
              and "131049" in wa and "Student brochure" in wa, tiles)
        fail = page.split('id="rep-fail-heading"', 1)[1].split("</section>", 1)[0]
        check("calls that didn't connect: no answer, busy, invalid, with the network's words",
              "3 of 8 calls" in fail and "No answer" in fail and "Busy" in fail and "Invalid number" in fail
              and "User busy" in fail and "Unallocated number" in fail, fail[:1500])
        emp = page.split('id="rep-emp-heading"', 1)[1].split("</section>", 1)[0]
        check("each employee: Karthik's run calls, Swathi's run and the call she answered", "Karthik" in emp
              and "Swathi" in emp and emp.index("Karthik") < emp.index("Swathi"), emp[:1500])
        people = page.split('id="rep-people-heading"', 1)[1].split("</section>", 1)[0]
        check("each person: six, the latest outcome, masked numbers, the old one left out",
              people.count("/pipeline/people/") == 6 and "Old" not in people and "+919800000701" not in people
              and "Needs counselling" in people and "Admission: Admission confirmed" in people, people[:2000])
        check("  a name that looks like a formula is shown as text", "=HYPERLINK" in people)

        print("\nthe filters")

        def count(**q):
            t = client.get("/pipeline/reports", params=q).text
            part = t.split('<span class="plx-kpi-label">Calls</span>', 1)[1]
            return int(part.split('<span class="plx-kpi-value">', 1)[1].split("<", 1)[0])
        check("a run: the colleges run's one call", count(run=str(run2)) == 1)
        check("an employee: Swathi's run and the call she answered", count(employee=str(swathi)) == 2)
        check("an outcome: interested calls only", count(outcome="interested") == 3)
        check("WhatsApp read: Anu's calls", count(wa="read") == 2)
        check("WhatsApp none: Bala, Chitra, Dev", count(wa="none") == 3)
        check("a booking status: the meeting booked (Dr. Rao)", count(booking="meeting:booked") == 1)
        check("no booking: Bala, Chitra, Dev", count(booking="none") == 3)
        old_day = (now - timedelta(days=20)).date().isoformat()
        check("a date range: the old call only", count(**{"from": old_day, "to": old_day}) == 1)

        print("\nthe downloads")
        r = client.get("/pipeline/reports.csv", params={"outcome": "interested"})
        rows = list(csv.reader(io.StringIO(r.text)))
        check("CSV: the people of the filtered report, numbers masked", r.status_code == 200
              and rows[0][:2] == ["Name", "Phone"] and len(rows) == 4 and all("•" in x[1] for x in rows[1:])
              and "attachment" in r.headers.get("content-disposition", ""), rows)
        r = client.get("/pipeline/reports.csv")
        check("  a formula is written as text", "'=HYPERLINK" in r.text, r.text[:300])
        r = client.get("/pipeline/reports.xlsx")
        z = zipfile.ZipFile(io.BytesIO(r.content))
        names = z.namelist()
        s1, s2 = z.read("xl/worksheets/sheet1.xml").decode(), z.read("xl/worksheets/sheet2.xml").decode()
        wb = z.read("xl/workbook.xml").decode()
        check("Excel: contacts, calls, by day; masked; no formulas", r.status_code == 200
              and "xl/worksheets/sheet3.xml" in names and 'name="Contacts"' in wb and 'name="By day"' in wb
              and "Chitra" in s1 and "+919800000703" not in s1 + s2 and "<f>" not in s1 + s2
              and s2.count("<row ") == 9, (names, s2.count("<row ")))
        check("  an unknown download: not found", client.get("/pipeline/reports.pdf").status_code == 404)

        print("\nthe journey")
        page = client.get(f"/pipeline/people/{anu}").text
        part = page.split('id="journey"', 1)[1].split("</section>", 1)[0] if 'id="journey"' in page else ""
        check("Anu: added, first AI call, talked, interested, WhatsApp sent and read, counselling, admission",
              "10 of 10 steps" in part and "First AI call" in part and "2:05 · Interested" in part
              and "Resume request" in part and "Admission confirmed" in part and "Not yet" not in part, part[:2500])
        page = client.get(f"/pipeline/people/{rao}").text
        part = page.split('id="journey"', 1)[1].split("</section>", 1)[0] if 'id="journey"' in page else ""
        check("Dr. Rao (HOD): a meeting booked, not completed yet; no admission step", "Meeting booked" in part
              and "Meeting completed" in part and "Not yet" in part and "Admission" not in part
              and "College brochure" not in part, part[:2500])
        page = client.get(f"/pipeline/people/{chitra}").text
        part = page.split('id="journey"', 1)[1].split("</section>", 1)[0] if 'id="journey"' in page else ""
        check("Chitra: tried, never talked", "2 of 10 steps" in part, part[:1500])
        farah = person(8, "Farah")
        early = admin(urls, "INSERT INTO calls (workspace_id, provider, provider_call_id, direction, from_number,"
                            " to_number, started_at, ended_at, duration_s) VALUES (%s, 'vobiz', 'in-old', 'inbound',"
                            " '+919800000708', '+918000000000', now() - interval '3 days', now() - interval '3 days',"
                            " 70) RETURNING id", ws)[0][0]
        admin(urls, "INSERT INTO pipeline_events (workspace_id, person_id, kind, summary, call_id) VALUES"
                    " (%s, %s, 'call', 'Incoming call', %s)", ws, farah, early)
        page = client.get(f"/pipeline/people/{farah}").text
        part = page.split('id="journey"', 1)[1].split("</section>", 1)[0] if 'id="journey"' in page else ""
        check("Farah: a call from before outcomes were kept still counts as talked", "2 of 10 steps" in part
              and "1:10" in part, part[:1500])
        admin(urls, "UPDATE pipeline_people SET source = 'call' WHERE id = %s", farah)
        page = client.get(f"/pipeline/people/{farah}").text
        part = page.split('id="journey"', 1)[1].split("</section>", 1)[0] if 'id="journey"' in page else ""
        then = datetime.now(ZoneInfo("Asia/Kolkata")) - timedelta(days=3)
        first = part.split("Called us first", 1)[1][:300] if "Called us first" in part else ""
        check("  sorted after her call: 'Called us first' is the call's day, not the day she was sorted",
              f"{then:%-d %b}," in first, first)

    print("\nanother workspace")
    sender2 = FakeSender()
    app2 = create_app(conf, sender=sender2, watch_whatsapp=False, watch_notices=False, watch_pipeline=False)
    with TestClient(app2, follow_redirects=False) as other:
        sign_in(other, sender2, "9800000072")
        ws2 = admin(urls, "SELECT m.workspace_id FROM memberships m JOIN users u ON u.id = m.user_id"
                          " WHERE u.phone = '+919800000072'")[0][0]
        admin(urls, "UPDATE workspaces SET pipeline = true, pipeline_since = now() WHERE id = %s", ws2)
        t = other.get("/pipeline/reports").text
        check("sees none of it", "Chitra" not in t and "Karthik" not in t and ">0<" in t, t[:0])
        r = other.get("/pipeline/reports.csv", params={"run": str(run1)})
        check("  nor in a download, even naming the other's run", r.text.count("\n") == 1, r.text[:200])
        check("  nor another's person page", other.get(f"/pipeline/people/{anu}").status_code == 303)


def main() -> int:
    offline()
    with throwaway_database() as urls:
        flow(urls)
    print(f"\n{'all passed' if not failures else f'{failures} FAILED'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
