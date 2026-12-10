"""Checks for retrieval in a store made from a business's own documents (voice_agent/facts.py):
the glossary that maps callers' words in each language to the documents' English, the
weighting that stops a word on every page from deciding the ranking, and pinned facts.
No network needed.

    python test_retrieval.py

Trana's store (under ALL_FACTS_BELOW facts, no glossary) must behave exactly as before:
test_facts.py covers that, and the last check here confirms its file is saved unchanged.
"""

import json
import sys
import tempfile
from pathlib import Path

from voice_agent.facts import (ALL_FACTS_BELOW, MIN_SCORE, MIN_WEIGHTED_SCORE, TOP_K, FactStore, Glossary,
                               default_store)
from voice_agent.language import script_of

GLOSSARY_PATH = Path(__file__).resolve().parent / "voice_agent" / "assets" / "templates" / "solar_glossary.json"
GLOSSARY = Glossary.load(GLOSSARY_PATH)
failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail)[:300] if detail != '' and not ok else ''}")


def store_of(facts: list[dict], glossary: Glossary | None = GLOSSARY) -> FactStore:
    path = Path(tempfile.mkdtemp(prefix="test_retrieval_")) / "facts.json"
    path.write_text(json.dumps({"employee": "Example Solar", "facts": facts}, ensure_ascii=False), encoding="utf-8")
    store = FactStore(path, glossary=glossary, only_facts=True)
    store.whole_chars = 0  # a website's hundred passages: too much text to give whole (ALL_FACTS_CHARS)
    return store


def glossary() -> None:
    print("the glossary: callers' words in four languages -> the documents' English")
    cases = [
        ("Telugu, inflected", "సబ్సిడీకి ఎంత వస్తుంది?", {"subsidy"}),
        ("Telugu, with a zero-width joiner", "ఇన్‌స్టాలేషన్ కి ఎన్ని రోజులు?", {"installation"}),
        ("the same without it", "ఇన్స్టాలేషన్ కి ఎన్ని రోజులు?", {"installation"}),
        ("a Telugu phrase", "కరెంట్ పోయినప్పుడు పని చేస్తుందా?", {"outage", "backup"}),
        ("Hindi", "सोलर पैनल की सफाई कैसे होती है?", {"cleaning", "panels"}),
        ("Hindi, a phrase", "बिजली चली जाए तो?", {"outage"}),
        ("Tamil, inflected", "மேகமூட்டமா இருந்தா வேலை செய்யுமா?", {"cloudy"}),
        ("Tamil, an English loanword", "வீட்டுக்கு EV charger வேணும்", {"charger", "home"}),
        ("English synonyms", "What would it cost me?", {"price", "quotation"}),
        ("number words become digits", "మూడు కిలోవాట్ కి?", {"3", "kw"}),
    ]
    for label, question, want in cases:
        got = GLOSSARY.expand(question)
        check(f"{label}: {question[:34]!r} -> {sorted(want)}", want <= got, sorted(got))
    check("English words match whole, not as a prefix: 'evaluate' is not 'ev'", "charger" not in GLOSSARY.expand("evaluate it"))
    check("an unrelated question adds nothing", GLOSSARY.expand("Who won the cricket match?") == set())

    raw = json.loads(GLOSSARY_PATH.read_text(encoding="utf-8"))["concepts"]
    check(f"every concept ({len(raw)}) has document words and terms in en, te, hi and ta",
          all(c["doc"] and all(c.get(k) for k in ("en", "te", "hi", "ta")) for c in raw),
          [c["concept"] for c in raw if not all(c.get(k) for k in ("doc", "en", "te", "hi", "ta"))])
    wrong = [(c["concept"], k, t) for c in raw for k in ("te", "hi", "ta") for t in c[k]
             if script_of(t) != k and not t.isascii()]
    check("every Telugu, Hindi and Tamil term is in its own script", not wrong, wrong[:5])
    check("the document words are English", all(w.isascii() for c in raw for w in c["doc"]))


# 40 passages from a made-up solar company's site: "solar" is in all of them, as on a real one.
PAGES = [
    {"id": "pin-1", "topic": "About Example Solar", "text": "Example Solar installs solar systems in Nellore.", "pinned": True},
    {"id": "pin-2", "topic": "Contact", "text": "Call the solar team on the number on the website.", "pinned": True},
    {"id": "warranty", "topic": "Solar panel warranty", "text": "Solar panels carry a manufacturer warranty."},
    {"id": "outage", "topic": "Will my solar system work during a power cut?",
     "text": "Most on-grid solar systems shut down during a grid outage; backup needs a battery."},
    {"id": "cloudy", "topic": "Will solar panels work on cloudy days?",
     "text": "Solar panels still generate electricity in cloudy weather, but less."},
] + [{"id": f"p{n}", "topic": f"Solar offer {n}", "text": f"Example Solar has solar offer {n} for solar customers."}
     for n in range(35)]


