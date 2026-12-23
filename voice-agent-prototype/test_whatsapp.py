"""WhatsApp AI chat (W2): Meta's webhooks in, the AI's replies out, the team's pages, and Embedded Signup, against
a throwaway database and over HTTP. Meta is faked (dashboard/whatsapp_api.MockGraph) and so is the model
(dashboard/whatsapp_brain.FakeBrain): no request leaves this machine, nothing is paid for.

  - the webhook: Meta's check (hub.verify_token), every POST's signature (X-Hub-Signature-256 under the app
    secret), a message kept once however often Meta sends it, statuses that only move forward;
  - the replies: one reply to a burst of messages, after the wait; the employee's facts and its prompt made
    for chat; the read receipt and typing first; voice notes heard; a model failure tried again;
  - when the AI stays out: AI off, no live employee, the team took over or replied (12 hours), an echo from
    the WhatsApp Business app, a handover asked by the AI ([TEAM]), STOP (one reply, then silence) and START,
    past WhatsApp's 24 hours, too many replies in an hour, a disconnected number;
  - the team: replying (inside the window only), taking over and handing back; viewers read only; another
    workspace sees nothing;
  - the lead, noted from the chat, on the Leads page with a link to the chat;
  - coexistence history kept and never replied to; PARTNER_REMOVED disconnects the number;
  - Embedded Signup's last step: the code exchanged, our app subscribed, a new number registered or a shared
    one's contacts and history asked for, the token sealed to the workspace; Meta's SDK allowed on that page
    only;
  - WHATSAPP=off hides all of it.

Needs the laptop's Postgres (dev/compose.yaml).

    python test_whatsapp.py
"""

import asyncio
import html
import json
import re
import uuid
import warnings
from datetime import datetime, timedelta, timezone

from call_fakes import FakeLLM  # noqa: F401,E402  (sets fake keys first)

import psycopg  # noqa: E402

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import whatsapp, whatsapp_api, whatsapp_brain  # noqa: E402
from dashboard.config import ConfigError, load_dashboard_settings  # noqa: E402
from dashboard.db import Database  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from dashboard.whatsapp_api import MetaError, MockGraph  # noqa: E402
from dashboard.whatsapp_brain import FakeBrain  # noqa: E402
from dashboard.whatsapp_web import pretend_message, signed_post  # noqa: E402
from test_dashboard_auth import ORIGIN, SECRET, post, settings, sign_in  # noqa: E402

failures = 0
APP_SECRET = "0123456789abcdef0123456789abcdef"
VERIFY = "verify-word-for-tests-1234"
PHONE_ID = "106540352242922"
WABA = "102290129340398"
UTC = timezone.utc


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:400]}" if detail != "" and not ok else ""))


