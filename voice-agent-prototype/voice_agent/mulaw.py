"""G.711 mu-law <-> 16-bit linear PCM, in numpy.

Vobiz carries phone audio as 8 kHz mu-law: one byte per sample, 160 bytes per 20 ms. The
pipeline runs on 16-bit little-endian PCM, so every inbound frame is expanded here and every
outbound chunk compressed.

Not audioop: it was removed in Python 3.13, and the VPS may run 3.14. This is the same
algorithm audioop used (Sun Microsystems' g711.c, as in CPython's audioop.c), so the
output is byte-for-byte what audioop.lin2ulaw / ulaw2lin gave; test_mulaw.py checks every
one of the 65,536 inputs against it wherever audioop still exists.

Encoding drops the two lowest bits first (G.711 mu-law is a 14-bit code), with an
arithmetic shift, so -1 encodes as 0x7E rather than the 0x7F that a "negate, then shift"
implementation gives. Both are valid G.711; this one matches audioop.
"""

import numpy as np

_BIAS = 0x84  # 132, on the 16-bit scale
_CLIP = 8159  # largest 14-bit magnitude before the bias is added
# Upper end of each of the 8 segments, on the 14-bit scale after the bias.
_SEG_END = np.array([0x3F, 0x7F, 0xFF, 0x1FF, 0x3FF, 0x7FF, 0xFFF, 0x1FFF], dtype=np.int32)


def _decode_table() -> np.ndarray:
    u = ~np.arange(256, dtype=np.int32) & 0xFF  # mu-law stores every bit inverted
    t = (((u & 0x0F) << 3) + _BIAS) << ((u & 0x70) >> 4)
    return np.where(u & 0x80, _BIAS - t, t - _BIAS).astype("<i2")


def _encode(x: np.ndarray) -> np.ndarray:
    x = x.astype(np.int32) >> 2  # to 14 bits; arithmetic shift, as audioop did
    mask = np.where(x < 0, 0x7F, 0xFF)
    magnitude = np.minimum(np.abs(x), _CLIP) + (_BIAS >> 2)
    seg = np.searchsorted(_SEG_END, magnitude, side="left")  # first segment that holds it
    # seg 8 (only the clipped maximum reaches it) means "largest code", 0x7F before the mask
    uval = np.where(seg >= 8, 0x7F, (np.minimum(seg, 7) << 4) | ((magnitude >> (np.minimum(seg, 7) + 1)) & 0x0F))
    return (uval ^ mask).astype(np.uint8)


DECODE = _decode_table()  # mu-law byte -> 16-bit sample
ENCODE = _encode(np.arange(-32768, 32768, dtype=np.int32))  # (sample + 32768) -> mu-law byte


def ulaw_to_pcm16(ulaw: bytes) -> bytes:
    """mu-law bytes -> 16-bit little-endian PCM (twice as many bytes)."""
    return DECODE[np.frombuffer(ulaw, dtype=np.uint8)].tobytes()


def pcm16_to_ulaw(pcm: bytes) -> bytes:
    """16-bit little-endian PCM -> mu-law bytes (half as many)."""
    if len(pcm) % 2:
        raise ValueError("16-bit PCM must have an even number of bytes")
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.int32)
    return ENCODE[samples + 32768].tobytes()
