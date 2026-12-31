"""A business's record of what the background workers ATTEMPTED for it (TASK_RUNS=1; Phase 2c-2 of the runtime and tools plan,
migrations/0085_task_runs.sql). Stage A: the recorder and its guards. No worker writes to it yet; Stages B and C add the dialer, the
low-credit email and the Calendar.

An attempt is something a worker did that has FINISHED: Vobiz said yes or no to a call, the mailer took the message or refused it, Google
accepted the event or did not. A claim, a schedule or a pass under way is not an attempt, and what became of the business operation (the
call answered, the email read) is the domain's own record, never copied here. A row says which capability, about which row (an id), which
try, when it was due and when it was done, how it ended, and a short sentence the recorder builds from fixed words. Never a phone number,
an address, an event id, a provider's message or an exception's text; of an exception only its class name, if it is a plain identifier.

How a worker uses it (Stages B and C):

    attempts = task_runs.collector()          # None when TASK_RUNS is off: the worker then behaves exactly as before
    ... the worker does what it always did; when an attempt has FINISHED it appends one TaskRun (built with TaskRun.build) ...
    task_runs.submit(attempts)                # after the pass; never waits, never raises

  * the recorder only appends in memory while the pass runs (a few microseconds); an idle pass writes nothing;
  * the batch is written AFTER the pass, by one short-lived task, one at a time, in one transaction per workspace, each insert in a
    savepoint of its own (a row the table refuses costs only itself), the whole write under FLUSH_TIMEOUT_S: a worker never waits for it;
  * a batch that fails (a slow, locked or missing table) is DROPPED and counted, not retried; after BREAKER_FAILS failed batches in a
    row, attempts are dropped (and counted) for BREAKER_PAUSE_S and then one batch is tried again (as CallWriter.track and the 2c-1
    observer do); failures are logged by class name only;
  * the buffer is bounded (MAX_BUFFER); beyond it attempts are dropped and counted;
  * a run the table would refuse (an unknown capability, a bad status, a sentence with a number or an address in it) is refused here
    first, with the same rules as the table's CHECKs.

Flag off: collector() is None, submit() does nothing, no task is made, the table is not touched.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import re
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone

import psycopg

from voice_agent.action_tracking import STATUSES, class_name, clean

log = logging.getLogger(__name__)

# The six capabilities a tenant may be shown attempts of: the same list as the table's CHECK (task_runs_capability_allowed), and each
# must be a capability in voice_agent/capabilities. A platform-only worker is not here, so it cannot be recorded for a business.
CAPABILITIES = ("worker.dialer", "schedule.callback_at_agreed_time", "schedule.visit_reminder", "schedule.pipeline_follow_ups",
                "worker.low_credit_emails", "worker.google_calendar")
SUBJECT_KINDS = ("outbound_call", "lead", "workspace", "credit_alert")
# The capabilities whose workers record attempts in this build. Stage B: the dialer's four (a placed call is recorded under the rule that
# scheduled it). Stage C1: the low-credit email. Stage C2: the Calendar worker's event adds and failed reads (C3 adds the connect route's
# sync, which is the same function). The tests keep the registry's claims equal to this.
HOOKED = frozenset({"worker.dialer", "schedule.callback_at_agreed_time", "schedule.visit_reminder", "schedule.pipeline_follow_ups",
                    "worker.low_credit_emails", "worker.google_calendar"})
# An outbound call is recorded under the rule that scheduled it, read from its queue row when it is written (outbound_calls.purpose).
PURPOSE_CAPABILITY = {"callback": "schedule.callback_at_agreed_time", "reminder": "schedule.visit_reminder",
                      "pipeline": "schedule.pipeline_follow_ups", "campaign": "worker.dialer"}
RESOLVES = ("", "outbound_call")
CATEGORIES = ("refused", "unclear", "timeout", "provider_error", "token_revoked", "no_recipient", "send_failed", "internal_error")
SUMMARY_MAX = 200
DETAIL_MAX = 500
KEEP_DAYS = 90            # what prune_task_runs() keeps (fixed in the function, not an argument)

MAX_BUFFER = 500          # attempts waiting to be written; beyond this they are dropped and counted
FLUSH_TIMEOUT_S = 1.5     # for one whole batch, every workspace's transaction in it
BREAKER_FAILS = 3         # failed batches in a row that open the breaker ...
BREAKER_PAUSE_S = 60.0    # ... for this long; then one batch is tried again

_KEY = re.compile(r"^[A-Za-z0-9:_.-]{1,120}$")

INSERT = ("INSERT INTO task_runs (workspace_id, capability_id, subject_kind, subject_id, attempt_no, scheduled_for, started_at,"
          " finished_at, duration_ms, status, error_category, result_summary, error_detail, dedupe_key)"
          " VALUES (%(ws)s, %(cap)s, %(kind)s, %(subject)s, %(attempt)s, %(due)s, %(started)s, %(finished)s, %(ms)s, %(status)s,"
          " %(category)s, %(summary)s, %(detail)s, %(key)s) ON CONFLICT DO NOTHING")


def task_runs_on(environ: dict[str, str] | None = None) -> bool:
    """TASK_RUNS: off unless 1, on, yes or true."""
    e = os.environ if environ is None else environ
    return (e.get("TASK_RUNS") or "").strip().lower() in ("1", "on", "yes", "true")


def registry_check() -> list[str]:
    """Problems between CAPABILITIES and the capability registry ([] if none)."""
    from voice_agent.capabilities import REGISTRY
    return [f"{cid} is not a worker or scheduled action in the capability registry" for cid in CAPABILITIES
            if cid not in REGISTRY or REGISTRY[cid].category not in ("worker_action", "scheduled_action")]


def _uuid(value) -> uuid.UUID | None:
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return None


def _finite(x) -> bool:
    return isinstance(x, (int, float)) and not isinstance(x, bool) and math.isfinite(x) and 0 < x < 4_102_444_800


@dataclass(frozen=True)
class TaskRun:
    workspace_id: object            # a uuid (or its text)
    capability_id: str
    status: str                     # succeeded, failed, timed_out, skipped, cancelled
    started_at: float               # epoch seconds
    duration_ms: int
    subject_kind: str
    subject_id: object = None       # the row it was about (a uuid), or None
    attempt_no: int | None = None   # which try, where the domain counts them
    scheduled_for: float | None = None   # when it was DUE (epoch seconds), where something was scheduled
    error_category: str = ""        # "" for a success
    result_summary: str = ""
    error_detail: str = ""
    dedupe_key: str = ""            # unique per attempt within the workspace and capability
    resolve: str = ""               # "outbound_call": the capability and the time it was due are read from the queue row when written

    @classmethod
    def build(cls, workspace_id, capability_id: str, status: str, started_at: float, duration_ms: float, subject_kind: str, *,
              subject_id=None, attempt_no: int | None = None, scheduled_for: float | None = None, category: str = "",
              summary: str = "", detail: str = "", key: str = "", resolve: str = "") -> "TaskRun":
        """A run with its sentences cleaned the way the table requires (a sentence with a long number, an address or a secret-looking
        word becomes empty). Never raises: a run that is not valid is refused when it is submitted."""
        try:
            ms = max(0, min(3_600_000, int(duration_ms)))
        except (ValueError, TypeError, OverflowError):
            ms = 0
        return cls(workspace_id, capability_id, status, started_at, ms, subject_kind, subject_id, attempt_no, scheduled_for,
                   category, clean(summary, SUMMARY_MAX), clean(detail, DETAIL_MAX), key, resolve)

    @property
    def finished_at(self) -> float:
        return self.started_at + self.duration_ms / 1000


def valid(run) -> bool:
    """Whether the table will take this run (checked here first, so one bad run never costs the others their batch)."""
    try:
        return (isinstance(run, TaskRun)
                and _uuid(run.workspace_id) is not None
                and run.capability_id in CAPABILITIES and run.subject_kind in SUBJECT_KINDS and run.status in STATUSES
                and (run.subject_id is None or _uuid(run.subject_id) is not None)
                and (run.attempt_no is None or (isinstance(run.attempt_no, int) and not isinstance(run.attempt_no, bool)
                                                and 1 <= run.attempt_no <= 100))
                and _finite(run.started_at) and (run.scheduled_for is None or _finite(run.scheduled_for))
                and isinstance(run.duration_ms, int) and 0 <= run.duration_ms <= 3_600_000
                and run.resolve in RESOLVES
                and (not run.resolve or (run.subject_kind == "outbound_call" and _uuid(run.subject_id) is not None))
                and (run.status == "succeeded") == (not run.error_category)
                and (not run.error_category or run.error_category in CATEGORIES)
                and (run.status != "succeeded" or not run.error_detail)
                and isinstance(run.result_summary, str) and isinstance(run.error_detail, str)
                and len(run.result_summary) <= SUMMARY_MAX and len(run.error_detail) <= DETAIL_MAX
                and clean(run.result_summary, SUMMARY_MAX) == run.result_summary
                and clean(run.error_detail, DETAIL_MAX) == run.error_detail
                and isinstance(run.dedupe_key, str) and bool(_KEY.match(run.dedupe_key)))
    except Exception:  # noqa: BLE001 - a run that cannot even be checked is not valid
        return False


def _when(epoch: float | None) -> datetime | None:
    return None if epoch is None else datetime.fromtimestamp(epoch, timezone.utc)


# ---------------------------------------------------------------------- the recorder


class Recorder:
    """Takes finished attempts and writes them, after the pass, without ever making a worker wait."""

    def __init__(self, db, *, flush_timeout_s: float = FLUSH_TIMEOUT_S, breaker_pause_s: float = BREAKER_PAUSE_S,
                 max_buffer: int = MAX_BUFFER, clock=time.monotonic) -> None:
        self.db = db
        self.flush_timeout_s = flush_timeout_s
        self.breaker_pause_s = breaker_pause_s
        self.max_buffer = max_buffer
        self.clock = clock
        self._buffer: list[TaskRun] = []
        self._inflight: asyncio.Task | None = None
        self._again = False
        self._done = 0              # rows of the batch under way that have been dealt with (for counting what is lost)
        self._fails = 0
        self._breaker_until = 0.0
        self._breaker_open = False
        # counted, for the tests and the operator's log; none of it is ever retried
        self.written = 0            # rows inserted
        self.duplicates = 0         # rows already there (the same attempt written twice)
        self.refused_invalid = 0    # refused here, before the table
        self.refused_by_table = 0   # refused by a CHECK of the table (the second wall)
        self.dropped_full = 0       # the buffer was full
        self.dropped_breaker = 0    # the breaker was open
        self.dropped_failed = 0     # a batch (or the rest of one) was lost: slow, locked, missing table, no database
        self.batches_ok = 0
        self.batches_failed = 0

    # -------------------------------------------------------------- what a worker calls

    def submit(self, runs) -> int:
        """Takes the finished attempts of one pass. Returns how many were accepted. Never waits and never raises."""
        accepted = 0
        try:
            for run in list(runs or ()):
                if not valid(run):
                    self.refused_invalid += 1
                elif self.clock() < self._breaker_until:
                    self.dropped_breaker += 1
                elif len(self._buffer) >= self.max_buffer:
                    self.dropped_full += 1
                else:
                    self._buffer.append(run)
                    accepted += 1
            if self._buffer:
                self._kick()
        except Exception as exc:  # noqa: BLE001 - recording must never reach a worker
            log.warning("task runs: could not take a batch (%s)", type(exc).__name__)
        return accepted

    # -------------------------------------------------------------- writing (one short-lived task at a time)

    def _kick(self) -> None:
        if self._inflight is not None and not self._inflight.done():
            self._again = True          # what has come meanwhile goes in the next batch
            return
        try:
            self._inflight = asyncio.get_running_loop().create_task(self._flush(), name="task runs")
        except RuntimeError:            # no loop (a synchronous caller): nothing to write with
            pass

    async def _write(self, batch: list[TaskRun]) -> None:
        groups: dict[uuid.UUID, list[TaskRun]] = {}
        for run in batch:
            groups.setdefault(_uuid(run.workspace_id), []).append(run)
        for ws, runs in groups.items():
            async with self.db.workspace(ws, None) as q:
                await q.conn.execute("SET LOCAL statement_timeout = '1200ms'")
                for run in runs:
                    try:
                        async with q.conn.transaction():   # a savepoint: a row the table refuses costs only itself
                            run = await self._resolved(q, run)
                            inserted = await q.execute(INSERT, cap=run.capability_id, kind=run.subject_kind,
                                                       subject=_uuid(run.subject_id), attempt=run.attempt_no,
                                                       due=_when(run.scheduled_for), started=_when(run.started_at),
                                                       finished=_when(run.finished_at), ms=run.duration_ms, status=run.status,
                                                       category=run.error_category or None, summary=run.result_summary or None,
                                                       detail=run.error_detail or None, key=run.dedupe_key)
                        self.written += inserted
                        self.duplicates += 1 - inserted
                    except (psycopg.errors.IntegrityError, psycopg.errors.DataError):
                        self.refused_by_table += 1
                    self._done += 1

    @staticmethod
    async def _resolved(q, run: TaskRun) -> TaskRun:
        """An outbound call's attempt is recorded under the rule that scheduled it, and with when it was due: both are read from its queue
        row here, after the pass, so the dialer reads nothing extra while it places calls. A row already pruned: the dialer itself."""
        if run.resolve != "outbound_call":
            return run
        from dataclasses import replace
        row = await q.one("SELECT purpose, due_at FROM outbound_calls WHERE workspace_id = %(ws)s AND id = %(id)s", id=_uuid(run.subject_id))
        if row is None:
            return replace(run, resolve="")
        return replace(run, capability_id=PURPOSE_CAPABILITY.get(row["purpose"], "worker.dialer"), resolve="",
                       scheduled_for=run.scheduled_for if run.scheduled_for is not None else (row["due_at"].timestamp() if row["due_at"] else None))

    async def _flush(self) -> None:
        """Writes what is waiting. Never raises."""
        batch, self._buffer = self._buffer, []
        self._done = 0
        try:
            await asyncio.wait_for(self._write(batch), self.flush_timeout_s)
            self.batches_ok += 1
            if self._breaker_open:
                log.warning("task runs: writing attempts again")
            self._fails, self._breaker_until, self._breaker_open = 0, 0.0, False
        except asyncio.CancelledError:
            self.dropped_failed += len(batch) - self._done
            raise
        except Exception as exc:  # noqa: BLE001 - only a record of what the workers did; the batch is dropped, not retried
            self.batches_failed += 1
            self.dropped_failed += len(batch) - self._done
            self._fails += 1
            log.warning("task runs: %d attempt(s) not written (%s); the workers are unaffected", len(batch) - self._done,
                        type(exc).__name__)
            if self._breaker_open or self._fails >= BREAKER_FAILS:
                self._breaker_open = True
                self._breaker_until = self.clock() + self.breaker_pause_s
                log.warning("task runs: paused for %g s", self.breaker_pause_s)
        if self._buffer and self._again and not self._breaker_open:
            self._again = False
            asyncio.get_running_loop().call_soon(self._kick)
        else:
            self._again = False

    async def stop(self) -> None:
        """At shutdown: writes what is waiting, within one timeout. Never raises."""
        try:
            if self._inflight is not None and not self._inflight.done():
                await asyncio.wait_for(asyncio.shield(self._inflight), self.flush_timeout_s)
            if self._buffer and not self._breaker_open:
                await self._flush()
        except Exception as exc:  # noqa: BLE001
            log.warning("task runs: not all attempts written at shutdown (%s)", type(exc).__name__)

    def stats(self) -> dict:
        return {"written": self.written, "duplicates": self.duplicates, "refused_invalid": self.refused_invalid,
                "refused_by_table": self.refused_by_table, "dropped_full": self.dropped_full, "dropped_breaker": self.dropped_breaker,
                "dropped_failed": self.dropped_failed, "batches_ok": self.batches_ok, "batches_failed": self.batches_failed,
                "waiting": len(self._buffer), "breaker_open": self._breaker_open}


# ---------------------------------------------------------------------- the process's recorder


_recorder: Recorder | None = None


def install(recorder: Recorder) -> bool:
    """Makes `recorder` this process's. False (and nothing installed) if the registry does not agree with CAPABILITIES."""
    global _recorder
    try:
        problems = registry_check()
    except Exception as exc:  # noqa: BLE001
        log.error("task runs: the capability registry could not be loaded (%s): not recording", type(exc).__name__)
        return False
    for problem in problems:
        log.error("task runs: %s: not recording", problem)
    if problems:
        return False
    _recorder = recorder
    return True


async def shutdown() -> None:
    global _recorder
    rec, _recorder = _recorder, None
    if rec is not None:
        await rec.stop()


def active() -> Recorder | None:
    return _recorder


def collector() -> list | None:
    """A list for one pass to append its finished attempts to, or None when nothing is recorded (flag off): then the worker does
    exactly what it always did."""
    return [] if _recorder is not None else None


def submit(runs) -> int:
    """Hands a pass's finished attempts to the recorder; does nothing when there is none. Never waits, never raises."""
    rec = _recorder
    if rec is None or not runs:
        return 0
    return rec.submit(runs)
