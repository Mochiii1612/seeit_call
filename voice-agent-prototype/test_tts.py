"""Standalone TTS check: speak a hardcoded sentence through the speakers.

    python test_tts.py                                # Hindi-English sample, default voice
    python test_tts.py --list-voices --language hi    # browse voices (hi, te, en, ...)
    python test_tts.py --voice <voice-id>             # try a specific voice
    python test_tts.py --sample te                    # Telugu-English sample (hi, te, en)
    python test_tts.py --text "Hello!" --language en  # your own text

Prints time to first audio (how long before the speaker starts), total synthesis
time, and audio length.
"""

import argparse
import asyncio
import logging
import sys

from voice_agent.config import load_settings
from voice_agent.tts import DEFAULT_VOICE_ID, CartesiaTTS, list_voices

# Written the way the LLM replies: native script with English words in Latin script.
SAMPLES = {
    "hi": "नमस्ते! Flight ज़्यादा तेज़ रहेगी, खासकर अगर आप जल्दी पहुँचना चाहते हैं। Train सस्ती होती है, लेकिन समय ज़्यादा लगता है।",
    "te": "నమస్కారం! Weekend లో Charminar, Golconda Fort, Hussain Sagar చూడండి. ముందుగా online లో timings check చేసుకోండి.",
    "en": "Hi there! Try a slow breathing pattern: breathe in for four seconds, hold for seven, and breathe out for eight.",
}


def print_voices(api_key: str, language: str | None) -> None:
    voices = list_voices(api_key, language)
    for v in voices:
        tagline = v.get("tagline") or (v.get("description") or "")[:60]
        print(f"{v['id']}  {v['name']:<14} {v.get('gender') or '':<10} {v.get('language') or '':<5} {tagline}")
    print(f"\n{len(voices)} voices. Try one with: python test_tts.py --voice <id>")


async def speak(api_key: str, voice_id: str, text: str, language: str) -> None:
    try:
        from voice_agent.audio import SpeakerPlayer
    except OSError as e:
        sys.exit(f"{e}. On Linux, install it with: sudo apt install libportaudio2")

    print(f"Voice: {voice_id}  Language: {language}\nSpeaking: {text}")
    async with CartesiaTTS(api_key, voice_id) as tts, SpeakerPlayer(sample_rate=tts.sample_rate) as speaker:
        await tts.speak(text, speaker, language=language)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--list-voices", action="store_true", help="list Cartesia voices and exit")
    parser.add_argument("--voice", default=DEFAULT_VOICE_ID, help="Cartesia voice id")
    parser.add_argument("--sample", choices=SAMPLES, default="hi", help="which hardcoded sentence to speak")
    parser.add_argument("--text", help="speak this text instead of a sample")
    parser.add_argument("--language", help="language code: filters --list-voices; sets the spoken language")
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(message)s")
    api_key = load_settings().cartesia_api_key

    if args.list_voices:
        print_voices(api_key, args.language)
        return

    text = args.text or SAMPLES[args.sample]
    language = args.language or ("en" if args.text else args.sample)
    asyncio.run(speak(api_key, args.voice, text, language))


if __name__ == "__main__":
    main()
