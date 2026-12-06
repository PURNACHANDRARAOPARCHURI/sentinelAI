"""slowapi rate limiting.

Two limiters by design (cost-aware):
  * auth_limiter  - Redis storage (shared, survives restarts) for login/register/refresh/OTP:
                    low volume, brute-force sensitive.
  * txn_limiter   - in-process storage for /check: the API is a single instance, and keeping it
                    in-process keeps /check within the 8-commands-per-transaction Upstash budget.
"""

from __future__ import annotations

from slowapi import Limiter
from slowapi.util import get_remote_address
from starlette.requests import Request

from app.config import get_settings


def _user_or_ip(request: Request) -> str:
    p = getattr(request.state, "principal", None)
    return f"user:{p.user_id}" if p else f"ip:{get_remote_address(request)}"


def _redis_storage_uri() -> str:
    s = get_settings()
    if s.data_backend == "memory" or not s.redis_url:
        return "memory://"
    return s.redis_url  # limits supports redis:// and rediss://


auth_limiter = Limiter(
    key_func=get_remote_address,
    storage_uri=_redis_storage_uri(),
    in_memory_fallback_enabled=True,
    key_prefix="rl",
    headers_enabled=False,
)
txn_limiter = Limiter(key_func=_user_or_ip, storage_uri="memory://", key_prefix="rl")
