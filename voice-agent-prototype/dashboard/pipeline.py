"""The Pipeline, part 2 (26 Dec 2026, the MayInKrish pilot; migrations/0050): every call sorted into a list, each
person's timeline, the to-dos, and the 9 AM summary.

    lines = await sort_once(db, now)               # the dashboard's worker: the calls not sorted yet
    decision = decide(call, person, now, tz, had_short_callback)   # the rule, on its own (no database)
    view = await home(db, session, tz)             # the Pipeline's pages: home, people, a person, to-dos
    sent = await daily_once(db, mailer, now)       # the owner's 9 AM summary, once a day

How a call is sorted (the user's decisions, 25 Dec 2026):
  - a wrong number: on Wrong number, nothing more;
  - they asked not to be called (do_not_call from the call): No, and no contact from then on;
  - under SHORT_S seconds: Call again, and the AI calls back once, the next morning; a second short call after
    that call back: No response. Someone further along (interested, resume in, enrolled, a meeting) keeps their list;
  - a college HOD: a meeting agreed on the call is Meeting booked (the team confirms it); otherwise HOD yes (the AI
    sends the college brochure, the team fixes a meeting), or HOD no when they said no;
  - a student who said no: No, and the AI's plans for them are cancelled ("no means no");
  - a student who wants a course or a job: Interested (the AI sends the brochure and asks for the resume);
  - a student who neither said yes nor no: Waiting for reply (the AI sends the brochure and asks YES or NO);
  - asked about the fee: a to-do for the team to call back with it (the AI never says a fee).
They said no to WhatsApp: no brochure; the team follows up by phone instead. The AI's to-dos are carried out by the
next parts (WhatsApp, automatic calls); until then they show as planned.

A person's overall summary is put together from what is known, the latest step and the next one: no paid request.
"""

from __future__ import annotations

import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

import psycopg

from dashboard import activity, ai_skip
from dashboard.auth import Session
from dashboard.db import Database
from dashboard.leads import mask
from dashboard.phones import normalize_phone
from voice_agent import prices

log = logging.getLogger(__name__)

SHORT_S = 30
SORT_EVERY_S = 10
SORT_AT_ONCE = 20
INDIA = ZoneInfo("Asia/Kolkata")
CALL_AGAIN_AT = time(10, 0)  # the short call's call back: the next morning (the owner's hour: TIMINGS)
# The follow-up timings (migrations/0069, the lifecycle plan's part 5): (Callvilo's default, lowest, highest), the
# owner's own from the Train page (workspaces.pipeline_timings). A timing not saved, or out of range, is the default.
TIMINGS = {"call_again_hour": (10, 9, 19), "interest_followup_hours": (24, 4, 168),
           "resume_chase_hours": (48, 12, 336), "feedback_days": (7, 3, 30)}
# Each automatic step and the lists it is for (migrations/0069 pipeline_step_lists(), the same): on any other list
# it is needless and is cancelled (a trigger), never planned (decide) and never called (pipeline_calls.queue_for).
# The first call is not tied to a list: someone added from a sheet may come on Interested and still needs it.
STEP_LISTS = {"short_callback": ("new", "contact_attempted", "college_new", "college_contacted"),
              "interest_followup": ("decision_pending",),
              "resume_chase": ("resume_pending",),
              "batch_reminder": ("enrolled",), "wa_batch_reminder": ("enrolled",), "feedback": ("enrolled",),
              "meeting_reminder": ("meeting_booked",), "wa_meeting_reminder": ("meeting_booked",)}


def timings(saved: dict | None) -> dict[str, int]:
    """The workspace's follow-up timings: its own where saved and in range, else Callvilo's defaults."""
    out = {}
    for key, (default, low, high) in TIMINGS.items():
        value = (saved or {}).get(key)
        ok = isinstance(value, int) and not isinstance(value, bool) and low <= value <= high
        out[key] = value if ok else default
    return out


def step_fits(kind: str, segment: str) -> bool:
    """Whether an AI step is for this list (a step not tied to a list always is)."""
    return kind not in STEP_LISTS or segment in STEP_LISTS[kind]
DAILY_FROM = time(9, 0)
PAGE_SIZE = 25

# The lists: label, who they are for, and what it means. One lifecycle for students (and job seekers, parents ...)
# and one for colleges (29 Dec 2026, the owner's "Karthik 2.0" plan, migrations/0065).
SEGMENTS = {
    "new": ("New lead", "student", "Added, not talked to yet"),
    "contact_attempted": ("Contact attempted", "student", "Called, but the call was under 30 seconds or nobody talked"),
    "interested": ("Interested", "student", "Wants a course or a job"),
    "decision_pending": ("Counselling / decision pending", "student", "Talked, hasn't said yes or no yet"),
    "resume_pending": ("Resume pending", "student", "Asked for their resume, not sent yet"),
    "resume_received": ("Resume received", "student", "Sent their resume"),
    "qualified": ("Qualified / ready to enrol", "student", "The right course is found, ready to join"),
    "enrolled": ("Enrolled", "student", "Joined a batch"),
    "not_interested": ("Not interested", "student", "Said no: no more contact"),
    "lost": ("Lost / inactive", "student", "Didn't pick up or talk, even after the call back"),
    "wrong_number": ("Wrong number", "student", "Meant to call someone else"),
    "college_new": ("New college contact", "hod", "Added, not talked to yet"),
    "college_contacted": ("Contacted", "hod", "Called, but the call was short or nobody talked"),
    "college_interested": ("Interested", "hod", "Interested in campus training"),
    "requirement_identified": ("Requirement identified", "hod", "Their training need is known"),
    "meeting_proposed": ("Meeting proposed", "hod", "A meeting was offered, no time agreed yet"),
    "meeting_booked": ("Meeting booked", "hod", "A meeting with the team is agreed"),
    "meeting_completed": ("Meeting completed", "hod", "The team met them"),
    "proposal": ("Proposal / discussion", "hod", "A proposal is with them"),
    "partnership_confirmed": ("Partnership confirmed", "hod", "Agreed to work with us"),
    "college_not_interested": ("Not interested", "hod", "Said no"),
    "follow_up_later": ("Follow-up later", "hod", "Not now: to be called again later"),
}
STUDENT_LISTS = ("new", "contact_attempted", "interested", "decision_pending", "resume_pending", "resume_received",
                 "qualified", "enrolled", "not_interested", "lost")
COLLEGE_LISTS = ("college_new", "college_contacted", "college_interested", "requirement_identified",
                 "meeting_proposed", "meeting_booked", "meeting_completed", "proposal", "partnership_confirmed",
                 "college_not_interested", "follow_up_later")
HOD_LISTS = COLLEGE_LISTS
CLOSED = ("not_interested", "lost", "wrong_number", "college_not_interested")  # nothing more is planned for them
EARLY = {"new", "contact_attempted", "lost"}  # a short call moves only these (a college's are read as these)
FURTHER = {"interested", "resume_pending", "resume_received", "qualified", "enrolled"}  # an unclear call keeps these
COLLEGE_FURTHER = {"requirement_identified", "meeting_proposed", "meeting_booked", "meeting_completed", "proposal",
                   "partnership_confirmed"}  # a college's call that says yes again never moves these back
# A list's match on the other side, when someone turns out to be a college contact (or a student) after all.
TO_COLLEGE = {"new": "college_new", "contact_attempted": "college_contacted", "lost": "follow_up_later",
              "not_interested": "college_not_interested", "interested": "college_interested",
              "decision_pending": "college_interested", "resume_pending": "college_interested",
              "resume_received": "college_interested", "qualified": "college_interested",
              "enrolled": "college_interested"}
TO_STUDENT = {"college_new": "new", "college_contacted": "contact_attempted", "follow_up_later": "lost",
              "college_not_interested": "not_interested"}
EARLY_OF = {"college_new": "new", "college_contacted": "contact_attempted", "follow_up_later": "lost"}
# How far along a list is (P2, 29 Dec 2026): an automatic step (a call sorted, a WhatsApp tap, a call not reached)
# never moves someone to a list lower than theirs; a no, a wrong number or a later call that says yes again
# ("newest decision wins") can. The team's own moves are not held to it.
RANK = {"new": 0, "contact_attempted": 1, "lost": 1, "decision_pending": 2, "interested": 3, "resume_pending": 4,
        "resume_received": 5, "qualified": 6, "enrolled": 7,
        "college_new": 0, "college_contacted": 1, "follow_up_later": 1, "college_interested": 2,
        "requirement_identified": 3, "meeting_proposed": 4, "meeting_booked": 5, "meeting_completed": 6, "proposal": 7,
        "partnership_confirmed": 8}
# What a college said about its needs on a call: Requirement identified.
NEED_FIELDS = ("requirements", "requirement", "training_need", "training_needs", "needs", "students_count")


def onward(current: str, new: str) -> str:
    """The list an automatic step leaves them on: `new`, unless it is lower than where they are (a closed list,
    Not interested or a wrong number, always goes; from one, any list does)."""
    if new == current or new in CLOSED or current in CLOSED or current not in RANK or new not in RANK:
        return new
    return new if RANK[new] >= RANK[current] else current


# A team to-do's own priority and reason, by kind (migrations/0068); the call's interest level moves the rest.
TASK_PRIORITY = {"price_callback": ("high", "Asked about the fee: only the team talks about fees"),
                 "handoff": ("high", "Needs someone from the team"),
                 "confirm_meeting": ("high", "A meeting day agreed on the call"),
                 "call_back": ("medium", "A call back agreed on the call"),
                 "fix_meeting": ("medium", "A college interested in campus training"),
                 "follow_up_phone": ("medium", "No WhatsApp: the team follows up by phone"),
                 "review_resume": ("medium", "Their resume came on WhatsApp"),
                 "review_file": ("low", "A file came on WhatsApp")}
LEVELS = ("hot", "warm", "cold")


def interest_level(fields: dict) -> str:
    """'hot', 'warm', 'cold' or '' from the noted interest level ("Hot: ready to join")."""
    said = _text(fields.get("interest_level")).lower()
    return next((w for w in LEVELS if said.startswith(w) or re.match(rf"\W*{w}\b", said)), "")


def _prioritise(d: "Decision", fields: dict, now: datetime) -> None:
    """The team's to-dos from a call get their priority and reason: the kind's own, then the caller's interest
    level (hot is high, cold is low); why a person is needed becomes a to-do of its own, or the fee one's reason."""
    why = _text(fields.get("handoff_reason"))[:200]
    if why and not d.cancel_ai:
        fee = next((t for t in d.tasks if t.kind == "price_callback"), None)
        if fee is not None:
            fee.reason = f"Asked about the fee. Why a person is needed: {why}"
        else:
            d.tasks.append(TaskPlan("handoff", f"Talk to them: {why}"[:200], "team", now,
                                    reason=f"Why a person is needed: {why}"))
    level = interest_level(fields)
    for t in d.tasks:
        if t.owner != "team":
            continue
        priority, reason = TASK_PRIORITY.get(t.kind, ("", ""))
        t.priority, t.reason = t.priority or priority, t.reason or reason
        if level == "hot" and t.priority != "high":
            t.priority, t.reason = "high", (t.reason + "; " if t.reason else "") + "Interest: hot"
        elif level == "cold" and t.priority == "medium":
            t.priority, t.reason = "low", (t.reason + "; " if t.reason else "") + "Interest: cold"


def list_for(kind: str, segment: str) -> str:
    """The list on their side: a college contact's "Contact attempted" is "Contacted", a student's "Meeting booked"
    is "Interested"."""
    if segment == "wrong_number":
        return segment
    if kind == "hod":
        return segment if segment in COLLEGE_LISTS else TO_COLLEGE.get(segment, "college_contacted")
    return segment if segment in STUDENT_LISTS else TO_STUDENT.get(segment, "interested")


# Who they are (migrations/0065): asked on the call, set by the team. A parent is filed under the student's name.
CONTACT_TYPES = {"student": "Student", "job_seeker": "Job seeker", "working_professional": "Working professional",
                 "parent": "Parent", "college": "College", "existing_student": "Existing student",
                 "partner_college": "Partner college", "general": "General enquiry"}
CONTACT_WORDS = (("parent", ("parent", "father", "mother", "guardian", "son", "daughter", "నాన్న", "అమ్మ", "తల్లిదండ్రులు")),
                 ("existing_student", ("existing student", "already joined", "current student", "enrolled student")),
                 ("partner_college", ("partner college", "already partner", "existing partner")),
                 ("working_professional", ("working", "employee", "employed", "professional", "job change",
                                           "experience")),
                 ("job_seeker", ("job seeker", "fresher", "looking for a job", "searching for a job", "unemployed",
                                 "passed out")),
                 ("college", ("hod", "head of", "principal", "placement officer", "tpo", "faculty", "college staff",
                              "lecturer", "professor")),
                 ("student", ("student", "b.tech", "btech", "degree", "diploma", "final year")))


