"""Bookings and admissions (29 Dec 2026, the Live Campaign Monitor's phase 4; dashboard/pipeline_bookings.py).

Offline: which tracks fit whom (counselling anyone, meetings HODs, admissions students), the statuses' names.

Against a throwaway database: people who look ready after a call are suggested but not counted; the team adds
counselling (requested), can't add a second open one, confirms it (a time needed, not in the past) with how and
with whom, and the timeline, the activity log and the page's figures follow; completed, a new one can be added; a
meeting is refused for a student and an admission for an HOD; an HOD's meeting booked with a time sets their meeting
(and the reminder's clock), cancelled clears it; Set meeting writes the booked meeting; an admission moves through
its steps and, confirmed with a batch, marks them enrolled (one admission a person); Mark enrolled writes the
confirmed admission; the Live page counts the bookings of a run's people; a viewer can't change any.

No network, no API key, no paid request, nobody called. Needs the laptop's Postgres (dev/compose.yaml).

    python test_pipeline_bookings.py
"""

import sys
import warnings
from datetime import date, datetime, timedelta, timezone

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import pipeline, pipeline_bookings as pb  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import post, settings, sign_in  # noqa: E402
from test_pipeline_people import call, sort  # noqa: E402

failures = 0
INDIA = pipeline.INDIA


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:400]}" if detail != "" and not ok else ""))


