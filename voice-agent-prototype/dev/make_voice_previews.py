"""Records the voice previews the hire flow plays (▶ beside each voice): one short sample per
voice in dashboard/catalogue.py VOICES, with Bulbul v3 (or Cartesia, for a Cartesia voice: then
CARTESIA_API_KEY is asked for too), into dashboard/static/voices/<speaker>.wav.
They are the same for every workspace, so this runs once (on a laptop) and the files are
committed; a push serves them. A voice that already has its file is skipped: nothing is paid twice.

PAID: Bulbul v3 is ₹30 per 10,000 characters. The script says how many characters it will send
and what that costs, and asks before sending anything.

    venv/bin/python dev/make_voice_previews.py            # asks for the key (hidden) unless SARVAM_API_KEY is set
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
from dashboard.clips import CLIP_RATE, CartesiaSpeaker, SarvamSpeaker, write_wav  # noqa: E402

OUT = HERE / "dashboard" / "static" / "voices"
SAMPLE = "Hello, thank you for calling. I can answer your questions and note your details, so our team can call you back."
LANGUAGE = "en"
RUPEES_PER_CHARACTER = 30 / 10_000  # Bulbul v3, pay as you go (sarvam.ai/api-pricing, 8 Dec 2026)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--dry-run", action="store_true", help="say what would be recorded and the cost; send nothing")
    args = parser.parse_args()
    todo = [v for v in catalogue.VOICES if not (OUT / f"{v.key}.wav").is_file()]
    bulbul = [v for v in todo if v.backend == "sarvam"]
    cartesia = [v for v in todo if v.backend == "cartesia"]
    chars = len(SAMPLE) * len(bulbul)
    print(f"{len(todo)} of {len(catalogue.VOICES)} voices to record: {', '.join(v.key for v in todo) or 'none'}")
    print(f"Bulbul: {chars} characters, about ₹{chars * RUPEES_PER_CHARACTER:.2f}; "
          f"Cartesia: {len(SAMPLE) * len(cartesia)} characters (credits)")
    if not todo or args.dry_run:
        return
    if input("Record them now? This is a paid request. [y/N] ").strip().lower() != "y":
        print("Nothing sent.")
        return
    speakers = {}
    if bulbul:
        speakers["sarvam"] = SarvamSpeaker((os.environ.get("SARVAM_API_KEY") or getpass.getpass("Sarvam API key (hidden): ")).strip())
    if cartesia:
        speakers["cartesia"] = CartesiaSpeaker(
            (os.environ.get("CARTESIA_API_KEY") or getpass.getpass("Cartesia API key (hidden): ")).strip())
    OUT.mkdir(parents=True, exist_ok=True)
    for voice in todo:
        pcm = asyncio.run(speakers[voice.backend].speak(SAMPLE, LANGUAGE, voice.key))
        write_wav(OUT / f"{voice.key}.wav", pcm)
        os.chmod(OUT / f"{voice.key}.wav", 0o644)
        print(f"  {voice.key}: {len(pcm) / 2 / CLIP_RATE:.1f} s")
    os.chmod(OUT, 0o755)


if __name__ == "__main__":
    main()
