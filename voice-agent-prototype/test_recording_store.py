"""Call recordings in Supabase Storage (voice_agent/recording_store.py), against a fake Supabase that
answers as the real one does: a missing file is HTTP 400 with "404" in its body, a folder in a list has
no id, a list is at most a page, and nothing is readable without the key. Then the real dashboard
plays one it has no local file for, to its own business only. No network and no Supabase account. The
last part makes its own Postgres with initdb (as test_supabase.py); without it that part is skipped.

    python test_recording_store.py
"""

import asyncio
import contextlib
import io
import json
import logging
import sys
import tempfile
import time
import uuid
import warnings
import wave
from datetime import date, datetime, timedelta
from pathlib import Path

import httpx
import numpy as np
import psycopg

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

import test_supabase as like  # noqa: E402
from dashboard import auth, recording, supabase  # noqa: E402
from dashboard.config import load_dashboard_settings  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from voice_agent import recording_store as rs  # noqa: E402

KEY = "sb_secret_" + "k" * 24
failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


class FakeSupabase:
    def __init__(self) -> None:
        self.files: dict[str, bytes] = {}
        self.buckets: dict[str, bool] = {}  # name -> public
        self.down = self.deaf_to_delete = False
        self.asked: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("no internet")
        path = request.url.path.removeprefix("/storage/v1")
        self.asked.append(f"{request.method} {path}")

        def no(code: int, text: str) -> httpx.Response:
            return httpx.Response(400, json={"statusCode": str(code), "error": text, "message": text})
        if path.startswith("/object/public/"):
            bucket, _, name = path.removeprefix("/object/public/").partition("/")
            return (httpx.Response(200, content=self.files[name]) if self.buckets.get(bucket) and name in self.files
                    else no(404, "Bucket not found"))
        if request.headers.get("authorization") != f"Bearer {KEY}" or request.headers.get("apikey") != KEY:
            return no(403, "Invalid key")
        if path == "/bucket" and request.method == "GET":
            return httpx.Response(200, json=[{"id": b, "public": p} for b, p in self.buckets.items()])
        if path == "/bucket":
            body = json.loads(request.content)
            self.buckets[body["id"]] = body["public"]
            return httpx.Response(200, json={"name": body["id"]})
        if path.startswith("/bucket/"):
            b = path.removeprefix("/bucket/")
            return httpx.Response(200, json={"id": b, "public": self.buckets[b]}) if b in self.buckets else no(404, "Bucket not found")
        if path.startswith("/object/list/"):
            body = json.loads(request.content)
            prefix = body["prefix"].rstrip("/") + "/" if body["prefix"] else ""
            inside = [n.removeprefix(prefix) for n in self.files if n.startswith(prefix)]
            rows = {n.split("/")[0]: None if "/" in n else str(uuid.uuid4()) for n in inside}
            return httpx.Response(200, json=[{"name": n, "id": i} for n, i in sorted(rows.items())][:body["limit"]])
        if request.method == "DELETE":
            for name in [] if self.deaf_to_delete else json.loads(request.content)["prefixes"]:
                self.files.pop(name, None)
            return httpx.Response(200, json=[])
        if request.method == "POST":
            self.files[path.removeprefix(f"/object/{rs.BUCKET}/")] = request.content
            return httpx.Response(200, json={"Key": path})
        name = path.removeprefix(f"/object/authenticated/{rs.BUCKET}/")
        return httpx.Response(200, content=self.files[name]) if name in self.files else no(404, "Object not found")


def store_on(fake: FakeSupabase, key: str = KEY) -> rs.RecordingStore:
    return rs.RecordingStore("https://abcd.supabase.co", key, transport=httpx.MockTransport(fake))


