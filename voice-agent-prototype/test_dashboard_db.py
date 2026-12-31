"""The dashboard database: migrations, and above all that one workspace cannot see or change
another's rows. Needs the laptop's Postgres (dev/compose.yaml); makes and drops its own
database (dashboard/testdb.py). Runs here only, before a push (deploy.sh LOCAL_TESTS).

Two workspaces, A and B, each get a row in every workspace table. Then, as the dashboard's
own role:
  * row-level security: with A's context, every table shows A's rows only, a query without
    any WHERE included; with no context, nothing at all; B's rows cannot be written,
    updated or deleted, nor fetched by id;
  * the query layer (dashboard/db.py) refuses a query that does not name its workspace, and
    a pooled connection does not carry one workspace's context into the next transaction;
  * every table with a workspace_id has row-level security on and forced, so a table added
    later without it fails here;
  * the credit ledger and published employee versions cannot be edited, and the agent role
    can read nothing yet.

    python test_dashboard_db.py
"""

import asyncio
import sys
import uuid

import psycopg
from psycopg.rows import dict_row

from dashboard.db import Database, UnscopedQuery
from dashboard.migrate import MIGRATIONS, MigrationError, checksum, migrate
from dashboard.testdb import throwaway_database

failures = 0
# Tables that hold no workspace's data and so have no row-level security. Anything else
# without it is a mistake (checked against the catalogue below).
# the dashboard role has no grant on these (call_tombstones and call_cleanups, 0086: reached only through delete_call() and its helpers)
CLOSED_TO_DASHBOARD = {"credit_alerts", "call_finance", "agent_serving", "call_tombstones", "call_cleanups"}
IDENTITY_TABLES = {"users", "otp_challenges", "sessions", "schema_migrations"}


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def make_workspace(conn, name: str, phone: str) -> dict:
    """A workspace with one row in every workspace table. Inserted as a superuser."""
    ids = {"ws": uuid.uuid4()}
    q = lambda sql, *args: conn.execute(sql, args).fetchone()[0]
    ids["user"] = q("INSERT INTO users (phone) VALUES (%s) RETURNING id", phone)
    conn.execute("INSERT INTO workspaces (id, name) VALUES (%s, %s)", (ids["ws"], name))
    conn.execute("INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'owner')", (ids["ws"], ids["user"]))
    ws = ids["ws"]
    ids["employee"] = q("INSERT INTO employees (workspace_id, name) VALUES (%s, %s) RETURNING id", ws, f"{name} agent")
    ids["field"] = q("INSERT INTO employee_fields (workspace_id, employee_id, key, label) VALUES (%s, %s, 'name', 'Name') "
                     "RETURNING id", ws, ids["employee"])
    ids["version"] = q("INSERT INTO employee_versions (workspace_id, employee_id, n, settings, system_prompt) "
                       "VALUES (%s, %s, 1, '{}', 'prompt') RETURNING id", ws, ids["employee"])
    conn.execute("UPDATE employees SET live_version_id = %s, status = 'live' WHERE id = %s", (ids["version"], ids["employee"]))
    ids["number"] = q("INSERT INTO phone_numbers (workspace_id, e164, employee_id) VALUES (%s, %s, %s) RETURNING id",
                      ws, "+9180" + phone[-8:], ids["employee"])
    ids["source"] = q("INSERT INTO knowledge_sources (workspace_id, employee_id, kind) VALUES (%s, %s, 'manual') RETURNING id",
                      ws, ids["employee"])
    ids["fact"] = q("INSERT INTO facts (workspace_id, employee_id, source_id, text) VALUES (%s, %s, %s, %s) RETURNING id",
                    ws, ids["employee"], ids["source"], f"{name} opens at 9.")
    conn.execute("INSERT INTO fact_gaps (workspace_id, employee_id, topic, question, fact_id) VALUES (%s, %s, 'hours',"
                 " 'When do you open?', %s)", (ws, ids["employee"], ids["fact"]))
    conn.execute("INSERT INTO test_calls (workspace_id, employee_id, token_hash, expires_at, max_seconds, settings,"
                 " system_prompt) VALUES (%s, %s, sha256(convert_to(%s, 'UTF8')), now(), 180, '{}', 'p')",
                 (ws, ids["employee"], f"token-{name}"))
    conn.execute("INSERT INTO number_requests (workspace_id, employee_id) VALUES (%s, %s)", (ws, ids["employee"]))
    ids["call"] = q("INSERT INTO calls (workspace_id, employee_id, employee_version_id, phone_number_id, provider, "
                    "provider_call_id, direction, started_at) VALUES (%s, %s, %s, %s, 'vobiz', %s, 'inbound', now()) "
                    "RETURNING id", ws, ids["employee"], ids["version"], ids["number"], f"call-{name}")
    conn.execute("INSERT INTO transcript_turns (workspace_id, call_id, n, speaker, text) VALUES (%s, %s, 0, 'caller', 'hi')",
                 (ws, ids["call"]))
    ids["lead"] = q("INSERT INTO leads (workspace_id, call_id, employee_id, fields) VALUES (%s, %s, %s, '{}') RETURNING id",
                    ws, ids["call"], ids["employee"])
    conn.execute("INSERT INTO callout_settings (workspace_id) VALUES (%s)", (ws,))
    conn.execute("INSERT INTO do_not_call (workspace_id, number, source) VALUES (%s, %s, 'team')", (ws, "+9198" + phone[-8:]))
    conn.execute("INSERT INTO ai_skip_numbers (workspace_id, number) VALUES (%s, %s)", (ws, "+9195" + phone[-8:]))
    conn.execute("INSERT INTO outbound_calls (workspace_id, lead_id, to_number, due_at, consent_call_id, consent_at)"
                 " VALUES (%s, %s, %s, now(), %s, now())", (ws, ids["lead"], "+9197" + phone[-8:], ids["call"]))
    ids["campaign"] = q("INSERT INTO campaigns (workspace_id, name, kind, employee_id, list_source, declared_at)"
                        " VALUES (%s, %s, 'follow_up', %s, 'enquiries', now()) RETURNING id", ws, f"{name} list", ids["employee"])
    conn.execute("INSERT INTO campaign_contacts (workspace_id, campaign_id, row_n, number) VALUES (%s, %s, 1, %s)",
                 (ws, ids["campaign"], "+9196" + phone[-8:]))
    ids["question"] = q("INSERT INTO unanswered_questions (workspace_id, employee_id, call_id, question) "
                        "VALUES (%s, %s, %s, 'parking?') RETURNING id", ws, ids["employee"], ids["call"])
    conn.execute("INSERT INTO credit_ledger (workspace_id, kind, amount_paise) VALUES (%s, 'topup', 50000)", (ws,))
    conn.execute("INSERT INTO credit_ledger (workspace_id, kind, amount_paise, call_id) VALUES (%s, 'call_charge', -500, %s)",
                 (ws, ids["call"]))
    conn.execute("INSERT INTO activity_log (workspace_id, user_id, action) VALUES (%s, %s, 'signed_in')", (ws, ids["user"]))
    conn.execute("INSERT INTO usage_log (workspace_id, user_id, kind, ok) VALUES (%s, %s, 'facts', true)", (ws, ids["user"]))
    conn.execute("INSERT INTO calendar_connections (workspace_id, google_email, refresh_token) VALUES (%s, %s, %s)",
                 (ws, f"{name.lower()}@example.com", b"sealed"))
    conn.execute("INSERT INTO calendar_busy (workspace_id, starts_at, ends_at) VALUES (%s, now(), now() + interval '1 hour')",
                 (ws,))
    conn.execute("INSERT INTO vobiz_subaccounts (workspace_id, sub_auth_id) VALUES (%s, %s)", (ws, "SA_" + phone[-8:]))
    conn.execute("INSERT INTO number_orders (workspace_id, e164, price_mode, monthly_price_paise) VALUES (%s, %s, 'flat', 64900)",
                 (ws, "+9140" + phone[-8:]))
    conn.execute("INSERT INTO payment_orders (workspace_id, razorpay_order_id, amount_paise) VALUES (%s, %s, 125000)",
                 (ws, "order_" + phone[-8:] + name))
    ids["wa_number"] = q("INSERT INTO whatsapp_numbers (workspace_id, phone_number_id, waba_id, token, connected_via)"
                         " VALUES (%s, %s, %s, %s, 'admin')"
                         " RETURNING id", ws, "10" + phone[-8:], "20" + phone[-8:], b"sealed")
    ids["wa_chat"] = q("INSERT INTO whatsapp_chats (workspace_id, number_id, user_id) VALUES (%s, %s, %s) RETURNING id",
                       ws, ids["wa_number"], f"IN.{phone[-8:]}")
    conn.execute("INSERT INTO whatsapp_messages (workspace_id, chat_id, wamid, direction, author, body, status)"
                 " VALUES (%s, %s, %s, 'in', 'customer', 'hi', 'received')", (ws, ids["wa_chat"], f"wamid.{name}"))
    conn.execute("INSERT INTO pipeline_batches (workspace_id, course, starts_on) VALUES (%s, 'Java', current_date)", (ws,))
    conn.execute("INSERT INTO employee_instructions (workspace_id, employee_id, text) VALUES (%s, %s, 'words')",
                 (ws, ids["employee"]))
    conn.execute("INSERT INTO business_instructions (workspace_id, text) VALUES (%s, 'words')", (ws,))
    conn.execute("INSERT INTO offerings (workspace_id, name) VALUES (%s, 'An offering')", (ws,))
    ids["person"] = q("INSERT INTO pipeline_people (workspace_id, phone, name) VALUES (%s, %s, %s) RETURNING id",
                      ws, "+9194" + phone[-8:], name)
    conn.execute("INSERT INTO action_runs (workspace_id, employee_id, call_id, capability_id, correlation_id, status,"
                 " started_at, finished_at, dedupe_key) VALUES (%s, %s, %s, 'postcall.call_record', %s, 'succeeded',"
                 " now(), now(), %s)", (ws, ids["employee"], ids["call"], ids["call"], f"{ids['call']}:call_record"))
    conn.execute("INSERT INTO task_runs (workspace_id, capability_id, subject_kind, started_at, finished_at, status, dedupe_key)"
                 " VALUES (%s, 'worker.dialer', 'outbound_call', now(), now(), 'succeeded', %s)", (ws, f"try:{ids['call']}"))
    conn.execute("INSERT INTO pipeline_events (workspace_id, person_id, kind, call_id) VALUES (%s, %s, 'call', %s)",
                 (ws, ids["person"], ids["call"]))
    conn.execute("INSERT INTO pipeline_tasks (workspace_id, person_id, kind, title, owner) VALUES (%s, %s, 'ask_resume',"
                 " 'Ask for the resume', 'ai')", (ws, ids["person"]))
    conn.execute("INSERT INTO pipeline_files (workspace_id, kind, person_id, filename, mime, size_bytes, data) VALUES"
                 " (%s, 'resume', %s, 'cv.pdf', 'application/pdf', 3, 'pdf')", (ws, ids["person"]))
    conn.execute("INSERT INTO pipeline_templates (workspace_id, number_id, name, language) VALUES (%s, %s,"
                 " 'placement_student_brochure', 'en')", (ws, ids["wa_number"]))
    conn.execute("INSERT INTO pipeline_sheets (workspace_id, google_email, spreadsheet_id, refresh_token) VALUES"
                 " (%s, 'a@example.com', 'sheet', 'sealed')", (ws,))
    conn.execute("INSERT INTO pipeline_seen (workspace_id, user_id) VALUES (%s, %s)", (ws, ids["user"]))
    conn.execute("INSERT INTO pipeline_uploads (workspace_id, sheet, filename) VALUES (%s, 'students', 's.xlsx')",
                 (ws,))
    conn.execute("INSERT INTO pipeline_runs (workspace_id, sheet) VALUES (%s, 'students')", (ws,))
    conn.execute("INSERT INTO pipeline_call_outcomes (workspace_id, person_id, direction, status, outcome, auto_outcome)"
                 " VALUES (%s, %s, 'inbound', 'talked', 'interested', 'interested')", (ws, ids["person"]))
    conn.execute("INSERT INTO pipeline_bookings (workspace_id, person_id, track, status) VALUES (%s, %s, 'counselling',"
                 " 'requested')", (ws, ids["person"]))
    conn.execute("INSERT INTO pipeline_team_settings (workspace_id, recipients) VALUES (%s, ARRAY[%s]::uuid[])",
                 (ws, ids["user"]))
    conn.execute("INSERT INTO pipeline_team_updates (workspace_id, trigger, key, phone) VALUES (%s, 'test', 'k',"
                 " '+919800000001')", (ws,))
    # The Automation Centre's four tables (0089): one automation, its run, a participant and an event, so each table has a row to hide.
    conn.execute("INSERT INTO pipeline_automations (workspace_id, key) VALUES (%s, 'first_call')", (ws,))
    run = q("INSERT INTO pipeline_automation_runs (workspace_id, automation_key, run_no) VALUES (%s, 'first_call', 1) RETURNING id", ws)
    conn.execute("UPDATE pipeline_automations SET state = 'running', run_id = %s WHERE workspace_id = %s AND key = 'first_call'", (run, ws))
    member = q("INSERT INTO pipeline_automation_members (workspace_id, run_id, automation_key, person_id, enrolled_how)"
               " VALUES (%s, %s, 'first_call', %s, 'rule') RETURNING id", ws, run, ids["person"])
    conn.execute("INSERT INTO pipeline_automation_events (workspace_id, automation_key, run_id, member_id, kind, actor_name)"
                 " VALUES (%s, 'first_call', %s, %s, 'member_added', 'System')", (ws, run, member))
    return ids


