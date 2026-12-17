"""Calls into Postgres (CALLS_TO_PG=1, voice_agent/call_records.py): what a finished call
becomes, that it is written once, and that Postgres being down or slow never holds up a call.
Needs the laptop's Postgres (dev/compose.yaml); makes and drops its own database. Fakes for
the LLM, TTS and phone line (call_fakes.py): no network, no API key, no real call.

    python test_call_records.py
"""

import asyncio
import json
import os
import socket
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

from call_fakes import FakeLLM, end_call, phone_call  # noqa: E402  (sets fake keys first)

import psycopg  # noqa: E402

from dashboard import import_employee  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from test_employee_import import example_employee  # noqa: E402
from voice_agent import call_records  # noqa: E402
from voice_agent.agent_db import e164, load_agent_db_settings  # noqa: E402
from voice_agent.call_cost import Use  # noqa: E402
from voice_agent.call_records import CallWriter, Route, record_from  # noqa: E402
from voice_agent.config import load_settings  # noqa: E402
from voice_agent.employee import load_employee  # noqa: E402
from voice_agent.ops import bus  # noqa: E402

failures = 0
NUMBER = "+918000000001"
T0 = float(int(time.time()) - 3600)  # an hour ago: inside the 90 days
CALL = {"id": "CALL-A", "caller": "919800000001", "callee": "08000000001", "started": T0, "ended": T0 + 75,
        "turns": [
            {"n": 1, "at": T0 + 6, "transcript": "Do you do rooftop solar?", "language": "en",
             "reply": "Yes, we install rooftop solar for homes.", "guards": [], "timings": {"total_ms": 1200}},
            {"n": 2, "at": T0 + 15, "transcript": "What is the warranty on inverters?", "language": "en",
             "reply": "I don't have that information, but the team can tell you.",
             "guards": ["said it doesn't have that fact"]},
            {"n": 3, "at": T0 + 30, "transcript": "నా పేరు రవి", "language": "te", "reply": "Thanks Ravi …",
             "interrupted": True, "guards": ["barge-in: interrupted after 0.8 s"]},
            {"n": 4, "at": T0 + 40, "transcript": "", "reply": "(interrupted before the caller heard any of it)",
             "interrupted": True},
            {"n": 5, "at": T0 + 60, "transcript": "okay bye", "language": "en", "reply": "(cached goodbye clip)"}],
        "details": [{"key": "name", "label": "Name", "value": "Ravi"},
                    {"key": "locality", "label": "Area / locality", "value": None}]}


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:400]}" if detail != "" and not ok else ""))


async def caller_says(call, llm, text: str) -> None:
    """The caller says `text` (as Sarvam's final transcript); returns once the reply has played."""
    asked = len(llm.requests)
    call.on_stt_event(SimpleNamespace(kind="final", text=text, language="en-IN"))
    deadline = time.monotonic() + 10
    while not (len(llm.requests) > asked and call.state == "listening"
               and (call._turn_task is None or call._turn_task.done())):
        assert time.monotonic() < deadline, "the reply never finished"
        await asyncio.sleep(0.01)


def closed_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


def numbers() -> None:
    print("numbers as phone_numbers.e164 holds them")
    for raw, want in (("918000000001", "+918000000001"), ("08000000001", "+918000000001"),
                      ("8000000001", "+918000000001"), ("+91 80000 00001", "+918000000001"),
                      ("00447700900123", "+447700900123"), ("", ""), ("anonymous", "")):
        check(f"{raw!r} -> {want!r}", e164(raw) == want, e164(raw))


def flags() -> None:
    print("\nthe flags")
    off = [load_agent_db_settings({}), load_agent_db_settings({"AGENT_DATABASE_URL": "x", "CALLS_TO_PG": "0"})]
    check("off unless set", not any(s.calls_to_pg or s.routing for s in off))
    on = load_agent_db_settings({"AGENT_DATABASE_URL": "postgresql://a", "CALLS_TO_PG": "1", "ROUTING": "db"})
    check("CALLS_TO_PG=1 and ROUTING=db switch them on", on.calls_to_pg and on.routing)
    lone = load_agent_db_settings({"CALLS_TO_PG": "1", "ROUTING": "db"})
    check("without AGENT_DATABASE_URL both stay off (the agent still starts)", not lone.calls_to_pg and not lone.routing)
    check("the URL (a password) is not in its repr", "postgresql" not in repr(on))


