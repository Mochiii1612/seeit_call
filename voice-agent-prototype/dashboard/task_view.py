"""What a business reads on its Task history page (Phase 2d of the runtime and tools plan): the presentation of what the workers did for it.

Nothing here keeps a record of its own and nothing here writes. It reads two things that already exist and puts them in a business's words:

  * the attempts the workers finished, through dashboard/task_history.py (task_runs, TASK_RUNS=1): a call handed to the phone company, an
    email handed to the mail server, an event offered to Google Calendar, each with how it ended;
  * whether each background worker is alive and its passes succeed, through worker_status() (worker_state, TASK_OBSERVE=1, migration 0083),
    the function that already decides which workers matter to a workspace and leaves the platform's own out.

Which workers a business may be shown is decided HERE once more, by name (SERVICES): a worker that is not listed is never shown, whatever
worker_status() might one day return. Platform-only workers (wallets, the loss guard, retention, routing, agent rent, number watch) are not.

How a service's status is decided (health()). Five states, and a state is only claimed when the records show it:

  Failed    the loop's own passes are failing (worker_status: 'failing'), OR the last three attempts in the last 24 hours all failed.
  Stale     the loop has not finished a pass for three of its own intervals, at least two minutes, or was shut down (worker_status: 'stale';
            the interval is the worker's own, from worker_state.every_s, which is the only scheduling information there is).
  Degraded  the latest attempt in the last 24 hours did not succeed (failed, no answer, or not confirmed), but fewer than three in a row.
  Healthy   the loop is running (worker_status: 'running') and nothing above applies. A service with no attempts to show is healthy on
            the loop alone: "no work to do" is not a problem.
  Unknown   anything else: the loop's health is not being recorded (TASK_OBSERVE off, or the worker has never reported) and the attempts do
            not show a problem; or the status could not be read just now. Never a guess.

Failed is checked before Stale before Degraded before Healthy. An attempt older than 24 hours no longer counts against a service (a worker
with nothing to do records nothing, so an old failure would otherwise last for ever); the history still lists it. A calendar's "needs
reconnecting" is dropped from the health once the calendar has been reconnected since (calendar_connections.connected_at).
Attempts of the kinds that are not a failure of the service (skipped, cancelled) are not counted either way.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import date, datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

from dashboard import task_history, task_runs

log = logging.getLogger(__name__)

CAN_VIEW = ("owner", "manager")     # who may open the page (as who may connect Google Calendar or see the credits)
PAGE_SIZE = 25
RECENT_S = 86400                    # attempts newer than this count towards a service's status
STREAK = 3                          # this many attempts in a row that failed is Failed
PROBLEM_DAYS = 7                    # "recent problems" looks this far back
WINDOW = 50                         # attempts read per service for the overview (one query)
HEALTH_LOOKBACK = timedelta(days=PROBLEM_DAYS)

STATES = ("healthy", "degraded", "failed", "stale", "unknown")
STATE_LABELS = {"healthy": "Healthy", "degraded": "Degraded", "failed": "Failed", "stale": "Stale", "unknown": "Unknown"}


@dataclass(frozen=True)
class Service:
    key: str
    name: str
    blurb: str
    worker_id: str                      # the worker whose health speaks for it (worker_status)
    attempts: tuple[str, ...] = ()      # the capabilities whose attempts are listed for it (task_runs); () = health only
    fix_href: str = ""
    fix_label: str = ""


# The only workers a business is shown. Each id is one worker_status() can return for a workspace (the SQL decides whether it matters to
# this workspace); the platform's own workers are not here and so can never be shown.
SERVICES = (
    Service("calls", "Calls we place for you", "Call-backs you agreed, visit reminders, follow-ups and campaign calls.", "worker.dialer",
            ("worker.dialer", "schedule.callback_at_agreed_time", "schedule.visit_reminder", "schedule.pipeline_follow_ups"), "/calls-out", "Outbound calls"),
    Service("email", "Low-credit emails", "The email that warns you when your credits are running low.", "worker.low_credit_emails",
            ("worker.low_credit_emails",), "/billing", "Numbers & credits"),
    Service("calendar", "Google Calendar", "Adds the call-backs you agreed to your calendar and reads your busy times.", "worker.google_calendar",
            ("worker.google_calendar",), "/settings#calendar", "Calendar settings"),
    Service("whatsapp_replies", "WhatsApp replies", "The AI's replies to WhatsApp messages.", "worker.whatsapp_replies"),
    Service("whatsapp_notes", "WhatsApp lead notes", "Notes on leads taken from WhatsApp chats.", "worker.whatsapp_lead_notes"),
    Service("pipeline", "Pipeline", "Calls, messages and reminders for your Pipeline.", "worker.pipeline"),
    Service("pipeline_updates", "Pipeline team updates", "The updates sent to your team.", "worker.pipeline_team_updates"),
    Service("notices", "Number rent reminders", "Reminders about your numbers' rent.", "worker.notices"),
    Service("release", "Number release", "Looks after numbers that are due to be released.", "worker.auto_release"),
)
BY_KEY = {s.key: s for s in SERVICES}
BY_WORKER = {s.worker_id: s for s in SERVICES}
ATTEMPT_SERVICES = tuple(s for s in SERVICES if s.attempts)

OUTCOMES = {"": "Every outcome", "succeeded": "Went through", "failed": "Did not go through", "uncertain": "Not confirmed", "skipped": "Skipped"}


# ------------------------------------------------------------------------------------------------------------------ explanations

@dataclass(frozen=True)
class Explained:
    headline: str
    detail: str = ""
    tone: str = "neutral"               # good, warn, bad, neutral
    label: str = ""                     # the chip: "Went through", "Not confirmed", ...
    uncertain: bool = False
    action_label: str = ""
    action_href: str = ""


def _tries(event, last: int | None = None) -> str:
    return f" (try {event.attempt_no})" if event.attempt_no and event.attempt_no > 1 else ""


def explain(event) -> Explained:
    """An attempt in a business's words. Built only from fixed sentences, the capability, the status and the category: never from a
    provider's reply, an address, a number or an exception, and never claiming more than the record shows."""
    cap, status, cat = event.capability_id, event.status, event.error_category
    calendar_read = cap == "worker.google_calendar" and event.subject_kind == "workspace"
    reconnect = ("/settings#calendar", "Reconnect Google Calendar")
    if status == "cancelled":
        return Explained("This was stopped before it finished.", "Nothing more is known about it.", "neutral", "Stopped")
    if status == "skipped":
        if cat == "no_recipient":
            return Explained("No email was sent: there is no email address saved for you.", "Add one in your workspace settings to receive these.", "neutral", "Skipped",
                             action_label="Workspace settings", action_href="/settings")
        return Explained("This was skipped.", "", "neutral", "Skipped")

    if cap == "worker.low_credit_emails":
        if status == "succeeded":
            return Explained("The mail server accepted your low-credit email.", "Accepted for sending: it may take a moment to arrive, and delivery is not confirmed.", "good", "Accepted")
        if cat == "unclear":
            return Explained("We could not confirm whether your low-credit email was sent.", "The mail server may or may not have accepted it. It is not sent again today.", "warn", "Not confirmed", True)
        if cat == "refused":
            return Explained("The mail server refused your low-credit email.", "It was not sent, and is not sent again today.", "bad", "Did not go through")
        if cat == "send_failed":
            return Explained("Your low-credit email could not be sent.", "Callvilo could not reach the mail server. It is not sent again today.", "bad", "Did not go through")
        if cat == "no_recipient":
            return Explained("Your low-credit email was not sent: the email address saved for you is not valid.", "Check it in your workspace settings.", "bad", "Did not go through",
                             action_label="Workspace settings", action_href="/settings")
        return Explained("Your low-credit email was not sent because of a problem on our side.", "", "bad", "Did not go through")

    if cap == "worker.google_calendar":
        if status == "succeeded":
            again = "made again" in (event.summary or "")
            return Explained("Google Calendar has the appointment.", "Your calendar had been deleted, so Callvilo made it again first." if again else "", "good", "Went through")
        if cat == "token_revoked":
            return Explained("Google Calendar needs to be reconnected.", "Google no longer lets Callvilo use your calendar, so nothing new can be added until you reconnect it.", "bad", "Needs attention",
                             action_label=reconnect[1], action_href=reconnect[0])
        if cat == "unclear":
            return Explained("We could not confirm whether the appointment was added to Google Calendar.", "Google did not answer, so it may or may not be there. Callvilo checks again on its next pass and will not add it twice.", "warn", "Not confirmed", True)
        if cat == "timeout":
            return Explained("Google Calendar did not answer in time.", "Callvilo could not read your busy times and will try again.", "warn", "Did not go through")
        if cat == "provider_error":
            if calendar_read:
                return Explained("Google Calendar did not answer properly.", "Callvilo could not read your busy times and will try again.", "warn", "Did not go through")
            from dashboard import gcal
            last = (event.attempt_no or 0) >= gcal.EVENT_TRIES
            return Explained("Google Calendar would not take the appointment.", "Callvilo has stopped trying for this lead." if last else "Callvilo will try again.", "bad", "Did not go through")
        return Explained("The appointment could not be added because of a problem on our side.", "", "bad", "Did not go through")

    # the calls the dialler places (all four rules)
    if status == "succeeded":
        return Explained("The phone company accepted the call.", "Whether the person answered is shown in your conversations.", "good", "Went through")
    if cat == "unclear":
        return Explained("We could not confirm whether the call was placed.", "The phone company did not answer clearly, so it was not tried again, to avoid calling twice.", "warn", "Not confirmed", True)
    if cat == "refused":
        return Explained("The phone company refused to place the call.", "It was not made.", "bad", "Did not go through")
    return Explained("The call could not be placed because of a problem on our side.", "", "bad", "Did not go through")


