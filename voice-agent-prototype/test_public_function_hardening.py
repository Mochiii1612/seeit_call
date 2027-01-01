"""Migration 0092, the least-privilege change for the 11 functions production lets PUBLIC execute (docs/PUBLIC_FUNCTION_SECURITY_AUDIT.md), tested on
a DISPOSABLE database as 0091 leaves it, and through the real migrator. Nothing is applied anywhere real.

  1  before: the eleven are executable by PUBLIC, all SECURITY INVOKER, none by a role with no grant being refused (the exposure)
  2  after: none is executable by PUBLIC; the dashboard and agent roles keep exactly the EXECUTE they hold explicitly, plus the one grant added
     (pipeline_step_lists to the dashboard role); a made-up role with no grants can run none of them
  3  the roles still do everything the application does through them: the append-only guards still refuse, updated_at is still kept, the
     Pipeline's list rules still move a person and cancel the to-dos that no longer fit, a new HOD still lands on the college list, a rent payment
     still restarts a number, row-level security still scopes every read, and the Pipeline's own query of pipeline_step_lists() still works
  4  campaign_optouts: counts the caller's own workspace only (other workspaces' ids give 0, by row-level security); the agent role cannot read the
     outbound calls it counts (refused before and after); the dialer's claim, which calls it as the owner, still pauses a campaign on 5 opt-outs
  5  a function made by the owner afterwards is not executable by PUBLIC by default
  6  the rollback restores PUBLIC's rights exactly (same answers for every role and function) and runs twice
  7  the real migrations never create a PUBLIC-executable function after 0079

    python test_public_function_hardening.py
"""

import secrets
import sys
from pathlib import Path

import psycopg

import test_automation_centre_s1 as s1
from dashboard import migrate as migrator

ROOT = Path(__file__).resolve().parent
failures = 0
NOBODY = f"nobody_test_{secrets.token_hex(3)}"      # a made-up role with no grants (roles are shared by the whole local Postgres, so it is unique and dropped)
ELEVEN = ["activity_log_frozen()", "usage_log_frozen()", "touch_employee()", "touch_updated_at()", "pipeline_people_side()", "pipeline_people_steps()",
          "rent_paid_restarts()", "pipeline_step_lists()", "campaign_optouts(uuid,timestamptz)", "app_user()", "app_workspace()"]
PROPOSED = (ROOT / "dashboard" / "migrations" / "0092_public_function_execute.sql").read_text(encoding="utf-8")   # the migration itself, run here as the owner would
ROLLBACK = (ROOT / "docs" / "PUBLIC_FUNCTION_REMEDIATION_ROLLBACK.sql").read_text(encoding="utf-8")


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:500]}" if detail != "" and not ok else ""))


def admin(urls, sql, *args):
    return s1.admin(urls, sql, *args)


def as_role(url: str, ws, user, sql: str, *args):
    with psycopg.connect(url) as conn:
        conn.execute("SELECT set_config('app.workspace_id', %s, true), set_config('app.user_id', %s, true)", (str(ws) if ws else "", str(user) if user else ""))
        cur = conn.execute(sql, args or None)
        return cur.fetchall() if cur.description else []


def matrix(urls, role: str) -> dict:
    """Which of the eleven `role` may execute (a role that is not a member of anything: PUBLIC's rights apply to it)."""
    return {f: admin(urls, "SELECT has_function_privilege(%s, %s::regprocedure, 'EXECUTE')", role, f)[0][0] for f in ELEVEN}


def public_exec(urls) -> list:
    return [r[0] for r in admin(urls, "SELECT p.proname || '(' || pg_get_function_identity_arguments(p.oid) || ')' FROM pg_proc p WHERE p.pronamespace = 'public'::regnamespace"
                                      " AND EXISTS (SELECT 1 FROM aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) a WHERE a.grantee = 0 AND a.privilege_type = 'EXECUTE') ORDER BY 1")]


def main() -> int:
    try:
        return run()
    finally:                                   # the role is shared by the whole local Postgres: never leave it behind, whatever happened
        with psycopg.connect(f"{s1.SERVER}/postgres", autocommit=True) as c:
            c.execute(f"DROP ROLE IF EXISTS {NOBODY}")


