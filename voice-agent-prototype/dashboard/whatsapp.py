"""WhatsApp chats (W2): what Meta's webhooks bring in, and what the team does from the dashboard.

    counts = await whatsapp.ingest(db, payload)            # a webhook, its signature already checked
    data = await whatsapp.overview(db, session)            # /whatsapp: the numbers and the chats
    chat = await whatsapp.chat_view(db, session, chat_id)  # /whatsapp/chats/<id>: one thread
    error = await whatsapp.team_reply(db, graph, settings, session, chat_id, text, ip)
    await whatsapp.take_over(...), whatsapp.hand_back(...), whatsapp.save_number(...)

What comes in (webhook fields; migrations/0038 says what is kept):
  messages            a customer's message: kept once (its wamid), and their chat is due a reply from the
                      AI REPLY_WAIT_S later (each new message moves it on, so a burst of messages gets one
                      reply), and a lead note LEAD_AFTER_S after they go quiet (dashboard/whatsapp_brain.py
                      does both). STOP (STOP_WORDS) opts them out: the AI answers once to say so, then never
                      again until they send START. A status: our message sent, delivered, read or failed,
                      with Meta's pricing category.
  smb_message_echoes  the owner wrote from their WhatsApp Business app (a coexistence number): kept in the
                      thread, and the AI stays out of that chat for TEAM_PAUSE (a reply it was about to send
                      is dropped).
  history             the past chats of a coexistence number, shared once by the owner: kept, never replied to.
  smb_app_state_sync  the owner's contacts: their names fill in chats that have none.
  account_update      the owner disconnected us (PARTNER_REMOVED) or Meta offboarded the account: the number
                      is marked disconnected, and nothing more is sent from it.

A webhook for a number we don't have is ignored (logged by its shape only, never its words).
"""

from __future__ import annotations

import logging
import re
import secrets
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from dashboard import activity
from dashboard.auth import Session
from dashboard.db import Database
from dashboard.whatsapp_api import ID_RE, TOKEN_RE, MetaError, redact, seal, unseal

log = logging.getLogger(__name__)

REPLY_WAIT_S = 3  # after a customer's last message, before the AI replies
LEAD_AFTER_S = 600  # after a customer's last message, before the lead is noted
WINDOW = timedelta(hours=24)  # WhatsApp's customer service window: free-form messages only inside it
TEAM_PAUSE = timedelta(hours=12)  # a reply from the team or the business app keeps the AI out this long
FOREVER = datetime(9999, 12, 31, tzinfo=timezone.utc)  # "until someone hands it back"
CAN_EDIT = ("owner", "manager")
CAN_REPLY = ("owner", "manager")  # viewers read chats only
STOP_WORDS = {"stop", "unsubscribe", "stop all", "opt out", "optout", "stop messages", "band karo", "बंद करो"}
START_WORDS = {"start", "unstop", "subscribe"}
OPTED_OUT_TEXT = ("Okay, we won't send you any more messages here. If you'd like to chat with us again, "
                  "just send START.")
REPLIED_TO = {"text", "audio", "image", "document", "video", "button", "interactive", "location", "contacts"}
KIND_WORDS = {"audio": "Voice note", "image": "Photo", "document": "Document", "video": "Video",
              "sticker": "Sticker", "location": "Location", "contacts": "Contact card", "reaction": "Reaction",
              "unsupported": "A message type WhatsApp didn't pass on", "button": "Button", "interactive": "Choice"}
STATUS_ORDER = ("sending", "sent", "delivered", "read")
MEDIA_KEPT = {"audio", "document", "image"}  # their media id is kept: voice notes are heard, files may be resumes
PIPELINE_KINDS = {"button", "interactive", "document", "image"}
LIST_LIMIT = 200
THREAD_LIMIT = 300
PIN_DIGITS = 6


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def at_of(value, default: datetime) -> datetime:
    """A webhook's Unix timestamp (a string) as a time; `default` if it isn't one."""
    try:
        return datetime.fromtimestamp(int(str(value)), timezone.utc)
    except (TypeError, ValueError, OverflowError, OSError):
        return default


FRESH = timedelta(minutes=2)


def arrived(value, now: datetime) -> datetime:
    """When a new message is kept as sent: Meta's time when the webhook came late (sent again after a
    failure), else the moment it came. Meta's time is in whole seconds, and our own replies are kept to the
    microsecond, so a message that came just after our reply would otherwise sort before it."""
    at = at_of(value, now)
    return at if at < now - FRESH else now


def shown_number(display: str | None) -> str:
    """A connected number as people read it: Meta's display_phone_number comes with its + for a real number
    ("+91 79953 27940") and without for its test numbers ("15551234567"); one + either way, "" for none."""
    text = str(display or "").strip()
    return "" if not text else text if text.startswith("+") else f"+{text}"


def phone_of(wa_id) -> str:
    digits = re.sub(r"\D", "", str(wa_id or ""))
    return f"+{digits}" if 7 <= len(digits) <= 15 and digits[0] != "0" else ""


def clip(text, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit] if limit <= 200 else str(text or "").strip()[:limit]


