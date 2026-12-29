"""Call outcomes (29 Dec 2026, the Live Campaign Monitor's phase 2; dashboard/pipeline_outcomes.py).

Offline: Vobiz's hang-up causes read as busy, no answer, invalid number or failed (any field named like
HangupCause; one not recognised stays a no answer); an answered call named from what the Pipeline sorted
(interested with a fee question, not interested, needs counselling with the brochure, a call back, a wrong number,
hung up early); the outcome chart's shares.

Against a throwaway database: a try Vobiz says was busy is tried again and its outcome written (with the cause, the
run, the try); a number that doesn't exist isn't tried again; written twice, nothing doubles; an answered call that
talked gets its outcome with the AI's notes (intent, interest level, concerns, next step); one picked up with nobody
speaking is "hung up early"; an incoming call has one too; the person's page lists them and the team corrects one
(Callvilo's word kept, the timeline and activity log say who); the Live page's chart counts the latest outcome of
each person; another workspace sees none.

No network, no API key, no paid request, nobody dialled. Needs the laptop's Postgres (dev/compose.yaml).

    python test_pipeline_outcomes.py
"""

import asyncio
import sys
import warnings
from datetime import datetime, timedelta, timezone

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import dialer, pipeline, pipeline_calls as pc, pipeline_outcomes as po  # noqa: E402
from dashboard.db import Database  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import post, settings, sign_in  # noqa: E402
from test_pipeline_calls import weekday_at  # noqa: E402
from test_pipeline_people import call  # noqa: E402

failures = 0
OURS = "+918000000000"
INDIA = pipeline.INDIA


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:400]}" if detail != "" and not ok else ""))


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


def upload(client, which: str, name: str, data: bytes):
    return client.post("/pipeline/upload", data={"csrf": client.cookies.get("cv_csrf"), "which": which},
                       files={"file": (name, data, "application/octet-stream")})


def facts(seconds=90, outcome="", fields=None, opted=False):
    return pipeline.CallFacts(direction="outbound", duration_s=seconds, outcome=outcome, summary="s",
                              fields=fields or {}, caller_text="", opted_out=opted, callback_at=None,
                              started_at=datetime.now(timezone.utc))


def decision(segment, *kinds):
    return pipeline.Decision(segment=segment, kind="student",
                             tasks=[pipeline.TaskPlan(k, k, "ai", None) for k in kinds])


