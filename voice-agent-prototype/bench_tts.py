"""Cartesia vs Sarvam Bulbul, on the sentences the agent actually speaks.

    python bench_tts.py --out /tmp/tts-bench          # 3 streamed trials + 1 whole-text pass
    python bench_tts.py --out /tmp/tts-bench --trials 1

Both backends run at 8 kHz, the phone line's rate, opened the way the phone agent opens them
(one connection per call), with text fed the way the LLM feeds it: ~4-character tokens a
few ms apart. Trials alternate which backend goes first. Per sentence and backend:

  first audio     first token sent -> first audio chunk received
  speech heard    first token sent -> the moment the caller hears the voice, playing the audio
                  the way the phone agent does (each chunk as soon as it arrives, in real
                  time, leading silence included)
  lead silence    silence at the start of the audio, which the caller waits through
  stall           the longest break once speech has started, where playback ran dry waiting
                  for the next chunk; a caller hears it as the voice breaking
  pauses          silences of 100 ms or more inside the speech (the audio's own pacing);
                  Cartesia's on real calls: median 225 ms, never over 390 ms
  fresh           speech heard for the first reply on a newly opened connection (a call's
                  first reply), measured on the greeting

Writes <out>/<backend>/<id>.wav (streamed: what a caller would hear), <out>/<backend>/whole/
<id>.wav (the whole text sent at once, to check streaming does not change the speech), and
<out>/results.json. The server runs this in production's location (./deploy.sh push, then
ssh trana-vps 'cd /opt/trana/app && venv/bin/python bench_tts.py --out /tmp/tts-bench').
"""

import argparse
import asyncio
import json
import statistics
import time
import wave
from contextlib import aclosing
from pathlib import Path

import numpy as np

from test_tts import SAMPLES
from voice_agent.config import load_settings
from voice_agent.goodbye import GOODBYES
from voice_agent.tts import DEFAULT_VOICE_ID, CartesiaTTS
from voice_agent.tts_sarvam import SarvamTTS

RATE = 8000
TOKEN_CHARS = 4
TOKEN_GAP_S = 0.003  # Groq streams gpt-oss at a few hundred tokens a second
AUDIBLE_RMS = 300.0  # a 10 ms window louder than this (~ -41 dBFS) counts as speech
WINDOW = RATE // 100

# (id, language, text, where it comes from). The texts are exactly what the pipeline sends.
SENTENCES = [
    ("greeting", "en", "Hello, this is Trana. How can I help you today?", "phone greeting"),
    ("en-sample", "en", SAMPLES["en"], "test_tts.py"),
    ("en-price", "en", "2‑BHK flats in Hyderabad typically range from around ₹30 lakh up to"
                       " ₹1.2 crore, depending on the locality. Any particular area you’re "
                       "interested in?", "real phone reply"),
    ("en-decline", "en", "I'm not able to do that yet. Is there something else I can help you with?",
     "real phone reply"),
    ("hi-sample", "hi", SAMPLES["hi"], "test_tts.py, code-mixed"),
    ("hi-real", "hi", "आप क्या लिखवाना चाहेंगे? कृपया बताइए।", "real phone reply"),
    ("te-sample", "te", SAMPLES["te"], "test_tts.py, code-mixed"),
    ("te-coriander", "te", "కొత్తిమీర అనేది కొత్తిమీర, అంటే ధనియాల (Coriander) ఆకులు. వీటిని వంటల్లో "
                           "సువాసన, రుచికి ఉపయోగిస్తారు.", "real phone reply, code-mixed"),
    ("te-real", "te", "అవును, తెలుగులో మాట్లాడగలను. మీరు ఏమి తెలుసుకోవాలనుకుంటున్నారు?", "real phone reply"),
    ("goodbye-en", "en", GOODBYES["en"], "goodbye clip"),
    ("goodbye-hi", "hi", GOODBYES["hi"], "goodbye clip"),
    ("goodbye-te", "te", GOODBYES["te"], "goodbye clip"),
]


def make(backend: str, settings):
    if backend == "cartesia":
        return CartesiaTTS(settings.cartesia_api_key, DEFAULT_VOICE_ID, sample_rate=RATE)
    return SarvamTTS(settings.sarvam_api_key, settings.sarvam_tts_speaker, sample_rate=RATE)


