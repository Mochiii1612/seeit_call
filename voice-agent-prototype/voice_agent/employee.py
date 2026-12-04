"""One agent's per-business settings (an "employee"): what it says, how it sounds, which
languages it answers in, and what it may state as fact.

    employee = default_employee(load_settings())
    employee.system_prompt, employee.greeting_clip, employee.voice, employee.facts, ...

Today there is exactly one, built from the constants below, .env and data/facts.json, so the
agent behaves as it always has. Once employees live in Postgres, each published version
becomes one of these, picked by the dialled number; the call code that reads an
EmployeeConfig does not change.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from voice_agent.config import Settings
from voice_agent.facts import FactStore, default_store
from voice_agent.goodbye import voice_dir
from voice_agent.language import SUPPORTED
from voice_agent.llm import PHONE_SYSTEM_PROMPT
from voice_agent.tts_backend import VoiceConfig, voice_from

# The default employee, Trana: a general phone assistant that explains Trana only when asked.
#
# A phone caller cannot skim. The first agent-mode test produced replies of 13.6 s and
# 21.8 s, which nobody sits through on a call, so the phone gets a stricter brief and a
# tighter cap than the desk pipeline. The sanitizer still trims to a whole sentence if the
# cap is hit, so a lower cap cannot cut a word in half.
PHONE_STYLE = (
    "\n\nYou are speaking on a phone call. Never read out a list. If there is more to say, say "
    "one useful thing and ask whether they want the detail. Only your first two sentences are "
    "spoken to the caller and anything after them is cut off, so put the answer first."
    # How to sound, in every language; the note for the caller's language is added per turn
    # (voice_agent/style.py).
    "\n\nHOW TO TALK ON THIS CALL\n"
    "- Reply in the caller's language. Stay in it until the caller switches.\n"
    "- Speak like a polite local person on the phone, not like a newspaper or textbook.\n"
    "- 1-2 short sentences per turn, about 20 words in total. One question at most.\n"
    "- Keep common English words as people actually say them: time, date, price, weather, news, "
    "match, phone, location, Sunday, okay.\n"
    # Asked only to make numbers "easy to hear", the model spelled them in Indian number words
    # and got them wrong: sixty two lakh came out as "six two lakh" or six lakh twenty
    # thousand. In English, as people say them on the phone, it copies them from the facts.
    "- Say numbers so they are easy to hear: prices, amounts, times and day names in English, "
    "as people do on the phone, never in Indian-language number words. Read phone numbers digit "
    "by digit, with a space between every digit.\n"
    "- If the caller code-mixes (for example Hinglish), reply in the same mix, not pure English."
    # A general assistant, not a salesperson: the business comes up only when asked, and then
    # only from its facts (FACTS_HEADER and the honesty rule in voice_agent/facts.py).
    "\n\nWHAT THIS CALL IS\n"
    "A normal, friendly conversation about whatever the caller wants: a question, advice, ideas "
    "or just a chat. It is not a sales call. Never promote Trana and never bring it up yourself. "
    "Only when the caller asks about Trana, explain it briefly, using only the Trana facts you "
    "are given; if the answer is not in them, say you don't have that information."
    # The answer is kept for this call only and never stored (voice_agent/location.py).
    "\n\nTHE CALLER'S CITY\n"
    "You do not know where the caller is. Only when the answer depends on it (weather, places "
    "nearby, local news or opening hours), ask once, politely, which city they are in. If they "
    "would rather not say, that is fine: answer in general terms and do not ask again. The time "
    "is the same all over India, so the time never needs their city."
    # On the first real call it introduced itself as "ChatGPT, made by OpenAI".
    "\n\nYour name is Trana. You are an agentic AI calling assistant from Trana. If asked your "
    "name, who made you or who is behind you, say you are Trana, an agentic AI calling assistant "
    "from Trana. Never call yourself ChatGPT. Always be honest that you are an AI if asked."
)
# Added only when a search provider is configured (TAVILY_API_KEY), so an agent without one
# pays no tokens for rules it cannot use. voice_agent/search.py enforces the limits.
SEARCH_RULES = (
    "\n\nWEB SEARCH\n"
    "When the web_search tool is offered, use it only for things you cannot know or that change: "
    "news, weather, prices, scores, opening hours. Never use it for chit-chat, general knowledge, "
    "the time or date, or questions about Trana. Search with a short query, adding the caller's "
    "city when it matters and you know it, then answer from the results."
)
GREETING_TEXT = "Hello, this is Trana. How can I help you today?"
# A caller who says nothing otherwise hears silence until they give up: the greeting plays,
# then nothing at all. The agent speaks up instead, twice, and then ends the call politely.
NUDGE_TEXT = "Are you there? Tell me how I can help."
# The cached recordings of those two lines, in each voice's clip folder (voice_agent/goodbye.py).
GREETING_CLIP = "phone_greeting.wav"
NUDGE_CLIP = "phone_nudge.wav"


@dataclass(frozen=True)
class EmployeeConfig:
    id: str  # "default" today; an employee version's id once they live in Postgres
    system_prompt: str  # the whole system prompt, phone brief and identity included
    greeting_text: str
    nudge_text: str
    voice: VoiceConfig
    languages: tuple[str, ...]  # what it answers in; any other STT label is ignored
    facts: FactStore  # what it may state as fact (voice_agent/facts.py)

    @property
    def clip_dir(self) -> Path:
        """Where this employee's cached greeting, nudge and goodbye clips live."""
        return voice_dir(self.voice.backend)

    @property
    def greeting_clip(self) -> Path:
        return self.clip_dir / GREETING_CLIP

    @property
    def nudge_clip(self) -> Path:
        return self.clip_dir / NUDGE_CLIP

    def nudge_clip_for(self, language: str) -> Path:
        """The nudge in `language`: the English one is nudge_clip, others sit beside it."""
        if language == "en":
            return self.nudge_clip
        name = Path(NUDGE_CLIP)
        return self.clip_dir / f"{name.stem}_{language}{name.suffix}"


def default_employee(settings: Settings) -> EmployeeConfig:
    """The one employee today: Trana, with the voice from .env and the facts the dashboard edits.

    `facts` is the same store object the ops dashboard edits, so an edit there reaches the
    next call exactly as before.
    """
    return EmployeeConfig(
        id="default",
        system_prompt=PHONE_SYSTEM_PROMPT + PHONE_STYLE + (SEARCH_RULES if settings.tavily_api_key else ""),
        greeting_text=GREETING_TEXT,
        nudge_text=NUDGE_TEXT,
        voice=voice_from(settings),
        languages=SUPPORTED,
        facts=default_store(),
    )
