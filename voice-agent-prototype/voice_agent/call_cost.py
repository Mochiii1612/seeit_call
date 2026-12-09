"""What a call cost us: its usage, priced with the rates in voice_agent/assets/rates.json.

    uses = collect(provider="vobiz", seconds=105.8, stt=stt, tts=tts, llm=llm)  # after the call, in a thread
    cost = price(uses)      # Cost: rupees per part (line, speech recognition, voice, AI replies,
                            # after-call notes) and in all, and which parts are estimates

Usage is stored, never money: in the ops history (data/calls.db, calls.usage) for every call,
and in Postgres (usage_log rows with the call's id) when calls go there (CALLS_TO_PG=1,
voice_agent/call_records.py). Rupees are worked out when a page shows them, from the rates
file as it is then, so a corrected rate re-prices past calls too; the page says which rates
it used (as_of).

Measured, and estimated:
  * the line: the call's length, rounded up to the provider's billing step (rates.json);
  * speech recognition: the audio sent to Sarvam, to the byte;
  * voice: the characters sent to the TTS; recorded clips (greeting, nudges, goodbyes) are
    not sent, so cost nothing here;
  * LLM: the provider's own token counts when a request runs to its end, like the post-call
    notes. A reply the agent stops early (at its first question, at the length limit, a
    barge-in) is closed before the counts come, and on 9 Dec 2026 that was 54 replies in 55.
    Those are estimated from the text sent and received (conversation.estimate_tokens, which
    runs a little high), scaled by the call's own counted requests if it has any, and given
    no cache discount. Output the model made after we closed the stream is not seen. A part
    with any estimate in it says so.

Calls from before this was recorded (the ops history) are estimated from what is left
(history_uses): the line and speech recognition from the call's length, the voice from the
replies' text, and the LLM from the agent's log (journalctl), which still has each request,
the size of its history and, now and then, real counts. A call whose log is gone has no LLM
part, and its total says it is incomplete.

    python -m voice_agent.call_cost history [--journal FILE|-] [--write]   # the ops history's costs
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sqlite3
import statistics
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path

from voice_agent.conversation import estimate_tokens

RATES_FILE = Path(os.getenv("RATES_FILE") or Path(__file__).resolve().parent / "assets" / "rates.json")
PARTS = {"line": "Phone line", "stt": "Speech recognition", "tts": "Voice", "llm": "AI replies",
         "details": "After-call notes"}
CALIBRATION = (0.5, 1.5)  # how far a call's counted requests may scale its estimated ones
DEFAULT_PROMPT_TOKENS = 2000  # history: a request's fixed part (prompt, facts) when no log counts it
HISTORY_STT = "sarvam:saaras:v4"
HISTORY_TTS = "sarvam:bulbul:v3"


@dataclass(frozen=True)
class Use:
    """One part of one call's usage: a usage_log row (kind 'call_<part>') or an ops history entry."""

    part: str  # a key of PARTS
    model: str = ""  # "vobiz", "sarvam:saaras:v4", "sarvam:bulbul:v3", "sarvam:qwen38-27b"
    input_tokens: int = 0  # including the cached ones
    cached_tokens: int = 0
    output_tokens: int = 0
    characters: int = 0
    audio_seconds: float = 0.0
    billed_minutes: float = 0.0
    estimated: bool = False

    def as_dict(self) -> dict:
        return {k: v for k, v in asdict(self).items() if v or k in ("part", "model")}

    @classmethod
    def from_dict(cls, d: dict) -> "Use":
        return cls(**{k: d[k] for k in cls.__dataclass_fields__ if k in d})


# ---------------------------------------------------------------------------- rates

_rates_cache: dict[Path, tuple[float, dict]] = {}


def load_rates(path: Path | str | None = None) -> dict:
    """rates.json, read again when it changes."""
    path = Path(path or RATES_FILE)
    mtime = path.stat().st_mtime
    hit = _rates_cache.get(path)
    if hit is None or hit[0] != mtime:
        hit = _rates_cache[path] = (mtime, json.loads(path.read_text(encoding="utf-8")))
    return hit[1]


