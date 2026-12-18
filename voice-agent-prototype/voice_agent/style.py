"""How the agent talks on the phone in each language: a style note, two example replies and
the fixed lines. A request carries only the language the caller is speaking.

Every line here that is not English NEEDS NATIVE-SPEAKER REVIEW.

The fixed lines are per language because the model copies them. The prompts used to list an
English example first for "I'm not able to do that yet." and "I don't have that
information.", and on a real Telugu call on 4 Dec it said both, in English, glued together.
Replaying that turn: English only in 6 of 10 runs, and 0 of 10 with the "- English:" lines
taken out.
"""

import os
import re

LANGUAGE_NAMES = {"en": "English", "hi": "Hindi", "te": "Telugu", "ta": "Tamil",
                  "kn": "Kannada", "ml": "Malayalam"}

# Needs native-speaker review (all but English).
STYLE_NOTES = {
    "en": "Plain, warm Indian English, the way a helpful local receptionist talks.\n"
          "Short everyday words and contractions: \"sure\", \"okay\", \"no problem\".\n"
          "No office-letter phrases such as \"kindly\", \"regarding\" or \"I would like to inform you\".",
    "hi": "Everyday spoken Hindustani, always \"आप\", with a friendly \"जी\".\n"
          "Avoid Sanskritised words: say \"लेकिन\" not \"परंतु\", \"मदद\" or \"help\" not \"सहायता\", "
          "\"price\" not \"मूल्य\".\n"
          "You speak as a woman: \"मैं बताती हूँ\".",
    "te": "Spoken Telugu, always \"మీరు\", with a polite \"అండి\".\n"
          "Avoid grantha and Sanskrit-heavy words: say \"price\" not \"మూల్యం\", \"help\" not \"సహాయం\", "
          "\"details\" not \"వివరములు\".\n"
          "Spoken verb forms: \"చెప్తాను\", \"కావాలా\", not \"తెలియజేస్తాను\".\n"
          "Ask the way people talk: \"ఇంటి కోసమా, లేదా business కోసమా?\" (\"or\" is \"లేదా\", never \"కాదా\"); "
          "\"Ravi అండి, కరెక్టేనా?\" not \"అంటే సరైనదా?\"; \"ఎప్పుడు call చేయమంటారు?\" not "
          "\"ఎప్పుడు call చేయమని కోరుకుంటున్నారు?\".",
    "ta": "Spoken Tamil, always \"நீங்க\" (neenga), with a polite \"ங்க\".\n"
          "Colloquial verb endings: \"இருக்கு\" (irukku), \"பண்ணலாம்\" (pannalaam), \"சொல்றேன்\".\n"
          "Never literary forms such as \"இருக்கிறது\", \"விரும்புகிறீர்களா\" or \"வழங்க முடியும்\".",
    "kn": "Spoken Kannada, always \"ನೀವು\" (neevu), polite and friendly.\n"
          "Everyday spoken forms: \"ಹೇಳ್ತೀನಿ\", \"ಬೇಕಾ\", \"ಇದೆ\".\n"
          "Avoid the formal written style, such as \"ತಿಳಿಸಲು ಬಯಸುತ್ತೇನೆ\".",
    "ml": "Spoken Malayalam, always \"നിങ്ങൾ\" (ningal), polite and friendly.\n"
          "Everyday spoken forms: \"പറയാം\", \"വേണോ\", \"ഉണ്ട്\".\n"
          "Avoid the formal written style, such as \"അറിയിക്കുവാൻ ആഗ്രഹിക്കുന്നു\".",
}

# Needs native-speaker review. (greeting, the one time the agent asks where the caller is).
# No prices or other figures here: the model would repeat them as facts. The second line uses
# the English word "city" on purpose: voice_agent/location.py recognises the question by it.
EXAMPLES = {
    "en": ("Hi, this is Trana. Tell me, how can I help?",
           "Sure. Which city are you in?"),
    "hi": ("नमस्ते जी, मैं Trana बोल रही हूँ। बताइए, क्या help करूँ?",
           "जी ज़रूर। आप किस city में हैं?"),
    "te": ("నమస్తే అండి, నేను Trana. చెప్పండి, ఏం help కావాలి?",
           "తప్పకుండా అండి. మీరు ఏ city లో ఉన్నారు?"),
    "ta": ("வணக்கம்ங்க, நான் Trana பேசுறேன். சொல்லுங்க, என்ன help வேணும்?",
           "கண்டிப்பாங்க. நீங்க எந்த city-ல இருக்கீங்க?"),
    "kn": ("ನಮಸ್ಕಾರ, ನಾನು Trana. ಹೇಳಿ, ಏನು help ಬೇಕು?",
           "ಖಂಡಿತ. ನೀವು ಯಾವ city ಅಲ್ಲಿ ಇದ್ದೀರಾ?"),
    "ml": ("നമസ്കാരം, ഞാൻ Trana ആണ്. പറയൂ, എന്ത് help വേണം?",
           "തീർച്ചയായും. നിങ്ങൾ ഏത് city-ലാണ് ഉള്ളത്?"),
}

