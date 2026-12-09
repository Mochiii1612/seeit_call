"""What a call cost (voice_agent/call_cost.py). No network, no API key, no database.

  * the rates file: every rate a number or null, each with where it came from;
  * billed minutes, and the price of each part from the rates (rupees and dollars);
  * a part with no rate: no price, and the total says it is incomplete;
  * the clients' counters: characters sent to Bulbul and Cartesia, audio sent to Sarvam's STT,
    every LLM request (counted, stopped early, the post-call notes) on a real client over a
    stand-in for the provider;
  * the LLM estimate: counted requests as counted, the rest from their text, scaled by the
    call's counted ones, without a cache discount, and marked estimated;
  * the ops history: usage stored and kept when the call row is rewritten; a store from
    before gets the column; calls from before priced from their text and the agent's log;
    `history` read-only unless --write.

    python test_call_cost.py
"""

import asyncio
import io
import json
import sqlite3
import sys
import tempfile
from contextlib import aclosing, redirect_stdout
from pathlib import Path
from types import SimpleNamespace

import httpx

from voice_agent import call_cost
from voice_agent.call_cost import CallLog, Use, billed_minutes, history_uses, llm_uses, parse_journal, price
from voice_agent.conversation import estimate_tokens
from voice_agent.llm import GroqLLM, LlmRequest, SarvamLLM
from voice_agent.ops import OpsBus, priced
from voice_agent.ops_store import OpsStore
from voice_agent.stt import SarvamSTT
from voice_agent.tts import CartesiaTTS
from voice_agent.tts_sarvam import SarvamTTS

failures = 0
RATES = call_cost.load_rates()
STEP = RATES["line"]["vobiz"]["increment_s"]  # 1: Vobiz bills per second


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def near(a, b, tol=1e-6) -> bool:
    return a is not None and abs(a - b) < tol


def rates_file() -> None:
    print("the rates file")
    for table in ("line", "stt", "tts", "llm"):
        for model, entry in RATES[table].items():
            numbers = {k: v for k, v in entry.items() if k.startswith(("rupees_", "usd_"))}
            check(f"{table} {model}: rates are numbers or null, with where they came from",
                  numbers and all(v is None or isinstance(v, (int, float)) for v in numbers.values())
                  and entry.get("checked"), entry)
    check("dated, with a dollar rate", RATES["as_of"] and RATES["usd_to_inr"] > 0)
    check("the models the line runs now have rates",
          all(RATES[t][m].get(k) is not None for t, m, k in (
              ("stt", "sarvam:saaras:v4", "rupees_per_minute"), ("tts", "sarvam:bulbul:v3", "rupees_per_1k_characters"),
              ("llm", "sarvam:qwen38-27b", "rupees_per_1m_input"), ("line", "vobiz", "rupees_per_minute"))))


