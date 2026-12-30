"""What the running phone agent tells the dashboard about itself (RUNTIME_REPORT=1; Phase 1 of the runtime and
tools work, 30 Dec 2026).

    reporter = Reporter(url, lambda: runtime_config(...))     # exotel_app.py lifespan
    reporter.start()                                           # a background task, once a minute
    await reporter.stop()                                      # marks this instance stopped, best effort

The dashboard's Runtime tab shows the model, the settings and the version each agent instance serves. The
dashboard cannot read the agent's environment, so the agent reports it. The rules:

  * An allow-list, not a copy of the environment. allowed_config() builds the report from named parts, the flag
    states come from the same functions the agent's code asks (not from re-reading text), and check_config()
    refuses anything else: an unknown name, an array, a long string, anything that looks like a key, a
    connection string or an address, more than 8 KB. API keys are never read here, only "configured: yes/no".
    The database refuses the same (migrations/0080 runtime_config_ok): this is the agent's own check, before
    anything is sent, and the report is not sent at all if it fails.
  * Never in the way of a call. The reporter is one background task on the agent's event loop. Each report opens a
    connection of its own (3 s to connect, 5 s in all) and does one function call; a Postgres that is down or slow
    costs that task a few seconds and nothing else. A failure is logged once (not every minute) and again when
    reporting recovers; nothing here can raise into a call. RUNTIME_REPORT unset or off: no task, no connection.
  * One row per process start (INSTANCE_ID), refreshed by upsert: several agents, and restarts, each have their own;
    a clean stop sets stopped_at; a crash leaves a row that goes stale. The database's clock, not ours, stamps
    last_seen. Host and pid are kept for the operator and are not readable by the dashboard.
  * The version the agent serves is noted separately, when the router loads one (voice_agent/routing.py,
    agent_serving), so "published" and "served" are never the same fact.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import socket
import time
import uuid
from collections.abc import Callable, Mapping
from pathlib import Path

from voice_agent import agent_db

log = logging.getLogger(__name__)

INSTANCE_ID = uuid.uuid4()  # this process, from its start
STARTED_AT = time.time()

REPORT_EVERY_S = 60.0
REPORT_EVERY_RANGE = (30.0, 600.0)
CONNECT_TIMEOUT_S = 3.0
BEAT_TIMEOUT_S = 5.0
STOP_TIMEOUT_S = 2.0

# One place for the thresholds the dashboard judges the reports by (dashboard/runtime.py reads them; the
# dashboard's RUNTIME_FRESH_S changes the first, within FRESH_RANGE_S).
FRESH_S = 180  # no successful report for this long: "Agent not reporting"
FRESH_RANGE_S = (90, 900)
SERVING_CONFIRM_S = 300  # the router notes "still serving this version" at most this often
SERVING_FRESH_S = 600  # a serving note newer than this shows the instance is running (twice the above)
STALE_DAYS = 1  # a silent instance is shown for this long, then not at all (the database keeps it 7 days)

MAX_BYTES = 8192
MAX_STRING = 120
MAX_DEPTH = 3
TOP_KEYS = ("v", "llm", "post_call", "goals", "stt", "tts", "telephony", "search", "calls", "flags", "db")
# The flags the report may name: each is true or false, read from the function the agent's own code asks.
FLAG_NAMES = (
    "yes_answers", "spoken_times", "no_repeats", "wait_for_rest", "read_back", "stt_keyterms", "stt_finals",
    "keyterm_swaps", "noisy_line", "booking", "book_on_call", "caller_memory", "do_not_call", "callback_times",
    "agreed_only", "whole_facts", "goal_checklist", "hold_language", "follow_caller", "repeat_answers",
    "spoken_examples", "live_lines",
)
_KEY = re.compile(r"^[a-z0-9_]{1,40}$")
# What a value may not look like (the same words as the database's check).
_SECRET = re.compile(r"(://|\bsk-|gsk_|\bbearer\b|passw|secret|token|api.?key|postgres|@[a-z0-9-]+\.)", re.I)


class UnsafeReport(ValueError):
    """The configuration holds something a report may not."""


def runtime_report_on(environ: Mapping[str, str] | None = None) -> bool:
    """RUNTIME_REPORT: the agent reports itself to Postgres. Off unless 1 or on (the dashboard shows "No agent has
    reported yet" until it is switched on)."""
    e = os.environ if environ is None else environ
    return (e.get("RUNTIME_REPORT") or "").strip().lower() in ("1", "on", "yes", "true")


def report_every_s(environ: Mapping[str, str] | None = None) -> float:
    """RUNTIME_REPORT_EVERY_S, within REPORT_EVERY_RANGE; REPORT_EVERY_S when unset or not a number."""
    e = os.environ if environ is None else environ
    raw = (e.get("RUNTIME_REPORT_EVERY_S") or "").strip()
    try:
        value = float(raw)
    except ValueError:
        return REPORT_EVERY_S
    return min(max(value, REPORT_EVERY_RANGE[0]), REPORT_EVERY_RANGE[1])


def fresh_s(environ: Mapping[str, str] | None = None) -> int:
    """RUNTIME_FRESH_S: how long without a report before the dashboard says the agent is not reporting; FRESH_S
    when unset, kept within FRESH_RANGE_S (and never under twice the reporting interval would allow)."""
    e = os.environ if environ is None else environ
    raw = (e.get("RUNTIME_FRESH_S") or "").strip()
    value = int(raw) if raw.isdigit() else FRESH_S
    return int(min(max(value, FRESH_RANGE_S[0]), FRESH_RANGE_S[1]))


def build_id(root: Path | None = None) -> str:
    """The code this process runs, from the BUILD file ./deploy.sh push writes (a short git revision); "" if there
    is none or it holds anything but a short plain word."""
    path = (root or Path(__file__).resolve().parent.parent) / "BUILD"
    try:
        text = path.read_text().strip().splitlines()[0].strip()
    except (OSError, IndexError, UnicodeDecodeError):
        return ""
    return text if re.fullmatch(r"[A-Za-z0-9._+-]{1,40}", text) else ""


# ------------------------------------------------------------------ the report

def allowed_config(*, llm: Mapping, post_call: Mapping, goals: Mapping, stt: Mapping, tts: Mapping,
                   telephony: Mapping, search: Mapping, calls: Mapping, flags: Mapping[str, bool],
                   db: Mapping[str, bool]) -> dict:
    """The report, from named parts only. `flags` may hold only FLAG_NAMES, each a bool. Raises UnsafeReport for
    anything that may not be reported (check_config says why)."""
    unknown = sorted(set(flags) - set(FLAG_NAMES))
    if unknown:
        raise UnsafeReport(f"flag(s) not on the allow-list: {', '.join(unknown)}")
    config = {"v": 1, "llm": dict(llm), "post_call": dict(post_call), "goals": dict(goals), "stt": dict(stt),
              "tts": dict(tts), "telephony": dict(telephony), "search": dict(search), "calls": dict(calls),
              "flags": {name: bool(flags[name]) for name in FLAG_NAMES if name in flags},
              "db": {name: bool(value) for name, value in db.items()}}
    check_config(config)
    return config


def check_config(config: object) -> None:
    """Raises UnsafeReport unless `config` is a report the database will take: an object with only TOP_KEYS at the
    top, short lowercase names, at most MAX_DEPTH levels, no arrays, strings of at most MAX_STRING characters that
    do not look like a secret or an address, ordinary numbers, and MAX_BYTES in all."""
    if not isinstance(config, dict):
        raise UnsafeReport("the report is not an object")
    try:
        text = json.dumps(config, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError) as exc:
        raise UnsafeReport(f"the report is not plain JSON ({exc})") from None
    if len(text.encode()) > MAX_BYTES:
        raise UnsafeReport(f"the report is over {MAX_BYTES} bytes")
    if extra := sorted(set(config) - set(TOP_KEYS)):
        raise UnsafeReport(f"not allowed at the top: {', '.join(map(str, extra))}")

    def walk(value: object, depth: int, where: str) -> None:
        if isinstance(value, dict):
            if depth >= MAX_DEPTH:  # its names would be a level too deep (the database counts names, from 1)
                raise UnsafeReport(f"{where or 'the report'}: names nested deeper than {MAX_DEPTH} levels")
            for key, inner in value.items():
                if not isinstance(key, str) or not _KEY.match(key):
                    raise UnsafeReport(f"{where}: a name that is not a short lowercase word: {str(key)[:30]!r}")
                walk(inner, depth + 1, f"{where}.{key}" if where else key)
        elif isinstance(value, (list, tuple)):
            raise UnsafeReport(f"{where}: arrays are not allowed")
        elif isinstance(value, str):
            if len(value) > MAX_STRING:
                raise UnsafeReport(f"{where}: a string over {MAX_STRING} characters")
            if _SECRET.search(value):
                raise UnsafeReport(f"{where}: a value that looks like a secret or an address")
        elif isinstance(value, bool) or value is None:
            pass
        elif isinstance(value, (int, float)):
            if abs(value) > 1_000_000_000:
                raise UnsafeReport(f"{where}: a number out of range")
        else:
            raise UnsafeReport(f"{where}: a {type(value).__name__} is not plain JSON")

    walk(config, 0, "")


def _safe_host() -> str:
    host = re.sub(r"[^A-Za-z0-9._-]", "-", socket.gethostname())[:120]
    return host


# ------------------------------------------------------------------ the reporter

class Reporter:
    """Reports this instance once an interval, in a task of its own. Never raises into the agent."""

    def __init__(self, url: str, config: Callable[[], dict], *, every_s: float | None = None,
                 instance_id: uuid.UUID = INSTANCE_ID, build: str | None = None, started_at: float = STARTED_AT,
                 beat_timeout_s: float = BEAT_TIMEOUT_S, connect_timeout_s: float = CONNECT_TIMEOUT_S) -> None:
        self.url = url
        self.config = config  # called for each report, so the flags are as the agent has them now
        self.every_s = report_every_s() if every_s is None else every_s
        self.instance_id = instance_id
        self.build = build_id() if build is None else build
        self.started_at = started_at
        self.beat_timeout_s = beat_timeout_s
        self.connect_timeout_s = connect_timeout_s
        self.beats = 0  # reports that went through, for the tests and the log
        self.failures = 0  # reports in a row that did not
        self._task: asyncio.Task | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run(), name="runtime report")

    async def beat(self) -> None:
        """One report. Raises on any failure (the loop catches it)."""
        config = self.config()
        check_config(config)  # not sent at all if it fails
        conn = await agent_db.connect(self.url, self.connect_timeout_s)
        try:
            await conn.execute(
                "SELECT runtime_heartbeat(%s::uuid, %s, %s::integer, %s, to_timestamp(%s::double precision), %s::jsonb)",
                (self.instance_id, _safe_host(), os.getpid(), self.build, self.started_at, json.dumps(config)))
            await conn.commit()
        finally:
            await conn.close()

    async def _run(self) -> None:
        try:
            await asyncio.sleep(0.5)  # after the start-up work, not in it
            while True:
                try:
                    await asyncio.wait_for(self.beat(), self.beat_timeout_s)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001 - reporting must never trouble the agent
                    if self.failures == 0:
                        log.warning("runtime report: could not report (%s: %s); the agent carries on, and the "
                                    "dashboard will say it is not reporting after a while",
                                    type(exc).__name__, str(exc)[:160])
                    self.failures += 1
                else:
                    if self.failures:
                        log.info("runtime report: reporting again after %d failed report(s)", self.failures)
                    self.failures = 0
                    self.beats += 1
                await asyncio.sleep(self.every_s)
        except asyncio.CancelledError:
            pass

    async def stop(self) -> None:
        """Stops the task and marks this instance stopped (a clean shutdown), within STOP_TIMEOUT_S."""
        task, self._task = self._task, None
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        try:
            await asyncio.wait_for(self._mark_stopped(), STOP_TIMEOUT_S)
        except Exception as exc:  # noqa: BLE001 - a shutdown must not wait on Postgres
            log.warning("runtime report: could not mark this instance stopped (%s)", type(exc).__name__)

    async def _mark_stopped(self) -> None:
        conn = await agent_db.connect(self.url, self.connect_timeout_s)
        try:
            await conn.execute("SELECT runtime_stopped(%s)", (self.instance_id,))
            await conn.commit()
        finally:
            await conn.close()
