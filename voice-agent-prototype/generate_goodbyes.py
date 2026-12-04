"""Pre-synthesize the fixed spoken clips (greeting, nudges, goodbyes) in the agent's own voice.

    python generate_goodbyes.py                      # for the voice TTS_BACKEND selects
    TTS_BACKEND=sarvam python generate_goodbyes.py   # Bulbul's set, in voice_agent/assets/sarvam/
    python generate_goodbyes.py --takes 3            # keep the clearest of 3 takes per clip
    python generate_goodbyes.py --missing            # only clips this voice does not have yet

Run once per voice, and again after changing the voice (SARVAM_TTS_SPEAKER, _PACE, _PAUSES,
_TEMPERATURE) or the phrases in voice_agent/goodbye.py. This is the only time these clips
touch the TTS; at call time they are played from memory. voice.json, written next to the
clips, records the voice, and the agent warns at startup if the configured voice differs.

Bulbul says the same text a little differently each time, and sometimes blurs "Trana". With
--takes, each clip is recorded several times, Whisper (on Groq) transcribes every take, and
the take closest to the text is kept.
"""

import argparse
import asyncio
import wave

from voice_agent.config import load_settings
from voice_agent.goodbye import GOODBYES, _trim_silence, clip_path, stamp_clips, voice_dir, write_clip
from voice_agent.style import NUDGE_TEXTS
from voice_agent.tts_backend import make_tts
from exotel_app import NUDGE, PROMPTS  # the texts the agent speaks from cached clips

CLIP_RATE = 24000  # the local speaker's rate; the phone path converts to 8 kHz once, at startup


async def record(tts, language: str, text: str, takes: int, groq) -> tuple[bytes, str]:
    """The clearest of `takes` recordings of `text`, and a note on how it was chosen."""
    if takes == 1:
        return _trim_silence(b"".join([c async for c in tts.synthesize(text, language=language)]), CLIP_RATE), ""
    from voice_sampler import cer, transcribe

    best = None
    for _ in range(takes):
        pcm = _trim_silence(b"".join([c async for c in tts.synthesize(text, language=language)]), CLIP_RATE)
        heard = await asyncio.to_thread(transcribe, groq, pcm, language, CLIP_RATE)
        score = (cer(text, heard), len(pcm))  # ties: the shorter take
        if best is None or score < best[0]:
            best = (score, pcm, heard)
    return best[1], f"best of {takes}, character error {best[0][0]:.2f}, Whisper heard {best[2]!r}"


async def run(takes: int, missing: bool = False) -> list:
    settings = load_settings()
    groq = None
    if takes > 1:
        from groq import Groq

        groq = Groq(api_key=settings.groq_api_key)
    voice = settings.tts_backend
    voice_dir(voice).mkdir(parents=True, exist_ok=True)
    written = []
    async with make_tts(settings, sample_rate=CLIP_RATE) as tts:
        print(f"Recording the fixed clips with {tts.label}...")
        jobs = [(voice_dir(voice) / spoken.name, "en", text) for spoken, text in (PROMPTS["agent"], NUDGE)]
        nudge = NUDGE[0]
        jobs += [(voice_dir(voice) / f"{nudge.stem}_{language}{nudge.suffix}", language, text)
                 for language, text in NUDGE_TEXTS.items()]
        jobs += [(clip_path(language, voice), language, text) for language, text in GOODBYES.items()]
        for path, language, text in jobs:
            if missing and path.exists():
                continue
            pcm, note = await record(tts, language, text, takes, groq)
            write_clip(path, pcm, CLIP_RATE)
            written.append((path, text, note))
        stamp_clips(voice, tts.label)
    return written


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--takes", type=int, default=1, help="record each clip N times, keep the clearest")
    parser.add_argument("--missing", action="store_true", help="skip clips this voice already has")
    args = parser.parse_args()
    for path, text, note in asyncio.run(run(max(1, args.takes), args.missing)):
        with wave.open(str(path), "rb") as w:
            seconds = w.getnframes() / w.getframerate()
        print(f"  {path}  {seconds:.2f} s  {text}" + (f"\n      {note}" if note else ""))


if __name__ == "__main__":
    main()
