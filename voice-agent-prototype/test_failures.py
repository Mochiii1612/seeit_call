"""A paid service stops serving the agent mid-call (voice_agent/failures.py): out of credit, or
the API key refused. No network and no API calls: Sarvam's STT, the LLM and the TTS are
stand-ins that fail the way the real ones do, and the line is call_fakes.FakeWire.

On 9 Dec 2026 from 19:55 every call's speech recognition was refused with "quota_exceeded:
Credits exhausted". Callers heard the greeting (a recorded clip), then only "are you there?"
nudges until they hung up. Now: the cached call-back line, then the call ends.

    python test_failures.py
"""

import asyncio
import sys

import httpx
from groq import AuthenticationError, RateLimitError
from websockets.datastructures import Headers
from websockets.exceptions import InvalidStatus
from websockets.http11 import Response

import call_fakes  # noqa: F401  (fake keys and a throwaway database, before the app loads)
import exotel_app
from call_fakes import LOG, FakeLLM, FakeTTS, end_call, phone_call, tone
from voice_agent import failures, stt
from voice_agent.call_records import record_from
from voice_agent.ops import bus
from voice_agent.stt import SarvamSTTError
from voice_agent.tts_sarvam import SarvamTTSError

problems = 0
CALL_BACK_S = 2.0  # the stand-in call-back clip
STT_QUOTA = "quota_exceeded: Credits exhausted. Visit the API Dashboard to review and manage your subscription."


def check(label: str, ok: bool, detail: object = "") -> None:
    global problems
    problems += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def http_error(cls, status: int, body: dict):
    request = httpx.Request("POST", "https://api.example/v1/chat/completions")
    return cls(f"Error code: {status} - {body}", response=httpx.Response(status, request=request), body=body)


def refused_handshake(status: int) -> InvalidStatus:
    return InvalidStatus(Response(status, "Refused", Headers()))


def kinds() -> None:
    print("which errors are a failure, and which are not")
    cases = [
        ("Sarvam STT out of credit", SarvamSTTError(STT_QUOTA), failures.CREDIT),
        ("Sarvam TTS out of credit", SarvamTTSError("Credits exhausted (code quota_exceeded)"), failures.CREDIT),
        ("Sarvam's REST API out of credit (429)", http_error(RateLimitError, 429, {"error": {
            "message": "You have exhausted your credits", "code": "insufficient_quota_error"}}), failures.CREDIT),
        ("Sarvam's REST API: invalid key (403)", http_error(AuthenticationError, 403, {"error": {
            "message": "Invalid API key", "code": "invalid_api_key_error"}}), failures.KEY),
        ("Groq: invalid key (401)", http_error(AuthenticationError, 401, {"error": {
            "message": "Invalid API Key", "code": "invalid_api_key"}}), failures.KEY),
        ("a websocket handshake refused with 401", refused_handshake(401), failures.KEY),
        ("a websocket handshake refused with 402", refused_handshake(402), failures.CREDIT),
        ("Groq's per-minute rate limit (429): not a failure, it passes", http_error(RateLimitError, 429, {"error": {
            "message": "Rate limit reached for model on tokens per minute (TPM)", "code": "rate_limit_exceeded"}}), None),
        ("a timeout", TimeoutError(), None),
        ("a bug", KeyError("turn"), None),
    ]
    for label, exc, kind in cases:
        check(label, failures.kind_of(exc) == kind, failures.kind_of(exc))
    try:
        try:
            raise SarvamSTTError(STT_QUOTA)
        except SarvamSTTError as inner:
            raise RuntimeError("the stream ended") from inner
    except RuntimeError as outer:
        check("found through what caused it", failures.kind_of(outer) == failures.CREDIT)
    group = ExceptionGroup("a task group", [ValueError("x"), SarvamSTTError(STT_QUOTA)])
    check("and inside an exception group", failures.kind_of(group) == failures.CREDIT)
    llm_error = failures.tag(http_error(AuthenticationError, 401, {"error": {"code": "invalid_api_key"}}), "Groq", "the LLM")
    failures.tag(llm_error, "Sarvam", "the voice")  # it came out through the TTS: still the LLM's
    found = failures.found(llm_error)
    check("an LLM error that surfaces through the TTS stays the LLM's",
          found is not None and (found.provider, found.service, found.headline) == ("Groq", "the LLM", "Groq API key refused"),
          found)
    check("the headline Home shows", failures.classify(SarvamSTTError(STT_QUOTA), "Sarvam", "speech recognition").headline
          == "Sarvam credit exhausted")


class DeadSTT:
    """SarvamSTT, out of credit: its first answer is the error, as at 19:55 on 9 Dec."""

    model, keyterms = "saaras:v4", ()

    def __init__(self, *args, **kwargs) -> None:
        pass

    async def stream(self, audio):
        await asyncio.sleep(0.05)
        raise SarvamSTTError(STT_QUOTA)
        yield  # noqa: unreachable: an async generator


