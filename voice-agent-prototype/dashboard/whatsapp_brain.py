"""The AI side of WhatsApp chats (W2b): the worker that replies, hears voice notes and notes the lead.

    brain = make_brain(settings)                  # WHATSAPP_AI: fake (rules, no request) or sarvam (paid)
    done = await reply_once(db, graph, brain, secret)    # every REPLY_EVERY_S, in the dashboard
    done = await leads_once(db, brain)

A chat is due a reply REPLY_WAIT_S after the customer's last message (dashboard/whatsapp.py); the worker
claims it (whatsapp_claim, migrations/0038) and, unless one of these holds, answers it:
  - the number is disconnected, or its AI replies are off, or no live employee is on it;
  - the customer's number is on the list the AI doesn't answer (Settings; dashboard/ai_skip.py), which
    also keeps the chat from becoming a lead;
  - the chat is paused: the team took it, replied from the dashboard or the WhatsApp Business app, or the
    AI handed it over (ai_paused_until);
  - it is past WhatsApp's 24 hours since the customer's last message;
  - the AI already sent CHAT_HOURLY_CAP replies in this chat in the last hour (the chat is then paused for
    an hour: a loop with another bot, or someone flooding it), or WORKSPACE_DAILY_CAP in the workspace today.
They opted out (STOP): one reply says so, and nothing after it.

The reply: the employee's published prompt, with its phone "# Style" swapped for CHAT_STYLE and a note that
this is a chat, its facts (the same ones a caller hears, given the same way), the free times when it books
(voice_agent/booking.py, from the Google Calendar the phone uses), the time now, and the chat so far
(HISTORY_MESSAGES at most). Voice notes are heard first (Sarvam's speech-to-text, 30 s at most a note); a
photo or document is shown to the model as "[sent a photo]" with its caption. Before the model is asked,
the customer's message is marked read and "typing..." shows (Meta's typing indicator).

The AI says "[TEAM]" at the end of a reply when the customer wants a person, is upset, or needs what it
can't do: the marker is taken off, the chat goes to the team (paused until handed back), and we are told.

The lead: LEAD_AFTER_S after the customer goes quiet, the whole chat goes to the same one request that notes
a phone call's lead (voice_agent/details.py), and the lead is kept with the chat (leads.wa_chat_id): their
details, the outcome, a callback or visit time they agreed to, a summary for the chat list. A lead the team
marked done is left alone. Asking not to be contacted puts their number on the do-not-call list.

Nothing here charges credits: what AI chat replies cost a business is still to be settled.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import httpx

from dashboard import ai_skip, whatsapp
from dashboard.compose import SECTION
from dashboard.db import Database
from dashboard.whatsapp_api import MetaError, unseal
from voice_agent import details as lead_details
from voice_agent import language as speech_language
from voice_agent.booking import read_diary
from voice_agent.details import Detail
from voice_agent.employee_db import fact_from_row
from voice_agent.facts import FactStore

log = logging.getLogger(__name__)

REPLY_EVERY_S = 1.0
LEADS_EVERY_S = 30.0
CLAIM_AT_ONCE = 5
HISTORY_MESSAGES = 30
HISTORY_CHARS = 8000
MAX_REPLY_CHARS = 1500
CHAT_HOURLY_CAP = 20
WORKSPACE_DAILY_CAP = 500
RETRY_FOR = timedelta(minutes=3)  # a reply that failed is tried again every RETRY_EVERY until then
RETRY_EVERY = timedelta(seconds=30)
REPLY_MAX_TOKENS = 700
CHAT_TEMPERATURE = 0.3  # the chat model's temperature (SarvamBrain); the Runtime tab reports it
TEAM_MARK = re.compile(r"\s*\[\s*TEAM\s*\]\s*", re.I)
IST = ZoneInfo("Asia/Kolkata")
SARVAM_STT_URL = "https://api.sarvam.ai/speech-to-text"
STT_MODEL = "saaras:v4"
MODES = ("fake", "sarvam")

CHAT_NOTE = (
    "This conversation is a WhatsApp chat, not a phone call. Wherever the sections below speak of a call, a "
    "caller, speaking, hearing or a callback, read it as this chat, the customer, writing and reading, or the "
    "team getting back to them. The customer reads your words; nothing is spoken.")

CHAT_STYLE = """# Style
- Write like a helpful person from the business on WhatsApp: warm, plain and short. Usually 1 to 3 short
  sentences; a short list only when they ask for several things.
