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

Every opening greets in the call's language and asks whether now is a good time (28 Dec 2026: in all six
languages, and in the language the person spoke on their last call with us, even one the employee isn't set
for). A person who says it's a wrong number, or isn't who we meant to call, is told sorry, hears no offer, and
is never called again (exotel_app: their number goes on the do-not-call list as a wrong number). The
openings in Hindi, Telugu, Tamil, Kannada and Malayalam want a native speaker's check before real calls.
"""

from __future__ import annotations

import asyncio
import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from voice_agent import agent_db, campaign_script
from voice_agent.language import SUPPORTED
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
    """The language to open in: the one they spoke on their last call with us (any of the six, 28 Dec 2026);
    else the employee's first (its "Opens in")."""
    return ctx.language if ctx.language in SUPPORTED else (languages[0] if languages else "en")


# The opening, per language. {hello} is the greeting with their name if known; {agent} its name, or
# its role when it has none. Verbs kept free of the speaker's gender (Hindi and Telugu mark it).
OPENING = {
    "en": ("Hello{name_q}? This is {agent} from {business}. I'm an AI assistant, calling back as you "
           "asked when you called us. Is this a good time to talk?"),
    "hi": ("नमस्ते{name_q}? मैं {business} से {agent}, एक AI असिस्टेंट। आपने हमें कॉल करके कॉल बैक "
           "करने को कहा था। क्या अभी बात करने का सही समय है?"),
    "te": ("నమస్కారం{name_q}? నేను {business} నుండి {agent}, ఒక AI అసిస్టెంట్. మీరు మాకు కాల్ చేసినప్పుడు "
           "తిరిగి కాల్ చేయమని అడిగారు. ఇప్పుడు మాట్లాడటానికి వీలవుతుందా?"),
    "ta": ("வணக்கம்{name_q}? நான் {business} இலிருந்து {agent}, ஒரு AI அசிஸ்டன்ட். நீங்க எங்களுக்கு கால் "
           "பண்ணப்போ திரும்ப கால் பண்ண சொன்னீங்க. இப்போ பேச வசதியா இருக்குமா?"),
    "kn": ("ನಮಸ್ಕಾರ{name_q}? ನಾನು {business} ಇಂದ {agent}, ಒಂದು AI ಅಸಿಸ್ಟೆಂಟ್. ನೀವು ನಮಗೆ ಕಾಲ್ ಮಾಡಿದಾಗ ಮತ್ತೆ "
           "ಕಾಲ್ ಮಾಡೋಕೆ ಹೇಳಿದ್ರಿ. ಈಗ ಮಾತಾಡೋಕೆ ಸಮಯ ಇದೆಯಾ?"),
    "ml": ("നമസ്കാരം{name_q}? ഞാൻ {business} ൽ നിന്ന് {agent}, ഒരു AI അസിസ്റ്റന്റ്. നിങ്ങൾ ഞങ്ങളെ "
           "വിളിച്ചപ്പോൾ തിരിച്ചു വിളിക്കാൻ പറഞ്ഞിരുന്നു. ഇപ്പോൾ സംസാരിക്കാൻ സമയമുണ്ടോ?"),
}
NAME_QUESTION = {"en": ", am I speaking with {name}", "hi": ", क्या मेरी बात {name} जी से हो रही है",
                 "te": ", {name} గారితో మాట్లాడుతున్నానా", "ta": ", {name} அவங்க கிட்ட பேசுறேனா",
                 "kn": ", {name} ಅವರ ಜೊತೆ ಮಾತಾಡ್ತಿದೀನಾ", "ml": ", {name} ആണോ സംസാരിക്കുന്നത്"}
NO_AGENT_NAME = {"en": "the assistant", "hi": "असिस्टेंट", "te": "అసిస్టెంట్", "ta": "அசிஸ்டன்ட்",
                 "kn": "ಅಸಿಸ್ಟೆಂಟ್", "ml": "അസിസ്റ്റന്റ്"}


