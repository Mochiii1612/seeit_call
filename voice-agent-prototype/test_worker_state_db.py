"""worker_state (migrations/0083, Phase 2c-1) in a real throwaway Postgres: what the table and its functions accept and refuse, who
can write and read what, how a business sees only the workers that matter to it and only as running / failing / stale, how
liveness and health come apart, that a locked or missing table never touches a worker, that the real dashboard loops note
their passes, and that the rollback works. Needs the laptop's Postgres (dev/compose.yaml); makes and drops its own database.
Nothing paid, no network.

    python test_worker_state_db.py
"""

import asyncio
import json
import os
import sys
import time
from pathlib import Path

from call_fakes import LOG  # noqa: E402,F401  (fake keys first)

import psycopg  # noqa: E402
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import dialer, pipeline, web, whatsapp_brain  # noqa: E402
from dashboard.db import Database  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from dashboard.web import create_app  # noqa: E402
from test_dashboard_auth import settings  # noqa: E402
from voice_agent import task_observe as to  # noqa: E402
from voice_agent.task_observe import Observer  # noqa: E402

failures = 0
ROOT = Path(__file__).resolve().parent


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:500]}" if detail != "" and not ok else ""))


def row(worker, step="", every=30, pass_age=1.0, ok_age=1.0, fail_age=None, fails=0, dp=1, df=0, di=0, err="", dur=5):
    return {"worker": worker, "step": step, "every_s": every, "pass_age_s": pass_age, "ok_age_s": ok_age, "fail_age_s": fail_age,
            "consecutive_failures": fails, "d_passes": dp, "d_failures": df, "d_items": di, "duration_ms": dur, "error_class": err}


def beat(url: str, rows) -> int:
    with psycopg.connect(url, autocommit=True) as c:
        return c.execute("SELECT worker_beat(%s::jsonb)", (json.dumps(rows),)).fetchone()[0]


def refused(url: str, sql: str, *args, error=psycopg.Error) -> bool:
    with psycopg.connect(url) as c:
        try:
            c.execute(sql, args)
            return False
        except error:
            return True


def state(urls, worker, step=""):
    with psycopg.connect(urls.admin) as c:
        return c.execute("SELECT process, passes, failures, items, consecutive_failures, last_error_class, stopped_at IS NOT NULL,"
                         " worker_health(every_s, last_pass_at, last_ok_at, last_fail_at, consecutive_failures, stopped_at, first_seen_at, now()),"
                         " extract(epoch FROM now() - last_pass_at), extract(epoch FROM now() - last_ok_at)"
                         " FROM worker_state WHERE worker_id = %s AND step = %s", (worker, step)).fetchone()


def status(urls, ws) -> dict:
    """What a business reads: worker -> (state, last pass age, last ok age), in that workspace's transaction."""
    with psycopg.connect(urls.dashboard) as c:
        if ws is not None:
            c.execute("SELECT set_config('app.workspace_id', %s, true)", (str(ws),))
        got = c.execute("SELECT * FROM worker_status()").fetchall()
        cols = [d.name for d in c.execute("SELECT * FROM worker_status()").description]
    return {r[0]: r[1:] for r in got}, cols


