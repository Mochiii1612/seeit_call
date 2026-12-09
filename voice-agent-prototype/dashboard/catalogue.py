"""What can be hired: the kinds of business, the ready-made jobs for each, the voices, and what a
new employee starts with (its call script, the details it collects, what it never says).

Only Solar is available; the other kinds of business show as "coming soon". Of the Solar jobs,
answering enquiry calls is available; the two that call out wait for outbound calling.

A job names the agent template it runs on (voice_agent/assets/templates/<template>.json): the
template's hand-written Style and Guardrails, its exact lines and its post-call details are
kept as they are (dashboard/compose.py); what the owner changes is the employee's name, its
opening line, its steps, the details it collects and what it never says.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from voice_agent import templates
from voice_agent.style import LANGUAGE_NAMES


@dataclass(frozen=True)
class Industry:
    key: str
    name: str
    mark: str
    available: bool = False


@dataclass(frozen=True)
class Job:
    key: str
    industry: str
    title: str
    tag: str
    description: str
    template: str = ""
    available: bool = False
    why_not: str = ""
    # Who it is, for the prompt's Identity: {name}, {business} and {city} are filled in.
    identity: str = ""
    steps: tuple[tuple[str, str], ...] = ()
    required: tuple[str, ...] = ()  # the template's detail keys it always asks for
    never_say: tuple[str, ...] = ()


@dataclass(frozen=True)
class Voice:
    key: str  # the Bulbul v3 speaker (voice_agent/tts_sarvam.py), or a CARTESIA_VOICES name (voice_agent/tts.py)
    name: str
    description: str
    gender: str = "female"  # which names it is offered (NAMES)
    backend: str = "sarvam"


INDUSTRIES = (
    Industry("solar", "Solar & rooftop power", "So", True),
    Industry("real_estate", "Real estate", "Re"),
    Industry("education", "Coaching & tuition", "Ed"),
    Industry("health", "Clinics & hospitals", "Cl"),
    Industry("vehicles", "Car & bike dealers", "Ve"),
    Industry("building", "Interiors & building", "Bu"),
    Industry("local", "Salons, gyms & local services", "Lo"),
    Industry("retail", "Jewellery & clothing", "Sh"),
    Industry("food", "Hotels & restaurants", "Fo"),
    Industry("travel", "Travel & tours", "Tr"),
    Industry("finance", "Loans & insurance", "Fi"),
    Industry("other", "Something else", "+"),
)

SOLAR_STEPS = (
    ("Greet and listen", "Say who you are and ask how you can help. Let them say why they called."),
    ("Home or business", "Find out whether the solar is for a home, a shop or a factory."),
    ("Answer from what you know", "Answer only from your knowledge. If the answer is not there, say the team "
                                  "will confirm it on the callback."),
    ("Offer the free site survey", "If they are interested, explain that the survey gives the exact system size "
                                   "and the quotation."),
    ("Take their details", "Ask for the details below, one at a time, skipping anything they already said."),
    ("Read back and close", "Read back their name, area and callback time once and ask if that is correct. "
                            "Thank them and say the team will call back."),
)

JOBS = (
    Job("solar_enquiry", "solar", "Answer enquiry calls", "Most used",
        "Answers every call about rooftop solar from your own facts, and takes the details for a free site survey.",
        template="solar_inbound", available=True,
        identity=("You are {name}, an AI phone assistant for {business}, a rooftop solar company in {city}. You "
                  "answer enquiries about rooftop solar and arrange a callback from the team for a free site "
                  "survey. You are friendly, calm and helpful, like a polite local office assistant. If asked, "
                  "you say you are an AI."),
        steps=SOLAR_STEPS,
        required=("name", "locality", "callback_time"),
        never_say=("Quoting a final price", "Promising the subsidy", "Promising an exact callback time",
                   "Promising a zero electricity bill")),
    Job("solar_new_leads", "solar", "Call new enquiries within a minute", "Calls out",
        "Rings each new enquiry from your website or ads while they are still interested.",
        why_not="Comes with outbound calling."),
    Job("solar_reminders", "solar", "Survey and quotation reminders", "Calls out",
        "Reminds customers of tomorrow's site survey and follows up on quotations.",
        why_not="Comes with outbound calling."),
)

VOICES = (
    Voice("priya", "Priya", "Female voice"),
    Voice("kavya", "Kavya", "Female voice"),
    Voice("rahul", "Rahul", "Male voice", "male"),
    Voice("aditya", "Aditya", "Male voice", "male"),
    # Cartesia sonic-3.6, a native Telugu voice. Greetings in it need CARTESIA_API_KEY in
    # /opt/callvilo/dashboard.env, and calls in it the agent's (./deploy.sh cartesia-key).
    Voice("divya", "Divya", "Female voice, Telugu-first (Cartesia)", "female", "cartesia"),
)

# Names offered for an employee, by its voice: common across India and easy to say in every
# language it speaks. The owner picks one or types their own.
NAMES = {
    "female": ("Asha", "Meera", "Divya", "Lakshmi", "Ananya", "Sneha", "Nandini", "Pooja", "Swathi", "Kavitha"),
    "male": ("Arjun", "Kiran", "Vikram", "Karthik", "Rohan", "Sai", "Varun", "Manoj", "Nikhil", "Harish"),
}
SUGGESTIONS = 3

STRICTNESS = {
    "flexible": ("Natural", "Follows the caller's lead and uses the steps as a guide. Never invents facts."),
    "balanced": ("Balanced", "Keeps to the steps, but answers questions as they come and then goes back to them."),
    "strict": ("Word for word", "Goes through the steps in order and says the opening line exactly."),
}

LIMITS = {"name": 40, "opening": 300, "title": 60, "body": 400, "steps": 12, "rule": 120, "rules": 12,
          "label": 60, "ask": 200, "fields": 15, "fact": 500, "facts": 200, "description": 1000,
          "business": 80, "area": 60, "areas": 40}


def industry(key: str) -> Industry | None:
    return next((i for i in INDUSTRIES if i.key == key), None)


def job(key: str) -> Job | None:
    return next((j for j in JOBS if j.key == key), None)


def jobs_for(industry_key: str) -> tuple[Job, ...]:
    return tuple(j for j in JOBS if j.industry == industry_key)


def voice(key: str) -> Voice:
    return next((v for v in VOICES if v.key == key), VOICES[0])


def name_suggestions(voice_key: str, taken: set[str] | frozenset[str] = frozenset(), n: int = SUGGESTIONS) -> list[str]:
    """`n` names for an employee with this voice, skipping names the workspace already uses
    (any case); the list starts again from the top if they are all taken."""
    names = NAMES[voice(voice_key).gender]
    used = {t.strip().lower() for t in taken}
    free = [x for x in names if x.lower() not in used]
    return (free + [x for x in names if x not in free])[:n]


def suggested_name(name: str) -> str | None:
    """Which voice's names `name` is one of ("female", "male"), or None for a name of the owner's own."""
    return next((g for g, names in NAMES.items() if name in names), None)


def languages(the_job: Job) -> tuple[str, ...]:
    """The languages its template speaks, in the template's order."""
    return tuple(templates.load(the_job.template)["languages"]) if the_job.template else ()


def language_name(code: str) -> str:
    return LANGUAGE_NAMES.get(code, code)


def details(the_job: Job) -> list[dict]:
    """The details its template notes after a call, required first-asked ones marked."""
    template = templates.load(the_job.template)
    return [{"key": d["key"], "label": d["label"], "ask": d["ask"], "required": d["key"] in the_job.required}
            for d in template.get("details", ())]


def opening_line(the_job: Job, language: str, business: str, city: str = "") -> str:
    """The opening line a new employee starts with: its template's greeting example in that
    language (the owner changes it at review)."""
    template = templates.load(the_job.template)
    examples = templates.examples(template, business, city)
    for label, line in examples.get(language, ()):
        if label == "Greeting":
            return line
    return templates.fill(template["greeting"], business, city)


@dataclass
class Draft:
    """What a new employee starts with, from a job or from the owner's own words."""
    steps: list[dict] = field(default_factory=list)
    fields: list[dict] = field(default_factory=list)
    never_say: list[str] = field(default_factory=list)


def starting_point(the_job: Job) -> Draft:
    return Draft(steps=[{"title": t, "body": b} for t, b in the_job.steps], fields=details(the_job),
                 never_say=list(the_job.never_say))
