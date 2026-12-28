"""Vobiz voice: the answer webhook and the bidirectional audio stream.

When a call arrives (or an outbound call we placed is answered), Vobiz POSTs a form to the
answer URL with CallUUID, From, To, Direction and more, and expects XML back. We answer with
a <Stream> that opens a websocket to us for the rest of the call:

    <Stream bidirectional="true" keepCallAlive="true" contentType="audio/x-mulaw;rate=8000">
        wss://<host>/vobiz/stream/<secret>?call=<CallUUID></Stream>

The URL is the element's text, not an attribute. keepCallAlive="true" makes the stream the
whole call: without it Vobiz runs off the end of the XML and hangs up at once. It requires
bidirectional="true", which is also what lets us play audio.

On the websocket, JSON text frames:

    Vobiz -> us    start, media, playedStream, clearedAudio, dtmf, incorrectPayload
    us -> Vobiz    playAudio, checkpoint, clearAudio, stop

  * start carries callId, streamId, accountId and mediaFormat, nested under "start". It
    does NOT carry From or To: those come from the answer webhook, so the stream URL names
    the call (?call=<CallUUID>) and the webhook's details are looked up by it.
  * media: one frame per 20 ms, base64 in media.payload, with media.chunk and a string
    media.timestamp in milliseconds.
  * playedStream {event, name} comes back for a checkpoint once everything queued before it
    has played. It never comes if clearAudio or a hang-up got there first.
  * Vobiz's pages disagree on whether it ever sends "stop": the stream pages say there is
    no inbound stop and the socket closing is the end, while the REST stream page lists it.
    Both end the call here.

Audio: raw, base64, no header, in one of two formats (StreamFormat, VOBIZ_AUDIO in exotel_app.py):
  * MULAW_8K, the default: 8 kHz mu-law both ways (voice_agent/mulaw.py converts).
  * L16_16K: 16-bit PCM at 16 kHz both ways, passed through untouched. Vobiz lists it for both
    directions; whether the caller's handset hears more than 8 kHz depends on the carrier leg,
    which Vobiz does not promise ("the carrier, SIP, or PSTN leg may use a lower-rate codec").
    The docs do not give L16's byte order. We send and read little-endian, and ByteOrderCheck
    warns in the call log if the caller's first seconds look byte-swapped.
The start event's mediaFormat ({"encoding": "audio/x-l16", "sampleRate": 16000}) says which one
a stream carries; it is read from there, not assumed. A playAudio's declared rate is not
resampled by Vobiz: a wrong one plays fast or slow. It need not match the inbound format.

Docs read 3 Dec 2026: https://www.vobiz.ai/docs/xml/stream.md and its subpages
(initiate, stream-events, play-audio, checkpoint-event, clear-audio, stop-event, dtmf,
audio-formats), concepts/streaming-websockets.md, applications.md, call/make-call.md.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import json
import re
import time
from dataclasses import dataclass
from urllib.parse import quote
from xml.sax.saxutils import escape

import numpy as np

from voice_agent.mulaw import pcm16_to_ulaw, ulaw_to_pcm16

SAMPLE_RATE = 8000
STREAM_CONTENT_TYPE = "audio/x-mulaw;rate=8000"  # <Stream contentType>: what Vobiz sends us
PLAY_CONTENT_TYPE = "audio/x-mulaw"  # playAudio media.contentType: what we send
ULAW_FRAME_BYTES = 160  # 20 ms at 8 kHz, one byte per sample


@dataclass(frozen=True)
class StreamFormat:
    """One audio format for both directions of the stream."""

    name: str  # VOBIZ_AUDIO's value
    stream_content_type: str  # <Stream contentType>: what Vobiz sends us
    play_content_type: str  # playAudio media.contentType: what we send
    sample_rate: int

    @property
    def mulaw(self) -> bool:
        return self.play_content_type == PLAY_CONTENT_TYPE


MULAW_8K = StreamFormat("mulaw_8k", STREAM_CONTENT_TYPE, PLAY_CONTENT_TYPE, SAMPLE_RATE)
L16_16K = StreamFormat("l16_16k", "audio/x-l16;rate=16000", "audio/x-l16", 16000)
L16_8K = StreamFormat("l16_8k", "audio/x-l16;rate=8000", "audio/x-l16", 8000)  # never asked for; read if it comes
FORMATS = {f.name: f for f in (MULAW_8K, L16_16K)}  # what VOBIZ_AUDIO may choose


class VobizProtocolError(ValueError):
    pass


# ------------------------------------------------------------------ answer webhook


@dataclass(frozen=True)
class CallRequest:
    """What the answer webhook says about the call. To is the number that was dialled."""

    call_uuid: str
    from_number: str
    to_number: str
    direction: str  # "inbound", or "outbound" for a call we placed
    received_at: float = 0.0
    outbound_id: str = ""  # our queue id, from ?oc= on the answer URL the dialer gave (voice_agent/outbound.py)


def parse_call_request(fields: dict[str, str]) -> CallRequest:
    call_uuid = (fields.get("CallUUID") or "").strip()
    if not call_uuid:
        raise VobizProtocolError(f"answer request has no CallUUID (fields: {sorted(fields)})")
    from voice_agent.outbound import queue_id
    return CallRequest(call_uuid=call_uuid, from_number=fields.get("From", ""), to_number=fields.get("To", ""),
                       direction=fields.get("Direction", ""), received_at=time.monotonic(),
                       outbound_id=queue_id(fields.get("oc", "")))


def answer_xml(stream_url: str, fmt: StreamFormat = MULAW_8K) -> str:
    """The reply to the answer webhook: open a two-way stream in `fmt` for the whole call."""
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            "<Response>\n"
            f'    <Stream bidirectional="true" keepCallAlive="true" contentType="{fmt.stream_content_type}">'
            f"{escape(stream_url)}</Stream>\n"
            "</Response>\n")


def busy_xml() -> str:
    """The reply to the answer webhook that refuses an inbound call before it is answered: the caller hears
    busy, and Vobiz bills nothing (vobiz.ai/docs/xml/hangup: Hangup first, reason="busy")."""
    return '<?xml version="1.0" encoding="UTF-8"?>\n<Response>\n    <Hangup reason="busy"/>\n</Response>\n'


def calls_itself(from_number: str, to_number: str) -> bool:
    """An incoming call whose caller is the dialled number itself: a call we placed that the person's
    phone forwarded back to us (busy, declined or unanswered). On 28 Dec 2026 a test call to the owner
    went unanswered, their phone forwarded it to the business's own number, and the agent talked to
    itself for 3 min 47 s, on both legs. Compared on the last 10 digits: Vobiz sends 918064265528 in
    one field and +918064265528 in the other."""
    a, b = (re.sub(r"\D", "", n or "")[-10:] for n in (from_number, to_number))
    return len(a) == 10 and a == b


def stream_url(host: str, path: str, secret: str, call_uuid: str) -> str:
    return f"wss://{host}{path}/{secret}?call={quote(call_uuid, safe='')}"


def secret_matches(token: str, secret: str) -> bool:
    """Constant-time comparison. An unset secret matches nothing."""
    if not secret:
        return False
    return hmac.compare_digest(token.encode("utf-8"), secret.encode("utf-8"))


class PendingCalls:
    """Answer-webhook details, kept until that call's stream connects.

    In memory: the stream follows the webhook within seconds on the same process. Anything
    not claimed within `keep_s` is dropped, so calls that never connect do not pile up.
    """

    def __init__(self, keep_s: float = 600.0) -> None:
        self.keep_s = keep_s
        self._calls: dict[str, CallRequest] = {}

    def add(self, call: CallRequest) -> None:
        self._prune()
        self._calls[call.call_uuid] = call

    def claim(self, *call_ids: str) -> CallRequest | None:
        """The first of `call_ids` that has details, removed from the registry."""
        self._prune()
        for call_id in call_ids:
            if call_id and call_id in self._calls:
                return self._calls.pop(call_id)
        return None

    def __len__(self) -> int:
        return len(self._calls)

    def _prune(self) -> None:
        cutoff = time.monotonic() - self.keep_s
        for uuid in [u for u, c in self._calls.items() if c.received_at < cutoff]:
            del self._calls[uuid]


# ------------------------------------------------------------------ websocket


@dataclass(frozen=True)
class StreamStart:
    call_id: str  # Vobiz says this equals the answer webhook's CallUUID
    stream_id: str
    account_id: str
    encoding: str
    sample_rate: int
    tracks: tuple[str, ...]
    extra_headers: str
    format: StreamFormat = MULAW_8K  # what the stream carries, both ways


def parse_start(message: dict, asked: StreamFormat = MULAW_8K) -> StreamStart:
    """`asked` is the format the answer XML asked for: what a start without mediaFormat carries."""
    start = message.get("start") or {}
    stream_id = start.get("streamId") or message.get("streamId")
    if not stream_id:
        raise VobizProtocolError(f"start message has no streamId: {message!r}")
    media_format = start.get("mediaFormat") or {}
    encoding = str(media_format.get("encoding") or "")
    raw_rate = media_format.get("sampleRate")
    try:
        sample_rate = int(raw_rate) if raw_rate not in (None, "") else asked.sample_rate
    except (TypeError, ValueError):
        raise VobizProtocolError(f"unreadable sampleRate {raw_rate!r} in start message") from None
    # The stream is read as what it says it is, so a call answered just before VOBIZ_AUDIO
    # changed still works. A format we cannot read would turn speech into noise: refused loudly.
    kind = encoding.lower()
    if not kind:
        kind = "mulaw" if asked.mulaw else "l16"
    if "mulaw" in kind or "ulaw" in kind:
        if sample_rate != SAMPLE_RATE:
            raise VobizProtocolError(f"mu-law stream at {sample_rate} Hz; mu-law is 8000 Hz only")
        fmt = MULAW_8K
    elif "l16" in kind:
        fmt = {16000: L16_16K, 8000: L16_8K}.get(sample_rate)
        if fmt is None:
            raise VobizProtocolError(f"L16 stream at {sample_rate} Hz; this server reads 8000 or 16000")
    else:
        raise VobizProtocolError(f"stream is {encoding!r} at {sample_rate} Hz; this server asks for "
                                 f"{asked.stream_content_type} and reads only mu-law or L16")
    return StreamStart(
        call_id=str(start.get("callId") or ""),
        stream_id=str(stream_id),
        account_id=str(start.get("accountId") or ""),
        encoding=encoding,
        sample_rate=sample_rate,
        tracks=tuple(start.get("tracks") or ()),
        extra_headers=str(message.get("extra_headers") or ""),
        format=fmt,
    )


def decode_media(message: dict, fmt: StreamFormat = MULAW_8K) -> bytes:
    """A media frame's audio as 16-bit little-endian PCM at fmt.sample_rate."""
    try:
        raw = base64.b64decode(message["media"]["payload"], validate=True)
    except (KeyError, TypeError, ValueError, binascii.Error) as exc:
        raise VobizProtocolError(f"media message without a decodable payload: {exc}") from None
    if fmt.mulaw:
        return ulaw_to_pcm16(raw)
    return raw[:len(raw) - len(raw) % 2]  # L16 is whole samples; a stray odd byte is dropped


