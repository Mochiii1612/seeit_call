"""What the caller said about themselves, noted for the team after the call: one LLM request.

An employee with details to collect (EmployeeConfig.details, from its template) asks for them
during the call. When the call ends, its transcript goes to the model once, and the answers
come back as JSON:

    {"name": "Ravi", "locality": "Vedayapalem", "monthly_bill": "about 3,000 rupees", ...}

They are stored with the call (OpsStore, column "details") and shown on /ops.

With notes=True (when calls go to Postgres, CALLS_TO_PG=1) the same request also returns a
one-line summary of the call and its outcome, for the customer dashboard: two more keys,
"summary" and "outcome" (OUTCOMES), so no detail may use those names. Without it the request
is exactly what it was before.

Read-back (9 Dec 2026). The STT mishears names and place names more than anything else: on two
calls that day it garbled a caller's name both times (once even spelled letter by letter) and
their area once, and the agent repeated what it heard as a statement ("Thanks, <name>.") and
went on, so the leads held the mishearings as fact. So:

  * during the call (read_back_note, a note on every request unless READ_BACK=off), the agent
    reads the name and the area back as a question as soon as it has them, and asks again,
    for a spelling, if the caller says no;
  * after the call, the same request says of each of those fields whether the caller said yes
    to it ("confirmed"), said no and then yes to a new one ("corrected"), or neither
    ("unconfirmed"): CallNotes.checks. The model's word is not taken alone: a field is
    "unconfirmed" unless the transcript has the assistant asking a question with the value in
    it (read_back_asked) and the caller answering. The dashboard marks "corrected" and
    "unconfirmed" fields "Check this" (FLAGGED).

One request per call, after the caller has hung up, so nobody waits for it: about 1,000
tokens for a few minutes of call. It counts against the same Groq limits as the calls (8,000
tokens a minute, shared). Trana collects nothing, so it never makes this request, and nor
does a call in which the caller said nothing.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Detail:
    """Something an employee notes for the team: a field of the call's record."""

    key: str  # e.g. "monthly_bill", the field name in the call's record
    label: str  # how /ops shows it, e.g. "Monthly electricity bill"
    ask: str  # what it is, for the request that notes it, e.g. "roughly how much their monthly bill is"
    noted: bool = False  # noted from the call, never asked for (objections, interest level: 29 Dec 2026)


MAX_TOKENS = 850  # the JSON is ~120-300 tokens (up to 20 details, 29 Dec 2026); the rest is room for reasoning
NOTES_MAX_TOKENS = 950  # with the summary (~40 tokens) and the outcome
MAX_SUMMARY_CHARS = 300
# The outcome of a call, as the dashboard filters leads by it. Values, then what they mean.
OUTCOMES = {
    "booked": "the caller said yes to a time for a site survey, visit or appointment",
    "call_back": "the caller wants the team to call them back",
    "just_asking": "the caller only wanted information",
    "not_interested": "the caller said they are not interested",
    "wrong_number": "the caller meant to call someone else",
}
RESERVED = ("summary", "outcome", "read_back", "callback_at", "do_not_call", "agreed_words", "offered_words")
# The details the agent reads back to the caller during the call, and whose read-back the
# post-call request reports: the ones the STT gets wrong (see above), by key, so a dashboard
# employee's own fields named so are read back too.
READ_BACK_KEYS = ("name", "locality")
CHECKS = ("confirmed", "corrected", "unconfirmed")
FLAGGED = ("corrected", "unconfirmed")  # shown as "Check this"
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
    # A reply that starts "(" ("(cached goodbye clip)" and the like) is left out (lines_of).
    text = "\n".join(f"{'Caller' if who == 'caller' else 'Assistant'}: {said}"
                     for who, said in lines_of(call, greeting))
    if len(text) > MAX_TRANSCRIPT_CHARS:
        head = MAX_TRANSCRIPT_CHARS // 4
        text = f"{text[:head]}\n[...]\n{text[-(MAX_TRANSCRIPT_CHARS - head):]}"
    return text


