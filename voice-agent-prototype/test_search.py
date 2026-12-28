"""Checks for the web search tool (voice_agent/search.py) and the turns that use it. No network:
the search API, Groq and the TTS are all stand-ins.

    python test_search.py
"""

import asyncio
import json
import sys
from types import SimpleNamespace

import httpx

import os
# These calls are Telugu callers on an English-start employee: they check what is said in Telugu, so the
# call follows the caller as before 28 Dec 2026 (FOLLOW_CALLER=on). test_language checks the default.
os.environ["FOLLOW_CALLER"] = "on"
from call_fakes import LOG, FakeLLM, FakeSearch, FakeTTS, agent_call, caller_says, snippets, stored_text
from voice_agent import search
from voice_agent.config import Settings
from voice_agent.employee import default_employee
from voice_agent.llm import GroqLLM, ToolCall
from voice_agent.search import (SEARCH_TOOL, CallSearch, Snippet, TavilySearch, search_provider, tool_messages,
                                trim)
from voice_agent.style import SEARCH_FAILED, SEARCH_FILLER

failures = 0
QUERY = "weather Nellore today QUERY-MARKER"


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def web_search(query: str = QUERY, call_id: str = "call_1") -> ToolCall:
    return ToolCall(call_id, "web_search", json.dumps({"query": query}))


# ------------------------------------------------------------------ the pieces


async def limits() -> None:
    print("trimming what reaches the model")
    long = Snippet("A title", "word " * 200, "x.example")
    many = [Snippet(f"t{i}", f"text {i}", "x.example") for i in range(6)]
    check("at most three snippets", len(trim(many)) == 3)
    cut = trim([long])[0].text
    check("each cut to about 280 characters, at a word boundary", len(cut) <= search.SNIPPET_CHARS + 1
          and cut.endswith("…") and not cut[:-1].endswith("wor"), (len(cut), cut[-12:]))
    check("empty ones dropped, Tavily's [...] joins removed",
          [s.text for s in trim([Snippet("a", "  ", "x"), Snippet("b", "one [...] two", "x")])] == ["one two"])

    print("\nthe cap, per call")
    none = CallSearch(None)
    check("no provider: the tool is never offered", none.tools() is None and none.left == 0 and none.note() == "")
    capped = CallSearch(FakeSearch(snippets(5)))
    check("with one: offered", capped.tools() == [SEARCH_TOOL])
    first = await capped.run(QUERY)
    check("a search returns at most three snippets", first.ok and len(first.snippets) == 3, first)
    await capped.run(QUERY)
    check(f"after {search.SEARCHES_PER_CALL} searches the tool is no longer offered",
          capped.used == 2 and capped.tools() is None)
    check("and the model is told why", "used up for this call" in capped.note(), capped.note())
    check("another call starts with its own allowance", CallSearch(FakeSearch(snippets(1))).tools() == [SEARCH_TOOL])

    print("\nthe hard timeout, and failures")
    slow = CallSearch(FakeSearch(snippets(3), delay=2.0), timeout_s=0.2)
    began = asyncio.get_running_loop().time()
    late = await slow.run(QUERY)
    waited = asyncio.get_running_loop().time() - began
    check("a slow search is abandoned at the timeout", not late.ok and late.reason == "timeout after 0.2 s"
          and waited < 0.6, (late, waited))
    check("and still counts against the cap", slow.used == 1)
    broken = await CallSearch(FakeSearch(error=RuntimeError(f"bad request for {QUERY}"))).run(QUERY)
    check("an error is reported by type only, never its message (it can hold the query)",
          not broken.ok and broken.reason == "RuntimeError" and "Nellore" not in broken.summary(), broken.summary())
    check("no results is a failure too", (await CallSearch(FakeSearch([])).run(QUERY)).reason == "no results")
    check("so is an empty query", (await CallSearch(FakeSearch(snippets(1))).run("  ")).reason == "no query")
    check("the summary has counts and timings only", "Nellore" not in first.summary()
          and "SNIPPET" not in first.summary() and first.summary().startswith("3 result(s) in"), first.summary())

    print("\nwhat goes back to the model")
    messages = tool_messages(web_search(), first, "")
    check("the assistant's call, in OpenAI's format",
          messages[0] == {"role": "assistant", "content": None,
                          "tool_calls": [{"id": "call_1", "type": "function",
                                          "function": {"name": "web_search",
                                                       "arguments": json.dumps({"query": QUERY})}}]}, messages[0])
    check("then the tool's answer for that call", messages[1]["role"] == "tool"
          and messages[1]["tool_call_id"] == "call_1" and "SNIPPET-TEXT-3" in messages[1]["content"]
          and "SNIPPET-TEXT-4" not in messages[1]["content"])


