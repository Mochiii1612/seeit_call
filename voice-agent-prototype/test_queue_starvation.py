"""Queue starvation (S3a-1, 31 Dec 2026): dashboard/pipeline_calls.py queue_for no longer lets to-dos that cannot be queued hide the ones that can.

The defect it guards against (reproduced before the fix, by an earlier version of this file). queue_for took the QUEUE_AT_ONCE (30) oldest due
AI call to-dos of a workspace and only THEN skipped the ones whose rule is switched off (writing "Waiting: this rule is switched off" on them).
A skipped to-do stays open with no queue row, so it was chosen again at the head of every pass: more than 30 of them, older than a first
call, kept that first call from ever being looked at, however many passes ran. (A to-do whose number already had a call waiting did the same.)

The fix: such to-dos are decided in the query, before the limit, and labelled in one statement each; the window holds only what can be queued.
This file, against a throwaway database, through the real calls_once (settle_for, rules_for, queue_for; nothing in the queue is mocked):

  1  the original scenario: 35 to-dos of a switched-off rule, all older than one first call, are labelled and left open and unqueued, and the
     first call is queued by the FIRST pass and exactly once after five; QUEUE_AT_ONCE is still 30; a pass rewrites nothing it already labelled
  2  a control workspace with nothing held; and the cause shown by removing it
  3  mixed rules: some switched off, some on: every eligible to-do of the rules that are on is queued, none of the others
  4  a rule switched off and back on: nothing is lost; its to-dos are queued in windows of 30 once it is on, and held again when it is off
  5  a number that already has a call waiting: 35 such to-dos do not starve an eligible call; they are labelled, queued nowhere, and queued
     once the waiting call is over
  6  no live AI employee with a number (or one with no active number): nothing is queued and every to-do says why; to-dos that are blocked (a
     person who asked not to be contacted) are still closed as before; with an employee, the next pass queues them
  7  what is unchanged: a paused Live calling run's to-dos still wait unlabelled; the do-not-call list still closes a to-do

Exit code 0 when all hold. No network, no key, nothing dialled (no claim is run). Needs the laptop's Postgres (dev/compose.yaml).

    python test_queue_starvation.py
"""

import asyncio
import logging
import sys
from datetime import datetime, timedelta, timezone

import psycopg

from dashboard import pipeline_calls
from dashboard.db import Database
from dashboard.pipeline_calls import NO_EMPLOYEE_WHY, NUMBER_WAITING_WHY, RULE_OFF_WHY
from dashboard.testdb import throwaway_database

failures = 0
HELD = 35                      # more than QUEUE_AT_ONCE


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:500]}" if detail != "" and not ok else ""))


def admin(urls, sql: str, *args):
    with psycopg.connect(urls.admin, autocommit=True) as conn:
        cur = conn.execute(sql, args)
        return cur.fetchall() if cur.description else []


