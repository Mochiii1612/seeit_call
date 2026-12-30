"""Category 6: webhooks: entry points an outside system calls. `permission` is how the call is authenticated."""

from voice_agent.capabilities import Capability

A = "the phone agent (exotel_app.py)"
D = "the dashboard process"


def _h(id, name, summary, handlers, **kw) -> Capability:
    kw.setdefault("category", "webhook_action")
    kw.setdefault("execution", "webhook")
    kw.setdefault("availability", "always")
    kw.setdefault("permission_basis", "static code reading")
    return Capability(id=id, name=name, summary=summary, handlers=tuple(handlers), **kw)


ENTRIES = [
    _h("webhook.vobiz_answer", "Vobiz answer URL", "Vobiz asks how to answer a call; the agent replies with the address of its audio socket.",
       ["route:GET /vobiz/answer/{path_token}", "route:POST /vobiz/answer/{path_token}"], initiated_by="Vobiz, on a call", executed_by=A,
       inputs="the call's details", outputs="stream address (XML)", depends_on=("vobiz",), permission="secret", permission_note="a secret in the path",
       result_source="the reply Vobiz uses", failure="A wrong secret is refused.", tracking="the agent's journal"),
    _h("webhook.vobiz_stream", "Vobiz and Exotel audio sockets", "The carrier opens a websocket and the call's audio flows both ways.",
       ["ws:/vobiz/stream/{path_token}", "ws:/exotel/stream", "ws:/exotel/stream/{path_token}"], initiated_by="the carrier", executed_by=A,
       inputs="audio frames and events", outputs="audio", depends_on=("vobiz", "exotel", "call_stt", "call_tts"), permission="secret",
       permission_note="a secret in the path, or Basic auth for Exotel", result_source="the call", failure="A bad credential is refused with a 401 and logged.",
       tracking="calls (via the post-call record)", records_in=("calls",), execution="live"),
    _h("webhook.vobiz_outbound_hangup", "Vobiz says a placed call ended", "When a call we placed ends unanswered, Vobiz calls back; the try is used (queued again or given up).",
       ["route:POST /vobiz/outbound-hangup/{outbound_id}/{given}", "sql:outbound_hangup", "sql:outbound_hangup_why"], initiated_by="Vobiz", executed_by=D, inputs="the hang-up cause",
       outputs="the queue row's next status", depends_on=("vobiz", "postgres"), permission="signature", permission_note="an HMAC of the queue id in the path",
       result_source="the queue row", failure="A wrong token is a 404; the answer is quick because Vobiz waits 3 seconds.", tracking="outbound_calls",
       records_in=("outbound_calls",), correlation_root="outbound_calls.id"),
    _h("webhook.whatsapp_verify", "Meta verifies the WhatsApp webhook", "Meta's one-time check of the callback address.",
       ["route:GET /whatsapp/webhook"], initiated_by="Meta", executed_by=D, inputs="a verify token", outputs="the challenge", depends_on=("meta_whatsapp",),
       permission="token", result_source="the echoed challenge", tracking="none"),
    _h("webhook.whatsapp_events", "WhatsApp messages and status updates", "Customers' messages, delivery and read statuses, and STOP opt-outs.",
       ["route:POST /whatsapp/webhook", "sql:whatsapp_route"], initiated_by="Meta", executed_by=D, inputs="Meta's event", outputs="chat and message rows, status moves",
       depends_on=("meta_whatsapp", "postgres"), permission="signature", permission_note="X-Hub-Signature-256 is checked before anything is read",
       result_source="the rows written", retry="Meta retries; messages are keyed so a repeat is ignored", failure="A bad signature is refused.",
       tracking="whatsapp_messages", records_in=("whatsapp_messages",), correlation_root="whatsapp_chats.id", availability="setting:whatsapp"),
    _h("webhook.razorpay", "Razorpay payment events", "A captured payment becomes credits.", ["route:POST /razorpay/webhook", "sql:payment_order_workspace"], initiated_by="Razorpay", executed_by=D,
       inputs="Razorpay's event", outputs="credit_ledger rows", depends_on=("razorpay", "postgres"), permission="signature", permission_note="the webhook signature; 64 KB at most",
       result_source="the ledger rows", retry="idempotent on the payment id", tracking="credit_ledger and activity_log", records_in=("credit_ledger", "activity_log"),
       availability="setting:pay_on"),
    _h("webhook.google_callbacks", "Google OAuth returns", "Google sends the browser back after sign-in, Calendar connect and Sheet connect.",
       ["route:GET /login/google/callback", "route:GET /settings/calendar/callback", "route:GET /pipeline/sheet/callback"], initiated_by="Google, via the user's browser",
       executed_by=D, inputs="an authorisation code", outputs="a session or a connection", depends_on=("google_signin", "google_calendar", "google_sheets", "postgres"),
       permission="signature", permission_note="a signed flow cookie must match", result_source="the connection or session row", failure="Refused with a message.",
       tracking="activity_log (calendar.connected, pipeline.sheet_connected)", records_in=("activity_log",), availability="setting:google_enabled"),
    _h("webhook.billing_verify", "Razorpay checkout return", "After checkout the browser hands the page what Razorpay returned; it is verified and credited.",
       ["route:POST /billing/pay/verify", "route:POST /billing/pay"], initiated_by="the owner's browser", executed_by=D, inputs="Razorpay's payment details",
       outputs="credit_ledger rows", depends_on=("razorpay", "postgres"), permission="signature", permission_note="the payment signature",
       result_source="the ledger rows", retry="the same crediting function as the webhook, idempotent on the payment id", tracking="credit_ledger", records_in=("credit_ledger",),
       availability="setting:pay_on"),
    _h("webhook.ops_internal", "The agent's internal ops page", "Live and past calls, facts and a test. For us only: no login, kept off the internet by the proxy and reached over an SSH tunnel.",
       ["route:GET /ops", "route:GET /ops/state", "route:GET /ops/calls", "route:GET /ops/call/{call_id}", "route:GET /ops/call/{call_id}/export",
        "route:GET /ops/stream", "route:POST /ops/facts", "route:POST /ops/test", "route:GET /ops/live"],
       initiated_by="an operator over an SSH tunnel", executed_by=A, execution="request", inputs="a request", outputs="call views; fact edits",
       permission="operator", permission_note="no application login: the proxy refuses it from outside", result_source="what the page shows", tracking="none",
       known_gaps=("No login of its own: it is protected only by the proxy rule. Raised in the audit as a P0 risk; not changed here.",), implementation="implemented_with_gaps"),
    _h("webhook.exotel_resolve", "Exotel asks where to connect", "Exotel's dynamic endpoint: it asks which websocket to open and the agent answers with its address.",
       ["route:GET /exotel/resolve/{path_token}"], initiated_by="Exotel, on a call", executed_by=A, inputs="the call's details", outputs="the stream address",
       depends_on=("exotel",), permission="secret", permission_note="a secret in the path", result_source="the reply Exotel uses",
       failure="A wrong secret is a 401, logged; if no socket arrives the agent notes it.", tracking="the agent's journal"),
    _h("webhook.public_brochure", "A customer opens a brochure link", "The brochure or course PDF the AI sent on WhatsApp opens from a secret link, with no sign-in.",
       ["route:GET /b/{token}/{which}", "sql:pipeline_by_token", "sql:pipeline_brochure"], initiated_by="a customer's browser", executed_by=D,
       inputs="a secret token and which file", outputs="the PDF", depends_on=("postgres",), permission="token", permission_note="the link's secret token",
       result_source="the stored file", failure="An unknown token is a 404.", tracking="none", availability="workspace:pipeline"),
]
