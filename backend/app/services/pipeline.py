r"""The decision pipeline: steps 2-11 of the 13-step workflow, with per-stage timing.

feature_fetch -> features -> ml_models -> rules -> stacker --(fast path)--> decision
                                                      \--> agents -> aggregate -> guardrails -> decision
-> enqueue (write-behind) -> RESPONSE ; async: explanation (LLM/SSE), OTP, persistence/execution
"""

from __future__ import annotations

import asyncio
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import structlog

from app.agents.base import AgentInput
from app.agents.graph import AgentRunner
from app.core.pii import mask_account
from app.core.security import Principal
from app.features.features import Txn, compute_features, update_profile
from app.guardrails.guard import guardrails
from app.llm.explain import Explainer, build_context
from app.observability.metrics import DECISION_SECONDS, DECISIONS, DEGRADED
from app.scoring.bundle import get_bundle
from app.scoring.decision import decide, initial_status
from app.scoring.rules import evaluate_rules
from app.services import feature_store, outbox
from app.services.broadcaster import broadcaster
from app.services.config_cache import config_cache
from app.services.recent import recent
from app.services.stage_stats import Timer, stage_stats

log = structlog.get_logger()
_bg: set[asyncio.Task] = set()


def spawn(coro: Any) -> None:
    t = asyncio.create_task(coro)
    _bg.add(t)
    t.add_done_callback(_bg.discard)


@dataclass
class CheckInput:
    amount: float
    type: str
    sender: str
    receiver: str
    location: str | None = None
    device_id: str | None = None
    client_txn_id: str | None = None


def _f(d: dict[str, Any], k: str, default: float = 0.0) -> float:
    try:
        return float(d.get(k, default))
    except (TypeError, ValueError):
        return default


def _alert_acct(acct: str) -> str:
    """Staff alert: product prefix + last 4 (SB••••0000 -> MU••••0000) - distinguishable, still masked."""
    return f"{acct[:2]}••••{acct[-4:]}" if len(acct) > 6 else mask_account(acct)


def _alert_reason(agents_out: list[dict[str, Any]]) -> str | None:
    """Most informative reason for the staff pop-up: the strongest agent with a SPECIFIC finding
    (generic "model flags ... as unusual" fallbacks only if nothing specific fired)."""
    strong = sorted((a for a in agents_out if a.get("score", 0) >= 0.6), key=lambda a: -a["score"])
    specific = [a for a in strong if not str(a.get("reason", "")).startswith("model flags")]
    chosen = specific or strong
    return str(chosen[0]["reason"]).split(";")[0] if chosen else None


