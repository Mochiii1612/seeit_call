"""Stand-ins for Groq, the TTS, the search API and a Vobiz line, so whole agent turns run offline.

    from call_fakes import FakeLLM, FakeTTS, FakeSearch, agent_call, caller_says, phone_call, end_call

Used by test_search.py, test_location.py, test_clock.py, test_playback.py, test_barge_in.py and
test_barge_in_stuck.py. FakeBulbul is Sarvam's TTS websocket on 127.0.0.1, for the real
SarvamTTS client. Importing this module points the
app at fake API keys and a throwaway dashboard database before exotel_app is loaded, so a
test can neither reach a paid API nor write to data/calls.db.
"""

import asyncio
import base64
import contextlib
import json
import logging
import os
import re
import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace

import numpy as np

TMP = Path(tempfile.mkdtemp(prefix="agent_turns_"))
# Set before the app is imported: load_dotenv() never overrides what is already set.
os.environ.update({
    "SARVAM_API_KEY": "sarvam-test", "GROQ_API_KEY": "groq-test", "CARTESIA_API_KEY": "cartesia-test",
    "TTS_BACKEND": "sarvam", "TAVILY_API_KEY": "tavily-test", "OPS_DB": str(TMP / "calls.db"),
})
# Prices for the tests: the real pricing.json at the ₹5 and ₹7 a minute their sums were worked out with.
# The tests keep their own copy so a change of the real price (test_no_credit_call checks it) leaves their sums alone.
REAL_PRICING = Path(__file__).resolve().parent / "voice_agent" / "assets" / "pricing.json"
TEST_PRICING = TMP / "pricing.json"
TEST_PRICING.write_text(json.dumps({**json.loads(REAL_PRICING.read_text()),
                                    "call_per_minute_paise": {"standard": 500, "premium": 700}}))
os.environ.setdefault("PRICING_FILE", str(TEST_PRICING))

import exotel_app  # noqa: E402
from voice_agent import search, telephony, vobiz  # noqa: E402
from voice_agent.config import load_settings  # noqa: E402
from voice_agent.conversation import Conversation  # noqa: E402
from voice_agent.employee import EmployeeConfig, default_employee  # noqa: E402
from voice_agent.llm import LlmRequest, ToolCall  # noqa: E402
from voice_agent.mulaw import ulaw_to_pcm16  # noqa: E402
from voice_agent.ops import bus  # noqa: E402

exotel_app.RECORDINGS_ROOT = TMP / "recordings"


class LogLines(logging.Handler):
    """Every line the call logs, as it would reach logs/exotel_app.log."""

    def __init__(self) -> None:
        super().__init__(logging.INFO)
        self.lines: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.lines.append(record.getMessage())

    def text(self) -> str:
        return "\n".join(self.lines)


LOG = LogLines()
logging.getLogger("exotel").addHandler(LOG)
logging.getLogger("exotel").setLevel(logging.INFO)


COMPLETION_TOKENS = (592, 0, 81)  # (input, cached, output): what FakeLLM.complete is counted as


