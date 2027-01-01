"""Dialer claim, S3a-2 (31 Dec 2026, migrations/0091): claim_due_callbacks asks pipeline_call_hold about the rows it reaches, not about every queued
call, and does exactly what the claim of migration 0088 did.

  1  the migration is the 0088 function plus exactly two designed edits (and nothing else: no table, column, index or grant); its signature,
     SECURITY DEFINER, search_path and grants are those of 0088; the rollback holds the 0088 body word for word
  2  DIFFERENTIAL: a test-only copy of the 0088 function (cut out of migration 0088 itself, renamed claim_due_callbacks_ref, never retyped) and the
     new one are run on identical states, each in a transaction that is rolled back, and every row they leave is compared: the claimed set and its
     order, every outbound row (status, closed time, tries, last try, number it is to be dialled from, provider id, answered time, result text, due
     time), every campaign (status, paused reason, finished time) and every activity-log line. Over hand-built states for each branch (the
     all-clear call, a closed, cancelled, team's, deleted or no-contact to-do, a stopped, paused or running run, a switched-off rule, the
     do-not-call list, a number off the pilot list, a stopped campaign, a stuck call, give-ups at 3 days, 7 days and call_by, retry gaps, calling
     hours and days, one call per business, ringing calls, credit) AND over 150 random states, each claimed several ways (lines allowed, credit check on and off)
  3  the expected outcomes of the hand-built states are asserted on the NEW function directly too (two functions that agreed and were both wrong
     would pass 2)
  4  safety, on the new function: four connections claiming at once (never two calls for one business), a second claim waits for the first, a
     Pause, a Stop, a closed to-do or a switched-off rule between the claim and the release leaves the call unplaced and the try uncounted, a
     ringing call is never claimed again and counts against its business, no claim leaves a lock or an open transaction
  5  the cost: the number of times pipeline_call_hold is called by one claim (counted by Postgres, not timed): about 3,600 before, a few dozen now,
     and, on the same data in the same database, the new claim is not slower than the old (a loose guard; the acceptance numbers are measured by
     dev/bench_dialer_claim.py --check)
  6  the migration on top of 0090 changes only that function; the rollback restores the 0088 function exactly, runs twice, re-applies, and works in
     either order with the S1 and S2 rollbacks; run after the dialer-safety rollback it is the wrong order, and the file says so

No network, no key, nothing dialled (the function only marks rows). Needs the laptop's Postgres (dev/compose.yaml).

    python test_dialer_claim.py
"""

import json
import random
import re
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import psycopg

import test_automation_centre_s1 as s1
from dashboard.testdb import throwaway_database

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "dev"))
import bench_dialer_claim as bench  # noqa: E402

failures = 0
FN = re.compile(r"(CREATE OR REPLACE FUNCTION claim_due_callbacks.*?END \$\$;)", re.S)
IST = timezone(timedelta(hours=5, minutes=30))


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:600]}" if detail != "" and not ok else ""))


def body(path: str) -> str:
    return FN.search((ROOT / path).read_text(encoding="utf-8")).group(1)


FN_0088, FN_0091 = body("dashboard/migrations/0088_dialer_safety.sql"), body("dashboard/migrations/0091_dialer_claim.sql")
# The three edits of the migration, exactly (the same strings the migration was cut from).
EDITS = [
    ("""    UPDATE outbound_calls o SET status = 'cancelled', closed_at = p_now,
           result = CASE pipeline_call_hold(o.workspace_id, o.pipeline_task_id) WHEN 'stopped' THEN 'Stopped'
                    ELSE 'The to-do was closed' END
    WHERE o.status = 'queued' AND o.purpose = 'pipeline'
      AND pipeline_call_hold(o.workspace_id, o.pipeline_task_id) IN ('gone', 'no_contact', 'stopped');""",
     """    -- (0091) Only a row with NO all-clear to-do (open, the AI's, its person reachable, its run not stopped) can be held as gone, no_contact or
    -- stopped, which is exactly what the first three branches of pipeline_call_hold say; the other rows skip the function. (A CASE, not two
    -- ANDed conditions: Postgres orders conditions by estimated cost and would run the function first, for every row, which is what this avoids.)
    UPDATE outbound_calls o SET status = 'cancelled', closed_at = p_now,
           result = CASE pipeline_call_hold(o.workspace_id, o.pipeline_task_id) WHEN 'stopped' THEN 'Stopped'
                    ELSE 'The to-do was closed' END
    WHERE o.status = 'queued' AND o.purpose = 'pipeline'
      AND CASE WHEN NOT EXISTS (SELECT 1 FROM pipeline_tasks k
                                JOIN pipeline_people pp ON pp.id = k.person_id AND pp.workspace_id = k.workspace_id
                                LEFT JOIN pipeline_runs rr ON rr.id = k.run_id AND rr.workspace_id = k.workspace_id
                                WHERE k.id = o.pipeline_task_id AND k.workspace_id = o.workspace_id
                                  AND k.status = 'open' AND k.owner = 'ai' AND NOT pp.no_contact AND coalesce(rr.state, '') <> 'stopped')
               THEN pipeline_call_hold(o.workspace_id, o.pipeline_task_id) IN ('gone', 'no_contact', 'stopped')
               ELSE false END;"""),
    ("""          AND (o.purpose <> 'pipeline' OR (w.pipeline AND o.to_number = ANY (w.pilot_numbers)
                                           AND pipeline_call_hold(o.workspace_id, o.pipeline_task_id) = ''))""",
     """          AND (o.purpose <> 'pipeline' OR (w.pipeline AND o.to_number = ANY (w.pilot_numbers)))"""),
    ("""        CONTINUE WHEN c.workspace_id = ANY (seen);  -- one call at a time per business
        -- The to-do as it is now, held until this claim commits: one being closed is passed over.
        IF c.purpose = 'pipeline' THEN
            PERFORM 1 FROM pipeline_tasks t""",
     """        CONTINUE WHEN c.workspace_id = ANY (seen);  -- one call at a time per business
        IF c.purpose = 'pipeline' THEN
            -- (0091) Held (paused, switched off, ...) is decided here, for the rows actually reached, not for every queued row in the query.
            CONTINUE WHEN pipeline_call_hold(c.workspace_id, c.pipeline_task_id) <> '';
            -- The to-do as it is now, held until this claim commits: one being closed is passed over.
            PERFORM 1 FROM pipeline_tasks t"""),
]


def admin(urls, sql: str, *args):
    url = urls if isinstance(urls, str) else urls.admin
    with psycopg.connect(url, autocommit=True) as conn:
        cur = conn.execute(sql, args or None)           # no arguments: the text is sent as it is (a rollback file holds % signs)
        return cur.fetchall() if cur.description else []


