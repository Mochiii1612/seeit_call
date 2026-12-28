"""Calls out (Phase 9b): the callback queue, its hours and the do-not-call list, against a throwaway
database and over HTTP. Nothing dials: placing calls is 9c.

  - the hours, days and tries an owner may set (9 AM to 8:30 PM, at least an hour, a day at least);
    when a waiting call would next be tried;
  - the queue fills by itself (a trigger on leads): only callers who asked for a call back, only after
    callbacks were turned on, never a number on the do-not-call list, one waiting call per number;
    its consent is the caller's own call;
  - a lead marked done, or its number put on the list, takes its call off the queue;
  - the agent's notes: a caller who asked not to be called goes on the list (DO_NOT_CALL), written
    with the call, and their callback is never queued;
  - the list outlives the call's 90 days; finished queue rows go after 90 days;
  - owners and managers change it, viewers look; another workspace sees none of it; the flag off
    hides the page.

No network, no paid request. Needs the laptop's Postgres (dev/compose.yaml).

    python test_calls_out.py
"""

import asyncio
import html
import json
import os
import sys
import time as clock_time
import warnings
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import calls_out  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import post, settings, sign_in  # noqa: E402
from voice_agent import call_records, details  # noqa: E402
from voice_agent.call_records import Route, record_from  # noqa: E402

failures = 0
IST = ZoneInfo("Asia/Kolkata")
S = {**calls_out.DEFAULTS}  # Mon to Sat, 10 am to 7 pm, 3 tries 2 hours apart


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:300]}" if detail != "" and not ok else ""))


def at(day: int, hour: int, minute: int = 0) -> datetime:
    """A time in December 2026, India time (13 Dec is a Sunday)."""
    return datetime(2026, 12, day, hour, minute, tzinfo=IST)


def hours() -> None:
    print("the hours an owner may set")
    good = {"from_time": "10:00", "to_time": "19:00", "day_1": "1", "day_3": "1", "max_attempts": "2",
            "retry_gap_min": "60"}
    values, error = calls_out.hours_from_form(good)
    check("10 am to 7 pm, Mon and Wed, 2 tries an hour apart", error == "" and values == {
        "from_time": time(10), "to_time": time(19), "days": [1, 3], "max_attempts": 2, "retry_gap_min": 60}, values)
    for label, change, why in (
            ("before 9 am", {"from_time": "08:30"}, "between 9 am and 8:30 pm"),
            ("after 8:30 pm (a 10-minute call must end by 9)", {"to_time": "20:45"}, "between 9 am and 8:30 pm"),
            ("less than an hour", {"from_time": "18:30"}, "at least an hour"),
            ("the end before the start", {"from_time": "19:00", "to_time": "10:00"}, "at least an hour"),
            ("no day", {"day_1": "", "day_3": ""}, "at least one day"),
            ("a day that isn't one", {"day_1": "", "day_3": "", "day_8": "1"}, "at least one day"),
            ("4 tries", {"max_attempts": "4"}, "how many tries"),
            ("a gap not offered", {"retry_gap_min": "5"}, "how many tries"),
            ("not a time", {"from_time": "ten"}, "start and an end time")):
        values, error = calls_out.hours_from_form({**good, **change})
        check(f"refused: {label}", values is None and why in error, error)

    print("\nwhen a waiting call would next be tried (Mon to Sat, 10 am to 7 pm)")
    check("inside the hours: then", calls_out.window_start(at(14, 11, 30), S, IST) == at(14, 11, 30))
    check("before 10 am: at 10", calls_out.window_start(at(14, 7), S, IST) == at(14, 10))
    check("after 7 pm: 10 am the next day", calls_out.window_start(at(14, 19, 5), S, IST) == at(15, 10))
    check("Saturday evening: Monday 10 am (no Sundays)", calls_out.window_start(at(19, 20), S, IST) == at(21, 10))
    check("Sunday: Monday 10 am", calls_out.window_start(at(13, 12), S, IST) == at(14, 10))
    row = {"status": "queued", "due_at": at(14, 18), "attempts": 0, "last_try_at": None}
    check("due tomorrow 6 pm, asked now: tomorrow 6 pm", calls_out.next_try(row, S, at(13, 16), IST) == at(14, 18))
    check("past due: now, if inside the hours", calls_out.next_try(row, S, at(14, 18, 30), IST) == at(14, 18, 30))
    tried = {**row, "attempts": 1, "last_try_at": at(14, 18, 10)}
    check("tried once at 6:10 pm, 2 hours apart: past 7 pm, so 10 am the next day",
          calls_out.next_try(tried, S, at(14, 18, 20), IST) == at(15, 10))
    check("all its tries used: none", calls_out.next_try({**tried, "attempts": 3}, S, at(14, 18, 20), IST) is None)
    check("not waiting: none", calls_out.next_try({**row, "status": "done"}, S, at(14, 18, 20), IST) is None)
    check("shown as words", calls_out.when(at(14, 18), IST, at(13, 16)) == "Tomorrow 6 pm"
          and calls_out.when(at(13, 18, 30), IST, at(13, 16)) == "Today 6:30 pm"
          and calls_out.when(at(16, 10), IST, at(13, 16)) == "Wed 16 Dec 10 am")
    check("days as words", (calls_out.days_text([1, 2, 3, 4, 5, 6]), calls_out.days_text(range(1, 8)),
                            calls_out.days_text([1, 3, 5])) == ("Mon to Sat", "Every day", "Mon, Wed, Fri"))
    check("typed numbers: an Indian mobile, as sign-in reads it",
          [calls_out.number_of(x) for x in ("98765 43210", "+91 98765-43210", "098765 43210", "12345", "")]
          == ["+919876543210"] * 3 + [None, None])


