"""Checks for employee templates and the EMPLOYEE setting (voice_agent/templates.py and
voice_agent/employee.py), with a made-up business in a temporary EMPLOYEES_DIR. Offline: the
model is a fake (call_fakes.py), no API key is used and no real business's data is read.

    python test_templates.py

What must hold:
  * Trana, the default, is exactly what it was: EMPLOYEE unset, "default" or "trana".
  * EMPLOYEE=<id> gives that business's employee: its template's hand-written prompt, whole
    and exactly as written with the business named, and nothing of Trana's prompt; its
    languages; no web search; its own facts.
  * Each turn adds what Trana's turns add, from the same code: the facts (all of them,
    numbered, under "# FACTS"), how to sound in the caller's language with its own example
    lines, the time, a reply the caller cut short, and the reminder of which language to
    answer in. No second honesty rule: the prompt has its own.
  * The caller's area is kept (it is a detail it collects), not blanked as Trana's city is.
  * After a call, the details are noted by one request and stored with the call.
  * A missing or broken employee stops start-up with the reason.
"""

import asyncio
import json
import os
import re
import sys
import tempfile
from pathlib import Path

from call_fakes import LOG, FakeLLM, agent_call, caller_says, end_call  # sets fake keys and a throwaway OPS_DB

TMP = Path(tempfile.mkdtemp(prefix="test_templates_"))
os.environ["EMPLOYEES_DIR"] = str(TMP)
os.environ["EMPLOYEE"] = ""  # set, so a local .env cannot set it (load_dotenv never overrides)

import exotel_app  # noqa: E402
from voice_agent import details as caller_details  # noqa: E402
from voice_agent import templates  # noqa: E402
from voice_agent import language  # noqa: E402
from voice_agent.config import Settings  # noqa: E402
from voice_agent.clock import time_note  # noqa: E402
from voice_agent.employee import (PHONE_STYLE, SEARCH_RULES, EmployeeNotFound, active_employee_id, greeting_file,  # noqa: E402
                                  active_store, default_employee, employee_store, load_employee)
from voice_agent.facts import ALL_FACTS_BELOW, default_store, honesty  # noqa: E402
from voice_agent.goodbye import ASSET_DIR  # noqa: E402
from voice_agent.llm import PHONE_SYSTEM_PROMPT  # noqa: E402
from voice_agent.location import CallerLocation  # noqa: E402
from voice_agent.ops import bus  # noqa: E402
from voice_agent.ops_store import OpsStore  # noqa: E402
from voice_agent.search import CallSearch  # noqa: E402
from voice_agent.style import CANNOT_DO, EXAMPLES, NO_INFO, STYLE_NOTES  # noqa: E402

BUSINESS = "Example Solar"
CITY = "Sampletown"
failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail)[:300] if detail != '' and not ok else ''}")


def settings(**extra) -> Settings:
    return Settings(sarvam_api_key="sarvam-test", groq_api_key="groq-test", cartesia_api_key="",
                    tts_backend="sarvam", **extra)


def make_employee(employee_id: str, facts: list[dict] | None = None, config: dict | None = None) -> Path:
    folder = TMP / employee_id
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "employee.json").write_text(json.dumps(config or {"template": "solar_inbound", "business": BUSINESS, "city": CITY}))
    if facts is not None:
        (folder / "facts.json").write_text(json.dumps({"employee": BUSINESS, "facts": facts}, ensure_ascii=False))
    return folder


# Eleven facts, all given every turn, in the shape of a real solar employee's; the business,
# its address and its phone number are made up.
FACT_TEXTS = [
    "Example Solar designs and installs solar power systems in Sampletown.",
    "It installs rooftop solar for homes, businesses, industries and institutions.",
    "System types: on-grid, off-grid and hybrid. It also supplies batteries and EV chargers; details are given on the callback.",
    "The process: enquiry, a free site survey, a proposal and quotation, installation, then testing and handover.",
    "Prices depend on the roof, usage and system size, so the quotation is given after the free site survey.",
    "Under the central PM Surya Ghar scheme, the subsidy is up to ₹30,000 for 1 kW, ₹60,000 for 2 kW and ₹78,000 for 3 kW or more, subject to eligibility and approval.",
    "The PM Surya Ghar scheme aims at up to 300 free units of electricity a month, subject to eligibility; the bill does not always become zero.",
    "Solar loans are available through public-sector banks; the team explains the options on the callback.",
    "Address: 1 Example Road, Sampletown 500000.",
    "Phone: 0 1 2 3 4 5 6 7 8 9.",
    "The team speaks to customers after every enquiry to schedule the survey.",
]
FACTS = [{"id": f"ex-{n:02d}", "topic": f"Fact {n}", "text": text, "pinned": True}
         for n, text in enumerate(FACT_TEXTS, 1)]
