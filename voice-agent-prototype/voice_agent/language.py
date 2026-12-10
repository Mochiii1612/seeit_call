"""Decides which language a turn is in, given Sarvam's label is sometimes wrong.

Sarvam labels a short utterance with a language the caller is not speaking. On one real
phone call, five turns in a row came back as bn-IN ("Okay." and "Hello." among them), and
earlier local testing saw mr-IN and ta-IN the same way. Replaying that exact audio eight
times produced the correct en-IN every time, so it is intermittent rather than a property
of short audio, and no parameter switches it off: a context hint changed nothing, and
pinning language_code gives up code-mixing, which is the product.

So it is handled here instead, with three rules:

  * A language outside the ones we support is ignored. The agent has no Bengali goodbye
    and no Bengali hang-up phrases, so acting on that label can only make things worse.
  * A short utterance cannot change the language of the call. "Okay." is not evidence
    that the caller switched to Bengali; it is barely evidence of anything. Longer
    utterances can switch freely, because a caller really does change language mid-call.
  * An Indian-language label needs that script in the text. Sarvam writes those
    languages' words in their own script and English words in Latin, so the text shows
    what was said. On a Vobiz call on 3 Dec, "Okay Okay आप Okay cut the call." came back
    hi-IN, one Hindi word among six English, and an English caller got the Hindi goodbye.
    At least a third of the words must be in the label's script for it to move the call.

One rule overrides those three: a caller who asks for one of the agent's languages
("Telugu lo cheppandi", "speak in Hindi", "தமிழ்ல பேசுங்க") is answered in it from that turn
on (requested_language). Before this, the request moved only the reply's script: the model
answered in Telugu, but the call stayed English, so the caller's next short Telugu answer
("రవి అండి", two words) could not move it and the reply after came back in English. After a
request the ordinary rules hold the language: it changes again only on 3+ words in another
language, or another request.

A turn in Latin letters labelled English does not move a call away from the language the caller
asked for (HOLD_LANGUAGE, on). On 10 Dec 2026 a caller asked for Telugu and then spoke Telugu,
and Sarvam wrote it in Latin letters and labelled it en-IN: "Naaku konchem inti kosam kaavali",
"Solar kaavali inti kosam", "Avunu anthe". Names, places and Telugu misheard as
English ("in the course, man.") came back the same way. Each of those had 3+ words, so the call
went back to English after every Telugu reply. Latin letters are no evidence of English on a
Telugu call, so now only another request, or 3+ words of another Indian language in its own
script, move it. The same holds without a request when the turn's words are romanised Telugu
(ROMANISED). HOLD_LANGUAGE=off brings back the rules as they were before.

The language of a turn decides the TTS voice and the goodbye clip, so a wrong label is
audible: the agent answers in a language the caller does not speak.
"""

import os
import re

# Tamil joined on 20 Sep 2026: a Tamil caller was answered by a TTS set to Telugu, and their
# "call cut" was played the Telugu goodbye, because "ta" was not on this list.
# Kannada and Malayalam joined in Dec 2026; Sarvam documents both for STT and Bulbul.
SUPPORTED = ("en", "hi", "te", "ta", "kn", "ml")
MIN_WORDS_TO_SWITCH = 3
MIN_SCRIPT_SHARE = 1 / 3  # of a turn's words, in the labelled language's own script


SCRIPTS = (("hi", "\u0900", "\u097f"), ("te", "\u0c00", "\u0c7f"), ("ta", "\u0b80", "\u0bff"),
           ("kn", "\u0c80", "\u0cff"), ("ml", "\u0d00", "\u0d7f"))


def script_of(text: str) -> str:
    """Which language's script `text` is written in: "hi", "te", "ta", "kn", "ml", or "en"
    for Latin.

    Used to catch the agent answering in the wrong language: on real calls 20% of Telugu
    turns came back in English, and a probe had English questions answered in Hindi.
    """
    for code, low, high in SCRIPTS:
        if any(low <= c <= high for c in text):
            return code
    return "en"


def script_share(text: str, language: str) -> float:
    """The share of `text`'s words written in `language`'s script (0 for no words)."""
    words = [w for w in text.split() if any(c.isalpha() for c in w)]
    return sum(script_of(w) == language for w in words) / len(words) if words else 0.0