class FakeLLM:
    """Groq, scripted: each request gets the next reply. A reply is text, a ToolCall, or
    (text, ToolCall) for a model that says something and then calls a tool."""

    provider = "Fake"
    model = "fake-llm"
    max_tokens = 300

    def __init__(self, *replies, word_delay: float = 0.0) -> None:
        self.replies = list(replies)
        self.word_delay = word_delay  # seconds before each word, for a model still thinking
        self.requests: list[dict] = []
        self.last_tool_calls: list[ToolCall] = []
        self.last_finish_reason: str | None = None
        self.last_usage = None
        self.stopped_early = 0  # replies whose stream was closed before the end, as Groq's is
        # The request after the call (voice_agent/details.py): what complete() returns, or an
        # exception it raises; and the messages of each such request.
        self.completion: str | BaseException = ""
        self.completions: list[list[dict]] = []
        # As the real client notes them (llm.LlmRequest), for the call's cost: replies uncounted,
        # as a stopped stream's are; the post-call request counted (COMPLETION_TOKENS).
        self.spent: list = []

    async def stream_reply(self, messages, tools=None):
        self.requests.append({"messages": [dict(m) for m in messages], "tools": tools})
        self.last_tool_calls, self.last_finish_reason = [], None
        reply = self.replies.pop(0) if self.replies else ""
        text, call = (reply, None) if isinstance(reply, str) else (
            (reply[0], reply[1]) if isinstance(reply, tuple) else ("", reply))
        finished = False
        got: list[str] = []
        try:
            for piece in re.findall(r"\S+\s*", text):
                if self.word_delay:
                    await asyncio.sleep(self.word_delay)
                got.append(piece)
                yield piece
            finished = True
        finally:
            self.stopped_early += not finished
            self.spent.append(LlmRequest("reply", f"fake:{self.model}", tuple(str(m.get("content") or "")
                                                                            for m in messages), "".join(got)))
        if call is not None:
            self.last_tool_calls, self.last_finish_reason = [call], "tool_calls"
        else:
            self.last_finish_reason = "stop"

    async def complete(self, messages, *, max_tokens=None, temperature=None, purpose="details") -> str:
        self.completions.append([dict(m) for m in messages])
        if isinstance(self.completion, BaseException):
            raise self.completion
        self.spent.append(LlmRequest(purpose, f"fake:{self.model}", (), self.completion, *COMPLETION_TOKENS))
        return self.completion

    async def aclose(self) -> None:
        pass


class FakeTTS:
    """Records what would have been spoken, and in which language. With `chars_per_s`, speaks
    it as a tone that lasts as long as the text would take, in 0.1 s pieces; otherwise 0.1 s of
    silence, whatever the text."""

    label = "fake TTS"

    def __init__(self, chars_per_s: float | None = None) -> None:
        self.chars_per_s = chars_per_s
        self.spoken: list[tuple[str, str | None]] = []
        self.characters_sent = 0  # as SarvamTTS counts them, for the call's cost
        self.model = "fake"

    async def synthesize_stream(self, text_chunks, language=None):
        text = "".join([chunk async for chunk in text_chunks]).strip()
        self.spoken.append((text, language))
        self.characters_sent += len(text)
        if self.chars_per_s is None:
            yield b"\x00\x00" * 800  # 0.1 s of silence at 8 kHz
            return
        pcm = tone(len(text) / self.chars_per_s)
        for i in range(0, len(pcm), 1600):
            yield pcm[i:i + 1600]

    def texts(self) -> list[str]:
        return [text for text, _ in self.spoken]


class FakeBulbul:
    """A local stand-in for Sarvam's Bulbul TTS websocket (wss://api.sarvam.ai/text-to-speech/ws),
    for the real voice_agent.tts_sarvam.SarvamTTS client: point tts_sarvam.SARVAM_TTS_URL at
    `url`. It speaks the protocol that client uses: config, text, flush and ping in; audio
    messages and a final event out. Like Bulbul, it makes audio faster than real time and sends
    each piece as soon as it is made, 0.1 s of 8 kHz PCM per message, at `chars_per_s` of speech.
    It is an ordinary websockets server: it answers a close frame as soon as it reads one.

        async with FakeBulbul() as bulbul: ..."""

    def __init__(self, chars_per_s: float = 15.0, make_s_per_piece: float = 0.005, piece_s: float = 0.1) -> None:
        self.piece_bytes = int(8000 * piece_s) * 2
        self.chars_per_s = chars_per_s
        self.make_s_per_piece = make_s_per_piece  # Bulbul makes 0.1 s of audio in this long
        self.connections = 0
        self.texts: list[str] = []
        self.server = None
        self.port = 0

    async def handler(self, ws) -> None:
        self.connections += 1
        pending = ""
        with contextlib.suppress(Exception):  # the client dropping the socket ends it, as it may
            async for raw in ws:
                message = json.loads(raw)
                if message.get("type") == "text":
                    pending += message["data"]["text"]
                elif message.get("type") == "flush":
                    text, pending = pending, ""
                    self.texts.append(text.strip())
                    pcm = tone(len(text) / self.chars_per_s)
                    for i in range(0, len(pcm), self.piece_bytes):
                        await asyncio.sleep(self.make_s_per_piece)
                        await ws.send(json.dumps({"type": "audio", "data": {
                            "content_type": "audio/pcm",
                            "audio": base64.b64encode(pcm[i:i + self.piece_bytes]).decode()}}))
                    await ws.send(json.dumps({"type": "event", "data": {"event_type": "final"}}))

    async def __aenter__(self) -> "FakeBulbul":
        from websockets.asyncio.server import serve

        self.server = await serve(self.handler, "127.0.0.1", 0)
        self.port = self.server.sockets[0].getsockname()[1]
        return self

    async def __aexit__(self, *exc) -> None:
        self.server.close()
        await self.server.wait_closed()

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.port}"