def call_on_disk(root: Path, day: date, name: str = "CALL-A") -> str:
    """A 2 s call as the agent writes it: the caller throughout, one reply at 0.5 s."""
    stem = f"vobiz/{day:%Y%m%d}-101500_{name}"
    (root / "vobiz").mkdir(parents=True, exist_ok=True)
    for suffix, level, n in (("_in.wav", 1000, 16000), ("_out.wav", 3000, 4000)):
        with wave.open(str(root / f"{stem}{suffix}"), "wb") as w:
            w.setnchannels(1), w.setsampwidth(2), w.setframerate(8000)
            w.writeframes(np.full(n, level, "<i2").tobytes())
    (root / f"{stem}_timeline.json").write_text(json.dumps({"rate": 8000, "in_starts_at": 0.0, "out": [[0, 0.5]]}))
    return stem


def settings_() -> None:
    print("switched on only when it is set up")
    check("nothing set: off", rs.load_store({}) is None)
    on = rs.load_store({"SUPABASE_URL": "https://abcd.supabase.co", "SUPABASE_STORAGE_KEY": KEY})
    check("set: on, in the private bucket", on is not None and on.bucket == rs.BUCKET)
    check("the key is not in what is printed of it", KEY not in repr(on))
    check("half set: off, not a crash", rs.load_store({"SUPABASE_URL": "https://abcd.supabase.co"}) is None
          and rs.load_store({"SUPABASE_STORAGE_KEY": KEY}) is None
          and rs.load_store({"SUPABASE_URL": "http://abcd.supabase.co", "SUPABASE_STORAGE_KEY": KEY}) is None)
    check("a name that is not a recording's has no day", [rs.day_of(s) for s in (
        "", "vobiz/x", "vobiz/20261399-101500_A", "../20261208-101500_A", "vobiz/20261208-101500_..A")] == [None] * 5)


def copying(root: Path) -> None:
    print("\nafter a call")
    fake, today = FakeSupabase(), date.today()
    store = store_on(fake)
    stem = call_on_disk(root, today)
    fake.down = True
    check("no internet: nothing is lost, and it waits", rs.copy_waiting(store, root) == (0, 1) and rs.waiting(root) == [stem])
    fake.down = False
    check("the next try copies it", rs.copy_waiting(store, root) == (1, 0))
    check("all three files, under the day of the call",
          sorted(fake.files) == sorted(f"{today}/{stem}{s}" for s, _ in rs.PARTS), sorted(fake.files))
    check("  as they are on disk", all(fake.files[f"{today}/{stem}{s}"] == (root / f"{stem}{s}").read_bytes() for s, _ in rs.PARTS))
    check("the timeline last, so one that is there is whole", fake.asked[-1].endswith("_timeline.json"))
    check("not copied twice, after a restart either", rs.copy_waiting(store, root) == (0, 0))
    half = call_on_disk(root, today, "HALF")
    (root / f"{half}_out.wav").unlink()
    old = call_on_disk(root, today - timedelta(days=120), "OLD")
    check("half-written, or past its 90 days: left alone", rs.waiting(root) == [], old)
    wrong = call_on_disk(root, today, "WRONG-KEY")
    check("a refused key: kept for later", rs.copy_waiting(store_on(fake, "sb_secret_wrong"), root) == (0, 1)
          and rs.waiting(root) == [wrong])

    async def agent() -> tuple[float, bool]:
        uploader = rs.Uploader(store, root, retry_s=60)
        task = asyncio.create_task(uploader.run())
        await asyncio.sleep(0.2)
        ended = call_on_disk(root, today, "JUST-ENDED")
        began = time.monotonic()
        uploader.wake()
        waited = time.monotonic() - began
        for _ in range(50):
            await asyncio.sleep(0.05)
            if (root / f"{ended}{rs.MARK}").exists():
                break
        task.cancel()
        return waited, f"{today}/{ended}_in.wav" in fake.files
    waited, there = asyncio.run(agent())
    check("the agent's task copies a call as it ends, and the call does not wait", there and waited < 0.01, waited)


