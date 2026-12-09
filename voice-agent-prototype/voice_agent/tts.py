"""Text-to-speech via Cartesia Sonic-3.6, streamed over a websocket.

The websocket stays open across utterances, saving ~150 ms of connection setup
per reply. Audio out: raw 16-bit mono PCM (pcm_s16le) at SAMPLE_RATE.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import time
import urllib.parse
import urllib.request
import uuid
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

from websockets.asyncio.client import ClientConnection, connect
from websockets.protocol import State

if TYPE_CHECKING:
    from voice_agent.audio import SpeakerPlayer

logger = logging.getLogger(__name__)

MODEL = "sonic-3.6"
CARTESIA_VERSION = "2026-08-14"
CARTESIA_TTS_URL = f"wss://api.cartesia.ai/tts/websocket?cartesia_version={CARTESIA_VERSION}"
CARTESIA_VOICES_URL = "https://api.cartesia.ai/voices"
SAMPLE_RATE = 24000

# Provisional: "Meera", friendly Hindi female. Replace once a voice is picked.
DEFAULT_VOICE_ID = "a81fccdc-5595-4dfc-ae76-4de6a515b8a2"


class CartesiaTTSError(RuntimeError):
    """Error reported by the Cartesia TTS service."""


def list_voices(api_key: str, language: str | None = None) -> list[dict]:
    """Return Cartesia voices, optionally filtered by language code (e.g. "hi", "te", "en")."""
    voices: list[dict] = []
    params: dict[str, str | int] = {"limit": 100}
    if language:
        params["language"] = language
    while True:
        req = urllib.request.Request(
            f"{CARTESIA_VOICES_URL}?{urllib.parse.urlencode(params)}",
            headers={"Authorization": f"Bearer {api_key}", "Cartesia-Version": CARTESIA_VERSION},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            page = json.load(resp)
        voices.extend(page["data"])
        if not page.get("has_more"):
            return voices
        params["starting_after"] = page["next_page"]


async def _single(text: str) -> AsyncIterator[str]:
    yield text


class CartesiaTTS:
    """Usage:
        async with CartesiaTTS(api_key, voice_id) as tts:
            async for pcm_chunk in tts.synthesize("Hello!", language="en"):
                ...
    """

    def __init__(self, api_key: str, voice_id: str, *, model: str = MODEL, sample_rate: int = SAMPLE_RATE) -> None:
        self._api_key = api_key
        self._voice_id = voice_id
        self._model = model
        self.sample_rate = sample_rate
        self.characters_sent = 0  # what Cartesia bills, for the call's cost (voice_agent/call_cost.py)
        self._ws: ClientConnection | None = None

    @property
    def label(self) -> str:
        return f"Cartesia {self._model} voice {self._voice_id[:8]}"

    @property
    def model(self) -> str:
        return self._model

    async def __aenter__(self) -> "CartesiaTTS":
        await self._ensure_connected()
        return self

    async def __aexit__(self, *exc) -> None:
        if self._ws is not None:
            await self._ws.close()
            self._ws = None

    async def _ensure_connected(self) -> ClientConnection:
        # Cartesia closes idle sockets, so reconnect if the old one is gone.
        if self._ws is None or self._ws.state is not State.OPEN:
            self._ws = await connect(CARTESIA_TTS_URL, additional_headers={"X-API-Key": self._api_key})
        return self._ws

    def synthesize(self, text: str, language: str | None = None) -> AsyncIterator[bytes]:
        """Yield PCM chunks for `text` as Cartesia generates them.

        `language` is a Cartesia language code ("hi", "te", "en", ...); if omitted,
        Cartesia uses its default. One synthesis at a time per CartesiaTTS instance.
        """
        return self.synthesize_stream(_single(text), language)

    async def synthesize_stream(self, text_chunks: AsyncIterator[str], language: str | None = None) -> AsyncIterator[bytes]:
        """Like synthesize(), but for text that is still being produced (e.g. LLM tokens).

        Text is forwarded to Cartesia word by word as it arrives (Cartesia
        "continuations"), so audio can start before the full text exists. The chunks
        must concatenate into the full text, spaces included.
        """
        ws = await self._ensure_connected()
        context_id = str(uuid.uuid4())
        sender = asyncio.create_task(self._send_text(ws, context_id, text_chunks, language))
        recv: asyncio.Task | None = None
        done = False
        try:
            while not done:
                if sender.done():
                    if not sender.result():
                        return  # No text at all, so nothing to synthesize
                    raw = await ws.recv()
                else:
                    # Wait for audio while text is still being sent; stop if sending fails.
                    recv = asyncio.create_task(ws.recv())
                    await asyncio.wait({recv, sender}, return_when=asyncio.FIRST_COMPLETED)
                    if not recv.done() and not sender.result():  # result() re-raises a send failure
                        return
                    raw = await recv
                    recv = None

                msg = json.loads(raw)
                if msg.get("context_id") not in (None, context_id):
                    continue  # Leftovers from an earlier, cancelled synthesis
                if msg["type"] == "error":
                    raise CartesiaTTSError(f"{msg.get('title')}: {msg.get('message')} (status {msg.get('status_code')})")
                if msg["type"] == "chunk":
                    yield base64.b64decode(msg["data"])
                done = bool(msg.get("done"))
        finally:
            if recv is not None:
                recv.cancel()
            if not sender.done():
                sender.cancel()
            if not done and ws.state is State.OPEN:
                # Stopped early: tell Cartesia to stop generating this context.
                await ws.send(json.dumps({"context_id": context_id, "cancel": True}))

    async def _send_text(
        self, ws: ClientConnection, context_id: str, text_chunks: AsyncIterator[str], language: str | None
    ) -> bool:
        """Forward text at word boundaries. Returns False if there was no text to send.

        The most recent piece is held back until more text arrives, so the last
        request sent can carry continue=false, as Cartesia requires.
        """

        async def send(transcript: str, more_coming: bool) -> None:
            request = {
                "model_id": self._model,
                "transcript": transcript,
                "voice": {"mode": "id", "id": self._voice_id},
                "output_format": {"container": "raw", "encoding": "pcm_s16le", "sample_rate": self.sample_rate},
                "context_id": context_id,
                "continue": more_coming,
            }
            if language:
                request["language"] = language
            await ws.send(json.dumps(request))
            self.characters_sent += len(transcript)

        held = ""  # Complete words waiting to be sent
        partial = ""  # Text after the last whitespace (possibly a half-streamed word)
        sent_any = False
        async for chunk in text_chunks:
            partial += chunk
            cut = max(partial.rfind(" "), partial.rfind("\n")) + 1
            if cut:
                if held:
                    await send(held, more_coming=True)
                    sent_any = True
                held, partial = partial[:cut], partial[cut:]

        final = held + partial
        if not sent_any and not final.strip():
            return False
        await send(final, more_coming=False)
        return True

    async def speak(self, text: str, speaker: SpeakerPlayer, language: str | None = None) -> None:
        """Stream `text` to the speaker, playing each chunk as it arrives. Returns when playback ends."""
        start = time.perf_counter()
        first_audio_at = None
        num_bytes = 0
        async for chunk in self.synthesize(text, language):
            if first_audio_at is None:
                first_audio_at = time.perf_counter()
            num_bytes += len(chunk)
            speaker.play(chunk)
        synthesized_at = time.perf_counter()
        await speaker.wait_until_done()
        if first_audio_at is not None:
            logger.info(
                "TTS: first audio %.0f ms, synthesis done %.0f ms, playback done %.0f ms, %.2f s of audio",
                (first_audio_at - start) * 1000,
                (synthesized_at - start) * 1000,
                (time.perf_counter() - start) * 1000,
                num_bytes / 2 / self.sample_rate,
            )
