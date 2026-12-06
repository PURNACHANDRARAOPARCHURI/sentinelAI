"""/v1/queue (+SSE) and /v1/cases/* - analyst only."""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import desc, select
from sse_starlette.sse import EventSourceResponse

from app.adapters.registry import Adapters
from app.adapters.resilience import ServiceUnavailable
from app.api.deps import adapters
from app.api.routes_txn import load_detail
from app.api.schemas import LabelIn
from app.core.errors import Problem
from app.core.security import Principal, analyst_or_admin
from app.db.models import AnalystLabel, ReviewCase, Transaction
from app.services.broadcaster import broadcaster
from app.services.cases import label_case

router = APIRouter(tags=["review"])


@router.get("/v1/queue")
async def queue(
    _: Principal = Depends(analyst_or_admin),
    a: Adapters = Depends(adapters),
    status: str = Query("open", pattern="^(open|escalated|closed|all)$"),
    min_score: float = Query(0.0, ge=0, le=1),
    txn_type: str | None = None,
    limit: int = Query(100, ge=1, le=500),
) -> dict[str, Any]:
    async def q(s: Any) -> list[dict[str, Any]]:
        stmt = (
            select(ReviewCase, Transaction)
            .join(Transaction, Transaction.id == ReviewCase.txn_id)
            .where(ReviewCase.priority >= min_score)
            .order_by(desc(ReviewCase.priority))
            .limit(limit)
        )
        if status != "all":
            stmt = stmt.where(ReviewCase.status == status)
        if txn_type:
            stmt = stmt.where(Transaction.type == txn_type)
        return [
            {
                "case_id": str(c.id),
                "txn_id": str(t.id),
                "status": c.status,
                "score": round(c.priority, 4),
                "amount": float(t.amount),
                "type": t.type,
                "sender_acct": t.sender_acct,
                "receiver_acct": t.receiver_acct,
                "ts": t.ts.isoformat(),
                "txn_status": t.status,
            }
            for c, t in (await s.execute(stmt)).all()
        ]

    try:
        return {"items": await a.db.run(q)}
    except ServiceUnavailable as e:
        raise Problem(503, "Queue unavailable", "database unreachable", type_="/problems/dependency") from e


@router.get("/v1/queue/stream")
async def queue_stream(request: Request, _: Principal = Depends(analyst_or_admin)) -> EventSourceResponse:
    async def gen():
        async for msg in broadcaster.subscribe("queue"):
            if await request.is_disconnected():
                return
            yield {"event": msg["event"], "data": json.dumps(msg["data"])}

    return EventSourceResponse(gen(), ping=15)


@router.get("/v1/cases/{case_id}")
async def get_case(
    case_id: str, _: Principal = Depends(analyst_or_admin), a: Adapters = Depends(adapters)
) -> dict[str, Any]:
    import uuid

    try:
        cid = uuid.UUID(case_id)
    except ValueError as e:
        raise Problem(404, "Case not found") from e

    async def q(s: Any) -> tuple[ReviewCase | None, list[dict[str, Any]]]:
        c = await s.get(ReviewCase, cid)
        labels = (
            []
            if c is None
            else [
                {
                    "label": lab.label,
                    "comment": lab.comment,
                    "analyst_id": str(lab.analyst_id),
                    "created_at": lab.created_at.isoformat(),
                }
                for lab in (
                    await s.execute(
                        select(AnalystLabel)
                        .where(AnalystLabel.case_id == cid)
                        .order_by(AnalystLabel.created_at)
                    )
                ).scalars()
            ]
        )
        return c, labels

    try:
        c, labels = await a.db.run(q)
        if c is None:
            raise Problem(404, "Case not found")
        detail = await load_detail(a, str(c.txn_id))
    except ServiceUnavailable as e:
        raise Problem(503, "Case unavailable", "database unreachable", type_="/problems/dependency") from e
    rag = next((x for x in (detail or {}).get("agents", []) if x["agent"] == "rag"), None)
    return {
        "case_id": case_id,
        "status": c.status,
        "priority": c.priority,
        "labels": labels,
        "transaction": detail,
        "policy_evidence": (rag or {}).get("evidence", {}).get("policy", []),
        "similar_cases": (rag or {}).get("evidence", {}).get("similar_cases", []),
        "network_url": f"/v1/transactions/{c.txn_id}/network",
    }


@router.post("/v1/cases/{case_id}/label")
async def label(
    case_id: str, body: LabelIn, p: Principal = Depends(analyst_or_admin), a: Adapters = Depends(adapters)
) -> dict[str, Any]:
    return await label_case(a, case_id, p, body.label, body.comment)
