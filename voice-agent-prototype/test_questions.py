"""The agent's questions (voice_agent/questions.py, exotel_app.py): not the same one word for word
after "hmm", never a third time, and one the caller cut off asked again. No network and no API
calls: the LLM and the TTS are stand-ins (call_fakes), scripted from the 9 Dec 18:11 test call.

    python test_questions.py
"""

import asyncio
import sys

import call_fakes  # noqa: F401  (fake keys and a throwaway database, before the app loads)
from call_fakes import LOG, FakeLLM, FakeTTS, agent_call, caller_says, end_call
from voice_agent import questions
from voice_agent.questions import AskedQuestions, Guard, same_question

failures = 0
TYPE = "Is this for a home, a shop, or a factory?"  # 9 Dec: asked five times in a row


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
    check("asked once more, then the question cut out: the caller hears only 'Okay.'",
          len(llm.requests) == 4 and tts.texts()[-1] == "Okay.", (len(llm.requests), tts.texts()))
    check("  the log says so", any("that question cut out, not spoken" in line for line in LOG.lines[-20:]))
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


async def main() -> None:
    rules()
    for scenario in (hmm_then_the_same_words, never_a_third_time, a_real_answer_is_not_guarded):
        await scenario()
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    asyncio.run(main())
