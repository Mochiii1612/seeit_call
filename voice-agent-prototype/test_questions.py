"""The agent's questions (voice_agent/questions.py, exotel_app.py): not the same one word for word
after "hmm", never a third time, and one the caller cut off asked again. No network and no API
calls: the LLM and the TTS are stand-ins (call_fakes), scripted from the 9 Dec 18:11 test call.

    python test_questions.py
"""

import asyncio
import os
import sys

# These calls are Telugu callers on an English-start employee: they check what is said in Telugu, so the
# call follows the caller as before 28 Dec 2026 (FOLLOW_CALLER=on). test_language checks the default.
os.environ["FOLLOW_CALLER"] = "on"
import call_fakes  # noqa: F401  (fake keys and a throwaway database, before the app loads)
from call_fakes import LOG, FakeLLM, FakeTTS, agent_call, caller_says, end_call
from voice_agent import questions
from voice_agent.questions import AskedQuestions, Guard, close_question, same_question, yes_no
from voice_agent.spoken_times import english_times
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
    await caller_says(call, "It is for something new.")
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
    for said in ("Naya kaam hai.", "It is for something new.", "Okay."):
        await caller_says(call, said)
    check("  a guarded reply with no question left is only what is left", tts.texts()[-1] == "Okay.", tts.texts())
    await end_call(call)


# The 10 Dec 09:21 Telugu call (the caller's names are Ramu and Ravi here)
BILL = "సరే అండి. నెలకి current bill సుమారు ఎంత వస్తుంది?"
BILL_AGAIN = "సరే అండి. మీ నెలవారీ current bill సుమారు ఎంత వస్తుంది?"
ASK_NAME = "పర్లేదు అండి. మీ పేరు చెప్తారా?"
CHECK_RAMU = "Ramu గారు, కరెక్టేనా?"
CHECK_RAVI = "Ravi గారు, కరెక్టేనా?"
ASK_AREA = "సరే Ravi గారు. మీ ఇల్లు ఏ area లో ఉంది?"


def no_repeat_rules() -> None:
    print("\nputting a question off (10 Dec 09:21)")
    for said in ("Okay, I will let you know.", "I'll tell you later", "తర్వాత చెప్తాను అండి", "తెలియదు",
                 "bill tarvata chepta", "Baad mein bataunga", "पता नहीं", "I don't know.", "தெரியாது"):
        check(f"{said!r} puts it off", questions.put_off(said))
    for said in ("Five thousand.", "Okay.", "Evening PM.", "I know the bill, it is about three thousand rupees "
                 "every month and in summer it goes up to five thousand"):
        check(f"{said!r} does not", not questions.put_off(said))
    check("the bill asked again in other endings is about the same question", questions.about_same(BILL_AGAIN, BILL))
    check("...and in English other words too", questions.about_same(
        "Roughly how much is the bill each month?", "What is your monthly electricity bill roughly?"))
    check("the name question is not", not questions.about_same(ASK_NAME, BILL))

    print("\nchecks")
    for q in (CHECK_RAMU, "Did I get that right, Ravi?", "Ravi, Gandhi Nagar, evening. Is that correct?",
              "Ravi, अंटे सही है?".replace("अंटे ", "")):
        check(f"{q!r} is a check", questions.is_check(q))
    for q in (ASK_NAME, BILL, "Is this for a home, a shop, or a factory?", "మీ ఇల్లు ఏ area లో ఉంది?"):
        check(f"{q!r} is not", not questions.is_check(q))


async def put_off_bill() -> None:
    print("\n10 Dec 09:21: the bill put off, then asked again two questions later")
    llm = FakeLLM(BILL, ASK_NAME, BILL_AGAIN, "సరే Ravi గారు. మీ ఇల్లు ఏ area లో ఉంది?")
    tts = FakeTTS()
    call = agent_call(llm, tts=tts)
    await caller_says(call, "ఇంటి కోసం.", "te-IN")
    await caller_says(call, "Okay, I will let you know.", "en-IN")
    check("the request says the bill was put off",
          f'put off "{BILL.split(". ")[1]}"' in notes_of(llm, 1), notes_of(llm, 1)[-400:])
    await caller_says(call, "Ravi.", "en-IN")
    check("the bill asked again is not spoken: asked once more",
          len(llm.requests) == 4 and "the caller put it off" in notes_of(llm, 3), len(llm.requests))
    check("  the caller hears the area question instead", tts.texts()[-1] == ASK_AREA, tts.texts())
    check("  the log says so", "the caller put off" in LOG.text(), "")
    await end_call(call)