# The fixed lines. Needs native-speaker review (all but English).
CANNOT_DO = {
    "en": "I'm not able to do that yet.",
    "hi": "मैं अभी यह नहीं कर सकती।",
    "te": "అది నేను ఇంకా చేయలేను అండి.",
    "ta": "அது இப்போ என்னால பண்ண முடியாதுங்க.",
    "kn": "ಸಾರಿ, ಅದು ನನಗೆ ಇನ್ನೂ ಮಾಡೋಕೆ ಆಗಲ್ಲ.",
    "ml": "ക്ഷമിക്കണം, അത് എനിക്ക് ഇപ്പോൾ ചെയ്യാൻ പറ്റില്ല.",
}
NO_INFO = {
    "en": "I don't have that information.",
    "hi": "मेरे पास यह जानकारी नहीं है।",
    "te": "నా దగ్గర ఆ సమాచారం లేదు.",
    "ta": "என்கிட்ட அந்த information இல்லைங்க.",
    "kn": "ಆ information ನನ್ನ ಹತ್ರ ಇಲ್ಲ.",
    "ml": "ആ information എന്റെ കയ്യിൽ ഇല്ല.",
}
# Spoken from a cached clip when the caller goes quiet. English is the employee's own
# nudge_text. Needs native-speaker review. Rerun generate_goodbyes.py after changing one.
NUDGE_TEXTS = {
    "hi": "आप line पर हैं? बताइए, क्या help करूँ?",
    "te": "Line లో ఉన్నారా అండి? చెప్పండి, ఏం help కావాలి?",
    "ta": "Line-ல இருக்கீங்களா? சொல்லுங்க, என்ன help வேணும்?",
    "kn": "Line ನಲ್ಲಿ ಇದ್ದೀರಾ? ಹೇಳಿ, ಏನು help ಬೇಕು?",
    "ml": "Line-ൽ ഉണ്ടോ? പറയൂ, എന്ത് help വേണം?",
}
# The barge-in watchdog (exotel_app.LoopbackCall.rescue), when the agent has been stuck after
# the caller talked over it: the first time it asks them to say it again, the second time in a
# call it asks them to call back and ends the call. Spoken through the live TTS, not from clips.
# Needs native-speaker review (all but English).
SAY_AGAIN = {
    "en": "Sorry, could you say that again?",
    "hi": "Sorry, क्या आप एक बार फिर से बोलेंगे?",
    "te": "Sorry అండి, మళ్ళీ ఒకసారి చెప్తారా?",
    "ta": "Sorry, இன்னொரு தடவை சொல்லுங்களேன்?",
    "kn": "Sorry, ಇನ್ನೊಮ್ಮೆ ಹೇಳ್ತೀರಾ?",
    "ml": "Sorry, ഒന്നുകൂടി പറയാമോ?",
}
# When the question guard (voice_agent/questions.py) has cut every question out of a reply:
# the caller must not be left with nothing to answer, and must not be asked to say again what
# they said clearly (the 9 Dec 21:05 call: "అవును" to "is the name right?", then "Sorry అండి,
# మళ్ళీ ఒకసారి చెప్తారా?", and the caller gave their name a third time). The word that opens the
# line is said only when nothing else of the reply is left. Needs native-speaker review (all
# but English).
MOVE_ON = {
    "en": ("Okay.", "Is there anything else you'd like to know?"),
    "hi": ("ठीक है जी।", "और कुछ जानना है?"),
    "te": ("సరే అండి.", "ఇంకా ఏమైనా తెలుసుకోవాలా?"),
    "ta": ("சரிங்க.", "வேற ஏதாவது தெரிஞ்சுக்கணுமா?"),
    "kn": ("ಸರಿ.", "ಇನ್ನೇನಾದ್ರೂ ತಿಳ್ಕೋಬೇಕಾ?"),
    "ml": ("ശരി.", "വേറെ എന്തെങ്കിലും അറിയണോ?"),
}
CALL_BACK = {
    "en": "Sorry, we're having trouble. Please call back in a minute.",
    "hi": "Sorry, हमें कुछ दिक्कत हो रही है। एक minute बाद फिर से call कीजिए।",
    "te": "Sorry అండి, మాకు కొంచెం problem వస్తోంది. ఒక minute తర్వాత మళ్ళీ call చేయండి.",
    "ta": "Sorry, எங்களுக்கு கொஞ்சம் problem இருக்கு. ஒரு minute கழிச்சு மறுபடியும் call பண்ணுங்க.",
    "kn": "Sorry, ನಮಗೆ ಸ್ವಲ್ಪ problem ಆಗ್ತಿದೆ. ಒಂದು minute ಆದ್ಮೇಲೆ ಮತ್ತೆ call ಮಾಡಿ.",
    "ml": "Sorry, ഞങ്ങൾക്ക് ചെറിയൊരു problem ഉണ്ട്. ഒരു minute കഴിഞ്ഞ് വീണ്ടും call ചെയ്യൂ.",
}
# The busy line (CREDITS=1, voice_agent/routing.py): what a caller hears when the business has no
# credit left, before the call ends; their number goes to Leads as "Missed – no credit", for the
# owner to call back. A recorded clip in the employee's own voice (generate_goodbyes.py --busy),
# never the live TTS: nothing is paid for on such a call. Needs native-speaker review (all but English).
BUSY = {
    "en": "Sorry, we're busy right now. We'll call you back shortly.",
    "hi": "Sorry, अभी हम busy हैं। हम आपको जल्दी call back करेंगे।",
    "te": "Sorry అండి, ఇప్పుడు మేము busy గా ఉన్నాము. మేమే మీకు త్వరలో call back చేస్తాము.",
    "ta": "Sorry, இப்போ நாங்க busy-ஆ இருக்கோம். உங்களுக்கு சீக்கிரம் call back பண்றோம்.",
    "kn": "Sorry, ಈಗ ನಾವು busy ಆಗಿದ್ದೀವಿ. ನಿಮಗೆ ಬೇಗ call back ಮಾಡ್ತೀವಿ.",
    "ml": "Sorry, ഇപ്പോൾ ഞങ്ങൾ busy ആണ്. ഉടനെ ഞങ്ങൾ നിങ്ങളെ call back ചെയ്യാം.",
}
# The closed line (voice_agent/routing.py, Picked.closed): what a caller hears when the number's
# employee is paused, the number has no live employee, or who answers it cannot be found. Never
# another business's employee (17 Dec 2026: a paused number was answered by the server's own
# solar employee). A recorded clip (generate_goodbyes.py --missing), never the live TTS; nothing is
# paid for on such a call, and nobody is promised a call back. Needs native-speaker review (all but English).
CLOSED = {
    "en": "Sorry, we can't take your call right now. Please call again later.",
    "hi": "Sorry, अभी हम आपकी call नहीं ले सकते। थोड़ी देर बाद फिर से call कीजिए।",
    "te": "Sorry అండి, ఇప్పుడు మేము మీ call తీసుకోలేము. కొంచెం సేపటి తర్వాత మళ్ళీ call చేయండి.",
    "ta": "Sorry, இப்போ உங்க call-ஐ எடுக்க முடியல. கொஞ்ச நேரம் கழிச்சு மறுபடியும் call பண்ணுங்க.",
    "kn": "Sorry, ಈಗ ನಿಮ್ಮ call ತಗೊಳ್ಳೋಕೆ ಆಗ್ತಿಲ್ಲ. ಸ್ವಲ್ಪ ಹೊತ್ತು ಆದ್ಮೇಲೆ ಮತ್ತೆ call ಮಾಡಿ.",
    "ml": "Sorry, ഇപ്പോൾ നിങ്ങളുടെ call എടുക്കാൻ പറ്റില്ല. കുറച്ച് കഴിഞ്ഞ് വീണ്ടും call ചെയ്യൂ.",
}
# Web search (voice_agent/search.py). Spoken through the live TTS, not from clips: the filler
# while a search runs, and the line for a search that failed or took too long. Needs
# native-speaker review (all but English).
SEARCH_FILLER = {
    "en": "One moment, let me check.",
    "hi": "एक second, मैं check करती हूँ।",
    "te": "ఒక్క నిమిషం అండి, check చేస్తాను.",
    "ta": "ஒரு நிமிஷம்ங்க, check பண்றேன்.",
    "kn": "ಒಂದು ನಿಮಿಷ, check ಮಾಡ್ತೀನಿ.",
    "ml": "ഒരു മിനിറ്റ്, ഞാൻ check ചെയ്യാം.",
}
SEARCH_FAILED = {
    "en": "Sorry, I couldn't check that just now.",
    "hi": "Sorry, मैं अभी यह check नहीं कर पाई।",
    "te": "Sorry అండి, ఇప్పుడు అది check చేయలేకపోయాను.",
    "ta": "Sorry ங்க, இப்போ அதை check பண்ண முடியல.",
    "kn": "Sorry, ಈಗ ಅದನ್ನ check ಮಾಡೋಕೆ ಆಗ್ಲಿಲ್ಲ.",
    "ml": "Sorry, ഇപ്പോൾ അത് check ചെയ്യാൻ പറ്റിയില്ല.",
}


