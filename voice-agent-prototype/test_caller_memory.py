"""A returning caller's note (voice_agent/caller_memory.py) and the per-turn goal checklist
(voice_agent/goals.py). No network and no API calls: the LLM is a stand-in (call_fakes). The
look-up itself, against Postgres, is in test_routing.py.

    python test_caller_memory.py
"""

import asyncio
import json
import os
import sys
from dataclasses import replace
from datetime import datetime, timedelta

import call_fakes  # noqa: F401  (fake keys and a throwaway database, before the app loads)
from call_fakes import FakeLLM, FakeTTS, agent_call, caller_says, end_call
from voice_agent import caller_memory
from voice_agent.clock import IST
from voice_agent.config import load_settings
from voice_agent.details import Detail
from voice_agent.employee import default_employee
from voice_agent.goals import REFRESH_EVERY_S, Checklist, checklist_on

failures = 0
DETAILS = (Detail("name", "Name", "their name"), Detail("locality", "Area / locality", "the area"),
           Detail("monthly_bill", "Monthly electricity bill", "roughly how much their bill is"),
           Detail("roof_type", "Roof type", "what kind of roof the property has"),
           Detail("callback_time", "Preferred callback time", "when the team should call them back"))
NOW = datetime(2026, 12, 11, 10, 0, tzinfo=IST)


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def notes_of(llm: FakeLLM, request: int) -> str:
    return "\n".join(m["content"] for m in llm.requests[request]["messages"] if m["role"] == "system")


def memory_note() -> None:
    print("a caller who has called before (10 Dec 23:45, then again the next morning)")
    past = caller_memory.Past(
        calls=2, last_at=datetime(2026, 12, 10, 23, 45, tzinfo=IST),
        last_summary="Caller requested a callback for solar and subsidy, agreed tomorrow at 6 PM.",
        known={"name": "Parthi", "locality": "Nellore", "monthly_bill": "2000", "subsidy_interest": "yes"},
        checks={"name": "unconfirmed", "locality": "confirmed"},
        callback_at=datetime(2026, 12, 11, 18, 0, tzinfo=IST))
    text = caller_memory.note(past, DETAILS, "Example Solar", NOW)
    check("how often and when", "called Example Solar 2 times, the last yesterday (Thu 10 Dec) at 11:45 pm." in text, text)
    check("the last call's summary", "- Last call: Caller requested a callback" in text, text)
    check("what is known, by its label; a name not read back is marked",
          "Name: Parthi (not yet confirmed); Area / locality: Nellore; Monthly electricity bill: 2000." in text, text)
    check("a detail the employee no longer collects is left out", "subsidy_interest" not in text and ": yes" not in text,
          text)
    check("the call back that is due", "due to call them back today (Fri 11 Dec) at 6:00 pm" in text, text)
    check("and how to use it: greet them, do not ask again, someone else on the phone", "greet them as someone" in text
          and "Do not ask again for anything already known" in text and "someone else using this phone" in text)
    check("their details are never said back, as a check or as a statement (28 Dec: 'you are in Mechanical branch')",
          "never say their own details back to them" in text and "make sure it is them" in text and "not as a statement either" in text, text)
    check("  but the call carries on from what they asked last time, that exact thing",
          "Carry on from the last call" in text and "not a similar one" in text, text)
    ours = caller_memory.note(past, DETAILS, "Example Solar", NOW, calling=True)
    check("on a call we make, the due call back is this call: none promised again (29 Dec 8:42)",
          "This call you are making now is that call back" in ours and "never promise another one" in ours
          and "The team is due to call them back" not in ours, ours)
    check("a first call: no note", caller_memory.note(None, DETAILS, "Example Solar", NOW) == "")
    check("a call back is due: no 'none booked' line", "No call back is booked" not in text, text)
    none = caller_memory.note(replace(past, callback_at=None), DETAILS, "X", NOW)
    check("none due (11 Dec 22:34): say so, and offer to fix a time on this call",
          "No call back is booked for them now" in none and "offer to fix a time on this call" in none, none)
    os.environ["BOOK_ON_CALL"] = "off"
    try:
        check("BOOK_ON_CALL=off: no such line, as before",
              "No call back is booked" not in caller_memory.note(replace(past, callback_at=None), DETAILS, "X", NOW))
    finally:
        del os.environ["BOOK_ON_CALL"]
    done = replace(past, callback_at=None, followed_up=True)
    check("the team already followed up", "already followed up" in caller_memory.note(done, DETAILS, "X", NOW))
    os.environ["CALLER_MEMORY"] = "off"
    try:
        check("CALLER_MEMORY=off", not caller_memory.caller_memory_on())
    finally:
        del os.environ["CALLER_MEMORY"]
    check("on by default", caller_memory.caller_memory_on())