def offline() -> None:
    print("offline: Vobiz's hang-up causes")
    for form, want in (({"HangupCause": "USER_BUSY"}, "busy"), ({"HangupCauseName": "Busy Line"}, "busy"),
                       ({"HangupCause": "CALL_REJECTED"}, "busy"),
                       ({"HangupCause": "UNALLOCATED_NUMBER"}, "invalid_number"),
                       ({"HangupCauseName": "Invalid Destination Address"}, "invalid_number"),
                       ({"HangupCause": "NO_ANSWER"}, "no_answer"), ({"HangupCause": "NO_USER_RESPONSE"}, "no_answer"),
                       ({"HangupCauseName": "Ring Timeout Reached"}, "no_answer"), ({}, "no_answer"),
                       ({"CallStatus": "busy"}, "no_answer"),
                       ({"hangup_cause": "NETWORK_OUT_OF_ORDER"}, "failed"), ({"HangupCause": "SOMETHING_NEW"}, "no_answer")):
        got = po.hangup_status(form)
        check(f"  {form or 'nothing said'} -> {want}", got[0] == want, got)
    check("  the cause kept as said", po.hangup_status({"HangupCause": "USER_BUSY", "To": "+919800000001"})
          == ("busy", "USER_BUSY"))

    print("\noffline: an answered call's outcome")
    for label, args, want in (
            ("interested, asked the fee", (facts(), decision("interested", "price_callback", "send_course")),
             ("talked", "interested", ["fee_enquiry", "brochure_requested"])),
            ("said no", (facts(), decision("not_interested")), ("talked", "not_interested", [])),
            ("asked not to be called", (facts(opted=True), decision("not_interested", "price_callback")),
             ("talked", "not_interested", [])),
            ("deciding, the brochure going", (facts(), decision("decision_pending", "send_brochure")),
             ("talked", "needs_counselling", ["brochure_requested"])),
            ("call me tomorrow", (facts(outcome="call_back"), decision("decision_pending", "agreed_callback")),
             ("talked", "callback_requested", ["needs_counselling"])),
            ("only the fee", (facts(), decision("new", "price_callback")), ("talked", "fee_enquiry", [])),
            ("a wrong number", (facts(), decision("wrong_number")), ("talked", "wrong_number", [])),
            ("under 30 seconds", (facts(12), decision("contact_attempted")), ("short", "short_call", [])),
            ("talked, nothing clear", (facts(), decision("new")), ("talked", "needs_counselling", []))):
        got = po.talked_outcome(*args)
        check(f"  {label}: {want[1]}", got == want, got)
    notes = po.call_notes({"caller_type": "student", "goal": "a job", "interest": "Java", "interest_level": "hot",
                           "objections": "far from Ongole", "next_step": "Visit on Monday"},
                          decision("interested", "send_course"))
    check("  the AI's notes: intent, interest level, concerns, next step", notes["intent"] == "Student · a job · Java"
          and notes["interest_level"] == "hot" and notes["questions"] == "far from Ongole"
          and notes["next_action"] == "Visit on Monday" and notes["follow_up"] == "send_course", notes)
    dist = po.distribution(["interested", "busy", "interested", "no_answer"])
    check("the chart: in the page's order, with shares", [(d["key"], d["n"], d["pct"]) for d in dist]
          == [("interested", 2, 50.0), ("no_answer", 1, 25.0), ("busy", 1, 25.0)], dist)


