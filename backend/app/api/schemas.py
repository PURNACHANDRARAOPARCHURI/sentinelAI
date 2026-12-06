"""Pydantic v2 request/response models (OpenAPI at /docs)."""

from __future__ import annotations

import uuid
from datetime import date
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

TxnType = Literal["UPI", "NEFT", "IMPS", "RTGS", "CASH_OUT", "TRANSFER", "PAYMENT"]
ACCT_PATTERN = r"^[A-Z]{2}\d{10}$"  # app.core.contacts.ACCOUNT_RE: 2 letters + 10 digits


# ------------------------------------------------------------------ auth
class RegisterIn(BaseModel):
    """Account-opening application (KYC). The account itself is created only after an admin approves it."""

    # personal
    full_name: str = Field(min_length=2, max_length=120)
    date_of_birth: date
    gender: Literal["female", "male", "transgender", "prefer_not_to_say"]
    father_name: str = Field(min_length=2, max_length=120)
    marital_status: Literal["single", "married", "divorced", "widowed"]
    # contact
    email: EmailStr
    phone: str = Field(min_length=10, max_length=20, description="Indian mobile, e.g. 98765 43210")
    # address
    address_line1: str = Field(min_length=3, max_length=200)
    address_line2: str | None = Field(default=None, max_length=200)
    city: str = Field(min_length=2, max_length=80)
    state: str = Field(min_length=2, max_length=60)
    pincode: str = Field(min_length=6, max_length=6)
    # KYC documents
    pan: str = Field(min_length=10, max_length=10)
    aadhaar: str = Field(min_length=12, max_length=14)
    # profile
    occupation: Literal["salaried", "self_employed", "business", "student", "homemaker", "retired", "other"]
    annual_income: Literal["below_2.5L", "2.5L-5L", "5L-10L", "10L-25L", "above_25L"]
    account_type: Literal["savings", "current"] = "savings"
    # nominee (optional, recommended)
    nominee_name: str | None = Field(default=None, max_length=120)
    nominee_relation: (
        Literal["spouse", "father", "mother", "son", "daughter", "brother", "sister", "other"] | None
    ) = None
    # login
    password: str = Field(min_length=10, max_length=128)
    # declarations
    consent_kyc: bool
    consent_terms: bool

    @field_validator("phone")
    @classmethod
    def _phone(cls, v: str) -> str:
        from app.core.contacts import normalize_phone

        return normalize_phone(v)  # raises ValueError -> 422 with a clear message

    @field_validator("pan")
    @classmethod
    def _pan(cls, v: str) -> str:
        from app.core.kyc import clean_pan

        return clean_pan(v)

    @field_validator("aadhaar")
    @classmethod
    def _aadhaar(cls, v: str) -> str:
        from app.core.kyc import clean_aadhaar

        return clean_aadhaar(v)

    @field_validator("pincode")
    @classmethod
    def _pin(cls, v: str) -> str:
        from app.core.kyc import clean_pincode

        return clean_pincode(v)

    @field_validator("state")
    @classmethod
    def _state(cls, v: str) -> str:
        from app.core.kyc import INDIAN_STATES

        if v not in INDIAN_STATES:
            raise ValueError("choose a state / union territory from the list")
        return v

    @field_validator("date_of_birth")
    @classmethod
    def _dob(cls, v: date) -> date:
        from app.core.kyc import age_on

        a = age_on(v)
        if a < 18:
            raise ValueError("you must be 18 or older to open this account")
        if a > 110:
            raise ValueError("check the date of birth")
        return v

    @field_validator("consent_kyc", "consent_terms")
    @classmethod
    def _consent(cls, v: bool) -> bool:
        if not v:
            raise ValueError("this declaration is required")
        return v


class StaffRegisterIn(BaseModel):
    """Request a bank-staff login. It stays PENDING until an existing admin approves it (no self-made admins)."""

    full_name: str = Field(min_length=2, max_length=120)
    employee_id: str = Field(pattern=r"^[A-Z0-9-]{4,20}$", description="e.g. EMP-10234")
    email: EmailStr
    phone: str = Field(min_length=10, max_length=20)
    requested_role: Literal["analyst", "admin"]
    justification: str = Field(min_length=10, max_length=300, description="why this access is needed")
    password: str = Field(min_length=12, max_length=128)

    @field_validator("employee_id", mode="before")
    @classmethod
    def _emp(cls, v: str) -> str:
        return str(v or "").strip().upper()

    @field_validator("phone")
    @classmethod
    def _phone(cls, v: str) -> str:
        from app.core.contacts import normalize_phone

        return normalize_phone(v)


