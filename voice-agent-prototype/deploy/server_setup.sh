#!/usr/bin/env bash
# Runs ON the VPS, as root, from /opt/trana/app. Safe to run again: every step checks or
# overwrites rather than appending. ../deploy.sh setup copies the code and .env first and
# then runs this.
#
#   Python venv + pinned packages   /opt/trana/app/venv
#   service user                    trana (no login, no home), may write only recordings/
#   systemd unit                    trana-agent.service, on 127.0.0.1:8080
#   TLS                             Caddy on 80/443, Let's Encrypt certificate for the IP
#   firewall                        ufw: only 22, 80, 443 open
#   customer dashboard              deploy/dashboard_setup.sh: Postgres 16 (127.0.0.1 only), callvilo-dashboard
set -euo pipefail

APP=/opt/trana/app
cd "$APP"
[ -f .env ] || { echo "no $APP/.env: run ./deploy.sh setup from your machine, which copies it" >&2; exit 1; }
export DEBIAN_FRONTEND=noninteractive

step() { printf '\n== %s\n' "$*"; }

step "system packages"
apt-get -o DPkg::Lock::Timeout=600 update -q
apt-get -o DPkg::Lock::Timeout=600 install -y -q python3 python3-venv ufw curl gnupg debian-keyring debian-archive-keyring apt-transport-https

step "Caddy, from its official repository (Ubuntu's copy lags behind; IP certificates need a recent one)"
if [ ! -f /etc/apt/sources.list.d/caddy-stable.list ]; then
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/gpg.key \
    | gpg --dearmor --yes -o /usr/share/keyrings/caddy-stable-archive-keyring.gpg
  curl -1sLf https://dl.cloudsmith.io/public/caddy/stable/debian.deb.txt \
    > /etc/apt/sources.list.d/caddy-stable.list
  apt-get -o DPkg::Lock::Timeout=600 update -q
fi
apt-get -o DPkg::Lock::Timeout=600 install -y -q caddy
caddy version

step "timezone: India, so log and recording timestamps match the calls"
timedatectl set-timezone Asia/Kolkata

step "service user and permissions"
id trana >/dev/null 2>&1 || useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin trana
mkdir -p recordings
chown -R root:root "$APP"
chown -R trana:trana recordings && chmod 750 recordings
chown root:trana .env && chmod 640 .env

step "Python environment"
python3 --version
[ -x venv/bin/python ] || python3 -m venv venv
venv/bin/pip install -q --upgrade pip
venv/bin/pip install -q -r deploy/requirements-server.txt
chown -R root:root venv

step "unit tests, on this machine's Python"
# Not test_goodbye: it drives main.py, the laptop mic app, which needs PortAudio. The phone
# path's goodbye is checked byte for byte by test_exotel_agent.py, run against this server.
install -d -o trana -g trana -m 750 /opt/trana/data
[ -f /opt/trana/data/facts.json ] || install -o trana -g trana -m 640 "$APP/data/facts.json" /opt/trana/data/facts.json

for t in test_exit_intent test_language test_resample test_sanitize test_conversation test_silence test_tts_sarvam test_facts test_ops_store test_employee test_mulaw test_vobiz test_style test_clock test_location test_search test_no_trana_homes test_playback test_groq_429 test_barge_in test_barge_in_stuck test_prompt_cache test_templates test_retrieval test_ingest test_details; do
  if venv/bin/python "$t.py" >/tmp/"$t".out 2>&1; then echo "  ok    $t"; else echo "  FAIL  $t"; tail -20 /tmp/"$t".out; exit 1; fi
done

step "trana-agent service"
install -m 644 deploy/trana-agent.service /etc/systemd/system/trana-agent.service
systemctl daemon-reload
systemctl enable trana-agent.service
systemctl restart trana-agent.service

step "Caddy (TLS on the IP) and the firewall"
bash deploy/install_site.sh   # the landing page Caddy serves at https://callvilo.tech/
install -m 644 deploy/Caddyfile /etc/caddy/Caddyfile
caddy validate --config /etc/caddy/Caddyfile --adapter caddyfile
chown -R caddy:caddy /var/log/caddy   # validating as root creates the log files as root
systemctl enable caddy
systemctl restart caddy
ufw allow OpenSSH >/dev/null
ufw allow 80/tcp >/dev/null
ufw allow 443/tcp >/dev/null
ufw --force enable
ufw status

step "local health check"
for _ in $(seq 1 20); do curl -s -m 2 http://127.0.0.1:8080/health | grep -q '"ok":true' && break; sleep 1; done
curl -s -m 2 http://127.0.0.1:8080/health && echo
systemctl is-active trana-agent caddy

step "the customer dashboard: Postgres 16, its roles and the callvilo-dashboard service"
bash "$APP/deploy/dashboard_setup.sh"
