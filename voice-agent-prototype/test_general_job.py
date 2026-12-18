"""The general enquiry job: any kind of business can hire an employee that answers its calls.

Offline: no network, no database, no API key. Checks the business_inbound template the way
test_templates.py checks the solar one (every quoted Guardrails line is an exact line, in every
language), that every industry on the hiring page has an enquiry job (Solar's still on its own
template, and clinics, real estate, coaching, local services and restaurants on theirs since 17 Dec
2026: test_industry_templates.py), and that an employee composed for a jewellery shop is a prompt and
settings the phone agent loads (dashboard/compose.py -> voice_agent/employee_db.py).

    venv/bin/python test_general_job.py
"""

from __future__ import annotations

import re
import sys

from call_fakes import FakeLLM  # noqa: F401  (sets fake keys first)

from dashboard import catalogue, compose  # noqa: E402
from voice_agent import templates  # noqa: E402
from voice_agent.config import load_settings  # noqa: E402
from voice_agent.employee_db import fact_from_row, from_version  # noqa: E402

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += 0 if ok else 1
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail)[:300] if detail != '' and not ok else ''}")


def the_template() -> None:
    print("the general template (voice_agent/assets/templates/business_inbound.json)")
    t = templates.load("business_inbound")
    prompt = templates.system_prompt(t, "Sri Sai Clinic", "Nellore")
    parts = compose.sections(prompt)
    check("its prompt has Identity, Style, Task, Situations and Guardrails",
          list(parts) == ["Identity", "Style", "Task", "Situations", "Guardrails"], list(parts))
    check("nothing about solar in it", not re.search(r"solar|subsid|survey|roof", prompt + repr(t), re.I),
          re.findall(r"solar|subsid|survey|roof", prompt + repr(t), re.I)[:5])
    exact = t["exact_lines"]
    check("exact lines in English, Telugu, Hindi and Tamil, each with every line, in the same order",
          list(exact) == ["en", "te", "hi", "ta"] and all(list(exact[lang]) == list(exact["en"]) for lang in exact)
          and all(line.strip() for lines in exact.values() for line in lines.values()),
          {lang: len(lines) for lang, lines in exact.items()})
    quoted = set(re.findall(r'"([^"]+)"', parts["Guardrails"]))
    check("every English exact line is quoted in Guardrails, and every quoted line is an exact line",
          quoted == set(exact["en"].values()), quoted ^ set(exact["en"].values()))
    check("the place placeholder is in each language's areas line",
          all("<place>" in exact[lang]["Areas outside the city"] for lang in exact))
    check("Telugu, Hindi and Tamil are marked for native-speaker review",
          t["exact_lines_native_review"] == ["te", "hi", "ta"] and "native" in t["conversations_native_review"])
    check("its example lines state no figure",
          not any(ch.isdigit() for pairs in t["examples"].values() for _, line in pairs for ch in line))
    check("a greeting example in every language it speaks",
          all(any(label == "Greeting" for label, _ in t["examples"][lang]) for lang in t["languages"]))
    check("the details: name, what they need, callback time and area",
          [d["key"] for d in t["details"]] == ["name", "need", "callback_time", "locality"])


def the_catalogue() -> None:
    print("\nthe hiring page's catalogue (dashboard/catalogue.py)")
    check("every kind of business can be hired today", all(i.available for i in catalogue.INDUSTRIES))
    for i in catalogue.INDUSTRIES:
        job = catalogue.enquiry_job(i.key)
        if not (job and job.available and job.industry == i.key and job.template and i.kind):
            check(f"{i.key}: an enquiry job that can be hired", False, job)
    check("each has an enquiry job of its own, on a template", all(
        catalogue.enquiry_job(i.key).industry == i.key for i in catalogue.INDUSTRIES))
    solar = catalogue.job("solar_enquiry")
    check("Solar's job is as it was: its own template, its steps and rules",
          solar.template == "solar_inbound" and solar.steps == catalogue.SOLAR_STEPS
          and "Promising the subsidy" in solar.never_say)
    others = [catalogue.enquiry_job(i.key) for i in catalogue.INDUSTRIES
              if i.key != "solar" and i.key not in catalogue.OWN_TEMPLATES]
    check("the rest run on the general template, with the general steps",
          others and all(j.template == "business_inbound" and j.steps == catalogue.GENERAL_STEPS for j in others))
    check("an industry's own rule comes after the general ones",
          catalogue.job("retail_enquiry").never_say[-1] == "Quoting today's gold rate unless it is in your facts"
          and catalogue.job("other_enquiry").never_say == catalogue.GENERAL_NEVER_SAY)
    check("an unknown kind gets the general job for any business",
          catalogue.enquiry_job("bakery").key == "other_enquiry")
    check("every industry's icon is drawn", all(f'name == "{i.mark}"' in open(
        "dashboard/templates/_icons.html", encoding="utf-8").read() for i in catalogue.INDUSTRIES))
    for words, kind in (("Answer calls for my dental clinic", "health"), ("We sell plots and flats near the highway", "real_estate"),
                        ("tuition centre for class 10 students", "education"), ("bookings for my salon", "local"),
                        ("gold jewellery shop", "retail"), ("car showroom, test drives", "vehicles"),
                        ("hotel rooms and restaurant tables", "food"), ("loan and insurance enquiries", "finance"),
                        ("rooftop solar panels", "solar"), ("my business", "other"), ("", "other"),
                        ("skin care clinic", "health"), ("credit card and loans", "finance")):
        if catalogue.match_industry(words) != kind:
            check(f"{words!r} -> {kind}", False, catalogue.match_industry(words))
    check("an owner's words pick the closest kind of business, whole words only (\"care\" is no car)", True)
    drafted = catalogue.with_words(catalogue.starting_point(catalogue.job("retail_enquiry")), "  Answer   calls  ")
    check("without the assistant, their words become the second step, tidied",
          drafted.steps[1] == {"title": "What this job is for", "body": "Answer calls"}
          and len(drafted.steps) == len(catalogue.GENERAL_STEPS) + 1
          and catalogue.with_words(catalogue.starting_point(catalogue.job("retail_enquiry")), " ").steps[1]["title"]
          == "Understand the need")
    check("every kind of business has a card blurb", all(i.blurb for i in catalogue.INDUSTRIES))
    check("the jobs that call out wait for outbound calling",
          all(not j.available and j.why_not for j in catalogue.JOBS if j.tag == "Calls out"))


