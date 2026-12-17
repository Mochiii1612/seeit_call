"""A fake Vobiz: one whole call against exotel_app.py, no Vobiz account needed.

    python exotel_app.py --mode loopback        # in another terminal (or --mode agent)
    python test_vobiz_call.py                   # http://127.0.0.1:8080, the cached English goodbye
    python test_vobiz_call.py --wav some.wav [base-url]

Does what Vobiz does, in order:
  1. POSTs the answer webhook, form-encoded (CallUUID, From, To, Direction, CallStatus), to
     /vobiz/answer/<VOBIZ_STREAM_SECRET>, and checks the XML: one bidirectional, keepCallAlive
     <Stream> asking for 8 kHz mu-law, its text the wss URL.
  2. Opens that URL (scheme and host swapped for the base URL's, so it works on localhost)
     and sends start, then the WAV as 160-byte mu-law media frames every 20 ms, with quiet
     noise before and after so the line is never silent.
  3. Plays what comes back at real time like a phone would: queued playAudio drains at 8,000
     samples a second, and each checkpoint is answered with playedStream when the audio
     queued before it has finished. clearAudio empties the queue, voids pending checkpoints
     and is answered with clearedAudio.

Two runs: checkpoints answered and the call ended by closing the socket (what Vobiz's
stream pages describe); then checkpoints never answered and the call ended by a stop event
(which another Vobiz page lists), so the server's fallback timer and both endings are used.
In loopback mode the echo must contain the caller's own samples. What came back is written
to recordings/vobiz-sim/ for listening.

DIALLED is a made-up number: with routing off (the laptop's default) EMPLOYEE answers it. With
ROUTING=db (the server) a number Postgres does not know is closed (17 Dec 2026): the caller hears
only the closed line, so the call ends before the WAV has been answered.
"""

import asyncio
import base64
import json
import sys
import time
import uuid
import wave
import xml.etree.ElementTree as ET
from pathlib import Path
from urllib.parse import urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen

import numpy as np
import websockets

from voice_agent.config import load_vobiz_settings
from voice_agent.goodbye import clip_path
from voice_agent.mulaw import pcm16_to_ulaw, ulaw_to_pcm16
from voice_agent.resample import resample_pcm

