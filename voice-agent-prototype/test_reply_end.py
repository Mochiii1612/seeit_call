"""How an LLM reply ends, and what happens when it ends badly. No network: Groq is an httpx
stand-in or call_fakes.FakeLLM, the TTS is call_fakes.FakeTTS.

From the 8 Dec 2026 Qwen call, where replies came back as "… May I have", "Sure.", "Could",
"" and "": the caller heard the fragments, then silence twice, and the call's memory filled
with the cut-off turns the model went on copying.

  * every reply's finish reason, token counts and any reasoning text are logged;
  * a reply that ends mid-sentence loses the unfinished part (test_sanitize.py has the filter);
  * a reply with nothing left is asked for once more, then the say-again line is spoken;
  * the call's memory never holds an empty or fragment-only agent turn.

    python test_reply_end.py
"""

import asyncio
import json
import logging
import sys

import httpx

import os
# These calls are Telugu callers on an English-start employee: they check what is said in Telugu, so the
# call follows the caller as before 28 Dec 2026 (FOLLOW_CALLER=on). test_language checks the default.
os.environ["FOLLOW_CALLER"] = "on"
import call_fakes  # noqa: F401  (fake keys and a throwaway database, before the app loads)
import exotel_app
from call_fakes import LOG, FakeLLM, FakeTTS, agent_call, caller_says, end_call
from voice_agent.llm import GroqLLM, describe_finish
from voice_agent.ops import bus
from voice_agent.style import SAY_AGAIN

failures = 0
TELUGU = "నమస్కారం మీరు ఎలా ఉన్నారు"  # enough Telugu words to switch the call to Telugu


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