def pure() -> None:
    print("the signature")
    body = b'{"object": "whatsapp_business_account"}'
    good = whatsapp_api.sign(APP_SECRET, body)
    check("Meta's signature passes", whatsapp_api.verify_signature(APP_SECRET, body, good))
    check("  a changed body fails", not whatsapp_api.verify_signature(APP_SECRET, body + b" ", good))
    check("  another secret fails", not whatsapp_api.verify_signature("x" * 32, body, good))
    check("  none, or not sha256=, fails", not whatsapp_api.verify_signature(APP_SECRET, body, None)
          and not whatsapp_api.verify_signature(APP_SECRET, body, good[7:]))
    check("  no app secret set: nothing passes", not whatsapp_api.verify_signature("", body, good))

    print("\nthe sealed token")
    ws, other = uuid.uuid4(), uuid.uuid4()
    sealed = whatsapp_api.seal(SECRET.encode(), ws, "EAAtoken123")
    check("opens for its workspace", whatsapp_api.unseal(SECRET.encode(), ws, sealed) == "EAAtoken123")
    check("  not for another workspace, another key, or altered", whatsapp_api.unseal(SECRET.encode(), other, sealed) is None
          and whatsapp_api.unseal(b"y" * 40, ws, sealed) is None
          and whatsapp_api.unseal(SECRET.encode(), ws, sealed[:-1] + bytes([sealed[-1] ^ 1])) is None)
    check("  the token is not in what is stored", b"EAAtoken123" not in sealed)

    print("\nthe message Meta is sent")
    check("to their phone when we have it", whatsapp_api.message_body("Hi", phone="+919800000001", user_id="IN.1")
          == {"messaging_product": "whatsapp", "recipient_type": "individual", "to": "+919800000001", "type": "text",
              "text": {"preview_url": False, "body": "Hi"}})
    check("  else to their BSUID", whatsapp_api.message_body("Hi", user_id="IN.1")["recipient"] == "IN.1")
    check("  at most 4,096 characters", len(whatsapp_api.message_body("x" * 5000, user_id="IN.1")["text"]["body"]) == 4096)

    print("\nreading a message")
    check("text, a button, a choice, a caption, a place", [whatsapp.text_of(m) for m in (
        {"type": "text", "text": {"body": "hi"}}, {"type": "button", "button": {"text": "Yes"}},
        {"type": "interactive", "interactive": {"list_reply": {"title": "Tuesday"}}},
        {"type": "image", "image": {"caption": "my roof"}},
        {"type": "location", "location": {"name": "Home", "address": "MG Road"}})] == ["hi", "Yes", "Tuesday", "my roof",
                                                                                       "Home, MG Road"])
    check("STOP and START, however written", whatsapp.is_stop(" Stop! ") and whatsapp.is_stop("UNSUBSCRIBE")
          and not whatsapp.is_stop("stop calling me so late") and whatsapp.is_start("start"))
    check("phone numbers from wa_id", (whatsapp.phone_of("919800000001"), whatsapp.phone_of(""), whatsapp.phone_of("12"))
          == ("+919800000001", "", ""))

    print("\nthe prompt, made for chat")
    prompt = "# Identity\nYou are Swathi.\n\n# Style\nSpeak in short sentences on the phone.\n\n# Task\nAsk their name.\n"
    made = whatsapp_brain.chat_prompt(prompt)
    check("its phone Style swapped for the chat one, the rest kept", "Speak in short sentences on the phone" not in made
          and "WhatsApp" in made and "# Identity\nYou are Swathi." in made and "# Task\nAsk their name." in made
          and made.index("# Identity") < made.index("# Style") < made.index("# Task"), made)
    check("  a prompt with no Style gets the chat one", "# Style" in whatsapp_brain.chat_prompt("# Identity\nX\n"))
    check("  the chat note comes first", made.startswith(whatsapp_brain.CHAT_NOTE))
    check("  English is the default, Telugu, Tamil and Hindi answered, written the customer's way",
          all(w in whatsapp_brain.CHAT_STYLE for w in ("English is the default", "Telugu, Tamil or Hindi",
                                                       "in English letters", "Never say which language")))
    check("the script of a message: Telugu, Tamil, Hindi, Kannada, Malayalam, English letters none",
          [whatsapp_brain.script_of(t) for t in ("నాకు ధర చెప్పండి", "விலை என்ன", "कीमत क्या है", "ಬೆಲೆ ಏನು", "വില എത്ര",
                                                 "price enti", "")] == ["Telugu", "Tamil", "Hindi", "Kannada", "Malayalam", "", ""])
    check("  a Telugu message with an English word still counts as Telugu",
          whatsapp_brain.script_of("నాకు solar panel కావాలి") == "Telugu")
    lang = whatsapp_brain.message_language
    check("a message's language: Telugu, Tamil and Hindi in English letters are not English (22 Dec chat)",
          [lang(t) for t in ("dhini valla naku enti upayogam", "mee bussiness peru enti ?", "halo unnava?",
                             "enna vilai sollunga", "kitna hai price batao")]
          == [("Telugu", True)] * 3 + [("Tamil", True), ("Hindi", True)])
    check("  an English sentence is English, a short ok or a number can't be told, script is script",
          [lang(t) for t in ("what is the price of a 3kw system", "ok", "6pm", "👍", "నాకు ధర చెప్పండి")]
          == [("English", True), ("", True), ("", True), ("", True), ("Telugu", False)])
    note = whatsapp_brain.language_note
    check("the note: Telugu in English letters is answered in English letters, and held through an ok",
          "Telugu, written in English letters" in note(["dhini valla naku enti upayogam", "ok"])
          and "Never say which language" in note(["ok"]))
    check("  Telugu script answered in script; back to English when they write English; Kannada gets English",
          "in Telugu script" in note(["నాకు ధర చెప్పండి"])
          and note(["naku price enti", "what is the price of a 3kw system"]).startswith("The customer is writing in English")
          and "Reply in English, kindly" in note(["ಬೆಲೆ ಏನು"]) and "English" in note([]))
    text, handoff = whatsapp_brain.clean_reply("Someone will reply here soon. [TEAM]")
    check("[TEAM] taken off, and the chat handed over", (text, handoff) == ("Someone will reply here soon.", True))
    check("  no headings, at most 1,500 characters", whatsapp_brain.clean_reply("## Prices\nRs 5")[0] == "Prices\nRs 5"
          and len(whatsapp_brain.clean_reply("A sentence here. " * 200)[0]) <= 1500)
    rows = [{"direction": "out", "author": "business_app", "kind": "text", "body": "old", "status": "sent"},
            {"direction": "in", "author": "customer", "kind": "text", "body": "hi", "status": "received"},
            {"direction": "in", "author": "customer", "kind": "audio", "body": "", "transcript": "price?", "status": "received"},
            {"direction": "out", "author": "team", "kind": "text", "body": "Rs 5", "status": "sent"},
            {"direction": "out", "author": "ai", "kind": "text", "body": "lost", "status": "failed"},
            {"direction": "in", "author": "customer", "kind": "image", "body": "roof", "status": "received"}]
    check("the history: turns joined, the team marked, failed sends left out, starting with the customer",
          whatsapp_brain.history_messages(rows) == [
              {"role": "user", "content": "hi\n[voice note] price?"},
              {"role": "assistant", "content": "(from the team) Rs 5"},
              {"role": "user", "content": "[sent a photo: roof]"}], whatsapp_brain.history_messages(rows))


def config() -> None:
    print("\nthe settings")
    base = {"DATABASE_URL": "postgresql://x@127.0.0.1/db", "CALLVILO_SECRET": SECRET}
    for label, extra, why in (
            ("mock in production", {"WHATSAPP": "mock"}, "refused in production"),
            ("live without the app's keys", {"WHATSAPP": "live", "SARVAM_API_KEY": "sk_x"}, "META_APP_ID"),
            ("live without a Sarvam key", {"WHATSAPP": "live"}, "SARVAM_API_KEY"),
            ("the fake model in production", {"WHATSAPP": "live", "WHATSAPP_AI": "fake"}, "refused in production"),
            ("an app secret that isn't one", {"META_APP_SECRET": "short"}, "META_APP_SECRET")):
        try:
            load_dashboard_settings({**base, **extra})
            check(f"refused: {label}", False)
        except ConfigError as exc:
            check(f"refused: {label}", why in str(exc), str(exc))
    s = load_dashboard_settings({**base, "WHATSAPP": "live", "SARVAM_API_KEY": "sk_x", "META_APP_ID": "123456",
                                 "META_APP_SECRET": APP_SECRET, "WHATSAPP_VERIFY_TOKEN": VERIFY})
    check("live with them: the secret not in repr", s.whatsapp == "live" and s.whatsapp_ai == "sarvam"
          and APP_SECRET not in repr(s) and VERIFY not in repr(s))
    check("off by default in production", load_dashboard_settings(base).whatsapp == "off")