def schema(urls) -> None:
    print("the table is closed and the functions are pinned")
    with psycopg.connect(urls.admin) as c:
        rls = c.execute("SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = 'worker_state'").fetchone()
        pols = c.execute("SELECT policyname, cmd, roles::text FROM pg_policies WHERE tablename = 'worker_state'").fetchall()
        grants = c.execute("SELECT grantee, privilege_type FROM information_schema.role_table_grants WHERE table_name = 'worker_state'"
                           " AND grantee <> 'callvilo_owner'").fetchall()
        fns = {r[0]: (r[1], r[2]) for r in c.execute("SELECT proname, prosecdef, proconfig::text FROM pg_proc WHERE proname IN"
                                                    " ('worker_beat', 'worker_status', 'worker_health')").fetchall()}
        execs = {r[0]: sorted(x for x in ("callvilo_dashboard", "callvilo_agent") if c.execute(
            "SELECT has_function_privilege(%s, p.oid, 'EXECUTE') FROM pg_proc p WHERE p.proname = %s", (x, r[0])).fetchone()[0])
            for r in c.execute("SELECT proname FROM pg_proc WHERE proname IN ('worker_beat', 'worker_status', 'worker_health')").fetchall()}
        public = c.execute("SELECT proname FROM pg_proc p WHERE proname IN ('worker_beat', 'worker_status', 'worker_health')"
                           " AND has_function_privilege('public', p.oid, 'EXECUTE')").fetchall()
    check("row-level security is enabled and forced; one policy, for the owner role only", rls == (True, True) and len(pols) == 1
          and pols[0][2] == "{callvilo_owner}", (rls, pols))
    check("no grant on the table to anyone but the owner", grants == [], grants)
    for role, url in (("dashboard", urls.dashboard), ("agent", urls.agent)):
        check(f"the {role} role cannot read, write, change, delete or empty it", all(refused(url, sql) for sql in (
            "SELECT * FROM worker_state", "SELECT count(*) FROM worker_state", "INSERT INTO worker_state (process, worker_id, every_s) VALUES ('agent', 'worker.x', 1)",
            "UPDATE worker_state SET passes = 0", "DELETE FROM worker_state", "TRUNCATE worker_state")))
    check("all three functions pin their search path (pg_catalog first) and the two the processes call are SECURITY DEFINER",
          all("pg_catalog" in (fns[f][1] or "") for f in fns) and fns["worker_beat"][0] and fns["worker_status"][0], fns)
    check("worker_beat: the dashboard and the agent; worker_status: the dashboard only; worker_health: neither", execs == {
        "worker_beat": ["callvilo_agent", "callvilo_dashboard"], "worker_status": ["callvilo_dashboard"], "worker_health": []} and public == [], (execs, public))
    check("the agent cannot read the business view", refused(urls.agent, "SELECT * FROM worker_status()"))
    check("nor can either call worker_health", all(refused(u, "SELECT worker_health(1, now(), now(), NULL, 0, NULL, now(), now())") for u in (urls.dashboard, urls.agent)))


def health(urls) -> None:
    print("\nwhat a worker's numbers mean")
    with psycopg.connect(urls.admin) as c:
        def h(every, pass_s, ok_s, fail_s, fails, stopped_s=None, seen_s=10_000):
            ts = lambda s: None if s is None else f"timestamptz '2026-01-01 12:00:00+00' - interval '{s} seconds'"  # noqa: E731
            sql = (f"SELECT worker_health({every}, {ts(pass_s) or 'NULL'}, {ts(ok_s) or 'NULL'}, {ts(fail_s) or 'NULL'}, {fails},"
                   f" {ts(stopped_s) or 'NULL'}, {ts(seen_s)}, timestamptz '2026-01-01 12:00:00+00')")
            return c.execute(sql).fetchone()[0]
        cases = [
            ("a pass a few seconds ago, no errors", h(30, 3, 3, None, 0), "running"),
            ("never reported", h(30, None, None, None, 0), "unknown"),
            ("no pass for 119 s on a 30 s loop: not yet stale (two minutes' grace)", h(30, 119, 119, None, 0), "running"),
            ("no pass for 121 s: stale", h(30, 121, 121, None, 0), "stale"),
            ("a daily worker, 1 hour ago: running", h(86400, 3600, 3600, None, 0), "running"),
            ("a daily worker, 3 days and a second ago: stale", h(86400, 3 * 86400 + 1, 3 * 86400 + 1, None, 0), "stale"),
            ("alive, failing, but a good pass 100 s ago (inside three intervals): still running", h(30, 2, 100, 2, 3), "running"),
            ("the failures-in-a-row count no longer decides: nine in a row, a good pass 5 s ago: running", h(30, 2, 5, 2, 9), "running"),
            ("alive, and no good pass for 130 s while passes keep failing: failing", h(30, 2, 130, 2, 3), "failing"),
            ("alive, one failure after a good pass 5 minutes ago and none since: failing (no good pass for 3 intervals)", h(30, 2, 300, 2, 1), "failing"),
            ("alive, a failure older than the last good pass: running", h(30, 2, 1, 40, 0), "running"),
            ("it has never had a good pass but only just started: running (a grace of three intervals)", h(30, 2, None, 2, 1, seen_s=50), "running"),
            ("it has never had a good pass and has been failing a long time: failing", h(30, 2, None, 2, 1, seen_s=500), "failing"),
            ("alive but failing is NOT healthy even though it is alive", h(30, 1, 600, 1, 5), "failing"),
            ("stopped cleanly, no pass since", h(30, 500, 500, None, 0, stopped_s=100), "stopped"),
            ("stopped, then a later pass: running again", h(30, 5, 5, None, 0, stopped_s=100), "running"),
            ("a worker that runs once and failed: failing at once", h(0, 5, None, 5, 1), "failing"),
            ("a worker that runs once, long ago, fine: never stale", h(0, 5 * 86400, 5 * 86400, None, 0), "running"),
            ("stale beats failing (a dead worker is not 'failing')", h(30, 900, 900, 900, 5), "stale"),
        ]
        for label, got, want in cases:
            check(f"{label}: {want}", got == want, got)


