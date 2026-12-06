"""Service health for /monitoring and /architecture.

Cost-aware probing:
  * Neon and Qdrant are probed only if there was traffic in the last 2 minutes
    (probing an idle Neon would keep the free-tier compute awake 24/7)
  * Redis health is passive (the per-transaction pipeline drives the breaker) + 1 meter read / 5 min
  * the local LLM is free to probe every 30 s
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

import structlog

from app.adapters.resilience import ServiceUnavailable
from app.observability.metrics import OUTBOX_PENDING, UPSTASH_MONTH

log = structlog.get_logger()


class HealthMonitor:
    def __init__(self, adapters: Any, llm: Any, pipeline: Any) -> None:
        self.a, self.llm, self.pipeline = adapters, llm, pipeline
        self.status: dict[str, dict[str, Any]] = {}
        self.upstash_usage: int | None = None
        self.outbox_pending: int | None = None
        self._last_meter = 0.0

    def _set(self, name: str, ok: bool, latency: float | None = None, note: str | None = None) -> None:
        self.status[name] = {
            "service": name,
            "status": "up" if ok else "down",
            "latency_ms": latency,
            "checked_at": time.time(),
            "note": note,
        }

    async def probe_once(self, force: bool = False) -> None:
        active = force or time.time() - self.pipeline.last_activity < 120
        if active:
            for name, port in (("neon", self.a.db), ("qdrant", self.a.vector)):
                try:
                    self._set(name, True, round(await port.ping(), 1))
                except ServiceUnavailable as e:
                    self._set(name, False, note=e.reason)
        if self.llm is not None and self.llm.enabled:
            try:
                self._set("llm", True, round(await self.llm.ping(), 1))
            except ServiceUnavailable as e:
                self._set("llm", False, note=e.reason)
        br = self.a.hot.breaker
        self._set("redis", not br.is_open, br.last_latency_ms and round(br.last_latency_ms, 1), br.last_error)
        if force or time.monotonic() - self._last_meter > 300:
            self._last_meter = time.monotonic()
            try:
                await self.a.hot.flush_meter()
                self.upstash_usage = await self.a.hot.month_usage()
                UPSTASH_MONTH.set(self.upstash_usage or 0)
                r = self.a.hot.r
                info = await self.a.hot.breaker.call(lambda: r.xinfo_groups("stream:outbox"))
                self.outbox_pending = sum(int(g.get("pending", 0)) + int(g.get("lag", 0) or 0) for g in info)
                OUTBOX_PENDING.set(self.outbox_pending)
            except Exception as e:  # noqa: BLE001 - stream/group may not exist yet (first boot)
                log.debug("outbox_stats_unavailable", error=type(e).__name__)

    async def run_forever(self, active_interval_s: float = 10, idle_interval_s: float = 30) -> None:
        """Probe every 10 s while there is traffic (so an outage shows up as a `degraded` flag quickly);
        idle probes skip Neon/Qdrant entirely (see probe_once), so a quiet system lets Neon sleep."""
        while True:
            try:
                await self.probe_once()
            except Exception:  # noqa: BLE001
                log.exception("health_probe_failed")
            active = time.time() - self.pipeline.last_activity < 120
            await asyncio.sleep(active_interval_s if active else idle_interval_s)

    def snapshot(self) -> dict[str, Any]:
        s = self.a.settings
        breakers = {
            b.name: b.snapshot() for b in [*self.a.breakers(), *([self.llm.breaker] if self.llm else [])]
        }
        services = []
        for name, br_name in (
            ("neon", self.a.db.breaker.name),
            ("qdrant", "qdrant"),
            ("redis", self.a.hot.breaker.name),
            ("llm", "llm"),
        ):
            st = self.status.get(name, {"service": name, "status": "unknown", "latency_ms": None})
            b = breakers.get(br_name, {})
            services.append(
                {
                    **st,
                    "provider": br_name,
                    "breaker": b.get("state"),
                    "degraded": b.get("state") == "open" or st.get("status") == "down",
                }
            )
        budget = s.upstash_monthly_command_budget
        return {
            "mode": s.data_backend,
            "services": services,
            "upstash": {
                "used": self.upstash_usage,
                "budget": budget,
                "pct": round(self.upstash_usage / budget, 4) if self.upstash_usage and budget else None,
                "alert": bool(self.upstash_usage and self.upstash_usage > 0.8 * budget),
                "metered": s.is_managed,
            },
            "outbox_pending": self.outbox_pending,
        }
