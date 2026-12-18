"""Records the voice previews the hire flow plays (▶ beside each voice): one short sample per voice in
dashboard/catalogue.py VOICES and per language it speaks (VOICE_LANGUAGES), with Cartesia, into
dashboard/static/voices/<voice>_<language>.wav. The page plays the one in the employee's first language.
They are the same for every workspace, so this runs once (on a laptop) and the files are committed; a
push serves them. A sample that already has its file is skipped: nothing is paid twice.

PAID: Cartesia bills a credit a character. The script says how many characters it will send, and asks
before sending anything.

    venv/bin/python dev/make_voice_previews.py            # asks for the key (hidden) unless CARTESIA_API_KEY is set
    venv/bin/python dev/make_voice_previews.py --dry-run  # what it would record, and the cost; sends nothing
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(HERE))

from dashboard import catalogue  # noqa: E402
from dashboard.clips import CLIP_RATE, CartesiaSpeaker, write_wav  # noqa: E402

OUT = HERE / "dashboard" / "static" / "voices"
# What each voice says, in each language: a receptionist's welcome. NATIVE REVIEW NEEDED (all but English).
SAMPLES = {
    "en": "Hello, thank you for calling. I can answer your questions and note your details, so our team can call you back.",
    "te": "నమస్కారం అండి, call చేసినందుకు thanks. మీ questions కి answer చెప్తాను, మీ details note చేసుకుని మా team మీకు call చేస్తారు.",
    "ta": "வணக்கம், call பண்ணதுக்கு நன்றி. உங்க கேள்விகளுக்கு பதில் சொல்றேன், உங்க details note பண்ணிக்கிறேன், எங்க team உங்களுக்கு call பண்ணுவாங்க.",
    "hi": "नमस्ते जी, call करने के लिए धन्यवाद। मैं आपके सवालों का जवाब दूँगी, आपकी details note करूँगी, और हमारी team आपको call करेगी।",
    "kn": "ನಮಸ್ಕಾರ, call ಮಾಡಿದ್ದಕ್ಕೆ ಧನ್ಯವಾದ. ನಿಮ್ಮ ಪ್ರಶ್ನೆಗಳಿಗೆ ಉತ್ತರ ಕೊಡ್ತೀನಿ, ನಿಮ್ಮ details note ಮಾಡ್ಕೊಂಡು ನಮ್ಮ team ನಿಮಗೆ call ಮಾಡ್ತಾರೆ.",
    "ml": "നമസ്കാരം, call ചെയ്തതിന് നന്ദി. നിങ്ങളുടെ ചോദ്യങ്ങൾക്ക് ഉത്തരം തരാം, നിങ്ങളുടെ details note ചെയ്ത് ഞങ്ങളുടെ team നിങ്ങളെ call ചെയ്യും.",
}
# Hindi has the speaker's gender in its verbs: a man's voice says "दूँगा", "करूँगा".
MALE_HI = SAMPLES["hi"].replace("दूँगी", "दूँगा").replace("करूँगी", "करूँगा")


def sample(voice, language: str) -> str:
    return MALE_HI if language == "hi" and voice.gender == "male" else SAMPLES[language]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="say what would be recorded and the cost; send nothing")
    args = parser.parse_args()
    todo = [(v, lang) for v in catalogue.VOICES for lang in catalogue.VOICE_LANGUAGES
            if not (OUT / f"{v.key}_{lang}.wav").is_file()]
    chars = sum(len(sample(v, lang)) for v, lang in todo)
    print(f"{len(todo)} samples to record ({len(catalogue.VOICES)} voices x {len(catalogue.VOICE_LANGUAGES)} languages, "
          f"less those already recorded): {chars:,} characters, {chars:,} Cartesia credits")
    if not todo or args.dry_run:
        return
    if input("Record them now? This is a paid request. [y/N] ").strip().lower() != "y":
        print("Nothing sent.")
        return
    speaker = CartesiaSpeaker((os.environ.get("CARTESIA_API_KEY") or getpass.getpass("Cartesia API key (hidden): ")).strip())
    OUT.mkdir(parents=True, exist_ok=True)
    for voice, lang in todo:
        path = OUT / f"{voice.key}_{lang}.wav"
        pcm = asyncio.run(speaker.speak(sample(voice, lang), lang, voice.key))
        write_wav(path, pcm)
        os.chmod(path, 0o644)
        print(f"  {voice.key} {lang}: {len(pcm) / 2 / CLIP_RATE:.1f} s")
    os.chmod(OUT, 0o755)

if __name__ == "__main__":
    main()
