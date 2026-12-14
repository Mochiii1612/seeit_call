"""The phone provider, as the call logic sees it: neutral events in, wire messages out.

The call logic (exotel_app.py's LoopbackCall) never reads or writes a provider's JSON. It
hands each inbound frame to `parse` and gets back one of the events below, and it asks the
provider for every message it sends. Exotel and Vobiz are the two implementations; one
object per call, because each provider's messages name the stream that `parse` saw start.

Audio crossing this boundary is always 16-bit little-endian mono PCM at the rate given in
CallStarted. Converting to and from the provider's encoding (mu-law for Vobiz) happens here.
"""

from __future__ import annotations

import base64
import binascii
import json
from dataclasses import dataclass
from typing import Protocol, Union

from voice_agent import exotel, vobiz

# ------------------------------------------------------------------ inbound events


@dataclass(frozen=True)
class CallStarted:
    call_id: str
    stream_id: str
    from_number: str
    to_number: str  # the number that was dialled
    sample_rate: int  # of every Audio event, and of the PCM play_audio expects
    summary: str  # the provider's one-line log of the start, e.g. its ids and numbers
    details: tuple[str, ...] = ()  # further log lines: media format, custom parameters, warnings
    direction: str = ""  # "outbound" for a call we placed (Vobiz); then from_number is the person called
    outbound_id: str = ""  # our queue id (?oc= on the answer URL), for a callback we placed (voice_agent/outbound.py)


@dataclass(frozen=True)
class Audio:
    pcm: bytes  # 16-bit PCM at CallStarted.sample_rate
    chunk: object = None  # the provider's frame counter as sent, for the jitter report
    timestamp: object = None  # the provider's audio clock in ms as sent, for the continuity check
    problem: str = ""  # something wrong with the stream, found in this frame: logged once, as an error


@dataclass(frozen=True)
class PlaybackDone:
    name: str  # what was passed to playback_marker(): everything queued before it has played


@dataclass(frozen=True)
class Cleared:
    """The provider has dropped the audio it had queued, as clear_audio() asked."""


@dataclass(frozen=True)
class Digit:
    digit: str


@dataclass(frozen=True)
class Stopped:
    reason: str  # the provider ended the stream; the call is over


@dataclass(frozen=True)
class Note:
    text: str  # recognised, needs no action, worth a log line
    problem: bool = False  # the provider reports something wrong with what we sent


@dataclass(frozen=True)
class Unknown:
    kind: str
    keys: tuple[str, ...]


InboundEvent = Union[CallStarted, Audio, PlaybackDone, Cleared, Digit, Stopped, Note, Unknown]


class Chunker(Protocol):
    chunk_bytes: int  # PCM bytes per outbound message

    def feed(self, pcm: bytes) -> list[bytes]: ...
    def flush(self) -> bytes | None: ...  # the tail, padded with silence to a whole chunk


# ------------------------------------------------------------------ the interface


class Telephony(Protocol):
    name: str  # "exotel" / "vobiz": recordings/<name>/
    label: str  # "Exotel" / "Vobiz", in log lines
    source: str  # the ops dashboard's source column ("phone" for Exotel, as before)
    marker_word: str  # what the provider calls a playback marker, for the log
    start_timeout_s: float | None  # close a socket that has sent no "start" by then; None: wait
    confirms_clear: bool  # answers clear_audio() with Cleared, before which nothing new may be sent

    def parse(self, message: dict) -> InboundEvent:
        """One inbound JSON frame as a neutral event. Raises ValueError if it is malformed."""

    def chunker(self, sample_rate: int) -> Chunker:
        """Cuts outgoing PCM into the sizes this provider accepts."""

    def play_audio(self, pcm: bytes) -> str:
        """One chunk of reply audio (16-bit PCM from chunker) as a message."""

    def playback_marker(self, name: str) -> str:
        """Asks the provider to report PlaybackDone(name) once what was sent so far has played."""

    def clear_audio(self) -> str:
        """Drops whatever audio the provider has queued but not yet played. A playback marker
        sent before it may never be reported."""

    def hang_up(self) -> list[str]:
        """Messages to send before closing the socket to end the call (may be none)."""


