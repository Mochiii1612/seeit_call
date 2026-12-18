"""Hire flow v2: an employee drafted from the owner's description (and their website), with
every fact checked against the words it came from.

    sources = sources_from(words, passages)                      # [0] their words, [1..] the site
    draft = await make_draft(assistant, words, sources, meter)   # EmployeeDraft, checked
    draft.facts, draft.gaps, draft.dropped                       # kept, "needs your answer", refused

Who writes it:
  - the assistant (ASSISTANT=sarvam): one paid request for the owner's words and up to
    PASSAGES_PER_REQUEST of the site's passages, one more for the rest (MAX_PASSAGES at most);
  - with the assistant off or the stand-in (production until it is turned on; a laptop): fixed
    rules (rules_draft), free: the owner's sentences that state something and the site's
    passages as facts, the template's script and details.
Either way, ground() checks what came back before anything is saved:
  - a fact must quote the source it came from, word for word (grounding.quote_found): if the
    quote is in none of the sources, the fact is dropped;
  - every number in a fact must be in its quote (grounding.unsupported_numbers): a fact with a
    number that isn't becomes a "needs your answer" question on its topic instead;
  - the greeting, the job line, the details to ask for, the rules and the questions may carry
    no number the sources don't have: the ones that do are dropped (the greeting falls back to
    the template's);
  - the business's name is kept only if a source writes it;
  - services, hours and location always get a question when no fact covers them.
So nothing the owner didn't give, and the website doesn't say, is shown as a fact.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field

from dashboard import catalogue, grounding
from dashboard.assistant import flagged
from dashboard.compose import clean_line
from voice_agent.stt import web_address
from voice_agent.style import LANGUAGE_NAMES

log = logging.getLogger(__name__)

OWNER_LABEL = "Your words"
PASSAGES_PER_REQUEST = 40
MAX_PASSAGES = 80
MAX_FACTS = 60
MAX_GAPS = 10
MAX_EXTRA_FIELDS = 5
MAX_EXTRA_RULES = 4
QUOTE_CHARS = 600
QUESTION_CHARS = 200

TOPICS = {"services": "Services", "prices": "Prices", "hours": "Hours", "location": "Location",
          "contact": "Contact", "other": "Other"}
CORE_TOPICS = ("services", "hours", "location")
TOPIC_QUESTIONS = {
    "services": "What do you offer? Name your main services or products.",
    "prices": "What are your prices or fees, exactly as callers should hear them?",
    "hours": "What are your opening hours, and which days are you closed (weekly off, holidays)?",
    "location": "Where are you? Give the address, or a landmark callers know.",
    "contact": "Which number or WhatsApp should callers use to reach your team?",
    "other": "What else should callers be told?",
}
# How an answer to a question reads as a fact: "Opening hours: 9 to 6, Monday to Saturday".
ANSWER_LEADS = {"services": "Services", "prices": "Prices", "hours": "Opening hours", "location": "Address",
                "contact": "Contact"}

# A greeting that sounds like the employee rang the caller ("this is Nandini calling for ...") is
# dropped for the template's own: callers rang the business (17 Dec 2026).
_OUTGOING = re.compile(r"\b(?:calling|ringing|phoning)\s+(?:for|from|on behalf of)\b|\bcalled you\b", re.IGNORECASE)


def answers_the_phone(greeting: str) -> bool:
    """True if `greeting` reads as answering an incoming call (not as one the employee made)."""
    return _OUTGOING.search(greeting) is None

# The owner's sentences that tell the assistant what to do are not facts to tell callers.
_INSTRUCTION = re.compile(r"^(?:please\s+)?(?:answer|take|ask|tell|collect|book|call|say|help|handle|greet|speak|talk|"
                          r"note|get|find|explain|reply|respond|pick|attend|make sure|don'?t|do not|never|always|"
                          r"it should|he should|she should|they should|the (?:assistant|employee|agent))\b", re.I)
_STATES = re.compile(r"\b(?:we|our|us|i|my|is|are|was|has|have|open|opens|closed|located|offer|offers|provide|"
                     r"provides)\b|\d|₹", re.I)
_TOPIC_RULES = (
    ("prices", re.compile(r"₹|\brs\.?\s?\d|\bprices?\b|\bcosts?\b|\bfees?\b|\bcharges?\b|\brates?\b|\brupees\b|"
                          r"\blakhs?\b|\b\d[\d,]*\s?/-", re.I)),
    ("hours", re.compile(r"\b\d{1,2}(?:[:.]\d{2})?\s?(?:am|pm|a\.m\.|p\.m\.)|\bopen(?:s|ing)?\b|\bclosed?\b|"
                         r"\btimings?\b|\bhours\b|\b(?:mon|tues|wednes|thurs|fri|satur|sun)day", re.I)),
    ("location", re.compile(r"\baddress\b|\blocated\b|\bnear\b|\bopposite\b|\broad\b|\bstreet\b|\bnagar\b|"
                            r"\bcolony\b|\bpin\s?code\b|\blandmark\b", re.I)),
    ("contact", re.compile(r"\bwhats\s?app\b|\bphone\b|\bemail\b|\bcall us\b|\+91|\b\d{5}[ -]?\d{5}\b", re.I)),
    ("services", re.compile(r"\bwe (?:offer|provide|do|install|sell|repair|serve|make|teach|have|fit)\b|"
                            r"\bservices?\b|\bavailable\b|\bspeciali[sz]", re.I)),
)
# Languages named in the owner's words, English or their own script: "answer in Telugu and English".
_LANGUAGE_WORDS = {**{code: (name,) for code, name in LANGUAGE_NAMES.items()},
                   "te": ("Telugu", "తెలుగు"), "hi": ("Hindi", "हिंदी", "हिन्दी"), "ta": ("Tamil", "தமிழ்")}


@dataclass(frozen=True)
class Source:
    n: int
    kind: str          # owner, website or file
    label: str         # "Your words", "From: Services page"
    text: str
    source_id: object = None


@dataclass
class DraftFact:
    topic: str
    text: str
    quote: str
    source: Source
    flag: str = ""
    enabled: bool = True


@dataclass
class EmployeeDraft:
    job: catalogue.Job
    business_name: str = ""
    languages: list[str] = field(default_factory=list)
    greeting: str = ""         # with {name} and {business}; "" for the template's
    job_line: str = ""
    facts: list[DraftFact] = field(default_factory=list)
    gaps: list[tuple[str, str]] = field(default_factory=list)  # (topic, question)
    fields: list[dict] = field(default_factory=list)
    never_say: list[str] = field(default_factory=list)
    dropped: list[tuple[str, str]] = field(default_factory=list)  # (what, why): logged, never shown as a fact
    by: str = "rules"          # who wrote it: rules, or the assistant's mode


def sources_from(words: str, passages: list[dict], *, owner_id=None, site_id=None) -> list[Source]:
    """[0] the owner's words, then the passages ({"text", "source"}; a document's also "kind": "file"
    and its "source_id"; else the site's), MAX_PASSAGES at most."""
    out = [Source(0, "owner", OWNER_LABEL, clean_line(words, catalogue.LIMITS["description"]), owner_id)]
    for passage in passages[:MAX_PASSAGES]:
        text = clean_line(str(passage.get("text", "")), 1200)
        if text:
            out.append(Source(len(out), str(passage.get("kind") or "website"), str(passage.get("source", ""))[:120],
                              text, passage.get("source_id", site_id)))
    return out


