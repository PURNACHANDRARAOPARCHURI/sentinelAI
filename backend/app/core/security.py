"""argon2 password hashing, JWT access + rotating refresh tokens, RBAC dependencies."""

from __future__ import annotations

import secrets
import uuid
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import jwt
from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerifyMismatchError
from fastapi import Depends, Request
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from app.config import get_settings
from app.core.errors import Problem

_ph = PasswordHasher()  # argon2id, library defaults (t=3, m=64MiB, p=4)
_bearer = HTTPBearer(auto_error=False)
ALGO = "HS256"
ROLES = ("customer", "analyst", "admin")


def hash_password(pw: str) -> str:
    return _ph.hash(pw)


def verify_password(pw: str, hashed: str) -> bool:
    try:
        return _ph.verify(hashed, pw)
    except (VerifyMismatchError, InvalidHashError):
        return False


@dataclass
class Principal:
    user_id: uuid.UUID
    email: str
    role: str
    accounts: list[str] = field(default_factory=list)

    @property
    def actor(self) -> str:
        return f"{self.role}:{self.user_id}"

    def can_debit(self, acct: str) -> bool:
        """Only the OWNER of an account can debit it. Bank staff may hold a personal account and pay from it,
        but can never originate a payment from anyone else's account (segregation of duties)."""
        return acct in self.accounts


def create_access_token(user_id: uuid.UUID, email: str, role: str, accounts: list[str]) -> str:
    s = get_settings()
    now = datetime.now(UTC)
    payload = {
        "sub": str(user_id),
        "email": email,
        "role": role,
        "accts": accounts,
        "typ": "access",
        "iat": now,
        "exp": now + timedelta(minutes=s.jwt_access_ttl_min),
        "jti": secrets.token_hex(8),
    }
    return jwt.encode(payload, s.jwt_secret, algorithm=ALGO)


def create_refresh_token(user_id: uuid.UUID) -> tuple[str, str, datetime]:
    s = get_settings()
    jti = secrets.token_hex(16)
    exp = datetime.now(UTC) + timedelta(days=s.jwt_refresh_ttl_days)
    tok = jwt.encode(
        {"sub": str(user_id), "typ": "refresh", "jti": jti, "exp": exp}, s.jwt_secret, algorithm=ALGO
    )
    return tok, jti, exp


def decode(token: str, typ: str) -> dict[str, Any]:
    try:
        data = jwt.decode(token, get_settings().jwt_secret, algorithms=[ALGO])
    except jwt.ExpiredSignatureError as e:
        raise Problem(401, "Token expired", type_="/problems/auth") from e
    except jwt.PyJWTError as e:
        raise Problem(401, "Invalid token", type_="/problems/auth") from e
    if data.get("typ") != typ:
        raise Problem(401, "Wrong token type", type_="/problems/auth")
    return data


def principal_from_token(token: str) -> Principal:
    d = decode(token, "access")
    return Principal(uuid.UUID(d["sub"]), d.get("email", ""), d["role"], list(d.get("accts", [])))


async def current_user(
    request: Request, creds: HTTPAuthorizationCredentials | None = Depends(_bearer)
) -> Principal:
    token = (
        creds.credentials if creds else request.query_params.get("access_token")
    )  # EventSource can't set headers
    if not token:
        raise Problem(401, "Not authenticated", type_="/problems/auth")
    p = principal_from_token(token)
    request.state.principal = p
    return p


def require_role(*roles: str):
    async def _dep(p: Principal = Depends(current_user)) -> Principal:
        if p.role not in roles:
            raise Problem(403, "Forbidden", f"requires role: {', '.join(roles)}", type_="/problems/rbac")
        return p

    return _dep


analyst_or_admin = require_role("analyst", "admin")
admin_only = require_role("admin")
any_user = require_role(*ROLES)