NOTES = """

More keys, for the team's list of calls ("summary" and "outcome" are never null):
- "summary": one sentence in English, at most 25 words: what the caller wanted and what was agreed.
- "outcome": exactly one of {outcomes}. A time the assistant offered or asked about is not
  booked unless the caller said yes to it; if the call ended before they answered, it is not.
- "agreed_words": the caller's own words in which they said yes to the visit's or call back's
  time, or named it, copied exactly as the Caller line has them (not translated); null if none.
- "offered_words": the assistant's words that proposed that time, copied exactly as the
  Assistant line has them; null if the caller named the time themselves."""

# The do-not-call list (Phase 9b, 13 Dec 2026): with the notes, the request also says whether the
# caller asked not to be called again. The number then goes on the business's do-not-call list
# (migrations/0024), and the AI never calls it back. DO_NOT_CALL=off: not asked, as before.
DO_NOT_CALL = """
- "do_not_call": true only if the caller clearly asked not to be called (again, or back), in any
  language; otherwise false. Saying they are not interested is not enough."""


def do_not_call_on() -> bool:
    """DO_NOT_CALL: the post-call notes also say whether the caller asked not to be called. On
    unless DO_NOT_CALL=off."""
    return (os.getenv("DO_NOT_CALL") or "on").strip().lower() not in ("off", "0", "no", "false")


READ_BACK = """

One more key, "read_back": an object with a key for each of {keys} that has a value, saying
whether the caller confirmed it. If the caller corrected a value, the value above is the
corrected one.
- "confirmed": the assistant read the value back to the caller as a question and the caller said yes.
- "corrected": the caller said the assistant had it wrong and gave it again, and said yes when
  the assistant read the new value back.
- "unconfirmed": anything else: it was never read back as a question, the caller did not
  clearly say yes, or the corrected value was not read back."""


# The callback on the dashboard's Calendar (10 Dec 2026): with the notes, the request also turns
# the time the caller agreed ("రేపు సాయంత్రం", "around six PM") into a date and time, from the
# call's own date and time. CALLBACK_TIMES=off: not asked, as before.
CALLBACK = """
- "callback_at": when the team should call the caller back or visit, as agreed on the call, as
  "YYYY-MM-DDTHH:MM" in India time. The call was on {when}. Morning is 10:00, afternoon 14:00,
  evening 18:00, night 20:00. A day with no time: 11:00. A time with no day: the same day if that
  time is still ahead of the call, else the next day. null if no time was agreed, or only "any
  time". A time only the assistant said, that the caller never said yes to, is not agreed: null."""
CALLBACK_MAX_DAYS = 60  # a date further ahead than this is a misreading, not a callback


def callback_times_on() -> bool:
    """CALLBACK_TIMES: the post-call notes also give the callback's date and time, for the
    dashboard's Calendar. On unless CALLBACK_TIMES=off."""
    return (os.getenv("CALLBACK_TIMES") or "on").strip().lower() not in ("off", "0", "no", "false")


def parse_callback(value: object, called: datetime) -> datetime | None:
    """The model's "callback_at" as a time in `called`'s time zone, if it is one and falls between
    the call and CALLBACK_MAX_DAYS after it (an hour's slack before: "now" is a callback too)."""
    if not isinstance(value, str):
        return None
    try:
        at = datetime.strptime(value.strip()[:16], "%Y-%m-%dT%H:%M").replace(tzinfo=called.tzinfo)
    except ValueError:
        return None
    if not called - timedelta(hours=1) <= at <= called + timedelta(days=CALLBACK_MAX_DAYS):
        return None
    return at


def read_back(details) -> tuple:
    """The details that are read back to the caller (READ_BACK_KEYS), in order."""
    return tuple(d for d in details if d.key in READ_BACK_KEYS)


def read_back_note(details) -> str:
    """The note that has the agent read the name and the area back as it gets them; "" for an
    employee that collects neither. A system note on every request of the call, so it reaches
    a dashboard employee whose prompt was frozen when it was published."""
    asks = [d.ask for d in read_back(details)]
    if not asks:
        return ""
    return ("Reading back: when the caller tells you " + " or ".join(asks) + ", your next reply reads it back "
            "to them as a question, in the caller's language, and asks nothing else: for example \"Ravi, did I "
            "get that right?\". If they say yes, go on. If they say no, ask for it again (for a name, ask them "
            "to spell it), then read the new one back the same way. After two tries, thank them and go on. Do "
            "this for each one as you get it, even if you read the details back together at the end.")


