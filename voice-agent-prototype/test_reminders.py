"""Reminder calls (Phase 9d): the day before a visit booked on a call, the AI calls to check the time
still works. Against a throwaway database, over HTTP, nothing dialled or paid.

  - which bookings get one (queue_reminders, migrations/0027): reminders on, booked after that, the
    visit tomorrow in the business's time zone, booked at least a day ahead, the number's latest lead,
    not done, not on the do-not-call list, the business active; one per booking;
  - a reminder not made before the visit's day is given up; reminders are claimed on their own switch;
  - its end: reached leaves the booking open; the record writes no second lead, and says what they
    answered (confirmed, another time, cancel);
  - the opening and the note (the time in English words; never booking on the call);
  - the page: its own switch (logged; owners and managers only), the Reminder mark and the visit.

    python test_reminders.py
"""

import asyncio
import html
import json
import sys
import time as clock_time
import uuid
import warnings
from datetime import datetime, timedelta, timezone

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import post, settings, sign_in  # noqa: E402
from test_outbound import IST, as_role, db, mon, row  # noqa: E402
from voice_agent import call_records, outbound  # noqa: E402
from voice_agent.call_records import Route, record_from  # noqa: E402

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:400]}" if detail != "" and not ok else ""))


def pure() -> None:
    print("the reminder's opening and note")
    visit = datetime(2026, 12, 16, 5, 0, tzinfo=timezone.utc)  # Wednesday 10:30 am in India
    ctx = outbound.Outbound(id="x", workspace_id=None, employee_id=None, to_number="+919800000201", purpose="reminder",
                            consent_at=datetime(2026, 12, 14, 6, tzinfo=timezone.utc), name="Ravi",
                            appointment_at=visit)
    text, lang = outbound.opening(ctx, "Swathi", "Example Solar", "en")
    check("English: who, that it is an AI, the visit tomorrow at its time in words, does it still work",
          lang == "en" and "This is Swathi from Example Solar, an AI assistant" in text
          and "tomorrow at ten thirty AM" in text and text.endswith("Will that still work for you?"), text)
    check("  Telugu and Hindi too, the time in English words in each",
          all("ten thirty AM" in outbound.opening(ctx, "Swathi", "X", lang)[0] for lang in ("te", "hi")))
    check("the time in words: on the hour, past it, in the evening",
          [outbound.clock_words(datetime(2026, 12, 16, h, m, tzinfo=IST)) for h, m in ((10, 0), (9, 5), (18, 45))]
          == ["ten AM", "nine oh five AM", "six forty-five PM"])
    note = outbound.note(ctx, "Example Solar")
    check("the note: a reminder, the visit, never booking on the call, how to end it",
          "a reminder" in note and "Wednesday 16 December at ten thirty AM" in note
          and "do not book or offer any time yourself" in note and outbound.END_CALL in note, note)
    callback = outbound.Outbound(**{**ctx.__dict__, "purpose": "callback"})
    check("a callback keeps its own opening and note", "calling back" in outbound.opening(callback, "S", "X", "en")[0]
          and "asked\nto be called back" in outbound.note(callback, "X"))
    check("what they answered, for the team", (call_records.REMINDER_RESULTS["booked"],
                                                call_records.REMINDER_RESULTS["call_back"],
                                                call_records.REMINDER_RESULTS["not_interested"])
          == ("Confirmed the visit", "Wants another time: call them", "Wants to cancel: call them"))


def setup(urls, ws=None, number="+918047090011") -> tuple:
    """A business with a live employee answering `number`; reminders on, callbacks off: (workspace, employee)."""
    ws = ws or db(urls, "INSERT INTO workspaces (name) VALUES ('Remind Solar') RETURNING id")[0][0]
    emp = db(urls, "INSERT INTO employees (workspace_id, name, status) VALUES (%s, 'Swathi', 'live') RETURNING id", ws)[0][0]
    db(urls, "INSERT INTO phone_numbers (workspace_id, e164, employee_id) VALUES (%s, %s, %s)", ws, number, emp)
    db(urls, "INSERT INTO callout_settings (workspace_id, reminders_on, reminders_since) VALUES (%s, true, now())"
             " ON CONFLICT (workspace_id) DO UPDATE SET reminders_on = true, reminders_since = now()", ws)
    return ws, emp


def booking(urls, ws, emp, number: str, visit: datetime, outcome: str = "booked", made: datetime | None = None,
            name: str = "Ravi") -> tuple:
    """A call that booked `visit`, and its lead: (call id, lead id)."""
    made = made or datetime.now(timezone.utc)
    call = db(urls, "INSERT INTO calls (workspace_id, provider, provider_call_id, direction, from_number, started_at,"
                    " language) VALUES (%s, 'vobiz', gen_random_uuid()::text, 'inbound', %s, %s, 'en-IN') RETURNING id",
              ws, number, made)[0][0]
    lead = db(urls, "INSERT INTO leads (workspace_id, call_id, employee_id, caller_number, fields, outcome, callback_at,"
                    " created_at) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) RETURNING id", ws, call, emp, number,
              json.dumps({"name": name, "callback_time": "Tuesday morning"}), outcome, visit, made)[0][0]
    return call, lead


