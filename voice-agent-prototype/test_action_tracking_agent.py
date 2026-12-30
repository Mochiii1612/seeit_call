"""Action tracking on the phone agent (voice_agent/action_tracking.py, Phase 2b), with fakes for the model, the voice,
the search provider and the phone line: nothing paid, no network. The database parts need the laptop's Postgres
(dev/compose.yaml) and use their own throwaway database.

What it proves: every id it may report is in the capability registry; every status is the handler's actual outcome;
nothing sensitive reaches a run, the log or the database, whatever the input; a handler is never run a second time
because of tracking; with the flag off the agent does exactly what it did; and what tracking costs, on the call path
and after the call's record, measured separately.

    python test_action_tracking_agent.py
"""

import asyncio
import json
import os
import statistics
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace

os.environ["FOLLOW_CALLER"] = "on"

from call_fakes import LOG, FakeLLM, FakeSearch, FakeTTS, agent_call, caller_says, end_call, phone_call, snippets, stored_text  # noqa: E402

import httpx  # noqa: E402
import psycopg  # noqa: E402

import exotel_app  # noqa: E402
from dashboard import import_employee  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from test_employee_import import example_employee  # noqa: E402
from voice_agent import action_tracking as at  # noqa: E402
from voice_agent import call_records, failures  # noqa: E402
from voice_agent.call_records import CallWriter  # noqa: E402
from voice_agent.config import load_settings  # noqa: E402
from voice_agent.employee import load_employee  # noqa: E402
from voice_agent.llm import ToolCall  # noqa: E402
from voice_agent.ops import bus  # noqa: E402
from voice_agent.search import TOOL_NAME, CallSearch  # noqa: E402
from voice_agent.style import SEARCH_FAILED  # noqa: E402

failures_n = 0
NUMBER = "+918000000001"
PLANTED = ["PLANTED-QUERY-XYZ", "PLANTED-SNIPPET", "9876543210", "planted@example.com", "https://planted.example/path",
           "sk-PLANTEDKEY123", "PLANTED-PROVIDER-MESSAGE", "Bearer PLANTEDTOKEN"]


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures_n
    failures_n += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:500]}" if detail != "" and not ok else ""))


async def says(call, llm, text: str) -> None:
    """The caller says `text`; returns once the reply has played (as the real sender would play it)."""
    asked = len(llm.requests)
    call.on_stt_event(SimpleNamespace(kind="final", text=text, language="en-IN"))
    deadline = time.monotonic() + 10
    while not (len(llm.requests) > asked and call.state == "listening" and (call._turn_task is None or call._turn_task.done())):
        assert time.monotonic() < deadline, "the reply never finished"
        await asyncio.sleep(0.01)


def on(call):
    call.tracker = at.Tracker(True)
    return call


def web_search(query: str = "weather PLANTED-QUERY-XYZ", call_id: str = "c1") -> ToolCall:
    return ToolCall(call_id, TOOL_NAME, json.dumps({"query": query}))


def shape(call) -> list[tuple]:
    return [(r.capability_id, r.status, r.error_category) for r in call.tracker.runs()]


# ------------------------------------------------------------------ the pieces