# What each of Trana's two examples shows, as the note labels it.
EXAMPLE_LABELS = ("Greeting", "Weather asked, city not known yet")


def spoken_examples_on() -> bool:
    """SPOKEN_EXAMPLES: show the model a template's sample exchanges in the caller's language
    (on unless "off"; off is the note as it was before 10 Dec 2026)."""
    return (os.getenv("SPOKEN_EXAMPLES") or "on").strip().lower() not in ("off", "0", "no", "false")


def language_note(language: str, examples: dict[str, tuple[tuple[str, str], ...]] | None = None,
                  refusal: bool = True, extra: str = "", lines: tuple[tuple[str, str], ...] = (),
                  conversation: tuple[tuple[str, str], ...] = ()) -> str:
    """The style note, refusal line and examples for `language`; "" if there are none.

    `examples` is an employee's own (label, line) pairs per language; without them, Trana's.
    The examples name the agent, so another employee must not be shown Trana's.
    `refusal=False` leaves out the refusal line, for an employee whose own prompt says what
    to answer instead (the solar line: "the team calls back"). `extra` is an employee's own
    lines for this language, after the shared ones (the solar line's Telugu: no "మరియు").
    `lines` are an employee's exact lines in this language, (label, line) pairs: what to say
    where its prompt quotes a line in English. `conversation` is a sample call in this
    language, (caller, reply) pairs, for the way people talk: the model copies its tone (10
    Dec 2026: the solar line's Telugu read like a form, "మీ పేరు ఏమిటి?").
    """
    if language not in STYLE_NOTES:
        return ""
    name = LANGUAGE_NAMES[language]
    if examples is None:
        pairs = tuple(zip(EXAMPLE_LABELS, EXAMPLES[language]))
    else:
        pairs = tuple(examples.get(language) or ())
    numbers = "" if language == "en" else (
        f"Say prices, amounts, times and day names in English, such as \"lakh\", \"eleven "
        f"thirty\" and \"Sunday\": never translate a number or a day into {name}.\n")
    shown = ("Two examples of the tone only. Take every fact from the facts given, never from these:\n"
             + "\n".join(f"- {label}: \"{line}\"" for label, line in pairs)) if pairs else ""
    refuse = (f"Your refusal line, only for a request to do something such as book, send, call or "
              f"remind: \"{CANNOT_DO[language]}\" A question about a price, phone number, place or time "
              f"is not such a request: just answer it.\n") if refusal else ""
    own = f"{extra.strip()}\n" if extra.strip() else ""
    exact = (f"EXACT LINES IN {name.upper()}. Where a rule quotes a line in English, say this {name} line "
             f"instead, word for word; <place> is the place the caller named:\n"
             + "".join(f"- {label}: \"{line}\"\n" for label, line in lines)) if lines else ""
    sample = (f"\nA CALL IN {name.upper()}, for the way people talk: short replies, everyday words, one question "
              f"at a time. Copy the wording and the length; never the facts, names, places or times:\n"
              + "\n".join(f"Caller: {caller}\nYou: {reply}" for caller, reply in conversation)) if conversation else ""
    return (f"HOW TO SOUND IN {name.upper()}\n{STYLE_NOTES[language]}\n{own}{exact}{numbers}{refuse}"
            f"{shown}{sample}").rstrip("\n")


