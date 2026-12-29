"""WhatsApp after a call, and what became of a run's messages (29 Dec 2026, the Live Campaign Monitor's phase 3;
dashboard/pipeline_wa_auto.py).

Offline: every outcome has a rule, five can be switched; switched off, only the AI's WhatsApp to-dos are taken out
(the team's to-dos and the calls stay); the outcomes that never get one can't be switched on; a message's title
from its template (a version's name too), a document, a chat reply.

Against a throwaway database: the owner switches WhatsApp off after Interested calls (saved next to the call rules,
which keep their own switches, and saving the call rules keeps it); an interested caller then gets no WhatsApp to-do
and the timeline says why, while an undecided one still gets the brochure; the WhatsApp page shows the switches; the
Live page counts the AI's WhatsApps to the run's people by what WhatsApp said of them (a message sent but not
delivered is never counted delivered; read ones count as delivered too; a failed one shows why; one waiting to go
is pending), and leaves out messages before the run, messages they sent, and people not in the run; a viewer
can't change the rules.

No network, no API key, no paid request, nobody dialled or messaged. Needs the laptop's Postgres (dev/compose.yaml).

    python test_pipeline_wa_auto.py
"""

import sys
import warnings
from datetime import datetime, timedelta, timezone

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import pipeline, pipeline_wa_auto as wa  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import post, settings, sign_in  # noqa: E402
from test_pipeline_people import call, sort  # noqa: E402

failures = 0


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


def decision(*plans):
    return pipeline.Decision(segment="interested", kind="student",
                             tasks=[pipeline.TaskPlan(k, k, owner, None) for k, owner in plans])


def offline() -> None:
    print("offline: the rules")
    check("every outcome has a rule, five can be switched",
          [r.outcome for r in wa.WA_RULES] == list(wa.pipeline_outcomes.OUTCOMES) and len(wa.SWITCHABLE) == 5)
    check("  on until switched off", wa.sends_after({}, "interested") and wa.sends_after(None, "fee_enquiry"))
    check("  off when switched off", not wa.sends_after({"wa_interested": False}, "interested"))
    check("  never-outcomes can't be switched on or off", wa.sends_after({"wa_not_interested": False}, "not_interested")
          and not any(r["switchable"] for r in wa.rules_view({}) if r["outcome"] in ("not_interested", "no_answer")))
    d = decision(("send_course", "ai"), ("ask_resume", "ai"), ("price_callback", "team"), ("agreed_callback", "ai"))
    held = wa.hold(d, "interested", {"wa_interested": False})
    check("switched off: only the AI's WhatsApps come out", held == ["send_course", "ask_resume"]
          and [t.kind for t in d.tasks] == ["price_callback", "agreed_callback"], (held, d.tasks))
    d = decision(("send_course", "ai"))
    check("  on: nothing comes out", wa.hold(d, "interested", {"wa_fee_enquiry": False}) == [] and len(d.tasks) == 1)

    print("\noffline: a message's title")
    for m, want in (({"template": "placement_student_brochure_v2_b36ca4"}, "Student brochure"),
                    ({"template": "placement_course_list"}, "Course list"),
                    ({"template": "", "kind": "document", "filename": "Brochure.pdf"}, "Brochure.pdf"),
                    ({"template": "something_else"}, "An approved message"),
                    ({"template": "", "kind": "text"}, "A reply in the chat")):
        check(f"  {m} -> {want}", wa.title(m) == want, wa.title(m))


