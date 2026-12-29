"""The Pipeline, part 3 (26 Dec 2026, the MayInKrish pilot): WhatsApp after the call.

Offline first: the templates as Meta is asked to make them (buttons in Meta's order, the brochure link's variable),
the parameters of one send, the sending hours, the sample brochure.

Then against a throwaway database, Meta faked (MockGraph): brochures uploaded (PDF only) and served at the
workspace's link (the sample until one is uploaded), the templates sent for review and their approval read back;
after calls, the brochure goes only to test numbers that said yes to WhatsApp, between 9 AM and 8 PM, once approved;
a failing send is tried three times, then left to the team; a YES tap makes them Interested and brings the PDF and
the resume request, NO closes them; a resume sent back is kept, downloadable by the team only; an HOD's "Yes, call
me" gives the team a meeting to fix; each reply is handled once, and the AI chat stays out of it.

No network, no API key, no paid request. Needs the laptop's Postgres (dev/compose.yaml).

    python test_pipeline_whatsapp.py
"""

import asyncio
import json
import sys
import uuid
import warnings
from datetime import date, datetime, timedelta, timezone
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
from dashboard.whatsapp_api import MetaError, MockGraph  # noqa: E402
from dashboard.whatsapp_brain import FakeBrain  # noqa: E402
from dashboard.whatsapp_web import signed_post  # noqa: E402
from test_dashboard_auth import ORIGIN, SECRET, post, settings, sign_in  # noqa: E402
from test_pipeline_people import call  # noqa: E402

failures = 0
INDIA = ZoneInfo("Asia/Kolkata")
APP_SECRET = "0123456789abcdef0123456789abcdef"
PHONE_ID, WABA = "106540352242922", "102290129340398"
BASE = "http://127.0.0.1:8090"
PDF = b"%PDF-1.4\n% a brochure for the test\n%%EOF\n"


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:400]}" if detail != "" and not ok else ""))


def offline() -> None:
    print("the templates")
    body = pw.create_body(pw.STUDENT_BROCHURE, "https://app.callvilo.tech")
    buttons = body["components"][1]["buttons"]
    check("the student brochure: marketing, English, the body with examples for {{1}} and {{2}}",
          body["category"] == "MARKETING" and body["language"] == "en"
          and body["components"][0]["example"] == {"body_text": [["Ravi", "MayInKrish"]]})
    check("  YES and NO together, then the brochure link (Meta wants quick replies side by side)",
          [b["type"] for b in buttons] == ["QUICK_REPLY", "QUICK_REPLY", "URL"]
          and buttons[2]["url"] == "https://app.callvilo.tech/b/{{1}}"
          and buttons[2]["example"] == ["https://app.callvilo.tech/b/Sample0Token0For0Review/students"], buttons)
    check("  never a fee amount, never a promised job", "₹" not in body["components"][0]["text"]
          and "guarantee" not in body["components"][0]["text"].lower())
    check("no template starts or ends with a variable, and none is over 1024 characters",
          all(not t.body.startswith("{{") and not t.body.rstrip().endswith("}}") and len(t.body) <= 1024
              for t in pw.TEMPLATES))
    parts = pw.send_components(pw.STUDENT_BROCHURE, ("Ravi", "MayInKrish"), "TOKEN")
    check("one send: the body's values, the link's end on button 2",
          parts == [{"type": "body", "parameters": [{"type": "text", "text": "Ravi"},
                                                    {"type": "text", "text": "MayInKrish"}]},
                    {"type": "button", "sub_type": "url", "index": "2",
                     "parameters": [{"type": "text", "text": "TOKEN/students"}]}], parts)
    check("  the resume request has only the link: button 0",
          pw.send_components(pw.RESUME_REQUEST, ("Ravi", "M"), "T")[1]["index"] == "0")
    check("the reminders: utility, no buttons", all(t.category == "UTILITY" and not t.brochure and not t.yes
                                                    for t in (pw.BATCH_REMINDER, pw.MEETING_REMINDER)))
    check("greeted by first name; a title with the surname; no name: 'there' / 'Sir/Madam'",
          [pw.greeting_name(n, k) for n, k in (("Sita Devi", "student"), ("Dr. K. Rao", "hod"), ("", "student"),
                                               ("", "hod"))] == ["Sita", "Dr. Rao", "there", "Sir/Madam"])
    at = datetime(2026, 12, 26, 21, 0, tzinfo=INDIA)
    check("hours: not at 9 PM; then 9 AM next day", not pw.in_hours(at, INDIA)
          and pw.next_open(at, INDIA) == datetime(2026, 12, 27, 9, 0, tzinfo=INDIA)
          and pw.next_open(at.replace(hour=7), INDIA) == datetime(2026, 12, 26, 9, 0, tzinfo=INDIA))
    data = pw.sample_brochure("MayInKrish", [{"course": "Full Stack Java", "starts_on": date(2027, 1, 13),
                                              "timing": "10 am", "seats_total": 30, "seats_left": 7},
                                             {"course": "Old batch", "starts_on": date(2026, 12, 1), "timing": "",
                                              "seats_total": 0, "seats_left": 0}], "students", date(2026, 12, 26))
    check("the sample brochure: a PDF, marked SAMPLE, with the batches to come (not the started one)",
          data.startswith(b"%PDF-") and b"SAMPLE BROCHURE" in data and b"Full Stack Java" in data
          and b"7 of 30 seats left" in data and b"Old batch" not in data)


def course_link_checks() -> None:
    print("\n28 Dec (P3): each course's page")
    check("a course's link: its name made safe", pw.course_slug("CAD: AutoCAD, CATIA and SolidWorks")
          == "cad-autocad-catia-and-solidworks" and pw.course_slug("  ") == "course")
    check("Course details / Batch timings open the course's page; the Course list the page of all",
          pw.link_end(pw.COURSE_DETAILS, "T", "Python and Data Analytics") == "T/c-python-and-data-analytics"
          and pw.link_end(pw.BATCH_TIMINGS, "T", "Full Stack Java") == "T/c-full-stack-java"
          and pw.link_end(pw.COURSE_LIST, "T") == "T/courses" and pw.link_end(pw.STUDENT_BROCHURE, "T") == "T/students")
    body = pw.create_body(pw.COURSE_DETAILS, "https://app.callvilo.tech")
    button = body["components"][1]["buttons"][2]
    check("  the button says View course, its example a course's page", button["text"] == "View course"
          and button["example"] == ["https://app.callvilo.tech/b/Sample0Token0For0Review/c-python-and-data-analytics"]
          and "Tap View course for" in pw.COURSE_DETAILS.body, button)
    check("  the Course list's button: View courses", pw.create_body(pw.COURSE_LIST, "https://x")["components"][1]
          ["buttons"][2]["text"] == "View courses" and "Tap View courses" in pw.COURSE_LIST.body)
    parts = pw.send_components(pw.COURSE_DETAILS, ("a", "b", "c", "d"), "TOK", "PCB Design")
    check("  a send: the link ends at that course", parts[1]["parameters"][0]["text"] == "TOK/c-pcb-design", parts)


