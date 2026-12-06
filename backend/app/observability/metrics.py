"""Prometheus metrics (exported at /metrics)."""

from prometheus_client import Counter, Gauge, Histogram

_LAT_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 0.8, 1.0, 1.8, 2.5, 3.0, 5.0, 10.0)

DECISION_SECONDS = Histogram("sentinel_decision_seconds", "End-to-end decision latency", buckets=_LAT_BUCKETS)
STAGE_SECONDS = Histogram("sentinel_stage_seconds", "Per-stage latency", ["stage"], buckets=_LAT_BUCKETS)
DECISIONS = Counter("sentinel_decisions_total", "Decisions", ["decision", "path"])
DEGRADED = Counter("sentinel_degraded_total", "Decisions made in degraded mode", ["service"])
AGENT_RUNS = Counter("sentinel_agent_runs_total", "Agent runs", ["agent"])
AGENT_TIMEOUTS = Counter("sentinel_agent_timeouts_total", "Agent timeouts", ["agent"])
SERVICE_UP = Gauge("sentinel_service_up", "1 if the external service is reachable", ["service"])
SERVICE_LATENCY = Histogram(
    "sentinel_service_seconds", "External call latency", ["service"], buckets=_LAT_BUCKETS
)
UPSTASH_MONTH = Gauge("sentinel_upstash_commands_month", "Redis commands issued this month (app-side count)")
UPSTASH_BUDGET = Gauge("sentinel_upstash_commands_budget", "Monthly Upstash command budget")
OUTBOX_PENDING = Gauge("sentinel_outbox_pending", "Messages pending in stream:outbox")
LLM_SECONDS = Histogram("sentinel_llm_seconds", "LLM explanation latency", buckets=_LAT_BUCKETS)
LLM_EGRESS = Counter(
    "sentinel_llm_egress_total",
    "Explanation contexts sent to / blocked for third-party LLMs",
    ["provider", "outcome"],
)
GUARDRAIL_BLOCKS = Counter(
    "sentinel_guardrail_blocks_total", "Explanations rejected by guardrails", ["reason"]
)