async def render(tts, text: str, language: str, streamed: bool) -> tuple[dict, bytes]:
    """Synthesize once; return timing and audio measurements, and the audio itself."""
    started: list[float] = []

    async def tokens():
        for i in range(0, len(text), TOKEN_CHARS):
            if not started:
                started.append(time.perf_counter())
            yield text[i : i + TOKEN_CHARS]
            await asyncio.sleep(TOKEN_GAP_S)

    arrivals: list[tuple[float, int]] = []  # (arrival time, bytes before this chunk)
    audio = bytearray()
    if streamed:
        source = tts.synthesize_stream(tokens(), language)
    else:
        started.append(time.perf_counter())
        source = tts.synthesize(text, language)
    async with aclosing(source) as chunks:
        async for chunk in chunks:
            arrivals.append((time.perf_counter(), len(audio)))
            audio.extend(chunk)
    t0 = started[0]

    x = np.frombuffer(bytes(audio), dtype="<i2").astype(np.float64)
    windows = x[: len(x) // WINDOW * WINDOW].reshape(-1, WINDOW)
    loud = np.flatnonzero(np.sqrt((windows ** 2).mean(axis=1)) > AUDIBLE_RMS)
    m = {"chunks": len(arrivals), "audio_s": round(len(x) / RATE, 3)}
    if not arrivals or not loud.size:
        return m | {"error": "no audible audio"}, bytes(audio)

    first_sample = int(loud[0]) * WINDOW
    # Play it back the way the phone agent's send loop does: each chunk goes out as soon as it
    # arrives and plays in real time, so a late chunk means a gap.
    clock = heard = None
    stalls: list[float] = []
    ends = [before for _, before in arrivals[1:]] + [len(audio)]
    for (t, before), end in zip(arrivals, ends):
        if clock is None:
            clock = t
        elif t > clock:
            if heard is not None:
                stalls.append(t - clock)  # speech had started, so this gap is audible
            clock = t
        if heard is None and before // 2 <= first_sample < end // 2:
            heard = clock + (first_sample - before // 2) / RATE
        clock += (end - before) / 2 / RATE
    active = windows[loud]
    inner = np.sqrt((windows ** 2).mean(axis=1))[loud[0] : loud[-1] + 1] > AUDIBLE_RMS
    pauses, run = [], 0
    for is_loud in inner:
        if not is_loud:
            run += 1
            continue
        if run >= 10:
            pauses.append(run * 10)
        run = 0
    m |= {
        "first_audio_ms": round((arrivals[0][0] - t0) * 1000),
        "speech_heard_ms": round((heard - t0) * 1000),
        "total_ms": round((arrivals[-1][0] - t0) * 1000),
        "stall_ms": round(max(stalls, default=0.0) * 1000),
        "stalls": len(stalls),
        "leading_silence_ms": round(first_sample / RATE * 1000),
        "trailing_silence_ms": round((len(x) - (int(loud[-1]) + 1) * WINDOW) / RATE * 1000),
        "peak_dbfs": round(20 * np.log10(np.abs(x).max() / 32768), 1),
        "speech_rms_dbfs": round(20 * np.log10(np.sqrt((active ** 2).mean()) / 32768), 1),
        "clipped_samples": int((np.abs(x) >= 32767).sum()),
        "speech_s": round((int(loud[-1]) - int(loud[0]) + 1) / 100, 2),
        "pauses_ms": pauses,
    }
    return m, bytes(audio)


def save(path: Path, pcm: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(RATE)
        w.writeframes(pcm)


async def run(out: Path, trials: int, backends: list[str]) -> list[dict]:
    settings = load_settings()
    rows: list[dict] = []
    for trial in range(1, trials + 1):
        for backend in backends if trial % 2 else backends[::-1]:
            tts = make(backend, settings)
            t = time.perf_counter()
            await tts.__aenter__()
            connect_ms = round((time.perf_counter() - t) * 1000)
            print(f"trial {trial} {backend:8} connected in {connect_ms} ms", flush=True)
            try:
                # A call's first reply is the first synthesis on a fresh connection.
                m, _ = await render(tts, SENTENCES[0][2], "en", streamed=True)
                rows.append({"trial": trial, "backend": backend, "id": "fresh", "mode": "streamed",
                             "connect_ms": connect_ms} | m)
                for sid, lang, text, _src in SENTENCES:
                    try:
                        m, pcm = await render(tts, text, lang, streamed=True)
                    except Exception as e:  # keep going; one failure is itself a result
                        m, pcm = {"error": f"{type(e).__name__}: {e}"}, b""
                    rows.append({"trial": trial, "backend": backend, "id": sid, "mode": "streamed"} | m)
                    if trial == 1 and pcm:
                        save(out / backend / f"{sid}.wav", pcm)
                    print(f"  {sid:13} {m.get('first_audio_ms', '-'):>5} ms first audio  "
                          f"{m.get('speech_heard_ms', '-'):>5} ms heard  {m.get('stall_ms', '-'):>4} ms stall  "
                          f"{m.get('audio_s', 0):5.2f} s"
                          f"{'  ' + m['error'] if 'error' in m else ''}", flush=True)
                if trial == 1:
                    for sid, lang, text, _src in SENTENCES:
                        m, pcm = await render(tts, text, lang, streamed=False)
                        rows.append({"trial": trial, "backend": backend, "id": sid, "mode": "whole"} | m)
                        save(out / backend / "whole" / f"{sid}.wav", pcm)
            finally:
                await tts.__aexit__(None, None, None)
    return rows


def summarize(rows: list[dict]) -> None:
    def pct(values, p):
        values = sorted(values)
        return values[min(len(values) - 1, round(p / 100 * (len(values) - 1)))]

    print("\nsummary (streamed, warm connection, all sentences and trials)")
    print(f"  {'':10} {'first audio':>16} {'speech heard':>16} {'lead silence':>13} {'stall':>14}"
          f" {'fresh: heard':>13} {'connect':>8}")
    for backend in sorted({r["backend"] for r in rows}):
        warm = [r for r in rows if r["backend"] == backend and r["mode"] == "streamed"
                and r["id"] != "fresh" and "error" not in r]
        fresh = [r for r in rows if r["backend"] == backend and r["id"] == "fresh" and "error" not in r]
        fa = [r["first_audio_ms"] for r in warm]
        fu = [r["speech_heard_ms"] for r in warm]
        ls = [r["leading_silence_ms"] for r in warm]
        st = [r["stall_ms"] for r in warm]
        print(f"  {backend:10} {statistics.median(fa):6.0f} / p90 {pct(fa, 90):4.0f}"
              f"  {statistics.median(fu):6.0f} / p90 {pct(fu, 90):4.0f}"
              f"  {statistics.median(ls):11.0f}"
              f"  {statistics.median(st):4.0f} / max {max(st):4.0f}"
              f"  {statistics.median([r['speech_heard_ms'] for r in fresh]):11.0f}"
              f"  {statistics.median([r['connect_ms'] for r in fresh]):6.0f}")
        pauses = [p for r in warm for p in r["pauses_ms"]]
        speech = sum(r["speech_s"] for r in warm)
        if pauses:
            print(f"  {'':10} pauses: {len(pauses) / speech * 10:.1f} per 10 s of speech, median "
                  f"{statistics.median(pauses):.0f} ms, p90 {pct(pauses, 90)} ms, longest {max(pauses)} ms, "
                  f"{sum(p > 300 for p in pauses) / len(pauses):.0%} over 300 ms")
        errors = [r for r in rows if r["backend"] == backend and "error" in r]
        if errors:
            print(f"  {'':10} {len(errors)} failed: {sorted({r['id'] + ': ' + r['error'] for r in errors})}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--out", type=Path, default=Path("recordings/tts-bench"))
    parser.add_argument("--trials", type=int, default=3)
    parser.add_argument("--backends", default="cartesia,sarvam", help="comma-separated: cartesia,sarvam")
    args = parser.parse_args()
    rows = asyncio.run(run(args.out, args.trials, args.backends.split(",")))
    args.out.mkdir(parents=True, exist_ok=True)
    (args.out / "results.json").write_text(json.dumps(
        {"sentences": [{"id": s, "language": l, "text": t, "source": src} for s, l, t, src in SENTENCES],
         "rows": rows}, ensure_ascii=False, indent=1))
    summarize(rows)
    print(f"\naudio and results.json in {args.out}")


if __name__ == "__main__":
    main()
