"""Per-stage latency tracking: Prometheus histograms + rolling window for /architecture and /monitoring."""

from __future__ import annotations

import time
from collections import defaultdict, deque
from collections.abc import Iterator
from contextlib import contextmanager

from app.observability.metrics import STAGE_SECONDS

_WINDOW = 500

# Section 9 budgets (ms) - surfaced in the UI next to the measured values
BUDGET_MS: dict[str, float] = {
    "validation_auth": 10,
    "feature_fetch": 25,
    "features": 5,
    "ml_models": 50,
    "rules": 5,
    "stacker": 10,
    "agents": 800,
    "aggregate": 5,
    "guardrails": 150,
    "decision": 2,
    "enqueue": 25,
    "total": 1800,
}


class StageStats:
    def __init__(self) -> None:
        self._win: dict[str, deque[float]] = defaultdict(lambda: deque(maxlen=_WINDOW))

    def record(self, stage: str, ms: float) -> None:
        self._win[stage].append(ms)
        STAGE_SECONDS.labels(stage).observe(ms / 1000)

    def summary(self) -> dict[str, dict[str, float | None]]:
        out: dict[str, dict[str, float | None]] = {}
        for stage, vals in self._win.items():
            s = sorted(vals)
            n = len(s)
            out[stage] = {
                "p50": round(s[n // 2], 1) if n else None,
                "p95": round(s[min(n - 1, int(n * 0.95))], 1) if n else None,
                "count": n,
                "budget_ms": BUDGET_MS.get(stage),
            }
        return out


class Timer:
    """Collects ordered stage timings for one request."""

    def __init__(self, stats: StageStats) -> None:
        self.stats = stats
        self.stages: dict[str, float] = {}

    @contextmanager
    def stage(self, name: str) -> Iterator[None]:
        start = time.perf_counter()
        try:
            yield
        finally:
            self.add(name, (time.perf_counter() - start) * 1000)

    def add(self, name: str, ms: float) -> None:
        self.stages[name] = round(self.stages.get(name, 0.0) + ms, 2)
        self.stats.record(name, ms)


stage_stats = StageStats()
