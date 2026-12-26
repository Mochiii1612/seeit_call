"""The industry templates (17 Dec 2026): clinics, real estate, coaching, and local services and
restaurants each have a template of their own, as solar has, instead of the general one.

Offline: no network, no database, no API key. For each template: its prompt has every section, its
quoted Guardrails lines are exactly its exact lines, in every language; its own rules are there (a
clinic sends emergencies to 108 and never gives medical advice, coaching never promises marks, real
estate never promises loans or availability, a local business never says a slot is free); nothing of
solar's is in it. Then the hiring catalogue's job for each industry: composed by the dashboard
(dashboard/compose.py) into a prompt and settings the phone agent loads (voice_agent/employee_db.py),
asking for its own details; and the Leads page reads what a caller asked about with its own kinds.

    venv/bin/python test_industry_templates.py
"""

from __future__ import annotations

import asyncio
import re
import sys

from dashboard import catalogue, compose, drafting, employees, leads
from voice_agent import templates
from voice_agent.config import load_settings
from voice_agent.employee_db import fact_from_row, from_version

failures = 0
ICONS = open("dashboard/templates/_icons.html", encoding="utf-8").read()

# template -> (the industries hired on it, its own rules: words its Guardrails must have)
INDUSTRY_TEMPLATES = {
    "clinic_inbound": (("health",), ("108", "medical advice", "diagnosis")),
    "realestate_inbound": (("real_estate",), ("loans and documents", "what is available", "returns on investment")),
    "coaching_inbound": (("education",), ("marks or ranks",)),
    "local_inbound": (("local", "food"), ("confirm the time", "delivery time")),
    # Not an industry's enquiry job: the education industry's placement job (test_pipeline.py hires it).
    "placement_inbound": ((), ("never say a fee", "never promise anyone a job", "start date has passed")),
}


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail)[:300] if detail != '' and not ok else ''}")


def the_template(name: str, own_rules: tuple[str, ...]) -> None:
    print(f"\n{name}")
    t = templates.load(name)
    prompt = templates.system_prompt(t, "Sri Sai Example", "Nellore")
    parts = compose.sections(prompt)
    check("its prompt has Identity, Style, Task, Situations and Guardrails",
          list(parts) == ["Identity", "Style", "Task", "Situations", "Guardrails"], list(parts))
    check("nothing of solar's in it", not re.search(r"solar|subsid|rooftop|survey", prompt + repr(t), re.I),
          re.findall(r"solar|subsid|rooftop|survey", prompt + repr(t), re.I)[:5])
    check("the Situations are the general template's, word for word", parts["Situations"] == compose.sections(
        templates.system_prompt(templates.load("business_inbound"), "Sri Sai Example", "Nellore"))["Situations"])
    exact = t["exact_lines"]
    check("exact lines in English, Telugu, Hindi and Tamil, each with every line, in the same order",
          list(exact) == ["en", "te", "hi", "ta"] and all(list(exact[lang]) == list(exact["en"]) for lang in exact)
          and all(line.strip() for lines in exact.values() for line in lines.values()),
          {lang: len(lines) for lang, lines in exact.items()})
    quoted = set(re.findall(r'"([^"]+)"', parts["Guardrails"]))
    check("every English exact line is quoted in Guardrails, and every quoted line is an exact line",
          quoted == set(exact["en"].values()), quoted ^ set(exact["en"].values()))
    if "Areas outside the city" in exact["en"]:
        check("the place placeholder is in each language's areas line",
              all("<place>" in exact[lang]["Areas outside the city"] for lang in exact))
    check("Telugu, Hindi and Tamil are marked for native-speaker review",
          t["exact_lines_native_review"] == ["te", "hi", "ta"] and "native" in t["conversations_native_review"])
    check("a greeting example in every language it speaks",
          all(any(label == "Greeting" for label, _ in t["examples"][lang]) for lang in t["languages"]))
    guard = parts["Guardrails"].lower()
    check(f"its own rules: {', '.join(own_rules)}", all(rule.lower() in guard for rule in own_rules),
          [r for r in own_rules if r.lower() not in guard])
    check("never asks for Aadhaar, bank, card or OTP details", "aadhaar, bank, card or otp" in guard)
    keys = [d["key"] for d in t["details"]]
    check("its details: each key once, each with a label and an ask, never \"summary\" or \"outcome\"",
          len(keys) == len(set(keys)) and all(d["label"] and d["ask"] for d in t["details"])
          and not {"summary", "outcome"} & set(keys), keys)
    kinds = templates.enquiry_kinds(name)
    check("its own lead kinds, each with an icon that is drawn",
          kinds != templates.GENERAL_ENQUIRY_KINDS and all(f'name == "{icon}"' in ICONS for _, icon, _ in kinds),
          [icon for _, icon, _ in kinds if f'name == "{icon}"' not in ICONS])


