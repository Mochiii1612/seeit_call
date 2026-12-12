"""Hire flow v2's guard: nothing drafted reaches the owner, let alone a caller, unless it comes
from the owner's words or their website (dashboard/grounding.py, dashboard/drafting.py).

The rule this file exists for: **every number in a draft must appear in the owner's input or the
website.** sourced_numbers() checks a whole draft against that rule; it is run on drafts made by
the rules, by a model that copies faithfully, and by one that invents prices, hours, phone
numbers and names. It is also run on a draft broken on purpose, to show the check itself fails.

No database, no network, no paid request: the "model" is a fixed reply.

    python test_grounding.py
"""

import asyncio
import json
import sys

from dashboard import assistant, catalogue, drafting, grounding

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:300]}" if detail != "" and not ok else ""))


# ------------------------------------------------------------------ made-up business, made-up site

WORDS = ("Example Dental Clinic, open 10 am to 8 pm, Monday to Saturday. Cleaning is ₹800 and a root canal starts "
         "at ₹4,500. Call the front desk on 98765 43210. Answer calls in Telugu and English, tell callers our "
         "timings and fees, and take their name and a good time for the doctor's team to call back.")
PASSAGES = [
    {"text": "Example Dental Clinic has served families since 2012 with two dentists and a hygienist.",
     "source": "From: About page"},
    {"text": "Braces start from ₹1.5 lakh, paid in 6 monthly instalments.", "source": "From: Treatments page"},
    {"text": "Teeth whitening in a single 45-minute visit. Free check-up for children under 12.",
     "source": "From: Treatments page"},
]


def sources() -> list[drafting.Source]:
    return drafting.sources_from(WORDS, PASSAGES)


def given_texts() -> list[str]:
    """What the owner gave: their words and the website's passages, as they were read."""
    return [WORDS] + [p["text"] for p in PASSAGES]


def drafted_texts(draft: drafting.EmployeeDraft) -> list[tuple[str, str]]:
    """(where, text) for everything in a draft that a caller or the owner reads as the draft's."""
    out = [("fact", f.text) for f in draft.facts]
    out += [("greeting", draft.greeting), ("job", draft.job_line), ("business", draft.business_name)]
    out += [("question", q) for _, q in draft.gaps]
    template = catalogue.details(draft.job)
    out += [("detail", f"{f['label']} {f['ask']}") for f in draft.fields if f not in template]
    out += [("rule", r) for r in draft.never_say if r not in draft.job.never_say]
    return [(where, text) for where, text in out if text]


def sourced_numbers(draft: drafting.EmployeeDraft, given: list[str]) -> list[str]:
    """Every number in the draft that is in neither the owner's input nor the website: [] passes."""
    return [f"{where}: {n!r} in {text!r}" for where, text in drafted_texts(draft)
            for n in grounding.unsupported_numbers(text, given)]


# ------------------------------------------------------------------ numbers


