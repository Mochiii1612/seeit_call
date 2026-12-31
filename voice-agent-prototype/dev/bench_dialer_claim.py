"""Repeatable benchmark of claim_due_callbacks (S3a-2, 31 Dec 2026): the claim before migration 0088, as 0088 made it, and as 0091 makes it.

    venv/bin/python dev/bench_dialer_claim.py                 # the standard dataset, 40 samples a variant, prints a table
    venv/bin/python dev/bench_dialer_claim.py --check         # also exits 1 if a target is missed (the acceptance numbers below)
    venv/bin/python dev/bench_dialer_claim.py --samples 80 --businesses 100 --calls-each 40 --callbacks-each 10

Needs the laptop's Postgres (dev/compose.yaml); uses three throwaway databases and drops them. Nothing is sent anywhere.

Method. Three databases hold the same data: 60 businesses (default) with 30 queued Pipeline calls and 10 queued call-backs each (1,800 + 600),
all due, in calling hours, all claimable. One claim (100 lines allowed, so one call per business is the limit) is timed on each in turn, so
that machine noise falls on every variant alike, after 3 warm-up rounds; the claimed calls are put back between rounds. A variant is:
  before 0088  the dialer-safety migration rolled back (docs/DIALER_SAFETY_ROLLBACK.sql): the claim of 0052
  as 0088      the claim exactly as migration 0088 made it (docs/DIALER_CLAIM_ROLLBACK.sql puts it back on the current schema)
  as 0091      the claim as migration 0091 makes it
Targets (S3a): median(0091) <= 0.6 x median(0088) and <= 1.5 x median(before 0088); the aim is about 40 ms on this dataset.
The numbers depend on the machine and its load (other sessions use the same Postgres); read the ratios, not the milliseconds.
"""

from __future__ import annotations

import argparse
import statistics
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import psycopg  # noqa: E402

from dashboard.testdb import throwaway_database  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
TARGET_VS_0088 = 0.6
TARGET_VS_BEFORE = 1.5