def topic_of(text: str) -> str:
    return next((topic for topic, rule in _TOPIC_RULES if rule.search(text)), "other")


def topics_in(text: str) -> set[str]:
    """Every topic a fact speaks to ("Open 10 to 8, near the bus stand": hours and location), for the
    go-live checklist (dashboard/compose.py); topic_of picks only the first."""
    return {topic for topic, rule in _TOPIC_RULES if rule.search(text or "")}


def languages_named(words: str) -> list[str]:
    """The languages the owner's words name, in the order they first appear."""
    found = []
    for code, names in _LANGUAGE_WORDS.items():
        at = [m.start() for name in names for m in re.finditer(r"(?<!\w)" + re.escape(name) + r"(?!\w)", words or "", re.I)]
        if at:
            found.append((min(at), code))
    return [code for _, code in sorted(found)]


def sentences(text: str) -> list[str]:
    """The owner's words as sentences (a number's decimal point is not an end)."""
    parts = re.split(r"(?<=[.!?])\s+|\n+|;\s*", text or "")
    return [p.strip() for p in parts if p.strip()]


# ------------------------------------------------------------------ a document, for the hire chat

# What the hire chat's questions are answered by, in a document the owner gave (a brochure, a
# price list, their notes): found by fixed rules, so it is instant and costs no AI action. It
# only fills the boxes and spares the owner questions; the draft reads the whole document.
_LABEL = re.compile(r"^(?:opening hours|business hours|working hours|office hours|hours|timings?|open|"
                    r"website|web|site|prices?|price list|fees?|rates?|services?)\s*[:\-–]\s*", re.I)