def as_dashboard(url: str, workspace=None, user=None):
    conn = psycopg.connect(url, row_factory=dict_row)
    conn.execute("SELECT set_config('app.workspace_id', %s, false), set_config('app.user_id', %s, false)",
                 (str(workspace or ""), str(user or "")))
    conn.commit()  # a session setting made in a transaction that is rolled back is undone too
    return conn


def refused(conn, sql: str, args=()) -> bool:
    """True if the statement fails with a privilege or row-level-security error."""
    try:
        with conn.transaction():
            conn.execute(sql, args)
    except (psycopg.errors.InsufficientPrivilege, psycopg.errors.CheckViolation, psycopg.errors.RaiseException):
        return True
    return False


def main() -> None:
    with throwaway_database() as urls:
        print("migrations")
        check("a second run applies nothing", migrate(urls.admin, log=lambda *_: None) == [])
        with psycopg.connect(urls.admin, autocommit=True) as admin:
            admin.execute("UPDATE schema_migrations SET sha256 = 'edited' WHERE name = '0001_foundation.sql'")
            try:
                migrate(urls.admin, log=lambda *_: None)
                check("a migration edited after it was applied stops the run", False)
            except MigrationError:
                check("a migration edited after it was applied stops the run", True)
            admin.execute("UPDATE schema_migrations SET sha256 = %s WHERE name = '0001_foundation.sql'",
                          (checksum(MIGRATIONS / "0001_foundation.sql"),))

        with psycopg.connect(urls.admin, autocommit=True) as admin:
            a = make_workspace(admin, "Alpha", "+919800000001")
            b = make_workspace(admin, "Beta", "+919800000002")
            tables = [r[0] for r in admin.execute(
                "SELECT c.relname FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relkind = 'r' ORDER BY 1")]
            with_ws = [r[0] for r in admin.execute(
                "SELECT table_name FROM information_schema.columns WHERE table_schema = 'public' "
                "AND column_name = 'workspace_id' ORDER BY 1") if r[0] not in IDENTITY_TABLES]
            rls = {r[0]: (r[1], r[2]) for r in admin.execute(
                "SELECT relname, relrowsecurity, relforcerowsecurity FROM pg_class c "
                "JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public' AND relkind = 'r'")}
            print("\nrow-level security is on for every table but the identity ones")
            missing = [t for t in tables if t not in IDENTITY_TABLES and rls.get(t) != (True, True)]
            check(f"{len(tables) - len(IDENTITY_TABLES)} tables have it enabled and forced", not missing, missing)
            check("the tables without it are exactly the identity ones",
                  {t for t in tables if rls.get(t) != (True, True)} == IDENTITY_TABLES)

            # A cross-workspace reference is refused by the composite foreign keys, even for a superuser.
            try:
                admin.execute("INSERT INTO unanswered_questions (workspace_id, call_id, question) VALUES (%s, %s, 'x')",
                              (a["ws"], b["call"]))
                check("a row of A cannot point at B's call (composite foreign key)", False)
            except psycopg.errors.ForeignKeyViolation:
                check("a row of A cannot point at B's call (composite foreign key)", True)

        print("\nthe dashboard role, in workspace A")
        conn = as_dashboard(urls.dashboard, a["ws"], a["user"])
        # credit_alerts (0012) is the low-credit emails' own record: only claim_credit_alerts() touches it.
        check("credit_alerts: the dashboard cannot read it at all", refused(conn, "SELECT * FROM credit_alerts"))
        # call_finance (0017) is our costs and margins: admin only, customers never see it.
        check("call_finance: the dashboard cannot read it at all", refused(conn, "SELECT * FROM call_finance"))
        # agent_serving (0080) is read only through runtime_instances(employee): the instances that serve that employee.
        check("agent_serving: the dashboard cannot read it at all (only through runtime_instances)",
              refused(conn, "SELECT * FROM agent_serving"))
        check("call_tombstones and call_cleanups (0086): the dashboard cannot read them at all (only through delete_call and its helpers)",
              refused(conn, "SELECT * FROM call_tombstones") and refused(conn, "SELECT * FROM call_cleanups"))
        for table in [t for t in with_ws if t not in CLOSED_TO_DASHBOARD]:
            rows = conn.execute(f"SELECT workspace_id FROM {table}").fetchall()
            seen = {r["workspace_id"] for r in rows}
            check(f"{table}: a query with no WHERE sees A's rows only ({len(rows)})", seen == {a["ws"]}, seen)
        seen = {r["id"] for r in conn.execute("SELECT id FROM workspaces").fetchall()}
        check("workspaces: A only", seen == {a["ws"]}, seen)
        check("B's lead cannot be fetched by its id",
              conn.execute("SELECT id FROM leads WHERE id = %s", (b["lead"],)).fetchone() is None)
        check("nor B's call", conn.execute("SELECT id FROM calls WHERE id = %s", (b["call"],)).fetchone() is None)
        with conn.transaction():
            n = conn.execute("UPDATE leads SET done = true WHERE id = %s", (b["lead"],)).rowcount
        check("B's lead cannot be updated (0 rows)", n == 0, n)
        with conn.transaction():
            n = conn.execute("DELETE FROM facts WHERE workspace_id = %s", (b["ws"],)).rowcount
        check("B's facts cannot be deleted (0 rows)", n == 0, n)
        check("a fact cannot be written into B",
              refused(conn, "INSERT INTO facts (workspace_id, employee_id, text) VALUES (%s, %s, 'x')", (b["ws"], b["employee"])))
        check("A's fact cannot be moved into B",
              refused(conn, "UPDATE facts SET workspace_id = %s WHERE id = %s", (b["ws"], a["fact"])))
        check("A cannot add a member to B",
              refused(conn, "INSERT INTO memberships (workspace_id, user_id, role) VALUES (%s, %s, 'viewer')", (b["ws"], a["user"])))
        check("B's workspace cannot be renamed",
              conn.execute("UPDATE workspaces SET name = 'x' WHERE id = %s", (b["ws"],)).rowcount == 0)
        conn.rollback()
        check("no workspace can be made but the transaction's own (onboarding)",
              refused(conn, "INSERT INTO workspaces (id, name) VALUES (gen_random_uuid(), 'x')"))
        check("nor one with B's id", refused(conn, "INSERT INTO workspaces (id, name) VALUES (%s, 'x')", (b["ws"],)))
        check("the credit ledger cannot be edited", refused(conn, "UPDATE credit_ledger SET amount_paise = 1"))
        check("nor rows deleted from it", refused(conn, "DELETE FROM credit_ledger"))
        check("a published employee version cannot be edited", refused(conn, "UPDATE employee_versions SET system_prompt = 'x'"))
        check("calls cannot be written by the dashboard", refused(conn, "UPDATE calls SET summary = 'x'"))
        conn.close()

        print("\nthe dashboard role with no workspace set")
        conn = as_dashboard(urls.dashboard)
        empty = [t for t in with_ws + ["workspaces"] if t not in CLOSED_TO_DASHBOARD and conn.execute(f"SELECT count(*) AS n FROM {t}").fetchone()["n"]]
        check("every workspace table looks empty", not empty, empty)
        conn.close()
        conn = as_dashboard(urls.dashboard, None, b["user"])
        seen = {r["id"] for r in conn.execute("SELECT id FROM workspaces").fetchall()}
        check("signed in as B's user: lists B's workspace only", seen == {b["ws"]}, seen)
        seen = {r["workspace_id"] for r in conn.execute("SELECT workspace_id FROM memberships").fetchall()}
        check("and B's membership only", seen == {b["ws"]}, seen)
        conn.close()

        print("\nthe agent role (Phase 2: routing and call records)")
        conn = psycopg.connect(urls.agent, autocommit=True)
        check("with no workspace set it sees no calls", conn.execute("SELECT count(*) FROM calls").fetchone()[0] == 0)
        with psycopg.connect(urls.admin) as admin_conn:
            a_number = admin_conn.execute("SELECT e164 FROM phone_numbers WHERE id = %s", (a["number"],)).fetchone()[0]
        route = conn.execute("SELECT workspace_id, employee_id FROM number_route(%s)", (a_number,)).fetchone()
        check("number_route() tells it whose number was dialled, and nothing else across workspaces",
              route == (a["ws"], a["employee"]), route)
        conn.execute("SELECT set_config('app.workspace_id', %s, false)", (str(a["ws"]),))
        seen = {r[0] for r in conn.execute("SELECT workspace_id FROM calls").fetchall()}
        check("in workspace A it reads A's calls only", seen == {a["ws"]}, seen)
        check("it cannot write B's calls", refused(conn, "INSERT INTO calls (workspace_id, provider, provider_call_id,"
                                                   " direction, started_at) VALUES (%s, 'x', 'y', 'inbound', now())",
                                                   (b["ws"],)))
        for sql in ("SELECT * FROM users", "SELECT * FROM sessions", "SELECT * FROM activity_log", "SELECT * FROM usage_log",
                    "UPDATE calls SET summary = 'x'", "DELETE FROM leads", "UPDATE credit_ledger SET amount_paise = 1",
                    "DELETE FROM credit_ledger"):
            check(f"it may not: {sql}", refused(conn, sql))
        ledger = {r[0] for r in conn.execute("SELECT workspace_id FROM credit_ledger").fetchall()}
        check("it reads A's credit ledger only (the balance, at a call's start)", ledger == {a["ws"]}, ledger)
        check("it may not add a top-up (0012: only call charges)", refused(
            conn, "INSERT INTO credit_ledger (workspace_id, kind, amount_paise, actor) VALUES (%s, 'topup', 100000, 'agent')",
            (a["ws"],)))
        check("nor charge workspace B", refused(
            conn, "INSERT INTO credit_ledger (workspace_id, kind, amount_paise, call_id, actor)"
                  " VALUES (%s, 'call_charge', -500, NULL, 'agent')", (b["ws"],)))
        conn.close()
        conn = psycopg.connect(urls.dashboard, autocommit=True)
        conn.execute("SELECT set_config('app.workspace_id', %s, false)", (str(a["ws"]),))
        check("the dashboard cannot call number_route()", refused(conn, "SELECT * FROM number_route('+1')"))
        check("nor prune call data", refused(conn, "SELECT * FROM prune_call_data(90)"))
        check("nor add credit itself (0012: top-ups come from ./deploy.sh add-credits)", refused(
            conn, "INSERT INTO credit_ledger (workspace_id, kind, amount_paise) VALUES (%s, 'topup', 100000)", (a["ws"],)))
        check("nor charge rent", refused(conn, "SELECT * FROM charge_number_rent(current_date, 64900)"))
        check("the activity log cannot be changed", refused(conn, "UPDATE activity_log SET action = 'x'")
              and refused(conn, "DELETE FROM activity_log"))
        check("nor the usage log", refused(conn, "UPDATE usage_log SET ok = false") and refused(conn, "DELETE FROM usage_log"))
        conn.close()
        with psycopg.connect(urls.admin, autocommit=True) as conn:
            check("not even by the table's owner (a trigger refuses)",
                  refused(conn, "UPDATE activity_log SET action = 'x'") and refused(conn, "UPDATE usage_log SET ok = false"))

        print("\nthe query layer (dashboard/db.py)")
        asyncio.run(query_layer(urls.dashboard, a, b))

    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


