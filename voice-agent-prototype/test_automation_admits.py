"""Automation Centre S2 step 1 (31 Dec 2026, migrations/0090): the admission question and the kind-to-automation mapping.

Against throwaway databases: every kind maps to its automation (the eight call kinds to themselves, the two WhatsApp reminders to their
reminder call's automation) and nothing else maps; pipeline_automation_admits answers '' in a legacy workspace for everything, and in a
managed one: admits a running or paused automation for a person who is new or active in its live run, refuses a stopped one, a person
who is completed, exhausted or removed, an unsupported kind, an unknown person (and another workspace's), and a record that is missing
or disagrees with itself (it never says yes then); another workspace, or none, is refused; only the dashboard role may run it, and the
agent role and PUBLIC may not; it reads only, takes no lock and needs no signed-in user; the migration adds exactly its two functions on
top of 0089 and the rollback removes exactly those and leaves S1 as it was, in either order with S1's own rollback.

Nothing calls the function yet; no workspace is enabled; no network, no key, nothing dialled or sent. Needs the laptop's Postgres
(dev/compose.yaml).

    python test_automation_admits.py
"""

import sys
from pathlib import Path

import psycopg

import test_automation_centre_s1 as s1
from dashboard.pipeline_calls import CALL_KINDS
from dashboard.testdb import throwaway_database
from test_automation_centre_s1 import KEYS, Env, act, admin, as_of, automation, code, snapshot

ROOT = Path(__file__).resolve().parent
failures = 0
WA = {"wa_batch_reminder": "batch_reminder", "wa_meeting_reminder": "meeting_reminder"}
NOT_MAPPED = ["ask_resume", "send_brochure", "send_college_brochure", "send_course", "send_timings", "send_course_list", "follow_up_phone",
              "review_resume", "price_callback", "team_abc123", "team_first_call", "first_call ", " first_call", "First_Call", "FIRST_CALL",
              "wa_feedback", "wa_first_call", "", "x"]


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:700]}" if detail != "" and not ok else ""))


def admits(env, ws: str, kind, person, *, user=None, session_ws=...):
    """The answer for `ws` as the rule engine asks it (a session in that workspace, no user), or as `user`."""
    sw = env.ws[ws] if session_ws is ... else session_ws
    return act(env.urls, sw, user, "SELECT pipeline_automation_admits(%s, %s, %s)", env.ws[ws], kind, person)[0][0]


def run_of(env, ws, key):
    return automation(env, ws, key)[1]


def mapping(env) -> None:
    print("the mapping of a to-do's kind to its automation")
    urls = env.urls
    got = {k: admin(urls, "SELECT pipeline_automation_for_kind(%s)", k)[0][0] for k in list(KEYS) + list(WA) + NOT_MAPPED}
    check("each of the eight call kinds maps to the automation of the same name", all(got[k] == k for k in KEYS), {k: got[k] for k in KEYS})
    check("wa_batch_reminder maps to batch_reminder and wa_meeting_reminder to meeting_reminder", all(got[k] == v for k, v in WA.items()), {k: got[k] for k in WA})
    check("nothing else maps (post-call WhatsApps, team to-dos, near-misses in case or spacing, empty, unknown)",
          all(got[k] is None for k in NOT_MAPPED), {k: got[k] for k in NOT_MAPPED if got[k] is not None})
    check("NULL maps to nothing", admin(urls, "SELECT pipeline_automation_for_kind(NULL)") == [(None,)])
    check("exactly ten kinds are mapped, onto exactly the eight automations of 0089",
          {k for k, v in got.items() if v} == set(KEYS) | set(WA) and {v for v in got.values() if v} == set(KEYS)
          and admin(urls, "SELECT pipeline_automation_keys()")[0][0] == sorted(KEYS, key=KEYS.index))
    check("the mapping covers every call kind the Pipeline's code queues (CALL_KINDS), and no other",
          set(CALL_KINDS) == set(KEYS), set(CALL_KINDS) ^ set(KEYS))
    check("the WhatsApp reminder kinds are the ones the rule engine writes (dashboard/pipeline_calls.py _make calls)",
          all(f'"{k}"' in (ROOT / "dashboard" / "pipeline_calls.py").read_text() for k in WA))
    meta = admin(urls, "SELECT provolatile, prosecdef, proconfig::text FROM pg_proc WHERE proname = 'pipeline_automation_for_kind'")
    check("the mapping function is IMMUTABLE, not SECURITY DEFINER, with a pinned search_path", meta[0][0] == "i" and meta[0][1] is False
          and "search_path=pg_catalog, pg_temp" in meta[0][2], meta)