def pieces() -> None:
    print("the ids it may report are the registry's")
    from voice_agent.capabilities import REGISTRY
    check("every tracked id is a capability in the Phase 2a registry", all(c in REGISTRY for c in at.TRACKED) and not at.registry_check())
    check("and each is the kind that runs inside a call or right after it",
          {REGISTRY[c].category for c in at.TRACKED} == {"model_tool", "agent_action", "post_call_action"})
    keep = at.registry_check
    at.registry_check = lambda: ["x is not in the capability registry"]
    at.registry_ok.cache_clear()
    check("a registry that disagrees switches tracking off, whatever the flag says",
          not at.tracking_active({"ACTION_TRACKING": "1"}))
    at.registry_check = lambda: (_ for _ in ()).throw(RuntimeError("broken"))
    at.registry_ok.cache_clear()
    check("a registry that cannot be loaded does too, without raising", not at.tracking_active({"ACTION_TRACKING": "1"}))
    at.registry_check = keep
    at.registry_ok.cache_clear()
    check("the flag: off unless 1, on, yes or true", not at.action_tracking_on({}) and not at.action_tracking_on({"ACTION_TRACKING": "0"})
          and all(at.action_tracking_on({"ACTION_TRACKING": v}) for v in ("1", "on", "YES", " true ")))
    check("and on with a registry that agrees", at.tracking_active({"ACTION_TRACKING": "1"}))

    print("\nthe tracker only appends, and never raises")
    t = at.Tracker(False)
    check("off: nothing is kept", not t.note(at.WEB_SEARCH, "succeeded", time.time(), 5, key="k") and t.runs() == ())
    t = at.Tracker(True)
    check("on: a finished action is kept", t.note(at.WEB_SEARCH, "succeeded", time.time(), 5, summary="2 result(s)", key="k1"))
    check("an id that is not tracked is dropped", not t.note("agent.silence_nudge", "succeeded", time.time(), key="k") and t.dropped == 1)
    check("an unknown status is dropped", not t.note(at.WEB_SEARCH, "running", time.time(), key="k2"))
    check("a failure with no category is dropped", not t.note(at.WEB_SEARCH, "failed", time.time(), key="k3"))
    check("a success with a category is dropped", not t.note(at.WEB_SEARCH, "succeeded", time.time(), category="timeout", key="k4"))
    check("a category outside the list is dropped", not t.note(at.WEB_SEARCH, "failed", time.time(), category="oops", key="k5"))
    check("a key outside the allowed characters is dropped", not t.note(at.WEB_SEARCH, "succeeded", time.time(), key="a b"))
    check("the same run twice is kept once", not t.note(at.WEB_SEARCH, "succeeded", time.time(), 5, summary="2 result(s)", key="k1")
          and len(t.runs()) == 1)
    for garbage in (None, object(), float("nan"), "x" * 10**6, {}, [1]):
        try:
            t.note(at.WEB_SEARCH, garbage, garbage, garbage, category=garbage, summary=garbage, detail=garbage, turn=garbage, key=garbage)
            ok = True
        except Exception:  # noqa: BLE001
            ok = False
        check(f"garbage in every argument ({type(garbage).__name__}) does not raise", ok)
    full = at.Tracker(True)
    for i in range(at.MAX_RUNS_PER_CALL + 10):
        full.note(at.WEB_SEARCH, "succeeded", time.time(), 1, key=f"k{i}")
    check(f"at most {at.MAX_RUNS_PER_CALL} a call, the rest counted", len(full.runs()) == at.MAX_RUNS_PER_CALL and full.dropped == 10)
    check("a duration is held to the table's range", at.Tracker(True).note(at.WEB_SEARCH, "succeeded", 1.0, 10**12, key="k")
          and at.ActionRun(at.WEB_SEARCH, "succeeded", 1.0, 1).finished_at > 1.0)

    print("\nwhat a sentence may hold")
    for text in PLANTED[2:6] + ["the TOKEN", "API key"]:
        check(f"{text[:24]!r} is dropped whole", at.clean(text, 200) == "")
    check("counts, timings and status codes pass", at.clean("HTTP 429 after 123456 ms; 3 result(s)", 200) == "HTTP 429 after 123456 ms; 3 result(s)")
    check("white space is tidied and the length cut", at.clean("  a\n\tb  ", 200) == "a b" and len(at.clean("a" * 300, 50)) == 50)
    check("an exception is named by its class, if that is plain", at.class_name(ValueError("PLANTED-PROVIDER-MESSAGE")) == "ValueError"
          and "PLANTED" not in at.class_name(ValueError("PLANTED-PROVIDER-MESSAGE")))
    class TokenExpired(Exception):
        pass
    check("a class whose own name looks secret is not named", at.class_name(TokenExpired("x")) == "an error")

    print("\nwhat a search outcome becomes (from the handler's own outcome)")
    from voice_agent.search import SearchOutcome
    cases = [
        (SearchOutcome(True, 12.0, snippets(3)), ("succeeded", "")),
        (SearchOutcome(False, 0.0, reason="no search provider"), ("skipped", "no_provider")),
        (SearchOutcome(False, 0.0, reason="no query"), ("skipped", "validation_rejected")),
        (SearchOutcome(False, 0.0, reason="request refused (query is empty)", rejected="query is empty"), ("skipped", "validation_rejected")),
        (SearchOutcome(False, 3000.0, reason="timeout after 3 s"), ("timed_out", "timeout")),
        (SearchOutcome(False, 80.0, reason="HTTP 429"), ("failed", "provider_error")),
        (SearchOutcome(False, 80.0, reason="no results"), ("failed", "no_results")),
        (SearchOutcome(False, 80.0, reason="ConnectError"), ("failed", "provider_error")),
        (SearchOutcome(False, 80.0, reason="PLANTED-PROVIDER-MESSAGE with spaces"), ("failed", "provider_error")),
        (None, ("cancelled", "caller_interrupted")),
    ]
    for outcome, want in cases:
        status, category, summary, detail = at.search_result(outcome)
        run_ok = at.valid(at.ActionRun(at.WEB_SEARCH, status, 1.0, 5, category, at.clean(summary, 200), at.clean(detail, 500), 1, "search:1:1"))
        label = "a cut-off search" if outcome is None else outcome.reason or "a search with results"
        check(f"{label[:40]} -> {want}, in a form the table takes", (status, category) == want and run_ok
              and "PLANTED" not in summary + detail, (status, category, summary, detail))