# ------------------------------------------------------------------ Exotel


class ExotelTelephony:
    """Exotel's Voicebot applet. Behaviour and log lines exactly as before the interface."""

    name, label, source, marker_word = "exotel", "Exotel", "phone", "mark"
    start_timeout_s = None
    confirms_clear = False  # Exotel's docs describe no reply to "clear"

    def __init__(self) -> None:
        self.stream_sid = ""

    def parse(self, message: dict) -> InboundEvent:
        kind = message.get("event")
        if kind == "connected":
            return Note("connected")
        if kind == "start":
            i = exotel.parse_start(message)
            self.stream_sid = i.stream_sid
            media_format = (message.get("start") or {}).get("media_format")
            details = [f"        media_format={media_format}  custom_parameters={i.custom_parameters}"]
            if i.sample_rate != exotel.DEFAULT_SAMPLE_RATE:
                details.append(f"        note: stream is {i.sample_rate} Hz, not the 8000 Hz default")
            return CallStarted(
                call_id=i.call_sid, stream_id=i.stream_sid, from_number=i.from_number,
                to_number=i.to_number, sample_rate=i.sample_rate,
                summary=(f"call_sid={i.call_sid} from={i.from_number} to={i.to_number} "
                         f"stream_sid={i.stream_sid}"),
                details=tuple(details))
        if kind == "media":
            media = message.get("media") or {}
            return Audio(exotel.decode_media(message), media.get("chunk"), media.get("timestamp"))
        if kind == "mark":
            return PlaybackDone((message.get("mark") or {}).get("name"))
        if kind == "dtmf":
            return Digit(str((message.get("dtmf") or {}).get("digit")))
        if kind == "stop":
            return Stopped((message.get("stop") or {}).get("reason") or "stop (no reason given)")
        return Unknown(str(kind), tuple(sorted(message)))

    def chunker(self, sample_rate: int) -> Chunker:
        return exotel.OutboundChunker(sample_rate)

    def play_audio(self, pcm: bytes) -> str:
        return exotel.media_message(self.stream_sid, pcm)

    def playback_marker(self, name: str) -> str:
        return exotel.mark_message(self.stream_sid, name)

    def clear_audio(self) -> str:
        return exotel.clear_message(self.stream_sid)

    def hang_up(self) -> list[str]:
        return []  # closing the socket ends an Exotel call


# ------------------------------------------------------------------ Vobiz

VOBIZ_CHUNK_MS = 40  # Vobiz recommends 20-60 ms per playAudio


class PcmChunker:
    """Fixed-size chunks of 16-bit PCM; the tail is padded with silence."""

    def __init__(self, chunk_bytes: int) -> None:
        if chunk_bytes <= 0 or chunk_bytes % 2:
            raise ValueError(f"chunk size must be a positive, even number of bytes, not {chunk_bytes}")
        self.chunk_bytes = chunk_bytes
        self._pending = bytearray()

    def feed(self, pcm: bytes) -> list[bytes]:
        self._pending.extend(pcm)
        cut = len(self._pending) - len(self._pending) % self.chunk_bytes
        chunks = [bytes(self._pending[i:i + self.chunk_bytes]) for i in range(0, cut, self.chunk_bytes)]
        del self._pending[:cut]
        return chunks

    def flush(self) -> bytes | None:
        if not self._pending:
            return None
        chunk = bytes(self._pending) + bytes(self.chunk_bytes - len(self._pending))
        self._pending.clear()
        return chunk