def code(step):
    """None when the step runs; else the SQLSTATE of what it raises (or the error's class when it has none: never mistaken for success)."""
    try:
        step()
    except psycopg.Error as exc:
        return exc.sqlstate or type(exc).__name__
    return None


def structure() -> None:
    print("1. the migration is the 0088 function plus exactly its designed edits")
    mig = ROOT / "dashboard" / "migrations"
    names = sorted(p.name for p in mig.glob("*.sql"))
    check("0091 follows 0090 directly", names.index("0091_dialer_claim.sql") == names.index("0090_automation_admits.sql") + 1, names[-3:])
    text = (mig / "0091_dialer_claim.sql").read_text(encoding="utf-8")
    code_only = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("--"))
    check("0091 holds one statement: CREATE OR REPLACE FUNCTION claim_due_callbacks (no table, column, index, trigger, grant, revoke or drop)",
          re.findall(r"^(?:CREATE|ALTER|DROP|GRANT|REVOKE)\b.*", code_only, re.M)[0].startswith("CREATE OR REPLACE FUNCTION claim_due_callbacks(")
          and len(re.findall(r"^(?:CREATE|ALTER|DROP|GRANT|REVOKE|INSERT|UPDATE|DELETE)\b", code_only, re.M)) == 1, re.findall(r"^(?:CREATE|ALTER|DROP|GRANT|REVOKE)\b.*", code_only, re.M))
    expected = FN_0088
    for old, new in EDITS:
        check("  an edit's original text is in the 0088 function exactly once", expected.count(old) == 1)
        expected = expected.replace(old, new)
    check("0091's function is the 0088 function with those three edits applied, and nothing else (character for character)", FN_0091 == expected)
    check("the 0088 function is the one cut out of the committed migration 0088 (not retyped here)",
          s1.admin_cmd(f"git -C {ROOT} diff --quiet HEAD -- dashboard/migrations/0088_dialer_safety.sql") == 0)
    rb = (ROOT / "docs" / "DIALER_CLAIM_ROLLBACK.sql").read_text(encoding="utf-8")
    check("the rollback holds the 0088 function word for word and forgets 0091, with no other statement",
          body("docs/DIALER_CLAIM_ROLLBACK.sql") == FN_0088 and "DELETE FROM schema_migrations WHERE name = '0091_dialer_claim.sql'" in rb
          and not re.search(r"\b(DROP|ALTER|TRUNCATE)\b", "\n".join(l for l in rb.splitlines() if not l.lstrip().startswith("--"))))
    check("the 0091 migration did not alter migrations 0089 and 0090 (S1, S2)",
          s1.admin_cmd(f"git -C {ROOT} diff --quiet HEAD -- dashboard/migrations/0090_automation_admits.sql dashboard/migrations/0089_automation_centre.sql") == 0)


def reference(conn) -> None:
    """The 0088 claim as claim_due_callbacks_ref, owned by the owner role like the real one (so row-level security treats both alike)."""
    conn.execute("SET ROLE callvilo_owner")
    conn.execute(FN_0088.replace("CREATE OR REPLACE FUNCTION claim_due_callbacks(", "CREATE OR REPLACE FUNCTION claim_due_callbacks_ref(", 1))
    conn.execute("RESET ROLE")


# queue_retry_or_give_up and outbound_not_placed stamp the real clock (now()) and Pause's far date is now() + 100 years, not the claim's p_now, so two runs a few
# milliseconds apart differ in exactly those stamps. A stamp within five minutes of the real clock (or of it plus 36,500 days) is shown as a word, and every other
# value, including a claim's own p_now, is compared exactly: a function that used the wrong clock would still differ.
def stamp(col: str) -> str:
    return (f"CASE WHEN x.{col} IS NULL THEN NULL WHEN abs(extract(epoch FROM x.{col} - clock_timestamp())) < 300 THEN 'REAL NOW'"
            f" WHEN abs(extract(epoch FROM x.{col} - (clock_timestamp() + interval '36500 days'))) < 300 THEN 'REAL NOW + 100 YEARS' ELSE x.{col}::text END")


DUMP = {
    "calls": "SELECT coalesce(jsonb_agg(to_jsonb(y) ORDER BY y.id), '[]') FROM (SELECT x.id, x.status, " + stamp("closed_at") + " AS closed_at, x.attempts, " + stamp("last_try_at") + " AS last_try_at,"
             " x.from_number, x.provider_call_id, " + stamp("answered_at") + " AS answered_at, x.result, " + stamp("due_at") + " AS due_at FROM outbound_calls x) y",
    "campaigns": "SELECT coalesce(jsonb_agg(to_jsonb(x) ORDER BY x.id), '[]') FROM (SELECT id, status, paused_reason, finished_at FROM campaigns) x",
    "log": "SELECT coalesce(jsonb_agg(to_jsonb(x) ORDER BY x.workspace_id, x.action, x.target, x.after), '[]') FROM (SELECT workspace_id, actor, action, target, after FROM activity_log) x",
}


def run_one(urls, fn: str, now, live: int, check_credit: bool, min_balance: int = 0):
    """The function `fn` in a transaction on the admin connection: (what it returned, the rows it left); then rolled back."""
    with psycopg.connect(urls.admin) as conn:
        rows = conn.execute(f"SELECT * FROM {fn}(%s, %s, %s, %s)", (now, live, min_balance, check_credit)).fetchall()
        state = {k: conn.execute(sql).fetchone()[0] for k, sql in DUMP.items()}
        conn.rollback()
    return sorted((tuple(r) for r in rows), key=str), state


def same(urls, now, *, lines=(1, 3, 100), credit=(False, True), min_balance=0) -> tuple[bool, object]:
    """Does the new claim leave exactly what the 0088 claim leaves, from this state, however it is called?"""
    for live in lines:
        for chk in credit:
            old = run_one(urls, "claim_due_callbacks_ref", now, live, chk, min_balance)
            new = run_one(urls, "claim_due_callbacks", now, live, chk, min_balance)
            if old != new:
                diff = {k: (old[1][k], new[1][k]) for k in old[1] if old[1][k] != new[1][k]}
                return False, {"live": live, "credit": chk, "claimed": (old[0], new[0]), "state_diff": str(diff)[:400]}
    return True, ""


