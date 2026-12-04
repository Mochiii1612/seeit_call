"""Standalone check for voice_agent/employee.py and the voice in tts_backend.py. No network needed.

    python test_employee.py

The default employee must be exactly what the agent used before EmployeeConfig existed (same
system prompt, greeting, nudge, voice, languages and fact store), and an employee's own voice
and languages must win over .env's. Settings are built here with dummy keys; .env is not read.
"""

import sys

from voice_agent.config import Settings
from voice_agent.employee import (GREETING_TEXT, NUDGE_TEXT, PHONE_STYLE, EmployeeConfig,
                                  default_employee)
from voice_agent.facts import default_store
from voice_agent.goodbye import ASSET_DIR
from voice_agent.language import SUPPORTED, LanguageTracker, voice_language
from voice_agent.llm import PHONE_SYSTEM_PROMPT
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
    check("by default a Telugu caller switches the call to Telugu",
          LanguageTracker().observe("te-IN", long_telugu) == "te")
    english_hindi = LanguageTracker(supported=("en", "hi"))
    check("an English/Hindi-only employee ignores the Telugu label",
          english_hindi.observe("te-IN", long_telugu) == "en" and english_hindi.ignored == [("te", long_telugu)])
    check("a Tamil reply is spoken in Tamil by default", voice_language("சரி, சொல்லுங்க", "te") == "ta")
    check("but not by an employee without Tamil",
          voice_language("சரி, சொல்லுங்க", "te", ("en", "te")) == "te")

    print("\nit is a plain value")
    check("frozen: a call cannot change its employee",
          _raises(lambda: setattr(e, "greeting_text", "changed")))
    check("EmployeeConfig is exported", EmployeeConfig is type(e))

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
