"""Customer identity (bank rules):

POST /auth/register          e-mail + Indian mobile + password -> account opened, SMS OTP to the mobile
POST /auth/register/verify   OTP -> mobile verified (linked to the account) -> tokens
POST /auth/register/resend   new code (cooldown + hourly cap)
POST /auth/login             e-mail OR mobile number + password; unverified mobiles must verify first
POST /auth/refresh           rotating refresh tokens (reuse of a rotated token revokes the family)
GET  /auth/me                masked profile + the OTP channels the bank may use (registered contacts only)
"""
# NOTE: no `from __future__ import annotations` here - slowapi wraps endpoints and FastAPI
# must resolve the body models at import time.

import secrets
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy import select, update

from app.adapters.registry import Adapters
from app.adapters.resilience import ServiceUnavailable
from app.api.deps import adapters
from app.api.schemas import (
    LoginIn,
    MeOut,
    PersonalApplicationIn,
    RefreshIn,
    RegisterIn,
    ResendIn,
    StaffRegisterIn,
    TokenOut,
    VerificationOut,
    VerifyPhoneIn,
)
from app.core.contacts import InvalidPhone, looks_like_email, mask_email, mask_phone, normalize_phone
from app.core.errors import Problem
from app.core.kyc import identity_hash
from app.core.ratelimit import auth_limiter
from app.core.security import (
    Principal,
    any_user,
    create_access_token,
    create_refresh_token,
    decode,
    hash_password,
    verify_password,
)
from app.db.models import Account, CustomerProfile, RefreshToken, User
from app.services import otp
from app.services.broadcaster import broadcaster
from app.services.persistence import audit

router = APIRouter(prefix="/auth", tags=["auth"])
DEMO_OPENING_BALANCE = Decimal("100000.00")


async def _accounts(s: Any, user_id: uuid.UUID) -> list[str]:
    return [
        a for a in (await s.execute(select(Account.account_no).where(Account.user_id == user_id))).scalars()
    ]


async def _issue(s: Any, u: User) -> TokenOut:
    accts = await _accounts(s, u.id)
    refresh, jti, exp = create_refresh_token(u.id)
    s.add(RefreshToken(jti=jti, user_id=u.id, expires_at=exp))
    return TokenOut(
        access_token=create_access_token(u.id, u.email, u.role, accts),
        refresh_token=refresh,
        role=u.role,
        accounts=accts,
        full_name=u.full_name,
    )


def _db_down(e: ServiceUnavailable) -> Problem:
    return Problem(
        503,
        "Service temporarily unavailable",
        "database unreachable, retry shortly",
        type_="/problems/dependency",
    )


def _account_no() -> str:
    """Savings account: 'SB' + 10 digits (app.core.contacts.ACCOUNT_RE)."""
    return "SB" + "".join(secrets.choice("0123456789") for _ in range(10))


async def _send_signup_otp(a: Adapters, user_id: str, phone: str) -> otp.SendResult:
    return await otp.send(
        a, otp.signup_key(user_id), "sms", phone, "verify your mobile number for SentinelAI Bank"
    )


def _verification(user_id: str, phone: str, r: otp.SendResult, msg: str) -> VerificationOut:
    return VerificationOut(
        challenge_id=user_id,
        sent_to=mask_phone(phone),
        retry_after_s=r.retry_after_s,
        message=r.reason or msg,
    )