def beating(urls) -> None:
    print("\nwhat the processes may write")
    with psycopg.connect(urls.admin, autocommit=True) as c:
        try:
            c.execute("SELECT worker_beat('[]'::jsonb)")
            raised = False
        except psycopg.Error:
            raised = True
    check("a role that is not the dashboard's or the agent's cannot write at all (the process is never the caller's say-so)", raised)
    check("the dashboard writes a dashboard worker", beat(urls.dashboard, [row("worker.loss_guard", every=60, dp=3, di=2)]) == 1)
    s = state(urls, "worker.loss_guard")
    check("as the dashboard's, with its counts", s[0] == "dashboard" and s[1:4] == (3, 0, 2), s)
    check("the dashboard cannot write an agent worker, the agent cannot write a dashboard one",
          beat(urls.dashboard, [row("worker.agent_routing", "warm")]) == 0 and beat(urls.agent, [row("worker.loss_guard", every=60)]) == 0)
    check("the agent writes its own, as the agent's", beat(urls.agent, [row("worker.agent_routing", "warm", every=45)]) == 1
          and state(urls, "worker.agent_routing", "warm")[0] == "agent")
    beat(urls.dashboard, [row("worker.loss_guard", every=60, dp=4, di=1)])
    check("counts are added, not replaced (two instances, or a restart, never overwrite each other)", state(urls, "worker.loss_guard")[1:4] == (7, 0, 3))

    print("\na bad row is skipped, the others taken")
    good = row("worker.notices", every=300)
    bad = [
        "not an object", None, 5, {"step": "x"}, row("worker.Notices"), row("notices"), row("worker.notices; DROP TABLE worker_state"),
        row("worker.x" + "y" * 60), row("worker.notices", "Sort"), row("worker.notices", "a b"), row("worker.notices", "x" * 40),
        row("worker.notices", every=-1), row("worker.notices", every=604801), row("worker.notices", every="abc"),
        row("worker.notices", pass_age=-1), row("worker.notices", pass_age=864001), row("worker.notices", pass_age=None),
        row("worker.notices", ok_age=-5), row("worker.notices", fail_age=999999), row("worker.notices", fails=-1), row("worker.notices", fails=2_000_000),
        row("worker.notices", dp=-1), row("worker.notices", df=10**12), row("worker.notices", di=10**12), row("worker.notices", dur=-1),
        row("worker.notices", dur=10**9), row("worker.notices", err="has a space"), row("worker.notices", err="a" * 41),
        row("worker.notices", err="1starts_with_digit"), row("worker.notices", err="x'; DROP"), row("worker.notices", err="sk-secret"),
    ]
    taken = beat(urls.dashboard, bad + [good])
    with psycopg.connect(urls.admin) as c:
        names = sorted(r[0] for r in c.execute("SELECT worker_id || ':' || step FROM worker_state").fetchall())
        junk = c.execute("SELECT count(*) FROM worker_state WHERE worker_id !~ '^worker\\.[a-z0-9_]+$' OR step !~ '^[a-z_]*$'").fetchone()[0]
    check("32 malformed rows and one good one in a batch: one taken", taken == 1, taken)
    check("and nothing but the good one was stored", names == ["worker.agent_routing:warm", "worker.loss_guard:", "worker.notices:"] and junk == 0, names)
    check("an error name that is not a plain identifier never reaches the table", all(
        beat(urls.dashboard, [row("worker.notices", err=e)]) == 0 for e in ("has a space", "sk-secret", "a.b", "x\ny", "")[:4]))
    for label, payload in (("more than 50 rows", [row("worker.notices")] * 51), ("a JSON object", {"a": 1}), ("a string", "x"), ("null", None),
                           ("a payload over 30 kB", [row("worker.notices", err="E" * 39)] * 50 + [{"pad": "x" * 30000}])):
        check(f"refused: {label}", refused(urls.dashboard, "SELECT worker_beat(%s::jsonb)", json.dumps(payload)))
    check("50 rows are fine", beat(urls.dashboard, [row("worker.notices")] * 50) == 50)

    print("\ntwo writers, and a stale one")
    beat(urls.dashboard, [row("worker.dialer", pass_age=1, ok_age=1, fails=0)])
    beat(urls.dashboard, [row("worker.dialer", pass_age=200, ok_age=None, fail_age=200, fails=9, df=9, err="Old")])
    s = state(urls, "worker.dialer")
    check("an older pass from another instance adds its counts but does not say how the worker stands now",
          s[4] == 0 and s[2] == 9 and s[8] < 10, s)
    check("and its error name is kept for the operator", s[5] == "Old")
    beat(urls.dashboard, [row("worker.dialer", pass_age=0.5, ok_age=None, fail_age=0.5, fails=1, df=1, err="TimeoutError")])
    s = state(urls, "worker.dialer")
    check("the newest pass sets the failures in a row", s[4] == 1 and s[5] == "TimeoutError", s)
    beat(urls.dashboard, [row("worker.dialer", pass_age=0.1, ok_age=0.1, fails=0)])
    check("a good pass later: the run of failures is over, the last error name stays for the operator", state(urls, "worker.dialer")[4] == 0
          and state(urls, "worker.dialer")[5] == "TimeoutError")

    print("\nshutdown")
    check("a stop row without the stopping instance's own last-pass age is skipped (it cannot be told from an older instance's)",
          beat(urls.dashboard, [{"worker": "worker.dialer", "stopped": True}]) == 0 and state(urls, "worker.dialer")[7] != "stopped")
    check("a stop row with it marks the worker stopped", beat(urls.dashboard, [{"worker": "worker.dialer", "stopped": True, "pass_age_s": 0.5}]) == 1
          and state(urls, "worker.dialer")[7] == "stopped")
    check("a stop row for a worker that never reported takes nothing", beat(urls.dashboard, [{"worker": "worker.wallet_check", "stopped": True, "pass_age_s": 1}]) == 0)
    time.sleep(1.3)  # (a pass within a second of the stopping instance's own last pass still counts as covered by the stop)
    beat(urls.dashboard, [row("worker.dialer", pass_age=0.0, ok_age=0.0)])
    check("a pass after it: running again (the stop marker only ever covers passes up to the stop)", state(urls, "worker.dialer")[7] == "running")
    with psycopg.connect(urls.admin, autocommit=True) as c:
        c.execute("DELETE FROM worker_state")