def voice_language(first_text: str, planned: str, supported: tuple[str, ...] = SUPPORTED) -> str:
    """Which language the TTS should speak, given the first words of the reply.

    The pipeline picks the answer language from what the caller said, but the model
    sometimes answers in another one -- usually because the caller asked it to ("Tamil-லో
    மாட்லாடு", "speak in Telugu"). Then the reply is Tamil text spoken by a Telugu voice,
    which mispronounces it. The reply's own script wins, but only when it is decisive:
    Indic script is, Latin is not, because a Telugu reply often starts with an English word.
    """
    found = script_of(first_text)
    return found if found != "en" and found in supported and found != planned else planned


# What a caller calls each language, in Latin letters and in the languages' own scripts.
# A word names the language if it starts with one of these ("Telugu-lo", "తెలుగులో", "हिंदी").
LANGUAGE_WORDS = {
    "en": ("english", "inglish", "ఇంగ్లీష్", "ఇంగ్లిష్", "अंग्रेज़ी", "अंग्रेजी", "इंग्लिश", "ஆங்கில", "இங்கிலீஷ்",
           "ಇಂಗ್ಲೀಷ್", "ಇಂಗ್ಲಿಷ್", "ഇംഗ്ലീഷ്"),
    "hi": ("hindi", "హిందీ", "हिंदी", "हिन्दी", "ஹிந்தி", "இந்தி", "ಹಿಂದಿ", "ഹിന്ദി"),
    "te": ("telugu", "తెలుగు", "तेलुगु", "தெலுங்கு", "ತೆಲುಗು", "തെലുങ്ക്"),
    "ta": ("tamil", "தமிழ்", "தமிழ", "తమిళ", "तमिल", "ತಮಿಳು", "തമിഴ്"),
    "kn": ("kannada", "ಕನ್ನಡ", "కన్నడ", "कन्नड़", "कन्नड", "கன்னட", "കന്നഡ"),
    "ml": ("malayalam", "മലയാള", "మలయాళ", "मलयालम", "மலையாள", "ಮಲಯಾಳ"),
}
# Words that make naming a language a request to speak it: "speak", "in", "lo" (Telugu "in"),
# "mein", "la" (Tamil), and the verbs for speak/say/tell in each language. A request ends in
# these or carries one within a few words of the language's name, so "I'm from Tamil Nadu"
# or "my Telugu teacher" is not one.
REQUEST_WORDS = {
    "speak", "talk", "reply", "answer", "respond", "continue", "switch", "in",
    "lo", "cheppandi", "cheppu", "chepandi", "matladandi", "maatladandi", "matladu",
    "maatladu", "matladagalara", "matladatara", "mein", "bolo", "boliye", "bolie", "bolna", "baat",
    "karo", "kariye", "kijiye", "samjhao", "la", "pesunga", "pesungal", "pesu", "sollunga", "sollu",
    "mathadi", "matadi", "alli", "parayu", "parayoo",
    "లో", "చెప్పండి", "చెప్పు", "చెప్పగలరా", "మాట్లాడండి", "మాట్లాడు", "మాట్లాడగలరా", "మాట్లాడతారా",
    "में", "बोलो", "बोलिए", "बोलिये", "बात", "करो", "करिए", "कीजिए", "बताइए", "बताओ", "समझाइए",
    "பேசுங்க", "பேசுங்கள்", "பேசு", "பேசுவீங்களா", "சொல்லுங்க", "சொல்லு",
    "ಮಾತಾಡಿ", "ಮಾತನಾಡಿ", "ಹೇಳಿ", "ಮಾತಾಡ್ತೀರಾ", "പറയൂ", "സംസാരിക്കൂ", "സംസാരിക്കാമോ",
}
# "in" glued to the language's name: "Telugulo", "తెలుగులో", "తమిళంలో", "தமிழ்ல", "தமிழில்",
# "ஆங்கிலத்தில்", "ಕನ್ನಡದಲ್ಲಿ", "മലയാളത്തിൽ". What is glued on is at most MAX_SUFFIX characters.
_REQUEST_SUFFIX = ("lo", "లో", "la", "ல", "ல்", "il", "mein", "में", "alli", "ಲ್ಲಿ", "ൽ")
MAX_SUFFIX = 6
# "Tamil Nadu", "Telugu Desam", "Hindi medium": a name followed by these is not a request.
_NOT_A_LANGUAGE = {"nadu", "desam", "medium", "movie", "movies", "film", "films", "song", "songs",
                   "teacher", "people", "நாடு", "దేశం"}