class FakeSearch:
    """A search provider that answers from a list, after `delay` seconds, or raises `error`."""

    name = "fake search"

    def __init__(self, snippets=(), *, delay: float = 0.0, error: Exception | None = None) -> None:
        self.snippets = list(snippets)
        self.delay = delay
        self.error = error
        self.queries: list[tuple[str, int]] = []
        self.closed = False

    async def search(self, query: str, max_results: int):
        self.queries.append((query, max_results))
        if self.delay:
            await asyncio.sleep(self.delay)
        if self.error is not None:
            raise self.error
        return list(self.snippets)

    async def aclose(self) -> None:
        self.closed = True


def snippets(n: int) -> list[search.Snippet]:
    return [search.Snippet(f"Result {i}", f"SNIPPET-TEXT-{i} sunny, thirty one degrees.", f"site{i}.example")
            for i in range(1, n + 1)]


_calls = 0


def agent_call(llm: FakeLLM, *, tts: FakeTTS | None = None, provider=None, timeout_s: float = search.TIMEOUT_S,
               employee: EmployeeConfig | None = None, ws=None, line=None) -> "exotel_app.LoopbackCall":
    """A call in agent mode with fakes where on_start would connect to Groq and the TTS."""
    global _calls
    _calls += 1
    employee = employee or default_employee(load_settings())
    call = exotel_app.LoopbackCall(ws or SimpleNamespace(), b"", "agent", employee=employee,
                                   telephony=line or telephony.ExotelTelephony())
    call.llm, call.tts = llm, tts or FakeTTS()
    call.facts = employee.facts
    call.conversation = Conversation(system_prompt=employee.system_prompt, greeting=employee.greeting_text)
    call.search = search.CallSearch(provider, timeout_s=timeout_s)
    call.call_id = f"fake-call-{_calls}"
    call.state = "listening"
    return call


async def caller_says(call, text: str, language: str = "en-IN") -> bytes:
    """One caller turn, the way Sarvam delivers it, played to the end; returns the audio."""
    call.on_stt_event(SimpleNamespace(kind="final", text=text, language=language))
    if call._turn_task is None:
        return b""
    await call._turn_task
    name, source = call._queue.get_nowait()
    pcm = b"".join([chunk async for chunk in source])
    call.finish_turn(name)  # what the playback mark does: the exchange goes into memory
    call.state = "listening"
    return pcm


