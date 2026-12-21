"""Browser test calls (hire flow v2, part 7c; TEST_CALLS): the owner talks to an employee's draft
from its page, through the real agent (exotel_app.build_app("agent"), /test-call/ws).

The pieces alone first (BrowserTelephony's messages, the origin check, the transcript kept, the
ops history skipping test calls, the call's own length limit). Then the whole of it against a
throwaway Postgres: the dashboard (TEST_CALLS=1, stand-in assistant and greeting clips) starts a
test call of a draft still under review; a fake browser opens the agent's socket with the token,
hears the greeting, says something (a stand-in speech-to-text hears it), hears the reply, sees
the transcript as it goes, and hangs up. Then: the token can't be used again, the call's end
and transcript are in test_calls and nowhere else (no calls row, no ops history, no recording),
the limits (one at a time, 10 minutes a day), viewers, the flag off, and the 7-day prune.

No network, no paid request: every key is fake, the LLM echoes, the TTS is tone. Needs the
laptop's Postgres (docker compose -f dev/compose.yaml up -d --wait).

    python test_test_calls.py
"""

import os

os.environ.update({  # before anything reads .env: fake keys only, and the app's flags
    "EXOTEL_ACCOUNT_SID": "fake", "EXOTEL_API_KEY": "fake", "EXOTEL_API_TOKEN": "fake-exotel-token-0123456789",
    "VOBIZ_STREAM_SECRET": "fake-vobiz-secret-0123456789", "EMPLOYEE": "default", "LLM_PROVIDER": "groq",
    "TEST_CALL_ORIGINS": "http://testserver",
})

import asyncio  # noqa: E402
import base64  # noqa: E402
import json  # noqa: E402
import re  # noqa: E402
import sqlite3  # noqa: E402
import sys  # noqa: E402
import tempfile  # noqa: E402
import time  # noqa: E402
import uuid  # noqa: E402
import warnings  # noqa: E402
from pathlib import Path  # noqa: E402
from types import SimpleNamespace  # noqa: E402

import numpy as np  # noqa: E402

import call_fakes  # noqa: E402,F401  (fake API keys, a throwaway ops history and recordings folder)

import psycopg  # noqa: E402
import websockets  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

import exotel_app  # noqa: E402
from dashboard import test_calls as dash_calls  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import ready_to_go_live, throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import post, settings, sign_in  # noqa: E402
from test_dashboard_hire import fixture_fetch  # noqa: E402
from test_employee_page import WORDS, wait_for_review  # noqa: E402
from test_two_calls import EchoLLM, Server, make_tts  # noqa: E402
from voice_agent import telephony, test_calls, tts_backend  # noqa: E402
from voice_agent.ops import OpsBus  # noqa: E402

RATE = 16000
FRAME = RATE * 2 * 40 // 1000  # 40 ms of 16-bit PCM, as test_call_worklet.js posts it
CALLER_WORDS = "do you install rooftop solar"
failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:300]}" if detail != "" and not ok else ""))


# ---------------------------------------------------------------------- the pieces


