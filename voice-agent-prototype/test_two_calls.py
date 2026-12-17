"""Two calls at once on the real agent (exotel_app.build_app("agent")), before ROUTING=db is ever on.

The app runs as on the server, in its own thread and event loop, with CALLS_TO_PG=1 and
ROUTING=db against a throwaway Postgres. Two fake Vobiz lines dial in, three seconds apart,
and talk over the same stretch of time: each POSTs the answer webhook, opens the stream, sends
recorded speech (the agent's own English and Telugu goodbye clips, at 8 kHz μ-law, as a phone
line would) in 20 ms frames in real time, and plays back what it is sent, answering checkpoints
the way Vobiz does.

Nothing paid, nothing on the network: Sarvam's speech-to-text is a stand-in that hears where
the caller's speech starts and stops (by its energy) and says that line's next scripted words;
the LLM echoes the words it was given (so a reply shows whose words it answered); the TTS turns
text into tone at a speaking pace. Every key is fake. Needs the laptop's Postgres.

It runs the first caller alone (the baseline), then both together, and reports for each: the
replies (whose words each one answered), how long the caller waited for each reply, gaps in the
agent's audio while it played, the event loop's lag, the recordings, and what reached Postgres
and the ops history.

    python test_two_calls.py
"""

import os

os.environ.update({  # before anything reads .env: fake keys only, and the app's flags
    "EXOTEL_ACCOUNT_SID": "fake", "EXOTEL_API_KEY": "fake", "EXOTEL_API_TOKEN": "fake-exotel-token-0123456789",
    "VOBIZ_STREAM_SECRET": "fake-vobiz-secret-0123456789", "EMPLOYEE": "default", "LLM_PROVIDER": "groq",
})

import asyncio  # noqa: E402
import base64  # noqa: E402
import json  # noqa: E402
import socket  # noqa: E402
import sys  # noqa: E402
import tempfile  # noqa: E402
import threading  # noqa: E402
import time  # noqa: E402
import wave  # noqa: E402
from pathlib import Path  # noqa: E402
from types import SimpleNamespace  # noqa: E402

import numpy as np  # noqa: E402

import call_fakes  # noqa: E402  (fake API keys, a throwaway ops history and recordings folder)
from call_fakes import LOG, FakeLLM, FakeTTS  # noqa: E402

import httpx  # noqa: E402
import psycopg  # noqa: E402
import uvicorn  # noqa: E402
import websockets  # noqa: E402

import exotel_app  # noqa: E402
from dashboard import import_employee  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from test_employee_import import example_employee  # noqa: E402
from voice_agent.employee import greeting_file  # noqa: E402
from voice_agent import tts_backend  # noqa: E402
from voice_agent.mulaw import pcm16_to_ulaw, ulaw_to_pcm16  # noqa: E402
from voice_agent.ops import bus  # noqa: E402
from voice_agent.resample import resample_pcm  # noqa: E402

SECRET = os.environ["VOBIZ_STREAM_SECRET"]
RATE, FRAME = 8000, 160  # 20 ms of 8 kHz
ASSETS = Path(exotel_app.__file__).parent / "voice_agent" / "assets" / "sarvam"
SPEECH_RMS = 700  # the stand-in STT's idea of speech
END_SILENCE_S = 0.7  # Sarvam's silence_duration_ms on the line
STT_LAG_S = 0.25  # from the end of speech to the final transcript
FIRST_TOKEN_S = 0.45  # the stand-in LLM's wait before its first word
WORD_S = 0.03
SPEAK_AT = (6.0, 14.0, 22.0)  # each caller's turns, seconds after their call starts
CALL_S = 30.0
failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:300]}" if detail != "" and not ok else ""))


# ---------------------------------------------------------------------- the stand-ins


class EchoLLM(FakeLLM):
    """Answers with the words it was given, after FIRST_TOKEN_S, a word every WORD_S."""

    def __init__(self) -> None:
        super().__init__()

    async def stream_reply(self, messages, tools=None):
        self.requests.append({"messages": [dict(m) for m in messages], "tools": tools})
        heard = next(m["content"] for m in reversed(messages) if m["role"] == "user")
        await asyncio.sleep(FIRST_TOKEN_S)
        for word in f"You said {heard.split()[0]}. Is there anything else?".split():
            await asyncio.sleep(WORD_S)
            yield word + " "
        self.last_tool_calls, self.last_finish_reason = [], "stop"

    async def complete(self, messages, *, max_tokens=None, temperature=None) -> str:
        transcript = messages[-1]["content"]
        who = "A" if "A1" in transcript else "B" if "B1" in transcript else "?"
        return json.dumps({"name": f"Caller {who}", "summary": f"Caller {who} asked three things.", "outcome": "call_back"})


