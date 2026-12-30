"""The hire flow's assistant: turning a business's pages into facts, drafting a job from the
owner's own words, and changing a call script as the owner asks.

    assistant = make_assistant("sarvam", api_key=key)   # ASSISTANT: off, fake or sarvam
    drafts = await assistant.facts(passages, meter)     # [FactDraft]: text, source, flag
    draft = await assistant.draft_job(words, business, city, start, meter)   # catalogue.Draft
    steps, note = await assistant.rewrite(steps, "ask if it's a home or a shop first", meter)
    raw = await assistant.draft_employee(sources, topics, meter)   # hire flow v2 (dashboard/drafting.py)

`meter` (dashboard/usage.py) counts each request against the workspace's daily limit and logs
it; past the limit, facts fall back to the rules and drafting or rewriting raises LimitReached.

off (the default in production): facts are the passages the website reader cut (as they
  are), flagged by the rules below; drafting and rewriting say they are not available.
fake (the default on a laptop, and the tests): the same facts, and drafts and rewrites made by
  fixed rules, so every screen works with no request anywhere. Nothing it writes is meant to
  be good; it is there to show where the real one's answer goes.
sarvam: Sarvam's chat API with the dashboard's SARVAM_API_KEY and the phone agent's model
  (qwen38-27b, thinking off; ASSISTANT_MODEL to change it). Every request costs money: it is
  not used until the owner of this project turns it on. Its answers are checked (JSON of the expected shape, within the limits) and
  anything else is dropped; its facts are flagged by the rules as well as by it.

Whatever it writes is shown to the owner to keep, change or drop before any caller hears it.
Hire flow v2's draft (draft_employee) is checked by plain code before it is even shown: every
fact must quote its source word for word and carry only numbers its quote has
(dashboard/drafting.py, dashboard/grounding.py). Off and the stand-in draft nothing there
(None): the rules draft instead, for free.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass

from dashboard import catalogue
from dashboard.compose import clean_line
from dashboard.usage import LimitReached
from voice_agent.style import LANGUAGE_NAMES

log = logging.getLogger(__name__)

MODES = ("off", "fake", "sarvam")
TIMEOUT_S = 60
MAX_FACTS_PER_SOURCE = 60
MAX_PASSAGES_PER_REQUEST = 40

# Claims a caller may hear as a promise, or figures to check are still true. A "promise" starts
# unticked: the owner ticks it if they mean it. A "check" starts ticked, flagged.
RISKS = (
    ("promise", re.compile(r"\b(?:save|saves|saving|savings|reduce|reduces|cut|cuts|lower)\b[^.]{0,50}?\d{1,3}\s?%"
                           r"|\d{1,3}\s?%\s*(?:saving|savings|off|less|lower|cheaper)", re.I),
     "A saving callers may hear as a promise"),
    ("promise", re.compile(r"\bguarantee", re.I), "A guarantee"),
    ("promise", re.compile(r"\bzero\b[^.]{0,25}\bbills?\b|\bfree (?:electricity|power)\b|\bno (?:electricity |power )?bills?\b",
                           re.I), "A promise about their bill"),
    ("promise", re.compile(r"\b(?:within|in just|in only)\s+\d+\s*(?:hours?|days?|weeks?)\b|\bsame[- ]day\b", re.I),
     "A promise about time"),
    ("promise", re.compile(r"\b(?:cheapest|lowest price|number one|no\.\s?1|#1|best in)\b|\b100\s?%", re.I),
     "A claim to be the best or cheapest"),
    ("check", re.compile(r"₹\s?\d|\brs\.?\s?\d|\b\d[\d,]*\s?(?:rupees|/-)|\blakh", re.I), "A price or amount: check it is current"),
)


@dataclass
class FactDraft:
    text: str
    source: str
    flag: str = ""  # why the owner should check it, or ""
    enabled: bool = True


class NotAvailable(RuntimeError):
    """The assistant is off: there is no one to draft or rewrite."""


def risk(text: str) -> tuple[str, bool]:
    """(why to check it, whether it starts ticked) by the rules; ("", True) when nothing is found."""
    for kind, pattern, why in RISKS:
        if pattern.search(text):
            return why, kind != "promise"
    return "", True


def flagged(text: str, source: str, flag: str = "") -> FactDraft:
    why, on = risk(text)
    if flag and not why:
        return FactDraft(text, source, clean_line(flag, 120), False)
    return FactDraft(text, source, why, on)


def clean_steps(steps: object) -> list[dict]:
    out = []
    for step in steps if isinstance(steps, list) else []:
        if not isinstance(step, dict):
            continue
        title = clean_line(str(step.get("title", "")), catalogue.LIMITS["title"])
        body = clean_line(str(step.get("body", "")), catalogue.LIMITS["body"])
        if title or body:
            out.append({"title": title, "body": body})
    return out[:catalogue.LIMITS["steps"]]


# ------------------------------------------------------------------ off and fake


class RulesAssistant:
    """ASSISTANT=off: the website reader's passages as facts, flagged by the rules."""
    mode = "off"
    drafts = False

    async def facts(self, passages: list[dict], meter=None) -> list[FactDraft]:
        return [flagged(clean_line(p["text"], catalogue.LIMITS["fact"]), p["source"])
                for p in passages[:MAX_FACTS_PER_SOURCE] if clean_line(p["text"], 10)]

    async def draft_job(self, words: str, business: str, city: str, start: catalogue.Draft,
                        meter=None) -> catalogue.Draft:
        raise NotAvailable("Describing a job in your own words needs the assistant, which is not turned on yet.")

    async def rewrite(self, steps: list[dict], instruction: str, meter=None) -> tuple[list[dict], str]:
        raise NotAvailable("Changing the script in your own words needs the assistant, which is not turned on yet.")

    async def draft_employee(self, sources: list, topics: list[str], meter=None, *, city: str = "") -> dict | None:
        """None: the rules draft (dashboard/drafting.py rules_draft), with no request."""
        return None

    async def draft_campaign(self, brief: dict, meter=None) -> dict:
        raise NotAvailable("Drafting a script with AI needs the assistant, which is not turned on yet. Start from "
                           "the script shown, and change it in your own words.")


