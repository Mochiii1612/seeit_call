"""Standalone check for voice_agent/language.py. No network needed.

    python test_language.py

The main case is replayed from a real phone call, where Sarvam labelled five short turns
Bengali in the middle of an English conversation.
"""

import sys

from voice_agent.language import MIN_WORDS_TO_SWITCH, LanguageTracker, base_language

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
          tracker.observe("hi-IN", "हाँ जी बिल्कुल") == "hi")

    print("\na label needs its script in the text (the Vobiz call, 3 Dec)")
    tracker = LanguageTracker()
    tracker.observe("en-IN", "I'm calling from Hyderabad. Do you have any two bedroom flats?")
    tracker.observe("en-IN", "Okay. Can you speak in Tamil?")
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
    check("...but a first turn in Devanagari is believed", tracker.observe("hi-IN", "नमस्ते") == "hi")
    tracker = LanguageTracker()
    tracker.observe("ta-IN", "உனக்கு தல பற்றி விஜய் தெரியுமா?")
    check("staying in a language needs no script check",
          tracker.observe("ta-IN", "Okay call cut பண்றீங்களா?") == "ta")

    print("\nedges")
    tracker = LanguageTracker()
    check("no turns yet -> the default", tracker.language == "en")
    check("the first label is believed even if short", tracker.observe("te-IN", "సరే") == "te")
    check("an unsupported language never becomes the call's language",
          LanguageTracker().observe("bn-IN", "একটি সম্পূর্ণ বাক্য যা যথেষ্ট দীর্ঘ") == "en")
    tracker = LanguageTracker()
    check("a missing label leaves the language alone", tracker.observe(None, "Okay.") == "en")
    check("a missing label is not counted as a rejected language", tracker.ignored == [])

    voice_checks()
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)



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