class PacedTTS(FakeTTS):
    label = "paced fake TTS"

    def __init__(self, *args, sample_rate=None, **kwargs) -> None:
        super().__init__(chars_per_s=15.0)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return None


SPOKEN: dict[str, list[str]] = {}  # call id -> what its TTS said


def make_tts(settings, *, sample_rate=None, voice=None):
    return PacedTTS()


async def stand_in_stt(self) -> None:
    """LoopbackCall._transcribe_loop, with Sarvam replaced: speech found by its energy, and the
    caller's next scripted words said STT_LAG_S after it ends."""
    script = list(SCRIPTS.get(self.info.from_number, ["?"] * 9))
    speaking, quiet_s, n = False, 0.0, 0
    buffer = b""
    while True:
        chunk = await self._stt_queue.get()
        if chunk is None:
            return
        buffer += chunk
        while len(buffer) >= FRAME * 2:
            frame, buffer = np.frombuffer(buffer[:FRAME * 2], "<i2"), buffer[FRAME * 2:]
            loud = float(np.sqrt(np.mean(frame.astype(np.float64) ** 2))) > SPEECH_RMS
            if loud and not speaking:
                speaking, quiet_s = True, 0.0
                self.on_stt_event(SimpleNamespace(kind="speech_start", text="", language=None))
            elif speaking:
                quiet_s = 0.0 if loud else quiet_s + 0.02
                if quiet_s >= END_SILENCE_S:
                    speaking = False
                    self.on_stt_event(SimpleNamespace(kind="speech_end", text="", language=None))
                    words = script[n] if n < len(script) else "?"
                    n += 1
                    asyncio.get_running_loop().call_later(STT_LAG_S, self.on_stt_event, SimpleNamespace(
                        kind="final", text=words, language="en-IN"))


SCRIPTS = {"919800000001": ["A1 do you install rooftop solar", "A2 what does it cost", "A3 please call me back"],
           "919800000002": ["B1 is the subsidy still on", "B2 how long does fitting take", "B3 thank you"]}
NUMBERS = {"A": ("919800000001", "918000000001"), "B": ("919800000002", "918000000002")}


def patch_app() -> None:
    exotel_app.make_llm = lambda settings, **kw: EchoLLM()
    tts_backend.make_tts = make_tts
    exotel_app.LoopbackCall._transcribe_loop = stand_in_stt

    async def no_synthesis(text, voice):
        raise RuntimeError("synthesis is off in this test")
    exotel_app._synthesize_prompt = no_synthesis


# ---------------------------------------------------------------------- the server


class Server:
    """The app on 127.0.0.1, in its own thread and event loop, with a lag monitor in that loop."""

    def __init__(self) -> None:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        self.port = s.getsockname()[1]
        s.close()
        self.lags: list[float] = []
        self.stalls: list[tuple[float, float]] = []  # (when, seconds) of each lag over 20 ms
        self.live_max = 0
        self.server = uvicorn.Server(uvicorn.Config(exotel_app.build_app("agent"), host="127.0.0.1", port=self.port,
                                                    log_level="warning", ws="websockets"))
        self.thread = threading.Thread(target=self.run, daemon=True)

    async def monitor(self) -> None:
        while True:
            asked = time.perf_counter()
            await asyncio.sleep(0.005)
            lag = time.perf_counter() - asked - 0.005
            self.lags.append(lag)
            if lag > 0.02:
                self.stalls.append((time.monotonic(), lag))

    def run(self) -> None:
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        loop.create_task(self.monitor())
        loop.run_until_complete(self.server.serve())

    def __enter__(self):
        self.thread.start()
        deadline = time.monotonic() + 20
        while not self.server.started:
            assert time.monotonic() < deadline, "the app did not start"
            time.sleep(0.05)
        return self

    def __exit__(self, *exc) -> None:
        self.server.should_exit = True
        self.thread.join(15)


# ---------------------------------------------------------------------- a caller on a Vobiz line


