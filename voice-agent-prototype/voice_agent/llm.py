"""Response generation, streamed token by token: Groq (the default) or Sarvam's chat API.

LLM_PROVIDER in .env picks the provider (voice_agent/config.py), LLM_MODEL the model; make_llm
builds the client from them. Both speak OpenAI's chat format, so SarvamLLM is GroqLLM with
another address, key header, reasoning field and usage request.

Tool calls use OpenAI's chat format (a `tools` list in, `delta.tool_calls` pieces out), which
Groq and most other providers speak, so the web search (voice_agent/search.py) does not depend
on this model or this provider.
"""

import json
import logging
import re
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass
from typing import Literal

import httpx
from groq import AsyncGroq, AsyncStream, DefaultAsyncHttpxClient
from groq.types import CompletionUsage
from groq.types.chat import ChatCompletion, ChatCompletionChunk, ChatCompletionMessageParam

# llama-3.1-8b-instant was shut down on Groq on 2026-08-16. Chosen after comparing Groq's
# available models on Hindi/Telugu/English code-mixed prompts (see README).
MODEL = "openai/gpt-oss-120b"

# Lowest reasoning setting each model accepts. These are reasoning models, and reasoning
# happens before the first reply token, i.e. before the agent can start speaking. "none"
# turns Qwen's thinking off. LLM_MODEL in .env picks the model (voice_agent/config.py).
MIN_REASONING_EFFORT = {
    "openai/gpt-oss-20b": "low",
    "openai/gpt-oss-120b": "low",
    "qwen/qwen3.6-27b": "none",
    "qwen/qwen3.8-27b": "none",
    # Sarvam's Qwen thinks by default, at length; "none" turns it off (docs.sarvam.ai, Qwen 3.8
    # 27B: "Turns thinking off; the model answers directly"). Its thinking would be billed as
    # output tokens and spent from max_tokens.
    "qwen38-27b": "none",
}

PROVIDERS = ("groq", "sarvam")
# The model each provider uses when LLM_MODEL is empty.
DEFAULT_MODELS = {"groq": MODEL, "sarvam": "qwen38-27b"}
# Sampling temperature when LLM_TEMPERATURE is unset: Groq's as it always was; lower on Sarvam's
# Qwen, which at 0.7 invented a rule ("a rented house can still get solar") and a stray word.
DEFAULT_TEMPERATURES = {"groq": 0.7, "sarvam": 0.3}
SARVAM_BASE_URL = "https://api.sarvam.ai"
SARVAM_CHAT_PATH = "/v2/chat/completions"  # OpenAI-compatible; v1 serves only sarvam-105b

_PROMPT = """You are a friendly, helpful voice assistant talking with someone in real time.

WHAT YOU CAN DO
- Have a conversation: chat, answer follow-up questions, be good company.
- Answer questions from your own knowledge, or from information given to you in this conversation.
- Explain, summarise, translate, compare, and give suggestions or opinions in words.
{can}
WHAT YOU CANNOT DO
You are speech only. {tools}cannot take any action in the world:
- No reminders, alarms or timers.
- No making, scheduling, transferring or ending phone calls.
- No sending messages, emails or texts.
- No calendar events, bookings, orders, purchases or payments.
{live}
- No memory of anything outside this conversation.

If you are asked for any of these, say you are not able to do that yet, and then offer what
you actually can do instead. Say it in whatever language the user is speaking{examples}

Never agree to do it. Never say you have done it. Never say you will do it later. Answering
"I'll remind you at six" when you cannot set a reminder is the worst answer you can give,
because the person will rely on it. It is always better to say plainly that you cannot.

You may still talk about these things: if someone asks what to put in a reminder, or what
time would be sensible to call a person, discuss it freely. The limit is on doing, not
discussing.
{saved}
HOW TO SPEAK
Your replies are converted to speech, so:
- Keep them short: one or two sentences unless the user asks for more detail.
- Use plain conversational sentences only. No markdown, bullet points, emojis, or special symbols.
- Write numbers, times and units the way they are spoken.

The user often mixes Hindi, Telugu and English in the same sentence. Reply in the same
language mix and script the user used, the way people naturally talk.

The user's words come from speech recognition and may contain mistakes. Infer what they
most likely meant; if it's genuinely unclear, briefly ask them to repeat."""


