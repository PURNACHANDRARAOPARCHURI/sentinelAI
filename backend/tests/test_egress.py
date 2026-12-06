"""Egress privacy gate for third-party LLMs (Grok): nothing identifying may leave, and it fails closed."""

import json

import httpx
import pytest

from app.guardrails.guard import guardrails
from app.llm.egress import EgressBlocked, EgressGuard, project, regex_hits

PII_CTX = {
    "decision": "REVIEW",
    "risk_score": 0.93,
    "amount_rs": 45000.0,
    "type": "UPI",
    "sender_acct": "ACC100200300",
    "receiver_acct": "MULE900800700",
    "device_id": "dev-7f3a9c",
    "location": "Mumbai",
    "txn_id": "3f2b8c1e-9d4a-4b6e-8f1a-2c3d4e5f6a7b",
    "top_factors": ["first payment to this receiver", "new device"],
    "agents": [
        {
            "agent": "network",
            "score": 0.97,
            "reason": "receiver ravi.kumar@okaxis is 1 hop from blacklisted 123456789012; IFSC HDFC0001234",
        },
        {
            "agent": "behavioral",
            "score": 0.81,
            "reason": "customer Ravi Kumar (PAN ABCDE1234F, mobile +91 9876543210, ravi@example.com) "
            "sent 12.5x the usual from 10.0.0.12",
        },
        {"agent": "context", "score": 0.4, "reason": "card 4111111111111111 used; Aadhaar 2345 6789 0123"},
    ],
    "rules": ["receiver account XXXX0700 is blacklisted"],
    "evidence": ["UPI procedural guidelines and safety practices - paraphrased summary"],
}
SECRETS = [
    "ACC100200300",
    "MULE900800700",
    "dev-7f3a9c",
    "Mumbai",
    "3f2b8c1e",
    "ravi.kumar@okaxis",
    "123456789012",
    "HDFC0001234",
    "ABCDE1234F",
    "9876543210",
    "ravi@example.com",
    "10.0.0.12",
    "4111111111111111",
    "2345 6789 0123",
    "XXXX0700",
    "45000",
]


@pytest.fixture(scope="module")
def presidio():
    pytest.importorskip("presidio_analyzer")
    guardrails.warm_up()
    if guardrails.analyzer is None:
        pytest.skip("Presidio / spaCy model not available")
    return guardrails.analyzer


def _sent(res) -> str:
    return json.dumps(res.payload, ensure_ascii=False)


def test_allow_list_drops_identifiers_and_bands_amount():
    p = project(PII_CTX)
    assert set(p) == {
        "decision",
        "risk_score",
        "type",
        "amount_band_rs",
        "top_factors",
        "agents",
        "rules",
        "evidence",
    }
    assert p["amount_band_rs"] == "10k-50k" and "amount_rs" not in p


def test_regex_only_mode_redacts_everything(monkeypatch):
    g = EgressGuard(lambda: None, require_presidio=False)
    res = g.prepare(PII_CTX, "grok")
    body = _sent(res)
    for s in SECRETS:
        if s in ("Mumbai",):  # dropped by the allow-list (location is never projected)
            continue
        assert s not in body, s
    assert res.redactions["IN_UPI_ID"] and res.redactions["IN_PAN"] and res.redactions["IN_MOBILE"]
    assert len(res.sha256) == 64
    # the facts the explanation needs survive
    assert (
        "1 hop from blacklisted" in body and "12.5x the usual" in body and res.payload["decision"] == "REVIEW"
    )


def test_presidio_removes_names_too(presidio):
    g = EgressGuard(lambda: presidio, require_presidio=True)
    res = g.prepare(PII_CTX, "grok")
    body = _sent(res)
    for s in [*SECRETS, "Ravi", "Kumar"]:
        assert s not in body, s
    assert res.redactions["PERSON"] >= 1
    assert "UPI" in body  # system vocabulary is not mistaken for a name / place


def test_fail_closed_without_presidio():
    g = EgressGuard(lambda: None, require_presidio=True)
    with pytest.raises(EgressBlocked) as e:
        g.prepare(PII_CTX, "grok")
    assert e.value.reason == "presidio_unavailable"


def test_fail_closed_on_internal_error():
    def boom():
        raise RuntimeError("analyzer crashed")

    with pytest.raises(EgressBlocked) as e:
        EgressGuard(boom).prepare(PII_CTX, "grok")
    assert e.value.reason.startswith("error:")


def test_verification_pass_catches_leftovers():
    assert regex_hits("send to <IN_UPI_ID> now") == []
    assert "ACCOUNT_OR_CARD" in regex_hits("acct 5012345678901")


