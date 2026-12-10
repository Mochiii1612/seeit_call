"""Who sends the dashboard's emails (for now only the low-credit warnings, dashboard/credits.py).
Pluggable, like the sign-in code sender:

    EMAIL_SENDER   print     writes the email to this service's log instead of sending it: a
                             laptop's default; refused in production (owners' addresses would sit
                             in the journal)
                   disabled  sends nothing, and nothing is claimed as sent: the default in
                             production until an email provider is picked

A real provider (an SMTP relay or an email API) is one more class with the same send(), chosen
here by name; its key goes in /opt/callvilo/dashboard.env, never in a tracked file.
"""

from __future__ import annotations

import logging

log = logging.getLogger(__name__)
SENDERS = ("print", "disabled")


class PrintMailer:
    name = "print"
    enabled = True

    def __init__(self) -> None:
        self.sent: list[tuple[str, str, str]] = []  # (to, subject, body), for the tests

    async def send(self, to: str, subject: str, body: str) -> None:
        self.sent.append((to, subject, body))
        log.info("EMAIL (printed, not sent) to %s: %s\n%s", to, subject, body)


class DisabledMailer:
    name = "disabled"
    enabled = False

    async def send(self, to: str, subject: str, body: str) -> None:
        raise RuntimeError("email is off (EMAIL_SENDER=disabled)")


def make_mailer(name: str):
    if name == "print":
        return PrintMailer()
    if name == "disabled":
        return DisabledMailer()
    raise ValueError(f"EMAIL_SENDER must be one of {SENDERS}")
