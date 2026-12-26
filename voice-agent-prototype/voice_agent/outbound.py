"""A call the agent makes (Phase 9c): the dashboard's dialer has Vobiz call someone who asked for a
call back (dashboard/dialer.py, migrations/0024 and 0025). When they answer, Vobiz fetches the
agent's answer URL with our queue id on it (?oc=<id>), and the call runs like any other, but:

  - it is only for us: a Vobiz call marked outbound with no queue id, or one whose queue row is not
    being called (outbound_answered returns nothing), is hung up at once with nothing said;
  - From and To are swapped (voice_agent/telephony.py), so the person is the "caller" everywhere
    (routing by our number, caller memory, the lead), as on a call they made;
  - it opens with OPENING, spoken by the live TTS in the language of the call they asked on: who is
    calling, that it is an AI, and why (they asked), and whether now is a good time;
  - every request carries note(): what they asked and when, and how to end the call;
  - the model may end the call: a reply that ends with END_CALL is played (without it), and the call
    ends after it (END_CALL is never spoken: sanitize.ReplyFilter never_say);
  - its record closes the queue row (outbound_finished, voice_agent/call_records.py): done if they
    spoke, else a try used.

A reminder (Phase 9d, purpose 'reminder'; migrations/0027) is the same call with its own opening and
note: the visit is tomorrow at <time>, does it still work? The agent never books on it (no free times
are offered): a change or a cancellation is the team's, and its record writes no lead.

A campaign call (Phase 10, purpose 'campaign'; voice_agent/campaign_script.py) opens and is noted
from the campaign's script and the contact's row; it books only if the script's goal is a booking,
and it ends a minute after the script's length (campaign_limit_s). After it, the answers to its
questions are noted with the employee's own details (campaign_details: campaign_q1...), and a campaign
call the person spoke on is always a lead (voice_agent/call_records.py is_lead). The dialer places them once a
campaign is started (Phase 10c, CAMPAIGN_CALLS); the browser practice call is one too
(voice_agent/test_calls.py).

The openings in Hindi and Telugu want a native speaker's check before real calls.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from voice_agent import agent_db, campaign_script
from voice_agent.details import Detail
from voice_agent.spoken_times import english_times

END_CALL = "<<END_CALL>>"
# Never spoken: the marker, the bare word if the model drops the brackets, and what is left of
# the brackets when the word went first (a marker split across deltas). Removed in this order.
NEVER_SAY = (END_CALL, "END_CALL", "<<>>", "<>")
LOOKUP_TIMEOUT_S = 2.0
INDIA = ZoneInfo("Asia/Kolkata")  # the day they called, as they would say it
OPENING_WAIT_S = 1.0  # after the person answers: time for their "hello?" before the opening starts


@dataclass(frozen=True)
class Outbound:
    """A queued callback being answered: who, and why we are calling."""

    id: str
    workspace_id: object
    employee_id: object
    to_number: str
    purpose: str
    consent_at: datetime | None
    consent_said: str = ""
    name: str = ""
    summary: str = ""
    language: str = ""
    appointment_at: datetime | None = None  # a reminder (Phase 9d): the visit it is for
    script: campaign_script.Script | None = None  # a campaign call (Phase 10): what it says and aims for
    contact: campaign_script.Contact | None = None  # and who it is to, as the campaign's list has them
    step: str = ""  # a Pipeline call (the MayInKrish pilot, migrations/0052): which of the AI's follow-ups
    person: dict | None = None  # and what the Pipeline knows of them (kind, course and batch, meeting time...)

    @property
    def reminder(self) -> bool:
        return self.purpose == "reminder"

    @property
    def campaign(self) -> bool:
        return self.purpose == "campaign" and self.script is not None

    @property
    def pipeline(self) -> bool:
        return self.purpose == "pipeline" and self.step in PIPELINE_OPENING

    @property
    def books(self) -> bool:
        """Whether the call may offer the diary's free times and book one: a callback may; a reminder
        never; a campaign call only when its goal is a booking; a Pipeline call only when it is a
        conversation (a first call, a call back, an interest follow-up: an HOD's meeting)."""
        if self.campaign:
            return campaign_script.books(self.script)
        if self.purpose == "pipeline":
            return self.step in PIPELINE_CONVERSATIONS
        return not self.reminder

    @property
    def writes_lead(self) -> bool:
        """Whether its record may write a lead: not a reminder's, nor a Pipeline reminder's or feedback call's."""
        if self.purpose == "pipeline":
            return self.step in PIPELINE_CONVERSATIONS
        return not self.reminder


def queue_id(raw: str) -> str:
    """The ?oc= value as a queue id, or "" if it is not one."""
    try:
        return str(uuid.UUID((raw or "").strip()))
    except ValueError:
        return ""


async def answered(url: str, outbound_id: str, call_uuid: str) -> Outbound | None:
    """Marks the queued call answered and returns what the call needs; None if it is not being called
    (already closed, unknown, someone else's). Raises if Postgres fails or is slow."""
    async def look() -> Outbound | None:
        conn = await agent_db.connect(url, LOOKUP_TIMEOUT_S)
        try:
            async with conn.transaction():
                row = await (await conn.execute("SELECT * FROM outbound_answered(%s, %s)",
                                                (outbound_id, call_uuid))).fetchone()
        finally:
            await conn.close()
        if row is None:
            return None
        return Outbound(**{"id": outbound_id, "workspace_id": row["workspace_id"], "employee_id": row["employee_id"],
                           "to_number": row["to_number"], "purpose": row["purpose"], "consent_at": row["consent_at"],
                           "consent_said": row["consent_said"] or "", "name": _name(row["name"] or ""),
                           "summary": row["summary"] or "", "language": (row["language"] or "").split("-")[0],
                           "appointment_at": row.get("appointment_at"), **_campaign_part(row),
                           **_pipeline_part(row)})

    return await asyncio.wait_for(look(), LOOKUP_TIMEOUT_S)


def _campaign_part(row: dict) -> dict:
    """A campaign call's script and contact (and the script's language), from outbound_answered's
    row; nothing for other calls. A script that can't be read is the kind's playbook."""
    if row.get("purpose") != "campaign":
        return {}
    kind = row.get("campaign_kind") if row.get("campaign_kind") in campaign_script.PLAYBOOKS else "sales"
    data = row.get("campaign_script")
    try:
        script = campaign_script.from_json(data if isinstance(data, dict) else {}, kind)
    except Exception:  # noqa: BLE001 - a bad script must not stop the call
        script = campaign_script.playbook(kind)
    fields = row.get("contact_fields") if isinstance(row.get("contact_fields"), dict) else {}
    on = row.get("contact_related_on")
    contact = campaign_script.Contact(
        name=campaign_script.spoken_name(row.get("name")),
        related_on=f"{on.day} {on:%B %Y}" if on else "",
        fields={str(k)[:40]: str(v)[:120] for k, v in list(fields.items())[:15] if v})
    return {"script": script, "contact": contact, "language": script.language}


def _pipeline_part(row: dict) -> dict:
    """A Pipeline call's step and person, from outbound_answered's row; nothing for other calls."""
    if row.get("purpose") != "pipeline":
        return {}
    person = row.get("pipeline_person") if isinstance(row.get("pipeline_person"), dict) else {}
    return {"step": str(row.get("pipeline_step") or ""), "person": person}


CAMPAIGN_KEY = "campaign_q"  # campaign_q1, campaign_q2...: a lead's answer to its campaign's question n


def campaign_details(ctx: Outbound | None) -> tuple[Detail, ...]:
    """A campaign call's questions, as details noted after the call with the employee's own: each
    answer goes with the lead (campaign_q1...), and the dashboard labels it with the question."""
    if ctx is None or not ctx.campaign:
        return ()
    return tuple(Detail(key=f"{CAMPAIGN_KEY}{n}", label=q[:80], ask=f"their answer to the question: {q}")
                 for n, q in enumerate(ctx.script.questions, 1))


# On a campaign call the employee's own job (the "# Task" of its prompt: the steps and the details it
# takes on calls it receives) gives way to the campaign's script; the rest of its prompt (who it is,
# how it speaks, its situations and guardrails) stays.
CAMPAIGN_TASK = (
    "# Task\n"
    "This is a call you are making for a campaign, not a call you received. The campaign note you get with "
    "each turn says what the call is about, the questions to ask and how to end it: follow it, and only it. "
    "Don't run your usual steps for callers, and don't ask for the details you take on calls you receive, "
    "unless the campaign asks for them; if the person tells you them anyway, take them. Answer their "
    "questions from the facts you have.")
CAMPAIGN_BOOKS = (
    "\nWhere your other instructions say you can't book, or that the team will call back to schedule, this "
    "campaign comes first: offer free times from the diary and book the one they choose.")
_TASK_SECTION = re.compile(r"^# Task[^\n]*\n.*?(?=^# |\Z)", re.S | re.M)


def campaign_prompt(system_prompt: str, ctx: Outbound | None, *, books: bool) -> str:
    """The employee's prompt for this call: as it is, except on a campaign call, whose "# Task" section
    (or, in a prompt without one, an added one) is CAMPAIGN_TASK."""
    if ctx is None or not ctx.campaign:
        return system_prompt
    task = CAMPAIGN_TASK + (CAMPAIGN_BOOKS if books else "")
    if _TASK_SECTION.search(system_prompt):
        return _TASK_SECTION.sub(lambda _m: task + "\n\n", system_prompt, count=1).rstrip() + "\n"
    return f"{system_prompt.rstrip()}\n\n{task}\n"


def campaign_checklist(ctx: Outbound | None) -> tuple[Detail, ...] | None:
    """What a campaign call's goal checklist tracks: its questions (or nothing, if it has none); None
    for other calls, which keep the employee's details."""
    if ctx is None or not ctx.campaign:
        return None
    return campaign_details(ctx)


CAMPAIGN_GRACE_S = 60  # past the script's minutes before a campaign call is ended: time to say goodbye


def campaign_limit_s(ctx: Outbound | None) -> int | None:
    """The longest a campaign call may run (its script's minutes, plus a minute); None for others."""
    if ctx is None or not ctx.campaign:
        return None
    return ctx.script.max_minutes * 60 + CAMPAIGN_GRACE_S


def _name(name: str) -> str:
    """A noted name, if it looks like one to say aloud (letters, spaces, dots; at most 30)."""
    name = " ".join(name.split())[:30]
    return name if re.fullmatch(r"[^\W\d_][\w .'-]*", name) and not re.search(r"\d", name) else ""


def language_of(ctx: Outbound, languages: tuple[str, ...]) -> str:
    """The language to open in: the one they asked in, if the employee speaks it; else its first."""
    return ctx.language if ctx.language in languages else (languages[0] if languages else "en")


# The opening, per language. {hello} is the greeting with their name if known; {agent} its name, or
# its role when it has none. Verbs kept free of the speaker's gender (Hindi and Telugu mark it).
OPENING = {
    "en": ("Hello{name_q}? This is {agent} from {business}. I'm an AI assistant, calling back as you "
           "asked when you called us. Is this a good time to talk?"),
    "hi": ("नमस्ते{name_q}? मैं {business} से {agent}, एक AI असिस्टेंट। आपने हमें कॉल करके कॉल बैक "
           "करने को कहा था। क्या अभी बात करने का सही समय है?"),
    "te": ("నమస్కారం{name_q}? నేను {business} నుండి {agent}, ఒక AI అసిస్టెంట్. మీరు మాకు కాల్ చేసినప్పుడు "
           "తిరిగి కాల్ చేయమని అడిగారు. ఇప్పుడు మాట్లాడటానికి వీలవుతుందా?"),
}
NAME_QUESTION = {"en": ", am I speaking with {name}", "hi": ", क्या मेरी बात {name} जी से हो रही है",
                 "te": ", {name} గారితో మాట్లాడుతున్నానా"}
NO_AGENT_NAME = {"en": "the assistant", "hi": "असिस्टेंट", "te": "అసిస్టెంట్"}


# A reminder (Phase 9d), the day before a booked visit. {at} is the time in English words
# (SPOKEN_TIMES: "ten thirty AM"), as the agent says times in every language.
REMINDER_OPENING = {
    "en": ("Hello{name_q}? This is {agent} from {business}, an AI assistant. I'm calling to remind you of "
           "your appointment with us tomorrow at {at}. Will that still work for you?"),
    "hi": ("नमस्ते{name_q}? मैं {business} से {agent}, एक AI असिस्टेंट। आपको याद दिलाने के लिए कॉल किया है "
           "कि कल {at} पर हमारे साथ आपका अपॉइंटमेंट है। क्या वह समय अब भी ठीक है?"),
    "te": ("నమస్కారం{name_q}? నేను {business} నుండి {agent}, ఒక AI అసిస్టెంట్. రేపు {at} కి మాతో మీ "
           "అపాయింట్‌మెంట్ ఉందని గుర్తు చేయడానికి కాల్ చేశాను. ఆ సమయం మీకు ఇంకా వీలవుతుందా?"),
}


def clock_words(at: datetime) -> str:
    """10:30 India time -> "ten thirty AM", as the voice says it (voice_agent/spoken_times.py)."""
    local = at.astimezone(INDIA)
    hour = local.hour % 12 or 12
    text = (f"{hour}" if local.minute == 0 else f"{hour}:{local.minute:02d}") + (" am" if local.hour < 12 else " pm")
    return english_times(text)


def opening(ctx: Outbound, agent_name: str, business: str, language: str) -> tuple[str, str]:
    """(the opening line, the language it is in): in `language` if there is one for it, else English."""
    if ctx.campaign:
        return campaign_script.opening(ctx.script, ctx.contact or campaign_script.Contact(), agent_name,
                                       business), ctx.script.language
    lang = language if language in OPENING else "en"
    name_q = NAME_QUESTION[lang].format(name=ctx.name) if ctx.name else ""
    agent = agent_name.strip() or NO_AGENT_NAME[lang]
    if ctx.pipeline:
        return pipeline_opening(ctx, agent, business, lang, name_q)
    if ctx.reminder and ctx.appointment_at is not None:
        return REMINDER_OPENING[lang].format(name_q=name_q, agent=agent, business=business,
                                             at=clock_words(ctx.appointment_at)), lang
    return OPENING[lang].format(name_q=name_q, agent=agent, business=business), lang


NOTE = """This is a call you are making, not one you received. {who} called {business} on {when} and asked
to be called back{said}.{wanted} You have already said who you are, that you are an AI, and why you are
calling, and asked if it is a good time.
- If it is not a good time: ask when to call back, thank them and end the call.
- If they did not ask for a call, or do not want calls: say sorry, say you will not call them again,
  and end the call.
- Otherwise help them as you would on a call they made, from the facts you have, and take the
  details your team needs.
- To end the call, say goodbye and put {marker} at the very end of that reply. Never write {marker}
  anywhere else, and never say it."""


REMINDER_NOTE = """This is a call you are making, not one you received: a reminder. On {when} {who} booked
an appointment with {business} for tomorrow, {visit}.{wanted} You have already said who you are, that
you are an AI, and why you are calling, and asked if the time still works.
- If it still works: thank them, say they will be expected, and end the call.
- If they want another time, or to cancel: do not book or offer any time yourself. Say the team will
  call them to arrange it, thank them and end the call.
- If they did not book anything, or do not want calls: say sorry, say you will not call them again,
  and end the call.
- Answer a short question from the facts you have; keep the call short.
- To end the call, say goodbye and put {marker} at the very end of that reply. Never write {marker}
  anywhere else, and never say it."""


def note(ctx: Outbound, business: str, *, books: bool = False) -> str:
    """The note on every request of the call: what they asked, and when. `books`: the diary is on
    this call (a campaign's note says to offer its free times only then)."""
    if ctx.campaign:
        return campaign_script.note(ctx.script, ctx.contact or campaign_script.Contact(), business, books=books)
    if ctx.pipeline:
        return pipeline_note(ctx, business)
    when = f"{ctx.consent_at.astimezone(INDIA):%A %d %B}" if ctx.consent_at else "an earlier day"
    if ctx.reminder and ctx.appointment_at is not None:
        return REMINDER_NOTE.format(when=when, who=ctx.name or "this person", business=business,
                                    visit=f"{ctx.appointment_at.astimezone(INDIA):%A %d %B} at "
                                          f"{clock_words(ctx.appointment_at)}",
                                    wanted=f" What they wanted then: {ctx.summary}" if ctx.summary else "",
                                    marker=END_CALL)
    return NOTE.format(who=ctx.name or "This person", business=business, when=when,
                       said=f' ("{ctx.consent_said}")' if ctx.consent_said else "",
                       wanted=f" What they wanted then: {ctx.summary}" if ctx.summary else "",
                       marker=END_CALL)


def wants_to_end(raw_reply: str) -> bool:
    """Whether the model asked to end the call in this reply."""
    return END_CALL in (raw_reply or "") or "END_CALL" in (raw_reply or "")


# ------------------------------------------------------------------ Pipeline calls (the MayInKrish pilot)
# The AI's follow-up calls by rule (dashboard/pipeline_calls.py, migrations/0052): who it is and why it calls, by step.
# {course}, {day} (the batch's start: "Monday 4 January"), {at} (a meeting's time in English words, as the voice
# says times). English and Telugu (the pilot's languages); another language opens in English. The Telugu wants a
# native speaker's check before real calls.

PIPELINE_CONVERSATIONS = ("first_call", "short_callback", "interest_followup")

PIPELINE_OPENING = {
    "first_call": {
        "en": ("Hello{name_q}? This is {agent} from {business}, an AI assistant. {why} Is this a good time to talk?"),
        "te": ("నమస్కారం{name_q}? నేను {business} నుండి {agent}, ఒక AI అసిస్టెంట్. {why} ఇప్పుడు మాట్లాడటానికి "
               "వీలవుతుందా?"),
    },
    "short_callback": {
        "en": ("Hello{name_q}? This is {agent} from {business}, an AI assistant. We spoke briefly when you called us, "
               "but the call was cut short, so I'm calling you back. Is this a good time to talk?"),
        "te": ("నమస్కారం{name_q}? నేను {business} నుండి {agent}, ఒక AI అసిస్టెంట్. మీరు మాకు కాల్ చేసినప్పుడు కాల్ "
               "మధ్యలో కట్ అయింది, అందుకే తిరిగి కాల్ చేస్తున్నాను. ఇప్పుడు మాట్లాడటానికి వీలవుతుందా?"),
    },
    "interest_followup": {
        "en": ("Hello{name_q}? This is {agent} from {business}, an AI assistant. We sent you our brochure on WhatsApp, "
               "and I'm calling to ask if you had a look. Is this a good time to talk?"),
        "te": ("నమస్కారం{name_q}? నేను {business} నుండి {agent}, ఒక AI అసిస్టెంట్. మేము మీకు WhatsApp లో మా "
               "బ్రోచర్ పంపించాం, మీరు చూశారా అని అడగడానికి కాల్ చేశాను. ఇప్పుడు మాట్లాడటానికి వీలవుతుందా?"),
    },
    "resume_chase": {
        "en": ("Hello{name_q}? This is {agent} from {business}, an AI assistant. Thank you for your interest in our "
               "training. I'm calling to remind you to send your resume on WhatsApp, so that our team can find the "
               "right batch for you. Is this a good time?"),
        "te": ("నమస్కారం{name_q}? నేను {business} నుండి {agent}, ఒక AI అసిస్టెంట్. మా ట్రైనింగ్ పై మీ ఆసక్తికి "
               "ధన్యవాదాలు. మీ రెజ్యూమ్ WhatsApp లో పంపమని గుర్తు చేయడానికి కాల్ చేశాను, అప్పుడు మా టీమ్ మీకు సరైన "
               "బ్యాచ్ చూస్తుంది. ఇప్పుడు మాట్లాడటానికి వీలవుతుందా?"),
    },
    "batch_reminder": {
        "en": ("Hello{name_q}? This is {agent} from {business}, an AI assistant. I'm calling to remind you that your "
               "{course} batch starts tomorrow. Will you be able to join?"),
        "te": ("నమస్కారం{name_q}? నేను {business} నుండి {agent}, ఒక AI అసిస్టెంట్. మీ {course} బ్యాచ్ రేపు "
               "మొదలవుతుందని గుర్తు చేయడానికి కాల్ చేశాను. మీరు జాయిన్ అవ్వగలరా?"),
    },
    "feedback": {
        "en": ("Hello{name_q}? This is {agent} from {business}, an AI assistant. Your {course} batch started last "
               "week, and I'm calling to ask how it is going. Do you have two minutes?"),
        "te": ("నమస్కారం{name_q}? నేను {business} నుండి {agent}, ఒక AI అసిస్టెంట్. మీ {course} బ్యాచ్ గత వారం "
               "మొదలైంది, ఎలా జరుగుతోందో అడగడానికి కాల్ చేశాను. రెండు నిమిషాలు మాట్లాడగలరా?"),
    },
    "meeting_reminder": {
        "en": ("Hello{name_q}? This is {agent} from {business}, an AI assistant. I'm calling to remind you of your "
               "meeting with us tomorrow at {at}. Will that still work for you?"),
        "te": ("నమస్కారం{name_q}? నేను {business} నుండి {agent}, ఒక AI అసిస్టెంట్. రేపు {at} కి మాతో మీ మీటింగ్ "
               "ఉందని గుర్తు చేయడానికి కాల్ చేశాను. ఆ సమయం మీకు ఇంకా వీలవుతుందా?"),
    },
}
FIRST_CALL_WHY = {
    "student": {"en": "I'm calling about our training and placement programmes for students.",
                "te": "విద్యార్థుల కోసం మా ట్రైనింగ్ మరియు ప్లేస్‌మెంట్ ప్రోగ్రామ్‌ల గురించి కాల్ చేశాను."},
    "hod": {"en": "I'm calling about campus training for your students.",
            "te": "మీ విద్యార్థుల కోసం క్యాంపస్ ట్రైనింగ్ గురించి కాల్ చేశాను."},
}
NO_COURSE = {"en": "training", "te": "ట్రైనింగ్"}


def _person(ctx: Outbound) -> dict:
    return ctx.person if isinstance(ctx.person, dict) else {}


def _day(value) -> str:
    """A batch's start ("2027-01-04" from the row's JSON) as "Monday 4 January"; "" if it isn't a date."""
    try:
        day = datetime.fromisoformat(str(value)[:10]).date()
    except ValueError:
        return ""
    return f"{day:%A} {day.day} {day:%B}"


def _meeting(ctx: Outbound) -> datetime | None:
    raw = _person(ctx).get("meeting_at")
    try:
        return datetime.fromisoformat(str(raw)) if raw else None
    except ValueError:
        return None


def pipeline_opening(ctx: Outbound, agent: str, business: str, lang: str, name_q: str) -> tuple[str, str]:
    step = ctx.step
    if step == "short_callback" and not ctx.consent_said.startswith("Their last call"):
        step = "first_call"  # they never called us (the team added them): a call back would make no sense
    lines = PIPELINE_OPENING[step]
    lang = lang if lang in lines else "en"
    person = _person(ctx)
    kind = "hod" if person.get("kind") == "hod" else "student"
    meeting = _meeting(ctx)
    text = lines[lang].format(name_q=name_q, agent=agent, business=business, why=FIRST_CALL_WHY[kind][lang],
                              course=str(person.get("course") or "")[:60] or NO_COURSE[lang],
                              at=clock_words(meeting) if meeting else "")
    return text, lang


PIPELINE_NOTE = """This is a call you are making, not one you received: {what}. {who} is {kind}{known}.
You have already said who you are, that you are an AI, and why you are calling, and asked if it is a good time.
- If it is not a good time: ask when to call back, thank them and end the call.
- If they do not want calls: say sorry, say you will not call them again, and end the call.
{steps}
- Never say a fee or any price: if they ask, say the team will call them with the details.
- To end the call, say goodbye and put {marker} at the very end of that reply. Never write {marker}
  anywhere else, and never say it."""

PIPELINE_STEPS = {
    "first_call": ("a first call: the team asked you to call them",
                   "- Otherwise go on as on a call they made: your usual steps, the details your team needs, and ask\n"
                   "  whether you may send the details on WhatsApp to this number."),
    "short_callback": ("a call back: their last call with us was cut short",
                       "- Otherwise go on as on a call they made: your usual steps, the details your team needs, and\n"
                       "  ask whether you may send the details on WhatsApp to this number."),
    "interest_followup": ("a follow-up: we sent them the brochure on WhatsApp and they have not replied",
                          "- Ask whether they are interested. If yes: take the details your team needs and ask them to\n"
                          "  reply on WhatsApp with their resume. If no: thank them and end the call; don't press them."),
    "resume_chase": ("a reminder: they said they are interested, and we are waiting for their resume",
                     "- Ask them to reply to our WhatsApp message with their resume (a PDF or a photo). Answer a short\n"
                     "  question from the facts you have. If they are no longer interested, thank them and end the call."),
    "batch_reminder": ("a reminder: their batch starts tomorrow",
                       "- Their batch: {batch}. Check that they will join, answer a short question from the facts you\n"
                       "  have, and end the call. If they can't join, say the team will call them, and end the call."),
    "feedback": ("a feedback call: their batch started a week ago",
                 "- Their batch: {batch}. Ask how happy they are with the training so far, from 0 to 10, and why.\n"
                 "  Then ask whether anything could be better. Thank them and end the call. Promise nothing."),
    "meeting_reminder": ("a reminder: they have a meeting with us tomorrow",
                         "- The meeting: {meeting}. If it still works: thank them, say the team will be expecting them,\n"
                         "  and end the call. If they want another time or to cancel: do not offer or book a time\n"
                         "  yourself; say the team will call them to arrange it, thank them and end the call."),
}


def pipeline_note(ctx: Outbound, business: str) -> str:
    person = _person(ctx)
    what, steps = PIPELINE_STEPS[ctx.step]
    kind = "the head of a department or the placement officer of a college" if person.get("kind") == "hod" \
        else "a student"
    bits = [b for b in (person.get("college"), person.get("branch"),
                        f"wants {person['interest']}" if person.get("interest") else "") if b]
    batch = ", ".join(b for b in (str(person.get("course") or ""), f"starting {_day(person.get('starts_on'))}"
                                  if _day(person.get("starts_on")) else "", str(person.get("timing") or ""),
                                  str(person.get("mode") or "")) if b) or "not noted"
    meeting = _meeting(ctx)
    meeting_text = (f"{meeting.astimezone(INDIA):%A %d %B} at {clock_words(meeting)}" if meeting else "not noted")
    known = f" ({', '.join(str(b)[:80] for b in bits)})" if bits else ""
    if ctx.summary:
        known += f". What we know about them: {ctx.summary[:600].rstrip('.')}"
    return PIPELINE_NOTE.format(what=what, who=ctx.name or "This person", kind=kind, known=known,
                                steps=steps.format(batch=batch, meeting=meeting_text), marker=END_CALL)