def english_fallbacks(language: str) -> dict[str, str]:
    """English fixed lines -> the same line in `language`, for the reply filter to swap if the
    model says one in English anyway. Empty for an English caller."""
    if language == "en" or language not in CANNOT_DO:
        return {}
    cannot, unknown = CANNOT_DO[language], NO_INFO[language]
    return {CANNOT_DO["en"]: cannot, "I am not able to do that yet.": cannot,
            NO_INFO["en"]: unknown, "I do not have that information.": unknown}


# Telugu the model gets wrong, put right in every reply before it is spoken. "ఇంకా ఏదైనా అడగదా?"
# ("does it ask anything else?") came on the 18 Dec 2026 09:44 and 14:26 calls, and the caller corrected
# it: "అడగదా కాదు అడగాలా?". Meant: "would you like to ask anything else?". Whole words only: Telugu
# letters on either side make it part of another word. NATIVE REVIEW of any new line here.
_TELUGU = "\u0C00-\u0C7F"
TELUGU_FIXES = (
    (re.compile(f"(?<![{_TELUGU}])అడగదా(?![{_TELUGU}])"), "అడగాలనుకుంటున్నారా"),
)


def fix_telugu(text: str) -> str:
    """`text` with the Telugu mistakes of TELUGU_FIXES put right; unchanged when it has none."""
    if not text or not any("\u0C00" <= ch <= "\u0C7F" for ch in text):
        return text
    for pattern, right in TELUGU_FIXES:
        text = pattern.sub(right, text)
    return text
