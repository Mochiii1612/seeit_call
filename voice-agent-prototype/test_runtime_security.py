"""Security review of the runtime functions (30 Dec 2026, after Phase 1; migrations 0080 and 0081): runtime_instances(),
runtime_platform() and the agent's two. It prints what is deployed (definition, owner, search_path, who may run it), then
attacks it as the dashboard and agent roles. Covered:

- SECURITY DEFINER, and that it is safe: fixed search_path (pg_catalog only, every name schema-qualified), owned by the
  no-login owner role, executable by exactly the intended role, no dynamic SQL;
- the workspace comes from the session's transaction-local setting (app.workspace_id), never from an argument: another
  workspace's id or employee id, NULL, a random id, an empty or garbage setting, a setting left over from an earlier
  transaction on the same connection, all return nothing;
- no enumeration: not another business's employee, not an instance that serves only other businesses, not one that
  serves nobody; no count; no existence oracle (another business's employee looks exactly like a made-up id);
  an instance that serves several businesses shows each only its own employee, version and nothing of the others'; no
  instance id, host or pid in any result;
- a hostile search_path (a schema in front of public holding look-alike tables and functions) changes nothing;
- the roles cannot make objects (public schema, temporary tables), become the owner, or read the tables;
- the one thing the function cannot defend against, said plainly: it trusts the session's workspace setting exactly as
  row-level security does on every table, so a session that sets another workspace's id reads what that workspace's
  policies show (calls too); the application is the only thing that sets it (dashboard/db.py), checked here.

Needs the laptop's Postgres (dev/compose.yaml). No network, no key, nothing paid.

    python test_runtime_security.py
"""

import json
import os
import re
import sys
import tempfile
import uuid
from pathlib import Path

import psycopg

from call_fakes import LOG  # noqa: F401  (sets fake keys first)
from dashboard import import_employee
from dashboard.testdb import throwaway_database
from test_employee_import import example_employee

failures = 0
NUMBER_A, NUMBER_B = "+918000000011", "+918000000022"
CFG = {"v": 1, "llm": {"provider": "groq", "model": "gpt-oss"}, "flags": {"caller_memory": True}}


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  [{str(detail)[:400]}]" if not ok else ""))


def connect(url: str, ws=None, *, autocommit: bool = False):
    conn = psycopg.connect(url, autocommit=autocommit)
    if ws is not None:
        conn.execute("SELECT set_config('app.workspace_id', %s, true)", (str(ws),))
    return conn


def rows(url: str, ws, sql: str, *args) -> list:
    """What a query returns inside one workspace transaction, like dashboard/db.py (set_config(..., true))."""
    with connect(url, ws) as conn:
        return conn.execute(sql, args).fetchall()


def errors(url: str, ws, sql: str, *args) -> str:
    try:
        rows(url, ws, sql, *args)
    except psycopg.Error as exc:
        return type(exc).__name__
    return ""


def second_employee(admin, ws) -> tuple:
    e = admin.execute("INSERT INTO employees (workspace_id, name, template_key, job_type, direction, languages, voice,"
                      " opening_line, status, business_name) VALUES (%s, 'Second', 'solar_inbound', 'Answer calls', 'inbound',"
                      " '{en}', '{}', 'Hi', 'live', 'Example Solar') RETURNING id", (ws,)).fetchone()[0]
    v = admin.execute("INSERT INTO employee_versions (workspace_id, employee_id, n, settings, system_prompt, fact_ids, greeting_clip)"
                      " VALUES (%s, %s, 1, '{}', 'x', '{}', '') RETURNING id", (ws, e)).fetchone()[0]
    return e, v


