"""An employee as the phone agent runs it: the settings and the whole system prompt that "Go
live" (and every "Publish changes") freezes into a new employee_version.

    settings, prompt = compose(employee, fields, workspace)

The prompt is built, not generated: its template's hand-written Style and Guardrails sections
are kept word for word (they hold the exact lines and the rules tested on real calls), and the
owner's choices go around them:

    # Identity    the job's identity, with the employee's name, the business and its city
    # Company     the business's own instructions, shared by all its AI employees (workspaces.instructions,
                  29 Dec 2026), if it has any
    # Profile     the business profile: about, locations, hours, contact, how it likes callers spoken to
                  (workspaces.profile, 30 Dec 2026), if it has one
    # Business    this employee's own instructions (employees.instructions), if it has any
    # Batches     the Pipeline's courses and batches, if any (an employee on the placement job only)
    # Offerings   what the business offers, approved (offerings, migrations/0077, 30 Dec 2026): for every
                  industry, its own details; a price detail left out for an employee that never says one
    # Prices      how it talks about prices: the employee's or the business's price rule (voice_agent/prices.py,
                  29 Dec 2026)

The business is the employee's own business name (employees.business_name, set at hire step 2),
or the workspace's name for an employee that has none.
    # Style       the template's, as written
    # Task        how closely to follow the steps, the owner's steps, the details to collect,
                  and (unknown_action 'message', hire flow v2's drafts) taking a message when
                  the facts don't answer a question
    # Situations  the template's, as written, if it has one: what to do when the caller puts
                  a question off, corrects a check, cannot be made out
    # Conduct     the rules every AI employee follows (voice_agent/effective_prompt.UNIVERSAL_RULES, 29 Dec 2026)
    # Guardrails  the template's, as written, then each thing the owner said never to say

Everything the owner typed is one line of plain text by the time it is here (clean_line):
it cannot start a section of its own or break the prompt's layout.

The settings are what voice_agent/employee_db.py's from_version reads, plus the owner's
choices (name, voice, steps, never_say, strictness, job) kept for the record.
"""

from __future__ import annotations

import re
import unicodedata

from dashboard import catalogue, onboarding
from voice_agent import prices, templates
from voice_agent.effective_prompt import UNIVERSAL_RULES
from voice_agent.stt import web_address

SECTION = re.compile(r"^# (\w+)\s*$", re.M)
# Asked something its facts don't answer: 'confirm' adds nothing (the template's own line, "our
# team will confirm it on the callback", as every employee before hire flow v2); 'message' makes
# sure the team can call back with the answer.
UNKNOWN_LINES = {
    "confirm": "",
    "message": "When the caller asks something the FACTS don't answer, take a message: say the team will call back "
               "with the answer, and make sure you have their name and a good time to call, even if they only "
               "wanted information.",
}
STRICTNESS_LINES = {
    "flexible": "Use these steps as a guide: follow the caller's lead, and come back to them when it fits.",
    "balanced": "Keep to these steps, in order. Answer a question when it comes, then go back to the step you were on.",
    "strict": "Go through these steps in order, one at a time, and keep to them.",
}


# In a new employee's opening line until it has a business name (employees.create): the owner
# sees it at review, and it cannot go live with it.
BUSINESS_PLACEHOLDER = "[business name]"


# The go-live checklist (17 Dec 2026): before an employee first goes live, its facts must say what the
# business offers, when it is open and where it is (the questions callers ask most), and the owner must
# have talked to it once in a test call (when test calls are on). An employee that is live already is
# never held back by these: they are checked once, at the first go-live.
FACT_TOPICS = (("services", "What you offer", "a fact on what the business offers"),
               ("hours", "Opening hours", "a fact on its opening hours (and the days it is closed)"),
               ("location", "Address", "a fact on where it is: the address, or a landmark callers know"))
TEST_CALL_SECONDS = 15  # a test call this long, in which the owner spoke, counts as the one test call
TEST_CALL_MISSING = "one test call: talk to it from this page first"


class NotReady(ValueError):
    """What the employee still needs before it can go live, in words for the owner."""


def clean_line(text: str, limit: int) -> str:
    """One line of plain text: no control characters, no line breaks, single spaces, no
    leading markdown that would make it a heading or a list item, at most `limit` characters."""
    text = re.sub(r"\s+", " ", unicodedata.normalize("NFKC", text or ""))
    text = "".join(ch for ch in text if unicodedata.category(ch)[0] != "C").strip()
    return text.lstrip("#>*-+ ")[:limit].strip()