- Language: English is the default. When the customer writes in Telugu, Tamil or Hindi, reply in that
  language and write it the way they do: in its own script if they use it, in English letters if they use
  those ("naku price enti" is Telugu, "enna vilai" is Tamil, "kitna hai" is Hindi, not English). Keep to
  their language until they clearly write in another one; a short "ok" or a number does not change it. For
  any other language, reply in English and say once that you can help in English, Telugu, Tamil or Hindi.
- Never say which language you are replying in, or why. Just reply.
- Keep names, numbers, prices, dates and times exactly as given, whatever the language.
- Ask one question at a time, and only when you need the answer.
- Plain text only: no headings, tables or links you were not given. *Bold* a key word at most.
- No emojis unless the customer uses them, and then one at most.
- If they ask whether you are a bot or an AI, say yes, you are the business's AI assistant, and carry on.
- Never ask for or accept card numbers, OTPs, passwords or bank details. Say the team will help with payments.
- If they want to talk to a person, are upset or complaining, or need something you can't do here, say
  someone from the team will reply in this chat soon, and end your message with [TEAM] (they won't see it)."""


class BrainError(RuntimeError):
    pass


# ------------------------------------------------------------------ the model and the ears


class FakeBrain:
    """Fixed rules, no request anywhere: a laptop and the tests. Replies say they are a test."""
    mode = "fake"

    def __init__(self) -> None:
        self.asked: list[list[dict]] = []
        self.heard: list[tuple[int, str]] = []
        self.fail_next = 0

    async def reply(self, messages: list[dict]) -> str:
        self.asked.append(messages)
        if self.fail_next:
            self.fail_next -= 1
            raise BrainError("the stand-in model was told to fail")
        last = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "").split("\n")[-1]
        if re.search(r"\b(person|human|manager|owner|complain)", last, re.I):
            return "Sure, someone from our team will reply here soon. [TEAM]"
        return f"Thanks for your message! (A test reply: {last[:80]})"

    async def complete(self, messages, *, max_tokens=None, temperature=None, purpose="details") -> str:
        """The lead request (voice_agent/details.py): a name if they wrote "my name is ...", nothing else."""
        text = messages[-1]["content"] if messages else ""
        name = re.search(r"my name is ([A-Za-z]+)", text, re.I)
        return ('{"name": %s, "summary": "Chatted on WhatsApp.", "outcome": "just_asking"}'
                % (f'"{name.group(1)}"' if name else "null"))

    async def transcribe(self, data: bytes, mime: str) -> str:
        self.heard.append((len(data), mime))
        return "(the words of a voice note: test)"


class SarvamBrain:
    """Sarvam's chat model (the dashboard's SARVAM_API_KEY, the phone agent's model) and its speech-to-text.
    Every request is paid."""
    mode = "sarvam"

    def __init__(self, api_key: str, model: str = "", transport: httpx.AsyncBaseTransport | None = None) -> None:
        from voice_agent.llm import DEFAULT_MODELS, SarvamLLM  # only when it is on
        self.api_key = api_key
        self.llm = SarvamLLM(api_key, model=model or DEFAULT_MODELS["sarvam"], temperature=CHAT_TEMPERATURE,
                             max_tokens=REPLY_MAX_TOKENS)
        self._transport = transport

    async def reply(self, messages: list[dict]) -> str:
        try:
            return await asyncio.wait_for(self.llm.complete(messages, max_tokens=REPLY_MAX_TOKENS, purpose="whatsapp"), 45)
        except Exception as exc:  # noqa: BLE001 - said as one error
            raise BrainError(f"{type(exc).__name__}: {str(exc)[:160]}") from None

    async def complete(self, messages, **kwargs) -> str:
        return await self.llm.complete(messages, **kwargs)

    async def transcribe(self, data: bytes, mime: str) -> str:
        """REST speech-to-text (docs.sarvam.ai, read 15 Dec 2026): ogg/opus taken as it is, 30 s at most."""
        name = "voice.ogg" if "ogg" in (mime or "") or "opus" in (mime or "") else "voice.audio"
        try:
            async with httpx.AsyncClient(timeout=60, transport=self._transport) as client:
                response = await client.post(SARVAM_STT_URL, headers={"api-subscription-key": self.api_key},
                                             data={"model": STT_MODEL, "mode": "transcribe"},
                                             files={"file": (name, data, (mime or "audio/ogg").split(";")[0])})
        except httpx.HTTPError as exc:
            raise BrainError(f"Sarvam could not be reached: {type(exc).__name__}") from None
        if response.status_code != 200:
            raise BrainError(f"Sarvam would not transcribe it (HTTP {response.status_code})")
        try:
            return str(response.json().get("transcript") or "").strip()[:4000]
        except ValueError:
            raise BrainError("Sarvam's answer was not JSON") from None


