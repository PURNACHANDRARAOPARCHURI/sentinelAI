"""OpenAI-compatible streaming clients: llama.cpp (local), any remote endpoint, xAI Grok or Google Gemini.

Local: masked context, data never leaves the server. Remote/Grok/Gemini: the context first passes the egress
privacy gate (app.llm.egress) - allow-list + regex + Presidio, fail-closed - before it is sent."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

import httpx
import structlog

from app.adapters.resilience import CircuitBreaker
from app.config import Settings
from app.guardrails.guard import EXPLANATION_SCHEMA

log = structlog.get_logger()


@dataclass(frozen=True)
class LLMEndpoint:
    name: str  # breaker / metrics label: llm (primary) | llm_local (fallback)
    provider: str  # local | remote | grok | gemini
    base_url: str
    api_key: str
    model: str
    max_tokens: int

    @property
    def third_party(self) -> bool:
        """True when data would leave this server -> egress gate required."""
        return self.provider != "local"


def endpoints_from_settings(s: Settings) -> list[LLMEndpoint]:
    """Ordered explanation chain. The template is always the final fallback (in the explainer)."""
    local = LLMEndpoint("llm", "local", s.llm_base_url, s.llm_api_key, s.llm_model, s.llm_max_tokens)
    if s.llm_provider == "none":
        return []
    if s.llm_provider == "local":
        return [local]
    named = {
        "grok": (s.grok_api_key, s.grok_base_url, s.grok_model, "GROK_API_KEY"),
        "gemini": (s.gemini_api_key, s.gemini_base_url, s.gemini_model, "GEMINI_API_KEY"),
    }
    if s.llm_provider in named:
        key, url, model, env = named[s.llm_provider]
        if not key:
            log.warning("llm_provider_not_configured_using_local", provider=s.llm_provider, hint=f"set {env}")
            return [local]
        primary = LLMEndpoint("llm", s.llm_provider, url, key, model, s.llm_remote_max_tokens)
    else:  # generic remote OpenAI-compatible endpoint
        primary = LLMEndpoint(
            "llm", "remote", s.llm_base_url, s.llm_api_key, s.llm_model, s.llm_remote_max_tokens
        )
    chain = [primary]
    if s.llm_fallback_local and s.llm_provider in named:  # LLM_BASE_URL still points at llama.cpp
        chain.append(
            LLMEndpoint("llm_local", "local", s.llm_base_url, s.llm_api_key, s.llm_model, s.llm_max_tokens)
        )
    return chain


class LLMClient:
    def __init__(self, s: Settings, ep: LLMEndpoint | None = None) -> None:
        self.s = s
        self.ep = (
            ep
            or (
                endpoints_from_settings(s)
                or [LLMEndpoint("llm", "local", s.llm_base_url, s.llm_api_key, s.llm_model, s.llm_max_tokens)]
            )[0]
        )
        self.breaker = CircuitBreaker(
            name=self.ep.name, timeout_s=s.llm_timeout_s, failure_threshold=2, cooldown_s=30
        )
        self.http = httpx.AsyncClient(
            base_url=self.ep.base_url.rstrip("/"),
            timeout=httpx.Timeout(s.llm_timeout_s),
            headers={"Authorization": f"Bearer {self.ep.api_key}"},
        )

    @property
    def enabled(self) -> bool:
        return self.s.llm_provider != "none"

    @property
    def model(self) -> str:
        return self.ep.model

    @property
    def third_party(self) -> bool:
        return self.ep.third_party

    def _body(self, messages: list[dict[str, str]]) -> dict[str, Any]:
        body: dict[str, Any] = {
            "model": self.ep.model,
            "messages": messages,
            "max_tokens": self.ep.max_tokens,
            "temperature": 0.2,
            "stream": True,
        }
        if self.ep.provider == "local" or self.s.llm_remote_json_schema:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": "explanation", "strict": True, "schema": EXPLANATION_SCHEMA},
            }
        if self.ep.provider == "gemini" and self.s.gemini_reasoning_effort:
            body["reasoning_effort"] = self.s.gemini_reasoning_effort
        if self.ep.provider == "local":  # llama.cpp: force non-thinking mode for hybrid Qwen3 templates
            body["chat_template_kwargs"] = {"enable_thinking": False}
        return body

    async def stream(self, messages: list[dict[str, str]]) -> AsyncIterator[str]:
        """Yields raw content deltas. Raises on connection errors / non-200 (caller falls back)."""
        if self.breaker.is_open:
            raise RuntimeError("llm circuit open")
        try:
            async with self.http.stream("POST", "/chat/completions", json=self._body(messages)) as r:
                r.raise_for_status()
                async for line in r.aiter_lines():
                    if not line.startswith("data:"):
                        continue
                    data = line[5:].strip()
                    if data == "[DONE]":
                        break
                    try:
                        delta = json.loads(data)["choices"][0].get("delta", {}).get("content")
                    except (ValueError, KeyError, IndexError):
                        continue
                    if delta:
                        yield delta
        except Exception as e:
            self.breaker.record_failure(type(e).__name__)  # streaming cannot use breaker.call
            raise
        self.breaker.record_success(0.0)

    async def ping(self) -> float:
        import time

        start = time.perf_counter()
        await self.breaker.call(lambda: self.http.get("/models", timeout=3), timeout_s=3)
        return (time.perf_counter() - start) * 1000

    async def close(self) -> None:
        await self.http.aclose()


class SummaryExtractor:
    """Incrementally extracts the value of "summary" from a streamed JSON object so the UI
    receives clean text tokens rather than raw JSON."""

    def __init__(self) -> None:
        self.raw = ""
        self._emitted = 0

    def feed(self, chunk: str) -> str:
        self.raw += chunk
        m = self.raw.find('"summary"')
        if m < 0:
            return ""
        q = self.raw.find('"', self.raw.find(":", m) + 1)
        if q < 0:
            return ""
        body, out, i, esc = self.raw[q + 1 :], [], 0, False
        while i < len(body):
            c = body[i]
            if esc:
                out.append({"n": " ", "t": " ", '"': '"', "\\": "\\"}.get(c, c))
                esc = False
            elif c == "\\":
                esc = True
            elif c == '"':
                break
            else:
                out.append(c)
            i += 1
        text = "".join(out)
        new = text[self._emitted :]
        self._emitted = len(text)
        return new

    def parsed(self) -> Any:
        try:
            return json.loads(self.raw)
        except ValueError:
            return None