class Builder:
    """Makes a state: workspaces with settings, an employee and a number, people, to-dos, runs, campaigns and queue rows, by SQL as the owner would."""

    def __init__(self, conn, now):
        self.c, self.now, self.seq = conn, now, 0
        self.ws = []

    def q(self, sql, *args):
        cur = self.c.execute(sql, args)
        return cur.fetchone()[0] if cur.description else None

    def workspace(self, *, pipeline=True, status="active", rules=None, hours=("00:00", "23:59"), days=(1, 2, 3, 4, 5, 6, 7), tz="Asia/Kolkata", callbacks=True,
                  reminders=True, max_attempts=3, gap=30, employee="live", number="active", pilot=True):
        self.seq += 1
        ws = self.q("INSERT INTO workspaces (name, pipeline, pipeline_since, status, pipeline_rules, timezone) VALUES (%s, %s, CASE WHEN %s THEN now() END, %s, %s::jsonb, %s) RETURNING id",
                    f"W{self.seq}", pipeline, pipeline, status, json.dumps(rules or {}), tz)
        self.c.execute("INSERT INTO callout_settings (workspace_id, callbacks_on, on_since, reminders_on, reminders_since, from_time, to_time, days, max_attempts, retry_gap_min)"
                       " VALUES (%s, %s, CASE WHEN %s THEN now() END, %s, CASE WHEN %s THEN now() END, %s, %s, %s, %s, %s)",
                       (ws, callbacks, callbacks, reminders, reminders, hours[0] if hours[0] >= "09:00" else "09:00", hours[1] if hours[1] <= "20:30" else "20:30", list(days), max_attempts, gap))
        emp = None
        if employee:
            emp = self.q("INSERT INTO employees (workspace_id, name, status, job_type) VALUES (%s, 'E', %s, 'education_placement') RETURNING id", ws, employee)
            if number:
                self.c.execute("INSERT INTO phone_numbers (workspace_id, e164, employee_id, status, rent_stopped_at) VALUES (%s, %s, %s, 'active', CASE WHEN %s = 'stopped' THEN now() END)",
                               (ws, f"+9180{self.seq:08d}", emp, number))
        d = {"id": ws, "emp": emp, "n": 0, "pilot": [], "pilot_on": pilot}
        self.ws.append(d)
        return d

    def number(self, w) -> str:
        w["n"] += 1
        return f"+919{self.seq:03d}{w['n']:05d}"

    def finish_pilot(self):
        for w in self.ws:
            self.c.execute("UPDATE workspaces SET pilot_numbers = %s WHERE id = %s", (w["pilot"][:50], w["id"]))

    def run(self, w, state):
        sheet = {"running": "students", "paused": "colleges", "stopped": "students"}[state]
        return self.q("INSERT INTO pipeline_runs (workspace_id, sheet, people, state, paused_at, ended_at) VALUES (%s, %s, 1, %s,"
                      " CASE WHEN %s = 'paused' THEN now() END, CASE WHEN %s = 'stopped' THEN now() END) RETURNING id", w["id"], sheet, state, state, state)

    def pipeline_call(self, w, *, kind="first_call", task="open", owner="ai", no_contact=False, run=None, due=-1.0, call_by=None, attempts=0, last_try=None,
                      status="queued", in_pilot=True, dnc=False, drop_task=False, age_days=None):
        num = self.number(w)
        if in_pilot and w["pilot_on"]:
            w["pilot"].append(num)
        person = self.q("INSERT INTO pipeline_people (workspace_id, phone, name, segment, source, no_contact) VALUES (%s, %s, 'P', 'new', 'team', %s) RETURNING id", w["id"], num, no_contact)
        tid = self.q("INSERT INTO pipeline_tasks (workspace_id, person_id, kind, title, owner, status, run_id, due_at) VALUES (%s, %s, %s, 't', %s, %s, %s, now()) RETURNING id",
                     w["id"], person, kind, owner, task, run)
        if dnc:
            self.c.execute("INSERT INTO do_not_call (workspace_id, number, source) VALUES (%s, %s, 'caller')", (w["id"], num))
        due_at = self.now + timedelta(hours=due) if age_days is None else self.now - timedelta(days=age_days)
        row = self.q("INSERT INTO outbound_calls (workspace_id, employee_id, to_number, purpose, pipeline_step, pipeline_task_id, status, due_at, call_by, attempts, last_try_at, consent_at, consent_said,"
                     " closed_at) VALUES (%s, %s, %s, 'pipeline', %s, %s, %s, %s, %s, %s, %s, now(), 'x', CASE WHEN %s IN ('queued', 'calling') THEN NULL ELSE now() END) RETURNING id",
                     w["id"], w["emp"], num, kind, tid, status, due_at, None if call_by is None else self.now + timedelta(hours=call_by), attempts,
                     None if last_try is None else self.now + timedelta(minutes=last_try), status)
        if drop_task:
            self.c.execute("DELETE FROM pipeline_tasks WHERE id = %s", (tid,))
        return row, tid

    def plain(self, w, purpose, *, due=-1.0, attempts=0, last_try=None, status="queued", campaign=None, call_by=None, age_days=None, appointment=True, dnc=False):
        num = self.number(w)
        extra_cols, extra_vals = "", ()
        if purpose == "reminder":
            extra_cols, extra_vals = ", appointment_at", (self.now + timedelta(days=1),)
        if purpose == "campaign":
            extra_cols, extra_vals = ", campaign_id", (campaign,)
        if dnc:
            self.c.execute("INSERT INTO do_not_call (workspace_id, number, source) VALUES (%s, %s, 'caller')", (w["id"], num))
        due_at = self.now + timedelta(hours=due) if age_days is None else self.now - timedelta(days=age_days)
        return self.q(f"INSERT INTO outbound_calls (workspace_id, employee_id, to_number, purpose, status, due_at, call_by, attempts, last_try_at, consent_at, consent_said, closed_at{extra_cols})"
                      f" VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, now(), 'x', CASE WHEN %s IN ('queued', 'calling') THEN NULL ELSE now() END" + ", %s" * len(extra_vals) + ") RETURNING id",
                      w["id"], w["emp"], num, purpose, status, due_at, None if call_by is None else self.now + timedelta(hours=call_by), attempts,
                      None if last_try is None else self.now + timedelta(minutes=last_try), status, *extra_vals)

    def campaign(self, w, status="running", reserve=0):
        return self.q("INSERT INTO campaigns (workspace_id, name, kind, status, list_source, declared_at, employee_id, reserve_paise) VALUES (%s, 'C', 'sales', %s, 'enquiries', now(), %s, %s) RETURNING id",
                      w["id"], status, w["emp"], reserve)

    def credit(self, w, paise):
        if paise:
            self.c.execute("INSERT INTO credit_ledger (workspace_id, kind, amount_paise) VALUES (%s, 'topup', %s)", (w["id"], paise))


def clear(urls) -> None:
    admin(urls, "DELETE FROM workspaces")


