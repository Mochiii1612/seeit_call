"""Simulated Exotel call against exotel_app.py. Run it before spending a real call.

    python test_exotel_loopback.py                                  # ws://127.0.0.1:8080
    python test_exotel_loopback.py wss://<tunnel-host>/exotel/stream

Plays Exotel's side of the Voicebot protocol: connected, start at 8 kHz, then caller audio
in 20 ms / 320-byte media frames at real-time pace — background noise, a spoken sentence,
more noise — and finally stop. It checks that what comes back is something Exotel would
accept and that the loopback really returns the caller's own audio.

Two scenarios, because nothing yet proves how Exotel treats marks:
  marks returned  - marks come back when playback would finish (what the docs describe)
  marks dropped   - marks never come back; the server must resume listening on its own
"""

import asyncio
import base64
import json
import sys
import time
import wave

import numpy as np
import websockets

from voice_agent import exotel
from voice_agent.config import load_exotel_settings
from voice_agent.goodbye import clip_path
from voice_agent.resample import resample_pcm

RATE = 8000
FRAME = 320  # 20 ms at 8 kHz, 16-bit
STREAM_SID = "sim-stream-0001"
CALL_SID = "sim-call-0001"

failures = 0


def auth_header() -> dict:
    """The endpoint requires credentials; Exotel sends them as Basic auth."""
    settings = load_exotel_settings()
    secret = settings.stream_secret or settings.api_token
    encoded = base64.b64encode(f"exotel:{secret}".encode()).decode()
    return {"Authorization": f"Basic {encoded}"}


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def caller_speech() -> bytes:
    """A real spoken sentence at phone quality: the cached English goodbye, 24k -> 8k."""
    with wave.open(str(clip_path("en")), "rb") as w:
        pcm = w.readframes(w.getnframes())
        rate = w.getframerate()
    speech = resample_pcm(pcm, rate, RATE)
    return speech[: len(speech) // FRAME * FRAME]


async def simulate(url: str, return_marks: bool, headers: dict | None = None) -> None:
    rng = np.random.default_rng(3)
    speech = caller_speech()
    noise = lambda: np.rint(rng.normal(0, 40, FRAME // 2)).astype("<i2").tobytes()

    segments: dict[str, bytearray] = {}
    current = bytearray()
    first_chunk_at: float | None = None
    arrival_spans: dict[str, tuple[float, float]] = {}
    bad_frames: list[str] = []
    phase = {"name": "waiting for prompt", "speak_at": None}

    async with websockets.connect(url, open_timeout=15, max_size=2**22,
                                  additional_headers=headers or {}) as ws:
        await ws.send(json.dumps({"event": "connected"}))
        await ws.send(json.dumps({
            "event": "start", "sequence_number": 1, "stream_sid": STREAM_SID,
            "start": {
                "stream_sid": STREAM_SID, "call_sid": CALL_SID, "account_sid": "trana1",
                "from": "09999999999", "to": "+919000000001", "custom_parameters": {},
                "media_format": {"encoding": "base64", "sample_rate": "8000", "bit_rate": "128kbps"},
            },
        }))

        pending_marks: list[asyncio.Task] = []

        async def return_mark(name: str, after: float) -> None:
            await asyncio.sleep(after)
            try:
                await ws.send(exotel.mark_message(STREAM_SID, name))
            except websockets.ConnectionClosed:
                pass  # the call ended before playback finished; Exotel would drop it too

        async def receive() -> None:
            nonlocal current, first_chunk_at
            async for raw in ws:
                msg = json.loads(raw)
                if msg.get("event") == "media":
                    if set(msg) != {"event", "stream_sid", "media"} or msg["stream_sid"] != STREAM_SID:
                        bad_frames.append(f"unexpected shape: {sorted(msg)} sid={msg.get('stream_sid')}")
                    pcm = base64.b64decode(msg["media"]["payload"])
                    if len(pcm) % 320 or not 3200 <= len(pcm) <= 100_000:
                        bad_frames.append(f"chunk of {len(pcm)} bytes")
                    if first_chunk_at is None:
                        first_chunk_at = time.monotonic()
                    current.extend(pcm)
                elif msg.get("event") == "mark":
                    name = msg["mark"]["name"]
                    segments[name] = current
                    arrival_spans[name] = (first_chunk_at or time.monotonic(), time.monotonic())
                    playback_ends = (first_chunk_at or time.monotonic()) + len(current) / 2 / RATE
                    current, first_chunk_at = bytearray(), None
                    wait = max(0.0, playback_ends - time.monotonic())
                    if return_marks:
                        # Separate task: the receive loop must keep reading while "playing".
                        pending_marks.append(asyncio.create_task(return_mark(name, wait)))
                    if name == "prompt":
                        # Start talking once the prompt has finished playing to the "caller",
                        # plus the server's own grace period if marks are not coming back.
                        phase["speak_at"] = time.monotonic() + (0.6 if return_marks else wait + 2.6)
                        phase["name"] = "prompt heard"

        async def send_audio() -> None:
            began = time.monotonic()
            frames_sent = 0
            speech_pos = None
            done_speaking_at = None
            while True:
                now = time.monotonic()
                if phase["speak_at"] and now >= phase["speak_at"] and speech_pos is None:
                    speech_pos = 0
                if speech_pos is not None and speech_pos < len(speech):
                    frame = speech[speech_pos : speech_pos + FRAME]
                    speech_pos += FRAME
                    if speech_pos >= len(speech):
                        done_speaking_at = now
                else:
                    frame = noise()
                await ws.send(json.dumps({
                    "event": "media", "sequence_number": frames_sent + 2, "stream_sid": STREAM_SID,
                    "media": {"chunk": frames_sent + 1, "timestamp": str(frames_sent * 20),
                              "payload": base64.b64encode(frame).decode()},
                }))
                frames_sent += 1
                if any(name.startswith("echo") for name in segments):
                    await asyncio.sleep(0.3)
                    break
                if done_speaking_at and now - done_speaking_at > 8:
                    break
                if now - began > 40:
                    break
                await asyncio.sleep(max(0.0, began + frames_sent * 0.02 - time.monotonic()))

            await ws.send(json.dumps({
                "event": "stop", "sequence_number": frames_sent + 2, "stream_sid": STREAM_SID,
                "stop": {"call_sid": CALL_SID, "account_sid": "trana1", "reason": "callended"},
            }))

        receiver = asyncio.create_task(receive())
        await send_audio()
        try:
            await asyncio.wait_for(receiver, timeout=5)
            closed_cleanly = True
        except asyncio.TimeoutError:
            receiver.cancel()
            closed_cleanly = False
        for task in pending_marks:
            task.cancel()

    prompt = segments.get("prompt", b"")
    check("prompt audio arrived before its mark", len(prompt) > 8000, len(prompt))
    if prompt:
        span = arrival_spans["prompt"][1] - arrival_spans["prompt"][0]
        duration = len(prompt) / 2 / RATE
        check(f"prompt ({duration:.1f} s) was paced, not dumped in one burst", span > duration * 0.6,
              f"{span:.2f} s span for {duration:.2f} s of audio")
    check("every outbound frame has Exotel's shape and chunk rules", not bad_frames, bad_frames[:3])

    echoes = {name: pcm for name, pcm in segments.items() if name.startswith("echo")}
    check("an echo came back", bool(echoes), sorted(segments))
    if echoes:
        name, echo = next(iter(echoes.items()))
        check(f"{name} is not the fallback (the sentence was detected as speech)", "fallback" not in name, name)
        probe = speech[1600:4800]  # 100-300 ms into the sentence
        check("the echo contains the caller's own samples, byte for byte", probe in bytes(echo))
        check(f"echo length ({len(echo) / 2 / RATE:.2f} s) covers the sentence ({len(speech) / 2 / RATE:.2f} s)",
              len(echo) >= len(speech), (len(echo), len(speech)))
    check("server closed the socket after stop", closed_cleanly)


async def main() -> None:
    url = sys.argv[1] if len(sys.argv) > 1 else "ws://127.0.0.1:8080/exotel/stream"
    headers = auth_header()
    print(f"target {url}")
    for label, return_marks in (("marks returned", True), ("marks dropped", False)):
        print(f"\n{label}")
        await simulate(url, return_marks, headers)
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    asyncio.run(main())
