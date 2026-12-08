#!/usr/bin/env bash
# Runs ON the VPS, as root, from /opt/trana/app: what Phase 2 (calls in the dashboard) needs on the
# server, once, after the push that brings it. ./deploy.sh setup-calls runs it. Safe to run again.
#
#   recordings   the dashboard plays a call's recording (mixed on demand from the agent's two
#                files), so it may read /opt/trana/app/recordings and nothing else of the agent's:
#                the folder and its provider folders belong to group callvilo-rec (setgid, so new
#                files join it), which holds the dashboard's user only. Read-only: the dashboard's
#                unit mounts the folder read-only, and the group has no write bit.
#   the flags    /opt/trana/data/agent-db.env (root:trana 640, made by dashboard_setup.sh with the
#                agent's database password) gets CALLS_TO_PG=0 and ROUTING=off if they are not
#                there, so ./deploy.sh calls-to-pg and ./deploy.sh routing have lines to switch.
#                Both start off: nothing changes for callers until they are switched on.
set -euo pipefail

APP=/opt/trana/app
step() { printf '\n== %s\n' "$*"; }

step "recordings readable by the dashboard (group callvilo-rec)"
getent group callvilo-rec >/dev/null || groupadd --system callvilo-rec
id -nG callvilo | tr ' ' '\n' | grep -qx callvilo-rec || usermod -a -G callvilo-rec callvilo
install -d -o trana -g callvilo-rec -m 2750 "$APP/recordings"
for dir in "$APP"/recordings/*/; do
  [ -d "$dir" ] && chgrp callvilo-rec "$dir" && chmod 2750 "$dir"
done
find "$APP/recordings" -type f -exec chgrp callvilo-rec {} + -exec chmod g+r,g-w,o-rwx {} +
stat -c '  %A %U:%G %n' "$APP/recordings"

step "the Postgres flags, off"
f=/opt/trana/data/agent-db.env
[ -f "$f" ] || { echo "  $f is missing: run ./deploy.sh setup-dashboard first" >&2; exit 1; }
grep -q '^CALLS_TO_PG=' "$f" || echo 'CALLS_TO_PG=0' >> "$f"
grep -q '^ROUTING=' "$f" || echo 'ROUTING=off' >> "$f"
chown root:trana "$f" && chmod 640 "$f"
grep -E '^(CALLS_TO_PG|ROUTING)=' "$f" | sed 's/^/  /'

step "the dashboard, to pick up its new group"
systemctl restart callvilo-dashboard
systemctl is-active callvilo-dashboard
