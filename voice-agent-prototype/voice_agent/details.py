"""What the caller said about themselves, noted for the team after the call: one LLM request.

An employee with details to collect (EmployeeConfig.details, from its template) asks for them
during the call. When the call ends, its transcript goes to the model once, and the answers
come back as JSON:

    {"name": "Ravi", "locality": "Vedayapalem", "monthly_bill": "about 3,000 rupees", ...}

They are stored with the call (OpsStore, column "details") and shown on /ops.

One request per call, after the caller has hung up, so nobody waits for it: about 1,000
tokens for a few minutes of call. It counts against the same Groq limits as the calls (8,000
tokens a minute, shared). Trana collects nothing, so it never makes this request, and nor
does a call in which the caller said nothing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Detail:
    """Something an employee notes for the team: a field of the call's record."""

    key: str  # e.g. "monthly_bill", the field name in the call's record
    label: str  # how /ops shows it, e.g. "Monthly electricity bill"
    ask: str  # what it is, for the request that notes it, e.g. "roughly how much their monthly bill is"


MAX_TOKENS = 600  # the JSON is ~100 tokens; the rest is room for the model's reasoning
TIMEOUT_S = 25.0
MAX_TRANSCRIPT_CHARS = 6000  # a longer call keeps its start (the name) and its end (the rest)
MAX_VALUE_CHARS = 120
NOT_GIVEN = {"", "null", "none", "n/a", "na", "unknown", "not mentioned", "not given", "not provided", "-"}

PROMPT = """You read the transcript of a phone call to the enquiry line of {business} and note what the
caller said about themselves, for the team who will call them back.

Return one JSON object with exactly these keys:
{fields}

Each value is what the caller said, kept short, in English: translate it if they spoke another
language, and write names and place names in Latin letters. Use null for anything the caller
did not say. Never guess, and never take a value from what the assistant said unless the
caller agreed to it. Return only the JSON object."""


def transcript_of(call: dict, greeting: str = "") -> str:
    """The call as lines of "Caller:" and "Assistant:", from its ops record."""
    lines = [f"Assistant: {greeting}"] if greeting else []
    for turn in call.get("turns") or []:
        if turn.get("transcript"):
            lines.append(f"Caller: {turn['transcript']}")
        reply = turn.get("reply") or ""
        if reply and not reply.startswith("("):  # "(cached goodbye clip)" and the like
            lines.append(f"Assistant: {reply}")
    text = "\n".join(lines)
    if len(text) > MAX_TRANSCRIPT_CHARS:
        head = MAX_TRANSCRIPT_CHARS // 4
        text = f"{text[:head]}\n[...]\n{text[-(MAX_TRANSCRIPT_CHARS - head):]}"
    return text


def messages(details, business: str, transcript: str) -> list[dict]:
    fields = "\n".join(f'- "{d.key}": {d.ask}' for d in details)
    return [{"role": "system", "content": PROMPT.format(business=business, fields=fields)},
            {"role": "user", "content": transcript}]


def parse(text: str, details) -> dict[str, str | None] | None:
    """The model's JSON as {key: value or None} for exactly the expected keys; None if there
    is no JSON object in `text`."""
    match = re.search(r"\{.*\}", text or "", re.S)
    if not match:
        return None
    try:
        data = json.loads(match.group())
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    found: dict[str, str | None] = {}
    for detail in details:
        value = data.get(detail.key)
        if isinstance(value, bool):
            value = "yes" if value else "no"
        value = " ".join(str(value).split()) if value is not None else ""
        found[detail.key] = None if value.lower().strip(".") in NOT_GIVEN else value[:MAX_VALUE_CHARS]
    return found


def caller_spoke(call: dict) -> bool:
    return any((t.get("transcript") or "").strip() for t in call.get("turns") or [])


async def extract(llm, details, business: str, call: dict, greeting: str = "") -> dict[str, str | None] | None:
    """The details the caller gave, or None if the request failed or came back unreadable.
    Never raises: the call is over, and a failure here must not hide anything else."""
    if not details or not caller_spoke(call):
        return None
    try:
        text = await asyncio.wait_for(
            llm.complete(messages(details, business, transcript_of(call, greeting)), max_tokens=MAX_TOKENS,
                         temperature=0.0),
            TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 - after the call; report and carry on
        log.warning("details: the request failed (%s: %s)", type(exc).__name__, str(exc)[:200])
        return None
    found = parse(text, details)
    if found is None:
        log.warning("details: the reply had no JSON object in it (%d characters)", len(text or ""))
    return found