def the_record() -> None:
    print("\nwhat a finished call becomes")
    r = record_from(CALL, provider="vobiz", greeting="Hello, this is Example Solar.", language="en-IN",
                    end_reason="caller hung up", recording_path="vobiz/20261208-101500_CALL-A",
                    summary="Asked about rooftop solar.", outcome="call_back")
    speakers = [(t.speaker, t.text) for t in r.turns]
    check("the greeting first, then each caller line and reply, in order", speakers[:3] == [
        ("agent", "Hello, this is Example Solar."), ("caller", "Do you do rooftop solar?"),
        ("agent", "Yes, we install rooftop solar for homes.")], speakers)
    check("a reply is placed when it was heard (the turn's time plus its wait)",
          [t.at_ms for t in r.turns[1:3]] == [6000, 7200], [t.at_ms for t in r.turns])
    cut = r.turns[6]
    check("an interrupted reply keeps what was heard, marked as interrupted",
          cut.speaker == "agent" and cut.text == "Thanks Ravi" and cut.interrupted, cut)
    check("a reply cut before any of it played: an empty, interrupted turn",
          any(t.speaker == "agent" and t.text == "" and t.interrupted for t in r.turns))
    check("the goodbye clip is shown as what it says", r.turns[-1].text == "Okay, goodbye! Have a great day.")
    check("the question it had no fact for is noted, with the caller's turn",
          r.questions == ((3, "What is the warranty on inverters?", "en"),), r.questions)
    check("only the details the caller gave", r.details == {"name": "Ravi"}, r.details)
    check("numbers in E.164, the language without its region, the languages heard",
          (r.from_number, r.to_number, r.language, r.languages) == ("+919800000001", NUMBER, "en", ("en", "te")),
          (r.from_number, r.to_number, r.language, r.languages))
    check("an outcome it does not know is dropped", record_from(CALL, provider="v", greeting="", language="",
                                                                end_reason="", outcome="sold").outcome == "")


USAGE = (Use("line", "vobiz", billed_minutes=2), Use("stt", "sarvam:saaras:v4", audio_seconds=74.52),
         Use("tts", "sarvam:bulbul:v3", characters=212),
         Use("llm", "sarvam:qwen38-27b", input_tokens=9100, cached_tokens=2048, output_tokens=140, estimated=True),
         Use("details", "sarvam:qwen38-27b", input_tokens=592, output_tokens=81))


