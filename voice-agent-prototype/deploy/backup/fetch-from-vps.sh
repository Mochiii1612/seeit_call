#!/usr/bin/env bash
# Run on the OWNER'S machine (not the VPS): copies the encrypted backups off the server, checks them, and says if the newest is too old.
# Pulling (the server never holds a credential for anywhere else) is the off-server copy. Needs ssh access to the VPS (the trana-vps alias)
# and, to test a backup end to end, the private key in the owner's own gpg keyring. Nothing here is a secret.
#
#   fetch-from-vps.sh [DEST]       default DEST: ~/callvilo-backups
#   VERIFY=1 fetch-from-vps.sh     also decrypts the newest backup and lists its contents (needs the private key)
set -euo pipefail
HOST="${VPS_HOST:-trana-vps}"; REMOTE_DIR="${REMOTE_DIR:-/var/backups/callvilo}"; DEST="${1:-$HOME/callvilo-backups}"; MAX_AGE_HOURS="${MAX_AGE_HOURS:-26}"
SOURCE="${SOURCE:-$HOST:$REMOTE_DIR/}"          # SOURCE overrides the whole source (a local folder, for tests)
mkdir -p "$DEST"; chmod 700 "$DEST"
rsync -a --ignore-existing --include='callvilo-*.tar.gpg' --include='callvilo-*.tar.gpg.sha256' --exclude='*' -e "ssh -o BatchMode=yes" "$SOURCE" "$DEST/"
rc=0
cd "$DEST"
for f in callvilo-*.tar.gpg; do
  [ -e "$f" ] || { echo "no backup files here: nothing was fetched" >&2; exit 1; }
  sha256sum -c "$f.sha256" --status 2>/dev/null || { echo "CHECKSUM MISMATCH: $f" >&2; rc=1; }
done
newest="$(ls -1 callvilo-*.tar.gpg | sort | tail -1)"
stamp="${newest#callvilo-}"; stamp="${stamp%.tar.gpg}"
age_h=$(( ( $(date -u +%s) - $(date -u -d "${stamp:0:4}-${stamp:4:2}-${stamp:6:2} ${stamp:9:2}:${stamp:11:2}:${stamp:13:2} UTC" +%s) ) / 3600 ))
echo "held here: $(ls -1 callvilo-*.tar.gpg | wc -l) backups; newest $newest ($age_h hours old)"
[ "$age_h" -le "$MAX_AGE_HOURS" ] || { echo "STALE: the newest backup is older than $MAX_AGE_HOURS hours" >&2; rc=1; }
if [ "${VERIFY:-0}" = 1 ]; then
  gpg --decrypt "$newest" 2>/dev/null | tar -tf - | sed 's/^/  contains: /' || { echo "could not decrypt or read $newest" >&2; rc=1; }
fi
exit $rc
