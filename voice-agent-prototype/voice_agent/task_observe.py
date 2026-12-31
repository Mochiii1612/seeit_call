"""Is each background worker alive, and is it doing its work? (TASK_OBSERVE=1; Phase 2c-1 of the runtime and tools plan,
migrations/0083_worker_state.sql.)

The dashboard's loops and the phone agent's loops each finish a pass every few seconds or hours. This module only WATCHES
those passes; it never runs, schedules, retries or changes one:

    async with task_observe.watch("worker.dialer") as w:     # around what one pass already does
        results = await dialer.dial_once(...)
        w.count(results)                                      # how many things it did, if it knows

  * what the pass returns and what it raises are untouched: an exception is noted (its class name only) and goes on
    exactly as before, into the loop's own handler; a cancelled pass (shutdown) is not a failure;
  * a pass costs a few assignments in memory. An idle pass writes nothing; what has been seen is sent in one batch at most
    every FLUSH_EVERY_S, sooner only when a worker's health changes (its first pass, its first failure, its third in a row,
    its recovery);
  * the batch is written by a short-lived task of its own, one at a time, under FLUSH_TIMEOUT_S, so a slow or hung database
    never makes a worker wait; after BREAKER_FAILS failures in a row writing stops for BREAKER_PAUSE_S and then one try
    decides (as CallWriter.track does). A failed write is logged (class name only) and nothing else: the numbers stay in
    memory, bounded (one small record a worker), and go with the next batch;
  * flag off, or a worker not registered for this process: watch() hands back a shared do-nothing object.

Liveness and health are separate (the table says so): last_pass_at is when a pass last finished, last_ok_at when one last
finished without an error, consecutive_failures how many failed since (for the operator). A worker that is alive but failing is
'failing': passes are finishing, and none has been good for three intervals. The status is read from times that only move forward,
so it is the same whichever instance reported last, and in whatever order batches arrive (migrations/0084).

Workers are the capabilities of category worker_action in voice_agent/capabilities: SPECS names each one this module watches
(and its Pipeline steps), EXCLUDED the ones it does not, with the reason; test_task_observe.py checks both against the
registry and against the source. Which are shown to a business is TENANT_VISIBLE; the database holds the same list
(worker_status()) and the tests keep the two equal.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass

from voice_agent.action_tracking import class_name

log = logging.getLogger(__name__)

FLUSH_EVERY_S = 30.0     # the most often one worker's numbers are sent
FLUSH_TIMEOUT_S = 1.5    # for one batch, connection included
BREAKER_FAILS = 3        # failed batches in a row that stop writing ...
BREAKER_PAUSE_S = 60.0   # ... for this long; then one try decides
MAX_ROWS = 50            # a batch (the database takes at most this many)
FORCE_GAP_S = 5.0        # a change of health is sent at once, but not more often than this (a worker that flaps cannot flood)
FAILING_AFTER = 3        # only for noticing a change of health to send at once; the database decides the status (migrations/0084 worker_health)


def task_observe_on(environ: dict[str, str] | None = None) -> bool:
    """TASK_OBSERVE: off unless 1, on, yes or true."""
    e = os.environ if environ is None else environ
    return (e.get("TASK_OBSERVE") or "").strip().lower() in ("1", "on", "yes", "true")


@dataclass(frozen=True)
class Spec:
    worker_id: str
    step: str           # '' for the loop itself
    process: str        # "dashboard" or "agent"
    every_s: int        # how often a pass is due; 0: it runs once
    tenant: bool        # a business may be shown its status (when it matters to the workspace)


def _s(worker_id: str, step: str, process: str, every_s: int, tenant: bool = False) -> Spec:
    return Spec(worker_id, step, process, every_s, tenant)


_SPECS = [
    # ---- the dashboard's loops, shown to a business when they matter to its workspace
    _s("worker.dialer", "", "dashboard", 30, True),
    _s("worker.whatsapp_replies", "", "dashboard", 1, True),
    _s("worker.whatsapp_lead_notes", "", "dashboard", 30, True),
    _s("worker.pipeline", "sort", "dashboard", 10, True),
    _s("worker.pipeline", "replies", "dashboard", 10, True),
    _s("worker.pipeline", "send", "dashboard", 10, True),
    _s("worker.pipeline", "templates", "dashboard", 600, True),
    _s("worker.pipeline", "calls", "dashboard", 10, True),
    _s("worker.pipeline", "sheet", "dashboard", 60, True),
    _s("worker.pipeline", "daily", "dashboard", 300, True),
    _s("worker.pipeline_team_updates", "", "dashboard", 60, True),
    _s("worker.google_calendar", "", "dashboard", 120, True),
    _s("worker.low_credit_emails", "", "dashboard", 600, True),
    _s("worker.notices", "", "dashboard", 300, True),
    _s("worker.auto_release", "", "dashboard", 300, True),
    # ---- the dashboard's platform-only loops: for the operator, never for a business
    _s("worker.loss_guard", "", "dashboard", 60),
    _s("worker.wallet_check", "", "dashboard", 3600),
    _s("worker.numbers_watch", "", "dashboard", 3600),
    _s("worker.numbers_watch", "resume", "dashboard", 0),
    _s("worker.recordings_retention", "", "dashboard", 86400),
    # ---- the phone agent's loops (all platform-only)
    _s("worker.agent_routing", "warm", "agent", 45),
    _s("worker.agent_retention", "prune", "agent", 86400),
    _s("worker.agent_retention", "upload", "agent", 600),
    _s("worker.agent_retention", "supabase_prune", "agent", 86400),
    _s("worker.agent_number_rent", "", "agent", 86400),
]
SPECS: dict[tuple[str, str], Spec] = {(s.worker_id, s.step): s for s in _SPECS}
TENANT_VISIBLE = frozenset(s.worker_id for s in _SPECS if s.tenant)

# Registered workers this module does NOT watch, and why. Nothing is left out without a reason on this list.
EXCLUDED = {
    "worker.agent_runtime_report": "its own heartbeat is the Phase 1 reporter (agent_instances); a second one would only repeat it",
    "worker.agent_serving_note": "not a loop: one write when a version is first served (agent_serving, Phase 1)",
    "worker.call_deletion_storage": "its state is the cleanup outbox's own (call_cleanups: each step, its tries and its last error class), which says more than a pass count; a call deletion is reported complete only when the steps say so",
    "worker.agent_call_cleanup": "the same: the outbox rows (call_cleanups) are its record, and a deletion whose agent step is not done is never reported complete",
    "worker.agent_call_records": "a queue worker with no passes: it writes each finished call as it arrives; its counts are CallWriter.track_stats()",
}

# Where each watched loop lives in the source: (file, function), so the tests can confirm the watch is really there.
LOCATIONS = {
    ("worker.low_credit_emails", ""): ("dashboard/web.py", "alert_forever"),
    ("worker.google_calendar", ""): ("dashboard/web.py", "calendars_forever"),
    ("worker.dialer", ""): ("dashboard/web.py", "dial_forever"),
    ("worker.whatsapp_replies", ""): ("dashboard/web.py", "whatsapp_forever"),
    ("worker.whatsapp_lead_notes", ""): ("dashboard/web.py", "whatsapp_forever"),
    ("worker.pipeline", "sort"): ("dashboard/web.py", "pipeline_forever"),
    ("worker.pipeline", "replies"): ("dashboard/web.py", "pipeline_forever"),
    ("worker.pipeline", "send"): ("dashboard/web.py", "pipeline_forever"),
    ("worker.pipeline", "templates"): ("dashboard/web.py", "pipeline_forever"),
    ("worker.pipeline", "calls"): ("dashboard/web.py", "pipeline_forever"),
    ("worker.pipeline", "sheet"): ("dashboard/web.py", "pipeline_forever"),
    ("worker.pipeline", "daily"): ("dashboard/web.py", "pipeline_forever"),
    ("worker.pipeline_team_updates", ""): ("dashboard/web.py", "pipeline_forever"),
    ("worker.loss_guard", ""): ("dashboard/web.py", "losses_watch_forever"),
    ("worker.wallet_check", ""): ("dashboard/web.py", "wallets_watch_forever"),
    ("worker.numbers_watch", ""): ("dashboard/web.py", "numbers_watch_forever"),
    ("worker.numbers_watch", "resume"): ("dashboard/web.py", "lifespan"),
    ("worker.notices", ""): ("dashboard/web.py", "notices_forever"),
    ("worker.auto_release", ""): ("dashboard/web.py", "releases_forever"),
    ("worker.recordings_retention", ""): ("dashboard/web.py", "lifespan"),
    ("worker.agent_routing", "warm"): ("voice_agent/routing.py", "keep_warm"),
    ("worker.agent_retention", "prune"): ("voice_agent/call_records.py", "prune_forever"),
    ("worker.agent_retention", "upload"): ("voice_agent/recording_store.py", "run"),
    ("worker.agent_retention", "supabase_prune"): ("exotel_app.py", "lifespan"),
    ("worker.agent_number_rent", ""): ("voice_agent/credits.py", "rent_forever"),
}


def registry_check() -> list[str]:
    """Problems between this module and the capability registry ([] if none): a worker the registry does not know, or a
    registered worker that is neither watched nor excluded with a reason."""
    from voice_agent.capabilities import REGISTRY
    problems = [f"{wid} is not a worker in the capability registry" for wid in sorted({s.worker_id for s in _SPECS})
                if wid not in REGISTRY or REGISTRY[wid].category != "worker_action"]
    problems += [f"{wid} is excluded but is not a worker in the registry" for wid in sorted(EXCLUDED)
                 if wid not in REGISTRY or REGISTRY[wid].category != "worker_action"]
    watched = {s.worker_id for s in _SPECS} | set(EXCLUDED)
    problems += [f"{c.id} is a registered worker that is neither watched nor excluded" for c in REGISTRY.values()
                 if c.category == "worker_action" and c.id not in watched]
    return problems


def count_of(result) -> int:
    """How many things a pass did, from what it returned: a list's length, a number, a dict's entries' lengths, else 0."""
    try:
        if isinstance(result, bool) or result is None:
            return 0
        if isinstance(result, int):
            return max(0, result)
        if isinstance(result, (list, tuple, set)):
            return len(result)
        if isinstance(result, dict):
            return sum(len(v) if isinstance(v, (list, tuple, set)) else (v if isinstance(v, int) and not isinstance(v, bool) else 0)
                       for v in result.values())
    except Exception:  # noqa: BLE001
        pass
    return 0