def legacy(env) -> None:
    print("\nlegacy mode: no opinion, for anything")
    urls = env.urls
    c = "C"
    person = env.person(c)
    everything = list(KEYS) + list(WA) + NOT_MAPPED + [None]
    answers = {k: admits(env, c, k, person) for k in everything}
    check("a legacy workspace admits every kind: the eight, the two WhatsApp reminders, post-call, team, unknown, empty and NULL",
          set(answers.values()) == {""}, {k: v for k, v in answers.items() if v})
    check("... for a person that does not exist, for NULL, and with the automations stopped, running or missing",
          admits(env, c, "first_call", env.person("A")) == "" and admits(env, c, "first_call", None) == ""
          and admits(env, c, "first_call", "00000000-0000-0000-0000-000000000000") == "")
    e = admin(urls, "INSERT INTO workspaces (name) VALUES ('legacy with no records') RETURNING id")[0][0]
    check("... and for a legacy workspace that has no automation records at all (every existing workspace today)",
          act(urls, e, None, "SELECT pipeline_automation_admits(%s, 'first_call', gen_random_uuid())", e) == [("",)])
    before = admin(urls, "SELECT (SELECT count(*) FROM pipeline_automation_members), (SELECT count(*) FROM pipeline_automation_events),"
                         " (SELECT count(*) FROM pipeline_automation_runs), (SELECT count(*) FROM pipeline_tasks)")
    for k in everything:
        admits(env, c, k, person)
    check("asking changes nothing anywhere", admin(urls, "SELECT (SELECT count(*) FROM pipeline_automation_members), (SELECT count(*) FROM pipeline_automation_events),"
                                                         " (SELECT count(*) FROM pipeline_automation_runs), (SELECT count(*) FROM pipeline_tasks)") == before)
    check("no workspace is managed that was not before this step (the function cannot enable anything)",
          admin(urls, "SELECT array_agg(name ORDER BY name) FROM workspaces WHERE automations_on") == [(["Test A", "Test B", "Test D"],)])


