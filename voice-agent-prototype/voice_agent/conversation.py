"""Conversation memory for one call.

Every LLM request is built from the system prompt, the earlier exchanges of this call,
and what the caller just said. Memory lasts exactly one call: a new Conversation is made
when a call starts and thrown away when it ends.
"""

import math
from collections.abc import Sequence

from voice_agent.llm import SYSTEM_PROMPT

# History is trimmed to whichever limit is hit first. See Conversation for what that costs.
MAX_TURNS = 20
# Estimated tokens (~850-1,100 real). Sized from a simulated call at real pace (one request
# every 12 s): Groq's on-demand tier refills ~1,600 tokens between requests at that pace,
# and each request costs system prompt (~590) + history + utterance + reply (~250), so
# about 1,000 real tokens of history is what a fast call can sustain. Uncapped, the same
# simulation was throttled from turn 15, with 31-37 s waits before the first token.
MAX_HISTORY_TOKENS = 1200
# After the part of a reply the caller heard before talking over it, in the call's memory:
# "No worries. [cut off by the caller]". Only whole sentences are kept before it, and a reply
# with none heard is not kept at all (exotel_app.LoopbackCall.finish_turn). The old marker,
# " …", let fragments into the history, and on 8 Dec 2026 Qwen's replies after one shrank
# turn by turn ("… May I have", "Sure.", "Could", "", "").
CUT_OFF_MARKER = "[cut off by the caller]"


def estimate_tokens(text: str) -> int:
    """Conservative token count for gpt-oss-120b, without a tokenizer dependency.

    Script matters a lot: Telugu costs roughly twice what English does for the same
    length of text. The divisors were fitted to Groq's reported prompt_tokens for real
    replies from this agent (Sep 2026) so the estimate is never low -- on those replies
    it runs 0-30% high -- which means history is trimmed a little early rather than
    overrunning the budget. An earlier fit on short sentences undercounted real replies
    by up to 16%. +6 is the chat framing Groq adds per message.
    """
    ascii_chars = devanagari = other = 0
    for ch in text:
        if ch.isascii():
            ascii_chars += 1
        elif "\u0900" <= ch <= "\u097f":
            devanagari += 1
        else:
            other += 1
    return math.ceil(ascii_chars / 3.8 + devanagari / 2.4 + other / 2.1) + 6


class Conversation:
    """The completed exchanges of one call, oldest first.

    Only finished exchanges are recorded. A reply cut off by the Stop button ends the
    call, so it never is. The assistant side is the text that was actually spoken --
    after markdown stripping and token-cap trimming -- not the raw model output, so the
    model's memory of the call matches what the caller heard.

    History is capped two ways, oldest exchanges dropped first: at most `max_turns`
    exchanges, and at most `max_history_tokens` estimated tokens. The token budget is
    the one that matters on Groq's on-demand tier, which allows 8,000 tokens per minute
    in total: every request re-sends the system prompt and the whole history, and one
    long list-style reply can outweigh ten short exchanges, so a turn count alone does
    not bound the request size. Over the limit, Groq throttles (the SDK retries quietly,
    so it shows up as multi-second waits) or rejects a request outright. The newest
    exchange is always kept, even if it alone exceeds the budget, so the agent never
    forgets what it just said.

    Trimming is blunt: anything said only in a dropped exchange is forgotten, and the
    model does not know it has forgotten. In a long call, "how far is it from there?"
    stops resolving a city named at the start.

    `greeting`, the recorded line every call opens with, is the agent's first turn, before
    the history, and is never trimmed (~20 tokens). Without it the model did not know it had
    greeted, and greeted again in its first reply: 4 of 20 scenarios in the 7 Dec 2026 solar
    replay ("Hi! I'm the Example Solar assistant. The cost depends...").
    """

    def __init__(
        self,
        system_prompt: str = SYSTEM_PROMPT,
        max_turns: int = MAX_TURNS,
        max_history_tokens: int = MAX_HISTORY_TOKENS,
        greeting: str = "",
    ) -> None:
        self.system_prompt = system_prompt
        self.greeting = greeting.strip()
        self.max_turns = max_turns
        self.max_history_tokens = max_history_tokens
        self.dropped = 0  # exchanges removed by the cap so far
        self._exchanges: list[tuple[str, str]] = []

    @property
    def turns(self) -> int:
        """Earlier exchanges currently in context."""
        return len(self._exchanges)

    @property
    def history_tokens(self) -> int:
        """Estimated tokens of the exchanges currently in context."""
        return sum(self._exchange_tokens(e) for e in self._exchanges)

    @staticmethod
    def _exchange_tokens(exchange: tuple[str, str]) -> int:
        user, assistant = exchange
        return estimate_tokens(user) + (estimate_tokens(assistant) if assistant else 0)

    def messages(self, user_text: str, notes: Sequence[str] = ()) -> list[dict[str, str]]:
        """The full request for a new user utterance: system prompt, the call's notes, the
        greeting, history, utterance.

        `notes` are system messages that stay the same from one request of the call to the
        next (exotel_app.call_notes). They are not part of the call's memory, and trimming the
        history never touches them. Placing them before the history saves no tokens on Groq,
        which renders every system message at the top whatever its position (see exotel_app).
        """
        messages = [{"role": "system", "content": self.system_prompt}]
        messages += [{"role": "system", "content": note} for note in notes if note]
        if self.greeting:
            messages.append({"role": "assistant", "content": self.greeting})
        for user, assistant in self._exchanges:
            messages.append({"role": "user", "content": user})
            if assistant:
                messages.append({"role": "assistant", "content": assistant})
        messages.append({"role": "user", "content": user_text})
        return messages

    def record(self, user_text: str, assistant_text: str) -> None:
        """Add a finished exchange, dropping the oldest ones beyond either limit."""
        self._exchanges.append((user_text, assistant_text))
        while len(self._exchanges) > 1 and (
            len(self._exchanges) > self.max_turns or self.history_tokens > self.max_history_tokens
        ):
            del self._exchanges[0]
            self.dropped += 1