def notes() -> None:
    print("\nthe agent's notes: did the caller ask not to be called? (DO_NOT_CALL)")
    asked = [details.Detail("name", "Name", "the caller's name")]
    text = details.messages(asked, "Example Solar", "Caller: hi", notes=True)[0]["content"]
    check("the request asks it, with notes", '"do_not_call": true only if the caller clearly asked' in text)
    plain = details.messages(asked, "Example Solar", "Caller: hi", notes=False)[0]["content"]
    check("  not without them (CALLS_TO_PG=0: no lead, no list)", "do_not_call" not in plain)
    reply = '{"name": "Kiran", "summary": "Asked not to be called.", "outcome": "not_interested", "do_not_call": %s}'
    check("true: on the list", details.parse_notes(reply % "true", asked).do_not_call is True)
    check("\"true\" as text: on the list", details.parse_notes(reply % '"true"', asked).do_not_call is True)
    check("false, or left out: not", not details.parse_notes(reply % "false", asked).do_not_call
          and not details.parse_notes('{"name": "Kiran", "outcome": "call_back"}', asked).do_not_call)
    check("\"do_not_call\" can't be an employee's own detail", "do_not_call" in details.RESERVED)
    os.environ["DO_NOT_CALL"] = "off"
    try:
        check("DO_NOT_CALL=off: not asked, and a true is ignored",
              "do_not_call" not in details.messages(asked, "X", "Caller: hi", notes=True)[0]["content"]
              and not details.parse_notes(reply % "true", asked).do_not_call)
    finally:
        del os.environ["DO_NOT_CALL"]


