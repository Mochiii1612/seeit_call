"""Checks for the caller's city (voice_agent/location.py): asked once, kept for the call only,
never logged or stored. No network: Groq, the TTS and the search API are stand-ins.

    python test_location.py
"""

import asyncio
import json
import re
import sys

from call_fakes import LOG, FakeLLM, FakeSearch, FakeTTS, agent_call, caller_says, snippets, stored_text
from voice_agent.llm import ToolCall
from voice_agent.location import CITY, CITY_ANSWER, CallerLocation, asks_for_city, secret_words
from voice_agent.ops import bus

failures = 0
OWN_FACT = "Trana is based in Nellore, Andhra Pradesh."


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def pieces() -> None:
    print("recognising the question")
    for reply in ("Sure. Which city are you in?", "Can you tell me your location?", "Where are you calling from?",
                  "జీ, మీరు ఏ ఊర్లో ఉన్నారు?", "நீங்க எந்த நகரம்ல இருக்கீங்க?", "आप कहाँ से बोल रहे हैं?"):
        check(f"asks: {reply}", asks_for_city(reply))
    for reply in ("Hyderabad is a big city.", "It's eleven thirty at night.", "Which one do you mean?",
                  "One moment, let me check."):
        check(f"does not ask: {reply}", not asks_for_city(reply))

    print("\nthe words of an answer that may name the place")
    check("the place, not the filler words", secret_words("I'm in Nellore, near the bus stand.")
          == {"nellore", "bus", "stand"}, secret_words("I'm in Nellore, near the bus stand."))
    check("Telugu", secret_words("నేను నెల్లూరులో ఉన్నాను") == {"నెల్లూరులో"})
    check("a refusal names nothing", secret_words("I'd rather not say, sorry.") == set(),
          secret_words("I'd rather not say, sorry."))

    print("\none call's memory")
    here = CallerLocation()
    check("before the question, nothing is an answer", not here.take_answer("I'm in Nellore") and here.answer is None)
    check("and the model is told nothing", here.prompt() == "")
    check("the agent's question is noticed", here.note_reply("Sure. Which city are you in?") and here.awaiting)
    check("the next words are the answer", here.take_answer("I'm in Nellore") and not here.awaiting)
    check("only those: the words after are not", not here.take_answer("Thanks"))
    note = here.prompt()
    check("the model is reminded of it, and not to ask again",
          "I'm in Nellore" in note and "do not ask again" in note, note)
    check("blanked wherever it would be stored", here.redact("In Nellore it's sunny.") == f"In {CITY} it's sunny.")
    check("in any case and inflection", here.redact("NELLORE's weather") == f"{CITY} weather")
    telugu = CallerLocation()
    telugu.note_reply("తప్పకుండా అండి. మీరు ఏ city లో ఉన్నారు?")
    telugu.take_answer("నేను నెల్లూరులో ఉన్నాను")
    check("Telugu: an inflected form of the same place is blanked too",
          telugu.redact("నెల్లూరు లో ఎండ ఉంది") == f"{CITY} లో ఎండ ఉంది", telugu.redact("నెల్లూరు లో ఎండ ఉంది"))
    check("other words are left alone", here.redact("It will rain in Chennai.") == "It will rain in Chennai.")
    declined = CallerLocation()
    declined.note_reply("Which city are you in?")
    declined.take_answer("I'd rather not say.")
    check("a caller who declines: not asked again, answered in general",
          "do not ask again" in declined.prompt() and "answer in" in declined.prompt())
    check("a new call knows nothing", CallerLocation().prompt() == "" and CallerLocation().redact("Nellore") == "Nellore")


async def a_call() -> None:
    print("\na whole call: asked once, answered, used, never stored")
    LOG.lines.clear()
    llm = FakeLLM(
        "Sure. Which city are you in?",
        ToolCall("c1", "web_search", json.dumps({"query": "weather Nellore today"})),
        "It's sunny in Nellore, about thirty one degrees.",
        "Yes, light rain is likely in Nellore tomorrow evening.",
    )
    tts = FakeTTS()
    provider = FakeSearch(snippets(2))
    call = agent_call(llm, tts=tts, provider=provider)
    await caller_says(call, "What's the weather like?")
    check("the agent asked, and the call knows it", call.location.asked and call.location.awaiting)
    await caller_says(call, "I'm in Nellore")
    await caller_says(call, "Will it rain in Nellore tomorrow?")

    requests = [r["messages"] for r in llm.requests]
    current = max(i for i, m in enumerate(requests[-1]) if m["role"] == "user")  # the question now
    check("the answer stays in the call's memory: a later request still has it",
          any(m["role"] == "user" and m["content"] == "I'm in Nellore" for m in requests[-1][:current]))
    later = "\n".join(m.get("content") or "" for m in requests[-1])
    check("and later turns are reminded, and told not to ask again",
          "Their answer was: \"I'm in Nellore\"" in later and "do not ask again" in later)
    check("the search was sent the city (it has to be)", provider.queries == [("weather Nellore today", 3)])

    await call.finish()  # the end-of-call summary is logged too
    check("the call summary says a city was asked for, not which",
          any("city      asked for" in line for line in LOG.lines))
    logged = LOG.text()
    check("the log never names the city", not re.search("nellore", logged, re.I),
          [line for line in LOG.lines if re.search("nellore", line, re.I)][:3])
    check("the answer itself shows as not stored",
          any("STT FINAL #2" in line and line.endswith(CITY_ANSWER) for line in LOG.lines),
          [line for line in LOG.lines if "STT FINAL #2" in line])
    check("later mentions are blanked, the rest kept", f"'Will it rain in {CITY} tomorrow?'" in logged)
    # Trana's own fact "Trana is based in Nellore" (and its keyword "nellore") is given to the
    # model on every turn of every call; it says nothing about the caller, so it is allowed.
    stored = stored_text().replace(OWN_FACT, "").replace("'nellore'", "")
    check("the dashboard and its database never name it", not re.search("nellore", stored, re.I),
          [m.start() for m in re.finditer("nellore", stored, re.I)][:3])
    record = [c for c in bus.snapshot() if c["id"] == call.call_id][0]
    check("the dashboard shows the answer as not stored", record["turns"][1]["transcript"] == CITY_ANSWER)
    check("and the agent's replies with the city blanked",
          record["turns"][1]["reply"].endswith(f"It's sunny in {CITY}, about thirty one degrees."),
          record["turns"][1]["reply"])
    own = [f for f in record["turns"][1]["facts"] if f["id"] == "f9-based"][0]
    check("a fact keyword matched only by the city ('nellore' is one of Trana's) shows as no match",
          own["matched"] == [] and own["score"] == 0, own)
    check("and the log does not name that fact as matched",
          "where Trana is based" not in "\n".join(l for l in LOG.lines if l.startswith("[") and "facts:" in l))
    check("the caller heard the city all the same", "It's sunny in Nellore, about thirty one degrees." in tts.texts())
    check("a new call starts without it", agent_call(FakeLLM()).location.prompt() == "")


def main() -> None:
    pieces()
    asyncio.run(a_call())
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
