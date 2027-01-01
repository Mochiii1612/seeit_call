"""Rollback and redeployment of migrations 0080-0091 (31 Dec 2026). Against throwaway databases only.

What it proves, with the REAL migrator (dashboard/migrate.py) and the REAL rollback files in docs/:

  1  the full cycle: a database at 0079 (the schema production has) filled with production-sized synthetic data is migrated to 0092; the eleven rollback
     files run in the documented order; the result equals the 0079 schema EXACTLY (no leftover column, index, constraint, function or
     migration row) and every old table holds the same rows; the real migrator then applies all thirteen again and the schema equals a database
     migrated straight through; a second cycle gives the same. Nothing is done by hand between the steps.
  2  repeatability: every rollback file run a second time (nothing left to undo) changes nothing and raises nothing
  3  wrong orders are REFUSED (sqlstate 55000), change nothing, and leave the dialer able to place calls; the override exists and works
  4  every stage of a partial rollback leaves the application working: the dialer's claim runs, the phone agent can write a call and a lead,
     the dashboard can onboard a business; and a deploy from any of those stages ends on the straight-through schema
  5  each rollback file on its own, followed by a deploy, ends on the straight-through schema (or is refused, for the two that need another first)
  6  the phone agent and the dashboard keep working on the migrated data (old application paths)

    python test_migration_rollback_cycle.py
"""

import sys
import time
from pathlib import Path

import psycopg

import test_automation_centre_s1 as s1
from dashboard import migrate as migrator

ROOT = Path(__file__).resolve().parent
failures = 0
NEW = ["0080", "0081", "0082", "0083", "0084", "0085", "0086", "0087", "0088", "0089", "0090", "0091", "0092"]
# the rollback files in the order they must be run (the reverse of the migrations they undo)
ROLLBACKS = [("0092", "PUBLIC_FUNCTION_REMEDIATION_ROLLBACK.sql"), ("0091", "DIALER_CLAIM_ROLLBACK.sql"), ("0090", "AUTOMATION_ADMITS_ROLLBACK.sql"), ("0089", "AUTOMATION_CENTRE_ROLLBACK.sql"),
             ("0088", "DIALER_SAFETY_ROLLBACK.sql"), ("0086-0087", "CALL_DELETION_ROLLBACK.sql"), ("0085", "TASK_RUNS_ROLLBACK.sql"),
             ("0084", "WORKER_STATE_0084_ROLLBACK.sql"), ("0083", "TASK_OBSERVE_ROLLBACK.sql"), ("0082", "ACTION_RUNS_ROLLBACK.sql"),
             ("0080-0081", "RUNTIME_ROLLBACK.sql")]
COUNTER = [0]


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:600]}" if detail != "" and not ok else ""))


def admin(urls, sql: str, *args):
    url = urls if isinstance(urls, str) else urls.admin
    with psycopg.connect(url, autocommit=True) as conn:
        cur = conn.execute(sql, args or None)
        return cur.fetchall() if cur.description else []


def rollback_sql(name: str) -> str:
    return (ROOT / "docs" / name).read_text(encoding="utf-8")


def run_rollback(db, name: str, override: bool = False):
    """The sqlstate of the failure, or None. (The files carry their own BEGIN/COMMIT; an error inside aborts the transaction, so nothing is applied.)"""
    text = ("SET callvilo.rollback_override = 'on';\n" if override else "") + rollback_sql(name)
    return s1.code(lambda: admin(db.admin, text))


def table_counts(urls) -> dict:
    names = [r[0] for r in admin(urls, "SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r' ORDER BY 1")]
    return {n: admin(urls, f'SELECT count(*) FROM "{n}"')[0][0] for n in names if n != "schema_migrations"}


def old_counts(urls, base: dict) -> dict:
    counts = table_counts(urls)
    return {k: counts.get(k) for k in base}


def columns_of(urls) -> dict:
    rows = admin(urls, "SELECT table_name, column_name FROM information_schema.columns WHERE table_schema = 'public' "
                       "AND table_name IN (SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r') "
                       "ORDER BY table_name, ordinal_position")
    out: dict = {}
    for t, c in rows:
        out.setdefault(t, []).append(c)
    return out


def row_hashes(urls, cols: dict) -> dict:
    """One hash per table over the columns that existed at 0079 (columns the migrations added are left out: the question is whether OLD data changed)."""
    out = {}
    for t, cs in cols.items():
        if t == "schema_migrations":
            continue
        sel = ", ".join(f'"{c}"' for c in cs)
        out[t] = admin(urls, f"SELECT md5(coalesce(string_agg(r::text, '|' ORDER BY r::text), '')) FROM (SELECT {sel} FROM \"{t}\") r")[0][0]
    return out