def sections(prompt: str) -> dict[str, str]:
    """The template prompt's sections by heading, each without its heading line."""
    parts = SECTION.split(prompt)
    return {parts[i]: parts[i + 1].strip() for i in range(1, len(parts) - 1, 2)}


def _sentence(text: str) -> str:
    return text if text[-1:] in ".?!" else text + "."


def task(steps: list[dict], fields: list[dict], strictness: str, unknown: str = "confirm") -> str:
    lines = [STRICTNESS_LINES.get(strictness, STRICTNESS_LINES["balanced"])]
    for n, step in enumerate(steps, 1):
        title = clean_line(step.get("title", ""), catalogue.LIMITS["title"]).rstrip(".:")
        body = clean_line(step.get("body", ""), catalogue.LIMITS["body"])
        if title and body:
            lines.append(f"{n}. {title}: {_sentence(body)}")
        elif title or body:
            lines.append(f"{n}. {_sentence(title or body)}")
    asked = [f for f in fields if not f.get("noted")]  # a noted one is never asked: the AI notes it from the call
    required = [f["ask"] or f["label"].lower() for f in asked if f["required"]]
    optional = [f["ask"] or f["label"].lower() for f in asked if not f["required"]]
    if required or optional:
        line = "The details to collect, one at a time, skipping anything the caller already said: "
        line += "; ".join(clean_line(x, catalogue.LIMITS["ask"]) for x in required) if required else ""
        if optional:
            line += (". Then, only if it fits naturally: " if required else "only if it fits naturally: ")
            line += "; ".join(clean_line(x, catalogue.LIMITS["ask"]) for x in optional)
        lines.append(_sentence(line))
    lines.append("If they only want information, answer and close without pushing for details.")
    if UNKNOWN_LINES.get(unknown):
        lines.append(UNKNOWN_LINES[unknown])
    return "\n".join(lines)


def style(text: str, chosen: str) -> str:
    """The template's Style section, with the owner's chosen script style (friendly, brief) added as one more line."""
    line = catalogue.STYLES.get(chosen, catalogue.STYLES["professional"])[2]
    return f"{text}\n- {line}" if line else text


def business_name(employee: dict, workspace: dict) -> str:
    """What callers hear the business called: the employee's own business name, else the
    workspace's name (an employee from before 0009 that was never given one)."""
    return clean_line(employee.get("business_name") or workspace.get("name", ""), catalogue.LIMITS["business"])


def renamed_opening(opening: str, old: str, new: str) -> str:
    """The opening line with the business's old name (or the placeholder) made `new`; the line
    as it was when it names neither (the owner wrote their own)."""
    for name in (old, BUSINESS_PLACEHOLDER):
        if name and name in opening:
            return opening.replace(name, new)
    return opening


def areas(employee: dict) -> list[str]:
    """Its "Areas you serve", tidied, each once, at most LIMITS["areas"]."""
    out: list[str] = []
    for area in employee.get("service_areas") or ():
        area = clean_line(area, catalogue.LIMITS["area"])
        if area and area.casefold() not in {a.casefold() for a in out}:
            out.append(area)
    return out[:catalogue.LIMITS["areas"]]


def check(employee: dict, fields: list[dict], workspace: dict, facts: int, *, topics: set[str] | None = None,
          tested: bool | None = None) -> list[str]:
    """What is missing before it can go live (empty: ready). With `topics` (the topics its enabled facts
    speak to) and `tested` (whether it has had its test call; None: not asked for), the go-live
    checklist's own items too: at the first go-live only (FACT_TOPICS)."""
    missing = []
    business = business_name(employee, workspace)
    if not business or onboarding.is_default_name(business):
        missing.append("the business's name (what callers hear it called)")
    elif web_address(business):
        missing.append("the business's name as callers say it, not its web address")
    if not clean_line(workspace.get("city", ""), 80):
        missing.append("the city the business is in")
    if not clean_line(employee.get("name", ""), catalogue.LIMITS["name"]):
        missing.append("the employee's name")
    opening = clean_line(employee.get("opening_line", ""), catalogue.LIMITS["opening"])
    if not opening:
        missing.append("an opening line")
    elif BUSINESS_PLACEHOLDER in opening:
        missing.append(f"the business's name in the opening line (in place of {BUSINESS_PLACEHOLDER})")
    if not employee.get("languages"):
        missing.append("a language")
    if not any(clean_line(s.get("title", "") or s.get("body", ""), 400) for s in employee.get("steps") or []):
        missing.append("at least one step in the call script")
    # The owner's own instructions (the Train page, the Instructions tab, the business's shared ones) are knowledge
    # it may use too.
    if not facts and not instructions_block(employee.get("instructions") or "") \
            and not instructions_block(workspace.get("instructions") or "", COMPANY_MAX):
        missing.append("at least one fact it may use, or your own instructions")
    if topics is not None:
        missing += [what for topic, _, what in FACT_TOPICS if topic not in topics]
        if not any(f.get("required") for f in fields):
            missing.append("at least one detail it always asks callers for")
    if tested is False:
        missing.append(TEST_CALL_MISSING)
    job = catalogue.job(employee.get("job_type", ""))
    if job is None or not job.available or not job.template:
        missing.append("a job that can be hired today")
    return missing