def monday_at(hour: int) -> datetime:
    day = datetime.now(IST) + timedelta(days=1)
    while day.weekday() != 0:
        day += timedelta(days=1)
    return day.replace(hour=hour, minute=0, second=0, microsecond=0).astimezone(timezone.utc)


def kitchen_sink(urls) -> tuple[Builder, dict]:
    """One workspace per situation, a row of each kind, built into the database (committed). Returns the builder and the rows by name."""
    now = monday_at(11)
    conn = psycopg.connect(urls.admin, autocommit=True)
    b = Builder(conn, now)
    rows: dict[str, object] = {}
    w = b.workspace()
    rows["clear"], _ = b.pipeline_call(w)
    rows["task done"], _ = b.pipeline_call(b.workspace(), task="done")
    rows["task cancelled"], _ = b.pipeline_call(b.workspace(), task="cancelled")
    rows["team to-do"], _ = b.pipeline_call(b.workspace(), owner="team")
    rows["task deleted"], _ = b.pipeline_call(b.workspace(), drop_task=True)
    rows["no contact"], _ = b.pipeline_call(b.workspace(), no_contact=True)
    w2 = b.workspace()
    rows["run stopped"], _ = b.pipeline_call(w2, run=b.run(w2, "stopped"))
    w3 = b.workspace()
    rows["run paused"], _ = b.pipeline_call(w3, run=b.run(w3, "paused"))
    w4 = b.workspace()
    rows["run running"], _ = b.pipeline_call(w4, run=b.run(w4, "running"))
    w5 = b.workspace()
    rows["no contact AND stopped run"], _ = b.pipeline_call(w5, no_contact=True, run=b.run(w5, "stopped"))
    rows["rule off"], _ = b.pipeline_call(b.workspace(rules={"first_call": False}))
    rows["rule off, other rule on"], _ = b.pipeline_call(b.workspace(rules={"feedback": False}))
    rows["on the do-not-call list"], _ = b.pipeline_call(b.workspace(), dnc=True)
    rows["not a pilot number"], _ = b.pipeline_call(b.workspace(), in_pilot=False)
    rows["pipeline off in the workspace"], _ = b.pipeline_call(b.workspace(pipeline=False))
    rows["employee not live"], _ = b.pipeline_call(b.workspace(employee="paused"))
    rows["no employee number"], _ = b.pipeline_call(b.workspace(number="stopped"))
    rows["too late (call_by)"], _ = b.pipeline_call(b.workspace(), call_by=-1)
    rows["call_by ahead"], _ = b.pipeline_call(b.workspace(), call_by=5)
    rows["not due yet"], _ = b.pipeline_call(b.workspace(), due=2)
    wr = b.workspace(gap=60, max_attempts=3)
    rows["retry gap not over"], _ = b.pipeline_call(wr, attempts=1, last_try=-10)
    rows["retry gap over"], _ = b.pipeline_call(b.workspace(gap=30), attempts=1, last_try=-90)
    rows["out of tries"], _ = b.pipeline_call(b.workspace(max_attempts=2), attempts=2, last_try=-300)
    rows["old (3 days), clear"], _ = b.pipeline_call(b.workspace(), age_days=4)
    wo = b.workspace()
    rows["old (3 days), paused run"], _ = b.pipeline_call(wo, age_days=4, run=b.run(wo, "paused"))
    wo2 = b.workspace(rules={"first_call": False})
    rows["old (3 days), rule off"], _ = b.pipeline_call(wo2, age_days=4)
    wc = b.workspace()
    rows["calling, ringing (5 min)"], _ = b.pipeline_call(wc, status="calling", attempts=1, last_try=-5)
    rows["queued behind the ringing one"], _ = b.pipeline_call(wc)
    ws_ = b.workspace()
    rows["calling, stuck (30 min), clear"], _ = b.pipeline_call(ws_, status="calling", attempts=1, last_try=-30)
    wst = b.workspace()
    rows["calling, stuck, run stopped"], _ = b.pipeline_call(wst, status="calling", attempts=1, last_try=-30, run=b.run(wst, "stopped"))
    wsp = b.workspace()
    rows["calling, stuck, run paused"], _ = b.pipeline_call(wsp, status="calling", attempts=1, last_try=-30, run=b.run(wsp, "paused"))
    wso = b.workspace(max_attempts=1)
    rows["calling, stuck, out of tries"], _ = b.pipeline_call(wso, status="calling", attempts=1, last_try=-30)
    rows["one business, two clear calls (first)"], _ = b.pipeline_call(b.workspace())
    wb = b.workspace()
    rows["two held, then clear (first)"], _ = b.pipeline_call(wb, due=-3, run=b.run(wb, "paused"))
    rows["two held, then clear (second)"], _ = b.pipeline_call(wb, due=-2, task="done")
    rows["two held, then clear (third)"], _ = b.pipeline_call(wb, due=-1)
    wk = b.workspace(callbacks=True, reminders=True)
    rows["callback"] = b.plain(wk, "callback")
    wk2 = b.workspace(callbacks=False)
    rows["callback, callbacks off"] = b.plain(wk2, "callback")
    wk3 = b.workspace()
    rows["callback, old (3 days)"] = b.plain(wk3, "callback", age_days=4)
    wk4 = b.workspace(reminders=True)
    rows["reminder"] = b.plain(wk4, "reminder")
    wk5 = b.workspace(reminders=False)
    rows["reminder, reminders off"] = b.plain(wk5, "reminder")
    wk6 = b.workspace()
    rows["callback on the do-not-call list"] = b.plain(wk6, "callback", dnc=True)
    wg = b.workspace()
    cg = b.campaign(wg, "running")
    rows["campaign, running"] = b.plain(wg, "campaign", campaign=cg, call_by=24)
    rows["campaign, enquiry over (call_by past)"] = b.plain(b.workspace(), "campaign", campaign=b.campaign(b.ws[-1], "running"), call_by=-1)
    wp = b.workspace()
    rows["campaign, paused"] = b.plain(wp, "campaign", campaign=b.campaign(wp, "paused"), call_by=24)
    wf = b.workspace()
    rows["campaign, finished (retry left behind)"] = b.plain(wf, "campaign", campaign=b.campaign(wf, "finished"), call_by=24)
    wz = b.workspace()
    rows["campaign, running, no queue left"] = None
    b.campaign(wz, "running")
    wcr = b.workspace()
    cc = b.campaign(wcr, "running", reserve=500)
    rows["campaign, reserve 500, ledger 100"] = b.plain(wcr, "campaign", campaign=cc, call_by=24)
    b.credit(wcr, 100)
    wcr2 = b.workspace()
    cc2 = b.campaign(wcr2, "running", reserve=500)
    rows["campaign, reserve 500, ledger 900"] = b.plain(wcr2, "campaign", campaign=cc2, call_by=24)
    b.credit(wcr2, 900)
    wh = b.workspace(hours=("09:00", "10:00"))
    rows["out of calling hours"], _ = b.pipeline_call(wh)
    wd = b.workspace(days=(2, 3))
    rows["not a calling day (Monday)"], _ = b.pipeline_call(wd)
    wu = b.workspace(tz="Asia/Dubai", hours=("09:00", "10:00"))
    rows["other time zone, in hours there"], _ = b.pipeline_call(wu)
    b.finish_pilot()
    conn.close()
    return b, rows