def speech_clip(language: str) -> bytes:
    with wave.open(str(ASSETS / f"goodbye_{language}.wav"), "rb") as w:
        pcm, rate = w.readframes(w.getnframes()), w.getframerate()
    return resample_pcm(pcm, rate, RATE)


class Caller:
    def __init__(self, name: str, server: Server, speech: bytes, delay_s: float = 0.0) -> None:
        self.name, self.server, self.speech, self.delay_s = name, server, speech, delay_s
        self.from_number, self.to_number = NUMBERS[name]
        self.uuid = f"CALL-{name}-{int(time.time() * 1000)}"
        self.stream_id = f"STREAM-{name}"
        self.played = bytearray()  # what the caller heard
        self.drains_at = 0.0
        self.stutters = 0  # a reply's audio ran dry before its checkpoint: the caller heard a gap
        self.stutter_s = 0.0
        self.in_reply = False
        self.spoke_until: list[float] = []  # when each of the caller's turns ended
        self.first_audio_after: list[float] = []  # when audio next came, after each turn
        self.events = 0

    async def run(self) -> None:
        await asyncio.sleep(self.delay_s)
        base = f"http://127.0.0.1:{self.server.port}"
        async with httpx.AsyncClient() as http:
            r = await http.post(f"{base}/vobiz/answer/{SECRET}", data={
                "CallUUID": self.uuid, "From": self.from_number, "To": self.to_number, "Direction": "inbound"})
            assert r.status_code == 200, r.text
        url = f"ws://127.0.0.1:{self.server.port}/vobiz/stream/{SECRET}?call={self.uuid}"
        async with websockets.connect(url, max_size=2**22) as ws:
            self.ws = ws
            await ws.send(json.dumps({"sequenceNumber": 0, "event": "start", "start": {
                "callId": self.uuid, "streamId": self.stream_id, "accountId": "1", "tracks": ["inbound"],
                "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": RATE}}, "extra_headers": "{}"}))
            listener = asyncio.create_task(self.listen())
            await self.talk()
            listener.cancel()

    async def talk(self) -> None:
        loop = asyncio.get_running_loop()
        began, n = loop.time(), 0
        self.media_began = began
        rng = np.random.default_rng(len(self.name))
        turns = [(at, at + len(self.speech) / 2 / RATE) for at in SPEAK_AT]
        while (now := loop.time() - began) < CALL_S:
            frame = np.rint(rng.normal(0, 30, FRAME)).astype("<i2").tobytes()
            for start, end in turns:
                if start <= now < end:
                    i = int((now - start) * RATE) * 2
                    frame = self.speech[i:i + FRAME * 2].ljust(FRAME * 2, b"\0")
                    if now + 0.02 >= end:
                        self.spoke_until.append(loop.time())
            await self.ws.send(json.dumps({"sequenceNumber": n + 1, "streamId": self.stream_id, "event": "media",
                                           "media": {"track": "inbound", "timestamp": str(n * 20), "chunk": n + 1,
                                                     "payload": base64.b64encode(pcm16_to_ulaw(frame)).decode()}}))
            n += 1
            await asyncio.sleep(max(0.0, began + n * 0.02 - loop.time()))

    async def listen(self) -> None:
        loop = asyncio.get_running_loop()
        async for raw in self.ws:
            message = json.loads(raw)
            kind, now = message.get("event"), loop.time()
            self.events += 1
            if kind == "playAudio":
                pcm = ulaw_to_pcm16(base64.b64decode(message["media"]["payload"]))
                if self.in_reply and now > self.drains_at + 0.02:
                    self.stutters += 1
                    self.stutter_s += now - self.drains_at
                if not self.in_reply and len(self.first_audio_after) < len(self.spoke_until):
                    self.first_audio_after.append(now)
                self.in_reply = True
                self.drains_at = max(self.drains_at, now) + len(pcm) / 2 / RATE
                self.played.extend(pcm)
            elif kind == "checkpoint":
                self.in_reply = False
                asyncio.get_running_loop().call_later(
                    max(0.0, self.drains_at - now), lambda name=message["name"]: asyncio.ensure_future(
                        self.ws.send(json.dumps({"event": "playedStream", "streamId": self.stream_id, "name": name}))))
            elif kind == "clearAudio":
                self.drains_at = now
                await self.ws.send(json.dumps({"sequenceNumber": 0, "event": "clearedAudio", "streamId": self.stream_id}))

    def waits(self) -> list[float]:
        """Seconds from the end of each of the caller's turns to the first audio of the reply."""
        return [round(a - s, 2) for s, a in zip(self.spoke_until, self.first_audio_after)]