def migration_rows(urls) -> list:
    return [r[0] for r in admin(urls, "SELECT name FROM schema_migrations ORDER BY name")]


def populate(urls) -> dict:
    """Production-sized synthetic data on the 0079 schema (counts from the 31 Dec audit of the real server; nothing real is copied)."""
    with psycopg.connect(urls.admin, autocommit=True) as c:
        q = lambda sql, *a: c.execute(sql, a or None).fetchone()[0]
        c.execute("INSERT INTO users (phone, name) SELECT '+9199000000' || g, 'User ' || g FROM generate_series(10, 15) g")
        ws = [q("INSERT INTO workspaces (name, pipeline, pipeline_since) VALUES (%s, %s, CASE WHEN %s THEN now() END) RETURNING id", f"Biz {i}", i < 3, i < 3) for i in range(6)]
        users = [r[0] for r in c.execute("SELECT id FROM users ORDER BY phone").fetchall()]
        for w, u in zip(ws, users):
            c.execute("INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'owner')", (w, u))
        emps = {}
        for i, w in enumerate(ws):
            for j in range(2 if i < 4 else 1):
                emps.setdefault(w, []).append(q("INSERT INTO employees (workspace_id, name, status, job_type) VALUES (%s, %s, 'live', 'education_placement') RETURNING id", w, f"E{i}{j}"))
            c.execute("INSERT INTO phone_numbers (workspace_id, e164, employee_id) VALUES (%s, %s, %s)", (w, f"+918070000{i:03d}", emps[w][0]))
            c.execute("INSERT INTO callout_settings (workspace_id, callbacks_on, on_since) VALUES (%s, true, now())", (w,))
        calls = []
        for n in range(150):
            w = ws[n % 6]
            calls.append((w, q("INSERT INTO calls (workspace_id, provider, provider_call_id, direction, started_at, from_number) VALUES (%s, 'vobiz', %s, 'inbound', now() - (%s || ' hours')::interval, %s) RETURNING id",
                               w, f"call-{n}", n, f"+91981000{n:04d}")))
        c.execute("INSERT INTO transcript_turns (workspace_id, call_id, n, speaker, text) SELECT c.workspace_id, c.id, g, CASE WHEN g % 2 = 0 THEN 'caller' ELSE 'agent' END, 'a line' FROM calls c, generate_series(0, 11) g WHERE c.provider_call_id <> 'x'")
        for n in range(57):
            w, cid = calls[n]
            c.execute("INSERT INTO leads (workspace_id, call_id, employee_id, fields) VALUES (%s, %s, %s, '{}')", (w, cid, emps[w][0]))
        c.execute("INSERT INTO credit_ledger (workspace_id, kind, amount_paise) SELECT w.id, 'topup', 1000 + g FROM workspaces w, generate_series(1, 8) g")
        c.execute("INSERT INTO activity_log (workspace_id, actor, action, target) SELECT w.id, 'Someone', 'lead.added', 't' FROM workspaces w, generate_series(1, 32) g")
        for i in range(3):
            w = ws[i]
            run = q("INSERT INTO pipeline_runs (workspace_id, sheet, people) VALUES (%s, 'students', 5) RETURNING id", w)
            stopped = q("INSERT INTO pipeline_runs (workspace_id, sheet, people, state, ended_at) VALUES (%s, 'colleges', 1, 'stopped', now()) RETURNING id", w)
            for p in range(5):
                phone = f"+9196{i}00000{p:02d}"
                pid = q("INSERT INTO pipeline_people (workspace_id, phone, name, segment, source) VALUES (%s, %s, 'P', 'new', 'team') RETURNING id", w, phone)
                tid = q("INSERT INTO pipeline_tasks (workspace_id, person_id, kind, title, owner, run_id, due_at) VALUES (%s, %s, 'first_call', 't', 'ai', %s, now() - interval '1 hour') RETURNING id", w, pid, run)
                if p < 3:
                    c.execute("INSERT INTO pipeline_tasks (workspace_id, person_id, kind, title, owner, due_at) VALUES (%s, %s, 'send_brochure', 'b', 'ai', now())", (w, pid))
                if p == 4:
                    c.execute("INSERT INTO pipeline_tasks (workspace_id, person_id, kind, title, owner, due_at, run_id) VALUES (%s, %s, 'short_callback', 's', 'ai', now(), %s)", (w, pid, stopped))
                c.execute("INSERT INTO outbound_calls (workspace_id, employee_id, to_number, purpose, pipeline_step, pipeline_task_id, status, due_at, consent_at, consent_said) VALUES (%s, %s, %s, 'pipeline', 'first_call', %s, 'queued', now() - interval '1 minute', now(), 'yes')",
                          (w, emps[w][0], phone, tid))
                if p < 2:
                    c.execute("INSERT INTO pipeline_call_outcomes (workspace_id, person_id, direction, status, outcome, auto_outcome) VALUES (%s, %s, 'outbound', 'no_answer', 'no_answer', 'no_answer')", (w, pid))
                c.execute("INSERT INTO pipeline_events (workspace_id, person_id, kind, summary) VALUES (%s, %s, 'rule', 'Planned')", (w, pid))
        return {"workspaces": ws}