NUMBERED_FACTS = "# FACTS\n" + "\n".join(f"{n}. {text}" for n, text in enumerate(FACT_TEXTS, 1))
HAND_WRITTEN = (templates.TEMPLATE_DIR / "solar_inbound.prompt.md").read_text(encoding="utf-8").strip()


def trana_is_unchanged() -> None:
    print("Trana, the default, is unchanged")
    s = settings()
    for value in ("", "default", "trana", "Trana"):
        os.environ["EMPLOYEE"] = value
        e = load_employee(s)
        check(f"EMPLOYEE={value!r}: Trana, with the prompt it always had",
              e.id == "default" and e.system_prompt == default_employee(s).system_prompt == PHONE_SYSTEM_PROMPT + PHONE_STYLE)
    os.environ["EMPLOYEE"] = ""
    check("the dashboard edits Trana's own store", active_store() is default_store())
    store = default_store()
    facts, rule = exotel_app.facts_and_honesty(store, store.given("what is trana"), "te")
    check("Trana's facts and honesty rule are as they were",
          facts.startswith("FACTS ABOUT Trana") and rule == honesty("te", store.employee))
    check("Trana's language note still has its own examples",
          default_employee(s).language_note("te").count(EXAMPLES["te"][0]) == 1)
    check("Trana collects no details, keeps no locality, may search",
          default_employee(s).details == () and not default_employee(s).keeps_locality and default_employee(s).web_search)


