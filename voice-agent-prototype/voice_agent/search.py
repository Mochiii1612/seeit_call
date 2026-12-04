"""Web search for the phone agent: one tool, any provider, hard limits.

The model may call `web_search`, an OpenAI-style function tool, for things it cannot know or
that change: news, weather, prices, scores, opening hours. The rules for when are in
SEARCH_RULES (voice_agent/employee.py); this module enforces the limits whatever the model does:

  * the tool is offered only when a provider is configured (TAVILY_API_KEY) and the call has
    searches left: SEARCHES_PER_CALL, counted per call, failures included;
  * a hard timeout of TIMEOUT_S, after which the caller hears SEARCH_FAILED (voice_agent/style.py);
  * at most MAX_SNIPPETS snippets of SNIPPET_CHARS each reach the model, to protect Groq's
    token limits.

Nothing here logs a query, a snippet or an error message: a query can name the caller's city
(voice_agent/location.py). Only counts, timings and error types are reported.

The provider sits behind SearchProvider, so another search API is one new class, and the tool
call format is OpenAI's, so another LLM provider that speaks it needs no change here.
"""

from __future__ import annotations

import asyncio
import re
import time
from collections.abc import Awaitable
from dataclasses import dataclass, field
from typing import Protocol
from urllib.parse import urlparse

import httpx

TOOL_NAME = "web_search"
TIMEOUT_S = 3.0
MAX_SNIPPETS = 3
SNIPPET_CHARS = 280
SEARCHES_PER_CALL = 2

SEARCH_TOOL = {
    "type": "function",
    "function": {
        "name": TOOL_NAME,
        "description": ("Search the web for live or changing information: news, weather, prices, "
                        "scores, opening hours. Not for chit-chat, general knowledge, the time or "
                        "date, or questions about the business you work for."),
        "parameters": {
            "type": "object",
            "properties": {
                "query": {"type": "string",
                          "description": "A short search query, with the city if it matters, "
                                         "e.g. 'weather Nellore today'."},
            },
            "required": ["query"],
        },
    },
}


@dataclass(frozen=True)
class Snippet:
    title: str
    text: str
    source: str  # the site it came from, e.g. "imd.gov.in"


class SearchProvider(Protocol):
    name: str

    async def search(self, query: str, max_results: int) -> list[Snippet]: ...

    async def aclose(self) -> None: ...


class TavilySearch:
    """Tavily's search API (https://docs.tavily.com), over plain HTTP."""

    name = "Tavily"
    URL = "https://api.tavily.com/search"

    def __init__(self, api_key: str, *, client: httpx.AsyncClient | None = None) -> None:
        self._key = api_key
        self._client = client or httpx.AsyncClient(timeout=TIMEOUT_S)

    async def search(self, query: str, max_results: int) -> list[Snippet]:
        response = await self._client.post(
            self.URL,
            headers={"Authorization": f"Bearer {self._key}"},
            # basic: 1 credit, Tavily's balanced default. "fast" (also 1 credit, lower latency)
            # is worth measuring from the server once there is a key.
            json={"query": query, "search_depth": "basic", "topic": "general", "country": "india",
                  "max_results": max_results, "chunks_per_source": 1, "include_answer": False,
                  "include_raw_content": False, "include_images": False},
        )
        response.raise_for_status()
        return [Snippet(title=str(r.get("title") or ""), text=str(r.get("content") or ""),
                        source=urlparse(str(r.get("url") or "")).netloc.removeprefix("www."))
                for r in response.json().get("results") or []]

    async def aclose(self) -> None:
        await self._client.aclose()


def search_provider(api_key: str) -> SearchProvider | None:
    """The configured provider, or None (no key): then the tool is never offered."""
    return TavilySearch(api_key) if api_key else None


@dataclass
class SearchOutcome:
    ok: bool
    ms: float
    snippets: list[Snippet] = field(default_factory=list)
    reason: str = ""  # why it failed: "timeout after 3 s", "HTTPStatusError 401", "no results"

    def summary(self) -> str:
        """For the log and the dashboard: counts and timings, never the query or the text."""
        if self.ok:
            return f"{len(self.snippets)} result(s) in {self.ms:.0f} ms"
        return f"failed ({self.reason}) after {self.ms:.0f} ms"