def wording_checks() -> None:
    print("\n28 Dec (P2): the business's own wording")
    t = pw.COURSE_DETAILS
    check("shown for editing with names, not numbers", pw.editable(t).startswith("Hello {name}, thank you for asking "
          "{business} about {course}.") and "{batch}" in pw.editable(t), pw.editable(t))
    check("  and back, unchanged", pw.from_editable(t, pw.editable(t)) == (t.body, list(t.tokens)))
    body, params = pw.from_editable(t, "Hi {name}!  {business} here: {course} starts soon,\r\n\n\n\nnext batch {batch}. "
                                       "Interested?")
    check("moved placeholders: numbered as they come, the values' order kept; spaces and blank lines tidied",
          body == "Hi {{1}}! {{2}} here: {{3}} starts soon,\n\nnext batch {{4}}. Interested?"
          and params == ["name", "business", "course", "batch"], (body, params))
    body, params = pw.from_editable(t, "Dear student, {business} has {course} for you, {name}. Next batch: {batch}. "
                                       "Reply YES to join.")
    check("  business first: {{1}} is the business", params == ["business", "course", "name", "batch"]
          and pw.in_order(t, ("Ravi", "MK", "Java", "Monday"), params) == ("MK", "Java", "Ravi", "Monday"), params)
    for text, why in (("Hello {name}, about {course}: {batch}. Thanks.", "Keep {business}"),
                      ("Hello {name}, {business}, {course}, {batch}, {fee}. Thanks.", "no {fee}"),
                      ("Hello {name} {name}, {business} {course} {batch} thanks a lot for asking.", "once only"),
                      ("{name}, thank you for asking {business} about {course}, next batch {batch}. Thanks!",
                       "start or end"),
                      ("Thanks for asking {business} about {course}, next batch: {batch}, see you {name}.",
                       "start or end"),
                      ("Hello {{1}}, {business} {course} {batch} thank you so much for asking.", "one brace"),
                      ("Hi {name}, {business}: {course}, {batch} ok.", "mostly placeholders"),
                      ("Hello {name}, {business} {course} {batch} " + "x" * 1100 + " end.", "WhatsApp allows 1024")):
        try:
            pw.from_editable(t, text)
            got = "accepted"
        except pw.Refused as exc:
            got = str(exc)
        check(f"refused, saying why ({why})", why in got, got)
    check("a version's name at Meta carries the version and the workspace",
          pw.version_name("placement_course_list", 3, "b36ca45e-de41-4800-b930-bc0f6e597e0e")
          == "placement_course_list_v3_b36ca4")


# ------------------------------------------------------------------ against a database


