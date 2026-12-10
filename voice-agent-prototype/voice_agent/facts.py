"""The agent's fact store: what it is allowed to state as fact.

The model invents specifics. On real calls it offered seaside attractions in Hyderabad,
which is landlocked, and put Delhi-Jaipur at "about 500 km" (it is about 280 km by road).
Prompting alone did not fix that, exactly as prompting alone did not stop it promising to
set reminders. So the same pattern is used here as for capability honesty: the facts it may
state are given to it per turn, and it is told to answer "I don't have that information"
for anything else.

    store = FactStore()                  # data/facts.json, one file per deployment
    found = store.search("what time do you open?")
    system_message = store.prompt(found) # goes in front of the caller's turn

Retrieval is keyword matching, which is enough for tens of facts and costs nothing. It
matches the fact's topic, its keywords and the words of its text, so a fact is found by
what it is about as well as by how it is worded. Facts carry keywords in every language
the agent speaks, because a Telugu caller asking about price shares no characters with an
English fact. That is the known limit of this approach: add the caller's own words as
keywords when a question misses, and move to embeddings when the store outgrows a screen.

A store made from a business's own documents (ingest.py) has a hundred passages and no
keywords at all, so three more things make retrieval work there:
  * a glossary (Glossary, from the employee's template) turns the caller's words in any
    language into the English words the documents use: "సబ్సిడీ" asks about "subsidy";
  * above ALL_FACTS_BELOW, a word found in many facts counts for less than a rare one, so
    "solar", on every page of a solar company's site, no longer decides the ranking;
  * pinned facts (what the business is, how to reach it, how the process works) are given
    to the model on every turn, whatever the question.
"""

from __future__ import annotations

import json
import math
import os
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from voice_agent.language import script_of
from voice_agent.style import LANGUAGE_NAMES, NO_INFO

ROOT = Path(__file__).resolve().parent.parent
# On the server the store lives outside the code directory (FACTS_PATH in the systemd unit),
# so a deploy never overwrites facts edited from the dashboard.
DEFAULT_PATH = Path(os.getenv("FACTS_PATH") or ROOT / "data" / "facts.json")
TOP_K = 6  # facts per turn; a phone reply cites one or two, and a long prompt costs latency
# Below this many facts the whole store fits in the prompt, and sending all of it beats
# retrieving part of it: keyword matching found the right fact first for only 57% of 60
# caller phrasings (36% of the Hindi ones), because Indic morphology and indirect wording
# defeat exact words. The model reads the store itself instead. Above this, retrieval runs.
ALL_FACTS_BELOW = 25
# ... or while all of it is at most this many characters (topics and texts), about 4,000 tokens
# (FACTS_WHOLE, on). On 10 Dec 2026 a Tamil caller asked Power Astra Solar's employee, with 59
# facts (12,131 characters), what solar would do for them: their Tamil words matched none of
# the English facts, so on 13 of 15 turns the model saw no facts at all and answered "our team
# will tell you at the survey". Given whole, the facts answer every language alike, and they
# stay the same all call, so the provider caches them. FACTS_WHOLE=off: only ALL_FACTS_BELOW.
ALL_FACTS_CHARS = 16_000
MIN_SCORE = 2.0  # one hit on the topic or a keyword, or two words of the fact's own text
# The same bar once matches are weighted (above ALL_FACTS_BELOW, see FactStore.weights), where
# a word counts for less than 1 unless it is in a single fact: one topic hit on a word found in
# about a tenth of the facts or fewer, or a body hit on a word found in one fact alone. Kept at
# 2.0, it lost a passage on a 106-passage store whose topic and text both name the answer
# ("hybrid", in 5 passages: 1.95).
MIN_WEIGHTED_SCORE = 1.0
# Zero-width joiners change how Indic text is drawn, not what it says: "ఇన్‌స్టాల్" with one
# and "ఇన్స్టాల్" without are the same word, and the joiner must not split it in two.
_ZERO_WIDTH = dict.fromkeys((0x200C, 0x200D))
STOP_WORDS = {
    "the", "a", "an", "is", "are", "was", "were", "do", "does", "did", "can", "could", "will",
    "would", "you", "your", "yours", "i", "me", "my", "we", "us", "our", "it", "its", "this",
    "that", "there", "here", "what", "which", "who", "how", "when", "where", "why", "and", "or",
    "but", "for", "to", "of", "in", "on", "at", "with", "about", "from", "please", "tell", "me",
    "have", "has", "any", "some", "be", "am", "so", "if", "not", "no", "yes", "ok", "okay",
}


