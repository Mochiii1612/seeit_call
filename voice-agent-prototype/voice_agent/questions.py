"""The questions the agent asks in a call: not the same one again and again, and not one lost.

On a test call on 9 Dec 2026 the agent asked "Is this for a home, a shop, or a factory?" five
times in a row: the caller said "Hmm", "Hmm", "Okay", and the model took each acknowledgement
as no answer and asked again, word for word. The same call never got the caller's name: "What
is your name?" was cut off by the caller twice, and the model was told only to "say the rest
if it still matters", so it moved on. The rules, decided on 9 Dec:

  * After a caller's turn that is only an acknowledgement ("hmm", "okay", "haan"), the agent
    does not ask its last question again word for word: it rewords it, or moves on.
  * The agent never asks the same thing more than MAX_ASKS times (counting only the times the
    caller heard the whole question).
  * A question the caller cut off before hearing all of it is asked again, in full, on the
    next turn, unless that would be a (MAX_ASKS + 1)th time.

The model is told all of this on the request (notes()), and a reply that breaks the first two
rules anyway is caught before it is spoken (Guard): it is asked for once more with the reason,
and if it still breaks them, the offending question is dropped from it.

"The same thing" is judged on content words (same_question): two questions are the same when
most of their words, apart from the ones every question has ("what", "is", "your", "could you
tell me"), are shared. "What is your name?" and "May I know your name?" are the same; "Did I get
your name right, Ravi?" (the read-back) is not. Indian-language words are matched on their
stem, so "కోరుకుంటున్నారు" and "కోరుకుంటున్న" are one word, and the pronouns, honorifics and
question words of each language are left out as the English ones are.

A short "yes" is an answer to a yes/no question. The 9 Dec 21:05 Telugu call asked "Ravi, అంటే
సరైనదా?", the caller said "అవును", and the rule above told the model that was only an
acknowledgement, so it asked again in other words: three times, and "Home కోసం solar
చూస్తున్నారా?" twice, until the caller asked how many times they had to say it. Now, when the
last question was a yes/no question (no question word, no "or"), an acknowledgement-only turn
("అవును", "haan", "yes", "okay", "hmm") is taken as yes: the model is told so, and a reply that
asks it again, in any words, is caught by the guard for the rest of the call (close_question,
a looser test than same_question, used only for these).

Two more, from the 10 Dec 2026 09:21 Telugu call (NO_REPEATS, on):

  * A question the caller puts off is answered. Asked for the monthly bill, the caller said
    "Okay, I will let you know"; two questions later the agent asked for the bill again. Now
    "I'll let you know", "తర్వాత చెప్తా", "తెలియదు", "baad mein batata hoon" (put_off) mark the
    question they answer as put off: the model is told not to ask it again, and a reply that
    does, in any words close to it (about_same), is caught by the guard for the rest of the call.
  * A check answered with more than a yes is settled. The agent asked "Ramu గారు, కరెక్టేనా?",
    the caller said "Yes, Ravi", and the agent asked "Ravi గారు, కరెక్టేనా?". Now when the
    last question checks something (is_check) and the caller says more than an acknowledgement,
    the model is told to take their version and go on, and the reply to that turn may not check
    anything again.

NO_REPEATS=off: neither, as before 10 Dec 2026.

From the 10 Dec 2026 23:45 Tamil call:

  * "உங்க வீடு own-ஆ இருக்கு, அல்லது rent-ல இருக்கு?" (own or rented?) was stopped as the put-off
    "உங்க வீடு concrete roof-ஆ இருக்கு?" (concrete roof?): the two share only "வீடு" (house),
    the verb "இருக்கு" (is) and the "ஆ" split off "roof-ஆ". Now one-letter pieces and the
    everyday verbs "is / are / have" (COPULAS) are not content words, and two put-off questions
    are about the same thing only when the shared words are also half of the shorter one's.
  * The agent told the caller the same thing twice, word for word ("Solar install பண்ணி, subsidy
    கிடைக்கலாம், bill குறையலாம்..."), when they asked again; they said "I already told you".
    A statement the caller has heard (told) does not come back (repeats): the model is told
    what it has already said (told_note), and a reply that starts by saying it again is asked
    for once more (REPEAT_ANSWERS, on; off: as before 11 Dec 2026).
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field

from voice_agent.barge_in import words

MAX_ASKS = 2  # the most times the caller hears the same question in one call
SAME_SHARE = 0.6  # of the two questions' content words together (Jaccard), shared: the same question

# Words that every question has: left out when comparing two questions. English, then the
# pronouns, honorifics, small words and question words of Hindi (both scripts), Telugu, Tamil,
# Kannada and Malayalam. NATIVE REVIEW NEEDED for the Indian-language ones.
_FILLER = frozenset("""
    a an the is are am was were be do does did can could would will shall should may might must
    i me my we our you your yours it its this that these those there here what which who whom
    whose when where why how please kindly tell know let share give say just also now okay ok
    so and or of for to in on at by with from about any some sir madam ji d ll s re ve m t
    आप आपका आपकी आपके आपको मैं मेरा मेरी हम हमारा जी क्या है हैं हो का की के को में से तो भी
    कौन कहाँ कहां कब कैसे क्यों कितना कितने कितनी किस
    aap aapka aapki aapke aapko main mera hum kya hai hain ho ka ki ke ko mein se bhi kaun kahan
    kab kaise kyon kyun kitna kitne kitni kis
    మీరు మీ మీకు మీది నేను నా నాకు మేము మా గారు అండి అంటే కదా ఒకసారి కొంచెం లో ఏమిటి ఏంటి ఏం
    ఏమి ఏ ఏది ఎక్కడ ఎప్పుడు ఎవరు ఎలా ఎందుకు ఎన్ని ఎంత
    நீங்க நீங்கள் உங்க உங்கள் உங்களுக்கு நான் என் என்ன எங்கே எங்க எப்போ எப்போது யார் எப்படி ஏன்
    எத்தனை எவ்வளவு எந்த சார் மேடம்
    ನೀವು ನಿಮ್ಮ ನಿಮಗೆ ನಾನು ನನ್ನ ಏನು ಎಲ್ಲಿ ಯಾವಾಗ ಯಾರು ಹೇಗೆ ಯಾಕೆ ಎಷ್ಟು ಯಾವ ರೀ
    നിങ്ങൾ നിങ്ങളുടെ നിങ്ങൾക്ക് ഞാൻ എന്റെ എന്ത് എന്താ എവിടെ എപ്പോൾ ആര് എങ്ങനെ എത്ര ഏത് ആണ്