async def written(urls, ids) -> None:
    print("\nwritten to Postgres, as callvilo_agent")
    r = record_from(CALL, provider="vobiz", greeting="Hello.", language="en", end_reason="caller hung up",
                    recording_path="vobiz/x", summary="Asked about rooftop solar.", outcome="call_back", usage=USAGE)
    said = await call_records.write(urls.agent, r)
    check("the call, its turns, a lead, the unanswered question and its usage",
          said == "written: 10 turn(s), a lead, 1 unanswered question(s), 5 usage row(s)", said)
    with psycopg.connect(urls.admin) as conn:
        rows = conn.execute("SELECT u.kind, u.model, u.input_tokens, u.cached_tokens, u.output_tokens, u.characters,"
                            " u.audio_seconds::float, u.billed_minutes::float, u.estimated, u.ok, u.user_id,"
                            " u.workspace_id = c.workspace_id FROM usage_log u JOIN calls c ON c.id = u.call_id"
                            " WHERE c.provider_call_id = 'CALL-A' ORDER BY u.id").fetchall()
    check("its usage: a usage_log row per part, with the call's id and workspace, no user", rows == [
        ("call_line", "vobiz", 0, 0, 0, 0, 0.0, 2.0, False, True, None, True),
        ("call_stt", "sarvam:saaras:v4", 0, 0, 0, 0, 74.52, 0.0, False, True, None, True),
        ("call_tts", "sarvam:bulbul:v3", 0, 0, 0, 212, 0.0, 0.0, False, True, None, True),
        ("call_llm", "sarvam:qwen38-27b", 9100, 2048, 140, 0, 0.0, 0.0, True, True, None, True),
        ("call_details", "sarvam:qwen38-27b", 592, 0, 81, 0, 0.0, 0.0, False, True, None, True)], rows)
    with psycopg.connect(urls.agent, autocommit=True) as agent:
        try:
            agent.execute("SELECT count(*) FROM usage_log").fetchone()
            reads = True
        except psycopg.Error:
            reads = False
    check("the agent writes usage but cannot read it back", not reads)
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        try:
            conn.execute("INSERT INTO usage_log (workspace_id, kind, ok) VALUES (%s, 'call_llm', true)",
                         (ids["workspace_id"],))
            loose = True
        except psycopg.Error:
            loose = False
    check("a call's usage row needs its call", not loose)
    with psycopg.connect(urls.admin) as conn:
        call = conn.execute("SELECT workspace_id, employee_id, phone_number_id, employee_version_id, duration_s,"
                            " outcome, summary, recording_path FROM calls WHERE provider_call_id = 'CALL-A'").fetchone()
        check("in the dialled number's workspace, with its employee; no version (EMPLOYEE answered)",
              call[:4] == (ids["workspace_id"], ids["employee_id"], ids["phone_number_id"], None), call)
        check("its length, outcome, summary and recording", call[4:] == (75, "call_back", "Asked about rooftop solar.",
                                                                       "vobiz/x"), call)
        lead = conn.execute("SELECT caller_number, fields, outcome, done FROM leads").fetchone()
        check("the lead: the caller's number, what they gave, the outcome, not done",
              lead == ("+919800000001", {"name": "Ravi"}, "call_back", False), lead)
        turns = conn.execute("SELECT n, speaker, interrupted FROM transcript_turns ORDER BY n").fetchall()
        check("the turns, numbered from the greeting", [t[0] for t in turns] == list(range(10)), turns)
        q = conn.execute("SELECT question, turn_n FROM unanswered_questions").fetchone()
        check("the unanswered question", q == ("What is the warranty on inverters?", 3), q)
    again = await call_records.write(urls.agent, r)
    check("the same call again is not written twice", again == "already written", again)
    stranger = record_from({**CALL, "id": "CALL-B", "callee": "+918000009999"}, provider="vobiz", greeting="",
                           language="", end_reason="")
    said = await call_records.write(urls.agent, stranger)
    check("a number no workspace has: not written", said.startswith("not written"), said)
    with psycopg.connect(urls.admin) as conn:
        other = conn.execute("INSERT INTO workspaces (name) VALUES ('Other') RETURNING id").fetchone()[0]
    sneaky = record_from({**CALL, "id": "CALL-C"}, provider="vobiz", greeting="", language="", end_reason="")
    sneaky = call_records.CallRecord(**{**sneaky.__dict__, "route": Route(other, ids["phone_number_id"],
                                                                         ids["employee_id"])})
    try:
        await call_records.write(urls.agent, sneaky)
        refused = False
    except psycopg.Error:
        refused = True
    check("a route that mixes two workspaces is refused by the database", refused)


