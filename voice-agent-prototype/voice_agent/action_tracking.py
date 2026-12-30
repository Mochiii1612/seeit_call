"""What the phone agent's actions actually did, kept for the dashboard (ACTION_TRACKING=1; Phase 2b of the runtime and
tools plan, migrations/0082_action_runs.sql).

Tracking only WATCHES. Nothing here decides, retries, blocks or repeats anything a call does:

  * during a call, an action that has just finished is noted in memory (`Tracker.note`): one list append, no
    database, no network, never raises. At most MAX_RUNS_PER_CALL a call; the rest are counted and dropped.
  * after the call's own record has committed (voice_agent/call_records.py CallWriter), the runs are written in a
    SEPARATE transaction, on their own connection and under their own short timeout. If that fails, the failure is
    logged and counted and nothing else happens: the call, its transcript, its lead and its charge are already
    committed, and nothing is retried. A repeated write of the same call is a no-op (the unique key below).
  * a run records a COMPLETED outcome, taken from what the handler returned, never from what the model asked for.

What a run may say is small and fixed: a capability id (checked against the registry in voice_agent/capabilities),
one of five statuses, a category from a closed list, a count or a timing in a sentence this module builds from
allow-listed facts. Never the search query, a snippet, a transcript, a caller number, an email, an address, a key, a
provider's own message or an exception's text; of an exception only its class name, and only if it looks harmless.
`clean()` applies, in Python, the same refusals as the table's CHECK constraints, so the database's are a second wall.

ACTION_TRACKING is off unless 1/on/yes/true (./deploy.sh action-tracking on|off), and needs CALLS_TO_PG=1: the runs
belong to the call's record. Off, nothing is collected and nothing extra is written.
"""

from __future__ import annotations

import logging
import os
import re
import time
from dataclasses import dataclass
from functools import lru_cache

log = logging.getLogger(__name__)

MAX_RUNS_PER_CALL = 25
SUMMARY_MAX = 200
DETAIL_MAX = 500
STATUSES = ("succeeded", "failed", "timed_out", "skipped", "cancelled")
CATEGORIES = ("validation_rejected", "budget_exhausted", "no_provider", "timeout", "provider_error", "no_results",
              "caller_interrupted", "internal_error", "no_clip", "not_completed")

# The capabilities a phone agent call may report. Each must exist in voice_agent/capabilities (checked when the agent
# starts, and by test_action_tracking_agent.py); anything else is dropped and logged, never raised.
WEB_SEARCH = "model.web_search"
GOALS = "agent.goals_refresh"
PROVIDER_EXIT = "agent.provider_failure_exit"
BUSY = "agent.busy_no_credit"
CLOSED = "agent.closed_line"
DETAILS = "postcall.extract_details"
RECORDINGS = "postcall.recordings"
CALL_RECORD = "postcall.call_record"
TRACKED = frozenset({WEB_SEARCH, GOALS, PROVIDER_EXIT, BUSY, CLOSED, DETAILS, RECORDINGS, CALL_RECORD})

# the same refusals as migrations/0082_action_runs.sql
_DIGITS = re.compile(r"[0-9]{7,}")
_SECRETISH = re.compile(r"api.?key|secret|token|password|bearer|authorization|sk-", re.I)
_KEY = re.compile(r"^[A-Za-z0-9:_.-]{1,120}$")
_CLASS = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,39}$")
SERVICES = ("speech recognition", "the LLM", "the voice")  # failures.Failure.service, a fixed vocabulary


def action_tracking_on(environ: dict[str, str] | None = None) -> bool:
    e = os.environ if environ is None else environ
    return (e.get("ACTION_TRACKING") or "").strip().lower() in ("1", "on", "yes", "true")


@lru_cache(maxsize=1)
def registry_ok() -> bool:
    """Every id this module may report is in the capability registry (checked once). If the registry cannot be loaded or
    lacks one, tracking stays off and says why: a mismatch must never reach a call."""
    try:
        problems = registry_check()
    except Exception as exc:  # noqa: BLE001
        log.error("action tracking: the capability registry could not be loaded (%s): tracking is off", type(exc).__name__)
        return False
    for problem in problems:
        log.error("action tracking: %s: tracking is off", problem)
    return not problems