def ninety_days() -> None:
    print("\nafter 90 days")
    fake, today = FakeSupabase(), date(2026, 12, 20)
    store = store_on(fake)

    def put(age: int, name: str = "A", provider: str = "vobiz") -> str:
        day = today - timedelta(days=age)
        key = f"{day}/{provider}/{day:%Y%m%d}-101500_{name}_in.wav"
        fake.files[key] = b"x"
        return key
    kept = [put(0), put(89), put(90)]
    put(91), put(91, "B", "exotel"), put(400)
    fake.files["notes/vobiz/keep.txt"] = fake.files["loose.txt"] = b"somebody else's"
    check("older ones are deleted, whoever's line they came by", store.prune(today=today) == 3)
    check("  those up to 90 days stay, and so does anything that is not ours",
          sorted(fake.files) == sorted([*kept, "notes/vobiz/keep.txt", "loose.txt"]), sorted(fake.files))
    check("again: nothing more", store.prune(today=today) == 0)
    for n in range(2500):
        put(200, f"N{n}")
    check("more than a page of them", store.prune(today=today) == 2500)
    put(200)
    fake.deaf_to_delete = True
    try:
        store.prune(today=today)
        stuck = ""
    except rs.StoreError as exc:
        stuck = str(exc)
    check("files that will not go are reported, not tried for ever", "still there" in stuck, stuck)
    try:
        store.prune(1)
        refused = False
    except ValueError:
        refused = True
    check("a slip that would delete fresh calls is refused", refused)
    fake.deaf_to_delete = False

    async def daily() -> bool:
        task = asyncio.create_task(rs.prune_forever(store, every_s=0.05))
        await asyncio.sleep(0.3)
        first = not any("-200" in n or n.startswith(str(today - timedelta(days=200))) for n in fake.files)
        put(300)
        await asyncio.sleep(0.3)
        task.cancel()
        return first and not any(n.startswith(str(today - timedelta(days=300))) for n in fake.files)
    check("at the start, then by itself again and again", asyncio.run(daily()))


def setting_up(tmp: Path) -> None:
    print("\npython -m dashboard.supabase recordings")
    env_file = tmp / ".env.supabase"
    target = supabase.Target("aws-0-ap-south-1.pooler.supabase.com", 5432, "postgres", ".abcd")
    supabase.write_env(env_file, target, {supabase.DASHBOARD: "p1", supabase.AGENT: "p2"}, {})
    before = env_file.read_text()
    fake = FakeSupabase()
    go = lambda key=KEY: supabase.keep_recordings(key, env_file=env_file, transport=httpx.MockTransport(fake),  # noqa: E731
                                                  log=lambda *_: None)
    check("the publishable key is refused", "not a secret key" in like.refused(lambda: go("sb_publishable_abcdefghijkl"))
          and env_file.read_text() == before and not fake.asked)
    fake.buckets[rs.BUCKET] = True
    try:
        go()
        public = ""
    except rs.StoreError as exc:
        public = str(exc)
    check("a public bucket is refused", "is public" in public and env_file.read_text() == before, public)
    fake.buckets.clear()
    fake.deaf_to_delete = True
    with contextlib.suppress(rs.StoreError, supabase.SetupError):
        go()
    check("deleting does not work there: not switched on", env_file.read_text() == before)
    fake.files.clear()
    fake.deaf_to_delete = False
    go()
    env = supabase.read_env(env_file)
    check("it works: a private bucket, the key saved, the test file gone",
          fake.buckets == {rs.BUCKET: False} and env["SUPABASE_STORAGE_KEY"] == KEY and not fake.files, fake.files)
    check("  for the project the database is in", env["SUPABASE_URL"] == "https://abcd.supabase.co")
    check("  and the rest of the file as it was, for this user only",
          env_file.read_text().startswith(before) and env_file.stat().st_mode & 0o777 == 0o600)
    once = env_file.read_text()
    go()
    check("run again: the same", env_file.read_text() == once)
    supabase.write_env(env_file, target, {supabase.DASHBOARD: "n1", supabase.AGENT: "n2"}, supabase.read_env(env_file))
    check("setup --new-passwords keeps the key", supabase.read_env(env_file)["SUPABASE_STORAGE_KEY"] == KEY)