class FakeWire:
    """Vobiz's end of the stream. It plays the audio it is sent in real time, from when each
    chunk arrives (after a gap it starts again), and reports a checkpoint with playedStream
    once everything sent before it has played, as a phone line does. clearAudio drops what is
    queued, voids the checkpoints not yet reported and is answered with clearedAudio."""

    def __init__(self, *, answer_checkpoints: bool = True, clear_ack_s: float = 0.03) -> None:
        self.call = None
        self.answer_checkpoints = answer_checkpoints
        self.clear_ack_s = clear_ack_s
        self.drains_at = 0.0  # event-loop time at which everything received has played
        self.ahead: list[float] = []  # seconds of audio already queued when each chunk arrived
        self.events: list[tuple[float, str]] = []  # (event-loop time, what arrived)
        self.audio = bytearray()  # every sample received
        self.dropped_s = 0.0  # audio a clearAudio dropped before it played
        self.raced = 0  # playAudio sent after clearAudio but before clearedAudio
        self.closed = False
        self._awaiting_ack = False
        self._timers: list[asyncio.Task] = []

    @property
    def played_s(self) -> float:
        """Audio the caller has heard by now (or will have, once the queue drains)."""
        return len(self.audio) / 2 / vobiz.SAMPLE_RATE - self.dropped_s

    def playing(self) -> bool:
        return asyncio.get_running_loop().time() < self.drains_at

    def times(self, kind: str) -> list[float]:
        return [at for at, what in self.events if what == kind]

    async def send_text(self, raw: str) -> None:
        message = json.loads(raw)
        kind, now = message.get("event"), asyncio.get_running_loop().time()
        self.events.append((now, f"{kind} {message['name']}" if kind == "checkpoint" else kind))
        if kind == "playAudio":
            self.raced += self._awaiting_ack
            pcm = ulaw_to_pcm16(base64.b64decode(message["media"]["payload"]))
            self.ahead.append(max(0.0, self.drains_at - now))
            self.drains_at = max(self.drains_at, now) + len(pcm) / 2 / vobiz.SAMPLE_RATE
            self.audio.extend(pcm)
        elif kind == "checkpoint" and self.answer_checkpoints:
            self._timers.append(asyncio.create_task(self._played(message["name"], self.drains_at)))
        elif kind == "clearAudio":
            self.dropped_s += max(0.0, self.drains_at - now)
            self.drains_at = now
            for timer in self._timers:  # "pending checkpoint events will not receive acknowledgments"
                timer.cancel()
            self._timers = []
            self._awaiting_ack = True
            asyncio.create_task(self._cleared())

    async def _cleared(self) -> None:
        await asyncio.sleep(self.clear_ack_s)
        self._awaiting_ack = False
        await self.call.dispatch({"sequenceNumber": 0, "event": "clearedAudio", "streamId": "STREAM-1"})

    async def _played(self, name: str, at: float) -> None:
        await asyncio.sleep(max(0.0, at - asyncio.get_running_loop().time()))
        await self.call.dispatch({"event": "playedStream", "streamId": "STREAM-1", "name": name})

    async def close(self) -> None:
        self.closed = True


def phone_call(llm: FakeLLM | None = None, *, wire: FakeWire | None = None, **kwargs):
    """An agent call on a fake Vobiz line, as on_start leaves it (started, its sender running),
    without connecting to Sarvam, Groq or the TTS. Must be called inside a running loop.
    Returns (call, wire)."""
    wire = wire or FakeWire()
    line = telephony.VobizTelephony(vobiz.PendingCalls())
    call = agent_call(llm or FakeLLM(), ws=wire, line=line, **kwargs)
    wire.call = call
    call.info = line.parse({"event": "start", "start": {
        "callId": call.call_id, "streamId": "STREAM-1",
        "mediaFormat": {"encoding": "audio/x-mulaw", "sampleRate": vobiz.SAMPLE_RATE}}})
    call.detector = exotel_app.UtteranceDetector(call.rate)
    call.chunk_bytes = line.chunker(call.rate).chunk_bytes
    call.spawn(call._send_loop(), "sender")
    return call, wire


async def end_call(call) -> None:
    """Hang up as the app does (call.finish()), without writing the call's WAV files."""
    call.inbound.clear()
    call.outbound.clear()
    await call.finish()


def tone(seconds: float, level: int = 3000, rate: int = 8000) -> bytes:
    """A steady 440 Hz tone: stands in for speech wherever only its timing and level matter."""
    t = np.arange(int(rate * seconds)) / rate
    return np.rint(level * 1.414 * np.sin(2 * np.pi * 440 * t)).astype("<i2").tobytes()


def stored_text() -> str:
    """Everything the dashboard holds and has written to its database, as one string."""
    parts = [repr(bus.snapshot())]
    db = sqlite3.connect(os.environ["OPS_DB"])
    try:
        for (table,) in db.execute("SELECT name FROM sqlite_master WHERE type='table'"):
            parts += [repr(row) for row in db.execute(f"SELECT * FROM {table}")]
    finally:
        db.close()
    return "\n".join(parts)
