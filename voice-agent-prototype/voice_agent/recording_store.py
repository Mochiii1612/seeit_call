"""Call recordings in Supabase Storage, in a private bucket, for 90 days. Off unless it is set up:

    SUPABASE_URL          https://<project>.supabase.co
    SUPABASE_STORAGE_KEY  a secret key of the project (sb_secret_..., or the older service_role key)
    RECORDINGS_BUCKET     the bucket; call-recordings when empty

`python -m dashboard.supabase recordings` asks for the key, makes the bucket and writes these to
.env.supabase. Without them recordings are files on the agent's machine only, as before.

The agent writes each call's files to disk first, as always (exotel_app.write_recordings); Uploader
then copies them here in the background. A copy that fails (no internet, Supabase down) is tried again
every RETRY_S and at the next start, because what has been copied is marked on disk
(<recording>_stored.json), not remembered. Nothing here can hold up a call.

The dashboard reads the local files if it has them and otherwise these (Fetched), always after it
has read the call itself under row-level security, so a business hears only its own calls. The
bucket is never public and no link to it is ever given out.

Files go under the day of the call, 2026-12-20/vobiz/<recording>_in.wav, so what is past its 90
days is found by its name alone: by then the call's row in Postgres is gone too (prune_call_data()).
Supabase has no expiry of its own for stored files, so the agent and the dashboard each run prune()
when they start and once a day.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import tempfile
import threading
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx

from voice_agent import task_observe

log = logging.getLogger(__name__)
KEEP_DAYS = 90
BUCKET = "call-recordings"
STEM = re.compile(r"(?:exotel|vobiz)/(\d{8})-\d{6}_[A-Za-z0-9._-]{1,140}")
DAY = re.compile(r"\d{4}-\d{2}-\d{2}")
PARTS = (("_in.wav", "audio/wav"), ("_out.wav", "audio/wav"), ("_timeline.json", "application/json"))
MARK = "_stored.json"  # beside a recording that has been copied; pruned from disk with it
TIMEOUT = httpx.Timeout(60, connect=10)
RETRY_S = 600.0
PRUNE_EVERY_S = 24 * 3600.0
PAGE = 1000  # files listed, and deleted, at a time
CACHED_CALLS = 8  # recordings the dashboard keeps at hand, so seeking does not fetch them again
# Held by the uploader while it copies one recording and by call deletion (voice_agent/call_cleanup.py) while it removes one's files, so a
# recording is never being copied at the moment it is deleted and an upload cannot put back what was just removed.
UPLOAD_LOCK = threading.Lock()


class StoreError(RuntimeError):
    """What Supabase answered; never holds the key."""


def day_of(stem: str) -> date | None:
    """The day a recording was made, from its name; None if it is not a recording's name."""
    found = STEM.fullmatch(stem or "")
    if not found or ".." in stem:
        return None
    try:
        return datetime.strptime(found[1], "%Y%m%d").date()
    except ValueError:
        return None


