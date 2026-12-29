"""The Pipeline, part 2 (26 Dec 2026, the MayInKrish pilot): every call sorted into a list, each person's timeline,
the to-dos and the 9 AM summary.

Offline first: the sorting rule on its own (under 30 seconds, a student yes / unclear / no, a college HOD, a fee
question, no WhatsApp, a wrong number, asked not to be called, someone further along kept where they are).

Then against a throwaway database: calls written as the phone agent writes them are sorted by the worker, each once
(a call with no number noted and skipped, calls from before the Pipeline was on and other workspaces' left alone);
the pages show the lists, a person's summary, timeline and to-dos; the team marks enrolled (with a batch), marks no,
stops all contact (onto the do-not-call list), adds notes and to-dos and ticks them off; people are added by hand
only from the test numbers while there are any; the owner's 9 AM email goes once; another workspace sees nothing.

No network, no API key, no paid request. Needs the laptop's Postgres (dev/compose.yaml).

    python test_pipeline_people.py
"""

import asyncio
import json
import re
import sys
import uuid
import warnings
from dataclasses import replace
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

import psycopg

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import pipeline  # noqa: E402
from dashboard.db import Database  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import post, settings, sign_in  # noqa: E402

failures = 0
INDIA = ZoneInfo("Asia/Kolkata")
NOW = datetime(2026, 12, 26, 11, 0, tzinfo=INDIA)


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:300]}" if detail != "" and not ok else ""))


def facts(duration=45, outcome="", fields=None, said="", opted=False, callback_at=None) -> pipeline.CallFacts:
    return pipeline.CallFacts("inbound", duration, outcome, "A call.", fields or {}, said, opted, callback_at, NOW)


def kinds(d: pipeline.Decision) -> list[tuple[str, str]]:
    return [(t.kind, t.owner) for t in d.tasks]


