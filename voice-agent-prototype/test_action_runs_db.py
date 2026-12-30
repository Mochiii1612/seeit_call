"""action_runs (migrations/0082, Phase 2b) in a real throwaway Postgres: what the table accepts and refuses, who can read
and write it, how it is isolated between businesses, how it lives and dies with its call, that writing it can never
cost a call anything, and that the rollback script works. Needs the laptop's Postgres (dev/compose.yaml); makes and
drops its own database. Nothing paid, no network.

    python test_action_runs_db.py
"""

import asyncio
import json
import os
import sys
import tempfile
import time
from pathlib import Path

from call_fakes import FakeLLM  # noqa: E402,F401  (sets fake keys first)

import psycopg  # noqa: E402
from psycopg import errors as pgerr  # noqa: E402

from dashboard import import_employee  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from test_employee_import import example_employee  # noqa: E402
from voice_agent import action_tracking, call_records  # noqa: E402
from voice_agent.action_tracking import ActionRun  # noqa: E402
from voice_agent.call_records import CallWriter, record_from, write, write_action_runs  # noqa: E402

failures = 0
ROOT = Path(__file__).resolve().parent
NUMBER_A, NUMBER_B = "+918000000001", "+918000000002"
T0 = float(int(time.time()) - 3600)


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:400]}" if detail != "" and not ok else ""))


def call_dict(call_id: str, callee: str) -> dict:
    return {"id": call_id, "caller": "919800000001", "callee": callee.removeprefix("+91"), "started": T0, "ended": T0 + 75,
            "turns": [{"n": 1, "at": T0 + 6, "transcript": "Do you do rooftop solar?", "language": "en",
                       "reply": "Yes, we do.", "guards": []}],
            "details": [{"key": "name", "label": "Name", "value": "Ravi"}]}


def runs() -> tuple:
    return (
        ActionRun("model.web_search", "succeeded", T0 + 7, 640, result_summary="3 result(s)", turn_no=1, dedupe_key="search:1:1"),
        ActionRun("model.web_search", "timed_out", T0 + 20, 3000, error_category="timeout", result_summary="timeout after 3 s",
                  error_detail="the provider did not answer in time", turn_no=2, dedupe_key="search:2:2"),
        ActionRun("postcall.extract_details", "succeeded", T0 + 76, 900, result_summary="1 detail(s) noted", dedupe_key="details"),
    )


def record(call_id: str, number: str, acts=(), **kw):
    return record_from(call_dict(call_id, number), provider="vobiz", greeting="Hello.", language="en-IN",
                       end_reason="caller hung up", outcome="call_back", actions=acts, tracked=bool(acts), **kw)


def rows(urls, sql: str, *args):
    with psycopg.connect(urls.admin) as conn:
        return conn.execute(sql, args).fetchall()


def refused(url: str, sql: str, *args, ws=None, error=psycopg.Error) -> bool:
    """Whether the statement is refused, as the role in `url`, inside workspace `ws` if given."""
    with psycopg.connect(url) as conn:
        try:
            if ws:
                conn.execute("SELECT set_config('app.workspace_id', %s, true)", (str(ws),))
            conn.execute(sql, args)
            return False
        except error:
            return True