async def watch_live(server: Server, until: asyncio.Event) -> None:
    async with httpx.AsyncClient() as http:
        while not until.is_set():
            try:
                n = (await http.get(f"http://127.0.0.1:{server.port}/ops/live")).json()["active_calls"]
                server.live_max = max(server.live_max, n)
            except httpx.HTTPError:
                pass
            await asyncio.sleep(0.2)


async def calls(server: Server, *callers: Caller) -> None:
    done = asyncio.Event()
    watcher = asyncio.create_task(watch_live(server, done))
    await asyncio.gather(*(c.run() for c in callers))
    done.set()
    await watcher


def lag_report(lags: list[float]) -> str:
    ms = np.array(lags) * 1000
    return f"p50 {np.percentile(ms, 50):.1f} / p99 {np.percentile(ms, 99):.1f} / max {ms.max():.1f} ms"


def replies_of(call_id: str) -> list[str]:
    call = bus.calls.get(call_id) or {}
    return [t.get("reply") or "" for t in call.get("turns") or []]


# ---------------------------------------------------------------------- the run


def main() -> None:
    patch_app()
    english, telugu = speech_clip("en"), speech_clip("te")
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        example_employee(Path(tmp))
        greeting = ASSETS / "phone_greeting.wav"  # a real recorded greeting, for Example Solar's
        os.environ.update({"EMPLOYEES_DIR": tmp, "AGENT_DATABASE_URL": urls.agent, "CALLS_TO_PG": "1", "ROUTING": "db"})
        greeting_path = Path(tmp) / "examplesolar" / greeting_file(
            import_employee.export("examplesolar")["settings"]["greeting"], "sarvam")
        greeting_path.write_bytes(greeting.read_bytes())
        ids = import_employee.load(urls.admin, import_employee.export("examplesolar"), owner_email="o@example.com",
                                   number="+918000000001")
        # B's number: another business with its own live employee. (A number with no live employee is
        # closed now, never answered by EMPLOYEE: test_routing.py, test_closed_call.py.)
        ids_b = import_employee.load(urls.admin, import_employee.export("examplesolar"), owner_email="b@example.com",
                                     number="+918000000002")

        with Server() as server:
            print(f"baseline: caller A alone ({CALL_S:.0f} s)")
            alone = Caller("A", server, english)
            asyncio.run(calls(server, alone))
            base_lags, server.lags = server.lags, []
            print(f"  waits for each reply: {alone.waits()} s; gaps while replies played: {alone.stutters}")
            print(f"  event loop lag: {lag_report(base_lags)}")

            print(f"\ntwo calls at once: B dials 3 s after A, both talk for {CALL_S:.0f} s")
            a, b = Caller("A", server, english), Caller("B", server, telugu, delay_s=3.0)
            server.live_max = 0
            asyncio.run(calls(server, a, b))
            time.sleep(2.0)  # the post-call request and the Postgres write, after hang-up
            lags = server.lags

        print("\nwhat each caller got")
        for caller, other in ((a, "B"), (b, "A")):
            replies = [r for r in replies_of(caller.uuid) if r]
            own = [r.split()[2].rstrip(".") for r in replies if r.startswith("You said")]
            check(f"{caller.name}: its three turns answered in order, each with its own words",
                  own == [f"{caller.name}{i}" for i in (1, 2, 3)], replies)
            check(f"{caller.name}: nothing of {other}'s call reached it", not any(other + "1" in r or other + "2" in r
                                                                                   for r in replies))
        log = LOG.text()
        check("A's number: its employee from Postgres answered (Example Solar's routed version)",
              f"routing: db:{str(ids['employee_id'])[:8]}:v1 answers (database)" in log)
        check("B's number: its own business's employee answered (another workspace's routed version)",
              f"routing: db:{str(ids_b['employee_id'])[:8]}:v1 answers (database)" in log)
        check("two calls live at once (/ops/live)", server.live_max == 2, server.live_max)

        print("\nlatency and audio")
        print(f"  waits for each reply, alone: {alone.waits()} s;  A with B: {a.waits()} s;  B with A: {b.waits()} s")
        worst = max(a.waits() + b.waits())
        check(f"no reply waited longer with two calls than alone, beyond 0.15 s (worst {worst} s)",
              worst <= max(alone.waits()) + 0.15, (alone.waits(), a.waits(), b.waits()))
        check(f"no gaps while a reply played (A {a.stutters}, B {b.stutters}; alone {alone.stutters})",
              a.stutters == b.stutters == 0, (a.stutter_s, b.stutter_s))
        print(f"  event loop lag, alone: {lag_report(base_lags)};  two calls: {lag_report(lags)}")
        check("the event loop kept up (p99 lag under 20 ms)", np.percentile(np.array(lags) * 1000, 99) < 20)

        print("\nrecordings, the ops history and Postgres")
        folder = exotel_app.RECORDINGS_ROOT / "vobiz"
        for caller in (a, b):
            files = sorted(p.name.split("_", 1)[1] for p in folder.glob(f"*{caller.uuid}_*"))
            check(f"{caller.name}: its own in, out and timeline files",
                  files == [f"{caller.uuid}_{s}" for s in ("in.wav", "out.wav", "timeline.json")], files)
            with wave.open(str(next(folder.glob(f"*{caller.uuid}_in.wav")))) as w:
                seconds = w.getnframes() / w.getframerate()
            check(f"{caller.name}: the caller's file is their whole call ({seconds:.1f} s)", abs(seconds - CALL_S) < 1.0)
            from dashboard import recording
            stem = "vobiz/" + next(folder.glob(f"*{caller.uuid}_in.wav")).name.removesuffix("_in.wav")
            with wave.open(__import__("io").BytesIO(recording.mixed(exotel_app.RECORDINGS_ROOT, stem))) as w:
                mix = np.frombuffer(w.readframes(w.getnframes()), "<i2").astype(np.float64)
            heard = [at - caller.media_began for at in caller.first_audio_after]
            onsets = []
            for expected in heard:  # where the reply's audio starts in the mix: the first loud 20 ms
                lo = int((expected - 0.6) * RATE)
                levels = [np.sqrt(np.mean(mix[i:i + FRAME] ** 2)) for i in range(lo, lo + int(1.2 * RATE), FRAME)]
                onsets.append(round((lo + FRAME * next(i for i, v in enumerate(levels) if v > 1500)) / RATE, 2))
            check(f"{caller.name}: the mixed recording has each reply where the caller heard it "
                  f"(heard at {[round(h, 2) for h in heard]} s, in the mix at {onsets} s)",
                  all(abs(o - h) <= 0.1 for o, h in zip(onsets, heard)) and len(onsets) == 3)
        stored = call_fakes.stored_text()
        check("the ops history has both calls, each with its own words",
              a.uuid in stored and b.uuid in stored and "A2 what does it cost" in stored and "B2 how long" in stored)
        with psycopg.connect(urls.admin) as conn:
            rows = conn.execute(
                "SELECT c.provider_call_id, c.employee_version_id IS NOT NULL, c.summary,"
                " (SELECT string_agg(text, ' | ' ORDER BY n) FROM transcript_turns t WHERE t.call_id = c.id AND speaker = 'caller')"
                " FROM calls c WHERE provider_call_id IN (%s, %s) ORDER BY provider_call_id", (a.uuid, b.uuid)).fetchall()
        got = {r[0]: r[1:] for r in rows}
        check("both calls are in Postgres, each answered by its own business's version",
              got.get(a.uuid, (None,))[0] is True and got.get(b.uuid, (None,))[0] is True, got)
        a_row, b_row = got.get(a.uuid) or (None, "", ""), got.get(b.uuid) or (None, "", "")
        check("each with its own transcript", a_row[2].count("A") == 3 and "B1" not in a_row[2]
              and b_row[2].count("B") == 3 and "A1" not in b_row[2], got)
        check("A has its summary (its employee collects details, so the post-call request runs)",
              a_row[1] == "Caller A asked three things.", a_row)
        check("B has its own summary too, made from its own call only",
              b_row[1] == "Caller B asked three things.", b_row)
        print(f"  event loop stalls over 20 ms in the two-call run: {[round(s * 1000) for _, s in server.stalls]} ms"
              " (each at a call's start: the greeting is resampled on the loop; see the README)")

    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