async def query_layer(url: str, a: dict, b: dict) -> None:
    db = Database(url, min_size=1, max_size=1)  # one connection: the context must not leak between uses
    await db.open()
    try:
        async with db.new_workspace(b["user"]) as q:
            await q.execute("INSERT INTO workspaces (id, name) VALUES (%(ws)s, 'Made by onboarding')")
            await q.execute("INSERT INTO memberships (workspace_id, user_id, role) VALUES (%(ws)s, %(user)s, 'owner')",
                            user=b["user"])
            made = q.workspace_id
        async with db.identity(b["user"]) as q:
            mine = {r["workspace_id"] for r in await q.all("SELECT workspace_id FROM memberships")}
        check("new_workspace makes a workspace with its own fresh id, and its owner", mine == {b["ws"], made}, mine)
        async with db.identity(a["user"]) as q:
            theirs = await q.all("SELECT id FROM workspaces WHERE id = %(id)s", id=made)
        check("which another user cannot see", theirs == [])
        async with db.workspace(a["ws"], a["user"]) as q:
            rows = await q.all("SELECT id FROM leads WHERE workspace_id = %(ws)s")
            check("a scoped query returns A's lead", [r["id"] for r in rows] == [a["lead"]], rows)
            try:
                await q.all("SELECT id FROM leads")
                check("a query that does not name its workspace is refused", False)
            except UnscopedQuery:
                check("a query that does not name its workspace is refused", True)
        async with db.workspace(a["ws"], a["user"]) as q:
            try:
                await q.all("SELECT id FROM leads WHERE workspace_id = %(ws)s", ws=b["ws"])
                check("the caller cannot pass another workspace in", False)
            except UnscopedQuery:
                check("the caller cannot pass another workspace in", True)
        async with db.workspace(b["ws"], b["user"]) as q:
            rows = await q.all("SELECT id FROM leads WHERE workspace_id = %(ws)s")
            check("the same connection in B's transaction sees B's lead", [r["id"] for r in rows] == [b["lead"]], rows)
        async with db.identity() as q:
            n = (await q.one("SELECT count(*) AS n FROM leads"))["n"]
            check("and afterwards, with no workspace, sees no lead at all", n == 0, n)
        try:
            async with db.workspace(None, a["user"]):
                pass
            check("a workspace transaction needs a workspace", False)
        except UnscopedQuery:
            check("a workspace transaction needs a workspace", True)
    finally:
        await db.close()


if __name__ == "__main__":
    main()