# ------------------------------------------------------------------------------------------------------------------ status

@dataclass(frozen=True)
class Loop:
    """What worker_status() says of one worker."""
    state: str                          # running, failing, stale, unknown
    last_pass_age_s: int | None
    last_ok_age_s: int | None


@dataclass(frozen=True)
class Health:
    state: str                          # one of STATES
    reason: str                         # a sentence for the business


def _counts(event) -> bool:
    """Whether an attempt says something about the service's health (a skip or a stop does not)."""
    return event.status in ("succeeded", "failed", "timed_out")


def health(loop: Loop | None, attempts, now: datetime, *, reconnected_at: datetime | None = None) -> Health:
    """The status of one service. `loop`: worker_status's answer, or None when it could not be read. `attempts`: newest first, or None when
    this service has none to show or they are not being recorded. See the module's text for the rules."""
    recent = [a for a in (attempts or ()) if _counts(a) and (now - a.finished_at).total_seconds() <= RECENT_S
              and not (a.error_category == "token_revoked" and reconnected_at is not None and a.finished_at < reconnected_at)]
    state = loop.state if loop is not None else None
    if state == "failing":
        return Health("failed", "Its latest runs have been failing.")
    if len(recent) >= STREAK and all(a.status != "succeeded" for a in recent[:STREAK]):
        return Health("failed", f"The last {STREAK} attempts did not go through.")
    if state == "stale":
        return Health("stale", "It has not run when it should have. It may have stopped.")
    if recent and recent[0].status != "succeeded":
        what = explain(recent[0])
        return Health("degraded", "The latest attempt could not be confirmed." if what.uncertain else "The latest attempt did not go through.")
    if state == "running":
        return Health("healthy", "Running normally.")
    if loop is None:
        return Health("unknown", "Its status could not be read just now.")
    return Health("unknown", "Its status is not being recorded yet.")


