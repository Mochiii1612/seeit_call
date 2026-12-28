"""The agent going silent for good after a barge-in, as on every Vobiz call of 5 Dec 2026
(10:49-11:00 IST), and the watchdog that ends such a silence (exotel_app.LoopbackCall.rescue).
No network and no API calls: Groq is call_fakes.FakeLLM, the Vobiz line call_fakes.FakeWire,
and the TTS either call_fakes.FakeTTS or the real SarvamTTS client talking to
call_fakes.FakeBulbul on 127.0.0.1. The caller's line is test_barge_in.Line.

1. Bulbul still sending (5 Dec, calls 71ef0361 at 40 s and da6ed36c at 31 s). A reply is
   interrupted while Bulbul has more audio on its way than the websockets client buffers (16
   messages). The client stops reading the socket, never reads Sarvam's answer to its close
   frame, and closing the socket waited websockets' close_timeout (10 s). The next reply waited
   behind it, and did not even reach Groq.
2. Groq's per-minute limit (calls a65c1d33, 42256095, 44831b44). The Groq SDK retries a 429 by
   itself after Retry-After (7-19 s on 5 Dec), saying nothing. "Hello?" into that silence
   stopped the reply that had not made a sound and asked Groq again, and the silence started
   over. Now "Hello?" leaves it alone; if it is still silent 6 s on, the watchdog drops it and
   asks the caller to say it again.
3. Stuck a second time in the same call: the watchdog asks the caller to call back in a minute,
   in their language, and ends the call.
4. The TTS stuck as well (the watchdog's lines use it): each line is given up on, and the call
   still goes on, or still ends.

    python test_barge_in_stuck.py    # about 100 s: the stuck states are replayed in real time
"""

import asyncio
import logging
import sys

import os
# These calls are Telugu callers on an English-start employee: they check what is said in Telugu, so the
# call follows the caller as before 28 Dec 2026 (FOLLOW_CALLER=on). test_language checks the default.
os.environ["FOLLOW_CALLER"] = "on"
import call_fakes  # noqa: F401  (fake keys and a throwaway database, before the app loads)
import exotel_app
from call_fakes import LOG, FakeBulbul, FakeLLM, FakeTTS, phone_call, tone
from test_barge_in import PACE, Line, ask, hang_up, into_reply, loop_time, until
from voice_agent import tts_sarvam
from voice_agent.style import CALL_BACK, SAY_AGAIN

failures = 0
STUCK_S = 8.0  # silent this long after a barge-in counts as stuck (the watchdog fires at 6 s)
TAMIL_REPLY = "Trana Indian businesses-க்கு ஒரு AI voice agent. Missed calls-ஐ உடனே callback பண்ணும்."
TELUGU_Q1 = "చిరంజీవి గురించి చెప్పు"
TELUGU_A1 = "చిరంజీవి ఒక ప్రముఖ తెలుగు సినిమా నటుడు."
TELUGU_Q2 = "విజయ్ గురించి ఏమైనా good news చెప్పవా?"
TELUGU_A2 = "విజయ్ ఇటీవల తమిళనాడు ముఖ్యమంత్రి అయ్యారు."
TELUGU_Q3 = "సరే, ఇంకా ఏమైనా చెప్పండి"
TELUGU_A3 = "ఇంకా చాలా విషయాలు ఉన్నాయి."


class Loud(logging.Handler):
    """WARNING and above from the call's log, as journalctl shows them."""

    def __init__(self) -> None:
        super().__init__(logging.WARNING)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(f"{record.levelname} {record.getMessage()}")


LOUD = Loud()
logging.getLogger("exotel").addHandler(LOUD)


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


class RateLimitedLLM(FakeLLM):
    """Groq behind its tokens-per-minute limit: request k waits waits[k] seconds before its
    first word, as the Groq SDK does when it retries a 429 by itself."""

    def __init__(self, *replies, waits=()) -> None:
        super().__init__(*replies)
        self.waits = list(waits)
        self.asked_at: list[float] = []  # when each request went out

    async def stream_reply(self, messages, tools=None):
        self.asked_at.append(loop_time())
        wait = self.waits.pop(0) if self.waits else 0.0
        if wait:
            await asyncio.sleep(wait)
        async for piece in super().stream_reply(messages, tools):
            yield piece


