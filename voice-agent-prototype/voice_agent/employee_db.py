"""An employee from Postgres: a published version (employee_versions) made into the same
EmployeeConfig the files make (voice_agent/employee.py), so the call code does not change.

    settings, prompt, facts = from_files("examplesolar")     # what a version freezes
    employee = from_version(load_settings(), version, facts) # what answers the call

A version freezes, in its settings column:

    {"template", "business", "city", "greeting", "languages", "details": [{"key", "label", "ask"}],
     "web_search", "keeps_locality", "refusal_line", "voice": {"backend", "speaker"}, "areas": [...]}

("areas": the places it serves, Sarvam keyterms when STT_KEYTERMS is on; absent before 9 Dec.)

and beside it the whole system prompt (system_prompt), which facts it may state (fact_ids, in
order) and its greeting clip (greeting_clip: a path under EMPLOYEES_DIR, "{backend}" standing
for the voice's TTS backend, as the clip is recorded once per voice). The template's example
lines, exact lines, style notes and glossary are read from the template it names, with the
business and city filled in, exactly as load_employee does: they are code, in git.

A version with a Bulbul voice (the dashboard's: "voice": {"backend": "sarvam", "speaker":
"rahul"}) speaks in it, as dashboard/clips.py recorded its greeting (Bulbul's own pace and
pauses), and its nudges and goodbyes come from that speaker's clip set when it has one
(voice_agent/goodbye.py, clip_set_for). A version with a named Cartesia voice ("voice":
{"backend": "cartesia", "speaker": "divya"}, voice_agent/tts.py CARTESIA_VOICES) speaks in that
one, its pauses shaped as CARTESIA_TTS_PAUSES says. A version without one (imported from
files), or naming a voice this code does not know, speaks in .env's voice, as before.
"""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path

from voice_agent import templates
from voice_agent.config import Settings
from voice_agent.details import Detail
from voice_agent.employee import NUDGE_TEXT, EmployeeConfig, EmployeeNotFound, _read, employees_dir, greeting_file
from voice_agent.facts import Fact, FactStore
from voice_agent.goodbye import clip_set_for
from voice_agent.stt import keyterm_list, keyterms_for
from voice_agent.tts_backend import VoiceConfig, cartesia_voice, voice_from

log = logging.getLogger(__name__)
SPEAKER = re.compile(r"[a-z][a-z0-9_-]{1,30}")  # a Bulbul speaker's name, safe in a path



def live_lines_on() -> bool:
    """LIVE_LINES: a Cartesia voice with no recorded goodbye and nudges of its own speaks them live, in its
    own voice, paid for on each call (18 Dec 2026: a trial of what that costs against recording them once).
    On unless LIVE_LINES=off; off, such a voice plays another voice's recordings, as before."""
    return (os.getenv("LIVE_LINES") or "on").strip().lower() not in ("off", "0", "no", "false")

def from_files(employee_id: str) -> tuple[dict, str, list[Fact]]:
    """What publishing the employee in EMPLOYEES_DIR/<employee_id>/ as a version freezes: its
    settings, its whole system prompt and its facts, in order."""
    config, template, folder = _read(employee_id)
    business, city = config["business"], (config.get("city") or "").strip()
    settings = {
        "template": config["template"],
        "business": business,
        "city": city,
        "greeting": templates.fill(template["greeting"], business, city),
        "languages": list(template["languages"]),
        "details": [{"key": d["key"], "label": d["label"], "ask": d["ask"]} for d in template.get("details", ())],
        "web_search": bool(template.get("web_search", False)),
        "keeps_locality": bool(template.get("keeps_locality", False)),
        "refusal_line": bool(template.get("refusal_line", True)),
        "areas": keyterm_list(config.get("areas") or ()),
    }
    prompt = templates.system_prompt(template, business, city)
    store = FactStore(folder / "facts.json")
    if not store.facts:
        raise EmployeeNotFound(f"{employee_id}: {folder / 'facts.json'} has no facts")
    return settings, prompt, list(store.facts)


def greeting_clip_of(employee_id: str, greeting: str) -> str:
    """The greeting clip load_employee names for this employee, "{backend}" left in."""
    return f"{employee_id}/{greeting_file(greeting)}"