def pricing() -> None:
    print("\npricing")
    for seconds, step, want in ((0, 60, 0), (1, 60, 1), (60, 60, 1), (60.4, 60, 2), (105.8, 60, 2), (105.8, 1, 1.77)):
        check(f"{seconds} s billed by {step} s -> {want} min", billed_minutes(seconds, step) == want,
              billed_minutes(seconds, step))
    rates = {"as_of": "2026-12-09", "usd_to_inr": 90,
             "line": {"vobiz": {"rupees_per_minute": 0.5, "increment_s": 60}},
             "stt": {"sarvam:saaras:v4": {"rupees_per_minute": 0.6}},
             "tts": {"sarvam:bulbul:v3": {"rupees_per_1k_characters": 3.0}},
             "llm": {"sarvam:qwen38-27b": {"rupees_per_1m_input": 18, "rupees_per_1m_cached": 5, "rupees_per_1m_output": 230},
                     "groq:openai/gpt-oss-120b": {"usd_per_1m_input": 0.1, "usd_per_1m_cached": None,
                                                  "usd_per_1m_output": 1.0}}}
    uses = [call_cost.line_use("vobiz", 105.8, rates), Use("stt", "sarvam:saaras:v4", audio_seconds=90),
            Use("tts", "sarvam:bulbul:v3", characters=1500),
            Use("llm", "sarvam:qwen38-27b", input_tokens=10_000, cached_tokens=2_000, output_tokens=500, estimated=True),
            Use("details", "groq:openai/gpt-oss-120b", input_tokens=1_000_000, cached_tokens=500_000, output_tokens=0)]
    cost = price(uses, rates)
    got = {p.part: p.rupees for p in cost.parts}
    check("line: 2 billed minutes x ₹0.50", near(got["line"], 1.0), got)
    check("speech recognition: 90 s x ₹0.60/min", near(got["stt"], 0.9), got)
    check("voice: 1,500 characters x ₹3 per 1,000", near(got["tts"], 4.5), got)
    check("LLM: 8,000 at the input rate, 2,000 at the cached rate, 500 out",
          near(got["llm"], (8000 * 18 + 2000 * 5 + 500 * 230) / 1e6), got)
    check("dollar rates at usd_to_inr; no cached rate means the input rate", near(got["details"], 0.1 * 90), got)
    check("the parts in order, labelled", [p.label for p in cost.parts] ==
          ["Phone line", "Speech recognition", "Voice", "AI replies", "After-call notes"], cost.parts)
    check("the total, complete, marked estimated (an LLM part is), with the rates' date",
          near(cost.total, sum(got.values())) and cost.complete and cost.estimated and cost.as_of == "2026-12-09", cost)
    check("details say what was billed", [p.detail for p in cost.parts][:4] ==
          ["2 min billed", "1 min 30 s of audio", "1,500 characters", "10,000 tokens in (2,000 cached), 500 out"],
          [p.detail for p in cost.parts])
    unknown = price([Use("line", "exotel", billed_minutes=3), Use("tts", "sarvam:bulbul:v3", characters=1000)], rates)
    check("a part with no rate: no price, left out of the total, the cost incomplete",
          unknown.parts[0].rupees is None and near(unknown.total, 3.0) and not unknown.complete, unknown)
    check("₹ shown to the paisa", [call_cost.rupees_text(x) for x in (1.234, 0.004, 0, None)] ==
          ["₹1.23", "< ₹0.01", "₹0.00", "—"])
    check("a Use survives the trip through JSON", Use.from_dict(json.loads(json.dumps(uses[3].as_dict()))) == uses[3])


class FakeSocket:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    async def close(self) -> None:
        pass


async def counters() -> None:
    print("\nthe clients count what they send")
    tts = SarvamTTS("key", "rahul")

    async def words(*parts):
        for p in parts:
            yield p

    await SarvamTTS._send_text(FakeSocket(), words("Hello there. ", "We install rooftop solar."), tts._count)
    check("Bulbul: the characters sent", tts.characters_sent == len("Hello there. We install rooftop solar."),
          tts.characters_sent)
    await SarvamTTS._send_text(FakeSocket(), words("...", " "), tts._count)
    check("nothing speakable is not sent, so not counted", tts.characters_sent == 38, tts.characters_sent)
    cartesia = CartesiaTTS("key", "voice-id")
    await cartesia._send_text(FakeSocket(), "ctx", words("Namaste ", "ji"), "hi")
    check("Cartesia: the characters sent", cartesia.characters_sent == len("Namaste ji"), cartesia.characters_sent)
    stt = SarvamSTT("key", sample_rate=8000)
    await stt._send_audio(FakeSocket(), words(b"\x00" * 16000, b"\x00" * 8000))
    check("speech recognition: the audio sent, in seconds at its rate (16-bit)",
          stt.audio_bytes == 24000 and stt.audio_seconds == 1.5, (stt.audio_bytes, stt.audio_seconds))
    check("their models, as rates.json names them", (call_cost.tts_model(tts), call_cost.tts_model(cartesia)) ==
          ("sarvam:bulbul:v3", f"cartesia:{cartesia.model}"))


def chunk(delta: dict | None, usage: dict | None = None, finish: str | None = None) -> str:
    body = {"id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "qwen38-27b",
            "choices": [] if delta is None else [{"index": 0, "delta": delta, "finish_reason": finish}]}
    if usage is not None:
        body["usage"] = usage
    return "data: " + json.dumps(body) + "\n\n"


