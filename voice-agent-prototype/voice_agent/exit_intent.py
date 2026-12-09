"""Detects "end the call" intent in a transcript, before the LLM is involved.

This is deliberately a plain string match, not a model call: hanging up must be
deterministic, instant, and free. The LLM is never asked whether the call should
end -- by the time it would answer, it has already cost a round trip, and it has
no way to actually close a socket.

Matching is in tiers because the vocabulary is not equally unambiguous:

- STRONG phrases ("cut the call", "band karo", "కాల్ కట్ చేయి") mean one thing.
  They end the call wherever they appear in the sentence.
- CLOSING phrases ("okay bye", "సరే అండి bye", "ठीक है bye") end the call when they end
  the utterance, however long it is: callers close a last remark with them.
- WEAK words ("stop", "bas", "ఆపు") mean "end the call" when said alone, but are
  ordinary words inside a longer sentence -- "don't stop", "stop by the shop",
  "बस थोड़ा और". They only count in a short utterance.

Romanized forms are listed alongside native script because Sarvam's codemix mode
returns either, depending on how the speaker said it. Languages: English, Hindi, Telugu,
Tamil, Kannada, Malayalam.
"""

import unicodedata
from dataclasses import dataclass

# A weak word ends the call only if the whole utterance is this short.
MAX_WEAK_WORDS = 3


@dataclass(frozen=True)
class ExitMatch:
    phrase: str
    tier: str  # "strong", "closing" or "weak"
    # "en", "hi", "te", "ta", "kn" or "ml": the language the matched phrase belongs to. Empty when the
    # phrase is made only of loanwords ("call cut"), which every language uses; then the
    # call's own language decides the goodbye.
    language: str


# Codemix STT spells an English loanword in whichever script it likes, and not the same
# way twice: on a real call "call cut chesey" came back as "call కట్ చేసేయ్" -- "call" in
# Latin, "cut" in Telugu script -- a mix no phrase in the list covered, so the hang-up was
# missed and the LLM said goodbye without ending the call. Listing every script
# combination of every phrase does not scale, so the loanwords are folded to one spelling
# before matching. Only unambiguous transliterations of these three words belong here.
_LOANWORDS = {
    "call": ("కాల్", "कॉल", "काल", "கால்", "ಕಾಲ್", "കോൾ"),
    "cut": ("కట్", "कट", "கட்", "ಕಟ್", "കട്ട്"),
    "phone": ("ఫోన్", "फोन", "फ़ोन", "போன்", "ஃபோன்", "ಫೋನ್", "ഫോൺ"),
}
_CANONICAL = {
    unicodedata.normalize("NFC", spelling): word
    for word, spellings in _LOANWORDS.items()
    for spelling in spellings
}


def _tokens(text: str) -> list[str]:
    """Lowercase words, with punctuation and zero-width joiners removed.

    Words are kept whole by category (letters, combining marks, digits) rather than
    with a regex \\w: Python's \\w does not match combining marks, so it silently
    deleted every Devanagari and Telugu vowel sign and virama, reducing "काटो" to
    "क ट" and making different words collide.

    Loanwords are folded to their Latin spelling (see _LOANWORDS), on both the phrase
    lists and the transcript, so "కాల్ కట్" and "call cut" are the same two tokens.
    """
    text = unicodedata.normalize("NFC", text).replace("\u200c", "").replace("\u200d", "").lower()
    words = "".join(c if unicodedata.category(c)[0] in "LMN" else " " for c in text).split()
    return [_CANONICAL.get(word, word) for word in words]


def _compile(phrases: dict[str, list[str]]) -> list[tuple[str, str, tuple[str, ...]]]:
    """(phrase, language, tokens). A phrase of nothing but loanwords belongs to no language:
    on 20 Sep a Tamil caller's "Okay call cut பண்றீங்களா?" matched the Telugu entry "కాల్ కట్"
    and was played the Telugu goodbye. Nor does one listed under more than one language
    (romanized "sari bye" is Tamil, Kannada and Malayalam): the call's language decides."""
    languages: dict[tuple[str, ...], set[str]] = {}
    for language, group in phrases.items():
        for phrase in group:
            languages.setdefault(tuple(_tokens(phrase)), set()).add(language)
    return [
        (phrase, "" if set(tokens) <= _LOANWORDS.keys() or len(languages[tokens]) > 1 else language, tokens)
        for language, group in phrases.items()
        for phrase in group
        if (tokens := tuple(_tokens(phrase)))
    ]


def _contains(words: list[str], phrase: tuple[str, ...]) -> bool:
    """True if `phrase` appears in `words` as consecutive whole words."""
    n = len(phrase)
    return any(tuple(words[i:i + n]) == phrase for i in range(len(words) - n + 1))


