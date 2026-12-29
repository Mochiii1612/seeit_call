"""One agent's per-business settings (an "employee"): what it says, how it sounds, which
languages it answers in, and what it may state as fact.

    employee = load_employee(load_settings())    # EMPLOYEE in .env; unset means Trana
    employee.system_prompt, employee.greeting_clip, employee.voice, employee.facts, ...

One setting picks who answers every call: EMPLOYEE in .env, read at start-up.

  * Unset (or "default"): Trana, the general assistant, built from the constants below, .env
    and data/facts.json (FACTS_PATH on the server), exactly as before.
  * EMPLOYEE=<id>: the employee in EMPLOYEES_DIR/<id>/ (data/private/employees/ here,
    /opt/trana/data/employees/ on the server, never in git): employee.json names a template
    (voice_agent/assets/templates/, with its hand-written prompt) and the business, and
    facts.json is its own fact store, written by hand or made by ingest.py from the
    business's documents, and kept apart from Trana's.

Once employees live in Postgres, each published version becomes one of these, picked by the
dialled number; the call code that reads an EmployeeConfig does not change.
"""

from __future__ import annotations

import hashlib
import json
import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv

from voice_agent import templates
from voice_agent.config import Settings
from voice_agent.details import Detail
from voice_agent.stt import keyterms_for
from voice_agent.facts import FactStore, default_store
from voice_agent.goodbye import voice_dir
from voice_agent.language import SUPPORTED
from voice_agent.llm import PHONE_SYSTEM_PROMPT
from voice_agent.style import language_note, spoken_examples_on
from voice_agent.tts_backend import VoiceConfig, voice_from

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_ID = "default"  # Trana

