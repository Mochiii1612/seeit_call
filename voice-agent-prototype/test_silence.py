"""Standalone check for voice_agent/silence.py. No network needed.

    python test_silence.py
"""

import random
import sys

import numpy as np

from voice_agent.silence import SilenceShaper

RATE = 8000
failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def speech(ms: int, seed: int = 0) -> bytes:
    """Loud, varying signal standing in for speech (every sample distinct, so order shows)."""
    n = RATE * ms // 1000
    t = np.arange(n) + seed * 7919
    return (6000 * np.sin(t * 0.21) + 2000 * np.sin(t * 0.037) + (t % 97)).astype("<i2").tobytes()


def quiet(ms: int, noise: int = 0) -> bytes:
    n = RATE * ms // 1000
    return (np.random.default_rng(ms).integers(-noise, noise + 1, n) if noise else np.zeros(n)).astype("<i2").tobytes()


def shape(pcm: bytes, chunk: int | None = None) -> bytes:
    s = SilenceShaper(RATE)
    if chunk is None:
        return s.feed(pcm) + s.flush()
    return b"".join(s.feed(pcm[i : i + chunk]) for i in range(0, len(pcm), chunk)) + s.flush()


def ms(pcm: bytes) -> int:
    return len(pcm) * 1000 // (2 * RATE)


def main() -> None:
    print("leading silence")
    a = speech(500)
    out = shape(quiet(300) + a)
    check("300 ms of silence before speech -> 40 ms", out == quiet(300)[-2 * RATE * 40 // 1000:] + a, ms(out) - 500)
    out = shape(quiet(300, noise=40) + a)
    check("low hiss counts as silence too", ms(out) == 540, ms(out))
    check("no silence before speech -> nothing added", shape(a) == a)

    print("\npauses inside the reply")
    for pause, expected in [(100, 100), (200, 200), (250, 250), (400, 280), (600, 330), (800, 380), (1500, 400)]:
        out = shape(speech(300, 1) + quiet(pause) + speech(300, 2))
        check(f"{pause:4} ms pause -> {expected} ms", ms(out) - 600 == expected, ms(out) - 600)

    print("\nspeech is never altered")
    parts = [quiet(320)] + [p for k in range(6) for p in (speech(random.Random(k).choice([90, 400, 1200]), k),
                                                          quiet(random.Random(k).choice([60, 180, 700, 950])))]
    pcm = b"".join(parts)
    out = shape(pcm)
    frames = lambda b: [b[i:i + 160] for i in range(0, len(b) - len(b) % 160, 160)]
    loud = lambda b: [f for f in frames(b) if np.abs(np.frombuffer(f, "<i2")).max() > 1000]
    check("every speech frame survives, in order", loud(out) == loud(pcm))
    check("and only silence was removed", ms(pcm) - ms(out) > 0 and len(loud(out)) == len(loud(pcm)))

    print("\nstreaming")
    for chunk in (1, 2, 159, 160, 161, 1000, 8800):
        check(f"fed {chunk} bytes at a time -> identical output", shape(pcm, chunk) == out)
    check("silence only -> nothing", shape(quiet(800)) == b"")
    tail = speech(505)  # ends in a partial 10 ms frame
    check("a partial final frame of speech is kept", shape(tail) == tail)

    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