class RefusedLLM(FakeLLM):
    provider = "Sarvam"

    async def stream_reply(self, messages, tools=None):
        self.requests.append({"messages": messages, "tools": tools})
        raise http_error(AuthenticationError, 403, {"error": {"message": "Invalid API key", "code": "invalid_api_key_error"}})
        yield  # noqa


class LimitedLLM(FakeLLM):
    async def stream_reply(self, messages, tools=None):
        self.requests.append({"messages": messages, "tools": tools})
        raise http_error(RateLimitError, 429, {"error": {"message": "Rate limit reached: tokens per minute",
                                                          "code": "rate_limit_exceeded"}})
        yield  # noqa


class BrokeTTS(FakeTTS):
    provider = "Sarvam"

    async def synthesize_stream(self, text_chunks, language=None):
        async for _ in text_chunks:
            raise SarvamTTSError("Credits exhausted (code quota_exceeded)")
        yield b""


async def until(condition, timeout: float = 10.0) -> bool:
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while not condition():
        if loop.time() > deadline:
            return False
        await asyncio.sleep(0.02)
    return True


def lines_with(text: str, since: int) -> list[str]:
    return [line for line in LOG.lines[since:] if text in line]


def checkpoints(wire) -> list[str]:
    return [what.split(" ", 1)[1] for _, what in wire.events if what.startswith("checkpoint")]


async def stt_out_of_credit() -> None:
    print("\nspeech recognition out of credit as the call starts (9 Dec, 19:55)")
    since = len(LOG.lines)
    call, wire = phone_call(FakeLLM("Hello!"))
    bus.call_started(call.call_id, source="vobiz (agent)")
    call.play("prompt", tone(1.0))
    call.spawn(call._transcribe_loop(), "stt")
    call.spawn(call.watch_silence(), "silence")
    ended = await until(lambda: wire.closed)
    check("the greeting plays, then the call-back line, then the call ends", ended
          and checkpoints(wire) == ["prompt", "call-back"], checkpoints(wire))
    check(f"the caller hears all of it: {1 + CALL_BACK_S:g} s", abs(wire.played_s - (1 + CALL_BACK_S)) < 0.1, wire.played_s)
    check("no 'are you there?' nudge", not any("nudge" in name for name in checkpoints(wire)))
    failing = lines_with("CALLS FAILING", since)
    check("one clear log line: what failed, what was said, and how to fix it", len(failing) == 1
          and "CALLS FAILING: Sarvam credit exhausted. Speech recognition refused this call: SarvamSTTError: "
              "quota_exceeded" in failing[0]
          and "Playing the cached call-back line (en) and ending the call" in failing[0]
          and "./deploy.sh agent-sarvam-key" in failing[0], failing)
    check("and no 'STT ERROR' line besides it", not lines_with("STT ERROR", since))
    record = record_from(bus.calls[call.call_id], provider="vobiz", greeting="Hello.", language="en", end_reason="x",
                         failure=call.failure.headline)
    check("the call's record carries it", record.failure == "Sarvam credit exhausted", record.failure)
    sent = []
    call.records = type("Writer", (), {"submit": lambda self, r: sent.append(r)})()
    call.submit_record()
    check("and submit_record sends it", [r.failure for r in sent] == ["Sarvam credit exhausted"], sent)
    await end_call(call)


async def behind_a_long_greeting() -> None:
    print("\nthe call-back line queued behind a greeting longer than its deadline")
    deadline = exotel_app.CALL_BACK_DEADLINE_S
    exotel_app.CALL_BACK_DEADLINE_S = 2.5  # as if the greeting were longer than the real 15 s
    try:
        call, wire = phone_call(FakeLLM())
        call.play("prompt", tone(3.0))
        call.spawn(call._transcribe_loop(), "stt")
        ended = await until(lambda: wire.closed)
        check("the deadline counts from when the line starts: the caller hears all of both",
              ended and checkpoints(wire) == ["prompt", "call-back"] and abs(wire.played_s - (3 + CALL_BACK_S)) < 0.1,
              (checkpoints(wire), wire.played_s))
        await end_call(call)
    finally:
        exotel_app.CALL_BACK_DEADLINE_S = deadline