def whole_facts_on() -> bool:
    """FACTS_WHOLE: a store of at most ALL_FACTS_CHARS is given to the model whole, however many
    facts it has. On unless FACTS_WHOLE=off; off, only a store of ALL_FACTS_BELOW facts or fewer
    is, as before 11 Dec 2026."""
    return (os.getenv("FACTS_WHOLE") or "on").strip().lower() not in ("off", "0", "no", "false")


def _words(text: str) -> list[str]:
    """Lowercased words, with Indic text split on its own spaces and punctuation."""
    text = unicodedata.normalize("NFC", text.lower()).translate(_ZERO_WIDTH)
    return [w for w in re.split(r"[^\wऀ-ൿ]+", text) if w]


@dataclass
class Fact:
    id: str
    topic: str  # what it is about, e.g. "opening hours"
    text: str  # the sentence the agent may state
    keywords: list[str] = field(default_factory=list)  # in any language the agent speaks
    pinned: bool = False  # given to the model on every turn, whatever the question
    source: str = ""  # where it came from (a page or a file), for the owner's review

    def terms(self) -> set[str]:
        return {w for w in _words(f"{self.topic} {' '.join(self.keywords)}") if w not in STOP_WORDS}

    def body_terms(self) -> set[str]:
        return {w for w in _words(self.text) if w not in STOP_WORDS and len(w) > 2}

    def as_dict(self) -> dict:
        extra = {**({"pinned": True} if self.pinned else {}), **({"source": self.source} if self.source else {})}
        return {"id": self.id, "topic": self.topic, "text": self.text, "keywords": self.keywords, **extra}


@dataclass
class Hit:
    fact: Fact
    score: float
    matched: list[str]  # the caller's words that matched, for the ops dashboard

    def as_dict(self) -> dict:
        return {**self.fact.as_dict(), "score": round(self.score, 2), "matched": self.matched}


class Glossary:
    """Callers' words for a topic in each language -> the English words a document uses.

    Made from a template's glossary file (voice_agent/assets/templates/): a list of concepts,
    each with "doc" words and the terms callers use in "en", "te", "hi", "ta"... A caller's
    word matching any term of a concept adds its doc words to the search. Indic words
    inflect ("సబ్సిడీకి", "வீட்டுக்கு"), so a single Indic term of three letters or more also
    matches as the start of a word; a term of several words matches as a phrase.
    """

    def __init__(self, concepts: list[dict]) -> None:
        self.concepts: list[tuple[set[str], list[str], set[str], list[str]]] = []
        for concept in concepts:
            terms = [" ".join(_words(t)) for key, values in concept.items()
                     if key not in ("concept", "doc") for t in values] + [" ".join(_words(t)) for t in concept["doc"]]
            singles = {t for t in terms if t and " " not in t}
            prefixes = [t for t in singles if not t.isascii() and len(t) >= 3]
            phrases = [t for t in terms if " " in t]
            doc = {w for t in concept["doc"] for w in _words(t) if w not in STOP_WORDS}
            self.concepts.append((doc, phrases, singles, prefixes))

    @classmethod
    def load(cls, path: Path | str) -> "Glossary":
        return cls(json.loads(Path(path).read_text(encoding="utf-8"))["concepts"])

    def expand(self, question: str) -> set[str]:
        """The document words the caller's question is about, in any of its languages, plus
        the numbers it says in words ("మూడు కిలోవాట్" -> "3", "kw")."""
        words = _words(question)
        text = f" {' '.join(words)} "
        found: set[str] = set()
        for doc, phrases, singles, prefixes in self.concepts:
            if (any(w in singles for w in words)
                    or any(w.startswith(p) for w in words if not w.isascii() for p in prefixes)
                    or any(f" {p} " in text if p.isascii() else f" {p}" in text for p in phrases)):
                found |= doc
        return found | {str(n) for n in numbers(question) if 0 < n < 1000}