class Levels(logging.Handler):
    """(level, message) of every line the call logs."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.records: list[tuple[str, str]] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append((record.levelname, record.getMessage()))

    def warnings(self) -> list[str]:
        return [message for level, message in self.records if level == "WARNING"]


LEVELS = Levels()
logging.getLogger("exotel").addHandler(LEVELS)


def chunk(delta: dict, finish: str | None = None, x_groq: dict | None = None) -> str:
    body = {"id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "qwen/qwen3.8-27b",
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    if x_groq is not None:
        body["x_groq"] = x_groq
    return "data: " + json.dumps(body) + "\n\n"


async def groq_reply(*chunks: str) -> tuple[GroqLLM, str]:
    """A GroqLLM whose one request streams `chunks`; returns it and the text it yielded."""

    def groq(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="".join(chunks) + "data: [DONE]\n\n",
                              headers={"content-type": "text/event-stream"})

    llm = GroqLLM("groq-test", model="qwen/qwen3.8-27b", transport=httpx.MockTransport(groq))
    text = "".join([d async for d in llm.stream_reply([{"role": "user", "content": "hi"}])])
    await llm.aclose()
    return llm, text


async def finish_logged() -> None:
    print("what Groq says about how a reply ended is kept, and logged")
    usage = {"prompt_tokens": 1203, "completion_tokens": 12, "total_tokens": 1215,
             "completion_tokens_details": {"reasoning_tokens": 5}, "prompt_tokens_details": {"cached_tokens": 1024}}
    llm, text = await groq_reply(
        chunk({"role": "assistant", "reasoning": "The caller wants a "}),
        chunk({"reasoning": "callback."}),
        chunk({"content": "Sure."}),
        chunk({}, "stop", x_groq={"id": "req_1", "usage": usage}))
    check("the reasoning is not part of the reply", text == "Sure.", text)
    check("finish reason, token counts and reasoning are kept",
          llm.last_finish_reason == "stop" and llm.last_usage is not None
          and llm.last_usage.completion_tokens == 12 and llm.last_reasoning == "The caller wants a callback.",
          (llm.last_finish_reason, llm.last_usage, llm.last_reasoning))
    line = describe_finish(llm.last_finish_reason, llm.last_usage, llm.last_reasoning)
    check("described: reason, tokens in (cached) and out (reasoning), total",
          line.startswith("finish reason stop; tokens 1203 in (1024 cached) + 12 out (of which 5 reasoning) = 1215"),
          line)
    check("  and the reasoning text, noted as not spoken",
          "REASONING text arrived (28 chars, not spoken): 'The caller wants a callback.'" in line, line)

    llm, text = await groq_reply(chunk({"role": "assistant", "content": "Could"}), chunk({}, "stop"))
    line = describe_finish(llm.last_finish_reason, llm.last_usage, llm.last_reasoning)
    check("8 Dec's 'Could': 'stop', not 'length'; no counts sent, no reasoning",
          line == "finish reason stop; no token counts sent; no reasoning text", line)
    llm, text = await groq_reply(chunk({"role": "assistant", "content": "One"}), chunk({}, "length"))
    check("the token cap shows as 'length'",
          describe_finish(llm.last_finish_reason, llm.last_usage).startswith("finish reason length"))
    line = describe_finish(None, None, closed_early="at its first question")
    check("a stream we closed ourselves says so", line.startswith("stream closed by us (at its first question)"), line)
    long = describe_finish("stop", None, "x" * 500)
    check("a long reasoning text is shortened in the log", "(500 chars" in long and len(long) < 260, len(long))


async def turn(llm: FakeLLM, *said: tuple[str, str]):
    """A call in agent mode; the caller says each (text, language) in turn."""
    tts = FakeTTS()
    call = agent_call(llm, tts=tts)
    for text, language in said:
        await caller_says(call, text, language)
    return call, tts


def logged(text: str) -> list[str]:
    return [line for line in LOG.lines if text in line]


async def every_reply_logged() -> None:
    print("\nevery phone reply logs how it ended")
    LOG.lines.clear()
    call, tts = await turn(FakeLLM("Sure, our team will call you back."), ("I want solar.", "en-IN"))
    lines = logged("LLM finish: ")
    check("one 'LLM finish' line for the reply", len(lines) == 1 and lines[0].endswith(
        "LLM finish: finish reason stop; no token counts sent; no reasoning text"), lines)
    await end_call(call)


async def empty_replies() -> None:
    print("\nan empty reply is asked for once more")
    LOG.lines.clear()
    LEVELS.records.clear()
    llm = FakeLLM("", "Sure. What is your name?", "Please go ahead.")
    call, tts = await turn(llm, ("I want solar.", "en-IN"), ("Can you note my name?", "en-IN"))
    check("two requests for the first turn, the same both times",
          len(llm.requests) == 3 and llm.requests[0]["messages"] == llm.requests[1]["messages"], len(llm.requests))
    check("the second answer is spoken", tts.texts()[0] == "Sure. What is your name?", tts.texts())
    check("a WARNING says so", any("EMPTY LLM REPLY to reply-1" in w and "asking Fake once more" in w
                                   for w in LEVELS.warnings()), LEVELS.warnings())
    turn_1 = [t for t in bus.calls[call.call_id]["turns"] if t["n"] == 1][0]
    check("the dashboard marks it", "LLM: empty reply, asked again" in turn_1["guards"], turn_1["guards"])
    history = [m for m in llm.requests[2]["messages"] if m["role"] != "system"][1:]
    check("memory: the exchange with the answer that was spoken",
          history[:2] == [{"role": "user", "content": "I want solar."},
                          {"role": "assistant", "content": "Sure. What is your name?"}], history)
    await end_call(call)

    print("\na reply with no finished sentence counts as empty (8 Dec's 'Could')")
    LOG.lines.clear()
    llm = FakeLLM("Could", "Could you tell me your name?")
    call, tts = await turn(llm, ("O.", "en-IN"))
    check("asked again, and the second answer spoken, not 'Could'",
          len(llm.requests) == 2 and tts.texts() == ["Could you tell me your name?"], tts.texts())
    check("the dropped fragment is logged", any("UNFINISHED ending dropped" in line and "'Could'" in line
                                                for line in LOG.lines), logged("UNFINISHED"))
    turn_1 = [t for t in bus.calls[call.call_id]["turns"] if t["n"] == 1][0]
    check("  and shown on the dashboard", "sanitizer: dropped an unfinished ending" in turn_1["guards"],
          turn_1["guards"])
    await end_call(call)

    print("\nempty twice: the say-again line, in the caller's language")
    LEVELS.records.clear()
    llm = FakeLLM("", "మీ", "సరే అండి, మీ పేరు చెప్పండి.")
    call, tts = await turn(llm, (TELUGU, "te-IN"), ("నా పేరు రవి, నేను solar గురించి అడుగుతున్నాను", "te-IN"))
    check("two requests, then no third for that turn", len(llm.requests) == 3, len(llm.requests))
    check("the Telugu say-again line was spoken", tts.texts()[0] == SAY_AGAIN["te"], tts.texts())
    check("a WARNING says so", any("EMPTY LLM REPLY AGAIN to reply-1 (2 tries)" in w for w in LEVELS.warnings()),
          LEVELS.warnings())
    turn_1 = [t for t in bus.calls[call.call_id]["turns"] if t["n"] == 1][0]
    check("the dashboard marks it", "LLM: empty reply 2 times, said the say-again line" in turn_1["guards"],
          turn_1["guards"])
    history = [m for m in llm.requests[2]["messages"] if m["role"] != "system"][1:]
    check("memory: neither the caller's words nor the line; they will say it again",
          history == [{"role": "user", "content": "నా పేరు రవి, నేను solar గురించి అడుగుతున్నాను"}], history)
    await end_call(call)


async def fragments_not_kept() -> None:
    print("\nthe call's memory keeps only finished sentences of a reply")
    llm = FakeLLM("I can't book it on this call; our team will call you back. May I have", "Thank you.")
    call, tts = await turn(llm, ("Book a survey.", "en-IN"), ("Okay.", "en-IN"))
    check("spoken without the fragment", tts.texts()[0] == "I can't book it on this call; our team will call you back.",
          tts.texts())
    history = [m for m in llm.requests[1]["messages"] if m["role"] != "system"][1:]
    check("and kept without it",
          history[:2] == [{"role": "user", "content": "Book a survey."},
                          {"role": "assistant", "content": "I can't book it on this call; our team will call you back."}],
          history)
    check("no agent turn in the request is empty or unfinished",
          all(m["content"].rstrip().endswith((".", "?", "!", "।")) for m in llm.requests[1]["messages"]
              if m["role"] == "assistant"), [m["content"] for m in llm.requests[1]["messages"] if m["role"] == "assistant"])
    await end_call(call)


async def main() -> None:
    await finish_logged()
    await every_reply_logged()
    await empty_replies()
    await fragments_not_kept()
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    asyncio.run(main())
