"""/v1/dashboard/* - aggregations are pushed down to SQL (Neon)."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import Integer, case, cast, desc, func, select
from sse_starlette.sse import EventSourceResponse

from app.adapters.registry import Adapters
from app.adapters.resilience import ServiceUnavailable
from app.api.deps import adapters
from app.core.errors import Problem
from app.core.security import Principal, analyst_or_admin
from app.db.models import Transaction
from app.services.broadcaster import broadcaster

router = APIRouter(prefix="/v1/dashboard", tags=["dashboard"])


def _bucket(session: Any, bucket: str) -> Any:
    if session.bind.dialect.name == "sqlite":
        fmt = "%Y-%m-%d %H:00:00" if bucket == "hour" else "%Y-%m-%d 00:00:00"
        return func.strftime(fmt, Transaction.ts)
    return func.date_trunc(bucket, Transaction.ts)


async def _run(a: Adapters, q: Any) -> Any:
    try:
        return await a.db.run(q)
    except ServiceUnavailable as e:
        raise Problem(
            503, "Dashboard unavailable", "database unreachable", type_="/problems/dependency"
        ) from e


@router.get("/summary")
async def summary(
    _: Principal = Depends(analyst_or_admin),
    a: Adapters = Depends(adapters),
    hours: int = Query(24, ge=1, le=24 * 90),
) -> dict[str, Any]:
    since = datetime.now(UTC) - timedelta(hours=hours)

    async def q(s: Any) -> dict[str, Any]:
        w = Transaction.ts >= since
        k = (
            await s.execute(
                select(
                    func.count(),
                    func.coalesce(func.sum(Transaction.amount), 0),
                    func.sum(case((Transaction.decision == "REVIEW", 1), else_=0)),
                    func.sum(case((Transaction.decision == "STEP_UP", 1), else_=0)),
                    func.sum(case((Transaction.status == "BLOCKED", Transaction.amount), else_=0)),
                    func.avg(Transaction.final_score),
                ).where(w)
            )
        ).one()
        decisions = {
            d: c
            for d, c in (
                await s.execute(
                    select(Transaction.decision, func.count()).where(w).group_by(Transaction.decision)
                )
            )
        }
        bins: Any
        if s.bind.dialect.name == "sqlite":
            bins = func.min(cast(Transaction.final_score * 10, Integer), 9)
        else:
            bins = func.least(func.floor(Transaction.final_score * 10), 9)
        hist = {
            int(b): c
            for b, c in (await s.execute(select(bins.label("b"), func.count()).where(w).group_by("b")))
        }
        risky = (
            await s.execute(
                select(
                    Transaction.sender_acct,
                    func.max(Transaction.final_score).label("mx"),
                    func.count().label("n"),
                    func.sum(Transaction.amount).label("amt"),
                )
                .where(w, Transaction.decision != "APPROVE")
                .group_by(Transaction.sender_acct)
                .order_by(desc("mx"))
                .limit(10)
            )
        ).all()
        total = k[0] or 0
        return {
            "window_hours": hours,
            "kpis": {
                "transactions": total,
                "volume_inr": float(k[1] or 0),
                "flagged": int(k[2] or 0),
                "step_up": int(k[3] or 0),
                "blocked_inr": float(k[4] or 0),
                "flag_rate": round((k[2] or 0) / total, 4) if total else 0.0,
                "avg_score": round(float(k[5] or 0), 4),
            },
            "decisions": [
                {"name": d, "value": decisions.get(d, 0)} for d in ("APPROVE", "STEP_UP", "REVIEW")
            ],
            "risk_histogram": [
                {"bin": f"{i / 10:.1f}-{(i + 1) / 10:.1f}", "count": hist.get(i, 0)} for i in range(10)
            ],
            "top_risky_accounts": [
                {
                    "account": r.sender_acct,
                    "max_score": round(r.mx, 4),
                    "flagged_txns": r.n,
                    "amount_inr": float(r.amt),
                }
                for r in risky
            ],
        }

    return await _run(a, q)


@router.get("/timeseries")
async def timeseries(
    _: Principal = Depends(analyst_or_admin),
    a: Adapters = Depends(adapters),
    hours: int = Query(48, ge=1, le=24 * 90),
    bucket: str = Query("hour", pattern="^(hour|day)$"),
) -> dict[str, Any]:
    since = datetime.now(UTC) - timedelta(hours=hours)

    async def q(s: Any) -> list[dict[str, Any]]:
        b = _bucket(s, bucket).label("b")
        rows = (
            await s.execute(
                select(
                    b,
                    func.count(),
                    func.sum(case((Transaction.decision != "APPROVE", 1), else_=0)),
                    func.coalesce(func.sum(Transaction.amount), 0),
                )
                .where(Transaction.ts >= since)
                .group_by("b")
                .order_by("b")
            )
        ).all()
        return [
            {
                "ts": r[0].isoformat() if hasattr(r[0], "isoformat") else str(r[0]),
                "volume": r[1],
                "flagged": int(r[2] or 0),
                "fraud_rate": round((r[2] or 0) / r[1], 4) if r[1] else 0.0,
                "amount_inr": float(r[3] or 0),
            }
            for r in rows
        ]

    return {"bucket": bucket, "points": await _run(a, q)}


@router.get("/feed")
async def live_feed(request: Request, _: Principal = Depends(analyst_or_admin)) -> EventSourceResponse:
    import json

    async def gen():
        async for msg in broadcaster.subscribe("feed"):
            if await request.is_disconnected():
                return
            yield {"event": msg["event"], "data": json.dumps(msg["data"])}

    return EventSourceResponse(gen(), ping=15)