def claim_time() -> datetime:
    """11:00 India time on the next day that is not a Sunday (inside the default calling hours and days), in UTC."""
    ist = timezone(timedelta(hours=5, minutes=30))
    day = datetime.now(timezone.utc).astimezone(ist) + timedelta(days=1)
    while day.weekday() == 6:
        day += timedelta(days=1)
    return day.replace(hour=11, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def populate(c, businesses: int, calls_each: int, callbacks_each: int) -> None:
    """`businesses` workspaces, each with a live employee and number, `calls_each` queued Pipeline calls (first calls, each for its own
    person and test number) and `callbacks_each` queued call-backs, all due and claimable."""
    total = calls_each + callbacks_each
    c.execute("INSERT INTO workspaces (name) SELECT 'Biz ' || g FROM generate_series(1, %s) g", (businesses,))
    c.execute("UPDATE workspaces SET pipeline = true, pipeline_since = now() WHERE name LIKE 'Biz %%'")
    c.execute("CREATE TEMP TABLE ws AS SELECT id, row_number() over (order by name) AS n FROM workspaces WHERE name LIKE 'Biz %'")
    c.execute("UPDATE workspaces w SET pilot_numbers = ARRAY(SELECT '+919' || lpad(ws.n::text, 3, '0') || lpad(g::text, 5, '0')"
              " FROM generate_series(1, %s) g) FROM ws WHERE ws.id = w.id", (min(total, 50),))
    c.execute("INSERT INTO employees (workspace_id, name, status, job_type) SELECT id, 'Emp', 'live', 'education_placement' FROM ws")
    c.execute("INSERT INTO phone_numbers (workspace_id, e164, employee_id) SELECT ws.id, '+9180' || lpad(ws.n::text, 8, '0'), e.id"
              " FROM ws JOIN employees e ON e.workspace_id = ws.id")
    c.execute("INSERT INTO callout_settings (workspace_id, callbacks_on, on_since) SELECT id, true, now() FROM ws")
    c.execute("INSERT INTO pipeline_people (workspace_id, phone, name, segment, source) SELECT ws.id, x.num, 'P', 'new', 'team'"
              " FROM ws JOIN workspaces w ON w.id = ws.id CROSS JOIN LATERAL unnest(w.pilot_numbers[1:%s]) AS x(num)", (min(calls_each, 50),))
    c.execute("INSERT INTO pipeline_tasks (workspace_id, person_id, kind, title, owner, due_at)"
              " SELECT p.workspace_id, p.id, 'first_call', 'first_call', 'ai', now() - interval '1 hour' FROM pipeline_people p")
    c.execute("INSERT INTO outbound_calls (workspace_id, employee_id, to_number, purpose, status, due_at, consent_at, consent_said,"
              " pipeline_task_id, pipeline_step)"
              " SELECT t.workspace_id, e.id, p.phone, 'pipeline', 'queued', now() - interval '1 hour', now() - interval '2 days', '', t.id, 'first_call'"
              " FROM pipeline_tasks t JOIN pipeline_people p ON p.id = t.person_id JOIN employees e ON e.workspace_id = t.workspace_id")
    if callbacks_each:
        c.execute("INSERT INTO outbound_calls (workspace_id, employee_id, to_number, purpose, status, due_at, consent_at, consent_said)"
                  " SELECT ws.id, e.id, x.num, 'callback', 'queued', now() - interval '1 hour', now() - interval '2 days', 'yes'"
                  " FROM ws JOIN workspaces w ON w.id = ws.id JOIN employees e ON e.workspace_id = ws.id"
                  " CROSS JOIN LATERAL unnest(w.pilot_numbers[%s:%s]) AS x(num)", (min(calls_each, 50) + 1, min(calls_each, 50) + callbacks_each))
    c.execute("ANALYZE")


def variant_sql(name: str) -> str | None:
    """The SQL that turns a fully migrated database (0091 in) into the variant; None for 0091 itself."""
    if name == "as 0088":
        return (ROOT / "docs" / "DIALER_CLAIM_ROLLBACK.sql").read_text(encoding="utf-8")
    if name == "before 0088":
        return (ROOT / "docs" / "DIALER_CLAIM_ROLLBACK.sql").read_text(encoding="utf-8") + (ROOT / "docs" / "DIALER_SAFETY_ROLLBACK.sql").read_text(encoding="utf-8")
    return None


def run(samples: int, warmup: int, businesses: int, calls_each: int, callbacks_each: int, say=print) -> dict[str, list[float]]:
    at = claim_time()
    names = ["before 0088", "as 0088", "as 0091"]
    times: dict[str, list[float]] = {n: [] for n in names}
    with throwaway_database() as u1, throwaway_database() as u2, throwaway_database() as u3:
        dbs = dict(zip(names, (u1, u2, u3)))
        for name, urls in dbs.items():
            with psycopg.connect(urls.admin, autocommit=True) as c:
                sql = variant_sql(name)
                if sql:
                    c.execute(sql)
                populate(c, businesses, calls_each, callbacks_each)
        conns = {n: (psycopg.connect(u.admin, autocommit=True), psycopg.connect(u.dashboard, autocommit=True)) for n, u in dbs.items()}
        try:
            claimed = {}
            for i in range(samples + warmup):
                for n, (admin, dash) in conns.items():          # alternate: noise falls on every variant alike
                    admin.execute("UPDATE outbound_calls SET status = 'queued', closed_at = NULL, attempts = 0, last_try_at = NULL, result = ''"
                                  " WHERE status = 'calling'")
                    t0 = time.perf_counter()
                    rows = dash.execute("SELECT * FROM claim_due_callbacks(%s, 1000, 0, false)", (at,)).fetchall()
                    ms = (time.perf_counter() - t0) * 1000
                    claimed[n] = len(rows)
                    if i >= warmup:
                        times[n].append(ms)
        finally:
            for a, d in conns.values():
                a.close(), d.close()
    say(f"dataset: {businesses} businesses, {businesses * calls_each} queued Pipeline calls + {businesses * callbacks_each} call-backs; {samples} samples each after "
        f"{warmup} warm-ups; claimed per round: {claimed}")
    return times


def summary(times: dict[str, list[float]]) -> dict[str, tuple[float, float]]:
    return {n: (statistics.median(t), sorted(t)[max(0, int(len(t) * 0.95) - 1)]) for n, t in times.items()}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--samples", type=int, default=40)
    ap.add_argument("--warmup", type=int, default=3)
    ap.add_argument("--businesses", type=int, default=60)
    ap.add_argument("--calls-each", type=int, default=30)
    ap.add_argument("--callbacks-each", type=int, default=10)
    ap.add_argument("--check", action="store_true", help="exit 1 if a target is missed")
    a = ap.parse_args()
    times = run(a.samples, a.warmup, a.businesses, a.calls_each, a.callbacks_each)
    s = summary(times)
    print(f"{'variant':14s} {'median ms':>10s} {'p95 ms':>9s} {'min':>7s} {'max':>7s}  n")
    for n, t in times.items():
        print(f"{n:14s} {s[n][0]:10.1f} {s[n][1]:9.1f} {min(t):7.1f} {max(t):7.1f}  {len(t)}")
    r88, rbefore = s["as 0091"][0] / s["as 0088"][0], s["as 0091"][0] / s["before 0088"][0]
    print(f"0091 / 0088 = {r88:.2f} (target <= {TARGET_VS_0088});  0091 / before 0088 = {rbefore:.2f} (target <= {TARGET_VS_BEFORE});"
          f"  0088 / before = {s['as 0088'][0] / s['before 0088'][0]:.2f};  p95 0091 / p95 0088 = {s['as 0091'][1] / s['as 0088'][1]:.2f}")
    ok = r88 <= TARGET_VS_0088 and rbefore <= TARGET_VS_BEFORE
    print("targets met" if ok else "TARGETS MISSED")
    return 1 if a.check and not ok else 0


if __name__ == "__main__":
    sys.exit(main())
