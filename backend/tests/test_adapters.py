"""Adapter tests on the in-memory backend (SQLite + fakeredis + in-process Qdrant).

The same assertions run against managed/selfhost backends in tests/contract (marker: contract).
"""

import asyncio
import json
import time

import pytest
from sqlalchemy import text

from app.adapters.cache import OUTBOX_STREAM
from app.adapters.db import is_pooled, normalize_url
from app.adapters.ports import DatabasePort, HotStorePort, VectorPort
from app.adapters.registry import build_adapters
from app.adapters.resilience import CircuitBreaker, ServiceUnavailable
from app.adapters.vector import point_id
from app.config import Settings
from app.db.models import Base


@pytest.fixture
async def adapters():
    a = build_adapters(Settings(data_backend="memory"))
    async with a.db.engine.begin() as c:
        await c.run_sync(Base.metadata.create_all)
    await a.vector.ensure_collections()
    yield a
    await a.vector.close()
    await a.db.close()


def test_url_normalisation_for_neon():
    url, ssl = normalize_url("postgres://u:p@ep-x-pooler.ap-southeast-1.aws.neon.tech/db?sslmode=require")
    assert url.startswith("postgresql+asyncpg://") and "sslmode" not in url and ssl
    assert is_pooled(url)
    url2, ssl2 = normalize_url("postgresql://sentinel:sentinel@postgres:5432/sentinel")
    assert not ssl2 and not is_pooled(url2)


async def test_adapters_satisfy_ports(adapters):
    assert isinstance(adapters.db, DatabasePort)
    assert isinstance(adapters.hot, HotStorePort)
    assert isinstance(adapters.vector, VectorPort)


async def test_db_run_and_schema(adapters):
    async def q(s):
        return (await s.execute(text("SELECT count(*) FROM transactions"))).scalar_one()

    assert await adapters.db.run(q) == 0


async def test_hot_path_pipelines_and_outbox(adapters):
    hot = adapters.hot
    await hot.hset_many({"feat:A1": {"txn_count_24h": 3}, "gfeat:B1": {"mule_score": 0.9}})
    r = await hot.read_for_txn("A1", "B1", time.time())
    assert r.sender_features["txn_count_24h"] == "3"
    assert r.receiver_graph["mule_score"] == "0.9"
    assert r.velocity_1h == 1
    r2 = await hot.read_for_txn("A1", "B1", time.time())
    assert r2.velocity_1h == 2
    msg_id = await hot.write_for_txn("A1", {"last_amount": 10.5}, {"kind": "txn", "txn_id": "t1"})
    assert msg_id
    entries = await hot.r.xrange(OUTBOX_STREAM)
    assert json.loads(entries[-1][1][b"data"])["txn_id"] == "t1"


async def test_config_version_bumps(adapters):
    v1 = await adapters.hot.set_config("cfg:rules", [{"name": "cap"}])
    v2 = await adapters.hot.set_config("cfg:settings", {"approve_below": 0.3})
    assert v2 == v1 + 1
    assert (await adapters.hot.get_json("cfg:rules"))[0]["name"] == "cap"


async def test_vector_hybrid_search_and_case_payload_whitelist(adapters):
    e = adapters.embedder
    texts = [
        "mule account receives many small UPI credits then cash out",
        "customer liability zero for third party breach reported within three days",
    ]
    items = [
        {
            "id": point_id("doc", str(i)),
            "dense": e.dense([t])[0],
            "sparse": e.sparse([t])[0],
            "payload": {"source": "test", "title": "t", "section": str(i), "text": t},
        }
        for i, t in enumerate(texts)
    ]
    await adapters.vector.upsert_policy_chunks(items)
    q = "mule account cash out"
    hits = await adapters.vector.hybrid_policy_search(e.dense([q])[0], e.sparse_query(q), limit=2)
    assert hits and hits[0].payload["section"] == "0"

    await adapters.vector.upsert_case(
        "txn-1",
        e.dense(["fan-in mule ring"])[0],
        {"label": "fraud", "typology": "mule", "sender_acct": "SECRET"},
    )
    cases = await adapters.vector.similar_cases(e.dense(["mule ring"])[0], "fraud")
    assert cases and "sender_acct" not in cases[0].payload  # PII never stored


def test_point_ids_are_deterministic():
    assert point_id("a", "b") == point_id("a", "b") != point_id("a", "c")


async def test_circuit_breaker_timeout_opens_and_recovers():
    br = CircuitBreaker("svc", timeout_s=0.05, failure_threshold=2, cooldown_s=0.1)

    async def slow():
        await asyncio.sleep(1)

    async def fast():
        return 42

    for _ in range(2):
        with pytest.raises(ServiceUnavailable):
            await br.call(slow)
    with pytest.raises(ServiceUnavailable, match="circuit open"):
        await br.call(fast)
    await asyncio.sleep(0.12)
    assert await br.call(fast) == 42 and br.state == "closed"
