"""Sample-rate conversion for 16-bit mono PCM.

On a phone call the live audio needs no conversion: Exotel streams 8 kHz, Sarvam accepts
8 kHz, and Cartesia can synthesize at 8 kHz. Upsampling phone audio to 16 kHz for STT would
add latency and no information — a PSTN line has nothing above 4 kHz to recover.

What does need converting is audio made for the local speaker path: the cached goodbye
clips and other pre-synthesized prompts, stored at 24 kHz.

Why not audioop.ratecv: it is gone in Python 3.13, and it does not low-pass before
decimating. Cartesia's 24 kHz output has energy up to 12 kHz, and folding that down to an
8 kHz line without a filter comes out as audible hiss.

This is a windowed-sinc polyphase filter. It is streaming-safe: audio fed in chunks of any
size produces exactly the same samples as the whole signal fed at once, so there are no
clicks at 20 ms frame boundaries.
"""

import asyncio
import math
import threading
from collections import OrderedDict

import numpy as np


class Resampler:
    """Streaming rational resampler: call process() with successive PCM chunks."""

    def __init__(
        self,
        in_rate: int,
        out_rate: int,
        *,
        zero_crossings: int = 16,
        cutoff: float = 0.94,
        kaiser_beta: float = 8.6,
    ) -> None:
        if in_rate <= 0 or out_rate <= 0:
            raise ValueError(f"sample rates must be positive, got {in_rate} -> {out_rate}")
        self.in_rate = in_rate
        self.out_rate = out_rate

        g = math.gcd(in_rate, out_rate)
        self._up = out_rate // g  # L: zero-stuffing factor
        self._down = in_rate // g  # M: decimation factor
        self.passthrough = in_rate == out_rate
        if self.passthrough:
            return

        L, M = self._up, self._down
        # Every phase gets the same number of taps, spanning `zero_crossings` lobes of the
        # sinc on each side at the lower of the two rates.
        per_phase = math.ceil((2 * zero_crossings * max(L, M) + 1) / L)
        n_taps = per_phase * L
        self._centre = (n_taps - 1) / 2

        # Cutoff just below the lower Nyquist frequency, in cycles per upsampled sample.
        fc = cutoff * 0.5 / max(L, M)
        i = np.arange(n_taps) - self._centre
        h = 2 * fc * np.sinc(2 * fc * i) * np.kaiser(n_taps, kaiser_beta)

        # bank[phase, j] = h[phase + j*L]. Normalizing each phase to unit DC gain removes
        # the small per-phase ripple that would otherwise show up as a faint tone at L.
        bank = h.reshape(per_phase, L).T.copy()
        bank /= bank.sum(axis=1, keepdims=True)
        self._bank = bank
        self._per_phase = per_phase
        self._taps = np.arange(per_phase)

        # Input history, with the absolute index of its first sample. Starting with
        # per_phase-1 zeros of history means the first outputs need no special case.
        self._buf = np.zeros(per_phase - 1)
        self._base = -(per_phase - 1)
        self._received = 0
        self._t = 0  # position of the next output, in upsampled samples

    @property
    def delay_samples(self) -> float:
        """Group delay, in output samples."""
        return 0.0 if self.passthrough else self._centre / self._down

    def process(self, pcm: bytes) -> bytes:
        if self.passthrough:
            return pcm
        if len(pcm) % 2:
            raise ValueError("16-bit PCM must have an even number of bytes")
        if not pcm:
            return b""

        x = np.frombuffer(pcm, dtype="<i2").astype(np.float64)
        self._buf = np.concatenate((self._buf, x))
        self._received += x.size

        L, M = self._up, self._down
        # The newest output that is fully backed by real input.
        last_t = self._received * L - 1
        if self._t > last_t:
            return b""
        count = (last_t - self._t) // M + 1

        t = self._t + M * np.arange(count)
        n = t // L
        window = self._buf[n[:, None] - self._taps[None, :] - self._base]
        y = np.einsum("kj,kj->k", window, self._bank[t % L])

        self._t += M * count
        drop = self._t // L - (self._per_phase - 1) - self._base
        if drop > 0:
            self._buf = self._buf[drop:]
            self._base += drop

        return np.clip(np.rint(y), -32768, 32767).astype("<i2").tobytes()


def resample_pcm(pcm: bytes, in_rate: int, out_rate: int) -> bytes:
    """Convert a whole clip, with the filter delay removed and the length exact."""
    resampler = Resampler(in_rate, out_rate)
    if resampler.passthrough:
        return pcm

    n_in = len(pcm) // 2
    expected = round(n_in * out_rate / in_rate)
    tail = bytes(2 * (resampler._per_phase + 1))  # flush the filter's delay line

    out = np.frombuffer(resampler.process(pcm[: 2 * n_in] + tail), dtype="<i2")
    skip = round(resampler.delay_samples)
    return out[skip : skip + expected].tobytes()


# ------------------------------------------------------------------ clips at the line's rate
#
# A recorded clip (a greeting, a nudge) is stored at 24 kHz and played at the line's rate.
# Converting a 5 s greeting takes tens of milliseconds of CPU, and done on the event loop at a
# call's start it stalled every other call's audio for that long. So a clip is converted once,
# off the event loop, and kept: at start-up for the fallback employee's clips, when routing
# first loads an employee's, and otherwise on the first call that needs it (in a thread).
#
# The cache is keyed by the clip's bytes themselves (CPython keeps a bytes object's hash, and a
# lookup with the same object compares by identity), so a re-recorded greeting is a new entry,
# never a stale one. It holds at most CACHE_CLIPS clips, the least recently used going first.


CACHE_CLIPS = 64
_at_rate: OrderedDict[tuple[bytes, int, int], bytes] = OrderedDict()
_lock = threading.Lock()
conversions = 0  # how many clips were actually converted, for the tests


def cached_at_rate(pcm: bytes, in_rate: int, out_rate: int) -> bytes | None:
    """The clip at `out_rate` if it is already converted (or needs no conversion), else None."""
    if in_rate == out_rate or not pcm:
        return pcm
    with _lock:
        found = _at_rate.get((pcm, in_rate, out_rate))
        if found is not None:
            _at_rate.move_to_end((pcm, in_rate, out_rate))
        return found


def warm_at_rate(pcm: bytes, in_rate: int, out_rate: int) -> bytes:
    """Converts and keeps the clip; blocking, so call it from a thread or at start-up."""
    global conversions
    found = cached_at_rate(pcm, in_rate, out_rate)
    if found is not None:
        return found
    out = resample_pcm(pcm, in_rate, out_rate)
    with _lock:
        conversions += 1
        _at_rate[(pcm, in_rate, out_rate)] = out
        while len(_at_rate) > CACHE_CLIPS:
            _at_rate.popitem(last=False)
    return out


async def at_rate(pcm: bytes, in_rate: int, out_rate: int) -> bytes:
    """The clip at `out_rate`: from the cache, or converted in a thread (never on the loop)."""
    found = cached_at_rate(pcm, in_rate, out_rate)
    if found is not None:
        return found
    return await asyncio.to_thread(warm_at_rate, pcm, in_rate, out_rate)