class FactStore:
    """Facts for one agent ("employee"), kept in a JSON file and editable from the dashboard."""

    def __init__(self, path: Path | str | None = DEFAULT_PATH, *, glossary: Glossary | None = None,
                 only_facts: bool = False) -> None:
        # None: a store with no file behind it, a published version's facts from Postgres
        # (from_facts); it cannot be edited, because a version never changes.
        self.path = Path(path) if path is not None else None
        self.employee = "Trana"
        self.facts: list[Fact] = []
        self.notes: dict = {}  # other top-level keys (e.g. a review note), kept as they are
        self.glossary = glossary
        # True: the employee answers from these facts alone, and its own prompt says so and
        # what to say when the answer is not there; they are given as "# FACTS", numbered,
        # with no honesty rule of Trana's. False (Trana): general knowledge is allowed,
        # invented specifics are not (FACTS_HEADER and the honesty rule below).
        self.only_facts = only_facts
        self.whole_chars = ALL_FACTS_CHARS if whole_facts_on() else 0  # FACTS_WHOLE
        self._weights: dict[str, float] | None = None
        self.load()

    # ------------------------------------------------------------------ storage

    @classmethod
    def from_facts(cls, facts: list[Fact], *, employee: str, glossary: Glossary | None = None,
                   only_facts: bool = False) -> "FactStore":
        """A read-only store of `facts`, in their order, for `employee` (the business)."""
        store = cls(None, glossary=glossary, only_facts=only_facts)
        store.employee = employee
        store.facts = list(facts)
        return store

    def load(self) -> None:
        if self.path is None:
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return  # no store yet: the agent simply has no facts and says so
        self.employee = data.get("employee") or self.employee
        self.notes = {k: v for k, v in data.items() if k not in ("employee", "facts")}
        self.facts = [Fact(id=f.get("id") or _new_id(i), topic=f.get("topic", ""), text=f.get("text", ""),
                           keywords=list(f.get("keywords") or []), pinned=bool(f.get("pinned")),
                           source=f.get("source", ""))
                      for i, f in enumerate(data.get("facts") or [])]
        self._weights = None

    def save(self) -> None:
        if self.path is None:
            raise RuntimeError("these facts belong to a published version and cannot be edited here")
        self._weights = None  # a fact changed, so how common each word is may have too
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"employee": self.employee, **self.notes, "facts": [f.as_dict() for f in self.facts]}
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        tmp.replace(self.path)  # a half-written store would silently lose facts

    def upsert(self, topic: str, text: str, keywords: list[str], fact_id: str = "") -> Fact:
        topic, text = topic.strip(), text.strip()
        keywords = [k.strip() for k in keywords if k.strip()]
        for fact in self.facts:
            if fact.id == fact_id:
                fact.topic, fact.text, fact.keywords = topic, text, keywords
                self.save()
                return fact
        fact = Fact(id=_new_id(len(self.facts)), topic=topic, text=text, keywords=keywords)
        self.facts.append(fact)
        self.save()
        return fact

    def delete(self, fact_id: str) -> bool:
        before = len(self.facts)
        self.facts = [f for f in self.facts if f.id != fact_id]
        if len(self.facts) != before:
            self.save()
            return True
        return False

    # ---------------------------------------------------------------- retrieval

    def fits_whole(self) -> bool:
        """The whole store goes to the model on every turn: ALL_FACTS_BELOW facts or fewer, or
        (FACTS_WHOLE) ALL_FACTS_CHARS of text or fewer. Above that, retrieval decides."""
        return (len(self.facts) <= ALL_FACTS_BELOW
                or sum(len(f.topic) + len(f.text) for f in self.facts) <= self.whole_chars)

    def search(self, question: str, top_k: int = TOP_K) -> list[Hit]:
        """The facts worth putting in front of this question, best first."""
        asked = {w for w in _words(question) if w not in STOP_WORDS}
        if self.glossary is not None:
            asked |= self.glossary.expand(question)
        weight = self.weights()
        minimum = MIN_WEIGHTED_SCORE if weight else MIN_SCORE
        hits = []
        for fact in self.facts:
            matched = sorted(asked & fact.terms())
            in_body = sorted(asked & fact.body_terms())
            # A hit on what the fact is about counts double: "price" naming the topic is
            # stronger evidence than "price" appearing somewhere in its sentence.
            score = (2.0 * sum(weight.get(w, 1.0) for w in matched)
                     + 1.0 * sum(weight.get(w, 1.0) for w in set(in_body) - set(matched)))
            if score >= minimum:
                hits.append(Hit(fact, score, sorted(set(matched + in_body))))
        hits.sort(key=lambda h: (-h.score, h.fact.topic))
        return hits[:top_k]

    def weights(self) -> dict[str, float]:
        """How much a match on each word counts: 1 for a word in one fact, falling towards
        log 2 / log(n + 1) (0.15 at 100 facts) for a word in all n of them.

        Only for a store too big to give whole (fits_whole), where retrieval decides what the
        model sees; a smaller store is given whole, its scores only label matches on the dashboard, and they stay
        the plain counts they have always been.
        """
        if self.fits_whole():
            return {}
        if self._weights is None:
            seen: Counter[str] = Counter()
            for fact in self.facts:
                seen.update(fact.terms() | fact.body_terms())
            n = len(self.facts)
            self._weights = {w: math.log(1 + n / count) / math.log(1 + n) for w, count in seen.items()}
        return self._weights

    def given(self, question: str) -> list[Hit]:
        """The facts the model is shown for this question.

        While the store is small that is all of them, so nothing is lost to a keyword that
        was never written down; search() still runs, so the dashboard can show which facts
        the caller's own words matched.
        """
        matched = {h.fact.id: h for h in self.search(question, top_k=max(TOP_K, len(self.facts)))}
        if self.fits_whole():
            return [matched.get(f.id) or Hit(f, 0.0, []) for f in self.facts]
        # Above that: the pinned facts, always, then the best matches for this question.
        pinned = [matched.get(f.id) or Hit(f, 0.0, []) for f in self.facts if f.pinned]
        picked = sorted((h for h in matched.values() if not h.fact.pinned), key=lambda h: -h.score)
        return pinned + picked[:TOP_K]

    @property
    def gives_all(self) -> bool:
        """True while given() hands the model the whole store, the same for every question, so
        the facts go with the notes that stay the same all call (exotel_app.call_notes)."""
        return bool(self.facts) and self.fits_whole()

    def prompt(self, hits: list[Hit]) -> str:
        """The system message placed in front of the caller's turn."""
        if not hits:
            return NO_FACTS
        if self.only_facts:
            # As written and numbered, under the heading the employee's own prompt refers to
            # ("Answer only from the FACTS"); that prompt says how to use them.
            return DOCUMENT_FACTS_HEADER + "\n".join(f"{n}. {h.fact.text}" for n, h in enumerate(hits, 1))
        lines = "\n".join(f"- {h.fact.topic}: {h.fact.text}" for h in hits)
        return FACTS_HEADER.format(employee=self.employee, facts=lines)

    def used(self, hits: list[Hit], reply: str, question: str = "") -> list[str]:
        """Which of the facts the reply drew on: shared distinctive words, or shared numbers.

        A heuristic for the dashboard, not a guarantee. Words only work when the reply is in
        the same script as the fact, so numbers matter: a Telugu reply to an English fact
        shares no letters at all, but "11 to 5" and "280" survive translation. Facts are
        written with numbers as words ("eleven"), replies use either, so both are reduced to
        the same set of numbers before comparing.
        """
        said, said_numbers = set(_words(reply)), numbers(reply)
        # A word the caller themselves used is no evidence: the model echoes the question.
        # "Hyderabad is inland, so there are no beaches" is not the location fact being used.
        asked = set(_words(question)) if question else set()
        # A word or number only identifies a fact if no other fact in front of the model has
        # it: a business name is in most facts and identifies none of them, "eleven" in one does.
        seen: Counter[int] = Counter()
        seen_words: Counter[str] = Counter()
        for hit in hits:
            seen.update(numbers(hit.fact.text))
            seen_words.update(hit.fact.body_terms())
        used = []
        for hit in hits:
            distinctive = {w for w in hit.fact.body_terms()
                           if (len(w) > 3 or w.isdigit()) and seen_words[w] == 1} - asked
            only_here = {n for n in numbers(hit.fact.text) if seen[n] == 1} - numbers(question)
            if (distinctive & said) or (only_here & said_numbers):
                used.append(hit.fact.id)
        return used

    def undecidable(self, hits: list[Hit], reply: str, question: str = "") -> bool:
        """True when no fact could be matched because the reply is in another script.

        Then "no fact was used" is not a finding, it is a blind spot, and the dashboard says
        so rather than accusing the agent of making something up.
        """
        if not hits or self.used(hits, reply, question):
            return False
        fact_scripts = {script_of(h.fact.text) for h in hits}
        return script_of(reply) not in fact_scripts


