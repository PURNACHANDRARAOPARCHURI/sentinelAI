"""KYC field rules for account opening (Indian retail bank).

* PAN: AAAAA9999A, 4th character = holder type ('P' for an individual)
* Aadhaar: 12 digits, cannot start with 0 or 1, Verhoeff check digit (UIDAI)
* PIN code: 6 digits, first digit 1-9
* age: 18+ for a self-operated account (minor accounts need a guardian - not offered here)
* storage: never the full PAN/Aadhaar - last 4 for display + HMAC-SHA256 under a server key, so the same
  identity cannot open a second application while the number itself cannot be recovered from the DB
"""

from __future__ import annotations

import hashlib
import hmac
import re
from datetime import date

from app.config import get_settings

INDIAN_STATES = (
    "Andhra Pradesh", "Arunachal Pradesh", "Assam", "Bihar", "Chhattisgarh", "Goa", "Gujarat", "Haryana",
    "Himachal Pradesh", "Jharkhand", "Karnataka", "Kerala", "Madhya Pradesh", "Maharashtra", "Manipur",
    "Meghalaya", "Mizoram", "Nagaland", "Odisha", "Punjab", "Rajasthan", "Sikkim", "Tamil Nadu", "Telangana",
    "Tripura", "Uttar Pradesh", "Uttarakhand", "West Bengal", "Andaman and Nicobar Islands", "Chandigarh",
    "Dadra and Nagar Haveli and Daman and Diu", "Delhi", "Jammu and Kashmir", "Ladakh", "Lakshadweep",
    "Puducherry",
)  # fmt: skip
GENDERS = ("female", "male", "transgender", "prefer_not_to_say")
MARITAL = ("single", "married", "divorced", "widowed")
OCCUPATIONS = ("salaried", "self_employed", "business", "student", "homemaker", "retired", "other")
INCOME = ("below_2.5L", "2.5L-5L", "5L-10L", "10L-25L", "above_25L")
ACCOUNT_TYPES = ("savings", "current")
RELATIONS = ("spouse", "father", "mother", "son", "daughter", "brother", "sister", "other")

_PAN = re.compile(r"^[A-Z]{3}P[A-Z]\d{4}[A-Z]$")
_PIN = re.compile(r"^[1-9]\d{5}$")
# Verhoeff tables
_D = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 2, 3, 4, 0, 6, 7, 8, 9, 5], [2, 3, 4, 0, 1, 7, 8, 9, 5, 6],
    [3, 4, 0, 1, 2, 8, 9, 5, 6, 7], [4, 0, 1, 2, 3, 9, 5, 6, 7, 8], [5, 9, 8, 7, 6, 0, 4, 3, 2, 1],
    [6, 5, 9, 8, 7, 1, 0, 4, 3, 2], [7, 6, 5, 9, 8, 2, 1, 0, 4, 3], [8, 7, 6, 5, 9, 3, 2, 1, 0, 4],
    [9, 8, 7, 6, 5, 4, 3, 2, 1, 0],
]  # fmt: skip
_P = [
    [0, 1, 2, 3, 4, 5, 6, 7, 8, 9], [1, 5, 7, 6, 2, 8, 3, 0, 9, 4], [5, 8, 0, 3, 7, 9, 6, 1, 4, 2],
    [8, 9, 1, 6, 0, 4, 3, 5, 2, 7], [9, 4, 5, 3, 1, 2, 6, 8, 7, 0], [4, 2, 8, 6, 5, 7, 3, 9, 0, 1],
    [2, 7, 9, 3, 8, 0, 6, 4, 1, 5], [7, 0, 4, 6, 9, 1, 3, 2, 5, 8],
]  # fmt: skip


def verhoeff_ok(num: str) -> bool:
    c = 0
    for i, ch in enumerate(reversed(num)):
        c = _D[c][_P[i % 8][int(ch)]]
    return c == 0


def verhoeff_digit(num: str) -> str:
    """Check digit to append to `num` (used to build valid demo / test Aadhaar numbers)."""
    c = 0
    for i, ch in enumerate(reversed(num)):
        c = _D[c][_P[(i + 1) % 8][int(ch)]]
    inv = [0, 4, 3, 2, 1, 5, 6, 7, 8, 9]
    return str(inv[c])


def clean_aadhaar(raw: str) -> str:
    d = re.sub(r"[\s-]", "", raw or "")
    if not re.fullmatch(r"[2-9]\d{11}", d) or not verhoeff_ok(d):
        raise ValueError("enter a valid 12-digit Aadhaar number")
    return d


def clean_pan(raw: str) -> str:
    p = (raw or "").strip().upper()
    if not _PAN.match(p):
        raise ValueError("enter a valid individual PAN, e.g. ABCPE1234F")
    return p


def clean_pincode(raw: str) -> str:
    p = (raw or "").strip()
    if not _PIN.match(p):
        raise ValueError("enter a valid 6-digit PIN code")
    return p


def age_on(dob: date, today: date | None = None) -> int:
    t = today or date.today()
    return t.year - dob.year - ((t.month, t.day) < (dob.month, dob.day))


def identity_hash(kind: str, value: str) -> str:
    s = get_settings()
    key = (s.kyc_hmac_key or s.jwt_secret).encode()
    return hmac.new(key, f"{kind}:{value}".encode(), hashlib.sha256).hexdigest()
