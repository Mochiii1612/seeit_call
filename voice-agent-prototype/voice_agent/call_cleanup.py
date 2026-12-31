"""The phone agent's part of deleting a call (Phase 2 of the call deletion project, migrations/0086_call_deletion.sql).

The dashboard deletes a call's database records in one transaction (delete_call()). What lives on this machine it cannot reach: the
recording's files (recordings/ is the agent's, and read-only to the dashboard's service), this process's own call history (data/calls.db and
the live view in memory) and, because the recording uploader is this process's, the last word on the copy in Supabase Storage. The
transaction leaves a row in the cleanup outbox (call_cleanups); this worker claims the agent's step of it, does it, and reports:

    claim  ->  remove the recording's files (the timeline first: a recording without one is never uploaded), under the uploader's lock
           ->  remove the call from the agent's history and live view
           ->  delete the Supabase copy and check it is gone (the uploader cannot put it back: its files are gone and it holds the same lock)
           ->  report ok, or the class name of what went wrong (tried again after 30 s, 60 s, 2 min ...; after six tries it says "failed")

It only ever works on what a claim gave it: the recording name comes from the deleted call's own row, is checked again here (one provider
folder, one plain file name, under the recordings root), and nothing else is touched. Every step is safe to repeat, so a claim that ran out
(this process died halfway) is simply done again. Off unless CALL_DELETION=1 (agent-db.env or the environment): until then the outbox rows
wait, and the deletion is reported as not complete.
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from pathlib import Path

from voice_agent import agent_db, recording_store

log = logging.getLogger(__name__)

EVERY_S = 30.0
BATCH = 10
STEM = re.compile(r"(exotel|vobiz)/[A-Za-z0-9._-]{1,160}")
# The timeline first: waiting() (the uploader's list) wants all of a recording's parts, so without it nothing is copied.
SUFFIXES = ("_timeline.json", "_in.wav", "_out.wav", recording_store.MARK)


class CleanupError(RuntimeError):
    """Something a step could not do; its class name is what is reported, never its text."""


def call_deletion_on(environ: dict[str, str] | None = None) -> bool:
    e = os.environ if environ is None else environ
    return (e.get("CALL_DELETION") or "").strip().lower() in ("1", "on", "yes", "true")


def files_of(root: Path, stem: str) -> list[Path] | None:
    """A recording's files, if `stem` is a recording's name under `root` (one provider folder, one plain name, inside the root)."""
    if not STEM.fullmatch(stem or "") or ".." in stem:
        return None
    base = (root / stem).resolve()
    if not base.is_relative_to(root.resolve()):
        return None
    return [base.with_name(base.name + suffix) for suffix in SUFFIXES]


def remove_local(root: Path, stem: str) -> int:
    """Deletes a recording's files from this machine; returns how many were there. Raises CleanupError if the name is not a recording's or
    a file is still there afterwards."""
    paths = files_of(root, stem)
    if paths is None:
        raise CleanupError("not a recording's name")
    gone = 0
    for path in paths:
        try:
            path.unlink()
            gone += 1
        except FileNotFoundError:
            pass
    left = [p.name for p in paths if p.exists()]
    if left:
        raise CleanupError(f"{len(left)} file(s) still there")
    return gone


class Cleaner:
    def __init__(self, url: str, root: Path, *, store: "recording_store.RecordingStore | None" = None, ops_store=None, bus=None,
                 batch: int = BATCH) -> None:
        self.url, self.root, self.store, self.ops_store, self.bus, self.batch = url, root, store, ops_store, bus, batch

    def clean_one(self, stem: str, provider_call_id: str) -> None:
        """Blocking (disk, SQLite, the network): in a worker thread. Raises if anything could not be done or checked."""
        if stem:
            with recording_store.UPLOAD_LOCK:  # not while a copy of it is being made, and none can begin until its files are gone
                remove_local(self.root, stem)
        if provider_call_id:
            if self.bus is not None:
                self.bus.forget(provider_call_id)
            if self.ops_store is not None:
                self.ops_store.delete_call(provider_call_id)
        if stem and self.store is not None:
            self.store.delete(stem)
            left = self.store.present(stem)
            if left:
                raise CleanupError(f"{len(left)} file(s) still in storage")

    async def run_once(self) -> tuple[int, int]:
        """Claims what is due and does it; (done, failed). One that fails does not stop the others."""
        conn = await agent_db.connect(self.url)
        try:
            rows = await (await conn.execute("SELECT * FROM call_cleanup_claim('agent', %s)", (self.batch,))).fetchall()
            await conn.commit()
            done = failed = 0
            for row in rows:
                try:
                    await asyncio.to_thread(self.clean_one, row["recording_stem"] or "", row["provider_call_id"] or "")
                    ok, why = True, ""
                except Exception as exc:  # noqa: BLE001 - reported by class name; the next try does it again
                    ok, why = False, type(exc).__name__
                    log.warning("call cleanup %s: not done, will be tried again (%s)", str(row["id"])[:8], why)
                await conn.execute("SELECT call_cleanup_report(%s, 'agent', %s, %s)", (row["id"], ok, why))
                await conn.commit()
                done += ok
                failed += not ok
            return done, failed
        finally:
            await conn.close()


async def cleanup_forever(cleaner: Cleaner, every_s: float = EVERY_S) -> None:
    """Looks for work every `every_s`; a database that is down costs one warning a round and nothing else."""
    while True:
        try:
            done, failed = await cleaner.run_once()
            if done or failed:
                log.info("call cleanup: %d done, %d to try again", done, failed)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("call cleanup: could not look for work (%s)", type(exc).__name__)
        await asyncio.sleep(every_s)