# "Can you speak?" / "speak" in each language, in Latin letters: a turn with one of these and no
# language name it could make out asks for the verb's own language. On 9 Dec 2026 "Telugulo
# matladagalara?" ("can you speak Telugu?") came back en-IN as "Delhulo matladagalara?", the
# name lost, and the agent answered in English twice. NATIVE REVIEW NEEDED.
SPEAK_VERBS = {
    "te": ("matladagalara", "maatladagalara", "matladagalaru", "matladatara", "maatladataara", "matladandi",
           "maatladandi", "matladu", "maatladu", "matladava"),
    "hi": ("boliye", "bolie", "boliyega", "bol sakte", "baat kariye", "baat karo", "baat kijiye"),
    "ta": ("pesunga", "pesungal", "pesuveengala", "pesuvingala", "pesureengala"),
    "kn": ("mathadi", "matadi", "maathadi", "mathadtira", "matadtira"),
    "ml": ("samsarikkamo", "samsarikku", "samsarikkoo"),
}
# More request words (HOLD_LANGUAGE): saying which language one speaks or knows is asking for it.
# On 10 Dec 2026 23:45 "I am speaking Tamil." was answered in English ("No problem, I can speak
# Tamil."); only the caller's next turn, "Speaking Tamil.", two words, switched the call.
# NATIVE REVIEW NEEDED for the Indian-language ones.
SPEAKS_WORDS = {
    "speaking", "talking", "speaks", "know", "knows", "understand", "prefer", "want", "only", "comfortable",
    "vachu", "vastundi", "telusu", "aati", "aata", "samajh", "theriyum", "teriyum", "pesuren", "pesuven",
    "వచ్చు", "వస్తుంది", "తెలుసు", "మాట్లాడుతున్నాను", "మాట్లాడతాను",
    "आती", "आता", "समझ", "समझता", "समझती",
    "தெரியும்", "பேசுறேன்", "பேசுவேன்", "பேசுகிறேன்",
}
REQUEST_WINDOW = 3  # words before or after the name in which a request word must be
MAX_REQUEST_WORDS = 12  # a longer turn is about something else, even if it names a language
_WORD_EDGES = ".,!?;:'\"“”‘’()।॥…-"


def requested_language(text: str, supported: tuple[str, ...] = SUPPORTED, speaks: bool = True) -> str | None:
    """The language `text` asks the agent to speak, if it is an explicit request for one of
    `supported`; else None. "Telugu lo cheppandi" -> "te", "Can you speak in Hindi?" -> "hi",
    "தமிழ்ல பேசுங்க" -> "ta"; "I'm from Tamil Nadu" -> None. With no language name it can make out,
    a "speak" verb of one language asks for that language (SPEAK_VERBS): "Delhulo matladagalara?"
    -> "te".

    Two different languages named in one turn ("not Hindi, Telugu lo cheppandi") are
    ambiguous, so nothing is switched; the model still hears the words and can answer in
    either.

    `speaks` (HOLD_LANGUAGE): "I am speaking Tamil", "I only know Telugu" ask too (SPEAKS_WORDS).
    """
    request_words = REQUEST_WORDS | SPEAKS_WORDS if speaks else REQUEST_WORDS
    words = [w.strip(_WORD_EDGES).lower() for w in text.replace("-", " - ").split()]
    words = [w for w in words if w]
    if not words or len(words) > MAX_REQUEST_WORDS:
        return None
    asked: set[str] = set()
    for i, word in enumerate(words):
        for code, names in LANGUAGE_WORDS.items():
            name = next((n for n in names if word.startswith(n)), None)
            if name is None:
                continue
            if i + 1 < len(words) and words[i + 1] in _NOT_A_LANGUAGE:
                continue
            suffix = word[len(name):].replace("\u200c", "").replace("\u200d", "")  # "ఇంగ్లీష్‌లో"
            glued = 0 < len(suffix) <= MAX_SUFFIX and suffix.endswith(_REQUEST_SUFFIX)
            nearby = words[max(0, i - REQUEST_WINDOW):i] + words[i + 1:i + 1 + REQUEST_WINDOW]
            # A turn that is only the name, or the name and one word ("Telugu.", "English
            # please", "हिंदी?"), is a request too: it answers "which language?", or it is the
            # caller's whole request.
            if glued or any(w in request_words for w in nearby) or len(words) <= 2:
                asked.add(code)
    if not asked:
        asked = {code for code, verbs in SPEAK_VERBS.items()
                 if any(said == verb.split() for verb in verbs
                        for said in (words[i:i + len(verb.split())] for i in range(len(words))))}
    asked &= set(supported)
    return asked.pop() if len(asked) == 1 else None


