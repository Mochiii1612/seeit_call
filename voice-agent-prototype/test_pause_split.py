"""Does a mid-sentence pause split one utterance into two? Measured over the AgentStream path.

    python exotel_app.py --mode transcribe            # in another terminal
    python test_pause_split.py --pause-ms 850

The same question we settled locally when choosing silence_duration_ms=700, asked again
with the audio going through the websocket endpoint at the phone's 8 kHz. A split is not
cosmetic: the second half of the sentence arrives as a separate transcript, and the agent
answers the first half without it.

The sentence is synthesized once per half and cached under recordings/pause-test/, then
streamed as 20 ms frames with a silence of the chosen length in the middle.
"""

import argparse
import asyncio
import base64
import json
import sys
import time
import wave
from pathlib import Path

import websockets

from voice_agent.config import load_exotel_settings, load_settings
from voice_agent.resample import resample_pcm

RATE = 8000
FRAME = 320
CACHE = Path(__file__).parent / "recordings" / "pause-test"
HALVES = ("I wanted to ask whether the two bedroom flat", "is still available for tomorrow evening")


async def halves_at_8k() -> list[bytes]:
    """Both halves of the sentence, synthesized once and cached."""
    CACHE.mkdir(parents=True, exist_ok=True)
    out = []
    for n, text in enumerate(HALVES, 1):
        path = CACHE / f"half{n}.wav"
        if not path.exists():
            from voice_agent.tts import DEFAULT_VOICE_ID, CartesiaTTS

            settings = load_settings()
            async with CartesiaTTS(settings.cartesia_api_key, DEFAULT_VOICE_ID, sample_rate=24000) as tts:
                pcm = b"".join([c async for c in tts.synthesize(text, language="en")])
            with wave.open(str(path), "wb") as w:
                w.setnchannels(1), w.setsampwidth(2), w.setframerate(24000)
                w.writeframes(pcm)
        with wave.open(str(path), "rb") as w:
            pcm, rate = w.readframes(w.getnframes()), w.getframerate()
        out.append(resample_pcm(pcm, rate, RATE))
    return out


async def run(url: str, pause_ms: int, lead_s: float) -> int:
    first, second = await halves_at_8k()
    quiet = bytes(int(RATE * 2 * pause_ms / 1000))
    timeline = bytes(int(RATE * 2 * lead_s)) + first + quiet + second + bytes(RATE * 2 * 3)
    timeline = timeline[: len(timeline) // FRAME * FRAME]

    settings = load_exotel_settings()
    secret = settings.stream_secret or settings.api_token
    headers = {"Authorization": "Basic " + base64.b64encode(f"pause:{secret}".encode()).decode()}

    print(f"sentence: {HALVES[0]!r} ... {pause_ms} ms pause ... {HALVES[1]!r}")
    print(f"  first half {len(first) / 2 / RATE:.2f} s, second half {len(second) / 2 / RATE:.2f} s")

    async with websockets.connect(url, open_timeout=15, additional_headers=headers) as ws:
        await ws.send(json.dumps({"event": "connected"}))
        await ws.send(json.dumps({
            "event": "start", "sequence_number": 1, "stream_sid": "pause-stream",
            "start": {"stream_sid": "pause-stream", "call_sid": "pause-call", "account_sid": "trana1",
                      "from": "pause", "to": "pause", "custom_parameters": {},
                      "media_format": {"encoding": "base64", "sample_rate": str(RATE), "bit_rate": "128kbps"}},
        }))

        # Behave like Exotel: play back what the server sends, confirm it with a mark when
        # playback would finish, and only then start talking. The server ignores the line
        # while its own prompt is playing, so speaking earlier would be heard as silence.
        prompt_done = asyncio.Event()

        async def drain() -> None:
            played = 0
            first_chunk_at = None
            try:
                async for raw in ws:
                    msg = json.loads(raw)
                    if msg.get("event") == "media":
                        played += len(base64.b64decode(msg["media"]["payload"]))
                        first_chunk_at = first_chunk_at or time.monotonic()
                    elif msg.get("event") == "mark":
                        ends = (first_chunk_at or time.monotonic()) + played / 2 / RATE
                        await asyncio.sleep(max(0.0, ends - time.monotonic()))
                        await ws.send(json.dumps({"event": "mark", "stream_sid": "pause-stream",
                                                  "mark": {"name": msg["mark"]["name"]}}))
                        prompt_done.set()
            except (websockets.ConnectionClosed, asyncio.CancelledError):
                pass

        drainer = asyncio.create_task(drain())

        async def send_frames(pcm: bytes, began: float, offset: int) -> int:
            for n in range(len(pcm) // FRAME):
                due = began + (offset + n) * 0.02
                if (delay := due - time.monotonic()) > 0:
                    await asyncio.sleep(delay)
                await ws.send(json.dumps({
                    "event": "media", "sequence_number": offset + n + 2, "stream_sid": "pause-stream",
                    "media": {"chunk": offset + n + 1, "timestamp": str((offset + n) * 20),
                              "payload": base64.b64encode(pcm[n * FRAME : (n + 1) * FRAME]).decode()},
                }))
            return offset + len(pcm) // FRAME

        began = time.monotonic()
        sent = 0
        while not prompt_done.is_set():  # hold the line open with silence until the prompt ends
            sent = await send_frames(bytes(FRAME * 10), began, sent)
        print(f"  prompt finished at {time.monotonic() - began:.1f} s; speaking now")
        await send_frames(timeline, began, sent)
        await asyncio.sleep(2.0)  # let the last transcript land
        await ws.send(json.dumps({
            "event": "stop", "sequence_number": 0, "stream_sid": "pause-stream",
            "stop": {"call_sid": "pause-call", "account_sid": "trana1", "reason": "test finished"},
        }))
        drainer.cancel()

    print("\nThe server logs what Sarvam heard. One FINAL means the pause held; two means it split.")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="ws://127.0.0.1:8080/exotel/stream")
    parser.add_argument("--pause-ms", type=int, default=850)
    parser.add_argument("--lead-s", type=float, default=1.0, help="silence before speaking")
    args = parser.parse_args()
    sys.exit(asyncio.run(run(args.url, args.pause_ms, args.lead_s)))


if __name__ == "__main__":
    main()