# ------------------------------------------------------------------ the real turn


async def searches() -> None:
    print("\nthe statuses of a web search are what the handler did")
    scenarios = [
        ("results", FakeSearch(snippets(3)), 0.5, ("succeeded", "")),
        ("nothing found", FakeSearch([]), 0.5, ("failed", "no_results")),
        ("too slow", FakeSearch(snippets(3), delay=2.0), 0.2, ("timed_out", "timeout")),
        ("HTTP 429", FakeSearch(error=httpx.HTTPStatusError("PLANTED-PROVIDER-MESSAGE", request=httpx.Request("POST", "https://planted.example/x"),
                                                            response=httpx.Response(429))), 0.5, ("failed", "provider_error")),
        ("a connection error", FakeSearch(error=httpx.ConnectError("PLANTED-PROVIDER-MESSAGE 9876543210")), 0.5, ("failed", "provider_error")),
        ("a plain exception", FakeSearch(error=RuntimeError("sk-PLANTEDKEY123 planted@example.com")), 0.5, ("failed", "provider_error")),
    ]
    for label, provider, timeout, want in scenarios:
        LOG.lines.clear()
        llm = FakeLLM(web_search(), "It is sunny.")
        call = on(agent_call(llm, provider=provider, timeout_s=timeout))
        await caller_says(call, "What's the weather?")
        runs = call.tracker.runs()
        check(f"{label}: one run, {want}", len(runs) == 1 and (runs[0].status, runs[0].error_category) == want and
              (runs[0].status == "succeeded") == (runs[0].error_category == ""), shape(call))
        check(f"{label}: the handler ran once, whatever tracking did", len(provider.queries) == 1 and len(llm.requests) in (1, 2))
        text = repr(runs) + LOG.text()
        check(f"{label}: nothing planted is in the run or the log", not any(p in text for p in PLANTED), [p for p in PLANTED if p in text])
        check(f"{label}: turn 1 and a key of the call", runs[0].turn_no == 1 and runs[0].dedupe_key == "search:1:1", runs)

    print("\nno search provider (the request is answered, not searched)")
    llm = FakeLLM(web_search(), "unused")
    call = on(agent_call(llm, provider=None))
    gen = call.search_and_answer(web_search(), [], "en", {}, lambda m: None, [], [], [])
    try:
        async for _ in gen:
            pass
    except Exception:  # noqa: BLE001 - the answer needs a model reply here; only the search's outcome matters
        pass
    check("skipped / no_provider", shape(call) == [("model.web_search", "skipped", "no_provider")], shape(call))

    print("\nthe caller speaks before the search finishes")
    provider = FakeSearch(snippets(3), delay=5.0)
    call = on(agent_call(FakeLLM(web_search(), "unused"), provider=provider, timeout_s=10.0))
    call.on_stt_event(SimpleNamespace(kind="final", text="What is the weather in Nellore today?", language="en-IN"))
    await call._turn_task
    _, source = call._queue.get_nowait()

    async def play():
        async for _ in source:
            pass
    playing = asyncio.create_task(play())
    deadline = time.monotonic() + 5
    while not provider.queries and time.monotonic() < deadline:
        await asyncio.sleep(0.01)
    playing.cancel()  # the caller spoke: the reply's audio is stopped where it is
    await asyncio.gather(playing, return_exceptions=True)
    await asyncio.sleep(0.1)
    check("cancelled / caller_interrupted, and the search itself ran once", shape(call) == [("model.web_search", "cancelled", "caller_interrupted")]
          and len(provider.queries) == 1, (shape(call), provider.queries))

    print("\ntwo searches in one call, a third refused by the budget")
    llm = FakeLLM(web_search(call_id="a"), "One.", web_search(call_id="b"), "Two.", "I can't check that right now.")
    provider = FakeSearch(snippets(2))
    call = on(agent_call(llm, provider=provider))
    for q in ("score?", "weather?", "news?"):
        await caller_says(call, q)
    check("two runs, with their own keys and turns", [(r.dedupe_key, r.turn_no) for r in call.tracker.runs()] == [("search:1:1", 1), ("search:2:2", 2)],
          call.tracker.runs())

    print("\nthe agent's reply never depends on tracking")
    plain = FakeLLM(web_search(), "It is sunny.")
    tts_plain = FakeTTS()
    off = agent_call(plain, tts=tts_plain, provider=FakeSearch(snippets(3)))
    await caller_says(off, "weather?")
    tracked = FakeLLM(web_search(), "It is sunny.")
    tts_tracked = FakeTTS()
    on_call = on(agent_call(tracked, tts=tts_tracked, provider=FakeSearch(snippets(3))))
    await caller_says(on_call, "weather?")
    check("with the flag off nothing is noted", off.tracker.runs() == () and not off.tracker.enabled)
    check("on or off, the caller hears exactly the same and the model is asked exactly the same",
          tts_plain.texts() == tts_tracked.texts() and [r["tools"] for r in plain.requests] == [r["tools"] for r in tracked.requests]
          and len(plain.requests) == len(tracked.requests))
    broken = on(agent_call(FakeLLM(web_search(), "It is sunny."), tts=FakeTTS(), provider=FakeSearch(snippets(3))))
    broken.tracker.search = lambda *a, **k: (_ for _ in ()).throw(RuntimeError("tracker bug"))
    tts = FakeTTS()
    broken.tts = tts
    await caller_says(broken, "weather?")
    check("a tracker that raises changes nothing the caller hears", tts.texts() == tts_plain.texts(), tts.texts())