# A reminder (Phase 9d), the day before a booked visit. {at} is the time in English words
# (SPOKEN_TIMES: "ten thirty AM"), as the agent says times in every language.
REMINDER_OPENING = {
    "en": ("Hello{name_q}? This is {agent} from {business}, an AI assistant. I'm calling to remind you of "
           "your appointment with us tomorrow at {at}. Will that still work for you?"),
    "hi": ("नमस्ते{name_q}? मैं {business} से {agent}, एक AI असिस्टेंट। आपको याद दिलाने के लिए कॉल किया है "
           "कि कल {at} पर हमारे साथ आपका अपॉइंटमेंट है। क्या वह समय अब भी ठीक है?"),
    "te": ("నమస్కారం{name_q}? నేను {business} నుండి {agent}, ఒక AI అసిస్టెంట్. రేపు {at} కి మాతో మీ "
           "అపాయింట్‌మెంట్ ఉందని గుర్తు చేయడానికి కాల్ చేశాను. ఆ సమయం మీకు ఇంకా వీలవుతుందా?"),
    "ta": ("வணக்கம்{name_q}? நான் {business} இலிருந்து {agent}, ஒரு AI அசிஸ்டன்ட். நாளைக்கு {at} க்கு "
           "எங்களோட உங்க அப்பாயின்ட்மென்ட் இருக்குனு ஞாபகப்படுத்த கால் பண்ணேன். அந்த நேரம் இன்னும் உங்களுக்கு "
           "சரியா இருக்குமா?"),
    "kn": ("ನಮಸ್ಕಾರ{name_q}? ನಾನು {business} ಇಂದ {agent}, ಒಂದು AI ಅಸಿಸ್ಟೆಂಟ್. ನಾಳೆ {at} ಗೆ ನಮ್ಮ ಜೊತೆ ನಿಮ್ಮ "
           "ಅಪಾಯಿಂಟ್ಮೆಂಟ್ ಇದೆ ಅಂತ ನೆನಪಿಸೋಕೆ ಕಾಲ್ ಮಾಡಿದೆ. ಆ ಸಮಯ ಇನ್ನೂ ನಿಮಗೆ ಸರಿ ಆಗುತ್ತಾ?"),
    "ml": ("നമസ്കാരം{name_q}? ഞാൻ {business} ൽ നിന്ന് {agent}, ഒരു AI അസിസ്റ്റന്റ്. നാളെ {at} ന് ഞങ്ങളുമായി "
           "നിങ്ങളുടെ അപ്പോയിന്റ്മെന്റ് ഉണ്ടെന്ന് ഓർമ്മിപ്പിക്കാൻ വിളിച്ചതാണ്. ആ സമയം ഇപ്പോഴും നിങ്ങൾക്ക് ശരിയാകുമോ?"),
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
- "Cheppandi", "cheppu", "free-gaane unnanu", "haa", "bolo", "boliye", "sollunga", "go ahead", "yes" mean
  it is a good time: go straight on with why you called. It is not a good time only when they say so
  (busy, driving, in class, "later", "call after some time"); if you can't tell, go on.
- If it is not a good time: ask when to call back, thank them and end the call.
- If they say it's a wrong number, or they are not the person you meant to call: say sorry for the
  trouble, tell them about nothing, and end the call. They will not be called again.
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
- If they say it's a wrong number, or they are not the person you meant to call: say sorry for the
  trouble, tell them about nothing, and end the call. They will not be called again.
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
# says times). In all six languages (Hindi, Tamil, Kannada and Malayalam since 28 Dec 2026, made from INTRO, the
# step's reason and GOOD_TIME). Everything but English wants a native speaker's check before real calls.
# agreed_callback (28 Dec 2026): they said on a call that it wasn't a good time and named a time; the AI calls then.

PIPELINE_CONVERSATIONS = ("first_call", "short_callback", "interest_followup", "agreed_callback")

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
    "agreed_callback": {
        "en": ("Hello{name_q}? This is {agent} from {business}, an AI assistant. You asked me to call you back at this "
               "time, so I'm calling now. Is this a good time to talk?"),
        "te": ("నమస్కారం{name_q}? నేను {business} నుండి {agent}, ఒక AI అసిస్టెంట్. ఈ సమయానికి తిరిగి కాల్ చేయమని "
               "మీరు చెప్పారు, అందుకే ఇప్పుడు కాల్ చేస్తున్నాను. ఇప్పుడు మాట్లాడటానికి వీలవుతుందా?"),
    },
}
INTRO = {"hi": "नमस्ते{name_q}? मैं {business} से {agent}, एक AI असिस्टेंट। ",
         "ta": "வணக்கம்{name_q}? நான் {business} இலிருந்து {agent}, ஒரு AI அசிஸ்டன்ட். ",
         "kn": "ನಮಸ್ಕಾರ{name_q}? ನಾನು {business} ಇಂದ {agent}, ಒಂದು AI ಅಸಿಸ್ಟೆಂಟ್. ",
         "ml": "നമസ്കാരം{name_q}? ഞാൻ {business} ൽ നിന്ന് {agent}, ഒരു AI അസിസ്റ്റന്റ്. "}
