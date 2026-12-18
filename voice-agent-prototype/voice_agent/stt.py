"""Speech-to-text via Sarvam's realtime streaming websocket API.

Uses the /speech-to-text-realtime/ws endpoint, which emits partial transcripts
while the user is speaking and a final transcript when server-side VAD detects
the end of an utterance. Audio in: 16 kHz mono 16-bit PCM (linear16).

Notes from testing (Sep 2026):
- `mode` (e.g. codemix) applies to final transcripts only. With language_code="auto",
  partials are often romanized or even English translations, and get replaced by
  the final. Treat partials as a "user is speaking" signal, not as the transcript.
- The realtime endpoint accepts "saaras:v3-realtime" and "saaras:v4". v4 keeps
  English words in Latin script in codemix finals; v3 transliterates them into
  the native script (e.g. "meeting" -> "मीटिंग").
"""

import asyncio
import base64
import json
import logging
import re
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Literal
from urllib.parse import urlencode

from websockets.asyncio.client import connect

logger = logging.getLogger(__name__)

SARVAM_STT_URL = "wss://api.sarvam.ai/speech-to-text-realtime/ws"
# Keyterms (saaras:v4 only): words the recogniser is biased towards, for the whole session, such
# as the places a business serves. Sarvam's limits: 50 terms of at most 64 characters each.
MAX_KEYTERMS = 50
MAX_KEYTERM_CHARS = 64


def keyterm_list(terms) -> list[str]:
    """`terms` as Sarvam takes them: tidied, each once (case aside), at most MAX_KEYTERMS of at
    most MAX_KEYTERM_CHARS characters; empty ones dropped."""
    out: list[str] = []
    seen: set[str] = set()
    for term in terms or ():
        term = " ".join(str(term).split())[:MAX_KEYTERM_CHARS].strip()
        if term and term.casefold() not in seen:
            seen.add(term.casefold())
            out.append(term)
    return out[:MAX_KEYTERMS]


# Words a business name often ends with that a caller leaves off: "Power Astra Solar" is
# "Power Astra" on the phone, and that short form is the one Sarvam needs to know.
GENERIC_NAME_WORDS = {"solar", "solars", "pvt", "ltd", "private", "limited",
                      "company", "co", "enterprises", "enterprise", "services", "solutions", "systems",
                      "technologies", "tech", "india", "and", "&"}


_WEB_ADDRESS = re.compile(r"https?://|\bwww\.|\b[\w-]+\.(?:com|in|net|org|co|io|tech|info|biz|online|store|shop)\b",
                          re.IGNORECASE)


def web_address(text: str) -> bool:
    """True if `text` holds a web address ("powerastrasolar.com"): not a name callers say. On 18 Dec
    2026 a business named "powerastrasolar.com -" was a keyterm, and Sarvam wrote a caller's first
    words as "powerastrasolar.com"."""
    return bool(_WEB_ADDRESS.search(text or ""))


def keyterms_for(business: str, areas) -> list[str]:
    """What Sarvam listens for on an employee's calls (STT_KEYTERMS): the business's name, and
    its short form without the trade words at its end, then the areas it serves. On 10 Dec
    20:54 a caller's "Power Astra" in Telugu came back as "forest", and the agent said it was
    no forest business."""
    name = " ".join(str(business or "").split())
    if web_address(name):
        name = ""
    names = [name] if name else []
    short = name.split()
    while len(short) > 1 and short[-1].lower().strip(".,") in GENERIC_NAME_WORDS:
        short.pop()
    if name and len(short) < len(name.split()) and len(" ".join(short)) >= 4:
        names.append(" ".join(short))
    return keyterm_list(names + list(areas or ()))


class SarvamSTTError(RuntimeError):
    """Fatal error reported by the Sarvam STT service."""


@dataclass(frozen=True)
class STTEvent:
    kind: Literal["partial", "final", "speech_start", "speech_end"]
    utterance_idx: int
    text: str = ""
    language: str | None = None  # Only populated when language_code="auto"