class FakeAssistant(RulesAssistant):
    """ASSISTANT=fake: answers by fixed rules, so the screens work with no request anywhere."""
    mode = "fake"
    drafts = True

    @staticmethod
    async def _count(meter, kind: str, *, strict: bool = True) -> bool:
        """Counted like a real request; False (or LimitReached, if strict) past the limit."""
        if meter is None:
            return True
        try:
            await meter.check()
        except LimitReached:
            if strict:
                raise
            return False
        await meter.record(kind, model="fake")
        return True

    async def facts(self, passages: list[dict], meter=None) -> list[FactDraft]:
        await self._count(meter, "facts", strict=False)
        return await super().facts(passages)

    async def draft_job(self, words: str, business: str, city: str, start: catalogue.Draft,
                        meter=None) -> catalogue.Draft:
        await self._count(meter, "draft")
        words = clean_line(words, catalogue.LIMITS["body"])
        steps = [dict(s) for s in start.steps]
        steps.insert(1, {"title": "What this job is for", "body": words})
        return catalogue.Draft(steps=steps[:catalogue.LIMITS["steps"]], fields=[dict(f) for f in start.fields],
                               never_say=list(start.never_say))

    async def draft_employee(self, sources: list, topics: list[str], meter=None, *, city: str = "") -> dict | None:
        """Counted like the real request, then None: the rules draft it, as with the assistant off."""
        await self._count(meter, "draft")
        return None

    async def draft_campaign(self, brief: dict, meter=None) -> dict:
        """Counted like the real request; the kind's starting script with the owner's words as its
        first question, and the first fact as the answer to "tell me more"."""
        await self._count(meter, "draft")
        draft = dict(brief["start"])
        if brief.get("words"):
            draft["questions"] = [clean_line(brief["words"], 200)] + list(draft.get("questions") or [])
        if brief.get("facts"):
            draft["objections"] = [{"if": "Tell me more", "say": clean_line(brief["facts"][0], 300)}] \
                + list(draft.get("objections") or [])
        return draft

    async def rewrite(self, steps: list[dict], instruction: str, meter=None) -> tuple[list[dict], str]:
        await self._count(meter, "rewrite")
        instruction = clean_line(instruction, catalogue.LIMITS["body"])
        title = " ".join(instruction.split()[:6]).rstrip(".,")
        new = [dict(s) for s in steps]
        new.insert(min(1, len(new)), {"title": title, "body": instruction})
        return new[:catalogue.LIMITS["steps"]], f"Added a step: {title}."


