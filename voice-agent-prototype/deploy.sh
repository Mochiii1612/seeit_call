#!/usr/bin/env bash
# The phone agent on the Hostinger VPS: https://nexavoice.tech (82.112.234.56, Mumbai).
# Run from this machine.
#
#   ./deploy.sh setup    first time: copy code and .env, install everything on the server
#   ./deploy.sh push     after changing code: copy it, update packages, restart the agent
#   ./deploy.sh env      after changing .env: copy it, restart the agent
#   ./deploy.sh status   services, certificate, and the public health check
#   ./deploy.sh logs     follow the call log
#   ./deploy.sh url      the URL for Exotel's Voicebot applet
#
# SSH goes through the "trana-vps" entry in ~/.ssh/config (key ~/.ssh/trana_vps).
# .env travels over SSH only, is never part of the code copy, and on the server is
# readable by root and the service user alone.
set -euo pipefail

PROJECT="$(cd "$(dirname "$0")" && pwd)"
HOST=trana-vps
IP=82.112.234.56
DOMAIN=nexavoice.tech   # production address; the IP stays reachable for debugging
APP=/opt/trana/app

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

secret() { grep '^EXOTEL_STREAM_SECRET=' "$PROJECT/.env" | cut -d= -f2-; }

case "${1:-status}" in
  setup)
    push_code
    push_env
    ssh "$HOST" "bash $APP/deploy/server_setup.sh"
    echo; "$0" status
    ;;
  push)
    push_code
    ssh "$HOST" "cd $APP && venv/bin/pip install -q -r deploy/requirements-server.txt \
      && install -d -o trana -g trana -m 750 /opt/trana/data \
      && { [ -f /opt/trana/data/facts.json ] || install -o trana -g trana -m 640 data/facts.json /opt/trana/data/facts.json; } \
      && install -m 644 deploy/trana-agent.service /etc/systemd/system/trana-agent.service && systemctl daemon-reload \
      && install -m 644 deploy/Caddyfile /etc/caddy/Caddyfile && caddy validate --config /etc/caddy/Caddyfile >/dev/null 2>&1 && chown -R caddy:caddy /var/log/caddy \
      && systemctl reload caddy && systemctl restart trana-agent && sleep 2"
    "$0" status
    ;;
  env)
    push_env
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
  *) sed -n '2,13p' "$0"; exit 1 ;;
esac
