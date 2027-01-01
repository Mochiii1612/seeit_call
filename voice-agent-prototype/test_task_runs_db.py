"""task_runs (migrations/0085, Phase 2c-2 Stage A) in a real throwaway Postgres: the exact table, who may read and write it, how a
business sees only its own rows, which capabilities it may hold (a platform-only worker cannot be stored), what a sentence may contain,
that one attempt written twice is one row, how the 90-day prune draws its line, and that the rollback takes this table and nothing
else with it. Needs the laptop's Postgres (dev/compose.yaml); makes and drops its own database. Nothing paid, no network.

    python test_task_runs_db.py
"""

import re
import sys
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

from call_fakes import LOG  # noqa: E402,F401  (fake keys first)

import psycopg  # noqa: E402

from dashboard import task_runs  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from voice_agent import action_tracking  # noqa: E402

failures = 0
ROOT = Path(__file__).resolve().parent
COUNTER = [0]


# the test drops task_runs while call deletion (0086/0087) is still applied, on purpose: the rollback file refuses that order unless told
OVERRIDE = "SET callvilo.rollback_override = 'on';\n"


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:500]}" if detail != "" and not ok else ""))


def attempt(**over) -> dict:
    COUNTER[0] += 1
    now = datetime.now(timezone.utc)
    base = dict(capability_id="worker.dialer", subject_kind="outbound_call", subject_id=uuid.uuid4(), attempt_no=1, scheduled_for=now - timedelta(minutes=2),
                started_at=now - timedelta(seconds=2), finished_at=now - timedelta(seconds=1), duration_ms=1000, status="succeeded",
                error_category=None, result_summary="Vobiz accepted the call", error_detail=None, dedupe_key=f"try:{COUNTER[0]}")
    base.update(over)
    return base


COLS = ("workspace_id, capability_id, subject_kind, subject_id, attempt_no, scheduled_for, started_at, finished_at, duration_ms, status,"
        " error_category, result_summary, error_detail, dedupe_key")


def put(url: str, ws, **over) -> str | None:
    """Inserts one attempt as the role in `url`, inside workspace `ws` (None: no workspace set). None if taken, else the error's class."""
    row = attempt(**over)
    with psycopg.connect(url) as c:
        try:
            if ws is not None:
                c.execute("SELECT set_config('app.workspace_id', %s, true)", (str(ws),))
            c.execute(f"INSERT INTO task_runs ({COLS}) VALUES (%(ws)s, %(capability_id)s, %(subject_kind)s, %(subject_id)s, %(attempt_no)s,"
                      " %(scheduled_for)s, %(started_at)s, %(finished_at)s, %(duration_ms)s, %(status)s, %(error_category)s, %(result_summary)s,"
                      " %(error_detail)s, %(dedupe_key)s)", {**row, "ws": over.get("workspace_id", ws)})
            return None
        except psycopg.Error as exc:
            return type(exc).__name__


def count(url: str, ws, sql: str = "SELECT count(*) FROM task_runs", *args):
    with psycopg.connect(url) as c:
        if ws is not None:
            c.execute("SELECT set_config('app.workspace_id', %s, true)", (str(ws),))
        return c.execute(sql, args).fetchone()[0]


def refused(url: str, sql: str, *args) -> bool:
    with psycopg.connect(url) as c:
        try:
            c.execute(sql, args)
            return False
        except psycopg.Error:
            return True