async def corrected_name() -> None:
    print("\n10 Dec 09:21: a name check corrected, and the model checks the new name too")
    llm = FakeLLM(CHECK_RAMU, CHECK_RAVI, ASK_AREA)
    tts = FakeTTS()
    call = agent_call(llm, tts=tts)
    await caller_says(call, "Ramu.", "te-IN")
    await caller_says(call, "Yes, Ravi.", "en-IN")
    check("the request says take their version and do not check again",
          "Do not check it again" in notes_of(llm, 1) and CHECK_RAMU in notes_of(llm, 1), notes_of(llm, 1)[-400:])
    check("the second check is not spoken: asked once more",
          len(llm.requests) == 3 and "a check again" in notes_of(llm, 2), len(llm.requests))
    check("  the caller hears the area question", tts.texts()[-1] == ASK_AREA, tts.texts())
    await end_call(call)

    print("\n'అవును' to the check is still a yes, not a correction")
    llm = FakeLLM(CHECK_RAMU, "సరే అండి. మీ ఇల్లు ఏ area లో ఉంది?")
    call = agent_call(llm, tts=FakeTTS())
    await caller_says(call, "Ramu.", "te-IN")
    await caller_says(call, "అవును.", "te-IN")
    check("two requests, no correction note", len(llm.requests) == 2 and "Do not check it again" not in notes_of(llm, 1))
    await end_call(call)


def user_words(llm: FakeLLM, request: int) -> str:
    return [m["content"] for m in llm.requests[request]["messages"] if m["role"] == "user"][-1]


async def half_sentence() -> None:
    import exotel_app
    from voice_agent.barge_in import unfinished

    print("\nhalf a sentence waits for the rest (10 Dec 09:21: 'I mean,')")
    for said in ("I mean,", "I", "So", "అంటే...", "matlab", "I mean, the"):
        check(f"{said!r} is unfinished", unfinished(said))
    for said in ("Evening PM.", "Mm.", "Okay.", "Ravi.", "I mean, evening is fine", "No."):
        check(f"{said!r} is not", not unfinished(said))

    llm = FakeLLM("సరే అండి. సాయంత్రం మా team call చేస్తారు.")
    call = agent_call(llm, tts=FakeTTS())
    await caller_says(call, "I mean,", "en-IN")
    check("'I mean,' alone asks the LLM nothing yet", len(llm.requests) == 0 and call._unfinished == "I mean,")
    await caller_says(call, "evening six.", "en-IN")
    check("the rest arrives: one request, with both", len(llm.requests) == 1
          and "I mean, evening six." in user_words(llm, 0), user_words(llm, 0) if llm.requests else "")
    await end_call(call)

    llm = FakeLLM("సరే అండి. మా team ఎప్పుడు call చేయమంటారు?")
    call = agent_call(llm, tts=FakeTTS())
    old = exotel_app.UNFINISHED_WAIT_S
    exotel_app.UNFINISHED_WAIT_S = 0.05
    try:
        await caller_says(call, "I mean,", "en-IN")
        for _ in range(50):
            if call._turn_task is not None:
                break
            await asyncio.sleep(0.02)
    finally:
        exotel_app.UNFINISHED_WAIT_S = old
    if call._turn_task is not None:
        await call._turn_task
        _, source = call._queue.get_nowait()  # played, as caller_says plays it: that asks the LLM
        [chunk async for chunk in source]
    check("no more words: it is answered on its own after the wait", len(llm.requests) == 1, len(llm.requests))
    await end_call(call)

    os.environ["WAIT_FOR_REST"] = "off"
    try:
        llm = FakeLLM("సరే అండి.")
        call = agent_call(llm, tts=FakeTTS())
        await caller_says(call, "I mean,", "en-IN")
        check("WAIT_FOR_REST=off: answered at once, as before", len(llm.requests) == 1, len(llm.requests))
        await end_call(call)
    finally:
        del os.environ["WAIT_FOR_REST"]


async def no_repeats_off() -> None:
    print("\nNO_REPEATS=off: as before")
    os.environ["NO_REPEATS"] = "off"
    try:
        llm = FakeLLM(BILL, ASK_NAME, BILL_AGAIN)
        tts = FakeTTS()
        call = agent_call(llm, tts=tts)
        await caller_says(call, "ఇంటి కోసం.", "te-IN")
        await caller_says(call, "Okay, I will let you know.", "en-IN")
        await caller_says(call, "Ravi.", "en-IN")
        check("the bill is asked again (twice is allowed)", tts.texts()[-1] == BILL_AGAIN and len(llm.requests) == 3,
              tts.texts())
        await end_call(call)
    finally:
        del os.environ["NO_REPEATS"]


