"""Standalone check for the Vobiz adapter and the telephony interface. No network needed.

    python test_vobiz.py

  1. voice_agent/vobiz.py: the answer webhook's fields and XML, the secret check, and every
     message shape, against the field names in Vobiz's docs.
  2. voice_agent/telephony.py: each inbound event, for Vobiz and for Exotel, and that the
     Exotel side still sends exactly the messages exotel.py always built.
  3. exotel_app.LoopbackCall driven by a fake socket, as Vobiz and as Exotel: the prompt
     goes out as playAudio + checkpoint (or media + mark), playedStream resumes listening, a
     stop event or a closed socket ends the call, and the dialled number reaches the record.
  4. The app itself, in process: the answer webhook refuses a wrong secret and answers the
     right one with XML whose stream URL then carries a call.
  Each part also runs at 16 kHz L16 (VOBIZ_AUDIO=l16_16k): the XML, the start event, audio
  passed through both ways, the byte-order check, and the clips converted to 16 kHz.

Keys here are dummies set before anything reads .env; nothing is fetched or synthesized.
"""

import asyncio
import base64
import json
import os
import sys
import tempfile
import time
import wave
import xml.etree.ElementTree as ET
from pathlib import Path

TMP = Path(tempfile.mkdtemp(prefix="test_vobiz_"))
SECRET = "vobiz-test-secret-0123456789"
# Set before the app is imported: load_dotenv() never overrides what is already set.
os.environ.update({
    "SARVAM_API_KEY": "sarvam-test", "GROQ_API_KEY": "groq-test", "CARTESIA_API_KEY": "cartesia-test",
    "TTS_BACKEND": "cartesia", "EXOTEL_ACCOUNT_SID": "sid-test", "EXOTEL_API_KEY": "key-test",
    "EXOTEL_API_TOKEN": "token-test", "EXOTEL_STREAM_SECRET": "exotel-test-secret",
    "VOBIZ_STREAM_SECRET": SECRET, "OPS_DB": str(TMP / "calls.db"),
    "VOBIZ_AUDIO": "",  # mulaw_8k unless a check sets it, whatever .env says
})

import numpy as np  # noqa: E402

import exotel_app
from voice_agent import skip_list  # noqa: E402
from voice_agent import exotel, telephony, vobiz  # noqa: E402
from voice_agent.config import load_settings  # noqa: E402
from voice_agent.employee import default_employee  # noqa: E402
from voice_agent.mulaw import pcm16_to_ulaw, ulaw_to_pcm16  # noqa: E402
from voice_agent.ops import bus  # noqa: E402

exotel_app.RECORDINGS_ROOT = TMP / "recordings"
failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def raises(fn, exc=ValueError) -> bool:
    try:
        fn()
    except exc:
        return True
    return False


