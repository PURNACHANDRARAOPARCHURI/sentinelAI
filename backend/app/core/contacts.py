"""Customer identifiers: Indian mobile numbers, e-mail, account numbers - normalisation and masking.

Rules a bank system needs:
* one canonical phone format (E.164 +91XXXXXXXXXX) so "98765 43210", "+91-9876543210" and "09876543210"
  are the same login / the same OTP destination (and uniqueness cannot be bypassed by formatting)
* contacts are always MASKED when shown back (UI, logs, OTP prompts): the customer recognises them, a
  shoulder-surfer or an attacker with a stolen session cannot harvest them
* one account-number format everywhere: 2 letters (product) + 10 digits = 12 characters
"""

from __future__ import annotations

import re

ACCOUNT_RE = re.compile(r"^[A-Z]{2}\d{10}$")
ACCOUNT_LEN = 12
ACCOUNT_HELP = "12 characters: 2 letters + 10 digits, e.g. MR0000000001"
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_PHONE_RE = re.compile(r"^[6-9]\d{9}$")  # Indian mobile numbers start with 6-9


class InvalidPhone(ValueError):
    pass


def normalize_phone(raw: str) -> str:
    """'98765 43210' / '+91-98765-43210' / '09876543210' / '919876543210' -> '+919876543210'."""
    digits = re.sub(r"\D", "", raw or "")
    if len(digits) == 12 and digits.startswith("91"):
        digits = digits[2:]
    elif len(digits) == 11 and digits.startswith("0"):
        digits = digits[1:]
    if not _PHONE_RE.match(digits):
        raise InvalidPhone("enter a 10-digit Indian mobile number starting with 6-9")
    return "+91" + digits


def looks_like_email(s: str) -> bool:
    return bool(_EMAIL_RE.match((s or "").strip()))


def mask_phone(phone: str | None) -> str:
    if not phone:
        return ""
    d = phone[-10:]
    return f"+91 {d[:2]}•••••{d[-3:]}"


def mask_email(email: str | None) -> str:
    if not email or "@" not in email:
        return ""
    local, domain = email.split("@", 1)
    keep = local[:2] if len(local) > 2 else local[:1]
    return f"{keep}•••@{domain}"


def mask_account(acct: str | None) -> str:
    return f"••••{acct[-4:]}" if acct and len(acct) > 4 else (acct or "")
