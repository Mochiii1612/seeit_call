"""What an attempt that has just finished was, in the words task_runs keeps (Phase 2c-2 Stage C; dashboard/task_runs.py).

Pure functions: an exception (or none) in, a status, a category and two fixed sentences out. Never the exception's text (a relay's reply can
hold an address or a password), only its class and our own words. Nothing here sends, retries or decides anything: the caller has already
done what it does, and this only says how it ended.

Email (classify_mail), decided with the owner on 31 Dec 2026:
  * the relay ACCEPTED the message           -> succeeded. Accepted, not delivered: nothing is known of the inbox.
  * the relay SAID NO (a refused recipient or sender, a bad login, a 4xx/5xx reply to a command)
                                              -> failed / refused: it was definitely not accepted
  * it NEVER REACHED the relay (refused connection, unknown host, a certificate that does not verify, no STARTTLS offered)
                                              -> failed / send_failed: definitely not sent
  * UNCERTAIN: every timeout, a connection that ended or was reset, any other transport error
                                              -> failed / unclear: the relay MAY have accepted it. All timeouts are treated this way, because
                                                 a timeout at connect cannot be told from one after the message was sent, and a message that
                                                 is reported as definitely failed when it was in fact accepted would mislead
  * the address was not an address (raised before any network use) -> failed / no_recipient
  * anything else                             -> failed / internal_error, the class name only
"""

from __future__ import annotations

import smtplib
import socket
import ssl
import time
from datetime import date

from dashboard.task_runs import TaskRun
from voice_agent.action_tracking import class_name

CAPABILITY_EMAIL = "worker.low_credit_emails"

# (status, category, a sentence about the outcome, a sentence about why): ours, fixed, nothing a relay said.
MAIL_ACCEPTED = ("succeeded", "", "the mail relay accepted it", "")
MAIL_REFUSED = ("failed", "refused", "not sent: the mail relay refused it", "the relay answered that it would not take the message")
MAIL_NOT_REACHED = ("failed", "send_failed", "not sent: the mail relay could not be used", "the relay could not be reached or did not offer a safe connection")
MAIL_UNCERTAIN = ("failed", "unclear", "outcome unknown: the mail relay may or may not have accepted it",
                  "the connection timed out or ended before the relay answered")
MAIL_BAD_ADDRESS = ("failed", "no_recipient", "not sent: the owner's email address is not valid", "the address was refused before any connection was made")
MAIL_NO_ADDRESS = ("skipped", "no_recipient", "not sent: the owner has no email address", "no address to send to")


def classify_mail(exc: BaseException | None) -> tuple[str, str, str, str]:
    """(status, category, outcome sentence, reason sentence) for a send that returned (None) or raised `exc`."""
    if exc is None:
        return MAIL_ACCEPTED
    if isinstance(exc, ValueError) and not isinstance(exc, OSError):   # SmtpMailer.message: "not an email address", before any network
        return MAIL_BAD_ADDRESS                                         # (ssl.SSLCertVerificationError is a ValueError too, but it is a network error)
    if isinstance(exc, smtplib.SMTPConnectError):         # the relay would not even greet us
        return MAIL_NOT_REACHED
    if isinstance(exc, (smtplib.SMTPRecipientsRefused, smtplib.SMTPSenderRefused, smtplib.SMTPDataError, smtplib.SMTPAuthenticationError,
                        smtplib.SMTPHeloError, smtplib.SMTPNotSupportedError)):
        return MAIL_REFUSED
    if isinstance(exc, smtplib.SMTPResponseException):    # any other numbered reply (4xx try later, 5xx no): an answer, and it was no
        return MAIL_REFUSED
    if isinstance(exc, (smtplib.SMTPServerDisconnected, TimeoutError, socket.timeout)):
        return MAIL_UNCERTAIN
    if isinstance(exc, (ConnectionRefusedError, socket.gaierror, ssl.SSLCertVerificationError)):
        return MAIL_NOT_REACHED
    if isinstance(exc, RuntimeError) and "STARTTLS" in str(exc):   # SmtpMailer: the relay offers no TLS, so nothing is sent in the clear
        return MAIL_NOT_REACHED
    if isinstance(exc, (OSError, smtplib.SMTPException, ssl.SSLError)):   # reset, broken pipe, a TLS error mid-way, anything else on the wire
        return MAIL_UNCERTAIN
    return ("failed", "internal_error", "the email could not be sent because of an error here", class_name(exc))


def email_attempt(workspace_id, threshold_paise: int, day: date, began_at: float, began: float, error: BaseException | None, *,
                  no_address: bool = False) -> TaskRun:
    """The task run of one low-credit email, noted after the send returned or raised (or was skipped for want of an address).
    One attempt per claim, so the key is the claim's own: workspace (the row's), threshold and day."""
    status, category, outcome, why = MAIL_NO_ADDRESS if no_address else classify_mail(error)
    level = f"₹{threshold_paise // 100}" if threshold_paise % 100 == 0 else f"₹{threshold_paise / 100:.2f}"
    return TaskRun.build(workspace_id, CAPABILITY_EMAIL, status, began_at, 0 if no_address else (time.monotonic() - began) * 1000, "credit_alert",
                         attempt_no=1, category=category, summary=f"low-credit email for the {level} level: {outcome}", detail=why,
                         key=f"credit:{int(threshold_paise)}:{day.isoformat()}")
