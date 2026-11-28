"""Exotel Voicebot applet (AgentStream) wire protocol.

Exotel opens a WebSocket to us for each call and exchanges JSON text frames:

    Exotel -> us   connected, start, media, dtmf, mark, stop
    us -> Exotel   media, mark, clear

Audio both ways is base64 "slin": 16-bit signed little-endian mono PCM, at 8 kHz unless
the applet URL asks for another rate. Read the rate from the start message rather than
assuming it — Exotel's own pages disagree on whether the query parameter is spelled
`sample_rate` or `sample-rate`.

Outbound field names follow Exotel's reference docs and Pipecat's production serializer:
`stream_sid` (not Twilio's `streamSid`), and a media frame needs only `media.payload`.

Chunk rules for audio we send: a multiple of 320 bytes, at least 3,200 bytes, at most
100,000 bytes. The docs call 3,200 bytes "100 ms", which is only true at 16 kHz — at the
default 8 kHz it is 200 ms.

Refs: https://docs.exotel.com/exotel-agentstream/voicebot-applet
      https://github.com/pipecat-ai/pipecat/blob/main/src/pipecat/serializers/exotel.py
"""

import base64
import binascii
import hashlib
import hmac
import json
from collections.abc import Sequence
from dataclasses import dataclass, field

DEFAULT_SAMPLE_RATE = 8000
CHUNK_ALIGN_BYTES = 320
MIN_CHUNK_BYTES = 3200
MAX_CHUNK_BYTES = 100_000


class ExotelProtocolError(ValueError):
    pass


@dataclass(frozen=True)
class StreamStart:
    stream_sid: str
    call_sid: str
    account_sid: str
    from_number: str
    to_number: str
    sample_rate: int
    encoding: str
    custom_parameters: dict = field(default_factory=dict)


def parse_start(message: dict) -> StreamStart:
    start = message.get("start") or {}
    stream_sid = message.get("stream_sid") or start.get("stream_sid")
    if not stream_sid:
        raise ExotelProtocolError(f"start message has no stream_sid: {message!r}")

    media_format = start.get("media_format") or {}
    raw_rate = media_format.get("sample_rate")
    try:
        sample_rate = int(raw_rate) if raw_rate not in (None, "") else DEFAULT_SAMPLE_RATE
    except (TypeError, ValueError):
        raise ExotelProtocolError(f"unreadable sample_rate {raw_rate!r} in start message") from None

    return StreamStart(
        stream_sid=stream_sid,
        call_sid=start.get("call_sid", ""),
        account_sid=start.get("account_sid", ""),
        from_number=start.get("from", ""),
        to_number=start.get("to", ""),
        sample_rate=sample_rate,
        encoding=str(media_format.get("encoding", "")),
        custom_parameters=start.get("custom_parameters") or {},
    )


def decode_media(message: dict) -> bytes:
    try:
        return base64.b64decode(message["media"]["payload"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ExotelProtocolError(f"media message without a decodable payload: {exc}") from None


def media_message(stream_sid: str, pcm: bytes) -> str:
    return json.dumps(
        {"event": "media", "stream_sid": stream_sid, "media": {"payload": base64.b64encode(pcm).decode("ascii")}}
    )


def mark_message(stream_sid: str, name: str) -> str:
    return json.dumps({"event": "mark", "stream_sid": stream_sid, "mark": {"name": name}})


def clear_message(stream_sid: str) -> str:
    return json.dumps({"event": "clear", "stream_sid": stream_sid})


def chunk_bytes_for(sample_rate: int, chunk_ms: int = 100) -> int:
    """Outbound chunk size: `chunk_ms` of audio, raised to Exotel's minimum, aligned to 320."""
    wanted = max(MIN_CHUNK_BYTES, sample_rate * 2 * chunk_ms // 1000)
    aligned = -(-wanted // CHUNK_ALIGN_BYTES) * CHUNK_ALIGN_BYTES
    return min(aligned, MAX_CHUNK_BYTES - MAX_CHUNK_BYTES % CHUNK_ALIGN_BYTES)


class OutboundChunker:
    """Cuts a PCM stream into chunks Exotel accepts. The tail is padded with silence."""

    def __init__(self, sample_rate: int, chunk_ms: int = 100) -> None:
        self.chunk_bytes = chunk_bytes_for(sample_rate, chunk_ms)
        self._pending = bytearray()

    def feed(self, pcm: bytes) -> list[bytes]:
        self._pending.extend(pcm)
        chunks = []
        while len(self._pending) >= self.chunk_bytes:
            chunks.append(bytes(self._pending[: self.chunk_bytes]))
            del self._pending[: self.chunk_bytes]
        return chunks

    def flush(self) -> bytes | None:
        if not self._pending:
            return None
        chunk = bytes(self._pending) + bytes(self.chunk_bytes - len(self._pending))
        self._pending.clear()
        return chunk


def _basic_password(header: str) -> str | None:
    """The password from an HTTP Basic header, or None if it is not readable Basic auth."""
    scheme, _, encoded = header.partition(" ")
    if scheme.lower() != "basic" or not encoded:
        return None
    try:
        decoded = base64.b64decode(encoded, validate=True).decode("utf-8")
    except (binascii.Error, UnicodeDecodeError):
        return None
    username, sep, password = decoded.partition(":")
    return password if sep else None


def _matches_any(candidate: str, accepted: Sequence[str]) -> bool:
    """Constant-time membership test. Every value is compared; no early exit."""
    probe = candidate.encode("utf-8")
    found = False
    for value in accepted:
        found |= hmac.compare_digest(probe, value.encode("utf-8"))
    return found


def describe_token(token: str, accepted: Sequence[str]) -> str:
    """What a refused token looks like, for the log, without revealing it or the real secret.

    Enough to tell a stale secret, a placeholder pasted as-is, and a mangled copy of the
    right one apart: compare the hash against candidates offline.
    """
    if not token:
        return "empty"
    notes = [f"{len(token)} chars", "sha256 " + hashlib.sha256(token.encode()).hexdigest()[:10]]
    if token.startswith("<") or "secret" in token.lower():
        notes.append("looks like a placeholder, not a secret")
    for secret in filter(None, accepted):
        if token.lower() == secret.lower():
            notes.append("matches a secret except for letter case")
        elif secret in token:
            notes.append("is a secret with extra characters around it")
        elif token in secret:
            notes.append("is part of a secret (cut short?)")
        else:
            continue
        break
    return ", ".join(notes)


def rejection_reason(header: str, query_token: str, accepted: Sequence[str]) -> str | None:
    """None if this caller may connect, otherwise a short reason to log.

    Three ways in, because what Exotel actually sends is not fully under our control:
      * Basic auth, which Exotel sends when the applet URL is wss://user:pass@host/path
      * ?token=<secret> on the URL (Exotel's docs warn query parameters get mangled)
      * the secret as the last path segment, passed in as `query_token` by the caller.
        This is the form in use: it survives any URL handling on Exotel's side.

    The username is ignored. Exotel's documented form puts the API key there, but an
    operator using the shared secret picks whatever username they like.
    """
    if not accepted:
        return "server has no credentials configured, so nothing can be accepted"
    if header:
        password = _basic_password(header)
        if password is None:
            return "Authorization header is not readable Basic auth"
        return None if _matches_any(password, accepted) else "Basic auth password did not match"
    if query_token:
        return None if _matches_any(query_token, accepted) else "secret in the path or ?token did not match"
    return "no Authorization header, no secret in the path and no ?token"