@dataclass(frozen=True)
class RecordingStore:
    url: str
    key: str = field(repr=False)
    bucket: str = BUCKET
    transport: httpx.BaseTransport | None = field(default=None, repr=False)  # tests: a fake Supabase

    def client(self) -> httpx.Client:
        return httpx.Client(base_url=f"{self.url}/storage/v1", timeout=TIMEOUT, transport=self.transport,
                            headers={"apikey": self.key, "Authorization": f"Bearer {self.key}"})

    def _ask(self, client: httpx.Client, method: str, path: str, **kw) -> httpx.Response:
        try:
            answer = client.request(method, path, **kw)
        except httpx.HTTPError as exc:
            raise StoreError(f"could not reach Supabase Storage ({type(exc).__name__})") from None
        if answer.is_success:
            return answer
        raise StoreError(f"Supabase Storage answered {_status(answer)}: {_message(answer)}")

    # ---------------------------------------------------------------- one recording

    def upload(self, root: Path, stem: str) -> None:
        """Copies a call's files; the timeline last, so a recording with one is whole. Safe to repeat."""
        day = day_of(stem)
        if day is None:
            raise StoreError("not a recording's name")
        with self.client() as client:
            for suffix, kind in PARTS:
                self._ask(client, "POST", f"/object/{self.bucket}/{day}/{stem}{suffix}",
                          content=(root / f"{stem}{suffix}").read_bytes(),
                          headers={"content-type": kind, "x-upsert": "true"})

    def delete(self, stem: str) -> None:
        """Deletes a call's files from the bucket (call deletion); a file that is not there is not an error. Safe to repeat."""
        day = day_of(stem)
        if day is None:
            raise StoreError("not a recording's name")
        with self.client() as client:
            self._ask(client, "DELETE", f"/object/{self.bucket}", json={"prefixes": [f"{day}/{stem}{suffix}" for suffix, _ in PARTS]})

    def present(self, stem: str) -> list[str]:
        """The names of a call's files that are in the bucket now (call deletion checks that this is empty afterwards)."""
        day = day_of(stem)
        if day is None:
            raise StoreError("not a recording's name")
        provider, _, name = stem.partition("/")
        with self.client() as client:
            listed = self._ask(client, "POST", f"/object/list/{self.bucket}",
                               json={"prefix": f"{day}/{provider}", "limit": PAGE, "offset": 0, "search": name}).json()
        wanted = {f"{name}{suffix}" for suffix, _ in PARTS}
        return sorted(x["name"] for x in listed if x.get("name") in wanted)

    def download(self, stem: str, root: Path) -> bool:
        """Puts a call's files under `root`; False if Supabase does not have them."""
        day = day_of(stem)
        if day is None:
            return False
        got: list[tuple[Path, bytes]] = []
        with self.client() as client:
            for suffix, _ in reversed(PARTS):  # the timeline first: without it there is nothing to play
                try:
                    answer = client.get(f"/object/authenticated/{self.bucket}/{day}/{stem}{suffix}")
                except httpx.HTTPError as exc:
                    raise StoreError(f"could not reach Supabase Storage ({type(exc).__name__})") from None
                if not answer.is_success:
                    if _status(answer) == 404:
                        return False
                    raise StoreError(f"Supabase Storage answered {_status(answer)}: {_message(answer)}")
                got.append((root / f"{stem}{suffix}", answer.content))
        for path, data in got:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
        return True

    # ---------------------------------------------------------------- 90 days

    def _list(self, client: httpx.Client, folder: str) -> list[dict]:
        return self._ask(client, "POST", f"/object/list/{self.bucket}",
                         json={"prefix": folder, "limit": PAGE, "offset": 0,
                               "sortBy": {"column": "name", "order": "asc"}}).json()

    def _files(self, client: httpx.Client, folder: str) -> Iterator[list[str]]:
        """The files under `folder`, a page at a time; each page is expected to be deleted before
        the next is asked for, and the same page twice means it was not."""
        before: list[str] = []
        while True:
            here = self._list(client, folder)
            for sub in (x["name"] for x in here if x.get("id") is None):  # a folder has no id
                yield from self._files(client, f"{folder}/{sub}")
            names = [f"{folder}/{x['name']}" for x in here if x.get("id") is not None]
            if not names:
                return
            if names == before:
                raise StoreError(f"files in {folder} are still there after they were deleted")
            yield names
            before = names

    def prune(self, days: int = KEEP_DAYS, today: date | None = None) -> int:
        """Deletes every file of the days more than `days` ago. Returns how many went."""
        if days < 30:
            raise ValueError("days must be at least 30")  # as prune_call_data() in Postgres
        cutoff = ((today or date.today()) - timedelta(days=days)).isoformat()
        gone = 0
        with self.client() as client:
            for folder in self._list(client, ""):
                day = folder["name"]
                if folder.get("id") is not None or not DAY.fullmatch(day) or day >= cutoff:
                    continue
                for names in self._files(client, day):
                    self._ask(client, "DELETE", f"/object/{self.bucket}", json={"prefixes": names})
                    gone += len(names)
        return gone

    # ---------------------------------------------------------------- the bucket

    def is_private(self) -> bool:
        with self.client() as client:
            return self._ask(client, "GET", f"/bucket/{self.bucket}").json().get("public") is False

    def make_bucket(self) -> bool:
        """Makes the bucket, private; True if it was not there. Refuses one that is public."""
        with self.client() as client:
            if any(b.get("id") == self.bucket for b in self._ask(client, "GET", "/bucket").json()):
                made = False
            else:
                self._ask(client, "POST", "/bucket", json={
                    "id": self.bucket, "name": self.bucket, "public": False,
                    "allowed_mime_types": [kind for _, kind in PARTS[1:]]})
                made = True
        if not self.is_private():
            raise StoreError(f"the bucket {self.bucket} is public: anyone with a link could hear the calls. Make it "
                             "private in Supabase (Storage), then run this again")
        return made


