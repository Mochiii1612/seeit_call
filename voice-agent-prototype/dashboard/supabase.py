"""Callvilo's database on Supabase: the same tables, roles and code as on our own Postgres.

    venv/bin/python -m dashboard.supabase setup     make it, or bring its tables up to date
    venv/bin/python -m dashboard.supabase check     is it reachable, and closed to everyone else?

setup asks for the project's connection string (Supabase: Connect, "Session pooler") and its
database password, which is not shown and never saved. It may come from SUPABASE_DB_URL and
SUPABASE_DB_PASSWORD instead. Then it:

  1. makes the roles of deploy/db_roles.sql. That file needs a superuser, which Supabase does
     not give out, so make_roles() here does the same work as Supabase's `postgres` role;
  2. closes the public schema to Supabase's own web API (anon, authenticated, service_role).
     Anyone holding the project's public key could otherwise reach whatever is granted there,
     and only our server ever talks to this database;
  3. writes .env.supabase (gitignored, readable by you only) with a connection for each role:
     DATABASE_URL for the dashboard, AGENT_DATABASE_URL for the phone agent;
  4. applies dashboard/migrations, then runs check.

Safe to run again, and how a new migration reaches Supabase. Use a project of its own:
setup refuses one that already has somebody else's tables in the public schema.

Sign-in stays ours (dashboard/auth.py, dashboard/google.py): the people who sign in are in
the users and sessions tables here, not in Supabase Auth.
"""

from __future__ import annotations

import argparse
import getpass
import os
import re
import secrets
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, quote, unquote, urlencode

import psycopg
from dotenv import dotenv_values
from psycopg import sql

from dashboard.migrate import MigrationError, migrate

ENV_FILE = Path(__file__).resolve().parent.parent / ".env.supabase"
OWNER, DASHBOARD, AGENT = "callvilo_owner", "callvilo_dashboard", "callvilo_agent"
API_ROLES = ("anon", "authenticated", "service_role")
# No row-level security on purpose (migrations/0001): signing in comes before any workspace.
IDENTITY_TABLES = ("users", "otp_challenges", "sessions")
TRANSACTION_POOLER_PORT = 6543
ENCRYPTED = ("require", "verify-ca", "verify-full")
CONNECT_TIMEOUT_S = 10
URL_RE = re.compile(r"postgres(?:ql)?://(?P<user>[^:/@\s]+)(?::(?P<password>.*))?@(?P<host>[A-Za-z0-9.-]+)"
                    r"(?::(?P<port>[0-9]+))?/(?P<dbname>[A-Za-z0-9_-]+)(?:\?(?P<query>[^\s]*))?")


class SetupError(RuntimeError):
    """Says what is wrong and what to do; never holds a password."""


@dataclass(frozen=True)
class Target:
    """Where the project's database is, without any password."""
    host: str
    port: int
    dbname: str
    suffix: str = ""  # the pooler tells projects apart by the user name: <role>.<project ref>
    options: tuple[tuple[str, str], ...] = (("sslmode", "require"),)

    def url(self, role: str, password: str) -> str:
        return (f"postgresql://{quote(role + self.suffix, safe='.')}:{quote(password, safe='')}"
                f"@{self.host}:{self.port}/{self.dbname}?{urlencode(self.options)}")


def parse_url(text: str) -> tuple[Target, str]:
    """Supabase's connection string -> where it points, and the password in it ("" if none).
    Not urlsplit: it refuses the [YOUR-PASSWORD] Supabase puts there."""
    found = URL_RE.fullmatch(text.strip())
    if not found:
        raise SetupError("that is not a connection string. In Supabase: Connect, then \"Session pooler\"; it looks "
                         "like postgresql://postgres.<project>:[YOUR-PASSWORD]@<host>:5432/postgres")
    host, port = found["host"].lower(), int(found["port"] or 5432)
    if not host.endswith((".supabase.co", ".supabase.com")):
        raise SetupError(f"{host} is not a Supabase address")
    if port == TRANSACTION_POOLER_PORT:
        raise SetupError("that is the transaction pooler (port 6543), which does not keep a session: migrations and "
                         "prepared statements need one. Copy the \"Session pooler\" string (port 5432)")
    role, dot, project = found["user"].partition(".")
    if role != "postgres":
        raise SetupError("use the connection string of Supabase's own postgres user")
    options = {k: v for k, v in parse_qsl(found["query"] or "") if k in ("sslmode", "sslrootcert")}
    if options.setdefault("sslmode", "require") not in ENCRYPTED:
        raise SetupError(f"sslmode must be one of {', '.join(ENCRYPTED)}: callers' details cross the internet here")
    password = unquote(found["password"] or "")
    if password.startswith("[") and password.endswith("]"):
        password = ""  # Supabase's placeholder, not filled in
    return Target(host, port, found["dbname"], dot + project, tuple(options.items())), password


