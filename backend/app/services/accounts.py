"""Account opening decisions (maker-checker: the customer applies, an ADMIN approves) + beneficiary lookup.

approve -> account created (SB/CA + 10 digits, demo opening balance), profile 'approved', hot profile seeded,
           audit entry, SMS + e-mail with the new account number
reject  -> profile 'rejected' with a reason, audit entry, SMS + e-mail. No account is ever created.
Both lock the application row (SELECT ... FOR UPDATE) so two admins cannot decide the same application twice.
"""

from __future__ import annotations

import secrets
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import select

from app.adapters.resilience import ServiceUnavailable
from app.core.contacts import mask_account, mask_email, mask_phone
from app.core.errors import Problem
from app.core.security import Principal
from app.db.models import Account, CustomerProfile, User
from app.services import notify
from app.services.broadcaster import broadcaster
from app.services.persistence import audit

OPENING_BALANCE = Decimal("100000.00")  # demo funds so the new customer can try payments
PREFIX = {"savings": "SB", "current": "CA"}


async def _new_account_no(s: Any, kind: str) -> str:
    for _ in range(20):
        no = PREFIX.get(kind, "SB") + "".join(secrets.choice("0123456789") for _ in range(10))
        if await s.get(Account, no) is None:
            return no
    raise Problem(503, "Could not allocate an account number, retry")


def application_view(u: User, p: CustomerProfile, full: bool = False) -> dict[str, Any]:
    """What the reviewing admin sees: identity numbers are only ever the last 4 digits."""
    return {
        "user_id": str(u.id),
        "status": p.status,
        "submitted_at": p.submitted_at.isoformat() if p.submitted_at else None,
        "full_name": u.full_name,
        "applicant_role": u.role,  # 'analyst' / 'admin' = an employee opening a personal account
        "email": u.email if full else mask_email(u.email),
        "phone": u.phone if full else mask_phone(u.phone),
        "phone_verified": bool(u.phone_verified),
        "account_type": p.account_type,
        "date_of_birth": p.date_of_birth.isoformat() if p.date_of_birth else None,
        "gender": p.gender,
        "father_name": p.father_name,
        "marital_status": p.marital_status,
        "address": ", ".join(x for x in (p.address_line1, p.address_line2, p.city, p.state, p.pincode) if x),
        "occupation": p.occupation,
        "annual_income": p.annual_income,
        "pan": f"XXXXXX{p.pan_last4}" if p.pan_last4 else None,
        "aadhaar": f"XXXX XXXX {p.aadhaar_last4}" if p.aadhaar_last4 else None,
        "nominee": f"{p.nominee_name} ({p.nominee_relation})" if p.nominee_name else None,
        "reject_reason": p.reject_reason,
        "reviewed_at": p.reviewed_at.isoformat() if p.reviewed_at else None,
    }


async def decide(
    a: Any, admin: Principal, user_id: uuid.UUID, decision: str, reason: str | None
) -> dict[str, Any]:
    if decision == "reject" and not (reason and reason.strip()):
        raise Problem(422, "A reason is required to reject an application", type_="/problems/validation")
    if user_id == admin.user_id:  # conflict of interest: another admin must decide
        raise Problem(403, "You cannot decide your own account application", type_="/problems/rbac")

    async def tx(s: Any) -> tuple[dict[str, Any], tuple[str, str | None, str, str]]:
        p = (
            await s.execute(
                select(CustomerProfile).where(CustomerProfile.user_id == user_id).with_for_update()
            )
        ).scalar_one_or_none()
        u = await s.get(User, user_id)
        if p is None or u is None:
            raise Problem(404, "Application not found")
        if p.status != "pending":
            raise Problem(409, f"Application already {p.status}", type_="/problems/state")
        if not u.phone_verified:
            raise Problem(409, "Applicant has not verified the mobile number yet", type_="/problems/state")
        p.reviewed_by, p.reviewed_at = admin.user_id, datetime.now(UTC)
        account_no = None
        if decision == "approve":
            account_no = await _new_account_no(s, p.account_type)
            s.add(
                Account(
                    account_no=account_no,
                    user_id=u.id,
                    holder_name=u.full_name,
                    balance=OPENING_BALANCE,
                    status="active",
                )
            )
            p.status = "approved"
            subject = "Your account is open"
            text = (
                f"Welcome to SentinelAI Bank, {u.full_name}. Your {p.account_type} account "
                f"{account_no} is now active. Sign in with your mobile number or e-mail to start banking."
            )
        else:
            p.status, p.reject_reason = "rejected", reason.strip()[:300] if reason else None
            subject = "Your account application"
            text = (
                f"Dear {u.full_name}, we could not open your account. Reason: {p.reject_reason}. "
                "Please visit your nearest branch with your KYC documents."
            )
        await s.flush()
        await audit(
            s,
            admin.actor,
            f"application_{decision}d",
            f"user:{u.id}",
            {"account": mask_account(account_no) if account_no else None, "reason": p.reject_reason},
        )
        return (
            {"user_id": str(u.id), "status": p.status, "account_no": account_no},
            (u.email, u.phone if u.phone_verified else None, subject, text),
        )

    try:
        out, (email, phone, subject, text) = await a.db.run(tx)
    except ServiceUnavailable as e:
        raise Problem(
            503, "Cannot decide right now", "database unreachable", type_="/problems/dependency"
        ) from e
    if out["account_no"]:
        try:  # hot profile: the first payment isn't scored as "brand-new account drains the balance"
            await a.hot.hset_many(
                {
                    f"feat:{out['account_no']}": {
                        "balance": float(OPENING_BALANCE),
                        "created_ts": datetime.now(UTC).timestamp(),
                    }
                }
            )
        except ServiceUnavailable:
            pass
    await notify.send_email(email, subject, text)
    if phone:
        await notify.send_sms(phone, f"SentinelAI Bank: {text}"[:300])
    broadcaster.publish("applications", "decided", {"user_id": out["user_id"], "status": out["status"]})
    return out


async def lookup_beneficiary(a: Any, account_no: str) -> dict[str, Any]:
    """Payee check before a payment: the account must exist and be active. Only a MASKED holder name is
    returned (enough for the customer to recognise the payee, not enough to harvest identities)."""

    async def q(s: Any) -> Account | None:
        return await s.get(Account, account_no)

    acc = await a.db.run(q)
    if acc is None:
        return {"exists": False, "account_no": account_no}
    return {
        "exists": True,
        "account_no": account_no,
        "active": acc.status == "active" and not acc.is_blacklisted,
        "status": acc.status,
        "holder": mask_name(acc.holder_name),
    }


def mask_name(name: str | None) -> str:
    """'Asha Customer' -> 'A*** C*******' (first letter of each word)."""
    if not name:
        return ""
    return " ".join(w[0] + "*" * max(len(w) - 1, 1) for w in name.split())
