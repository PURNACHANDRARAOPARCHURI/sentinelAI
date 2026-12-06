"""End-to-end API tests on the in-memory backend."""

import json
import time
import uuid

from sqlalchemy import select

from app.adapters.cache import OUTBOX_STREAM
from app.db.models import Account, ReviewCase, Transaction
from tests.conftest import CUSTOMER_ACCT, MULE_ACCT, POOR_ACCT, RECEIVER_ACCT, drain_outbox, login


def _txn(amount=850.0, receiver=RECEIVER_ACCT, sender=CUSTOMER_ACCT, **kw):
    return {
        "amount": amount,
        "type": "UPI",
        "sender_acct": sender,
        "receiver_acct": receiver,
        "location": "Mumbai",
        "device_id": "dev-1",
        **kw,
    }


async def test_validation_is_rfc7807(client):
    h = await login(client, "customer")
    r = await client.post("/v1/transactions/check", json={**_txn(), "amount": -5}, headers=h)
    assert r.status_code == 422
    assert r.headers["content-type"].startswith("application/problem+json")
    assert r.json()["title"] == "Validation failed"


async def test_rbac(client):
    h = await login(client, "customer")
    assert (await client.get("/v1/queue", headers=h)).status_code == 403
    assert (await client.get("/v1/rules", headers=h)).status_code == 403
    assert (await client.get("/v1/queue")).status_code == 401
    # customers cannot debit someone else's account
    r = await client.post(
        "/v1/transactions/check", json=_txn(sender=RECEIVER_ACCT, receiver=CUSTOMER_ACCT), headers=h
    )
    assert r.status_code == 403


async def test_normal_txn_fast_path_and_execution(client, adapters):
    h = await login(client, "customer")
    t = time.perf_counter()
    r = await client.post("/v1/transactions/check", json=_txn(), headers=h)
    elapsed = time.perf_counter() - t
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["decision"] == "APPROVE"
    assert elapsed < 0.5
    assert body["status"] == "PENDING_EXECUTION"
    # customers see the outcome, never the model internals
    assert body["final_score"] is None and body["breakdown"] is None and body["path"] is None
    assert body["agents"] == [] and set(body["latency_ms"]) == {"total"}
    assert all(set(s) == {"label"} for s in body["shap_top"])
    # staff see everything
    ha = await login(client, "analyst")
    full = (await client.get(f"/v1/transactions/{body['txn_id']}", headers=ha)).json()
    assert full["path"] == "fast" and isinstance(full["final_score"], float)
    assert {"feature_fetch", "ml_models", "stacker", "enqueue", "total"} <= set(full["latency_ms"])
    assert len(await adapters.hot.r.xrange(OUTBOX_STREAM)) == 1  # decision returned before persistence

    assert await drain_outbox(adapters) == 1  # fast path: txn only (no LLM)
    r2 = await client.get(f"/v1/transactions/{body['txn_id']}", headers=h)
    assert r2.json()["status"] == "COMPLETED"
    async with adapters.db.session() as s:
        assert float((await s.get(Account, CUSTOMER_ACCT)).balance) == 100000 - 850


async def test_outbox_replay_is_idempotent(client, adapters):
    h = await login(client, "customer")
    body = (await client.post("/v1/transactions/check", json=_txn(amount=1000), headers=h)).json()
    entries = await adapters.hot.r.xrange(OUTBOX_STREAM)
    await drain_outbox(adapters)
    for _id, fields in entries:  # deliver the same messages again
        await adapters.hot.r.xadd(OUTBOX_STREAM, fields)
    await drain_outbox(adapters)
    async with adapters.db.session() as s:
        assert float((await s.get(Account, CUSTOMER_ACCT)).balance) == 99000
        n = len(
            (await s.execute(select(Transaction).where(Transaction.id == uuid.UUID(body["txn_id"])))).all()
        )
    assert n == 1


async def test_client_idempotency_key(client):
    h = await login(client, "customer")
    key = str(uuid.uuid4())
    a = (await client.post("/v1/transactions/check", json=_txn(client_txn_id=key), headers=h)).json()
    b = (await client.post("/v1/transactions/check", json=_txn(client_txn_id=key), headers=h)).json()
    assert a["txn_id"] == b["txn_id"] == key and b["idempotent_replay"]


async def test_insufficient_funds_fails(client, adapters):
    h = await login(client, "customer")
    body = (
        await client.post("/v1/transactions/check", json=_txn(amount=500, sender=POOR_ACCT), headers=h)
    ).json()
    assert body["decision"] == "APPROVE"
    await drain_outbox(adapters)
    r = await client.get(f"/v1/transactions/{body['txn_id']}", headers=h)
    assert r.json()["status"] == "FAILED" and r.json()["failure_reason"] == "insufficient funds"


