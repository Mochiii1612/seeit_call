"""Team WhatsApp updates (29 Dec 2026, the Live Campaign Monitor's phase 5; dashboard/pipeline_team_updates.py).

Offline: a value is one line and clipped; the message Meta reviews has six values, no new line in them, and is a
UTILITY one, not among the eight student/HOD messages; the figures in words.

Against a throwaway database, with Meta faked (MockGraph): the WhatsApp page shows the Team updates section, off;
switching on without choosing anyone is refused; the owner chooses themself (a member with no phone can't be);
sending the message for review goes to Meta once; until Meta approves it nothing is sent; once approved a run
started, a booking confirmed and an interested call each send one update, with the Live page's figures; run again,
nothing goes twice; something older than two hours, or from before the updates were switched on, isn't sent; a
progress report every N; a paused run; held back by a low balance, once a day; the daily summary at its time;
WhatsApp's status webhook moves an update on (never back); a test goes now; switched off, nothing goes; a viewer
can't change them; the other workspace's updates aren't seen.

No network, no API key, no paid request, nobody dialled or messaged. Needs the laptop's Postgres (dev/compose.yaml).

    python test_pipeline_team_updates.py
"""

import asyncio
import sys
import warnings
from datetime import datetime, timedelta, timezone

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import pipeline_team_updates as tu, pipeline_whatsapp, whatsapp  # noqa: E402
from dashboard.db import Database  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from dashboard.whatsapp_api import MockGraph  # noqa: E402
from test_dashboard_auth import post, settings, sign_in  # noqa: E402

failures = 0
SECRET_NOTE = "the dashboard's secret comes from settings()"


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:500]}" if detail != "" and not ok else ""))