GOOD_TIME = {"hi": "क्या अभी बात करने का सही समय है?", "ta": "இப்போ பேச வசதியா இருக்குமா?",
             "kn": "ಈಗ ಮಾತಾಡೋಕೆ ಸಮಯ ಇದೆಯಾ?", "ml": "ഇപ്പോൾ സംസാരിക്കാൻ സമയമുണ്ടോ?"}
# Each step's reason, and its own closing question where it isn't "is this a good time?" (None: GOOD_TIME).
_REASONS = {
    "first_call": {lang: ("{why} ", None) for lang in INTRO},
    "short_callback": {
        "hi": ("आपने हमें कॉल किया था, पर कॉल बीच में कट गई, इसलिए वापस कॉल कर रहे हैं। ", None),
        "ta": ("நீங்க எங்களுக்கு கால் பண்ணப்போ கால் நடுவுல கட் ஆயிடுச்சு, அதான் திரும்ப கால் பண்றேன். ", None),
        "kn": ("ನೀವು ನಮಗೆ ಕಾಲ್ ಮಾಡಿದಾಗ ಕಾಲ್ ಮಧ್ಯದಲ್ಲಿ ಕಟ್ ಆಯ್ತು, ಅದಕ್ಕೆ ಮತ್ತೆ ಕಾಲ್ ಮಾಡ್ತಿದೀನಿ. ", None),
        "ml": ("നിങ്ങൾ ഞങ്ങളെ വിളിച്ചപ്പോൾ കോൾ ഇടയ്ക്ക് കട്ടായി, അതുകൊണ്ട് തിരിച്ചു വിളിക്കുകയാണ്. ", None)},
    "interest_followup": {
        "hi": ("हमने आपको WhatsApp पर अपना ब्रोशर भेजा था, आपने देखा क्या, यह पूछने के लिए कॉल किया है। ", None),
        "ta": ("உங்களுக்கு WhatsApp ல எங்க ப்ரோஷர் அனுப்பினோம், பார்த்தீங்களானு கேட்க கால் பண்ணேன். ", None),
        "kn": ("ನಿಮಗೆ WhatsApp ಅಲ್ಲಿ ನಮ್ಮ ಬ್ರೋಷರ್ ಕಳಿಸಿದ್ವಿ, ನೋಡಿದ್ರಾ ಅಂತ ಕೇಳೋಕೆ ಕಾಲ್ ಮಾಡಿದೆ. ", None),
        "ml": ("ഞങ്ങൾ WhatsApp ൽ ബ്രോഷർ അയച്ചിരുന്നു, നിങ്ങൾ നോക്കിയോ എന്ന് ചോദിക്കാൻ വിളിച്ചതാണ്. ", None)},
    "resume_chase": {
        "hi": ("हमारी ट्रेनिंग में रुचि के लिए धन्यवाद। अपना रिज़्यूमे WhatsApp पर भेजने की याद दिलाने के लिए कॉल किया "
               "है, ताकि हमारी टीम आपके लिए सही बैच ढूंढ सके। ", None),
        "ta": ("எங்க ட்ரெயினிங் மேல ஆர்வம் காட்டினதுக்கு நன்றி. உங்க ரெஸ்யூமை WhatsApp ல அனுப்ப ஞாபகப்படுத்த கால் "
               "பண்ணேன், அப்போ எங்க டீம் உங்களுக்கு சரியான பேட்ச் பார்க்கும். ", None),
        "kn": ("ನಮ್ಮ ಟ್ರೈನಿಂಗ್ ಬಗ್ಗೆ ಆಸಕ್ತಿ ತೋರಿಸಿದ್ದಕ್ಕೆ ಧನ್ಯವಾದ. ನಿಮ್ಮ ರೆಸ್ಯೂಮ್ ಅನ್ನು WhatsApp ಅಲ್ಲಿ ಕಳಿಸೋಕೆ "
               "ನೆನಪಿಸೋಕೆ ಕಾಲ್ ಮಾಡಿದೆ, ಆಗ ನಮ್ಮ ಟೀಮ್ ನಿಮಗೆ ಸರಿಯಾದ ಬ್ಯಾಚ್ ನೋಡುತ್ತೆ. ", None),
        "ml": ("ഞങ്ങളുടെ ട്രെയിനിംഗിൽ താല്പര്യം കാണിച്ചതിന് നന്ദി. നിങ്ങളുടെ റെസ്യൂമെ WhatsApp ൽ അയയ്ക്കാൻ "
               "ഓർമ്മിപ്പിക്കാൻ വിളിച്ചതാണ്, അപ്പോൾ ഞങ്ങളുടെ ടീം നിങ്ങൾക്ക് പറ്റിയ ബാച്ച് കണ്ടെത്തും. ", None)},
    "batch_reminder": {
        "hi": ("आपका {course} बैच कल शुरू हो रहा है, यह याद दिलाने के लिए कॉल किया है। ", "क्या आप जॉइन कर पाएंगे?"),
        "ta": ("உங்க {course} பேட்ச் நாளைக்கு ஆரம்பிக்குதுனு ஞாபகப்படுத்த கால் பண்ணேன். ", "நீங்க ஜாயின் பண்ண முடியுமா?"),
        "kn": ("ನಿಮ್ಮ {course} ಬ್ಯಾಚ್ ನಾಳೆ ಶುರು ಆಗುತ್ತೆ ಅಂತ ನೆನಪಿಸೋಕೆ ಕಾಲ್ ಮಾಡಿದೆ. ", "ನೀವು ಜಾಯಿನ್ ಆಗೋಕೆ ಆಗುತ್ತಾ?"),
        "ml": ("നിങ്ങളുടെ {course} ബാച്ച് നാളെ തുടങ്ങുമെന്ന് ഓർമ്മിപ്പിക്കാൻ വിളിച്ചതാണ്. ",
               "നിങ്ങൾക്ക് ജോയിൻ ചെയ്യാൻ പറ്റുമോ?")},
    "feedback": {
        "hi": ("आपका {course} बैच पिछले हफ्ते शुरू हुआ, कैसा चल रहा है यह पूछने के लिए कॉल किया है। ",
               "क्या दो मिनट बात कर सकते हैं?"),
        "ta": ("உங்க {course} பேட்ச் போன வாரம் ஆரம்பிச்சது, எப்படி போகுதுனு கேட்க கால் பண்ணேன். ",
               "ரெண்டு நிமிஷம் பேச முடியுமா?"),
        "kn": ("ನಿಮ್ಮ {course} ಬ್ಯಾಚ್ ಕಳೆದ ವಾರ ಶುರು ಆಯ್ತು, ಹೇಗೆ ನಡೀತಿದೆ ಅಂತ ಕೇಳೋಕೆ ಕಾಲ್ ಮಾಡಿದೆ. ",
               "ಎರಡು ನಿಮಿಷ ಮಾತಾಡಬಹುದಾ?"),
        "ml": ("നിങ്ങളുടെ {course} ബാച്ച് കഴിഞ്ഞ ആഴ്ച തുടങ്ങി, എങ്ങനെ പോകുന്നു എന്ന് ചോദിക്കാൻ വിളിച്ചതാണ്. ",
               "രണ്ട് മിനിറ്റ് സംസാരിക്കാമോ?")},
    "meeting_reminder": {
        "hi": ("कल {at} पर हमारे साथ आपकी मीटिंग है, यह याद दिलाने के लिए कॉल किया है। ", "क्या वह समय अब भी ठीक है?"),
        "ta": ("நாளைக்கு {at} க்கு எங்களோட உங்க மீட்டிங் இருக்குனு ஞாபகப்படுத்த கால் பண்ணேன். ",
               "அந்த நேரம் இன்னும் உங்களுக்கு சரியா இருக்குமா?"),
        "kn": ("ನಾಳೆ {at} ಗೆ ನಮ್ಮ ಜೊತೆ ನಿಮ್ಮ ಮೀಟಿಂಗ್ ಇದೆ ಅಂತ ನೆನಪಿಸೋಕೆ ಕಾಲ್ ಮಾಡಿದೆ. ", "ಆ ಸಮಯ ಇನ್ನೂ ನಿಮಗೆ ಸರಿ ಆಗುತ್ತಾ?"),
        "ml": ("നാളെ {at} ന് ഞങ്ങളുമായി നിങ്ങളുടെ മീറ്റിംഗ് ഉണ്ടെന്ന് ഓർമ്മിപ്പിക്കാൻ വിളിച്ചതാണ്. ",
               "ആ സമയം ഇപ്പോഴും നിങ്ങൾക്ക് ശരിയാകുമോ?")},
    "agreed_callback": {
        "hi": ("आपने इस समय वापस कॉल करने को कहा था, इसलिए अभी कॉल किया है। ", None),
        "ta": ("இந்த நேரத்துக்கு திரும்ப கால் பண்ண சொன்னீங்க, அதான் இப்போ கால் பண்றேன். ", None),
        "kn": ("ಈ ಸಮಯಕ್ಕೆ ಮತ್ತೆ ಕಾಲ್ ಮಾಡೋಕೆ ಹೇಳಿದ್ರಿ, ಅದಕ್ಕೆ ಈಗ ಕಾಲ್ ಮಾಡ್ತಿದೀನಿ. ", None),
        "ml": ("ഈ സമയത്ത് തിരിച്ചു വിളിക്കാൻ നിങ്ങൾ പറഞ്ഞിരുന്നു, അതുകൊണ്ട് ഇപ്പോൾ വിളിക്കുകയാണ്. ", None)},
}
for _step, _by_lang in _REASONS.items():
    for _lang, (_reason, _ask) in _by_lang.items():
        PIPELINE_OPENING[_step][_lang] = INTRO[_lang] + _reason + (_ask or GOOD_TIME[_lang])
