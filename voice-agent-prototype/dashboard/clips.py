"""Greeting clips: an employee's opening line, recorded when it goes live, for the phone agent to
play the moment a call connects (it never synthesizes one on a call: voice_agent/routing.py).

    recorder = Recorder(make_speaker("sarvam", api_key), Path("/opt/callvilo-clips"))
    clip = await recorder.clip_for(employee_id, settings, meter)   # what employee_versions.greeting_clip holds

A clip is named after what it says, in which language and voice (a hash), so publishing again
with the same opening line and voice reuses it: only a new line or voice is paid for. It goes
in CLIPS_DIR/<employee id>/<hash>_<backend>.wav (sarvam, or cartesia for a Cartesia voice), as
the agent reads recorded clips: 16-bit mono 24 kHz WAV (exotel_app.recorded_clip). The version
stores the path with "{backend}" for the backend (voice_agent/employee_db.py), so an agent
speaking with another TTS backend finds no clip and falls back rather than greet in a
different voice.

An employee with a Cartesia voice (dashboard/catalogue.py, backend "cartesia") has its greeting
recorded by Cartesia with the dashboard's CARTESIA_API_KEY, in the pauses the agent speaks it
with (CARTESIA_TTS_PAUSES' default, tight). Without that key its greeting can't be recorded,
and the owner is told so; nothing is paid for.

GREETING_CLIPS:
  off     no clip: the version's greeting_clip is "" (routing answers with the EMPLOYEE fallback)
  fake    a short two-tone chime, no request (a laptop and the tests); refused in production
  sarvam  the voice the employee was given: Bulbul v3 (paid, ₹30 per 10,000 characters), or
          Cartesia sonic-3.6 for a Cartesia voice (paid, 1 credit a character)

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
    """The HTTP status of a refused request: a websocket handshake Sarvam or Cartesia turned
    down (websockets' InvalidStatus), the code in a SarvamTTSError ("... (code 402)"), or a
    CartesiaTTSError's status_code ("... (status 402)")."""
    for status in (getattr(getattr(exc, "response", None), "status_code", None), getattr(exc, "status_code", None)):
        if isinstance(status, int):
            return status
    found = re.search(r"\(code (\d{3})\)|\(status (\d{3})\)|HTTP (\d{3})", str(exc))
    return int(found.group(1) or found.group(2) or found.group(3)) if found else None


def explain(exc: BaseException, speaker: str, provider: str = "Sarvam") -> str:
    """What the owner is told when the voice service fails: the reason, and whether trying
    again helps. Sarvam's codes (docs.sarvam.ai, errors): 402 insufficient_quota_error, 403
    invalid_api_key_error, 429 rate_limit_exceeded_error; Cartesia's 402 says "credits limit"."""
    status, text = http_status(exc), str(exc).lower()
    head = "Couldn't record its greeting: "
    if isinstance(exc, EmptyClip):
        return head + f"the voice service ({provider}) sent back no audio. Try again in a minute." + NOT_USED
    if isinstance(exc, (asyncio.TimeoutError, TimeoutError)):
        return head + f"the voice service ({provider}) didn't answer within {TIMEOUT_S} seconds. Try again in a minute." + NOT_USED
    if status == 402 or any(w in text for w in ("insufficient_quota", "credit", "balance", "quota")):
        return (head + f"our voice service account ({provider}) is out of credit. Trying again won't help until it's"
                " topped up." + NOT_USED)
    if status in (401, 403) or any(w in text for w in ("api key", "api_key", "subscription key")):
        return (head + f"the voice service ({provider}) refused our API key. This is on our side; trying again won't"
                " help until it's fixed." + NOT_USED)
    if "speaker" in text or "voice" in text:
        return (head + f"the voice \u201c{speaker.title()}\u201d isn't available from the voice service ({provider})."
                " Pick another voice under Voice & language." + NOT_USED)
    if status == 429 or "rate limit" in text or "rate_limit" in text:
        return head + f"the voice service ({provider}) is busy. Try again in a minute." + NOT_USED
    if status is not None and status >= 500:
        return head + f"the voice service ({provider}) had an error on its side. Try again in a minute." + NOT_USED
    if status is not None and 400 <= status < 500:
        message = re.sub(r"\s*\(code \d{3}\)\s*$", "", str(exc)).strip()[:160]
        return head + f"the voice service ({provider}) turned down the opening line ({message}). Try rewording it." + NOT_USED
    if isinstance(exc, OSError):
        return head + f"couldn't reach the voice service ({provider}). Try again in a minute." + NOT_USED
    return head + f"something went wrong ({type(exc).__name__}). Try again in a minute." + NOT_USED


def describe(exc: BaseException) -> str:
    """For the log: the type, the HTTP status if any, and Sarvam's message (never the key: it
    travels in a header, which neither carries)."""
    status = http_status(exc) or getattr(exc, "status_code", None)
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


class CartesiaSpeaker:
    mode = "sarvam"  # GREETING_CLIPS' mode: recording for real
    model = "sonic-3.6"
    provider = "Cartesia"

    def __init__(self, api_key: str) -> None:
        self._api_key = api_key

    async def speak(self, text: str, language: str, speaker: str) -> bytes:
        from voice_agent.goodbye import _trim_silence
        from voice_agent.tts import CARTESIA_VOICES, CartesiaTTS

        if speaker not in CARTESIA_VOICES:
            raise ValueError(f"voice {speaker!r} is not a Cartesia voice")

        async def run() -> bytes:
            # The agent's default pauses (CARTESIA_TTS_PAUSES, tight), so the greeting matches the call.
            async with CartesiaTTS(self._api_key, CARTESIA_VOICES[speaker], sample_rate=CLIP_RATE,
                                   pauses="tight") as tts:
                return b"".join([chunk async for chunk in tts.synthesize(text, language=language)])

        pcm = await asyncio.wait_for(run(), TIMEOUT_S)
        return _trim_silence(pcm, CLIP_RATE)


def make_cartesia_speaker(mode: str, api_key: str = ""):
    """Who records greetings in a Cartesia voice: None when clips are off or there is no key
    (then such a greeting is refused, saying why), the fake chime on a laptop."""
    if mode == "fake":
        return FakeSpeaker()
    return CartesiaSpeaker(api_key) if mode == "sarvam" and api_key else None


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


NO_CARTESIA = ("Couldn't record its greeting: the Cartesia voice isn't set up on our side yet. Pick another"
               " voice under Voice & language, or try again later." + NOT_USED)


def backend_of(settings: dict) -> str:
    return "cartesia" if (settings.get("voice") or {}).get("backend") == "cartesia" else "sarvam"


class Recorder:
    def __init__(self, speaker, clips_dir: Path, cartesia=None) -> None:
        self.speaker = speaker  # None: GREETING_CLIPS=off
        # Who records a Cartesia voice's greeting: the fake chime stands in for it too.
        self.cartesia = cartesia if cartesia is not None else (speaker if isinstance(speaker, FakeSpeaker) else None)
        self.clips_dir = Path(clips_dir)

    @property
    def mode(self) -> str:
        return self.speaker.mode if self.speaker else "off"

    def speaker_for(self, settings: dict):
        return self.cartesia if backend_of(settings) == "cartesia" else self.speaker

    def paths(self, employee_id, settings: dict) -> tuple[Path, str] | None:
        """(the file, what the version stores) for this greeting; None when clips are off.
        ClipError for a Cartesia voice when there is no one to record it."""
        if self.speaker is None:
            return None
        speaker, backend = self.speaker_for(settings), backend_of(settings)
        if speaker is None:
            raise ClipError(NO_CARTESIA)
        text = settings["greeting"][:MAX_TEXT]
        key = clip_key(speaker.model, settings["voice"]["speaker"], settings["languages"][0], text)
        folder = self.clips_dir / str(employee_id)
        return folder / f"{key}_{backend}.wav", str(folder / f"{key}_{{backend}}.wav")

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
        who = self.speaker_for(settings)
        provider = getattr(who, "provider", "Sarvam")

        async def failed() -> None:
            if meter is not None:
                await meter.record("greeting", model=who.model, characters=len(text), ok=False)

        try:
            pcm = await who.speak(text, language, speaker)
            if len(pcm) < CLIP_RATE // 5:  # under 0.1 s: nothing was said
                raise EmptyClip("the recording came back empty")
        except Exception as exc:  # noqa: BLE001 - the owner gets the reason in words, the log the details
            log.warning("greeting clip for %s failed at %s (%s, %s, %d characters): %s", employee_id, provider,
                        speaker, language, len(text), describe(exc))
            await failed()
            raise ClipError(explain(exc, speaker, provider)) from None
        try:
            write_wav(path, pcm)
        except OSError as exc:
            log.warning("greeting clip for %s recorded by %s but not saved: %s", employee_id, provider, describe(exc))
            await failed()
            raise ClipError(NOT_SAVED) from None
        if meter is not None:
            await meter.record("greeting", model=who.model, characters=len(text))
        log.info("greeting clip recorded for %s (%s, %s, %.1f s)", employee_id, speaker, language,
                 len(pcm) / 2 / CLIP_RATE)
        return stored
