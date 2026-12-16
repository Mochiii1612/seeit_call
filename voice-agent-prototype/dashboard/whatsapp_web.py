"""The WhatsApp pages and Meta's webhook (W2), added to the dashboard app by web.py:

    GET  /whatsapp/webhook                 Meta's check of the webhook: answers hub.challenge when
                                           hub.verify_token is WHATSAPP_VERIFY_TOKEN
    POST /whatsapp/webhook                 Meta's webhooks, signed (X-Hub-Signature-256 under META_APP_SECRET);
                                           anything unsigned or wrongly signed is refused before it is read
    GET  /whatsapp                         the numbers (who answers, AI on or off) and the chats
    GET  /whatsapp/chats/<id>              one chat: the thread, reply, take over, hand back
    POST /whatsapp/chats/<id>/reply | /take-over | /hand-back
    POST /whatsapp/numbers/<id>            the employee on a number and AI replies on or off
    POST /whatsapp/numbers/<id>/disconnect
    GET  /whatsapp/connect                 Embedded Signup (needs META_APP_ID and META_CONFIG_ID): the only page
                                           that loads anything from another site (Meta's SDK), so only its
                                           Content-Security-Policy allows facebook.com
    POST /whatsapp/connect                 what the signup gave the page, finished on the server
    POST /whatsapp/test-number, /whatsapp/test-message
                                           WHATSAPP=mock only (a laptop): a pretend number, and a pretend customer
                                           writing to it, so every screen can be tried with nothing sent anywhere

All of it 404s with WHATSAPP=off.
"""

from __future__ import annotations

import json
import logging
import secrets
import time
import uuid
from datetime import datetime, timezone
from urllib.parse import urlencode

from fastapi import Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse, Response

from dashboard import whatsapp
from dashboard.whatsapp_api import VERSION, sign, verify_signature

log = logging.getLogger(__name__)
MAX_WEBHOOK_BYTES = 5 * 1024 * 1024
META_CSP = ("default-src 'self'; img-src 'self' data: https://*.facebook.com https://*.fbcdn.net; style-src 'self'; "
            "script-src 'self' https://connect.facebook.net; frame-src https://*.facebook.com; "
            "connect-src 'self' https://*.facebook.com https://connect.facebook.net; font-src 'self'; "
            "form-action 'self'; frame-ancestors 'none'; base-uri 'none'")
DONE = {"connected": "Your WhatsApp number is connected. Choose who answers on it, then turn AI replies on.",
        "saved": "Saved.", "disconnected": "Disconnected. Nothing more is sent from this number.",
        "test-number": "A pretend number was added (test mode: nothing is sent anywhere).",
        "test-message": "A pretend customer message came in. The AI replies in a few seconds: reload to see it."}
# The chat list's filters (?show=): all, waiting for the team, with new messages, became leads.
SHOWS = ("waiting", "new", "leads")


