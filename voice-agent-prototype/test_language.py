"""Standalone check for voice_agent/language.py. No network needed.

    python test_language.py

The main case is replayed from a real phone call, where Sarvam labelled five short turns
Bengali in the middle of an English conversation.
"""

import os
import sys

# The checks below main()'s owner_language_checks() are the rules for following the caller's speech, which
# since 28 Dec 2026 hold only with FOLLOW_CALLER=on; owner_language_checks() checks the default (off).
os.environ["FOLLOW_CALLER"] = "on"

from voice_agent.language import (MIN_WORDS_TO_SWITCH, LanguageTracker, base_language, follow_caller_on,
                                   not_understood, requested_language)

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def main() -> None:
    print("codes")
    check("hi-IN -> hi", base_language("hi-IN") == "hi")
    check("missing code -> empty", base_language(None) == "")

    print("\nthe real call: five short turns mislabelled Bengali mid-conversation")
    # Exactly what Sarvam returned, in order, on the 18 Sep call.
    turns = [
        ("en-IN", "Okay."),
        ("en-IN", "Hello, can you hear me? This is not okay."),
        ("bn-IN", "এরকম কার্যকার।"),
        ("bn-IN", "Okay."),
        ("bn-IN", "চিন্তা তো কর।"),
        ("bn-IN", "Hello."),
        ("bn-IN", "হলেও।"),
        ("en-IN", "I wanted to ask whether the 2 bedroom flat is still available tomorrow evening."),
    ]
    tracker = LanguageTracker()
    used = [tracker.observe(code, text) for code, text in turns]
    check("every turn is answered in English", used == ["en"] * len(turns), used)
    check("all five Bengali labels were rejected", len(tracker.ignored) == 5, tracker.ignored)

    print("\na caller who really does switch language")
    tracker = LanguageTracker()
    tracker.observe("en-IN", "Hello, is the flat still available?")
    switched = tracker.observe("hi-IN", "हाँ भाई, वो two BHK वाला flat अभी available है क्या?")
    check("a full sentence in Hindi switches the call to Hindi", switched == "hi", switched)
    check("and it stays there", tracker.observe("hi-IN", "कल शाम ठीक रहेगा।") == "hi")
    back = tracker.observe("en-IN", "Okay, see you tomorrow evening then.")
    check("a full English sentence switches back", back == "en", back)

    print("\nthe Tamil call (20 Sep): Tamil turns are answered in Tamil, not Telugu")
    tracker = LanguageTracker()
    tracker.observe("te-IN", "సరేలే కానీ నువ్వేం చేయగలుగుతావు నీ వల్ల ఏం capabilities ఉంది?")
    ta = tracker.observe("ta-IN", "உனக்கு தல பற்றி விஜய் தெரியுமா?")
    check("a full Tamil sentence switches the call to Tamil", ta == "ta", ta)
    check("and the hang-up that follows stays Tamil", tracker.observe("ta-IN", "Okay call cut பண்றீங்களா?") == "ta")

    print("\nshort utterances cannot move the call")
    tracker = LanguageTracker()
    tracker.observe("en-IN", "Can you tell me the address please?")
    check(f"a {MIN_WORDS_TO_SWITCH - 1}-word turn in another language is ignored",
          tracker.observe("hi-IN", "हाँ जी") == "en")
    check("...but the same language stays, however short", tracker.observe("en-IN", "Okay.") == "en")
    check(f"a {MIN_WORDS_TO_SWITCH}-word turn is long enough to switch",
          tracker.observe("hi-IN", "हाँ बिल्कुल ठीक") == "hi")

    print("\na label needs its script in the text (the Vobiz call, 3 Dec)")
    tracker = LanguageTracker()
    tracker.observe("en-IN", "I'm calling from Hyderabad. Do you have any two bedroom flats?")
    tracker.observe("en-IN", "Okay. Is it near the metro?")
    got = tracker.observe("hi-IN", "Okay Okay आप Okay cut the call.")
    check("one Hindi word among English ones keeps the call English (and its goodbye)", got == "en", got)
    check("...and the label is recorded as ignored", tracker.ignored[-1][0] == "hi", tracker.ignored)
    tracker = LanguageTracker()
    tracker.observe("en-IN", "Hello, is the flat still available?")
    got = tracker.observe("te-IN", "call కట్ చేసేయ్.")
    check("a real Telugu hang-up, two of three words Telugu, still switches", got == "te", got)
    tracker = LanguageTracker()
    tracker.observe("en-IN", "Hello, is the flat still available?")
    got = tracker.observe("hi-IN", "Is the flat near the metro station?")
    check("a hi label on all-English text does not switch", got == "en", got)
    tracker = LanguageTracker()
    check("the first turn needs it too", tracker.observe("hi-IN", "Hello, is this the right number?") == "en")
    check("a first-turn greeting in Devanagari doesn't move the call (28 Dec: a greeting says no language)",
          tracker.observe("hi-IN", "नमस्ते") == "en")
    check("...a first sentence in Devanagari does",
          tracker.observe("hi-IN", "नमस्ते, मुझे फ्लैट के बारे में जानना है") == "hi")
    tracker = LanguageTracker()
    tracker.observe("ta-IN", "உனக்கு தல பற்றி விஜய் தெரியுமா?")
    check("staying in a language needs no script check",
          tracker.observe("ta-IN", "Okay call cut பண்றீங்களா?") == "ta")

    print("\nedges")
    tracker = LanguageTracker()
    check("no turns yet -> the default", tracker.language == "en")
    check("a short first label no longer moves the call (28 Dec)", tracker.observe("te-IN", "సరే") == "en")
    check("an unsupported language never becomes the call's language",
          LanguageTracker().observe("bn-IN", "একটি সম্পূর্ণ বাক্য যা যথেষ্ট দীর্ঘ") == "en")
    tracker = LanguageTracker()
    check("a missing label leaves the language alone", tracker.observe(None, "Okay.") == "en")
    check("a missing label is not counted as a rejected language", tracker.ignored == [])

    request_checks()
    start_checks()
    voice_checks()
    owner_language_checks()
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)