def messages(details, business: str, transcript: str, notes: bool = False,
             called: datetime | None = None) -> list[dict]:
    """`called`: when the call was, in India time; with notes, the callback's date and time are
    asked for too (CALLBACK)."""
    fields = "\n".join(f'- "{d.key}": {d.ask}' for d in details)
    checked = read_back(details)
    if checked:
        fields += READ_BACK.format(keys=", ".join(f'"{d.key}"' for d in checked))
    if notes:
        fields += NOTES.format(outcomes="; ".join(f'"{k}" ({v})' for k, v in OUTCOMES.items()))
        if called is not None:
            fields += CALLBACK.format(when=f"{called:%A %d %B %Y}, at {called:%H:%M}")
        if do_not_call_on():
            fields += DO_NOT_CALL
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


@dataclass(frozen=True)
class CallNotes:
    """What the post-call request found, with notes=True."""

    details: dict[str, str | None]
    summary: str = ""
    outcome: str = ""  # one of OUTCOMES, or "" if the model gave none of them
    # Each read-back detail that has a value: one of CHECKS. Others have no entry.
    checks: dict[str, str] = field(default_factory=dict)
    callback_at: datetime | None = None  # when the team is to call back (CALLBACK), if agreed
    do_not_call: bool = False  # the caller asked not to be called (DO_NOT_CALL)
    agreed_words: str = ""  # the caller's words saying yes to the time (AGREED_ONLY), as the model quoted them
    offered_words: str = ""  # the assistant's words that offered it


def parse_checks(text: str, details, found: dict) -> dict[str, str]:
    """The model's "read_back" for each read-back detail with a value; "unconfirmed" when it
    gave none, or something that is not one of CHECKS."""
    data = json.loads(re.search(r"\{.*\}", text, re.S).group())
    said = data.get("read_back") if isinstance(data.get("read_back"), dict) else {}
    checks = {}
    for d in read_back(details):
        if found.get(d.key) is not None:
            value = str(said.get(d.key) or "").strip().lower()
            checks[d.key] = value if value in CHECKS else "unconfirmed"
    return checks


_QUESTION = re.compile(r"[^.!?।]*\?")


def read_back_asked(call: dict, value: str) -> bool:
    """Whether the call has the assistant asking a question with `value` in it (one of its
    words of three letters or more, or all of them if none is) and the caller answering. A
    question in an Indian script counts without the value, as the agent writes the name in
    that script and the value is in Latin letters."""
    words = re.findall(r"\w+", value.casefold())
    wanted = {w for w in words if len(w) >= 3} or set(words)
    turns = call.get("turns") or []
    for i, turn in enumerate(turns[:-1]):
        reply = turn.get("reply") or ""
        if reply.startswith("(") or not (turns[i + 1].get("transcript") or "").strip():
            continue
        for question in _QUESTION.findall(reply):
            if wanted & set(re.findall(r"\w+", question.casefold())) or any(
                    c.isalpha() and ord(c) > 0x24F for c in question):
                return True
    return False


def verified(call: dict, found: dict, checks: dict[str, str]) -> dict[str, str]:
    """`checks` with "confirmed" or "corrected" made "unconfirmed" where the transcript has no
    read-back question for the value (read_back_asked)."""
    out = {}
    for key, check in checks.items():
        if check != "unconfirmed" and not read_back_asked(call, found.get(key) or ""):
            log.info("details: %s was noted %s, but the assistant never asked the caller about it; unconfirmed",
                     key, check)
            check = "unconfirmed"
        out[key] = check
    return out


# Only what the caller agreed (14 Dec 2026). On the first outbound test call the agent asked "Would you
# like to confirm the site survey for today at eleven AM?", the line was cut before the caller
# answered, and the notes still said "booked" with 11:00 on the Calendar. The prompt says a time
# must be agreed, but the model's word is not taken alone (as with the read-backs): "booked" and the
# callback's time stand only if the caller's words saying yes (agreed_words) are in a Caller line
# that comes after the Assistant line that offered the time (offered_words). If the caller named
# the time themselves (no offered_words), their line must name one: a digit, a time word, or Indian
# script (not checked further). Otherwise the time is dropped and "booked" becomes no outcome.
# AGREED_ONLY=off: the model's word is taken, as before.
TIME_WORDS = frozenset(
    "am pm morning afternoon evening night tonight today tomorrow monday tuesday wednesday thursday friday"
    " saturday sunday week weekend oclock baje subah dopahar shaam raat kal aaj parso repu ellundi ivala"
    " eeroju udayam madhyahnam sayantram ratri".split())
