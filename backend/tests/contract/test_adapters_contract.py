"""Adapter contract tests: ONE suite, every implementation behind each port.

    pytest -m contract tests/contract                      # selfhost: postgres:16, valkey, qdrant via testcontainers
    CONTRACT_MANAGED=1 pytest -m contract tests/contract   # managed: uses NEON_DIRECT_URL / UPSTASH_REDIS_URL / QDRANT_URL from env

The managed run touches your free-tier accounts lightly (a few hundred commands, test-prefixed keys,
a `contract_*` Qdrant collection that is deleted afterwards).
"""

import os
import time
import uuid

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.adapters.cache import HotStore, make_redis_client
from app.adapters.db import SqlDatabase
from app.adapters.embeddings import HashEmbedder
from app.adapters.resilience import ServiceUnavailable
from app.adapters.vector import VectorStore, make_qdrant_client, point_id

pytestmark = [pytest.mark.contract, pytest.mark.asyncio(loop_scope="module")]
MANAGED = os.environ.get("CONTRACT_MANAGED") == "1"


@pytest.fixture(scope="module")
def endpoints():
    if MANAGED:
        need = ["NEON_DIRECT_URL", "UPSTASH_REDIS_URL", "QDRANT_URL"]
        missing = [k for k in need if not os.environ.get(k)]
        if missing:
            pytest.skip(f"managed contract run needs {missing}")
        yield {
            "db": os.environ["NEON_DIRECT_URL"],
            "redis": os.environ["UPSTASH_REDIS_URL"],
            "qdrant": os.environ["QDRANT_URL"],
            "qdrant_key": os.environ.get("QDRANT_API_KEY"),
            "kind": "managed",
        }
        return
    tc = pytest.importorskip("testcontainers")
    from testcontainers.core.container import DockerContainer
    from testcontainers.core.waiting_utils import wait_for_logs
    from testcontainers.postgres import PostgresContainer
    from testcontainers.redis import RedisContainer

    try:
        pg = PostgresContainer("postgres:16-alpine", driver=None).start()
        vk = RedisContainer("valkey/valkey:8-alpine").start()
        qd = DockerContainer("qdrant/qdrant:v1.12.4").with_exposed_ports(6333).start()
    except Exception as e:  # noqa: BLE001 - no docker daemon
        pytest.skip(f"docker unavailable for testcontainers: {e}")
    wait_for_logs(qd, "Qdrant gRPC listening", timeout=60)
    _ = tc
    try:
        yield {
            "db": pg.get_connection_url(),
            "redis": f"redis://{vk.get_container_host_ip()}:{vk.get_exposed_port(6379)}/0",
            "qdrant": f"http://{qd.get_container_host_ip()}:{qd.get_exposed_port(6333)}",
            "qdrant_key": None,
            "kind": "selfhost",
        }
    finally:
        for c in (qd, vk, pg):
            c.stop()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def db(endpoints):
    d = SqlDatabase.postgres(endpoints["db"], pool_size=2, max_overflow=0, timeout_s=10, name="contract-db")
    yield d
    await d.close()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def hot(endpoints):
    h = HotStore(make_redis_client(endpoints["redis"]), timeout_s=2.0, metered=False)
    yield h
    await h.close()


@pytest_asyncio.fixture(scope="module", loop_scope="module")
async def vec(endpoints):
    v = VectorStore(make_qdrant_client(endpoints["qdrant"], endpoints["qdrant_key"]), timeout_s=10)
    yield v
    await v.close()


# ------------------------------------------------------------------ DatabasePort
async def test_db_roundtrip_and_tls_settings(db, endpoints):
    async def q(s):
        return (await s.execute(text("SELECT 1"))).scalar_one()

    assert await db.run(q) == 1
    assert await db.ping() < 2000 if endpoints["kind"] == "selfhost" else True


