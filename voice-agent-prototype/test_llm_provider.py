"""LLM_PROVIDER: Groq (the default) or Sarvam's chat API. No network: each provider is an httpx
stand-in that records what it was sent.

  * the setting: groq unless LLM_PROVIDER says sarvam; anything else refused at start-up;
  * make_llm: the provider's client, key and default model; LLM_MODEL overrides the model;
  * LLM_TEMPERATURE: 0-2, else refused at start-up; unset means 0.7 on Groq (as before) and
    0.3 on Sarvam; set, it is what both send;
  * Sarvam's request: its address and key header, qwen38-27b with thinking off, streaming, and
    the token counts asked for; Groq's request is as before;
  * Sarvam's stream: the reply text, its reasoning_content kept apart and never spoken, the
    token counts from the last (choice-less) chunk, tool calls; a 429 logged as Sarvam's;
  * a phone call turn on Sarvam, through the real call code.

    python test_llm_provider.py
"""

import asyncio
import json
import logging
import os
import sys

import httpx

import call_fakes  # noqa: F401  (fake keys and a throwaway database, before the app loads)
import exotel_app
from call_fakes import LOG, FakeTTS, agent_call, caller_says, end_call
from voice_agent import config
from voice_agent.config import Settings, load_settings
from voice_agent.llm import DEFAULT_TEMPERATURES, MODEL, GroqLLM, SarvamLLM, describe_finish, make_llm

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def chunk(delta: dict | None, finish: str | None = None, usage: dict | None = None) -> str:
    body = {"id": "c1", "object": "chat.completion.chunk", "created": 0, "model": "qwen38-27b",
            "choices": [] if delta is None else [{"index": 0, "delta": delta, "finish_reason": finish}]}
    if usage is not None:
        body["usage"] = usage
    return "data: " + json.dumps(body) + "\n\n"


USAGE = {"prompt_tokens": 1180, "completion_tokens": 14, "total_tokens": 1194,
         "completion_tokens_details": {"reasoning_tokens": 0}}


class Fake:
    """A provider that answers every request with `chunks` (streamed) or `whole` (not)."""

    def __init__(self, *chunks: str, whole: dict | None = None, status: int = 200) -> None:
        self.chunks, self.whole, self.status = chunks, whole, status
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.status != 200:
            return httpx.Response(self.status, json={"error": {"message": "Rate limit exceeded",
                                                                "code": "rate_limit_exceeded_error"}})
        if not json.loads(request.content).get("stream"):
            return httpx.Response(200, json=self.whole)
        return httpx.Response(200, text="".join(self.chunks) + "data: [DONE]\n\n",
                              headers={"content-type": "text/event-stream"})

    def body(self, n: int = -1) -> dict:
        return json.loads(self.requests[n].content)

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


def settings(**env: str) -> Settings:
    for name in ("LLM_PROVIDER", "LLM_MODEL", "LLM_TEMPERATURE"):
        os.environ.pop(name, None)
    os.environ.update(env)
    try:
        return load_settings()
    finally:
        for name in env:
            os.environ.pop(name, None)


