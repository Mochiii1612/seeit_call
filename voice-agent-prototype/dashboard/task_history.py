"""The read side of task_runs: one tenant-scoped way to read what the background workers ATTEMPTED for a business (Phase 2c-3 of the
runtime and tools plan). No screen uses it yet (Phase 2d); nothing here writes, and it adds no table, index or migration.

    page = await task_history.history(db, workspace_id, capabilities=["worker.google_calendar"], uncertain=True, limit=50)
    page.items          the attempts, newest first (TaskEvent, below)
    page.next_cursor    pass it back as cursor= for the next page; None at the end
    page.ok             False when the history could not be read; page.reason says why in a fixed word: "unavailable" or "bad_request"

What it is. task_runs is a record of ATTEMPTS: a call handed to Vobiz, an email handed to the mail relay, an event offered to Google, each
with how it ended. It is an observability layer. What became of the business operation (the call answered, the email read, the event
still in the calendar) stays in the domain's own records (outbound_calls, calls, credit_alerts, leads, calendar_connections), which
remain the source of truth and are never copied or replaced by this.

Rules it keeps:
  * Tenant. The workspace is an argument of the caller's session, never a filter; every query runs inside db.workspace(...), so the
    row-level security (forced, on the table) and the query's own `workspace_id = %(ws)s` both hold. A subject id or a run id from
    another business finds nothing. Nothing here takes a workspace from a filter, a cursor or a row.
  * Classifications are the table's own, passed on untouched: status (succeeded, failed, timed_out, skipped, cancelled), error category
    (refused, unclear, timeout, provider_error, token_revoked, no_recipient, send_failed, internal_error). `uncertain` is only the
    table's `unclear` (the provider may have done it) said as a flag, so it can be filtered on; nothing is reclassified.
  * Only what is safe to show. The table holds no phone number, address, event id, provider message or exception text, and its CHECKs
    refuse them; the sentences are cleaned again on the way out (a sentence the table's rules would refuse is shown as empty), and the
    internal dedupe key and the workspace id are never returned.
  * One query for a page (limit + 1 rows, to know whether there is more), one for a count; the existing indexes serve both.
  * Never raises for the database: a slow, locked or missing table gives a page with ok=False and reason "unavailable" (logged by
    class name only), after at most READ_TIMEOUT_S. Bad input (an unknown capability or status, a cursor that is not ours, a limit that
    is not a number) gives reason "bad_request" without touching the database.
  * Only the capabilities that are hooked (task_runs.HOOKED) are read, so a capability the table may one day allow but nothing records
    never appears.

Ordering: finished_at, then id, newest first by default (oldest first on request); both directions page by a keyset cursor over
(finished_at, id), so a page never repeats or skips a row when new attempts arrive, and a cursor holds no workspace and no secret.
All timestamps are timezone-aware UTC (the table's timestamptz), and `late_s` is how long after it was due an attempt finished.
"""

from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from dashboard import task_runs
from voice_agent.action_tracking import STATUSES, class_name, clean

log = logging.getLogger(__name__)

DEFAULT_LIMIT = 50
MAX_LIMIT = 200
READ_TIMEOUT_S = 2.0          # for one read, lock waits included (statement_timeout, with a little more for the round trip)
SUBJECT_KINDS = task_runs.SUBJECT_KINDS
CATEGORIES = task_runs.CATEGORIES
_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)

COLUMNS = ("id, capability_id, subject_kind, subject_id, attempt_no, scheduled_for, started_at, finished_at, duration_ms, status,"
           " error_category, result_summary, error_detail")


@dataclass(frozen=True)
class TaskEvent:
    """One finished attempt, as a business may read it."""
    id: str                       # the attempt's own id
    task_id: str                  # the identity of what it was about: "{capability}/{subject kind}/{subject id}" ("workspace" when none)
    capability_id: str
    capability: str               # its name in the capability registry
    subject_kind: str             # outbound_call, lead, workspace, credit_alert
    subject_id: str | None        # the row it was about (an id, never a number or an address)
    attempt_no: int | None        # which try, when the work has tries
    scheduled_for: datetime | None
    started_at: datetime
    finished_at: datetime
    duration_ms: int
    status: str
    error_category: str | None    # None exactly when status is "succeeded"
    summary: str
    detail: str
    uncertain: bool               # the table's "unclear": the provider may have done it
    late_s: int | None            # seconds between when it was due and when it finished (never negative); None if nothing was scheduled

    def as_dict(self) -> dict:
        """Plain JSON-safe values (ISO 8601 UTC for the times)."""
        out = {k: getattr(self, k) for k in self.__dataclass_fields__}
        for k in ("scheduled_for", "started_at", "finished_at"):
            out[k] = iso(out[k])
        return out


@dataclass(frozen=True)
class Page:
    items: tuple[TaskEvent, ...] = ()
    next_cursor: str | None = None
    ok: bool = True
    reason: str = ""              # "" when ok; "unavailable" (could not be read now) or "bad_request" (the question was not valid)