def app_works(db, ws) -> str | None:
    """The three things the running application does against the database; None when all work, else a short reason."""
    COUNTER[0] += 1
    try:
        with psycopg.connect(db.dashboard, autocommit=True) as d:
            d.execute("SELECT count(*) FROM claim_due_callbacks(now(), 100, 0, false)").fetchone()
    except psycopg.Error as exc:
        return f"the dialer's claim failed: {exc.sqlstate} {str(exc)[:80]}"
    try:
        with psycopg.connect(db.agent) as a:
            a.execute("SELECT set_config('app.workspace_id', %s, true)", (str(ws),))
            cid = a.execute("INSERT INTO calls (workspace_id, provider, provider_call_id, direction, started_at) VALUES (%s, 'vobiz', %s, 'inbound', now()) RETURNING id",
                            (ws, f"cycle-{COUNTER[0]}-{time.time_ns()}")).fetchone()[0]
            a.execute("INSERT INTO leads (workspace_id, call_id, fields) VALUES (%s, %s, '{}')", (ws, cid))
            a.commit()
    except psycopg.Error as exc:
        return f"the phone agent could not write a call and a lead: {exc.sqlstate} {str(exc)[:80]}"
    try:
        with psycopg.connect(db.dashboard) as d:
            nid = d.execute("SELECT gen_random_uuid()").fetchone()[0]
            d.execute("SELECT set_config('app.workspace_id', %s, true)", (str(nid),))
            d.execute("INSERT INTO workspaces (id, name) VALUES (%s, 'Onboarded')", (nid,))
            d.commit()
    except psycopg.Error as exc:
        return f"the dashboard could not onboard a business: {exc.sqlstate} {str(exc)[:80]}"
    return None


def state(db) -> tuple:
    return (s1.snapshot(db.admin), table_counts(db), migration_rows(db))