def handbuilt(urls) -> None:
    print("\n2 and 3. hand-built states: the new claim against the 0088 claim, and the outcomes themselves")
    clear(urls)
    with psycopg.connect(urls.admin, autocommit=True) as c:
        reference(c)
    b, rows = kitchen_sink(urls)
    now = b.now
    ok, why = same(urls, now)
    check(f"every hand-built situation ({sum(1 for v in rows.values() if v)} queue rows in {len(b.ws)} businesses): both claims leave identical rows, called with 1, 3 and 100 lines, credit check on and off", ok, why)
    ok, why = same(urls, now, min_balance=300)
    check("  the same with a minimum balance of 300 paise", ok, why)
    ok, why = same(urls, now + timedelta(hours=-20), lines=(100,))
    check("  the same at 15:00 the day before (a different clock: calling hours, days, give-ups change)", ok, why)
    ok, why = same(urls, now + timedelta(days=5), lines=(100,))
    check("  the same five days on (everything older: give-ups)", ok, why)
    ok, why = same(urls, now.replace(hour=22), lines=(100,))
    check("  the same at night", ok, why)

    # what the NEW function itself does, row by row
    with psycopg.connect(urls.admin) as conn:
        got = {r[0] for r in conn.execute("SELECT id FROM claim_due_callbacks(%s, 1000, 0, false)", (now,)).fetchall()}
        st = {r[0]: r[1:] for r in conn.execute("SELECT id, status, result, attempts FROM outbound_calls").fetchall()}
        conn.rollback()
    claimed = lambda name: rows[name] in got
    status = lambda name: st[rows[name]][0]
    result = lambda name: st[rows[name]][1]
    check("a clear pipeline call is claimed ('calling', try 1)", claimed("clear") and status("clear") == "calling" and st[rows["clear"]][2] == 1)
    check("a call in a RUNNING run, and one whose other rule is off, are claimed", claimed("run running") and claimed("rule off, other rule on"))
    check("a closed, cancelled, team's or deleted to-do: the call is cancelled, not claimed, with the closed words",
          all(status(n) == "cancelled" and result(n) == "The to-do was closed" and not claimed(n) for n in ("task done", "task cancelled", "team to-do", "task deleted")))
    check("a person who asked not to be contacted: cancelled 'The to-do was closed'", status("no contact") == "cancelled" and result("no contact") == "The to-do was closed")
    check("a stopped run: cancelled 'Stopped'; a person who asked not to be contacted AND a stopped run: 'The to-do was closed' (the function's own order)",
          status("run stopped") == "cancelled" and result("run stopped") == "Stopped" and result("no contact AND stopped run") == "The to-do was closed")
    check("a paused run's call and a switched-off rule's call wait: still queued, not claimed, not cancelled",
          all(status(n) == "queued" and not claimed(n) for n in ("run paused", "rule off")))
    check("a held call older than 3 days is NOT given up (it waits); a clear one is given up", status("old (3 days), paused run") == "queued" and status("old (3 days), rule off") == "queued"
          and status("old (3 days), clear") == "gave_up" and result("old (3 days), clear").startswith("Not reached within 3 days"))
    check("a number on the do-not-call list, off the pilot list, in a workspace whose Pipeline is off, or with no live employee or no number: not claimed",
          not any(claimed(n) for n in ("on the do-not-call list", "not a pilot number", "pipeline off in the workspace", "employee not live", "no employee number")))
    check("a call past its call_by is given up 'Not reached in time'; one with call_by ahead is claimed; one not due yet is not",
          status("too late (call_by)") == "gave_up" and result("too late (call_by)") == "Not reached in time" and claimed("call_by ahead") and not claimed("not due yet"))
    check("a retry before its gap is not claimed; after it, claimed (try 2)", not claimed("retry gap not over") and claimed("retry gap over") and st[rows["retry gap over"]][2] == 2)
    check("a call out of tries is not claimed", not claimed("out of tries"))
    check("a ringing call (5 min) is left alone, and the business's other queued call waits behind it",
          status("queued behind the ringing one") == "queued" and not claimed("queued behind the ringing one"))
    check("a call 'calling' for 30 minutes with nothing heard: retried (queued again) when clear; a stopped run's is cancelled; out of tries is given up",
          status("calling, stuck (30 min), clear") in ("queued", "calling") and status("calling, stuck, run stopped") == "cancelled" and status("calling, stuck, out of tries") == "gave_up")
    check("one business gets one call: of three queued calls whose first two are held/closed, exactly the first clear one is claimed",
          claimed("two held, then clear (third)") and not claimed("two held, then clear (first)") and status("two held, then clear (second)") == "cancelled")
    check("a call-back, and a reminder, are claimed; with their switch off they are not; a call-back on the do-not-call list is not",
          claimed("callback") and claimed("reminder") and not claimed("callback, callbacks off") and not claimed("reminder, reminders off") and not claimed("callback on the do-not-call list"))
    check("a running campaign's call is claimed, a paused campaign's is not, a finished campaign's retry is cancelled, an enquiry past its call_by is given up",
          claimed("campaign, running") and not claimed("campaign, paused") and status("campaign, finished (retry left behind)") == "cancelled"
          and status("campaign, enquiry over (call_by past)") == "gave_up")
    check("out of calling hours / not a calling day: not claimed; in another time zone, in hours there: claimed",
          not claimed("out of calling hours") and not claimed("not a calling day (Monday)") and claimed("other time zone, in hours there"))
    clear(urls)


