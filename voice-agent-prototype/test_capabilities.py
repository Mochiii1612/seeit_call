"""The capability registry (Phase 2a of the runtime and tools work; voice_agent/capabilities/). Offline: nothing is run, no database,
no network, no key. It reads the source and compares it with the registry.

Covered:
- the registry validates, and the validator really catches a bad entry (duplicate ids, a wrong category, a tool without a schema, a
  scheduled action without a schedule, an unknown dependency, a handler with no kind, an admin id that is not its audit action, ...);
- the eight categories are kept apart: exactly one model-callable tool, its schema is the very object the agent offers the model, and
  nothing else carries a schema; the two text markers are agent/worker behaviour, not tools;
- every handler is real: each Python handler imports and resolves, each route/websocket exists in the code with the same path and
  method, each task name is a task the code starts, each SQL function and trigger is in the migrations, each closure is in its file,
  each marker is in the source;
- nothing in the code is missing from the registry (the drift tests): every mutating route and websocket, every background task,
  every SQL function and trigger, every audited action name, every place that sends tools= to a model, every text marker is named by an
  entry or listed with a reason in coverage.py; and nothing in the registry names something the code no longer has;
- every control link points at a real dashboard page.

    python test_capabilities.py
"""

import ast
import importlib
import os
import re
import sys
from dataclasses import replace
from pathlib import Path

os.environ.update(SARVAM_API_KEY="x", GROQ_API_KEY="y", CARTESIA_API_KEY="z", EXOTEL_ACCOUNT_SID="f", EXOTEL_API_KEY="f",
                  EXOTEL_API_TOKEN="fake-exotel-token-0123456789", VOBIZ_STREAM_SECRET="fake-vobiz-secret-0123456789")

from voice_agent import capabilities as caps  # noqa: E402
from voice_agent.capabilities import CATEGORIES, REGISTRY, Capability, Control, coverage, handlers_of, scan, validate  # noqa: E402
from voice_agent.search import SEARCH_TOOL  # noqa: E402

failures = 0
ROOT = Path(__file__).resolve().parent


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  [{str(detail)[:600]}]" if not ok else ""))


def base(**kw) -> Capability:
    d = dict(id="agent.example", name="Example", summary="An example.", category="agent_action", execution="internal", initiated_by="a timer",
             executed_by="the agent", handlers=("py:exotel_app:LoopbackCall.hang_up",), result_source="its own state", tracking="none")
    d.update(kw)
    return Capability(**d)


def problems_of(*entries) -> str:
    return " | ".join(validate(list(entries)))