async def writing(urls, ids_a, ids_b) -> None:
    print("what the agent writes after a call's record")
    said = await write(urls.agent, record("CALL-A1", NUMBER_A, runs()))
    check("the call's record is written as before", said.startswith("written"), said)
    said = await write_action_runs(urls.agent, record("CALL-A1", NUMBER_A, runs()), 42.0)
    check("then its action runs, three plus the record's own", said == "action runs: 4 written", said)
    got = rows(urls, "SELECT a.capability_id, a.status, a.error_category, a.turn_no, a.duration_ms, a.result_summary,"
                     " a.error_detail, a.workspace_id, a.employee_id, a.correlation_id = c.id, a.dedupe_key LIKE c.id::text || ':%%'"
                     " FROM action_runs a JOIN calls c ON c.id = a.call_id WHERE c.provider_call_id = 'CALL-A1'"
                     " ORDER BY a.started_at")
    check("each is there, in the call's workspace and employee, correlated to the call",
          [(r[0], r[1], r[2]) for r in got] == [
              ("model.web_search", "succeeded", None), ("model.web_search", "timed_out", "timeout"),
              ("postcall.extract_details", "succeeded", None), ("postcall.call_record", "succeeded", None)]
          and all(r[7] == ids_a["workspace_id"] and r[8] == ids_a["employee_id"] and r[9] and r[10] for r in got), got)
    check("with a short safe sentence and no error text on a success",
          got[0][5] == "3 result(s)" and got[0][6] is None and got[1][6] == "the provider did not answer in time", got)
    again = await write_action_runs(urls.agent, record("CALL-A1", NUMBER_A, runs()), 42.0)
    check("writing the same runs again changes nothing", again == "action runs: 0 written"
          and rows(urls, "SELECT count(*) FROM action_runs")[0][0] == 4, again)
    again = await write(urls.agent, record("CALL-A1", NUMBER_A, runs()))
    check("a repeat of the call's own write is 'already written' (so the writer tracks nothing for it)",
          again == "already written", again)

    print("\na call we placed: the outbound queue row is the correlation id")
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        queued = conn.execute("INSERT INTO outbound_calls (workspace_id, employee_id, to_number, status, due_at, consent_at)"
                              " VALUES (%s, %s, '+919800000001', 'calling', now(), now()) RETURNING id",
                              (ids_a["workspace_id"], ids_a["employee_id"])).fetchone()[0]
    r = record("CALL-A2", NUMBER_A, runs()[:1], direction="outbound", outbound_id=str(queued), outbound_purpose="callback")
    await write(urls.agent, r)
    said = await write_action_runs(urls.agent, r)
    got = rows(urls, "SELECT a.correlation_id, c.id FROM action_runs a JOIN calls c ON c.id = a.call_id WHERE c.provider_call_id = 'CALL-A2'")
    check("its runs carry the queue row's id, not the call's", said == "action runs: 2 written" and got
          and all(g[0] == queued and g[0] != g[1] for g in got), (said, got))
    from voice_agent.call_records import _uuid_or
    check("a queue id that is not a uuid falls back to the call's own id", _uuid_or("not-a-uuid", "FALLBACK") == "FALLBACK"
          and _uuid_or(None, "F") == "F")

    print("\nwhat it does not write")
    check("a call that is not in Postgres: nothing",
          (await write_action_runs(urls.agent, record("NOT-THERE", NUMBER_A, runs()))).startswith("action runs: not written"))
    check("a call to a number no workspace has: nothing",
          (await write_action_runs(urls.agent, record("CALL-X", "+910000000009", runs()))).startswith("action runs: not written"))
    check("a call with no runs and tracking off: nothing", await write_action_runs(urls.agent, record("CALL-A1", NUMBER_A)) == "no action runs")

    await write(urls.agent, record("CALL-B1", NUMBER_B, runs()[:2]))
    await write_action_runs(urls.agent, record("CALL-B1", NUMBER_B, runs()[:2]))