# ------------------------------------------------------------------ the LLM

FACTS_PROMPT = """You help a small business set up the AI assistant that answers its phone.
You get passages from the business's own website or brochure, numbered. Turn them into short facts the assistant may tell callers.

Rules:
- Use only what the passages say. Never add, guess or generalise.
- One fact per idea, one or two plain sentences, at most 40 words. Keep every number, price and condition exactly as written.
- Leave out navigation, testimonials, contact forms, cookie notices and anything that is not about the business.
- Mark a fact as risky when a caller could hear it as a promise (savings, guarantees, a zero bill, a time, being the best or cheapest), saying why in a few words.

Answer with JSON only: {"facts": [{"text": "...", "from": <passage number>, "risk": "" or "why"}]}"""

DRAFT_PROMPT = """You help a small business set up the AI assistant that answers its phone.
The owner described, in their own words, the job they want done. Write its call script.

Rules:
- 3 to 8 steps, each a short title and one or two plain sentences saying what the assistant does.
- The assistant never invents facts, prices or promises; it takes the caller's details and the team calls back.
- Details to collect: 2 to 8, each a short label and how to ask for it; mark the ones every call must get as required.
- Things it must never say or promise: 0 to 6, each a few words.

Answer with JSON only: {"steps": [{"title": "...", "body": "..."}], "fields": [{"label": "...", "ask": "...", "required": true}], "never_say": ["..."]}"""

REWRITE_PROMPT = """You help a small business change the call script of the AI assistant that answers its phone.
You get the script's steps and the change the owner asked for. Make that change and nothing else; keep the other steps' words.

Rules:
- At most 12 steps, each a short title and one or two plain sentences.
- Never add facts, prices or promises the owner did not write.

Answer with JSON only: {"steps": [{"title": "...", "body": "..."}], "note": "one sentence saying what changed"}"""


DRAFT_EMPLOYEE_PROMPT = """You help a small business set up the AI assistant that answers its phone.
You get numbered sources: [0] is the owner's own description of the business and of the job; the others, if any, are passages from the business's website. Draft the assistant from these sources and nothing else.

Rules:
- Use only what the sources say. Never add, guess, round, convert or generalise, and nothing from what you know about other businesses.
- facts: what the assistant may tell callers about the business: services, prices, hours, location, contact, and anything else a caller would want to know. One idea per fact, one or two plain sentences, at most 40 words. Copy every number, price, time and phone number exactly as the source writes it.
  For each fact, "quote" is the exact words of ONE source it comes from, copied character for character (at most 40 words), and "from" is that source's number.
  Leave out instructions to the assistant (how to answer, what to ask), navigation, testimonials, forms and cookie notices.
  "risk" says, in a few words, why a caller could hear the fact as a promise (a saving, a guarantee, a time, being the best or cheapest); otherwise "".
- missing: what callers of this business will surely ask that the sources do not answer, such as opening hours, the address or prices. Each is a short question to the owner. Never answer one yourself.
- topic of a fact or a missing item: one of TOPICS.
- industry: one of INDUSTRIES.
- business_name: the business's name exactly as a source writes it, or "".
- languages: the languages the owner asks it to speak, from LANGUAGES, the one it starts in first; [] if the owner does not say.
- greeting: what it says when it answers the phone: one or two short sentences, in the first of those languages (English if none), with {name} for its own name and {business} for the business's. The caller rang the business, so it answers for it ("Hello, {business}, this is {name}. How can I help you?"), never "calling for" or "calling from". No facts and no numbers in it.
- job: what the owner wants the assistant to do, in one plain English sentence.
- fields: 0 to 5 details to collect from callers beyond their name, what they need and a callback time, that the owner asks for or that this kind of business clearly needs: a short label, how to ask for it, and whether every call must get it.
- never_say: 0 to 4 things the owner says it must never say or promise.

Answer with JSON only: {"industry": "...", "business_name": "...", "languages": ["..."], "greeting": "...", "job": "...", "facts": [{"topic": "...", "text": "...", "quote": "...", "from": 0, "risk": ""}], "missing": [{"topic": "...", "question": "..."}], "fields": [{"label": "...", "ask": "...", "required": false}], "never_say": ["..."]}"""