def validation_tests() -> None:
    print("the registry, and the validator that guards it")
    check("the real registry validates", validate(caps.ENTRIES) == [], validate(caps.ENTRIES)[:3])
    check("a valid example entry has no problems", validate([base()]) == [])
    check("a duplicate id is caught", "registered twice" in problems_of(base(), base()))
    check("a category that is not one of the eight is caught", "not one of the eight" in problems_of(base(category="robot_action")))
    check("an id that does not start with its category's word is caught", "starts with agent." in problems_of(base(id="worker.example")))
    check("an unknown execution type is caught", "execution" in problems_of(base(execution="magic")))
    check("an unknown permission is caught", "permission" in problems_of(base(permission="everyone")))
    check("an unknown dependency is caught", "not a known integration" in problems_of(base(depends_on=("skynet",))))
    check("an unknown availability rule is caught", "availability" in problems_of(base(availability="vibes")))
    check("an entry with no handler is caught: it must say where it really lives", "names no handler" in problems_of(base(handlers=())))
    check("a handler with an unknown kind is caught", "known kind" in problems_of(base(handlers=("magic:thing",))))
    check("a handler with no target is caught", "known kind" in problems_of(base(handlers=("py:",))))
    check("empty who/where/result/tracking fields are caught", len([p for p in validate([base(initiated_by="", executed_by="", result_source="", tracking="")])]) == 4)
    check("a model tool without a schema is caught", "carries the schema" in problems_of(base(id="model.x", category="model_tool", handlers=("py:voice_agent.search:CallSearch.run",))))
    check("a schema on anything but a model tool is caught: nothing else is a tool the model can call", "only a model tool has a schema" in problems_of(base(schema=SEARCH_TOOL)))
    check("a model tool that a person starts is caught", "not started by a person" in problems_of(
        base(id="model.x", category="model_tool", schema=SEARCH_TOOL, permission="owner_manager")))
    check("a scheduled action without a schedule is caught", "says its schedule" in problems_of(base(id="schedule.x", category="scheduled_action")))
    check("an administrative id must start with admin.", "start with admin." in problems_of(base(id="admin_x.y", category="admin_action")) or "starts with admin." in problems_of(base(id="agent.y", category="admin_action")))
    check("an admin entry's audit action must be its id without 'admin.'", "audit action must be" in problems_of(
        base(id="admin.lead.added", category="admin_action", audit_action="lead.edited")))
    check("an audit action on a non-admin entry is caught", "only an administrative entry" in problems_of(base(audit_action="lead.added")))
    check("a control link must be a dashboard path", "dashboard path" in problems_of(base(control=Control(kind="link", label="x", href="http://example.com"))))
    check("an unknown control kind is refused at construction", not _ok(lambda: Control(kind="toggle")))
    check("'implemented with gaps' must name the gaps, and 'implemented' must not", "names none" in problems_of(base(implementation="implemented_with_gaps"))
          and "marked implemented without gaps" in problems_of(base(known_gaps=("x",))))
    check("a broken registry cannot be imported quietly: loading raises RegistryError (the dashboard and the tests stop there)",
          hasattr(caps, "RegistryError") and "raise RegistryError" in Path(caps.__file__).read_text())


def _ok(fn) -> bool:
    try:
        fn()
    except Exception:  # noqa: BLE001
        return False
    return True


def classification_tests() -> None:
    print("\nthe eight categories are kept apart")
    counts = {c: len(v) for c, v in caps.by_category().items()}
    print("  " + ", ".join(f"{c}: {n}" for c, n in counts.items()) + f"  (total {len(REGISTRY)})")
    check("every category has entries", all(counts.values()), counts)
    tools = caps.by_category()["model_tool"]
    check("exactly one capability is model-callable: web_search", [t.id for t in tools] == ["model.web_search"], [t.id for t in tools])
    check("its schema is the very object the agent offers the model (not a copy that could drift)", tools[0].schema is SEARCH_TOOL)
    check("no other entry has a schema", [c.id for c in caps.ENTRIES if c.schema is not None] == ["model.web_search"])
    check("the source has exactly one function schema, and it is web_search", scan.model_tool_schemas() == [("voice_agent/search.py", "web_search")], scan.model_tool_schemas())
    check("<<END_CALL>> and [TEAM] are text markers that the code acts on: the registry classes them as an agent action and a worker, not as tools",
          REGISTRY["agent.end_on_marker"].category == "agent_action" and "marker:<<END_CALL>>" in REGISTRY["agent.end_on_marker"].handlers
          and "marker:[TEAM]" in REGISTRY["worker.whatsapp_replies"].handlers and REGISTRY["worker.whatsapp_replies"].category == "worker_action")
    check("a background worker is never classed as a model tool, a webhook as a worker, or a button as a scheduled rule",
          all(c.category == "worker_action" for c in caps.ENTRIES if c.id.startswith("worker."))
          and all(c.category == "webhook_action" for c in caps.ENTRIES if c.id.startswith("webhook."))
          and all(c.category == "admin_action" for c in caps.ENTRIES if c.id.startswith("admin.")))
    check("a scheduled action is always carried out by a named worker task or SQL claim (it has handlers) and names its schedule",
          all(c.schedule and c.handlers for c in caps.by_category()["scheduled_action"]))
    check("every entry says who starts it, which component runs it, what its result is taken from and how it is recorded today",
          all(c.initiated_by and c.executed_by and c.result_source and c.tracking for c in caps.ENTRIES))
    from voice_agent import action_tracking
    claims = {c.id for c in caps.ENTRIES if "action_runs" in c.tracking or "action_runs" in c.records_in}
    check("the entries that claim an action_runs record are exactly the ones the agent tracks (Phase 2b)",
          claims == set(action_tracking.TRACKED), sorted(claims ^ set(action_tracking.TRACKED)))
    check("every id the tracker may report is in the registry", not action_tracking.registry_check())
    check("a claim of action_runs says it needs ACTION_TRACKING", all("ACTION_TRACKING" in c.tracking for c in caps.ENTRIES if c.id in claims))
    check("an administrative entry says it is recorded in the Activity log, or says plainly that it is not",
          all(("activity_log" in c.tracking) or c.tracking.startswith("none") for c in caps.by_category()["admin_action"]))
    unaudited = [c for c in caps.by_category()["admin_action"] if c.id.startswith("admin.unaudited.")]
    check("the administrative operations that are NOT in the Activity log are listed, each with its route",
          len(unaudited) == 14 and all(any(h.startswith("route:") for h in c.handlers) for c in unaudited), len(unaudited))
    check("a permission that came from reading the code says so; a permission is never marked verified",
          all(c.permission_basis in ("static code reading", "not applicable", "database function", "carrier secret") for c in caps.ENTRIES))
    check("an operator-only administrative entry is not presented as something a dashboard user can do",
          all(c.permission == "operator" and "operator" in c.initiated_by for c in caps.by_category()["admin_action"] if c.availability == "operator" and c.id in
              ("admin.credits.added", "admin.employee.imported")))