def queued(urls, at: datetime) -> int:
    return as_role(urls.dashboard, "SELECT queue_reminders(%s)", at)[0][0]


def reminder_of(urls, lead) -> tuple | None:
    got = db(urls, "SELECT id, status, due_at, appointment_at, consent_call_id FROM outbound_calls"
                   " WHERE lead_id = %s AND purpose = 'reminder'", lead)
    return got[0] if got else None


def queue(urls) -> None:
    print("\nwhich bookings get a reminder")
    ws, emp = setup(urls)
    tue_visit = mon(10, 30, days=1)  # Tuesday 10:30 am
    early_call, early = booking(urls, ws, emp, "+919800000600", tue_visit)
    db(urls, "UPDATE callout_settings SET reminders_since = now() + interval '1 second' WHERE workspace_id = %s", ws)
    clock_time.sleep(1.1)
    call, ravi = booking(urls, ws, emp, "+919800000601", tue_visit)
    _, wed = booking(urls, ws, emp, "+919800000602", mon(11, days=2), made=mon(9))
    _, late = booking(urls, ws, emp, "+919800000603", mon(9, days=1), made=mon(20, days=0) - timedelta(hours=1))
    _, wants_call = booking(urls, ws, emp, "+919800000604", tue_visit, outcome="call_back")
    _, done = booking(urls, ws, emp, "+919800000605", tue_visit)
    db(urls, "UPDATE leads SET done = true WHERE id = %s", done)
    _, listed = booking(urls, ws, emp, "+919800000606", tue_visit)
    db(urls, "INSERT INTO do_not_call (workspace_id, number, source) VALUES (%s, '+919800000606', 'team')", ws)
    _, changed = booking(urls, ws, emp, "+919800000607", tue_visit)
    booking(urls, ws, emp, "+919800000607", None, outcome="not_interested")  # rang again to cancel
    n = queued(urls, mon(11))
    r = reminder_of(urls, ravi)
    check("a visit tomorrow, booked days ahead, after reminders were on: queued now, with its visit and call",
          r is not None and r[1:] == ("queued", mon(11), tue_visit, call), r)
    check("  nothing else (on Monday)", n == 1, n)
    check("  not: booked before reminders were on", reminder_of(urls, early) is None)
    check("  not: the visit the day after tomorrow (yet)", reminder_of(urls, wed) is None)
    check("  not: a call back, not a visit", reminder_of(urls, wants_call) is None)
    check("  not: a lead marked done", reminder_of(urls, done) is None)
    check("  not: a number on the do-not-call list", reminder_of(urls, listed) is None)
    check("  not: the number rang again since (its latest lead is not this booking)", reminder_of(urls, changed) is None)
    check("asked again: still one", queued(urls, mon(11, 30)) == 0)
    check("booked 13 hours ahead (Monday 7 pm for Tuesday 9 am): no reminder", queued(urls, mon(20, 30)) == 0
          and reminder_of(urls, late) is None)
    check("Tuesday: Wednesday's visit gets one", queued(urls, mon(10, days=1)) == 1 and reminder_of(urls, wed) is not None)
    check("  and Ravi's, not reached by Tuesday, is given up", row(urls, r[0])
          == ("gave_up", 0, "Not reached before the day of the visit"))

    print("\nclaimed on its own switch")
    _, asha = booking(urls, ws, emp, "+919800000611", mon(15, days=8), made=mon(9, days=6))
    queued(urls, mon(10, days=7))
    rid = reminder_of(urls, asha)[0]
    claim = lambda at: [x[0] for x in as_role(urls.dashboard, "SELECT id FROM claim_due_callbacks(%s, 5, 0, false)", at)]
    db(urls, "UPDATE callout_settings SET reminders_on = false, reminders_since = NULL WHERE workspace_id = %s", ws)
    check("reminders off: waits (callbacks being off too)", rid not in claim(mon(11, days=7)))
    db(urls, "UPDATE callout_settings SET reminders_on = true, reminders_since = now() - interval '1 hour'"
             " WHERE workspace_id = %s", ws)
    check("reminders on: claimed, though callbacks are off", claim(mon(11, days=7)) == [rid])
    as_role(urls.agent, "SELECT * FROM outbound_answered(%s, 'u')", rid)
    got = as_role(urls.agent, "SELECT purpose, appointment_at FROM outbound_answered(%s, 'u')", rid)
    check("  answered once; the agent learns the visit", got == [] and db(
        urls, "SELECT answered_at IS NOT NULL FROM outbound_calls WHERE id = %s", rid) == [(True,)])

    print("\nthe record of a reminder call")
    t0 = float(int(clock_time.time()) - 60)

    def record(oid, caller, outcome):
        return record_from({"id": f"CALL-{uuid.uuid4()}", "caller": caller, "callee": "918047090011", "started": t0,
                            "ended": t0 + 30, "turns": [{"n": 1, "at": t0 + 5, "transcript": "Yes, that works.",
                                                         "language": "en", "reply": "Thank you, see you then."}]},
                           provider="vobiz", greeting="Hello?", language="en", end_reason="agent hung up",
                           summary="Confirmed the visit.", outcome=outcome, route=Route(ws, employee_id=emp),
                           direction="outbound", outbound_id=str(oid), outbound_purpose="reminder",
                           callback_at=asha_visit.timestamp())

    asha_visit = mon(15, days=8)
    leads_before = db(urls, "SELECT count(*) FROM leads WHERE workspace_id = %s", ws)[0][0]
    said = asyncio.run(call_records.write(urls.agent, record(rid, "919800000611", "booked")))
    check("they confirm: done, said so; the booking stays open", row(urls, rid) == ("done", 1, "Confirmed the visit")
          and db(urls, "SELECT done FROM leads WHERE id = %s", asha) == [(False,)], (row(urls, rid), said))
    check("  no second lead (no second booking in the slot or the calendar)",
          db(urls, "SELECT count(*) FROM leads WHERE workspace_id = %s", ws)[0][0] == leads_before
          and "a reminder: its answer is on the queue row" in said, said)
    _, kiran = booking(urls, ws, emp, "+919800000612", mon(16, days=9), made=mon(9, days=7))
    queued(urls, mon(10, days=8))
    kid = reminder_of(urls, kiran)[0]
    claim(mon(16, days=8))
    as_role(urls.agent, "SELECT * FROM outbound_answered(%s, 'u')", kid)
    asyncio.run(call_records.write(urls.agent, record(kid, "919800000612", "not_interested")))
    check("they want to cancel: the team is told on the row; the booking left for the team",
          row(urls, kid) == ("done", 1, "Wants to cancel: call them")
          and db(urls, "SELECT done FROM leads WHERE id = %s", kiran) == [(False,)])