FACTS_HEADER = """FACTS ABOUT {employee}. The only source for anything you say about {employee}:
{facts}

Bring these up only when the caller asks about {employee}. Then say the one that answers the
question, in the caller's language, in your own words, as one short spoken sentence."""

# For an employee that answers from its business's facts alone (only_facts), whose own
# prompt says what to do with them and what to say when the answer is not there.
DOCUMENT_FACTS_HEADER = "# FACTS\n"

NO_FACTS = """FACTS ABOUT THE BUSINESS: none of the stored facts match this question."""

# Appended to every request, whether or not facts were found. The wording mirrors the
# capability-honesty rule that already works ("I'm not able to do that yet"), because the
# failure is the same one: the model would rather invent something than admit a gap.
# The agent chats about anything, so the rule is strict about the business and its facts,
# and for everything else forbids invented specifics rather than general knowledge.
_HONESTY = """FACTUAL HONESTY
About {employee} (what it does, languages, prices, demos, where it is based, anything else
about it): say only what the facts above say. If the answer is not there,
do not guess, estimate or "roughly" answer. Say you don't have that information, in the
caller's language:
{lines}
About anything else you may use your general knowledge, but never invent a specific: a price,
time, distance, address, phone number, score, date or other number you are not sure of.
Live or changing information (news, weather, prices, scores, opening hours) comes only from a
web search made in this turn; without one, say you can't check that right now. If you are not
sure, say so plainly instead of guessing.
Inventing a plausible number is the worst answer, because the caller will act on it."""

