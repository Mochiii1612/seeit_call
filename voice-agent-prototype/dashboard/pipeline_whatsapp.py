"""The Pipeline, part 3 (26 Dec 2026, the MayInKrish pilot; migrations/0051): WhatsApp after the call.

    lines = await send_once(db, graph, secret, base_url, now)     # the AI's WhatsApp to-dos that are due
    lines = await replies_once(db, graph, secret, base_url)       # YES / NO taps and resumes coming back
    lines = await check_templates(db, graph, secret)              # Meta's review of our templates
    await submit_templates(db, graph, secret, session, base_url, ip)   # the Pipeline's WhatsApp page
    data = sample_brochure(name, batches, kind)                   # until the business uploads its own

What is sent, and when (the user's decisions, 25 Dec 2026):
  - After a call (dashboard/pipeline.py plans it): a student who didn't say yes or no gets STUDENT_BROCHURE (the
    brochure, "Are you interested?" with YES / NO buttons); one who said yes gets RESUME_REQUEST (the brochure and
    "send your resume here"); a college HOD gets COLLEGE_BROCHURE ("may our team call to fix a meeting?").
    Since 28 Dec 2026 (the owner), in a workspace with batches, a student's messages follow what they asked for
    (pipeline.student_messages): COURSE_DETAILS for each course they named (its next batch), BATCH_TIMINGS instead
    when they asked for timings (every upcoming batch of it), COURSE_LIST when they named none; RESUME_REQUEST when
    interested or they said they'd send a resume; two at most. All three ask "interested?" with YES / NO.
  - Only to someone who said yes to WhatsApp on the call, whose number is one of the pilot's test numbers
    (workspaces.pilot_numbers: none there, nothing is sent), who hasn't asked not to be contacted (the person, the
    do-not-call list, WhatsApp's STOP, the list the AI doesn't answer), between SEND_FROM and SEND_UNTIL their time,
    from the workspace's connected WhatsApp number, once Meta has approved the template.
  - A business may start a WhatsApp chat only with an approved template; once the person replies, WhatsApp's 24-hour
    window is open and plain messages may follow. So the templates carry a "View brochure" link (to the brochure at
    /b/<token>/students), and the PDF itself is sent when they tap YES.
  - YES ("Yes, interested"): Interested; the brochure PDF and "please send your resume". NO: No, and nothing more
    is sent ("no means no"). An HOD's "Yes, call me": HOD yes, a to-do for the team to fix the meeting; "Not now": HOD no.
  - A document or photo from someone on the lists is kept as their resume (pipeline_files; 10 MB at most, PDF, Word
    or a picture): Resume received, a to-do for the team to review it, and a thank-you.
The AI chat (dashboard/whatsapp_brain.py) still answers what they type; button taps and files from people on the
lists are left to this module (dashboard/whatsapp.py).

A message that fails is tried again RETRY_AFTER later, MAX_TRIES times, then the team gets a to-do instead.
"""

from __future__ import annotations

import logging
import re
import secrets
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

from dashboard import activity, ai_skip, pipeline, pipeline_train, simple_pdf, whatsapp
from dashboard.auth import Session
from dashboard.db import Database
from dashboard.whatsapp_api import MetaError, unseal

log = logging.getLogger(__name__)

SEND_FROM, SEND_UNTIL = time(9, 0), time(20, 0)  # their local time
RETRY_AFTER = timedelta(minutes=30)
WAIT_AFTER = timedelta(minutes=15)  # not sendable yet (no number, template under review): looked at again then
MAX_TRIES = 3
SEND_AT_ONCE = 10
CHECK_EVERY_S = 600  # the templates' review status
MAX_FILE = 10 * 1024 * 1024
LANGUAGE = "en"
BROCHURE_KINDS = {"students": "brochure_students", "colleges": "brochure_colleges"}
RESUME_TYPES = {"application/pdf": "pdf", "application/msword": "doc",
                "application/vnd.openxmlformats-officedocument.wordprocessingml.document": "docx",
                "image/jpeg": "jpg", "image/png": "png", "image/webp": "webp"}
TOKEN_RE = re.compile(r"[A-Za-z0-9_-]{20,64}")


@dataclass(frozen=True)
class Template:
    name: str
    category: str
    body: str  # {{1}} their name, {{2}} the business; more where noted
    yes: str = ""  # quick-reply buttons
    no: str = ""
    brochure: str = ""  # "students" / "colleges": a "View brochure" button to that brochure
    example: tuple[str, ...] = ("Ravi", "MayInKrish")
    shown: tuple[str, ...] = ("[their name]", "")  # how the page shows {{1}}, {{2}}...: "" is the business's name
    tokens: tuple[str, ...] = ("name", "business")  # how the business writes {{1}}, {{2}}... when editing: {name}
    page: str = ""  # "course": its button opens the course's page; "courses": the page of all of them (P3)
    button: str = "View brochure"


STUDENT_BROCHURE = Template(
    "placement_student_brochure", "MARKETING",
    "Hello {{1}}, thank you for calling {{2}} today.\n\n"
    "Our placement training prepares you for jobs in core and IT companies.\n\nTap View brochure to see the courses and the batches starting soon. Are you interested?",
    yes="Yes, interested", no="No, thanks", brochure="students")
RESUME_REQUEST = Template(
    "placement_resume_request", "MARKETING",
    "Hello {{1}}, thank you for your interest in {{2}}.\n\n"
    "Please reply to this message with your resume (a PDF or a photo) and our team will call you about the right "
    "course and batch.\n\nTap View brochure to see the courses.",
    brochure="students")
COLLEGE_BROCHURE = Template(
    "placement_college_brochure", "MARKETING",
    "Dear {{1}}, thank you for speaking with {{2}} about campus training for your students.\n\n"
    "Tap View brochure for our training programmes and placement record. Would you like our team to call you "
    "to fix a meeting?",
    yes="Yes, call me", no="Not now", brochure="colleges", example=("Dr. Rao", "MayInKrish"))
BATCH_REMINDER = Template(  # part 4 (dashboard/pipeline_calls.py): the day before, with the reminder call
    "placement_batch_reminder", "UTILITY",
    "Hello {{1}}, this is a reminder from {{2}}: your {{3}} batch starts on {{4}}. Reply here if you have any "
    "questions.", example=("Ravi", "MayInKrish", "Full Stack Java", "Monday 4 January at 10 am"),
    shown=("[their name]", "", "[course]", "[date and time]"),
    tokens=("name", "business", "course", "start"))
MEETING_REMINDER = Template(
    "placement_meeting_reminder", "UTILITY",
    "Dear {{1}}, this is a reminder of your meeting with {{2}} on {{3}}. Reply here if you need to change the "
    "time.", example=("Dr. Rao", "MayInKrish", "Monday 4 January at 11 am"),
    shown=("[their name]", "", "[date and time]"),
    tokens=("name", "business", "time"))
# What a student asked for on the call (28 Dec 2026, the owner): a course they named, its batch timings, or the list.
COURSE_DETAILS = Template(
    "placement_course_details", "MARKETING",
    "Hello {{1}}, thank you for asking {{2}} about {{3}}.\n\nNext batch: {{4}}.\n\nTap View course for all its "
    "batches and details. Are you interested in joining?",
    yes="Yes, interested", no="No, thanks", brochure="students",
    example=("Ravi", "MayInKrish", "Python and Data Analytics",
             "starts Wednesday 6 January, Monday to Friday, 2 pm to 5 pm, online or in class, 11 seats left"),
    shown=("[their name]", "", "[the course]", "[its next batch]"),
    tokens=("name", "business", "course", "batch"), page="course", button="View course")
BATCH_TIMINGS = Template(
    "placement_batch_timings", "MARKETING",
    "Hello {{1}}, here are the upcoming {{3}} batches at {{2}}: {{4}}.\n\nTap View course for the course "
    "details. Would you like to join one of these batches?",
    yes="Yes, interested", no="No, thanks", brochure="students",
    example=("Ravi", "MayInKrish", "Full Stack Java",
             "Saturday 9 January, Monday to Saturday, 10 am to 1 pm, in class, 7 seats left; Monday 8 February, "
             "Monday to Saturday, 2 pm to 5 pm, online, 20 seats left"),
    shown=("[their name]", "", "[the course]", "[its upcoming batches]"),
    tokens=("name", "business", "course", "batches"), page="course", button="View course")
COURSE_LIST = Template(
    "placement_course_list", "MARKETING",
    "Hello {{1}}, thank you for calling {{2}}. Our courses: {{3}}.\n\nTap View courses for the batches and "
    "timings, and reply with the course you would like. Are you interested?",
    yes="Yes, interested", no="No, thanks", brochure="students",
    example=("Ravi", "MayInKrish", "Full Stack Java, Python and Data Analytics, CAD, PCB Design"),
    shown=("[their name]", "", "[our courses]"),
    tokens=("name", "business", "courses"), page="courses", button="View courses")
TEMPLATES = (STUDENT_BROCHURE, RESUME_REQUEST, COLLEGE_BROCHURE, BATCH_REMINDER, MEETING_REMINDER, COURSE_DETAILS,
             BATCH_TIMINGS, COURSE_LIST)
FOR_TASK = {"send_brochure": STUDENT_BROCHURE, "ask_resume": RESUME_REQUEST, "send_college_brochure": COLLEGE_BROCHURE,
            "wa_batch_reminder": BATCH_REMINDER, "wa_meeting_reminder": MEETING_REMINDER,
            "send_course": COURSE_DETAILS, "send_timings": BATCH_TIMINGS, "send_course_list": COURSE_LIST}