# The 10 Dec 2026 23:45 Tamil call
ROOF = "உங்க வீடு concrete roof-ஆ இருக்கு?"
OWN = "உங்க வீடு own-ஆ இருக்கு, அல்லது rent-ல இருக்கு?"
USES = "Solar install பண்ணி, subsidy கிடைக்கலாம், bill குறையலாம். Survey-ல exact details எங்க team சொல்றாங்க."
BETTER = "3 kW system-க்கு 78,000 ரூபாய் வரை subsidy கிடைக்கும். மாசம் bill கிட்டத்தட்ட zero ஆகலாம்."


def tamil_call_rules() -> None:
    print("\n10 Dec 23:45: own-or-rent is not the put-off roof question")
    check("'own or rent?' is not about the same thing as 'concrete roof?'", not questions.about_same(OWN, ROOF),
          (questions.content_words(OWN), questions.content_words(ROOF)))
    check("the verb 'இருக்கு' and the 'ஆ' of 'roof-ஆ' are not content words",
          questions.content_words(ROOF) == {"வீடு", "concrete", "roof"}, questions.content_words(ROOF))
    check("the roof asked again in other words still is",
          questions.about_same("உங்க வீட்டு roof concrete-ஆ?", ROOF))

    print("\nwhat the caller has heard is not said again (REPEAT_ANSWERS)")
    told = questions.Told()
    told.heard(USES)
    check("both statements are kept", len(told.lines) == 2, told.lines)
    check("the same answer again is a repeat, sentence by sentence", told.repeated(USES) == questions.sentences(USES))
    check("a new fact is not", told.repeated(BETTER) == [])
    check("short lines may come back ('சரி, பார்த்தி.')", not told.repeats("சரி, பார்த்தி."))
    check("questions are AskedQuestions' business", not told.repeats("உங்க வீடு எந்த area-ல இருக்கு?"))
    check("the model is reminded of what it said", USES.split(". ")[0] in told.note())
    exact = questions.Told(exact_lines=("Our team will call you to fix a time for the free site survey.",))
    exact.heard("Our team will call you to fix a time for the free site survey.")
    check("an exact line of the template may be said again", not exact.lines)


async def said_again() -> None:
    print("\n10 Dec 23:45: the same answer to the same question, word for word")
    llm = FakeLLM(USES, USES, BETTER)
    tts = FakeTTS()
    call = agent_call(llm, tts=tts)
    await caller_says(call, "Power Astra Solar-இல் எனக்கு என்னென்ன use இருக்கும்?", "ta-IN")
    await caller_says(call, "நான் சொல்லிட்டேன்ல, இந்த solar பத்தி கேட்குறேன்.", "ta-IN")
    check("the request lists what the caller has already heard", "You have already told the caller" in notes_of(llm, 1)
          and USES.split(". ")[0] in notes_of(llm, 1), notes_of(llm, 1)[-500:])
    check("the repeat is stopped before a word of it is spoken, and asked for once more",
          len(llm.requests) == 3 and "already heard from you" in notes_of(llm, 2), len(llm.requests))
    check("  the caller hears the new answer", tts.texts()[-1] == BETTER, tts.texts())
    check("  the log says so", "REPEAT GUARD" in LOG.text())
    await end_call(call)

    print("\n...and if it says it again anyway, it is left out")
    llm = FakeLLM(USES, USES, USES)
    tts = FakeTTS()
    call = agent_call(llm, tts=tts)
    await caller_says(call, "Power Astra Solar-இல் எனக்கு என்னென்ன use இருக்கும்?", "ta-IN")
    await caller_says(call, "நான் சொல்லிட்டேன்ல, இந்த solar பத்தி கேட்குறேன்.", "ta-IN")
    okay, question = MOVE_ON["ta"]
    check("the caller hears the move-on question, not the same answer", USES not in tts.texts()[-1]
          and question in tts.texts()[-1], tts.texts()[-1:])
    await end_call(call)

    print("\nREPEAT_ANSWERS=off: as before")
    os.environ["REPEAT_ANSWERS"] = "off"
    try:
        llm = FakeLLM(USES, USES)
        tts = FakeTTS()
        call = agent_call(llm, tts=tts)
        await caller_says(call, "Power Astra Solar-இல் எனக்கு என்னென்ன use இருக்கும்?", "ta-IN")
        await caller_says(call, "நான் சொல்லிட்டேன்ல, இந்த solar பத்தி கேட்குறேன்.", "ta-IN")
        check("said again, word for word, with no reminder", len(llm.requests) == 2
              and "You have already told" not in notes_of(llm, 1) and tts.texts()[-1] == tts.texts()[-2],
              tts.texts())
        await end_call(call)
    finally:
        del os.environ["REPEAT_ANSWERS"]


