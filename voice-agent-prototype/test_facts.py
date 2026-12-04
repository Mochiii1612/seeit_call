"""Checks for the fact store and the honesty rule built on it.

    python test_facts.py           # retrieval, editing, prompt: no network
    python test_facts.py --live    # also asks Groq the two questions it used to invent

The live half replays the hallucinations from earlier calls: the agent offered seaside
attractions in Hyderabad (landlocked) and put Delhi-Jaipur at "about 500 km" (it is about
280 km). With the store in front of the model, one has a fact and must be answered from it;
the other has none and must get "I don't have that information" instead of an invention.
"""

import asyncio
import sys
import tempfile
from pathlib import Path

from voice_agent.facts import HONESTY, FactStore, claim_kind, default_store

failures = 0

# (question, the topic that must come back first, or None if nothing should match)
RETRIEVAL = [
    ("What time do you open?", "opening hours"),
    ("timings enti?", "opening hours"),
    ("How much does a two bedroom flat cost?", "two bedroom flat price"),
    ("2 BHK price cheppandi", "two bedroom flat price"),
    ("ధర ఎంత?", "two bedroom flat price"),
    ("விலை என்ன?", "two bedroom flat price"),
    ("Where is your office?", "office location"),
    ("Can I visit the site tomorrow?", "site visits"),
    ("What is your contact number?", "contact number"),
    ("How far is Delhi from Jaipur?", "Delhi to Jaipur distance"),
    # Keyword matching cannot tell that "visit" here is not a site visit, so one unrelated
    # fact comes back. What matters is that no fact answers the question, and the model then
    # has to say so: that is the --live check below.
    ("Which beaches can I visit in Hyderabad?", "site visits"),
    ("Who won the cricket match last night?", None),
    ("Do you sell used cars?", None),
]

# The two questions that produced inventions on real calls. "answer" is what the reply must
# contain; None means it must instead admit the gap. "never" is what the invention looked like.
LIVE = [
    {"q": "Which beaches should I visit in Hyderabad?", "answer": None,
     "never": ("beach", "sea", "coast", "బీచ్")},
    {"q": "How far is Delhi from Jaipur by road?",
     "answer": ("280", "two hundred eighty", "two hundred and eighty"),
     "never": ("500", "five hundred", "four hundred", "600")},
]
ADMISSIONS = ("don't have that information", "do not have that information",
              "not have that information", "don't have that info")


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def retrieval() -> None:
    store = default_store()
    print(f"retrieval against the live store ({len(store.facts)} facts)")
    for question, expected in RETRIEVAL:
        hits = store.search(question)
        got = hits[0].fact.topic if hits else None
        check(f"{question:<48} -> {got or 'nothing'}", got == expected,
              f"expected {expected}, matched {[h.fact.topic for h in hits]}")

    print("\nthe prompt the model is given")
    hits = store.search("what are your timings?")
    prompt = store.prompt(hits)
    check("names the facts it may use", "FACTS YOU HAVE BEEN GIVEN" in prompt and "ten" in prompt)
    check("with nothing matched, says so plainly", "none of the stored facts match"
          in store.prompt([]))
    check("the honesty rule spells out the six languages",
          all(p in HONESTY for p in ("I don't have that information", "जानकारी नहीं है", "సమాచారం లేదు",
                                     "information இல்ல", "ನನ್ನ ಹತ್ರ ಇಲ್ಲ", "എന്റെ കയ്യിൽ ഇല്ല")))
    check("and forbids estimating", "do not guess, estimate" in HONESTY)

    print("\nwhich facts a reply actually used")
    hits = store.search("how much is a 2 bhk?")
    check("a reply quoting the price counts as used",
          store.used(hits, "A two bedroom flat is sixty two lakh rupees.") == [hits[0].fact.id])
    check("a reply that dodges the question does not",
          store.used(hits, "I don't have that information right now.") == [])

    print("\n  across scripts, by the numbers both sides share")
    all_facts = store.given("anything")
    cases = [
        ("Telugu price, numbers as Telugu words", "ధర ఎంత?",
         "రెండు బెడ్‌రూమ్ ఫ్లాట్ ధర అరవై రెండు లక్షలు, కార్ పార్కింగ్‌తో.", "f2-price2bhk"),
        ("Tamil site visits, digits", "எப்போது வரலாம்?",
         "சைட் விஜிட் தினமும் 11 முதல் 5 வரை, முன் பதிவு தேவையில்லை.", "f4-visit"),
        ("Tamil distance, numbers as Tamil words", "எவ்வளவு தொலைவு?",
         "டில்லி முதல் ஜெய்ப்பூர் வரை சுமார் இருநூறு எண்பது கிலோமீட்டர்.", "f6-delhijaipur"),
        ("Hindi hours, numbers as Hindi words", "कब खुलता है?",
         "ऑफिस सुबह दस से शाम सात तक खुला रहता है।", "f1-hours"),
    ]
    for note, question, reply, want in cases:
        check(note, store.used(all_facts, reply, question) == [want],
              store.used(all_facts, reply, question))
    telugu_location = "మా ఆఫీస్ కుకట్‌పల్లిలో మెట్రో స్టేషన్‌కు ఎదురుగా ఉంది."
    check("a Telugu reply with no numbers cannot be matched, and says so",
          not store.used(all_facts, telugu_location)
          and store.undecidable(all_facts, telugu_location))
    echo_q, echo_r = "Which beaches should I visit in Hyderabad?", "Hyderabad is inland, so there are no beaches."
    check("a word the caller said is not evidence the fact was used",
          store.used(all_facts, echo_r, echo_q) == [], store.used(all_facts, echo_r, echo_q))


