#!/usr/bin/env bash
# The phone agent and its public address, run as systemd user services so they keep
# running when a terminal, an editor or a chat session closes.
#
#   ./run_phone.sh setup <domain>   one-time: install both services with your fixed ngrok
#                                   domain (e.g. trana-voice.ngrok-free.app) and start them
#   ./run_phone.sh status           are both up, and is the public address reachable?
#   ./run_phone.sh url              the URL to paste into Exotel's Voicebot applet
#   ./run_phone.sh logs             follow the call log
#   ./run_phone.sh restart          reload the agent after changing code (address unchanged)
#   ./run_phone.sh stop | start
#
# Two services, one address:
#   trana-agent   exotel_app.py --mode agent, on 127.0.0.1:8080
#   trana-tunnel  ngrok, forwarding one fixed https/wss address to 127.0.0.1:8080
#
# The address never changes, so the Exotel applet is set once. This replaced two
# Cloudflare quick tunnels whose random URLs changed on every restart and died whenever
# the session that started them ended.
set -euo pipefail

PROJECT="$(cd "$(dirname "$0")" && pwd)"
UNITS="$HOME/.config/systemd/user"
DOMAIN_FILE="$PROJECT/logs/ngrok_domain"
PORT=8080

secret() { grep '^EXOTEL_STREAM_SECRET=' "$PROJECT/.env" | cut -d= -f2-; }
domain() { [ -s "$DOMAIN_FILE" ] && cat "$DOMAIN_FILE" || { echo "no domain yet: run ./run_phone.sh setup <domain>" >&2; exit 1; }; }
ngrok_bin() { command -v ngrok || echo /snap/bin/ngrok; }

write_units() {
  local domain="$1"
  mkdir -p "$UNITS" "$PROJECT/logs"
  cat > "$UNITS/trana-agent.service" <<EOF
[Unit]
Description=Trana phone agent (Exotel AgentStream endpoint on 127.0.0.1:$PORT)
After=network-online.target
Wants=network-online.target

[Service]
WorkingDirectory=$PROJECT
ExecStart=$PROJECT/venv/bin/python -u exotel_app.py --mode agent --port $PORT
Restart=on-failure
RestartSec=3
StandardOutput=append:$PROJECT/logs/exotel_app.log
StandardError=append:$PROJECT/logs/exotel_app.log

[Install]
WantedBy=default.target
EOF
  # 127.0.0.1, not "localhost": the agent binds IPv4 only, and localhost can resolve to ::1.
  cat > "$UNITS/trana-tunnel.service" <<EOF
[Unit]
Description=ngrok fixed address https://$domain for the Trana phone agent
After=network-online.target trana-agent.service
Wants=network-online.target

[Service]
ExecStart=$(ngrok_bin) http http://127.0.0.1:$PORT --url=https://$domain --log=stdout --log-format=logfmt
Restart=always
RestartSec=5
StandardOutput=append:$PROJECT/logs/ngrok.log
StandardError=append:$PROJECT/logs/ngrok.log

[Install]
WantedBy=default.target
EOF
  echo "$domain" > "$DOMAIN_FILE"
  systemctl --user daemon-reload
}

check() {
  local label="$1" url="$2"
  if curl -s -m 10 "$url" | grep -q '"ok":true'; then echo "  ok    $label"; else echo "  DOWN  $label  ($url)"; return 1; fi
}

case "${1:-status}" in
  setup)
    domain="${2:?usage: ./run_phone.sh setup <your-static-domain.ngrok-free.app>}"
    domain="${domain#https://}"; domain="${domain%/}"
    "$(ngrok_bin)" config check >/dev/null 2>&1 || {
      echo "ngrok has no authtoken yet. Run this yourself first (the token stays on your machine):"
      echo "    ngrok config add-authtoken <token from https://dashboard.ngrok.com/get-started/your-authtoken>"
      exit 1; }
    write_units "$domain"
    systemctl --user enable --now trana-agent.service trana-tunnel.service
    echo "installed and started; waiting for the public address..."
    for _ in $(seq 1 30); do curl -s -m 5 "https://$domain/health" | grep -q '"ok"' && break; sleep 1; done
    "$0" status || true
    echo; "$0" url
    ;;
  status)
    for unit in trana-agent trana-tunnel; do
      printf "  %-6s %s\n" "$(systemctl --user is-active $unit 2>/dev/null || true)" "$unit.service"
    done
    check "agent on 127.0.0.1:$PORT" "http://127.0.0.1:$PORT/health" || true
    if [ -s "$DOMAIN_FILE" ]; then check "public address https://$(domain)" "https://$(domain)/health" || true; fi
    ;;
  url)
    d="$(domain)"   # an assignment, so set -e stops here if there is no domain yet
    echo "Exotel Voicebot applet URL (set once; it does not change):"
    echo
    echo "    wss://$d/exotel/stream/$(secret)"
    ;;
  logs)    tail -n 40 -F "$PROJECT/logs/exotel_app.log" | grep --line-buffered -v "level:" ;;
  restart) systemctl --user restart trana-agent.service && sleep 2 && "$0" status ;;
  stop)    systemctl --user stop trana-tunnel.service trana-agent.service && echo stopped ;;
  start)   systemctl --user start trana-agent.service trana-tunnel.service && sleep 3 && "$0" status ;;
  *)       sed -n '2,19p' "$0"; exit 1 ;;
esac