def play_audio_message(stream_id: str, pcm: bytes, fmt: StreamFormat = MULAW_8K) -> str:
    """16-bit PCM at fmt.sample_rate, sent as mu-law or as it is."""
    payload = base64.b64encode(pcm16_to_ulaw(pcm) if fmt.mulaw else pcm).decode("ascii")
    return json.dumps({"event": "playAudio", "streamId": stream_id,
                       "media": {"contentType": fmt.play_content_type, "sampleRate": fmt.sample_rate,
                                 "payload": payload}})


class ByteOrderCheck:
    """Whether a call's L16 audio reads as little-endian, from its first `seconds` of audio.

    Vobiz does not say. Speech and line noise change smoothly from one sample to the next; read
    in the wrong order, each sample's low byte becomes its high byte and the audio jumps about
    like static. So the order whose sample-to-sample steps are far smaller is taken to be the
    right one. Returns a warning once, if big-endian looks right, and nothing otherwise.
    """

    def __init__(self, sample_rate: int, seconds: float = 2.0) -> None:
        self.needed = int(sample_rate * seconds)
        self.seen = 0
        self.little = 0  # sum of |step| between samples, read little-endian
        self.big = 0
        self.done = False

    def feed(self, pcm: bytes) -> str | None:
        if self.done or len(pcm) < 4:
            return None
        a = np.frombuffer(pcm, "<i2").astype(np.int32)
        b = np.frombuffer(pcm, ">i2").astype(np.int32)
        self.little += int(np.abs(np.diff(a)).sum())
        self.big += int(np.abs(np.diff(b)).sum())
        self.seen += len(a)
        if self.seen < self.needed:
            return None
        self.done = True
        if self.big * 4 < self.little:
            return (f"L16 audio looks big-endian (average step {self.little // self.seen} read little-endian, "
                    f"{self.big // self.seen} big-endian): the caller and the agent will hear noise. "
                    f"Set VOBIZ_AUDIO=mulaw_8k and restart")
        return None


def checkpoint_message(stream_id: str, name: str) -> str:
    return json.dumps({"event": "checkpoint", "streamId": stream_id, "name": name})


def clear_audio_message(stream_id: str) -> str:
    return json.dumps({"event": "clearAudio", "streamId": stream_id})


def stop_message(stream_id: str) -> str:
    return json.dumps({"event": "stop", "streamId": stream_id})
