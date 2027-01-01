#!/usr/bin/env python3
"""Sends a backup alert through the dashboard's own admin-email path (dashboard/mailer.py, the same sender and ALERT_EMAIL the low-credit and
wallet alerts use), so no new credential is needed. Reads the subject and body from $ALERT_SUBJECT / $ALERT_BODY and the mail settings from
the dashboard's env file (default /opt/callvilo/dashboard.env, root-only), so it must run as root. Prints what it did, never a password.

    ALERT_SUBJECT="..." ALERT_BODY="..." /opt/trana/app/venv/bin/python alert_email.py [--env /opt/callvilo/dashboard.env] [--app /opt/trana/app]
Exit 0 if sent (or printed, with EMAIL_SENDER=print on a laptop), 1 if there is nobody to tell or the send failed.
"""
import argparse
import asyncio
import os
import sys

from dotenv import dotenv_values


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--env", default="/opt/callvilo/dashboard.env")
    ap.add_argument("--app", default="/opt/trana/app")
    a = ap.parse_args()
    sys.path.insert(0, a.app)
    from dashboard.config import load_dashboard_settings
    from dashboard.mailer import make_mailer
    env = {k: v for k, v in dotenv_values(a.env).items() if v is not None}
    settings = load_dashboard_settings(env)
    if not settings.alert_email:
        print("no ALERT_EMAIL in the dashboard settings: nobody to tell", file=sys.stderr)
        return 1
    subject = (os.environ.get("ALERT_SUBJECT") or "Callvilo backup alert")[:150]
    body = (os.environ.get("ALERT_BODY") or "")[:2000]
    try:
        asyncio.run(make_mailer(settings.email_sender, settings).send(settings.alert_email, subject, body))
    except Exception as exc:  # noqa: BLE001 - say what class it was, never the message (it may hold a host or user name)
        print(f"the alert email was not sent: {type(exc).__name__}", file=sys.stderr)
        return 1
    print("alert email handed to the mailer")
    return 0


if __name__ == "__main__":
    sys.exit(main())