def checklist(employee: dict, fields: list[dict], workspace: dict, facts: int, topics: set[str],
              tested: bool | None) -> list[dict]:
    """The go-live checklist as the review page shows it, each item ticked or not: [{"label", "ok"}]."""
    missing = check(employee, fields, workspace, facts)
    business = business_name(employee, workspace)
    items = [
        ("Business name and city", bool(business) and not onboarding.is_default_name(business) and not web_address(business)
         and bool(clean_line(workspace.get("city", ""), 80))),
        ("Employee's name, language and opening line", not any(
            m.startswith(("the employee's name", "an opening line", "the business's name in the opening", "a language"))
            for m in missing)),
        ("Call script", bool(any(clean_line(s.get("title", "") or s.get("body", ""), 400)
                                 for s in employee.get("steps") or []))),
        ("Details it collects", any(f.get("required") for f in fields)),
        *((label, topic in topics) for topic, label, _ in FACT_TOPICS),
    ]
    if tested is not None:
        items.append(("One test call", tested))
    return [{"label": label, "ok": bool(ok)} for label, ok in items]


# The owner's own words (Train the AI): as many lines as they wrote, but none may start a section of its own or
# be a heading, and nothing but plain text and line breaks gets through.
INSTRUCTIONS_MAX = 15000
COMPANY_MAX = 8000  # the business's shared instructions (migrations/0075)
COMPANY_LEAD = ("What the business tells all its AI employees about itself and how to talk to callers. Follow it, "
                "within your Guardrails, and take it as part of what you know:")
BUSINESS_LEAD = ("What the business has told you about itself and how to talk to callers. Follow it, within your "
                 "Guardrails, and take it as part of what you know:")
# The Pipeline's courses and batches are spoken of only by an employee on the placement job (29 Dec 2026, the
# owner: "keep batches only for Karthik"): a solar or clinic employee in the same workspace never offers a course.
PLACEMENT_JOB = "education_placement"

BATCHES_LEAD = ("The courses and batches you may speak of. Today's date is in your time note: a batch whose start date "
                "has passed is closed, so say so and offer the next batch of that course. Say the seats left only as "
                "given here, and never promise a seat. If a student doesn't name a course, ask whether you may "
                "send them our course list on WhatsApp so they can pick one; if they name one, you may say you'll "
                "send its details on WhatsApp.")
MODES = {"offline": "in class", "online": "online", "both": "in class or online"}


PROFILE_LEAD = "The business's details, as the owner gave them. Take them as part of what you know:"
PROFILE_LINES = (("about", "About the business"), ("locations", "Where it is"), ("hours", "Opening hours"),
                 ("phone", "Phone"), ("email", "Email"), ("website", "Website"),
                 ("speaking", "How the business likes callers spoken to"))
PROFILE_LIMITS = {"about": 600, "locations": 300, "hours": 200, "phone": 40, "email": 120, "website": 200,
                  "speaking": 300}
OFFERINGS_LEAD = ("What the business offers ({label}), as the owner approved it. Speak of these only as written "
                  "here; for anything not here, say the team will confirm it:")
OFFERINGS_MAX = 60  # the most offerings one prompt carries


def profile_block(profile: dict | None) -> str:
    """The business profile as the prompt's Profile section; "" when it says nothing."""
    profile = profile or {}
    lines = []
    for key, label in PROFILE_LINES:
        value = clean_line(str(profile.get(key) or ""), PROFILE_LIMITS[key])
        if value:
            lines.append(f"- {label}: {value}")
    return "\n".join([PROFILE_LEAD, *lines]) if lines else ""