async def tavily() -> None:
    print("\nTavily, over a mocked connection")
    seen = {}

    def answer(request: httpx.Request) -> httpx.Response:
        seen.update(method=request.method, url=str(request.url), auth=request.headers.get("authorization"),
                    body=json.loads(request.content))
        return httpx.Response(200, json={"results": [
            {"title": "Nellore weather", "url": "https://www.weather.example/nellore", "content": "Sunny, 31 C."},
            {"title": "Forecast", "url": "https://imd.example/x", "content": "Clear skies [...] light wind."}]})

    provider = TavilySearch("tavily-test", client=httpx.AsyncClient(transport=httpx.MockTransport(answer)))
    found = await provider.search("weather Nellore today", 3)
    check("POST to Tavily's search endpoint", (seen["method"], seen["url"]) == ("POST", TavilySearch.URL), seen)
    check("the key as a Bearer header, not in the body", seen["auth"] == "Bearer tavily-test"
          and "api_key" not in seen["body"])
    check("asks for three results, basic depth, India", {k: seen["body"][k] for k in
          ("query", "max_results", "search_depth", "country")} == {"query": "weather Nellore today",
          "max_results": 3, "search_depth": "basic", "country": "india"}, seen["body"])
    check("results become snippets with their site",
          found[0] == Snippet("Nellore weather", "Sunny, 31 C.", "weather.example"), found[0])
    await provider.aclose()

    refused = TavilySearch("bad", client=httpx.AsyncClient(
        transport=httpx.MockTransport(lambda r: httpx.Response(401, json={"detail": {"error": "Unauthorized"}}))))
    outcome = await CallSearch(refused).run("anything")
    check("a refused key is a failed search, reported by status", outcome.reason == "HTTP 401", outcome)
    check("no key, no provider", search_provider("") is None
          and isinstance(search_provider("tavily-test"), TavilySearch))


class _Stream:
    def __init__(self, chunks):
        self._chunks = chunks

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def __aiter__(self):
        async def gen():
            for chunk in self._chunks:
                yield chunk
        return gen()


def _chunk(content=None, calls=None, finish=None):
    delta = SimpleNamespace(content=content, tool_calls=calls)
    return SimpleNamespace(x_groq=None, choices=[SimpleNamespace(delta=delta, finish_reason=finish)])


def _piece(index, id=None, name=None, arguments=None):
    return SimpleNamespace(index=index, id=id, function=SimpleNamespace(name=name, arguments=arguments))