def text_of(m: dict) -> str:
    """What a message says, as words: its text, a button's or choice's title, a caption, a place."""
    kind = m.get("type")
    part = m.get(kind) if isinstance(m.get(kind), dict) else {}
    if kind == "text":
        return str(part.get("body") or "")
    if kind == "button":
        return str(part.get("text") or "")
    if kind == "interactive":
        for key in ("button_reply", "list_reply"):
            if isinstance(part.get(key), dict):
                return str(part[key].get("title") or "")
        return ""
    if kind in ("image", "document", "video"):
        return str(part.get("caption") or "")
    if kind == "location":
        return ", ".join(str(part.get(k)) for k in ("name", "address") if part.get(k))
    if kind == "reaction":
        return str(part.get("emoji") or "")
    return ""


def kind_of(m: dict) -> str:
    kind = str(m.get("type") or "unsupported")
    return kind if re.fullmatch(r"[a-z_]{1,30}", kind) else "unsupported"


def short(kind: str, body: str, transcript: str | None = None) -> str:
    """One line for the chat list: the words, or what kind of message it was."""
    words = transcript if kind == "audio" and transcript else body
    if kind == "text" or (words and kind not in KIND_WORDS):
        return clip(words, 200)
    label = KIND_WORDS.get(kind, "Message")
    return clip(f"{label}: {words}" if words else label, 200)


def is_stop(text: str) -> bool:
    return re.sub(r"[^\w\s]", "", (text or "").strip().casefold()).strip() in STOP_WORDS


def is_start(text: str) -> bool:
    return re.sub(r"[^\w\s]", "", (text or "").strip().casefold()).strip() in START_WORDS


@dataclass
class Ingested:
    messages: int = 0
    duplicates: int = 0
    statuses: int = 0
    echoes: int = 0
    history: int = 0
    unknown: int = 0
    disconnected: int = 0
    notes: list[str] = field(default_factory=list)


# ------------------------------------------------------------------ webhooks in


async def _route(db: Database, phone_number_id: str | None = None, waba_id: str | None = None) -> list[dict]:
    async with db.identity() as q:
        return await q.all("SELECT * FROM whatsapp_route(%(p)s, %(w)s)", p=phone_number_id, w=waba_id)


async def _chat(q, number_id, user_id: str, *, phone: str = "", name: str = "", username: str = "") -> dict:
    """The chat for this customer on this number, made if it is their first message; their phone, name
    and username filled in when Meta gives them."""
    return await q.one(
        "INSERT INTO whatsapp_chats (workspace_id, number_id, user_id, phone, name, username)"
        " VALUES (%(ws)s, %(n)s, %(u)s, %(phone)s, %(name)s, %(username)s)"
        " ON CONFLICT (number_id, user_id) DO UPDATE SET"
        "  phone = CASE WHEN EXCLUDED.phone <> '' THEN EXCLUDED.phone ELSE whatsapp_chats.phone END,"
        "  name = CASE WHEN EXCLUDED.name <> '' THEN EXCLUDED.name ELSE whatsapp_chats.name END,"
        "  username = CASE WHEN EXCLUDED.username <> '' THEN EXCLUDED.username ELSE whatsapp_chats.username END"
        " RETURNING *", n=number_id, u=user_id[:100], phone=phone, name=clip(name, 100), username=clip(username, 100))


async def _add(q, chat_id, *, wamid: str | None, direction: str, author: str, kind: str, body: str,
               media_id: str = "", mime: str = "", status: str, at: datetime, history: bool = False,
               transcript: str | None = None, sent_by=None, error: str = "") -> dict | None:
    """Keeps a message once: None if its wamid is already kept (Meta sending a webhook again)."""
    return await q.one(
        "INSERT INTO whatsapp_messages (workspace_id, chat_id, wamid, direction, author, kind, body, media_id, mime,"
        " transcript, history, status, at, sent_by, error)"
        " VALUES (%(ws)s, %(chat)s, %(wamid)s, %(direction)s, %(author)s, %(kind)s, %(body)s, %(media)s, %(mime)s,"
        " %(transcript)s, %(history)s, %(status)s, %(at)s, %(by)s, %(error)s)"
        " ON CONFLICT (wamid) DO NOTHING RETURNING id",
        chat=chat_id, wamid=(wamid or None) and str(wamid)[:200], direction=direction, author=author, kind=kind,
        body=str(body or "")[:4096], media=str(media_id or "")[:100], mime=str(mime or "")[:100],
        transcript=transcript, history=history, status=status, at=at, by=sent_by, error=clip(error, 300))