REQUESTS = [
    ("Telugu lo cheppandi", "te"), ("Telugu-lo cheppandi", "te"), ("తెలుగులో చెప్పండి", "te"),
    ("తెలుగు లో మాట్లాడండి", "te"), ("speak in Hindi", "hi"), ("Okay. Can you speak in Tamil?", "ta"),
    ("Hindi mein baat karo", "hi"), ("हिंदी में बोलिए", "hi"), ("தமிழ்ல பேசுங்க", "ta"), ("தமிழில் பேசுங்க", "ta"),
    ("Tamil la pesunga", "ta"), ("Please continue in English", "en"), ("English please?", "en"),
    ("ఇంగ్లీష్\u200cలో చెప్పండి", "en"), ("Telugu.", "te"), ("Do you speak Hindi?", "hi"),
    # 9 Dec 21:05: "Telugulo matladagalara?" came back en-IN with the name misheard
    ("Hello, Delhulo matladagalara?", "te"), ("Hmm. What is Hello, Delhulo matladagalara?", "te"),
    ("Tamizh la pesuveengala?", "ta"),
    ("not Hindi, Telugu lo cheppandi", "te"),  # 28 Dec: the "not" is Hindi's alone (NEGATIONS)
    ("Hindi nahi, Telugu lo cheppandi", "te"),
]
NOT_REQUESTS = [
    "I'm from Tamil Nadu.", "My Telugu is not very good but okay", "I watch Telugu movies",
    "Hi, I'm thinking of getting solar for my house.", "మా ఇంటికి సోలార్ పెట్టాలి, సబ్సిడీ ఎంత వస్తుంది?",
    "I studied in an English medium school", "Okay Okay आप Okay cut the call.",
    "Haan bolo, what is the price?",  # "bolo" ("tell me") alone is no request
]