def flow(urls) -> None:
    sender = FakeSender()
    conf = settings(urls.dashboard)
    app = create_app(conf, sender=sender, watch_whatsapp=False, watch_notices=False, watch_pipeline=False)
    with TestClient(app, follow_redirects=False) as client:
        sign_in(client, sender, "9800000097")
        ws = admin(urls, "SELECT m.workspace_id FROM memberships m JOIN users u ON u.id = m.user_id"
                         " WHERE u.phone = '+919800000097'")[0][0]
        pilot = [f"+9198000009{n:02d}" for n in range(1, 9)]
        admin(urls, "UPDATE workspaces SET name = 'Example Placements', pipeline = true, pipeline_since = now(),"
                    " pilot_numbers = %s, pipeline_rules = '{\"feedback\": false}' WHERE id = %s", pilot, ws)
        emp = admin(urls, "INSERT INTO employees (workspace_id, name, status, job_type) VALUES (%s, 'Karthik', 'live',"
                          " 'education_placement') RETURNING id", ws)[0][0]
        admin(urls, "INSERT INTO phone_numbers (workspace_id, e164, employee_id) VALUES (%s, '+918000000000', %s)",
              ws, emp)

        print("\nthe rules")
        r = post(client, "/pipeline/whatsapp/rules", {"on_needs_counselling": "1", "on_callback_requested": "1",
                                                      "on_fee_enquiry": "1", "on_brochure_requested": "1"})
        rules = admin(urls, "SELECT pipeline_rules FROM workspaces WHERE id = %s", ws)[0][0]
        check("WhatsApp off after Interested: saved, the call rules' switch kept", r.status_code == 303
              and rules == {"feedback": False, "wa_interested": False}, (r.status_code, rules))
        check("  the activity log says so", admin(urls, "SELECT after FROM activity_log WHERE action ="
                                                        " 'pipeline.whatsapp_rules'") == [("off after: Interested",)])
        post(client, "/pipeline/calls/rules", {f"on_{k}": "1" for k in wa.pipeline.STEP_LABELS})
        rules = admin(urls, "SELECT pipeline_rules FROM workspaces WHERE id = %s", ws)[0][0]
        check("saving the call rules keeps the WhatsApp ones", rules == {"wa_interested": False}, rules)
        page = client.get("/pipeline/whatsapp").text
        part = page.split('id="after-calls"', 1)[1].split("</section>", 1)[0] if 'id="after-calls"' in page else ""
        check("the WhatsApp page: the switches, Interested off, the never ones fixed",
              'name="on_interested" value="1">' in part and 'name="on_fee_enquiry" value="1" checked' in part
              and "4 of 5 on" in part and "Never" in part and "Not interested" in part, part[:1200])

        print("\nafter a call")
        call(urls, ws, pilot[0], 95, "", fields={"name": "Anu", "caller_type": "student", "interest": "Java",
                                                 "whatsapp_ok": "yes"}, summary="Wants Java.")
        call(urls, ws, pilot[1], 95, "", fields={"name": "Bala", "caller_type": "student", "whatsapp_ok": "yes"},
             summary="Will think about it.")
        sort(urls)
        anu = admin(urls, "SELECT p.segment, (SELECT count(*) FROM pipeline_tasks t WHERE t.person_id = p.id AND"
                          " t.status = 'open' AND t.kind = ANY(%s)), (SELECT summary FROM pipeline_events e WHERE"
                          " e.person_id = p.id AND e.kind = 'call') FROM pipeline_people p WHERE p.phone = %s",
                    list(wa.SENDS), pilot[0])[0]
        check("interested: on the list, no WhatsApp to-do, the timeline says why", anu[0] == "interested"
              and anu[1] == 0 and "No WhatsApp: switched off after Interested calls." in anu[2], anu)
        bala = admin(urls, "SELECT t.kind FROM pipeline_tasks t JOIN pipeline_people p ON p.id = t.person_id"
                           " WHERE p.phone = %s AND t.status = 'open' AND t.owner = 'ai'", pilot[1])
        check("undecided: the brochure still goes", ("send_brochure",) in bala, bala)

        print("\nthe Live page")
        upload(client, "students", "s.csv", ("Name,Phone\n" + "".join(
            f"P{n},{p[3:]}\n" for n, p in enumerate(pilot[2:7], 3))).encode())
        r = post(client, "/pipeline/start-calling", {"which": "students"})
        rid, started = admin(urls, "SELECT id, started_at FROM pipeline_runs WHERE workspace_id = %s", ws)[0]
        num = admin(urls, "INSERT INTO whatsapp_numbers (workspace_id, phone_number_id, waba_id, token, connected_via)"
                          " VALUES (%s, '1234567', '7654321', '\\x00', 'admin') RETURNING id", ws)[0][0]

        def chat(phone):
            return admin(urls, "INSERT INTO whatsapp_chats (workspace_id, number_id, user_id, phone) VALUES"
                               " (%s, %s, %s, %s) RETURNING id", ws, num, phone[1:], phone)[0][0]

        def msg(chat_id, status, at, *, direction="out", template="", error="", n=[0]):
            n[0] += 1
            admin(urls, "INSERT INTO whatsapp_messages (workspace_id, chat_id, wamid, direction, author, kind, body,"
                        " status, error, template, at) VALUES (%s, %s, %s, %s, %s, 'template', 'x', %s, %s, %s, %s)",
                  ws, chat_id, f"wamid.T{n[0]}", direction, "ai" if direction == "out" else "customer", status,
                  error, template, at)

        after = started + timedelta(minutes=5)
        c3, c4, c5, c6 = (chat(p) for p in pilot[2:6])
        msg(c3, "read", after, template="placement_student_brochure_v2_b36ca4")
        msg(c3, "delivered", after + timedelta(minutes=1), template="placement_resume_request")
        msg(c4, "sent", after + timedelta(minutes=2), template="placement_course_list")
        msg(c5, "failed", after + timedelta(minutes=3), template="placement_course_list",
            error="131049: Meta's limit on marketing messages to this person")
        msg(c6, "sending", after + timedelta(minutes=4))
        msg(c3, "received", after + timedelta(minutes=5), direction="in")  # their reply: not ours
        msg(c4, "delivered", started - timedelta(hours=2))  # before the run
        msg(chat(pilot[0]), "delivered", after)  # Anu isn't in the run
        p7 = admin(urls, "SELECT id FROM pipeline_people WHERE phone = %s", pilot[6])[0][0]
        admin(urls, "INSERT INTO pipeline_tasks (workspace_id, person_id, kind, title, owner, due_at) VALUES"
                    " (%s, %s, 'send_course_list', 'Send the course list on WhatsApp', 'ai', now())", ws, p7)
        body = client.get(f"/pipeline/live/{rid}", headers={"X-Part": "live"}).text
        part = body.split('id="live-wa-heading"', 1)[1].split("</section>", 1)[0] if "live-wa-heading" in body else ""

        def tile(name):
            bit = part.split(f"<span>{name}</span>", 1)[0].rsplit("<strong>", 1)[-1]
            return bit.split("</strong>", 1)[0]
        got = {n: tile(n) for n in ("Attempted", "Pending", "Sent", "Delivered", "Read", "Failed")}
        check("counted by what WhatsApp said: sent isn't delivered, read is, waiting is pending",
              got == {"Attempted": "6", "Pending": "2", "Sent": "1", "Delivered": "2", "Read": "1", "Failed": "1"}, got)
        check("  the latest: titled, the state, why one failed", "Student brochure" in part and "Resume request" in part
              and "Sent, not delivered yet" in part and "131049" in part and "Read" in part, part[:2000])
        check("  the rules, and what waits", "Interested" in part and ">Off<" in part and "Send the course list" in part
              and "/pipeline/whatsapp#after-calls" in part, part[-1500:])

        print("\nonly an owner or a manager")
        member = admin(urls, "INSERT INTO users (phone, name) VALUES ('+919800000098', 'Ravi') RETURNING id")[0][0]
        admin(urls, "INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'viewer')", ws, member)
    sender2 = FakeSender()
    app2 = create_app(conf, sender=sender2, watch_whatsapp=False, watch_notices=False, watch_pipeline=False)
    with TestClient(app2, follow_redirects=False) as other:
        sign_in(other, sender2, "9800000098")
        r = post(other, "/pipeline/whatsapp/rules", {})
        rules = admin(urls, "SELECT pipeline_rules FROM workspaces WHERE id = %s", ws)[0][0]
        check("a viewer can't change the rules", r.status_code in (400, 403) and rules == {"wa_interested": False},
              (r.status_code, rules))


def main() -> int:
    offline()
    with throwaway_database() as urls:
        flow(urls)
    print(f"\n{'all passed' if not failures else f'{failures} FAILED'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
