"""How long callers waited for replies, from the agent's log: ./deploy.sh latency.

    journalctl -u trana-agent -o cat --since -7d | python -m voice_agent.latency_report

Reads the "turn reply-N latency" blocks finish_turn writes (exotel_app.py) and prints, for
each silence setting the calls used (the STT line's silence_duration_ms), the median and the
90th percentile of every stage, and how many replies went out within 700 and 800 ms. Prints
times and numbers only: never what anyone said.

Two clocks, as in the log:
  * from Sarvam's end of speech to the reply's first audio sent: what the agent controls;
  * from the caller going quiet: that plus the silence wait, which is what the caller hears
    (before Vobiz and the phone network, which the log cannot see).
Turns that searched the web are left out (the caller hears a filler line first), and so are
turns held until the greeting or a nudge had played: they are counted on their own line.
"""

from __future__ import annotations

import re
import statistics
import sys
from dataclasses import dataclass, field
from typing import Iterable, TextIO

STAGES = (
    ("stt", "STT: end of speech -> final transcript"),
    ("held", "held: the greeting or a nudge was still playing"),
    ("llm", "LLM: transcript -> first token"),
    ("tts", "TTS: first token -> first audio"),
    ("send", "first audio chunk -> sent to"),
    ("reply", "Sarvam end-of-speech -> reply audio on the wire"),
    ("quiet", "caller went quiet -> reply audio"),
)
NAMES = {"stt": "STT (end of speech -> text)", "held": "held for the greeting",
         "llm": "LLM (text -> first word)", "tts": "TTS (first word -> first audio)",
         "send": "our server (audio -> sent)", "reply": "end of speech -> reply sent",
         "quiet": "caller went quiet -> reply sent"}
LIMITS_MS = (700, 800)

_BLOCK = re.compile(r"^(\d\d:\d\d:\d\d)\.\d+ \[\s*[\d.]+ s\] turn (\S+) latency\s*$")
_ROW = re.compile(r"^\s{4}(.+?)\s+(-?\d+) ms")
_SILENCE = re.compile(r"silence_duration_ms=(\d+)")
_SEARCH = re.compile(r"web search|search asked")


@dataclass
class Turn:
    at: str  # HH:MM:SS, from the log
    name: str
    silence_ms: int | None
    ms: dict[str, int] = field(default_factory=dict)
    searched: bool = False

    @property
    def held(self) -> bool:
        return "held" in self.ms


def parse(lines: Iterable[str]) -> list[Turn]:
    turns: list[Turn] = []
    silence: int | None = None
    turn: Turn | None = None
    for line in lines:
        line = line.rstrip("\n")
        if (m := _SILENCE.search(line)) and "STT: Sarvam" in line:
            silence, turn = int(m.group(1)), None
            continue
        if m := _BLOCK.match(line):
            turn = Turn(m.group(1), m.group(2), silence)
            turns.append(turn)
            continue
        if turn is None:
            continue
        if not line.startswith("    "):
            turn = None  # the block has ended
            continue
        if _SEARCH.search(line):
            turn.searched = True
        if m := _ROW.match(line):
            label, value = m.group(1).strip(), int(m.group(2))
            for key, start in STAGES:
                if label.startswith(start):
                    turn.ms[key] = value
                    break
    return turns


def _percentile(values: list[int], share: float) -> int:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(share * len(ordered)))]


def summary(turns: list[Turn]) -> list[str]:
    """The report, as lines of text."""
    out: list[str] = []
    measured = [t for t in turns if "reply" in t.ms]
    if not measured:
        return ["  no measured replies in this part of the log"]
    for silence in sorted({t.silence_ms for t in measured}, key=lambda s: (s is None, s or 0)):
        group = [t for t in measured if t.silence_ms == silence]
        plain = [t for t in group if not t.searched and not t.held]
        setting = f"silence wait {silence} ms" if silence is not None else "silence wait not in the log"
        out.append(f"  {setting}: {len(plain)} replies"
                   + (f" (and {sum(t.searched for t in group)} that searched the web, left out)"
                      if any(t.searched for t in group) else ""))
        if not plain:
            continue
        out.append(f"    {'':34s}{'median':>8s}{'slowest 10% from':>18s}")
        for key, _ in STAGES:
            values = [t.ms[key] for t in plain if key in t.ms]
            if values and key != "held":
                out.append(f"    {NAMES[key]:34s}{statistics.median(values):6.0f} ms{_percentile(values, .9):12d} ms")
        replies = [t.ms["reply"] for t in plain]
        quiet = [t.ms["quiet"] for t in plain if "quiet" in t.ms]
        for limit in LIMITS_MS:
            out.append(f"    within {limit} ms of the end of speech: {sum(v <= limit for v in replies)} of {len(replies)}"
                       + (f"; of the caller going quiet: {sum(v <= limit for v in quiet)} of {len(quiet)}" if quiet else ""))
        held = [t for t in group if t.held and not t.searched]
        if held:
            out.append(f"    {len(held)} more held until the greeting or a nudge had played "
                       f"(median {statistics.median(t.ms['held'] for t in held):.0f} ms held); not counted above")
        slow = sorted(plain, key=lambda t: t.ms["reply"], reverse=True)[:5]
        slow = [t for t in slow if t.ms["reply"] > LIMITS_MS[-1]]
        if slow:
            out.append("    slowest:")
            for t in slow:
                stage = max(("stt", "llm", "tts", "send"), key=lambda k: t.ms.get(k, 0))
                out.append(f"      {t.at} {t.name:9s} {t.ms['reply']:5d} ms, mostly {NAMES[stage]} "
                           f"({t.ms.get(stage, 0)} ms)")
    return out


def main(stream: TextIO = sys.stdin) -> int:
    print("\n".join(summary(parse(stream))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