""".split())

# "Is", "are", "have", "there is" in each language: in nearly every question, so they say nothing
# about what a question is about. NATIVE REVIEW NEEDED.
COPULAS = frozenset("""
    இருக்கு இருக்கா இருக்கீங்க இருக்கீங்களா இருக்குதா இருக்கிறது இருக்கும் இருக்குமா உண்டா பண்ணணும்
    ఉంది ఉందా ఉన్నారు ఉన్నారా ఉంటుంది ఉంటుందా ఉన్నాయి ఉన్నాయా
    है हैं था थी थे होगा hai hain tha thi
    ಇದೆ ಇದೆಯಾ ಇದ್ದೀರಾ ഉണ്ട് ഉണ്ടോ
""".split())

# A question with one of these is not a yes/no question: question words, whole or as the start
# of a word ("ఎక్కడుంది"), and "or". Hindi "क्या" / "kya" as a question's first word only asks
# yes or no ("क्या आप घर के लिए ..."); anywhere else it is "what". NATIVE REVIEW NEEDED.
_QUESTION_WORDS = frozenset("""
    what which where when who whom whose why how
    कौन कहाँ कहां कब कैसे कैसा कैसी क्यों कितना कितने कितनी किस किसका किसकी कौनसा
    kaun kahan kahaan kab kaise kaisa kyon kyun kitna kitne kitni kis kiska konsa kaunsa
    ఏ ఏం ఏమి ఏది ఏవి ఎవరు
    ஏன் எது யார்
    ಏನು ಯಾರು ಯಾವ ಏಕೆ ಯಾಕೆ
    ആര് ആരാ ആരാണ് ഏത്