def the_setting() -> None:
    print("LLM_PROVIDER: groq unless it says sarvam")
    check("unset: groq", settings().llm_provider == "groq")
    check("'sarvam', any case and spacing", settings(LLM_PROVIDER=" Sarvam ").llm_provider == "sarvam")
    check("'groq'", settings(LLM_PROVIDER="groq").llm_provider == "groq")
    try:
        settings(LLM_PROVIDER="openai")
        check("anything else is refused at start-up", False)
    except RuntimeError as e:
        check("anything else is refused at start-up", "LLM_PROVIDER='openai'" in str(e), str(e))
    check("the providers are the ones the LLM code knows", config.LLM_PROVIDERS == ("groq", "sarvam"))

    print("\nmake_llm: the provider's client, key and default model")
    llm = make_llm(settings())
    check("default: Groq, gpt-oss-120b, on GROQ_API_KEY",
          type(llm) is GroqLLM and llm.model == MODEL == "openai/gpt-oss-120b"
          and llm._client.api_key == "groq-test", (type(llm).__name__, llm.model))
    check("  with reasoning low, as before", llm._extra == {"reasoning_effort": "low"}, llm._extra)
    llm = make_llm(settings(LLM_PROVIDER="sarvam"), max_tokens=123)
    check("sarvam: SarvamLLM, qwen38-27b, on SARVAM_API_KEY",
          type(llm) is SarvamLLM and llm.model == "qwen38-27b" and llm._client.api_key == "sarvam-test"
          and llm.max_tokens == 123, (type(llm).__name__, llm.model))
    check("  with thinking off (reasoning_effort none)", llm._extra == {"reasoning_effort": "none"}, llm._extra)
    check("LLM_MODEL picks the model on either",
          make_llm(settings(LLM_PROVIDER="sarvam", LLM_MODEL="sarvam-105b")).model == "sarvam-105b"
          and make_llm(settings(LLM_MODEL="qwen/qwen3.8-27b")).model == "qwen/qwen3.8-27b")
    check("the providers' names, for the logs", GroqLLM.provider == "Groq" and SarvamLLM.provider == "Sarvam")

    print("\nLLM_TEMPERATURE: the provider's default unless set")
    check("unset: None (the provider's default)", settings().llm_temperature is None)
    check("'0.3', with spaces", settings(LLM_TEMPERATURE=" 0.3 ").llm_temperature == 0.3)
    check("0 and 2 are allowed", settings(LLM_TEMPERATURE="0").llm_temperature == 0.0
          and settings(LLM_TEMPERATURE="2").llm_temperature == 2.0)
    for raw, why in (("warm", "is not a number"), ("2.5", "is outside 0-2"), ("-0.1", "is outside 0-2")):
        try:
            settings(LLM_TEMPERATURE=raw)
            check(f"{raw!r} is refused at start-up", False)
        except RuntimeError as e:
            check(f"{raw!r} is refused at start-up", "LLM_TEMPERATURE=" in str(e) and why in str(e), str(e))
    check("the defaults: Groq 0.7 (unchanged), Sarvam 0.3", DEFAULT_TEMPERATURES == {"groq": 0.7, "sarvam": 0.3})
    check("unset: Groq 0.7", make_llm(settings()).temperature == 0.7)
    check("unset: Sarvam 0.3", make_llm(settings(LLM_PROVIDER="sarvam")).temperature == 0.3)
    check("set: used on either", make_llm(settings(LLM_TEMPERATURE="0.2")).temperature == 0.2
          and make_llm(settings(LLM_PROVIDER="sarvam", LLM_TEMPERATURE="0.5")).temperature == 0.5)
    check("set to 0: 0, not the default", make_llm(settings(LLM_PROVIDER="sarvam", LLM_TEMPERATURE="0")).temperature == 0.0)
    check("a temperature the caller passes wins",
          make_llm(settings(LLM_TEMPERATURE="0.2"), temperature=0.9).temperature == 0.9)
    check("the classes' own defaults match", GroqLLM("k").temperature == 0.7 and SarvamLLM("k").temperature == 0.3)