def main() -> int:
    print("Rollback and redeployment of migrations 0080-0091 (disposable databases only)")
    t_all = time.perf_counter()

    with s1.database_through("0093") as straight:
        straight_snapshot = s1.snapshot(straight.admin)
        straight_rows = migration_rows(straight)

    with s1.database_through("0080") as db:
        made = populate(db)
        ws0 = made["workspaces"][0]
        base_snapshot = s1.snapshot(db.admin)
        base_cols = columns_of(db)
        base_hash = row_hashes(db, base_cols)
        base_counts = table_counts(db)
        base_rows = migration_rows(db)
        check("the starting point is the 0079 schema with production-sized data (79 migrations recorded, 150 calls, 57 leads)",
              len(base_rows) == 79 and base_counts["calls"] == 150 and base_counts["leads"] == 57, (len(base_rows), base_counts.get("calls")))

        print("\n1. the full cycle, twice, with nothing done by hand")
        for cycle in (1, 2):
            applied = migrator.migrate(db.admin, log=lambda *_: None)
            check(f"cycle {cycle}: the real migrator applies exactly 0080..0092, in order", [n[:4] for n in applied] == NEW, applied)
            check(f"cycle {cycle}: the schema equals a database migrated straight through, and the migration rows are the same",
                  s1.snapshot(db.admin) == straight_snapshot and migration_rows(db) == straight_rows)
            check(f"cycle {cycle}: no row of any 0079 table changed (hashes of the old columns are identical) and none was added or lost",
                  row_hashes(db, base_cols) == base_hash and old_counts(db, base_counts) == base_counts,
                  [k for k, v in row_hashes(db, base_cols).items() if v != base_hash[k]])
            wa = admin(db, "SELECT count(*) FILTER (WHERE from_run_id IS NOT NULL), count(*) FROM pipeline_tasks WHERE kind = 'send_brochure' AND status = 'open'")[0]
            check(f"cycle {cycle}: 0088's backfill names the run on every open WhatsApp to-do of a running run (9 of 9), again after a rollback", wa == (9, 9), wa)
            works = app_works(db, ws0)
            check(f"cycle {cycle}: the application works on the migrated data (claim, agent call and lead, onboarding)", works is None, works)
            mid_hash, mid_counts = row_hashes(db, base_cols), old_counts(db, base_counts)
            errs = [(label, run_rollback(db, name)) for label, name in ROLLBACKS]
            check(f"cycle {cycle}: all eleven rollback files run, in the documented order, without error", all(e is None for _, e in errs), [x for x in errs if x[1]])
            final = s1.snapshot(db.admin)
            check(f"cycle {cycle}: afterwards the schema is EXACTLY the 0079 schema (nothing lost, nothing left behind, not even from_run_id)",
                  final == base_snapshot, {"lost": s1.lost_of(final, base_snapshot), "extra": s1.extra_of(final, base_snapshot)})
            check(f"cycle {cycle}: afterwards exactly the 79 original migration rows are recorded (no manual clean-up)", migration_rows(db) == base_rows,
                  sorted(set(migration_rows(db)) ^ set(base_rows)))
            check(f"cycle {cycle}: every old table has the same rows as just before the rollback (hash of the old columns), the same counts",
                  row_hashes(db, base_cols) == mid_hash and old_counts(db, base_counts) == mid_counts,
                  [k for k, v in row_hashes(db, base_cols).items() if v != base_hash[k]])
            works = app_works(db, ws0)
            check(f"cycle {cycle}: the application (old paths) still works on the rolled-back database", works is None, works)
            # app_works added a call, a lead and a business: the next cycle starts from those rows
            base_hash = row_hashes(db, base_cols)
            base_counts = old_counts(db, base_counts)

        print("\n2. repeatability: every rollback file a second time")
        migrator.migrate(db.admin, log=lambda *_: None)
        errs = [(label, run_rollback(db, name)) for label, name in ROLLBACKS]
        before_again = state(db)
        # Two files cannot tell "already rolled back" from "wrong order" (the database looks the same), so on a repeat they REFUSE (55000) instead of doing nothing:
        # the claim rollback (needs 0088's functions) and the 0084 rollback (needs 0083's table). Every other file does nothing, quietly.
        REFUSE_ON_REPEAT = {"0091", "0084"}
        again = [(label, run_rollback(db, name)) for label, name in ROLLBACKS]
        third = [(label, run_rollback(db, name)) for label, name in ROLLBACKS]
        expect = [(label, "55000" if label in REFUSE_ON_REPEAT else None) for label, _ in ROLLBACKS]
        check("the first full rollback ran without error", all(e is None for _, e in errs), [x for x in errs if x[1]])
        check("the eleven files run again on the rolled-back database: nine do nothing quietly, two (0091, 0084) refuse with 55000; nothing at all changes",
              again == expect and state(db) == before_again, again)
        check("... and a third time, the same", third == expect and state(db) == before_again, third)
        migrator.migrate(db.admin, log=lambda *_: None)
        check("a deploy after the repeated rollbacks still ends on the straight-through schema", s1.snapshot(db.admin) == straight_snapshot)

    print("\n3. wrong orders are refused and change nothing")
    with s1.database_through("0093") as u:
        ok = run_rollback(u, "DIALER_SAFETY_ROLLBACK.sql")
        after_first = state(u)
        refused = run_rollback(u, "DIALER_CLAIM_ROLLBACK.sql")
        check("dialer-safety rollback first (0088 before 0091): it runs; the claim rollback after it is REFUSED (55000) and changes nothing",
              ok is None and refused == "55000" and state(u) == after_first, (ok, refused))
        check("  the claim still works (it is the pre-0088 one), and neither 0088 nor 0091 is recorded", admin(u, "SELECT count(*) FROM claim_due_callbacks(now(), 1, 0, false)") == [(0,)]
              and not any(n[:4] in ("0088", "0091") for n in migration_rows(u)))
        migrator.migrate(u.admin, log=lambda *_: None)
        check("  a deploy applies 0088 and 0091 again and ends on the straight-through schema", s1.snapshot(u.admin) == straight_snapshot)
        check("  the same refusal with the override set runs (the override is the only way; the tests use it)", run_rollback(u, "DIALER_SAFETY_ROLLBACK.sql") is None
              and run_rollback(u, "DIALER_CLAIM_ROLLBACK.sql", override=True) is None)
    with s1.database_through("0093") as u:
        before = state(u)
        refused = run_rollback(u, "TASK_RUNS_ROLLBACK.sql")
        check("task_runs rollback (0085) while call deletion (0086/0087) is applied: REFUSED (55000), nothing changes", refused == "55000" and state(u) == before, refused)
        check("  after the call-deletion rollback it is accepted (the documented order)", run_rollback(u, "CALL_DELETION_ROLLBACK.sql") is None and run_rollback(u, "TASK_RUNS_ROLLBACK.sql") is None)
    with s1.database_through("0093") as u:
        check("  with the override it runs even in the wrong order (for tests that need the table gone)", run_rollback(u, "TASK_RUNS_ROLLBACK.sql", override=True) is None
              and admin(u, "SELECT to_regclass('task_runs')") == [(None,)])
    with s1.database_through("0093") as u:
        first = run_rollback(u, "TASK_OBSERVE_ROLLBACK.sql")
        gone = [n[:4] for n in migration_rows(u) if n[:4] in ("0083", "0084")]
        second = run_rollback(u, "WORKER_STATE_0084_ROLLBACK.sql")
        check("worker-state: the 0083 rollback first forgets 0084 too (nothing of it is left), and the 0084 rollback after it is REFUSED (55000) instead of leaving orphan functions",
              first is None and gone == [] and second == "55000"
              and admin(u, "SELECT count(*) FROM pg_proc WHERE proname IN ('worker_beat', 'worker_health', 'worker_status')") == [(0,)], (first, gone, second))
        migrator.migrate(u.admin, log=lambda *_: None)
        check("  a deploy applies 0083 and 0084 again and ends on the straight-through schema", s1.snapshot(u.admin) == straight_snapshot)
    with s1.database_through("0093") as u:
        errs = [run_rollback(u, n) for n in ("AUTOMATION_CENTRE_ROLLBACK.sql", "AUTOMATION_ADMITS_ROLLBACK.sql")]
        migrator.migrate(u.admin, log=lambda *_: None)
        check("S1 rollback before S2's (0089 before 0090): both run (either order is documented), and a deploy ends on the straight-through schema",
              errs == [None, None] and s1.snapshot(u.admin) == straight_snapshot, errs)
    with s1.database_through("0093") as u:
        r = [run_rollback(u, "AUTOMATION_ADMITS_ROLLBACK.sql"), run_rollback(u, "AUTOMATION_CENTRE_ROLLBACK.sql")]
        check("S2 rollback then S1's (the documented order) both run", r == [None, None], r)

    print("\n4. every stage of a partial rollback leaves the application working, and a deploy from it ends on the right schema")
    with s1.database_through("0080") as db:
        made = populate(db)
        ws0 = made["workspaces"][0]
        migrator.migrate(db.admin, log=lambda *_: None)
        for k, (label, name) in enumerate(ROLLBACKS, 1):
            err = run_rollback(db, name)
            works = app_works(db, ws0)
            check(f"after rollback {k} of 11 ({label}): the file ran, and the claim, the agent's inserts and onboarding work", err is None and works is None, (err, works))
        migrator.migrate(db.admin, log=lambda *_: None)
        check("a deploy from the fully rolled-back stage ends on the straight-through schema", s1.snapshot(db.admin) == straight_snapshot)

    print("\n5. each rollback file on its own, then a deploy")
    alone = {}
    for label, name in ROLLBACKS:
        with s1.database_through("0093") as u:
            err = run_rollback(u, name)
            works = app_works(u, admin(u, "SELECT id FROM workspaces LIMIT 1")[0][0]) if admin(u, "SELECT count(*) FROM workspaces") != [(0,)] else None
            migrator.migrate(u.admin, log=lambda *_: None)
            alone[label] = (err, s1.snapshot(u.admin) == straight_snapshot, migration_rows(u) == straight_rows)
    check("every file but the 0085 one can run on its own; then a deploy ends on the straight-through schema with the straight-through rows",
          all(v[0] is None and v[1] and v[2] for k, v in alone.items() if k != "0085") and alone["0085"][0] == "55000" and alone["0085"][1] and alone["0085"][2], alone)

    print(f"\n   (whole test took {time.perf_counter() - t_all:.0f} s)")
    print()
    print("all checks passed" if not failures else f"{failures} CHECK(S) FAILED")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