SENT_LINE = {"send_course": "Sent the course details on WhatsApp",
             "send_timings": "Sent the batch timings on WhatsApp",
             "send_course_list": "Sent the course list on WhatsApp",
             "send_brochure": "Sent the brochure on WhatsApp, asking: interested? YES or NO",
             "ask_resume": "Sent the brochure on WhatsApp and asked for their resume",
             "send_college_brochure": "Sent the college brochure on WhatsApp, offering a meeting",
             "wa_batch_reminder": "Sent the batch reminder on WhatsApp",
             "wa_meeting_reminder": "Sent the meeting reminder on WhatsApp"}

# What we write back inside the 24-hour window (no template needed then).
AFTER_YES = "Thank you! Here is our brochure. Please send your resume here (a PDF or a photo) and our team will call you."
AFTER_NO = "Okay, thank you. We won't message you again."
AFTER_HOD_YES = "Thank you! Here is our brochure. Our team will call you to fix a meeting."
AFTER_HOD_NO = "Okay, thank you for your time."
AFTER_RESUME = "Thank you, we've received your resume. Our team will call you soon."
AFTER_BAD_FILE = "Thank you. We couldn't open that file: please send your resume as a PDF, a Word file or a photo."


class Refused(ValueError):
    """Why an action was refused, in words for the team."""


def filled(template: Template, values: tuple[str, ...]) -> str:
    text = template.body
    for n, value in enumerate(values, start=1):
        text = text.replace("{{%d}}" % n, value)
    return text


TITLES = {"dr", "mr", "mrs", "ms", "prof", "sri", "smt", "shri"}


def greeting_name(name: str, kind: str) -> str:
    """How a message greets them: a first name ("Sita"), or a title with the surname ("Dr. K. Rao" -> "Dr. Rao")."""
    words = (name or "").split()
    if not words:
        return "Sir/Madam" if kind == "hod" else "there"
    if words[0].rstrip(".").lower() in TITLES and len(words) > 1:
        return f"{words[0]} {words[-1]}"[:60]
    return words[0][:60]


def brochure_url(base_url: str, token: str, which: str) -> str:
    return f"{base_url.rstrip('/')}/b/{token}/{which}"


def course_slug(course: str) -> str:
    """A course's part of its page's link: "CAD: AutoCAD, CATIA and SolidWorks" -> "cad-autocad-catia-and-solidworks"."""
    return re.sub(r"[^a-z0-9]+", "-", (course or "").lower()).strip("-")[:60] or "course"


def link_end(template: Template, token: str, detail: str = "") -> str:
    """The end of a message's button link: the course's page, the courses page, or the brochure."""
    if template.page == "course" and detail:
        return f"{token}/c-{course_slug(detail)}"
    if template.page in ("course", "courses"):
        return f"{token}/courses"
    return f"{token}/{template.brochure}"


# ------------------------------------------------------------------ the business's own wording (migrations/0060)

BY_NAME = {t.name: t for t in TEMPLATES}
TITLES_SHOWN = {"placement_student_brochure": "Student brochure", "placement_resume_request": "Resume request",
                "placement_college_brochure": "College brochure", "placement_batch_reminder": "Batch reminder",
                "placement_meeting_reminder": "Meeting reminder", "placement_course_details": "Course details",
                "placement_batch_timings": "Batch timings", "placement_course_list": "Course list"}
MAX_BODY = 1024  # Meta's limit for a message's body
MIN_TEXT_PER_VALUE = 10  # characters of the business's own words per placeholder: Meta refuses a message of mostly values
PLACEHOLDER = re.compile(r"\{([a-z_]{1,20})\}")


def editable(template: Template, body: str | None = None, params: list[str] | tuple[str, ...] = ()) -> str:
    """A version's body as the business edits it: {{1}} -> {name}, in the order its values go."""
    names = list(params) or list(template.tokens)
    text = template.body if body is None else body
    for n, name in enumerate(names, start=1):
        text = text.replace("{{%d}}" % n, "{%s}" % name)
    return text


def from_editable(template: Template, text: str) -> tuple[str, list[str]]:
    """The business's wording as Meta's body and the order of its values: "Hi {name} from {business}" ->
    ("Hi {{1}} from {{2}}", ["name", "business"]). Refused (in words for them) when Meta would refuse it or a value
    would be lost: each of the message's placeholders exactly once, nothing else in braces, not at the very start
    or end, enough words of their own, at most MAX_BODY characters."""
    text = "\n".join(" ".join(line.split()) for line in str(text or "").replace("\r\n", "\n").split("\n")).strip()
    text = re.sub(r"\n{3,}", "\n\n", text)
    allowed = ", ".join("{%s}" % t for t in template.tokens)
    if "{{" in text or "}}" in text:
        raise Refused(f"Use the placeholders as they are shown, with one brace each: {allowed}.")
    found = PLACEHOLDER.findall(text)
    unknown = sorted({f for f in found if f not in template.tokens})
    if unknown:
        raise Refused(f"This message has no {', '.join('{%s}' % u for u in unknown)}. It can use {allowed}.")
    missing = [t for t in template.tokens if t not in found]
    if missing:
        raise Refused(f"Keep {', '.join('{%s}' % m for m in missing)} in the message: it is filled in for each person.")
    twice = sorted({f for f in found if found.count(f) > 1})
    if twice:
        raise Refused(f"Use {', '.join('{%s}' % t for t in twice)} once only (Meta allows each value once).")
    if re.sub(r"[{}]", "", PLACEHOLDER.sub("", text)) != PLACEHOLDER.sub("", text):
        raise Refused(f"Braces are only for the placeholders: {allowed}.")
    if PLACEHOLDER.match(text) or re.search(r"\{[a-z_]+\}[.!?]?$", text):
        raise Refused("Meta doesn't allow a message to start or end with a placeholder: add a word before or after it.")
    own = len(re.sub(r"\s+", " ", PLACEHOLDER.sub("", text)).strip())
    if own < MIN_TEXT_PER_VALUE * len(found):
        raise Refused("Add a few more words of your own: Meta refuses a message that is mostly placeholders.")
    body = text
    for n, name in enumerate(found, start=1):
        body = body.replace("{%s}" % name, "{{%d}}" % n, 1)
    if len(body) > MAX_BODY:
        raise Refused(f"That is {len(body)} characters; WhatsApp allows {MAX_BODY}.")
    return body, found


def in_order(template: Template, values: tuple[str, ...], params) -> tuple[str, ...]:
    """The values in the order a version's placeholders come ({{1}} first)."""
    if not params:
        return values
    by = dict(zip(template.tokens, values))
    return tuple(by[p] for p in params if p in by)


def version_name(base: str, version: int, workspace_id) -> str:
    """A version's own name at Meta: names are the WhatsApp account's, so it carries the workspace too."""
    return f"{base}_v{version}_{str(workspace_id).replace('-', '')[:6]}"[:100]


async def live_version(q, number_id, template: Template) -> dict | None:
    """The newest version Meta has approved: the one that goes out (the one before it until a new one is approved)."""
    return await q.one("SELECT name, body, params, version FROM pipeline_templates WHERE workspace_id = %(ws)s"
                       " AND number_id = %(n)s AND base = %(b)s AND language = %(l)s AND status = 'APPROVED'"
                       " ORDER BY version DESC LIMIT 1", n=number_id, b=template.name, l=LANGUAGE)


def as_version(template: Template, row: dict) -> Template:
    """`template` with a version's name and body (its buttons are ours, unchanged: the YES / NO taps match them)."""
    return replace(template, name=row["name"], body=row["body"] or template.body,
                   example=in_order(template, template.example, row.get("params") or ()))


async def publish_message(db: Database, graph, secret: bytes, session: Session, base_url: str, base: str, text: str,
                          ip: str | None) -> str:
    """The business's wording for one of the messages: checked, sent to Meta as a new version. Its version number."""
    if not session.can("owner", "manager"):
        raise Refused("Only the workspace's owner or a manager can change the messages.")
    template = BY_NAME.get(base)
    if template is None:
        raise Refused("There is no such message.")
    body, params = from_editable(template, text)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await pipeline._on(q)
        number = await _number(q)
        if number is None:
            raise Refused("Connect a WhatsApp number first.")
        await ensure_token(q)
        rows = await q.all("SELECT version, body, params, status FROM pipeline_templates WHERE workspace_id = %(ws)s"
                           " AND number_id = %(n)s AND base = %(b)s AND language = %(l)s ORDER BY version DESC",
                           n=number["id"], b=base, l=LANGUAGE)
    if rows and rows[0]["body"] == body and list(rows[0]["params"] or template.tokens) == params:
        raise Refused("That is the wording already sent to Meta: change something first.")
    token = unseal(secret, session.workspace_id, number["token"])
    if token is None:
        raise Refused("The WhatsApp number's access can't be read. Connect it again.")
    version = max([r["version"] for r in rows] + [1]) + 1
    new = replace(template, name=version_name(base, version, session.workspace_id), body=body,
                  example=in_order(template, template.example, params))
    try:
        answer = await graph.create_template(token, number["waba_id"], create_body(new, base_url))
    except MetaError as exc:
        raise Refused(f"Meta refused it: {exc}") from None
    state = re.sub(r"[^A-Z_]", "", str(answer.get("status") or "PENDING").upper())[:30] or "PENDING"
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await q.execute(
            "INSERT INTO pipeline_templates (workspace_id, number_id, name, language, category, meta_id, status, body,"
            " base, version, params) VALUES (%(ws)s, %(n)s, %(name)s, %(l)s, %(c)s, %(m)s, %(s)s, %(b)s, %(base)s,"
            " %(v)s, %(p)s)", n=number["id"], name=new.name, l=LANGUAGE,
            c=str(answer.get("category") or template.category)[:40], m=str(answer.get("id") or "")[:40], s=state,
            b=body, base=base, v=version, p=params)
        await activity.add(q, session, "pipeline.template_edit", target=base, after=f"version {version}: {state}", ip=ip)
    return f"{version}"


