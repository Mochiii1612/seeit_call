#!/usr/bin/env bash
# The landing page at https://callvilo.tech/: copies site/ and the dashboard's fonts into
# /srv/callvilo-site, where Caddy serves them (deploy/Caddyfile, the "landing" snippet). Run on
# the server as root, from the code directory, by ./deploy.sh push and server_setup.sh.
# Static files only: nothing restarts, and the agent's routes are not involved. site/ is built
# from site-src/ on the laptop (npm run build); the server never runs Node. The built script and
# style have new names each build: the old ones are left, so a page cached for 5 minutes still
# finds the files it names.
set -euo pipefail
cd "$(dirname "$0")/.."
SITE="${SITE:-/srv/callvilo-site}"  # another folder only for dev/check_caddy_routes.py
install -d -m 755 "$SITE" "$SITE/fonts" "$SITE/assets" "$SITE/voices" "$SITE/help/img" "$SITE/help/fonts"
install -m 644 site/index.html site/landing.css site/favicon.svg site/og.png "$SITE/"  # og.png: the picture shown when the link is shared
install -m 644 site/assets/* "$SITE/assets/"
install -m 644 dashboard/static/voices/*.wav "$SITE/voices/"  # the voice samples the page plays (the old Sarvam ones stay for it
# until its voice list is redone; the dashboard plays only <voice>_<language>.wav)
install -m 644 dashboard/static/fonts/*.woff2 dashboard/static/fonts/OFL-*.txt "$SITE/fonts/"
install -m 644 site/fonts/* "$SITE/fonts/"  # the page's own (Instrument Serif), from site-src/public/fonts
# The help pages (feature guide and user manual, with their PDFs): https://callvilo.tech/help/,
# built by site-src/help-src/build.py into site-src/public/help, and copied into site/ by npm run build.
install -m 644 site/help/*.html site/help/*.css site/help/*.pdf site/help/favicon.svg "$SITE/help/"
install -m 644 site/help/img/* "$SITE/help/img/"
install -m 644 site/help/fonts/* "$SITE/help/fonts/"