class VobizTelephony:
    """Vobiz's bidirectional audio stream (voice_agent/vobiz.py): 8 kHz mu-law, or 16 kHz L16
    under VOBIZ_AUDIO=l16_16k. `asked` is what the answer XML asked for; the start event says
    what the stream really carries, and that is what both directions use.

    From and To are not on the stream: they come from the answer webhook, kept in `pending`
    and claimed here by the call id in the stream URL (?call=), or else by start.callId.
    """

    name, label, source, marker_word = "vobiz", "Vobiz", "vobiz", "checkpoint"
    # On 4 Dec a Vobiz socket opened, sent nothing and was never closed, although Vobiz reported
    # the call over 12 s later. It counted as a live call until the next restart. Real calls
    # send "start" within milliseconds.
    start_timeout_s = 15.0
    # clearedAudio. Vobiz: a playAudio sent before it "can race the flush and be partially
    # dropped", and checkpoints queued before the clear are never reported.
    confirms_clear = True

    def __init__(self, pending: vobiz.PendingCalls, url_call_id: str = "",
                 asked: vobiz.StreamFormat = vobiz.MULAW_8K) -> None:
        self.pending = pending
        self.url_call_id = url_call_id
        self.asked = asked
        self.format = asked
        self.stream_id = ""
        self.call: vobiz.CallRequest | None = None
        self.byte_order: vobiz.ByteOrderCheck | None = None  # L16 only: warns once if it looks swapped

    def parse(self, message: dict) -> InboundEvent:
        kind = message.get("event")
        if kind == "start":
            s = vobiz.parse_start(message, self.asked)
            self.stream_id = s.stream_id
            self.format = s.format
            self.byte_order = None if s.format.mulaw else vobiz.ByteOrderCheck(s.format.sample_rate)
            self.call = self.pending.claim(self.url_call_id, s.call_id)
            c = self.call
            details = [f"        mediaFormat={(message.get('start') or {}).get('mediaFormat')}  "
                       f"tracks={list(s.tracks)}  extra_headers={s.extra_headers!r}  "
                       f"audio={s.format.name} (asked for {self.asked.name}, VOBIZ_AUDIO)"]
            if s.format != self.asked:
                details.append(f"        note: the stream is {s.format.name}, not the {self.asked.name} the "
                               f"answer XML asked for; both directions use {s.format.name}")
            if c is None:
                details.append(f"        WARNING: no answer-webhook details for this call (url call="
                               f"{self.url_call_id!r}, callId={s.call_id!r}), so From and To are unknown")
            elif self.url_call_id and s.call_id and s.call_id != self.url_call_id:
                details.append(f"        note: start.callId {s.call_id!r} is not the CallUUID "
                               f"{self.url_call_id!r} the stream URL was given")
            call_id = (c.call_uuid if c else "") or s.call_id
            # A call we placed: the person is To and our number From. Swapped, so the person is the
            # caller everywhere (routing by our number, caller memory, the lead), as on a call they made.
            # Our queue id on the answer URL marks it too, however Vobiz words the direction.
            outbound = bool(c and (c.direction.lower().startswith("outbound") or c.outbound_id))
            person, ours = ((c.to_number, c.from_number) if outbound else (c.from_number, c.to_number)) if c else ("", "")
            return CallStarted(
                call_id=call_id, stream_id=s.stream_id,
                from_number=person, to_number=ours,
                direction="outbound" if outbound else (c.direction if c else ""), outbound_id=c.outbound_id if c else "",
                sample_rate=s.sample_rate,
                summary=(f"call_uuid={call_id} from={c.from_number if c else '?'} "
                         f"to={c.to_number if c else '?'} direction={c.direction if c else '?'} "
                         f"stream_id={s.stream_id}"),
                details=tuple(details))
        if kind == "media":
            media = message.get("media") or {}
            pcm = vobiz.decode_media(message, self.format)
            problem = (self.byte_order.feed(pcm) if self.byte_order else None) or ""
            return Audio(pcm, media.get("chunk"), media.get("timestamp"), problem)
        if kind == "playedStream":
            return PlaybackDone(message.get("name"))
        if kind == "clearedAudio":
            return Cleared()
        if kind == "dtmf":
            return Digit(str((message.get("dtmf") or {}).get("digit")))
        if kind == "incorrectPayload":
            # Vobiz reports only the first bad message per stream. Its payload echoes ours,
            # which can hold a long base64 chunk, so only the start of it is logged.
            return Note(f"incorrectPayload: Vobiz rejected a message we sent: "
                        f"{str(message.get('payload'))[:160]!r}", problem=True)
        if kind == "stop":  # the stream pages say this never comes; the REST page lists it
            return Stopped("stop event")
        return Unknown(str(kind), tuple(sorted(message)))

    def chunker(self, sample_rate: int) -> Chunker:
        return PcmChunker(sample_rate * 2 * VOBIZ_CHUNK_MS // 1000)

    def play_audio(self, pcm: bytes) -> str:
        return vobiz.play_audio_message(self.stream_id, pcm, self.format)

    def playback_marker(self, name: str) -> str:
        return vobiz.checkpoint_message(self.stream_id, name)

    def clear_audio(self) -> str:
        return vobiz.clear_audio_message(self.stream_id)

    def hang_up(self) -> list[str]:
        # The documented way to end the stream from our side. With nothing after <Stream>
        # in the answer XML, Vobiz then hangs up ("End Of XML Instructions").
        return [vobiz.stop_message(self.stream_id)] if self.stream_id else []



# ------------------------------------------------------------------ a browser test call

BROWSER_RATE = 16000  # the page sends and plays 16-bit mono PCM at this rate
BROWSER_CHUNK_MS = 40
BROWSER_MAX_FRAME = 64000  # base64 characters in one media frame: 1.5 s of audio, far more than sent


class BrowserTelephony:
    """A test call from the dashboard's page (hire flow v2, part 7c; voice_agent/test_calls.py):
    the owner's microphone instead of a phone line. The page's messages, all JSON:

        in:  {"event": "start"}                       the page is ready to talk
             {"event": "media", "pcm": "<base64>"}    16-bit little-endian PCM, 16 kHz, mono
             {"event": "played", "name": "<name>"}    everything before that marker has played
             {"event": "cleared"}                     the queued audio was dropped, as asked
             {"event": "stop"}                        the owner hung up
        out: {"event": "play", "pcm": "<base64>"}, {"event": "mark", "name": "<name>"},
             {"event": "clear"}, {"event": "hangup"}, and the transcript as it goes
             ({"event": "turns", ...}, sent by the agent's test-call route)

    The caller can talk over the reply (the browser cancels its own echo), nothing is recorded,
    and there is no phone line to pay for."""

    name, label, source, marker_word = "browser", "Browser", "browser test", "mark"
    start_timeout_s = 15.0
    confirms_clear = True
    always_barge_in = True  # whatever BARGE_IN says about phone lines
    billed_line = False  # no line minutes in the call's cost
    records_audio = False  # no recordings/ files: a test call is not kept as audio
    test_call = True  # shown on /ops while it runs, never stored with the calls

    def __init__(self, call_id: str) -> None:
        self.call_id = call_id

    def parse(self, message: dict) -> InboundEvent:
        kind = message.get("event")
        if kind == "start":
            return CallStarted(call_id=self.call_id, stream_id=self.call_id, from_number="", to_number="",
                               sample_rate=BROWSER_RATE, summary=f"browser test call {self.call_id}")
        if kind == "media":
            data = message.get("pcm")
            if not isinstance(data, str) or len(data) > BROWSER_MAX_FRAME:
                return Note("a media frame that was not audio was ignored", problem=True)
            try:
                pcm = base64.b64decode(data, validate=True)
            except (binascii.Error, ValueError):
                return Note("a media frame that was not base64 was ignored", problem=True)
            return Audio(pcm[:len(pcm) - len(pcm) % 2])
        if kind == "played":
            return PlaybackDone(str(message.get("name", ""))[:80])
        if kind == "cleared":
            return Cleared()
        if kind == "stop":
            return Stopped("the owner hung up")
        return Unknown(str(kind)[:40], tuple(sorted(str(k)[:40] for k in message)[:10]))

    def chunker(self, sample_rate: int) -> Chunker:
        return PcmChunker(sample_rate * 2 * BROWSER_CHUNK_MS // 1000)

    def play_audio(self, pcm: bytes) -> str:
        return json.dumps({"event": "play", "pcm": base64.b64encode(pcm).decode()})

    def playback_marker(self, name: str) -> str:
        return json.dumps({"event": "mark", "name": name})

    def clear_audio(self) -> str:
        return '{"event": "clear"}'

    def hang_up(self) -> list[str]:
        return ['{"event": "hangup"}']