def start_checks() -> None:
    print("\n28 Dec: the call starts in the owner's language; a greeting doesn't move it")
    for greeting in ("Hello, good morning sir", "Hello?", "Hi, who is this?", "Good evening madam, tell me",
                     "Namaskaram andi", "Yes, hello, speaking"):
        tracker = LanguageTracker(default="te")
        got = tracker.observe("en-IN", greeting)
        check(f"a Telugu-start call stays Telugu after {greeting!r}", got == "te", got)
    tracker = LanguageTracker(default="te")
    tracker.observe("en-IN", "Hello, good morning")
    got = tracker.observe("en-IN", "I want to know about the Java course timings")
    check("...and follows a caller who really speaks English", got == "en", got)
    tracker = LanguageTracker(default="te", supported=("en", "hi", "te", "ta", "kn", "ml"))
    got = tracker.observe("kn-IN", "ನನಗೆ ಕೋರ್ಸ್ ಬಗ್ಗೆ ಮಾಹಿತಿ ಬೇಕು")
    check("a Kannada caller is followed into Kannada (any of the six)", got == "kn", got)

    print("\n28 Dec: a caller who doesn't understand is asked which language they prefer")
    for text in ("I don't understand", "Sorry I didn't understand what you are saying", "ardham kaledu",
                 "అర్థం కాలేదు", "samajh nahi aaya", "हिंदी में बोलो, समझ नहीं आया", "புரியல", "Telugu raadu",
                 "I don't know Telugu", "ಅರ್ಥ ಆಗ್ತಿಲ್ಲ", "മനസ്സിലായില്ല"):
        check(f"{text!r} says they don't understand", not_understood(text), text)
    for text in ("I understand, thank you", "Okay understood", "Telugu lo cheppandi", "What is the fee?"):
        check(f"{text!r} doesn't", not not_understood(text), text)
    for text in ("I don't understand Telugu", "Telugu raadu", "హిందీ రాదు", "मुझे तमिल नहीं आती", "I can't speak Hindi"):
        check(f"{text!r} is not a request for the language it names", requested_language(text) is None,
              requested_language(text))
    tracker = LanguageTracker(default="te")
    got = tracker.observe("en-IN", "Sorry, I don't understand")
    check("on a Telugu call, 'I don't understand' in English: this reply is in English, and asks", got == "en"
          and tracker.lost, (got, tracker.lost))
    got = tracker.observe("en-IN", "Hindi")
    check("...the answer 'Hindi' moves the call to Hindi", got == "hi" and not tracker.lost, got)
    tracker = LanguageTracker(default="en")
    got = tracker.observe("te-IN", "అర్థం కాలేదు అండి")
    check("on an English call, 'అర్థం కాలేదు': answered in Telugu, and asked", got == "te" and tracker.lost, got)
    tracker = LanguageTracker(default="en")
    got = tracker.observe("en-IN", "Sorry, I didn't understand that")
    check("on an English call, 'I didn't understand' in English is about what was said: no ask",
          got == "en" and not tracker.lost, (got, tracker.lost))
    tracker = LanguageTracker(default="te")
    got = tracker.observe("te-IN", "అర్థం కాలేదు, మళ్ళీ చెప్పండి")
    check("on a Telugu call, Telugu 'అర్థం కాలేదు' is about what was said: stays Telugu, no ask",
          got == "te" and not tracker.lost, (got, tracker.lost))
    tracker = LanguageTracker(default="te")
    got = tracker.observe("en-IN", "Telugu raadu")
    check("'Telugu raadu' on a Telugu call: answered in English, and asked", got == "en" and tracker.lost, got)


def owner_language_checks() -> None:
    print("\n28 Dec (after a test call): the owner's language holds; only a request changes it")
    old = os.environ.pop("FOLLOW_CALLER", None)
    try:
        check("FOLLOW_CALLER is off by default", not follow_caller_on() and not LanguageTracker().follow)
        os.environ["FOLLOW_CALLER"] = "on"
        check("FOLLOW_CALLER=on turns following back on", follow_caller_on() and LanguageTracker().follow)
    finally:
        os.environ.pop("FOLLOW_CALLER", None)
        if old is not None:
            os.environ["FOLLOW_CALLER"] = old
    six = ("en", "hi", "te", "ta", "kn", "ml")
    # The 28 Dec test call, in order: a Telugu call, the misheard turn moved it to English for two replies.
    tracker = LanguageTracker(default="te", supported=six, follow=False)
    for detected, text in (("en-IN", "Hello."), ("en-IN", "Avunu matladavacchu."),
                           ("en-IN", "I said an incident name."), ("en-IN", "Actually nenu vacchi studentni."),
                           ("te-IN", "మా college వచ్చి RMD Engineering College.")):
        got = tracker.observe(detected, text)
        check(f"the test call: {text!r} ({detected}) stays Telugu", got == "te", got)
    for detected, text, why in (
            ("en-IN", "I want to know about the Java course timings", "a whole English sentence"),
            ("hi-IN", "मुझे जावा कोर्स के बारे में जानकारी चाहिए", "a whole Hindi sentence"),
            ("kn-IN", "ನನಗೆ ಕೋರ್ಸ್ ಬಗ್ಗೆ ಮಾಹಿತಿ ಬೇಕು", "a whole Kannada sentence"),
            ("ta-IN", "எனக்கு கோர்ஸ் பத்தி தெரியணும்", "a whole Tamil sentence")):
        got = LanguageTracker(default="te", supported=six, follow=False).observe(detected, text)
        check(f"a Telugu call stays Telugu after {why}", got == "te", got)
    for text, want in (("Can you speak in English please?", "en"), ("Hindi lo matladandi", "hi"),
                       ("Telugulo matladagalugutava?", "te"), ("தமிழ்ல பேசுங்க", "ta")):
        tracker = LanguageTracker(default="en" if want == "te" else "te", supported=six, follow=False)
        got = tracker.observe("en-IN", text)
        check(f"asking {text!r} moves the call to {want}", got == want, got)
        got = tracker.observe("en-IN", "Okay, tell me the course fee and the batch timings")
        check("  and it stays there after an English sentence", got == want, got)
    tracker = LanguageTracker(default="te", supported=six, follow=False)
    got = tracker.observe("en-IN", "Sorry, I don't understand")
    check("'I don't understand' still asks which language they prefer", got == "en" and tracker.lost, got)
    got = tracker.observe("en-IN", "Hindi")
    check("  and their answer, 'Hindi', is taken", got == "hi" and not tracker.lost, got)
    got = LanguageTracker(default="en", supported=six, follow=False).observe("te-IN", "మీ దగ్గర ఏమేమి courses ఉన్నాయి?")
    check("an English call stays English after a Telugu question", got == "en", got)


