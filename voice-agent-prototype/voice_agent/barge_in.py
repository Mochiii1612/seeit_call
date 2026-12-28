"""Barge-in: the caller talking while the agent speaks. What counts, and what it means.

The call logic (exotel_app.py) asks two things of this module:

  * TalkOver, fed the line's audio 20 ms at a time while the agent's audio plays: is that the
    caller, or the echo of our own voice, and how long has the sound gone on?
  * verdict(), given what Sarvam transcribed over a reply: carry on (an acknowledgement, or a
    short sound that is no stop word) or stop (a stop word, or real speech).

The rules (decided on 5 Dec 2026):

  * A sound shorter than PAUSE_AFTER_MS does not pause the agent. If its transcript holds a
    stop word ("wait", "ruko"), the agent stops then. "Hmm" and "okay" leave it talking.
  * A longer sound pauses the agent at once. What Sarvam then transcribes decides: an
    acknowledgement only (or our own words, or nothing) and the reply carries on from where
    it paused; anything else stops it, and the caller's words are answered.
  * LONG_SPEECH_MS or more of speech (by Sarvam's VAD) is never "a short sound", however few
    words Sarvam returned for it (added 9 Dec 2026): unless it is only an acknowledgement, it
    stops the reply and is answered.
  * Every acknowledgement and stop word, of every language and with the polite forms
    ("avunandi", "seringa", "sari ri"), is on the shared core lists (CORE_ACKNOWLEDGEMENTS,
    CORE_STOP_WORDS), which count on every call. Callers mix languages, and Sarvam's language
    label is often wrong for one word: on 8 Dec 2026 a "Han." labelled English stopped a
    reply, because "han" was only on the Hindi list. The per-language lists stay, for a word
    native review takes out of the core: it then counts on its own language's calls only.

Measured on the one real Vobiz call of 5 Dec (recordings/vobiz/20261205-050414_*, user's
handset): while the agent played and the caller was silent, the line stayed at its noise
floor (median 8, peak 30), so no echo of our voice came back. The caller's two talk-overs were
sounds of 1,020 ms and 400 ms (gaps up to 160 ms bridged); a 100 ms blip was not speech.
Sarvam's own VAD reported speech ~1.1 s (median) after it began, and the first words ~1.6 s
after, too late to be the trigger: hence a local detector, with Sarvam to confirm.

Echo is not solved here, only guarded against: the threshold rises with the line's level
while our audio plays (ECHO_MULTIPLIER), Sarvam's words count only after the detector heard a
sound, and words that are mostly our own reply count as echo, unless the detector heard a loud
voice (LOUD_VOICE): callers repeat the agent's words too. Echo is then ignored
completely (exotel_app.LoopbackCall.echo): no turn, and the call's language is unchanged.
A speakerphone or a leaky line (Exotel's first call leaked) has not been measured: barge-in
is off for Exotel (BARGE_IN).
"""

from __future__ import annotations

import os
import statistics
import unicodedata
from collections import deque
from dataclasses import dataclass

import numpy as np

