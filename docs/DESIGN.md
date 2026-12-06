# SentinelAI - System Design Principles

These rules apply to every component. Reviews check code against this list.

| # | Principle | How SentinelAI applies it |
|---|-----------|---------------------------|
| 1 | **Ports & adapters (hexagonal)** | Domain code depends only on `app/adapters/ports.py` Protocols. `registry.py` is the single composition root that picks Neon/Upstash/Qdrant Cloud, postgres/valkey/qdrant, or in-memory fakes from `DATA_BACKEND`. The same contract tests run against every adapter. |
| 2 | **Single responsibility / separation of concerns** | API = validate, authorise, decide. outbox-worker = persist + execute. graph-worker = offline graph features. scheduler = keep-alive, retention, budget alerts. The LLM only explains; it never decides. |
| 3 | **12-factor config** | All config and secrets come from env vars (`.env`, `.env.selfhost`); there are no secrets in code or images. Switching managed to offline mode changes env only. |
| 4 | **Stateless compute, explicit state** | All durable state lives in Neon, hot state in Redis, vectors in Qdrant. Accepted exception: one API instance holds an in-process SSE broadcaster and a short-lived recent-decision cache (a documented trade-off for the free tier). |
| 5 | **Timeouts + circuit breakers everywhere** | `resilience.CircuitBreaker` wraps every external call: Redis 150 ms, Qdrant 600 ms, Neon 2 s, LLM 20 s, agents 800 ms. An open breaker fails fast instead of queueing. |
| 6 | **Graceful degradation over failure** | Every dependency has a fallback (section 5 of the spec). Responses carry a `degraded: [...]` list so the client knows. Startup never blocks on a dependency. |
| 7 | **Latency budget as a contract** | Per-stage timings are measured, returned in the response, and exported as Prometheus histograms. The fast path (< 0.3) skips agents and the LLM. The decision is returned *before* persistence. |
| 8 | **Async write-behind with an outbox** | One `XADD` per decision to `stream:outbox`. The worker drains it with consumer groups, retries with backoff, and dead-letters to `outbox_dead_letter`. No transaction is lost when Neon is down. |
| 9 | **Idempotency** | `txn_id` is the idempotency key: `INSERT ... ON CONFLICT DO NOTHING`, and the debit only runs when the insert happened. Unique keys on `(txn_id, agent)`, notifications and audit rows. Qdrant uses deterministic UUIDv5 point IDs. Replays are safe. |
| 10 | **Consistency where money moves** | The authoritative debit uses `SELECT ... FOR UPDATE` in one DB transaction, and a CHECK constraint keeps `balance >= 0`. Everything else is eventually consistent. |
| 11 | **Bulkheads & backpressure** | Per-container CPU/memory limits. A small DB pool (5 + 3) protects the Neon free tier. Stream MAXLEN caps Redis memory. Rate limiting per user/IP. |
| 12 | **Cost-aware design (free tiers)** | At most 8 Redis commands per transaction (2 pipelines). An app-side meter tracks the Upstash budget and alerts at 80%. Neon is allowed to scale to zero (warm-up only in demo windows). Qdrant is pinged daily so it doesn't pause. Data older than 90 days moves to Parquet. |
| 13 | **Train/serve parity** | One `features.py` is imported by both training and serving. Model artifacts are versioned in the HF Hub and the `model_registry`, and promotion requires beating production. |
| 14 | **Security by default** | TLS to every managed service, argon2, short-lived JWT plus rotating refresh tokens, RBAC on every route, parameterised SQL only, PII masked in logs, PII never in Qdrant (payload whitelist), insert-only audit log enforced by trigger, least-privilege DB roles, strict CORS and secure headers. |
| 15 | **Observability** | Structured JSON logs (Loki), metrics (Prometheus/Grafana), traces (OTel), LLM traces (Langfuse), drift (Evidently), RAG eval (Ragas). A service-health endpoint feeds `/monitoring`. |
| 16 | **Evolvability** | Alembic migrations, a versioned settings cache (`cfg:version`), feature flags (reranker, LLM provider), and model stages (staging/production/archived) with rollback. |

## Request path (gray zone)

```
client -> Caddy (TLS) -> FastAPI
   validate + JWT/RBAC + rate limit
   Redis pipeline #1 (features, graph feats, cfg version, velocity)   [Neon fallback]
   features.py -> XGB / LGBM / CatBoost (calibrated) + ECOD
   cached hard rules -> stacker v1 --(<0.3)--> APPROVE (fast path)
   LangGraph: behavioral | context | rag | network   (parallel, 800 ms each)
   stacker v2 (scores x confidence) -> thresholds (expected cost) -> decision
   Redis pipeline #2 (feature write + XADD outbox)   [Neon direct-write fallback]
   <- response {decision, score, breakdown, latency_ms, degraded}
   async: guardrailed LLM explanation -> SSE ; outbox-worker -> Neon (FOR UPDATE debit) -> notify
```

## Failure matrix

| Down | Detection | Behaviour | `degraded` flag |
|------|-----------|-----------|-----------------|
| Redis | breaker 150 ms | features from Neon PK lookups, velocity skipped, outbox replaced by a direct Neon write, rules from the in-process cache | `redis` |
| Qdrant | breaker 600 ms | RAG agent returns neutral 0.5, confidence 0, "evidence unavailable" | `qdrant` |
| Neon | breaker 2 s | decision still returned; outbox keeps the write; worker retries | `neon` |
| LLM | breaker 20 s | templated explanation from SHAP + agent reasons | `llm` |
| Agent slow | 800 ms timeout | neutral score, confidence 0, `timed_out=true` | `agent:<name>` |
