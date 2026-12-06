"""SQLAlchemy 2 ORM models - Neon system of record.

Types are portable (JSON->JSONB on Postgres) so unit tests can run on SQLite;
Postgres-only objects (insert-only trigger, grants, roles) live in the Alembic migration.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    Date,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    Uuid,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

JSONType = JSON().with_variant(JSONB(), "postgresql")
BigIntPK = BigInteger().with_variant(Integer(), "sqlite")  # sqlite autoincrement needs INTEGER


def utcnow() -> datetime:
    return datetime.now(UTC)


class Base(DeclarativeBase):
    type_annotation_map = {dict[str, Any]: JSONType, list[Any]: JSONType}


# ------------------------------------------------------------------ identity
class User(Base):
    __tablename__ = "users"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    email: Mapped[str] = mapped_column(String(254), unique=True, index=True)
    # E.164 (+91XXXXXXXXXX). Unique: login identifier and the ONLY destination for SMS OTPs.
    phone: Mapped[str | None] = mapped_column(String(16), unique=True, index=True)
    phone_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    email_verified: Mapped[bool] = mapped_column(Boolean, default=False)
    # staff onboarding: a requested staff login stays 'pending' until an existing admin approves it
    approval_status: Mapped[str] = mapped_column(String(16), default="approved")
    employee_id: Mapped[str | None] = mapped_column(String(20), unique=True)
    requested_role: Mapped[str | None] = mapped_column(String(16))
    approval_note: Mapped[str | None] = mapped_column(String(300))
    password_hash: Mapped[str] = mapped_column(String(255))
    full_name: Mapped[str] = mapped_column(String(120))
    role: Mapped[str] = mapped_column(String(16), default="customer")
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (CheckConstraint("role in ('customer','analyst','admin')", name="ck_users_role"),)


class CustomerProfile(Base):
    """KYC account-opening application. The account is created only when an admin approves it.
    Aadhaar / PAN: last 4 for display + keyed HMAC for duplicate detection - never the full number."""

    __tablename__ = "customer_profiles"
    user_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    user: Mapped[User] = relationship(lazy="noload")
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    account_type: Mapped[str] = mapped_column(String(16), default="savings")
    date_of_birth: Mapped[date | None] = mapped_column(Date)
    gender: Mapped[str | None] = mapped_column(String(16))
    father_name: Mapped[str | None] = mapped_column(String(120))
    marital_status: Mapped[str | None] = mapped_column(String(16))
    address_line1: Mapped[str | None] = mapped_column(String(200))
    address_line2: Mapped[str | None] = mapped_column(String(200))
    city: Mapped[str | None] = mapped_column(String(80))
    state: Mapped[str | None] = mapped_column(String(60))
    pincode: Mapped[str | None] = mapped_column(String(6))
    occupation: Mapped[str | None] = mapped_column(String(40))
    annual_income: Mapped[str | None] = mapped_column(String(24))
    pan_last4: Mapped[str | None] = mapped_column(String(4))
    pan_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    aadhaar_last4: Mapped[str | None] = mapped_column(String(4))
    aadhaar_hash: Mapped[str | None] = mapped_column(String(64), unique=True)
    nominee_name: Mapped[str | None] = mapped_column(String(120))
    nominee_relation: Mapped[str | None] = mapped_column(String(30))
    reject_reason: Mapped[str | None] = mapped_column(String(300))
    reviewed_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    reviewed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    submitted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (
        CheckConstraint("status in ('pending','approved','rejected')", name="ck_profile_status"),
    )


class RefreshToken(Base):
    __tablename__ = "refresh_tokens"
    jti: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), index=True)
    user: Mapped[User] = relationship(lazy="noload")
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    revoked: Mapped[bool] = mapped_column(Boolean, default=False)


class Account(Base):
    __tablename__ = "accounts"
    account_no: Mapped[str] = mapped_column(String(34), primary_key=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, ForeignKey("users.id"), index=True)
    # declares the dependency so a flush always INSERTs users before accounts (a bare FK column does
    # not order the unit of work -> FK violations on PostgreSQL when both are added in one session)
    user: Mapped[User | None] = relationship(lazy="noload")
    holder_name: Mapped[str] = mapped_column(String(120))
    balance: Mapped[Decimal] = mapped_column(Numeric(16, 2), default=Decimal("0"))
    currency: Mapped[str] = mapped_column(String(3), default="INR")
    status: Mapped[str] = mapped_column(String(16), default="active")
    is_blacklisted: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (CheckConstraint("balance >= 0", name="ck_accounts_balance_nonneg"),)


# ------------------------------------------------------------------ transactions
class Transaction(Base):
    __tablename__ = "transactions"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    sender_acct: Mapped[str] = mapped_column(String(34))
    receiver_acct: Mapped[str] = mapped_column(String(34))
    amount: Mapped[Decimal] = mapped_column(Numeric(16, 2))
    type: Mapped[str] = mapped_column(String(16))
    location: Mapped[str | None] = mapped_column(String(80))
    device_id: Mapped[str | None] = mapped_column(String(80))
    status: Mapped[str] = mapped_column(String(24), default="PENDING_EXECUTION")
    final_score: Mapped[float] = mapped_column(Float)
    decision: Mapped[str] = mapped_column(String(16))
    latency_ms: Mapped[dict[str, Any]] = mapped_column(default=dict)
    created_by: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    failure_reason: Mapped[str | None] = mapped_column(String(120))
    __table_args__ = (
        Index("ix_txn_sender_ts", "sender_acct", "ts"),
        Index("ix_txn_receiver_ts", "receiver_acct", "ts"),
        Index("ix_txn_decision_ts", "decision", "ts"),
        CheckConstraint("amount > 0", name="ck_txn_amount_pos"),
        CheckConstraint("decision in ('APPROVE','STEP_UP','REVIEW')", name="ck_txn_decision"),
        CheckConstraint(
            "type in ('UPI','NEFT','IMPS','RTGS','CASH_OUT','TRANSFER','PAYMENT')", name="ck_txn_type"
        ),
    )


class AccountFeatures(Base):
    __tablename__ = "account_features"
    account_no: Mapped[str] = mapped_column(String(34), primary_key=True)
    features: Mapped[dict[str, Any]] = mapped_column(default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ------------------------------------------------------------------ graph
class GraphEdge(Base):
    __tablename__ = "graph_edges"
    src_acct: Mapped[str] = mapped_column(String(34), primary_key=True)
    dst_acct: Mapped[str] = mapped_column(String(34), primary_key=True)
    tx_count: Mapped[int] = mapped_column(Integer, default=0)
    amount_sum: Mapped[Decimal] = mapped_column(Numeric(18, 2), default=Decimal("0"))
    first_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_ts: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    __table_args__ = (Index("ix_edges_dst", "dst_acct"), Index("ix_edges_last_ts", "last_ts"))


class AccountGraphFeatures(Base):
    __tablename__ = "account_graph_features"
    account_no: Mapped[str] = mapped_column(String(34), primary_key=True)
    in_degree: Mapped[int] = mapped_column(Integer, default=0)
    out_degree: Mapped[int] = mapped_column(Integer, default=0)
    fan_in_ratio: Mapped[float] = mapped_column(Float, default=0)
    unique_counterparties_24h: Mapped[int] = mapped_column(Integer, default=0)
    hops_to_blacklist: Mapped[int] = mapped_column(Integer, default=99)
    cycle_count_3: Mapped[int] = mapped_column(Integer, default=0)
    pagerank: Mapped[float] = mapped_column(Float, default=0)
    pass_through_ratio: Mapped[float] = mapped_column(Float, default=0)
    account_age_days: Mapped[float] = mapped_column(Float, default=0)
    gnn_score: Mapped[float] = mapped_column(Float, default=0)
    mule_score: Mapped[float] = mapped_column(Float, default=0)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ------------------------------------------------------------------ scoring
class Prediction(Base):
    __tablename__ = "predictions"
    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    txn_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("transactions.id", ondelete="CASCADE"), unique=True
    )
    model_version: Mapped[str] = mapped_column(String(64))
    scores: Mapped[dict[str, Any]] = mapped_column(default=dict)
    breakdown: Mapped[dict[str, Any]] = mapped_column(default=dict)
    shap_top: Mapped[list[Any]] = mapped_column(default=list)
    features: Mapped[dict[str, Any]] = mapped_column(default=dict)
    degraded: Mapped[list[Any]] = mapped_column(default=list)
    path: Mapped[str] = mapped_column(String(16), default="fast")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class AgentOutput(Base):
    __tablename__ = "agent_outputs"
    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    txn_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("transactions.id", ondelete="CASCADE"))
    agent: Mapped[str] = mapped_column(String(16))
    score: Mapped[float] = mapped_column(Float)
    confidence: Mapped[float] = mapped_column(Float)
    reason: Mapped[str] = mapped_column(Text)
    evidence: Mapped[dict[str, Any]] = mapped_column(default=dict)
    duration_ms: Mapped[float] = mapped_column(Float)
    timed_out: Mapped[bool] = mapped_column(Boolean, default=False)
    __table_args__ = (
        UniqueConstraint("txn_id", "agent", name="uq_agent_outputs_txn_agent"),
        CheckConstraint("agent in ('behavioral','context','rag','network')", name="ck_agent_name"),
    )


class Explanation(Base):
    __tablename__ = "explanations"
    txn_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("transactions.id", ondelete="CASCADE"), primary_key=True
    )
    text: Mapped[str] = mapped_column(Text)
    source: Mapped[str] = mapped_column(String(16))  # llm | template
    model: Mapped[str | None] = mapped_column(String(80))
    guardrail: Mapped[dict[str, Any]] = mapped_column(default=dict)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


# ------------------------------------------------------------------ review
class ReviewCase(Base):
    __tablename__ = "review_cases"
    id: Mapped[uuid.UUID] = mapped_column(Uuid, primary_key=True, default=uuid.uuid4)
    txn_id: Mapped[uuid.UUID] = mapped_column(
        Uuid, ForeignKey("transactions.id", ondelete="CASCADE"), unique=True
    )
    status: Mapped[str] = mapped_column(String(16), default="open")
    priority: Mapped[float] = mapped_column(Float)
    assigned_to: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    __table_args__ = (Index("ix_cases_status_priority", "status", "priority"),)


class AnalystLabel(Base):
    __tablename__ = "analyst_labels"
    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    case_id: Mapped[uuid.UUID] = mapped_column(Uuid, ForeignKey("review_cases.id", ondelete="CASCADE"))
    txn_id: Mapped[uuid.UUID] = mapped_column(Uuid, index=True)
    analyst_id: Mapped[uuid.UUID] = mapped_column(Uuid)
    label: Mapped[str] = mapped_column(String(16))
    comment: Mapped[str | None] = mapped_column(Text)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (CheckConstraint("label in ('fraud','legit','escalate')", name="ck_label"),)


class Notification(Base):
    __tablename__ = "notifications"
    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    user_id: Mapped[uuid.UUID | None] = mapped_column(Uuid, index=True)
    txn_id: Mapped[uuid.UUID | None] = mapped_column(Uuid)
    channel: Mapped[str] = mapped_column(String(16))  # email | in_app
    subject: Mapped[str] = mapped_column(String(200))
    body: Mapped[str] = mapped_column(Text)
    is_read: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    __table_args__ = (UniqueConstraint("txn_id", "channel", "subject", name="uq_notification_once"),)


# ------------------------------------------------------------------ configuration
class Rule(Base):
    __tablename__ = "rules"
    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(80), unique=True)
    kind: Mapped[str] = mapped_column(String(24))
    params: Mapped[dict[str, Any]] = mapped_column(default=dict)
    action: Mapped[str] = mapped_column(String(16), default="REVIEW")
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)
    __table_args__ = (
        CheckConstraint(
            "kind in ('sender_blacklist','receiver_blacklist','device_blacklist',"
            "'velocity','amount_cap','type_amount_cap')",
            name="ck_rule_kind",
        ),
        CheckConstraint("action in ('APPROVE','STEP_UP','REVIEW')", name="ck_rule_action"),
    )


class Setting(Base):
    __tablename__ = "settings"
    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict[str, Any]] = mapped_column(default=dict)
    version: Mapped[int] = mapped_column(Integer, default=1)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, onupdate=utcnow)


class PolicyDoc(Base):
    __tablename__ = "policy_docs"
    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    source: Mapped[str] = mapped_column(String(40))
    title: Mapped[str] = mapped_column(String(300))
    url: Mapped[str | None] = mapped_column(String(500))
    version: Mapped[str] = mapped_column(String(40), default="1")
    checksum: Mapped[str] = mapped_column(String(64), unique=True)
    chunk_count: Mapped[int] = mapped_column(Integer, default=0)
    ingested_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)


class ModelRegistry(Base):
    __tablename__ = "model_registry"
    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    name: Mapped[str] = mapped_column(String(64))
    version: Mapped[str] = mapped_column(String(64))
    hf_repo: Mapped[str | None] = mapped_column(String(200))
    hf_revision: Mapped[str | None] = mapped_column(String(80))
    metrics: Mapped[dict[str, Any]] = mapped_column(default=dict)
    stage: Mapped[str] = mapped_column(String(16), default="staging")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
    promoted_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    __table_args__ = (
        UniqueConstraint("name", "version", name="uq_model_name_version"),
        CheckConstraint("stage in ('staging','production','archived')", name="ck_model_stage"),
    )


# ------------------------------------------------------------------ governance
class AuditLog(Base):
    """Insert-only: UPDATE/DELETE revoked and blocked by trigger (see migration)."""

    __tablename__ = "audit_log"
    seq: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow, index=True)
    actor: Mapped[str] = mapped_column(String(80))
    action: Mapped[str] = mapped_column(String(64), index=True)
    entity: Mapped[str] = mapped_column(String(120))
    details: Mapped[dict[str, Any]] = mapped_column(default=dict)
    __table_args__ = (UniqueConstraint("action", "entity", "actor", "ts", name="uq_audit_dedupe"),)


class OutboxDeadLetter(Base):
    __tablename__ = "outbox_dead_letter"
    id: Mapped[int] = mapped_column(BigIntPK, primary_key=True, autoincrement=True)
    payload: Mapped[dict[str, Any]] = mapped_column(default=dict)
    error: Mapped[str] = mapped_column(Text)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=utcnow)
