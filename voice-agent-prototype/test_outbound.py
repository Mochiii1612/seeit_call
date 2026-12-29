"""Placing the queued callbacks (Phase 9c): the dialer, the agent's side of a call it makes, and the
queue's way through its tries. Against a throwaway database, a mock Vobiz and a scripted LLM on a fake
line (call_fakes.py). Nothing is dialled, nothing paid, nothing on the network.

  - the claim (claim_due_callbacks): only inside the business's hours and days, after the gap since
    the last try, with tries left; one call at a time per business, OUTBOUND_MAX_LIVE in all; a live
    employee with an active, paid number; enough credit when CREDITS is on; calls not reached within
    3 days given up; tries that never finished freed after 20 minutes;
  - each end of a try: not placed (ours: back in the queue, the try not counted; theirs: given up),
    no answer (a try used), answered and talked (done, and the lead they asked on done), answered
    with nobody speaking (a try used); at most 3 callbacks to one number in 7 days;
  - the dialer: what Vobiz is sent (numbers without +, ?oc=<id>, the hang-up URL's token), what each
    Vobiz answer does, mock mode, and the hang-up callback (a wrong token is a 404);
  - the agent: ?oc= read, From and To swapped, a call marked outbound that isn't ours refused with
    nothing said, the opening and the note, the model ending the call (<<END_CALL>> never spoken),
    and the record closing its queue row;
  - OUTBOUND, OUTBOUND_ANSWER_URL and OUTBOUND_MAX_LIVE (config.py).

Needs the laptop's Postgres (dev/compose.yaml).

    python test_outbound.py
"""

import asyncio
import json
import sys
import time as clock_time
import uuid
import warnings
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from call_fakes import FakeLLM, end_call, phone_call  # noqa: E402  (sets fake keys first)

import httpx  # noqa: E402
import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import dialer  # noqa: E402
from dashboard.config import ConfigError, load_dashboard_settings  # noqa: E402
from dashboard.db import Database  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.vobiz_api import MockVobiz, Unclear  # noqa: E402
from dashboard.wallets import WalletRules  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import settings  # noqa: E402
from voice_agent import call_records, outbound, telephony, vobiz  # noqa: E402
from voice_agent.call_records import Route, record_from  # noqa: E402
from voice_agent.sanitize import ReplyFilter  # noqa: E402

failures = 0
IST = ZoneInfo("Asia/Kolkata")
AUTH_ID, TOKEN = "MA_TESTACCOUNT01", "tok_" + "x" * 20
ANSWER = "https://callvilo.example/vobiz/answer/" + "s" * 24


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:400]}" if detail != "" and not ok else ""))


def next_monday() -> datetime:
    """Next week's Monday, midnight India time: every claim below is in its future."""
    today = datetime.now(IST).replace(hour=0, minute=0, second=0, microsecond=0)
    return today + timedelta(days=7 - today.weekday() + 7)


MON = next_monday()


def mon(hour: int, minute: int = 0, days: int = 0) -> datetime:
    return MON + timedelta(days=days, hours=hour, minutes=minute)


# ---------------------------------------------------------------------------------------- pure

