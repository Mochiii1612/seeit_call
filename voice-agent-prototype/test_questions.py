"""The agent's questions (voice_agent/questions.py, exotel_app.py): not the same one word for word
after "hmm", never a third time, and one the caller cut off asked again. No network and no API
calls: the LLM and the TTS are stand-ins (call_fakes), scripted from the 9 Dec 18:11 test call.

    python test_questions.py
"""

import asyncio
import os
import sys

import call_fakes  # noqa: F401  (fake keys and a throwaway database, before the app loads)
from call_fakes import LOG, FakeLLM, FakeTTS, agent_call, caller_says, end_call
from voice_agent import questions
from voice_agent.questions import AskedQuestions, Guard, close_question, same_question, yes_no
from voice_agent.style import MOVE_ON, SAY_AGAIN, STYLE_NOTES

failures = 0
TYPE = "Is this for a home, a shop, or a factory?"  # 9 Dec: asked five times in a row
# The 9 Dec 21:05 Telugu call (the caller's name is Ravi here)
NAME_CHECK = "Ravi, అంటే సరైనదా?"
NAME_AGAIN = "Ravi గారు, మీరు చెప్పిన పేరు సరైనదేనా?"
HOME = "Ravi గారు, మీరు Home కోసం solar చూస్తున్నారా?"
WHEN = "మీరు ఎప్పుడు call చేయమని కోరుకుంటున్నారు?"


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def notes_of(llm: FakeLLM, request: int) -> str:
    return "\n".join(m["content"] for m in llm.requests[request]["messages"] if m["role"] == "system")