def db(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        cursor = admin.execute(sql, args)
        return cursor.fetchall() if cursor.description else []


def lead(urls, ws, number: str, outcome: str = "call_back", callback_at=None, said: str = "",
         started=None) -> tuple:
    """A call and its lead, as the agent writes them: (call id, lead id)."""
    started = started or datetime.now(IST)
    call = db(urls, "INSERT INTO calls (workspace_id, provider, provider_call_id, direction, from_number, started_at)"
                    " VALUES (%s, 'vobiz', gen_random_uuid()::text, 'inbound', %s, %s) RETURNING id", ws, number, started)[0][0]
    fields = {"name": "Ravi", **({"callback_time": said} if said else {})}
    row = db(urls, "INSERT INTO leads (workspace_id, call_id, caller_number, fields, outcome, callback_at, created_at)"
                   " VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id", ws, call, number, json.dumps(fields), outcome,
             callback_at, started)[0][0]
    return call, row


def queue(urls, ws) -> list:
    return db(urls, "SELECT to_number, status, result FROM outbound_calls WHERE workspace_id = %s ORDER BY created_at", ws)


def main() -> None:
    hours()
    notes()
    sender = FakeSender()
    with throwaway_database() as urls:
        def app(**extra):
            return create_app(settings(urls.dashboard, **{"CALLS_OUT": "1", **extra}), sender=sender,
                              watch_notices=False)

        with TestClient(app(), follow_redirects=False) as client:
            sign_in(client, sender, "9800000071")
            ws = db(urls, "SELECT workspace_id FROM memberships m JOIN users u ON u.id = m.user_id"
                          " WHERE u.phone = '+919800000071'")[0][0]
            ravi, asha, kiran = "+919800000101", "+919800000102", "+919800000103"

            print("\nthe page, before anything is on")
            text = client.get("/calls-out").text
            check("in the sidebar, and says nothing is dialled yet", 'href="/calls-out"' in text
                  and "No calls are made yet." in text and "Turn on AI callbacks" in text and "Mon to Sat, 10 am to 7 pm" in text)
            lead(urls, ws, ravi, said="any time")
            check("a caller who asked before callbacks were on: not queued", queue(urls, ws) == [])
            check("  the page says they stay with the team", "1 earlier caller who asked for a call back was told your team"
                  in client.get("/calls-out").text)

            print("\ncallbacks on")
            r = post(client, "/calls-out/switch", {"on": "1"})
            check("turned on, and logged", r.status_code == 303 and r.headers["location"] == "/calls-out?done=on"
                  and db(urls, "SELECT callbacks_on, on_since IS NOT NULL FROM callout_settings WHERE workspace_id = %s", ws)
                  == [(True, True)] and db(urls, "SELECT action FROM activity_log WHERE workspace_id = %s AND"
                                                  " action LIKE 'callouts.%%'", ws) == [("callouts.on",)])
            tomorrow6 = (datetime.now(IST) + timedelta(days=1)).replace(hour=18, minute=0, second=0, microsecond=0)
            call, first = lead(urls, ws, asha, callback_at=tomorrow6, said="tomorrow evening")
            rows = db(urls, "SELECT to_number, status, due_at, consent_call_id, consent_said, lead_id, attempts"
                            " FROM outbound_calls WHERE workspace_id = %s", ws)
            check("a caller who asks now: queued for the time they gave, their call kept as the consent",
                  rows == [(asha, "queued", tomorrow6, call, "tomorrow evening", first, 0)], rows)
            later = tomorrow6 + timedelta(days=1)
            call2, second = lead(urls, ws, asha, callback_at=later, said="day after")
            rows = db(urls, "SELECT status, due_at, consent_call_id, lead_id FROM outbound_calls WHERE workspace_id = %s", ws)
            check("they ask again: still one call, moved to the newer time and call",
                  rows == [("queued", later, call2, second)], rows)
            lead(urls, ws, "+919800000104", outcome="booked")
            lead(urls, ws, "+919800000105", outcome="not_interested")
            lead(urls, ws, "anonymous")
            check("booked, not interested, or no number: not queued", len(queue(urls, ws)) == 1, queue(urls, ws))
            text = client.get("/calls-out").text
            check("the page lists it: who, the call it rests on, what they said, its tries",
                  "Ravi" in text and f'href="/conversations/{call2}"' in text and "Said: “day after”" in text
                  and "0 of 3" in text and "+91 98••• ••102" in text and asha not in text)

            print("\nthe do-not-call list")
            r = post(client, "/calls-out/block", {"number": "98000 00102"})
            check("added by the team (typed as people type it)", r.status_code == 303 and db(
                urls, "SELECT number, source FROM do_not_call WHERE workspace_id = %s", ws) == [(asha, "team")])
            check("  its waiting call comes off the queue", queue(urls, ws) == [(asha, "cancelled", "Put on the do-not-call list")],
                  queue(urls, ws))
            lead(urls, ws, asha, callback_at=later)
            check("  a new request from it: never queued", queue(urls, ws) == [(asha, "cancelled", "Put on the do-not-call list")])
            r = post(client, "/calls-out/block", {"number": "12345"})
            check("not a number: refused, said why", r.status_code == 400
                  and "doesn't look like a phone number" in html.unescape(r.text))
            r = post(client, "/calls-out/block", {"number": "98000 00102"})
            check("added twice: no second row", r.status_code == 303 and len(db(urls, "SELECT 1 FROM do_not_call")) == 1)
            r = post(client, "/calls-out/unblock", {"number": asha})
            check("removed, and logged", db(urls, "SELECT count(*) FROM do_not_call")[0][0] == 0 and db(
                urls, "SELECT action FROM activity_log WHERE workspace_id = %s AND action LIKE 'dnc.%%' ORDER BY id", ws)
                  == [("dnc.added",), ("dnc.removed",)])
            check("  its cancelled call is not put back", queue(urls, ws)[0][1] == "cancelled")

            print("\ntaking calls off the queue")
            _, done_lead = lead(urls, ws, kiran)
            user = db(urls, "SELECT id FROM users WHERE phone = '+919800000071'")[0][0]
            db(urls, "UPDATE leads SET done = true, done_at = now(), done_by = %s WHERE id = %s", user, done_lead)
            check("a lead marked done: its call cancelled", (kiran, "cancelled", "Marked done by your team") in queue(urls, ws))
            _, other = lead(urls, ws, "+919800000106")
            cid = db(urls, "SELECT id FROM outbound_calls WHERE lead_id = %s", other)[0][0]
            r = post(client, f"/calls-out/{cid}/cancel", {})
            check("cancelled by hand, and logged", r.status_code == 303 and db(
                urls, "SELECT status, result FROM outbound_calls WHERE id = %s", cid) == [("cancelled", "Cancelled by your team")]
                  and db(urls, "SELECT count(*) FROM activity_log WHERE action = 'callout.cancelled'")[0][0] == 1)
            check("  twice: refused", post(client, f"/calls-out/{cid}/cancel", {}).status_code == 403)
            check("  not an id: refused", post(client, "/calls-out/nope/cancel", {}).status_code == 403)
            text = client.get("/calls-out").text
            check("Finished lists them, with what happened", "Finished" in text and "Marked done by your team" in text
                  and "Cancelled by your team" in text)

            print("\nthe hours")
            r = post(client, "/calls-out/hours", {"from_time": "08:00", "to_time": "19:00", "day_1": "1",
                                                  "max_attempts": "3", "retry_gap_min": "120"})
            check("before 9 am: refused, said why, nothing saved", r.status_code == 400
                  and "between 9 am and 8:30 pm" in r.text and db(urls, "SELECT from_time FROM callout_settings")[0][0] == time(10))
            r = post(client, "/calls-out/hours", {"from_time": "11:00", "to_time": "20:30", "day_1": "1", "day_2": "1",
                                                  "day_3": "1", "day_4": "1", "day_5": "1", "max_attempts": "2",
                                                  "retry_gap_min": "240"})
            check("Mon to Fri, 11 am to 8:30 pm, 2 tries 4 hours apart: saved, and logged", r.status_code == 303 and db(
                urls, "SELECT from_time, to_time, days, max_attempts, retry_gap_min FROM callout_settings")
                  == [(time(11), time(20, 30), [1, 2, 3, 4, 5], 2, 240)]
                  and "Mon to Fri, 11 am to 8:30 pm" in client.get("/calls-out").text)
            try:
                db(urls, "UPDATE callout_settings SET to_time = '21:00'")
                check("the database refuses a call starting after 8:30 pm too", False)
            except psycopg.errors.CheckViolation:
                check("the database refuses a call starting after 8:30 pm too", True)

            print("\ncallbacks off")
            post(client, "/calls-out/switch", {"on": "1"})
            lead(urls, ws, "+919800000107")
            post(client, "/calls-out/switch", {"on": "0"})
            waiting = len([r for r in queue(urls, ws) if r[1] == "queued"])
            lead(urls, ws, "+919800000108")
            check("off: what waits stays (paused), nobody new joins", waiting >= 1 and
                  len([r for r in queue(urls, ws) if r[1] == "queued"]) == waiting)
            check("  the page says paused", "Paused" in client.get("/calls-out").text)

            print("\nwho may change it")
            db(urls, "UPDATE memberships SET role = 'viewer' WHERE workspace_id = %s", ws)
            text = client.get("/calls-out").text
            check("a viewer sees it, with no forms", "Waiting" in text and 'action="/calls-out/switch"' not in text
                  and 'action="/calls-out/block"' not in text and "Only the workspace's owner or a manager" in text)
            check("  and is refused if they post", post(client, "/calls-out/switch", {"on": "1"}).status_code == 403
                  and post(client, "/calls-out/block", {"number": "9800000199"}).status_code == 403)
            db(urls, "UPDATE memberships SET role = 'owner' WHERE workspace_id = %s", ws)
            check("no CSRF token: refused", post(client, "/calls-out/switch", {"on": "1"}, csrf=False).status_code == 403)

        print("\nanother workspace sees none of it")
        with psycopg.connect(urls.dashboard) as conn:
            conn.execute("SELECT set_config('app.workspace_id', gen_random_uuid()::text, false)")
            seen = [conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                    for t in ("outbound_calls", "do_not_call", "callout_settings")]
        check("outbound_calls, do_not_call, callout_settings: none", seen == [0, 0, 0], seen)

        print("\nthe agent: a caller who asked not to be called")
        t0 = float(int(clock_time.time()) - 60)
        db(urls, "UPDATE callout_settings SET callbacks_on = true, on_since = now() WHERE workspace_id = %s", ws)
        record = record_from({"id": "CALL-DNC", "caller": "919800000110", "callee": "08000000001", "started": t0,
                              "ended": t0 + 40, "turns": [{"n": 1, "at": t0 + 5, "transcript": "Call me back tomorrow. Actually no, don't call me again.",
                                                           "language": "en", "reply": "Okay, we won't call you."}],
                              "details": [{"key": "name", "label": "Name", "value": "Kiran"}]},
                             provider="vobiz", greeting="Hello.", language="en", end_reason="caller hung up",
                             summary="Asked not to be called.", outcome="call_back", route=Route(ws),
                             do_not_call=True)
        said = asyncio.run(call_records.write(urls.agent, record))
        check("written with the call, as callvilo_agent", "do-not-call list (they asked)" in said, said)
        call_id = db(urls, "SELECT id FROM calls WHERE provider_call_id = 'CALL-DNC'")[0][0]
        check("  on the list: source caller, with its call", db(
            urls, "SELECT source, call_id FROM do_not_call WHERE number = '+919800000110'") == [("caller", call_id)])
        check("  its callback never queued, though it asked for one first", not db(
            urls, "SELECT 1 FROM outbound_calls WHERE to_number = '+919800000110'"))
        plain = record_from({**{"id": "CALL-OK", "caller": "919800000111", "started": t0, "ended": t0 + 30,
                                "turns": [{"n": 1, "at": t0 + 5, "transcript": "Call me back", "language": "en",
                                           "reply": "Sure."}]}}, provider="vobiz", greeting="Hello.", language="en",
                            end_reason="caller hung up", outcome="call_back", route=Route(ws))
        asyncio.run(call_records.write(urls.agent, plain))
        check("one who didn't ask: queued, not listed", db(
            urls, "SELECT status FROM outbound_calls WHERE to_number = '+919800000111'") == [("queued",)]
              and not db(urls, "SELECT 1 FROM do_not_call WHERE number = '+919800000111'"))

        wrong = record_from({"id": "CALL-WRONG", "caller": "919800000112", "callee": "08000000001", "started": t0,
                             "ended": t0 + 20, "turns": [{"n": 1, "at": t0 + 5, "transcript": "Wrong number, there's no Kiran here.",
                                                          "language": "en", "reply": "Sorry for the trouble."}]},
                            provider="vobiz", greeting="Hello.", language="en", end_reason="caller hung up",
                            summary="A wrong number.", outcome="wrong_number", route=Route(ws), wrong_number=True)
        said = asyncio.run(call_records.write(urls.agent, wrong))
        check("28 Dec: a call we made that reached a wrong number: on the list as one, never called again",
              "do-not-call list (a wrong number)" in said and db(
                  urls, "SELECT source FROM do_not_call WHERE number = '+919800000112'") == [("wrong_number",)], said)
        check("  and it doesn't count as someone asking not to be called (campaigns don't pause on it)",
              db(urls, "SELECT count(*) FROM do_not_call WHERE source = 'caller'")[0][0] == 1)

        print("\nwhat is kept, and for how long")
        db(urls, "UPDATE calls SET started_at = now() - interval '100 days' WHERE id = %s", call_id)
        db(urls, "UPDATE leads SET created_at = now() - interval '100 days' WHERE call_id = %s", call_id)
        db(urls, "SELECT prune_call_data(90)")
        check("the call goes after 90 days; the list keeps the number", db(
            urls, "SELECT call_id FROM do_not_call WHERE number = '+919800000110'") == [(None,)])
        db(urls, "UPDATE outbound_calls SET closed_at = now() - interval '100 days' WHERE status = 'cancelled'"
                 " AND to_number = %s", asha)
        before = db(urls, "SELECT count(*) FROM outbound_calls")[0][0]
        with psycopg.connect(urls.dashboard) as conn:
            gone = conn.execute("SELECT prune_outbound_calls()").fetchone()[0]
        check("finished queue rows go after 90 days (as the dashboard); the rest stay",
              gone == 1 and db(urls, "SELECT count(*) FROM outbound_calls")[0][0] == before - 1, gone)

        print("\nthe flag off (CALLS_OUT=0)")
        with TestClient(app(CALLS_OUT="0", CAMPAIGNS="0"), follow_redirects=False) as client:
            sign_in(client, sender, "9800000071")
            check("no page, no link, no forms", client.get("/calls-out").status_code == 404
                  and 'href="/calls-out"' not in client.get("/").text
                  and post(client, "/calls-out/switch", {"on": "1"}).status_code == 404)

    print(f"\n{'all ok' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
