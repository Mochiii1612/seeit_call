#!/usr/bin/env bash
# Wrapper so the postgres-run backup can send its alert as root (sudoers: postgres may run exactly this file, nothing else).
exec /opt/trana/app/venv/bin/python /usr/local/lib/callvilo-backup/alert_email.py