FRAME_MS = 20
MIN_LEVEL = 250.0  # RMS; the same floor as the listening detector (exotel_app.MIN_SPEECH_RMS)
ECHO_MULTIPLIER = 4.0  # the caller must be this much louder than the line is while we play
ECHO_FRAMES = 3000 // FRAME_MS  # the line's level over the last 3 s of our audio playing
ECHO_MIN_FRAMES = 25  # before 0.5 s of it (the greeting, which cannot be interrupted), only MIN_LEVEL applies
BRIDGE_MS = 160  # a quiet gap this short is inside one sound (between syllables)
PAUSE_AFTER_MS = 400  # shorter sounds do not pause the agent
MIN_VOICED_SHARE = 0.5  # of a sound's length, so a few clicks bridged together are not speech
CONFIRM_VOICED_MS = 600  # this much voiced in one sound: the caller is talking, not a cough
HEARD_MIN_MS = 100  # voiced over a playback before Sarvam's words there count as the caller's
ECHO_WORD_SHARE = 0.6  # of a transcript's words (2 or more) found in our own reply: echo
MANY_WORDS = 3  # a transcript this long is the caller talking, however short the sound seemed
# This much of the caller's speech (Sarvam's VAD span for the utterance) is never "a short sound",
# whatever Sarvam's words for it: on 9 Dec a caller spoke full sentences for 4.4 s over a reply
# still being made, Sarvam's final was only "Hello.", and the reply carried on over them.
LONG_SPEECH_MS = 1000
# A sound long enough to pause the agent, peaking at this many times the threshold, is the caller
# and not our echo, even when Sarvam's words for it are the agent's own: on 5 Dec a caller's
# "check చేస్తాను." (peak 7,416, threshold 250) was dropped as echo of a reply that said it.
LOUD_VOICE = 2.0

# NOISY_LINE (on unless NOISY_LINE=off; ./deploy.sh noisy-line on|off). On 10 Dec 14:18 a test
# call had steady background sound under the caller from 5 s to 18 s (the quietest frames of
# each second 300-1,000, against ~65 before it): the threshold stayed at MIN_LEVEL, because the
# line's level is only measured while our audio plays, so the background paused every reply
# before a word of it went out. And the caller's "Hello." (1.1 s, LONG_SPEECH_MS) over a reply
# they had heard none of threw it away, so they heard nothing at all. With NOISY_LINE:
#   * the line's own level is learned whenever our audio is not playing (NOISE_FRAMES), and a
#     sound counts as the caller only above NOISE_MULTIPLIER times its quiet frames
#     (NOISE_PERCENTILE), as well as above MIN_LEVEL and the echo threshold;
#   * a short "hello? / can you hear me?" (PRESENCE_CHECKS, under PRESENCE_MAX_MS) over a reply
#     the caller has heard none of lets that reply play: it is the answer to it.
NOISE_FRAMES = 3000 // FRAME_MS  # the line's level over the last 3 s it carried no audio of ours
NOISE_MIN_FRAMES = 50  # 1 s of it before it counts
NOISE_PERCENTILE = 10  # the quiet frames: between words, the background is all there is
NOISE_MULTIPLIER = 3.0  # as the listening detector's (exotel_app.NOISE_MULTIPLIER)
PRESENCE_MAX_MS = 2500  # 9 Dec's 4.4 s that came back as "Hello." still stops the reply


def noisy_line_on() -> bool:
    """NOISY_LINE: learn the line's background, and let a "hello?" before the reply is heard
    leave it alone. On unless NOISY_LINE=off; off, barge-in is as before 10 Dec 2026 15:00."""
    return (os.getenv("NOISY_LINE") or "on").strip().lower() not in ("off", "0", "no", "false")

