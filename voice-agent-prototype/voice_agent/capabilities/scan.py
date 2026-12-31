"""Source scanners for the capability registry: what the code actually contains, read from the source files (never imported, so
nothing runs). test_capabilities.py compares these with the registry; dev/capability_report.py prints from them. Nothing in the
agent or the dashboard imports this module.

Everything here reads Python with `ast` and the SQL migrations with a regular expression. It finds:

    routes()                every @app.get/post/websocket/api_route (paths with module constants filled in)
    task_names()            every create_task(..., name=...)
    sql_objects()           every CREATE FUNCTION and CREATE TRIGGER in the migrations
    audited_action_names()  every name the dashboard writes to the activity log (literals, SQL strings and the known families)
    model_tool_schemas()    every dict that has the shape of a function schema offered to a model
    model_tool_senders()    every file that passes tools= to a model request
    markers()               the text markers the agent or the WhatsApp worker acts on (<<END_CALL>>, [TEAM])
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
SKIP_DIRS = {"venv", "__pycache__", "dev", "docs", "site", "site-src", "node_modules", "data", "logs", "recordings", "deploy"}


def py_files() -> list[Path]:
    """The production Python: the agent, its libraries and the dashboard; no tests, no tooling."""
    out = []
    for path in sorted(ROOT.rglob("*.py")):
        rel = path.relative_to(ROOT)
        if rel.parts[0] in SKIP_DIRS or path.name.startswith("test_") or path.name in ("call_fakes.py", "conftest.py"):
            continue
        out.append(path)
    return out


def _module_constants(path: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    try:
        tree = ast.parse(path.read_text())
    except (OSError, SyntaxError):
        return out
    for node in tree.body:
        if isinstance(node, ast.Assign) and len(node.targets) == 1 and isinstance(node.targets[0], ast.Name):
            value = _eval_str(node.value, out, {})
            if value is not None:
                out[node.targets[0].id] = value
    return out


def _module_tuple(path: Path, name: str) -> list[str]:
    try:
        tree = ast.parse(path.read_text())
    except (OSError, SyntaxError):
        return []
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == name for t in node.targets) \
                and isinstance(node.value, (ast.Tuple, ast.List, ast.Dict)):
            items = node.value.keys if isinstance(node.value, ast.Dict) else node.value.elts   # iterating a dict yields its keys
            return [e.value for e in items if isinstance(e, ast.Constant) and isinstance(e.value, str)]
    return []


def _constants_for(rel: str) -> dict[str, str]:
    """Names the route paths use: this file's own constants, and the other modules' that it reaches as module.NAME."""
    own = _module_constants(ROOT / rel)
    foreign = {}
    for mod in ("dashboard/dialer.py", "voice_agent/test_calls.py", "exotel_app.py"):
        for k, v in _module_constants(ROOT / mod).items():
            foreign[f"{Path(mod).stem}.{k}"] = v
    return {**foreign, **own}


def _eval_str(node, consts: dict[str, str], loop: dict[str, str]) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.Name):
        return loop.get(node.id) or consts.get(node.id)
    if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
        return consts.get(f"{node.value.id}.{node.attr}")
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        a, b = _eval_str(node.left, consts, loop), _eval_str(node.right, consts, loop)
        return None if a is None or b is None else a + b
    if isinstance(node, ast.JoinedStr):
        parts = []
        for v in node.values:
            if isinstance(v, ast.Constant):
                parts.append(str(v.value))
            elif isinstance(v, ast.FormattedValue):
                inner = _eval_str(v.value, consts, loop)
                if inner is None:
                    return None
                parts.append(inner)
        return "".join(parts)
    return None


@dataclass(frozen=True)
class Route:
    method: str     # GET, POST, WS
    path: str
    file: str
    handler: str

    @property
    def key(self) -> str:
        return f"{self.method} {self.path}"


def routes() -> list[Route]:
    out: list[Route] = []
    for rel in ("dashboard/web.py", "dashboard/whatsapp_web.py", "exotel_app.py", "voice_agent/ops.py", "voice_agent/test_calls.py"):
        path = ROOT / rel
        if not path.exists():
            continue
        consts = _constants_for(rel)
        tree = ast.parse(path.read_text())
        loops: dict[int, dict[str, str]] = {}
        for node in ast.walk(tree):  # `for _verb in ("pause", ...)`: its decorator-less app.post(f"...{_verb}") registrations
            if isinstance(node, ast.For) and isinstance(node.target, ast.Name) and isinstance(node.iter, (ast.Tuple, ast.List, ast.Attribute)):
                if isinstance(node.iter, ast.Attribute):  # module.NAME: a tuple of strings at the top of dashboard/<module>.py
                    values = _module_tuple(ROOT / "dashboard" / f"{getattr(node.iter.value, 'id', '')}.py", node.iter.attr)
                else:
                    values = [e.value for e in node.iter.elts if isinstance(e, ast.Constant) and isinstance(e.value, str)]
                for inner in ast.walk(node):
                    if isinstance(inner, ast.Call) and isinstance(inner.func, ast.Call):
                        for v in values:
                            call = inner.func
                            if isinstance(call.func, ast.Attribute) and call.func.attr in ("post", "get") and call.args:
                                p = _eval_str(call.args[0], consts, {node.target.id: v})
                                if p:
                                    out.append(Route(call.func.attr.upper(), p, rel, f"{node.target.id}={v}"))
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                if not (isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and isinstance(dec.func.value, ast.Name)
                        and dec.func.value.id in ("app", "router") and dec.args):
                    continue
                p = _eval_str(dec.args[0], consts, {})
                if p is None:
                    p = ast.unparse(dec.args[0])
                attr = dec.func.attr
                if attr == "websocket":
                    out.append(Route("WS", p, rel, node.name))
                elif attr == "api_route":
                    methods = ["GET"]
                    for kw in dec.keywords:
                        if kw.arg == "methods" and isinstance(kw.value, (ast.List, ast.Tuple)):
                            methods = [e.value for e in kw.value.elts if isinstance(e, ast.Constant)]
                    for m in methods:
                        out.append(Route(m.upper(), p, rel, node.name))
                elif attr in ("get", "post", "put", "delete"):
                    out.append(Route(attr.upper(), p, rel, node.name))
    return out


def task_names() -> set[str]:
    """Every create_task(..., name=...): an f-string name is shown as 'number order *'."""
    names: set[str] = set()
    for path in py_files():
        try:
            tree = ast.parse(path.read_text())
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "create_task":
                for kw in node.keywords:
                    if kw.arg == "name":
                        v = kw.value
                        if isinstance(v, ast.Constant) and isinstance(v.value, str):
                            names.add(v.value)
                        elif isinstance(v, ast.JoinedStr):
                            names.add("".join(p.value if isinstance(p, ast.Constant) else "*" for p in v.values))
    return names


def sql_objects() -> tuple[set[str], set[str]]:
    """(function names, trigger names) created by the migrations."""
    functions, triggers = set(), set()
    for path in sorted((ROOT / "dashboard" / "migrations").glob("*.sql")):
        text = path.read_text()
        functions |= set(re.findall(r"CREATE (?:OR REPLACE )?FUNCTION (\w+)\(", text))
        triggers |= set(re.findall(r"CREATE TRIGGER (\w+)", text))
    return functions, triggers


AREAS = {"ai_skip", "batch", "business", "calendar", "call", "callout", "callouts", "campaign", "credits", "dnc", "document", "employee", "fact",
         "lead", "leads", "number", "offering", "pipeline", "reminders", "whatsapp", "workspace", "conversations"}
NOT_ACTIONS_SUFFIX = (".html", ".js", ".csv", ".pdf", ".py", ".json", ".sql", ".css", ".png", ".jpg", ".wav", ".txt", ".md")
# Names written through a variable or an f-string, which no literal scan can see, are listed here once. The test that keeps this list
# honest: every name in it must be a key of the Activity page's catalogue or written somewhere by one of the functions named.
FAMILIES = {
    "pipeline": ("note", "enrolled", "no", "stop", "meeting", "move", "type", "reopen"),   # dashboard/pipeline.py act(): f"pipeline.{action}"
    "campaign": ("paused", "resumed", "stopped"),                                           # dashboard/campaigns.py set_state()
}
ALSO = ("signed_in",)


def audited_action_names() -> set[str]:
    names: set[str] = set()
    for path in sorted((ROOT / "dashboard").glob("*.py")):
        if path.name.startswith("test_"):
            continue
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                v = node.value
                if re.fullmatch(r"[a-z_]+\.[a-z_]+", v) and v.split(".")[0] in AREAS and not v.endswith(NOT_ACTIONS_SUFFIX):
                    names.add(v)
                elif "INSERT INTO activity_log" in v:
                    names |= set(re.findall(r"'([a-z_]+\.[a-z_]+)'", v))
    for area, verbs in FAMILIES.items():
        names |= {f"{area}.{verb}" for verb in verbs}
    names |= set(ALSO)
    names.discard("document.pdf")   # a WhatsApp media type, not an action
    return names


def model_tool_schemas() -> list[tuple[str, str]]:
    """(file, function name) of every dict shaped {"type": "function", "function": {"name": ...}}."""
    found = []
    for path in py_files():
        text = path.read_text()
        if '"type": "function"' not in text and "'type': 'function'" not in text:
            continue
        consts = _module_constants(path)
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Dict):
                keys = {k.value: v for k, v in zip(node.keys, node.values) if isinstance(k, ast.Constant)}
                if isinstance(keys.get("type"), ast.Constant) and keys["type"].value == "function" and isinstance(keys.get("function"), ast.Dict):
                    inner = {k.value: v for k, v in zip(keys["function"].keys, keys["function"].values) if isinstance(k, ast.Constant)}
                    if "name" in inner:
                        name = _eval_str(inner["name"], consts, {})
                        if name:
                            found.append((str(path.relative_to(ROOT)), name))
    return found


def model_tool_senders() -> set[str]:
    """Files that pass tools=<something> in a call (to a model request)."""
    files = set()
    for path in py_files():
        text = path.read_text()
        if "tools=" not in text:
            continue
        for node in ast.walk(ast.parse(text)):
            if isinstance(node, ast.Call):
                for kw in node.keywords:
                    if kw.arg == "tools":
                        files.add(str(path.relative_to(ROOT)))
    return files


def markers() -> set[str]:
    found = set()
    for path in py_files():
        text = path.read_text()
        found |= {f"{m}" for m in re.findall(r"<<[A-Z_]+>>", text)}
        if re.search(r"""["']\[TEAM\]["']""", text):
            found.add("[TEAM]")
    return found