async def llm_tool_calls() -> None:
    print("\nGroq's streamed tool calls (llm.py), with a stand-in client")
    llm = GroqLLM("groq-test")
    sent = {}

    async def create(chunks, **kwargs):
        sent.clear()
        sent.update(kwargs)
        return _Stream(chunks)

    split = [_chunk(calls=[_piece(0, id="call_9", name="web_search", arguments='{"que')]),
             _chunk(calls=[_piece(0, arguments='ry": "weather Nell')]),
             _chunk(calls=[_piece(0, arguments='ore today"}')]),
             _chunk(finish="tool_calls")]
    llm._client.chat.completions.create = lambda **kw: create(split, **kw)
    text = [d async for d in llm.stream_reply([{"role": "user", "content": "weather?"}], tools=[SEARCH_TOOL])]
    check("the tools are sent, the model may choose", sent.get("tools") == [SEARCH_TOOL]
          and sent.get("tool_choice") == "auto")
    check("a call streamed in pieces is joined", text == [] and llm.last_tool_calls == [
        ToolCall("call_9", "web_search", '{"query": "weather Nellore today"}')], llm.last_tool_calls)
    check("its arguments parse", llm.last_tool_calls[0].args() == {"query": "weather Nellore today"})
    check("finish reason kept", llm.last_finish_reason == "tool_calls")

    whole = [_chunk(content="Let me "), _chunk(content="check."),
             _chunk(calls=[SimpleNamespace(index=None, id="c2", function=SimpleNamespace(
                 name="web_search", arguments='{"query": "x"}'))]),
             _chunk(calls=[SimpleNamespace(index=None, id=None, function=SimpleNamespace(
                 name="web_search", arguments=None))], finish="tool_calls")]
    llm._client.chat.completions.create = lambda **kw: create(whole, **kw)
    text = [d async for d in llm.stream_reply([{"role": "user", "content": "x"}], tools=[SEARCH_TOOL])]
    check("text before a call is still streamed", "".join(text) == "Let me check.")
    check("a call sent whole, with its name repeated, is not doubled",
          llm.last_tool_calls == [ToolCall("c2", "web_search", '{"query": "x"}')], llm.last_tool_calls)

    plain = [_chunk(content="Hello."), _chunk(finish="stop")]
    llm._client.chat.completions.create = lambda **kw: create(plain, **kw)
    text = [d async for d in llm.stream_reply([{"role": "user", "content": "hi"}])]
    check("without tools nothing changes: no tools sent, text only", "tools" not in sent
          and "tool_choice" not in sent and text == ["Hello."] and llm.last_tool_calls == [])
    check("bad arguments read as {}", ToolCall("x", "web_search", "{not json").args() == {})
    await llm.aclose()


# ------------------------------------------------------------------ whole turns


def requests_of(llm: FakeLLM) -> list[list[dict]]:
    return [r["messages"] for r in llm.requests]


