"""worker_state with more than one instance reporting the same worker (migrations/0084), in a real throwaway Postgres: the six
scenarios of the multi-instance investigation, random delivery orders, concurrent writers (the same and opposite row orders), the
conditional stop marker, a restart whose old process is still shutting down, and the migration's own rollback. Needs the laptop's
Postgres (dev/compose.yaml); makes and drops its own database. Nothing paid, no network.

An "instance" here is a batch as voice_agent/task_observe.py's Observer would send it right after one of its passes: ages, not clocks.

    python test_worker_state_instances.py
"""

import json
import random
import sys
import threading
import time
from pathlib import Path

from call_fakes import LOG  # noqa: E402,F401  (fake keys first)

import psycopg  # noqa: E402

from dashboard.testdb import throwaway_database  # noqa: E402

failures = 0
ROOT = Path(__file__).resolve().parent
W = "worker.dialer"
GAP = 0.3   # seconds between events here; in life tens of seconds: only the order matters


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:500]}" if detail != "" and not ok else ""))


def row(pass_age=0.0, ok_age=0.0, fail_age=None, fails=0, err="", dp=1, df=0, every=30, worker=W, step="", dur=5):
    return {"worker": worker, "step": step, "every_s": every, "pass_age_s": pass_age, "ok_age_s": ok_age, "fail_age_s": fail_age,
            "consecutive_failures": fails, "d_passes": dp, "d_failures": df, "d_items": 0, "duration_ms": dur, "error_class": err}


def good(**kw):
    return row(**kw)


def bad(fails=3, err="ConnectionError", **kw):
    return row(ok_age=kw.pop("ok_age", None), fail_age=kw.pop("fail_age", kw.get("pass_age", 0.0)), fails=fails, err=err, df=1, **kw)


def stop_row(own_pass_age, worker=W, step=""):
    return {"worker": worker, "step": step, "stopped": True, "pass_age_s": own_pass_age}


class Db:
    def __init__(self, urls) -> None:
        self.urls = urls
        self.admin = psycopg.connect(urls.admin, autocommit=True)
        self.dash = psycopg.connect(urls.dashboard, autocommit=True)

    def beat(self, rows, who="dashboard") -> int:
        c = self.dash if who == "dashboard" else psycopg.connect(self.urls.agent, autocommit=True)
        try:
            return c.execute("SELECT worker_beat(%s::jsonb)", (json.dumps(rows),)).fetchone()[0]
        finally:
            if c is not self.dash:
                c.close()

    def reset(self) -> None:
        self.admin.execute("DELETE FROM worker_state")

    def health(self, worker=W, step="") -> str | None:
        r = self.admin.execute("SELECT worker_health(every_s, last_pass_at, last_ok_at, last_fail_at, consecutive_failures, stopped_at, first_seen_at, now())"
                               " FROM worker_state WHERE worker_id = %s AND step = %s", (worker, step)).fetchone()
        return r[0] if r else None

    def tenant(self, ws, worker=W) -> str | None:
        with psycopg.connect(self.urls.dashboard) as c:
            c.execute("SELECT set_config('app.workspace_id', %s, true)", (str(ws),))
            r = c.execute("SELECT state FROM worker_status() WHERE worker_id = %s", (worker,)).fetchone()
        return r[0] if r else None

    def fields(self, worker=W, step=""):
        return self.admin.execute("SELECT passes, failures, consecutive_failures, last_error_class, every_s, last_duration_ms,"
                                  " extract(epoch FROM now() - last_pass_at), extract(epoch FROM now() - last_ok_at)"
                                  " FROM worker_state WHERE worker_id = %s AND step = %s", (worker, step)).fetchone()

    def age(self, column: str, seconds: int, worker=W, step="") -> None:
        self.admin.execute(f"UPDATE worker_state SET {column} = now() - make_interval(secs => %s) WHERE worker_id = %s AND step = %s", (seconds, worker, step))