def billed_minutes(seconds: float, increment_s: int = 60) -> float:
    """A call's length as the line bills it: rounded up to whole steps (a minute by default)."""
    if seconds <= 0:
        return 0.0
    step = max(1, int(increment_s or 60))
    return round(math.ceil(seconds / step - 1e-9) * step / 60, 2)


def provider_of(source: str) -> str:
    """The line provider from an ops call's source ("vobiz (agent)", "phone" for Exotel)."""
    source = (source or "").lower()
    return "vobiz" if "vobiz" in source else "exotel" if ("exotel" in source or source.startswith("phone")) else ""


def line_use(provider: str, seconds: float, rates: dict, *, estimated: bool = False) -> Use:
    step = ((rates.get("line") or {}).get(provider) or {}).get("increment_s", 60)
    return Use("line", provider, billed_minutes=billed_minutes(seconds, step), estimated=estimated)


# ---------------------------------------------------------------------------- a call that just ended

def tts_model(tts) -> str:
    name = type(tts).__name__.lower()
    vendor = "sarvam" if "sarvam" in name else "cartesia" if "cartesia" in name else name.removesuffix("tts")
    return f"{vendor}:{getattr(tts, 'model', '')}"


def llm_uses(spent) -> list[Use]:
    """The LLM parts from a client's requests (llm.LlmRequest): counted where the provider
    counted, estimated elsewhere. Blocking (estimate_tokens walks every character): call it
    in a worker thread."""
    if not spent:
        return []
    est_in = [sum(estimate_tokens(t) for t in r.sent) for r in spent]
    est_out = [estimate_tokens(r.received) if r.received else 0 for r in spent]

    def ratio(pairs: list[tuple[int, int]]) -> float:
        measured, estimated = sum(m for m, _ in pairs), sum(e for _, e in pairs)
        return min(max(measured / estimated, CALIBRATION[0]), CALIBRATION[1]) if measured and estimated else 1.0

    scale = {}
    for model in {r.model for r in spent}:
        counted = [i for i, r in enumerate(spent) if r.model == model and r.input_tokens is not None]
        scale[model] = (ratio([(spent[i].input_tokens, est_in[i]) for i in counted]),
                        ratio([(spent[i].output_tokens or 0, est_out[i]) for i in counted]))
    groups: dict[tuple[str, str], list] = {}
    for i, r in enumerate(spent):
        g = groups.setdefault(("details" if r.purpose == "details" else "llm", r.model), [0, 0, 0, False])
        if r.input_tokens is not None:
            g[0] += r.input_tokens
            g[1] += r.cached_tokens or 0
            g[2] += r.output_tokens or 0
        else:
            g[0] += round(est_in[i] * scale[r.model][0])
            g[2] += round(est_out[i] * scale[r.model][1])
            g[3] = True
    return [Use(part, model, input_tokens=a, cached_tokens=b, output_tokens=c, estimated=e)
            for (part, model), (a, b, c, e) in groups.items()]


def collect(*, provider: str, seconds: float, stt=None, tts=None, llm=None, rates: dict | None = None) -> list[Use]:
    """A finished call's usage, from its own clients' counters. Blocking: run it in a thread."""
    rates = rates if rates is not None else load_rates()
    uses = [line_use(provider, seconds, rates)] if seconds > 0 and provider else []
    if stt is not None and getattr(stt, "audio_bytes", 0):
        uses.append(Use("stt", f"sarvam:{stt.model}", audio_seconds=round(stt.audio_seconds, 2)))
    if tts is not None and getattr(tts, "characters_sent", 0):
        uses.append(Use("tts", tts_model(tts), characters=tts.characters_sent))
    return uses + llm_uses(getattr(llm, "spent", None) or [])


# ---------------------------------------------------------------------------- pricing

@dataclass(frozen=True)
class Part:
    part: str
    label: str
    rupees: float | None  # None: no rate for (one of) its models
    estimated: bool
    detail: str  # "2 min", "1,234 characters", "12,345 tokens in (1,000 cached), 456 out"