async def _messages(db: Database, value: dict, now: datetime, out: Ingested) -> None:
    metadata = value.get("metadata") or {}
    routes = await _route(db, str(metadata.get("phone_number_id") or "") or None)
    if not routes:
        out.unknown += 1
        log.info("whatsapp: a webhook for a number we don't have: %s", redact(value))
        return
    route = routes[0]
    contacts = {}
    for c in value.get("contacts") or []:
        if isinstance(c, dict) and c.get("user_id"):
            profile = c.get("profile") if isinstance(c.get("profile"), dict) else {}
            contacts[str(c["user_id"])] = {"phone": phone_of(c.get("wa_id")), "name": profile.get("name") or "",
                                           "username": profile.get("username") or ""}
    async with db.workspace(route["workspace_id"], None) as q:
        for m in value.get("messages") or []:
            if not isinstance(m, dict) or not m.get("id"):
                continue
            user_id = str(m.get("from_user_id") or (next(iter(contacts)) if len(contacts) == 1 else "") or "")
            if not user_id:  # a message with no BSUID: a phone-only webhook from before BSUIDs
                user_id = phone_of(m.get("from"))
            if not user_id:
                continue
            who = contacts.get(user_id, {})
            phone = who.get("phone") or phone_of(m.get("from"))
            if phone and user_id != phone:  # a chat we started by their phone (the Pipeline): now under their BSUID
                await q.execute("UPDATE whatsapp_chats SET user_id = %(u)s WHERE workspace_id = %(ws)s AND number_id = %(n)s"
                                " AND user_id = %(p)s AND NOT EXISTS (SELECT 1 FROM whatsapp_chats o WHERE o.number_id"
                                " = %(n)s AND o.user_id = %(u)s)", u=user_id[:100], n=route["id"], p=phone)
            chat = await _chat(q, route["id"], user_id, phone=who.get("phone") or phone_of(m.get("from")),
                               name=who.get("name", ""), username=who.get("username", ""))
            kind, body = kind_of(m), text_of(m)
            part = m.get(kind) if isinstance(m.get(kind), dict) else {}
            at = arrived(m.get("timestamp"), now)
            added = await _add(q, chat["id"], wamid=str(m["id"]), direction="in", author="customer", kind=kind,
                               body=body, media_id=str(part.get("id") or "") if kind in MEDIA_KEPT else "",
                               mime=str(part.get("mime_type") or ""), status="received", at=at,
                               transcript=None if kind == "audio" else None)
            if added is None:
                out.duplicates += 1
                continue
            out.messages += 1
            if kind == "document" and part.get("filename"):
                await q.execute("UPDATE whatsapp_messages SET filename = %(f)s WHERE workspace_id = %(ws)s AND id = %(id)s",
                                f=clip(part.get("filename"), 200), id=added["id"])
            stop, start = kind == "text" and is_stop(body), kind == "text" and is_start(body)
            # A button tap or a file from someone on a Pipeline's lists is the Pipeline's (dashboard/pipeline_whatsapp.py):
            # no AI reply and no chat lead for it.
            replies = kind in REPLIED_TO and not (kind in PIPELINE_KINDS and chat["phone"] and await q.one(
                "SELECT 1 AS yes FROM pipeline_people p JOIN workspaces w ON w.id = p.workspace_id AND w.pipeline"
                " WHERE p.workspace_id = %(ws)s AND p.phone = %(p)s", p=chat["phone"]))
            await q.execute(
                "UPDATE whatsapp_chats SET last_in_at = greatest(coalesce(last_in_at, %(at)s), %(at)s),"
                " last_at = greatest(last_at, %(at)s), last_text = %(line)s, unread = unread + 1,"
                " opted_out_at = CASE WHEN %(stop)s THEN coalesce(opted_out_at, %(now)s)"
                "                     WHEN %(start)s THEN NULL ELSE opted_out_at END,"
                " reply_due_at = CASE WHEN %(replies)s OR %(stop)s THEN %(due)s ELSE reply_due_at END,"
                " lead_due_at = CASE WHEN %(replies)s AND NOT %(stop)s THEN %(lead)s ELSE lead_due_at END"
                " WHERE workspace_id = %(ws)s AND id = %(id)s",
                id=chat["id"], at=at, line=short(kind, body), stop=stop, start=start, now=now, replies=replies,
                due=now + timedelta(seconds=REPLY_WAIT_S), lead=now + timedelta(seconds=LEAD_AFTER_S))
        for s in value.get("statuses") or []:
            if isinstance(s, dict) and s.get("id") and s.get("status") in (*STATUS_ORDER, "failed"):
                pricing = s.get("pricing") if isinstance(s.get("pricing"), dict) else {}
                errors = s.get("errors") if isinstance(s.get("errors"), list) else []
                error = errors[0] if errors and isinstance(errors[0], dict) else {}
                why = clip(error.get("title") or error.get("message") or "", 250)
                if error.get("code"):
                    why = f"{why} (code {error.get('code')})"
                n = await q.execute(
                    "UPDATE whatsapp_messages SET"
                    " status = CASE WHEN %(st)s = 'failed' THEN 'failed'"
                    "               WHEN status = 'failed' THEN status"
                    "               WHEN array_position(%(order)s::text[], status) < array_position(%(order)s::text[], %(st)s)"
                    "               THEN %(st)s ELSE status END,"
                    " category = CASE WHEN %(cat)s <> '' THEN %(cat)s ELSE category END,"
                    " billable = coalesce(%(billable)s, billable),"
                    " error = CASE WHEN %(st)s = 'failed' THEN %(why)s ELSE error END"
                    " WHERE workspace_id = %(ws)s AND wamid = %(wamid)s",
                    st=s["status"], order=list(STATUS_ORDER), cat=clip(pricing.get("category"), 40),
                    billable=pricing.get("billable") if isinstance(pricing.get("billable"), bool) else None,
                    why=clip(why, 300), wamid=str(s["id"])[:200])
                if not n:  # not a chat message: one of the team's updates (Live calling, phase 5)?
                    from dashboard import pipeline_team_updates  # here: it imports this module's importers
                    n = await pipeline_team_updates.status(q, str(s["id"])[:200], s["status"], why)
                    out.statuses += n
                    continue
                out.statuses += n
                if n and s["status"] == "failed":
                    # One of the Pipeline's, accepted and then failed: its to-do is tried again (migrations/0058).
                    from dashboard import pipeline_whatsapp  # here: it imports this module
                    if line := await pipeline_whatsapp.delivery_failed(q, str(s["id"]), why, now):
                        out.notes.append(line)


