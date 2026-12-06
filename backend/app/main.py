"""SentinelAI API - composition root (wires adapters -> services -> routes)."""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import structlog
from fastapi import FastAPI, Request, Response
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from slowapi.errors import RateLimitExceeded

from app.adapters.registry import Adapters, build_adapters, set_adapters, shutdown_adapters
from app.agents.graph import AgentRunner
from app.api import routes_admin, routes_auth, routes_dashboard, routes_queue, routes_staff, routes_txn
from app.config import Settings, get_settings
from app.core.errors import PROBLEM, install_error_handlers
from app.core.logging import configure_logging
from app.core.ratelimit import auth_limiter
from app.guardrails.guard import guardrails
from app.llm.client import LLMClient, endpoints_from_settings
from app.llm.explain import Explainer
from app.scoring.bundle import get_bundle
from app.services import outbox
from app.services.broadcaster import broadcaster
from app.services.config_cache import config_cache
from app.services.health import HealthMonitor
from app.services.pipeline import DecisionPipeline

log = structlog.get_logger()


async def _gc_loop() -> None:
    while True:
        await asyncio.sleep(60)
        broadcaster.gc()


def compose(app: FastAPI, adapters: Adapters, settings: Settings) -> list[asyncio.Task]:
    # explanation chain, e.g. [grok (via egress privacy gate), local qwen]; template is the last resort
    chain = [LLMClient(settings, ep) for ep in endpoints_from_settings(settings)]
    llm = chain[0] if chain else None
    app.state.llm_chain = chain
    explainer = Explainer(adapters, chain)
    log.info("llm_chain", providers=[c.ep.provider for c in chain] or ["template"])
    runner = AgentRunner(timeout_s=settings.agent_timeout_s)
    pipeline = DecisionPipeline(adapters, runner, explainer, llm.breaker if llm else None)
    app.state.adapters, app.state.llm, app.state.pipeline = adapters, llm, pipeline
    app.state.health = HealthMonitor(adapters, llm, pipeline)
    tasks = []
    if settings.data_backend != "memory":
        tasks = [
            asyncio.create_task(app.state.health.run_forever()),
            asyncio.create_task(outbox.drain_spool_forever(adapters)),
            asyncio.create_task(_gc_loop()),
            asyncio.create_task(explainer.warm_up()),  # background: never delays startup
        ]
    return tasks


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    s = get_settings()
    configure_logging()
    if s.data_backend != "memory" and ("change-me" in s.jwt_secret or len(s.jwt_secret) < 32):
        # a placeholder signs tokens and keys OTP / KYC HMACs: anyone with the source could forge logins
        raise RuntimeError(
            "JWT_SECRET is a placeholder or shorter than 32 characters - set a long random value, e.g. "
            "python -c \"import secrets; print(secrets.token_urlsafe(48))\""
        )
    adapters = getattr(app.state, "adapters", None) or build_adapters(s)
    set_adapters(adapters)
    tasks = compose(app, adapters, s)
    bundle = get_bundle()  # load models once
    trained_with = getattr(bundle, "embed_model", None)
    if trained_with and trained_with != adapters.embedder.model_id:
        # RAG similarities shift with the embedder; the bundle's RAG model was calibrated on the other one
        log.warning("embedder_bundle_mismatch", bundle=trained_with, serving=adapters.embedder.model_id)
    await asyncio.to_thread(guardrails.warm_up)  # Presidio / LLM Guard off the request path
    try:
        await config_cache.seed_defaults(adapters)
        await config_cache.ensure(adapters, None)
    except Exception as e:  # noqa: BLE001 - start degraded, never crash
        log.warning("config_preload_failed", error=str(e))
    log.info("sentinel_api_started", mode=s.data_backend, model=get_bundle().version)
    yield
    for t in tasks:
        t.cancel()
    for c in getattr(app.state, "llm_chain", []):
        await c.close()
    await shutdown_adapters()


def create_app(adapters: Adapters | None = None) -> FastAPI:
    s = get_settings()
    app = FastAPI(
        title="SentinelAI",
        version="1.0.0",
        lifespan=lifespan,
        description="Multi-layer AI fraud detection for INR banking transactions (UPI/NEFT/IMPS/RTGS).",
    )
    if adapters is not None:
        app.state.adapters = adapters
    app.state.limiter = auth_limiter
    install_error_handlers(app)

    @app.exception_handler(RateLimitExceeded)
    async def _rate_limited(request: Request, exc: RateLimitExceeded) -> JSONResponse:
        return JSONResponse(
            {
                "type": "/problems/rate-limit",
                "title": "Too many requests",
                "status": 429,
                "detail": str(exc.detail),
                "instance": request.url.path,
            },
            status_code=429,
            media_type=PROBLEM,
            headers={"Retry-After": "60"},
        )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=s.cors_list,
        allow_credentials=True,
        allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
        allow_headers=["Authorization", "Content-Type"],
    )

    @app.middleware("http")
    async def timing_and_headers(request: Request, call_next):
        request.state.t0 = time.perf_counter()
        structlog.contextvars.clear_contextvars()
        response: Response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers["Server-Timing"] = f"app;dur={(time.perf_counter() - request.state.t0) * 1000:.1f}"
        return response

    for r in (
        routes_auth.router,
        routes_txn.router,
        routes_txn.notifications_router,
        routes_dashboard.router,
        routes_queue.router,
        routes_admin.router,
        routes_staff.router,
    ):
        app.include_router(r)

    @app.get("/metrics", include_in_schema=False)
    async def metrics() -> Response:
        return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)

    @app.get("/healthz", tags=["ops"])
    async def healthz() -> dict:
        b = get_bundle()
        return {
            "status": "ok",
            "model": b.version,
            "heuristic": b.heuristic,
            "mode": s.data_backend,
            "breakers": {br.name: br.snapshot()["state"] for br in app.state.adapters.breakers()},
        }

    if s.otel_exporter_otlp_endpoint:
        try:
            from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

            FastAPIInstrumentor.instrument_app(app, excluded_urls="metrics,healthz")
        except Exception:  # noqa: BLE001,S110
            pass
    return app


app = create_app()