READ_BACK = "Rajmohan గారు, B.V. Nagar లో, six PM కి call. కరెక్టేనా?"


def call_18_dec_rules() -> None:
    print("\n18 Dec 09:44: a time said enough, a repeat asked for, and 'anything else?' in other words")
    check("'six PM', '6 PM' and '6:00 pm' are one time", questions.times_in("six PM") == questions.times_in("6 PM")
          == questions.times_in("at 6:00 pm") == {"6:00"})
    check("  and 'six thirty PM' is 6:30", questions.times_in("six thirty PM కి") == {"6:30"})
    check("initials are not a sentence's end", questions.sentences(READ_BACK)
          == ["Rajmohan గారు, B.V. Nagar లో, six PM కి call.", "కరెక్టేనా?"], questions.sentences(READ_BACK))
    for a, b in (("మీకు ఇంకా ఏదైనా doubt ఉందా?", "మీరు ఏం తెలుసుకోవాలి?"),
                 ("మీకు ఏదైనా ఇంకా అవసరమా?", MOVE_ON["te"][1]), ("Anything else?", "What would you like to know?"),
                 ("और कुछ जानना है?", "Kuch aur poochna hai?")):
        check(f"'anything else?' in other words is one question: {a!r} / {b!r}", same_question(a, b))
    check("  but not every question", not same_question("Anything else?", "What is your name?"))
    for said in ("ఒకసారి నేను చెప్పేది repeat చేస్తావా?", "అడగాలా అనే పదం మళ్ళీ చెప్పు.", "malli cheppandi",
                 "phir se bataiye", "Sorry, can you say that again?", "திரும்ப சொல்லுங்க"):
        check(f"a repeat asked for: {said!r}", questions.asks_repeat(said))
    for said in ("5,000.", "Correct.", "నేను ఒకటి అడగాలనుకుంటున్నా."):
        check(f"  not a repeat: {said!r}", not questions.asks_repeat(said))

    told = questions.Told()
    told.heard("సరే అండి, six PM కి మా team call చేస్తారు. మీ నెలవారీ electricity bill సుమారు ఎంత వస్తుంది?")
    told.turn("5,000.")
    check("a time agreed once may be read back", not told.repeated(READ_BACK))
    told.heard(READ_BACK)
    told.turn("Correct.")
    third = "థాంక్స్ అండి. మా team six PM కి call చేసి survey గురించి అడగతారు."
    check("a third time, in other words, is a repeat", told.repeated(third) == [questions.sentences(third)[1]])
    check("  the note says the time is agreed", "enough already" in told.note(), told.note())
    check("  and the read-back again is left out, with its bare check", told.drop("సరే అండి. " + READ_BACK) == "సరే అండి.",
          told.drop("సరే అండి. " + READ_BACK))
    told.turn("ఎప్పుడు call చేస్తారు?")
    check("asked when, the time may be said", not told.repeated(third) and "enough already" not in told.note())
    told.turn("ఒకసారి నేను చెప్పేది repeat చేస్తావా?")
    check("asked to repeat, nothing is held back", not told.repeated(READ_BACK) and "asked you to repeat" in told.note())
    told.turn("ఏహా ఏమీ లేదు.")
    check("next turn, the read-back is a repeat again", bool(told.repeated(READ_BACK)))
    check("a time only offered as a question is not yet said", not questions.Told().repeated("six PM ok?"))

    print("\n...and the same in Hindi, Tamil and English")
    for text, time in (("शाम 6 बजे call करेंगे", "6:00"), ("शाम छह बजे", "6:00"), ("sham 6 baje", "6:00"),
                       ("ஆறு மணிக்கு call பண்ணுவாங்க", "6:00"), ("6 மணிக்கு", "6:00"), ("ఆరు గంటలకు", "6:00"),
                       ("tomorrow at 10:30 am", "10:30")):
        check(f"a time: {text!r}", questions.times_in(text) == {time}, questions.times_in(text))
    for text in ("6 மணி நேரம் ஆகும்", "5 గంటలు పడుతుంది", "3 kW system", "I have 2 kids"):
        check(f"  not a time: {text!r}", not questions.times_in(text), questions.times_in(text))
    for said in ("फिर से बताइए", "ek baar aur boliye", "समझ नहीं आया", "இன்னொரு தடவை சொல்லுங்க", "puriyala",
                 "Can you repeat that?", "Sorry, I didn't get that"):
        check(f"a repeat asked for: {said!r}", questions.asks_repeat(said))
    check("  not 'I didn't get any call'", not questions.asks_repeat("I didn't get any call yesterday"))
    for said in ("कब call करेंगे?", "kitne baje?", "எப்ப call பண்ணுவீங்க?", "எத்தனை மணிக்கு?", "What time will they call?"):
        check(f"asked when: {said!r}", questions.asks_when(said))
    check("  'எப்படி' (how) is not 'when'", not questions.asks_when("எப்படி இருக்கீங்க?"))
    for a, b in (("और कोई सवाल है?", MOVE_ON["hi"][1]), ("வேற கேள்விகள் இருக்கா?", MOVE_ON["ta"][1]),
                 ("Is there anything else I can help with?", MOVE_ON["en"][1])):
        check(f"'anything else?' in other words is one question: {a!r} / {b!r}", same_question(a, b))
    for lines, caller, again in (
            (["ठीक है जी, शाम 6 बजे हमारी team call करेगी।", "रमेश जी, Nellore, शाम 6 बजे call। सही है ना?"], "हाँ सही है",
             "धन्यवाद जी। हमारी team 6 बजे आपको call करेगी।"),
            (["சரிங்க, ஆறு மணிக்கு எங்க team call பண்ணுவாங்க.", "ரவி சார், Chennai, 6 மணிக்கு call. சரியா?"], "சரி தான்",
             "நன்றி சார். எங்க team ஆறு மணிக்கு call பண்ணுவாங்க."),
            (["Okay, our team will call you at six PM.", "Ravi, Nellore, a call at 6 PM. Did I get that right?"],
             "Yes, that's right", "Thanks. Our team will call you at 6:00 pm to plan the survey.")):
        told = questions.Told()
        for line in lines:
            told.heard(line)
        told.turn(caller)
        check(f"a third time is a repeat: {again!r}", bool(told.repeated(again)), told.times)
        told.turn(lines[0].split()[0] + " repeat")
        check("  unless they ask to repeat", not told.repeated(again))