def offline() -> None:
    print("the sorting rule")
    decide = pipeline.decide
    d = decide(facts(12), None, NOW, INDIA, False)
    check("under 30 seconds: Call again, the AI calls back once, tomorrow at 10 am",
          d.segment == "contact_attempted" and kinds(d) == [("short_callback", "ai")]
          and d.tasks[0].due_at == datetime(2026, 12, 27, 10, 0, tzinfo=INDIA), (d.segment, kinds(d)))
    d = decide(facts(12), None, NOW, INDIA, False, (), 15)
    check("  P5: the owner's hour for it (3 pm)", d.tasks[0].due_at == datetime(2026, 12, 27, 15, 0, tzinfo=INDIA))
    check("  the timings: the owner's in range, else Callvilo's", pipeline.timings(
          {"call_again_hour": 15, "interest_followup_hours": 2, "resume_chase_hours": True, "feedback_days": "9"})
          == {"call_again_hour": 15, "interest_followup_hours": 24, "resume_chase_hours": 48, "feedback_days": 7})
    d = decide(facts(12), {"segment": "decision_pending", "kind": "student"}, NOW, INDIA, False)
    check("  a short call from someone deciding: no call back planned (that step is for Contact attempted)",
          d.segment == "decision_pending" and not d.tasks, (d.segment, kinds(d)))
    check("  each step and its lists", pipeline.step_fits("resume_chase", "resume_pending")
          and not pipeline.step_fits("resume_chase", "interested") and pipeline.step_fits("agreed_callback", "qualified"))
    d = decide(facts(9), {"segment": "contact_attempted", "kind": "student"}, NOW, INDIA, True)
    check("  short again after the call back: No response, nothing more", d.segment == "lost" and not d.tasks)
    d = decide(facts(9), {"segment": "contact_attempted", "kind": "student"}, NOW, INDIA, False)
    check("  short again before the call back: still Call again (one call back, not two)",
          d.segment == "contact_attempted" and kinds(d) == [("short_callback", "ai")])
    d = decide(facts(8), {"segment": "interested", "kind": "student"}, NOW, INDIA, False)
    check("  someone Interested who calls briefly stays Interested, no call back", d.segment == "interested" and not d.tasks)
    d = decide(facts(200, "closed"), None, NOW, INDIA, False)
    check("  the line closed (they never talked to the AI): Call again too", d.segment == "contact_attempted")
    six = datetime(2026, 12, 26, 18, 0, tzinfo=INDIA)
    d = decide(facts(14, "call_back", callback_at=six), None, NOW, INDIA, False)
    check("28 Dec: 'not now, call me at six': the AI calls back at six (not tomorrow at 10), on Call again",
          d.segment == "contact_attempted" and kinds(d) == [("agreed_callback", "ai")] and d.tasks[0].due_at == six
          and "short_callback" in d.cancel, (d.segment, kinds(d)))
    d = decide(facts(14, "call_back", callback_at=NOW - timedelta(hours=1)), None, NOW, INDIA, False)
    check("  a time already gone: no call back planned for it (the 30-second rule as before)",
          kinds(d) == [("short_callback", "ai")], kinds(d))
    d = decide(facts(60, "call_back", callback_at=six), {"segment": "new", "kind": "student", "no_contact": True},
               NOW, INDIA, False)
    check("  someone who asked not to be contacted: never", not any(k == "agreed_callback" for k, _ in kinds(d)), kinds(d))

    d = decide(facts(60, "call_back", {"caller_type": "College student", "interest": "Java course",
                                       "whatsapp_ok": "yes"}, "What is the fee for this?", callback_at=NOW), None,
               NOW, INDIA, False)
    check("a student who wants a course: Interested; brochure + resume by the AI; the fee and the call back for the team",
          d.segment == "interested" and d.kind == "student"
          and kinds(d) == [("price_callback", "team"), ("call_back", "team"), ("ask_resume", "ai")], kinds(d))
    pr = {t.kind: (t.priority, t.reason) for t in d.tasks if t.owner == "team"}
    check("  P4: the team's to-dos get a priority and a reason: the fee high, the call back medium",
          pr == {"price_callback": ("high", "Asked about the fee: only the team talks about fees"),
                 "call_back": ("medium", "A call back agreed on the call")}, pr)
    hot = {"caller_type": "College student", "interest": "Java course", "interest_level": "Hot: ready to join"}
    d = decide(facts(60, "call_back", hot, callback_at=NOW), None, NOW, INDIA, False)
    t = next(t for t in d.tasks if t.kind == "call_back")
    check("  a hot caller's call back is high, and says why", (t.priority, t.reason)
          == ("high", "A call back agreed on the call; Interest: hot"), (t.priority, t.reason))
    d = decide(facts(60, "call_back", hot | {"interest_level": "cold, not sure"}, callback_at=NOW), None, NOW, INDIA,
               False)
    t = next(t for t in d.tasks if t.kind == "call_back")
    check("  a cold one's is low", t.priority == "low" and t.reason.endswith("Interest: cold"), (t.priority, t.reason))
    backfill = (Path(__file__).parent / "dashboard/migrations/0070_pipeline_task_priority_backfill.sql").read_text()
    check("  P6: the backfill (0070) gives the same priority and reason as TASK_PRIORITY", {
          k: (p, r) for k, p, r in re.findall(r"\('(\w+)', '(\w+)', '([^']+)'\)", backfill)} == pipeline.TASK_PRIORITY)
    check("  the interest level read from what was noted", [pipeline.interest_level({"interest_level": x}) for x in
          ("Warm", "  hot!", "Lukewarm", "", None)] == ["warm", "hot", "", "", ""])
    d = decide(facts(60, "just_asking", {"handoff_reason": "Wants to talk to a counsellor about the batch"}), None,
               NOW, INDIA, False)
    t = next((t for t in d.tasks if t.kind == "handoff"), None)
    check("  why a person is needed: a high to-do for the team of its own, with the reason", t is not None
          and t.owner == "team" and t.priority == "high" and t.title.startswith("Talk to them: Wants to talk")
          and t.reason.startswith("Why a person is needed: "), kinds(d))
    d = decide(facts(60, "just_asking", {"handoff_reason": "Fee details"}, "What is the fee?"), None, NOW, INDIA, False)
    check("  with a fee question: the reason goes on the fee to-do, no second to-do", not any(
          t.kind == "handoff" for t in d.tasks) and next(t for t in d.tasks if t.kind == "price_callback").reason
          == "Asked about the fee. Why a person is needed: Fee details", kinds(d))
    d = decide(facts(50, "not_interested", {"handoff_reason": "Angry"}), None, NOW, INDIA, False)
    check("  a no: no handoff to-do", not d.tasks, kinds(d))
    d = decide(facts(60, "just_asking"), None, NOW, INDIA, False)
    check("a student who didn't say yes or no: Waiting for reply, the brochure with YES / NO",
          d.segment == "decision_pending" and kinds(d) == [("send_brochure", "ai")], kinds(d))
    d = decide(facts(60, "just_asking", {"whatsapp_ok": "No, I don't use WhatsApp"}), None, NOW, INDIA, False)
    check("  no WhatsApp: the team follows up by phone instead", kinds(d) == [("follow_up_phone", "team")], kinds(d))
    d = decide(facts(60, "just_asking"), {"segment": "resume_received", "kind": "student"}, NOW, INDIA, False)
    check("  someone who sent their resume is never moved back", d.segment == "resume_received" and not d.tasks)
    d = decide(facts(50, "not_interested"), {"segment": "decision_pending", "kind": "student"}, NOW, INDIA, False)
    check("a student who said no: No, the AI's plans cancelled", d.segment == "not_interested" and d.cancel_ai and not d.tasks)
    d = decide(facts(50, "", {"interest": "వద్దు"}), None, NOW, INDIA, False)
    check("  'వద్దు' (don't want) is a no too", d.segment == "not_interested")
    check("a fee question in Telugu (ఫీజులు has ఫీజు)", pipeline.asked_price("ఫీజులు ఎంత?")
          and not pipeline.asked_price("ఎంత మంది students ఉన్నారు?") and not pipeline.asked_price("coffee"))

    d = decide(facts(70, "booked", {"caller_type": "HOD, ECE department", "college": "RISE"}, callback_at=NOW),
               None, NOW, INDIA, False)
    check("an HOD who agreed a meeting: Meeting proposed; the team confirms, the AI sends the college brochure",
          d.kind == "hod" and d.segment == "meeting_proposed"
          and kinds(d) == [("confirm_meeting", "team"), ("send_college_brochure", "ai")], kinds(d))
    d = decide(facts(70, "just_asking", {"caller_type": "Placement officer"}), None, NOW, INDIA, False)
    check("  interested, no meeting yet: HOD yes; the team fixes one", d.segment == "college_interested"
          and kinds(d) == [("fix_meeting", "team"), ("send_college_brochure", "ai")], kinds(d))
    d = decide(facts(70, "not_interested", {"caller_type": "HOD"}), None, NOW, INDIA, False)
    check("  said no: HOD no", d.segment == "college_not_interested" and d.cancel_ai)
    check("'a college student' is a student, not an HOD",
          pipeline.kind_of({"caller_type": "college student"}, "") == "student")

    d = decide(facts(40, "wrong_number"), None, NOW, INDIA, False)
    check("a wrong number: Wrong number", d.segment == "wrong_number" and not d.tasks)
    d = decide(facts(40, "call_back", {"interest": "Java"}, opted=True), None, NOW, INDIA, False)
    check("asked not to be called: No and no contact, whatever else they said", d.segment == "not_interested" and d.no_contact
          and not d.tasks)
    d = decide(facts(15), {"segment": "new", "kind": "student", "no_contact": True}, NOW, INDIA, False)
    check("no contact: no call back planned", d.segment == "contact_attempted" and not d.tasks)

    s = pipeline.overall_summary({"kind": "student", "name": "Ravi", "college": "QIS", "branch": "ECE",
                                  "year_of_passing": "2026", "interest": "Java course", "segment": "interested",
                                  "no_contact": False}, "Incoming call, 45 s: wants Java.", "Send the brochure")
    check("the overall summary: who, what they want, where they are, the latest and the next step",
          s == "Student: Ravi, QIS, ECE, passing 2026. Wants: Java course. Now: Interested. Latest: Incoming call, "
               "45 s: wants Java. Next: Send the brochure.", s)


