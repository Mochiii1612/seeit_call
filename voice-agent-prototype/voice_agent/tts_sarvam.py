"""Text-to-speech via Sarvam Bulbul, streamed over a websocket: the alternate backend.

Same interface as CartesiaTTS (voice_agent/tts.py), so the pipeline can use either one;
voice_agent/tts_backend.py picks between them from TTS_BACKEND in .env.

    async with SarvamTTS(api_key) as tts:
        async for pcm_chunk in tts.synthesize("नमस्ते!", language="hi"):
            ...

Protocol: https://docs.sarvam.ai/api-reference-docs/text-to-speech/stream. The parts the
docs leave open were checked against the live API on 19 Sep 2026:
  * one config message per connection; sending it again switches language mid-connection
  * text arrives in "text" messages; "flush" ends an utterance, and the server answers
    each flush with {"type": "event", "data": {"event_type": "final"}}
  * output_audio_codec "linear16" is raw 16-bit mono PCM (content_type audio/pcm), with no
    WAV header, at speech_sample_rate. 8000 is supported, so the phone path resamples nothing.
  * the server drops a connection after about a minute idle, so a ping keeps it open
    between turns; otherwise the reconnect would land inside a reply's latency
  * there is no cancel message, so a synthesis abandoned half-way closes the socket, and the
    rest of its audio cannot leak into the next reply

Pacing (measured on the server, 19 Sep 2026). Bulbul restarts its prosody wherever it
starts synthesizing a new piece of text, and it pauses 300-800 ms at commas and full stops
even when given a whole reply at once. So:
  * text goes out in as few pieces as possible: the first whole sentence(s) as soon as they
    reach FIRST_SEND_CHARS, then the rest of the reply together. Groq finishes a whole reply
    within ~0.1 s of its first token, long before the first sentence has been spoken, so
    waiting costs nothing audible. Word-by-word sending made a seam every ~50 characters.
  * the audio passes through SilenceShaper (voice_agent/silence.py): the ~300 ms of silence
    Bulbul puts before speech is cut to 40 ms, and pauses are compressed toward Cartesia's
    range (never over 400 ms).
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import re
from collections.abc import AsyncIterator, Callable

from websockets.asyncio.client import ClientConnection, connect
from websockets.protocol import State

from voice_agent.silence import PAUSE_STYLES, SilenceShaper

logger = logging.getLogger(__name__)

MODEL = "bulbul:v3"
SARVAM_TTS_URL = "wss://api.sarvam.ai/text-to-speech/ws"
SAMPLE_RATE = 24000  # Bulbul v3's native rate; the phone path asks for 8000
DEFAULT_SPEAKER = "priya"  # provisional female voice, the counterpart of Cartesia's default
PACE_RANGE = (0.5, 2.0)  # bulbul:v3; 1.0 is Bulbul's own speed
TEMPERATURE_RANGE = (0.01, 1.0)  # bulbul:v3; higher is more expressive, Sarvam's default is 0.6
KEEPALIVE_S = 20.0
CLOSE_TIMEOUT_S = 1.0  # for Sarvam's half of a closing handshake; websockets waits 10 s by default
FIRST_SEND_CHARS = 30  # Bulbul's smallest buffer: whole sentences this long start speech
MORE_SEND_CHARS = 250  # later text waits for the end of the reply unless this much piles up
_SENTENCE_END = re.compile(r"[.!?…।॥]+\s+")
# Symbols after the last sentence end of a piece, like the closing quote in 'చదవడు!”'.
# Bulbul makes them a segment of their own and rejects it: "Text must contain at least one
# character from the allowed languages" (code 400), with the end of the reply lost. Four
# joke replies on the 20 Sep call ended that way. Mid-text ('?” అని') they play fine.
_AFTER_LAST_END = re.compile(r"(?<=[.!?…।॥])(?:\s*[^\w\s]+)+(?=\s*$)")

# The pipeline passes Cartesia-style codes ("hi"); Bulbul wants a region ("hi-IN").
LANGUAGE_CODES = {"en": "en-IN", "hi": "hi-IN", "te": "te-IN", "ta": "ta-IN",
                  "kn": "kn-IN", "ml": "ml-IN"}
DEFAULT_LANGUAGE = "en-IN"


class SarvamTTSError(RuntimeError):
    """Error reported by the Sarvam TTS service."""


async def _single(text: str) -> AsyncIterator[str]:
    yield text


class SarvamTTS:
    """Usage:
        async with SarvamTTS(api_key, speaker) as tts:
            async for pcm_chunk in tts.synthesize("Hello!", language="en"):
                ...
    """

    def __init__(
        self,
        api_key: str,
        speaker: str = DEFAULT_SPEAKER,
        *,
        model: str = MODEL,
        sample_rate: int = SAMPLE_RATE,
        min_buffer_size: int = FIRST_SEND_CHARS,
        shape_silence: bool = True,
        pace: float = 1.0,
        temperature: float | None = None,
        pauses: str = "tight",
    ) -> None:
        self._api_key = api_key
        self.speaker = speaker
        self.model = model
        self.sample_rate = sample_rate
        # Characters Sarvam collects before it starts synthesizing streamed text (30-200).
        self.min_buffer_size = min_buffer_size
        self.shape_silence = shape_silence
        if not PACE_RANGE[0] <= pace <= PACE_RANGE[1]:
            raise ValueError(f"pace {pace} is outside Bulbul's {PACE_RANGE[0]}-{PACE_RANGE[1]}")
        if temperature is not None and not TEMPERATURE_RANGE[0] <= temperature <= TEMPERATURE_RANGE[1]:
            raise ValueError(f"temperature {temperature} is outside {TEMPERATURE_RANGE[0]}-{TEMPERATURE_RANGE[1]}")
        if pauses not in PAUSE_STYLES:
            raise ValueError(f"pauses {pauses!r} is not one of {', '.join(PAUSE_STYLES)}")
        self.pace = pace
        self.temperature = temperature
        self.pauses = pauses
        self.last_silence_removed_ms = 0  # for the call log
        # Characters sent to Bulbul by this instance (one per call): what Sarvam bills, for the
        # call's cost (voice_agent/call_cost.py). Recorded clips are not sent, so not counted.
        self.characters_sent = 0
        self._ws: ClientConnection | None = None
        self._language: str | None = None  # language of the config the open socket has
        self._keepalive: asyncio.Task | None = None

    @property
    def label(self) -> str:
        extra = "" if self.temperature is None else f" temperature {self.temperature:g}"
        return f"Sarvam {self.model} speaker {self.speaker} pace {self.pace:g}{extra}, {self.pauses} pauses"

    async def __aenter__(self) -> "SarvamTTS":
        await self._ensure_connected(DEFAULT_LANGUAGE)
        return self

    async def __aexit__(self, *exc) -> None:
        await self._drop()

    async def _drop(self) -> None:
        if (ws := self._detach()) is not None:
            await ws.close()  # at most CLOSE_TIMEOUT_S

    def _detach(self) -> ClientConnection | None:
        """Forget the socket at once, so that the next synthesis opens a new one."""
        if self._keepalive is not None:
            self._keepalive.cancel()
            self._keepalive = None
        ws, self._ws, self._language = self._ws, None, None
        return ws

    def _abandon(self) -> None:
        """A synthesis stopped half-way (the caller interrupted the reply): drop its socket at
        once, without a closing handshake. Its unread audio fills websockets' receive buffer
        (16 messages), the client stops reading the socket, and so it never reads Sarvam's
        answer to a close frame: close() waited out websockets' default timeout of 10 s, and
        the next reply waited behind it (5 Dec 2026, calls 71ef0361 and da6ed36c)."""
        if (ws := self._detach()) is not None:
            ws.transport.abort()

    async def _ensure_connected(self, language: str) -> ClientConnection:
        if self._ws is None or self._ws.state is not State.OPEN:
            await self._drop()
            self._ws = await connect(
                f"{SARVAM_TTS_URL}?model={self.model}&send_completion_event=true",
                additional_headers={"Api-Subscription-Key": self._api_key},
                close_timeout=CLOSE_TIMEOUT_S,
            )
            self._keepalive = asyncio.create_task(self._ping_forever(self._ws))
        if language != self._language:
            await self._ws.send(json.dumps({"type": "config", "data": {
                "language_code": language,
                "speaker": self.speaker,
                "model": self.model,
                "speech_sample_rate": str(self.sample_rate),
                "output_audio_codec": "linear16",
                "min_buffer_size": self.min_buffer_size,
                "pace": self.pace,
                **({} if self.temperature is None else {"temperature": self.temperature}),
            }}))
            self._language = language
        return self._ws

    @staticmethod
    async def _ping_forever(ws: ClientConnection) -> None:
        try:
            while True:
                await asyncio.sleep(KEEPALIVE_S)
                await ws.send(json.dumps({"type": "ping"}))
        except Exception:  # the socket closed; the next synthesis reconnects
            return

    def synthesize(self, text: str, language: str | None = None) -> AsyncIterator[bytes]:
        """Yield PCM chunks for `text` as Bulbul generates them.

        `language` is "en", "hi", "te", "ta", "kn" or "ml" (as for Cartesia) or a full code like "hi-IN";
        if omitted, Indian English. One synthesis at a time per SarvamTTS instance.
        """
        return self.synthesize_stream(_single(text), language)

    async def synthesize_stream(self, text_chunks: AsyncIterator[str], language: str | None = None) -> AsyncIterator[bytes]:
        """Like synthesize(), but for text that is still being produced (e.g. LLM tokens).

        The first whole sentence(s) go out as soon as they are long enough, the rest of the
        reply together at the end (see the module docstring for why). The audio has its
        leading silence cut and its long pauses shortened.
        """
        code = LANGUAGE_CODES.get(language or "", language or DEFAULT_LANGUAGE)
        ws = await self._ensure_connected(code)
        shaper = SilenceShaper(self.sample_rate, **PAUSE_STYLES[self.pauses]) if self.shape_silence else None
        sender = asyncio.create_task(self._send_text(ws, text_chunks, self._count))
        recv: asyncio.Task | None = None
        done = False
        try:
            while not done:
                if sender.done():
                    if not sender.result():
                        done = True  # no text at all: nothing was sent, nothing will come back
                        return
                    raw = await ws.recv()
                else:
                    recv = asyncio.create_task(ws.recv())
                    await asyncio.wait({recv, sender}, return_when=asyncio.FIRST_COMPLETED)
                    if not recv.done() and not sender.result():  # result() re-raises a send failure
                        done = True
                        return
                    raw = await recv
                    recv = None

                msg = json.loads(raw)
                kind, data = msg.get("type"), msg.get("data") or {}
                if kind == "audio":
                    pcm = base64.b64decode(data["audio"])
                    if shaper is not None:
                        pcm = shaper.feed(pcm)
                    if pcm:
                        yield pcm
                elif kind == "event" and data.get("event_type") == "final":
                    done = True
                    if shaper is not None:
                        self.last_silence_removed_ms = shaper.dropped_ms
                        if tail := shaper.flush():
                            yield tail
                elif kind == "error":
                    raise SarvamTTSError(f"{data.get('message')} (code {data.get('code')})")
                # anything else (e.g. a reply to our ping) is ignored
        finally:
            if recv is not None:
                recv.cancel()
            if not sender.done():
                sender.cancel()
            if not done:
                # Stopped mid-utterance and there is no cancel message: drop the socket so the
                # rest of this audio cannot arrive as the start of the next reply.
                self._abandon()

    def _count(self, text: str) -> None:
        self.characters_sent += len(text)

    @staticmethod
    async def _send_text(ws: ClientConnection, text_chunks: AsyncIterator[str],
                         sent: Callable[[str], None] | None = None) -> bool:
        """Send the reply in as few pieces as possible, then flush. False if there was no text.

        First piece: whole sentences, once they add up to FIRST_SEND_CHARS. After that, text
        waits for the end of the reply, unless MORE_SEND_CHARS pile up (a slow LLM), when
        whole sentences go out; a run-on with no full stop at all is cut at a space.
        """

        async def send(text: str) -> bool:
            text = _AFTER_LAST_END.sub("", text)
            if not any(c.isalnum() for c in text):
                return False  # nothing speakable; Bulbul would reject it
            await ws.send(json.dumps({"type": "text", "data": {"text": text}}))
            if sent is not None:
                sent(text)
            return True

        pending = ""
        sent_any = False
        async for chunk in text_chunks:
            pending += chunk
            limit = MORE_SEND_CHARS if sent_any else FIRST_SEND_CHARS
            ends = [m.end() for m in _SENTENCE_END.finditer(pending)]
            cut = ends[-1] if ends else 0
            if not cut and len(pending) >= MORE_SEND_CHARS:
                cut = pending.rfind(" ") + 1
            if cut and len(pending[:cut].strip()) >= limit:
                sent_any |= await send(pending[:cut])
                pending = pending[cut:]
        if pending.strip():
            sent_any |= await send(pending)
        if sent_any:
            await ws.send(json.dumps({"type": "flush"}))
        return sent_any