def create_body(template: Template, base_url: str) -> dict:
    """What Meta's POST /{waba_id}/message_templates is sent for one of ours."""
    components = [{"type": "BODY", "text": template.body, "example": {"body_text": [list(template.example)]}}]
    buttons = []
    if template.yes:
        buttons += [{"type": "QUICK_REPLY", "text": template.yes}, {"type": "QUICK_REPLY", "text": template.no}]
    if template.brochure:
        example = link_end(template, "Sample0Token0For0Review", "Python and Data Analytics")
        buttons.append({"type": "URL", "text": template.button, "url": f"{base_url.rstrip('/')}/b/{{{{1}}}}",
                        "example": [f"{base_url.rstrip('/')}/b/{example}"]})
    if buttons:
        components.append({"type": "BUTTONS", "buttons": buttons})
    return {"name": template.name, "language": LANGUAGE, "category": template.category, "components": components}


def send_components(template: Template, values: tuple[str, ...], token: str, detail: str = "") -> list[dict]:
    """The parameters of one send: the body's values, and the end of the button's link (the course's page for a
    course's message, `detail` naming the course)."""
    parts = [{"type": "body", "parameters": [{"type": "text", "text": v} for v in values]}]
    if template.brochure:
        index = 2 if template.yes else 0
        parts.append({"type": "button", "sub_type": "url", "index": str(index),
                      "parameters": [{"type": "text", "text": link_end(template, token, detail)}]})
    return parts


def in_hours(now: datetime, tz: ZoneInfo) -> bool:
    return SEND_FROM <= now.astimezone(tz).time() < SEND_UNTIL


def next_open(now: datetime, tz: ZoneInfo) -> datetime:
    local = now.astimezone(tz)
    day = local.date() if local.time() < SEND_FROM else local.date() + timedelta(days=1)
    return datetime.combine(day, SEND_FROM, tzinfo=tz)


# ------------------------------------------------------------------ brochures


def sample_brochure(business: str, batches: list[dict], which: str, today) -> bytes:
    """A plain sample from the batches, marked as one, until the business uploads its own brochure."""
    title = f"{business}: {'placement training' if which == 'students' else 'campus training for colleges'}"
    blocks: list[tuple[str, str]] = [
        ("small", "SAMPLE BROCHURE: made by Callvilo from the batches on the Pipeline page. Upload your own brochure"
                  " there to replace it."),
        ("h", "How it works"),
        ("p", "Training for engineering students and graduates in the skills companies hire for, with aptitude and "
              "soft-skills practice and placement support." if which == "students" else
              "Campus training for your students in the skills companies hire for, run at your college, with "
              "aptitude and soft-skills practice and placement support."),
        ("p", "Our team will call you about the right course and batch for you." if which == "students" else
              "Our team will call you to fix a meeting and explain the programme."),
    ]
    upcoming = [b for b in batches if b["starts_on"] >= today]
    if upcoming:
        blocks.append(("h", "Batches starting soon"))
        for b in upcoming[:12]:
            line = f"{b['course']}: starts {b['starts_on'].day} {b['starts_on']:%B %Y}"
            if b.get("timing"):
                line += f", {b['timing']}"
            if b.get("seats_total"):
                line += f", {b['seats_left']} of {b['seats_total']} seats left"
            blocks.append(("li", line + "."))
    blocks.append(("h", "Next step"))
    blocks.append(("p", "Reply on WhatsApp or call us, and our team will call you back."))
    return simple_pdf.document(title, blocks, footer=f"{business} (sample brochure)")


async def ensure_token(q) -> str:
    """The workspace's brochure link token, made the first time it is needed."""
    row = await q.one("SELECT brochure_token FROM workspaces WHERE id = %(ws)s")
    if row and row["brochure_token"]:
        return row["brochure_token"]
    token = secrets.token_urlsafe(24)
    await q.execute("UPDATE workspaces SET brochure_token = %(t)s WHERE id = %(ws)s", t=token)
    return token


async def save_brochure(db: Database, session: Session, which: str, filename: str, data: bytes, ip: str | None) -> None:
    if not session.can("owner", "manager"):
        raise Refused("Only the workspace's owner or a manager can change the brochures.")
    kind = BROCHURE_KINDS.get(which)
    if kind is None:
        raise Refused("Choose the students' or the colleges' brochure.")
    if not data:
        raise Refused("Choose a PDF file first.")
    if len(data) > MAX_FILE:
        raise Refused("That file is over 10 MB: WhatsApp brochures must be smaller.")
    if not data.startswith(b"%PDF-"):
        raise Refused("The brochure must be a PDF.")
    name = re.sub(r"[^\w .()-]", "", (filename or "").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]).strip()[:120]
    name = name if name.lower().endswith(".pdf") else f"{name or 'brochure'}.pdf"
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await pipeline._on(q)
        await ensure_token(q)
        await q.execute("DELETE FROM pipeline_files WHERE workspace_id = %(ws)s AND kind = %(k)s", k=kind)
        await q.execute("INSERT INTO pipeline_files (workspace_id, kind, filename, mime, size_bytes, data, token,"
                        " uploaded_by) VALUES (%(ws)s, %(k)s, %(f)s, 'application/pdf', %(n)s, %(d)s, %(t)s, %(u)s)",
                        k=kind, f=name, n=len(data), d=data, t=secrets.token_urlsafe(24), u=session.user_id)
        await activity.add(q, session, "pipeline.brochure", target=f"The {which}' brochure", after=name, ip=ip)


async def remove_brochure(db: Database, session: Session, which: str, ip: str | None) -> None:
    if not session.can("owner", "manager"):
        raise Refused("Only the workspace's owner or a manager can change the brochures.")
    kind = BROCHURE_KINDS.get(which)
    if kind is None:
        raise Refused("Choose the students' or the colleges' brochure.")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await pipeline._on(q)
        await q.execute("DELETE FROM pipeline_files WHERE workspace_id = %(ws)s AND kind = %(k)s", k=kind)
        await activity.add(q, session, "pipeline.brochure", target=f"The {which}' brochure", after="sample", ip=ip)


async def public_brochure(db: Database, token: str, which: str, today) -> tuple[str, bytes] | None:
    """(filename, PDF) for the public link, or None: the uploaded brochure, else the sample."""
    kind = BROCHURE_KINDS.get(which)
    if kind is None or not TOKEN_RE.fullmatch(token or ""):
        return None
    async with db.identity() as q:
        row = await q.one("SELECT * FROM pipeline_brochure(%(t)s, %(k)s)", t=token, k=kind)
    if row is None:
        return None
    if row["found"]:
        return row["filename"], bytes(row["data"])
    async with db.workspace(row["workspace_id"], None) as q:
        batches = await q.all("SELECT course, starts_on, timing, seats_total, seats_left FROM pipeline_batches"
                              " WHERE workspace_id = %(ws)s ORDER BY starts_on, course")
        name = await business_name(q) or "Our training"
    safe = re.sub(r"[^\w -]", "", name).strip() or "Brochure"
    return f"{safe} brochure (sample).pdf", sample_brochure(name, batches, which, today)


# ------------------------------------------------------------------ a page for each course (P3, migrations/0061)


async def course_pages(db: Database, token: str, which: str, today) -> dict | None:
    """What a public course link shows: `which` "courses" (every course, each to its page), "c-<course>" (its
    upcoming batches, its PDF if it has one, a WhatsApp chat link), or "c-<course>.pdf" (that PDF). None: no such
    link. Made from the batches, as the AI speaks of them; never a fee."""
    if not TOKEN_RE.fullmatch(token or "") or not (which == "courses" or which.startswith("c-")):
        return None
    async with db.identity() as q:
        ws = (await q.one("SELECT pipeline_by_token(%(t)s) AS id", t=token))["id"]
    if ws is None:
        return None
    async with db.workspace(ws, None) as q:
        batches = await q.all("SELECT course, starts_on, timing, mode, seats_total, seats_left, note FROM pipeline_batches"
                              " WHERE workspace_id = %(ws)s ORDER BY starts_on, course")
        files = {r["course"].lower(): r for r in await q.all(
            "SELECT course, filename, size_bytes, data FROM pipeline_files WHERE workspace_id = %(ws)s"
            " AND kind = 'brochure_course'")}
        business = await business_name(q) or "Our training"
        number = await _number(q)
    courses: dict[str, dict] = {}
    for b in batches:
        c = courses.setdefault(course_slug(b["course"]), {"name": " ".join(b["course"].split()), "coming": [],
                                                          "slug": course_slug(b["course"])})
        if b["starts_on"] > today:
            c["coming"].append({"when": f"{b['starts_on']:%A} {b['starts_on'].day} {b['starts_on']:%B %Y}",
                                "timing": " ".join((b["timing"] or "").split()),
                                "mode": MODE_WORDS.get(b["mode"], "in class"),
                                "seats": (f"{b['seats_left']} seats left" if b["seats_left"] else "Full")
                                if b["seats_total"] else "", "note": " ".join((b["note"] or "").split())})
    for c in courses.values():
        c["pdf"] = files.get(c["name"].lower())
    digits = re.sub(r"\D", "", whatsapp.shown_number((number or {}).get("display_number")))
    page = {"business": business, "token": token, "courses": list(courses.values()), "whatsapp": digits}
    if which == "courses":
        return page
    slug, pdf = which[2:], False
    if slug.endswith(".pdf"):
        slug, pdf = slug[:-4], True
    course = courses.get(slug)
    if course is None:
        return None
    if pdf:
        return {"pdf": course["pdf"]} if course["pdf"] else None
    return {**page, "course": course}


