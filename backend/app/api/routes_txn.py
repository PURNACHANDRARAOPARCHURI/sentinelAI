"""/v1/transactions/*"""
# NOTE: no `from __future__ import annotations` here - slowapi wraps endpoints and FastAPI
# must resolve the body models at import time.

import json
import time
import uuid
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import desc, select, text
from sse_starlette.sse import EventSourceResponse

from app.adapters.registry import Adapters
from app.adapters.resilience import ServiceUnavailable
from app.api.deps import adapters, pipeline
from app.api.schemas import CheckIn, CheckOut, OtpIn, OtpSendIn
from app.core.contacts import (
    ACCOUNT_HELP,
    ACCOUNT_RE,
    InvalidPhone,
    looks_like_email,
    normalize_phone,
)
from app.core.errors import Problem
from app.core.pii import mask_account
from app.core.ratelimit import auth_limiter, txn_limiter
from app.core.security import Principal, analyst_or_admin, any_user
from app.db.models import (
    Account,
    AccountGraphFeatures,
    AgentOutput,
    Explanation,
    GraphEdge,
    Notification,
    Prediction,
    Transaction,
    User,
)
from app.services import otp, outbox
from app.services.accounts import lookup_beneficiary
from app.services.broadcaster import broadcaster
from app.services.pipeline import CheckInput
from app.services.recent import recent

router = APIRouter(prefix="/v1/transactions", tags=["transactions"])


def _uuid(v: str) -> uuid.UUID:
    try:
        return uuid.UUID(v)
    except ValueError as e:
        raise Problem(404, "Transaction not found") from e


def _authorize_view(p: Principal, created_by: str | None, sender: str) -> None:
    if p.role in ("analyst", "admin"):
        return
    if created_by != str(p.user_id) and sender not in p.accounts:
        raise Problem(404, "Transaction not found")  # don't leak existence


def _mask_for(p: Principal, acct: str) -> str:
    return acct if p.role in ("analyst", "admin") or acct in p.accounts else mask_account(acct)


def _staff(p: Principal) -> bool:
    return p.role in ("analyst", "admin")


def customer_view(r: dict[str, Any]) -> dict[str, Any]:
    """What a CUSTOMER may see about a decision: the outcome and plain-language reasons, never the model
    internals. Scores, the score breakdown, SHAP contributions, agent outputs and per-stage timings let a
    caller probe the model (score-guided evasion / model extraction), so they stay with bank staff."""
    out = dict(r)
    out["final_score"] = None
    out["breakdown"] = None
    out["path"] = None
    out["shap_top"] = [{"label": s.get("label")} for s in (r.get("shap_top") or []) if s.get("label")]
    out["agents"] = []
    out["rules"] = [{"action": h.get("action"), "reason": h.get("reason")} for h in (r.get("rules") or [])]
    total = (r.get("latency_ms") or {}).get("total")
    out["latency_ms"] = {"total": total} if total is not None else {}
    return out


_payee_cache: dict[str, tuple[float, dict[str, Any]]] = {}


async def lookup_cached(a: Any, account_no: str) -> dict[str, Any]:
    """Existing+active accounts are cached for 5 min (fast, survives a short DB blip); misses always re-check."""
    hit = _payee_cache.get(account_no)
    if hit and hit[0] > time.time():
        return hit[1]
    res = await lookup_beneficiary(a, account_no)
    if res["exists"] and res["active"]:
        if len(_payee_cache) > 50_000:
            _payee_cache.clear()
        _payee_cache[account_no] = (time.time() + 300, res)
    return res


@router.get("/beneficiary/{account_no}")
@txn_limiter.limit("60/minute")
async def beneficiary(
    request: Request,
    account_no: str,
    p: Principal = Depends(any_user),
    a: Adapters = Depends(adapters),
) -> dict[str, Any]:
    """Verify a payee before paying: exists? active? masked holder name. Rate-limited (no enumeration)."""
    if not ACCOUNT_RE.match(account_no):
        raise Problem(422, "Invalid account number", ACCOUNT_HELP, type_="/problems/validation")
    try:
        return await lookup_cached(a, account_no)
    except ServiceUnavailable as e:
        raise Problem(503, "Cannot verify the beneficiary right now", type_="/problems/dependency") from e


