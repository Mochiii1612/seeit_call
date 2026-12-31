"""Dialer safety (migrations/0088): the claim's lock, and every row lock and transaction it took, are gone BEFORE the request to Vobiz.

The claim and Pause / Stop / Resume share one transaction-level advisory lock (pipeline_control_lock) so a change that has committed is seen by
every later claim. That is only safe if the claim lets go of it the moment it returns: a provider request can take seconds, and nothing may be
held open (a lock, a row, a transaction) while it is in flight. This runs the real dial_once with a fake provider whose make_call LOOKS at the
database from another connection while the request is "in flight":

  * no advisory lock is held by anybody
  * no session of the dashboard's role is idle in a transaction or running a statement
  * another claim, Pause and the lock itself are answered at once (not after the request)
  * the claimed queue row is 'calling', committed (visible to a different connection), and not locked (a FOR UPDATE NOWAIT on it succeeds)

No network, nothing dialled (a MockCalls subclass). Needs the laptop's Postgres.

    python test_dialer_lock_release.py
"""
import asyncio
import sys
import time
from datetime import datetime, timedelta, timezone

import psycopg

from test_dialer_safety import APP_SECRET, BASE, Business, admin, as_dashboard, claim, run  # noqa: F401
import test_dialer_safety as base
from dashboard import dialer
from dashboard.otp import FakeSender
from dashboard.testdb import throwaway_database
from dashboard.web import create_app
from dashboard.whatsapp_api import MockGraph
from dashboard.whatsapp_brain import FakeBrain
from fastapi.testclient import TestClient
from test_dashboard_auth import settings
from test_pipeline_calls import weekday_at

failures = 0
LOCK = 7316101      # pipeline_control_lock()'s key (migrations/0088)


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:500]}" if detail != "" and not ok else ""))


def main() -> int:
    with throwaway_database() as urls:
        sender = FakeSender()
        config = settings(urls.dashboard, META_APP_SECRET=APP_SECRET, WHATSAPP_VERIFY_TOKEN="verify-word-for-tests-1234", META_APP_ID="123456789")
        app = create_app(config, sender=sender, graph=MockGraph(), brain=FakeBrain(), watch_whatsapp=False, watch_notices=False, watch_pipeline=False)
        with TestClient(app) as client:
            base.APP = client
            a = Business(urls, app, sender, 1)
            at = weekday_at(datetime.now(timezone.utc) + timedelta(days=1), 11)
            rid = a.new_run()
            _, task = a.person(run_id=rid)
            a.queue(at)
            seen: dict = {}

            class Probe(dialer.MockCalls):
                mode = "live"

                async def make_call(self, body):
                    def look():
                        out = {}
                        began = time.monotonic()
                        out["advisory"] = admin(urls, "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory' AND classid = 0 AND objid = %s", LOCK)[0][0]
                        out["busy_sessions"] = admin(urls, "SELECT count(*) FROM pg_stat_activity WHERE datname = current_database() AND usename = 'callvilo_dashboard'"
                                                          " AND state IN ('idle in transaction', 'idle in transaction (aborted)', 'active') AND pid <> pg_backend_pid()")[0][0]
                        out["row"] = admin(urls, "SELECT status, attempts FROM outbound_calls WHERE pipeline_task_id = %s", task)[0]
                        with psycopg.connect(urls.admin, autocommit=False) as c:
                            try:
                                c.execute("SELECT 1 FROM outbound_calls WHERE pipeline_task_id = %s FOR UPDATE NOWAIT", (task,)).fetchall()
                                out["row_locked"] = False
                            except psycopg.errors.LockNotAvailable:
                                out["row_locked"] = True
                            c.rollback()
                        out["other_claim"] = claim(urls, at)
                        with psycopg.connect(urls.dashboard, autocommit=False) as c:
                            c.execute("SELECT pipeline_control_lock()")      # would wait here if the claim still held it
                            c.commit()
                        out["control_ms"] = (time.monotonic() - began) * 1000
                        return out
                    seen.update(await asyncio.to_thread(look))
                    seen["in_flight_ms"] = 600
                    await asyncio.sleep(0.6)                             # the request itself
                    return await super().make_call(body)

            calls = Probe()
            began = time.monotonic()
            out = run(urls, lambda d: dialer.dial_once(d, calls, config, None, now=at))
            total = time.monotonic() - began
        print("\nwhile the request to Vobiz is in flight")
        check("the call was claimed and placed", len(calls.placed) == 1 and any("placed" in w for _, w in out), out)
        check("no advisory lock is held by any session", seen.get("advisory") == 0, seen)
        check("no dashboard session is idle in a transaction or running a statement", seen.get("busy_sessions") == 0, seen)
        check("the claimed row is committed ('calling', try 1) and visible to another connection", seen.get("row") == ("calling", 1), seen.get("row"))
        check("the row is not locked: a FOR UPDATE NOWAIT from another connection succeeds", seen.get("row_locked") is False)
        check("another claim is answered at once and gets nothing (one business, one call)", seen.get("other_claim") == [])
        check("Pause's lock is taken without waiting for the request (well under its 600 ms)", seen.get("control_ms", 9999) < 400, seen.get("control_ms"))
        check("the whole pass took about the request's time, not more (nothing waited on the database)", total < 3, total)
    print(f"\n{'all passed' if not failures else f'{failures} FAILED'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
