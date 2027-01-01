"""Automation Centre S1 (31 Dec 2026, migrations/0089): the database foundation and nothing else.

Against throwaway databases: the four tables and the added columns; foreign keys, composite workspace isolation, unique and check
constraints; row-level security and every grant (tables and functions, for the dashboard role, the agent role and PUBLIC); the state
changes of an automation and its runs (every valid move, every invalid one, a stale page, a repeated press); participants and their
episodes (a re-enrolment opens a new one and leaves the old one as it was); Stop and Remove (what they cancel and what they leave
alone); Finish (only when nothing is left to do); who may act (owner and manager; not a viewer, a stranger, a session without a
workspace or a user, or another workspace's owner); legacy mode (nothing happens, nothing can switch a workspace over but the
operator, and only with all eight records present); a managed workspace with a record missing (the functions refuse, the health
check says so); the append-only events and what they keep; concurrent presses; the migration against a copy of the database as
0088 left it (nothing existing changed), and its rollback, alone, with data, and in both orders with the dialer-safety and
call-deletion rollbacks.

No network, no API key, nothing dialled or sent. Needs the laptop's Postgres (dev/compose.yaml).

    python test_automation_centre_s1.py
"""

import re
import secrets
import sys
import threading
import time
from contextlib import contextmanager
from pathlib import Path

import psycopg

from dashboard import migrate as migrator
from dashboard.testdb import ROLE_RETRIES, SERVER, SETUP_LOCK, Urls, throwaway_database

ROOT = Path(__file__).resolve().parent
failures = 0
KEYS = ["first_call", "short_callback", "interest_followup", "resume_chase", "batch_reminder", "feedback", "meeting_reminder",
        "agreed_callback"]
CALL_KINDS = tuple(KEYS)


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:700]}" if detail != "" and not ok else ""))


def admin(urls, sql: str, *args):
    url = urls if isinstance(urls, str) else urls.admin
    with psycopg.connect(url, autocommit=True) as conn:
        cur = conn.execute(sql, args)
        return cur.fetchall() if cur.description else []


def act(urls, ws, user, sql: str, *args):
    """One transaction as the dashboard role, in `ws` as `user` (either may be None), committed."""
    with psycopg.connect(urls.dashboard) as conn:
        conn.execute("SELECT set_config('app.workspace_id', %s, true), set_config('app.user_id', %s, true)",
                     (str(ws) if ws else "", str(user) if user else ""))
        cur = conn.execute(sql, args)
        return cur.fetchall() if cur.description else []


def code(step):
    """The SQLSTATE a step raises, or None when it does not."""
    try:
        step()
    except psycopg.Error as exc:
        return exc.sqlstate
    return None


def call(urls, ws, user, name: str, *args):
    marks = ", ".join(["%s"] * len(args))
    rows = act(urls, ws, user, f"SELECT * FROM {name}({marks})", *args)
    return rows[0] if rows else None


class Env:
    """Three workspaces: A and B in managed mode, C in legacy mode, each with its eight automation records."""

    def __init__(self, urls):
        self.urls = urls
        self.n = 0
        self.ws = {}
        self.users = {}
        for label in ("A", "B", "C", "D"):
            self.ws[label] = admin(urls, "INSERT INTO workspaces (name) VALUES (%s) RETURNING id", f"Test {label}")[0][0]
            for key in KEYS:
                admin(urls, "INSERT INTO pipeline_automations (workspace_id, key) VALUES (%s, %s)", self.ws[label], key)
        for label in ("owner_a", "manager_a", "viewer_a", "owner_b", "owner_c", "owner_d", "stranger"):
            self.users[label] = admin(urls, "INSERT INTO users (phone, name) VALUES (%s, %s) RETURNING id",
                                      f"+9198000011{len(self.users):02d}", label.replace("_", " ").title())[0][0]
        for label, ws, role in (("owner_a", "A", "owner"), ("manager_a", "A", "manager"), ("viewer_a", "A", "viewer"),
                                ("owner_b", "B", "owner"), ("owner_c", "C", "owner"), ("owner_d", "D", "owner")):
            admin(urls, "INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, %s)", self.ws[ws], self.users[label], role)
        for label in ("A", "B", "D"):
            admin(urls, "UPDATE workspaces SET automations_on = true WHERE id = %s", self.ws[label])

    def person(self, ws: str, ready: bool = False):
        self.n += 1
        return admin(self.urls, "INSERT INTO pipeline_people (workspace_id, phone, name, source, ready_to_call) VALUES (%s, %s, %s, 'team', %s)"
                                " RETURNING id", self.ws[ws], f"+91970000{self.n:04d}", f"Person {self.n}", ready)[0][0]

    def member(self, ws: str, key: str, person=None, run=None, **cols):
        """A participant of the automation's live run (made by hand, as the owner would)."""
        person = person or self.person(ws)
        run = run or admin(self.urls, "SELECT run_id FROM pipeline_automations WHERE workspace_id = %s AND key = %s", self.ws[ws], key)[0][0]
        names = ["workspace_id", "run_id", "automation_key", "person_id", "enrolled_how"] + list(cols)
        vals = [self.ws[ws], run, key, person, "rule"] + list(cols.values())
        return admin(self.urls, f"INSERT INTO pipeline_automation_members ({', '.join(names)}) VALUES ({', '.join(['%s'] * len(vals))})"
                                " RETURNING id", *vals)[0][0], person

    def task(self, ws: str, person, kind: str, member=None, status: str = "open", owner: str = "ai"):
        return admin(self.urls, "INSERT INTO pipeline_tasks (workspace_id, person_id, kind, title, owner, member_id, status)"
                                " VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id", self.ws[ws], person, kind, kind, owner, member, status)[0][0]

    def queued(self, ws: str, task, kind: str, member=None, status: str = "queued"):
        self.n += 1
        closed = "now()" if status not in ("queued", "calling") else "NULL"
        return admin(self.urls, "INSERT INTO outbound_calls (workspace_id, to_number, purpose, pipeline_step, pipeline_task_id, status, due_at,"
                                f" consent_at, closed_at, member_id) VALUES (%s, %s, 'pipeline', %s, %s, %s, now(), now(), {closed}, %s)"
                                " RETURNING id", self.ws[ws], f"+91960000{self.n:04d}", kind, task, status, member)[0][0]

    def start(self, ws: str, key: str, who: str = "owner_a"):
        return call(self.urls, self.ws[ws], self.users[who], "pipeline_automation_start", key)


def as_of(env, ws: str, who: str, name: str, *args):
    return call(env.urls, env.ws[ws], env.users[who], name, *args)


def automation(env, ws: str, key: str):
    return admin(env.urls, "SELECT state, run_id FROM pipeline_automations WHERE workspace_id = %s AND key = %s", env.ws[ws], key)[0]


def events(env, ws: str, key: str | None = None, kind: str | None = None) -> int:
    return admin(env.urls, "SELECT count(*) FROM pipeline_automation_events WHERE workspace_id = %s AND (%s::text IS NULL OR automation_key = %s)"
                           " AND (%s::text IS NULL OR kind = %s)", env.ws[ws], key, key, kind, kind)[0][0]


# ------------------------------------------------------------------ a copy of the database as 0088 left it, and snapshots


@contextmanager
def database_through_0088():
    """The database as 0088 left it (the admin URL)."""
    with database_through("0089") as urls:
        yield urls.admin


