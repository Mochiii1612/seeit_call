"""Checks for noting what the caller said after the call (voice_agent/details.py), storing it
with the call (voice_agent/ops_store.py, ops.py) and the one-shot request it makes
(GroqLLM.complete, against a fake Groq). No network, no API key.

    python test_details.py
"""

import asyncio
import json
import sqlite3
import sys
import tempfile
from pathlib import Path

import httpx

from voice_agent import details
from voice_agent.details import Detail
from voice_agent.llm import GroqLLM
from voice_agent.ops import OpsBus
from voice_agent.ops_store import OpsStore

FIELDS = (Detail("name", "Name", "their name"), Detail("locality", "Area / locality", "the area"),
          Detail("monthly_bill", "Monthly electricity bill", "their bill"),
          Detail("subsidy_interest", "Interested in subsidy", "whether they want the subsidy"))
CALL = {"id": "c1", "turns": [
    {"n": 1, "transcript": "నా పేరు రవి, మేము వేదాయపాలెంలో ఉంటాము", "reply": "Thanks Ravi. What is your monthly bill?"},
    {"n": 2, "transcript": "About 3000 rupees", "reply": "Noted."},
    {"n": 3, "transcript": "okay bye", "reply": "(cached goodbye clip)"}]}
failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail)[:300] if detail != '' and not ok else ''}")


class Model:
    def __init__(self, reply="", error=None, delay=0.0):
        self.reply, self.error, self.delay, self.asked = reply, error, delay, []

    async def complete(self, messages, *, max_tokens=None, temperature=None):
        self.asked.append((messages, max_tokens, temperature))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error:
            raise self.error
        return self.reply


def parsing() -> None:
    print("the model's answer")
    good = details.parse('Here you go:\n```json\n{"name": "Ravi", "locality": "Vedayapalem", "monthly_bill": "3000 rupees",'
                         ' "subsidy_interest": true, "phone": "98480 00000"}\n```', FIELDS)
    check("JSON inside a code fence and chatter is found; exactly the expected keys come back",
          good == {"name": "Ravi", "locality": "Vedayapalem", "monthly_bill": "3000 rupees", "subsidy_interest": "yes"}, good)
    check("a key it was not asked for (a phone number) is dropped", "phone" not in good)
    blanks = details.parse('{"name": null, "locality": "", "monthly_bill": "not mentioned", "subsidy_interest": "Unknown."}', FIELDS)
    check("null, empty, 'not mentioned' and 'unknown' all mean not given", blanks == dict.fromkeys(blanks) and len(blanks) == 4, blanks)
    check("a missing key means not given", details.parse('{"name": "Ravi"}', FIELDS)["locality"] is None)
    check("a long value is cut", len(details.parse('{"name": "%s"}' % ("x" * 500), FIELDS)["name"]) == details.MAX_VALUE_CHARS)
    check("whitespace is tidied", details.parse('{"name": "  Ravi \\n Kumar "}', FIELDS)["name"] == "Ravi Kumar")
    check("no JSON at all: None", details.parse("Sorry, I cannot help with that.", FIELDS) is None)
    check("broken JSON: None", details.parse('{"name": "Ravi",}', FIELDS) is None)
    check("a JSON list, not an object: None", details.parse('["Ravi"]', FIELDS) is None)