MORE_FACTS_PROMPT = """You help a small business set up the AI assistant that answers its phone.
You get more numbered passages from the business's website. Turn them into facts the assistant may tell callers.

Rules:
- Use only what the passages say. Never add, guess, round, convert or generalise.
- One idea per fact, one or two plain sentences, at most 40 words. Copy every number, price, time and phone number exactly as the passage writes it.
- "quote" is the exact words of ONE passage the fact comes from, copied character for character (at most 40 words), and "from" is that passage's number.
- Leave out navigation, testimonials, forms, cookie notices and anything that is not about the business.
- "risk" says, in a few words, why a caller could hear the fact as a promise; otherwise "".
- topic: one of TOPICS.

Answer with JSON only: {"facts": [{"topic": "...", "text": "...", "quote": "...", "from": 1, "risk": ""}]}"""


CAMPAIGN_PROMPT = """You help a small business write the script its AI phone assistant follows on outgoing calls
of one campaign. The assistant has already said who it is and that it is an AI; you write what comes next.

Rules:
- "opening": one or two short sentences, at most 30 words: why we are calling, then ask if it is a good time.
  It may use {name} for the person's name and {offer} for what the calls are about.
- "questions": 0 to 4 short questions that find out if the person needs this and what matters to them. One idea
  each. None that ask for money, card, bank or ID details.
- "objections": 2 to 5 things people commonly say on such calls, each with a short, polite answer (at most 30
  words) that acknowledges it and moves to the goal or accepts the no.
- "rules": 0 to 3 things this business's assistant must never say or promise on these calls.
- Use only the business's facts and the owner's words. Never add a price, discount, number, date, guarantee or
  offer that they do not state. Never pressure, never exaggerate.
- Write the opening and the answers in the language asked for (in its own script); questions and rules in the
  same language.

Answer with JSON only: {"opening": "...", "questions": ["..."], "objections": [{"if": "...", "say": "..."}], "rules": ["..."]}"""


def json_object(text: str) -> dict | None:
    """The first JSON object in a reply (in or out of a ```json fence), or None."""
    text = (text or "").strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        value = json.loads(text[start:end + 1])
    except ValueError:
        return None
    return value if isinstance(value, dict) else None