def a_shop() -> None:
    print("\nan employee for a jewellery shop (the general template), composed and loaded by the phone agent")
    job = catalogue.job("retail_enquiry")
    draft = catalogue.starting_point(job)
    employee = {"name": "Asha", "job_type": job.key, "business_name": "Sri Sai Jewellers", "languages": ["te", "en"],
                "opening_line": catalogue.opening_line(job, "te", "Sri Sai Jewellers", "Nellore"),
                "steps": draft.steps, "never_say": draft.never_say, "script_strictness": "balanced",
                "voice": {"speaker": "priya"}, "service_areas": []}
    settings_, prompt = compose.compose(employee, draft.fields, {"name": "Asha's workspace", "city": "Nellore"})
    check("Identity: the employee, the business and what kind it is",
          "You are Asha, an AI phone assistant for Sri Sai Jewellers, a jewellery and clothing shop in Nellore." in prompt)
    check("the general Style, Situations and Guardrails, word for word",
          all(compose.sections(templates.system_prompt(templates.load("business_inbound"), "Sri Sai Jewellers",
                                                        "Nellore"))[s] in prompt for s in ("Style", "Situations")))
    check("its own rule in Guardrails: no gold rate of its own",
          "never to do this: quoting today's gold rate unless it is in your facts." in prompt)
    check("the details to collect: name, need and callback time first, the area if it fits",
          "their name; what they are looking for, in a few words; when the team should call them back. "
          "Then, only if it fits naturally: which area or locality they are in." in prompt)
    check("no solar anywhere in it", "solar" not in prompt.lower() and "survey" not in prompt.lower())
    friendly_settings, friendly = compose.compose({**employee, "script_style": "friendly"}, draft.fields,
                                                  {"name": "Asha's workspace", "city": "Nellore"})
    brief_settings, brief = compose.compose({**employee, "script_style": "brief"}, draft.fields,
                                            {"name": "Asha's workspace", "city": "Nellore"})
    plain_settings, plain = compose.compose({**employee, "script_style": "professional"}, draft.fields,
                                            {"name": "Asha's workspace", "city": "Nellore"})
    check("script style: professional is the template's own prompt, friendly and brief add one line to Style",
          plain == prompt and "style" not in plain_settings and "style" not in settings_
          and friendly != prompt and "- Sound warm and conversational" in friendly.split("# Task")[0]
          and "- Keep every reply as short as you can" in brief.split("# Task")[0]
          and friendly_settings["style"] == "friendly" and brief_settings["style"] == "brief"
          and friendly.replace("\n- " + catalogue.STYLES["friendly"][2], "") == prompt)
    check("settings: the general template, its details, it keeps the caller's area",
          settings_["template"] == "business_inbound" and settings_["keeps_locality"]
          and [d["key"] for d in settings_["details"]] == ["name", "need", "callback_time", "locality"]
          and settings_["job"] == "retail_enquiry")
    check("the opening line is the template's Telugu greeting with the shop's name",
          settings_["greeting"].startswith("నమస్తే అండి, నేను Sri Sai Jewellers assistant"), settings_["greeting"])
    agent = from_version(load_settings(), {"settings": settings_, "system_prompt": prompt, "greeting_clip": ""},
                         [fact_from_row({"id": "00000000-0000-0000-0000-000000000001", "fact_key": "", "topic": "",
                                         "text": "The shop is open 10 am to 9 pm, every day.",
                                         "keywords": [], "pinned": False, "source_note": "Typed by the owner"})],
                         label="db:shop")
    check("the phone agent loads it", agent.system_prompt == prompt and agent.languages == ("te", "en")
          and agent.business == "Sri Sai Jewellers" and agent.keeps_locality and not agent.web_search)
    te = agent.language_note("te")
    check("its Telugu note gives the general exact lines, not solar's",
          templates.load("business_inbound")["exact_lines"]["te"]["Advice"] in te and "subsidy" not in te.lower()
          and "survey" not in te.lower())
    check("every exact line, every language, goes to the reply filter (7 lines x 4 languages)",
          len(agent.exact_line_texts) == 28, len(agent.exact_line_texts))


def main() -> None:
    the_template()
    the_catalogue()
    a_shop()
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