""".split())
_QUESTION_STEMS = ("ఎక్కడ", "ఎప్పుడ", "ఎవర", "ఎలా", "ఎందుక", "ఎన్ని", "ఎంత", "ఏమిట", "ఏంట",
                   "என்ன", "எங்க", "எங்கே", "எப்ப", "எத்தனை", "எவ்வளவு", "எந்த",
                   "ಎಲ್ಲಿ", "ಯಾವಾಗ", "ಹೇಗೆ", "ಎಷ್ಟು",
                   "എന്ത", "എവിടെ", "എപ്പോ", "എങ്ങനെ", "എത്ര")
_OR_WORDS = frozenset("or या ya yaa లేదా కాదా அல்லது ಅಥವಾ അതോ അല്ലെങ്കിൽ".split())
_YES_NO_OPENERS = frozenset("क्या kya".split())

_ENDS = re.compile(r"[.!?।…]+")
_INITIAL = re.compile(r"(?:^|[\s,(.])[A-Za-z]$")  # "B" of "B.V. Nagar": an initial, not a sentence's end


def sentences(text: str) -> list[str]:
    """`text` split after each sentence end, each piece stripped; empty pieces dropped. A full
    stop after a single Latin letter is an initial ("Rajmohan గారు, B.V. Nagar లో"), not an end."""
    text = text or ""
    out: list[str] = []
    start = 0
    for m in _ENDS.finditer(text):
        if m.group() == "." and m.end() < len(text) and _INITIAL.search(text[start:m.start()]):
            continue
        if piece := text[start:m.end()].strip():
            out.append(piece)
        start = m.end()
    if tail := text[start:].strip():
        out.append(tail)
    return out


def questions_in(text: str) -> list[str]:
    """The sentences of `text` that are questions (end with "?")."""
    return [s for s in sentences(text) if s.rstrip().endswith("?")]


def last_question(text: str) -> str:
    """The last question in `text`, or ''."""
    found = questions_in(text)
    return found[-1] if found else ""


def content_words(text: str) -> set[str]:
    """The words of `text` that say what it is about: not FILLER, not a COPULA, not "or", and not
    a one-letter piece ("ஆ" of "roof-ஆ")."""
    return {w for w in words(text)
            if len(w) > 1 and w not in _FILLER and w not in COPULAS and w not in _OR_WORDS}


STEM_MIN = 4  # an Indian-language word's shared start must be at least this long ...
STEM_SHARE = 0.7  # ... and this much of the shorter word, for the two to be one word


def same_word(a: str, b: str) -> bool:
    """One word, or one Indian-language word with another ending: "కోరుకుంటున్నారు" and
    "కోరుకుంటున్న", "సరైనదా" and "సరైనదేనా". English words must be equal."""
    if a == b:
        return True
    if a.isascii() or b.isascii():
        return False
    shared = 0
    for x, y in zip(a, b):
        if x != y:
            break
        shared += 1
    return shared >= max(STEM_MIN, STEM_SHARE * min(len(a), len(b)))


def _shared(x: set[str], y: set[str]) -> int:
    """How many words of the smaller set have their word (same_word) in the other."""
    small, big = (x, y) if len(x) <= len(y) else (y, x)
    return sum(any(same_word(w, v) for v in big) for w in small)


def same_question(a: str, b: str) -> bool:
    """`a` and `b` ask the same thing (see the module's note). Every "anything else?" is one
    question, in whatever words (anything_else), and so is every "when should the team call you
    back?" (callback_time)."""
    if (anything_else(a) and anything_else(b)) or (callback_time(a) and callback_time(b)):
        return True
    x, y = content_words(a), content_words(b)
    if not x or not y:
        return words(a) == words(b) and bool(words(a))
    shared = _shared(x, y)
    return shared / (len(x) + len(y) - shared) >= SAME_SHARE


CLOSE_MIN_SHARED = 2
CLOSE_SHARE = 2 / 3  # of the shorter question's content words


def close_question(a: str, b: str) -> bool:
    """`a` asks again what `b` asked, loosely: the same question, or most of the shorter one's
    content words (at least two) in the other. "Ravi, అంటే సరైనదా?" and "Ravi గారు, మీరు
    చెప్పిన పేరు సరైనదేనా?" are close; "Ravi గారు, మీరు ఏ area లో ఉన్నారు?" is not. Only for
    a question the caller has already answered yes to, where asking again is the worse mistake."""
    if same_question(a, b):
        return True
    x, y = content_words(a), content_words(b)
    if not x or not y:
        return False
    shared = _shared(x, y)
    return shared >= CLOSE_MIN_SHARED and shared >= CLOSE_SHARE * min(len(x), len(y))


def yes_no(question: str) -> bool:
    """`question` asks yes or no: no question word and no "or". "Ravi, అంటే సరైనదా?", "Did I get
    your name right, Ravi?" and "क्या आप घर के लिए देख रहे हैं?" do; "What is your name?", "మీరు
    ఏ area లో ఉన్నారు?" and "Is this for a home, a shop, or a factory?" do not."""
    said = words(question)
    if not said:
        return False
    for i, w in enumerate(said):
        if w in _OR_WORDS:
            return False
        if w in _YES_NO_OPENERS:
            if i:
                return False
            continue
        if w in _QUESTION_WORDS or w.startswith(_QUESTION_STEMS):
            return False
    return True


# What a caller says to put a question off: they will tell later, or they do not know. Matched as
# whole words, anywhere in a turn of at most PUT_OFF_MAX_WORDS. NATIVE REVIEW NEEDED.
PUT_OFF = (
    # English ("I'll" is "i ll" once the apostrophe is gone)
    "let you know", "tell you later", "tell later", "say later", "inform you later", "get back to you",
    "don't know", "dont know", "do not know", "not sure", "no idea", "don't remember", "dont remember",
    "can't say", "cannot say", "will check and tell", "check and tell", "skip it", "skip that",
    # Telugu, in its script and in Latin letters
    "తర్వాత చెప్తా", "తర్వాత చెప్తాను", "తర్వాత చెబుతా", "తర్వాత చెబుతాను", "తరువాత చెప్తా", "తరువాత చెప్తాను",
    "తెలియదు", "తెలీదు", "గుర్తు లేదు", "చూసి చెప్తా", "చూసి చెప్తాను",
    "tarvata chepta", "tarvatha chepta", "tarvata cheptha", "tarvatha cheptha", "taruvata chepta",
    "tarvata cheptanu", "tarvatha cheptanu", "teliyadu", "theliyadu", "teliyadhu", "telidu", "gurthu ledu",
    "gurtu ledu", "chusi chepta", "chusi cheptha",
    # Hindi
    "baad mein bataunga", "baad mein bataungi", "baad mein batata", "baad mein batati", "baad me bataunga",
    "baad me batata", "pata nahi", "pata nahin", "nahi pata", "nahin pata", "maloom nahi",
    "बाद में बताऊंगा", "बाद में बताऊँगा", "बाद में बताती", "बाद में बताता", "पता नहीं", "नहीं पता", "मालूम नहीं",
    # Tamil
    "அப்புறம் சொல்றேன்", "பிறகு சொல்றேன்", "தெரியாது", "appuram solren", "aprom solren", "theriyadhu",
    "theriyathu", "teriyadu",
)
PUT_OFF_MAX_WORDS = 10  # a longer turn says something else too: the model judges it


def put_off(text: str) -> bool:
    """The caller's `text` puts the question off ("Okay, I will let you know", "తెలియదు")."""
    said = words(text)
    if not said or len(said) > PUT_OFF_MAX_WORDS:
        return False
    for phrase in PUT_OFF:
        p = words(phrase)
        if any(said[i:i + len(p)] == p for i in range(len(said) - len(p) + 1)):
            return True
    return False


# A yes/no question with one of these checks something the caller said ("Ravi గారు,
# కరెక్టేనా?", "Did I get that right?"). Matched inside the question's words, lower case.
# NATIVE REVIEW NEEDED.
CHECK_WORDS = ("correct", "right", "కరెక్ట", "సరైన", "సరేనా", "సరియేనా", "సరి కదా", "సరిగ్గా",
               "सही", "ठीक है ना", "sahi", "சரியா", "சரிதான", "ಸರಿನಾ", "ಸರಿ ಅಲ್ವಾ", "ശരിയാണോ")


BARE_CHECK_MAX_WORDS = 5  # "Did I get that right?"


def bare_check(sentence: str) -> bool:
    """`sentence` is only a check ("కరెక్టేనా?", "Is that right?"), about what came before it."""
    return sentence.rstrip().endswith("?") and len(words(sentence)) <= BARE_CHECK_MAX_WORDS and is_check(sentence)


def is_check(question: str) -> bool:
    """`question` checks something back with the caller: a yes/no question with CHECK_WORDS."""
    low = question.lower()
    return yes_no(question) and any(w in low for w in CHECK_WORDS)


ABOUT_SAME_MIN = 2  # content words shared, for a put-off question to count as asked again ...
ABOUT_SAME_SHARE = 0.5  # ... and at least this much of the shorter question's content words


def about_same(a: str, b: str) -> bool:
    """`a` asks about what `b` asked, loosely: close_question, or two content words shared
    ("What is your monthly bill roughly?", "Roughly how much is the bill?"). Only for a question
    the caller has put off."""
    if close_question(a, b):
        return True
    x, y = content_words(a), content_words(b)
    if not x or not y:
        return False
    shared = _shared(x, y)
    return shared >= ABOUT_SAME_MIN and shared >= ABOUT_SAME_SHARE * min(len(x), len(y))


def word_for_word(a: str, b: str) -> bool:
    """`a` and `b` are the same words, punctuation and case aside."""
    return bool(words(a)) and words(a) == words(b)


def _has_phrase(text: str, phrases: tuple[str, ...]) -> bool:
    """One of `phrases` is in `text`, as whole words. A phrase ending in "*" may have its last
    word go on ("ఎన్ని గంటల*" is in "ఎన్ని గంటలకు"): Indian languages put endings on words."""
    said = words(text)
    for phrase in phrases:
        stem = phrase.endswith("*")
        p = words(phrase.rstrip("*"))
        if not p:
            continue
        for i in range(len(said) - len(p) + 1):
            got = said[i:i + len(p)]
            if got[:-1] == p[:-1] and (got[-1].startswith(p[-1]) if stem else got[-1] == p[-1]):
                return True
    return False


# "Anything else?" and "what would you like to know?" in their many wordings: one question. On the
# 18 Dec 2026 09:44 Telugu call the guard stopped "మీరు ఏం తెలుసుకోవాలి?" after two asks, and the
# model asked "మీకు ఇంకా ఏదైనా doubt ఉందా?" three times and "మీకు ఏదైనా ఇంకా అవసరమా?" instead.
# Matched as whole words, lower case. NATIVE REVIEW NEEDED.
ANYTHING_ELSE = (
    "anything else", "any other question", "any other questions", "any other doubt", "any other doubts",
    "any more questions", "any other query", "any other queries", "what would you like to know",
    "what do you want to know", "what else", "how can i help", "how may i help", "how else can i help",
    "is there something else", "something else",
    "ఇంకా ఏదైనా", "ఏదైనా ఇంకా", "ఇంకేమైనా", "ఇంకా ఏమైనా", "ఇంకేదైనా", "ఏం తెలుసుకోవాలి", "ఏమి తెలుసుకోవాలి",
    "ఏం కావాలి", "ఇంకా ఏం", "inka emaina", "inka edaina", "inkemaina", "inka emi",
    "और कुछ", "कुछ और", "क्या जानना", "और कोई", "कोई और", "कैसे मदद", "क्या मदद",
    "aur kuch", "kuch aur", "kya jaanna", "kya janna", "aur koi", "koi aur", "kaise madad", "kya madad",
    "வேற ஏதாவது", "வேறு ஏதாவது", "வேற எதாவது", "வேற ஏதும்", "வேற கேள்வி*", "என்ன தெரிஞ்சுக்க*", "என்ன தெரியண*",
    "எப்படி உதவ*", "என்ன உதவி", "vera edhavadhu", "vera ethavathu", "veru edhavathu", "vera kelvi*",
    "ಇನ್ನೇನಾದ್ರೂ", "ಬೇರೆ ಏನಾದರೂ", "വേറെ എന്തെങ്കിലും",
)


def anything_else(question: str) -> bool:
    """`question` asks whether the caller wants anything more ("Any other doubt?")."""
    return _has_phrase(question, ANYTHING_ELSE)


# Asked at most once a call (28 Dec 2026): on the owner's MayInKrish test call the agent asked
# "మీ team callback ఎప్పుడు కావాలి?" and "మీకు ఇంకా ఏదైనా అడగాలని ఉందా?" again and again, at the end
# of answers to "why should I take this course?", and the caller said "every time you ask whether I
# want to ask". Every other question may be asked MAX_ASKS times. NATIVE REVIEW NEEDED.
CALLBACK_WORDS = (
    "callback", "call back", "call you", "call చేయ*", "కాల్ చేయ*", "call చేస్త*", "కాల్ చేస్త*",
    "call kar*", "कॉल कर*", "call कर*", "call பண்ண*", "கால் பண்ண*",
)
WHEN_WORDS = (
    "when", "what time", "which time", "good time", "ఎప్పుడు", "ఏ సమయం", "ఏ time", "ఏ టైం", "eppudu",
    "कब", "किस समय", "kab", "எப்போ*", "எந்த நேர*", "எந்த time",
)
ONCE_ASKS = 1


def callback_time(question: str) -> bool:
    """`question` asks when the team should call the caller back."""
    return _has_phrase(question, CALLBACK_WORDS) and _has_phrase(question, WHEN_WORDS)


def most_asks(question: str) -> int:
    """How many times the caller may hear `question` in one call."""
    return ONCE_ASKS if anything_else(question) or callback_time(question) else MAX_ASKS


def asked_times(n: int) -> str:
    return "once" if n == 1 else f"{n} times"


# The caller asks to hear something again. On the 18 Dec 2026 09:44 call the caller asked
# "ఒకసారి నేను చెప్పేది repeat చేస్తావా?" twice; the repeat guard stopped the read-back both times,
# after up to three requests to the LLM (5.4 s of silence), and the second time the caller heard
# "which part do you want to know more about?" instead. NATIVE REVIEW NEEDED.
REPEAT_ASKS = (
    "repeat*", "say again", "say that again", "say it again", "tell again", "tell me again", "once more",
    "one more time", "come again", "pardon", "didn't hear", "didnt hear", "did not hear", "didn't catch",
    "didnt catch", "couldn't hear", "couldnt hear", "could not hear", "didn't get that", "didnt get that",
    "మళ్ళీ చెప్ప*", "మళ్లీ చెప్ప*", "మళ్ళీ చెబ*", "మళ్లీ చెబ*", "ఇంకోసారి చెప్ప*", "ఇంకొకసారి చెప్ప*",
    "వినపడలేదు", "వినిపించలేదు", "అర్థం కాలేదు", "malli chepp*", "malli chep*", "inkosari chepp*",
    "vinapadaledu", "ardham kaledu",
    "फिर से", "फिरसे", "दोबारा", "एक बार और", "सुनाई नहीं", "समझ नहीं आया",
    "phir se", "fir se", "phirse", "firse", "dobara", "dubara", "ek baar aur", "ek bar aur", "sunai nahi",
    "samajh nahi aaya", "samjh nahi aaya",
    "திரும்ப சொல்*", "மறுபடி சொல்*", "மறுபடியும் சொல்*", "இன்னொரு தடவை", "இன்னொரு முறை", "கேக்கல",
    "கேட்கல", "புரியல", "thirumba soll*", "marupadi soll*", "marubadiyum soll*", "innoru thadava*",
    "kekkala", "puriyala",
)
REPEAT_ASK_MAX_WORDS = 14  # a longer turn says something else too


def asks_repeat(text: str) -> bool:
    """The caller's `text` asks the agent to say something again ("repeat చేస్తావా?", "phir se")."""
    return 0 < len(words(text)) <= REPEAT_ASK_MAX_WORDS and _has_phrase(text, REPEAT_ASKS)


# The caller asks when: the time may be said again in the answer. NATIVE REVIEW NEEDED.
WHEN_ASKS = (
    "when", "what time", "which time", "time", "timing", "timings", "o'clock", "slot",
    "ఎప్పుడు", "ఎన్ని గంటల*", "టైం*", "టైమ్*", "సమయం", "eppudu", "enni gantal*",
    "कब", "कितने बजे", "किस समय", "समय", "टाइम", "kab", "kitne baje", "kis samay", "samay",
    "எப்போ", "எப்போது", "எப்ப", "எத்தனை மணி*", "நேரம்", "டைம்*", "eppo", "eppa", "ethana mani*", "ethanai mani*",
)


def asks_when(text: str) -> bool:
    """The caller's `text` asks or talks about a time ("ఎప్పుడు call చేస్తారు?", "what time?")."""
    return _has_phrase(text, WHEN_ASKS)


_HOURS = ("one two three four five six seven eight nine ten eleven twelve").split()
# The same hours in Hindi (both scripts), Telugu and Tamil, 1 to 12; a word may appear twice where
# it is written two ways ("पांच" / "पाँच"). NATIVE REVIEW NEEDED.
_INDIC_HOURS = {
    "एक": 1, "दो": 2, "तीन": 3, "चार": 4, "पांच": 5, "पाँच": 5, "छह": 6, "छः": 6, "छे": 6, "सात": 7, "आठ": 8,
    "नौ": 9, "दस": 10, "ग्यारह": 11, "बारह": 12,
    "ek": 1, "do": 2, "teen": 3, "char": 4, "chaar": 4, "paanch": 5, "panch": 5, "chhe": 6, "chhah": 6, "che": 6,
    "saat": 7, "aath": 8, "nau": 9, "das": 10, "gyarah": 11, "barah": 12, "baarah": 12,
    "ఒంటి": 1, "ఒక": 1, "రెండు": 2, "మూడు": 3, "నాలుగు": 4, "ఐదు": 5, "ఆరు": 6, "ఏడు": 7, "ఎనిమిది": 8,
    "తొమ్మిది": 9, "పది": 10, "పదకొండు": 11, "పన్నెండు": 12,
    "ஒரு": 1, "ரெண்டு": 2, "இரண்டு": 2, "மூணு": 3, "மூன்று": 3, "நாலு": 4, "நான்கு": 4, "அஞ்சு": 5, "ஐந்து": 5,
    "ஆறு": 6, "ஏழு": 7, "எட்டு": 8, "ஒம்பது": 9, "ஒன்பது": 9, "பத்து": 10, "பதினொரு": 11, "பதினொன்று": 11,
    "பன்னிரண்டு": 12,
}
# "o'clock" after an hour in each language, as a clock time, not a length of time: "6 बजे", "6 గంటలకు"
# (not "6 గంటలు", six hours), "6 மணிக்கு" or "6 மணி" (not "6 மணி நேரம்", six hours).
_OCLOCK = r"(?:बजे|बजकर|baje|bje|గంటలక|గంటక|గంటలకి|gantalak|gantak|மணிக்கு|மணி(?!\s*நேர)|manikku|mani(?!\s*neram))"
_TIME_DIGITS = re.compile(r"\b(1[0-2]|0?[1-9])(?:[:.](\d{2}))?\s*(?:([ap])\.?\s?m\b|" + _OCLOCK + ")", re.IGNORECASE)
_TIME_WORDS = re.compile(r"\b(" + "|".join(_HOURS) + r")(?:\s+(o'?clock|fifteen|thirty|forty[- ]five))?\s+([ap])\.?\s?m\b",
                         re.IGNORECASE)
_TIME_INDIC_WORDS = re.compile(r"(?<![^\W\d_])(" + "|".join(sorted(_INDIC_HOURS, key=len, reverse=True)) + r")\s*"
                               + _OCLOCK, re.IGNORECASE)
_MINUTE_WORDS = {"fifteen": "15", "thirty": "30", "forty-five": "45", "forty five": "45"}


def times_in(text: str) -> set[str]:
    """The clock times `text` says, the same however they are written, as "h:mm": "six PM", "6 PM",
    "6:00 pm", "6 बजे", "ఆరు గంటలకు" and "6 மணிக்கு" are all "6:00". Morning or evening is left out:
    a call rarely has both."""
    text = text or ""
    found = {f"{int(hour)}:{minutes or '00'}" for hour, minutes, _ in _TIME_DIGITS.findall(text)}
    found |= {f"{_HOURS.index(hour.lower()) + 1}:{_MINUTE_WORDS.get(minutes.lower(), '00')}"
              for hour, minutes, _ in _TIME_WORDS.findall(text)}
    found |= {f"{_INDIC_HOURS[hour.lower()]}:00" for hour in _TIME_INDIC_WORDS.findall(text)}
    return found


@dataclass
class Guard:
    """What a reply to this turn must not ask: `repeat` is the last question, which must not
    come back word for word (the caller only acknowledged it); `exhausted` are questions the
    caller has already heard MAX_ASKS times; `answered` are questions the caller has answered
    yes to, which must not come back in any words (close_question)."""
    repeat: str = ""
    exhausted: list[str] = field(default_factory=list)
    answered: list[str] = field(default_factory=list)
    put_off: list[str] = field(default_factory=list)  # questions the caller put off (about_same)
    no_check: bool = False  # the caller has just answered a check: no check in this reply

    def broken(self, text: str) -> list[str]:
        """The questions in `text` this guard forbids, each with why."""
        found = []
        for q in questions_in(text):
            if any(close_question(q, old) for old in self.answered):
                found.append((q, "the caller already said yes to it"))
            elif any(about_same(q, old) for old in self.put_off):
                found.append((q, "the caller put it off"))
            elif self.no_check and is_check(q):
                found.append((q, "a check again, right after the caller answered the last one"))
            elif self.repeat and word_for_word(q, self.repeat):
                found.append((q, "the same words as the last question, after only an acknowledgement"))
            elif any(same_question(q, old) for old in self.exhausted):
                found.append((q, f"asked {asked_times(most_asks(q))} already"))
        return found

    def strip(self, text: str) -> str:
        """`text` without the questions this guard forbids."""
        bad = {q for q, _ in self.broken(text)}
        return " ".join(s for s in sentences(text) if s not in bad)

    def retry_note(self, text: str) -> str:
        bad = self.broken(text)
        listed = "; ".join(f'"{q}" ({why})' for q, why in bad)
        if any(anything_else(q) for q, _ in bad):
            # Not "ask if they have any other question": that is the question it may not ask.
            return (f"Your reply asked {listed}. Do not ask whether they want anything else, in any words. If "
                    "they are about to say or ask something, just say \"please, go ahead\" and ask nothing. If "
                    "they have nothing more, thank them and say goodbye.")
        # Not "or ask if they have any other question" (until 28 Dec 2026): the retry then asked
        # exactly that, on turn after turn of the owner's MayInKrish test call.
        return (f"Your reply asked {listed}. Do not ask that. Say your reply again without that question: "
                "ask it in clearly different, simpler words, or move on to the next thing you need to know, "
                "or just answer and ask nothing.")

    def __bool__(self) -> bool:
        return bool(self.repeat or self.exhausted or self.answered or self.put_off or self.no_check)


class AskedQuestions:
    """The questions the caller heard in one call, the one they cut off, and the ones they
    answered yes to."""

    def __init__(self, yes_answers: bool = True, no_repeats: bool = True) -> None:
        # yes_answers=False (YES_ANSWERS=off): an acknowledgement is never a yes, and no "any
        # time" note: the rules as they were before 9 Dec 21:05.
        self.yes_answers = yes_answers
        # no_repeats=False (NO_REPEATS=off): put-off questions and answered checks are not
        # tracked: the rules as they were before 10 Dec.
        self.no_repeats = no_repeats
        self.heard: list[str] = []  # each question the caller heard in full, in order
        self.cut: str = ""  # the question of a reply the caller cut off before hearing it all
        self.answered: list[str] = []  # the yes/no questions the caller has said yes to
        self.put_off: list[str] = []  # the questions the caller put off ("I'll let you know")
        self.checked: tuple[str, str] = ("", "")  # (the check, the caller's answer) for this turn only

    def caller_said(self, text: str, acknowledged: bool) -> None:
        """The caller's words this turn, before guard() and notes(): a question they put off, or a
        check they answered with more than a yes (NO_REPEATS)."""
        self.checked = ("", "")
        last = self.heard[-1] if self.heard else ""
        if not self.no_repeats or not last or self.cut:
            return
        if put_off(text):
            if not any(about_same(last, q) for q in self.put_off):
                self.put_off.append(last)
        elif is_check(last) and not acknowledged:
            self.checked = (last, text)

    def times(self, question: str) -> int:
        return sum(same_question(question, q) for q in self.heard)

    def exhausted(self) -> list[str]:
        """One wording of each question the caller has heard as often as it may be (most_asks)."""
        out: list[str] = []
        for q in self.heard:
            if self.times(q) >= most_asks(q) and not any(same_question(q, o) for o in out):
                out.append(q)
        return out

    def finished(self, said: str, heard: str | None) -> None:
        """A reply is over. `said`: all of it; `heard`: the part the caller heard, or None if
        they heard all of it. Its question counts as asked only if they heard all of it."""
        question = last_question(said)
        self.cut = ""
        if not question:
            return
        if heard is None or question in heard:
            self.heard.append(question)
        elif self.times(question) < most_asks(question):
            self.cut = question

    def said_yes_to(self, acknowledged: bool) -> str:
        """The question this turn says yes to: the last one the caller heard, when it asks yes or
        no and their words are only an acknowledgement ("అవును", "haan", "okay"); else ''."""
        last = self.heard[-1] if self.heard else ""
        return last if self.yes_answers and acknowledged and not self.cut and last and yes_no(last) else ""

    def notes(self, acknowledged: bool) -> list[str]:
        """What the model is told on the next request. `acknowledged`: the caller's words are
        only an acknowledgement. Takes the cut-off question: it is asked for once. A yes is
        remembered for the rest of the call (call it after guard())."""
        out = []
        yes = self.said_yes_to(acknowledged)
        before = [q for q in self.answered if q != yes]
        if yes and yes not in self.answered:
            self.answered.append(yes)
        cut, self.cut = self.cut, ""
        if cut:
            out.append(f'The caller cut you off before they heard your question: "{cut}". Answer what they '
                       "say now, then ask that question again in full, unless what they say now answers it.")
        last = self.heard[-1] if self.heard else ""
        if yes:
            out.append(f'The caller said yes to your question "{yes}": a short "yes", "అవును", "haan", "ஆமா", '
                       '"okay" or "hmm" is a yes. Take it as their answer and go on to the next thing you need '
                       "to know. Do not ask it again, in any words.")
        elif acknowledged and last and not cut:
            out.append(f'The caller only acknowledged (like "hmm" or "okay"); that does not answer your question '
                       f'"{last}". Do not ask it again in the same words: ask it in different, simpler words, '
                       "or move on to the next thing you need to know.")
        elif last and not cut and self.yes_answers:
            out.append('An answer such as "any time", "anything is fine" or "you decide" is an answer: take it '
                       "and go on. Do not ask the same thing again.")
        if before:
            out.append("The caller has already said yes to " + ", ".join(f'"{q}"' for q in before)
                       + ". Do not ask that again, in any words.")
        if self.put_off:
            out.append("The caller put off " + ", ".join(f'"{q}"' for q in self.put_off)
                       + ' (they will tell later, or do not know). That is their answer: say "no problem" if it '
                       "fits and go on to the next thing you need to know. Do not ask it again in this call, "
                       "in any words.")
        check, answer = self.checked
        if check:
            out.append(f'You checked "{check}" and the caller answered: "{answer}". If they corrected you, use '
                       "their version from now on, say it once, and go on to the next thing you need to know. "
                       "Do not check it again.")
        for q in self.exhausted():
            out.append(f'You have asked "{q}" {asked_times(most_asks(q))} already. Do not ask it again, in any '
                       "words: move on to something else, or just answer and ask nothing.")
        return out

    def guard(self, acknowledged: bool) -> Guard:
        """What the reply to this turn must not ask."""
        last = self.heard[-1] if self.heard else ""
        yes = self.said_yes_to(acknowledged)
        return Guard(repeat=last if acknowledged and not yes else "", exhausted=self.exhausted(),
                     answered=self.answered + ([yes] if yes and yes not in self.answered else []),
                     put_off=list(self.put_off), no_check=bool(self.checked[0]))


def repeat_answers_on() -> bool:
    """REPEAT_ANSWERS: a statement the caller has heard is not said to them again word for word
    (Told). On unless REPEAT_ANSWERS=off; off, replies are as before 11 Dec 2026."""
    return (os.getenv("REPEAT_ANSWERS") or "on").strip().lower() not in ("off", "0", "no", "false")


TOLD_MIN_WORDS = 4  # shorter sentences ("சரி, பார்த்தி.", "No problem.") may come back
TOLD_MIN_CONTENT = 3  # content words each, for two statements to be compared loosely ...
TOLD_SHARE = 0.8  # ... and this much of both together (Jaccard), shared: the same statement
TOLD_NOTED = 5  # the most recent statements the model is reminded of
TIME_MAX_SAID = 2  # a clock time is said when it is agreed, once more in the read-back, then not again


def same_statement(a: str, b: str) -> bool:
    """`a` says again what `b` said: the same words, or nearly all the same content words."""
    if word_for_word(a, b):
        return True
    x, y = content_words(a), content_words(b)
    if len(x) < TOLD_MIN_CONTENT or len(y) < TOLD_MIN_CONTENT:
        return False
    shared = _shared(x, y)
    return shared / (len(x) + len(y) - shared) >= TOLD_SHARE


class Told:
    """The statements the caller has heard in this call (REPEAT_ANSWERS), so none is said again.

    Questions are AskedQuestions' business; the exact lines of the employee's template (a fixed
    line the business wants said as it is) may come back; so may short sentences."""

    def __init__(self, on: bool = True, exact_lines: tuple[str, ...] = ()) -> None:
        self.on = on
        self.lines: list[str] = []
        self._exact = [words(e) for e in exact_lines if words(e)]
        # How many times the caller has heard each clock time ("6:00pm"): agreed, then read back,
        # and no more (TIME_MAX_SAID). On the 18 Dec 2026 09:44 call "six PM కి call" came in
        # five replies running, each worded differently enough to pass same_statement.
        self.times: dict[str, int] = {}
        # For this turn only (turn()): the caller asked to hear something again, so nothing is
        # held back; or they asked when, so a time may be said again.
        self.repeat_asked = False
        self.when_asked = False

    def turn(self, caller: str) -> None:
        """The caller's words this turn: a repeat or a "when?" lets things be said again."""
        self.repeat_asked = asks_repeat(caller)
        self.when_asked = asks_when(caller)

    def _time_again(self, sentence: str) -> str:
        """The time in `sentence` the caller has heard TIME_MAX_SAID times already, or ''."""
        if self.when_asked:
            return ""
        return next((t for t in sorted(times_in(sentence)) if self.times.get(t, 0) >= TIME_MAX_SAID), "")

    def _counts(self, sentence: str) -> bool:
        said = words(sentence)
        if sentence.rstrip().endswith("?") or len(said) < TOLD_MIN_WORDS:
            return False
        # Part of an exact line: the business wants it said as it is, every time.
        return not any(said == e[i:i + len(said)] for e in self._exact for i in range(len(e) - len(said) + 1))

    def heard(self, text: str) -> None:
        """The caller heard `text` (whole sentences)."""
        if not self.on:
            return
        for s in sentences(text):
            if self._counts(s) and not any(same_statement(s, old) for old in self.lines):
                self.lines.append(s)
            if not s.rstrip().endswith("?"):  # "six PM కి call చేయమంటారా?" offers it: not yet agreed
                for t in times_in(s):
                    self.times[t] = self.times.get(t, 0) + 1

    def repeats(self, sentence: str) -> str:
        """The statement the caller has already heard that `sentence` says again, or ''. A
        sentence with a time they have heard TIME_MAX_SAID times counts, question or not."""
        if not self.on or self.repeat_asked:
            return ""
        if self._time_again(sentence):
            return sentence
        if not self._counts(sentence):
            return ""
        return next((old for old in self.lines if same_statement(sentence, old)), "")

    def repeated(self, text: str) -> list[str]:
        """The sentences of `text` the caller has already heard."""
        return [s for s in sentences(text) if self.repeats(s)]

    def drop(self, text: str) -> str:
        """`text` without the sentences the caller has already heard, nor a bare check ("కరెక్టేనా?")
        right after one: it would check nothing."""
        kept, dropped = [], False
        for s in sentences(text):
            if self.repeats(s) or (dropped and bare_check(s)):
                dropped = True
            else:
                kept.append(s)
                dropped = False
        return " ".join(kept)

    def note(self) -> str:
        """What the model is told on each request: the statements it has made, the latest last;
        the times it has said enough; or, when the caller asked for it, to say it again."""
        if not self.on:
            return ""
        if self.repeat_asked:
            return ("The caller asked you to repeat. Say again, in full and in simple words, what they asked "
                    "for: what you last said, or the details they gave you. Repeating is right this time.")
        out = []
        if self.lines:
            listed = "\n".join(f'- "{s}"' for s in self.lines[-TOLD_NOTED:])
            out.append("You have already told the caller:\n" + listed + "\nDo not say any of that again in the "
                       "same words. If they ask about it again, they want more than that: give another fact that "
                       "answers it, explain it more simply or with an example, or ask which part they want to know.")
        said = [t for t, n in self.times.items() if n >= TIME_MAX_SAID]
        if said and not self.when_asked:
            out.append("The caller has heard the time " + ", ".join(f'"{t}"' for t in said) + " enough already: "
                       "it is agreed. Do not say it again, nor read the details back again, unless they ask when "
                       "or ask you to repeat. If they have nothing more, thank them and say goodbye.")
        return "\n\n".join(out)

    def retry_note(self, sentence: str) -> str:
        if time := self._time_again(sentence):
            return (f'Your reply says the time "{time}" again ("{sentence}"); the caller has heard it enough and '
                    "it is agreed. Do not say it again, nor read the details back again. Answer what they just "
                    "said; if they have nothing more, thank them and say goodbye.")
        return (f'Your reply starts with "{sentence}", which the caller has already heard from you, word for '
                "word. Do not say it again. Answer what they just said with something new: another fact that "
                "answers it, a simpler explanation or an example, or ask which part they want to know.")