def pieces() -> None:
    print("the browser's messages (telephony.BrowserTelephony)")
    line = telephony.BrowserTelephony("test-abc")
    start = line.parse({"event": "start"})
    check("start: the call, at 16 kHz", isinstance(start, telephony.CallStarted) and start.sample_rate == 16000
          and start.call_id == "test-abc", start)
    audio = line.parse({"event": "media", "pcm": base64.b64encode(b"\x01\x02\x03").decode()})
    check("media: base64 PCM, an odd byte dropped", isinstance(audio, telephony.Audio) and audio.pcm == b"\x01\x02", audio)
    check("media that is not base64: a note, not audio",
          isinstance(line.parse({"event": "media", "pcm": "**"}), telephony.Note))
    check("media too big: a note", isinstance(line.parse({"event": "media", "pcm": "A" * 70000}), telephony.Note))
    check("played, cleared, stop", isinstance(line.parse({"event": "played", "name": "reply-1"}), telephony.PlaybackDone)
          and isinstance(line.parse({"event": "cleared"}), telephony.Cleared)
          and isinstance(line.parse({"event": "stop"}), telephony.Stopped))
    check("out: play, mark, clear, hangup", json.loads(line.play_audio(b"\x00\x01")) == {"event": "play", "pcm": "AAE="}
          and json.loads(line.playback_marker("x")) == {"event": "mark", "name": "x"}
          and json.loads(line.clear_audio()) == {"event": "clear"} and json.loads(line.hang_up()[0]) == {"event": "hangup"})
    check("not billed as a line, not recorded, always barge-in, a test call",
          not line.billed_line and not line.records_audio and line.always_barge_in and line.test_call)

    print("\nthe page's origin")
    for origin, host, extra, want in [("https://app.callvilo.tech", "app.callvilo.tech", "", True),
                                      ("https://evil.example", "app.callvilo.tech", "", False),
                                      ("", "app.callvilo.tech", "", False), ("null", "x", "", False),
                                      ("http://localhost:8090", "127.0.0.1:8080", "http://localhost:8090", True),
                                      ("http://localhost:8090/", "127.0.0.1:8080", "http://localhost:8090", True)]:
        check(f"{origin or '(none)'} to {host}: {'allowed' if want else 'refused'}",
              test_calls.origin_allowed(origin, host, extra) == want)

    print("\nwhat is kept of a call")
    call = {"turns": [{"transcript": " hello ", "reply": "Hi there."}, {"transcript": "", "reply": ""},
                      {"transcript": "x" * 5000, "reply": ""}],
            "details": [{"key": "name", "label": "Name", "value": "Example Ravi"}, {"key": "area", "label": "Area",
                                                                                   "value": None}]}
    kept = test_calls.transcript_of(call)
    check("turns with words only, trimmed and capped", kept["turns"][0] == {"caller": "hello", "agent": "Hi there."}
          and len(kept["turns"]) == 2 and len(kept["turns"][1]["caller"]) == 1000, kept["turns"][:1])
    check("noted: only details given", kept["noted"] == [{"label": "Name", "value": "Example Ravi"}], kept["noted"])
    check("nothing to keep from no call", test_calls.transcript_of(None) == {"turns": [], "noted": []})
    check("minutes in words", [dash_calls.minutes_text(s) for s in (180, 90, 40, 0, 61)]
          == ["3 minutes", "1 minute 30 seconds", "40 seconds", "0 seconds", "1 minute 1 second"])
    check("a token of the wrong shape is refused unread", asyncio.run(test_calls.claim("postgresql://nowhere", "short"))
          is None and asyncio.run(test_calls.claim("postgresql://nowhere", "é" * 40)) is None)

    print("\nthe ops history")

    class Store:
        def __init__(self) -> None:
            self.saved = []

        def recent(self, n):
            return []

        def save_call(self, call):
            self.saved.append(call["id"])

    store, ops = Store(), OpsBus()
    ops.persist_to(store)
    ops.call_started("phone-1", source="vobiz")
    ops.call_started("test-1", source="browser test", test=True)
    ops.turn_started("test-1", 1, transcript="hi")
    check("a phone call is stored, a test call never", store.saved == ["phone-1"], store.saved)
    check("  but the test call is shown live on /ops", "test-1" in ops.calls and ops.calls["test-1"]["test"] is True)

    print("\nits length")
    holder = SimpleNamespace(max_seconds=None, credit_limit_s=None)
    saved = os.environ.pop("MAX_CALL_MINUTES", None)
    try:
        limit = exotel_app.LoopbackCall.length_limit_s
        check("a phone call: MAX_CALL_MINUTES (10 minutes)", limit(holder) == 600)
        holder.max_seconds = 180
        check("a test call: its own 3 minutes", limit(holder) == 180)
        os.environ["MAX_CALL_MINUTES"] = "2"
        check("  or less, if MAX_CALL_MINUTES is less", limit(holder) == 120)
        os.environ["MAX_CALL_MINUTES"] = "0"
        check("  with no MAX_CALL_MINUTES, its own", limit(holder) == 180)
    finally:
        os.environ.pop("MAX_CALL_MINUTES", None)
        if saved is not None:
            os.environ["MAX_CALL_MINUTES"] = saved


# ---------------------------------------------------------------------- the agent, patched


async def stand_in_stt(self) -> None:
    """Sarvam's speech-to-text, replaced: the caller's words once a second of loud audio came."""
    loud = 0
    said = False
    while True:
        chunk = await self._stt_queue.get()
        if chunk is None:
            return
        samples = np.frombuffer(chunk[:len(chunk) - len(chunk) % 2], "<i2").astype(np.float64)
        if samples.size and np.sqrt(np.mean(samples ** 2)) > 700:
            loud += len(chunk)
        if not said and loud >= RATE * 2:
            said = True
            self.on_stt_event(SimpleNamespace(kind="speech_start", text="", language=None))
            self.on_stt_event(SimpleNamespace(kind="speech_end", text="", language=None))
            asyncio.get_running_loop().call_later(0.2, self.on_stt_event, SimpleNamespace(
                kind="final", text=CALLER_WORDS, language="en-IN"))