_DESCRIBES = re.compile(r"\b(?:we|our)\b|\b(?:is|are) an?\b|\boffers?\b|\bprovides?\b|\bspeciali[sz]", re.I)
_CLOCK = re.compile(r"\b\d{1,2}(?:[:.]\d{2})?\s?(?:am|pm|a\.m\.|p\.m\.)|\b24\s?(?:x|/|hours)\s?7?|"
                    r"\b(?:mon|tues|wednes|thurs|fri|satur|sun)day", re.I)
_SITE = re.compile(r"(?<![@\w.])(?:https?://)?(?:www\.)?[a-z0-9][a-z0-9-]*(?:\.[a-z0-9-]+)*"
                   r"\.(?:co\.in|in|com|org|net|co|io|biz|info|shop|store|clinic)\b(?:/[^\s,)]*)?", re.I)
_SPEAKS = re.compile(r"\blanguages?\b|\bspeak|\bspoken\b|\banswer|\btalk|\brepl(?:y|ies)\b|"
                     r"\bin\s+(?:telugu|english|hindi|kannada|malayalam|tamil(?!\s+nadu))\b", re.I)
_ASKS = re.compile(r"\b(?:ask|collect|take|note(?: down)?|get|find out|capture|record)\b(?:\s+(?:every|each|the|all))?"
                   r"(?:\s+(?:callers?|customers?|people|them|parents?|patients?))?(?:\s+(?:for|about))?\s+(.+)", re.I)
_ASK_KEYS = (("name", re.compile(r"\bnames?\b", re.I)),
             ("area", re.compile(r"\b(?:area|locality|location|address)\b", re.I)),
             ("callback", re.compile(r"call\s?-?back|time to call", re.I)),
             ("need", re.compile(r"\bneeds?\b|\brequirements?\b|\blooking for\b|what they want", re.I)),
             ("budget", re.compile(r"\bbudget\b", re.I)))
_RULE = re.compile(r"^(?:please\s+)?(?:never|don'?t|do not|must not|avoid|always)\b", re.I)


def _plain(line: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"^(?:#+|[-*•▪–]|\d+[.)])\s+", "", line)).strip()


def _joined(parts: list[str], limit: int) -> str:
    out = ""
    for part in parts:
        part = part.strip().rstrip(".") + "."
        if part != "." and len(out) + len(part) + 1 <= limit:
            out = f"{out} {part}".strip()
    return out


def doc_brief(lines: list[str]) -> dict:
    """What a document says that the hire chat asks: {"biz", "offer", "hours", "website", "words",
    "ask_more"} as text for its boxes ("" where it says nothing), "lang" (language codes it names as
    spoken) and "ask" (the start form's ask keys it names). Every value is the document's own words."""
    title = ""
    said: list[str] = []
    for line in lines:
        if line.startswith("## ") or line.startswith("# "):
            title = title or (_plain(line)[:80] if not said else "")
            continue
        said.extend(sentences(_plain(line)))
    if not title and said and len(said[0]) <= 60 and not said[0].endswith(".") and not _TOPIC_RULES[0][1].search(said[0]):
        title = said.pop(0)
    instruction = [s for s in said if _INSTRUCTION.search(s)]
    stating = [s for s in said if s not in instruction]

    about = next((s for s in stating if _DESCRIBES.search(s) and topic_of(s) not in ("prices", "hours", "contact")), "")
    if title and about and title.lower() not in about.lower():
        biz = f"{title.rstrip('.')}. {about.rstrip('.')}"
    else:
        biz = (about or title).rstrip(".")
    timed = [s for s in stating if topic_of(s) == "hours"]
    hours = [re.sub(r"^(?:we are\s+)?opens?\s+(?=\d|from\b|on\b|every\b|daily\b|\w+day)", "", _LABEL.sub("", s), flags=re.I)
             for s in timed if any(_CLOCK.search(t) for t in timed)]
    offer = [_LABEL.sub("", s) for s in stating if s != about and (topic_of(s) in ("prices", "services")
                                                                   or (topic_of(s) == "other" and _DESCRIBES.search(s)))]
    website = next((m.group(0).rstrip("./") for s in said for m in [_SITE.search(s)] if m), "")

    spoken = [s for s in said if _SPEAKS.search(s)]
    lang = languages_named(re.sub(r"\btamil\s+nadu\b", "", " ".join(spoken), flags=re.I))  # a place, not a language
    ask, more = [], []
    for s in instruction:
        found = _ASKS.search(s)
        if not found or _RULE.search(s):
            continue
        for item in re.split(r",\s*(?:and\s+)?|\s+and\s+|\s*;\s*", found.group(1).rstrip(".")):
            item = re.sub(r"^(?:their|the|a|an|his|her|its)\s+", "", item.strip(), flags=re.I)
            key = next((k for k, rule in _ASK_KEYS if rule.search(item)), "")
            if key and key not in ask:
                ask.append(key)
            elif not key and item and item.lower() not in (m.lower() for m in more):
                more.append(item)
    return {"biz": clean_line(biz, 200), "offer": _joined(offer, 400), "hours": _joined(hours, 120).rstrip("."),
            "website": website[:200], "lang": lang, "ask": ask,
            "ask_more": clean_line(", ".join(more), 200), "words": _joined([s for s in instruction if _RULE.search(s)], 400)}