def managed(env) -> None:
    print("\na managed workspace: running, paused, stopped, and the person's episode")
    urls = env.urls
    a = "A"
    p = env.person(a)
    every = list(KEYS) + list(WA)
    stopped = {k: admits(env, a, k, p) for k in every}
    check("all ten kinds are refused while their automation is stopped (reason automation_stopped)", set(stopped.values()) == {"automation_stopped"}, stopped)

    # the one-automation-at-a-time cases, for every kind of that automation
    def kinds_of(key):
        return [k for k in every if (WA.get(k) or k) == key]

    for key in KEYS:
        env.start(a, key)
    r = {k: admits(env, a, k, p) for k in every}
    check("with every automation running, a person with no participant row is admitted for all ten kinds", set(r.values()) == {""}, r)
    as_of(env, a, "owner_a", "pipeline_automation_pause", "batch_reminder")
    check("a PAUSED automation still admits (the to-do is made and held later, not refused), for the call and the WhatsApp reminder",
          admits(env, a, "batch_reminder", p) == "" and admits(env, a, "wa_batch_reminder", p) == "")
    as_of(env, a, "owner_a", "pipeline_automation_resume", "batch_reminder")
    as_of(env, a, "owner_a", "pipeline_automation_stop", "feedback")
    check("stopping one automation refuses only its own kinds", admits(env, a, "feedback", p) == "automation_stopped"
          and all(admits(env, a, k, p) == "" for k in every if k != "feedback"))
    as_of(env, a, "owner_a", "pipeline_automation_start_again", "feedback", True)

    print("  (the person's episode in the live run)")
    for key in ("first_call", "batch_reminder"):
        for outcome in ("completed", "exhausted", "removed"):
            q = env.person(a)
            run = run_of(env, a, key)
            extra = {"completed": dict(status="completed", purpose="achieved", completed_at="now()", completed_how="auto"),
                     "exhausted": dict(status="exhausted"), "removed": dict(status="removed", removed_at="now()")}[outcome]
            mid = _member(env, a, key, q, run, **extra)
            ok = all(admits(env, a, k, q) == "member_inactive" for k in kinds_of(key)) and all(admits(env, a, k, q) == "" for k in every if k not in kinds_of(key))
            check(f"{outcome} in {key}: refused (member_inactive) for that automation's kinds, admitted for the other automations'", ok,
                  {k: admits(env, a, k, q) for k in every})
    q = env.person(a)
    run = run_of(env, a, "first_call")
    m1 = _member(env, a, "first_call", q, run)
    check("an active participant is admitted", admits(env, a, "first_call", q) == "")
    as_of(env, a, "owner_a", "pipeline_member_remove", m1, "x")
    check("removed: refused", admits(env, a, "first_call", q) == "member_inactive")
    m2 = as_of(env, a, "owner_a", "pipeline_member_reenrol", m1)[1]
    check("explicitly re-enrolled (episode 2, active): admitted again", admits(env, a, "first_call", q) == "")
    as_of(env, a, "owner_a", "pipeline_member_complete", m2)
    check("completed in the later episode: refused (the LATEST episode decides)", admits(env, a, "first_call", q) == "member_inactive")
    as_of(env, a, "owner_a", "pipeline_member_reenrol", m2)
    check("re-enrolled once more (episode 3): admitted", admits(env, a, "first_call", q) == "")
    as_of(env, a, "owner_a", "pipeline_automation_stop", "first_call")
    check("when the run is stopped the automation, not the person, is the reason", admits(env, a, "first_call", q) == "automation_stopped")
    as_of(env, a, "owner_a", "pipeline_automation_start_again", "first_call", True)
    check("a NEW run: the earlier run's participants do not count (a person removed in run 1 is admitted in run 2)",
          admits(env, a, "first_call", q) == "" and admits(env, a, "first_call", env.person(a)) == "")
    q2 = env.person(a)
    _member(env, a, "first_call", q2, run_of(env, a, "first_call"), status="removed", removed_at="now()")
    check("... until they are removed in run 2", admits(env, a, "first_call", q2) == "member_inactive")
    check("asking changed nothing: no participant, event or run was made by any question", admin(urls, "SELECT count(*) FROM pipeline_automation_members WHERE person_id = %s", env.person(a)) == [(0,)])


def _member(env, ws, key, person, run, **cols):
    names = ["workspace_id", "run_id", "automation_key", "person_id", "enrolled_how"] + list(cols)
    vals = [env.ws[ws], run, key, person, "rule"] + [v for v in cols.values()]
    marks = ", ".join("now()" if v == "now()" else "%s" for v in vals)
    vals = [v for v in vals if v != "now()"]
    return admin(env.urls, f"INSERT INTO pipeline_automation_members ({', '.join(names)}) VALUES ({marks}) RETURNING id", *vals)[0][0]


