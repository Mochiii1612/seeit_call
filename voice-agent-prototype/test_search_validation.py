"""The web search request check (voice_agent/search.py check_request, Phase 2b). No network, nothing paid: the search
API, the model and the voice are stand-ins.

The model's tool request must be what SEARCH_TOOL's schema says. A refused request calls no provider, counts against
the call's two searches (as an empty query always did), is spoken as the fixed 'could not check that' line, and is
noted as skipped. A valid one - English, Telugu, Hindi, any Unicode - behaves exactly as before.

    python test_search_validation.py
"""

import asyncio
import json
import os
import sys

os.environ["FOLLOW_CALLER"] = "on"

from call_fakes import LOG, FakeLLM, FakeSearch, FakeTTS, agent_call, caller_says, snippets, stored_text  # noqa: E402
from voice_agent import action_tracking, search  # noqa: E402
from voice_agent.llm import ToolCall  # noqa: E402
from voice_agent.search import (MAX_ARGUMENT_CHARS, MAX_QUERY_CHARS, SEARCH_TOOL, TOOL_NAME, CallSearch, check_request,  # noqa: E402
                                validation_on)
from voice_agent.style import SEARCH_FAILED  # noqa: E402

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail)[:300] if detail != '' and not ok else ''}")


def args(query) -> str:
    return json.dumps({"query": query}, ensure_ascii=False)