def page(urls) -> None:
    print("\nthe page")
    sender = FakeSender()
    app = create_app(settings(urls.dashboard, CALLS_OUT="1"), sender=sender, watch_notices=False, watch_dialer=False)
    with TestClient(app, follow_redirects=False) as client:
        sign_in(client, sender, "9800000091")
        ws = db(urls, "SELECT workspace_id FROM memberships m JOIN users u ON u.id = m.user_id"
                      " WHERE u.phone = '+919800000091'")[0][0]
        text = client.get("/calls-out").text
        check("its own card, off", "Reminder calls" in text and "Turn on reminder calls" in text
              and 'name="kind" value="reminders"' in text)
        r = post(client, "/calls-out/switch", {"on": "1", "kind": "reminders"})
        check("turned on, logged; callbacks untouched", r.status_code == 303 and r.headers["location"]
              == "/calls-out?done=reminders-on" and db(
                  urls, "SELECT reminders_on, reminders_since IS NOT NULL, callbacks_on FROM callout_settings"
                        " WHERE workspace_id = %s", ws) == [(True, True, False)]
              and db(urls, "SELECT action FROM activity_log WHERE workspace_id = %s AND action LIKE 'reminders.%%'", ws)
              == [("reminders.on",)])
        check("  says so", "Reminder calls are on." in client.get("/calls-out?done=reminders-on").text)
        check("a switch that isn't one: refused", post(client, "/calls-out/switch", {"on": "1", "kind": "x"}).status_code == 403)
        _, emp = setup(urls, ws, "+918047090012")
        visit = datetime.now(IST).replace(hour=11, minute=0, second=0, microsecond=0) + timedelta(days=1)
        db(urls, "UPDATE callout_settings SET reminders_since = now() - interval '3 days' WHERE workspace_id = %s", ws)
        booking(urls, ws, emp, "+919800000701", visit, name="Priya", made=datetime.now(timezone.utc) - timedelta(days=2))
        queued(urls, datetime.now(timezone.utc))
        text = html.unescape(client.get("/calls-out").text)
        check("the reminder waits, marked, with its visit", "Priya" in text and ">Reminder</span>" in text
              and "Visit: Tomorrow 11 am" in text, text[text.find("Waiting"):][:1500])
        r = post(client, "/calls-out/switch", {"on": "0", "kind": "reminders"})
        text = client.get("/calls-out").text
        check("off: it waits, paused", "Paused" in text and db(
            urls, "SELECT reminders_on, reminders_since FROM callout_settings WHERE workspace_id = %s", ws) == [(False, None)])
        db(urls, "UPDATE memberships SET role = 'viewer' WHERE workspace_id = %s", ws)
        check("a viewer: no button, and refused", 'value="reminders"' not in client.get("/calls-out").text
              and post(client, "/calls-out/switch", {"on": "1", "kind": "reminders"}).status_code == 403)


def main() -> None:
    pure()
    with throwaway_database() as urls:
        queue(urls)
        page(urls)
    print(f"\n{'all ok' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