def contact_type_of(fields: dict, kind: str, current: str = "") -> str:
    """Who they are, from what the call noted ("Student or college"); else as before; else from their kind."""
    said = _text(fields.get("caller_type") or fields.get("contact_type")).lower().replace("_", " ")
    for key, words in CONTACT_WORDS:
        if said and (said == key.replace("_", " ") or _words(said, words)):
            if (kind == "hod") != (key in ("college", "partner_college")):
                continue  # a college contact stays one, and a student one
            return key
    if current in CONTACT_TYPES and (kind == "hod") == (current in ("college", "partner_college")):
        return current
    return "college" if kind == "hod" else "student"


# Labels worked out from what is open for them (no column of their own): shown next to their list.
FLAGS = {"call_again": "Call again", "waiting_reply": "Waiting for reply", "fee_enquiry": "Fee enquiry",
         "callback_scheduled": "Callback scheduled", "whatsapp_pending": "WhatsApp pending"}
FLAG_OF_TASK = {"short_callback": "call_again", "price_callback": "fee_enquiry", "agreed_callback": "callback_scheduled",
                "call_back": "callback_scheduled", "send_brochure": "whatsapp_pending", "ask_resume": "whatsapp_pending",
                "send_college_brochure": "whatsapp_pending", "send_course": "whatsapp_pending",
                "send_timings": "whatsapp_pending", "send_course_list": "whatsapp_pending",
                "wa_batch_reminder": "whatsapp_pending", "wa_meeting_reminder": "whatsapp_pending"}
FLAGS_SQL = ("ARRAY(SELECT DISTINCT x.kind FROM pipeline_tasks x WHERE x.workspace_id = %(ws)s AND x.person_id = p.id"
             " AND x.status = 'open' AND x.kind = ANY(%(flag_kinds)s))")


def flags(open_kinds, segment: str, brochure_sent: bool) -> list[tuple[str, str]]:
    """(key, label) for the flags shown: from their open to-dos, and Waiting for reply when the brochure went and
    they haven't decided."""
    keys = {FLAG_OF_TASK[k] for k in open_kinds or () if k in FLAG_OF_TASK}
    if brochure_sent and segment == "decision_pending":
        keys.add("waiting_reply")
    return [(k, FLAGS[k]) for k in FLAGS if k in keys]


PRICE_WORDS = prices.PRICE_WORDS  # voice_agent/prices.py (29 Dec 2026)
HOD_WORDS = ("hod", "head of", "placement officer", "principal", "tpo", "faculty", "department", "lecturer", "professor",
             "college", "staff")
STUDENT_WORDS = ("student", "graduate", "fresher", "b.tech", "btech", "degree", "diploma", "job seeker", "passed out")
NO_WORDS = ("not interested", "no interest", "not now", "don't want", "do not want", "వద్దు", "ఇష్టం లేదు", "नहीं",
            "வேண்டாம்")
YES_OK = ("yes", "ok", "okay", "sure", "send", "fine", "haa", "avunu", "అవును", "సరే", "हाँ", "हां", "ஆமா", "சரி")
NOT_TALKED = ("closed", "no_credit")  # the line was closed, or out of credit: they never talked to the AI


@dataclass
class CallFacts:
    direction: str
    duration_s: int
    outcome: str
    summary: str
    fields: dict
    caller_text: str
    opted_out: bool
    callback_at: datetime | None
    started_at: datetime
    booked_in_calendar: bool = False  # the agent put the booking in the workspace's Google Calendar


@dataclass
class TaskPlan:
    kind: str
    title: str
    owner: str  # 'ai' or 'team'
    due_at: datetime | None = None
    detail: str = ""  # what it is about, where one kind has several: the course of a send_course (migrations/0059)
    priority: str = ""  # 'high', 'medium', 'low'; '' is the kind's own (TASK_PRIORITY), else from the due time
    reason: str = ""  # why it is there, in a few words (migrations/0068)


@dataclass
class Decision:
    segment: str
    kind: str
    tasks: list[TaskPlan] = field(default_factory=list)
    cancel_ai: bool = False  # their plans for the AI are off: they said no, or asked not to be called
    cancel: tuple[str, ...] = ()  # open to-dos of these kinds are done with (a long call after a short one)
    no_contact: bool = False
    note: str = ""


def _text(value) -> str:
    return " ".join(str(value or "").split())


