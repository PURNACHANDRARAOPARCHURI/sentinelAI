"""Google Gemini as the explanation provider: same chain, same egress privacy gate as Grok."""

import json

import httpx
import pytest

from app.config import Settings
from app.llm.client import LLMClient, LLMEndpoint, endpoints_from_settings
from app.llm.egress import EgressGuard
from app.llm.explain import Explainer
from tests.test_egress import PII_CTX, SECRETS

GEMINI_URL = "https://generativelanguage.googleapis.com/v1beta/openai"


def test_gemini_chain_falls_back_to_local_then_template():
    s = Settings(llm_provider="gemini", gemini_api_key="k", data_backend="memory")
    chain = endpoints_from_settings(s)
    assert [e.provider for e in chain] == ["gemini", "local"]
    assert chain[0].base_url == GEMINI_URL and chain[0].third_party and not chain[1].third_party


def test_gemini_without_key_stays_local():
    s = Settings(llm_provider="gemini", gemini_api_key=None, data_backend="memory")
    assert [e.provider for e in endpoints_from_settings(s)] == ["local"]


@pytest.mark.asyncio
async def test_gemini_receives_only_sanitised_context(monkeypatch):
    seen: dict[str, httpx.Request] = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["req"] = req
        ok = json.dumps(
            {"summary": "Held for analyst review: the receiver is 1 hop from a blacklisted account."}
        )
        return httpx.Response(
            200, text=f'data: {{"choices":[{{"delta":{{"content":{json.dumps(ok)}}}}}]}}\n\ndata: [DONE]\n'
        )

    s = Settings(
        llm_provider="gemini",
        gemini_api_key="test-key",
        gemini_reasoning_effort="none",
        data_backend="memory",
    )
    gem = LLMClient(s, LLMEndpoint("llm", "gemini", GEMINI_URL, "test-key", "gemini-2.5-flash", 300))
    gem.http = httpx.AsyncClient(  # keep the real client's headers: the key must travel in the header
        base_url=GEMINI_URL, headers=gem.http.headers, transport=httpx.MockTransport(handler)
    )

    sent = []
    from app.services import outbox

    async def fake_enqueue(_a, msg):
        sent.append(msg)
        return "redis"

    monkeypatch.setattr(outbox, "enqueue", fake_enqueue)
    ex = Explainer(None, [gem], egress=EgressGuard(lambda: None, require_presidio=False))
    await ex.run("t-g", PII_CTX, {"llm_enabled": True})

    req = seen["req"]
    body = req.content.decode()
    for secret in SECRETS:
        if secret != "Mumbai":
            assert secret not in body, secret
    assert req.url.path.endswith("/chat/completions")
    assert req.headers["authorization"] == "Bearer test-key" and "test-key" not in body
    assert json.loads(body)["reasoning_effort"] == "none"
    assert sent[-1]["model"] == "gemini:gemini-2.5-flash"