def transcript() -> None:
    print("\nthe transcript it reads")
    text = details.transcript_of(CALL, greeting="Hello, this is a demo assistant.")
    check("the greeting, then each turn's caller words and reply",
          text.splitlines()[:3] == ["Assistant: Hello, this is a demo assistant.",
                                    "Caller: నా పేరు రవి, మేము వేదాయపాలెంలో ఉంటాము", "Assistant: Thanks Ravi. What is your monthly bill?"])
    check("a goodbye clip is not a reply", "(cached goodbye clip)" not in text and "Caller: okay bye" in text)
    long = {"turns": [{"transcript": f"turn {n} " + "words " * 40, "reply": "ok"} for n in range(100)]}
    cut = details.transcript_of(long)
    check("a long call keeps its start and its end, within the cap",
          len(cut) <= details.MAX_TRANSCRIPT_CHARS + 10 and "turn 0 " in cut and "turn 99 " in cut and "[...]" in cut)
    messages = details.messages(FIELDS, "Example Solar", text)
    check("the request names the business and every key, and says never to guess",
          "Example Solar" in messages[0]["content"] and all(f'"{d.key}"' in messages[0]["content"] for d in FIELDS)
          and "Never guess" in messages[0]["content"] and messages[1]["content"] == text)


async def extracting() -> None:
    print("\nthe request")
    model = Model('{"name": "Ravi", "locality": "Vedayapalem", "monthly_bill": "3000", "subsidy_interest": null}')
    found = await details.extract(model, FIELDS, "Example Solar", CALL)
    check("one request, at temperature 0, with a token cap; the details come back",
          len(model.asked) == 1 and model.asked[0][2] == 0.0 and model.asked[0][1] == details.MAX_TOKENS
          and found["locality"] == "Vedayapalem", found)
    for label, m in (("an error", Model(error=RuntimeError("429 Too Many Requests"))),
                     ("an answer that is not JSON", Model("I could not find anything."))):
        check(f"{label}: None, and nothing raised", await details.extract(m, FIELDS, "Example Solar", CALL) is None)
    details.TIMEOUT_S, saved = 0.05, details.TIMEOUT_S
    try:
        check("a request that takes too long: None", await details.extract(Model("{}", delay=1), FIELDS, "x", CALL) is None)
    finally:
        details.TIMEOUT_S = saved
    quiet = Model("{}")
    check("a caller who said nothing: no request",
          await details.extract(quiet, FIELDS, "x", {"turns": [{"transcript": " ", "reply": "Hello?"}]}) is None and not quiet.asked)
    check("an employee with no details: no request", await details.extract(quiet, (), "x", CALL) is None and not quiet.asked)


async def summary_and_outcome() -> None:
    print("\nthe summary and the outcome (CALLS_TO_PG=1): the same one request")
    plain, noted = details.messages(FIELDS, "Example Solar", "T"), details.messages(FIELDS, "Example Solar", "T", True)
    check("without notes the request is exactly as before: no summary, no outcome",
          '"summary"' not in plain[0]["content"] and '"outcome"' not in plain[0]["content"]
          and plain[0]["content"].endswith("Return only the JSON object."))
    check("with notes it asks for both, and names every outcome",
          '"summary"' in noted[0]["content"] and all(f'"{k}"' in noted[0]["content"] for k in details.OUTCOMES))
    model = Model('{"name": "Ravi", "locality": null, "monthly_bill": "3000", "subsidy_interest": "yes",'
                  ' "summary": "Wants rooftop solar  for his home; agreed to a site survey.", "outcome": "booked",'
                  ' "agreed_words": "Yes, Saturday works", "offered_words": "Shall I book the survey for Saturday at 11?"}')
    booked_call = {"id": "c1", "turns": CALL["turns"][:2] + [
        {"n": 3, "transcript": "Can someone come and see the roof?", "reply": "Shall I book the survey for Saturday at 11?"},
        {"n": 4, "transcript": "Yes, Saturday works.", "reply": "Booked for Saturday at 11."}]}
    notes = await details.extract_notes(model, FIELDS, "Example Solar", booked_call)
    check("one request; the details, the summary and the outcome come back",
          len(model.asked) == 1 and notes.details["name"] == "Ravi" and notes.details["locality"] is None
          and notes.summary == "Wants rooftop solar for his home; agreed to a site survey." and notes.outcome == "booked",
          notes)
    check("summary and outcome are not details", set(notes.details) == {d.key for d in FIELDS})
    check("a little more room for the two keys", model.asked[0][1] == details.NOTES_MAX_TOKENS)
    for raw, want in (("Call back", "call_back"), ("not-interested", "not_interested"), ("sold", ""), (None, "")):
        got = details.parse_notes(json.dumps({"name": "x", "outcome": raw}), FIELDS)
        check(f"outcome {raw!r} -> {want!r}", got.outcome == want, got)
    check("no summary given: empty", details.parse_notes('{"summary": null}', FIELDS).summary == "")
    check("a long summary is cut", len(details.parse_notes(json.dumps({"summary": "w " * 400}), FIELDS).summary)
          == details.MAX_SUMMARY_CHARS)
    check("failures are still None", await details.extract_notes(Model(error=RuntimeError("x")), FIELDS, "x", CALL) is None
          and await details.extract_notes(Model("nothing"), FIELDS, "x", CALL) is None)
    clash = (Detail("summary", "Summary", "x"),)
    asked = Model('{"summary": "a detail"}')
    got = await details.extract_notes(asked, clash, "x", CALL)
    check("a detail named summary: asked for the details only", got.details == {"summary": "a detail"}
          and got.outcome == "" and '"outcome"' not in asked.asked[0][0][0]["content"], got)