def _words(text: str, words: tuple[str, ...]) -> bool:
    """Any of these words in the text: whole words for English, anywhere for Indian scripts (ఫీజులు has ఫీజు)."""
    text = (text or "").lower()
    return any((w in text) if not w.isascii() else re.search(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", text)
               for w in words)


def kind_of(fields: dict, summary: str, current: str = "student") -> str:
    """'hod' or 'student', from what the call noted ("Student or college"), else its summary, else as before."""
    said = _text(fields.get("caller_type")).lower()
    if said:  # "a college student" is a student: the student words first
        return "student" if _words(said, STUDENT_WORDS) else "hod" if _words(said, HOD_WORDS) else current
    if _words(summary, ("hod", "head of department", "placement officer", "principal", "tpo", "campus training")):
        return "hod"
    return current


def interest_of(fields: dict, outcome: str) -> str:
    """'yes', 'no' or 'unclear'."""
    if outcome == "not_interested":
        return "no"
    said = _text(fields.get("interest")).lower()
    if said and (_words(said, NO_WORDS) or said in ("no", "none", "nothing", "nil")):
        return "no"
    if outcome in ("booked", "call_back") or said:
        return "yes"
    return "unclear"


def whatsapp_of(fields: dict) -> bool | None:
    said = _text(fields.get("whatsapp_ok")).lower()
    if not said:
        return None
    if said.startswith(("no", "not", "don't", "do not")) or "no whatsapp" in said:
        return False
    return True if _words(said, YES_OK) or said.startswith("y") else None


def asked_price(caller_text: str) -> bool:
    """The caller asked about a fee or a price (the same words the phone agent notes a price question by)."""
    return prices.asked_price(caller_text)


# What a student asked for on the call decides the WhatsApp after it (28 Dec 2026, the owner: "I asked for Python,
# so send me that course"). Read from the caller's own words, matched against the workspace's courses (its batches):
# the AI's words would match every course it listed.
MAX_COURSES = 2  # one message per course they named, at most this many
MAX_MESSAGES = 2  # WhatsApps after one call
TIMING_WORDS = ("timing", "timings", "batch", "batches", "schedule", "start date", "starting date", "when does",
                "when will", "when is", "class time", "ఎప్పుడు", "టైమింగ్", "బ్యాచ్", "कब", "टाइमिंग", "बैच",
                "எப்போ", "டைமிங்", "பேட்ச்")
RESUME_WORDS = ("resume", "resumes", "cv", "biodata", "bio data", "రెజ్యూమ్", "రెస్యూమ్", "रिज्यूम", "रेज़्यूमे",
                "ரெஸ்யூம்")
# Words of a course's name that don't tell one course from another.
COMMON_COURSE_WORDS = frozenset(("and", "the", "of", "for", "with", "in", "to", "course", "courses", "training",
                                 "program", "programme", "basics", "advanced", "systems", "system", "design",
                                 "development", "full", "stack", "data", "batch", "online", "offline", "class",
                                 "engineering", "technology", "certification"))


def course_words(course: str) -> set[str]:
    """The words that name this course: "Python and Data Analytics" -> python, analytics;
    "CAD: AutoCAD, CATIA and SolidWorks" -> cad, autocad, catia, solidworks."""
    words = re.findall(r"[a-z0-9+#]+", (course or "").lower())
    return {w for w in words if w not in COMMON_COURSE_WORDS and (len(w) >= 3 or w in ("c", "c++", "ai", "ml", "r"))
            and not w.isdigit()}


def courses_asked(text: str, courses) -> list[str]:
    """The courses named in `text`, in the order first named (each course once)."""
    text = (text or "").lower()
    found = []
    for course in dict.fromkeys(c for c in courses if c):
        at = [m.start() for w in course_words(course)
              for m in re.finditer(r"(?<![a-z0-9])" + re.escape(w) + r"(?![a-z0-9])", text)]
        if at:
            found.append((min(at), course))
    return [c for _, c in sorted(found)]


def asked_timings(caller_text: str) -> bool:
    return _words(caller_text, TIMING_WORDS)


def will_send_resume(caller_text: str) -> bool:
    return _words(caller_text, RESUME_WORDS)


def student_messages(call: CallFacts, courses, interest: str, now: datetime) -> list[TaskPlan]:
    """The WhatsApps for what a student asked (the owner, 28 Dec 2026): a course they named, its details (its batch
    timings if they asked for timings), one message per course; no course named, the course list (the AI offers it
    on the call). Interested, or they said they'd send a resume: the resume request. At most MAX_MESSAGES."""
    asked = courses_asked(" ".join((call.caller_text, _text(call.fields.get("interest")))), courses)[:MAX_COURSES]
    timings = asked_timings(call.caller_text)
    plans = [TaskPlan("send_timings", f"Send the {c} batch timings on WhatsApp", "ai", now, c) if timings else
             TaskPlan("send_course", f"Send the {c} course details on WhatsApp", "ai", now, c) for c in asked]
    if not plans:
        plans.append(TaskPlan("send_course_list", "Send the course list on WhatsApp so they can pick a course", "ai",
                              now))
    if interest == "yes" or will_send_resume(call.caller_text):
        plans = plans[:MAX_MESSAGES - 1] + [TaskPlan("ask_resume", "Ask for their resume on WhatsApp", "ai", now)]
    return plans[:MAX_MESSAGES]


def said_enough(call: "CallFacts") -> bool:
    """They told the AI something to sort them by, however short the call (P2, 29 Dec 2026): a clear no, a
    meeting agreed, or what they want. Only a short call with nothing like it is a contact attempt."""
    if call.outcome in NOT_TALKED:
        return False
    if call.duration_s >= SHORT_S:
        return True
    return call.outcome in ("booked", "not_interested") or bool(_text(call.fields.get("interest")))


def needs_noted(fields: dict) -> bool:
    return any(_text(fields.get(k)) for k in NEED_FIELDS)


def next_morning(now: datetime, tz: ZoneInfo, hour: int = CALL_AGAIN_AT.hour) -> datetime:
    local = now.astimezone(tz)
    return datetime.combine(local.date() + timedelta(days=1), time(hour, 0), tzinfo=tz)


def decide(call: CallFacts, person: dict | None, now: datetime, tz: ZoneInfo, had_short_callback: bool,
           courses: tuple[str, ...] = (), call_again_hour: int = CALL_AGAIN_AT.hour) -> Decision:
    """Where this call puts its person, and what is to be done next. `courses`: the workspace's courses (its
    batches); with them a student's WhatsApps follow what they asked for (student_messages), without them the
    brochure goes as before. The list is on their side: a college contact's short call is Contacted."""
    was = (person or {}).get("segment") or ""
    if was in EARLY_OF:  # a college's early lists read as a student's here
        person = {**person, "segment": EARLY_OF[was]}
    d = _decide(call, person, now, tz, had_short_callback, courses, call_again_hour)
    d.segment = list_for(d.kind, d.segment)
    if was:  # never back down the list
        d.segment = onward(list_for(d.kind, was), d.segment)
    d.tasks = [t for t in d.tasks if t.owner != "ai" or step_fits(t.kind, d.segment)]  # only steps for their list
    _prioritise(d, call.fields, now)
    return d


def _decide(call: CallFacts, person: dict | None, now: datetime, tz: ZoneInfo, had_short_callback: bool,
            courses: tuple[str, ...], call_again_hour: int = CALL_AGAIN_AT.hour) -> Decision:
    current = (person or {}).get("segment") or "new"
    kind = kind_of(call.fields, call.summary, (person or {}).get("kind") or "student")
    no_contact = bool((person or {}).get("no_contact"))
    if call.outcome == "wrong_number":
        return Decision("wrong_number", kind, cancel_ai=True, note="Wrong number")
    if call.opted_out:
        return Decision("not_interested", kind, cancel_ai=True, no_contact=True,
                        note="Asked not to be called again")
    tasks: list[TaskPlan] = []
    if asked_price(call.caller_text):
        tasks.append(TaskPlan("price_callback", "Asked about the fee: call back with the fee details", "team", now))
    # Not a good time, and they named one (28 Dec 2026, the owner: "book the call back automatically"): the AI calls
    # them then, in calling hours, instead of a to-do for the team. Before the 30-second rule: "call me at six" is short.
    if call.outcome == "call_back" and call.callback_at is not None and call.callback_at > now and not no_contact:
        tasks.append(TaskPlan("agreed_callback", "Call back at the time they asked for", "ai", call.callback_at))
        if current in EARLY and (not said_enough(call) or not _text(call.fields.get("interest"))):
            # They didn't get to talk: on Call again, with the AI's call at their time, not the next-morning one.
            return Decision("contact_attempted", kind, tasks, cancel=("short_callback",),
                            note="Not a good time: the AI calls back when they asked")
    if not said_enough(call):
        if current not in EARLY:
            return Decision(current, kind, tasks, note="A short call; their list stays as it was")
        if had_short_callback and current in ("contact_attempted", "lost"):
            return Decision("lost", kind, tasks, note="Short again after the call back")
        if not no_contact:
            tasks.append(TaskPlan("short_callback", "Call again: the last call was under 30 seconds", "ai",
                                  next_morning(now, tz, call_again_hour)))
        return Decision("contact_attempted", kind, tasks, note="Under 30 seconds" if call.outcome not in NOT_TALKED
                        else "They didn't get to talk to the AI")
    interest = interest_of(call.fields, call.outcome)
    whatsapp = whatsapp_of(call.fields)
    cancel = ("short_callback",)
    if kind == "hod":
        if interest == "no":
            return Decision("college_not_interested", kind, tasks, cancel_ai=True, cancel=cancel, note="The HOD said no")
        if call.outcome == "booked":  # a day agreed on the call: proposed; the team (or the calendar) books it
            tasks.append(TaskPlan("confirm_meeting", "Confirm the meeting with the HOD", "team", call.callback_at or now))
            segment = "meeting_booked" if call.booked_in_calendar else "meeting_proposed"
        else:
            segment = "requirement_identified" if needs_noted(call.fields) else "college_interested"
            if current not in COLLEGE_FURTHER:
                tasks.append(TaskPlan("fix_meeting", "Call the HOD to fix a meeting", "team", now))
        if whatsapp is False:
            tasks.append(TaskPlan("follow_up_phone", "No WhatsApp: send the campus training details another way",
                                  "team", now))
        elif not no_contact:
            tasks.append(TaskPlan("send_college_brochure", "Send the college brochure on WhatsApp", "ai", now))
        return Decision(segment, kind, tasks, cancel=cancel, note={
            "college_interested": "HOD interested", "requirement_identified": "Their training need noted",
            "meeting_proposed": "A meeting day agreed: the team confirms it",
            "meeting_booked": "Meeting booked in the calendar"}[segment])
    if interest == "no":
        return Decision("not_interested", kind, tasks, cancel_ai=True, cancel=cancel, note="Said no")
    if interest == "yes":
        segment = current if current in FURTHER else "interested"
        if (call.outcome == "call_back" and call.callback_at
                and not any(t.kind == "agreed_callback" for t in tasks)):  # a time already passed, or no contact
            tasks.append(TaskPlan("call_back", "Call back as agreed on the call", "team", call.callback_at))
        if segment == "interested":
            if whatsapp is False:
                tasks.append(TaskPlan("follow_up_phone", "No WhatsApp: ask for the resume by phone", "team", now))
            elif not no_contact:
                tasks += student_messages(call, courses, interest, now) if courses else [
                    TaskPlan("ask_resume", "Send the brochure on WhatsApp and ask for their resume", "ai", now)]
        return Decision(segment, kind, tasks, cancel=cancel, note="Interested")
    segment = current if current in FURTHER or current == "decision_pending" else "decision_pending"
    if segment == "decision_pending":
        if whatsapp is False:
            tasks.append(TaskPlan("follow_up_phone", "No WhatsApp: call to ask whether they're interested", "team",
                                  now + timedelta(days=1)))
        elif not no_contact:
            tasks += student_messages(call, courses, interest, now) if courses else [
                TaskPlan("send_brochure", "Send the brochure on WhatsApp and ask: interested? YES or NO", "ai", now)]
    return Decision(segment, kind, tasks, cancel=cancel, note="Didn't say yes or no")


def duration_text(seconds: int) -> str:
    seconds = max(0, int(seconds or 0))
    return f"{seconds} s" if seconds < 60 else f"{seconds // 60} min" + (f" {seconds % 60} s" if seconds % 60 else "")


def _year(said: str) -> str:
    """"passing 2026" for a year; a current year ("3rd year") as it was said."""
    said = _text(said)
    return f"passing {said}" if re.fullmatch(r"(19|20)\d\d", said) else said


def overall_summary(person: dict, last_event: str, next_task: str) -> str:
    """Who they are, what they want, where they are, the latest step and the next one."""
    ctype = person.get("contact_type") or ""
    who = "College HOD" if person["kind"] == "hod" and ctype in ("", "college") else \
        CONTACT_TYPES.get(ctype, "Student") if ctype else "Student"
    bits = [b for b in (person.get("name"), person.get("college"), person.get("branch"),
                        _year(person.get("year_of_passing") or "")) if b]
    parts = [f"{who}{': ' + ', '.join(bits) if bits else ''}."]
    if person.get("interest"):
        parts.append(f"Wants: {person['interest']}.")
    parts.append(f"Now: {SEGMENTS.get(person['segment'], (person['segment'],))[0]}.")
    if last_event:
        parts.append(f"Latest: {last_event[:300]}")
    if next_task:
        parts.append(f"Next: {next_task}.")
    if person.get("no_contact"):
        parts.append("No contact: asked not to be called.")
    return " ".join(parts)[:1200]


# ------------------------------------------------------------------ the worker


async def _facts(q, call_id) -> tuple[dict | None, CallFacts | None]:
    call = await q.one("SELECT id, direction, from_number, to_number, duration_s, outcome, summary, started_at"
                       " FROM calls WHERE workspace_id = %(ws)s AND id = %(id)s", id=call_id)
    if call is None:
        return None, None
    lead = await q.one("SELECT fields, callback_at FROM leads WHERE workspace_id = %(ws)s AND call_id = %(id)s",
                       id=call_id)
    turns = await q.all("SELECT text FROM transcript_turns WHERE workspace_id = %(ws)s AND call_id = %(id)s"
                        " AND speaker = 'caller' ORDER BY n", id=call_id)
    opted = await q.one("SELECT 1 AS yes FROM do_not_call WHERE workspace_id = %(ws)s AND call_id = %(id)s"
                        " AND source = 'caller'", id=call_id)
    calendar = await q.one("SELECT 1 AS yes FROM calendar_connections WHERE workspace_id = %(ws)s"
                           " AND status = 'connected'") if call["outcome"] == "booked" else None
    return call, CallFacts(direction=call["direction"], duration_s=int(call["duration_s"] or 0),
                           outcome=call["outcome"] or "", summary=call["summary"] or "",
                           fields=(lead or {}).get("fields") or {}, caller_text=" ".join(t["text"] for t in turns),
                           opted_out=opted is not None, callback_at=(lead or {}).get("callback_at"),
                           started_at=call["started_at"], booked_in_calendar=calendar is not None)


def _detail(fields: dict, key: str, limit: int) -> str:
    return _text(fields.get(key))[:limit]


async def refresh_summary(q, person_id) -> None:
    person = await q.one("SELECT * FROM pipeline_people WHERE workspace_id = %(ws)s AND id = %(id)s", id=person_id)
    if person is None:
        return
    last = await q.one("SELECT summary FROM pipeline_events WHERE workspace_id = %(ws)s AND person_id = %(id)s"
                       " ORDER BY at DESC LIMIT 1", id=person_id)
    nxt = await q.one("SELECT title FROM pipeline_tasks WHERE workspace_id = %(ws)s AND person_id = %(id)s"
                      " AND status = 'open' ORDER BY due_at NULLS LAST, created_at LIMIT 1", id=person_id)
    await q.execute("UPDATE pipeline_people SET summary = %(s)s WHERE workspace_id = %(ws)s AND id = %(id)s",
                    id=person_id, s=overall_summary(person, last["summary"] if last else "", nxt["title"] if nxt else ""))


async def _open_task(q, person_id, plan: TaskPlan) -> None:
    priority, reason = TASK_PRIORITY.get(plan.kind, ("", ""))
    await q.execute("INSERT INTO pipeline_tasks (workspace_id, person_id, kind, title, owner, due_at, detail, priority,"
                    " reason) VALUES (%(ws)s, %(p)s, %(k)s, %(t)s, %(o)s, %(d)s, %(x)s, %(pr)s, %(why)s)"
                    " ON CONFLICT (person_id, kind, detail) WHERE status = 'open' DO NOTHING",
                    p=person_id, k=plan.kind, t=plan.title[:200], o=plan.owner, d=plan.due_at, x=plan.detail[:120],
                    pr=plan.priority or priority, why=(plan.reason or reason)[:300])


async def control_lock(q) -> None:
    """Held to the end of the transaction, against the dialer's claim (migrations/0088): a Pause, Stop or rule switch
    that has committed is seen by every later claim. Taken before any row is locked."""
    await q.execute("SELECT pipeline_control_lock() WHERE %(ws)s::uuid IS NOT NULL")


async def _cancel(q, person_id, why: str, *, ai_only: bool = False, kinds: tuple[str, ...] = ()) -> None:
    sql = ("UPDATE pipeline_tasks SET status = 'cancelled', result = %(why)s, done_at = now()"
           " WHERE workspace_id = %(ws)s AND person_id = %(p)s AND status = 'open'")
    if ai_only:
        sql += " AND owner = 'ai'"
    if kinds:
        sql += " AND kind = ANY(%(kinds)s)"
    await q.execute(sql, p=person_id, why=why[:400], kinds=list(kinds))


async def sort_call(q, call_id, now: datetime) -> str:
    """Sorts one call (in its workspace's transaction): its person, list, timeline entry and to-dos."""
    call, facts = await _facts(q, call_id)
    if call is None:
        return f"call {str(call_id)[:8]}: gone"
    # The person is from_number on every call: the agent writes a call we placed with the person as
    # From and our number as To, as on a call they made (voice_agent/telephony.py). Reading To on
    # outbound calls (until 28 Dec 2026) filed a test call to the owner's phone under our own number.
    phone = call["from_number"]
    if not re.fullmatch(r"\+[1-9][0-9]{7,14}", phone or ""):
        await q.execute("INSERT INTO pipeline_events (workspace_id, kind, summary, call_id) VALUES (%(ws)s, 'skipped',"
                        " 'No number to file it under', %(c)s)", c=call_id)
        return f"call {str(call_id)[:8]}: no number, skipped"
    place = await q.one("SELECT timezone FROM workspaces WHERE id = %(ws)s")
    tz = ZoneInfo(place["timezone"] if place and place["timezone"] else "Asia/Kolkata")
    person = await q.one("SELECT * FROM pipeline_people WHERE workspace_id = %(ws)s AND phone = %(p)s FOR UPDATE",
                         p=phone)
    placed = await q.one("SELECT o.id, o.status, o.pipeline_step, o.pipeline_task_id FROM outbound_calls o"
                         " WHERE o.workspace_id = %(ws)s AND o.purpose = 'pipeline' AND o.result_call_id = %(c)s",
                         c=call_id) if facts.direction == "outbound" else None
    if placed is not None and person is not None:
        step = STEP_LABELS.get(placed["pipeline_step"], placed["pipeline_step"])
        if placed["status"] != "done":  # answered, but nobody spoke: a try used, nothing else changes
            again = "; the AI will try again" if placed["status"] == "queued" else ""
            await _event(q, person["id"], call_id, facts.started_at,
                         f"Outgoing call ({step}), {duration_text(facts.duration_s)}: nobody spoke{again}.")
            from dashboard import pipeline_outcomes  # its outcome (phase 2, 29 Dec 2026)
            await pipeline_outcomes.record_call(q, person_id=person["id"], call_id=call_id, facts=facts, d=None,
                                                placed=placed)
            return f"call {str(call_id)[:8]} ({mask(phone)}): {step}, nobody spoke"
        await q.execute("UPDATE pipeline_tasks SET status = 'done', result = %(r)s, done_at = now()"
                        " WHERE workspace_id = %(ws)s AND id = %(id)s AND status = 'open'", id=placed["pipeline_task_id"],
                        r=("Talked: " + (facts.summary.strip() or "no summary"))[:400])
        if placed["pipeline_step"] not in CONVERSATION_STEPS:
            return await _after_reminder(q, person, placed["pipeline_step"], facts, call_id, phone, now)
    had = bool(person) and (await q.one("SELECT count(*) AS n FROM pipeline_tasks WHERE workspace_id = %(ws)s"
                                        " AND person_id = %(p)s AND kind = 'short_callback' AND status = 'done'",
                                        p=person["id"]))["n"] > 0
    courses = tuple(r["course"] for r in await q.all(
        "SELECT course FROM pipeline_batches WHERE workspace_id = %(ws)s GROUP BY course ORDER BY min(starts_on), course"))
    saved = await q.one("SELECT pipeline_timings, pipeline_rules FROM workspaces WHERE id = %(ws)s")
    d = decide(facts, person, now, tz, had, courses, timings((saved or {}).get("pipeline_timings"))["call_again_hour"])
    stale = bool(person) and person["segment_by"] == "team" and person["segment_at"] > facts.started_at
    if stale:  # the team moved them after this call began: the newest decision stays (P2, 29 Dec 2026)
        d.segment = person["segment"]
        d.tasks = [t for t in d.tasks if t.owner == "team"]
        d.cancel, d.cancel_ai = (), d.no_contact
        d.note = "the team moved them after this call; their list stays"
    # WhatsApp after a call, by its outcome (Live calling, phase 3, 29 Dec 2026): off for this outcome, the AI's
    # WhatsApp to-dos aren't opened (dashboard/pipeline_wa_auto.py)
    from dashboard import pipeline_outcomes, pipeline_wa_auto
    outcome = pipeline_outcomes.talked_outcome(facts, d)[1]
    held = pipeline_wa_auto.hold(d, outcome, (saved or {}).get("pipeline_rules"))
    f = facts.fields
    if person is None:
        person = await q.one("INSERT INTO pipeline_people (workspace_id, phone, kind, segment) VALUES (%(ws)s, %(p)s,"
                             " %(k)s, %(s)s) RETURNING *", p=phone, k=d.kind, s=d.segment)
    keep = {k: _detail(f, k, n) for k, n in (("name", 120), ("college", 160), ("branch", 120),
                                             ("year_of_passing", 20), ("interest", 160))}
    whatsapp = whatsapp_of(f)
    await q.execute(
        "UPDATE pipeline_people SET kind = %(kind)s, segment = %(seg)s, no_contact = no_contact OR %(nc)s,"
        " contact_type = %(ctype)s,"
        " name = CASE WHEN %(name)s <> '' THEN %(name)s ELSE name END,"
        " college = CASE WHEN %(college)s <> '' THEN %(college)s ELSE college END,"
        " branch = CASE WHEN %(branch)s <> '' THEN %(branch)s ELSE branch END,"
        " year_of_passing = CASE WHEN %(year)s <> '' THEN %(year)s ELSE year_of_passing END,"
        " interest = CASE WHEN %(interest)s <> '' THEN %(interest)s ELSE interest END,"
        " whatsapp_ok = coalesce(%(wa)s, whatsapp_ok), fields = fields || %(fields)s::jsonb,"
        " last_call_at = greatest(coalesce(last_call_at, %(at)s), %(at)s), updated_at = now()"
        " WHERE workspace_id = %(ws)s AND id = %(id)s",
        id=person["id"], kind=d.kind, seg=d.segment, nc=d.no_contact, name=keep["name"], college=keep["college"],
        ctype=contact_type_of(f, d.kind, person.get("contact_type") or ""),
        branch=keep["branch"], year=keep["year_of_passing"], interest=keep["interest"], wa=whatsapp,
        fields=_fields_json(f), at=facts.started_at)
    if d.kind == "hod" and facts.outcome == "booked" and facts.callback_at:
        await q.execute("UPDATE pipeline_people SET meeting_at = %(m)s WHERE workspace_id = %(ws)s AND id = %(id)s",
                        m=facts.callback_at, id=person["id"])
    if d.cancel_ai:
        await _cancel(q, person["id"], d.note, ai_only=True)
    if d.cancel:
        await _cancel(q, person["id"], "They talked on a later call", kinds=d.cancel)
    for plan in d.tasks:
        if plan.kind in SENT_ONCE and await q.one(
                "SELECT 1 AS yes FROM pipeline_tasks WHERE workspace_id = %(ws)s AND person_id = %(p)s"
                " AND kind = %(k)s AND detail = %(x)s AND status = 'done'", p=person["id"], k=plan.kind,
                x=plan.detail[:120]):
            continue  # that WhatsApp (about that course) went already: not sent twice
        await _open_task(q, person["id"], plan)
        if plan.kind in SENT_ONCE and placed is not None:  # a run's call led to it: that run's Pause and Stop hold it
            await q.execute("UPDATE pipeline_tasks w SET from_run_id = c.run_id FROM pipeline_tasks c"
                            " WHERE c.workspace_id = %(ws)s AND c.id = %(t)s AND c.run_id IS NOT NULL"
                            " AND w.workspace_id = %(ws)s AND w.person_id = %(p)s AND w.kind = %(k)s"
                            " AND w.detail = %(x)s AND w.status = 'open' AND w.from_run_id IS NULL",
                            t=placed["pipeline_task_id"], p=person["id"], k=plan.kind, x=plan.detail[:120])
    way = "Incoming" if facts.direction == "inbound" else "Outgoing"
    if placed is not None:
        way += f" call ({STEP_LABELS.get(placed['pipeline_step'], placed['pipeline_step'])})"
    else:
        way += " call"
    label = SEGMENTS[d.segment][0]
    said = facts.summary.strip().rstrip(".") + "." if facts.summary.strip() else "No summary."
    line = f"{way}, {duration_text(facts.duration_s)}: {said} Sorted: {label}" \
           + (f" ({d.note})." if d.note and d.note.lower() != label.lower() else ".")
    named = [p.detail for p in d.tasks if p.kind in ("send_course", "send_timings")]
    if named:
        line += f" Asked about: {', '.join(named)}{' (timings)' if any(p.kind == 'send_timings' for p in d.tasks) else ''}."
    if held:
        line += f" No WhatsApp: switched off after {pipeline_outcomes.label(outcome)} calls."
    await _event(q, person["id"], call_id, facts.started_at, line)
    await pipeline_outcomes.record_call(q, person_id=person["id"], call_id=call_id, facts=facts, d=d, placed=placed)
    return f"call {str(call_id)[:8]} ({mask(phone)}): {SEGMENTS[d.segment][0]}, {len(d.tasks)} to-do(s)"


# The AI's Pipeline calls (part 4, dashboard/pipeline_calls.py) by step: the conversations are sorted like a call
# they made; the reminders and the feedback call only add to the timeline (and what they asked for).
STEP_LABELS = {"first_call": "First call", "short_callback": "Call again", "interest_followup": "Interest follow-up",
               "resume_chase": "Resume reminder", "batch_reminder": "Batch reminder", "feedback": "Feedback call",
               "meeting_reminder": "Meeting reminder", "agreed_callback": "Call back as asked"}
CONVERSATION_STEPS = ("first_call", "short_callback", "interest_followup", "agreed_callback")
SENT_ONCE = ("send_brochure", "ask_resume", "send_college_brochure", "send_course", "send_timings", "send_course_list")
CHANGE_ASKED = {"batch_reminder": "They may not join the batch: call them",
                "meeting_reminder": "The HOD wants another time or to cancel: call them"}


async def _event(q, person_id, call_id, at: datetime, line: str) -> None:
    await q.execute("INSERT INTO pipeline_events (workspace_id, person_id, kind, summary, call_id, at)"
                    " VALUES (%(ws)s, %(p)s, 'call', %(s)s, %(c)s, %(at)s)", p=person_id, s=line[:600], c=call_id, at=at)
    await refresh_summary(q, person_id)


async def _after_reminder(q, person: dict, step: str, facts: CallFacts, call_id, phone: str, now: datetime) -> str:
    """A reminder, resume reminder or feedback call they spoke on: on the timeline, and what they asked for."""
    pid, notes = person["id"], []
    if facts.opted_out or facts.outcome == "wrong_number":
        segment = "wrong_number" if facts.outcome == "wrong_number" else list_for(person["kind"], "not_interested")
        await q.execute("UPDATE pipeline_people SET segment = %(s)s, no_contact = no_contact OR %(nc)s,"
                        " updated_at = now() WHERE workspace_id = %(ws)s AND id = %(id)s", s=segment,
                        nc=facts.opted_out, id=pid)
        await _cancel(q, pid, "Asked not to be called again" if facts.opted_out else "Wrong number", ai_only=True)
        notes.append(f"Now: {SEGMENTS[segment][0]}")
    elif step == "resume_chase" and facts.outcome == "not_interested":
        await q.execute("UPDATE pipeline_people SET segment = 'not_interested', updated_at = now()"
                        " WHERE workspace_id = %(ws)s AND id = %(id)s", id=pid)
        await _cancel(q, pid, "Said no", ai_only=True)
        notes.append("Said no. Now: Not interested")
    elif step in CHANGE_ASKED and facts.outcome in ("call_back", "not_interested"):
        await _open_task(q, pid, TaskPlan(f"change_{step}", CHANGE_ASKED[step], "team", now))
        notes.append("A to-do for the team")
    if asked_price(facts.caller_text) and not facts.opted_out:
        await _open_task(q, pid, TaskPlan("price_callback", "Asked about the fee: call back with the fee details", "team",
                                          now))
    said = facts.summary.strip().rstrip(".") + "." if facts.summary.strip() else "No summary."
    await q.execute("UPDATE pipeline_people SET last_call_at = greatest(coalesce(last_call_at, %(at)s), %(at)s),"
                    " updated_at = now() WHERE workspace_id = %(ws)s AND id = %(id)s", at=facts.started_at, id=pid)
    await _event(q, pid, call_id, facts.started_at,
                 f"Outgoing call ({STEP_LABELS.get(step, step)}), {duration_text(facts.duration_s)}: {said}"
                 + (f" {'. '.join(notes)}." if notes else ""))
    return f"call {str(call_id)[:8]} ({mask(phone)}): {STEP_LABELS.get(step, step)} done"


def _fields_json(fields: dict) -> str:
    import json
    return json.dumps({k: _text(v)[:200] for k, v in (fields or {}).items() if _text(v)}, ensure_ascii=False)


async def sort_once(db: Database, now: datetime | None = None, limit: int = SORT_AT_ONCE) -> list[str]:
    """The calls not sorted yet, each in its own workspace transaction; a log line each."""
    now = now or datetime.now(INDIA)
    async with db.identity() as q:
        due = await q.all("SELECT * FROM pipeline_due_calls(%(n)s)", n=limit)
    lines = []
    for row in due:
        try:
            async with db.workspace(row["workspace_id"], None) as q:
                lines.append(await sort_call(q, row["call_id"], now))
        except psycopg.errors.UniqueViolation:
            continue  # sorted meanwhile
        except Exception as exc:  # noqa: BLE001 - the next call still gets sorted; this one is tried again
            log.warning("pipeline: call %s not sorted: %s: %s", str(row["call_id"])[:8], type(exc).__name__,
                        str(exc)[:200])
    return lines


# ------------------------------------------------------------------ the team's actions


class Refused(ValueError):
    """Why an action was refused, in words for the team."""


def can_edit(session: Session) -> bool:
    return session.can("owner", "manager")


def _uuid(raw) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(raw))
    except (TypeError, ValueError):
        return None