class LlmAssistant:
    """ASSISTANT=sarvam: every call below is a paid request."""
    drafts = True

    def __init__(self, llm, mode: str) -> None:
        self.llm = llm  # anything with complete(messages, max_tokens=, temperature=) -> str
        self.mode = mode

    async def _ask(self, system: str, user: str, max_tokens: int, kind: str, meter=None) -> dict | None:
        """The reply's JSON object, or None. LimitReached, before any request, past the limit."""
        if meter is not None:
            await meter.check()
        found = None
        try:
            reply = await asyncio.wait_for(self.llm.complete(
                [{"role": "system", "content": system}, {"role": "user", "content": user}],
                max_tokens=max_tokens, temperature=0.0), TIMEOUT_S)
            found = json_object(reply)
            if found is None:
                log.warning("assistant: the reply had no JSON object (%d characters)", len(reply or ""))
        except Exception as exc:  # noqa: BLE001 - the owner gets a message, the log the reason
            log.warning("assistant: the request failed (%s: %s)", type(exc).__name__, str(exc)[:200])
        if meter is not None:
            usage = getattr(self.llm, "last_usage", None)
            await meter.record(kind, model=str(getattr(self.llm, "model", "")),
                               input_tokens=int(getattr(usage, "prompt_tokens", 0) or 0),
                               output_tokens=int(getattr(usage, "completion_tokens", 0) or 0), ok=found is not None)
        return found

    async def facts(self, passages: list[dict], meter=None) -> list[FactDraft]:
        drafts: list[FactDraft] = []
        for first in range(0, min(len(passages), MAX_FACTS_PER_SOURCE * 2), MAX_PASSAGES_PER_REQUEST):
            batch = passages[first:first + MAX_PASSAGES_PER_REQUEST]
            numbered = "\n".join(f"[{n}] ({p['source']}) {clean_line(p['text'], 1200)}" for n, p in enumerate(batch, 1))
            try:
                found = await self._ask(FACTS_PROMPT, numbered, 2500, "facts", meter)
            except LimitReached:
                found = None
            if found is None:
                drafts.extend(await RulesAssistant().facts(batch))  # the passages as they are
                continue
            for item in found.get("facts") or []:
                if not isinstance(item, dict):
                    continue
                text = clean_line(str(item.get("text", "")), catalogue.LIMITS["fact"])
                origin = item.get("from")
                if not text or not isinstance(origin, int) or not 1 <= origin <= len(batch):
                    continue
                drafts.append(flagged(text, batch[origin - 1]["source"], str(item.get("risk") or "")))
        return drafts[:MAX_FACTS_PER_SOURCE]

    async def draft_job(self, words: str, business: str, city: str, start: catalogue.Draft,
                        meter=None) -> catalogue.Draft:
        found = await self._ask(DRAFT_PROMPT, f"Business: {business}, {city}\nThe job, in the owner's words: "
                                f"{clean_line(words, catalogue.LIMITS['description'])}", 1500, "draft", meter)
        steps = clean_steps((found or {}).get("steps"))
        if not steps:
            raise NotAvailable("The assistant could not draft that job just now. Try again, or start from a ready-made job.")
        fields = []
        for item in (found.get("fields") or [])[:8]:
            if isinstance(item, dict) and clean_line(str(item.get("label", "")), catalogue.LIMITS["label"]):
                fields.append({"label": clean_line(str(item["label"]), catalogue.LIMITS["label"]),
                               "ask": clean_line(str(item.get("ask", "")), catalogue.LIMITS["ask"]),
                               "required": item.get("required") is True})
        never = [clean_line(str(r), catalogue.LIMITS["rule"]) for r in (found.get("never_say") or [])[:6]]
        return catalogue.Draft(steps=steps, fields=fields or [dict(f) for f in start.fields],
                               never_say=[r for r in never if r] or list(start.never_say))

    async def draft_campaign(self, brief: dict, meter=None) -> dict:
        """The script as the model wrote it (dashboard/campaigns.py checks it against the facts)."""
        facts = "\n".join(f"- {clean_line(f, 300)}" for f in brief.get("facts") or [])
        user = (f"Business: {brief['business']}\nCampaign: {brief['kind']}\nGoal of the calls: {brief['goal']}\n"
                f"What the calls are about: {brief['offer']}\n"
                + (f"The owner's notes: {clean_line(brief['words'], 600)}\n" if brief.get("words") else "")
                + f"Language of the opening and answers: {brief['language']}\n"
                + f"The business's facts:\n{facts or '(none yet)'}\n"
                + f"A starting script for this kind of campaign: {json.dumps(brief['start'], ensure_ascii=False)}")
        found = await self._ask(CAMPAIGN_PROMPT, user, 1500, "draft", meter)
        if found is None:
            raise NotAvailable("The assistant could not draft the script just now. Try again, or change the script "
                               "shown in your own words.")
        return found

    async def rewrite(self, steps: list[dict], instruction: str, meter=None) -> tuple[list[dict], str]:
        current = json.dumps({"steps": steps}, ensure_ascii=False)
        found = await self._ask(REWRITE_PROMPT, f"The script: {current}\nThe change: "
                                f"{clean_line(instruction, catalogue.LIMITS['body'])}", 1500, "rewrite", meter)
        new = clean_steps((found or {}).get("steps"))
        if not new:
            raise NotAvailable("The assistant could not make that change just now. Try again, or edit the steps yourself.")
        return new, clean_line(str(found.get("note", "")), 200)


    async def draft_employee(self, sources: list, topics: list[str], meter=None, *, city: str = "") -> dict | None:
        """The draft as the model wrote it (dashboard/drafting.py checks it): one request for the
        owner's words and the first passages, one more for the rest. NotAvailable when the first
        fails; a later one that fails only leaves its facts out."""
        from dashboard.drafting import PASSAGES_PER_REQUEST  # noqa: PLC0415 - drafting imports this module

        def numbered(batch) -> str:
            return "\n".join(f"[{s.n}] ({'The owner' if s.n == 0 else s.label}) {s.text}" for s in batch)

        names = ", ".join(f"{i.key} ({i.name})" for i in catalogue.INDUSTRIES if i.available)
        codes = ", ".join(f"{code} ({name})" for code, name in LANGUAGE_NAMES.items())
        system = (DRAFT_EMPLOYEE_PROMPT.replace("TOPICS", ", ".join(topics)).replace("INDUSTRIES", names)
                  .replace("LANGUAGES", codes))
        first = sources[:PASSAGES_PER_REQUEST + 1]
        found = await self._ask(system, (f"The business is in {clean_line(city, 80)}.\n" if city else "")
                                + numbered(first), 3500, "draft", meter)
        if found is None:
            raise NotAvailable("The assistant could not draft your employee just now. Try again, or start from a "
                               "ready-made template.")
        rest = sources[len(first):]
        if rest:
            try:
                more = await self._ask(MORE_FACTS_PROMPT.replace("TOPICS", ", ".join(topics)), numbered(rest), 2500,
                                       "facts", meter)
            except LimitReached:
                more = None
            if more is not None and isinstance(found.get("facts"), list):
                found["facts"] += [f for f in more.get("facts") or [] if isinstance(f, dict)]
        return found