def tracking_active(environ: dict[str, str] | None = None) -> bool:
    """ACTION_TRACKING is on and the registry agrees with what this module reports."""
    return action_tracking_on(environ) and registry_ok()


@dataclass(frozen=True)
class ActionRun:
    capability_id: str
    status: str
    started_at: float            # epoch seconds, the agent's clock
    duration_ms: int
    error_category: str = ""     # "" for a run that succeeded
    result_summary: str = ""
    error_detail: str = ""
    turn_no: int | None = None
    dedupe_key: str = ""         # unique within the call and capability; the writer prefixes the call's id

    @property
    def finished_at(self) -> float:
        return self.started_at + self.duration_ms / 1000


def clean(text: str, limit: int) -> str:
    """A sentence the table would accept, or "". Cut to `limit`; a sentence with a long number, an '@', '://' or a
    secret-looking word is dropped whole rather than half-hidden."""
    text = " ".join(str(text or "").split())[:limit]
    if _DIGITS.search(text) or "@" in text or "://" in text or _SECRETISH.search(text):
        return ""
    return text


def class_name(exc: BaseException | None) -> str:
    """An exception's CLASS name for error_detail, if it is a plain identifier without a secret-looking word."""
    name = type(exc).__name__ if exc is not None else ""
    return name if _CLASS.match(name) and not _SECRETISH.search(name) else "an error"


def valid(run: ActionRun) -> bool:
    """Whether the table will take this run (the agent drops one it would refuse rather than lose its call's other runs)."""
    return (run.capability_id in TRACKED and run.status in STATUSES
            and (run.status == "succeeded") == (not run.error_category)
            and (not run.error_category or run.error_category in CATEGORIES)
            and (run.status != "succeeded" or not run.error_detail)
            and 0 <= run.duration_ms <= 3_600_000
            and (run.turn_no is None or 0 <= run.turn_no <= 10_000)
            and bool(_KEY.match(run.dedupe_key))
            and len(run.result_summary) <= SUMMARY_MAX and len(run.error_detail) <= DETAIL_MAX
            and clean(run.result_summary, SUMMARY_MAX) == run.result_summary
            and clean(run.error_detail, DETAIL_MAX) == run.error_detail)


def registry_check() -> list[str]:
    """Problems between TRACKED and the Phase 2a registry ([] if none): an id the registry does not know."""
    from voice_agent.capabilities import REGISTRY
    return [f"{cid} is not in the capability registry" for cid in sorted(TRACKED) if cid not in REGISTRY]


