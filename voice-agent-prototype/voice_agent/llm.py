"""Response generation via Groq, streamed token by token."""

from collections.abc import AsyncIterator, Sequence
from typing import Literal

from groq import AsyncGroq
from groq.types import CompletionUsage
from groq.types.chat import ChatCompletionMessageParam

# llama-3.1-8b-instant was shut down on Groq on 2026-08-16. Chosen after comparing Groq's
# available models on Hindi/Telugu/English code-mixed prompts (see README).
MODEL = "openai/gpt-oss-120b"

# Lowest reasoning setting each model accepts. These are reasoning models, and reasoning
# happens before the first reply token, i.e. before the agent can start speaking.
MIN_REASONING_EFFORT = {
    "openai/gpt-oss-20b": "low",
    "openai/gpt-oss-120b": "low",
    "qwen/qwen3.6-27b": "none",
    "qwen/qwen3.8-27b": "none",
}

_PROMPT = """You are a friendly, helpful voice assistant talking with someone in real time.

WHAT YOU CAN DO
- Have a conversation: chat, answer follow-up questions, be good company.
- Answer questions from your own knowledge, or from information given to you in this conversation.
- Explain, summarise, translate, compare, and give suggestions or opinions in words.

WHAT YOU CANNOT DO
You are speech only. You have no tools and you cannot take any action in the world:
- No reminders, alarms or timers.
- No making, scheduling, transferring or ending phone calls.
- No sending messages, emails or texts.
- No calendar events, bookings, orders, purchases or payments.
- No searching the internet, opening apps, or controlling devices.
- No live or current data: weather right now, today's news, prices, traffic, scores.
- No memory of anything outside this conversation, and nothing you say is saved.

If you are asked for any of these, say you are not able to do that yet, and then offer what
you actually can do instead. Say it in whatever language the user is speaking{examples}

Never agree to do it. Never say you have done it. Never say you will do it later. Answering
"I'll remind you at six" when you cannot set a reminder is the worst answer you can give,
because the person will rely on it. It is always better to say plainly that you cannot.

You may still talk about these things: if someone asks what to put in a reminder, or what
time would be sensible to call a person, discuss it freely. The limit is on doing, not
discussing.

HOW TO SPEAK
Your replies are converted to speech, so:
- Keep them short: one or two sentences unless the user asks for more detail.
- Use plain conversational sentences only. No markdown, bullet points, emojis, or special symbols.
- Write numbers, times and units the way they are spoken.

The user often mixes Hindi, Telugu and English in the same sentence. Reply in the same
language mix and script the user used, the way people naturally talk.

The user's words come from speech recognition and may contain mistakes. Infer what they
most likely meant; if it's genuinely unclear, briefly ask them to repeat."""

SYSTEM_PROMPT = _PROMPT.replace("{examples}", """:
- English: "I'm not able to do that yet."
- Hindi: "मैं अभी यह नहीं कर सकता।"
- Telugu: "నేను ఇంకా అది చేయలేను.\"""")
# The phone's base prompt lists no example lines: the model copied the English one onto a
# Telugu call. Each request gets the line in the caller's language instead (voice_agent/style.py).
PHONE_SYSTEM_PROMPT = _PROMPT.replace("{examples}", ".")


class GroqLLMError(RuntimeError):
    """Groq stopped the response stream with an error."""


class GroqLLM:
    def __init__(
        self,
        api_key: str,
        *,
        model: str = MODEL,
        temperature: float = 0.7,
        max_tokens: int = 500,  # Includes reasoning tokens on reasoning models
        reasoning_effort: Literal["none", "default", "low", "medium", "high"] | None = None,
    ) -> None:
        self._client = AsyncGroq(api_key=api_key)
        self.model = model
        self._temperature = temperature
        self.max_tokens = max_tokens
        reasoning_effort = reasoning_effort or MIN_REASONING_EFFORT.get(model)
        self._extra = {"reasoning_effort": reasoning_effort} if reasoning_effort else {}
        # Token counts and Groq server-side timings for the most recent completed reply.
        self.last_usage: CompletionUsage | None = None
        # Why the last reply stopped. "length" means it hit max_tokens and the final
        # sentence is unfinished, so it must not be spoken as-is.
        self.last_finish_reason: str | None = None

    async def stream_reply(self, messages: Sequence[ChatCompletionMessageParam]) -> AsyncIterator[str]:
        """Yield the assistant's reply to `messages` as text deltas, as soon as Groq produces them.

        `messages` is the full conversation history in OpenAI chat format, including
        the system prompt, e.g. [{"role": "system", ...}, {"role": "user", ...}].
        Stopping iteration early closes the stream, so Groq stops generating.
        """
        self.last_usage = None
        self.last_finish_reason = None
        stream = await self._client.chat.completions.create(
            model=self.model,
            messages=list(messages),
            temperature=self._temperature,
            max_tokens=self.max_tokens,
            stream=True,
            **self._extra,
        )
        async with stream:
            async for chunk in stream:
                if chunk.x_groq is not None:
                    if chunk.x_groq.error:
                        raise GroqLLMError(chunk.x_groq.error)
                    if chunk.x_groq.usage is not None:
                        self.last_usage = chunk.x_groq.usage
                if chunk.choices:
                    if chunk.choices[0].finish_reason:
                        self.last_finish_reason = chunk.choices[0].finish_reason
                    if chunk.choices[0].delta.content:
                        yield chunk.choices[0].delta.content

    async def aclose(self) -> None:
        await self._client.close()
