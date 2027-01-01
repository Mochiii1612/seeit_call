#!/usr/bin/env bash
# Callvilo PostgreSQL backup (PREPARED 31 Dec 2026, NOT installed anywhere). Runs on the VPS as the `postgres` user, from the systemd
# service callvilo-backup.service. See docs/PRODUCTION_BACKUP_IMPLEMENTATION_PLAN.md for the design, the installation checklist and the
# restore instructions.
#
#   callvilo-backup.sh run      make a backup: dump, prove it restores, encrypt, checksum, record, prune. Exit 0 only if every step held.
#   callvilo-backup.sh prune    apply the retention policy alone (the run does this too)
#   callvilo-backup.sh status   print the last success and the files held; exit 1 if the last success is older than MAX_AGE_HOURS
#   callvilo-backup.sh watch    like status, and raise the alert when the newest backup is too old (the dead-man check)
#
# What a backup is. One file, <BACKUP_DIR>/callvilo-<UTC time>.tar.gpg, encrypted to a PUBLIC key only: this machine can write backups but
# cannot read them (the private key stays with the owner, off this machine). Inside: db.dump (pg_dump custom format, the whole database),
# globals.sql (the roles; it holds password HASHES: secret), counts.txt (row counts at the time) and MANIFEST (versions, sizes, checksums).
# Next to it: <file>.sha256, and in BACKUP_DIR: STATUS (last success), ALERT (present only while the last run failed).
#
# Every run PROVES the new dump restores: before encrypting, it is restored into a scratch database and the row counts of every table
# are compared with the counts inside the dump itself and with the live database. A dump that does not restore is a failed backup.
#
# It never changes the live database. It writes only under BACKUP_DIR and a private temporary directory, creates and drops only scratch
# databases named callvilo_drill_<time>, and deletes only files whose names match its own pattern.
set -euo pipefail
umask 077

CONF="${CALLVILO_BACKUP_CONF:-/etc/callvilo-backup.conf}"
[ -r "$CONF" ] || { echo "no readable config $CONF" >&2; exit 2; }
# shellcheck disable=SC1090
. "$CONF"
: "${BACKUP_DIR:?BACKUP_DIR not set}" "${DB_NAME:?DB_NAME not set}" "${GPG_RECIPIENT:?GPG_RECIPIENT not set}"
KEEP_DAILY="${KEEP_DAILY:-14}"; KEEP_WEEKLY="${KEEP_WEEKLY:-8}"; KEEP_MONTHLY="${KEEP_MONTHLY:-12}"
MIN_DUMP_BYTES="${MIN_DUMP_BYTES:-20000}"     # a dump smaller than this is a failure, whatever else says ok
SHRINK_PERCENT="${SHRINK_PERCENT:-50}"        # smaller than this percent of the previous dump: a failure to look at
MAX_AGE_HOURS="${MAX_AGE_HOURS:-26}"          # status/watch: older than this is stale
LIVE_TOLERANCE="${LIVE_TOLERANCE:-5}"         # rows a table may differ from the live database (writes since the dump)
[ -z "${GNUPGHOME:-}" ] || export GNUPGHOME      # the config sets it as a plain variable; gpg reads it from the environment
ALERT_CMD="${ALERT_CMD:-}"                    # optional: a command run with the subject and message in $ALERT_SUBJECT / $ALERT_BODY
STAMP=""; WORK=""; SCRATCH=""; STEP="starting"     # globals: the EXIT trap runs after run() has returned
NAME_RE='^callvilo-[0-9]{8}T[0-9]{6}Z\.tar\.gpg$'
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

log() { printf '%s callvilo-backup: %s\n' "$(date -u +%FT%TZ)" "$*" >&2; logger -t callvilo-backup -- "$*" 2>/dev/null || true; }

alert() {   # $1 subject, $2 body. Never fails the caller; the ALERT file is the record, the journal the notice, ALERT_CMD the email.
  log "ALERT: $1: $2"
  mkdir -p "$BACKUP_DIR"
  printf '%s\n%s\n%s\n' "$(date -u +%FT%TZ)" "$1" "$2" > "$BACKUP_DIR/ALERT" 2>/dev/null || true
  if [ -n "$ALERT_CMD" ]; then ALERT_SUBJECT="$1" ALERT_BODY="$2" bash -c "$ALERT_CMD" >/dev/null 2>&1 || log "the alert command failed"; fi
}

pg() { psql -X -q -At -v ON_ERROR_STOP=1 "$@"; }

counts_live() {   # table|rows for every ordinary table of the public schema, one consistent snapshot
  pg -d "$DB_NAME" <<'SQL'
BEGIN ISOLATION LEVEL REPEATABLE READ READ ONLY;
SELECT x FROM (
  SELECT c.relname || '|' || (xpath('/row/n/text()', query_to_xml(format('select count(*) as n from %I.%I', n.nspname, c.relname), false, true, '')))[1]::text AS x
    FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace WHERE n.nspname = 'public' AND c.relkind = 'r') q
 ORDER BY x COLLATE "C";
COMMIT;
SQL
}