# The default employee, Trana: a general phone assistant that explains Trana only when asked.
#
# A phone caller cannot skim. The first agent-mode test produced replies of 13.6 s and
# 21.8 s, which nobody sits through on a call, so the phone gets a stricter brief and a
# tighter cap than the desk pipeline. The sanitizer still trims to a whole sentence if the
# cap is hit, so a lower cap cannot cut a word in half.
PHONE_STYLE = (
    "\n\nYou are speaking on a phone call. Never read out a list. If there is more to say, say "
    "one useful thing and ask whether they want the detail. Only your first three sentences are "
    "spoken to the caller and anything after them is cut off, so put the answer first."
    # How to sound, in every language; the note for the caller's language is added per turn
    # (voice_agent/style.py).
    "\n\nHOW TO TALK ON THIS CALL\n"
    "- Reply in the language you opened the call in. Stay in it unless the caller asks for another language.\n"
    "- Speak like a polite local person on the phone, not like a newspaper or textbook.\n"
    "- Answer fully in 1-3 short sentences, about 45 words at most. A question only when you need one, "
    "at most one.\n"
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


def greeting_file(text: str, backend: str = "{backend}") -> str:
    """A file employee's greeting clip, named after what it says: a new greeting is a new
    file, recorded at start-up, never the old recording under the new words."""
    return f"phone_greeting_{backend}_{hashlib.sha256(text.encode()).hexdigest()[:10]}.wav"


@dataclass(frozen=True)
class EmployeeConfig:
    id: str  # "default" for Trana; the folder name under EMPLOYEES_DIR for the others
    system_prompt: str  # the whole system prompt, phone brief and identity included
    greeting_text: str
    nudge_text: str
    voice: VoiceConfig
    languages: tuple[str, ...]  # what it answers in; any other STT label is ignored
    facts: FactStore  # what it may state as fact (voice_agent/facts.py)
    business: str = "Trana"  # who it speaks for
    agent_name: str = ""  # what it calls itself ("Swathi"), for the opening of a call it makes; "" for Trana
    # Its example lines per language, (label, line) pairs; None: Trana's (voice_agent/style.py).
    examples: dict[str, tuple[tuple[str, str], ...]] | None = field(default=None, compare=False)
    web_search: bool = True  # offered the web search tool when TAVILY_API_KEY is set
    # True: the caller's area is one of the details it collects, so it is kept in the call's
    # record. False (Trana): the caller's city is used for this call only and blanked in every
    # log and record (voice_agent/location.py).
    keeps_locality: bool = False
    details: tuple[Detail, ...] = ()  # noted from the transcript after the call; none for Trana
    greeting_path: Path | None = None  # its own greeting clip; None: the shared one
    # False: its language notes leave out Trana's refusal line ("I'm not able to do that yet"),
    # because its own prompt says what to answer instead.
    refusal_line: bool = True
    # Its own lines for a language's style note, after the shared ones; none for Trana.
    style_notes: dict[str, str] = field(default_factory=dict, compare=False)
    # A sample call per language, (caller, reply) pairs, from its template (SPOKEN_EXAMPLES).
    conversations: dict[str, tuple[tuple[str, str], ...]] = field(default_factory=dict, compare=False)
    # Its exact lines per language, (label, line) pairs: the words its prompt's quoted English
    # lines are said in. The English ones are in the prompt, so only the others go in a note.
    exact_lines: dict[str, tuple[tuple[str, str], ...]] = field(default_factory=dict, compare=False)
    # The clip set its nudges and goodbyes come from (voice_agent/goodbye.py, clip_set_for):
    # "sarvam/rahul" for a dashboard employee with that voice's own set; "": its backend's.
    clip_set: str = ""
    # LIVE_LINES: its voice has no clip set of its own, so its goodbye and "are you there?" are spoken
    # live in its voice (and paid for on each call) instead of played in another voice's recording.
    live_lines: bool = False
    # Its business's name (and short form) and the areas it serves (the dashboard's "Areas you serve",
    # or "areas" in employee.json): sent to Sarvam as keyterms when STT_KEYTERMS is on, so the
    # caller's words for them are heard as written (stt.keyterms_for).
    stt_keyterms: tuple[str, ...] = ()
    # How it talks about prices (voice_agent/prices.py): "team" never says one, so a caller who asks the price is
    # noted for the team (call_records, unanswered_questions.kind 'price').
    price_policy: str = "say"

    @property
    def clips(self) -> str:
        """Its clip set, as voice_dir() and the goodbye loader take it."""
        return self.clip_set or self.voice.backend

    @property
    def clip_dir(self) -> Path:
        """Where this voice's cached nudge and goodbye clips live (and Trana's greeting)."""
        return voice_dir(self.clips)

    @property
    def greeting_clip(self) -> Path:
        return self.greeting_path or self.clip_dir / GREETING_CLIP

    @property
    def nudge_clip(self) -> Path:
        return self.clip_dir / NUDGE_CLIP

    def nudge_clip_for(self, language: str) -> Path:
        """The nudge in `language`: the English one is nudge_clip, others sit beside it."""
        if language == "en":
            return self.nudge_clip
        name = Path(NUDGE_CLIP)
        return self.clip_dir / f"{name.stem}_{language}{name.suffix}"

    @property
    def exact_line_texts(self) -> tuple[str, ...]:
        """All its exact lines, every language: the reply filter lets these past the length
        limit (voice_agent/sanitize.py). Empty for Trana."""
        return tuple(line for pairs in self.exact_lines.values() for _, line in pairs)

    def language_note(self, language: str) -> str:
        """How to sound in `language`, with this employee's own example lines."""
        return language_note(language, self.examples, refusal=self.refusal_line,
                             extra=self.style_notes.get(language, ""),
                             lines=() if language == "en" else self.exact_lines.get(language, ()),
                             conversation=self.conversations.get(language, ()) if spoken_examples_on() else ())


def default_employee(settings: Settings) -> EmployeeConfig:
    """Trana, with the voice from .env and the facts the dashboard edits.

    `facts` is the same store object the ops dashboard edits, so an edit there reaches the
    next call exactly as before.
    """
    return EmployeeConfig(
        id=DEFAULT_ID,
        system_prompt=PHONE_SYSTEM_PROMPT + PHONE_STYLE + (SEARCH_RULES if settings.tavily_api_key else ""),
        greeting_text=GREETING_TEXT,
        nudge_text=NUDGE_TEXT,
        voice=voice_from(settings),
        languages=SUPPORTED,
        facts=default_store(),
    )


# ------------------------------------------------------------------ choosing one


def employees_dir() -> Path:
    """Where the employees other than Trana live. Private: they hold a real business's
    documents, so the folder is git-ignored here and outside the code on the server."""
    return Path(os.getenv("EMPLOYEES_DIR") or ROOT / "data" / "private" / "employees")


def active_employee_id() -> str:
    """EMPLOYEE from .env or the environment; Trana's id when it is unset."""
    load_dotenv()
    chosen = (os.getenv("EMPLOYEE") or "").strip()
    return DEFAULT_ID if chosen.lower() in ("", DEFAULT_ID, "trana") else chosen


class EmployeeNotFound(RuntimeError):
    """EMPLOYEE names an employee whose folder or files are missing or broken."""


_STORES: dict[str, FactStore] = {}


def employee_store(employee_id: str) -> FactStore:
    """The fact store of `employee_id`, loaded once: the call and the dashboard share it, so a
    fact edited on /ops reaches the next call, as with Trana's."""
    if employee_id == DEFAULT_ID:
        return default_store()
    if employee_id not in _STORES:
        config, template, folder = _read(employee_id)
        path = folder / "facts.json"
        if not path.exists():
            raise EmployeeNotFound(f"EMPLOYEE={employee_id}: {path} is missing; write it, or make it "
                                  f"with ingest.py {employee_id}")
        store = FactStore(path, glossary=templates.glossary(template), only_facts=True)
        if not store.facts:
            raise EmployeeNotFound(f"EMPLOYEE={employee_id}: {path} has no facts")
        store.employee = config["business"]
        _STORES[employee_id] = store
    return _STORES[employee_id]


def active_store() -> FactStore:
    """The fact store of the employee EMPLOYEE picks, for the ops dashboard."""
    return employee_store(active_employee_id())


def load_employee(settings: Settings, employee_id: str | None = None) -> EmployeeConfig:
    """The employee who answers: `employee_id`, or EMPLOYEE from .env, or Trana.

    A missing or broken employee stops the agent at start-up with the reason, rather than
    letting it answer that business's callers as Trana.
    """
    employee_id = employee_id or active_employee_id()
    if employee_id == DEFAULT_ID:
        return default_employee(settings)
    config, template, folder = _read(employee_id)
    business, city = config["business"], (config.get("city") or "").strip()
    # Its own hand-written prompt, whole: none of Trana's base prompt or phone brief.
    prompt = templates.system_prompt(template, business, city)
    greeting = templates.fill(template["greeting"], business, city)
    examples = templates.examples(template, business, city)
    exact_lines = templates.exact_lines(template, business, city)
    if "{city}" in prompt + greeting + repr(examples) + repr(exact_lines):
        raise EmployeeNotFound(f"EMPLOYEE={employee_id}: template {config['template']!r} names the business's "
                               f"city; set \"city\" in employee.json")
    voice = voice_from(settings)
    return EmployeeConfig(
        id=employee_id,
        system_prompt=prompt,
        greeting_text=greeting,
        nudge_text=NUDGE_TEXT,  # the shared, recorded nudge: it names no one
        voice=voice,
        languages=tuple(template["languages"]),
        facts=employee_store(employee_id),
        business=business,
        examples=examples,
        web_search=bool(template.get("web_search", False)),
        keeps_locality=bool(template.get("keeps_locality", False)),
        refusal_line=bool(template.get("refusal_line", True)),
        style_notes=dict(template.get("style_notes") or {}),
        conversations=templates.conversations(template, business, city),
        exact_lines=exact_lines,
        details=tuple(Detail(d["key"], d["label"], d["ask"], bool(d.get("noted"))) for d in template.get("details", ())),
        stt_keyterms=tuple(keyterms_for(business, config.get("areas") or ())),
        # Its greeting names the business, so its clip lives with its other private files.
        greeting_path=folder / greeting_file(greeting, voice.backend),
    )


def _read(employee_id: str) -> tuple[dict, dict, Path]:
    """employee.json and its template, or EmployeeNotFound saying what is wrong."""
    if not employee_id.replace("-", "").replace("_", "").isalnum():
        raise EmployeeNotFound(f"EMPLOYEE={employee_id!r}: use letters, digits, - and _ only")
    folder = employees_dir() / employee_id
    try:
        config = json.loads((folder / "employee.json").read_text(encoding="utf-8"))
    except OSError:
        raise EmployeeNotFound(f"EMPLOYEE={employee_id}: no {folder / 'employee.json'}") from None
    except ValueError as exc:
        raise EmployeeNotFound(f"EMPLOYEE={employee_id}: {folder / 'employee.json'} is not valid JSON: {exc}") from None
    if not config.get("business") or not config.get("template"):
        raise EmployeeNotFound(f"EMPLOYEE={employee_id}: employee.json needs \"business\" and \"template\"")
    try:
        template = templates.load(config["template"])
    except (OSError, ValueError) as exc:
        raise EmployeeNotFound(f"EMPLOYEE={employee_id}: template {config['template']!r}: {exc}") from None
    return config, template, folder
