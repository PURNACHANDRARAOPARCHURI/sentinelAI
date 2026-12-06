"""Write-behind (step 11) from the API side.

Normal:      one Redis pipeline = HSET feat:{sender} + XADD stream:outbox   (durable before we answer)
Redis down:  background direct write to Neon via the same persistence code
Both down:   append to a local JSONL spool; a background loop drains it when either recovers
After XADD the API pokes the outbox-worker over the internal network (TCP connect, zero Redis cost)
so the worker can poll Upstash rarely while idle.
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import structlog

from app.adapters.resilience import ServiceUnavailable
from app.services import notify
from app.services.broadcaster import broadcaster
from app.services.persistence import apply_message
from app.services.recent import recent

log = structlog.get_logger()
SPOOL = Path(os.environ.get("OUTBOX_SPOOL", "data/spool/outbox.jsonl"))
WAKE_HOST = os.environ.get("OUTBOX_WAKE_HOST", "outbox-worker")
WAKE_PORT = int(os.environ.get("OUTBOX_WAKE_PORT", "8001"))
_bg: set[asyncio.Task] = set()


def _spawn(coro: Any) -> None:
    t = asyncio.create_task(coro)
    _bg.add(t)
    t.add_done_callback(_bg.discard)


async def _wake_worker() -> None:
    try:
        _, w = await asyncio.wait_for(asyncio.open_connection(WAKE_HOST, WAKE_PORT), timeout=0.3)
        w.close()
    except Exception:  # noqa: BLE001,S110 - purely an optimisation
        pass


async def apply_direct(adapters: Any, msg: dict[str, Any], attempts: int = 3) -> bool:
    delay = 0.5
    for _ in range(attempts):
        try:

            async def _do(s: Any) -> Any:
                return await apply_message(s, msg)

            eff = await adapters.db.run(_do, timeout_s=5)
            if eff.status:
                recent.update(msg["txn_id"], status=eff.status)
            for topic, ev, data in eff.events:
                broadcaster.publish(topic, ev, data)
            await notify.deliver(adapters, eff.emails)
            return True
        except ServiceUnavailable:
            await asyncio.sleep(delay)
            delay *= 2
    return False


def spool(msg: dict[str, Any]) -> None:
    SPOOL.parent.mkdir(parents=True, exist_ok=True)
    with SPOOL.open("a", encoding="utf-8") as f:
        f.write(json.dumps(msg, default=str) + "\n")
    log.warning("outbox_spooled_to_disk", txn_id=msg.get("txn_id"))


async def _direct_or_spool(adapters: Any, msg: dict[str, Any]) -> None:
    if not await apply_direct(adapters, msg):
        spool(msg)


async def enqueue_txn(
    adapters: Any, sender: str, profile: dict[str, Any], msg: dict[str, Any], degraded: set[str]
) -> str:
    """Returns the path used: redis | neon-direct."""
    if "redis" not in degraded:
        try:
            await adapters.hot.write_for_txn(sender, profile, msg)
            _spawn(_wake_worker())
            return "redis"
        except ServiceUnavailable:
            degraded.add("redis")
    _spawn(_direct_or_spool(adapters, msg))
    return "neon-direct"


async def enqueue(adapters: Any, msg: dict[str, Any]) -> str:
    try:
        await adapters.hot.xadd_outbox(msg)
        _spawn(_wake_worker())
        return "redis"
    except ServiceUnavailable:
        _spawn(_direct_or_spool(adapters, msg))
        return "neon-direct"


def _append_lines(lines: list[str]) -> None:
    with SPOOL.open("a", encoding="utf-8") as f:
        f.write("\n".join(lines) + "\n")


async def drain_spool_forever(adapters: Any, interval_s: float = 30) -> None:
    while True:
        await asyncio.sleep(interval_s)
        if not SPOOL.exists() or SPOOL.stat().st_size == 0:
            continue
        tmp = SPOOL.with_suffix(".draining")
        SPOOL.replace(tmp)
        lines = tmp.read_text(encoding="utf-8").splitlines()
        failed: list[str] = []
        for line in lines:
            msg = json.loads(line)
            try:
                await adapters.hot.xadd_outbox(msg)
            except ServiceUnavailable:
                if not await apply_direct(adapters, msg, attempts=1):
                    failed.append(line)
        if failed:
            await asyncio.to_thread(_append_lines, failed)  # file I/O off the event loop
        tmp.unlink(missing_ok=True)
        log.info("spool_drained", total=len(lines), remaining=len(failed))