FIRST_CALL_WHY = {
    "student": {"en": "I'm calling about our training and placement programmes for students.",
                "te": "విద్యార్థుల కోసం మా ట్రైనింగ్ మరియు ప్లేస్‌మెంట్ ప్రోగ్రామ్‌ల గురించి కాల్ చేశాను.",
                "hi": "छात्रों के लिए हमारे ट्रेनिंग और प्लेसमेंट प्रोग्राम के बारे में कॉल किया है।",
                "ta": "மாணவர்களுக்கான எங்க ட்ரெயினிங் மற்றும் ப்ளேஸ்மென்ட் ப்ரோக்ராம் பத்தி கால் பண்ணேன்.",
                "kn": "ವಿದ್ಯಾರ್ಥಿಗಳಿಗಾಗಿ ನಮ್ಮ ಟ್ರೈನಿಂಗ್ ಮತ್ತು ಪ್ಲೇಸ್ಮೆಂಟ್ ಪ್ರೋಗ್ರಾಮ್ ಬಗ್ಗೆ ಕಾಲ್ ಮಾಡಿದೆ.",
                "ml": "വിദ്യാർത്ഥികൾക്കുള്ള ഞങ്ങളുടെ ട്രെയിനിംഗ്, പ്ലേസ്മെന്റ് പ്രോഗ്രാമുകളെക്കുറിച്ച് വിളിച്ചതാണ്."},
    "hod": {"en": "I'm calling about campus training for your students.",
            "te": "మీ విద్యార్థుల కోసం క్యాంపస్ ట్రైనింగ్ గురించి కాల్ చేశాను.",
            "hi": "आपके छात्रों के लिए कैंपस ट्रेनिंग के बारे में कॉल किया है।",
            "ta": "உங்க மாணவர்களுக்கான கேம்பஸ் ட்ரெயினிங் பத்தி கால் பண்ணேன்.",
            "kn": "ನಿಮ್ಮ ವಿದ್ಯಾರ್ಥಿಗಳಿಗಾಗಿ ಕ್ಯಾಂಪಸ್ ಟ್ರೈನಿಂಗ್ ಬಗ್ಗೆ ಕಾಲ್ ಮಾಡಿದೆ.",
            "ml": "നിങ്ങളുടെ വിദ്യാർത്ഥികൾക്കുള്ള ക്യാമ്പസ് ട്രെയിനിംഗിനെക്കുറിച്ച് വിളിച്ചതാണ്."},
}
# A college contact's role (pipeline_people.role, P5 28 Dec 2026) changes why we call.
FIRST_CALL_WHY["placement_officer"] = {
    "en": "I'm calling about placement training for your college's students.",
    "te": "మీ కాలేజీ విద్యార్థుల కోసం ప్లేస్‌మెంట్ ట్రైనింగ్ గురించి కాల్ చేశాను.",
    "hi": "आपके कॉलेज के छात्रों के लिए प्लेसमेंट ट्रेनिंग के बारे में कॉल किया है।",
    "ta": "உங்க காலேஜ் மாணவர்களுக்கான ப்ளேஸ்மென்ட் ட்ரெயினிங் பத்தி கால் பண்ணேன்.",
    "kn": "ನಿಮ್ಮ ಕಾಲೇಜಿನ ವಿದ್ಯಾರ್ಥಿಗಳಿಗಾಗಿ ಪ್ಲೇಸ್ಮೆಂಟ್ ಟ್ರೈನಿಂಗ್ ಬಗ್ಗೆ ಕಾಲ್ ಮಾಡಿದೆ.",
    "ml": "നിങ്ങളുടെ കോളേജിലെ വിദ്യാർത്ഥികൾക്കുള്ള പ്ലേസ്മെന്റ് ട്രെയിനിംഗിനെക്കുറിച്ച് വിളിച്ചതാണ്."}
