"""The phone agent's own loops with TASK_OBSERVE=1 (voice_agent/task_observe.py, Phase 2c-1), on the real agent
(exotel_app.build_app("agent")) in its own thread against a throwaway Postgres, with the stand-ins test_two_calls.py uses.
No call is made: it starts the agent, lets its loops run, stops it, and reads what they noted. Needs the laptop's Postgres.

    python test_task_observe_agent.py
"""

import os
import sys
import tempfile
import time
from pathlib import Path

import psycopg

import test_two_calls as t2  # noqa: E402  (fake keys, the app's stand-ins)
from dashboard import import_employee  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from test_employee_import import example_employee  # noqa: E402

failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:500]}" if detail != "" and not ok else ""))


def rows(urls) -> dict:
    with psycopg.connect(urls.admin) as c:
        return {(r[0], r[1], r[2]): r[3:] for r in c.execute(
            "SELECT process, worker_id, step, passes, failures, worker_health(every_s, last_pass_at, last_ok_at, last_fail_at, consecutive_failures,"
            " stopped_at, first_seen_at, now()) FROM worker_state").fetchall()}


def main() -> None:
    t2.patch_app()
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        example_employee(Path(tmp))
        base = {"EMPLOYEES_DIR": tmp, "AGENT_DATABASE_URL": urls.agent, "CALLS_TO_PG": "1", "ROUTING": "db", "CREDITS": "1"}
        greeting = t2.ASSETS / "phone_greeting.wav"
        os.environ.update(base)
        greeting_path = Path(tmp) / "examplesolar" / t2.greeting_file(import_employee.export("examplesolar")["settings"]["greeting"], "sarvam")
        greeting_path.write_bytes(greeting.read_bytes())
        import_employee.load(urls.admin, import_employee.export("examplesolar"), owner_email="o@example.com", number="+918000000001")

        print("flag off")
        os.environ.pop("TASK_OBSERVE", None)
        with t2.Server():
            time.sleep(3.0)
        check("the agent's loops run and not one row is written", rows(urls) == {})

        print("\nflag on")
        os.environ["TASK_OBSERVE"] = "1"
        with t2.Server():
            time.sleep(3.0)
            live = rows(urls)
        want = {("agent", "worker.agent_routing", "warm"), ("agent", "worker.agent_retention", "prune"), ("agent", "worker.agent_number_rent", "")}
        check("while it ran: routing warm-up, retention and rent have each reported", want <= set(live), want - set(live))
        check("only the agent's workers, written as the agent's", {k[0] for k in live} == {"agent"} and all(k[1].startswith("worker.agent_") for k in live), set(live))
        check("every pass counted, none failed, all running", all(v[0] >= 1 and v[1] == 0 and v[2] == "running" for v in live.values()), live)
        check("the Phase 1 reporter's own heartbeat is not repeated here", ("agent", "worker.agent_runtime_report", "") not in live)
        after = rows(urls)
        check("once the agent has stopped, each is marked stopped", all(v[2] == "stopped" for v in after.values()) and set(after) >= want,
              {k: v for k, v in after.items() if v[2] != "stopped"})

        print("\nthe flag on, the table missing (rolled back): the agent still starts and its loops run")
        with psycopg.connect(urls.admin, autocommit=True) as c:
            c.execute((Path(__file__).resolve().parent / "docs" / "TASK_OBSERVE_ROLLBACK.sql").read_text(encoding="utf-8"))
        with t2.Server() as server:
            time.sleep(2.5)
            alive = server.thread.is_alive()
        check("the agent serves with nothing to write to", alive)
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
