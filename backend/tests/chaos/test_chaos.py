"""Chaos tests (section 12 acceptance criteria) against a RUNNING self-host stack.

    make selfhost && make seed-selfhost
    make chaos            # == cd backend && CHAOS=1 pytest -m chaos tests/chaos

For each dependency (postgres = "Neon", valkey = "Upstash", qdrant, llama) the test:
  1. stops the container (docker compose stop <svc>)
  2. sends real transactions through Caddy -> API
  3. asserts the decision still returns in < 5 s with the right `degraded` flag
  4. restarts the container and asserts every transaction is eventually persisted exactly once
     (outbox drained / spool replayed, no duplicates)
"""

import os
import subprocess
import time
import uuid

import httpx
import pytest

pytestmark = [
    pytest.mark.chaos,
    pytest.mark.skipif(os.environ.get("CHAOS") != "1", reason="set CHAOS=1 with a running selfhost stack"),
]

BASE = os.environ.get("CHAOS_BASE_URL", "https://localhost/api")
COMPOSE = ["docker", "compose", "--env-file", ".env.selfhost", "--profile", "selfhost"]
ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "../../.."))
CUSTOMER = {"email": "customer@sentinel.demo", "password": "Sentinel@123"}


def compose(*args: str) -> None:
    subprocess.run([*COMPOSE, *args], cwd=ROOT, check=True, capture_output=True)  # noqa: S603


def wait_healthy(client: httpx.Client, timeout_s: float = 90) -> None:
    end = time.time() + timeout_s
    while time.time() < end:
        try:
            if client.get("/healthz").status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(2)
    raise AssertionError("api not healthy")


@pytest.fixture(scope="module")
def client():
    with httpx.Client(base_url=BASE, verify=False, timeout=10) as c:  # noqa: S501 - Caddy internal CA on localhost
        wait_healthy(c)
        tok = c.post("/auth/login", json=CUSTOMER).json()
        c.headers["Authorization"] = f"Bearer {tok['access_token']}"
        c.accounts = tok["accounts"]  # type: ignore[attr-defined]
        yield c


def check(c: httpx.Client, receiver: str = "MR0000000001", amount: float = 640.0) -> tuple[dict, float]:
    body = {
        "amount": amount,
        "type": "UPI",
        "sender_acct": c.accounts[0],
        "receiver_acct": receiver,  # type: ignore[attr-defined]
        "location": "Mumbai",
        "device_id": "chaos-dev",
        "client_txn_id": str(uuid.uuid4()),
    }
    t = time.perf_counter()
    r = c.post("/v1/transactions/check", json=body)
    elapsed = time.perf_counter() - t
    assert r.status_code == 200, r.text
    return r.json(), elapsed


def persisted(c: httpx.Client, txn_ids: list[str], timeout_s: float = 120) -> None:
    """Every txn is in Neon exactly once (GET by id returns the persisted row, not the in-memory cache)."""
    end = time.time() + timeout_s
    pending = set(txn_ids)
    while pending and time.time() < end:
        for t in list(pending):
            r = c.get(f"/v1/transactions/{t}")
            if (
                r.status_code == 200
                and r.json().get("persisted", True)
                and r.json()["status"] != "PENDING_EXECUTION"
            ):
                pending.discard(t)
        time.sleep(3)
    assert not pending, f"not persisted after recovery: {pending}"
    listed = [x["txn_id"] for x in c.get("/v1/transactions", params={"limit": 200}).json()["items"]]
    for t in txn_ids:
        assert listed.count(t) == 1, f"duplicate or missing {t}"


@pytest.mark.parametrize("service,flag", [("postgres", "neon"), ("valkey", "redis"), ("qdrant", "qdrant")])
def test_dependency_down_still_decides_and_nothing_is_lost(client, service, flag):
    compose("stop", service)
    try:
        ids: list[str] = []
        flagged = False
        end = time.time() + 60  # Neon is off the hot path: the health probe (10 s) must notice it
        i = 0
        while time.time() < end and not (flagged and len(ids) >= 4):
            receiver = "MU0000000000" if i % 2 else "MR0000000001"  # mix fast path + agent path
            res, elapsed = check(client, receiver)
            assert (
                elapsed < 5.0
            ), f"{service} down: decision took {elapsed:.2f}s"  # EVERY decision, not just later ones
            ids.append(res["txn_id"])
            flagged |= flag in res["degraded"]
            i += 1
            time.sleep(2)
        assert flagged, f"`{flag}` never appeared in degraded while {service} was down"
        # (customers no longer see agent outputs; the `qdrant` degraded flag above is the customer-visible signal)
    finally:
        compose("start", service)
    wait_healthy(client)
    persisted(client, ids)


def test_llm_down_uses_template_explanation(client):
    compose("stop", "llama")
    try:
        res, elapsed = check(client, "MU0000000000", amount=4100)
        assert elapsed < 5.0
        with client.stream("GET", f"/v1/transactions/{res['txn_id']}/explanation/stream") as s:
            final = None
            for line in s.iter_lines():
                if line.startswith("data:") and '"source"' in line:
                    final = line
                    break
        assert final and '"template"' in final
    finally:
        compose("start", "llama")