# ------------------------------------------------------------------------------------------------------------------ reading

async def read_loops(db, workspace_id) -> dict[str, Loop] | None:
    """worker_status() for this workspace: {worker id: Loop}. Only the workers in SERVICES are kept. None when it could not be read
    (the function missing, the database slow): the page then says unknown, never a guess."""
    try:
        async with db.workspace(workspace_id, None) as q:
            await q.conn.execute("SET LOCAL statement_timeout = 2000")
            cur = await q.conn.execute("SELECT worker_id, state, last_pass_age_s, last_ok_age_s FROM worker_status()")
            rows = await cur.fetchall()
    except Exception as exc:  # noqa: BLE001
        log.warning("task view: worker status could not be read (%s)", type(exc).__name__)
        return None
    return {r["worker_id"]: Loop(r["state"] if r["state"] in ("running", "failing", "stale", "unknown") else "unknown", r["last_pass_age_s"], r["last_ok_age_s"])
            for r in rows if r["worker_id"] in BY_WORKER}


async def calendar_reconnected_at(db, workspace_id) -> datetime | None:
    """When the calendar was last (re)connected, if it is connected now: an attempt that found access refused before then is old news."""
    try:
        async with db.workspace(workspace_id, None) as q:
            row = await q.one("SELECT status, connected_at FROM calendar_connections WHERE workspace_id = %(ws)s")
    except Exception:  # noqa: BLE001
        return None
    return row["connected_at"] if row and row["status"] == "connected" else None