class StuckTTS(FakeTTS):
    """FakeTTS that never sends a sound for the texts in `stuck`, as a TTS that has hung."""

    def __init__(self, stuck=(), **kwargs) -> None:
        super().__init__(**kwargs)
        self.stuck = set(stuck)

    async def synthesize_stream(self, text_chunks, language=None):
        text = "".join([chunk async for chunk in text_chunks]).strip()

        async def again():
            yield text

        if text in self.stuck:
            self.spoken.append((text, language))
            await asyncio.Event().wait()
        async for pcm in super().synthesize_stream(again(), language):
            yield pcm


def watch_barge_ins(call) -> list[float]:
    """When each barge-in pause happened (event-loop time)."""
    at, pause = [], call.pause_reply

    def spy():
        at.append(loop_time())
        return pause()

    call.pause_reply = spy
    return at


def audio_after(wire, t: float) -> float | None:
    """When the agent's audio next reached the line after `t`."""
    return next((at for at in wire.times("playAudio") if at > t), None)


def stuck_warnings(mark: int) -> list[str]:
    return [line for line in LOUD.lines[mark:] if "STUCK" in line]


async def bulbul_still_sending() -> None:
    print("\n1. a reply interrupted while Bulbul is still sending it (5 Dec, call 1 at 40 s, call 3 at 31 s)")
    async with FakeBulbul() as bulbul:
        tts_sarvam.SARVAM_TTS_URL = bulbul.url
        tts = tts_sarvam.SarvamTTS("test-key", sample_rate=8000)
        await tts.__aenter__()
        llm = RateLimitedLLM(TAMIL_REPLY, "அதுக்கு எந்த கட்டணமும் இல்லை.", "சொல்லுங்க.")
        call, wire = phone_call(llm, tts=tts)
        caller = Line(call, wire)
        call.play("prompt", tone(1.0))
        await until(lambda: call.state == "listening")
        mark, loud_mark = len(LOG.lines), len(LOUD.lines)

        ask(call, "Trana பத்தி சொல்லுங்க", "ta-IN")
        await into_reply(call, "reply-1", 0.4)
        await caller.say(1.0, "இதுக்கு எவ்வளவு செலவாகும்?", language="ta-IN")  # 'how much does it cost?'
        await until(lambda: call.barge_ins["interrupted"] == 1, timeout=5)
        stopped = loop_time()
        await asyncio.sleep(3.0)
        await caller.say(0.8, "Hello?", language="ta-IN")  # into the silence, as on 5 Dec
        await asyncio.sleep(max(0.0, stopped + 13.0 - loop_time()))

        asked = [t - stopped for t in llm.asked_at[1:]]
        heard = audio_after(wire, stopped)
        silent = (heard - stopped) if heard else loop_time() - stopped
        check(f"the next reply's request went to Groq within 1 s of the interruption "
              f"(went at {', '.join(f'{a:.1f}' for a in asked) or 'never'} s)",
              bool(asked) and asked[0] <= 1.0, asked)
        check(f"the caller heard the agent again within 2 s (silent for {silent:.1f} s)", silent <= 2.0, silent)
        never_started = [line for line in LOG.lines[mark:] if "stopped after 0.0 s of the 0.0 s sent" in line
                         and "still making it" not in line]
        check("no reply was stopped that had never even started (5 Dec: reply-6 and reply-7 of call 1, "
              "reply-4 and reply-5 of call 3)", not never_started, [line[:90] for line in never_started])
        check("the watchdog had nothing to do", not stuck_warnings(loud_mark), stuck_warnings(loud_mark))
        await hang_up(call, caller)
        began = loop_time()
        await tts.__aexit__(None, None, None)
        check(f"closing the TTS at the end of the call is quick ({loop_time() - began:.1f} s)",
              loop_time() - began <= 1.5)


async def stuck_on_groq(call, wire, caller, question: str, hello: str,
                        heard: bool = True) -> tuple[float | None, float]:
    """Ask a question that Groq is slow to answer (its 429 retry), and say `hello` into the
    silence 2.5 s on. Returns when the barge-in pause happened and, with `heard`, when the agent
    was next heard after it (event-loop times; None if not within STUCK_S + 4 s)."""
    barged = watch_barge_ins(call)
    ask(call, question, "te-IN")
    await asyncio.sleep(2.5)
    await caller.say(0.8, hello, language="te-IN")
    first = barged[0] if barged else None
    if first is None or not heard:
        return first, loop_time()
    await until(lambda: audio_after(wire, first) is not None, timeout=STUCK_S + 4)
    return first, audio_after(wire, first) or loop_time()