# Every list below needs a native speaker's review, the English ones included: they were
# written from the product decision, not from real calls. Sarvam writes Indian-language words
# in their own script and English words in Latin (saaras:v4, codemix), so each word is listed
# both ways, with the spellings seen for it.
ACKNOWLEDGEMENTS: dict[str, tuple[str, ...]] = {  # NATIVE REVIEW NEEDED
    "en": ("okay", "ok", "hmm", "hm", "hmmm", "mm", "mhm", "yes"),
    "hi": ("haan", "han", "हाँ", "हां", "accha", "achha", "acha", "अच्छा", "ji", "जी",
           "theek hai", "thik hai", "ठीक है", "ठीक हैं"),
    "te": ("avunu", "అవును", "sare", "సరే", "avunandi", "avunu andi", "అవునండి", "అవును అండి",
           "sare andi", "సరే అండి", "సరేనండి", "haa andi", "హా అండి", "ok andi", "okay andi",
           "ok అండి", "okay అండి", "ఓకే అండి", "aa", "ఆ"),
    "ta": ("aamaa", "aama", "ஆமா", "ஆமாம்", "seri", "சரி", "aamaanga", "aamanga", "ஆமாங்க",
           "seringa", "சரிங்க"),
    "kn": ("haudu", "houdu", "ಹೌದು", "sari", "ಸರಿ", "sari ri", "ಸರಿ ರೀ", "aa", "ಆ"),
    "ml": ("athe", "അതെ", "sheri", "ശരി"),
}
STOP_WORDS: dict[str, tuple[str, ...]] = {  # NATIVE REVIEW NEEDED
    "en": ("wait", "stop", "no", "one minute"),
    "hi": ("ruko", "रुको", "nahi", "nahin", "नहीं", "नही", "ek minute", "एक minute", "एक मिनट"),
    "te": ("aagu", "ఆగు", "vaddu", "వద్దు"),
    "ta": ("nillu", "நில்லு", "venaam", "வேணாம்"),
    "kn": ("nillu", "ನಿಲ್ಲು", "beda", "ಬೇಡ"),
    "ml": ("nikku", "നിക്ക്", "venda", "വേണ്ട"),
}
# The shared core: every word above, and a few more, counts on every call, whatever its
# language. Callers mix languages, and Sarvam's label for a one-word transcript is often wrong:
# on 8 Dec 2026 a "Han." labelled English stopped a reply. Each word is here in Latin letters
# (Sarvam writes it so on a call it labels English) and in its own script. A word a native
# reviewer finds risky on other languages' calls comes out of the core and stays on its own
# language's list above, which then counts on that language's calls only (and before the
# call's language is known). Hindi "आ" ("come") is deliberately not here: "aa" is a southern
# "yes".
CORE_ACKNOWLEDGEMENTS: tuple[str, ...] = (  # NATIVE REVIEW NEEDED
    # English
    "okay", "ok", "hmm", "hm", "hmmm", "mm", "mhm", "yes",
    # Hindi
    "haan", "ha", "han", "haa", "हाँ", "हां", "हा", "accha", "achha", "acha", "अच्छा", "ji", "जी",
    "theek hai", "thik hai", "ठीक है", "ठीक हैं",
    # Telugu, with the polite forms
    "avunu", "అవును", "sare", "సరే", "సరి", "avunandi", "avunu andi", "అవునండి", "అవును అండి",
    "sare andi", "సరే అండి", "సరేనండి", "haa andi", "హా", "హా అండి", "ok andi", "okay andi",
    "ok అండి", "okay అండి", "ఓకే", "ఓకే అండి", "aa", "ఆ",
    # Tamil, with the polite forms
    "aamaa", "aama", "ஆமா", "ஆமாம்", "seri", "சரி", "aamaanga", "aamanga", "ஆமாங்க",
    "seringa", "சரிங்க", "ஆ",
    # Kannada, with the polite forms
    "haudu", "houdu", "ಹೌದು", "sari", "ಸರಿ", "sari ri", "ಸರಿ ರೀ", "ಆ",
    # Malayalam
    "athe", "അതെ", "sheri", "ശരി", "ആ",
)
CORE_STOP_WORDS: tuple[str, ...] = (  # NATIVE REVIEW NEEDED
    # English
    "wait", "stop", "no", "one minute",
    # Hindi
    "ruko", "रुको", "nahi", "nahin", "नहीं", "नही", "ek minute", "एक minute", "एक मिनट",
    # Telugu
    "aagu", "ఆగు", "vaddu", "వద్దు",
    # Tamil
    "nillu", "நில்லு", "venaam", "வேணாம்",
    # Kannada
    "ನಿಲ್ಲು", "beda", "ಬೇಡ",
    # Malayalam
    "nikku", "നിക്ക്", "venda", "വേണ്ട",
)


# ---------------------------------------------------------------- the line's audio


