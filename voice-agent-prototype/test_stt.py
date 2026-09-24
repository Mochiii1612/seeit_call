"""Standalone STT check: talk into the mic and watch live transcripts.

    python test_stt.py                  # default mic
    python test_stt.py --list-devices   # show audio devices
    python test_stt.py --device 3       # pick a specific input device

Partial transcripts update in place on one line; each final transcript is
printed on its own line. Ctrl+C to stop.
"""

import argparse
import asyncio
import shutil
import sys

from voice_agent.config import load_settings
from voice_agent.stt import SarvamSTT

try:
    import sounddevice as sd

    from voice_agent.audio import MicrophoneStream
except OSError as e:
    sys.exit(f"{e}. On Linux, install it with: sudo apt install libportaudio2")

SAMPLE_RATE = 16000
CLEAR_LINE = "\r\033[K"


def show_partial(text: str) -> None:
    # Keep partials on a single line so \r can overwrite them; show the tail if too long.
    width = shutil.get_terminal_size().columns - 4
    if len(text) > width:
        text = "…" + text[-(width - 1):]
    sys.stdout.write(f"{CLEAR_LINE}\033[2m{text}\033[0m")
    sys.stdout.flush()


async def run(device: int | str | None) -> None:
    settings = load_settings()
    stt = SarvamSTT(settings.sarvam_api_key, mode="codemix", language_code="auto", sample_rate=SAMPLE_RATE)

    async with MicrophoneStream(sample_rate=SAMPLE_RATE, device=device) as mic:
        print("Listening... speak into the mic (Ctrl+C to stop)\n")
        async for event in stt.stream(mic):
            if event.kind == "partial":
                show_partial(event.text)
            elif event.kind == "final":
                lang = f"[{event.language}] " if event.language else ""
                print(f"{CLEAR_LINE}{lang}{event.text}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--list-devices", action="store_true", help="list audio devices and exit")
    parser.add_argument("--device", help="input device index or name substring")
    args = parser.parse_args()

    if args.list_devices:
        print(sd.query_devices())
        return

    device = int(args.device) if args.device and args.device.isdigit() else args.device
    try:
        asyncio.run(run(device))
    except KeyboardInterrupt:
        print(f"{CLEAR_LINE}Stopped.")


if __name__ == "__main__":
    main()