def numbers() -> None:
    print("numbers: the same number, however it is written")
    have = ["Systems from 1 kW start at ₹55,000. A 3 kW system is ₹1,50,000 before subsidy. Open 9 AM - 6 PM, "
            "Monday to Saturday. Call +91 98765 43210 or 0123-4567890. Since 2015. PIN 123456. Save up to 40%."]
    same = ["3 kW costs ₹1.5 lakh", "₹150000 for 3 kW", "open 9 to 6", "open 9:00 am to 6:00 pm", "call 9876543210",
            "call 98765-43210", "call 01234567890", "since 2015", "PIN 123 456".replace(" ", ""), "40% off your bill",
            "from ₹55k", "₹55,000.00", "౯ am to ౬ pm", "९ बजे"]
    for text in same:
        check(f"{text!r}: found", grounding.unsupported_numbers(text, have) == [],
              grounding.unsupported_numbers(text, have))
    different = [("₹45,000 for 3 kW", ["45,000"]), ("open 9 am to 9 pm", ["9 pm"]), ("a 5 kW system", ["5"]),
                 ("call 98765 43211", ["98765 43211"]), ("since 2016", ["2016"]), ("save up to 50%", ["50"]),
                 ("₹1.5 crore", ["1.5 crore"]), ("delivered in five days", ["five"]), ("1.5", ["1.5"]),
                 ("12345678 rupees", ["12345678"])]
    for text, missing in different:
        check(f"{text!r}: {missing} not found", grounding.unsupported_numbers(text, have) == missing,
              grounding.unsupported_numbers(text, have))
    check("'20% off' is not '8 pm': only 1 to 12 stand for a time", grounding.unsupported_numbers(
          "20% off", ["open 10 am to 8 pm"]) == ["20"] and grounding.unsupported_numbers("open 10 to 8", [
          "open 10 am to 8 pm"]) == [] and grounding.unsupported_numbers("closes at 8 pm", ["closes at 8"]) == [])
    check("words that only look like numbers are not: two-wheeler, someone, one", grounding.numbers_in(
          "Two-wheeler loans for someone, one at a time") == [], grounding.numbers_in("Two-wheeler loans for someone"))
    check("no numbers, nothing to find", grounding.unsupported_numbers("We fit rooftop solar.", []) == [])
    check("marked on the page: the numbers and only them", grounding.segments("Fees ₹500, call 98765 43210") == [
          ("Fees ₹", False), ("500", True), (", call ", False), ("98765 43210", True)], grounding.segments("Fees ₹500"))
    check("Telugu digits are marked where they are", grounding.segments("₹౫౦౦ మాత్రమే") == [
          ("₹", False), ("౫౦౦", True), (" మాత్రమే", False)], grounding.segments("₹౫౦౦ మాత్రమే"))

    print("\nquotes: word for word, or not at all")
    source = PASSAGES[1]["text"]
    for quote, found in [("Braces start from ₹1.5 lakh, paid in 6 monthly instalments.", True),
                         ("braces start from ₹1.5 lakh paid in 6 monthly instalments", True),
                         ("Braces start from ₹1.5 lakh … 6 monthly instalments", True),
                         ("Braces start from ₹1 lakh", False), ("Braces cost ₹1.5 lakh", False),
                         ("6 monthly", False), ("", False), ("monthly instalments ... Braces", False)]:
        check(f"{quote!r}: {'found' if found else 'not found'}", grounding.quote_found(quote, source) is found)


# ------------------------------------------------------------------ drafts


FAITHFUL = {
    "industry": "health", "business_name": "Example Dental Clinic", "languages": ["te", "en"],
    "greeting": "Namaskaram, this is {name} from {business}. How can I help?",
    "job": "Answer patients' calls, tell them timings and fees, and take their name for a call back.",
    "facts": [
        {"topic": "hours", "text": "The clinic is open 10 am to 8 pm, Monday to Saturday.",
         "quote": "open 10 am to 8 pm, Monday to Saturday", "from": 0, "risk": ""},
        {"topic": "prices", "text": "Cleaning costs ₹800.", "quote": "Cleaning is ₹800", "from": 0, "risk": ""},
        {"topic": "prices", "text": "A root canal starts at ₹4,500.", "quote": "a root canal starts at ₹4,500",
         "from": 0, "risk": ""},
        {"topic": "prices", "text": "Braces start from ₹1.5 lakh, in 6 monthly instalments.",
         "quote": "Braces start from ₹1.5 lakh, paid in 6 monthly instalments.", "from": 2, "risk": ""},
        {"topic": "services", "text": "Teeth whitening takes a single 45-minute visit.",
         "quote": "Teeth whitening in a single 45-minute visit.", "from": 3, "risk": "A promise about time"},
    ],
    "missing": [{"topic": "location", "question": "Where is the clinic?"},
                {"topic": "other", "question": "Do you accept insurance?"}],
    "fields": [{"label": "Treatment", "ask": "which treatment they are asking about", "required": False}],
    "never_say": ["Giving a diagnosis over the phone"],
}