def seen_by_business(urls, a, b, bare) -> None:
    print("\nwhat a business sees")
    dash = [to.SPECS[k] for k in to.SPECS if to.SPECS[k].process == "dashboard"]
    agent = [to.SPECS[k] for k in to.SPECS if to.SPECS[k].process == "agent"]
    seen_a, cols = status(urls, a)
    check("before anything has reported, the workers that matter to workspace A are 'unknown', never absent or invented",
          set(seen_a) == to.TENANT_VISIBLE and {v[0] for v in seen_a.values()} == {"unknown"}, seen_a)
    check("and the answer is exactly: worker, state, how long since a pass, how long since a good one - no counts, no error name, no process, no host",
          cols == ["worker_id", "state", "last_pass_age_s", "last_ok_age_s"], cols)
    healthy = [row(s.worker_id, s.step, every=s.every_s) for s in dash] + [row("worker.agent_routing", "warm", every=45)]
    beat(urls.dashboard, [r for r in healthy if not r["worker"].startswith("worker.agent")])
    beat(urls.agent, [r for r in healthy if r["worker"].startswith("worker.agent")] + [row(s.worker_id, s.step, every=s.every_s) for s in agent])
    seen_a, _ = status(urls, a)
    seen_b, _ = status(urls, b)
    seen_bare, _ = status(urls, bare)
    check("A (WhatsApp, Calendar, calling, numbers, Pipeline) sees all nine, running", set(seen_a) == to.TENANT_VISIBLE
          and {v[0] for v in seen_a.values()} == {"running"}, seen_a)
    check("B (numbers and Pipeline only) sees only what matters to it", set(seen_b) == {"worker.pipeline", "worker.pipeline_team_updates",
                                                                                          "worker.low_credit_emails", "worker.notices", "worker.auto_release"}, set(seen_b))
    check("a workspace with nothing sees only the low-credit emails", set(seen_bare) == {"worker.low_credit_emails"}, seen_bare)
    platform = {s.worker_id for s in dash + agent} - to.TENANT_VISIBLE
    check("platform-only workers (loss guard, wallets, retention, routing, rent ...) are in nobody's answer, though they have rows",
          not platform & (set(seen_a) | set(seen_b) | set(seen_bare)) and len(platform) >= 5, platform)
    check("the agent's workers are not shown either", not any(w.startswith("worker.agent_") for w in seen_a))
    nothing, _ = status(urls, None)
    stray, _ = status(urls, "00000000-0000-0000-0000-000000000000")
    check("outside a workspace: nothing; a workspace that does not exist: nothing", nothing == {} and stray == {})
    with psycopg.connect(urls.dashboard) as c:
        try:
            c.execute("SELECT set_config('app.workspace_id', 'garbage', true)")
            got = c.execute("SELECT * FROM worker_status()").fetchall()
        except psycopg.Error:
            got = []
    check("a garbage workspace setting: nothing (or an error)", got == [])
    check("a business cannot ask for another's: the function takes no argument", True if refused(urls.dashboard, "SELECT * FROM worker_status(%s)", str(b),
                                                                                                    error=psycopg.errors.UndefinedFunction) else False)

    print("\nliveness and health apart, for a business")
    beat(urls.dashboard, [row("worker.dialer", every=30, pass_age=1, ok_age=1, fail_age=1, fails=1, df=1, err="ConnectionError")])
    with psycopg.connect(urls.admin, autocommit=True) as c:  # (its last good pass was long ago: the beat above only moves times forward)
        c.execute("UPDATE worker_state SET last_ok_at = now() - interval '400 seconds' WHERE worker_id = 'worker.dialer'")
    seen_a, _ = status(urls, a)
    d = seen_a["worker.dialer"]
    check("alive (a pass 1 s ago) but no good pass for 400 s: failing, with both ages told apart", d[0] == "failing" and d[1] <= 3 and 399 <= d[2] <= 405, d)
    check("B, which does not make calls, is not told", "worker.dialer" not in status(urls, b)[0])
    beat(urls.dashboard, [row("worker.dialer", every=30, pass_age=0.5, ok_age=None, fail_age=0.5, fails=3, df=2)])
    check("three in a row: failing", status(urls, a)[0]["worker.dialer"][0] == "failing")
    beat(urls.dashboard, [row("worker.dialer", every=30, pass_age=0.2, ok_age=0.2, fails=0)])
    d = status(urls, a)[0]["worker.dialer"]
    check("a good pass: running again", d[0] == "running" and d[2] <= 3, d)
    beat(urls.dashboard, [row("worker.dialer", every=30, pass_age=500, ok_age=500)])
    with psycopg.connect(urls.admin, autocommit=True) as c:
        c.execute("UPDATE worker_state SET last_pass_at = now() - interval '500 seconds', last_ok_at = now() - interval '500 seconds',"
                  " consecutive_failures = 0 WHERE worker_id = 'worker.dialer'")
    check("no pass for 500 s: stale (a missing heartbeat)", status(urls, a)[0]["worker.dialer"][0] == "stale")
    beat(urls.dashboard, [row("worker.dialer", every=30)])
    check("a pass again: running", status(urls, a)[0]["worker.dialer"][0] == "running")

    print("\nthe Pipeline: the worst step speaks")
    beat(urls.dashboard, [row("worker.pipeline", "sheet", every=60, pass_age=1, ok_age=None, fail_age=1, fails=4, df=4, err="SheetsError")])
    with psycopg.connect(urls.admin, autocommit=True) as c:  # (its last good pass was long ago)
        c.execute("UPDATE worker_state SET last_ok_at = now() - interval '500 seconds' WHERE worker_id = 'worker.pipeline' AND step = 'sheet'")
    check("one failing step: the Pipeline is failing", status(urls, a)[0]["worker.pipeline"][0] == "failing")
    with psycopg.connect(urls.admin, autocommit=True) as c:
        c.execute("UPDATE worker_state SET last_pass_at = now() - interval '900 seconds', consecutive_failures = 0 WHERE worker_id = 'worker.pipeline' AND step = 'sheet'")
    check("a step that stopped reporting: stale", status(urls, a)[0]["worker.pipeline"][0] == "stale")
    beat(urls.dashboard, [row("worker.pipeline", "sheet", every=60)])
    check("recovered: running", status(urls, a)[0]["worker.pipeline"][0] == "running")

    print("\na look-alike table and function earlier on the search path change nothing")
    with psycopg.connect(urls.admin, autocommit=True) as c:
        c.execute("CREATE SCHEMA evil")
        c.execute("CREATE TABLE evil.worker_state (worker_id text, step text, every_s int, last_pass_at timestamptz, last_ok_at timestamptz,"
                  " last_fail_at timestamptz, consecutive_failures int, stopped_at timestamptz, first_seen_at timestamptz)")
        c.execute("INSERT INTO evil.worker_state VALUES ('worker.dialer', '', 30, now() - interval '9999 seconds', NULL, NULL, 9, NULL, now())")
        c.execute("GRANT USAGE ON SCHEMA evil TO callvilo_dashboard")
        c.execute("GRANT SELECT ON evil.worker_state TO callvilo_dashboard")
    with psycopg.connect(urls.dashboard) as c:
        c.execute("SELECT set_config('app.workspace_id', %s, true)", (str(a),))
        c.execute("SET LOCAL search_path = evil, public")
        hostile = {r[0]: r[1] for r in c.execute("SELECT worker_id, state FROM worker_status()").fetchall()}
    check("the real table answers, not the look-alike", hostile.get("worker.dialer") == "running", hostile.get("worker.dialer"))


