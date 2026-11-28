"""Compare Bulbul voices, speeds and pause styles, as they sound on the phone (8 kHz).

    python voice_sampler.py screen
        Every Bulbul v3 speaker says the same three lines. Prints, per speaker: speed,
        brightness (energy in the 2-4 kHz band, which sounds harsh on a phone line), pitch
        (to tell female from male voices) and how well Whisper understood it. Results go to
        recordings/voices/screen.json.

    python voice_sampler.py page --speakers priya,kavya,... [--paces 0.85,0.9,1.0] [--offline]
        Renders every speaker x pace x line, applies both pause styles, and writes a
        listening page, recordings/voices/sampler.html, with the audio embedded as MP3.
        --offline uses only recordings already on disk and spends no Sarvam credit.

Every Bulbul recording is kept in recordings/voices/clips/ and reused, because each one
costs Sarvam credit: on 20 Sep the account ran out part-way through the first screen, which
also stopped live calls (speech recognition runs on the same credit). Both commands resume.

Written after a call on 20 Sep 2026 where the caller asked the agent to sound "less harsh,
smoother and slower". Whatever is chosen goes into .env as SARVAM_TTS_SPEAKER, _PACE and
_PAUSES, followed by generate_goodbyes.py so the greeting and goodbye clips match.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import io
import json
import re
import sys
import time
import unicodedata
from pathlib import Path

import numpy as np
import soundfile as sf
from dotenv import load_dotenv

from voice_agent.config import load_settings
from voice_agent.silence import PAUSE_STYLES, SPEECH_RMS, SilenceShaper
from voice_agent.tts_sarvam import SarvamTTS

RATE = 8000  # what the caller hears
OUT = Path("recordings/voices")
SPEAKERS = [
    "aditya", "ritu", "ashutosh", "priya", "neha", "rahul", "pooja", "rohan", "simran", "kavya",
    "amit", "dev", "ishita", "shreya", "ratan", "varun", "manan", "sumit", "roopa", "kabir",
    "aayan", "shubh", "advait", "anand", "tanya", "tarun", "sunny", "mani", "gokul", "vijay",
    "shruti", "suhani", "mohit", "kavitha", "rehan", "soham", "rupali",
]
# (key, language, text, label). The Telugu and Tamil lines are replies from the 20 Sep call.
LINES = [
    ("greeting", "en", "Hello, this is Trana. How can I help you today?", "Greeting (every caller hears it)"),
    ("te", "te", "నేను మీ ప్రశ్నలకు సమాధానం చెప్పి, వివరణలు, సలహాలు, అనువాదాలు ఇవ్వగలను. మరేదైనా?", "Telugu reply"),
    ("ta", "ta", "நான் உங்கள் கேள்விகளுக்கு பதில் சொல்லி, உதவிகளை வழங்குவேன். இன்னும் ஏதாவது?", "Tamil reply"),
    ("hi", "hi", "हाँ, मैं हिंदी में बात कर सकता हूँ। आप क्या जानना चाहते हैं?", "Hindi reply"),
]
SCREEN_LINES = ("greeting", "te", "ta")
FRAME = RATE // 100


async def render(api_key: str, speaker: str, pace: float, language: str, text: str) -> bytes:
    """Bulbul's raw 8 kHz audio, before any silence shaping."""
    async with SarvamTTS(api_key, speaker, sample_rate=RATE, pace=pace, shape_silence=False) as tts:
        return b"".join([chunk async for chunk in tts.synthesize(text, language=language)])


def clip_file(speaker: str, pace: float, key: str) -> Path:
    return OUT / "clips" / f"{speaker}_{pace:g}_{key}.wav"


async def recording(api_key: str, speaker: str, pace: float, key: str, language: str, text: str,
                    offline: bool = False) -> bytes | None:
    """The saved recording if there is one, else a new one from Bulbul (saved for next time).
    None if `offline` and nothing is saved."""
    path = clip_file(speaker, pace, key)
    legacy = OUT / "screen" / f"{speaker}_{key}.wav"  # the first screen's layout, pace 1.0
    for candidate in (path, legacy if pace == 1.0 else None):
        if candidate is not None and candidate.exists():
            x, rate = sf.read(candidate, dtype="int16")
            if rate == RATE:
                return x.tobytes()
    if offline:
        return None
    pcm = await render(api_key, speaker, pace, language, text)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(wav_bytes(pcm))
    return pcm


