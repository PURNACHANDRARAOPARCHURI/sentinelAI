"""PII masking used by logs, LLM prompts, Qdrant summaries and guardrails (cheap regex layer;
Presidio runs on top of this for free text in guardrails)."""

from __future__ import annotations

import re
from typing import Any

_ACCT = re.compile(r"\b([A-Z]{0,4})(\d{5,14})(\d{4})\b")
_EMAIL = re.compile(r"\b[\w.+-]+@[\w-]+\.[\w.-]+\b")
_PHONE = re.compile(r"(?<!\d)(?:\+91[\s-]?)?[6-9]\d{9}(?!\d)")
_UPI = re.compile(r"\b[\w.-]{2,}@(?:ok)?[a-z]{2,}\b")
_IFSC = re.compile(r"\b[A-Z]{4}0[A-Z0-9]{6}\b")

SENSITIVE_KEYS = {
    "password",
    "password_hash",
    "token",
    "access_token",
    "refresh_token",
    "otp",
    "jwt_secret",
    "authorization",
    "api_key",
}
ACCOUNT_KEYS = {"sender_acct", "receiver_acct", "account_no", "acct", "sender", "receiver"}


def mask_account(acct: str | None) -> str:
    if not acct:
        return ""
    return "XXXX" + acct[-4:] if len(acct) > 4 else "XXXX"


def mask_text(text: str) -> str:
    text = _EMAIL.sub("[EMAIL]", text)
    text = _UPI.sub("[UPI_ID]", text)
    text = _PHONE.sub("[PHONE]", text)
    text = _IFSC.sub("[IFSC]", text)
    return _ACCT.sub(lambda m: "XXXX" + m.group(3), text)


def mask_obj(obj: Any, depth: int = 0) -> Any:
    if depth > 6:
        return obj
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            lk = str(k).lower()
            if lk in SENSITIVE_KEYS:
                out[k] = "***"
            elif lk in ACCOUNT_KEYS and isinstance(v, str):
                out[k] = mask_account(v)
            else:
                out[k] = mask_obj(v, depth + 1)
        return out
    if isinstance(obj, list | tuple):
        return [mask_obj(v, depth + 1) for v in obj]
    if isinstance(obj, str):
        return mask_text(obj)
    return obj