def pure() -> None:
    print("the queue id on the answer URL, and From and To")
    oid = str(uuid.uuid4())
    check("?oc= read as a queue id", outbound.queue_id(oid.upper()) == oid and outbound.queue_id(" " + oid) == oid)
    check("  anything else: none", [outbound.queue_id(x) for x in ("", "x", "1; DROP", oid + "0")] == [""] * 4)
    req = vobiz.parse_call_request({"CallUUID": "u-1", "From": "918047090001", "To": "919800000201",
                                    "Direction": "outbound", "oc": oid})
    check("the answer request keeps it", req.outbound_id == oid and req.direction == "outbound")
    pending = vobiz.PendingCalls()
    pending.add(req)
    line = telephony.VobizTelephony(pending, url_call_id="u-1")
    started = line.parse({"event": "start", "start": {"callId": "u-1", "streamId": "S-1",
                                                      "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000}}})
    check("a call we placed: the person is From, our number To (as on a call they made)",
          (started.from_number, started.to_number, started.direction, started.outbound_id)
          == ("919800000201", "918047090001", "outbound", oid), started)
    pending.add(vobiz.parse_call_request({"CallUUID": "u-2", "From": "919800000201", "To": "918047090001",
                                          "Direction": "inbound"}))
    started = telephony.VobizTelephony(pending, url_call_id="u-2").parse(
        {"event": "start", "start": {"callId": "u-2", "streamId": "S-2",
                                     "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000}}})
    check("an inbound call: left as it is", (started.from_number, started.to_number, started.direction)
          == ("919800000201", "918047090001", "inbound"))
    pending.add(vobiz.parse_call_request({"CallUUID": "u-3", "From": "918047090001", "To": "919800000201",
                                          "Direction": "outbound-api", "oc": oid}))
    started = telephony.VobizTelephony(pending, url_call_id="u-3").parse(
        {"event": "start", "start": {"callId": "u-3", "streamId": "S-3",
                                     "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000}}})
    check("however Vobiz words the direction, our queue id makes it ours", (started.from_number, started.direction)
          == ("919800000201", "outbound"), started)

    print("\nthe opening, and the note on every request")
    asked = datetime(2026, 12, 13, 20, 0, tzinfo=timezone.utc)  # Monday 14 Dec, 1:30 am in India
    ctx = outbound.Outbound(id=oid, workspace_id=None, employee_id=None, to_number="+919800000201",
                            purpose="callback", consent_at=asked, consent_said="tomorrow evening",
                            name="Ravi", summary="Asked about a 3 kW rooftop system.", language="te")
    text, lang = outbound.opening(ctx, "Swathi", "Example Solar", "en")
    check("English: their name, who is calling, that it is an AI, why, and is it a good time",
          lang == "en" and text.startswith("Hello, am I speaking with Ravi? This is Swathi from Example Solar.")
          and "AI assistant" in text and "as you asked" in text and text.endswith("Is this a good time to talk?"), text)
    text, _ = outbound.opening(outbound.Outbound(**{**ctx.__dict__, "name": ""}), "", "Example Solar", "en")
    check("  no name, no agent name: plain hello, 'the assistant'",
          text.startswith("Hello? This is the assistant from Example Solar."), text)
    check("  Telugu, Hindi, and (28 Dec) Tamil, Kannada and Malayalam too, each asking if it's a good time",
          outbound.opening(ctx, "Swathi", "Example Solar", "te")[1] == "te"
          and "రవి" not in outbound.opening(ctx, "Swathi", "Example Solar", "te")[0]
          and "Ravi గారితో" in outbound.opening(ctx, "Swathi", "Example Solar", "te")[0]
          and outbound.opening(ctx, "Swathi", "Example Solar", "hi")[1] == "hi"
          and outbound.opening(ctx, "Swathi", "Example Solar", "ta")[1] == "ta"
          and "பேச வசதியா இருக்குமா" in outbound.opening(ctx, "Swathi", "Example Solar", "ta")[0]
          and outbound.opening(ctx, "Swathi", "Example Solar", "kn")[1] == "kn"
          and outbound.opening(ctx, "Swathi", "Example Solar", "ml")[1] == "ml"
          and outbound.opening(ctx, "Swathi", "Example Solar", "bn")[1] == "en")
    check("the language: theirs, any of the six (28 Dec), else the employee's first ('Opens in')",
          outbound.language_of(ctx, ("en", "te")) == "te" and outbound.language_of(ctx, ("hi", "en")) == "te"
          and outbound.language_of(outbound.Outbound(**{**ctx.__dict__, "language": ""}), ("hi", "en")) == "hi"
          and outbound.language_of(outbound.Outbound(**{**ctx.__dict__, "language": "bn"}), ("kn",)) == "kn"
          and outbound.language_of(outbound.Outbound(**{**ctx.__dict__, "language": ""}), ()) == "en")
    for lang in ("en", "te", "hi", "ta", "kn", "ml"):
        for step, lines in outbound.PIPELINE_OPENING.items():
            if "{" in lines[lang].replace("{name_q}", "").replace("{agent}", "").replace("{business}", "").replace(
                    "{why}", "").replace("{course}", "").replace("{at}", ""):
                check(f"  Pipeline {step} in {lang}: only the known slots", False, lines[lang])
    check("every outbound note: a wrong number or the wrong person gets a sorry, no offer, and the call ends",
          all("wrong number, or they are not the person you meant to call" in text
              for text in (outbound.NOTE, outbound.REMINDER_NOTE, outbound.PIPELINE_NOTE, outbound.campaign_script.NOTE)))
    check("a noted name said aloud only if it looks like one",
          [outbound._name(x) for x in ("Ravi Kumar", "  Asha  ", "9800000201", "R2D2", "<b>", "x" * 40)]
          == ["Ravi Kumar", "Asha", "", "", "", "x" * 30])
    check("pipeline calls never bring up fees or payment (29 Dec: no fee talked about by the AI)",
          "Never bring up fees or payment yourself" in outbound.PIPELINE_NOTE)
    check("callback and pipeline calls: 'cheppandi' / 'free-gaane unnanu' mean go on (29 Dec 8:42)",
          all('"Cheppandi"' in text and "free-gaane unnanu" in text and "if you can't tell, go on" in text
              for text in (outbound.NOTE, outbound.PIPELINE_NOTE)))
    note = outbound.note(ctx, "Example Solar")
    check("the note: who, when (India's day), what they said and wanted, and how to end the call",
          "Ravi called Example Solar on Monday 14 December" in note and '("tomorrow evening")' in note
          and "3 kW rooftop" in note and outbound.END_CALL in note and "not one you received" in note, note)
    check("  with nothing noted: still says why", "This person called" in outbound.note(
        outbound.Outbound(**{**ctx.__dict__, "name": "", "consent_said": "", "summary": "", "consent_at": None}), "X"))

    print("\nthe model ends the call: <<END_CALL>> is never spoken")
    for label, pieces in (("at the end", ["Thank you, goodbye! ", "<<END_CALL>>"]),
                          ("split across deltas", ["Thank you, goodbye! <<END", "_CA", "LL>>"]),
                          ("before the full stop", ["Thank you, goodbye <<END_CALL>>."]),
                          ("without its brackets", ["Thank you, goodbye! END_CALL"]),
                          ("one bracket each side", ["Thank you, goodbye! <END_CALL>"]),
                          ("mid-reply", ["Okay. <<END_CALL>> Thank you, goodbye!"])):
        f = ReplyFilter(max_tokens=300, whole_sentences=True, never_say=outbound.NEVER_SAY)
        said = "".join(f.feed(p) for p in pieces) + f.finish(truncated=False)
        check(f"{label}: {said.strip()!r}", "END" not in said and "<" not in said and ">" not in said
              and "goodbye" in said and outbound.wants_to_end("".join(pieces)))
    check("a reply without it: the call goes on", not outbound.wants_to_end("Sure, I can help. When suits you?"))


def config() -> None:
    print("\nOUTBOUND, OUTBOUND_ANSWER_URL, OUTBOUND_MAX_LIVE")
    base = {"CALLVILO_ENV": "development", "DATABASE_URL": "x", "CALLVILO_SECRET": "s" * 40, "OTP_SENDER": "dev"}
    loaded = load_dashboard_settings(base)
    check("off by default, 2 at once", (loaded.outbound, loaded.outbound_answer_url, loaded.outbound_max_live) == ("off", "", 2))
    check("mock on a laptop", load_dashboard_settings({**base, "OUTBOUND": "mock"}).outbound == "mock")
    check("the answer URL is never in the settings' repr", ANSWER not in repr(
        load_dashboard_settings({**base, "OUTBOUND_ANSWER_URL": ANSWER})))
    live = {**base, "OUTBOUND": "live", "VOBIZ_AUTH_ID": AUTH_ID, "VOBIZ_AUTH_TOKEN": TOKEN,
            "OUTBOUND_ANSWER_URL": ANSWER, "CREDITS": "1"}
    check("live with the keys, the URL and credits", load_dashboard_settings(live).outbound == "live")
    prod = {"CALLVILO_ENV": "production", "DATABASE_URL": "x", "CALLVILO_SECRET": "s" * 40}
    for label, env, why in (
            ("not a mode", {**base, "OUTBOUND": "on"}, "OUTBOUND must be one of"),
            ("mock in production", {**prod, "OUTBOUND": "mock"}, "OUTBOUND=mock is for a laptop"),
            ("live without the keys", {k: v for k, v in live.items() if not k.startswith("VOBIZ")}, "the Vobiz keys"),
            ("live without the URL", {**live, "OUTBOUND_ANSWER_URL": ""}, "OUTBOUND_ANSWER_URL"),
            ("live without credits", {**live, "CREDITS": "0"}, "CREDITS=1"),
            ("a URL not the agent's answer URL", {**base, "OUTBOUND_ANSWER_URL": "https://x.example/vobiz/stream/" + "s" * 20},
             "must be the agent's"),
            ("an http URL", {**base, "OUTBOUND_ANSWER_URL": ANSWER.replace("https", "http")}, "must be the agent's"),
            ("a short secret", {**base, "OUTBOUND_ANSWER_URL": "https://x.example/vobiz/answer/short"}, "must be the agent's"),
            ("0 at once", {**base, "OUTBOUND_MAX_LIVE": "0"}, "1 to 10"),
            ("11 at once", {**base, "OUTBOUND_MAX_LIVE": "11"}, "1 to 10")):
        try:
            load_dashboard_settings(env)
            check(f"refused: {label}", False)
        except ConfigError as exc:
            check(f"refused: {label}", why in str(exc), exc)


# -------------------------------------------------------------------------------- the database

def db(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        cursor = admin.execute(sql, args)
        return cursor.fetchall() if cursor.description else []


def as_role(url: str, sql: str, *args):
    with psycopg.connect(url, autocommit=True) as conn:
        cursor = conn.execute(sql, args)
        return cursor.fetchall() if cursor.description else []


def business(urls, name: str, number: str) -> tuple:
    """A workspace with a live employee answering `number`, callbacks on (Mon to Sat, 10 am to 7 pm,
    3 tries 2 hours apart): (workspace id, employee id)."""
    ws = db(urls, "INSERT INTO workspaces (name) VALUES (%s) RETURNING id", name)[0][0]
    emp = db(urls, "INSERT INTO employees (workspace_id, name, status) VALUES (%s, 'Swathi', 'live') RETURNING id", ws)[0][0]
    db(urls, "INSERT INTO phone_numbers (workspace_id, e164, employee_id) VALUES (%s, %s, %s)", ws, number, emp)
    db(urls, "INSERT INTO callout_settings (workspace_id, callbacks_on, on_since, from_time, to_time, days,"
             " max_attempts, retry_gap_min) VALUES (%s, true, now(), '10:00', '19:00', '{1,2,3,4,5,6}', 3, 120)"
             " ON CONFLICT (workspace_id) DO UPDATE SET callbacks_on = true, on_since = now()", ws)
    return ws, emp


def lead(urls, ws, emp, number: str, due: datetime, outcome: str = "call_back", name: str = "Ravi") -> tuple:
    """A call that asked for a call back at `due`, and its lead: (call id, lead id, queue id or None)."""
    call = db(urls, "INSERT INTO calls (workspace_id, provider, provider_call_id, direction, from_number, started_at,"
                    " summary, language) VALUES (%s, 'vobiz', gen_random_uuid()::text, 'inbound', %s, now(),"
                    " 'Asked about a 3 kW system.', 'te-IN') RETURNING id", ws, number)[0][0]
    row = db(urls, "INSERT INTO leads (workspace_id, call_id, employee_id, caller_number, fields, outcome, callback_at)"
                   " VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id", ws, call, emp, number,
             json.dumps({"name": name, "callback_time": "tomorrow"}), outcome, due)[0][0]
    queued = db(urls, "SELECT id FROM outbound_calls WHERE lead_id = %s", row)
    return call, row, (queued[0][0] if queued else None)


def claim(urls, now: datetime, live: int = 5, min_balance: int = 0, check_balance: bool = False) -> list:
    return [r[0] for r in as_role(urls.dashboard, "SELECT id FROM claim_due_callbacks(%s, %s, %s, %s)",
                                  now, live, min_balance, check_balance)]


def row(urls, oid) -> tuple:
    return db(urls, "SELECT status, attempts, result FROM outbound_calls WHERE id = %s", oid)[0]


def queue(urls) -> None:
    print("\nthe claim: what is called, and when")
    ws, emp = business(urls, "Example Solar", "+918047090001")
    ws2, emp2 = business(urls, "Other Solar", "+918047090002")
    _, ravi_lead, ravi = lead(urls, ws, emp, "+919800000201", mon(11, days=-1))  # due Sunday 11 am
    _, asha_lead, asha = lead(urls, ws, emp, "+919800000202", mon(11, 30, days=-1), name="Asha")
    _, _, other = lead(urls, ws2, emp2, "+919800000301", mon(12, days=-1))
    check("three queued (two businesses)", all((ravi, asha, other)))
    check("Sunday (not one of its days): none", claim(urls, mon(12, days=-1)) == [])
    check("Monday 9:30 am (before 10): none", claim(urls, mon(9, 30)) == [])
    check("Monday 7:30 pm (after 7): none", claim(urls, mon(19, 30)) == [])
    check("a line at most: the one due first", claim(urls, mon(11), live=1) == [ravi])
    check("  its try counted, our number noted", db(
        urls, "SELECT status, attempts, from_number, last_try_at FROM outbound_calls WHERE id = %s", ravi)
          == [("calling", 1, "+918047090001", mon(11))])
    check("  no line free: none", claim(urls, mon(11), live=1) == [])
    check("one at a time per business: the other business's, not Asha's", claim(urls, mon(11)) == [other])

    print("\nVobiz would not place it")
    check("ours (wallet, rate, number): back in the queue, the try not counted", as_role(
        urls.dashboard, "SELECT outbound_not_placed(%s, 'Our Vobiz balance is too low to call', true)", other)
          == [("queued",)] and row(urls, other) == ("queued", 0, "Our Vobiz balance is too low to call"))
    check("  the gap set to end 5 minutes from now", db(
        urls, "SELECT last_try_at + interval '120 minutes' - now() BETWEEN interval '4 minutes' AND interval '5 minutes'"
              " FROM outbound_calls WHERE id = %s", other) == [(True,)])
    check("  tried again 5 minutes on, not after the 2-hour gap", claim(urls, mon(11)) == [other])
    check("theirs (a bad number): given up", as_role(
        urls.dashboard, "SELECT outbound_not_placed(%s, 'Vobiz would not place the call (HTTP 400)', false)", other)
          == [("gave_up",)] and row(urls, other)[0] == "gave_up")

    print("\neach end of a try")
    check("Vobiz took it: its request id kept", as_role(urls.dashboard, "SELECT outbound_placed(%s, 'req-1')", ravi)
          == [(True,)] and db(urls, "SELECT provider_call_id FROM outbound_calls WHERE id = %s", ravi) == [("req-1",)])
    check("no answer: back in the queue, a try used", as_role(urls.dashboard, "SELECT outbound_hangup(%s)", ravi)
          == [("queued",)] and row(urls, ravi) == ("queued", 1, "No answer"))
    check("  told twice: nothing more", as_role(urls.dashboard, "SELECT outbound_hangup(%s)", ravi) == [(None,)])
    check("half an hour on: not Ravi (2 hours apart), so Asha", claim(urls, mon(11, 30)) == [asha])
    got = as_role(urls.agent, "SELECT workspace_id, to_number, from_number, name, summary, language, consent_said"
                              " FROM outbound_answered(%s, 'CALL-UUID-A')", asha)
    check("answered (the agent): who, from which number, what they asked, in what language",
          got == [(ws, "+919800000202", "+918047090001", "Asha", "Asked about a 3 kW system.", "te-IN", "tomorrow")], got)
    check("  only once", as_role(urls.agent, "SELECT count(*) FROM outbound_answered(%s, 'x')", asha) == [(0,)])
    check("  the hang-up after an answer: left for the record", as_role(
        urls.dashboard, "SELECT outbound_hangup(%s)", asha) == [(None,)] and row(urls, asha)[0] == "calling")
    result_call = db(urls, "INSERT INTO calls (workspace_id, provider, provider_call_id, direction, from_number,"
                           " started_at) VALUES (%s, 'vobiz', 'CALL-UUID-A', 'outbound', '+919800000202', now())"
                           " RETURNING id", ws)[0][0]
    check("they talked: done, with the call, and the lead they asked on is done", as_role(
        urls.agent, "SELECT outbound_finished(%s, %s, true, 'Talked: booked')", asha, result_call) == [("done",)]
          and db(urls, "SELECT status, result, result_call_id FROM outbound_calls WHERE id = %s", asha)
          == [("done", "Talked: booked", result_call)]
          and db(urls, "SELECT done FROM leads WHERE id = %s", asha_lead) == [(True,)])
    check("  a second record for it: nothing", as_role(
        urls.agent, "SELECT outbound_finished(%s, %s, true, 'x')", asha, result_call) == [(None,)])

    check("1 pm, 2 hours after Ravi's try: Ravi, try 2", claim(urls, mon(13)) == [ravi] and row(urls, ravi)[1] == 2)
    as_role(urls.agent, "SELECT * FROM outbound_answered(%s, 'u-r2')", ravi)
    check("answered, nobody spoke: a try used", as_role(urls.agent, "SELECT outbound_finished(%s, NULL, false, '')", ravi)
          == [("queued",)] and row(urls, ravi) == ("queued", 2, "Answered, but nobody spoke"))
    check("3 pm: try 3", claim(urls, mon(15)) == [ravi])
    as_role(urls.dashboard, "SELECT outbound_hangup(%s)", ravi)
    check("  no answer on the last try: given up, said why", row(urls, ravi) == ("gave_up", 3, "No answer after 3 tries"))
    check("  and never claimed again", claim(urls, mon(17)) == [])
    check("the lead of a call given up stays open for the team", db(
        urls, "SELECT done FROM leads WHERE id = %s", ravi_lead) == [(False,)])

    print("\nwho may be called, and from where")
    _, _, kiran = lead(urls, ws2, emp2, "+919800000302", mon(10, days=1))  # Tuesday 10 am
    tue = mon(11, days=1)
    for label, broken, fixed in (
            ("the employee paused", "UPDATE employees SET status = 'paused' WHERE id = %s", "UPDATE employees SET status = 'live' WHERE id = %s"),
            ("its number's rent unpaid", "UPDATE phone_numbers SET rent_stopped_at = now() WHERE employee_id = %s",
             "UPDATE phone_numbers SET rent_stopped_at = NULL WHERE employee_id = %s"),
            ("its number paused", "UPDATE phone_numbers SET status = 'paused' WHERE employee_id = %s",
             "UPDATE phone_numbers SET status = 'active' WHERE employee_id = %s"),
            ("the business paused", "UPDATE workspaces SET status = 'paused' WHERE id = (SELECT workspace_id FROM employees WHERE id = %s)",
             "UPDATE workspaces SET status = 'active' WHERE id = (SELECT workspace_id FROM employees WHERE id = %s)"),
            ("callbacks turned off", "UPDATE callout_settings SET callbacks_on = false, on_since = NULL WHERE workspace_id = (SELECT workspace_id FROM employees WHERE id = %s)",
             "UPDATE callout_settings SET callbacks_on = true, on_since = now() WHERE workspace_id = (SELECT workspace_id FROM employees WHERE id = %s)")):
        db(urls, broken, emp2)
        check(f"{label}: not called", claim(urls, tue) == [])
        db(urls, fixed, emp2)
    db(urls, "INSERT INTO do_not_call (workspace_id, number, source) VALUES (%s, '+919800000302', 'team')", ws2)
    check("on the do-not-call list: cancelled, never called", claim(urls, tue) == [] and row(urls, kiran)[0] == "cancelled")
    db(urls, "DELETE FROM do_not_call WHERE workspace_id = %s", ws2)
    db(urls, "UPDATE outbound_calls SET status = 'queued', closed_at = NULL, result = '' WHERE id = %s", kiran)
    check("credit checked, none: not called", claim(urls, tue, min_balance=1000, check_balance=True) == [])
    db(urls, "INSERT INTO credit_ledger (workspace_id, kind, amount_paise) VALUES (%s, 'topup', 1500)", ws2)
    check("  ₹15 against ₹10 needed: called", claim(urls, tue, min_balance=1000, check_balance=True) == [kiran])

    print("\nthe sweeps")
    check("a try with no end after 20 minutes: freed, the try counted", claim(urls, tue + timedelta(minutes=25)) == []
          and row(urls, kiran) == ("queued", 1, "The last try did not finish"))
    _, _, late = lead(urls, ws2, emp2, "+919800000303", mon(11, days=-4))
    check("not reached within 3 days of the time asked: given up", claim(urls, mon(9)) == [] and row(urls, late)
          == ("gave_up", 0, "Not reached within 3 days of the time they asked for"))

    print("\nat most 3 callbacks to one number in 7 days")
    made = []
    for _ in range(4):
        made.append(lead(urls, ws2, emp2, "+919800000304", mon(12, days=2))[2])
        db(urls, "UPDATE outbound_calls SET status = 'done', closed_at = now() WHERE to_number = '+919800000304'"
                 " AND status = 'queued'")
    check("the 4th request is not queued", all(made[:3]) and made[3] is None, made)

    print("\nwho may run what")
    for label, url, sql in (("the agent can't claim", urls.agent, "SELECT * FROM claim_due_callbacks(now(), 1, 0, false)"),
                            ("the dashboard can't mark answered", urls.dashboard, "SELECT * FROM outbound_answered(gen_random_uuid(), '')"),
                            ("the dashboard can't close with a record", urls.dashboard,
                             "SELECT outbound_finished(gen_random_uuid(), NULL, true, '')"),
                            ("nobody but the owner runs the helper", urls.dashboard,
                             "SELECT queue_retry_or_give_up(gen_random_uuid(), 'x')")):
        try:
            as_role(url, sql)
            check(label, False)
        except psycopg.errors.InsufficientPrivilege:
            check(label, True)


# ---------------------------------------------------------------------------------- the dialer

def dial_settings(urls, **extra):
    return settings(urls.dashboard, OUTBOUND="mock", OUTBOUND_ANSWER_URL=ANSWER, DASHBOARD_URL="https://app.example",
                    **extra)


async def dialing(urls) -> None:
    print("\nthe dialer (mock Vobiz)")
    ws, emp = business(urls, "Dial Solar", "+918047090003")
    s = dial_settings(urls)
    db_ = Database(urls.dashboard)
    await db_.open()
    try:
        _, _, first = lead(urls, ws, emp, "+919800000401", mon(10))
        calls = dialer.MockCalls()
        calls.mode = "live"  # as a real line: the try stays 'calling' until Vobiz or the agent ends it
        out = await dialer.dial_once(db_, calls, s, None, now=mon(11))
        body = calls.placed[0] if calls.placed else {}
        oid = str(first)
        check("one placed", [o for o, _ in out] == [oid] and "placed (try 1)" in out[0][1], out)
        check("  numbers as digits, no +", (body.get("from"), body.get("to")) == ("918047090003", "919800000401"), body)
        check("  the agent's answer URL with our queue id", body.get("answer_url") == f"{ANSWER}?oc={oid}")
        check("  the hang-up URL on the dashboard, with its token",
              body.get("hangup_url") == f"https://app.example{dialer.HANGUP_PATH}/{oid}/{dialer.token(s.secret, oid)}")
        check("  no machine detection (it hung up on a real hello, 28 Dec); an 11-minute limit; 45 s of ringing",
              (body.get("machine_detection"), body.get("time_limit"), body.get("ring_timeout")) == (None, 660, 45))
        check("  never hangup_on_ring (it cuts answered calls 45 s after ringing began)", "hangup_on_ring" not in body, body)
        check("  its Vobiz request id kept", db(urls, "SELECT status, provider_call_id LIKE 'mock-%%' FROM outbound_calls"
                                                      " WHERE id = %s", oid) == [("calling", True)])
        check("the token: only for its own id", dialer.token_ok(s.secret, oid, dialer.token(s.secret, oid))
              and not dialer.token_ok(s.secret, str(uuid.uuid4()), dialer.token(s.secret, oid))
              and not dialer.token_ok(s.secret, oid, "") and len(dialer.token(s.secret, oid)) == 40)

        print("\nthe hang-up callback")
        app = create_app(s, calls=dialer.MockCalls(), watch_dialer=False, watch_notices=False)
        with TestClient(app, follow_redirects=False) as client:
            path = f"{dialer.HANGUP_PATH}/{oid}/"
            check("a wrong token: 404, nothing changed", client.post(path + "0" * 40, data={"CallStatus": "completed"})
                  .status_code == 404 and row(urls, oid)[0] == "calling")
            check("not an id: 404", client.post(f"{dialer.HANGUP_PATH}/nope/{'0' * 40}").status_code == 404)
            r = client.post(path + dialer.token(s.secret, oid), data={"CallStatus": "completed", "CallUUID": "x"})
            check("Vobiz's own, never answered: 200, a try used", r.status_code == 200 and r.text == "ok\n"
                  and row(urls, oid) == ("queued", 1, "No answer"), (r.status_code, row(urls, oid)))
            check("  told again: 200, nothing more", client.post(path + dialer.token(s.secret, oid)).status_code == 200
                  and row(urls, oid)[1] == 1)

        print("\nwhat each Vobiz answer does")
        _, _, second = lead(urls, ws, emp, "+919800000402", mon(10))
        alerts = []

        async def alert(text):
            alerts.append(text)

        db(urls, "UPDATE outbound_calls SET status = 'cancelled', closed_at = now() WHERE id = %s", oid)
        calls = dialer.MockCalls(fail=[dialer.NotPlaced("Our Vobiz balance is too low to call", retry=True)])
        calls.mode = "live"
        out = await dialer.dial_once(db_, calls, s, None, now=mon(14), alert=alert)
        check("ours to fix: back in the queue, the try not counted, and we are told",
              row(urls, second) == ("queued", 0, "Our Vobiz balance is too low to call")
              and alerts == ["a callback could not be placed: Our Vobiz balance is too low to call"], (out, alerts))
        calls.fail = [Unclear("Vobiz did not answer")]
        out = await dialer.dial_once(db_, calls, s, None, now=mon(14))
        check("no answer from Vobiz: left 'calling', never sent twice", row(urls, second)[:2] == ("calling", 1)
              and "unclear" in out[0][1] and calls.placed == [])
        db(urls, "UPDATE outbound_calls SET status = 'queued', attempts = 0, last_try_at = NULL WHERE id = %s", second)
        calls.fail = [dialer.NotPlaced("Vobiz would not place the call (HTTP 400)", retry=False)]
        await dialer.dial_once(db_, calls, s, None, now=mon(14), alert=alert)
        check("theirs: given up, no alert", row(urls, second)[0] == "gave_up" and len(alerts) == 1)

        print("\nmock mode, and credit")
        _, _, third = lead(urls, ws, emp, "+919800000403", mon(10))
        out = await dialer.dial_once(db_, dialer.MockCalls(), s, None, now=mon(15))
        check("mock: nobody dialled, counted as no answer", row(urls, third) == ("queued", 1, "No answer")
              and "mock" in out[0][1], out)
        credit = dial_settings(urls, CREDITS="1")
        try:
            await dialer.dial_once(db_, dialer.MockCalls(), credit, None, now=mon(18))
            check("credits on with no pricing: nobody dialled", False)
        except RuntimeError:
            check("credits on with no pricing: nobody dialled", row(urls, third)[1] == 1)
        prices = SimpleNamespace(per_minute={"standard": 500, "premium": 700})
        check("a business needs 2 minutes at the dearer rate", dialer.min_balance(prices) == 1400
              and dialer.min_balance(None) == 0)
        await dialer.dial_once(db_, dialer.MockCalls(), credit, prices, now=mon(18))
        check("  without it: not called", row(urls, third)[1] == 1)

        print("\nour Vobiz wallet comes first (15 Dec 2026: below Rs 0 Vobiz fails outgoing calls)")
        gws, gemp = business(urls, "Guard Solar", "+918047090019")
        _, _, fourth = lead(urls, gws, gemp, "+919800000404", mon(10))
        today = datetime.now(ZoneInfo("Asia/Kolkata")).date()
        wallet = MockVobiz(wallet_rupees=Decimal("639.99"))  # ₹50 floor + a ₹500 renewal in 2 days with GST = ₹640
        wallet.owned["+918047090019"] = {"app_id": "x", "status": "active", "fee": Decimal("500"),
                                         "next_billing": today + timedelta(days=2)}
        ticks = [1000.0]
        guard = dialer.WalletGuard(reader=wallet, rules=WalletRules(), gst=lambda: Decimal("1.18"), clock=lambda: ticks[0])
        alerts.clear()
        calls = dialer.MockCalls()
        calls.mode = "live"
        out = await dialer.dial_once(db_, calls, s, None, now=mon(16), alert=alert, guard=guard)
        check("₹0.01 short of the floor and the renewals due: nobody claimed or dialled, no try used",
              out[0][0] == "wallet" and calls.placed == [] and row(urls, fourth)[:2] == ("queued", 0), (out, row(urls, fourth)))
        check("  we are told why, with the amounts", len(alerts) == 1 and "outbound calls held" in alerts[0]
              and "₹639.99" in alerts[0] and "₹640.00" in alerts[0] and "renewals due in 5 days" in alerts[0], alerts)
        wallet.wallet_rupees = Decimal("10000")
        reads = len(wallet.calls)
        ticks[0] += 60
        out = await dialer.dial_once(db_, calls, s, None, now=mon(16), alert=alert, guard=guard)
        check("a reading is kept 5 minutes: still held, Vobiz not asked again, no second alert",
              out[0][0] == "wallet" and len(wallet.calls) == reads and len(alerts) == 1, (out, wallet.calls))
        ticks[0] += dialer.WALLET_CHECK_S
        out = await dialer.dial_once(db_, calls, s, None, now=mon(16), alert=alert, guard=guard)
        check("topped up: read again, and the call goes out", out and out[0][0] == str(fourth)
              and "placed" in out[0][1] and len(calls.placed) == 1, out)
        db(urls, "UPDATE outbound_calls SET status = 'cancelled', closed_at = now() WHERE id = %s", fourth)
        _, _, fifth = lead(urls, gws, gemp, "+919800000405", mon(10))
        wallet.fail["wallet"] = dialer.VobizError("Vobiz is down")
        ticks[0] += dialer.WALLET_CHECK_S
        out = await dialer.dial_once(db_, calls, s, None, now=mon(16), alert=alert, guard=guard)
        check("Vobiz unreadable: nobody dialled, and we are told", out[0][0] == "wallet" and "could not be read" in out[0][1]
              and row(urls, fifth)[:2] == ("queued", 0) and len(alerts) == 2 and "Vobiz is down" in alerts[1], (out, alerts))
        ticks[0] += dialer.WALLET_CHECK_S
        wallet.fail["owned"] = dialer.VobizError("still down")
        await dialer.dial_once(db_, calls, s, None, now=mon(16), alert=alert, guard=guard)
        check("  still held a few minutes later: no new alert yet", len(alerts) == 2, alerts)
        ticks[0] += dialer.WALLET_ALERT_S
        wallet.fail["owned"] = dialer.VobizError("still down")
        await dialer.dial_once(db_, calls, s, None, now=mon(16), alert=alert, guard=guard)
        check("  an hour on: told again", len(alerts) == 3, alerts)
        nowhere = dialer.WalletGuard(reader=None, rules=WalletRules(), gst=lambda: Decimal("1.18"))
        out = await dialer.dial_once(db_, calls, s, None, now=mon(16), guard=nowhere)
        check("Vobiz not readable here (VOBIZ_INVENTORY mock): nobody dialled", out[0][0] == "wallet"
              and "can't be read here" in out[0][1] and row(urls, fifth)[:2] == ("queued", 0), out)
        bad_rates = dialer.WalletGuard(reader=MockVobiz(), rules=WalletRules(), gst=lambda: 1 / 0)
        out = await dialer.dial_once(db_, calls, s, None, now=mon(16), guard=bad_rates)
        check("  nor when the GST rate can't be read", out[0][0] == "wallet" and "could not be read" in out[0][1], out)
    finally:
        await db_.close()


async def live_vobiz() -> None:
    print("\nVobiz's Make a Call (an httpx mock)")
    seen = []

    def answer(status, payload):
        def handler(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            return httpx.Response(status, json=payload)
        return httpx.MockTransport(handler)

    body = dialer.request_body(from_e164="+918047090001", to_e164="+919800000201", answer_url=ANSWER,
                               hangup_url="https://app.example/h")
    calls = dialer.LiveCalls(AUTH_ID, TOKEN, transport=answer(200, {"api_id": "a", "message": "Call fired",
                                                                    "request_uuid": "req-uuid-1"}))
    got = await calls.make_call(body)
    sent = seen[-1]
    check("POST /Account/<id>/Call/ with our keys and the body; the request id back",
          got == "req-uuid-1" and sent.method == "POST" and sent.url.path == f"/api/v1/Account/{AUTH_ID}/Call/"
          and sent.headers["X-Auth-ID"] == AUTH_ID and json.loads(sent.content) == body, (got, sent.url))
    for label, status, payload, want in (
            ("402 (our wallet)", 402, {"error": "insufficient balance"}, ("NotPlaced", True)),
            ("429 (too many calls)", 429, {}, ("NotPlaced", True)),
            ("401 (our keys)", 401, {}, ("NotPlaced", True)),
            ("'from number not owned'", 400, {"error": "From number not owned by account"}, ("NotPlaced", True)),
            ("another 400 (their number)", 400, {"error": "invalid to"}, ("NotPlaced", False)),
            ("404", 404, None, ("NotPlaced", False)),
            ("500: unknown whether it went out", 502, None, ("Unclear", None)),
            ("200 without a request id", 200, {"message": "Call fired"}, ("Unclear", None))):
        calls = dialer.LiveCalls(AUTH_ID, TOKEN, transport=answer(status, payload))
        try:
            await calls.make_call(body)
            check(label, False)
        except dialer.NotPlaced as exc:
            check(f"{label}: {'back in the queue' if exc.retry else 'given up'}", want == ("NotPlaced", exc.retry), exc)
        except Unclear:
            check(f"{label}: unclear, never resent", want[0] == "Unclear")
    try:
        await dialer.LiveCalls(AUTH_ID, TOKEN, transport=answer(200, {})).make_call({**body, "to": "12"})
        check("not a phone number: never sent", False)
    except dialer.NotPlaced:
        check("not a phone number: never sent", True)


# ----------------------------------------------------------------------------------- the agent

async def until(test, seconds: float) -> bool:
    for _ in range(int(seconds / 0.05)):
        if test():
            return True
        await asyncio.sleep(0.05)
    return test()


async def agent(urls) -> None:
    print("\nthe agent: a call marked outbound")
    ws, emp = business(urls, "Agent Solar", "+918047090004")
    _, asked_on, oid = lead(urls, ws, emp, "+919800000501", mon(10))
    as_role(urls.dashboard, "SELECT id FROM claim_due_callbacks(%s, 5, 0, false)", mon(11))
    oid = str(oid)
    check("(being called now)", row(urls, oid)[0] == "calling")

    def started(outbound_id: str) -> telephony.CallStarted:
        return telephony.CallStarted(call_id="CALL-OUT-1", stream_id="S", from_number="919800000501",
                                     to_number="918047090004", sample_rate=8000, summary="", direction="outbound",
                                     outbound_id=outbound_id)

    call, wire = phone_call(FakeLLM())
    await call.on_start(started(""))
    check("no queue id: hung up with nothing said", wire.closed and not wire.audio and call.placed is None)
    await end_call(call)
    call, wire = phone_call(FakeLLM())
    call.router = None
    check("no router (one fixed employee): refused", not await call.claim_outbound(started(oid)))
    await end_call(call)
    call, wire = phone_call(FakeLLM())
    call.router = SimpleNamespace(url=urls.agent)
    check("an id not being called: refused", not await call.claim_outbound(started(str(uuid.uuid4()))))
    check("ours: claimed, with who and why", await call.claim_outbound(started(oid))
          and (call.placed.name, call.placed.to_number, call.placed.language, call.placed.consent_said)
          == ("Ravi", "+919800000501", "te", "tomorrow"), call.placed)
    check("  answered once only (a second stream for it is refused)", not await call.claim_outbound(started(oid)))
    await end_call(call)
    broken = SimpleNamespace(url="postgresql://nobody@127.0.0.1:1/none")
    call, wire = phone_call(FakeLLM())
    call.router = broken
    check("the queue unreadable: refused, not guessed", not await call.claim_outbound(started(oid)))
    await end_call(call)

    print("\nthe call itself")
    placed = outbound.Outbound(id=oid, workspace_id=ws, employee_id=emp, to_number="+919800000501", purpose="callback",
                               consent_at=datetime.now(timezone.utc), consent_said="tomorrow", name="Ravi")
    llm = FakeLLM("Sure, I will call you tomorrow at five. Thank you, goodbye! <<END_CALL>>")
    call, wire = phone_call(llm)
    call.placed = placed
    call.opening_text = "Hello, am I speaking with Ravi? This is Swathi."
    check("its first line is the opening, not the greeting", call.first_line == call.opening_text)
    call.on_stt_event(SimpleNamespace(kind="final", text="Not now, call me tomorrow at five.", language="en-IN"))
    closed = await until(lambda: wire.closed, 6.0)
    sent = llm.requests[0]["messages"] if llm.requests else []
    check("every request carries why we called", any("This is a call you are making" in str(m.get("content")) for m in sent))
    check("the model ended it: its goodbye played, then the call ended",
          closed and call._hang_up_after == "reply-1" and "checkpoint reply-1" in [w for _, w in wire.events],
          [w for _, w in wire.events][-5:])
    spoken = " ".join(call.tts.texts())
    check("  the marker never spoken", "END" not in spoken and "<" not in spoken and "goodbye" in spoken, spoken)
    await end_call(call)
    llm = FakeLLM("Sure. What size of system are you thinking of?")
    call, wire = phone_call(llm)
    call.placed = placed
    call.on_stt_event(SimpleNamespace(kind="final", text="Yes, now is fine.", language="en-IN"))
    await until(lambda: llm.requests and call.state == "listening", 3.0)
    await asyncio.sleep(0.5)
    check("a reply without it: the call goes on", not wire.closed and call._hang_up_after is None)
    await end_call(call)
    llm = FakeLLM("We can help with that. <<END_CALL>>")
    call, wire = phone_call(llm)
    call.on_stt_event(SimpleNamespace(kind="final", text="Do you install in Guntur?", language="en-IN"))
    await until(lambda: call.tts.texts(), 3.0)
    await asyncio.sleep(0.5)
    check("a call they made: the marker is not spoken, and does not hang up",
          not wire.closed and call._hang_up_after is None and "END" not in " ".join(call.tts.texts()))
    await end_call(call)

    print("\nthe record closes its queue row")
    t0 = float(int(clock_time.time()) - 60)

    def record(oid_: str, caller: str, turns: list, outcome: str):
        return record_from({"id": f"CALL-{uuid.uuid4()}", "caller": caller, "callee": "918047090004", "started": t0,
                            "ended": t0 + 40, "turns": turns}, provider="vobiz", greeting="Hello, am I speaking with Ravi?",
                           language="en", end_reason="agent hung up", summary="Booked a site visit.",
                           outcome=outcome, route=Route(ws, employee_id=emp), direction="outbound", outbound_id=oid_)

    said = await call_records.write(urls.agent, record(oid, "919800000501", [
        {"n": 1, "at": t0 + 5, "transcript": "Yes, book a visit for Saturday.", "language": "en", "reply": "Done."}], "booked"))
    result_call = db(urls, "SELECT result_call_id FROM outbound_calls WHERE id = %s", oid)[0][0]
    check("they talked: done, with the call; the lead they asked on done", row(urls, oid) == ("done", 1, "Talked: booked")
          and db(urls, "SELECT direction FROM calls WHERE id = %s", result_call) == [("outbound",)]
          and db(urls, "SELECT done FROM leads WHERE id = %s", asked_on) == [(True,)], (row(urls, oid), said))
    check("  said in the log", "the callback is now done" in said, said)

    _, _, again = lead(urls, ws, emp, "+919800000502", mon(10))
    as_role(urls.dashboard, "SELECT id FROM claim_due_callbacks(%s, 5, 0, false)", mon(11))
    as_role(urls.agent, "SELECT * FROM outbound_answered(%s, 'u')", again)
    await call_records.write(urls.agent, record(str(again), "919800000502", [
        {"n": 1, "at": t0 + 5, "transcript": "Busy now, call me on Monday evening.", "language": "en",
         "reply": "Okay, Monday evening."}], "call_back"))
    rows = db(urls, "SELECT status FROM outbound_calls WHERE to_number = '+919800000502' ORDER BY created_at")
    check("'call me on Monday': this one done, a new callback queued from the new call",
          rows == [("done",), ("queued",)], rows)

    _, _, silent = lead(urls, ws, emp, "+919800000503", mon(10))
    as_role(urls.dashboard, "SELECT id FROM claim_due_callbacks(%s, 5, 0, false)", mon(11))
    as_role(urls.agent, "SELECT * FROM outbound_answered(%s, 'u')", silent)
    await call_records.write(urls.agent, record(str(silent), "919800000503", [], ""))
    check("nobody spoke: a try used, back in the queue", row(urls, silent) == ("queued", 1, "Answered, but nobody spoke"))


async def test_call(urls) -> None:
    print("\none test call by hand (./deploy.sh outbound-test, migrations/0028)")
    from dashboard import outbound_test

    ws, emp = business(urls, "Test Solar", "+918047090009")
    s = dial_settings(urls)
    said: list[str] = []
    db_ = Database(urls.dashboard)
    await db_.open()
    try:
        calls = dialer.MockCalls()
        calls.mode = "live"
        oid = await outbound_test.place(db_, calls, s, "+918047090009", "+919800000901", say=said.append)
        body = calls.placed[0] if calls.placed else {}
        got = db(urls, "SELECT status, attempts, from_number, consent_said, provider_call_id LIKE 'mock-%%'"
                       " FROM outbound_calls WHERE id = %s", oid)
        check("placed as the dialer would: 'calling' on its last try, from our number, marked a test",
              got == [("calling", 3, "+918047090009", "Test call (./deploy.sh outbound-test)", True)]
              and body.get("answer_url") == f"{ANSWER}?oc={oid}" and body.get("to") == "919800000901", (got, said))
        check("  refused while it is being made", await outbound_test.place(
            db_, calls, s, "+918047090009", "+919800000902", say=said.append) is None
              and "already being made" in said[-1], said[-1:])
        as_role(urls.dashboard, "SELECT outbound_hangup(%s)", oid)
        end = await outbound_test.follow(db_, oid, seconds=2, poll_s=0.05, say=said.append)
        check("unanswered: closed, never left to be tried again, said as it was (one try, no count)",
              end == ("gave_up", False, "No answer"), end)
        for label, frm, to, why in (("a number that isn't ours", "+918047099999", "+919800000903", "not ours"),
                                    ("not a phone number", "+918047090009", "12345", "not a phone number")):
            check(f"refused: {label}", await outbound_test.place(db_, calls, s, frm, to, say=said.append) is None
                  and why in said[-1], said[-1:])
        db(urls, "INSERT INTO do_not_call (workspace_id, number, source) VALUES (%s, '+919800000904', 'team')", ws)
        check("refused: a number on the do-not-call list", await outbound_test.place(
            db_, calls, s, "+918047090009", "+919800000904", say=said.append) is None and "do-not-call" in said[-1])
        calls.fail = [dialer.NotPlaced("Vobiz says the number we call from is not ours yet", retry=True)]
        check("Vobiz refuses: given up at once, said why", await outbound_test.place(
            db_, calls, s, "+918047090009", "+919800000905", say=said.append) is None
              and "not ours yet" in said[-1] and db(urls, "SELECT status FROM outbound_calls WHERE to_number ="
                                                          " '+919800000905'") == [("gave_up",)])
        check("the typed numbers: ours as +E.164, theirs as people type a mobile",
              (outbound_test.number("+918047090009", ours=True), outbound_test.number("98000 00901", ours=False),
               outbound_test.number("8047090009", ours=True)) == ("+918047090009", "+919800000901", None))
    finally:
        await db_.close()


def redaction() -> None:
    print("\nthe hang-up token never reaches a log")
    import logging

    import dashboard_app

    record = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d', None, None)
    oid = str(uuid.uuid4())
    record.args = ("127.0.0.1:1", "POST", f"{dialer.HANGUP_PATH}/{oid}/{'a' * 40}", "1.1", 200)
    dashboard_app.HideQueryStrings().filter(record)
    check("the dashboard's access log: the id kept, the token not", record.args[2]
          == f"{dialer.HANGUP_PATH}/{oid}/<secret>", record.args[2])
    from pathlib import Path
    caddy = (Path(__file__).parent / "deploy" / "Caddyfile").read_text()
    check("Caddy's access log masks it too", "(/vobiz/outbound-hangup/[^/?]+/)[^/?]+" in caddy and "${4}<secret>" in caddy)


def main() -> None:
    pure()
    config()
    redaction()
    asyncio.run(live_vobiz())
    with throwaway_database() as urls:
        queue(urls)
        asyncio.run(dialing(urls))
        asyncio.run(agent(urls))
        asyncio.run(test_call(urls))
    print(f"\n{'all ok' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
