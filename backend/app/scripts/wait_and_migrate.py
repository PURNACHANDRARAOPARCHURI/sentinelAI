"""Container entry step: wait for the DB (Neon cold start / postgres boot), migrate, ensure Qdrant collections.

Design choice: never block API startup on a dependency. If Neon or Qdrant stays unreachable,
log it and exit 0 - the API starts in degraded mode (decisions still return, writes queue in
the Redis outbox) and the next restart / worker retries the migration.
"""

from __future__ import annotations

import asyncio
import subprocess  # noqa: S404 - fixed argv, no shell
import sys
import time

import structlog
from sqlalchemy import text

from app.adapters.db import SqlDatabase
from app.adapters.vector import VectorStore, make_qdrant_client
from app.config import get_settings

log = structlog.get_logger()


async def wait_for_db(url: str, deadline_s: float = 90) -> bool:
    db = SqlDatabase.postgres(url, pool_size=1, max_overflow=0, timeout_s=10, name="migrate")
    start, delay = time.monotonic(), 1.0
    try:
        while time.monotonic() - start < deadline_s:
            try:
                async with db.engine.connect() as c:
                    await c.execute(text("SELECT 1"))
                return True
            except Exception as e:  # noqa: BLE001
                log.info("db_not_ready", error=type(e).__name__, retry_in_s=delay)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 10)
        return False
    finally:
        await db.close()


async def ensure_qdrant() -> None:
    s = get_settings()
    vs = VectorStore(make_qdrant_client(s.qdrant_url, s.qdrant_api_key), timeout_s=30)
    try:
        await vs.ensure_collections()
        log.info("qdrant_collections_ready")
    except Exception as e:  # noqa: BLE001
        log.warning("qdrant_unavailable_at_startup", error=str(e))
    finally:
        await vs.close()


def main() -> int:
    s = get_settings()
    if s.data_backend == "memory":
        return 0
    if not s.database_direct_url:
        log.error("no_database_url_configured")
        return 0
    if asyncio.run(wait_for_db(s.database_direct_url)):
        rc = subprocess.call([sys.executable, "-m", "alembic", "upgrade", "head"])  # noqa: S603
        log.info("alembic_upgrade_finished", rc=rc)
    else:
        log.warning("db_unreachable_starting_api_in_degraded_mode")
    asyncio.run(ensure_qdrant())
    return 0


if __name__ == "__main__":
    sys.exit(main())