def level(pcm: bytes) -> float:
    x = np.frombuffer(pcm, dtype="<i2").astype(np.float64)
    return float(np.sqrt(np.mean(x * x))) if x.size else 0.0


@dataclass
class Sound:
    """One stretch of the caller's voice: loud frames, with gaps up to BRIDGE_MS inside."""
    first: int  # frame numbers
    last: int
    voiced: int = 1  # loud frames
    peak: float = 0.0
    paused: bool = False  # PAUSE_AFTER_MS reached and reported
    talking: bool = False  # CONFIRM_VOICED_MS reached and reported

    @property
    def length_ms(self) -> int:
        return (self.last - self.first + 1) * FRAME_MS

    @property
    def voiced_ms(self) -> int:
        return self.voiced * FRAME_MS


class TalkOver:
    """The caller's voice on the line while the agent's audio plays, 20 ms at a time.

    One per call. reset() at the start of each playback; the echo level is the call's, kept
    across playbacks, because it belongs to the line and the handset.
    """

    def __init__(self, sample_rate: int, *, noise_floor: bool = False) -> None:
        self.frame_bytes = sample_rate * 2 * FRAME_MS // 1000
        self._levels: deque[float] = deque(maxlen=ECHO_FRAMES)
        self.noise_floor = noise_floor  # NOISY_LINE: learn the line's background
        self._line: deque[float] = deque(maxlen=NOISE_FRAMES)  # levels while none of our audio played
        self._noise = 0.0  # NOISE_MULTIPLIER times their quiet frames, every 10 frames
        self._line_frames = 0
        self._listen_carry = bytearray()
        self._carry = bytearray()
        self.frame = 0  # frames seen this call
        self.reset()

    def reset(self) -> None:
        """A new playback: no sound yet, nothing heard."""
        self.sound: Sound | None = None
        self.heard_ms = 0  # voiced, over this playback
        self.longest_ms = 0  # the longest sound over this playback
        self.peak = 0.0  # loudest frame over this playback
        self.loud = False  # a voice that cannot be our echo, over this playback (LOUD_VOICE)
        self._last_loud: int | None = None

    @property
    def threshold(self) -> float:
        echo = MIN_LEVEL if len(self._levels) < ECHO_MIN_FRAMES else ECHO_MULTIPLIER * statistics.median(self._levels)
        return max(MIN_LEVEL, echo, self._noise)

    @property
    def background(self) -> float:
        """The line's background level (its quiet frames while none of our audio played), or 0
        until there is NOISE_MIN_FRAMES of it or with NOISY_LINE off."""
        return self._noise / NOISE_MULTIPLIER

    def _line_level(self, value: float) -> None:
        """One frame of the line with none of our audio on it (NOISY_LINE)."""
        self._line.append(value)
        self._line_frames += 1
        if len(self._line) >= NOISE_MIN_FRAMES and self._line_frames % 10 == 0:
            self._noise = NOISE_MULTIPLIER * float(np.percentile(self._line, NOISE_PERCENTILE))

    def listen(self, pcm: bytes) -> None:
        """The line's audio while the agent is listening, not playing: only its level is kept,
        for the background (NOISY_LINE). Nothing pauses."""
        if not self.noise_floor:
            return
        self._listen_carry.extend(pcm)
        while len(self._listen_carry) >= self.frame_bytes:
            frame = bytes(self._listen_carry[:self.frame_bytes])
            del self._listen_carry[:self.frame_bytes]
            self._line_level(level(frame))

    @property
    def quiet_ms(self) -> int:
        """Since the caller's voice was last on the line, this playback (a lot if never)."""
        return 10**9 if self._last_loud is None else (self.frame - self._last_loud) * FRAME_MS

    def feed(self, pcm: bytes, *, our_audio_playing: bool) -> list[str]:
        """Take the line's audio. Returns what just happened, in order: "pause" when a sound
        reaches PAUSE_AFTER_MS, "talking" when it reaches CONFIRM_VOICED_MS voiced.

        `our_audio_playing`: the provider is playing our audio now. Only then is the line's
        level a measure of our echo; while the agent is silent (still thinking, or paused) it
        would pull the threshold down to the line's noise.
        """
        self._carry.extend(pcm)
        events = []
        while len(self._carry) >= self.frame_bytes:
            frame = bytes(self._carry[:self.frame_bytes])
            del self._carry[:self.frame_bytes]
            self.frame += 1
            value = level(frame)
            loud = value > self.threshold
            if our_audio_playing:
                self._levels.append(value)
            elif self.noise_floor:
                self._line_level(value)
            if not loud:
                continue
            self.heard_ms += FRAME_MS
            self.peak = max(self.peak, value)
            if self.sound is None or (self.frame - self.sound.last - 1) * FRAME_MS > BRIDGE_MS:
                self.sound = Sound(self.frame, self.frame, peak=value)
            else:
                s = self.sound
                s.last, s.voiced, s.peak = self.frame, s.voiced + 1, max(s.peak, value)
            self._last_loud = self.frame
            s = self.sound
            self.longest_ms = max(self.longest_ms, s.length_ms)
            if (not s.paused and s.length_ms >= PAUSE_AFTER_MS
                    and s.voiced_ms >= MIN_VOICED_SHARE * s.length_ms):
                s.paused = True
                events.append("pause")
            if s.paused and s.peak >= LOUD_VOICE * self.threshold:
                self.loud = True
            if not s.talking and s.voiced_ms >= CONFIRM_VOICED_MS:
                s.talking = True
                events.append("talking")
        return events


