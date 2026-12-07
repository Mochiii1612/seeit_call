#!/usr/bin/env bash
# The phone agent on the Hostinger VPS: https://nexavoice.tech (200.97.176.183, Mumbai).
# Run from this machine.
#
#   ./deploy.sh setup    first time: copy code and .env, install everything on the server
#   ./deploy.sh push     after changing code: offline tests here, copy it, update packages, restart
#   ./deploy.sh env      after changing .env: copy it, restart the agent
#   ./deploy.sh status   services, certificate, and the public health check
#   ./deploy.sh logs     follow the call log
#   ./deploy.sh url      the URL for Exotel's Voicebot applet
#
#   push and env wait until no call is live before restarting anything (at most 15 min).
#   Add --force (./deploy.sh push --force) to restart at once, dropping any call in progress.
#
# SSH goes through the "trana-vps" entry in ~/.ssh/config (key ~/.ssh/trana_vps).
# .env travels over SSH only, is never part of the code copy, and on the server is
# readable by root and the service user alone.
set -euo pipefail

PROJECT="$(cd "$(dirname "$0")" && pwd)"
HOST=trana-vps
IP=200.97.176.183
DOMAIN=nexavoice.tech   # production address; the IP stays reachable for debugging
APP=/opt/trana/app
# The tests that need no network, microphone or API key (server_setup.sh runs the same set).
OFFLINE_TESTS=(test_exit_intent test_language test_resample test_sanitize test_conversation
               test_silence test_tts_sarvam test_ops_store test_facts test_employee
               test_mulaw test_vobiz test_style test_clock test_location test_search
               test_no_trana_homes test_playback test_groq_429 test_barge_in test_barge_in_stuck
               test_prompt_cache)
DRAIN_MAX_S=900   # how long push and env wait for live calls to end

FORCE=0
if [ "${2:-}" = "--force" ]; then
  FORCE=1
elif [ -n "${2:-}" ]; then
  echo "unknown option ${2}; the only one is --force" >&2; exit 1
fi

push_code() {
  ssh "$HOST" "mkdir -p $APP"
  # Excluded paths are also protected from --delete, so the server's .env, venv and
  # recordings survive every push.
  rsync -az --delete --no-owner --no-group --chmod=Dgo-w,Fgo-w \
    --exclude='.env' --exclude='.env.*' --exclude='venv/' --exclude='recordings/' \
    --exclude='logs/' --exclude='__pycache__/' --exclude='*.pyc' --exclude='.vscode/' \
    "$PROJECT/" "$HOST:$APP/"
}

push_env() {
  # Written to a temp file and moved into place, so the agent never sees a half-written .env.
  ssh "$HOST" "umask 077 && cat > $APP/.env.new && chown root:\$(id -g trana 2>/dev/null || echo 0) $APP/.env.new \
    && chmod 640 $APP/.env.new && mv $APP/.env.new $APP/.env" < "$PROJECT/.env"
}

run_tests() {
  # On this machine, before anything is copied: a failure stops the push with the server
  # untouched. The server's Python can be newer than this one; setup runs the set there too.
  [ -x "$PROJECT/venv/bin/python" ] || { echo "no venv/ in $PROJECT; create it first (see README)" >&2; return 1; }
  echo "offline tests ($("$PROJECT/venv/bin/python" --version 2>&1)):"
  local t out
  for t in "${OFFLINE_TESTS[@]}"; do
    if out="$(cd "$PROJECT" && venv/bin/python "$t.py" 2>&1)"; then
      echo "  ok    $t"
    else
      echo "  FAIL  $t: nothing was copied or restarted"; printf '%s\n' "$out" | tail -20; return 1
    fi
  done
}

wait_for_quiet() {
  # Restarting the agent drops every call in progress, and so does reloading Caddy: a config
  # reload closes the websockets it proxies. So both wait until /ops/live says no call is live.
  if [ "$FORCE" = 1 ]; then echo "  --force: restarting without checking for live calls"; return 0; fi
  local waited=0 reply n
  while :; do
    reply="$(ssh "$HOST" 'curl -sf -m 3 http://127.0.0.1:8080/ops/live \
      || { curl -sf -m 3 http://127.0.0.1:8080/health >/dev/null && echo OLD || echo DOWN; }')"
    case "$reply" in
      DOWN) echo "  the agent is not answering on the server, so no call can be live"; return 0 ;;
      OLD)  echo "  the running agent is older than the live-call count, so it cannot say whether"
            echo "  anyone is on a call. Rerun with --force when the line is quiet (needed once)."
            return 1 ;;
    esac
    n="$(printf '%s' "$reply" | sed -n 's/.*"active_calls": *\([0-9][0-9]*\).*/\1/p')"
    if [ -z "$n" ]; then
      echo "  unexpected answer from /ops/live; not restarting (--force overrides)"; return 1
    fi
    if [ "$n" -eq 0 ]; then echo "  no live calls"; return 0; fi
    if [ "$waited" -ge "$DRAIN_MAX_S" ]; then
      echo "  still $n live call(s) after $((DRAIN_MAX_S / 60)) min, so nothing was restarted."
      echo "  Run the same command again later, or add --force."
      return 1
    fi
    echo "  $n live call(s); waiting for them to end before restarting ($((waited / 60)) min so far)"
    sleep 15
    waited=$((waited + 15))
  done
}

