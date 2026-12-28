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

The call starts in the language its owner chose (the employee's "Opens in", 28 Dec 2026), and a greeting
cannot move it: "Hello, good morning" says nothing of the language a caller speaks, and is said in English
by callers of every language. So greeting words (GREETING_WORDS) are not counted towards the 3 words a
switch needs, and the first turn is held to the same 3 words as every other (before, the first label was
believed whatever it was). A caller is followed into any of the six languages, not only the employee's
own: the voices speak all six. A caller who says they don't understand ("I don't understand",
"Telugu raadu", "అర్థం కాలేదు") in another language than the call's is asked which language they are
comfortable in (not_understood, LanguageTracker.lost): the agent says it in theirs when their words show
an Indian language, else in English, and their answer, a language's name, is a request. "I don't
understand Telugu" is no longer a request for Telugu (NEGATIONS).

Since 28 Dec 2026 (the owner, after a test call) the call stays in the owner's language unless the caller
ASKS for another (requested_language) or says they don't understand it (then the agent asks which they
prefer): speaking another language is no longer enough. On that test call a misheard turn, "I said an
incident name" (en-IN, 4 words), moved a Telugu call to English for two replies. FOLLOW_CALLER=on brings
back following the caller's speech by the rules above.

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

# Words that say nothing of the language a caller speaks: greetings, fillers and "who is this?", said
# in English (or as a greeting) by callers of every language. Not counted towards MIN_WORDS_TO_SWITCH.
GREETING_WORDS = frozenset((
    "hello", "helo", "hallo", "hi", "hii", "hey", "good", "morning", "afternoon", "evening", "night", "gm",
    "sir", "madam", "mam", "maam", "ma'am", "bro", "brother", "anna", "akka", "ji", "garu", "andi",
    "namaste", "namaskar", "namaskaram", "namaskaaram", "vanakkam", "namaskara", "yes", "yeah", "yep", "no",
    "ok", "okay", "okk", "haa", "haan", "ha", "hmm", "hm", "aa", "ah", "oh", "uh", "um", "who", "is", "this",
    "speaking", "there", "please", "thank", "thanks", "you", "tell", "me", "say", "what",
    "హలో", "నమస్తే", "నమస్కారం", "నమస్కారమండి", "నమస్కారం.", "हेलो", "हैलो", "नमस्ते", "नमस्कार", "जी",
    "ஹலோ", "வணக்கம்", "ಹಲೋ", "ನಮಸ್ಕಾರ", "ഹലോ", "നമസ്കാരം",
))

# A language named with a "not" is not asked for: "I don't understand Telugu", "not Hindi", "Telugu raadu",
# "हिंदी नहीं आती", "தமிழ் தெரியாது". English ones count before the name, the others after it (where those
# languages put them). NATIVE REVIEW NEEDED for the Indian-language ones.
NEGATIONS_BEFORE = frozenset(("not", "don't", "dont", "didn't", "didnt", "can't", "cant", "cannot", "never",
                              "doesn't", "doesnt", "won't"))  # not "no" ("No, Telugu please") nor "do" ("do you speak")
NEGATIONS_AFTER = frozenset((
    "not", "no", "raadu", "radu", "raadhu", "radhu", "rademo", "ledu", "kaadu", "teliyadu", "theliyadu", "teliyatledu",
    "nahi", "nahin", "nahee", "nai", "theriyadhu", "theriyathu", "teriyadhu", "theriyaadhu", "therila", "theriyala",
    "baralla", "baradu", "gottilla", "ariyilla", "ariyila", "ariyathilla",
    "రాదు", "లేదు", "తెలియదు", "కాదు", "नहीं", "नही", "ना", "தெரியாது", "தெரியல", "வராது", "ಬರಲ್ಲ", "ಬರೋದಿಲ್ಲ",
    "ಗೊತ್ತಿಲ್ಲ", "അറിയില്ല", "അറിയൂല്ല",
))

# "I don't understand" in each language: said in another language than the call's, the caller is lost in
# the call's language (LanguageTracker.lost). Lower case; matched on the turn's words joined by spaces.
# NATIVE REVIEW NEEDED for the Indian-language ones.
NOT_UNDERSTOOD = (
    "don't understand", "dont understand", "do not understand", "didn't understand", "didnt understand",
    "did not understand", "can't understand", "cant understand", "cannot understand", "not understanding",
    "not able to understand", "what are you saying", "what you are saying", "what language",
    "ardham kaledu", "ardam kaledu", "artham kaledu", "ardham kavatledu", "ardham kaavatledu", "ardham avvatledu",
    "ardham kaaledu", "emi ardham kaledu", "అర్థం కాలేదు", "అర్థం కావట్లేదు", "అర్ధం కాలేదు", "అర్థం అవ్వట్లేదు",
    "అర్ధం కావట్లేదు",
    "samajh nahi", "samajh nahin", "samaj nahi", "samjha nahi", "samjhi nahi", "samajh me nahi", "samajh mein nahi",
    "समझ नहीं", "समझ में नहीं", "समझा नहीं", "समझी नहीं",
    "puriyala", "puriyalai", "puriyavillai", "puriyale", "புரியல", "புரியலை", "புரியவில்லை",
    "artha aagilla", "artha agilla", "artha aagtilla", "artha agtilla", "ಅರ್ಥ ಆಗಿಲ್ಲ", "ಅರ್ಥ ಆಗ್ತಿಲ್ಲ", "ಅರ್ಥ ಆಗುತ್ತಿಲ್ಲ",
    "manassilayilla", "manasilayilla", "manassilakunnilla", "മനസ്സിലായില്ല", "മനസിലായില്ല", "മനസ്സിലാകുന്നില്ല",
)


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