def provider(*chunks: str, whole: dict | None = None) -> httpx.MockTransport:
    def answer(request: httpx.Request) -> httpx.Response:
        if not json.loads(request.content).get("stream"):
            return httpx.Response(200, json=whole)
        return httpx.Response(200, text="".join(chunks) + "data: [DONE]\n\n", headers={"content-type": "text/event-stream"})
    return httpx.MockTransport(answer)


async def llm_requests() -> None:
    print("\nevery LLM request is noted, on the real client")
    usage = {"prompt_tokens": 2104, "completion_tokens": 12, "total_tokens": 2116,
             "prompt_tokens_details": {"cached_tokens": 1536}}
    llm = SarvamLLM("key", transport=provider(chunk({"content": "We install "}), chunk({"content": "rooftop solar."}),
                                              chunk({}, finish="stop"), chunk(None, usage=usage)))
    messages = [{"role": "system", "content": "You are the assistant for Example Solar."},
                {"role": "user", "content": "Do you do rooftop solar?"}]
    async with aclosing(llm.stream_reply(messages)) as deltas:
        reply = "".join([d async for d in deltas])
    first = llm.spent[0]
    check("a reply that ran to its end: the provider's counts, cached included",
          (first.purpose, first.model, first.input_tokens, first.cached_tokens, first.output_tokens) ==
          ("reply", "sarvam:qwen38-27b", 2104, 1536, 12), first)
    check("with what was sent and received", first.sent == tuple(m["content"] for m in messages)
          and first.received == reply == "We install rooftop solar.", first)

    # A stream the agent stops after its first piece, as it does at a reply's first question.
    cut = GroqLLM("key", transport=provider(chunk({"content": "Yes, we do. "}), chunk({"content": "Shall I book"}),
                                            chunk({"content": " a visit?"}), chunk({}, finish="stop"),
                                            chunk(None, usage=usage)))
    async with aclosing(cut.stream_reply(messages)) as deltas:
        async for _ in deltas:
            break
    stopped = cut.spent[0]
    check("a reply stopped early is still noted (it was billed), with no counts and what had arrived",
          stopped.input_tokens is None and stopped.output_tokens is None and stopped.received == "Yes, we do. "
          and stopped.model == "groq:openai/gpt-oss-120b", stopped)

    whole = {"id": "w", "object": "chat.completion", "created": 0, "model": "qwen38-27b",
             "choices": [{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": '{"name": "Ravi"}'}}],
             "usage": {"prompt_tokens": 592, "completion_tokens": 81, "total_tokens": 673}}
    notes = SarvamLLM("key", transport=provider(whole=whole))
    await notes.complete(messages)
    check("the post-call notes: purpose details, counted", (notes.spent[0].purpose, notes.spent[0].input_tokens,
                                                             notes.spent[0].output_tokens) == ("details", 592, 81))
    await llm.aclose(), await cut.aclose(), await notes.aclose()


def estimates() -> None:
    print("\nthe LLM estimate")
    sent = ("You are the assistant for Example Solar. " * 40, "Do you do rooftop solar?")
    counted = LlmRequest("reply", "sarvam:qwen38-27b", sent, "Yes we do.", 900, 512, 5)
    stopped = LlmRequest("reply", "sarvam:qwen38-27b", sent + ("Yes we do.", "How much?"), "It depends on the roof.")
    notes = LlmRequest("details", "sarvam:qwen38-27b", ("transcript",), "{}", 300, 0, 20)
    uses = llm_uses([counted, stopped, notes])
    reply = next(u for u in uses if u.part == "llm")
    est_in = sum(estimate_tokens(t) for t in stopped.sent)
    scale = min(max(900 / sum(estimate_tokens(t) for t in sent), 0.5), 1.5)
    check("counted + the stopped one, scaled by the call's counted request",
          reply.input_tokens == 900 + round(est_in * scale), (reply, est_in, scale))
    check("no cache discount for the estimate; the counted cache kept", reply.cached_tokens == 512, reply)
    check("marked estimated", reply.estimated)
    details = next(u for u in uses if u.part == "details")
    check("the notes: their own part, counted, not estimated",
          (details.input_tokens, details.output_tokens, details.estimated) == (300, 20, False), details)
    alone = llm_uses([stopped])[0]
    check("with nothing counted, the estimate unscaled", alone.input_tokens == est_in
          and alone.output_tokens == estimate_tokens("It depends on the roof."), alone)
    wild = llm_uses([LlmRequest("reply", "m", ("x" * 380,), "", 1, 0, 0), LlmRequest("reply", "m", ("x" * 380,), "")])
    check("a call's scale is kept within 0.5-1.5", wild[0].input_tokens == 1 + round(estimate_tokens("x" * 380) * 0.5),
          wild)

    llm = SimpleNamespace(spent=[counted, notes])
    stt = SimpleNamespace(audio_bytes=16000 * 100, audio_seconds=100.0, model="saaras:v4")
    tts = SarvamTTS("key")
    tts.characters_sent = 420
    got = {u.part: u for u in call_cost.collect(provider="vobiz", seconds=101.2, stt=stt, tts=tts, llm=llm)}
    check("a finished call: line, speech recognition, voice, replies, notes",
          list(got) == ["line", "stt", "tts", "llm", "details"]
          and (got["line"].billed_minutes, got["stt"].audio_seconds, got["tts"].characters)
          == (billed_minutes(101.2, STEP), 100.0, 420), got)
    check("no counters (a test call, an STT that never started): only what is known",
          [u.part for u in call_cost.collect(provider="vobiz", seconds=5)] == ["line"])


JOURNAL = """\
12:00:00.000 [  0.00 s] Vobiz: start  call_uuid=CALL-OLD from=1 to=2 direction=inbound stream_id=s
12:00:00.010 [  0.01 s] STT: Sarvam saaras:v4, 8000 Hz, silence_duration_ms=700
12:00:00.100 [  0.10 s] pipeline: Sarvam -> Groq qwen38-27b -> Sarvam bulbul:v3 speaker priya pace 1, tight pauses @ 8000 Hz; employee powerastra (Power Astra Solar); web search: off
12:00:05.000 [  5.00 s] LLM request: 0 earlier turns of this call in context (~0 tokens)
12:00:05.500 [  5.50 s] LLM finish: finish reason stop; tokens 2104 in (1024 cached) + 10 out = 2114; no reasoning text
12:00:15.000 [ 15.00 s] LLM request: 1 earlier turns of this call in context (~51 tokens)
12:00:15.300 [ 15.30 s] LLM finish: stream closed by us (at its first question): no finish reason or token counts from the LLM; no reasoning text
12:00:40.000 [ 40.00 s] details: 5 of 7 noted for the team (592 + 81 tokens)
12:00:40.010 call summary: 40.0 s, stop reason 'caller hung up'
12:05:00.000 [  0.00 s] Vobiz: start  call_uuid=CALL-OTHER from=1 to=2 direction=inbound stream_id=t
12:05:00.300 [  0.30 s] pipeline: Sarvam -> Groq openai/gpt-oss-120b -> Sarvam bulbul:v3 speaker priya pace 1, tight pauses @ 8000 Hz
12:05:09.000 [  9.00 s] LLM request: 0 earlier turns of this call in context (~0 tokens); web search offered (2 left in this call)
"""


def history() -> None:
    print("\ncalls from before: the ops history")
    logs = parse_journal(JOURNAL.splitlines(), RATES)
    log = logs["CALL-OLD"]
    check("the log's 'Groq' label for Sarvam's model is resolved by the rates file",
          (log.llm, log.stt, log.tts, log.employee) == ("sarvam:qwen38-27b", "sarvam:saaras:v4", "sarvam:bulbul:v3",
                                                        "powerastra"), log)
    check("each request, with counts where there were any; the notes' counts",
          log.requests == [(0, 2104, 1024, 10), (51, None, 0, None)] and log.details == (592, 81), log)
    other = logs["CALL-OTHER"]
    check("an older pipeline line, with no employee in it; a request with a search offered",
          (other.llm, other.employee, other.requests) == ("groq:openai/gpt-oss-120b", "", [(0, None, 0, None)]), other)
    sizes = call_cost.prompt_sizes(logs)
    check("the prompt's fixed size from the counted request", sizes[("powerastra", "sarvam:qwen38-27b")] == 2104, sizes)

    old = {"id": "CALL-OLD", "source": "vobiz (agent)", "started": 1000.0, "ended": 1040.0,
           "turns": [{"n": 1, "reply": "Yes, we install rooftop solar.", "raw": "Yes, we install rooftop solar."},
                     {"n": 2, "reply": "Shall I book a visit? …", "raw": "Shall I book a visit? It is free."},
                     {"n": 3, "reply": "(cached goodbye clip)"}]}
    uses = {u.part: u for u in history_uses(old, log, RATES, sizes)}
    check("the line from the call's length, at the rates file's billing step",
          uses["line"].billed_minutes == billed_minutes(40, STEP) and not uses["line"].estimated, uses)
    check("speech recognition: the whole call, estimated", uses["stt"].audio_seconds == 40 and uses["stt"].estimated)
    check("voice: the replies' text, not the clips or notes, estimated",
          uses["tts"].characters == len("Yes, we install rooftop solar.") + len("Shall I book a visit?")
          and uses["tts"].estimated, uses["tts"])
    llm = uses["llm"]
    check("LLM: the counted request as counted, the other as the prompt's size plus its history",
          llm.input_tokens == 2104 + (2104 + 51) and llm.cached_tokens == 1024 and llm.estimated, llm)
    check("the notes as counted", (uses["details"].input_tokens, uses["details"].output_tokens) == (592, 81))
    no_log = [u.part for u in history_uses(old, None, RATES)]
    check("no log left: no LLM part", no_log == ["line", "stt", "tts"], no_log)

    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "calls.db"
        before = sqlite3.connect(path)  # a store from before the usage column
        before.executescript("CREATE TABLE calls (id TEXT PRIMARY KEY, source TEXT, caller TEXT, callee TEXT,"
                             " started REAL, ended REAL, summary TEXT, languages TEXT, risk INTEGER DEFAULT 0,"
                             " details TEXT DEFAULT '');")
        before.close()
        store = OpsStore(path)
        store.save_call({**old, "caller": "+919800000077", "callee": "+918000000001"})
        check("a store from before gets the usage column; its calls have none", store.get("CALL-OLD")["usage"] is None)
        journal = Path(tmp) / "journal.txt"
        journal.write_text(JOURNAL)
        out = io.StringIO()
        with redirect_stdout(out):
            call_cost.main(["history", "--db", str(path), "--journal", str(journal)])
        printed = out.getvalue()
        check("history prints each call's cost and the total, read-only",
              "CALL-OLD"[:8] in printed and "nothing written (read-only)" in printed
              and OpsStore(path).get("CALL-OLD")["usage"] is None, printed)
        check("and no phone numbers", "9800000077" not in printed and "8000000001" not in printed, printed)
        with redirect_stdout(io.StringIO()):
            call_cost.main(["history", "--db", str(path), "--journal", str(journal), "--write"])
        stored = OpsStore(path).get("CALL-OLD")["usage"]
        check("--write stores the estimate", [u["part"] for u in stored] == ["line", "stt", "tts", "llm", "details"],
              stored)

        bus = OpsBus()
        bus.persist_to(OpsStore(path))
        again = OpsStore(path)
        bus.call_details("CALL-OLD", [{"key": "name", "label": "Name", "value": "Ravi"}])
        check("rewriting the call's row keeps its usage", again.get("CALL-OLD")["usage"] == stored)
        bus.call_started("NEW", source="vobiz (agent)")
        bus.call_ended("NEW")
        bus.call_usage("NEW", [Use("tts", "sarvam:bulbul:v3", characters=1000).as_dict()])
        check("a call's usage on the bus: stored, and priced for the page",
              again.get("NEW")["usage"] == [{"part": "tts", "model": "sarvam:bulbul:v3", "characters": 1000}]
              and near(bus.calls["NEW"]["cost"]["total"], 3.0), bus.calls["NEW"].get("cost"))
        check("/ops prices a stored call when it is shown", near(priced(again.get("CALL-OLD"))["cost"]["total"],
                                                                  price([Use.from_dict(u) for u in stored]).total, 1e-3))
        check("and leaves a call without usage alone", "cost" not in priced({"id": "x", "usage": None}))


def main() -> None:
    rates_file()
    pricing()
    asyncio.run(counters())
    asyncio.run(llm_requests())
    estimates()
    history()
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