# ------------------------------------------------------------------ setup

def refuse_shared_project(conn: psycopg.Connection) -> None:
    others = [r[0] for r in conn.execute(
        "SELECT c.relname FROM pg_class c JOIN pg_roles r ON r.oid = c.relowner "
        "WHERE c.relnamespace = 'public'::regnamespace AND c.relkind IN ('r', 'p', 'v', 'm', 'f') AND r.rolname <> %s "
        "AND NOT EXISTS (SELECT FROM pg_depend d WHERE d.objid = c.oid AND d.deptype = 'e') ORDER BY 1", (OWNER,))]
    if others:
        raise SetupError("this project already has other tables in its public schema "
                         f"({', '.join(others[:5])}{', ...' if len(others) > 5 else ''}). Setup would cut them off from "
                         "Supabase's API, so nothing was changed: make a new project for Callvilo")


def make_roles(conn: psycopg.Connection) -> None:
    """deploy/db_roles.sql as far as a role that is not a superuser may go: the database and the
    public schema keep their owners, and the owner role gets the right to make tables there."""
    have = {r[0] for r in conn.execute("SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)", ([OWNER, DASHBOARD, AGENT],))}
    if OWNER not in have:
        conn.execute(f"CREATE ROLE {OWNER} NOLOGIN")
    for role in (DASHBOARD, AGENT):
        if role not in have:
            conn.execute(f"CREATE ROLE {role} LOGIN")
        conn.execute(f"ALTER ROLE {role} NOCREATEDB NOCREATEROLE NOBYPASSRLS NOINHERIT")
    # Migrations work as the owner (SET ROLE), and the admin tools write to its tables. From
    # Postgres 16 making a role does not bring either right by itself.
    rights = " WITH INHERIT TRUE, SET TRUE" if conn.info.server_version >= 160000 else ""
    conn.execute(f"GRANT {OWNER} TO CURRENT_USER{rights}")
    conn.execute(f"GRANT USAGE, CREATE ON SCHEMA public TO {OWNER}")
    conn.execute(f"GRANT USAGE ON SCHEMA public TO {DASHBOARD}, {AGENT}")


def open_to_api(conn: psycopg.Connection) -> list[str]:
    """Supabase's API roles that can still look into the public schema."""
    return [r[0] for r in conn.execute("SELECT rolname FROM pg_roles WHERE rolname = ANY(%s) "
                                       "AND has_schema_privilege(oid, 'public', 'USAGE') ORDER BY 1", (list(API_ROLES),))]


def close_api(conn: psycopg.Connection) -> None:
    conn.execute("REVOKE ALL ON SCHEMA public FROM PUBLIC")
    for (role,) in conn.execute("SELECT rolname FROM pg_roles WHERE rolname = ANY(%s)", (list(API_ROLES),)).fetchall():
        conn.execute(sql.SQL("REVOKE ALL ON SCHEMA public FROM {}").format(sql.Identifier(role)))
    still = open_to_api(conn)
    if still:
        raise SetupError(f"could not close the public schema to Supabase's API ({', '.join(still)}); stopped before "
                         "making any table")