async def save_course_pdf(db: Database, session: Session, course: str, filename: str, data: bytes,
                          ip: str | None) -> None:
    """A course's own PDF, shown on its page (replacing the one before)."""
    if not session.can("owner", "manager"):
        raise Refused("Only the workspace's owner or a manager can change the course PDFs.")
    if not data:
        raise Refused("Choose a PDF file first.")
    if len(data) > MAX_FILE:
        raise Refused("That file is over 10 MB.")
    if not data.startswith(b"%PDF-"):
        raise Refused("The course file must be a PDF.")
    name = re.sub(r"[^\w .()-]", "", (filename or "").rsplit("/", 1)[-1].rsplit("\\", 1)[-1]).strip()[:120]
    name = name if name.lower().endswith(".pdf") else f"{name or 'course'}.pdf"
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await pipeline._on(q)
        row = await q.one("SELECT course FROM pipeline_batches WHERE workspace_id = %(ws)s AND lower(course) = lower(%(c)s)"
                          " LIMIT 1", c=(course or "")[:80])
        if row is None:
            raise Refused("Add a batch of that course first: the PDF belongs to a course on the Train page.")
        await ensure_token(q)
        await q.execute("DELETE FROM pipeline_files WHERE workspace_id = %(ws)s AND kind = 'brochure_course'"
                        " AND lower(course) = lower(%(c)s)", c=row["course"])
        await q.execute("INSERT INTO pipeline_files (workspace_id, kind, course, filename, mime, size_bytes, data, token,"
                        " uploaded_by) VALUES (%(ws)s, 'brochure_course', %(c)s, %(f)s, 'application/pdf', %(n)s, %(d)s,"
                        " %(t)s, %(u)s)", c=row["course"], f=name, n=len(data), d=data, t=secrets.token_urlsafe(24),
                        u=session.user_id)
        await activity.add(q, session, "pipeline.course_pdf", target=row["course"], after=name, ip=ip)


async def remove_course_pdf(db: Database, session: Session, course: str, ip: str | None) -> None:
    if not session.can("owner", "manager"):
        raise Refused("Only the workspace's owner or a manager can change the course PDFs.")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await pipeline._on(q)
        await q.execute("DELETE FROM pipeline_files WHERE workspace_id = %(ws)s AND kind = 'brochure_course'"
                        " AND lower(course) = lower(%(c)s)", c=(course or "")[:80])
        await activity.add(q, session, "pipeline.course_pdf", target=(course or "")[:80], after="removed", ip=ip)


async def person_file(db: Database, session: Session, file_id: str) -> dict | None:
    """A resume (or another file someone sent) for the team, by its id."""
    fid = pipeline._uuid(file_id)
    if fid is None:
        return None
    async with db.workspace(session.workspace_id, session.user_id) as q:
        return await q.one("SELECT filename, mime, data FROM pipeline_files WHERE workspace_id = %(ws)s AND id = %(id)s"
                           " AND kind IN ('resume', 'document')", id=fid)


# ------------------------------------------------------------------ the number, the chat, the templates


async def _number(q, employee_id=None) -> dict | None:
    """The workspace's connected WhatsApp number. With several: the one on the given employee, else the one on the
    Pipeline's employee (the placement script's), else the first connected (a workspace may keep a test number)."""
    return await q.one("SELECT n.* FROM whatsapp_numbers n LEFT JOIN employees e ON e.workspace_id = n.workspace_id"
                       " AND e.id = n.employee_id WHERE n.workspace_id = %(ws)s AND n.status = 'connected'"
                       " ORDER BY (n.employee_id = %(e)s) IS TRUE DESC, (e.job_type = %(job)s) IS TRUE DESC, n.created_at"
                       " LIMIT 1", e=employee_id, job=pipeline_train.PLACEMENT_JOB)


async def business_name(q) -> str:
    """The business's name in the Pipeline's messages and brochures: the placement employee's own business name,
    else the workspace's unless it is one sign-up made up ("Parthiv's workspace"); "" for neither."""
    row = await q.one("SELECT w.name, (SELECT e.business_name FROM employees e WHERE e.workspace_id = w.id"
                      " AND e.job_type = %(job)s ORDER BY e.created_at LIMIT 1) AS business FROM workspaces w"
                      " WHERE w.id = %(ws)s", job=pipeline_train.PLACEMENT_JOB)
    return pipeline_train._business({"business_name": row["business"]}, {"name": row["name"]}) if row else ""


async def _chat_for(q, number_id, phone: str) -> dict:
    """Their chat on this number, by phone: made (keyed by the phone) if there is none yet. When they reply, Meta
    names them by their BSUID and dashboard/whatsapp.py moves this chat onto it."""
    found = await q.one("SELECT * FROM whatsapp_chats WHERE workspace_id = %(ws)s AND number_id = %(n)s AND phone = %(p)s"
                        " ORDER BY last_at DESC LIMIT 1", n=number_id, p=phone)
    return found or await whatsapp._chat(q, number_id, phone, phone=phone)


async def _kept(q, chat_id, wamid, *, kind: str, body: str, status: str, error: str = "", template: str = "",
                filename: str = "") -> None:
    now = datetime.now(timezone.utc)
    row = await whatsapp._add(q, chat_id, wamid=wamid, direction="out", author="ai", kind=kind, body=body,
                              status=status, at=now, error=error)
    if row is not None and (template or filename):
        await q.execute("UPDATE whatsapp_messages SET template = %(t)s, filename = %(f)s WHERE workspace_id = %(ws)s"
                        " AND id = %(id)s", t=template, f=filename[:200], id=row["id"])
    if status != "failed":
        await q.execute("UPDATE whatsapp_chats SET last_at = greatest(last_at, %(now)s), last_text = %(line)s"
                        " WHERE workspace_id = %(ws)s AND id = %(id)s", now=now, id=chat_id,
                        line=whatsapp.short(kind if kind != "template" else "text", body))


async def templates_view(db: Database, session: Session, base_url: str) -> dict:
    """The Pipeline's WhatsApp page: the number, the brochures, our templates and their review."""
    async with db.workspace(session.workspace_id, session.user_id) as q:
        ws = await pipeline._on(q)
        business = await business_name(q) or "your business"
        number = await _number(q)
        rows = await q.all("SELECT name, base, version, body, params, status, reason, submitted_at, checked_at"
                           " FROM pipeline_templates WHERE workspace_id = %(ws)s AND number_id = %(n)s"
                           " AND language = %(l)s ORDER BY version", n=number["id"] if number else None, l=LANGUAGE)
        files = {r["kind"]: r for r in await q.all(
            "SELECT kind, filename, size_bytes, created_at FROM pipeline_files WHERE workspace_id = %(ws)s"
            " AND kind LIKE 'brochure_%%'")}
        token = (await q.one("SELECT brochure_token FROM workspaces WHERE id = %(ws)s"))["brochure_token"]
        course_rows = await q.all("SELECT course FROM pipeline_batches WHERE workspace_id = %(ws)s"
                                  " GROUP BY course ORDER BY min(starts_on), course")
        course_files = {r["course"].lower(): r for r in await q.all(
            "SELECT course, filename, size_bytes FROM pipeline_files WHERE workspace_id = %(ws)s"
            " AND kind = 'brochure_course'")}
        waiting = await q.all(
            "SELECT t.title, t.last_error, p.name, p.phone, p.id AS person_id FROM pipeline_tasks t"
            " JOIN pipeline_people p ON p.id = t.person_id WHERE t.workspace_id = %(ws)s AND t.status = 'open'"
            " AND t.owner = 'ai' AND t.kind = ANY(%(k)s) ORDER BY t.due_at NULLS LAST LIMIT 30", k=list(FOR_TASK))
    shown = []
    for t in TEMPLATES:
        versions = [r for r in rows if r["base"] == t.name]
        live = next((r for r in reversed(versions) if r["status"] == "APPROVED"), None)
        newest = versions[-1] if versions else None
        on_show = as_version(t, live) if live else as_version(t, newest) if newest else t
        params = (live or newest or {}).get("params") or ()
        shown.append({
            "name": t.name, "category": t.category, "yes": t.yes, "no": t.no, "brochure": t.brochure, "button": t.button,
            "title": TITLES_SHOWN.get(t.name, t.name), "tokens": t.tokens,
            "body": filled(on_show, in_order(t, tuple(v or business for v in t.shown), params)),
            "status": live or newest, "version": (live or newest or {}).get("version"),
            # a newer version under review (or refused) than the one going out
            "pending": newest if newest is not None and live is not None and newest["version"] > live["version"] else None,
            "text": editable(t, (newest or {}).get("body"), (newest or {}).get("params") or ()),
            "original": editable(t)})
    status = {r["base"] for r in rows}
    return {"number": number, "templates": shown, "token": token, "base_url": base_url.rstrip("/"),
            "brochures": [(which, files.get(kind)) for which, kind in BROCHURE_KINDS.items()],
            "pilot_numbers": ws["pilot_numbers"], "waiting": waiting,
            "unsent": [t.name for t in TEMPLATES if t.name not in status], "can_edit": session.can("owner", "manager"),
            "max_body": MAX_BODY,
            "courses": [{"name": r["course"], "slug": course_slug(r["course"]), "file": course_files.get(r["course"].lower())}
                        for r in course_rows]}


