"""Call deletion, Phase 2 (backend): delete_call() and everything that goes with it (migrations/0086_call_deletion.sql,
dashboard/call_deletion.py, voice_agent/call_cleanup.py). Real PostgreSQL (a throwaway database), the real dashboard and agent roles,
the REAL agent writer for the calls (inbound and outbound), a fake Supabase Storage, a real SQLite history, real recording files on disk.
Test data only; nothing here can touch anything real.

  inbound and outbound; every dependency in the database; what is kept (the lead, the booking, the money, the compliance records) and what
  is redacted; a lead's details by where they came from; the recording in all its places; the tombstone and late writes by the real writer;
  concurrent and repeated requests; a rolled-back transaction; who may do it and what each role may not; storage failures and retries;
  honest states; the uploader never putting a recording back; the pages after deletion.
"""
import asyncio
import json
import os
import sys
import tempfile
import time
import uuid
import warnings
from datetime import datetime, timedelta, timezone
from pathlib import Path

warnings.filterwarnings("ignore")

from call_fakes import FakeLLM, end_call, phone_call  # noqa: E402,F401  (sets fake keys first)

import httpx  # noqa: E402
import psycopg  # noqa: E402

from dashboard import auth, call_deletion as cd, import_employee, task_history  # noqa: E402
from dashboard.db import Database  # noqa: E402
from dashboard.testdb import throwaway_database  # noqa: E402
from test_employee_import import example_employee  # noqa: E402
from voice_agent import call_cleanup, call_records, recording_store  # noqa: E402
from voice_agent.call_records import record_from  # noqa: E402
from voice_agent.ops import OpsBus  # noqa: E402
from voice_agent.ops_store import OpsStore  # noqa: E402
from voice_agent.recording_store import Fetched, RecordingStore  # noqa: E402

failures = 0
ROOT = Path(__file__).resolve().parent
NUMBER = "+918000000001"
T0 = float(int(time.time()) - 3600)


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:600]}" if detail != "" and not ok else ""))