@router.post("/check", response_model=CheckOut)
@txn_limiter.limit("30/minute")
async def check(
    request: Request, body: CheckIn, p: Principal = Depends(any_user), pipe: Any = Depends(pipeline)
) -> dict[str, Any]:
    if not p.can_debit(body.sender_acct):
        raise Problem(403, "Sender account does not belong to you", type_="/problems/rbac")
    a = request.app.state.adapters
    try:
        payee = await lookup_cached(a, body.receiver_acct)
    except ServiceUnavailable as e:  # payee validation fails CLOSED: never send to an unverified account
        raise Problem(
            503, "Cannot verify the beneficiary right now", "retry shortly", type_="/problems/dependency"
        ) from e
    if not payee["exists"]:
        raise Problem(
            422,
            "Beneficiary account not found",
            f"no account {body.receiver_acct} exists - check the 12-character account number",
            type_="/problems/beneficiary",
        )
    if not payee["active"]:
        raise Problem(422, "Beneficiary account cannot receive payments", type_="/problems/beneficiary")
    t0 = getattr(request.state, "t0", time.perf_counter())
    result = await pipe.check(
        CheckInput(
            amount=body.amount,
            type=body.type,
            sender=body.sender_acct,
            receiver=body.receiver_acct,
            location=body.location,
            device_id=body.device_id,
            client_txn_id=str(body.client_txn_id) if body.client_txn_id else None,
        ),
        p,
        t0,
    )
    return result if _staff(p) else customer_view(result)


@router.get("")
async def list_transactions(
    p: Principal = Depends(any_user),
    a: Adapters = Depends(adapters),
    decision: str | None = Query(None, pattern="^(APPROVE|STEP_UP|REVIEW)$"),
    limit: int = Query(50, ge=1, le=200),
    before: datetime | None = None,
) -> dict[str, Any]:
    async def q(s: Any) -> list[dict[str, Any]]:
        stmt = select(Transaction).order_by(desc(Transaction.ts)).limit(limit)
        if p.role == "customer":
            stmt = stmt.where(
                (Transaction.created_by == p.user_id) | Transaction.sender_acct.in_(p.accounts or [""])
            )
        if decision:
            stmt = stmt.where(Transaction.decision == decision)
        if before:
            stmt = stmt.where(Transaction.ts < before)
        return [
            {
                "txn_id": str(t.id),
                "ts": t.ts.isoformat(),
                "amount": float(t.amount),
                "type": t.type,
                "sender_acct": _mask_for(p, t.sender_acct),
                "receiver_acct": _mask_for(p, t.receiver_acct),
                "decision": t.decision,
                "final_score": t.final_score if _staff(p) else None,
                "status": t.status,
            }
            for t in (await s.execute(stmt)).scalars()
        ]

    try:
        return {"items": await a.db.run(q), "source": "neon"}
    except ServiceUnavailable:
        items = [
            r for r in recent.latest(limit) if p.role != "customer" or r.get("created_by") == str(p.user_id)
        ]
        return {
            "items": [
                {
                    "txn_id": r["txn_id"],
                    "ts": r["ts"],
                    "amount": r["transaction"]["amount"],
                    "type": r["transaction"]["type"],
                    "decision": r["decision"],
                    "final_score": r["final_score"] if _staff(p) else None,
                    "status": r["status"],
                    "sender_acct": _mask_for(p, r["transaction"]["sender_acct"]),
                    "receiver_acct": _mask_for(p, r["transaction"]["receiver_acct"]),
                }
                for r in items
            ],
            "source": "cache",
            "degraded": ["neon"],
        }