counts_from_dump() {   # table|rows, counted from the COPY blocks in the dump's data (what a restore will load)
  pg_restore --data-only -f - < "$1" | awk '
    /^COPY / { t = $2; sub(/^public\./, "", t); gsub(/"/, "", t); inblock = 1; n[t] = 0; next }
    inblock && /^\\\.$/ { inblock = 0; next }
    inblock { n[t]++ }
    END { for (t in n) print t "|" n[t] }' | LC_ALL=C sort
}

run() {
  mkdir -p "$BACKUP_DIR"; chmod 700 "$BACKUP_DIR"
  exec 9>"$BACKUP_DIR/.lock"
  flock -n 9 || { log "another backup is running; this one did nothing"; exit 3; }
  local prev_size
  STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
  WORK="$(mktemp -d "$BACKUP_DIR/.work.XXXXXX")"
  trap 'rc=$?; if [ -n "$SCRATCH" ]; then dropdb --if-exists "$SCRATCH" >/dev/null 2>&1 || true; fi; rm -rf "$WORK"; if [ $rc -ne 0 ]; then alert "Callvilo backup FAILED" "the run at $STAMP stopped at step: $STEP (exit $rc). The last good backup is unchanged. See: journalctl -t callvilo-backup"; fi' EXIT
  STEP="the dump"
  log "starting $STAMP"
  pg_dump -Fc -Z 6 -d "$DB_NAME" > "$WORK/db.dump"
  STEP="the roles"
  pg_dumpall --globals-only > "$WORK/globals.sql"
  STEP="size checks"
  local size; size="$(stat -c %s "$WORK/db.dump")"
  [ "$size" -ge "$MIN_DUMP_BYTES" ] || { log "the dump is only $size bytes (minimum $MIN_DUMP_BYTES)"; return 11; }
  prev_size="$( { ls -1 "$BACKUP_DIR"/callvilo-*.size 2>/dev/null | sort | tail -1 | xargs -r cat; } || true)"
  if [ -n "${prev_size:-}" ] && [ $(( size * 100 )) -lt $(( prev_size * SHRINK_PERCENT )) ]; then
    log "the dump ($size bytes) is under $SHRINK_PERCENT% of the previous one ($prev_size bytes)"; return 12
  fi
  STEP="reading the dump's table of contents"
  pg_restore --list < "$WORK/db.dump" > "$WORK/toc.txt"
  grep -q 'TABLE DATA public workspaces' "$WORK/toc.txt" || { log "the dump has no data for the workspaces table"; return 13; }

  STEP="the restore drill"
  SCRATCH="callvilo_drill_${STAMP}"
  createdb "$SCRATCH"
  pg_restore --no-owner --no-privileges --disable-triggers --exit-on-error -d "$SCRATCH" < "$WORK/db.dump"
  counts_from_dump "$WORK/db.dump" > "$WORK/counts_dump.txt"
  DB_NAME_SAVE="$DB_NAME"; DB_NAME="$SCRATCH"; counts_live > "$WORK/counts_restored.txt"; DB_NAME="$DB_NAME_SAVE"
  dropdb "$SCRATCH"; SCRATCH=""
  if ! diff -q "$WORK/counts_dump.txt" "$WORK/counts_restored.txt" >/dev/null; then
    log "the restored database does not match the dump:"; diff "$WORK/counts_dump.txt" "$WORK/counts_restored.txt" >&2 || true; return 14
  fi
  STEP="comparing with the live database"
  counts_live > "$WORK/counts.txt"
  python3 - "$WORK/counts_restored.txt" "$WORK/counts.txt" "$LIVE_TOLERANCE" <<'PY' || return 15
import sys
def load(p): return {l.split("|")[0]: int(l.split("|")[1]) for l in open(p) if "|" in l}
restored, live, tol = load(sys.argv[1]), load(sys.argv[2]), int(sys.argv[3])
bad = [f"{t}: restored {restored.get(t)}, live {n}" for t, n in live.items() if restored.get(t) is None or restored[t] < n - tol]
if bad:
    print("the backup is missing rows the live database has:\n  " + "\n  ".join(bad), file=sys.stderr); sys.exit(1)
PY

  STEP="the manifest"
  {
    echo "created: $STAMP"; echo "database: $DB_NAME"
    echo "server: $(pg -d "$DB_NAME" -c 'show server_version')"; echo "pg_dump: $(pg_dump --version)"
    echo "migrations: $(pg -d "$DB_NAME" -c "select count(*) || ' (latest ' || coalesce(max(name), 'none') || ')' from schema_migrations" 2>/dev/null || echo unknown)"
    echo "dump_bytes: $size"; (cd "$WORK" && sha256sum db.dump globals.sql counts.txt)
  } > "$WORK/MANIFEST"

  STEP="encrypting"
  local out="$BACKUP_DIR/callvilo-$STAMP.tar.gpg"
  tar -C "$WORK" -cf - db.dump globals.sql counts.txt MANIFEST \
    | gpg --batch --yes --trust-model always --encrypt --recipient "$GPG_RECIPIENT" --output "$out.part"
  # Well-formed, and encrypted to a key (this machine cannot decrypt it, so it cannot test more; the CONTENT was proved by the drill above).
  gpg --batch --list-packets "$out.part" 2>/dev/null > "$WORK/packets.txt" || true
  grep -q '^:pubkey enc packet:' "$WORK/packets.txt" && grep -Eq '^:(encrypted data|aead encrypted) packet:' "$WORK/packets.txt"
  mv "$out.part" "$out"
  STEP="checksum"
  (cd "$BACKUP_DIR" && sha256sum "$(basename "$out")" > "$(basename "$out").sha256")
  printf '%s\n' "$size" > "$BACKUP_DIR/callvilo-$STAMP.size"
  printf 'last_success=%s\nfile=%s\nencrypted_bytes=%s\ndump_bytes=%s\n' "$STAMP" "$(basename "$out")" "$(stat -c %s "$out")" "$size" > "$BACKUP_DIR/STATUS.new"
  mv "$BACKUP_DIR/STATUS.new" "$BACKUP_DIR/STATUS"
  rm -f "$BACKUP_DIR/ALERT"
  STEP="retention"
  prune
  log "done: $(basename "$out") ($(stat -c %s "$out") bytes encrypted; dump $size bytes; restore drill matched $(wc -l < "$WORK/counts_restored.txt") tables)"
  trap - EXIT; rm -rf "$WORK"
}

prune() {   # keep: the newest KEEP_DAILY; plus the newest of each of KEEP_WEEKLY ISO weeks; plus the newest of each of KEEP_MONTHLY months.
  [ -d "$BACKUP_DIR" ] || return 0
  python3 - "$BACKUP_DIR" "$KEEP_DAILY" "$KEEP_WEEKLY" "$KEEP_MONTHLY" "$NAME_RE" <<'PY'
import os, re, sys
from datetime import datetime
d, kd, kw, km, pat = sys.argv[1], int(sys.argv[2]), int(sys.argv[3]), int(sys.argv[4]), re.compile(sys.argv[5])
files = sorted((f for f in os.listdir(d) if pat.match(f)), reverse=True)           # newest first (names sort by time)
when = {f: datetime.strptime(f[9:25], "%Y%m%dT%H%M%SZ") for f in files}
keep = set(files[:kd])
for key, limit in ((lambda t: t.isocalendar()[:2], kw), (lambda t: (t.year, t.month), km)):
    seen = []
    for f in files:                                                                  # the newest backup of each week / month, newest weeks first
        k = key(when[f])
        if k not in seen:
            seen.append(k)
            if len(seen) <= limit: keep.add(f)
if not keep:                                                                          # never delete everything
    sys.exit(0)
for f in files:
    if f not in keep:
        for suffix in ("", ".sha256"):
            try: os.remove(os.path.join(d, f + suffix))
            except FileNotFoundError: pass
        try: os.remove(os.path.join(d, f[:-len(".tar.gpg")] + ".size"))
        except FileNotFoundError: pass
        print("pruned", f, file=sys.stderr)
PY
}

status() {
  [ -r "$BACKUP_DIR/STATUS" ] || { echo "no backup has ever succeeded here"; return 1; }
  cat "$BACKUP_DIR/STATUS"
  local last age_h
  last="$(sed -n 's/^last_success=//p' "$BACKUP_DIR/STATUS")"
  age_h=$(( ( $(date -u +%s) - $(date -u -d "${last:0:4}-${last:4:2}-${last:6:2} ${last:9:2}:${last:11:2}:${last:13:2} UTC" +%s) ) / 3600 ))
  echo "age_hours=$age_h"
  echo "files_held=$(find "$BACKUP_DIR" -maxdepth 1 -regextype posix-extended -regex '.*/callvilo-[0-9]{8}T[0-9]{6}Z\.tar\.gpg' | wc -l)"
  [ -e "$BACKUP_DIR/ALERT" ] && { echo "ALERT present:"; cat "$BACKUP_DIR/ALERT"; return 1; }
  [ "$age_h" -le "$MAX_AGE_HOURS" ] || { echo "STALE: older than $MAX_AGE_HOURS hours"; return 1; }
}

case "${1:-}" in
  run) run ;;
  prune) prune ;;
  status) status ;;
  watch) status || { alert "Callvilo backup is stale or failed" "no good backup within $MAX_AGE_HOURS hours, or the last run failed: $(status 2>&1 | tr '\n' ' ')"; exit 1; } ;;
  *) echo "usage: $0 run|prune|status|watch" >&2; exit 2 ;;
esac
