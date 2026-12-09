"""Standalone check for exit-intent detection.

    python test_exit_intent.py            # run the table
    python test_exit_intent.py "some text" # check one phrase

The cases marked "live" are real transcripts from a recorded session, including
the two where the user tried to hang up and the agent talked instead.
"""

import sys

from voice_agent.exit_intent import detect_exit_intent

# (transcript, should_end_call, note)
CASES: list[tuple[str, bool, str]] = [
    # --- real transcripts where the user tried to hang up -------------------
    ("Okay. Cut the call.", True, "live: agent replied instead of ending"),
    ("Stop stop the call cut the call.", True, "live: user's 2nd attempt"),
    # --- real codemix STT output for spoken hang-ups ------------------------
    # Loanwords come back in Latin script. The Hindi one matched nothing before.
    ("ठीक है अब call काट दो।", True, "live STT of 'अब कॉल काट दो'"),
    ("సరే ఇక call cut చెయ్యి.", True, "live STT of 'ఇక కాల్ కట్ చేయి'"),
    # First real phone call through Exotel: "call" in Latin, "cut" in Telugu script. Missed,
    # and the LLM then said goodbye without ending the call. Fixed by folding loanwords.
    ("call కట్ చేసేయ్.", True, "phone call 19 Sep: mixed-script loanwords"),
    ("కాల్ కట్ చేసేయ్", True, "same, all Telugu script"),
    ("कॉल कट कर दो", True, "Hindi, loanwords in Devanagari"),
    ("फोन कट करो", True, "Hindi, 'phone' in Devanagari"),
    # --- real transcripts that must NOT end the call ------------------------
    ("Yeah hello can you hear me Can you speak in Telugu", False, "live"),
    ("నీ వల్ల ఏమవుద్ది like reminderలు set చేయగలుగుతావా like ఇప్పుడు నాకు ఒక "
     "6 o'clockకి నువ్వు call చేయగలుగుతావా?", False, "live: codemix, contains 'call'"),
    ("నాకు ఈరోజు సాయంత్రం 6 o'clock-కి.", False, "live"),
    ("అవును తెలుగులో నువ్వు ఏం చేయగలుగుతావు?", False, "live"),
    ("మీ voice కొంచెం break అవుతుంది clear గా మాట్లాడగలుగుతావా?", False, "phone call 19 Sep"),
    ("నిన్ను ఎవరు తయారు చేశారు? మీ వెనక ఎవరున్నారు? నిన్ను ఎవరు power చేస్తున్నారు?", False,
     "phone call 19 Sep"),
    ("Can you call me tomorrow?", False, "'call' alone must not end it"),
    ("hair cut ki velthanu", False, "'cut' alone must not end it"),
    # --- English -----------------------------------------------------------
    ("cut the call", True, "strong"),
    ("please hang up", True, "strong"),
    ("end the call now", True, "strong"),
    ("stop", True, "weak, alone"),
    ("bye", True, "weak, alone"),
    ("don't stop", True, "weak, short -- known limitation"),
    ("stop by the shop on your way home", False, "weak word in a long sentence"),
    ("I had to stop at the bank before the meeting", False, "weak word, long"),
    ("do not stop the music please", False, "weak word, long"),
    # --- Hindi -------------------------------------------------------------
    ("कॉल काटो", True, "strong, devanagari"),
    ("बंद करो", True, "strong, devanagari"),
    ("band karo", True, "strong, romanized"),
    ("call band kar do", True, "strong, romanized"),
    ("बस", True, "weak, alone"),
    ("बस थोड़ा और रुको मैं आ रहा हूँ", False, "weak words inside a long sentence"),
    ("मुझे कल Hyderabad जाना है", False, "ordinary codemix"),
    ("कल मुझे call करना, meeting के बाद", False, "'call' in ordinary codemix"),
    ("पिछली बार किसने call काटी थी?", False, "question; matched 'call काटो' when vowel signs were stripped"),
    ("कल मेरा call कटा था", False, "'my call dropped', a statement"),
    ("मुझे call काटना नहीं है", False, "different verb form, not the command"),
    # --- Telugu ------------------------------------------------------------
    ("ఆపేయ్", True, "strong, telugu script"),
    ("కాల్ కట్ చేయి", True, "strong, telugu script"),
    ("aapev", True, "strong, romanized -- as you spelled it"),
    ("call cut cheyi", True, "strong, romanized"),
    ("కట్ చేసి.", True, "live STT 9 Dec 21:50: the caller said only this, and the agent asked what cut means"),
    ("call కట్ చేసి", True, "weak, short: call, cut it"),
    ("cut chesi", True, "weak, romanized"),
    ("current కట్ చేసి రెండు గంటలు అయింది", False, "a power cut, not a hang-up"),
    ("మా దగ్గర current కట్ చేసి ఇస్తారు ఎప్పుడూ", False, "power cuts, a long sentence"),
    ("సరే అండి కట్ చేసేయండి", True, "strong, a command"),
    ("ok cut chesey", True, "strong, romanized command"),
    ("cut చేసేయ్", True, "strong, mixed script"),
    ("ఆపు", True, "weak, alone"),
    ("చాలు", True, "weak, alone"),
    ("ఈ పని ఆపు అని నేను చెప్పలేదు కదా", False, "weak word inside a long sentence"),
    # --- Tamil (phone call, 20 Sep) -----------------------------------------
    ("Okay call cut பண்றீங்களா?", True, "phone call 20 Sep: Tamil hang-up"),
    ("கால் கட் பண்ணுங்க", True, "Tamil script"),
    ("call cut பண்ணு", True, "Tamil, loanwords in Latin"),
    ("சரி போனை வைங்க", True, "'put the phone down'"),
    ("phone vai", True, "romanized"),
    ("வச்சிடுங்க", True, "weak, said alone"),
    ("உனக்கு தல பற்றி விஜய் தெரியுமா?", False, "phone call 20 Sep"),
    ("Vijay Thalapathy great-ஆ இல்லனா Rajinikanth superstar Rajinikanth great-ஆ Tamil Nadu-ல?",
     False, "phone call 20 Sep"),
    ("தமிழ்நாடுல யாருக்கு அதிகமா National Awards வந்துருச்சு?", False, "phone call 20 Sep"),
    ("அதை அங்கே வச்சிடு ப்ளீஸ் நான் அப்புறம் எடுக்கிறேன்", False, "'keep it there', not hang up"),
    ("நான் hair cut பண்ணணும்", False, "'haircut' must not end it"),
    # --- a goodbye that closes the utterance, however long (closing tier) ----
    ("ఏముందా ఏం చెప్పలేదు సమాధానం, okay bye.", True, "phone call 5 Dec: went to Groq instead"),
    ("Okay bye.", True, "closing"),
    ("Thank you so much for all the information, okay bye", True, "closing, a long sentence"),
    ("ok thanks bye", True, "closing"),
    ("అర్థమైంది, సరే అండి bye", True, "closing, Telugu with 'bye' in Latin"),
    ("సరే అండి బై", True, "closing, all Telugu script"),
    ("ठीक है समझ गया, ठीक है bye", True, "closing, Hindi"),
    ("acha theek hai, chalo bye", True, "closing, romanized Hindi"),
    ("சரி புரிஞ்சுது, சரி bye", True, "closing, Tamil"),
    ("ശരി മനസ്സിലായി, ശരി ബൈ", True, "closing, Malayalam"),
    ("I said okay bye to him and then he called me again", False, "'okay bye' not at the end"),
    ("Okay bye, but one more question about the price", False, "a goodbye that is not the end yet"),
    ("How do you say bye in Telugu?", False, "'bye' inside a question"),
    ("அந்த பை எங்கே வச்சீங்க சொல்லுங்க", False, "Tamil 'பை' is also 'bag'"),
    # --- edge cases --------------------------------------------------------
    ("", False, "empty"),
    ("   ", False, "whitespace"),
    ("I mean,", False, "live: filler"),
]