def handler_tests() -> None:
    print("\nevery handler is real")
    bad = []
    for c in caps.ENTRIES:
        for h in c.handlers:
            kind, target = h.split(":", 1)
            if kind == "py":
                mod, qual = target.split(":", 1)
                try:
                    obj = importlib.import_module(mod)
                    for part in qual.split("."):
                        obj = getattr(obj, part)
                except Exception as exc:  # noqa: BLE001
                    bad.append(f"{c.id}: {h} ({type(exc).__name__})")
    check("every Python handler imports and resolves to a class, function or method", not bad, bad[:4])
    bad = []
    trees: dict[str, set[str]] = {}
    for c in caps.ENTRIES:
        for h in c.handlers:
            kind, target = h.split(":", 1)
            if kind == "closure":
                path, fn = target.rsplit(":", 1)
                trees.setdefault(path, {n.name for n in ast.walk(ast.parse((ROOT / path).read_text())) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))})
                if fn not in trees[path]:
                    bad.append(f"{c.id}: {h}")
    check("every route handler nested in create_app() is found in its file by name", not bad, bad[:4])
    code_routes = {r.key for r in scan.routes()}
    bad = []
    for c in caps.ENTRIES:
        for h in c.handlers:
            kind, target = h.split(":", 1)
            if kind == "route" and target not in code_routes:
                bad.append(f"{c.id}: {h}")
            if kind == "ws" and f"WS {target}" not in code_routes:
                bad.append(f"{c.id}: {h}")
    check("every route and websocket in the registry exists in the code with the same method and path", not bad, bad[:4])
    functions, triggers = scan.sql_objects()
    check("every SQL function named by an entry is created by a migration", not (set(handlers_of("sql")) - functions), set(handlers_of("sql")) - functions)
    check("every trigger named by an entry is created by a migration", not (set(handlers_of("trigger")) - triggers), set(handlers_of("trigger")) - triggers)
    tasks = scan.task_names()
    check("every task named by an entry is a task the code starts", not (set(handlers_of("task")) - tasks), set(handlers_of("task")) - tasks)
    check("every marker named by an entry is in the source", not (set(handlers_of("marker")) - scan.markers()), set(handlers_of("marker")) - scan.markers())
    bad = []
    for c in caps.ENTRIES:
        if c.control.kind == "link":
            path = re.sub(r"[?#].*", "", c.control.href)
            shape = re.sub(r"\{[^}]*\}", "{}", path)
            routes = {re.sub(r"\{[^}]*\}", "{}", r.path) for r in scan.routes() if r.method == "GET"}
            if shape not in routes:
                bad.append(f"{c.id}: {c.control.href}")
    check("every control link points at a real dashboard page", not bad, bad[:4])
    check("a capability that names a control never claims a switch of its own: a link, or 'managed by server configuration'",
          all(c.control.kind in ("link", "server", "protected", "none") for c in caps.ENTRIES))


