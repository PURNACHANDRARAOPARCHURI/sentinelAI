"""One-time passwords (signup phone verification + step-up payment approval).

Bank-grade rules implemented here:
* the DESTINATION is never chosen by the caller - routes look up the customer's registered, verified
  contact and pass it in; the customer only picks the channel (SMS / e-mail) from masked options.
  (Letting a user type "send the OTP to this number" defeats OTP: a fraudster with stolen credentials
  would simply type his own number.)
* 6 digits from `secrets`, stored only as HMAC-SHA256(key|code) in Redis, 5-minute TTL, 5 attempts
* resend cooldown (30 s) and a send cap (5 per hour per purpose) -> no SMS bombing / brute force by resend
* the code is never written to logs (only masked destination + purpose); in-process fallback if Redis is down
* message text follows bank practice: purpose, amount, masked payee, validity, "never share"
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import time
from dataclasses import dataclass
from typing import Any, Literal

import structlog

from app.adapters.resilience import ServiceUnavailable
from app.config import get_settings
from app.core.contacts import mask_email, mask_phone
from app.services import notify

log = structlog.get_logger()
TTL = 300
MAX_TRIES = 5
COOLDOWN_S = 30
MAX_SENDS_PER_HOUR = 5
Channel = Literal["sms", "email"]
_local: dict[str, tuple[str, float]] = {}  # key -> (value, expires_at) when Redis is unavailable


@dataclass
class SendResult:
    sent: bool
    masked_to: str = ""
    retry_after_s: int = 0
    reason: str = ""


def _hash(key: str, code: str) -> str:
    return hmac.new(get_settings().jwt_secret.encode(), f"{key}:{code}".encode(), hashlib.sha256).hexdigest()


async def _get(a: Any, key: str) -> str | None:
    try:
        v = await a.hot.get(key)
    except ServiceUnavailable:
        v = None
    if v is None and key in _local and _local[key][1] > time.time():
        return _local[key][0]
    return v


async def _set(a: Any, key: str, ttl: int, value: str) -> None:
    try:
        await a.hot.setex(key, ttl, value)
    except ServiceUnavailable:
        _local[key] = (value, time.time() + ttl)


async def _del(a: Any, key: str) -> None:
    try:
        await a.hot.delete(key)
    except ServiceUnavailable:
        pass
    _local.pop(key, None)


def mask(channel: Channel, destination: str) -> str:
    return mask_phone(destination) if channel == "sms" else mask_email(destination)


async def send(a: Any, key: str, channel: Channel, destination: str, purpose: str) -> SendResult:
    """Issue (or re-issue) the OTP for `key` and deliver it to `destination` over `channel`."""
    masked = mask(channel, destination)
    cd = await _get(a, f"otp:cd:{key}")
    if cd:
        left = max(int(float(cd) - time.time()), 1)
        return SendResult(False, masked, left, f"please wait {left}s before requesting a new code")
    raw_n = await _get(a, f"otp:n:{key}")
    n = int(raw_n or 0)
    if n >= MAX_SENDS_PER_HOUR:
        return SendResult(False, masked, 3600, "too many codes requested - try again in an hour")
    code = f"{secrets.randbelow(10**6):06d}"
    await _set(
        a, f"otp:{key}", TTL, json.dumps({"h": _hash(key, code), "tries": 0, "exp": time.time() + TTL})
    )
    await _set(a, f"otp:cd:{key}", COOLDOWN_S, str(time.time() + COOLDOWN_S))
    await _set(a, f"otp:n:{key}", 3600, str(n + 1))
    text = (
        f"SentinelAI Bank: {code} is your OTP to {purpose}. Valid for {TTL // 60} minutes. "
        "Do not share it with anyone - bank staff will never ask for it."
    )
    if channel == "sms":
        ok = await notify.send_sms(destination, text)
    else:
        ok = await notify.send_email(destination, "Your SentinelAI Bank OTP", text)
    log.info("otp_sent", purpose_key=key.split(":")[0], channel=channel, to=masked, delivered=ok)
    if not ok:
        await _del(a, f"otp:cd:{key}")  # delivery failed: allow an immediate retry
        return SendResult(
            False, masked, 0, f"could not deliver the code by {channel} - try the other channel"
        )
    return SendResult(True, masked, COOLDOWN_S)


async def verify(a: Any, key: str, code: str) -> tuple[bool, str]:
    k = f"otp:{key}"
    raw = await _get(a, k)
    if raw is None:
        return False, "OTP expired or not requested - request a new code"
    data = json.loads(raw)
    if data["tries"] >= MAX_TRIES:
        return False, "too many wrong attempts - request a new code"
    if hmac.compare_digest(data["h"], _hash(key, code)):
        await _del(a, k)
        return True, "verified"
    data["tries"] += 1
    await _set(a, k, max(int(data["exp"] - time.time()), 1), json.dumps(data))
    return False, f"incorrect OTP ({MAX_TRIES - data['tries']} attempts left)"


def txn_key(txn_id: str) -> str:
    return f"txn:{txn_id}"


def signup_key(user_id: str) -> str:
    return f"signup:{user_id}"