class NotingLLM(EchoLLM):
    """EchoLLM, and after the call (and for the goal checklist) the caller's name."""

    async def complete(self, messages, *, max_tokens=None, temperature=None, purpose="details") -> str:
        return json.dumps({"name": "Example Ravi"})


LLMS: list = []  # every LLM the agent made, for what it was asked


def patch_app() -> None:
    exotel_app.make_llm = lambda settings, **kw: LLMS.append(NotingLLM()) or LLMS[-1]
    tts_backend.make_tts = make_tts
    exotel_app.LoopbackCall._transcribe_loop = stand_in_stt

    async def no_synthesis(text, voice):
        raise RuntimeError("synthesis is off in this test")
    exotel_app._synthesize_prompt = no_synthesis


# ---------------------------------------------------------------------- a browser


class Browser:
    """test_call.js, in Python: plays what it is sent in real time, answers each mark once the
    audio before it has played, speaks when the greeting is over, and keeps the transcript."""

    def __init__(self, port: int, token: str, origin: str = "http://testserver") -> None:
        self.url = f"ws://127.0.0.1:{port}{test_calls.PATH}?t={token}"
        self.origin = origin
        self.next = 0.0
        self.played_marks: list[str] = []
        self.turns: list[dict] = []
        self.audio_s = 0.0
        self.hung_up = False
        self.greeted: asyncio.Event | None = None

    async def run(self, until_reply_s: float = 20.0) -> None:
        loop = asyncio.get_running_loop()
        self.greeted = asyncio.Event()
        replied = asyncio.Event()
        async with websockets.connect(self.url, origin=self.origin, max_size=2**22) as ws:
            await ws.send(json.dumps({"event": "start"}))

            async def answer(name: str, at: float) -> None:
                await asyncio.sleep(max(0.0, at - loop.time()))
                self.played_marks.append(name)
                with_ok = ws.send(json.dumps({"event": "played", "name": name}))
                try:
                    await with_ok
                except websockets.ConnectionClosed:
                    return
                if name.startswith("prompt"):
                    self.greeted.set()

            async def listen() -> None:
                async for raw in ws:
                    message = json.loads(raw)
                    if message["event"] == "play":
                        seconds = len(base64.b64decode(message["pcm"])) / 2 / RATE
                        self.audio_s += seconds
                        self.next = max(self.next, loop.time()) + seconds
                    elif message["event"] == "mark":
                        asyncio.create_task(answer(message["name"], self.next))
                    elif message["event"] == "clear":
                        self.next = loop.time()
                        await ws.send(json.dumps({"event": "cleared"}))
                    elif message["event"] == "turns":
                        self.turns = message["turns"]
                        if any(t.get("agent") for t in self.turns):
                            replied.set()
                    elif message["event"] == "hangup":
                        self.hung_up = True

            listener = asyncio.create_task(listen())
            await asyncio.wait_for(self.greeted.wait(), 15)
            t = np.arange(RATE * 1.5) / RATE
            speech = np.rint(3000 * np.sin(2 * np.pi * 220 * t)).astype("<i2").tobytes()
            for i in range(0, len(speech), FRAME):  # 1.5 s of "speech", then quiet, in 40 ms frames
                await ws.send(json.dumps({"event": "media", "pcm": base64.b64encode(speech[i:i + FRAME]).decode()}))
                await asyncio.sleep(0.01)
            quiet = base64.b64encode(bytes(FRAME)).decode()
            deadline = loop.time() + until_reply_s
            while not replied.is_set() and loop.time() < deadline:
                await ws.send(json.dumps({"event": "media", "pcm": quiet}))
                await asyncio.sleep(0.04)
            await asyncio.sleep(0.5)  # the transcript's last update
            await ws.send(json.dumps({"event": "stop"}))
            try:
                await asyncio.wait_for(listener, 10)
            except (asyncio.TimeoutError, websockets.ConnectionClosed):
                listener.cancel()


