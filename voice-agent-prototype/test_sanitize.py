"""Standalone check for the text that reaches TTS.

    python test_sanitize.py

Covers the two guarantees in voice_agent/sanitize.py: no markdown reaches Cartesia,
and a reply cut off by the token cap is never spoken mid-word.
"""

import sys

from voice_agent import templates
from voice_agent.conversation import CUT_OFF_MARKER
from voice_agent.sanitize import ReplyFilter, strip_markdown, whole_sentences

# Verbatim reply from gpt-oss-120b that hit max_tokens=300 and was voiced ending on a
# bare "ఈ". Kept exactly as generated, invented beaches included.
TRUNCATED_TELUGU = (
    "ఖచ్చితంగా! Hyderabad లో వీకెండ్‌లో చూడదగ్గ కొన్ని ప్రదేశాలు:\n"
    "\n"
    "- చార్మిన్‌గుట్ట: చార్మిన్‌గుట్ట, హుస్సేన్ సాగర్, మిర్చి బౌల్స్‌కి దగ్గరగా, మంచి దృశ్యాలు, చల్లని వాతావరణం.\n"
    "- హుస్సేన్ సాగర్ & బోటానికల్ గార్డెన్స్: సరస్సు పక్కన నడక, బోటు రైడ్, పూలు, పక్షులు.\n"
    "- గోల్కొండ ఫోర్ట్: చారిత్రక కోట, మ్యూజియం, పిక్నిక్ స్థలం.\n"
    "- బిర్లా మందిరం (బిర్లా హిల్స్): పర్వత శిఖరంలో ఉన్న ఈ మందిరం, especially sunset సమయంలో బాగుంటుంది.\n"
    "- సాలార్‌జంగ్‌ బీచ్: మీరు కొంచెం డ్రైవ్ చేయడానికి సిద్ధంగా ఉంటే, ఈ బీచ్ బాగుంది.\n"
    "- రామోజీ ఫిల్మ్ సిటీ: టూర్స్, లైవ్ షోలు, మ్యూజిక్ ఫౌండేషన్.\n"
    "- లేడీ బీచ్ (సీబీ): మీరు బీచ్‌కి వెళ్లాలని అనుకుంటే, ఈ"
)
TRUNCATED_TELUGU_LAST_COMPLETE = "టూర్స్, లైవ్ షోలు, మ్యూజిక్ ఫౌండేషన్."

MARKDOWN_CASES: list[tuple[str, str, str]] = [
    ("- one\n- two", "one. two", "bullet dashes"),
    ("* first\n* second", "first. second", "bullet asterisks"),
    ("1. alpha\n2. beta", "alpha. beta", "ordered list"),
    ("**bold** text", "bold text", "bold"),
    ("_italic_ and *emphasis*", "italic and emphasis", "italic"),
    ("## Heading\nBody here.", "Heading. Body here.", "header"),
    ("See [the docs](http://x.y) now", "See the docs now", "link"),
    ("`code` span", "code span", "inline code"),
    ("> quoted line", "quoted line", "blockquote"),
    ("a\n\n---\n\nb", "a. b", "horizontal rule"),
    ("Plain sentence, nothing to do.", "Plain sentence, nothing to do.", "no markdown"),
    ("Call me at 6.30 today.", "Call me at 6.30 today.", "decimal kept"),
    ("ఖచ్చితంగా! ఇవి చూడండి:\n- గోల్కొండ\n- చార్మినార్",
     "ఖచ్చితంగా! ఇవి చూడండి: గోల్కొండ. చార్మినార్", "telugu bullets"),
]

failures = 0