def lifecycle_checks() -> None:
    print("\n29 Dec: a lifecycle for students and one for colleges, who they are, and flags")
    decide = pipeline.decide
    d = decide(facts(12, fields={"caller_type": "HOD"}), None, NOW, INDIA, False)
    check("a college contact's short call: Contacted, the AI calls back once", d.segment == "college_contacted"
          and kinds(d) == [("short_callback", "ai")], (d.segment, kinds(d)))
    d = decide(facts(9), {"segment": "college_contacted", "kind": "hod"}, NOW, INDIA, True)
    check("  short again after the call back: Follow-up later", d.segment == "follow_up_later" and not d.tasks)
    d = decide(facts(60, fields={"caller_type": "HOD"}), {"segment": "proposal", "kind": "hod"}, NOW, INDIA, False)
    check("  a college further along (a proposal) stays there on a yes", d.segment == "proposal", d.segment)
    d = decide(replace(facts(60, "booked", {"caller_type": "HOD"}), booked_in_calendar=True),
               {"segment": "meeting_proposed", "kind": "hod"}, NOW, INDIA, False)
    check("  booked on the call into the Google Calendar: Meeting booked", d.segment == "meeting_booked", d.segment)
    d = decide(facts(60, "not_interested", {"caller_type": "principal"}), None, NOW, INDIA, False)
    check("  a college that says no: the colleges' Not interested", d.segment == "college_not_interested")
    d = decide(facts(60, fields={"interest": "Python"}), {"segment": "qualified", "kind": "student"}, NOW, INDIA, False)
    check("a student Qualified who calls again keeps the list", d.segment == "qualified", d.segment)
    d = decide(facts(60), {"segment": "resume_pending", "kind": "student"}, NOW, INDIA, False)
    check("  an unclear call never moves Resume pending back", d.segment == "resume_pending", d.segment)
    check("each list on one side: a student's Contact attempted is a college's Contacted",
          pipeline.list_for("hod", "contact_attempted") == "college_contacted"
          and pipeline.list_for("student", "college_new") == "new"
          and pipeline.list_for("student", "meeting_booked") == "interested"
          and pipeline.list_for("hod", "wrong_number") == "wrong_number")
    check("every list has a label and a side", set(pipeline.STUDENT_LISTS + pipeline.COLLEGE_LISTS + ("wrong_number",))
          == set(pipeline.SEGMENTS) and all(pipeline.SEGMENTS[k][1] == "hod" for k in pipeline.COLLEGE_LISTS))
    ct = pipeline.contact_type_of
    check("who they are, from the call: a parent, a job seeker, a working professional",
          (ct({"caller_type": "Parent of a student"}, "student"), ct({"caller_type": "fresher"}, "student"),
           ct({"caller_type": "working, wants a job change"}, "student"))
          == ("parent", "job_seeker", "working_professional"))
    check("  a college contact is College; a student never is", ct({"caller_type": "HOD"}, "hod") == "college"
          and ct({"caller_type": "principal"}, "student") == "student")
    check("  nothing said: as before, else from their kind", ct({}, "student", "parent") == "parent"
          and ct({}, "hod", "parent") == "college" and ct({}, "student") == "student")
    check("flags from what is open: Call again, Fee enquiry, WhatsApp pending",
          pipeline.flags(["short_callback", "price_callback", "send_course", "ask_resume"], "contact_attempted", False)
          == [("call_again", "Call again"), ("fee_enquiry", "Fee enquiry"), ("whatsapp_pending", "WhatsApp pending")])
    check("  Waiting for reply: the brochure went and they haven't decided",
          pipeline.flags([], "decision_pending", True) == [("waiting_reply", "Waiting for reply")]
          and pipeline.flags([], "decision_pending", False) == [] and pipeline.flags([], "interested", True) == [])
    check("  a call back they agreed: Callback scheduled",
          pipeline.flags(["agreed_callback", "call_back"], "interested", False)
          == [("callback_scheduled", "Callback scheduled")])
    print("\n29 Dec, part 2: what was said decides the list, not the call's length")
    d = decide(facts(18, "not_interested"), None, NOW, INDIA, False)
    check("an 18-second clear no: Not interested, no call back", d.segment == "not_interested" and not d.tasks
          and d.cancel_ai, (d.segment, kinds(d)))
    d = decide(facts(20, fields={"interest": "Python course", "whatsapp_ok": "yes"}), None, NOW, INDIA, False,
               ("Python and Data Analytics",))
    check("  20 seconds naming the course they want: Interested, its details sent", d.segment == "interested"
          and ("send_course", "ai") in kinds(d) and ("short_callback", "ai") not in kinds(d), (d.segment, kinds(d)))
    d = decide(facts(15, fields={"caller_type": "student"}), None, NOW, INDIA, False)
    check("  15 seconds with nothing useful said: Contact attempted, one call back", d.segment == "contact_attempted"
          and kinds(d) == [("short_callback", "ai")], (d.segment, kinds(d)))
    d = decide(facts(40, "closed"), None, NOW, INDIA, False)
    check("  the line was closed: a contact attempt, however long", d.segment == "contact_attempted")
    d = decide(facts(80, fields={"caller_type": "HOD", "students_count": "120 CSE students"}), None, NOW, INDIA, False)
    check("a college that said what it needs: Requirement identified, the team fixes a meeting",
          d.segment == "requirement_identified" and ("fix_meeting", "team") in kinds(d), (d.segment, kinds(d)))
    d = decide(facts(80, "booked", {"caller_type": "HOD"}, callback_at=NOW), {"segment": "meeting_booked", "kind": "hod"},
               NOW, INDIA, False)
    check("  booked already: another day agreed on a call never moves it back to proposed", d.segment == "meeting_booked")
    d = decide(facts(80, fields={"caller_type": "HOD"}), {"segment": "requirement_identified", "kind": "hod"}, NOW,
               INDIA, False)
    check("  a later call that says less keeps Requirement identified, and no second 'fix a meeting'",
          d.segment == "requirement_identified" and ("fix_meeting", "team") not in kinds(d), kinds(d))
    on = pipeline.onward
    check("automatic steps never move down a list; a no, or a yes after a no, always counts",
          (on("qualified", "interested"), on("interested", "resume_pending"), on("enrolled", "not_interested"),
           on("not_interested", "interested"), on("meeting_booked", "meeting_proposed"))
          == ("qualified", "resume_pending", "not_interested", "interested", "meeting_booked"))
    s = pipeline.overall_summary({"kind": "student", "contact_type": "parent", "name": "Ravi", "segment": "interested",
                                  "no_contact": False}, "", "")
    check("the summary says who they are", s.startswith("Parent: Ravi. Now: Interested."), s)