async def _echoes(db: Database, value: dict, now: datetime, out: Ingested) -> None:
    metadata = value.get("metadata") or {}
    routes = await _route(db, str(metadata.get("phone_number_id") or "") or None)
    if not routes:
        out.unknown += 1
        return
    route = routes[0]
    async with db.workspace(route["workspace_id"], None) as q:
        for m in value.get("message_echoes") or []:
            if not isinstance(m, dict) or not m.get("id") or m.get("type") in ("revoke", "edit"):
                continue
            user_id = str(m.get("to_user_id") or "") or phone_of(m.get("to"))
            if not user_id:
                continue
            chat = await _chat(q, route["id"], user_id, phone=phone_of(m.get("to")))
            kind, body = kind_of(m), text_of(m)
            at = arrived(m.get("timestamp"), now)
            if await _add(q, chat["id"], wamid=str(m["id"]), direction="out", author="business_app", kind=kind,
                          body=body, status="sent", at=at) is None:
                out.duplicates += 1
                continue
            out.echoes += 1
            await q.execute(
                "UPDATE whatsapp_chats SET last_at = greatest(last_at, %(at)s), last_text = %(line)s,"
                " reply_due_at = NULL, unread = 0,"
                " ai_paused_until = greatest(coalesce(ai_paused_until, %(until)s), %(until)s),"
                " paused_why = CASE WHEN ai_paused_until > %(until)s THEN paused_why ELSE 'business_app' END"
                " WHERE workspace_id = %(ws)s AND id = %(id)s",
                id=chat["id"], at=at, line=short(kind, body), until=now + TEAM_PAUSE)


async def _history(db: Database, value: dict, now: datetime, out: Ingested) -> None:
    metadata = value.get("metadata") or {}
    routes = await _route(db, str(metadata.get("phone_number_id") or "") or None)
    if not routes:
        out.unknown += 1
        return
    route = routes[0]
    async with db.workspace(route["workspace_id"], None) as q:
        for block in value.get("history") or []:
            for thread in (block.get("threads") or []) if isinstance(block, dict) else []:
                context = thread.get("context") if isinstance(thread.get("context"), dict) else {}
                user_id = str(context.get("user_id") or "") or phone_of(thread.get("id"))
                if not user_id:
                    continue
                chat = await _chat(q, route["id"], user_id, phone=phone_of(context.get("wa_id") or thread.get("id")),
                                   username=context.get("username") or "")
                for m in thread.get("messages") or []:
                    if not isinstance(m, dict) or not m.get("id"):
                        continue
                    theirs = bool(m.get("from_user_id"))
                    kind, body = kind_of(m), text_of(m)
                    at = at_of(m.get("timestamp"), now)
                    if await _add(q, chat["id"], wamid=str(m["id"]), direction="in" if theirs else "out",
                                  author="customer" if theirs else "business_app", kind=kind, body=body,
                                  status="received" if theirs else "sent", at=at, history=True,
                                  transcript="" if kind == "audio" else None) is None:
                        continue
                    out.history += 1
                    await q.execute(
                        "UPDATE whatsapp_chats SET last_at = greatest(last_at, %(at)s),"
                        " last_text = CASE WHEN %(at)s >= last_at THEN %(line)s ELSE last_text END,"
                        " last_in_at = CASE WHEN %(theirs)s THEN greatest(coalesce(last_in_at, %(at)s), %(at)s)"
                        "                   ELSE last_in_at END"
                        " WHERE workspace_id = %(ws)s AND id = %(id)s",
                        id=chat["id"], at=at, line=short(kind, body), theirs=theirs)