def weighting_and_pins() -> None:
    print("\nweighting and pinned facts, above ALL_FACTS_BELOW")
    store = store_of(PAGES)
    weights = store.weights()
    check("a word in every passage counts for little; one in a single passage counts fully",
          weights["solar"] < 0.25 and weights["warranty"] == 1.0, (weights["solar"], weights["warranty"]))
    hits = store.search("solar warranty?")
    check("so 'solar warranty' finds the warranty passage first, not one of 38 others that say 'solar'",
          hits and hits[0].fact.id == "warranty", [h.fact.id for h in hits[:3]])
    unweighted = store_of(PAGES, glossary=None)
    unweighted.weights = lambda: {}
    check("a question that only says 'solar' no longer fills the six places with passages that say it too",
          len(unweighted.search("is solar good?")) == TOP_K and store.search("is solar good?") == [],
          [h.fact.id for h in store.search("is solar good?")])
    check("a Telugu question finds the English passage through the glossary",
          store.given("కరెంట్ పోయినప్పుడు సోలార్ పని చేస్తుందా?")[2].fact.id == "outage")
    check("and a Tamil one", store.given("மேகமூட்டமா இருந்தா சோலார் பேனல் வேலை செய்யுமா?")[2].fact.id == "cloudy")
    given = store.given("is there a warranty?")
    check(f"the pinned facts come first, on every turn, then at most {TOP_K} picked",
          [h.fact.id for h in given[:2]] == ["pin-1", "pin-2"] and len(given) <= 2 + TOP_K
          and given[2].fact.id == "warranty", [h.fact.id for h in given])
    check("a pinned fact is never given twice", len({h.fact.id for h in store.given("solar team contact")})
          == len(store.given("solar team contact")))
    check("a question nothing answers still gets the pinned facts, and only those",
          [h.fact.id for h in store.given("Who won the cricket match?")] == ["pin-1", "pin-2"])
    check(f"the bar is {MIN_WEIGHTED_SCORE:g} when weighted, {MIN_SCORE:g} when not",
          MIN_WEIGHTED_SCORE < MIN_SCORE and all(h.score >= MIN_WEIGHTED_SCORE for h in store.search("warranty")))
    prompt = store.prompt(given)
    check("the prompt lists them as written, numbered, under \"# FACTS\", pinned ones first",
          prompt.startswith("# FACTS\n1. Example Solar installs solar systems in Nellore.\n2. ")
          and "About Example Solar" not in prompt and prompt.count("\n") == len(given), prompt)

    small = store_of(PAGES[:ALL_FACTS_BELOW])
    check(f"at {ALL_FACTS_BELOW} facts or fewer: no weighting, and the whole store is given, pins or not",
          small.weights() == {} and len(small.given("anything")) == ALL_FACTS_BELOW)

    store.upsert("Solar panel warranty", "Solar panels carry a ten year manufacturer warranty.", [], "warranty")
    store.upsert("Contact", "Call the solar team on the number on the website.", [], "pin-2")
    again = FactStore(store.path, glossary=GLOSSARY, only_facts=True)
    check("a fact edited on the dashboard keeps its pin", [f.id for f in again.facts if f.pinned] == ["pin-1", "pin-2"])
    check("and the weights follow the edit", "ten" in store.weights())


def trana_file_unchanged() -> None:
    print("\nTrana's store")
    original = default_store().path.read_text(encoding="utf-8")
    copy = Path(tempfile.mkdtemp(prefix="test_retrieval_")) / "facts.json"
    copy.write_text(original, encoding="utf-8")
    store = FactStore(copy)
    store.save()
    check("loaded and saved, its facts.json says exactly what it said",
          json.loads(copy.read_text(encoding="utf-8")) == json.loads(original))
    check("no glossary, no pins, general knowledge allowed",
          default_store().glossary is None and not any(f.pinned for f in default_store().facts)
          and not default_store().only_facts)


def main() -> None:
    glossary()
    weighting_and_pins()
    trana_file_unchanged()
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