def rules_draft(words: str, sources: list[Source]) -> dict:
    """A draft in the assistant's shape, by fixed rules: what the assistant does when it is off.
    Facts are the owner's sentences that state something and the site's passages, as written."""
    facts = []
    for sentence in sentences(words):
        if len(sentence.split()) >= 3 and _STATES.search(sentence) and not _INSTRUCTION.search(sentence):
            facts.append({"topic": topic_of(sentence), "text": sentence, "quote": sentence, "from": 0})
    for source in sources[1:]:
        facts.append({"topic": topic_of(source.text), "text": source.text, "quote": source.text, "from": source.n})
    return {"industry": catalogue.match_industry(words), "business_name": "", "languages": languages_named(words),
            "greeting": "", "job": "", "facts": facts, "missing": [], "fields": [], "never_say": []}


def _items(raw: dict, key: str) -> list:
    value = raw.get(key)
    return value if isinstance(value, list) else []


def ground(raw: dict, sources: list[Source], words: str, *, by: str = "rules") -> EmployeeDraft:
    """The draft `raw` (the assistant's JSON, or rules_draft's) with everything not found in
    `sources` taken out. See the module's doc for the rules."""
    raw = raw if isinstance(raw, dict) else {}
    texts = [s.text for s in sources]
    industry = str(raw.get("industry") or "")
    found = catalogue.industry(industry)
    job = catalogue.enquiry_job(industry if found and found.available else catalogue.match_industry(words))
    draft = EmployeeDraft(job=job, by=by)

    def clean_of_numbers(text: str, what: str, against: list[str] = texts) -> str:
        """`text`, or "" (noted as dropped) when it has a number `against` doesn't."""
        missing = grounding.unsupported_numbers(text, against)
        if missing:
            draft.dropped.append((f"{what}: {text}", "numbers not in what you gave: " + ", ".join(missing)))
            return ""
        return text

    # The business's name, only as a source writes it.
    name = clean_line(str(raw.get("business_name") or ""), catalogue.LIMITS["business"])
    if web_address(name):  # a website's address is not what callers call the business (18 Dec 2026)
        name = ""
    if name and any(grounding.quote_found(name, t) or name.casefold() in t.casefold() for t in texts):
        draft.business_name = name
    elif name:
        draft.dropped.append((f"business name: {name}", "not in what you gave"))

    # Languages: the job's template must speak them; the owner's own words win over the assistant's.
    spoken = catalogue.languages(job)
    asked = languages_named(words) or [str(c) for c in _items(raw, "languages")]
    first = [code for code in dict.fromkeys(asked) if code in spoken]
    draft.languages = first + [code for code in spoken if code not in first]

    greeting = clean_line(str(raw.get("greeting") or ""), catalogue.LIMITS["opening"])
    draft.greeting = clean_of_numbers(greeting, "greeting") if greeting and answers_the_phone(greeting) else ""
    job_line = clean_line(str(raw.get("job") or ""), catalogue.LIMITS["body"])
    draft.job_line = clean_of_numbers(job_line, "job") if job_line else ""

    def add_gap(topic: str, question: str) -> None:
        key = (topic, question.casefold())
        if len(draft.gaps) < MAX_GAPS and key not in {(t, q.casefold()) for t, q in draft.gaps}:
            draft.gaps.append((topic, question))

    seen: set[str] = set()
    for item in _items(raw, "facts"):
        if not isinstance(item, dict):
            continue
        text = clean_line(str(item.get("text", "")), catalogue.LIMITS["fact"])
        quote = clean_line(str(item.get("quote", "")), QUOTE_CHARS)
        topic = str(item.get("topic") or "")
        topic = topic if topic in TOPICS else topic_of(text)
        if not text or text.casefold() in seen:
            continue
        origin = item.get("from")
        named = sources[origin] if isinstance(origin, int) and 0 <= origin < len(sources) else None
        source = named if named and grounding.quote_found(quote, named.text) else next(
            (s for s in sources if grounding.quote_found(quote, s.text)), None)
        if source is None:
            draft.dropped.append((text, "its quote is not in what you gave"))
            continue
        missing = grounding.unsupported_numbers(text, [quote])
        if missing:
            draft.dropped.append((text, "numbers not in its quote: " + ", ".join(missing)))
            add_gap(topic, TOPIC_QUESTIONS[topic])
            continue
        if len(draft.facts) >= MAX_FACTS:
            break
        seen.add(text.casefold())
        checked = flagged(text, source.label, str(item.get("risk") or ""))
        draft.facts.append(DraftFact(topic, text, quote, source, checked.flag, checked.enabled))

    for item in _items(raw, "missing"):
        if not isinstance(item, dict):
            continue
        topic = str(item.get("topic") or "other")
        topic = topic if topic in TOPICS else "other"
        question = clean_line(str(item.get("question", "")), QUESTION_CHARS)
        if question and clean_of_numbers(question, "question"):
            add_gap(topic, question if question.endswith("?") else question + "?")
    covered = {f.topic for f in draft.facts} | {t for t, _ in draft.gaps}
    for topic in CORE_TOPICS:
        if topic not in covered:
            add_gap(topic, TOPIC_QUESTIONS[topic])
    order = list(TOPICS)
    draft.gaps.sort(key=lambda g: order.index(g[0]))

    # The details to collect: the template's, then the assistant's own (none repeating them).
    draft.fields = catalogue.details(job)
    taken = {f["label"].casefold() for f in draft.fields} | {f["key"] for f in draft.fields}
    for item in _items(raw, "fields")[:MAX_EXTRA_FIELDS * 2]:
        if not isinstance(item, dict):
            continue
        label = clean_line(str(item.get("label", "")), catalogue.LIMITS["label"])
        ask = clean_line(str(item.get("ask", "")), catalogue.LIMITS["ask"])
        key = re.sub(r"[^a-z0-9]+", "_", label.lower()).strip("_")
        if (not label or label.casefold() in taken or key in taken
                or not clean_of_numbers(f"{label} {ask}", "detail to collect")):
            continue
        if len(draft.fields) - len(catalogue.details(job)) >= MAX_EXTRA_FIELDS:
            break
        taken |= {label.casefold(), key}
        draft.fields.append({"label": label, "ask": ask, "required": item.get("required") is True})

    rules = list(job.never_say)
    for rule in _items(raw, "never_say")[:MAX_EXTRA_RULES]:
        rule = clean_line(str(rule), catalogue.LIMITS["rule"])
        if rule and rule.casefold() not in {r.casefold() for r in rules} and clean_of_numbers(rule, "rule"):
            rules.append(rule)
    draft.never_say = rules[:catalogue.LIMITS["rules"]]
    return draft


async def make_draft(assistant, words: str, sources: list[Source], meter=None, *, city: str = "") -> EmployeeDraft:
    """The checked draft: the assistant's (a paid request or two) or, when it drafts nothing
    (off, or the stand-in), the rules'. NotAvailable or LimitReached from the assistant pass on."""
    raw = await assistant.draft_employee(sources, list(TOPICS), meter, city=city)
    by = assistant.mode if raw is not None else "rules"
    draft = ground(raw if raw is not None else rules_draft(words, sources), sources, words, by=by)
    for what, why in draft.dropped:
        log.info("draft: left out (%s): %s", why, what[:120])
    return draft


def answer_fact(topic: str, question: str, answer: str) -> str:
    """The fact an owner's answer to a question makes: "Opening hours: 9 to 6, Monday to Saturday"."""
    answer = clean_line(answer, catalogue.LIMITS["fact"] - 40)
    lead = ANSWER_LEADS.get(topic)
    text = f"{lead}: {answer}" if lead else f"{question.rstrip('?')}: {answer}"
    return clean_line(text, catalogue.LIMITS["fact"])