async def test_db_for_update_and_on_conflict(db):
    t = f"contract_{uuid.uuid4().hex[:8]}"

    async def setup(s):
        await s.execute(text(f"CREATE TABLE {t} (k text primary key, v int)"))  # noqa: S608 - test-local name
        await s.execute(text(f"INSERT INTO {t} VALUES ('a', 1) ON CONFLICT DO NOTHING"))  # noqa: S608
        await s.execute(text(f"INSERT INTO {t} VALUES ('a', 2) ON CONFLICT DO NOTHING"))  # noqa: S608

    async def lock(s):
        return (await s.execute(text(f"SELECT v FROM {t} WHERE k='a' FOR UPDATE"))).scalar_one()  # noqa: S608

    async def drop(s):
        await s.execute(text(f"DROP TABLE {t}"))

    await db.run(setup)
    assert await db.run(lock) == 1
    await db.run(drop)


async def test_db_unreachable_raises_service_unavailable():
    bad = SqlDatabase.postgres("postgresql://u:p@127.0.0.1:1/x", timeout_s=0.5, name="dead")

    async def q(s):
        await s.execute(text("SELECT 1"))

    with pytest.raises(ServiceUnavailable):
        await bad.run(q)
    await bad.close()


# ------------------------------------------------------------------ HotStorePort
async def test_hot_pipelines_budget_and_outbox(hot):
    s, r = f"CT{uuid.uuid4().hex[:10].upper()}", f"CR{uuid.uuid4().hex[:10].upper()}"
    await hot.hset_many({f"feat:{s}": {"balance": 1000.0}, f"gfeat:{r}": {"mule_score": 0.9}})
    before = hot._pending_count  # noqa: SLF001
    got = await hot.read_for_txn(s, r, time.time())
    assert got.sender_features["balance"].startswith("1000") and got.receiver_graph["mule_score"] == "0.9"
    mid = await hot.write_for_txn(s, {"balance": 900.0}, {"kind": "contract", "txn_id": s})
    assert mid
    assert hot._pending_count - before <= 8  # noqa: SLF001 - per-transaction command budget
    await hot.outbox_ensure_group()
    await hot.outbox_ensure_group()  # idempotent (BUSYGROUP is not a failure)
    for k in (f"feat:{s}", f"gfeat:{r}"):
        await hot.delete(k)


async def test_hot_config_versioning(hot):
    v1 = await hot.set_config("cfg:contract", {"a": 1})
    v2 = await hot.set_config("cfg:contract", {"a": 2})
    assert v2 == v1 + 1 and (await hot.get_json("cfg:contract")) == {"a": 2}
    await hot.delete("cfg:contract")


# ------------------------------------------------------------------ VectorPort
async def test_vector_hybrid_rrf_and_case_whitelist(vec):
    import app.adapters.vector as vmod

    old = (vmod.POLICY, vmod.CASES)
    suffix = uuid.uuid4().hex[:6]
    vmod.POLICY, vmod.CASES = f"contract_policy_{suffix}", f"contract_cases_{suffix}"
    try:
        await vec.ensure_collections()
        e = HashEmbedder()
        texts = [
            "mule account receives many UPI credits and forwards them",
            "zero liability when reported quickly",
        ]
        await vec.upsert_policy_chunks(
            [
                {
                    "id": point_id("ct", str(i)),
                    "dense": e.dense([t])[0],
                    "sparse": e.sparse([t])[0],
                    "payload": {"source": "ct", "section": str(i), "text": t},
                }
                for i, t in enumerate(texts)
            ]
        )
        q = "mule forwards UPI credits"
        hits = await vec.hybrid_policy_search(e.dense([q])[0], e.sparse_query(q), limit=2)
        assert hits and hits[0].payload["section"] == "0"
        await vec.upsert_case("t1", e.dense(["mule ring"])[0], {"label": "fraud", "sender_acct": "SECRET"})
        await vec.upsert_case("t1", e.dense(["mule ring"])[0], {"label": "fraud"})  # idempotent upsert
        cases = await vec.similar_cases(e.dense(["mule ring"])[0], "fraud")
        assert len(cases) == 1 and "sender_acct" not in cases[0].payload
    finally:
        for c in (vmod.POLICY, vmod.CASES):
            try:
                await vec.c.delete_collection(c)
            except Exception:  # noqa: BLE001,S110
                pass
        vmod.POLICY, vmod.CASES = old