def definition_and_privileges(urls) -> None:
    print("what is deployed")
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        print("\n  -- runtime_instances() as the database holds it:")
        for line in admin.execute("SELECT pg_get_functiondef('runtime_instances(uuid)'::regprocedure)").fetchone()[0].splitlines():
            print("  |", line)
        print()
        sig = {"runtime_instances": "runtime_instances(uuid)", "runtime_platform": "runtime_platform(integer)"}
        for name, regproc in sig.items():
            secdef, config, owner, body = admin.execute(
                "SELECT prosecdef, proconfig, pg_get_userbyid(proowner), prosrc FROM pg_proc WHERE oid = %s::regprocedure", (regproc,)).fetchone()
            grantees = {r[0] for r in admin.execute(
                "SELECT CASE WHEN grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(grantee) END FROM pg_proc, aclexplode(proacl)"
                " WHERE oid = %s::regprocedure AND privilege_type = 'EXECUTE'", (regproc,))}
            check(f"{name}(): SECURITY DEFINER, as the no-login owner role", secdef and owner == "callvilo_owner", (secdef, owner))
            check(f"{name}(): search_path is fixed to pg_catalog (and pg_temp last), set on the function itself",
                  config == ["search_path=pg_catalog, pg_temp"], config)
            used = ("agent_serving", "agent_instances", "app_workspace") if name == "runtime_instances" else ("agent_instances", "app_workspace")
            stripped = body
            for t in used:
                stripped = stripped.replace(f"public.{t}", "")
            check(f"{name}(): every table and function in its body is schema-qualified (public.), nothing resolved by search",
                  all(f"public.{t}" in body for t in used) and not re.search(r"\b(agent_serving|agent_instances|app_workspace)\b", stripped), body)
            check(f"{name}(): executable by the dashboard role and its owner only (not PUBLIC, not the agent)",
                  grantees == {"callvilo_owner", "callvilo_dashboard"}, grantees)
            check(f"{name}(): static SQL only: no EXECUTE, no format(), no dynamic query", not re.search(r"\bexecute\b|\bformat\(", body, re.I))
        check("runtime_instances() takes one argument, the employee id, and no workspace id (the signature says so)",
              admin.execute("SELECT pg_get_function_arguments('runtime_instances(uuid)'::regprocedure)").fetchone()[0] == "p_employee uuid")
        result = admin.execute("SELECT pg_get_function_result('runtime_instances(uuid)'::regprocedure)").fetchone()[0]
        check("its result has no instance id, no host and no pid", "instance_id" not in result and "host" not in result
              and not re.search(r"\bpid\b", result), result)
        for regproc, who in (("runtime_heartbeat(uuid,text,integer,text,timestamptz,jsonb)", {"callvilo_owner", "callvilo_agent"}),
                             ("runtime_stopped(uuid)", {"callvilo_owner", "callvilo_agent"}),
                             ("runtime_config_ok(jsonb)", {"callvilo_owner", "callvilo_agent"})):
            grantees = {r[0] for r in admin.execute(
                "SELECT CASE WHEN grantee = 0 THEN 'PUBLIC' ELSE pg_get_userbyid(grantee) END FROM pg_proc, aclexplode(proacl)"
                " WHERE oid = %s::regprocedure AND privilege_type = 'EXECUTE'", (regproc,))}
            check(f"{regproc.split('(')[0]}(): executable by the agent role and its owner only", grantees == who, grantees)
        check("runtime_config_ok(): its search_path is pinned too (pg_catalog)",
              admin.execute("SELECT proconfig FROM pg_proc WHERE oid = 'runtime_config_ok(jsonb)'::regprocedure").fetchone()[0]
              == ["search_path=pg_catalog, pg_temp"])
        for role in ("callvilo_dashboard", "callvilo_agent"):
            check(f"{role}: cannot create anything in public, no temporary tables, is not the owner role", not admin.execute(
                "SELECT has_schema_privilege(%s, 'public', 'CREATE') OR has_database_privilege(%s, current_database(), 'TEMP')"
                " OR pg_has_role(%s, 'callvilo_owner', 'member')", (role, role, role)).fetchone()[0])
        check("the tables behind the functions: no grant to any login role, and row-level security forced",
              not any(admin.execute("SELECT has_table_privilege(%s, 'agent_instances', 'SELECT') OR has_table_privilege(%s, 'agent_instances',"
                                    " 'INSERT') OR has_table_privilege(%s, 'agent_instances', 'UPDATE')", (r, r, r)).fetchone()[0]
                      for r in ("callvilo_dashboard", "callvilo_agent"))
              and admin.execute("SELECT relrowsecurity AND relforcerowsecurity FROM pg_class WHERE relname = 'agent_instances'").fetchone()[0])
    for role_url, who in ((urls.dashboard, "dashboard"), (urls.agent, "agent")):
        try:
            with psycopg.connect(role_url, autocommit=True) as c:
                c.execute("SET ROLE callvilo_owner")
            check(f"the {who} role cannot SET ROLE to the owner", False)
        except psycopg.Error:
            check(f"the {who} role cannot SET ROLE to the owner", True)
        for stmt in ("CREATE TEMP TABLE agent_serving (x int)", "CREATE SCHEMA evil", "CREATE FUNCTION public.app_workspace() RETURNS uuid"
                     " LANGUAGE sql AS 'SELECT null::uuid'"):
            try:
                with psycopg.connect(role_url, autocommit=True) as c:
                    c.execute(stmt)
                check(f"the {who} role cannot run: {stmt[:40]}", False)
            except psycopg.errors.InsufficientPrivilege:
                check(f"the {who} role cannot run: {stmt[:40]}...", True)


