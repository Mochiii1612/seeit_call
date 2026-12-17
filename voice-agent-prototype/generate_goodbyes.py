"""Pre-synthesize the fixed spoken clips (greeting, nudges, goodbyes, and the call-back line a
call ends with when a paid service has stopped serving the agent) in the agent's own voice.

    python generate_goodbyes.py                      # for the voice TTS_BACKEND selects
    TTS_BACKEND=sarvam python generate_goodbyes.py   # Bulbul's set, in voice_agent/assets/sarvam/
    python generate_goodbyes.py --takes 3            # keep the clearest of 3 takes per clip
    python generate_goodbyes.py --missing            # only clips this voice does not have yet
                                                     # (e.g. the busy line, style.BUSY, added for credits,
                                                     # or the closed line, style.CLOSED, for paused numbers)
    python generate_goodbyes.py --speaker rahul      # one Bulbul speaker's nudges and goodbyes, for
                                                     # dashboard employees with that voice
    python generate_goodbyes.py --speaker rahul --cost   # what that would cost; nothing is sent
    python generate_goodbyes.py --cartesia divya     # the same for a named Cartesia voice
                                                     # (voice_agent/tts.py CARTESIA_VOICES)

Run once per voice, and again after changing the voice (SARVAM_TTS_SPEAKER, _PACE, _PAUSES,
_TEMPERATURE) or the phrases in voice_agent/goodbye.py. This is the only time these clips
touch the TTS; at call time they are played from memory. voice.json, written next to the
clips, records the voice, and the agent warns at startup if the configured voice differs.

Bulbul says the same text a little differently each time, and sometimes blurs "Trana". With
--takes, each clip is recorded several times, Whisper (on Groq) transcribes every take, and
the take closest to the text is kept.

--speaker records into voice_agent/assets/sarvam/<speaker>/, in Bulbul's own pace and pauses
(as the dashboard records an employee's greeting, dashboard/clips.py), only the nudges,
goodbyes and call-back lines: a dashboard employee's greeting is its own, recorded when it goes
live. A call in that voice then plays them (voice_agent/goodbye.py, clip_set_for). Commit the folder and push.

--cartesia records into voice_agent/assets/cartesia/<name>/ the same clips --speaker does, in
that Cartesia voice with CARTESIA_TTS_PAUSES' pauses (as the agent speaks it), with the
CARTESIA_API_KEY in .env.

Bulbul v3 costs ₹30 per 10,000 characters (each take is paid for); --cost prints the bill.
Cartesia bills 1 credit a character (Pro: $5 for 100,000); --cost prints the characters.
"""

import argparse
import asyncio
import wave

from voice_agent.config import load_settings
from voice_agent.goodbye import GOODBYES, _trim_silence, busy_path, call_back_path, clip_path, closed_path, speaker_set, stamp_clips, voice_dir, write_clip
from voice_agent.style import BUSY, CALL_BACK, CLOSED, NUDGE_TEXTS
from voice_agent.tts import CARTESIA_VOICES
from voice_agent.tts_backend import VoiceConfig, cartesia_voice, make_tts
from exotel_app import NUDGE, PROMPTS  # the texts the agent speaks from cached clips

CLIP_RATE = 24000  # the local speaker's rate; the phone path converts to 8 kHz once, at startup
RUPEES_PER_CHARACTER = 30 / 10_000  # Bulbul v3


def plan(clip_set: str, speaker_only: bool) -> list:
    """(path, language, text) for every clip of `clip_set`; a speaker's set has no greeting."""
    nudge_path, nudge_text = NUDGE
    jobs = [] if speaker_only else [(voice_dir(clip_set) / PROMPTS["agent"][0].name, "en", PROMPTS["agent"][1])]
    jobs.append((voice_dir(clip_set) / nudge_path.name, "en", nudge_text))
    jobs += [(voice_dir(clip_set) / f"{nudge_path.stem}_{language}{nudge_path.suffix}", language, text)
             for language, text in NUDGE_TEXTS.items()]
    jobs += [(clip_path(language, clip_set), language, text) for language, text in GOODBYES.items()]
    jobs += [(call_back_path(language, clip_set), language, text) for language, text in CALL_BACK.items()]
    jobs += [(busy_path(language, clip_set), language, text) for language, text in BUSY.items()]
    jobs += [(closed_path(language, clip_set), language, text) for language, text in CLOSED.items()]
    return jobs