async def submit_templates(db: Database, graph, secret: bytes, session: Session, base_url: str,
                           ip: str | None) -> tuple[int, list[str]]:
    """Sends Meta the templates not sent yet for the connected number; (how many went, what Meta refused)."""
    if not session.can("owner", "manager"):
        raise Refused("Only the workspace's owner or a manager can send the messages for review.")
    if not base_url.startswith("https://") and getattr(graph, "mode", "") == "live":
        raise Refused("The dashboard's address must be https for the brochure link.")
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await pipeline._on(q)
        number = await _number(q)
        if number is None:
            raise Refused("Connect a WhatsApp number first.")
        await ensure_token(q)
        done = {r["base"] for r in await q.all("SELECT base FROM pipeline_templates WHERE workspace_id = %(ws)s"
                                               " AND number_id = %(n)s AND language = %(l)s", n=number["id"], l=LANGUAGE)}
    token = unseal(secret, session.workspace_id, number["token"])
    if token is None:
        raise Refused("The WhatsApp number's access can't be read. Connect it again.")
    sent, refused, existing = 0, [], None
    for t in TEMPLATES:
        if t.name in done:
            continue
        try:
            answer = await graph.create_template(token, number["waba_id"], create_body(t, base_url))
            meta_id, state, category, reason = (str(answer.get("id") or ""), str(answer.get("status") or "PENDING"),
                                                str(answer.get("category") or t.category), "")
        except MetaError as exc:
            if existing is None:  # a template of that name may be on the account already (another workspace's)
                try:
                    existing = {(r.get("name"), r.get("language")): r for r in await graph.templates(token, number["waba_id"])}
                except MetaError:
                    existing = {}
            found = existing.get((t.name, LANGUAGE))
            if found is None:
                refused.append(f"{t.name}: {exc}")
                continue
            meta_id, state, category = str(found.get("id") or ""), str(found.get("status") or "PENDING"), \
                str(found.get("category") or t.category)
            reason = str(found.get("rejected_reason") or "")
        async with db.workspace(session.workspace_id, session.user_id) as q:
            await q.execute(
                "INSERT INTO pipeline_templates (workspace_id, number_id, name, language, category, meta_id, status,"
                " reason, body, base) VALUES (%(ws)s, %(n)s, %(name)s, %(l)s, %(c)s, %(m)s, %(s)s, %(r)s, %(b)s,"
                " %(name)s) ON CONFLICT (number_id, name, language) DO NOTHING",
                n=number["id"], name=t.name, l=LANGUAGE, c=category[:40], m=meta_id[:40],
                s=re.sub(r"[^A-Z_]", "", state.upper())[:30] or "PENDING", r=_reason(reason), b=t.body)
            await activity.add(q, session, "pipeline.template", target=t.name, after=state, ip=ip)
        sent += 1
    return sent, refused


def _reason(reason: str) -> str:
    return "" if reason in ("", "NONE") else reason.replace("_", " ").capitalize()[:300]


async def check_templates(db: Database, graph, secret: bytes) -> list[str]:
    """Templates under review: their status from Meta (every CHECK_EVERY_S)."""
    async with db.identity() as q:
        due = await q.all("SELECT * FROM pipeline_pending_templates()")
    lines = []
    for row in due:
        async with db.workspace(row["workspace_id"], None) as q:
            number = await q.one("SELECT * FROM whatsapp_numbers WHERE workspace_id = %(ws)s AND id = %(id)s",
                                 id=row["number_id"])
        token = unseal(secret, row["workspace_id"], number["token"]) if number else None
        if token is None:
            continue
        try:
            found = {(r.get("name"), r.get("language")): r for r in await graph.templates(token, number["waba_id"])}
        except MetaError as exc:
            lines.append(f"templates not checked: {exc}")
            continue
        async with db.workspace(row["workspace_id"], None) as q:
            for t in await q.all("SELECT id, name, language, status FROM pipeline_templates WHERE workspace_id = %(ws)s"
                                 " AND number_id = %(n)s", n=row["number_id"]):
                meta = found.get((t["name"], t["language"]))
                if meta is None:
                    continue
                state = re.sub(r"[^A-Z_]", "", str(meta.get("status") or "").upper())[:30] or t["status"]
                await q.execute("UPDATE pipeline_templates SET status = %(s)s, reason = %(r)s, checked_at = now(),"
                                " meta_id = CASE WHEN meta_id = '' THEN %(m)s ELSE meta_id END"
                                " WHERE workspace_id = %(ws)s AND id = %(id)s", s=state,
                                r=_reason(str(meta.get("rejected_reason") or "")), m=str(meta.get("id") or "")[:40],
                                id=t["id"])
                if state != t["status"]:
                    lines.append(f"template {t['name']}: {state}")
    return lines


# ------------------------------------------------------------------ sending after the call


async def _blocked(q, person: dict, ws: dict) -> str:
    """Why this person is never to get it ("" if nothing stops it)."""
    if person["no_contact"]:
        return "They asked not to be contacted"
    if await q.one("SELECT 1 AS yes FROM do_not_call WHERE workspace_id = %(ws)s AND number = %(p)s", p=person["phone"]):
        return "On the do-not-call list"
    if await ai_skip.skips(q, person["phone"]):
        return "On the list the AI doesn't answer"
    if await q.one("SELECT 1 AS yes FROM whatsapp_chats WHERE workspace_id = %(ws)s AND phone = %(p)s"
                   " AND opted_out_at IS NOT NULL", p=person["phone"]):
        return "They sent STOP on WhatsApp"
    if person["whatsapp_ok"] is not True:
        return "Didn't say yes to WhatsApp on the call"
    if person["phone"] not in (ws["pilot_numbers"] or []):
        return "Not one of the pilot's test numbers"
    return ""


BEFORE_RESUME = ("new", "contact_attempted", "lost", "decision_pending", "interested")  # lower than Resume pending
BROCHURES = ("send_brochure", "ask_resume", "send_college_brochure", "send_course", "send_timings", "send_course_list")
MODE_WORDS = {"offline": "in class", "online": "online", "both": "online or in class"}
LATER = "new batch dates will be announced soon"


def batch_words(b: dict) -> str:
    """One batch as a WhatsApp variable: "starts Wednesday 6 January, Monday to Friday, 2 pm to 5 pm, online or in
    class, 11 seats left" (no line breaks: Meta refuses them in a variable)."""
    day = b["starts_on"]
    parts = [f"{day:%A} {day.day} {day:%B}"]
    if (b.get("timing") or "").strip():
        parts.append(" ".join(b["timing"].split())[:80])
    parts.append(MODE_WORDS.get(b.get("mode") or "", "in class"))
    if b.get("seats_total"):
        parts.append(f"{b['seats_left']} seats left" if b.get("seats_left") else "full")
    return ", ".join(parts)


async def _extra_values(q, kind: str, person: dict, tz: ZoneInfo, detail: str = "") -> tuple[str, ...] | None:
    """A message's own values ({{3}}, {{4}}): a reminder's course and its start, or the meeting's time; a course's
    next batch, its upcoming batches, or the course list; () for the others. None when what it was for is gone (no
    batch, no meeting, it has passed, or no such course any more)."""
    if kind in ("send_course", "send_timings", "send_course_list"):
        today = datetime.now(tz).date()
        if kind == "send_course_list":
            rows = await q.all("SELECT course FROM pipeline_batches WHERE workspace_id = %(ws)s GROUP BY course"
                               " ORDER BY min(starts_on), course")
            names = ", ".join(" ".join(r["course"].split()) for r in rows)
            return (names[:600],) if names else None
        rows = await q.all("SELECT course, starts_on, timing, mode, seats_total, seats_left FROM pipeline_batches"
                           " WHERE workspace_id = %(ws)s AND lower(course) = lower(%(c)s) ORDER BY starts_on", c=detail)
        if not rows:
            return None
        coming = [b for b in rows if b["starts_on"] > today]
        course = " ".join(rows[0]["course"].split())[:80]
        if kind == "send_course":
            return (course, f"starts {batch_words(coming[0])}" if coming else LATER)
        return (course, "; ".join(batch_words(b) for b in coming[:3]) if coming else LATER)
    if kind == "wa_batch_reminder":
        batch = await q.one("SELECT course, starts_on, timing FROM pipeline_batches WHERE workspace_id = %(ws)s"
                            " AND id = %(id)s", id=person["batch_id"]) if person["batch_id"] else None
        if batch is None or batch["starts_on"] <= datetime.now(tz).date():
            return None
        day = batch["starts_on"]
        return (batch["course"][:60], f"{day:%A} {day.day} {day:%B}" + (f", {batch['timing'][:40]}" if batch["timing"] else ""))
    if kind == "wa_meeting_reminder":
        at = person["meeting_at"]
        if at is None or at <= datetime.now(tz):
            return None
        local = at.astimezone(tz)
        clock = f"{local.hour % 12 or 12}" + (f":{local.minute:02d}" if local.minute else "")
        return (f"{local:%A} {local.day} {local:%B} at {clock} {'am' if local.hour < 12 else 'pm'}",)
    return ()