def schema(urls) -> None:
    print("the table and its grants are exactly what was designed")
    with psycopg.connect(urls.admin) as c:
        cols = [r[0] for r in c.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'task_runs' ORDER BY ordinal_position").fetchall()]
        rls = c.execute("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = 'task_runs'").fetchone()
        pols = sorted(c.execute("SELECT policyname, cmd, coalesce(roles::text, '') FROM pg_policies WHERE tablename = 'task_runs'").fetchall())
        grants = sorted(c.execute("SELECT grantee, privilege_type FROM information_schema.role_table_grants WHERE table_name = 'task_runs'"
                                  " AND grantee <> 'callvilo_owner'").fetchall())
        fn = c.execute("SELECT prosecdef, proconfig::text, pronargs FROM pg_proc WHERE proname = 'prune_task_runs'").fetchone()
        fn_exec = {r: c.execute("SELECT has_function_privilege(%s, 'prune_task_runs()', 'EXECUTE')", (r,)).fetchone()[0]
                   for r in ("callvilo_dashboard", "callvilo_agent", "public")}
        privs = {r: {p: c.execute("SELECT has_table_privilege(%s, 'task_runs', %s)", (r, p)).fetchone()[0]
                     for p in ("SELECT", "INSERT", "UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")}
                 for r in ("callvilo_dashboard", "callvilo_agent", "public")}
    check("the columns: ids, capability, the subject's kind and id, which try, when due, when it ran, how it ended, two short sentences, a key",
          cols == ["id", "workspace_id", "capability_id", "subject_kind", "subject_id", "attempt_no", "scheduled_for", "started_at", "finished_at",
                   "duration_ms", "status", "error_category", "result_summary", "error_detail", "dedupe_key", "created_at"], cols)
    check("no column can hold a phone number, an address, an event id or a provider's message", not any(w in " ".join(cols) for w in ("phone", "number", "email", "event", "message", "body", "token")))
    check("row-level security is enabled AND forced", rls == (True, True), rls)
    # 0086 (call deletion) adds the owner role's one more right: to anonymise a deleted call's rows (the identifier goes), guarded by a trigger
    # that refuses any other change (test_call_deletion.py checks it). Nothing else about who may do what has changed.
    check("policies: a workspace reads and adds its own; the owner role (the prune and call-deletion functions') reads, deletes and anonymises, nothing else", pols == [
        ("task_runs_add", "INSERT", "{public}"), ("task_runs_owner_anonymise", "UPDATE", "{callvilo_owner}"), ("task_runs_owner_prune", "DELETE", "{callvilo_owner}"),
        ("task_runs_owner_read", "SELECT", "{callvilo_owner}"), ("task_runs_read", "SELECT", "{public}")], pols)
    check("grants: exactly INSERT and SELECT for the dashboard role, nothing for anyone else", grants == [("callvilo_dashboard", "INSERT"), ("callvilo_dashboard", "SELECT")], grants)
    check("the agent role has no privilege on it at all, and nor does PUBLIC", not any(privs["callvilo_agent"].values()) and not any(privs["public"].values()), privs)
    check("the dashboard role cannot update, delete, empty, reference or trigger it", not any(privs["callvilo_dashboard"][p] for p in ("UPDATE", "DELETE", "TRUNCATE", "REFERENCES", "TRIGGER")))
    check("prune_task_runs: SECURITY DEFINER, search path pinned to pg_catalog, takes no argument, the dashboard role only",
          fn[0] and "pg_catalog" in (fn[1] or "") and fn[2] == 0 and fn_exec == {"callvilo_dashboard": True, "callvilo_agent": False, "public": False}, (fn, fn_exec))
    with psycopg.connect(urls.admin) as c:
        body = c.execute("SELECT prosrc FROM pg_proc WHERE proname = 'prune_task_runs'").fetchone()[0]
    check("it names every object with its schema and deletes from task_runs only", "public.task_runs" in body and body.count("DELETE") == 1 and "interval '90 days'" in body)
    for role, url in (("dashboard", urls.dashboard), ("agent", urls.agent)):
        check(f"the {role} role: no UPDATE, DELETE or TRUNCATE (not even without a workspace set)", all(refused(url, sql) for sql in (
            "UPDATE task_runs SET status = 'failed'", "DELETE FROM task_runs", "TRUNCATE task_runs")))
    check("the agent role cannot read or write it", all(refused(urls.agent, sql) for sql in ("SELECT * FROM task_runs", "SELECT count(*) FROM task_runs")))


def capability_list(urls, a) -> None:
    print("\nonly tenant-relevant capabilities can be stored (a platform-only worker cannot)")
    with psycopg.connect(urls.admin) as c:
        definition = c.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname = 'task_runs_capability_allowed'").fetchone()[0]
    in_table = tuple(sorted(re.findall(r"'([a-z_.]+)'", definition)))
    check("the table's list and the recorder's are the same six, and each is a capability in the registry", in_table == tuple(sorted(task_runs.CAPABILITIES))
          and len(in_table) == 6 and task_runs.registry_check() == [], (in_table, task_runs.registry_check()))
    for cap in task_runs.CAPABILITIES:
        check(f"accepted: {cap}", put(urls.dashboard, a, capability_id=cap) is None)
    for cap in ("worker.wallet_check", "worker.loss_guard", "worker.numbers_watch", "worker.recordings_retention", "worker.agent_routing",
                "worker.agent_retention", "worker.agent_number_rent", "worker.notices", "worker.auto_release", "worker.pipeline", "agent.goals_refresh",
                "model.web_search", "postcall.call_record", "schedule.rent_reminders", "", "worker.dialer ", "WORKER.DIALER", "worker.dialer'; DROP TABLE task_runs; --"):
        check(f"refused: {cap!r}", put(urls.dashboard, a, capability_id=cap) == "CheckViolation")
    check("none of the platform-only workers of worker_state is allowed here", not ({"worker.loss_guard", "worker.wallet_check", "worker.numbers_watch",
                                                                                      "worker.recordings_retention", "worker.agent_routing"} & set(task_runs.CAPABILITIES)))


def constraints(urls, a) -> None:
    print("\nwhat a row may say")
    bad = {
        "an unknown subject kind": dict(subject_kind="phone_number"),
        "an unknown status": dict(status="running"),
        "an unknown category": dict(status="failed", error_category="oops"),
        "a success with a category": dict(error_category="refused"),
        "a failure without a category": dict(status="failed"),
        "a success with error text": dict(error_detail="x"),
        "attempt number 0": dict(attempt_no=0),
        "attempt number 101": dict(attempt_no=101),
        "a negative duration": dict(duration_ms=-1),
        "over an hour": dict(duration_ms=3_600_001),
        "finished before it started": dict(started_at=datetime.now(timezone.utc), finished_at=datetime.now(timezone.utc) - timedelta(hours=1)),
        "a key with a space": dict(dedupe_key="a b"),
        "a key with a quote": dict(dedupe_key="a'b"),
        "an empty key": dict(dedupe_key=""),
        "a key over 120 characters": dict(dedupe_key="k" * 121),
        "a summary over 200 characters": dict(result_summary="x" * 201),
        "an error over 500 characters": dict(status="failed", error_category="refused", error_detail="x" * 501),
        "a phone number in the summary": dict(result_summary="called 9876543210"),
        "an email address": dict(result_summary="mail me at a@b.example"),
        "an address": dict(result_summary="see https://x.example"),
        "a Bearer word": dict(result_summary="Bearer abc"),
        "a token word in the error": dict(status="failed", error_category="send_failed", error_detail="the TOKEN was refused"),
        "an api key word": dict(status="failed", error_category="send_failed", error_detail="bad api_key"),
        "a password word": dict(result_summary="password reset"),
        "an sk- key": dict(result_summary="sk-abc123"),
        "a secret word": dict(status="failed", error_category="refused", error_detail="Secret"),
    }
    for label, change in bad.items():
        check(f"refused: {label}", put(urls.dashboard, a, **change) is not None)
    for category in task_runs.CATEGORIES:
        check(f"accepted: a failed attempt, category {category}", put(urls.dashboard, a, status="failed", error_category=category, error_detail="refused by the provider") is None)
    for status in action_tracking.STATUSES[1:]:
        check(f"accepted: status {status} with a reason", put(urls.dashboard, a, status=status, error_category="timeout") is None)
    check("accepted: a six-digit number (a count, an HTTP code, a timing)", put(urls.dashboard, a, result_summary="HTTP 429 after 123456 ms") is None)
    check("accepted: no subject, no schedule, no attempt number (a read failure)", put(urls.dashboard, a, subject_kind="workspace", subject_id=None, attempt_no=None, scheduled_for=None,
                                                                                    status="failed", error_category="token_revoked", result_summary="Google refused access: the connection must be remade") is None)
    print("   the recorder's cleaning agrees with the table")
    nasty = ["called 9876543210", "mail a@b.example", "https://x.example", "Bearer abc", "the token", "API-KEY", "api key", "sk-123", "secret", "password", "ok  fine\n\ttext"]
    for text in nasty:
        cleaned = action_tracking.clean(text, 200)
        check(f"clean({text[:22]!r}) is empty or something the table takes", cleaned == "" or put(urls.dashboard, a, result_summary=cleaned) is None, cleaned)
    check("a long number, an @, ://, a secret word are removed whole, not half-hidden", all(action_tracking.clean(t, 200) == "" for t in nasty[:10]))
    run = task_runs.TaskRun.build(a, "worker.dialer", "failed", 1.7e9, 5, "outbound_call", category="refused", summary="mail a@b.example", detail="Bearer x", key="k:1")
    check("TaskRun.build cleans both sentences", run.result_summary == "" and run.error_detail == "" and task_runs.valid(run))


def dedupe_and_tenants(urls, a, b) -> None:
    print("\none attempt written twice is one row")
    key = "try:dup:1"
    check("the first write is taken", put(urls.dashboard, a, dedupe_key=key) is None)
    check("the same workspace, capability and key: refused by the table (the recorder writes ON CONFLICT DO NOTHING)", put(urls.dashboard, a, dedupe_key=key) == "UniqueViolation")
    with psycopg.connect(urls.dashboard) as c:
        c.execute("SELECT set_config('app.workspace_id', %s, true)", (str(a),))
        n = c.execute(task_runs.INSERT.replace("%(ws)s", "%(ws)s"), dict(ws=a, cap="worker.dialer", kind="outbound_call", subject=None, attempt=1, due=None,
                                                                          started=datetime.now(timezone.utc), finished=datetime.now(timezone.utc), ms=1, status="succeeded",
                                                                          category=None, summary="x", detail=None, key=key)).rowcount
    check("with ON CONFLICT DO NOTHING (the recorder's statement): no error, no new row", n == 0)
    check("another capability may use the same key", put(urls.dashboard, a, dedupe_key=key, capability_id="worker.google_calendar") is None)
    check("another workspace may use the same key", put(urls.dashboard, b, dedupe_key=key) is None)

    print("\ntenant isolation")
    only_a = count(urls.dashboard, a)
    only_b = count(urls.dashboard, b)
    total = count(urls.admin, None)
    check("a business sees its own rows and not the other's: the two add up to the whole, neither is empty", only_a > 0 and only_b == 1 and only_a + only_b == total, (only_a, only_b, total))
    with psycopg.connect(urls.dashboard) as c:
        c.execute("SELECT set_config('app.workspace_id', %s, true)", (str(a),))
        others = c.execute("SELECT count(*) FROM task_runs WHERE workspace_id <> %s", (a,)).fetchone()[0]
    check("a query for the other workspace's rows from inside this one finds nothing", others == 0)
    check("no workspace set: no rows", count(urls.dashboard, None) == 0)
    check("a workspace that does not exist: no rows", count(urls.dashboard, "00000000-0000-0000-0000-000000000000") == 0)
    with psycopg.connect(urls.dashboard) as c:
        try:
            c.execute("SELECT set_config('app.workspace_id', 'garbage', true)")
            garbage = c.execute("SELECT count(*) FROM task_runs").fetchone()[0]
        except psycopg.Error:
            garbage = 0
    check("a garbage workspace setting: no rows (or an error)", garbage == 0)
    check("a business cannot write a row for another: A's session inserting for B is refused", put(urls.dashboard, a, workspace_id=b) == "InsufficientPrivilege")
    check("with no workspace set nothing can be written", put(urls.dashboard, None, workspace_id=a) == "InsufficientPrivilege")
    check("a workspace id that does not exist is refused too (foreign key)", put(urls.admin, None, workspace_id=uuid.uuid4()) == "ForeignKeyViolation")


def retention(urls, a, b) -> None:
    print("\nretention: 90 days, in every workspace, and nothing else")
    with psycopg.connect(urls.admin, autocommit=True) as c:
        c.execute("DELETE FROM task_runs")
        c.execute("INSERT INTO notices_sent (key, sent_at) VALUES ('keep-me', now())")
        c.execute("INSERT INTO worker_state (process, worker_id, step, every_s, last_pass_at) VALUES ('dashboard', 'worker.dialer', '', 30, now())")
    ages = {"just now": timedelta(0), "89 days 23 hours": timedelta(days=89, hours=23), "90 days 1 minute": timedelta(days=90, minutes=1),
            "91 days": timedelta(days=91), "200 days": timedelta(days=200)}
    for ws in (a, b):
        for label, age in ages.items():
            when = datetime.now(timezone.utc) - age
            assert put(urls.dashboard, ws, dedupe_key=f"age:{label.replace(' ', '_')}", started_at=when - timedelta(seconds=1), finished_at=when) is None
    with psycopg.connect(urls.dashboard, autocommit=True) as c:
        gone = c.execute("SELECT prune_task_runs()").fetchone()[0]
    with psycopg.connect(urls.admin) as c:
        left = sorted(c.execute("SELECT dedupe_key, count(*) FROM task_runs GROUP BY 1 ORDER BY 1").fetchall())
        other = (c.execute("SELECT count(*) FROM notices_sent").fetchone()[0], c.execute("SELECT count(*) FROM worker_state").fetchone()[0])
    check("it deleted the rows finished more than 90 days ago, in both workspaces (3 ages x 2)", gone == 6, gone)
    check("it kept 'just now' and '89 days 23 hours' in both", left == [("age:89_days_23_hours", 2), ("age:just_now", 2)], left)
    check("and touched nothing else (notices, worker state)", other == (1, 1), other)
    with psycopg.connect(urls.dashboard, autocommit=True) as c:
        again = c.execute("SELECT prune_task_runs()").fetchone()[0]
    check("run again: nothing more", again == 0)
    check("it cannot be told to keep less: it takes no argument", refused(urls.dashboard, "SELECT prune_task_runs(1)"))
    check("the agent role cannot run it", refused(urls.agent, "SELECT prune_task_runs()"))
    check("nor can the dashboard role delete directly (only the function can)", refused(urls.dashboard, "DELETE FROM task_runs WHERE finished_at < now()"))
    with psycopg.connect(urls.admin, autocommit=True) as c:
        c.execute("DELETE FROM notices_sent WHERE key = 'keep-me'")
        c.execute("DELETE FROM worker_state")
        before = c.execute("SELECT count(*) FROM task_runs WHERE workspace_id = %s", (b,)).fetchone()[0]
        c.execute("DELETE FROM workspaces WHERE id = %s", (b,))
        after = c.execute("SELECT count(*) FROM task_runs WHERE workspace_id = %s", (b,)).fetchone()[0]
    check("deleting a workspace deletes its attempts with it", before > 0 and after == 0, (before, after))


def rollback(urls, a) -> None:
    print("\nrollback of 0085 alone: 0083, 0084, Phase 1 and Phase 2b stay")
    with psycopg.connect(urls.admin, autocommit=True) as c:
        c.execute("INSERT INTO worker_state (process, worker_id, step, every_s, last_pass_at, passes) VALUES ('dashboard', 'worker.dialer', '', 30, now(), 7)")
        c.execute("INSERT INTO agent_instances (instance_id, started_at) VALUES (gen_random_uuid(), now())")
        names = "('worker_beat', 'worker_health', 'worker_status', 'runtime_heartbeat', 'runtime_stopped', 'runtime_config_ok', 'runtime_instances', 'runtime_platform')"
        def snapshot():
            return (dict(c.execute(f"SELECT proname, md5(pg_get_functiondef(oid)) FROM pg_proc WHERE proname IN {names}").fetchall()),
                    {t: c.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("worker_state", "agent_instances", "agent_serving", "action_runs")},
                    c.execute("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = 'worker_state'").fetchone(),
                    c.execute("SELECT count(*) FROM pg_policies WHERE tablename IN ('worker_state', 'agent_instances', 'agent_serving', 'action_runs')").fetchone()[0])
        before = snapshot()
        put(urls.dashboard, a)
        c.execute(OVERRIDE + (ROOT / "docs" / "TASK_RUNS_ROLLBACK.sql").read_text(encoding="utf-8"))
        gone = c.execute("SELECT to_regclass('task_runs'), (SELECT count(*) FROM pg_proc WHERE proname = 'prune_task_runs')").fetchone()
        after = snapshot()
        c.execute(OVERRIDE + (ROOT / "docs" / "TASK_RUNS_ROLLBACK.sql").read_text(encoding="utf-8"))   # IF EXISTS: twice is harmless
    check("the table and the function are gone", gone == (None, 0), gone)
    check("every function of 0083, 0084 and Phase 1 is byte for byte as it was", after[0] == before[0] and len(before[0]) == 8, (before[0].keys() ^ after[0].keys()))
    check("worker_state, agent_instances, agent_serving and action_runs keep their rows, their forced RLS and their policies", after[1:] == before[1:] and before[1]["worker_state"] == 1, (before[1:], after[1:]))
    check("the dashboard role can no longer insert or prune (nothing to write to)", put(urls.dashboard, a) is not None and refused(urls.dashboard, "SELECT prune_task_runs()"))
    with psycopg.connect(urls.admin, autocommit=True) as c:
        c.execute((ROOT / "dashboard" / "migrations" / "0085_task_runs.sql").read_text(encoding="utf-8"))
        back = c.execute("SELECT to_regclass('task_runs'), (SELECT count(*) FROM pg_proc WHERE proname = 'prune_task_runs')").fetchone()
    check("the migration applies again cleanly afterwards", back[0] is not None and back[1] == 1)
    check("and the table is as closed as before (grants, forced RLS)", count(urls.dashboard, a) == 0 and put(urls.dashboard, a) is None
          and all(refused(urls.agent, sql) for sql in ("SELECT * FROM task_runs", "INSERT INTO task_runs (workspace_id) VALUES (gen_random_uuid())")))


def main() -> None:
    with throwaway_database() as urls:
        with psycopg.connect(urls.admin, autocommit=True) as c:
            a = c.execute("INSERT INTO workspaces (name) VALUES ('a') RETURNING id").fetchone()[0]
            b = c.execute("INSERT INTO workspaces (name) VALUES ('b') RETURNING id").fetchone()[0]
        schema(urls)
        capability_list(urls, a)
        constraints(urls, a)
        dedupe_and_tenants(urls, a, b)
        retention(urls, a, b)
        rollback(urls, a)
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
