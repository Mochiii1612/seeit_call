"""Standalone check for per-call conversation memory. No network needed.

    python test_conversation.py
"""

import sys

from voice_agent.conversation import Conversation, estimate_tokens

# Real agent replies with the prompt_tokens Groq reported for each (gpt-oss-120b, Sep 2026).
MEASURED = [
    ("hi", 34, "अगर जल्दी पहुँचना है तो flight बेहतर रहेगा, लेकिन ट्रेन सस्ती और आरामदायक होती है—आपके बजट और समय के हिसाब से चुनिए।"),
    ("hi", 86, "Hyderabad में घूमने के लिए तीन शानदार जगहें हैं: Charminar के आसपास का पुराना शहर, जहाँ आप इरानी बाज़ार और मुग़ल वास्तुकला देख सकते हैं; Hussain Sagar झील, जहाँ आप बोट राइड देख सकते हैं; और Ramoji Film City, जहाँ फिल्म‑सेट टूर और थीम पार्क का मज़ा ले सकते हैं।"),
    ("hi", 35, "मैं अभी यह नहीं कर सकता। लेकिन मैं आपको एक संदेश का टेक्स्ट तैयार करके दे सकता हूँ, आप खुद भेज सकते हैं। आप क्या लिखना चाहेंगे?"),
    ("te", 100, "ఖచ్చితంగా! హైదరాబాదులో వీకెండ్‌లో చూడడానికి కొన్ని మంచి స్థలాలు ఇవే: చార్మినార్ – నగరపు ఐకాన్, సాయంత్రం లైట్లు వెలిగినప్పుడు especially beautiful. గులాబ్‌గిరి ఫోర్ట్ – చరిత్ర ప్రేమికులకు, view కూడా బాగుంది. హుస్సేన్ సాగర్ లేక్స్ – పిక్నిక్, బోటింగ్‌కి perfect."),
    ("te", 39, "నేను ప్రశ్నలకు సమాధానం ఇవ్వగలను, సమాచారం కనుగొనగలను, చిన్న కథలు లేదా పాటలు చెప్పగలను. మీరు ఏం కావాలనుకుంటున్నారు?"),
    ("te", 37, "సరే, మీరు ఎప్పుడు కాల్ పెట్టుకోవాలనుకుంటున్నారు? నేను ఇంకా అది చేయలేను, కానీ ఏ సమయం బాగుంటుందో చెప్పగలను."),
    ("en", 54, "Sure! Here are three quick tips for better sleep: Keep a consistent bedtime—go to sleep and wake up at the same time every day. Turn off screens at least 30 minutes before bed and dim the lights to signal your body it’s time to wind down."),
    ("en", 31, "I’m not able to do that yet, but I can help you figure out a good time to set a reminder or suggest how you might remember it."),
]

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def roles(messages: list[dict]) -> list[str]:
    return [m["role"] for m in messages]


def main() -> None:
    print("request layout")
    c = Conversation(system_prompt="SYS")
    first = c.messages("hello")
    check("first turn: system prompt + utterance only", first == [
        {"role": "system", "content": "SYS"}, {"role": "user", "content": "hello"}], first)
    c.record("I'm going to Jaipur next week", "Nice, have a good trip.")
    c.record("What gift should I take?", "Sweets or a small silver item work well.")
    later = c.messages("How far is it from Delhi?")
    check("history sits between system prompt and the new utterance, oldest first",
          roles(later) == ["system", "user", "assistant", "user", "assistant", "user"], roles(later))
    check("earliest turn is still in context", later[1]["content"] == "I'm going to Jaipur next week")
    check("new utterance is last", later[-1] == {"role": "user", "content": "How far is it from Delhi?"})
    check("building a request does not record it", c.turns == 2, c.turns)
    with_notes = c.messages("How far is it from Delhi?", ["FACTS", "", "STYLE"])
    check("the call's notes go right after the system prompt, before the history (empty ones dropped)",
          [m["content"] for m in with_notes[:4]] == ["SYS", "FACTS", "STYLE", "I'm going to Jaipur next week"]
          and with_notes[3:] == later[1:], [m["content"][:20] for m in with_notes])
    check("and are not recorded either", c.turns == 2 and "FACTS" not in str(c.messages("x")))

    print("\nthe greeting is the agent's first turn (the 7 Dec solar replay greeted twice)")
    c = Conversation(system_prompt="SYS", greeting="Hello, this is Trana. How can I help you today?")
    first = c.messages("hello", ["FACTS"])
    check("after the notes, before the caller's first words", roles(first) == ["system", "system", "assistant", "user"]
          and first[2]["content"] == "Hello, this is Trana. How can I help you today?", first)
    c = Conversation(system_prompt="SYS", greeting="HELLO", max_turns=2)
    for i in range(1, 5):
        c.record(f"user {i}", f"assistant {i}")
    msgs = c.messages("user 5")
    check("and it is never trimmed with the history",
          [m["content"] for m in msgs[1:]] == ["HELLO", "user 3", "assistant 3", "user 4", "assistant 4", "user 5"],
          [m["content"] for m in msgs])

    print("\nreplies with no spoken text")
    c = Conversation(system_prompt="SYS")
    c.record("hmm", "")
    check("empty reply is not sent as an empty assistant message",
          roles(c.messages("next")) == ["system", "user", "user"], roles(c.messages("next")))

    print("\ncap")
    c = Conversation(system_prompt="SYS", max_turns=3)
    for i in range(1, 6):
        c.record(f"user {i}", f"assistant {i}")
    msgs = c.messages("user 6")
    kept = [m["content"] for m in msgs if m["role"] != "system"]
    check("keeps only the last 3 exchanges", kept == [
        "user 3", "assistant 3", "user 4", "assistant 4", "user 5", "assistant 5", "user 6"], kept)
    check("counts what it dropped", (c.turns, c.dropped) == (3, 2), (c.turns, c.dropped))
    check("drops whole exchanges: history starts with a user message", msgs[1]["role"] == "user")

    print("\ntoken estimate vs Groq's real counts")
    for script, actual, text in MEASURED:
        est = estimate_tokens(text) - 6  # minus per-message framing
        check(f"{script}: estimate {est:>3} vs actual {actual:>3} -- never under, at most 45% over",
              actual <= est <= actual * 1.45, (est, actual))

    print("\ntoken budget")
    c = Conversation(system_prompt="SYS", max_turns=100, max_history_tokens=120)
    long_reply = "word " * 200  # ~250 estimated tokens on its own
    for i in range(1, 4):
        c.record(f"short question {i}", f"short answer {i}")
    check("short exchanges fit", c.turns == 3 and c.history_tokens <= 120, (c.turns, c.history_tokens))
    c.record("tell me everything", long_reply)
    check("an exchange over budget pushes out everything older", c.turns == 1 and c.dropped == 3, (c.turns, c.dropped))
    check("but the newest exchange is always kept, even alone over budget",
          c.messages("next")[-2]["content"] == long_reply)
    c.record("and then?", "short answer")
    check("next exchange evicts the oversized one", c.turns == 1 and c.history_tokens <= 120, (c.turns, c.history_tokens))

    print("\nper-call reset")
    call_1 = Conversation(system_prompt="SYS")
    call_1.record("I'm going to Jaipur", "Nice.")
    call_2 = Conversation(system_prompt="SYS")
    check("a new Conversation starts with no memory of the last call",
          call_2.turns == 0 and "Jaipur" not in str(call_2.messages("How far is it?")))

    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