def honesty(language: str | None = None, employee: str = "the business") -> str:
    """The honesty rule with the "I don't have that information" line in `language` only, or
    in every language when it is not given (the desk pipeline, which does not decide one)."""
    codes = [language] if language in NO_INFO else list(NO_INFO)
    return (_HONESTY.replace("{employee}", employee)
            .replace("{lines}", "\n".join(f'- {LANGUAGE_NAMES[c]}: "{NO_INFO[c]}"' for c in codes)))


HONESTY = honesty()


def _new_id(n: int) -> str:
    return f"f{n + 1}-{abs(hash((n, 'trana'))) % 1000:03d}"


# Words that make a reply a specific factual claim rather than conversation. A claim with no
# stored fact behind it is what the ops history is searched by ("hallucination risk"): it is
# where an invention would appear. Digits count too, in any script.
SPECIFICS = re.compile(r"""(?ix)
    \d | [\u0966-\u096F\u0C66-\u0C6F\u0BE6-\u0BEF]      # digits, Devanagari/Telugu/Tamil
  | \b(?:rupees|lakh|crore|kilometres|kilometers|km|percent|per\s*cent|o'clock|a\.?m|p\.?m)\b
    # The agent spells numbers out, because they are spoken: "ten to seven", "sixty two lakh".
    # "one" is left out: it is far more often a word than a number ("one moment", "one of").
  | \b(?:two|three|four|five|six|seven|eight|nine|ten|eleven|twelve|thirteen|fourteen|fifteen|
        sixteen|seventeen|eighteen|nineteen|twenty|thirty|forty|fifty|sixty|seventy|eighty|
        ninety|hundred|thousand|million)\b
  | రూపాయ | లక్ష | కోట్ల | కిలోమీట | ரூபாய | லட்ச | கிலோமீ | रुपये | लाख | करोड़ | किलोमीट
""")
ADMISSIONS = ("don't have that information", "do not have that information",
              "not have that information", "जानकारी नहीं है", "సమాచారం లేదు", "தகவல் இல்லை",
              "information இல்ல", "ನನ್ನ ಹತ್ರ ಇಲ್ಲ", "എന്റെ കയ്യിൽ ഇല്ല")