def storing() -> None:
    print("\nstored with the call")
    folder = Path(tempfile.mkdtemp(prefix="test_details_"))
    old = folder / "old.db"
    db = sqlite3.connect(old)  # the calls table as it was before the details column (the server's)
    db.executescript("""CREATE TABLE calls (id TEXT PRIMARY KEY, source TEXT, caller TEXT, callee TEXT,
        started REAL, ended REAL, summary TEXT, languages TEXT, risk INTEGER DEFAULT 0);
        INSERT INTO calls VALUES ('old-1', 'vobiz (agent)', '+910000000000', '+919000000001', 1, 2, 'stop', 'te', 0);""")
    db.commit()
    db.close()
    store = OpsStore(old)
    columns = [r[1] for r in store.db.execute("PRAGMA table_info(calls)")]
    check("an existing call history gets the details column, in place", "details" in columns, columns)
    check("and its calls are as they were, with no details",
          store.get("old-1")["summary"] == "stop" and store.get("old-1")["details"] is None)
    bus = OpsBus()
    bus.persist_to(store)
    bus.call_started("c2", source="test", caller="+910000000000")
    bus.turn_started("c2", 1, transcript="hi")
    bus.call_ended("c2", "caller hung up")
    noted = [{"key": d.key, "label": d.label, "value": v} for d, v in zip(FIELDS, ("Ravi", None, "3000", "yes"))]
    bus.call_details("c2", noted)
    check("the bus keeps them on the call and saves them", bus.calls["c2"]["details"] == noted
          and store.get("c2")["details"] == noted)
    bus.turn_update("c2", 1, reply="hello")  # any later save rewrites the row: the details must survive it
    check("a later save of the same call keeps them", store.get("c2")["details"] == noted)
    check("the history list carries them too (for the details badge)",
          next(c for c in store.search() if c["id"] == "c2")["details"] == noted)
    check("a call without details is stored with none", store.get("old-1")["details"] is None)


async def groq_complete() -> None:
    print("\nGroqLLM.complete, against a fake Groq")
    seen = []

    def groq(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        return httpx.Response(200, json={
            "id": "x", "object": "chat.completion", "created": 0, "model": "openai/gpt-oss-120b",
            "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": '{"name": "Ravi"}'}}],
            "usage": {"prompt_tokens": 812, "completion_tokens": 96, "total_tokens": 908}})

    llm = GroqLLM("groq-test", transport=httpx.MockTransport(groq))
    text = await llm.complete([{"role": "user", "content": "hi"}], max_tokens=600, temperature=0.0)
    await llm.aclose()
    body = seen[0] if seen else {}
    check("one request, not streamed, with the cap and temperature asked for, and low reasoning",
          len(seen) == 1 and body.get("stream") is False and body.get("max_tokens") == 600
          and body.get("temperature") == 0.0 and body.get("reasoning_effort") == "low", body)
    check("the reply text and the token counts", text == '{"name": "Ravi"}' and llm.last_usage.prompt_tokens == 812
          and llm.last_finish_reason == "stop")
    seen.clear()
    llm = GroqLLM("groq-test", model="qwen/qwen3.8-27b", transport=httpx.MockTransport(groq))
    await llm.complete([{"role": "user", "content": "hi"}])
    await llm.aclose()
    body = seen[0] if seen else {}
    check("LLM_MODEL=qwen/qwen3.8-27b: that model, with thinking off (reasoning_effort none)",
          body.get("model") == "qwen/qwen3.8-27b" and body.get("reasoning_effort") == "none", body)


