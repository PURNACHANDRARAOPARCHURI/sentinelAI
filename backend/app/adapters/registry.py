"""Composition root: the ONLY place that knows concrete adapter classes.

Selection by env var DATA_BACKEND:
    managed  -> Neon (pooled for API / direct for workers) + Upstash (metered) + Qdrant Cloud
    selfhost -> postgres:16 + valkey + qdrant containers (same code, different URLs)
    memory   -> SQLite + fakeredis + in-process Qdrant (unit tests only)
"""

from __future__ import annotations

from dataclasses import dataclass

import os

import structlog

from app.adapters.cache import HotStore, make_redis_client
from app.adapters.db import SqlDatabase
from app.adapters.embeddings import Embedder, FastEmbedder, HashEmbedder
from app.adapters.ports import DatabasePort, HotStorePort, VectorPort
from app.adapters.resilience import CircuitBreaker
from app.adapters.vector import VectorStore, make_qdrant_client
from app.config import Settings, get_settings

log = structlog.get_logger()


@dataclass
class Adapters:
    db: DatabasePort
    hot: HotStorePort
    vector: VectorPort
    embedder: Embedder
    settings: Settings

    def breakers(self) -> list[CircuitBreaker]:
        return [self.db.breaker, self.hot.breaker, self.vector.breaker]


_adapters: Adapters | None = None


def build_adapters(settings: Settings | None = None, *, direct: bool = False) -> Adapters:
    s = settings or get_settings()
    if s.data_backend == "memory":
        import fakeredis  # dev dependency only

        return Adapters(
            db=SqlDatabase.sqlite_memory(timeout_s=s.memory_db_timeout_s),
            hot=HotStore(fakeredis.aioredis.FakeRedis(), timeout_s=1.0, metered=False, name="valkey"),
            vector=VectorStore(make_qdrant_client(":memory:", None), timeout_s=5.0),
            embedder=HashEmbedder(),
            settings=s,
        )

    if not s.database_url or not s.redis_url:
        raise RuntimeError(
            "Set NEON_POOLED_URL/NEON_DIRECT_URL (or DATABASE_URL) and UPSTASH_REDIS_URL (or REDIS_URL)"
        )
    url = s.database_direct_url if direct else s.database_url
    db = SqlDatabase.postgres(
        url or "",
        pool_size=2 if direct else s.db_pool_size,
        max_overflow=1 if direct else s.db_max_overflow,
        pooled_prepared_statements=s.db_pooled_prepared_statements,
        timeout_s=s.neon_timeout_s,
        name="neon" if s.is_managed else "postgres",
    )
    hot = HotStore(
        make_redis_client(s.redis_url),
        timeout_s=s.redis_timeout_s,
        monthly_budget=s.upstash_monthly_command_budget,
        metered=s.is_managed,
        name="upstash" if s.is_managed else "valkey",
    )
    vec = VectorStore(make_qdrant_client(s.qdrant_url, s.qdrant_api_key), timeout_s=s.qdrant_timeout_s)
    embedder: Embedder
    embedder = make_embedder(s.embed_model_dir)
    log.info("embedder_ready", model=embedder.model_id)
    return Adapters(db, hot, vec, embedder, s)


def make_embedder(dense_dir: str | None) -> Embedder:
    """Fine-tuned model if configured and loadable -> stock bge-small -> hash (never crash the API).

    EMBEDDER=hash forces the hash embedder: DATA_BACKEND=memory always serves with it, so the demo image
    trains its RAG model with the same one."""
    if os.environ.get("EMBEDDER", "").lower() == "hash":
        return HashEmbedder()
    if dense_dir:
        try:
            return FastEmbedder(dense_dir)
        except Exception as e:  # noqa: BLE001
            log.error("finetuned_embedder_unavailable_using_stock", dir=dense_dir, error=str(e))
    try:
        return FastEmbedder()
    except Exception as e:  # noqa: BLE001 - degrade, never crash on a missing model download
        log.warning("fastembed_unavailable_using_hash_embedder", error=str(e))
        return HashEmbedder()


async def init_adapters(settings: Settings | None = None, *, direct: bool = False) -> Adapters:
    global _adapters
    _adapters = build_adapters(settings, direct=direct)
    return _adapters


def get_adapters() -> Adapters:
    if _adapters is None:
        raise RuntimeError("adapters not initialised")
    return _adapters


def set_adapters(a: Adapters | None) -> None:
    """Test hook (dependency injection)."""
    global _adapters
    _adapters = a


async def shutdown_adapters() -> None:
    global _adapters
    if _adapters:
        for closer in (_adapters.hot.close, _adapters.vector.close, _adapters.db.close):
            try:
                await closer()
            except Exception as e:  # noqa: BLE001
                log.warning("adapter_close_failed", error=str(e))
    _adapters = None