def playing(bin_dir: Path, tmp: Path) -> None:
    print("\nthe dashboard, on a machine without the files")
    fake, agent_disk, here = FakeSupabase(), tmp / "agent", tmp / "dashboard"
    here.mkdir()
    store = store_on(fake)
    stem = call_on_disk(agent_disk, date.today())
    rs.copy_waiting(store, agent_disk)
    with like.like_supabase(bin_dir) as (admin, target, root):
        supabase.setup(target, like.PASSWORD, env_file=root / ".env", log=lambda *_: None)
        sender = FakeSender()
        settings = load_dashboard_settings({**supabase.read_env(root / ".env"), "CALLVILO_ENV": "development",
                                            "OTP_SENDER": "dev", "RECORDINGS_DIR": str(here)})
        object.__setattr__(settings, "recording_store", store)

        def sign_in(client: TestClient, phone: str) -> None:
            client.get("/login")
            form, origin = {"csrf": client.cookies.get("cv_csrf")}, {"origin": "http://testserver"}
            client.post("/login/send", data={**form, "phone": phone}, headers=origin)
            code = sender.last_code(auth.normalize_phone(phone))
            client.post("/login/verify", data={**form, **{f"d{i + 1}": d for i, d in enumerate(code)}}, headers=origin)
        with TestClient(create_app(settings, sender=sender), base_url="http://testserver") as owner:
            sign_in(owner, "9800000001")
            with psycopg.connect(admin, autocommit=True) as conn:
                ws = conn.execute("SELECT workspace_id FROM memberships").fetchone()[0]
                ids = [conn.execute(
                    "INSERT INTO calls (workspace_id, provider, provider_call_id, direction, from_number, to_number,"
                    " started_at, ended_at, duration_s, recording_path) VALUES (%s, 'vobiz', %s, 'inbound', '+919800000009',"
                    " '+918000000000', now(), now(), 2, %s) RETURNING id", (ws, name, path)).fetchone()[0]
                       for name, path in (("A", stem), ("B", stem.replace("CALL-A", "NEVER-COPIED")))]
            fake.asked.clear()
            page = owner.get(f"/conversations/{ids[0]}")
            check("the call's page has its player", page.status_code == 200 and "recording.wav" in page.text
                  and "No recording for this call." not in page.text, page.status_code)
            wav = owner.get(f"/conversations/{ids[0]}/recording.wav")
            check("the recording plays: both sides, exactly as from the agent's own disk",
                  wav.status_code == 200 and wav.content == recording.mixed(agent_disk, stem), wav.status_code)
            check("  fetched once for the page, the player and seeking",
                  owner.get(f"/conversations/{ids[0]}/recording.wav", headers={"Range": "bytes=0-9"}).status_code == 206
                  and len(fake.asked) == 3, fake.asked)
            check("  with no Supabase address or key on the page", "supabase" not in page.text.lower() and KEY not in page.text)
            check("a call Supabase has no file for says so", owner.get(f"/conversations/{ids[1]}/recording.wav").status_code == 404
                  and "No recording for this call." in owner.get(f"/conversations/{ids[1]}").text)
            fake.down = True
            check("Supabase down: the page still opens", owner.get(f"/conversations/{ids[1]}").status_code == 200)
            fake.down = False
            fake.asked.clear()
            other = TestClient(owner.app, base_url="http://testserver")
            sign_in(other, "9800000002")
            check("another business cannot hear it, and Supabase is not even asked",
                  other.get(f"/conversations/{ids[0]}/recording.wav").status_code == 404 and not fake.asked, fake.asked)
            check("signed out: refused", TestClient(owner.app, base_url="http://testserver").get(
                f"/conversations/{ids[0]}/recording.wav").status_code == 401)


def main() -> None:
    logging.disable(logging.CRITICAL)
    with tempfile.TemporaryDirectory() as name:
        tmp = Path(name)
        settings_()
        copying(tmp / "recordings")
        ninety_days()
        setting_up(tmp)
        bin_dir = like.programs()
        if bin_dir is None:
            print("\n  SKIPPED the dashboard: no initdb on this machine (apt install postgresql)")
        else:
            with contextlib.redirect_stderr(io.StringIO()):
                playing(bin_dir, tmp)
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