@contextmanager
def database_through(stop_before: str):
    """A throwaway database with the migrations applied up to, not including, the one whose number starts `stop_before` (S1 judges
    itself against the database as 0089 left it, so later stages' migrations never change what S1's tests prove)."""
    name = f"callvilo_test_{secrets.token_hex(4)}"
    with psycopg.connect(f"{SERVER}/postgres", autocommit=True) as adm:
        adm.execute("SELECT pg_advisory_lock(%s)", (SETUP_LOCK,))
        try:
            adm.execute(f'CREATE DATABASE "{name}"')
            with psycopg.connect(f"{SERVER}/{name}", autocommit=True) as conn:
                for attempt in range(ROLE_RETRIES):
                    try:
                        conn.execute((ROOT / "deploy" / "db_roles.sql").read_text(encoding="utf-8"))
                        break
                    except (psycopg.errors.InternalError_, psycopg.errors.DuplicateObject, psycopg.errors.UniqueViolation) as exc:
                        if attempt == ROLE_RETRIES - 1 or not ("concurrently" in str(exc) or "already exists" in str(exc)):
                            raise
                        time.sleep(0.1)
        finally:
            adm.execute("SELECT pg_advisory_unlock(%s)", (SETUP_LOCK,))
    try:
        with psycopg.connect(f"{SERVER}/{name}", autocommit=True) as conn:
            conn.execute("SET ROLE callvilo_owner")
            conn.execute("CREATE TABLE schema_migrations (name text PRIMARY KEY, sha256 text NOT NULL, applied_at timestamptz NOT NULL DEFAULT now())")
            for path in migrator.files():
                if path.name >= stop_before:
                    break
                with conn.transaction():
                    conn.execute(path.read_text(encoding="utf-8"))
                    conn.execute("INSERT INTO schema_migrations (name, sha256) VALUES (%s, %s)", (path.name, migrator.checksum(path)))
        base = SERVER.split("://", 1)[1].split("@", 1)[-1]
        yield Urls(admin=f"{SERVER}/{name}", dashboard=f"postgresql://callvilo_dashboard@{base}/{name}",
                   agent=f"postgresql://callvilo_agent@{base}/{name}", name=name)
    finally:
        with psycopg.connect(f"{SERVER}/postgres", autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


SNAPSHOT = {
    "functions": "SELECT p.proname || '(' || pg_get_function_identity_arguments(p.oid) || ')', md5(pg_get_functiondef(p.oid)) FROM pg_proc p"
                 " WHERE p.pronamespace = 'public'::regnamespace AND p.prokind = 'f'",
    "columns": "SELECT table_name || '.' || column_name, data_type || '/' || is_nullable || '/' || coalesce(column_default, '') FROM information_schema.columns"
               " WHERE table_schema = 'public'",
    "constraints": "SELECT conrelid::regclass::text || '.' || conname, pg_get_constraintdef(oid) FROM pg_constraint WHERE connamespace = 'public'::regnamespace",
    "indexes": "SELECT tablename || '.' || indexname, indexdef FROM pg_indexes WHERE schemaname = 'public'",
    "triggers": "SELECT tgrelid::regclass::text || '.' || tgname, pg_get_triggerdef(oid) FROM pg_trigger WHERE NOT tgisinternal",
    "policies": "SELECT tablename || '.' || policyname, cmd || '/' || roles::text || '/' || coalesce(qual, '') || '/' || coalesce(with_check, '') FROM pg_policies"
                " WHERE schemaname = 'public'",
    "grants": "SELECT table_name || '.' || grantee || '.' || privilege_type, '' FROM information_schema.role_table_grants WHERE table_schema = 'public'"
              " AND grantee IN ('callvilo_dashboard', 'callvilo_agent', 'PUBLIC')",
    "tables": "SELECT relname, relrowsecurity::text || relforcerowsecurity::text FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r'",
}


def snapshot(url: str) -> dict:
    return {k: dict(admin(url, q)) for k, q in SNAPSHOT.items()}


def extra_of(after: dict, before: dict) -> dict:
    """What `after` has that `before` lacks or has differently (by section); empty when nothing was added or changed."""
    return {k: sorted(n for n, v in after[k].items() if before[k].get(n) != v) for k in before if any(before[k].get(n) != v for n, v in after[k].items())}


def lost_of(after: dict, before: dict) -> dict:
    return {k: sorted(n for n in before[k] if n not in after[k]) for k in before if any(n not in after[k] for n in before[k])}


# ------------------------------------------------------------------ the tests


def structure(env) -> None:
    print("\nthe tables and the added columns")
    urls = env.urls

    def cols(table):
        return {r[0]: (r[1], r[2]) for r in admin(urls, "SELECT column_name, data_type, is_nullable FROM information_schema.columns"
                                                      " WHERE table_schema = 'public' AND table_name = %s", table)}

    want = {
        "pipeline_automations": {"workspace_id", "key", "state", "run_id", "display_name", "description", "created_at", "updated_at", "updated_by"},
        "pipeline_automation_runs": {"id", "workspace_id", "automation_key", "run_no", "state", "started_at", "started_by", "started_by_name",
                                     "started_how", "paused_at", "ended_at", "ended_by", "ended_by_name", "end_reason", "is_legacy"},
        "pipeline_automation_members": {"id", "workspace_id", "run_id", "automation_key", "person_id", "episode", "reopened_from", "status", "purpose",
                                        "enrolled_at", "enrolled_how", "first_task_id", "completed_at", "completed_how", "evidence_kind",
                                        "evidence_ref", "verified_at", "verified_by", "verified_by_name", "verify_note", "removed_at", "removed_by",
                                        "removed_by_name", "removed_reason", "stopped_at", "created_at", "updated_at"},
        "pipeline_automation_events": {"id", "workspace_id", "automation_key", "run_id", "member_id", "person_id", "kind", "from_state", "to_state",
                                       "count", "outbound_id", "task_id", "actor_user_id", "actor_name", "note", "at"},
    }
    for table, names in want.items():
        got = cols(table)
        check(f"{table} has exactly the specified columns", set(got) == names, (set(got) ^ names))
    nullable = {t: {c for c, (_, n) in cols(t).items() if n == "YES"} for t in want}
    check("pipeline_automations: only run_id and updated_by may be empty", nullable["pipeline_automations"] == {"run_id", "updated_by"}, nullable["pipeline_automations"])
    check("a participant's workspace_id, run_id, automation_key, person_id and status are never empty",
          not ({"workspace_id", "run_id", "automation_key", "person_id", "status", "episode", "purpose"} & nullable["pipeline_automation_members"]))
    check("the added columns exist and are empty-able uuids",
          all(cols(t).get("member_id") == ("uuid", "YES") for t in ("pipeline_tasks", "outbound_calls", "pipeline_call_outcomes"))
          and cols("pipeline_runs").get("automation_run_id") == ("uuid", "YES"))
    check("workspaces.automations_on is a boolean, not empty, and OFF by default",
          cols("workspaces").get("automations_on") == ("boolean", "NO")
          and admin(urls, "SELECT column_default FROM information_schema.columns WHERE table_name = 'workspaces' AND column_name = 'automations_on'")[0][0] == "false")
    check("workspaces made before the migration, and a new one, are in legacy mode", admin(urls, "SELECT count(*) FROM workspaces WHERE automations_on")[0][0] == 3
          and admin(urls, "INSERT INTO workspaces (name) VALUES ('fresh') RETURNING automations_on")[0][0] is False)
    check("each of the four workspaces has exactly the eight automation records, all stopped with no run",
          admin(urls, "SELECT count(*), count(DISTINCT workspace_id), count(*) FILTER (WHERE state = 'stopped' AND run_id IS NULL) FROM pipeline_automations"
                      " WHERE workspace_id = ANY(%s)", list(env.ws.values())) == [(32, 4, 32)])


def security(env) -> None:
    print("\nrow-level security, grants and function privileges")
    urls = env.urls
    tables = ["pipeline_automations", "pipeline_automation_runs", "pipeline_automation_members", "pipeline_automation_events"]
    for t in tables:
        flags = admin(urls, "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = %s", t)[0]
        check(f"{t}: row-level security enabled and FORCED", flags == (True, True), flags)
        pol = admin(urls, "SELECT policyname, cmd, roles::text FROM pg_policies WHERE tablename = %s ORDER BY policyname", t)
        check(f"{t}: one SELECT policy for the dashboard, one for the owner role", [p[0] for p in pol] == ["owner_reads", "workspace_isolation"]
              and [p[1] for p in pol] == ["ALL", "SELECT"], pol)
        privs = {p: admin(urls, "SELECT has_table_privilege('callvilo_dashboard', %s, %s)", t, p)[0][0]
                 for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")}
        check(f"{t}: the dashboard role may SELECT and do nothing else", [k for k, v in privs.items() if v] == ["SELECT"], privs)
        agent = [p for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE")
                 if admin(urls, "SELECT has_table_privilege('callvilo_agent', %s, %s)", t, p)[0][0]]
        check(f"{t}: the agent role has no right at all", not agent, agent)
        pub = admin(urls, "SELECT count(*) FROM pg_class c, aclexplode(coalesce(c.relacl, acldefault('r', c.relowner))) a WHERE c.relname = %s AND a.grantee = 0", t)[0][0]
        check(f"{t}: nothing granted to PUBLIC", pub == 0, pub)

    text = (ROOT / "dashboard" / "migrations" / "0089_automation_centre.sql").read_text(encoding="utf-8")
    names = re.findall(r"^CREATE FUNCTION (\w+)\(", text, re.M)
    check("the migration creates 24 functions", len(names) == 24, len(names))
    dashboard_may = {"pipeline_automation_start", "pipeline_automation_start_again", "pipeline_automation_pause", "pipeline_automation_resume",
                     "pipeline_automation_stop", "pipeline_automation_finish", "pipeline_automation_rename", "pipeline_member_remove",
                     "pipeline_member_reenrol", "pipeline_member_verify", "pipeline_member_complete", "pipeline_automation_blockers",
                     "pipeline_automations_health"}
    invoker = {"pipeline_automation_events_frozen", "pipeline_automation_events_no_truncate", "pipeline_automation_keys"}
    rows = admin(urls, "SELECT p.proname, p.prosecdef, p.proconfig::text, has_function_privilege('callvilo_dashboard', p.oid, 'EXECUTE'),"
                       " has_function_privilege('callvilo_agent', p.oid, 'EXECUTE'),"
                       " (SELECT count(*) FROM aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a WHERE a.grantee = 0)"
                       " FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace AND p.proname = ANY(%s)", names)
    check("every one of them exists once", sorted(r[0] for r in rows) == sorted(names), len(rows))
    check("every one has a pinned search_path (pg_catalog, pg_temp)", all("search_path=pg_catalog, pg_temp" in r[2] for r in rows),
          [r[0] for r in rows if "search_path=pg_catalog, pg_temp" not in r[2]])
    check("every one but the two plain helpers is SECURITY DEFINER", {r[0] for r in rows if not r[1]} == invoker, {r[0] for r in rows if not r[1]})
    check("none is executable by PUBLIC", all(r[5] == 0 for r in rows), [r[0] for r in rows if r[5]])
    check("none is executable by the agent role", not any(r[4] for r in rows), [r[0] for r in rows if r[4]])
    check("the dashboard role may run exactly the 11 actor functions and the 2 reads", {r[0] for r in rows if r[3]} == dashboard_may,
          {r[0] for r in rows if r[3]} ^ dashboard_may)
    check("the trigger functions are not executable by the dashboard role",
          not any(admin(urls, "SELECT has_function_privilege('callvilo_dashboard', %s::regprocedure, 'EXECUTE')", f"{f}()")[0][0]
                  for f in ("workspaces_guard_automations", "pipeline_automation_events_frozen", "pipeline_automation_events_no_delete",
                            "pipeline_automation_events_no_truncate")))

    ws_a = env.ws["A"]
    check("a session in workspace A sees A's automations and runs only", act(urls, ws_a, env.users["viewer_a"],
          "SELECT count(*), count(DISTINCT workspace_id) FROM pipeline_automations") == [(8, 1)])
    check("a session with no workspace sees nothing", act(urls, None, env.users["viewer_a"], "SELECT count(*) FROM pipeline_automations") == [(0,)])
    check("a session of workspace B sees none of A's", act(urls, env.ws["B"], env.users["owner_b"],
          "SELECT count(*) FROM pipeline_automations WHERE workspace_id = %s", ws_a) == [(0,)])
    for t in tables:
        values = {"pipeline_automations": "(workspace_id, key) VALUES (%s, 'feedback')",
                  "pipeline_automation_runs": "(workspace_id, automation_key, run_no) VALUES (%s, 'feedback', 1)",
                  "pipeline_automation_members": "(workspace_id, run_id, automation_key, person_id, enrolled_how) VALUES (%s, gen_random_uuid(), 'feedback', gen_random_uuid(), 'rule')",
                  "pipeline_automation_events": "(workspace_id, automation_key, kind, actor_name) VALUES (%s, 'feedback', 'settings_changed', 'x')"}[t]
        check(f"{t}: the dashboard role cannot INSERT (even in its own workspace, as an owner)",
              code(lambda: act(urls, ws_a, env.users["owner_a"], f"INSERT INTO {t} {values}", ws_a)) == "42501")
        check(f"{t}: the dashboard role cannot UPDATE", code(lambda: act(urls, ws_a, env.users["owner_a"], f"UPDATE {t} SET workspace_id = workspace_id")) == "42501")
        check(f"{t}: the dashboard role cannot DELETE", code(lambda: act(urls, ws_a, env.users["owner_a"], f"DELETE FROM {t}")) == "42501")
        check(f"{t}: the agent role cannot even read", code(lambda: admin(urls.agent, f"SELECT 1 FROM {t}")) == "42501")


def integrity(env) -> None:
    print("\nforeign keys, composite workspace isolation, unique and check constraints")
    urls = env.urls
    a, b = env.ws["A"], env.ws["B"]
    env.start("A", "first_call")
    call(urls, b, env.users["owner_b"], "pipeline_automation_start", "first_call")
    run_a = automation(env, "A", "first_call")[1]
    run_b = automation(env, "B", "first_call")[1]
    check("each workspace's first call has its own live run", run_a != run_b and run_a is not None and run_b is not None)
    person_a, person_b = env.person("A"), env.person("B")
    mem_a, _ = env.member("A", "first_call", person_a)
    mem_b, _ = env.member("B", "first_call", person_b)

    def refused(sql, *args, want="23503"):
        return code(lambda: admin(urls, sql, *args)) == want

    check("a participant cannot be made in B on a run of A (composite key)",
          refused("INSERT INTO pipeline_automation_members (workspace_id, run_id, automation_key, person_id, enrolled_how) VALUES (%s, %s, 'first_call', %s, 'rule')", b, run_a, person_b))
    check("a participant cannot be made for a person of another workspace",
          refused("INSERT INTO pipeline_automation_members (workspace_id, run_id, automation_key, person_id, enrolled_how) VALUES (%s, %s, 'first_call', %s, 'rule')", a, run_a, person_b))
    check("a participant's automation key must be its run's key",
          refused("INSERT INTO pipeline_automation_members (workspace_id, run_id, automation_key, person_id, enrolled_how) VALUES (%s, %s, 'feedback', %s, 'rule')", a, run_a, env.person("A")))
    check("a run cannot name another workspace's automation or a record that does not exist",
          refused("INSERT INTO pipeline_automation_runs (workspace_id, automation_key, run_no) VALUES (%s, 'first_call', 9)", uuid_zero())
          and refused("INSERT INTO pipeline_automation_runs (workspace_id, automation_key, run_no, state, ended_at, end_reason) VALUES (%s, 'first_call', 9, 'stopped', now(), 'stopped_by_team')", uuid_zero()))
    check("a to-do in B cannot be tied to a participant of A",
          refused("INSERT INTO pipeline_tasks (workspace_id, person_id, kind, title, owner, member_id) VALUES (%s, %s, 'first_call', 't', 'ai', %s)", b, env.person("B"), mem_a))
    check("a queued call in B cannot be tied to a participant of A",
          refused("INSERT INTO outbound_calls (workspace_id, to_number, purpose, pipeline_step, due_at, consent_at, member_id)"
                  " VALUES (%s, '+919600009999', 'pipeline', 'first_call', now(), now(), %s)", b, mem_a))
    check("a call outcome in B cannot be tied to a participant of A",
          refused("INSERT INTO pipeline_call_outcomes (workspace_id, person_id, direction, status, outcome, auto_outcome, member_id)"
                  " VALUES (%s, %s, 'outbound', 'no_answer', 'no_answer', 'no_answer', %s)", b, person_b, mem_a))
    check("a Live calling run in B cannot name A's umbrella run",
          refused("INSERT INTO pipeline_runs (workspace_id, sheet, people, automation_run_id) VALUES (%s, 'students', 1, %s)", b, run_a))
    check("an event in B cannot name A's run or A's participant",
          refused("INSERT INTO pipeline_automation_events (workspace_id, automation_key, run_id, kind, actor_name) VALUES (%s, 'first_call', %s, 'settings_changed', 'x')", b, run_a)
          and refused("INSERT INTO pipeline_automation_events (workspace_id, automation_key, member_id, kind, actor_name) VALUES (%s, 'first_call', %s, 'settings_changed', 'x')", b, mem_a))
    check("an automation cannot point at another automation's run (checked at commit)",
          refused("UPDATE pipeline_automations SET state = 'running', run_id = %s WHERE workspace_id = %s AND key = 'feedback'", run_a, a))
    check("an automation cannot point at another workspace's run",
          refused("UPDATE pipeline_automations SET state = 'running', run_id = %s WHERE workspace_id = %s AND key = 'first_call'", run_a, b))
    ok_task = admin(urls, "INSERT INTO pipeline_tasks (workspace_id, person_id, kind, title, owner, member_id) VALUES (%s, %s, 'first_call', 't', 'ai', %s) RETURNING id", a, env.person("A"), mem_a)
    ok_out = env.queued("A", ok_task[0][0], "first_call", mem_a)
    ok_outcome = admin(urls, "INSERT INTO pipeline_call_outcomes (workspace_id, person_id, direction, status, outcome, auto_outcome, member_id) VALUES (%s, %s, 'outbound', 'no_answer', 'no_answer', 'no_answer', %s) RETURNING id", a, person_a, mem_a)
    check("the same links inside one workspace are accepted", bool(ok_task and ok_out and ok_outcome))

    print("  (unique constraints)")
    check("a second live run of one automation is refused",
          refused("INSERT INTO pipeline_automation_runs (workspace_id, automation_key, run_no) VALUES (%s, 'first_call', 2)", a, want="23505"))
    check("a repeated run number is refused",
          refused("INSERT INTO pipeline_automation_runs (workspace_id, automation_key, run_no, state, ended_at, end_reason) VALUES (%s, 'first_call', 1, 'stopped', now(), 'stopped_by_team')", a, want="23505"))
    check("the same person cannot be active twice in one run",
          refused("INSERT INTO pipeline_automation_members (workspace_id, run_id, automation_key, person_id, enrolled_how) VALUES (%s, %s, 'first_call', %s, 'rule')", a, run_a, person_a, want="23505"))
    check("... not even as a different episode",
          refused("INSERT INTO pipeline_automation_members (workspace_id, run_id, automation_key, person_id, episode, enrolled_how) VALUES (%s, %s, 'first_call', %s, 2, 'reenrol')", a, run_a, person_a, want="23505"))
    check("an episode number is not used twice",
          refused("INSERT INTO pipeline_automation_members (workspace_id, run_id, automation_key, person_id, episode, status, removed_at, enrolled_how)"
                  " VALUES (%s, %s, 'first_call', %s, 1, 'removed', now(), 'rule')", a, run_a, person_a, want="23505"))

    print("  (check constraints)")
    check("an unknown automation key is refused", refused("INSERT INTO pipeline_automations (workspace_id, key) VALUES (%s, 'cold_call')", a, want="23514"))
    check("a live automation with no run is refused", refused("UPDATE pipeline_automations SET state = 'running', run_id = NULL WHERE workspace_id = %s AND key = 'feedback'", a, want="23514"))
    check("a stopped automation that still names a run is refused", refused("UPDATE pipeline_automations SET state = 'stopped' WHERE workspace_id = %s AND key = 'first_call'", a, want="23514"))
    check("a paused run needs its paused time", refused("UPDATE pipeline_automation_runs SET state = 'paused' WHERE id = %s", run_a, want="23514"))
    check("a stopped run needs its end time and reason", refused("UPDATE pipeline_automation_runs SET state = 'stopped' WHERE id = %s", run_a, want="23514"))
    check("a completed participant needs a completion time, a way and a purpose that was achieved",
          refused("UPDATE pipeline_automation_members SET status = 'completed' WHERE id = %s", mem_a, want="23514")
          and refused("UPDATE pipeline_automation_members SET status = 'completed', completed_at = now(), completed_how = 'auto' WHERE id = %s", mem_a, want="23514"))
    check("a removed participant needs its removal time", refused("UPDATE pipeline_automation_members SET status = 'removed' WHERE id = %s", mem_a, want="23514"))
    check("a later episode can only be a re-enrolment", refused(
        "INSERT INTO pipeline_automation_members (workspace_id, run_id, automation_key, person_id, episode, status, removed_at, enrolled_how)"
        " VALUES (%s, %s, 'first_call', %s, 2, 'removed', now(), 'rule')", a, run_a, env.person("A"), want="23514"))
    check("an episode number above 20 is refused", refused(
        "INSERT INTO pipeline_automation_members (workspace_id, run_id, automation_key, person_id, episode, enrolled_how) VALUES (%s, %s, 'first_call', %s, 21, 'reenrol')", a, run_a, env.person("A"), want="23514"))
    for label, note in (("a seven-digit number", "call 9876543 now"), ("an address", "mail me@x"), ("a link", "see https://x.y")):
        check(f"an event's note cannot hold {label}", refused(
            "INSERT INTO pipeline_automation_events (workspace_id, automation_key, kind, actor_name, note) VALUES (%s, 'first_call', 'settings_changed', 'x', %s)", a, note, want="23514"))
    check("an event of an unknown kind is refused", refused(
        "INSERT INTO pipeline_automation_events (workspace_id, automation_key, kind, actor_name) VALUES (%s, 'first_call', 'something_else', 'x')", a, want="23514"))
    check("an event needs someone to name as its actor", refused(
        "INSERT INTO pipeline_automation_events (workspace_id, automation_key, kind, actor_name) VALUES (%s, 'first_call', 'settings_changed', '')", a, want="23514"))


def uuid_new() -> str:
    import uuid
    return str(uuid.uuid4())


def uuid_zero() -> str:
    return "00000000-0000-0000-0000-000000000000"


def transitions(env) -> None:
    print("\nthe automation's states: every valid move, every invalid one")
    urls = env.urls
    a = "A"
    key = "meeting_reminder"
    before = events(env, a, key)
    check("nothing has happened to it yet: stopped, no run", automation(env, a, key) == ("stopped", None))
    r = as_of(env, a, "owner_a", "pipeline_automation_pause", key)
    check("Pause on an automation never started: not_active, nothing changes", r[0] == "not_active" and automation(env, a, key) == ("stopped", None))
    check("Resume: not_active", as_of(env, a, "owner_a", "pipeline_automation_resume", key)[0] == "not_active")
    check("Finish: not_active", as_of(env, a, "owner_a", "pipeline_automation_finish", key)[0] == "not_active")
    check("Stop: already (there is nothing to stop)", as_of(env, a, "owner_a", "pipeline_automation_stop", key)[0] == "already")
    check("none of those wrote an event", events(env, a, key) == before)
    r = as_of(env, a, "owner_a", "pipeline_automation_start", key, "paused")
    check("Start from a page that showed 'paused': state_changed, nothing happens", r[0] == "state_changed" and automation(env, a, key) == ("stopped", None))
    r = as_of(env, a, "owner_a", "pipeline_automation_start", key, "stopped")
    run1 = r[2]
    check("Start: changed, a first run, the automation running and pointing at it", r[0] == "changed" and r[1] == "running" and automation(env, a, key) == ("running", run1), r)
    run_row = admin(urls, "SELECT run_no, state, started_by_name, started_how, is_legacy, paused_at, ended_at FROM pipeline_automation_runs WHERE id = %s", run1)[0]
    check("  the run is number 1, running, by name, by the team, not a legacy run", run_row == (1, "running", "Owner A", "team", False, None, None), run_row)
    check("Start again while it runs: already, no second run", as_of(env, a, "owner_a", "pipeline_automation_start", key)[0] == "already"
          and admin(urls, "SELECT count(*) FROM pipeline_automation_runs WHERE workspace_id = %s AND automation_key = %s", env.ws[a], key)[0][0] == 1)
    check("Resume while running: already", as_of(env, a, "owner_a", "pipeline_automation_resume", key)[0] == "already")
    check("Start again (confirm) while running: already", as_of(env, a, "owner_a", "pipeline_automation_start_again", key, True)[0] == "already")
    r = as_of(env, a, "owner_a", "pipeline_automation_pause", key, "paused")
    check("Pause from a page that showed 'paused': state_changed", r[0] == "state_changed" and automation(env, a, key)[0] == "running")
    r = as_of(env, a, "manager_a", "pipeline_automation_pause", key, "running")
    check("a manager may Pause: changed, paused, the run paused with its time", r[0] == "changed" and automation(env, a, key)[0] == "paused"
          and admin(urls, "SELECT state, paused_at IS NOT NULL FROM pipeline_automation_runs WHERE id = %s", run1) == [("paused", True)], r)
    check("Pause again: already", as_of(env, a, "owner_a", "pipeline_automation_pause", key)[0] == "already")
    check("Start while paused: already", as_of(env, a, "owner_a", "pipeline_automation_start", key)[0] == "already")
    r = as_of(env, a, "owner_a", "pipeline_automation_resume", key, "paused")
    check("Resume: changed, running, the pause time cleared", r[0] == "changed" and admin(urls, "SELECT state, paused_at FROM pipeline_automation_runs WHERE id = %s", run1) == [("running", None)])
    as_of(env, a, "owner_a", "pipeline_automation_pause", key)
    r = as_of(env, a, "owner_a", "pipeline_automation_stop", key, "paused")
    check("Stop a paused automation: changed; the run is stopped with who and why; the automation names no run",
          r[0] == "changed" and automation(env, a, key) == ("stopped", None)
          and admin(urls, "SELECT state, ended_by_name, end_reason, paused_at, ended_at IS NOT NULL FROM pipeline_automation_runs WHERE id = %s", run1)
          == [("stopped", "Owner A", "stopped_by_team", None, True)], r)
    check("Stop again: already, nothing done a second time", as_of(env, a, "owner_a", "pipeline_automation_stop", key)[0] == "already"
          and events(env, a, key, "automation_stopped") == 1)
    check("Pause after Stop: not_active", as_of(env, a, "owner_a", "pipeline_automation_pause", key)[0] == "not_active")
    check("Start after a Stop: use_start_again (a new run needs confirming), nothing created",
          as_of(env, a, "owner_a", "pipeline_automation_start", key)[0] == "use_start_again" and automation(env, a, key) == ("stopped", None))
    check("Start again without confirmation is refused (22023)", code(lambda: as_of(env, a, "owner_a", "pipeline_automation_start_again", key, False)) == "22023")
    r = as_of(env, a, "owner_a", "pipeline_automation_start_again", key, True)
    run2 = r[2]
    check("Start again (confirm): changed, a NEW run, the old one untouched",
          r[0] == "changed" and run2 != run1 and automation(env, a, key) == ("running", run2)
          and admin(urls, "SELECT run_no, state FROM pipeline_automation_runs WHERE id = %s", run1) == [(1, "stopped")]
          and admin(urls, "SELECT run_no, state FROM pipeline_automation_runs WHERE id = %s", run2) == [(2, "running")], r)
    r = as_of(env, a, "owner_a", "pipeline_automation_finish", key)
    check("Finish with nobody in it: changed, the run COMPLETED (not stopped), the automation stopped",
          r[0] == "changed" and automation(env, a, key) == ("stopped", None)
          and admin(urls, "SELECT state, end_reason FROM pipeline_automation_runs WHERE id = %s", run2) == [("completed", "finished_by_team")], r)
    r = as_of(env, a, "owner_a", "pipeline_automation_start_again", key, True)
    check("Start again after a Finish: run 3", r[0] == "changed" and admin(urls, "SELECT run_no FROM pipeline_automation_runs WHERE id = %s", r[2]) == [(3,)])
    kinds = [k for (k,) in admin(urls, "SELECT kind FROM pipeline_automation_events WHERE workspace_id = %s AND automation_key = %s ORDER BY id", env.ws[a], key)]
    check("every change wrote one event, in order, and nothing else did",
          kinds == ["automation_started", "automation_paused", "automation_resumed", "automation_paused", "automation_stopped", "automation_restarted",
                    "automation_finished", "automation_restarted"], kinds)
    check("the other seven automations were not touched", admin(urls, "SELECT count(*) FROM pipeline_automations WHERE workspace_id = %s AND state = 'stopped' AND key <> %s AND key <> 'first_call'", env.ws[a], key) == [(6,)])
    check("the rename changes the display fields only, and only when something changed",
          as_of(env, a, "owner_a", "pipeline_automation_rename", key, "  Visit reminders ", "Rings before a visit")[0] == "changed"
          and admin(urls, "SELECT display_name, description FROM pipeline_automations WHERE workspace_id = %s AND key = %s", env.ws[a], key) == [("Visit reminders", "Rings before a visit")]
          and as_of(env, a, "owner_a", "pipeline_automation_rename", key, "Visit reminders", "Rings before a visit")[0] == "already"
          and code(lambda: as_of(env, a, "owner_a", "pipeline_automation_rename", key, "x" * 81, "")) == "22001")
    check("an unknown key is 'not found' (P0002), not an error about permissions", code(lambda: as_of(env, a, "owner_a", "pipeline_automation_start", "cold_call")) == "P0002"
          and code(lambda: as_of(env, a, "owner_a", "pipeline_automation_start", None)) == "P0002")


def stop_and_remove(env) -> None:
    print("\nStop and Remove: what they cancel and what they leave alone")
    urls = env.urls
    a, b = "A", "B"
    key = "interest_followup"
    env.start(a, key)
    run = automation(env, a, key)[1]
    p1, p2, p3 = (env.person(a) for _ in range(3))
    m1, _ = env.member(a, key, p1)
    m2, _ = env.member(a, key, p2)
    m3, _ = env.member(a, key, p3)
    # an untouched neighbour: another automation's participant, and another workspace's
    env.start(a, "feedback")
    other, other_person = env.member(a, "feedback")
    t_other = env.task(a, other_person, "feedback", other)
    call(urls, env.ws[b], env.users["owner_b"], "pipeline_automation_start", "interest_followup")
    mb, pb = env.member(b, "interest_followup")
    tb = env.task(b, pb, "interest_followup", mb)
    qb = env.queued(b, tb, "interest_followup", mb)
    t1 = env.task(a, p1, key, m1)
    q1 = env.queued(a, t1, key, m1)                                  # queued: cancelled
    t2 = env.task(a, p2, key, m2)
    q2 = env.queued(a, t2, key, m2, status="calling")                # ringing: left alone, to-do stays open
    t3 = env.task(a, p3, "send_brochure", m3)                        # a WhatsApp not yet sent: cancelled
    t_done = env.task(a, p3, "ask_resume", m3, status="done")        # already finished: untouched

    r = as_of(env, a, "owner_a", "pipeline_member_remove", m1, "asked to stop")
    check("Remove: changed, the participant is removed with who, when and why",
          r[0] == "changed" and r[2] == "removed"
          and admin(urls, "SELECT status, removed_by_name, removed_reason, removed_at IS NOT NULL FROM pipeline_automation_members WHERE id = %s", m1) == [("removed", "Owner A", "asked to stop", True)], r)
    check("  their open to-do is cancelled and their queued call is cancelled",
          admin(urls, "SELECT status FROM pipeline_tasks WHERE id = %s", t1) == [("cancelled",)]
          and admin(urls, "SELECT status, result FROM outbound_calls WHERE id = %s", q1) == [("cancelled", "Removed from this automation")])
    check("  nobody else's work was touched (their other participants, another automation, another workspace)",
          admin(urls, "SELECT status FROM pipeline_tasks WHERE id = ANY(%s) ORDER BY id", [t2, t3, t_other, tb]) == [("open",)] * 4
          and admin(urls, "SELECT status FROM outbound_calls WHERE id = ANY(%s) ORDER BY status", [q2, qb]) == [("calling",), ("queued",)])
    check("  the person's record and history are untouched: the person still exists, and so does the removed participant row",
          admin(urls, "SELECT count(*) FROM pipeline_people WHERE id = %s", p1) == [(1,)]
          and admin(urls, "SELECT count(*) FROM pipeline_automation_members WHERE id = %s", m1) == [(1,)])
    check("Remove again: already, no second event", as_of(env, a, "owner_a", "pipeline_member_remove", m1)[0] == "already" and events(env, a, key, "member_removed") == 1)
    fp = env.person(a, ready=True)
    env.start(a, "first_call")
    mf, _ = env.member(a, "first_call", fp)
    as_of(env, a, "owner_a", "pipeline_member_remove", mf)
    check("Removing a first-call participant also takes them out of 'ready to call'", admin(urls, "SELECT ready_to_call FROM pipeline_people WHERE id = %s", fp) == [(False,)])

    r = as_of(env, a, "owner_a", "pipeline_automation_stop", key)
    check("Stop: changed; n counts the to-dos cancelled (the WhatsApp; not the ringing call's, not the finished one)", r[0] == "changed" and r[3] == 1, r)
    check("  the ringing call's to-do and the call are left to finish",
          admin(urls, "SELECT status FROM pipeline_tasks WHERE id = %s", t2) == [("open",)] and admin(urls, "SELECT status FROM outbound_calls WHERE id = %s", q2) == [("calling",)])
    check("  the WhatsApp not yet sent is cancelled and the finished one is untouched",
          admin(urls, "SELECT status FROM pipeline_tasks WHERE id = %s", t3) == [("cancelled",)] and admin(urls, "SELECT status FROM pipeline_tasks WHERE id = %s", t_done) == [("done",)])
    check("  those being worked are stopped (with a time); the removed one stays removed",
          admin(urls, "SELECT id, status, stopped_at IS NOT NULL FROM pipeline_automation_members WHERE run_id = %s ORDER BY status, id", run)
          == sorted([(m1, "removed", False), (m2, "stopped", True), (m3, "stopped", True)], key=lambda x: (x[1], str(x[0]))))
    check("  Stop wrote its own event and one each for what it cancelled (the WhatsApp; no queued call was left)",
          events(env, a, key, "automation_stopped") == 1 and events(env, a, key, "whatsapp_cancelled") == 1 and events(env, a, key, "calls_cancelled") == 0)
    check("  nothing of another automation or workspace was touched",
          admin(urls, "SELECT status FROM pipeline_tasks WHERE id = ANY(%s)", [t_other, tb]) == [("open",), ("open",)]
          and admin(urls, "SELECT status FROM outbound_calls WHERE id = %s", qb) == [("queued",)]
          and automation(env, a, "feedback")[0] == "running")
    check("Remove on a participant of a stopped run: not_active", as_of(env, a, "owner_a", "pipeline_member_remove", m2)[0] == "not_active")
    q_run = automation(env, a, key)
    check("the participants of a stopped run cannot be re-enrolled into it (a new run enrols afresh)",
          as_of(env, a, "owner_a", "pipeline_member_reenrol", m1)[0] == "not_active" and q_run == ("stopped", None))
    r = call(urls, env.ws[a], env.users["owner_a"], "pipeline_automation_start_again", key, True)
    check("a new run after Stop starts with nobody in it: the old participants stay in the old run",
          admin(urls, "SELECT count(*) FROM pipeline_automation_members WHERE run_id = %s", r[2]) == [(0,)]
          and admin(urls, "SELECT count(*) FROM pipeline_automation_members WHERE run_id = %s", run) == [(3,)])
    # a queued call of a participant is cancelled by Stop even when its to-do was already closed
    p5 = env.person(a)
    m5, _ = env.member(a, key, p5)
    t5 = env.task(a, p5, key, m5, status="done")
    q5 = env.queued(a, t5, key, m5)
    as_of(env, a, "owner_a", "pipeline_automation_stop", key)
    check("Stop also cancels a queued call whose to-do was already closed", admin(urls, "SELECT status FROM outbound_calls WHERE id = %s", q5) == [("cancelled",)]
          and events(env, a, key, "calls_cancelled") == 1)


def episodes(env) -> None:
    print("\nparticipants: episodes, re-enrolment, verification, Finish")
    urls = env.urls
    a = "A"
    key = "resume_chase"
    env.start(a, key)
    run = automation(env, a, key)[1]
    p = env.person(a)
    m1, _ = env.member(a, key, p)
    r = as_of(env, a, "owner_a", "pipeline_member_reenrol", m1)
    check("Re-enrol someone who is active: already, and no new row", r[0] == "already" and r[1] == m1
          and admin(urls, "SELECT count(*) FROM pipeline_automation_members WHERE run_id = %s AND person_id = %s", run, p) == [(1,)], r)
    as_of(env, a, "owner_a", "pipeline_member_remove", m1, "wrong person")
    first = admin(urls, "SELECT * FROM pipeline_automation_members WHERE id = %s", m1)
    r = as_of(env, a, "owner_a", "pipeline_member_reenrol", m1)
    m2 = r[1]
    check("Re-enrol after Remove: changed, a NEW participant row, episode 2, active, 'reenrol', pointing back",
          r[0] == "changed" and m2 != m1 and r[2] == "active"
          and admin(urls, "SELECT episode, status, enrolled_how, reopened_from, run_id FROM pipeline_automation_members WHERE id = %s", m2) == [(2, "active", "reenrol", m1, run)], r)
    check("  the first episode is exactly as it was (removed, with its reason and time)", admin(urls, "SELECT * FROM pipeline_automation_members WHERE id = %s", m1) == first)
    check("Re-enrol again from the first episode's id: already, the same new row", as_of(env, a, "owner_a", "pipeline_member_reenrol", m1) [:2] == ("already", m2))
    check("  an event was written once", events(env, a, key, "member_reenrolled") == 1)
    as_of(env, a, "owner_a", "pipeline_member_complete", m2, "rang them myself")
    row = admin(urls, "SELECT status, purpose, completed_how, evidence_kind, verified_by_name, verify_note, completed_at IS NOT NULL FROM pipeline_automation_members WHERE id = %s", m2)[0]
    check("Mark done: the participant is completed by hand, with who and note", row == ("completed", "verified_yes", "manual", "manual", "Owner A", "rang them myself", True), row)
    check("  twice: already", as_of(env, a, "owner_a", "pipeline_member_complete", m2)[0] == "already")
    r = as_of(env, a, "owner_a", "pipeline_member_reenrol", m2)
    m3 = r[1]
    check("a completed participant can be re-enrolled too: episode 3, the episode 2 row untouched",
          r[0] == "changed" and admin(urls, "SELECT episode, reopened_from FROM pipeline_automation_members WHERE id = %s", m3) == [(3, m2)]
          and admin(urls, "SELECT status FROM pipeline_automation_members WHERE id = %s", m2) == [("completed",)])
    check("the person has three episodes, one active", admin(urls, "SELECT count(*), count(*) FILTER (WHERE status = 'active') FROM pipeline_automation_members WHERE run_id = %s AND person_id = %s", run, p) == [(3, 1)])
    check("a participant that is neither finished nor removed cannot be verified or completed twice over",
          as_of(env, a, "owner_a", "pipeline_member_verify", m3, True)[0] == "not_active")
    # the episode limit
    q = env.person(a)
    mq, _ = env.member(a, key, q)
    last = mq
    for _ in range(19):
        as_of(env, a, "owner_a", "pipeline_member_remove", last)
        last = as_of(env, a, "owner_a", "pipeline_member_reenrol", last)[1]
    as_of(env, a, "owner_a", "pipeline_member_remove", last)
    r = as_of(env, a, "owner_a", "pipeline_member_reenrol", last)
    check("the twentieth episode is the last: the next re-enrolment is refused", r[0] == "refused" and admin(urls, "SELECT max(episode) FROM pipeline_automation_members WHERE run_id = %s AND person_id = %s", run, q) == [(20,)], r)

    print("  (verification and Finish)")
    pv, pn, pw = env.person(a), env.person(a), env.person(a)
    mv, _ = env.member(a, key, pv, purpose="needs_verification", evidence_kind="resume_file")
    mn, _ = env.member(a, key, pn, purpose="needs_verification", evidence_kind="resume_file")
    r = as_of(env, a, "owner_a", "pipeline_automation_finish", key)
    check("Finish with people still being worked: not_drained, nothing changes, and the figure says how many", r[0] == "not_drained" and r[3] >= 2 and automation(env, a, key)[0] == "running", r)
    b = call(urls, env.ws[a], env.users["owner_a"], "pipeline_automation_blockers", key)
    check("the read of what still blocks counts those awaiting verification among those being worked", b[0] == run and b[2] == 2 and b[1] >= 2, b)
    check("the blockers can be read by a viewer", call(urls, env.ws[a], env.users["viewer_a"], "pipeline_automation_blockers", key)[0] == run)
    r = as_of(env, a, "owner_a", "pipeline_member_verify", mv, True, "the file is a CV")
    row = admin(urls, "SELECT status, purpose, completed_how, verified_by_name FROM pipeline_automation_members WHERE id = %s", mv)[0]
    check("Verify yes: completed, verified_yes, by the team", r[0] == "changed" and row == ("completed", "verified_yes", "manual", "Owner A"), (r, row))
    check("  the same answer again: already; the opposite answer: not_active", as_of(env, a, "owner_a", "pipeline_member_verify", mv, True)[0] == "already"
          and as_of(env, a, "owner_a", "pipeline_member_verify", mv, False)[0] == "not_active")
    r = as_of(env, a, "owner_a", "pipeline_member_verify", mn, False, "it was a photo")
    row = admin(urls, "SELECT status, purpose, completed_at, verify_note FROM pipeline_automation_members WHERE id = %s", mn)[0]
    check("Verify no: exhausted, verified_no, not completed", r[0] == "changed" and row == ("exhausted", "verified_no", None, "it was a photo"), (r, row))
    check("a yes or no is required (22023)", code(lambda: as_of(env, a, "owner_a", "pipeline_member_verify", mv, None)) == "22023")
    # clear everyone in the run: complete the active ones by hand, close the open work
    for (mid,) in admin(urls, "SELECT id FROM pipeline_automation_members WHERE run_id = %s AND status = 'active'", run):
        as_of(env, a, "owner_a", "pipeline_member_complete", mid)
    t = env.task(a, pw, key, mv)
    r = as_of(env, a, "owner_a", "pipeline_automation_finish", key)
    check("Finish with an open to-do of a finished participant: not_drained", r[0] == "not_drained" and r[3] == 1, r)
    admin(urls, "UPDATE pipeline_tasks SET status = 'done', done_at = now() WHERE id = %s", t)
    qrow = env.queued(a, env.task(a, env.person(a), key, mv, status="done"), key, mv)
    r = as_of(env, a, "owner_a", "pipeline_automation_finish", key)
    check("Finish with a queued call of a finished participant: not_drained", r[0] == "not_drained" and r[3] == 1, r)
    admin(urls, "UPDATE outbound_calls SET status = 'done', closed_at = now() WHERE id = %s", qrow)
    r = as_of(env, a, "owner_a", "pipeline_automation_finish", key)
    check("Finish when nothing is left: changed (completed and exhausted participants and the removed ones never block)",
          r[0] == "changed" and automation(env, a, key) == ("stopped", None), r)
    check("  nobody's status changed on Finish: the history of the run is as it was",
          admin(urls, "SELECT count(*) FROM pipeline_automation_members WHERE run_id = %s AND status IN ('stopped', 'active')", run) == [(0,)]
          and admin(urls, "SELECT state FROM pipeline_automation_runs WHERE id = %s", run) == [("completed",)])
    check("the run's last participants cannot be re-enrolled into a completed run",
          as_of(env, a, "owner_a", "pipeline_member_reenrol", mn)[0] == "not_active")


def permissions(env) -> None:
    print("\nwho may act, and nobody else's workspace")
    urls = env.urls
    a, b = env.ws["A"], env.ws["B"]
    key = "batch_reminder"
    env.start("A", key)
    run = automation(env, "A", key)[1]
    m, _ = env.member("A", key)
    acts = [("start", "SELECT * FROM pipeline_automation_start(%s)", (key,)),
            ("start again", "SELECT * FROM pipeline_automation_start_again(%s, true)", (key,)),
            ("pause", "SELECT * FROM pipeline_automation_pause(%s)", (key,)),
            ("resume", "SELECT * FROM pipeline_automation_resume(%s)", (key,)),
            ("stop", "SELECT * FROM pipeline_automation_stop(%s)", (key,)),
            ("finish", "SELECT * FROM pipeline_automation_finish(%s)", (key,)),
            ("rename", "SELECT * FROM pipeline_automation_rename(%s, 'x', 'y')", (key,)),
            ("remove a participant", "SELECT * FROM pipeline_member_remove(%s, 'x')", (m,)),
            ("re-enrol", "SELECT * FROM pipeline_member_reenrol(%s)", (m,)),
            ("verify", "SELECT * FROM pipeline_member_verify(%s, true, '')", (m,)),
            ("complete", "SELECT * FROM pipeline_member_complete(%s, '')", (m,))]
    snapshot_before = admin(urls, "SELECT md5(string_agg(t::text, ',' ORDER BY t::text)) FROM (SELECT * FROM pipeline_automations UNION ALL SELECT NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL, NULL WHERE false) t")
    sessions = {"a viewer": (a, env.users["viewer_a"]), "a user who is not a member of the workspace": (a, env.users["stranger"]),
                "an owner of another workspace, session in A": (a, env.users["owner_b"]), "no user": (a, None), "no workspace": (None, env.users["owner_a"]),
                "nothing at all": (None, None)}
    for who, (ws, user) in sessions.items():
        bad = [name for name, sql, args in acts if code(lambda: act(urls, ws, user, sql, *args)) != "42501"]
        check(f"{who}: every one of the 11 changes is refused (42501)", not bad, bad)
    check("nothing changed under all those refusals", automation(env, "A", key) == ("running", run)
          and admin(urls, "SELECT status FROM pipeline_automation_members WHERE id = %s", m) == [("active",)])
    check("an owner and a manager are allowed", as_of(env, "A", "manager_a", "pipeline_automation_pause", key)[0] == "changed"
          and as_of(env, "A", "owner_a", "pipeline_automation_resume", key)[0] == "changed")
    check("the actor is checked before the record is looked up: a stranger learns nothing from a missing participant",
          code(lambda: act(urls, a, env.users["viewer_a"], "SELECT * FROM pipeline_member_remove(%s)", uuid_zero())) == "42501"
          and code(lambda: act(urls, a, env.users["owner_a"], "SELECT * FROM pipeline_member_remove(%s)", uuid_zero())) == "P0002")
    print("  (another workspace's records)")
    check("B's owner, in B, acting on A's participant: 'not found' (P0002), the same as a participant that does not exist",
          code(lambda: act(urls, b, env.users["owner_b"], "SELECT * FROM pipeline_member_remove(%s)", m)) == "P0002"
          and code(lambda: act(urls, b, env.users["owner_b"], "SELECT * FROM pipeline_member_reenrol(%s)", m)) == "P0002"
          and code(lambda: act(urls, b, env.users["owner_b"], "SELECT * FROM pipeline_member_verify(%s, true, '')", m)) == "P0002"
          and code(lambda: act(urls, b, env.users["owner_b"], "SELECT * FROM pipeline_member_complete(%s, '')", m)) == "P0002")
    check("  and A's participant is as it was", admin(urls, "SELECT status FROM pipeline_automation_members WHERE id = %s", m) == [("active",)])
    check("B's owner stopping 'batch_reminder' in B touches only B's (nothing is running there: already)",
          as_of(env, "B", "owner_b", "pipeline_automation_stop", key)[0] == "already" and automation(env, "A", key) == ("running", run))
    check("a user of A acting with B's workspace in the session is refused", code(lambda: act(urls, b, env.users["owner_a"], "SELECT * FROM pipeline_automation_stop(%s)", key)) == "42501")
    check("the blockers are not readable by a stranger or without a session",
          code(lambda: act(urls, a, env.users["stranger"], "SELECT * FROM pipeline_automation_blockers(%s)", key)) == "42501"
          and code(lambda: act(urls, None, None, "SELECT * FROM pipeline_automation_blockers(%s)", key)) == "42501")
    check("the health check: own workspace only, as a member", act(urls, a, env.users["viewer_a"], "SELECT count(*) FROM pipeline_automations_health(%s)", a) == [(5,)]
          and code(lambda: act(urls, a, env.users["viewer_a"], "SELECT * FROM pipeline_automations_health(%s)", b)) == "42501"
          and code(lambda: act(urls, a, env.users["stranger"], "SELECT * FROM pipeline_automations_health(%s)", a)) == "42501"
          and code(lambda: act(urls, None, None, "SELECT * FROM pipeline_automations_health(%s)", a)) == "42501"
          and code(lambda: admin(urls.dashboard, "SELECT * FROM pipeline_automations_health(%s)", a)) == "42501")
    del snapshot_before


def legacy(env) -> None:
    print("\nlegacy mode, and who may switch a workspace out of it")
    urls = env.urls
    c = env.ws["C"]
    before = admin(urls, "SELECT (SELECT count(*) FROM pipeline_automation_runs WHERE workspace_id = %s), (SELECT count(*) FROM pipeline_automation_members WHERE workspace_id = %s),"
                         " (SELECT count(*) FROM pipeline_automation_events WHERE workspace_id = %s),"
                         " (SELECT string_agg(state || coalesce(run_id::text, ''), ',' ORDER BY key) FROM pipeline_automations WHERE workspace_id = %s)", c, c, c, c)
    p = env.person("C")
    t = env.task("C", p, "first_call")
    names = ["pipeline_automation_start(%s)", "pipeline_automation_start_again(%s, true)", "pipeline_automation_pause(%s)", "pipeline_automation_resume(%s)",
             "pipeline_automation_stop(%s)", "pipeline_automation_finish(%s)", "pipeline_automation_rename(%s, 'x', 'y')"]
    results = {n: act(urls, c, env.users["owner_c"], f"SELECT * FROM {n}", "first_call")[0] for n in names}
    check("in legacy mode every automation change says not_managed", all(r[0] == "not_managed" for r in results.values()), results)
    check("... and changes nothing at all", admin(urls, "SELECT (SELECT count(*) FROM pipeline_automation_runs WHERE workspace_id = %s), (SELECT count(*) FROM pipeline_automation_members WHERE workspace_id = %s),"
                                                  " (SELECT count(*) FROM pipeline_automation_events WHERE workspace_id = %s),"
                                                  " (SELECT string_agg(state || coalesce(run_id::text, ''), ',' ORDER BY key) FROM pipeline_automations WHERE workspace_id = %s)", c, c, c, c) == before)
    check("... not even the workspace's to-dos", admin(urls, "SELECT status, member_id FROM pipeline_tasks WHERE id = %s", t) == [("open", None)])
    print("  (the switch)")
    check("the dashboard role cannot switch a workspace to managed (42501), even an owner changing their own",
          code(lambda: act(urls, c, env.users["owner_c"], "UPDATE workspaces SET automations_on = true WHERE id = %s", c)) == "42501"
          and admin(urls, "SELECT automations_on FROM workspaces WHERE id = %s", c) == [(False,)])
    check("... nor switch a managed one off", code(lambda: act(urls, env.ws["A"], env.users["owner_a"], "UPDATE workspaces SET automations_on = false WHERE id = %s", env.ws["A"])) == "42501"
          and admin(urls, "SELECT automations_on FROM workspaces WHERE id = %s", env.ws["A"]) == [(True,)])
    try:
        act(urls, c, env.users["owner_c"], "UPDATE workspaces SET automations_on = true WHERE id = %s", c)
        msg = ""
    except psycopg.Error as exc:
        msg = str(exc)
    check("... and the refusal says why", "operator" in msg, msg)
    check("the dashboard role cannot make a new workspace that is managed", code(lambda: act(urls, None, env.users["owner_c"], "INSERT INTO workspaces (name, automations_on) VALUES ('x', true)")) == "42501")
    onboard = uuid_new()
    check("the dashboard role still makes a workspace, as onboarding does (its own id in the session, automations_on left alone)",
          code(lambda: act(urls, onboard, env.users["stranger"], "INSERT INTO workspaces (id, name) VALUES (%s, 'Onboarded')", onboard)) is None
          and admin(urls, "SELECT automations_on FROM workspaces WHERE id = %s", onboard) == [(False,)])
    check("the dashboard role can still change the workspace's other settings",
          act(urls, c, env.users["owner_c"], "UPDATE workspaces SET city = 'Pune' WHERE id = %s RETURNING city", c) == [("Pune",)])
    check("the agent role cannot switch it either", code(lambda: admin(urls.agent, "UPDATE workspaces SET automations_on = true")) in ("42501",))
    d = admin(urls, "INSERT INTO workspaces (name) VALUES ('no records') RETURNING id")[0][0]
    check("the operator cannot switch a workspace that lacks its eight records (23514)", code(lambda: admin(urls, "UPDATE workspaces SET automations_on = true WHERE id = %s", d)) == "23514"
          and code(lambda: admin(urls, "INSERT INTO workspaces (name, automations_on) VALUES ('y', true)")) == "23514")
    for key in KEYS[:7]:
        admin(urls, "INSERT INTO pipeline_automations (workspace_id, key) VALUES (%s, %s)", d, key)
    check("... nor with seven of them", code(lambda: admin(urls, "UPDATE workspaces SET automations_on = true WHERE id = %s", d)) == "23514")
    admin(urls, "INSERT INTO pipeline_automations (workspace_id, key) VALUES (%s, 'agreed_callback')", d)
    check("... but with all eight, the operator can, and can switch it back", code(lambda: admin(urls, "UPDATE workspaces SET automations_on = true WHERE id = %s", d)) is None
          and code(lambda: admin(urls, "UPDATE workspaces SET automations_on = false WHERE id = %s", d)) is None)
    check("an unrelated update never runs the guard (no matter who)", code(lambda: act(urls, c, env.users["owner_c"], "UPDATE workspaces SET name = 'Renamed C' WHERE id = %s", c)) is None)


def missing_state(env) -> None:
    print("\na managed workspace with something missing: the functions refuse, the health check says so")
    urls = env.urls
    d = env.ws["D"]
    owner = env.users["owner_d"]

    def health():
        return dict(act(urls, d, owner, "SELECT check_name, n FROM pipeline_automations_health(%s)", d))

    h = health()
    check("a sound managed workspace: five checks, all zero", list(h) == ["missing_automation_records", "automations_out_of_step", "active_members_in_an_ended_run",
                                                                         "open_todos_without_a_participant", "queued_calls_without_a_participant"]
          and not any(h.values()), h)
    admin(urls, "DELETE FROM pipeline_automations WHERE workspace_id = %s AND key = 'feedback'", d)
    check("one record deleted: the health check counts it", health()["missing_automation_records"] == 1, health())
    check("... the change on THAT automation refuses (P0002); it does not pretend, create it or carry on",
          code(lambda: call(urls, d, owner, "pipeline_automation_start", "feedback")) == "P0002"
          and code(lambda: call(urls, d, owner, "pipeline_automation_pause", "feedback")) == "P0002"
          and admin(urls, "SELECT count(*) FROM pipeline_automations WHERE workspace_id = %s AND key = 'feedback'", d) == [(0,)])
    check("... the other seven still work", call(urls, d, owner, "pipeline_automation_start", "agreed_callback")[0] == "changed")
    check("the switch cannot be set again while it is missing (it can be set off and on only with all eight)",
          code(lambda: admin(urls, "UPDATE workspaces SET automations_on = false WHERE id = %s", d)) is None
          and code(lambda: admin(urls, "UPDATE workspaces SET automations_on = true WHERE id = %s", d)) == "23514")
    admin(urls, "INSERT INTO pipeline_automations (workspace_id, key) VALUES (%s, 'feedback')", d)
    admin(urls, "UPDATE workspaces SET automations_on = true WHERE id = %s", d)
    check("the record restored, the check is zero again", health()["missing_automation_records"] == 0)
    run = automation(env, "D", "agreed_callback")[1]
    admin(urls, "UPDATE pipeline_automation_runs SET state = 'stopped', ended_at = now(), end_reason = 'closed_by_operator' WHERE id = %s", run)
    m, p = env.member("D", "agreed_callback")
    h = health()
    check("a live automation whose run has ended, with a participant in it: both are counted",
          h["automations_out_of_step"] == 1 and h["active_members_in_an_ended_run"] == 1, h)
    t = env.task("D", env.person("D"), "first_call")
    q = env.queued("D", env.task("D", env.person("D"), "feedback"), "feedback")
    wa = env.task("D", env.person("D"), "wa_meeting_reminder")
    send = env.task("D", env.person("D"), "send_brochure")
    h = health()
    check("open AI to-dos of the eight kinds (and the two WhatsApp reminders) with no participant, and queued Pipeline calls with none, are counted;"
          " a post-call WhatsApp is not", h["open_todos_without_a_participant"] == 3 and h["queued_calls_without_a_participant"] == 1, h)
    del t, q, wa, send, m, p
    check("the health check works for a workspace in legacy mode as well (it is how an operator looks before switching)",
          dict(admin(urls, "SELECT check_name, n FROM pipeline_automations_health(%s)", env.ws["C"]))["missing_automation_records"] == 0)
    check("an operator cannot ask about a workspace from inside another one's session",
          code(lambda: act(urls, d, owner, "SELECT * FROM pipeline_automations_health(%s)", env.ws["A"])) == "42501")


def events_kept(env) -> None:
    print("\nevents: append-only, kept, and never holding a number or a link")
    urls = env.urls
    a, b = env.ws["A"], env.ws["B"]
    eid, = admin(urls, "SELECT id FROM pipeline_automation_events WHERE workspace_id = %s ORDER BY id LIMIT 1", a)[0]
    check("no role can change an event: not the owner, not an operator", code(lambda: admin(urls, "UPDATE pipeline_automation_events SET note = 'edited' WHERE id = %s", eid)) == "42501"
          and code(lambda: admin(urls, "UPDATE pipeline_automation_events SET at = now() WHERE id = %s", eid)) == "42501"
          and code(lambda: admin(urls, "UPDATE pipeline_automation_events SET kind = 'settings_changed' WHERE id = %s", eid)) == "42501")
    check("... and no one can point it at something else", code(lambda: admin(urls, "UPDATE pipeline_automation_events SET actor_user_id = %s WHERE id = %s", env.users["owner_b"], eid)) == "42501")
    key = "agreed_callback"
    call(urls, b, env.users["owner_b"], "pipeline_automation_start", key)
    p = env.person("B")
    m, _ = env.member("B", key, p)
    call(urls, b, env.users["owner_b"], "pipeline_member_remove", m, "gone")
    ev = admin(urls, "SELECT id FROM pipeline_automation_events WHERE workspace_id = %s AND member_id = %s", b, m)
    check("a participant's events name the participant and the person", len(ev) == 1
          and admin(urls, "SELECT person_id FROM pipeline_automation_events WHERE id = %s", ev[0][0]) == [(p,)])
    before = admin(urls, "SELECT kind, note, at, automation_key FROM pipeline_automation_events WHERE id = %s", ev[0][0])
    admin(urls, "DELETE FROM pipeline_automation_members WHERE id = %s", m)
    after = admin(urls, "SELECT kind, note, at, automation_key, member_id, person_id FROM pipeline_automation_events WHERE id = %s", ev[0][0])
    check("deleting the participant keeps its events, with the participant's id cleared and nothing else changed",
          after and after[0][:4] == before[0] and after[0][4] is None and after[0][5] == p, after)
    admin(urls, "DELETE FROM pipeline_people WHERE id = %s", p)
    after = admin(urls, "SELECT person_id FROM pipeline_automation_events WHERE id = %s", ev[0][0])
    check("deleting the person keeps the event too (their id cleared)", after == [(None,)])
    check("the dashboard role cannot delete events", code(lambda: act(urls, b, env.users["owner_b"], "DELETE FROM pipeline_automation_events")) == "42501")
    check("no event of any workspace holds a phone number, an address or a link",
          admin(urls, "SELECT count(*) FROM pipeline_automation_events WHERE note ~ '[0-9]{7,}' OR note ~ '@' OR note ~ '://'") == [(0,)])
    n_a = admin(urls, "SELECT count(*) FROM pipeline_automation_events WHERE workspace_id = %s", a)[0][0]
    n_b = admin(urls, "SELECT count(*) FROM pipeline_automation_events WHERE workspace_id = %s", b)[0][0]
    check("the history stays when its run is stopped", n_b > 0 and call(urls, b, env.users["owner_b"], "pipeline_automation_stop", key)[0] == "changed"
          and admin(urls, "SELECT count(*) FROM pipeline_automation_events WHERE workspace_id = %s", b)[0][0] > n_b)
    # workspace B is deleted whole: everything in it goes, nothing of A's does
    members_a = admin(urls, "SELECT count(*) FROM pipeline_automation_members WHERE workspace_id = %s", a)[0][0]
    err = code(lambda: admin(urls, "DELETE FROM workspaces WHERE id = %s", b))
    check("deleting a whole workspace is allowed and removes its automations, runs, participants and events", err is None
          and admin(urls, "SELECT (SELECT count(*) FROM pipeline_automations WHERE workspace_id = %s), (SELECT count(*) FROM pipeline_automation_runs WHERE workspace_id = %s),"
                          " (SELECT count(*) FROM pipeline_automation_members WHERE workspace_id = %s), (SELECT count(*) FROM pipeline_automation_events WHERE workspace_id = %s)",
                    b, b, b, b) == [(0, 0, 0, 0)], err)
    check("... and none of workspace A's", admin(urls, "SELECT count(*) FROM pipeline_automation_events WHERE workspace_id = %s", a)[0][0] == n_a
          and admin(urls, "SELECT count(*) FROM pipeline_automation_members WHERE workspace_id = %s", a)[0][0] == members_a)


def event_immutability(env) -> None:
    print("\nevents: no individual event can be deleted by any role; a deleted workspace takes its events with it")
    urls = env.urls

    def owner_role(sql, *args):
        with psycopg.connect(urls.admin, autocommit=True) as conn:
            conn.execute("SET ROLE callvilo_owner")
            return conn.execute(sql, args).rowcount

    def world(label):
        env.n += 1
        w = admin(urls, "INSERT INTO workspaces (name) VALUES (%s) RETURNING id", label)[0][0]
        for key in KEYS:
            admin(urls, "INSERT INTO pipeline_automations (workspace_id, key) VALUES (%s, %s)", w, key)
        admin(urls, "UPDATE workspaces SET automations_on = true WHERE id = %s", w)
        u = admin(urls, "INSERT INTO users (phone, name) VALUES (%s, %s) RETURNING id", f"+91980009{env.n + 10:04d}", label)[0][0]
        admin(urls, "INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'owner')", w, u)
        run = call(urls, w, u, "pipeline_automation_start", "first_call")[2]
        p = admin(urls, "INSERT INTO pipeline_people (workspace_id, phone, name, source) VALUES (%s, %s, 'P', 'team') RETURNING id", w, f"+91971{env.n + 10:07d}")[0][0]
        m = admin(urls, "INSERT INTO pipeline_automation_members (workspace_id, run_id, automation_key, person_id, enrolled_how) VALUES (%s, %s, 'first_call', %s, 'rule') RETURNING id", w, run, p)[0][0]
        call(urls, w, u, "pipeline_member_remove", m, "x")
        return w, u, run, p, m

    x, ux, run_x, person_x, member_x = world("Worldx")
    y, uy, run_y, person_y, member_y = world("Worldy")
    count = lambda ws: admin(urls, "SELECT count(*) FROM pipeline_automation_events WHERE workspace_id = %s", ws)[0][0]
    nx, ny = count(x), count(y)
    check("two workspaces, each with events of its own", nx >= 2 and ny >= 2, (nx, ny))
    content = lambda ws: admin(urls, "SELECT id, automation_key, run_id, kind, from_state, to_state, count, outbound_id, task_id, actor_name, note, at"
                                     " FROM pipeline_automation_events WHERE workspace_id = %s ORDER BY id", ws)
    frozen_x, frozen_y = content(x), content(y)

    print("  (direct deletion, by every role)")
    check("the dashboard role cannot delete an event (its own, an owner of the workspace)", code(lambda: act(urls, x, ux, "DELETE FROM pipeline_automation_events")) == "42501")
    check("... nor another workspace's", code(lambda: act(urls, x, ux, "DELETE FROM pipeline_automation_events WHERE workspace_id = %s", y)) == "42501")
    check("the agent role cannot", code(lambda: admin(urls.agent, "DELETE FROM pipeline_automation_events")) == "42501")
    check("the owner role cannot delete one event", code(lambda: owner_role("DELETE FROM pipeline_automation_events WHERE id = %s", frozen_x[0][0])) == "42501")
    check("... nor all of a workspace's", code(lambda: owner_role("DELETE FROM pipeline_automation_events WHERE workspace_id = %s", x)) == "42501")
    check("a superuser cannot delete one event", code(lambda: admin(urls, "DELETE FROM pipeline_automation_events WHERE id = %s", frozen_x[0][0])) == "42501")
    check("... nor all of a workspace's, nor every event", code(lambda: admin(urls, "DELETE FROM pipeline_automation_events WHERE workspace_id = %s", x)) == "42501"
          and code(lambda: admin(urls, "DELETE FROM pipeline_automation_events")) == "42501")
    try:
        admin(urls, "DELETE FROM pipeline_automation_events WHERE id = %s", frozen_x[0][0])
        said = ""
    except psycopg.Error as exc:
        said = str(exc)
    check("... and the refusal says why", "append-only" in said, said)
    check("nothing was deleted by any of that, and no event's content changed", count(x) == nx and count(y) == ny and content(x) == frozen_x and content(y) == frozen_y)

    print("  (nothing a caller sets opens the guard)")
    def with_settings(settings):
        with psycopg.connect(urls.admin, autocommit=True) as conn:
            for stmt in settings:
                conn.execute(stmt)
            conn.execute("DELETE FROM pipeline_automation_events WHERE workspace_id = %s", (x,))
    for label, settings in (("the workspace id as the session's", [f"SELECT set_config('app.workspace_id', '{x}', false)"]),
                            ("a made-up setting", ["SET app.allow_event_delete = 'on'", "SET app.cascade = 'on'", "SET app.workspace_deleting = 'true'"]),
                            ("session_replication_role = replica (superuser only)", ["SET session_replication_role = replica"]),
                            ("the owner role by SET ROLE", ["SET ROLE callvilo_owner"]),
                            ("session_replication_role = replica as the owner role", ["SET ROLE callvilo_owner"])):
        check(f"a superuser's delete is still refused with {label}", code(lambda: with_settings(settings)) == "42501")
    check("in a transaction that deletes ANOTHER workspace, this workspace's events still cannot be deleted",
          code(lambda: _in_tx(urls, ["DELETE FROM workspaces WHERE id = '%s'" % y, "DELETE FROM pipeline_automation_events WHERE workspace_id = '%s'" % x])) == "42501"
          and count(x) == nx and count(y) == ny)
    check("a deletion of the workspace that is undone (a savepoint) leaves the guard in force",
          code(lambda: _in_tx(urls, ["SAVEPOINT s", "DELETE FROM workspaces WHERE id = '%s'" % x, "ROLLBACK TO s",
                                     "DELETE FROM pipeline_automation_events WHERE workspace_id = '%s'" % x])) == "42501" and count(x) == nx)
    check("... and so does one that was started and rolled back as a whole", _in_tx_rollback(urls, x) and count(x) == nx and count(y) == ny)

    print("  (TRUNCATE)")
    check("the dashboard and agent roles cannot truncate the table (no right)", code(lambda: act(urls, x, ux, "TRUNCATE pipeline_automation_events")) == "42501"
          and code(lambda: admin(urls.agent, "TRUNCATE pipeline_automation_events")) == "42501")
    check("the owner role cannot truncate it", code(lambda: owner_role("TRUNCATE pipeline_automation_events")) == "42501")
    check("a superuser cannot truncate it, not even under replica mode", code(lambda: admin(urls, "TRUNCATE pipeline_automation_events")) == "42501"
          and code(lambda: with_truncate(urls)) == "42501")
    check("... and TRUNCATE ... CASCADE from the workspaces table is refused as a whole, nothing is truncated",
          code(lambda: admin(urls, "TRUNCATE workspaces CASCADE")) == "42501" and admin(urls, "SELECT count(*) FROM workspaces WHERE id = ANY(%s)", [x, y]) == [(2,)]
          and count(x) == nx and count(y) == ny)
    check("the three guards are on for every session, replica mode included (ENABLE ALWAYS)",
          admin(urls, "SELECT tgname, tgenabled FROM pg_trigger WHERE tgrelid = 'pipeline_automation_events'::regclass AND NOT tgisinternal ORDER BY tgname")
          == [("pipeline_automation_events_no_delete", "A"), ("pipeline_automation_events_no_truncate", "A"), ("pipeline_automation_events_no_update", "A")])

    print("  (a run or an automation that has events cannot be deleted by itself)")
    call(urls, y, uy, "pipeline_automation_stop", "first_call")
    check("a stopped run with events cannot be deleted (the cascade to its events is refused)", code(lambda: admin(urls, "DELETE FROM pipeline_automation_runs WHERE id = %s", run_y)) == "42501")
    check("an automation with events cannot be deleted", code(lambda: admin(urls, "DELETE FROM pipeline_automations WHERE workspace_id = %s AND key = 'first_call'", y)) == "42501")
    check("nothing of the run, its participants or events was lost", count(y) >= ny and admin(urls, "SELECT count(*) FROM pipeline_automation_runs WHERE id = %s", run_y) == [(1,)]
          and admin(urls, "SELECT count(*) FROM pipeline_automation_members WHERE run_id = %s", run_y) == [(1,)])
    ny = count(y)
    frozen_y = content(y)

    print("  (reference clearing keeps everything else)")
    def row(ev):
        return admin(urls, "SELECT id, workspace_id, automation_key, run_id, kind, from_state, to_state, count, outbound_id, task_id, actor_name, note, at,"
                           " actor_user_id, member_id, person_id FROM pipeline_automation_events WHERE id = %s", ev)[0]
    mk = lambda ws, **refs: admin(urls, "INSERT INTO pipeline_automation_events (workspace_id, automation_key, kind, actor_name, note, actor_user_id, member_id, person_id)"
                                        " VALUES (%s, 'first_call', 'settings_changed', 'Someone', 'a note', %s, %s, %s) RETURNING id",
                                  ws, refs.get("user"), refs.get("member"), refs.get("person"))[0][0]
    ev_user, ev_member, ev_person = mk(y, user=uy), mk(y, member=member_y), mk(y, person=person_y)
    b_user, b_member, b_person = row(ev_user), row(ev_member), row(ev_person)
    ny, frozen_y = count(y), content(y)          # now including the three events just made
    admin(urls, "DELETE FROM sessions WHERE user_id = %s", uy)
    admin(urls, "DELETE FROM memberships WHERE user_id = %s", uy)
    admin(urls, "UPDATE pipeline_automation_runs SET started_by = NULL, ended_by = NULL WHERE workspace_id = %s", y)
    admin(urls, "UPDATE pipeline_automation_members SET removed_by = NULL, verified_by = NULL WHERE workspace_id = %s", y)
    admin(urls, "UPDATE pipeline_automations SET updated_by = NULL WHERE workspace_id = %s", y)
    admin(urls, "DELETE FROM users WHERE id = %s", uy)
    a_user = row(ev_user)
    same = lambda a, b, drop: [v for i, v in enumerate(a) if i != drop] == [v for i, v in enumerate(b) if i != drop]
    check("deleting a user clears that user's id on their events and nothing else (even the name shown stays)", b_user[13] == uy and a_user[13] is None and same(a_user, b_user, 13)
          and all(r[0] is None for r in admin(urls, "SELECT actor_user_id FROM pipeline_automation_events WHERE workspace_id = %s", y))
          and content(y) == frozen_y and count(y) == ny)
    admin(urls, "DELETE FROM pipeline_automation_members WHERE id = %s", member_y)
    a_member = row(ev_member)
    check("deleting a participant clears that participant's id on its events and nothing else (the person's id stays)",
          b_member[14] == member_y and a_member[14] is None and same(a_member, b_member, 14))
    check("  and the earlier events of that participant lost only that id too", content(y) == frozen_y and count(y) == ny
          and admin(urls, "SELECT count(*) FROM pipeline_automation_events WHERE workspace_id = %s AND member_id IS NOT NULL", y) == [(0,)])
    admin(urls, "DELETE FROM pipeline_people WHERE id = %s", person_y)
    a_person = row(ev_person)
    check("deleting a person clears that person's id on their events and nothing else", b_person[15] == person_y and a_person[15] is None and same(a_person, b_person, 15)
          and content(y) == frozen_y and count(y) == ny)
    check("none of that deleted or changed any other event (the other workspace's are as they were)", count(x) == nx and content(x) == frozen_x)

    print("  (workspace deletion)")
    before_other = (count(env.ws["A"]), content(env.ws["A"]))
    err = code(lambda: admin(urls, "DELETE FROM workspaces WHERE id = %s", x))
    check("deleting the workspace succeeds", err is None, err)
    check("... and removes all of its events, runs, participants and automations",
          admin(urls, "SELECT (SELECT count(*) FROM pipeline_automation_events WHERE workspace_id = %s), (SELECT count(*) FROM pipeline_automation_runs WHERE workspace_id = %s),"
                      " (SELECT count(*) FROM pipeline_automation_members WHERE workspace_id = %s), (SELECT count(*) FROM pipeline_automations WHERE workspace_id = %s)",
                x, x, x, x) == [(0, 0, 0, 0)])
    check("... and none of another workspace's", count(y) == ny and content(y) == frozen_y and (count(env.ws["A"]), content(env.ws["A"])) == before_other)
    err = code(lambda: admin(urls, "DELETE FROM workspaces WHERE id = %s", y))
    check("a workspace with a stopped run, a deleted participant and cleared references deletes too, with every event", err is None and count(y) == 0, err)
    check("the dashboard role still cannot delete a workspace", code(lambda: act(urls, env.ws["A"], env.users["owner_a"], "DELETE FROM workspaces WHERE id = %s", env.ws["A"])) == "42501")


def _in_tx(urls, statements):
    with psycopg.connect(urls.admin) as conn:
        for stmt in statements:
            conn.execute(stmt)


def _in_tx_rollback(urls, ws) -> bool:
    with psycopg.connect(urls.admin) as conn:
        conn.execute("DELETE FROM workspaces WHERE id = %s", (ws,))
        conn.rollback()
    return True


def with_truncate(urls):
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        conn.execute("SET session_replication_role = replica")
        conn.execute("TRUNCATE pipeline_automation_events")


def concurrency(env) -> None:
    print("\nconcurrent presses")
    urls = env.urls
    a = env.ws["A"]
    owner = env.users["owner_a"]

    def together(n, work):
        out, errs = [None] * n, []
        gate = threading.Barrier(n)

        def go(i):
            try:
                gate.wait()
                out[i] = work(i)
            except Exception as exc:                                    # noqa: BLE001 (reported below)
                errs.append(getattr(exc, "sqlstate", None) or repr(exc))
        threads = [threading.Thread(target=go, args=(i,)) for i in range(n)]
        [t.start() for t in threads]
        [t.join(60) for t in threads]
        return out, errs

    out, errs = together(8, lambda i: call(urls, a, owner, "pipeline_automation_start", "short_callback")[0])
    check("eight Starts at once: exactly one changes it, seven find it already running, no error",
          sorted(out) == ["already"] * 7 + ["changed"] and not errs, (out, errs))
    check("  and there is one live run", admin(urls, "SELECT count(*) FROM pipeline_automation_runs WHERE workspace_id = %s AND automation_key = 'short_callback' AND state IN ('running','paused')", a) == [(1,)])
    out, errs = together(6, lambda i: call(urls, a, owner, "pipeline_automation_stop", "short_callback")[0])
    check("six Stops at once: one changes it, five find it stopped", sorted(out) == ["already"] * 5 + ["changed"] and not errs, (out, errs))
    out, errs = together(6, lambda i: call(urls, a, owner, "pipeline_automation_start_again", "short_callback", True)[0])
    check("six confirmed restarts at once: one new run", sorted(out) == ["already"] * 5 + ["changed"] and not errs
          and admin(urls, "SELECT count(*) FROM pipeline_automation_runs WHERE workspace_id = %s AND automation_key = 'short_callback'", a) == [(2,)], (out, errs))

    p = env.person("A")
    m, _ = env.member("A", "short_callback", p)
    out, errs = together(6, lambda i: call(urls, a, owner, "pipeline_member_remove", m, "x")[0])
    check("six Removes at once: one removes, five find it removed", sorted(out) == ["already"] * 5 + ["changed"] and not errs, (out, errs))
    out, errs = together(6, lambda i: call(urls, a, owner, "pipeline_member_reenrol", m)[0])
    check("six re-enrolments at once: one opens an episode, the rest find it open",
          sorted(out) == ["already"] * 5 + ["changed"] and not errs
          and admin(urls, "SELECT count(*), count(*) FILTER (WHERE status = 'active') FROM pipeline_automation_members WHERE run_id = %s AND person_id = %s",
                    automation(env, "A", "short_callback")[1], p) == [(2, 1)], (out, errs))

    stop_at = time.time() + 4
    people = [env.person("A") for _ in range(4)]
    members = [env.member("A", "short_callback", pp)[0] for pp in people]
    ops = [lambda: call(urls, a, owner, "pipeline_automation_pause", "short_callback"), lambda: call(urls, a, owner, "pipeline_automation_resume", "short_callback"),
           lambda: call(urls, a, owner, "pipeline_automation_stop", "short_callback"), lambda: call(urls, a, owner, "pipeline_automation_start_again", "short_callback", True),
           lambda: call(urls, a, owner, "pipeline_automation_finish", "short_callback"),
           lambda: [call(urls, a, owner, "pipeline_member_remove", x) for x in members], lambda: [call(urls, a, owner, "pipeline_member_reenrol", x) for x in members]]
    tally = []

    def churn(i):
        n = 0
        while time.time() < stop_at:
            ops[(i + n) % len(ops)]()
            n += 1
        tally.append(n)
    out, errs = together(7, churn)
    check(f"seven connections pausing, resuming, stopping, restarting, finishing, removing and re-enrolling for 4 s ({sum(tally)} calls): no error, no deadlock", not errs and sum(tally) > 40, (errs[:5], sum(tally)))
    h = dict(act(urls, a, owner, "SELECT check_name, n FROM pipeline_automations_health(%s)", a))
    check("  afterwards the automation, its run and its participants still agree (the health check is clean for them)",
          h["automations_out_of_step"] == 0 and h["active_members_in_an_ended_run"] == 0, h)
    check("  at most one live run, and one active episode per person",
          admin(urls, "SELECT max(c) FROM (SELECT count(*) c FROM pipeline_automation_runs WHERE workspace_id = %s AND state IN ('running','paused') GROUP BY automation_key) x", a)[0][0] in (None, 1)
          and admin(urls, "SELECT coalesce(max(c), 0) FROM (SELECT count(*) c FROM pipeline_automation_members WHERE status = 'active' GROUP BY run_id, person_id) x")[0][0] <= 1)

    print("  (the lock the claim takes)")
    holder = psycopg.connect(urls.admin)
    try:
        holder.execute("SELECT pg_advisory_xact_lock(7316101)")
        def blocked():
            with psycopg.connect(urls.dashboard) as conn:
                conn.execute("SET LOCAL lock_timeout = '400ms'")
                conn.execute("SELECT set_config('app.workspace_id', %s, true), set_config('app.user_id', %s, true)", (str(a), str(owner)))
                conn.execute("SELECT * FROM pipeline_automation_pause('feedback')")
        check("a change waits for the Pipeline's control lock (the one a claim holds)", code(blocked) == "55P03")
    finally:
        holder.rollback()
        holder.close()
    check("... and goes through once it is released", call(urls, a, owner, "pipeline_automation_pause", "feedback")[0] in ("changed", "not_active"))
    holder = psycopg.connect(urls.admin)
    try:
        holder.execute("SELECT pg_advisory_xact_lock(7316101)")
        def legacy_call():
            with psycopg.connect(urls.dashboard) as conn:
                conn.execute("SET LOCAL lock_timeout = '400ms'")
                conn.execute("SELECT set_config('app.workspace_id', %s, true), set_config('app.user_id', %s, true)", (str(env.ws["C"]), str(env.users["owner_c"])))
                return conn.execute("SELECT result FROM pipeline_automation_pause('feedback')").fetchone()[0]
        check("a workspace in legacy mode takes no lock at all (it answers not_managed while a claim holds the lock)", legacy_call() == "not_managed")
    finally:
        holder.rollback()
        holder.close()


def nothing_is_wired(env) -> None:
    print("\nnothing in the dialer, the rule engine or the WhatsApp sender looks at any of this yet")
    urls = env.urls
    a = "A"
    key = "feedback"
    call(urls, env.ws[a], env.users["owner_a"], "pipeline_automation_start", key) if automation(env, a, key)[0] == "stopped" else None
    p = env.person(a)
    m, _ = env.member(a, key, p)
    t = env.task(a, p, key, m)
    w = env.task(a, p, "send_brochure", m)
    state = [(k, admin(urls, "SELECT pipeline_call_hold(%s, %s), pipeline_message_hold(%s, %s)", env.ws[a], t, env.ws[a], w)) for k in ("running",)]
    as_of(env, a, "owner_a", "pipeline_automation_pause", key)
    paused = admin(urls, "SELECT pipeline_call_hold(%s, %s), pipeline_message_hold(%s, %s)", env.ws[a], t, env.ws[a], w)
    as_of(env, a, "owner_a", "pipeline_member_remove", m)
    removed = admin(urls, "SELECT pipeline_call_hold(%s, %s), pipeline_message_hold(%s, %s)", env.ws[a], admin(urls, "SELECT id FROM pipeline_tasks WHERE id = %s", t)[0][0], env.ws[a], w)
    check("a paused automation and a removed participant change what the dialer's hold and the WhatsApp hold say: nothing (the hold functions are 0088's)",
          state[0][1] == paused == [("", "")] and removed in ([("gone", "")], [("", "")]), (state, paused, removed))
    check("the sources of the hold functions, the claim, the retry, the release and the due-WhatsApp list never mention an automation",
          admin(urls, "SELECT count(*) FROM pg_proc WHERE proname IN ('pipeline_call_hold', 'pipeline_message_hold', 'claim_due_callbacks', 'queue_retry_or_give_up',"
                      " 'outbound_release_held', 'pipeline_due_messages') AND (prosrc ILIKE '%%automation%%' OR prosrc ILIKE '%%member_id%%')") == [(0,)])
    check("no code outside the migration, its tests, the registry and the docs mentions the new tables or functions",
          admin_cmd(f"cd {ROOT} && git grep --untracked -lE 'pipeline_automation|pipeline_member_|automations_on' -- '*.py' '*.html' '*.sh' ':!test_automation_centre_s1.py' ':!test_automation_admits.py' ':!test_dashboard_db.py' ':!voice_agent/capabilities/coverage.py'"
                    " | grep -v '^$' | grep -q .") != 0)


def migration_and_rollback(env) -> None:
    print("\nthe migration against a copy as 0088 left it, and its rollback")
    mig = ROOT / "dashboard" / "migrations"
    names = sorted(p.name for p in mig.glob("*.sql"))
    check("0089 follows 0088 directly (later stages' migrations come after it)", names.index("0089_automation_centre.sql") == names.index("0088_dialer_safety.sql") + 1, names[-3:])
    check("the three earlier migrations are byte for byte what was committed",
          all(admin_cmd(f"git -C {ROOT} diff --quiet HEAD -- dashboard/migrations/{n}") == 0 for n in ("0086_call_deletion.sql", "0087_call_deletion_hardening.sql", "0088_dialer_safety.sql")))
    text = (mig / "0089_automation_centre.sql").read_text(encoding="utf-8")
    check("0089 replaces and drops nothing that exists (no OR REPLACE, no DROP of an old object, no ALTER FUNCTION)",
          "CREATE OR REPLACE" not in text and not re.search(r"^\s*DROP ", text, re.M) and "ALTER FUNCTION" not in text)

    with database_through_0088() as base_url, database_through("0090") as full:      # full = the database as 0089 left it
        base = snapshot(base_url)
        fullsnap = snapshot(full.admin)
        added = extra_of(fullsnap, base)
        gone = lost_of(fullsnap, base)
        check("applied on top of 0088, nothing existing is lost", not gone, gone)
        changed = {k: [n for n in v if n in base[k]] for k, v in added.items()}
        changed = {k: v for k, v in changed.items() if v}
        check("... and the only existing objects that differ are the tables that gained a column or a constraint, and nothing is redefined",
              all(k in ("columns", "tables", "grants", "constraints", "indexes", "triggers", "policies") for k in changed)
              and not changed.get("functions"), changed)
        check("... no existing function (0086, 0087, 0088 and every older one) is different by one byte",
              all(full_md5 == base["functions"][n] for n, full_md5 in fullsnap["functions"].items() if n in base["functions"]), "")
        new_columns = sorted(n for n in fullsnap["columns"] if n not in base["columns"] and not n.startswith("pipeline_automation"))
        check("the columns added to existing tables are exactly the five specified",
              new_columns == ["outbound_calls.member_id", "pipeline_call_outcomes.member_id", "pipeline_runs.automation_run_id", "pipeline_tasks.member_id", "workspaces.automations_on"], new_columns)
        existing_changed = sorted(n for n in changed.get("columns", []))
        check("no existing column changed its type, nullability or default", not existing_changed, existing_changed)
        before_mig = admin(base_url, "SELECT count(*) FROM schema_migrations")[0][0]
        check("the new database has one more migration row", admin(full.admin, "SELECT count(*) FROM schema_migrations")[0][0] == before_mig + 1)

        print("  (rollback)")
        rollback = (ROOT / "docs" / "AUTOMATION_CENTRE_ROLLBACK.sql").read_text(encoding="utf-8")
        e = Env(full)
        call(full, e.ws["A"], e.users["owner_a"], "pipeline_automation_start", "first_call")
        mem, per = e.member("A", "first_call")
        t = e.task("A", per, "first_call", mem)
        e.queued("A", t, "first_call", mem)
        rows_before = admin(full.admin, "SELECT (SELECT count(*) FROM pipeline_tasks), (SELECT count(*) FROM outbound_calls), (SELECT count(*) FROM pipeline_people),"
                                         " (SELECT count(*) FROM workspaces), (SELECT count(*) FROM memberships)")
        err = code(lambda: admin(full.admin, rollback))
        check("the rollback refuses while a workspace is managed, and changes nothing", err is not None
              and admin(full.admin, "SELECT count(*) FROM pg_class WHERE relname = 'pipeline_automations'") == [(1,)]
              and admin(full.admin, "SELECT count(*) FROM schema_migrations WHERE name ~ '^0089'") == [(1,)], err)
        admin(full.admin, "UPDATE workspaces SET automations_on = false WHERE automations_on")
        err = code(lambda: admin(full.admin, rollback))
        check("with every workspace back in legacy mode it runs (data in the new tables and a to-do tied to a participant included)", err is None, err)
        after = snapshot(full.admin)
        check("afterwards the database is identical to the copy as 0088 left it: functions, columns, constraints, indexes, triggers, policies, grants, security flags",
              after == base, {k: (sorted(set(after[k]) ^ set(base[k])) or [n for n in base[k] if base[k][n] != after[k].get(n)])[:6] for k in base if after[k] != base[k]})
        check("the existing rows are exactly as they were",
              admin(full.admin, "SELECT (SELECT count(*) FROM pipeline_tasks), (SELECT count(*) FROM outbound_calls), (SELECT count(*) FROM pipeline_people),"
                                " (SELECT count(*) FROM workspaces), (SELECT count(*) FROM memberships)") == rows_before)
        check("the migration's row is gone, the older ones stay",
              admin(full.admin, "SELECT count(*) FROM schema_migrations WHERE name ~ '^0089'") == [(0,)]
              and admin(full.admin, "SELECT count(*) FROM schema_migrations")[0][0] == before_mig)
        check("the dialer-safety and call-deletion objects still exist (0086-0088 intact)",
              all(admin(full.admin, "SELECT count(*) FROM pg_proc WHERE proname = %s", n)[0][0] >= 1
                  for n in ("pipeline_call_hold", "pipeline_message_hold", "pipeline_control_lock", "outbound_release_held", "claim_due_callbacks", "delete_call",
                            "call_cleanup_claim", "call_cleanup_report")))
        again = apply_one(full.admin, "0089_automation_centre.sql")
        check("the migration applies again to the rolled-back database", again == ["0089_automation_centre.sql"], again)
        check("... and the result is the same as a fresh one", snapshot(full.admin) == fullsnap)
        check("the rollback is safe to run twice", code(lambda: admin(full.admin, rollback)) is None and code(lambda: admin(full.admin, rollback)) is None)

    print("  (in both orders with the other rollbacks)")
    dialer = (ROOT / "docs" / "DIALER_SAFETY_ROLLBACK.sql").read_text(encoding="utf-8")
    deletion = (ROOT / "docs" / "CALL_DELETION_ROLLBACK.sql").read_text(encoding="utf-8")
    rollback = (ROOT / "docs" / "AUTOMATION_CENTRE_ROLLBACK.sql").read_text(encoding="utf-8")
    for label, order in (("automation, then dialer safety, then call deletion", (rollback, dialer, deletion)),
                         ("call deletion, then dialer safety, then automation", (deletion, dialer, rollback)),
                         ("dialer safety, then automation, then call deletion", (dialer, rollback, deletion))):
        with throwaway_database() as u:
            errs = [code(lambda s=s: admin(u.admin, s)) for s in order]
            check(f"{label}: all three run", errs == [None, None, None], errs)
            left = admin(u.admin, "SELECT count(*) FROM pg_class WHERE relname ~ '^pipeline_automation'")[0][0]
            check("  and the automation tables are gone, the others' tables too", left == 0
                  and admin(u.admin, "SELECT count(*) FROM pg_class WHERE relname IN ('call_cleanups', 'call_tombstones')")[0][0] == 0)


def apply_one(url: str, name: str) -> list[str]:
    """Applies one named migration the way dashboard/migrate.py does (as the owner role, in one transaction, with its row)."""
    path = ROOT / "dashboard" / "migrations" / name
    with psycopg.connect(url, autocommit=True) as conn:
        conn.execute("SET ROLE callvilo_owner")
        with conn.transaction():
            conn.execute(path.read_text(encoding="utf-8"))
            conn.execute("INSERT INTO schema_migrations (name, sha256) VALUES (%s, %s)", (path.name, migrator.checksum(path)))
    return [name]


def admin_cmd(cmd: str) -> int:
    import subprocess
    return subprocess.run(cmd, shell=True, capture_output=True).returncode


def main() -> int:
    print("Automation Centre S1: database foundation (migration 0089)")
    with throwaway_database() as urls:
        env = Env(urls)
        structure(env)
        security(env)
        integrity(env)
        transitions(env)
        stop_and_remove(env)
        episodes(env)
        permissions(env)
        legacy(env)
        missing_state(env)
        concurrency(env)
        nothing_is_wired(env)
        events_kept(env)
        event_immutability(env)
    migration_and_rollback(None)
    print()
    print("all checks passed" if not failures else f"{failures} CHECK(S) FAILED")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