class World:
    """One Pipeline workspace, with (by default) a live AI employee that has a number, and the people and to-dos a scenario needs."""

    def __init__(self, urls, label: str, index: int, *, numbers: int = HELD + 1, employee: bool = True):
        self.urls, self.label, self.index = urls, label, index
        self.phones = [f"+9197{index}{i:07d}" for i in range(numbers)]
        self.ws = admin(urls, "INSERT INTO workspaces (name, pipeline, pipeline_since, pilot_numbers) VALUES (%s, true, now(), %s) RETURNING id",
                        f"Starvation {label}", self.phones)[0][0]
        self.employee = None
        if employee:
            self.give_employee()
        self.n = 0

    def give_employee(self, with_number: bool = True):
        self.employee = admin(self.urls, "INSERT INTO employees (workspace_id, name, status, job_type) VALUES (%s, 'Karthik', 'live', 'education_placement') RETURNING id", self.ws)[0][0]
        if with_number:
            admin(self.urls, "INSERT INTO phone_numbers (workspace_id, e164, employee_id) VALUES (%s, %s, %s)", self.ws, f"+9180{self.index}0000000", self.employee)

    def person(self, segment: str = "new", **cols):
        phone = self.phones[self.n]
        self.n += 1
        names = ["workspace_id", "phone", "name", "segment", "source"] + list(cols)
        vals = [self.ws, phone, f"{self.label} {self.n}", segment, "team"] + list(cols.values())
        return admin(self.urls, f"INSERT INTO pipeline_people ({', '.join(names)}) VALUES ({', '.join(['%s'] * len(vals))}) RETURNING id", *vals)[0][0], phone

    def todo(self, person, kind: str, due: datetime, run=None):
        return admin(self.urls, "INSERT INTO pipeline_tasks (workspace_id, person_id, kind, title, owner, due_at, run_id) VALUES (%s, %s, %s, %s, 'ai', %s, %s) RETURNING id",
                     self.ws, person, kind, f"{kind} for {person}", due, run)[0][0]

    def rules(self, **switches) -> None:
        """Sets the workspace's rule switches (kind=False is off, kind=True is on); the others stay absent, which is on."""
        import json
        admin(self.urls, "UPDATE workspaces SET pipeline_rules = %s::jsonb WHERE id = %s", json.dumps(switches), self.ws)

    def queue_rows(self, task=None) -> list:
        return admin(self.urls, "SELECT pipeline_step, status FROM outbound_calls WHERE workspace_id = %s AND purpose = 'pipeline'"
                                " AND (%s::uuid IS NULL OR pipeline_task_id = %s) ORDER BY created_at", self.ws, task, task)

    def queued_tasks(self) -> set:
        return {r[0] for r in admin(self.urls, "SELECT pipeline_task_id FROM outbound_calls WHERE workspace_id = %s AND purpose = 'pipeline' AND status = 'queued'", self.ws)}

    def label_of(self, task) -> str:
        return admin(self.urls, "SELECT last_error FROM pipeline_tasks WHERE id = %s", task)[0][0]

    def status_of(self, task) -> str:
        return admin(self.urls, "SELECT status FROM pipeline_tasks WHERE id = %s", task)[0][0]


class Warnings(logging.Handler):
    """Collects the warning a workspace pass logs when it fails (calls_once keeps going and only logs), so an error cannot hide as a pass."""

    def __init__(self):
        super().__init__(level=logging.WARNING)
        self.seen: list[str] = []

    def emit(self, record):
        self.seen.append(record.getMessage())


def passes(urls, how_many: int, start: datetime) -> list[str]:
    """`how_many` real passes of the Pipeline's call worker (calls_once), a minute apart; the lines they return."""
    async def go():
        db = Database(urls.dashboard)
        await db.open()
        try:
            lines: list[str] = []
            for i in range(how_many):
                lines += await pipeline_calls.calls_once(db, start + timedelta(minutes=i))
            return lines
        finally:
            await db.close()
    return asyncio.run(go())


def no_errors(warn: Warnings) -> bool:
    return not [w for w in warn.seen if "not done" in w]