def request_checks() -> None:
    print("\nan explicit request for a language switches the call (the 7 Dec solar replay)")
    for text, code in REQUESTS:
        check(f"{text!r} asks for {code}", requested_language(text) == code, requested_language(text))
    for text in NOT_REQUESTS:
        check(f"{text!r} is not a request", requested_language(text) is None, requested_language(text))
    check("a language the agent does not speak is not switched to",
          requested_language("Kannada lo cheppandi", ("en", "te", "hi", "ta")) is None
          and requested_language("Bengali mein bolo") is None)

    print("\n10 Dec 23:45: saying which language one speaks asks for it (HOLD_LANGUAGE)")
    for text, code in (("I am speaking Tamil.", "ta"), ("I only know Telugu", "te"),
                       ("I understand Hindi better", "hi"), ("నాకు తెలుగు వచ్చు", "te"),
                       ("எனக்கு தமிழ் தான் தெரியும்", "ta"), ("Mujhe Hindi aati hai", "hi")):
        check(f"{text!r} asks for {code}", requested_language(text) == code, requested_language(text))
    check("'My Telugu is not very good but okay' still does not",
          requested_language("My Telugu is not very good but okay") is None)
    check("HOLD_LANGUAGE=off: 'I am speaking Tamil.' is no request, as before",
          requested_language("I am speaking Tamil.", speaks=False) is None)
    tracker = LanguageTracker(supported=("en", "te", "hi", "ta"))
    tracker.observe("te-IN", "Yeah, speaking of women,")
    check("  and on the call it switches at once", tracker.observe("en-IN", "I am speaking Tamil.") == "ta")

    tracker = LanguageTracker(supported=("en", "te", "hi", "ta"))
    tracker.observe("en-IN", "Hi, I'm thinking of getting solar for my house.")
    got = tracker.observe("en-IN", "Telugu lo cheppandi")
    check("'Telugu lo cheppandi', labelled en-IN, moves the call to Telugu at once", got == "te", got)
    check("...and is recorded as a request", tracker.requested == [("te", "Telugu lo cheppandi")], tracker.requested)
    got = tracker.observe("te-IN", "రవి అండి")
    check("a two-word Telugu answer after it stays Telugu (it went back to English before)", got == "te", got)
    got = tracker.observe("en-IN", "Okay.")
    check("a short English word does not undo the request", got == "te", got)
    got = tracker.observe("en-IN", "Sorry, can we continue the conversation like before")
    check("an English sentence does not undo the request either (HOLD_LANGUAGE)", got == "te", got)
    got = tracker.observe("hi-IN", "हाँ भाई, वो flat अभी available है क्या?")
    check(f"{MIN_WORDS_TO_SWITCH}+ words of another language in its own script do", got == "hi", got)
    got = tracker.observe("en-IN", "హిందీలో చెప్పండి")
    check("another request moves it again", got == "hi", got)

    tracker = LanguageTracker(supported=("en", "te", "hi", "ta"), hold=False)
    tracker.observe("en-IN", "Telugu lo cheppandi")
    got = tracker.observe("en-IN", "Sorry, can we continue the conversation like before")
    check(f"HOLD_LANGUAGE=off: {MIN_WORDS_TO_SWITCH}+ English words undo the request, as before", got == "en", got)

    held_checks()