def turns(*pairs) -> dict:
    """A call from (caller's words, the reply) pairs."""
    return {"turns": [{"n": n, "transcript": heard, "reply": reply} for n, (heard, reply) in enumerate(pairs, 1)]}


# Shaped like the two calls of 9 Dec 2026 (the names are made up): the agent repeated what it
# heard as a statement and went on, and the caller never said yes to it.
WENT_ON = turns(("Can you please collect my details?", "Sure. What is your name?"),
                ("Raagam.", "Thanks, Raagam. Which locality is your house in?"),
                ("Belhor.", "Okay, Belhor. What time would be best for our team to call you back?"),
                ("Mm.", "No problem. What time works best for a callback today?"))
SPELLED = turns(("Can you please collect my details?", "Sure. What is your name?"),
                ("K A V I T H A reddi.", "Got it, Kavitha Reddi. Which area or locality is your property in?"),
                ("Cut the call.", "(cached goodbye clip)"))
READ_BACK = turns(("Collect my details please.", "Sure. What is your name?"),
                  ("Raagam.", "Raagam, did I get that right?"),
                  ("No, Bhagyam.", "Sorry. Could you spell it for me?"),
                  ("B H A G Y A M.", "Bhagyam, did I get that right?"),
                  ("Yes.", "Thanks. Which area is your house in?"),
                  ("Kovur.", "Kovur, is that right?"),
                  ("Yes.", "Thank you, our team will call you back."))