def _fill(examples: str, *, can: str, tools: str, live: str, saved: str = "") -> str:
    return (_PROMPT.replace("{examples}", examples).replace("{can}", can)
            .replace("{tools}", tools).replace("{live}", live).replace("{saved}", saved))


# The desk pipeline (main.py) has no clock, no search and no phone calls.
SYSTEM_PROMPT = _fill(""":
- English: "I'm not able to do that yet."
- Hindi: "मैं अभी यह नहीं कर सकता।"
- Telugu: "నేను ఇంకా అది చేయలేను.\"""", can="", tools="You have no tools and you ",
                      live="- No searching the internet, opening apps, or controlling devices.\n"
                           "- No live or current data: weather right now, today's news, prices, "
                           "traffic, scores.")
# The phone's base prompt lists no example lines: the model copied the English one onto a
# Telugu call. Each request gets the line in the caller's language instead (voice_agent/style.py).
# The phone is told the time on every turn (voice_agent/clock.py) and may be offered a web
# search (voice_agent/search.py); its rules are in voice_agent/employee.py. Phone calls are
# recorded (exotel_app.py writes recordings/), so the model must never say nothing is saved.
PHONE_SYSTEM_PROMPT = _fill(
    ".", can="- Tell the time, day and date in India: they are given to you on every turn.\n",
    tools="You ",
    live="- No opening apps or controlling devices.\n"
         "- No live or current data (weather right now, today's news, prices, traffic, scores, "
         "opening hours), except by calling the web_search tool when it is offered to you.",
    saved="\nIf the caller asks whether this call is saved or recorded, say that calls may be "
          "recorded to improve the service. Never say that nothing is saved.\n")


@dataclass
class ToolCall:
    """A function call the model asked for, assembled from the streamed pieces."""

    id: str
    name: str
    arguments: str  # JSON text, exactly as the model wrote it

    def args(self) -> dict:
        """The arguments as a dict; {} if the model wrote something that is not a JSON object."""
        try:
            parsed = json.loads(self.arguments or "{}")
        except ValueError:
            return {}
        return parsed if isinstance(parsed, dict) else {}


class _ToolCallParts:
    """Joins streamed tool-call pieces. OpenAI's format sends the id and name once and the
    arguments in fragments, keyed by index; some providers send each call whole in one chunk."""

    def __init__(self) -> None:
        self._parts: dict[int, dict[str, str]] = {}

    def feed(self, pieces) -> None:
        for position, piece in enumerate(pieces):
            index = piece.index if getattr(piece, "index", None) is not None else position
            part = self._parts.setdefault(index, {"id": "", "name": "", "arguments": ""})
            if piece.id:
                part["id"] = piece.id
            function = piece.function
            if function is not None:
                if function.name and function.name != part["name"]:
                    part["name"] += function.name
                if function.arguments:
                    part["arguments"] += function.arguments

    def calls(self) -> list[ToolCall]:
        return [ToolCall(p["id"], p["name"], p["arguments"]) for _, p in sorted(self._parts.items())
                if p["name"]]


logger = logging.getLogger(__name__)
_ORG_ID = re.compile(r"\borg_[A-Za-z0-9]+")


async def log_rate_limit(response: httpx.Response) -> None:
    """Log the body of a 429: Groq says there which limit was hit (tokens or requests, per
    minute or per day) and by how much. The SDK retries on its own and logs only how long it
    waits; on 5 Dec two turns waited 4 s and 7 s that way, and which limit it was could not be
    told afterwards. The organisation id in the message is masked."""
    if response.status_code != 429:
        return
    body = (await response.aread()).decode("utf-8", "replace")  # kept: the SDK reads it again
    who = "Sarvam" if response.request.url.host.endswith("sarvam.ai") else "Groq"
    logger.warning("%s 429 Too Many Requests: %s", who, _ORG_ID.sub("org_***", " ".join(body.split()))[:600])