def flow(urls) -> None:
    sender = FakeSender()
    conf = settings(urls.dashboard)
    app = create_app(conf, sender=sender, watch_whatsapp=False, watch_notices=False, watch_pipeline=False)
    with TestClient(app, follow_redirects=False) as client:
        sign_in(client, sender, "9800000096")
        ws = admin(urls, "SELECT m.workspace_id FROM memberships m JOIN users u ON u.id = m.user_id"
                         " WHERE u.phone = '+919800000096'")[0][0]
        pilot = [f"+9198000008{n:02d}" for n in range(1, 8)]
        admin(urls, "UPDATE workspaces SET name = 'Example Placements', pipeline = true, pipeline_since = now(),"
                    " pilot_numbers = %s WHERE id = %s", pilot, ws)
        emp = admin(urls, "INSERT INTO employees (workspace_id, name, status, job_type) VALUES (%s, 'Karthik', 'live',"
                          " 'education_placement') RETURNING id", ws)[0][0]
        admin(urls, "INSERT INTO phone_numbers (workspace_id, e164, employee_id) VALUES (%s, %s, %s)", ws, OURS, emp)
        upload(client, "students", "s.csv", b"Name,Phone\nAnu,9800000801\nBala,9800000802\nChitra,9800000803\n")
        post(client, "/pipeline/start-calling", {"which": "students"})
        rid = admin(urls, "SELECT id FROM pipeline_runs WHERE workspace_id = %s", ws)[0][0]
        at = weekday_at(datetime.now(timezone.utc) + timedelta(days=1), 11)
        run(urls, lambda d: pc.calls_once(d, at))
        claim = lambda when: [r[0] for r in as_role(urls.dashboard, "SELECT id FROM claim_due_callbacks(%s, 5, 0, false)",  # noqa: E731
                                                    when)]
        name_of = lambda o: admin(urls, "SELECT p.name FROM outbound_calls o JOIN pipeline_tasks t ON t.id ="  # noqa: E731
                                        " o.pipeline_task_id JOIN pipeline_people p ON p.id = t.person_id WHERE o.id = %s",
                                  o)[0][0]

        def hang(o, **form):
            o = str(o)
            return client.post(f"{dialer.HANGUP_PATH}/{o}/{dialer.token(conf.secret, o)}", data=form)

        print("\nnot picked up")
        first = claim(at)
        check("the dialler places one at a time", len(first) == 1, first)
        busy = first[0]
        r = hang(busy, HangupCause="USER_BUSY", To="+919800000801")
        row = admin(urls, "SELECT status, result, hangup_cause FROM outbound_calls WHERE id = %s", busy)[0]
        check("busy: tried again, saying Busy, the cause kept", r.status_code == 200
              and row == ("queued", "Busy", "USER_BUSY"), row)
        got = admin(urls, "SELECT status, outcome, auto_outcome, run_id, attempt, hangup_cause, direction, step"
                          " FROM pipeline_call_outcomes WHERE outbound_id = %s", busy)
        check("  its outcome: busy, the run, try 1, the cause", got == [("busy", "busy", "busy", rid, 1, "USER_BUSY",
                                                                          "outbound", "first_call")], got)
        hang(busy, HangupCause="USER_BUSY")
        check("  the callback again: nothing doubles", admin(
              urls, "SELECT count(*) FROM pipeline_call_outcomes WHERE outbound_id = %s", busy)[0][0] == 1)
        second = claim(at + timedelta(minutes=2))
        check("the next one", len(second) == 1 and second[0] != busy, second)
        invalid = second[0]
        hang(invalid, HangupCause="UNALLOCATED_NUMBER")
        row = admin(urls, "SELECT status, result FROM outbound_calls WHERE id = %s", invalid)[0]
        check("a number that doesn't exist: not tried again", row == ("gave_up", "Invalid number"), row)
        check("  its outcome: invalid number", admin(urls, "SELECT outcome FROM pipeline_call_outcomes WHERE"
                                                           " outbound_id = %s", invalid) == [("invalid_number",)])

        print("\nanswered")
        third = claim(at + timedelta(minutes=4))
        check("the third", len(third) == 1 and third[0] not in (busy, invalid), third)
        talker = third[0]
        name = name_of(talker)
        phone = admin(urls, "SELECT to_number FROM outbound_calls WHERE id = %s", talker)[0][0]
        as_role(urls.agent, "SELECT * FROM outbound_answered(%s, 'CALL-C')", talker)
        cid = call(urls, ws, phone, 95, "just_asking", direction="outbound",
                   fields={"name": name, "caller_type": "student", "interest": "Java", "interest_level": "warm",
                           "objections": "wants weekend batches", "whatsapp_ok": "yes"},
                   summary="Wants Java; asked about the fee.", said=("What is the fee for Java",))
        as_role(urls.agent, "SELECT outbound_finished(%s, %s, true, 'Talked')", talker, cid)
        run(urls, lambda d: pipeline.sort_once(d, datetime.now(INDIA)))
        got = admin(urls, "SELECT status, outcome, tags, run_id, call_id, duration_s, intent, interest_level, questions"
                          " FROM pipeline_call_outcomes WHERE call_id = %s", cid)
        check("talked: an outcome with the AI's notes, the run, the call", len(got) == 1 and got[0][0] == "talked"
              and got[0][3] == rid and got[0][4] == cid and got[0][5] == 95 and got[0][6].startswith("Student")
              and got[0][7] == "warm" and got[0][8] == "wants weekend batches", got)
        chitra_outcome = got[0][1]
        run(urls, lambda d: pipeline.sort_once(d, datetime.now(INDIA)))
        check("  sorted again: nothing doubles", admin(urls, "SELECT count(*) FROM pipeline_call_outcomes WHERE"
                                                             " call_id = %s", cid)[0][0] == 1)
        incoming = call(urls, ws, "+919800000809", 8, "", fields={"name": "Dev"}, summary="")
        run(urls, lambda d: pipeline.sort_once(d, datetime.now(INDIA)))
        got = admin(urls, "SELECT direction, status, outcome, run_id FROM pipeline_call_outcomes WHERE call_id = %s",
                    incoming)
        check("an incoming call under 30 s: hung up early, no run", got == [("inbound", "short", "short_call", None)], got)

        later = at + timedelta(hours=3)
        again = claim(later)
        check("the busy one's second try", again == [busy], again)
        hang(busy, HangupCause="NO_ANSWER")
        got = admin(urls, "SELECT attempt, outcome FROM pipeline_call_outcomes WHERE outbound_id = %s ORDER BY attempt",
                    busy)
        check("  a second outcome, try 2: no answer", got == [(1, "busy"), (2, "no_answer")], got)

        print("\nthe person's page, and correcting")
        pid = admin(urls, "SELECT id FROM pipeline_people WHERE phone = %s", phone)[0][0]
        text = client.get(f"/pipeline/people/{pid}").text
        part = text.split('id="outcomes"', 1)[1].split("</section>", 1)[0] if 'id="outcomes"' in text else ""
        check("Calls and outcomes: the outcome, try, length, interest, concerns, a Correct form",
              po.label(chitra_outcome) in part and "1:35" in part and "Warm" in part and "wants weekend batches" in part
              and "Correct the outcome" in part, part[:1500])
        out_id = admin(urls, "SELECT id FROM pipeline_call_outcomes WHERE call_id = %s", cid)[0][0]
        r = post(client, f"/pipeline/outcomes/{out_id}", {"outcome": "needs_counselling", "note": "wants to talk to parents"})
        row = admin(urls, "SELECT outcome, auto_outcome, corrected_by_name <> '', correction_note FROM"
                          " pipeline_call_outcomes WHERE id = %s", out_id)[0]
        check("corrected: the team's word, Callvilo's kept", r.status_code == 303 and row == (
              "needs_counselling", chitra_outcome, True, "wants to talk to parents"), (r.status_code, row))
        text = client.get(f"/pipeline/people/{pid}").text
        check("  the page and the timeline say so", "Corrected by" in text and f"Callvilo said {po.label(chitra_outcome)}"
              in text and "Call outcome corrected by" in text, text[:0])
        check("  the activity log too", admin(urls, "SELECT count(*) FROM activity_log WHERE action ="
                                                    " 'pipeline.outcome_corrected'")[0][0] == 1)
        r = post(client, f"/pipeline/outcomes/{out_id}", {"outcome": "made_up"})
        check("  an outcome that isn't one: refused", r.status_code == 400)

        print("\nthe Live page")
        run(urls, lambda d: pc.calls_once(d, later + timedelta(minutes=1)))  # settles Bala's to-do: not reached
        body = client.get(f"/pipeline/live/{rid}", headers={"X-Part": "live"}).text
        chart = body.split('aria-label="How the calls ended, by outcome"', 1)[1].split("</section>", 1)[0] \
            if 'by outcome"' in body else ""
        check("the chart: each person's latest outcome (no answer, invalid number, needs counselling)",
              "Needs counselling" in chart and "No answer" in chart and "Invalid number" in chart
              and "Busy" not in chart and ">3<" in chart, chart[:1500])
        ended = body.split('aria-label="Latest results"', 1)[1].split("</section>", 1)[0]
        check("  how they ended: named by their outcomes", "Invalid number" in ended, ended[:800])

        print("\nanother workspace")
        with psycopg.connect(urls.dashboard, autocommit=False) as conn:
            conn.execute("SELECT set_config('app.workspace_id', %s, true)", ("00000000-0000-0000-0000-00000000abcd",))
            seen = conn.execute("SELECT count(*) FROM pipeline_call_outcomes").fetchone()[0]
        check("sees no outcomes", seen == 0, seen)


def main() -> int:
    offline()
    with throwaway_database() as urls:
        flow(urls)
    print(f"\n{'all passed' if not failures else f'{failures} FAILED'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
