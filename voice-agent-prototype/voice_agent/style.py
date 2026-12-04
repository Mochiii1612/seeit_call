"""How the agent talks on the phone in each language: a style note, two example replies and
the fixed lines. A request carries only the language the caller is speaking.

Every line here that is not English NEEDS NATIVE-SPEAKER REVIEW.

The fixed lines are per language because the model copies them. The prompts used to list an
English example first for "I'm not able to do that yet." and "I don't have that
information.", and on a real Telugu call on 4 Dec it said both, in English, glued together.
Replaying that turn: English only in 6 of 10 runs, and 0 of 10 with the "- English:" lines
taken out.
"""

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
          "Spoken verb forms: \"చెప్తాను\", \"కావాలా\", not \"తెలియజేస్తాను\".",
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

# Needs native-speaker review. (greeting, a price question when the flat is not yet named).
# No prices or other figures here: the model would repeat them as facts.
EXAMPLES = {
    "en": ("Hi, this is Trana. Tell me, how can I help?",
           "Sure. Is it a two bedroom flat you're looking at?"),
    "hi": ("नमस्ते जी, मैं Trana बोल रही हूँ। बताइए, क्या help करूँ?",
           "जी बिल्कुल। आप two bedroom flat देख रहे हैं?"),
    "te": ("నమస్తే అండి, నేను Trana. చెప్పండి, ఏం help కావాలి?",
           "తప్పకుండా అండి. మీరు two bedroom flat చూస్తున్నారా?"),
    "ta": ("வணக்கம்ங்க, நான் Trana பேசுறேன். சொல்லுங்க, என்ன help வேணும்?",
           "கண்டிப்பாங்க. நீங்க two bedroom flat பாக்குறீங்களா?"),
    "kn": ("ನಮಸ್ಕಾರ, ನಾನು Trana. ಹೇಳಿ, ಏನು help ಬೇಕು?",
           "ಖಂಡಿತ. ನೀವು two bedroom flat ನೋಡ್ತಿದ್ದೀರಾ?"),
    "ml": ("നമസ്കാരം, ഞാൻ Trana ആണ്. പറയൂ, എന്ത് help വേണം?",
           "തീർച്ചയായും. നിങ്ങൾ two bedroom flat ആണോ നോക്കുന്നത്?"),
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


def language_note(language: str) -> str:
    """The style note, refusal line and examples for `language`; "" if there are none."""
    if language not in STYLE_NOTES:
        return ""
    name = LANGUAGE_NAMES[language]
    greeting, price = EXAMPLES[language]
    numbers = "" if language == "en" else (
        f"Say prices, amounts and day names in English, such as \"lakh\" and \"Sunday\": never "
        f"translate a number or a day into {name}.\n")
    return (f"HOW TO SOUND IN {name.upper()}\n{STYLE_NOTES[language]}\n{numbers}"
            f"Your refusal line, only for a request to do something such as book, send, call or "
            f"remind: \"{CANNOT_DO[language]}\" A question about a price, phone number, place or time "
            f"is not such a request: just answer it.\n"
            f"Two examples of the tone only. Take every fact from the facts given, never from these:\n"
            f"- Greeting: \"{greeting}\"\n"
            f"- Price asked, flat not yet named: \"{price}\"")


def english_fallbacks(language: str) -> dict[str, str]:
    """English fixed lines -> the same line in `language`, for the reply filter to swap if the
    model says one in English anyway. Empty for an English caller."""
    if language == "en" or language not in CANNOT_DO:
        return {}
    cannot, unknown = CANNOT_DO[language], NO_INFO[language]
    return {CANNOT_DO["en"]: cannot, "I am not able to do that yet.": cannot,
            NO_INFO["en"]: unknown, "I do not have that information.": unknown}