def describe_finish(finish_reason: str | None, usage, reasoning: str = "", *, closed_early: str = "") -> str:
    """How an LLM reply ended, for the log: Groq's finish reason, the token counts, and any
    reasoning text that came with it. `closed_early` says why we closed the stream ourselves,
    in which case Groq sends neither a finish reason nor token counts.

    On the 8 Dec 2026 Qwen call none of this was logged, so whether replies like "Could" were
    cut by max_tokens, hidden reasoning or the model itself could not be told afterwards."""
    if closed_early:
        parts = [f"stream closed by us ({closed_early}): no finish reason or token counts from the LLM"]
    else:
        parts = [f"finish reason {finish_reason or 'none sent'}"]
        if usage is None:
            parts.append("no token counts sent")
        else:
            out = f"{usage.completion_tokens} out"
            details = getattr(usage, "completion_tokens_details", None)
            if (spent := getattr(details, "reasoning_tokens", None)):
                out += f" (of which {spent} reasoning)"
            cached = getattr(getattr(usage, "prompt_tokens_details", None), "cached_tokens", None)
            parts.append(f"tokens {usage.prompt_tokens} in" + (f" ({cached} cached)" if cached else "")
                         + f" + {out} = {usage.total_tokens}")
    if reasoning:
        preview = " ".join(reasoning.split())
        preview = preview if len(preview) <= 120 else preview[:117] + "..."
        parts.append(f"REASONING text arrived ({len(reasoning)} chars, not spoken): {preview!r}")
    else:
        parts.append("no reasoning text")
    return "; ".join(parts)


@dataclass(frozen=True)
class LlmRequest:
    """One request an LLM client made, for the call's cost (voice_agent/call_cost.py).

    The provider's token counts come at the end of a stream; a reply the agent stops early
    (at its first question, at the length limit, a barge-in) closes the stream before them, so
    the texts sent and received are kept too, for an estimate. Kept as references and counted
    only after the call, in a worker thread: nothing here costs the event loop anything.
    """

    purpose: str  # "reply" or "checklist" (during the call), or "details" (the post-call notes)
    model: str  # "<provider>:<model>", e.g. "sarvam:qwen38-27b"
    sent: tuple[str, ...]  # every message's text, and the tools' definitions
    received: str  # reply text, reasoning text and tool-call arguments, as far as they arrived
    input_tokens: int | None = None  # None: no counts came back
    cached_tokens: int = 0
    output_tokens: int | None = None  # reasoning tokens included (they are billed as output)


def _texts(messages, tools) -> tuple[str, ...]:
    out = []
    for m in messages:
        content = m.get("content") if isinstance(m, dict) else getattr(m, "content", None)
        if content:
            out.append(content if isinstance(content, str) else json.dumps(content, ensure_ascii=False))
        calls = m.get("tool_calls") if isinstance(m, dict) else None
        if calls:
            out.append(json.dumps(calls, ensure_ascii=False, default=str))
    if tools:
        out.append(json.dumps(list(tools), ensure_ascii=False))
    return tuple(out)


class GroqLLMError(RuntimeError):
    """Groq stopped the response stream with an error."""


