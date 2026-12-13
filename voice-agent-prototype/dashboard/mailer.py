"""Who sends the dashboard's emails: low-credit and rent warnings to owners (dashboard/credits.py,
dashboard/rent_notices.py) and our admin alerts and daily summary to ALERT_EMAIL (dashboard/web.py).
Pluggable, like the sign-in code sender:

    EMAIL_SENDER   print     writes the email to this service's log instead of sending it: a
                             laptop's default; refused in production (owners' addresses would sit
                             in the journal)
                   disabled  sends nothing, and nothing is claimed as sent: the default in
                             production until an email provider is set up
                   smtp      sends through any provider's SMTP relay (Amazon SES, Brevo, Zoho, ...):
                             SMTP_HOST, SMTP_PORT (587: STARTTLS, the default; 465: TLS from the start),
                             SMTP_USER, SMTP_PASSWORD and EMAIL_FROM. Always encrypted, the server's
                             certificate checked; a relay that offers no TLS is refused, never
                             sent to in the clear. The password lives in /opt/callvilo/dashboard.env
                             only (./deploy.sh email-setup asks for it, hidden)

    mailer = make_mailer(settings.email_sender, settings)
    await mailer.send(to, subject, body)     # raises on failure; callers log it and go on
"""

from __future__ import annotations

import asyncio
import logging
import re
import smtplib
import ssl
from email.message import EmailMessage
from email.utils import formataddr, formatdate, make_msgid

log = logging.getLogger(__name__)
SENDERS = ("print", "disabled", "smtp")
SMTP_TIMEOUT_S = 15
STARTTLS_PORT, TLS_PORT = 587, 465
_CONTROL = re.compile(r"[\x00-\x1f\x7f]+")
ADDRESS_RE = re.compile(r"[^@\s<>\"',;]+@[^@\s<>\"',;]+\.[A-Za-z]{2,}")


def one_line(text: str, limit: int = 150) -> str:
    """A header's text: control characters (a newline in a workspace's name) become a space."""
    return _CONTROL.sub(" ", text or "").strip()[:limit]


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


class SmtpMailer:
    """One connection per email: a few a day, so no pool to keep alive or go stale."""
    name = "smtp"
    enabled = True

    def __init__(self, host: str, port: int, user: str, password: str, sender: str,
                 sender_name: str = "Callvilo", *, context: ssl.SSLContext | None = None,
                 smtp=smtplib.SMTP, smtp_ssl=smtplib.SMTP_SSL) -> None:
        self.host, self.port, self.user, self._password = host, port, user, password
        self.sender, self.sender_name = sender, sender_name
        self.context = context or ssl.create_default_context()
        self._smtp, self._smtp_ssl = smtp, smtp_ssl  # replaced in the tests

    def message(self, to: str, subject: str, body: str) -> EmailMessage:
        if not ADDRESS_RE.fullmatch(to or ""):
            raise ValueError("not an email address")
        msg = EmailMessage()
        msg["From"] = formataddr((self.sender_name, self.sender))
        msg["To"] = to
        msg["Subject"] = one_line(subject)
        msg["Date"] = formatdate(localtime=False)
        msg["Message-ID"] = make_msgid(domain=self.sender.rsplit("@", 1)[1])
        msg.set_content(body)
        return msg

    def _send(self, msg: EmailMessage) -> None:
        if self.port == TLS_PORT:
            server = self._smtp_ssl(self.host, self.port, timeout=SMTP_TIMEOUT_S, context=self.context)
        else:
            server = self._smtp(self.host, self.port, timeout=SMTP_TIMEOUT_S)
        with server:
            server.ehlo()
            if self.port != TLS_PORT:
                if not server.has_extn("starttls"):
                    raise RuntimeError(f"{self.host} offers no STARTTLS: not sending in the clear")
                server.starttls(context=self.context)
                server.ehlo()
            if self.user:
                server.login(self.user, self._password)
            server.send_message(msg)

    async def send(self, to: str, subject: str, body: str) -> None:
        msg = self.message(to, subject, body)
        await asyncio.to_thread(self._send, msg)
        log.info("email sent to an address at %s: %s", to.rsplit("@", 1)[1], msg["Subject"])  # not the address

    def __repr__(self) -> str:  # never the password
        return f"SmtpMailer({self.host}:{self.port}, from {self.sender})"


def make_mailer(name: str, settings=None):
    if name == "print":
        return PrintMailer()
    if name == "disabled":
        return DisabledMailer()
    if name == "smtp":
        if settings is None:
            raise ValueError("EMAIL_SENDER=smtp needs the dashboard's settings")
        return SmtpMailer(settings.smtp_host, settings.smtp_port, settings.smtp_user, settings.smtp_password,
                          settings.email_from)
    raise ValueError(f"EMAIL_SENDER must be one of {SENDERS}")