_STRONG_PHRASES = {
    "en": [
        "cut the call", "cut call", "cut the phone", "end the call", "end call",
        "hang up", "hangup", "hang up the call", "disconnect the call", "disconnect call",
        "stop the call", "close the call", "drop the call", "finish the call",
        "end the conversation", "goodbye", "good bye",
    ],
    "hi": [
        # Devanagari
        "कॉल काटो", "कॉल काट दो", "काल काटो", "फोन काटो", "फ़ोन काटो", "फोन काट दो",
        "बंद करो", "बंद कर दो", "कॉल बंद करो", "कॉल बंद कर दो", "कॉल खत्म करो",
        "बात खत्म करो", "बस करो", "रहने दो", "अलविदा",
        # romanized
        "call kaato", "call kato", "call kaat do", "call kat do", "phone kaato",
        "phone kato", "band karo", "band kar do", "call band karo", "call band kar do",
        "khatam karo", "khatm karo", "bas karo", "rehne do", "alvida",
        "call cut karo", "call cut kar do", "phone cut karo",
        # mixed script -- what codemix STT actually returns: English loanwords stay in
        # Latin script, so "कॉल काट दो" comes back as "call काट दो"
        "call काटो", "call काट दो", "call काट दीजिए", "phone काटो", "phone काट दो",
        "call कट करो", "call cut करो", "call cut कर दो", "call खत्म करो", "call बंद करो",
        "phone cut करो", "phone cut कर दो",
    ],
    "te": [
        # script
        "కాల్ కట్ చేయి", "కాల్ కట్ చెయ్", "కాల్ కట్ చేయండి", "కాల్ కట్",
        "ఫోన్ కట్ చేయి", "ఫోన్ కట్ చెయ్", "కట్ చేయి", "కట్ చెయ్", "కట్ చేయండి",
        "కాల్ ఆపు", "కాల్ ఆపేయ్", "ఆపేయ్", "ఆపేయండి", "ఆపెయ్", "ఆపండి",
        "ముగించు", "ముగించండి", "కాల్ ముగించు", "మాట్లాడటం ఆపు",
        # romanized
        "call cut cheyi", "call cut chey", "call cut", "cut cheyi", "cut chey",
        "call aapu", "call aapey", "aapey", "aapeyi", "aapev", "aapeyandi",
        "aapandi", "mugimchu", "muginchu",
        # mixed script, as codemix STT returns it ("call cut చెయ్యి")
        "call cut చెయ్యి", "call cut చేయి", "call cut చెయ్", "cut చెయ్యి", "cut చేయి", "cut చెయ్",
        "phone cut చెయ్యి", "call ఆపు", "call ఆపేయ్", "కాల్ కట్ చెయ్యి", "కట్ చెయ్యి",
        # "cut it off", said as a command: nobody says these about a power cut ("కట్" is the
        # same token as "cut", so "cut చేసేయ్" is covered too)
        "కట్ చేసేయ్", "కట్ చేసెయ్", "కట్ చేసేయి", "కట్ చేసెయ్యి", "కట్ చేసేయండి", "కట్ చేసెయ్యండి",
        "cut chesey", "cut cheseyi", "cut chesei", "cut cheseyandi", "cut cheseyyandi",
    ],
    "ta": [
        # script ("போனை வை", "put the phone down", is how Tamil speakers say hang up)
        "கால் கட் பண்ணு", "கால் கட் பண்ணுங்க", "கட் பண்ணு", "கட் பண்ணுங்க", "கட் பண்ணிடு",
        "கட் பண்ணிடுங்க", "போனை வை", "போன வை", "போனை வைங்க", "போன வைங்க", "போன் வை",
        "போனை வச்சிடு", "போனை வச்சிடுங்க", "பேசுறத நிறுத்து",
        # romanized
        "call cut pannu", "call cut pannunga", "cut pannu", "cut pannunga", "cut pannidu",
        "phone vai", "phone vainga", "phone vachidu", "phone vachidunga",
        # mixed script, as codemix STT returns it ("call cut பண்ணு")
        "call cut பண்ணு", "call cut பண்ணுங்க", "cut பண்ணு", "cut பண்ணுங்க", "cut பண்ணிடு",
        "phone வை", "phone வைங்க", "phone வச்சிடு",
    ],
    "kn": [  # needs native-speaker review
        "ಕಾಲ್ ಕಟ್ ಮಾಡಿ", "ಕಾಲ್ ಕಟ್ ಮಾಡು", "ಕಟ್ ಮಾಡಿ", "ಕಟ್ ಮಾಡು", "ಫೋನ್ ಇಡಿ", "ಫೋನ್ ಇಡು",
        "call cut maadi", "call cut madi", "cut maadi", "cut madi",
        "call cut ಮಾಡಿ", "cut ಮಾಡಿ", "cut ಮಾಡು", "phone ಇಡಿ",
    ],
    "ml": [  # needs native-speaker review
        "കോൾ കട്ട് ചെയ്യൂ", "കോൾ കട്ട് ചെയ്യ്", "കോൾ കട്ട് ചെയ്തോളൂ", "കട്ട് ചെയ്യൂ", "കട്ട് ചെയ്യ്",
        "ഫോൺ വെക്കൂ", "ഫോൺ വെച്ചോളൂ", "call cut cheyyoo", "cut cheyyoo",
        "call cut ചെയ്യൂ", "cut ചെയ്യൂ", "cut ചെയ്യ്", "phone വെക്കൂ",
    ],
}