class PersonalApplicationIn(BaseModel):
    """A signed-in user (e.g. a bank employee) applies for a personal account: name, e-mail and the verified
    mobile come from the existing login; only the KYC details are collected. Same rules as RegisterIn."""

    date_of_birth: date
    gender: Literal["female", "male", "transgender", "prefer_not_to_say"]
    father_name: str = Field(min_length=2, max_length=120)
    marital_status: Literal["single", "married", "divorced", "widowed"]
    address_line1: str = Field(min_length=3, max_length=200)
    address_line2: str | None = Field(default=None, max_length=200)
    city: str = Field(min_length=2, max_length=80)
    state: str = Field(min_length=2, max_length=60)
    pincode: str = Field(min_length=6, max_length=6)
    pan: str = Field(min_length=10, max_length=10)
    aadhaar: str = Field(min_length=12, max_length=14)
    occupation: Literal["salaried", "self_employed", "business", "student", "homemaker", "retired", "other"]
    annual_income: Literal["below_2.5L", "2.5L-5L", "5L-10L", "10L-25L", "above_25L"]
    account_type: Literal["savings", "current"] = "savings"
    nominee_name: str | None = Field(default=None, max_length=120)
    nominee_relation: (
        Literal["spouse", "father", "mother", "son", "daughter", "brother", "sister", "other"] | None
    ) = None
    consent_kyc: bool
    consent_terms: bool

    @field_validator("pan")
    @classmethod
    def _pan(cls, v: str) -> str:
        from app.core.kyc import clean_pan

        return clean_pan(v)

    @field_validator("aadhaar")
    @classmethod
    def _aadhaar(cls, v: str) -> str:
        from app.core.kyc import clean_aadhaar

        return clean_aadhaar(v)

    @field_validator("pincode")
    @classmethod
    def _pin(cls, v: str) -> str:
        from app.core.kyc import clean_pincode

        return clean_pincode(v)

    @field_validator("state")
    @classmethod
    def _state(cls, v: str) -> str:
        from app.core.kyc import INDIAN_STATES

        if v not in INDIAN_STATES:
            raise ValueError("choose a state / union territory from the list")
        return v

    @field_validator("date_of_birth")
    @classmethod
    def _dob(cls, v: date) -> date:
        from app.core.kyc import age_on

        if not 18 <= age_on(v) <= 110:
            raise ValueError("you must be 18 or older to open this account")
        return v

    @field_validator("consent_kyc", "consent_terms")
    @classmethod
    def _consent(cls, v: bool) -> bool:
        if not v:
            raise ValueError("this declaration is required")
        return v


class LoginIn(BaseModel):
    """`identifier` = e-mail OR mobile number. `email` is still accepted for older clients."""

    identifier: str | None = Field(default=None, min_length=3, max_length=254)
    email: str | None = Field(default=None, max_length=254)
    password: str = Field(min_length=1, max_length=128)

    @property
    def login_id(self) -> str:
        return (self.identifier or self.email or "").strip()


class VerificationOut(BaseModel):
    verification_required: bool = True
    challenge_id: str
    channel: str = "sms"
    sent_to: str
    retry_after_s: int = 0
    message: str = ""


class VerifyPhoneIn(BaseModel):
    challenge_id: uuid.UUID
    otp: str = Field(pattern=r"^\d{6}$")


class ResendIn(BaseModel):
    challenge_id: uuid.UUID


class MeOut(BaseModel):
    full_name: str
    role: str
    email_masked: str
    phone_masked: str
    phone_verified: bool
    accounts: list[str]
    otp_channels: list[dict[str, str]]
    application: dict[str, Any] | None = None


class RefreshIn(BaseModel):
    refresh_token: str