# ---------------------------------------------------------------- what was said


def words(text: str) -> list[str]:
    """Lower-case words, punctuation dropped. Indian scripts keep their vowel signs (marks)."""
    kept = "".join(c if unicodedata.category(c)[0] in "LMN" else " " for c in text.lower())
    return kept.split()


def lists_for(language: str | None) -> tuple[str, ...]:
    """Which languages' lists apply: English always, plus the call's language; all of them
    until the call's language is known. The core words (today every word) apply on top, always."""
    if not language:
        return tuple(ACKNOWLEDGEMENTS)
    return ("en", language) if language != "en" else ("en",)


def _phrases(table: dict[str, tuple[str, ...]], languages: tuple[str, ...],
             core: tuple[str, ...] = ()) -> list[list[str]]:
    found = {tuple(words(p)) for code in languages for p in table.get(code, ())}
    found |= {tuple(words(p)) for p in core}
    return sorted((list(p) for p in found if p), key=len, reverse=True)  # longest first


def stop_word(text: str, languages: tuple[str, ...]) -> str | None:
    """The first stop word or phrase in `text`, if any: a core one, or one of `languages`."""
    said = words(text)
    for phrase in _phrases(STOP_WORDS, languages, CORE_STOP_WORDS):
        n = len(phrase)
        if any(said[i:i + n] == phrase for i in range(len(said) - n + 1)):
            return " ".join(phrase)
    return None


def only_acknowledgement(text: str, languages: tuple[str, ...]) -> bool:
    """`text` is nothing but acknowledgements ("Okay.", "हाँ जी", "okay okay"), and not empty:
    core ones, or ones of `languages`."""
    said, phrases, i = words(text), _phrases(ACKNOWLEDGEMENTS, languages, CORE_ACKNOWLEDGEMENTS), 0
    while i < len(said):
        match = next((p for p in phrases if said[i:i + len(p)] == p), None)
        if match is None:
            return False
        i += len(match)
    return bool(said)