def admin(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        cur = conn.execute(sql, args)
        return cur.fetchall() if cur.description else []


def offline() -> None:
    print("offline")
    check("a value: one line, no tabs, clipped", tu.clean("a\nb\t c   d") == "a b c d"
          and len(tu.clean("x" * 500)) == tu.VALUE_MAX and tu.clean("") == "—")
    t = tu.TEAM_UPDATE
    check("the message: UTILITY, six values, not one of the eight", t.category == "UTILITY"
          and t.body.count("{{") == 6 and len(t.example) == 6 and t not in pipeline_whatsapp.TEMPLATES
          and len(pipeline_whatsapp.TEMPLATES) == 8)
    check("  its example values are one line each", all("\n" not in v and "\t" not in v for v in t.example))
    check("  it doesn't start or end with a value", not t.body.startswith("{{") and not t.body.rstrip().endswith("}}"))
    body = pipeline_whatsapp.create_body(t, "https://app.example")
    check("  what Meta is sent: the body, no buttons", body["category"] == "UTILITY"
          and [c["type"] for c in body["components"]] == ["BODY"], body)
    v = {"figures": {"done": 12, "total": 40, "talked": 9, "not_reached": 3, "remaining": 28, "interested": 4,
                     "deciding": 2, "callbacks": 1, "not_interested": 1},
         "wa": {"counts": {"attempted": 9, "delivered": 7, "read": 5, "sent": 1, "failed": 1, "pending": 0}},
         "booked": {"counselling": 2, "meetings": 1, "admissions": 0, "in_progress": 0, "counselling_done": 0}}
    calls, wa, books = tu.run_lines(v)
    check("the figures in words", calls.startswith("12 of 40 done: 9 talked, 3 not reached, 28 waiting; 4 interested")
          and wa.startswith("9 sent or due: 7 delivered, 5 read, 1 not delivered yet, 1 failed")
          and books == "2 counselling, 1 meetings, 0 admissions confirmed", (calls, wa, books))


def flow(urls) -> None:
    sender, graph = FakeSender(), MockGraph()
    conf = settings(urls.dashboard)
    app = create_app(conf, sender=sender, graph=graph, watch_whatsapp=False, watch_notices=False,
                     watch_pipeline=False)

    def once(now=None, held=""):
        async def run():
            db = Database(urls.dashboard)
            await db.open()
            try:
                return await tu.once(db, graph, conf.secret, now or datetime.now(timezone.utc), held)
            finally:
                await db.close()
        return asyncio.run(run())

    def sent_to():
        return [d for w, d in graph.sent if w == "template"]

    with TestClient(app, follow_redirects=False) as client:
        sign_in(client, sender, "9800000081")
        ws, me = admin(urls, "SELECT m.workspace_id, u.id FROM memberships m JOIN users u ON u.id = m.user_id"
                             " WHERE u.phone = '+919800000081'")[0]
        admin(urls, "UPDATE users SET name = 'Parthiv Owner' WHERE id = %s", me)
        pilot = [f"+9198000008{n:02d}" for n in range(1, 9)]
        admin(urls, "UPDATE workspaces SET name = 'Example Placements', pipeline = true, pipeline_since = now(),"
                    " pilot_numbers = %s WHERE id = %s", pilot, ws)
        emp = admin(urls, "INSERT INTO employees (workspace_id, name, status, job_type, business_name) VALUES"
                          " (%s, 'Karthik', 'live', 'education_placement', 'MayInKrish') RETURNING id", ws)[0][0]
        nophone = admin(urls, "INSERT INTO users (name, email, phone) VALUES ('No Phone', 'np@example.com', NULL)"
                              " RETURNING id")
        nophone = nophone[0][0] if nophone else None
        if nophone:
            admin(urls, "INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'manager')", ws, nophone)

        print("\nthe page, off")
        page = client.get("/pipeline/whatsapp").text
        part = page.split('id="team-updates"', 1)[1].split("</section>", 1)[0] if 'id="team-updates"' in page else ""
        check("the Team updates section: off, the owner listed, the message not sent", "Off" in part
              and "Parthiv Owner" in part and "Not sent to Meta yet" not in part and "No WhatsApp number" in part,
              part[:1500])
        check("  the eight messages still say Not sent for review", page.count("Not sent for review") == 8,
              page.count("Not sent for review"))
        r = post(client, "/pipeline/team-updates", {"on": "1", "every_n": "25", "on_start": "1"})
        check("on without anyone chosen: refused", r.status_code == 400 and "Choose who gets" in r.text, r.status_code)
        if nophone:
            r = post(client, "/pipeline/team-updates", {"on": "1", "every_n": "25", f"to_{nophone}": "1"})
            check("  someone with no phone: refused", r.status_code == 400 and "no phone number" in r.text,
                  r.status_code)
        r = post(client, "/pipeline/team-updates", {"on": "1", "every_n": "abc", f"to_{me}": "1"})
        check("  every 'abc' people: refused", r.status_code == 400, r.status_code)

        print("\nthe message for review")
        r = post(client, "/pipeline/team-updates/submit", {})
        check("no number: refused", r.status_code == 400 and "Connect a WhatsApp number" in r.text, r.status_code)
        post(client, "/whatsapp/test-number", {})
        num = admin(urls, "SELECT id FROM whatsapp_numbers WHERE workspace_id = %s", ws)[0][0]
        admin(urls, "UPDATE whatsapp_numbers SET employee_id = %s WHERE id = %s", emp, num)
        r = post(client, "/pipeline/team-updates/submit", {})
        made = [d for w, d in graph.sent if w == "create_template"]
        check("sent to Meta, once, as UTILITY", r.status_code == 303 and len(made) == 1
              and made[0]["name"] == "callvilo_team_update" and made[0]["category"] == "UTILITY",
              (r.status_code, made))
        r = post(client, "/pipeline/team-updates/submit", {})
        check("  again: refused, Meta not asked twice", r.status_code == 400
              and len([d for w, d in graph.sent if w == "create_template"]) == 1, r.status_code)
        page = client.get("/pipeline/whatsapp").text
        part = page.split('id="team-updates"', 1)[1].split("</section>", 1)[0]
        check("  the page: Pending", "Pending" in part and "Send it to Meta for review" not in part, part[:800])

        print("\nswitched on")
        r = post(client, "/pipeline/team-updates", {"on": "1", "every_n": "2", f"to_{me}": "1", "on_start": "1",
                                                    "on_booking": "1", "on_hot_lead": "1", "on_pause": "1",
                                                    "on_held": "1", "on_end": "1"})
        s = admin(urls, "SELECT on_, recipients, every_n, since FROM pipeline_team_settings WHERE workspace_id = %s", ws)
        check("saved: on, to the owner, every 2, from now", r.status_code == 303 and s and s[0][0]
              and s[0][1] == [me] and s[0][2] == 2 and s[0][3] is not None, (r.status_code, s))
        check("  the activity log says so", admin(urls, "SELECT after FROM activity_log WHERE action ="
                                                        " 'pipeline.team_updates'") == [("on, to 1 person",)])
        since = s[0][3]
        people = []
        for n, p in enumerate(pilot[:5], 1):
            people.append(admin(urls, "INSERT INTO pipeline_people (workspace_id, phone, name, kind, segment) VALUES"
                                      " (%s, %s, %s, 'student', 'new') RETURNING id", ws, p, f"Student{n}")[0][0])
        run = admin(urls, "INSERT INTO pipeline_runs (workspace_id, sheet, people, started_by_name, started_at)"
                          " VALUES (%s, 'students', 5, 'Parthiv Owner', now()) RETURNING id", ws)[0][0]
        for pid in people:
            admin(urls, "INSERT INTO pipeline_tasks (workspace_id, person_id, kind, title, owner, due_at, run_id)"
                        " VALUES (%s, %s, 'first_call', 'First call', 'ai', now(), %s)", ws, pid, run)
        lines = once()
        check("not approved yet: nothing sent", sent_to() == [] and lines == [], lines)

        admin(urls, "UPDATE pipeline_templates SET status = 'APPROVED' WHERE base = 'callvilo_team_update'")
        lines = once()
        got = sent_to()
        check("approved: the run's start goes to the owner", len(got) == 1 and "started" in lines[0], lines)
        if got:
            body = got[0]["template"]["components"][0]["parameters"]
            values = [p["text"] for p in body]
            check("  six values: their name, the business, what happened, the figures", values[0] == "Parthiv"
                  and values[1] == "MayInKrish" and "calling started on the Students list (5 people)" in values[2]
                  and values[3].startswith("0 of 5 done") and "sent or due" in values[4]
                  and "counselling" in values[5] and got[0]["to"] == "+919800000081", values)
            check("  to the approved message", got[0]["template"]["name"] == "callvilo_team_update", got[0])
        logged = admin(urls, "SELECT trigger, status, wamid <> '' FROM pipeline_team_updates WHERE workspace_id = %s", ws)
        check("  logged: started, sent", logged == [("started", "sent", True)], logged)
        check("again: nothing twice", once() == [] and len(sent_to()) == 1)

        print("\nbookings, interested calls, progress")
        b = admin(urls, "INSERT INTO pipeline_bookings (workspace_id, person_id, track, status, at, mode, run_id,"
                        " created_by_name, updated_by_name) VALUES (%s, %s, 'counselling', 'confirmed',"
                        " now() + interval '1 day', 'in_person', %s, 'Parthiv Owner', 'Parthiv Owner') RETURNING id",
                  ws, people[0], run)[0][0]
        admin(urls, "INSERT INTO pipeline_bookings (workspace_id, person_id, track, status, created_by_name)"
                    " VALUES (%s, %s, 'counselling', 'requested', 'x')", ws, people[1])  # not a booking yet
        admin(urls, "INSERT INTO pipeline_call_outcomes (workspace_id, person_id, run_id, direction, status, outcome,"
                    " auto_outcome, interest_level, intent) VALUES (%s, %s, %s, 'outbound', 'talked', 'interested',"
                    " 'interested', 'high', 'Wants the Java course')", ws, people[2], run)
        admin(urls, "INSERT INTO pipeline_call_outcomes (workspace_id, person_id, run_id, direction, status, outcome,"
                    " auto_outcome, interest_level) VALUES (%s, %s, %s, 'outbound', 'talked', 'interested',"
                    " 'interested', 'low')", ws, people[3], run)  # low: not reported
        admin(urls, "UPDATE pipeline_tasks SET status = 'done', done_at = now() WHERE run_id = %s AND person_id ="
                    " ANY(%s)", run, people[:2])
        lines = once()
        heads = admin(urls, "SELECT trigger, headline FROM pipeline_team_updates WHERE workspace_id = %s"
                            " ORDER BY created_at", ws)
        kinds = [h[0] for h in heads]
        check("the confirmed counselling, the high-interest call, the progress at 2: one each", sorted(kinds) ==
              sorted(["started", "booking", "hot_lead", "progress"]), heads)
        booking = next((h[1] for h in heads if h[0] == "booking"), "")
        check("  the booking: who, when, how", booking.startswith("counselling confirmed for Student1, ")
              and "(in person)" in booking and "by Parthiv Owner" in booking, booking)
        hot = next((h[1] for h in heads if h[0] == "hot_lead"), "")
        check("  the interested caller: masked, what they want", "Student3 (+91 98••• ••803) is interested: Wants the"
              " Java course" in hot and "+919800000803" not in hot, hot)
        check("  again: nothing twice", once() == [])
        admin(urls, "UPDATE pipeline_bookings SET status = 'completed' WHERE id = %s", b)
        check("  completed: not a new update", once() == [])

        print("\npaused, held back, ended")
        admin(urls, "UPDATE pipeline_runs SET state = 'paused', paused_at = now() WHERE id = %s", run)
        lines = once()
        check("paused: one update", len(lines) == 1 and "paused" in lines[0], lines)
        admin(urls, "UPDATE pipeline_runs SET state = 'running', paused_at = NULL WHERE id = %s", run)
        lines = once(held="Vobiz balance ₹299 is below ₹640")
        check("held back: one, saying how many wait", len(lines) == 1 and "held" in lines[0]
              and admin(urls, "SELECT headline LIKE '%%3 people wait%%' FROM pipeline_team_updates WHERE trigger = 'held'")
              == [(True,)], (lines, admin(urls, "SELECT headline FROM pipeline_team_updates WHERE trigger = 'held'")))
        check("  again the same day: not again", once(held="Vobiz balance ₹299 is below ₹640") == [])
        admin(urls, "UPDATE pipeline_runs SET state = 'stopped', ended_at = now(), ended_by_name = 'Parthiv Owner'"
                    " WHERE id = %s", run)
        lines = once()
        check("stopped: one update, by whom", len(lines) == 1 and admin(
            urls, "SELECT headline FROM pipeline_team_updates WHERE trigger = 'stopped'")
              == [("calling on the Students list stopped by Parthiv Owner",)], lines)

        print("\nold things, the daily summary")
        old = admin(urls, "INSERT INTO pipeline_runs (workspace_id, sheet, people, started_at, state, ended_at)"
                          " VALUES (%s, 'colleges', 1, now() - interval '5 hours', 'completed',"
                          " now() - interval '3 hours') RETURNING id", ws)[0][0]
        check("ended three hours ago: not reported", once() == [] and not admin(
            urls, "SELECT 1 FROM pipeline_team_updates WHERE run_id = %s", old))
        india = timezone(timedelta(hours=5, minutes=30))
        local = datetime.now(india)
        if local.hour == 0 and local.minute < 15 or local.hour == 23 and local.minute > 30:
            check("the daily summary: (skipped around midnight)", True)
        else:
            admin(urls, "UPDATE pipeline_team_settings SET since = since - interval '1 day', daily_at = %s"
                        " WHERE workspace_id = %s", (local + timedelta(minutes=30)).time().replace(second=0,
                                                                                                microsecond=0), ws)
            check("the daily summary before its time: nothing", once() == [])
            admin(urls, "UPDATE pipeline_team_settings SET daily_at = %s WHERE workspace_id = %s",
                  (local - timedelta(minutes=10)).time().replace(second=0, microsecond=0), ws)
            lines = once()
            check("  ten minutes after its time: sent", len(lines) == 1 and "daily" in lines[0], lines)
            check("  once a day", once() == [])
            dv = admin(urls, "SELECT headline, body FROM pipeline_team_updates WHERE trigger = 'daily'")
            check("  says which day, with the day's figures", dv and dv[0][0].startswith("the summary of")
                  and "today:" in dv[0][1] and "sent today" in dv[0][1], dv)

        print("\nWhatsApp's statuses")
        wamid = admin(urls, "SELECT wamid FROM pipeline_team_updates WHERE trigger = 'started'")[0][0]

        pnid = admin(urls, "SELECT phone_number_id FROM whatsapp_numbers WHERE id = %s", num)[0][0]
        failed_wamid = admin(urls, "SELECT wamid FROM pipeline_team_updates WHERE trigger = 'paused'")[0][0]

        def hook(w, st, **extra):
            async def run():
                db = Database(urls.dashboard)
                await db.open()
                try:
                    return await whatsapp.ingest(db, {"object": "whatsapp_business_account", "entry": [{
                        "id": "1", "changes": [{"field": "messages", "value": {
                            "messaging_product": "whatsapp", "metadata": {"phone_number_id": pnid},
                            "statuses": [{"id": w, "status": st, "timestamp": "1765800000", **extra}]}}]}]})
                finally:
                    await db.close()
            return asyncio.run(run())
        got = hook(wamid, "read")
        hook(wamid, "delivered")
        check("the webhook: read, then a late delivered, stays read", got.statuses == 1 and admin(
            urls, "SELECT status FROM pipeline_team_updates WHERE wamid = %s", wamid) == [("read",)], got)
        hook(failed_wamid, "failed", errors=[{"code": 131026, "title": "Message undeliverable"}])
        check("  failed, with why", admin(urls, "SELECT status, error FROM pipeline_team_updates WHERE wamid = %s",
                                          failed_wamid) == [("failed", "Message undeliverable (code 131026)")],
              admin(urls, "SELECT status, error FROM pipeline_team_updates WHERE wamid = %s", failed_wamid))
        check("  no chat message was touched or made", admin(
            urls, "SELECT count(*) FROM whatsapp_messages WHERE workspace_id = %s", ws) == [(0,)])

        print("\na test, off, the page")
        before = len(sent_to())
        r = post(client, "/pipeline/team-updates/test", {})
        check("a test goes now, to the owner", r.status_code == 303 and len(sent_to()) == before + 1
              and "done=team_test" in r.headers.get("location", ""), (r.status_code, r.text[:300]))
        page = client.get("/pipeline/whatsapp").text
        part = page.split('id="team-updates"', 1)[1].split("</section>", 1)[0]
        check("the page: on, approved, the latest updates and their states", "On, to 1" in part
              and "Approved by Meta" in part and "Test" in part and "Read" in part and "Send a test now" in part
              and "Message undeliverable" in part,
              part[:2500])
        post(client, "/pipeline/team-updates", {"every_n": "2", f"to_{me}": "1"})
        admin(urls, "INSERT INTO pipeline_runs (workspace_id, sheet, people) VALUES (%s, 'students', 1)", ws)
        check("switched off: nothing goes", once() == [])

        print("\nonly an owner or a manager; the other workspace")
        member = admin(urls, "INSERT INTO users (phone, name) VALUES ('+919800000088', 'Ravi') RETURNING id")[0][0]
        admin(urls, "INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'viewer')", ws, member)
    sender2 = FakeSender()
    app2 = create_app(conf, sender=sender2, graph=graph, watch_whatsapp=False, watch_notices=False,
                      watch_pipeline=False)
    with TestClient(app2, follow_redirects=False) as other:
        sign_in(other, sender2, "9800000088")
        r = post(other, "/pipeline/team-updates", {"on": "1", f"to_{member}": "1"})
        check("a viewer can't change them", r.status_code in (400, 403) and not admin(
            urls, "SELECT on_ FROM pipeline_team_settings WHERE workspace_id = %s", ws)[0][0], r.status_code)
        r = post(other, "/pipeline/team-updates/test", {})
        check("  nor send a test", r.status_code in (400, 403), r.status_code)
    sender3 = FakeSender()
    app3 = create_app(conf, sender=sender3, graph=graph, watch_whatsapp=False, watch_notices=False,
                      watch_pipeline=False)
    with TestClient(app3, follow_redirects=False) as third:
        sign_in(third, sender3, "9800000089")
        ws3 = admin(urls, "SELECT m.workspace_id FROM memberships m JOIN users u ON u.id = m.user_id"
                          " WHERE u.phone = '+919800000089'")[0][0]
        admin(urls, "UPDATE workspaces SET pipeline = true, pipeline_since = now() WHERE id = %s", ws3)
        page = third.get("/pipeline/whatsapp").text
        check("another workspace sees none of these updates", "Student1" not in page and "Parthiv Owner" not in page)


def main() -> int:
    offline()
    with throwaway_database() as urls:
        flow(urls)
    print(f"\n{'all passed' if not failures else f'{failures} FAILED'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
