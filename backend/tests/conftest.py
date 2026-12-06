"""Test harness: whole app on the in-memory backend (SQLite + fakeredis + in-process Qdrant)."""

import os

os.environ.update(
    {
        "DATA_BACKEND": "memory",
        "LLM_PROVIDER": "none",
        "APP_ENV": "test",
        "JWT_SECRET": "test-secret-test-secret-test-secret-0123456789",
        "OUTBOX_WAKE_HOST": "127.0.0.1",
        "OUTBOX_WAKE_PORT": "1",
        "ARTIFACTS_DIR": "/nonexistent-artifacts",
    }
)

import json  # noqa: E402
import time  # noqa: E402
import uuid  # noqa: E402
from decimal import Decimal  # noqa: E402

import httpx  # noqa: E402
import pytest  # noqa: E402

from app.adapters.cache import OUTBOX_STREAM  # noqa: E402
from app.adapters.registry import build_adapters  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.core.security import hash_password  # noqa: E402
from app.db.models import Account, AccountGraphFeatures, Base, User  # noqa: E402
from app.scoring.bundle import HeuristicBundle, set_bundle  # noqa: E402
from app.services.config_cache import config_cache  # noqa: E402
from app.services.persistence import apply_message  # noqa: E402
from app.services.recent import recent  # noqa: E402

PASSWORD = "Sentinel@12345"
CUSTOMER_ACCT = "SB0000001111"  # account format: 2 letters + 10 digits
RECEIVER_ACCT = "SB0000002222"
MULE_ACCT = "MU0000009999"
POOR_ACCT = "SB0000003333"
PHONES = {"customer": "+919876511111", "analyst": "+919876522222", "admin": "+919876533333"}


@pytest.fixture
async def adapters():
    get_settings.cache_clear()
    a = build_adapters(get_settings())
    async with a.db.engine.begin() as c:
        await c.run_sync(Base.metadata.create_all)
    await a.vector.ensure_collections()
    set_bundle(HeuristicBundle())
    config_cache.loaded = False
    recent._d.clear()  # noqa: SLF001
    yield a
    await a.vector.close()
    await a.db.close()


@pytest.fixture
async def seeded(adapters):
    users = {}
    async with adapters.db.session() as s:
        for role in ("customer", "analyst", "admin"):
            u = User(
                id=uuid.uuid4(),
                email=f"{role}@demo.in",
                phone=PHONES[role],
                phone_verified=True,
                email_verified=True,
                password_hash=hash_password(PASSWORD),
                full_name=f"Demo {role}",
                role=role,
            )
            s.add(u)
            users[role] = u
        s.add(
            Account(
                account_no=CUSTOMER_ACCT,
                user_id=users["customer"].id,
                holder_name="Demo customer",
                balance=Decimal("100000"),
            )
        )
        s.add(
            Account(
                account_no=POOR_ACCT,
                user_id=users["customer"].id,
                holder_name="Demo customer",
                balance=Decimal("100"),
            )
        )
        s.add(Account(account_no=RECEIVER_ACCT, holder_name="Receiver", balance=Decimal("5000")))
        s.add(Account(account_no=MULE_ACCT, holder_name="Mule", balance=Decimal("10")))
        s.add(
            AccountGraphFeatures(
                account_no=MULE_ACCT,
                in_degree=18,
                fan_in_ratio=0.94,
                pass_through_ratio=0.93,
                hops_to_blacklist=1,
                unique_counterparties_24h=14,
                mule_score=0.95,
                gnn_score=0.9,
            )
        )
        await s.commit()
    old = time.time() - 400 * 86400
    await adapters.hot.hset_many(
        {
            f"feat:{CUSTOMER_ACCT}": {"balance": 100000.0, "created_ts": old},
            f"feat:{POOR_ACCT}": {"balance": 100000.0, "created_ts": old},  # stale hot balance on purpose
            f"gfeat:{MULE_ACCT}": {
                "in_degree": 18,
                "fan_in_ratio": 0.94,
                "pass_through_ratio": 0.93,
                "hops_to_blacklist": 1,
                "unique_counterparties_24h": 14,
                "mule_score": 0.95,
                "gnn_score": 0.9,
                "balance": 10,
            },
        }
    )
    return users


@pytest.fixture
async def client(adapters, seeded):
    from sse_starlette.sse import AppStatus

    from app.core.ratelimit import auth_limiter, txn_limiter
    from app.main import create_app

    AppStatus.should_exit_event = None  # sse-starlette binds a global event to the first loop
    auth_limiter.reset()
    txn_limiter.reset()
    app = create_app(adapters)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            c.app = app  # type: ignore[attr-defined]
            yield c


async def login(client, role: str) -> dict:
    r = await client.post("/auth/login", json={"email": f"{role}@demo.in", "password": PASSWORD})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['access_token']}"}


async def drain_outbox(adapters) -> int:
    """What the outbox-worker does, synchronously (tests only)."""
    entries = await adapters.hot.r.xrange(OUTBOX_STREAM)
    for _id, fields in entries:
        msg = json.loads(fields[b"data"])

        async def _apply(s, msg=msg):
            return await apply_message(s, msg)

        eff = await adapters.db.run(_apply)
        if eff.status and msg.get("txn_id"):
            recent.update(msg["txn_id"], status=eff.status)
    await adapters.hot.r.delete(OUTBOX_STREAM)
    return len(entries)