INVENTED = {
    "industry": "health", "business_name": "Smile Care Dental Hospital", "languages": ["te", "xx"],
    "greeting": "Welcome to {business}, open 24 hours! I am {name}.",
    "job": "Answer calls and offer 20% off on the first visit.",
    "facts": [
        # A price that is nowhere: its quote is real, its number is not.
        {"topic": "prices", "text": "A root canal costs ₹3,999.", "quote": "a root canal starts at ₹4,500", "from": 0},
        # Hours that are nowhere, with a quote that is nowhere either.
        {"topic": "hours", "text": "Open on Sundays 9 am to 1 pm.", "quote": "Open on Sundays 9 am to 1 pm", "from": 0},
        # A phone number one digit off.
        {"topic": "contact", "text": "Call the front desk on 98765 43219.", "quote": "Call the front desk on 98765 43210.",
         "from": 0},
        # A real fact quoted from the wrong source: found in the right one, kept.
        {"topic": "services", "text": "Free check-up for children under 12.",
         "quote": "Free check-up for children under 12.", "from": 1},
        # A source that does not exist.
        {"topic": "other", "text": "Parking is free.", "quote": "Parking is free.", "from": 42},
        # Not a dict, an empty text, a fact already given.
        "Open all week", {"topic": "prices", "text": "", "quote": "Cleaning is ₹800", "from": 0},
        {"topic": "prices", "text": "Cleaning costs ₹800.", "quote": "Cleaning is ₹800", "from": 0},
        {"topic": "prices", "text": "Cleaning costs ₹800.", "quote": "Cleaning is ₹800", "from": 0},
    ],
    "missing": [{"topic": "prices", "question": "Is the ₹2,000 package still on?"}, "nonsense"],
    "fields": [{"label": "Budget", "ask": "whether it is above ₹10,000", "required": True},
               {"label": "Name", "ask": "their name"}, {"label": "Preferred dentist", "ask": "who they'd like to see"}],
    "never_say": ["Promising 100% painless treatment", "Discounts"],
}


