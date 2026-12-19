"""Callvilo's database on Supabase (dashboard/supabase.py), against a Postgres made to behave
like a Supabase project: `postgres` is not a superuser, the API roles (anon, authenticated,
service_role) are granted everything made in public, automatic RLS is on, and every
connection needs its password. The real dashboard then signs somebody in on it. No network
and no Supabase account. Makes its own Postgres in a temporary folder with initdb, so it needs
the Postgres programs on this machine (not dev/compose.yaml); without them it is skipped.

    python test_supabase.py
"""

import contextlib
import io
import re
import shutil
import socket
import stat
import subprocess
import sys
import tempfile
import warnings
from pathlib import Path

import psycopg

warnings.filterwarnings("ignore", message="Using `httpx` with `starlette.testclient`")
from fastapi.testclient import TestClient  # noqa: E402

from dashboard import auth, supabase  # noqa: E402
from dashboard.config import load_dashboard_settings  # noqa: E402
from dashboard.migrate import files  # noqa: E402
from dashboard.otp import FakeSender  # noqa: E402
from dashboard.supabase import SetupError, Target, parse_url  # noqa: E402
from dashboard.web import create_app  # noqa: E402

failures = 0
PASSWORD = "p@ss:w/rd#1%"  # what a person might choose: every character a URL would trip on
LIKE_SUPABASE = f"""
CREATE ROLE postgres LOGIN CREATEDB CREATEROLE REPLICATION BYPASSRLS PASSWORD '{PASSWORD}';
CREATE ROLE anon NOLOGIN; CREATE ROLE authenticated NOLOGIN; CREATE ROLE service_role NOLOGIN BYPASSRLS;
ALTER DATABASE postgres OWNER TO postgres;
"""
IN_DATABASE = """
GRANT USAGE ON SCHEMA public TO postgres, anon, authenticated, service_role;
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public GRANT ALL ON TABLES TO anon, authenticated, service_role;
ALTER DEFAULT PRIVILEGES FOR ROLE postgres IN SCHEMA public GRANT ALL ON FUNCTIONS TO anon, authenticated, service_role;
CREATE SCHEMA hidden; GRANT USAGE ON SCHEMA hidden TO PUBLIC;
CREATE FUNCTION hidden.auto_rls() RETURNS event_trigger LANGUAGE plpgsql SECURITY DEFINER AS $$
DECLARE c record; BEGIN
  FOR c IN SELECT * FROM pg_event_trigger_ddl_commands() WHERE object_type = 'table' AND schema_name = 'public' LOOP
    EXECUTE format('ALTER TABLE %s ENABLE ROW LEVEL SECURITY', c.object_identity);
  END LOOP; END $$;
CREATE EVENT TRIGGER auto_rls ON ddl_command_end WHEN TAG IN ('CREATE TABLE') EXECUTE FUNCTION hidden.auto_rls();
"""


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}{'  ' + repr(detail) if detail != '' and not ok else ''}")


def refused(call) -> str:
    try:
        call()
    except SetupError as exc:
        return str(exc)
    return ""


def programs() -> Path | None:
    found = sorted(Path("/usr/lib/postgresql").glob("*/bin/initdb"), key=lambda p: int(p.parts[-3]))
    on_path = shutil.which("initdb")
    return found[-1].parent if found else Path(on_path).resolve().parent if on_path else None


@contextlib.contextmanager
def like_supabase(bin_dir: Path):
    """Yields (superuser url, Target for the project)."""
    root = Path(tempfile.mkdtemp(prefix="cv-supa-"))
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    (root / "pw").write_text("super")
    subprocess.run([bin_dir / "initdb", "-D", root / "data", "-U", "supabase_admin", "-A", "scram-sha-256",
                    "--pwfile", root / "pw"], check=True, capture_output=True)
    control = [bin_dir / "pg_ctl", "-D", root / "data", "-w"]
    options = f"-p {port} -c listen_addresses=127.0.0.1 -c unix_socket_directories={root} -c log_statement=ddl"
    subprocess.run([*control, "-o", options, "-l", root / "log", "start"], check=True, capture_output=True)
    try:
        admin = f"postgresql://supabase_admin:super@127.0.0.1:{port}/postgres"
        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute(LIKE_SUPABASE)
            conn.execute(IN_DATABASE)
        yield admin, Target("127.0.0.1", port, "postgres", options=(("sslmode", "disable"),)), root
    finally:
        subprocess.run([*control, "-m", "immediate", "stop"], capture_output=True)
        shutil.rmtree(root, ignore_errors=True)


def connection_strings() -> None:
    print("the connection string")
    target, password = parse_url("postgresql://postgres.abcd:[YOUR-PASSWORD]@aws-0-ap-south-1.pooler.supabase.com:5432/postgres")
    check("Supabase's session pooler string, its placeholder not taken for a password",
          (target.host, target.port, target.suffix, password) == ("aws-0-ap-south-1.pooler.supabase.com", 5432, ".abcd", ""))
    url = target.url(supabase.DASHBOARD, PASSWORD)
    info = psycopg.conninfo.conninfo_to_dict(url)
    check("each role's connection names the project, keeps its password whole and is encrypted",
          (info["user"], info["password"], info["sslmode"]) == ("callvilo_dashboard.abcd", PASSWORD, "require"), info["user"])
    check("a password in the string is used, even one with @ in it",
          parse_url("postgresql://postgres:a@b@db.abcd.supabase.co:5432/postgres")[1] == "a@b")
    for label, text, why in [
        ("the transaction pooler", "postgresql://postgres.a:x@h.pooler.supabase.com:6543/postgres", "6543"),
        ("an unencrypted connection", "postgresql://postgres:x@db.a.supabase.co/postgres?sslmode=disable", "sslmode"),
        ("another host", "postgresql://postgres:x@example.com/postgres", "not a Supabase address"),
        ("the project's https address", "https://abcd.supabase.co", "Session pooler"),
    ]:
        message = refused(lambda text=text: parse_url(text))
        check(f"{label} is refused, saying why", why in message, message)


