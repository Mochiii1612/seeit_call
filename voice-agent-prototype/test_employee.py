"""Standalone check for voice_agent/employee.py and the voice in tts_backend.py. No network needed.

    python test_employee.py

The default employee must be exactly what the agent used before EmployeeConfig existed (same
system prompt, greeting, nudge, voice, languages and fact store), and an employee's own voice
and languages must win over .env's. Settings are built here with dummy keys; .env is not read.
"""

import re
import sys

from voice_agent.config import Settings
from voice_agent.employee import (GREETING_TEXT, NUDGE_TEXT, PHONE_STYLE, SEARCH_RULES, EmployeeConfig,
                                  default_employee)
from voice_agent.facts import default_store
from voice_agent.goodbye import ASSET_DIR
from voice_agent.language import SUPPORTED, LanguageTracker, voice_language
from voice_agent.llm import PHONE_SYSTEM_PROMPT, SYSTEM_PROMPT
from voice_agent.tts import DEFAULT_VOICE_ID
from voice_agent.tts_backend import VoiceConfig, make_tts, voice_from

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def settings(backend: str = "sarvam", **voice) -> Settings:
    return Settings(sarvam_api_key="sarvam-test", groq_api_key="groq-test", cartesia_api_key="cartesia-test",
                    tts_backend=backend, **voice)


