"""Standalone check for the cached goodbye clips. No network needed.

    python test_goodbye.py

Covers which language's goodbye is chosen, that the shipped clips are usable by the
speaker, and that a missing or mismatched clip never stops the call from ending.
"""

import asyncio
import sys
import tempfile
import wave
from pathlib import Path

import main
from voice_agent import goodbye
from voice_agent.exit_intent import detect_exit_intent
from voice_agent.stt import STTEvent
from voice_agent.tts import SAMPLE_RATE

failures = 0


def check(label: str, ok: bool, detail: str = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{('  ' + detail) if detail else ''}")


# (Sarvam's detected language, the matched phrase's language, expected goodbye)
PICKS = [
    ("en-IN", "en", "en", "English all round"),
    ("hi-IN", "hi", "hi", "Hindi all round"),
    ("te-IN", "te", "te", "Telugu all round"),
    ("hi-IN", "en", "hi", "Hinglish 'cut the call karo': detected Hindi wins"),
    ("en-IN", "hi", "hi", "romanized 'band karo' detected as English: phrase wins"),
    ("en-IN", "te", "te", "romanized 'aapev' detected as English: phrase wins"),
    ("mr-IN", "hi", "hi", "misdetected Marathi: phrase wins"),
    ("ta-IN", "", "ta", "Tamil caller, loanword phrase 'call cut': Tamil"),
    ("te-IN", "", "te", "Telugu caller, loanword phrase: Telugu"),
    ("en-IN", "", "en", "English caller, loanword phrase: English"),
    ("kn-IN", "en", "kn", "Kannada caller, English 'cut the call': Kannada"),
    ("ml-IN", "", "ml", "Malayalam caller, loanword phrase: Malayalam"),
    ("bn-IN", "en", "en", "misdetected Bengali, English phrase: English"),
    (None, None, "en", "nothing known: fallback"),
]


class FakeSpeaker:
    sample_rate = SAMPLE_RATE

    def __init__(self) -> None:
        self.played = b""

    def play(self, chunk: bytes) -> None:
        self.played += chunk

    async def wait_until_started(self) -> float:
        return 0.0

    async def wait_until_done(self) -> None:
        pass


def main_() -> None:
    print("which goodbye is played")
    for detected, phrase, expected, note in PICKS:
        got = goodbye.pick_language(detected, phrase)
        check(f"{note:<58} -> {got}", got == expected, "" if got == expected else f"expected {expected}")

    print("\nshipped clips")
    for language, text in goodbye.GOODBYES.items():
        clip = goodbye.load_goodbye(language, SAMPLE_RATE)
        seconds = len(clip) / 2 / SAMPLE_RATE if clip else 0
        check(f"{language}: loads at {SAMPLE_RATE} Hz, {seconds:.2f} s", clip is not None and 0.5 < seconds < 4, text)
    check("preload finds every clip", goodbye.preload_goodbyes(SAMPLE_RATE) == [])

    print("\nbroken clips never block hanging up")
    with tempfile.TemporaryDirectory() as tmp:
        original = goodbye.ASSET_DIR
        goodbye.ASSET_DIR = Path(tmp)
        goodbye.load_goodbye.cache_clear()
        goodbye.clip_path("hi").parent.mkdir(parents=True, exist_ok=True)  # the voice's own folder
        try:
            check("missing file -> None, no exception", goodbye.load_goodbye("en", SAMPLE_RATE) is None)
            with wave.open(str(goodbye.clip_path("hi")), "wb") as w:
                w.setnchannels(1), w.setsampwidth(2), w.setframerate(16000), w.writeframes(b"\x00" * 3200)
            check("wrong sample rate -> None, no exception", goodbye.load_goodbye("hi", SAMPLE_RATE) is None)
            goodbye.clip_path("te").write_bytes(b"not a wav file")
            check("corrupt file -> None, no exception", goodbye.load_goodbye("te", SAMPLE_RATE) is None)

            # The real exit-path function, with no usable clip: must still return cleanly.
            speaker, timeline = FakeSpeaker(), main.Timeline()
            transcript = STTEvent("final", 0, "cut the call", "en-IN")
            asyncio.run(main.play_goodbye(transcript, detect_exit_intent(transcript.text), speaker, timeline))
            check("play_goodbye without a clip still ends the call", main.CALL_ENDED in timeline.marks
                  and not speaker.played)
        finally:
            goodbye.ASSET_DIR = original
            goodbye.load_goodbye.cache_clear()

    print("\nexit path plays the right clip")
    speaker, timeline = FakeSpeaker(), main.Timeline()
    transcript = STTEvent("final", 0, "ठीक है अब call काट दो।", "hi-IN")
    asyncio.run(main.play_goodbye(transcript, detect_exit_intent(transcript.text), speaker, timeline))
    check("Hindi hang-up plays the Hindi clip, byte for byte",
          speaker.played == goodbye.load_goodbye("hi", SAMPLE_RATE))

    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main_()