async def load_detail(a: Adapters, txn_id: str) -> dict[str, Any] | None:
    tid = _uuid(txn_id)

    async def q(s: Any) -> dict[str, Any] | None:
        t = await s.get(Transaction, tid)
        if t is None:
            return None
        pred = (await s.execute(select(Prediction).where(Prediction.txn_id == tid))).scalar_one_or_none()
        agents = (await s.execute(select(AgentOutput).where(AgentOutput.txn_id == tid))).scalars().all()
        ex = await s.get(Explanation, tid)
        return {
            "txn_id": str(t.id),
            "ts": t.ts.isoformat(),
            "decision": t.decision,
            "final_score": t.final_score,
            "status": t.status,
            "failure_reason": t.failure_reason,
            "latency_ms": t.latency_ms,
            "created_by": str(t.created_by) if t.created_by else None,
            "transaction": {
                "amount": float(t.amount),
                "type": t.type,
                "sender_acct": t.sender_acct,
                "receiver_acct": t.receiver_acct,
                "location": t.location,
                "device_id": t.device_id,
            },
            "breakdown": pred.breakdown if pred else {},
            "shap_top": pred.shap_top if pred else [],
            "degraded": pred.degraded if pred else [],
            "path": pred.path if pred else None,
            "model_version": pred.model_version if pred else None,
            "agents": [
                {
                    "agent": x.agent,
                    "score": x.score,
                    "confidence": x.confidence,
                    "reason": x.reason,
                    "evidence": x.evidence,
                    "duration_ms": x.duration_ms,
                    "timed_out": x.timed_out,
                }
                for x in agents
            ],
            "explanation": {"text": ex.text, "source": ex.source} if ex else None,
        }

    return await a.db.run(q)


@router.get("/{txn_id}")
async def get_transaction(
    txn_id: str, p: Principal = Depends(any_user), a: Adapters = Depends(adapters)
) -> dict[str, Any]:
    cached = recent.get(txn_id)
    try:
        row = await load_detail(a, txn_id)
    except ServiceUnavailable:
        row = None
    if row is None and cached is None:
        raise Problem(404, "Transaction not found")
    data = {**(cached or {}), **({k: v for k, v in row.items() if v not in (None, [], {})} if row else {})}
    if row is None:
        data["persisted"] = False
    _authorize_view(p, data.get("created_by"), data["transaction"]["sender_acct"])
    tx = data["transaction"]
    data["transaction"] = {
        **tx,
        "sender_acct": _mask_for(p, tx["sender_acct"]),
        "receiver_acct": _mask_for(p, tx["receiver_acct"]),
    }
    return data if _staff(p) else customer_view(data)