def randomised(urls, seeds: int = 150) -> None:
    print("\n2. random states: the new claim against the 0088 claim")
    bad = None
    kinds_seen = set()
    for seed in range(seeds):
        rnd = random.Random(seed)
        clear(urls)
        now = monday_at(rnd.choice([11, 11, 11, 10, 20, 23]))
        with psycopg.connect(urls.admin, autocommit=True) as conn:
            b = Builder(conn, now)
            for _ in range(rnd.randint(2, 6)):
                w = b.workspace(pipeline=rnd.random() < 0.9, status=rnd.choice(["active"] * 9 + ["paused"]), rules={k: False for k in rnd.sample(
                    ["first_call", "short_callback", "feedback", "batch_reminder"], rnd.randint(0, 2))}, hours=rnd.choice([("00:00", "23:59"), ("10:00", "19:00"), ("09:00", "11:30")]),
                    days=rnd.choice([(1, 2, 3, 4, 5, 6, 7), (1, 2, 3, 4, 5, 6), (2, 3)]), callbacks=rnd.random() < 0.8, reminders=rnd.random() < 0.8,
                    max_attempts=rnd.randint(1, 3), gap=rnd.choice([30, 60, 120]), employee=rnd.choice(["live"] * 9 + ["paused", None]),
                    number=rnd.choice(["active"] * 9 + ["stopped"]), pilot=rnd.random() < 0.9)
                runs = {s: b.run(w, s) for s in ("running", "paused", "stopped")} if rnd.random() < 0.7 else {}
                camps = [b.campaign(w, rnd.choice(["running", "running", "paused", "finished", "draft"]), reserve=rnd.choice([0, 0, 300])) for _ in range(rnd.randint(0, 2))]
                b.credit(w, rnd.choice([0, 100, 400, 2000]))
                for _ in range(rnd.randint(1, 14)):
                    kind = rnd.choice(["pipeline"] * 6 + ["callback", "reminder", "campaign"])
                    status = rnd.choice(["queued"] * 7 + ["calling", "done", "cancelled", "gave_up"])
                    attempts = rnd.randint(0, 3)
                    last_try = rnd.choice([None, -5, -10, -90, -400, -30]) if status != "queued" or attempts else None
                    if status == "calling":
                        last_try = rnd.choice([-5, -30])
                        attempts = max(attempts, 1)
                    common = dict(due=rnd.choice([-1.0, -1.0, -30.0, 3.0]), attempts=attempts, last_try=last_try, status=status,
                                  call_by=rnd.choice([None, None, None, 5, -2]), age_days=rnd.choice([None, None, None, None, 4]))
                    if kind == "pipeline":
                        b.pipeline_call(w, kind=rnd.choice(["first_call", "short_callback", "feedback", "batch_reminder"]), task=rnd.choice(["open"] * 8 + ["done", "cancelled"]),
                                        owner=rnd.choice(["ai"] * 9 + ["team"]), no_contact=rnd.random() < 0.08, run=rnd.choice([None, None] + list(runs.values())) if runs else None,
                                        in_pilot=rnd.random() < 0.9, dnc=rnd.random() < 0.06, drop_task=rnd.random() < 0.04, **common)
                    elif kind == "campaign" and camps:
                        b.plain(w, "campaign", campaign=rnd.choice(camps), dnc=rnd.random() < 0.05, **common)
                    elif kind == "reminder":
                        b.plain(w, "reminder", dnc=rnd.random() < 0.05, **common)
                    else:
                        b.plain(w, "callback", dnc=rnd.random() < 0.05, **common)
            b.finish_pilot()
        with psycopg.connect(urls.admin, autocommit=True) as conn:
            kinds_seen |= {r[0] for r in conn.execute("SELECT purpose || ':' || status FROM outbound_calls").fetchall()}
        ok, why = same(urls, now, lines=(1, 100), min_balance=rnd.choice([0, 200]))
        if not ok:
            bad = (seed, why)
            break
    check(f"{seeds} random states (2 to 6 businesses each, up to 14 queue rows each, every purpose and status): the new claim leaves exactly what the 0088 claim leaves", bad is None, bad)
    check("  the random states did reach every purpose and the calling/done/cancelled/gave_up statuses",
          {"pipeline:queued", "pipeline:calling", "callback:queued", "reminder:queued", "campaign:queued"} <= kinds_seen, sorted(kinds_seen))
    clear(urls)