def admin(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        cur = conn.execute(sql, args)
        return cur.fetchall() if cur.description else []


class World:
    def __init__(self, urls, client, graph):
        self.urls, self.client, self.graph = urls, client, graph

    def run(self, step):
        async def go():
            database = Database(self.urls.dashboard)
            await database.open()
            try:
                return await step(database)
            finally:
                await database.close()
        return asyncio.run(go())

    def sort(self):
        return self.run(lambda d: pipeline.sort_once(d, datetime.now(INDIA)))

    def send(self, at: datetime):
        return self.run(lambda d: pw.send_once(d, self.graph, SECRET.encode(), BASE, at))

    def replies(self):
        return self.run(lambda d: pw.replies_once(d, self.graph, SECRET.encode(), BASE))

    def check_templates(self):
        return self.run(lambda d: pw.check_templates(d, self.graph, SECRET.encode()))

    def hook(self, message: dict, phone: str, user: str, name: str = "Test"):
        payload = {"object": "whatsapp_business_account", "entry": [{"id": WABA, "changes": [{"field": "messages", "value": {
            "messaging_product": "whatsapp", "metadata": {"display_phone_number": "15550000000", "phone_number_id": PHONE_ID},
            "contacts": [{"profile": {"name": name}, "wa_id": phone.lstrip("+"), "user_id": user}],
            "messages": [{"from": phone.lstrip("+"), "from_user_id": user, "id": f"wamid.IN{uuid.uuid4().hex}",
                          "timestamp": str(int(datetime.now(timezone.utc).timestamp())), **message}]}}]}]}
        body, headers = signed_post(APP_SECRET, payload)
        return self.client.post("/whatsapp/webhook", content=body, headers=headers)

    def status(self, wamid: str, status: str, phone: str, error: dict | None = None):
        """Meta's status webhook for one of our messages."""
        payload = {"object": "whatsapp_business_account", "entry": [{"id": WABA, "changes": [{"field": "messages", "value": {
            "messaging_product": "whatsapp", "metadata": {"display_phone_number": "15550000000", "phone_number_id": PHONE_ID},
            "statuses": [{"id": wamid, "status": status, "recipient_id": phone.lstrip("+"),
                          "timestamp": str(int(datetime.now(timezone.utc).timestamp())),
                          **({"errors": [error]} if error else {})}]}}]}]}
        body, headers = signed_post(APP_SECRET, payload)
        return self.client.post("/whatsapp/webhook", content=body, headers=headers)

    def tap(self, phone: str, user: str, label: str):
        return self.hook({"type": "button", "button": {"text": label, "payload": label},
                          "context": {"from": "15550000000", "id": "wamid.whatever"}}, phone, user)

    def sent(self, what: str) -> list[dict]:
        return [d for w, d in self.graph.sent if w == what]


def person(urls, phone: str):
    rows = admin(urls, "SELECT id, segment, no_contact FROM pipeline_people WHERE phone = %s", phone)
    return rows[0] if rows else None


def tasks(urls, pid) -> list[tuple]:
    return admin(urls, "SELECT kind, owner, status FROM pipeline_tasks WHERE person_id = %s ORDER BY created_at, kind", pid)


def flow(urls) -> None:
    sender, graph = FakeSender(), MockGraph()
    extra = {"META_APP_SECRET": APP_SECRET, "WHATSAPP_VERIFY_TOKEN": "verify-word-for-tests-1234",
             "META_APP_ID": "123456789"}
    app = create_app(settings(urls.dashboard, **extra), sender=sender, graph=graph, brain=FakeBrain(),
                     watch_whatsapp=False, watch_notices=False, watch_pipeline=False)
    with TestClient(app, follow_redirects=False) as client:
        sign_in(client, sender, "9800000091")
        ws = admin(urls, "SELECT m.workspace_id FROM memberships m JOIN users u ON u.id = m.user_id"
                         " WHERE u.phone = '+919800000091'")[0][0]
        admin(urls, "UPDATE workspaces SET name = 'Example Placements', pipeline = true, pipeline_since = now(),"
                    " pilot_numbers = '{+919800000401,+919800000402,+919800000404,+919800000405,+919800000406}'"
                    " WHERE id = %s", ws)
        w = World(urls, client, graph)

        print("\nthe WhatsApp page, no number yet")
        text = client.get("/pipeline/whatsapp").text
        check("the rules, the two brochures (samples), the eight messages not sent for review",
              "No WhatsApp number is connected" in text and text.count("Sample in use") == 2
              and text.count("Not sent for review") == 8 and "Connect a WhatsApp number first" in text, text[:0])
        r = post(client, "/pipeline/templates", {})
        check("  sending them for review: refused without a number", r.status_code == 400 and "Connect a WhatsApp"
              in r.text)

        r = post(client, "/whatsapp/test-number", {})
        admin(urls, "UPDATE whatsapp_numbers SET phone_number_id = %s, waba_id = %s, verified_name = 'Example Placements'",
              PHONE_ID, WABA)

        print("\nbrochures")
        check("no link yet: nothing at /b/", client.get("/b/" + "x" * 32 + "/students").status_code == 404)
        token_csrf = client.cookies.get("cv_csrf")
        r = client.post("/pipeline/brochure", data={"csrf": token_csrf, "which": "students"},
                        files={"file": ("notes.txt", b"not a pdf", "text/plain")}, headers={"origin": ORIGIN})
        check("not a PDF: refused", r.status_code == 400 and "must be a PDF" in r.text, r.status_code)
        r = client.post("/pipeline/brochure", data={"csrf": token_csrf, "which": "students"},
                        files={"file": ("Our Brochure.pdf", PDF, "application/pdf")}, headers={"origin": ORIGIN})
        token = admin(urls, "SELECT brochure_token FROM workspaces WHERE id = %s", ws)[0][0]
        check("the students' brochure uploaded; the workspace has its link", r.status_code == 303 and token
              and admin(urls, "SELECT filename, size_bytes FROM pipeline_files WHERE kind = 'brochure_students'")
              == [("Our Brochure.pdf", len(PDF))], r.status_code)
        r = client.get(f"/b/{token}/students")
        check("  served at the link, no sign-in needed (Meta fetches it)", r.status_code == 200 and r.content == PDF
              and r.headers["content-type"] == "application/pdf")
        r = client.get(f"/b/{token}/colleges")
        check("  the colleges' brochure: the sample until one is uploaded", r.status_code == 200
              and r.content.startswith(b"%PDF-") and b"SAMPLE BROCHURE" in r.content)
        check("  a resume is never served there", client.get(f"/b/{token}/resume").status_code == 404)

        print("\ntemplates")
        r = post(client, "/pipeline/templates", {})
        made = w.sent("create_template")
        check("sent to Meta for review: all eight, under the number's WhatsApp account", r.status_code == 303
              and len(made) == 8 and all(m["waba_id"] == WABA for m in made)
              and admin(urls, "SELECT count(*) FROM pipeline_templates WHERE status = 'PENDING'")[0][0] == 8,
              r.headers.get("location"))
        check("  the brochure link is this dashboard's", made[0]["components"][1]["buttons"][2]["url"] == f"{BASE}/b/{{{{1}}}}")
        check("  the page shows them pending", client.get("/pipeline/whatsapp").text.count(">Pending</span>") == 8)

        print("\nafter the calls")
        sita = call(urls, ws, "+919800000401", 70, "just_asking", fields={"name": "Sita Devi", "caller_type": "Student",
                                                                            "whatsapp_ok": "yes"})
        call(urls, ws, "+919800000402", 70, "call_back", fields={"name": "Ravi", "interest": "Java", "whatsapp_ok": "yes"})
        call(urls, ws, "+919800000403", 70, "just_asking", fields={"name": "Not a tester", "whatsapp_ok": "yes"})
        call(urls, ws, "+919800000404", 70, "just_asking", fields={"name": "Never asked"})
        call(urls, ws, "+919800000405", 80, "just_asking", fields={"name": "Dr. Rao", "caller_type": "HOD",
                                                                  "college": "RISE", "whatsapp_ok": "yes"})
        call(urls, ws, "+919800000406", 70, "just_asking", fields={"name": "Mohan", "whatsapp_ok": "yes"})
        w.sort()
        eleven = datetime.now(INDIA).replace(hour=11, minute=0, second=0, microsecond=0) + timedelta(days=1)
        lines = w.send(eleven)
        check("templates under review: nothing sent; each waits, saying why", not w.sent("template")
              and admin(urls, "SELECT count(*) FROM pipeline_tasks WHERE status = 'open' AND last_error LIKE"
                              " 'Waiting: Meta hasn''t approved%%'")[0][0] == 4, lines)
        check("  not a test number: not sent, ever", tasks(urls, person(urls, "+919800000403")[0])
              == [("send_brochure", "ai", "cancelled")])
        check("  never said yes to WhatsApp: not sent; the team follows up another way",
              tasks(urls, person(urls, "+919800000404")[0]) == [("send_brochure", "ai", "cancelled"),
                                                               ("follow_up_phone", "team", "open")])

        for t in graph.made_templates.values():
            t["status"] = "APPROVED"
        graph.made_templates[("placement_meeting_reminder", "en")]["status"] = "REJECTED"
        graph.made_templates[("placement_meeting_reminder", "en")]["rejected_reason"] = "INVALID_FORMAT"
        w.check_templates()
        check("Meta's review read back: approved, and a rejection with its reason", admin(
              urls, "SELECT status, reason FROM pipeline_templates WHERE name = 'placement_meeting_reminder'")
              == [("REJECTED", "Invalid format")] and admin(urls, "SELECT count(*) FROM pipeline_templates WHERE"
                                                                  " status = 'APPROVED'")[0][0] == 7)
        lines = w.send(eleven.replace(hour=21))
        check("9 PM: nothing sent; waits for 9 AM", not w.sent("template") and admin(
              urls, "SELECT count(*) FROM pipeline_tasks WHERE status = 'open' AND owner = 'ai' AND due_at = %s",
              (eleven + timedelta(days=1)).replace(hour=9))[0][0] == 4, lines)
        admin(urls, "UPDATE pipeline_tasks SET due_at = now() - interval '1 minute' WHERE status = 'open' AND owner = 'ai'")
        admin(urls, "UPDATE pipeline_tasks t SET due_at = now() FROM pipeline_people p WHERE p.id = t.person_id"
                    " AND p.phone = '+919800000406'")  # Mohan's goes last: the one that fails
        graph.fail = [None, None, None, MetaError("Meta refused the template message: rate limit (code 131056)",
                                                  code=131056)]
        lines = w.send(eleven)
        sent = w.sent("template")
        check("approved, at 11 AM: three sent, one failed", len(sent) == 3 and sum("failed" in x for x in lines) == 1,
              lines)
        to_sita = next(s for s in sent if s["to"] == "+919800000401")
        check("  Sita: the student brochure, her first name, the business, the link's end",
              to_sita["template"]["name"] == "placement_student_brochure"
              and to_sita["template"]["components"][0]["parameters"] == [{"type": "text", "text": "Sita"},
                                                                         {"type": "text", "text": "Example Placements"}]
              and to_sita["template"]["components"][1]["parameters"][0]["text"] == f"{token}/students", to_sita)
        check("  Ravi (said yes on the call): the resume request", next(
              s for s in sent if s["to"] == "+919800000402")["template"]["name"] == "placement_resume_request")
        check("  the HOD: the college brochure, to 'Dr. Rao'", next(
              s for s in sent if s["to"] == "+919800000405")["template"]["components"][1]["parameters"][0]["text"]
              == f"{token}/colleges")
        sita_p = person(urls, "+919800000401")
        check("  done, on her timeline, kept in a WhatsApp chat by her number", tasks(urls, sita_p[0])
              == [("send_brochure", "ai", "done")] and admin(
              urls, "SELECT m.template, m.status, c.user_id FROM whatsapp_messages m JOIN whatsapp_chats c ON"
                    " c.id = m.chat_id WHERE c.phone = '+919800000401'") == [("placement_student_brochure", "sent",
                                                                               "+919800000401")])
        failed = admin(urls, "SELECT tries, status FROM pipeline_tasks t JOIN pipeline_people p ON p.id = t.person_id"
                             " WHERE p.phone = '+919800000406'")
        check("  the failed one: tried again later", failed == [(1, "open")], failed)
        graph.fail = [MetaError("no"), MetaError("no")]
        for _ in range(2):
            admin(urls, "UPDATE pipeline_tasks SET due_at = now() WHERE status = 'open' AND owner = 'ai'")
            w.send(eleven)
        check("  three failures: given up, the team sends it another way",
              tasks(urls, person(urls, "+919800000406")[0]) == [("send_brochure", "ai", "cancelled"),
                                                               ("follow_up_phone", "team", "open")])

        print("\nan approved message that mentions the fee is never sent (29 Dec 2026: no fee talked about by the AI)")
        admin(urls, "UPDATE pipeline_templates SET body = body || ' You pay the fee only after you are placed.'"
                    " WHERE name = 'placement_student_brochure' AND status = 'APPROVED'")
        admin(urls, "INSERT INTO pipeline_tasks (workspace_id, person_id, kind, title, owner, due_at) SELECT"
                    " workspace_id, id, 'send_brochure', 'Send the brochure', 'ai', now() FROM pipeline_people"
                    " WHERE phone = '+919800000401'")
        before = len(w.sent("template"))
        lines = w.send(eleven)
        check("  held, with why, and not sent", len(w.sent("template")) == before
              and any("mentions the fee" in x for x in lines), lines)
        admin(urls, "DELETE FROM pipeline_tasks WHERE kind = 'send_brochure' AND status = 'open'")
        admin(urls, "UPDATE pipeline_templates SET body = replace(body, ' You pay the fee only after you are placed.', '')"
                    " WHERE name = 'placement_student_brochure'")
        check("  and the brochure text the code sends for review mentions no fee",
              not pipeline.asked_price(pw.STUDENT_BROCHURE.body))

        print("\naccepted by Meta, then failed (28 Dec 2026: 131042, no payment method on the WhatsApp account)")
        ravi_p = person(urls, "+919800000402")
        (wamid,), = admin(urls, "SELECT wamid FROM pipeline_tasks WHERE person_id = %s AND kind = 'ask_resume'", ravi_p[0])
        (rao_wamid,), = admin(urls, "SELECT t.wamid FROM pipeline_tasks t JOIN pipeline_people p ON p.id = t.person_id"
                                    " WHERE p.phone = '+919800000405' AND t.kind = 'send_college_brochure'")
        check("a sent to-do keeps the message it sent", wamid.startswith("wamid.") and rao_wamid.startswith("wamid."),
              (wamid, rao_wamid))
        check("  the resume request sent: Ravi is on Resume pending (29 Dec, part 2)", ravi_p[1] == "resume_pending",
              ravi_p)
        r = w.status(rao_wamid, "delivered", "+919800000405")
        rao_task = admin(urls, "SELECT status FROM pipeline_tasks WHERE wamid = %s", rao_wamid)
        check("  delivered: the to-do stays done", r.status_code == 200 and rao_task == [("done",)], rao_task)
        r = w.status(wamid, "failed", "+919800000402", {"code": 131042, "title": "Business eligibility payment issue"})
        row = admin(urls, "SELECT status, tries, last_error, result, wamid FROM pipeline_tasks WHERE person_id = %s"
                          " AND kind = 'ask_resume'", ravi_p[0])
        check("  failed: the to-do is open again, a try used, Meta's reason kept, tried again in 30 minutes",
              r.status_code == 200 and row == [("open", 1, "Business eligibility payment issue (code 131042)", "", "")],
              row)
        clocks = admin(urls, "SELECT brochure_sent_at, resume_asked_at FROM pipeline_people WHERE id = %s", ravi_p[0])
        check("  its follow-up clocks stopped (no interest follow-up or resume chase from a message never received)",
              clocks == [(None, None)], clocks)
        check("  and not waiting for a resume he was never asked for: back to Interested",
              person(urls, "+919800000402")[1] == "interested")
        check("  on the timeline", admin(urls, "SELECT count(*) FROM pipeline_events WHERE person_id = %s AND summary"
                                               " LIKE 'WhatsApp didn''t arrive%%tries again.'", ravi_p[0])[0][0] == 1)
        check("  the chat shows the message failed", admin(urls, "SELECT status FROM whatsapp_messages WHERE wamid = %s",
                                                           wamid) == [("failed",)])
        r = w.status(wamid, "failed", "+919800000402", {"code": 131042, "title": "Business eligibility payment issue"})
        check("  the same webhook again changes nothing", admin(urls, "SELECT status, tries FROM pipeline_tasks WHERE"
              " person_id = %s AND kind = 'ask_resume'", ravi_p[0]) == [("open", 1)])
        admin(urls, "UPDATE pipeline_tasks SET due_at = now() WHERE person_id = %s AND kind = 'ask_resume'", ravi_p[0])
        before = len(w.sent("template"))
        w.send(eleven)
        check("  then sent again, and done", len(w.sent("template")) == before + 1 and admin(
              urls, "SELECT status, tries FROM pipeline_tasks WHERE person_id = %s AND kind = 'ask_resume'",
              ravi_p[0]) == [("done", 1)])
        for n in (2, 3):
            (again,), = admin(urls, "SELECT wamid FROM pipeline_tasks WHERE person_id = %s AND kind = 'ask_resume'",
                              ravi_p[0])
            w.status(again, "failed", "+919800000402", {"code": 131042, "title": "Business eligibility payment issue"})
            if n == 2:
                admin(urls, "UPDATE pipeline_tasks SET due_at = now() WHERE person_id = %s AND kind = 'ask_resume'"
                            " AND status = 'open'", ravi_p[0])
                w.send(eleven)
        row = tasks(urls, ravi_p[0])
        check("  failed a third time: given up, the team sends it another way",
              ("ask_resume", "ai", "cancelled") in row and ("follow_up_phone", "team", "open") in row, row)
        # Ravi's resume request as it was, for what comes back below.
        admin(urls, "UPDATE pipeline_tasks SET status = 'done', result = 'Sent on WhatsApp' WHERE person_id = %s"
                    " AND kind = 'ask_resume'", ravi_p[0])
        admin(urls, "DELETE FROM pipeline_tasks WHERE person_id = %s AND kind = 'follow_up_phone'", ravi_p[0])
        admin(urls, "UPDATE pipeline_people SET brochure_sent_at = now(), resume_asked_at = now() WHERE id = %s", ravi_p[0])

        print("\nwhat comes back")
        r = w.tap("+919800000401", "IN.401", "Yes, interested")
        chat = admin(urls, "SELECT user_id, reply_due_at FROM whatsapp_chats WHERE phone = '+919800000401'")
        check("Sita taps YES: her chat moves to her WhatsApp id; the AI chat leaves it to the Pipeline",
              r.status_code == 200 and chat == [("IN.401", None)], chat)
        lines = w.replies()
        check("  Resume pending; the brochure PDF and the resume request sent",
              person(urls, "+919800000401")[1] == "resume_pending"
              and w.sent("document")[-1]["document"]["link"] == f"{BASE}/b/{token}/students"
              and w.sent("document")[-1]["recipient" if "recipient" in w.sent("document")[-1] else "to"]
              in ("+919800000401", "IN.401")
              and w.graph.texts()[-1]["text"]["body"] == pw.AFTER_YES, lines)
        check("  handled once", w.replies() == [])
        w.tap("+919800000405", "IN.405", "Yes, call me")
        w.replies()
        rao = person(urls, "+919800000405")
        check("the HOD taps 'Yes, call me': HOD yes, the team fixes the meeting, the college brochure sent",
              rao[1] == "college_interested" and ("fix_meeting", "team", "open") in tasks(urls, rao[0])
              and w.sent("document")[-1]["document"]["link"].endswith("/colleges"))
        graph.media_bytes, graph.media_mime = b"%PDF-1.4 Ravi's resume", "application/pdf"
        w.hook({"type": "document", "document": {"id": "1234567890", "filename": "Ravi CV.pdf",
                                                 "mime_type": "application/pdf"}}, "+919800000402", "IN.402")
        w.replies()
        ravi = person(urls, "+919800000402")
        files = admin(urls, "SELECT id, filename, kind FROM pipeline_files WHERE person_id = %s", ravi[0])
        check("Ravi sends his resume: kept, Resume received, the team reviews it, thanked",
              ravi[1] == "resume_received" and [(f[1], f[2]) for f in files] == [("Ravi CV.pdf", "resume")]
              and ("review_resume", "team", "open") in tasks(urls, ravi[0])
              and w.graph.texts()[-1]["text"]["body"] == pw.AFTER_RESUME, (ravi, files))
        r = client.get(f"/pipeline/files/{files[0][0]}")
        check("  the team downloads it", r.status_code == 200 and r.content == b"%PDF-1.4 Ravi's resume"
              and "attachment" in r.headers["content-disposition"])
        text = client.get(f"/pipeline/people/{ravi[0]}").text
        check("  his page links it", f"/pipeline/files/{files[0][0]}" in text and "Ravi CV.pdf" in text)
        graph.media_bytes, graph.media_mime = b"MZ\x90 not a resume", "application/x-msdownload"
        w.hook({"type": "document", "document": {"id": "1234567891", "filename": "run.exe",
                                                 "mime_type": "application/x-msdownload"}}, "+919800000401", "IN.401")
        w.replies()
        check("a file we don't keep: not kept; asked for a PDF, Word file or photo", admin(
              urls, "SELECT count(*) FROM pipeline_files WHERE filename = 'run.exe'")[0][0] == 0
              and w.graph.texts()[-1]["text"]["body"] == pw.AFTER_BAD_FILE)
        w.tap("+919800000401", "IN.401", "No, thanks")
        w.replies()
        check("Sita taps NO: No, no contact from then on", person(urls, "+919800000401")[1:] == ("not_interested", True)
              and w.graph.texts()[-1]["text"]["body"] == pw.AFTER_NO)

        print("\n28 Dec: what the student asked for on the call decides the WhatsApp")
        today = datetime.now(INDIA).date()
        for course, days, timing, mode, total, left in (
                ("Full Stack Java", -5, "Monday to Saturday, 10 am to 1 pm", "offline", 30, 0),
                ("Python and Data Analytics", 9, "Monday to Friday, 2 pm to 5 pm", "both", 25, 11),
                ("Full Stack Java", 12, "Monday to Saturday, 10 am to 1 pm", "offline", 30, 7),
                ("Full Stack Java", 40, "", "online", 0, 0),
                ("PCB Design", 37, "Weekends, 10 am to 1 pm", "online", 20, 14)):
            admin(urls, "INSERT INTO pipeline_batches (workspace_id, course, starts_on, timing, mode, seats_total,"
                        " seats_left) VALUES (%s, %s, %s, %s, %s, %s, %s)", ws, course, today + timedelta(days=days),
                  timing, mode, total, left)
        admin(urls, "UPDATE workspaces SET pilot_numbers = pilot_numbers || '{+919800000411,+919800000412,"
                    "+919800000413}' WHERE id = %s", ws)
        call(urls, ws, "+919800000411", 60, "", fields={"name": "Kiran", "whatsapp_ok": "yes"},
             said=("నాకు వచ్చి Python కోసం ఏమైనా offer చేయగలుగుతావా?",))
        call(urls, ws, "+919800000412", 60, "", fields={"name": "Latha", "whatsapp_ok": "yes"},
             said=("Java batch timings enti?",))
        call(urls, ws, "+919800000413", 60, "", fields={"name": "Mani", "whatsapp_ok": "yes"},
             said=("What courses do you have?",))
        w.sort()
        admin(urls, "UPDATE pipeline_tasks SET due_at = now() WHERE status = 'open' AND owner = 'ai'"
                    " AND kind LIKE 'send\\_%%'")
        before = len(w.sent("template"))
        lines = w.send(eleven)
        new = {d["to"]: d["template"] for d in w.sent("template")[before:]}

        def values(t):
            return [x["text"] for x in t["components"][0]["parameters"]]
        kiran = new.get("+919800000411", {})
        day = today + timedelta(days=9)
        check("asked about Python (the 28 Dec test call's words): that course's details and its next batch",
              kiran.get("name") == "placement_course_details" and values(kiran) == [
                  "Kiran", "Example Placements", "Python and Data Analytics",
                  f"starts {day:%A} {day.day} {day:%B}, Monday to Friday, 2 pm to 5 pm, online or in class, 11 seats left"],
              (kiran, lines))
        latha = new.get("+919800000412", {})
        later = today + timedelta(days=12)
        check("asked for Java's timings: every upcoming Java batch, not the one that started",
              latha.get("name") == "placement_batch_timings" and values(latha)[2:] == [
                  "Full Stack Java", f"{later:%A} {later.day} {later:%B}, Monday to Saturday, 10 am to 1 pm, in class, "
                  f"7 seats left; {(today + timedelta(days=40)):%A} {(today + timedelta(days=40)).day} "
                  f"{(today + timedelta(days=40)):%B}, online"], latha)
        mani = new.get("+919800000413", {})
        check("named no course: the course list", mani.get("name") == "placement_course_list"
              and values(mani)[2] == "Full Stack Java, Python and Data Analytics, PCB Design", mani)
        kiran_p = person(urls, "+919800000411")
        check("  on the timeline: what they asked about; the follow-up clock started", admin(
              urls, "SELECT count(*) FROM pipeline_events WHERE person_id = %s AND summary LIKE"
                    " '%%Asked about: Python and Data Analytics.'", kiran_p[0])[0][0] == 1 and admin(
              urls, "SELECT brochure_sent_at IS NOT NULL FROM pipeline_people WHERE id = %s", kiran_p[0])[0][0])
        call(urls, ws, "+919800000411", 60, "", fields={"whatsapp_ok": "yes"},
             said=("Python again, and PCB?",))
        w.sort()
        open_now = admin(urls, "SELECT kind, detail FROM pipeline_tasks WHERE person_id = %s AND status = 'open'"
                               " ORDER BY detail", kiran_p[0])
        check("  a later call: Python's details aren't sent twice; PCB's are", open_now == [("send_course", "PCB Design")],
              open_now)

        check("  the course messages' buttons open the course's page, the list's the page of all",
              kiran["components"][1]["parameters"][0]["text"] == f"{token}/c-python-and-data-analytics"
              and latha["components"][1]["parameters"][0]["text"] == f"{token}/c-full-stack-java"
              and mani["components"][1]["parameters"][0]["text"] == f"{token}/courses", (kiran, mani))
        r = client.get(f"/b/{token}/c-full-stack-java")
        later2 = today + timedelta(days=40)
        check("the course's page: public, its upcoming batches, seats, never the started one, never a fee",
              r.status_code == 200 and "Full Stack Java" in r.text and f"Starts {later:%A} {later.day} {later:%B %Y}" in r.text
              and "7 seats left" in r.text and f"{later2:%A} {later2.day} {later2:%B %Y}" in r.text
              and f"{(today - timedelta(days=5)):%A} {(today - timedelta(days=5)).day} " not in r.text
              and "₹" not in r.text and "noindex" in r.headers.get("x-robots-tag", ""), r.status_code)
        check("  a WhatsApp chat link to the number, naming the course", "https://wa.me/15550000000?text=I%20am%20"
              "interested%20in%20Full%20Stack%20Java" in r.text, r.text[-1500:])
        r = client.get(f"/b/{token}/courses")
        check("the page of all courses: each to its page", r.status_code == 200
              and f"/b/{token}/c-python-and-data-analytics" in r.text and f"/b/{token}/c-pcb-design" in r.text)
        check("  an unknown course, a PDF it hasn't, a wrong link: not found", client.get(
              f"/b/{token}/c-welding").status_code == 404 and client.get(f"/b/{token}/c-pcb-design.pdf").status_code == 404
              and client.get("/b/" + "y" * 32 + "/courses").status_code == 404)
        text = client.get("/pipeline/whatsapp").text
        check("the WhatsApp page: a Course pages section with each course and its preview",
              "Course pages" in text and f"/b/{token}/c-pcb-design" in text and "View course</span>" in text)
        r = client.post("/pipeline/course-pdf", data={"csrf": client.cookies.get("cv_csrf"), "course": "pcb design"},
                        files={"file": ("PCB.pdf", b"%PDF-1.4 PCB syllabus", "application/pdf")})
        check("a PDF for PCB Design (named any case): saved", r.status_code == 303 and "done=course_pdf" in
              r.headers["location"], r.status_code)
        r = client.get(f"/b/{token}/c-pcb-design")
        check("  its page links it; the PDF is served", f"/b/{token}/c-pcb-design.pdf" in r.text and client.get(
              f"/b/{token}/c-pcb-design.pdf").content == b"%PDF-1.4 PCB syllabus")
        client.post("/pipeline/course-pdf", data={"csrf": client.cookies.get("cv_csrf"), "course": "PCB Design"},
                    files={"file": ("PCB v2.pdf", b"%PDF-1.4 PCB v2", "application/pdf")})
        check("  replaced: one PDF for the course", admin(urls, "SELECT count(*), max(filename) FROM pipeline_files"
              " WHERE kind = 'brochure_course'")[0] == (1, "PCB v2.pdf"))
        r = client.post("/pipeline/course-pdf", data={"csrf": client.cookies.get("cv_csrf"), "course": "Welding"},
                        files={"file": ("W.pdf", b"%PDF-1.4 w", "application/pdf")})
        check("  a course with no batch: refused", r.status_code == 400 and "Add a batch of that course first" in r.text)
        r = client.post("/pipeline/course-pdf", data={"csrf": client.cookies.get("cv_csrf"), "course": "PCB Design"},
                        files={"file": ("x.pdf", b"not a pdf", "application/pdf")})
        check("  not a PDF: refused", r.status_code == 400 and "must be a PDF" in r.text)
        r = post(client, "/pipeline/course-pdf/remove", {"course": "PCB Design"})
        check("  removed: the page has no PDF again", r.status_code == 303 and client.get(
              f"/b/{token}/c-pcb-design.pdf").status_code == 404)

        print("\n28 Dec (P2): the business changes a message's wording and publishes it")
        text = client.get("/pipeline/whatsapp").text
        check("each message can be changed: its form, the placeholders, Callvilo's wording",
              'action="/pipeline/templates/placement_course_details/publish"' in text and "<code>{batch}</code>" in text
              and "Change the wording" in text, text[:0])
        mine = ("Hi {name}! {course} at {business} is filling up. Next batch: {batch}. "
                "Tap below to see everything. Interested?")
        r = post(client, "/pipeline/templates/placement_course_details/publish", {"text": mine})
        made = graph.made_templates.get((pw.version_name("placement_course_details", 2, ws), "en"))
        check("Publish: version 2 goes to Meta under its own name, numbered as written, examples in that order",
              r.status_code == 303 and "done=published" in r.headers["location"] and made is not None, r.status_code)
        sent_body = next(d for w, d in graph.sent if w == "create_template"
                         and d["name"] == pw.version_name("placement_course_details", 2, ws))
        check("  its body and buttons", sent_body["components"][0]["text"] == "Hi {{1}}! {{2}} at {{3}} is filling up. "
              "Next batch: {{4}}. Tap below to see everything. Interested?"
              and sent_body["components"][0]["example"]["body_text"][0][:3] == ["Ravi", "Python and Data Analytics",
                                                                               "MayInKrish"]
              and [b["type"] for b in sent_body["components"][1]["buttons"]] == ["QUICK_REPLY", "QUICK_REPLY", "URL"],
              sent_body)
        text = client.get("/pipeline/whatsapp").text
        check("  the page: version 2 pending; the approved one above keeps going out",
              "Your version 2:" in text and "keeps going out until it is approved" in text, text[:0])
        r = post(client, "/pipeline/templates/placement_course_details/publish", {"text": mine})
        check("  the same wording again: refused, nothing sent", r.status_code == 400
              and "already sent to Meta" in r.text)
        r = post(client, "/pipeline/templates/placement_course_details/publish", {"text": "Hello {name} about {course}."})
        check("  a wording Meta would refuse: refused here, saying why, the text kept in the box", r.status_code == 400
              and "Keep {business}" in r.text and "Hello {name} about {course}.</textarea>" in r.text)
        check("  no other workspace's message can be named", post(
              client, "/pipeline/templates/whatever/publish", {"text": mine}).status_code == 400)

        def course_to(phone, name, said):
            admin(urls, "UPDATE workspaces SET pilot_numbers = pilot_numbers || %s::text[] WHERE id = %s", [phone], ws)
            call(urls, ws, phone, 60, "", fields={"name": name, "whatsapp_ok": "yes"}, said=(said,))
            w.sort()
            admin(urls, "UPDATE pipeline_tasks SET due_at = now() WHERE status = 'open' AND owner = 'ai'"
                        " AND kind LIKE 'send\\_%%'")
            before = len(w.sent("template"))
            w.send(eleven)
            return {d["to"]: d["template"] for d in w.sent("template")[before:]}.get(phone, {})
        got = course_to("+919800000421", "Hari", "Python?")
        check("while version 2 is with Meta, version 1 goes out", got.get("name") == "placement_course_details"
              and got["components"][0]["parameters"][0]["text"] == "Hari", got)
        made["status"] = "APPROVED"
        w.check_templates()
        got = course_to("+919800000422", "Indu", "Python?")
        check("approved: version 2 goes out, its values in its own order",
              got.get("name") == pw.version_name("placement_course_details", 2, ws)
              and [p["text"] for p in got["components"][0]["parameters"]][:3] == ["Indu", "Python and Data Analytics",
                                                                                  "Example Placements"], got)
        kept = admin(urls, "SELECT m.body FROM whatsapp_messages m JOIN whatsapp_chats c ON c.id = m.chat_id"
                           " WHERE c.phone = '+919800000422'")
        check("  the chat keeps what they got, in the business's words",
              kept and kept[0][0].startswith("Hi Indu! Python and Data Analytics at Example Placements is filling up."),
              kept)
        r = post(client, "/pipeline/templates/placement_course_details/publish",
                 {"text": mine.replace("filling up", "almost full")})
        made3 = graph.made_templates.get((pw.version_name("placement_course_details", 3, ws), "en"))
        made3["status"] = "REJECTED"
        made3["rejected_reason"] = "INVALID_FORMAT"
        w.check_templates()
        text = client.get("/pipeline/whatsapp").text
        got = course_to("+919800000423", "Jaya", "Python?")
        check("version 3 refused by Meta: the page says so and why; version 2 keeps going out",
              "Your version 3:" in text and "Invalid format" in text
              and got.get("name") == pw.version_name("placement_course_details", 2, ws), got.get("name"))

        print("\na real number beside the test number")
        admin(urls, "UPDATE workspaces SET name = 'Tester''s workspace' WHERE id = %s", ws)
        karthik = admin(urls, "INSERT INTO employees (workspace_id, name, status, job_type, business_name) VALUES"
                              " (%s, 'Karthik', 'live', 'education_placement', 'Example Placements') RETURNING id", ws)[0][0]
        sealed = admin(urls, "SELECT token FROM whatsapp_numbers WHERE workspace_id = %s", ws)[0][0]
        admin(urls, "INSERT INTO whatsapp_numbers (workspace_id, phone_number_id, waba_id, display_number, verified_name,"
                    " token, connected_via, employee_id) VALUES (%s, '987654321098', '876543210987', '+91 79953 00000',"
                    " 'Callvilo', %s, 'admin', %s)", ws, sealed, karthik)

        async def pick(database):
            async with database.workspace(ws, None) as q:
                return (await pw._number(q))["phone_number_id"], await pw.business_name(q)
        picked = w.run(pick)
        check("the Pipeline's number: its placement employee's, not the older test number",
              picked[0] == "987654321098", picked)
        check("  its messages name the employee's business, never a made-up workspace name",
              picked[1] == "Example Placements", picked)
        text = client.get("/pipeline/whatsapp").text
        check("  the page: sent from that number, its eight messages still to send for review, no workspace name",
              "Sent from <strong>Callvilo</strong> (+91 79953 00000)" in text and text.count("Not sent for review") == 8
              and "Tester&#39;s workspace" not in text.split("Message approval", 1)[-1])
        text = client.get("/whatsapp").text
        check("  the WhatsApp page: one + on each number, Meta's real one (with its +) and its test one (without)",
              "+91 79953 00000" in text and "++" not in text and "+15550000000" in text)

        print("\none student, start to end (29 Dec 2026: the lifecycle plan's parts 1-6 together)")
        anu, anu_id = "+919800000407", "IN.407"
        post(client, "/pipeline/templates", {})  # the number connected last: its messages sent for review, approved
        for t in graph.made_templates.values():
            t["status"] = "APPROVED"
        w.check_templates()
        admin(urls, "UPDATE workspaces SET pilot_numbers = array_append(pilot_numbers, %s) WHERE id = %s", anu, ws)
        call(urls, ws, anu, 75, "just_asking", fields={"name": "Anu", "caller_type": "Job seeker", "whatsapp_ok": "yes",
                                                      "interest_level": "Warm"})
        w.sort()
        a = person(urls, anu)
        check("1. a 75 s call, no yes or no: Counselling / decision pending, a job seeker, the course list planned",
              a[1] == "decision_pending" and ("send_course_list", "ai", "open") in tasks(urls, a[0])
              and admin(urls, "SELECT contact_type FROM pipeline_people WHERE id = %s", a[0]) == [("job_seeker",)],
              (a, tasks(urls, a[0])))
        admin(urls, "UPDATE pipeline_tasks SET due_at = now() - interval '1 minute' WHERE person_id = %s"
                    " AND status = 'open'", a[0])
        w.send(datetime.now(INDIA).replace(hour=11, minute=0) + timedelta(days=1))
        brochure = [s for s in w.sent("template") if s["to"] == anu]
        check("2. the course list on WhatsApp (with YES / NO); flagged Waiting for reply",
              [b["template"]["name"] for b in brochure] == ["placement_course_list"]
              and "Anu" in client.get("/pipeline/people?flag=waiting_reply").text, brochure)
        calls = lambda: w.run(lambda d: pc.calls_once(d, datetime.now(timezone.utc)))  # noqa: E731
        admin(urls, "UPDATE pipeline_people SET brochure_sent_at = now() - interval '25 hours' WHERE id = %s", a[0])
        calls()
        check("3. no reply after 24 hours: the AI's interest follow-up call planned",
              ("interest_followup", "ai", "open") in tasks(urls, a[0]), tasks(urls, a[0]))
        w.tap(anu, anu_id, "Yes, interested")
        w.replies()
        check("4. Anu taps YES: Resume pending, the resume request sent; the follow-up call cancelled by itself",
              person(urls, anu)[1] == "resume_pending" and w.graph.texts()[-1]["text"]["body"] == pw.AFTER_YES
              and ("interest_followup", "ai", "cancelled") in tasks(urls, a[0]), tasks(urls, a[0]))
        admin(urls, "UPDATE pipeline_people SET resume_asked_at = now() - interval '49 hours' WHERE id = %s", a[0])
        calls()
        check("5. no resume after 2 days: the resume reminder call planned", ("resume_chase", "ai", "open")
              in tasks(urls, a[0]), tasks(urls, a[0]))
        graph.media_bytes, graph.media_mime = b"%PDF-1.4 Anu's resume", "application/pdf"
        w.hook({"type": "document", "document": {"id": "1234567899", "filename": "Anu CV.pdf",
                                                 "mime_type": "application/pdf"}}, anu, anu_id)
        w.replies()
        review = admin(urls, "SELECT priority, reason FROM pipeline_tasks WHERE person_id = %s AND kind = 'review_resume'",
                       a[0])
        check("6. the resume arrives: Resume received, the reminder cancelled by itself, the team reviews it (medium)",
              person(urls, anu)[1] == "resume_received" and ("resume_chase", "ai", "cancelled") in tasks(urls, a[0])
              and review == [("medium", "Their resume came on WhatsApp")], (tasks(urls, a[0]), review))
        r = post(client, f"/pipeline/people/{a[0]}", {"what": "move", "segment": "qualified"})
        check("7. the team marks Qualified / ready to enrol (one of its own steps)", r.status_code == 303
              and admin(urls, "SELECT segment, segment_by FROM pipeline_people WHERE id = %s", a[0])
              == [("qualified", "team")])
        batch = admin(urls, "INSERT INTO pipeline_batches (workspace_id, course, starts_on, mode) VALUES (%s,"
                            " 'Python', %s, 'offline') RETURNING id", ws, date.today() + timedelta(days=1))[0][0]
        r = post(client, f"/pipeline/people/{a[0]}", {"what": "enrolled", "batch": str(batch)})
        calls()
        check("8. enrolled in a batch starting tomorrow: the reminder call and WhatsApp planned",
              person(urls, anu)[1] == "enrolled" and ("batch_reminder", "ai", "open") in tasks(urls, a[0])
              and ("wa_batch_reminder", "ai", "open") in tasks(urls, a[0]), tasks(urls, a[0]))
        admin(urls, "UPDATE pipeline_tasks SET due_at = now() - interval '1 minute' WHERE person_id = %s"
                    " AND kind = 'wa_batch_reminder' AND status = 'open'", a[0])
        w.send(datetime.now(INDIA).replace(hour=11, minute=0) + timedelta(days=1))
        check("  the batch reminder goes on WhatsApp", [s["template"]["name"] for s in w.sent("template")
                                                       if s["to"] == anu][-1] == "placement_batch_reminder")
        call(urls, ws, anu, 9, "", at=datetime.now(timezone.utc))
        w.sort()
        check("9. a short call later never moves her back down: still Enrolled, no call back",
              person(urls, anu)[1] == "enrolled" and ("short_callback", "ai", "open") not in tasks(urls, a[0]))
        page = client.get(f"/pipeline/people/{a[0]}").text
        check("10. her page tells the whole story", all(x in page for x in (
              "Anu CV.pdf", "Enrolled", "Interest level", "Warm")), page[:0])
        rao, when = "+919800000408", datetime.now(INDIA).replace(hour=11, minute=0, second=0, microsecond=0) + timedelta(days=1)
        admin(urls, "UPDATE workspaces SET pilot_numbers = array_append(pilot_numbers, %s) WHERE id = %s", rao, ws)
        call(urls, ws, rao, 90, "booked", fields={"name": "Dr. Latha", "caller_type": "HOD, ECE", "college": "KITS",
                                                  "requirements": "Training for 120 final-year students",
                                                  "whatsapp_ok": "yes"}, callback_at=when)
        w.sort()
        h = person(urls, rao)
        confirm = admin(urls, "SELECT priority FROM pipeline_tasks WHERE person_id = %s AND kind = 'confirm_meeting'"
                              " AND status = 'open'", h[0])
        check("college 1. an HOD agrees a day on the call: Meeting proposed, the team confirms it (high)",
              h[1] == "meeting_proposed" and confirm == [("high",)], (h, tasks(urls, h[0])))
        r = post(client, f"/pipeline/people/{h[0]}", {"what": "meeting", "meeting_at": when.strftime("%Y-%m-%dT%H:%M")})
        calls()
        check("college 2. the team sets it: Meeting booked; the day before, the reminder call and WhatsApp planned",
              person(urls, rao)[1] == "meeting_booked" and ("meeting_reminder", "ai", "open") in tasks(urls, h[0])
              and ("wa_meeting_reminder", "ai", "open") in tasks(urls, h[0]), tasks(urls, h[0]))
        post(client, f"/pipeline/people/{h[0]}", {"what": "move", "segment": "meeting_completed"})
        check("college 3. Meeting completed (a team step): the reminders cancelled by themselves",
              person(urls, rao)[1] == "meeting_completed" and not any(
                  k in ("meeting_reminder", "wa_meeting_reminder") and st == "open" for k, _, st in tasks(urls, h[0])),
              tasks(urls, h[0]))


        print("\nanother workspace")
        with psycopg.connect(urls.dashboard, autocommit=False) as conn:
            conn.execute("SELECT set_config('app.workspace_id', %s, true)", ("00000000-0000-0000-0000-00000000abcd",))
            seen = conn.execute("SELECT (SELECT count(*) FROM pipeline_files), (SELECT count(*) FROM"
                                " pipeline_templates)").fetchone()
        check("sees no files and no templates", seen == (0, 0), seen)


def main() -> None:
    offline()
    course_link_checks()
    wording_checks()
    with throwaway_database() as urls:
        flow(urls)
    print(f"\n{'all passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
