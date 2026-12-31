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

What is not deleted, and why (documented in docs/CALL_DELETION.md): the lead itself, what a person set on it, the booking, the Pipeline's
person and tasks, the money records, the do-not-call list and consent evidence. Copies outside our control (WhatsApp messages already sent)
cannot be recalled and are never reported as deleted.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass

from dashboard import activity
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
    return Deletion(outcome, state_of(row["state"]), row["storage_state"], row["agent_state"], row["calendar_state"],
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
    return Deletion(ALREADY, state_of(row["state"]), row["storage_state"], row["agent_state"], row["calendar_state"], row["last_error"])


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


async def storage_forever(db: Database, store, fetched=None, every_s: float = EVERY_S) -> None:
    """process_storage every `every_s`; a database that is down costs one warning a round and nothing else."""
    while True:
        try:
            done, failed = await process_storage(db, store, fetched)
            if done or failed:
                log.info("call deletion: %d recording(s) removed from storage, %d to try again", done, failed)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("call deletion: could not look for work (%s)", class_name(exc))
        await asyncio.sleep(every_s)
