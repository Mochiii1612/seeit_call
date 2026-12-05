"""Stand-ins for Groq, the TTS, the search API and a Vobiz line, so whole agent turns run offline.

    from call_fakes import FakeLLM, FakeTTS, FakeSearch, agent_call, caller_says, phone_call, end_call

Used by test_search.py, test_location.py, test_clock.py and test_playback.py. Importing this module points the
app at fake API keys and a throwaway dashboard database before exotel_app is loaded, so a
test can neither reach a paid API nor write to data/calls.db.
"""

import asyncio
import base64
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

import exotel_app  # noqa: E402
from voice_agent import search, telephony, vobiz  # noqa: E402
from voice_agent.config import load_settings  # noqa: E402
from voice_agent.conversation import Conversation  # noqa: E402
from voice_agent.employee import EmployeeConfig, default_employee  # noqa: E402
from voice_agent.llm import ToolCall  # noqa: E402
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


class FakeLLM:
    """Groq, scripted: each request gets the next reply. A reply is text, a ToolCall, or
    (text, ToolCall) for a model that says something and then calls a tool."""

    model = "fake-llm"
    max_tokens = 300

    def __init__(self, *replies) -> None:
        self.replies = list(replies)
        self.requests: list[dict] = []
        self.last_tool_calls: list[ToolCall] = []
        self.last_finish_reason: str | None = None
        self.last_usage = None

    async def stream_reply(self, messages, tools=None):
        self.requests.append({"messages": [dict(m) for m in messages], "tools": tools})
        self.last_tool_calls, self.last_finish_reason = [], None
        reply = self.replies.pop(0) if self.replies else ""
        text, call = (reply, None) if isinstance(reply, str) else (
            (reply[0], reply[1]) if isinstance(reply, tuple) else ("", reply))
        for piece in re.findall(r"\S+\s*", text):
            yield piece
        if call is not None:
            self.last_tool_calls, self.last_finish_reason = [call], "tool_calls"
        else:
            self.last_finish_reason = "stop"

    async def aclose(self) -> None:
        pass


class FakeTTS:
    """Records what would have been spoken, and in which language."""

    label = "fake TTS"

    def __init__(self) -> None:
        self.spoken: list[tuple[str, str | None]] = []

    async def synthesize_stream(self, text_chunks, language=None):
        text = "".join([chunk async for chunk in text_chunks]).strip()
        self.spoken.append((text, language))
        yield b"\x00\x00" * 800  # 0.1 s of silence at 8 kHz

    def texts(self) -> list[str]:
        return [text for text, _ in self.spoken]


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
    call.conversation = Conversation(system_prompt=employee.system_prompt)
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
    once everything sent before it has played, as a phone line does."""

    def __init__(self, *, answer_checkpoints: bool = True) -> None:
        self.call = None
        self.answer_checkpoints = answer_checkpoints
        self.drains_at = 0.0  # event-loop time at which everything received has played
        self.ahead: list[float] = []  # seconds of audio already queued when each chunk arrived
        self.events: list[tuple[float, str]] = []  # (event-loop time, what arrived)
        self.audio = bytearray()  # every sample received
        self.closed = False
        self._timers: list[asyncio.Task] = []

    async def send_text(self, raw: str) -> None:
        message = json.loads(raw)
        kind, now = message.get("event"), asyncio.get_running_loop().time()
        self.events.append((now, f"{kind} {message['name']}" if kind == "checkpoint" else kind))
        if kind == "playAudio":
            pcm = ulaw_to_pcm16(base64.b64decode(message["media"]["payload"]))
            self.ahead.append(max(0.0, self.drains_at - now))
            self.drains_at = max(self.drains_at, now) + len(pcm) / 2 / vobiz.SAMPLE_RATE
            self.audio.extend(pcm)
        elif kind == "checkpoint" and self.answer_checkpoints:
            self._timers.append(asyncio.create_task(self._played(message["name"], self.drains_at)))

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