def describe(settings) -> dict:
    """What make_brain(settings) will use, for the Runtime tab: from the same constants it is built with (a test
    builds the real brain and compares). No key, no address."""
    if settings.whatsapp_ai == "sarvam":
        from voice_agent.llm import DEFAULT_MODELS
        return {"mode": "sarvam", "provider": "sarvam", "model": settings.assistant_model or DEFAULT_MODELS["sarvam"],
                "model_set": bool(settings.assistant_model), "temperature": CHAT_TEMPERATURE,
                "max_tokens": REPLY_MAX_TOKENS}
    return {"mode": "fake"}


def make_brain(settings):
    if settings.whatsapp_ai == "sarvam":
        return SarvamBrain(settings.sarvam_api_key, settings.assistant_model)
    return FakeBrain()


# ------------------------------------------------------------------ the prompt


def chat_prompt(system_prompt: str) -> str:
    """The employee's prompt for a chat: its "# Style" (how to sound on the phone) swapped for CHAT_STYLE,
    or CHAT_STYLE added where the prompt has none; CHAT_NOTE first."""
    parts = SECTION.split(system_prompt or "")
    if len(parts) > 1:
        head, out, found = parts[0].strip(), [], False
        for i in range(1, len(parts) - 1, 2):
            if parts[i] == "Style":
                out.append(CHAT_STYLE)
                found = True
            else:
                out.append(f"# {parts[i]}\n{parts[i + 1].strip()}")
        if not found:
            out.insert(1 if out else 0, CHAT_STYLE)
        body = "\n\n".join(([head] if head else []) + out)
    else:
        body = f"{(system_prompt or '').strip()}\n\n{CHAT_STYLE}"
    return f"{CHAT_NOTE}\n\n{body}".strip()


# The scripts a chat can be written in: (language, first and last character of its Unicode block).
# Kannada and Malayalam are recognised but not answered in until they are added to ANSWERED.
SCRIPTS = (("Telugu", 0x0C00, 0x0C7F), ("Tamil", 0x0B80, 0x0BFF), ("Hindi", 0x0900, 0x097F),
           ("Kannada", 0x0C80, 0x0CFF), ("Malayalam", 0x0D00, 0x0D7F))
ANSWERED = ("Telugu", "Tamil", "Hindi")

# Everyday words of each answered language as people type them in English letters on WhatsApp. None is an
# English word. Telugu adds to the phone agent's list (voice_agent/language.py ROMANISED["te"]), which is
# left as it is. NATIVE REVIEW NEEDED.
ROMANISED = {
    "Telugu": speech_language.ROMANISED["te"] | frozenset((
        "unnava", "unnavu", "unnara", "unnaru", "matladagalava", "matladagalara", "matladagalathava",
        "matladatava", "matladandi", "telugulo", "dhini", "deeni", "dheeni", "dani", "valla", "upayogam",
        "peru", "emi", "emaina", "cheyali", "cheyyali", "kavala", "istara", "istaru", "ivvagalara", "ekkuva",
        "takkuva", "dabbulu", "dhara", "dhanyavadalu", "namaskaram", "chudandi", "cheppagalara", "evaru")),
    "Tamil": frozenset((
        "enna", "epdi", "eppadi", "irukku", "irukka", "irukkinga", "venum", "vendum", "venam", "illa", "illai",
        "aama", "aamaa", "naan", "enakku", "unga", "ungal", "ungalukku", "sollunga", "solunga", "sollu",
        "theriyuma", "theriyum", "theriyadhu", "pannunga", "panna", "pannalama", "evlo", "evvalavu", "enga",
        "inga", "anga", "nalla", "romba", "konjam", "seri", "vanakkam", "nandri", "tamil", "tamizh", "tamila",
        "tamilla", "pesunga", "pesuveengala", "pesalama", "kitta", "vilai", "peyar", "eppo", "ippo", "naalai")),
    "Hindi": frozenset((
        "kya", "hai", "hain", "haan", "nahi", "nahin", "mujhe", "muje", "aap", "aapka", "aapki", "apka", "apki",
        "kaise", "kaisa", "kitna", "kitne", "kitni", "kab", "kahan", "kyun", "kyu", "chahiye", "batao",
        "bataiye", "bataye", "boliye", "bolo", "baat", "karo", "kijiye", "karna", "karenge", "mera", "meri",
        "hum", "humko", "hamara", "theek", "thik", "accha", "acha", "achha", "ji", "abhi", "aaj", "sakte",
        "sakta", "sakti", "hindi", "mein", "naam", "dhanyavad", "shukriya", "namaste", "kal", "wala", "wali")),
}
ROMANISED_SHARE = 0.25  # this share of a message's words in one list makes it that language


