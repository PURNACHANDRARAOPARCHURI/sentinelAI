"""Outbound messages: e-mail (SMTP: MailHog locally, Gmail/any SMTP with STARTTLS+auth) and SMS (gateway port).
Best effort, never blocks the caller. Message bodies may contain an OTP - they are never logged."""

from __future__ import annotations

import asyncio
import smtplib
from email.message import EmailMessage
from typing import Any

import structlog
from sqlalchemy import select

from app.config import get_settings
from app.db.models import User

log = structlog.get_logger()


def _send(to: str, subject: str, body: str) -> None:
    s = get_settings()
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = s.smtp_from, to, subject
    msg.set_content(body)
    with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=10) as smtp:
        if s.smtp_starttls:
            smtp.starttls()
        if s.smtp_user and s.smtp_password:
            smtp.login(s.smtp_user, s.smtp_password)
        smtp.send_message(msg)


async def send_email(to: str, subject: str, body: str) -> bool:
    try:
        await asyncio.to_thread(_send, to, subject, body)
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("email_send_failed", error=type(e).__name__)
        return False


async def send_sms(to: str, text: str) -> bool:
    """`to` is E.164. Providers: mailhog (dev inbox), http (any gateway/relay), log (masked, CI)."""
    from app.core.contacts import mask_phone

    s = get_settings()
    try:
        if s.sms_provider == "mailhog":
            await asyncio.to_thread(_send, f"{to.lstrip('+')}@sms.sentinel.local", f"SMS to {to}", text)
        elif s.sms_provider == "http":
            if not s.sms_http_url:
                raise RuntimeError("SMS_HTTP_URL not set")
            import httpx

            async with httpx.AsyncClient(timeout=10) as c:
                r = await c.post(
                    s.sms_http_url,
                    json={"to": to, "text": text},
                    headers={"Authorization": f"Bearer {s.sms_http_token or ''}"},
                )
                r.raise_for_status()
        else:
            log.info("sms_suppressed", to=mask_phone(to), chars=len(text))
        return True
    except Exception as e:  # noqa: BLE001
        log.warning("sms_send_failed", to=mask_phone(to), error=type(e).__name__)
        return False


async def deliver(adapters: Any, emails: list[dict[str, str]]) -> None:
    """Transaction alerts: e-mail + SMS to the customer's registered (verified) mobile, like a bank."""
    if not emails:
        return
    import uuid

    async def q(s: Any) -> dict[str, tuple[str, str | None]]:
        ids = {uuid.UUID(e["user_id"]) for e in emails}
        rows = (await s.execute(select(User).where(User.id.in_(ids)))).scalars()
        return {str(u.id): (u.email, u.phone if u.phone_verified else None) for u in rows}

    try:
        addr = await adapters.db.run(q)
    except Exception:  # noqa: BLE001
        return
    for e in emails:
        if e["user_id"] not in addr:
            continue
        email, phone = addr[e["user_id"]]
        await send_email(email, e["subject"], e["body"])
        if phone:
            await send_sms(phone, f"SentinelAI Bank: {e['subject']}. {e['body']}"[:300])