async def slow_and_missing(urls, a) -> None:
    print("\na locked table never holds a worker")
    db = Database(urls.dashboard)
    await db.open()
    try:
        obs = Observer("dashboard", to.dashboard_writer(db), flush_timeout_s=0.5, breaker_pause_s=0.5)
        to.install(obs)
        locker = psycopg.connect(urls.admin, autocommit=False)
        locker.execute("LOCK TABLE worker_state IN ACCESS EXCLUSIVE MODE")
        began = time.perf_counter()
        for i in range(60):
            async with to.watch("worker.dialer"):
                pass
            await asyncio.sleep(0.01)
        took = (time.perf_counter() - began) * 1000
        check("60 passes while the table is locked take no longer than their own pauses", took < 60 * 10 + 900, took)
        await asyncio.sleep(1.2)
        check("the writes timed out and were counted, not retried in a storm", 1 <= obs.batches_failed <= 4 and obs.batches_written == 0, (obs.batches_failed, obs.batches_written))
        await asyncio.to_thread(lambda: (locker.rollback(), locker.close()))
        await asyncio.sleep(0.6)
        async with to.watch("worker.dialer"):
            pass
        await asyncio.sleep(0.5)
        check("once the table is free the next batch is written (the owed counts all in it)", obs.batches_written >= 1
              and state(urls, "worker.dialer")[1] >= 60, (obs.batches_written, state(urls, "worker.dialer")))
        await to.shutdown()

        print("\nthe feature rolled back while the flag is still on")
        with psycopg.connect(urls.admin, autocommit=True) as c:
            c.execute((ROOT / "docs" / "TASK_OBSERVE_ROLLBACK.sql").read_text(encoding="utf-8"))
            gone = c.execute("SELECT to_regclass('worker_state'), (SELECT count(*) FROM pg_proc WHERE proname IN ('worker_beat', 'worker_status', 'worker_health'))").fetchone()
            kept = c.execute("SELECT to_regclass('agent_instances'), to_regclass('agent_serving'), to_regclass('action_runs'),"
                             " (SELECT count(*) FROM pg_proc WHERE proname IN ('runtime_heartbeat', 'runtime_instances', 'runtime_platform'))").fetchone()
        check("the rollback script drops the table and the three functions", gone == (None, 0), gone)
        check("Phase 1 and Phase 2b are untouched: agent_instances, agent_serving, action_runs and the runtime functions are still there",
              all(k is not None for k in kept[:3]) and kept[3] == 3, kept)
        obs = Observer("dashboard", to.dashboard_writer(db), flush_timeout_s=0.5, breaker_pause_s=60)
        to.install(obs)
        results = []
        for i in range(5):
            async with to.watch("worker.dialer") as w:
                results.append(w.count([1, 2]))
            await asyncio.sleep(0.05)
            obs._flush_fails, obs._breaker_until = 0, 0.0  # (let each pass try, to see them all refused)
        await asyncio.sleep(0.3)
        check("a worker whose table is gone runs exactly as before; the refused writes are counted", results == [[1, 2]] * 5 and obs.batches_failed >= 3, (results, obs.batches_failed))
        await to.shutdown()
    finally:
        await db.close()


