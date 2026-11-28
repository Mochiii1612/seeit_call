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
from voice_agent.llm import SYSTEM_PROMPT
from voice_agent.tts_backend import VoiceConfig, voice_from

# The default employee, Trana. Moved here unchanged from exotel_app.py.
#
# A phone caller cannot skim. The first agent-mode test produced replies of 13.6 s and
# 21.8 s, which nobody sits through on a call, so the phone gets a stricter brief and a
# tighter cap than the desk pipeline. The sanitizer still trims to a whole sentence if the
# cap is hit, so a lower cap cannot cut a word in half.
PHONE_STYLE = (
    "\n\nYou are speaking on a phone call. Keep every reply to one or two short sentences, "
    "under about 30 words. Never read out a list. If there is more to say, say one useful "
    "thing and ask whether they want the detail. Only your first two sentences are spoken to "
    "the caller and anything after them is cut off, so put the answer first."
    # On the first real call it introduced itself as "ChatGPT, made by OpenAI".
    "\n\nYour name is Trana. You are Trana's AI voice assistant. If asked your name, who "
    "made you or who is behind you, say you are Trana's AI assistant. Never call yourself "
    "ChatGPT. Always be honest that you are an AI if asked."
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


def default_employee(settings: Settings) -> EmployeeConfig:
    """The one employee today: Trana, with the voice from .env and the facts the dashboard edits.

    `facts` is the same store object the ops dashboard edits, so an edit there reaches the
    next call exactly as before.
    """
    return EmployeeConfig(
        id="default",
        system_prompt=SYSTEM_PROMPT + PHONE_STYLE,
        greeting_text=GREETING_TEXT,
        nudge_text=NUDGE_TEXT,
        voice=voice_from(settings),
        languages=SUPPORTED,
        facts=default_store(),
    )