def script_of(text: str) -> str:
    """The language whose script most of the letters of the text are in, "" for English letters or none."""
    counts: dict[str, int] = {}
    for ch in text or "":
        code = ord(ch)
        for name, lo, hi in SCRIPTS:
            if lo <= code <= hi:
                counts[name] = counts.get(name, 0) + 1
                break
    return max(counts, key=counts.get) if counts else ""


def message_language(text: str) -> tuple[str, bool]:
    """(language, whether in English letters) for one customer message: ("Telugu", False) for Telugu script,
    ("Telugu", True) for Telugu in English letters, ("English", True) for an English sentence, ("", True)
    when it can't be told (a short "ok", a number, an emoji)."""
    script = script_of(text)
    if script:
        return script, False
    words = [w.strip(".,!?;:'\"()-").lower() for w in (text or "").split()]
    words = [w for w in words if any(c.isalpha() for c in w)]
    if not words:
        return "", True
    shares = {lang: sum(w in known for w in words) / len(words) for lang, known in ROMANISED.items()}
    best = max(shares, key=shares.get)
    if shares[best] >= ROMANISED_SHARE:
        return best, True
    return ("English", True) if len(words) >= 3 else ("", True)


def chat_language(texts: list[str]) -> tuple[str, bool]:
    """The language the chat is in: that of the customer's latest message that can be told, ("English", True)
    when none can."""
    for text in reversed(texts):
        lang, latin = message_language(text)
        if lang:
            return lang, latin
    return "English", True


def language_note(texts: list[str]) -> str:
    """A line for the model, from the customer's messages (oldest first), on which language and letters to
    reply in."""
    lang, latin = chat_language(texts)
    tail = " Never say which language you are replying in, or why."
    if lang == "English":
        return "The customer is writing in English. Reply in English." + tail
    if lang not in ANSWERED:
        return (f"The customer is writing in {lang}. Reply in English, kindly, and say once that for now you can "
                "help in English, Telugu, Tamil or Hindi." + tail)
    if latin:
        return (f"The customer is writing {lang} in English letters. Reply in {lang}, written in English letters "
                f"the way they write it: not in {lang} script, and not in English. Keep names, numbers, prices "
                "and times as given." + tail)
    return (f"The customer is writing in {lang} script. Reply in {lang}, in {lang} script. Keep names, numbers, "
            "prices and times as given." + tail)


def as_line(m: dict) -> str:
    """A message as the model reads it."""
    body = (m.get("body") or "").strip()
    kind = m.get("kind")
    if kind == "text":
        return body
    if kind == "audio":
        heard = (m.get("transcript") or "").strip()
        return f"[voice note] {heard}" if heard else "[sent a voice note that could not be heard]"
    label = {"image": "a photo", "document": "a document", "video": "a video", "location": "a location",
             "contacts": "a contact card", "sticker": "a sticker"}.get(kind, f"a {kind} message")
    return f"[sent {label}{': ' + body if body else ''}]"


def history_messages(rows: list[dict]) -> list[dict]:
    """The chat so far as user and assistant turns (the team's and the business app's words count as the
    business's), newest kept when it is long; turns from one side joined."""
    turns: list[dict] = []
    for m in rows:
        if m.get("status") == "failed" or m.get("kind") == "reaction":
            continue
        role = "user" if m["direction"] == "in" else "assistant"
        line = as_line(m)
        if not line:
            continue
        if m["author"] in ("team", "business_app"):
            line = f"(from the team) {line}"
        if turns and turns[-1]["role"] == role:
            turns[-1]["content"] += "\n" + line
        else:
            turns.append({"role": role, "content": line})
    total, kept = 0, []
    for turn in reversed(turns):
        total += len(turn["content"])
        if kept and total > HISTORY_CHARS:
            break
        kept.append(turn)
    kept.reverse()
    while kept and kept[0]["role"] != "user":
        kept.pop(0)
    return kept


