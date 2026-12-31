"""The test database setup under concurrent starts (dashboard/testdb.py). Roles belong to the whole Postgres server, so two test processes that
set up their database at the same moment used to collide ("tuple concurrently updated" from deploy/db_roles.sql's ALTER ROLE): test_pipeline_pilot
and others failed now and then when the suite or a developer ran two tests at once. The setup now takes a server-wide advisory lock.

Eight fresh Python processes each make and drop three databases, all starting together. Every one must finish cleanly and no database may be left
behind. (Before the lock, about half of such runs failed.)
"""
import subprocess
import sys
import tempfile
from pathlib import Path

import psycopg

from dashboard.testdb import SERVER

ROOT = Path(__file__).resolve().parent
failures = 0
CHILD = ("import sys; sys.path.insert(0, '.')\nfrom dashboard.testdb import throwaway_database\n"
         "for _ in range(3):\n    with throwaway_database() as urls:\n        print('made', urls.name, flush=True)\nprint('ok')\n")


NEIGHBOUR = (
    "import sys, time; sys.path.insert(0, '.')\n"
    "import psycopg\nfrom pathlib import Path\nfrom dashboard.testdb import SERVER\n"
    "sql = Path('deploy/db_roles.sql').read_text()\n"
    "with psycopg.connect(SERVER + '/postgres', autocommit=True) as c:\n"
    "    c.execute('CREATE DATABASE callvilo_test_neighbour')\n"
    "try:\n"
    "    with psycopg.connect(SERVER + '/callvilo_test_neighbour', autocommit=True) as c:\n"
    "        end = time.time() + 20\n"
    "        while time.time() < end:\n"
    "            try:\n"
    "                c.execute(sql)\n"
    "            except psycopg.Error:\n"
    "                pass\n"
    "            time.sleep(0.02)\n"
    "finally:\n"
    "    with psycopg.connect(SERVER + '/postgres', autocommit=True) as c:\n"
    "        c.execute('DROP DATABASE IF EXISTS callvilo_test_neighbour WITH (FORCE)')\n")


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:500]}" if detail != "" and not ok else ""))


def main() -> None:
    runs = 8
    procs = [subprocess.Popen([sys.executable, "-c", CHILD], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(runs)]
    results = [(p.wait(timeout=300), p.stdout.read(), p.stderr.read()) for p in procs]
    bad = [r for r in results if r[0] != 0 or "ok" not in r[1]]
    check(f"{runs} processes starting together each make and drop three databases without an error", not bad, [b[2][-300:] for b in bad[:2]])
    check("none reports the role collision", not any("concurrently updated" in r[2] for r in results))
    made = {line.split()[1] for r in results for line in r[1].splitlines() if line.startswith("made ")}
    with psycopg.connect(f"{SERVER}/postgres", autocommit=True) as c:
        left = {r[0] for r in c.execute("SELECT datname FROM pg_database WHERE datname LIKE 'callvilo_test_%'").fetchall()} & made
    check("the 24 databases they made are all dropped (other people's test databases on the same server are not this test's business)", len(made) == 24 and left == set(), (len(made), left))
    # An uncooperative neighbour: another checkout (or an older copy of this file) runs the role script over and over WITHOUT the lock.
    neighbour = subprocess.Popen([sys.executable, "-c", NEIGHBOUR], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    mine = [subprocess.Popen([sys.executable, "-c", CHILD], cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True) for _ in range(3)]
    codes = [p.wait(timeout=300) for p in mine]
    neighbour.wait(timeout=300)
    check("with a neighbour that takes no lock and keeps changing the same roles, every setup still succeeds (the role script is retried)", codes == [0, 0, 0], [p.stderr.read()[-300:] for p in mine if p.returncode])
    src = (ROOT / "dashboard" / "testdb.py").read_text(encoding="utf-8")
    check("the setup holds a server-wide advisory lock around CREATE DATABASE and the role script, and always lets go", "pg_advisory_lock" in src and "pg_advisory_unlock" in src and "finally" in src)
    print(f"\n{'all checks passed' if not failures else f'{failures} FAILED'}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()
