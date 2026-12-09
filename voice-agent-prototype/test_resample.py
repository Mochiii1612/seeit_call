"""Standalone check for voice_agent/resample.py. No network needed.

    python test_resample.py
"""

import asyncio
import sys
import threading

import numpy as np

from voice_agent import resample
from voice_agent.resample import Resampler, resample_pcm

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def tone(freq: float, rate: int, seconds: float, amplitude: float = 12000) -> bytes:
    t = np.arange(int(rate * seconds)) / rate
    return np.rint(amplitude * np.sin(2 * np.pi * freq * t)).astype("<i2").tobytes()


def samples(pcm: bytes) -> np.ndarray:
    return np.frombuffer(pcm, dtype="<i2").astype(np.float64)


def rms(pcm: bytes, trim: int = 200) -> float:
    x = samples(pcm)[trim:-trim]  # ignore the filter's start-up and flush edges
    return float(np.sqrt(np.mean(x**2)))


def peak_frequency(pcm: bytes, rate: int) -> float:
    x = samples(pcm)
    spectrum = np.abs(np.fft.rfft(x * np.hanning(x.size)))
    return float(np.fft.rfftfreq(x.size, 1 / rate)[spectrum.argmax()])


def clip_cache() -> None:
    print("\nclips at the line's rate, converted once and off the event loop")
    greeting = tone(440, 24000, 2.0)

    async def run() -> tuple[bytes, bytes, list[int], int]:
        threads, real = [], resample.resample_pcm
        resample.resample_pcm = lambda *a: (threads.append(threading.get_ident()), real(*a))[1]
        try:
            first = await resample.at_rate(greeting, 24000, 8000)
            again = await resample.at_rate(bytes(greeting), 24000, 8000)  # an equal clip, another object
        finally:
            resample.resample_pcm = real
        return first, again, threads, threading.get_ident()

    before = resample.conversions
    first, again, threads, loop = asyncio.run(run())
    check("the first call's greeting is converted in a worker thread, not on the event loop",
          threads and loop not in threads and first == resample_pcm(greeting, 24000, 8000), threads)
    check("every later call's comes from the cache: converted once", again is first and resample.conversions == before + 1,
          resample.conversions - before)
    check("a clip already at the line's rate is not converted", resample.cached_at_rate(greeting, 8000, 8000) is greeting)
    for n in range(resample.CACHE_CLIPS + 5):
        resample.warm_at_rate(tone(200 + n, 24000, 0.05), 24000, 8000)
    check(f"the cache keeps at most {resample.CACHE_CLIPS} clips, the oldest going first",
          len(resample._at_rate) == resample.CACHE_CLIPS and resample.cached_at_rate(greeting, 24000, 8000) is None)


def main() -> None:
    conversions = [(8000, 16000), (16000, 8000), (24000, 8000), (8000, 24000), (24000, 16000), (16000, 24000)]

    print("length and pitch")
    for src, dst in conversions:
        out = resample_pcm(tone(440, src, 1.0), src, dst)
        check(f"{src} -> {dst}: exactly {dst} samples for 1 s", len(out) == 2 * dst, len(out) // 2)
        check(f"{src} -> {dst}: a 440 Hz tone stays 440 Hz", abs(peak_frequency(out, dst) - 440) <= 2,
              peak_frequency(out, dst))

    print("\nloudness")
    for src, dst in conversions:
        ratio = rms(resample_pcm(tone(440, src, 1.0), src, dst)) / rms(tone(440, src, 1.0))
        check(f"{src} -> {dst}: in-band level preserved within 0.2 dB", abs(20 * np.log10(ratio)) < 0.2, ratio)

    print("\naliasing (the reason audioop.ratecv is not used)")
    # 6 kHz is inaudible on an 8 kHz line (Nyquist 4 kHz). Unfiltered, it would fold down
    # to 2 kHz, right in the middle of the speech band.
    alias = resample_pcm(tone(6000, 24000, 1.0), 24000, 8000)
    attenuation = 20 * np.log10(rms(alias) / rms(tone(6000, 24000, 1.0)) + 1e-12)
    check("24k -> 8k: a 6 kHz tone is suppressed by more than 60 dB", attenuation < -60, round(attenuation, 1))
    # The telephone band is 300-3400 Hz; nothing above 3.4 kHz survives a G.711 line anyway.
    # Measured: -0.5 dB at 3400 Hz, -1.2 dB at 3500, -7.3 dB at 3800 (the transition band).
    edge = resample_pcm(tone(3400, 24000, 1.0), 24000, 8000)
    edge_db = 20 * np.log10(rms(edge) / rms(tone(3400, 24000, 1.0)))
    check("24k -> 8k: 3.4 kHz (top of the telephone band) within 1 dB", edge_db > -1.0, round(edge_db, 2))

    print("\nstreaming")
    rng = np.random.default_rng(7)
    speechlike = np.rint(rng.normal(0, 4000, 24000)).astype("<i2").tobytes()
    for src, dst in [(8000, 16000), (24000, 8000), (24000, 16000)]:
        whole = Resampler(src, dst).process(speechlike)
        chunked_rs = Resampler(src, dst)
        pieces, pos = [], 0
        while pos < len(speechlike):
            size = 2 * int(rng.integers(1, 400))  # uneven chunks, including single samples
            pieces.append(chunked_rs.process(speechlike[pos : pos + size]))
            pos += size
        chunked = b"".join(pieces)
        check(f"{src} -> {dst}: random chunk sizes give byte-identical output", chunked == whole,
              (len(chunked), len(whole)))

    rs = Resampler(8000, 16000)
    frames = [rs.process(tone(440, 8000, 0.02)) for _ in range(50)]
    check("8k -> 16k: every 20 ms phone frame yields exactly 20 ms of 16 kHz audio (640 bytes)",
          all(len(f) == 640 for f in frames), sorted({len(f) for f in frames}))

    print("\nedges")
    check("same rate is a passthrough", resample_pcm(b"\x01\x02\x03\x04", 8000, 8000) == b"\x01\x02\x03\x04")
    check("empty input gives empty output", Resampler(8000, 16000).process(b"") == b"")
    try:
        Resampler(8000, 16000).process(b"\x00")
        check("odd byte count is rejected", False)
    except ValueError:
        check("odd byte count is rejected", True)
    loud = np.full(8000, 32767, dtype="<i2").tobytes()
    out = samples(resample_pcm(loud, 8000, 16000))
    check("full-scale input clips instead of wrapping around", out.min() > 0, out.min())

    clip_cache()

    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