@router.get("/{txn_id}/network")
async def network(
    txn_id: str, p: Principal = Depends(analyst_or_admin), a: Adapters = Depends(adapters)
) -> dict[str, Any]:
    """Cytoscape elements: sender, receiver and their 2-hop neighbourhood from graph_edges.
    Staff only: the graph carries other customers' accounts and mule scores."""
    base = await get_transaction(txn_id, p, a)
    cached = recent.get(txn_id)
    raw = (cached or {}).get("transaction") or (await load_detail(a, txn_id) or {}).get("transaction")
    if not raw:
        raise Problem(404, "Transaction not found")
    sender, receiver = raw["sender_acct"], raw["receiver_acct"]

    async def q(s: Any) -> dict[str, Any]:
        hop_sql = text("""
            WITH RECURSIVE hop(acct, depth) AS (
                SELECT :a, 0 UNION SELECT :b, 0
                UNION
                SELECT CASE WHEN e.src_acct = h.acct THEN e.dst_acct ELSE e.src_acct END, h.depth + 1
                FROM graph_edges e JOIN hop h ON (e.src_acct = h.acct OR e.dst_acct = h.acct)
                WHERE h.depth < 2
            )
            SELECT acct, MIN(depth) AS depth FROM hop GROUP BY acct LIMIT 150
        """)
        nodes = {r.acct: r.depth for r in (await s.execute(hop_sql, {"a": sender, "b": receiver}))}
        ids = list(nodes)
        edges = (
            (
                await s.execute(
                    select(GraphEdge)
                    .where(GraphEdge.src_acct.in_(ids), GraphEdge.dst_acct.in_(ids))
                    .limit(400)
                )
            )
            .scalars()
            .all()
        )
        gf = {
            g.account_no: g
            for g in (
                await s.execute(select(AccountGraphFeatures).where(AccountGraphFeatures.account_no.in_(ids)))
            ).scalars()
        }
        bl = set(
            (
                await s.execute(
                    select(Account.account_no).where(
                        Account.account_no.in_(ids), Account.is_blacklisted.is_(True)
                    )
                )
            ).scalars()
        )
        return {"nodes": nodes, "edges": edges, "gf": gf, "bl": bl}

    try:
        r = await a.db.run(q)
    except ServiceUnavailable as e:
        raise Problem(503, "Graph unavailable", "database unreachable", type_="/problems/dependency") from e
    elements: list[dict[str, Any]] = []
    for acct, depth in r["nodes"].items():
        g = r["gf"].get(acct)
        mule = g.mule_score if g else 0.0
        role = "sender" if acct == sender else "receiver" if acct == receiver else "neighbor"
        elements.append(
            {
                "data": {
                    "id": acct,
                    "label": _mask_for(p, acct),
                    "role": role,
                    "depth": depth,
                    "mule_score": round(mule, 3),
                    "blacklisted": acct in r["bl"],
                    "flagged": acct in r["bl"] or mule >= 0.6,
                }
            }
        )
    for edge in r["edges"]:
        elements.append(
            {
                "data": {
                    "id": f"{edge.src_acct}->{edge.dst_acct}",
                    "source": edge.src_acct,
                    "target": edge.dst_acct,
                    "tx_count": edge.tx_count,
                    "amount": float(edge.amount_sum),
                    "current": edge.src_acct == sender and edge.dst_acct == receiver,
                }
            }
        )
    return {"txn_id": base["txn_id"], "elements": elements}


@router.get("/{txn_id}/explanation/stream")
async def explanation_stream(
    txn_id: str, request: Request, p: Principal = Depends(any_user), a: Adapters = Depends(adapters)
) -> EventSourceResponse:
    """SSE: events start | token | guardrail | final. Late subscribers get a full replay."""
    data = await get_transaction(txn_id, p, a)
    topic = f"expl:{txn_id}"

    async def gen():
        if broadcaster.exists(topic):
            async for msg in broadcaster.subscribe(topic):
                if await request.is_disconnected():
                    return
                yield {"event": msg["event"], "data": json.dumps(msg["data"])}
            return
        ex = data.get("explanation")
        if ex:
            yield {"event": "final", "data": json.dumps(ex)}
        else:
            yield {
                "event": "final",
                "data": json.dumps({"text": "Explanation not available yet.", "source": "none"}),
            }

    return EventSourceResponse(gen(), ping=15)


MAX_CONTACT_MISMATCH = 3