def checklist_rules() -> None:
    print("\nthe goal checklist")
    c = Checklist(DETAILS, known={"name": "Parthi", "unknown_key": "x"})
    check("starts from what a returning caller gave", c.known == {"name": "Parthi"}, c.known)
    text = c.note()
    check("known and still needed, by label, with what each is",
          "Known: Name: Parthi." in text and "Still needed: Area / locality (the area);" in text, text)
    check("answer first, one question at a time, leave what they do not know",
          "Answer the caller's own question first" in text and "never two questions at once" in text
          and "does not know something" in text)
    check("a refresh is due at once, but not for a one-word turn", c.due(0.0, 5) and not c.due(0.0, 1))
    c.last_at = 0.0
    check(f"then not again for {REFRESH_EVERY_S:.0f} s", not c.due(REFRESH_EVERY_S - 1, 5) and c.due(REFRESH_EVERY_S, 5))
    new = c.update({"name": "Parthiv", "locality": "Nellore", "roof_type": None})
    check("a new value replaces the old (a correction); None keeps nothing", c.known["name"] == "Parthiv"
          and "roof_type" not in c.known and new == ["locality"], (c.known, new))
    c.update({"monthly_bill": "2000", "roof_type": "concrete", "callback_time": "tomorrow 6 pm"})
    check("all known: no refresh, and agree the next step", not c.due(100.0, 5) and "Nothing more is needed" in c.note())
    check("an employee that collects nothing has no note", Checklist(()).note() == "")
    noted = DETAILS + (Detail("objections", "Objections", "any doubts they raised", noted=True),)
    c = Checklist(noted, known={"objections": "too far"})
    check("a detail only noted from the call (29 Dec 2026) is never still needed, nor said as known",
          all(d.key != "objections" for d in c.needed()) and "Objections" not in c.note()
          and "Still needed" in c.note(), c.note())
    c.update({k: "x" for k in ("name", "locality", "monthly_bill", "roof_type", "callback_time")})
    check("  the rest known: nothing more is needed, whatever the noted one", "Nothing more is needed" in c.note())
    past = caller_memory.Past(calls=1, last_at=None, last_summary="", known={"name": "Ravi", "objections": "too far"},
                              checks={}, callback_at=None, followed_up=False)
    memo = caller_memory.note(past, noted, "Example Solar", datetime(2026, 12, 29, 10, 0))
    check("  nor told to the AI on a later call", "Name: Ravi" in memo and "too far" not in memo, memo)
    check("on by default", checklist_on())


async def checklist_in_a_call() -> None:
    print("\nduring a call: worked out in the background, told to the model on the next turn")
    employee = replace(default_employee(load_settings()), details=DETAILS, business="Example Solar")
    llm = FakeLLM("Nellore, okay. What kind of roof is it?", "Got it. When should our team call you?")
    llm.completion = json.dumps({"name": "Parthi", "locality": "Nellore", "monthly_bill": None, "roof_type": None,
                                 "callback_time": None})
    call = agent_call(llm, tts=FakeTTS(), employee=employee)
    call.checklist = Checklist(DETAILS)
    await caller_says(call, "I am Parthi from Nellore.", "en-IN")
    check("the first request: nothing known yet", "Known: nothing yet." in notes_of(llm, 0), notes_of(llm, 0)[-600:])
    for task in list(call._tasks):
        if not task.done() and "checklist" in repr(task.get_coro()):
            await task
    check("after the reply, one request works out what is known, counted with the replies",
          len(llm.completions) == 1 and [r.purpose for r in llm.spent if r.purpose != "reply"] == ["checklist"],
          (len(llm.completions), [r.purpose for r in llm.spent]))
    await caller_says(call, "It is a concrete roof I think.", "en-IN")
    check("the next request knows the name and area, and asks for the rest",
          "Known: Name: Parthi; Area / locality: Nellore." in notes_of(llm, 1)
          and "Still needed: Monthly electricity bill" in notes_of(llm, 1), notes_of(llm, 1)[-600:])
    check(f"and no second request within {REFRESH_EVERY_S:.0f} s", len(llm.completions) == 1, len(llm.completions))
    await end_call(call)


async def main() -> None:
    memory_note()
    checklist_rules()
    await checklist_in_a_call()
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    asyncio.run(main())