def isolation(urls, ids_a, ids_b) -> None:
    print("\nisolation between two businesses")
    a, b = ids_a["workspace_id"], ids_b["workspace_id"]

    def seen(ws):
        with psycopg.connect(urls.dashboard) as conn:
            if ws is not None:
                conn.execute("SELECT set_config('app.workspace_id', %s, true)", (str(ws),))
            return conn.execute("SELECT DISTINCT workspace_id FROM action_runs").fetchall(), conn.execute("SELECT count(*) FROM action_runs").fetchone()[0]

    got_a, n_a = seen(a)
    got_b, n_b = seen(b)
    check("the dashboard in A sees A's rows and only A's", got_a == [(a,)] and n_a == 6, (got_a, n_a))
    check("in B, only B's", got_b == [(b,)] and n_b == 3, (got_b, n_b))
    check("outside a workspace: none", seen(None) == ([], 0))
    check("a stale or random workspace: none", seen("00000000-0000-0000-0000-000000000000")[1] == 0)
    with psycopg.connect(urls.dashboard) as conn:
        try:
            conn.execute("SELECT set_config('app.workspace_id', 'garbage', true)")
            garbage = conn.execute("SELECT count(*) FROM action_runs").fetchone()[0]
        except psycopg.Error:
            garbage = 0
    check("a garbage workspace setting: none (or an error)", garbage == 0)
    check("the dashboard cannot write, update or delete", all(refused(urls.dashboard, sql, ws=a) for sql in (
        "INSERT INTO action_runs (workspace_id, call_id, capability_id, correlation_id, status, started_at, finished_at, dedupe_key)"
        " SELECT workspace_id, call_id, capability_id, correlation_id, status, started_at, finished_at, 'x' FROM action_runs",
        "UPDATE action_runs SET status = 'failed'", "DELETE FROM action_runs", "TRUNCATE action_runs")))
    check("the agent cannot read, update or delete", all(refused(urls.agent, sql, ws=a) for sql in (
        "SELECT * FROM action_runs", "SELECT count(*) FROM action_runs", "UPDATE action_runs SET status = 'failed'",
        "DELETE FROM action_runs", "TRUNCATE action_runs")))
    ins = ("INSERT INTO action_runs (workspace_id, call_id, capability_id, correlation_id, status, started_at, finished_at,"
           " dedupe_key) VALUES (%s, %s, 'postcall.recordings', %s, 'succeeded', now(), now(), %s)")
    call_a = rows(urls, "SELECT id FROM calls WHERE workspace_id = %s LIMIT 1", a)[0][0]
    check("the agent in A cannot write a row for B", refused(urls.agent, ins, b, call_a, call_a, "k1", ws=a))
    call_b = rows(urls, "SELECT id FROM calls WHERE workspace_id = %s LIMIT 1", b)[0][0]
    check("row-level security alone stops the agent in A writing a row for B, even for B's real call",
          refused(urls.agent, ins, b, call_b, call_b, "k6", ws=a, error=pgerr.InsufficientPrivilege)
          and not refused(urls.agent, ins, b, call_b, call_b, "k7", ws=b))
    check("the agent in A cannot write a row for B's call (composite foreign key)",
          refused(urls.admin, ins, b, call_a, call_a, "k2", error=pgerr.ForeignKeyViolation))
    check("with no workspace set the agent cannot write at all", refused(urls.agent, ins, a, call_a, call_a, "k3"))
    check("the agent in A can write a row of its own (the happy path of the same statement)",
          not refused(urls.agent, ins, a, call_a, call_a, "k4", ws=a))
    check("the employee must be the same workspace's too",
          refused(urls.admin, "INSERT INTO action_runs (workspace_id, employee_id, call_id, capability_id, correlation_id, status,"
                  " started_at, finished_at, dedupe_key) VALUES (%s, %s, %s, 'postcall.recordings', %s, 'succeeded', now(), now(), 'k5')",
                  a, ids_b["employee_id"], call_a, call_a, error=pgerr.ForeignKeyViolation))
    priv = rows(urls, "SELECT grantee, privilege_type FROM information_schema.role_table_grants WHERE table_name = 'action_runs'"
                      " AND grantee <> 'callvilo_owner' ORDER BY 1, 2")
    check("grants: INSERT for the agent, SELECT for the dashboard, nothing else, nothing for PUBLIC",
          priv == [("callvilo_agent", "INSERT"), ("callvilo_dashboard", "SELECT")], priv)
    flags = rows(urls, "SELECT relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname = 'action_runs'")
    pol = rows(urls, "SELECT cmd FROM pg_policies WHERE tablename = 'action_runs' ORDER BY 1")
    check("row-level security is enabled and forced; policies only to read and add", flags == [(True, True)]
          and pol == [("INSERT",), ("SELECT",)], (flags, pol))