def safety(urls) -> None:
    print("\n4. safety on the new function")
    clear(urls)
    at = monday_at(11)
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        b = Builder(conn, at)
        w1, w2 = b.workspace(), b.workspace()
        for _ in range(14):
            b.pipeline_call(w1)
        for _ in range(3):
            b.pipeline_call(w2)
        b.finish_pilot()
    CLAIM = "SELECT id FROM claim_due_callbacks(%s, %s, 0, false)"

    def reset():
        admin(urls, "UPDATE outbound_calls SET status = 'queued', attempts = 0, last_try_at = NULL, closed_at = NULL WHERE status = 'calling'")
    first, second = psycopg.connect(urls.dashboard), psycopg.connect(urls.dashboard)
    one = first.execute(CLAIM, (at, 1)).fetchall()
    got: list = []
    other = threading.Thread(target=lambda: got.append(second.execute(CLAIM, (at, 1)).fetchall()))
    other.start()
    other.join(0.7)
    waited = other.is_alive()
    first.commit()
    other.join(10)
    second.commit()
    first.close(), second.close()
    check("a second claim waits for the first (the control lock), then claims nothing more: one line, 14 queued", waited and len(one) == 1 and got == [[]], (waited, one, got))
    reset()
    worst, total = 0, 0
    for _ in range(15):
        barrier = threading.Barrier(4)

        def worker(live):
            with psycopg.connect(urls.dashboard, autocommit=True) as conn:
                barrier.wait()
                conn.execute(CLAIM, (at, live)).fetchall()
        threads = [threading.Thread(target=worker, args=(n,)) for n in (1, 1, 2, 5)]
        [t.start() for t in threads]
        [t.join(30) for t in threads]
        per = [n for _, n in admin(urls, "SELECT workspace_id, count(*) FROM outbound_calls WHERE status = 'calling' GROUP BY 1")]
        worst, total = max(worst, *per), sum(per)
        reset()
    check("four claims at once, 15 times: never two calls for one business, and both businesses are served each time", worst == 1 and total == 2, (worst, total))

    print("  (between the claim and the release)")
    row = lambda i: admin(urls, "SELECT status, attempts, closed_at IS NOT NULL, result FROM outbound_calls WHERE id = %s", i)[0]

    def interfered(mutate):
        """One clear call in a running run, claimed; then `mutate`; then the dialer's final check. (held, the row after)."""
        clear(urls)
        with psycopg.connect(urls.admin, autocommit=True) as conn:
            b = Builder(conn, at)
            w = b.workspace()
            run = b.run(w, "running")
            out, task = b.pipeline_call(w, run=run)
            b.finish_pilot()
        ids = [r[0] for r in admin(urls, "SELECT id FROM claim_due_callbacks(%s, 100, 0, false)", at)]
        assert ids == [out], ids
        mutate(w, run, task, out)
        return admin(urls, "SELECT outbound_release_held(%s)", out)[0][0], row(out)
    held, r = interfered(lambda w, run, task, out: None)
    check("control: nothing changed between the claim and the release: released ('') and the call stays claimed, try 1", held == "" and r[:2] == ("calling", 1), (held, r))
    held, r = interfered(lambda w, run, task, out: admin(urls, "UPDATE pipeline_runs SET state = 'paused', paused_at = now() WHERE id = %s", run))
    check("Pause between the claim and the release: held 'paused', the call is not placed, back in the queue, the try not counted", held == "paused" and r[:2] == ("queued", 0), (held, r))
    held, r = interfered(lambda w, run, task, out: admin(urls, "UPDATE pipeline_runs SET state = 'stopped', ended_at = now() WHERE id = %s", run))
    check("Stop between the claim and the release: held 'stopped', the call cancelled, the try not counted", held == "stopped" and r[0] == "cancelled" and r[1] == 0, (held, r))
    held, r = interfered(lambda w, run, task, out: admin(urls, "UPDATE pipeline_tasks SET status = 'done', done_at = now() WHERE id = %s", task))
    check("a to-do ticked off between the claim and the release: held 'gone', the call cancelled, the try not counted", held == "gone" and r[0] == "cancelled" and r[1] == 0, (held, r))
    held, r = interfered(lambda w, run, task, out: admin(urls, "UPDATE pipeline_tasks SET status = 'cancelled', done_at = now() WHERE id = %s", task))
    check("a to-do cancelled between the claim and the release: held 'gone', the call cancelled", held == "gone" and r[0] == "cancelled", (held, r))
    held, r = interfered(lambda w, run, task, out: admin(urls, "UPDATE pipeline_people SET no_contact = true WHERE id = (SELECT person_id FROM pipeline_tasks WHERE id = %s)", task))
    check("a person who asks not to be contacted between the claim and the release: held 'no_contact', the call cancelled", held == "no_contact" and r[0] == "cancelled", (held, r))
    held, r = interfered(lambda w, run, task, out: admin(urls, "UPDATE workspaces SET pipeline_rules = '{\"first_call\": false}'::jsonb WHERE id = %s", w["id"]))
    check("a rule switched off between the claim and the release: held 'rule_off', back in the queue, the try not counted", held == "rule_off" and r[:2] == ("queued", 0), (held, r))

    print("  (a ringing call, and what a claim leaves behind)")
    clear(urls)
    ringing, _ = None, None
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        b3 = Builder(conn, at)
        w5 = b3.workspace()
        ringing, _ = b3.pipeline_call(w5, status="calling", attempts=1, last_try=-3)
        waiting, _ = b3.pipeline_call(w5)
        b3.finish_pilot()
    ids = [r[0] for r in admin(urls, "SELECT id FROM claim_due_callbacks(%s, 100, 0, false)", at)]
    check("a ringing call is not claimed again, is not changed, and keeps its business's other call waiting (one call at a time)",
          ringing not in ids and waiting not in ids and row(ringing)[:2] == ("calling", 1) and row(waiting)[0] == "queued", (ids, row(ringing), row(waiting)))
    seen = admin(urls, "SELECT (SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'), (SELECT count(*) FROM pg_stat_activity WHERE datname = current_database()"
                       " AND usename = 'callvilo_dashboard' AND state <> 'idle')")[0]
    check("no advisory lock is held and no dashboard session is open after a claim", seen == (0, 0), seen)
    clear(urls)