async def turns() -> None:
    print("\na turn that searches")
    LOG.lines.clear()
    provider = FakeSearch(snippets(5), delay=0.05)
    llm = FakeLLM(web_search(), "It's sunny and thirty one degrees in Nellore today.")
    tts = FakeTTS()
    call = agent_call(llm, tts=tts, provider=provider)
    await caller_says(call, "What's the weather in Nellore today?")
    check("the caller hears the filler, then the answer", tts.texts() == [
        SEARCH_FILLER["en"], "It's sunny and thirty one degrees in Nellore today."], tts.texts())
    check("the search got the model's query, asking for three results", provider.queries == [(QUERY, 3)])
    check("the first request offered the tool", llm.requests[0]["tools"] == [SEARCH_TOOL])
    second = requests_of(llm)[1]
    check("the second request carries the call and its three snippets",
          second[-2]["tool_calls"][0]["id"] == "call_1" and second[-1]["role"] == "tool"
          and "SNIPPET-TEXT-3" in second[-1]["content"] and "SNIPPET-TEXT-4" not in second[-1]["content"])
    check("the call's memory has what the caller heard, not the snippets",
          call.conversation.messages("next")[-2]["content"]
          == f"{SEARCH_FILLER['en']} It's sunny and thirty one degrees in Nellore today."
          and "SNIPPET" not in json.dumps(call.conversation.messages("next")))
    logged = LOG.text()
    check("the log says a search ran, with counts", "web search requested (1 of 2" in logged
          and "web search: 3 result(s) in" in logged)
    check("the log never has the query or the snippets", "QUERY-MARKER" not in logged and "SNIPPET-TEXT" not in logged)
    stored = stored_text()
    check("nor does the dashboard or its database", "QUERY-MARKER" not in stored and "SNIPPET-TEXT" not in stored)
    turn = [c for c in __import__("voice_agent.ops", fromlist=["bus"]).bus.snapshot()
            if c["id"] == call.call_id][0]["turns"][-1]
    check("the dashboard marks the answer as from the search, not as invented",
          any(g.startswith("web search: 3 result(s)") for g in turn["guards"])
          and not any("unsourced" in g for g in turn["guards"]), turn["guards"])
    check("timings include the search", (turn.get("timings") or {}).get("search_ms") is not None, turn.get("timings"))

    print("\na search that times out, on a Telugu call")
    llm = FakeLLM(web_search())
    tts = FakeTTS()
    call = agent_call(llm, tts=tts, provider=FakeSearch(snippets(3), delay=2.0), timeout_s=0.2)
    began = asyncio.get_running_loop().time()
    await caller_says(call, "ఈరోజు నెల్లూరులో వాతావరణం ఎలా ఉంది?", "te-IN")
    waited = asyncio.get_running_loop().time() - began
    check("the filler, then 'I couldn't check that just now', both in Telugu",
          tts.spoken == [(SEARCH_FILLER["te"], "te"), (SEARCH_FAILED["te"], "te")], tts.spoken)
    check("within the timeout, not the search's own time", waited < 1.0, waited)
    check("no second request to Groq after a failed search", len(llm.requests) == 1)
    check("and the dashboard says why", any("timeout after 0.2 s" in g for g in [
        c for c in __import__("voice_agent.ops", fromlist=["bus"]).bus.snapshot()
        if c["id"] == call.call_id][0]["turns"][-1]["guards"]))

    print("\nthe per-call cap, across turns")
    llm = FakeLLM(web_search(call_id="a"), "Answer one.", web_search(call_id="b"), "Answer two.",
                  "I can't check that right now.")
    call = agent_call(llm, provider=FakeSearch(snippets(2)))
    for question in ("Score of the match?", "And the weather?", "And the news?"):
        await caller_says(call, question)
    offered = [r["tools"] is not None for r in llm.requests]
    check("tools offered for the first two searches, not after", offered == [True, True, True, True, False], offered)
    last = "\n".join(m.get("content") or "" for m in requests_of(llm)[-1])
    check("the third turn is told searches are used up", "WEB SEARCH: used up for this call (2 searches)" in last)
    check("a new call gets its own two", agent_call(FakeLLM(), provider=FakeSearch()).search.tools() == [SEARCH_TOOL])

    print("\nthe model speaks first, then searches")
    llm = FakeLLM(("Let me look that up.", web_search()), "It closes at nine tonight.")
    tts = FakeTTS()
    await caller_says(agent_call(llm, tts=tts, provider=FakeSearch(snippets(1))), "When does the mall close?")
    check("no filler on top of its own words", tts.texts() == ["Let me look that up.", "It closes at nine tonight."],
          tts.texts())
    check("its words go back with the call", requests_of(llm)[1][-2]["content"] == "Let me look that up.")

    print("\nthe model asks for a second search in the same turn")
    llm = FakeLLM(web_search(call_id="x"), web_search(call_id="y"))
    tts = FakeTTS()
    provider = FakeSearch(snippets(2))
    await caller_says(agent_call(llm, tts=tts, provider=provider), "Gold price today?")
    check("only one search runs per turn", len(provider.queries) == 1)
    check("and with no answer the caller hears the fallback", tts.texts() == [SEARCH_FILLER["en"], SEARCH_FAILED["en"]],
          tts.texts())

    print("\nno TAVILY_API_KEY")
    plain = default_employee(Settings(sarvam_api_key="x", groq_api_key="x", cartesia_api_key="", tts_backend="sarvam"))
    llm = FakeLLM("I can't check live weather right now.")
    call = agent_call(llm, employee=plain, provider=None)
    await caller_says(call, "What's the weather?")
    check("the tool is never offered", llm.requests[0]["tools"] is None)
    check("and the prompt has no search rules", "WEB SEARCH" not in llm.requests[0]["messages"][0]["content"])


def main() -> None:
    asyncio.run(limits())
    asyncio.run(tavily())
    asyncio.run(llm_tool_calls())
    asyncio.run(turns())
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