@dataclass(frozen=True)
class Counts:
    """How many attempts a window holds, by capability and status (one query)."""
    by_capability: dict = field(default_factory=dict)    # {capability_id: {status: n}}
    uncertain: int = 0
    total: int = 0
    ok: bool = True
    reason: str = ""


@dataclass(frozen=True)
class Described:
    id: str
    name: str
    summary: str
    recorded: str                 # the registry's own words about what is and is not recorded


def iso(when: datetime | None) -> str | None:
    return None if when is None else when.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def capabilities() -> tuple[Described, ...]:
    """The capabilities whose attempts can be read here, in the table's order, with the registry's words about what each records. Pure."""
    from voice_agent.capabilities import REGISTRY
    return tuple(Described(c, REGISTRY[c].name, REGISTRY[c].summary, REGISTRY[c].tracking) for c in task_runs.CAPABILITIES
                 if c in task_runs.HOOKED and c in REGISTRY)


def _names() -> dict[str, str]:
    return {d.id: d.name for d in capabilities()}


# ------------------------------------------------------------------------------------------------------------------ cursors

def encode_cursor(finished_at: datetime, run_id) -> str:
    micros = (finished_at.astimezone(timezone.utc) - _EPOCH) // timedelta(microseconds=1)
    return base64.urlsafe_b64encode(f"{micros}:{uuid.UUID(str(run_id)).hex}".encode()).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, uuid.UUID]:
    """The (finished_at, id) a cursor stands for. Raises ValueError for anything that is not one of ours."""
    try:
        if not isinstance(cursor, str) or not 0 < len(cursor) <= 80:
            raise ValueError
        text = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode("ascii")
        micros, hexid = text.split(":")
        if not micros.isdigit() or len(micros) > 18 or len(hexid) != 32:
            raise ValueError
        return _EPOCH + timedelta(microseconds=int(micros)), uuid.UUID(hex=hexid)
    except (ValueError, binascii.Error, UnicodeDecodeError, OverflowError):
        raise ValueError("cursor") from None


# ------------------------------------------------------------------------------------------------------------------ the question

class _Bad(ValueError):
    pass


def _members(values, allowed, what: str, default=None) -> list[str] | None:
    if values is None:
        return default
    if isinstance(values, str):
        values = [values]
    try:
        values = list(values)
    except TypeError:
        raise _Bad(what) from None
    if not values or any(v not in allowed for v in values):
        raise _Bad(what)
    return sorted(set(values))


def _when(value, what: str) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise _Bad(what)
    return value.astimezone(timezone.utc)


def _subject(value) -> uuid.UUID | None:
    if value is None:
        return None
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        raise _Bad("subject_id") from None


def _where(workspace_id, *, capabilities, statuses, categories, subject_kind, subject_id, uncertain, since, until) -> tuple[list[str], dict]:
    """The WHERE clauses and their parameters; raises _Bad for a question that is not valid."""
    workspace = _subject(workspace_id)
    if workspace is None:
        raise _Bad("workspace")
    caps = _members(capabilities, task_runs.HOOKED, "capabilities", default=[c for c in task_runs.CAPABILITIES if c in task_runs.HOOKED])
    where = ["workspace_id = %(ws)s", "capability_id = ANY(%(caps)s)"]
    params: dict = {"caps": caps}
    states = _members(statuses, STATUSES, "statuses")
    if states:
        where.append("status = ANY(%(statuses)s)")
        params["statuses"] = states
    cats = _members(categories, CATEGORIES, "categories")
    if cats:
        where.append("error_category = ANY(%(categories)s)")
        params["categories"] = cats
    if subject_kind is not None:
        if subject_kind not in SUBJECT_KINDS:
            raise _Bad("subject_kind")
        where.append("subject_kind = %(subject_kind)s")
        params["subject_kind"] = subject_kind
    subject = _subject(subject_id)
    if subject is not None:
        where.append("subject_id = %(subject_id)s")
        params["subject_id"] = subject
    if uncertain is not None:
        if not isinstance(uncertain, bool):
            raise _Bad("uncertain")
        where.append("error_category IS NOT DISTINCT FROM 'unclear'" if uncertain else "error_category IS DISTINCT FROM 'unclear'")
    after, before = _when(since, "since"), _when(until, "until")
    if after is not None:
        where.append("finished_at >= %(since)s")
        params["since"] = after
    if before is not None:
        where.append("finished_at < %(until)s")
        params["until"] = before
    return where, params


def _event(row: dict, names: dict[str, str]) -> TaskEvent | None:
    """A row as a TaskEvent, or None for one this reader should not show (a capability it does not read)."""
    cap = row["capability_id"]
    if cap not in names:
        return None
    subject = str(row["subject_id"]) if row["subject_id"] is not None else None
    due, done = row["scheduled_for"], row["finished_at"]
    late = None if due is None else max(0, int((done - due).total_seconds()))
    category = row["error_category"]
    return TaskEvent(
        id=str(row["id"]), task_id=f"{cap}/{row['subject_kind']}/{subject or 'workspace'}", capability_id=cap, capability=names[cap],
        subject_kind=row["subject_kind"], subject_id=subject, attempt_no=row["attempt_no"], scheduled_for=due, started_at=row["started_at"],
        finished_at=done, duration_ms=row["duration_ms"], status=row["status"], error_category=category,
        summary=clean(row["result_summary"] or "", task_runs.SUMMARY_MAX), detail=clean(row["error_detail"] or "", task_runs.DETAIL_MAX),
        uncertain=category == "unclear", late_s=late)