class DecisionPipeline:
    def __init__(
        self, adapters: Any, runner: AgentRunner, explainer: Explainer, llm_breaker: Any = None
    ) -> None:
        self.a = adapters
        self.runner = runner
        self.explainer = explainer
        self.llm_breaker = llm_breaker
        self.last_activity = 0.0

    def _service_flags(self) -> set[str]:
        flags = set()
        for br, name in (
            (self.a.db.breaker, "neon"),
            (self.a.vector.breaker, "qdrant"),
            (self.a.hot.breaker, "redis"),
        ):
            if br.is_open:
                flags.add(name)
        if self.llm_breaker is not None and self.llm_breaker.is_open:
            flags.add("llm")
        return flags

    async def check(self, req: CheckInput, principal: Principal, t_request: float) -> dict[str, Any]:
        timer = Timer(stage_stats)
        timer.add("validation_auth", (time.perf_counter() - t_request) * 1000)
        self.last_activity = time.time()
        txn_id = req.client_txn_id or str(uuid.uuid4())
        if (cached := recent.get(txn_id)) is not None:  # idempotent client retry
            return {**cached, "idempotent_replay": True}

        degraded = self._service_flags()
        now = time.time()

        # ---- step 3: features (one Redis pipeline; Neon fallback)
        with timer.stage("feature_fetch"):
            ff = await feature_store.fetch(self.a, req.sender, req.receiver, now)
        if not ff.redis_ok:
            degraded.add("redis")
        if ff.source == "none":
            degraded.add("neon")
        txn = Txn(
            amount=req.amount,
            type=req.type,
            ts=now,
            sender=req.sender,
            receiver=req.receiver,
            location=req.location,
            device_id=req.device_id,
        )
        with timer.stage("features"):
            feats = compute_features(txn, ff.profile, ff.receiver_graph, ff.velocity_1h)

        # ---- step 4: ML layer
        bundle = get_bundle()
        with timer.stage("ml_models"):
            base = bundle.base(feats)

        # ---- step 5: cached hard rules + stacker v1 + fast path
        with timer.stage("rules"):
            await config_cache.ensure(self.a, ff.cfg_version, redis_ok=ff.redis_ok)
            settings = config_cache.settings
            rr = evaluate_rules(
                config_cache.rules,
                sender=req.sender,
                receiver=req.receiver,
                amount=req.amount,
                txn_type=req.type,
                device_id=req.device_id,
                velocity_1h=ff.velocity_1h,
            )
        with timer.stage("stacker"):
            s1 = bundle.stack_v1(base.scores)
        # graph watch-list: a known-risky counterparty never takes the fast path
        watch = (
            _f(ff.receiver_graph, "mule_score") > 0.5
            or _f(ff.receiver_graph, "hops_to_blacklist", 99) <= 1
            or _f(ff.sender_graph, "mule_score") > 0.5
        )
        fast = s1 < float(settings.get("approve_below", 0.3)) and rr.action == "APPROVE" and not watch

        agents_out: list[dict[str, Any]] = []
        if fast:
            final, path = s1, "fast"
        else:
            # ---- step 6: LangGraph agents in parallel (800 ms each)
            ainp = AgentInput(
                txn, feats, ff.profile, ff.sender_graph, ff.receiver_graph, bundle, self.a, degraded
            )
            with timer.stage("agents"):
                results = await self.runner.run(ainp)
            for name, r in results.items():
                timer.stages[f"agent_{name}"] = round(r.duration_ms, 1)
            # ---- step 7: aggregator (stacker v2, confidence-weighted)
            with timer.stage("aggregate"):
                final = bundle.stack_v2(
                    s1, base.scores, {k: (r.score, r.confidence) for k, r in results.items()}
                )
                final = max(final, rr.floor)
            # ---- step 8: guardrails on agent outputs (PII masking, schema)
            with timer.stage("guardrails"):
                agents_out = guardrails.sanitize(
                    [results[k].to_dict() for k in ("behavioral", "context", "rag", "network")]
                )
            path = "agents"
        if rr.hits:
            final = max(final, rr.floor)

        # ---- steps 9-10: final decision from the stacker (never the LLM) + thresholds
        with timer.stage("decision"):
            decision = decide(final, settings, rr.action)
            status = initial_status(decision)

        ascore = {a["agent"]: a["score"] for a in agents_out}
        breakdown = {
            "ml": round((base.scores["xgb"] + base.scores["lgb"] + base.scores["cat"]) / 3, 4),
            "anomaly": round(base.scores["ecod"], 4),
            **{
                k: round(ascore[k], 4) if k in ascore else None
                for k in ("behavioral", "context", "rag", "network")
            },
            "stacker_v1": round(s1, 4),
            "final": round(final, 4),
        }
        new_profile = update_profile(ff.profile, txn)
        if decision != "APPROVE" and "balance" in ff.profile:
            new_profile["balance"] = ff.profile["balance"]  # only executed payments reduce the balance
        rules_out = [{"name": h.name, "action": h.action, "reason": h.reason} for h in rr.hits]
        ts_iso = datetime.fromtimestamp(now, tz=UTC).isoformat()

        msg = {
            "kind": "txn",
            "txn_id": txn_id,
            "ts": ts_iso,
            "sender": req.sender,
            "receiver": req.receiver,
            "amount": req.amount,
            "type": req.type,
            "location": req.location,
            "device_id": req.device_id,
            "decision": decision,
            "status": status,
            "final_score": round(final, 6),
            "created_by": str(principal.user_id),
            "actor": principal.actor,
            "model_version": bundle.version,
            "scores": {**{k: round(v, 6) for k, v in base.scores.items()}, "stacker_v1": round(s1, 6)},
            "breakdown": breakdown,
            "shap_top": base.shap_top,
            "features": {k: round(v, 5) for k, v in feats.items()},
            "path": path,
            "agents": agents_out,
            "profile": new_profile,
            "rules": rules_out,
        }
        if bundle.heuristic:
            degraded.add("models:heuristic")
        msg["degraded"] = sorted(degraded)
        # ---- step 11: write-behind (durable enqueue, then answer)
        with timer.stage("enqueue"):
            write_path = await outbox.enqueue_txn(self.a, req.sender, new_profile, msg, degraded)
        msg["degraded"] = sorted(degraded)  # direct-write path still holds this dict

        total = (time.perf_counter() - t_request) * 1000
        timer.stages["total"] = round(total, 1)
        stage_stats.record("total", total)
        DECISION_SECONDS.observe(total / 1000)
        DECISIONS.labels(decision, path).inc()
        for d in degraded:
            DEGRADED.labels(d).inc()

        result = {
            "txn_id": txn_id,
            "decision": decision,
            "final_score": round(final, 4),
            "status": status,
            "breakdown": breakdown,
            "latency_ms": timer.stages,
            "degraded": sorted(degraded),
            "path": path,
            "write_path": write_path,
            "model_version": bundle.version,
            "shap_top": base.shap_top,
            "agents": agents_out,
            "rules": rules_out,
            "ts": ts_iso,
            "transaction": {
                "amount": req.amount,
                "type": req.type,
                "sender_acct": req.sender,
                "receiver_acct": req.receiver,
                "location": req.location,
                "device_id": req.device_id,
            },
            "explanation_stream": f"/v1/transactions/{txn_id}/explanation/stream",
            "created_by": str(principal.user_id),
        }
        recent.put(txn_id, result)
        broadcaster.publish(
            "feed",
            "decision",
            {
                "txn_id": txn_id,
                "ts": ts_iso,
                "amount": req.amount,
                "type": req.type,
                "decision": decision,
                "score": round(final, 4),
                "sender": mask_account(req.sender),
                "receiver": mask_account(req.receiver),
            },
        )
        # live transaction monitor (staff console): every decision, as it is made
        broadcaster.publish(
            "txns",
            "txn",
            {
                "txn_id": txn_id,
                "ts": ts_iso,
                "sender": req.sender,
                "receiver": req.receiver,
                "amount": round(req.amount, 2),
                "type": req.type,
                "decision": decision,
                "score": round(final, 4),
                "status": status,
                "path": path,
            },
        )
        if decision == "REVIEW":  # live alert for the staff console (masked: no full account numbers)
            broadcaster.publish(
                "queue",
                "case",
                {
                    "txn_id": txn_id,
                    "score": round(final, 4),
                    "amount": round(req.amount, 2),
                    "type": req.type,
                    "sender": _alert_acct(req.sender),
                    "receiver": _alert_acct(req.receiver),
                    "reason": (rules_out[0]["reason"] if rules_out else None) or _alert_reason(agents_out),
                    "ts": ts_iso,
                },
            )

        # ---- async: explanation (never on the response path). STEP_UP OTP is sent when the customer
        # picks SMS or e-mail on the result page (POST /v1/transactions/{id}/otp/send) - to registered
        # contacts only.
        ctx = build_context(decision, final, req.amount, req.type, base.shap_top, agents_out, rules_out)
        if fast:
            self.explainer.publish_template(txn_id, ctx)
        else:
            spawn(self.explainer.run(txn_id, ctx, settings))
        log.info(
            "decision",
            txn_id=txn_id,
            decision=decision,
            score=round(final, 4),
            path=path,
            total_ms=round(total, 1),
            degraded=sorted(degraded),
        )
        return result
