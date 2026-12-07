"""Which part of a phone request Groq's prompt cache can serve. No network: Groq is
call_fakes.FakeLLM, and the calls are fake.

Groq serves the longest prefix a request shares with an earlier one from its cache, at half
price, and cached tokens do not count toward the 8,000 tokens a minute; everything after the
first difference is paid in full (console.groq.com/docs/prompt-caching). So the notes that stay
the same all call (the facts, the honesty rule, the language note) go right after the system
prompt, and only what changes every turn goes after the caller's words.

    python test_prompt_cache.py
"""

import asyncio
import json
import sys
import tempfile
from pathlib import Path

import call_fakes  # noqa: F401  (fake keys and a throwaway database, before the app loads)
import exotel_app
from call_fakes import FakeLLM, agent_call, caller_says
from voice_agent.conversation import estimate_tokens
from voice_agent.facts import ALL_FACTS_BELOW, FactStore
from voice_agent.style import NO_INFO, language_note

failures = 0
TELUGU = ["హలో అండి, ట్రానా అంటే ఏమిటి చెప్పండి?", "దీని ధర ఎంత ఉంటుంది అండి?", "మీ ఆఫీస్ ఎక్కడ ఉంది అండి?"]
ENGLISH = "Okay, can you tell me in English where the office is?"
NEW_TOKENS_MAX = 450  # estimated tokens a later request may add beyond the one before (was ~1,100)


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def shared(a: list[dict], b: list[dict]) -> int:
    """How many leading messages two requests have in common: what the cache can serve."""
    n = 0
    while n < min(len(a), len(b)) and a[n] == b[n]:
        n += 1
    return n


def last_user(messages: list[dict]) -> int:
    return max(i for i, m in enumerate(messages) if m["role"] == "user")


def new_tokens(before: list[dict], after: list[dict]) -> int:
    """Estimated tokens of `after` past what it shares with `before`."""
    return sum(estimate_tokens(m["content"]) for m in after[shared(before, after):])


def store_of(n: int) -> FactStore:
    """A fact store with n facts, in a file of its own."""
    path = Path(tempfile.mkdtemp()) / "facts.json"
    facts = [{"id": f"f{i}", "topic": f"topic {i}", "text": f"Fact number {i} about the office.",
              "keywords": ["office"] if i % 2 else []} for i in range(n)]
    path.write_text(json.dumps({"employee": "Trana", "facts": facts}))
    return FactStore(path)


async def one_call(store: FactStore | None = None, turns=TELUGU, then: str = "") -> list[list[dict]]:
    """The requests a call sends to Groq, turn by turn."""
    replies = ["Trana Indian businesses కోసం ఒక AI voice agent అండి.", "ఇప్పటికి pricing ఇంకా లేదు అండి.",
               "మా office నెల్లూరులో ఉంది అండి.", "Our office is in Nellore."]
    llm = FakeLLM(*replies)
    call = agent_call(llm)
    if store is not None:
        call.facts = store
    for text in turns:
        await caller_says(call, text, "te-IN")
    if then:
        await caller_says(call, then, "en-IN")
    return [r["messages"] for r in llm.requests]


async def main() -> None:
    print("a Telugu call of three turns")
    first, second, third = await one_call()
    notes = [m["content"] for m in first[1:last_user(first)]]
    check("right after the system prompt: the facts, the honesty rule and the Telugu note",
          len(notes) == 3 and notes[0].startswith("FACTS ABOUT Trana") and notes[1].startswith("FACTUAL HONESTY")
          and NO_INFO["te"] in notes[1] and notes[2] == language_note("te"), [n[:30] for n in notes])
    after = [m["content"] for m in first[last_user(first) + 1:]]
    check("after the caller's words only this moment and the reminder, which is last",
          len(after) == 2 and after[0].startswith("RIGHT NOW in India") and after[1].startswith(
              "The caller is speaking Telugu."), [a[:30] for a in after])
    for n, (before, now) in enumerate(((first, second), (second, third)), start=2):
        check(f"request {n} starts with all of request {n - 1} up to its caller's words "
              f"({shared(before, now)} of {last_user(before) + 1} messages)",
              shared(before, now) >= last_user(before) + 1, (shared(before, now), last_user(before) + 1))
        added = new_tokens(before, now)
        check(f"and adds ~{added} estimated tokens past that (at most {NEW_TOKENS_MAX}; the notes after "
              f"the caller's words used to make it ~1,100)", added <= NEW_TOKENS_MAX, added)
    check("the history sits between the notes and the new words",
          [m["role"] for m in third] == ["system"] * 4 + ["user", "assistant"] * 2 + ["user", "system", "system"],
          [m["role"] for m in third])
    check("no note is in the call's memory", not any(m["role"] == "system" for m in third[4:last_user(third)]))

    print("\nthe caller changes language")
    *_, before, english = await one_call(then=ENGLISH)
    notes = [m["content"] for m in english[1:4]]
    check("the notes before the history switch to English with the call",
          notes[2] == language_note("en") and NO_INFO["en"] in notes[1] and NO_INFO["te"] not in notes[1],
          [n[:30] for n in notes])
    check("so the request before shares only the system prompt and the facts with it (one miss, then "
          "cached again)", shared(before, english) == 2, shared(before, english))

    print(f"\na store too big to send whole ({ALL_FACTS_BELOW + 5} facts)")
    big = store_of(ALL_FACTS_BELOW + 5)
    first, second = await one_call(big, TELUGU[:2])
    notes = [m["content"] for m in first[1:last_user(first)]]
    after = [m["content"] for m in first[last_user(first) + 1:]]
    check("before the history only the language note: the facts differ from question to question",
          notes == [language_note("te")], [n[:30] for n in notes])
    check("after the caller's words: the facts picked for it, the honesty rule, this moment, the reminder",
          len(after) == 4 and after[0].startswith("FACTS ABOUT") and after[1].startswith("FACTUAL HONESTY")
          and after[2].startswith("RIGHT NOW") and after[3].startswith("The caller is speaking"),
          [a[:30] for a in after])
    check("picked, not the whole store", after[0].count("\n- ") < ALL_FACTS_BELOW, after[0].count("\n- "))
    check("the language note is still shared with the next request",
          shared(first, second) >= last_user(first) + 1, shared(first, second))

    print("\nan empty store")
    first, = await one_call(store_of(0), TELUGU[:1])
    after = [m["content"] for m in first[last_user(first) + 1:]]
    check("'none of the stored facts match this question' stays with the question",
          after[0] == exotel_app.facts_and_honesty(store_of(0), [], "te")[0] and "none" in after[0], after[0][:60])

    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    asyncio.run(main())