def original_scenario(urls, warn: Warnings, now: datetime) -> None:
    print("1. the original scenario: 35 switched-off to-dos older than one eligible first call")
    starved, control = World(urls, "starved", 1), World(urls, "control", 2)
    starved.rules(short_callback=False)
    held = [starved.todo(starved.person()[0], "short_callback", now - timedelta(days=2) + timedelta(minutes=i)) for i in range(HELD)]
    eligible = starved.todo(starved.person()[0], "first_call", now - timedelta(hours=1))
    control_first = control.todo(control.person()[0], "first_call", now - timedelta(hours=1))
    ahead = admin(urls, "SELECT count(*) FROM pipeline_tasks WHERE workspace_id = %s AND status = 'open' AND owner = 'ai'"
                        " AND coalesce(due_at, created_at) < (SELECT coalesce(due_at, created_at) FROM pipeline_tasks WHERE id = %s)", starved.ws, eligible)[0][0]
    check(f"setup: {HELD} to-dos are due before the first call, more than the window of {pipeline_calls.QUEUE_AT_ONCE}",
          ahead == HELD and ahead > pipeline_calls.QUEUE_AT_ONCE, ahead)
    check("setup: QUEUE_AT_ONCE is still 30", pipeline_calls.QUEUE_AT_ONCE == 30)
    check("setup: nothing is queued yet", starved.queue_rows() == [] and control.queue_rows() == [])

    passes(urls, 1, now)
    check("no workspace pass failed with an error (so nothing below is a setup or database error)", no_errors(warn), warn.seen)
    check("the eligible first call is queued by the FIRST pass", starved.queue_rows(eligible) == [("first_call", "queued")], starved.queue_rows(eligible))
    check("a control workspace with nothing held queues its identical first call (the same code, the same result)", control.queue_rows(control_first) == [("first_call", "queued")])
    check("all 35 switched-off to-dos are labelled 'switched off' (the old window of 30 left 5 unlooked-at)", all(starved.label_of(t) == RULE_OFF_WHY for t in held),
          sorted({starved.label_of(t) for t in held}))
    check("none of them has a queue row, and every one is still open (not closed, not deleted)", all(starved.queue_rows(t) == [] and starved.status_of(t) == "open" for t in held))
    check("the first call is not labelled held", starved.label_of(eligible) == "", starved.label_of(eligible))
    marks = admin(urls, "SELECT id, xmin::text FROM pipeline_tasks WHERE workspace_id = %s AND kind = 'short_callback' ORDER BY id", starved.ws)
    passes(urls, 4, now + timedelta(minutes=5))
    check("after 5 passes the first call has exactly ONE queue row, still queued", starved.queue_rows(eligible) == [("first_call", "queued")], starved.queue_rows(eligible))
    check("after 5 passes the held to-dos are still open, unqueued and labelled the same", all(starved.queue_rows(t) == [] and starved.status_of(t) == "open"
                                                                                                  and starved.label_of(t) == RULE_OFF_WHY for t in held))
    check("a pass rewrites nothing it has labelled already (the rows are the very same versions)",
          admin(urls, "SELECT id, xmin::text FROM pipeline_tasks WHERE workspace_id = %s AND kind = 'short_callback' ORDER BY id", starved.ws) == marks)
    check("exactly one queue row exists in the whole workspace", len(starved.queue_rows()) == 1, starved.queue_rows())

    print("  (the cause, shown by removing it: the same code, the held to-dos closed, in a copy of the situation)")
    other = World(urls, "removed", 3)
    other.rules(short_callback=False)
    held2 = [other.todo(other.person()[0], "short_callback", now - timedelta(days=2) + timedelta(minutes=i)) for i in range(HELD)]
    first2 = other.todo(other.person()[0], "first_call", now - timedelta(hours=1))
    admin(urls, "UPDATE pipeline_tasks SET status = 'cancelled', done_at = now(), result = 'test: closed' WHERE workspace_id = %s AND kind = 'short_callback'", other.ws)
    passes(urls, 1, now + timedelta(minutes=20))
    check("with the held to-dos closed the first call is queued, exactly as with them held and the fix in", other.queue_rows(first2) == [("first_call", "queued")]
          and all(other.queue_rows(t) == [] for t in held2))


def mixed_rules(urls, warn: Warnings, now: datetime) -> None:
    print("\n3. mixed enabled and disabled rules")
    w = World(urls, "mixed", 4, numbers=45)
    w.rules(short_callback=False, interest_followup=False, resume_chase=True)
    off1 = [w.todo(w.person("new")[0], "short_callback", now - timedelta(days=3) + timedelta(minutes=i)) for i in range(31)]
    off2 = [w.todo(w.person("decision_pending")[0], "interest_followup", now - timedelta(days=2) + timedelta(minutes=i)) for i in range(6)]
    on = {"first_call": [w.todo(w.person("new")[0], "first_call", now - timedelta(hours=3 - i)) for i in range(3)],
          "resume_chase": [w.todo(w.person("resume_pending")[0], "resume_chase", now - timedelta(hours=2)) for _ in range(2)],
          "agreed_callback": [w.todo(w.person("new")[0], "agreed_callback", now - timedelta(hours=1))]}
    passes(urls, 1, now)
    check("every to-do of a rule that is ON is queued in the first pass (first calls, resume reminders, agreed call-backs), though 37 older ones are held",
          all(w.queue_rows(t) for ts in on.values() for t in ts) and len(w.queued_tasks()) == 6, w.queue_rows())
    check("none of the 37 of the two switched-off rules is queued, all are open, all say 'switched off'",
          all(w.queue_rows(t) == [] and w.status_of(t) == "open" and w.label_of(t) == RULE_OFF_WHY for t in off1 + off2))
    check("the queued ones carry no waiting label", all(w.label_of(t) == "" for ts in on.values() for t in ts))
    check("a rule set to true is on (as it always was), an absent rule is on", w.queue_rows(on["resume_chase"][0]) == [("resume_chase", "queued")])