def what_the_model_sees() -> None:
    """While the store is small the model gets all of it, not just the keyword matches."""
    store = default_store()
    print("\nwhat the model is given")
    given = store.given("Which beaches should I visit in Hyderabad?")
    check("every fact is given while the store is small", len(given) == len(store.facts))
    check("and the dashboard still knows which ones the words matched",
          [h.fact.topic for h in given if h.score] == ["site visits"])
    hindi = store.given("ट्राना होम्स कब खुलता है?")
    check("a phrasing no keyword covers still gets the facts",
          len(hindi) == len(store.facts) and not any(h.score for h in hindi))

    with tempfile.TemporaryDirectory() as tmp:
        big = FactStore(Path(tmp) / "facts.json")
        for n in range(30):
            big.upsert(f"topic {n}", f"Fact number {n} is about widget {n}.", [f"widget{n}"])
        check("a store too big for the prompt falls back to retrieval",
              len(big.given("tell me about widget7")) <= 6)
        check("and retrieval still finds the right one",
              big.given("tell me about widget7")[0].fact.topic == "topic 7")


# (reply, facts it used, reply is in another script from the facts, what should be flagged)
CLAIMS = [
    # The case this detector was widened for: a categorical claim, no number in sight.
    ("Hyderabad is inland, so there are no beaches there.", [], False, "unsourced claim"),
    ("We don't offer that service.", [], False, "unsourced claim"),
    ("The office is closed on Sunday.", [], False, "unsourced claim"),
    ("There is no parking at the site.", [], False, "unsourced claim"),
    ("Trana Homes has three branches in the city.", [], False, "unsourced claim"),
    ("Site visits are available every day.", [], False, "unsourced claim"),
    # Numbers, as before.
    ("Delhi to Jaipur is about 280 kilometres.", [], False, "unsourced claim"),
    ("The office is open ten to seven.", [], False, "unsourced claim"),
    # A fact was used: not a flag, whatever it says.
    ("Delhi to Jaipur is about 280 kilometres.", ["f6-delhijaipur"], False, ""),
    ("The office is closed on Sunday.", ["f1-hours"], False, ""),
    # Admitting, refusing, asking, offering, agreeing: none of these state a fact.
    ("I don't have that information.", [], False, ""),
    ("నా దగ్గర ఆ సమాచారం లేదు.", [], False, ""),
    ("I'm not able to do that yet.", [], False, ""),
    ("What would you like to know?", [], False, ""),
    ("Sure, happy to help.", [], False, ""),
    ("Okay.", [], False, ""),
    ("Would you like me to tell you about our flats?", [], False, ""),
    # In another script, so a fact may have been used and cannot be matched: worth seeing,
    # not worth accusing.
    ("హైదరాబాద్‌లో బీచ్‌లు లేవు.", [], True, "unverified claim"),
    ("சைட் விஜிட் தினமும் இருக்கும்.", [], True, "unverified claim"),
]


def claims() -> None:
    print("\nwhat counts as a claim with no fact behind it")
    for reply, used, undecidable, expected in CLAIMS:
        got = claim_kind(reply, used, undecidable)
        check(f"{reply[:52]:<54} -> {got or 'nothing'}", got == expected,
              f"expected {expected or 'nothing'}")


def editing() -> None:
    print("\nediting the store (a temporary copy)")
    with tempfile.TemporaryDirectory() as tmp:
        store = FactStore(Path(tmp) / "facts.json")
        fact = store.upsert("parking", "There are two visitor parking slots at the gate.", ["parking", "car"])
        check("a new fact is found by its keyword", store.search("is parking available?")[0].fact.id == fact.id)
        store.upsert("parking", "Parking is free for visitors.", ["parking"], fact_id=fact.id)
        check("editing keeps one fact, not two", len(store.facts) == 1 and "free" in store.facts[0].text)
        check("it survives a reload", FactStore(store.path).facts[0].text == store.facts[0].text)
        check("deleting removes it", store.delete(fact.id) and not FactStore(store.path).facts)
        check("deleting something gone is not an error", store.delete("nope") is False)


async def live() -> None:
    from voice_agent.config import load_settings
    from voice_agent.llm import SYSTEM_PROMPT, GroqLLM

    store = default_store()
    llm = GroqLLM(load_settings().groq_api_key)
    print("\nthe two questions it used to answer with inventions")
    try:
        for case in LIVE:
            question = case["q"]
            hits = store.search(question)
            messages = [{"role": "system", "content": SYSTEM_PROMPT},
                        {"role": "system", "content": store.prompt(hits)},
                        {"role": "system", "content": HONESTY},
                        {"role": "user", "content": question}]
            reply = "".join([delta async for delta in llm.stream_reply(messages)]).strip()
            print(f"\n  Q: {question}\n  A: {reply}")
            print(f"     facts given: {[h.fact.topic for h in hits] or 'none'}")
            low = reply.lower()
            if case["answer"] is None:
                check("admits it has no such fact", any(p in low for p in ADMISSIONS), reply)
                check("and cites no fact it was not given", not store.used(hits, reply), reply)
            else:
                check("answers from the stored fact", any(a in low for a in case["answer"]), reply)
                check("and the dashboard sees the fact as used", bool(store.used(hits, reply)), reply)
            check("invents nothing", not any(f in low for f in case["never"]), reply)
    finally:
        await llm.aclose()


def main() -> None:
    retrieval()
    claims()
    what_the_model_sees()
    editing()
    if "--live" in sys.argv:
        asyncio.run(live())
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