class Tracker:
    """One call's finished actions. Cheap and safe to call from anywhere in the call: it only appends to a list."""

    def __init__(self, enabled: bool = False) -> None:
        self.enabled = enabled
        self._runs: list[ActionRun] = []
        self.dropped = 0
        self.goals_ok = self.goals_failed = self.goals_cancelled = 0
        self._goals_first: float | None = None
        self._goals_last = 0.0

    def runs(self) -> tuple[ActionRun, ...]:
        return tuple(self._runs)

    def note(self, capability_id: str, status: str, started_at: float, duration_ms: float = 0.0, *,
             category: str = "", summary: str = "", detail: str = "", turn: int | None = None,
             key: str = "") -> bool:
        """Notes one FINISHED action. Returns whether it was kept. Never raises."""
        if not self.enabled:
            return False
        try:
            run = ActionRun(capability_id, status, float(started_at), max(0, min(3_600_000, int(duration_ms))),
                            category, clean(summary, SUMMARY_MAX), clean(detail, DETAIL_MAX),
                            None if turn is None else max(0, min(10_000, int(turn))), key)
            if len(self._runs) >= MAX_RUNS_PER_CALL or not valid(run):
                self.dropped += 1
                if capability_id not in TRACKED or not valid(run):
                    log.warning("action tracking: a %s run was not kept (not a tracked action, or not in a form the table takes)",
                                capability_id[:60])
                return False
            if any(r.capability_id == run.capability_id and r.dedupe_key == run.dedupe_key for r in self._runs):
                return False
            self._runs.append(run)
            return True
        except Exception as exc:  # noqa: BLE001 - tracking must never reach the call
            self.dropped += 1
            log.warning("action tracking: could not note a run (%s)", type(exc).__name__)
            return False

    # ------------------------------------------------------------------ web search

    def search(self, outcome, began: float, turn: int, number: int) -> bool:
        """The web search the model asked for, from what the handler returned (search.SearchOutcome), or None when
        the caller interrupted before it finished."""
        status, category, summary, detail = search_result(outcome)
        return self.note(WEB_SEARCH, status, began, getattr(outcome, "ms", 0.0) if outcome is not None else
                         (time.time() - began) * 1000, category=category, summary=summary, detail=detail, turn=turn,
                         key=f"search:{turn}:{number}")

    # ------------------------------------------------------------------ goal checklist: one run per call

    def goal_refreshed(self, ok: bool, began: float) -> None:
        if not self.enabled:
            return
        self._goals_first = began if self._goals_first is None else self._goals_first
        self._goals_last = time.time()
        if ok:
            self.goals_ok += 1
        else:
            self.goals_failed += 1

    def goal_cancelled(self, began: float) -> None:
        if not self.enabled:
            return
        self._goals_first = began if self._goals_first is None else self._goals_first
        self._goals_last = time.time()
        self.goals_cancelled += 1

    def close_goals(self) -> None:
        """At the end of the call: one run summing up its checklist refreshes, if any were made."""
        total = self.goals_ok + self.goals_failed + self.goals_cancelled
        if not (self.enabled and total) or self._goals_first is None:
            return
        began, ms = self._goals_first, (self._goals_last - self._goals_first) * 1000
        counts = f"{self.goals_ok} of {total} refresh(es) worked"
        if self.goals_failed:
            self.note(GOALS, "failed", began, ms, category="not_completed", summary=counts,
                      detail="a refresh came back unusable", key="goals")
        elif self.goals_cancelled:
            self.note(GOALS, "cancelled", began, ms, category="not_completed",
                      summary=counts, detail="the call ended during a refresh", key="goals")
        else:
            self.note(GOALS, "succeeded", began, ms, summary=counts, key="goals")


def search_result(outcome) -> tuple[str, str, str, str]:
    """(status, category, summary, detail) for a finished web search, from the handler's own outcome. The reason
    strings are the handler's (voice_agent/search.py); anything it does not know is a provider error, named by its
    class only. `outcome` None: the search was cut off by the caller before it finished."""
    if outcome is None:
        return "cancelled", "caller_interrupted", "the caller spoke before the search finished", \
            "stopped when the caller interrupted"
    if outcome.ok:
        return "succeeded", "", f"{len(outcome.snippets)} result(s)", ""
    rejected = getattr(outcome, "rejected", "")
    reason = outcome.reason or ""
    if rejected:
        return "skipped", "validation_rejected", f"the request was refused: {rejected}", "not sent to the search provider"
    if reason == "no search provider":
        return "skipped", "no_provider", "no search provider is set up", "not sent to the search provider"
    if reason == "no query":
        return "skipped", "validation_rejected", "the request had no query", "not sent to the search provider"
    if reason.startswith("timeout after"):
        return "timed_out", "timeout", reason, "the provider did not answer in time"
    if m := re.fullmatch(r"HTTP (\d{3})", reason):
        return "failed", "provider_error", reason, f"the provider answered with status {m.group(1)}"
    if reason == "no results":
        return "failed", "no_results", "the provider returned nothing usable", ""
    name = reason if _CLASS.match(reason) and not _SECRETISH.search(reason) else "an error"
    return "failed", "provider_error", "the search could not be made", f"the call raised {name}"