def scenarios(db: Db, ws) -> None:
    print("1 and 2: one instance succeeds while the other fails: the status does not follow whoever passed last")
    db.reset()
    seen, seen_tenant = [], []
    for i in range(6):
        db.beat([good()]);                       seen.append(db.health()); seen_tenant.append(db.tenant(ws)); time.sleep(GAP)
        db.beat([bad(fails=3 + i)]);             seen.append(db.health()); seen_tenant.append(db.tenant(ws)); time.sleep(GAP)
    check("A ok, B failing (3, 4, 5 ... in a row), 12 batches in turn: running every time, for the operator and for the business",
          set(seen) == {"running"} and set(seen_tenant) == {"running"}, (seen, seen_tenant))
    db.reset()
    out = []
    for i in range(4):
        db.beat([bad(fails=4 + i, err="TimeoutError")]); out.append(db.health()); time.sleep(GAP)
        db.beat([good()]);                               out.append(db.health()); time.sleep(GAP)
    check("A failing, B ok, in the other order: running every time (it does not matter who reported last)", set(out) == {"running"}, out)
    f = db.fields()
    check("what the operator sees: counts exact (4 + 4 batches), the error name that of the newest failure", f[0] == 8 and f[1] == 4 and f[3] == "TimeoutError", f)
    db.reset()
    db.beat([bad(fails=5, pass_age=3.0, ok_age=300.0, fail_age=3.0)]); time.sleep(GAP)
    db.beat([bad(fails=2, pass_age=0.0, ok_age=250.0, fail_age=0.0, err="HTTPStatusError")])
    check("both instances failing, no good pass for over 2 minutes: failing", db.health() == "failing" and db.tenant(ws) == "failing", (db.health(), db.tenant(ws)))
    db.beat([good()])
    check("one good pass from either: running again at once", db.health() == "running" and db.tenant(ws) == "running")

    print("\n3: one instance stops reporting while the other stays healthy")
    db.reset()
    db.beat([good()]); time.sleep(GAP); db.beat([good()])
    db.beat([good()])
    check("B keeps reporting (A died or hung, no stop row): running, and a business is not told the worker is down", db.health() == "running" and db.tenant(ws) == "running")
    time.sleep(GAP)
    db.beat([stop_row(12.0)])
    check("A shuts down cleanly (its own last pass was 12 s ago, B's was just now): the worker is NOT marked stopped", db.health() == "running" and db.tenant(ws) == "running",
          (db.health(), db.tenant(ws)))
    db.reset()
    db.beat([good(pass_age=12.0, ok_age=12.0)]); time.sleep(GAP)
    db.beat([stop_row(12.3)])
    check("with a single instance a clean stop is a stop: stopped, and a business is told stale, not running", db.health() == "stopped" and db.tenant(ws) == "stale",
          (db.health(), db.tenant(ws)))
    db.reset()
    db.beat([good()])
    db.age("last_pass_at", 400); db.age("last_ok_at", 400)
    check("neither instance has finished a pass for over two minutes: stale", db.health() == "stale" and db.tenant(ws) == "stale")

    print("\n4: restart, and a restart whose old process is still shutting down")
    db.reset()
    db.beat([bad(fails=5, pass_age=10.0, ok_age=400.0, fail_age=10.0)]); time.sleep(GAP)
    check("the old instance is failing", db.health() == "failing")
    db.beat([stop_row(10.3)]); time.sleep(GAP)
    check("it stops cleanly: stopped", db.health() == "stopped")
    time.sleep(1.2)   # (systemd starts the new process after the old one has gone: seconds later)
    db.beat([good(pass_age=0.0)])
    check("the new instance's first pass: running at once, the old failures forgotten", db.health() == "running" and db.tenant(ws) == "running", (db.health(), db.tenant(ws)))
    db.reset()
    db.beat([good(pass_age=6.0, ok_age=6.0)]); time.sleep(1.4)
    db.beat([good(pass_age=0.0)])                                   # the new process has already passed ...
    time.sleep(GAP)
    db.beat([stop_row(6.7)])                                        # ... when the old one's stop row arrives (its last pass 6.7 s ago)
    check("overlap: the new instance reports, THEN the old one's stop row arrives: running (an older instance cannot stop a newer one)",
          db.health() == "running" and db.tenant(ws) == "running", (db.health(), db.tenant(ws)))
    db.reset()
    db.beat([good(pass_age=6.0, ok_age=6.0)]); time.sleep(GAP)
    db.beat([stop_row(6.3)]); time.sleep(1.4)
    check("overlap, the other way round: the stop first", db.health() == "stopped")
    db.beat([good(pass_age=0.0)])
    check("then the new instance's pass: running", db.health() == "running")
    check("a stop row for a key that never reported takes nothing; one with no pass age takes nothing",
          db.beat([stop_row(1.0, worker="worker.wallet_check")]) == 0 and db.beat([{"worker": W, "stopped": True}]) == 0)
    check("a stop row cannot be used to move the marker back or be made huge: pass_age_s out of range is skipped",
          db.beat([stop_row(-5)]) == 0 and db.beat([stop_row(10**7)]) == 0 and db.beat([stop_row("x")]) == 0)

    print("\n6: an older observation arrives after a newer one")
    db.reset()
    db.beat([good(pass_age=0.5, ok_age=0.5, dp=10, dur=7, every=30)]); time.sleep(GAP)
    db.beat([bad(fails=9, err="OldError", pass_age=200.0, ok_age=None, fail_age=200.0, dp=9, every=45, dur=900)])
    f = db.fields()
    check("a delayed batch from a slow instance (pass 200 s old): counts added, nothing about 'now' moved back", f[0] == 19 and f[1] == 1 and f[2] == 0 and f[5] == 7 and f[4] == 30, f)
    check("the status is unchanged: running", db.health() == "running")
    db.reset()
    db.beat([bad(fails=3, err="NewError", pass_age=1.0, ok_age=None, fail_age=1.0)]); time.sleep(GAP)
    db.beat([bad(fails=3, err="OldError", pass_age=100.0, ok_age=None, fail_age=100.0)])
    check("the error NAME is that of the newest failure, not of the latest arrival", db.fields()[3] == "NewError", db.fields())
    db.beat([bad(fails=3, err="NewerError", pass_age=0.0, ok_age=None, fail_age=0.0)])
    check("and a newer failure's name replaces it", db.fields()[3] == "NewerError")
    db.reset()
    db.beat([good(pass_age=2.0, ok_age=2.0)]); time.sleep(GAP)
    db.beat([stop_row(300.0)])
    check("a stop row from an instance that last passed 300 s ago, arriving late: running", db.health() == "running", db.health())


