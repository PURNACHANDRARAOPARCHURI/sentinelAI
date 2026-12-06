"""graph-worker: rebuilds graph features at most every 60 s, only when new edges arrived.

The outbox-worker pokes port 8002 after persisting new transactions. Without pokes the worker
sleeps; a full rebuild is still forced every GRAPH_FULL_REBUILD_H hours. This keeps Neon's
free compute asleep when there is no traffic (scale-to-zero friendly).
"""

from __future__ import annotations

import asyncio
import os
import time

import structlog

from app.adapters.registry import build_adapters
from app.adapters.resilience import ServiceUnavailable
from app.core.logging import configure_logging
from app.graph.job import GraphJob
from app.workers.common import Wake, install_stop

log = structlog.get_logger()
INTERVAL_S = float(os.environ.get("GRAPH_INTERVAL_S", "60"))
FULL_REBUILD_S = float(os.environ.get("GRAPH_FULL_REBUILD_H", "6")) * 3600


async def main() -> None:
    configure_logging()
    a = build_adapters(direct=True)
    job = GraphJob(a)
    stop = asyncio.Event()
    install_stop(stop)
    wake = Wake(int(os.environ.get("GRAPH_WAKE_PORT", "8002")))
    await wake.start()
    dirty, last_run = True, 0.0  # build once at start
    log.info("graph_worker_started", interval_s=INTERVAL_S)
    while not stop.is_set():
        due = time.monotonic() - last_run >= INTERVAL_S
        if (dirty and due) or time.monotonic() - last_run >= FULL_REBUILD_S:
            try:
                await job.run_once()
                dirty = False
            except ServiceUnavailable as e:
                log.warning("graph_rebuild_deferred", reason=e.reason)
            except Exception:  # noqa: BLE001
                log.exception("graph_rebuild_failed")
            last_run = time.monotonic()
        if await wake.wait(INTERVAL_S):
            dirty = True
    await a.hot.close()
    await a.db.close()


if __name__ == "__main__":
    asyncio.run(main())