async def _on(q) -> dict:
    row = await q.one("SELECT pipeline, pilot_numbers, timezone FROM workspaces WHERE id = %(ws)s")
    if not (row and row["pipeline"]):
        raise Refused("The Pipeline is not on for this workspace.")
    return row


async def _person(q, person_id) -> dict:
    pid = _uuid(person_id)
    person = await q.one("SELECT * FROM pipeline_people WHERE workspace_id = %(ws)s AND id = %(id)s FOR UPDATE",
                         id=pid) if pid else None
    if person is None:
        raise Refused("That person is no longer on the list.")
    return person


async def _team_event(q, session: Session, person_id, text: str) -> None:
    await q.execute("INSERT INTO pipeline_events (workspace_id, person_id, kind, summary, actor)"
                    " VALUES (%(ws)s, %(p)s, 'team', %(s)s, %(a)s)", p=person_id, s=text[:600],
                    a=(session.name or "The team")[:120])


async def enrol(q, session: Session, person: dict, batch_raw) -> dict | None:
    """Enrolled (in a batch, if one is given): their list, the steps that no longer apply cancelled, the timeline.
    Mark enrolled and a confirmed admission (dashboard/pipeline_bookings.py). The batch, or None."""
    pid = person["id"]
    batch = await q.one("SELECT id, course, starts_on FROM pipeline_batches WHERE workspace_id = %(ws)s"
                        " AND id = %(b)s", b=_uuid(batch_raw)) if batch_raw else None
    if batch_raw and batch is None:
        raise Refused("That batch isn't one of yours.")
    await q.execute("UPDATE pipeline_people SET segment = 'enrolled', batch_id = %(b)s, updated_at = now()"
                    " WHERE workspace_id = %(ws)s AND id = %(id)s", id=pid, b=batch["id"] if batch else None)
    await _cancel(q, pid, "Enrolled", kinds=("send_brochure", "ask_resume", "short_callback", "follow_up_phone",
                                             "interest_followup", "resume_chase", "first_call"))
    await _team_event(q, session, pid, "Enrolled" + (f" in {batch['course']}, starting "
                                                    f"{batch['starts_on']:%-d %B %Y}" if batch else "") + ".")
    return batch


async def set_meeting(q, session: Session, person: dict, at: datetime) -> None:
    """An HOD's meeting at `at`: on Meeting booked, the team's fix / confirm to-dos done, the old reminders gone (the
    reminder rule makes new ones from meeting_at). Set meeting and a booked meeting (dashboard/pipeline_bookings.py)."""
    pid = person["id"]
    await q.execute("UPDATE pipeline_people SET meeting_at = %(m)s, segment = 'meeting_booked', updated_at = now()"
                    " WHERE workspace_id = %(ws)s AND id = %(id)s", id=pid, m=at)
    await q.execute("UPDATE pipeline_tasks SET status = 'done', result = 'Meeting set', done_at = now(),"
                    " done_by = %(u)s WHERE workspace_id = %(ws)s AND person_id = %(p)s AND status = 'open'"
                    " AND kind IN ('fix_meeting', 'confirm_meeting')", p=pid, u=session.user_id)
    await _cancel(q, pid, "The meeting moved", kinds=("meeting_reminder", "wa_meeting_reminder"))