def _status(answer: httpx.Response) -> int:
    """Supabase Storage says "not found" as HTTP 400 with the real status in the body."""
    try:
        return int(answer.json()["statusCode"])
    except (ValueError, KeyError, TypeError):
        return answer.status_code


def _message(answer: httpx.Response) -> str:
    try:
        return str(answer.json().get("message", ""))[:200]
    except (ValueError, AttributeError):
        return ""


def load_store(environ: dict[str, str] | None = None) -> RecordingStore | None:
    """The store, or None when it is not set up. A half-made setting is reported and treated as
    off: it must never stop the agent answering."""
    e = os.environ if environ is None else environ
    url, key = ((e.get(n) or "").strip() for n in ("SUPABASE_URL", "SUPABASE_STORAGE_KEY"))
    bucket = (e.get("RECORDINGS_BUCKET") or "").strip() or BUCKET
    if not url and not key:
        return None
    if not (key and re.fullmatch(r"https://[a-z0-9.-]+", url) and re.fullmatch(r"[a-z0-9][a-z0-9-]{1,62}", bucket)):
        log.error("recordings: SUPABASE_URL, SUPABASE_STORAGE_KEY or RECORDINGS_BUCKET is missing or wrong: "
                  "they stay on this machine only")
        return None
    return RecordingStore(url, key, bucket)


# ------------------------------------------------------------------ the agent's side


def waiting(root: Path, today: date | None = None) -> list[str]:
    """The recordings on disk that have not been copied yet and are still within their 90 days."""
    oldest = (today or date.today()) - timedelta(days=KEEP_DAYS)
    stems = []
    for timeline in sorted(root.glob("*/*_timeline.json")):  # written last: the WAVs are whole
        stem = f"{timeline.parent.name}/{timeline.name.removesuffix('_timeline.json')}"
        day = day_of(stem)
        if (day is not None and day >= oldest and not (root / f"{stem}{MARK}").exists()
                and all((root / f"{stem}{suffix}").exists() for suffix, _ in PARTS)):
            stems.append(stem)
    return stems


def copy_waiting(store: RecordingStore, root: Path) -> tuple[int, int]:
    """Copies what is waiting; (copied, failed). One that fails does not stop the others."""
    done = failed = 0
    for stem in waiting(root):
        try:
            with UPLOAD_LOCK:  # call deletion waits for this one, and what it removed is not here to copy
                if not all((root / f"{stem}{suffix}").exists() for suffix, _ in PARTS):
                    continue
                store.upload(root, stem)
                (root / f"{stem}{MARK}").write_text("{}")
            done += 1
            log.info("recording %s: copied to Supabase", stem)
        except (StoreError, OSError) as exc:
            failed += 1
            log.warning("recording %s: not copied, will be tried again: %s", stem, str(exc)[:200])
    return done, failed