async def _contacts(db: Database, value: dict, out: Ingested) -> None:
    metadata = value.get("metadata") or {}
    routes = await _route(db, str(metadata.get("phone_number_id") or "") or None)
    if not routes:
        out.unknown += 1
        return
    async with db.workspace(routes[0]["workspace_id"], None) as q:
        for item in value.get("state_sync") or []:
            contact = item.get("contact") if isinstance(item, dict) and isinstance(item.get("contact"), dict) else None
            if contact is None or item.get("action") == "remove":
                continue
            phone = phone_of(contact.get("phone_number"))
            name = clip(contact.get("full_name") or contact.get("first_name") or "", 100)
            if phone and name:
                await q.execute("UPDATE whatsapp_chats SET name = %(name)s WHERE workspace_id = %(ws)s"
                                " AND number_id = %(n)s AND phone = %(phone)s AND name = ''",
                                name=name, n=routes[0]["id"], phone=phone)


async def _account(db: Database, value: dict, out: Ingested) -> None:
    event = str(value.get("event") or "")
    waba = str((value.get("waba_info") or {}).get("waba_id") or "") if isinstance(value.get("waba_info"), dict) else ""
    if event not in ("PARTNER_REMOVED", "ACCOUNT_OFFBOARDED", "ACCOUNT_DELETED") or not ID_RE.fullmatch(waba):
        if event:
            log.info("whatsapp: account_update %s", clip(event, 60))
        return
    for route in await _route(db, None, waba):
        async with db.workspace(route["workspace_id"], None) as q:
            out.disconnected += await q.execute(
                "UPDATE whatsapp_numbers SET status = 'disconnected', status_note = %(why)s"
                " WHERE workspace_id = %(ws)s AND id = %(id)s AND status = 'connected'",
                id=route["id"], why={"PARTNER_REMOVED": "Disconnected from the WhatsApp Business app, or by Meta."}
                .get(event, "Meta closed this WhatsApp account's access.")[:300])
        out.notes.append(f"a number was disconnected ({event})")


async def ingest(db: Database, payload: dict, now: datetime | None = None) -> Ingested:
    """One webhook POST, its signature already checked."""
    now = now or now_utc()
    out = Ingested()
    if not isinstance(payload, dict) or payload.get("object") != "whatsapp_business_account":
        return out
    for entry in payload.get("entry") or []:
        for change in (entry.get("changes") or []) if isinstance(entry, dict) else []:
            if not isinstance(change, dict) or not isinstance(change.get("value"), dict):
                continue
            kind, value = change.get("field"), change["value"]
            if kind == "messages":
                await _messages(db, value, now, out)
            elif kind == "smb_message_echoes":
                await _echoes(db, value, now, out)
            elif kind == "history":
                await _history(db, value, now, out)
            elif kind == "smb_app_state_sync":
                await _contacts(db, value, out)
            elif kind == "account_update":
                await _account(db, value, out)
    return out


# ------------------------------------------------------------------ the pages


def window_open(chat: dict, now: datetime | None = None) -> bool:
    last = chat.get("last_in_at")
    return bool(last and last > (now or now_utc()) - WINDOW)


def paused(chat: dict, now: datetime | None = None) -> bool:
    until = chat.get("ai_paused_until")
    return bool(until and until > (now or now_utc()))


def ai_state(chat: dict, number: dict | None, now: datetime | None = None) -> tuple[str, str]:
    """(a short state, a sentence) for who answers this chat now."""
    now = now or now_utc()
    if chat.get("opted_out_at"):
        return "opted_out", "They sent STOP. Nobody messages them here until they send START."
    if number is not None and number.get("status") != "connected":
        return "off", "This number is disconnected, so nothing can be sent from it."
    if number is not None and not number.get("ai_on"):
        return "off", "AI replies are off for this number. Your team replies here."
    if paused(chat, now):
        why = chat.get("paused_why") or "team"
        if chat["ai_paused_until"] >= FOREVER - timedelta(days=1):
            return why, {"handoff": "The AI asked your team to take this chat. It stays with your team until "
                                    "you hand it back.",
                         "limit": "The AI stopped replying here: too many messages. Hand it back to restart it."
                         }.get(why, "Your team has this chat. The AI stays out until you hand it back.")
        return why, (f"The AI stays out until {{until}}, because "
                     + {"business_app": "someone replied from the WhatsApp Business app.",
                        "limit": "it sent a lot of replies in the last hour."}.get(why, "your team replied."))
    return "ai", "Your AI employee replies here."


async def overview(db: Database, session: Session) -> dict:
    async with db.workspace(session.workspace_id, session.user_id) as q:
        numbers = await q.all(
            "SELECT n.id, n.phone_number_id, n.display_number, n.verified_name, n.employee_id, n.ai_on, n.status,"
            " n.status_note, n.coexistence, n.connected_via, n.created_at, e.name AS employee_name, e.status AS employee_status,"
            " e.live_version_id IS NOT NULL AS employee_published"
            " FROM whatsapp_numbers n LEFT JOIN employees e ON e.workspace_id = n.workspace_id AND e.id = n.employee_id"
            " WHERE n.workspace_id = %(ws)s ORDER BY n.created_at")
        chats = await q.all(
            "SELECT c.*, l.id AS lead_id, l.outcome, l.fields->>'name' AS lead_name FROM whatsapp_chats c"
            " LEFT JOIN leads l ON l.workspace_id = c.workspace_id AND l.wa_chat_id = c.id"
            " WHERE c.workspace_id = %(ws)s ORDER BY c.last_at DESC LIMIT %(limit)s", limit=LIST_LIMIT)
        employees = await q.all("SELECT id, name, status, live_version_id IS NOT NULL AS published FROM employees"
                                 " WHERE workspace_id = %(ws)s AND hire_step = 'done' ORDER BY created_at")
    by_id = {n["id"]: n for n in numbers}
    now = now_utc()
    for chat in chats:
        chat["state"], chat["state_text"] = ai_state(chat, by_id.get(chat["number_id"]), now)
        chat["window_open"] = window_open(chat, now)
    return {"numbers": numbers, "chats": chats, "employees": employees,
            "waiting": [c for c in chats if c["state"] == "handoff"]}