secret() { grep '^EXOTEL_STREAM_SECRET=' "$PROJECT/.env" | cut -d= -f2-; }

case "${1:-status}" in
  setup)
    push_code
    push_env
    ssh "$HOST" "bash $APP/deploy/server_setup.sh"
    echo; "$0" status
    ;;
  push)
    run_tests
    push_code
    # Everything that cannot drop a call: packages, the data directory, the unit file, and a
    # check of the new Caddyfile before it replaces the live one.
    ssh "$HOST" "cd $APP && venv/bin/pip install -q -r deploy/requirements-server.txt \
      && install -d -o trana -g trana -m 750 /opt/trana/data \
      && { [ -f /opt/trana/data/facts.json ] || install -o trana -g trana -m 640 data/facts.json /opt/trana/data/facts.json; } \
      && install -m 644 deploy/trana-agent.service /etc/systemd/system/trana-agent.service && systemctl daemon-reload \
      && { caddy validate --config deploy/Caddyfile >/dev/null 2>&1 \
           || { echo '  deploy/Caddyfile is invalid; nothing was reloaded or restarted' >&2; exit 1; }; } \
      && chown -R caddy:caddy /var/log/caddy"
    if ! wait_for_quiet; then
      echo "  The new code is copied but not running yet."; exit 1
    fi
    ssh "$HOST" "install -m 644 $APP/deploy/Caddyfile /etc/caddy/Caddyfile && systemctl reload caddy \
      && systemctl restart trana-agent && sleep 2"
    "$0" status
    ;;
  env)
    push_env
    if ! wait_for_quiet; then
      echo "  The new .env is copied; the agent picks it up at its next restart."; exit 1
    fi
    ssh "$HOST" "systemctl restart trana-agent && sleep 2"
    "$0" status
    ;;
  status)
    ssh "$HOST" "printf '  %-8s trana-agent\n  %-8s caddy\n' \$(systemctl is-active trana-agent) \$(systemctl is-active caddy); \
      curl -s -m 3 http://127.0.0.1:8080/health >/dev/null && echo '  ok       agent on 127.0.0.1:8080 (on the server)' || echo '  DOWN     agent on 127.0.0.1:8080'"
    for addr in "$DOMAIN" "$IP"; do
      if curl -s -m 10 "https://$addr/health" | grep -q '"ok":true'; then
        echo "  ok       https://$addr/health from here (certificate valid)"
      else
        echo "  DOWN     https://$addr/health from here"
      fi
      echo | openssl s_client -connect "$IP:443" -servername "$addr" 2>/dev/null \
        | openssl x509 -noout -enddate 2>/dev/null | sed 's/notAfter=/           certificate expires /' || true
    done
    # Real calls in the last 24 h. Exotel sometimes stops connecting its media servers even
    # though it still asks for the address; re-saving the applet URL fixes it (see README).
    ssh "$HOST" "journalctl -u trana-agent --since '-24h' -o cat | \
      awk '/Exotel: start /{c++} /MISSED CALL/{m++} END{printf \"  %-8s calls today: %d connected, %d dropped before the audio stream\\n\", (m>0 && m>=c ? \"CHECK\" : \"ok\"), c, m}'; \
      journalctl -u trana-agent --since '-24h' -o cat | grep -q 'calls in a row have been dropped' && \
      echo '           re-paste the URL from ./deploy.sh url into the Exotel Voicebot applet and save it' || true"
    ;;
  logs) ssh -t "$HOST" "journalctl -u trana-agent -f -n 60 -o cat" ;;
  url)
    s="$(secret)"
    echo "Exotel Voicebot applet URL (contains the secret; paste it, don't share it):"
    echo
    echo "    https://$DOMAIN/exotel/resolve/$s"
    echo
    echo "Exotel fetches that and is told to connect to wss://$DOMAIN/exotel/stream/<secret>."
    echo "The direct form works too, if the applet accepts it:"
    echo "    wss://$DOMAIN/exotel/stream/$s"
    ;;
  *) sed -n '2,15p' "$0"; exit 1 ;;
esac