async def reading_back() -> None:
    print("\nreading the name and area back (9 Dec 2026)")
    note = details.read_back_note(FIELDS)
    check("the note names what is read back, as a question, with a spelling when it is wrong",
          note.startswith("Reading back:") and "their name or the area" in note and "spell" in note
          and "did I get that right?" in note, note)
    check("an employee that collects neither: no note, and no read_back key asked for",
          details.read_back_note(FIELDS[2:]) == "" and "read_back" not in details.messages(FIELDS[2:], "x", "t")[0]["content"])
    asked = details.messages(FIELDS, "Example Solar", "t", notes=True)[0]["content"]
    check("the post-call request asks for read_back for name and locality, with the three answers",
          '"read_back"' in asked and '"name", "locality"' in asked
          and all(f'"{c}"' in asked for c in details.CHECKS), asked[-900:])

    check("the agent repeating the name as a statement is not a read-back",
          not details.read_back_asked(WENT_ON, "Raagam") and not details.read_back_asked(WENT_ON, "Belhor"))
    check("nor is 'Got it, <name>.' before the next question",
          not details.read_back_asked(SPELLED, "Kavitha Reddi"))
    check("a question with the value in it, answered, is",
          details.read_back_asked(READ_BACK, "Bhagyam") and details.read_back_asked(READ_BACK, "Kovur"))
    check("a value the agent never asked about is not, even in a call with read-backs",
          not details.read_back_asked(READ_BACK, "Nellore"))
    unanswered = turns(("Bhagyam.", "Bhagyam, did I get that right?"))
    check("a read-back the caller never answered (they hung up) is not", not details.read_back_asked(unanswered, "Bhagyam"))
    telugu = turns(("నా పేరు భాగ్యం", "భాగ్యం గారు, నేను సరిగ్గా విన్నానా?"), ("అవును", "Thanks."))
    check("a question in an Indian script counts (the name is in that script, the value in Latin)",
          details.read_back_asked(telugu, "Bhagyam"))

    reply = json.dumps({"name": "Bhagyam", "locality": "Kovur", "monthly_bill": None, "subsidy_interest": None,
                        "read_back": {"name": "corrected", "locality": "confirmed"},
                        "summary": "Wants a callback.", "outcome": "call_back"})
    notes = await details.extract_notes(Model(reply), FIELDS, "Example Solar", READ_BACK)
    check("a corrected name and a confirmed area, as the model says and the transcript shows",
          notes.checks == {"name": "corrected", "locality": "confirmed"}, notes.checks)
    claims = json.dumps({"name": "Kavitha Reddi", "locality": None, "read_back": {"name": "confirmed"},
                         "summary": "x", "outcome": "not_interested"})
    notes = await details.extract_notes(Model(claims), FIELDS, "Example Solar", SPELLED)
    check("the model says 'confirmed' but nobody asked the caller: unconfirmed",
          notes.checks == {"name": "unconfirmed"}, notes.checks)
    for label, given in (("no read_back at all", {}), ("an answer that is not one of the three", {"name": "yes"}),
                         ("read_back that is not an object", "confirmed")):
        text = json.dumps({"name": "Bhagyam", "locality": None, "read_back": given})
        got = (await details.extract_checked(Model(text), FIELDS, "x", READ_BACK)).checks
        check(f"{label}: unconfirmed, and nothing for a field not given", got == {"name": "unconfirmed"}, got)
    plain = await details.extract_checked(Model(reply), FIELDS, "x", READ_BACK)
    check("without the notes (CALLS_TO_PG=0): the checks, no summary or outcome",
          plain.checks == {"name": "corrected", "locality": "confirmed"} and not plain.summary and not plain.outcome)
    check("a detail named read_back would clash: details only", "read_back" in details.RESERVED)


async def callback_times() -> None:
    import os
    from datetime import datetime
    from voice_agent.clock import IST
    print("\nthe callback on the Calendar (10 Dec 2026)")
    called = datetime(2026, 12, 10, 9, 21, tzinfo=IST)  # a Thursday morning
    asked = details.messages(FIELDS, "Example Solar", "T", True, called)[0]["content"]
    check("with notes and the call's time, it asks for callback_at, telling the call's date and time",
          '"callback_at"' in asked and "Thursday 10 December 2026, at 09:21" in asked and "evening 18:00" in asked)
    check("not without the call's time, nor without notes",
          '"callback_at"' not in details.messages(FIELDS, "x", "T", True)[0]["content"]
          and '"callback_at"' not in details.messages(FIELDS, "x", "T", False, called)[0]["content"])
    got = details.parse_notes(json.dumps({"name": "Ravi", "callback_at": "2026-12-11T18:00"}), FIELDS, called)
    check("'2026-12-11T18:00' -> Friday 18:00 India time", got.callback_at == datetime(2026, 12, 11, 18, 0, tzinfo=IST),
          got.callback_at)
    for raw, why in ((None, "none agreed"), ("any time", "not a time"), ("2026-13-40T99:00", "not a date"),
                     ("2027-06-01T10:00", "too far ahead"), ("2026-12-01T10:00", "before the call")):
        check(f"{raw!r} ({why}) -> none", details.parse_notes(json.dumps({"callback_at": raw}), FIELDS, called)
              .callback_at is None)
    check("a callback earlier the same hour still counts (\"call me now\")",
          details.parse_callback("2026-12-10T09:00", called) is not None)
    model = Model('{"name": "Ravi", "summary": "Wants solar.", "outcome": "call_back", "callback_at": "2026-12-11T18:00",'
                  ' "agreed_words": "call me tomorrow evening at six", "offered_words": null}')
    asked_for = {"id": "c1", "started": called.timestamp(), "turns": CALL["turns"][:2] + [
        {"n": 3, "transcript": "Please call me tomorrow evening at six.", "reply": "Sure, the team will call you then."}]}
    notes = await details.extract_notes(model, FIELDS, "Example Solar", asked_for)
    check("one request, and the callback comes back with the notes",
          len(model.asked) == 1 and notes.callback_at == datetime(2026, 12, 11, 18, 0, tzinfo=IST), notes)
    check("callback_at is not a detail", "callback_at" not in notes.details)
    os.environ["CALLBACK_TIMES"] = "off"
    try:
        model = Model('{"name": "Ravi", "callback_at": "2026-12-11T18:00"}')
        notes = await details.extract_notes(model, FIELDS, "Example Solar", {**CALL, "started": called.timestamp()})
        check("CALLBACK_TIMES=off: not asked, none kept", notes.callback_at is None
              and '"callback_at"' not in model.asked[0][0][0]["content"])
    finally:
        del os.environ["CALLBACK_TIMES"]