async def chat_view(db: Database, session: Session, chat_id: str) -> dict | None:
    try:
        cid = uuid.UUID(str(chat_id))
    except ValueError:
        return None
    async with db.workspace(session.workspace_id, session.user_id) as q:
        chat = await q.one("SELECT * FROM whatsapp_chats WHERE workspace_id = %(ws)s AND id = %(id)s", id=cid)
        if chat is None:
            return None
        number = await q.one("SELECT n.*, e.name AS employee_name FROM whatsapp_numbers n LEFT JOIN employees e"
                             " ON e.workspace_id = n.workspace_id AND e.id = n.employee_id"
                             " WHERE n.workspace_id = %(ws)s AND n.id = %(id)s", id=chat["number_id"])
        messages = await q.all(
            "SELECT * FROM (SELECT m.*, u.name AS sent_by_name FROM whatsapp_messages m"
            " LEFT JOIN users u ON u.id = m.sent_by WHERE m.workspace_id = %(ws)s AND m.chat_id = %(id)s"
            " ORDER BY m.at DESC, m.created_at DESC LIMIT %(limit)s) t ORDER BY at, created_at", id=cid, limit=THREAD_LIMIT)
        lead = await q.one("SELECT * FROM leads WHERE workspace_id = %(ws)s AND wa_chat_id = %(id)s", id=cid)
        if chat["unread"]:
            await q.execute("UPDATE whatsapp_chats SET unread = 0 WHERE workspace_id = %(ws)s AND id = %(id)s", id=cid)
    now = now_utc()
    chat["state"], chat["state_text"] = ai_state(chat, number, now)
    chat["window_open"] = window_open(chat, now)
    chat["window_closes"] = chat["last_in_at"] + WINDOW if chat["last_in_at"] else None
    return {"chat": chat, "number": number, "messages": messages, "lead": lead}


def who_of(chat: dict) -> str:
    if chat.get("name"):
        return chat["name"]
    if chat.get("username"):
        return "@" + chat["username"]
    if chat.get("phone"):
        return chat["phone"]
    return "WhatsApp customer"


async def save_number(db: Database, session: Session, number_id: str, employee_id: str, ai_on: bool,
                      ip: str | None) -> str:
    """The employee that answers on a number, and whether the AI replies. "" when saved, else why not."""
    if not session.can(*CAN_EDIT):
        return "Only the workspace's owner or a manager can change this."
    try:
        nid = uuid.UUID(number_id)
        eid = uuid.UUID(employee_id) if employee_id else None
    except ValueError:
        return "That number or employee isn't in this workspace."
    async with db.workspace(session.workspace_id, session.user_id) as q:
        number = await q.one("SELECT * FROM whatsapp_numbers WHERE workspace_id = %(ws)s AND id = %(id)s FOR UPDATE", id=nid)
        if number is None:
            return "That number isn't in this workspace."
        employee = None
        if eid is not None:
            employee = await q.one("SELECT id, name, status, live_version_id FROM employees WHERE workspace_id = %(ws)s"
                                   " AND id = %(id)s AND hire_step = 'done'", id=eid)
            if employee is None:
                return "That employee isn't in this workspace."
        if ai_on and (employee is None or employee["live_version_id"] is None or employee["status"] != "live"):
            return "Choose a live employee before turning AI replies on: it answers with what it was published with."
        await q.execute("UPDATE whatsapp_numbers SET employee_id = %(e)s, ai_on = %(on)s WHERE workspace_id = %(ws)s"
                        " AND id = %(id)s", e=eid, on=ai_on, id=nid)
        before = f"{'AI on' if number['ai_on'] else 'AI off'}"
        await activity.add(q, session, "whatsapp.number", target=f"WhatsApp {number['display_number'] or number['phone_number_id']}",
                           before=before, after=f"{'AI on' if ai_on else 'AI off'}"
                           + (f", {employee['name']}" if employee else ", no employee"), ip=ip)
    return ""


async def _own_chat(q, chat_id: str, lock: bool = False) -> dict | None:
    try:
        cid = uuid.UUID(str(chat_id))
    except ValueError:
        return None
    return await q.one("SELECT * FROM whatsapp_chats WHERE workspace_id = %(ws)s AND id = %(id)s"
                       + (" FOR UPDATE" if lock else ""), id=cid)