# Claims with no number in them, which the specifics above cannot see: "there are no beaches
# in Hyderabad", "we don't offer that service", "the office is closed on Sunday". Each is a
# statement about the world or about the business, and each is as wrong as a wrong price if
# no stored fact says it. The patterns look for the shape of an assertion, not its topic.
CATEGORICAL = re.compile(r"""(?ix)
    \bthere\s+(?:is|are|was|were|isn't|aren't)\b            # "there are no beaches"
  | \bno\s+\w+\s+(?:in|at|near|on|around|available|here)\b  # "no beaches in Hyderabad"
  | \b(?:we|our|the\s+office|the\s+company|the\s+agency)\s+(?:\w+\s+){0,3}
        (?:don't|do\s+not|doesn't|does\s+not|offers?|provides?|accepts?|charges?|deals?|
           handles?|sells?|has|have|is|are|was|were)\b
  | \b(?:is|are|was|were)\s+(?:not\s+|no\s+longer\s+)?
        (?:available|unavailable|closed|open|included|free|possible|allowed|required|
           inland|landlocked|coastal|nearby|far|located|situated)\b
  | \b(?:doesn't|does\s+not|don't|do\s+not|cannot|can't)\s+
        (?:exist|offer|provide|include|allow|accept|have)\b
  | \b(?:only|never|always)\s+(?:on|in|at|during|open|available|works?|accepts?)\b
  # A named thing asserted to be something: "Hyderabad is inland", "Kukatpally has a metro".
  | \b[A-Z][a-z]{2,}(?:\s+[A-Z][a-z]{2,})?\s+(?:is|are|was|were|has|have)\b
  # The same shapes in the scripts the agent speaks. Negation first -- "there is no",
  # "we don't" -- then the plain assertion "X is Y", which in these languages is one word at
  # the end of the sentence. Measured on 67 replies from real calls, these appear in 13% of
  # them, so they mark the sentences that state something rather than every sentence.
  | లేదు | లేవు | కాదు | ఉండదు | ఉండవు | ఉంది | ఉన్నాయి | ఉంటుంది | ఉంటాయి | అవుతుంది
  | இல்லை | கிடையாது | இருக்காது | இருக்கிறது | இருக்கும் | உள்ளது | ஆகும் | இருக்கின்றன
  # "X means Y" and "X is Y" as these languages write a definition, often with no verb at all.
  | అనేది | అంటే | என்பது | என்றால் | का\s+मतलब | यानी
  | नहीं\s+(?:है|हैं|होता|होती|मिलता) | \bहै\b | \bहैं\b | होता\s+है | रहता\s+है
""")
# Things that look like assertions but are not claims about the world: offering, asking,
# agreeing, or saying what the agent itself can do (the capability rule covers that).
NOT_A_CLAIM = re.compile(r"""(?ix)
    ^\W*(?:sure|okay|ok|yes|no|right|got\s+it|alright|thanks|thank\s+you|haha|sorry)\W*$
  | \b(?:would\s+you|shall\s+i|do\s+you\s+want|can\s+i\s+help|how\s+can\s+i|what\s+would\s+you|
        anything\s+else|would\s+you\s+like|let\s+me\s+know)\b
  | \b(?:i'm\s+not\s+able|i\s+am\s+not\s+able|i\s+can't\s+do\s+that|not\s+able\s+to\s+do\s+that)\b
""")


def claim_kind(reply: str, used: list[str], undecidable: bool = False) -> str:
    """What the reply asserts without a stored fact behind it.

    "" -- nothing to flag: it used a fact, admitted the gap, asked a question, or is chat.
    "unsourced claim" -- it states something as true and no fact was used.
    "unverified claim" -- the same, but the reply is in another script from the facts, so a
    fact may well have been used and simply cannot be matched. Worth seeing, not accusing.
    """
    reply = reply.strip()
    if used or not reply:
        return ""
    if any(a in reply.lower() for a in ADMISSIONS):
        return ""
    # Drop the parts that are not assertions, then look at what is left.
    sentences = [s for s in re.split(r"(?<=[.!?…।॥])\s+", reply)
                 if s.strip() and not s.strip().endswith("?") and not NOT_A_CLAIM.search(s)]
    rest = " ".join(sentences)
    if not rest:
        return ""
    # A number in any language counts as a specific, via the same parser the fact matching
    # uses: "ఐదు గంటలు" is as much a claim as "five hours". One is left out on its own --
    # "one moment", "one of them" -- unless a unit word makes it a measurement.
    said_numbers = numbers(rest) - {1}
    if not (said_numbers or SPECIFICS.search(rest) or CATEGORICAL.search(rest)):
        return ""
    return "unverified claim" if undecidable else "unsourced claim"


def unsourced_claim(reply: str, used: list[str], undecidable: bool = False) -> bool:
    """True if the reply states something as true with no stored fact behind it."""
    return claim_kind(reply, used, undecidable) == "unsourced claim"