def the_solar_employee() -> None:
    print("\nEMPLOYEE=example: the solar enquiry employee for a made-up business")
    make_employee("example", FACTS)
    os.environ["EMPLOYEE"] = "example"
    e = load_employee(settings(tavily_api_key="tavily-test"))
    p = e.system_prompt
    check("it is the employee EMPLOYEE names", active_employee_id() == "example" and e.id == "example" and e.business == BUSINESS)
    check("the greeting says it is the business's AI assistant, not a demo",
          e.greeting_text == "Hello, this is the AI assistant for Example Solar. How can I help you with solar today?",
          e.greeting_text)
    check("nothing it says calls it a demo (the prompt, the greeting, its exact lines)",
          "demo" not in (p + e.greeting_text + repr(e.exact_lines)).lower())
    check("its prompt is the hand-written one, whole and exactly as written, with the business and city named",
          p == HAND_WRITTEN.replace("{business}", BUSINESS).replace("{city}", CITY) and "{" not in p and "}" not in p)
    check("it starts with who it is", p.startswith("# Identity\nYou are the AI phone assistant for Example Solar, "
                                                   "a rooftop solar company in Sampletown."))
    check("the tracked prompt names no business and no city", "{business}" in HAND_WRITTEN and "{city}" in HAND_WRITTEN
          and "Nellore" not in HAND_WRITTEN and "Example Solar" not in HAND_WRITTEN)
    check("outside its city: the team confirms the area, then details",
          '- Areas outside Sampletown: say "Our team will confirm whether we serve <place>."' in p)
    check("its five sections, in order", re.findall(r"^# (\w+)$", p, re.M) == ["Identity", "Style", "Task", "Situations", "Guardrails"],
          re.findall(r"^# (\w+)$", p, re.M))
    check("nothing of Trana's prompt, brief or search rules",
          PHONE_SYSTEM_PROMPT not in p and PHONE_STYLE not in p and SEARCH_RULES not in p and "Trana" not in p
          and "WHAT YOU CANNOT DO" not in p and "THE CALLER'S CITY" not in p)
    rules = {
        "answer only from the FACTS; the team confirms what is not there":
            "Answer only from the FACTS. If the answer is not there, say the team will confirm it on the callback.",
        "subsidy: the clauses only in a reply that gives figures":
            'Only when you give subsidy figures: in the same reply say "subject to eligibility and approval", and '
            "end that reply with \"Our team confirms it at the survey.\" Never add these to "
            "other replies. Never promise they will get it, how much, or when.",
        "no price, saving or percentage not in the FACTS":
            "Never quote a price, saving or percentage that is not in the FACTS.",
        "no promised results": "Never promise results such as a zero bill.",
        "cannot book: the exact line, then details":
            "If asked to book or fix a survey time: say \"I can't book it on this call; our team will call you "
            "back to schedule it.\", then take their details.",
        "cannot transfer: the exact line, then details":
            "If asked to talk to a person: say \"I can't transfer the call, but our team will call you back.\", "
            "then take their details.",
        "areas: the exact line, never \"mainly\"":
            "Never say \"mainly\" or describe where the company works beyond the FACTS.",
        "brands, warranty, timing: the exact line, nothing about brands or quality":
            '- Brands, warranty, timing: say "Our team will confirm that on the callback." Never describe brands '
            "or quality.",
        "rented, in Guardrails: acknowledge, the exact line, continue, claim nothing more":
            "- If they say it's rented, acknowledge it in a few words, say \"Our team will check it at the "
            "survey.\", then continue. Never claim anything about rented houses beyond \"our team will check it "
            "at the survey\".",
        "the caller's name, exactly as they said it": "- Use the caller's name exactly as they said it.",
        "the quoted lines in Guardrails are said in the caller's language":
            "- The lines quoted in these Guardrails are exact lines: use the line in the caller's language, word "
            "for word.",
        "read back exactly once, as one sentence, then one question":
            "Read back name, locality and callback time exactly once, as one sentence, then ask \"Is that "
            "correct?\", in the caller's language. Ask only one question per turn.",
        "loans and other details on the callback":
            "Loans and other details: the team explains them on the callback, as the FACTS say.",
        "never asks for Aadhaar, bank, card or OTP": "Never ask for Aadhaar, bank, card or OTP details.",
        "recording: the exact line": 'say "Calls may be recorded to improve the service."',

    }
    for label, text in rules.items():
        check(f"rule: {label}", text in p, text)
    check("the details for /ops, in the order the prompt collects them",
          [d.key for d in e.details] == ["name", "locality", "callback_time", "monthly_bill", "roof_type", "ownership",
                                         "subsidy_interest"] and all(d.label and d.ask for d in e.details))
    check("languages: English, Telugu, Hindi and Tamil", e.languages == ("en", "te", "hi", "ta"))
    check("no web search, even with a search key", not e.web_search)
    check("keeps the caller's area", e.keeps_locality)
    async def fake_synthesis(text, voice):
        return bytes(4800)
    real_synthesis, exotel_app._synthesize_prompt = exotel_app._synthesize_prompt, fake_synthesis
    try:
        made = exotel_app.load_or_make_clip(e.greeting_clip, e.greeting_text, e.voice)
        cached = exotel_app.load_or_make_clip(e.greeting_clip, e.greeting_text, e.voice)
        ok, detail = made == cached == bytes(4800) and e.greeting_clip.exists(), ""
    except Exception as exc:  # 8 Dec: relative_to(ROOT) raised for a clip outside the app, at start-up
        ok, detail = False, repr(exc)
    finally:
        exotel_app._synthesize_prompt = real_synthesis
    check("its greeting clip, outside the app folder, is made and then loaded from the cache at start-up",
          ok, detail)
    # 13 Dec: on the server the assets are read-only, and a clip made at start-up crashed the agent
    # when it could not be saved (TTS_BACKEND=cartesia, no phone_nudge.wav).
    locked = TMP / "read_only_assets"
    locked.mkdir(exist_ok=True)
    locked.chmod(0o555)
    real_synthesis, exotel_app._synthesize_prompt = exotel_app._synthesize_prompt, fake_synthesis
    try:
        made, detail = exotel_app.load_or_make_clip(locked / "phone_nudge.wav", e.nudge_text, e.voice), ""
    except Exception as exc:
        made, detail = None, repr(exc)
    finally:
        exotel_app._synthesize_prompt = real_synthesis
        locked.chmod(0o755)
    check("a clip made at start-up that cannot be saved (read-only assets) is still used, not a crash",
          made == bytes(4800) and not any(locked.iterdir()), detail or str(list(locked.iterdir())))
    e.greeting_clip.unlink(missing_ok=True)
    check("its greeting clip lives with its private files; the nudge clips are the shared ones",
          e.greeting_clip == TMP / "example" / greeting_file(e.greeting_text, "sarvam")
          and e.greeting_clip.name.startswith("phone_greeting_sarvam_")
          and e.nudge_clip == ASSET_DIR / "sarvam" / "phone_nudge.wav" and e.nudge_clip.exists())
    check("its facts: its own store, answer only from them, all given every turn, and the solar glossary "
          "for when they outgrow that",
          e.facts is employee_store("example") is active_store() and e.facts.only_facts and e.facts.gives_all
          and len(e.facts.facts) == 11 <= ALL_FACTS_BELOW and e.facts.glossary is not None
          and "సబ్సిడీ" in " ".join(t for _, _, singles, _ in e.facts.glossary.concepts for t in singles)
          and e.facts.employee == BUSINESS and e.facts is not default_store())

    check("no refusal line in its style notes, in any of its languages; Trana's keep theirs",
          all(CANNOT_DO[lang] not in e.language_note(lang) and "refusal line" not in e.language_note(lang)
              and STYLE_NOTES[lang] in e.language_note(lang) for lang in e.languages)
          and all(CANNOT_DO[lang] in default_employee(settings()).language_note(lang) for lang in e.languages))
    exact = templates.load("solar_inbound")["exact_lines"]
    guardrails = HAND_WRITTEN.split("# Guardrails", 1)[1]
    check("exact lines in English, Telugu, Hindi and Tamil, each with every line, in the same order",
          list(exact) == ["en", "te", "hi", "ta"] and all(list(exact[lang]) == list(exact["en"]) for lang in exact)
          and len(exact["en"]) == 8 and all(line.strip() for lines in exact.values() for line in lines.values()),
          {lang: len(lines) for lang, lines in exact.items()})
    check("every English exact line is quoted in Guardrails, word for word",
          all(f'"{line}"' in guardrails for line in exact["en"].values()),
          [line for line in exact["en"].values() if f'"{line}"' not in guardrails])
    check("and every line quoted in Guardrails is an exact line",
          set(re.findall(r'"([^"]+)"', guardrails)) - set(exact["en"].values())
          == {"mainly", "our team will check it at the survey"},
          set(re.findall(r'"([^"]+)"', guardrails)) - set(exact["en"].values()))
    check("Telugu, Hindi and Tamil are marked for native-speaker review",
          templates.load("solar_inbound")["exact_lines_native_review"] == ["te", "hi", "ta"])
    check("each language's note gives its exact lines, with the business's place filled in; English's are the prompt's",
          all(f'- {label}: "{line}"' in e.language_note(lang) for lang in ("te", "hi", "ta")
              for label, line in exact[lang].items())
          and "EXACT LINES" not in e.language_note("en")
          and not any(exact[other]["Recording"] in e.language_note(lang)
                      for lang in ("te", "hi", "ta") for other in ("te", "hi", "ta") if other != lang))
    check("all 32 lines, every language, go to the reply filter, which lets them past the length limit; Trana has none",
          len(e.exact_line_texts) == 32 and exact["te"]["Subsidy, end of the reply"] in e.exact_line_texts
          and default_employee(settings()).exact_line_texts == ())
    check("Trana's notes have no exact lines", not any("EXACT LINES" in default_employee(settings()).language_note(lang)
                                                       for lang in e.languages))
    check("its example lines state no figure",
          not any(ch.isdigit() for pairs in templates.load("solar_inbound")["examples"].values()
                  for _, line in pairs for ch in line))