QUOTE_CHARS = 300


def agreed_only_on() -> bool:
    """AGREED_ONLY: a booking or callback time stands only if the transcript has the caller saying
    yes to it. On unless AGREED_ONLY=off."""
    return (os.getenv("AGREED_ONLY") or "on").strip().lower() not in ("off", "0", "no", "false")


def _quote(value: object) -> str:
    if not isinstance(value, str):
        return ""
    value = " ".join(value.split())[:QUOTE_CHARS]
    return "" if value.lower().strip(".") in NOT_GIVEN else value


def _plain(text: str) -> str:
    return " ".join(re.findall(r"\w+", (text or "").casefold()))


def lines_of(call: dict, greeting: str = "") -> list[tuple[str, str]]:
    """The call as ("caller" | "assistant", text), in order: what transcript_of writes out."""
    lines = [("assistant", greeting)] if greeting else []
    for turn in call.get("turns") or []:
        if turn.get("transcript"):
            lines.append(("caller", turn["transcript"]))
        reply = turn.get("reply") or ""
        if reply and not reply.startswith("("):
            lines.append(("assistant", reply))
    return lines


def _where(lines: list[tuple[str, str]], who: str, quote: str) -> list[int]:
    """The indexes of `who`'s lines that hold `quote` (words only, case ignored)."""
    wanted = _plain(quote)
    if not wanted:
        return []
    return [i for i, (w, text) in enumerate(lines) if w == who and wanted in _plain(text)]


def names_a_time(text: str) -> bool:
    words = set(re.findall(r"\w+", (text or "").casefold()))
    return (any(c.isdigit() for c in text or "") or bool(words & TIME_WORDS)
            or any(c.isalpha() and ord(c) > 0x24F for c in text or ""))


def caller_agreed(lines: list[tuple[str, str]], agreed: str, offered: str) -> tuple[bool, str]:
    """(whether the transcript bears out that the caller agreed the time, why not if it does not)."""
    said = _where(lines, "caller", agreed)
    if not said:
        return False, ("no words of the caller's saying yes" if not agreed
                       else "the caller's words quoted for it are not in the transcript")
    if offered:
        offers = _where(lines, "assistant", offered)
        if not offers:
            return False, "the assistant's offer quoted for it is not in the transcript"
        if not any(i > offers[0] for i in said):
            return False, "the caller's words come before the time was offered, not after"
        return True, ""
    if not any(names_a_time(lines[i][1]) for i in said):
        return False, "the caller's words quoted for it name no time"
    return True, ""


def agreed(call: dict, greeting: str, outcome: str, callback_at: datetime | None,
           agreed_words: str, offered_words: str) -> tuple[str, datetime | None]:
    """`outcome` and `callback_at`, without "booked" and the time if the caller never agreed it."""
    if not agreed_only_on() or (outcome != "booked" and callback_at is None):
        return outcome, callback_at
    ok, why = caller_agreed(lines_of(call, greeting), agreed_words, offered_words)
    if ok:
        return outcome, callback_at
    log.info("details: %s%s dropped: %s (AGREED_ONLY)",
             "'booked'" if outcome == "booked" else "the callback time",
             f" and {callback_at:%a %d %b %H:%M}" if outcome == "booked" and callback_at else "", why)
    return ("" if outcome == "booked" else outcome), None


def parse_notes(text: str, details, called: datetime | None = None) -> CallNotes | None:
    """The details as parse() finds them, the read-back checks, the summary and outcome, and the
    callback's time when `called` is given; None if no JSON."""
    found = parse(text, details)
    if found is None:
        return None
    data = json.loads(re.search(r"\{.*\}", text, re.S).group())
    summary = " ".join(str(data.get("summary") or "").split())[:MAX_SUMMARY_CHARS]
    if summary.lower().strip(".") in NOT_GIVEN:
        summary = ""
    outcome = str(data.get("outcome") or "").strip().lower().replace(" ", "_").replace("-", "_")
    callback = parse_callback(data.get("callback_at"), called) if called is not None else None
    asked = data.get("do_not_call")
    blocked = asked is True or (isinstance(asked, str) and asked.strip().lower() == "true")
    return CallNotes(found, summary, outcome if outcome in OUTCOMES else "", parse_checks(text, details, found),
                     callback, blocked and do_not_call_on(), _quote(data.get("agreed_words")),
                     _quote(data.get("offered_words")))