def main() -> None:
    print("the default employee is what the agent used before")
    s = settings("sarvam", sarvam_tts_speaker="priya", sarvam_tts_pace=1.0, sarvam_tts_pauses="tight")
    e = default_employee(s)
    check("system prompt = phone base prompt + phone brief", e.system_prompt == PHONE_SYSTEM_PROMPT + PHONE_STYLE)
    check("it still says its name is Trana", "Your name is Trana." in e.system_prompt)
    check("and introduces itself as an agentic AI calling assistant from Trana",
          "an agentic AI calling assistant from Trana" in e.system_prompt)
    check("a normal conversation, not a sales call",
          "It is not a sales call. Never promote Trana and never bring it up yourself." in e.system_prompt)
    check("Trana explained only when asked, only from its facts",
          "Only when the caller asks about Trana" in e.system_prompt
          and "using only the Trana facts" in e.system_prompt)
    check("asks for the city once, only when it matters, and accepts a no",
          "ask once, politely, which city they are in" in e.system_prompt
          and "If they would rather not say, that is fine" in e.system_prompt)
    check("never claims nothing is saved: calls may be recorded to improve the service",
          not re.search(r"nothing[^.]*is saved", e.system_prompt.replace("Never say that nothing is saved", ""))
          and "say that calls may be recorded to improve the service" in e.system_prompt)
    check("the desk prompt makes no claim either way, and says nothing about calls being recorded",
          "is saved" not in SYSTEM_PROMPT and "recorded" not in SYSTEM_PROMPT)
    check("nothing left from the real-estate agent",
          not re.search(r"\b(trana\s+homes|flats?|site visits?|hyderabad|emi|bhk)\b", e.system_prompt.lower()),
          re.findall(r"\b(trana\s+homes|flats?|site visits?|hyderabad|emi|bhk)\b", e.system_prompt.lower()))
    check("no search key: no search rules, and the base prompt still says there is no live data",
          SEARCH_RULES not in e.system_prompt and "No live or current data" in e.system_prompt)
    searching = default_employee(settings("sarvam", tavily_api_key="tavily-test"))
    check("with a search key the search rules are added, after the phone brief",
          searching.system_prompt == PHONE_SYSTEM_PROMPT + PHONE_STYLE + SEARCH_RULES)
    check("and they keep search away from chit-chat, the time and Trana",
          "Never use it for chit-chat, general knowledge, the time or date, or questions about Trana"
          in SEARCH_RULES.replace("\n", " "))
    check("the phone knows it is told the time every turn",
          "they are given to you on every turn" in e.system_prompt)
    check("greeting and nudge lines unchanged",
          (e.greeting_text, e.nudge_text) == (GREETING_TEXT, NUDGE_TEXT)
          and GREETING_TEXT == "Hello, this is Trana. How can I help you today?")
    check("Bulbul's clips come from assets/sarvam/",
          (e.greeting_clip, e.nudge_clip) == (ASSET_DIR / "sarvam" / "phone_greeting.wav",
                                              ASSET_DIR / "sarvam" / "phone_nudge.wav"), (e.greeting_clip, e.nudge_clip))
    check("and they exist", e.greeting_clip.exists() and e.nudge_clip.exists())
    check("Cartesia's greeting comes from assets/",
          default_employee(settings("cartesia")).greeting_clip == ASSET_DIR / "phone_greeting.wav")
    check("languages are the supported six", e.languages == SUPPORTED == ("en", "hi", "te", "ta", "kn", "ml"))
    check("facts are the very store the dashboard edits", e.facts is default_store())
    check("voice mirrors .env's", e.voice == VoiceConfig("sarvam", "priya", 1.0, None, "tight"), e.voice)

    print("\nthe employee's voice reaches the TTS")
    check("no voice given: the TTS is .env's, as before",
          make_tts(s).label == make_tts(s, voice=voice_from(s)).label, make_tts(s).label)
    own = make_tts(s, voice=VoiceConfig("sarvam", speaker="neha", pace=0.9, pauses="natural"))
    check("an employee's own Bulbul voice wins over .env's",
          "speaker neha pace 0.9" in own.label and "natural pauses" in own.label, own.label)
    check("API keys still come from the platform settings", own._api_key == "sarvam-test")
    check("Cartesia with no voice id: the default voice",
          DEFAULT_VOICE_ID[:8] in make_tts(s, voice=VoiceConfig("cartesia")).label)
    check("Cartesia with the employee's voice id",
          "abcdef12" in make_tts(s, voice=VoiceConfig("cartesia", cartesia_voice_id="abcdef12-0000")).label)

    print("\nthe employee's languages decide what counts")
    long_telugu = "నాకు రెండు బెడ్రూమ్ ఫ్లాట్ ధర చెప్పండి దయచేసి"
    check("by default a Telugu caller doesn't move an English call (28 Dec: only asking does)",
          LanguageTracker(follow=False).observe("te-IN", long_telugu) == "en")
    check("with FOLLOW_CALLER=on a Telugu caller switches the call to Telugu",
          LanguageTracker(follow=True).observe("te-IN", long_telugu) == "te")
    english_hindi = LanguageTracker(supported=("en", "hi"), follow=True)
    check("an English/Hindi-only employee ignores the Telugu label",
          english_hindi.observe("te-IN", long_telugu) == "en" and english_hindi.ignored == [("te", long_telugu)])
    check("a Tamil reply is spoken in Tamil by default", voice_language("சரி, சொல்லுங்க", "te") == "ta")
    check("but not by an employee without Tamil",
          voice_language("சரி, சொல்லுங்க", "te", ("en", "te")) == "te")

    print("\nit is a plain value")
    check("frozen: a call cannot change its employee",
          _raises(lambda: setattr(e, "greeting_text", "changed")))
    check("EmployeeConfig is exported", EmployeeConfig is type(e))
    check("Trana has no areas, so no keyterms", e.stt_keyterms == ())

    print("\nkeyterms for Sarvam (the areas an employee serves)")
    import json as _json
    from urllib.parse import parse_qs, urlencode
    from voice_agent.stt import MAX_KEYTERM_CHARS, MAX_KEYTERMS, SarvamSTT, keyterm_list
    terms = keyterm_list([" Old  Town ", "old town", "", "x" * 100] + [f"Area {n}" for n in range(60)])
    check("tidied, each once (case aside), blanks dropped, cut to 64 characters, at most 50",
          terms[0] == "Old Town" and terms.count("Old Town") == 1 and len(terms[1]) == MAX_KEYTERM_CHARS
          and len(terms) == MAX_KEYTERMS and "" not in terms, terms[:3])
    stt = SarvamSTT("key", sample_rate=8000, keyterms=("Old Town", "వేదాయపాలెం"))
    sent = parse_qs(urlencode(stt._params))["keyterms"][0]
    check("sent in the URL as one JSON array, Indian scripts as they are",
          _json.loads(sent) == ["Old Town", "వేదాయపాలెం"] and "వేదాయపాలెం" in sent, sent)
    check("none: no keyterms parameter at all (the session as before)",
          "keyterms" not in SarvamSTT("key", sample_rate=8000)._params)
    check("keyterms on saaras:v3-realtime are refused here, as Sarvam would",
          _raises(lambda: SarvamSTT("key", model="saaras:v3-realtime", keyterms=("Old Town",))))

    print("\nthe business's name is a keyterm too (10 Dec: 'Power Astra' in Telugu was heard as 'forest')")
    from voice_agent.stt import keyterms_for
    check("'Power Astra Solar': the name, then its short form, then the areas",
          keyterms_for("Power Astra Solar", ["Nellore", "nellore"]) == ["Power Astra Solar", "Power Astra", "Nellore"],
          keyterms_for("Power Astra Solar", ["Nellore"]))
    check("'Tata Power Solar Pvt Ltd': the trade words at its end come off ('Power' is kept)",
          keyterms_for("Tata Power Solar Pvt Ltd", ()) == ["Tata Power Solar Pvt Ltd", "Tata Power"])
    check("'Sun Solar': no short form ('Sun' alone is too short to be a name)",
          keyterms_for("Sun Solar", ()) == ["Sun Solar"])
    check("no business name: the areas only, as before", keyterms_for("", ["Old Town"]) == ["Old Town"])

    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


def _raises(action) -> bool:
    try:
        action()
    except Exception:
        return True
    return False


if __name__ == "__main__":
    main()