@dataclass(frozen=True)
class Cost:
    parts: tuple[Part, ...] = ()
    total: float = 0.0  # the parts that have a price
    complete: bool = True  # every part priced
    estimated: bool = False  # some part is an estimate
    as_of: str = ""  # the rates' date

    def as_dict(self) -> dict:
        return {"parts": [asdict(p) for p in self.parts], "total": round(self.total, 4), "complete": self.complete,
                "estimated": self.estimated, "as_of": self.as_of}


def _rate(table: dict, model: str, key: str, usd: float) -> float | None:
    entry = table.get(model) or {}
    if entry.get(f"rupees_{key}") is not None:
        return float(entry[f"rupees_{key}"])
    if entry.get(f"usd_{key}") is not None and usd:
        return float(entry[f"usd_{key}"]) * usd
    return None


def rupees_for(use: Use, rates: dict) -> float | None:
    usd = float(rates.get("usd_to_inr") or 0)
    if use.part == "line":
        per = _rate(rates.get("line") or {}, use.model, "per_minute", usd)
        return None if per is None else use.billed_minutes * per
    if use.part == "stt":
        per = _rate(rates.get("stt") or {}, use.model, "per_minute", usd)
        return None if per is None else use.audio_seconds / 60 * per
    if use.part == "tts":
        per = _rate(rates.get("tts") or {}, use.model, "per_1k_characters", usd)
        return None if per is None else use.characters / 1000 * per
    table = rates.get("llm") or {}
    per_in, per_out = _rate(table, use.model, "per_1m_input", usd), _rate(table, use.model, "per_1m_output", usd)
    if per_in is None or per_out is None:
        return None
    per_cached = _rate(table, use.model, "per_1m_cached", usd)
    per_cached = per_in if per_cached is None else per_cached
    cached = min(use.cached_tokens, use.input_tokens)
    return ((use.input_tokens - cached) * per_in + cached * per_cached + use.output_tokens * per_out) / 1e6


def _detail(use: Use) -> str:
    if use.part == "line":
        return f"{use.billed_minutes:g} min billed"
    if use.part == "stt":
        s = round(use.audio_seconds)
        return f"{s // 60} min {s % 60} s of audio" if s >= 60 else f"{s} s of audio"
    if use.part == "tts":
        return f"{use.characters:,} characters"
    cached = f" ({use.cached_tokens:,} cached)" if use.cached_tokens else ""
    return f"{use.input_tokens:,} tokens in{cached}, {use.output_tokens:,} out"


def price(uses, rates: dict | None = None) -> Cost:
    rates = rates if rates is not None else load_rates()
    by_part: dict[str, list[Use]] = {}
    for use in uses:
        by_part.setdefault(use.part, []).append(use)
    parts = []
    for key, label in PARTS.items():
        group = by_part.get(key)
        if not group:
            continue
        amounts = [rupees_for(u, rates) for u in group]
        parts.append(Part(key, label, None if any(a is None for a in amounts) else sum(amounts),
                          any(u.estimated for u in group), "; ".join(_detail(u) for u in group)))
    return Cost(tuple(parts), sum(p.rupees for p in parts if p.rupees is not None),
                all(p.rupees is not None for p in parts), any(p.estimated for p in parts), rates.get("as_of", ""))


def rupees_text(amount: float | None) -> str:
    """₹ to the paisa, and under a paisa as such: "₹1.31", "₹0.07", "< ₹0.01", "—" for no price."""
    if amount is None:
        return "—"
    if 0 < amount < 0.005:
        return "< ₹0.01"
    return f"₹{amount:,.2f}"


# ---------------------------------------------------------------------------- calls from before

@dataclass
class CallLog:
    """What the agent's log says about one call (parse_journal)."""

    llm: str = ""  # "<provider>:<model>", resolved against rates.json
    stt: str = ""
    tts: str = ""
    employee: str = ""
    # (history tokens the agent estimated, input, cached, output): counts None when not given
    requests: list[tuple[int, int | None, int, int | None]] = field(default_factory=list)
    details: tuple[int, int] | None = None  # the post-call notes' (input, output) tokens


