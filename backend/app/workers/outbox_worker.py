"""outbox-worker: drains stream:outbox into Neon (write-behind, step 11).

Guarantees
  * at-least-once delivery (consumer group, ack only after the DB commit)
  * effectively-once effects (persistence.apply_message is idempotent on txn_id)
  * Neon down -> nothing is acked; messages stay pending and are re-claimed (XAUTOCLAIM) after recovery
  * poison messages (non-transient errors, > MAX_DELIVERIES) -> outbox_dead_letter + ack
Cost (Upstash): 1 XREADGROUP + 1 XACK per batch; idle polling backs off to 60 s and the API
pokes the wake socket after every XADD, so idle months stay cheap.
"""

from __future__ import annotations

import asyncio
import os
import socket
from typing import Any

import structlog

from app.adapters.registry import build_adapters
from app.adapters.resilience import DomainError, ServiceUnavailable
from app.core.logging import configure_logging
from app.db.models import OutboxDeadLetter
from app.services import notify
from app.services.persistence import apply_message
from app.workers.common import Wake, install_stop, poke

log = structlog.get_logger()
MAX_DELIVERIES = 10
BATCH = 100
IDLE_MAX_S = float(os.environ.get("OUTBOX_IDLE_MAX_S", "60"))
GRAPH_WAKE = (
    os.environ.get("GRAPH_WAKE_HOST", "graph-worker"),
    int(os.environ.get("GRAPH_WAKE_PORT", "8002")),
)


class OutboxWorker:
    def __init__(self, adapters: Any, consumer: str | None = None) -> None:
        self.a = adapters
        self.consumer = consumer or f"{socket.gethostname()}-{os.getpid()}"
        self.processed = 0

    async def _apply(self, msg: dict[str, Any]) -> Any:
        async def _do(s: Any) -> Any:
            return await apply_message(s, msg)

        return await self.a.db.run(_do, timeout_s=10)

    async def _dead_letter(self, msg: dict[str, Any], err: str) -> None:
        async def _do(s: Any) -> None:
            s.add(OutboxDeadLetter(payload=msg, error=err[:2000]))

        await self.a.db.run(_do, timeout_s=10)
        log.error("outbox_dead_letter", txn_id=msg.get("txn_id"), error=err[:200])

    async def process(self, entries: list[tuple[str, dict[str, Any]]]) -> int:
        """Apply a batch; returns how many were acked. Stops at the first transient DB failure."""
        acks: list[str] = []
        emails: list[dict[str, str]] = []
        graph_dirty = False
        for mid, msg in entries:
            try:
                eff = await self._apply(msg)
            except ServiceUnavailable:
                log.warning("outbox_neon_unavailable_will_retry", pending=len(entries) - len(acks))
                break  # keep order; un-acked messages are re-claimed later
            except Exception as e:  # noqa: BLE001 - non-transient: count deliveries, then dead-letter
                counts = await self.a.hot.outbox_delivery_counts([mid])
                if counts.get(mid, 1) >= MAX_DELIVERIES or isinstance(
                    e, DomainError | ValueError | KeyError | TypeError
                ):
                    try:
                        await self._dead_letter(msg, f"{type(e).__name__}: {e}")
                        acks.append(mid)
                    except ServiceUnavailable:
                        break
                else:
                    log.warning("outbox_message_failed", error=type(e).__name__, txn_id=msg.get("txn_id"))
                continue
            acks.append(mid)
            emails += eff.emails
            graph_dirty |= msg.get("kind") == "txn" and not eff.duplicate
        await self.a.hot.outbox_ack(acks)
        self.processed += len(acks)
        await notify.deliver(self.a, emails)
        if graph_dirty:
            await poke(*GRAPH_WAKE)
        return len(acks)

    async def run(self, stop: asyncio.Event) -> None:
        wake = Wake(int(os.environ.get("OUTBOX_WAKE_PORT", "8001")))
        await wake.start()
        # server-side BLOCK only on real Valkey (free); Upstash bills idle polls, fakeredis blocks the loop
        blocking = self.a.settings.data_backend == "selfhost"
        idle = 0.5
        last_claim = 0.0
        while not stop.is_set():
            try:
                await self.a.hot.outbox_ensure_group()
                break
            except ServiceUnavailable:
                await asyncio.sleep(5)
        while not stop.is_set():
            try:
                loop_t = asyncio.get_running_loop().time()
                if loop_t - last_claim > 60:  # re-deliver anything stuck (crash / Neon outage)
                    last_claim = loop_t
                    stale = await self.a.hot.outbox_claim_stale(self.consumer)
                    if stale:
                        await self.process(stale)
                entries = await self.a.hot.outbox_read(self.consumer, BATCH, 5000 if blocking else None)
                if entries:
                    n = await self.process(entries)
                    idle = 0.5 if n == len(entries) else min(idle * 2, 30)  # Neon down -> back off
                    if n < len(entries):
                        await asyncio.sleep(idle)
                    continue
            except ServiceUnavailable as e:
                log.warning("outbox_redis_unavailable", reason=e.reason)
                idle = min(idle * 2, 30)
            if (
                not blocking
            ):  # Upstash / memory: sleep until poked or idle timeout (exponential up to IDLE_MAX_S)
                woke = await wake.wait(idle)
                idle = 0.5 if woke else min(idle * 2, IDLE_MAX_S)
            elif idle > 0.5:
                await asyncio.sleep(idle)


async def main() -> None:
    configure_logging()
    a = build_adapters(direct=True)
    stop = asyncio.Event()
    install_stop(stop)
    log.info("outbox_worker_started", mode=a.settings.data_backend)
    try:
        await OutboxWorker(a).run(stop)
    finally:
        await a.hot.close()
        await a.db.close()


if __name__ == "__main__":
    asyncio.run(main())