async def rate_limited() -> None:
    print("\n2. 'Hello?' while Groq waits out a 429 (5 Dec, call 2 at 29 s, call 5 at 126 s, call 6 at 90 s)")
    llm = RateLimitedLLM(TELUGU_A1, TELUGU_A2, TELUGU_A2, TELUGU_A2, TELUGU_A2, waits=(0, 16, 16, 16, 16))
    tts = FakeTTS(chars_per_s=PACE)
    call, wire = phone_call(llm, tts=tts)
    caller = Line(call, wire)
    barged = watch_barge_ins(call)
    call.play("prompt", tone(1.0))
    await until(lambda: call.state == "listening")
    ask(call, TELUGU_Q1, "te-IN")
    await until(lambda: call.state == "listening" and "reply-1" in call.marks_back, timeout=10)
    loud_mark = len(LOUD.lines)

    asked = loop_time()
    ask(call, TELUGU_Q2, "te-IN")  # Groq: 429, retry in 16 s
    await asyncio.sleep(2.5)
    await caller.say(0.8, "Hello?", language="te-IN")
    await asyncio.sleep(max(0.0, asked + 7.0 - loop_time()))
    await caller.say(0.8, "హలో?", language="te-IN")
    await asyncio.sleep(max(0.0, asked + 20.0 - loop_time()))  # the caller hangs up here, at the latest

    first = barged[0] if barged else None
    heard = audio_after(wire, first) if first else None
    silent = (heard - first) if heard else (loop_time() - first if first else 0.0)
    check(f"'Hello?' over a reply the caller has heard none of leaves it alone "
          f"({len(llm.asked_at) - 1} Groq requests for one question)", len(llm.asked_at) - 1 == 1,
          len(llm.asked_at) - 1)
    check(f"after the caller talked into the silence, the agent spoke within {STUCK_S:g} s "
          f"(silent for {silent:.1f} s)", first is not None and silent <= STUCK_S, silent)
    said = tts.texts()[1:]
    rescue = stuck_warnings(loud_mark)
    check("the watchdog logged it loudly (a WARNING that says STUCK, with the state it found)",
          len(rescue) == 1 and "Fake had sent no word of it" in rescue[0], LOUD.lines[loud_mark:][-3:])
    check("and asked the caller to say it again, in Telugu", SAY_AGAIN["te"] in said, said)
    check("the stuck reply never played afterwards", TELUGU_A2 not in said, said)
    check("the call was listening again, not ended", call.state == "listening" and not wire.closed,
          (call.state, wire.closed))
    await hang_up(call, caller)


async def stuck_twice() -> None:
    print("\n3. stuck a second time in the same call: the caller is asked to call back, and the call ends")
    llm = RateLimitedLLM(TELUGU_A1, TELUGU_A2, TELUGU_A3, waits=(0, 16, 16))
    tts = FakeTTS(chars_per_s=PACE)
    call, wire = phone_call(llm, tts=tts)
    caller = Line(call, wire)
    call.play("prompt", tone(1.0))
    await until(lambda: call.state == "listening")
    ask(call, TELUGU_Q1, "te-IN")
    await until(lambda: call.state == "listening" and "reply-1" in call.marks_back, timeout=10)
    loud_mark = len(LOUD.lines)

    first, heard = await stuck_on_groq(call, wire, caller, TELUGU_Q2, "Hello?")
    await until(lambda: call.state == "listening", timeout=10)
    check(f"stuck once: the caller is asked to say it again, and the call goes on "
          f"(silent for {heard - (first or heard):.1f} s)",
          first is not None and SAY_AGAIN["te"] in tts.texts() and call.state == "listening" and not wire.closed,
          (tts.texts(), call.state))

    first, heard = await stuck_on_groq(call, wire, caller, TELUGU_Q3, "హలో?")
    await until(lambda: wire.closed, timeout=15)
    rescue = stuck_warnings(loud_mark)
    check("stuck again: a second WARNING, which says it is the second time and that the call ends",
          len(rescue) == 2 and "AGAIN (2 times in this call)" in rescue[1] and "ENDING THE CALL" in rescue[1],
          rescue)
    check("the caller is asked to call back in a minute, in Telugu", tts.texts()[-1] == CALL_BACK["te"],
          tts.texts()[-2:])
    stop = next((at for at, what in wire.events if what == "stop"), None)
    line_out = audio_after(wire, first) if first else None
    check("Vobiz is told to stop the stream after the call-back line has played (Vobiz then hangs up)",
          stop is not None and line_out is not None and stop > line_out and stop >= wire.drains_at - 0.05,
          (stop, line_out, wire.drains_at))
    check("and the socket is closed", wire.closed)
    check("neither stuck reply was ever spoken", TELUGU_A2 not in tts.texts() and TELUGU_A3 not in tts.texts(),
          tts.texts())
    await hang_up(call, caller)
    summary = next((line for line in reversed(LOG.lines) if "STUCK 2 time(s)" in line), "")
    check("the call's summary counts both, and says the call was ended",
          "then to call back, and ended the call" in summary, summary[-160:])