FIRST_CALL_WHY["principal"] = {
    "en": "I'm calling about a training partnership with your college.",
    "te": "మీ కాలేజీతో ట్రైనింగ్ భాగస్వామ్యం గురించి కాల్ చేశాను.",
    "hi": "आपके कॉलेज के साथ ट्रेनिंग पार्टनरशिप के बारे में कॉल किया है।",
    "ta": "உங்க காலேஜோட ட்ரெயினிங் பார்ட்னர்ஷிப் பத்தி கால் பண்ணேன்.",
    "kn": "ನಿಮ್ಮ ಕಾಲೇಜಿನ ಜೊತೆ ಟ್ರೈನಿಂಗ್ ಪಾರ್ಟ್ನರ್‌ಶಿಪ್ ಬಗ್ಗೆ ಕಾಲ್ ಮಾಡಿದೆ.",
    "ml": "നിങ്ങളുടെ കോളേജുമായുള്ള ട്രെയിനിംഗ് പങ്കാളിത്തത്തെക്കുറിച്ച് വിളിച്ചതാണ്."}
ROLES = ("hod", "placement_officer", "principal")
ROLE_WHO = {"hod": "the head of a department (HOD) at a college", "placement_officer": "the placement officer of a college",
            "principal": "the principal of a college"}

