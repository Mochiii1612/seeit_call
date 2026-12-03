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

Audio: 8 kHz mu-law both ways (voice_agent/mulaw.py converts), raw, base64, no header. A
playAudio's declared rate is not resampled by Vobiz: a wrong one plays fast or slow.

Docs read 3 Dec 2026: https://www.vobiz.ai/docs/xml/stream.md and its subpages
(initiate, stream-events, play-audio, checkpoint-event, clear-audio, stop-event, dtmf,
audio-formats), concepts/streaming-websockets.md, applications.md, call/make-call.md.
"""

from __future__ import annotations

import base64
import binascii
import hmac
import json
import time
from dataclasses import dataclass
from urllib.parse import quote
from xml.sax.saxutils import escape

from voice_agent.mulaw import pcm16_to_ulaw, ulaw_to_pcm16

SAMPLE_RATE = 8000
STREAM_CONTENT_TYPE = "audio/x-mulaw;rate=8000"  # <Stream contentType>: what Vobiz sends us
PLAY_CONTENT_TYPE = "audio/x-mulaw"  # playAudio media.contentType: what we send
ULAW_FRAME_BYTES = 160  # 20 ms at 8 kHz, one byte per sample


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


def parse_call_request(fields: dict[str, str]) -> CallRequest:
    call_uuid = (fields.get("CallUUID") or "").strip()
    if not call_uuid:
        raise VobizProtocolError(f"answer request has no CallUUID (fields: {sorted(fields)})")
    return CallRequest(call_uuid=call_uuid, from_number=fields.get("From", ""), to_number=fields.get("To", ""),
                       direction=fields.get("Direction", ""), received_at=time.monotonic())


def answer_xml(stream_url: str) -> str:
    """The reply to the answer webhook: open a two-way 8 kHz mu-law stream for the whole call."""
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            "<Response>\n"
            f'    <Stream bidirectional="true" keepCallAlive="true" contentType="{STREAM_CONTENT_TYPE}">'
            f"{escape(stream_url)}</Stream>\n"
            "</Response>\n")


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


def parse_start(message: dict) -> StreamStart:
    start = message.get("start") or {}
    stream_id = start.get("streamId") or message.get("streamId")
    if not stream_id:
        raise VobizProtocolError(f"start message has no streamId: {message!r}")
    media_format = start.get("mediaFormat") or {}
    encoding = str(media_format.get("encoding") or "")
    raw_rate = media_format.get("sampleRate")
    try:
        sample_rate = int(raw_rate) if raw_rate not in (None, "") else SAMPLE_RATE
    except (TypeError, ValueError):
        raise VobizProtocolError(f"unreadable sampleRate {raw_rate!r} in start message") from None
    # We ask for mu-law at 8 kHz in the answer XML. Anything else means the XML did not take
    # effect, and decoding it as mu-law would turn speech into noise, so refuse it loudly.
    if encoding and "mulaw" not in encoding.lower() and "ulaw" not in encoding.lower():
        raise VobizProtocolError(f"stream is {encoding!r} at {sample_rate} Hz; this server asks for "
                                 f"{STREAM_CONTENT_TYPE} and handles nothing else")
    if sample_rate != SAMPLE_RATE:
        raise VobizProtocolError(f"mu-law stream at {sample_rate} Hz; mu-law is 8000 Hz only")
    return StreamStart(
        call_id=str(start.get("callId") or ""),
        stream_id=str(stream_id),
        account_id=str(start.get("accountId") or ""),
        encoding=encoding,
        sample_rate=sample_rate,
        tracks=tuple(start.get("tracks") or ()),
        extra_headers=str(message.get("extra_headers") or ""),
    )


def decode_media(message: dict) -> bytes:
    """A media frame's audio as 16-bit PCM at 8 kHz."""
    try:
        ulaw = base64.b64decode(message["media"]["payload"], validate=True)
    except (KeyError, TypeError, ValueError, binascii.Error) as exc:
        raise VobizProtocolError(f"media message without a decodable payload: {exc}") from None
    return ulaw_to_pcm16(ulaw)


def play_audio_message(stream_id: str, pcm: bytes) -> str:
    """16-bit PCM at 8 kHz, sent as mu-law."""
    payload = base64.b64encode(pcm16_to_ulaw(pcm)).decode("ascii")
    return json.dumps({"event": "playAudio", "streamId": stream_id,
                       "media": {"contentType": PLAY_CONTENT_TYPE, "sampleRate": SAMPLE_RATE, "payload": payload}})


def checkpoint_message(stream_id: str, name: str) -> str:
    return json.dumps({"event": "checkpoint", "streamId": stream_id, "name": name})


def clear_audio_message(stream_id: str) -> str:
    return json.dumps({"event": "clearAudio", "streamId": stream_id})


def stop_message(stream_id: str) -> str:
    return json.dumps({"event": "stop", "streamId": stream_id})