def the_job(industry: str, template: str) -> None:
    job = catalogue.enquiry_job(industry)
    print(f"\n{industry}: hired, composed and loaded")
    check(f"the industry's enquiry job is on {template}", job.template == template and job.available, job.template)
    keys = [d["key"] for d in templates.load(template)["details"]]
    check("the details it always asks for are the template's", job.required and set(job.required) <= set(keys),
          (job.required, keys))
    draft = catalogue.starting_point(job)
    employee = {"name": "Asha", "job_type": job.key, "business_name": "Sri Sai Example", "languages": ["te", "en"],
                "opening_line": catalogue.opening_line(job, "te", "Sri Sai Example", "Nellore"),
                "steps": draft.steps, "never_say": draft.never_say, "script_strictness": "balanced",
                "voice": {"speaker": "priya"}, "service_areas": []}
    settings_, prompt = compose.compose(employee, draft.fields, {"name": "Asha's workspace", "city": "Nellore"})
    check("Identity: the employee and the business, in its city",
          "You are Asha, an AI phone assistant for Sri Sai Example," in prompt and "in Nellore" in prompt)
    asks = [d["ask"] for d in draft.fields if d["required"]]
    check("Task: its required details first, in order", "The details to collect, one at a time, skipping anything "
          "the caller already said: " + "; ".join(asks) in prompt, asks)
    check("Guardrails: the template's, and the job's own things never to do",
          compose.sections(templates.system_prompt(templates.load(template), "Sri Sai Example", "Nellore"))["Guardrails"]
          in prompt and all(r[0].lower() + r[1:] in prompt for r in draft.never_say))
    check("no solar anywhere in it", "solar" not in prompt.lower() and "subsid" not in prompt.lower())
    check("settings: its template and its details", settings_["template"] == template
          and [d["key"] for d in settings_["details"]] == keys and settings_["job"] == job.key)
    agent = from_version(load_settings(), {"settings": settings_, "system_prompt": prompt, "greeting_clip": ""},
                         [fact_from_row({"id": "00000000-0000-0000-0000-000000000001", "fact_key": "", "topic": "",
                                         "text": "Open 10 am to 8 pm, Monday to Saturday.", "keywords": [],
                                         "pinned": False, "source_note": "Typed by the owner"})], label="db:example")
    lines = len(templates.load(template)["exact_lines"]["en"])
    check(f"the phone agent loads it, every exact line in every language for the reply filter ({lines} x 4)",
          agent.system_prompt == prompt and agent.business == "Sri Sai Example"
          and len(agent.exact_line_texts) == lines * 4 and [d.key for d in agent.details] == keys,
          len(agent.exact_line_texts))


def the_leads_page() -> None:
    print("\nthe Leads page: what each caller asked about, by their employee's template, and where each detail goes")
    for template, summary, title in (
            ("clinic_inbound", "Wants an appointment with the dentist on Saturday.", "Appointment"),
            ("clinic_inbound", "Asked whether the blood test report is ready.", "Tests & scans"),
            ("realestate_inbound", "Looking for a 2 BHK flat near the highway.", "Flat"),
            ("realestate_inbound", "Wants to see the open plots in the new layout.", "Site visit request"),
            ("coaching_inbound", "Asked about a demo class for Class 10 maths.", "Demo class"),
            ("local_inbound", "Wants a table for six on Saturday night.", "Table booking"),
            ("business_inbound", "Wants a solar panel for the roof.", "General enquiry")):
        got = leads.enquiry({"summary": summary, "fields": {}, "template_key": template}, [])["title"]
        check(f"{template}: {summary!r} -> {title}", got == title, got)
    for key, kind in (("preferred_area", "place"), ("locality", "place"), ("budget", "money"),
                      ("preferred_time", "time"), ("visit_time", "time"), ("demo_time", "time"),
                      ("callback_time", "time"), ("problem", "need"), ("requirement", "need"), ("service", "need"),
                      ("course", "need"), ("name", "person")):
        if leads.kind_of(key) != kind:
            check(f"{key} is a {kind}", False, leads.kind_of(key))
    check("each new detail shows in its column: place, money, when or need, as its name says", True)


