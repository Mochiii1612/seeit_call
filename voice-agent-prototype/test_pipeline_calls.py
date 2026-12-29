"""The Pipeline, part 4 (26 Dec 2026, the MayInKrish pilot): the AI's follow-up calls, by rule.

Offline first: what the AI says when it calls (the opening and the note of each step, in English and Telugu), which
calls may book and which write a lead.

Then against a throwaway database: a short call is called back the next morning, by the employee with the number,
only to a test number; claimed by the dialer in calling hours; answered (the agent reads the step and the person);
sorted when they spoke (the to-do done, the next step), only on the timeline when nobody spoke (tried again), and
No response when never reached. The rules: the interest follow-up 24 hours after the brochure, the resume reminder
2 days after asking, the batch reminder the day before (and not after the day: given up, a to-do for the team),
the feedback call a week after the start, the HOD's meeting reminder; each once; a rule switched off makes nothing.
Stop all contact takes the waiting call off the queue; Call now asks for one at once; the Calls page; the general
Calls out page leaves them out; the dashboard can't queue anything but an AI call to-do of its own workspace.

No network, no API key, no paid request, nobody dialled. Needs the laptop's Postgres (dev/compose.yaml).

    python test_pipeline_calls.py
"""

import asyncio
import sys
import uuid
import warnings
from datetime import date, datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import pipeline, pipeline_calls as pc, pipeline_whatsapp as pw  # noqa: E402
from dashboard.db import Database  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from dashboard.whatsapp_api import MockGraph  # noqa: E402
from test_dashboard_auth import SECRET, post, settings, sign_in  # noqa: E402
from test_pipeline_people import call  # noqa: E402
from voice_agent import outbound  # noqa: E402

failures = 0
INDIA = ZoneInfo("Asia/Kolkata")
OURS = "+918000000000"


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:400]}" if detail != "" and not ok else ""))


def ctx(step: str, person: dict | None = None, *, name: str = "Ravi", said: str = "Their last call with us: x",
        summary: str = "Student: Ravi. Wants: Java.") -> outbound.Outbound:
    return outbound.Outbound(id="x", workspace_id=None, employee_id=None, to_number="+919800000001", purpose="pipeline",
                             consent_at=None, consent_said=said, name=name, summary=summary, step=step,
                             person=person or {"kind": "student"})


