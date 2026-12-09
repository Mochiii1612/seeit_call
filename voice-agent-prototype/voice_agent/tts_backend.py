"""Picks the text-to-speech backend from config: TTS_BACKEND=cartesia (default) or sarvam, or
the employee's own voice (a Bulbul speaker, or a named Cartesia voice).

Both classes have the same interface (async context manager, synthesize, synthesize_stream,
sample_rate, label), so nothing else in the pipeline knows which one is speaking.
"""

from dataclasses import dataclass

from voice_agent.config import Settings


@dataclass(frozen=True)
class VoiceConfig:
    """How one agent sounds. The API keys are not part of it: they belong to the platform."""

    backend: str = "cartesia"  # "cartesia" or "sarvam"
    speaker: str = "priya"  # Bulbul speaker (sarvam); a CARTESIA_VOICES name (cartesia), or "" for an id
    pace: float = 1.0  # Bulbul (sarvam)
    temperature: float | None = None  # Bulbul (sarvam); None: Sarvam's default
    pauses: str = "tight"  # both, voice_agent/silence.py; Cartesia also takes "off"
    cartesia_voice_id: str | None = None  # None: DEFAULT_VOICE_ID in voice_agent/tts.py


def voice_from(settings: Settings) -> VoiceConfig:
    """The voice .env describes (TTS_BACKEND, SARVAM_TTS_*, CARTESIA_TTS_PAUSES)."""
    if settings.tts_backend == "cartesia":
        return VoiceConfig(backend="cartesia", speaker="", pauses=settings.cartesia_tts_pauses)
    return VoiceConfig(backend=settings.tts_backend, speaker=settings.sarvam_tts_speaker,
                       pace=settings.sarvam_tts_pace, temperature=settings.sarvam_tts_temperature,
                       pauses=settings.sarvam_tts_pauses)


def cartesia_voice(settings: Settings, name: str) -> VoiceConfig:
    """A named Cartesia voice (voice_agent/tts.py CARTESIA_VOICES), as a dashboard employee has it.
    KeyError for a name that is not one."""
    from voice_agent.tts import CARTESIA_VOICES

    return VoiceConfig(backend="cartesia", speaker=name, cartesia_voice_id=CARTESIA_VOICES[name],
                       pauses=settings.cartesia_tts_pauses)


def make_tts(settings: Settings, *, sample_rate: int | None = None, voice: VoiceConfig | None = None):
    """A CartesiaTTS or SarvamTTS, not yet connected. `sample_rate` defaults to the backend's own.

    `voice` is the agent's voice; without one, the voice in `settings` (.env) is used. The API
    keys always come from `settings`.
    """
    voice = voice or voice_from(settings)
    if voice.backend == "sarvam":
        from voice_agent.tts_sarvam import SAMPLE_RATE, SarvamTTS

        return SarvamTTS(settings.sarvam_api_key, voice.speaker,
                         sample_rate=sample_rate or SAMPLE_RATE, pace=voice.pace,
                         temperature=voice.temperature, pauses=voice.pauses)

    from voice_agent.tts import DEFAULT_VOICE_ID, SAMPLE_RATE, CartesiaTTS

    return CartesiaTTS(settings.cartesia_api_key, voice.cartesia_voice_id or DEFAULT_VOICE_ID,
                       sample_rate=sample_rate or SAMPLE_RATE, pauses=voice.pauses)