async def llm_key_refused() -> None:
    print("\nthe LLM refuses the key on the first reply (the voice is another provider's)")
    since = len(LOG.lines)
    llm = RefusedLLM()
    call, wire = phone_call(llm)
    call.on_stt_event(type("Final", (), {"kind": "final", "text": "Do you install solar panels?", "language": "en-IN"})())
    ended = await until(lambda: wire.closed)
    check("the call-back line, then the call ends", ended and checkpoints(wire)[-1:] == ["call-back"], checkpoints(wire))
    failing = lines_with("CALLS FAILING", since)
    check("named as the LLM's failure, not the voice's, though it came out through the TTS",
          len(failing) == 1 and "Sarvam API key refused. The LLM refused this call" in failing[0], failing)
    check("no 'ERROR while producing' traceback line", not lines_with("ERROR while producing", since))
    check("the LLM was asked once: no retry, no post-call request", len(llm.requests) == 1 and not llm.completions)
    await end_call(call)


async def tts_out_of_credit() -> None:
    print("\nthe voice runs out of credit mid-reply")
    since = len(LOG.lines)
    call, wire = phone_call(FakeLLM("We install rooftop solar."), tts=BrokeTTS())
    call.on_stt_event(type("Final", (), {"kind": "final", "text": "What do you do?", "language": "en-IN"})())
    ended = await until(lambda: wire.closed)
    failing = lines_with("CALLS FAILING", since)
    check("the call-back clip (not the dead TTS), then the call ends", ended and checkpoints(wire)[-1:] == ["call-back"]
          and abs(wire.played_s - CALL_BACK_S) < 0.1, (checkpoints(wire), wire.played_s))
    check("named as the voice's failure", len(failing) == 1 and "Sarvam credit exhausted. The voice refused" in failing[0],
          failing)
    await end_call(call)


async def a_rate_limit_is_not_one() -> None:
    print("\na per-minute rate limit is not a failure: the call goes on as before")
    since = len(LOG.lines)
    call, wire = phone_call(LimitedLLM())
    call.on_stt_event(type("Final", (), {"kind": "final", "text": "Hello?", "language": "en-IN"})())
    back = await until(lambda: call.state == "listening" and call._turn_task is not None and call._turn_task.done())
    check("logged as an error, and the agent listens again", back and lines_with("ERROR while producing", since)
          and call.failure is None and not wire.closed, (call.state, call.failure))
    check("no CALLS FAILING line", not lines_with("CALLS FAILING", since))
    await end_call(call)


async def no_clip_yet() -> None:
    print("\nno call-back clip recorded for this voice yet: the goodbye, rather than silence")
    since = len(LOG.lines)
    exotel_app.call_back_at = lambda language, rate, voice: None
    try:
        call, wire = phone_call(RefusedLLM())
        call.on_stt_event(type("Final", (), {"kind": "final", "text": "Hi", "language": "en-IN"})())
        ended = await until(lambda: wire.closed)
        failing = lines_with("CALLS FAILING", since)
        check("the goodbye plays, the call ends, and the log says to record the clips", ended
              and checkpoints(wire)[-1:] == ["call-back"] and wire.played_s > 0.5
              and "goodbye (en; this voice has no call-back clip yet: run generate_goodbyes.py --missing)" in failing[0],
              (checkpoints(wire), failing))
        await end_call(call)
        exotel_app.goodbye_at = lambda language, rate, voice: None
        call, wire = phone_call(RefusedLLM())
        call.on_stt_event(type("Final", (), {"kind": "final", "text": "Hi", "language": "en-IN"})())
        check("no clip at all: the call ends at once", await until(lambda: wire.closed) and wire.played_s == 0)
        await end_call(call)
    finally:
        exotel_app.call_back_at, exotel_app.goodbye_at = stand_in_clip, goodbye_at


def clips_on_disk() -> None:
    print("\nthe call-back clips: where they are read from and what records them")
    from generate_goodbyes import plan
    from voice_agent.goodbye import call_back_path
    from voice_agent.style import CALL_BACK

    jobs = {path for path, _, _ in plan("sarvam/rahul", True)}
    check("generate_goodbyes.py records one per language, next to the goodbyes",
          all(call_back_path(code, "sarvam/rahul") in jobs for code in CALL_BACK)
          and call_back_path("te", "sarvam/rahul").name == "call_back_te.wav")


goodbye_at = exotel_app.goodbye_at


def stand_in_clip(language: str, rate: int, voice: str) -> bytes:
    """The call-back clip in the voice's set: the real ones are recorded by generate_goodbyes.py."""
    return tone(CALL_BACK_S, rate=rate)


async def main() -> None:
    kinds()
    stt.SarvamSTT = DeadSTT  # _transcribe_loop imports it from here
    exotel_app.call_back_at = stand_in_clip
    await stt_out_of_credit()
    await behind_a_long_greeting()
    await llm_key_refused()
    await tts_out_of_credit()
    await a_rate_limit_is_not_one()
    await no_clip_yet()
    clips_on_disk()


if __name__ == "__main__":
    asyncio.run(main())
    print(f"\n{'all checks passed' if not problems else f'{problems} FAILED'}")
    sys.exit(1 if problems else 0)