@router.post("/{txn_id}/otp/send")
@auth_limiter.limit("10/minute")
async def send_otp(
    request: Request,
    txn_id: str,
    body: OtpSendIn,
    p: Principal = Depends(any_user),
    a: Adapters = Depends(adapters),
) -> dict[str, Any]:
    """Medium-risk (STEP_UP) payment: the customer types their mobile number or e-mail; it must MATCH the
    contact registered for the holder of the debited account. The OTP goes to that registered contact.
    3 mismatches lock OTP delivery for this payment (it then needs a new payment / branch help)."""
    data = await get_transaction(txn_id, p, a)
    if data["decision"] != "STEP_UP" or data.get("status") not in ("AWAITING_OTP", None):
        raise Problem(409, "Transaction does not require OTP", type_="/problems/state")
    tx = data["transaction"]
    sender = tx["sender_acct"]

    async def q(s: Any) -> User | None:
        acc = await s.get(Account, sender)
        return await s.get(User, acc.user_id) if acc and acc.user_id else None

    holder = await a.db.run(q)
    if holder is None or holder.id != p.user_id:
        raise Problem(403, "Only the account holder can authorise this payment", type_="/problems/rbac")

    mm_key = f"otp:mm:{txn_id}"
    mism = int(await otp._get(a, mm_key) or 0)  # noqa: SLF001 - same module family
    if mism >= MAX_CONTACT_MISMATCH:
        raise Problem(
            429, "OTP locked for this payment", "too many contact mismatches", type_="/problems/otp"
        )
    channel: str | None = body.channel
    dest: str | None = None
    if body.contact:
        c = body.contact.strip()
        if looks_like_email(c):
            if c.lower() == (holder.email or "").lower():
                channel, dest = "email", holder.email
        else:
            try:
                ph = normalize_phone(c)
            except InvalidPhone:
                ph = None
            if ph and ph == holder.phone and holder.phone_verified:
                channel, dest = "sms", holder.phone
        if dest is None:
            await otp._set(a, mm_key, otp.TTL, str(mism + 1))  # noqa: SLF001
            left = MAX_CONTACT_MISMATCH - mism - 1
            raise Problem(
                422,
                "Contact does not match our records",
                f"enter the mobile number or e-mail registered for account {mask_account(sender)}"
                f" ({left} attempt{'s' if left != 1 else ''} left)",
                type_="/problems/otp",
                attempts_left=left,
            )
    elif channel == "sms":
        if not (holder.phone and holder.phone_verified):
            raise Problem(409, "No verified mobile number on your profile", type_="/problems/otp")
        dest = holder.phone
    elif channel == "email":
        dest = holder.email
    else:
        raise Problem(422, "Enter your registered mobile number or e-mail", type_="/problems/validation")
    assert dest is not None and channel in ("sms", "email")
    purpose = f"approve the payment of Rs.{tx['amount']:,.2f} to {mask_account(tx['receiver_acct'])}"
    r = await otp.send(a, otp.txn_key(txn_id), channel, dest, purpose)  # type: ignore[arg-type]
    if not r.sent:
        raise Problem(
            429 if r.retry_after_s else 502,
            "OTP not sent",
            r.reason,
            type_="/problems/otp",
            retry_after_s=r.retry_after_s,
            sent_to=r.masked_to,
        )
    return {"sent": True, "channel": channel, "sent_to": r.masked_to, "retry_after_s": r.retry_after_s}


@router.post("/{txn_id}/otp/verify")
@auth_limiter.limit("10/minute")
async def verify_otp(
    request: Request,
    txn_id: str,
    body: OtpIn,
    p: Principal = Depends(any_user),
    a: Adapters = Depends(adapters),
) -> dict[str, Any]:
    data = await get_transaction(txn_id, p, a)
    if data["decision"] != "STEP_UP":
        raise Problem(409, "Transaction does not require OTP", type_="/problems/state")
    ok, msg = await otp.verify(a, otp.txn_key(txn_id), body.otp)
    if not ok:
        raise Problem(400, "OTP verification failed", msg, type_="/problems/otp")
    path = await outbox.enqueue(a, {"kind": "otp_verified", "txn_id": txn_id, "actor": p.actor})
    recent.update(txn_id, status="PENDING_EXECUTION", otp_verified=True)
    return {"txn_id": txn_id, "verified": True, "status": "PENDING_EXECUTION", "write_path": path}


notifications_router = APIRouter(prefix="/v1/notifications", tags=["notifications"])


@notifications_router.get("")
async def my_notifications(
    p: Principal = Depends(any_user), a: Adapters = Depends(adapters)
) -> dict[str, Any]:
    async def q(s: Any) -> list[dict[str, Any]]:
        rows = (
            await s.execute(
                select(Notification)
                .where(Notification.user_id == p.user_id, Notification.channel == "in_app")
                .order_by(desc(Notification.created_at))
                .limit(30)
            )
        ).scalars()
        return [
            {
                "id": n.id,
                "txn_id": str(n.txn_id) if n.txn_id else None,
                "subject": n.subject,
                "body": n.body,
                "is_read": n.is_read,
                "created_at": n.created_at.isoformat(),
            }
            for n in rows
        ]

    try:
        return {"items": await a.db.run(q)}
    except ServiceUnavailable:
        return {"items": [], "degraded": ["neon"]}