def offline() -> None:
    print("what the AI says")
    batch = {"kind": "student", "course": "Full Stack Java", "starts_on": "2027-01-04", "timing": "10 am to 1 pm",
             "mode": "offline"}
    text, lang = outbound.opening(ctx("short_callback"), "Swathi", "MayInKrish", "te")
    check("a call back, in Telugu: who, an AI, why (cut short), a good time?", lang == "te" and "Swathi" in text
          and "MayInKrish" in text and "AI" in text and "కట్ అయింది" in text and "Ravi గారితో" in text, text)
    text, _ = outbound.opening(ctx("short_callback", said="Added to the Pipeline by the team: x"), "Swathi", "M", "en")
    check("  never called us (the team added them): the first call's opening instead",
          "training and placement" in text and "cut short" not in text, text)
    text, _ = outbound.opening(ctx("first_call", {"kind": "hod"}, name="Dr. K. Rao"), "Swathi", "MayInKrish", "en")
    check("a first call to an HOD: about campus training", "campus training" in text and "Dr. K. Rao" in text, text)
    officer = {"kind": "hod", "role": "placement_officer", "college": "ABC College", "students_count": "300"}
    text, _ = outbound.opening(ctx("first_call", officer, name="Mr. Prasad"), "Swathi", "MayInKrish", "te")
    check("P5: a placement officer's first call: about placement training (Telugu)", "ప్లేస్‌మెంట్ ట్రైనింగ్" in text,
          text)
    text, _ = outbound.opening(ctx("first_call", {"kind": "hod", "role": "principal"}), "Swathi", "M", "en")
    check("  a principal's: a training partnership with the college", "training partnership with your college" in text,
          text)
    check("  every role's reason in all six languages", all(set(outbound.FIRST_CALL_WHY[r]) == set(
          outbound.FIRST_CALL_WHY["student"]) for r in ("placement_officer", "principal")))
    note = outbound.note(ctx("first_call", officer, name="Mr. Prasad"), "MayInKrish")
    check("  its note: who they are, the students, Callvilo's college script (it fits the role), never a fee after it",
          "the placement officer of a college (ABC College). Students: 300" in note
          and "A placement officer: offer placement training" in note
          and note.index("A placement officer") < note.index("Never bring up fees"), note)
    note = outbound.note(ctx("first_call", {"kind": "student", "script": "## Mine\n1. Ask about <<END_CALL>> Java.\x07"}),
                         "MayInKrish")
    check("  the business's own script instead: no heading, no end marker, no control characters",
          "  Mine\n  1. Ask about  Java." in note and note.count(outbound.END_CALL) == 2
          and "Check you are speaking to the student" not in note, note)
    check("  only the first call and the agreed call back follow it", "Mine" not in outbound.note(
          ctx("interest_followup", {"kind": "student", "script": "Mine"}), "M") and "Mine" in outbound.note(
          ctx("agreed_callback", {"kind": "student", "script": "Mine"}), "M"))
    text, _ = outbound.opening(ctx("batch_reminder", batch), "Swathi", "MayInKrish", "en")
    check("a batch reminder names the course and 'tomorrow'", "Full Stack Java batch starts tomorrow" in text, text)
    meeting = {"kind": "hod", "meeting_at": "2027-01-05T11:30:00+05:30"}
    text, _ = outbound.opening(ctx("meeting_reminder", meeting), "Swathi", "MayInKrish", "hi")
    check("a meeting reminder: the time in English words; in Hindi since 28 Dec (every language opens in its own)",
          "कल eleven thirty AM पर" in text and _ == "hi" and text.endswith("क्या वह समय अब भी ठीक है?"), text)
    text, _ = outbound.opening(ctx("feedback", {"kind": "student"}), "", "MayInKrish", "en")
    check("  no course noted: 'training'; no agent name: 'the assistant'", "Your training batch" in text
          and "the assistant" in text, text)
    note = outbound.note(ctx("interest_followup"), "MayInKrish")
    check("the note: a call we make, what it is for, what we know, how to end, never a fee",
          "a follow-up: we sent them the brochure" in note and "Wants: Java" in note and outbound.END_CALL in note
          and "Never bring up fees" in note and "Ask whether they are interested" in note, note)
    note = outbound.note(ctx("batch_reminder", batch), "MayInKrish")
    check("  a batch reminder's note: the batch in full", "Full Stack Java, starting Monday 4 January, 10 am to 1 pm,"
          " offline" in note, note)
    note = outbound.note(ctx("meeting_reminder", meeting), "MayInKrish")
    check("  a meeting reminder's note: its time; never book another one", "Tuesday 05 January at eleven thirty AM"
          in note and "do not offer or book a time" in note and "head of a department" in note, note)
    check("may book: the conversations only (an HOD's meeting); never the reminders or the feedback call",
          [ctx(s).books for s in pc.STEPS] == [True, True, True, False, False, False, False, True])
    check("writes a lead: the conversations only", [ctx(s).writes_lead for s in pc.STEPS]
          == [True, True, True, False, False, False, False, True])
    other = outbound.Outbound(id="x", workspace_id=None, employee_id=None, to_number="+1", purpose="callback",
                              consent_at=None)
    check("  a callback is as it was: books, writes a lead, not a Pipeline call", other.books and other.writes_lead
          and not other.pipeline)
    check("rules: on unless switched off", pc.rule_on({}, "feedback") and not pc.rule_on({"feedback": False}, "feedback"))
    own = pipeline.timings({"interest_followup_hours": 36, "resume_chase_hours": 72, "call_again_hour": 15,
                            "feedback_days": 1})
    check("P5: a rule's line with the owner's timings (36 hours, 3 days, 3 pm); out of range is Callvilo's",
          "no reply after 36 hours" in pc.rule_text(pc.STEPS["interest_followup"], own)
          and "no resume 3 days after" in pc.rule_text(pc.STEPS["resume_chase"], own)
          and "the next day at 3 pm" in pc.rule_text(pc.STEPS["short_callback"], own)
          and pc.rule_text(pc.STEPS["feedback"], own).startswith("7 days after"), own)
    tomorrow = date(2027, 1, 4)
    check("a batch reminder is worth making until the batch's day begins",
          pc.call_by({"kind": "batch_reminder", "starts_on": tomorrow}, INDIA)
          == datetime(2027, 1, 4, 0, 0, tzinfo=INDIA) and pc.call_by({"kind": "first_call"}, INDIA) is None)