def build_messages(version: dict, facts: list, rows: list[dict], now: datetime, booking: str = "") -> list[dict]:
    s = version["settings"]
    store = FactStore.from_facts(facts, employee=s.get("business", ""), only_facts=True)
    history = history_messages(rows)
    question = next((t["content"] for t in reversed(history) if t["role"] == "user"), "")
    notes = [chat_prompt(version["system_prompt"]), store.prompt(store.given(question))]
    if booking:
        notes.append(booking)
    said = [as_line(m) for m in rows if m.get("direction") == "in" and m.get("author") == "customer"
            and m.get("kind") in ("text", "audio") and m.get("status") != "failed"]
    notes.append(language_note(said[-10:]))
    local = now.astimezone(IST)
    notes.append(f"Now: {local:%A %d %B %Y}, {local:%I:%M %p} India time.")
    return [{"role": "system", "content": "\n\n".join(n for n in notes if n)}, *history]


def clean_reply(text: str) -> tuple[str, bool]:
    """(the reply as sent, whether it hands the chat to the team)."""
    text = (text or "").strip()
    handoff = bool(TEAM_MARK.search(text))
    text = TEAM_MARK.sub(" ", text).strip()
    text = re.sub(r"^\s*#+\s*", "", text, flags=re.M)  # no markdown headings in WhatsApp
    if len(text) > MAX_REPLY_CHARS:
        cut = text[:MAX_REPLY_CHARS]
        end = max(cut.rfind(". "), cut.rfind("? "), cut.rfind("! "), cut.rfind("\n"))
        text = cut[:end + 1].strip() if end > MAX_REPLY_CHARS // 2 else cut.strip()
    return text, handoff


# ------------------------------------------------------------------ replying


async def _release(db: Database, ws, chat_id, due_at, *, retry_at: datetime | None = None) -> None:
    """Lets the chat go: its reply no longer due (unless a newer message made it due again), or due again
    at `retry_at`."""
    async with db.workspace(ws, None) as q:
        await q.execute(
            "UPDATE whatsapp_chats SET claimed_at = NULL,"
            " reply_due_at = CASE WHEN reply_due_at IS DISTINCT FROM %(due)s THEN reply_due_at ELSE %(retry)s END"
            " WHERE workspace_id = %(ws)s AND id = %(id)s", id=chat_id, due=due_at, retry=retry_at)


async def _live_version(q, employee_id) -> tuple[dict | None, list]:
    if employee_id is None:
        return None, []
    version = await q.one(
        "SELECT v.settings, v.system_prompt, v.fact_ids FROM employees e JOIN employee_versions v"
        " ON v.workspace_id = e.workspace_id AND v.id = e.live_version_id"
        " WHERE e.workspace_id = %(ws)s AND e.id = %(id)s AND e.status = 'live'", id=employee_id)
    if version is None:
        return None, []
    rows = await q.all("SELECT f.* FROM unnest(%(ids)s::uuid[]) WITH ORDINALITY AS v(id, n) JOIN facts f ON f.id = v.id"
                       " WHERE f.workspace_id = %(ws)s ORDER BY v.n", ids=list(version["fact_ids"] or []))
    return version, [fact_from_row(r) for r in rows]


async def _send(db: Database, graph, ws, chat: dict, number: dict, token: str, text: str, now: datetime) -> str:
    """Sends the AI's message and keeps it; "" when sent, else why not."""
    refused = False
    now = datetime.now(timezone.utc)  # kept as sent now, whatever moment the worker was looking at
    try:
        wamid = await graph.send_text(token, number["phone_number_id"], text, phone=chat["phone"], user_id=chat["user_id"])
        status, error = "sent", ""
    except MetaError as exc:
        wamid, status, error, refused = None, "failed", str(exc), exc.token_refused
    async with db.workspace(ws, None) as q:
        await whatsapp._add(q, chat["id"], wamid=wamid, direction="out", author="ai", kind="text", body=text,
                            status=status, at=now, error=error)
        if status == "sent":
            await q.execute("UPDATE whatsapp_chats SET last_at = greatest(last_at, %(now)s), last_text = %(line)s, unread = 0"
                            " WHERE workspace_id = %(ws)s AND id = %(id)s", now=now, line=whatsapp.short("text", text),
                            id=chat["id"])
        elif refused:  # shown on the WhatsApp page: the owner connects it again
            await q.execute("UPDATE whatsapp_numbers SET status_note = %(n)s WHERE workspace_id = %(ws)s AND id = %(id)s",
                            n="Meta refused our access to this number. Connect it again.", id=number["id"])
    return error