@router.post("/register", response_model=VerificationOut, status_code=202)
@auth_limiter.limit("5/minute")
async def register(request: Request, body: RegisterIn, a: Adapters = Depends(adapters)) -> VerificationOut:
    """Account-opening application. Creates the login (mobile must be verified by OTP) and a PENDING KYC
    application; the bank account is opened only when an admin approves it."""
    email = body.email.lower()
    pan_h, aad_h = identity_hash("pan", body.pan), identity_hash("aadhaar", body.aadhaar)

    async def tx(s: Any) -> str:
        # one generic message: do not reveal WHICH identifier exists (account enumeration)
        dup_user = (
            await s.execute(select(User.id).where((User.email == email) | (User.phone == body.phone)))
        ).first()
        dup_kyc = (
            await s.execute(
                select(CustomerProfile.user_id).where(
                    (CustomerProfile.pan_hash == pan_h) | (CustomerProfile.aadhaar_hash == aad_h)
                )
            )
        ).first()
        if dup_user or dup_kyc:
            raise Problem(
                409,
                "Already registered",
                "an application or account already exists for these details - sign in or visit a branch",
                type_="/problems/conflict",
            )
        u = User(
            id=uuid.uuid4(),
            email=email,
            phone=body.phone,
            phone_verified=False,
            email_verified=False,
            password_hash=hash_password(body.password),
            full_name=body.full_name,
            role="customer",
        )
        s.add(u)
        await s.flush()  # user row before the profile that references it
        s.add(
            CustomerProfile(
                user_id=u.id,
                status="pending",
                account_type=body.account_type,
                date_of_birth=body.date_of_birth,
                gender=body.gender,
                father_name=body.father_name,
                marital_status=body.marital_status,
                address_line1=body.address_line1,
                address_line2=body.address_line2,
                city=body.city,
                state=body.state,
                pincode=body.pincode,
                occupation=body.occupation,
                annual_income=body.annual_income,
                pan_last4=body.pan[-4:],
                pan_hash=pan_h,
                aadhaar_last4=body.aadhaar[-4:],
                aadhaar_hash=aad_h,
                nominee_name=body.nominee_name,
                nominee_relation=body.nominee_relation,
            )
        )
        await s.flush()
        await audit(
            s,
            f"customer:{u.id}",
            "application_submitted",
            f"user:{u.id}",
            {"account_type": body.account_type},
        )
        return str(u.id)

    try:
        user_id = await a.db.run(tx)
    except ServiceUnavailable as e:
        raise _db_down(e) from e
    r = await _send_signup_otp(a, user_id, body.phone)
    return _verification(
        user_id, body.phone, r, "Enter the 6-digit code sent to your mobile to submit your application"
    )


@router.post("/staff/register", response_model=VerificationOut, status_code=202)
@auth_limiter.limit("3/minute")
async def staff_register(
    request: Request, body: StaffRegisterIn, a: Adapters = Depends(adapters)
) -> VerificationOut:
    """Request bank-staff access. The login is created PENDING; the mobile is verified by OTP and the request
    then goes to existing admins. Nobody can grant themselves staff or admin rights."""
    email = body.email.lower()

    async def tx(s: Any) -> str:
        dup = (
            await s.execute(
                select(User.id).where(
                    (User.email == email)
                    | (User.phone == body.phone)
                    | (User.employee_id == body.employee_id)
                )
            )
        ).first()
        if dup:
            raise Problem(
                409, "Already registered", "a login exists for these details", type_="/problems/conflict"
            )
        u = User(
            id=uuid.uuid4(),
            email=email,
            phone=body.phone,
            phone_verified=False,
            email_verified=False,
            password_hash=hash_password(body.password),
            full_name=body.full_name,
            role=body.requested_role,
            requested_role=body.requested_role,
            employee_id=body.employee_id,
            approval_status="pending",
            approval_note=body.justification,
        )
        s.add(u)
        await s.flush()
        await audit(
            s,
            f"staff_request:{u.id}",
            "staff_access_requested",
            f"user:{u.id}",
            {"role": body.requested_role, "employee_id": body.employee_id},
        )
        return str(u.id)

    try:
        user_id = await a.db.run(tx)
    except ServiceUnavailable as e:
        raise _db_down(e) from e
    r = await _send_signup_otp(a, user_id, body.phone)
    return _verification(user_id, body.phone, r, "Verify your mobile to send the request to an administrator")


async def _pending_user(a: Adapters, challenge_id: uuid.UUID) -> User:
    async def q(s: Any) -> User | None:
        return await s.get(User, challenge_id)

    try:
        u = await a.db.run(q)
    except ServiceUnavailable as e:
        raise _db_down(e) from e
    if u is None or not u.phone or u.phone_verified:
        raise Problem(
            400, "Nothing to verify", "this mobile number is already verified", type_="/problems/otp"
        )
    return u


