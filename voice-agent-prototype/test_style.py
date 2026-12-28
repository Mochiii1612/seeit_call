"""Standalone check for voice_agent/style.py and what follows the caller's language. No network.

    python test_style.py

The right style note and fixed lines must reach the model for each of the six languages, and
nothing from the other five. The reply filter's two repairs are replayed from a real call on
4 Dec, where a Telugu caller heard "I'm not able to do that yet.I don't have that information."
"""

import sys

import exotel_app
from voice_agent.config import Settings
from voice_agent.employee import PHONE_STYLE, default_employee
from voice_agent.exit_intent import detect_exit_intent
from voice_agent.facts import honesty
from voice_agent.goodbye import GOODBYES, pick_language
from voice_agent.language import SUPPORTED, LanguageTracker, script_of, voice_language
from voice_agent.sanitize import ReplyFilter
from voice_agent.location import asks_for_city
from voice_agent.style import (CALL_BACK, CANNOT_DO, EXAMPLES, LANGUAGE_NAMES, NO_INFO, NUDGE_TEXTS, SAY_AGAIN,
                               SEARCH_FAILED, SEARCH_FILLER, STYLE_NOTES, english_fallbacks, fix_telugu,
                               language_note)
from voice_agent.tts_sarvam import LANGUAGE_CODES

SIX = ("en", "hi", "te", "ta", "kn", "ml")
failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def spoken(text: str, language: str, size: int) -> tuple[str, list[str]]:
    """`text` streamed through the phone's reply filter in `size`-character deltas."""
    f = ReplyFilter(max_tokens=300, max_sentences=exotel_app.PHONE_MAX_SENTENCES,
                    soft_max_chars=200, replacements=english_fallbacks(language))
    out = "".join(f.feed(text[i:i + size]) for i in range(0, len(text), size)) + f.finish(truncated=False)
    return " ".join(out.split()), f.replaced


def streamed(label: str, text: str, language: str, expected: str) -> None:
    got = {size: spoken(text, language, size)[0] for size in (1, 3, 7, len(text))}
    check(label, set(got.values()) == {expected}, got)


class NoFacts:
    gives_all = True

    def prompt(self, hits):
        return "FACTS"