def permutations(db: Db, ws) -> None:
    print("\n40 random delivery orders of the same observations (a stop row never arrives before its key's first row: an instance reports before it stops)")
    sets = {
        "A and B good, C failing": ([good(pass_age=a, ok_age=a, dp=2) for a in (25, 9, 3)] + [good(pass_age=a, ok_age=a, dp=2) for a in (21, 8, 2)]
                                    + [bad(fails=k + 3, pass_age=a, fail_age=a, err="Boom") for k, a in enumerate((22, 10, 4, 1))], "running"),
        "three instances, none good for 4 minutes": ([bad(fails=5 + k, pass_age=a, ok_age=250.0 + k, fail_age=a, err="Boom") for k, a in enumerate((60, 40, 30, 20, 10, 5, 2, 1))],
                                                     "failing"),
        "A stops cleanly while B passes later": ([good(pass_age=a, ok_age=a) for a in (30, 20, 10)] + [good(pass_age=a, ok_age=a) for a in (6, 2)] + [stop_row(10.0)], "running"),
        "restart: old failing then stopped, new good": ([bad(fails=5, pass_age=a, ok_age=500.0, fail_age=a) for a in (40, 30, 20)] + [stop_row(20.0)]
                                                         + [good(pass_age=a, ok_age=a) for a in (5, 1)], "running"),
        "single instance, clean stop": ([good(pass_age=a, ok_age=a) for a in (30, 20, 10)] + [stop_row(10.0)], "stopped"),
        "everyone silent for 5 minutes": ([good(pass_age=a, ok_age=a) for a in (400, 360, 330)], "stale"),
    }
    rng = random.Random(2026)
    for label, (obs, want) in sets.items():
        outcomes, totals, tenant = {}, set(), set()
        for _ in range(40):
            db.reset()
            order = obs[:]
            rng.shuffle(order)
            if order[0].get("stopped"):   # an instance reports before it stops: a stop row for a key that has no row yet is dropped (by design)
                order[0], order[1] = order[1], order[0]
            for o in order:
                db.beat([o])
            outcomes[db.health()] = outcomes.get(db.health(), 0) + 1
            totals.add(db.fields()[0])
            tenant.add(db.tenant(ws))
        wanted_tenant = {"stopped": "stale"}.get(want, want)
        check(f"{label}: one status in all 40 orders ({want}), the same for a business, the same counts", outcomes == {want: 40} and tenant == {wanted_tenant} and len(totals) == 1,
              (outcomes, tenant, totals))
    db.reset()
    obs, _ = sets["A and B good, C failing"]
    db.beat(obs)
    check("the same observations in ONE batch give the same answer as one at a time", db.health() == "running")