# ---------------------------------------------------------------------- the watch


class _NoWatch:
    """What watch() returns when nothing is observed: costs nothing and changes nothing."""

    __slots__ = ()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc) -> bool:
        return False

    def count(self, result):
        return result

    def add(self, n: int) -> None:
        return None

    def failed(self, exc=None) -> None:
        return None


NO_WATCH = _NoWatch()


class _Stat:
    """What one (worker, step) has done since its numbers were last sent; fixed size, so it cannot grow."""

    __slots__ = ("spec", "passes", "failures", "items", "consecutive", "last_pass", "last_ok", "last_fail", "duration_ms",
                 "error", "flushed_at", "dirty", "health")

    def __init__(self, spec: Spec) -> None:
        self.spec = spec
        self.passes = self.failures = self.items = 0   # since the last batch that was accepted
        self.consecutive = 0
        self.last_pass = self.last_ok = self.last_fail = None   # the clock's seconds
        self.duration_ms = 0
        self.error = ""
        self.flushed_at = None
        self.dirty = False
        self.health = "unknown"  # what the last batch said, to notice a change


class _Watch:
    __slots__ = ("_observer", "_stat", "_began", "items", "_error")

    def __init__(self, observer: "Observer", stat: _Stat) -> None:
        self._observer, self._stat, self._began, self.items, self._error = observer, stat, 0.0, 0, None

    async def __aenter__(self):
        self._began = self._observer.clock()
        return self

    def count(self, result):
        """Notes how many things the pass did, from its result, which is handed back unchanged."""
        self.items = count_of(result)
        return result

    def add(self, n: int) -> None:
        """Adds to how many things the pass did (when the result is not one list or number)."""
        try:
            self.items += max(0, int(n))
        except Exception:  # noqa: BLE001
            pass

    def failed(self, exc: BaseException | None = None) -> None:
        """The pass handled an error itself (it did not raise) and its work was not done: it counts as a failed pass."""
        self._error = exc if exc is not None else RuntimeError

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        try:
            if exc_type is not None and not issubclass(exc_type, Exception):
                return False  # a cancelled pass (shutdown), a KeyboardInterrupt: nothing to say, and nothing swallowed
            error = exc if exc is not None else self._error
            self._observer._record(self._stat, error, self.items, self._observer.clock() - self._began)
        except Exception:  # noqa: BLE001 - observing must never reach the worker
            pass
        return False  # an exception goes on, exactly as it would have