_START = re.compile(r"(?:Vobiz|Exotel): start\s+(?:call_uuid|call_sid)=(\S+)")
_PIPELINE = re.compile(r"pipeline: Sarvam -> (\w+) (\S+) -> (\w+) (\S+)(?:.*?employee (\S+))?")  # no employee before 8 Dec
_STT = re.compile(r"STT: Sarvam (\S+),")
_REQUEST = re.compile(r"LLM request: \d+ earlier turns of this call in context \(~(\d+) tokens\)")
_FINISH = re.compile(r"LLM finish: (.*)")
_COUNTS = re.compile(r"tokens (\d+) in(?: \((\d+) cached\))? \+ (\d+)")
_DETAILS = re.compile(r"details: .*\((\d+) \+ (\d+) tokens\)")
_END = re.compile(r"call summary: ")


def resolve_llm(provider: str, model: str, rates: dict) -> str:
    """rates.json's key for a model the log names; the log's "Groq" label was wrong for Sarvam's."""
    table = rates.get("llm") or {}
    matches = [k for k in table if k.split(":", 1)[1] == model]
    return matches[0] if len(matches) == 1 else f"{provider.lower()}:{model}"


def parse_journal(lines, rates: dict) -> dict[str, CallLog]:
    """CallLog per call id, from `journalctl -u trana-agent -o cat` output."""
    logs: dict[str, CallLog] = {}
    current: CallLog | None = None
    for line in lines:
        if m := _START.search(line):
            current = logs[m.group(1)] = CallLog()
            continue
        if current is None:
            continue
        if m := _PIPELINE.search(line):
            current.llm = resolve_llm(m.group(1), m.group(2), rates)
            current.tts = f"{m.group(3).lower()}:{m.group(4)}"
            current.employee = m.group(5) or ""
        elif m := _STT.search(line):
            current.stt = f"sarvam:{m.group(1)}"
        elif m := _REQUEST.search(line):
            current.requests.append((int(m.group(1)), None, 0, None))
        elif (m := _FINISH.search(line)) and current.requests:
            if (c := _COUNTS.search(m.group(1))) and current.requests[-1][1] is None:
                current.requests[-1] = (current.requests[-1][0], int(c.group(1)), int(c.group(2) or 0), int(c.group(3)))
        elif m := _DETAILS.search(line):
            current.details = (int(m.group(1)), int(m.group(2)))
        elif _END.search(line):
            current = None
    return logs


def prompt_sizes(logs: dict[str, CallLog]) -> dict[tuple[str, str], int]:
    """The fixed part of a request (system prompt and facts), per (employee, model): what the
    provider counted minus the history the agent estimated, over every counted request."""
    seen: dict[tuple[str, str], list[int]] = {}
    for log in logs.values():
        for history, counted, _, _ in log.requests:
            if counted is not None:
                seen.setdefault((log.employee, log.llm), []).append(max(0, counted - history))
                seen.setdefault(("", ""), []).append(max(0, counted - history))
    return {k: round(statistics.median(v)) for k, v in seen.items()}


def history_uses(call: dict, log: CallLog | None, rates: dict, sizes: dict | None = None) -> list[Use]:
    """An ops history call's usage, estimated (see the module docstring)."""
    seconds = (call["ended"] - call["started"]) if call.get("ended") and call.get("started") else 0.0
    provider = provider_of(call.get("source", ""))
    uses = []
    if seconds > 0 and provider:
        uses.append(line_use(provider, seconds, rates))  # the length is known: as measured as live
    if seconds > 0:
        uses.append(Use("stt", (log.stt if log and log.stt else HISTORY_STT), audio_seconds=round(seconds, 2),
                        estimated=True))
    turns = call.get("turns") or []
    spoken = [(t.get("reply") or "").removesuffix(" …") for t in turns]
    characters = sum(len(s) for s in spoken if s and not s.startswith("("))
    if characters:
        uses.append(Use("tts", (log.tts if log and log.tts else HISTORY_TTS), characters=characters, estimated=True))
    if log is None or not log.llm:
        return uses
    if log.requests:
        sizes = sizes or {}
        base = sizes.get((log.employee, log.llm)) or sizes.get(("", "")) or DEFAULT_PROMPT_TOKENS
        raw_out = sum(estimate_tokens(t.get("raw") or "") for t in turns if t.get("raw"))
        counted = [r for r in log.requests if r[1] is not None]
        guessed = len(log.requests) - len(counted)
        input_tokens = sum(r[1] for r in counted) + sum(base + r[0] for r in log.requests if r[1] is None)
        output = sum(r[3] or 0 for r in counted) + round(raw_out * guessed / len(log.requests))
        uses.append(Use("llm", log.llm, input_tokens=input_tokens, cached_tokens=sum(r[2] for r in counted),
                        output_tokens=output, estimated=guessed > 0))
    if log.details:
        uses.append(Use("details", log.llm, input_tokens=log.details[0], output_tokens=log.details[1]))
    return uses


