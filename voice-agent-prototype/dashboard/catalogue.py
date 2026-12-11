"""What can be hired: the kinds of business, the ready-made jobs for each, the voices, and what a
new employee starts with (its call script, the details it collects, what it never says).

Every kind of business can hire an employee that answers its enquiry calls. Solar's runs on the
solar template (its glossary, subsidy and survey lines, tested on real calls); every other kind's
on the general one, business_inbound, with the business's kind in its Identity and a few things
of its own never to say. The jobs that call out wait for outbound calling.

A job names the agent template it runs on (voice_agent/assets/templates/<template>.json): the
template's hand-written Style and Guardrails, its exact lines and its post-call details are
kept as they are (dashboard/compose.py); what the owner changes is the employee's name, its
opening line, its steps, the details it collects and what it never says.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field

from voice_agent import templates
from voice_agent.style import LANGUAGE_NAMES


@dataclass(frozen=True)
class Industry:
    key: str
    name: str
    mark: str  # its icon (dashboard/templates/_icons.html)
    available: bool = False
    kind: str = ""  # what the business is, for the prompt's Identity: "a clinic"
    answers: str = ""  # what callers ask about, for the job's description
    never_say: tuple[str, ...] = ()  # its own, after the general ones
    blurb: str = ""  # its card on the hiring page
    words: tuple[str, ...] = ()  # what an owner describing the job might say: match_industry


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
    Industry("real_estate", "Real estate", "building", True, "a real estate business",
             "projects, prices and site visits", ("Promising a price or a flat that is not in your facts",),
             "Plot, flat and villa enquiries, site visits",
             ("real estate", "plot", "flat", "villa", "apartment", "property", "site visit", "builder", "layout",
              "venture", "rent", "lease")),
    Industry("health", "Clinics & hospitals", "health", True, "a clinic", "timings, doctors and fees",
             ("Giving medical advice or a diagnosis",), "Appointments, doctor timings and fees",
             ("clinic", "hospital", "doctor", "dental", "dentist", "patient", "pharmacy", "diagnostic", "lab test",
              "physio", "eye", "skin", "health", "medical", "scan")),
    Industry("education", "Coaching & tuition", "book", True, "a coaching and tuition centre",
             "courses, batches and fees", ("Promising marks, ranks or results",),
             "Admissions, demo classes, batches and fees",
             ("coaching", "tuition", "school", "college", "course", "admission", "institute", "academy", "batch",
              "student", "class", "exam", "training")),
    Industry("vehicles", "Car & bike dealers", "car", True, "a car and bike dealership",
             "models, prices and test drives", ("Promising a delivery date",), "Test drives, prices and service bookings",
             ("car", "bike", "scooter", "showroom", "dealer", "test drive", "vehicle", "two wheeler", "ev ",
              "service centre", "service center")),
    Industry("building", "Interiors & building", "ruler", True, "an interiors and building business",
             "services, designs and estimates", (), "Site measurements, designs and estimates",
             ("interior", "construction", "contractor", "kitchen", "furniture", "renovation", "architect",
              "modular", "painting", "flooring")),
    Industry("local", "Salons, gyms & local services", "scissors", True, "a local services business",
             "services, timings and prices", (), "Bookings, timings and prices for any local service",
             ("salon", "spa", "gym", "fitness", "parlour", "parlor", "beauty", "yoga", "laundry", "repair", "plumber",
              "electrician", "pest", "cleaning", "tailor")),
    Industry("retail", "Jewellery & clothing", "gem", True, "a jewellery and clothing shop",
             "collections, prices and offers", ("Quoting today's gold rate unless it is in your facts",),
             "Collections, offers and store timings",
             ("jewellery", "jewelry", "gold", "silver", "saree", "sari", "clothing", "clothes", "boutique", "textile",
              "fashion", "store", "shop")),
    Industry("food", "Hotels & restaurants", "food", True, "a hotel and restaurant", "menus, rooms and bookings",
             (), "Table and room bookings, menus and timings",
             ("restaurant", "hotel", "cafe", "café", "catering", "food", "room", "banquet", "bakery", "resort",
              "table", "menu")),
    Industry("travel", "Travel & tours", "plane", True, "a travel and tours business", "packages, dates and prices",
             (), "Packages, dates and bookings",
             ("travel", "tour", "ticket", "holiday", "package", "trip", "visa", "flight", "pilgrimage")),
    Industry("finance", "Loans & insurance", "rupee", True, "a loans and insurance business",
             "loans, policies and documents", ("Promising a loan or a claim will be approved",),
             "Loan and insurance enquiries, documents and EMIs",
             ("loan", "insurance", "emi", "credit card", "policy", "finance", "mutual fund", "kyc", "bank",
              "gold loan")),
    Industry("solar", "Solar & rooftop power", "sun", True, "a rooftop solar company",
             "rooftop solar, subsidy and site surveys", (), "Rooftop solar enquiries, subsidy and site surveys",
             ("solar", "rooftop", "panel", "inverter", "subsidy")),
    Industry("other", "Any other business", "spark", True, "a business", "your business", (),
             "Describe it below, or start here and change it later"),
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

GENERAL_STEPS = (
    ("Greet and listen", "Say who you are and ask how you can help. Let them say why they called."),
    ("Understand the need", "Find out what they are looking for, in a question or two."),
    ("Answer from what you know", "Answer only from your knowledge. If the answer is not there, say the team "
                                  "will confirm it on the callback."),
    ("Take their details", "Ask for the details below, one at a time, skipping anything they already said."),
    ("Read back and close", "Read back their name and callback time once and ask if that is correct. "
                            "Thank them and say the team will call back."),
)
GENERAL_NEVER_SAY = ("Quoting a price that is not in your facts", "Promising a discount or an offer",
                     "Promising an exact callback time")


def _general_jobs(i: Industry) -> tuple[Job, ...]:
    """An industry's jobs on the general template: answering enquiries, and the two that call out."""
    return (
        Job(f"{i.key}_enquiry", i.key, "Answer enquiry calls", "Most used",
            f"Answers every call about {i.answers} from your own facts, and takes the caller's details "
            "for a callback from your team.",
            template="business_inbound", available=True,
            identity=("You are {name}, an AI phone assistant for {business}, " + i.kind + " in {city}. You answer "
                      "callers' questions about the business from what you know, and take their details so the "
                      "team can call them back. You are friendly, calm and helpful, like a polite local office "
                      "assistant. If asked, you say you are an AI."),
            steps=GENERAL_STEPS, required=("name", "need", "callback_time"),
            never_say=GENERAL_NEVER_SAY + i.never_say),
        Job(f"{i.key}_new_leads", i.key, "Call new enquiries within a minute", "Calls out",
            "Rings each new enquiry from your website or ads while they are still interested.",
            why_not="Comes with outbound calling."),
        Job(f"{i.key}_reminders", i.key, "Reminders and follow-ups", "Calls out",
            "Reminds customers of their appointment or visit and follows up on quotations.",
            why_not="Comes with outbound calling."),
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
    *(job for i in INDUSTRIES if i.key != "solar" for job in _general_jobs(i)),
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


def match_industry(words: str) -> str:
    """The kind of business an owner's own words describe, by the words each kind is known by:
    "answer calls for my dental clinic" -> "health"; "other" when none (or a tie) says which."""
    text = " ".join((words or "").lower().split())
    scores = {i.key: sum(len(re.findall(r"\b" + re.escape(w.strip()) + r"(?:s|es)?\b", text)) for w in i.words)
              for i in INDUSTRIES if i.words}
    best = max(scores.values(), default=0)
    found = [key for key, n in scores.items() if n == best]
    return found[0] if best and len(found) == 1 else "other"


def enquiry_job(industry_key: str) -> Job:
    """The industry's job that answers enquiry calls (any other business's for one not known)."""
    return job(f"{industry_key}_enquiry") or job("other_enquiry")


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


def with_words(start: Draft, words: str) -> Draft:
    """A template's starting point with the owner's own description of the job as its second
    step, "What this job is for" (what drafting does without the assistant)."""
    body = " ".join((words or "").split())[:LIMITS["body"]].strip()
    steps = [dict(s) for s in start.steps]
    if body:
        steps.insert(1, {"title": "What this job is for", "body": body})
    return Draft(steps=steps[:LIMITS["steps"]], fields=[dict(f) for f in start.fields], never_say=list(start.never_say))