@dataclass(frozen=True)
class Row:
    service: Service
    health: Health
    last_at: datetime | None            # the last attempt, or the last pass of a worker with none to show
    last_ok_at: datetime | None
    last_is_attempt: bool
    problems: int | None                # attempts that did not go through in the last 7 days; None = not recorded
    problems_capped: bool
    latest_problem: Explained | None
    checked_s: int | None               # how long ago the worker last finished a pass


@dataclass(frozen=True)
class Overview:
    rows: tuple[Row, ...] = ()
    monitored: bool = False             # worker health is being recorded (TASK_OBSERVE)
    recorded: bool = False              # attempts are being recorded (TASK_RUNS)
    health_ok: bool = True              # worker_status could be read
    attempts_ok: bool = True            # the history could be read


async def overview(db, workspace_id, settings, now: datetime | None = None) -> Overview:
    now = now or datetime.now(timezone.utc)
    loops = await read_loops(db, workspace_id) if settings.task_observe else {}
    attempts_ok = True
    reconnected = None
    rows = []
    for service in SERVICES:
        loop = loops.get(service.worker_id) if loops else None     # worker_status lists only the workers that matter to this workspace
        window = None
        if service.attempts and settings.task_runs and attempts_ok:     # one unreadable read is enough: the others would only wait as long
            page = await task_history.history(db, workspace_id, capabilities=list(service.attempts), since=now - timedelta(days=90), limit=WINDOW)
            if page.ok:
                window = list(page.items)
            else:
                attempts_ok = False
        if loop is None and not window:
            continue                                               # nothing to say about it for this workspace
        if service.key == "calendar" and window and any(a.error_category == "token_revoked" for a in window):
            reconnected = await calendar_reconnected_at(db, workspace_id)
        # what the loop's health is: unreadable (None), or known, or not recorded at all (unknown)
        known = None if (settings.task_observe and loops is None) else (loop or Loop("unknown", None, None))
        status = health(known, window, now, reconnected_at=reconnected)
        last_ok = next((a for a in window or () if a.status == "succeeded"), None)
        if window and last_ok is None and len(window) >= WINDOW:    # none in the window: the latest one ever, in one more query
            more = await task_history.history(db, workspace_id, capabilities=list(service.attempts), statuses=["succeeded"], limit=1)
            last_ok = more.items[0] if more.ok and more.items else None
        horizon = now - HEALTH_LOOKBACK
        bad = [a for a in window or () if a.status in ("failed", "timed_out") and a.finished_at >= horizon]
        capped = bool(window) and len(window) >= WINDOW and window[-1].finished_at >= horizon
        if window:
            last_at, last_ok_at, is_attempt = window[0].finished_at, (last_ok.finished_at if last_ok else None), True
        else:
            last_at = now - timedelta(seconds=loop.last_pass_age_s) if loop and loop.last_pass_age_s is not None else None
            last_ok_at = now - timedelta(seconds=loop.last_ok_age_s) if loop and loop.last_ok_age_s is not None else None
            is_attempt = False
        rows.append(Row(service, status, last_at, last_ok_at, is_attempt, len(bad) if window is not None else None, capped,
                        explain(bad[0]) if bad else None, loop.last_pass_age_s if loop else None))
    return Overview(tuple(rows), monitored=settings.task_observe, recorded=settings.task_runs, health_ok=loops is not None, attempts_ok=attempts_ok)


