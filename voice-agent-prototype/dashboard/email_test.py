"""One test email to ALERT_EMAIL, through the dashboard's own sender: ./deploy.sh email-test runs it on
the server with the dashboard's settings, to check an email provider before anything depends on it.

    python -m dashboard.email_test
"""

from __future__ import annotations

import asyncio
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

from dashboard.config import ConfigError, load_dashboard_settings
from dashboard.mailer import make_mailer


async def main_async() -> int:
    try:
        settings = load_dashboard_settings()
    except ConfigError as exc:
        print(f"  the dashboard's settings are not usable: {exc}")
        return 1
    mailer = make_mailer(settings.email_sender, settings)
    if not mailer.enabled or mailer.name == "print":
        print(f"  EMAIL_SENDER={mailer.name}: nothing would be sent (./deploy.sh email-setup)")
        return 1
    if not settings.alert_email:
        print("  no ALERT_EMAIL to send to (./deploy.sh email-setup)")
        return 1
    now = datetime.now(ZoneInfo("Asia/Kolkata"))
    try:
        await mailer.send(settings.alert_email, "Callvilo: test email",
                          f"This is a test email from the Callvilo dashboard, sent {now:%d %b %Y %H:%M} IST.\n\n"
                          "Admin alerts and the daily summary come to this address; owners' low-credit and rent "
                          "emails go out the same way.\n")
    except Exception as exc:  # noqa: BLE001 - say what went wrong, never the password
        print(f"  NOT sent: {type(exc).__name__}: {str(exc)[:300]}")
        return 1
    print(f"  sent to {settings.alert_email} by {settings.smtp_host or mailer.name}: check the inbox (and spam)")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main_async()))