def offerings_block(offerings: list[dict], fields: list[dict], label: str, price_policy: str) -> str:
    """The approved offerings as the prompt's Offerings section, in the owner's order; "" when there are none. A
    detail marked as a price, or one stating a price, is left out for an employee that never says one ('team')."""
    lines = []
    for o in offerings[:OFFERINGS_MAX]:
        name = clean_line(o.get("name", ""), 120)
        if not name or o.get("status", "approved") != "approved":
            continue
        head = name + (f" ({clean_line(o['category'], 60)})" if clean_line(o.get("category", ""), 60) else "")
        parts = []
        description = clean_line(o.get("description", ""), 600).rstrip(".")
        if description and not (price_policy == "team" and prices.is_price_fact("", description)):
            parts.append(description + ".")
        details = o.get("details") or {}
        bits = []
        for f in fields:
            value = clean_line(str(details.get(f.get("key", "")) or ""), 200).rstrip(".")
            if not value:
                continue
            if price_policy == "team" and (f.get("price") or prices.is_price_fact("", value)):
                continue
            bits.append(f"{clean_line(f.get('label', ''), 40)}: {value}")
        if bits:
            parts.append("; ".join(bits) + ".")
        lines.append(f"- {head}" + (": " + " ".join(parts) if parts else ""))
    lead = OFFERINGS_LEAD.format(label=clean_line(label, 40).lower() or "products and services")
    return "\n".join([lead, *lines]) if lines else ""


def instructions_block(text: str, limit: int = INSTRUCTIONS_MAX) -> str:
    """The owner's instructions as the prompt's Business section: line breaks kept (at most one empty line in a
    row), each line tidied, no control characters, no heading marks at a line's start, at most `limit` characters."""
    text = unicodedata.normalize("NFKC", text or "").replace("\r\n", "\n").replace("\r", "\n")
    lines: list[str] = []
    for raw in text.split("\n"):
        line = "".join(ch for ch in raw if unicodedata.category(ch)[0] != "C" or ch == "\t").replace("\t", " ")
        line = re.sub(r" {2,}", " ", line).strip()
        line = re.sub(r"^#+\s*", "", line)  # "# Task" in their words would start a section of its own
        if line or (lines and lines[-1]):
            lines.append(line)
    return "\n".join(lines).strip()[:limit].strip()


def date_words(d) -> str:
    return f"{d.day} {d.strftime('%B')} {d.year}"


def batches_block(batches: list[dict]) -> str:
    """The workspace's batches as the prompt's Batches section, earliest first; "" when there are none."""
    lines = []
    for b in sorted(batches, key=lambda b: (b["starts_on"], b.get("course", ""))):
        course = clean_line(b.get("course", ""), 80)
        if not course:
            continue
        parts = [f"starts {date_words(b['starts_on'])}"]
        if clean_line(b.get("timing", ""), 80):
            parts.append(clean_line(b["timing"], 80))
        parts.append(MODES.get(b.get("mode", ""), "in class"))
        if b.get("seats_total"):
            parts.append(f"{int(b.get('seats_left') or 0)} of {int(b['seats_total'])} seats left")
        if clean_line(b.get("note", ""), 200):
            parts.append(clean_line(b["note"], 200))
        lines.append(f"- {course}: " + ", ".join(parts) + ".")
    return "\n".join([BATCHES_LEAD, *lines]) if lines else ""


