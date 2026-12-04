"""Stand-ins for Groq, the TTS and the search API, so whole agent turns run offline.

    from call_fakes import FakeLLM, FakeTTS, FakeSearch, agent_call, caller_says

Used by test_search.py, test_location.py and test_clock.py. Importing this module points the
app at fake API keys and a throwaway dashboard database before exotel_app is loaded, so a
test can neither reach a paid API nor write to data/calls.db.
"""

import asyncio
import logging
import os
import re
import sqlite3
import tempfile
from pathlib import Path
from types import SimpleNamespace

TMP = Path(tempfile.mkdtemp(prefix="agent_turns_"))
# Set before the app is imported: load_dotenv() never overrides what is already set.
os.environ.update({
    "SARVAM_API_KEY": "sarvam-test", "GROQ_API_KEY": "groq-test", "CARTESIA_API_KEY": "cartesia-test",
    "TTS_BACKEND": "sarvam", "TAVILY_API_KEY": "tavily-test", "OPS_DB": str(TMP / "calls.db"),
})

import exotel_app  # noqa: E402
from voice_agent import search, telephony  # noqa: E402
from voice_agent.config import load_settings  # noqa: E402
from voice_agent.conversation import Conversation  # noqa: E402
from voice_agent.employee import EmployeeConfig, default_employee  # noqa: E402
from voice_agent.llm import ToolCall  # noqa: E402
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
               employee: EmployeeConfig | None = None) -> "exotel_app.LoopbackCall":
    """A call in agent mode with fakes where on_start would connect to Groq and the TTS."""
    global _calls
    _calls += 1
    employee = employee or default_employee(load_settings())
    call = exotel_app.LoopbackCall(SimpleNamespace(), b"", "agent", employee=employee,
                                   telephony=telephony.ExotelTelephony())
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