def trim(snippets: list[Snippet], limit: int = MAX_SNIPPETS, chars: int = SNIPPET_CHARS) -> list[Snippet]:
    """At most `limit` non-empty snippets, each cut to about `chars` at a word boundary."""
    kept = []
    for s in snippets:
        text = re.sub(r"\s+", " ", s.text.replace("[...]", " ")).strip()
        if not text:
            continue
        if len(text) > chars:
            text = text[:chars].rsplit(" ", 1)[0].rstrip(",;:") + "…"
        kept.append(Snippet(s.title.strip()[:100], text, s.source))
        if len(kept) == limit:
            break
    return kept


class CallSearch:
    """One call's web searching: the cap, the timeout and the trimming."""

    def __init__(self, provider: SearchProvider | None, *, limit: int = SEARCHES_PER_CALL,
                 timeout_s: float = TIMEOUT_S) -> None:
        self.provider = provider
        self.limit = limit
        self.timeout_s = timeout_s
        self.used = 0

    @property
    def configured(self) -> bool:
        return self.provider is not None

    @property
    def left(self) -> int:
        return max(0, self.limit - self.used) if self.configured else 0

    def tools(self) -> list[dict] | None:
        """The tool list for the next request, or None when no search may be made."""
        return [SEARCH_TOOL] if self.left else None

    def note(self) -> str:
        """The per-turn note once this call's searches are used up; "" otherwise."""
        if self.configured and not self.left:
            return (f"WEB SEARCH: used up for this call ({self.limit} searches). If the caller "
                    f"asks for live information, say you can't check it right now.")
        return ""

    def run(self, query: str) -> Awaitable[SearchOutcome]:
        """Start one search. It counts against the cap from this moment, whatever happens."""
        self.used += 1
        return self._run(query)

    async def _run(self, query: str) -> SearchOutcome:
        began = time.monotonic()

        def elapsed() -> float:
            return (time.monotonic() - began) * 1000

        if self.provider is None:
            return SearchOutcome(False, 0.0, reason="no search provider")
        if not query.strip():
            return SearchOutcome(False, 0.0, reason="no query")
        try:
            found = await asyncio.wait_for(self.provider.search(query.strip(), MAX_SNIPPETS), self.timeout_s)
        except TimeoutError:
            return SearchOutcome(False, elapsed(), reason=f"timeout after {self.timeout_s:g} s")
        except httpx.HTTPStatusError as exc:
            return SearchOutcome(False, elapsed(), reason=f"HTTP {exc.response.status_code}")
        except Exception as exc:  # noqa: BLE001 - any failure is spoken as "couldn't check"
            return SearchOutcome(False, elapsed(), reason=type(exc).__name__)
        snippets = trim(found)
        if not snippets:
            return SearchOutcome(False, elapsed(), reason="no results")
        return SearchOutcome(True, elapsed(), snippets)

    async def aclose(self) -> None:
        if self.provider is not None:
            await self.provider.aclose()


def tool_result(outcome: SearchOutcome) -> str:
    """What the model reads as the tool's answer."""
    lines = ["Web search results, fetched just now:"]
    for n, s in enumerate(outcome.snippets, 1):
        lines.append(f"{n}. {s.title} ({s.source}): {s.text}")
    lines.append("Answer the caller from these in one or two short spoken sentences, in their "
                 "language. If they do not answer the question, say you couldn't find it.")
    return "\n".join(lines)


def tool_messages(call, outcome: SearchOutcome, said_before: str = "") -> list[dict]:
    """The assistant's tool call and the tool's answer, in OpenAI's chat format, to send back
    with the next request. `call` is a voice_agent.llm.ToolCall."""
    return [
        {"role": "assistant", "content": said_before or None,
         "tool_calls": [{"id": call.id, "type": "function",
                         "function": {"name": call.name, "arguments": call.arguments}}]},
        {"role": "tool", "tool_call_id": call.id, "content": tool_result(outcome)},
    ]
