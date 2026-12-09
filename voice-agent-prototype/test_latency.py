"""How long the caller waits for a reply: the silence setting (STT_SILENCE_MS) and the
report ./deploy.sh latency prints from the agent's log (voice_agent/latency_report.py).

Offline: a fake Sarvam STT, and log lines written here. Run: ./venv/bin/python test_latency.py
"""

from __future__ import annotations

import asyncio
import io
import os
import sys

import call_fakes  # noqa: F401  (fake keys and a throwaway database, before the app loads)
import exotel_app
from call_fakes import FakeLLM, phone_call
from voice_agent import latency_report
from voice_agent import stt as stt_module

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + ("" if ok else f": {detail!r}"))
    failures += not ok


def setting() -> None:
    print("\nSTT_SILENCE_MS: the silence wait, 700 ms unless set, kept within 300-1500 ms")
    seen = {}
    for value in (None, "", "abc", "-200", "650.5", "500", " 400 ", "100", "9000"):
        os.environ.pop("STT_SILENCE_MS", None) if value is None else os.environ.__setitem__("STT_SILENCE_MS", value)
        seen[value] = exotel_app.silence_ms()
    os.environ.pop("STT_SILENCE_MS", None)
    check("unset, empty or not a whole number: 700, as before",
          all(seen[v] == 700 for v in (None, "", "abc", "-200", "650.5")), seen)
    check("a number is used, spaces allowed", seen["500"] == 500 and seen[" 400 "] == 400, seen)
    check("too short or too long is kept in range", seen["100"] == 300 and seen["9000"] == 1500, seen)


async def on_the_line() -> None:
    print("\nthe call's Sarvam session gets it, and its log line and latency rows say which")
    made: list[dict] = []

    class FakeSTT:
        def __init__(self, api_key, **kw):
            made.append(kw)
            self.model, self.keyterms = "saaras:v4", ()
            self.sample_rate, self.audio_bytes = kw.get("sample_rate", 8000), 0

        async def stream(self, chunks):
            return
            yield

    real, said = stt_module.SarvamSTT, []
    stt_module.SarvamSTT = FakeSTT
    try:
        calls = []
        for value in (None, "450"):
            os.environ.pop("STT_SILENCE_MS", None) if value is None else os.environ.__setitem__("STT_SILENCE_MS", value)
            call, _ = phone_call(FakeLLM())
            call.say = said.append
            await call._transcribe_loop()
            calls.append(call)
    finally:
        stt_module.SarvamSTT = real
        os.environ.pop("STT_SILENCE_MS", None)
    check("unset: Sarvam is asked for 700 ms, as before", made[0].get("silence_duration_ms") == 700, made[0])
    check("STT_SILENCE_MS=450: Sarvam is asked for 450 ms", made[1].get("silence_duration_ms") == 450, made[1])
    stt_lines = [line for line in said if line.startswith("STT: Sarvam")]
    check("the STT line names it, and says when it came from STT_SILENCE_MS",
          "silence_duration_ms=700;" in stt_lines[0] and "silence_duration_ms=450 (STT_SILENCE_MS);" in stt_lines[1],
          stt_lines)
    check("the call keeps it, for its latency rows", calls[1].silence_ms == 450, calls[1].silence_ms)


LOG = """\
12:00:00.000 [  0.10 s] STT: Sarvam saaras:v4, 8000 Hz, silence_duration_ms=700; keyterms: none (no areas)
12:00:05.000 [  5.00 s] STT FINAL #1 [en-IN]: My name is Example Person
12:00:06.000 [  6.00 s] turn reply-1 latency
    waiting for end of speech (Sarvam VAD, 700 ms)
    STT: end of speech -> final transcript             200 ms
    held: the greeting or a nudge was still playing   2500 ms
    LLM: transcript -> first token                     180 ms
    TTS: first token -> first audio                    220 ms
    first audio chunk -> sent to Vobiz                   0 ms
    ------------------------------------------------------
    Sarvam end-of-speech -> reply audio on the wire   3100 ms
    caller went quiet -> reply audio (est., +VAD wait)  3800 ms  (+ Vobiz and the phone network)
12:00:09.000 [  9.00 s] turn reply-2 latency
    waiting for end of speech (Sarvam VAD, 700 ms)
    STT: end of speech -> final transcript             250 ms
    LLM: transcript -> first token                     170 ms
    TTS: first token -> first audio                    230 ms
    first audio chunk -> sent to Vobiz                   0 ms
    ------------------------------------------------------
    Sarvam end-of-speech -> reply audio on the wire    650 ms
    caller went quiet -> reply audio (est., +VAD wait)  1350 ms  (+ Vobiz and the phone network)
12:00:12.000 [ 12.00 s] turn reply-3 latency
    waiting for end of speech (Sarvam VAD, 700 ms)
    STT: end of speech -> final transcript             250 ms
    LLM: transcript -> web search asked for            300 ms
    web search (the filler plays meanwhile)           1500 ms
    first audio chunk -> sent to Vobiz                   0 ms
    Sarvam end-of-speech -> reply audio on the wire    900 ms
12:01:00.000 [  0.10 s] STT: Sarvam saaras:v4, 8000 Hz, silence_duration_ms=450 (STT_SILENCE_MS); keyterms: none
12:01:05.000 [  5.00 s] turn reply-1 latency
    waiting for end of speech (Sarvam VAD, 450 ms)
    STT: end of speech -> final transcript             240 ms
    LLM: transcript -> first token                     900 ms
    TTS: first token -> first audio                    220 ms
    first audio chunk -> sent to Vobiz                   0 ms
    ------------------------------------------------------
    Sarvam end-of-speech -> reply audio on the wire   1360 ms
    caller went quiet -> reply audio (est., +VAD wait)  1810 ms  (+ Vobiz and the phone network)
12:01:06.000 [  6.00 s] LLM reply (raw): 'Yes, we do.'
"""


def report() -> None:
    print("\nthe report: per silence setting, held and searching turns apart, no words")
    turns = latency_report.parse(io.StringIO(LOG))
    check("four turns, each under the silence setting of its call",
          [(t.name, t.silence_ms) for t in turns]
          == [("reply-1", 700), ("reply-2", 700), ("reply-3", 700), ("reply-1", 450)],
          [(t.name, t.silence_ms) for t in turns])
    check("the held turn and the searching one are marked", turns[0].held and turns[2].searched
          and not turns[1].held and not turns[1].searched, turns)
    check("its stages are read", turns[1].ms == {"stt": 250, "llm": 170, "tts": 230, "send": 0,
                                                 "reply": 650, "quiet": 1350}, turns[1].ms)
    text = "\n".join(latency_report.summary(turns))
    print("\n".join("      | " + line for line in text.splitlines()))
    check("700 ms: one plain reply counted, the searching one left out",
          "silence wait 700 ms: 1 replies (and 1 that searched the web, left out)" in text, text)
    check("the held one is counted on its own line", "1 more held until the greeting or a nudge had played "
          "(median 2500 ms held)" in text, text)
    check("within 700/800 ms, both clocks",
          "within 700 ms of the end of speech: 1 of 1; of the caller going quiet: 0 of 1" in text, text)
    check("the 450 ms calls apart, their slow reply named by stage",
          "silence wait 450 ms: 1 replies" in text and "12:01:05 reply-1    1360 ms, mostly LLM" in text, text)
    check("no caller's or agent's words", "Example Person" not in text and "Yes, we do" not in text, text)
    check("an empty log says so", latency_report.summary([]) == ["  no measured replies in this part of the log"])


async def main() -> None:
    setting()
    await on_the_line()
    report()
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    asyncio.run(main())