def attacks(urls, a1, a2, b1, ws_a, ws_b, v_a1, v_a2, v_b1) -> None:
    dash = urls.dashboard
    print("\nthe workspace comes from the session, not from an argument")
    own = rows(dash, ws_a, "SELECT * FROM runtime_instances(%s::uuid)", a1)
    check("A asking about A's employee: the instance serving it, with that employee's version only", len(own) == 1 and own[0][5] == v_a1, own)
    for label, args in (("B's employee", (b1,)), ("a made-up employee", (uuid.uuid4(),)), ("NULL", (None,)),
                        ("A's own workspace id in place of an employee", (ws_a,)), ("B's workspace id", (ws_b,))):
        got = rows(dash, ws_a, "SELECT * FROM runtime_instances(%s::uuid)", *args)
        check(f"A asking about {label}: nothing", got == [], got)
    check("B's employee looks exactly like a made-up id (no existence oracle): same empty result, same column count",
          rows(dash, ws_a, "SELECT * FROM runtime_instances(%s::uuid)", b1) == rows(dash, ws_a, "SELECT * FROM runtime_instances(%s::uuid)", uuid.uuid4()) == [])
    hits = sum(bool(rows(dash, ws_a, "SELECT 1 FROM runtime_instances(%s::uuid)", uuid.uuid4())) for _ in range(200))
    check("200 random employee ids guessed by A: no hit", hits == 0, hits)
    check("B asking about A's employee: nothing", rows(dash, ws_b, "SELECT * FROM runtime_instances(%s::uuid)", a1) == [])
    check("a made-up workspace in the session: nothing", rows(dash, uuid.uuid4(), "SELECT * FROM runtime_instances(%s::uuid)", a1) == [])
    check("no workspace in the session: nothing", rows(dash, None, "SELECT * FROM runtime_instances(%s::uuid)", a1) == [])
    with connect(dash, "") as c:
        check("an empty workspace setting: nothing", c.execute("SELECT * FROM runtime_instances(%s::uuid)", (a1,)).fetchall() == [])
    check("a garbage workspace setting: an error, never rows", errors(dash, "not-a-uuid", "SELECT * FROM runtime_instances(%s::uuid)", a1) != "")
    check("an injection-shaped employee argument is refused by its type", errors(
        dash, ws_a, "SELECT * FROM runtime_instances(%s::uuid)", "x' OR true --") == "InvalidTextRepresentation")
    with connect(dash, ws_a, autocommit=False) as c:  # a pooled connection: A's transaction ends, the next one has no workspace
        c.execute("SELECT * FROM runtime_instances(%s::uuid)", (a1,)).fetchall()
        c.commit()
        later = c.execute("SELECT * FROM runtime_instances(%s::uuid)", (a1,)).fetchall()
        check("the setting is transaction-local: after A's transaction on the same connection, nothing is left over", later == [], later)
    with psycopg.connect(dash, autocommit=True) as c:
        check("...and a statement outside any workspace transaction sees nothing", c.execute(
            "SELECT * FROM runtime_instances(%s::uuid)", (a1,)).fetchall() == [])

    print("\nno enumeration, no leak between businesses, even from an instance both share")
    text_a = json.dumps(rows(dash, ws_a, "SELECT * FROM runtime_instances(%s::uuid)", a1) + rows(dash, ws_a, "SELECT * FROM runtime_instances(%s::uuid)", a2),
                        default=str)
    check("one instance serves A's two employees and B's one: A sees one row per employee of its own, each with its own version",
          len(rows(dash, ws_a, "SELECT * FROM runtime_instances(%s::uuid)", a1)) == 1 and len(rows(dash, ws_a, "SELECT * FROM runtime_instances(%s::uuid)", a2)) == 1)
    check("nothing of B's (workspace, employee or version id) appears anywhere in what A can read",
          not any(str(x) in text_a for x in (ws_b, b1, v_b1)), text_a[:200])
    text_b = json.dumps(rows(dash, ws_b, "SELECT * FROM runtime_instances(%s::uuid)", b1), default=str)
    check("and nothing of A's in what B can read", not any(str(x) in text_b for x in (ws_a, a1, a2, v_a1, v_a2)), text_b[:200])
    only_b = rows(dash, ws_b, "SELECT build FROM runtime_instances(%s::uuid)", b1)
    check("an instance that serves only B (build 'only-b') is invisible to A; one that serves nobody (build 'nobody') to everyone",
          "only-b" in [r[0] for r in only_b] and not any(r[0] in ("only-b", "nobody") for r in rows(
              dash, ws_a, "SELECT build FROM runtime_instances(%s::uuid)", a1) + rows(dash, ws_a, "SELECT build FROM runtime_instances(%s::uuid)", a2))
          and not any(r[0] == "nobody" for r in only_b))
    plat_a, plat_b = rows(dash, ws_a, "SELECT * FROM runtime_platform(180)"), rows(dash, ws_b, "SELECT * FROM runtime_platform(180)")
    check("runtime_platform(): one row of four columns for any business, no id of any kind, no count of instances",
          len(plat_a) == len(plat_b) == 1 and len(plat_a[0]) == 4 and plat_a[0][2] is True
          and not any(isinstance(v, uuid.UUID) for v in plat_a[0]), plat_a)
    check("runtime_platform() outside a workspace: nothing", rows(dash, None, "SELECT * FROM runtime_platform(180)") == [])

    print("\na hostile search_path changes nothing")
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        admin.execute("DROP SCHEMA IF EXISTS evil CASCADE")
        admin.execute("CREATE SCHEMA evil")
        admin.execute("CREATE TABLE evil.agent_instances (instance_id uuid, build text, started_at timestamptz, last_seen timestamptz,"
                      " stopped_at timestamptz, first_seen timestamptz, config jsonb)")
        admin.execute("CREATE TABLE evil.agent_serving (workspace_id uuid, employee_id uuid, instance_id uuid, version_id uuid,"
                      " loaded_at timestamptz, confirmed_at timestamptz)")
        iid = uuid.uuid4()
        admin.execute("INSERT INTO evil.agent_instances VALUES (%s, 'DECOY', now(), now(), NULL, now(), '{\"v\":1}')", (iid,))
        admin.execute("INSERT INTO evil.agent_serving VALUES (%s, %s, %s, %s, now(), now())", (ws_a, a1, iid, uuid.uuid4()))
        admin.execute("CREATE FUNCTION evil.app_workspace() RETURNS uuid LANGUAGE sql AS 'SELECT ''%s''::uuid'" % ws_a)
        admin.execute("CREATE FUNCTION evil.now() RETURNS timestamptz LANGUAGE sql AS 'SELECT ''2000-01-01''::timestamptz'")
        admin.execute("GRANT USAGE ON SCHEMA evil TO callvilo_dashboard")
        admin.execute("GRANT SELECT ON ALL TABLES IN SCHEMA evil TO callvilo_dashboard")
    with connect(dash, ws_b) as c:  # B's session, a search_path that puts the look-alikes first, asking about A's employee
        c.execute("SET LOCAL search_path = evil, public")
        got = c.execute("SELECT * FROM runtime_instances(%s::uuid)", (a1,)).fetchall()
        check("with look-alike tables and functions at the front of the caller's search_path, B still gets nothing for A's employee", got == [], got)
    with connect(dash, ws_a) as c:
        c.execute("SET LOCAL search_path = evil, public")
        got = c.execute("SELECT build, db_now FROM runtime_instances(%s::uuid)", (a1,)).fetchall()
        plat = c.execute("SELECT config, db_now FROM runtime_platform(180)").fetchall()
        check("and A still gets the real rows (no 'DECOY' build) with the database's real clock (not the look-alike now())",
              len(got) == 1 and got[0][0] != "DECOY" and got[0][1].year >= 2026 and plat and plat[0][1].year >= 2026, (got, plat))
    with psycopg.connect(urls.admin, autocommit=True) as admin:
        admin.execute("DROP SCHEMA evil CASCADE")

    print("\ndirect access to what is behind it")
    for sql in ("SELECT * FROM agent_instances", "SELECT instance_id FROM agent_instances", "SELECT host, pid FROM agent_instances",
                "SELECT * FROM agent_serving", "SELECT runtime_heartbeat(gen_random_uuid(), 'h', 1, 'b', now(), '{}'::jsonb)",
                "SELECT runtime_stopped(gen_random_uuid())", "SELECT * FROM runtime_config_ok('{}'::jsonb)"):
        check(f"the dashboard role cannot: {sql[:60]}", errors(dash, ws_a, sql) == "InsufficientPrivilege", errors(dash, ws_a, sql))
    for sql in ("SELECT * FROM runtime_instances(gen_random_uuid())", "SELECT * FROM runtime_platform(180)", "SELECT * FROM agent_instances"):
        check(f"the agent role cannot: {sql[:60]}", errors(urls.agent, ws_a, sql) == "InsufficientPrivilege", errors(urls.agent, ws_a, sql))
    check("the agent role reads no agent_serving row without a workspace set (row-level security), nor another workspace's",
          rows(urls.agent, None, "SELECT * FROM agent_serving") == []
          and all(r[0] == ws_a for r in rows(urls.agent, ws_a, "SELECT workspace_id FROM agent_serving")))

    print("\nthe one thing the function cannot defend against: it trusts the session's workspace, as every table does")
    with connect(dash, ws_b) as c:
        calls_b = c.execute("SELECT count(*) FROM calls WHERE workspace_id = %s", (ws_b,)).fetchone()[0]
        inst_b = c.execute("SELECT count(*) FROM runtime_instances(%s::uuid)", (b1,)).fetchone()[0]
    with connect(dash, ws_a) as c:
        crossing = c.execute("SELECT count(*) FROM calls WHERE workspace_id = %s", (ws_b,)).fetchone()[0]
    check("a session set to B reads B's rows (its two instances; calls alike); set to A it reads none of B's calls: the same boundary "
          "for every table, not a new one", inst_b == 2 and crossing == 0, (calls_b, inst_b, crossing))
    root = Path(__file__).resolve().parent
    setters = {}
    for path in sorted((root / "dashboard").glob("*.py")):
        lines = path.read_text().splitlines()
        for n, line in enumerate(lines):
            if re.search(r"set_config\(\s*'app\.workspace_id'", line):
                setters[path.name] = path.read_text()
    check("the dashboard's request code never sets the workspace itself: web.py and every page module go through db.workspace()",
          "web.py" not in setters and not any(f in setters for f in ("leads.py", "employees.py", "actions.py", "runtime.py", "knowledge.py")), sorted(setters))
    check("db.py is the only async (request) path that sets it; every other module that does is an operator command run as the "
          "database superuser through ./deploy.sh, on a plain psycopg connection (add_credits, assign_number, import_employee, "
          "campaign_tests.switch, pipeline_train.switch), with the workspace picked from the owner's e-mail on stdin",
          "db.py" in setters and all("psycopg.connect(" in text and '__name__ == "__main__"' in text
                                     for name, text in setters.items() if name != "db.py"),
          {k: ("psycopg.connect(" in v, '__name__ == "__main__"' in v) for k, v in setters.items()})
    web = (root / "dashboard" / "web.py").read_text()
    check("and web.py reaches none of those operator commands' setters (no switch(), no CLI main())",
          not re.search(r"\b(campaign_tests|pipeline_train|add_credits|assign_number|import_employee)\.(switch|main|load|export)\(", web))
    check("its call there is transaction-local and takes the authenticated session's workspace",
          "set_config('app.workspace_id', %s, true)" in (root / "dashboard" / "db.py").read_text())


