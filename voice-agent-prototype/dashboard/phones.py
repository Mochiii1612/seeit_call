"""Indian mobile numbers: what counts as one, and how one is shown. No other imports, so
config.py and auth.py can both use it."""

from __future__ import annotations

import re


def normalize_phone(raw: str) -> str | None:
    """An Indian mobile number as +91 and ten digits, or None if it is not one."""
    s = re.sub(r"[\s\-().]", "", raw or "")
    if s.startswith("+91"):
        s = s[3:]
    elif s.startswith("0091"):
        s = s[4:]
    elif len(s) == 12 and s.startswith("91"):
        s = s[2:]
    elif len(s) == 11 and s.startswith("0"):
        s = s[1:]
    return "+91" + s if re.fullmatch(r"[6-9][0-9]{9}", s) else None


def pretty_phone(phone: str) -> str:
    """+919800012345 -> +91 98000 12345"""
    if phone.startswith("+91") and len(phone) == 13:
        return f"+91 {phone[3:8]} {phone[8:]}"
    return phone