def tone(ms: int, rate: int = 8000) -> bytes:
    t = np.arange(rate * ms // 1000) / rate
    return np.rint(8000 * np.sin(2 * np.pi * 440 * t)).astype("<i2").tobytes()


def b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


# Shapes as Vobiz's stream-events / initiate pages show them.
def v_start(call_id="CALL-1", stream_id="STREAM-1", encoding="audio/x-mulaw", rate=8000) -> dict:
    return {"sequenceNumber": 0, "event": "start",
            "start": {"callId": call_id, "streamId": stream_id, "accountId": "500025", "tracks": ["inbound"],
                      "mediaFormat": {"encoding": encoding, "sampleRate": rate}},
            "extra_headers": "{}"}


def v_media(ulaw: bytes, chunk: int = 1, stamp: int = 1000) -> dict:
    return {"sequenceNumber": chunk, "streamId": "STREAM-1", "event": "media",
            "media": {"track": "inbound", "timestamp": str(stamp), "chunk": chunk, "payload": b64(ulaw)},
            "extra_headers": "{}"}


# ---------------------------------------------------------------------- 1. protocol


def protocol() -> None:
    print("answer webhook")
    call = vobiz.parse_call_request({"CallUUID": "abc123", "From": "14155551234", "To": "14155556789",
                                     "Direction": "inbound", "CallStatus": "ringing"})
    check("CallUUID, From, To, Direction read from the form",
          (call.call_uuid, call.from_number, call.to_number, call.direction)
          == ("abc123", "14155551234", "14155556789", "inbound"))
    check("a form without CallUUID is refused", raises(lambda: vobiz.parse_call_request({"From": "1"})))

    url = vobiz.stream_url("example.test", "/vobiz/stream", SECRET, "a&b c")
    check("stream URL: wss, secret as the last path segment, call id escaped",
          url == f"wss://example.test/vobiz/stream/{SECRET}?call=a%26b%20c", url)
    root = ET.fromstring(vobiz.answer_xml(url))
    stream = root.find("Stream")
    check("XML is <Response> with one <Stream>", root.tag == "Response" and stream is not None and len(root) == 1)
    check('bidirectional="true" keepCallAlive="true" contentType="audio/x-mulaw;rate=8000"',
          stream.attrib == {"bidirectional": "true", "keepCallAlive": "true",
                            "contentType": "audio/x-mulaw;rate=8000"}, stream.attrib)
    check("the wss URL is the element's text, & escaped in the XML and intact once parsed",
          stream.text == url and "&amp;" not in url)

    print("secret")
    check("right secret matches", vobiz.secret_matches(SECRET, SECRET))
    check("wrong, empty, longer or shorter secrets do not",
          not any(vobiz.secret_matches(t, SECRET) for t in ("nope", "", SECRET + "x", SECRET[:-1])))
    check("an unset secret matches nothing, not even an empty token", not vobiz.secret_matches("", ""))

    print("pending calls")
    pending = vobiz.PendingCalls(keep_s=60)
    pending.add(call)
    check("claimed by the first id that has details", pending.claim("", "nope", "abc123") is call)
    check("claimed only once", pending.claim("abc123") is None and len(pending) == 0)
    stale = vobiz.PendingCalls(keep_s=0.0)
    stale.add(call)
    check("details older than keep_s are dropped", stale.claim("abc123") is None)

    print("start and media")
    s = vobiz.parse_start(v_start())
    check("start: callId, streamId, accountId, encoding and rate from inside 'start'",
          (s.call_id, s.stream_id, s.account_id, s.encoding, s.sample_rate)
          == ("CALL-1", "STREAM-1", "500025", "audio/x-mulaw", 8000))
    check("start without streamId is refused",
          raises(lambda: vobiz.parse_start({"event": "start", "start": {"callId": "x"}})))
    check("mu-law at a rate other than 8000 is refused",
          raises(lambda: vobiz.parse_start(v_start(rate=16000))))
    check("an encoding we cannot read is refused",
          raises(lambda: vobiz.parse_start(v_start(encoding="audio/x-opus", rate=16000))))
    check("L16 at 24 kHz is refused (Vobiz streams it outbound only)",
          raises(lambda: vobiz.parse_start(v_start(encoding="audio/x-l16", rate=24000)), vobiz.VobizProtocolError))
    check("start: mu-law is read as mulaw_8k", s.format is vobiz.MULAW_8K)
    ulaw = pcm16_to_ulaw(tone(20))
    pcm = vobiz.decode_media(v_media(ulaw))
    check("media: 160 mu-law bytes -> 320 bytes of 16-bit PCM", len(ulaw) == 160 and len(pcm) == 320)
    check("media decodes to the same samples as the codec", pcm == ulaw_to_pcm16(ulaw))
    check("media without a payload is refused", raises(lambda: vobiz.decode_media({"event": "media", "media": {}})))
    check("media with a broken payload is refused",
          raises(lambda: vobiz.decode_media({"event": "media", "media": {"payload": "**"}})))

    print("16 kHz L16 (VOBIZ_AUDIO=l16_16k)")
    check("VOBIZ_AUDIO's choices: mulaw_8k and l16_16k", sorted(vobiz.FORMATS) == ["l16_16k", "mulaw_8k"])
    stream16 = ET.fromstring(vobiz.answer_xml(url, vobiz.L16_16K)).find("Stream")
    check('XML asks for contentType="audio/x-l16;rate=16000", still bidirectional and kept alive',
          stream16.attrib == {"bidirectional": "true", "keepCallAlive": "true",
                              "contentType": "audio/x-l16;rate=16000"} and stream16.text == url, stream16.attrib)
    s16 = vobiz.parse_start(v_start(encoding="audio/x-l16", rate=16000), vobiz.L16_16K)
    check("start as in Vobiz's docs ({encoding: audio/x-l16, sampleRate: 16000}) -> l16_16k",
          s16.format is vobiz.L16_16K and s16.sample_rate == 16000, s16)
    check("the start event decides, not what we asked: mu-law read as mu-law when L16 was asked for",
          vobiz.parse_start(v_start(), vobiz.L16_16K).format is vobiz.MULAW_8K)
    check("and L16 16 kHz read as L16 when mu-law was asked for",
          vobiz.parse_start(v_start(encoding="audio/x-l16", rate=16000)).format is vobiz.L16_16K)
    check("L16 at 8 kHz is read too (Vobiz's own default), as l16_8k",
          vobiz.parse_start(v_start(encoding="audio/x-l16", rate=8000)).format is vobiz.L16_8K)
    check("a start without mediaFormat is what we asked for",
          vobiz.parse_start({"event": "start", "start": {"streamId": "S"}}, vobiz.L16_16K).format is vobiz.L16_16K)
    check("a sampleRate given as a string is read", vobiz.parse_start(
        v_start(encoding="audio/x-l16", rate="16000")).format is vobiz.L16_16K)
    pcm16 = tone(20, 16000)
    check("media: 640 L16 bytes (20 ms at 16 kHz) pass through untouched",
          vobiz.decode_media(v_media(pcm16), vobiz.L16_16K) == pcm16 and len(pcm16) == 640)
    check("a stray odd byte is dropped, not shifting every sample after it",
          vobiz.decode_media(v_media(pcm16 + b"\x01"), vobiz.L16_16K) == pcm16)
    play16 = json.loads(vobiz.play_audio_message("STREAM-1", tone(40, 16000), vobiz.L16_16K))
    check("playAudio: contentType audio/x-l16, sampleRate 16000, the PCM as it is",
          (play16["media"]["contentType"], play16["media"]["sampleRate"]) == ("audio/x-l16", 16000)
          and base64.b64decode(play16["media"]["payload"]) == tone(40, 16000), play16["media"]["contentType"])

    print("byte-order check")
    quiet = (np.random.default_rng(1).normal(0, 40, 16000 * 3)).astype("<i2").tobytes()  # a quiet line
    speech = tone(3000, 16000)
    for label, audio in (("a quiet line", quiet), ("speech", speech)):
        check_order = vobiz.ByteOrderCheck(16000)
        said = [w for i in range(0, len(audio), 640) if (w := check_order.feed(audio[i:i + 640]))]
        check(f"{label}, little-endian: no warning", said == [], said)
        swapped = np.frombuffer(audio, "<i2").byteswap().tobytes()
        check_order = vobiz.ByteOrderCheck(16000)
        said = [w for i in range(0, len(swapped), 640) if (w := check_order.feed(swapped[i:i + 640]))]
        check(f"{label}, byte-swapped: one warning, naming the fix",
              len(said) == 1 and "big-endian" in said[0] and "VOBIZ_AUDIO=mulaw_8k" in said[0], said)

    print("messages we send")
    play = json.loads(vobiz.play_audio_message("STREAM-1", tone(40)))
    check("playAudio: event, streamId, media.contentType audio/x-mulaw, sampleRate 8000",
          (play["event"], play["streamId"], play["media"]["contentType"], play["media"]["sampleRate"])
          == ("playAudio", "STREAM-1", "audio/x-mulaw", 8000), play)
    check("playAudio payload is raw mu-law (320 bytes for 40 ms), no header",
          base64.b64decode(play["media"]["payload"]) == pcm16_to_ulaw(tone(40)))
    check("checkpoint: {event, streamId, name}",
          json.loads(vobiz.checkpoint_message("STREAM-1", "reply-1"))
          == {"event": "checkpoint", "streamId": "STREAM-1", "name": "reply-1"})
    check("clearAudio: {event, streamId}",
          json.loads(vobiz.clear_audio_message("STREAM-1")) == {"event": "clearAudio", "streamId": "STREAM-1"})
    check("stop: {event, streamId}",
          json.loads(vobiz.stop_message("STREAM-1")) == {"event": "stop", "streamId": "STREAM-1"})


# --------------------------------------------------------------------- 2. interface


def interface() -> None:
    print("Vobiz events")
    pending = vobiz.PendingCalls()
    pending.add(vobiz.parse_call_request({"CallUUID": "CALL-1", "From": "919000000001", "To": "918000000002",
                                          "Direction": "inbound"}))
    v = telephony.VobizTelephony(pending, "CALL-1")
    started = v.parse(v_start())
    check("start -> CallStarted with From and To from the answer webhook",
          isinstance(started, telephony.CallStarted)
          and (started.call_id, started.stream_id, started.from_number, started.to_number, started.sample_rate)
          == ("CALL-1", "STREAM-1", "919000000001", "918000000002", 8000), started)
    check("the webhook details were claimed", len(pending) == 0)
    audio = v.parse(v_media(pcm16_to_ulaw(tone(20)), chunk=7, stamp=1778597597091))
    check("media -> Audio (16-bit PCM, chunk and timestamp as sent)",
          isinstance(audio, telephony.Audio) and len(audio.pcm) == 320
          and audio.chunk == 7 and audio.timestamp == "1778597597091")
    check("playedStream -> PlaybackDone(name)",
          v.parse({"event": "playedStream", "name": "reply-1"}) == telephony.PlaybackDone("reply-1"))
    cleared = v.parse({"sequenceNumber": 0, "event": "clearedAudio", "streamId": "STREAM-1"})
    check("clearedAudio -> Cleared", cleared == telephony.Cleared())
    check("dtmf -> Digit",
          v.parse({"event": "dtmf", "sequenceNumber": 12, "streamId": "STREAM-1",
                   "dtmf": {"track": "inbound", "digit": "5", "timestamp": "1763495178506"}})
          == telephony.Digit("5"))
    bad = v.parse({"event": "incorrectPayload", "streamId": "STREAM-1", "payload": "x" * 5000, "sequenceNumber": 40})
    check("incorrectPayload -> Note marked as a problem, echo cut short",
          isinstance(bad, telephony.Note) and bad.problem and len(bad.text) < 300)
    check("stop -> Stopped (if Vobiz ever sends one)",
          isinstance(v.parse({"event": "stop", "streamId": "STREAM-1"}), telephony.Stopped))
    check("anything else -> Unknown", v.parse({"event": "weird", "a": 1}) == telephony.Unknown("weird", ("a", "event")))
    check("outgoing messages name the stream from start",
          json.loads(v.playback_marker("p"))["streamId"] == "STREAM-1"
          and json.loads(v.clear_audio())["event"] == "clearAudio"
          and [json.loads(m)["event"] for m in v.hang_up()] == ["stop"])

    lost = telephony.VobizTelephony(vobiz.PendingCalls(), "")
    orphan = lost.parse(v_start(call_id="NEVER-SEEN"))
    check("a stream with no webhook details still starts, numbers empty, with a warning",
          orphan.call_id == "NEVER-SEEN" and orphan.to_number == ""
          and any("WARNING" in line for line in orphan.details))
    check("no stop is sent before a stream has started",
          telephony.VobizTelephony(vobiz.PendingCalls()).hang_up() == [])

    print("Vobiz events at 16 kHz")
    pending.add(vobiz.parse_call_request({"CallUUID": "CALL-2", "From": "919000000001", "To": "918000000002"}))
    v16 = telephony.VobizTelephony(pending, "CALL-2", vobiz.L16_16K)
    started16 = v16.parse(v_start(call_id="CALL-2", encoding="audio/x-l16", rate=16000))
    check("start -> CallStarted at 16000 Hz, its format in the log lines",
          started16.sample_rate == 16000 and any("audio=l16_16k (asked for l16_16k" in d for d in started16.details),
          started16)
    audio16 = v16.parse(v_media(tone(20, 16000)))
    check("media -> Audio, the PCM as sent, no problem", audio16.pcm == tone(20, 16000) and audio16.problem == "")
    check("reply audio goes out as L16 at 16 kHz",
          json.loads(v16.play_audio(tone(40, 16000)))["media"]["sampleRate"] == 16000)
    check("40 ms chunks at 16 kHz: 1,280 bytes", v16.chunker(16000).chunk_bytes == 1280)
    swapped = telephony.VobizTelephony(vobiz.PendingCalls(), "CALL-3", vobiz.L16_16K)
    swapped.parse(v_start(call_id="CALL-3", encoding="audio/x-l16", rate=16000))
    back = np.frombuffer(tone(20, 16000), "<i2").byteswap().tobytes()
    frames = [swapped.parse(v_media(back, chunk=n)) for n in range(150)]
    problems = [f.problem for f in frames if f.problem]
    check("byte-swapped audio: every frame still delivered, one of them carrying the warning",
          all(isinstance(f, telephony.Audio) for f in frames) and len(problems) == 1, len(problems))
    mixed = telephony.VobizTelephony(vobiz.PendingCalls(), "CALL-4", vobiz.L16_16K)
    started = mixed.parse(v_start(call_id="CALL-4"))
    check("asked for L16 but the stream is mu-law: 8 kHz both ways, with a note",
          started.sample_rate == 8000 and mixed.format is vobiz.MULAW_8K
          and any("not the l16_16k" in d for d in started.details)
          and json.loads(mixed.play_audio(tone(40)))["media"]["contentType"] == "audio/x-mulaw")
    check("no byte-order check on mu-law", mixed.parse(v_media(pcm16_to_ulaw(tone(20)))).problem == "")

    print("Vobiz chunks")
    chunker = v.chunker(8000)
    check("40 ms chunks: 640 bytes of PCM (320 of mu-law on the wire)", chunker.chunk_bytes == 640)
    pieces = chunker.feed(tone(100))
    tail = chunker.flush()
    check("100 ms -> two whole chunks and a padded tail",
          len(pieces) == 2 and tail is not None and len(tail) == 640 and tail[320:] == bytes(320))
    check("nothing left after flush", chunker.flush() is None)

    print("Exotel through the interface: same messages as before")
    e = telephony.ExotelTelephony()
    e_start = {"event": "start", "sequence_number": 1, "stream_sid": "SS1",
               "start": {"stream_sid": "SS1", "call_sid": "CS1", "account_sid": "acct", "from": "0999",
                         "to": "0404", "custom_parameters": {},
                         "media_format": {"encoding": "base64", "sample_rate": "8000", "bit_rate": "128kbps"}}}
    started = e.parse(e_start)
    check("start -> CallStarted with the dialled number",
          (started.call_id, started.from_number, started.to_number, started.sample_rate) == ("CS1", "0999", "0404", 8000))
    check("start's log line is the one deploy.sh status counts",
          f"Exotel: start  {started.summary}" == "Exotel: start  call_sid=CS1 from=0999 to=0404 stream_sid=SS1")
    check("connected -> Note('connected')", e.parse({"event": "connected"}) == telephony.Note("connected"))
    pcm = tone(20)
    audio = e.parse({"event": "media", "media": {"payload": b64(pcm), "chunk": 3, "timestamp": "60"}})
    check("media -> Audio, PCM untouched", audio == telephony.Audio(pcm, 3, "60"))
    check("mark -> PlaybackDone", e.parse({"event": "mark", "mark": {"name": "m"}}) == telephony.PlaybackDone("m"))
    check("stop -> Stopped(reason)", e.parse({"event": "stop", "stop": {"reason": "callended"}})
          == telephony.Stopped("callended"))
    check("media, mark, clear messages identical to exotel.py's",
          e.play_audio(pcm) == exotel.media_message("SS1", pcm)
          and e.playback_marker("m") == exotel.mark_message("SS1", "m")
          and e.clear_audio() == exotel.clear_message("SS1"))
    check("chunker is Exotel's own (3,200-byte minimum)",
          isinstance(e.chunker(8000), exotel.OutboundChunker) and e.chunker(8000).chunk_bytes == 3200)
    check("hang-up sends nothing extra: closing the socket ends an Exotel call", e.hang_up() == [])


# ------------------------------------------------------------------- 3. call logic


class FakeSocket:
    """What LoopbackCall needs of a starlette WebSocket."""

    def __init__(self) -> None:
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.sent: list[dict] = []
        self.closed = False

    async def receive(self) -> dict:
        return await self.inbox.get()

    async def send_text(self, text: str) -> None:
        self.sent.append(json.loads(text))

    async def close(self) -> None:
        self.closed = True
        self.inbox.put_nowait({"type": "websocket.disconnect", "code": 1000})

    def push(self, message: dict) -> None:
        self.inbox.put_nowait({"type": "websocket.receive", "text": json.dumps(message)})

    def disconnect(self) -> None:
        self.inbox.put_nowait({"type": "websocket.disconnect", "code": 1006})

    def events(self, kind: str) -> list[dict]:
        return [m for m in self.sent if m.get("event") == kind]


async def wait_for(condition, timeout: float = 3.0) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout
    while not condition():
        if asyncio.get_running_loop().time() > deadline:
            return False
        await asyncio.sleep(0.01)
    return True


PROMPT_24K = np.rint(6000 * np.sin(2 * np.pi * 300 * np.arange(24000 * 3 // 10) / 24000)).astype("<i2").tobytes()


def make_call(ws: FakeSocket, provider) -> "exotel_app.LoopbackCall":
    return exotel_app.LoopbackCall(ws, PROMPT_24K, "loopback", employee=default_employee(load_settings()),
                                   telephony=provider)


async def call_logic() -> None:
    print("a Vobiz call through LoopbackCall")
    pending = vobiz.PendingCalls()
    pending.add(vobiz.parse_call_request({"CallUUID": "CALL-9", "From": "919000000001",
                                          "To": "918000000002", "Direction": "inbound"}))
    ws = FakeSocket()
    call = make_call(ws, telephony.VobizTelephony(pending, "CALL-9"))
    runner = asyncio.create_task(call.run())
    ws.push(v_start(call_id="CALL-9", stream_id="STREAM-9"))
    got_marker = await wait_for(lambda: ws.events("checkpoint"))
    check("the prompt goes out as playAudio, then a checkpoint", got_marker and ws.events("playAudio"))
    plays = ws.events("playAudio")
    sizes = {len(base64.b64decode(p["media"]["payload"])) for p in plays}
    check("every playAudio is 320 bytes of mu-law (40 ms), on stream STREAM-9",
          sizes == {320} and {p["streamId"] for p in plays} == {"STREAM-9"}, sizes)
    check("0.3 s prompt -> 8 chunks (7.5 rounded up, tail padded)", len(plays) == 8, len(plays))
    sent = b"".join(ulaw_to_pcm16(base64.b64decode(p["media"]["payload"])) for p in plays)
    expected = exotel_app.resample_pcm(PROMPT_24K, 24000, 8000)
    error = np.abs(np.frombuffer(sent[:len(expected)], "<i2").astype(int) - np.frombuffer(expected, "<i2"))
    check("what went out decodes back to the prompt (within mu-law's step)", int(error.max()) <= 260, int(error.max()))
    record = bus.calls.get("CALL-9") or {}
    check("call record: caller From, callee To (the dialled number), source vobiz",
          (record.get("caller"), record.get("callee"), record.get("source"))
          == ("919000000001", "918000000002", "vobiz (loopback)"), record)

    name = ws.events("checkpoint")[0]["name"]
    check("state is 'playing' until Vobiz confirms", call.state == "playing")
    ws.push({"event": "playedStream", "name": name})
    check("playedStream with the checkpoint's name resumes listening", await wait_for(lambda: call.state == "listening"))
    ws.push(v_media(pcm16_to_ulaw(tone(20)), chunk=1, stamp=1000))
    ws.push(v_media(pcm16_to_ulaw(tone(20)), chunk=2, stamp=1020))
    ws.push({"sequenceNumber": 3, "event": "clearedAudio", "streamId": "STREAM-9"})
    ws.push({"event": "stop", "streamId": "STREAM-9"})
    await asyncio.wait_for(runner, 5)
    check("a stop event ends the call", call.stop_reason == "stop event", call.stop_reason)
    check("inbound audio decoded to 16-bit PCM: 2 frames -> 640 bytes, contiguous timestamps",
          len(call.inbound) == 640 and call.stamp_jumps == 0)
    check("recordings land in recordings/vobiz/",
          any((exotel_app.RECORDINGS_ROOT / "vobiz").glob("*_CALL-9_in.wav")))

    print("a 16 kHz Vobiz call through LoopbackCall")
    ws = FakeSocket()
    call = make_call(ws, telephony.VobizTelephony(vobiz.PendingCalls(), "CALL-16", vobiz.L16_16K))
    runner = asyncio.create_task(call.run())
    ws.push(v_start(call_id="CALL-16", stream_id="STREAM-16", encoding="audio/x-l16", rate=16000))
    await wait_for(lambda: ws.events("checkpoint"))
    plays = ws.events("playAudio")
    check("the prompt goes out as L16 at 16 kHz, 1,280 bytes (40 ms) a message",
          plays and {(p["media"]["contentType"], p["media"]["sampleRate"]) for p in plays} == {("audio/x-l16", 16000)}
          and {len(base64.b64decode(p["media"]["payload"])) for p in plays} == {1280})
    sent = b"".join(base64.b64decode(p["media"]["payload"]) for p in plays)
    expected = exotel_app.resample_pcm(PROMPT_24K, 24000, 16000)
    check("and is the prompt converted to 16 kHz, sample for sample", sent[:len(expected)] == expected)
    ws.push({"event": "playedStream", "name": ws.events("checkpoint")[0]["name"]})
    await wait_for(lambda: call.state == "listening")
    ws.push(v_media(tone(20, 16000), chunk=1, stamp=1000))
    ws.push(v_media(tone(20, 16000), chunk=2, stamp=1020))
    ws.disconnect()
    await asyncio.wait_for(runner, 5)
    check("inbound: 2 frames -> 1,280 bytes, contiguous timestamps, no errors",
          len(call.inbound) == 1280 and call.stamp_jumps == 0 and not call.errors, (len(call.inbound), call.errors))
    rec = next((exotel_app.RECORDINGS_ROOT / "vobiz").glob("*_CALL-16_in.wav"), None)
    if rec:
        with wave.open(str(rec)) as w:
            rate16 = w.getframerate()
    check("its recording is a 16 kHz WAV", rec is not None and rate16 == 16000)

    print("socket closed with no stop event")
    ws = FakeSocket()
    call = make_call(ws, telephony.VobizTelephony(vobiz.PendingCalls(), "CALL-10"))
    runner = asyncio.create_task(call.run())
    ws.push(v_start(call_id="CALL-10", stream_id="STREAM-10"))
    await wait_for(lambda: ws.events("checkpoint"))
    ws.disconnect()
    await asyncio.wait_for(runner, 5)
    check("the call ends on the close alone", runner.done() and call.stop_reason.startswith("websocket closed"))

    print("checkpoint that never comes back")
    old_grace = exotel_app.MARK_GRACE_S
    exotel_app.MARK_GRACE_S = 0.1
    try:
        ws = FakeSocket()
        call = make_call(ws, telephony.VobizTelephony(vobiz.PendingCalls(), "CALL-11"))
        runner = asyncio.create_task(call.run())
        ws.push(v_start(call_id="CALL-11", stream_id="STREAM-11"))
        check("the fallback timer resumes listening without playedStream",
              await wait_for(lambda: call.state == "listening", timeout=3.0))
        print("hanging up from our side")
        await call.close_stream()
        await asyncio.wait_for(runner, 5)
        check("a stop for our stream goes out before the socket closes",
              ws.events("stop") == [{"event": "stop", "streamId": "STREAM-11"}] and ws.closed)
    finally:
        exotel_app.MARK_GRACE_S = old_grace

    print("a socket that never sends start (the stuck call of 4 Dec)")
    check("Vobiz gets 15 s to send it", telephony.VobizTelephony.start_timeout_s == 15.0)
    check("Exotel is unchanged: no limit", telephony.ExotelTelephony.start_timeout_s is None)
    old_limit = telephony.VobizTelephony.start_timeout_s
    telephony.VobizTelephony.start_timeout_s = 0.3
    try:
        call = make_call(FakeSocket(), telephony.VobizTelephony(vobiz.PendingCalls(), "CALL-12"))
        runner = asyncio.create_task(call.run())
        done, _ = await asyncio.wait({runner}, timeout=3.0)
        check("a silent socket: the call ends by itself", bool(done))
        check("and says why", call.stop_reason == "no start within 0.3 s", call.stop_reason)
        runner.cancel()

        ws = FakeSocket()
        call = make_call(ws, telephony.VobizTelephony(vobiz.PendingCalls(), "CALL-13"))
        runner = asyncio.create_task(call.run())
        for _ in range(60):
            if runner.done():
                break
            ws.push({"event": "something else"})
            await asyncio.sleep(0.05)
        check("other frames before start do not extend the limit", runner.done())
        runner.cancel()

        ws = FakeSocket()
        call = make_call(ws, telephony.VobizTelephony(vobiz.PendingCalls(), "CALL-14"))
        runner = asyncio.create_task(call.run())
        ws.push(v_start(call_id="CALL-14", stream_id="STREAM-14"))
        await asyncio.sleep(0.8)
        check("once start has arrived the limit no longer applies", not runner.done())
        ws.disconnect()
        await asyncio.wait_for(runner, 5)
    finally:
        telephony.VobizTelephony.start_timeout_s = old_limit

    print("an Exotel call through the same code")
    ws = FakeSocket()
    call = make_call(ws, telephony.ExotelTelephony())
    runner = asyncio.create_task(call.run())
    ws.push({"event": "connected"})
    ws.push({"event": "start", "stream_sid": "SS2",
             "start": {"stream_sid": "SS2", "call_sid": "CS2", "from": "0999", "to": "0404",
                       "media_format": {"encoding": "base64", "sample_rate": "8000"}}})
    await wait_for(lambda: ws.events("mark"))
    media = ws.events("media")
    check("the prompt goes out as Exotel media chunks of 3,200 bytes, then a mark",
          media and {len(base64.b64decode(m["media"]["payload"])) for m in media} == {3200}
          and {m["stream_sid"] for m in media} == {"SS2"})
    check("no Vobiz messages on an Exotel call", not ws.events("playAudio") and not ws.events("checkpoint"))
    ws.push({"event": "mark", "stream_sid": "SS2", "mark": {"name": ws.events("mark")[0]["mark"]["name"]}})
    check("the mark resumes listening", await wait_for(lambda: call.state == "listening"))
    ws.push({"event": "stop", "stream_sid": "SS2", "stop": {"reason": "callended"}})
    await asyncio.wait_for(runner, 5)
    check("Exotel's stop ends the call with its reason", call.stop_reason == "callended")
    record = bus.calls.get("CS2") or {}
    check("Exotel record unchanged: source 'phone (loopback)', callee the dialled number",
          (record.get("source"), record.get("callee")) == ("phone (loopback)", "0404"), record)
    check("Exotel recordings still land in recordings/exotel/",
          any((exotel_app.RECORDINGS_ROOT / "exotel").glob("*_CS2_in.wav")))


# ------------------------------------------------------------------------ 4. the app


def app() -> None:
    from starlette.testclient import TestClient

    print("the app: answer webhook and stream")
    with TestClient(exotel_app.build_app("loopback"), base_url="https://agent.test") as client:
        form = {"CallUUID": "CALL-20", "From": "919000000001", "To": "918000000002", "Direction": "inbound",
                "CallStatus": "ringing"}
        check("answer webhook with a wrong secret -> 401",
              client.post("/vobiz/answer/wrong-secret", data=form).status_code == 401)
        r = client.post(f"/vobiz/answer/{SECRET}", data=form)
        check("answer webhook with the secret -> 200 XML", r.status_code == 200 and "xml" in r.headers["content-type"])
        url = ET.fromstring(r.text).find("Stream").text
        check("the XML points at this host's stream path, with the call id",
              url == f"wss://agent.test/vobiz/stream/{SECRET}?call=CALL-20", url)
        check("a form without CallUUID -> 400",
              client.post(f"/vobiz/answer/{SECRET}", data={"From": "1"}).status_code == 400)
        check("GET with the fields in the query string works too",
              client.get(f"/vobiz/answer/{SECRET}", params={"CallUUID": "CALL-21", "To": "1"}).status_code == 200)

        print("\nthe numbers the AI doesn't answer (voice_agent/skip_list.py)")
        asked: list[str] = []

        async def listed(dialled: str) -> frozenset[str]:
            asked.append(dialled)
            return frozenset({"+919000000009"})

        client.app.state.agent["skips"] = skip_list.SkipList("", fetch=listed)
        try:
            r = client.post(f"/vobiz/answer/{SECRET}", data={**form, "CallUUID": "CALL-30", "From": "09000000009"})
            hangup = ET.fromstring(r.text).find("Hangup")
            check("a listed caller: refused before answering, busy, no stream",
                  r.status_code == 200 and hangup is not None and hangup.get("reason") == "busy"
                  and ET.fromstring(r.text).find("Stream") is None, r.text)
            check("  the list asked for the dialled number, as +E.164", asked == ["+918000000002"], asked)
            r = client.post(f"/vobiz/answer/{SECRET}", data={**form, "CallUUID": "CALL-31"})
            check("  anyone else: the stream, as before", ET.fromstring(r.text).find("Stream") is not None)
            r = client.post(f"/vobiz/answer/{SECRET}", data={**form, "CallUUID": "CALL-32", "From": "919000000009",
                                                            "Direction": "outbound"})
            check("  a call we placed to a listed number is not refused here",
                  ET.fromstring(r.text).find("Stream") is not None)
        finally:
            client.app.state.agent["skips"] = None

        print("\na call from our own number to itself (28 Dec: a test call forwarded back, the agent talked to itself)")
        check("calls_itself: 918064265528 -> +918064265528", vobiz.calls_itself("918064265528", "+918064265528"))
        check("  09000000001 -> +919000000001 too", vobiz.calls_itself("09000000001", "+919000000001"))
        check("  another caller: no", not vobiz.calls_itself("919000000009", "+919000000001"))
        check("  no caller number: no", not vobiz.calls_itself("", "+919000000001")
              and not vobiz.calls_itself("anonymous", "anonymous"))
        r = client.post(f"/vobiz/answer/{SECRET}", data={**form, "CallUUID": "CALL-40", "From": "918000000002",
                                                        "To": "+918000000002"})
        hangup = ET.fromstring(r.text).find("Hangup")
        check("  refused before answering, busy, no stream", hangup is not None and hangup.get("reason") == "busy"
              and ET.fromstring(r.text).find("Stream") is None, r.text)
        r = client.post(f"/vobiz/answer/{SECRET}", data={**form, "CallUUID": "CALL-41", "From": "918000000002",
                                                        "To": "+918000000002", "Direction": "outbound"})
        check("  our own outbound leg is not refused", ET.fromstring(r.text).find("Stream") is not None, r.text)

        rejected = False
        try:
            with client.websocket_connect("/vobiz/stream/wrong-secret"):
                pass
        except Exception:  # the denial response surfaces as an exception in the test client
            rejected = True
        check("stream with a wrong secret is refused", rejected)

        path = url.removeprefix("wss://agent.test")
        root = exotel_app.ROOT  # after startup, which reads the prompt clip from the real ROOT
        exotel_app.ROOT = TMP
        try:
            with client.websocket_connect(path) as ws:
                ws.send_text(json.dumps(v_start(call_id="CALL-20", stream_id="STREAM-20")))
                first = json.loads(ws.receive_text())
                check("the stream carries a call: first reply is playAudio on our stream",
                      first.get("event") == "playAudio" and first.get("streamId") == "STREAM-20",
                      first.get("event"))
        finally:
            exotel_app.ROOT = root
        record = bus.calls.get("CALL-20") or {}
        check("the dialled number from the webhook is on the call record", record.get("callee") == "918000000002")

        def live_calls_become(count: int) -> bool:
            deadline = time.monotonic() + 3.0
            while client.get("/ops/live").json()["active_calls"] != count:
                if time.monotonic() > deadline:
                    return False
                time.sleep(0.01)
            return True

        print("the app at 16 kHz (VOBIZ_AUDIO=l16_16k)")
        os.environ["VOBIZ_AUDIO"] = "l16_16k"
        exotel_app.ROOT = TMP
        try:
            check("clips are converted to 8 and 16 kHz", exotel_app.line_rates() == (8000, 16000))
            r = client.post(f"/vobiz/answer/{SECRET}", data={**form, "CallUUID": "CALL-23"})
            check("the answer XML asks for L16 at 16 kHz",
                  ET.fromstring(r.text).find("Stream").get("contentType") == "audio/x-l16;rate=16000")
            with client.websocket_connect(f"/vobiz/stream/{SECRET}?call=CALL-23") as ws:
                ws.send_text(json.dumps(v_start(call_id="CALL-23", stream_id="STREAM-23",
                                                encoding="audio/x-l16", rate=16000)))
                first = json.loads(ws.receive_text())
                check("its first reply is L16 at 16 kHz",
                      (first.get("event"), first["media"]["contentType"], first["media"]["sampleRate"])
                      == ("playAudio", "audio/x-l16", 16000), first.get("event"))
            os.environ["VOBIZ_AUDIO"] = "nonsense"
            check("an unknown VOBIZ_AUDIO is mu-law at 8 kHz",
                  exotel_app.vobiz_audio() is vobiz.MULAW_8K and exotel_app.line_rates() == (8000,))
        finally:
            os.environ["VOBIZ_AUDIO"] = ""
            exotel_app.ROOT = root
        check("unset, VOBIZ_AUDIO is mu-law at 8 kHz, as before",
              exotel_app.vobiz_audio() is vobiz.MULAW_8K and exotel_app.line_rates() == (8000,))

        old_limit = telephony.VobizTelephony.start_timeout_s
        telephony.VobizTelephony.start_timeout_s = 0.5
        exotel_app.ROOT = TMP
        try:
            check("no call is live", live_calls_become(0))
            with client.websocket_connect(f"/vobiz/stream/{SECRET}?call=CALL-22") as ws:
                check("a stream that sends nothing counts as live at first", live_calls_become(1))
                closed = live_calls_become(0)
                check("and stops counting once the limit passes", closed)
                if closed:  # receiving would block for ever if the socket were still open
                    check("with the socket closed from our side", ws.receive()["type"] == "websocket.close")
        finally:
            telephony.VobizTelephony.start_timeout_s = old_limit
            exotel_app.ROOT = root


def skip_lists() -> None:
    print("\nthe skip list's cache and failures")
    now = [100.0]
    calls: list[str] = []
    fail = [False]

    async def fetch(dialled: str) -> frozenset[str]:
        calls.append(dialled)
        if fail[0]:
            raise OSError("postgres down")
        return frozenset({"+919000000009"})

    skips = skip_list.SkipList("", clock=lambda: now[0], fetch=fetch)

    async def run() -> list:
        out = [await skips.skips("918000000002", "9000000009"), await skips.skips("+918000000002", "+919000000001")]
        now[0] += skip_list.CACHE_S + 1
        fail[0] = True
        out.append(await skips.skips("+918000000002", "+919000000009"))  # the last answer stands in
        out.append(await skips.skips("+918000000003", "+919000000009"))  # never known: answered
        out.append(await skips.skips("+918000000002", ""))
        return out

    got = asyncio.run(run())
    check("listed / not listed; numbers in any shape", got[:2] == [True, False], got)
    check("  one look-up while cached, another once it runs out",
          calls == ["+918000000002", "+918000000002", "+918000000003"], calls)
    check("  Postgres down: the last list stands in; a number never read is answered", got[2:4] == [True, False], got)
    check("  no caller number: answered", got[4] is False)
    check("busy XML: Hangup first, reason busy", ET.fromstring(vobiz.busy_xml()).find("Hangup").get("reason") == "busy")
    check("the log shows only the last 3 digits", skip_list.masked("+919000000009") == "…009")


def main() -> None:
    protocol()
    skip_lists()
    interface()
    # Recordings go to a temp folder, never next to real callers' (the log prints them
    # relative to ROOT, so ROOT moves with them for this part only).
    root = exotel_app.ROOT
    exotel_app.ROOT = TMP
    try:
        asyncio.run(call_logic())
    finally:
        exotel_app.ROOT = root
    app()
    print()
    print("all passed" if not failures else f"{failures} FAILED")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