# ------------------------------------------------------------------ the other actions


async def others() -> None:
    print("\nthe goal checklist: one run for the call, from its refreshes")
    from voice_agent.goals import Checklist
    employee = load_employee(load_settings(), "examplesolar")
    llm = FakeLLM("Hello.")
    llm.completion = json.dumps({"name": "Asha", "locality": None})
    call = on(agent_call(llm, employee=employee))
    call.checklist = Checklist(employee.details)
    await call.refresh_checklist({"id": "x", "turns": [{"transcript": "my name is Asha from Old Town", "reply": ""}], "caller": "", "started": time.time()})
    call.tracker.close_goals()
    check("every refresh worked: succeeded, with how many", shape(call) == [("agent.goals_refresh", "succeeded", "")]
          and call.tracker.runs()[0].result_summary == "1 of 1 refresh(es) worked", call.tracker.runs())
    llm.completion = "not json at all PLANTED-PROVIDER-MESSAGE"
    call.checklist.running = False
    await call.refresh_checklist({"id": "x", "turns": [{"transcript": "hello there friend", "reply": ""}], "caller": "", "started": time.time()})
    call2 = on(agent_call(llm, employee=employee))
    call2.checklist = Checklist(employee.details)
    await call2.refresh_checklist({"id": "x", "turns": [{"transcript": "hello there friend", "reply": ""}], "caller": "", "started": time.time()})
    call2.tracker.close_goals()
    check("a refresh that came back unusable: failed / not_completed", shape(call2) == [("agent.goals_refresh", "failed", "not_completed")]
          and "PLANTED" not in repr(call2.tracker.runs()), call2.tracker.runs())
    call.tracker.close_goals()
    check("closing twice adds nothing", len(call.tracker.runs()) == 1)
    slow = FakeLLM("Hello.")

    async def hang(*a, **k):
        await asyncio.sleep(30)
    slow.complete = hang
    call3 = on(agent_call(slow, employee=employee))
    call3.checklist = Checklist(employee.details)
    task = asyncio.create_task(call3.refresh_checklist({"id": "x", "turns": [{"transcript": "hello there friend", "reply": ""}], "caller": "", "started": time.time()}))
    await asyncio.sleep(0.1)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    call3.tracker.close_goals()
    check("a refresh cut off when the call ended: cancelled", shape(call3) == [("agent.goals_refresh", "cancelled", "not_completed")], shape(call3))
    check("no refresh at all: no run", on(agent_call(FakeLLM())).tracker.close_goals() is None)

    print("\na paid service stops serving the call")
    call, wire = phone_call(FakeLLM("Hi."), employee=employee)
    on(call)
    call.provider_failed(failures.Failure("Sarvam", failures.CREDIT, "the voice", "PLANTED-PROVIDER-MESSAGE sk-PLANTEDKEY123"))
    runs = call.tracker.runs()
    check("failed / provider_error: only the kind of service is kept, never the provider's message",
          shape(call) == [("agent.provider_failure_exit", "failed", "provider_error")] and "the voice" in runs[0].result_summary
          and not any(p in repr(runs) for p in PLANTED), runs)
    call.provider_failed(failures.Failure("Groq", failures.KEY, "the LLM", "again"))
    check("once per call, as the exit itself", len(call.tracker.runs()) == 1)
    for task in call._tasks:
        task.cancel()

    print("\nthe busy and closed lines")
    for name, method, cap in (("busy", "answer_busy", at.BUSY), ("closed", "answer_closed", at.CLOSED)):
        call, wire = phone_call(FakeLLM("Hi."), employee=employee)
        on(call)
        bus.call_started(call.call_id, source="vobiz (agent)", caller="9800000009", callee="918000000001")
        getattr(call, method)()
        got = shape(call)
        played = call._hang_up_after == name
        check(f"{name}: {'succeeded, the line was started' if played else 'failed / no_clip, there was none'}",
              got == [(cap, "succeeded", "")] if played else got == [(cap, "failed", "no_clip")], (got, call._hang_up_after))
        for task in call._tasks:
            task.cancel()