async def _hear(db: Database, graph, brain, ws, token: str, rows: list[dict]) -> None:
    """Voice notes not yet heard: fetched from Meta and transcribed; "" kept when it can't be."""
    for m in rows:
        if m["kind"] != "audio" or m["direction"] != "in" or m["transcript"] is not None or m["history"]:
            continue
        words, error = "", ""
        try:
            data, mime = await graph.media(token, m["media_id"])
            words = await brain.transcribe(data, mime or m["mime"])
        except (MetaError, BrainError) as exc:
            error = str(exc)
            log.warning("whatsapp: a voice note was not heard: %s", exc)
        m["transcript"] = words
        async with db.workspace(ws, None) as q:
            await q.execute("UPDATE whatsapp_messages SET transcript = %(t)s, error = %(e)s WHERE workspace_id = %(ws)s"
                            " AND id = %(id)s", t=words[:4096], e=error[:300], id=m["id"])


async def reply_chat(db: Database, graph, brain, secret: bytes, ws, chat_id, due_at, now: datetime,
                     alert=None) -> str:
    """Answers one claimed chat; returns what happened, for the log."""
    async with db.workspace(ws, None) as q:
        chat = await q.one("SELECT * FROM whatsapp_chats WHERE workspace_id = %(ws)s AND id = %(id)s", id=chat_id)
        number = await q.one("SELECT * FROM whatsapp_numbers WHERE workspace_id = %(ws)s AND id = %(id)s",
                             id=chat["number_id"]) if chat else None
        rows = await q.all(
            "SELECT * FROM (SELECT * FROM whatsapp_messages WHERE workspace_id = %(ws)s AND chat_id = %(id)s"
            " ORDER BY at DESC, created_at DESC LIMIT %(n)s) t ORDER BY at, created_at", id=chat_id, n=HISTORY_MESSAGES)
        version, facts = await _live_version(q, number["employee_id"]) if number else (None, [])
        skipped = await ai_skip.skips(q, chat["phone"]) if chat else False
        sent_hour = (await q.one("SELECT count(*) AS n FROM whatsapp_messages WHERE workspace_id = %(ws)s AND chat_id = %(id)s"
                                 " AND author = 'ai' AND at > %(since)s", id=chat_id, since=now - timedelta(hours=1)))["n"]
        sent_today = (await q.one("SELECT count(*) AS n FROM whatsapp_messages WHERE workspace_id = %(ws)s AND author = 'ai'"
                                  " AND at >= %(day)s", day=now.astimezone(IST).replace(hour=0, minute=0, second=0,
                                                                                         microsecond=0)))["n"]
        diary_note = ""
        if version is not None:  # the free times, when the employee books
            try:
                diary, _why = await read_diary(q.conn, ws, number["employee_id"], now.astimezone(IST))
                diary_note = diary.note(now.astimezone(IST)) if diary else ""
            except Exception as exc:  # noqa: BLE001 - no times offered, the reply still goes
                log.info("whatsapp: no booking times: %s", type(exc).__name__)
    if chat is None or number is None:
        return "gone"
    if number["status"] != "connected":
        return "number disconnected: not replied"
    token = unseal(secret, ws, number["token"])
    if not token:
        return "the number's token can't be read: not replied"
    last_in = next((m for m in reversed(rows) if m["direction"] == "in" and not m["history"]), None)
    if last_in is None:
        return "nothing to reply to"
    if chat["opted_out_at"]:
        answered = any(m["direction"] == "out" and m["author"] == "ai" and m["at"] >= chat["opted_out_at"] for m in rows)
        if whatsapp.is_stop(last_in["body"]) and not answered and whatsapp.window_open(chat, now):
            error = await _send(db, graph, ws, chat, number, token, whatsapp.OPTED_OUT_TEXT, now)
            return "opted out: told them" + (f" (not sent: {error})" if error else "")
        return "opted out: not replied"
    if not number["ai_on"]:
        return "AI replies off: left for the team"
    if skipped:
        return "on the list the AI doesn't answer: left for the team"
    if whatsapp.paused(chat, now):
        return f"paused ({chat['paused_why'] or 'team'}): left for the team"
    if not whatsapp.window_open(chat, now):
        return "past 24 hours: not replied"
    if version is None:
        return "no live employee on the number: not replied"
    if sent_hour >= CHAT_HOURLY_CAP:
        async with db.workspace(ws, None) as q:
            await q.execute("UPDATE whatsapp_chats SET ai_paused_until = %(until)s, paused_why = 'limit'"
                            " WHERE workspace_id = %(ws)s AND id = %(id)s", until=now + timedelta(hours=1), id=chat_id)
        if alert is not None:
            await alert(f"a WhatsApp chat got {sent_hour} AI replies in an hour; the AI stopped there for an hour")
        return f"{sent_hour} replies in the last hour: paused an hour"
    if sent_today >= WORKSPACE_DAILY_CAP:
        if alert is not None:
            await alert(f"a workspace reached {WORKSPACE_DAILY_CAP} AI WhatsApp replies today; no more until midnight")
        return "the workspace's daily replies used: not replied"
    try:
        await graph.mark_read(token, number["phone_number_id"], last_in["wamid"])
    except MetaError as exc:  # blue ticks are nice, not needed
        log.info("whatsapp: not marked read: %s", exc)
    await _hear(db, graph, brain, ws, token, rows)
    messages = build_messages(version, facts, rows, now, diary_note)
    try:
        text, handoff = clean_reply(await brain.reply(messages))
    except BrainError as exc:
        log.warning("whatsapp: no reply written: %s", exc)
        if last_in["at"] > now - RETRY_FOR:
            return f"RETRY: the model failed ({exc})"
        if alert is not None:
            await alert(f"a WhatsApp customer got no reply: the model kept failing ({exc})")
        return f"the model failed ({exc}): given up"
    if not text:
        text = "Thanks for your message. Someone from our team will reply here soon."
        handoff = True
    error = await _send(db, graph, ws, chat, number, token, text, now)
    if handoff:
        async with db.workspace(ws, None) as q:
            await q.execute("UPDATE whatsapp_chats SET ai_paused_until = %(f)s, paused_why = 'handoff'"
                            " WHERE workspace_id = %(ws)s AND id = %(id)s", f=whatsapp.FOREVER, id=chat_id)
        if alert is not None:
            await alert("a WhatsApp customer was handed to a business's team (the AI asked for a person)")
    if error:
        return f"not sent: {error}"
    return "replied" + (", and handed to the team" if handoff else "")