# The outbound test call of 14 Dec 2026 (the name made up): the agent offered a survey time, and the
# line was cut before the caller answered. The notes said "booked", with 11:00 on the Calendar.
CUT_OFF = turns(("Yeah yeah, tell me.", "Hi Ravi, this is Swathi from Example Solar. Is now a good time?"),
                ("Yeah, okay, tell me.", "We have your details for the 3kW system. Would you like to confirm the "
                                         "site survey for today at 11:00 am?"),
                ("Example Solar.", "Sure. Would you like to confirm the site survey for today at eleven AM?"))
AGREED = turns(("Can someone come and see my roof?", "I can book a site survey. Is Saturday at 11 AM okay?"),
               ("Yes, Saturday is fine.", "Booked for Saturday at 11 AM. The team will call you then."))
TELUGU = turns(("రేపు సాయంత్రం ఆరు గంటలకు కాల్ చేయండి", "సరే, రేపు సాయంత్రం ఆరు గంటలకు మా టీమ్ కాల్ చేస్తుంది."),)


async def only_agreed() -> None:
    import os
    from datetime import datetime
    from voice_agent.clock import IST
    print("\nonly what the caller agreed is booked (AGREED_ONLY, 14 Dec 2026)")
    called = datetime(2026, 12, 14, 9, 43, tzinfo=IST)
    asked = details.messages(FIELDS, "Example Solar", "T", True, called)[0]["content"]
    check("the request asks for the caller's words saying yes, and the assistant's offer",
          '"agreed_words"' in asked and '"offered_words"' in asked and "unless the caller said yes to it" in asked)
    plain = details.messages(FIELDS, "Example Solar", "T", True)[0]["content"]
    check("asked for with notes even without callback times (CALLBACK_TIMES=off still books)",
          '"agreed_words"' in plain and '"callback_at"' not in plain)
    lines = details.lines_of(CUT_OFF)
    offer = "Would you like to confirm the site survey for today at 11:00 am?"
    for agreed, why in (("", "no words of the caller's saying yes"),
                        ("Yeah, okay, tell me.", "the caller's words come before the time was offered, not after"),
                        ("Yes, today at 11 is fine", "the caller's words quoted for it are not in the transcript")):
        ok, said = details.caller_agreed(lines, agreed, offer)
        check(f"the cut-off call, the caller's words {agreed!r}: not agreed ({why})", not ok and said == why, said)
    check("an offer the assistant never made is not one either",
          details.caller_agreed(lines, "Example Solar.", "Shall I book you for Sunday?") ==
          (False, "the assistant's offer quoted for it is not in the transcript"))
    check("a yes after the offer is agreed",
          details.caller_agreed(details.lines_of(AGREED), "yes saturday is fine", "Is Saturday at 11 AM okay?")
          == (True, ""))
    check("the caller naming the time themselves is agreed",
          details.caller_agreed(details.lines_of(turns(("Call me tomorrow at 6 pm.", "Sure."))), "Call me tomorrow at 6 pm",
                                "") == (True, ""))
    check("but a bare 'okay' with no offer quoted is not",
          details.caller_agreed(details.lines_of(CUT_OFF), "Yeah, okay, tell me.", "")
          == (False, "the caller's words quoted for it name no time"))
    check("a Telugu caller naming the time is agreed (Indian script is not checked further)",
          details.caller_agreed(details.lines_of(TELUGU), "రేపు సాయంత్రం ఆరు గంటలకు", "")[0])

    reply = json.dumps({"name": "Ravi", "summary": "Was offered a site survey today at 11.", "outcome": "booked",
                        "callback_at": "2026-12-14T11:00", "agreed_words": "Yeah, okay, tell me.",
                        "offered_words": offer})
    notes = await details.extract_notes(Model(reply), FIELDS, "Example Solar", {**CUT_OFF, "started": called.timestamp()})
    check("the cut-off call's notes: no outcome and no time on the Calendar; the summary stays",
          notes.outcome == "" and notes.callback_at is None and notes.summary.startswith("Was offered"), notes)
    reply = json.dumps({"name": "Ravi", "outcome": "call_back", "callback_at": "2026-12-14T11:00", "agreed_words": None})
    notes = await details.extract_notes(Model(reply), FIELDS, "Example Solar", {**CUT_OFF, "started": called.timestamp()})
    check("a call back with no time agreed stays a call back, without the time",
          notes.outcome == "call_back" and notes.callback_at is None, notes)
    reply = json.dumps({"name": "Ravi", "outcome": "booked", "callback_at": "2026-12-19T11:00",
                        "agreed_words": "Yes, Saturday is fine", "offered_words": "Is Saturday at 11 AM okay?"})
    notes = await details.extract_notes(Model(reply), FIELDS, "Example Solar", {**AGREED, "started": called.timestamp()})
    check("an agreed booking keeps its outcome and its time",
          notes.outcome == "booked" and notes.callback_at == datetime(2026, 12, 19, 11, 0, tzinfo=IST), notes)
    os.environ["AGREED_ONLY"] = "off"
    try:
        reply = json.dumps({"name": "Ravi", "outcome": "booked", "callback_at": "2026-12-14T11:00"})
        notes = await details.extract_notes(Model(reply), FIELDS, "Example Solar",
                                            {**CUT_OFF, "started": called.timestamp()})
        check("AGREED_ONLY=off: the model's word is taken, as before",
              notes.outcome == "booked" and notes.callback_at is not None, notes)
    finally:
        del os.environ["AGREED_ONLY"]


def voicemail() -> None:
    print("\na voicemail box is nobody, never a wrong number (29 Dec: a friend went on the do-not-call list)")
    vm = {"turns": [{"transcript": "Your call has been forwarded to voicemail. The person you're trying to reach is not "
                                   "available at the tone. Please record your message."}]}
    check("the 29 Dec voicemail: only a voicemail", details.voicemail_only(vm))
    check("  a network message too", details.voicemail_only({"turns": [{"transcript": "The number you have dialled is switched off."}]}))
    check("  a person who said anything else: not", not details.voicemail_only(
        {"turns": vm["turns"] + [{"transcript": "Hello? Who is this?"}]}))
    check("  'wrong number, I'm not Ravi': not", not details.voicemail_only({"turns": [{"transcript": "Wrong number, I'm not Ravi."}]}))
    check("  nobody spoke at all: not", not details.voicemail_only({"turns": [{"transcript": ""}]}))


def main() -> None:
    parsing()
    asyncio.run(only_agreed())
    asyncio.run(callback_times())
    transcript()
    voicemail()
    asyncio.run(extracting())
    asyncio.run(summary_and_outcome())
    asyncio.run(reading_back())
    storing()
    asyncio.run(groq_complete())
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
