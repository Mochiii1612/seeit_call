"""Who sends sign-in codes. Pluggable: the real SMS provider is chosen later (in India it needs
DLT registration of the sender and the message template first).

    sender = make_sender(settings)      # OTP_SENDER: dev, allowlist or disabled
    await sender.send("+919800000000", "123456")

  * DevSender prints the code on this machine's terminal. config.py refuses it in production.
  * AllowlistSender (the server, until a provider is chosen): only the numbers in
    OTP_ALLOWLIST get a code, and it is written to this service's journal (journalctl -u
    callvilo-dashboard; ./deploy.sh codes shows the recent ones). No SMS, nothing paid. Any
    other number is told codes can't be sent to it.
  * DisabledSender sends nothing and says so: the sign-in page then tells people that codes
    cannot be sent yet. This is the server's sender until a provider is chosen.
  * FakeSender (tests) keeps what it was asked to send.
"""

from __future__ import annotations

import sys
from typing import Protocol

from dashboard.config import DashboardSettings


class SenderUnavailable(RuntimeError):
    """No code can be sent right now; the message is shown to the person signing in."""


class OtpSender(Protocol):
    name: str

    async def send(self, phone: str, code: str) -> None: ...


class DevSender:
    name = "dev"

    def __init__(self, out=None) -> None:
        self.out = out or sys.stderr

    async def send(self, phone: str, code: str) -> None:
        print(f"\n  [dev sign-in code] {phone}: {code}\n", file=self.out, flush=True)


class AllowlistSender:
    name = "allowlist"

    def __init__(self, allowed: frozenset[str], out=None) -> None:
        self.allowed = allowed
        self.out = out or sys.stderr

    async def send(self, phone: str, code: str) -> None:
        if phone not in self.allowed:
            raise SenderUnavailable("Sign-in codes can't be sent to this number yet.")
        print(f"[allowlist sign-in code] {phone}: {code}", file=self.out, flush=True)


class DisabledSender:
    name = "disabled"

    async def send(self, phone: str, code: str) -> None:
        raise SenderUnavailable("Sign-in codes can't be sent yet. Please try again later.")


class FakeSender:
    name = "fake"

    def __init__(self) -> None:
        self.sent: list[tuple[str, str]] = []
        self.fail = False

    async def send(self, phone: str, code: str) -> None:
        if self.fail:
            raise SenderUnavailable("The code could not be sent. Please try again.")
        self.sent.append((phone, code))

    def last_code(self, phone: str) -> str:
        return next(code for sent_to, code in reversed(self.sent) if sent_to == phone)


def make_sender(settings: DashboardSettings) -> OtpSender:
    if settings.otp_sender == "dev":
        if settings.production:  # config.py refuses this too; never print codes on the server
            raise RuntimeError("the dev sender is refused in production")
        return DevSender()
    if settings.otp_sender == "allowlist":
        return AllowlistSender(settings.otp_allowlist)
    return DisabledSender()
