"""Greeting clips: an employee's opening line, recorded when it goes live, for the phone agent to
play the moment a call connects (it never synthesizes one on a call: voice_agent/routing.py).

    recorder = Recorder(make_speaker("sarvam", api_key), Path("/opt/callvilo-clips"))
    clip = await recorder.clip_for(employee_id, settings, meter)   # what employee_versions.greeting_clip holds

A clip is named after what it says, in which language and voice (a hash), so publishing again
with the same opening line and voice reuses it: only a new line or voice is paid for. It goes
in CLIPS_DIR/<employee id>/<hash>_sarvam.wav, as the agent reads recorded clips: 16-bit mono
24 kHz WAV (exotel_app.recorded_clip). The version stores the path with "{backend}" for
"sarvam" (voice_agent/employee_db.py), so an agent speaking with another TTS backend finds no
clip and falls back rather than greet in a different voice.

GREETING_CLIPS:
  off     no clip: the version's greeting_clip is "" (routing answers with the EMPLOYEE fallback)
  fake    a short two-tone chime, no request (a laptop and the tests); refused in production
  sarvam  Bulbul v3, the voice the employee was given (paid, ₹30 per 10,000 characters)

On the server the folder is /opt/callvilo-clips, callvilo:trana 2750 (deploy/dashboard_setup.sh):
the dashboard writes, the agent's user reads, nobody else sees in.
"""

from __future__ import annotations

import hashlib
import logging
import os
import wave
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

CLIP_RATE = 24000  # what the agent plays a recorded greeting at (exotel_app.PROMPT_RATE)
MAX_TEXT = 300
TIMEOUT_S = 30


class ClipError(RuntimeError):
    """The greeting could not be recorded; the owner is told to try again."""


class FakeSpeaker:
    mode = "fake"
    model = "fake"

    async def speak(self, text: str, language: str, speaker: str) -> bytes:
        t = np.arange(int(CLIP_RATE * 0.25)) / CLIP_RATE
        envelope = np.minimum(1, np.minimum(t, t[::-1]) * 40)
        beep = lambda f: np.rint(6000 * envelope * np.sin(2 * np.pi * f * t)).astype("<i2").tobytes()  # noqa: E731
        return beep(660) + bytes(2 * CLIP_RATE // 10) + beep(880)


class SarvamSpeaker:
    mode = "sarvam"
    model = "bulbul:v3"

    def __init__(self, api_key: str) -> None:
        self._api_key = api_key

    async def speak(self, text: str, language: str, speaker: str) -> bytes:
        import asyncio

        from voice_agent.goodbye import _trim_silence
        from voice_agent.tts_sarvam import SarvamTTS

        async def run() -> bytes:
            async with SarvamTTS(self._api_key, speaker, sample_rate=CLIP_RATE) as tts:
                return b"".join([chunk async for chunk in tts.synthesize(text, language=language)])

        pcm = await asyncio.wait_for(run(), TIMEOUT_S)
        return _trim_silence(pcm, CLIP_RATE)


def make_speaker(mode: str, api_key: str = ""):
    """Who records greetings, as GREETING_CLIPS names; None for off."""
    if mode == "off":
        return None
    if mode == "fake":
        return FakeSpeaker()
    if mode == "sarvam":
        if not api_key:
            raise ValueError("GREETING_CLIPS=sarvam needs SARVAM_API_KEY")
        return SarvamSpeaker(api_key)
    raise ValueError("GREETING_CLIPS must be off, fake or sarvam")


def clip_key(model: str, speaker: str, language: str, text: str) -> str:
    return hashlib.sha256(f"{model}\n{speaker}\n{language}\n{text}".encode()).hexdigest()[:20]


def write_wav(path: Path, pcm: bytes) -> None:
    """Written whole or not at all (a reader never sees half a file), readable by the group."""
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o2750)
    tmp = path.with_suffix(".tmp")
    with wave.open(str(tmp), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(CLIP_RATE)
        w.writeframes(pcm)
    os.chmod(tmp, 0o640)
    os.replace(tmp, path)


class Recorder:
    def __init__(self, speaker, clips_dir: Path) -> None:
        self.speaker = speaker  # None: GREETING_CLIPS=off
        self.clips_dir = Path(clips_dir)

    @property
    def mode(self) -> str:
        return self.speaker.mode if self.speaker else "off"

    def paths(self, employee_id, settings: dict) -> tuple[Path, str] | None:
        """(the file, what the version stores) for this greeting; None when clips are off."""
        if self.speaker is None:
            return None
        text = settings["greeting"][:MAX_TEXT]
        key = clip_key(self.speaker.model, settings["voice"]["speaker"], settings["languages"][0], text)
        folder = self.clips_dir / str(employee_id)
        return folder / f"{key}_sarvam.wav", str(folder / f"{key}_{{backend}}.wav")

    async def clip_for(self, employee_id, settings: dict, meter=None) -> str:
        """The clip the version should name, recording it first if it is new; "" when clips
        are off. LimitReached past the workspace's daily limit, ClipError if recording fails."""
        found = self.paths(employee_id, settings)
        if found is None:
            return ""
        path, stored = found
        if path.exists():
            return stored
        if meter is not None:
            await meter.check()
        text, language, speaker = settings["greeting"][:MAX_TEXT], settings["languages"][0], settings["voice"]["speaker"]
        try:
            pcm = await self.speaker.speak(text, language, speaker)
            if len(pcm) < CLIP_RATE // 5:  # under 0.1 s: nothing was said
                raise ClipError("the recording came back empty")
            write_wav(path, pcm)
        except Exception as exc:  # noqa: BLE001 - the owner gets a message, the log the reason
            log.warning("greeting clip for %s failed: %s: %s", employee_id, type(exc).__name__, str(exc)[:200])
            if meter is not None:
                await meter.record("greeting", model=self.speaker.model, characters=len(text), ok=False)
            raise ClipError("Couldn't record its greeting just now. Try again in a minute.") from None
        if meter is not None:
            await meter.record("greeting", model=self.speaker.model, characters=len(text))
        log.info("greeting clip recorded for %s (%s, %s, %.1f s)", employee_id, speaker, language,
                 len(pcm) / 2 / CLIP_RATE)
        return stored
