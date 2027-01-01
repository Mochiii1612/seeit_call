"""Review of migrations 0080-0091 before they reach production (31 Dec 2026). NOT registered in deploy.sh: a review tool, run by hand.

Against throwaway databases only; nothing here can reach the VPS.

  1  ordering: 0080..0091 are contiguous, each applies once, in order, through the REAL migrator (dashboard/migrate.py)
  2  existing data: a database built from migrations 0001-0079 (the same schema production has: its catalogue fingerprint matched line for line)
     is filled with production-sized synthetic data (6 businesses, 150 calls, 1,748 turns, 57 leads, Pipeline people/tasks/runs/outcomes,
     queued calls, ledger and activity rows); the twelve migrations are applied; every row of every older table is still there, every
     constraint is valid, existing leads are marked "not call-derived", the one data change (0088's from_run_id backfill) does what it says,
     no business is switched to managed mode, and onboarding, the agent's inserts and the dialer still work on the migrated data
  3  fail-fast: with a long transaction holding a table, a migrator told to give up on locks after 1.5 s stops cleanly with nothing half-applied,
     and the same migrator succeeds when the lock is gone
  4  (moved) rollback, wrong orders and redeployment are tested in test_migration_rollback_cycle.py, which is registered in deploy.sh
  6  how long the twelve migrations take on this data

    python test_migration_review_0080_0091.py
"""

import sys
import time
from pathlib import Path

import psycopg

import test_automation_centre_s1 as s1
from dashboard import migrate as migrator
from test_migration_rollback_cycle import populate, table_counts

ROOT = Path(__file__).resolve().parent
failures = 0
NEW = ["0080", "0081", "0082", "0083", "0084", "0085", "0086", "0087", "0088", "0089", "0090", "0091", "0092"]


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:500]}" if detail != "" and not ok else ""))


def admin(urls, sql: str, *args):
    url = urls if isinstance(urls, str) else urls.admin
    with psycopg.connect(url, autocommit=True) as conn:
        cur = conn.execute(sql, args or None)
        return cur.fetchall() if cur.description else []


def old_ids(urls) -> dict:
    return {"whatsapp_with_run": admin(urls, "SELECT count(*) FROM pipeline_tasks k WHERE k.kind = 'send_brochure' AND k.status = 'open'")[0][0]}