def locality() -> None:
    print("\nthe caller's area")
    kept, private = CallerLocation(private=False), CallerLocation()
    asked = "Sure. Which city are you in?"
    check("Trana: the city question is noticed and the answer blanked",
          private.note_reply(asked) and private.take_answer("Nellore") and private.redact("in Nellore") == "in [city]")
    check("an employee that keeps it: nothing noticed, nothing blanked",
          not kept.note_reply(asked) and not kept.take_answer("Nellore") and kept.redact("in Nellore") == "in Nellore"
          and kept.prompt() == "")


async def a_call() -> None:
    print("\na call to it, end to end, with a fake model")
    bus.persist_to(OpsStore(TMP / "calls.db"))
    os.environ["EMPLOYEE"] = "example"
    e = load_employee(settings())
    llm = FakeLLM("Thanks Ravi. Roughly how much is your monthly electricity bill?",
                  "Noted. The team will call you back tomorrow evening to schedule the site survey.")
    llm.completion = ('```json\n{"name": "Ravi", "locality": "Vedayapalem", "monthly_bill": "about 3,000 rupees",'
                      ' "roof_type": null, "ownership": "own house", "subsidy_interest": "not mentioned",'
                      ' "callback_time": "tomorrow evening", "extra": "ignored"}\n```')
    call = agent_call(llm, employee=e, provider=None)
    call.search = CallSearch(None)  # what on_start gives an employee without web search
    await caller_says(call, "My name is Ravi, I live in Vedayapalem and I want solar for my house.")
    await caller_says(call, "About three thousand a month. It's our own house. Call me tomorrow evening.")
    first = llm.requests[0]
    roles = [m["role"] for m in first["messages"]]
    content = [m["content"] for m in first["messages"]]
    check("an English turn: the prompt, the facts, the English note, the read-back note; the greeting; the caller;"
          " the time, the reminder", roles == ["system"] * 4 + ["assistant", "user", "system", "system"], roles)
    check("  the prompt is the employee's, as written", content[0] == e.system_prompt)
    check("  all eleven facts, as written, numbered, under \"# FACTS\"", content[1] == NUMBERED_FACTS, content[1])
    check("  how to sound in English, with its own examples", content[2] == e.language_note("en")
          and "Example Solar" in content[2])
    check("  reading back the name and the area as it gets them (READ_BACK, on by default)",
          content[3] == caller_details.read_back_note(e.details) and content[3].startswith("Reading back:"), content[3])
    check("  the greeting, as the agent's first turn", content[4] == e.greeting_text
          and content[4].startswith("Hello, this is the AI assistant"), content[4])
    check("  the caller's words", content[5] == "My name is Ravi, I live in Vedayapalem and I want solar for my house.")
    check("  the time in India", content[6] == time_note() and content[6].startswith("RIGHT NOW in India"))
    check("  the reminder, last: English, and all six languages (28 Dec: any of them, the caller's)",
          content[7] == exotel_app.reply_reminder("en", exotel_app.SUPPORTED)
          and "English, Hindi, Telugu, Tamil, Kannada and Malayalam" in content[7], content[7])
    check("  no second honesty rule, no Trana, no search tool",
          not any("FACTUAL HONESTY" in c or NO_INFO["en"] in c or "Trana" in c for c in content) and not first["tools"])
    record = bus.calls[call.call_id]
    check("the caller's area is kept in the record, as said", "Vedayapalem" in record["turns"][0]["transcript"],
          record["turns"][0]["transcript"])
    await end_call(call)
    check("one request after the call, with the transcript and the seven keys",
          len(llm.completions) == 1 and "Vedayapalem" in llm.completions[0][1]["content"]
          and all(f'"{d.key}"' in llm.completions[0][0]["content"] for d in e.details))
    check("and the greeting at the top of the transcript",
          llm.completions[0][1]["content"].startswith("Assistant: Hello, this is the AI assistant"))
    details = {d["key"]: d["value"] for d in record.get("details") or []}
    check("the details are on the call, a value or None for each",
          details == {"name": "Ravi", "locality": "Vedayapalem", "monthly_bill": "about 3,000 rupees",
                      "roof_type": None, "ownership": "own house", "subsidy_interest": None,
                      "callback_time": "tomorrow evening"}, details)
    stored = OpsStore(TMP / "calls.db").get(call.call_id)
    check("and in the call history, with their labels", stored and stored["details"] == record["details"]
          and stored["details"][3]["label"] == "Monthly electricity bill")
    noted = [line for line in LOG.lines if "noted for the team" in line]
    check("the log counts them but does not print them",
          any("5 of 7 noted for the team" in line for line in noted)
          and not any(v in line for line in noted for v in ("Ravi", "Vedayapalem", "3,000", "evening")), noted)

    print("\n  a Telugu turn, after the caller cut the agent short")
    telugu = FakeLLM("సరే అండి, 3 kW కి subsidy ₹78,000 వరకు ఉంటుంది, eligibility మరియు approval కి లోబడి.")
    telugu.completion = "{}"  # nothing noted: this turn is about the request, not the details
    call = agent_call(telugu, employee=e, provider=None)
    call.search = CallSearch(None)
    # A call that opens in Telugu: since 28 Dec 2026 a Telugu question alone doesn't move an English call.
    call.languages = language.LanguageTracker(default="te", supported=exotel_app.SUPPORTED)
    call._cut_note = "Sure, our team can help."  # the whole sentences heard of a reply the caller talked over
    question = "మూడు కిలోవాట్ సిస్టమ్ కి సబ్సిడీ ఎంత వస్తుంది?"
    await caller_says(call, question, language="te-IN")
    content = [m["content"] for m in telugu.requests[0]["messages"]]
    check("the same layout", [m["role"] for m in telugu.requests[0]["messages"]]
          == ["system"] * 4 + ["assistant", "user", "system", "system"])
    check("  the same prompt and facts", content[0] == e.system_prompt and content[1] == NUMBERED_FACTS)
    check("  how to sound in Telugu, with its own examples naming the business",
          content[2] == e.language_note("te") and STYLE_NOTES["te"] in content[2] and "Example Solar" in content[2]
          and EXAMPLES["te"][0] not in content[2] and CANNOT_DO["te"] not in content[2])
    check("  with this template's own Telugu lines: no \"మరియు\", no passive forms; not in the other languages",
          "Never \"మరియు\"" in content[2] and "ఇవ్వబడుతుంది" in content[2]
          and "eligibility, approval బట్టి" in content[2]
          and not any("మరియు" in e.language_note(code) for code in ("en", "hi", "ta")))
    check("  and its own Hindi line, only in Hindi: solar and confirm, not सौर, पुष्टि",
          "\"सौर\" or \"पुष्टि\"" in e.language_note("hi")
          and not any("पुष्टि" in e.language_note(code) for code in ("en", "te", "ta")))
    check("  the read-back note, the same in every language", content[3] == caller_details.read_back_note(e.details))
    check("  the greeting, then the caller's Telugu words", content[4] == e.greeting_text and content[5] == question)
    check("  the time, then the reply they cut short", content[6].startswith(time_note())
          and 'they heard only: "Sure, our team can help."' in content[6], content[6])
    check("  the reminder: Telugu, in the Telugu script", content[7] == exotel_app.reply_reminder("te", exotel_app.SUPPORTED)
          and "Reply in Telugu, in the Telugu script" in content[7])
    check("  no second honesty rule, no Trana", not any("FACTUAL HONESTY" in c or NO_INFO["te"] in c or "Trana" in c
                                                       for c in content))
    await end_call(call)

    broken = FakeLLM("Sure, tell me more.")
    broken.completion = RuntimeError("Groq is down")
    call = agent_call(broken, employee=e, provider=None)
    await caller_says(call, "Hello, I want solar.")
    await end_call(call)
    check("a failed request: no details, one error noted, the call ends normally",
          not bus.calls[call.call_id].get("details") and any("details" in err for err in call.errors))

    silent = FakeLLM()
    call = agent_call(silent, employee=e, provider=None)
    await end_call(call)
    check("a caller who said nothing: no request at all", silent.completions == [])

    os.environ["EMPLOYEE"] = ""
    trana = FakeLLM("Hi! How can I help?")
    call = agent_call(trana)
    await caller_says(call, "Hello there")
    await end_call(call)
    check("Trana: no request after the call, nothing noted",
          trana.completions == [] and not bus.calls[call.call_id].get("details"))