def _names_language(word: str) -> bool:
    return any(word.startswith(n) for names in LANGUAGE_WORDS.values() for n in names)


def negated(words: list[str], i: int) -> bool:
    """Whether the language named by words[i] is said with a "not": an English negation in the 3 words
    before it (up to another language's name: "not Hindi, Telugu please" negates only Hindi), or one of
    NEGATIONS_AFTER in the 2 words after it ("Telugu raadu", "हिंदी नहीं आती")."""
    for word in reversed(words[max(0, i - REQUEST_WINDOW):i]):
        if _names_language(word):
            break
        if word in NEGATIONS_BEFORE:
            return True
    return any(word in NEGATIONS_AFTER for word in words[i + 1:i + 3])


def not_understood(text: str) -> bool:
    """Whether `text` says the caller doesn't understand (NOT_UNDERSTOOD), or names a language with a
    "not" ("I don't know Telugu", "Telugu raadu")."""
    words = [w.strip(_WORD_EDGES).lower() for w in text.replace("-", " - ").split()]
    words = [w for w in words if w]
    said = " ".join(words)
    if any(phrase in said for phrase in NOT_UNDERSTOOD):
        return True
    return any(_names_language(w) and negated(words, i) for i, w in enumerate(words))


def substantive_words(text: str) -> int:
    """How many of `text`'s words are not greetings or fillers (GREETING_WORDS)."""
    words = [w.strip(_WORD_EDGES).lower() for w in text.split()]
    return sum(1 for w in words if any(c.isalpha() for c in w) and w not in GREETING_WORDS)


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
            if negated(words, i):  # "I don't understand Telugu", "Telugu raadu": not a request for it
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


def follow_caller_on() -> bool:
    """FOLLOW_CALLER: the call follows the language the caller speaks (3+ words of it), as before 28 Dec
    2026. Off (the default), only a request, or "I don't understand", changes the call's language."""
    return (os.getenv("FOLLOW_CALLER") or "off").strip().lower() in ("on", "1", "yes", "true")


def base_language(code: str | None) -> str:
    """"hi-IN" -> "hi". Unknown or missing codes come back as ""."""
    return (code or "").split("-")[0].lower()


class LanguageTracker:
    """Per call. Holds the language the conversation has settled into."""

    def __init__(self, default: str = "en", supported: tuple[str, ...] = SUPPORTED,
                 hold: bool | None = None, follow: bool | None = None) -> None:
        self.default = default
        self.follow = follow_caller_on() if follow is None else follow  # FOLLOW_CALLER
        self.supported = tuple(supported)  # the agent's languages; any other label is ignored
        self.hold = hold_language_on() if hold is None else hold  # HOLD_LANGUAGE
        self.asked: str | None = None  # the language the caller last asked for
        self.current: str | None = None
        self.ignored: list[tuple[str, str]] = []  # (rejected label, the text it came with)
        self.requested: list[tuple[str, str]] = []  # (language asked for, the words that asked)
        self.lost = False  # this turn: the caller doesn't understand the call's language (ask which they prefer)
        self.lost_turns: list[tuple[str, str]] = []  # (the language they were asked in, the words that said so)

    @property
    def language(self) -> str:
        return self.current or self.default

    def observe(self, detected: str | None, text: str) -> str:
        """Take Sarvam's label for one turn; return the language to actually use."""
        self.lost = False
        if asked := requested_language(text, self.supported, speaks=self.hold):
            # The caller's request beats the label: "Telugu lo cheppandi" comes back en-IN.
            self.requested.append((asked, text))
            self.current = self.asked = asked
            return self.current

        base = base_language(detected)

        if not_understood(text) and self._lost_in(base, text):
            return self.language

        if base not in self.supported:
            if base:
                self.ignored.append((base, text))
            return self.language

        if not self.follow:
            # The owner's language holds: only a request (above), or "I don't understand", changes it.
            if base != self.language:
                self.ignored.append((base, text))
            else:
                self.current = base
            return self.language

        if (self.hold and base == "en" and self.language != "en"
                and (self.asked == self.language or romanised_share(text, self.language) >= MIN_SCRIPT_SHARE)):
            # Latin letters on a call the caller asked to have in Telugu, or romanised Telugu words:
            # not English (HOLD_LANGUAGE).
            self.ignored.append((base, text))
            return self.language

        native = any(code == base for code, _, _ in SCRIPTS)
        if native and base != self.language and script_share(text, base) < MIN_SCRIPT_SHARE:
            self.ignored.append((base, text))
            return self.language

        # The language the owner chose holds until the caller really speaks another: a greeting or a
        # few words ("Hello, good morning", "Who is this?") don't count (GREETING_WORDS).
        if base != self.language and substantive_words(text) < MIN_WORDS_TO_SWITCH:
            self.ignored.append((base, text))
            return self.language

        self.current = base
        return self.current

    def _lost_in(self, base: str, text: str) -> bool:
        """The caller says they don't understand. In the call's own language that is about what was said,
        so it changes nothing (False). In another, they don't follow the call's language: this turn is
        answered in theirs if their words are in an Indian language's script, else in English (or the
        start language, on an English call), and the agent asks which language they are comfortable in
        (self.lost). The answer, a language's name, is a request (requested_language)."""
        native = any(code == base for code, _, _ in SCRIPTS)
        theirs = base if base in self.supported and native and script_share(text, base) >= MIN_SCRIPT_SHARE else ""
        named = any(_names_language(w.strip(_WORD_EDGES)) for w in text.lower().split())
        if (theirs or base) == self.language and not named:
            return False  # "I didn't understand" in the call's own language: the reply says it again, more simply
        target = theirs or ("en" if self.language != "en" else self.default if self.default != "en" else "en")
        self.lost = True
        self.lost_turns.append((target, text))
        self.current = target
        return True