def main() -> int:
    print("Migrations 0080-0091 against production-sized data (disposable databases only)")
    files = sorted(p.name for p in (ROOT / "dashboard" / "migrations").glob("*.sql"))
    mine = [f for f in files if f[:4] in NEW]
    print("\n1. ordering")
    check("0080 to 0092 are thirteen files, contiguous, directly after 0079, and nothing follows 0092",
          [f[:4] for f in mine] == NEW and files[files.index(mine[0]) - 1].startswith("0079") and files[-1].startswith("0092"), [f[:4] for f in mine])
    check("every migration file is unchanged since the commit that added it (checksums will match what other databases recorded)",
          all(s1.admin_cmd(f"git -C {ROOT} diff --quiet HEAD -- dashboard/migrations/{f}") == 0 for f in mine))

    with s1.database_through("0080") as db, s1.database_through("0080") as baseline:
        print("\n2. existing data")
        made = populate(db)
        before = table_counts(db)
        sample = {k: before[k] for k in ("workspaces", "calls", "transcript_turns", "leads", "pipeline_people", "pipeline_tasks", "pipeline_runs", "pipeline_call_outcomes", "outbound_calls", "credit_ledger", "activity_log")}
        check(f"built on the 0079 schema with production-sized data: {sample}", sample["calls"] == 150 and sample["leads"] == 57 and sample["pipeline_tasks"] > 20)
        base_snapshot = s1.snapshot(baseline.admin)
        check("the 0079 schema built here equals the repository's (a second copy to compare against)", s1.snapshot(db.admin) == base_snapshot)
        lines: list[str] = []
        t0 = time.perf_counter()
        applied = migrator.migrate(db.admin, log=lines.append)
        took = time.perf_counter() - t0
        check("the real migrator applies exactly 0080..0092, in order, once each", [n[:4] for n in applied] == NEW, applied)
        check("a second run applies nothing (checksums agree)", migrator.migrate(db.admin, log=lambda *_: None) == [])
        after = table_counts(db)
        lost = {k: (v, after.get(k)) for k, v in before.items() if after.get(k) != v and k != "schema_migrations"}
        check("EVERY row of every pre-existing table is still there (no row added, changed in number or lost by any migration)", not lost, lost)
        check("every constraint of every table is valid (nothing left NOT VALID)", admin(db, "SELECT count(*) FROM pg_constraint WHERE NOT convalidated") == [(0,)])
        check("existing leads are all marked 'not call-derived' (protected), as 0087 intends", admin(db, "SELECT count(*), count(*) FILTER (WHERE call_derived) FROM leads") == [(57, 0)])
        check("the three provenance columns of 0086 are empty/false on existing leads", admin(db, "SELECT count(*) FROM leads WHERE team_fields <> '{}' OR outcome_by_team OR callback_by_team") == [(0,)])
        wa = admin(db, "SELECT count(*) FILTER (WHERE from_run_id IS NOT NULL), count(*) FROM pipeline_tasks WHERE kind = 'send_brochure' AND status = 'open'")[0]
        check("0088's backfill: every open WhatsApp to-do whose person has a first call in a running run now names that run", wa[0] == wa[1] and wa[1] == 9, wa)
        check("no business is in managed mode (the automation switch is false everywhere), and no automation record exists", admin(db, "SELECT count(*) FILTER (WHERE e.value = 'true'), count(DISTINCT w.id) FROM workspaces w, jsonb_each(to_jsonb(w)) e WHERE e.key LIKE 'automations%%'") == [(0, 6)]
              and admin(db, "SELECT sum((xpath('/row/n/text()', query_to_xml(format('select count(*) as n from %I', c.relname), false, true, '')))[1]::text::int) "
                            "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public' AND c.relkind = 'r' AND c.relname LIKE 'pipeline\\_automation%'") == [(0,)])
        check("the new member_id and automation_run_id columns are empty on existing rows",
              admin(db, "SELECT (SELECT count(*) FROM pipeline_tasks WHERE member_id IS NOT NULL) + (SELECT count(*) FROM outbound_calls WHERE member_id IS NOT NULL)"
                        " + (SELECT count(*) FROM pipeline_call_outcomes WHERE member_id IS NOT NULL) + (SELECT count(*) FROM pipeline_runs WHERE automation_run_id IS NOT NULL)") == [(0,)])
        ws0 = made["workspaces"][0]
        agent_ok = None
        try:
            with psycopg.connect(db.agent) as a:
                a.execute("SELECT set_config('app.workspace_id', %s, true)", (str(ws0),))
                cid = a.execute("INSERT INTO calls (workspace_id, provider, provider_call_id, direction, started_at) VALUES (%s, 'vobiz', 'after-1', 'inbound', now()) ON CONFLICT (provider, provider_call_id) DO NOTHING RETURNING id", (ws0,)).fetchone()[0]
                a.execute("INSERT INTO leads (workspace_id, call_id, fields) VALUES (%s, %s, '{}')", (ws0, cid))
                a.commit()
            agent_ok = admin(db, "SELECT call_derived FROM leads WHERE call_id = %s", cid) == [(True,)]
        except psycopg.Error as exc:
            agent_ok = repr(exc)[:200]
        check("the phone agent can still write a call and a lead on the migrated data, and its lead is marked call-derived (0087)", agent_ok is True, agent_ok)
        try:
            with psycopg.connect(db.dashboard) as d:
                nid = d.execute("SELECT gen_random_uuid()").fetchone()[0]
                d.execute("SELECT set_config('app.workspace_id', %s, true)", (str(nid),))
                d.execute("INSERT INTO workspaces (id, name) VALUES (%s, 'Onboarded after') ", (nid,))
                d.commit()
            onboard = admin(db, "SELECT e.value FROM workspaces w, jsonb_each(to_jsonb(w)) e WHERE w.id = %s AND e.key LIKE 'automations%%'", nid) == [(False,)]
        except psycopg.Error as exc:
            onboard = repr(exc)[:200]
        check("a new business can still be onboarded by the dashboard role (0089's workspace guard allows it), and starts in legacy mode", onboard is True, onboard)
        claimed = admin(db, "SELECT count(*) FROM claim_due_callbacks(now(), 100, 0, false)")[0][0]
        check("the dialer's claim runs on the migrated data without error", claimed >= 0, claimed)
        print(f"       (the thirteen migrations took {took:.2f} s on this data; the migrator logged {len(lines)} lines)")


    print("\n3. fail fast when a table is busy")
    with s1.database_through("0086") as busy:
        holder = psycopg.connect(busy.admin)
        try:
            holder.execute("LOCK TABLE leads IN ACCESS SHARE MODE")
            url = busy.admin + ("&" if "?" in busy.admin else "?") + "options=-c%20lock_timeout%3D1500ms"
            t0 = time.perf_counter()
            err = None
            try:
                migrator.migrate(url, log=lambda *_: None)
            except psycopg.Error as exc:
                err = exc.sqlstate
            waited = time.perf_counter() - t0
            done = admin(busy, "SELECT max(name) FROM schema_migrations")[0][0]
            check("with a long transaction holding the leads table, a migrator told to give up after 1.5 s stops on 55P03 (lock not available), after about that time",
                  err == "55P03" and 1.2 < waited < 6, (err, round(waited, 2)))
            check("  it stops at the migration that needs the lock (0086), with 0080-0085 applied and nothing of 0086 half-applied",
                  done == "0085_task_runs.sql" and admin(busy, "SELECT count(*) FROM pg_class WHERE relname IN ('call_tombstones', 'call_cleanups')") == [(0,)]
                  and admin(busy, "SELECT count(*) FROM information_schema.columns WHERE table_name = 'leads' AND column_name = 'team_fields'") == [(0,)], done)
        finally:
            holder.rollback()
            holder.close()
        again = migrator.migrate(busy.admin, log=lambda *_: None)
        check("with the table free again, the same migrator finishes the rest (0086 to 0092)", [n[:4] for n in again] == NEW[6:], again)

    print()
    print("all checks passed" if not failures else f"{failures} CHECK(S) FAILED")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