def the_go_live_checklist() -> None:
    print("\nthe go-live checklist: what an employee needs before its first call")
    job = catalogue.enquiry_job("health")
    draft = catalogue.starting_point(job)
    employee = {"name": "Asha", "job_type": job.key, "business_name": "Sri Sai Clinic", "languages": ["en"],
                "opening_line": catalogue.opening_line(job, "en", "Sri Sai Clinic", "Nellore"),
                "steps": draft.steps, "never_say": draft.never_say, "script_strictness": "balanced",
                "voice": {"speaker": "priya"}, "service_areas": []}
    workspace = {"name": "Asha's workspace", "city": "Nellore"}
    missing = compose.check(employee, draft.fields, workspace, 3, topics=set(), tested=False)
    check("no facts on offer, hours or address, no test call: all four asked for",
          missing == [what for _, _, what in compose.FACT_TOPICS] + [compose.TEST_CALL_MISSING], missing)
    check("  and the facts' own words count: 'open', 'road', 'we offer' say the topics",
          drafting.topics_in("Open 9 am to 6 pm, closed on Sunday.") >= {"hours"}
          and "location" in drafting.topics_in("We are at 12 MG Road, opposite the bus stand.")
          and "services" in drafting.topics_in("We offer general check-ups, dental care and physiotherapy."),
          [drafting.topics_in(t) for t in ("Open 9 am to 6 pm, closed on Sunday.", "We are at 12 MG Road.",
                                            "We offer general check-ups, dental care and physiotherapy.")])
    ready = {"services", "hours", "location"}
    check("  with them and its test call: ready", compose.check(employee, draft.fields, workspace, 3, topics=ready,
                                                                  tested=True) == [])
    check("  test calls off: no test call asked for", compose.check(employee, draft.fields, workspace, 3, topics=ready,
                                                                      tested=None) == [])
    check("  no detail it always asks: asked for", "at least one detail it always asks callers for" in compose.check(
          employee, [{**f, "required": False} for f in draft.fields], workspace, 3, topics=ready, tested=True))
    try:
        compose.compose(employee, draft.fields, workspace, 3, topics={"services"}, tested=True)
        held = False
    except compose.NotReady as exc:
        held = "opening hours" in str(exc) and "where it is" in str(exc)
    check("  going live without them: refused, saying what is missing", held)
    items = compose.checklist(employee, draft.fields, workspace, 3, {"hours"}, False)
    check("the review's list, ticked", [(i["label"], i["ok"]) for i in items] == [
          ("Business name and city", True), ("Employee's name, language and opening line", True), ("Call script", True),
          ("Details it collects", True), ("What you offer", False), ("Opening hours", True), ("Address", False),
          ("One test call", False)], items)
    check("  without test calls, no test-call line", all(i["label"] != "One test call"
                                                          for i in compose.checklist(employee, draft.fields, workspace, 3, ready, None)))
    check("a drafted greeting that sounds like an outgoing call is dropped for the template's",
          not drafting.answers_the_phone("Hello, this is {name} calling for {business}. How can I help you today?")
          and not drafting.answers_the_phone("Hi, {name} calling from {business}.")
          and drafting.answers_the_phone("Hello, {business}, this is {name}. How can I help you?")
          and drafting.answers_the_phone("Namaskaram, {business} nundi {name}. Meeku ela help cheyagalanu?"))
    from voice_agent.stt import keyterms_for, web_address
    check("a web address is not a business name: held back, ticked off, never a keyterm (18 Dec 2026)",
          "the business's name as callers say it, not its web address" in compose.check(
              {**employee, "business_name": "powerastrasolar.com -"}, draft.fields, workspace, 3)
          and not compose.checklist({**employee, "business_name": "powerastrasolar.com -"}, draft.fields, workspace, 3,
                                    ready, None)[0]["ok"]
          and keyterms_for("powerastrasolar.com -", ["Nellore"]) == ["Nellore"]
          and not web_address("Power Astra Solar") and web_address("www.example.in") and web_address("https://x.org"))
    gone_live = asyncio.run(employees._readiness(None, "e1", {"live_version_id": "v1"}, [], True))
    check("an employee that has been live: never held back again (republishing, a paused one resumed)",
          gone_live == (None, None), gone_live)


def main() -> None:
    for name, (industries, rules) in INDUSTRY_TEMPLATES.items():
        the_template(name, rules)
        for industry in industries:
            the_job(industry, name)
    the_leads_page()
    the_go_live_checklist()
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