# The first-call scripts (P5): what the AI does once they say it's a good time. The business changes them on the
# Train page (workspaces.pipeline_scripts); empty means these. One for students; one for college contacts that
# adapts to their role.
FIRST_CALL_SCRIPTS = {
    "student": (
        "1. Check you are speaking to the student. Ask which college they study at, their branch and their year of "
        "passing (skip what we already know).\n"
        "2. Ask which course or kind of job they are looking for. If they name a course we teach, tell them its next "
        "batch from the facts you have: when it starts, the timings and the seats left.\n"
        "3. Explain how our training and placement support works, from the facts you have.\n"
        "4. Ask whether you may send the course details on WhatsApp to this number. If they don't name a course, "
        "offer to send our course list so they can pick one.\n"
        "5. Thank them and end the call."),
    "college": (
        "1. Check you are speaking to the right person at the college. Confirm their department if we don't know it.\n"
        "2. An HOD: offer campus training for their department's students. Ask how many students are in the final "
        "and pre-final years, and offer a meeting with our team.\n"
        "3. A placement officer: offer placement training for their students. Ask about their coming placement "
        "drives, and offer a meeting with our team.\n"
        "4. A principal: offer a training partnership for the whole college, and offer a meeting with our team.\n"
        "5. Ask whether you may send our college brochure on WhatsApp to this number.\n"
        "6. Thank them and end the call."),
}
MAX_SCRIPT = 3000
SCRIPT_STEPS = ("first_call", "agreed_callback")  # the calls that follow the script (a call back goes on from it)


def clean_script(text: str) -> str:
    """The business's script as the note carries it: printable lines, no headings of its own (a line starting with
    #), no end-call marker, at most MAX_SCRIPT characters."""
    lines = []
    for line in str(text or "").replace("\r", "").split("\n"):
        line = "".join(ch for ch in line if ch.isprintable()).strip()
        line = line.lstrip("#").strip() if line.startswith("#") else line
        lines.append(line.replace(END_CALL, ""))
    return "\n".join(lines).strip()[:MAX_SCRIPT]