def db(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        cursor = admin.execute(sql, args)
        return cursor.fetchall() if cursor.description else []


def live_employee(urls, ws) -> uuid.UUID:
    """Swathi, live, with two facts and a name to note."""
    emp = db(urls, "INSERT INTO employees (workspace_id, name, status, languages) VALUES (%s, 'Swathi', 'live',"
                   " '{en}') RETURNING id", ws)[0][0]
    facts = [db(urls, "INSERT INTO facts (workspace_id, employee_id, topic, text) VALUES (%s, %s, %s, %s) RETURNING id",
                ws, emp, topic, text)[0][0]
             for topic, text in (("hours", "Open Monday to Saturday, 9 am to 6 pm."),
                                 ("price", "A 3 kW rooftop system costs about Rs 1.9 lakh before subsidy."))]
    version = db(urls, "INSERT INTO employee_versions (workspace_id, employee_id, n, settings, system_prompt, fact_ids)"
                       " VALUES (%s, %s, 1, %s, %s, %s) RETURNING id", ws, emp,
                 json.dumps({"business": "Example Solar", "details": [{"key": "name", "label": "Name", "ask": "their name"}],
                             "greeting": "Hello", "languages": ["en"]}),
                 "# Identity\nYou are Swathi from Example Solar.\n\n# Style\nOn the phone, two sentences at most.\n\n"
                 "# Task\nAnswer from the FACTS and ask their name.\n\n# Guardrails\nNever promise a saving.", facts)[0][0]
    db(urls, "UPDATE employees SET live_version_id = %s WHERE id = %s", version, emp)
    return emp


class World:
    def __init__(self, urls, client, graph, brain):
        self.urls, self.client, self.graph, self.brain = urls, client, graph, brain

    def hook(self, payload: dict, secret: str = APP_SECRET):
        body, headers = signed_post(secret, payload)
        return self.client.post("/whatsapp/webhook", content=body, headers=headers)

    def say(self, text: str, user: str = "IN.111", name: str = "Kiran", kind: str = "text", wa_id: str = "919800000111",
            wamid: str | None = None, phone_id: str = PHONE_ID, at: int | None = None):
        return self.hook(pretend_message(phone_id, name, user, text, kind=kind, wa_id=wa_id, wamid=wamid, at=at))

    def run(self, step):
        async def go():
            database = Database(self.urls.dashboard)
            await database.open()
            try:
                return await step(database)
            finally:
                await database.close()
        return asyncio.run(go())

    def replies(self, seconds: float = 5, now: datetime | None = None) -> list[str]:
        when = now or datetime.now(UTC) + timedelta(seconds=seconds)
        return self.run(lambda d: whatsapp_brain.reply_once(d, self.graph, self.brain, SECRET.encode(), now=when))

    def leads(self, minutes: float = 11) -> list[str]:
        when = datetime.now(UTC) + timedelta(minutes=minutes)
        return self.run(lambda d: whatsapp_brain.leads_once(d, self.brain, now=when))

    def chat(self, user: str = "IN.111") -> dict:
        rows = db(self.urls, "SELECT id, reply_due_at, ai_paused_until, paused_why, opted_out_at, unread, phone, name"
                             " FROM whatsapp_chats WHERE user_id = %s", user)
        if not rows:
            return {}
        keys = ("id", "reply_due_at", "ai_paused_until", "paused_why", "opted_out_at", "unread", "phone", "name")
        return dict(zip(keys, rows[0]))

    def thread(self, user: str = "IN.111") -> list[tuple]:
        return db(self.urls, "SELECT m.author, m.body, m.status FROM whatsapp_messages m JOIN whatsapp_chats c"
                             " ON c.id = m.chat_id WHERE c.user_id = %s ORDER BY m.at, m.created_at", user)

    def texts_to(self, recipient: str) -> list[str]:
        return [t["text"]["body"] for t in self.graph.texts() if t.get("to") == recipient or t.get("recipient") == recipient]


def webhook_and_replies(w: World, ws, number_id) -> None:
    urls, client = w.urls, w.client
    print("\nMeta's check of the webhook")
    r = client.get("/whatsapp/webhook", params={"hub.mode": "subscribe", "hub.verify_token": VERIFY, "hub.challenge": "1158201444"})
    check("the right word: the challenge back", r.status_code == 200 and r.text == "1158201444", r.text)
    r = client.get("/whatsapp/webhook", params={"hub.mode": "subscribe", "hub.verify_token": "nope", "hub.challenge": "1"})
    check("  a wrong one: refused", r.status_code == 403)

    print("\nwebhooks: signed, or refused before they are read")
    payload = pretend_message(PHONE_ID, "Kiran", "IN.111", "hello")
    body = json.dumps(payload).encode()
    r = client.post("/whatsapp/webhook", content=body, headers={"content-type": "application/json"})
    check("unsigned: 401, nothing kept", r.status_code == 401 and not db(urls, "SELECT 1 FROM whatsapp_messages"))
    r = w.hook(payload, secret="f" * 32)
    check("signed with another secret: 401, nothing kept", r.status_code == 401 and not db(urls, "SELECT 1 FROM whatsapp_messages"))
    r = w.say("hello", phone_id="999999999")
    check("signed, for a number we don't have: 200, nothing kept", r.status_code == 200
          and not db(urls, "SELECT 1 FROM whatsapp_messages"))

    print("\na customer writes; AI replies are still off")
    r = w.say("Hi, what are your timings?", wamid="wamid.A1")
    chat = w.chat()
    check("kept, their chat made with their name and number", r.status_code == 200 and chat.get("name") == "Kiran"
          and chat.get("phone") == "+919800000111" and chat.get("unread") == 1, chat)
    check("  a reply due in about 3 seconds", chat["reply_due_at"] is not None
          and timedelta(0) < chat["reply_due_at"] - datetime.now(UTC) <= timedelta(seconds=4))
    w.say("Hi, what are your timings?", wamid="wamid.A1")
    check("Meta sending it again: kept once", len(w.thread()) == 1, w.thread())
    done = w.replies()
    check("AI off: no reply, left for the team", w.graph.texts() == [] and "AI replies off" in " ".join(done), done)
    check("  the reply no longer due", w.chat()["reply_due_at"] is None)

    print("\nturning AI replies on")
    r = post(client, f"/whatsapp/numbers/{number_id}", {"employee_id": "", "ai_on": "1"})
    check("refused without a live employee, said why", r.status_code == 303 and "live+employee" in r.headers["location"]
          and db(urls, "SELECT ai_on FROM whatsapp_numbers")[0][0] is False, r.headers.get("location"))
    emp = live_employee(urls, ws)
    r = post(client, f"/whatsapp/numbers/{number_id}", {"employee_id": str(emp), "ai_on": "1"})
    check("with Swathi: saved, and logged", r.status_code == 303 and r.headers["location"] == "/whatsapp?done=saved"
          and db(urls, "SELECT ai_on, employee_id FROM whatsapp_numbers")[0] == (True, emp)
          and db(urls, "SELECT count(*) FROM activity_log WHERE action = 'whatsapp.number'")[0][0] == 1)

    print("\nthe AI replies")
    w.say("And how much is a 3 kW system?", wamid="wamid.A2")
    w.say("for my house", wamid="wamid.A3")
    early = w.replies(seconds=1)
    check("not before the wait", early == [] and w.graph.texts() == [], early)
    done = w.replies()
    texts = w.texts_to("+919800000111")
    check("one reply to the burst, to their phone number", len(texts) == 1 and "for my house" in texts[0], (done, texts))
    asked = w.brain.asked[-1]
    system = asked[0]["content"]
    check("the model got the chat prompt, its facts and the time, not the phone style",
          "WhatsApp" in system and "On the phone, two sentences at most" not in system and "Rs 1.9 lakh" in system
          and "Open Monday to Saturday" in system and "India time" in system and "Never promise a saving" in system, system[:600])
    check("  and the whole chat, the customer's messages joined", asked[1:] == [
        {"role": "user", "content": "Hi, what are your timings?\nAnd how much is a 3 kW system?\nfor my house"}], asked[1:])
    reads = [d for what, d in w.graph.sent if what == "read"]
    check("marked read, with typing, on their last message", reads and reads[-1] == {"from": PHONE_ID, "wamid": "wamid.A3",
                                                                                   "typing": True}, reads)
    check("the AI's message kept, sent", w.thread()[-1][0] == "ai" and w.thread()[-1][2] == "sent", w.thread())

    print("\nstatuses from Meta")
    wamid = db(urls, "SELECT wamid FROM whatsapp_messages WHERE author = 'ai'")[0][0]

    def status(st: str, **extra):
        return w.hook({"object": "whatsapp_business_account", "entry": [{"id": WABA, "changes": [{"field": "messages", "value": {
            "messaging_product": "whatsapp", "metadata": {"display_phone_number": "15550000000", "phone_number_id": PHONE_ID},
            "statuses": [{"id": wamid, "status": st, "timestamp": "1765800000", "recipient_user_id": "IN.111", **extra}]}}]}]})
    status("delivered", pricing={"billable": False, "pricing_model": "PMP", "category": "service"})
    status("sent")
    check("delivered, then a late 'sent': stays delivered, its category kept", db(
        urls, "SELECT status, category, billable FROM whatsapp_messages WHERE wamid = %s", wamid) == [("delivered", "service", False)])
    status("read")
    check("  read", db(urls, "SELECT status FROM whatsapp_messages WHERE wamid = %s", wamid) == [("read",)])

    print("\na voice note")
    w.say("", kind="audio", wamid="wamid.V1")
    w.replies()
    heard = db(urls, "SELECT transcript FROM whatsapp_messages WHERE wamid = 'wamid.V1'")
    check("fetched from Meta and heard, the words kept", heard == [("(the words of a voice note: test)",)]
          and any(what == "media" for what, _ in w.graph.sent) and w.brain.heard[-1][1].startswith("audio/ogg"), heard)
    check("  the model read it as a voice note", "[voice note] (the words of a voice note: test)"
          in w.brain.asked[-1][-1]["content"], w.brain.asked[-1][-1])

    print("\nthe model fails")
    w.brain.fail_next = 1
    w.say("Are you open on Sunday?", wamid="wamid.F1")
    before = len(w.graph.texts())
    done = w.replies()
    check("no reply sent, tried again in 30 s", len(w.graph.texts()) == before and "trying again" in " ".join(done)
          and w.chat()["reply_due_at"] is not None, done)
    done = w.replies(seconds=40)
    check("  the next try replies", len(w.graph.texts()) == before + 1, done)

    print("\nthe AI hands a chat to the team")
    w.say("I want to talk to a person please", wamid="wamid.H1")
    w.replies()
    chat = w.chat()
    check("its reply sent without [TEAM]; the chat waits for the team", w.texts_to("+919800000111")[-1]
          == "Sure, someone from our team will reply here soon." and chat["paused_why"] == "handoff"
          and chat["ai_paused_until"].year == 9999, chat)
    w.say("hello?", wamid="wamid.H2")
    n = len(w.graph.texts())
    w.replies()
    check("  the AI stays out after that", len(w.graph.texts()) == n)
    page = client.get("/whatsapp").text
    check("  /whatsapp says a chat waits for the team", "1 chat is waiting for your team" in page and "Wants a person" in page)
    waiting = client.get("/whatsapp?show=waiting").text
    rows = lambda text: text.count('<a class="wa-row')  # noqa: E731
    check("  Waiting shows only it; Leads none yet; an unknown filter shows all",
          rows(waiting) == 1 and "Wants a person" in waiting
          and "No chats here." in client.get("/whatsapp?show=leads").text
          and rows(client.get("/whatsapp?show=nope").text) == rows(page),
          (rows(waiting), rows(page)))
    chat_id = chat["id"]
    r = post(client, f"/whatsapp/chats/{chat_id}/hand-back", {})
    check("handed back: the AI answers the next message", r.status_code == 303 and w.chat()["ai_paused_until"] is None)
    w.say("ok what about subsidy?", wamid="wamid.H3")
    w.replies()
    check("  it does", len(w.graph.texts()) == n + 1)

    print("\nthe team replies from the dashboard")
    r = post(client, f"/whatsapp/chats/{chat_id}/reply", {"text": "Hi Kiran, this is Ravi from the office."})
    check("sent, kept as the team's, logged", r.status_code == 303 and "error" not in r.headers["location"]
          and w.texts_to("+919800000111")[-1] == "Hi Kiran, this is Ravi from the office."
          and w.thread()[-1][0] == "team" and db(urls, "SELECT count(*) FROM activity_log WHERE action = 'whatsapp.reply'")[0][0] == 1)
    chat = w.chat()
    check("  the AI stays out about 12 hours", chat["paused_why"] == "team" and timedelta(hours=11, minutes=59)
          < chat["ai_paused_until"] - datetime.now(UTC) <= timedelta(hours=12), chat)
    w.say("thanks Ravi", wamid="wamid.T1")
    n = len(w.graph.texts())
    w.replies()
    check("  their answer is left to the team", len(w.graph.texts()) == n)
    r = post(client, f"/whatsapp/chats/{chat_id}/reply", {"text": ""})
    check("an empty reply: refused, said why", "Write+a+message" in r.headers["location"])
    r = post(client, f"/whatsapp/chats/{chat_id}/reply", {"text": "x"}, csrf=False)
    check("without the form's token: refused", r.status_code == 403)
    post(client, f"/whatsapp/chats/{chat_id}/hand-back", {})
    r = post(client, f"/whatsapp/chats/{chat_id}/take-over", {})
    check("taken over: the AI stays out until handed back", r.status_code == 303
          and w.chat()["ai_paused_until"].year == 9999 and w.chat()["paused_why"] == "team")
    post(client, f"/whatsapp/chats/{chat_id}/hand-back", {})

    print("\nthe owner replies from the WhatsApp Business app (an echo)")
    w.say("is anyone there", wamid="wamid.E0")
    w.hook({"object": "whatsapp_business_account", "entry": [{"id": WABA, "changes": [{"field": "smb_message_echoes", "value": {
        "messaging_product": "whatsapp", "metadata": {"display_phone_number": "15550000000", "phone_number_id": PHONE_ID},
        "contacts": [{"wa_id": "919800000111", "user_id": "IN.111"}],
        "message_echoes": [{"from": "15550000000", "to": "919800000111", "to_user_id": "IN.111", "id": "wamid.E1",
                            "timestamp": str(int(datetime.now(UTC).timestamp())), "type": "text",
                            "text": {"body": "Yes, I'm here - Suresh"}}]}}]}]})
    n = len(w.graph.texts())
    w.replies()
    chat = w.chat()
    check("kept as the business app's, the AI's pending reply dropped, the AI out 12 hours",
          w.thread()[-1][:2] == ("business_app", "Yes, I'm here - Suresh") and len(w.graph.texts()) == n
          and chat["paused_why"] == "business_app" and chat["reply_due_at"] is None, (w.thread()[-1], chat))
    post(client, f"/whatsapp/chats/{chat_id}/hand-back", {})

    print("\nSTOP and START")
    w.say("STOP", wamid="wamid.S1")
    w.replies()
    check("STOP: one reply saying so", w.texts_to("+919800000111")[-1] == whatsapp.OPTED_OUT_TEXT
          and w.chat()["opted_out_at"] is not None)
    w.say("hello again", wamid="wamid.S2")
    n = len(w.graph.texts())
    w.replies()
    check("  then nothing, whatever they write", len(w.graph.texts()) == n)
    r = post(client, f"/whatsapp/chats/{chat_id}/reply", {"text": "hi"})
    check("  the team can't message them either", "sent+STOP" in r.headers["location"] and len(w.graph.texts()) == n)
    w.say("START", wamid="wamid.S3")
    w.replies()
    check("START: the AI answers again", len(w.graph.texts()) == n + 1 and w.chat()["opted_out_at"] is None)

    print("\nWhatsApp's 24 hours")
    w.say("one more question", user="IN.222", name="Asha", wa_id="919800000222", wamid="wamid.W1")
    db(urls, "UPDATE whatsapp_chats SET last_in_at = now() - interval '25 hours' WHERE user_id = 'IN.222'")
    n = len(w.graph.texts())
    done = w.replies()
    check("past 24 hours: the AI doesn't reply", len(w.graph.texts()) == n and "past 24 hours" in " ".join(done), done)
    asha = w.chat("IN.222")["id"]
    r = post(client, f"/whatsapp/chats/{asha}/reply", {"text": "Hello Asha"})
    check("  nor can the team, said why", "within+24+hours" in r.headers["location"] and len(w.graph.texts()) == n)
    check("  the chat page says so", "only allows replies within 24 hours" in html.unescape(client.get(f"/whatsapp/chats/{asha}").text))

    print("\ntoo many replies in an hour")
    db(urls, "INSERT INTO whatsapp_messages (workspace_id, chat_id, direction, author, body, status, at)"
             " SELECT workspace_id, id, 'out', 'ai', 'x', 'sent', now() - interval '10 minutes'"
             " FROM whatsapp_chats, generate_series(1, %s) WHERE user_id = 'IN.111'", whatsapp_brain.CHAT_HOURLY_CAP)
    w.say("again", wamid="wamid.L1")
    n = len(w.graph.texts())
    w.replies()
    chat = w.chat()
    check("the AI stops in that chat for an hour", len(w.graph.texts()) == n and chat["paused_why"] == "limit"
          and timedelta(minutes=59) < chat["ai_paused_until"] - datetime.now(UTC) <= timedelta(hours=1, minutes=1), chat)
    db(urls, "DELETE FROM whatsapp_messages WHERE body = 'x' AND author = 'ai'")
    post(client, f"/whatsapp/chats/{chat_id}/hand-back", {})

    print("\nMeta refuses our token")
    w.graph.fail += [None, MetaError("Meta refused the message: Error validating access token (code 190)", code=190,
                                     status=401)]  # the read receipt goes through; the reply is refused
    w.say("are you there", wamid="wamid.R1")
    w.replies()
    check("kept as not sent, with why; the number marked to connect again",
          w.thread()[-1][0] == "ai" and w.thread()[-1][2] == "failed"
          and "Connect it again" in db(urls, "SELECT status_note FROM whatsapp_numbers")[0][0])
    page = html.unescape(client.get(f"/whatsapp/chats/{chat_id}").text)
    check("  the chat page shows it wasn't sent", "not sent: Meta refused the message" in page)
    db(urls, "UPDATE whatsapp_numbers SET status_note = ''")


def leads_and_pages(w: World, sender, ws) -> None:
    urls, client = w.urls, w.client
    print("\nthe lead, noted from the chat")
    w.say("my name is Kiran by the way", wamid="wamid.N1")
    w.replies()
    check("not before they go quiet", w.leads(minutes=5) == [] and not db(urls, "SELECT 1 FROM leads"))
    done = w.leads()
    rows = db(urls, "SELECT l.fields, l.outcome, l.caller_number, l.call_id, c.user_id, c.summary FROM leads l"
                    " JOIN whatsapp_chats c ON c.id = l.wa_chat_id WHERE c.user_id = 'IN.111'")
    check("noted: their name, the outcome, their number, the chat (not a call)", rows == [
        ({"name": "Kiran"}, "just_asking", "+919800000111", None, "IN.111", "Chatted on WhatsApp.")], (done, rows))
    check("  never queued for an AI call back", not db(urls, "SELECT 1 FROM outbound_calls"))
    page = client.get("/leads").text
    chat_id = w.chat()["id"]
    check("on Leads, marked WhatsApp, linked to the chat", f'href="/whatsapp/chats/{chat_id}"' in page and "chip-wa" in page)
    db(urls, "UPDATE leads SET done = true, done_at = now(), fields = '{\"name\": \"K. Rao\"}' WHERE wa_chat_id = %s", chat_id)
    w.say("thanks", wamid="wamid.N2")
    w.replies()
    w.leads()
    check("a lead the team marked done: left alone", db(urls, "SELECT fields FROM leads WHERE wa_chat_id = %s", chat_id)
          == [({"name": "K. Rao"},)])

    print("\nthe pages")
    page = client.get("/whatsapp").text
    check("/whatsapp: in the sidebar, the number, the chats", 'href="/whatsapp"' in page and "AI replies on" in page
          and "Asha" in page and "K. Rao" in page, page[:300])
    page = html.unescape(client.get(f"/whatsapp/chats/{chat_id}").text)
    check("a chat: the thread, who wrote each, the lead, the reply box", "Hi Kiran, this is Ravi from the office." in page
          and "WhatsApp Business app" in page and "K. Rao" in page and 'name="text"' in page and "Voice note" in page)
    check("  opening it clears its unread count", w.chat()["unread"] == 0)
    check("  not a chat id: 404", client.get("/whatsapp/chats/nope").status_code == 404)

    print("\nviewers read; another workspace sees nothing")
    user = db(urls, "SELECT id FROM users WHERE phone = '+919800000081'")[0][0]
    db(urls, "UPDATE memberships SET role = 'viewer' WHERE user_id = %s", user)
    page = html.unescape(client.get(f"/whatsapp/chats/{chat_id}").text)
    check("a viewer sees the chat, with no reply box or take over", "Hi Kiran" in page and 'name="text"' not in page
          and "Take over" not in page)
    r = post(client, f"/whatsapp/chats/{chat_id}/take-over", {})
    check("  and can't take it over, or change the number", r.status_code == 403 and "manager" in html.unescape(post(
        client, f"/whatsapp/numbers/{db(urls, 'SELECT id FROM whatsapp_numbers')[0][0]}",
        {"employee_id": "", "ai_on": "0"}).headers["location"].replace("+", " ")))
    db(urls, "UPDATE memberships SET role = 'owner' WHERE user_id = %s", user)
    other = TestClient(w.client.app, follow_redirects=False)  # the app already started: no second start-up
    if True:
        sign_in(other, sender, "9800000082")
        check("another workspace: no such chat", other.get(f"/whatsapp/chats/{chat_id}").status_code == 404
              and "Kiran" not in other.get("/whatsapp").text)


def coexistence_and_signup(w: World, sender) -> None:
    urls, client = w.urls, w.client
    print("\nhistory from the WhatsApp Business app")
    w.hook({"object": "whatsapp_business_account", "entry": [{"id": WABA, "changes": [{"field": "history", "value": {
        "messaging_product": "whatsapp", "metadata": {"display_phone_number": "15550000000", "phone_number_id": PHONE_ID},
        "history": [{"metadata": {"phase": 0, "chunk_order": 1, "progress": 100}, "threads": [{
            "id": "919800000333", "context": {"wa_id": "919800000333", "user_id": "IN.333"},
            "messages": [
                {"from": "919800000333", "from_user_id": "IN.333", "id": "wamid.HI1", "timestamp": "1765000000",
                 "type": "text", "text": {"body": "Do you install in Guntur?"}, "history_context": {"status": "READ"}},
                {"from": "15550000000", "id": "wamid.HI2", "timestamp": "1765000100", "type": "text",
                 "text": {"body": "Yes we do."}, "history_context": {"status": "READ"}}]}]}]}}]}]})
    check("kept as history, both sides", w.thread("IN.333") == [("customer", "Do you install in Guntur?", "received"),
                                                               ("business_app", "Yes we do.", "sent")], w.thread("IN.333"))
    check("  never replied to", w.chat("IN.333")["reply_due_at"] is None)

    print("\nthe owner disconnects us (PARTNER_REMOVED)")
    w.hook({"object": "whatsapp_business_account", "entry": [{"id": "1", "changes": [{"field": "account_update", "value": {
        "event": "PARTNER_REMOVED", "waba_info": {"waba_id": WABA, "owner_business_id": "1"}}}]}]})
    check("the number marked disconnected", db(urls, "SELECT status FROM whatsapp_numbers") == [("disconnected",)])
    w.say("hello?", wamid="wamid.D1")
    n = len(w.graph.texts())
    done = w.replies()
    check("  nothing sent from it", len(w.graph.texts()) == n and "disconnected" in " ".join(done), done)

    print("\nEmbedded Signup")
    page = client.get("/whatsapp/connect")
    csp = page.headers.get("content-security-policy", "")
    check("the connect page: two ways, Meta's SDK allowed there only", 'data-wa-launch="app"' in page.text
          and 'data-wa-launch="new"' in page.text and "connect.facebook.net" in csp
          and "facebook" not in client.get("/whatsapp").headers.get("content-security-policy", ""))
    r = post(client, "/whatsapp/connect", {"code": "AQBcode1234567890", "phone_number_id": "555555555", "waba_id": "666666666"},
             csrf=False)
    check("without the form's token: refused", r.status_code == 403)
    w.graph.sent.clear()
    r = post(client, "/whatsapp/connect", {"code": "AQBcode1234567890", "phone_number_id": "555555555",
                                           "waba_id": "666666666", "coexistence": "0"})
    steps = [what for what, _ in w.graph.sent]
    check("a new number: code exchanged, our app subscribed, the number registered with a 6-digit PIN",
          r.status_code == 200 and r.json() == {"ok": True, "error": ""}
          and steps == ["exchange", "subscribe", "register", "details"]
          and w.graph.sent[2][1]["pin_digits"] == 6, (r.text, steps))
    row = db(urls, "SELECT workspace_id, token, pin, connected_via, coexistence FROM whatsapp_numbers WHERE phone_number_id = '555555555'")[0]
    check("  kept, its token and PIN sealed to the workspace", row[3:] == ("signup", False)
          and (whatsapp_api.unseal(SECRET.encode(), row[0], row[1]) or "").startswith("MOCKTOKEN")
          and len(whatsapp_api.unseal(SECRET.encode(), row[0], row[2]) or "") == 6 and b"MOCKTOKEN" not in bytes(row[1]))
    w.graph.sent.clear()
    r = post(client, "/whatsapp/connect", {"code": "AQBcode0987654321", "phone_number_id": "777777777",
                                           "waba_id": "888888888", "coexistence": "1"})
    steps = [(what, d.get("kind")) for what, d in w.graph.sent]
    check("a WhatsApp Business app number: not registered; contacts, then history, asked for",
          r.json()["ok"] and steps == [("exchange", None), ("subscribe", None), ("details", None),
                                       ("sync", "smb_app_state_sync"), ("sync", "history")]
          and db(urls, "SELECT coexistence, synced_at IS NOT NULL FROM whatsapp_numbers WHERE phone_number_id = '777777777'")
          == [(True, True)], steps)
    w.graph.fail.append(MetaError("Meta refused the sign-up code: expired (code 100)", code=100, status=400))
    r = post(client, "/whatsapp/connect", {"code": "AQBcodeexpired123", "phone_number_id": "999999991", "waba_id": "999999992"})
    check("Meta refuses the code: said why, nothing kept", r.status_code == 400 and "expired" in r.json()["error"]
          and not db(urls, "SELECT 1 FROM whatsapp_numbers WHERE phone_number_id = '999999991'"))
    other = TestClient(w.client.app, follow_redirects=False)
    if True:
        sign_in(other, sender, "9800000083")
        r = post(other, "/whatsapp/connect", {"code": "AQBcode1111111111", "phone_number_id": "555555555", "waba_id": "666666666"})
        check("a number another workspace has: refused", r.status_code == 400 and "another Callvilo workspace" in r.json()["error"])
    check("connections logged", db(urls, "SELECT count(*) FROM activity_log WHERE action = 'whatsapp.connected'")[0][0] == 2)


def skip_list(w: World, sender, ws) -> None:
    """Settings > "Numbers the AI doesn't answer" (dashboard/ai_skip.py, migrations/0047)."""
    urls, client = w.urls, w.client
    print("\nnumbers the AI doesn't answer")
    db(urls, "UPDATE whatsapp_numbers SET status = 'connected', ai_on = true")
    check("the Settings section, empty", "Numbers the AI doesn't answer" in html.unescape(client.get("/settings").text)
          and "The AI answers everyone." in client.get("/settings").text)
    r = post(client, "/settings/no-ai/add", {"numbers": "98000 00888\n+91 98000 00444, 098000 00888", "note": "  Family  "})
    check("two numbers added from a paste (one typed twice), with their note, and logged", r.status_code == 303
          and "added=2" in r.headers["location"]
          and sorted(db(urls, "SELECT number, note FROM ai_skip_numbers WHERE workspace_id = %s", ws))
          == [("+919800000444", "Family"), ("+919800000888", "Family")]
          and db(urls, "SELECT target FROM activity_log WHERE action = 'ai_skip.added'") == [("2 numbers",)])
    text = html.unescape(client.get("/settings").text)
    check("  shown masked, with the note", '<td class="cell-phone">+91 98••• ••888</td>' in text and "Family" in text)
    r = post(client, "/settings/no-ai/add", {"numbers": "98000 00555\n12345"})
    check("a line that isn't a number: nothing added, said which", r.status_code == 400
          and "“12345” isn't a 10-digit mobile number" in html.unescape(r.text)
          and len(db(urls, "SELECT 1 FROM ai_skip_numbers")) == 2)

    print("\nWhatsApp: a listed customer gets no AI reply")
    n = len(w.graph.texts())
    w.say("hi da, call me", user="IN.888", name="Amma", wa_id="919800000888", wamid="wamid.SKIP1")
    done = w.replies()
    check("no reply, left for the team", len(w.graph.texts()) == n and any("doesn't answer" in d for d in done), done)
    check("  the message is still kept", w.thread("IN.888") == [("customer", "hi da, call me", "received")])
    check("  and no lead made from the chat", any("no lead" in d for d in w.leads())
          and not db(urls, "SELECT 1 FROM leads l JOIN whatsapp_chats c ON c.id = l.wa_chat_id WHERE c.user_id = 'IN.888'"))
    w.say("what are your timings?", user="IN.889", name="New", wa_id="919800000889", wamid="wamid.SKIP2")
    w.replies()
    check("a new number: answered as before", len(w.texts_to("+919800000889")) == 1)

    print("\ncalls: the agent's look-up")
    db(urls, "INSERT INTO phone_numbers (workspace_id, e164, provider, status) VALUES (%s, '+918000000777', 'vobiz', 'active')", ws)
    with psycopg.connect(urls.agent) as conn:
        listed = sorted(r[0] for r in conn.execute("SELECT * FROM ai_skip_list('+918000000777')").fetchall())
        other = conn.execute("SELECT * FROM ai_skip_list('+918000000999')").fetchall()
    check("the dialled number's list, for the agent; a number nobody has: none",
          listed == ["+919800000444", "+919800000888"] and other == [], listed)
    with psycopg.connect(urls.agent) as conn:
        try:
            conn.execute("SELECT * FROM ai_skip_numbers").fetchall()
            read = True
        except psycopg.Error:
            read = False
    check("  the agent can't read the table itself", not read)
    with psycopg.connect(urls.dashboard) as conn:
        conn.execute("SELECT set_config('app.workspace_id', gen_random_uuid()::text, false)")
        seen = conn.execute("SELECT count(*) FROM ai_skip_numbers").fetchone()[0]
    check("another workspace sees none of it", seen == 0)

    r = post(client, "/settings/no-ai/remove", {"number": "+919800000888"})
    check("removed: the AI answers them again, and logged", r.status_code == 303
          and len(db(urls, "SELECT 1 FROM ai_skip_numbers")) == 1
          and db(urls, "SELECT count(*) FROM activity_log WHERE action = 'ai_skip.removed'")[0][0] == 1)
    db(urls, "UPDATE memberships SET role = 'viewer' WHERE workspace_id = %s", ws)
    text = client.get("/settings").text
    check("a viewer sees the list, no forms", 'action="/settings/no-ai/add"' not in text
          and "Only the workspace's owner or a manager can change this list." in html.unescape(text))
    check("  and adds nothing if they post", post(client, "/settings/no-ai/add", {"numbers": "9800000666"}).status_code == 400
          and len(db(urls, "SELECT 1 FROM ai_skip_numbers")) == 1)
    db(urls, "UPDATE memberships SET role = 'owner' WHERE workspace_id = %s", ws)
    check("no CSRF token: refused", post(client, "/settings/no-ai/add", {"numbers": "9800000666"}, csrf=False).status_code == 403)


def main() -> None:
    pure()
    config()
    sender = FakeSender()
    with throwaway_database() as urls:
        graph, brain = MockGraph(), FakeBrain()
        extra = {"META_APP_SECRET": APP_SECRET, "WHATSAPP_VERIFY_TOKEN": VERIFY, "META_APP_ID": "123456789",
                 "META_CONFIG_ID": "987654321"}
        app = create_app(settings(urls.dashboard, **extra), sender=sender, graph=graph, brain=brain,
                         watch_whatsapp=False, watch_notices=False)
        with TestClient(app, follow_redirects=False) as client:
            sign_in(client, sender, "9800000081")
            ws = db(urls, "SELECT workspace_id FROM memberships m JOIN users u ON u.id = m.user_id"
                          " WHERE u.phone = '+919800000081'")[0][0]
            check("\nno number yet: the page offers to connect one", "Connect WhatsApp" in client.get("/whatsapp").text)
            r = post(client, "/whatsapp/test-number", {})
            check("a pretend number (test mode)", r.status_code == 303 and len(db(urls, "SELECT 1 FROM whatsapp_numbers")) == 1)
            db(urls, "UPDATE whatsapp_numbers SET phone_number_id = %s, waba_id = %s", PHONE_ID, WABA)
            number_id = db(urls, "SELECT id FROM whatsapp_numbers")[0][0]
            w = World(urls, client, graph, brain)
            webhook_and_replies(w, ws, number_id)
            leads_and_pages(w, sender, ws)
            coexistence_and_signup(w, sender)
            skip_list(w, sender, ws)

        print("\nWHATSAPP=off")
        off = create_app(settings(urls.dashboard, WHATSAPP="off", **extra), sender=sender, watch_notices=False)
        with TestClient(off, follow_redirects=False) as client:
            sign_in(client, sender, "9800000081")
            check("no page, no webhook, not in the sidebar", client.get("/whatsapp").status_code == 404
                  and client.get("/whatsapp/webhook", params={"hub.mode": "subscribe", "hub.verify_token": VERIFY}).status_code == 404
                  and 'href="/whatsapp"' not in client.get("/").text)
    print(f"\n{'all passed' if not failures else f'{failures} FAILED'}")
    raise SystemExit(1 if failures else 0)


if __name__ == "__main__":
    main()
