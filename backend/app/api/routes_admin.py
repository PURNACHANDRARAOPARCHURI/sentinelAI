"""Admin: /v1/rules, /v1/settings, /v1/models, /v1/monitoring/*, /v1/audit, /v1/architecture."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy import String, cast, desc, select, update

from app.adapters.registry import Adapters
from app.adapters.resilience import ServiceUnavailable
from app.api.deps import adapters, services
from app.api.schemas import RuleIn, RulePatch, SettingsIn
from app.core.errors import Problem
from app.core.security import Principal, admin_only, any_user
from app.db.models import AuditLog, ModelRegistry, Rule, Setting
from app.scoring.bundle import fetch_from_hub, get_bundle, load_bundle, models_root, set_bundle
from app.services.config_cache import SETTINGS_KEY, config_cache, rule_to_dict
from app.services.persistence import audit
from app.services.stage_stats import stage_stats

router = APIRouter(tags=["admin"])


async def _run(a: Adapters, q: Any) -> Any:
    try:
        return await a.db.run(q)
    except ServiceUnavailable as e:
        raise Problem(503, "Database unavailable", type_="/problems/dependency") from e


async def _republish(a: Adapters) -> None:
    """Neon -> Redis cfg:* + cfg:version bump (cache invalidation everywhere)."""
    rules, settings = await config_cache.load_from_db(a)
    try:
        await config_cache.publish(a, rules, settings)
    except ServiceUnavailable:
        config_cache._set(rules, settings, None)  # noqa: SLF001 - Redis down: at least update this process


# ------------------------------------------------------------------ rules
@router.get("/v1/rules")
async def list_rules(_: Principal = Depends(admin_only), a: Adapters = Depends(adapters)) -> dict[str, Any]:
    async def q(s: Any) -> list[dict[str, Any]]:
        return [rule_to_dict(r) for r in (await s.execute(select(Rule).order_by(Rule.id))).scalars()]

    return {"items": await _run(a, q), "cfg_version": config_cache.version}


@router.post("/v1/rules", status_code=201)
async def create_rule(
    body: RuleIn, p: Principal = Depends(admin_only), a: Adapters = Depends(adapters)
) -> dict[str, Any]:
    async def q(s: Any) -> dict[str, Any]:
        if (await s.execute(select(Rule).where(Rule.name == body.name))).scalar_one_or_none():
            raise Problem(409, "Rule name already exists", type_="/problems/conflict")
        r = Rule(**body.model_dump())
        s.add(r)
        await s.flush()
        await audit(s, p.actor, "rule_create", f"rule:{r.id}", body.model_dump())
        return rule_to_dict(r)

    out = await _run(a, q)
    await _republish(a)
    return out


@router.patch("/v1/rules/{rule_id}")
async def patch_rule(
    rule_id: int, body: RulePatch, p: Principal = Depends(admin_only), a: Adapters = Depends(adapters)
) -> dict[str, Any]:
    changes = body.model_dump(exclude_none=True)

    async def q(s: Any) -> dict[str, Any]:
        r = await s.get(Rule, rule_id)
        if r is None:
            raise Problem(404, "Rule not found")
        for k, v in changes.items():
            setattr(r, k, v)
        RuleIn(name=r.name, kind=r.kind, params=r.params, action=r.action, enabled=r.enabled)  # re-validate
        await audit(s, p.actor, "rule_update", f"rule:{rule_id}", changes)
        return rule_to_dict(r)

    out = await _run(a, q)
    await _republish(a)
    return out


@router.delete("/v1/rules/{rule_id}", status_code=204, response_model=None)
async def delete_rule(
    rule_id: int, p: Principal = Depends(admin_only), a: Adapters = Depends(adapters)
) -> None:
    async def q(s: Any) -> None:
        r = await s.get(Rule, rule_id)
        if r is None:
            raise Problem(404, "Rule not found")
        await s.delete(r)
        await audit(s, p.actor, "rule_delete", f"rule:{rule_id}", {"name": r.name})

    await _run(a, q)
    await _republish(a)


# ------------------------------------------------------------------ settings
@router.get("/v1/settings")
async def get_settings_(_: Principal = Depends(admin_only)) -> dict[str, Any]:
    return {"settings": config_cache.settings, "cfg_version": config_cache.version}


@router.put("/v1/settings")
async def put_settings(
    body: SettingsIn, p: Principal = Depends(admin_only), a: Adapters = Depends(adapters)
) -> dict[str, Any]:
    value = body.model_dump()

    async def q(s: Any) -> int:
        st = await s.get(Setting, SETTINGS_KEY)
        if st is None:
            st = Setting(key=SETTINGS_KEY, value=value, version=1)
            s.add(st)
        else:
            st.value, st.version = value, st.version + 1
        await audit(s, p.actor, "settings_update", "settings:decision", value)
        return st.version

    version = await _run(a, q)
    await _republish(a)
    return {"settings": config_cache.settings, "db_version": version, "cfg_version": config_cache.version}


# ------------------------------------------------------------------ models
def _model_dict(m: ModelRegistry) -> dict[str, Any]:
    return {
        "id": m.id,
        "name": m.name,
        "version": m.version,
        "hf_repo": m.hf_repo,
        "hf_revision": m.hf_revision,
        "metrics": m.metrics,
        "stage": m.stage,
        "created_at": m.created_at.isoformat(),
        "promoted_at": m.promoted_at.isoformat() if m.promoted_at else None,
    }


@router.get("/v1/models")
async def list_models(_: Principal = Depends(admin_only), a: Adapters = Depends(adapters)) -> dict[str, Any]:
    async def q(s: Any) -> list[dict[str, Any]]:
        return [
            _model_dict(m)
            for m in (
                await s.execute(select(ModelRegistry).order_by(desc(ModelRegistry.created_at)))
            ).scalars()
        ]

    b = get_bundle()
    return {"items": await _run(a, q), "serving": {"version": b.version, "heuristic": b.heuristic}}


@router.post("/v1/models/{model_id}/promote")
async def promote(
    model_id: int, p: Principal = Depends(admin_only), a: Adapters = Depends(adapters)
) -> dict[str, Any]:
    """Promote (or roll back to) a version: previous production -> archived; hot-swap the serving bundle."""

    async def get(s: Any) -> ModelRegistry:
        m = await s.get(ModelRegistry, model_id)
        if m is None:
            raise Problem(404, "Model not found")
        return m

    m = await _run(a, get)
    s_ = a.settings
    local = models_root(s_.artifacts_dir) / m.version
    if not (local / "manifest.json").exists() and m.hf_repo:
        fetch_from_hub(m.hf_repo, m.hf_revision or "main", m.version, s_.artifacts_dir, s_.hf_token)
    if not (local / "manifest.json").exists():
        raise Problem(409, "Model artifacts not available locally or on the Hub", type_="/problems/state")
    bundle = load_bundle(s_.artifacts_dir, m.version)
    if bundle.heuristic:
        raise Problem(409, "Model failed to load; promotion aborted", type_="/problems/state")

    async def tx(s: Any) -> dict[str, Any]:
        await s.execute(
            update(ModelRegistry)
            .where(ModelRegistry.name == m.name, ModelRegistry.stage == "production")
            .values(stage="archived")
        )
        await s.execute(
            update(ModelRegistry)
            .where(ModelRegistry.id == model_id)
            .values(stage="production", promoted_at=datetime.now(UTC))
        )
        await audit(s, p.actor, "model_promote", f"model:{m.name}:{m.version}", {"id": model_id})
        return {"id": model_id, "version": m.version, "stage": "production"}

    out = await _run(a, tx)
    (models_root(s_.artifacts_dir) / "CURRENT").write_text(m.version)
    set_bundle(bundle)
    return out


# ------------------------------------------------------------------ monitoring
@router.get("/v1/monitoring/services")
async def monitoring_services(
    _: Principal = Depends(admin_only), st: Any = Depends(services)
) -> dict[str, Any]:
    await st.health.probe_once(force=True)
    return st.health.snapshot()


@router.get("/v1/monitoring/drift")
async def monitoring_drift(
    _: Principal = Depends(admin_only), a: Adapters = Depends(adapters)
) -> dict[str, Any]:
    p = Path(a.settings.artifacts_dir) / "drift" / "latest.json"
    if not p.exists():
        return {"available": False, "detail": "drift report not computed yet (scheduler runs it hourly)"}
    return {"available": True, **json.loads(p.read_text())}


@router.get("/v1/monitoring/latency")
async def monitoring_latency(_: Principal = Depends(admin_only)) -> dict[str, Any]:
    b = get_bundle()
    return {"stages": stage_stats.summary(), "model": {"version": b.version, "heuristic": b.heuristic}}


# ------------------------------------------------------------------ audit
@router.get("/v1/audit")
async def audit_log(
    _: Principal = Depends(admin_only),
    a: Adapters = Depends(adapters),
    q: str | None = Query(None, max_length=100),
    action: str | None = Query(None, max_length=64),
    actor: str | None = Query(None, max_length=80),
    limit: int = Query(100, ge=1, le=500),
    before_seq: int | None = None,
) -> dict[str, Any]:
    async def run(s: Any) -> list[dict[str, Any]]:
        stmt = select(AuditLog).order_by(desc(AuditLog.seq)).limit(limit)
        if action:
            stmt = stmt.where(AuditLog.action == action)
        if actor:
            stmt = stmt.where(AuditLog.actor.like(f"{actor}%"))
        if before_seq:
            stmt = stmt.where(AuditLog.seq < before_seq)
        if q:  # bound parameter, never string-formatted SQL
            pat = f"%{q}%"
            stmt = stmt.where(AuditLog.entity.ilike(pat) | cast(AuditLog.details, String).ilike(pat))
        return [
            {
                "seq": r.seq,
                "ts": r.ts.isoformat(),
                "actor": r.actor,
                "action": r.action,
                "entity": r.entity,
                "details": r.details,
            }
            for r in (await s.execute(stmt)).scalars()
        ]

    return {"items": await _run(a, run)}


# ------------------------------------------------------------------ architecture (13 steps, live)
STEPS: list[tuple[int, str, list[str], str | None]] = [
    (1, "User Interface (React + TypeScript)", [], None),
    (2, "API Gateway & Backend (FastAPI)", ["validation_auth"], None),
    (3, "Data Processing & Feature Engineering", ["feature_fetch", "features"], "redis"),
    (4, "ML Model Layer (XGB + LGBM + CatBoost + ECOD)", ["ml_models"], None),
    (5, "Hard Rules + Initial Stacker", ["rules", "stacker"], None),
    (
        6,
        "LangGraph Parallel Agents",
        ["agents", "agent_behavioral", "agent_context", "agent_rag", "agent_network"],
        "qdrant",
    ),
    (7, "Agent Risk Aggregator (Stacker v2)", ["aggregate"], None),
    (8, "Guardrails & Hallucination Check", ["guardrails"], None),
    (9, "Final Decision + Async Explanation", ["decision"], "llm"),
    (10, "Decision Engine (thresholds by expected cost)", ["decision"], None),
    (11, "Execution & Notification (write-behind outbox)", ["enqueue"], "redis"),
    (12, "Data Storage (Neon + Qdrant + Upstash)", [], "neon"),
    (13, "Monitoring, Evaluation & Governance", [], None),
]


@router.get("/v1/architecture")
async def architecture(request: Request, _: Principal = Depends(any_user)) -> dict[str, Any]:
    summary = stage_stats.summary()
    health = request.app.state.health.snapshot()
    svc = {x["service"]: x for x in health["services"]}
    steps = []
    for n, title, stages, dep in STEPS:
        lat = [summary[s_] for s_ in stages if s_ in summary]
        status = "up"
        if dep and svc.get(dep, {}).get("degraded"):
            status = "degraded"
        steps.append(
            {
                "step": n,
                "title": title,
                "stages": {s_: summary.get(s_) for s_ in stages},
                "p50_ms": round(sum(x["p50"] or 0 for x in lat), 1) if lat else None,
                "p95_ms": round(sum(x["p95"] or 0 for x in lat), 1) if lat else None,
                "dependency": dep,
                "status": status,
            }
        )
    return {"steps": steps, "total": summary.get("total"), "services": health["services"]}