def held_checks() -> None:
    print("\nthe 10 Dec calls: Telugu asked for, then Telugu in Latin letters labelled en-IN")
    # Exactly what Sarvam returned on the second call, in order (the caller's turns).
    turns = [
        ("te-IN", "Telugu-lo matladagalam."), ("te-IN", "Telugu-lo matladagalam. Telugu-lo matladagalama?"),
        ("en-IN", "My little children want to learn"), ("en-IN", "They didn't want"),
        ("te-IN", "Telugulo matladandi."), ("en-IN", "in the course, man."),
        ("en-IN", "Solar kaavali inti kosam."), ("te-IN", "Telugulo matladanu."), ("te-IN", "Ravi."),
        ("en-IN", "Guntur Gandhi Nagar."), ("en-IN", "Avunu anthe."), ("en-IN", "Around six P.M."),
        ("en-IN", "Five thousand."), ("en-IN", "I own the property."),
    ]
    supported = ("en", "te", "hi", "ta")
    held = LanguageTracker(supported=supported, hold=True)
    used = [held.observe(code, text) for code, text in turns]
    check("every turn after the request is answered in Telugu", used == ["te"] * len(turns), used)
    before = LanguageTracker(supported=supported, hold=False)
    used = [before.observe(code, text) for code, text in turns]
    on_the_call = ["te", "te", "en", "en", "te", "en", "en", "te", "te", "en", "en", "en", "en", "en"]
    check("(HOLD_LANGUAGE=off: back to English 3 times, exactly as on the call)", used == on_the_call, used)

    # The first call: "How can you speak in Telugu?" then "Naaku konchem inti kosam kaavali."
    held = LanguageTracker(supported=supported, hold=True)
    held.observe("en-IN", "Hoon.")
    held.observe("te-IN", "Hoon. How can you speak in Telugu?")
    got = held.observe("en-IN", "Naaku konchem inti kosam kaavali.")
    check("'Naaku konchem inti kosam kaavali.' (en-IN) stays Telugu", got == "te", got)

    print("\nromanised Telugu holds a Telugu call that nobody asked for")
    held = LanguageTracker(supported=supported, hold=True)
    held.observe("te-IN", "మా ఇంటికి సోలార్ పెట్టాలి, సబ్సిడీ ఎంత వస్తుంది?")
    got = held.observe("en-IN", "Solar kaavali inti kosam.")
    check("'Solar kaavali inti kosam.' (en-IN) stays Telugu", got == "te", got)
    got = held.observe("en-IN", "Actually I don't know about that. Can you explain?")
    check("a plain English sentence still moves it, as before", got == "en", got)
    check("romanised words do not move an English call to Telugu",
          LanguageTracker(supported=supported, hold=True).observe("en-IN", "Avunu anthe.") == "en")
    print("\nHOLD_LANGUAGE")
    import os
    from voice_agent.language import hold_language_on
    old = os.environ.pop("HOLD_LANGUAGE", None)
    try:
        check("on by default", hold_language_on() and LanguageTracker().hold)
        os.environ["HOLD_LANGUAGE"] = "off"
        check("HOLD_LANGUAGE=off turns it off", not hold_language_on() and not LanguageTracker().hold)
    finally:
        os.environ.pop("HOLD_LANGUAGE", None)
        if old is not None:
            os.environ["HOLD_LANGUAGE"] = old


def voice_checks() -> None:
    """Which language the TTS speaks, when the reply is not in the expected one."""
    from voice_agent.language import voice_language

    print("\nthe voice follows the reply's own script")
    cases = [
        ("ஆம், நான் தமிழ் பேசலாம்.", "te", "ta", "caller asked in Telugu for Tamil: speak Tamil"),
        ("అవును, నేను తెలుగులో మాట్లాడగలను.", "en", "te", "English caller asked for Telugu"),
        ("RMD college Kurnool-లో ఉంది.", "te", "te", "Telugu reply that opens with English words"),
        ("Sure, I can help with that.", "en", "en", "English all round"),
        ("", "te", "te", "no text yet: keep the planned language"),
        ("আপনি কী জানতে চান?", "te", "te", "Bengali: not a language this voice speaks, keep Telugu"),
    ]
    for first, planned, expected, note in cases:
        got = voice_language(first, planned)
        check(f"{note:<52} {planned} -> {got}", got == expected, f"expected {expected}")


if __name__ == "__main__":
    main()
