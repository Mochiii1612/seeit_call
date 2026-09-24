"""Measures delivery jitter on the path into the AgentStream endpoint, without Exotel.

    python probe_jitter.py --seconds 60                                   # loopback, no tunnel
    python probe_jitter.py --seconds 60 --url wss://<host>/exotel/stream  # through the tunnel

A real call showed inbound audio arriving in bursts, with gaps up to 890 ms. Three things
could cause that: Exotel's delivery, the Cloudflare tunnel, or this machine. This sends
the same shape of traffic Exotel sends — 320-byte frames every 20 ms — so whatever it
measures is the path, not the phone network.

It reports two numbers that have to be read together:
  send jitter     how late this process was in sending each frame. If this is large, the
                  measurement is about Python, not the network, and means nothing.
  arrival gaps    printed by the server in its call summary.

Run it against 127.0.0.1 and then through the tunnel; the difference is the tunnel's cost.
"""

import argparse
import asyncio
import base64
import json
import time

import numpy as np
import websockets

from voice_agent.config import load_exotel_settings

RATE = 8000
FRAME_MS = 20
FRAME = RATE * 2 * FRAME_MS // 1000
STREAM_SID = "probe-stream"
CALL_SID = "probe-call"


async def probe(url: str, seconds: float) -> None:
    settings = load_exotel_settings()
    secret = settings.stream_secret or settings.api_token
    headers = {"Authorization": "Basic " + base64.b64encode(f"probe:{secret}".encode()).decode()}

    silence = bytes(FRAME)
    lateness: list[float] = []
    frames = int(seconds * 1000 / FRAME_MS)

    async with websockets.connect(url, open_timeout=15, additional_headers=headers) as ws:
        await ws.send(json.dumps({"event": "connected"}))
        await ws.send(json.dumps({
            "event": "start", "sequence_number": 1, "stream_sid": STREAM_SID,
            "start": {"stream_sid": STREAM_SID, "call_sid": CALL_SID, "account_sid": "trana1",
                      "from": "probe", "to": "probe", "custom_parameters": {},
                      "media_format": {"encoding": "base64", "sample_rate": str(RATE), "bit_rate": "128kbps"}},
        }))

        # Drain whatever the server plays back; never let the receive buffer stall the send loop.
        async def drain() -> None:
            try:
                async for _ in ws:
                    pass
            except websockets.ConnectionClosed:
                pass

        drainer = asyncio.create_task(drain())
        began = time.monotonic()
        for n in range(frames):
            due = began + n * FRAME_MS / 1000
            delay = due - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
            lateness.append((time.monotonic() - due) * 1000)
            await ws.send(json.dumps({
                "event": "media", "sequence_number": n + 2, "stream_sid": STREAM_SID,
                "media": {"chunk": n + 1, "timestamp": str(n * FRAME_MS),
                          "payload": base64.b64encode(silence).decode()},
            }))

        await ws.send(json.dumps({
            "event": "stop", "sequence_number": frames + 2, "stream_sid": STREAM_SID,
            "stop": {"call_sid": CALL_SID, "account_sid": "trana1", "reason": "probe finished"},
        }))
        drainer.cancel()

    late = np.array(lateness)
    print(f"sent {frames} frames of {FRAME} bytes over {seconds:.0f} s to {url}")
    print(f"  send jitter (this process): p50 {np.percentile(late, 50):.1f} / "
          f"p99 {np.percentile(late, 99):.1f} / max {late.max():.1f} ms late")
    print("  arrival gaps: see the server's call summary for this probe")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", default="ws://127.0.0.1:8080/exotel/stream")
    parser.add_argument("--seconds", type=float, default=60)
    args = parser.parse_args()
    asyncio.run(probe(args.url, args.seconds))


if __name__ == "__main__":
    main()