def concurrency(db: Db) -> None:
    print("\nconcurrent writers")
    errors: list[str] = []

    def hammer(urls, n, make):
        c = psycopg.connect(urls.dashboard, autocommit=True)
        for i in range(n):
            try:
                c.execute("SELECT worker_beat(%s::jsonb)", (json.dumps(make(i)),))
            except Exception as exc:  # noqa: BLE001
                errors.append(type(exc).__name__)
        c.close()

    def run(n, makers):
        threads = [threading.Thread(target=hammer, args=(db.urls, n, m)) for m in makers]
        [t.start() for t in threads]
        [t.join() for t in threads]

    db.reset()
    errors.clear()
    run(400, [lambda i: [good(dp=1)], lambda i: [good(dp=1)]])
    check("two instances, one key, 400 batches each at once: no error, no lost update (800 of 800)", not errors and db.fields()[0] == 800, (errors[:3], db.fields()))
    names = [f"worker.t{i:02d}" for i in range(20)]
    db.reset()
    errors.clear()
    run(150, [lambda i: [good(worker=n) for n in names], lambda i: [good(worker=n) for n in names]])
    total = db.admin.execute("SELECT count(*), min(passes), max(passes) FROM worker_state").fetchone()
    check("20-row batches in the same row order: 0 failed of 300, every worker counted exactly (300)", not errors and total == (20, 300, 300), (errors[:3], total))
    db.reset()
    errors.clear()
    run(150, [lambda i: [good(worker=n) for n in names], lambda i: [good(worker=n) for n in reversed(names)]])
    total = db.admin.execute("SELECT count(*), min(passes), max(passes) FROM worker_state").fetchone()
    check("20-row batches in OPPOSITE row orders: 0 failed of 300 (it was 199 deadlocks), every worker counted exactly", not errors and total == (20, 300, 300), (sorted(set(errors)), len(errors), total))
    db.reset()
    errors.clear()
    rng = random.Random(5)
    shuffled = lambda i: rng.sample([good(worker=n) for n in names], 20)  # noqa: E731
    run(100, [shuffled, shuffled, shuffled, shuffled])
    total = db.admin.execute("SELECT count(*), min(passes), max(passes) FROM worker_state").fetchone()
    check("four writers, every batch in a different random order: 0 failed of 400, every worker exactly 400", not errors and total == (20, 400, 400), (sorted(set(errors)), len(errors), total))
    db.reset()
    errors.clear()
    run(100, [lambda i: [good(worker=names[0]), stop_row(0.2, worker=names[0]), good(worker=names[1])],
              lambda i: [stop_row(0.1, worker=names[1]), good(worker=names[1]), good(worker=names[0])]])
    check("batches that mix pass rows and stop rows for the same keys in different orders: no error", not errors, sorted(set(errors)))
    db.reset()