# The words a caller starts a sentence with and then stops to think: a turn of only these is
# not finished. On 10 Dec 2026, asked when the team should call, a caller said "I mean," and
# paused; the agent took that as the answer and asked the same question again. NATIVE REVIEW
# NEEDED for the Indian-language ones.
UNFINISHED: tuple[str, ...] = (
    "i", "i mean", "i think", "i want", "i am", "i'm", "my", "we", "we are", "so", "and", "but", "or",
    "the", "a", "an", "it", "it's", "it is", "uh", "um", "umm", "er", "erm", "like", "actually",
    "basically", "well", "because", "you know", "what i mean is", "the thing is", "and then",
    "అంటే", "అది", "మరి", "ఇంకా", "ఏంటంటే", "ante", "adi", "mari", "inka", "entante",
    "मतलब", "वो", "तो", "और", "matlab", "woh", "wo", "toh", "aur",
    "அது", "அப்புறம்", "வந்து", "adhu", "vandhu",
)
UNFINISHED_MAX_WORDS = 4


def unfinished(text: str) -> bool:
    """`text` is only the start of a sentence ("I mean,", "I", "అంటే"): its words are all
    UNFINISHED ones, at most UNFINISHED_MAX_WORDS of them."""
    said = words(text)
    if not said or len(said) > UNFINISHED_MAX_WORDS:
        return False
    phrases = sorted({tuple(words(p)) for p in UNFINISHED}, key=len, reverse=True)
    i = 0
    while i < len(said):
        match = next((p for p in phrases if tuple(said[i:i + len(p)]) == p), None)
        if match is None:
            return False
        i += len(match)
    return True


# A caller who hears nothing checks the line. Any number of these, with acknowledgements, and
# nothing else, is "are you there?" (NOISY_LINE). NATIVE REVIEW NEEDED for the Indian-language ones.
PRESENCE_CHECKS: tuple[str, ...] = (
    "hello", "helo", "hallo", "hi", "can you hear me", "are you there", "you there", "is anyone there",
    "anyone there", "can you hear", "do you hear me",
    "हेलो", "हैलो", "हलो", "suniye", "सुनिए", "awaaz aa rahi hai", "आवाज़ आ रही है", "आवाज आ रही है",
    "హలో", "హల్లో", "vinipistunda", "వినిపిస్తుందా", "వినిపిస్తోందా", "unnara", "ఉన్నారా",
    "ஹலோ", "kekkudha", "கேக்குதா", "கேட்குதா",
    "ಹಲೋ", "kelistha", "ಕೇಳಿಸ್ತಿದೆಯಾ", "ಕೇಳಿಸುತ್ತಾ",
    "ഹലോ", "കേൾക്കാമോ", "കേൾക്കുന്നുണ്ടോ",
)


def only_presence_check(text: str) -> bool:
    """`text` is only checking the line is alive ("Hello.", "Hello? Can you hear me?", "హలో"),
    perhaps with acknowledgements, and not empty."""
    said, checks = words(text), {tuple(words(p)) for p in PRESENCE_CHECKS}
    phrases = sorted(checks | {tuple(words(p)) for p in CORE_ACKNOWLEDGEMENTS}, key=len, reverse=True)
    i, found = 0, False
    while i < len(said):
        match = next((p for p in phrases if tuple(said[i:i + len(p)]) == p), None)
        if match is None:
            return False
        found, i = found or match in checks, i + len(match)
    return found


# "Go on" words: over a reply they ask the agent to keep talking, so they never stop it. On 28 Dec
# 2026 a caller's "ఆ చెప్పండి.", "చెప్పండి Sir." and "చెప్పండి." (each "go on, tell me") stopped
# the first four replies one after another, and the caller heard nothing for 28 s. Only over a
# reply: said while the agent is quiet, "చెప్పండి" is a turn of its own and gets an answer, so these
# are not acknowledgements (only_acknowledgement). NATIVE REVIEW NEEDED.
GO_AHEADS: tuple[str, ...] = (
    "go ahead", "go on", "tell me", "please tell", "continue", "sir", "madam", "mam", "ma'am",
    "boliye", "बोलिए", "bolo", "बोलो", "batao", "बताओ", "bataiye", "बताइए", "सर",
    "cheppandi", "chepandi", "cheppu", "చెప్పండి", "చెప్పు", "సార్", "మేడం",
    "sollunga", "sollu", "சொல்லுங்க", "சொல்லு", "சார்",
    "heli", "ಹೇಳಿ", "ಸರ್",
    "parayu", "പറയൂ", "സർ",
)
GO_AHEAD_MAX_MS = 3500  # longer is real speech, whatever Sarvam's words (LONG_SPEECH_MS's 9 Dec 4.4 s)