def script_for(person: dict) -> str:
    own = clean_script(person.get("script") or "")
    return own or FIRST_CALL_SCRIPTS["college" if person.get("kind") == "hod" else "student"]


NO_COURSE = {"en": "training", "te": "ట్రైనింగ్", "hi": "ट्रेनिंग", "ta": "ட்ரெயினிங்", "kn": "ಟ್ರೈನಿಂಗ್", "ml": "ട്രെയിനിംഗ്"}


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
    if kind == "hod" and person.get("role") in FIRST_CALL_WHY:
        kind = person["role"]
    meeting = _meeting(ctx)
    text = lines[lang].format(name_q=name_q, agent=agent, business=business, why=FIRST_CALL_WHY[kind][lang],
                              course=str(person.get("course") or "")[:60] or NO_COURSE[lang],
                              at=clock_words(meeting) if meeting else "")
    return text, lang


PIPELINE_NOTE = """This is a call you are making, not one you received: {what}. {who} is {kind}{known}.
You have already said who you are, that you are an AI, and why you are calling, and asked if it is a good time.
- "Cheppandi", "cheppu", "free-gaane unnanu", "haa", "bolo", "boliye", "sollunga", "go ahead", "yes" mean
  it is a good time: go straight on with why you called. It is not a good time only when they say so
  (busy, driving, in class, "later", "call after some time"); if you can't tell, go on.
- If it is not a good time: ask when to call back, thank them and end the call. The AI calls them then.
- If they say it's a wrong number, or they are not the person you meant to call: say sorry for the
  trouble, tell them about nothing, and end the call. They will not be called again.
- If they do not want calls: say sorry, say you will not call them again, and end the call.
{steps}
- Never bring up fees or payment yourself, and never say a fee or any price: only if they ask, say the team
  will call them with the details.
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
    "agreed_callback": ("a call back at the time they asked for: on their last call it wasn't a good time",
                        "- Otherwise go on from where you left off: your usual steps, the details your team needs, and\n"
                        "  ask whether you may send the details on WhatsApp to this number, if not asked before."),
    "meeting_reminder": ("a reminder: they have a meeting with us tomorrow",
                         "- The meeting: {meeting}. If it still works: thank them, say the team will be expecting them,\n"
                         "  and end the call. If they want another time or to cancel: do not offer or book a time\n"
                         "  yourself; say the team will call them to arrange it, thank them and end the call."),
}


def pipeline_note(ctx: Outbound, business: str) -> str:
    person = _person(ctx)
    what, steps = PIPELINE_STEPS[ctx.step]
    kind = (ROLE_WHO.get(person.get("role"), "the head of a department or the placement officer of a college")
            if person.get("kind") == "hod" else "a student")
    bits = [b for b in (person.get("college"), person.get("branch"),
                        f"wants {person['interest']}" if person.get("interest") else "") if b]
    batch = ", ".join(b for b in (str(person.get("course") or ""), f"starting {_day(person.get('starts_on'))}"
                                  if _day(person.get("starts_on")) else "", str(person.get("timing") or ""),
                                  str(person.get("mode") or "")) if b) or "not noted"
    meeting = _meeting(ctx)
    meeting_text = (f"{meeting.astimezone(INDIA):%A %d %B} at {clock_words(meeting)}" if meeting else "not noted")
    known = f" ({', '.join(str(b)[:80] for b in bits)})" if bits else ""
    if person.get("students_count"):
        known += f". Students: {str(person['students_count'])[:20]}"
    if ctx.summary:
        known += f". What we know about them: {ctx.summary[:600].rstrip('.')}"
    steps = steps.format(batch=batch, meeting=meeting_text)
    if ctx.step in SCRIPT_STEPS:
        script = "\n".join("  " + line for line in script_for(person).split("\n") if line)
        steps = ("- Otherwise follow the business's script for this call, in your own words, in the language of the "
                 "call, one\n  question at a time, and ask whether you may send the details on WhatsApp to this "
                 "number:\n" + script)
    return PIPELINE_NOTE.format(what=what, who=ctx.name or "This person", kind=kind, known=known,
                                steps=steps, marker=END_CALL)