def main() -> None:
    if len(sys.argv) > 1:
        text = " ".join(sys.argv[1:])
        match = detect_exit_intent(text)
        print(f"{text!r}\n  -> {'END CALL: ' + repr(match.phrase) + f' ({match.tier})' if match else 'continue'}")
        return

    failures = 0
    for text, expected, note in CASES:
        match = detect_exit_intent(text)
        got = match is not None
        ok = got == expected
        failures += not ok
        detail = f"{match.phrase!r} ({match.tier})" if match else "-"
        shown = text if len(text) <= 46 else text[:45] + "…"
        print(f"  {'ok  ' if ok else 'FAIL'} {'END ' if got else 'cont'}  {shown:<47} {detail:<22} {note}")
    # Which goodbye plays depends on the matched phrase's language. A phrase made only of
    # loanwords ("call cut") must not claim one, or a Tamil caller hears the Telugu goodbye.
    print("\nlanguage of the match")
    for text, language in [("Okay call cut பண்றீங்களா?", ""), ("call కట్ చేసేయ్.", ""), ("கால் கட் பண்ணுங்க", "ta"),
                           ("call cut chey", "te"), ("cut the call", "en"), ("कॉल काट दो", "hi"),
                           ("సరే అండి bye", "te"), ("ok bye", "en"), ("sari bye", "")]:
        got = detect_exit_intent(text).language
        ok = got == language
        failures += not ok
        print(f"  {'ok  ' if ok else 'FAIL'} {text!r:36} -> {got or '(none: the call decides)'}")
    total = len(CASES) + 9
    print(f"\n{total - failures}/{total} passed")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
