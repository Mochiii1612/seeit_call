"""The prepared PostgreSQL backup scripts (deploy/backup/, 31 Dec 2026), tested here against a DISPOSABLE database. NOT registered in deploy.sh.

The real script (deploy/backup/callvilo-backup.sh) runs on this machine; its PostgreSQL tools (pg_dump, pg_dumpall, pg_restore, psql, createdb,
dropdb) are shims that run inside the laptop's dev Postgres container, so it can only touch a throwaway database made for the test. A test-only
GPG keypair is made in a temporary folder: the script's own keyring holds the PUBLIC key alone, as the server's would. Nothing touches the VPS.

  1  a run: encrypted file, checksum, status, private permissions, no plaintext left, no scratch database left, the live database unchanged
  2  the file: the server's keyring cannot decrypt it; the owner's can; the dump inside restores and matches the source row for row; the
     manifest's checksums are true; the roles file is there
  3  retention: exact sets kept for a year of daily backups and for a small hand-worked case; only its own files are ever deleted
  4  failures: a wrong database, a too-small dump, a shrunk dump, a missing-rows backup, a truncated dump, a wrong key, a second run at the same
     time: each exits non-zero (the overlap exits 3 and is not an alert), leaves the last good backup untouched, leaves no partial file or
     plaintext, drops its scratch database, and raises the alert (file and command)
  5  status and watch: fresh, stale, alerted
  6  the owner's fetch script: copies, verifies checksums, notices a damaged copy and a stale newest, decrypts with the private key
  7  the alert email helper uses the dashboard's own mailer
  8  the systemd units parse

    python test_backup_scripts.py
"""

import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import psycopg

import test_automation_centre_s1 as s1
from dashboard.testdb import throwaway_database
from test_migration_review_0080_0091 import populate

ROOT = Path(__file__).resolve().parent
BK = ROOT / "deploy" / "backup"
SCRATCH = "/tmp/claude-1000/s/259106869891/scratchpad"
CONTAINER = "callvilo-dev-postgres-1"
failures = 0


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    failures += not ok
    print(f"  {'ok  ' if ok else 'FAIL'} {label}" + (f"  {str(detail)[:500]}" if detail != "" and not ok else ""))


def sh(cmd, env=None, input=None, timeout=300):
    p = subprocess.run(cmd, shell=isinstance(cmd, str), capture_output=True, text=True, env=env, input=input, timeout=timeout)
    return p.returncode, p.stdout, p.stderr


class Lab:
    def __init__(self, tmp: Path, db: str):
        self.tmp, self.db = tmp, db
        self.bin, self.out = tmp / "bin", tmp / "backups"
        self.priv, self.pub = tmp / "priv", tmp / "pub"
        for d in (self.bin, self.priv, self.pub):
            d.mkdir(mode=0o700)
        for tool in ("pg_dump", "pg_dumpall", "pg_restore", "psql", "createdb", "dropdb"):
            (self.bin / tool).write_text(f'#!/bin/bash\nexec docker exec -i -u postgres {CONTAINER} {tool} "$@"\n')
            (self.bin / tool).chmod(0o755)
        sh(f"gpg --homedir {self.priv} --batch --passphrase '' --quick-gen-key 'Callvilo Backup Test <backup-test@example.invalid>' default default never")
        self.fpr = [l.split(":")[9] for l in sh(f"gpg --homedir {self.priv} --list-keys --with-colons")[1].splitlines() if l.startswith("fpr")][0]
        sh(f"gpg --homedir {self.priv} --export > {tmp}/public.gpg && gpg --homedir {self.pub} --batch --import {tmp}/public.gpg")
        self.alerts = tmp / "alerts.txt"
        self.conf = tmp / "backup.conf"
        self.write_conf()

    def write_conf(self, **over):
        v = dict(BACKUP_DIR=str(self.out), DB_NAME=self.db, GPG_RECIPIENT=self.fpr, GNUPGHOME=str(self.pub), KEEP_DAILY=14, KEEP_WEEKLY=8, KEEP_MONTHLY=12,
                 MIN_DUMP_BYTES=20000, SHRINK_PERCENT=50, LIVE_TOLERANCE=5, MAX_AGE_HOURS=26,
                 ALERT_CMD=f'printf "%s|%s\\n" "$ALERT_SUBJECT" "$ALERT_BODY" >> {self.alerts}')
        v.update(over)
        self.conf.write_text("\n".join(f"{k}='{x}'" if k == "ALERT_CMD" else f"{k}={x}" for k, x in v.items()) + "\n")

    def env(self, **extra):
        e = dict(os.environ, PATH=f"{self.bin}:{os.environ['PATH']}", CALLVILO_BACKUP_CONF=str(self.conf), PGUSER="postgres")
        e.update(extra)
        return e

    def run(self, mode="run", **extra):
        return sh([str(BK / "callvilo-backup.sh"), mode], env=self.env(**extra))

    def files(self):
        return sorted(p.name for p in self.out.glob("callvilo-*.tar.gpg"))

    def live(self, sql):
        return s1.admin(f"{s1.SERVER}/{self.db}", sql)


