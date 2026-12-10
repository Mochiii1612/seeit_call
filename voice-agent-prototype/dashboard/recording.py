"""A call's recording for the Conversation page: the caller's and the agent's audio mixed into
one WAV, made on demand from the two files the agent wrote.

    wav = mixed(recordings_root, "vobiz/20261208-101500_<call id>")   # bytes, or None

The agent writes recordings/<provider>/<stem>_in.wav (the caller, continuous from their first
audio) and _out.wav (everything it sent, back to back with no gaps), and, for calls written to
Postgres, _timeline.json: when each stretch of its audio played, in seconds of the call. The
caller's file starts at in_starts_at; each stretch of the agent's is laid over it at its time.
A stretch that a later one starts inside was cut short on the line (the caller talked over it
and the rest was cleared), so it is cut there too.

The path comes from the calls row (read under row-level security, so only the workspace's own
calls), and is checked again here: one provider folder, one plain file name, under the root.
"""

from __future__ import annotations

import io
import json
import re
import wave
from pathlib import Path

import numpy as np

STEM = re.compile(r"(exotel|vobiz)/[A-Za-z0-9._-]{1,160}")
MAX_BYTES = 64 * 1024 * 1024  # a two-hour call at 8 kHz is ~115 MB for both: refuse past this


def _read(path: Path) -> tuple[np.ndarray, int] | None:
    try:
        if path.stat().st_size > MAX_BYTES:
            return None
        with wave.open(str(path), "rb") as w:
            if (w.getnchannels(), w.getsampwidth()) != (1, 2):
                return None
            return np.frombuffer(w.readframes(w.getnframes()), "<i2"), w.getframerate()
    except (OSError, EOFError, wave.Error):
        return None


def files(root: Path, stem: str) -> tuple[Path, Path, Path] | None:
    """The call's three files, if `stem` is a recording's name under `root`."""
    if not STEM.fullmatch(stem or "") or ".." in stem:
        return None
    base = (root / stem).resolve()
    if not base.is_relative_to(root.resolve()):
        return None
    return (base.with_name(base.name + "_in.wav"), base.with_name(base.name + "_out.wav"),
            base.with_name(base.name + "_timeline.json"))


def mix(caller: np.ndarray, agent: np.ndarray, rate: int, timeline: dict) -> np.ndarray:
    """The two tracks as one, the agent's stretches placed by `timeline`."""
    starts = float(timeline.get("in_starts_at") or 0.0)
    segments = sorted((int(offset) // 2, float(at)) for offset, at in timeline.get("out") or [])
    placed: list[tuple[int, np.ndarray]] = []
    for i, (first, at) in enumerate(segments):
        last = segments[i + 1][0] if i + 1 < len(segments) else len(agent)
        piece = agent[first:last]
        position = round((at - starts) * rate)
        if position < 0:
            piece, position = piece[-position:], 0
        placed.append((position, piece))
    for i in range(len(placed) - 1):  # cut short where the next stretch began
        position, piece = placed[i]
        room = placed[i + 1][0] - position
        if 0 <= room < len(piece):
            placed[i] = (position, piece[:room])
    total = max([len(caller)] + [p + len(s) for p, s in placed])
    out = np.zeros(total, np.int32)
    out[:len(caller)] += caller
    for position, piece in placed:
        out[position:position + len(piece)] += piece
    return np.clip(out, -32768, 32767).astype("<i2")


def agent_spans(root: Path, stem: str) -> tuple[float, list[tuple[float, float]]]:
    """(in_starts_at, when the agent's audio played): each stretch as (start, end) in seconds of
    the call, cut short where the next began, as mix() places them. The mixed recording's second
    0 is the call's second in_starts_at. (0.0, []) if the call has no timeline."""
    paths = files(root, stem)
    if paths is None:
        return 0.0, []
    try:
        timeline = json.loads(paths[2].read_text())
        with wave.open(str(paths[1]), "rb") as w:
            rate, frames = w.getframerate(), w.getnframes()
    except (OSError, ValueError, EOFError, wave.Error):
        return 0.0, []
    segments = sorted((int(offset) // 2, float(at)) for offset, at in timeline.get("out") or [])
    spans = []
    for i, (first, at) in enumerate(segments):
        last = segments[i + 1][0] if i + 1 < len(segments) else frames
        end = at + max(0, last - first) / rate
        if i + 1 < len(segments):
            end = min(end, max(at, segments[i + 1][1]))
        spans.append((at, end))
    return float(timeline.get("in_starts_at") or 0.0), spans


def mixed(root: Path, stem: str) -> bytes | None:
    """The mixed recording as a WAV file, or None if it is not there (or not readable)."""
    paths = files(root, stem)
    if paths is None:
        return None
    caller, agent = _read(paths[0]), _read(paths[1])
    try:
        timeline = json.loads(paths[2].read_text())
    except (OSError, ValueError):
        return None
    if caller is None or agent is None or caller[1] != agent[1]:
        return None
    pcm = mix(caller[0], agent[0], caller[1], timeline)
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(caller[1])
        w.writeframes(pcm.tobytes())
    return buffer.getvalue()