class GroqLLM:
    provider = "Groq"
    # Where a reply's reasoning text arrives, apart from the reply: Groq's field.
    _REASONING_FIELD = "reasoning"

    def __init__(
        self,
        api_key: str,
        *,
        model: str = MODEL,
        temperature: float = DEFAULT_TEMPERATURES["groq"],
        max_tokens: int = 500,  # Includes reasoning tokens on reasoning models
        reasoning_effort: Literal["none", "default", "low", "medium", "high"] | None = None,
        transport: httpx.AsyncBaseTransport | None = None,  # tests only: a fake Groq
    ) -> None:
        # The SDK's own HTTP client and settings, with a hook that logs why a request got a 429.
        self._client = self._make_client(api_key, DefaultAsyncHttpxClient(
            transport=transport, event_hooks={"response": [log_rate_limit]}))
        self.model = model
        self.temperature = temperature
        self.max_tokens = max_tokens
        reasoning_effort = reasoning_effort or MIN_REASONING_EFFORT.get(model)
        self._extra = {"reasoning_effort": reasoning_effort} if reasoning_effort else {}
        # Token counts and Groq server-side timings for the most recent completed reply.
        self.last_usage: CompletionUsage | None = None
        # Why the last reply stopped. "length" means it hit max_tokens and the final
        # sentence is unfinished, so it must not be spoken as-is.
        self.last_finish_reason: str | None = None
        # The tools the model called in the last reply that ran to the end ("tool_calls").
        self.last_tool_calls: list[ToolCall] = []
        # Reasoning text Groq sent in its own field (delta.reasoning), never spoken. gpt-oss
        # sends some on every reply; Qwen with reasoning "none" should send none.
        self.last_reasoning = ""
        # Every request this client made, with its token counts if they came back (LlmRequest).
        # One client per call, so this is the call's LLM use.
        self.spent: list[LlmRequest] = []

    def _note(self, purpose: str, messages, tools, received: str) -> None:
        usage = self.last_usage
        cached = getattr(getattr(usage, "prompt_tokens_details", None), "cached_tokens", None) or 0
        self.spent.append(LlmRequest(
            purpose, f"{self.provider.lower()}:{self.model}", _texts(messages, tools), received,
            usage.prompt_tokens if usage is not None else None, cached,
            usage.completion_tokens if usage is not None else None))

    def _make_client(self, api_key: str, http_client: httpx.AsyncClient) -> AsyncGroq:
        return AsyncGroq(api_key=api_key, http_client=http_client)

    async def _create(self, **params):
        """One chat completions request: a stream of chunks, or the whole completion."""
        return await self._client.chat.completions.create(**params)

    @classmethod
    def _reasoning(cls, part) -> str:
        return getattr(part, cls._REASONING_FIELD, None) or ""

    async def stream_reply(self, messages: Sequence[ChatCompletionMessageParam],
                           tools: Sequence[dict] | None = None) -> AsyncIterator[str]:
        """Yield the assistant's reply to `messages` as text deltas, as soon as Groq produces them.

        `messages` is the full conversation history in OpenAI chat format, including
        the system prompt, e.g. [{"role": "system", ...}, {"role": "user", ...}].
        Stopping iteration early closes the stream, so Groq stops generating.

        With `tools` (OpenAI function definitions) the model may call one instead of, or after,
        writing text. The calls are not yielded: once the stream has ended they are in
        last_tool_calls, for the caller to run and send back with the next request.
        """
        self.last_usage = None
        self.last_finish_reason = None
        self.last_tool_calls = []
        self.last_reasoning = ""
        extra = dict(self._extra)
        if tools:
            extra.update(tools=list(tools), tool_choice="auto")
        stream = await self._create(
            model=self.model,
            messages=list(messages),
            temperature=self.temperature,
            max_tokens=self.max_tokens,
            stream=True,
            **extra,
        )
        calls = _ToolCallParts()
        reasoning: list[str] = []
        content: list[str] = []
        try:
            async with stream:
                async for chunk in stream:
                    if chunk.x_groq is not None:
                        if chunk.x_groq.error:
                            raise GroqLLMError(chunk.x_groq.error)
                        if chunk.x_groq.usage is not None:
                            self.last_usage = chunk.x_groq.usage
                    if getattr(chunk, "usage", None) is not None:  # the OpenAI place, should Groq move it there
                        self.last_usage = chunk.usage
                    if chunk.choices:
                        choice = chunk.choices[0]
                        if choice.finish_reason:
                            self.last_finish_reason = choice.finish_reason
                        if choice.delta.tool_calls:
                            calls.feed(choice.delta.tool_calls)
                        if (thought := self._reasoning(choice.delta)):
                            reasoning.append(thought)
                            self.last_reasoning = "".join(reasoning)
                        if choice.delta.content:
                            content.append(choice.delta.content)
                            yield choice.delta.content
            self.last_tool_calls = calls.calls()
        finally:  # also when the agent stops the reply early: it was still billed
            arguments = "".join(c.arguments for c in self.last_tool_calls)
            self._note("reply", messages, tools, "".join(content) + "".join(reasoning) + arguments)

    async def complete(self, messages: Sequence[ChatCompletionMessageParam], *, max_tokens: int | None = None,
                       temperature: float | None = None, purpose: str = "details") -> str:
        """The whole reply to `messages` as one string, not streamed: for work nobody is waiting
        to hear (voice_agent/details.py). `purpose`, for the call's cost: "details" after the
        call, "checklist" during it (voice_agent/goals.py), which counts with the replies."""
        self.last_usage = None
        response = await self._create(
            model=self.model,
            messages=list(messages),
            temperature=self.temperature if temperature is None else temperature,
            max_tokens=max_tokens or self.max_tokens,
            stream=False,
            **self._extra,
        )
        self.last_usage = response.usage
        self.last_finish_reason = response.choices[0].finish_reason if response.choices else None
        self.last_reasoning = self._reasoning(response.choices[0].message) if response.choices else ""
        text = (response.choices[0].message.content or "") if response.choices else ""
        self._note(purpose, messages, None, text + self.last_reasoning)
        return text

    async def aclose(self) -> None:
        await self._client.close()