def check(label: str, ok: bool, detail: str = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{('  ' + detail) if detail else ''}")


def stream(text: str, filt: ReplyFilter, truncated: bool, chunk: int = 3) -> str:
    """Feed `text` through the filter in small deltas, like Groq streaming."""
    out = [filt.feed(text[i:i + chunk]) for i in range(0, len(text), chunk)]
    out.append(filt.finish(truncated=truncated))
    return "".join(out).strip()


def has_markdown(text: str) -> bool:
    return any(m in text for m in ("**", "- ", "* ", "#", "`")) or text.lstrip().startswith(("1.", "2."))


def main() -> None:
    print("markdown stripping")
    for raw, expected, note in MARKDOWN_CASES:
        got = strip_markdown(raw)
        check(f"{note:<20} {got!r}", got == expected, "" if got == expected else f"expected {expected!r}")

    print("\nthe verbatim reply that was voiced ending on 'ఈ' (max_tokens=300, as it ran)")
    got = stream(TRUNCATED_TELUGU, ReplyFilter(max_tokens=300), truncated=True)
    check("ends on the last complete item", got.endswith(TRUNCATED_TELUGU_LAST_COMPLETE))
    check("the dangling 'ఈ' clause is not spoken", "అనుకుంటే, ఈ" not in got)
    check("no markdown left", not has_markdown(got))
    print(f"  spoken tail: …{got[-60:]}")

    print("\ntruncation at the real default cap (max_tokens=500)")
    # A short reply cut off early -- i.e. reasoning used most of the budget. The old
    # delta-counting guard never engaged here, so the half sentence was spoken.
    reply = "Sure, here is the plan. First, book the train tonight. Then pack light and le"
    got = stream(reply, ReplyFilter(max_tokens=500), truncated=True)
    check("partial final sentence dropped", got == "Sure, here is the plan. First, book the train tonight.", repr(got))

    print("\ntruncated list whose items have no full stops")
    got = stream("Places to visit:\n- Charminar\n- Golconda Fort\n- Hussain Sa", ReplyFilter(max_tokens=500),
                 truncated=True)
    check("complete items kept, partial item dropped", got == "Places to visit: Charminar. Golconda Fort.", repr(got))

    print("\nnot truncated -> nothing is dropped")
    got = stream("First sentence. Second one trails off", ReplyFilter(max_tokens=500), truncated=False)
    check("tail kept when the model stopped normally", got == "First sentence. Second one trails off", repr(got))

    print("\nfirst sentence still streams word by word (latency)")
    filt = ReplyFilter(max_tokens=500)
    early = "".join(filt.feed(d) for d in ["Hello ", "there ", "my ", "friend "])
    check("words released before any sentence ends", early.strip() == "Hello there my friend", repr(early))

    reasoning_leaks()
    sentence_limit()
    tail_sentence()
    first_question()
    exact_lines()
    asides()
    repeats()
    unfinished_endings()

    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


# Verbatim LLM output from real calls on 19-20 Sep 2026, where gpt-oss wrote a note to itself
# into the reply, glued on with no space, then started the answer again. All but the 56-letters
# one were spoken: "Need comply 15 words." and "Need better joke." got past the word patterns,
# which is why a glued seam after Indic text now counts as a note by itself.
LEAKS = [
    ("Telugu call: note, then the answer rewritten in English",
     'క్షమించండి, మీరు ఏ విషయం గురించి అడుగుతున్నారో స్పష్టంగా చెప్పగలరా?User wants maybe info about '
     '"వెంకట aunty". Ask clarification.I\'m not sure I understand. Could you tell me a bit more about '
     'what you\'d like to know regarding వెంకట aunty?',
     "క్షమించండి, మీరు ఏ విషయం గురించి అడుగుతున్నారో స్పష్టంగా చెప్పగలరా?"),
    ("Tamil call: note, then the same answer again",
     "நிச்சயமாக, தமிழில் பேசலாம்! என்னை எப்படி உதவ வேண்டும்?User wants Tamil conversation.நிச்சயமாக, "
     "தமிழில் பேசலாம்! என்னை எப்படி உதவ வேண்டும்?",
     "நிச்சயமாக, தமிழில் பேசலாம்! என்னை எப்படி உதவ வேண்டும்?"),
    ("Telugu call, 20 Sep: 'Need to respond to last query.', then the answer again",
     "తెలుగులో 56 అక్షరాలు ఉంటాయి.Need to respond to last query.తెలుగులో 56 అక్షరాలు ఉంటాయి.",
     "తెలుగులో 56 అక్షరాలు ఉంటాయి."),
    ("Telugu call, 20 Sep: 'Need comply 15 words.' (was spoken)",
     "PM అంటే “post meridiem”, అంటే మధ్యాహ్నం తర్వాత సమయం.Need comply 15 words.PM అంటే “post meridiem”, "
     "మధ్యాహ్నం తర్వాత గంటలను సూచిస్తుంది.",
     "PM అంటే “post meridiem”, అంటే మధ్యాహ్నం తర్వాత సమయం."),
    ("Telugu call, 20 Sep: 'Need better joke.' after a closing quote (was spoken)",
     "ఒక పన్నీరు ప్యాకెట్\u200cకి “బ్రేక్\u200cఫాస్ట్” అంటే, “బ్రేక్\u200cఫాస్ట్” కాదు, “బ్రేక్\u200cఫాస్ట్”!Need better "
     "joke.పిల్లి బస్సులోకి వెళ్లి: “నాకు టికెట్\u200c లేకపోయినా, మియావ్\u2011మియావ్ పాయింట్\u200c మాత్రమే!”",
     "ఒక పన్నీరు ప్యాకెట్\u200cకి “బ్రేక్\u200cఫాస్ట్” అంటే, “బ్రేక్\u200cఫాస్ట్” కాదు, “బ్రేక్\u200cఫాస్ట్”!"),
    ("a new wording after Hindi: caught by the glued seam alone",
     "जी हाँ, मैं मदद कर सकता हूँ।Keep answers tight.जी हाँ, मैं मदद कर सकता हूँ।",
     "जी हाँ, मैं मदद कर सकता हूँ।"),
    ("a new wording after English: caught by the glued seam alone",
     "Sure, the flat is available from Monday.Maybe mention price.The flat is available from Monday.",
     "Sure, the flat is available from Monday."),
]


def released_pieces(text: str, chunk: int) -> list[str]:
    """Every piece the filter hands to TTS, fed `chunk` characters at a time."""
    filt = ReplyFilter(max_tokens=300)
    pieces = [filt.feed(text[i : i + chunk]) for i in range(0, len(text), chunk)]
    return pieces + [filt.finish(truncated=False)]


def reasoning_leaks() -> None:
    print("\nleaked reasoning is never spoken (the exact transcripts from the calls)")
    for label, reply, answer in LEAKS:
        print(f"  {label}")
        for chunk in (1, 2, 3, 4, 5, 8, 13, len(reply)):
            pieces = released_pieces(reply, chunk)
            spoken = "".join(pieces).strip()
            note = reply[len(answer):][:6]
            leaked = [p for p in pieces if note in p]
            check(f"fed {chunk:>3} chars at a time: only the answer is spoken, once",
                  spoken == answer and not leaked, repr(spoken))
        filt = ReplyFilter(max_tokens=300)
        for i in range(0, len(reply), 4):
            filt.feed(reply[i : i + 4])
        filt.finish(truncated=False)
        check("the cut-out text is reported for the log", filt.dropped_reasoning == reply[len(answer):],
              repr(filt.dropped_reasoning[:40]))

    print("\n  a note at the very start: skipped, and the answer after it is spoken")
    got = stream("User wants Hindi. Respond in Hindi.नमस्ते! मैं आपकी कैसे मदद कर सकता हूँ?",
                 ReplyFilter(max_tokens=300), truncated=False)
    check("only the Hindi answer", got == "नमस्ते! मैं आपकी कैसे मदद कर सकता हूँ?", repr(got))

    print("\n  ordinary replies pass untouched (things a caller may really hear)")
    for reply in [
        "I can answer that. The flat is available from Monday.",
        "Should I book it for you? The user manual is on our website.",
        "Users can log in with their phone number. We need your address to deliver it.",
        "Ask your doctor before changing the dose. Reply to this message if you need anything.",
        "The price is ₹1.2 crore. Let's see, the nearest branch is in Madhapur.",
        "मैं हिंदी में जवाब दे सकता हूँ। User manual भेज दूँ?",
        "2‑BHK flats in Hyderabad typically range from around ₹30 lakh up to ₹1.2 crore, depending on the locality.",
        # a real reply from 19 Sep that starts a sentence with "Need"
        "I don\u2019t have specific listings, but you can check local real\u2011estate websites or contact a "
        "Hyderabad broker for two\u2011bedroom flats. Need any tips on what to look for?",
        "Need a better answer? Just ask me again.",
        # glued full stops that are not notes: abbreviations and initials
        "నేను B.Tech చదివాను. He has a Ph.D in physics.",
        "Dr.Reddy's clinic opens at 9. It is near the bus stop.",
        "ఎన్.టి.ఆర్ గారు 1982లో పార్టీ పెట్టారు.",
        # a first sentence ending in a number (its "9." once looked like a list marker)
        "The clinic opens at 9. It is near the school.",
        "It costs 30.",
        "Call 100. They will help.",
        # a quote closed after a question mark, mid-sentence (reply 6 of the 20 Sep call)
        "మీ మొదటి ప్రశ్న “మాట్లాడగలుగుతామండి?” అని అడిగారు.",
    ]:
        got = stream(reply, ReplyFilter(max_tokens=300), truncated=False)
        check(f"{reply[:58]}…", got == reply, repr(got))

    print("\n  latency: an ordinary first word is still released at once")
    filt = ReplyFilter(max_tokens=300)
    check("'Sure ' is released immediately", filt.feed("Sure ").strip() == "Sure")
    filt = ReplyFilter(max_tokens=300)
    check("'నమస్కారం ' is released immediately", filt.feed("నమస్కారం ").strip() == "నమస్కారం")
    filt = ReplyFilter(max_tokens=300)
    held = filt.feed("The ") + filt.feed("flat ")
    check("'The flat ' is released as soon as it cannot be 'The user…'", held.strip() == "The flat", repr(held))



# (reply, what is spoken with max_sentences=2)
LIMITED = [
    ("Sure! Virat Kohli is a famous Indian cricketer. He captained India for many years. Want to know more?",
     "Sure! Virat Kohli is a famous Indian cricketer. He captained India for many years."),
    ("TDP was founded in 1982 by N. T. Rama Rao, a film star. It focuses on Telugu pride. Anything else?",
     "TDP was founded in 1982 by N. T. Rama Rao, a film star. It focuses on Telugu pride."),
    ("2‑BHK flats cost around ₹1.2 crore in Madhapur. Prices are lower in Kukatpally. Shall I compare areas?",
     "2‑BHK flats cost around ₹1.2 crore in Madhapur. Prices are lower in Kukatpally."),
    ("అవును, Virat Kohli ఒక ప్రసిద్ధ భారత క్రికెట్ ఆటగాడు. ఆయన చాలా సంవత్సరాలు కెప్టెన్‌గా ఉన్నారు. ఇంకా ఏమైనా కావాలా?",
     "అవును, Virat Kohli ఒక ప్రసిద్ధ భారత క్రికెట్ ఆటగాడు. ఆయన చాలా సంవత్సరాలు కెప్టెన్‌గా ఉన్నారు."),
    ("हाँ, मैं हिंदी में बात कर सकता हूँ। आप क्या जानना चाहते हैं? मैं कई विषयों पर मदद कर सकता हूँ।",
     "हाँ, मैं हिंदी में बात कर सकता हूँ। आप क्या जानना चाहते हैं?"),
    ("Hello! How can I help you today?", "Hello! How can I help you today?"),
]


# (reply, what is spoken with the phone's limits and one short closing sentence after them;
# None for all of it): replies from the 7 Dec 2026 solar replay and rerun, which lost their
# closing question, the survey clause the prompt requires, or the goodbye.
TAIL_SENTENCE = [
    ("Hi! I'm the Example Solar assistant. The cost depends on your roof, usage and system size, "
     "so we'll give you a quotation after a free site survey. Would you like one?", None),
    ("So, Suresh Kumar from Haranathapuram, and we'll call you tomorrow evening after five to arrange "
     "the free survey. Is that correct?", None),
    ("बिल में बचत आपके usage और सिस्टम साइज पर निर्भर करेगी; मुफ्त साइट सर्वे के बाद हम सटीक अनुमान बता देंगे। "
     "क्या आप सर्वे चाहेंगे?", None),
    ("PM Surya Ghar స్కీమ్\u200cలో 1\u202fkW కి ₹30,000, 2\u202fkW కి ₹60,000, 3\u202fkW లేదా ఎక్కువకి ₹78,000 సబ్సిడీ "
     "ఉంటుంది, eligibility మరియు approval మీద ఆధారపడి. మా టీం సైట్ సర్వే సమయంలో ఇది final గా confirm చేస్తారు.", None),
    ("Our team will call you tomorrow evening to arrange the free site survey and confirm everything. "
     "Thank you, and goodbye!", None),
    ("One two three. Four five six. Seven eight nine.", None),
    ("One two three. Four five six. Seven eight nine. Ten eleven twelve.", "One two three. Four five six. Seven eight nine."),
    ("One two three. Four five six. Is that right? And another?", "One two three. Four five six. Is that right?"),
    ("Is it for your home? Four five six. Seven eight nine?", "Is it for your home? Four five six."),
    ("Is it for your home? Four five six. Thank you.", None),
    ("One two three. Four five six. Would you like us to arrange a free site survey at your house at a "
     "time that suits you?", "One two three. Four five six."),
    ("One two three. Four five six. Our team will call you back tomorrow evening to schedule the survey.",
     "One two three. Four five six."),
]


def tail_sentence() -> None:
    print("\none short closing sentence after the limit is still spoken, but not a second question")
    for reply, expected in TAIL_SENTENCE:
        expected = expected or reply
        for chunk in (1, 3, 7, len(reply)):
            filt = ReplyFilter(max_tokens=300, max_sentences=2, soft_max_chars=90, tail_chars=60)
            got = stream(reply, filt, truncated=False, chunk=chunk)
            if chunk == 1 or got != expected:
                check(f"{reply[:40]}… -> {got[-28:]!r}", got == expected, repr(got))
    filt = ReplyFilter(max_tokens=300, max_sentences=2, soft_max_chars=90, tail_chars=60)
    for piece in ("One two three. ", "Four five six. ", "Thank you. ", "Goodbye now. "):
        filt.feed(piece)
    check("the stream is stopped once the closing sentence is out",
          filt.capped and filt.cut_text.strip() == "Goodbye now.", repr((filt.capped, filt.cut_text)))
    filt = ReplyFilter(max_tokens=300, max_sentences=2, soft_max_chars=90, tail_chars=60)
    filt.feed("One two three. ")
    filt.feed("Four five six. ")
    check("...and not before: the sentence after the limit is awaited", not filt.capped)
    got = stream("One two three. Four five six. Seven eight nine.",
                 ReplyFilter(max_tokens=300, max_sentences=2, soft_max_chars=90), truncated=False)
    check("without tail_chars nothing follows the limit (the default)", got == "One two three. Four five six.", repr(got))


# The solar template's exact lines, all four languages, as an employee's filter gets them.
SOLAR_LINES = tuple(line for pairs in templates.exact_lines(templates.load("solar_inbound"), "Example Solar",
                                                            "Sampletown").values() for _, line in pairs)
# Qwen's Telugu subsidy reply in the 8 Dec rerun (S16), as streamed until the limit stopped it
# at "Survey", completed with the line it was writing: the template's Telugu survey line.
S16_SUBSIDY = ("PM Surya Ghar scheme లో 1 kW కి ₹30,000, 2 kW కి ₹60,000, 3 kW లేదా అంతకంటే ఎక్కువకు ₹78,000 వరకు "
               "subsidy ఉంటుంది. eligibility, approval బట్టి. Survey లో మా team confirm చేస్తారు.")
S16_WITHOUT_SURVEY = S16_SUBSIDY[: S16_SUBSIDY.index(" Survey")]
# Over the 90-character limit on its own, so what follows it is a closing sentence.
LONG = "Sure, I understand you would like the survey done tomorrow morning at your house, before work."
# (reply, what the phone speaks with the exact lines; None: all of it)
EXACT_LINES = [
    (S16_SUBSIDY, None),
    (S16_SUBSIDY + " మీ పేరు చెప్పండి. మీ locality ఏంటి?", S16_SUBSIDY + " మీ పేరు చెప్పండి."),
    (f"{LONG} I can’t book it on this call; our team will call you back to schedule it.", None),
    # after the one short closing sentence: only an exact line may still follow
    (f"{LONG} Okay, thank you. Our team will confirm whether we serve Ongole.", None),
    (f"{LONG} Okay, thank you. Our team will confirm whether we serve Kavali town area.", None),
    (f"{LONG} ठीक है जी। मैं call transfer नहीं कर सकती, लेकिन हमारी team आपको call करेगी।", None),
    (f"{LONG} Is that okay? Our team confirms it at the survey.", f"{LONG} Is that okay?"),
    (f"{LONG} The team also checks the roof, the shade and the wiring on the day. Our team confirms it at the survey.",
     LONG),
    (f"{S16_WITHOUT_SURVEY} Survey లో మా team confirm చేస్తారు, తర్వాత మీకు quotation పంపిస్తారు అండి.",
     S16_WITHOUT_SURVEY),
]


def exact_lines() -> None:
    print("\nan employee's exact lines always pass the limit as closing sentences, in any of its languages")
    check("the solar template gives 8 lines in each of 4 languages", len(SOLAR_LINES) == 32, str(len(SOLAR_LINES)))
    for reply, expected in EXACT_LINES:
        expected = expected or reply
        for chunk in (1, 3, 7, len(reply)):
            filt = ReplyFilter(max_tokens=300, max_sentences=2, soft_max_chars=90, tail_chars=60,
                               end_at_question=True, exact_lines=SOLAR_LINES)
            got = stream(reply, filt, truncated=False, chunk=chunk)
            if chunk == 1 or got != expected:
                check(f"{reply[-40:]!r} -> {got[-32:]!r}", got == expected, repr(got))
    got = stream(S16_SUBSIDY, ReplyFilter(max_tokens=300, max_sentences=2, soft_max_chars=90, tail_chars=60,
                                          end_at_question=True), truncated=False)
    check("without exact lines (Trana) the survey line is cut, as on 8 Dec", got == S16_WITHOUT_SURVEY, repr(got))
    filt = ReplyFilter(max_tokens=300, max_sentences=2, soft_max_chars=90, tail_chars=60, end_at_question=True,
                       exact_lines=SOLAR_LINES)
    for piece in S16_SUBSIDY.split(" "):
        filt.feed(piece + " ")
    check("the stream is not stopped while exact lines may still follow", not filt.capped)
    filt.feed("మీ పేరు చెప్పండి. ")
    filt.feed("మీ locality ఏంటి? ")
    check("...and is stopped at the first sentence after them that may not be spoken",
          filt.capped and filt.cut_text.strip() == "మీ locality ఏంటి?", repr((filt.capped, filt.cut_text)))


# (reply, what the phone speaks: it ends after the first question; a short closing sentence
# only if no question came before it). The first three are verbatim from the 7 Dec solar rerun.
FIRST_QUESTION = [
    ('సురేష్ కుమార్ గారు, మీరు ఏ area లో ఉంటారు?మీకు కాల్ చేయడానికి ఏ సమయం బెటర్ ఉంటుంది?సాధారణంగా మీ electricity bill ఎంత ఉంటుంది?స',
     'సురేష్ కుమార్ గారు, మీరు ఏ area లో ఉంటారు?'),
    ('సురేష్ గారు, మీరు కాల్ కోసం ఏ సమయం ఇష్టపడతారు?అలాగే, మీ నెలవారీ electricity bill సుమారు ఎంత?సురేష్ కుమార్, మాగుంట లేఅవుట్, మీరు చెప్పిన కాల్ సమయం. ఇది',
     'సురేష్ గారు, మీరు కాల్ కోసం ఏ సమయం ఇష్టపడతారు?'),
    ('When would you like us to call you back to schedule the survey?(Waiting for user)What is your average monthly electricity bill?When would you like us to call you back?(Waiting)Do you know your average monthly electricity bill amount?(Waiting)Okay, could you tell me your average monthly electricity bill?(Waiting)Sure, just let me know your average',
     'When would you like us to call you back to schedule the survey?'),
    ("Can I take your name? Our team will call you back.", "Can I take your name?"),
    ("So that's Suresh, Haranathapuram, tomorrow after 5. Is that correct? Thank you.",
     "So that's Suresh, Haranathapuram, tomorrow after 5. Is that correct?"),
    ("Sure. Which locality is your house in? And your monthly bill?", "Sure. Which locality is your house in?"),
    ("PM Surya Ghar gives up to ₹78,000 for 3 kW or more, subject to eligibility and approval. "
     "Our team confirms it at the survey.", None),
    ("Our team will call you tomorrow evening to arrange the free site survey and confirm everything. "
     "Thank you, and goodbye!", None),
    ("One two three. Four five six. Is that right?", None),
    ("Hello! How can I help you today?", None),
]


def first_question() -> None:
    print("\non the phone a reply ends after its first question (7 Dec solar rerun)")
    for reply, expected in FIRST_QUESTION:
        expected = expected or reply
        for chunk in (1, 3, 7, len(reply)):
            filt = ReplyFilter(max_tokens=300, max_sentences=2, soft_max_chars=90, tail_chars=60, end_at_question=True)
            got = stream(reply, filt, truncated=False, chunk=chunk)
            if chunk == 1 or got != expected:
                check(f"{reply[:40]}… -> {got[-28:]!r}", got == expected, repr(got))
    filt = ReplyFilter(max_tokens=300, max_sentences=2, soft_max_chars=90, tail_chars=60, end_at_question=True)
    filt.feed("Which locality is it in? ")
    check("the stream is stopped at the question, before what follows arrives",
          filt.capped and filt.ended_at_question)
    filt = ReplyFilter(max_tokens=300, max_sentences=2, soft_max_chars=90, tail_chars=60, end_at_question=True)
    filt.feed("One two three. ")
    check("...and not at a statement", not filt.capped and not filt.ended_at_question)
    got = stream("Is it for your home? Four five six.", ReplyFilter(max_tokens=300, max_sentences=2), truncated=False)
    check("off unless asked (the local pipeline)", got == "Is it for your home? Four five six.", repr(got))


# (reply, spoken, asides cut): verbatim replies from the 7 Dec solar rerun, whose bracketed
# examples TTS would have read out.
ASIDES = [
    ("మాగుంట లేఅవుట్, సరి. మీరు ఎప్పుడు కాల్ బ్యాక్ కావాలి? (ఉదాహరణ: 3 pm tomorrow)",
     "మాగుంట లేఅవుట్, సరి. మీరు ఎప్పుడు కాల్ బ్యాక్ కావాలి?", ["(ఉదాహరణ: 3 pm tomorrow)"]),
    ("మీ ఇంటి roof type ఏమిటి? (tiles, concrete, metal etc)", "మీ ఇంటి roof type ఏమిటి?",
     ["(tiles, concrete, metal etc)"]),
    ("What kind of roof (concrete, sheet or tiles) do you have?", "What kind of roof do you have?",
     ["(concrete, sheet or tiles)"]),
    ("We call back (usually within a day. Sometimes two) to fix a time.", "We call back to fix a time.",
     ["(usually within a day. Sometimes two)"]),
    ("Sure (that is, (nested) aside) fine.", "Sure fine.", ["(nested)", "(that is, aside)"]),
    ("No brackets here. None at all.", "No brackets here. None at all.", []),
    # Round 2 rerun, verbatim: an aside glued between sentences. Cut after the repeat check, it
    # hid the repeat (spoken twice), and the next question was spoken glued on ("survey?What").
    ("మీకు ఏ సమయం కాల్ చేయాలని అనుకుంటున్నారు?మీకు ఏ సమయం కాల్ చేయాలని అనుకుంటున్నారు?(Waiting for your reply)",
     "మీకు ఏ సమయం కాల్ చేయాలని అనుకుంటున్నారు?", ["(Waiting for your reply)"]),
    ("When would you like us to call you back to schedule the survey?(Waiting for user)What is your average "
     "monthly electricity bill?", "When would you like us to call you back to schedule the survey? What is your "
     "average monthly electricity bill?", ["(Waiting for user)"]),
    ("We call you today.(see notes)Then we fix a time.", "We call you today. Then we fix a time.", ["(see notes)"]),
    ("Our [website](https://example.com) has it.", "Our website has it.", []),
]


def asides() -> None:
    print("\nasides in brackets are cut, not spoken (7 Dec solar rerun)")
    for reply, expected, cut in ASIDES:
        for chunk in (1, 2, 3, 7, len(reply)):
            filt = ReplyFilter(max_tokens=300)
            got = " ".join(stream(reply, filt, truncated=False, chunk=chunk).split())
            ok = got == expected and filt.asides == cut
            if chunk == 1 or not ok:
                check(f"{reply[:44]}… fed {chunk} at a time", ok, repr((got, filt.asides)))
    filt = ReplyFilter(max_tokens=300)
    early = filt.feed("Tell ") + filt.feed("me (for ") + filt.feed("example ")
    check("nothing after an open bracket is released before it closes", "(" not in early and "example" not in early,
          repr(early))
    got = stream("Tell me your roof type (tiles or concrete", ReplyFilter(max_tokens=300), truncated=False)
    check("a bracket never closed: the bracket goes, the words stay", got == "Tell me your roof type tiles or concrete",
          repr(got))


# Verbatim reply-8 from the Tamil call on 20 Sep: long first sentence, then an initial "எம்."
# that must not be taken for the end of a sentence.
TAMIL_AWARDS = ("தமிழ்நாட்டில் தேசியப் படைப்பு விருதுகளை (National Film Awards) அதிகமாகப் பெற்றவர்களில்\u202fகமல் "
                "ஹாசன் முதன்மை இடத்தில் இருக்கிறார் – அவர் இதுவரை ஆறு முறை அந்த விருதை பெற்றுள்ளார். அதற்கு "
                "அடுத்தவராக இசையமைப்பாளர் இலையராஜா ஐந்து முறை, நடிகை எம். எஸ். சுப்புலட்சுமி நான்கு முறை பெற்றுள்ளனர்.")
LIMITED += [
    ("Virat Kohli is one of India's greatest batsmen and a former captain of the national cricket team. "
     "Want to know more?",
     "Virat Kohli is one of India's greatest batsmen and a former captain of the national cricket team."),
    # Its "(National Film Awards)" is an aside, so it is not spoken either.
    (TAMIL_AWARDS, TAMIL_AWARDS[: TAMIL_AWARDS.index("பெற்றுள்ளார்.") + len("பெற்றுள்ளார்.")].replace(
        " (National Film Awards)", "")),
    ("சரி, அவர் பெயர் எம். ஜி. ராமச்சந்திரன். வேற ஏதாவது?", "சரி, அவர் பெயர் எம். ஜி. ராமச்சந்திரன். வேற ஏதாவது?"),
]


def sentence_limit() -> None:
    print("\nreplies stop at a sentence end after 2 sentences or 90 characters (the phone's limits)")
    for reply, expected in LIMITED:
        for chunk in (1, 3, 7, len(reply)):
            filt = ReplyFilter(max_tokens=300, max_sentences=2, soft_max_chars=90)
            out = [filt.feed(reply[i : i + chunk]) for i in range(0, len(reply), chunk)]
            got = ("".join(out) + filt.finish(truncated=False)).strip()
            ok = got == expected and filt.capped == (got != reply)
            if chunk == 1 or not ok:
                check(f"{reply[:52]}… -> {'capped' if filt.capped else 'whole'}", ok, repr(got))
    filt = ReplyFilter(max_tokens=300, max_sentences=2)
    for piece in ("One two three. ", "Four five six. ", "Seven eight nine. "):
        filt.feed(piece)
    check("what was cut is kept for the log", filt.cut_text.strip() == "Seven eight nine.", repr(filt.cut_text))
    got = stream("First sentence is here. Second one is here too. Third one as well.", ReplyFilter(max_tokens=300),
                 truncated=False)
    check("no limit unless asked (the local pipeline)", got.endswith("Third one as well."), repr(got))
    leak = LEAKS[0][1]
    got = stream(leak, ReplyFilter(max_tokens=300, max_sentences=2), truncated=False)
    check("with a reasoning leak, still only the answer", got == LEAKS[0][2], repr(got))


# Verbatim reply-2 of the Vobiz call on 3 Dec ("Okay. Can you speak in Tamil?"): the same
# sentence twice, glued. It was spoken twice; 5 of 10 replays of the turn did the same.
DOUBLED = "I\u2019m not able to do that yet.I\u2019m not able to do that yet."


def repeats() -> None:
    print("\na sentence the reply already said is not spoken again")
    once = "I\u2019m not able to do that yet."
    for reply, expected, note in [
        (DOUBLED, once, "the 3 Dec reply, glued"),
        ("I'm not able to do that yet. I\u2019m NOT able to do that yet!", "I'm not able to do that yet.",
         "with a space, other apostrophe, case and stop"),
        (once + "I\u2019m not able to do that yet. Is there something else?", once, "and what follows the repeat"),
        ("Yes, it has parking. Yes, it has parking near the metro.",
         "Yes, it has parking. Yes, it has parking near the metro.", "same start, different sentence: kept"),
        ("Okay. Okay. The flat is ready.", "Okay. Okay. The flat is ready.", "a short repeat is not a restart"),
        ("ஆம், நான் தமிழ் பேசலாம்.ஆம், நான் தமிழ் பேசலாம்.", "ஆம், நான் தமிழ் பேசலாம்.", "Tamil, glued"),
    ]:
        for chunk in (1, 2, 3, 5, 8, len(reply)):
            filt = ReplyFilter(max_tokens=300, max_sentences=2, soft_max_chars=90)
            got = stream(reply, filt, truncated=False, chunk=chunk)
            if chunk == 1 or got != expected:
                check(f"{note:<46} fed {chunk:>2} at a time", got == expected, repr(got))
    filt = ReplyFilter(max_tokens=300)
    stream(DOUBLED, filt, truncated=False)
    check("the repeat is reported for the log, apart from leaked reasoning",
          filt.dropped_repeat == once and not filt.dropped_reasoning, repr(filt.dropped_repeat))
    filt = ReplyFilter(max_tokens=300)
    first = filt.feed("I\u2019m ") + filt.feed("not ")
    check("the first sentence still streams word by word", first.strip() == "I\u2019m not", repr(first))


def phone_filter(**kwargs) -> ReplyFilter:
    """The filter as a phone reply gets it (exotel_app.reply_text)."""
    return ReplyFilter(max_tokens=300, max_sentences=2, soft_max_chars=90, tail_chars=60, end_at_question=True,
                       whole_sentences=True, never_say=(CUT_OFF_MARKER,), **kwargs)


def unfinished_endings() -> None:
    print("\nwhole_sentences(): up to the last finished sentence")
    for text, expected, note in [
        ("Could", "", "8 Dec: one word, no sentence"),
        ("", "", "empty"),
        ("I can't book it on this call; our team will call you back to schedule it. May I have",
         "I can't book it on this call; our team will call you back to schedule it.", "8 Dec: '… May I have'"),
        ("Sure.", "Sure.", "a whole short sentence is kept"),
        ("What is your name?  ", "What is your name?", "a question, trailing space"),
        ("He said \u201cyes.\u201d", "He said \u201cyes.\u201d", "closing quote after the stop"),
        ("సరే అండి. మీ పేరు చెప్తారా", "సరే అండి.", "Telugu, unfinished question"),
        ("ठीक है। आपका नाम", "ठीक है।", "Hindi danda"),
        ("Call me at 6.30", "", "a decimal is not a sentence end"),
        ("Options:\n- Solar\n- Wind", "Options:\n- Solar", "a line break is an end"),
    ]:
        got = whole_sentences(text)
        check(f"{note:<36} {got!r}", got == expected, "" if got == expected else f"expected {expected!r}")

    print("\na phone reply that stops mid-sentence (finish reason 'stop', not 'length')")
    for reply, expected, dropped, note in [
        ("I can't book it on this call; our team will call you back to schedule it. May I have",
         "I can't book it on this call; our team will call you back to schedule it.", "May I have", "8 Dec reply-3"),
        ("Could", "", "Could", "8 Dec reply-5: nothing left, so empty"),
        ("Sure", "", "Sure", "no stop at all: empty too"),
        ("Sure. What is your name?", "Sure. What is your name?", "", "finished: all of it"),
        ("సరే అండి. మీ పేరు చెప్తారా", "సరే అండి.", "మీ పేరు చెప్తారా", "Telugu"),
    ]:
        for chunk in (1, 3, len(reply) or 1):
            filt = phone_filter()
            got = stream(reply, filt, truncated=False, chunk=chunk)
            if chunk == 1 or got != expected or filt.dropped_unfinished != dropped:
                check(f"{note:<38} fed {chunk:>2} at a time: {got!r}",
                      got == expected and filt.dropped_unfinished == dropped,
                      "" if got == expected and filt.dropped_unfinished == dropped
                      else f"dropped {filt.dropped_unfinished!r}")
    filt = phone_filter()
    held = filt.feed("I can't ") + filt.feed("book it ") + filt.feed("on this call")
    check("the first sentence is held until it ends, so a fragment is never passed on", held == "", repr(held))
    check("  and goes out whole once it does", filt.feed(". Our ").strip() == "I can't book it on this call.")
    filt = ReplyFilter(max_tokens=300)
    check("without whole_sentences (the desk pipeline) the first sentence still streams",
          (filt.feed("I can't ") + filt.feed("book")).strip() == "I can't")
    check("  and an unfinished ending is spoken unless the reply hit the token cap",
          stream("Sure. May I have", ReplyFilter(max_tokens=300), truncated=False) == "Sure. May I have")

    print("\nthe memory's cut-off marker is never spoken")
    filt = phone_filter()
    got = stream(f"No worries. {CUT_OFF_MARKER} How can I help?", filt, truncated=False, chunk=4)
    check("cut out of the reply", got == "No worries. How can I help?" and filt.removed_never_say, repr(got))
    filt = phone_filter()
    got = stream(CUT_OFF_MARKER, filt, truncated=False, chunk=5)
    check("a reply that is only the marker is empty", got == "" and filt.removed_never_say, repr(got))


if __name__ == "__main__":
    main()