class SarvamSTT:
    def __init__(
        self,
        api_key: str,
        *,
        model: str = "saaras:v4",
        mode: str = "codemix",
        language_code: str = "auto",
        sample_rate: int = 16000,
        silence_duration_ms: int | None = None,
        prompt: str | None = None,
        keyterms=(),
    ) -> None:
        self._api_key = api_key
        self.model = model
        self.mode = mode
        # How long the speaker must stay quiet before Sarvam ends the utterance.
        # None leaves Sarvam's default (1000 ms). This is the single largest
        # component of voice-to-voice latency, but lowering it too far cuts
        # people off mid-sentence -- see README for measurements.
        self.silence_duration_ms = silence_duration_ms
        self.sample_rate = sample_rate
        # Audio sent to Sarvam (16-bit PCM): what it bills, per second, for the call's cost
        # (voice_agent/call_cost.py).
        self.audio_bytes = 0
        self._params = {
            "model": model,
            "mode": mode,
            "language_code": language_code,
            "sample_rate": str(sample_rate),
            "encoding": "linear16",
        }
        if silence_duration_ms is not None:
            self._params["silence_duration_ms"] = str(silence_duration_ms)
        # A context hint. Sarvam documents it only as a "context hint", so whether it
        # steers language detection is something to measure, not assume.
        self.prompt = prompt
        if prompt:
            self._params["prompt"] = prompt
        # Sent as a JSON array in the URL, as Sarvam asks (not comma-separated). None: not sent.
        self.keyterms = keyterm_list(keyterms)
        if self.keyterms:
            if model != "saaras:v4":
                raise ValueError(f"keyterms need saaras:v4, not {model}")
            self._params["keyterms"] = json.dumps(self.keyterms, ensure_ascii=False)

    async def stream(self, audio_chunks: AsyncIterator[bytes]) -> AsyncIterator[STTEvent]:
        """Send PCM chunks to Sarvam and yield transcript/VAD events as they arrive.

        Runs until `audio_chunks` is exhausted and the server ends the session,
        or until the consumer stops iterating.
        """
        url = f"{SARVAM_STT_URL}?{urlencode(self._params)}"
        async with connect(url, additional_headers={"Api-Subscription-Key": self._api_key}) as ws:
            sender = asyncio.create_task(self._send_audio(ws, audio_chunks))
            try:
                async for raw in ws:
                    msg = json.loads(raw)
                    event_type = msg.get("event")

                    if event_type == "transcript.partial":
                        yield STTEvent("partial", msg["utterance_idx"], msg.get("text", ""), msg.get("language"))
                    elif event_type == "transcript.final":
                        yield STTEvent("final", msg["utterance_idx"], msg.get("text", ""), msg.get("language"))
                    elif event_type == "vad.speech_start":
                        yield STTEvent("speech_start", msg["utterance_idx"])
                    elif event_type == "vad.speech_end":
                        yield STTEvent("speech_end", msg["utterance_idx"])
                    elif event_type == "session.begin":
                        logger.info("Sarvam STT session started: %s", msg.get("config"))
                    elif event_type == "session.end":
                        break
                    elif event_type == "error":
                        if msg.get("is_fatal"):
                            raise SarvamSTTError(f"{msg.get('code')}: {msg.get('message')}")
                        logger.warning("Sarvam STT non-fatal error: %s", msg)
            finally:
                if not sender.done():
                    sender.cancel()
                try:
                    # Re-raises any exception from the audio source (e.g. mic failure).
                    await sender
                except asyncio.CancelledError:
                    pass

    @property
    def audio_seconds(self) -> float:
        return self.audio_bytes / (2 * self.sample_rate)

    async def _send_audio(self, ws, audio_chunks: AsyncIterator[bytes]) -> None:
        try:
            async for chunk in audio_chunks:
                self.audio_bytes += len(chunk)
                await ws.send(json.dumps({"event": "audio_input", "audio": base64.b64encode(chunk).decode("ascii")}))
            await ws.send(json.dumps({"event": "end"}))
        except Exception:
            # Close the socket so the receive loop in stream() stops waiting.
            await ws.close()
            raise
