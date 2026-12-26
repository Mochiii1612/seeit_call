"""Meta's WhatsApp Cloud API, as Callvilo uses it (Graph API v27.0), read from Meta's own documentation
on 15 Dec 2026 (developers.facebook.com/documentation/business-messaging/whatsapp/...):

    graph = make_graph(settings)                          # WHATSAPP: mock (nothing sent) or live
    wamid = await graph.send_text(token, phone_number_id, body, phone="+91...", user_id="IN.123...")
    await graph.mark_read(token, phone_number_id, wamid)  # blue ticks, and "typing..." for up to 25 s
    data, mime = await graph.media(token, media_id)       # a voice note's bytes
    token = await graph.exchange_code(app_id, app_secret, code)   # Embedded Signup's code -> business token
    await graph.subscribe(token, waba_id)                 # webhooks for the customer's WABA come to our app
    await graph.register(token, phone_number_id, pin)     # a new number (not one shared with the app)
    await graph.sync(token, phone_number_id, "smb_app_state_sync" | "history")   # coexistence, within 24 h
    wamid = await graph.send_template(token, phone_number_id, name, "en", components, phone="+91...")
    wamid = await graph.send_document(token, phone_number_id, "https://.../b.pdf", "Brochure.pdf", phone="+91...")
    await graph.create_template(token, waba_id, body); rows = await graph.templates(token, waba_id)  # the Pipeline
    details = await graph.phone_details(token, phone_number_id)   # display number and verified name

  messages/send-messages: POST /{phone_number_id}/messages {"messaging_product": "whatsapp",
      "recipient_type": "individual", "to": "+91..." | "recipient": "<BSUID>", "type": "text",
      "text": {"body": "... (4096 characters at most)"}}; the answer's messages[0].id is the wamid.
      When both a phone number and a BSUID are given, the phone number is used.
  typing-indicators: POST /{phone_number_id}/messages {"messaging_product": "whatsapp", "status": "read",
      "message_id": "<wamid>", "typing_indicator": {"type": "text"}}; it goes when we reply, or after 25 s.
  media: GET /{media_id} gives a url (good for 5 minutes), fetched with the same bearer token.
  webhooks/create-webhook-endpoint: GET ?hub.mode=subscribe&hub.verify_token=...&hub.challenge=... is
      answered with the challenge; every POST carries X-Hub-Signature-256: sha256=<HMAC-SHA256 of the raw
      body under the app secret>, checked before anything in it is read (verify_signature).
  embedded-signup/onboarding-customers-as-a-tech-provider: GET /oauth/access_token?client_id&client_secret
      &code (the code is good for 5 minutes), POST /{waba_id}/subscribed_apps, POST /{phone_number_id}/register
      {"messaging_product": "whatsapp", "pin": "<6 digits>"}.
  embedded-signup/onboarding-business-app-users (coexistence): POST /{phone_number_id}/smb_app_data
      {"messaging_product": "whatsapp", "sync_type": "smb_app_state_sync" then "history"}, once each, within
      24 hours of onboarding; a number shared with the WhatsApp Business app is never registered.

A business's token is sealed (seal/unseal) with AES-GCM under a key derived from CALLVILO_SECRET (HKDF, its
own label) and bound to the workspace, as Google Calendar's tokens are (dashboard/gcal.py).

MockGraph sends nothing: it keeps what would have been sent, for the tests and a laptop.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import uuid
from dataclasses import dataclass, field

import httpx
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

log = logging.getLogger(__name__)

VERSION = "v27.0"
GRAPH = f"https://graph.facebook.com/{VERSION}"
TIMEOUT_S = 20.0
MAX_TEXT = 4096
MAX_MEDIA_BYTES = 16 * 1024 * 1024  # WhatsApp's own limit for audio
TOKEN_LABEL = b"callvilo whatsapp business tokens v1"
SEALED_VERSION = b"\x01"
ID_RE = re.compile(r"[0-9]{5,30}")
# A business token as Meta issues them: letters and digits (system user and business integration tokens).
TOKEN_RE = re.compile(r"[A-Za-z0-9]{20,1000}")
# Meta's error codes we act on.
TOKEN_REFUSED = {190, 102, 10, 200}  # the token is expired, revoked, or lacks the permission
OUTSIDE_WINDOW = {131047}  # more than 24 hours since the customer's last message
RATE_LIMITED = {4, 80007, 130429, 131048, 131056}


class MetaError(RuntimeError):
    """Meta said no. `code`: its error code (0 when it gave none); `status`: the HTTP status."""

    def __init__(self, message: str, *, code: int = 0, status: int = 0) -> None:
        super().__init__(message)
        self.code = code
        self.status = status

    @property
    def token_refused(self) -> bool:
        return self.code in TOKEN_REFUSED or self.status == 401

    @property
    def outside_window(self) -> bool:
        return self.code in OUTSIDE_WINDOW

    @property
    def rate_limited(self) -> bool:
        return self.code in RATE_LIMITED or self.status == 429


# ------------------------------------------------------------------ the webhook's signature


def verify_signature(app_secret: str, body: bytes, header: str | None) -> bool:
    """Whether X-Hub-Signature-256 is the HMAC-SHA256 of the raw body under the app secret."""
    if not app_secret or not header or not header.startswith("sha256="):
        return False
    expected = hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected.encode(), header[7:].strip().lower().encode())


def sign(app_secret: str, body: bytes) -> str:
    """The header Meta would send with `body` (for the tests)."""
    return "sha256=" + hmac.new(app_secret.encode(), body, hashlib.sha256).hexdigest()


# ------------------------------------------------------------------ the sealed token


def _key(secret: bytes) -> bytes:
    return HKDF(algorithm=hashes.SHA256(), length=32, salt=None, info=TOKEN_LABEL).derive(secret)


def seal(secret: bytes, workspace_id, token: str) -> bytes:
    nonce = os.urandom(12)
    return SEALED_VERSION + nonce + AESGCM(_key(secret)).encrypt(nonce, token.encode(), str(workspace_id).encode())


def unseal(secret: bytes, workspace_id, sealed: bytes | None) -> str | None:
    """The token, or None if it was sealed with another key, for another workspace, or altered."""
    sealed = bytes(sealed or b"")
    if len(sealed) < 30 or sealed[:1] != SEALED_VERSION:
        return None
    try:
        return AESGCM(_key(secret)).decrypt(sealed[1:13], sealed[13:], str(workspace_id).encode()).decode()
    except (InvalidTag, ValueError):
        return None


# ------------------------------------------------------------------ the API


def message_body(body: str, *, phone: str = "", user_id: str = "") -> dict:
    """A text message to one customer: to their phone number when we have it, else to their BSUID."""
    text = (body or "").strip()[:MAX_TEXT]
    if not text:
        raise ValueError("an empty message")
    if not (phone or user_id):
        raise ValueError("nobody to send to")
    to = {"to": phone} if phone else {"recipient": user_id}
    return {"messaging_product": "whatsapp", "recipient_type": "individual", **to, "type": "text",
            "text": {"preview_url": False, "body": text}}


def _to(phone: str, user_id: str) -> dict:
    if not (phone or user_id):
        raise ValueError("nobody to send to")
    return {"to": phone} if phone else {"recipient": user_id}


def template_body(name: str, language: str, components: list, *, phone: str = "", user_id: str = "") -> dict:
    """An approved template to one person (the only kind of message that may start a chat): its name, language
    and the parameters of its body and buttons."""
    if not re.fullmatch(r"[a-z0-9_]{1,100}", name or ""):
        raise ValueError("not a template name")
    return {"messaging_product": "whatsapp", "recipient_type": "individual", **_to(phone, user_id), "type": "template",
            "template": {"name": name, "language": {"code": language}, "components": components}}


def document_body(link: str, filename: str, *, phone: str = "", user_id: str = "", caption: str = "") -> dict:
    """A document by its public https link (Meta fetches it), inside the 24-hour window."""
    if not (link or "").startswith(("https://", "http://127.0.0.1", "http://localhost")):
        raise ValueError("a document needs a public https link")
    document = {"link": link, "filename": (filename or "document.pdf")[:200]}
    if caption:
        document["caption"] = caption[:1024]
    return {"messaging_product": "whatsapp", "recipient_type": "individual", **_to(phone, user_id), "type": "document",
            "document": document}


class LiveGraph:
    mode = "live"

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._transport = transport

    async def _call(self, method: str, url: str, *, what: str, token: str = "", body: dict | None = None,
                    params: dict | None = None) -> dict:
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=self._transport) as client:
                response = await client.request(method, url, headers=headers, json=body, params=params)
        except httpx.HTTPError as exc:
            raise MetaError(f"Meta could not be reached ({what}): {type(exc).__name__}") from None
        try:
            answer = response.json()
        except ValueError:
            answer = {}
        if response.status_code >= 400 or (isinstance(answer, dict) and "error" in answer):
            error = answer.get("error") if isinstance(answer, dict) else None
            error = error if isinstance(error, dict) else {}
            code = error.get("code") if isinstance(error.get("code"), int) else 0
            text = str(error.get("error_user_msg") or error.get("message") or f"HTTP {response.status_code}")[:200]
            raise MetaError(f"Meta refused {what}: {text} (code {code})", code=code, status=response.status_code)
        return answer if isinstance(answer, dict) else {}

    async def send_text(self, token: str, phone_number_id: str, body: str, *, phone: str = "",
                        user_id: str = "") -> str:
        answer = await self._call("POST", f"{GRAPH}/{phone_number_id}/messages", what="the message", token=token,
                                  body=message_body(body, phone=phone, user_id=user_id))
        try:
            return str(answer["messages"][0]["id"])[:200]
        except (KeyError, IndexError, TypeError):
            raise MetaError("Meta took the message but gave no message id") from None

    async def mark_read(self, token: str, phone_number_id: str, wamid: str, *, typing: bool = True) -> None:
        body = {"messaging_product": "whatsapp", "status": "read", "message_id": wamid}
        if typing:
            body["typing_indicator"] = {"type": "text"}
        await self._call("POST", f"{GRAPH}/{phone_number_id}/messages", what="the read receipt", token=token, body=body)

    async def media(self, token: str, media_id: str) -> tuple[bytes, str]:
        if not ID_RE.fullmatch(media_id or ""):
            raise MetaError("not a media id")
        info = await self._call("GET", f"{GRAPH}/{media_id}", what="the media's address", token=token)
        url = str(info.get("url") or "")
        if not url.startswith("https://"):
            raise MetaError("Meta gave no address for the media")
        if int(info.get("file_size") or 0) > MAX_MEDIA_BYTES:
            raise MetaError("the media is too big")
        try:
            async with httpx.AsyncClient(timeout=TIMEOUT_S, transport=self._transport) as client:
                response = await client.get(url, headers={"Authorization": f"Bearer {token}"})
        except httpx.HTTPError as exc:
            raise MetaError(f"the media could not be fetched: {type(exc).__name__}") from None
        if response.status_code != 200:
            raise MetaError(f"the media could not be fetched (HTTP {response.status_code})", status=response.status_code)
        if len(response.content) > MAX_MEDIA_BYTES:
            raise MetaError("the media is too big")
        return response.content, str(info.get("mime_type") or response.headers.get("content-type") or "")

    async def exchange_code(self, app_id: str, app_secret: str, code: str) -> str:
        answer = await self._call("GET", f"{GRAPH}/oauth/access_token", what="the sign-up code",
                                  params={"client_id": app_id, "client_secret": app_secret, "code": code})
        token = str(answer.get("access_token") or "")
        if not TOKEN_RE.fullmatch(token):
            raise MetaError("Meta gave no usable token for the sign-up")
        return token

    async def subscribe(self, token: str, waba_id: str) -> None:
        await self._call("POST", f"{GRAPH}/{waba_id}/subscribed_apps", what="the webhook subscription", token=token)

    async def register(self, token: str, phone_number_id: str, pin: str) -> None:
        await self._call("POST", f"{GRAPH}/{phone_number_id}/register", what="registering the number", token=token,
                         body={"messaging_product": "whatsapp", "pin": pin})

    async def sync(self, token: str, phone_number_id: str, kind: str) -> None:
        if kind not in ("smb_app_state_sync", "history"):
            raise ValueError(kind)
        await self._call("POST", f"{GRAPH}/{phone_number_id}/smb_app_data", what=f"the {kind.replace('_', ' ')}",
                         token=token, body={"messaging_product": "whatsapp", "sync_type": kind})

    async def phone_details(self, token: str, phone_number_id: str) -> dict:
        answer = await self._call("GET", f"{GRAPH}/{phone_number_id}", what="the number's details", token=token,
                                  params={"fields": "display_phone_number,verified_name"})
        return {"display_number": str(answer.get("display_phone_number") or "")[:30],
                "verified_name": str(answer.get("verified_name") or "")[:200]}

    async def _sent(self, phone_number_id: str, token: str, body: dict, what: str) -> str:
        answer = await self._call("POST", f"{GRAPH}/{phone_number_id}/messages", what=what, token=token, body=body)
        try:
            return str(answer["messages"][0]["id"])[:200]
        except (KeyError, IndexError, TypeError):
            raise MetaError(f"Meta took {what} but gave no message id") from None

    async def send_template(self, token: str, phone_number_id: str, name: str, language: str, components: list,
                            *, phone: str = "", user_id: str = "") -> str:
        return await self._sent(phone_number_id, token, template_body(name, language, components, phone=phone,
                                                                      user_id=user_id), "the template message")

    async def send_document(self, token: str, phone_number_id: str, link: str, filename: str, *, phone: str = "",
                            user_id: str = "", caption: str = "") -> str:
        return await self._sent(phone_number_id, token, document_body(link, filename, phone=phone, user_id=user_id,
                                                                      caption=caption), "the document")

    async def create_template(self, token: str, waba_id: str, body: dict) -> dict:
        if not ID_RE.fullmatch(waba_id or ""):
            raise MetaError("not a WhatsApp Business account id")
        return await self._call("POST", f"{GRAPH}/{waba_id}/message_templates", what="the template", token=token,
                                body=body)

    async def templates(self, token: str, waba_id: str) -> list[dict]:
        if not ID_RE.fullmatch(waba_id or ""):
            raise MetaError("not a WhatsApp Business account id")
        answer = await self._call("GET", f"{GRAPH}/{waba_id}/message_templates", what="the templates", token=token,
                                  params={"fields": "id,name,language,status,category,rejected_reason", "limit": "200"})
        data = answer.get("data")
        return [r for r in data if isinstance(r, dict)] if isinstance(data, list) else []


@dataclass
class MockGraph:
    """Meta in memory: nothing leaves this machine. `sent` holds every request that would have gone,
    as (what, details); `fail`: MetaErrors to raise, one per request (None lets one through)."""
    sent: list[tuple[str, dict]] = field(default_factory=list)
    fail: list = field(default_factory=list)
    media_bytes: bytes = b"OggS mock voice note"
    media_mime: str = "audio/ogg; codecs=opus"
    made_templates: dict = field(default_factory=dict)  # (name, language) -> what Meta would list
    mode = "mock"

    def _next(self, what: str, details: dict) -> None:
        if self.fail:
            exc = self.fail.pop(0)
            if exc is not None:
                raise exc
        self.sent.append((what, details))

    def texts(self) -> list[dict]:
        return [d for w, d in self.sent if w == "text"]

    async def send_text(self, token: str, phone_number_id: str, body: str, *, phone: str = "",
                        user_id: str = "") -> str:
        payload = message_body(body, phone=phone, user_id=user_id)
        self._next("text", {"token": token, "from": phone_number_id, **payload})
        return f"wamid.mock-{uuid.uuid4().hex}"

    async def mark_read(self, token: str, phone_number_id: str, wamid: str, *, typing: bool = True) -> None:
        self._next("read", {"from": phone_number_id, "wamid": wamid, "typing": typing})

    async def media(self, token: str, media_id: str) -> tuple[bytes, str]:
        self._next("media", {"media_id": media_id})
        return self.media_bytes, self.media_mime

    async def exchange_code(self, app_id: str, app_secret: str, code: str) -> str:
        self._next("exchange", {"code": code})
        return "MOCKTOKEN" + hashlib.sha256(code.encode()).hexdigest()[:24]

    async def subscribe(self, token: str, waba_id: str) -> None:
        self._next("subscribe", {"waba_id": waba_id})

    async def register(self, token: str, phone_number_id: str, pin: str) -> None:
        self._next("register", {"phone_number_id": phone_number_id, "pin_digits": len(pin)})

    async def sync(self, token: str, phone_number_id: str, kind: str) -> None:
        self._next("sync", {"phone_number_id": phone_number_id, "kind": kind})

    async def phone_details(self, token: str, phone_number_id: str) -> dict:
        self._next("details", {"phone_number_id": phone_number_id})
        return {"display_number": "15550000000", "verified_name": "Test Number"}

    async def send_template(self, token: str, phone_number_id: str, name: str, language: str, components: list,
                            *, phone: str = "", user_id: str = "") -> str:
        self._next("template", {"token": token, "from": phone_number_id,
                                **template_body(name, language, components, phone=phone, user_id=user_id)})
        return f"wamid.mock-{uuid.uuid4().hex}"

    async def send_document(self, token: str, phone_number_id: str, link: str, filename: str, *, phone: str = "",
                            user_id: str = "", caption: str = "") -> str:
        self._next("document", {"token": token, "from": phone_number_id,
                                **document_body(link, filename, phone=phone, user_id=user_id, caption=caption)})
        return f"wamid.mock-{uuid.uuid4().hex}"

    async def create_template(self, token: str, waba_id: str, body: dict) -> dict:
        self._next("create_template", {"waba_id": waba_id, **body})
        self.made_templates[(body["name"], body["language"])] = {"id": str(1000 + len(self.made_templates)),
                                                                 "name": body["name"], "language": body["language"],
                                                                 "status": "PENDING", "category": body["category"]}
        return {"id": self.made_templates[(body["name"], body["language"])]["id"], "status": "PENDING",
                "category": body["category"]}

    async def templates(self, token: str, waba_id: str) -> list[dict]:
        self._next("templates", {"waba_id": waba_id})
        return list(self.made_templates.values())


def make_graph(settings, *, transport: httpx.AsyncBaseTransport | None = None):
    return LiveGraph(transport) if settings.whatsapp == "live" else MockGraph()


def redact(payload: dict) -> str:
    """A webhook payload for the log: its shape, never what anyone wrote."""
    def shape(value):
        if isinstance(value, dict):
            return {k: shape(v) for k, v in value.items()}
        if isinstance(value, list):
            return [shape(v) for v in value[:3]]
        return type(value).__name__
    return json.dumps(shape(payload))[:600]