class SarvamLLM(GroqLLM):
    """Sarvam's chat API (POST https://api.sarvam.ai/v2/chat/completions), through the same
    OpenAI-format client as Groq: same streaming, tool calls, usage and finish reasons.

    The differences, from docs.sarvam.ai (8 Dec 2026):
      * the key, the existing SARVAM_API_KEY, goes in api-subscription-key (Bearer is sent too);
      * reasoning is on by default for qwen38-27b, and turned off with reasoning_effort "none"
        (MIN_REASONING_EFFORT); reasoning text, if any, arrives in delta.reasoning_content;
      * token counts come in a last chunk with no choices, only when asked for with
        stream_options {"include_usage": true}.
    Rate limits are per request (50 a minute on pay-as-you-go for the "default models", qwen
    included), separate from Sarvam's speech-to-text and text-to-speech limits.
    """

    provider = "Sarvam"
    _REASONING_FIELD = "reasoning_content"

    def __init__(self, api_key: str, *, model: str = DEFAULT_MODELS["sarvam"],
                 temperature: float = DEFAULT_TEMPERATURES["sarvam"], **kwargs) -> None:
        super().__init__(api_key, model=model, temperature=temperature, **kwargs)

    def _make_client(self, api_key: str, http_client: httpx.AsyncClient) -> AsyncGroq:
        return AsyncGroq(api_key=api_key, base_url=SARVAM_BASE_URL, http_client=http_client,
                         default_headers={"api-subscription-key": api_key})

    async def _create(self, **params):
        body = {k: v for k, v in params.items() if v is not None}
        stream = bool(body.get("stream"))
        if stream:
            body["stream_options"] = {"include_usage": True}
        return await self._client.post(SARVAM_CHAT_PATH, body=body, cast_to=ChatCompletion,
                                       stream=stream, stream_cls=AsyncStream[ChatCompletionChunk])


def make_llm(settings, **kwargs) -> GroqLLM:
    """The LLM the settings name: LLM_PROVIDER (groq, the default, or sarvam) with LLM_MODEL and
    LLM_TEMPERATURE, or that provider's defaults. Groq uses GROQ_API_KEY, Sarvam the
    SARVAM_API_KEY its speech services already use."""
    provider = getattr(settings, "llm_provider", "groq") or "groq"
    model = settings.llm_model or DEFAULT_MODELS[provider]
    if "temperature" not in kwargs:
        temperature = getattr(settings, "llm_temperature", None)
        kwargs["temperature"] = DEFAULT_TEMPERATURES[provider] if temperature is None else temperature
    if provider == "sarvam":
        return SarvamLLM(settings.sarvam_api_key, model=model, **kwargs)
    return GroqLLM(settings.groq_api_key, model=model, **kwargs)