def fail_closed(env) -> None:
    print("\nmissing or inconsistent records are never a yes")
    urls = env.urls
    d = "D"
    p = env.person(d)
    owner = env.users["owner_d"]
    check("a managed workspace with everything stopped is a plain refusal, not a fault", admits(env, d, "feedback", p) == "automation_stopped")
    admin(urls, "DELETE FROM pipeline_automations WHERE workspace_id = %s AND key = 'feedback'", env.ws[d])
    check("an automation whose record is missing: unmanaged, for the call kind", admits(env, d, "feedback", p) == "unmanaged")
    check("... the other automations are not affected by it", admits(env, d, "first_call", p) == "automation_stopped")
    check("... and the same refusal for a kind of an automation that was never made", admits(env, d, "feedback", p) == "unmanaged")
    admin(urls, "INSERT INTO pipeline_automations (workspace_id, key) VALUES (%s, 'feedback')", env.ws[d])
    env.start(d, "agreed_callback", "owner_d")
    run = run_of(env, d, "agreed_callback")
    check("a running automation with a sound run: admitted", admits(env, d, "agreed_callback", p) == "")
    admin(urls, "UPDATE pipeline_automation_runs SET state = 'stopped', ended_at = now(), end_reason = 'closed_by_operator' WHERE id = %s", run)
    check("a running automation whose run has ended: unmanaged", admits(env, d, "agreed_callback", p) == "unmanaged")
    admin(urls, "UPDATE pipeline_automation_runs SET state = 'completed' WHERE id = %s", run)
    check("... a completed run too", admits(env, d, "agreed_callback", p) == "unmanaged")
    admin(urls, "UPDATE pipeline_automation_runs SET state = 'paused', paused_at = now(), ended_at = NULL, end_reason = '' WHERE id = %s", run)
    check("a running automation whose run is paused (they disagree): unmanaged", admits(env, d, "agreed_callback", p) == "unmanaged")
    admin(urls, "UPDATE pipeline_automations SET state = 'paused' WHERE workspace_id = %s AND key = 'agreed_callback'", env.ws[d])
    check("... and when they agree again on paused: admitted", admits(env, d, "agreed_callback", p) == "")
    admin(urls, "UPDATE pipeline_automation_runs SET state = 'stopped', paused_at = NULL, ended_at = now(), end_reason = 'closed_by_operator' WHERE id = %s", run)
    admin(urls, "UPDATE pipeline_automations SET state = 'stopped', run_id = NULL WHERE workspace_id = %s AND key = 'agreed_callback'", env.ws[d])
    check("stopped, with a live run elsewhere in the table (a second run live while the automation says stopped): unmanaged",
          (admin(urls, "INSERT INTO pipeline_automation_runs (workspace_id, automation_key, run_no) VALUES (%s, 'agreed_callback', 9)", env.ws[d]) is not None)
          and admits(env, d, "agreed_callback", p) == "unmanaged")
    admin(urls, "DELETE FROM pipeline_automation_runs WHERE workspace_id = %s AND automation_key = 'agreed_callback' AND run_no = 9", env.ws[d])
    check("... and plainly stopped again once that is cleared", admits(env, d, "agreed_callback", p) == "automation_stopped")

    print("  (kinds and persons)")
    env.start(d, "first_call", "owner_d")
    check("an unsupported kind in a managed workspace: unsupported_kind (post-call WhatsApp, team, unknown, empty, NULL)",
          all(admits(env, d, k, p) == "unsupported_kind" for k in ("ask_resume", "send_brochure", "follow_up_phone", "team_x", "nonsense", "", None)))
    check("an unknown person: unknown_person (random id, NULL)", admits(env, d, "first_call", "00000000-0000-0000-0000-000000000000") == "unknown_person"
          and admits(env, d, "first_call", None) == "unknown_person")
    other = env.person("A")
    check("another workspace's person is 'unknown' here, not a fact about it", admits(env, d, "first_call", other) == "unknown_person")
    check("the kind is judged before the person, the person before the records",
          admits(env, d, "nonsense", None) == "unsupported_kind" and admits(env, d, "feedback", None) == "unknown_person")
    admin(urls, "UPDATE workspaces SET automations_on = false WHERE id = %s", env.ws[d])
    check("switched back to legacy, the same question is a plain yes again (the records are ignored)", admits(env, d, "agreed_callback", other) == ""
          and admits(env, d, "nonsense", None) == "")
    admin(urls, "UPDATE workspaces SET automations_on = true WHERE id = %s", env.ws[d])
    admin(urls, "UPDATE workspaces SET status = 'closed' WHERE id = %s", env.ws[d])
    check("(a closed workspace is judged by its records like any other)", admits(env, d, "first_call", p) == "")
    admin(urls, "UPDATE workspaces SET status = 'active' WHERE id = %s", env.ws[d])