def switched_off_and_on(urls, warn: Warnings, now: datetime) -> None:
    print("\n4. a rule switched off and back on")
    w = World(urls, "toggle", 5, numbers=HELD + 3)
    w.rules(short_callback=False)
    todos = [w.todo(w.person("new")[0], "short_callback", now - timedelta(days=2) + timedelta(minutes=i)) for i in range(HELD)]
    first = w.todo(w.person("new")[0], "first_call", now - timedelta(hours=1))
    passes(urls, 2, now)
    check("while it is off: the first call is queued and the 35 are held, labelled", w.queue_rows(first) == [("first_call", "queued")]
          and w.queued_tasks() == {first} and all(w.label_of(t) == RULE_OFF_WHY for t in todos))
    admin(urls, "UPDATE workspaces SET pipeline_rules = '{}'::jsonb WHERE id = %s", w.ws)
    passes(urls, 1, now + timedelta(minutes=10))
    got = w.queued_tasks() & set(todos)
    check("switched back on: the next pass queues a window of 30 of them, the OLDEST first", len(got) == 30 and got == set(todos[:30]), len(got))
    check("  those queued lose their 'switched off' label", all(w.label_of(t) == "" for t in got))
    check("  the other 5 keep waiting for the next pass (not lost)", all(w.queue_rows(t) == [] and w.status_of(t) == "open" for t in todos[30:]))
    passes(urls, 1, now + timedelta(minutes=11))
    check("the next pass queues the remaining 5: all 35 are queued, one row each, none closed", w.queued_tasks() >= set(todos)
          and all(len(w.queue_rows(t)) == 1 for t in todos), len(w.queued_tasks()))
    late = w.todo(w.person("new")[0], "short_callback", now)
    w.rules(short_callback=False)
    passes(urls, 1, now + timedelta(minutes=12))
    check("switched off again: a new to-do of the rule is held and labelled, and nothing already queued is touched",
          w.queue_rows(late) == [] and w.label_of(late) == RULE_OFF_WHY and len(w.queued_tasks()) == HELD + 1)
    check("no workspace pass failed with an error", no_errors(warn), warn.seen)


def number_waiting(urls, warn: Warnings, now: datetime) -> None:
    print("\n5. a number that already has a call waiting")
    w = World(urls, "waiting", 6)
    clash = []
    for i in range(HELD):          # each of 35 people has a call to their number queued already (an agreed call-back) AND an older to-do of another rule
        person, phone = w.person("new")
        waiting_task = w.todo(person, "agreed_callback", now + timedelta(days=1))             # not due yet; its queue row is what waits
        admin(urls, "INSERT INTO outbound_calls (workspace_id, to_number, purpose, pipeline_step, pipeline_task_id, status, due_at, consent_at, consent_said)"
                    " VALUES (%s, %s, 'pipeline', 'agreed_callback', %s, 'queued', now() + interval '1 day', now(), 'test')", w.ws, phone, waiting_task)
        clash.append(w.todo(person, "short_callback", now - timedelta(days=2) + timedelta(minutes=i)))
    eligible = w.todo(w.person("new")[0], "first_call", now - timedelta(hours=1))
    before = len(w.queue_rows())
    passes(urls, 1, now)
    check("35 to-dos older than the first call cannot be queued (their numbers have a call waiting): the first call is queued by the first pass",
          w.queue_rows(eligible) == [("first_call", "queued")], w.queue_rows(eligible))
    check("they are labelled 'another call to this number is waiting', open, with no queue row of their own",
          all(w.label_of(t) == NUMBER_WAITING_WHY and w.status_of(t) == "open" and w.queue_rows(t) == [] for t in clash), sorted({w.label_of(t) for t in clash}))
    check("the waiting calls are untouched, and exactly one new row was made (the first call's)", len(w.queue_rows()) == before + 1)
    passes(urls, 3, now + timedelta(minutes=5))
    check("after more passes: the same, and the first call still has just one row", w.queue_rows(eligible) == [("first_call", "queued")] and len(w.queue_rows()) == before + 1)
    admin(urls, "UPDATE outbound_calls SET status = 'done', closed_at = now() WHERE workspace_id = %s AND pipeline_step = 'agreed_callback'", w.ws)
    passes(urls, 2, now + timedelta(minutes=10))
    check("once the waiting calls are over, the to-dos are queued (30 in a pass, then the rest) and their label is cleared",
          all(w.queue_rows(t) == [("short_callback", "queued")] and w.label_of(t) == "" for t in clash), [w.queue_rows(t) for t in clash if not w.queue_rows(t)][:2])
    check("no workspace pass failed with an error", no_errors(warn), warn.seen)