async def repeat_asked_for() -> None:
    print("\n18 Dec 09:44: 'repeat చేస్తావా?' gets the read-back, on the first request")
    llm = FakeLLM("సరే అండి, six PM కి మా team call చేస్తారు.", READ_BACK, READ_BACK)
    tts = FakeTTS()
    call = agent_call(llm, tts=tts)
    await caller_says(call, "ఈ సాయంత్రం 6:00 PM-కి చేస్తారా?", "te-IN")
    await caller_says(call, "5,000.", "te-IN")
    await caller_says(call, "ఒకసారి నేను చెప్పేది repeat చేస్తావా?", "te-IN")
    check("the caller hears the read-back again", tts.texts()[-1].replace(" ", "") == READ_BACK.replace(" ", ""),
          tts.texts()[-1:])
    check("  from one request, with no guard in the way", len(llm.requests) == 3, len(llm.requests))
    check("  the request says repeating is right", "asked you to repeat" in notes_of(llm, 2))
    await end_call(call)


async def time_said_enough() -> None:
    print("\n18 Dec 09:44: 'six PM కి call' in five replies running")
    llm = FakeLLM("సరే అండి, six PM కి మా team call చేస్తారు.", READ_BACK,
                  "థాంక్స్ అండి. మా team six PM కి call చేస్తుంది.", "థాంక్స్ అండి.")
    tts = FakeTTS()
    call = agent_call(llm, tts=tts)
    await caller_says(call, "ఈ సాయంత్రం 6:00 PM-కి చేస్తారా?", "te-IN")
    await caller_says(call, "5,000.", "te-IN")
    await caller_says(call, "Correct.", "te-IN")
    check("the third time is not spoken", "six PM" not in tts.texts()[-1] and "థాంక్స్" in tts.texts()[-1],
          tts.texts()[-1:])
    check("  the retry says the time is agreed", any("is agreed" in notes_of(llm, i) for i in range(len(llm.requests))))
    await end_call(call)


