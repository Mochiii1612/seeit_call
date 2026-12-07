"""The caller's city: asked for at most once, kept for this call only, never stored.

Some answers depend on where the caller is (weather, places nearby, local news), so the agent
may ask which city they are in (the rule is in PHONE_STYLE, voice_agent/employee.py). The
answer lives in this object and in the call's own memory (voice_agent/conversation.py), both
thrown away when the call ends. It is kept out of everything that outlives the call:

  * the caller's reply to the city question is logged and stored as CITY_ANSWER, whole;
  * after that, any word of that reply is blanked to CITY wherever it would be logged or
    stored (a later "is it raining in Nellore?", or the agent saying "In Nellore it's...").

The call recording still contains the audio.

Two heuristics, both leaning towards blanking too much rather than too little:
  * asks_for_city() decides from the agent's own reply that it asked. The examples the model
    copies use the English word "city" in every language, and the native words for city and
    "where are you" are matched too. A false positive blanks one harmless transcript.
  * secret_words() treats every word of the reply as part of the city except common ones, and
    matches inflected forms by prefix ("నెల్లూరు" and "నెల్లూరులో").
A city the caller volunteers without being asked ("weather in Nellore?") is ordinary
transcript, and is stored like any other.

All of this is Trana's. An employee whose job includes noting where the caller's property is
(EmployeeConfig.keeps_locality, e.g. the solar enquiry line) asks for the area as one of the
details it collects, and the answer is stored with the call on purpose: it gets
CallerLocation(private=False), which never treats a reply as the city answer and blanks nothing.
"""

from __future__ import annotations

import re
import unicodedata

CITY_ANSWER = "[the caller's city: not stored]"
CITY = "[city]"

# A question naming the city, or asking where the caller is, in any of the six languages.
_CITY_CUES = (
    "city", "town", "location", "where are you", "where do you live", "where you are", "where you're",
    "शहर", "कहाँ से", "कहां से", "कहाँ रहते", "कहां रहते", "कहाँ हैं", "कहां हैं",
    "ఊరు", "ఊర్లో", "నగరం", "సిటీ", "ఎక్కడ ఉన్నారు", "ఎక్కడ నుంచి", "ఎక్కడి నుంచి",
    "ஊர்", "ஊரு", "நகரம்", "சிட்டி", "எங்க இருக்கீங்க", "எங்கே இருக்கீங்க", "எங்க இருந்து",
    "ಊರು", "ಊರಲ್ಲಿ", "ನಗರ", "ಸಿಟಿ", "ಎಲ್ಲಿ ಇದ್ದೀರ", "ಎಲ್ಲಿದ್ದೀರ",
    "നഗരം", "സ്ഥലം", "സ്ഥലത്ത്", "സിറ്റി", "എവിടെ ആണ്", "എവിടെയാണ്", "എവിടെ ഉള്ളത്",
)
_SENTENCES = re.compile(r"(?<=[.!?।॥])\s+")
_WORD = re.compile(r"[\wऀ-ൿ'’]+")