def no_employee(urls, warn: Warnings, now: datetime) -> None:
    print("\n6. no live AI employee with a number")
    w = World(urls, "noemp", 7, employee=False)
    todos = [w.todo(w.person("new")[0], "first_call", now - timedelta(hours=5 - i)) for i in range(3)]
    asked_not, _ = w.person("new", no_contact=True)
    blocked = w.todo(asked_not, "first_call", now - timedelta(hours=9))
    passes(urls, 2, now)
    check("with no employee at all nothing is queued, every to-do stays open and says why", w.queue_rows() == [] and all(w.status_of(t) == "open" and w.label_of(t) == NO_EMPLOYEE_WHY for t in todos),
          [w.label_of(t) for t in todos])
    check("a to-do for someone who asked not to be contacted is still closed, as before (the checks that close to-dos still run)",
          w.status_of(blocked) == "cancelled", w.status_of(blocked))
    w.give_employee(with_number=False)
    passes(urls, 1, now + timedelta(minutes=5))
    check("a live employee WITHOUT an active number is no employee: still nothing queued, same label", w.queue_rows() == [] and all(w.label_of(t) == NO_EMPLOYEE_WHY for t in todos))
    admin(urls, "INSERT INTO phone_numbers (workspace_id, e164, employee_id) VALUES (%s, %s, %s)", w.ws, "+9180790000000", w.employee)
    passes(urls, 1, now + timedelta(minutes=10))
    check("with an employee and a number, the next pass queues all three, and the label is cleared", all(w.queue_rows(t) == [("first_call", "queued")] and w.label_of(t) == "" for t in todos))
    check("no workspace pass failed with an error", no_errors(warn), warn.seen)


def unchanged(urls, warn: Warnings, now: datetime) -> None:
    print("\n7. what is unchanged")
    w = World(urls, "same", 8)
    run = admin(urls, "INSERT INTO pipeline_runs (workspace_id, sheet, people, state, paused_at) VALUES (%s, 'students', 2, 'paused', now()) RETURNING id", w.ws)[0][0]
    in_paused = w.todo(w.person("new")[0], "first_call", now - timedelta(hours=2), run=run)
    ok = w.todo(w.person("new")[0], "first_call", now - timedelta(hours=1))
    dnc_person, dnc_phone = w.person("new")
    dnc = w.todo(dnc_person, "first_call", now - timedelta(hours=3))
    admin(urls, "INSERT INTO do_not_call (workspace_id, number, source) VALUES (%s, %s, 'team')", w.ws, dnc_phone)
    passes(urls, 2, now)
    check("a to-do in a paused Live calling run is not queued and is not labelled (it waits there, as before)", w.queue_rows(in_paused) == [] and w.label_of(in_paused) == "" and w.status_of(in_paused) == "open")
    check("a number on the do-not-call list is not queued and its to-do is closed, as before", w.queue_rows(dnc) == [] and w.status_of(dnc) == "cancelled", w.status_of(dnc))
    check("an ordinary eligible first call is queued", w.queue_rows(ok) == [("first_call", "queued")])
    check("no workspace pass failed with an error", no_errors(warn), warn.seen)


def main() -> int:
    print("Queue starvation: the first call is no longer hidden behind to-dos that cannot be queued")
    warn = Warnings()
    logging.getLogger().addHandler(warn)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    with throwaway_database() as urls:
        original_scenario(urls, warn, now)
        mixed_rules(urls, warn, now)
        switched_off_and_on(urls, warn, now)
        number_waiting(urls, warn, now)
        no_employee(urls, warn, now)
        unchanged(urls, warn, now)
    print()
    print("all checks passed" if not failures else f"{failures} CHECK(S) FAILED")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