def rules() -> None:
    print("the schema the check is held to is the registered one")
    props = SEARCH_TOOL["function"]["parameters"]
    check("one string property, query, required", props["properties"]["query"]["type"] == "string"
          and props["required"] == ["query"] and list(props["properties"]) == ["query"])

    print("\nwhat is accepted, exactly as written")
    for label, query in [
        ("English", "weather Nellore today"),
        ("Telugu", "ఈరోజు నెల్లూరులో వాతావరణం ఎలా ఉంది?"),
        ("Hindi", "आज दिल्ली में मौसम कैसा है"),
        ("Tamil with a zero-width joiner", "இன்று சென்னை வானிலை\u200d"),
        ("Telugu with a zero-width non-joiner", "తెలుగు\u200c వార్తలు"),
        ("emoji and symbols", "gold price ₹ today 🪙"),
        ("a tab and a new line inside", "match\tscore\nIndia"),
        ("exactly 2,000 characters", "a" * MAX_QUERY_CHARS),
        ("2,000 Telugu characters", "క" * MAX_QUERY_CHARS),
        ("a quote and a backslash", 'he said "hi" \\ there'),
    ]:
        got = check_request(TOOL_NAME, args(query))
        check(f"{label}", got.query == query and got.reason == "", got)
    check("white space at the ends is trimmed, nothing else changes",
          check_request(TOOL_NAME, args("  weather  Nellore \n")).query == "weather  Nellore")
    check("extra keys are ignored, as they always were",
          check_request(TOOL_NAME, json.dumps({"query": "news", "limit": 50, "x": [1]})).query == "news")
    check("a Unicode escape in the JSON text is the same query",
          check_request(TOOL_NAME, '{"query": "\\u0c28\\u0c46\\u0c32\\u0c4d\\u0c32\\u0c42\\u0c30\\u0c41 weather"}').query == "నెల్లూరు weather")

    print("\nwhat is refused, and why (the reason is fixed words, never any of the request's text)")
    cases = [
        ("an unknown tool name", ("shell", args("x")), "unknown tool"),
        ("no tool name", ("", args("x")), "unknown tool"),
        ("arguments that are not JSON", (TOOL_NAME, "{query: weather"), "arguments are not JSON"),
        ("arguments cut off mid-way", (TOOL_NAME, '{"query": "weath'), "arguments are not JSON"),
        ("arguments that are a list", (TOOL_NAME, '["weather"]'), "arguments are not an object"),
        ("arguments that are a string", (TOOL_NAME, '"weather"'), "arguments are not an object"),
        ("arguments that are null", (TOOL_NAME, "null"), "arguments are not an object"),
        ("a number", (TOOL_NAME, "42"), "arguments are not an object"),
        ("an empty object", (TOOL_NAME, "{}"), "no query"),
        ("another key instead of query", (TOOL_NAME, '{"q": "weather"}'), "no query"),
        ("a query that is a number", (TOOL_NAME, '{"query": 42}'), "query is not text"),
        ("a query that is a list", (TOOL_NAME, '{"query": ["a", "b"]}'), "query is not text"),
        ("a query that is an object", (TOOL_NAME, '{"query": {"a": 1}}'), "query is not text"),
        ("a query that is null", (TOOL_NAME, '{"query": null}'), "query is not text"),
        ("a query that is false", (TOOL_NAME, '{"query": false}'), "query is not text"),
        ("an empty query", (TOOL_NAME, args("")), "query is empty"),
        ("only spaces", (TOOL_NAME, args("   ")), "query is empty"),
        ("only tabs and new lines", (TOOL_NAME, args(" \t\n\r ")), "query is empty"),
        ("only a no-break and an ideographic space", (TOOL_NAME, args("\u00a0\u3000")), "query is empty"),
        ("2,001 characters", (TOOL_NAME, args("a" * (MAX_QUERY_CHARS + 1))), "query is too long"),
        ("2,001 Telugu characters", (TOOL_NAME, args("క" * (MAX_QUERY_CHARS + 1))), "query is too long"),
        ("a NUL", (TOOL_NAME, args("weather\x00")), "query has control characters"),
        ("a NUL written as an escape", (TOOL_NAME, '{"query": "weather\\u0000"}'), "query has control characters"),
        ("a bell", (TOOL_NAME, args("a\x07b")), "query has control characters"),
        ("an escape character", (TOOL_NAME, args("\x1b[31mred")), "query has control characters"),
        ("arguments over the size cap", (TOOL_NAME, args("a" * MAX_ARGUMENT_CHARS)), "arguments too long"),
        ("a padded-out request", (TOOL_NAME, " " * (MAX_ARGUMENT_CHARS + 1) + args("x")), "arguments too long"),
        ("arguments that are None", (TOOL_NAME, None), "no query"),
        ("very deep nesting", (TOOL_NAME, "[" * 4000 + "]" * 4000), None),  # refused either way: too deep to parse, or a list
    ]
    for label, (name, arguments), reason in cases:
        got = check_request(name, arguments)
        check(f"{label} -> {reason or 'refused'}", got.query is None and (reason is None and bool(got.reason) or got.reason == reason), got)
    secrets = ["TOP-SECRET-QUERY", "QUERY-MARKER", "https://x.example/a", "someone@example.com", "9876543210"]
    reasons = {check_request(TOOL_NAME, '{"query": "' + "x" * 3000 + s + '"}').reason for s in secrets}
    reasons |= {check_request(TOOL_NAME, "{" + s).reason for s in secrets}
    check("no reason ever contains any of the request's text", not any(s in r for r in reasons for s in secrets), reasons)

    print("\nthe switch")
    check("SEARCH_VALIDATION is on when unset or set to anything but off", validation_on({}) and validation_on({"SEARCH_VALIDATION": "1"})
          and validation_on({"SEARCH_VALIDATION": "on"}))
    check("and off for 0, off, no, false", not any(validation_on({"SEARCH_VALIDATION": v}) for v in ("0", "off", "NO", " False ")))


async def counting() -> None:
    print("\nthe per-call budget")
    provider = FakeSearch(snippets(3))
    cs = CallSearch(provider)
    outcome = await cs.refuse("query is empty")
    check("a refused request makes no search", provider.queries == [])
    check("it counts against the two a call, as an empty query always did", cs.used == 1 and cs.left == 1)
    check("and says so, with no text of the request", not outcome.ok and outcome.rejected == "query is empty"
          and outcome.reason == "request refused (query is empty)", outcome)
    await cs.refuse("no query")
    check("two refusals use the call's searches up; the tool is no longer offered", cs.left == 0 and cs.tools() is None)
    cs2 = CallSearch(provider)
    legacy = await cs2.run("")
    check("an empty query under the old reading counted the same", cs2.used == 1 and legacy.reason == "no query")
    normal = await CallSearch(FakeSearch(snippets(5))).run("weather Nellore")
    check("a valid search still returns trimmed snippets", normal.ok and len(normal.snippets) == 3, normal)