async def send_task(db: Database, graph, secret: bytes, base_url: str, ws_id, task_id, now: datetime) -> str:
    """One due WhatsApp to-do: sent, put off (and why), or cancelled (and why)."""
    async with db.workspace(ws_id, None) as q:
        task = await q.one("SELECT * FROM pipeline_tasks WHERE workspace_id = %(ws)s AND id = %(id)s AND status = 'open'"
                           " FOR UPDATE SKIP LOCKED", id=task_id)
        if task is None:
            return ""
        template = FOR_TASK[task["kind"]]
        ws = await q.one("SELECT name, timezone, pilot_numbers FROM workspaces WHERE id = %(ws)s")
        tz = ZoneInfo(ws["timezone"] or "Asia/Kolkata")
        business = await business_name(q) or "our team"
        person = await q.one("SELECT * FROM pipeline_people WHERE workspace_id = %(ws)s AND id = %(id)s",
                             id=task["person_id"])
        held = (await q.one("SELECT pipeline_message_hold(%(ws)s, %(id)s) AS why", id=task_id))["why"]
        if held in ("paused", "rule_off"):  # switched since it was found due: it waits
            return ""
        why = "its calling run was stopped" if held == "stopped" else await _blocked(q, person, ws)
        if why:
            await q.execute("UPDATE pipeline_tasks SET status = 'cancelled', result = %(r)s, done_at = now()"
                            " WHERE workspace_id = %(ws)s AND id = %(id)s", r=f"Not sent: {why}", id=task_id)
            if why == "Didn't say yes to WhatsApp on the call":
                await pipeline._open_task(q, person["id"], pipeline.TaskPlan(
                    "follow_up_phone", "Not asked about WhatsApp: send the details another way", "team", now))
            await pipeline.refresh_summary(q, person["id"])
            return f"{task['kind']} for {pipeline.mask(person['phone'])}: not sent ({why})"

        async def wait(reason: str, until: datetime) -> str:
            await q.execute("UPDATE pipeline_tasks SET due_at = %(d)s, last_error = %(e)s WHERE workspace_id = %(ws)s"
                            " AND id = %(id)s", d=until, e=reason[:300], id=task_id)
            return f"{task['kind']} for {pipeline.mask(person['phone'])}: waits ({reason})"

        if not in_hours(now, tz):
            return await wait("Waiting for 9 AM: messages go between 9 AM and 8 PM", next_open(now, tz))
        number = await _number(q)
        if number is None:
            return await wait("Waiting: no WhatsApp number is connected", now + WAIT_AFTER)
        live = await live_version(q, number["id"], template)
        if live is None:
            newest = await q.one("SELECT status FROM pipeline_templates WHERE workspace_id = %(ws)s AND number_id = %(n)s"
                                 " AND base = %(b)s AND language = %(l)s ORDER BY version DESC LIMIT 1",
                                 n=number["id"], b=template.name, l=LANGUAGE)
            state = newest["status"].lower().replace("_", " ") if newest else "not sent for review"
            return await wait(f"Waiting: Meta hasn't approved the message yet ({state})", now + WAIT_AFTER)
        if pipeline.asked_price(live["body"] or ""):
            # 29 Dec 2026, the owner: no fee is ever talked about by the AI. The student brochure Meta approved
            # on 28 Dec says "you pay the fee only after you are placed"; it waits until a version without it is.
            return await wait("Waiting: the approved message mentions the fee, which the AI never talks about. "
                              "Send a new version without it for review", now + WAIT_AFTER)
        params = list(live["params"] or ())
        template = as_version(template, live)  # the business's newest approved wording (migrations/0060)
        token = await ensure_token(q)
        chat = await _chat_for(q, number["id"], person["phone"])
        extra = await _extra_values(q, task["kind"], person, tz, task["detail"])
        if extra is None:
            await q.execute("UPDATE pipeline_tasks SET status = 'cancelled', result = %(r)s, done_at = now()"
                            " WHERE workspace_id = %(ws)s AND id = %(id)s",
                            r="Not sent: the batch or meeting it was for has changed", id=task_id)
            return f"{task['kind']} for {pipeline.mask(person['phone'])}: not sent (its batch or meeting changed)"
    meta_token = unseal(secret, ws_id, number["token"])
    values = in_order(FOR_TASK[task["kind"]], (greeting_name(person["name"], person["kind"]), business) + extra, params)
    try:
        if meta_token is None:
            raise MetaError("the number's access can't be read: connect it again", code=190)
        wamid = await graph.send_template(meta_token, number["phone_number_id"], template.name, LANGUAGE,
                                          send_components(template, values, token, task["detail"]),
                                          phone=person["phone"])
        error = ""
    except MetaError as exc:
        wamid, error = None, str(exc)
    async with db.workspace(ws_id, None) as q:
        await _kept(q, chat["id"], wamid, kind="template", body=filled(template, values),
                    status="sent" if wamid else "failed", error=error, template=template.name)
        if wamid:
            await q.execute("UPDATE pipeline_tasks SET status = 'done', result = 'Sent on WhatsApp', done_at = now(),"
                            " last_error = '', wamid = %(w)s WHERE workspace_id = %(ws)s AND id = %(id)s",
                            id=task_id, w=str(wamid)[:200])
            if task["kind"] in BROCHURES:  # the clocks of the follow-up rules (pipeline_calls)
                # the resume asked for: Resume pending, from any list before it (P2, 29 Dec 2026)
                await q.execute("UPDATE pipeline_people SET brochure_sent_at = now(),"
                                " resume_asked_at = CASE WHEN %(asked)s THEN now() ELSE resume_asked_at END,"
                                " segment = CASE WHEN %(asked)s AND kind = 'student' AND segment = ANY(%(before)s)"
                                " THEN 'resume_pending' ELSE segment END"
                                " WHERE workspace_id = %(ws)s AND id = %(id)s", asked=task["kind"] == "ask_resume",
                                id=person["id"], before=list(BEFORE_RESUME))
            await q.execute("INSERT INTO pipeline_events (workspace_id, person_id, kind, summary) VALUES (%(ws)s, %(p)s,"
                            " 'whatsapp', %(s)s)", p=person["id"], s=SENT_LINE[task["kind"]] + ".")
            await pipeline.refresh_summary(q, person["id"])
            return f"{task['kind']} for {pipeline.mask(person['phone'])}: sent"
        tries = task["tries"] + 1
        if tries >= MAX_TRIES:
            await q.execute("UPDATE pipeline_tasks SET status = 'cancelled', tries = %(n)s, last_error = %(e)s,"
                            " result = %(r)s, done_at = now() WHERE workspace_id = %(ws)s AND id = %(id)s",
                            n=tries, e=error[:300], r=f"WhatsApp failed {tries} times: {error}"[:400], id=task_id)
            await pipeline._open_task(q, person["id"], pipeline.TaskPlan(
                "follow_up_phone", "WhatsApp failed: send the details another way", "team", now))
            await pipeline.refresh_summary(q, person["id"])
        else:
            await q.execute("UPDATE pipeline_tasks SET tries = %(n)s, last_error = %(e)s, due_at = %(d)s"
                            " WHERE workspace_id = %(ws)s AND id = %(id)s", n=tries, e=error[:300],
                            d=now + RETRY_AFTER, id=task_id)
    return f"{task['kind']} for {pipeline.mask(person['phone'])}: failed ({error[:120]})"


async def delivery_failed(q, wamid: str, why: str, now: datetime) -> str:
    """Meta accepted one of the Pipeline's messages, then its status webhook said it failed (in the webhook's
    workspace transaction, dashboard/whatsapp.py). Its to-do, done when Meta accepted it, becomes a failed try
    (migrations/0058): sent again after RETRY_AFTER, or after MAX_TRIES given to the team, as when Meta refuses
    it at once; the follow-up clocks it started are stopped. On 28 Dec 2026 the resume request to the owner's
    phone failed so with 131042 (no payment method on the WhatsApp account) and stayed "Sent on WhatsApp"."""
    task = await q.one("SELECT * FROM pipeline_tasks WHERE workspace_id = %(ws)s AND wamid = %(w)s AND status = 'done'"
                       " FOR UPDATE", w=wamid[:200])
    if task is None:
        return ""
    person = await q.one("SELECT * FROM pipeline_people WHERE workspace_id = %(ws)s AND id = %(id)s", id=task["person_id"])
    why = (why or "Meta said it failed")[:250]
    tries = task["tries"] + 1
    if task["kind"] in BROCHURES:  # it never arrived: no interest follow-up or resume chase from it
        await q.execute("UPDATE pipeline_people SET"
                        " brochure_sent_at = CASE WHEN brochure_sent_at = %(d)s THEN NULL ELSE brochure_sent_at END,"
                        " segment = CASE WHEN segment = 'resume_pending' AND resume_asked_at = %(d)s THEN 'interested'"
                        " ELSE segment END,"  # the request never arrived: not waiting for a resume yet
                        " resume_asked_at = CASE WHEN resume_asked_at = %(d)s THEN NULL ELSE resume_asked_at END"
                        " WHERE workspace_id = %(ws)s AND id = %(id)s", d=task["done_at"], id=task["person_id"])
    again = tries < MAX_TRIES and not await q.one(
        "SELECT 1 AS yes FROM pipeline_tasks WHERE workspace_id = %(ws)s AND person_id = %(p)s AND kind = %(k)s"
        " AND detail = %(x)s AND status = 'open'", p=task["person_id"], k=task["kind"], x=task["detail"])
    if again:
        await q.execute("UPDATE pipeline_tasks SET status = 'open', result = '', done_at = NULL, wamid = '',"
                        " tries = %(n)s, last_error = %(e)s, due_at = %(d)s WHERE workspace_id = %(ws)s AND id = %(id)s",
                        n=tries, e=why[:300], d=now + RETRY_AFTER, id=task["id"])
        line = f"WhatsApp didn't arrive ({why}); the AI tries again"
    else:
        await q.execute("UPDATE pipeline_tasks SET status = 'cancelled', tries = %(n)s, last_error = %(e)s,"
                        " result = %(r)s WHERE workspace_id = %(ws)s AND id = %(id)s",
                        n=tries, e=why[:300], r=f"WhatsApp failed {tries} times: {why}"[:400], id=task["id"])
        await pipeline._open_task(q, task["person_id"], pipeline.TaskPlan(
            "follow_up_phone", "WhatsApp failed: send the details another way", "team", now))
        line = f"WhatsApp didn't arrive ({why}); the team sends the details another way"
    await q.execute("INSERT INTO pipeline_events (workspace_id, person_id, kind, summary) VALUES (%(ws)s, %(p)s,"
                    " 'whatsapp', %(s)s)", p=task["person_id"], s=f"{line}."[:600])
    await pipeline.refresh_summary(q, task["person_id"])
    return f"{task['kind']} for {pipeline.mask(person['phone']) if person else '?'}: failed after sending ({why[:120]})"


async def send_once(db: Database, graph, secret: bytes, base_url: str, now: datetime | None = None) -> list[str]:
    now = now or datetime.now(timezone.utc)
    async with db.identity() as q:
        due = await q.all("SELECT * FROM pipeline_due_messages(%(now)s, %(n)s)", now=now, n=SEND_AT_ONCE)
    lines = []
    for row in due:
        try:
            line = await send_task(db, graph, secret, base_url, row["workspace_id"], row["task_id"], now)
            if line:
                lines.append(line)
        except Exception as exc:  # noqa: BLE001 - the others still go
            log.warning("pipeline whatsapp: a to-do not handled: %s: %s", type(exc).__name__, str(exc)[:200])
    return lines


# ------------------------------------------------------------------ what comes back