async def test_mule_receiver_triggers_network_agent_and_case(client, adapters):
    h = await login(client, "customer")
    t = time.perf_counter()
    body = (
        await client.post("/v1/transactions/check", json=_txn(amount=25000, receiver=MULE_ACCT), headers=h)
    ).json()
    assert time.perf_counter() - t < 2.0
    assert body["decision"] in ("STEP_UP", "REVIEW")
    assert body["agents"] == []  # customer view
    ha = await login(client, "analyst")
    body = (await client.get(f"/v1/transactions/{body['txn_id']}", headers=ha)).json()  # staff view
    assert body["path"] == "agents"
    net = next(a for a in body["agents"] if a["agent"] == "network")
    assert net["score"] > 0.8
    assert "blacklisted" in net["reason"] or "fan-in" in net["reason"] or "pass-through" in net["reason"]
    await drain_outbox(adapters)

    # analyst flow: queue -> case -> network graph -> label fraud -> case_memory
    if body["decision"] == "REVIEW":
        q = (await client.get("/v1/queue", headers=ha)).json()["items"]
        case = next(c for c in q if c["txn_id"] == body["txn_id"])
    else:  # STEP_UP: open a case manually so the label path is still exercised
        async with adapters.db.session() as s:
            s.add(ReviewCase(id=uuid.uuid4(), txn_id=uuid.UUID(body["txn_id"]), priority=body["final_score"]))
            await s.commit()
        q = (await client.get("/v1/queue", headers=ha)).json()["items"]
        case = next(c for c in q if c["txn_id"] == body["txn_id"])
    detail = (await client.get(f"/v1/cases/{case['case_id']}", headers=ha)).json()
    assert len(detail["transaction"]["agents"]) == 4
    graph = (await client.get(f"/v1/transactions/{body['txn_id']}/network", headers=ha)).json()
    mule_node = next(e for e in graph["elements"] if e["data"].get("id") == MULE_ACCT)
    assert mule_node["data"]["flagged"]
    res = (
        await client.post(
            f"/v1/cases/{case['case_id']}/label", json={"label": "fraud", "comment": "mule ring"}, headers=ha
        )
    ).json()
    assert res["case_memory"] == "upserted" and res["txn_status"] == "BLOCKED"
    hits = await adapters.vector.similar_cases(
        adapters.embedder.dense(["receiver collects money mule"])[0], "fraud"
    )
    assert hits and "sender_acct" not in hits[0].payload


async def test_explanation_stream_final_event(client):
    h = await login(client, "customer")
    body = (
        await client.post("/v1/transactions/check", json=_txn(amount=25000, receiver=MULE_ACCT), headers=h)
    ).json()
    import asyncio

    await asyncio.sleep(0.1)
    async with client.stream("GET", f"/v1/transactions/{body['txn_id']}/explanation/stream", headers=h) as r:
        events = []
        async for line in r.aiter_lines():
            if line.startswith("event:"):
                events.append(line.split(":", 1)[1].strip())
            if line.startswith("data:") and events and events[-1] == "final":
                final = json.loads(line[5:])
                break
    assert "final" in events
    assert final["source"] == "template" and "risk score" in final["text"]


async def test_redis_down_still_decides(client, adapters):
    h = await login(client, "customer")
    br = adapters.hot.breaker
    br.state, br.opened_at, br.cooldown_s = "open", time.monotonic(), 999
    t = time.perf_counter()
    r = await client.post("/v1/transactions/check", json=_txn(), headers=h)
    assert r.status_code == 200 and time.perf_counter() - t < 5
    body = r.json()
    assert "redis" in body["degraded"] and body["write_path"] == "neon-direct"
    import asyncio

    await asyncio.sleep(0.3)  # direct write runs in background
    async with adapters.db.session() as s:
        assert await s.get(Transaction, uuid.UUID(body["txn_id"])) is not None


async def test_admin_rules_crud_invalidates_cache(client):
    h = await login(client, "admin")
    r = await client.post(
        "/v1/rules",
        json={
            "name": "block_mule",
            "kind": "receiver_blacklist",
            "params": {"values": [RECEIVER_ACCT]},
            "action": "REVIEW",
        },
        headers=h,
    )
    assert r.status_code == 201, r.text
    hc = await login(client, "customer")
    body = (await client.post("/v1/transactions/check", json=_txn(), headers=hc)).json()
    assert body["decision"] == "REVIEW" and body["rules"][0]["name"] == "block_mule"
    rid = r.json()["id"]
    assert (await client.patch(f"/v1/rules/{rid}", json={"enabled": False}, headers=h)).status_code == 200
    body = (await client.post("/v1/transactions/check", json=_txn(), headers=hc)).json()
    assert body["decision"] == "APPROVE"
    audit = (await client.get("/v1/audit", params={"action": "rule_update"}, headers=h)).json()["items"]
    assert audit


async def test_dashboard_and_architecture(client, adapters):
    hc = await login(client, "customer")
    for amt in (100, 200, 300):
        await client.post("/v1/transactions/check", json=_txn(amount=amt), headers=hc)
    await drain_outbox(adapters)
    ha = await login(client, "analyst")
    s = (await client.get("/v1/dashboard/summary", headers=ha)).json()
    assert s["kpis"]["transactions"] == 3
    ts = (await client.get("/v1/dashboard/timeseries", headers=ha)).json()
    assert ts["points"][0]["volume"] == 3
    arch = (await client.get("/v1/architecture", headers=hc)).json()
    assert len(arch["steps"]) == 13