def _history(args) -> int:
    from voice_agent.ops_store import DEFAULT_DB, OpsStore

    rates = load_rates()
    lines = (sys.stdin if args.journal == "-" else open(args.journal, encoding="utf-8", errors="replace")) \
        if args.journal else []
    logs = parse_journal(lines, rates)
    sizes = prompt_sizes(logs)
    path = Path(args.db or DEFAULT_DB)
    if args.write:
        store = OpsStore(path)
        db = store.db
    else:
        store, db = None, sqlite3.connect(f"file:{path}?mode=ro", uri=True)
        db.row_factory = sqlite3.Row
    has_usage = "usage" in {r[1] for r in db.execute("PRAGMA table_info(calls)")}
    rows = db.execute("SELECT id, started FROM calls ORDER BY started").fetchall()
    total, written, unpriced, unknown = 0.0, 0, 0, 0
    print(f"rates as of {rates.get('as_of')}; ₹ before GST; ~ = estimated, ! = a part with no rate,"
          " ? = not in the log")
    print(f"{'started (IST)':17} {'call':8} {'length':>7} " + " ".join(f"{p[:10]:>10}" for p in PARTS.values())
          + f" {'total':>9}")
    from voice_agent.ops_store import _call, _turn
    for row in rows:
        call = _call(db.execute("SELECT * FROM calls WHERE id = ?", (row[0],)).fetchone())
        call["turns"] = [_turn(t) for t in db.execute("SELECT * FROM turns WHERE call_id = ? ORDER BY n", (row[0],))]
        stored = call.get("usage") if has_usage else None
        uses = [Use.from_dict(u) for u in stored] if stored else history_uses(call, logs.get(call["id"]), rates, sizes)
        if args.write and not stored and uses:
            store.save_usage(call["id"], uses)
            written += 1
        cost = price(uses, rates)
        total += cost.total
        unpriced += not cost.complete
        replied = any(t.get("raw") for t in call["turns"])
        missing = replied and not any(u.part == "llm" for u in uses)  # its requests are not in the log
        unknown += missing
        cells = []
        for key in PARTS:
            part = next((p for p in cost.parts if p.part == key), None)
            cells.append(("?" if missing and key == "llm" else "") if part is None else
                         ("!" if part.rupees is None else rupees_text(part.rupees)) + ("~" if part.estimated else " "))
        length = (call["ended"] - call["started"]) if call.get("ended") else 0
        when = time.strftime("%d %b %H:%M", time.gmtime((call["started"] or 0) + 5.5 * 3600))
        print(f"{when:17} {call['id'][:8]:8} {length:6.0f}s " + " ".join(f"{c:>10}" for c in cells)
              + f" {rupees_text(cost.total):>8}{'' if cost.complete else '!'}")
    print(f"{len(rows)} call(s), {rupees_text(total)} in all" + (f"; {unpriced} with a part that has no rate" if unpriced else "")
          + (f"; {unknown} whose AI replies are not in the log (?), left out" if unknown else "")
          + (f"; usage written for {written}" if args.write else "; nothing written (read-only)"))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)
    h = sub.add_parser("history", help="the ops history's calls, priced")
    h.add_argument("--db", help="the ops history (default: OPS_DB or data/calls.db)")
    h.add_argument("--journal", help="the agent's log (journalctl -u trana-agent -o cat), a file or - for stdin")
    h.add_argument("--write", action="store_true", help="store the estimates for calls that have no usage yet")
    args = parser.parse_args(argv)
    return _history(args)


if __name__ == "__main__":
    sys.exit(main())