def only_go_ahead(text: str) -> bool:
    """`text` is only "go on" words ("చెప్పండి Sir.", "Haan, boliye"), perhaps with acknowledgements,
    and holds at least one of them."""
    said, aheads = words(text), {tuple(words(p)) for p in GO_AHEADS}
    phrases = sorted(aheads | {tuple(words(p)) for p in CORE_ACKNOWLEDGEMENTS}, key=len, reverse=True)
    i, found = 0, False
    while i < len(said):
        match = next((p for p in phrases if tuple(said[i:i + len(p)]) == p), None)
        if match is None:
            return False
        found, i = found or match in aheads, i + len(match)
    return found


def sounds_like_echo(text: str, ours: str) -> bool:
    """Most of `text`'s words are words of what the agent itself is saying. One word is never
    judged this way: "no" or "wait" may well be in our reply and still be the caller's."""
    said, own = words(text), set(words(ours))
    return len(said) >= 2 and sum(w in own for w in said) >= ECHO_WORD_SHARE * len(said)


@dataclass(frozen=True)
class Verdict:
    stop: bool
    why: str  # for the log and the dashboard, without the caller's words


def verdict(text: str, *, languages: tuple[str, ...], paused: bool, heard_ms: int, ours: str,
            ends_call: bool = False, loud: bool = False, spoke_ms: int = 0,
            nothing_heard: bool = False) -> Verdict:
    """What the caller's words, transcribed while a reply played, mean for that reply.

    `paused`: the sound was long enough to pause the agent. `heard_ms`: how much of the
    caller's voice the detector heard over this reply. `ours`: the reply's text so far.
    `ends_call`: the words are an end-call phrase (voice_agent/exit_intent.py). `loud`: the
    detector heard a loud voice (TalkOver.loud), so the words are the caller's even if ours.
    `spoke_ms`: how long the caller spoke for these words (Sarvam's VAD span for them).
    `nothing_heard`: none of the reply has reached the caller yet, and NOISY_LINE is on: a
    short "hello?" (PRESENCE_CHECKS, under PRESENCE_MAX_MS) then leaves it alone.
    """
    if heard_ms < HEARD_MIN_MS:
        return Verdict(False, "no voice on the line, so not the caller's words")
    if not loud and sounds_like_echo(text, ours):
        return Verdict(False, "the agent's own words (echo)")
    if word := stop_word(text, languages):
        return Verdict(True, f"stop word {word!r}")
    if ends_call:
        return Verdict(True, "an end-call phrase")
    if only_acknowledgement(text, languages):
        return Verdict(False, "an acknowledgement")
    if spoke_ms < GO_AHEAD_MAX_MS and only_go_ahead(text):
        return Verdict(False, "a \"go on\" (the caller asks the agent to keep talking)")
    if nothing_heard and spoke_ms < PRESENCE_MAX_MS and only_presence_check(text):
        return Verdict(False, "a \"hello?\" before any of the reply was heard (the reply answers it)")
    if paused:
        return Verdict(True, "the caller talked over the reply")
    if spoke_ms >= LONG_SPEECH_MS:
        return Verdict(True, f"{spoke_ms / 1000:.1f} s of speech")
    if len(words(text)) >= MANY_WORDS:
        return Verdict(True, f"{len(words(text))} words")
    return Verdict(False, "a short sound with no stop word")