# Only at the very end of what was said: on 5 Dec a Telugu caller's "ఏముందా ఏం చెప్పలేదు
# సమాధానం, okay bye." was six words, too long for the weak "bye", and went to Groq instead.
# "Okay bye, one more question" is not a goodbye yet, and a bare "bye" inside a sentence ("how
# do I say bye in Hindi?") is none at all. "bye" is not folded across scripts like the
# loanwords above: பை is also Tamil for "bag", and ಬೈ Kannada for "scold".
_CLOSING_PHRASES = {
    "en": ["okay bye", "ok bye", "bye bye", "thank you bye", "thanks bye", "alright bye", "all right bye",
           "fine bye", "bye now", "bye then", "bye sir", "bye madam"],
    "hi": ["ठीक है bye", "अच्छा bye", "चलो bye", "ओके bye", "ठीक है बाय", "अच्छा बाय", "चलो बाय", "ओके बाय",
           "बाय बाय", "bye जी", "theek hai bye", "thik hai bye", "accha bye", "acha bye", "achha bye",
           "chalo bye", "bye ji"],
    "te": ["సరే bye", "సరే అండి bye", "ఓకే bye", "bye అండి", "సరే బై", "సరే అండి బై", "ఓకే బై", "బై బై", "బై అండి",
           "sare bye", "sare andi bye", "bye andi"],
    "ta": ["சரி bye", "ஓகே bye", "bye ங்க", "சரி பை", "ஓகே பை", "பை பை", "sari bye", "seri bye"],
    "kn": ["ಸರಿ bye", "ಓಕೆ bye", "ಸರಿ ಬೈ", "ಓಕೆ ಬೈ", "ಬೈ ಬೈ", "sari bye"],  # needs native-speaker review
    "ml": ["ശരി bye", "ഓക്കേ bye", "ശരി ബൈ", "ഓക്കേ ബൈ", "ബൈ ബൈ", "shari bye",  # needs native-speaker review
           "sari bye"],
}

_WEAK_PHRASES = {
    "en": ["stop", "bye", "exit", "quit", "enough", "thats all", "that s all"],
    "hi": ["रुको", "बस", "ruko", "bas"],
    # "chalu" means "enough" in Telugu but "start" in Hindi, so it is only trusted
    # in a very short utterance.
    # "కట్ చేసి" alone ends the call (21:50 call, 9 Dec 2026: the caller said just that and
    # the agent asked what "cut" means), but inside a sentence it is a power cut: "current
    # కట్ చేసి రెండు గంటలు అయింది".
    "te": ["ఆపు", "చాలు", "aapu", "chalu", "saripoyindi", "కట్ చేసి", "cut chesi"],
    # "வச்சிடு" alone is "put it down", but also "keep it" ("அதை அங்கே வச்சிடு").
    "ta": ["நிறுத்து", "போதும்", "வச்சிடு", "வச்சிடுங்க", "வெச்சிடு", "வெச்சிடுங்க", "வச்சுடு",
           "niruthu", "podhum", "pothum", "vachidu", "vachidunga", "vechidu", "vechidunga"],
    "kn": ["ಸಾಕು", "ನಿಲ್ಲಿಸಿ", "saaku", "saku", "nillisi"],  # needs native-speaker review
    "ml": ["മതി", "നിർത്തൂ", "mathi", "nirthu"],  # needs native-speaker review
}

# Longest first, so the most specific phrase wins: "கால் கட் பண்ணுங்க" is Tamil, even though
# the language-neutral "call cut" inside it also matches.
_STRONG = sorted(_compile(_STRONG_PHRASES), key=lambda entry: -len(entry[2]))
_CLOSING = sorted(_compile(_CLOSING_PHRASES), key=lambda entry: -len(entry[2]))
_WEAK = sorted(_compile(_WEAK_PHRASES), key=lambda entry: -len(entry[2]))


def detect_exit_intent(text: str) -> ExitMatch | None:
    """Return the matched end-call phrase, or None to carry on with the turn."""
    words = _tokens(text)
    if not words:
        return None
    for phrase, language, tokens in _STRONG:
        if _contains(words, tokens):
            return ExitMatch(phrase, "strong", language)
    for phrase, language, tokens in _CLOSING:
        if tuple(words[-len(tokens):]) == tokens:
            return ExitMatch(phrase, "closing", language)
    if len(words) <= MAX_WEAK_WORDS:
        for phrase, language, tokens in _WEAK:
            if _contains(words, tokens):
                return ExitMatch(phrase, "weak", language)
    return None