async def take_over(db: Database, session: Session, chat_id: str, ip: str | None) -> bool:
    if not session.can(*CAN_REPLY):
        return False
    async with db.workspace(session.workspace_id, session.user_id) as q:
        chat = await _own_chat(q, chat_id, lock=True)
        if chat is None:
            return False
        await q.execute("UPDATE whatsapp_chats SET ai_paused_until = %(f)s, paused_why = 'team', reply_due_at = NULL"
                        " WHERE workspace_id = %(ws)s AND id = %(id)s", f=FOREVER, id=chat["id"])
        await activity.add(q, session, "whatsapp.take_over", target=f"WhatsApp chat with {who_of(chat)}", ip=ip)
    return True


async def hand_back(db: Database, session: Session, chat_id: str, ip: str | None) -> bool:
    if not session.can(*CAN_REPLY):
        return False
    async with db.workspace(session.workspace_id, session.user_id) as q:
        chat = await _own_chat(q, chat_id, lock=True)
        if chat is None:
            return False
        await q.execute("UPDATE whatsapp_chats SET ai_paused_until = NULL, paused_why = '' WHERE workspace_id = %(ws)s"
                        " AND id = %(id)s", id=chat["id"])
        await activity.add(q, session, "whatsapp.hand_back", target=f"WhatsApp chat with {who_of(chat)}", ip=ip)
    return True


async def team_reply(db: Database, graph, secret: bytes, session: Session, chat_id: str, text: str,
                     ip: str | None, now: datetime | None = None) -> str:
    """Sends the team's message, and keeps the AI out of the chat for TEAM_PAUSE. "" when sent, else why not."""
    now = now or now_utc()
    if not session.can(*CAN_REPLY):
        return "Viewers can read chats but not reply."
    text = (text or "").strip()
    if not text:
        return "Write a message first."
    if len(text) > 4096:
        return "That message is too long for WhatsApp (4,096 characters at most)."
    async with db.workspace(session.workspace_id, session.user_id) as q:
        chat = await _own_chat(q, chat_id)
        if chat is None:
            return "That chat isn't in this workspace."
        number = await q.one("SELECT * FROM whatsapp_numbers WHERE workspace_id = %(ws)s AND id = %(id)s", id=chat["number_id"])
    if number["status"] != "connected":
        return "This number is disconnected, so nothing can be sent from it."
    if chat["opted_out_at"]:
        return "They sent STOP, so no messages can be sent to them until they send START."
    if not window_open(chat, now):
        return ("WhatsApp only lets businesses reply within 24 hours of the customer's last message. "
                "Ask them to message you again, or call them.")
    token = unseal(secret, session.workspace_id, number["token"])
    if not token:
        return "The saved WhatsApp connection can't be read any more. Connect the number again."
    try:
        wamid = await graph.send_text(token, number["phone_number_id"], text, phone=chat["phone"], user_id=chat["user_id"])
        status, error = "sent", ""
    except MetaError as exc:
        wamid, status, error = None, "failed", str(exc)
        log.warning("whatsapp: the team's message was not sent: %s", exc)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await _add(q, chat["id"], wamid=wamid, direction="out", author="team", kind="text", body=text, status=status,
                   at=now, sent_by=session.user_id, error=error)
        if status == "sent":
            await q.execute(
                "UPDATE whatsapp_chats SET last_at = greatest(last_at, %(now)s), last_text = %(line)s, reply_due_at = NULL,"
                " ai_paused_until = greatest(coalesce(ai_paused_until, %(until)s), %(until)s),"
                " paused_why = CASE WHEN ai_paused_until > %(until)s THEN paused_why ELSE 'team' END"
                " WHERE workspace_id = %(ws)s AND id = %(id)s",
                now=now, line=short("text", text), until=now + TEAM_PAUSE, id=chat["id"])
        await activity.add(q, session, "whatsapp.reply", target=f"WhatsApp chat with {who_of(chat)}",
                           after="sent" if status == "sent" else "not sent", ip=ip)
    return "" if status == "sent" else f"WhatsApp didn't take the message: {error}"


# ------------------------------------------------------------------ connecting a number