# ------------------------------------------------------------------ against a database


class Mail:
    enabled = True
    name = "test"

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []

    async def send(self, to: str, subject: str, body: str) -> None:
        self.sent.append((to, subject, body))


def admin(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        cur = conn.execute(sql, args)
        return cur.fetchall() if cur.description else []


def without_bell(html: str) -> str:
    """The page without the header's bell, whose list names whoever was in the news lately."""
    start = html.find('<details class="plx-bell">')
    return html if start < 0 else html[:start] + html[html.index("</details>", start) + len("</details>"):]


def call(urls, ws, number: str, seconds: int, outcome: str = "", *, fields=None, said=(), opted=False,
         direction="inbound", callback_at=None, summary="They asked about training.", at=None) -> uuid.UUID:
    """A call as the phone agent writes it (voice_agent/call_records.py): the call, its turns, the opt-out, the lead."""
    started = at or datetime.now(timezone.utc) - timedelta(seconds=seconds + 5)
    ours = "+918000000000"
    cid = admin(urls, "INSERT INTO calls (workspace_id, provider, provider_call_id, direction, from_number, to_number,"
                      " started_at, ended_at, duration_s, summary, outcome) VALUES (%s, 'vobiz', %s, %s, %s, %s, %s, %s,"
                      " %s, %s, %s) RETURNING id",
                ws, uuid.uuid4().hex, direction, number, ours,  # the person is From both ways (voice_agent/telephony.py)
                started, started + timedelta(seconds=seconds), seconds,
                summary, outcome)[0][0]
    for n, text in enumerate(said):
        admin(urls, "INSERT INTO transcript_turns (workspace_id, call_id, n, speaker, text) VALUES (%s, %s, %s,"
                    " 'caller', %s)", ws, cid, n, text)
    if opted:
        admin(urls, "INSERT INTO do_not_call (workspace_id, number, source, call_id) VALUES (%s, %s, 'caller', %s)",
              ws, number, cid)
    if fields is not None:
        admin(urls, "INSERT INTO leads (workspace_id, call_id, caller_number, fields, outcome, callback_at)"
                    " VALUES (%s, %s, %s, %s, %s, %s)", ws, cid, number, json.dumps(fields), outcome, callback_at)
    return cid


def sort(urls) -> list[str]:
    async def run():
        db = Database(urls.dashboard)
        await db.open()
        try:
            return await pipeline.sort_once(db, datetime.now(INDIA))
        finally:
            await db.close()
    return asyncio.run(run())


def daily(urls, mail, now) -> int:
    async def run():
        db = Database(urls.dashboard)
        await db.open()
        try:
            return await pipeline.daily_once(db, mail, now)
        finally:
            await db.close()
    return asyncio.run(run())


def person(urls, number: str):
    rows = admin(urls, "SELECT id, segment, kind, name, college, no_contact, summary FROM pipeline_people"
                       " WHERE phone = %s", number)
    return rows[0] if rows else None


def tasks(urls, pid) -> list[tuple[str, str, str]]:
    return admin(urls, "SELECT kind, owner, status FROM pipeline_tasks WHERE person_id = %s ORDER BY created_at, kind", pid)


def flow(urls) -> None:
    sender = FakeSender()
    app = create_app(settings(urls.dashboard, NUMBERS="0"), sender=sender, watch_pipeline=False)
    with TestClient(app, follow_redirects=False) as client:
        sign_in(client, sender, "9800000081")
        ws, uid = admin(urls, "SELECT m.workspace_id, m.user_id FROM memberships m JOIN users u ON u.id = m.user_id"
                              " WHERE u.phone = '+919800000081'")[0]
        admin(urls, "UPDATE users SET email = 'owner@example.com' WHERE id = %s", uid)
        admin(urls, "UPDATE workspaces SET name = 'Example Placements', pipeline = false, pipeline_since = NULL"
                    " WHERE id = %s", ws)  # switched off (./deploy.sh pipeline off): new workspaces start with it on

        print("\nbefore the Pipeline is on")
        early = call(urls, ws, "+919800000199", 50, "just_asking", fields={})
        check("its pages: back to Overview", client.get("/pipeline").headers.get("location") == "/"
              and client.get("/pipeline/people").headers.get("location") == "/")
        check("no call sorted", sort(urls) == [] and person(urls, "+919800000199") is None)
        admin(urls, "UPDATE workspaces SET pipeline = true, pipeline_since = now() WHERE id = %s", ws)
        check("switched on: a call from before stays unsorted", sort(urls) == [])

        other = admin(urls, "INSERT INTO workspaces (name, pipeline, pipeline_since) VALUES ('Another', false, NULL)"
                            " RETURNING id")[0][0]
        call(urls, other, "+919800000188", 50, "just_asking", fields={})

        print("\ncalls sorted")
        ravi = call(urls, ws, "+919800000101", 45, "call_back", said=("Hello", "What is the fee for Java?"),
                    fields={"name": "Ravi", "caller_type": "Student", "college": "QIS College", "branch": "ECE",
                            "year_of_passing": "2026", "interest": "Full Stack Java", "whatsapp_ok": "yes"},
                    callback_at=datetime.now(timezone.utc) + timedelta(days=1),
                    summary="Ravi, an ECE student, wants Full Stack Java and asked the fee.")
        call(urls, ws, "+919800000102", 12, summary="")
        call(urls, ws, "+919800000103", 70, "booked", fields={"name": "Dr. Rao", "caller_type": "HOD, ECE",
                                                              "college": "RISE", "students_count": "120"},
             callback_at=datetime.now(timezone.utc) + timedelta(days=2), summary="The ECE HOD booked a meeting.")
        call(urls, ws, "+919800000104", 50, "just_asking", fields={"name": "Sita"}, summary="Sita asked about courses.")
        call(urls, ws, "+919800000105", 40, "call_back", fields={"name": "Kiran", "interest": "CAD"}, opted=True)
        call(urls, ws, "+919800000106", 35, "wrong_number")
        blank = call(urls, ws, "", 60, "just_asking")
        lines = sort(urls)
        check("seven calls sorted, the other workspace's and the early one left alone", len(lines) == 7
              and person(urls, "+919800000188") is None and person(urls, "+919800000199") is None, lines)
        check("  each once: nothing more to sort", sort(urls) == [])
        check("  the call with no number: noted as skipped", admin(
              urls, "SELECT kind FROM pipeline_events WHERE call_id = %s", blank) == [("skipped",)])

        p = person(urls, "+919800000101")
        check("Ravi: Interested, a student, his details kept", p[1:5] == ("interested", "student", "Ravi", "QIS College"), p)
        check("  the AI asks for his resume and calls back at the time he asked (28 Dec); the team calls about the fee",
              sorted(tasks(urls, p[0])) == [("agreed_callback", "ai", "open"), ("ask_resume", "ai", "open"),
                                            ("price_callback", "team", "open")], tasks(urls, p[0]))
        check("  his summary", p[6].startswith("Student: Ravi, QIS College, ECE, passing 2026. Wants: Full Stack Java."
                                               " Now: Interested. Latest: Incoming call, 45 s:"), p[6])
        short = person(urls, "+919800000102")
        check("the 12-second call: Call again, the AI's call back planned", short[1] == "contact_attempted"
              and tasks(urls, short[0]) == [("short_callback", "ai", "open")])
        hod = person(urls, "+919800000103")
        check("the HOD: Meeting proposed; the team confirms, the AI sends the college brochure", hod[1:3] ==
              ("meeting_proposed", "hod") and sorted(tasks(urls, hod[0])) == [("confirm_meeting", "team", "open"),
                                                                         ("send_college_brochure", "ai", "open")])
        sita = person(urls, "+919800000104")
        check("Sita, neither yes nor no: Waiting for reply, the brochure planned", sita[1] == "decision_pending"
              and tasks(urls, sita[0]) == [("send_brochure", "ai", "open")])
        kiran = person(urls, "+919800000105")
        check("Kiran asked not to be called: No, no contact, nothing planned", kiran[1] == "not_interested" and kiran[5]
              and tasks(urls, kiran[0]) == [])
        check("the wrong number: Wrong number", person(urls, "+919800000106")[1] == "wrong_number")

        print("\nlater calls")
        call(urls, ws, "+919800000104", 55, "not_interested", fields={"name": "Sita"}, summary="Sita said no.")
        call(urls, ws, "+919800000102", 8)
        sort(urls)
        check("Sita says no: No, her brochure cancelled", person(urls, "+919800000104")[1] == "not_interested"
              and tasks(urls, sita[0]) == [("send_brochure", "ai", "cancelled")])
        check("a second short call before the call back: still one call back, still Call again",
              person(urls, "+919800000102")[1] == "contact_attempted"
              and tasks(urls, short[0]) == [("short_callback", "ai", "open")])
        admin(urls, "UPDATE pipeline_tasks SET status = 'done', done_at = now() WHERE person_id = %s", short[0])
        call(urls, ws, "+919800000102", 6)
        sort(urls)
        check("  short again after the call back: No response", person(urls, "+919800000102")[1] == "lost")
        call(urls, ws, "+919800000107", 10)
        sort(urls)
        call(urls, ws, "+919800000107", 90, "just_asking", fields={"name": "Anil"}, direction="outbound")
        sort(urls)
        anil = person(urls, "+919800000107")
        check("a long call after a short one (an outgoing one): the call back cancelled, Waiting for reply",
              anil[1] == "decision_pending" and sorted(tasks(urls, anil[0])) == [("send_brochure", "ai", "open"),
                                                                           ("short_callback", "ai", "cancelled")],
              tasks(urls, anil[0]))
        # 28 Dec 2026: a test call to the owner's phone was filed under our own number (To, on outbound).
        call(urls, ws, "+919800000108", 70, "just_asking", fields={"name": "Parthiv"}, direction="outbound")
        sort(urls)
        check("an outgoing call is filed under the person's number (From), never under ours",
              person(urls, "+919800000108") is not None and person(urls, "+918000000000") is None,
              person(urls, "+918000000000"))

        print("\nnewest decision wins (29 Dec, part 2)")
        call(urls, ws, "+919800000109", 70, "booked", fields={"name": "Gita", "interest": "Java"})
        sort(urls)
        gita = person(urls, "+919800000109")
        admin(urls, "UPDATE pipeline_people SET segment = 'qualified' WHERE id = %s", gita[0])
        admin(urls, "UPDATE pipeline_people SET segment_by = 'team', segment_at = now() WHERE id = %s", gita[0])
        check("a list change is stamped: when, and the team's marked as theirs", admin(
            urls, "SELECT segment_by, segment_at > now() - interval '1 minute' FROM pipeline_people WHERE id = %s",
            gita[0]) == [("team", True)])
        call(urls, ws, "+919800000109", 60, "not_interested", fields={"name": "Gita"}, summary="Not sure now.",
             at=datetime.now(timezone.utc) - timedelta(minutes=10))
        sort(urls)
        check("a call from before the team moved her, sorted late: her list stays, the call on her timeline",
              person(urls, "+919800000109")[1] == "qualified"
              and any("the team moved them after this call; their list stays" in e for (e,) in admin(
                  urls, "SELECT summary FROM pipeline_events WHERE person_id = %s", gita[0])))
        call(urls, ws, "+919800000109", 40, fields={"name": "Gita"}, at=datetime.now(timezone.utc))
        sort(urls)
        check("  a newer unclear call never moves her back", person(urls, "+919800000109")[1] == "qualified")
        call(urls, ws, "+919800000109", 50, "not_interested", fields={"name": "Gita"}, at=datetime.now(timezone.utc))
        sort(urls)
        check("  a newer call that says no: Not interested, stamped as the AI's", person(urls, "+919800000109")[1]
              == "not_interested" and admin(urls, "SELECT segment_by FROM pipeline_people WHERE id = %s", gita[0])
              == [("ai",)])

        print("\nfollow-ups tied to lists (P5)")
        lists = admin(urls, "SELECT pipeline_step_lists()")[0][0]
        check("the database's step lists are pipeline.STEP_LISTS", {k: tuple(v) for k, v in lists.items()}
              == pipeline.STEP_LISTS, lists)
        uma = admin(urls, "INSERT INTO pipeline_people (workspace_id, phone, kind, segment) VALUES (%s, '+919800000141',"
                          " 'student', 'resume_pending') RETURNING id", ws)[0][0]
        for kind in ("resume_chase", "agreed_callback", "ask_resume"):
            admin(urls, "INSERT INTO pipeline_tasks (workspace_id, person_id, kind, title, owner) VALUES (%s, %s, %s,"
                        " 'x', 'ai')", ws, uma, kind)
        admin(urls, "UPDATE pipeline_people SET segment = 'resume_received' WHERE id = %s", uma)
        check("her resume came: the resume reminder cancelled; the call back she asked for and the rest stay",
              sorted(tasks(urls, uma)) == [("agreed_callback", "ai", "open"), ("ask_resume", "ai", "open"),
                                           ("resume_chase", "ai", "cancelled")]
              and admin(urls, "SELECT result FROM pipeline_tasks WHERE person_id = %s AND kind = 'resume_chase'", uma)
              == [("Not needed any more: they moved to another list",)], tasks(urls, uma))
        admin(urls, "INSERT INTO pipeline_tasks (workspace_id, person_id, kind, title, owner) VALUES (%s, %s,"
                    " 'interest_followup', 'x', 'team')", ws, uma)
        admin(urls, "UPDATE pipeline_people SET name = 'Uma' WHERE id = %s", uma)
        check("  the team's to-dos are never touched, nor anything when the list stays",
              ("interest_followup", "team", "open") in tasks(urls, uma))
        admin(urls, "DELETE FROM pipeline_people WHERE id = %s", uma)

        print("\nthe pages")
        text = client.get("/pipeline").text
        check("the Overview: the lists with their counts, the team's to-dos, the AI's plans, the latest",
              "Pipeline" in text and "Interested" in text and "Meeting booked" in text
              and "Asked about the fee" in text and "Send the college brochure" in text
              and "Sita said no." in text, text[:0])
        check("  the Pipeline's tabs", all(t in text for t in ("Overview", "People", "To-do", "Train the AI")))
        text = without_bell(client.get("/pipeline/people?list=interested").text)
        check("People, Interested: Ravi only, his number masked", "Ravi" in text and "Sita" not in text
              and "+919800000101" not in text, text[:0])
        text = without_bell(client.get("/pipeline/people?q=RISE").text)
        check("  search by college finds the HOD", "Dr. Rao" in text and "Ravi" not in text)
        text = client.get(f"/pipeline/people/{p[0]}").text
        check("Ravi's page: summary, to-dos, timeline with the call", "Wants: Full Stack Java" in text
              and "Asked about the fee" in text and f"/conversations/{ravi}" in text, text[:0])
        check("  someone else's person: back to People",
              client.get(f"/pipeline/people/{uuid.uuid4()}").headers.get("location") == "/pipeline/people")
        check("P4: the fee to-do is high priority, with why", admin(
              urls, "SELECT priority, reason FROM pipeline_tasks WHERE person_id = %s AND kind = 'price_callback'", p[0])
              == [("high", "Asked about the fee: only the team talks about fees")])
        check("  on his page and the To-do list: the reason shown", "only the team talks about fees" in text
              and "only the team talks about fees" in client.get("/pipeline/todo").text)
        check("  his page: the team's own steps (Qualified, Lost / inactive)", 'value="qualified"' in text
              and 'value="lost"' in text and "data-confirm=\"Move Ravi to Lost" in text, text[:0])
        text = without_bell(client.get("/pipeline/people?flag=fee_enquiry").text)
        check("People, flag Fee enquiry: Ravi, not Sita", "Ravi" in text and "Sita" not in text, text[:0])
        text = without_bell(client.get("/pipeline/people?who=parent").text)
        check("  who they are, Parent: nobody", "0 people match" in text and "Ravi" not in text, text[:0])
        text = without_bell(client.get("/pipeline/people?level=hot&flag=nonsense&who=x").text)
        check("  interest Hot: nobody noted hot; an unknown flag or type is ignored", "0 people match" in text
              and 'value="hot" selected' in text, text[:0])
        text = client.get(f"/pipeline/people/{hod[0]}").text
        check("the HOD's page: Meeting completed, Proposal, Partnership confirmed, Follow-up later", all(
              f'value="{k}"' in text for k in ("meeting_completed", "proposal", "partnership_confirmed",
                                               "follow_up_later")), text[:0])
        was = person(urls, "+919800000103")[1]
        r = post(client, f"/pipeline/people/{hod[0]}", {"what": "move", "segment": "meeting_completed"})
        check("  Meeting completed: moved, by the team; the meeting to-dos cancelled", r.status_code == 303
              and admin(urls, "SELECT segment, segment_by FROM pipeline_people WHERE id = %s", hod[0])
              == [("meeting_completed", "team")] and not any(k in ("fix_meeting", "confirm_meeting") and st == "open"
                                                             for k, _, st in tasks(urls, hod[0])), tasks(urls, hod[0]))
        r = post(client, f"/pipeline/people/{hod[0]}", {"what": "move", "segment": "qualified"})
        check("  a student's list for a college: refused", r.status_code == 400 and "Pick one of their lists" in r.text)
        post(client, f"/pipeline/people/{hod[0]}", {"what": "move", "segment": was})

        print("\nthe team")
        batch = admin(urls, "INSERT INTO pipeline_batches (workspace_id, course, starts_on, mode) VALUES (%s,"
                            " 'Full Stack Java', %s, 'offline') RETURNING id", ws, date.today() + timedelta(days=10))[0][0]
        r = post(client, f"/pipeline/people/{p[0]}", {"what": "enrolled", "batch": str(batch)})
        check("Mark enrolled, in a batch: Enrolled, the resume ask cancelled", r.status_code == 303
              and admin(urls, "SELECT segment, batch_id FROM pipeline_people WHERE id = %s", p[0]) == [("enrolled", batch)]
              and ("ask_resume", "ai", "cancelled") in tasks(urls, p[0]), r.status_code)
        r = post(client, f"/pipeline/people/{p[0]}", {"what": "note", "note": "Joining on Monday."})
        check("  a note on the timeline, by the team", admin(
              urls, "SELECT count(*) FROM pipeline_events WHERE person_id = %s AND kind = 'team' AND summary ="
                    " 'Note: Joining on Monday.'", p[0])[0][0] == 1)
        fee = admin(urls, "SELECT id FROM pipeline_tasks WHERE person_id = %s AND kind = 'price_callback'", p[0])[0][0]
        r = post(client, f"/pipeline/todo/{fee}", {"note": "Told him: pay after placement", "back": "person"})
        check("  a to-do done, with what came of it, back to his page", r.status_code == 303
              and r.headers["location"].startswith(f"/pipeline/people/{p[0]}")
              and admin(urls, "SELECT status, result FROM pipeline_tasks WHERE id = %s", fee)
              == [("done", "Told him: pay after placement")])
        r = post(client, f"/pipeline/todo/{fee}", {"note": ""})
        check("  not twice", r.status_code == 400 and "done already" in r.text)
        r = post(client, f"/pipeline/people/{p[0]}/task", {"title": "Send the joining kit", "due": "2027-01-04T10:00"})
        check("  a to-do of their own", r.status_code == 303 and admin(
              urls, "SELECT owner, due_at FROM pipeline_tasks WHERE title = 'Send the joining kit'")
              == [("team", datetime(2027, 1, 4, 10, 0, tzinfo=INDIA))])
        r = post(client, f"/pipeline/people/{hod[0]}", {"what": "stop"})
        check("Stop all contact: no contact, on the do-not-call list (by the team), the AI's plans cancelled",
              person(urls, "+919800000103")[5] and admin(urls, "SELECT source FROM do_not_call WHERE number ="
                                                                " '+919800000103'") == [("team",)]
              and ("send_college_brochure", "ai", "cancelled") in tasks(urls, hod[0]))
        r = post(client, f"/pipeline/people/{sita[0]}", {"what": "reopen"})
        check("Open again: Sita back on Interested", person(urls, "+919800000104")[1] == "interested")
        check("  each change in the activity log", admin(
              urls, "SELECT count(*) FROM activity_log WHERE action LIKE 'pipeline.%%'")[0][0] >= 5)

        print("\nadding people, and the test numbers")
        r = post(client, "/pipeline/pilot", {"numbers": "98000 00201\n+91 98000 00202\nnot a number"})
        check("test numbers saved; what wasn't a number said", r.status_code == 303 and "bad=not+a+number" in
              r.headers["location"] and admin(urls, "SELECT pilot_numbers FROM workspaces WHERE id = %s", ws)
              == [(["+919800000201", "+919800000202"],)], r.headers.get("location"))
        r = post(client, "/pipeline/people", {"phone": "9800000301", "name": "Not a tester", "kind": "student"})
        check("adding a number not on the test list: refused", r.status_code == 400 and "test numbers" in r.text
              and person(urls, "+919800000301") is None)
        r = post(client, "/pipeline/people", {"phone": "9800000201", "name": "Principal Reddy", "kind": "hod",
                                              "college": "VR College"})
        added = person(urls, "+919800000201")
        check("a test number added (an HOD): New college contact, the AI's first call planned", r.status_code == 303
              and added and added[1:3] == ("college_new", "hod") and tasks(urls, added[0]) == [("first_call", "ai", "open")], added)
        r = post(client, "/pipeline/people", {"phone": "9800000201", "name": "Again"})
        check("  not twice", r.status_code == 400 and "on the list already" in r.text)
        admin(urls, "UPDATE workspaces SET pilot_numbers = '{}' WHERE id = %s", ws)
        admin(urls, "INSERT INTO do_not_call (workspace_id, number, source) VALUES (%s, '+919800000304', 'caller')", ws)
        r = post(client, "/pipeline/people", {"phone": "9800000304", "name": "Rao"})
        check("  a number that asked not to be called: refused", r.status_code == 400 and "asked not to be called"
              in r.text and person(urls, "+919800000304") is None, (r.status_code, r.text.split('role="alert">', 1)[-1][:120]))

        print("\nthe 9 AM summary")
        mail = Mail()
        check("before 9 AM: not sent", daily(urls, mail, NOW.replace(hour=8, minute=30) + timedelta(days=1)) == 0)
        tomorrow = datetime.now(INDIA).replace(hour=9, minute=30) + timedelta(days=1)
        check("from 9 AM: sent to the owner, once", daily(urls, mail, tomorrow) == 1 and daily(urls, mail, tomorrow) == 0
              and mail.sent[0][0] == "owner@example.com", mail.sent)
        subject, body = mail.sent[0][1:]
        check("  yesterday's calls, the lists, the team's to-dos", subject.startswith("Example Placements daily: ")
              and "Students: Interested 1" in body and "Colleges: New college contact 1, Meeting proposed 1" in body
              and "Your to-do list" in body and "Send the joining kit" in body, body)
        check("  P4: the flags counted, the team's to-dos highest priority first", "\nFlags: " in body
              and "WhatsApp pending" in body, body)

        print("\nanother workspace")
        with psycopg.connect(urls.dashboard, autocommit=False) as conn:
            conn.execute("SELECT set_config('app.workspace_id', %s, true)", (str(other),))
            seen = conn.execute("SELECT (SELECT count(*) FROM pipeline_people), (SELECT count(*) FROM pipeline_events),"
                                " (SELECT count(*) FROM pipeline_tasks)").fetchone()
        check("sees no people, no timeline, no to-dos", seen == (0, 0, 0), seen)


COURSES = ("Full Stack Java", "Python and Data Analytics", "CAD: AutoCAD, CATIA and SolidWorks", "CAE with ANSYS",
           "Embedded Systems and IoT", "PCB Design")


def asked_checks() -> None:
    print("\n28 Dec: the WhatsApp follows what the student asked for")
    p = pipeline
    check("a course's own words, not the common ones",
          p.course_words("Python and Data Analytics") == {"python", "analytics"}
          and p.course_words("CAD: AutoCAD, CATIA and SolidWorks") == {"cad", "autocad", "catia", "solidworks"}
          and p.course_words("Full Stack Java") == {"java"} and p.course_words("PCB Design") == {"pcb"},
          [p.course_words(c) for c in COURSES])
    for said, want in (
            ("నాకు వచ్చి Python కోసం ఏమైనా offer చేయగలుగుతావా?", ["Python and Data Analytics"]),  # the 28 Dec test call
            ("I want python data science", ["Python and Data Analytics"]),
            ("Java and also AutoCAD please", ["Full Stack Java", "CAD: AutoCAD, CATIA and SolidWorks"]),
            ("first PCB, then maybe embedded", ["PCB Design", "Embedded Systems and IoT"]),
            ("javascript? typescript?", []),  # whole words only
            ("what courses do you have", []),
            ("I'm in the design department, data entry", [])):
        got = p.courses_asked(said, COURSES)
        check(f"{said!r} names {want}", got == want, got)
    check("timings: 'batch details' and 'ఎప్పుడు' ask for them; 'good time' doesn't",
          p.asked_timings("WhatsApp-లో message చేయగలుగుతావా batch details-ని?") and p.asked_timings("class ఎప్పుడు?")
          and not p.asked_timings("not a good time now"))
    check("a resume: 'I'll send my resume', 'CV'", p.will_send_resume("I'll send my resume")
          and p.will_send_resume("my CV is ready") and not p.will_send_resume("resumption"))

    def plan(said="", fields=None, outcome="", courses=COURSES):
        return [(t.kind, t.detail) for t in pipeline.decide(facts(60, outcome, {"whatsapp_ok": "yes", **(fields or {})},
                                                                  said), None, NOW, INDIA, False, courses).tasks]
    check("a course named, interest unclear: its details", plan("Python course details please")
          == [("send_course", "Python and Data Analytics")], plan("Python course details please"))
    check("a course and its timings: the batch timings", plan("Java batch timings?")
          == [("send_timings", "Full Stack Java")], plan("Java batch timings?"))
    check("no course named: the course list (the AI offers it on the call)", plan("what do you teach?")
          == [("send_course_list", "")], plan("what do you teach?"))
    three = plan("Java, Python and PCB")
    check("three courses: the first two, one message each", three == [("send_course", "Full Stack Java"),
                                                                     ("send_course", "Python and Data Analytics")], three)
    both = plan("Java and Python", {"interest": "Java course"})
    check("interested, two courses: one course and the resume request (two messages at most)",
          both == [("send_course", "Full Stack Java"), ("ask_resume", "")], both)
    check("'I'll send my resume' without a yes: the resume request too",
          plan("python, I will send my resume") == [("send_course", "Python and Data Analytics"), ("ask_resume", "")])
    check("the course they wanted, from the call's notes, counts too",
          plan("okay", {"interest": "PCB Design course"}) == [("send_course", "PCB Design"), ("ask_resume", "")])
    check("no batches in the workspace: the brochure, as before", plan("Python please", courses=()) == [
          ("send_brochure", "")] and plan("ok", {"interest": "Java"}, courses=()) == [("ask_resume", "")])
    check("said no: nothing", plan("Python", {"interest": "no"}) == [])
    check("no WhatsApp: no messages", [t.kind for t in pipeline.decide(facts(60, "", {"whatsapp_ok": "no"},
          "Python"), None, NOW, INDIA, False, COURSES).tasks] == ["follow_up_phone"])


def main() -> None:
    offline()
    asked_checks()
    lifecycle_checks()
    with throwaway_database() as urls:
        flow(urls)
    print(f"\n{'all passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
