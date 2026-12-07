"""A full simulated conversation against exotel_app.py --mode agent.

    python exotel_app.py --mode agent          # in another terminal
    python test_exotel_agent.py [url]          # English caller
    python test_exotel_agent.py --tamil [url]  # the Tamil call of 20 Sep, ending "call cut"
    python test_exotel_agent.py --silent [url] # a caller who never says anything
    python test_exotel_agent.py --facts [url]  # the two questions it used to answer with inventions

Speaks three turns as Exotel would, at 8 kHz in 20 ms frames: a question, a follow-up that
only makes sense if the first turn was remembered, and then "cut the call". It checks what
comes back on the wire — chunk shapes, that a reply actually arrives, and that the goodbye
is the cached clip byte for byte rather than something freshly synthesized.

Caller audio is synthesized once and cached under recordings/agent-test/.
"""

import asyncio
import base64
import json
import sys
import time
import wave
from pathlib import Path

import websockets

from voice_agent.config import load_exotel_settings, load_settings

RATE = 8000
FRAME = 320
CACHE = Path(__file__).parent / "recordings" / "agent-test"
# (caller's lines, their language, the goodbye that must play). The Tamil scenario replays
# the real call of 20 Sep, whose "call cut" was answered with the Telugu goodbye.
SCENARIOS = {
    "en": ([
        "I am calling from Hyderabad. Do you have any two bedroom flats?",
        "How much does it cost there?",
        "Okay, cut the call.",
    ], "en", "en"),
    "ta": ([
        "தமிழ்ல பேச முடியுமா?",
        "உனக்கு விஜய் பற்றி தெரியுமா?",
        "Okay call cut பண்றீங்களா?",
    ], "ta", "ta"),
    # The hallucinations from earlier calls, now answered from the fact store or not at all:
    # there is a stored fact for the distance and none about beaches (see test_facts.py).
    "facts": ([
        "Which beaches should I visit in Hyderabad?",
        "How far is Delhi from Jaipur by road?",
        "Okay, cut the call.",
    ], "en", "en"),
}
SCENARIO = "ta" if "--tamil" in sys.argv else "facts" if "--facts" in sys.argv else "en"
SILENT = "--silent" in sys.argv  # say nothing: the agent should speak up, then end the call
TURNS, CALLER_LANGUAGE, GOODBYE_LANGUAGE = SCENARIOS[SCENARIO]
MAX_REPLY_S = 9.0  # the phone path's reply limits aim for ~5 s; 20 s replies were the problem

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


async def caller_audio() -> list[bytes]:
    """The caller's lines, synthesized at the phone's own rate and cached."""
    CACHE.mkdir(parents=True, exist_ok=True)
    clips = []
    for n, text in enumerate(TURNS, 1):
        path = CACHE / (f"turn{n}.wav" if SCENARIO == "en" else f"{SCENARIO}_turn{n}.wav")
        if not path.exists():
            from voice_agent.tts_backend import make_tts

            async with make_tts(load_settings(), sample_rate=RATE) as tts:
                pcm = b"".join([c async for c in tts.synthesize(text, language=CALLER_LANGUAGE)])
            with wave.open(str(path), "wb") as w:
                w.setnchannels(1), w.setsampwidth(2), w.setframerate(RATE)
                w.writeframes(pcm)
        with wave.open(str(path), "rb") as w:
            clips.append(w.readframes(w.getnframes()))
    return clips


