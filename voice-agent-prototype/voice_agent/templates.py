"""Employee templates: what kind of employee it is, apart from which business it works for.

A template (voice_agent/assets/templates/<name>.json) names its hand-written system prompt
(a file next to it), and holds the greeting, the details noted after the call, the languages
and the example lines of one kind of employee. "{business}" and "{city}" in any of them are
the business's name and home city from that employee's employee.json (voice_agent/employee.py).

The prompt is used exactly as written. What changes from turn to turn is added by the call
(exotel_app.py), as it is for Trana: the facts, how to sound in the caller's language, the
time, a cut-off reply, and the reminder of which language to answer in.

    template = load("solar_inbound")
    system_prompt(template, "Example Solar", "Sampletown")   # the whole system prompt
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path

from voice_agent.facts import Glossary

TEMPLATE_DIR = Path(__file__).resolve().parent / "assets" / "templates"
REQUIRED = ("template", "prompt", "greeting", "languages")


def load(name: str) -> dict:
    """The template called `name`; ValueError if it is malformed or its prompt is missing."""
    if not name.replace("_", "").isalnum():
        raise ValueError(f"not a template name: {name!r}")
    template = json.loads((TEMPLATE_DIR / f"{name}.json").read_text(encoding="utf-8"))
    missing = [key for key in REQUIRED if not template.get(key)]
    if missing:
        raise ValueError(f"{name}.json is missing {', '.join(missing)}")
    if not (TEMPLATE_DIR / template["prompt"]).is_file():
        raise ValueError(f"{name}.json names a prompt file that does not exist: {template['prompt']}")
    return template


def fill(text: str, business: str, city: str = "") -> str:
    """`text` with the business named, and its city if there is one: without one "{city}"
    stays, for load_employee to refuse rather than tell callers about a blank."""
    text = text.replace("{business}", business)
    return text.replace("{city}", city) if city else text


def system_prompt(template: dict, business: str, city: str = "") -> str:
    """The template's hand-written system prompt, with the business and its city named."""
    return fill((TEMPLATE_DIR / template["prompt"]).read_text(encoding="utf-8").strip(), business, city)


def examples(template: dict, business: str, city: str = "") -> dict[str, tuple[tuple[str, str], ...]]:
    """Its example lines per language, as (label, line) pairs, with the business named."""
    return {language: tuple((label, fill(line, business, city)) for label, line in pairs)
            for language, pairs in (template.get("examples") or {}).items()}


def conversations(template: dict, business: str, city: str = "") -> dict[str, tuple[tuple[str, str], ...]]:
    """Its sample exchanges per language, as (caller, reply) pairs: how a call in that language
    sounds, for the model to copy the wording and length of (voice_agent/style.py)."""
    return {language: tuple((fill(caller, business, city), fill(reply, business, city)) for caller, reply in pairs)
            for language, pairs in (template.get("conversations") or {}).items()}


def exact_lines(template: dict, business: str, city: str = "") -> dict[str, tuple[tuple[str, str], ...]]:
    """Its exact lines per language, as (label, line) pairs in the template's order, with the
    business named: the words its prompt's quoted lines must be said in, in each language."""
    return {language: tuple((label, fill(line, business, city)) for label, line in lines.items())
            for language, lines in (template.get("exact_lines") or {}).items()}


# What a lead asked about, as (title, icon, words) for the Leads page (dashboard/leads.py enquiry): the
# first kind with one of its words in what they said wins, so a repair comes before a product. Any
# business's, unless its template has its own "enquiry_kinds" (the solar one: "Solar installation",
# "Subsidy & finance"; 17 Dec 2026: those showed on every business's leads).
GENERAL_ENQUIRY_KINDS = (
    ("Service request", "wrench", ("repair", "servic", "fix", "not working", "stopped", "complaint", "problem",
                                   "broken", "warranty", "maintenance")),
    ("Quotation", "tag", ("quote", "quotation", "price", "pricing", "cost", "rate", "estimate", "compar", "fee")),
    ("Site visit request", "home", ("visit", "survey", "inspection")),
    ("Appointment", "calendar", ("appointment", "booking", "book", "slot", "demo", "consult", "reserve")),
)


@lru_cache(maxsize=64)
def enquiry_kinds(name: str | None) -> tuple[tuple[str, str, tuple[str, ...]], ...]:
    """The template's lead kinds (its "enquiry_kinds": [[title, icon, [words]], ...]), else the general
    ones; the general ones too for no template (a lead added by hand) or one that cannot be read."""
    try:
        kinds = load(name).get("enquiry_kinds") if name else None
    except (OSError, ValueError):
        kinds = None
    if not kinds:
        return GENERAL_ENQUIRY_KINDS
    return tuple((str(title), str(icon), tuple(str(w).lower() for w in words)) for title, icon, words in kinds)


def glossary(template: dict) -> Glossary | None:
    """The template's glossary (callers' words in each language -> the documents' English
    words), for a store too big to send whole (voice_agent/facts.py); None if it has none."""
    name = template.get("glossary")
    return Glossary.load(TEMPLATE_DIR / name) if name else None
