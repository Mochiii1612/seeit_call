"""The capability registry (Phase 2a of the runtime and tools work, 30 Dec 2026): every tool and action Callvilo has, as it
is in the code today, described in one place and kept honest by tests.

    from voice_agent.capabilities import REGISTRY, by_category, get

The registry DESCRIBES. It does not execute, route, schedule or switch anything, and nothing in the agent or the dashboard
asks it to: every capability still runs through the mechanism it always did (the model's tool call, the agent's own call
logic, a request handler, a worker loop, a database trigger, a webhook, the post-call write). Adding an entry changes no
behaviour; a wrong entry is caught by test_capabilities.py, which resolves every handler against the source, and which fails
when code gains a route, a task, an audited action, a SQL function or a model tool that has no entry (or a written reason
for having none: coverage.py).

Eight categories, kept apart on purpose (a background worker is not a model tool, a button is not a worker):

    model_tool          offered to the language model; the model decides when to call it       (1: web_search)
    agent_action        done by the phone agent during a call, with no model tool involved
    application_action  a business operation called by routes, workers or database triggers
    worker_action       a loop or task that runs with no request
    scheduled_action    a time rule that a worker carries out
    webhook_action      called by an outside system (carrier, Meta, Razorpay, Google)
    post_call_action    done by the agent after the caller has hung up
    admin_action        a change made from the dashboard (or by an operator), recorded in the activity log

Each entry says who or what starts it (`initiated_by`), which component runs it (`executed_by`), how (`execution`), who may
(`permission`, and on what evidence: `permission_basis`), where it really lives (`handlers`: python, route, websocket, task,
SQL function or trigger, text marker), what its result is taken from (`result_source`), and how it is recorded TODAY
(`tracking`, `records_in`): nothing in this phase adds a record. Whether a capability is on, off or cannot run is NOT in the
registry: it depends on the workspace, the server and the employee, and dashboard/tools.py works it out from live state.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Mapping

CATEGORIES = ("model_tool", "agent_action", "application_action", "worker_action", "scheduled_action", "webhook_action",
              "post_call_action", "admin_action")
CATEGORY_TITLES = {
    "model_tool": "AI-callable tools",
    "agent_action": "Phone agent actions",
    "application_action": "Application actions",
    "worker_action": "Background workers",
    "scheduled_action": "Scheduled actions",
    "webhook_action": "Webhooks",
    "post_call_action": "After-the-call actions",
    "admin_action": "Administrative operations",
}
CATEGORY_BLURBS = {
    "model_tool": "Functions the language model can ask for during a call. The application runs them and returns the result; "
                  "the model never executes anything itself.",
    "agent_action": "Things the phone agent does during a call by its own rules (ending a call, nudging, playing a line). "
                    "The model does not choose these.",
    "application_action": "Business operations the dashboard, its workers or the database run: publishing, buying a number, "
                          "sending a message. None is a model tool.",
    "worker_action": "Loops and tasks that run in the background with nobody clicking: the dialler, the WhatsApp replier, the "
                     "calendar sync.",
    "scheduled_action": "Time rules (a reminder the day before, a stop at 6 PM). A worker above carries each one out.",
    "webhook_action": "Entry points an outside system calls: the carrier, Meta, Razorpay, Google.",
    "post_call_action": "What the agent does once the caller has hung up: notes, costs, recordings, the call's record.",
    "admin_action": "Changes made from the dashboard, or by an operator from a terminal. Each is already recorded in the "
                    "Activity log.",
}
# The first word of every id in a category, so an id says what kind of thing it is.
CATEGORY_PREFIX = {"model_tool": "model", "agent_action": "agent", "application_action": "app", "worker_action": "worker",
                   "scheduled_action": "schedule", "webhook_action": "webhook", "post_call_action": "postcall",
                   "admin_action": "admin"}
# How a capability runs.
EXECUTIONS = ("live", "internal", "request", "background", "scheduled", "webhook", "post_call", "trigger")
EXECUTION_TITLES = {"live": "Live, during a call", "internal": "Inside the agent", "request": "When someone clicks",
                    "background": "In the background", "scheduled": "On a schedule", "webhook": "When called from outside",
                    "post_call": "After the call", "trigger": "By the database"}

# Outside things a capability depends on. The Inventory shows each one; the dashboard works out whether it is set up.
INTEGRATIONS = {
    "postgres": "The database", "vobiz": "Vobiz (telephony)", "exotel": "Exotel (telephony)", "meta_whatsapp": "WhatsApp (Meta)",
    "google_calendar": "Google Calendar", "google_sheets": "Google Sheets", "google_signin": "Google sign-in",
    "razorpay": "Razorpay", "smtp": "Email (SMTP)", "tavily": "Tavily web search", "sarvam": "Sarvam (speech and chat)",
    "groq": "Groq (chat)", "cartesia": "Cartesia (voice)", "supabase": "Supabase (recording storage)",
    "call_llm": "The call's language model", "call_tts": "The call's voice", "call_stt": "Speech recognition",
    "disk": "The agent's disk", "browser": "The owner's browser",
}

# Who may start it. Keys are fixed; permission_basis says how we know (never "verified" until the viewer sweep has run).
PERMISSIONS = {
    "none": "Not started by a person: nobody's permission is involved",
    "caller": "Any caller who reaches the line",
    "any_member": "Any signed-in member of the workspace",
    "owner_manager": "Owner or manager (a viewer is refused)",
    "owner": "Owner only",
    "money_roles": "Owner or manager (the money roles)",
    "role_checked": "A role check exists in the code; which roles it allows was not read automatically",
    "member_unguarded": "Signed-in members: no role check found in the code",
    "public_flow": "Anyone (the sign-in flow)",
    "signature": "The sender's signature is checked",
    "secret": "A secret in the address or header is checked",
    "token": "A one-use token is checked",
    "operator": "An operator with server access (run through ./deploy.sh)",
}
PERMISSION_BASES = ("not applicable", "static code reading", "database function", "carrier secret")

# Availability rules: how the dashboard decides whether a capability is on, off or cannot run for an employee. Evaluated in
# dashboard/tools.py from live state; "always" means the code has no switch for it (checked, not assumed).
AVAILABILITY_PREFIXES = ("always", "on_demand", "operator", "agent_flag", "agent_value", "agent_search", "agent_reporting",
                         "setting", "workspace", "action", "integration", "unknown")

# closure: a function defined inside create_app() (a route handler), named as "path/to/file.py:function": it cannot be imported, so the test
# finds it in the file's syntax tree instead.
HANDLER_KINDS = ("py", "closure", "route", "ws", "task", "sql", "trigger", "marker")


@dataclass(frozen=True)
class Control:
    """Where an existing switch for this capability is. The registry adds no switch of its own."""
    kind: str = "none"          # link | server | protected | none
    label: str = ""
    href: str = ""              # a dashboard path; {employee_id} is filled in for the employee being viewed

    def __post_init__(self) -> None:
        if self.kind not in ("link", "server", "protected", "none"):
            raise ValueError(f"control kind {self.kind!r}")


@dataclass(frozen=True)
class Capability:
    id: str
    name: str
    summary: str
    category: str
    execution: str
    initiated_by: str
    executed_by: str
    handlers: tuple[str, ...]                 # "py:module:qualname", "route:POST /path", "ws:/path", "task:name", ...
    inputs: str = ""
    outputs: str = ""
    result_source: str = ""
    permission: str = "none"
    permission_basis: str = "not applicable"
    permission_note: str = ""
    depends_on: tuple[str, ...] = ()
    availability: str = "unknown"
    timeout_s: float | None = None
    retry: str = "none"
    failure: str = ""
    control: Control = field(default_factory=Control)
    tracking: str = "none"
    records_in: tuple[str, ...] = ()
    schedule: str = ""                         # scheduled actions: the rule, in words
    schema: Mapping | None = None              # only a model tool has an enforced schema (the function schema it is offered with)
    audit_action: str = ""                     # admin actions: the activity-log name this entry is keyed by
    correlation_root: str = ""                 # the real row ids join on, if one exists ("" = no reliable one)
    known_gaps: tuple[str, ...] = ()
    implementation: str = "implemented"

    @property
    def group(self) -> str:
        """A heading to group entries under inside their category (admin actions by area)."""
        return self.id.split(".")[1] if self.category == "admin_action" and "." in self.id else ""


class RegistryError(ValueError):
    pass


def handler_kind(handler: str) -> str:
    return handler.split(":", 1)[0]


_ID = re.compile(r"^[a-z_]+(\.[a-z0-9_]+){1,3}$")


def validate(entries: list[Capability]) -> list[str]:
    """Every way an entry can be wrong that does not need the source: the problems, as sentences ([] if none)."""
    problems: list[str] = []
    seen: set[str] = set()
    for c in entries:
        where = f"{c.id}:"
        if not _ID.match(c.id):
            problems.append(f"{where} the id is not lowercase words joined by dots")
        if c.id in seen:
            problems.append(f"{where} registered twice")
        seen.add(c.id)
        if c.category not in CATEGORIES:
            problems.append(f"{where} category {c.category!r} is not one of the eight")
        if c.category in CATEGORY_PREFIX and c.id.split(".")[0] != CATEGORY_PREFIX[c.category]:
            problems.append(f"{where} the id of a {c.category} starts with {CATEGORY_PREFIX[c.category]}.")
        if c.execution not in EXECUTIONS:
            problems.append(f"{where} execution {c.execution!r}")
        if c.permission not in PERMISSIONS:
            problems.append(f"{where} permission {c.permission!r}")
        if c.permission_basis not in PERMISSION_BASES:
            problems.append(f"{where} permission_basis {c.permission_basis!r}")
        for dep in c.depends_on:
            if dep not in INTEGRATIONS:
                problems.append(f"{where} depends on {dep!r}, which is not a known integration")
        if c.availability.split(":", 1)[0] not in AVAILABILITY_PREFIXES:
            problems.append(f"{where} availability {c.availability!r}")
        if not c.name.strip() or not c.summary.strip():
            problems.append(f"{where} needs a name and a summary")
        for field_name in ("initiated_by", "executed_by", "result_source", "tracking"):
            if not getattr(c, field_name).strip():
                problems.append(f"{where} {field_name} is empty")
        if not c.handlers:
            problems.append(f"{where} names no handler: it must say where it really lives")
        for h in c.handlers:
            if handler_kind(h) not in HANDLER_KINDS or ":" not in h or not h.split(":", 1)[1].strip():
                problems.append(f"{where} handler {h!r} is not kind:target with a known kind")
        if c.category == "model_tool":
            if not c.schema:
                problems.append(f"{where} a model tool carries the schema it is offered with")
            elif not (c.schema.get("type") == "function" and (c.schema.get("function") or {}).get("name")):
                problems.append(f"{where} its schema is not an OpenAI-style function schema")
        elif c.schema is not None:
            problems.append(f"{where} only a model tool has a schema: this is not a tool the model can call")
        if c.category == "scheduled_action" and not c.schedule:
            problems.append(f"{where} a scheduled action says its schedule")
        if c.category == "admin_action" and not c.id.startswith("admin."):
            problems.append(f"{where} administrative ids start with admin.")
        if c.category == "admin_action" and c.id.startswith("admin.") and c.audit_action != c.id[len("admin."):] \
                and not c.id.startswith("admin.unaudited."):
            problems.append(f"{where} the audit action must be the id without 'admin.'")
        if c.category != "admin_action" and c.audit_action:
            problems.append(f"{where} only an administrative entry is keyed by an audit action")
        if c.category == "model_tool" and c.permission != "none":
            problems.append(f"{where} a model tool is not started by a person")
        if c.control.kind == "link" and not c.control.href.startswith("/"):
            problems.append(f"{where} a control link is a dashboard path")
        if c.implementation not in ("implemented", "implemented_with_gaps"):
            problems.append(f"{where} implementation {c.implementation!r}")
        if c.implementation == "implemented_with_gaps" and not c.known_gaps:
            problems.append(f"{where} says it has gaps and names none")
        if c.implementation == "implemented" and c.known_gaps:
            problems.append(f"{where} names gaps but is marked implemented without gaps")
    return problems


def _load() -> list[Capability]:
    from voice_agent.capabilities import (admin_actions, agent_actions, app_actions, model_tools, post_call, scheduled,
                                          webhooks, workers)
    out: list[Capability] = []
    for module in (model_tools, agent_actions, app_actions, workers, scheduled, webhooks, post_call, admin_actions):
        out.extend(module.ENTRIES)
    return out


ENTRIES: list[Capability] = _load()
problems = validate(ENTRIES)
if problems:  # a broken registry must not import quietly: the dashboard and the tests both stop here
    raise RegistryError("the capability registry is invalid:\n  " + "\n  ".join(problems))
REGISTRY: dict[str, Capability] = {c.id: c for c in ENTRIES}


def get(capability_id: str) -> Capability | None:
    return REGISTRY.get(capability_id)


def by_category() -> dict[str, list[Capability]]:
    out: dict[str, list[Capability]] = {c: [] for c in CATEGORIES}
    for c in ENTRIES:
        out[c.category].append(c)
    return out


def handlers_of(kind: str) -> dict[str, str]:
    """Every handler of one kind (py, route, ws, task, sql, trigger, marker) -> the capability id that names it."""
    found: dict[str, str] = {}
    for c in ENTRIES:
        for h in c.handlers:
            if handler_kind(h) == kind:
                found.setdefault(h.split(":", 1)[1].strip(), c.id)
    return found
