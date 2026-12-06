"""Step 9 (async half): explanation generation + SSE streaming.

The decision is already returned. This task:
  1. publishes a 'start' event (UI shows a skeleton)
  2. streams LLM tokens (JSON-schema constrained, max LLM_MAX_TOKENS=96) as 'token' events
  3. runs guardrails on the full output; on failure / timeout / LLM down -> next LLM in the chain
     (e.g. Grok -> local Qwen) -> templated explanation
Third-party LLMs (Grok / remote) only ever receive the output of the egress privacy gate
(allow-list + regex + Presidio, fail-closed); the local model gets the masked context.
  4. publishes 'final' (authoritative text), persists it via the outbox
Inputs are masked and PII-free: SHAP top-3 labels, agent reasons, evidence titles, network findings.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any

import structlog

from app.config import get_settings
from app.core.pii import mask_obj
from app.guardrails.guard import evidence_numbers, guardrails
from app.llm.client import LLMClient, SummaryExtractor
from app.llm.egress import EgressBlocked, EgressGuard
from app.observability.metrics import LLM_SECONDS
from app.services import outbox
from app.services.broadcaster import broadcaster
from app.services.recent import recent

log = structlog.get_logger()

SYSTEM_PROMPT = (
    "You explain bank fraud-risk decisions to customers and analysts. The decision was ALREADY made by the "
    "risk engine; never say you made it. In at most 2 short sentences (max 45 words) explain why, using ONLY "
    "the facts given. Do not invent numbers, names or account numbers. Amounts are Indian rupees (Rs.). "
    'Reply as JSON: {"summary": "..."}'
)
_VERB = {
    "APPROVE": "Approved - low fraud risk",
    "STEP_UP": "Additional OTP verification required",
    "REVIEW": "Flagged for analyst review",
}


def build_context(
    decision: str,
    final_score: float,
    amount: float,
    txn_type: str,
    shap_top: list[dict[str, Any]],
    agents: list[dict[str, Any]],
    rules: list[dict[str, Any]],
) -> dict[str, Any]:
    ctx = {
        "decision": decision,
        "risk_score": round(final_score, 2),
        "amount_rs": round(amount, 2),
        "type": txn_type,
        "top_factors": [s["label"] for s in shap_top[:3]],
        "agents": [
            {"agent": a["agent"], "score": round(a["score"], 2), "reason": a["reason"]}
            for a in agents
            if a.get("confidence", 0) > 0
        ],
        "rules": [r["reason"] for r in rules],
        "evidence": [
            p.get("title")
            for a in agents
            if a["agent"] == "rag"
            for p in a.get("evidence", {}).get("policy", [])[:2]
        ],
    }
    return mask_obj(ctx)


def template_explanation(ctx: dict[str, Any]) -> str:
    parts = [f"{_VERB[ctx['decision']]} (risk score {ctx['risk_score']:.2f})."]
    if ctx["rules"]:
        parts.append("Rule triggered: " + "; ".join(ctx["rules"][:2]) + ".")
    if ctx["top_factors"]:
        parts.append("Main factors: " + ", ".join(ctx["top_factors"]) + ".")
    strong = sorted((a for a in ctx["agents"] if a["score"] >= 0.6), key=lambda a: -a["score"])[:2]
    if strong:
        parts.append(" ".join(f"{a['agent'].capitalize()}: {a['reason']}." for a in strong))
    return " ".join(parts)


class Explainer:
    def __init__(
        self, adapters: Any, llm: LLMClient | list[LLMClient] | None, egress: EgressGuard | None = None
    ) -> None:
        self.adapters = adapters
        self.clients: list[LLMClient] = [llm] if isinstance(llm, LLMClient) else list(llm or [])
        self.llm = self.clients[0] if self.clients else None
        self.egress = egress or EgressGuard(
            lambda: guardrails.analyzer, require_presidio=get_settings().egress_require_presidio
        )
        self._langfuse = self._init_langfuse()

    @staticmethod
    def _init_langfuse() -> Any:
        s = get_settings()
        if not (s.langfuse_public_key and s.langfuse_secret_key and s.langfuse_host):
            return None
        try:
            from langfuse import Langfuse

            return Langfuse(
                public_key=s.langfuse_public_key, secret_key=s.langfuse_secret_key, host=s.langfuse_host
            )
        except Exception:  # noqa: BLE001
            return None

    def publish_template(self, txn_id: str, ctx: dict[str, Any], reason: str = "fast_path") -> str:
        text = template_explanation(ctx)
        topic = f"expl:{txn_id}"
        broadcaster.publish(topic, "final", {"text": text, "source": "template", "reason": reason})
        broadcaster.close(topic)
        recent.update(txn_id, explanation={"text": text, "source": "template"})
        return text

    async def _attempt(
        self, client: LLMClient, topic: str, send_ctx: dict[str, Any], decision: str
    ) -> tuple[str, dict[str, Any], str]:
        """One LLM call: stream -> guardrails. Returns (accepted text or "", guard info, raw output)."""
        extractor = SummaryExtractor()
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(send_ctx, ensure_ascii=False)},
        ]

        async def _stream() -> None:
            async for delta in client.stream(messages):
                tok = extractor.feed(delta)
                if tok:
                    broadcaster.publish(topic, "token", {"t": tok})

        try:
            await asyncio.wait_for(_stream(), timeout=get_settings().llm_timeout_s)
        except Exception as e:  # noqa: BLE001 - LLM down/slow -> next in chain
            log.warning("llm_explanation_failed", provider=client.ep.provider, error=type(e).__name__)
            return "", {"reasons": [f"llm_error:{type(e).__name__}"]}, extractor.raw
        # grounding is checked against what the model was actually given
        g = guardrails.check_explanation(
            extractor.parsed(), decision=decision, evidence_numbers=evidence_numbers(send_ctx)
        )
        if not g.ok:
            broadcaster.publish(topic, "guardrail", {"blocked": g.reasons, "provider": client.ep.provider})
        return (g.text if g.ok else ""), g.to_dict(), extractor.raw

    async def warm_up(self) -> None:
        """Prime LOCAL models only (never a third-party API): load the weights and cache the system-prompt
        prefix, so the first real explanation after a restart does not time out on a cold prompt."""
        ctx = build_context("REVIEW", 0.9, 25000.0, "UPI", [], [], [])
        messages = [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": json.dumps(ctx, ensure_ascii=False)},
        ]
        for client in self.clients:
            if client.third_party or not client.enabled:
                continue
            start = time.perf_counter()
            try:

                async def _first_token(c: LLMClient = client) -> None:
                    async for _ in c.stream(messages):
                        return

                await asyncio.wait_for(_first_token(), timeout=180)
                log.info(
                    "llm_warm", provider=client.ep.provider, ms=round((time.perf_counter() - start) * 1000)
                )
            except Exception as e:  # noqa: BLE001 - best effort; explanations fall back to templates
                log.warning("llm_warm_failed", provider=client.ep.provider, error=type(e).__name__)

    async def run(self, txn_id: str, ctx: dict[str, Any], settings: dict[str, Any]) -> None:
        topic = f"expl:{txn_id}"
        broadcaster.publish(topic, "start", {"skeleton": True})
        text, source, model = "", "template", None
        guard_info: dict[str, Any] = {"reasons": ["llm_disabled"]}
        attempts: list[str] = []
        chain = self.clients if settings.get("llm_enabled", True) else []
        for client in chain:
            provider = client.ep.provider
            if not client.enabled or client.breaker.is_open:
                attempts.append(f"{provider}:unavailable")
                continue
            send_ctx = ctx
            if client.third_party:
                try:
                    send_ctx = (await asyncio.to_thread(self.egress.prepare, ctx, provider)).payload
                except EgressBlocked as e:
                    attempts.append(f"{provider}:egress_blocked:{e.reason}")
                    continue
            start = time.perf_counter()
            out, guard_info, raw = await self._attempt(client, topic, send_ctx, ctx["decision"])
            LLM_SECONDS.observe(time.perf_counter() - start)
            self._trace(txn_id, send_ctx, raw, provider, guard_info, time.perf_counter() - start)
            if out:
                text, source, model = out, "llm", f"{provider}:{client.model}"
                attempts.append(f"{provider}:ok")
                break
            attempts.append(f"{provider}:rejected")
        guard_info = {**guard_info, "attempts": attempts}
        if not text:
            text = template_explanation(ctx)
        broadcaster.publish(topic, "final", {"text": text, "source": source, "guardrail": guard_info})
        broadcaster.close(topic)
        recent.update(txn_id, explanation={"text": text, "source": source})
        await outbox.enqueue(
            self.adapters,
            {
                "kind": "explanation",
                "txn_id": txn_id,
                "text": text,
                "source": source,
                "model": model,
                "guardrail": guard_info,
            },
        )

    def _trace(
        self, txn_id: str, ctx: dict[str, Any], raw: str, source: str, guard: dict[str, Any], seconds: float
    ) -> None:
        if not self._langfuse:
            return
        try:
            tr = self._langfuse.trace(
                name="explanation", id=txn_id, metadata={"provider": source, "guardrail": guard}
            )
            tr.generation(
                name="llm",
                model=source,
                input=ctx,
                output=raw,
                metadata={"seconds": round(seconds, 3)},
            )
        except Exception:  # noqa: BLE001,S110
            pass