async def reply_once(db: Database, graph, brain, secret: bytes, now: datetime | None = None, alert=None) -> list[str]:
    now = now or datetime.now(timezone.utc)
    async with db.identity() as q:
        due = await q.all("SELECT * FROM whatsapp_claim(%(now)s, 'reply', %(n)s)", now=now, n=CLAIM_AT_ONCE)
    done = []
    for row in due:
        retry = None
        try:
            what = await reply_chat(db, graph, brain, secret, row["workspace_id"], row["chat_id"], row["due_at"], now, alert)
            if what.startswith("RETRY: "):
                what, retry = what[7:] + "; trying again", now + RETRY_EVERY
        except Exception as exc:  # noqa: BLE001 - one chat must not stop the others
            log.exception("whatsapp: a chat failed")
            what = f"failed: {type(exc).__name__}"
        finally:
            await _release(db, row["workspace_id"], row["chat_id"], row["due_at"], retry_at=retry)
        done.append(f"{str(row['chat_id'])[:8]}: {what}")
    return done


# ------------------------------------------------------------------ the lead


def as_call(rows: list[dict]) -> dict:
    """The chat as the lead request reads a call: turns of the customer's words and the business's reply."""
    turns: list[dict] = []
    for m in rows:
        if m["status"] == "failed" or m["kind"] == "reaction":
            continue
        line = as_line(m)
        if m["direction"] == "in":
            if turns and not turns[-1]["reply"]:
                turns[-1]["transcript"] += " " + line
            else:
                turns.append({"transcript": line, "reply": ""})
        elif turns:
            turns[-1]["reply"] = (turns[-1]["reply"] + " " + line).strip()
    started = rows[0]["at"].timestamp() if rows else datetime.now(timezone.utc).timestamp()
    return {"turns": turns, "started": started}