def compose(employee: dict, fields: list[dict], workspace: dict, facts: int = 1, *, topics: set[str] | None = None,
            tested: bool | None = None, batches: list[dict] | None = None,
            offerings: list[dict] | None = None) -> tuple[dict, str]:
    """(settings, system_prompt) for `employee` (an employees row as a dict), its `fields`
    (employee_fields rows, in order) in `workspace` ({"name", "city"}). NotReady if it lacks
    something; ValueError if its template is broken. The owner's own instructions
    (employees.instructions) and the workspace's `batches` (pipeline_batches rows), if any, are its
    "# Business" and "# Batches" sections (the Pipeline's Train the AI page, 25 Dec 2026). The workspace's
    profile and its approved `offerings` (with its offer_label and offer_fields) are "# Profile" and "# Offerings"
    (30 Dec 2026)."""
    approved = [o for o in offerings or [] if o.get("status", "approved") == "approved"]
    missing = check(employee, fields, workspace, facts + len(batches or []) + len(approved), topics=topics,
                    tested=tested)
    if missing:
        raise NotReady("Before it can go live, it needs " + ", ".join(missing) + ".")
    job = catalogue.job(employee["job_type"])
    template = templates.load(job.template)
    business = business_name(employee, workspace)
    city = clean_line(workspace["city"], 80)
    name = clean_line(employee["name"], catalogue.LIMITS["name"])
    parts = sections(templates.system_prompt(template, business, city))
    if not {"Style", "Guardrails"} <= parts.keys():
        raise ValueError(f"{job.template}: its prompt has no Style or Guardrails section")
    guardrails = parts["Guardrails"]
    rules = [clean_line(r, catalogue.LIMITS["rule"]).rstrip(".") for r in employee.get("never_say") or []]
    rules = [r for r in rules if r][:catalogue.LIMITS["rules"]]
    if rules:
        guardrails += "\n" + "\n".join(f"- The business asks you never to do this: {r[0].lower() + r[1:]}." for r in rules)
    identity = job.identity.format(name=name, business=business, city=city)
    company_text = instructions_block(workspace.get("instructions") or "", COMPANY_MAX)
    business_text = instructions_block(employee.get("instructions") or "")
    batches_text = batches_block(batches or [])
    price_policy = prices.policy_of(employee.get("price_policy"), workspace.get("price_policy"))
    profile_text = profile_block(workspace.get("profile"))
    offerings_text = offerings_block(approved, workspace.get("offer_fields") or [], workspace.get("offer_label") or "",
                                     price_policy)
    prompt = "\n\n".join([
        f"# Identity\n{identity}",
        *([f"# Company\n{COMPANY_LEAD}\n{company_text}"] if company_text else []),
        *([f"# Profile\n{profile_text}"] if profile_text else []),
        *([f"# Business\n{BUSINESS_LEAD}\n{business_text}"] if business_text else []),
        *([f"# Batches\n{batches_text}"] if batches_text else []),
        *([f"# Offerings\n{offerings_text}"] if offerings_text else []),
        f"# Prices\n{prices.RULES[price_policy]}",
        f"# Style\n{style(parts['Style'], employee.get('script_style') or 'professional')}",
        f"# Task\n{task(employee.get('steps') or [], fields, employee.get('script_strictness', 'balanced'), employee.get('unknown_action') or 'confirm')}",
        # What to do when the caller puts a question off, corrects a check, ... (10 Dec 2026)
        *([f"# Situations\n{parts['Situations']}"] if parts.get("Situations") else []),
        f"# Conduct\n{UNIVERSAL_RULES}",
        f"# Guardrails\n{guardrails}",
    ])
    voice = catalogue.voice((employee.get("voice") or {}).get("speaker", ""))
    settings = {
        "template": job.template,
        "business": business,
        "city": city,
        "greeting": clean_line(employee["opening_line"], catalogue.LIMITS["opening"]),
        "languages": list(employee["languages"]),
        "details": [{"key": f["key"], "label": clean_line(f["label"], catalogue.LIMITS["label"]),
                     "ask": clean_line(f["ask"] or f["label"].lower(), catalogue.LIMITS["ask"]),
                     **({"noted": True} if f.get("noted") else {})} for f in fields],
        "web_search": bool(template.get("web_search", False)),
        "keeps_locality": bool(template.get("keeps_locality", False)),
        "refusal_line": bool(template.get("refusal_line", True)),
        "areas": areas(employee),  # Sarvam keyterms when STT_KEYTERMS is on (voice_agent/stt.py)
        # The owner's choices, for the record (and for the agent, once it reads them).
        "name": name,
        "job": job.key,
        "voice": {"backend": voice.backend, "speaker": voice.key},
        "strictness": employee.get("script_strictness", "balanced"),
        "steps": [{"title": clean_line(s.get("title", ""), catalogue.LIMITS["title"]),
                   "body": clean_line(s.get("body", ""), catalogue.LIMITS["body"])} for s in employee.get("steps") or []],
        "never_say": rules,
        "price_policy": price_policy,
    }
    if (employee.get("script_style") or "professional") != "professional":  # older versions: settings as they were
        settings["style"] = employee["script_style"]
    if (employee.get("unknown_action") or "confirm") != "confirm":  # employees before v2: settings as they were
        settings["unknown_action"] = employee["unknown_action"]
    return settings, prompt