def caller_spoke(call: dict) -> bool:
    return any((t.get("transcript") or "").strip() for t in call.get("turns") or [])


# What a voicemail box or the network says when nobody takes the call. On 29 Dec 2026 a call we made reached
# "Your call has been forwarded to voicemail ... Please record your message", the notes called it a wrong
# number, and the friend who owns the phone went on the do-not-call list. NATIVE REVIEW NEEDED for the
# Indian-language ones.
VOICEMAIL_WORDS = (
    "voicemail", "voice mail", "record your message", "at the tone", "after the tone", "after the beep",
    "is not available", "not reachable", "switched off", "is busy on another call", "please try again later",
    "the number you have dialled", "the number you have dialed", "the person you are calling",
    "the person you're trying to reach", "the subscriber you", "आप जिस नंबर", "स्विच ऑफ", "पहुंच से बाहर",
    "మీరు కాల్ చేసిన", "స్విచ్ ఆఫ్", "అందుబాటులో లేరు", "நீங்கள் அழைக்கும்", "சுவிட்ச் ஆஃப்",
)


def voicemail_only(call: dict) -> bool:
    """Everything said on the caller's side is a voicemail box or a network message: nobody took the call."""
    said = [(t.get("transcript") or "").strip().lower() for t in call.get("turns") or []]
    said = [s for s in said if s]
    return bool(said) and all(any(w in s for w in VOICEMAIL_WORDS) for s in said)


async def extract(llm, details, business: str, call: dict, greeting: str = "",
                  purpose: str = "details") -> dict[str, str | None] | None:
    """The details the caller gave, or None if the request failed or came back unreadable.
    Never raises: the call is over (or, for the checklist, still going: voice_agent/goals.py),
    and a failure here must not hide anything else."""
    notes = await _request(llm, details, business, call, greeting, notes=False, purpose=purpose)
    return notes.details if notes else None


async def extract_notes(llm, details, business: str, call: dict, greeting: str = "") -> CallNotes | None:
    """The details, their read-back checks, a one-line summary and the outcome, from the same
    single request."""
    if any(d.key in RESERVED for d in details):
        log.warning("details: a detail is named summary, outcome or read_back; asking for the details only")
        return await _request(llm, details, business, call, greeting, notes=False)
    return await _request(llm, details, business, call, greeting, notes=True)


async def extract_checked(llm, details, business: str, call: dict, greeting: str = "") -> CallNotes | None:
    """The details and their read-back checks, without the summary and outcome (CALLS_TO_PG=0)."""
    return await _request(llm, details, business, call, greeting, notes=False)


async def _request(llm, details, business: str, call: dict, greeting: str, notes: bool,
                   purpose: str = "details") -> CallNotes | None:
    if not details or not caller_spoke(call):
        return None
    called = None
    if notes and callback_times_on():
        from voice_agent.clock import IST
        called = datetime.fromtimestamp(float(call.get("started") or datetime.now().timestamp()), IST)
    try:
        text = await asyncio.wait_for(
            llm.complete(messages(details, business, transcript_of(call, greeting), notes, called),
                         max_tokens=NOTES_MAX_TOKENS if notes else MAX_TOKENS, temperature=0.0,
                         **({"purpose": purpose} if purpose != "details" else {})),
            TIMEOUT_S)
    except Exception as exc:  # noqa: BLE001 - after the call; report and carry on
        log.warning("details: the request failed (%s: %s)", type(exc).__name__, str(exc)[:200])
        return None
    found = parse_notes(text, details, called)
    if found is None:
        log.warning("details: the reply had no JSON object in it (%d characters)", len(text or ""))
        return None
    if not notes:
        found = CallNotes(found.details, checks=found.checks)
    outcome, callback_at = agreed(call, greeting, found.outcome, found.callback_at, found.agreed_words,
                                  found.offered_words)
    return CallNotes(found.details, found.summary, outcome, verified(call, found.details, found.checks),
                     callback_at, found.do_not_call, found.agreed_words, found.offered_words)