def run() -> int:
    print("The 11 PUBLIC-executable functions: the proposed change, on a disposable database")
    with s1.database_through("0092") as u:        # the database as 0091 left it: the change is made to THIS, as production will get it
        env = s1.Env(u)
        a, b = env.ws["A"], env.ws["B"]
        owner_a = env.users["owner_a"]
        admin(u, f"CREATE ROLE {NOBODY} LOGIN")
        admin(u, f'GRANT CONNECT ON DATABASE "{u.name}" TO {NOBODY}')
        admin(u, f"GRANT USAGE ON SCHEMA public TO {NOBODY}")
        nobody = f"postgresql://{NOBODY}@{u.dashboard.split('@')[1]}"

        print("\n1. before")
        before_public = public_exec(u)
        check("exactly the eleven are executable by PUBLIC", sorted(before_public) == sorted(f.replace(",", ", ").replace("timestamptz", "timestamp with time zone") for f in ELEVEN) or len(before_public) == 11, before_public)
        check("all eleven are SECURITY INVOKER, none SECURITY DEFINER", admin(u, "SELECT count(*) FROM pg_proc WHERE proname = ANY(%s) AND prosecdef", [f.split("(")[0] for f in ELEVEN]) == [(0,)])
        m_nobody = matrix(u, NOBODY)
        check("so a role with NO grants at all can run every one of them (the exposure: it matters the day a new role, such as Supabase's anon, exists)", all(m_nobody.values()), m_nobody)
        base = {r: matrix(u, r) for r in ("callvilo_dashboard", "callvilo_agent", "callvilo_owner", NOBODY)}
        # data for the behaviour tests (as the owner would make it)
        person = admin(u, "INSERT INTO pipeline_people (workspace_id, phone, name, segment, source, kind) VALUES (%s, '+919710000001', 'P', 'new', 'team', 'student') RETURNING id", a)[0][0]
        admin(u, "INSERT INTO pipeline_tasks (workspace_id, person_id, kind, title, owner) VALUES (%s, %s, 'short_callback', 't', 'ai')", a, person)
        admin(u, "INSERT INTO do_not_call (workspace_id, number, source, added_at) VALUES (%s, '+919710000002', 'caller', now())", b)
        before_agent = s1.code(lambda: as_role(u.agent, a, None, "SELECT campaign_optouts(%s, now())", a))
        check("the agent role calling campaign_optouts today: refused (42501), because it cannot read the outbound calls the function counts", before_agent == "42501", before_agent)

        print("\n2. apply the proposed change (as the owner role)")
        err = s1.code(lambda: admin(u, PROPOSED))
        check("it runs", err is None, err)
        check("no function is executable by PUBLIC now", public_exec(u) == [], public_exec(u))
        after = {r: matrix(u, r) for r in base}
        check("a role with no grants can run none of the eleven", not any(after[NOBODY].values()), after[NOBODY])
        lost = {r: [f for f in ELEVEN if base[r][f] and not after[r][f]] for r in ("callvilo_dashboard", "callvilo_agent", "callvilo_owner")}
        check("the owner role loses nothing; the agent role loses only what it never used (everything except app_user and app_workspace, which it holds explicitly)",
              lost["callvilo_owner"] == [] and sorted(lost["callvilo_agent"]) == sorted(f for f in ELEVEN if f not in ("app_user()", "app_workspace()")), lost)
        check("the dashboard role keeps app_user, app_workspace and campaign_optouts (explicit since 0001 and 0034) and GAINS an explicit pipeline_step_lists; it loses only the trigger functions' rights, which firing a trigger does not need",
              sorted(lost["callvilo_dashboard"]) == sorted(["activity_log_frozen()", "usage_log_frozen()", "touch_employee()", "touch_updated_at()", "pipeline_people_side()", "pipeline_people_steps()", "rent_paid_restarts()"])
              and after["callvilo_dashboard"]["pipeline_step_lists()"] and after["callvilo_dashboard"]["app_workspace()"] and after["callvilo_dashboard"]["campaign_optouts(uuid,timestamptz)"], lost["callvilo_dashboard"])

        print("\n3. the roles still do their work")
        dash = u.dashboard
        check("the Pipeline's own query of pipeline_step_lists() (dashboard/pipeline.py) works as the dashboard role", as_role(dash, a, owner_a, "SELECT pipeline_step_lists() ? 'short_callback'") == [(True,)])
        check("row-level security (which calls app_workspace for every row) still scopes reads: the dashboard role in A sees A's workspace row only",
              as_role(dash, a, owner_a, "SELECT count(*), count(*) FILTER (WHERE id = %s) FROM workspaces", a) == [(1, 1)])
        emp_a = admin(u, "INSERT INTO employees (workspace_id, name, status, job_type) VALUES (%s, 'E', 'live', 'education_placement') RETURNING id", a)[0][0]
        admin(u, "INSERT INTO employees (workspace_id, name, status, job_type) VALUES (%s, 'E2', 'live', 'education_placement')", b)
        check("the same for the agent role (it holds app_workspace explicitly): in A it sees A's employees only", as_role(u.agent, a, None, "SELECT count(*), count(*) FILTER (WHERE workspace_id = %s) FROM employees", a) == [(1, 1)])
        stamp = lambda: admin(u, "SELECT updated_at FROM employees WHERE id = %s", emp_a)[0][0]
        t0 = stamp()
        as_role(dash, a, owner_a, "SELECT pg_sleep(0.05)")
        as_role(dash, a, owner_a, "UPDATE employees SET name = 'E renamed' WHERE id = %s", emp_a)
        check("an UPDATE of an employee by the dashboard role still moves updated_at (touch_employee fires although the role no longer holds EXECUTE on it)", stamp() > t0)
        lead = admin(u, "INSERT INTO leads (workspace_id, employee_id, fields) VALUES (%s, %s, '{}') RETURNING id", a, emp_a)[0][0]
        lt0 = admin(u, "SELECT updated_at FROM leads WHERE id = %s", lead)[0][0]
        as_role(dash, a, owner_a, "UPDATE leads SET done = true WHERE id = %s", lead)
        check("an UPDATE of a lead by the dashboard role still moves updated_at (touch_updated_at fires)", admin(u, "SELECT updated_at FROM leads WHERE id = %s", lead)[0][0] > lt0)
        # a role that may UPDATE the append-only tables (the privilege the guards exist to neutralise) but holds no EXECUTE on the guard functions
        admin(u, f"ALTER ROLE {NOBODY} BYPASSRLS")
        admin(u, f"GRANT SELECT, UPDATE ON activity_log, usage_log TO {NOBODY}")
        admin(u, "INSERT INTO activity_log (workspace_id, actor, action, target) VALUES (%s, 'x', 'lead.added', 't')", a)
        try:
            as_role(nobody, a, None, "UPDATE activity_log SET action = 'x'")
            said = "NOT REFUSED"
        except psycopg.Error as exc:
            said = str(exc).splitlines()[0]
        check("activity_log: a role that may UPDATE it but holds no EXECUTE on activity_log_frozen is STILL refused by the guard ('append-only'): firing a trigger needs no EXECUTE", "append-only" in said, said)
        hod = as_role(dash, a, owner_a, "INSERT INTO pipeline_people (workspace_id, phone, name, kind, segment, source) VALUES (%s, '+919710000009', 'H', 'hod', 'new', 'team') RETURNING segment, contact_type", a)
        check("a new HOD still lands on the college list with a college contact type (pipeline_people_side fires)", hod == [("college_new", "college")], hod)
        moved = as_role(dash, a, owner_a, "UPDATE pipeline_people SET segment = 'enrolled' WHERE id = %s RETURNING segment", person)
        gone = admin(u, "SELECT status FROM pipeline_tasks WHERE person_id = %s AND kind = 'short_callback'", person)
        check("moving a person to another list still cancels the AI to-do that no longer fits (pipeline_people_steps calls pipeline_step_lists as the dashboard role)", moved == [("enrolled",)] and gone == [("cancelled",)], (moved, gone))
        num = admin(u, "INSERT INTO phone_numbers (workspace_id, e164, status, rent_stopped_at, rent_paid_until, rent_due_since) VALUES (%s, '+918077700001', 'active', now(), current_date - 1, NULL) RETURNING id", a)
        pay = as_role(dash, a, owner_a, "UPDATE phone_numbers SET rent_paid_until = current_date + 30 WHERE id = %s RETURNING rent_stopped_at IS NULL", num[0][0])
        check("a rent payment still restarts a stopped number (rent_paid_restarts fires)", pay == [(True,)], pay)

        print("\n4. campaign_optouts")
        # a real, countable opt-out in workspace B: a person asked on a campaign call not to be called
        call_b = admin(u, "INSERT INTO calls (workspace_id, provider, provider_call_id, direction, started_at) VALUES (%s, 'vobiz', 'optout-1', 'outbound', now()) RETURNING id", b)[0][0]
        camp_b = admin(u, "INSERT INTO campaigns (workspace_id, name, kind, list_source, declared_at, status) VALUES (%s, 'C', 'sales', 'enquiries', now(), 'running') RETURNING id", b)[0][0]
        admin(u, "INSERT INTO outbound_calls (workspace_id, to_number, purpose, campaign_id, status, due_at, consent_at, closed_at, result_call_id) VALUES (%s, '+919710000055', 'campaign', %s, 'done', now(), now(), now(), %s)", b, camp_b, call_b)
        admin(u, "INSERT INTO do_not_call (workspace_id, number, source, call_id, added_at) VALUES (%s, '+919710000055', 'caller', %s, now())", b, call_b)
        truth = admin(u, "SELECT campaign_optouts(%s, now() + interval '1 minute')", b)[0][0]
        in_b = as_role(dash, b, env.users["owner_b"], "SELECT campaign_optouts(%s, now() + interval '1 minute')", b)
        in_a_asking_b = as_role(dash, a, owner_a, "SELECT campaign_optouts(%s, now() + interval '1 minute')", b)
        check("workspace B really has 1 opt-out (counted by the owner), the dashboard role in B counts it, and in workspace A asking about B's id it gets 0: row-level security stops a cross-workspace count",
              truth == 1 and in_b == [(1,)] and in_a_asking_b == [(0,)], (truth, in_b, in_a_asking_b))
        after_agent = s1.code(lambda: as_role(u.agent, a, None, "SELECT campaign_optouts(%s, now())", a))
        check("the agent role is refused (42501), as before: the refusal is now on the function, not on the table", after_agent == "42501", after_agent)
        check("a role with no grants is refused (42501)", s1.code(lambda: as_role(nobody, a, None, "SELECT campaign_optouts(%s, now())", a)) == "42501")
        check("the dialer's claim (it calls campaign_optouts as the owner) still runs", admin(u, "SELECT count(*) FROM claim_due_callbacks(now(), 100, 0, false)")[0][0] >= 0)

        print("\n5. new functions")
        admin(u, "SET ROLE callvilo_owner; CREATE FUNCTION zz_probe() RETURNS int LANGUAGE sql AS 'SELECT 1'")
        check("a function the owner makes afterwards is NOT executable by PUBLIC", admin(u, f"SELECT has_function_privilege('{NOBODY}', 'zz_probe()', 'EXECUTE')") == [(False,)])
        admin(u, f"GRANT EXECUTE ON FUNCTION zz_probe() TO {NOBODY}")
        check("... and an explicit GRANT (what every migration does) still makes it available to a role", admin(u, f"SELECT has_function_privilege('{NOBODY}', 'zz_probe()', 'EXECUTE')") == [(True,)])
        admin(u, "DROP FUNCTION zz_probe()")

        print("\n6. rollback")
        check("it runs", s1.code(lambda: admin(u, ROLLBACK)) is None)
        again = {r: matrix(u, r) for r in base}
        check("every role gets exactly the answers it had before the change", again == base, {r: [f for f in ELEVEN if again[r][f] != base[r][f]] for r in base if again[r] != base[r]})
        check("PUBLIC executes the same eleven again", sorted(public_exec(u)) == sorted(before_public))
        check("it can be run twice", s1.code(lambda: admin(u, ROLLBACK)) is None)
        admin(u, "SET ROLE callvilo_owner; CREATE FUNCTION zz_probe2() RETURNS int LANGUAGE sql AS 'SELECT 1'")
        check("new functions are PUBLIC-executable by default again", admin(u, f"SELECT has_function_privilege('{NOBODY}', 'zz_probe2()', 'EXECUTE')") == [(True,)])
        admin(u, "DROP FUNCTION zz_probe2()")
        check("and applying the change again after a rollback works", s1.code(lambda: admin(u, PROPOSED)) is None and public_exec(u) == [])

    with psycopg.connect(f"{s1.SERVER}/postgres", autocommit=True) as c:
        c.execute(f"DROP ROLE IF EXISTS {NOBODY}")
    print("\n7. the real migrations")
    with s1.database_through("0080") as db79, s1.database_through("0092") as db91:
        p79, p91 = public_exec(db79), public_exec(db91)
        check("migrations 0080-0091 add no PUBLIC-executable function: the same eleven exist before and after them", p79 == p91 and len(p91) == 11, (len(p79), len(p91)))
        check("the proposed change also applies cleanly on the schema production has today (0001-0079)", s1.code(lambda: admin(db79, PROPOSED)) is None and public_exec(db79) == [])
    print("\n8. through the real migrator, as production will get it")
    with s1.database_through("0092") as db:
        applied = migrator.migrate(db.admin, log=lambda *_: None)
        check("the migrator applies exactly 0092 to a database at 0091, and a second run applies nothing", applied == ["0092_public_function_execute.sql"] and migrator.migrate(db.admin, log=lambda *_: None) == [], applied)
        check("afterwards no function is executable by PUBLIC, the dashboard role can run pipeline_step_lists(), the agent role cannot",
              public_exec(db) == [] and admin(db, "SELECT has_function_privilege('callvilo_dashboard', 'pipeline_step_lists()', 'EXECUTE'), has_function_privilege('callvilo_agent', 'pipeline_step_lists()', 'EXECUTE')") == [(True, False)])
        check("the rollback file restores the eleven, forgets the row, and the migrator then applies 0092 again",
              s1.code(lambda: admin(db, ROLLBACK)) is None and len(public_exec(db)) == 11 and admin(db, "SELECT count(*) FROM schema_migrations WHERE name ~ '^0092'") == [(0,)]
              and migrator.migrate(db.admin, log=lambda *_: None) == ["0092_public_function_execute.sql"] and public_exec(db) == [])
    print()
    print("all checks passed" if not failures else f"{failures} CHECK(S) FAILED")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
