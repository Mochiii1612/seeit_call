"""Cached goodbye clips, played when the caller hangs up.

The exit path must stay instant and free, so it never calls Groq or the TTS. The
clips are synthesized once, ahead of time, by generate_goodbyes.py, in the agent's own
voice. Hanging up is then just playing PCM that is already in memory.

Each TTS backend has its own set, so a call never switches voice at the goodbye:
voice_agent/assets/ for Cartesia, voice_agent/assets/sarvam/ for Bulbul (recorded in .env's
voice, priya). A dashboard employee speaks in the Bulbul voice its owner picked, and its
nudges and goodbyes come from that voice's own set, voice_agent/assets/sarvam/<speaker>/
(generate_goodbyes.py --speaker), when there is one; a named Cartesia voice (voice_agent/tts.py
CARTESIA_VOICES) likewise from voice_agent/assets/cartesia/<name>/ (generate_goodbyes.py
--cartesia <name>): clip_set_for() says which set a voice uses. The set in use otherwise follows TTS_BACKEND. Rerun generate_goodbyes.py after changing a voice or GOODBYES, or the
goodbye will be spoken in the old voice or say the old words. It writes voice.json next to
the clips, naming the voice that recorded them, so the agent can warn at startup when the
configured voice (speaker, pace, pauses) no longer matches.
"""

import json
import logging
import wave
from functools import lru_cache
from pathlib import Path

import numpy as np

from voice_agent.config import configured_tts_backend

logger = logging.getLogger(__name__)

ASSET_DIR = Path(__file__).parent / "assets"

GOODBYES = {
    "en": "Okay, goodbye! Have a great day.",
    "hi": "ठीक है, अलविदा! आपका दिन शुभ हो।",
    "te": "సరే, బై! మీ రోజు బాగుండాలి.",
    "ta": "சரி, பை! உங்க நாள் நல்லா இருக்கட்டும்.",
    "kn": "ಸರಿ, ಬೈ! ನಿಮ್ಮ ದಿನ ಚೆನ್ನಾಗಿರಲಿ.",  # needs native-speaker review
    "ml": "ശരി, ബൈ! നല്ലൊരു ദിവസം ആകട്ടെ.",  # needs native-speaker review
}
FALLBACK_LANGUAGE = "en"


def voice_dir(voice: str) -> Path:
    """Where `voice`'s cached clips live: the greeting and the goodbyes. `voice` is a clip set:
    "cartesia", "sarvam", "sarvam/<speaker>" for one Bulbul speaker's own set, or
    "cartesia/<name>" for one named Cartesia voice's."""
    return ASSET_DIR if voice == "cartesia" else ASSET_DIR / voice


FULL_CARTESIA_SET = "divya"  # the Cartesia voice whose lines are recorded in every language


def speaker_set(speaker: str, backend: str = "sarvam") -> str:
    """The clip set recorded for one Bulbul speaker, or one named Cartesia voice (it may not
    exist yet)."""
    return f"{backend}/{speaker}"


def clip_set_for(voice) -> tuple[str, bool]:
    """(the clip set a call in `voice` plays its nudges and goodbyes from, whether that set was
    recorded in exactly this voice). A Bulbul voice uses its speaker's own set when that set's
    voice.json names this voice; otherwise the shared Bulbul set, which may be another speaker
    (False: the call changes voice at a nudge or the goodbye; generate_goodbyes.py --speaker)."""
    if voice.backend == "cartesia":
        from voice_agent.tts_backend import make_tts
        from voice_agent.config import Settings

        label = make_tts(Settings("", "", ""), voice=voice).label
        if voice.speaker and clips_voice(own := speaker_set(voice.speaker, "cartesia")) == label:
            return own, True
        # A voice with no set of its own borrows Divya's, the one with every line in all six languages
        # (the shared set has only a few); LIVE_LINES then speaks its goodbye and nudges in its own voice.
        if clips_voice(full := speaker_set(FULL_CARTESIA_SET, "cartesia")):
            return full, False
        return "cartesia", clips_voice("cartesia") == label
    if voice.backend != "sarvam":
        return voice.backend, True
    from voice_agent.tts_sarvam import SarvamTTS

    label = SarvamTTS("", voice.speaker, pace=voice.pace, temperature=voice.temperature, pauses=voice.pauses).label
    own = speaker_set(voice.speaker)
    if clips_voice(own) == label:
        return own, True
    return "sarvam", clips_voice("sarvam") == label


def stamp_clips(voice: str, label: str) -> None:
    """Record which TTS voice (its label) recorded `voice`'s clips."""
    (voice_dir(voice) / "voice.json").write_text(json.dumps({"label": label}) + "\n")


def clips_voice(voice: str | None = None) -> str | None:
    """The label of the TTS voice that recorded the clips, or None if unknown."""
    try:
        return json.loads((voice_dir(voice or configured_tts_backend()) / "voice.json").read_text())["label"]
    except (OSError, ValueError, KeyError):
        return None


def clip_path(language: str, voice: str | None = None) -> Path:
    return voice_dir(voice or configured_tts_backend()) / f"goodbye_{language}.wav"