# ------------------------------------------------------------------------------------------------------------------ the history's question

@dataclass(frozen=True)
class Filters:
    service: str = ""
    outcome: str = ""
    start: str = ""                     # YYYY-MM-DD as the person typed it, if valid
    end: str = ""
    cursor: str = ""
    errors: tuple[str, ...] = ()

    def query(self, **change) -> str:
        """The page's own query string with some parts changed (no cursor unless asked): for links."""
        values = {"service": self.service, "outcome": self.outcome, "from": self.start, "to": self.end, "cursor": self.cursor, **change}
        from urllib.parse import urlencode
        text = urlencode([(k, v) for k, v in values.items() if v])
        return f"?{text}" if text else ""


def _day(text: str) -> date | None:
    try:
        return date.fromisoformat(text) if len(text) == 10 else None
    except ValueError:
        return None


def parse(params) -> Filters:
    """What the address says, made safe: anything that is not one of ours is dropped and said so, never passed on."""
    errors = []
    service = (params.get("service") or "").strip()
    if service and (service not in BY_KEY or not BY_KEY[service].attempts):
        errors.append("That service is not one we keep a history for.")
        service = ""
    outcome = (params.get("outcome") or "").strip()
    if outcome not in OUTCOMES:
        errors.append("That outcome is not one we know.")
        outcome = ""
    start, end = (params.get("from") or "").strip(), (params.get("to") or "").strip()
    if start and _day(start) is None:
        errors.append("The first date is not a date.")
        start = ""
    if end and _day(end) is None:
        errors.append("The last date is not a date.")
        end = ""
    if start and end and _day(start) > _day(end):
        errors.append("The first date is after the last one.")
        start = end = ""
    cursor = (params.get("cursor") or "").strip()
    return Filters(service, outcome, start, end, cursor[:80], tuple(errors))


def question(filters: Filters, tz: ZoneInfo) -> dict:
    """The arguments for task_history.history() that these filters stand for (dates are the business's own days)."""
    out: dict = {"limit": PAGE_SIZE}
    if filters.service:
        out["capabilities"] = list(BY_KEY[filters.service].attempts)
    if filters.outcome == "succeeded":
        out["statuses"] = ["succeeded"]
    elif filters.outcome == "failed":
        out.update(statuses=["failed", "timed_out"], uncertain=False)
    elif filters.outcome == "uncertain":
        out["uncertain"] = True
    elif filters.outcome == "skipped":
        out["statuses"] = ["skipped", "cancelled"]
    if filters.start:
        out["since"] = datetime.combine(_day(filters.start), dtime.min, tz)
    if filters.end:
        out["until"] = datetime.combine(_day(filters.end) + timedelta(days=1), dtime.min, tz)
    if filters.cursor:
        out["cursor"] = filters.cursor
    return out


@dataclass(frozen=True)
class Line:
    """One row of the history, ready to show."""
    at: datetime
    service: str
    explained: Explained
    attempt_no: int | None
    took: str
    late: str


def _took(ms: int) -> str:
    return "under a second" if ms < 1000 else f"{ms / 1000:.1f} s"


def _late(seconds: int | None) -> str:
    if seconds is None or seconds < 120:
        return ""
    minutes = seconds // 60
    return f"{minutes} min after it was due" if minutes < 120 else f"{minutes // 60} h after it was due"


def lines(page) -> list[Line]:
    names = {}
    for service in ATTEMPT_SERVICES:
        for cap in service.attempts:
            names[cap] = service.name
    return [Line(e.finished_at, names.get(e.capability_id, e.capability), explain(e), e.attempt_no, _took(e.duration_ms), _late(e.late_s)) for e in page.items]


async def history(db, workspace_id, filters: Filters, tz: ZoneInfo):
    """The page of the history these filters ask for, from the one read model."""
    return await task_history.history(db, workspace_id, **question(filters, tz))
