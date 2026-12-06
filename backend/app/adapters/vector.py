"""Qdrant adapter (Qdrant Cloud free cluster or local container).

policy_chunks : dense "bge" (384, cosine) + sparse "bm25" (IDF), int8 scalar quantization always_ram, HNSW m=16
case_memory   : dense "bge" of a PII-masked case summary; payload has NO account numbers / personal data
"""

from __future__ import annotations

import time
import uuid
from dataclasses import dataclass
from typing import Any

from qdrant_client import AsyncQdrantClient, models

from app.adapters.embeddings import DENSE_DIM, SparseVec
from app.adapters.resilience import CircuitBreaker

POLICY = "policy_chunks"
CASES = "case_memory"
_NS = uuid.UUID("6f1b8f3e-3c55-4b55-9a3e-5e1d0c0a5e11")

# Whitelist: anything not listed is dropped before upsert (no PII can leak into Qdrant).
CASE_PAYLOAD_KEYS = {"label", "typology", "amount_band", "type", "month", "score_at_time", "summary"}


def point_id(*parts: str) -> str:
    """Deterministic UUIDv5 => re-ingesting the same chunk/case is an idempotent upsert."""
    return str(uuid.uuid5(_NS, "|".join(parts)))


@dataclass
class Hit:
    id: str
    score: float
    payload: dict[str, Any]


class VectorStore:
    def __init__(self, client: AsyncQdrantClient, *, timeout_s: float = 0.6, name: str = "qdrant") -> None:
        self.c = client
        # in-process client (dev server / tests / training featurizer) has a bug with the IDF modifier
        # on sparse vectors (KeyError in _rescore_idf); servers (Qdrant Cloud, container) are unaffected
        self.local = type(getattr(client, "_client", None)).__name__ == "AsyncQdrantLocal"
        self.breaker = CircuitBreaker(name=name, timeout_s=timeout_s, cooldown_s=20)

    async def ensure_collections(self) -> None:
        existing = {c.name for c in (await self.c.get_collections()).collections}
        quant = models.ScalarQuantization(
            scalar=models.ScalarQuantizationConfig(type=models.ScalarType.INT8, always_ram=True)
        )
        hnsw = models.HnswConfigDiff(m=16, ef_construct=100)
        if POLICY not in existing:
            await self.c.create_collection(
                POLICY,
                vectors_config={"bge": models.VectorParams(size=DENSE_DIM, distance=models.Distance.COSINE)},
                sparse_vectors_config={
                    "bm25": models.SparseVectorParams(modifier=None if self.local else models.Modifier.IDF)
                },
                quantization_config=quant,
                hnsw_config=hnsw,
            )
            await self.c.create_payload_index(POLICY, "source", models.PayloadSchemaType.KEYWORD)
        if CASES not in existing:
            await self.c.create_collection(
                CASES,
                vectors_config={"bge": models.VectorParams(size=DENSE_DIM, distance=models.Distance.COSINE)},
                quantization_config=quant,
                hnsw_config=hnsw,
            )
            await self.c.create_payload_index(CASES, "label", models.PayloadSchemaType.KEYWORD)

    # ---------------------------------------------------------------- queries
    async def hybrid_policy_search(self, dense: list[float], sparse: SparseVec, limit: int = 5) -> list[Hit]:
        async def _q() -> Any:
            return await self.c.query_points(
                POLICY,
                prefetch=[
                    models.Prefetch(query=dense, using="bge", limit=20),
                    models.Prefetch(
                        query=models.SparseVector(indices=sparse.indices, values=sparse.values),
                        using="bm25",
                        limit=20,
                    ),
                ],
                query=models.FusionQuery(fusion=models.Fusion.RRF),
                limit=limit,
                with_payload=True,
            )

        res = await self.breaker.call(_q)
        return [Hit(str(p.id), float(p.score), p.payload or {}) for p in res.points]

    async def similar_cases(self, dense: list[float], label: str, limit: int = 3) -> list[Hit]:
        async def _q() -> Any:
            return await self.c.query_points(
                CASES,
                query=dense,
                using="bge",
                limit=limit,
                with_payload=True,
                query_filter=models.Filter(
                    must=[models.FieldCondition(key="label", match=models.MatchValue(value=label))]
                ),
            )

        res = await self.breaker.call(_q)
        return [Hit(str(p.id), float(p.score), p.payload or {}) for p in res.points]

    # ---------------------------------------------------------------- writes
    async def upsert_policy_chunks(self, items: list[dict[str, Any]]) -> None:
        points = [
            models.PointStruct(
                id=it["id"],
                vector={
                    "bge": it["dense"],
                    "bm25": models.SparseVector(indices=it["sparse"].indices, values=it["sparse"].values),
                },
                payload=it["payload"],
            )
            for it in items
        ]
        await self.breaker.call(lambda: self.c.upsert(POLICY, points=points, wait=True), timeout_s=60)

    async def upsert_case(self, case_key: str, dense: list[float], payload: dict[str, Any]) -> str:
        safe = {k: v for k, v in payload.items() if k in CASE_PAYLOAD_KEYS}
        pid = point_id("case", case_key)
        await self.breaker.call(
            lambda: self.c.upsert(
                CASES, points=[models.PointStruct(id=pid, vector={"bge": dense}, payload=safe)], wait=True
            ),
            timeout_s=5,
        )
        return pid

    async def ping(self) -> float:
        start = time.perf_counter()
        await self.breaker.call(self.c.get_collections, timeout_s=5)
        return (time.perf_counter() - start) * 1000

    async def close(self) -> None:
        await self.c.close()


def make_qdrant_client(url: str, api_key: str | None) -> AsyncQdrantClient:
    if url == ":memory:":
        return AsyncQdrantClient(location=":memory:")
    return AsyncQdrantClient(url=url, api_key=api_key or None, timeout=5, prefer_grpc=False)