@router.post("/register/verify", response_model=TokenOut)
@auth_limiter.limit("10/minute")
async def verify_phone(request: Request, body: VerifyPhoneIn, a: Adapters = Depends(adapters)) -> TokenOut:
    u = await _pending_user(a, body.challenge_id)
    ok, msg = await otp.verify(a, otp.signup_key(str(u.id)), body.otp)
    if not ok:
        raise Problem(400, "OTP verification failed", msg, type_="/problems/otp")

    if u.approval_status != "approved":  # staff request: verify the mobile, then wait for an admin

        async def mark(s: Any) -> None:
            uu = await s.get(User, u.id)
            uu.phone_verified = True
            await audit(s, f"{uu.role}:{uu.id}", "phone_verified", f"user:{uu.id}", {"staff_request": True})

        await a.db.run(mark)
        broadcaster.publish(
            "applications",
            "staff_request",
            {
                "user_id": str(u.id),
                "name": u.full_name,
                "role": u.requested_role,
                "employee_id": u.employee_id,
            },
        )
        raise Problem(
            403,
            "Request submitted",
            "your mobile is verified - an administrator must approve your staff access before you can sign in",
            type_="/problems/pending-approval",
        )

    async def tx(s: Any) -> tuple[TokenOut, str | None]:
        uu = await s.get(User, u.id)
        uu.phone_verified = True
        await audit(
            s, f"customer:{uu.id}", "phone_verified", f"user:{uu.id}", {"phone": mask_phone(uu.phone)}
        )
        prof = await s.get(CustomerProfile, uu.id)
        return await _issue(s, uu), (prof.account_type if prof and prof.status == "pending" else None)

    try:
        out, pending_type = await a.db.run(tx)
    except ServiceUnavailable as e:
        raise _db_down(e) from e
    if pending_type:  # verified application -> admins' queue (live alert, masked)
        broadcaster.publish(
            "applications",
            "application",
            {
                "user_id": str(u.id),
                "name": u.full_name,
                "account_type": pending_type,
                "phone": mask_phone(u.phone),
            },
        )
    return out


@router.post("/register/resend", response_model=VerificationOut)
@auth_limiter.limit("5/minute")
async def resend_phone_otp(
    request: Request, body: ResendIn, a: Adapters = Depends(adapters)
) -> VerificationOut:
    u = await _pending_user(a, body.challenge_id)
    assert u.phone is not None
    r = await _send_signup_otp(a, str(u.id), u.phone)
    return _verification(str(u.id), u.phone, r, "A new code was sent")


@router.post("/login", response_model=TokenOut)
@auth_limiter.limit("10/minute")
async def login(request: Request, body: LoginIn, a: Adapters = Depends(adapters)) -> TokenOut:
    ident = body.login_id
    via = "email" if looks_like_email(ident) else "phone"
    if via == "email":
        cond = User.email == ident.lower()
    else:
        try:
            cond = User.phone == normalize_phone(ident)
        except InvalidPhone:
            raise Problem(401, "Invalid credentials", type_="/problems/auth") from None

    async def tx(s: Any) -> TokenOut | User:
        u = (await s.execute(select(User).where(cond))).scalar_one_or_none()
        if u is None or not u.is_active or not verify_password(body.password, u.password_hash):
            raise Problem(401, "Invalid credentials", type_="/problems/auth")
        if u.phone and not u.phone_verified:
            return u  # password was right but the mobile is not verified yet -> OTP step
        if u.approval_status == "pending":
            raise Problem(
                403,
                "Awaiting approval",
                "an administrator has not approved this staff account yet",
                type_="/problems/pending-approval",
            )
        if u.approval_status == "rejected":
            raise Problem(403, "Access not approved", u.approval_note, type_="/problems/rejected")
        await audit(s, f"{u.role}:{u.id}", "login", f"user:{u.id}", {"via": via})
        return await _issue(s, u)

    try:
        res = await a.db.run(tx)
    except ServiceUnavailable as e:
        raise _db_down(e) from e
    if isinstance(res, User):
        assert res.phone is not None
        r = await _send_signup_otp(a, str(res.id), res.phone)
        raise Problem(
            403,
            "Mobile number not verified",
            f"enter the code sent to {mask_phone(res.phone)}",
            type_="/problems/verification",
            challenge_id=str(res.id),
            sent_to=mask_phone(res.phone),
            retry_after_s=r.retry_after_s,
        )
    return res


@router.get("/me", response_model=MeOut)
async def me(p: Principal = Depends(any_user), a: Adapters = Depends(adapters)) -> MeOut:
    async def q(s: Any) -> User | None:
        return await s.get(User, p.user_id)

    u = await a.db.run(q)
    if u is None:
        raise Problem(404, "User not found")
    channels = []
    if u.phone and u.phone_verified:
        channels.append({"channel": "sms", "label": f"SMS to {mask_phone(u.phone)}"})
    if u.email:
        channels.append({"channel": "email", "label": f"E-mail to {mask_email(u.email)}"})

    async def qp(s: Any) -> CustomerProfile | None:
        return await s.get(CustomerProfile, p.user_id)

    prof = await a.db.run(qp)  # any role: staff can hold a personal account too
    accounts = await a.db.run(lambda s: _accounts(s, u.id))
    application = (
        {
            "status": prof.status,
            "account_type": prof.account_type,
            "submitted_at": prof.submitted_at.isoformat() if prof.submitted_at else None,
            "reject_reason": prof.reject_reason,
        }
        if prof
        else None
    )
    return MeOut(
        application=application,
        full_name=u.full_name,
        role=u.role,
        email_masked=mask_email(u.email),
        phone_masked=mask_phone(u.phone),
        phone_verified=bool(u.phone_verified),
        accounts=accounts,  # live from the DB: an approval shows up without logging in again
        otp_channels=channels,
    )