async def main() -> None:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    url = args[0] if args else "ws://127.0.0.1:8080/exotel/stream"
    clips = [] if SILENT else await caller_audio()
    settings = load_exotel_settings()
    secret = settings.stream_secret or settings.api_token
    headers = {"Authorization": "Basic " + base64.b64encode(f"agent:{secret}".encode()).decode()}

    segments: dict[str, bytearray] = {}
    order: list[str] = []
    current = bytearray()
    bad_chunks: list[str] = []
    played = asyncio.Queue()

    async with websockets.connect(url, open_timeout=15, max_size=2**22, additional_headers=headers) as ws:
        await ws.send(json.dumps({"event": "connected"}))
        await ws.send(json.dumps({
            "event": "start", "sequence_number": 1, "stream_sid": "agent-stream",
            "start": {"stream_sid": "agent-stream", "call_sid": "agent-call", "account_sid": "trana1",
                      "from": "09999999999", "to": "+919000000001", "custom_parameters": {},
                      "media_format": {"encoding": "base64", "sample_rate": "8000", "bit_rate": "128kbps"}},
        }))

        async def receive() -> None:
            nonlocal current
            first_at = None
            try:
                async for raw in ws:
                    msg = json.loads(raw)
                    if msg.get("event") == "media":
                        pcm = base64.b64decode(msg["media"]["payload"])
                        if len(pcm) % 320 or not 3200 <= len(pcm) <= 100_000:
                            bad_chunks.append(f"{len(pcm)} bytes")
                        first_at = first_at or time.monotonic()
                        current.extend(pcm)
                    elif msg.get("event") == "mark":
                        name = msg["mark"]["name"]
                        segments[name], order[:] = current, order + [name]
                        ends = (first_at or time.monotonic()) + len(current) / 2 / RATE
                        current, first_at = bytearray(), None
                        await asyncio.sleep(max(0.0, ends - time.monotonic()))
                        with_suppress = getattr(ws, "close_code", None)
                        if with_suppress is None:
                            await ws.send(json.dumps({"event": "mark", "stream_sid": "agent-stream",
                                                      "mark": {"name": name}}))
                        await played.put(name)
            except (websockets.ConnectionClosed, asyncio.CancelledError):
                await played.put(None)

        receiver = asyncio.create_task(receive())

        async def speak(pcm: bytes) -> None:
            for n in range(0, len(pcm) - FRAME, FRAME):
                await ws.send(json.dumps({
                    "event": "media", "sequence_number": 2, "stream_sid": "agent-stream",
                    "media": {"chunk": n, "timestamp": str(n // FRAME * 20),
                              "payload": base64.b64encode(pcm[n : n + FRAME]).decode()}}))
                await asyncio.sleep(0.02)
            for _ in range(60):  # 1.2 s of silence so Sarvam closes the turn
                await ws.send(json.dumps({
                    "event": "media", "sequence_number": 2, "stream_sid": "agent-stream",
                    "media": {"chunk": 0, "timestamp": "0",
                              "payload": base64.b64encode(bytes(FRAME)).decode()}}))
                await asyncio.sleep(0.02)

        async def wait_for(what: str, timeout: float) -> bool:
            try:
                while True:
                    name = await asyncio.wait_for(played.get(), timeout=timeout)
                    if name is None:
                        return False
                    print(f"    <- {name} played ({len(segments[name]) / 2 / RATE:.2f} s)")
                    if name.startswith(what):
                        return True
            except asyncio.TimeoutError:
                return False

        async def keep_silent(seconds: float) -> None:
            """What a caller's open line sounds like when nobody speaks."""
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                await ws.send(json.dumps({
                    "event": "media", "sequence_number": 2, "stream_sid": "agent-stream",
                    "media": {"chunk": 0, "timestamp": "0",
                              "payload": base64.b64encode(bytes(FRAME)).decode()}}))
                await asyncio.sleep(0.02)

        print("greeting")
        check("the agent greets first", await wait_for("prompt", 30))

        if SILENT:
            print("\ncaller says nothing at all")
            quiet = asyncio.create_task(keep_silent(90))
            check("the agent asks whether the caller is there", await wait_for("nudge-1", 25))
            check("it asks once more", await wait_for("nudge-2", 25))
            check("then it says goodbye instead of leaving dead air", await wait_for("goodbye", 25))
            quiet.cancel()

        for n, (clip, text) in enumerate(zip(clips, TURNS), 1):
            print(f"\ncaller turn {n}: {text!r}")
            await speak(clip)
            if n < len(TURNS):
                check(f"turn {n}: a spoken reply came back", await wait_for("reply", 45))
            else:
                check("hang-up: the goodbye clip played", await wait_for("goodbye", 30))

        # After the goodbye the server should close the stream itself.
        try:
            await asyncio.wait_for(receiver, timeout=10)
            closed = True
        except asyncio.TimeoutError:
            receiver.cancel()
            closed = False

    print("\nwhat came back on the wire")
    check("every outbound chunk obeys Exotel's rules", not bad_chunks, bad_chunks[:3])
    replies = [name for name in segments if name.startswith("reply")]
    if not SILENT:
        check("two replies were spoken", len(replies) == 2, sorted(segments))
    for name in replies:
        seconds = len(segments[name]) / 2 / RATE
        check(f"{name} is real audio, not silence",
              len(segments[name]) > RATE and max(segments[name]) > 0, len(segments[name]))
        check(f"{name} is short: {seconds:.1f} s (limit {MAX_REPLY_S:.0f} s)", seconds <= MAX_REPLY_S, seconds)

    from voice_agent.config import configured_tts_backend
    from voice_agent.goodbye import load_goodbye, voice_dir
    from voice_agent.resample import resample_pcm

    # Both clips must come from the voice TTS_BACKEND selects (the server's .env is pushed
    # from this machine's), so a call never changes voice between greeting, replies and goodbye.
    voice = configured_tts_backend()
    with wave.open(str(voice_dir(voice) / "phone_greeting.wav"), "rb") as w:
        greeting_clip = resample_pcm(w.readframes(w.getnframes()), w.getframerate(), RATE)
    greeting = bytes(segments.get("prompt", b""))
    check(f"the greeting is the cached {voice} clip, byte for byte",
          greeting.startswith(greeting_clip), (len(greeting), len(greeting_clip)))
    cached = resample_pcm(load_goodbye("en" if SILENT else GOODBYE_LANGUAGE, 24000), 24000, RATE)
    goodbye = bytes(segments.get("goodbye", b""))
    check(f"the goodbye is the cached {voice} {'en' if SILENT else GOODBYE_LANGUAGE} clip, byte for byte (no live TTS in the exit path)",
          goodbye.startswith(cached), (len(goodbye), len(cached)))
    check("the server closed the stream after the goodbye", closed)

    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    asyncio.run(main())