def constraints(urls, ids_a) -> None:
    print("\nthe table's own refusals (the second wall behind the agent's cleaning)")
    a = ids_a["workspace_id"]
    call_a = rows(urls, "SELECT id FROM calls WHERE workspace_id = %s LIMIT 1", a)[0][0]
    base = dict(workspace_id=a, call_id=call_a, capability_id="postcall.recordings", correlation_id=call_a, status="succeeded",
                error_category=None, turn_no=None, duration_ms=10, result_summary="ok", error_detail=None, dedupe_key="c0",
                started_at="now()", finished_at="now()")
    n = [0]

    def tries(**change) -> bool:
        row = {**base, **change}
        n[0] += 1
        row["dedupe_key"] = change.get("dedupe_key", f"c{n[0]}")
        cols = [c for c in row if c not in ("started_at", "finished_at")]
        sql = (f"INSERT INTO action_runs ({', '.join(cols)}, started_at, finished_at) VALUES ({', '.join(['%s'] * len(cols))},"
               f" {row['started_at'] if 'now' in row['started_at'] else '%s'}, {row['finished_at'] if 'now' in row['finished_at'] else '%s'})")
        params = [row[c] for c in cols] + [x for x in (row["started_at"], row["finished_at"]) if "now" not in x]
        with psycopg.connect(urls.admin, autocommit=True) as conn:
            try:
                conn.execute(sql, params)
                return True
            except psycopg.Error:
                return False

    check("a plain valid row is accepted", tries())
    bad = {
        "an unknown status": dict(status="running"),
        "an unknown category": dict(status="failed", error_category="oops"),
        "a success with a category": dict(error_category="timeout"),
        "a failure without a category": dict(status="failed"),
        "a success with error text": dict(error_detail="x"),
        "a capability id with capitals": dict(capability_id="Model.Web_Search"),
        "a capability id with no dot": dict(capability_id="websearch"),
        "a capability id over 80 characters": dict(capability_id="a." + "b" * 90),
        "a negative duration": dict(duration_ms=-1),
        "an hour and a second": dict(duration_ms=3_600_001),
        "a turn number out of range": dict(turn_no=10_001),
        "a dedupe key with a space": dict(dedupe_key="a b"),
        "a dedupe key with a quote": dict(dedupe_key="a'b"),
        "an empty dedupe key": dict(dedupe_key=""),
        "finished before it started": dict(started_at="2030-01-01", finished_at="2029-01-01"),
        "a summary over 200 characters": dict(result_summary="x" * 201),
        "an error over 500 characters": dict(status="failed", error_category="provider_error", error_detail="x" * 501),
        "a phone number in the summary": dict(result_summary="called 9876543210"),
        "an email in the summary": dict(result_summary="mail me at a@b.example"),
        "an address in the summary": dict(result_summary="see https://x.example"),
        "a bearer word in the summary": dict(result_summary="Bearer abc"),
        "a token word in the error": dict(status="failed", error_category="provider_error", error_detail="the TOKEN was refused"),
        "an api key word in the error": dict(status="failed", error_category="provider_error", error_detail="bad api_key"),
        "a password word": dict(result_summary="password reset"),
        "an sk- key": dict(result_summary="sk-abc123"),
        "a secret word in the error": dict(status="failed", error_category="provider_error", error_detail="Secret"),
    }
    for label, change in bad.items():
        check(f"refused: {label}", not tries(**change))
    check("a six-digit number is fine (a count, a status code, a timing)", tries(result_summary="HTTP 429 after 123456 ms"))
    check("a duplicate (workspace, capability, key) is refused by the table", not tries(dedupe_key="c1"))

    print("\nthe agent's cleaning agrees with the table")
    nasty = ["called 9876543210", "mail a@b.example", "https://x.example", "Bearer abc", "the token", "API-KEY", "api key", "sk-123",
             "secret", "password", "x" * 600, "ok  fine\n\ttext"]
    for text in nasty:
        c = action_tracking.clean(text, 200)
        check(f"clean({text[:22]!r}) is something the table accepts", c == "" or tries(result_summary=c), c)
    check("a long number, an @, ://, a secret word are removed whole, not half-hidden",
          all(action_tracking.clean(t, 200) == "" for t in nasty[:9]))