async def add_person(db: Database, session: Session, fields: dict, ip: str | None) -> uuid.UUID:
    """A student or HOD the team adds by hand; the AI makes the first call (the automatic calls, next part)."""
    if not can_edit(session):
        raise Refused("Only the workspace's owner or a manager can add people.")
    phone = normalize_phone(fields.get("phone", ""))
    if phone is None:
        raise Refused("Give a 10-digit mobile number.")
    kind = "hod" if fields.get("kind") == "hod" else "student"
    name = _text(fields.get("name"))[:120]
    college = _text(fields.get("college"))[:160]
    async with db.workspace(session.workspace_id, session.user_id) as q:
        ws = await _on(q)
        if ws["pilot_numbers"] and phone not in ws["pilot_numbers"]:
            raise Refused("During the pilot only its test numbers can be added. Add this number to the test numbers "
                          "first.")
        if await q.one("SELECT 1 AS yes FROM pipeline_people WHERE workspace_id = %(ws)s AND phone = %(p)s", p=phone):
            raise Refused("That number is on the list already.")
        if await q.one("SELECT 1 AS yes FROM do_not_call WHERE workspace_id = %(ws)s AND number = %(p)s", p=phone):
            raise Refused("That number asked not to be called.")
        ctype = fields.get("contact_type") if fields.get("contact_type") in CONTACT_TYPES else ""
        ctype = contact_type_of({"contact_type": ctype}, kind)
        row = await q.one("INSERT INTO pipeline_people (workspace_id, phone, name, kind, college, source, segment,"
                          " contact_type) VALUES (%(ws)s, %(p)s, %(n)s, %(k)s, %(c)s, 'team', %(s)s, %(t)s) RETURNING id",
                          p=phone, n=name, k=kind, c=college, s=list_for(kind, "new"), t=ctype)
        await _team_event(q, session, row["id"], f"Added by {session.name or 'the team'}.")
        await _open_task(q, row["id"], TaskPlan("first_call", "First call: introduce the "
                                                + ("campus training" if kind == "hod" else "training and placement"),
                                                "ai", datetime.now(INDIA)))
        await refresh_summary(q, row["id"])
        await activity.add(q, session, "pipeline.added", target=name or mask(phone), ip=ip)
    return row["id"]


# The details from their calls shown on their page (the placement template's, migrations/0067), and the ones the
# AI only notes from what was said, for the team.
PERSON_FIELDS = {"skills": "Skills", "goal": "Career goal", "location": "Location", "city": "City",
                 "students_count": "Students", "requirements": "College requirements", "email": "Email",
                 "notes": "Notes", "meeting_time": "Meeting time", "callback_time": "Call back at"}
CALL_NOTES = {"interest_level": "Interest level", "objections": "Objections", "next_step": "Next step",
              "handoff_reason": "Why a person is needed"}
ROLE_NAMES = {"hod": "HOD", "placement_officer": "Placement officer", "principal": "Principal"}  # a college contact's

# The steps only the team takes, a button each on a person's page (part 4); Enrolled has its own, with the batch.
TEAM_STEPS = {"student": ("qualified", "lost"),
              "hod": ("meeting_completed", "proposal", "partnership_confirmed", "follow_up_later")}
# What a team move makes needless: a meeting held or past it, no reminders or meeting to-dos; enrolled, the chasing.
MOVE_DONE = {"meeting_completed": ("meeting_reminder", "wa_meeting_reminder", "fix_meeting", "confirm_meeting"),
             "proposal": ("meeting_reminder", "wa_meeting_reminder", "fix_meeting", "confirm_meeting"),
             "partnership_confirmed": ("meeting_reminder", "wa_meeting_reminder", "fix_meeting", "confirm_meeting",
                                       "first_call", "short_callback"),
             "enrolled": ("send_brochure", "ask_resume", "short_callback", "follow_up_phone", "interest_followup",
                          "resume_chase", "first_call"),
             "qualified": ("interest_followup", "short_callback", "first_call")}
ACTIONS = {"enrolled": "Marked enrolled", "no": "Marked no", "stop": "Stopped all contact", "reopen": "Opened again",
           "meeting": "Set the meeting", "move": "Moved to a list", "type": "Changed who they are"}


async def act(db: Database, session: Session, person_id: str, action: str, fields: dict, ip: str | None) -> None:
    """Mark enrolled (in a batch), mark no, stop all contact (and add them to the do-not-call list), open again,
    or add a note."""
    if not can_edit(session):
        raise Refused("Only the workspace's owner or a manager can change this.")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await _on(q)
        person = await _person(q, person_id)
        pid = person["id"]
        if action == "note":
            note = _text(fields.get("note"))[:500]
            if not note:
                raise Refused("Write the note first.")
            await _team_event(q, session, pid, f"Note: {note}")
        elif action == "enrolled":
            batch = await enrol(q, session, person, fields.get("batch"))
            from dashboard import pipeline_bookings  # the admission it is (Live calling, phase 4, 29 Dec 2026)
            await pipeline_bookings.mirror(q, session, person, "admission", "confirmed",
                                           batch_id=batch["id"] if batch else None)
        elif action == "no":
            segment = list_for(person["kind"], "not_interested")
            await q.execute("UPDATE pipeline_people SET segment = %(s)s, updated_at = now() WHERE workspace_id = %(ws)s"
                            " AND id = %(id)s", id=pid, s=segment)
            await _cancel(q, pid, "Marked no by the team", ai_only=True)
            await _team_event(q, session, pid, "Marked no.")
        elif action == "stop":
            await q.execute("UPDATE pipeline_people SET no_contact = true, updated_at = now() WHERE workspace_id = %(ws)s"
                            " AND id = %(id)s", id=pid)
            await q.execute("INSERT INTO do_not_call (workspace_id, number, source, added_by) VALUES (%(ws)s, %(n)s,"
                            " 'team', %(u)s) ON CONFLICT DO NOTHING", n=person["phone"], u=session.user_id)
            await _cancel(q, pid, "All contact stopped by the team", ai_only=True)
            await _team_event(q, session, pid, "Stopped all contact (on the do-not-call list).")
        elif action == "meeting":
            if person["kind"] != "hod":
                raise Refused("Meetings are for college HODs.")
            ws = await _on(q)
            tz = ZoneInfo(ws["timezone"] or "Asia/Kolkata")
            try:
                at = datetime.fromisoformat(_text(fields.get("meeting_at"))).replace(tzinfo=tz)
            except ValueError:
                raise Refused("Give the meeting's date and time.") from None
            if at <= datetime.now(tz):
                raise Refused("The meeting's time has passed.")
            await set_meeting(q, session, person, at)
            hour = at.hour % 12 or 12
            await _team_event(q, session, pid, f"Meeting set for {at:%A} {at.day} {at:%B}, {hour}:{at.minute:02d} "
                                               f"{'am' if at.hour < 12 else 'pm'}.")
            from dashboard import pipeline_bookings  # the booked meeting it is (Live calling, phase 4, 29 Dec 2026)
            await pipeline_bookings.mirror(q, session, person, "meeting", "booked", at=at)
        elif action == "move":
            segment = _text(fields.get("segment"))
            if segment not in (COLLEGE_LISTS if person["kind"] == "hod" else STUDENT_LISTS + ("wrong_number",)):
                raise Refused("Pick one of their lists.")
            if segment == person["segment"]:
                raise Refused(f"They are on {SEGMENTS[segment][0]} already.")
            await q.execute("UPDATE pipeline_people SET segment = %(s)s, updated_at = now() WHERE workspace_id = %(ws)s"
                            " AND id = %(id)s", id=pid, s=segment)
            if segment in CLOSED:
                await _cancel(q, pid, f"Moved to {SEGMENTS[segment][0]} by the team", ai_only=True)
            elif segment in MOVE_DONE:
                await _cancel(q, pid, f"Moved to {SEGMENTS[segment][0]} by the team", kinds=MOVE_DONE[segment])
            await _team_event(q, session, pid, f"Moved from {_label(person['segment'])} to {SEGMENTS[segment][0]}.")
        elif action == "type":
            ctype = _text(fields.get("contact_type"))
            if ctype not in CONTACT_TYPES or (person["kind"] == "hod") != (ctype in ("college", "partner_college")):
                raise Refused("Pick who they are.")
            await q.execute("UPDATE pipeline_people SET contact_type = %(t)s, updated_at = now()"
                            " WHERE workspace_id = %(ws)s AND id = %(id)s", id=pid, t=ctype)
            await _team_event(q, session, pid, f"Marked as: {CONTACT_TYPES[ctype]}.")
        elif action == "reopen":
            segment = "college_interested" if person["kind"] == "hod" else "interested"
            await q.execute("UPDATE pipeline_people SET segment = %(s)s, updated_at = now() WHERE workspace_id = %(ws)s"
                            " AND id = %(id)s", id=pid, s=segment)
            await _team_event(q, session, pid, f"Opened again: {SEGMENTS[segment][0]}.")
        else:
            raise Refused("Not something that can be done here.")
        await q.execute("UPDATE pipeline_people SET segment_by = 'team', segment_at = now() WHERE workspace_id = %(ws)s"
                        " AND id = %(id)s AND segment <> %(was)s", id=pid, was=person["segment"])
        await refresh_summary(q, pid)
        await activity.add(q, session, f"pipeline.{action}", target=person["name"] or mask(person["phone"]), ip=ip)


async def add_task(db: Database, session: Session, person_id: str, title: str, due: str, ip: str | None,
                   assignee: str = "") -> uuid.UUID:
    if not can_edit(session):
        raise Refused("Only the workspace's owner or a manager can add to-dos.")
    title = _text(title)[:200]
    if not title:
        raise Refused("Say what is to be done.")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        ws = await _on(q)
        person = await _person(q, person_id)
        tz = ZoneInfo(ws["timezone"] or "Asia/Kolkata")
        try:
            due_at = datetime.fromisoformat(due).replace(tzinfo=tz) if due else None
        except ValueError:
            raise Refused("Give the date and time it is due, or leave it empty.") from None
        who = await _member(q, assignee)
        await q.execute("INSERT INTO pipeline_tasks (workspace_id, person_id, kind, title, owner, due_at, assignee)"
                        " VALUES (%(ws)s, %(p)s, %(k)s, %(t)s, 'team', %(d)s, %(a)s)",
                        p=person["id"], k=f"team_{uuid.uuid4().hex[:8]}", t=title, d=due_at,
                        a=who["id"] if who else None)
        await refresh_summary(q, person["id"])
        await activity.add(q, session, "pipeline.task", target=title, after="added", ip=ip)
    return person["id"]


async def finish_task(db: Database, session: Session, task_id: str, note: str, ip: str | None, *,
                      cancel: bool = False) -> uuid.UUID:
    """A to-do done (or dropped), with what came of it, on the person's timeline; returns whose it was."""
    if not can_edit(session):
        raise Refused("Only the workspace's owner or a manager can tick off to-dos.")
    tid = _uuid(task_id)
    note = _text(note)[:400]
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await _on(q)
        task = await q.one("UPDATE pipeline_tasks SET status = %(s)s, result = %(r)s, done_at = now(), done_by = %(u)s"
                           " WHERE workspace_id = %(ws)s AND id = %(id)s AND status = 'open' RETURNING person_id, title",
                           id=tid, s="cancelled" if cancel else "done", r=note, u=session.user_id) if tid else None
        if task is None:
            raise Refused("That to-do is done already, or gone.")
        await _team_event(q, session, task["person_id"],
                          f"{'Dropped' if cancel else 'Done'}: {task['title']}" + (f" ({note})" if note else "") + ".")
        await refresh_summary(q, task["person_id"])
        await activity.add(q, session, "pipeline.task", target=task["title"], after="dropped" if cancel else "done", ip=ip)
    return task["person_id"]


async def set_pilot_numbers(db: Database, session: Session, text: str, ip: str | None) -> tuple[int, list[str]]:
    """The pilot's test numbers (replacing the list); (how many, what wasn't a number)."""
    if not session.can("owner", "manager"):
        raise Refused("Only the workspace's owner or a manager can change the test numbers.")
    numbers, bad = ai_skip.parse(text)
    if len(numbers) > 50:
        raise Refused("At most 50 test numbers.")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await _on(q)
        await q.execute("UPDATE workspaces SET pilot_numbers = %(n)s WHERE id = %(ws)s", n=numbers)
        await activity.add(q, session, "pipeline.pilot_numbers", target="Test numbers", after=str(len(numbers)), ip=ip)
    return len(numbers), bad


# ------------------------------------------------------------------ the pages