def broken_employees() -> None:
    print("\na missing or broken employee stops start-up, saying why")
    s = settings()

    def refused(employee_id: str, words: str) -> bool:
        try:
            load_employee(s, employee_id)
        except EmployeeNotFound as exc:
            return words in str(exc)
        return False

    check("no folder", refused("nobody", "employee.json"))
    check("a name that is not a folder name", refused("../etc", "letters, digits"))
    make_employee("nofacts")
    check("no facts.json: says to run ingest.py", refused("nofacts", "ingest.py nofacts"))
    make_employee("empty", [])
    check("a facts.json with no facts", refused("empty", "has no facts"))
    (make_employee("badjson") / "employee.json").write_text("{not json")
    check("employee.json that is not JSON", refused("badjson", "not valid JSON"))
    make_employee("notemplate", FACTS, {"template": "no_such_template", "business": BUSINESS})
    check("a template that does not exist", refused("notemplate", "no_such_template"))
    make_employee("nobusiness", FACTS, {"template": "solar_inbound"})
    check("no business name", refused("nobusiness", "business"))
    make_employee("nocity", FACTS, {"template": "solar_inbound", "business": BUSINESS})
    check("a template that names the city, and no city set", refused("nocity", '"city"'))


def spoken_telugu() -> None:
    print("\nits Telugu: a sample call to copy the way people talk (SPOKEN_EXAMPLES)")
    os.environ["EMPLOYEE"] = "example"
    e = load_employee(settings())
    note = e.language_note("te")
    check("the sample call is in the Telugu note, the caller's lines and its replies",
          "A CALL IN TELUGU" in note and "Caller: ధర ఎంత అవుతుంది?" in note and "You: అలాగే అండి. మీ పేరు చెప్తారా?" in note)
    check("it asks like a person: no \"మీ పేరు ఏమిటి\" or \"కోరుకుంటారా\" except as what not to say",
          note.count("మీ పేరు ఏమిటి") == 1 and note.count("కోరుకుంటారా") == 1)
    check("it tells the model to copy the tone, never the facts, names or places",
          "never the facts, names, places or times" in note)
    check("no other language gets it (only Telugu has one yet)",
          all("A CALL IN" not in e.language_note(code) for code in ("en", "hi", "ta")))
    check("a sample reply is short, like a phone reply",
          max(len(reply) for _, reply in e.conversations["te"]) <= 110, max(len(r) for _, r in e.conversations["te"]))
    os.environ["SPOKEN_EXAMPLES"] = "off"
    try:
        off = e.language_note("te")
    finally:
        del os.environ["SPOKEN_EXAMPLES"]
    check("SPOKEN_EXAMPLES=off: the note as it was, without the sample call",
          "A CALL IN TELUGU" not in off and off == note[:note.index("\nA CALL IN TELUGU")])