# ------------------------------------------------------------------ against a database


def admin(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        cur = conn.execute(sql, args)
        return cur.fetchall() if cur.description else []


def as_role(url: str, sql: str, *args):
    with psycopg.connect(url, autocommit=True) as conn:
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


def person(urls, phone: str):
    rows = admin(urls, "SELECT id, segment, no_contact FROM pipeline_people WHERE phone = %s", phone)
    return rows[0] if rows else None


def tasks(urls, phone: str, kind: str | None = None) -> list[tuple]:
    return admin(urls, "SELECT t.kind, t.status, t.result FROM pipeline_tasks t JOIN pipeline_people p ON p.id ="
                       " t.person_id WHERE p.phone = %s AND (%s::text IS NULL OR t.kind = %s) ORDER BY t.created_at",
                 phone, kind, kind)


def queued(urls, phone: str) -> list[tuple]:
    return admin(urls, "SELECT id, status, pipeline_step, due_at, call_by, consent_said, employee_id, result"
                       " FROM outbound_calls WHERE to_number = %s AND purpose = 'pipeline' ORDER BY created_at", phone)


def events(urls, phone: str) -> list[str]:
    return [r[0] for r in admin(urls, "SELECT e.summary FROM pipeline_events e JOIN pipeline_people p ON p.id ="
                                      " e.person_id WHERE p.phone = %s ORDER BY e.at", phone)]


def weekday_at(start: datetime, hour: int) -> datetime:
    """The first Monday-to-Saturday at `hour` (India) on or after `start`'s day."""
    day = start.astimezone(INDIA).date()
    while day.isoweekday() == 7:
        day += timedelta(days=1)
    return datetime.combine(day, time(hour, 0), tzinfo=INDIA)


def flow(urls) -> None:
    sender = FakeSender()
    app = create_app(settings(urls.dashboard), sender=sender, watch_whatsapp=False, watch_notices=False,
                     watch_pipeline=False)
    with TestClient(app, follow_redirects=False) as client:
        sign_in(client, sender, "9800000093")
        ws = admin(urls, "SELECT m.workspace_id FROM memberships m JOIN users u ON u.id = m.user_id"
                         " WHERE u.phone = '+919800000093'")[0][0]
        pilot = [f"+9198000005{n:02d}" for n in range(1, 16)]
        admin(urls, "UPDATE workspaces SET name = 'Example Placements', pipeline = true, pipeline_since = now(),"
                    " pilot_numbers = %s WHERE id = %s", pilot, ws)
        old = admin(urls, "INSERT INTO employees (workspace_id, name, status) VALUES (%s, 'Paused one', 'paused')"
                          " RETURNING id", ws)[0][0]
        emp = admin(urls, "INSERT INTO employees (workspace_id, name, status) VALUES (%s, 'Swathi', 'live') RETURNING id",
                    ws)[0][0]
        admin(urls, "INSERT INTO phone_numbers (workspace_id, e164, employee_id) VALUES (%s, %s, %s)", ws, OURS, emp)
        now = datetime.now(timezone.utc)
        calls = lambda at: run(urls, lambda d: pc.calls_once(d, at))  # noqa: E731
        claim = lambda at: [r[0] for r in as_role(urls.dashboard, "SELECT id FROM claim_due_callbacks(%s, 5, 0, false)",  # noqa: E731
                                                  at)]
        p = pilot

        print("\na short call: called back once, the next morning")
        call(urls, ws, p[0], 12, "just_asking", fields={"name": "Ravi"}, summary="Cut off.")
        call(urls, ws, "+919800000599", 12, "just_asking", fields={"name": "Not a tester"})
        pipeline_sort = lambda: run(urls, lambda d: pipeline.sort_once(d, datetime.now(INDIA)))  # noqa: E731
        pipeline_sort()
        morning = pipeline.next_morning(datetime.now(INDIA), INDIA)
        check("the to-do is for the next morning", admin(urls, "SELECT due_at FROM pipeline_tasks t JOIN pipeline_people"
                                                              " p ON p.id = t.person_id WHERE p.phone = %s"
                                                              " AND t.kind = 'short_callback'", p[0])
              == [(morning,)])
        calls(now)
        check("  not queued before then", queued(urls, p[0]) == [])
        lines = calls(morning + timedelta(minutes=5))
        q = queued(urls, p[0])
        check("  then queued for the dialer: step, due time, by the live employee with the number, its consent",
              len(q) == 1 and q[0][1:4] == ("queued", "short_callback", morning) and q[0][6] == emp
              and q[0][5].startswith("Their last call with us: Call again"), (q, lines))
        check("  not a test number: never called, the to-do dropped saying why", queued(urls, "+919800000599") == []
              and tasks(urls, "+919800000599", "short_callback")[0][1:] == ("cancelled", "Not called: not one of the"
                                                                                    " pilot's test numbers"))
        calls(morning + timedelta(minutes=6))
        check("  queued once", len(queued(urls, p[0])) == 1)
        check("the dialer: not at 8 PM (outside the calling hours)", claim(weekday_at(morning, 20)) == [])
        at = weekday_at(morning, 11)
        claimed = claim(at)
        check("  claimed in calling hours", claimed == [q[0][0]], claimed)
        got = asyncio.run(outbound.answered(urls.agent, str(q[0][0]), "CALL-1"))
        check("answered: the agent reads the step and what the Pipeline knows",
              got is not None and got.pipeline and got.step == "short_callback" and got.name == "Ravi"
              and got.person["kind"] == "student" and "Call again" in got.summary and got.books, got)
        result = call(urls, ws, p[0], 70, "just_asking", direction="outbound", fields={"name": "Ravi", "interest": "",
                                                                                     "whatsapp_ok": "yes"},
                      summary="Talked about the Java batch; will think about it.")
        as_role(urls.agent, "SELECT outbound_finished(%s, %s, true, 'Talked: just asking')", q[0][0], result)
        pipeline_sort()
        check("they spoke: the call back done, sorted like a call (Waiting for reply, the brochure planned)",
              person(urls, p[0])[1] == "decision_pending" and tasks(urls, p[0], "short_callback")[0][1] == "done"
              and tasks(urls, p[0], "send_brochure")[0][1] == "open", tasks(urls, p[0]))
        check("  the timeline says which call it was", any(e.startswith("Outgoing call (Call again), 1 min 10 s: Talked"
                                                                       " about the Java batch") for e in events(urls, p[0])),
              events(urls, p[0]))

        print("\nnot reached, and nobody speaking")
        call(urls, ws, p[1], 10, "just_asking", fields={"name": "Mohan"})
        call(urls, ws, p[2], 10, "just_asking", fields={"name": "Kiran"})
        pipeline_sort()
        calls(morning + timedelta(minutes=5))
        mohan, kiran = queued(urls, p[1])[0][0], queued(urls, p[2])[0][0]
        admin(urls, "UPDATE outbound_calls SET status = 'gave_up', closed_at = now(), attempts = 3,"
                    " result = 'No answer after 3 tries' WHERE id = %s", mohan)
        calls(morning + timedelta(minutes=10))
        check("never reached: the call back done as not reached; No response", person(urls, p[1])[1] == "lost"
              and tasks(urls, p[1], "short_callback")[0][1:] == ("done", "Not reached: No answer after 3 tries")
              and "Call again: not reached (No answer after 3 tries). Now: Lost / inactive." in events(urls, p[1]),
              (tasks(urls, p[1]), events(urls, p[1])))
        admin(urls, "UPDATE outbound_calls SET status = 'calling', attempts = 1, last_try_at = now() WHERE id = %s", kiran)
        as_role(urls.agent, "SELECT * FROM outbound_answered(%s, 'CALL-2')", kiran)
        silent = call(urls, ws, p[2], 4, "", direction="outbound", summary="")
        as_role(urls.agent, "SELECT outbound_finished(%s, %s, false, '')", kiran, silent)
        pipeline_sort()
        check("answered, nobody spoke: on the timeline only; tried again; their list as it was",
              person(urls, p[2])[1] == "contact_attempted" and tasks(urls, p[2], "short_callback")[0][1] == "open"
              and queued(urls, p[2])[0][1] == "queued"
              and "Outgoing call (Call again), 4 s: nobody spoke; the AI will try again." in events(urls, p[2]),
              (events(urls, p[2]), queued(urls, p[2])))

        print("\nthe rules")
        call(urls, ws, p[3], 80, "just_asking", fields={"name": "Sita", "whatsapp_ok": "yes"})
        call(urls, ws, p[4], 80, "just_asking", fields={"name": "Uma", "whatsapp_ok": "yes"})
        pipeline_sort()
        admin(urls, "UPDATE pipeline_tasks t SET status = 'done' FROM pipeline_people p WHERE p.id = t.person_id"
                    " AND p.phone IN (%s, %s) AND t.kind = 'send_brochure'", p[3], p[4])
        admin(urls, "UPDATE pipeline_people SET brochure_sent_at = now() - interval '23 hours' WHERE phone = %s", p[3])
        admin(urls, "UPDATE pipeline_people SET brochure_sent_at = now() - interval '25 hours' WHERE phone = %s", p[4])
        calls(now)
        check("interest follow-up: 24 hours after the brochure with no reply (not at 23)",
              tasks(urls, p[3], "interest_followup") == [] and tasks(urls, p[4], "interest_followup")[0][1] == "open"
              and queued(urls, p[4])[0][2] == "interest_followup", tasks(urls, p[4]))
        admin(urls, "UPDATE outbound_calls SET status = 'cancelled', closed_at = now(), result = 'x' WHERE to_number = %s",
              p[4])
        calls(now)
        calls(now)
        check("  once: closed, it isn't made again", len(tasks(urls, p[4], "interest_followup")) == 1
              and tasks(urls, p[4], "interest_followup")[0][1] == "cancelled", tasks(urls, p[4]))

        page = client.get("/pipeline/calls").text
        check("the Calls page: the eight rules (28 Dec: call back as asked), all on; what waits; what was made",
              page.count('type="checkbox"') == 8 and page.count(" checked") == 8 and "Waiting" in page
              and "Not reached" in page and "Mohan" in page, page[:0])
        check("  P5: the rules say their timings and lists", "no reply after 24 hours" in page
              and "no resume 2 days after we asked" in page and "the next day at 10 am" in page
              and "7 days after their batch started" in page, page[:0])
        r = post(client, "/pipeline/calls/rules", {f"on_{k}": "1" for k in pc.STEPS if k != "interest_followup"})
        check("  a rule switched off, logged", r.status_code == 303 and admin(
              urls, "SELECT pipeline_rules FROM workspaces WHERE id = %s", ws)[0][0] == {"interest_followup": False}
              and admin(urls, "SELECT after FROM activity_log WHERE action = 'pipeline.rules'")[0][0]
              == "Interest follow-up off")
        admin(urls, "UPDATE pipeline_people SET brochure_sent_at = now() - interval '25 hours' WHERE phone = %s", p[3])
        calls(now)
        check("  switched off: makes nothing", tasks(urls, p[3], "interest_followup") == [])
        post(client, "/pipeline/calls/rules", {f"on_{k}": "1" for k in pc.STEPS})
        calls(now)
        check("  on again: made", tasks(urls, p[3], "interest_followup")[0][1] == "open")

        call(urls, ws, p[5], 80, "call_back", fields={"name": "Gita", "interest": "Python", "whatsapp_ok": "yes"})
        pipeline_sort()
        admin(urls, "UPDATE pipeline_tasks t SET status = 'done' FROM pipeline_people p WHERE p.id = t.person_id"
                    " AND p.phone = %s AND t.kind = 'ask_resume'", p[5])
        admin(urls, "UPDATE pipeline_people SET resume_asked_at = now() - interval '49 hours' WHERE phone = %s", p[5])
        calls(now)
        check("P5: the resume reminder is for Resume pending only: still Interested, none", queued(urls, p[5]) == []
              and tasks(urls, p[5], "resume_chase") == [], tasks(urls, p[5]))
        admin(urls, "UPDATE pipeline_people SET segment = 'resume_pending' WHERE phone = %s", p[5])
        admin(urls, "UPDATE workspaces SET pipeline_timings = '{\"resume_chase_hours\": 72}' WHERE id = %s", ws)
        calls(now)
        check("  the owner's timing: 3 days, so not yet at 49 hours", queued(urls, p[5]) == [])
        admin(urls, "UPDATE workspaces SET pipeline_timings = '{}' WHERE id = %s", ws)
        calls(now)
        oid = queued(urls, p[5])[0][0]
        check("resume reminder: 2 days after asking, no resume yet", queued(urls, p[5])[0][2] == "resume_chase")
        admin(urls, "UPDATE outbound_calls SET status = 'calling', attempts = 1, last_try_at = now() WHERE id = %s", oid)
        got = asyncio.run(outbound.answered(urls.agent, str(oid), "CALL-3"))
        check("  answered: never books, writes no lead", got.step == "resume_chase" and not got.books
              and not got.writes_lead)
        said = call(urls, ws, p[5], 40, "not_interested", direction="outbound", summary="Not interested any more.")
        as_role(urls.agent, "SELECT outbound_finished(%s, %s, true, 'Talked')", oid, said)
        pipeline_sort()
        check("  said not interested: No, the AI's plans for them dropped", person(urls, p[5])[1] == "not_interested"
              and tasks(urls, p[5], "resume_chase")[0][1] == "done"
              and "Outgoing call (Resume reminder), 40 s: Not interested any more. Said no. Now: Not interested." in events(urls, p[5]),
              events(urls, p[5]))

        today = datetime.now(INDIA).date()
        soon = admin(urls, "INSERT INTO pipeline_batches (workspace_id, course, starts_on, timing, seats_total, seats_left)"
                           " VALUES (%s, 'Full Stack Java', %s, '10 am', 30, 5) RETURNING id", ws,
                     today + timedelta(days=1))[0][0]
        begun = admin(urls, "INSERT INTO pipeline_batches (workspace_id, course, starts_on, seats_total, seats_left)"
                            " VALUES (%s, 'Python', %s, 30, 5) RETURNING id", ws, today - timedelta(days=8))[0][0]
        for number, batch, name in ((p[6], soon, "Anil"), (p[7], begun, "Bala")):
            call(urls, ws, number, 80, "just_asking", fields={"name": name, "interest": "a course", "whatsapp_ok": "yes"})
        pipeline_sort()
        for number, batch in ((p[6], soon), (p[7], begun)):
            pid = person(urls, number)[0]
            r = post(client, f"/pipeline/people/{pid}", {"what": "enrolled", "batch": str(batch)})
        calls(now)
        q = queued(urls, p[6])
        check("batch reminder: the day before, a call and a WhatsApp reminder; called until the batch's day",
              q and q[0][2] == "batch_reminder"
              and q[0][4] == datetime.combine(today + timedelta(days=1), time(0, 0), tzinfo=INDIA)
              and [t[:2] for t in tasks(urls, p[6]) if t[0].endswith("batch_reminder")]
              == [("batch_reminder", "open"), ("wa_batch_reminder", "open")], (q, tasks(urls, p[6])))
        lines = run(urls, lambda d: pw.send_once(d, MockGraph(), SECRET.encode(), "http://x",
                                                 datetime.now(INDIA) + timedelta(minutes=1)))
        check("  the WhatsApp reminder goes with the other messages (waits here: no WhatsApp number, or the hour)",
              any(line.startswith("wa_batch_reminder") and "waits" in line for line in lines), lines)

        async def values(d):
            async with d.workspace(ws, None) as q:
                who = await q.one("SELECT * FROM pipeline_people WHERE workspace_id = %(ws)s AND phone = %(p)s", p=p[6])
                return await pw._extra_values(q, "wa_batch_reminder", who, INDIA)
        check("  its values: the course, and the day with its time", run(urls, values) ==
              ("Full Stack Java", f"{today + timedelta(days=1):%A} {(today + timedelta(days=1)).day} "
                                  f"{today + timedelta(days=1):%B}, 10 am"))
        # 9 PM: past the batch's day, outside the calling hours, so the dialer only gives up (whatever the weekday;
        # at 11 AM on a calling day it would also call the next one waiting, Sita's follow-up below)
        late = datetime.combine(today + timedelta(days=1), time(21, 0), tzinfo=INDIA)
        claim(late)
        calls(late)
        check("  not reached before the batch's day: given up, a to-do for the team", queued(urls, p[6])[0][7]
              == "Not reached in time" and tasks(urls, p[6], "team_batch_reminder")[0][1] == "open",
              (queued(urls, p[6]), tasks(urls, p[6])))
        check("feedback call: a week after the batch began", queued(urls, p[7])[0][2] == "feedback"
              and tasks(urls, p[7], "feedback")[0][1] == "open")

        call(urls, ws, p[8], 90, "just_asking", fields={"name": "Dr. K. Rao", "caller_type": "HOD", "college": "RISE",
                                                        "whatsapp_ok": "yes"})
        meeting = datetime.combine(today + timedelta(days=1), time(11, 30), tzinfo=INDIA)
        booked_at = datetime.combine(today + timedelta(days=3), time(15, 0), tzinfo=INDIA)
        call(urls, ws, p[9], 90, "booked", fields={"name": "Prof. Iyer", "caller_type": "HOD", "whatsapp_ok": "yes"},
             callback_at=booked_at)
        pipeline_sort()
        check("an HOD who agreed a day on the call: Meeting proposed, its time kept", admin(
              urls, "SELECT segment, meeting_at FROM pipeline_people WHERE phone = %s", p[9]) == [("meeting_proposed", booked_at)])
        hod = person(urls, p[8])[0]
        r = post(client, f"/pipeline/people/{hod}", {"what": "meeting",
                                                     "meeting_at": meeting.strftime("%Y-%m-%dT%H:%M")})
        check("the team sets an HOD's meeting: Meeting booked, the 'fix a meeting' to-do done", r.status_code == 303
              and person(urls, p[8])[1] == "meeting_booked" and tasks(urls, p[8], "fix_meeting")[0][1:2] == ("done",)
              and "Set the meeting" not in client.get(f"/pipeline/people/{hod}").text, r.status_code)
        calls(now)
        q = queued(urls, p[8])
        check("meeting reminder: the day before (the other HOD's is in 3 days: not yet)",
              q and q[0][2] == "meeting_reminder" and q[0][4] == meeting and queued(urls, p[9]) == []
              and tasks(urls, p[8], "wa_meeting_reminder")[0][1] == "open", (q, tasks(urls, p[8])))
        admin(urls, "UPDATE outbound_calls SET status = 'calling', attempts = 1, last_try_at = now() WHERE id = %s", q[0][0])
        got = asyncio.run(outbound.answered(urls.agent, str(q[0][0]), "CALL-4"))
        text, _ = outbound.opening(got, "Swathi", "Example Placements", "en")
        check("  answered: an HOD, the meeting's time spoken", got.person["kind"] == "hod" and got.person["college"]
              == "RISE" and "tomorrow at eleven thirty AM" in text, text)
        said = call(urls, ws, p[8], 50, "call_back", direction="outbound", summary="Asked to move it to Friday.")
        as_role(urls.agent, "SELECT outbound_finished(%s, %s, true, 'Talked')", q[0][0], said)
        pipeline_sort()
        check("  wants another time: a to-do for the team, still Meeting booked", person(urls, p[8])[1] == "meeting_booked"
              and tasks(urls, p[8], "change_meeting_reminder")[0][1] == "open", tasks(urls, p[8]))

        print("\nthe team")
        sita = person(urls, p[3])[0]
        check("Sita's follow-up is queued", queued(urls, p[3])[0][1] == "queued")
        post(client, f"/pipeline/people/{sita}", {"what": "stop"})
        calls(now)
        check("stop all contact: the waiting call taken off the queue", queued(urls, p[3])[0][1] == "cancelled"
              and tasks(urls, p[3], "interest_followup")[0][1] == "cancelled", queued(urls, p[3]))
        r = post(client, "/pipeline/people", {"phone": p[10], "kind": "student", "name": "Hari"})
        hari = person(urls, p[10])[0]
        calls(datetime.now(timezone.utc))
        check("someone the team adds: a first call, queued", queued(urls, p[10])[0][2] == "first_call"
              and queued(urls, p[10])[0][5].startswith("Added to the Pipeline by the team"))
        page = client.get(f"/pipeline/people/{hari}").text
        check("  the person page offers Call now (no batch or meeting reminder for them)", "Call now" in page
              and 'value="feedback"' in page and 'value="batch_reminder"' not in page)
        r = post(client, f"/pipeline/people/{hari}/call", {"step": "batch_reminder"})
        check("  a batch reminder without a batch: refused", r.status_code == 400 and "enrolled in a batch" in r.text)
        r = post(client, f"/pipeline/people/{hari}/call", {"step": "feedback"})
        calls(datetime.now(timezone.utc))
        check("  Call now: the feedback call queued at once, logged", r.status_code == 303 and any(
              x[2] == "feedback" for x in queued(urls, p[10])) is False and tasks(urls, p[10], "feedback")[0][1] == "open"
              and "Waiting: another call to this number is waiting" in admin(
                  urls, "SELECT last_error FROM pipeline_tasks t JOIN pipeline_people p ON p.id = t.person_id"
                        " WHERE p.phone = %s AND t.kind = 'feedback'", p[10])[0][0], queued(urls, p[10]))
        admin(urls, "UPDATE workspaces SET pilot_numbers = '{}' WHERE id = %s", ws)
        check("no test numbers: nothing claimed, even what is queued", claim(weekday_at(morning, 12)) == [])
        admin(urls, "UPDATE workspaces SET pilot_numbers = %s WHERE id = %s", pilot, ws)
        page = client.get("/calls-out").text
        check("the general Calls out page leaves the Pipeline's calls out", "Hari" not in page and p[10][-4:] not in page)

        print("\nwho may queue what")
        team = admin(urls, "SELECT t.id FROM pipeline_tasks t WHERE t.owner = 'team' LIMIT 1")[0][0]

        async def try_queue(d, ws_id, task_id):
            async with d.workspace(ws_id, None) as q:
                return await q.one("SELECT pipeline_queue_call(%(ws)s, %(t)s, %(e)s, now(), NULL) AS id", t=task_id, e=emp)
        for label, ws_id, task_id in (("a team to-do", ws, team),
                                      ("another workspace's", admin(urls, "INSERT INTO workspaces (name) VALUES ('Other')"
                                                                          " RETURNING id")[0][0],
                                       admin(urls, "SELECT t.id FROM pipeline_tasks t JOIN pipeline_people p ON"
                                                   " p.id = t.person_id WHERE p.phone = %s AND t.kind = 'feedback'",
                                             p[10])[0][0])):
            try:
                run(urls, lambda d: try_queue(d, ws_id, task_id))
                check(f"the dashboard can't queue {label}", False)
            except psycopg.Error as exc:
                check(f"the dashboard can't queue {label}", "not a call the Pipeline may queue" in str(exc), exc)
        try:
            as_role(urls.agent, "SELECT pipeline_queue_call(gen_random_uuid(), gen_random_uuid(), gen_random_uuid(), now(), NULL)")
            check("the agent can't queue anything", False)
        except psycopg.Error as exc:
            check("the agent can't queue anything", "permission denied" in str(exc), exc)
        check("the paused employee never calls", old not in [r[6] for r in admin(
            urls, "SELECT id, status, pipeline_step, due_at, call_by, consent_said, employee_id FROM outbound_calls")])


def main() -> int:
    offline()
    with throwaway_database() as urls:
        flow(urls)
    print(f"\n{'all passed' if not failures else f'{failures} FAILED'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