@router.post("/refresh", response_model=TokenOut)
@auth_limiter.limit("30/minute")
async def refresh(request: Request, body: RefreshIn, a: Adapters = Depends(adapters)) -> TokenOut:
    data = decode(body.refresh_token, "refresh")

    async def tx(s: Any) -> TokenOut:
        rt = await s.get(RefreshToken, data["jti"])
        if rt is None or rt.revoked:
            if rt is not None:  # reuse of a rotated token => revoke the whole family
                await s.execute(
                    update(RefreshToken).where(RefreshToken.user_id == rt.user_id).values(revoked=True)
                )
            raise Problem(401, "Refresh token revoked", type_="/problems/auth")
        rt.revoked = True
        u = await s.get(User, uuid.UUID(data["sub"]))
        if u is None or not u.is_active:
            raise Problem(401, "User disabled", type_="/problems/auth")
        return await _issue(s, u)

    try:
        return await a.db.run(tx)
    except ServiceUnavailable as e:
        raise _db_down(e) from e


@router.post("/me/account-application", status_code=202)
@auth_limiter.limit("5/minute")
async def apply_personal_account(
    request: Request,
    body: PersonalApplicationIn,
    p: Principal = Depends(any_user),
    a: Adapters = Depends(adapters),
) -> dict[str, Any]:
    """Signed-in users without an account (e.g. bank staff) apply for a personal account. Name, e-mail and
    the verified mobile come from the login. Another admin approves it (never the applicant)."""
    pan_h, aad_h = identity_hash("pan", body.pan), identity_hash("aadhaar", body.aadhaar)

    async def tx(s: Any) -> tuple[str, str, str]:
        u = await s.get(User, p.user_id)
        if u is None:
            raise Problem(404, "User not found")
        if not (u.phone and u.phone_verified):
            raise Problem(409, "Verify your mobile number first", type_="/problems/verification")
        if await _accounts(s, u.id):
            raise Problem(409, "You already have an account", type_="/problems/conflict")
        prof = await s.get(CustomerProfile, u.id)
        if prof is not None and prof.status in ("pending", "approved"):
            raise Problem(409, f"An application is already {prof.status}", type_="/problems/conflict")
        dup = (
            await s.execute(
                select(CustomerProfile.user_id).where(
                    ((CustomerProfile.pan_hash == pan_h) | (CustomerProfile.aadhaar_hash == aad_h))
                    & (CustomerProfile.user_id != u.id)
                )
            )
        ).first()
        if dup:
            raise Problem(
                409,
                "Already registered",
                "these KYC details belong to another customer",
                type_="/problems/conflict",
            )
        fields = {
            "status": "pending",
            "account_type": body.account_type,
            "date_of_birth": body.date_of_birth,
            "gender": body.gender,
            "father_name": body.father_name,
            "marital_status": body.marital_status,
            "address_line1": body.address_line1,
            "address_line2": body.address_line2,
            "city": body.city,
            "state": body.state,
            "pincode": body.pincode,
            "occupation": body.occupation,
            "annual_income": body.annual_income,
            "pan_last4": body.pan[-4:],
            "pan_hash": pan_h,
            "aadhaar_last4": body.aadhaar[-4:],
            "aadhaar_hash": aad_h,
            "nominee_name": body.nominee_name,
            "nominee_relation": body.nominee_relation,
            "reject_reason": None,
            "reviewed_by": None,
            "reviewed_at": None,
            "submitted_at": datetime.now(UTC),
        }
        if prof is None:
            s.add(CustomerProfile(user_id=u.id, **fields))
        else:  # re-application after a rejection
            for k, v in fields.items():
                setattr(prof, k, v)
        await s.flush()
        await audit(
            s,
            p.actor,
            "application_submitted",
            f"user:{u.id}",
            {"account_type": body.account_type, "staff": u.role != "customer"},
        )
        return str(u.id), u.full_name, mask_phone(u.phone)

    try:
        user_id, name, phone = await a.db.run(tx)
    except ServiceUnavailable as e:
        raise _db_down(e) from e
    broadcaster.publish(
        "applications",
        "application",
        {"user_id": user_id, "name": name, "account_type": body.account_type, "phone": phone},
    )
    return {"status": "pending", "message": "Application submitted. Another administrator will review it."}