async def other_languages() -> None:
    for code, agreed, read_back, ok, third, thanks, again_ask in (
            ("hi-IN", "ठीक है जी, शाम 6 बजे हमारी team call करेगी।", "रमेश जी, Nellore, शाम 6 बजे call। सही है ना?",
             "हाँ सही है", "धन्यवाद जी। हमारी team 6 बजे आपको call करेगी।", "धन्यवाद जी।", "एक बार फिर से बताइए"),
            ("ta-IN", "சரிங்க, ஆறு மணிக்கு எங்க team call பண்ணுவாங்க.", "ரவி சார், Chennai, 6 மணிக்கு call. சரியா?",
             "சரி தான்", "நன்றி சார். எங்க team ஆறு மணிக்கு call பண்ணுவாங்க.", "நன்றி சார்.", "திரும்ப சொல்லுங்க"),
            ("en-IN", "Okay, our team will call you at six PM.", "Ravi, Nellore, a call at 6 PM. Did I get that right?",
             "Yes, that's right", "Thanks. Our team will call you at 6:00 pm to plan the survey.", "Thanks.",
             "Sorry, can you repeat that?")):
        print(f"\n{code}: the time said enough, then a repeat asked for")
        llm = FakeLLM(agreed, read_back, third, thanks, read_back)
        tts = FakeTTS()
        call = agent_call(llm, tts=tts)
        await caller_says(call, "6", code)
        await caller_says(call, "5000", code)
        await caller_says(call, ok, code)
        check("the third time is not spoken", tts.texts()[-1].strip() == thanks, tts.texts()[-1:])
        await caller_says(call, again_ask, code)
        check("  asked to repeat, the read-back is spoken again",
              tts.texts()[-1].replace(" ", "") == english_times(read_back).replace(" ", ""), tts.texts()[-1:])
        await end_call(call)


def once_a_call_rules() -> None:
    """28 Dec 2026, the owner's MayInKrish test call: "when should the team call you back?" and
    "anything else you'd like to ask?" came back turn after turn. Each is asked once a call."""
    print("\n'when should the team call?' and 'anything else?': once a call (28 Dec)")
    callback = "మీ team callback ఎప్పుడు కావాలి?"
    callback_2 = "మీకు callback ఎప్పుడు కావాలి?"
    more = "మీకు ఇంకా ఏదైనా అడగాలని ఉందా?"
    check("a callback-time question is one, in Telugu and English",
          questions.callback_time(callback) and questions.callback_time("When should our team call you back?")
          and questions.callback_time(WHEN), [questions.callback_time(q) for q in (callback, WHEN)])
    check("  a question that only mentions a call is not", not questions.callback_time("Did you call us before?")
          and not questions.callback_time("మీ పేరు ఏంటి?"))
    check("  both callback wordings are the same question", same_question(callback, callback_2))
    check("  they may be asked once; other questions twice",
          questions.most_asks(callback) == 1 and questions.most_asks(more) == 1
          and questions.most_asks(TYPE) == questions.MAX_ASKS)
    asked = AskedQuestions()
    asked.finished("మేము practical projects నేర్పిస్తాము. " + callback, None)
    guard = asked.guard(acknowledged=False)
    check("  heard once: the next reply may not ask it again, in other words",
          bool(guard.broken("సరే అండి. " + callback_2)), guard)
    notes = asked.notes(acknowledged=False)
    check("  and the model is told so", any("once already" in n and "in any" in n for n in notes), notes)
    asked.finished("సరే అండి. " + more, None)
    check("  'anything else?' heard once is not asked again either",
          bool(asked.guard(acknowledged=False).broken("ఇంకేమైనా తెలుసుకోవాలా?")))
    check("the retry note no longer suggests asking 'any other question'",
          "any other question" not in Guard(exhausted=[TYPE]).retry_note("Okay. " + TYPE))


async def main() -> None:
    rules()
    once_a_call_rules()
    tamil_call_rules()
    telugu_style()
    no_repeat_rules()
    call_18_dec_rules()
    for scenario in (hmm_then_the_same_words, never_a_third_time, a_real_answer_is_not_guarded, telugu_yes,
                     flag_off, put_off_bill, corrected_name, half_sentence, no_repeats_off, said_again,
                     repeat_asked_for, time_said_enough, other_languages):
        await scenario()
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    asyncio.run(main())
