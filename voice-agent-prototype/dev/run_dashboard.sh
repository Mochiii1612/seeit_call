#!/usr/bin/env bash
# The dashboard on this machine, against the local Postgres (dev/compose.yaml).
#
#   dev/run_dashboard.sh [--owner 98xxxxxxxx] [--owner-email you@gmail.com]
#                                                 then open http://127.0.0.1:8090 (not localhost)
#   dev/run_dashboard.sh --supabase               the same, on the Supabase project .env.supabase is for
#                                                 (python -m dashboard.supabase setup makes it): real
#                                                 data, so no Docker and no Example Solar
#
# Starts the database if it is not running, applies the migrations, seeds Example Solar
# (--owner makes your number its owner, --owner-email your Google address, so you can sign in),
# and runs the dashboard. Sign-in codes are printed in this terminal (OTP_SENDER=dev); nothing
# is sent anywhere.
#
# "Continue with Google" shows when dev/.env (gitignored: never commit it) has
#   GOOGLE_CLIENT_ID=...apps.googleusercontent.com
#   GOOGLE_CLIENT_SECRET=...
# for a client whose redirect URIs include http://127.0.0.1:8090/login/google/callback.
#
# The Pay button on Numbers & credits (Razorpay, dashboard/payments.py) works when dev/.env has
# Razorpay's test keys (dashboard.razorpay.com, Test mode, Account & Settings > API keys).
# ./deploy.sh razorpay-keys laptop asks for them, checks them with Razorpay and writes these lines:
#   RAZORPAY_KEY_ID=rzp_test_...
#   RAZORPAY_KEY_SECRET=...
# and, for Razorpay's webhook (which can't reach 127.0.0.1 without a tunnel to port 8090), the
# secret typed into it (Account & Settings > Webhooks, events payment.captured and order.paid):
#   RAZORPAY_WEBHOOK_SECRET=...
set -euo pipefail
cd "$(dirname "$0")/.."
if [ -f dev/.env ]; then
  git check-ignore -q dev/.env || { echo "dev/.env is not gitignored; refusing to read secrets from it" >&2; exit 1; }
  set -a; . dev/.env; set +a
fi

if [ "${1:-}" = --supabase ]; then
  [ $# -eq 1 ] || { echo "--supabase takes nothing after it: Example Solar is never put there" >&2; exit 2; }
  [ -f .env.supabase ] || { echo "no .env.supabase: run venv/bin/python -m dashboard.supabase setup first" >&2; exit 1; }
  git check-ignore -q .env.supabase || { echo ".env.supabase is not gitignored; refusing to read secrets from it" >&2; exit 1; }
  set -a; . ./.env.supabase; set +a
  export CALLVILO_ENV=development OTP_SENDER=dev
  export TEST_CALL_SOCKET="${TEST_CALL_SOCKET:-ws://127.0.0.1:8080/test-call/ws}"  # dev/run_agent.sh answers it
  exec venv/bin/python dashboard_app.py --port 8090
fi

ADMIN=postgresql://postgres@127.0.0.1:55432/callvilo
docker compose -f dev/compose.yaml up -d --wait >/dev/null
MIGRATE_DATABASE_URL=$ADMIN venv/bin/python -m dashboard.migrate
MIGRATE_DATABASE_URL=$ADMIN venv/bin/python -m dashboard.seed "$@"

export CALLVILO_ENV=development
export DATABASE_URL=postgresql://callvilo_dashboard@127.0.0.1:55432/callvilo
export OTP_SENDER=dev
exec venv/bin/python dashboard_app.py --port 8090
