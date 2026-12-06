"""scheduler: free-tier housekeeping + governance jobs (APScheduler, UTC).

| job                    | when                     | why |
|------------------------|--------------------------|-----|
| qdrant_keepalive       | daily 06:00              | free clusters pause after inactivity |
| neon_warmup            | every 4 min, ONLY inside NEON_WARMUP_WINDOWS | demo responsiveness without burning free compute hours 24/7 |
| upstash_budget         | hourly                   | alert (log + e-mail) at 80% of the monthly command budget |
| retention              | daily 21:30 (03:00 IST)  | archive > 90-day transactions to Parquet, delete from Neon |
| drift                  | every 6 h                | Evidently report -> /monitoring |
| case_memory_resync     | daily 22:00              | re-upsert labels whose case_memory write was deferred (Qdrant down) |
| weekly_retrain         | Sun 20:30 (Mon 02:00 IST) | ml/scripts/retrain_weekly.py (promotes only if better) |
"""

from __future__ import annotations

import asyncio
import subprocess  # noqa: S404 - fixed argv
import sys
from datetime import UTC, datetime, timedelta
from typing import Any

import structlog
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger
from sqlalchemy import select

from app.adapters.cache import month_key
from app.adapters.registry import build_adapters
from app.adapters.resilience import ServiceUnavailable
from app.core.logging import configure_logging
from app.db.models import AnalystLabel, Prediction, Transaction
from app.features.features import amount_band
from app.services.cases import case_summary, typology
from app.services.drift import compute_drift
from app.services.notify import send_email
from app.services.retention import archive_old
from app.workers.common import install_stop

log = structlog.get_logger()


def in_window(windows: str, now: datetime | None = None) -> bool:
    """NEON_WARMUP_WINDOWS='09:00-11:00,14:00-15:30' (UTC)."""
    now = now or datetime.now(UTC)
    cur = now.hour * 60 + now.minute
    for w in filter(None, (x.strip() for x in windows.split(","))):
        a, b = w.split("-")
        lo = int(a[:2]) * 60 + int(a[3:5])
        hi = int(b[:2]) * 60 + int(b[3:5])
        if lo <= cur < hi if lo <= hi else (cur >= lo or cur < hi):
            return True
    return False


class Jobs:
    def __init__(self, adapters: Any) -> None:
        self.a = adapters

    async def qdrant_keepalive(self) -> None:
        try:
            ms = await self.a.vector.ping()
            log.info("qdrant_keepalive", latency_ms=round(ms, 1))
        except ServiceUnavailable as e:
            log.warning("qdrant_keepalive_failed", reason=e.reason)

    async def neon_warmup(self) -> None:
        if not in_window(self.a.settings.neon_warmup_windows):
            return
        try:
            await self.a.db.ping()
        except ServiceUnavailable:
            log.warning("neon_warmup_failed")

    async def upstash_budget(self) -> None:
        s = self.a.settings
        if not s.is_managed:
            return
        try:
            used = await self.a.hot.month_usage()
            flag = f"alert:budget:{month_key()}"
            if used >= 0.8 * s.upstash_monthly_command_budget and not await self.a.hot.get(flag):
                await self.a.hot.setex(flag, 40 * 86400, "1")
                msg = f"Upstash usage {used:,} of {s.upstash_monthly_command_budget:,} commands this month (>= 80%)."
                log.warning("upstash_budget_80pct", used=used)
                await send_email(s.alert_email, "SentinelAI: Upstash budget at 80%", msg)
        except ServiceUnavailable:
            pass

    async def retention(self) -> None:
        try:
            log.info("retention_done", **await archive_old(self.a))
        except Exception:  # noqa: BLE001
            log.exception("retention_failed")

    async def drift(self) -> None:
        try:
            r = await compute_drift(self.a)
            log.info("drift_computed", available=r.get("available"), drift=r.get("dataset_drift"))
        except Exception:  # noqa: BLE001
            log.exception("drift_failed")

    async def case_memory_resync(self, since: datetime | None = None) -> int:
        """Re-embed labelled cases into case_memory (idempotent). Nightly: last 2 days.
        `since=datetime.min` re-embeds everything (after switching embedders: `make reembed`)."""
        since = since or datetime.now(UTC) - timedelta(days=2)

        async def q(s: Any) -> list[tuple]:
            return (
                await s.execute(
                    select(AnalystLabel, Transaction, Prediction)
                    .join(Transaction, Transaction.id == AnalystLabel.txn_id)
                    .outerjoin(Prediction, Prediction.txn_id == AnalystLabel.txn_id)
                    .where(AnalystLabel.created_at >= since, AnalystLabel.label.in_(["fraud", "legit"]))
                )
            ).all()

        try:
            rows = await self.a.db.run(q, timeout_s=30)
            for lab, t, p in rows:  # idempotent upserts (deterministic point ids)
                feats = p.features if p else {}
                summ = case_summary(feats, t.type, float(t.amount), lab.label, lab.comment)
                await self.a.vector.upsert_case(
                    str(t.id),
                    self.a.embedder.dense([summ])[0],
                    {
                        "label": lab.label,
                        "typology": typology(feats, t.type),
                        "amount_band": amount_band(float(t.amount)),
                        "type": t.type,
                        "month": t.ts.strftime("%Y-%m"),
                        "score_at_time": t.final_score,
                        "summary": summ,
                    },
                )
            log.info("case_memory_resync", upserted=len(rows), embedder=self.a.embedder.model_id)
            return len(rows)
        except ServiceUnavailable as e:
            log.warning("case_memory_resync_deferred", reason=e.reason)
            return 0

    async def weekly_retrain(self) -> None:
        rc = await asyncio.to_thread(
            subprocess.call, [sys.executable, "-m", "ml.scripts.retrain_weekly", "--fast"]
        )  # noqa: S603
        log.info("weekly_retrain_finished", rc=rc)


async def main() -> None:
    configure_logging()
    a = build_adapters(direct=True)
    j = Jobs(a)
    sch = AsyncIOScheduler(timezone="UTC")
    sch.add_job(j.qdrant_keepalive, CronTrigger(hour=6, minute=0), id="qdrant_keepalive")
    sch.add_job(j.neon_warmup, "interval", minutes=4, id="neon_warmup")
    sch.add_job(j.upstash_budget, "interval", hours=1, id="upstash_budget", next_run_time=datetime.now(UTC))
    sch.add_job(j.retention, CronTrigger(hour=21, minute=30), id="retention")
    sch.add_job(j.drift, "interval", hours=6, id="drift")
    sch.add_job(j.case_memory_resync, CronTrigger(hour=22, minute=0), id="case_memory_resync")
    sch.add_job(j.weekly_retrain, CronTrigger(day_of_week="sun", hour=20, minute=30), id="weekly_retrain")
    sch.start()
    log.info("scheduler_started", jobs=[x.id for x in sch.get_jobs()])
    await j.qdrant_keepalive()
    stop = asyncio.Event()
    install_stop(stop)
    await stop.wait()
    sch.shutdown()


if __name__ == "__main__":
    asyncio.run(main())