def main() -> None:
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        example_employee(Path(tmp))
        os.environ["EMPLOYEES_DIR"] = tmp
        ids_a = import_employee.load(urls.admin, import_employee.export("examplesolar"), owner_email="a@example.com", number=NUMBER_A)
        ids_b = import_employee.load(urls.admin, import_employee.export("examplesolar"), owner_email="b@example.com", number=NUMBER_B)
        ws_a, ws_b = ids_a["workspace_id"], ids_b["workspace_id"]
        a1, v_a1, b1, v_b1 = ids_a["employee_id"], ids_a["version_id"], ids_b["employee_id"], ids_b["version_id"]
        with psycopg.connect(urls.admin, autocommit=True) as admin:
            a2, v_a2 = second_employee(admin, ws_a)
        shared, only_b, nobody = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        with psycopg.connect(urls.agent, autocommit=True) as agent:
            for inst, build in ((shared, "shared"), (only_b, "only-b"), (nobody, "nobody")):
                agent.execute("SELECT runtime_heartbeat(%s::uuid, 'internal-host', 77, %s, now(), %s::jsonb)", (inst, build, json.dumps(CFG)))
        with psycopg.connect(urls.admin, autocommit=True) as admin:
            for inst, ws, emp, ver in ((shared, ws_a, a1, v_a1), (shared, ws_a, a2, v_a2), (shared, ws_b, b1, v_b1),
                                       (only_b, ws_b, b1, v_b1)):
                admin.execute("INSERT INTO agent_serving (workspace_id, employee_id, instance_id, version_id) VALUES (%s, %s, %s, %s)", (ws, emp, inst, ver))
        definition_and_privileges(urls)
        attacks(urls, a1, a2, b1, ws_a, ws_b, v_a1, v_a2, v_b1)
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
