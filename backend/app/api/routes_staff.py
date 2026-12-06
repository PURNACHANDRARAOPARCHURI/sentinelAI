"""Bank-staff console APIs (analyst / admin only).

GET  /v1/monitor/transactions          latest payments across all customers (filters) - initial page load
GET  /v1/monitor/stream                live feed: every decision as it is made (SSE topic "txns")
POST /v1/assistant/query               internal assistant: thorough customer lookup (read-only, audited)
GET  /v1/applications                  account-opening applications (admin)
POST /v1/applications/{id}/decision    approve -> account created / reject with reason (admin, audited)
GET  /v1/applications/stream           live alert when a verified application arrives (admin)
"""
# NOTE: no `from __future__ import annotations` - slowapi wraps endpoints (body models resolved at import).

import json
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from pydantic import BaseModel, Field
from sqlalchemy import select
from sse_starlette.sse import EventSourceResponse

from app.adapters.registry import Adapters
from app.adapters.resilience import ServiceUnavailable
from app.api.deps import adapters
from app.api.schemas import ApplicationDecisionIn
from app.core.contacts import mask_phone
from app.core.errors import Problem
from app.core.ratelimit import auth_limiter
from app.core.security import Principal, admin_only, analyst_or_admin
from app.db.models import CustomerProfile, Transaction, User
from app.services import accounts, assistant, notify
from app.services.accounts import application_view
from app.services.broadcaster import broadcaster
from app.services.persistence import audit

router = APIRouter(tags=["staff"])


class AssistantIn(BaseModel):
    message: str = Field(min_length=2, max_length=500)
    # default OFF: the deterministic summary is exact; the on-prem model is tuned for payment explanations,
    # not customer summaries (it paraphrased wrongly and took ~2 min on CPU in testing)
    use_llm: bool = False


@router.get("/v1/monitor/transactions")
async def monitor_transactions(
    account: str | None = Query(default=None, pattern=r"^[A-Z]{2}\d{10}$"),
    decision: str | None = Query(default=None, pattern=r"^(APPROVE|STEP_UP|REVIEW)$"),
    min_score: float = Query(default=0.0, ge=0, le=1),
    hours: int = Query(default=24, ge=1, le=24 * 30),
    limit: int = Query(default=100, ge=1, le=500),
    _: Principal = Depends(analyst_or_admin),
    a: Adapters = Depends(adapters),
) -> dict[str, Any]:
    since = datetime.now(UTC) - timedelta(hours=hours)

    async def q(s: Any) -> list[dict[str, Any]]:
        stmt = select(Transaction).where(Transaction.ts >= since, Transaction.final_score >= min_score)
        if account:
            stmt = stmt.where((Transaction.sender_acct == account) | (Transaction.receiver_acct == account))
        if decision:
            stmt = stmt.where(Transaction.decision == decision)
        rows = (await s.execute(stmt.order_by(Transaction.ts.desc()).limit(limit))).scalars()
        return [
            {
                "txn_id": str(t.id),
                "ts": t.ts.isoformat(),
                "sender": t.sender_acct,
                "receiver": t.receiver_acct,
                "amount": float(t.amount),
                "type": t.type,
                "decision": t.decision,
                "score": round(t.final_score, 4),
                "status": t.status,
            }
            for t in rows
        ]

    try:
        return {"items": await a.db.run(q)}
    except ServiceUnavailable as e:
        raise Problem(503, "Monitor unavailable", "database unreachable", type_="/problems/dependency") from e


@router.get("/v1/monitor/stream")
async def monitor_stream(request: Request, _: Principal = Depends(analyst_or_admin)) -> EventSourceResponse:
    async def gen():
        async for msg in broadcaster.subscribe("txns"):
            if await request.is_disconnected():
                return
            yield {"event": msg["event"], "data": json.dumps(msg["data"])}

    return EventSourceResponse(gen(), ping=15)


@router.post("/v1/assistant/query")
@auth_limiter.limit("30/minute")
async def assistant_query(
    request: Request,
    body: AssistantIn,
    p: Principal = Depends(analyst_or_admin),
    a: Adapters = Depends(adapters),
) -> dict[str, Any]:
    chain = getattr(request.app.state, "llm_chain", [])
    try:
        return await assistant.answer(a, chain, p, body.message, use_llm=body.use_llm)
    except ServiceUnavailable as e:
        raise Problem(
            503, "Assistant unavailable", "database unreachable", type_="/problems/dependency"
        ) from e