def drafts() -> None:
    print("\na faithful draft")
    draft = drafting.ground(FAITHFUL, sources(), WORDS, by="sarvam")
    check("every fact kept, nothing dropped", len(draft.facts) == 5 and draft.dropped == [], draft.dropped)
    check("each fact names its source", [f.source.n for f in draft.facts] == [0, 0, 0, 2, 3]
          and draft.facts[3].source.label == "From: Treatments page" and draft.facts[0].source.label == "Your words")
    check("the business's name as the owner wrote it", draft.business_name == "Example Dental Clinic")
    check("a clinic's enquiry job", draft.job.key == "health_enquiry")
    check("Telugu first, as the owner asked; every language the template speaks after",
          draft.languages[:2] == ["te", "en"] and set(draft.languages) == set(catalogue.languages(draft.job)), draft.languages)
    check("its greeting and job kept", "{business}" in draft.greeting and draft.job_line.startswith("Answer"))
    check("a promise flagged, and left unticked for the owner", draft.facts[4].flag and not draft.facts[4].enabled)
    check("questions: the model's, then services and location only if nothing covers them",
          [t for t, _ in draft.gaps] == ["location", "other"], draft.gaps)
    check("details: the template's first, then the model's", [f["label"] for f in draft.fields][-1] == "Treatment"
          and draft.fields[:len(catalogue.details(draft.job))] == catalogue.details(draft.job))
    check("rules: the job's, then the owner's", draft.never_say[-1] == "Giving a diagnosis over the phone")
    check("EVERY NUMBER IN THE DRAFT IS IN THE OWNER'S WORDS OR THE WEBSITE", sourced_numbers(draft, given_texts()) == [],
          sourced_numbers(draft, given_texts()))

    print("\na draft that invents")
    draft = drafting.ground(INVENTED, sources(), WORDS, by="sarvam")
    texts = [f.text for f in draft.facts]
    check("the made-up price is not a fact", not any("3,999" in t for t in texts), texts)
    check("  it is a question for the owner on its topic", ("prices", drafting.TOPIC_QUESTIONS["prices"]) in draft.gaps,
          draft.gaps)
    check("the made-up hours (a quote that is nowhere) are not a fact", not any("Sunday" in t for t in texts))
    check("the phone number one digit off is not a fact", not any("43219" in t for t in texts))
    check("a real fact quoted from the wrong source is kept, with the right source",
          any(f.text.startswith("Free check-up") and f.source.n == 3 for f in draft.facts))
    check("a fact from a source that doesn't exist is dropped", "Parking is free." not in texts)
    check("a fact given twice is kept once", texts.count("Cleaning costs ₹800.") == 1)
    check("a business name no source has is not used", draft.business_name == ""
          and any(what.startswith("business name") for what, _ in draft.dropped))
    check("a greeting with a number of its own: the template's instead", draft.greeting == "")
    check("a job line with a number of its own: none", draft.job_line == "")
    check("an unknown language is ignored", "xx" not in draft.languages and draft.languages[0] == "te")
    check("a question with a made-up number is dropped", not any("2,000" in q for _, q in draft.gaps))
    check("hours and location: no fact covers them, so they are asked", {"hours", "location"} <= {t for t, _ in draft.gaps})
    check("a detail with a made-up number is dropped, one the template has isn't repeated",
          [f["label"] for f in draft.fields][len(catalogue.details(draft.job)):] == ["Preferred dentist"], draft.fields)
    check("a rule with a number of its own is dropped", draft.never_say[-1] == "Discounts", draft.never_say)
    check("EVERY NUMBER IN THE DRAFT IS IN THE OWNER'S WORDS OR THE WEBSITE", sourced_numbers(draft, given_texts()) == [],
          sourced_numbers(draft, given_texts()))

    print("\nthe check itself fails on a bad draft")
    bad = drafting.ground(FAITHFUL, sources(), WORDS)
    bad.facts[1].text = "Cleaning costs ₹900."
    bad.greeting = "Welcome, we are open 24 hours."
    found = sourced_numbers(bad, given_texts())
    check("a number changed after the guard is caught", len(found) == 2 and "900" in found[0] and "24" in found[1], found)

    print("\nnot a draft at all")
    for raw in (None, [], "text", {"facts": "none", "missing": 3, "fields": None, "languages": "te"}):
        d = drafting.ground(raw, sources(), WORDS)
        check(f"{type(raw).__name__}: a draft with no facts, the three core questions, the template's details",
              d.facts == [] and {t for t, _ in d.gaps} == set(drafting.CORE_TOPICS) and d.fields == catalogue.details(d.job))

    print("\nthe rules (the assistant off): free, and nothing but what was given")
    draft = drafting.ground(drafting.rules_draft(WORDS, sources()), sources(), WORDS)
    texts = [f.text for f in draft.facts]
    check("the owner's sentences that state something are facts", any(t.startswith("Example Dental Clinic, open") for t in texts)
          and "Cleaning is ₹800 and a root canal starts at ₹4,500." in texts, texts)
    check("their instructions to the assistant are not", not any(t.startswith("Answer calls") for t in texts))
    check("each website passage is a fact, with its page", sum(f.source.kind == "website" for f in draft.facts) == 3)
    check("topics by the words: prices, hours", {"prices", "hours"} <= {f.topic for f in draft.facts},
          [(f.topic, f.text[:30]) for f in draft.facts])
    check("the languages the owner named, in their order", draft.languages[:2] == ["te", "en"], draft.languages)
    check("a clinic", draft.job.key == "health_enquiry")
    check("location asked: nothing covers it", "location" in {t for t, _ in draft.gaps})
    check("EVERY NUMBER IN THE DRAFT IS IN THE OWNER'S WORDS OR THE WEBSITE", sourced_numbers(draft, given_texts()) == [],
          sourced_numbers(draft, given_texts()))
    check("languages named in their own script", drafting.languages_named("తెలుగు మరియు English లో మాట్లాడండి") == ["te", "en"])
    check("an answer reads as a fact", drafting.answer_fact("hours", "x?", "10 to 8, Monday to Saturday")
          == "Opening hours: 10 to 8, Monday to Saturday"
          and drafting.answer_fact("other", "Do you accept insurance?", "Yes, most") == "Do you accept insurance: Yes, most")