# ---------------------------------------------------------------------- the observer


Writer = Callable[[list[dict]], Awaitable[None]]


class Observer:
    """One process's workers. `write` sends one batch (a list of rows for worker_beat()) and raises if it could not."""

    def __init__(self, process: str, write: Writer, *, clock: Callable[[], float] = time.monotonic,
                 flush_every_s: float | None = None, flush_timeout_s: float | None = None,
                 breaker_pause_s: float | None = None) -> None:
        self.process = process
        self.write = write
        self.clock = clock
        self.flush_every_s = FLUSH_EVERY_S if flush_every_s is None else flush_every_s
        self.flush_timeout_s = FLUSH_TIMEOUT_S if flush_timeout_s is None else flush_timeout_s
        self.breaker_pause_s = BREAKER_PAUSE_S if breaker_pause_s is None else breaker_pause_s
        self._stats = {key: _Stat(spec) for key, spec in SPECS.items() if spec.process == process}
        self._inflight: asyncio.Task | None = None
        self._again = False          # a batch was due while one was on its way: another follows it at once
        self._breaker_until = 0.0
        self._flush_fails = 0
        self._breaker_open = False
        self._last_forced = -1e9
        self.batches_written = 0       # for the tests and the log
        self.batches_failed = 0
        self.batches_skipped = 0       # not attempted: the breaker was open, or a batch was still on its way
        self.rows_written = 0
        self._unknown: set[tuple[str, str]] = set()

    # -------------------------------------------------------------- what a worker calls

    def watch(self, worker_id: str, step: str = ""):
        stat = self._stats.get((worker_id, step))
        if stat is None:
            if (worker_id, step) not in self._unknown and (worker_id, step) not in SPECS:
                self._unknown.add((worker_id, step))
                log.warning("task observe: %s %r is not a worker this module watches: not observed", worker_id, step)
            return NO_WATCH
        return _Watch(self, stat)

    async def once(self, worker_id: str, step: str, coro):
        """Awaits `coro` (a one-shot task) as one watched pass and returns its result."""
        async with self.watch(worker_id, step) as w:
            return w.count(await coro)

    # -------------------------------------------------------------- recording (memory only)

    def _record(self, stat: _Stat, error: BaseException | None, items: int, seconds: float) -> None:
        now = self.clock()
        stat.passes += 1
        stat.items += max(0, int(items))
        stat.last_pass = now
        stat.duration_ms = max(0, min(86_400_000, int(seconds * 1000)))
        if error is None:
            stat.last_ok, stat.consecutive = now, 0
        else:
            stat.failures += 1
            stat.consecutive += 1
            stat.last_fail = now
            stat.error = class_name(error) if isinstance(error, BaseException) else class_name(None)
            if stat.error == "an error":
                stat.error = "Error"
        stat.dirty = True
        if self._due(stat, now):
            self._kick()

    def _health(self, stat: _Stat) -> str:
        """The same reading as the database's worker_health, from this process's own numbers (for noticing a change)."""
        if stat.last_pass is None:
            return "unknown"
        if stat.consecutive >= FAILING_AFTER or (stat.spec.every_s == 0 and stat.consecutive >= 1):
            return "failing"
        return "running"

    def _due(self, stat: _Stat, now: float) -> bool:
        if stat.flushed_at is None:
            return True                                    # its first pass is reported at once (once for each worker)
        forced = self._health(stat) != stat.health or (stat.consecutive == 1 and stat.last_fail == now)
        if forced and now - self._last_forced >= FORCE_GAP_S:
            self._last_forced = now                        # it turned failing, or recovered, or failed for the first time
            return True
        return now - stat.flushed_at >= self.flush_every_s

    # -------------------------------------------------------------- writing (one short-lived task at a time)

    def _kick(self) -> None:
        if self._inflight is not None and not self._inflight.done():
            self.batches_skipped += 1                      # a batch is on its way: what came since goes in the next
            self._again = True
            return
        if self.clock() < self._breaker_until:
            self.batches_skipped += 1
            return
        try:
            self._inflight = asyncio.get_running_loop().create_task(self._flush(), name="task observe")
        except RuntimeError:                               # no loop (a synchronous test): nothing to write with
            pass

    def _rows(self, now: float, only_dirty: bool = True) -> list[tuple[_Stat, dict]]:
        out = []
        for stat in self._stats.values():
            if stat.last_pass is None or (only_dirty and not stat.dirty):
                continue
            spec = stat.spec
            row = {"worker": spec.worker_id, "step": spec.step, "every_s": spec.every_s,
                   "pass_age_s": round(max(0.0, now - stat.last_pass), 1),
                   "ok_age_s": None if stat.last_ok is None else round(max(0.0, now - stat.last_ok), 1),
                   "fail_age_s": None if stat.last_fail is None else round(max(0.0, now - stat.last_fail), 1),
                   "consecutive_failures": min(stat.consecutive, 1_000_000), "d_passes": stat.passes,
                   "d_failures": stat.failures, "d_items": min(stat.items, 1_000_000_000),
                   "duration_ms": stat.duration_ms, "error_class": stat.error}
            out.append((stat, row))
            if len(out) >= MAX_ROWS:
                break
        return out

    async def _flush(self) -> None:
        """Sends everything dirty in one batch. Never raises."""
        try:
            now = self.clock()
            taken = self._rows(now)
            if not taken:
                return
            sent = [(stat, stat.passes, stat.failures, stat.items) for stat, _ in taken]
            await asyncio.wait_for(self.write([row for _, row in taken]), self.flush_timeout_s)
            for stat, passes, failures, items in sent:       # what was sent is no longer owed; what came meanwhile is
                stat.passes -= passes
                stat.failures -= failures
                stat.items -= items
                stat.dirty = bool(stat.passes or stat.failures or stat.items)
                stat.flushed_at = now
                stat.health = self._health(stat)
            self.batches_written += 1
            self.rows_written += len(taken)
            if self._breaker_open:
                log.warning("task observe: writing worker state again")
            self._flush_fails, self._breaker_until, self._breaker_open = 0, 0.0, False
            if self._again:                                # a worker's first pass or a change came while this batch was on its way
                self._again = False
                asyncio.get_running_loop().call_soon(self._kick)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - observing is only a record of what the workers did
            self.batches_failed += 1
            self._flush_fails += 1
            log.warning("task observe: worker state not written (%s); the workers are unaffected", type(exc).__name__)
            if self._breaker_open or self._flush_fails >= BREAKER_FAILS:
                self._breaker_open = True
                self._breaker_until = self.clock() + self.breaker_pause_s
                log.warning("task observe: paused for %g s", self.breaker_pause_s)

    async def stop(self) -> None:
        """At shutdown: sends what is still owed and marks every worker that reported as stopped, within one timeout. Never raises."""
        try:
            if self._inflight is not None and not self._inflight.done():
                self._inflight.cancel()
                await asyncio.gather(self._inflight, return_exceptions=True)
            now = self.clock()
            rows = [row for _, row in self._rows(now)]
            # A stop row says when THIS instance's own last pass was: the database marks the worker stopped only up to that moment,
            # so a pass from any other instance that is newer, whenever it arrives, keeps the worker running.
            rows += [{"worker": s.spec.worker_id, "step": s.spec.step, "stopped": True, "pass_age_s": round(max(0.0, now - s.last_pass), 1)}
                     for s in self._stats.values() if s.last_pass is not None]
            if rows and not self._breaker_open:
                await asyncio.wait_for(self.write(rows[:MAX_ROWS]), self.flush_timeout_s)
        except Exception as exc:  # noqa: BLE001
            log.warning("task observe: not marked stopped (%s)", type(exc).__name__)

    # -------------------------------------------------------------- for the tests and the log

    def snapshot(self) -> dict[tuple[str, str], dict]:
        return {key: {"passes_owed": s.passes, "failures_owed": s.failures, "consecutive": s.consecutive,
                      "last_pass": s.last_pass, "last_ok": s.last_ok, "error": s.error, "dirty": s.dirty}
                for key, s in self._stats.items()}