def add_routes(app, h) -> None:
    """`h`: what web.py's pages use (db, settings, graph, form, render, shell, app_session, refused,
    forbidden, client_ip)."""
    settings, db = h.settings, h.db
    on = settings.whatsapp != "off"
    test_mode = settings.whatsapp == "mock" and not settings.production

    async def signed(request: Request):
        session = await h.app_session(request)
        if session is None:
            return RedirectResponse("/login", status_code=303)
        return session

    async def posted(request: Request):
        """(session, fields) for a WhatsApp form, or (None, the response to give)."""
        if not on:
            return None, Response(status_code=404)
        fields = await h.form(request, 8192)
        if fields is None:
            return None, h.forbidden()
        session = await h.app_session(request)
        if session is None:
            return None, RedirectResponse("/login", status_code=303)
        return session, fields

    # ------------------------------------------------------------------ Meta's webhook

    @app.get("/whatsapp/webhook")
    async def webhook_check(request: Request) -> Response:
        if not on or not settings.whatsapp_verify_token:
            return Response(status_code=404)
        p = request.query_params
        given = p.get("hub.verify_token", "")
        if p.get("hub.mode") == "subscribe" and secrets.compare_digest(given.encode(), settings.whatsapp_verify_token.encode()):
            return PlainTextResponse(p.get("hub.challenge", "")[:200])
        return Response(status_code=403)

    @app.post("/whatsapp/webhook")
    async def webhook(request: Request) -> Response:
        if not on:
            return Response(status_code=404)
        if not settings.meta_app_secret:
            log.warning("whatsapp: a webhook came, but META_APP_SECRET is not set: refused")
            return Response(status_code=503)
        if int(request.headers.get("content-length") or 0) > MAX_WEBHOOK_BYTES:
            return Response(status_code=413)
        body = bytearray()
        async for chunk in request.stream():
            body += chunk
            if len(body) > MAX_WEBHOOK_BYTES:
                return Response(status_code=413)
        if not verify_signature(settings.meta_app_secret, bytes(body), request.headers.get("x-hub-signature-256")):
            log.warning("whatsapp: a webhook with a missing or wrong signature was refused")
            return Response(status_code=401)
        try:
            payload = json.loads(bytes(body))
        except ValueError:
            return Response(status_code=200)  # signed but unreadable: sending it again won't help
        got = await whatsapp.ingest(db, payload)  # the database down: 5xx, and Meta sends it again later
        if got.messages or got.statuses or got.echoes or got.history or got.unknown or got.disconnected:
            log.info("whatsapp: webhook: %d in, %d again, %d statuses, %d echoes, %d history, %d for numbers we don't"
                     " have%s", got.messages, got.duplicates, got.statuses, got.echoes, got.history, got.unknown,
                     f"; {'; '.join(got.notes)}" if got.notes else "")
        for note in got.notes:
            log.warning("whatsapp alert: %s", note)
        return Response(status_code=200)

    # ------------------------------------------------------------------ the pages

    @app.get("/whatsapp")
    async def whatsapp_page(request: Request) -> Response:
        if not on:
            return Response(status_code=404)
        session = await signed(request)
        if isinstance(session, Response):
            return session
        data = await whatsapp.overview(db, session)
        return h.render(request, "whatsapp.html", {
            **await h.shell(request, session, "/whatsapp"), **data,
            "can_edit": session.can(*whatsapp.CAN_EDIT), "signup": bool(settings.meta_app_id and settings.meta_config_id),
            "test_mode": test_mode, "mode": settings.whatsapp, "who_of": whatsapp.who_of,
            "show": request.query_params.get("show", "") if request.query_params.get("show") in SHOWS else "",
            "done": DONE.get(request.query_params.get("done", ""), ""), "error": request.query_params.get("error", "")[:300]})

    @app.get("/whatsapp/chats/{chat_id}")
    async def chat_page(request: Request, chat_id: str) -> Response:
        if not on:
            return Response(status_code=404)
        session = await signed(request)
        if isinstance(session, Response):
            return session
        found = await whatsapp.chat_view(db, session, chat_id)
        if found is None:
            return h.refused("No such chat in this workspace.", 404)
        return h.render(request, "whatsapp_chat.html", {
            **await h.shell(request, session, "/whatsapp"), **found, "who": whatsapp.who_of(found["chat"]),
            "can_reply": session.can(*whatsapp.CAN_REPLY), "test_mode": test_mode,
            "error": request.query_params.get("error", "")[:300], "done": request.query_params.get("done", "")})

    def back(chat_id: str, **query) -> RedirectResponse:
        return RedirectResponse(f"/whatsapp/chats/{chat_id}" + ("?" + urlencode(query) if query else ""), status_code=303)

    @app.post("/whatsapp/chats/{chat_id}/reply")
    async def chat_reply(request: Request, chat_id: str) -> Response:
        session, fields = await posted(request)
        if session is None:
            return fields
        error = await whatsapp.team_reply(db, h.graph, settings.secret, session, chat_id, fields.get("text", ""),
                                          h.client_ip(request))
        return back(chat_id, error=error) if error else back(chat_id)

    @app.post("/whatsapp/chats/{chat_id}/take-over")
    async def chat_take(request: Request, chat_id: str) -> Response:
        session, fields = await posted(request)
        if session is None:
            return fields
        if not await whatsapp.take_over(db, session, chat_id, h.client_ip(request)):
            return h.refused("Not allowed", 403)
        return back(chat_id)

    @app.post("/whatsapp/chats/{chat_id}/hand-back")
    async def chat_hand_back(request: Request, chat_id: str) -> Response:
        session, fields = await posted(request)
        if session is None:
            return fields
        if not await whatsapp.hand_back(db, session, chat_id, h.client_ip(request)):
            return h.refused("Not allowed", 403)
        return back(chat_id)

    @app.post("/whatsapp/numbers/{number_id}")
    async def number_save(request: Request, number_id: str) -> Response:
        session, fields = await posted(request)
        if session is None:
            return fields
        error = await whatsapp.save_number(db, session, number_id, fields.get("employee_id", ""),
                                           fields.get("ai_on") == "1", h.client_ip(request))
        return RedirectResponse("/whatsapp?" + urlencode({"error": error} if error else {"done": "saved"}), status_code=303)

    @app.post("/whatsapp/numbers/{number_id}/disconnect")
    async def number_disconnect(request: Request, number_id: str) -> Response:
        session, fields = await posted(request)
        if session is None:
            return fields
        if not await whatsapp.disconnect(db, session, number_id, h.client_ip(request)):
            return h.refused("Not allowed", 403)
        return RedirectResponse("/whatsapp?done=disconnected", status_code=303)

    # ------------------------------------------------------------------ Embedded Signup

    @app.get("/whatsapp/connect")
    async def connect_page(request: Request) -> Response:
        if not on:
            return Response(status_code=404)
        session = await signed(request)
        if isinstance(session, Response):
            return session
        ready = bool(settings.meta_app_id and settings.meta_config_id)
        response = h.render(request, "whatsapp_connect.html", {
            **await h.shell(request, session, "/whatsapp"), "ready": ready, "can_edit": session.can(*whatsapp.CAN_EDIT),
            "app_id": settings.meta_app_id, "config_id": settings.meta_config_id, "version": VERSION})
        if ready:
            response.headers["Content-Security-Policy"] = META_CSP
        return response

    @app.post("/whatsapp/connect")
    async def connect_finish(request: Request) -> Response:
        if not on or not (settings.meta_app_id and settings.meta_config_id):
            return JSONResponse({"ok": False, "error": "Connecting WhatsApp isn't set up yet."}, status_code=404)
        fields = await h.form(request, 8192)
        if fields is None:
            return JSONResponse({"ok": False, "error": "This page has expired. Reload it and try again."}, status_code=403)
        session = await h.app_session(request)
        if session is None:
            return JSONResponse({"ok": False, "error": "Sign in again, then try again."}, status_code=403)
        error = await whatsapp.connect(db, h.graph, settings, session, code=fields.get("code", ""),
                                       phone_number_id=fields.get("phone_number_id", ""),
                                       waba_id=fields.get("waba_id", ""), coexistence=fields.get("coexistence") == "1",
                                       ip=h.client_ip(request))
        return JSONResponse({"ok": not error, "error": error}, status_code=200 if not error else 400)

    # ------------------------------------------------------------------ a laptop's pretend number

    @app.post("/whatsapp/test-number")
    async def test_number(request: Request) -> Response:
        if not test_mode:
            return Response(status_code=404)
        session, fields = await posted(request)
        if session is None:
            return fields
        if not session.can(*whatsapp.CAN_EDIT):
            return h.refused("Not allowed", 403)
        digits = str(int(time.time() * 1000))[-12:]
        await whatsapp.save_connection(db, settings.secret, session.workspace_id, phone_number_id="1" + digits,
                                       waba_id="2" + digits, token="MOCKTOKEN" + secrets.token_hex(12), pin=None,
                                       details={"display_number": "15550000000", "verified_name": "Test number"},
                                       coexistence=False, via="admin", user_id=session.user_id)
        return RedirectResponse("/whatsapp?done=test-number", status_code=303)

    @app.post("/whatsapp/test-message")
    async def test_message(request: Request) -> Response:
        if not test_mode:
            return Response(status_code=404)
        session, fields = await posted(request)
        if session is None:
            return fields
        data = await whatsapp.overview(db, session)
        number = next((n for n in data["numbers"] if str(n["id"]) == fields.get("number_id")), None)
        if number is None:
            return h.refused("No such number in this workspace.", 404)
        payload = pretend_message(number["phone_number_id"], fields.get("name", "") or "Test customer",
                                  fields.get("user", "") or "IN.TEST1", fields.get("text", "") or "Hello",
                                  fields.get("kind", "text"))
        await whatsapp.ingest(db, payload)  # as the webhook would (its signature is checked in the tests)
        return RedirectResponse("/whatsapp?done=test-message", status_code=303)