def permissions(db: Db, ws) -> None:
    print("\nroles, isolation and what a business can see (unchanged by 0084)")
    cols = [r[0] for r in db.admin.execute("SELECT column_name FROM information_schema.columns WHERE table_name = 'worker_state' ORDER BY ordinal_position").fetchall()]
    check("the table gained nothing: no instance id, no host, no new column; and no second table", "instance_id" not in cols and "host" not in cols and len(cols) == 16
          and db.admin.execute("SELECT count(*) FROM information_schema.tables WHERE table_name LIKE 'worker%' AND table_schema = 'public'").fetchone()[0] == 1, cols)
    check("a business's answer is still exactly: worker, state, how long since a pass, how long since a good one", [d.name for d in psycopg.connect(db.urls.dashboard).execute(
        "SELECT * FROM worker_status()").description] == ["worker_id", "state", "last_pass_age_s", "last_ok_age_s"])
    fns = {r[0]: (r[1], r[2]) for r in db.admin.execute("SELECT proname, prosecdef, proconfig::text FROM pg_proc WHERE proname IN ('worker_beat', 'worker_status', 'worker_health')").fetchall()}
    check("the three functions are as pinned as before (pg_catalog search path; the two that processes call are SECURITY DEFINER)",
          all("pg_catalog" in (v[1] or "") for v in fns.values()) and fns["worker_beat"][0] and fns["worker_status"][0], fns)
    execs = {n: sorted(x for x in ("callvilo_dashboard", "callvilo_agent") if db.admin.execute("SELECT has_function_privilege(%s, p.oid, 'EXECUTE') FROM pg_proc p WHERE p.proname = %s", (x, n)).fetchone()[0])
             for n in ("worker_beat", "worker_status", "worker_health")}
    public = db.admin.execute("SELECT proname FROM pg_proc p WHERE proname IN ('worker_beat', 'worker_status', 'worker_health') AND has_function_privilege('public', p.oid, 'EXECUTE')").fetchall()
    check("the grants survived CREATE OR REPLACE: worker_beat to both, worker_status to the dashboard, worker_health to neither, nothing to PUBLIC",
          execs == {"worker_beat": ["callvilo_agent", "callvilo_dashboard"], "worker_status": ["callvilo_dashboard"], "worker_health": []} and public == [], (execs, public))
    rls = db.admin.execute("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = 'worker_state'").fetchone()
    grants = db.admin.execute("SELECT grantee FROM information_schema.role_table_grants WHERE table_name = 'worker_state' AND grantee <> 'callvilo_owner'").fetchall()
    check("the table is still closed: forced RLS, no grant to anyone", rls == (True, True) and grants == [], (rls, grants))
    for url in (db.urls.dashboard, db.urls.agent):
        with psycopg.connect(url) as c:
            try:
                c.execute("SELECT * FROM worker_state")
                readable = True
            except psycopg.Error:
                readable = False
        check("neither process role can read the table", not readable)
    check("the agent's role still cannot write a dashboard worker, nor stop one", db.beat([good()], who="agent") == 0 and db.beat([stop_row(1.0)], who="agent") == 0)
    db.reset()
    db.beat([good(worker="worker.agent_routing", step="warm", every=45)], who="agent")
    check("the dashboard's role cannot stop an agent worker", db.beat([stop_row(0.1, worker="worker.agent_routing", step="warm")], who="dashboard") == 0)
    check("the agent writes and stops its own", db.beat([stop_row(0.1, worker="worker.agent_routing", step="warm")], who="agent") == 1
          and db.health("worker.agent_routing", "warm") == "stopped")
    with psycopg.connect(db.urls.admin, autocommit=True) as c:
        try:
            c.execute("SELECT worker_beat('[]'::jsonb)")
            raised = False
        except psycopg.Error:
            raised = True
    check("any other role still cannot write at all", raised)
    nothing = psycopg.connect(db.urls.dashboard).execute("SELECT * FROM worker_status()").fetchall()
    check("outside a workspace a business gets nothing", nothing == [])
    db.reset()