async def sarvam_stream() -> None:
    print("\nSarvam: what is sent")
    fake = Fake(chunk({"role": "assistant", "reasoning_content": "Caller wants "}),
                chunk({"reasoning_content": "a price."}),
                chunk({"content": "It depends on "}), chunk({"content": "your roof."}),
                chunk({}, "stop"), chunk(None, usage=USAGE))
    llm = SarvamLLM("sarvam-key", max_tokens=200, transport=fake.transport)
    text = "".join([d async for d in llm.stream_reply([{"role": "system", "content": "Be brief."},
                                                        {"role": "user", "content": "How much?"}])])
    request = fake.requests[0]
    check("POST https://api.sarvam.ai/v2/chat/completions",
          request.method == "POST" and str(request.url) == "https://api.sarvam.ai/v2/chat/completions", str(request.url))
    check("the key in api-subscription-key, and as a Bearer token",
          request.headers.get("api-subscription-key") == "sarvam-key"
          and request.headers.get("authorization") == "Bearer sarvam-key")
    body = fake.body()
    check("qwen38-27b, thinking off, streamed, token counts asked for",
          body["model"] == "qwen38-27b" and body["reasoning_effort"] == "none" and body["stream"] is True
          and body["stream_options"] == {"include_usage": True}, body)
    check("max_tokens as set, temperature 0.3 (Sarvam's default); the messages as given",
          body["max_tokens"] == 200 and body["temperature"] == 0.3
          and body["messages"][1] == {"role": "user", "content": "How much?"}, body)
    check("nothing else is sent", set(body) == {"model", "messages", "temperature", "max_tokens", "stream",
                                                "stream_options", "reasoning_effort"}, sorted(body))

    print("\nSarvam: what comes back")
    check("the reply text, without the reasoning", text == "It depends on your roof.", text)
    check("the reasoning kept apart (delta.reasoning_content)", llm.last_reasoning == "Caller wants a price.",
          llm.last_reasoning)
    check("the finish reason, and the token counts from the last chunk (which has no choices)",
          llm.last_finish_reason == "stop" and llm.last_usage is not None and llm.last_usage.prompt_tokens == 1180
          and llm.last_usage.completion_tokens == 14, (llm.last_finish_reason, llm.last_usage))
    line = describe_finish(llm.last_finish_reason, llm.last_usage, llm.last_reasoning)
    check("the log line: reason, counts, reasoning noted as not spoken",
          line.startswith("finish reason stop; tokens 1180 in + 14 out = 1194; REASONING text arrived (21 chars"), line)
    await llm.aclose()

    fake = Fake(chunk({"role": "assistant", "tool_calls": [
        {"index": 0, "id": "call_1", "type": "function", "function": {"name": "web_search", "arguments": ""}}]}),
        chunk({"tool_calls": [{"index": 0, "function": {"arguments": "{\"query\": \"weather\"}"}}]}),
        chunk({}, "tool_calls"), chunk(None, usage=USAGE))
    llm = SarvamLLM("sarvam-key", transport=fake.transport)
    tools = [{"type": "function", "function": {"name": "web_search", "parameters": {"type": "object"}}}]
    text = "".join([d async for d in llm.stream_reply([{"role": "user", "content": "Weather?"}], tools=tools)])
    check("tool calls: offered, and assembled from the pieces",
          fake.body()["tools"] == tools and fake.body()["tool_choice"] == "auto" and text == ""
          and [(c.name, c.args()) for c in llm.last_tool_calls] == [("web_search", {"query": "weather"})],
          llm.last_tool_calls)
    await llm.aclose()

    whole = {"id": "c2", "object": "chat.completion", "created": 0, "model": "qwen38-27b",
             "choices": [{"index": 0, "finish_reason": "stop",
                          "message": {"role": "assistant", "content": "Name: Ravi.", "reasoning_content": "Hm."}}],
             "usage": USAGE}
    fake = Fake(whole=whole)
    llm = SarvamLLM("sarvam-key", transport=fake.transport)
    text = await llm.complete([{"role": "user", "content": "Summarise."}], max_tokens=50)
    check("complete(): not streamed, no stream_options, the text and its reasoning",
          text == "Name: Ravi." and llm.last_reasoning == "Hm." and fake.body()["stream"] is False
          and "stream_options" not in fake.body() and fake.body()["max_tokens"] == 50, fake.body())
    await llm.aclose()

    print("\nSarvam: a 429 is logged as Sarvam's")
    seen: list[str] = []

    class Grab(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append(record.getMessage())

    grab = Grab()
    logging.getLogger("voice_agent.llm").addHandler(grab)
    fake = Fake(status=429)
    llm = SarvamLLM("sarvam-key", transport=fake.transport)
    llm._client = llm._client.with_options(max_retries=0)
    try:
        [d async for d in llm.stream_reply([{"role": "user", "content": "hi"}])]
        check("the 429 is raised", False)
    except Exception as e:  # groq.RateLimitError
        check("the 429 is raised", type(e).__name__ == "RateLimitError", type(e).__name__)
    logging.getLogger("voice_agent.llm").removeHandler(grab)
    check("and logged as Sarvam's, with its message",
          any(m.startswith("Sarvam 429 Too Many Requests:") and "rate_limit_exceeded_error" in m for m in seen), seen)
    await llm.aclose()


async def groq_unchanged() -> None:
    print("\nGroq: the request is as before")
    fake = Fake(chunk({"role": "assistant", "content": "Sure."}), chunk({}, "stop"))
    llm = GroqLLM("groq-key", transport=fake.transport)
    text = "".join([d async for d in llm.stream_reply([{"role": "user", "content": "hi"}])])
    request = fake.requests[0]
    check("POST https://api.groq.com/openai/v1/chat/completions",
          str(request.url) == "https://api.groq.com/openai/v1/chat/completions", str(request.url))
    check("Bearer key only, no Sarvam header", request.headers.get("authorization") == "Bearer groq-key"
          and "api-subscription-key" not in request.headers)
    check("gpt-oss-120b, reasoning low, temperature 0.7, no stream_options",
          fake.body()["model"] == MODEL and fake.body()["reasoning_effort"] == "low"
          and fake.body()["temperature"] == 0.7
          and "stream_options" not in fake.body() and text == "Sure.", fake.body())
    await llm.aclose()


async def call_on_sarvam() -> None:
    print("\na phone call turn on Sarvam, through the call code")
    fake = Fake(chunk({"role": "assistant", "content": "Our team will call you back. "}),
                chunk({"content": "May I have your name?"}), chunk({}, "stop"), chunk(None, usage=USAGE))
    llm = SarvamLLM("sarvam-key", max_tokens=exotel_app.PHONE_MAX_TOKENS, transport=fake.transport)
    tts = FakeTTS()
    call = agent_call(llm, tts=tts)
    LOG.lines.clear()
    await caller_says(call, "I want solar.", "en-IN")
    check("the reply is spoken", tts.texts() == ["Our team will call you back. May I have your name?"], tts.texts())
    check("thinking off on the call's request", fake.body()["reasoning_effort"] == "none"
          and fake.body()["max_tokens"] == exotel_app.PHONE_MAX_TOKENS, fake.body())
    lines = [line for line in LOG.lines if "LLM finish: " in line]
    check("the 'LLM finish' line: we closed it at its first question (no counts then)",
          len(lines) == 1 and "stream closed by us (at its first question)" in lines[0], lines)
    await end_call(call)


async def main() -> None:
    the_setting()
    await sarvam_stream()
    await groq_unchanged()
    await call_on_sarvam()
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    asyncio.run(main())