# ------------------------------------------------------------------ a whole call, into Postgres


async def whole_calls(urls, employee) -> None:
    print("\na whole call, CALLS_TO_PG=1 and ACTION_TRACKING=1, into Postgres")
    os.environ["ACTION_TRACKING"] = "1"
    try:
        writer = CallWriter(urls.agent)
        writer.start()
        llm = FakeLLM(web_search(), "It is sunny in Sampletown.", "Thank you, the team will call you back.")
        llm.completion = json.dumps({"name": "Asha", "locality": "Old Town", "callback_time": None, "monthly_bill": "2500",
                                     "roof_type": None, "ownership": None, "subsidy_interest": "yes",
                                     "summary": "Wants rooftop solar; asked for a call back.", "outcome": "call_back"})
        provider = FakeSearch(snippets(3))
        call, wire = phone_call(llm, employee=employee, provider=provider)
        call.records = writer
        call.tracker = at.Tracker(True)
        call.checklist = None
        bus.call_started(call.call_id, source="vobiz (agent)", caller="9800000002", callee="918000000001")
        await says(call, llm, "What is the weather today? You can call me on 9876543210.")
        await says(call, llm, "My name is Asha from Old Town, please call me back.")
        call.inbound.extend(b"\x00\x00" * 8000)
        call.write_recordings()
        call.outbound.clear()
        call.inbound.clear()
        await call.finish()
        await writer.stop()
        check("the handler ran once", len(provider.queries) == 1, provider.queries)
        with psycopg.connect(urls.admin) as conn:
            got = conn.execute("SELECT a.capability_id, a.status, a.error_category, a.turn_no FROM action_runs a JOIN calls c ON c.id = a.call_id"
                               " WHERE c.provider_call_id = %s ORDER BY a.capability_id", (call.call_id,)).fetchall()
            n_calls = conn.execute("SELECT count(*) FROM calls WHERE provider_call_id = %s", (call.call_id,)).fetchone()[0]
            dump = repr(conn.execute("SELECT * FROM action_runs").fetchall())
        check("in Postgres: the search, the notes, the recordings and the record itself",
              got == [("model.web_search", "succeeded", None, 1), ("postcall.call_record", "succeeded", None, None),
                      ("postcall.extract_details", "succeeded", None, None), ("postcall.recordings", "succeeded", None, None)], got)
        check("the call is there once", n_calls == 1)
        check("nothing planted: not in the table (the model's query, the snippets, a number the caller said)",
              not any(p in dump for p in PLANTED), [p for p in PLANTED if p in dump])
        check("and the model's query is in neither the log nor what the dashboard stores", "PLANTED-QUERY" not in LOG.text()
              and "PLANTED-QUERY" not in stored_text())
        check("the writer counted it", writer.track_written == 1 and writer.track_dropped == 0, (writer.track_written, writer.track_dropped))

        print("\nthe same record written again")
        again = await call_records.write(urls.agent, call_records.record_from(bus.calls[call.call_id], provider="vobiz", greeting="", language="en",
                                                                              end_reason="x", actions=call.tracker.runs(), tracked=True))
        check("is 'already written', and the writer would track nothing for it", again == "already written")
        with psycopg.connect(urls.admin) as conn:
            check("no duplicate runs", conn.execute("SELECT count(*) FROM action_runs").fetchone()[0] == 4)

        print("\nflag off")
        os.environ.pop("ACTION_TRACKING")
        off_writer = CallWriter(urls.agent)
        off_writer.start()
        llm = FakeLLM("Hello.")
        llm.completion = json.dumps({"name": "Ravi", "locality": None, "summary": "Said hello.", "outcome": "just_asking"})
        call, wire = phone_call(llm, employee=employee)
        call.records = off_writer
        from voice_agent import telephony
        built = {}
        for flag in (None, "0", "1"):
            os.environ.pop("ACTION_TRACKING", None) if flag is None else os.environ.__setitem__("ACTION_TRACKING", flag)
            for label, records in (("with the writer", off_writer), ("without CALLS_TO_PG", None)):
                built[(flag, label)] = exotel_app.LoopbackCall(SimpleNamespace(), b"", "agent", employee=employee,
                                                               telephony=telephony.ExotelTelephony(), records=records).tracker.enabled
        os.environ.pop("ACTION_TRACKING", None)
        check("a call collects only with ACTION_TRACKING=1 and a call writer (flag unset or 0: nothing)",
              built == {(None, "with the writer"): False, (None, "without CALLS_TO_PG"): False, ("0", "with the writer"): False,
                        ("0", "without CALLS_TO_PG"): False, ("1", "with the writer"): True, ("1", "without CALLS_TO_PG"): False}, built)
        call.tracker = at.Tracker(False)
        bus.call_started(call.call_id, source="vobiz (agent)", caller="9800000003", callee="918000000001")
        await says(call, llm, "hello")
        await end_call(call)
        await off_writer.stop()
        with psycopg.connect(urls.admin) as conn:
            check("the call is written and no action run is", conn.execute("SELECT count(*) FROM calls WHERE provider_call_id = %s", (call.call_id,)).fetchone()[0] == 1
                  and conn.execute("SELECT count(*) FROM action_runs").fetchone()[0] == 4)
        check("and the writer made no tracking write", off_writer.track_written == 0 and off_writer.track_dropped == 0)
    finally:
        os.environ.pop("ACTION_TRACKING", None)