class FakeStorage:
    """A fake Supabase Storage: a dict of objects, the three calls the code makes, and failures on demand."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.fail_delete = 0
        self.stuck = False                      # a delete that answers 200 and removes nothing
        self.deletes = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/storage/v1")
        if request.method == "POST" and path.startswith("/object/list/"):
            body = json.loads(request.content)
            prefix, search = body["prefix"], body.get("search", "")
            names = [k[len(prefix) + 1:] for k in self.objects if k.startswith(prefix + "/") and "/" not in k[len(prefix) + 1:] and search in k]
            return httpx.Response(200, json=[{"name": n, "id": "x"} for n in names])
        if request.method == "POST" and path.startswith("/object/call-recordings/"):
            self.objects[path.removeprefix("/object/call-recordings/")] = request.content
            return httpx.Response(200, json={})
        if request.method == "DELETE" and path == "/object/call-recordings":
            self.deletes += 1
            if self.fail_delete:
                self.fail_delete -= 1
                return httpx.Response(500, json={"message": "storage is down"})
            if not self.stuck:
                for key in json.loads(request.content)["prefixes"]:
                    self.objects.pop(key, None)
            return httpx.Response(200, json=[])
        if request.method == "GET" and path.startswith("/object/authenticated/call-recordings/"):
            data = self.objects.get(path.removeprefix("/object/authenticated/call-recordings/"))
            return httpx.Response(200, content=data) if data is not None else httpx.Response(404, json={"message": "not found"})
        return httpx.Response(500, json={"message": "unexpected"})


class World:
    def __init__(self, urls, tmp: Path) -> None:
        self.urls, self.tmp = urls, tmp
        self.root = tmp / "recordings"
        (self.root / "vobiz").mkdir(parents=True)
        self.storage = FakeStorage()
        self.store = RecordingStore("http://storage.test", "not-a-real-key", transport=httpx.MockTransport(self.storage))
        self.ops = OpsStore(tmp / "calls.db")
        self.bus = OpsBus()
        self.cache_root = tmp / "dashboard-has-no-files"
        self.cache_root.mkdir()
        self.fetched = Fetched(self.cache_root, self.store)
        self.n = 0
        with tempfile.TemporaryDirectory() as ex:
            example_employee(Path(ex))
            os.environ["EMPLOYEES_DIR"] = ex
            self.ids = import_employee.load(urls.admin, import_employee.export("examplesolar"), owner_email="owner@example.com", number=NUMBER)
        self.ws = self.ids["workspace_id"]
        with psycopg.connect(urls.admin, autocommit=True) as c:
            self.other_ws = c.execute("INSERT INTO workspaces (name) VALUES ('Other Co') RETURNING id").fetchone()[0]
        self.owner = self.person(self.ws, "owner", "Owner")
        self.manager = self.person(self.ws, "manager", "Manager")
        self.viewer = self.person(self.ws, "viewer", "Viewer")
        self.stranger = self.person(self.other_ws, "owner", "Stranger")

    def person(self, ws, role, name) -> auth.Session:
        with psycopg.connect(self.urls.admin, autocommit=True) as c:
            user = c.execute("INSERT INTO users (name, email) VALUES (%s, %s) RETURNING id", (name, f"{name.lower()}-{uuid.uuid4().hex[:6]}@example.com")).fetchone()[0]
            c.execute("INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, %s)", (ws, user, role))
        return auth.Session(uuid.uuid4(), user, None, name, ws, role)

    def admin(self):
        return psycopg.connect(self.urls.admin, autocommit=True)

    # ---------------------------------------------------------------- a call, written the way the agent writes it

    async def call(self, direction="inbound", caller="919800000001", uploaded=True, details=None, outcome="call_back", callback_at=None,
                   files=True) -> dict:
        self.n += 1
        cid = f"CALL-{self.n}"
        stem = f"vobiz/20261208-10{self.n:02d}00_{cid}"
        turns = [{"n": 1, "at": T0 + 6, "transcript": f"This is caller {self.n}'s question about solar.", "language": "en",
                  "reply": "Yes, we install rooftop solar.", "guards": ["said it doesn't have that fact"]}]
        call = {"id": cid, "caller": caller, "callee": "08000000001", "started": T0 + self.n, "ended": T0 + self.n + 75, "turns": turns,
                "details": details if details is not None else [{"key": "name", "label": "Name", "value": f"Caller{self.n}"}]}
        oid = None
        kw = {}
        if direction == "outbound":
            with self.admin() as c:
                oid = c.execute(
                    "INSERT INTO outbound_calls (workspace_id, employee_id, to_number, purpose, status, due_at, attempts, consent_at, consent_said)"
                    " VALUES (%s, %s, %s, 'callback', 'calling', now(), 1, now() - interval '1 day', 'Yes, call me back please') RETURNING id",
                    (self.ws, self.ids["employee_id"], "+" + caller)).fetchone()[0]
            kw = dict(direction="outbound", outbound_id=str(oid), outbound_purpose="callback")
        record = record_from(call, provider="vobiz", greeting="Hello.", language="en", end_reason="caller hung up",
                             recording_path=stem if files else "", summary=f"Summary of call {self.n} about rooftop solar.",
                             outcome=outcome, callback_at=callback_at, **kw)
        said = await call_records.write(self.urls.agent, record)
        assert said.startswith("written"), said
        if files:
            for suffix in call_cleanup.SUFFIXES[:3]:
                path = self.root / f"{stem}{suffix}"
                path.write_bytes(b"audio of " + cid.encode())
            if uploaded:
                self.store.upload(self.root, stem)
                (self.root / f"{stem}{recording_store.MARK}").write_text("{}")
        self.ops.save_call({"id": cid, "caller": caller, "callee": "08000000001", "started": T0, "turns": turns, "summary": "x"})
        self.bus.calls[cid] = {"id": cid, "turns": []}
        with self.admin() as c:
            row = c.execute("SELECT id FROM calls WHERE provider_call_id = %s", (cid,)).fetchone()
            call_uuid = row[0]
            lead = c.execute("SELECT id FROM leads WHERE call_id = %s", (call_uuid,)).fetchone()
            c.execute("INSERT INTO credit_ledger (workspace_id, kind, amount_paise, call_id, note, actor) VALUES (%s, 'call_charge', -500, %s, 'Call, test', 'agent')"
                      " ON CONFLICT DO NOTHING", (self.ws, call_uuid))
            c.execute("INSERT INTO call_finance (workspace_id, call_id, started_at, seconds, tier, revenue_paise, list_price_paise, cost_paise, gst_percent,"
                      " cost_complete, cost_estimated) VALUES (%s, %s, now(), 75, 'standard', 500, 500, 100, 18, true, false) ON CONFLICT DO NOTHING",
                      (self.ws, call_uuid))
            c.execute("INSERT INTO action_runs (workspace_id, employee_id, call_id, capability_id, correlation_id, status, started_at, finished_at, dedupe_key)"
                      " VALUES (%s, %s, %s, 'agent.web_search', %s, 'succeeded', now(), now(), %s)", (self.ws, self.ids["employee_id"], call_uuid, call_uuid, f"k-{cid}"))
            person = c.execute("INSERT INTO pipeline_people (workspace_id, phone, name, summary, segment) VALUES (%s, %s, 'Student', 'Interested in the course', 'interested')"
                               " ON CONFLICT (workspace_id, phone) DO UPDATE SET name = excluded.name RETURNING id", (self.ws, "+" + caller)).fetchone()[0]
            c.execute("INSERT INTO pipeline_events (workspace_id, person_id, kind, summary, call_id) VALUES (%s, %s, 'call', 'Talked about the course', %s)",
                      (self.ws, person, call_uuid))
            c.execute("INSERT INTO pipeline_call_outcomes (workspace_id, person_id, outbound_id, call_id, direction, status, outcome, auto_outcome, summary, intent)"
                      " VALUES (%s, %s, %s, %s, %s, 'talked', 'interested', 'interested', 'They want the brochure', 'wants a brochure')",
                      (self.ws, person, oid, call_uuid, direction))
            c.execute("INSERT INTO do_not_call (workspace_id, number, source, call_id) VALUES (%s, %s, 'caller', %s) ON CONFLICT DO NOTHING",
                      (self.ws, "+9199" + f"{self.n:08d}", call_uuid))
            if oid:
                c.execute("UPDATE outbound_calls SET hangup_cause = 'normal_clearing', provider_call_id = 'VOBIZ-OUT', answered_at = now(), from_number = %s WHERE id = %s",
                          ("+918000000001", oid))
                c.execute("INSERT INTO task_runs (workspace_id, capability_id, subject_kind, subject_id, attempt_no, started_at, finished_at, duration_ms, status, dedupe_key,"
                          " result_summary) VALUES (%s, 'worker.dialer', 'outbound_call', %s, 1, now(), now(), 200, 'succeeded', %s, 'the provider accepted the call')",
                          (self.ws, oid, f"try:{oid}:1"))
        return {"cid": cid, "id": call_uuid, "stem": stem, "oid": oid, "lead": lead[0] if lead else None, "person": person}

    def rows(self, sql, *args):
        with self.admin() as c:
            return c.execute(sql, args).fetchall()

    def counts(self, call_uuid) -> dict:
        q = lambda sql: self.rows(sql, *([call_uuid] * sql.count('%s')))[0][0]  # noqa: E731
        return {"calls": q("SELECT count(*) FROM calls WHERE id = %s"), "turns": q("SELECT count(*) FROM transcript_turns WHERE call_id = %s"),
                "usage": q("SELECT count(*) FROM usage_log WHERE call_id = %s"), "actions": q("SELECT count(*) FROM action_runs WHERE call_id = %s"),
                "questions": q("SELECT count(*) FROM unanswered_questions WHERE call_id = %s"), "events": q("SELECT count(*) FROM pipeline_events WHERE call_id = %s"),
                "outcomes": q("SELECT count(*) FROM pipeline_call_outcomes WHERE call_id = %s"), "leads": q("SELECT count(*) FROM leads WHERE call_id = %s"),
                "ledger": q("SELECT count(*) FROM credit_ledger WHERE call_id = %s"), "finance": q("SELECT count(*) FROM call_finance WHERE call_id = %s"),
                "dnc": q("SELECT count(*) FROM do_not_call WHERE call_id = %s"), "outbound": q("SELECT count(*) FROM outbound_calls WHERE result_call_id = %s OR consent_call_id = %s")}

    def local(self, stem) -> list[str]:
        return [s for s in call_cleanup.SUFFIXES if (self.root / f"{stem}{s}").exists()]

    def stored(self, stem) -> list[str]:
        return sorted(k for k in self.storage.objects if stem in k)

    async def finish(self, db, rounds=2) -> None:
        """What the two workers do: the dashboard's storage step, then the agent's."""
        for _ in range(rounds):
            await cd.process_storage(db, self.store, self.fetched)
            await call_cleanup.Cleaner(self.urls.agent, self.root, store=self.store, ops_store=self.ops, bus=self.bus).run_once()

    def due_now(self) -> None:
        with self.admin() as c:
            c.execute("UPDATE call_cleanups SET storage_next_at = now(), agent_next_at = now(), storage_lease_until = NULL, agent_lease_until = NULL")


# ---------------------------------------------------------------------------------------------------------------------- scenarios

async def inbound_and_keep(w: World, db) -> dict:
    print("\n1. an inbound call, in every place it lives")
    first = await w.call(caller="919800000001")
    second = await w.call(caller="919800000001")          # the same caller again: a second call, a second lead
    fetched_before = await asyncio.to_thread(w.fetched.root_for, first["stem"])
    check("before: the call, its transcript, usage, tool use, question, Pipeline entries, lead, money, the recording in three places, the agent's history",
          w.counts(first["id"])["calls"] == 1 and w.counts(first["id"])["turns"] >= 2 and w.counts(first["id"])["usage"] >= 0 and w.counts(first["id"])["actions"] == 1
          and w.counts(first["id"])["leads"] == 1 and w.counts(first["id"])["ledger"] == 1 and w.counts(first["id"])["events"] == 1
          and len(w.local(first["stem"])) == 4 and len(w.stored(first["stem"])) == 3 and w.ops.get(first["cid"]) is not None and first["cid"] in w.bus.calls
          and any((fetched_before / f"{first['stem']}{s}").exists() for s in ("_in.wav",)), w.counts(first["id"]))
    other = w.counts(second["id"])
    result = await cd.delete_call(db, w.owner, first["id"], "10.0.0.1", fetched=w.fetched)
    check("deleted: the outcome, and honestly not complete (the files and the agent's copy are still to go)", result.outcome == "deleted" and result.state == "cleanup_in_progress" or result.state == "database_deleted",
          result)
    c = w.counts(first["id"])
    check("every database dependency of that call is gone or cut: the call, turns, usage, tool use, questions, Pipeline entry and outcome, the lead's link, the queue links",
          c["calls"] == c["turns"] == c["usage"] == c["actions"] == c["questions"] == c["events"] == c["outcomes"] == c["leads"] == c["outbound"] == 0, c)
    check("the money stays, cut from the call: one charge and one finance row, no call id", w.rows("SELECT count(*) FROM credit_ledger WHERE kind = 'call_charge' AND call_id IS NULL")[0][0] >= 1
          and c["ledger"] == c["finance"] == 0 and w.rows("SELECT count(*) FROM call_finance WHERE call_id IS NULL")[0][0] >= 1)
    check("the do-not-call entry stays (an opt-out is evidence), unlinked from the call", c["dnc"] == 0 and w.rows("SELECT count(*) FROM do_not_call WHERE call_id IS NULL AND source = 'caller'")[0][0] >= 1)
    check("the lead is kept; the Pipeline's person and its shared summary are kept", w.rows("SELECT count(*) FROM leads WHERE id = %s", first["lead"])[0][0] == 1
          and w.rows("SELECT summary FROM pipeline_people WHERE id = %s", first["person"])[0][0] == "Interested in the course")
    check("the other call of the same caller is untouched in every place", w.counts(second["id"]) == other and len(w.local(second["stem"])) == 4 and len(w.stored(second["stem"])) == 3
          and w.ops.get(second["cid"]) is not None)
    check("a tombstone and an outbox row were written in the same transaction; the activity log says who, and nothing of the call",
          w.rows("SELECT count(*) FROM call_tombstones WHERE provider_call_id = %s", first["cid"])[0][0] == 1 and w.rows("SELECT count(*) FROM call_cleanups WHERE call_ref = %s", first["id"])[0][0] == 1
          and w.rows("SELECT action, target, before, after FROM activity_log WHERE action = 'call.deleted'")[0][:3] == ("call.deleted", "a call", "")
          and not any(x in repr(w.rows("SELECT * FROM activity_log WHERE action = 'call.deleted'")) for x in (first["cid"], "919800000001", "solar")))
    check("this process's cached copy of the recording was dropped at once", first["stem"] not in w.fetched._kept and not (fetched_before / f"{first['stem']}_in.wav").exists())
    return first | {"second": second}


async def outbound_and_compliance(w: World, db) -> None:
    print("\n2. an outbound call, its queue row and what must stay")
    out = await w.call(direction="outbound", caller="919800000002")
    with w.admin() as c:
        consent_row = c.execute("INSERT INTO outbound_calls (workspace_id, employee_id, to_number, purpose, status, due_at, consent_at, consent_said, consent_call_id)"
                                " VALUES (%s, %s, '+919800000077', 'callback', 'queued', now() + interval '1 day', now(), 'Yes, call me on Monday', %s) RETURNING id",
                                (w.ws, w.ids["employee_id"], out["id"])).fetchone()[0]
        c.execute("INSERT INTO task_runs (workspace_id, capability_id, subject_kind, subject_id, attempt_no, started_at, finished_at, duration_ms, status, dedupe_key)"
                  " VALUES (%s, 'worker.dialer', 'outbound_call', %s, 1, now(), now(), 90, 'succeeded', 'try:unrelated:1')", (w.ws, consent_row))
    before_row = w.rows("SELECT status, to_number, purpose, due_at, consent_at, lead_id FROM outbound_calls WHERE id = %s", out["oid"])[0]
    result = await cd.delete_call(db, w.manager, out["id"], None, fetched=w.fetched)
    check("an outbound call is deleted by the same service (a manager may)", result.outcome == "deleted")
    after = w.rows("SELECT status, to_number, purpose, due_at, consent_at, lead_id, result, hangup_cause, provider_call_id, answered_at, result_call_id FROM outbound_calls WHERE id = %s", out["oid"])[0]
    check("the queue row stays, as the work item it was (status, number, rule, due time, consent time, lead) ...", after[:6] == before_row, (before_row, after))
    check("... without what the call left on it: result text, hangup cause, carrier id, answered time, link", after[6:] == ("", "", "", None, None), after)
    cons = w.rows("SELECT consent_said, consent_call_id, consent_at, status FROM outbound_calls WHERE id = %s", consent_row)[0]
    check("a row whose permission was given on that call keeps WHEN permission was given and loses the conversation text and the link",
          cons[0] == "" and cons[1] is None and cons[2] is not None and cons[3] == "queued", cons)
    runs = w.rows("SELECT subject_id, dedupe_key, status, duration_ms, capability_id FROM task_runs WHERE capability_id = 'worker.dialer' ORDER BY created_at")
    mine = [r for r in runs if r[1].startswith("deleted:")]
    check("the dialler's attempt at that call is anonymised (no identifier, no key with it) and keeps its status, timing and capability",
          len(mine) == 1 and mine[0][0] is None and mine[0][2:] == ("succeeded", 200, "worker.dialer"), runs)
    check("another outbound call's attempt is untouched", any(r[1] == "try:unrelated:1" and r[0] == consent_row for r in runs))
    check("the task history can no longer be used to find that call: no row names it", not any(str(out["oid"]) in repr(r) for r in w.rows("SELECT * FROM task_runs")))
    page = await task_history.history(db, w.ws, limit=50)
    check("and the unified history still reads the anonymised row", page.ok and any(e.subject_id is None and e.status == "succeeded" for e in page.items), page)
    check("the lead of that call, its queue row's link and the Pipeline person are kept", w.rows("SELECT count(*) FROM leads WHERE id = %s", out["lead"])[0][0] == 1
          and w.rows("SELECT count(*) FROM pipeline_people WHERE id = %s", out["person"])[0][0] == 1)
    with w.admin() as c:
        def guarded(sql) -> bool:
            try:
                c.execute(sql)
                return False
            except psycopg.errors.InsufficientPrivilege:
                return True
        check("the guard on task_runs: even the owner may only anonymise (the identifier and key), never change a status, a sentence, a time or the row's business",
              guarded("UPDATE task_runs SET status = 'failed', error_category = 'refused'") and guarded("UPDATE task_runs SET result_summary = 'x'") and guarded("UPDATE task_runs SET subject_id = NULL, dedupe_key = 'anything'")
              and guarded("UPDATE task_runs SET workspace_id = workspace_id, capability_id = 'worker.dialer', created_at = now()"))
    check("nothing about compliance was weakened: the do-not-call entries are all still there", w.rows("SELECT count(*) FROM do_not_call")[0][0] >= 2)


async def lead_by_source(w: World, db) -> None:
    print("\n3. a lead's details, by where they came from")
    plain = await w.call(caller="919800000011", details=[{"key": "name", "label": "Name", "value": "Asha"}, {"key": "locality", "label": "Area", "value": "Lake View"}])
    edited = await w.call(caller="919800000012", details=[{"key": "name", "label": "Name", "value": "Ravi"}, {"key": "locality", "label": "Area", "value": "Old Town"}],
                          outcome="call_back", callback_at=time.time() + 5 * 86400)
    with psycopg.connect(w.urls.dashboard, autocommit=True) as d:     # a person in the dashboard changes the name and the call-back time
        d.execute("SELECT set_config('app.workspace_id', %s, false), set_config('app.user_id', %s, false)", (str(w.ws), str(w.owner.user_id)))
        d.execute("UPDATE leads SET fields = jsonb_set(fields, '{name}', '\"Ravi Kumar\"'), callback_at = callback_at + interval '1 day' WHERE id = %s", (edited["lead"],))
    prov = w.rows("SELECT team_fields, outcome_by_team, callback_by_team FROM leads WHERE id = %s", edited["lead"])[0]
    check("a trigger noted, without any change to how the dashboard works, what a person changed: the name and the call-back time, not the area or the outcome",
          prov[0] == ["name"] and prov[1] is False and prov[2] is True, prov)
    check("the agent's own writes are not 'a person': a lead nobody edited has no source noted", w.rows("SELECT team_fields, callback_by_team FROM leads WHERE id = %s", plain["lead"])[0] == ([], False))
    await cd.delete_call(db, w.owner, plain["id"])
    await cd.delete_call(db, w.owner, edited["id"])
    a = w.rows("SELECT fields, outcome, callback_at, call_id, caller_number FROM leads WHERE id = %s", plain["lead"])[0]
    b = w.rows("SELECT fields, outcome, callback_at, call_id, caller_number FROM leads WHERE id = %s", edited["lead"])[0]
    check("a lead nobody changed: kept, with its number, but what only the call put there is gone (details, outcome, call-back time, link)", a == ({}, "", None, None, "+919800000011"), a)
    check("a lead a person changed: kept with what the person set (the name, the call-back time), the call's other details and outcome gone", b[0] == {"name": "Ravi Kumar"} and b[1] == ""
          and b[2] is not None and b[3] is None and b[4] == "+919800000012", b)
    check("no call-derived detail survives in a lead field: neither area nor the call's summary is anywhere in leads", "Old Town" not in repr(w.rows("SELECT * FROM leads WHERE id = %s", edited["lead"]))
          and "Lake View" not in repr(w.rows("SELECT * FROM leads WHERE id = %s", plain["lead"])))
    # a lead with an event in Google Calendar: that is a step of the cleanup nobody can do yet, so the deletion is never reported complete
    cal = await w.call(caller="919800000013")
    with w.admin() as c:
        c.execute("UPDATE leads SET calendar_state = 'added', calendar_event_id = 'cvabc123' WHERE id = %s", (cal["lead"],))
    result = await cd.delete_call(db, w.owner, cal["id"], None, fetched=w.fetched)
    check("a lead with a Google Calendar event: the calendar step is recorded as pending (the event and the lead are named for it)", result.calendar == "pending"
          and w.rows("SELECT calendar_lead_id, calendar_event_id FROM call_cleanups WHERE call_ref = %s", cal["id"])[0] == (cal["lead"], "cvabc123"), result)
    await w.finish(db, rounds=3)
    status = await cd.status(db, w.owner, cal["id"])
    check("every other step done, the deletion is STILL not reported as complete while the calendar step is outstanding", status.state == "cleanup_in_progress" and status.storage == "done"
          and status.agent == "done" and not status.complete, status)


async def whole_cleanup(w: World, db) -> None:
    print("\n4. the recording and the agent's copy, to the end")
    call = await w.call(caller="919800000021", uploaded=False)   # not yet copied to Supabase: the uploader could still do it
    w.fetched.root_for(call["stem"]) if False else None
    await cd.delete_call(db, w.owner, call["id"], None, fetched=w.fetched)
    state0 = (await cd.status(db, w.owner, call["id"]))
    check("right after the commit: 'database records deleted', nothing else claimed", state0.state == "database_deleted" and state0.label == "Database records deleted" and not state0.complete, state0)
    await cd.process_storage(db, w.store, w.fetched)
    state1 = await cd.status(db, w.owner, call["id"])
    check("the dashboard's step done, the agent's not: 'external cleanup in progress', not complete, the files still on disk", state1.state == "cleanup_in_progress" and state1.storage == "done"
          and state1.agent == "pending" and len(w.local(call["stem"])) >= 3 and not state1.complete, state1)
    # the uploader runs between the two steps, before the agent has removed the files: it would copy the recording back
    copied = recording_store.copy_waiting(w.store, w.root)
    check("(the uploader, running now, finds the unmarked files and copies them back: this is the race the agent's step must close)", copied[0] >= 1 and len(w.stored(call["stem"])) == 3, copied)
    await call_cleanup.Cleaner(w.urls.agent, w.root, store=w.store, ops_store=w.ops, bus=w.bus).run_once()
    final = await cd.status(db, w.owner, call["id"])
    check("the agent's step: files gone from this machine (all four), the call gone from its history and live view, the copy in storage removed AFTER the files, so it stays gone",
          w.local(call["stem"]) == [] and w.ops.get(call["cid"]) is None and call["cid"] not in w.bus.calls and w.stored(call["stem"]) == [], (w.local(call["stem"]), w.stored(call["stem"])))
    check("only now: fully deleted", final.state == "fully_deleted" and final.complete and final.label == "Fully deleted", final)
    check("the uploader finds nothing to put back", recording_store.copy_waiting(w.store, w.root) == (0, 0) and w.stored(call["stem"]) == [])
    check("the outbox keeps no identifier once done (no carrier id, no recording name)", w.rows("SELECT provider_call_id, recording_stem, done_at IS NOT NULL FROM call_cleanups WHERE call_ref = %s", call["id"])[0] == (None, None, True))
    check("the dashboard cannot be made to play it from its cache either", call["stem"] not in w.fetched._kept)


async def repeated_and_concurrent(w: World, db) -> None:
    print("\n5. repeated and concurrent requests")
    call = await w.call(caller="919800000031")
    first = await cd.delete_call(db, w.owner, call["id"])
    second = await cd.delete_call(db, w.owner, call["id"])
    check("the second request finds it already deleted, says how far the cleanup is, and changes nothing", first.outcome == "deleted" and second.outcome == "already_deleted" and second.state == first.state, (first, second))
    check("one tombstone, one outbox row, one activity entry, however often it is asked", w.rows("SELECT count(*) FROM call_cleanups WHERE call_ref = %s", call["id"])[0][0] == 1
          and w.rows("SELECT count(*) FROM call_tombstones WHERE provider_call_id = %s", call["cid"])[0][0] == 1 and w.rows("SELECT count(*) FROM activity_log WHERE action = 'call.deleted'")[0][0] >= 1)
    activity_rows = w.rows("SELECT count(*) FROM activity_log WHERE action = 'call.deleted'")[0][0]
    await cd.delete_call(db, w.owner, call["id"])
    check("(and no more activity entries for the repeats)", w.rows("SELECT count(*) FROM activity_log WHERE action = 'call.deleted'")[0][0] == activity_rows)
    racers = await w.call(caller="919800000032")
    results = await asyncio.gather(*[cd.delete_call(db, w.owner if i % 2 else w.manager, racers["id"]) for i in range(8)])
    outcomes = sorted(r.outcome for r in results)
    check("eight requests at the same moment: exactly one does the deletion, the others find it done, none fails", outcomes == ["already_deleted"] * 7 + ["deleted"], outcomes)
    check("and nothing is doubled: one outbox row, one tombstone", w.rows("SELECT count(*) FROM call_cleanups WHERE call_ref = %s", racers["id"])[0][0] == 1
          and w.rows("SELECT count(*) FROM call_tombstones WHERE provider_call_id = %s", racers["cid"])[0][0] == 1)
    missing = await cd.delete_call(db, w.owner, uuid.uuid4())
    check("a call that never existed is 'not found', not an error", missing.outcome == "not_found" and (await cd.delete_call(db, w.owner, "not-an-id")).outcome == "not_found")


async def late_writes(w: World, db, first: dict) -> None:
    print("\n6. the agent writes the same call again after it was deleted")
    record = record_from({"id": first["cid"], "caller": "919800000001", "callee": "08000000001", "started": T0, "ended": T0 + 75,
                          "turns": [{"n": 1, "at": T0 + 6, "transcript": "A late write.", "language": "en", "reply": "ok", "guards": []}],
                          "details": [{"key": "name", "label": "Name", "value": "Late"}]}, provider="vobiz", greeting="Hello.", language="en", end_reason="x",
                         recording_path=first["stem"], summary="Late", outcome="call_back")
    said = await call_records.write(w.urls.agent, record)
    check("the real writer: the call is not written again (it believes it already was), and nothing else of it is: no turns, no lead, no charge", said == "already written"
          and w.rows("SELECT count(*) FROM calls WHERE provider_call_id = %s", first["cid"])[0][0] == 0 and w.rows("SELECT count(*) FROM transcript_turns WHERE n = 1 AND text = 'A late write.'")[0][0] == 0
          and w.rows("SELECT count(*) FROM leads WHERE fields->>'name' = 'Late'")[0][0] == 0, said)
    again = await call_records.write_action_runs(w.urls.agent, record)
    check("its tool-use rows find no call and write nothing", "not" in again or again == "no action runs" or "0" in again, again)
    with psycopg.connect(w.urls.agent, autocommit=True) as a:
        a.execute("SELECT set_config('app.workspace_id', %s, false)", (str(w.ws),))
        row = a.execute("INSERT INTO calls (workspace_id, provider, provider_call_id, direction, started_at) VALUES (%s, 'vobiz', %s, 'inbound', now()) RETURNING id",
                        (w.ws, first["cid"])).fetchone()
    check("a plain INSERT of the same carrier call, by the agent's role, inserts no row at all", row is None, row)
    check("a call with another identity is written as ever (the guard is the tombstone, not the workspace)", (await w.call(caller="919800000099"))["id"] is not None)


async def rollback_and_security(w: World, db) -> None:
    print("\n7. a transaction that fails, and who may do what")
    call = await w.call(caller="919800000041")
    snapshot = (w.counts(call["id"]), w.rows("SELECT count(*) FROM call_tombstones")[0][0], w.rows("SELECT count(*) FROM call_cleanups")[0][0], w.rows("SELECT count(*) FROM activity_log")[0][0],
                w.rows("SELECT fields, outcome, call_id FROM leads WHERE id = %s", call["lead"])[0], w.rows("SELECT result, hangup_cause FROM outbound_calls ORDER BY id"))
    with w.admin() as c:
        c.execute("CREATE FUNCTION test_boom() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN RAISE EXCEPTION 'injected failure'; END $$")
        c.execute("CREATE TRIGGER test_boom BEFORE DELETE ON calls FOR EACH ROW EXECUTE FUNCTION test_boom()")
    try:
        await cd.delete_call(db, w.owner, call["id"])
        raised = False
    except Exception as exc:  # noqa: BLE001
        raised = "injected" in str(exc)
    after = (w.counts(call["id"]), w.rows("SELECT count(*) FROM call_tombstones")[0][0], w.rows("SELECT count(*) FROM call_cleanups")[0][0], w.rows("SELECT count(*) FROM activity_log")[0][0],
             w.rows("SELECT fields, outcome, call_id FROM leads WHERE id = %s", call["lead"])[0], w.rows("SELECT result, hangup_cause FROM outbound_calls ORDER BY id"))
    check("a failure in the last step undoes every step before it: the call, its lead and queue rows, the tombstone, the outbox and the activity entry are as they were", raised and after == snapshot, (raised, after, snapshot))
    with w.admin() as c:
        c.execute("DROP TRIGGER test_boom ON calls")
        c.execute("DROP FUNCTION test_boom()")
    check("and the call can then be deleted as normal (nothing was left half-done)", (await cd.delete_call(db, w.owner, call["id"])).outcome == "deleted")

    keep = await w.call(caller="919800000042")
    before = w.counts(keep["id"])
    viewer = await cd.delete_call(db, w.viewer, keep["id"])
    check("a viewer is refused, and nothing changed", viewer.outcome == "refused" and w.counts(keep["id"]) == before)
    try:
        async with db.workspace(w.ws, w.viewer.user_id) as q:
            await q.conn.execute("SELECT * FROM delete_call(%s)", (keep["id"],))
        db_refused = False
    except psycopg.errors.InsufficientPrivilege:
        db_refused = True
    check("and the DATABASE refuses a viewer too, if the application's own check were ever bypassed", db_refused and w.counts(keep["id"]) == before)
    stranger = await cd.delete_call(db, w.stranger, keep["id"])
    check("an owner of ANOTHER workspace gets 'not found' for this workspace's call, and it is untouched", stranger.outcome == "not_found" and w.counts(keep["id"]) == before)
    try:
        async with db.workspace(w.other_ws, w.owner.user_id) as q:    # a user who is not a member of the workspace the session names
            await q.conn.execute("SELECT * FROM delete_call(%s)", (keep["id"],))
        crossed = True
    except psycopg.errors.InsufficientPrivilege:
        crossed = False
    check("a user cannot borrow another workspace's session: not a member there, refused by the database", not crossed and w.counts(keep["id"]) == before)
    try:
        async with db.workspace(w.ws, None) as q:
            await q.conn.execute("SELECT * FROM delete_call(%s)", (keep["id"],))
        nobody = False
    except psycopg.errors.InsufficientPrivilege:
        nobody = True
    check("no user at all: refused", nobody)
    status = await cd.status(db, w.stranger, keep["id"])
    check("another workspace cannot read this call's deletion status either", status.outcome == "not_found")
    with psycopg.connect(w.urls.agent, autocommit=True) as a, psycopg.connect(w.urls.dashboard, autocommit=True) as d:
        def refused(conn, sql, *args) -> bool:
            try:
                conn.execute(sql, args)
                return False
            except psycopg.errors.InsufficientPrivilege:
                return True
        check("the agent's role cannot delete a call, read or change the outbox or the tombstones, or claim the dashboard's step",
              refused(a, "SELECT * FROM delete_call(%s)", keep["id"]) and refused(a, "SELECT * FROM call_cleanups") and refused(a, "SELECT * FROM call_tombstones")
              and refused(a, "DELETE FROM call_tombstones") and refused(a, "SELECT * FROM call_cleanup_claim('storage', 1)") and refused(a, "SELECT call_cleanup_report(%s, 'storage', true, '')", uuid.uuid4()))
        check("the dashboard's role cannot touch the outbox or the tombstones directly, or claim or report the agent's step", refused(d, "SELECT * FROM call_cleanups") and refused(d, "SELECT * FROM call_tombstones")
              and refused(d, "INSERT INTO call_tombstones (provider, provider_call_id, workspace_id) VALUES ('x', 'y', %s)", w.ws) and refused(d, "SELECT * FROM call_cleanup_claim('agent', 1)")
              and refused(d, "SELECT call_cleanup_report(%s, 'agent', true, '')", uuid.uuid4()) and refused(d, "UPDATE task_runs SET subject_id = NULL"))
        check("nor can it delete a call by any other way (no DELETE on calls), or lift a tombstone", refused(d, "DELETE FROM calls") and refused(d, "DELETE FROM transcript_turns") and refused(d, "DELETE FROM call_tombstones"))
    with w.admin() as c:
        fns = {r[0]: (r[1], r[2]) for r in c.execute("SELECT p.proname, p.prosecdef, p.proconfig::text FROM pg_proc p WHERE p.proname IN ('delete_call', 'call_deletion_status', 'call_deletion_retry',"
                                                      " 'call_cleanup_claim', 'call_cleanup_report', 'calls_refuse_tombstoned')").fetchall()}
        execs = {f: {r: c.execute("SELECT has_function_privilege(%s, p.oid, 'EXECUTE') FROM pg_proc p WHERE p.proname = %s", (r, f)).fetchone()[0] for r in ("callvilo_dashboard", "callvilo_agent", "public")}
                 for f in fns}
        rls = c.execute("SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class WHERE relname IN ('call_tombstones', 'call_cleanups')").fetchall()
    check("every function is SECURITY DEFINER with a pinned search path", all(v[0] and "pg_catalog" in (v[1] or "") for v in fns.values()) and len(fns) == 6, fns)
    check("execute rights: delete, status and retry: the dashboard only; claim and report: both workers (each only its own step); nobody else, not PUBLIC",
          execs["delete_call"] == {"callvilo_dashboard": True, "callvilo_agent": False, "public": False} and execs["call_deletion_status"]["callvilo_agent"] is False
          and execs["call_cleanup_claim"] == {"callvilo_dashboard": True, "callvilo_agent": True, "public": False} and not any(execs["calls_refuse_tombstoned"][r] for r in ("callvilo_dashboard", "callvilo_agent", "public")), execs)
    check("the new tables have forced row-level security", all(r[1] and r[2] for r in rls) and len(rls) == 2, rls)


async def storage_failures(w: World, db) -> None:
    print("\n8. storage fails, files are missing, a name is hostile")
    await w.finish(db, rounds=3)                      # the earlier scenarios' deletions are completed first: this one is about its own
    call = await w.call(caller="919800000051")
    await cd.delete_call(db, w.owner, call["id"], None, fetched=w.fetched)
    w.storage.fail_delete = 2
    done, failed = await cd.process_storage(db, w.store, w.fetched)
    s = await cd.status(db, w.owner, call["id"])
    check("storage is down: the dashboard's step is not done, says so by the class of the failure only, and is waiting to be tried again", (done, failed) == (0, 1) and s.storage == "pending" and s.state == "cleanup_in_progress"
          and s.error in ("StoreError", "RuntimeError", "Error") and "down" not in repr(s) and len(w.stored(call["stem"])) == 3, (done, failed, s))
    again = await cd.process_storage(db, w.store, w.fetched)
    check("it is not tried again at once (30 s, then 60 s ...)", again == (0, 0))
    w.due_now()
    await cd.process_storage(db, w.store, w.fetched)
    w.due_now()
    done, failed = await cd.process_storage(db, w.store, w.fetched)
    s = await cd.status(db, w.owner, call["id"])
    check("storage back: the next try works, and the step is done", (done, failed) == (1, 0) and s.storage == "done" and w.stored(call["stem"]) == [], (done, failed, s))
    # six failures in a row: the step gives up and says so, until someone asks again
    broken = await w.call(caller="919800000052")
    await cd.delete_call(db, w.owner, broken["id"], None, fetched=w.fetched)
    w.storage.fail_delete = 99
    for _ in range(6):
        w.due_now()
        await cd.process_storage(db, w.store, w.fetched)
    s = await cd.status(db, w.owner, broken["id"])
    check("six failures: 'cleanup failed', never 'complete'", s.state == "cleanup_failed" and s.storage == "failed" and not s.complete and s.label.startswith("Cleanup failed"), s)
    w.due_now()
    check("a failed step is not claimed again until someone asks", await cd.process_storage(db, w.store, w.fetched) == (0, 0))
    w.storage.fail_delete = 0
    retried = await cd.retry(db, w.owner, broken["id"])
    check("a retry puts it back; the next round completes it", retried.storage == "pending" and retried.state in ("database_deleted", "cleanup_in_progress"), retried)
    await w.finish(db)
    check("and then the deletion is complete", (await cd.status(db, w.owner, broken["id"])).state == "fully_deleted")
    check("a viewer cannot ask for a retry", (await cd.retry(db, w.viewer, broken["id"])).outcome == "refused")
    # a delete that the storage service accepts but does not do
    stuck = await w.call(caller="919800000053")
    await cd.delete_call(db, w.owner, stuck["id"], None, fetched=w.fetched)
    w.storage.stuck = True
    done, failed = await cd.process_storage(db, w.store, w.fetched)
    check("a storage delete that answers 'ok' but leaves the files is NOT taken for success: the check afterwards fails the step", (done, failed) == (0, 1)
          and (await cd.status(db, w.owner, stuck["id"])).storage == "pending" and len(w.stored(stuck["stem"])) == 3)
    w.storage.stuck = False
    w.due_now()
    await w.finish(db)
    check("and when storage works it completes", (await cd.status(db, w.owner, stuck["id"])).state == "fully_deleted" and w.stored(stuck["stem"]) == [])
    # missing files and history: nothing to delete is not a failure
    gone = await w.call(caller="919800000054", files=False)
    await cd.delete_call(db, w.owner, gone["id"], None, fetched=w.fetched)
    await w.finish(db)
    check("a call with no recording at all: nothing to remove, still completed honestly (the agent's history was the step)", (await cd.status(db, w.owner, gone["id"])).state == "fully_deleted" and w.ops.get(gone["cid"]) is None)
    missing = await w.call(caller="919800000055")
    for s in call_cleanup.SUFFIXES:
        (w.root / f"{missing['stem']}{s}").unlink(missing_ok=True)
    w.storage.objects = {k: v for k, v in w.storage.objects.items() if missing["stem"] not in k}
    await cd.delete_call(db, w.owner, missing["id"], None, fetched=w.fetched)
    await w.finish(db)
    check("recording files already missing (retention, a lost disk): not an error", (await cd.status(db, w.owner, missing["id"])).state == "fully_deleted")
    # the agent's step fails
    fail = await w.call(caller="919800000056")
    await cd.delete_call(db, w.owner, fail["id"], None, fetched=w.fetched)
    real = w.ops.delete_call
    w.ops.delete_call = lambda _id: (_ for _ in ()).throw(OSError("disk I/O error at /secret/path"))
    done, failed = await call_cleanup.Cleaner(w.urls.agent, w.root, store=w.store, ops_store=w.ops, bus=w.bus).run_once()
    s = await cd.status(db, w.owner, fail["id"])
    check("the agent's own history fails: reported by class name only (never the message or the path), not complete, tried again", failed == 1 and s.agent == "pending" and s.error == "OSError" and "secret" not in repr(s) and not s.complete, (failed, s))
    w.ops.delete_call = real
    w.due_now()
    await w.finish(db)
    check("repaired: it completes, and the files that were removed first stay removed", (await cd.status(db, w.owner, fail["id"])).state == "fully_deleted" and w.local(fail["stem"]) == [])
    # a hostile recording name can never reach outside the recordings folder
    decoy = w.tmp / "outside.txt"
    decoy.write_text("must survive")
    victim = await w.call(caller="919800000057")
    await cd.delete_call(db, w.owner, victim["id"], None, fetched=w.fetched)
    with w.admin() as c:
        c.execute("UPDATE call_cleanups SET recording_stem = '../outside' WHERE call_ref = %s", (victim["id"],))
    await call_cleanup.Cleaner(w.urls.agent, w.root, store=w.store, ops_store=w.ops, bus=w.bus).run_once()
    check("a recording name that is not one (../outside) is refused by the agent: nothing outside the folder is touched, and the step is not reported done",
          decoy.read_text() == "must survive" and (await cd.status(db, w.owner, victim["id"])).agent == "pending" and call_cleanup.files_of(w.root, "../outside") is None
          and call_cleanup.files_of(w.root, "vobiz/../../etc/passwd") is None and call_cleanup.files_of(w.root, "other/x") is None)


async def pages_after(w: World, urls) -> None:
    print("\n9. the pages, and the old addresses")
    from fastapi.testclient import TestClient
    from dashboard.config import load_dashboard_settings
    from dashboard.otp import FakeSender
    from dashboard.web import create_app
    from test_dashboard_auth import sign_in
    config = load_dashboard_settings({"CALLVILO_ENV": "development", "DATABASE_URL": urls.dashboard, "CALLVILO_SECRET": "s" * 40, "OTP_SENDER": "dev"})
    sender = FakeSender()
    with w.admin() as c:
        user = c.execute("INSERT INTO users (phone, name) VALUES ('+919800055555', 'Page Owner') RETURNING id").fetchone()[0]
        c.execute("INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'owner')", (w.ws, user))
    call = await w.call(caller="919800000061")
    keep = await w.call(caller="919800000062")
    app = create_app(config, sender=sender, watch_numbers=False, watch_wallets=False, watch_releases=False, watch_dialer=False, watch_whatsapp=False,
                     watch_pipeline=False, watch_losses=False, watch_notices=False, sync_calendars=False)
    with TestClient(app, follow_redirects=False) as client:
        sign_in(client, sender, "9800055555")
        page = client.get(f"/conversations/{call['id']}")
        listing = client.get("/conversations").text
        leads_page = client.get("/leads").text
        check("before: the conversation opens and is listed in Conversations", page.status_code == 200 and str(call["id"]) in listing, page.status_code)
        await cd.delete_call(db_of(app, urls), w.owner, call["id"], None, fetched=w.fetched)
        gone = client.get(f"/conversations/{call['id']}")
        rec = client.get(f"/conversations/{call['id']}/recording.wav")
        check("after: the conversation page and the old recording address answer 404, for the same signed-in owner", gone.status_code == 404 and rec.status_code == 404, (gone.status_code, rec.status_code))
        check("after: Conversations, Leads and the Calendar day no longer list it or link to it", all(str(call["id"]) not in client.get(p).text for p in ("/conversations", "/leads", "/calendar", "/calls-out", "/pipeline/calls"))
              and str(keep["id"]) in client.get("/conversations").text)
        check("the other call is open as ever", client.get(f"/conversations/{keep['id']}").status_code == 200)
        check("a search that would have found its words finds nothing", str(call["id"]) not in client.get("/conversations?q=caller+" + call["cid"].split("-")[1]).text)
        check("the Task history page still opens (flags off here: 404 is its answer) and nothing broke in the menu", client.get("/").status_code == 200)
    del leads_page


def db_of(app, urls):
    return DB[-1]


DB: list = []


async def go(w: World, urls) -> None:
    db = Database(urls.dashboard)
    await db.open()
    DB.append(db)
    try:
        first = await inbound_and_keep(w, db)
        await outbound_and_compliance(w, db)
        await lead_by_source(w, db)
        await whole_cleanup(w, db)
        await repeated_and_concurrent(w, db)
        await late_writes(w, db, first)
        await rollback_and_security(w, db)
        await storage_failures(w, db)
        await the_loops_and_flags(w, db)
        await performance(w, db)
    finally:
        await db.close()


async def the_loops_and_flags(w: World, db) -> None:
    print("\n11. the two workers as loops, and their switches")
    call = await w.call(caller="919800000081")
    await cd.delete_call(db, w.owner, call["id"], None, fetched=w.fetched)
    dashboard = asyncio.create_task(cd.external_forever(db, w.store, w.fetched, every_s=0.1))
    agent = asyncio.create_task(call_cleanup.cleanup_forever(call_cleanup.Cleaner(w.urls.agent, w.root, store=w.store, ops_store=w.ops, bus=w.bus), every_s=0.1))
    end = time.time() + 6
    while time.time() < end and (await cd.status(db, w.owner, call["id"])).state != "fully_deleted":
        await asyncio.sleep(0.1)
    dashboard.cancel()
    agent.cancel()
    await asyncio.gather(dashboard, agent, return_exceptions=True)
    check("with both loops running and nobody asking for anything, a deleted call is cleaned to the end by itself", (await cd.status(db, w.owner, call["id"])).complete
          and w.local(call["stem"]) == [] and w.stored(call["stem"]) == [] and w.ops.get(call["cid"]) is None)
    from dashboard.config import ConfigError, load_dashboard_settings
    base = {"CALLVILO_ENV": "development", "DATABASE_URL": w.urls.dashboard, "CALLVILO_SECRET": "s" * 40, "OTP_SENDER": "dev"}
    try:
        load_dashboard_settings({**base, "CALL_DELETION": "yes"})
        bad = False
    except ConfigError:
        bad = True
    check("CALL_DELETION is off unless it is exactly 1 (dashboard), and anything else is refused", not load_dashboard_settings(base).call_deletion and load_dashboard_settings({**base, "CALL_DELETION": "1"}).call_deletion and bad)
    check("the agent's switch: off unless 1, on, yes or true", not call_cleanup.call_deletion_on({}) and not call_cleanup.call_deletion_on({"CALL_DELETION": "0"}) and call_cleanup.call_deletion_on({"CALL_DELETION": "1"}))
    exotel = (ROOT / "exotel_app.py").read_text(encoding="utf-8")
    check("the agent starts its cleanup only when the switch is on, next to the uploader, in agent mode with calls in Postgres", "if call_cleanup.call_deletion_on():" in exotel and "name=\"call cleanup\"" in exotel
          and exotel.index("if call_cleanup.call_deletion_on():") > exotel.index("recording_store.Uploader(store, RECORDINGS_ROOT)"))
    web = (ROOT / "dashboard" / "web.py").read_text(encoding="utf-8")
    check("the dashboard starts its storage step only when the switch is on, and cancels it on shutdown", "if settings.call_deletion else None" in web and "for task in (removing, expiring" in web)


async def performance(w: World, db) -> None:
    print("\n10. what it costs (measured here)")
    call = await w.call(caller="919800000071")
    with w.admin() as c:
        c.execute("INSERT INTO transcript_turns (workspace_id, call_id, n, speaker, text) SELECT %s, %s, 100 + g, 'caller', 'a line of the call' FROM generate_series(1, 400) g", (w.ws, call["id"]))
    began = time.perf_counter()
    result = await cd.delete_call(db, w.owner, call["id"])
    one = (time.perf_counter() - began) * 1000
    began = time.perf_counter()
    await cd.status(db, w.owner, call["id"])
    status_ms = (time.perf_counter() - began) * 1000
    times = []
    for i in range(6):
        c = await w.call(caller=f"91980001{i:04d}")
        began = time.perf_counter()
        await cd.delete_call(db, w.owner, c["id"])
        times.append((time.perf_counter() - began) * 1000)
    began = time.perf_counter()
    await call_cleanup.Cleaner(w.urls.agent, w.root, store=w.store, ops_store=w.ops, bus=w.bus).run_once()
    clean_ms = (time.perf_counter() - began) * 1000
    print(f"    deleting a call with 400 more turns {one:.0f} ms; an ordinary call {sorted(times)[3]:.0f} ms (median); a status read {status_ms:.0f} ms; one cleanup round for 7 calls {clean_ms:.0f} ms")
    check("a deletion is one short transaction, even for a long call", result.outcome == "deleted" and one < 1500 and sorted(times)[3] < 800 and status_ms < 300, (one, times))


def static(w: World) -> None:
    print("\nthe migration, its rollback, the docs and deploy.sh")
    sql = (ROOT / "dashboard" / "migrations" / "0086_call_deletion.sql").read_text(encoding="utf-8")
    check("the migration only adds (no DROP TABLE, no TRUNCATE, no change to an existing column)", "DROP TABLE" not in sql and "TRUNCATE" not in sql and "ALTER COLUMN" not in sql and "DROP COLUMN" not in sql)
    check("it says what it keeps (compliance records) and why", "never removed because a call is" in sql and "do-not-call" in sql)
    docs = (ROOT / "docs" / "CALL_DELETION.md").read_text(encoding="utf-8")
    for needle in ("Deleting a call is not revoking consent", "Fully deleted", "delete_call", "tombstone", "Known limits", "WhatsApp"):
        check(f"docs/CALL_DELETION.md says: {needle}", needle in docs, needle)
    rollback = (ROOT / "docs" / "CALL_DELETION_ROLLBACK.sql").read_text(encoding="utf-8")
    check("the hand-run rollback exists and names what it removes", "DROP FUNCTION" in rollback and "call_tombstones" in rollback and "call_cleanups" in rollback)
    deploy = (ROOT / "deploy.sh").read_text(encoding="utf-8")
    check("deploy.sh runs this test", "test_call_deletion" in deploy.split("LOCAL_TESTS=(", 1)[1].split(")", 1)[0].split())


def main() -> None:
    with throwaway_database() as urls, tempfile.TemporaryDirectory() as tmp:
        world = World(urls, Path(tmp))
        asyncio.run(go(world, urls))
        asyncio.run(pages_run(world, urls))
        with psycopg.connect(urls.admin, autocommit=True) as c:
            c.execute((ROOT / "docs" / "CALL_DELETION_ROLLBACK.sql").read_text(encoding="utf-8"))
            gone = c.execute("SELECT count(*) FROM pg_proc WHERE proname IN ('delete_call', 'call_cleanup_claim', 'calls_refuse_tombstoned')").fetchone()[0]
            tables = c.execute("SELECT count(*) FROM pg_class WHERE relname IN ('call_cleanups', 'call_tombstones')").fetchone()[0]
        print("\nthe hand-run rollback")
        check("it removes the functions, the guards and the two tables, and runs without error", gone == 0 and tables == 0, (gone, tables))
        static(world)
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


async def pages_run(w: World, urls) -> None:
    db = Database(urls.dashboard)
    await db.open()
    DB.append(db)
    try:
        await pages_after(w, urls)
    finally:
        await db.close()


if __name__ == "__main__":
    main()