def migration(db: Db, ws) -> None:
    print("\nthe migration and its rollback (0083 and everything before it stay)")
    sql84 = (ROOT / "dashboard" / "migrations" / "0084_worker_state_instances.sql").read_text(encoding="utf-8")
    rollback = (ROOT / "docs" / "WORKER_STATE_0084_ROLLBACK.sql").read_text(encoding="utf-8")
    db.reset()
    db.beat([good(), good(worker="worker.notices", every=300)])
    before = db.admin.execute("SELECT count(*), sum(passes) FROM worker_state").fetchone()
    new_def = {r[0]: r[1] for r in db.admin.execute("SELECT proname, md5(pg_get_functiondef(oid)) FROM pg_proc WHERE proname IN ('worker_health', 'worker_beat', 'worker_status')").fetchall()}
    with psycopg.connect(db.urls.admin, autocommit=True) as c:
        c.execute(rollback)
    old_def = {r[0]: r[1] for r in db.admin.execute("SELECT proname, md5(pg_get_functiondef(oid)) FROM pg_proc WHERE proname IN ('worker_health', 'worker_beat', 'worker_status')").fetchall()}
    after = db.admin.execute("SELECT count(*), sum(passes) FROM worker_state").fetchone()
    check("the rollback changes exactly the two functions (worker_status is untouched)", old_def["worker_health"] != new_def["worker_health"] and old_def["worker_beat"] != new_def["worker_beat"]
          and old_def["worker_status"] == new_def["worker_status"])
    check("the table, its rows and its counts are untouched", before == after, (before, after))
    cols = db.admin.execute("SELECT count(*) FROM information_schema.columns WHERE table_name = 'worker_state'").fetchone()[0]
    execs = {n: sorted(x for x in ("callvilo_dashboard", "callvilo_agent") if db.admin.execute("SELECT has_function_privilege(%s, p.oid, 'EXECUTE') FROM pg_proc p WHERE p.proname = %s", (x, n)).fetchone()[0])
             for n in ("worker_beat", "worker_status")}
    check("the grants, the policy and the columns are as they were", cols == 16 and execs == {"worker_beat": ["callvilo_agent", "callvilo_dashboard"], "worker_status": ["callvilo_dashboard"]}
          and db.admin.execute("SELECT count(*) FROM pg_policies WHERE tablename = 'worker_state'").fetchone()[0] == 1)
    h83 = db.admin.execute("SELECT worker_health(30, now() - interval '2 s', now() - interval '100 s', now() - interval '2 s', 3, NULL, now() - interval '1 day', now())").fetchone()[0]
    check("after the rollback the 0083 rule is back (three failures in a row: failing, whatever the last good pass)", h83 == "failing", h83)
    check("and the 0083 stop row (no pass age needed) is taken again", db.beat([{"worker": W, "stopped": True}]) == 1)
    check("0083's own objects work: the business view answers", db.tenant(ws, "worker.dialer") in ("running", "stale", "failing", "unknown", None))
    with psycopg.connect(db.urls.admin, autocommit=True) as c:
        c.execute(sql84)
        c.execute(sql84)   # CREATE OR REPLACE: running it twice is harmless
    again = {r[0]: r[1] for r in db.admin.execute("SELECT proname, md5(pg_get_functiondef(oid)) FROM pg_proc WHERE proname IN ('worker_health', 'worker_beat', 'worker_status')").fetchall()}
    check("0084 applied again (twice): the same two definitions as before the rollback", again == new_def)
    check("0084's rule is back: a stop row needs the instance's own last-pass age", db.beat([{"worker": W, "stopped": True}]) == 0)
    check("data written under the 0083 functions is read correctly by 0084's (a stopped marker, a count)", db.admin.execute("SELECT passes FROM worker_state WHERE worker_id = %s", (W,)).fetchone()[0] >= 1)
    db.reset()
    with psycopg.connect(db.urls.admin, autocommit=True) as c:
        c.execute((ROOT / "docs" / "TASK_OBSERVE_ROLLBACK.sql").read_text(encoding="utf-8"))
        gone = c.execute("SELECT to_regclass('worker_state'), (SELECT count(*) FROM pg_proc WHERE proname IN ('worker_beat', 'worker_status', 'worker_health')),"
                         " to_regclass('agent_instances'), to_regclass('action_runs')").fetchone()
    check("the full task-observe rollback still works after 0084, and leaves Phase 1 and Phase 2b alone", gone[0] is None and gone[1] == 0 and gone[2] is not None and gone[3] is not None, gone)


def main() -> None:
    with throwaway_database() as urls:
        with psycopg.connect(urls.admin, autocommit=True) as c:
            ws = c.execute("INSERT INTO workspaces (name) VALUES ('a') RETURNING id").fetchone()[0]
            c.execute("INSERT INTO callout_settings (workspace_id) VALUES (%s)", (ws,))
        db = Db(urls)
        scenarios(db, ws)
        permutations(db, ws)
        concurrency(db)
        permissions(db, ws)
        migration(db, ws)
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