def rules() -> None:
    print("the same question, in other words or not")
    for a, b in ((TYPE, "Is the solar for a home, a shop, or a factory?"),
                 ("What is your name?", "May I know your name, please?"),
                 ("What is your name?", "Could you tell me your name?"),
                 ("Which area or locality is your house in?", "Which locality is your house in?")):
        check(f"same: {a!r} / {b!r}", same_question(a, b))
    for a, b in ((TYPE, "What is your name?"),
                 ("What is your name?", "Did I get your name right, Ravi?"),
                 ("Roughly how much is your monthly electricity bill?", "Is the roof concrete or sheet?"),
                 ("What is your monthly bill?", "Is the bill above two thousand rupees?")):
        check(f"not the same: {a!r} / {b!r}", not same_question(a, b))
    check("Telugu: the same words are the same question",
          same_question("మీ పేరు ఏమిటి?", "మీ పేరు ఏమిటి అండి?"))

    print("\nTelugu: the same question with other word endings (9 Dec 21:05)")
    check("'call చేయమని కోరుకుంటున్న time ఏమిటి?' is the same as the 'when' question",
          same_question("Ravi గారు, మీరు call చేయమని కోరుకుంటున్న time ఏమిటి?", WHEN))
    check("'ఇంటి కోసం' for 'Home కోసం' is the same question",
          same_question("Ravi గారు, మీరు ఇంటి కోసం solar చూస్తున్నారా?", HOME))
    check("the name asked another way is close to the read-back", close_question(NAME_AGAIN, NAME_CHECK))
    check("  the next question (the area) is not", not close_question("Ravi గారు, మీరు ఏ area లో ఉన్నారు?", NAME_CHECK)
          and not same_question("Ravi గారు, మీరు ఏ area లో ఉన్నారు?", NAME_CHECK))
    check("  nor the name question itself", not close_question("మీ పేరు ఏమిటి అండి?", NAME_CHECK))
    check("'you'd' is not a content word 'd'",
          same_question("Is there anything else?", "Is there anything else you'd like to know?"))
    check("English words still have to be equal", not same_question("Is it for your home?", "Is it for your homes?"))

    print("\nyes/no questions")
    for q in (NAME_CHECK, "Gandhi Nagar, Guntur, అంటే సరైనదా?", HOME, "Did I get your name right, Ravi?",
              "क्या आप घर के लिए देख रहे हैं?", "Shall our team call you tomorrow?"):
        check(f"yes/no: {q!r}", yes_no(q))
    for q in (TYPE, "What is your name?", "మీరు ఏ area లో ఉన్నారు?", "మీ పేరు ఏమిటి అండి?", WHEN,
              "మీరు Home కోసం కాదా Business కోసం solar చూస్తున్నారు?", "ఇంటి కోసమా, లేదా business కోసమా?",
              "आपका नाम क्या है?", "आप घर के लिए देख रहे हैं या business के लिए?", "எந்த area-ல இருக்கீங்க?"):
        check(f"not yes/no: {q!r}", not yes_no(q))

    print("\nwhat the caller heard, and what they cut off")
    asked = AskedQuestions()
    asked.finished("Sure. " + TYPE, None)
    check("a reply heard to the end: its question counts", asked.times(TYPE) == 1)
    asked.finished("Got it, for a home. What is your name?", "Got it, for a home.")
    check("cut off before the question: it does not count, and is kept to ask again",
          asked.times("What is your name?") == 0 and asked.cut == "What is your name?")
    notes = asked.notes(acknowledged=False)
    check("  the next request is told to ask it again in full",
          any('"What is your name?"' in n and "again in full" in n for n in notes), notes)
    check("  once", not any("cut you off" in n for n in asked.notes(acknowledged=False)))
    asked.finished("No problem. Is the solar for a home, a shop, or a factory?", None)
    check("the same question in other words counts as the same", asked.times(TYPE) == 2)
    notes = asked.notes(acknowledged=False)
    check(f"asked {questions.MAX_ASKS} times: the model is told not to ask it again, in any words",
          any(f"{questions.MAX_ASKS} times already" in n and "in any words" in n for n in notes), notes)
    asked.finished("Okay. " + TYPE, TYPE.split(",")[0])
    check("a question they have heard twice, cut off: not asked again", asked.cut == "")
    notes = asked.notes(acknowledged=True)
    check("after only 'hmm': do not ask the last question in the same words",
          any("only acknowledged" in n and "same words" in n for n in notes), notes)

    print("\n'అవును' to a yes/no question is a yes")
    asked = AskedQuestions()
    asked.finished("Ravi. " + NAME_CHECK, None)
    guard = asked.guard(acknowledged=True)
    notes = asked.notes(acknowledged=True)
    check("the model is told the caller said yes, and not to ask it again in any words",
          any(f'said yes to your question "{NAME_CHECK}"' in n and "in any words" in n for n in notes), notes)
    check("  not that it was only an acknowledgement", not any("only acknowledged" in n for n in notes))
    check("the guard catches it asked another way", guard.broken(NAME_AGAIN), guard)
    check("  and lets the next question through", not guard.broken("సరే అండి. మీరు ఏ area లో ఉన్నారు?"))
    asked.finished("సరే అండి. మీరు ఏ area లో ఉన్నారు?", None)
    notes = asked.notes(acknowledged=False)
    check("later in the call: still remembered, in the notes", any("already said yes to" in n and NAME_CHECK in n
                                                                   for n in notes), notes)
    check("  and in the guard", asked.guard(acknowledged=False).broken(NAME_AGAIN))
    check("a real answer: 'any time' is an answer", any('"any time"' in n for n in notes), notes)
    asked = AskedQuestions()
    asked.finished(TYPE, None)
    check("'అవును' to an either-or question is not a yes",
          asked.said_yes_to(True) == "" and any("only acknowledged" in n for n in asked.notes(acknowledged=True)))

    print("\nthe guard on a reply")
    guard = Guard(repeat=TYPE)
    check("word for word after 'hmm': caught", guard.broken("Okay. " + TYPE))
    check("  in other words: allowed", not guard.broken("Okay. Is it for your house or a business?"))
    guard = Guard(exhausted=[TYPE])
    check("asked twice already, in other words: caught", guard.broken("Is the solar for a home, shop or factory?"))
    check("  stripped, the rest stays", guard.strip("Okay. " + TYPE) == "Okay.", guard.strip("Okay. " + TYPE))
    check("no question at all: nothing to catch", not guard.broken("Okay, no problem."))
    check("an empty guard is false", not Guard())


async def hmm_then_the_same_words() -> None:
    print("\n'Hmm.' after the question, and the model asks it again word for word (9 Dec replies 1-3)")
    llm = FakeLLM("Sure. " + TYPE, "No problem. " + TYPE, "No problem. Is it for your house, or for a business?")
    tts = FakeTTS()
    call = agent_call(llm, tts=tts)
    await caller_says(call, "Naya kaam hai.")
    await caller_says(call, "Hmm.")
    check("the second request says the caller only acknowledged, and quotes the question",
          f'only acknowledged (like "hmm" or "okay"); that does not answer your question "{TYPE}"'
          in notes_of(llm, 1), notes_of(llm, 1)[-400:])
    check("the word-for-word reply was not spoken; asked once more, with the reason",
          len(llm.requests) == 3 and "Do not ask that" in notes_of(llm, 2), len(llm.requests))
    check("  what the caller heard is the reworded one",
          tts.texts()[-1] == "No problem. Is it for your house, or for a business?", tts.texts())
    check("  the log says so", any("QUESTION GUARD" in line and "acknowledgement" in line for line in LOG.lines[-20:]))
    await end_call(call)