async def enabled(db: Database, session: Session) -> bool:
    async with db.workspace(session.workspace_id, session.user_id) as q:
        row = await q.one("SELECT pipeline FROM workspaces WHERE id = %(ws)s")
    return bool(row and row["pipeline"])


def _label(segment: str) -> str:
    return SEGMENTS.get(segment, (segment,))[0]


def type_label(person: dict) -> str:
    """"Parent", "Job seeker", a college contact's role ("Placement officer"), else Student or HOD."""
    ctype = person.get("contact_type") or ""
    if person.get("kind") == "hod":
        role = ROLE_NAMES.get(person.get("role") or "", "HOD")
        return f"{role}, partner college" if ctype == "partner_college" else role
    return CONTACT_TYPES.get(ctype, "Student")


FUNNEL_RANGES = {"7": ("Last 7 days", 7), "30": ("Last 30 days", 30), "all": ("All time", None)}
FURTHER_ON = ("interested", "resume_received", "enrolled", "college_interested", "meeting_booked")


async def home(db: Database, session: Session, now: datetime, funnel_range: str = "7") -> dict:
    funnel_range = funnel_range if funnel_range in FUNNEL_RANGES else "7"
    async with db.workspace(session.workspace_id, session.user_id) as q:
        ws = await _on(q)
        tz = ZoneInfo(ws["timezone"] or "Asia/Kolkata")
        counts = {r["segment"]: r["n"] for r in await q.all(
            "SELECT segment, count(*) AS n FROM pipeline_people WHERE workspace_id = %(ws)s GROUP BY segment")}
        end_of_day = datetime.combine(now.astimezone(tz).date() + timedelta(days=1), time(0), tzinfo=tz)
        team = await q.all(
            f"SELECT t.id, t.title, t.due_at, t.reason, ({PRIORITY_SQL}) AS priority, p.id AS person_id, p.name, p.phone,"
            " p.segment FROM pipeline_tasks t"
            " JOIN pipeline_people p ON p.id = t.person_id WHERE t.workspace_id = %(ws)s AND t.status = 'open'"
            " AND t.owner = 'team' AND (t.due_at IS NULL OR t.due_at < %(end)s)"
            f" ORDER BY {PRIORITY_ORDER}, t.due_at NULLS LAST LIMIT 30", end=end_of_day, now=now)
        ai = await q.all(
            "SELECT t.id, t.title, t.due_at, p.id AS person_id, p.name, p.phone FROM pipeline_tasks t"
            " JOIN pipeline_people p ON p.id = t.person_id WHERE t.workspace_id = %(ws)s AND t.status = 'open'"
            " AND t.owner = 'ai' ORDER BY t.due_at NULLS LAST LIMIT 30")
        recent = await q.all(
            "SELECT e.at, e.kind, e.summary, e.actor, p.id AS person_id, p.name, p.phone FROM pipeline_events e"
            " JOIN pipeline_people p ON p.id = e.person_id WHERE e.workspace_id = %(ws)s ORDER BY e.at DESC LIMIT 15")
        today = await q.one(
            "SELECT count(*) FILTER (WHERE kind = 'call') AS calls, count(DISTINCT person_id) AS people"
            " FROM pipeline_events WHERE workspace_id = %(ws)s AND at >= %(start)s",
            start=end_of_day - timedelta(days=1))
        day_start = end_of_day - timedelta(days=1)
        kpi = await q.one(
            "SELECT (SELECT count(*) FROM pipeline_people WHERE workspace_id = %(ws)s AND created_at >= %(week)s) AS new7,"
            " (SELECT count(*) FROM pipeline_events WHERE workspace_id = %(ws)s AND kind = 'call'"
            "  AND at >= %(y)s AND at < %(d)s) AS calls_yesterday",
            week=now - timedelta(days=7), y=day_start - timedelta(days=1), d=day_start)
        days = FUNNEL_RANGES[funnel_range][1]
        funnel = await q.one(
            "SELECT count(*) AS talked, count(*) FILTER (WHERE p.segment = ANY(%(further)s)) AS interested,"
            " count(*) FILTER (WHERE p.segment = 'enrolled') AS enrolled FROM pipeline_people p"
            " WHERE p.workspace_id = %(ws)s AND EXISTS (SELECT 1 FROM pipeline_events e WHERE e.workspace_id = %(ws)s"
            " AND e.person_id = p.id AND e.kind = 'call' AND (%(since)s::timestamptz IS NULL OR e.at >= %(since)s))",
            further=list(FURTHER_ON), since=(now - timedelta(days=days)) if days else None)
        upcoming = await q.all(
            "SELECT t.id, t.title, t.kind, t.due_at, p.id AS person_id, p.name, p.phone, o.status AS queue"
            " FROM pipeline_tasks t JOIN pipeline_people p ON p.workspace_id = t.workspace_id AND p.id = t.person_id"
            " LEFT JOIN outbound_calls o ON o.workspace_id = t.workspace_id AND o.pipeline_task_id = t.id"
            " WHERE t.workspace_id = %(ws)s AND t.owner = 'ai' AND t.status = 'open'"
            " ORDER BY t.due_at NULLS LAST LIMIT 6")
    for u in upcoming:
        u["is_call"] = u["kind"] in STEP_LABELS
        u["step"] = STEP_LABELS.get(u["kind"], u["title"])
    pct = lambda part, whole: round(100 * part / whole) if whole else 0  # noqa: E731
    funnel_view = {"range": funnel_range, "ranges": [(k, v[0]) for k, v in FUNNEL_RANGES.items()],
                   "talked": funnel["talked"], "interested": funnel["interested"], "enrolled": funnel["enrolled"],
                   "interested_pct": pct(funnel["interested"], funnel["talked"]),
                   "enrolled_pct": pct(funnel["enrolled"], funnel["interested"])}
    return {"counts": counts, "team_tasks": team, "ai_tasks": ai, "recent": recent, "today": today,
            "kpi": kpi, "funnel": funnel_view, "upcoming": upcoming,
            "pilot_numbers": ws["pilot_numbers"], "tz": tz, "now": now,
            "students": [(k, _label(k), counts.get(k, 0)) for k in STUDENT_LISTS],
            "hods": [(k, _label(k), counts.get(k, 0)) for k in HOD_LISTS],
            "total": sum(counts.values()), "can_edit": can_edit(session)}


# The lists' names before 29 Dec 2026 (migrations/0065), so an old link or bookmark still opens its list.
OLD_LISTS = {"no": "not_interested", "call_again": "contact_attempted", "waiting_reply": "decision_pending",
             "no_response": "lost", "hod_yes": "college_interested", "hod_meeting": "meeting_booked",
             "hod_no": "college_not_interested"}
PEOPLE_SINCE = {"today": ("Today", 0), "7": ("Last 7 days", 7), "30": ("Last 30 days", 30)}
PEOPLE_MORE = {"resume": "Sent a resume", "whatsapp": "WhatsApp allowed", "stopped": "Contact stopped"}