async def connect(db: Database, graph, settings, session: Session, *, code: str, phone_number_id: str,
                  waba_id: str, coexistence: bool, ip: str | None) -> str:
    """Embedded Signup's last step (dashboard/static/whatsapp_connect.js sends what Meta gave the page):
    the code becomes the business's token, our app subscribes to their account's webhooks, and the number
    is registered (a new number) or its contacts and history are asked for (one shared with the WhatsApp
    Business app). "" when connected, else why not, in words for the owner."""
    if not session.can(*CAN_EDIT):
        return "Only the workspace's owner or a manager can connect WhatsApp."
    if not (ID_RE.fullmatch(phone_number_id or "") and ID_RE.fullmatch(waba_id or "")):
        return "Meta didn't send back the number's details. Please try again."
    if not re.fullmatch(r"[A-Za-z0-9_\-#.]{10,2000}", code or ""):
        return "Meta didn't send back a sign-up code. Please try again."
    async with db.identity() as q:
        taken = await q.one("SELECT workspace_id FROM whatsapp_route(%(p)s, NULL)", p=phone_number_id)
    if taken and taken["workspace_id"] != session.workspace_id:
        return "This WhatsApp number is already connected to another Callvilo workspace."
    try:
        token = await graph.exchange_code(settings.meta_app_id, settings.meta_app_secret, code)
        await graph.subscribe(token, waba_id)
        pin = None
        if not coexistence:
            pin = "".join(secrets.choice("0123456789") for _ in range(PIN_DIGITS))
            await graph.register(token, phone_number_id, pin)
        details = await graph.phone_details(token, phone_number_id)
    except MetaError as exc:
        log.warning("whatsapp: connecting a number failed: %s", exc)
        return f"Meta didn't finish connecting the number: {exc}"
    synced = None
    if coexistence:
        try:  # within 24 hours of onboarding, once each (Meta): contacts first, then the chat history
            await graph.sync(token, phone_number_id, "smb_app_state_sync")
            await graph.sync(token, phone_number_id, "history")
            synced = now_utc()
        except MetaError as exc:
            log.warning("whatsapp: the contacts and history were not asked for: %s", exc)
    await save_connection(db, settings.secret, session.workspace_id, phone_number_id=phone_number_id, waba_id=waba_id,
                          token=token, pin=pin, details=details, coexistence=coexistence, via="signup",
                          user_id=session.user_id, synced_at=synced)
    async with db.workspace(session.workspace_id, session.user_id) as q:
        await activity.add(q, session, "whatsapp.connected", target=f"WhatsApp {details.get('display_number') or phone_number_id}",
                           after="shared with the WhatsApp Business app" if coexistence else "a new WhatsApp number", ip=ip)
    return ""


async def save_connection(db: Database, secret: bytes, workspace_id, *, phone_number_id: str, waba_id: str, token: str,
                          pin: str | None, details: dict, coexistence: bool, via: str, user_id=None,
                          synced_at: datetime | None = None, employee_id=None) -> dict:
    """Keeps the number and its sealed token (a number connected again gets the new token)."""
    if not TOKEN_RE.fullmatch(token or ""):
        raise ValueError("not a WhatsApp business token")
    async with db.workspace(workspace_id, user_id) as q:
        return await q.one(
            "INSERT INTO whatsapp_numbers (workspace_id, phone_number_id, waba_id, display_number, verified_name,"
            " token, pin, coexistence, connected_via, connected_by, synced_at, employee_id)"
            " VALUES (%(ws)s, %(p)s, %(w)s, %(d)s, %(v)s, %(t)s, %(pin)s, %(co)s, %(via)s, %(by)s, %(synced)s, %(e)s)"
            " ON CONFLICT (phone_number_id) DO UPDATE SET waba_id = EXCLUDED.waba_id,"
            " display_number = EXCLUDED.display_number, verified_name = EXCLUDED.verified_name, token = EXCLUDED.token,"
            " pin = coalesce(EXCLUDED.pin, whatsapp_numbers.pin), coexistence = EXCLUDED.coexistence,"
            " status = 'connected', status_note = '', connected_via = EXCLUDED.connected_via,"
            " connected_by = EXCLUDED.connected_by, synced_at = coalesce(EXCLUDED.synced_at, whatsapp_numbers.synced_at),"
            " employee_id = coalesce(EXCLUDED.employee_id, whatsapp_numbers.employee_id)"
            " WHERE whatsapp_numbers.workspace_id = EXCLUDED.workspace_id RETURNING *",
            p=phone_number_id, w=waba_id, d=clip(details.get("display_number"), 30), v=clip(details.get("verified_name"), 200),
            t=seal(secret, workspace_id, token), pin=seal(secret, workspace_id, pin) if pin else None, co=coexistence,
            via=via, by=user_id, synced=synced_at, e=employee_id)


async def disconnect(db: Database, session: Session, number_id: str, ip: str | None) -> bool:
    """Forgets the number's token on our side (the owner removes our access in Meta Business Suite or the
    WhatsApp Business app). Its chats stay, for the record."""
    if not session.can(*CAN_EDIT):
        return False
    try:
        nid = uuid.UUID(number_id)
    except ValueError:
        return False
    async with db.workspace(session.workspace_id, session.user_id) as q:
        number = await q.one("SELECT * FROM whatsapp_numbers WHERE workspace_id = %(ws)s AND id = %(id)s", id=nid)
        if number is None or number["status"] != "connected":
            return False
        await q.execute("UPDATE whatsapp_numbers SET status = 'disconnected', ai_on = false, token = '\\x00'::bytea,"
                        " status_note = 'Disconnected from Callvilo.' WHERE workspace_id = %(ws)s AND id = %(id)s", id=nid)
        await q.execute("UPDATE whatsapp_chats SET reply_due_at = NULL WHERE workspace_id = %(ws)s AND number_id = %(id)s",
                        id=nid)
        await activity.add(q, session, "whatsapp.disconnected",
                           target=f"WhatsApp {number['display_number'] or number['phone_number_id']}", ip=ip)
    return True