async def refused(port: int, token: str, origin: str = "http://testserver") -> int | None:
    """The status a socket was refused with; None if it was let in."""
    try:
        async with websockets.connect(f"ws://127.0.0.1:{port}{test_calls.PATH}?t={token}", origin=origin):
            return None
    except websockets.InvalidStatus as exc:
        return exc.response.status_code


# ---------------------------------------------------------------------- the whole of it


def db(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        cursor = admin.execute(sql, args)
        return cursor.fetchall() if cursor.description else []


def start(client: TestClient, eid: str):
    r = post(client, f"/employees/{eid}/test-call", {})
    return r.status_code, r.json()


def whole(urls, clips_dir: Path) -> None:
    sender = FakeSender()

    def app(**extra):
        return create_app(settings(urls.dashboard, ASSISTANT="fake", CLIPS_DIR=str(clips_dir), GREETING_CLIPS="fake",
                                   **{"NUMBERS": "0", "HIRE_V2": "1", "TEST_CALLS": "1", "CAMPAIGNS": "1", **extra}),
                          sender=sender, fetch=fixture_fetch)

    os.environ.update({"AGENT_DATABASE_URL": urls.agent, "CALLS_TO_PG": "1", "ROUTING": "db"})
    with TestClient(app(), follow_redirects=False) as client, Server() as server:
        sign_in(client, sender, "9800000041")
        owner = dict(client.cookies)
        r = post(client, "/hire/new", {"words": WORDS, "website": ""})
        eid = r.headers["location"].split("/")[2]
        text = wait_for_review(client, eid)

        print("\nthe Test call step (a draft)")
        check("the review's last button is Next: Test call", "Next: Test call" in text and "coming soon" not in text)
        post(client, f"/hire/{eid}/advance", {"to": "test"})
        step = client.get(f"/hire/{eid}/test")
        text = step.text
        check("its page: a call button, the script, the live transcript, the microphone allowed",
              "data-test-call-start" in text and "/static/test_call.js" in text and "data-live-ui" in text
              and "data-test-call-turns" in text and "microphone=(self)" in step.headers["permissions-policy"])
        check("  Test call complete held back until a call counts", "data-test-call-done disabled" in text)
        status, early = start(client, eid)
        check("not ready yet (no business name): refused, saying what a test call needs", status == 409
              and early.get("error", "").startswith("Before a test call, it needs"), (status, early))
        check("  and the page may open the socket on its own address",
              "connect-src 'self' wss://testserver" in client.get(f"/hire/{eid}/test").headers["content-security-policy"])
        post(client, f"/hire/{eid}/review", {"name": "Asha", "business_name": "Example Solar", "city": "Sampletown",
                                             "opening_line": "Namaskaram, Example Solar nundi Asha. Ela help cheyagalanu?",
                                             "voice": "priya", "lang_te": "1", "lang_en": "1", "primary": "te",
                                             "unknown_action": "message", "action": "save"})

        print("\nstarting one")
        status, started = start(client, eid)
        check("the dashboard gives a token, the socket's path and 3 minutes", status == 200
              and len(started.get("token", "")) >= 32 and started.get("socket") == "/test-call/ws"
              and started.get("seconds") == 180, (status, started))
        row = db(urls, "SELECT token_hash, settings->>'greeting', system_prompt, greeting_clip, claimed_at"
                       " FROM test_calls WHERE id = %s", started["id"])[0]
        check("  only the token's SHA-256 is kept", bytes(row[0]) == test_calls.token_hash(started["token"])
              and started["token"].encode() not in bytes(row[0]))
        check("  the draft as it stands: the opening line just saved, a prompt, a greeting clip",
              row[1] == "Namaskaram, Example Solar nundi Asha. Ela help cheyagalanu?" and len(row[2]) > 100
              and row[3].endswith(".wav"), row[1:4])
        check("  still a draft: nothing published", db(urls, "SELECT count(*) FROM employee_versions"
                                                             " WHERE employee_id = %s", eid)[0][0] == 0)
        status, busy = start(client, eid)
        check("a second while the first is waiting: refused, one at a time", status == 409
              and "already running" in busy.get("error", ""), (status, busy))

        print("\nthe agent's socket")
        port = server.port
        check("another site's page: refused (403), the token not used",
              asyncio.run(refused(port, started["token"], origin="https://evil.example")) == 403
              and db(urls, "SELECT claimed_at FROM test_calls WHERE id = %s", started["id"])[0][0] is None)
        check("an unknown token: refused (401)", asyncio.run(refused(port, "x" * 43)) == 401)

        print("\nthe call")
        browser = Browser(port, started["token"])
        began = time.monotonic()
        asyncio.run(browser.run())
        check("the greeting played, its mark answered", browser.greeted.is_set() and browser.audio_s > 0.3,
              (browser.played_marks, browser.audio_s))
        check("the transcript came as it went: the caller's words and the reply",
              any(t["caller"] == CALLER_WORDS for t in browser.turns)
              and any(t["agent"].startswith("You said do") for t in browser.turns), browser.turns)
        time.sleep(1.5)  # the end is written after the socket closes
        row = db(urls, "SELECT claimed_at IS NOT NULL, ended_at IS NOT NULL, seconds, end_reason, transcript"
                       " FROM test_calls WHERE id = %s", started["id"])[0]
        check("its end is written: claimed, ended, how long, why", row[0] and row[1]
              and 1 <= row[2] <= time.monotonic() - began + 1 and row[3] == "the owner hung up", row[:4])
        check("  with what was said", any(t["caller"] == CALLER_WORDS for t in row[4].get("turns", [])), row[4])
        check("  and what it noted", {"label": "Name", "value": "Example Ravi"} in row[4].get("noted", []), row[4])
        check("the token can't be used again (401)", asyncio.run(refused(port, started["token"])) == 401)
        check("not a call: nothing in calls, transcript_turns or leads", db(
              urls, "SELECT (SELECT count(*) FROM calls) + (SELECT count(*) FROM transcript_turns)"
                    " + (SELECT count(*) FROM leads)")[0][0] == 0)
        ops = sqlite3.connect(os.environ["OPS_DB"])
        try:
            stored = " ".join(repr(r) for (t,) in ops.execute("SELECT name FROM sqlite_master WHERE type='table'")
                              for r in ops.execute(f"SELECT * FROM {t}"))
        finally:
            ops.close()
        check("  nor in the ops history", "test-" + started["id"][:8] not in stored and CALLER_WORDS not in stored)
        check("  and nothing recorded", not (exotel_app.RECORDINGS_ROOT / "browser").exists())

        print("\nwhat the owner sees after")
        part = client.get(f"/employees/{eid}/test-calls/{started['id']}?part=1")
        check("the transcript, for the card", part.status_code == 200 and CALLER_WORDS in part.text
              and "Example Ravi" in part.text
              and 'data-ended="1"' in part.text and "<html" not in part.text, part.status_code)
        page = client.get(f"/employees/{eid}/test-calls/{started['id']}")
        check("  and on a page of its own", page.status_code == 200 and "Test call with Asha" in page.text
              and "deleted after 7 days" in page.text)
        check("  someone else's id: not found", client.get(f"/employees/{eid}/test-calls/{uuid.uuid4()}").status_code
              == 404)
        ready_to_go_live(urls.admin, eid, test_call=False)  # its facts: what it offers, hours, address
        secs = db(urls, "SELECT seconds FROM test_calls WHERE id = %s", started["id"])[0][0]
        post(client, f"/hire/{eid}/advance", {"to": "publish"})
        final = client.get(f"/hire/{eid}/publish").text
        todo = re.findall(r'<li class="pb-row is-missing">.*?<span class="pb-label">([^<]*)</span>', final, re.S)
        check("the go-live checklist: a test call under 15 s doesn't count", secs < 15
              and todo == ["Test call completed"] and "data-test-call-done disabled" in client.get(
                  f"/hire/{eid}/test").text, (secs, todo))
        db(urls, "UPDATE test_calls SET seconds = 20 WHERE id = %s", started["id"])
        final = client.get(f"/hire/{eid}/publish").text
        check("  one of 20 s, the caller heard and answered, does: nothing left to do",
              "is-missing" not in final and 'pb-go" type="submit" >' in final
              and "data-test-call-done >" in client.get(f"/hire/{eid}/test").text)
        post(client, f"/hire/{eid}/publish", {})
        overview = client.get(f"/employees/{eid}?tab=overview").text
        check("once hired, Overview has Try it and its recent test calls", "data-test-call-start" in overview
              and "Recent test calls (1)" in overview and f"/employees/{eid}/test-calls/{started['id']}" in overview)

        print("\nlimits")
        db(urls, "UPDATE test_calls SET seconds = 590 WHERE id = %s", started["id"])
        status, used = start(client, eid)
        check("10 minutes a day: with 10 s left, refused", status == 409 and "used up" in used.get("error", ""),
              (status, used))
        db(urls, "UPDATE test_calls SET seconds = 500 WHERE id = %s", started["id"])
        status, short = start(client, eid)
        check("  with 100 s left, the next call gets 100 s", status == 200 and short.get("seconds") == 100,
              (status, short))
        db(urls, "UPDATE test_calls SET created_at = now() - interval '1 day' WHERE workspace_id = (SELECT workspace_id"
                 " FROM employees WHERE id = %s)", eid)
        status, fresh = start(client, eid)
        check("  yesterday's don't count (and a waiting token from yesterday doesn't block)", status == 200
              and fresh.get("seconds") == 180, (status, fresh))

        ws_id = db(urls, "SELECT workspace_id FROM employees WHERE id = %s", eid)[0][0]
        practice(urls, client, server.port, eid, ws_id)

        print("\nwho may")
        db(urls, "UPDATE test_calls SET expires_at = now() - interval '1 minute' WHERE workspace_id = %s", ws_id)
        db(urls, "UPDATE memberships SET role = 'viewer' WHERE workspace_id = %s", ws_id)
        status, viewer = start(client, eid)
        check("a viewer: refused", status == 409 and "owner or a manager" in viewer.get("error", ""), (status, viewer))
        check("  and sees no start button", "data-test-call-start" not in client.get(f"/employees/{eid}?tab=overview").text
              and "Only the owner or a manager can start a test call" in client.get(f"/employees/{eid}").text)
        db(urls, "UPDATE memberships SET role = 'owner' WHERE workspace_id = %s", ws_id)
        client.cookies.clear()
        check("signed out: refused", post(client, f"/employees/{eid}/test-call", {}).status_code in (401, 403))
        client.cookies.update(owner)
        with psycopg.connect(urls.dashboard, autocommit=True) as dash:
            with dash.transaction():
                dash.execute("SELECT set_config('app.workspace_id', %s, true)", (str(uuid.uuid4()),))
                seen = dash.execute("SELECT count(*) FROM test_calls").fetchone()[0]
        check("another workspace sees none of them (row-level security)", seen == 0, seen)

        print("\nkept 7 days")
        db(urls, "UPDATE test_calls SET created_at = now() - interval '8 days' WHERE id = %s", started["id"])
        with psycopg.connect(urls.agent, autocommit=True) as agent:
            gone = agent.execute("SELECT prune_test_calls()").fetchone()[0]
        check("older ones are deleted, transcript and all, by the agent's retention task", gone == 1
              and not db(urls, "SELECT 1 FROM test_calls WHERE id = %s", started["id"]), gone)

    print("\nthe flag off")
    with TestClient(app(TEST_CALLS="0"), follow_redirects=False) as client:
        client.cookies.update(owner)
        text = client.get(f"/employees/{eid}?tab=overview")
        check("no Try it card, the microphone not allowed", text.status_code == 200 and "data-test-call" not in text.text
              and "microphone=()" in text.headers["permissions-policy"]
              and "connect-src" not in text.headers["content-security-policy"], text.status_code)
        check("  and no starting one", post(client, f"/employees/{eid}/test-call", {}).status_code == 404)


def practice(urls, client: TestClient, port: int, eid: str, ws_id) -> None:
    """A campaign's practice call (Phase 10b): a test call carrying the script and the list's first
    contact, opened and noted by the agent as the campaign's calls will be."""
    print("\na campaign's practice call")
    db(urls, "UPDATE test_calls SET expires_at = now() - interval '1 minute', created_at = now() - interval '1 day'"
             " WHERE workspace_id = %s", ws_id)  # yesterday's: today's minutes free, nothing waiting
    r = post(client, "/calls-out/campaigns", {"name": "Follow-ups", "kind": "follow_up", "list_source": "enquiries",
                                              "declare": "1", "employee_id": eid})
    cid = r.headers["location"].rsplit("/", 1)[-1].split("?")[0]
    body = b"Name,Mobile,City\nRavi Kumar,9876543210,Nellore\n"
    boundary = "----practice"
    data = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"csrf\"\r\n\r\n{client.cookies.get('cv_csrf')}\r\n"
            f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"l.csv\"\r\n\r\n").encode() \
        + body + f"\r\n--{boundary}--\r\n".encode()
    client.post(f"/calls-out/campaigns/{cid}/upload", content=data, headers={
        "content-type": f"multipart/form-data; boundary={boundary}", "origin": "http://testserver"})
    page = client.get(f"/calls-out/campaigns/{cid}?step=practice").text
    check("the campaign's Practice step: its own start address, no form to save first (the script is saved on its step)",
          "Practise the call (free)" in page and f'data-start="/calls-out/campaigns/{cid}/practice"' in page
          and 'data-save-form=""' in page and f'data-result="/employees/{eid}/test-calls/"' in page)
    r = post(client, f"/calls-out/campaigns/{cid}/practice", {})
    check("before the script is saved: refused, saying so", r.status_code == 409
          and "Save the script first" in r.json().get("error", ""), r.text[:200])
    script = {"action": "save", "employee_id": eid, "close": "callback", "offer": "rooftop solar for homes",
              "opening": "You asked us about {offer}. Is now a good time?", "question_0": "Is it for your home?",
              "if_0": "Too costly", "say_0": "The team can explain the options.", "max_minutes": "2", "language": "en"}
    r = post(client, f"/calls-out/campaigns/{cid}/script", script)
    check("the script saved", r.status_code == 303, r.status_code)
    r = post(client, f"/calls-out/campaigns/{cid}/practice", {})
    started = r.json()
    check("started: a token, and the script's 2 minutes, not 3", r.status_code == 200
          and started.get("seconds") == 120, started)
    row = db(urls, "SELECT campaign, campaign_id, employee_id FROM test_calls WHERE id = %s", started["id"])[0]
    check("  the script and the list's first contact frozen with it", row[0]["script"]["offer"] == "rooftop solar for homes"
          and row[0]["contact"]["name"] == "Ravi Kumar" and row[0]["contact"]["fields"] == {"City": "Nellore"}
          and str(row[1]) == cid and str(row[2]) == eid, row)
    asked_before = len(LLMS)
    browser = Browser(port, started["token"])
    asyncio.run(browser.run())
    check("the call: its opening played, and the caller answered", browser.greeted.is_set() and any(
        t["caller"] == CALLER_WORDS for t in browser.turns), browser.turns)
    said = [m["content"] for llm in LLMS[asked_before:] for req in llm.requests for m in req["messages"]
            if m["role"] == "assistant"]
    check("  the opening, its first line: who, that it is an AI, then the owner's line with the offer",
          "Hello, am I speaking with Ravi Kumar? This is Asha from Example Solar, an AI assistant. You asked us about "
          "rooftop solar for homes. Is now a good time?" in said, said[:2])
    asked = [m["content"] for llm in LLMS[asked_before:] for req in llm.requests for m in req["messages"]]
    check("  every request carried the campaign's note: who, the goal, the questions, the concerns, END_CALL",
          any("campaign of Example Solar" in m and "Ravi Kumar" in m and "City: Nellore" in m
              and "agree a time for the team to call them" in m and "Is it for your home?" in m
              and '"Too costly"' in m and "<<END_CALL>>" in m for m in asked), [m[:120] for m in asked][-4:])
    time.sleep(1.5)
    page = client.get(f"/calls-out/campaigns/{cid}?step=practice").text
    check("  listed on the Practice step, linked to its transcript", "Earlier practice calls (1)" in page
          and f"/employees/{eid}/test-calls/{started['id']}" in page)
    check("  the call timer is on the page (idle at 00:00) and the Call summary shows the last call: length, limit, turns, link",
          'class="tc-timer is-idle" data-test-call-timer' in page and ">00:00<" in page and "Call summary" in page
          and 'data-tc-summary data-max-seconds="120" data-max-minutes="2"' in page
          and f'data-sum-link href="/employees/{eid}/test-calls/{started["id"]}"' in page
          and re.search(r'data-sum="length">\d\d:\d\d<|data-sum="length">—<', page) and 'data-sum="you"' in page,
          page[page.find("tc-summary"):][:700])
    check("  and not a call: nothing in calls or leads", db(urls, "SELECT (SELECT count(*) FROM calls)"
                                                                  " + (SELECT count(*) FROM leads)")[0][0] == 0)
    db(urls, "UPDATE test_calls SET created_at = now() - interval '1 day' WHERE id = %s", started["id"])


def main() -> None:
    pieces()
    patch_app()
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        whole(urls, Path(tmp))
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
