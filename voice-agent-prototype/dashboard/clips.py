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
the dashboard writes, the agent's user reads, nobody else sees in. An employee's folder is made
750 and takes the setgid bit (so group trana for its clips) from that parent: the kernel passes
it down. The dashboard never sets the bit itself: its unit has RestrictSUIDSGID=yes, which
refuses any chmod or mkdir that asks for setgid with EPERM. Setting it by hand failed every
Go live on 9 Dec 2026, after Bulbul had already been paid for the audio.

The folder is made before Bulbul is asked, so a folder that can't be written costs nothing.
When a recording fails, the owner is told why (Sarvam out of credit, key refused, voice not
available, busy, no answer, not saved on our side), and the failure is logged (usage_log
ok = false) but not counted against the workspace's daily limit (dashboard/usage.py).
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import wave
from pathlib import Path

import numpy as np

log = logging.getLogger(__name__)

CLIP_RATE = 24000  # what the agent plays a recorded greeting at (exotel_app.PROMPT_RATE)
MAX_TEXT = 300
TIMEOUT_S = 30


NOT_USED = " No AI action was used."
NOT_SAVED = ("Couldn't save its greeting on our server. This is a problem on our side, not with your account."
             + NOT_USED)


class ClipError(RuntimeError):
    """The greeting could not be recorded; the message says why, in words for the owner."""


class EmptyClip(RuntimeError):
    """Bulbul answered, with less than 0.1 s of audio."""


def http_status(exc: BaseException) -> int | None:
    """The HTTP status of a refused request: a websocket handshake Sarvam turned down
    (websockets' InvalidStatus), or the code in a SarvamTTSError ("... (code 402)")."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    if isinstance(status, int):
        return status
    found = re.search(r"\(code (\d{3})\)|HTTP (\d{3})", str(exc))
    return int(found.group(1) or found.group(2)) if found else None


def explain(exc: BaseException, speaker: str) -> str:
    """What the owner is told when Bulbul fails: the reason, and whether trying again helps.
    Sarvam's codes (docs.sarvam.ai, errors): 402 insufficient_quota_error, 403
    invalid_api_key_error, 429 rate_limit_exceeded_error."""
    status, text = http_status(exc), str(exc).lower()
    head = "Couldn't record its greeting: "
    if isinstance(exc, EmptyClip):
        return head + "the voice service (Sarvam) sent back no audio. Try again in a minute." + NOT_USED
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return head + f"the voice service (Sarvam) didn't answer within {TIMEOUT_S} seconds. Try again in a minute." + NOT_USED
    if status == 402 or any(w in text for w in ("insufficient_quota", "credit", "balance", "quota")):
        return (head + "our voice service account (Sarvam) is out of credit. Trying again won't help until it's"
                " topped up." + NOT_USED)
    if status in (401, 403) or any(w in text for w in ("api key", "api_key", "subscription key")):
        return (head + "the voice service (Sarvam) refused our API key. This is on our side; trying again won't"
                " help until it's fixed." + NOT_USED)
    if "speaker" in text or "voice" in text:
        return (head + f"the voice \u201c{speaker.title()}\u201d isn't available from the voice service (Sarvam)."
                " Pick another voice under Voice & language." + NOT_USED)
    if status == 429 or "rate limit" in text or "rate_limit" in text:
        return head + "the voice service (Sarvam) is busy. Try again in a minute." + NOT_USED
    if status is not None and status >= 500:
        return head + "the voice service (Sarvam) had an error on its side. Try again in a minute." + NOT_USED
    if status is not None and 400 <= status < 500:
        message = re.sub(r"\s*\(code \d{3}\)\s*$", "", str(exc)).strip()[:160]
        return head + f"the voice service (Sarvam) turned down the opening line ({message}). Try rewording it." + NOT_USED
    if isinstance(exc, OSError):
        return head + "couldn't reach the voice service (Sarvam). Try again in a minute." + NOT_USED
    return head + f"something went wrong ({type(exc).__name__}). Try again in a minute." + NOT_USED


def describe(exc: BaseException) -> str:
    """For the log: the type, the HTTP status if any, and Sarvam's message (never the key: it
    travels in a header, which neither carries)."""
    status = http_status(exc)
    return f"{type(exc).__name__}{f' HTTP {status}' if status else ''}: {str(exc)[:200]}"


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


def make_folder(folder: Path) -> None:
    """An employee's clip folder, 750, writable by us; the setgid bit comes from the parent (see
    the module docstring: asking for it here is refused on the server)."""
    folder.mkdir(mode=0o750, parents=True, exist_ok=True)
    if not os.access(folder, os.W_OK | os.X_OK):
        raise PermissionError(f"can't write to {folder}")


def write_wav(path: Path, pcm: bytes) -> None:
    """Written whole or not at all (a reader never sees half a file), readable by the group."""
    make_folder(path.parent)
    tmp = path.with_suffix(".tmp")
    try:
        with wave.open(str(tmp), "wb") as w:
            w.setnchannels(1)
            w.setsampwidth(2)
            w.setframerate(CLIP_RATE)
            w.writeframes(pcm)
        os.chmod(tmp, 0o640)
        os.replace(tmp, path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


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
        are off. LimitReached past the workspace's daily limit; ClipError, saying why, if the
        recording fails (logged as failed, not counted against the limit)."""
        found = self.paths(employee_id, settings)
        if found is None:
            return ""
        path, stored = found
        if path.exists():
            return stored
        try:
            make_folder(path.parent)  # before anything is paid for
        except OSError as exc:
            log.warning("greeting clip for %s: its folder can't be written, nothing asked of Sarvam: %s",
                        employee_id, describe(exc))
            raise ClipError(NOT_SAVED) from None
        if meter is not None:
            await meter.check()
        text, language, speaker = settings["greeting"][:MAX_TEXT], settings["languages"][0], settings["voice"]["speaker"]

        async def failed() -> None:
            if meter is not None:
                await meter.record("greeting", model=self.speaker.model, characters=len(text), ok=False)

        try:
            pcm = await self.speaker.speak(text, language, speaker)
            if len(pcm) < CLIP_RATE // 5:  # under 0.1 s: nothing was said
                raise EmptyClip("the recording came back empty")
        except Exception as exc:  # noqa: BLE001 - the owner gets the reason in words, the log the details
            log.warning("greeting clip for %s failed at Sarvam (%s, %s, %d characters): %s", employee_id, speaker,
                        language, len(text), describe(exc))
            await failed()
            raise ClipError(explain(exc, speaker)) from None
        try:
            write_wav(path, pcm)
        except OSError as exc:
            log.warning("greeting clip for %s recorded by Sarvam but not saved: %s", employee_id, describe(exc))
            await failed()
            raise ClipError(NOT_SAVED) from None
        if meter is not None:
            await meter.record("greeting", model=self.speaker.model, characters=len(text))
        log.info("greeting clip recorded for %s (%s, %s, %.1f s)", employee_id, speaker, language,
                 len(pcm) / 2 / CLIP_RATE)
        return stored