def web_search(raw: str, call_id: str = "c1") -> ToolCall:
    return ToolCall(call_id, TOOL_NAME, raw)


async def turns() -> None:
    print("\nthe real turn: valid queries are searched, refused ones are not")
    for label, query, language in [("Telugu", "ఈరోజు నెల్లూరులో వాతావరణం", "te-IN"), ("Hindi", "आज दिल्ली का मौसम", "hi-IN"),
                                   ("English", "weather Nellore today", "en-IN")]:
        provider = FakeSearch(snippets(3))
        llm = FakeLLM(web_search(args(query)), "It is sunny.")
        call = agent_call(llm, provider=provider)
        call.tracker = action_tracking.Tracker(True)
        await caller_says(call, "weather?", language)
        check(f"{label}: the query reaches the provider exactly as the model wrote it", provider.queries == [(query, 3)], provider.queries)
        check(f"{label}: one succeeded run is noted", [(r.status, r.error_category) for r in call.tracker.runs()] == [("succeeded", "")],
              call.tracker.runs())

    bad = [("not JSON", "{oops"), ("a list", "[1]"), ("an empty query", args("")), ("a number", '{"query": 7}'),
           ("2,001 characters", args("a" * 2001)), ("a NUL", '{"query": "a\\u0000"}')]
    for label, raw in bad:
        LOG.lines.clear()
        provider = FakeSearch(snippets(3))
        tts = FakeTTS()
        llm = FakeLLM(web_search(raw), "unused")
        call = agent_call(llm, tts=tts, provider=provider)
        call.tracker = action_tracking.Tracker(True)
        await caller_says(call, "weather?")
        check(f"{label}: the provider is never called", provider.queries == [])
        check(f"{label}: the caller hears the fixed line", tts.texts()[-1] == SEARCH_FAILED["en"], tts.texts())
        check(f"{label}: it used one of the call's searches", call.search.used == 1 and call.search.left == 1)
        check(f"{label}: no second request to the model", len(llm.requests) == 1)
        runs = call.tracker.runs()
        check(f"{label}: noted as skipped / validation_rejected", [(r.status, r.error_category) for r in runs]
              == [("skipped", "validation_rejected")], runs)
        check(f"{label}: nothing of the request is in the log or the run", "oops" not in LOG.text() + repr(runs) and "aaaa" not in LOG.text() + repr(runs))

    print("\nan unknown tool name")
    provider = FakeSearch(snippets(2))
    call = agent_call(FakeLLM(ToolCall("c9", "delete_everything", args("x")), "unused"), provider=provider)
    call.tracker = action_tracking.Tracker(True)
    await caller_says(call, "hello?")
    check("not searched, noted as skipped", provider.queries == [] and [r.status for r in call.tracker.runs()] == ["skipped"])

    print("\nSEARCH_VALIDATION off: the old reading comes back")
    os.environ["SEARCH_VALIDATION"] = "off"
    try:
        provider = FakeSearch(snippets(2))
        call = agent_call(FakeLLM(web_search('{"query": 7}'), "unused"), provider=provider)
        await caller_says(call, "weather?")
        check("a number became the text '7', as before", provider.queries == [("7", 3)], provider.queries)
        provider = FakeSearch(snippets(2))
        call = agent_call(FakeLLM(web_search("{oops"), "unused"), provider=provider)
        await caller_says(call, "weather?")
        check("unreadable arguments became an empty query and no search, as before", provider.queries == []
              and call.search.used == 1)
    finally:
        os.environ.pop("SEARCH_VALIDATION")
    check("and stored text never has a query", "QUERY-MARKER" not in stored_text())


def main() -> None:
    rules()
    asyncio.run(counting())
    asyncio.run(turns())
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