class TokenOut(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"  # noqa: S105 - OAuth2 token type, not a secret
    role: str
    accounts: list[str]
    full_name: str


# ------------------------------------------------------------------ transactions
class CheckIn(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True)

    amount: float = Field(gt=0, le=10_00_00_000, description="Amount in INR (Rs.)")
    type: TxnType
    sender_acct: str = Field(pattern=ACCT_PATTERN)
    receiver_acct: str = Field(pattern=ACCT_PATTERN)
    location: str | None = Field(default=None, max_length=80)
    device_id: str | None = Field(default=None, max_length=80, pattern=r"^[\w.:-]*$")
    client_txn_id: uuid.UUID | None = Field(default=None, description="Idempotency key (optional)")

    @field_validator("amount")
    @classmethod
    def _paise(cls, v: float) -> float:
        return round(v, 2)

    @field_validator("receiver_acct")
    @classmethod
    def _not_self(cls, v: str, info: Any) -> str:
        if info.data.get("sender_acct") == v:
            raise ValueError("receiver must differ from sender")
        return v


class Breakdown(BaseModel):
    ml: float
    anomaly: float
    behavioral: float | None
    context: float | None
    rag: float | None
    network: float | None
    stacker_v1: float
    final: float


class CheckOut(BaseModel):
    txn_id: str
    decision: Literal["APPROVE", "STEP_UP", "REVIEW"]
    final_score: float | None  # None for customers: model internals are staff-only
    status: str
    breakdown: Breakdown | None
    latency_ms: dict[str, float]
    degraded: list[str]
    path: str | None
    model_version: str
    shap_top: list[dict[str, Any]]
    agents: list[dict[str, Any]]
    rules: list[dict[str, Any]]
    explanation_stream: str
    write_path: str = "redis"
    idempotent_replay: bool = False


class OtpIn(BaseModel):
    otp: str = Field(pattern=r"^\d{6}$")


class OtpSendIn(BaseModel):
    """`contact` = the mobile number or e-mail the customer types; it must match the account holder's
    registered contact. (`channel` alone is still accepted.)"""

    contact: str | None = Field(default=None, min_length=5, max_length=254)
    channel: Literal["sms", "email"] | None = None


class ApplicationDecisionIn(BaseModel):
    decision: Literal["approve", "reject"]
    reason: str | None = Field(default=None, max_length=300)


# ------------------------------------------------------------------ cases / rules / settings
class LabelIn(BaseModel):
    label: Literal["fraud", "legit", "escalate"]
    comment: str | None = Field(default=None, max_length=2000)


class RuleIn(BaseModel):
    name: str = Field(min_length=3, max_length=80, pattern=r"^[\w.-]+$")
    kind: Literal[
        "sender_blacklist",
        "receiver_blacklist",
        "device_blacklist",
        "velocity",
        "amount_cap",
        "type_amount_cap",
    ]
    params: dict[str, Any] = Field(default_factory=dict)
    action: Literal["APPROVE", "STEP_UP", "REVIEW"] = "REVIEW"
    enabled: bool = True

    @field_validator("params")
    @classmethod
    def _params(cls, v: dict[str, Any], info: Any) -> dict[str, Any]:
        kind = info.data.get("kind")
        if kind and kind.endswith("blacklist"):
            vals = v.get("values", [])
            if not isinstance(vals, list) or not all(isinstance(x, str) for x in vals):
                raise ValueError("params.values must be a list of strings")
        elif kind == "velocity" and not isinstance(v.get("max_per_hour"), int):
            raise ValueError("params.max_per_hour (int) required")
        elif kind in ("amount_cap", "type_amount_cap") and not isinstance(v.get("max_amount"), int | float):
            raise ValueError("params.max_amount required")
        return v


class RulePatch(BaseModel):
    params: dict[str, Any] | None = None
    action: Literal["APPROVE", "STEP_UP", "REVIEW"] | None = None
    enabled: bool | None = None


class SettingsIn(BaseModel):
    approve_below: float = Field(ge=0.01, le=0.99)
    review_at: float = Field(ge=0.02, le=1.0)
    cost_review_inr: float = Field(default=150, ge=0)
    cost_stepup_inr: float = Field(default=5, ge=0)
    fraud_loss_fraction: float = Field(default=1.0, ge=0, le=1)
    reranker_enabled: bool = False
    llm_enabled: bool = True

    @field_validator("review_at")
    @classmethod
    def _order(cls, v: float, info: Any) -> float:
        if v <= info.data.get("approve_below", 0):
            raise ValueError("review_at must be greater than approve_below")
        return v
