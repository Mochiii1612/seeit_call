"""Shapes the silence in streamed TTS audio: no dead air before speech, no over-long pauses.

Bulbul starts every piece it synthesizes with ~300 ms of silence, and pauses 300-800 ms at
commas and full stops even when given a whole reply at once. Cartesia's pauses on real
calls never exceeded 390 ms (median 225 ms). Measured on the same sentences, 19 Sep 2026.

    shaper = SilenceShaper(sample_rate=8000)
    for chunk in tts_chunks:
        out = shaper.feed(chunk)   # may be shorter than chunk, or empty
    out += shaper.flush()

Rules, applied per 10 ms frame, as the audio streams (nothing is held back once speech has
started, so it adds no latency):
  * before the first speech: silence is dropped except the last LEAD_MS, which is kept so
    the first syllable's onset is not clipped
  * inside the reply: a pause keeps its first KEEP_MS untouched; beyond that only one frame
    in COMPRESS is kept, and never more than MAX_PAUSE_MS in total. A 600 ms pause becomes
    330 ms, an 800 ms one 380 ms, and a 200 ms one is left exactly as it was.
Speech frames are never altered or reordered.
"""

from collections import deque

import numpy as np

SPEECH_RMS = 300.0  # a 10 ms frame louder than this (~ -41 dBFS) is speech
LEAD_MS = 40
KEEP_MS = 250
COMPRESS = 4
MAX_PAUSE_MS = 400
# Named settings for SARVAM_TTS_PAUSES. "tight" is the rule above, tuned toward Cartesia.
# "natural" only trims Bulbul's longest pauses; the dead air before speech goes either way.
PAUSE_STYLES = {
    "tight": {"keep_ms": KEEP_MS, "compress": COMPRESS, "max_pause_ms": MAX_PAUSE_MS},
    "natural": {"keep_ms": 400, "compress": 2, "max_pause_ms": 700},
}


class SilenceShaper:
    def __init__(self, sample_rate: int, *, lead_ms: int = LEAD_MS, keep_ms: int = KEEP_MS,
                 compress: int = COMPRESS, max_pause_ms: int = MAX_PAUSE_MS) -> None:
        self._frame_bytes = sample_rate // 100 * 2
        self._keep = keep_ms // 10
        self._compress = compress
        self._max = max_pause_ms // 10
        self._lead: deque[bytes] = deque(maxlen=lead_ms // 10)
        self._carry = b""
        self._started = False
        self._quiet_run = 0  # consecutive quiet frames seen in the current pause
        self._kept_in_run = 0  # of those, how many were passed on
        self.dropped_ms = 0  # for the log: silence removed so far

    def feed(self, pcm: bytes) -> bytes:
        data = self._carry + pcm
        cut = len(data) - len(data) % self._frame_bytes
        self._carry = data[cut:]
        out = []
        for i in range(0, cut, self._frame_bytes):
            frame = data[i : i + self._frame_bytes]
            if self._is_speech(frame):
                if not self._started:
                    self._started = True
                    out.extend(self._lead)
                    self._lead.clear()
                self._quiet_run = self._kept_in_run = 0
                out.append(frame)
            elif not self._started:
                if len(self._lead) == self._lead.maxlen:
                    self.dropped_ms += 10
                self._lead.append(frame)
            else:
                self._quiet_run += 1
                beyond = self._quiet_run - self._keep
                if self._kept_in_run < self._max and (beyond <= 0 or beyond % self._compress == 0):
                    self._kept_in_run += 1
                    out.append(frame)
                else:
                    self.dropped_ms += 10
        return b"".join(out)

    def flush(self) -> bytes:
        """The last partial frame, if it belongs to speech or to a pause still being kept."""
        tail, self._carry = self._carry, b""
        if not self._started or self._quiet_run > self._keep:
            return b""
        return tail

    @staticmethod
    def _is_speech(frame: bytes) -> bool:
        x = np.frombuffer(frame, dtype="<i2").astype(np.float64)
        return float(np.sqrt(np.mean(x * x))) > SPEECH_RMS