# ------------------------------------------------------------------ what it costs


async def cost(urls, employee) -> None:
    print("\nwhat tracking costs (measured here, on this laptop)")
    n = 20000
    for enabled in (False, True):
        t = at.Tracker(enabled)
        began = time.perf_counter()
        for i in range(n):
            t.note(at.WEB_SEARCH, "succeeded", 1.0, 5, summary="3 result(s)", turn=1, key=f"k{i % 20}")
        per = (time.perf_counter() - began) / n * 1e6
        print(f"    note(), tracking {'on ' if enabled else 'off'}: {per:6.2f} microseconds each")
        if not enabled:
            off_us = per
        else:
            on_us = per
    check("a note is microseconds: far below anything on the audio path", on_us < 200 and off_us < 20, (on_us, off_us))

    async def one_turn(tracked: bool) -> float:
        call = agent_call(FakeLLM(web_search(), "Sunny."), provider=FakeSearch(snippets(3)))
        call.tracker = at.Tracker(tracked)
        began = time.perf_counter()
        await caller_says(call, "weather?")
        return (time.perf_counter() - began) * 1000

    off = [await one_turn(False) for _ in range(30)]
    on_ = [await one_turn(True) for _ in range(30)]
    d = statistics.median(on_) - statistics.median(off)
    print(f"    a whole search turn, median of 30: tracking off {statistics.median(off):.2f} ms, on {statistics.median(on_):.2f} ms (difference {d:+.2f} ms)")
    check("a search turn takes the same time with tracking on, within noise", abs(d) < 5.0, d)

    ids = import_employee.load(urls.admin, import_employee.export("examplesolar"), owner_email="cost@example.com", number="+918000000077")
    writes, tracks = [], []
    for i in range(15):
        rec = call_records.record_from({"id": f"COST-{i}", "caller": "919800000001", "callee": "08000000077", "started": time.time() - 100,
                                        "ended": time.time() - 25, "turns": [{"n": 1, "at": time.time() - 90, "transcript": "hi", "reply": "hello"}]},
                                       provider="vobiz", greeting="Hello.", language="en", end_reason="x",
                                       actions=(at.ActionRun(at.WEB_SEARCH, "succeeded", time.time() - 80, 500, result_summary="3 result(s)", turn_no=1, dedupe_key="search:1:1"),
                                                at.ActionRun(at.DETAILS, "succeeded", time.time() - 20, 700, result_summary="2 detail(s) noted", dedupe_key="details")),
                                       tracked=True)
        a = time.perf_counter()
        await call_records.write(urls.agent, rec)
        b = time.perf_counter()
        await call_records.write_action_runs(urls.agent, rec, (b - a) * 1000)
        c = time.perf_counter()
        writes.append((b - a) * 1000)
        tracks.append((c - b) * 1000)
    print(f"    after the call, off the audio path: the call's own record {statistics.median(writes):.1f} ms median; "
          f"its action runs (second transaction) {statistics.median(tracks):.1f} ms median, {max(tracks):.1f} ms worst of 15")
    check("the second transaction fits well inside its own limit", max(tracks) < call_records.TRACK_TIMEOUT_S * 1000 / 2, max(tracks))


def main() -> None:
    pieces()
    asyncio.run(searches())
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        example_employee(Path(tmp))
        os.environ["EMPLOYEES_DIR"] = tmp
        employee = load_employee(load_settings(), "examplesolar")
        import_employee.load(urls.admin, import_employee.export("examplesolar"), owner_email="owner@example.com", number=NUMBER)
        asyncio.run(others())
        asyncio.run(whole_calls(urls, employee))
        asyncio.run(cost(urls, employee))
    print(f"\n{'all checks passed' if not failures_n else f'{failures_n} FAILED'}")
    sys.exit(1 if failures_n else 0)


if __name__ == "__main__":
    main()
