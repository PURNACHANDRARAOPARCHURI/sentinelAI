"""Analyst feedback loop: label -> transaction outcome -> case_memory upsert (masked) -> retraining view."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from typing import Any

import structlog
from sqlalchemy import select, update

from app.adapters.resilience import ServiceUnavailable
from app.core.errors import Problem
from app.core.pii import mask_text
from app.core.security import Principal
from app.db.models import Account, AnalystLabel, Prediction, ReviewCase, Transaction
from app.features.features import amount_band
from app.services import notify
from app.services.broadcaster import broadcaster
from app.services.persistence import Effects, audit, block_txn, execute_txn
from app.services.recent import recent

log = structlog.get_logger()


def typology(features: dict[str, Any], txn_type: str) -> str:
    f = features or {}
    if f.get("recv_mule_score", 0) > 0.5 or f.get("recv_fan_in_ratio", 0) > 0.6:
        return "mule_ring"
    if f.get("recv_hops_to_blacklist", 99) <= 2:
        return "blacklist_proximity"
    if f.get("new_device") and f.get("amount_to_balance_ratio", 0) > 0.8:
        return "account_takeover"
    if txn_type == "UPI" and f.get("new_receiver") and f.get("amount", 0) > 10_000:
        return "upi_collect_or_qr_scam"
    if f.get("sender_txn_count_1h", 0) >= 5:
        return "velocity_burst"
    if f.get("amount_zscore", 0) >= 3:
        return "unusual_amount"
    return "other"


def case_summary(
    features: dict[str, Any], txn_type: str, amount: float, label: str, comment: str | None
) -> str:
    """PII-free text that is embedded into case_memory (same vocabulary as the RAG agent query)."""
    from app.agents.rag import summarize

    text = f"{label} case: {summarize(txn_type, amount, features or {})}"
    if comment:
        text += f". Analyst note: {mask_text(comment)[:300]}"
    return text


async def label_case(a: Any, case_id: str, p: Principal, label: str, comment: str | None) -> dict[str, Any]:
    try:
        cid = uuid.UUID(case_id)
    except ValueError as e:
        raise Problem(404, "Case not found") from e

    async def tx(s: Any) -> tuple[Effects, dict[str, Any]]:
        c = (
            await s.execute(select(ReviewCase).where(ReviewCase.id == cid).with_for_update())
        ).scalar_one_or_none()
        if c is None:
            raise Problem(404, "Case not found")
        t = await s.get(Transaction, c.txn_id)
        sender = await s.get(Account, t.sender_acct) if t is not None else None
        own = t is not None and (
            t.created_by == p.user_id or (sender is not None and sender.user_id == p.user_id)
        )
        if own:  # conflict of interest: a colleague must review this payment
            raise Problem(403, "You cannot review your own payment", type_="/problems/rbac")
        pred = (await s.execute(select(Prediction).where(Prediction.txn_id == c.txn_id))).scalar_one_or_none()
        s.add(AnalystLabel(case_id=cid, txn_id=c.txn_id, analyst_id=p.user_id, label=label, comment=comment))
        if label == "legit":
            eff = await execute_txn(
                s, c.txn_id, allowed_from=("HELD_FOR_REVIEW", "AWAITING_OTP"), actor=p.actor
            )
            new_status = "closed"
        elif label == "fraud":
            eff = await block_txn(s, c.txn_id, p.actor)
            new_status = "closed"
        else:
            eff, new_status = Effects(), "escalated"
        await s.execute(
            update(ReviewCase)
            .where(ReviewCase.id == cid)
            .values(status=new_status, assigned_to=p.user_id, updated_at=datetime.now(UTC))
        )
        await audit(
            s, p.actor, f"label_{label}", f"case:{cid}", {"txn_id": str(c.txn_id), "comment": bool(comment)}
        )
        info = {
            "txn_id": str(c.txn_id),
            "type": t.type,
            "amount": float(t.amount),
            "score": t.final_score,
            "features": pred.features if pred else {},
            "month": t.ts.strftime("%Y-%m"),
        }
        return eff, info

    try:
        eff, info = await a.db.run(tx)
    except ServiceUnavailable as e:
        raise Problem(
            503, "Cannot label right now", "database unreachable", type_="/problems/dependency"
        ) from e
    if eff.status:
        recent.update(info["txn_id"], status=eff.status)
    await notify.deliver(a, eff.emails)
    broadcaster.publish("queue", "labelled", {"case_id": case_id, "label": label})

    memory = "skipped"
    if label in ("fraud", "legit"):
        summary = case_summary(info["features"], info["type"], info["amount"], label, comment)
        try:
            dense = a.embedder.dense([summary])[0]
            await a.vector.upsert_case(
                info["txn_id"],
                dense,
                {
                    "label": label,
                    "typology": typology(info["features"], info["type"]),
                    "amount_band": amount_band(info["amount"]),
                    "type": info["type"],
                    "month": info["month"],
                    "score_at_time": round(info["score"], 4),
                    "summary": summary,
                },
            )
            memory = "upserted"
        except ServiceUnavailable:
            memory = "deferred"  # scheduler re-syncs labels -> case_memory nightly
            log.warning("case_memory_upsert_deferred", case_id=case_id)
    return {"case_id": case_id, "label": label, "txn_status": eff.status, "case_memory": memory}