RATE = 8000
FRAME_ULAW = 160  # 20 ms
FRAME_PCM = 320
OUT_DIR = Path(__file__).parent / "recordings" / "vobiz-sim"
CALLER, DIALLED = "919000000001", "918000000002"

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def load_wav(path: Path) -> bytes:
    """Any 16-bit WAV as 8 kHz mono PCM, cut to whole 20 ms frames."""
    with wave.open(str(path), "rb") as w:
        if w.getsampwidth() != 2:
            raise SystemExit(f"{path}: only 16-bit WAV is supported")
        rate, channels = w.getframerate(), w.getnchannels()
        x = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")
    if channels > 1:
        x = x.reshape(-1, channels).mean(axis=1).round().astype("<i2")
    pcm = resample_pcm(x.tobytes(), rate, RATE)
    return pcm[: len(pcm) // FRAME_PCM * FRAME_PCM]


def answer(base: str, secret: str, call_uuid: str) -> str:
    """Vobiz's answer request. Returns the stream URL from the XML."""
    form = urlencode({"CallUUID": call_uuid, "From": CALLER, "To": DIALLED, "Direction": "inbound",
                      "CallStatus": "ringing"}).encode()
    request = Request(f"{base}/vobiz/answer/{secret}", data=form, method="POST",
                      headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urlopen(request, timeout=10) as response:
        body = response.read().decode()
    root = ET.fromstring(body)
    stream = root.find("Stream")
    check("answer XML has one <Stream>", root.tag == "Response" and stream is not None)
    check('<Stream bidirectional="true" keepCallAlive="true" contentType="audio/x-mulaw;rate=8000">',
          stream is not None and stream.get("bidirectional") == "true" and stream.get("keepCallAlive") == "true"
          and stream.get("contentType") == "audio/x-mulaw;rate=8000", stream.attrib if stream is not None else None)
    url = (stream.text or "").strip() if stream is not None else ""
    check("its text is a wss:// URL naming the call", url.startswith("wss://") and f"call={call_uuid}" in url)
    return url


def local(stream_url: str, base: str) -> str:
    """The XML's URL with the scheme and host of where we are testing (ws:// for http://)."""
    target, given = urlsplit(base), urlsplit(stream_url)
    scheme = "wss" if target.scheme == "https" else "ws"
    return urlunsplit((scheme, target.netloc, given.path, given.query, ""))


async def simulate(base: str, secret: str, speech: bytes, answer_checkpoints: bool, end_with_stop: bool) -> None:
    rng = np.random.default_rng(7)
    noise = lambda: np.rint(rng.normal(0, 40, FRAME_PCM // 2)).astype("<i2").tobytes()
    call_uuid = f"sim-{uuid.uuid4()}"
    stream_id = f"stream-{uuid.uuid4()}"

    url = answer(base, secret, call_uuid)
    if not url:
        return
    playback: dict[str, bytearray] = {}  # checkpoint name -> the audio queued before it
    current = bytearray()
    bad: list[str] = []
    state = {"drains_at": 0.0, "speak_at": None, "cleared": 0}
    pending: list[asyncio.Task] = []

    async with websockets.connect(local(url, base), open_timeout=15, max_size=2**22) as ws:
        await ws.send(json.dumps({
            "sequenceNumber": 0, "event": "start",
            "start": {"callId": call_uuid, "streamId": stream_id, "accountId": "500025", "tracks": ["inbound"],
                      "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": 8000}},
            "extra_headers": "{}",
        }))

        async def played(name: str, at: float) -> None:
            await asyncio.sleep(max(0.0, at - time.monotonic()))
            try:
                await ws.send(json.dumps({"event": "playedStream", "name": name}))
            except websockets.ConnectionClosed:
                pass

        async def receive() -> None:
            nonlocal current
            async for raw in ws:
                msg = json.loads(raw)
                kind = msg.get("event")
                now = time.monotonic()
                if kind == "playAudio":
                    media = msg.get("media") or {}
                    if (msg.get("streamId") != stream_id or media.get("contentType") != "audio/x-mulaw"
                            or media.get("sampleRate") != 8000):
                        bad.append(f"playAudio shape: streamId ok={msg.get('streamId') == stream_id} "
                                   f"contentType={media.get('contentType')!r} sampleRate={media.get('sampleRate')!r}")
                    ulaw = base64.b64decode(media.get("payload", ""))
                    current.extend(ulaw_to_pcm16(ulaw))
                    # A phone plays the queue at real time: this chunk ends after the ones before it.
                    state["drains_at"] = max(now, state["drains_at"]) + len(ulaw) / RATE
                elif kind == "checkpoint":
                    name = msg.get("name")
                    if msg.get("streamId") != stream_id or not name:
                        bad.append(f"checkpoint shape: {sorted(msg)}")
                    playback[name], current = current, bytearray()
                    if answer_checkpoints:
                        pending.append(asyncio.create_task(played(name, state["drains_at"])))
                    if name == "prompt":
                        # Speak once the prompt has played (plus the server's grace if unanswered).
                        state["speak_at"] = state["drains_at"] + (0.4 if answer_checkpoints else 2.4)
                elif kind == "clearAudio":
                    state["cleared"] += 1
                    current, state["drains_at"] = bytearray(), now
                    for task in pending:
                        task.cancel()  # Vobiz voids checkpoints that were cleared
                    await ws.send(json.dumps({"sequenceNumber": 0, "event": "clearedAudio", "streamId": stream_id}))
                elif kind == "stop":
                    return
                else:
                    bad.append(f"unexpected message {kind!r}")

        async def send_audio() -> None:
            began = time.monotonic()
            sent, position, finished_at = 0, None, None
            while True:
                now = time.monotonic()
                if state["speak_at"] and now >= state["speak_at"] and position is None:
                    position = 0
                if position is not None and position < len(speech):
                    frame = speech[position: position + FRAME_PCM]
                    position += FRAME_PCM
                    if position >= len(speech):
                        finished_at = now
                else:
                    frame = noise()
                ulaw = pcm16_to_ulaw(frame)
                await ws.send(json.dumps({
                    "sequenceNumber": sent + 1, "streamId": stream_id, "event": "media",
                    "media": {"track": "inbound", "timestamp": str(1_700_000_000_000 + sent * 20),
                              "chunk": sent + 1, "payload": base64.b64encode(ulaw).decode()},
                    "extra_headers": "{}",
                }))
                sent += 1
                if any(n != "prompt" for n in playback) and now >= state["drains_at"]:
                    break  # a reply came back and has finished playing
                if finished_at and now - finished_at > 12:
                    break
                if now - began > 45:
                    break
                await asyncio.sleep(max(0.0, began + sent * 0.02 - time.monotonic()))

        receiver = asyncio.create_task(receive())
        await send_audio()
        if end_with_stop:
            await ws.send(json.dumps({"event": "stop", "streamId": stream_id}))
            try:
                await asyncio.wait_for(receiver, timeout=5)
                closed = True
            except asyncio.TimeoutError:
                closed = False
            check("server ended the call after the stop event", closed)
        else:
            await ws.close()  # the caller hung up: Vobiz just closes the socket
        receiver.cancel()
        for task in pending:
            task.cancel()

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for name, pcm in playback.items():
        with wave.open(str(OUT_DIR / f"{name}.wav"), "wb") as w:
            w.setnchannels(1), w.setsampwidth(2), w.setframerate(RATE)
            w.writeframes(bytes(pcm))

    check("every playAudio and checkpoint has Vobiz's shape", not bad, bad[:3])
    prompt = playback.get("prompt", b"")
    check("the prompt arrived, then its checkpoint", len(prompt) > RATE, len(prompt))
    replies = {name: pcm for name, pcm in playback.items() if name != "prompt"}
    check("a reply came back after the caller spoke", bool(replies), sorted(playback))
    echoes = {n: p for n, p in replies.items() if n.startswith("echo")}
    if echoes:  # loopback mode
        name, echo = next(iter(echoes.items()))
        check(f"{name} is not the fallback (the sentence was heard as speech)", "fallback" not in name, name)
        # Through mu-law both ways: decode(encode(decode(u))) == decode(u), so the caller's
        # samples as the server heard them come back exactly.
        heard = ulaw_to_pcm16(pcm16_to_ulaw(speech))
        check("the echo holds the caller's own samples, sample for sample", heard[1600:4800] in bytes(echo))
    print(f"  --   wrote {len(playback)} playback(s) to {OUT_DIR.relative_to(Path(__file__).parent)}/")


async def main() -> None:
    args = sys.argv[1:]
    wav = clip_path("en")
    if "--wav" in args:
        i = args.index("--wav")
        wav = Path(args[i + 1])
        del args[i:i + 2]
    base = (args[0] if args else "http://127.0.0.1:8080").rstrip("/")
    secret = load_vobiz_settings().stream_secret
    if not secret:
        raise SystemExit("VOBIZ_STREAM_SECRET is not set in .env; the server refuses Vobiz without it")
    speech = load_wav(wav)
    print(f"target {base}, caller audio {wav.name} ({len(speech) / 2 / RATE:.1f} s)")
    for label, answered, stop in (("checkpoints answered, caller hangs up (socket closed)", True, False),
                                  ("checkpoints never answered, call ended by a stop event", False, True)):
        print(f"\n{label}")
        await simulate(base, secret, speech, answered, stop)
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    asyncio.run(main())