async def never_a_third_time() -> None:
    print("\nthe same question asked twice: never a third time, even when the model insists")
    llm = FakeLLM("Sure. " + TYPE, "No problem. Is the solar for a home, a shop, or a factory?",
                  "Okay. " + TYPE, "Okay. " + TYPE)
    tts = FakeTTS()
    call = agent_call(llm, tts=tts)
    await caller_says(call, "Naya kaam hai.")
    await caller_says(call, "I am not sure.")
    await caller_says(call, "Okay.")
    check("the third request says it was asked twice and must not be asked again",
          "2 times already. Do not ask it again, in any words" in notes_of(llm, 2), notes_of(llm, 2)[-400:])
    check("asked once more, then the question cut out: 'Okay.' and the move-on question",
          len(llm.requests) == 4 and tts.texts()[-1] == "Okay. " + MOVE_ON["en"][1], (len(llm.requests), tts.texts()))
    check("  the log says so", any("that question cut out, not spoken" in line for line in LOG.lines[-20:]))
    check("  and what was said instead", any("saying" in line and MOVE_ON["en"][1] in line for line in LOG.lines[-20:]))
    check("no guard on a turn with nothing to guard: one request each",
          all("Do not ask that" not in notes_of(llm, i) for i in (0, 1)))
    await end_call(call)


async def a_real_answer_is_not_guarded() -> None:
    print("\na caller's real answer: the next question is asked as usual, without holding the reply")
    llm = FakeLLM("Sure. " + TYPE, "Got it, for a home. What is your name?")
    call = agent_call(llm)
    await caller_says(call, "Naya kaam hai.")
    await caller_says(call, "Home.")
    check("two requests, no guard notes", len(llm.requests) == 2
          and "only acknowledged" not in notes_of(llm, 1) and "times already" not in notes_of(llm, 1))
    await end_call(call)


async def telugu_yes() -> None:
    print("\n9 Dec 21:05: 'అవును' to the name read-back, and the model asks it again anyway")
    llm = FakeLLM(NAME_CHECK, NAME_AGAIN, NAME_AGAIN)
    tts = FakeTTS()
    call = agent_call(llm, tts=tts)
    await caller_says(call, "నా పేరు Ravi.", "te-IN")
    await caller_says(call, "అవును.", "te-IN")
    check("the request says the caller said yes",
          f'said yes to your question "{NAME_CHECK}"' in notes_of(llm, 1), notes_of(llm, 1)[-500:])
    check("the name asked again was not spoken: asked once more, then cut out",
          len(llm.requests) == 3 and "already said yes" in notes_of(llm, 2), len(llm.requests))
    okay, more = MOVE_ON["te"]
    check("  the caller hears the Telugu move-on line, not 'say that again'",
          tts.texts()[-1] == f"{okay} {more}" and SAY_AGAIN["te"] not in tts.texts(), tts.texts())
    check("  three requests, not five (no empty-reply retry)", len(llm.requests) == 3, len(llm.requests))
    await end_call(call)

    print("\n'అవును' to the read-back, and the model goes on: one request, spoken as it is")
    llm = FakeLLM(NAME_CHECK, "సరే అండి. మీరు ఏ area లో ఉన్నారు?")
    tts = FakeTTS()
    call = agent_call(llm, tts=tts)
    await caller_says(call, "నా పేరు Ravi.", "te-IN")
    await caller_says(call, "అవును.", "te-IN")
    check("two requests, and the area question spoken",
          len(llm.requests) == 2 and tts.texts()[-1] == "సరే అండి. మీరు ఏ area లో ఉన్నారు?", (len(llm.requests), tts.texts()))
    await end_call(call)


def telugu_style() -> None:
    print("\nthe Telugu style note")
    note = STYLE_NOTES["te"]
    check("'or' is 'లేదా', never 'కాదా'", "లేదా" in note and "never \"కాదా\"" in note, note)
    check("the read-back the way people say it", "కరెక్టేనా" in note and "సరైనదా" in note)


async def flag_off() -> None:
    print("\nYES_ANSWERS=off: as before")
    asked = AskedQuestions(yes_answers=False)
    asked.finished(NAME_CHECK, None)
    check("'అవును' is only an acknowledgement again", asked.said_yes_to(True) == ""
          and any("only acknowledged" in n for n in asked.notes(acknowledged=True)))
    llm = FakeLLM("Sure. " + TYPE, "No problem. Is the solar for a home, a shop, or a factory?",
                  "Okay. " + TYPE, "Okay. " + TYPE)
    tts = FakeTTS()
    os.environ["YES_ANSWERS"] = "off"
    try:
        call = agent_call(llm, tts=tts)
    finally:
        del os.environ["YES_ANSWERS"]
    for said in ("Naya kaam hai.", "I am not sure.", "Okay."):
        await caller_says(call, said)
    check("  a guarded reply with no question left is only what is left", tts.texts()[-1] == "Okay.", tts.texts())
    await end_call(call)


async def main() -> None:
    rules()
    telugu_style()
    for scenario in (hmm_then_the_same_words, never_a_third_time, a_real_answer_is_not_guarded, telugu_yes,
                     flag_off):
        await scenario()
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    asyncio.run(main())