async def leads_or_not(urls) -> None:
    print("\nwhich calls are leads, and which fields to check (9 Dec 2026)")
    def made(call_id: str, outcome: str, *details: tuple[str, str, str]) -> call_records.CallRecord:
        return record_from({**CALL, "id": call_id, "details": [{"key": k, "label": k, "value": v, "check": c}
                                                               for k, v, c in details]},
                           provider="vobiz", greeting="Hello.", language="en", end_reason="caller hung up",
                           outcome=outcome)

    nobody = made("CALL-N1", "not_interested", ("name", "Rvai", "unconfirmed"))
    check("the checks come from the ops record, for the fields with a value",
          nobody.checks == {"name": "unconfirmed"}, nobody.checks)
    said = await call_records.write(urls.agent, nobody)
    check("not interested: the call is written, no lead",
          said.startswith("written:") and "no lead (not interested: a call, not a lead)" in said, said)
    named = made("CALL-N2", "not_interested", ("name", "Ravi", "confirmed"), ("locality", "Old Tonw", "unconfirmed"))
    said = await call_records.write(urls.agent, named)
    check("not interested, even with the name confirmed: no lead (17 Dec 2026: only Conversations)",
          "no lead (not interested: a call, not a lead)" in said, said)
    wrong = made("CALL-N10", "wrong_number", ("name", "Ravi", "confirmed"))
    check("a wrong number: never a lead", not call_records.is_lead(wrong))
    # 9 Dec 2026, Phase 4: "just asking" follows the same rule, and only the name or the area counts.
    asking = made("CALL-N5", "just_asking", ("name", "Rvai", "unconfirmed"), ("locality", "Old Tonw", "unconfirmed"))
    said = await call_records.write(urls.agent, asking)
    check("just asking, name and area unconfirmed: no lead",
          "no lead (just asking, no name or area confirmed)" in said, said)
    area = made("CALL-N6", "just_asking", ("name", "Rvai", "unconfirmed"), ("locality", "Old Town", "corrected"))
    said = await call_records.write(urls.agent, area)
    check("just asking, but the area corrected and confirmed: a lead", ", a lead," in said, said)
    other = made("CALL-N7", "not_interested", ("monthly_bill", "3000", "confirmed"))
    said = await call_records.write(urls.agent, other)
    check("not interested, only another field confirmed: no lead", "no lead (not interested" in said, said)
    silent = made("CALL-N8", "just_asking")
    check("just asking with nothing read back: not a lead", not call_records.is_lead(silent))
    check("booked with nothing confirmed: still a lead",
          call_records.is_lead(made("CALL-N9", "booked", ("name", "Rvai", "unconfirmed"))))
    fixed = made("CALL-N3", "call_back", ("name", "Ravi", "corrected"), ("locality", "Old Tonw", "unconfirmed"))
    unsure = made("CALL-N4", "call_back", ("name", "Rvai", "unconfirmed"))
    for r in (fixed, unsure):
        said = await call_records.write(urls.agent, r)
        check(f"{r.provider_call_id}: wants a call back, confirmed or not: a lead", ", a lead," in said, said)
    with psycopg.connect(urls.admin) as conn:
        rows = dict(conn.execute("SELECT c.provider_call_id, l.field_checks FROM calls c LEFT JOIN leads l"
                                 " ON l.call_id = c.id WHERE c.provider_call_id LIKE 'CALL-N%'").fetchall())
        turns = conn.execute("SELECT count(*) FROM transcript_turns t JOIN calls c ON c.id = t.call_id"
                             " WHERE c.provider_call_id = 'CALL-N1'").fetchone()[0]
    check("the call that is not a lead keeps its transcript, for Conversations", rows.get("CALL-N1", 0) is None
          and "CALL-N1" in rows and turns > 0, (rows, turns))
    check("each lead holds which of its fields the caller confirmed", {k: v for k, v in rows.items() if v} == {
        "CALL-N3": {"name": "corrected", "locality": "unconfirmed"},
        "CALL-N4": {"name": "unconfirmed"},
        "CALL-N6": {"name": "unconfirmed", "locality": "corrected"}}, rows)
    # migrations/0008 marks the leads from before it: nobody confirmed their name or locality.
    backfill = (Path(call_records.__file__).resolve().parents[1] / "dashboard" / "migrations" / "0008_lead_checks.sql")
    update = "UPDATE leads" + backfill.read_text().split("UPDATE leads", 1)[1]
    with psycopg.connect(urls.admin) as conn:
        ws = conn.execute("SELECT workspace_id FROM calls WHERE provider_call_id = 'CALL-N4'").fetchone()[0]
        old = conn.execute("INSERT INTO leads (workspace_id, fields) VALUES (%s, %s), (%s, %s), (%s, %s) RETURNING id",
                           (ws, json.dumps({"name": "Ravi", "locality": "", "monthly_bill": "3000"}),
                            ws, json.dumps({"monthly_bill": "3000"}), ws, json.dumps({"locality": "Kovur"}))).fetchall()
        conn.execute(update)
        marked = [conn.execute("SELECT field_checks FROM leads WHERE id = %s", (i,)).fetchone()[0] for (i,) in old]
        rows_after = dict(conn.execute("SELECT c.provider_call_id, l.field_checks FROM calls c JOIN leads l"
                                       " ON l.call_id = c.id WHERE c.provider_call_id LIKE 'CALL-N%'").fetchall())
        conn.rollback()
    check("0008 marks an older lead's given name and locality unconfirmed, nothing else",
          marked == [{"name": "unconfirmed"}, {}, {"locality": "unconfirmed"}], marked)
    check("and leaves the leads written with checks as they were",
          rows_after.get("CALL-N3") == {"name": "corrected", "locality": "unconfirmed"}
          and rows_after.get("CALL-N6") == {"name": "unconfirmed", "locality": "corrected"}, rows_after)
    check("a check that is not one of the three is dropped",
          made("CALL-N5", "call_back", ("name", "Ravi", "sure")).checks == {})


