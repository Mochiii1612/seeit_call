"""The hire flow's assistant: turning a business's pages into facts, drafting a job from the
owner's own words, and changing a call script as the owner asks.

    assistant = make_assistant("sarvam", api_key=key)   # ASSISTANT: off, fake or sarvam
    drafts = await assistant.facts(passages, meter)     # [FactDraft]: text, source, flag
    draft = await assistant.draft_job(words, business, city, start, meter)   # catalogue.Draft
    steps, note = await assistant.rewrite(steps, "ask if it's a home or a shop first", meter)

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

    async def rewrite(self, steps: list[dict], instruction: str, meter=None) -> tuple[list[dict], str]:
        current = json.dumps({"steps": steps}, ensure_ascii=False)
        found = await self._ask(REWRITE_PROMPT, f"The script: {current}\nThe change: "
                                f"{clean_line(instruction, catalogue.LIMITS['body'])}", 1500, "rewrite", meter)
        new = clean_steps((found or {}).get("steps"))
        if not new:
            raise NotAvailable("The assistant could not make that change just now. Try again, or edit the steps yourself.")
        return new, clean_line(str(found.get("note", "")), 200)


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
    return LlmAssistant(SarvamLLM(api_key, model=model or DEFAULT_MODELS["sarvam"], temperature=0.0, max_tokens=2500),
                        mode)
