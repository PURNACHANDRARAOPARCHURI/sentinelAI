"""Timeout + circuit breaker used around every external call (section 5)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import TypeVar

from app.observability.metrics import SERVICE_LATENCY, SERVICE_UP

T = TypeVar("T")


class DomainError(Exception):
    """Business outcome raised inside a unit of work (e.g. 'email taken', 'not found').
    Passes through the breaker untouched and never counts as a dependency failure."""


class ServiceUnavailable(Exception):
    """Raised when a call fails, times out, or the breaker is open."""

    def __init__(self, service: str, reason: str):
        super().__init__(f"{service} unavailable: {reason}")
        self.service = service
        self.reason = reason


@dataclass
class CircuitBreaker:
    """CLOSED -> (N consecutive failures) -> OPEN -> (cooldown) -> HALF_OPEN -> 1 probe."""

    name: str
    timeout_s: float
    failure_threshold: int = 3
    cooldown_s: float = 15.0
    state: str = "closed"
    failures: int = 0
    opened_at: float = 0.0
    last_latency_ms: float | None = None
    last_error: str | None = None
    # data errors (constraint violations, bad SQL...) are bugs/poison messages, not outages:
    # they propagate unchanged and never open the circuit
    passthrough: tuple[type[BaseException], ...] = ()
    _probe_lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def is_open(self) -> bool:
        if self.state == "open" and time.monotonic() - self.opened_at >= self.cooldown_s:
            self.state = "half_open"
        return self.state == "open"

    def record_success(self, elapsed: float) -> None:
        self.failures = 0
        self.state = "closed"
        self.last_latency_ms = elapsed * 1000
        self.last_error = None
        SERVICE_UP.labels(self.name).set(1)
        SERVICE_LATENCY.labels(self.name).observe(elapsed)

    def record_failure(self, err: str) -> None:
        self.failures += 1
        self.last_error = err
        if self.state == "half_open" or self.failures >= self.failure_threshold:
            self.state = "open"
            self.opened_at = time.monotonic()
            SERVICE_UP.labels(self.name).set(0)

    async def call(self, fn: Callable[[], Awaitable[T]], timeout_s: float | None = None) -> T:
        if self.is_open:
            raise ServiceUnavailable(self.name, "circuit open")
        start = time.perf_counter()
        try:
            result = await asyncio.wait_for(fn(), timeout=timeout_s or self.timeout_s)
        except TimeoutError as e:
            self.record_failure("timeout")
            raise ServiceUnavailable(self.name, "timeout") from e
        except (ServiceUnavailable, DomainError):
            raise
        except Exception as e:  # noqa: BLE001 - any other driver error counts as a failure
            if self.passthrough and isinstance(e, self.passthrough):
                raise
            self.record_failure(type(e).__name__)
            raise ServiceUnavailable(self.name, type(e).__name__) from e
        self.record_success(time.perf_counter() - start)
        return result

    def snapshot(self) -> dict:
        return {
            "service": self.name,
            "state": "open" if self.is_open else self.state,
            "failures": self.failures,
            "last_latency_ms": round(self.last_latency_ms, 1) if self.last_latency_ms else None,
            "last_error": self.last_error,
        }