def call_back_path(language: str, voice: str | None = None) -> Path:
    """The call-back line (style.CALL_BACK) in `voice`'s clips: what a caller hears when a paid
    service has stopped serving the agent (voice_agent/failures.py). It must be a clip, not
    the live TTS: the TTS may be what has stopped."""
    return voice_dir(voice or configured_tts_backend()) / f"call_back_{language}.wav"


def busy_path(language: str, voice: str | None = None) -> Path:
    """The busy line (style.BUSY) in `voice`'s clips: what a caller hears when the business has
    no credit left (CREDITS=1), before the call ends."""
    return voice_dir(voice or configured_tts_backend()) / f"busy_{language}.wav"


@lru_cache(maxsize=None)
def load_busy(language: str, sample_rate: int, voice: str | None = None) -> bytes | None:
    """16-bit mono PCM for the busy line in `language` and `voice`, or None until
    generate_goodbyes.py --busy has recorded it. Never raises."""
    path = busy_path(language, voice)
    return _load_clip(path, sample_rate, "Busy clip") if path.exists() else None


def closed_path(language: str, voice: str | None = None) -> Path:
    """The closed line (style.CLOSED) in `voice`'s clips: what a caller hears when the number's
    employee is paused or cannot be found (voice_agent/routing.py, Picked.closed)."""
    return voice_dir(voice or configured_tts_backend()) / f"closed_{language}.wav"


@lru_cache(maxsize=None)
def load_closed(language: str, sample_rate: int, voice: str | None = None) -> bytes | None:
    """16-bit mono PCM for the closed line in `language` and `voice`, or None until
    generate_goodbyes.py --missing has recorded it. Never raises."""
    path = closed_path(language, voice)
    return _load_clip(path, sample_rate, "Closed clip") if path.exists() else None


def pick_language(stt_language: str | None, phrase_language: str | None) -> str:
    """Choose which goodbye to play.

    Sarvam's detected language wins when it is one of the Indian languages. Otherwise the language
    of the matched hang-up phrase decides, because romanized "band karo" is often
    detected as en-IN, and short utterances are sometimes misdetected as a neighbouring
    language (mr-IN and ta-IN both showed up in live testing). English is the fallback.
    """
    detected = (stt_language or "").split("-")[0]
    if detected in GOODBYES and detected != FALLBACK_LANGUAGE:
        return detected
    if phrase_language in GOODBYES:
        return phrase_language
    return FALLBACK_LANGUAGE


@lru_cache(maxsize=None)
def load_goodbye(language: str, sample_rate: int, voice: str | None = None) -> bytes | None:
    """16-bit mono PCM for `language`'s goodbye in `voice` (default: TTS_BACKEND's), or None
    if there is no usable clip.

    Never raises: a missing or mismatched clip must not stop the call from ending.
    """
    return _load_clip(clip_path(language, voice), sample_rate, "Goodbye clip")


@lru_cache(maxsize=None)
def load_call_back(language: str, sample_rate: int, voice: str | None = None) -> bytes | None:
    """16-bit mono PCM for the call-back line in `language` and `voice`, or None if there is no
    usable clip (generate_goodbyes.py records them). Never raises, and says nothing when the
    clip is simply missing: the agent warns once at startup instead."""
    path = call_back_path(language, voice)
    return _load_clip(path, sample_rate, "Call-back clip") if path.exists() else None


def _load_clip(path: Path, sample_rate: int, what: str) -> bytes | None:
    try:
        with wave.open(str(path), "rb") as w:
            fmt = (w.getnchannels(), w.getsampwidth(), w.getframerate())
            if fmt != (1, 2, sample_rate):
                logger.warning(
                    "%s %s is %s (channels, bytes/sample, Hz), speaker needs (1, 2, %d); "
                    "rerun generate_goodbyes.py", what, path, fmt, sample_rate,
                )
                return None
            return w.readframes(w.getnframes())
    except (OSError, EOFError, wave.Error) as e:
        logger.warning("%s %s unavailable (%s); run generate_goodbyes.py", what, path, e)
        return None


def preload_goodbyes(sample_rate: int) -> list[str]:
    """Load every clip into memory now, so hanging up touches neither network nor disk.

    Returns the languages that have no usable clip.
    """
    return [language for language in GOODBYES if load_goodbye(language, sample_rate) is None]


def _trim_silence(pcm: bytes, sample_rate: int, threshold: int = 300, pad_ms: int = 40) -> bytes:
    """Cut leading and trailing near-silence, so the goodbye starts and ends promptly."""
    samples = np.frombuffer(pcm, dtype=np.int16)
    loud = np.flatnonzero(np.abs(samples) > threshold)
    if loud.size == 0:
        return pcm
    pad = sample_rate * pad_ms // 1000
    start, end = max(0, loud[0] - pad), min(samples.size, loud[-1] + pad)
    return samples[start:end].tobytes()


def write_clip(path: Path, pcm: bytes, sample_rate: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sample_rate)
        w.writeframes(pcm)