# Everyday Telugu words as Sarvam writes them in Latin letters when it hears Telugu as English
# (10 Dec 2026: "Naaku konchem inti kosam kaavali", "Avunu anthe"). None is an English word, so a
# turn made of these is Telugu whatever its label says. NATIVE REVIEW NEEDED.
ROMANISED = {
    "te": frozenset((
        "naaku", "naku", "maaku", "maku", "meeku", "miku", "nenu", "memu", "meeru", "miru", "mee", "maa",
        "kaavali", "kavali", "kaavaali", "kosam", "inti", "intiki", "illu", "avunu", "avnu", "aunu",
        "anthe", "ante", "ledu", "kaadu", "kadu", "vaddu", "undi", "unnayi", "unnaru", "andi", "garu",
        "cheppandi", "cheppu", "chepandi", "enti", "emiti", "enduku", "ela", "ekkada", "eppudu", "entha",
        "konchem", "chala", "baagundi", "bagundi", "sare", "sari", "theliyadu", "teliyadu", "telusu",
        "matladandi", "maatladandi", "matladu", "matladanu", "matladagalam", "matladagalara", "pettali",
        "pettandi", "ivvandi", "cheyyandi", "chestaru", "vastaru", "raandi", "randi", "vachi", "ippudu",
        "repu", "ninna", "saayantram", "sayantram", "podduna", "madhyahnam", "lo", "tho", "ki", "ni",
    )),
}


def romanised_share(text: str, language: str) -> float:
    """The share of `text`'s words that are `language`'s everyday words in Latin letters (ROMANISED);
    0 for a language with no list, or no words."""
    known = ROMANISED.get(language)
    words = [w.strip(_WORD_EDGES).lower() for w in text.split()]
    words = [w for w in words if any(c.isalpha() for c in w)]
    return sum(w in known for w in words) / len(words) if known and words else 0.0


def hold_language_on() -> bool:
    """HOLD_LANGUAGE: a Latin-letter turn labelled English does not move the call away from the
    language the caller asked for, or from a language whose romanised words it is made of. On
    unless HOLD_LANGUAGE=off; off, the language is decided as before 10 Dec 2026."""
    return (os.getenv("HOLD_LANGUAGE") or "on").strip().lower() not in ("off", "0", "no", "false")


def base_language(code: str | None) -> str:
    """"hi-IN" -> "hi". Unknown or missing codes come back as ""."""
    return (code or "").split("-")[0].lower()


class LanguageTracker:
    """Per call. Holds the language the conversation has settled into."""

    def __init__(self, default: str = "en", supported: tuple[str, ...] = SUPPORTED,
                 hold: bool | None = None) -> None:
        self.default = default
        self.supported = tuple(supported)  # the agent's languages; any other label is ignored
        self.hold = hold_language_on() if hold is None else hold  # HOLD_LANGUAGE
        self.asked: str | None = None  # the language the caller last asked for
        self.current: str | None = None
        self.ignored: list[tuple[str, str]] = []  # (rejected label, the text it came with)
        self.requested: list[tuple[str, str]] = []  # (language asked for, the words that asked)

    @property
    def language(self) -> str:
        return self.current or self.default

    def observe(self, detected: str | None, text: str) -> str:
        """Take Sarvam's label for one turn; return the language to actually use."""
        if asked := requested_language(text, self.supported, speaks=self.hold):
            # The caller's request beats the label: "Telugu lo cheppandi" comes back en-IN.
            self.requested.append((asked, text))
            self.current = self.asked = asked
            return self.current

        base = base_language(detected)

        if base not in self.supported:
            if base:
                self.ignored.append((base, text))
            return self.language

        if (self.hold and base == "en" and self.current not in (None, "en")
                and (self.asked == self.current or romanised_share(text, self.current) >= MIN_SCRIPT_SHARE)):
            # Latin letters on a call the caller asked to have in Telugu, or romanised Telugu words:
            # not English (HOLD_LANGUAGE).
            self.ignored.append((base, text))
            return self.current

        native = any(code == base for code, _, _ in SCRIPTS)
        if native and base != self.language and script_share(text, base) < MIN_SCRIPT_SHARE:
            self.ignored.append((base, text))
            return self.language

        if self.current is None:  # nothing to contradict yet, so believe it
            self.current = base
            return self.current

        if base != self.current and len(text.split()) < MIN_WORDS_TO_SWITCH:
            self.ignored.append((base, text))
            return self.current

        self.current = base
        return self.current