async def _reply(graph, meta_token: str, number: dict, chat: dict, q_db, ws_id, text: str = "",
                 document: tuple[str, str] | None = None) -> None:
    """A plain message (and the brochure PDF) inside the 24-hour window they just opened; kept in the chat."""
    to = {"phone": chat["phone"], "user_id": chat["user_id"]}
    if document:
        link, name = document
        try:
            wamid, err = await graph.send_document(meta_token, number["phone_number_id"], link, name, **to), ""
        except MetaError as exc:
            wamid, err = None, str(exc)
        async with q_db.workspace(ws_id, None) as q:
            await _kept(q, chat["id"], wamid, kind="document", body=name, status="sent" if wamid else "failed",
                        error=err, filename=name)
    if text:
        try:
            wamid, err = await graph.send_text(meta_token, number["phone_number_id"], text, **to), ""
        except MetaError as exc:
            wamid, err = None, str(exc)
        async with q_db.workspace(ws_id, None) as q:
            await _kept(q, chat["id"], wamid, kind="text", body=text, status="sent" if wamid else "failed", error=err)


async def handle_reply(db: Database, graph, secret: bytes, base_url: str, ws_id, message_id, now: datetime) -> str:
    """One message from someone on the lists: a YES / NO tap, or a file (their resume)."""
    async with db.workspace(ws_id, None) as q:
        m = await q.one("SELECT m.*, c.phone AS chat_phone FROM whatsapp_messages m JOIN whatsapp_chats c ON c.id = m.chat_id"
                        " WHERE m.workspace_id = %(ws)s AND m.id = %(id)s", id=message_id)
        chat = await q.one("SELECT * FROM whatsapp_chats WHERE workspace_id = %(ws)s AND id = %(id)s", id=m["chat_id"])
        person = await q.one("SELECT * FROM pipeline_people WHERE workspace_id = %(ws)s AND phone = %(p)s FOR UPDATE",
                             p=m["chat_phone"])
        number = await q.one("SELECT * FROM whatsapp_numbers WHERE workspace_id = %(ws)s AND id = %(id)s",
                             id=chat["number_id"])
        named = await business_name(q)
        token = await ensure_token(q)
    meta_token = unseal(secret, ws_id, number["token"]) if number and number["status"] == "connected" else None
    who = pipeline.mask(person["phone"])
    business = re.sub(r"[^\w -]", "", named).strip() or "Our"
    pid = person["id"]

    if m["kind"] in ("button", "interactive"):
        label = " ".join((m["body"] or "").split())[:60]
        lower = label.lower()
        segment, line, reply, doc, cancel_ai, no_contact, team = person["segment"], f"Replied on WhatsApp: {label}", "", None, False, False, None
        asked = False  # the reply asks for their resume: the resume reminder's clock (pipeline_calls)
        if lower == STUDENT_BROCHURE.yes.lower():  # the reply asks for the resume: Resume pending
            segment = pipeline.onward(segment, "resume_pending")
            line, reply, asked = f'Tapped "{STUDENT_BROCHURE.yes}" on WhatsApp.', AFTER_YES, True
            doc = (brochure_url(base_url, token, "students"), f"{business} brochure.pdf")
        elif lower == STUDENT_BROCHURE.no.lower():
            segment, line, reply, cancel_ai, no_contact = "not_interested", f'Tapped "{STUDENT_BROCHURE.no}" on WhatsApp.', AFTER_NO, True, True
        elif lower == COLLEGE_BROCHURE.yes.lower():
            segment = pipeline.onward(segment, "college_interested")
            line, reply = f'Tapped "{COLLEGE_BROCHURE.yes}" on WhatsApp.', AFTER_HOD_YES
            doc = (brochure_url(base_url, token, "colleges"), f"{business} college brochure.pdf")
            team = pipeline.TaskPlan("fix_meeting", "Asked on WhatsApp to be called: fix a meeting", "team", now)
        elif lower == COLLEGE_BROCHURE.no.lower():
            segment, line, reply, cancel_ai, no_contact = "college_not_interested", f'Tapped "{COLLEGE_BROCHURE.no}" on WhatsApp.', AFTER_HOD_NO, True, True
        async with db.workspace(ws_id, None) as q:
            await q.execute("INSERT INTO pipeline_events (workspace_id, person_id, kind, summary, wa_message_id)"
                            " VALUES (%(ws)s, %(p)s, 'whatsapp', %(s)s, %(m)s)", p=pid,
                            s=f"{line} Now: {pipeline.SEGMENTS[segment][0]}.", m=message_id)
            await q.execute("UPDATE pipeline_people SET segment = %(s)s, no_contact = no_contact OR %(nc)s,"
                            " resume_asked_at = CASE WHEN %(asked)s THEN now() ELSE resume_asked_at END,"
                            " updated_at = now() WHERE workspace_id = %(ws)s AND id = %(id)s",
                            s=segment, nc=no_contact, id=pid, asked=asked and segment == "resume_pending")
            if cancel_ai:
                await pipeline._cancel(q, pid, "Said no on WhatsApp", ai_only=True)
            if team:
                await pipeline._open_task(q, pid, team)
            await pipeline.refresh_summary(q, pid)
        if meta_token and (reply or doc):
            await _reply(graph, meta_token, number, chat, db, ws_id, reply, doc)
        return f"whatsapp reply from {who}: {label} -> {pipeline.SEGMENTS[segment][0]}"

    # a document or a photo: their resume
    data, mime, error = b"", (m["mime"] or "").split(";")[0].strip().lower(), ""
    if meta_token is None:
        error = "the WhatsApp number isn't connected"
    else:
        try:
            data, got = await graph.media(meta_token, m["media_id"])
            mime = (got or mime).split(";")[0].strip().lower()
        except MetaError as exc:
            error = str(exc)
    keep = not error and mime in RESUME_TYPES and 0 < len(data) <= MAX_FILE
    if not keep and not error:
        error = "over 10 MB" if len(data) > MAX_FILE else f"a {mime or 'file'} we don't keep"
    student = person["kind"] == "student"
    async with db.workspace(ws_id, None) as q:
        if keep:
            name = (m["filename"] or "").strip()[:150] or f"resume.{RESUME_TYPES[mime]}"
            await q.execute("INSERT INTO pipeline_files (workspace_id, kind, person_id, filename, mime, size_bytes, data)"
                            " VALUES (%(ws)s, %(k)s, %(p)s, %(f)s, %(m)s, %(n)s, %(d)s)",
                            k="resume" if student else "document", p=pid, f=name, m=mime, n=len(data), d=data)
            segment = person["segment"]
            if student:
                segment = pipeline.onward(segment, "resume_received")
            await q.execute("UPDATE pipeline_people SET segment = %(s)s, resume_at = %(at)s, resume_path = 'kept',"
                            " no_contact = CASE WHEN %(s)s = 'resume_received' THEN false ELSE no_contact END,"
                            " updated_at = now() WHERE workspace_id = %(ws)s AND id = %(id)s",
                            s=segment, at=m["at"], id=pid)
            await q.execute("INSERT INTO pipeline_events (workspace_id, person_id, kind, summary, wa_message_id)"
                            " VALUES (%(ws)s, %(p)s, 'resume', %(s)s, %(m)s)", p=pid, m=message_id,
                            s=f"Sent {'their resume' if student else 'a file'} on WhatsApp ({name}).")
            await pipeline._cancel(q, pid, "The resume came", kinds=("ask_resume",))
            await pipeline._open_task(q, pid, pipeline.TaskPlan(
                "review_resume" if student else "review_file", "Review the resume they sent" if student
                else "Look at the file they sent", "team", now))
        else:
            await q.execute("INSERT INTO pipeline_events (workspace_id, person_id, kind, summary, wa_message_id)"
                            " VALUES (%(ws)s, %(p)s, 'whatsapp', %(s)s, %(m)s)", p=pid, m=message_id,
                            s=f"Sent a file on WhatsApp that wasn't kept: {error}.")
        await pipeline.refresh_summary(q, pid)
    if meta_token:
        await _reply(graph, meta_token, number, chat, db, ws_id, AFTER_RESUME if keep else AFTER_BAD_FILE)
    return f"whatsapp file from {who}: {'kept' if keep else 'not kept (' + error + ')'}"


async def replies_once(db: Database, graph, secret: bytes, base_url: str, now: datetime | None = None) -> list[str]:
    now = now or datetime.now(timezone.utc)
    async with db.identity() as q:
        due = await q.all("SELECT * FROM pipeline_due_replies(%(n)s)", n=SEND_AT_ONCE)
    lines = []
    for row in due:
        try:
            lines.append(await handle_reply(db, graph, secret, base_url, row["workspace_id"], row["message_id"], now))
        except Exception as exc:  # noqa: BLE001
            log.warning("pipeline whatsapp: a reply not handled: %s: %s", type(exc).__name__, str(exc)[:200])
            try:  # handled once, even when it breaks: noted, so it isn't tried forever
                async with db.workspace(row["workspace_id"], None) as q:
                    m = await q.one("SELECT c.phone FROM whatsapp_messages m JOIN whatsapp_chats c ON c.id = m.chat_id"
                                    " WHERE m.workspace_id = %(ws)s AND m.id = %(id)s", id=row["message_id"])
                    p = await q.one("SELECT id FROM pipeline_people WHERE workspace_id = %(ws)s AND phone = %(p)s",
                                    p=m["phone"]) if m else None
                    if p:
                        await q.execute("INSERT INTO pipeline_events (workspace_id, person_id, kind, summary,"
                                        " wa_message_id) VALUES (%(ws)s, %(p)s, 'whatsapp', %(s)s, %(m)s)"
                                        " ON CONFLICT DO NOTHING", p=p["id"], m=row["message_id"],
                                        s="A WhatsApp message couldn't be handled: see the chat.")
            except Exception:  # noqa: BLE001
                pass
    return lines


