"""Idempotent persistence + execution (step 11). Used by the outbox-worker AND by the API's
direct-write fallback, so there is exactly one implementation of "what a decision writes".

Idempotency key = txn_id:
  * INSERT transactions ... ON CONFLICT DO NOTHING; if nothing inserted the message is a replay -> no-op
  * every child row has a natural unique key (txn_id[,agent]) and uses ON CONFLICT DO NOTHING
  * execution only moves PENDING_EXECUTION / AWAITING_OTP / HELD_FOR_REVIEW -> COMPLETED|FAILED once
Money: SELECT ... FOR UPDATE on both accounts (ordered => no deadlocks) inside ONE DB transaction.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import insert as generic_insert
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.adapters.resilience import DomainError
from app.core.pii import mask_account
from app.db.models import (
    Account,
    AccountFeatures,
    AgentOutput,
    AuditLog,
    Explanation,
    GraphEdge,
    Notification,
    Prediction,
    ReviewCase,
    Transaction,
)


class PoisonMessage(DomainError):
    """Malformed / unknown outbox message: never retried, goes straight to the dead-letter table."""


def _insert(session: AsyncSession, model: Any) -> Any:
    name = session.bind.dialect.name if session.bind else "postgresql"
    if name == "postgresql":
        from sqlalchemy.dialects.postgresql import insert as pg_insert

        return pg_insert(model)
    if name == "sqlite":
        from sqlalchemy.dialects.sqlite import insert as sqlite_insert

        return sqlite_insert(model)
    return generic_insert(model)  # pragma: no cover


def _dt(v: Any) -> datetime:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=UTC)
    return datetime.fromisoformat(str(v))


@dataclass
class Effects:
    """Side effects to run AFTER commit (never inside the DB transaction)."""

    emails: list[dict[str, str]] = field(default_factory=list)
    events: list[tuple[str, str, dict[str, Any]]] = field(default_factory=list)
    status: str | None = None
    duplicate: bool = False


async def audit(
    session: AsyncSession,
    actor: str,
    action: str,
    entity: str,
    details: dict[str, Any],
    ts: datetime | None = None,
) -> None:
    stmt = _insert(session, AuditLog).values(
        actor=actor, action=action, entity=entity, details=details, ts=ts or datetime.now(UTC)
    )
    await session.execute(stmt.on_conflict_do_nothing())


async def apply_txn(session: AsyncSession, m: dict[str, Any]) -> Effects:
    eff = Effects()
    txn_id = uuid.UUID(m["txn_id"])
    ts = _dt(m["ts"])
    res = await session.execute(
        _insert(session, Transaction)
        .values(
            id=txn_id,
            ts=ts,
            sender_acct=m["sender"],
            receiver_acct=m["receiver"],
            amount=Decimal(str(m["amount"])),
            type=m["type"],
            location=m.get("location"),
            device_id=m.get("device_id"),
            status=m["status"],
            final_score=m["final_score"],
            decision=m["decision"],
            latency_ms=m.get("latency_ms", {}),
            created_by=uuid.UUID(m["created_by"]) if m.get("created_by") else None,
        )
        .on_conflict_do_nothing()
        .returning(Transaction.id)
    )
    if res.scalar_one_or_none() is None:
        eff.duplicate = True
        return eff

    await session.execute(
        _insert(session, Prediction)
        .values(
            txn_id=txn_id,
            model_version=m.get("model_version", "unknown"),
            scores=m.get("scores", {}),
            breakdown=m.get("breakdown", {}),
            shap_top=m.get("shap_top", []),
            features=m.get("features", {}),
            degraded=m.get("degraded", []),
            path=m.get("path", "fast"),
        )
        .on_conflict_do_nothing()
    )
    for a in m.get("agents", []):
        await session.execute(
            _insert(session, AgentOutput)
            .values(
                txn_id=txn_id,
                agent=a["agent"],
                score=a["score"],
                confidence=a["confidence"],
                reason=a["reason"],
                evidence=a.get("evidence", {}),
                duration_ms=a.get("duration_ms", 0.0),
                timed_out=a.get("timed_out", False),
            )
            .on_conflict_do_nothing()
        )

    # write-through of the behavioural profile
    if m.get("profile"):
        stmt = _insert(session, AccountFeatures).values(
            account_no=m["sender"], features=m["profile"], updated_at=ts
        )
        await session.execute(
            stmt.on_conflict_do_update(
                index_elements=[AccountFeatures.account_no],
                set_={"features": stmt.excluded.features, "updated_at": stmt.excluded.updated_at},
            )
        )

    # incremental graph edge (graph-worker recomputes features from these every 60 s)
    amt = Decimal(str(m["amount"]))
    stmt = _insert(session, GraphEdge).values(
        src_acct=m["sender"], dst_acct=m["receiver"], tx_count=1, amount_sum=amt, first_ts=ts, last_ts=ts
    )
    await session.execute(
        stmt.on_conflict_do_update(
            index_elements=[GraphEdge.src_acct, GraphEdge.dst_acct],
            set_={
                "tx_count": GraphEdge.tx_count + 1,
                "amount_sum": GraphEdge.amount_sum + amt,
                "last_ts": stmt.excluded.last_ts,
            },
        )
    )

    await audit(
        session,
        m.get("actor", "system"),
        "decision",
        f"transaction:{txn_id}",
        {
            "decision": m["decision"],
            "score": m["final_score"],
            "path": m.get("path"),
            "rules": m.get("rules", []),
            "degraded": m.get("degraded", []),
            "model_version": m.get("model_version"),
        },
        ts=ts,
    )

    if m["decision"] == "REVIEW":
        await session.execute(
            _insert(session, ReviewCase)
            .values(id=uuid.uuid5(txn_id, "case"), txn_id=txn_id, status="open", priority=m["final_score"])
            .on_conflict_do_nothing()
        )
        eff.events.append(("queue", "case", {"txn_id": str(txn_id), "score": m["final_score"]}))

    if m["decision"] == "APPROVE":
        sub = await execute_txn(session, txn_id, allowed_from=("PENDING_EXECUTION",))
        eff.emails += sub.emails
        eff.status = sub.status
    else:
        eff.status = m["status"]
        if m["decision"] == "STEP_UP":
            await _notify(
                session,
                eff,
                m.get("created_by"),
                txn_id,
                "Verify your transaction",
                f"Enter the OTP to complete your Rs.{amt:,.2f} payment to {mask_account(m['receiver'])}.",
            )
        else:
            await _notify(
                session,
                eff,
                m.get("created_by"),
                txn_id,
                "Transaction under review",
                f"Your Rs.{amt:,.2f} payment to {mask_account(m['receiver'])} is being reviewed for your safety.",
            )
    return eff


async def execute_txn(
    session: AsyncSession, txn_id: uuid.UUID, allowed_from: tuple[str, ...], actor: str = "outbox-worker"
) -> Effects:
    """Authoritative debit. Exactly-once thanks to the status guard under FOR UPDATE."""
    eff = Effects()
    t = (
        await session.execute(select(Transaction).where(Transaction.id == txn_id).with_for_update())
    ).scalar_one_or_none()
    if t is None or t.status not in allowed_from:
        eff.duplicate = True
        eff.status = t.status if t else None
        return eff
    accts = sorted({t.sender_acct, t.receiver_acct})
    rows = {
        a.account_no: a
        for a in (
            await session.execute(
                select(Account)
                .where(Account.account_no.in_(accts))
                .order_by(Account.account_no)
                .with_for_update()
            )
        ).scalars()
    }
    sender, receiver = rows.get(t.sender_acct), rows.get(t.receiver_acct)
    if sender is None or sender.status != "active" or sender.balance < t.amount:
        reason = (
            "sender account not found"
            if sender is None
            else ("account not active" if sender.status != "active" else "insufficient funds")
        )
        await session.execute(
            update(Transaction).where(Transaction.id == txn_id).values(status="FAILED", failure_reason=reason)
        )
        eff.status = "FAILED"
        await _notify(
            session,
            eff,
            str(t.created_by) if t.created_by else None,
            txn_id,
            "Payment failed",
            f"Your Rs.{t.amount:,.2f} payment to {mask_account(t.receiver_acct)} failed: {reason}.",
        )
        await audit(session, actor, "execution_failed", f"transaction:{txn_id}", {"reason": reason})
        return eff
    sender.balance = sender.balance - t.amount
    if receiver is not None:  # receiver may be an external bank account
        receiver.balance = receiver.balance + t.amount
    await session.execute(update(Transaction).where(Transaction.id == txn_id).values(status="COMPLETED"))
    eff.status = "COMPLETED"
    await _notify(
        session,
        eff,
        str(t.created_by) if t.created_by else None,
        txn_id,
        "Payment successful",
        f"Rs.{t.amount:,.2f} sent to {mask_account(t.receiver_acct)} via {t.type}.",
    )
    await audit(session, actor, "executed", f"transaction:{txn_id}", {"amount": str(t.amount)})
    return eff


async def block_txn(session: AsyncSession, txn_id: uuid.UUID, actor: str) -> Effects:
    eff = Effects(status="BLOCKED")
    t = (
        await session.execute(select(Transaction).where(Transaction.id == txn_id).with_for_update())
    ).scalar_one_or_none()
    if t is None or t.status not in ("HELD_FOR_REVIEW", "AWAITING_OTP"):
        eff.duplicate = True
        return eff
    await session.execute(
        update(Transaction)
        .where(Transaction.id == txn_id)
        .values(status="BLOCKED", failure_reason="confirmed fraud")
    )
    await _notify(
        session,
        eff,
        str(t.created_by) if t.created_by else None,
        txn_id,
        "Payment blocked",
        f"Your Rs.{t.amount:,.2f} payment was blocked to protect your account. Contact your branch.",
    )
    return eff


async def apply_explanation(session: AsyncSession, m: dict[str, Any]) -> Effects:
    stmt = _insert(session, Explanation).values(
        txn_id=uuid.UUID(m["txn_id"]),
        text=m["text"],
        source=m["source"],
        model=m.get("model"),
        guardrail=m.get("guardrail", {}),
    )
    await session.execute(stmt.on_conflict_do_nothing())
    return Effects()


async def _notify(
    session: AsyncSession, eff: Effects, user_id: str | None, txn_id: uuid.UUID, subject: str, body: str
) -> None:
    uid = uuid.UUID(user_id) if user_id else None
    for channel in ("in_app", "email"):
        res = await session.execute(
            _insert(session, Notification)
            .values(user_id=uid, txn_id=txn_id, channel=channel, subject=subject, body=body)
            .on_conflict_do_nothing()
            .returning(Notification.id)
        )
        if channel == "email" and res.scalar_one_or_none() is not None and uid is not None:
            eff.emails.append({"user_id": str(uid), "subject": subject, "body": body})


HANDLERS = {"txn": apply_txn, "explanation": apply_explanation}


async def apply_message(session: AsyncSession, m: dict[str, Any]) -> Effects:
    kind = m.get("kind")
    if kind == "otp_verified":
        return await execute_txn(
            session, uuid.UUID(m["txn_id"]), allowed_from=("AWAITING_OTP",), actor=m.get("actor", "customer")
        )
    if not m.get("txn_id"):
        raise PoisonMessage("message without txn_id")
    handler = HANDLERS.get(kind or "")
    if handler is None:
        raise PoisonMessage(f"unknown outbox message kind: {kind}")
    return await handler(session, m)