# ------------------------------------------------------------------ the model's requests


class FakeLLM:
    """Answers each request with the next of `replies`; keeps what it was asked."""
    model = "fake-model"

    def __init__(self, *replies: str) -> None:
        self.replies, self.asked, self.last_usage = list(replies), [], None

    async def complete(self, messages, max_tokens=0, temperature=0.0):
        self.asked.append((messages, max_tokens))
        return self.replies.pop(0) if self.replies else ""


def requests() -> None:
    print("\nthe model's requests")
    llm = FakeLLM("```json\n" + json.dumps(FAITHFUL) + "\n```")
    found = asyncio.run(assistant.LlmAssistant(llm, "sarvam").draft_employee(sources(), list(drafting.TOPICS), None,
                                                                            city="Sampletown"))
    system, user = llm.asked[0][0][0]["content"], llm.asked[0][0][1]["content"]
    check("one request for a small site", len(llm.asked) == 1 and found["business_name"] == "Example Dental Clinic")
    check("  the sources numbered, the owner's words first", "[0] (The owner) Example Dental Clinic" in user
          and "[2] (From: Treatments page) Braces" in user and "The business is in Sampletown." in user, user[:300])
    check("  the topics, kinds of business and languages filled in", "services, prices, hours" in system
          and "health (Clinics & hospitals)" in system and "te (Telugu)" in system and "TOPICS" not in system)
    check("  it forbids inventing and asks for word-for-word quotes",
          "Never add, guess" in system and "character for character" in system and "Never answer one yourself" in system)

    many = drafting.sources_from(WORDS, [{"text": f"Passage number {n} about the clinic.", "source": "From: Home page"}
                                         for n in range(1, 61)])
    llm = FakeLLM(json.dumps(FAITHFUL), json.dumps({"facts": [{"topic": "other", "text": "Passage number 55 about the clinic.",
                                                               "quote": "Passage number 55 about the clinic.", "from": 55}]}))
    found = asyncio.run(assistant.LlmAssistant(llm, "sarvam").draft_employee(many, list(drafting.TOPICS)))
    check("a big site: a second request for the passages past the first 40, facts only",
          len(llm.asked) == 2 and "[41]" in llm.asked[1][0][1]["content"] and "[0]" not in llm.asked[1][0][1]["content"]
          and found["facts"][-1]["from"] == 55)
    check("  and that fact is checked like the rest", any(
          f.text.startswith("Passage number 55") for f in drafting.ground(found, many, WORDS).facts))

    llm = FakeLLM("Sorry, I can't help with that.")
    try:
        asyncio.run(assistant.LlmAssistant(llm, "sarvam").draft_employee(sources(), list(drafting.TOPICS)))
        check("a reply with no draft in it: said so", False)
    except assistant.NotAvailable as exc:
        check("a reply with no draft in it: said so, nothing made up", "could not draft" in str(exc))
    check("off and the stand-in draft nothing (the rules do)",
          asyncio.run(assistant.RulesAssistant().draft_employee(sources(), [])) is None
          and asyncio.run(assistant.FakeAssistant().draft_employee(sources(), [])) is None)
    draft = asyncio.run(drafting.make_draft(assistant.LlmAssistant(FakeLLM(json.dumps(INVENTED)), "sarvam"), WORDS, sources()))
    check("make_draft: the model's draft, checked", draft.by == "sarvam" and not any("3,999" in f.text for f in draft.facts)
          and sourced_numbers(draft, given_texts()) == [])
    draft = asyncio.run(drafting.make_draft(assistant.RulesAssistant(), WORDS, sources()))
    check("make_draft with the assistant off: the rules'", draft.by == "rules" and draft.facts)


def main() -> None:
    numbers()
    drafts()
    requests()
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