# ------------------------------------------------------------------ the inbox (Pipeline redesign, phase 6, 27 Dec 2026)
# The chats of the people on the lists, in three columns: the list, the chat and the person. The team's messages go
# through whatsapp.team_reply (its 24-hour window, STOP and roles), and during the pilot only to a test number of
# someone who hasn't said no to WhatsApp or asked not to be contacted.

INBOX_SHOW = {"all": "All", "unread": "Unread", "needs_reply": "Needs reply", "interested": "Interested",
              "no": "Not interested"}
INTERESTED = ("interested", "resume_pending", "resume_received", "qualified", "enrolled", "college_interested",
              "requirement_identified", "meeting_proposed", "meeting_booked", "meeting_completed", "proposal",
              "partnership_confirmed")
SAID_NO = ("not_interested", "college_not_interested")
YES_LABELS = [t.yes.lower() for t in TEMPLATES if t.yes]
NO_LABELS = [t.no.lower() for t in TEMPLATES if t.no]
INBOX_LIMIT = 100

_INBOX = """
SELECT c.id, c.phone, c.name AS wa_name, c.last_at, c.last_text, c.unread, c.last_in_at, c.opted_out_at,
       c.ai_paused_until, c.paused_why, c.number_id, p.id AS person_id, p.name, p.kind, p.segment, p.college,
       p.no_contact, (c.opted_out_at IS NULL AND c.last_in_at IS NOT NULL
                      AND c.last_in_at > coalesce(o.at, '-infinity'::timestamptz)) AS needs_reply
FROM whatsapp_chats c
JOIN pipeline_people p ON p.workspace_id = %(ws)s AND p.phone = c.phone
LEFT JOIN LATERAL (SELECT max(m.at) AS at FROM whatsapp_messages m WHERE m.workspace_id = %(ws)s
                   AND m.chat_id = c.id AND m.direction = 'out') o ON true
WHERE c.workspace_id = %(ws)s
"""


def _inbox_where(show: str, search: str) -> tuple[str, dict]:
    where = {"all": "", "unread": " AND c.unread > 0", "interested": " AND p.segment = ANY(%(yes_seg)s)",
             "no": " AND p.segment = ANY(%(no_seg)s)",
             "needs_reply": " AND c.opted_out_at IS NULL AND c.last_in_at > coalesce(o.at, '-infinity'::timestamptz)"}[show]
    args = {"yes_seg": list(INTERESTED), "no_seg": list(SAID_NO)}
    search = " ".join(search.split())[:80]
    if search:
        digits = "".join(ch for ch in search if ch.isdigit())
        where += (" AND (p.name ILIKE %(like)s OR c.name ILIKE %(like)s OR p.college ILIKE %(like)s"
                  + (" OR c.phone LIKE %(digits)s" if len(digits) >= 4 else "") + ")")
        args |= {"like": "%" + search.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%",
                 "digits": f"%{digits[-10:]}%"}
    return where, args


async def inbox(db: Database, session: Session, *, show: str = "", search: str = "", opened: str = "",
                now: datetime | None = None) -> dict:
    """The list of chats (filtered, searched), the four cards and the chat opened (read by opening it)."""
    now = now or datetime.now(timezone.utc)
    show = show if show in INBOX_SHOW else "all"
    where, args = _inbox_where(show, search)
    week = now - timedelta(days=7)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        ws = await pipeline._on(q)
        tz = ZoneInfo(ws["timezone"] or "Asia/Kolkata")
        chats = await q.all(_INBOX + where + " ORDER BY c.last_at DESC LIMIT %(n)s", **args, n=INBOX_LIMIT)
        counts = await q.one(
            "SELECT count(*) AS all, count(*) FILTER (WHERE x.unread > 0) AS unread,"
            " count(*) FILTER (WHERE x.needs_reply) AS needs_reply,"
            " count(*) FILTER (WHERE x.segment = ANY(%(yes_seg)s)) AS interested,"
            " count(*) FILTER (WHERE x.segment = ANY(%(no_seg)s)) AS no FROM (" + _INBOX + ") x",
            yes_seg=list(INTERESTED), no_seg=list(SAID_NO))
        kpi = await q.one(
            "SELECT count(*) FILTER (WHERE m.direction = 'out' AND m.at >= %(week)s AND m.status <> 'failed') AS sent,"
            " count(*) FILTER (WHERE m.direction = 'out' AND m.at >= %(today)s AND m.status <> 'failed') AS sent_today,"
            " count(DISTINCT m.chat_id) FILTER (WHERE m.direction = 'out' AND m.at >= %(week)s) AS messaged,"
            " count(DISTINCT m.chat_id) FILTER (WHERE m.direction = 'in' AND m.at >= %(week)s) AS replied,"
            " count(DISTINCT m.chat_id) FILTER (WHERE m.direction = 'in' AND m.kind IN ('button', 'interactive')"
            "   AND lower(btrim(m.body)) = ANY(%(yes)s)) AS yes,"
            " count(DISTINCT m.chat_id) FILTER (WHERE m.direction = 'in' AND m.kind IN ('button', 'interactive')"
            "   AND lower(btrim(m.body)) = ANY(%(no)s)) AS no"
            " FROM whatsapp_messages m JOIN whatsapp_chats c ON c.workspace_id = %(ws)s AND c.id = m.chat_id"
            " JOIN pipeline_people p ON p.workspace_id = %(ws)s AND p.phone = c.phone WHERE m.workspace_id = %(ws)s",
            week=week, today=datetime.combine(now.astimezone(tz).date(), time(0), tz), yes=YES_LABELS, no=NO_LABELS)
        kpi["resumes"] = (await q.one("SELECT count(*) AS n FROM pipeline_people WHERE workspace_id = %(ws)s"
                                      " AND resume_at IS NOT NULL"))["n"]
        cid = pipeline._uuid(opened) if opened else None
        mine = await q.one(_INBOX + " AND c.id = %(id)s", id=cid) if cid else None
    kpi["reply_pct"] = round(100 * kpi["replied"] / kpi["messaged"]) if kpi["messaged"] else 0
    for c in chats:
        c["who"] = c["name"] or c["wa_name"] or pipeline.mask(c["phone"])
        c["segment_label"] = pipeline._label(c["segment"])
    found = None
    if mine is not None:  # a chat of someone on the lists; anything else opens nothing
        found = await whatsapp.chat_view(db, session, str(mine["id"]))
        person = await pipeline.person(db, session, str(mine["person_id"])) if found else None
        if found and person:
            ids = [m["id"] for m in found["messages"]]
            async with db.workspace(session.workspace_id, session.user_id) as q:
                kept = {r["wa_message_id"]: r["kind"] for r in await q.all(
                    "SELECT wa_message_id, kind FROM pipeline_events WHERE workspace_id = %(ws)s"
                    " AND wa_message_id = ANY(%(ids)s)", ids=ids)} if ids else {}
            for m in found["messages"]:
                m["kept"] = kept.get(m["id"]) == "resume"
                m["tap"] = m["direction"] == "in" and m["kind"] in ("button", "interactive")
                low = (m["body"] or "").strip().lower()
                m["tap_tone"] = "ok" if low in YES_LABELS else "no" if low in NO_LABELS else "info"
            # the chat and its messages over the person page's short ones
            found = {**person, **found, "who": mine["name"] or mine["wa_name"] or pipeline.mask(mine["phone"]),
                     "row": mine, "send_block": _send_block(person["person"], ws, found["chat"], now)}
        else:
            found = None
    for c in chats:
        if found and c["id"] == found["row"]["id"]:
            c["unread"] = 0
    return {"chats": chats, "show": show, "shows": INBOX_SHOW, "counts": counts, "search": search, "kpi": kpi,
            "opened": found, "tz": tz, "can_reply": session.can(*whatsapp.CAN_REPLY)}


def _send_block(person: dict, ws: dict, chat: dict, now: datetime) -> str:
    """Why the team can't write in this chat now ("" when it can)."""
    if person["no_contact"]:
        return "They asked not to be contacted, so nothing is sent to them."
    if person["whatsapp_ok"] is False:
        return "They said no to WhatsApp on the call, so nothing is sent to them."
    if chat.get("opted_out_at"):
        return "They sent STOP. Nothing is sent to them until they send START."
    if person["phone"] not in (ws["pilot_numbers"] or []):
        return "During the pilot, messages go only to the test numbers."
    if not whatsapp.window_open(chat, now):
        return ("WhatsApp lets you write only within 24 hours of their last message. "
                "The AI's approved messages still go out by the rules; or call them.")
    return ""


async def team_message(db: Database, graph, secret: bytes, session: Session, chat_id: str, text: str,
                       ip: str | None, now: datetime | None = None) -> str:
    """The team's message in a chat from the Pipeline's WhatsApp page: the pilot's checks, then
    whatsapp.team_reply (which sends it, keeps the AI out a while and logs it). "" when sent, else why not."""
    now = now or datetime.now(timezone.utc)
    if not session.can(*whatsapp.CAN_REPLY):
        return "Only the workspace's owner or a manager can write here."
    async with db.workspace(session.workspace_id, session.user_id) as q:
        ws = await pipeline._on(q)
        cid = pipeline._uuid(chat_id)
        row = await q.one("SELECT c.*, p.no_contact, p.whatsapp_ok, p.phone AS person_phone FROM whatsapp_chats c"
                          " JOIN pipeline_people p ON p.workspace_id = %(ws)s AND p.phone = c.phone"
                          " WHERE c.workspace_id = %(ws)s AND c.id = %(id)s", id=cid) if cid else None
    if row is None:
        return "That chat isn't with someone on your lists."
    blocked = _send_block({"no_contact": row["no_contact"], "whatsapp_ok": row["whatsapp_ok"],
                           "phone": row["person_phone"]}, ws, row, now)
    if blocked:
        return blocked
    return await whatsapp.team_reply(db, graph, secret, session, str(row["id"]), text, ip, now)