def shape(pcm: bytes, pauses: str) -> bytes:
    shaper = SilenceShaper(RATE, **PAUSE_STYLES[pauses])
    return shaper.feed(pcm) + shaper.flush()


def measure(pcm: bytes) -> dict:
    """Speaking time, brightness, pitch and pauses of one clip."""
    x = np.frombuffer(pcm, dtype=np.int16).astype(np.float64)
    frames = x[: len(x) // FRAME * FRAME].reshape(-1, FRAME)
    loud = np.sqrt((frames ** 2).mean(axis=1)) > SPEECH_RMS
    speech = frames[loud].ravel()

    # Brightness: energy in 2-4 kHz against 300 Hz-2 kHz, over speech only, in dB.
    win = 256
    seg = speech[: len(speech) // win * win].reshape(-1, win) * np.hanning(win)
    power = (np.abs(np.fft.rfft(seg, axis=1)) ** 2).sum(axis=0)
    freqs = np.fft.rfftfreq(win, 1 / RATE)
    low = power[(freqs >= 300) & (freqs < 2000)].sum()
    high = power[(freqs >= 2000) & (freqs < 3800)].sum()

    # Pitch: autocorrelation peak between 60 and 400 Hz on 40 ms windows of speech.
    f0 = []
    for start in range(0, len(speech) - 320, 160):
        w = speech[start : start + 320]
        w = w - w.mean()
        ac = np.correlate(w, w, "full")[319:]
        if ac[0] <= 0:
            continue
        lo, hi = RATE // 400, RATE // 60
        lag = lo + int(np.argmax(ac[lo:hi]))
        if ac[lag] / ac[0] > 0.5:
            f0.append(RATE / lag)

    # Pauses between words: quiet runs of 150 ms or more after speech has started.
    pauses, run, started = [], 0, False
    for is_loud in loud:
        if is_loud:
            if started and run >= 15:
                pauses.append(run * 10)
            started, run = True, 0
        elif started:
            run += 1
    return {
        "speech_s": round(float(loud.sum()) / 100, 2),
        "total_s": round(len(x) / RATE, 2),
        "brightness_db": round(float(10 * np.log10(high / low)), 1) if low > 0 and high > 0 else None,
        "pitch_hz": round(float(np.median(f0))) if f0 else None,
        "pauses_ms": pauses,
    }


def peaks(pcm: bytes, per_second: int = 14) -> list[int]:
    """Loudness outline for the page's waveform: one 0-99 value per 1/14 s."""
    x = np.abs(np.frombuffer(pcm, dtype=np.int16).astype(np.float64))
    step = RATE // per_second
    bins = x[: len(x) // step * step].reshape(-1, step).max(axis=1)
    return [int(min(99, v / 32768 * 99 * 2.2)) for v in bins]


def wav_bytes(pcm: bytes, rate: int = RATE) -> bytes:
    buf = io.BytesIO()
    sf.write(buf, np.frombuffer(pcm, dtype=np.int16), rate, format="WAV", subtype="PCM_16")
    return buf.getvalue()


def mp3_bytes(pcm: bytes) -> bytes:
    """MP3 for the page. 8 kHz audio upsampled to 16 kHz, which every browser plays;
    the sound is unchanged (nothing above 4 kHz is added)."""
    x = np.frombuffer(pcm, dtype=np.int16).astype(np.float32) / 32768
    up = np.interp(np.arange(len(x) * 2) / 2, np.arange(len(x)), x).astype(np.float32)
    buf = io.BytesIO()
    sf.write(buf, up, 16000, format="MP3", bitrate_mode="CONSTANT", compression_level=0.8)  # ~41 kbps, clean
    return buf.getvalue()


def _normalize(text: str) -> str:
    text = unicodedata.normalize("NFC", text.lower())
    return re.sub(r"[\W_]+", "", text)


def cer(ref: str, hyp: str) -> float:
    a, b = _normalize(ref), _normalize(hyp)
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        prev = cur
    return round(prev[-1] / max(1, len(a)), 3)


def transcribe(groq, pcm: bytes, language: str, rate: int = RATE) -> str:
    for attempt in range(6):
        try:
            result = groq.audio.transcriptions.create(
                file=("clip.wav", wav_bytes(pcm, rate)), model="whisper-large-v3", language=language, temperature=0)
            return result.text
        except Exception as exc:  # rate limits: wait and retry
            if attempt == 5:
                raise
            print(f"    whisper retry after {type(exc).__name__}", file=sys.stderr)
            time.sleep(5 * (attempt + 1))
    return ""


async def screen(offline: bool = False) -> None:
    from groq import Groq

    settings = load_settings()
    groq = Groq(api_key=settings.groq_api_key)
    OUT.mkdir(parents=True, exist_ok=True)
    lines = {key: (lang, text) for key, lang, text, _ in LINES}
    done_file = OUT / "screen.json"
    rows = json.loads(done_file.read_text()) if done_file.exists() else []
    done = {r["speaker"] for r in rows}
    for speaker in SPEAKERS:
        if speaker in done:
            continue
        row = {"speaker": speaker}
        for key in SCREEN_LINES:
            lang, text = lines[key]
            pcm = await recording(settings.sarvam_api_key, speaker, 1.0, key, lang, text, offline)
            if pcm is None:
                break
            m = measure(pcm)
            m["cer"] = cer(text, transcribe(groq, pcm, lang))
            row[key] = m
        if len(row) <= len(SCREEN_LINES):
            print(f"  {speaker:<9} not recorded yet (offline)")
            continue
        rows.append(row)
        done_file.write_text(json.dumps(rows, ensure_ascii=False, indent=1))  # resumable
        print(f"  {speaker:<9} " + "  ".join(
            f"{k} {row[k]['speech_s']:.1f}s {row[k]['brightness_db']:+.1f}dB {row[k]['pitch_hz']}Hz cer {row[k]['cer']:.2f}"
            for k in SCREEN_LINES), flush=True)
    print(f"\nwrote {done_file} ({len(rows)} speakers)")


async def render_grid(speakers: list[str], paces: list[float], offline: bool, keys: list[str]) -> list[dict]:
    """Every speaker x pace x line, each in both pause styles, as MP3 (base64)."""
    settings = load_settings()
    clips = []
    for speaker in speakers:
        for pace in paces:
            for key, lang, text, _ in [l for l in LINES if l[0] in keys]:
                raw = await recording(settings.sarvam_api_key, speaker, pace, key, lang, text, offline)
                if raw is None:
                    continue
                for pauses in PAUSE_STYLES:
                    pcm = shape(raw, pauses)
                    clips.append({
                        "speaker": speaker, "pace": pace, "line": key, "pauses": pauses,
                        "seconds": round(len(pcm) / 2 / RATE, 1),
                        "mp3": base64.b64encode(mp3_bytes(pcm)).decode(),
                        "peaks": peaks(pcm),
                    })
            print(f"  {speaker} pace {pace:g}: done", flush=True)
    return clips


def main() -> None:
    load_dotenv()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("screen").add_argument("--offline", action="store_true",
                                          help="only recordings on disk; no Sarvam credit")
    page = sub.add_parser("page")
    page.add_argument("--speakers", required=True, help="comma-separated, e.g. priya,kavya")
    page.add_argument("--paces", default="0.85,0.9,1.0")
    page.add_argument("--notes", help="JSON file of {speaker: note} shown on the page")
    page.add_argument("--offline", action="store_true", help="only recordings on disk; no Sarvam credit")
    page.add_argument("--lines", default=",".join(SCREEN_LINES), help="which lines to include")
    args = parser.parse_args()
    if args.command == "screen":
        asyncio.run(screen(args.offline))
    else:
        from voice_sampler_page import write_page

        speakers = [s.strip() for s in args.speakers.split(",") if s.strip()]
        paces = [float(p) for p in args.paces.split(",")]
        clips = asyncio.run(render_grid(speakers, paces, args.offline, args.lines.split(",")))
        notes = json.loads(Path(args.notes).read_text()) if args.notes else {}
        have = {(c["speaker"], c["pace"], c["line"]) for c in clips}
        paces = [p for p in paces if any(h[1] == p for h in have)]
        lines = [ln for ln in LINES if any(h[2] == ln[0] for h in have)]
        path = write_page(clips, speakers, paces, lines, notes, OUT / "sampler.html")
        print(f"wrote {path} ({path.stat().st_size / 1e6:.1f} MB)")


if __name__ == "__main__":
    main()
