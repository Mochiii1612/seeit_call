"""The employee page's Tools & Actions inventory (Phase 2a of the runtime and tools work, 30 Dec 2026).

    view = await tools.view(db, session, employee_id, settings, act=act_view)      # the Inventory
    one  = tools.detail(view, "worker.dialer")                                       # one capability

The registry (voice_agent/capabilities) says what each capability IS: who starts it, what runs it, where it lives in the code.
It says nothing about whether it is on. That is worked out here, for this employee and workspace, from live state:

  * the Actions tab's own evaluation (dashboard/actions.py): answering, call-backs, reminders, campaigns, Pipeline calls, WhatsApp,
    prices, and what each needs (the line, credit, WhatsApp, Calendar, Sheet);
  * the phone agent's last report (Phase 1: dashboard/runtime.py): its flags, search, limits and database features;
  * this server's settings, and the workspace's own switches.

A capability whose state cannot be read from any of those is "Unknown", never "On". A capability the code gives no switch for is
"Always on" (said as a fact about the code, from the registry's own `availability: always`), and one that only runs when a person does
something is "Runs when used". Nothing on this page changes a setting: each capability links to the existing control for it, or says it
is managed by server configuration.

Read-only. Any signed-in member of the workspace may open it; another workspace's employee is a 404.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import psycopg

from dashboard import actions, runtime
from dashboard.config import DashboardSettings
from dashboard.db import Database
from voice_agent import capabilities as caps
from voice_agent.capabilities import CATEGORIES, CATEGORY_BLURBS, CATEGORY_TITLES, EXECUTION_TITLES, INTEGRATIONS, PERMISSIONS, Capability

SCHEMA = 1
# State words the page shows. "always" and "on_demand" and "operator" are facts about the code, not claims that something is switched on.
STATES = {
    "on": "On", "off": "Off", "blocked": "Can't run", "server": "Not available on this server", "unknown": "Unknown",
    "always": "Always on", "on_demand": "Runs when used", "operator": "Run by an operator", "test": "On (test mode)",
}
AREA_TITLES = {
    "ai_skip": "Numbers the AI does not answer", "batch": "Course batches", "business": "Business profile", "calendar": "Calendar",
    "callout": "Call-backs", "callouts": "Call-backs", "campaign": "Campaigns", "conversations": "Conversations", "credits": "Credits",
    "dnc": "Do-not-call list", "document": "Documents", "employee": "Employees", "fact": "Facts", "lead": "Leads", "leads": "Leads",
    "number": "Phone numbers", "offering": "Offerings", "pipeline": "Pipeline", "reminders": "Reminder calls", "signed_in": "Sign-in",
    "unaudited": "Not in the Activity log", "whatsapp": "WhatsApp", "workspace": "Workspace",
}


def _state(key: str, text: str = "", why: str = "", source: str = "") -> dict:
    return {"state": key, "state_text": STATES[key], "text": text or STATES[key], "why": why, "source": source}


class Context:
    """The live state the availability rules read, gathered once per page."""

    def __init__(self, settings: DashboardSettings, act: dict | None, report: dict | None, report_fresh: bool, pipeline_on: bool | None) -> None:
        self.settings = settings
        self.actions = {a["key"]: a for a in (act or {}).get("actions", [])}
        self.integrations = {i["key"]: i for i in (act or {}).get("integrations", [])}
        self.report = report
        self.report_fresh = report_fresh
        self.pipeline_on = pipeline_on

    def agent_value(self, path: str):
        node = self.report
        for part in path.split("."):
            if not isinstance(node, dict) or part not in node:
                return None
            node = node[part]
        return node


def availability(c: Capability, ctx: Context) -> dict:
    """How this capability stands for this employee and workspace, from live state. See the module docstring for the vocabulary."""
    rule = c.availability
    kind, _, arg = rule.partition(":")
    if kind == "always":
        return _state("always", "Always on", "The code has no switch for it.", "the code")
    if kind == "on_demand":
        return _state("on_demand", "Runs when used", "It runs only when a person or the system does the thing it is for.", "the code")
    if kind == "operator":
        return _state("operator", "Run by an operator", "Done from a terminal with ./deploy.sh; there is no dashboard button.", "the code")
    if kind == "unknown":
        return _state("unknown", why="Nothing reports this.", source="none")
    if kind in ("agent_flag", "agent_value", "agent_search", "agent_reporting"):
        return _agent_state(kind, arg, ctx)
    if kind == "setting":
        return _setting_state(arg, ctx)
    if kind == "workspace":
        if arg == "pipeline":
            if ctx.pipeline_on is None:
                return _state("unknown", why="The workspace's Pipeline switch could not be read.", source="workspaces.pipeline")
            return _state("on" if ctx.pipeline_on else "off", "The Pipeline is on for this workspace" if ctx.pipeline_on else "The Pipeline is off for this workspace",
                          source="workspaces.pipeline")
        return _state("unknown", why=f"No rule for workspace field {arg!r}.", source="none")
    if kind == "action":
        a = ctx.actions.get(arg)
        if a is None:
            return _state("unknown", why="The Actions tab does not report this one for this employee.", source="Actions tab")
        key = {"on": "on", "off": "off", "blocked": "blocked", "server": "server"}.get(a["state"], "unknown")
        return _state(key, why=a.get("why") or "", source="Actions tab: " + a["title"])
    if kind == "integration":
        i = ctx.integrations.get(arg)
        if i is None:
            return _state("off", "Not set up for this workspace", source="Actions tab: what it needs")
        key = {"ok": "on", "warn": "blocked", "bad": "blocked", "none": "off"}.get(i["state"], "unknown")
        return _state(key, i.get("text", ""), source="Actions tab: " + i["name"])
    return _state("unknown", why=f"No rule for {rule!r}.", source="none")


def _agent_state(kind: str, arg: str, ctx: Context) -> dict:
    if ctx.report is None:
        return _state("unknown", why="No agent has reported, so its settings are not known (the Runtime tab says why).", source="agent report")
    note = "" if ctx.report_fresh else " The agent is not reporting now: this is what it last said."
    src = "the agent's report"
    if kind == "agent_reporting":
        return _state("on" if ctx.report_fresh else "off", "An agent is reporting" if ctx.report_fresh else "No agent is reporting now", source=src)
    if kind == "agent_flag":
        value = (ctx.report.get("flags") or {}).get(arg)
        if value is None:
            return _state("unknown", why="The agent's report does not include this flag." + note, source=src)
        return _state("on" if value else "off", why=note.strip(), source=src)
    if kind == "agent_search":
        s = ctx.report.get("search") or {}
        if "configured" not in s:
            return _state("unknown", why="The agent's report does not say." + note, source=src)
        return _state("on" if s["configured"] else "off", "Search is offered" if s["configured"] else "No search key is set on the agent",
                      why=note.strip(), source=src)
    value = ctx.agent_value(arg)
    if value is None:
        return _state("unknown", why=f"The agent's report does not include {arg}." + note, source=src)
    return _state("on" if value else "off", why=note.strip(), source=src)


def _setting_state(arg: str, ctx: Context) -> dict:
    name, _, want = arg.partition("=")
    if not hasattr(ctx.settings, name):
        return _state("unknown", why=f"This server has no setting {name!r}.", source="server settings")
    value = getattr(ctx.settings, name)
    src = f"this server's {name.upper()}"
    if want:
        return _state("on" if str(value) == want else "off", why=f"Set to {value!r}." if str(value) != want else "", source=src)
    if isinstance(value, bool):
        return _state("on" if value else "off", source=src)
    if value in (None, "", "off", "off ", False):
        return _state("off", source=src)
    if value == "mock":
        return _state("test", "On in test mode: nothing real is sent", source=src)
    return _state("on", source=src)


# ------------------------------------------------------------------ the view

def _entry(c: Capability, ctx: Context) -> dict:
    return {
        "id": c.id, "name": c.name, "summary": c.summary, "category": c.category, "group": c.group,
        "execution": c.execution, "execution_text": EXECUTION_TITLES[c.execution], "initiated_by": c.initiated_by,
        "executed_by": c.executed_by, "inputs": c.inputs, "outputs": c.outputs, "result_source": c.result_source,
        "permission": c.permission, "permission_text": PERMISSIONS[c.permission], "permission_basis": c.permission_basis,
        "permission_note": c.permission_note, "depends_on": [{"key": d, "label": INTEGRATIONS[d]} for d in c.depends_on],
        "availability": availability(c, ctx), "timeout_s": c.timeout_s, "retry": c.retry, "failure": c.failure,
        "control": {"kind": c.control.kind, "label": c.control.label, "href": c.control.href},
        "tracking": c.tracking, "records_in": list(c.records_in), "schedule": c.schedule, "audit_action": c.audit_action,
        "correlation_root": c.correlation_root, "known_gaps": list(c.known_gaps), "implementation": c.implementation,
        "handlers": [{"kind": h.split(":", 1)[0], "target": h.split(":", 1)[1]} for h in c.handlers],
        "schema": c.schema, "schema_text": json.dumps(c.schema, indent=2, ensure_ascii=False) if c.schema else "",
    }


async def _live_state(db: Database, session, settings: DashboardSettings, employee_id: str) -> tuple[dict | None, bool, bool | None]:
    """(the agent's cleaned report or None, whether an agent is reporting now, whether the Pipeline is on). Each read is on its own: a failure
    of one gives Unknown for what depends on it, never a failed page."""
    report, fresh, pipeline_on = None, False, None
    try:
        async with db.workspace(session.workspace_id, session.user_id) as q:
            row = await q.one("SELECT pipeline FROM workspaces WHERE id = %(ws)s")
            pipeline_on = bool(row["pipeline"]) if row else None
    except (psycopg.Error, OSError):
        pass
    try:
        async with db.workspace(session.workspace_id, session.user_id) as q:
            got = await q.one("SELECT config, newest_seen, any_fresh, db_now FROM runtime_platform(%(fresh)s::int)"
                              " WHERE app_workspace() = %(ws)s::uuid", fresh=settings.runtime_fresh_s)
            if got is not None and got["config"] is not None:
                report, fresh = runtime.clean(got["config"]), bool(got["any_fresh"])
    except (psycopg.Error, OSError):
        pass
    return report, fresh, pipeline_on


async def view(db: Database, session, employee_id: str, settings: DashboardSettings, *, act: dict | None = None) -> dict | None:
    """The whole Inventory for this employee; None if the employee is not in this workspace. `act` is the Actions tab's own view if the page already
    has it (it is read again if not)."""
    import uuid
    try:
        eid = uuid.UUID(str(employee_id))
    except (TypeError, ValueError):
        return None
    async with db.workspace(session.workspace_id, session.user_id) as q:
        e = await q.one("SELECT id, name FROM employees WHERE workspace_id = %(ws)s AND id = %(id)s", id=eid)
    if e is None:
        return None
    if act is None:
        act = await actions.view(db, session, str(eid), actions.Flags(
            credits_on=settings.credits_on, whatsapp_on=settings.whatsapp != "off", outbound_on=settings.outbound != "off",
            google_on=settings.google_enabled, calls_out_on=settings.calls_out_on, campaigns_on=settings.campaigns_on), datetime.now(timezone.utc))
    report, fresh, pipeline_on = await _live_state(db, session, settings, str(eid))
    ctx = Context(settings, act, report, fresh, pipeline_on)
    categories = []
    total = 0
    for key in CATEGORIES:
        entries = [_entry(c, ctx) for c in caps.by_category()[key]]
        total += len(entries)
        counts: dict[str, int] = {}
        for x in entries:
            counts[x["availability"]["state"]] = counts.get(x["availability"]["state"], 0) + 1
        sections: list[dict] = []
        if key == "admin_action":
            grouped: dict[str, list[dict]] = {}
            for x in entries:
                grouped.setdefault(x["group"], []).append(x)
            for g in sorted(grouped, key=lambda g: (g == "unaudited", AREA_TITLES.get(g, g))):
                sections.append({"heading": AREA_TITLES.get(g, g.replace("_", " ").title()), "key": g, "entries": grouped[g]})
        else:
            sections.append({"heading": "", "key": "", "entries": entries})
        categories.append({"key": key, "title": CATEGORY_TITLES[key], "blurb": CATEGORY_BLURBS[key], "count": len(entries), "counts": counts,
                           "sections": sections})
    return {"schema": SCHEMA, "employee": {"id": str(e["id"]), "name": e["name"]}, "total": total, "categories": categories,
            "state_words": STATES, "agent_reporting": fresh, "agent_report_known": report is not None,
            "note": "Registered from the source code and checked by tests. Whether each is on is worked out from live state, never assumed."}


def detail(inventory: dict, capability_id: str) -> dict | None:
    for cat in inventory["categories"]:
        for section in cat["sections"]:
            for entry in section["entries"]:
                if entry["id"] == capability_id:
                    return {**entry, "category_title": cat["title"]}
    return None


def to_json(inventory: dict) -> dict:
    return inventory