async def _read(db, workspace_id, sql: str, params: dict) -> list[dict]:
    async def run():
        async with db.workspace(_subject(workspace_id), None) as q:
            await q.conn.execute(f"SET LOCAL statement_timeout = {int(READ_TIMEOUT_S * 1000)}")
            return await q.all(sql, **params)
    return await asyncio.wait_for(run(), READ_TIMEOUT_S + 0.5)


def _unavailable(exc: BaseException) -> str:
    log.warning("task history: could not be read (%s)", class_name(exc))
    return "unavailable"


# ------------------------------------------------------------------------------------------------------------------ the reads

async def history(db, workspace_id, *, capabilities=None, statuses=None, categories=None, subject_kind: str | None = None, subject_id=None,
                  uncertain: bool | None = None, since: datetime | None = None, until: datetime | None = None, newest_first: bool = True,
                  limit: int = DEFAULT_LIMIT, cursor: str | None = None) -> Page:
    """A page of this business's attempts. since is inclusive, until exclusive (on finished_at, aware datetimes). Never raises for the
    database or for bad input: see Page.ok and Page.reason."""
    try:
        where, params = _where(workspace_id, capabilities=capabilities, statuses=statuses, categories=categories, subject_kind=subject_kind,
                               subject_id=subject_id, uncertain=uncertain, since=since, until=until)
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise _Bad("limit")
        limit = min(limit, MAX_LIMIT)
        if cursor is not None:
            try:
                at, run_id = decode_cursor(cursor)
            except ValueError:
                raise _Bad("cursor") from None
            where.append("(finished_at, id) " + ("<" if newest_first else ">") + " (%(at)s, %(run_id)s)")
            params.update(at=at, run_id=run_id)
    except _Bad:
        return Page(ok=False, reason="bad_request")
    way = "DESC" if newest_first else "ASC"
    sql = f"SELECT {COLUMNS} FROM task_runs WHERE {' AND '.join(where)} ORDER BY finished_at {way}, id {way} LIMIT %(n)s"
    try:
        rows = await _read(db, workspace_id, sql, {**params, "n": limit + 1})
    except Exception as exc:  # noqa: BLE001 - a history that cannot be read is an empty page that says so, never an error in the caller
        return Page(ok=False, reason=_unavailable(exc))
    names = _names()
    more = len(rows) > limit
    shown = rows[:limit]
    items = tuple(e for e in (_event(r, names) for r in shown) if e is not None)
    return Page(items=items, next_cursor=encode_cursor(shown[-1]["finished_at"], shown[-1]["id"]) if more and shown else None)


async def get(db, workspace_id, run_id) -> Page:
    """One attempt by its id, as a page of one or none: an id that does not exist, or belongs to another business, is an empty page
    (ok), exactly as one that never existed."""
    try:
        where, params = _where(workspace_id, capabilities=None, statuses=None, categories=None, subject_kind=None, subject_id=None,
                               uncertain=None, since=None, until=None)
        wanted = _subject(run_id)
        if wanted is None:
            raise _Bad("run_id")
    except _Bad:
        return Page(ok=False, reason="bad_request")
    sql = f"SELECT {COLUMNS} FROM task_runs WHERE {' AND '.join(where)} AND id = %(run_id)s"
    try:
        rows = await _read(db, workspace_id, sql, {**params, "run_id": wanted})
    except Exception as exc:  # noqa: BLE001
        return Page(ok=False, reason=_unavailable(exc))
    names = _names()
    return Page(items=tuple(e for e in (_event(r, names) for r in rows) if e is not None))


async def counts(db, workspace_id, *, since: datetime | None = None, until: datetime | None = None) -> Counts:
    """How many attempts there are in a window, by capability and status, and how many were uncertain: one query."""
    try:
        where, params = _where(workspace_id, capabilities=None, statuses=None, categories=None, subject_kind=None, subject_id=None,
                               uncertain=None, since=since, until=until)
    except _Bad:
        return Counts(ok=False, reason="bad_request")
    sql = ("SELECT capability_id, status, count(*) AS n, count(*) FILTER (WHERE error_category = 'unclear') AS unclear FROM task_runs"
           f" WHERE {' AND '.join(where)} GROUP BY capability_id, status")
    try:
        rows = await _read(db, workspace_id, sql, params)
    except Exception as exc:  # noqa: BLE001
        return Counts(ok=False, reason=_unavailable(exc))
    by: dict[str, dict[str, int]] = {}
    for r in rows:
        by.setdefault(r["capability_id"], {})[r["status"]] = int(r["n"])
    return Counts(by_capability=by, uncertain=sum(int(r["unclear"]) for r in rows), total=sum(int(r["n"]) for r in rows))