def main() -> None:
    print("six languages, each complete")
    check("allowed languages", SUPPORTED == SIX, SUPPORTED)
    for table in (LANGUAGE_NAMES, STYLE_NOTES, EXAMPLES, CANNOT_DO, NO_INFO, GOODBYES, LANGUAGE_CODES,
                  SEARCH_FILLER, SEARCH_FAILED, SAY_AGAIN, CALL_BACK):
        check(f"a table covers all six", set(table) == set(SIX), sorted(table))
    check("a nudge for every language but English", set(NUDGE_TEXTS) == set(SIX) - {"en"})
    check("each note is 3 lines at least, 5 at most",
          all(3 <= len(STYLE_NOTES[c].split("\n")) <= 5 for c in SIX))
    check("no example states a figure", not any(ch.isdigit() for pair in EXAMPLES.values() for s in pair for ch in s))
    for code in SIX[1:]:
        lines = (CANNOT_DO[code], NO_INFO[code], NUDGE_TEXTS[code], GOODBYES[code], *EXAMPLES[code],
                 SEARCH_FILLER[code], SEARCH_FAILED[code], SAY_AGAIN[code], CALL_BACK[code])
        check(f"{code}: every fixed line is in its own script", all(script_of(s) == code for s in lines),
              [s for s in lines if script_of(s) != code])
        check(f"{code}: Bulbul gets {code}-IN", LANGUAGE_CODES[code] == f"{code}-IN")

    print("\nonly the caller's language goes into a request")
    for code in SIX:
        system = exotel_app.call_notes(NoFacts(), [], code) + [
            m["content"] for m in exotel_app.turn_instructions(NoFacts(), [], code, SIX)]
        text = "\n".join(system)
        check(f"{code}: its note, examples and both fixed lines",
              all(s in text for s in (STYLE_NOTES[code], *EXAMPLES[code], CANNOT_DO[code], NO_INFO[code])))
        check(f"{code}: nothing from the other five",
              not any(s in text for other in SIX if other != code
                      for s in (STYLE_NOTES[other], CANNOT_DO[other], NO_INFO[other], EXAMPLES[other][0])))
        check(f"{code}: the reminder is read last and names {LANGUAGE_NAMES[code]}",
              system[-1].startswith(f"This call is in {LANGUAGE_NAMES[code]}."), system[-1][:60])
    check("an unknown language gets no note", language_note("bn") == "")
    check("no example is about flats any more",
          not any("flat" in s.lower() for pair in EXAMPLES.values() for s in pair))
    check("every language's city question is recognised as one (voice_agent/location.py)",
          all(asks_for_city(EXAMPLES[c][1]) for c in SIX), [c for c in SIX if not asks_for_city(EXAMPLES[c][1])])
    check("and no greeting, filler or fallback line is taken for one",
          not any(asks_for_city(s) for c in SIX for s in (EXAMPLES[c][0], SEARCH_FILLER[c], SEARCH_FAILED[c])))
    check("without a language the honesty rule lists all six", all(s in honesty() for s in NO_INFO.values()))

    print("\nthe length rule is the same in both places")
    reminder = exotel_app.reply_reminder("te", SIX)
    # 28 Dec 2026: room to answer in up to three sentences, and a question only when one is needed
    # (it was "1-2 short sentences, about 20 words", and the owner's MayInKrish call asked too fast).
    check("reminder", "1-3 short spoken sentences (about 45 words at most)" in reminder
          and "Ask a question only when you need something" in reminder, reminder[-400:])
    check("phone brief", "Answer fully in 1-3 short sentences, about 45 words at most. A question only when you "
          "need one" in PHONE_STYLE and "first three sentences" in PHONE_STYLE)
    check("the old limits are gone", "ONE short" not in reminder and "30 words" not in PHONE_STYLE
          and "about 20 words" not in reminder + PHONE_STYLE and exotel_app.PHONE_MAX_SENTENCES == 3)
    check("native script asked for in kn and ml",
          "in the Kannada script" in exotel_app.reply_reminder("kn", SIX)
          and "in the Malayalam script" in exotel_app.reply_reminder("ml", SIX))
    # 28 Dec 2026 (the owner): every employee can be asked for any of the six; this replaced the 18 Dec
    # rule that an employee with one language chosen spoke only that one. Later that day: only asking moves it.
    from voice_agent.language import LanguageTracker
    tracker = LanguageTracker(default="te")
    check("a Telugu employee opens in Telugu and a greeting leaves it there",
          tracker.observe("en-IN", "Hello, good morning") == "te", tracker.language)
    check("  but a caller asking for English gets it", tracker.observe("en-IN", "Can you speak in English please?") == "en",
          tracker.language)
    check("  the reminder offers all six, and mixing follows the caller",
          "English, Hindi, Telugu, Tamil, Kannada and Malayalam" in reminder and "the way the caller does" in reminder)
    check("  the language changes only when the caller asks (28 Dec, after a test call)",
          "change language only if the caller asks you to speak one of them" in reminder
          and "even if the caller speaks another language or English" in reminder
          and "keeps speaking one" not in reminder, reminder)
    followed = exotel_app.reply_reminder("te", SIX, follow=True)
    check("  FOLLOW_CALLER=on: as before, a caller who keeps speaking one is followed",
          followed.startswith("The caller is speaking Telugu.") and "keeps speaking one" in followed, followed)
    lost = exotel_app.reply_reminder("en", SIX, lost=True)
    check("  a lost caller is asked which language they are comfortable with",
          "which language they are comfortable with" in lost and "Only that one short question" in lost, lost)
    employee = default_employee(Settings(sarvam_api_key="x", groq_api_key="x", cartesia_api_key="",
                                         tts_backend="sarvam"))
    check("the phone system prompt carries no English fixed line to copy",
          "- English:" not in employee.system_prompt and "- Hindi:" not in employee.system_prompt)

    print("\nthe real Telugu turn: two English fixed lines, glued")
    raw = "I'm not able to do that yet.I don't have that information."
    streamed("on a Telugu call both come out in Telugu, spaced", raw, "te", f"{CANNOT_DO['te']} {NO_INFO['te']}")
    for code in SIX[1:]:
        streamed(f"{code}: swapped", raw, code, f"{CANNOT_DO[code]} {NO_INFO[code]}")
    streamed("an English caller keeps English, now spaced", raw, "en",
             "I'm not able to do that yet. I don't have that information.")
    check("the swap is reported", spoken(raw, "te", 5)[1] == ["I'm not able to do that yet.",
                                                             "I don't have that information."])
    streamed("curly apostrophe, one line", "I don’t have that information.", "kn", NO_INFO["kn"])
    streamed("then the rest of the reply", "I don't have that information. Anything else?", "ml",
             f"{NO_INFO['ml']} Anything else?")
    streamed("the loop Groq produced in a replay is said once", raw * 2, "te", f"{CANNOT_DO['te']} {NO_INFO['te']}")
    streamed("the line in both languages is said once", f"{NO_INFO['te']} I don't have that information.",
             "te", NO_INFO["te"])
    streamed("a longer sentence that only starts like it is left alone",
             "I don't have that information about parking.", "te", "I don't have that information about parking.")

    print("\nspaces go between sentences, and nowhere else")
    streamed("Telugu glued to Telugu", "నా దగ్గర ఆ సమాచారం లేదు.మరేదైనా సహాయం కావాలా?", "te",
             "నా దగ్గర ఆ సమాచారం లేదు. మరేదైనా సహాయం కావాలా?")
    streamed("after a question mark", "చెప్పగలరా?మేము ఉన్నాం.", "te", "చెప్పగలరా? మేము ఉన్నాం.")
    for kept in ("Visit nexavoice.tech today.", "He did a B.Tech in Hyderabad.", "Ask for Dr.Reddy there.",
                 "It is 6.30 now."):
        streamed(f"untouched: {kept}", kept, "te", kept)

    print("\nKannada and Malayalam")
    for code, sentence, hang_up in (("kn", "ನನಗೆ ಎರಡು ಬೆಡ್‌ರೂಮ್ ಫ್ಲಾಟ್ ಬೆಲೆ ತಿಳಿಸಿ", "ಕಾಲ್ ಕಟ್ ಮಾಡಿ"),
                                    ("ml", "എനിക്ക് രണ്ട് ബെഡ്റൂം ഫ്ലാറ്റിന്റെ വില പറയാമോ", "കോൾ കട്ട് ചെയ്യൂ")):
        check(f"{code}: a full sentence switches the call (FOLLOW_CALLER=on)",
              LanguageTracker(follow=True).observe(f"{code}-IN", sentence) == code)
        check(f"{code}: and is asked for by name otherwise", LanguageTracker(follow=False).observe(
            "en-IN", f"Can you speak in {LANGUAGE_NAMES[code]}?") == code)
        check(f"{code}: its reply is spoken in it", voice_language(sentence, "en") == code)
        match = detect_exit_intent(hang_up)
        check(f"{code}: its hang-up is heard", match is not None, match)
        check(f"{code}: and gets its goodbye", pick_language(code, match.language if match else "") == code)
    # 18 Dec 2026, 09:44 and 14:26: "ఇంకా ఏదైనా అడగదా?" ("does it ask anything else?"); the caller corrected it.
    check("Telugu fix: 'ఇంకా ఏదైనా అడగదా?' becomes 'would you like to ask anything else?'",
          fix_telugu("సరే అండి. ఇంకా ఏదైనా అడగదా?") == "సరే అండి. ఇంకా ఏదైనా అడగాలనుకుంటున్నారా?",
          fix_telugu("సరే అండి. ఇంకా ఏదైనా అడగదా?"))
    check("Telugu fix: whole words only, and other text unchanged",
          fix_telugu("అడగదామా అండి?") == "అడగదామా అండి?" and fix_telugu("Anything else?") == "Anything else?"
          and fix_telugu("మా team call చేస్తారు.") == "మా team call చేస్తారు.")
    check("a Telugu 'this phone is mine' does not hang up", detect_exit_intent("ఈ phone ఇది నాది కాదు") is None)

    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