def set_password(conn: psycopg.Connection, role: str, password: str) -> None:
    # Hashed here: Supabase logs ALTER ROLE statements, and the log must not hold the password.
    hashed = conn.pgconn.encrypt_password(password.encode(), role.encode(), b"scram-sha-256").decode()
    conn.execute(sql.SQL("ALTER ROLE {} PASSWORD {}").format(sql.Identifier(role), sql.Literal(hashed)))


def read_env(path: Path) -> dict[str, str]:
    values = dotenv_values(path, interpolate=False)
    missing = [k for k in ("DATABASE_URL", "AGENT_DATABASE_URL") if not values.get(k)]
    if missing:
        raise SetupError(f"{path.name} has no {' or '.join(missing)}")
    return {k: v for k, v in values.items() if v}


def write_env(path: Path, target: Target, passwords: dict[str, str], keep: dict[str, str]) -> None:
    lines = ["# Made by: python -m dashboard.supabase setup. Holds passwords: never commit or share it.",
             f"DATABASE_URL='{target.url(DASHBOARD, passwords[DASHBOARD])}'",
             f"AGENT_DATABASE_URL='{target.url(AGENT, passwords[AGENT])}'",
             "# Sign-in codes are hashed, and Google Calendar's keys sealed, with this: keep it.",
             f"CALLVILO_SECRET='{keep.get('CALLVILO_SECRET') or secrets.token_hex(32)}'"]
    fresh = path.with_name(path.name + ".new")
    fresh.unlink(missing_ok=True)
    with os.fdopen(os.open(fresh, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")
    fresh.replace(path)


def repair_identity_tables(conn: psycopg.Connection) -> list[str]:
    """Supabase's "automatic RLS" project option turns row-level security on for every new table.
    On a sign-in table, which has no policy, that hides every row: nobody could sign in."""
    found = [r[0] for r in conn.execute(
        "SELECT relname FROM pg_class c WHERE relnamespace = 'public'::regnamespace AND relname = ANY(%s) "
        "AND relrowsecurity AND NOT EXISTS (SELECT FROM pg_policy p WHERE p.polrelid = c.oid) ORDER BY 1",
        (list(IDENTITY_TABLES),))]
    for table in found:
        conn.execute(sql.SQL("ALTER TABLE public.{} DISABLE ROW LEVEL SECURITY").format(sql.Identifier(table)))
    return found


def setup(target: Target, password: str, *, env_file: Path = ENV_FILE, new_passwords: bool = False, log=print) -> None:
    admin_url = target.url("postgres", password)
    kept = read_env(env_file) if env_file.exists() else {}
    same_place = f"{DASHBOARD}{target.suffix}:", f"@{target.host}:{target.port}/{target.dbname}?"
    if kept and not all(part in kept["DATABASE_URL"] for part in same_place):
        raise SetupError(f"{env_file.name} is for another database; move it away first, so its passwords are not lost")
    with psycopg.connect(admin_url, autocommit=True, connect_timeout=CONNECT_TIMEOUT_S) as conn:
        refuse_shared_project(conn)
        existed = conn.execute("SELECT EXISTS (SELECT FROM pg_roles WHERE rolname = ANY(%s) AND rolcanlogin)",
                               ([DASHBOARD, AGENT],)).fetchone()[0]
        if existed and not kept and not new_passwords:
            raise SetupError(f"this project is already set up, but its passwords are not here ({env_file.name}). Copy that "
                             "file from where setup first ran, or run setup --new-passwords, which disconnects every "
                             "dashboard and agent using the old ones")
        make_roles(conn)
        log("  roles ready")
        close_api(conn)
        log("  closed to Supabase's public API")
        if not kept or new_passwords:
            passwords = {role: secrets.token_hex(24) for role in (DASHBOARD, AGENT)}
            with conn.transaction():
                for role, value in passwords.items():
                    set_password(conn, role, value)
                write_env(env_file, target, passwords, kept)  # in the transaction: both, or neither
            log(f"  wrote {env_file.name} (passwords: keep it private)")
        else:
            log(f"  {env_file.name} kept")
    applied = migrate(admin_url, log=log)
    with psycopg.connect(admin_url, autocommit=True, connect_timeout=CONNECT_TIMEOUT_S) as conn:
        repaired = repair_identity_tables(conn)
    log(f"  tables up to date ({len(applied)} migration(s) applied now)")
    if repaired:
        log(f"  Supabase's automatic RLS had locked {', '.join(repaired)}; unlocked, so people can sign in")


# ------------------------------------------------------------------ check

def connect_as(url: str, attempts: int) -> psycopg.Connection:
    """The pooler can take a few seconds to learn of a new role or password."""
    for left in range(attempts - 1, -1, -1):
        try:
            return psycopg.connect(url, autocommit=True, connect_timeout=CONNECT_TIMEOUT_S)
        except psycopg.OperationalError:
            if not left:
                raise
            time.sleep(2)
    raise AssertionError("unreachable")


def check(env: dict[str, str], *, attempts: int = 1, log=print) -> bool:
    """Connects as each role, as the dashboard and the agent will. Reads only."""
    good = True

    def say(ok: bool, text: str) -> None:
        nonlocal good
        good &= ok
        log(f"  {'ok  ' if ok else 'FAIL'} {text}")

    for name, role in (("DATABASE_URL", DASHBOARD), ("AGENT_DATABASE_URL", AGENT)):
        began = time.monotonic()
        with connect_as(env[name], attempts) as conn:
            connected = time.monotonic()
            user, skips_rls = conn.execute("SELECT rolname, rolbypassrls OR rolsuper FROM pg_roles "
                                           "WHERE rolname = current_user").fetchone()
            answered = time.monotonic()
            say(user == role and not skips_rls, f"{name} connects as {role}, under row-level security")
            log(f"       connecting took {(connected - began) * 1000:.0f} ms, a query {(answered - connected) * 1000:.0f} ms")
            may_read = conn.execute("SELECT has_table_privilege('users', 'SELECT')").fetchone()[0]
            if role == AGENT:
                say(not may_read, "the phone agent cannot read who signs in")
                continue
            locked = [r[0] for r in conn.execute(
                "SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relname = ANY(%s) "
                "AND relrowsecurity", (list(IDENTITY_TABLES),))]
            say(may_read and not locked, "the dashboard can read and write sign-ins")
            say(conn.execute("SELECT count(*) FROM workspaces").fetchone()[0] == 0,
                "no business's rows show outside its own workspace")
            still = open_to_api(conn)
            say(not still, "Supabase's public API cannot reach the tables" + (f" (open to {', '.join(still)})" if still else ""))
    return good


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    making = commands.add_parser("setup", help="make the database, or bring its tables up to date")
    making.add_argument("--new-passwords", action="store_true",
                        help="replace both roles' passwords (disconnects whatever uses the old ones)")
    commands.add_parser("check", help="connect as each role and check what it can reach")
    args = parser.parse_args()
    try:
        if args.command == "setup":
            target, password = parse_url(os.getenv("SUPABASE_DB_URL")
                                         or input("Connection string (Connect > Session pooler; leave [YOUR-PASSWORD] as it is): "))
            password = password or os.getenv("SUPABASE_DB_PASSWORD") or getpass.getpass("Database password (not shown): ")
            if not password:
                raise SetupError("no database password given")
            setup(target, password, new_passwords=args.new_passwords)
        elif not ENV_FILE.exists():
            raise SetupError(f"there is no {ENV_FILE.name}: run python -m dashboard.supabase setup first")
        good = check(read_env(ENV_FILE), attempts=5 if args.command == "setup" else 1)
    except (SetupError, MigrationError) as exc:
        print(f"  stopped: {exc}", file=sys.stderr)
        return 1
    except psycopg.OperationalError as exc:
        print(f"  could not connect: {exc}\n  Check the password, that the project is not paused, and that the string is the "
              "\"Session pooler\" one (the direct db.<project>.supabase.co address needs IPv6)", file=sys.stderr)
        return 1
    except psycopg.Error as exc:
        print(f"  the database refused: {exc}", file=sys.stderr)
        return 1
    except (KeyboardInterrupt, EOFError):
        print("\n  stopped", file=sys.stderr)
        return 1
    return 0 if good else 1


if __name__ == "__main__":
    sys.exit(main())
