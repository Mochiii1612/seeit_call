"""Picks the text-to-speech backend from config: TTS_BACKEND=cartesia (default) or sarvam.

Both classes have the same interface (async context manager, synthesize, synthesize_stream,
sample_rate, label), so nothing else in the pipeline knows which one is speaking.
"""

from voice_agent.config import Settings


def make_tts(settings: Settings, *, sample_rate: int | None = None):
    """A CartesiaTTS or SarvamTTS, not yet connected. `sample_rate` defaults to the backend's own."""
    if settings.tts_backend == "sarvam":
        from voice_agent.tts_sarvam import SAMPLE_RATE, SarvamTTS

        return SarvamTTS(settings.sarvam_api_key, settings.sarvam_tts_speaker,
                         sample_rate=sample_rate or SAMPLE_RATE, pace=settings.sarvam_tts_pace,
                         temperature=settings.sarvam_tts_temperature, pauses=settings.sarvam_tts_pauses)

    from voice_agent.tts import DEFAULT_VOICE_ID, SAMPLE_RATE, CartesiaTTS

    return CartesiaTTS(settings.cartesia_api_key, DEFAULT_VOICE_ID, sample_rate=sample_rate or SAMPLE_RATE)