async def tts_stuck_too() -> None:
    print("\n4. the TTS stuck as well: the watchdog's lines are given up on, and the call goes on or ends")
    llm = RateLimitedLLM(TELUGU_A1, TELUGU_A2, TELUGU_A3, waits=(0, 16, 16))
    tts = StuckTTS(stuck=(SAY_AGAIN["te"], CALL_BACK["te"]), chars_per_s=PACE)
    call, wire = phone_call(llm, tts=tts)
    caller = Line(call, wire)
    call.play("prompt", tone(1.0))
    await until(lambda: call.state == "listening")
    ask(call, TELUGU_Q1, "te-IN")
    await until(lambda: call.state == "listening" and "reply-1" in call.marks_back, timeout=10)
    loud_mark = len(LOUD.lines)

    await stuck_on_groq(call, wire, caller, TELUGU_Q2, "Hello?", heard=False)
    await until(lambda: len(stuck_warnings(loud_mark)) == 1, timeout=10)
    fired = loop_time()
    await until(lambda: call.state == "listening", timeout=exotel_app.LINE_AUDIO_WAIT_S + 4)
    took = loop_time() - fired
    gave_up = [line for line in LOUD.lines[loud_mark:] if line.startswith("ERROR") and "say-again-1" in line]
    check(f"the say-again line with no audio is given up on after {exotel_app.LINE_AUDIO_WAIT_S:g} s, "
          f"as an ERROR", bool(gave_up), LOUD.lines[loud_mark:][-3:])
    check(f"and the call listens again ({took:.1f} s after the watchdog fired)",
          call.state == "listening" and not wire.closed and took <= exotel_app.LINE_AUDIO_WAIT_S + 1,
          (call.state, wire.closed, took))

    # The second time, the call-back line hangs for good (it is not given up on here), and
    # whatever holds it, the call still ends CALL_BACK_DEADLINE_S after it was queued.
    wait, deadline = exotel_app.LINE_AUDIO_WAIT_S, exotel_app.CALL_BACK_DEADLINE_S
    exotel_app.LINE_AUDIO_WAIT_S, exotel_app.CALL_BACK_DEADLINE_S = 60.0, 3.0
    try:
        await stuck_on_groq(call, wire, caller, TELUGU_Q3, "హలో?", heard=False)
        await until(lambda: len(stuck_warnings(loud_mark)) == 2, timeout=10)
        fired = loop_time()
        ended = await until(lambda: wire.closed, timeout=6)
        took = loop_time() - fired
    finally:
        exotel_app.LINE_AUDIO_WAIT_S, exotel_app.CALL_BACK_DEADLINE_S = wait, deadline
    late = [line for line in LOUD.lines[loud_mark:] if "has not finished" in line and "ending the call anyway" in line]
    check(f"a call-back line that never plays still ends the call, at the deadline "
          f"({took:.1f} s after the watchdog fired, deadline 3 s), with a WARNING",
          ended and bool(late) and 2.9 <= took <= 3.5, (ended, took, LOUD.lines[loud_mark:][-2:]))
    await hang_up(call, caller)


async def main() -> None:
    for scenario in (bulbul_still_sending, rate_limited, stuck_twice, tts_stuck_too):
        await scenario()
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    asyncio.run(main())