def pretend_message(phone_number_id: str, name: str, user_id: str, text: str, kind: str = "text",
                    wa_id: str = "919800000000", at: int | None = None, wamid: str | None = None) -> dict:
    """A messages webhook as Meta sends one (webhooks/reference/messages, 15 Dec 2026)."""
    message = {"from": wa_id, "from_user_id": user_id, "id": wamid or f"wamid.TEST{uuid.uuid4().hex}",
               "timestamp": str(at or int(datetime.now(timezone.utc).timestamp())), "type": kind}
    if kind == "audio":
        message["audio"] = {"mime_type": "audio/ogg; codecs=opus", "id": "1908647269898587", "voice": True}
    else:
        message["text"] = {"body": text}
    return {"object": "whatsapp_business_account", "entry": [{"id": "102290129340398", "changes": [{
        "field": "messages", "value": {
            "messaging_product": "whatsapp",
            "metadata": {"display_phone_number": "15550000000", "phone_number_id": phone_number_id},
            "contacts": [{"profile": {"name": name}, "wa_id": wa_id, "user_id": user_id}],
            "messages": [message]}}]}]}


def signed_post(app_secret: str, payload: dict) -> tuple[bytes, dict]:
    """A webhook body and its headers, as Meta signs them (for the tests)."""
    body = json.dumps(payload).encode()
    return body, {"content-type": "application/json", "x-hub-signature-256": sign(app_secret, body)}