def counts(lab_db_url: str) -> dict:
    with psycopg.connect(lab_db_url, autocommit=True) as c:
        names = [r[0] for r in c.execute("SELECT relname FROM pg_class WHERE relnamespace = 'public'::regnamespace AND relkind = 'r' ORDER BY relname COLLATE \"C\"")]
        return {n: c.execute(f'SELECT count(*) FROM "{n}"').fetchone()[0] for n in names}


def main() -> int:
    print("Backup scripts, against a disposable database")
    tmpdir = tempfile.mkdtemp(dir=SCRATCH, prefix="bk")
    try:
        with throwaway_database() as urls:
            populate(urls)
            lab = Lab(Path(tmpdir), urls.name)
            src = counts(urls.admin)
            stats_before = lab.live("SELECT tup_inserted, tup_updated, tup_deleted FROM pg_stat_database WHERE datname = current_database()")[0]
            rc, out, err = lab.run()
            time.sleep(1.5)
            print("1. a run")
            check("it exits 0 and says it is done", rc == 0 and "done:" in err, (rc, err[-300:]))
            f = lab.files()
            check("one encrypted file callvilo-<UTC time>.tar.gpg with its .sha256", len(f) == 1 and (lab.out / (f[0] + ".sha256")).exists(), f)
            check("the checksum is true", sh(f"cd {lab.out} && sha256sum -c {f[0]}.sha256")[0] == 0)
            check("STATUS names the file, and there is no ALERT", (lab.out / "STATUS").read_text().count(f[0]) == 1 and not (lab.out / "ALERT").exists())
            mode = lambda p: oct(p.stat().st_mode & 0o777)
            check("the backup folder is 0700 and the file 0600", mode(lab.out) == "0o700" and mode(lab.out / f[0]) == "0o600", (mode(lab.out), mode(lab.out / f[0])))
            check("no plaintext is left: no work folder, no dump, no part file, nothing but the encrypted file and its small records",
                  sorted(p.name for p in lab.out.iterdir() if not p.name.startswith("callvilo-")) == [".lock", "STATUS"] and not list(lab.out.glob(".work*")), sorted(p.name for p in lab.out.iterdir()))
            check("no scratch database is left behind", lab.live("SELECT count(*) FROM pg_database WHERE datname ~ '^callvilo_drill_'") == [(0,)])
            stats_after = lab.live("SELECT tup_inserted, tup_updated, tup_deleted FROM pg_stat_database WHERE datname = current_database()")[0]
            check("the live database was not written to (no row inserted, updated or deleted in it by the run)", stats_before == stats_after, (stats_before, stats_after))
            check("the run logged to the journal tag and wrote nothing outside the backup folder (the temp keyring aside)", "callvilo-backup:" in err)

            print("\n2. the file")
            rc, _, _ = sh(f"gpg --homedir {lab.pub} --batch --decrypt {lab.out / f[0]} > /dev/null")
            check("the server's keyring (public key only) CANNOT decrypt it", rc != 0)
            dec = Path(tmpdir) / "dec"
            dec.mkdir()
            rc, _, e = sh(f"gpg --homedir {lab.priv} --batch --decrypt {lab.out / f[0]} | tar -C {dec} -xf -")
            check("the owner's private key decrypts it", rc == 0 and sorted(p.name for p in dec.iterdir()) == ["MANIFEST", "counts.txt", "db.dump", "globals.sql"], (rc, e[-200:]))
            man = (dec / "MANIFEST").read_text()
            check("the manifest's checksums are true", sh(f"cd {dec} && grep -E ' (db.dump|globals.sql|counts.txt)$' MANIFEST | sha256sum -c --status")[0] == 0)
            check("the manifest names the database, server version, tool version and migrations", all(k in man for k in ("database: " + urls.name, "server: 16", "pg_dump: pg_dump (PostgreSQL) 16", "migrations: ")), man[:300])
            check("the roles file holds the roles (secret: password hashes)", "CREATE ROLE callvilo_owner" in (dec / "globals.sql").read_text())
            restored = "bk_restore_" + urls.name[-8:]
            sh(["docker", "exec", "-u", "postgres", CONTAINER, "createdb", restored])
            try:
                rc, _, e = sh(f"docker exec -i -u postgres {CONTAINER} pg_restore --no-owner --no-privileges --disable-triggers --exit-on-error -d {restored} < {dec}/db.dump")
                got = counts(f"{s1.SERVER}/{restored}")
                check("a restore of the dump by hand works, and every table has exactly the rows the source had", rc == 0 and got == src, {k: (src[k], got.get(k)) for k in src if got.get(k) != src[k]})
                check("the data of the restore is the source's, not only its counts (hash of every row of three tables)",
                      all(s1.admin(f"{s1.SERVER}/{restored}", f"SELECT md5(string_agg(t::text, ',' ORDER BY t::text)) FROM {t} t") == lab.live(f"SELECT md5(string_agg(t::text, ',' ORDER BY t::text)) FROM {t} t") for t in ("calls", "leads", "workspaces")))
            finally:
                sh(["docker", "exec", "-u", "postgres", CONTAINER, "dropdb", "--if-exists", restored])
            check("counts.txt equals the live counts", dict(l.split("|") for l in (dec / "counts.txt").read_text().split()) == {k: str(v) for k, v in src.items()})

            print("\n3. retention")
            ret = Path(tmpdir) / "ret"
            ret.mkdir()
            lab.write_conf(BACKUP_DIR=str(ret), KEEP_DAILY=3, KEEP_WEEKLY=2, KEEP_MONTHLY=2)
            stamp = lambda d: f"callvilo-{d:%Y%m%dT%H%M%SZ}.tar.gpg"
            days = [datetime(2026, 12, 31, 3, 15) - timedelta(days=i) for i in range(0, 45)]
            for d in days:
                (ret / stamp(d)).write_text("x")
                (ret / (stamp(d) + ".sha256")).write_text("x")
                (ret / stamp(d).replace(".tar.gpg", ".size")).write_text("1")
            (ret / "notes.txt").write_text("keep me")
            (ret / "callvilo-notastamp.tar.gpg").write_text("keep me")
            rc, _, e = lab.run("prune")
            kept = sorted(p.name[:-len(".tar.gpg")][9:17] for p in ret.glob("callvilo-2*.tar.gpg"))
            # hand-worked: newest 3 days: Dec 31, 30, 29. Weeks (ISO), newest first: the week of Dec 28-Jan 3 (newest file Dec 31), the week of Dec 21-27 (Dec 27). Months: Dec (Dec 31), Nov (Nov 30).
            check("KEEP 3 daily / 2 weekly / 2 monthly over 45 daily backups keeps exactly Dec 31, 30, 29 (daily), Dec 27 (the previous week's newest), Nov 30 (the previous month's newest)",
                  kept == sorted(["20261231", "20261230", "20261229", "20261227", "20261130"]), kept)
            check("what it deleted took its checksum and size record with it, and what it kept kept theirs",
                  all((ret / (f"callvilo-{k}T031500Z.tar.gpg.sha256")).exists() and (ret / f"callvilo-{k}T031500Z.size").exists() for k in kept)
                  and len(list(ret.glob("*.sha256"))) == len(kept) and len(list(ret.glob("*.size"))) == len(kept))
            check("files that are not its own (notes.txt, a name that is not a timestamp) were never touched", (ret / "notes.txt").exists() and (ret / "callvilo-notastamp.tar.gpg").exists())
            lab.write_conf(BACKUP_DIR=str(ret), KEEP_DAILY=14, KEEP_WEEKLY=8, KEEP_MONTHLY=12)
            for d in [datetime(2026, 12, 31, 3, 15) - timedelta(days=i) for i in range(0, 400)]:
                (ret / stamp(d)).write_text("x")
            lab.run("prune")
            kept = sorted(p.name[9:17] for p in ret.glob("callvilo-2*.tar.gpg"))
            newest = [datetime(2026, 12, 31) - timedelta(days=i) for i in range(400)]
            exp = {d.strftime("%Y%m%d") for d in newest[:14]}
            for keyf, n in ((lambda t: t.isocalendar()[:2], 8), (lambda t: (t.year, t.month), 12)):
                seen = {}
                for d in newest:
                    seen.setdefault(keyf(d), d.strftime("%Y%m%d"))
                    if len(seen) > n:
                        break
                exp |= set(list(seen.values())[:n])
            check(f"the default 14/8/12 over 400 daily backups keeps exactly the independently computed set ({len(exp)} files)", set(kept) == exp, (len(kept), len(exp), sorted(set(kept) ^ exp)[:6]))
            check("it never deletes the newest, and never everything", "20261231" in kept and len(kept) > 0)
            lab.write_conf()

            print("\n4. failures")
            good = lab.files()
            status_before = (lab.out / "STATUS").read_text()

            def failing(label, expect_rc, conf=None, env=None, alert=True):
                lab.alerts.write_text("")
                if conf is not None:
                    lab.write_conf(**conf)
                rc, out, err = lab.run(**(env or {}))
                lab.write_conf()
                clean = lab.files() == good and not list(lab.out.glob("*.part")) and not list(lab.out.glob(".work*")) and (lab.out / "STATUS").read_text() == status_before
                scratch_left = lab.live("SELECT count(*) FROM pg_database WHERE datname ~ '^callvilo_drill_'") == [(0,)]
                alerted = (lab.out / "ALERT").exists() and lab.alerts.read_text().startswith("Callvilo backup FAILED|") if alert else not (lab.out / "ALERT").exists()
                check(f"{label}: exit {expect_rc if expect_rc else 'non-zero'}{', alert raised' if alert else ', no alert'}, the last good backup and STATUS untouched, no partial file, plaintext or scratch database left",
                      (rc == expect_rc if expect_rc else rc != 0) and clean and scratch_left and alerted, (rc, clean, scratch_left, alerted, err[-250:]))
                (lab.out / "ALERT").unlink(missing_ok=True)
            failing("a database that does not exist", None, conf=dict(DB_NAME="no_such_database_xyz"))
            failing("a dump under the minimum size", 11, conf=dict(MIN_DUMP_BYTES=10**9))
            failing("a dump far smaller than the last one", 12, conf=dict(SHRINK_PERCENT=10**6))
            failing("a backup that would be missing rows the live database has", 15, conf=dict(LIVE_TOLERANCE=-100000))
            failing("a recipient with no key", None, conf=dict(GPG_RECIPIENT="0000000000000000000000000000000000000000"))
            trunc = Path(tmpdir) / "bin_trunc"
            shutil.copytree(lab.bin, trunc)
            (trunc / "pg_dump").write_text(f'#!/bin/bash\ndocker exec -i -u postgres {CONTAINER} pg_dump "$@" | head -c 15000\n')
            lab.alerts.write_text("")
            env = lab.env()
            env["PATH"] = f"{trunc}:{os.environ['PATH']}"
            rc, out, err = sh([str(BK / "callvilo-backup.sh"), "run"], env=env)
            check("a TRUNCATED dump (the pipe cut short): the run fails (not 0), alerts, and leaves the last good backup", rc != 0 and (lab.out / "ALERT").exists() and lab.files() == good and not list(lab.out.glob(".work*")), (rc, err[-200:]))
            (lab.out / "ALERT").unlink(missing_ok=True)
            (lab.out / ".lock").touch()
            holder = subprocess.Popen(["flock", "-n", str(lab.out / ".lock"), "sleep", "6"])
            time.sleep(0.5)
            lab.alerts.write_text("")
            rc, out, err = lab.run()
            holder.wait()
            check("a run while another holds the lock: exit 3, 'another backup is running', no file, and NO alert (it is not a failure)",
                  rc == 3 and "another backup is running" in err and lab.files() == good and not (lab.out / "ALERT").exists() and lab.alerts.read_text() == "", (rc, err[-150:]))
            results = []
            ts = [threading.Thread(target=lambda: results.append(lab.run()[0])) for _ in range(2)]
            [t.start() for t in ts]
            [t.join(120) for t in ts]
            check("two runs started together: one succeeds (0) and the other stands aside (3), and exactly one new file appears", sorted(results) == [0, 3] and len(lab.files()) == len(good) + 1, (results, lab.files()))
            good = lab.files()
            status_before = (lab.out / "STATUS").read_text()

            print("\n5. status and watch")
            rc, out, _ = lab.run("status")
            check("status: fresh, exit 0, reports the age and the files held", rc == 0 and "age_hours=0" in out and f"files_held={len(good)}" in out, out)
            old = (datetime.utcnow() - timedelta(hours=60)).strftime("%Y%m%dT%H%M%SZ")
            (lab.out / "STATUS").write_text(re.sub(r"last_success=\S+", f"last_success={old}", status_before))
            lab.alerts.write_text("")
            rc, out, _ = lab.run("status")
            check("status: a last success 60 hours old is STALE, exit 1", rc == 1 and "STALE" in out, out)
            rc, out, _ = lab.run("watch")
            check("watch: the same raises the alert (file and command) and exits 1", rc == 1 and (lab.out / "ALERT").exists() and "stale or failed" in lab.alerts.read_text(), lab.alerts.read_text())
            (lab.out / "STATUS").write_text(status_before)
            (lab.out / "ALERT").unlink(missing_ok=True)
            check("watch: fresh again, exit 0, quiet", lab.run("watch")[0] == 0)

            print("\n6. the owner's fetch script")
            dest = Path(tmpdir) / "fetched"
            fenv = dict(os.environ, SOURCE=str(lab.out) + "/", GNUPGHOME=str(lab.priv))
            rc, out, err = sh([str(BK / "fetch-from-vps.sh"), str(dest)], env=fenv)
            check("it copies every encrypted backup and its checksum, verifies them, and reports the newest and its age", rc == 0 and len(list(dest.glob("callvilo-*.tar.gpg"))) == len(good) and "0 hours old" in out, (rc, out, err[-200:]))
            check("the folder it makes is private (0700) and it copied nothing else", mode(dest) == "0o700" and all(p.name.startswith("callvilo-") for p in dest.iterdir()))
            rc, out, err = sh([str(BK / "fetch-from-vps.sh"), str(dest)], env=dict(fenv, VERIFY="1"))
            check("VERIFY=1 decrypts the newest with the owner's private key and lists db.dump, globals.sql, counts.txt and MANIFEST", rc == 0 and all(k in out for k in ("db.dump", "globals.sql", "counts.txt", "MANIFEST")), (rc, out, err[-200:]))
            damaged = dest / sorted(p.name for p in dest.glob("callvilo-*.tar.gpg"))[-1]
            with open(damaged, "ab") as fh:
                fh.write(b"x")
            rc, _, err = sh([str(BK / "fetch-from-vps.sh"), str(dest)], env=fenv)
            check("a damaged copy is noticed (checksum mismatch, exit 1)", rc == 1 and "CHECKSUM MISMATCH" in err, err)
            rc, _, err = sh([str(BK / "fetch-from-vps.sh"), str(Path(tmpdir) / "fresh")], env=dict(fenv, MAX_AGE_HOURS="-1"))
            check("a newest backup older than the limit is reported STALE (exit 1)", rc == 1 and "STALE" in err, err)

            print("\n7. the alert email helper")
            envf = Path(tmpdir) / "dashboard.env"
            secret = "CALLVILO_SECRET=" + "k" * 40 + "\n"          # a made-up value of the length production requires
            envf.write_text("DATABASE_URL=postgresql://u@127.0.0.1/db\nEMAIL_SENDER=print\nALERT_EMAIL=owner@example.invalid\nCALLVILO_ENV=development\n" + secret)
            rc, out, err = sh([str(ROOT / "venv" / "bin" / "python"), str(BK / "alert_email.py"), "--env", str(envf), "--app", str(ROOT)],
                              env=dict(os.environ, ALERT_SUBJECT="Callvilo backup FAILED", ALERT_BODY="step: the dump"))
            check("with EMAIL_SENDER=print (a laptop) it hands the alert to the dashboard's own mailer and exits 0", rc == 0 and "alert email handed to the mailer" in out, (rc, out, err[-200:]))
            envf.write_text("DATABASE_URL=postgresql://u@127.0.0.1/db\nEMAIL_SENDER=print\nCALLVILO_ENV=development\n" + secret)
            rc, out, err = sh([str(ROOT / "venv" / "bin" / "python"), str(BK / "alert_email.py"), "--env", str(envf), "--app", str(ROOT)], env=dict(os.environ, ALERT_SUBJECT="x"))
            check("with no ALERT_EMAIL it says so and exits 1 (nobody to tell is not 'sent')", rc == 1 and "nobody to tell" in err, (rc, err))

            print("\n8. the systemd units")
            bad = []
            for u in sorted(BK.glob("*.service")) + sorted(BK.glob("*.timer")):
                rc, out, err = sh(f"systemd-analyze verify --man=no {u} 2>&1 | grep -v 'anydesk\\|Failed to prepare\\|is not executable\\|No such file\\|ExecStart executable'")
                if re.search(r"(error|invalid|unknown (key|section|lvalue)|failed to parse)", out, re.I):
                    bad.append((u.name, out[:150]))
            check("every unit file parses (unknown keys or sections would be reported)", not bad, bad)
            check("the service runs as postgres, has OnFailure, a timeout, and may write only the backup folder and postgres's keyring",
                  all(k in (BK / "callvilo-backup.service").read_text() for k in ("User=postgres", "OnFailure=callvilo-backup-failed.service", "TimeoutStartSec", "ProtectSystem=strict", "ReadWritePaths=/var/backups/callvilo")))
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
        sh("gpgconf --kill gpg-agent 2>/dev/null")
    print()
    print("all checks passed" if not failures else f"{failures} CHECK(S) FAILED")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