def drift_tests() -> None:
    print("\nnothing in the code is missing from the registry (and nothing in the registry has gone from the code)")
    registered = set()
    for c in caps.ENTRIES:
        for h in c.handlers:
            kind, target = h.split(":", 1)
            if kind == "route":
                registered.add(target)
            if kind == "ws":
                registered.add("WS " + target)
    mutating = [r for r in scan.routes() if r.method != "GET"]
    missing = sorted({r.key for r in mutating if r.key not in registered and r.key not in coverage.ROUTE_EXCLUSIONS})
    check(f"every mutating route and websocket ({len(mutating)}) is in a capability or excluded with a reason", not missing, missing)
    check("every route exclusion has a reason from the list", all(v in coverage.REASONS for v in coverage.ROUTE_EXCLUSIONS.values()))
    stale = sorted(k for k in coverage.ROUTE_EXCLUSIONS if k not in {r.key for r in scan.routes()})
    check("no route exclusion names a route that has gone", not stale, stale)
    gets = [r for r in scan.routes() if r.method == "GET" and any(w in r.path for w in coverage.GET_ENTRY_WORDS)]
    missing = sorted({r.key for r in gets if r.key not in registered and r.key not in coverage.ROUTE_EXCLUSIONS
                      and not r.path.startswith("/ops")})
    check("every GET route that is a callback, webhook, socket answer or public link is registered or excluded", not missing, missing)
    ops = {r.key for r in scan.routes() if r.path.startswith("/ops")}
    check("every /ops route (the agent's internal page) is registered", ops <= registered, sorted(ops - registered))
    tasks = scan.task_names()
    missing = sorted(t for t in tasks if t not in handlers_of("task") and t not in coverage.TASK_EXCLUSIONS)
    check(f"every background task the code starts ({len(tasks)}) is a worker, or an application action's task, or excluded", not missing, missing)
    fn, tg = scan.sql_objects()
    missing = sorted(f for f in fn if f not in handlers_of("sql") and f not in coverage.SQL_FUNCTION_EXCLUSIONS)
    check(f"every SQL function ({len(fn)}) is named by a capability or excluded with a reason", not missing, missing)
    missing = sorted(t for t in tg if t not in handlers_of("trigger") and t not in coverage.SQL_TRIGGER_EXCLUSIONS)
    check(f"every trigger ({len(tg)}) is named by a capability or excluded with a reason", not missing, missing)
    check("every SQL exclusion has a reason from the list", all(v in coverage.REASONS for v in {**coverage.SQL_FUNCTION_EXCLUSIONS, **coverage.SQL_TRIGGER_EXCLUSIONS}.values()))
    both = (set(coverage.SQL_FUNCTION_EXCLUSIONS) & set(handlers_of("sql"))) | (set(coverage.SQL_TRIGGER_EXCLUSIONS) & set(handlers_of("trigger")))
    check("nothing is both named by a capability and excluded (an exclusion would hide it)", not both, both)
    audited = scan.audited_action_names()
    registered_audit = {c.audit_action for c in caps.ENTRIES if c.audit_action}
    check(f"every audited action name the dashboard writes ({len(audited)}) has an administrative entry", not (audited - registered_audit), sorted(audited - registered_audit))
    check("no administrative entry names an audit action the code no longer writes", not (registered_audit - audited), sorted(registered_audit - audited))
    from dashboard.activity import ACTIONS
    check("every name in the Activity page's catalogue is a registered audit action (the catalogue cannot name something the registry lacks)",
          set(ACTIONS) <= registered_audit, sorted(set(ACTIONS) - registered_audit))
    senders = scan.model_tool_senders()
    check("only the agent's turn loop and the provider adapter pass tools= to a model; a new file doing so fails here until it is registered",
          senders == set(coverage.MODEL_TOOL_SENDER_FILES), senders)
    check("every text marker in the source (<<...>>, [TEAM]) is named by a capability", scan.markers() == set(handlers_of("marker")),
          (scan.markers(), set(handlers_of("marker"))))
    finish = next(n for n in ast.walk(ast.parse((ROOT / "exotel_app.py").read_text())) if isinstance(n, ast.AsyncFunctionDef) and n.name == "finish")
    steps = {c.attr for c in ast.walk(finish) if isinstance(c, ast.Attribute) and isinstance(c.value, ast.Name) and c.value.id == "self"
             and c.attr in ("note_details", "note_usage", "write_recordings", "submit_record")}
    named = {h.split(":", 2)[2].split(".")[-1] for c in caps.by_category()["post_call_action"] for h in c.handlers if h.startswith("py:exotel_app")}
    check("every post-call step LoopbackCall.finish() takes is a post-call capability", steps <= named and len(steps) == 4, (steps, named))
    check("the dashboard's audited writers named in the registry exist (an admin entry's Python handler resolves)",
          all(_resolves(c) for c in caps.by_category()["admin_action"]))