# Words of a reply like "I'm in Nellore, near the bus stand" that are not the place itself.
# Not exhaustive: a word missing here is blanked too, which costs nothing but tidiness.
_COMMON = {
    # English
    "i", "i'm", "im", "am", "me", "my", "we", "our", "us", "you", "your", "it", "it's", "is", "are",
    "in", "at", "on", "from", "near", "the", "a", "an", "of", "and", "or", "to", "so", "just", "now",
    "right", "currently", "live", "living", "stay", "staying", "city", "town", "place", "area",
    "side", "here", "there", "yes", "yeah", "no", "not", "ok", "okay", "sure", "sir", "madam",
    "ma'am", "please", "actually", "basically", "rather", "say", "tell", "want", "don't", "dont",
    "prefer", "sorry", "thanks", "thank", "well", "um", "uh", "hmm", "this", "that", "which", "what",
    "i'd", "id", "i'll", "would", "like", "know", "can't", "cant", "won't", "share", "private",
    # Hindi
    "मैं", "में", "हूँ", "हूं", "हैं", "है", "से", "रहता", "रहती", "रहते", "शहर", "जी", "हाँ", "हां",
    "नहीं", "अभी", "यहाँ", "यहां", "मेरा", "हम",
    # Telugu
    "నేను", "లో", "ఉన్నాను", "ఉంటాను", "అండి", "ఊరు", "సిటీ", "మా", "నుంచి", "ఇక్కడ", "అవును", "లేదు",
    "ఇప్పుడు",
    # Tamil
    "நான்", "இருக்கேன்", "இருக்கிறேன்", "ல", "ங்க", "ஊர்", "சிட்டி", "ஆமா", "இல்ல", "இப்போ",
    # Kannada
    "ನಾನು", "ಇದ್ದೀನಿ", "ಊರು", "ಅಲ್ಲಿ", "ಹೌದು", "ಇಲ್ಲ", "ಈಗ",
    # Malayalam
    "ഞാൻ", "ആണ്", "ഉണ്ട്", "സ്ഥലം", "അതെ", "ഇല്ല", "ഇപ്പോൾ",
}


def _norm(word: str) -> str:
    return unicodedata.normalize("NFC", word.lower()).strip("'’")


def asks_for_city(reply: str) -> bool:
    """True if the agent's reply asks which city the caller is in (or where they are)."""
    text = unicodedata.normalize("NFC", reply.lower())
    return any(sentence.rstrip().endswith("?") and any(cue in sentence for cue in _CITY_CUES)
               for sentence in _SENTENCES.split(text))


def secret_words(answer: str) -> set[str]:
    """The words of the caller's answer that may name their city."""
    return {w for w in (_norm(m.group()) for m in _WORD.finditer(answer))
            if w and w not in _COMMON and (len(w) >= 3 or w.isdigit())}


def _same(word: str, secret: str) -> bool:
    """The same word, or one inflected from the other: "nellore's", "నెల్లూరులో"."""
    if word == secret:
        return True
    short, long = sorted((word, secret), key=len)
    return len(short) >= 4 and long.startswith(short)


class CallerLocation:
    """One call's knowledge of where the caller is. Made per call; nothing here is saved."""

    def __init__(self, private: bool = True) -> None:
        # False: the caller's area is a detail the employee collects and stores, so nothing
        # here applies: no question is tracked and nothing is blanked.
        self.private = private
        self.asked = False  # the agent has asked for the city in this call
        self.awaiting = False  # and the caller's next words are the answer
        self.answer: str | None = None  # their words, verbatim, for this call's prompts only
        self._secrets: set[str] = set()

    def note_reply(self, reply: str) -> bool:
        """Look at what the agent just said; True if it asked for the city."""
        if self.private and asks_for_city(reply):
            self.asked = self.awaiting = True
            return True
        return False

    def take_answer(self, transcript: str) -> bool:
        """The caller's words after the city question. True if this was that answer."""
        if not self.awaiting:
            return False
        self.awaiting = False
        self.answer = transcript.strip()
        self._secrets |= secret_words(transcript)
        return True

    def prompt(self) -> str:
        """The per-turn note for the model; "" until the agent has asked."""
        if not self.asked:
            return ""
        if self.answer is None:
            return "THE CALLER'S CITY: you have already asked once in this call. Do not ask again."
        return (f"THE CALLER'S CITY: you asked once already in this call, so do not ask again. "
                f"Their answer was: \"{self.answer}\". If they did not name a city, answer in "
                f"general terms.")

    def is_secret(self, word: str) -> bool:
        word = _norm(word)
        return any(_same(word, secret) for secret in self._secrets)

    def redact(self, text: str) -> str:
        """`text` with every word of the caller's city answer replaced by CITY."""
        if not self._secrets or not text:
            return text
        return _WORD.sub(lambda m: CITY if self.is_secret(m.group()) else m.group(), text)
