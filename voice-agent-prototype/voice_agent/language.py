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

The language of a turn decides the TTS voice and the goodbye clip, so a wrong label is
audible: the agent answers in a language the caller does not speak.
"""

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


def base_language(code: str | None) -> str:
    """"hi-IN" -> "hi". Unknown or missing codes come back as ""."""
    return (code or "").split("-")[0].lower()


class LanguageTracker:
    """Per call. Holds the language the conversation has settled into."""

    def __init__(self, default: str = "en", supported: tuple[str, ...] = SUPPORTED) -> None:
        self.default = default
        self.supported = tuple(supported)  # the agent's languages; any other label is ignored
        self.current: str | None = None
        self.ignored: list[tuple[str, str]] = []  # (rejected label, the text it came with)

    @property
    def language(self) -> str:
        return self.current or self.default

    def observe(self, detected: str | None, text: str) -> str:
        """Take Sarvam's label for one turn; return the language to actually use."""
        base = base_language(detected)

        if base not in self.supported:
            if base:
                self.ignored.append((base, text))
            return self.language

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
