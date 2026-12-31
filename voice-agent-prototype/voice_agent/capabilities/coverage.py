"""What the registry deliberately does NOT list, and why. test_capabilities.py fails when the code has a route, task, SQL function or
trigger that is neither named by a registry entry nor listed here with a reason from REASONS. Keep this short: most things are
better attached to the capability that uses them."""

REASONS = {
    "authentication": "the sign-in flow itself, not an action on a business",
    "preference": "a per-browser display preference",
    "infrastructure": "health check or catch-all that refuses everything else",
    "identity": "a helper that reads which workspace or user a database session belongs to",
    "bookkeeping": "keeps an updated_at column current",
    "append_only": "a guard that makes a table append-only",
    "operator_helper": "a helper for an operator's terminal command (./deploy.sh), not part of the running product",
    "read_only_view": "a read-only query a dashboard page uses",
    "observability": "the plumbing that notes whether a background worker is alive (voice_agent/task_observe.py, worker_state): it watches the workers and does nothing for a business",
}

# "METHOD /path" -> a reason. Every mutating route and websocket in the code is either in a capability's handlers or here.
ROUTE_EXCLUSIONS = {
    "POST /login/send": "authentication",
    "POST /login/resend": "authentication",
    "POST /logout": "authentication",
    "POST /theme": "preference",
    "GET /health": "infrastructure",
    "WS /{anything:path}": "infrastructure",
    "POST /{anything:path}": "infrastructure",
    "GET /{anything:path}": "infrastructure",
    "HEAD /{anything:path}": "infrastructure",
}

# A GET route is a page or a file for a signed-in member (read-only) unless its path says it is a callback, a webhook, a socket or a
# public link, in which case it must be registered or listed above. These words mark such paths.
GET_ENTRY_WORDS = ("callback", "webhook", "answer", "stream", "resolve", "/b/", "/ops")

# Task names no capability names, with the reason. (None today.)
TASK_EXCLUSIONS: dict[str, str] = {"task observe": "observability", "task runs": "observability"}

SQL_FUNCTION_EXCLUSIONS = {
    "app_workspace": "identity", "app_user": "identity",
    "touch_updated_at": "bookkeeping", "touch_employee": "bookkeeping",
    "activity_log_frozen": "append_only", "usage_log_frozen": "append_only",
    "place_test_call": "operator_helper", "outbound_test_row": "operator_helper",
    "runtime_instances": "read_only_view", "runtime_platform": "read_only_view",
    "worker_beat": "observability", "worker_status": "observability", "worker_health": "observability",
}
SQL_TRIGGER_EXCLUSIONS = {
    "employees_touch": "bookkeeping", "facts_touch": "bookkeeping", "leads_touch": "bookkeeping", "campaigns_touch": "bookkeeping",
    "whatsapp_numbers_touch": "bookkeeping", "pipeline_bookings_touch": "bookkeeping", "offerings_touch": "bookkeeping",
    "activity_log_no_update": "append_only", "usage_log_no_update": "append_only",
}

# Files that pass tools= to a model request. Only the agent's turn loop does, through the provider adapter. A new file doing so fails
# test_capabilities.py until it is registered as a model tool (and this list says why).
MODEL_TOOL_SENDER_FILES = {
    "exotel_app.py": "the turn loop offers web_search when searches remain",
    "voice_agent/llm.py": "the provider adapter that forwards tools= to Groq or Sarvam",
}