async def never_waits(urls) -> None:
    print("\nPostgres down, slow or full: the call never waits")
    dead = CallWriter(f"postgresql://callvilo_agent@127.0.0.1:{closed_port()}/none", timeout_s=2)
    dead.start()
    r = record_from(CALL, provider="vobiz", greeting="", language="", end_reason="")
    started = time.perf_counter()
    queued = dead.submit(r)
    took_ms = (time.perf_counter() - started) * 1000
    check(f"submit returns at once with Postgres down ({took_ms:.2f} ms)", queued and took_ms < 5, took_ms)
    await asyncio.sleep(0.5)
    check("the record is logged as dropped, and the writer keeps going",
          dead.dropped == 1 and not dead._task.done(), (dead.dropped, dead._task))
    await dead.stop()

    # A server that accepts the connection and never answers: the write's time limit ends it.
    hang = await asyncio.start_server(lambda r, w: asyncio.sleep(3600), "127.0.0.1", 0)
    port = hang.sockets[0].getsockname()[1]
    slow = CallWriter(f"postgresql://callvilo_agent@127.0.0.1:{port}/none", timeout_s=0.3, queue_max=2)
    slow.start()
    results = [slow.submit(record_from({**CALL, "id": f"S{i}"}, provider="v", greeting="", language="", end_reason=""))
               for i in range(4)]
    check("a full queue drops the newest record rather than waiting", results == [True, True, True, False]
          or results == [True, True, False, False], results)
    await asyncio.sleep(1.2)
    check("each stuck write is given up after its time limit", slow.dropped >= 3, slow.dropped)
    await slow.stop(wait_s=0.1)
    hang.close()

    ok = CallWriter(urls.agent)
    ok.start()
    ok.submit(record_from({**CALL, "id": "CALL-D"}, provider="vobiz", greeting="", language="", end_reason=""))
    await ok.stop()
    check("stop() writes what is waiting first", ok.written == 1, (ok.written, ok.dropped))