def voice_of(settings: Settings, version_settings: dict) -> VoiceConfig:
    """The voice a version speaks in: its own Bulbul speaker or named Cartesia voice, or .env's
    when it names none (or one this code does not know)."""
    v = version_settings.get("voice") or {}
    speaker = str(v.get("speaker") or "")
    if v.get("backend") == "sarvam" and SPEAKER.fullmatch(speaker):
        return VoiceConfig(backend="sarvam", speaker=speaker)  # as dashboard/clips.py records the greeting
    if v.get("backend") == "cartesia" and SPEAKER.fullmatch(speaker):
        try:
            return cartesia_voice(settings, speaker)
        except KeyError:
            log.warning("voice: Cartesia voice %r is not in voice_agent/tts.py CARTESIA_VOICES; .env's voice "
                        "speaks instead", speaker)
    return voice_from(settings)


def from_version(settings: Settings | None, version: dict, facts: list[Fact], *, label: str = "",
                 clips: Path | None = None, voice: VoiceConfig | None = None,
                 quiet: bool = False) -> EmployeeConfig:
    """The EmployeeConfig of a published version: `version` holds its settings, system_prompt
    and greeting_clip; `facts` are its facts in fact_ids order. ValueError if it is unusable.
    `voice`: a voice to use instead of the version's (the dashboard's preview of what the model is
    told, voice_agent/effective_prompt.py, which has no .env voice and never speaks); `settings` may
    then be None."""
    s = version["settings"]
    try:
        template = templates.load(s["template"])
        business, city = s["business"], s.get("city", "")
        languages = tuple(s["languages"])
        details = tuple(Detail(d["key"], d["label"], d["ask"], bool(d.get("noted"))) for d in s.get("details", ()))
    except (KeyError, TypeError, OSError) as exc:
        raise ValueError(f"version settings unusable: {type(exc).__name__}: {exc}") from None
    if not version.get("system_prompt") or not s.get("greeting") or not languages:
        raise ValueError("version has no prompt, greeting or languages")
    voice = voice or voice_of(settings, s)
    clip_set, matches = clip_set_for(voice)
    live = not matches and voice.backend == "cartesia" and live_lines_on()
    if quiet:  # the dashboard's preview of what it is told: no call, so nothing to warn about
        pass
    elif not matches and live:
        log.info("voice: %s speaks as %s, which has no recorded lines of its own: its goodbye and nudges are "
                 "spoken live (LIVE_LINES); call-back, busy and closed lines come from %s", label or business,
                 voice.speaker, clip_set)
    elif not matches:
        log.warning("voice: %s speaks as %s, but %s's nudges and goodbyes are another voice's; "
                    "record its own with generate_goodbyes.py --%s %s", label or business, voice.speaker,
                    clip_set, "cartesia" if voice.backend == "cartesia" else "speaker", voice.speaker)
    clip = (version.get("greeting_clip") or "").replace("{backend}", voice.backend)
    return EmployeeConfig(
        id=label or f"db:{business}",
        system_prompt=version["system_prompt"],
        greeting_text=s["greeting"],
        nudge_text=NUDGE_TEXT,
        voice=voice,
        languages=languages,
        facts=FactStore.from_facts(facts, employee=business, glossary=templates.glossary(template), only_facts=True),
        business=business,
        agent_name=str(s.get("name") or "")[:40],
        examples=templates.examples(template, business, city),
        web_search=bool(s.get("web_search", False)),
        keeps_locality=bool(s.get("keeps_locality", False)),
        refusal_line=bool(s.get("refusal_line", True)),
        style_notes=dict(template.get("style_notes") or {}),
        conversations=templates.conversations(template, business, city),
        exact_lines=templates.exact_lines(template, business, city),
        details=details,
        greeting_path=((clips or employees_dir()) / clip) if clip else None,
        clip_set=clip_set,
        live_lines=live,
        stt_keyterms=tuple(keyterms_for(business, s.get("areas") or ())),
        price_policy=s.get("price_policy") or "say",
    )


def fact_from_row(row: dict) -> Fact:
    """A facts row as the Fact the call uses: its file id when it has one."""
    return Fact(id=row["fact_key"] or str(row["id"])[:8], topic=row["topic"], text=row["text"],
                keywords=list(row["keywords"] or []), pinned=bool(row["pinned"]), source=row["source_note"])