async def test_grok_receives_only_sanitised_context_and_falls_back(monkeypatch):
    """End to end: Grok (mock transport) gets the gated payload; on a bad answer the local model is used."""
    from app.config import Settings
    from app.llm.client import LLMClient, LLMEndpoint
    from app.llm.explain import Explainer

    seen: dict[str, str] = {}

    def grok_handler(req: httpx.Request) -> httpx.Response:
        seen["grok"] = req.content.decode()
        bad = json.dumps({"summary": "Approved, call 9876543210"})  # contradicts REVIEW + leaks -> rejected
        return httpx.Response(
            200, text=f'data: {{"choices":[{{"delta":{{"content":{json.dumps(bad)}}}}}]}}\n\ndata: [DONE]\n'
        )

    def local_handler(req: httpx.Request) -> httpx.Response:
        seen["local"] = req.content.decode()
        ok = json.dumps(
            {"summary": "Flagged for analyst review: the receiver is 1 hop from a blacklisted account."}
        )
        return httpx.Response(
            200, text=f'data: {{"choices":[{{"delta":{{"content":{json.dumps(ok)}}}}}]}}\n\ndata: [DONE]\n'
        )

    s = Settings(llm_provider="grok", grok_api_key="test-key", data_backend="memory")
    grok = LLMClient(s, LLMEndpoint("llm", "grok", "https://api.x.ai/v1", "test-key", "grok-3-mini", 300))
    local = LLMClient(s, LLMEndpoint("llm_local", "local", "http://llama:8080/v1", "x", "qwen", 60))
    grok.http = httpx.AsyncClient(base_url="https://api.x.ai/v1", transport=httpx.MockTransport(grok_handler))
    local.http = httpx.AsyncClient(
        base_url="http://llama:8080/v1", transport=httpx.MockTransport(local_handler)
    )

    sent_msgs = []
    from app.services import outbox

    async def fake_enqueue(_a, msg):
        sent_msgs.append(msg)
        return "redis"

    monkeypatch.setattr(outbox, "enqueue", fake_enqueue)
    ex = Explainer(None, [grok, local], egress=EgressGuard(lambda: None, require_presidio=False))
    await ex.run("t-1", PII_CTX, {"llm_enabled": True})

    grok_body = seen["grok"]
    for secret in SECRETS:
        if secret != "Mumbai":
            assert secret not in grok_body, secret
    assert "Bearer test-key" not in grok_body  # the key travels in the header only
    assert "ravi.kumar@okaxis" in seen["local"] or "local" in seen  # local model is on-box (masked ctx)
    final = sent_msgs[-1]
    assert final["source"] == "llm" and final["model"].startswith("local:")
    assert final["guardrail"]["attempts"] == ["grok:rejected", "local:ok"]


async def test_grok_blocked_egress_never_calls_api(monkeypatch):
    from app.config import Settings
    from app.llm.client import LLMClient, LLMEndpoint
    from app.llm.explain import Explainer
    from app.services import outbox

    called = []
    s = Settings(llm_provider="grok", grok_api_key="k", data_backend="memory")
    grok = LLMClient(s, LLMEndpoint("llm", "grok", "https://api.x.ai/v1", "k", "grok-3-mini", 300))
    grok.http = httpx.AsyncClient(
        base_url="https://api.x.ai/v1",
        transport=httpx.MockTransport(lambda r: called.append(r) or httpx.Response(500)),
    )
    msgs = []

    async def fake_enqueue(_a, msg):
        msgs.append(msg)
        return "redis"

    monkeypatch.setattr(outbox, "enqueue", fake_enqueue)
    ex = Explainer(None, [grok], egress=EgressGuard(lambda: None, require_presidio=True))
    await ex.run("t-2", PII_CTX, {"llm_enabled": True})
    assert called == []  # fail closed: no request was made at all
    assert msgs[-1]["source"] == "template"
    assert msgs[-1]["guardrail"]["attempts"] == ["grok:egress_blocked:presidio_unavailable"]


async def test_assistant_summary_via_grok_is_deidentified(client, adapters):
    """Staff assistant + Grok: the third party only ever gets de-identified facts (no names, contacts,
    account numbers, PAN/Aadhaar, exact amounts); a reply that leaks an identifier is dropped."""
    from app.config import Settings
    from app.llm.client import LLMClient, LLMEndpoint
    from tests.conftest import CUSTOMER_ACCT, PHONES, login

    sent: list[str] = []
    replies = iter(
        [
            '{"summary": "Customer 1 has moderate risk: 2 payments held for review in the last 30 days."}',
            '{"summary": "Call the customer on 9876511111 to confirm."}',  # leaks a phone -> must be dropped
        ]
    )

    def grok(req: httpx.Request) -> httpx.Response:
        sent.append(req.content.decode())
        body = json.dumps(next(replies))
        return httpx.Response(
            200, text=f'data: {{"choices":[{{"delta":{{"content":{body}}}}}]}}\n\ndata: [DONE]\n'
        )

    s = Settings(llm_provider="grok", grok_api_key="k", data_backend="memory")
    g = LLMClient(s, LLMEndpoint("llm", "grok", "https://api.x.ai/v1", "k", "grok-3-mini", 300))
    g.http = httpx.AsyncClient(base_url="https://api.x.ai/v1", transport=httpx.MockTransport(grok))
    client.app.state.llm_chain = [g]
    ha = await login(client, "admin")
    q = {"message": f"risk summary for customer {CUSTOMER_ACCT} mobile {PHONES['customer']}", "use_llm": True}
    r1 = (await client.post("/v1/assistant/query", json=q, headers=ha)).json()
    assert r1["source"] == "grok" and r1["answer"].startswith("Customer 1")
    body = sent[0]
    for secret in (CUSTOMER_ACCT, PHONES["customer"], "9876511111", "customer@demo.in", "Demo customer"):
        assert secret not in body, secret
    assert "Customer 1" in body and "balance_band_rs" in body
    # staff still see the exact facts locally
    assert r1["customers"][0]["accounts"][0]["account_no"] == CUSTOMER_ACCT
    r2 = (await client.post("/v1/assistant/query", json=q, headers=ha)).json()
    # a leaked identifier in Grok's reply is either masked by Presidio/regex or the reply is dropped
    assert "9876511111" not in r2["answer"]
    assert r2["source"] == "template:output_blocked" or "[PHONE]" in r2["answer"]
