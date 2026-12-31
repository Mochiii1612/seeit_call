"""Deleting one call: the dashboard's side (Phase 2 of the call deletion project; migrations/0086_call_deletion.sql).

THE ONE WAY a call is deleted, for an inbound or an outbound call, from wherever a person asks for it (a later phase puts the button on each
screen; every one of them calls delete_call() below and nothing else):

    delete_call(db, session, call_id, ip)
        1. authorise: an owner or a manager of the signed-in session's workspace (checked here and again in the database)
        2. ONE transaction (the SQL function delete_call): the call and everything that belongs to that call alone are deleted or redacted,
           a tombstone is written so the phone agent can never write the same call again, and a cleanup row (the outbox) is written for what
           a transaction cannot reach; every dependency is checked before it may commit, and one left behind undoes it all
        3. after the commit: this process's cached copy of the recording is dropped
        4. outside the transaction, by the processes that own them, with retries: the recording in Supabase Storage (process_storage, here)
           and the recording's files and the agent's own copy of the call (the phone agent, voice_agent/call_cleanup.py)

Honest states (state_of): a deletion is "database_deleted" the moment the transaction commits, "cleanup_in_progress" while a step is under
way or waiting to be tried again, "cleanup_failed" when a step gave up after its tries (retry() puts it back), and "fully_deleted" only when
EVERY step has said it is done. ("requested" is the state of a request that has not committed: a request and the database deletion commit
together, so it is never stored.) A deletion is never reported as complete while a step is outstanding, and a step that cannot be done
(no worker for it yet, the agent not running) leaves it incomplete: it is not guessed.

What is not deleted, and why (documented in docs/CALL_DELETION.md): the lead itself (and, when it is not KNOWN to be the call's, everything in
it), what a person set on it, the Pipeline's person and tasks, the money records, the do-not-call list and consent evidence. Copies outside
our control (WhatsApp messages already sent, the server's technical logs) cannot be recalled and are never reported as deleted
(external_report says so, in words a person can be shown).

Outside our database there are four steps, each done by the process that owns it and each checked before it is called done: the recording in
Supabase Storage and this process's cache (process_storage), the Google Calendar event made from the lead (process_calendar: deleted if the
booking was the call's alone, else its title and description rewritten without the call's information; read back to check), the Pipeline's
Google Sheet (process_sheet: rewritten from the database and read back to check it matches), and, in the phone agent, the recording's files and
its own history (voice_agent/call_cleanup.py).
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass

from zoneinfo import ZoneInfo

from dashboard import activity, gcal, pipeline_sheet
from dashboard.auth import Session
from dashboard.db import Database
from voice_agent.action_tracking import class_name

log = logging.getLogger(__name__)

CAN_DELETE = ("owner", "manager")
EVERY_S = 30.0
BATCH = 10

REQUESTED = "requested"
DATABASE_DELETED = "database_deleted"
IN_PROGRESS = "cleanup_in_progress"
FULLY_DELETED = "fully_deleted"
FAILED = "cleanup_failed"
STATES = (REQUESTED, DATABASE_DELETED, IN_PROGRESS, FULLY_DELETED, FAILED)
STATE_LABELS = {REQUESTED: "Deletion requested", DATABASE_DELETED: "Database records deleted", IN_PROGRESS: "External cleanup in progress",
                FULLY_DELETED: "Fully deleted", FAILED: "Cleanup failed: needs a retry"}
_FROM_DB = {"db_deleted": DATABASE_DELETED, "cleaning": IN_PROGRESS, "done": FULLY_DELETED, "failed": FAILED}

DELETED, ALREADY, NOT_FOUND, REFUSED = "deleted", "already_deleted", "not_found", "refused"


@dataclass(frozen=True)
class Deletion:
    outcome: str                    # deleted, already_deleted, not_found, refused (not allowed)
    state: str | None = None        # one of STATES; None when there was no deletion (not found, refused)
    storage: str | None = None      # the steps, as the outbox has them: pending, working, done, failed, not_required
    agent: str | None = None
    calendar: str | None = None
    sheet: str | None = None
    error: str = ""                 # the class name of the last failure of a step, never its text
    stem: str = ""                  # the recording's name, for the cache (only on the request that deleted it)

    @property
    def label(self) -> str:
        return STATE_LABELS.get(self.state or "", "")

    @property
    def complete(self) -> bool:
        return self.state == FULLY_DELETED


def state_of(db_state: str | None) -> str | None:
    return _FROM_DB.get(db_state or "")


def _id(value) -> uuid.UUID | None:
    try:
        return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))
    except (ValueError, AttributeError, TypeError):
        return None


async def delete_call(db: Database, session: Session, call_id, ip: str | None = None, *, fetched=None) -> Deletion:
    """Deletes one call of the session's workspace. Safe to repeat: the second request finds it already deleted and says how far the
    cleanup has got. Never raises for a call that does not exist or belongs to another workspace (both are "not found")."""
    if not session.can(*CAN_DELETE) or session.workspace_id is None:
        return Deletion(REFUSED)
    wanted = _id(call_id)
    if wanted is None:
        return Deletion(NOT_FOUND)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        cur = await q.conn.execute("SELECT * FROM delete_call(%s)", (wanted,))
        row = await cur.fetchone()
        outcome = row["outcome"]
        if outcome == DELETED:
            # In the same transaction as the deletion: who did it and when (never what was in the call).
            await activity.add(q, session, "call.deleted", target="a call", ip=ip)
    if outcome == NOT_FOUND:
        return Deletion(NOT_FOUND)
    if outcome == DELETED and fetched is not None and row["recording_stem"]:
        await asyncio.to_thread(fetched.forget, row["recording_stem"])  # a deleted recording is not played from this process's cache
    return Deletion(outcome, state_of(row["state"]), row["storage_state"], row["agent_state"], row["calendar_state"], row["sheet_state"],
                    stem=row["recording_stem"] if outcome == DELETED else "")


async def status(db: Database, session: Session, call_id) -> Deletion:
    """How far the cleanup of a deleted call has got (owner or manager of its workspace; another workspace's call is not found)."""
    if not session.can(*CAN_DELETE) or session.workspace_id is None:
        return Deletion(REFUSED)
    wanted = _id(call_id)
    if wanted is None:
        return Deletion(NOT_FOUND)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        row = await (await q.conn.execute("SELECT * FROM call_deletion_status(%s)", (wanted,))).fetchone()
    if row is None:
        return Deletion(NOT_FOUND)
    return Deletion(ALREADY, state_of(row["state"]), row["storage_state"], row["agent_state"], row["calendar_state"], row["sheet_state"],
                    row["last_error"])


async def retry(db: Database, session: Session, call_id) -> Deletion:
    """Puts back a cleanup step that gave up, so its worker tries it again."""
    if not session.can(*CAN_DELETE) or session.workspace_id is None:
        return Deletion(REFUSED)
    wanted = _id(call_id)
    if wanted is None:
        return Deletion(NOT_FOUND)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        got = await (await q.conn.execute("SELECT call_deletion_retry(%s) AS s", (wanted,))).fetchone()
    if got["s"] is None:
        return Deletion(NOT_FOUND)
    return await status(db, session, wanted)


# ------------------------------------------------------------------------------------------------------------------ the storage step

async def process_storage(db: Database, store, fetched=None, limit: int = BATCH) -> tuple[int, int]:
    """The dashboard's step of the cleanup: claims the recordings due, deletes each from Supabase Storage, checks that it is gone, drops this
    process's cached copy and reports; (done, failed). One that fails does not stop the others and is tried again later. With no storage
    configured there is nothing for this process to delete (the phone agent's step also deletes the Supabase copy, last)."""
    async with db.identity() as q:
        rows = await (await q.conn.execute("SELECT * FROM call_cleanup_claim('storage', %s)", (limit,))).fetchall()
    done = failed = 0
    for row in rows:
        stem = row["recording_stem"] or ""
        ok, why = True, ""
        try:
            if stem:
                if store is not None:
                    await asyncio.to_thread(store.delete, stem)
                    left = await asyncio.to_thread(store.present, stem)
                    if left:
                        raise RuntimeError("files still in storage")
                if fetched is not None:
                    await asyncio.to_thread(fetched.forget, stem)
        except Exception as exc:  # noqa: BLE001 - reported by class name only; the worker tries again
            ok, why = False, class_name(exc)
            log.warning("call cleanup %s: the recording's copy in storage was not deleted, will be tried again (%s)", str(row["id"])[:8], why)
        async with db.identity() as q:
            await q.conn.execute("SELECT call_cleanup_report(%s, 'storage', %s, %s)", (row["id"], ok, why))
        done += ok
        failed += not ok
    return done, failed


class Unverified(RuntimeError):
    """A step did what it was asked but the check afterwards did not find the result: the step is not done."""


class NotConnected(RuntimeError):
    """The Google connection the step needs is gone: until it is made again the copy there cannot be reached."""


async def _claim(db: Database, step: str, limit: int) -> list[dict]:
    async with db.identity() as q:
        return await (await q.conn.execute("SELECT * FROM call_cleanup_claim(%s, %s)", (step, limit))).fetchall()


async def _report(db: Database, row: dict, step: str, ok: bool, why: str) -> None:
    async with db.identity() as q:
        await q.conn.execute("SELECT call_cleanup_report(%s, %s, %s, %s)", (row["id"], step, ok, why))


async def process_calendar(db: Database, settings, api, limit: int = BATCH) -> tuple[int, int]:
    """The Calendar step: the event made from the deleted call's lead. If the booking was the call's alone the event is DELETED; otherwise its
    title and description are rewritten without the call's information (phone number, details, summary, link, mention of the call) and the
    time is left alone. Either way it is read back before the step is done. An event already gone is done (nothing is left to remove); a
    connection that is revoked or gone, or Google not answering, fails the step by class name and it is tried again (then 'failed' until a retry:
    reconnecting the calendar first lets a retry succeed). Only the Callvilo calendar's own event is ever touched."""
    done = failed = 0
    for row in await _claim(db, "calendar", limit):
        ok, why = True, ""
        try:
            await _calendar_one(db, settings, api, row)
        except Exception as exc:  # noqa: BLE001 - class name only
            ok, why = False, class_name(exc)
            log.warning("call cleanup %s: the calendar event was not cleaned, will be tried again (%s)", str(row["id"])[:8], why)
        await _report(db, row, "calendar", ok, why)
        done += ok
        failed += not ok
    return done, failed


async def _calendar_one(db: Database, settings, api, row: dict) -> None:
    ws, lead_id, event_id = row["workspace_id"], row["calendar_lead_id"], row["calendar_event_id"]
    if not event_id or not lead_id:
        raise Unverified("no event named")
    async with db.workspace(ws, None) as q:
        conn = await q.one("SELECT calendar_id, refresh_token FROM calendar_connections WHERE workspace_id = %(ws)s")
        lead = await q.one("SELECT fields, outcome FROM leads WHERE workspace_id = %(ws)s AND id = %(id)s", id=lead_id)
    if conn is None:
        raise NotConnected("the calendar is not connected")
    token = gcal.unseal(settings.secret, ws, conn["refresh_token"])
    if token is None:
        raise NotConnected("the saved connection cannot be read")
    access = await api.refresh(token)
    calendar_id = conn["calendar_id"]
    if row["calendar_action"] == "delete":
        await api.delete_event(access, calendar_id, event_id)
        if await api.get_event(access, calendar_id, event_id) is not None:
            raise Unverified("the event is still there")
        return
    want = gcal.redacted_event(lead)
    if await api.get_event(access, calendar_id, event_id) is None:
        return                                                      # the owner already removed it: nothing of the call is left there
    await api.patch_event(access, calendar_id, event_id, want)
    now = await api.get_event(access, calendar_id, event_id)
    if now is not None and (now.get("summary") != want["summary"] or now.get("description") != want["description"]):
        raise Unverified("the event was not changed")


async def process_sheet(db: Database, settings, sheet_api, limit: int = BATCH) -> tuple[int, int]:
    """The Sheets step: the Pipeline's Google Sheet is built from the database, so the deleted call's line goes the next time it is written.
    This makes that happen now and CHECKS it: it reads every tab back and compares it with what the database says the sheet should hold; the
    step is done only if they are the same. A sheet that is not connected, revoked or gone fails the step (the copy in the owner's Drive cannot be
    reached) until the connection is made again and a retry is asked for."""
    done = failed = 0
    for row in await _claim(db, "sheet", limit):
        ok, why = True, ""
        try:
            await _sheet_one(db, settings, sheet_api, row)
        except Exception as exc:  # noqa: BLE001 - class name only
            ok, why = False, class_name(exc)
            log.warning("call cleanup %s: the sheet was not cleaned, will be tried again (%s)", str(row["id"])[:8], why)
        await _report(db, row, "sheet", ok, why)
        done += ok
        failed += not ok
    return done, failed


async def _sheet_one(db: Database, settings, sheet_api, row: dict) -> None:
    ws = row["workspace_id"]

    async def expected_and_row():
        async with db.workspace(ws, None) as q:
            sheet = await q.one("SELECT * FROM pipeline_sheets WHERE workspace_id = %(ws)s")
            if sheet is None or not sheet["spreadsheet_id"]:
                raise NotConnected("no sheet is connected")
            place = await q.one("SELECT timezone FROM workspaces WHERE id = %(ws)s")
            data = await pipeline_sheet.tables(q, sheet["full_numbers"], settings.dashboard_url, ZoneInfo(place["timezone"] or "Asia/Kolkata"))
        return sheet, data

    sheet, expected = await expected_and_row()
    token = pipeline_sheet.unseal(settings.secret, ws, sheet["refresh_token"])
    if token is None:
        raise NotConnected("the saved connection cannot be read")
    access = await sheet_api.refresh(token)
    got = await sheet_api.read(access, sheet["spreadsheet_id"], list(expected))
    if pipeline_sheet.same(expected, got):
        return                                                      # already written without it (the sheet's own sync got there first)
    await pipeline_sheet.sync_one(db, settings, sheet_api, ws, force=True)
    sheet, expected = await expected_and_row()
    got = await sheet_api.read(access, sheet["spreadsheet_id"], list(expected))
    if not pipeline_sheet.same(expected, got):
        raise Unverified("the sheet does not match the database after it was written")


async def external_forever(db: Database, store, fetched=None, settings=None, calendar_api=None, sheet_api=None, every_s: float = EVERY_S) -> None:
    """All of the dashboard's steps, every `every_s`; a database that is down costs one warning a round and nothing else. The Calendar and
    Sheets steps run only when their clients are given (the dashboard always gives them)."""
    while True:
        try:
            done = failed = 0
            for d, f in ([await process_storage(db, store, fetched)]
                         + ([await process_calendar(db, settings, calendar_api)] if calendar_api is not None and settings is not None else [])
                         + ([await process_sheet(db, settings, sheet_api)] if sheet_api is not None and settings is not None else [])):
                done += d
                failed += f
            if done or failed:
                log.info("call deletion: %d step(s) done outside the database, %d to try again", done, failed)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("call deletion: could not look for work (%s)", class_name(exc))
        await asyncio.sleep(every_s)


# ------------------------------------------------------------------------------------------------------------------ what a person is told

DELETED_OK, PENDING, FAILED_COPY, NOT_APPLICABLE, CANNOT_RECALL = "deleted", "pending", "failed", "not_applicable", "cannot_recall"


@dataclass(frozen=True)
class CopyReport:
    key: str
    label: str
    state: str          # deleted, pending, failed, not_applicable, cannot_recall
    detail: str = ""


def _step_state(*steps: str | None) -> str:
    """One state from some steps: failed if any failed; deleted if all are done (or were not needed); else pending."""
    if any(x == "failed" for x in steps):
        return FAILED_COPY
    if all(x in ("done", "not_required") for x in steps):
        return DELETED_OK
    return PENDING


def external_report(d: Deletion) -> list[CopyReport]:
    """Where the call's information was, and what became of each copy: deleted, still being cleaned, failed, or not recallable. Built only from the
    deletion's own steps, so it never says more than has been checked. The last two entries are always there: no deletion can recall them."""
    if d.state is None:
        return []
    recording = _step_state(d.storage, d.agent)
    calendar = NOT_APPLICABLE if d.calendar == "not_required" else _step_state(d.calendar)
    sheet = NOT_APPLICABLE if d.sheet == "not_required" else _step_state(d.sheet)
    return [
        CopyReport("callvilo", "Callvilo: Leads, Conversations, Pipeline and the call's page", DELETED_OK,
                   "The call, its transcript, summary, notes and recording link are deleted. Other calls and the lead itself remain."),
        CopyReport("recordings", "Recording storage and the phone agent's own copy", recording,
                   {DELETED_OK: "The recording was removed from cloud storage and from the phone agent's machine, and checked.",
                    PENDING: "Being removed. This is not finished yet.",
                    FAILED_COPY: "Removing it did not work after several tries. A retry is needed."}[recording]),
        CopyReport("calendar", "Google Calendar event", calendar,
                   {DELETED_OK: "The event made from this call was cleaned in your Google Calendar, and checked.",
                    PENDING: "Being cleaned. This is not finished yet.",
                    FAILED_COPY: "It could not be cleaned (for example Google Calendar is not connected any more). Reconnect it, then retry.",
                    NOT_APPLICABLE: "No calendar event was made from this call."}[calendar]),
        CopyReport("sheet", "Pipeline Google Sheet", sheet,
                   {DELETED_OK: "The sheet was rewritten without the call and read back to check.",
                    PENDING: "Being rewritten. This is not finished yet.",
                    FAILED_COPY: "It could not be rewritten (for example the sheet is not connected any more). Reconnect it, then retry.",
                    NOT_APPLICABLE: "This call was not in a Pipeline sheet."}[sheet]),
        CopyReport("whatsapp", "WhatsApp messages already sent", CANNOT_RECALL,
                   "Messages already delivered on WhatsApp (to you, your team or the caller) cannot be recalled or deleted from here."),
        CopyReport("logs", "Technical server logs", CANNOT_RECALL,
                   "The server's technical logs can mention a call's number and words until they rotate out on their own. They cannot be edited call by call."),
    ]