async def note_lead(db: Database, brain, ws, chat_id, now: datetime) -> str:
    async with db.workspace(ws, None) as q:
        chat = await q.one("SELECT * FROM whatsapp_chats WHERE workspace_id = %(ws)s AND id = %(id)s", id=chat_id)
        if chat is None:
            return "gone"
        number = await q.one("SELECT employee_id FROM whatsapp_numbers WHERE workspace_id = %(ws)s AND id = %(id)s",
                             id=chat["number_id"])
        version, _ = await _live_version(q, number["employee_id"]) if number else (None, [])
        rows = await q.all("SELECT * FROM whatsapp_messages WHERE workspace_id = %(ws)s AND chat_id = %(id)s"
                           " AND NOT history ORDER BY at, created_at", id=chat_id)
        lead = await q.one("SELECT id, done FROM leads WHERE workspace_id = %(ws)s AND wa_chat_id = %(id)s", id=chat_id)
        skipped = await ai_skip.skips(q, chat["phone"])
    if version is None:
        return "no live employee: no lead"
    if skipped:
        return "on the list the AI doesn't answer: no lead"
    if lead is not None and lead["done"]:
        return "its lead is done: left alone"
    asked = [Detail(d["key"], d["label"], d["ask"]) for d in version["settings"].get("details") or []]
    if not asked:
        asked = [Detail("name", "Name", "the customer's name")]
    call = as_call(rows[-200:])
    found = await lead_details.extract_notes(brain, asked, version["settings"].get("business", ""), call)
    if found is None:
        return "nothing noted"
    values = {k: v for k, v in found.details.items() if v}
    async with db.workspace(ws, None) as q:
        await q.execute(
            "INSERT INTO leads (workspace_id, wa_chat_id, employee_id, caller_number, fields, outcome, callback_at)"
            " VALUES (%(ws)s, %(chat)s, %(emp)s, %(phone)s, %(fields)s, %(outcome)s, %(cb)s)"
            " ON CONFLICT (wa_chat_id) WHERE wa_chat_id IS NOT NULL DO UPDATE SET"
            " fields = leads.fields || EXCLUDED.fields,"
            " outcome = CASE WHEN EXCLUDED.outcome <> '' THEN EXCLUDED.outcome ELSE leads.outcome END,"
            " callback_at = coalesce(EXCLUDED.callback_at, leads.callback_at)"
            " WHERE NOT leads.done",
            chat=chat_id, emp=number["employee_id"], phone=chat["phone"], fields=_json(values), outcome=found.outcome,
            cb=found.callback_at)
        await q.execute("UPDATE whatsapp_chats SET summary = %(s)s WHERE workspace_id = %(ws)s AND id = %(id)s",
                        s=found.summary[:300], id=chat_id)
        if found.do_not_call and chat["phone"]:
            await q.execute("INSERT INTO do_not_call (workspace_id, number, source) VALUES (%(ws)s, %(n)s, 'caller')"
                            " ON CONFLICT DO NOTHING", n=chat["phone"])
    return f"lead noted ({found.outcome or 'no outcome'})"


def _json(value) -> str:
    return json.dumps(value, ensure_ascii=False)


async def leads_once(db: Database, brain, now: datetime | None = None) -> list[str]:
    now = now or datetime.now(timezone.utc)
    async with db.identity() as q:
        due = await q.all("SELECT * FROM whatsapp_claim(%(now)s, 'lead', %(n)s)", now=now, n=CLAIM_AT_ONCE)
    done = []
    for row in due:
        try:
            what = await note_lead(db, brain, row["workspace_id"], row["chat_id"], now)
        except Exception as exc:  # noqa: BLE001
            log.exception("whatsapp: a lead failed")
            what = f"failed: {type(exc).__name__}"
        finally:
            async with db.workspace(row["workspace_id"], None) as q:
                await q.execute(
                    "UPDATE whatsapp_chats SET claimed_at = NULL,"
                    " lead_due_at = CASE WHEN lead_due_at IS DISTINCT FROM %(due)s THEN lead_due_at END"
                    " WHERE workspace_id = %(ws)s AND id = %(id)s", id=row["chat_id"], due=row["due_at"])
        done.append(f"{str(row['chat_id'])[:8]}: {what}")
    return done