def admin(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        cur = conn.execute(sql, args)
        return cur.fetchall() if cur.description else []


def upload(client, which: str, name: str, data: bytes):
    return client.post("/pipeline/upload", data={"csrf": client.cookies.get("cv_csrf"), "which": which},
                       files={"file": (name, data, "application/octet-stream")})


def local(days: int, hour: int = 11) -> str:
    at = datetime.now(INDIA) + timedelta(days=days)
    return at.replace(hour=hour, minute=0, second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M")


def offline() -> None:
    print("offline: who can have what")
    check("counselling: a student or an HOD", pb.fits("counselling", "student") and pb.fits("counselling", "hod"))
    check("meetings: HODs only", pb.fits("meeting", "hod") and not pb.fits("meeting", "student"))
    check("admissions: students only", pb.fits("admission", "student") and not pb.fits("admission", "hod"))
    check("an HOD's forms: counselling and a meeting", [c["track"] for c in pb.choices("hod")] == ["counselling", "meeting"])
    check("the spec's statuses", [v[0] for v in pb.STATUSES["counselling"].values()] == [
          "Requested", "Pending confirmation", "Confirmed", "Rescheduled", "Completed", "No-show", "Cancelled"]
          and pb.label("admission", "documents") == "Documents pending" and pb.label("meeting", "follow_up")
          == "Follow-up required")


def flow(urls) -> None:
    sender = FakeSender()
    conf = settings(urls.dashboard)
    app = create_app(conf, sender=sender, watch_whatsapp=False, watch_notices=False, watch_pipeline=False)
    with TestClient(app, follow_redirects=False) as client:
        sign_in(client, sender, "9800000095")
        ws, owner = admin(urls, "SELECT m.workspace_id, u.id FROM memberships m JOIN users u ON u.id = m.user_id"
                                " WHERE u.phone = '+919800000095'")[0]
        pilot = [f"+9198000007{n:02d}" for n in range(1, 9)]
        admin(urls, "UPDATE workspaces SET name = 'Example Placements', pipeline = true, pipeline_since = now(),"
                    " pilot_numbers = %s, timezone = 'Asia/Kolkata' WHERE id = %s", pilot, ws)
        emp = admin(urls, "INSERT INTO employees (workspace_id, name, status, job_type) VALUES (%s, 'Karthik', 'live',"
                          " 'education_placement') RETURNING id", ws)[0][0]
        admin(urls, "INSERT INTO phone_numbers (workspace_id, e164, employee_id) VALUES (%s, '+918000000000', %s)",
              ws, emp)
        batch = admin(urls, "INSERT INTO pipeline_batches (workspace_id, course, starts_on, seats_total, seats_left)"
                            " VALUES (%s, 'Java', %s, 30, 30) RETURNING id", ws, date.today() + timedelta(days=20))[0][0]
        call(urls, ws, pilot[0], 95, "", fields={"name": "Anu", "caller_type": "student", "whatsapp_ok": "no"},
             summary="Will think about it.")
        call(urls, ws, pilot[1], 95, "", fields={"name": "Dr Rao", "caller_type": "hod", "college": "ABC College",
                                                 "interest": "campus training", "whatsapp_ok": "no"},
             summary="Interested in campus training.")
        call(urls, ws, pilot[2], 95, "", fields={"name": "Bala", "caller_type": "student", "interest": "Java",
                                                 "whatsapp_ok": "no"}, summary="Wants Java.")
        sort(urls)
        pid = {n: admin(urls, "SELECT id FROM pipeline_people WHERE phone = %s", p)[0][0]
               for n, p in (("anu", pilot[0]), ("rao", pilot[1]), ("bala", pilot[2]))}

        print("\nsuggested, not counted")
        page = client.get("/pipeline/bookings").text
        ready = page.split('id="ready-heading"', 1)[1].split("</aside>", 1)[0] if "ready-heading" in page else ""
        check("Anu and Bala ready for counselling, suggested", "Anu" in ready and "Bala" in ready and "Dr Rao" not in ready,
              ready[:1000])
        check("  nothing counted", admin(urls, "SELECT count(*) FROM pipeline_bookings")[0][0] == 0
              and "Nothing here yet" in page)
        check("the Bookings tab", 'href="/pipeline/bookings"' in page and "Admissions confirmed" in page)

        print("\ncounselling")
        r = post(client, "/pipeline/bookings", {"person": str(pid["anu"]), "track": "counselling", "back": "bookings"})
        row = admin(urls, "SELECT id, status, created_by_name <> '' FROM pipeline_bookings WHERE person_id = %s",
                    pid["anu"])
        check("added from the suggestion: requested", r.status_code == 303 and "done=booking" in r.headers["location"]
              and len(row) == 1 and row[0][1:] == ("requested", True), (r.status_code, row))
        bid = row[0][0]
        r = post(client, "/pipeline/bookings", {"person": str(pid["anu"]), "track": "counselling"})
        check("a second open one: refused", r.status_code == 400 and "already" in r.text)
        r = post(client, f"/pipeline/bookings/{bid}", {"status": "confirmed"})
        check("confirmed without a time: refused", r.status_code == 400 and "needs a date and time" in r.text)
        r = post(client, f"/pipeline/bookings/{bid}", {"status": "confirmed", "at": local(-1)})
        check("  a time that has passed: refused", r.status_code == 400 and "passed" in r.text)
        r = post(client, f"/pipeline/bookings/{bid}", {"status": "confirmed", "at": local(2), "mode": "in_person",
                                                       "assignee": str(owner), "note": "Bring the parents"})
        row = admin(urls, "SELECT status, at IS NOT NULL, mode, assignee, note FROM pipeline_bookings WHERE id = %s",
                    bid)[0]
        check("  confirmed with a time, how, with whom, a note", r.status_code == 303 and row == (
              "confirmed", True, "in_person", owner, "Bring the parents"), (r.status_code, row))
        ev = admin(urls, "SELECT summary FROM pipeline_events WHERE person_id = %s AND kind = 'team' ORDER BY at DESC"
                         " LIMIT 1", pid["anu"])[0][0]
        check("  the timeline says so", ev.startswith("Counselling: Requested → Confirmed, ") and "(in person)" in ev
              and "Bring the parents" in ev, ev)
        check("  the activity log too", admin(urls, "SELECT before, after FROM activity_log WHERE action ="
                                                    " 'pipeline.booking' ORDER BY at DESC LIMIT 1")
              == [("Counselling: Requested", "Counselling: Confirmed")])
        page = client.get("/pipeline/bookings").text
        kpis = page.split('class="plx-kpis', 1)[1].split("</div>\n\n", 1)[0]

        def kpi(name):
            return kpis.split(f'plx-kpi-label">{name}</span>', 1)[1].split('plx-kpi-value">', 1)[1].split("<", 1)[0]
        check("  the figures: 1 counselling, 1 upcoming, none pending", (kpi("Counselling bookings"), kpi("Upcoming"),
              kpi("Pending confirmation")) == ("1", "1", "0"), kpis[:1500])
        check("  Anu no longer suggested", "Anu" not in page.split('id="ready-heading"', 1)[1])
        post(client, f"/pipeline/bookings/{bid}", {"status": "completed"})
        r = post(client, "/pipeline/bookings", {"person": str(pid["anu"]), "track": "counselling", "status": "pending",
                                                "at": local(5)})
        check("completed: a new one can be added", r.status_code == 303 and admin(
              urls, "SELECT count(*) FROM pipeline_bookings WHERE person_id = %s", pid["anu"])[0][0] == 2)

        print("\nwho can have what")
        r = post(client, "/pipeline/bookings", {"person": str(pid["anu"]), "track": "meeting"})
        check("a meeting for a student: refused", r.status_code == 400 and "HODs" in r.text)
        r = post(client, "/pipeline/bookings", {"person": str(pid["rao"]), "track": "admission"})
        check("an admission for an HOD: refused", r.status_code == 400 and "students" in r.text)

        print("\nmeetings")
        r = post(client, "/pipeline/bookings", {"person": str(pid["rao"]), "track": "meeting", "status": "booked",
                                                "at": local(3, 15), "mode": "in_person"})
        got = admin(urls, "SELECT segment, meeting_at IS NOT NULL FROM pipeline_people WHERE id = %s", pid["rao"])[0]
        check("booked with a time: their meeting is set (the reminder's clock)", r.status_code == 303
              and got == ("meeting_booked", True), (r.status_code, got))
        mid = admin(urls, "SELECT id FROM pipeline_bookings WHERE person_id = %s AND track = 'meeting'", pid["rao"])[0][0]
        post(client, f"/pipeline/bookings/{mid}", {"status": "cancelled"})
        got = admin(urls, "SELECT segment, meeting_at FROM pipeline_people WHERE id = %s", pid["rao"])[0]
        check("  cancelled: their meeting cleared", got == ("meeting_proposed", None), got)
        post(client, f"/pipeline/people/{pid['rao']}", {"what": "meeting", "meeting_at": local(4, 12)})
        got = admin(urls, "SELECT status, at IS NOT NULL FROM pipeline_bookings WHERE person_id = %s AND track ="
                          " 'meeting' ORDER BY created_at", pid["rao"])
        check("Set meeting: a booked meeting written", got == [("cancelled", False), ("booked", True)]
              or got == [("cancelled", True), ("booked", True)], got)

        print("\nadmissions")
        post(client, "/pipeline/bookings", {"person": str(pid["bala"]), "track": "admission", "status": "application"})
        aid = admin(urls, "SELECT id FROM pipeline_bookings WHERE person_id = %s AND track = 'admission'", pid["bala"])[0][0]
        post(client, f"/pipeline/bookings/{aid}", {"status": "documents"})
        seg = admin(urls, "SELECT segment FROM pipeline_people WHERE id = %s", pid["bala"])[0][0]
        check("documents pending: not enrolled", seg != "enrolled", seg)
        r = post(client, f"/pipeline/bookings/{aid}", {"status": "confirmed", "batch": str(batch)})
        got = admin(urls, "SELECT segment, batch_id FROM pipeline_people WHERE id = %s", pid["bala"])[0]
        check("confirmed with a batch: enrolled in it", r.status_code == 303 and got == ("enrolled", batch), got)
        r = post(client, "/pipeline/bookings", {"person": str(pid["bala"]), "track": "admission", "status": "withdrawn"})
        check("  one admission a person: the same row moved", admin(
              urls, "SELECT count(*), max(status) FROM pipeline_bookings WHERE person_id = %s AND track = 'admission'",
              pid["bala"]) == [(1, "withdrawn")])
        post(client, f"/pipeline/people/{pid['anu']}", {"what": "enrolled", "batch": str(batch)})
        check("Mark enrolled: the confirmed admission written", admin(
              urls, "SELECT status, batch_id FROM pipeline_bookings WHERE person_id = %s AND track = 'admission'",
              pid["anu"]) == [("confirmed", batch)])
        text = client.get(f"/pipeline/people/{pid['anu']}").text
        part = text.split('id="bookings"', 1)[1].split("</section>", 1)[0] if 'id="bookings"' in text else ""
        check("the person's page lists them; no add form where one is open or recorded", "Admission confirmed" in part
              and "Completed" in part and "Pending confirmation" in part and "Book counselling" not in part
              and "Record the admission" not in part and "Book a meeting" not in part, part[:1500])
        text = client.get(f"/pipeline/people/{pid['rao']}").text
        part = text.split('id="bookings"', 1)[1].split("</section>", 1)[0] if 'id="bookings"' in text else ""
        check("  an HOD's: counselling can be added, the meeting is changed in place", "Book counselling" in part
              and "Book a meeting" not in part and "Meeting booked" in part, part[:1500])

        print("\nthe Live page")
        upload(client, "students", "s.csv", ("Name,Phone\n" + "".join(
            f"P{n},{p[3:]}\n" for n, p in enumerate(pilot[4:7], 5))).encode())
        post(client, "/pipeline/start-calling", {"which": "students"})
        rid = admin(urls, "SELECT id FROM pipeline_runs WHERE workspace_id = %s", ws)[0][0]
        p5 = admin(urls, "SELECT id FROM pipeline_people WHERE phone = %s", pilot[4])[0][0]
        post(client, "/pipeline/bookings", {"person": str(p5), "track": "counselling", "status": "confirmed",
                                            "at": local(1)})
        check("a run's person's booking remembers the run", admin(
              urls, "SELECT run_id FROM pipeline_bookings WHERE person_id = %s", p5) == [(rid,)])
        body = client.get(f"/pipeline/live/{rid}", headers={"X-Part": "live"}).text
        part = body.split('id="live-booked-heading"', 1)[1].split("</section>", 1)[0] if "live-booked-heading" in body else ""
        check("counted on its Live page (only the run's people)", "<strong>1</strong><span>Counselling booked</span>"
              in part and "<strong>0</strong><span>Admissions confirmed</span>" in part, part[:1200])

        viewer = admin(urls, "INSERT INTO users (phone, name) VALUES ('+919800000094', 'Ravi') RETURNING id")[0][0]
        admin(urls, "INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'viewer')", ws, viewer)
    sender2 = FakeSender()
    app2 = create_app(conf, sender=sender2, watch_whatsapp=False, watch_notices=False, watch_pipeline=False)
    with TestClient(app2, follow_redirects=False) as other:
        sign_in(other, sender2, "9800000094")
        r = post(other, f"/pipeline/bookings/{bid}", {"status": "cancelled"})
        check("a viewer can't change a booking", r.status_code == 400 and admin(
              urls, "SELECT status FROM pipeline_bookings WHERE id = %s", bid) == [("completed",)], r.status_code)


def main() -> int:
    offline()
    with throwaway_database() as urls:
        flow(urls)
    print(f"\n{'all passed' if not failures else f'{failures} FAILED'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