def cost(jobs: list, takes: int, missing: bool) -> tuple[int, int, float]:
    """(clips, characters, rupees) that recording `jobs` would send to Bulbul."""
    todo = [text for path, _, text in jobs if not (missing and path.exists())]
    characters = sum(len(t) for t in todo) * takes
    return len(todo), characters, characters * RUPEES_PER_CHARACTER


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


async def run(takes: int, missing: bool = False, speaker: str = "", backend: str = "sarvam") -> list:
    settings = load_settings()
    groq = None
    if takes > 1:
        from groq import Groq

        groq = Groq(api_key=settings.groq_api_key)
    clip_set = speaker_set(speaker, backend) if speaker else settings.tts_backend
    if not speaker:
        voice = None  # .env's voice
    elif backend == "cartesia":
        if not settings.cartesia_api_key:
            raise SystemExit("--cartesia needs CARTESIA_API_KEY in .env")
        voice = cartesia_voice(settings, speaker)
    else:
        voice = VoiceConfig(backend="sarvam", speaker=speaker)
    voice_dir(clip_set).mkdir(parents=True, exist_ok=True)
    written = []
    async with make_tts(settings, sample_rate=CLIP_RATE, voice=voice) as tts:
        print(f"Recording the fixed clips with {tts.label}...")
        for path, language, text in plan(clip_set, bool(speaker)):
            if missing and path.exists():
                continue
            pcm, note = await record(tts, language, text, takes, groq)
            write_clip(path, pcm, CLIP_RATE)
            written.append((path, text, note))
        stamp_clips(clip_set, tts.label)
    return written


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--takes", type=int, default=1, help="record each clip N times, keep the clearest")
    parser.add_argument("--missing", action="store_true", help="skip clips this voice already has")
    parser.add_argument("--speaker", default="", help="a Bulbul speaker: its own nudges and goodbyes")
    parser.add_argument("--cartesia", default="", help="a named Cartesia voice: its own nudges and goodbyes")
    parser.add_argument("--cost", action="store_true", help="print what it would cost; send nothing")
    args = parser.parse_args()
    speaker, backend = args.speaker.strip().lower(), "sarvam"
    if args.cartesia:
        if speaker:
            parser.error("--speaker or --cartesia, not both")
        speaker, backend = args.cartesia.strip().lower(), "cartesia"
        if speaker not in CARTESIA_VOICES:
            parser.error(f"--cartesia: one of {', '.join(CARTESIA_VOICES)} (voice_agent/tts.py CARTESIA_VOICES)")
    if speaker and not speaker.isalpha():
        parser.error("--speaker: a Bulbul speaker's name, such as rahul")
    takes = max(1, args.takes)
    if args.cost:
        clip_set = speaker_set(speaker, backend) if speaker else load_settings().tts_backend
        clips, characters, rupees = cost(plan(clip_set, bool(speaker)), takes, args.missing)
        if backend == "cartesia":
            print(f"{clip_set}: {clips} clips, {characters} characters to Cartesia ({takes} take(s) each), "
                  f"{characters} credits")
        else:
            print(f"{clip_set}: {clips} clips, {characters} characters to Bulbul ({takes} take(s) each), "
                  f"about ₹{rupees:.2f}" + (" plus Whisper on Groq to pick the takes" if takes > 1 else ""))
        return
    for path, text, note in asyncio.run(run(takes, args.missing, speaker, backend)):
        with wave.open(str(path), "rb") as w:
            seconds = w.getnframes() / w.getframerate()
        print(f"  {path}  {seconds:.2f} s  {text}" + (f"\n      {note}" if note else ""))


if __name__ == "__main__":
    main()
