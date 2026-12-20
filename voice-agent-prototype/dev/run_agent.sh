#!/usr/bin/env bash
# The phone agent on this laptop, its calls in the Supabase project .env.supabase is for.
#
#   dev/run_agent.sh [--port 8080]     beside dev/run_dashboard.sh --supabase; Ctrl+C stops it
#
# The paid services' keys come from .env.agent (gitignored): SARVAM_API_KEY, GROQ_API_KEY and
# CARTESIA_API_KEY. Not from .env: ./deploy.sh env copies that file whole over the server's, and
# the tests read it, so neither this laptop's keys nor Supabase's password belongs there.
#
# It listens on 127.0.0.1 only: browser test calls from the dashboard reach it, phone calls do not
# (the numbers point at the server). Calls are never charged here (CREDITS off).
set -euo pipefail
cd "$(dirname "$0")/.."

for f in .env.supabase .env.agent; do
  [ -f "$f" ] || { echo "no $f (see the top of dev/run_agent.sh)" >&2; exit 1; }
  git check-ignore -q "$f" || { echo "$f is not gitignored; refusing to read secrets from it" >&2; exit 1; }
done

set -a; . ./.env.agent; set +a
missing=()
for k in SARVAM_API_KEY GROQ_API_KEY CARTESIA_API_KEY; do [ -n "${!k:-}" ] || missing+=("$k"); done
[ ${#missing[@]} -eq 0 ] || { echo "fill in ${missing[*]} in .env.agent" >&2; exit 1; }

# Only the agent's own connection: the dashboard's password and CALLVILO_SECRET are not its business.
AGENT_DATABASE_URL="$(. ./.env.supabase; printf '%s' "${AGENT_DATABASE_URL:-}")"
[ -n "$AGENT_DATABASE_URL" ] || { echo ".env.supabase has no AGENT_DATABASE_URL" >&2; exit 1; }
# Recordings go to Supabase too, once `python -m dashboard.supabase recordings` has been run.
for k in SUPABASE_URL SUPABASE_STORAGE_KEY RECORDINGS_BUCKET; do
  export "$k=$(. ./.env.supabase; printf '%s' "${!k:-}")"
done
export AGENT_DATABASE_URL CALLS_TO_PG=1 ROUTING=db CREDITS=0
export TEST_CALL_ORIGINS="${TEST_CALL_ORIGINS:-http://127.0.0.1:8090}"

# The agent will not start without Exotel's settings. No Exotel here, so they are stand-ins, made
# afresh each time: nothing can open a phone line's socket with them.
random() { od -An -N24 -tx1 /dev/urandom | tr -d ' \n'; }
export EXOTEL_ACCOUNT_SID=laptop EXOTEL_API_KEY=laptop
EXOTEL_API_TOKEN="$(random)"; EXOTEL_STREAM_SECRET="$(random)"
export EXOTEL_API_TOKEN EXOTEL_STREAM_SECRET

exec venv/bin/python -u exotel_app.py --mode agent "$@"