async def through_a_call(urls, employee) -> None:
    print("\na whole call on a fake Vobiz line, CALLS_TO_PG=1")
    writer = CallWriter(urls.agent)
    writer.start()
    llm = FakeLLM("We install rooftop solar in Sampletown.", "Thank you, the team will call you back.")
    llm.completion = json.dumps({"name": "Asha", "locality": "Old Town", "callback_time": None, "monthly_bill": "2500",
                                 "roof_type": None, "ownership": None, "subsidy_interest": "yes",
                                 "summary": "Wants rooftop solar for her home; asked for a call back.",
                                 "outcome": "call_back"})
    call, wire = phone_call(llm, employee=employee)
    call.records = writer
    bus.call_started(call.call_id, source="vobiz (agent)", caller="9800000002", callee="918000000001")
    await caller_says(call, llm, "Do you install rooftop solar?")
    await caller_says(call, llm, "My name is Asha from Old Town, please call me back.")
    await end_call(call)
    await writer.stop()
    check("one post-call request, which asked for the summary and outcome too",
          len(llm.completions) == 1 and '"outcome"' in llm.completions[0][0]["content"])
    with psycopg.connect(urls.admin) as conn:
        row = conn.execute("SELECT c.summary, c.outcome, l.fields->>'name', l.fields->>'locality',"
                           " (SELECT count(*) FROM transcript_turns t WHERE t.call_id = c.id)"
                           " FROM calls c JOIN leads l ON l.call_id = c.id WHERE c.provider_call_id = %s",
                           (call.call_id,)).fetchone()
    check("the call is in Postgres with its summary, outcome, lead and turns",
          row == ("Wants rooftop solar for her home; asked for a call back.", "call_back", "Asha", "Old Town", 5), row)
    with psycopg.connect(urls.admin) as conn:
        kinds = dict(conn.execute("SELECT u.kind, u.estimated FROM usage_log u JOIN calls c ON c.id = u.call_id"
                                  " WHERE c.provider_call_id = %s", (call.call_id,)).fetchall())
        notes = conn.execute("SELECT u.input_tokens, u.output_tokens FROM usage_log u JOIN calls c ON c.id = u.call_id"
                             " WHERE c.provider_call_id = %s AND u.kind = 'call_details'", (call.call_id,)).fetchone()
    check("and what it used: the line, the voice, the replies (estimated: stopped streams have no counts)"
          " and the post-call notes (counted)",
          kinds == {"call_line": False, "call_tts": False, "call_llm": True, "call_details": False}
          and notes == (592, 81), (kinds, notes))
    check("the same usage in the ops history, priced", [u["part"] for u in bus.calls[call.call_id]["usage"]]
          == ["line", "tts", "llm", "details"] and "cost" in bus.calls[call.call_id], bus.calls[call.call_id].get("usage"))

    plain = FakeLLM("Hello.")
    plain.completion = '{"name": "Ravi"}'
    call, wire = phone_call(plain, employee=employee)
    bus.call_started(call.call_id, source="vobiz (agent)", caller="9800000003", callee="918000000001")
    await caller_says(call, plain, "hello")
    await end_call(call)
    check("CALLS_TO_PG off: the post-call request asks for no summary or outcome, and nothing is written",
          '"outcome"' not in plain.completions[0][0]["content"] and call.records is None)
    check("but it does say whether the name was confirmed, on /ops: no read-back, so not",
          [(d["key"], d["check"]) for d in bus.calls[call.call_id]["details"] if d["value"]] == [("name", "unconfirmed")],
          bus.calls[call.call_id]["details"])


async def read_back_call(urls, employee) -> None:
    print("\nreading the name back (READ_BACK, on unless off)")
    import exotel_app
    writer = CallWriter(urls.agent)
    writer.start()
    llm = FakeLLM("Sure. What is your name?", "Asha, did I get that right?", "Thanks. Which area is your house in?",
                  "Thank you, our team will call you back.")
    llm.completion = json.dumps({"name": "Asha", "locality": "Old Town", "callback_time": None, "monthly_bill": None,
                                 "roof_type": None, "ownership": None, "subsidy_interest": None,
                                 "read_back": {"name": "confirmed", "locality": "confirmed"},
                                 "summary": "Gave her name and area for a call back.", "outcome": "call_back"})
    call, wire = phone_call(llm, employee=employee)
    call.records = writer
    bus.call_started(call.call_id, source="vobiz (agent)", caller="9800000004", callee="918000000001")
    for said in ("Please collect my details.", "Asha.", "Yes.", "Old Town."):
        await caller_says(call, llm, said)
    await end_call(call)
    await writer.stop()
    notes = [[m["content"] for m in r["messages"] if m["role"] == "system" and m["content"].startswith("Reading back:")]
             for r in llm.requests]
    check("every reply request carries the read-back note, naming the name and the area",
          len(notes) == 4 and all(len(n) == 1 for n in notes) and "their name" in notes[0][0]
          and "locality" in notes[0][0], notes)
    check("the post-call request asks whether each was confirmed", '"read_back"' in llm.completions[0][0]["content"])
    with psycopg.connect(urls.admin) as conn:
        checks = conn.execute("SELECT l.field_checks FROM calls c JOIN leads l ON l.call_id = c.id"
                              " WHERE c.provider_call_id = %s", (call.call_id,)).fetchone()
    check("the name was read back and the caller said yes: confirmed; the area was never read back, so the"
          " model's 'confirmed' is not taken: unconfirmed",
          checks == ({"name": "confirmed", "locality": "unconfirmed"},), checks)

    os.environ["READ_BACK"] = "off"
    try:
        off = FakeLLM("Hello.")
        call, wire = phone_call(off, employee=employee)
        bus.call_started(call.call_id, source="vobiz (agent)", caller="9800000005", callee="918000000001")
        await caller_says(call, off, "hello")
        await end_call(call)
    finally:
        del os.environ["READ_BACK"]
    check("READ_BACK=off: no read-back note, the request as before 9 Dec", not any(
        m["content"].startswith("Reading back:") for m in off.requests[0]["messages"]))
    seen = {}
    for value in (None, "", "on", "1", "off", "OFF ", "0", "no", "false"):
        os.environ.pop("READ_BACK", None) if value is None else os.environ.__setitem__("READ_BACK", value)
        seen[value] = exotel_app.read_back_on()
    os.environ.pop("READ_BACK", None)
    check("READ_BACK: on when unset, empty or on; off for off, 0, no, false",
          [k for k, v in seen.items() if v] == [None, "", "on", "1"], seen)


