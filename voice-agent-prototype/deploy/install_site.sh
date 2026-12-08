#!/usr/bin/env bash
# The landing page at https://callvilo.tech/: copies site/ and the dashboard's fonts into
# /srv/callvilo-site, where Caddy serves them (deploy/Caddyfile, the "landing" snippet). Run on
# the server as root, from the code directory, by ./deploy.sh push and server_setup.sh.
# Static files only: nothing restarts, and the agent's routes are not involved.
set -euo pipefail
cd "$(dirname "$0")/.."
SITE="${SITE:-/srv/callvilo-site}"  # another folder only for dev/check_caddy_routes.py
install -d -m 755 "$SITE" "$SITE/fonts"
install -m 644 site/index.html site/landing.css site/favicon.svg "$SITE/"
install -m 644 dashboard/static/fonts/*.woff2 dashboard/static/fonts/OFL-*.txt "$SITE/fonts/"