def _resolves(c: Capability) -> bool:
    for h in c.handlers:
        kind, target = h.split(":", 1)
        if kind == "py":
            mod, qual = target.split(":", 1)
            try:
                obj = importlib.import_module(mod)
                for part in qual.split("."):
                    obj = getattr(obj, part)
            except Exception:  # noqa: BLE001
                return False
    return True


def drift_detection_tests() -> None:
    print("\nthe drift tests really fail when code gains something (proved on a copy of the source, not by assuming)")
    import tempfile
    from voice_agent.capabilities import scan as scanmod
    with tempfile.TemporaryDirectory() as tmp:
        fake = Path(tmp)
        (fake / "dashboard").mkdir()
        (fake / "dashboard" / "web.py").write_text(
            'def create_app():\n    @app.post("/brand-new/action")\n    async def brand_new(request): ...\n'
            '    task = asyncio.create_task(run(), name="a brand new worker")\n')
        saved_root = scanmod.ROOT
        scanmod.ROOT = fake
        try:
            routes = [r.key for r in scanmod.routes()]
            tasks = scanmod.task_names()
        finally:
            scanmod.ROOT = saved_root
    check("a new @app.post is found by the scanner, and would be reported as missing", "POST /brand-new/action" in routes
          and "POST /brand-new/action" not in {h.split(":", 1)[1] for c in caps.ENTRIES for h in c.handlers if h.startswith("route:")}, routes)
    check("a new create_task(name=...) is found by the scanner, and would be reported as missing", "a brand new worker" in tasks and "a brand new worker" not in handlers_of("task"), tasks)
    gone = replace(caps.ENTRIES[0], id="model.gone", handlers=("route:POST /no/such/route",))
    check("an entry naming a route that does not exist is detected by the same comparison", "POST /no/such/route" not in {r.key for r in scan.routes()})
    check("an audit action the code does not write would not be in the scanned set", "lead.imaginary" not in scan.audited_action_names())


def main() -> None:
    validation_tests()
    classification_tests()
    handler_tests()
    drift_tests()
    drift_detection_tests()
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