# ------------------------------------------------------------------ account opening (admin approval)
@router.get("/v1/applications")
async def list_applications(
    status: str = Query(default="pending", pattern=r"^(pending|approved|rejected|all)$"),
    _: Principal = Depends(admin_only),
    a: Adapters = Depends(adapters),
) -> dict[str, Any]:
    async def q(s: Any) -> list[dict[str, Any]]:
        stmt = select(CustomerProfile, User).join(User, User.id == CustomerProfile.user_id)
        if status != "all":
            stmt = stmt.where(CustomerProfile.status == status)
        rows = (await s.execute(stmt.order_by(CustomerProfile.submitted_at.desc()).limit(200))).all()
        return [application_view(u, p) for p, u in rows]

    return {"items": await a.db.run(q)}


@router.post("/v1/applications/{user_id}/decision")
@auth_limiter.limit("60/minute")
async def decide_application(
    request: Request,
    user_id: uuid.UUID,
    body: ApplicationDecisionIn,
    p: Principal = Depends(admin_only),
    a: Adapters = Depends(adapters),
) -> dict[str, Any]:
    return await accounts.decide(a, p, user_id, body.decision, body.reason)


@router.get("/v1/applications/stream")
async def applications_stream(request: Request, _: Principal = Depends(admin_only)) -> EventSourceResponse:
    async def gen():
        async for msg in broadcaster.subscribe("applications"):
            if await request.is_disconnected():
                return
            yield {"event": msg["event"], "data": json.dumps(msg["data"])}

    return EventSourceResponse(gen(), ping=15)


# ------------------------------------------------------------------ staff onboarding (admin approval)
@router.get("/v1/staff-requests")
async def list_staff_requests(
    status: str = Query(default="pending", pattern=r"^(pending|approved|rejected|all)$"),
    _: Principal = Depends(admin_only),
    a: Adapters = Depends(adapters),
) -> dict[str, Any]:
    async def q(s: Any) -> list[dict[str, Any]]:
        stmt = select(User).where(User.requested_role.is_not(None))
        if status != "all":
            stmt = stmt.where(User.approval_status == status)
        rows = (await s.execute(stmt.order_by(User.created_at.desc()).limit(200))).scalars()
        return [
            {
                "user_id": str(u.id),
                "full_name": u.full_name,
                "employee_id": u.employee_id,
                "email": u.email,
                "phone": mask_phone(u.phone),
                "phone_verified": bool(u.phone_verified),
                "requested_role": u.requested_role,
                "status": u.approval_status,
                "note": u.approval_note,
                "requested_at": u.created_at.isoformat() if u.created_at else None,
            }
            for u in rows
        ]

    return {"items": await a.db.run(q)}


@router.post("/v1/staff-requests/{user_id}/decision")
@auth_limiter.limit("60/minute")
async def decide_staff_request(
    request: Request,
    user_id: uuid.UUID,
    body: ApplicationDecisionIn,
    p: Principal = Depends(admin_only),
    a: Adapters = Depends(adapters),
) -> dict[str, Any]:
    if user_id == p.user_id:
        raise Problem(403, "You cannot approve your own access", type_="/problems/rbac")
    if body.decision == "reject" and not (body.reason and body.reason.strip()):
        raise Problem(422, "A reason is required to reject a request", type_="/problems/validation")

    async def tx(s: Any) -> tuple[str, str, str | None, str]:
        u = (await s.execute(select(User).where(User.id == user_id).with_for_update())).scalar_one_or_none()
        if u is None or not u.requested_role:
            raise Problem(404, "Request not found")
        if u.approval_status != "pending":
            raise Problem(409, f"Request already {u.approval_status}", type_="/problems/state")
        if not u.phone_verified:
            raise Problem(409, "Requester has not verified the mobile number yet", type_="/problems/state")
        if body.decision == "approve":
            u.approval_status, u.role = "approved", u.requested_role
            u.approval_note = f"approved by {p.email}"
            msg = f"Your {u.requested_role} access to the SentinelAI staff console is approved. Sign in with your work e-mail or mobile."
        else:
            u.approval_status, u.approval_note = "rejected", (body.reason or "").strip()[:300]
            msg = f"Your staff access request was not approved. Reason: {u.approval_note}"
        await audit(
            s,
            p.actor,
            f"staff_access_{body.decision}d",
            f"user:{u.id}",
            {"role": u.requested_role, "employee_id": u.employee_id},
        )
        return u.approval_status, u.email, u.phone if u.phone_verified else None, msg

    status, email, phone, msg = await a.db.run(tx)
    await notify.send_email(email, "SentinelAI staff access", msg)
    if phone:
        await notify.send_sms(phone, f"SentinelAI Bank: {msg}"[:300])
    broadcaster.publish("applications", "decided", {"user_id": str(user_id), "status": status})
    return {"user_id": str(user_id), "status": status}