def project(bin_dir: Path) -> None:
    quiet = {"log": lambda *_: None}
    with like_supabase(bin_dir) as (admin, target, root):
        env_file = root / ".env.supabase"
        go = lambda **extra: supabase.setup(target, PASSWORD, env_file=env_file, **quiet, **extra)  # noqa: E731

        print("\na project with something else in it")
        with psycopg.connect(target.url("postgres", PASSWORD), autocommit=True) as conn:
            conn.execute("CREATE TABLE somebody_elses (id int)")
            check("is refused before anything changes", "somebody_elses" in refused(go) and not env_file.exists()
                  and not conn.execute("SELECT FROM pg_roles WHERE rolname LIKE 'callvilo%'").fetchall())
            conn.execute("DROP TABLE somebody_elses")

        print("\nan empty project")
        go()
        env = supabase.read_env(env_file)
        with psycopg.connect(admin) as conn:
            count = conn.execute("SELECT count(*) FROM schema_migrations").fetchone()[0]
        check(f"gets every migration ({len(files())})", count == len(files()), count)
        check("the passwords' file is for this user only", stat.S_IMODE(env_file.stat().st_mode) == 0o600)
        secret = psycopg.conninfo.conninfo_to_dict(env["DATABASE_URL"])["password"]
        check("the server's log has the role's change but not its password",
              "ALTER ROLE" in (root / "log").read_text() and secret not in (root / "log").read_text())
        said: list[str] = []
        check("`check` passes", supabase.check(env, log=said.append), said)
        with psycopg.connect(admin, autocommit=True) as conn:
            for role in supabase.API_ROLES:
                conn.execute(f"SET ROLE {role}")
                for what in ("SELECT * FROM public.users", "SELECT * FROM public.calls", "SELECT public.app_user()"):
                    try:
                        conn.execute(what)
                        check(f"{role} cannot: {what}", False)
                    except psycopg.errors.InsufficientPrivilege:
                        check(f"{role} cannot: {what}", True)
                conn.execute("RESET ROLE")

        print("\nsigning in, on the real dashboard")
        sender = FakeSender()
        app = create_app(load_dashboard_settings({**env, "CALLVILO_ENV": "development", "OTP_SENDER": "dev"}), sender=sender)
        with TestClient(app, base_url="http://testserver") as client:
            client.get("/login")
            body = {"csrf": client.cookies.get("cv_csrf")}
            client.post("/login/send", data={**body, "phone": "9800000001"}, headers={"origin": "http://testserver"})
            code = sender.last_code(auth.normalize_phone("9800000001"))
            client.post("/login/verify", data={**body, **{f"d{i + 1}": d for i, d in enumerate(code)}},
                        headers={"origin": "http://testserver"})
            check("a new person gets in", client.get("/", follow_redirects=False).status_code == 200)
        with psycopg.connect(admin) as conn:
            rows = [conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
                    for t in ("users", "sessions", "workspaces", "memberships")]
        check("their login, session, workspace and place in it are stored", rows == [1, 1, 1, 1], rows)
        said.clear()
        check("and `check` still passes with data in it", supabase.check(env, log=said.append), said)

        print("\nrunning setup again")
        before = env_file.read_text()
        go()
        check("keeps the passwords and applies nothing twice", env_file.read_text() == before)
        moved = env_file.rename(root / "moved")
        check("without the passwords' file it stops rather than cut off a running dashboard",
              "--new-passwords" in refused(go) and supabase.check(env, **quiet))
        moved.rename(env_file)
        go(new_passwords=True)
        fresh = supabase.read_env(env_file)
        check("--new-passwords: new ones work, and CALLVILO_SECRET is kept", supabase.check(fresh, **quiet)
              and fresh["DATABASE_URL"] != env["DATABASE_URL"] and fresh["CALLVILO_SECRET"] == env["CALLVILO_SECRET"])
        env_file.write_text(re.sub(r"127\.0\.0\.1", "db.other.supabase.co", before))
        check("a file for another project is never overwritten", "another database" in refused(go))

        with psycopg.connect(admin, autocommit=True) as conn:
            conn.execute("GRANT USAGE ON SCHEMA public TO anon")
        said.clear()
        check("`check` fails if somebody opens the API again", not supabase.check(fresh, log=said.append)
              and any("open to anon" in line for line in said), said)


def main() -> None:
    connection_strings()
    bin_dir = programs()
    if bin_dir is None:
        print("\n  SKIPPED the rest: no initdb on this machine (apt install postgresql)")
    else:
        with contextlib.redirect_stderr(io.StringIO()):
            project(bin_dir)
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