# Numbers as a fact and a reply each write them: digits in any script, and words, because
# both are spoken aloud. A fact says "two hundred and eighty" and a Tamil reply says "280"
# or "இருநூறு எண்பது"; all three have to come out as the same number, or the dashboard
# cannot tell whether a reply came from a fact at all.
_UNITS = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8,
          "nine": 9, "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
          "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
          "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50, "sixty": 60, "seventy": 70,
          "eighty": 80, "ninety": 90, "zero": 0,
          # Telugu
          "ఒకటి": 1, "రెండు": 2, "మూడు": 3, "నాలుగు": 4, "ఐదు": 5, "ఆరు": 6, "ఏడు": 7, "ఎనిమిది": 8,
          "తొమ్మిది": 9, "పది": 10, "పదకొండు": 11, "ఇరవై": 20, "ముప్ఫై": 30, "ముప్పై": 30, "నలభై": 40,
          "యాభై": 50, "అరవై": 60, "డెబ్బై": 70, "ఎనభై": 80, "తొంభై": 90, "సున్నా": 0,
          # Tamil
          "ஒன்று": 1, "இரண்டு": 2, "மூன்று": 3, "நான்கு": 4, "ஐந்து": 5, "ஆறு": 6, "ஏழு": 7,
          "எட்டு": 8, "ஒன்பது": 9, "பத்து": 10, "பதினொன்று": 11, "இருபது": 20, "முப்பது": 30,
          "நாற்பது": 40, "ஐம்பது": 50, "அறுபது": 60, "எழுபது": 70, "எண்பது": 80, "தொண்ணூறு": 90,
          # Hindi
          "एक": 1, "दो": 2, "तीन": 3, "चार": 4, "पाँच": 5, "पांच": 5, "छह": 6, "सात": 7, "आठ": 8,
          "नौ": 9, "दस": 10, "ग्यारह": 11, "बीस": 20, "तीस": 30, "चालीस": 40, "पचास": 50, "साठ": 60,
          "सत्तर": 70, "अस्सी": 80, "नब्बे": 90, "शून्य": 0}
_SCALES = {"hundred": 100, "thousand": 1000, "lakh": 100_000, "lakhs": 100_000, "crore": 10_000_000,
           "వంద": 100, "నూరు": 100, "వెయ్యి": 1000, "లక్ష": 100_000, "కోటి": 10_000_000,
           "நூறு": 100, "இருநூறு": 200, "முந்நூறு": 300, "ஆயிரம்": 1000, "லட்ச": 100_000, "கோடி": 10_000_000,
           "सौ": 100, "हज़ार": 1000, "हजार": 1000, "लाख": 100_000, "करोड़": 10_000_000}
_DIGITS = re.compile(r"\d+")
_JOINERS = {"and", "మరియు", "और", "மற்றும்"}  # inside a spelled-out number


def _value(word: str) -> tuple[int, bool] | None:
    """The number `word` names, and whether it multiplies (hundred, lakh) rather than adds.

    Indic words inflect -- "లక్షలు", "லட்சம்" -- so a known number word at the start is enough.
    """
    if word in _UNITS:
        return _UNITS[word], False
    if word in _SCALES:
        return _SCALES[word], True
    if not word.isascii():
        for table, scales in ((_UNITS, False), (_SCALES, True)):
            for known, value in table.items():
                if not known.isascii() and len(known) >= 3 and word.startswith(known):
                    return value, scales
    return None


def numbers(text: str) -> set[int]:
    """Every number in `text`, as digits and as words, including composed ones.

    "two hundred and eighty" gives 280 as well as 2, 100 and 80, so a reply that writes it
    either way matches the fact that wrote it the other.
    """
    plain = unicodedata.normalize("NFKD", text)
    plain = "".join(str(unicodedata.digit(c)) if c.isdigit() and not c.isascii() else c for c in plain)
    found = {int(n) for n in _DIGITS.findall(plain)}

    run = 0  # the number being built out of consecutive number words
    for word in _words(text) + [""]:
        if word in _JOINERS and run:
            continue  # "two hundred and eighty" is one number, not two
        value = _value(word) if word else None
        if value is None:
            if run:
                found.add(run)
            run = 0
            continue
        amount, multiplies = value
        found.add(amount)
        run = (run or 1) * amount if multiplies else run + amount
    return found


_DEFAULT: FactStore | None = None


def default_store() -> FactStore:
    """The one store the running agent uses, loaded once."""
    global _DEFAULT
    if _DEFAULT is None:
        _DEFAULT = FactStore(Path(os.getenv("FACTS_PATH") or DEFAULT_PATH))
    return _DEFAULT