def cost() -> None:
    print("\n5. how often the hold function is asked, and the time, on the same data in one database")
    with throwaway_database() as urls:
        with psycopg.connect(urls.admin, autocommit=True) as c:
            reference(c)
            bench.populate(c, 40, 30, 10)
            c.execute("ALTER DATABASE %s SET track_functions = 'all'" % ('"' + urls.name + '"'))
        at = bench.claim_time()

        def hold_calls(fn):
            with psycopg.connect(urls.admin, autocommit=True) as c:
                c.execute("SELECT pg_stat_reset()")
                c.execute("UPDATE outbound_calls SET status = 'queued', closed_at = NULL, attempts = 0, last_try_at = NULL WHERE status = 'calling'")
                rows = c.execute(f"SELECT * FROM {fn}(%s, 1000, 0, false)", (at,)).fetchall()
                c.execute("SELECT pg_stat_force_next_flush()")
            time.sleep(1.5)
            with psycopg.connect(urls.admin, autocommit=True) as c:
                n = c.execute("SELECT coalesce(sum(calls), 0) FROM pg_stat_user_functions WHERE funcname = 'pipeline_call_hold'").fetchone()[0]
            return len(rows), int(n)
        old_rows, old_n = hold_calls("claim_due_callbacks_ref")
        new_rows, new_n = hold_calls("claim_due_callbacks")
        queued = 40 * 30
        check(f"the 0088 claim asks the hold function about every queued call, twice ({old_n} calls for {queued} queued Pipeline calls)", old_n >= 2 * queued, old_n)
        check(f"the new claim asks only about the rows it reaches ({new_n} calls: about one per business, not one per call)", new_n <= 3 * 40, new_n)
        check("both claim the same number of calls (one per business)", old_rows == new_rows == 40, (old_rows, new_rows))
        with psycopg.connect(urls.admin, autocommit=True) as a, psycopg.connect(urls.dashboard, autocommit=True) as d:
            reg = {"old": [], "new": []}
            a.execute("GRANT EXECUTE ON FUNCTION claim_due_callbacks_ref(timestamptz, integer, bigint, boolean) TO callvilo_dashboard")
            for i in range(18):
                for key, fn in (("old", "claim_due_callbacks_ref"), ("new", "claim_due_callbacks")):
                    a.execute("UPDATE outbound_calls SET status = 'queued', closed_at = NULL, attempts = 0, last_try_at = NULL WHERE status = 'calling'")
                    t0 = time.perf_counter()
                    d.execute(f"SELECT * FROM {fn}(%s, 1000, 0, false)", (at,)).fetchall()
                    if i >= 3:
                        reg[key].append((time.perf_counter() - t0) * 1000)
        mo, mn = sorted(reg["old"])[len(reg["old"]) // 2], sorted(reg["new"])[len(reg["new"]) // 2]
        check(f"on the same data, alternating, the new claim is not slower than the 0088 claim (median {mn:.1f} ms against {mo:.1f} ms; a loose guard, 0.85, since this is a small run)",
              mn <= 0.85 * mo, (mn, mo))


def migration_and_rollback() -> None:
    print("\n6. the migration on top of 0090, and its rollback")
    admits = (ROOT / "docs" / "AUTOMATION_ADMITS_ROLLBACK.sql").read_text(encoding="utf-8")
    automation = (ROOT / "docs" / "AUTOMATION_CENTRE_ROLLBACK.sql").read_text(encoding="utf-8")
    claim = (ROOT / "docs" / "DIALER_CLAIM_ROLLBACK.sql").read_text(encoding="utf-8")
    safety_rb = (ROOT / "docs" / "DIALER_SAFETY_ROLLBACK.sql").read_text(encoding="utf-8")
    fn_def = lambda urls: admin(urls, "SELECT md5(pg_get_functiondef(p.oid)), p.proacl::text, p.prosecdef, p.proconfig::text, pg_get_function_identity_arguments(p.oid), p.prorettype::regtype::text"
                                      " FROM pg_proc p WHERE p.proname = 'claim_due_callbacks'")
    with s1.database_through("0091") as before, s1.database_through("0092") as after, s1.database_through("0088") as through87:
        snap_b, snap_a = s1.snapshot(before.admin), s1.snapshot(after.admin)
        diff = {k: sorted(n for n in set(snap_a[k]) | set(snap_b[k]) if snap_a[k].get(n) != snap_b[k].get(n)) for k in snap_a}
        diff = {k: v for k, v in diff.items() if v}
        check("applied on top of 0090, the only difference in the whole schema (functions, columns, constraints, indexes, triggers, policies, grants, table security) is the claim function",
              list(diff) == ["functions"] and len(diff["functions"]) == 1 and diff["functions"][0].startswith("claim_due_callbacks("), diff)
        fb, fa = fn_def(before)[0], fn_def(after)[0]
        check("its signature, return type, SECURITY DEFINER, search_path and grants (the ACL) are those of 0088", fb[1:] == fa[1:] and fb[0] != fa[0], (fb, fa))
        check("the grants did not change: the dashboard role may run it, the agent role and PUBLIC may not",
              admin(after, "SELECT has_function_privilege('callvilo_dashboard', 'claim_due_callbacks(timestamptz, integer, bigint, boolean)', 'EXECUTE'),"
                           " has_function_privilege('callvilo_agent', 'claim_due_callbacks(timestamptz, integer, bigint, boolean)', 'EXECUTE')") == [(True, False)])
        extra_rows = admin(after, "SELECT count(*) FROM schema_migrations")[0][0] - admin(before, "SELECT count(*) FROM schema_migrations")[0][0]
        check("one more migration row (and the migration inserts nothing: it is one function)", extra_rows == 1)

        err = code(lambda: admin(after.admin, claim))
        check("the rollback runs", err is None, err)
        check("afterwards the claim function is exactly the 0088 one (same definition, same ACL), and the whole schema is as it was before 0091", fn_def(after) == fn_def(before) and s1.snapshot(after.admin) == snap_b)
        check("the migration's row is gone", admin(after, "SELECT count(*) FROM schema_migrations WHERE name ~ '^0091'") == [(0,)])
        check("the rollback can be run again, and again", code(lambda: admin(after.admin, claim)) is None and code(lambda: admin(after.admin, claim)) is None and fn_def(after) == fn_def(before))
        s1.apply_one(after.admin, "0091_dialer_claim.sql")
        check("the migration applies again to the rolled-back database, and the result is the same as the first time", s1.snapshot(after.admin) == snap_a and fn_def(after)[0] != fb[0])

        print("  (with the other rollbacks)")
        with s1.database_through_0088() as ref_url:
            snap_088 = s1.snapshot(ref_url)
        for label, order in (("claim, then the S2 admission rollback, then the S1 rollback", (claim, admits, automation)),
                             ("S1, then S2, then the claim rollback", (automation, admits, claim)),
                             ("S2, then claim, then S1", (admits, claim, automation))):
            with s1.database_through("0092") as u:
                errs = [code(lambda s=s: admin(u.admin, s)) for s in order]
                # the whole schema equals the database as 0088 left it (snap_088): the claim is the 0088 one, and everything S1 and S2 added is gone (this used to
                # count the S1/S2 names one by one; comparing the whole catalogue says the same and more, and keeps those names out of this file)
                check(f"{label}: all three run, the claim is the 0088 one, and S1's tables and S2's functions are gone (the schema equals the one 0088 left)",
                      errs == [None, None, None] and fn_def(u)[0][:3] == fn_def(before)[0][:3] and s1.snapshot(u.admin) == snap_088, errs)
        with s1.database_through("0092") as u, s1.database_through("0092") as alone:
            errs = [code(lambda s=s: admin(u.admin, s)) for s in (claim, safety_rb)]
            errs_alone = [code(lambda: admin(alone.admin, safety_rb))]
            same_fn = fn_def(u)[0][0] == fn_def(alone)[0][0]
            no_hold = admin(u, "SELECT prosrc ~ 'pipeline_call_hold' FROM pg_proc WHERE proname = 'claim_due_callbacks'") == [(False,)]
            check("the claim rollback and then the dialer-safety rollback (the documented order): both run, and the claim is the pre-0088 one the dialer-safety rollback alone gives",
                  errs == [None, None] and errs_alone == [None] and same_fn and no_hold, (errs, errs_alone, same_fn, no_hold))
        with s1.database_through("0092") as u:
            # (changed 31 Dec 2026: this used to assert that the wrong order RUNS and leaves a claim that fails when called; the claim rollback now
            # refuses that order, so the claim is never left broken, and the dialer-safety rollback forgets 0091 so a deploy re-applies both)
            first = code(lambda: admin(u.admin, safety_rb))
            second = code(lambda: admin(u.admin, claim))
            works = code(lambda: admin(u.admin, "SELECT * FROM claim_due_callbacks(now(), 1, 0, false)"))
            rows = [r[0] for r in admin(u, "SELECT name FROM schema_migrations WHERE name IN ('0088_dialer_safety.sql', '0091_dialer_claim.sql')")]
            check("the wrong order (dialer-safety first, then the claim rollback): the dialer-safety rollback runs, the claim rollback REFUSES (55000) and changes nothing, the claim still "
                  "works (it is the pre-0088 one), and neither 0088 nor 0091 is recorded any more, so the next deploy applies both",
                  first is None and second == "55000" and works is None and rows == [] and "BEFORE docs/DIALER_SAFETY_ROLLBACK.sql" in claim, (first, second, works, rows))

def main() -> int:
    print("Dialer claim (migration 0091): the 0088 claim, asking the hold function only about the rows it reaches")
    structure()
    with throwaway_database() as urls:
        handbuilt(urls)
        randomised(urls)
        safety(urls)
    cost()
    migration_and_rollback()
    print()
    print("all checks passed" if not failures else f"{failures} CHECK(S) FAILED")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