async def keyterms_on_the_line(employee) -> None:
    print("\nthe areas it serves, as Sarvam keyterms (STT_KEYTERMS, off unless on)")
    import exotel_app
    from voice_agent import stt as stt_module

    made: list[dict] = []

    class FakeSTT:
        def __init__(self, api_key, **kw):
            made.append(kw)
            self.model, self.keyterms = "saaras:v4", stt_module.keyterm_list(kw.get("keyterms"))
            self.sample_rate, self.audio_bytes = kw.get("sample_rate", 8000), 0

        async def stream(self, chunks):
            return
            yield

    real = stt_module.SarvamSTT
    stt_module.SarvamSTT = FakeSTT
    try:
        for flag in (None, "1"):
            os.environ.pop("STT_KEYTERMS", None) if flag is None else os.environ.__setitem__("STT_KEYTERMS", flag)
            call, wire = phone_call(FakeLLM(), employee=employee)
            await call._transcribe_loop()
    finally:
        stt_module.SarvamSTT = real
        os.environ.pop("STT_KEYTERMS", None)
    check("its business name, its short form and its areas, from employee.json", employee.stt_keyterms == ("Example Solar", "Example", "Old Town", "Lake View Colony"),
          employee.stt_keyterms)
    check("STT_KEYTERMS unset: none sent, the session as before", made[0].get("keyterms") == (), made[0])
    check("STT_KEYTERMS=1: they are sent", tuple(made[1].get("keyterms")) == ("Example Solar", "Example", "Old Town", "Lake View Colony"), made[1])
    seen = {}
    for value in (None, "", "0", "off", "1", "on", "ON "):
        os.environ.pop("STT_KEYTERMS", None) if value is None else os.environ.__setitem__("STT_KEYTERMS", value)
        seen[value] = exotel_app.stt_keyterms_on()
    os.environ.pop("STT_KEYTERMS", None)
    check("STT_KEYTERMS: on only for 1 or on", [k for k, v in seen.items() if v] == ["1", "on", "ON "], seen)


async def recordings_timeline(employee) -> None:
    print("\nthe recording's timeline (for the dashboard to mix the two files)")
    import exotel_app
    llm = FakeLLM("One two three four five six.", "Seven eight nine.")
    call, wire = phone_call(llm, employee=employee)
    call.records = CallWriter("postgresql://unused")
    call.first_media_at = 0.0
    await caller_says(call, llm, "hello")
    await asyncio.sleep(0.3)
    await caller_says(call, llm, "hello again")
    folder = exotel_app.RECORDINGS_ROOT / "vobiz"
    call.inbound.extend(b"\x00\x00" * 8000)
    call.write_recordings()
    timeline = json.loads(next(folder.glob(f"*{call.call_id}_timeline.json")).read_text())
    check("a segment for each stretch of agent audio, at when it played",
          len(timeline["out"]) == 2 and timeline["out"][0][0] == 0 and timeline["out"][1][1] > timeline["out"][0][1],
          timeline)
    check("the recording's path is kept for the record", call.recording_stem.startswith("vobiz/"))
    for task in call._tasks:
        task.cancel()