def real_loops(urls, a) -> None:
    print("\nthe real dashboard loops, TASK_OBSERVE=1, against this database")
    saved = (web.LOSS_WATCH_S, web.NOTICES_EVERY_S, dialer.DIAL_EVERY_S, pipeline.SORT_EVERY_S, whatsapp_brain.REPLY_EVERY_S, web.ALERT_EVERY_S)
    web.LOSS_WATCH_S = web.NOTICES_EVERY_S = dialer.DIAL_EVERY_S = pipeline.SORT_EVERY_S = 0.15
    whatsapp_brain.REPLY_EVERY_S = 0.1
    try:
        with psycopg.connect(urls.admin, autocommit=True) as c:
            c.execute("DELETE FROM worker_state")
        extra = dict(OUTBOUND="mock", WHATSAPP="mock", CREDITS="1", CALLS_OUT="1")
        off = create_app(settings(urls.dashboard, **extra), watch_numbers=False, watch_wallets=False, watch_releases=False)
        with TestClient(off) as client:
            time.sleep(1.2)
            healthy_off = client.get("/health").json()
        with psycopg.connect(urls.admin) as c:
            n_off = c.execute("SELECT count(*) FROM worker_state").fetchone()[0]
        check("flag off: the loops run and not one row is written", n_off == 0 and healthy_off.get("ok") is True, (n_off, healthy_off))
        app = create_app(settings(urls.dashboard, TASK_OBSERVE="1", **extra), watch_numbers=False, watch_wallets=False, watch_releases=False)
        with TestClient(app) as client:
            time.sleep(1.5)
            check("flag on: the app serves as usual", client.get("/health").json().get("ok") is True)
            obs = to.active()
            batches, sent = obs.batches_written, obs.rows_written
            with psycopg.connect(urls.admin) as c:
                live = {(r[0], r[1]): r[2:] for r in c.execute(
                    "SELECT worker_id, step, passes, failures, worker_health(every_s, last_pass_at, last_ok_at, last_fail_at, consecutive_failures, stopped_at, first_seen_at, now()), consecutive_failures"
                    " FROM worker_state").fetchall()}
        expected = {("worker.loss_guard", ""), ("worker.dialer", ""), ("worker.whatsapp_replies", ""), ("worker.whatsapp_lead_notes", ""),
                    ("worker.notices", ""), ("worker.pipeline", "sort"), ("worker.pipeline", "calls"), ("worker.pipeline", "daily"),
                    ("worker.pipeline", "replies"), ("worker.pipeline", "send"), ("worker.pipeline", "templates"), ("worker.pipeline_team_updates", "")}
        check("while running, the loops it started have reported", expected <= set(live), expected - set(live))
        check("every one is running, with no failed pass", all(v[2] in ("running", "stopped") and v[1] == 0 for k, v in live.items() if k in expected), {k: v for k, v in live.items() if v[1]})
        with psycopg.connect(urls.admin) as c:
            after = {(r[0], r[1]): (r[2], r[3], r[4]) for r in c.execute(
                "SELECT worker_id, step, passes, failures, worker_health(every_s, last_pass_at, last_ok_at, last_fail_at, consecutive_failures, stopped_at, first_seen_at, now())"
                " FROM worker_state").fetchall()}
        check("after the app stopped, every loop that reported is marked stopped, and every pass is counted", all(v[2] == "stopped" for k, v in after.items() if k in expected)
              and all(v[0] >= 1 for k, v in after.items() if k in expected), {k: v for k, v in after.items() if v[2] != "stopped"})
        total = sum(v[0] for k, v in after.items())
        print(f"    {total} passes in 1.5 s were sent in {batches} batches ({sent} rows) - about one batch per 30 s of a worker's life, plus its first pass")
        check("a hundred passes a second would be a handful of writes, not a hundred: here far fewer batches than passes", batches * 5 < total, (batches, total))
        print(f"    passes counted while it ran ({1.5:.1f} s, intervals 0.1-0.15 s): "
              + ", ".join(f"{k[0].removeprefix('worker.')}{(':' + k[1]) if k[1] else ''} {v[0]}" for k, v in sorted(after.items()) if k in expected))
        seen, _ = status(urls, a)
        check("a business whose loops are down is told 'stale', not 'running' (a stopped loop is not healthy)", seen["worker.dialer"][0] == "stale"
              and seen["worker.pipeline"][0] == "stale" and seen["worker.whatsapp_replies"][0] == "stale", seen)
    finally:
        (web.LOSS_WATCH_S, web.NOTICES_EVERY_S, dialer.DIAL_EVERY_S, pipeline.SORT_EVERY_S, whatsapp_brain.REPLY_EVERY_S, web.ALERT_EVERY_S) = saved


