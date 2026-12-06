"""Outbox worker semantics: Neon outage -> nothing lost, drains after recovery, no duplicates; poison -> DLQ."""

import time
import uuid

from sqlalchemy import func, select

from app.db.models import Account, OutboxDeadLetter, Transaction
from app.workers.outbox_worker import OutboxWorker
from app.workers.scheduler import in_window
from tests.conftest import CUSTOMER_ACCT, RECEIVER_ACCT, login


def _txn(amount=1000.0):
    return {
        "amount": amount,
        "type": "UPI",
        "sender_acct": CUSTOMER_ACCT,
        "receiver_acct": RECEIVER_ACCT,
        "location": "Mumbai",
        "device_id": "dev-1",
    }


async def _count_txns(a):
    async with a.db.session() as s:
        return (await s.execute(select(func.count()).select_from(Transaction))).scalar_one()


async def test_neon_outage_then_recovery_no_loss_no_duplicates(client, adapters):
    h = await login(client, "customer")
    ids = [
        (await client.post("/v1/transactions/check", json=_txn(), headers=h)).json()["txn_id"]
        for _ in range(3)
    ]
    w = OutboxWorker(adapters, consumer="t1")
    await adapters.hot.outbox_ensure_group()

    br = adapters.db.breaker  # Neon down
    br.state, br.opened_at, br.cooldown_s = "open", time.monotonic(), 999
    entries = await adapters.hot.outbox_read("t1", 100)
    assert len(entries) >= 3
    assert await w.process(entries) == 0  # nothing acked while Neon is down
    assert await _count_txns(adapters) == 0

    br.state, br.failures = "closed", 0  # Neon back
    stale = await adapters.hot.outbox_claim_stale("t1", min_idle_ms=0)
    assert len(stale) == len(entries)  # every pending message is re-delivered
    assert await w.process(stale) == len(stale)
    assert await w.process(stale) == len(stale)  # duplicate delivery is harmless
    assert await _count_txns(adapters) == 3
    async with adapters.db.session() as s:
        assert float((await s.get(Account, CUSTOMER_ACCT)).balance) == 100000 - 3000
        statuses = {t.status for t in (await s.execute(select(Transaction))).scalars()}
    assert statuses == {"COMPLETED"} and len(ids) == 3


async def test_poison_message_goes_to_dead_letter(adapters, seeded):
    await adapters.hot.outbox_ensure_group()
    await adapters.hot.xadd_outbox({"kind": "bogus", "txn_id": str(uuid.uuid4())})
    w = OutboxWorker(adapters, consumer="t2")
    entries = await adapters.hot.outbox_read("t2", 10)
    assert await w.process(entries) == 1
    async with adapters.db.session() as s:
        assert (await s.execute(select(func.count()).select_from(OutboxDeadLetter))).scalar_one() == 1


def test_warmup_windows():
    from datetime import UTC, datetime

    t = datetime(2026, 1, 1, 10, 30, tzinfo=UTC)
    assert in_window("09:00-11:00", t)
    assert not in_window("11:00-12:00", t)
    assert in_window("22:00-02:00", datetime(2026, 1, 1, 1, 0, tzinfo=UTC))
    assert not in_window("", t)
