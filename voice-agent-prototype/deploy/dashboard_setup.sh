#!/usr/bin/env bash
# Runs ON the VPS, as root, from /opt/trana/app: the customer dashboard's database and service.
# ./deploy.sh setup-dashboard runs it after a push has copied the code. Safe to run again:
# nothing that exists is replaced, and no password is ever changed or printed.
#
#   Postgres 16       from the PostgreSQL project's own apt repository (apt.postgresql.org),
#                     listening on 127.0.0.1 only; ufw keeps 5432 closed as well
#   database          callvilo, owned by callvilo_owner (no login); deploy/db_roles.sql
#   login roles       callvilo_dashboard and callvilo_agent, each with its own random password,
#                     kept in a root-only file for the one service that uses it:
#                       /opt/callvilo/dashboard.env     root:callvilo 640 (and CALLVILO_SECRET)
#                       /opt/trana/data/agent-db.env    root:trana 640 (unused until Phase 2)
#   schema            dashboard/migrations, applied as the postgres superuser over its socket.
#                     No seed data: Example Solar is for laptops only (dev/run_dashboard.sh);
#                     the server's first workspace is made when its owner first signs in.
#   service           callvilo-dashboard on 127.0.0.1:8090, as the callvilo user
#   poppler-utils     pdftotext, for reading an uploaded PDF brochure (dashboard/knowledge.py)
#   greeting clips    /opt/callvilo-clips, callvilo:trana 2750: the dashboard records an employee's
#                     greeting there when it goes live (dashboard/clips.py); the agent's user may
#                     read it (for ROUTING=db), nobody else may look in
set -euo pipefail

APP=/opt/trana/app
cd "$APP"
export DEBIAN_FRONTEND=noninteractive
step() { printf '\n== %s\n' "$*"; }
as_postgres() { sudo -u postgres "$@"; }
psql_db() { as_postgres psql -X -q -v ON_ERROR_STOP=1 -d callvilo "$@"; }

step "Postgres 16 from apt.postgresql.org"
if [ ! -f /etc/apt/sources.list.d/pgdg.sources ] && [ ! -f /etc/apt/sources.list.d/pgdg.list ]; then
  apt-get -o DPkg::Lock::Timeout=600 install -y -q postgresql-common
  /usr/share/postgresql-common/pgdg/apt.postgresql.org.sh -y
fi
apt-get -o DPkg::Lock::Timeout=600 install -y -q postgresql-16
apt-cache policy postgresql-16 | sed -n '1,3p'

step "listen on 127.0.0.1 only"
install -d -o postgres -g postgres -m 755 /etc/postgresql/16/main/conf.d
cat > /etc/postgresql/16/main/conf.d/callvilo.conf <<'CONF'
# Callvilo (deploy/dashboard_setup.sh): reachable from this machine only.
listen_addresses = '127.0.0.1'
password_encryption = scram-sha-256
CONF
chown postgres:postgres /etc/postgresql/16/main/conf.d/callvilo.conf
systemctl enable --now postgresql >/dev/null
systemctl restart postgresql
for _ in $(seq 1 30); do as_postgres pg_isready -q && break; sleep 1; done
listening="$(ss -ltnH 'sport = :5432' | awk '{print $4}')"
echo "$listening" | sed 's/^/  listening on /'
if echo "$listening" | grep -vqE '^(127\.0\.0\.1|\[::1\]):5432$'; then
  echo "  Postgres listens beyond this machine; stopping" >&2; exit 1
fi

step "database and roles"
as_postgres psql -X -tAc "SELECT 1 FROM pg_database WHERE datname = 'callvilo'" | grep -q 1 \
  || as_postgres createdb callvilo
psql_db -f "$APP/deploy/db_roles.sql"

step "service user and settings (passwords are made here and never printed)"
id callvilo >/dev/null 2>&1 || useradd --system --no-create-home --home-dir /nonexistent --shell /usr/sbin/nologin callvilo
install -d -o root -g callvilo -m 750 /opt/callvilo
install -d -o trana -g trana -m 750 /opt/trana/data

set_password() {  # $1 role, $2 password: sent on psql's stdin, so it is in no process list
  psql_db <<SQL
ALTER ROLE $1 PASSWORD '$2';
SQL
}

if [ ! -f /opt/callvilo/dashboard.env ]; then
  pw="$(openssl rand -hex 24)"; key="$(openssl rand -hex 32)"
  set_password callvilo_dashboard "$pw"
  umask 077
  cat > /opt/callvilo/dashboard.env.new <<ENV
CALLVILO_ENV=production
DATABASE_URL=postgresql://callvilo_dashboard:$pw@127.0.0.1:5432/callvilo
CALLVILO_SECRET=$key
OTP_SENDER=disabled
ENV
  chown root:callvilo /opt/callvilo/dashboard.env.new && chmod 640 /opt/callvilo/dashboard.env.new
  mv /opt/callvilo/dashboard.env.new /opt/callvilo/dashboard.env
  umask 022
  unset pw key
  echo "  wrote /opt/callvilo/dashboard.env"
else
  echo "  /opt/callvilo/dashboard.env exists; kept"
fi

if [ ! -f /opt/trana/data/agent-db.env ]; then
  pw="$(openssl rand -hex 24)"
  set_password callvilo_agent "$pw"
  umask 077
  printf 'AGENT_DATABASE_URL=postgresql://callvilo_agent:%s@127.0.0.1:5432/callvilo\n' "$pw" > /opt/trana/data/agent-db.env.new
  chown root:trana /opt/trana/data/agent-db.env.new && chmod 640 /opt/trana/data/agent-db.env.new
  mv /opt/trana/data/agent-db.env.new /opt/trana/data/agent-db.env
  umask 022
  unset pw
  echo "  wrote /opt/trana/data/agent-db.env (the agent does not read it yet)"
else
  echo "  /opt/trana/data/agent-db.env exists; kept"
fi

step "poppler-utils (PDF uploads)"
apt-get -o DPkg::Lock::Timeout=600 install -y -q poppler-utils
command -v pdftotext | sed 's/^/  /'

step "greeting clips folder"
install -d -o callvilo -g trana -m 2750 /opt/callvilo-clips
stat -c '  %A %U:%G %n' /opt/callvilo-clips

step "schema"
as_postgres env PYTHONDONTWRITEBYTECODE=1 MIGRATE_DATABASE_URL=postgresql:///callvilo "$APP/venv/bin/python" -m dashboard.migrate

step "callvilo-dashboard service"
install -m 644 deploy/callvilo-dashboard.service /etc/systemd/system/callvilo-dashboard.service
systemctl daemon-reload
systemctl enable callvilo-dashboard.service >/dev/null
systemctl restart callvilo-dashboard.service
for _ in $(seq 1 20); do curl -sf -m 2 http://127.0.0.1:8090/health >/dev/null && break; sleep 1; done
curl -s -m 2 http://127.0.0.1:8090/health && echo
systemctl is-active postgresql callvilo-dashboard