def cost(urls) -> None:
    print("\nwhat a batch costs the database (measured here)")
    rows = [row(s.worker_id, s.step, every=s.every_s, dp=30, di=3) for s in to.SPECS.values() if s.process == "dashboard"]
    times = []
    with psycopg.connect(urls.dashboard, autocommit=True) as c:
        for _ in range(30):
            began = time.perf_counter()
            c.execute("SELECT worker_beat(%s::jsonb)", (json.dumps(rows),))
            times.append((time.perf_counter() - began) * 1000)
    times.sort()
    print(f"    one batch of {len(rows)} workers: median {times[len(times) // 2]:.2f} ms, worst of 30 {times[-1]:.2f} ms")
    check("a whole batch is a few milliseconds, once or twice a minute", times[len(times) // 2] < 50, times[len(times) // 2])


def main() -> None:
    with throwaway_database() as urls:
        with psycopg.connect(urls.admin, autocommit=True) as c:
            ws = {}
            for name in ("a", "b", "bare"):
                ws[name] = c.execute("INSERT INTO workspaces (name, pipeline) VALUES (%s, %s) RETURNING id", (name, name != "bare")).fetchone()[0]
            c.execute("INSERT INTO callout_settings (workspace_id) VALUES (%s)", (ws["a"],))
            c.execute("INSERT INTO whatsapp_numbers (workspace_id, phone_number_id, waba_id, token, connected_via) VALUES (%s, '10123456789', '20123456789', %s, 'admin')", (ws["a"], b"sealed"))
            c.execute("INSERT INTO calendar_connections (workspace_id, refresh_token) VALUES (%s, %s)", (ws["a"], b"sealed"))
            for name, e164 in (("a", "+918000000001"), ("b", "+918000000002")):
                c.execute("INSERT INTO phone_numbers (workspace_id, e164) VALUES (%s, %s)", (ws[name], e164))
        schema(urls)
        health(urls)
        beating(urls)
        seen_by_business(urls, ws["a"], ws["b"], ws["bare"])
        cost(urls)
        real_loops(urls, ws["a"])
        asyncio.run(slow_and_missing(urls, ws["a"]))
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