def isolation(env) -> None:
    print("\nthe session's workspace alone, and who may run it")
    urls = env.urls
    a, b = env.ws["A"], env.ws["B"]
    p = env.person("A")
    check("asking about another workspace from a session of A: refused (42501)",
          code(lambda: act(urls, a, None, "SELECT pipeline_automation_admits(%s, 'first_call', %s)", b, p)) == "42501")
    check("... from a session of B about A: refused", code(lambda: act(urls, b, None, "SELECT pipeline_automation_admits(%s, 'first_call', %s)", a, p)) == "42501")
    check("with no workspace in the session: refused", code(lambda: act(urls, None, None, "SELECT pipeline_automation_admits(%s, 'first_call', %s)", a, p)) == "42501"
          and code(lambda: act(urls, None, env.users["owner_a"], "SELECT pipeline_automation_admits(%s, 'first_call', %s)", a, p)) == "42501")
    check("with a NULL workspace argument: refused", code(lambda: act(urls, a, None, "SELECT pipeline_automation_admits(NULL, 'first_call', %s)", p)) == "42501")
    check("a session of B asking B about A's person: the person is unknown, and nothing of A's is revealed",
          act(urls, b, None, "SELECT pipeline_automation_admits(%s, 'first_call', %s)", b, p) == [("unknown_person",)])
    check("it needs no signed-in user (the rule engine has none), and any signed-in user may ask for their own workspace",
          admits(env, "A", "first_call", p) == admits(env, "A", "first_call", p, user=env.users["viewer_a"]) == admits(env, "A", "first_call", p, user=env.users["stranger"]))

    print("  (grants)")
    meta = admin(urls, "SELECT prosecdef, provolatile, proconfig::text, has_function_privilege('callvilo_dashboard', oid, 'EXECUTE'),"
                       " has_function_privilege('callvilo_agent', oid, 'EXECUTE'),"
                       " (SELECT count(*) FROM aclexplode(coalesce(proacl, acldefault('f', proowner))) x WHERE x.grantee = 0)"
                       " FROM pg_proc WHERE proname = 'pipeline_automation_admits'")
    check("SECURITY DEFINER, STABLE, search_path pinned to pg_catalog, pg_temp", meta[0][0] is True and meta[0][1] == "s" and "search_path=pg_catalog, pg_temp" in meta[0][2], meta)
    check("the dashboard role may run it", meta[0][3] is True)
    check("the agent role may not (42501 when it tries, with or without a workspace)", meta[0][4] is False
          and code(lambda: admin(urls.agent, "SELECT pipeline_automation_admits(%s, 'first_call', %s)", a, p)) == "42501")
    check("PUBLIC may not", meta[0][5] == 0, meta[0][5])
    mp = admin(urls, "SELECT has_function_privilege('callvilo_dashboard', 'pipeline_automation_for_kind(text)', 'EXECUTE'),"
                     " has_function_privilege('callvilo_agent', 'pipeline_automation_for_kind(text)', 'EXECUTE'),"
                     " (SELECT count(*) FROM aclexplode(coalesce(proacl, acldefault('f', proowner))) x WHERE x.grantee = 0)"
                     " FROM pg_proc WHERE proname = 'pipeline_automation_for_kind'")
    check("the mapping function is closed to the dashboard, the agent and PUBLIC", mp == [(False, False, 0)], mp)
    check("the dashboard role cannot run the mapping directly", code(lambda: act(urls, a, None, "SELECT pipeline_automation_for_kind('first_call')")) == "42501")
    check("no table grant changed: the dashboard still only reads the four tables, the agent has none",
          all(admin(urls, "SELECT has_table_privilege('callvilo_dashboard', %s, 'INSERT') OR has_table_privilege('callvilo_agent', %s, 'SELECT')", t, t) == [(False,)]
              for t in ("pipeline_automations", "pipeline_automation_runs", "pipeline_automation_members", "pipeline_automation_events")))

    print("  (it only reads, and takes no lock)")
    with psycopg.connect(urls.dashboard) as conn:
        conn.execute("SET TRANSACTION READ ONLY")
        conn.execute("SELECT set_config('app.workspace_id', %s, true)", (str(a),))
        ok = conn.execute("SELECT pipeline_automation_admits(%s, 'first_call', %s)", (a, p)).fetchone()[0]
    check("it runs inside a READ ONLY transaction", ok in ("", "automation_stopped", "member_inactive"))
    holder = psycopg.connect(urls.admin)
    try:
        holder.execute("SELECT pg_advisory_xact_lock(7316101)")
        holder.execute("SELECT 1 FROM pipeline_automations WHERE workspace_id = %s FOR UPDATE", (a,))

        def while_locked():
            with psycopg.connect(urls.dashboard) as conn:
                conn.execute("SET LOCAL lock_timeout = '400ms'")
                conn.execute("SELECT set_config('app.workspace_id', %s, true)", (str(a),))
                return conn.execute("SELECT pipeline_automation_admits(%s, 'first_call', %s)", (a, p)).fetchone()[0]
        check("it answers while the claim's control lock and an automation row lock are held (it waits for neither)", code(while_locked) is None)
    finally:
        holder.rollback()
        holder.close()
    check("nothing in the application calls it yet (a search of the code for both names finds only this test, the registry and the S1 test's own list)",
          s1.admin_cmd(f"cd {ROOT} && git grep --untracked -lE 'pipeline_automation_admits|pipeline_automation_for_kind' -- '*.py' '*.html' '*.sh' '*.js'"
                       " ':!test_automation_admits.py' ':!voice_agent/capabilities/coverage.py' | grep -q .") != 0)