async def people(db: Database, session: Session, list_key: str, search: str, page: int, kind: str = "",
                 since: str = "", more: tuple[str, ...] = (), now: datetime | None = None, flag: str = "",
                 who: str = "", level: str = "") -> dict:
    """People, filtered by list (stage), kind, last activity, a flag (Call again, Fee enquiry ...), who they are
    (contact type), how interested they sounded on the calls (hot, warm, cold: the noted interest_level) and the
    "More filters" (resume, WhatsApp allowed, contact stopped), searched by name, number (spaces and +91 ignored) or
    college."""
    if list_key in ("students", "hods"):  # the old list links: a kind
        kind, list_key = list_key[:-1], ""
    list_key = OLD_LISTS.get(list_key, list_key)
    list_key = list_key if list_key in SEGMENTS else ""
    kind = kind if kind in ("student", "hod") else ""
    since = since if since in PEOPLE_SINCE else ""
    more = tuple(m for m in PEOPLE_MORE if m in more)
    flag = flag if flag in FLAGS else ""
    who = who if who in CONTACT_TYPES else ""
    level = level if level in LEVELS else ""
    search = _text(search)[:60]
    now = now or datetime.now(INDIA)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        ws = await _on(q)
        tz = ZoneInfo(ws["timezone"] or "Asia/Kolkata")
        where = " WHERE p.workspace_id = %(ws)s"
        if kind:
            where += " AND p.kind = %(kind)s"
        if list_key:
            where += " AND p.segment = %(seg)s"
        if since:
            where += " AND p.updated_at >= %(from)s"
        if flag == "waiting_reply":
            where += " AND p.segment = 'decision_pending' AND p.brochure_sent_at IS NOT NULL"
        elif flag:
            where += (" AND EXISTS (SELECT 1 FROM pipeline_tasks x WHERE x.workspace_id = %(ws)s AND x.person_id = p.id"
                      " AND x.status = 'open' AND x.kind = ANY(%(flag_of)s))")
        if who:
            where += " AND p.contact_type = %(who)s"
        if level:
            where += " AND p.fields->>'interest_level' ~* %(level_re)s"
        if "resume" in more:
            where += (" AND EXISTS (SELECT 1 FROM pipeline_files f WHERE f.workspace_id = %(ws)s AND f.person_id = p.id"
                      " AND f.kind = 'resume')")
        if "whatsapp" in more:
            where += " AND p.whatsapp_ok"
        if "stopped" in more:
            where += " AND p.no_contact"
        digits = "".join(ch for ch in search if ch.isdigit())
        if search:
            where += (" AND (p.name ILIKE %(like)s OR p.college ILIKE %(like)s OR p.phone LIKE %(like)s"
                      + (" OR p.phone LIKE %(digits)s" if len(digits) >= 4 else "") + ")")
        like = "%" + search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        days = PEOPLE_SINCE[since][1] if since else 0
        start = datetime.combine((now.astimezone(tz) - timedelta(days=days)).date(), time(0), tz)
        args = {"kind": kind, "seg": list_key, "from": start, "like": like, "digits": f"%{digits[-10:]}%",
                "flag_kinds": list(FLAG_OF_TASK), "flag_of": [k for k, f in FLAG_OF_TASK.items() if f == flag],
                "who": who, "level_re": rf"^\W*{level}\M"}
        total = (await q.one("SELECT count(*) AS n FROM pipeline_people p" + where, **args))["n"]
        rows = await q.all(
            "SELECT p.id, p.name, p.phone, p.kind, p.role, p.college, p.segment, p.no_contact, p.whatsapp_ok, p.summary,"
            " p.ready_to_call, p.contact_type, p.brochure_sent_at, " + FLAGS_SQL + " AS open_flags,"
            " p.updated_at, t.title AS next_task, t.owner AS next_owner, t.due_at AS next_due, t.assignee_name,"
            " t.assignee_phone,"
            " e.at AS last_at, e.kind AS last_kind,"
            " EXISTS (SELECT 1 FROM pipeline_files f WHERE f.workspace_id = %(ws)s AND f.person_id = p.id"
            " AND f.kind = 'resume') AS has_resume,"
            " (SELECT c.id FROM whatsapp_chats c WHERE c.workspace_id = %(ws)s AND c.phone = p.phone"
            " ORDER BY c.last_at DESC LIMIT 1) AS chat_id"
            " FROM pipeline_people p"
            " LEFT JOIN LATERAL (SELECT x.title, x.owner, x.due_at, u.name AS assignee_name, u.phone AS assignee_phone"
            " FROM pipeline_tasks x LEFT JOIN users u ON u.id = x.assignee WHERE x.workspace_id = %(ws)s"
            " AND x.person_id = p.id AND x.status = 'open' ORDER BY x.due_at NULLS LAST LIMIT 1) t ON true"
            " LEFT JOIN LATERAL (SELECT at, kind FROM pipeline_events WHERE workspace_id = %(ws)s"
            " AND person_id = p.id ORDER BY at DESC LIMIT 1) e ON true" + where
            + " ORDER BY coalesce(e.at, p.updated_at) DESC, p.id LIMIT %(n)s OFFSET %(off)s", **args, n=PAGE_SIZE,
            off=max(0, page - 1) * PAGE_SIZE)
        counts = {r["segment"]: r["n"] for r in await q.all(
            "SELECT segment, count(*) AS n FROM pipeline_people WHERE workspace_id = %(ws)s GROUP BY segment")}
        kinds = {r["kind"]: r["n"] for r in await q.all(
            "SELECT kind, count(*) AS n FROM pipeline_people WHERE workspace_id = %(ws)s GROUP BY kind")}
    for r in rows:
        r["segment_label"] = _label(r["segment"])
        r["type_label"] = type_label(r)
        r["flags"] = flags(r["open_flags"], r["segment"], r["brochure_sent_at"] is not None)
        r["last_text"] = ago(r["last_at"] or r["updated_at"], now)
        r["assignee_name"] = r["assignee_name"] or (mask(r["assignee_phone"]) if r["assignee_phone"] else "")
    student_stages = [(k, _label(k), counts.get(k, 0)) for k in STUDENT_LISTS] \
        + ([("wrong_number", _label("wrong_number"), counts["wrong_number"])] if counts.get("wrong_number") else [])
    college_stages = [(k, _label(k), counts.get(k, 0)) for k in COLLEGE_LISTS]
    stages = student_stages + college_stages
    filtered = bool(list_key or kind or since or more or search or flag or who or level)
    return {"rows": rows, "total": total, "list": list_key, "kind": kind, "since": since, "more": more,
            "search": search, "page": max(1, page), "pages": max(1, -(-total // PAGE_SIZE)), "counts": counts,
            "stages": stages, "stage_groups": [("Students", student_stages), ("Colleges", college_stages)],
            "since_options": PEOPLE_SINCE, "contact_types": CONTACT_TYPES, "more_options": PEOPLE_MORE, "filtered": filtered,
            "flag": flag, "who": who, "level": level, "flag_options": FLAGS,
            "level_options": {"hot": "Hot", "warm": "Warm", "cold": "Cold"},
            "kpi": {"total": sum(counts.values()), "students": kinds.get("student", 0), "hods": kinds.get("hod", 0)},
            "query": {k: v for k, v in (("list", list_key), ("kind", kind), ("since", since), ("q", search),
                                        ("flag", flag), ("who", who), ("level", level))
                      if v} | ({"more": list(more)} if more else {}),
            "can_edit": can_edit(session)}


def ago(at: datetime | None, now: datetime) -> str:
    """"Just now", "25 min ago", "3 h ago", "Yesterday", "4 days ago", then the date."""
    if at is None:
        return ""
    seconds = max(0, (now - at).total_seconds())
    if seconds < 60:
        return "Just now"
    if seconds < 3600:
        return f"{int(seconds // 60)} min ago"
    if seconds < 86400:
        return f"{int(seconds // 3600)} h ago"
    days = int(seconds // 86400)
    if days == 1:
        return "Yesterday"
    if days < 7:
        return f"{days} days ago"
    local = at.astimezone(now.tzinfo or INDIA)
    return f"{local.day} {local:%b}" + (f" {local.year}" if local.year != now.year else "")


TIMELINE_SHOW = {"calls": ("Calls", ("call", "rule")), "whatsapp": ("WhatsApp", ("whatsapp", "resume")),
                 "team": ("Team", ("team",))}


async def person(db: Database, session: Session, person_id: str, show: str = "") -> dict | None:
    async with db.workspace(session.workspace_id, session.user_id) as q:
        ws = await _on(q)
        pid = _uuid(person_id)
        found = await q.one("SELECT p.*, b.course AS batch_course, b.starts_on AS batch_starts FROM pipeline_people p"
                            " LEFT JOIN pipeline_batches b ON b.id = p.batch_id"
                            " WHERE p.workspace_id = %(ws)s AND p.id = %(id)s", id=pid) if pid else None
        if found is None:
            return None
        events = await q.all("SELECT at, kind, summary, actor, call_id FROM pipeline_events WHERE workspace_id = %(ws)s"
                             " AND person_id = %(id)s ORDER BY at DESC LIMIT 100", id=pid)
        tasks = await q.all("SELECT t.id, t.kind, t.title, t.owner, t.due_at, t.status, t.result, t.done_at, t.assignee,"
                            f" t.reason, ({PRIORITY_SQL}) AS priority,"
                            " u.name AS assignee_name, u.phone AS assignee_phone FROM pipeline_tasks t"
                            " LEFT JOIN users u ON u.id = t.assignee WHERE t.workspace_id = %(ws)s AND t.person_id = %(id)s"
                            " ORDER BY t.status = 'open' DESC, t.due_at NULLS LAST, t.created_at DESC LIMIT 50", id=pid,
                            now=datetime.now(INDIA))
        team = await members(q)
        for t in tasks:
            t["assignee_name"] = t["assignee_name"] or (mask(t["assignee_phone"]) if t["assignee_phone"] else "")
        batches = await q.all("SELECT id, course, starts_on FROM pipeline_batches WHERE workspace_id = %(ws)s"
                              " AND starts_on >= current_date - 30 ORDER BY starts_on, course")
        open_kinds = [t["kind"] for t in tasks if t["status"] == "open"]
        files = await q.all("SELECT id, filename, kind, size_bytes, created_at FROM pipeline_files"
                            " WHERE workspace_id = %(ws)s AND person_id = %(id)s ORDER BY created_at DESC", id=pid)
        chat = await q.one("SELECT id FROM whatsapp_chats WHERE workspace_id = %(ws)s AND phone = %(p)s"
                           " ORDER BY last_at DESC LIMIT 1", p=found["phone"])
        messages = list(reversed(await q.all(
            "SELECT direction, author, kind, body, status, at FROM whatsapp_messages WHERE workspace_id = %(ws)s"
            " AND chat_id = %(c)s ORDER BY at DESC, created_at DESC LIMIT 5", c=chat["id"]))) if chat else []
        call_ids = [e["call_id"] for e in events if e["call_id"]]
        calls = {r["id"]: r for r in await q.all(
            "SELECT id, duration_s, recording_path <> '' AS recorded, direction FROM calls"
            " WHERE workspace_id = %(ws)s AND id = ANY(%(ids)s)", ids=call_ids)} if call_ids else {}
    show = show if show in TIMELINE_SHOW else ""
    counts = {k: sum(1 for e in events if e["kind"] in kinds) for k, (_, kinds) in TIMELINE_SHOW.items()}
    for e in events:
        call = calls.get(e["call_id"]) if e["call_id"] else None
        e["recorded"] = bool(call and call["recorded"])
        e["length"] = duration_text(call["duration_s"]) if call and call["duration_s"] is not None else ""
    shown = [e for e in events if not show or e["kind"] in TIMELINE_SHOW[show][1]]
    found["segment_label"] = _label(found["segment"])
    found["type_label"] = type_label(found)
    found["flags"] = flags(open_kinds, found["segment"], found["brochure_sent_at"] is not None)
    if found["meeting_at"]:
        at = found["meeting_at"].astimezone(ZoneInfo(ws["timezone"] or "Asia/Kolkata"))
        found["meeting_text"] = f"{at:%a} {at.day} {at:%b} {at.year}, {at.hour % 12 or 12}:{at.minute:02d} " \
                                f"{'am' if at.hour < 12 else 'pm'}"
    steps = [(k, v) for k, v in STEP_LABELS.items()
             if (k != "batch_reminder" or found["batch_id"]) and (k != "meeting_reminder" or found["meeting_at"])
             and (k not in ("batch_reminder", "feedback", "resume_chase") or found["kind"] == "student")
             and (k != "meeting_reminder" or found["kind"] == "hod")]
    open_tasks = [t for t in tasks if t["status"] == "open"]
    return {"person": found, "events": shown, "all_events": len(events), "tasks": tasks, "open_count": len(open_tasks),
            "batches": batches, "can_edit": can_edit(session), "files": files,
            "team_steps": [(k, _label(k)) for k in TEAM_STEPS[found["kind"]] if k != found["segment"]],
            "move_to": [(k, _label(k)) for k in (COLLEGE_LISTS if found["kind"] == "hod"
                                                 else STUDENT_LISTS + ("wrong_number",)) if k != found["segment"]],
            "contact_types": [(k, v) for k, v in CONTACT_TYPES.items()
                              if (found["kind"] == "hod") == (k in ("college", "partner_college"))], "chat": chat, "messages": messages,
            "call_steps": steps, "show": show, "team": team, "timeline_tabs": [(k, v[0], counts[k]) for k, v in TIMELINE_SHOW.items()],
            "last_at": events[0]["at"] if events else found["updated_at"],
            "recordings": sum(1 for e in events if e["recorded"]),
            "details": ([("Role", ROLE_NAMES[found["role"]])] if found.get("role") in ROLE_NAMES else [])
            + [(label, found[key]) for key, label in (("college", "College"), ("branch", "Branch or department"),
                                                                ("year_of_passing", "Year (current or passing)"),
                                                                ("interest", "What they want")) if found[key]]
            + [(PERSON_FIELDS[k], (found["fields"] or {})[k]) for k in PERSON_FIELDS if (found["fields"] or {}).get(k)],
            "call_notes": [(CALL_NOTES[k], (found["fields"] or {})[k]) for k in CALL_NOTES
                           if (found["fields"] or {}).get(k)]}


# A to-do's type, worked out from its kind (no column of its own): the SQL and the labels.
TASK_TYPES = {"callback": "Call back", "resume": "Resume", "meeting": "Meeting", "batch": "Batch",
              "brochure": "Brochure", "ai_call": "AI call", "own": "Own to-do", "other": "Other"}
TASK_TYPE_SQL = (
    "CASE WHEN t.kind ~ '^team_[0-9a-f]{8}$' THEN 'own'"
    " WHEN t.kind IN ('price_callback', 'call_back', 'follow_up_phone') OR t.kind LIKE 'change\\_%%'"
    " OR t.kind LIKE 'team\\_%%' THEN 'callback'"
    " WHEN t.kind IN ('review_resume', 'review_file', 'ask_resume', 'resume_chase') THEN 'resume'"
    " WHEN t.kind IN ('fix_meeting', 'confirm_meeting', 'meeting_reminder', 'wa_meeting_reminder') THEN 'meeting'"
    " WHEN t.kind IN ('batch_reminder', 'wa_batch_reminder', 'feedback') THEN 'batch'"
    " WHEN t.kind IN ('send_brochure', 'send_college_brochure', 'send_course', 'send_timings', 'send_course_list')"
    " THEN 'brochure'"
    " WHEN t.kind IN ('first_call', 'short_callback', 'interest_followup') THEN 'ai_call'"
    " ELSE 'other' END")
# Priority (migrations/0068): late is always high; then the one set from what was said (TaskPlan.priority); with
# none set, from when it is due: within a day medium, later or undated low.
PRIORITIES = {"high": "High", "medium": "Medium", "low": "Low"}
PRIORITY_SQL = ("CASE WHEN t.status <> 'open' THEN '' WHEN t.due_at < %(now)s THEN 'high'"
                " WHEN t.priority <> '' THEN t.priority"
                " WHEN t.due_at < %(now)s + interval '24 hours' THEN 'medium' ELSE 'low' END")
PRIORITY_ORDER = f"array_position(ARRAY['high', 'medium', 'low'], ({PRIORITY_SQL}))"
TODO_DUE = {"overdue": "Overdue", "today": "Today", "tomorrow": "Tomorrow", "week": "Next 7 days", "none": "No date"}
TODO_TABS = {"open": "The team's to-dos", "ai": "Planned for the AI", "done": "Done"}


async def members(q) -> list[dict]:
    """The workspace's people, for assigning to-dos: name (or masked number) and role."""
    rows = await q.all("SELECT u.id, u.name, u.phone, m.role FROM memberships m JOIN users u ON u.id = m.user_id"
                       " WHERE m.workspace_id = %(ws)s ORDER BY m.role = 'owner' DESC, lower(u.name), u.phone")
    for r in rows:
        r["label"] = r["name"] or mask(r["phone"])
    return rows


async def todo(db: Database, session: Session, show: str, *, assignee: str = "", kind: str = "", priority: str = "",
               due: str = "", page: int = 1, now: datetime | None = None) -> dict:
    """The To-do page: the team's open to-dos, the AI's planned ones, or the done ones; filtered by assignee (the
    team's only), type, priority and when due; 25 a page."""
    show = show if show in TODO_TABS else "open"
    kind = kind if kind in TASK_TYPES else ""
    priority = priority if priority in PRIORITIES and show != "done" else ""
    due = due if due in TODO_DUE and show != "done" else ""
    now = now or datetime.now(INDIA)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        ws = await _on(q)
        tz = ZoneInfo(ws["timezone"] or "Asia/Kolkata")
        team = await members(q)
        if assignee not in ("me", "none") and not any(str(m["id"]) == assignee for m in team):
            assignee = ""
        if show == "ai":
            assignee = ""
        day = datetime.combine(now.astimezone(tz).date(), time(0), tz)
        where = " WHERE t.workspace_id = %(ws)s AND " + {
            "open": "t.status = 'open' AND t.owner = 'team'", "ai": "t.status = 'open' AND t.owner = 'ai'",
            "done": "t.status <> 'open'"}[show]
        if assignee == "me":
            where += " AND t.assignee = %(me)s"
        elif assignee == "none":
            where += " AND t.assignee IS NULL"
        elif assignee:
            where += " AND t.assignee = %(who)s"
        if kind:
            where += f" AND ({TASK_TYPE_SQL}) = %(kind)s"
        if priority:
            where += f" AND ({PRIORITY_SQL}) = %(prio)s"
        where += {"overdue": " AND t.due_at < %(now)s",
                  "today": " AND t.due_at >= %(day)s AND t.due_at < %(day)s + interval '1 day'",
                  "tomorrow": " AND t.due_at >= %(day)s + interval '1 day' AND t.due_at < %(day)s + interval '2 days'",
                  "week": " AND t.due_at >= %(now)s AND t.due_at < %(now)s + interval '7 days'",
                  "none": " AND t.due_at IS NULL", "": ""}[due]
        args = {"me": session.user_id, "who": _uuid(assignee), "kind": kind, "prio": priority, "now": now, "day": day}
        total = (await q.one("SELECT count(*) AS n FROM pipeline_tasks t" + where, **args))["n"]
        pages = max(1, -(-total // PAGE_SIZE))
        page = min(max(1, page), pages)
        rows = await q.all(
            f"SELECT t.id, t.kind, t.title, t.owner, t.due_at, t.status, t.result, t.done_at, t.created_at,"
            f" t.person_id, t.assignee, t.reason, ({TASK_TYPE_SQL}) AS type, ({PRIORITY_SQL}) AS priority,"
            " p.name, p.phone, p.kind AS person_kind, p.segment, a.name AS assignee_name, a.phone AS assignee_phone,"
            " d.name AS done_by_name, d.phone AS done_by_phone, o.status AS queue"
            " FROM pipeline_tasks t JOIN pipeline_people p ON p.workspace_id = t.workspace_id AND p.id = t.person_id"
            " LEFT JOIN users a ON a.id = t.assignee LEFT JOIN users d ON d.id = t.done_by"
            " LEFT JOIN LATERAL (SELECT status FROM outbound_calls WHERE workspace_id = %(ws)s"
            " AND pipeline_task_id = t.id ORDER BY created_at DESC LIMIT 1) o ON true" + where
            + " ORDER BY " + ("t.done_at DESC NULLS LAST" if show == "done"
                              else f"{PRIORITY_ORDER}, t.due_at NULLS LAST, t.created_at")
            + ", t.id LIMIT %(n)s OFFSET %(off)s", **args, n=PAGE_SIZE, off=(page - 1) * PAGE_SIZE)
        kpi = await q.one(
            "SELECT count(*) FILTER (WHERE status = 'open' AND owner = 'team') AS team,"
            " count(*) FILTER (WHERE status = 'open' AND owner = 'team' AND due_at < %(now)s) AS team_late,"
            " count(*) FILTER (WHERE status = 'open' AND owner = 'team' AND assignee = %(me)s) AS mine,"
            " count(*) FILTER (WHERE status = 'open' AND owner = 'ai') AS ai,"
            " count(*) FILTER (WHERE status = 'open' AND owner = 'ai' AND due_at < %(now)s + interval '24 hours') AS ai_soon,"
            " count(*) FILTER (WHERE status = 'open' AND due_at >= %(day)s AND due_at < %(day)s + interval '1 day') AS today,"
            " count(*) FILTER (WHERE status = 'open' AND owner = 'team' AND due_at >= %(day)s"
            " AND due_at < %(day)s + interval '1 day') AS today_team,"
            " count(*) FILTER (WHERE status = 'done' AND done_at >= %(now)s - interval '7 days') AS done7,"
            " count(*) FILTER (WHERE status = 'done' AND done_at >= %(day)s) AS done_today"
            " FROM pipeline_tasks WHERE workspace_id = %(ws)s", me=session.user_id, now=now, day=day)
        people_list = await q.all("SELECT id, name, phone, kind FROM pipeline_people WHERE workspace_id = %(ws)s"
                                  " AND NOT no_contact ORDER BY lower(name) NULLS LAST, phone LIMIT 500") \
            if can_edit(session) else []
    for r in rows:
        r["type_label"] = TASK_TYPES.get(r["type"], "Other")
        r["assignee_label"] = r["assignee_name"] or (mask(r["assignee_phone"]) if r["assignee_phone"] else "")
        r["done_by_label"] = r["done_by_name"] or (mask(r["done_by_phone"]) if r["done_by_phone"] else "")
        r["late"] = r["status"] == "open" and r["due_at"] is not None and r["due_at"] < now
        r["soon"] = r["status"] == "open" and not r["late"] and r["due_at"] is not None \
            and r["due_at"] < now + timedelta(hours=24)
        r["is_call"] = r["kind"] in STEP_LABELS
    for p in people_list:
        p["label"] = (p["name"] or mask(p["phone"])) + (" (HOD)" if p["kind"] == "hod" else "")
    query = {k: v for k, v in (("show", "" if show == "open" else show), ("assignee", assignee), ("kind", kind),
                               ("priority", priority), ("due", due)) if v}
    return {"rows": rows, "show": show, "tabs": TODO_TABS, "kpi": kpi, "counts": {"open": kpi["team"], "ai": kpi["ai"]},
            "assignee": assignee, "kind": kind, "priority": priority, "due": due, "team": team,
            "types": TASK_TYPES, "priorities": PRIORITIES, "due_options": TODO_DUE, "page": page, "pages": pages,
            "total": total, "query": query, "filtered": bool(assignee or kind or priority or due),
            "people_list": people_list, "can_edit": can_edit(session), "now": now, "tz": tz}


async def _member(q, raw) -> dict | None:
    """The member a to-do is assigned to ("" is nobody); refused if they are not in this workspace."""
    if not raw:
        return None
    uid = _uuid(raw)
    row = await q.one("SELECT u.id, u.name, u.phone FROM memberships m JOIN users u ON u.id = m.user_id"
                      " WHERE m.workspace_id = %(ws)s AND m.user_id = %(u)s", u=uid) if uid else None
    if row is None:
        raise Refused("Choose someone on the team, or nobody.")
    return row


def _when(at: datetime, tz: ZoneInfo) -> str:
    local = at.astimezone(tz)
    return f"{local.day} {local:%b}, {local.hour % 12 or 12}:{local.minute:02d} {'am' if local.hour < 12 else 'pm'}"


async def update_task(db: Database, session: Session, task_id: str, fields: dict, ip: str | None) -> uuid.UUID:
    """Reschedule a team to-do (due, "" for no date) or change who it is for (assignee, "" for nobody); each change
    on the person's timeline and in the activity log. The AI's to-dos follow its rules and aren't changed here."""
    if not can_edit(session):
        raise Refused("Only the workspace's owner or a manager can change to-dos.")
    tid = _uuid(task_id)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        ws = await _on(q)
        tz = ZoneInfo(ws["timezone"] or "Asia/Kolkata")
        task = await q.one("SELECT id, person_id, title, owner, status, due_at, assignee FROM pipeline_tasks"
                           " WHERE workspace_id = %(ws)s AND id = %(id)s FOR UPDATE", id=tid) if tid else None
        if task is None or task["status"] != "open":
            raise Refused("That to-do is done already, or gone.")
        if task["owner"] != "team":
            raise Refused("The AI's to-dos follow its call rules: change those on the Calls page.")
        lines = []
        if "due" in fields:
            raw = _text(fields.get("due"))
            try:
                due_at = datetime.fromisoformat(raw).replace(tzinfo=tz) if raw else None
            except ValueError:
                raise Refused("Give the date and time it is due, or leave it empty.") from None
            if due_at != task["due_at"]:
                await q.execute("UPDATE pipeline_tasks SET due_at = %(d)s WHERE workspace_id = %(ws)s AND id = %(id)s",
                                id=tid, d=due_at)
                lines.append(f"Rescheduled: {task['title']}, " + (f"due {_when(due_at, tz)}" if due_at else "no date"))
        if "assignee" in fields:
            who = await _member(q, fields.get("assignee"))
            new_id = who["id"] if who else None
            if new_id != task["assignee"]:
                await q.execute("UPDATE pipeline_tasks SET assignee = %(a)s WHERE workspace_id = %(ws)s AND id = %(id)s",
                                id=tid, a=new_id)
                lines.append(f"{task['title']}: " + (f"for {who['name'] or mask(who['phone'])}" if who
                                                      else "for anyone on the team"))
        for line in lines:
            await _team_event(q, session, task["person_id"], line + ".")
            await activity.add(q, session, "pipeline.task", target=task["title"], after=line[:200], ip=ip)
    return task["person_id"]


# ------------------------------------------------------------------ the 9 AM summary


async def daily_body(q, tz: ZoneInfo, now: datetime, name: str) -> tuple[str, str] | None:
    """(subject, body) of a workspace's summary, or None when there is nothing to say."""
    start = datetime.combine(now.astimezone(tz).date() - timedelta(days=1), time(0), tzinfo=tz)
    end = start + timedelta(days=1)
    calls = (await q.one("SELECT count(*) AS n FROM pipeline_events WHERE workspace_id = %(ws)s AND kind = 'call'"
                         " AND at >= %(s)s AND at < %(e)s", s=start, e=end))["n"]
    counts = {r["segment"]: r["n"] for r in await q.all(
        "SELECT segment, count(*) AS n FROM pipeline_people WHERE workspace_id = %(ws)s GROUP BY segment")}
    team = await q.all(f"SELECT t.title, t.due_at, t.reason, {PRIORITY_SQL} AS priority, p.name, p.phone"
                       " FROM pipeline_tasks t JOIN pipeline_people p"
                       " ON p.id = t.person_id WHERE t.workspace_id = %(ws)s AND t.status = 'open' AND t.owner = 'team'"
                       f" ORDER BY {PRIORITY_ORDER}, t.due_at NULLS LAST LIMIT 30", now=now)
    flagged = {r["kind"]: r["n"] for r in await q.all(
        "SELECT kind, count(DISTINCT person_id) AS n FROM pipeline_tasks WHERE workspace_id = %(ws)s"
        " AND status = 'open' AND kind = ANY(%(k)s) GROUP BY kind", k=list(FLAG_OF_TASK))}
    flag_n: dict[str, int] = {}
    for kind_, n in flagged.items():
        flag_n[FLAG_OF_TASK[kind_]] = flag_n.get(FLAG_OF_TASK[kind_], 0) + n
    waiting = (await q.one("SELECT count(*) AS n FROM pipeline_people WHERE workspace_id = %(ws)s"
                           " AND segment = 'decision_pending' AND brochure_sent_at IS NOT NULL"))["n"]
    if waiting:
        flag_n["waiting_reply"] = waiting
    high = sum(1 for t in team if t["priority"] == "high")
    ai = (await q.one("SELECT count(*) AS n FROM pipeline_tasks WHERE workspace_id = %(ws)s AND status = 'open'"
                      " AND owner = 'ai'"))["n"]
    if not (calls or team or ai):
        return None
    lines = [f"{name}: yesterday ({start:%A %-d %B}) the AI handled {calls} call{'' if calls == 1 else 's'}.", "",
             "Students: " + (", ".join(f"{_label(k)} {counts[k]}" for k in STUDENT_LISTS if counts.get(k)) or "none"),
             "Colleges: " + (", ".join(f"{_label(k)} {counts[k]}" for k in COLLEGE_LISTS if counts.get(k)) or "none"),
             ""]
    if flag_n:
        lines += ["Flags: " + ", ".join(f"{FLAGS[k]} {flag_n[k]}" for k in FLAGS if flag_n.get(k)), ""]
    if team:
        lines.append(f"Your to-do list ({len(team)}" + (f", {high} high priority" if high else "") + "):")
        lines += [f"  - {'[High] ' if t['priority'] == 'high' else ''}{t['title']}: {t['name'] or mask(t['phone'])}"
                  + (f" ({t['reason']})" if t["reason"] else "") for t in team]
        lines.append("")
    if ai:
        lines.append(f"Planned for the AI: {ai}.")
    lines.append("Open the Pipeline in Callvilo for the details.")
    subject = (f"{name} daily: {calls} call{'' if calls == 1 else 's'}, {len(team)} to-do{'' if len(team) == 1 else 's'}"
               + (f" ({high} high priority)" if high else ""))
    return subject, "\n".join(lines) + "\n"


async def daily_once(db: Database, mailer, now: datetime | None = None) -> int:
    """Each Pipeline workspace's owner gets yesterday's summary once a day, from 9 AM their time; how many were sent."""
    if not getattr(mailer, "enabled", False):
        return 0
    now = now or datetime.now(INDIA)
    async with db.identity() as q:
        owners = await q.all("SELECT * FROM pipeline_summary_owners()")
    sent = 0
    for o in owners:
        tz = ZoneInfo(o["timezone"] or "Asia/Kolkata")
        local = now.astimezone(tz)
        if local.time() < DAILY_FROM:
            continue
        key = f"pipeline:{o['workspace_id']}:{local.date()}"
        async with db.workspace(o["workspace_id"], None) as q:
            made = await daily_body(q, tz, now, o["name"])
        if made is None:
            continue
        async with db.identity() as q:
            claimed = await q.one("SELECT claim_notice(%(k)s) AS fresh", k=key)
        if not (claimed and claimed["fresh"]):
            continue
        try:
            await mailer.send(o["email"], *made)
            sent += 1
        except Exception as exc:  # noqa: BLE001
            log.warning("pipeline: daily summary not emailed: %s: %s", type(exc).__name__, str(exc)[:200])
            async with db.identity() as q:
                await q.execute("SELECT unclaim_notice(%(k)s)", k=key)
    return sent