def lifetime(urls, ids_a) -> None:
    print("\na run lives and dies with its call, and no delete privilege is needed")
    a = ids_a["workspace_id"]
    before = rows(urls, "SELECT count(*) FROM action_runs WHERE workspace_id = %s", a)[0][0]
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        conn.execute("UPDATE calls SET started_at = now() - interval '100 days' WHERE provider_call_id = 'CALL-A2'")
    gone = psycopg.connect(urls.agent, autocommit=True).execute("SELECT * FROM prune_call_data(90)").fetchone()
    after = rows(urls, "SELECT count(*) FROM action_runs WHERE workspace_id = %s", a)[0][0]
    check("the 90-day prune (run as the agent, who has no delete grant on action_runs) removes the call's runs through the foreign key",
          gone[0] == 1 and before - after == 2 and rows(urls, "SELECT count(*) FROM action_runs a JOIN calls c ON c.id = a.call_id"
                                                           " WHERE c.provider_call_id = 'CALL-A2'")[0][0] == 0, (gone, before, after))
    check("the other calls' runs stay", rows(urls, "SELECT count(*) FROM action_runs a JOIN calls c ON c.id = a.call_id"
                                                   " WHERE c.provider_call_id = 'CALL-A1'")[0][0] >= 4)
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        conn.execute("UPDATE action_runs SET employee_id = employee_id")  # (a no-op; the owner can, the app roles cannot)
        try:
            conn.execute("DELETE FROM employees WHERE id = %s", (ids_a["employee_id"],))
            deleted = True
        except psycopg.Error:
            deleted = False
        left = conn.execute("SELECT count(*), count(employee_id) FROM action_runs WHERE workspace_id = %s", (a,)).fetchone()
    check("deleting an employee keeps its runs and clears their employee (or other rows still need the employee)",
          (deleted and left[0] > 0 and left[1] == 0) or not deleted, (deleted, left))