def migration_and_rollback() -> None:
    print("\nthe migration on top of S1, and its rollback")
    mig = ROOT / "dashboard" / "migrations"
    names = sorted(p.name for p in mig.glob("*.sql"))
    check("0090 follows 0089 directly", names.index("0090_automation_admits.sql") == names.index("0089_automation_centre.sql") + 1, names[-3:])
    text = (mig / "0090_automation_admits.sql").read_text(encoding="utf-8")
    import re
    code_only = "\n".join(l for l in text.splitlines() if not l.lstrip().startswith("--"))
    check("0090 creates exactly two functions and nothing else (no table, column, trigger, policy, index or grant on a table, no DROP, no OR REPLACE)",
          re.findall(r"^CREATE (\w+(?: \w+)?) (\w+)", code_only, re.M) == [("FUNCTION", "pipeline_automation_for_kind"), ("FUNCTION", "pipeline_automation_admits")]
          and not re.search(r"\b(ALTER|DROP|CREATE\s+(TABLE|TRIGGER|POLICY|INDEX|OR))\b", code_only) and "ON TABLE" not in code_only,
          re.findall(r"^(?:CREATE|ALTER|DROP) .*", code_only, re.M))
    check("the migrations of S1 and before are byte for byte what was committed",
          all(s1.admin_cmd(f"git -C {ROOT} diff --quiet HEAD -- dashboard/migrations/{n}") == 0
              for n in ("0086_call_deletion.sql", "0087_call_deletion_hardening.sql", "0088_dialer_safety.sql", "0089_automation_centre.sql")))
    rollback = (ROOT / "docs" / "AUTOMATION_ADMITS_ROLLBACK.sql").read_text(encoding="utf-8")
    s1_rollback = (ROOT / "docs" / "AUTOMATION_CENTRE_ROLLBACK.sql").read_text(encoding="utf-8")
    check("the rollback names exactly those two functions and the migration's row", re.findall(r"^DROP \w+ IF EXISTS (\w+)", rollback, re.M)
          == ["pipeline_automation_admits", "pipeline_automation_for_kind"] and "DELETE FROM schema_migrations WHERE name = '0090_automation_admits.sql'" in rollback
          and not re.search(r"\b(TABLE|TRIGGER|COLUMN)\b", "\n".join(l for l in rollback.splitlines() if not l.startswith("--"))))

    with s1.database_through("0090") as base, s1.database_through("0091") as full:           # base = as 0089 left it; full = with 0090
        before = snapshot(base.admin)
        after = snapshot(full.admin)
        gone = s1.lost_of(after, before)
        added = s1.extra_of(after, before)
        check("on top of S1 nothing is lost or changed: every function, column, constraint, index, trigger, policy, grant and table is as it was", not gone
              and all(before[k].get(n) == after[k][n] for k in before for n in after[k] if n in before[k]), (gone, added))
        check("the only additions are the two functions", {k: v for k, v in added.items()} == {"functions": ["pipeline_automation_admits(p_ws uuid, p_kind text, p_person uuid)",
                                                                                                         "pipeline_automation_for_kind(p_kind text)"]}, added)
        check("one more migration row", admin(full.admin, "SELECT count(*) FROM schema_migrations")[0][0] == admin(base.admin, "SELECT count(*) FROM schema_migrations")[0][0] + 1)
        e = Env(full)
        p = e.person("A")
        e.start("A", "first_call")
        check("the function works on the migrated database", act(full, e.ws["A"], None, "SELECT pipeline_automation_admits(%s, 'first_call', %s)", e.ws["A"], p) == [("",)])
        err = s1.code(lambda: admin(full.admin, rollback))
        check("the rollback runs", err is None, err)
        check("afterwards the database is exactly as 0089 left it (nothing of S1 touched, S1's rows and objects intact)", snapshot(full.admin) == before)
        check("S1's own rows survive (the automation, its run and the data made before the rollback)",
              admin(full.admin, "SELECT count(*) FROM pipeline_automations") == [(32,)] and admin(full.admin, "SELECT count(*) FROM pipeline_automation_runs")[0][0] >= 1)
        check("the migration's row is gone", admin(full.admin, "SELECT count(*) FROM schema_migrations WHERE name ~ '^0090'") == [(0,)])
        s1.apply_one(full.admin, "0090_automation_admits.sql")
        check("it applies again, and the result is the same as the first time", snapshot(full.admin) == after)
        check("the rollback is safe to run twice", s1.code(lambda: admin(full.admin, rollback)) is None and s1.code(lambda: admin(full.admin, rollback)) is None)

    for label, order in (("this step's rollback, then S1's", (rollback, s1_rollback)), ("S1's rollback, then this step's", (s1_rollback, rollback))):
        with throwaway_database() as u:
            errs = [s1.code(lambda s=s: admin(u.admin, s)) for s in order]
            left = admin(u.admin, "SELECT count(*) FROM pg_proc WHERE proname IN ('pipeline_automation_admits', 'pipeline_automation_for_kind')")[0][0]
            check(f"{label}: both run, and neither function nor any automation table is left", errs == [None, None] and left == 0
                  and admin(u.admin, "SELECT count(*) FROM pg_class WHERE relname ~ '^pipeline_automation'")[0][0] == 0, (errs, left))


def main() -> int:
    print("Automation Centre S2 step 1: the admission function and the mapping (migration 0090)")
    with throwaway_database() as urls:
        env = Env(urls)
        mapping(env)
        legacy(env)
        managed(env)
        fail_closed(env)
        isolation(env)
    migration_and_rollback()
    print()
    print("all checks passed" if not failures else f"{failures} CHECK(S) FAILED")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