def enquiry_kinds() -> None:
    print("\nwhat a lead asked about, by its employee's template (the Leads page's Enquiry)")
    from voice_agent import templates

    solar = [title for title, _, _ in templates.enquiry_kinds("solar_inbound")]
    general = [title for title, _, _ in templates.enquiry_kinds("business_inbound")]
    check("the solar template has its own: \"Solar installation\", \"Subsidy & finance\"",
          "Solar installation" in solar and "Subsidy & finance" in solar, solar)
    check("any other business has the general ones: nothing about solar or subsidy (17 Dec 2026)",
          not any("solar" in t.lower() or "subsidy" in t.lower() for t in general)
          and all(not any(w in ("solar", "subsidy", "rooftop", "panel", "kw") for w in words)
                  for _, _, words in templates.enquiry_kinds("business_inbound")), general)
    check("no template (a lead added by hand), or one that cannot be read: the general ones",
          templates.enquiry_kinds(None) == templates.enquiry_kinds("no_such_template") == templates.GENERAL_ENQUIRY_KINDS)
    for name in sorted(p.stem for p in templates.TEMPLATE_DIR.glob("*.json") if not p.stem.endswith("_glossary")):
        kinds = templates.enquiry_kinds(name)
        check(f"  {name}: every kind has a title, an icon and words",
              all(title and icon and words for title, icon, words in kinds), kinds)


def main() -> None:
    enquiry_kinds()
    trana_is_unchanged()
    the_solar_employee()
    spoken_telugu()
    locality()
    asyncio.run(a_call())
    broken_employees()
    os.environ["EMPLOYEE"] = ""
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