async def failing(urls, ids_a) -> None:
    print("\nwriting the runs can never cost a call anything")
    writer = CallWriter(urls.agent)
    writer.start()
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        conn.execute("REVOKE INSERT ON action_runs FROM callvilo_agent")
    try:
        r = record("CALL-F1", NUMBER_A, runs(), version_used=True, charge=True)
        writer.submit(r)
        await asyncio.wait_for(writer.queue.join(), 10)
    finally:
        with psycopg.connect(urls.admin, autocommit=True) as conn:
            conn.execute("GRANT INSERT ON action_runs TO callvilo_agent")
    got = rows(urls, "SELECT c.id, (SELECT count(*) FROM transcript_turns t WHERE t.call_id = c.id),"
                     " (SELECT count(*) FROM leads l WHERE l.call_id = c.id), (SELECT count(*) FROM credit_ledger g WHERE g.call_id = c.id AND g.kind = 'call_charge'),"
                     " (SELECT count(*) FROM action_runs a WHERE a.call_id = c.id) FROM calls c WHERE provider_call_id = 'CALL-F1'")
    check("the table refusing the agent: the call, its turns, its lead and its charge are all there, once",
          len(got) == 1 and got[0][1:] == (3, 1, 1, 0), got)
    check("it was counted and logged, not retried, and the writer carried on",
          writer.track_dropped == 1 and writer.written == 1 and writer.dropped == 0, (writer.track_dropped, writer.written, writer.dropped))

    print("\na tracking write that hangs")
    old = call_records.TRACK_TIMEOUT_S
    call_records.TRACK_TIMEOUT_S = 0.5
    locker = psycopg.connect(urls.admin, autocommit=False)
    locker.execute("LOCK TABLE action_runs IN ACCESS EXCLUSIVE MODE")
    try:
        began = time.monotonic()
        writer.submit(record("CALL-F2", NUMBER_A, runs(), version_used=True, charge=True))
        await asyncio.wait_for(writer.queue.join(), 10)
        waited = time.monotonic() - began
    finally:
        locker.rollback()
        locker.close()
        call_records.TRACK_TIMEOUT_S = old
    got = rows(urls, "SELECT (SELECT count(*) FROM leads l WHERE l.call_id = c.id), (SELECT count(*) FROM credit_ledger g WHERE g.call_id = c.id AND g.kind = 'call_charge')"
                     " FROM calls c WHERE provider_call_id = 'CALL-F2'")
    check("the call and its charge are written, and the writer is back within the tracking limit", got == [(1, 1)] and waited < 5, (got, waited))
    check("counted as dropped", writer.track_dropped == 2, writer.track_dropped)
    writer.submit(record("CALL-F3", NUMBER_A, runs()[:1]))
    await asyncio.wait_for(writer.queue.join(), 10)
    check("and the next call is written and tracked as normal", writer.track_written >= 1
          and rows(urls, "SELECT count(*) FROM action_runs a JOIN calls c ON c.id = a.call_id WHERE c.provider_call_id = 'CALL-F3'")[0][0] == 2)

    print("\na run the table refuses does not stop the others")
    keep = action_tracking.valid
    action_tracking.valid = lambda run: True  # the agent's own wall let it through: only the table's is left
    try:
        bad = ActionRun("model.web_search", "succeeded", T0, 5, result_summary="the token is here", dedupe_key="search:9:1")
        await write(urls.agent, record("CALL-F4", NUMBER_A))
        said = await write_action_runs(urls.agent, record("CALL-F4", NUMBER_A, (bad, runs()[0])))
    finally:
        action_tracking.valid = keep
    check("one refused by the table, the others written", said == "action runs: 2 written, 1 refused", said)
    check("and the agent's own check drops it before the table is asked", not keep(bad))

    print("\nthe feature rolled back while the flag is still on")
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        conn.execute((ROOT / "docs" / "ACTION_RUNS_ROLLBACK.sql").read_text(encoding="utf-8"))
        gone = conn.execute("SELECT to_regclass('action_runs')").fetchone()[0]
    check("the rollback script drops the table", gone is None)
    writer.submit(record("CALL-F5", NUMBER_A, runs()))
    await asyncio.wait_for(writer.queue.join(), 10)
    got = rows(urls, "SELECT (SELECT count(*) FROM leads l WHERE l.call_id = c.id) FROM calls c WHERE provider_call_id = 'CALL-F5'")
    check("a call written with the table gone is still written; its runs are counted dropped", got == [(1,)] and writer.track_dropped == 3,
          (got, writer.track_dropped))
    check("the rest of the schema is untouched: the calls, leads and ledger are still there",
          rows(urls, "SELECT count(*) FROM calls")[0][0] >= 6 and rows(urls, "SELECT count(*) FROM credit_ledger WHERE kind = 'call_charge'")[0][0] == 2)
    await writer.stop()


def main() -> None:
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        example_employee(Path(tmp))
        os.environ["EMPLOYEES_DIR"] = tmp
        ids_a = import_employee.load(urls.admin, import_employee.export("examplesolar"), owner_email="a@example.com", number=NUMBER_A)
        ids_b = import_employee.load(urls.admin, import_employee.export("examplesolar"), owner_email="b@example.com", number=NUMBER_B)
        with psycopg.connect(urls.admin, autocommit=True) as conn:  # a balance, so a call can be charged
            conn.execute("INSERT INTO credit_ledger (workspace_id, kind, amount_paise, note, actor) VALUES (%s, 'adjustment', 500000, 'test', 'admin')",
                         (ids_a["workspace_id"],))
        asyncio.run(writing(urls, ids_a, ids_b))
        isolation(urls, ids_a, ids_b)
        constraints(urls, ids_a)
        lifetime(urls, ids_a)
        asyncio.run(failing(urls, ids_a))
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
