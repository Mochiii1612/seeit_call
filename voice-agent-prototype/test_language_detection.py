"""Why did short utterances come back as Bengali, and can anything fix it?

    python test_language_detection.py

On the second real call, Sarvam labelled five short fragments bn-IN and transcribed them
as garbage, while every longer utterance came back correctly as en-IN. Short answers
("yes", "okay", "haan") are most of a real phone call, so this matters.

This replays the caller's own recorded audio — the stretch where the flapping happened —
through Sarvam under several configurations, at real-time pace, in one session each, the
way a live call works. Then it replays the short fragments on their own, to separate
"short audio is hard" from "the session drifted".
"""

import asyncio
import sys
import wave
from pathlib import Path

import numpy as np

from voice_agent.config import load_settings
from voice_agent.stt import SarvamSTT

RATE = 8000
FRAME = RATE * 2 * 20 // 1000
RECORDING = sorted(Path("recordings/exotel").glob("*47db1ea6*_in.wav"))
OFFSET = 1.17  # the recording starts at the first inbound packet, at this call time

# Sarvam's own turns from the call log: (speech_start, speech_end, what it reported)
TURNS = [
    (11.11, 11.86, "en-IN", "Okay."),
    (12.88, 16.05, "en-IN", "Hello, can you hear me? This is not okay."),
    (18.33, 19.83, "bn-IN", "এরকম কার্যকার।"),
    (24.93, 25.84, "bn-IN", "Okay."),
    (26.93, 28.30, "bn-IN", "চিন্তা তো কর।"),
    (29.62, 30.55, "bn-IN", "Hello."),
    (31.81, 32.80, "bn-IN", "হলেও।"),
]

HINT = ("A phone call with an Indian customer. The caller speaks English, Hindi and Telugu, "
        "often mixing them. Short replies like yes, no, okay, haan, sari are common.")

CONFIGS = [
    ("auto (what the call used)", {"language_code": "auto"}),
    ("auto + context hint", {"language_code": "auto", "prompt": HINT}),
    ("fixed en-IN", {"language_code": "en-IN"}),
    ("fixed hi-IN", {"language_code": "hi-IN"}),
]


def load_audio() -> np.ndarray:
    if not RECORDING:
        sys.exit("no recording found; run this from the project root after the call")
    with wave.open(str(RECORDING[0]), "rb") as w:
        assert w.getframerate() == RATE
        return np.frombuffer(w.readframes(w.getnframes()), dtype="<i2")


def slice_call(audio: np.ndarray, start: float, end: float) -> bytes:
    a, b = int((start - OFFSET) * RATE), int((end - OFFSET) * RATE)
    return audio[max(0, a) : b].tobytes()


async def transcribe(pcm: bytes, label: str, **params) -> list[tuple[str, str]]:
    """Stream PCM to Sarvam at real-time pace; return every (language, text) final."""
    settings = load_settings()
    stt = SarvamSTT(settings.sarvam_api_key, sample_rate=RATE, silence_duration_ms=700, **params)
    finals: list[tuple[str, str]] = []

    async def frames():
        for i in range(0, len(pcm) - FRAME, FRAME):
            yield pcm[i : i + FRAME]
            await asyncio.sleep(0.02)
        await asyncio.sleep(1.2)  # let the last turn close

    try:
        async for event in stt.stream(frames()):
            if event.kind == "final" and event.text.strip():
                finals.append((event.language or "?", event.text.strip()))
    except Exception as exc:  # noqa: BLE001
        print(f"    {label}: STT error {type(exc).__name__}: {exc}")
    return finals


async def main() -> None:
    audio = load_audio()
    window = slice_call(audio, 8.0, 36.0)  # the stretch containing all seven turns
    print(f"replaying {len(window) / 2 / RATE:.1f} s of the caller's own audio (call time 8-36 s)")
    print(f"the live call reported: {sum(1 for *_, lang, _ in [(0, *t[2:]) for t in TURNS] if lang == 'bn-IN')}"
          f" of {len(TURNS)} turns as Bengali\n")

    for label, params in CONFIGS:
        finals = await transcribe(window, label, **params)
        languages = [lang for lang, _ in finals]
        bengali = sum(1 for lang in languages if lang.startswith("bn"))
        print(f"{label}: {len(finals)} finals, {bengali} Bengali")
        for lang, text in finals:
            mark = "  <-- bn" if lang.startswith("bn") else ""
            print(f"    [{lang}] {text!r}{mark}")
        print()

    print("the same short fragments on their own, one session each (auto):")
    for start, end, was_lang, was_text in TURNS:
        pcm = slice_call(audio, start - 0.3, end + 0.5)
        finals = await transcribe(pcm, "isolated", language_code="auto")
        got = ", ".join(f"[{lang}] {text!r}" for lang, text in finals) or "(nothing)"
        print(f"    {end - start:4.2f} s  live: [{was_lang}] {was_text!r}")
        print(f"              alone: {got}")


if __name__ == "__main__":
    asyncio.run(main())