class Uploader:
    """run() as a task; wake() when a call has ended. Never waits on anything of a call's."""

    def __init__(self, store: RecordingStore, root: Path, retry_s: float = RETRY_S) -> None:
        self.store, self.root, self.retry_s = store, root, retry_s
        self._ended = asyncio.Event()

    def wake(self) -> None:
        self._ended.set()

    async def run(self) -> None:
        while True:
            self._ended.clear()
            async with task_observe.watch("worker.agent_retention", "upload") as w:  # TASK_OBSERVE: notes the round, changes nothing
                try:
                    await asyncio.to_thread(copy_waiting, self.store, self.root)
                except Exception as exc:  # noqa: BLE001 - the next round tries again
                    w.failed(exc)
                    log.warning("recordings: copying failed: %s: %s", type(exc).__name__, str(exc)[:200])
            try:
                await asyncio.wait_for(self._ended.wait(), self.retry_s)
            except TimeoutError:
                pass


async def prune_forever(store: RecordingStore, every_s: float = PRUNE_EVERY_S, retry_s: float = RETRY_S,
                        worker: tuple[str, str] | None = None) -> None:
    """Deletes what is past its 90 days now, then once every `every_s`; after a failure, sooner. `worker`: the
    (worker id, step) its passes are noted under when TASK_OBSERVE is on (voice_agent/task_observe.py); it changes nothing."""
    while True:
        wait = every_s
        async with (task_observe.watch(*worker) if worker else nullcontext()) as w:
            try:
                gone = await asyncio.to_thread(store.prune)
                log.info("retention: deleted %d recording file(s) older than %d days from Supabase", gone, KEEP_DAYS)
            except Exception as exc:  # noqa: BLE001
                wait = retry_s
                if w is not None:
                    w.failed(exc)
                log.warning("retention: Supabase recordings prune failed: %s: %s", type(exc).__name__, str(exc)[:200])
        await asyncio.sleep(wait)


# ------------------------------------------------------------------ the dashboard's side


class Fetched:
    """Where a call's files are, for dashboard/recording.py: the machine's own folder if they are
    there, else a private temporary folder they are fetched into (the last CACHED_CALLS of them,
    gone when the dashboard stops)."""

    def __init__(self, local: Path, store: RecordingStore | None) -> None:
        self.local, self.store = local, store
        self._folder: tempfile.TemporaryDirectory | None = None
        self._kept: OrderedDict[str, None] = OrderedDict()
        self._lock = threading.Lock()  # the page and its player ask together: fetched once

    def root_for(self, stem: str) -> Path:
        """Blocking (the network): in a worker thread. `local` when there is nothing to fetch."""
        if self.store is None or day_of(stem) is None or (self.local / f"{stem}_timeline.json").exists():
            return self.local
        with self._lock:
            if self._folder is None:
                self._folder = tempfile.TemporaryDirectory(prefix="callvilo-rec-")  # this user's only (0700)
            root = Path(self._folder.name)
            if stem in self._kept:
                self._kept.move_to_end(stem)
                return root
            try:
                if not self.store.download(stem, root):
                    return self.local
            except (StoreError, OSError) as exc:
                log.warning("recording %s: could not be fetched from Supabase: %s", stem, str(exc)[:200])
                return self.local
            self._kept[stem] = None
            while len(self._kept) > CACHED_CALLS:
                old, _ = self._kept.popitem(last=False)
                for suffix, _ in PARTS:
                    (root / f"{old}{suffix}").unlink(missing_ok=True)
            return root

    def forget(self, stem: str) -> bool:
        """Drops a call's cached copy (call deletion), so a deleted recording is not played from here. True if there was one."""
        with self._lock:
            had = stem in self._kept
            self._kept.pop(stem, None)
            if self._folder is not None and day_of(stem) is not None:
                root = Path(self._folder.name)
                for suffix, _ in PARTS:
                    (root / f"{stem}{suffix}").unlink(missing_ok=True)
            return had

    def close(self) -> None:
        with self._lock:
            if self._folder is not None:
                self._folder.cleanup()
                self._folder = None
                self._kept.clear()