ASSISTANT_TEMPERATURE = 0.0
ASSISTANT_MAX_TOKENS = 2500


def describe(mode: str, model: str = "") -> dict:
    """What make_assistant(mode, model=model) will use, for the Runtime tab, from the same constants. No key."""
    if mode in ("off", "fake") or mode not in MODES:
        return {"mode": mode if mode in ("off", "fake") else "unknown"}
    from voice_agent.llm import DEFAULT_MODELS
    return {"mode": mode, "provider": "sarvam", "model": model or DEFAULT_MODELS["sarvam"], "model_set": bool(model),
            "temperature": ASSISTANT_TEMPERATURE, "max_tokens": ASSISTANT_MAX_TOKENS}


def make_assistant(mode: str, *, api_key: str = "", model: str = ""):
    """The assistant ASSISTANT names; ValueError for an unknown mode or a missing key."""
    if mode == "off":
        return RulesAssistant()
    if mode == "fake":
        return FakeAssistant()
    if mode not in MODES:
        raise ValueError(f"ASSISTANT must be one of {MODES}")
    if not api_key:
        raise ValueError(f"ASSISTANT={mode} needs SARVAM_API_KEY")
    from voice_agent.llm import DEFAULT_MODELS, SarvamLLM  # only when the LLM is on
    return LlmAssistant(SarvamLLM(api_key, model=model or DEFAULT_MODELS["sarvam"], temperature=ASSISTANT_TEMPERATURE,
                                  max_tokens=ASSISTANT_MAX_TOKENS), mode)