def retention(urls, ids) -> None:
    print("\nretention: 90 days")
    with psycopg.connect(urls.admin) as conn:
        conn.execute("SELECT set_config('app.workspace_id', %s, false)", (str(ids["workspace_id"]),))
        old = conn.execute(
            "INSERT INTO calls (workspace_id, provider, provider_call_id, direction, started_at, created_at)"
            " VALUES (%s, 'vobiz', 'OLD', 'inbound', now() - interval '91 days', now() - interval '91 days')"
            " RETURNING id", (ids["workspace_id"],)).fetchone()[0]
        conn.execute("INSERT INTO transcript_turns (workspace_id, call_id, n, speaker, text) VALUES (%s, %s, 0, 'caller', 'x')",
                     (ids["workspace_id"], old))
        conn.execute("INSERT INTO leads (workspace_id, call_id, created_at) VALUES (%s, %s, now() - interval '91 days')",
                     (ids["workspace_id"], old))
        conn.execute("INSERT INTO usage_log (workspace_id, call_id, kind, characters, ok) VALUES (%s, %s, 'call_tts', 99, true)",
                     (ids["workspace_id"], old))
        before = conn.execute("SELECT count(*) FROM calls").fetchone()[0]
    counts = asyncio.run(call_records.prune_database(urls.agent))
    with psycopg.connect(urls.admin) as conn:
        left = conn.execute("SELECT count(*) FROM calls").fetchone()[0]
        turns = conn.execute("SELECT count(*) FROM transcript_turns WHERE call_id = %s", (old,)).fetchone()[0]
        used = conn.execute("SELECT count(*) FROM usage_log WHERE call_id = %s", (old,)).fetchone()[0]
        kept = conn.execute("SELECT count(*) FROM usage_log WHERE call_id IS NOT NULL").fetchone()[0]
    check("the old call, its turns, its lead and its usage go; newer calls stay",
          counts == {"calls_deleted": 1, "leads_deleted": 1, "questions_deleted": 0} and left == before - 1 and turns == 0
          and used == 0 and kept > 0, (counts, before, left, turns, used, kept))
    try:
        asyncio.run(call_records.prune_database(urls.agent, days=7))
        short = False
    except psycopg.Error:
        short = True
    check("the agent cannot ask for less than 30 days", short)
    with psycopg.connect(urls.agent, autocommit=True) as agent:
        try:
            agent.execute("DELETE FROM calls")
            deleted = True
        except psycopg.Error:
            deleted = False
    check("the agent role cannot delete calls itself", not deleted)

    folder = Path(tempfile.mkdtemp())
    (folder / "vobiz").mkdir()
    for name, age_days in (("old_in.wav", 91), ("old_out.wav", 91), ("old_timeline.json", 91), ("new_in.wav", 3)):
        path = folder / "vobiz" / name
        path.write_bytes(b"x")
        os.utime(path, (time.time() - age_days * 86400,) * 2)
    gone = call_records.prune_recordings(folder)
    check("recordings older than 90 days are deleted, newer ones kept",
          gone == 3 and [p.name for p in (folder / "vobiz").iterdir()] == ["new_in.wav"], gone)


def main() -> None:
    numbers()
    flags()
    the_record()
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        example_employee(Path(tmp))
        os.environ["EMPLOYEES_DIR"] = tmp
        employee = load_employee(load_settings(), "examplesolar")
        ids = import_employee.load(urls.admin, import_employee.export("examplesolar"),
                                   owner_email="owner@example.com", number=NUMBER)
        asyncio.run(written(urls, ids))
        asyncio.run(leads_or_not(urls))
        asyncio.run(never_waits(urls))
        asyncio.run(through_a_call(urls, employee))
        asyncio.run(read_back_call(urls, employee))
        asyncio.run(keyterms_on_the_line(employee))
        asyncio.run(recordings_timeline(employee))
        retention(urls, ids)
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