# ---------------------------------------------------------------------- the process's observer


_observer: Observer | None = None


def install(observer: Observer) -> bool:
    """Makes `observer` this process's. False (and nothing installed) if the registry does not agree with SPECS."""
    global _observer
    try:
        problems = registry_check()
    except Exception as exc:  # noqa: BLE001
        log.error("task observe: the capability registry could not be loaded (%s): not observing", type(exc).__name__)
        return False
    for problem in problems:
        log.error("task observe: %s: not observing", problem)
    if problems:
        return False
    _observer = observer
    return True


async def shutdown() -> None:
    global _observer
    obs, _observer = _observer, None
    if obs is not None:
        await obs.stop()


def active() -> Observer | None:
    return _observer


def watch(worker_id: str, step: str = ""):
    """Around one pass: `async with task_observe.watch("worker.dialer") as w:`. Do-nothing unless an observer is installed."""
    obs = _observer
    return obs.watch(worker_id, step) if obs is not None else NO_WATCH


async def once(worker_id: str, step: str, coro):
    """Awaits `coro` as one watched pass (a task that runs once); just awaits it when nothing is observed."""
    obs = _observer
    if obs is None:
        return await coro
    return await obs.once(worker_id, step, coro)


# ---------------------------------------------------------------------- writers


def dashboard_writer(db) -> Writer:
    """Sends a batch through the dashboard's own pool: one short transaction, the statement limited too."""
    async def write(rows: list[dict]) -> None:
        async with db.identity() as q:
            await q.execute("SET LOCAL statement_timeout = '1200ms'")
            await q.one("SELECT worker_beat(%(rows)s::jsonb) AS n", rows=json.dumps(rows))
    return write


def agent_writer(url: str) -> Writer:
    """Sends a batch on a connection of its own (the agent has no pool): connect, one call, close."""
    from voice_agent import agent_db

    async def write(rows: list[dict]) -> None:
        conn = await agent_db.connect(url, 2)
        try:
            await conn.execute("SET LOCAL statement_timeout = '1200ms'")
            await conn.execute("SELECT worker_beat(%s::jsonb)", (json.dumps(rows),))
            await conn.commit()
        finally:
            await conn.close()
    return write
