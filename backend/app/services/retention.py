"""Retention: archive transactions older than 90 days to Parquet, then delete them from Neon (<1 GB free tier).

Child rows (predictions, agent outputs, explanations, cases) cascade. The audit log is insert-only and
is NOT deleted (it only references ids). Archive files: data/archive/transactions_<YYYY-MM-DD>.parquet.
Delete happens only after the Parquet file is written and re-read successfully.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import delete, select

from app.db.models import Prediction, Transaction
from app.services.persistence import audit

log = structlog.get_logger()
RETENTION_DAYS = 90
BATCH = 5000


async def archive_old(adapters: Any, archive_dir: str = "data/archive") -> dict[str, int]:
    import pandas as pd

    cutoff = datetime.now(UTC) - timedelta(days=RETENTION_DAYS)
    total = 0
    Path(archive_dir).mkdir(parents=True, exist_ok=True)
    while True:

        async def fetch(s: Any) -> list[dict]:
            rows = (
                await s.execute(
                    select(Transaction, Prediction)
                    .outerjoin(Prediction, Prediction.txn_id == Transaction.id)
                    .where(Transaction.ts < cutoff)
                    .order_by(Transaction.ts)
                    .limit(BATCH)
                )
            ).all()
            return [
                {
                    "id": str(t.id),
                    "ts": t.ts,
                    "sender_acct": t.sender_acct,
                    "receiver_acct": t.receiver_acct,
                    "amount": float(t.amount),
                    "type": t.type,
                    "status": t.status,
                    "decision": t.decision,
                    "final_score": t.final_score,
                    "model_version": p.model_version if p else None,
                    "features": p.features if p else None,
                }
                for t, p in rows
            ]

        rows = await adapters.db.run(fetch, timeout_s=60)
        if not rows:
            break
        df = pd.DataFrame(rows)
        df["features"] = df["features"].astype(str)
        f = Path(archive_dir) / f"transactions_{rows[-1]['ts']:%Y-%m-%d}_{total}.parquet"
        df.to_parquet(f, index=False)
        if len(pd.read_parquet(f)) != len(rows):  # verify before deleting
            raise RuntimeError(f"archive verification failed for {f}")
        ids = [r["id"] for r in rows]

        async def remove(s: Any, ids: list[str] = ids, f: Path = f) -> None:  # bind loop values explicitly
            import uuid

            await s.execute(delete(Transaction).where(Transaction.id.in_([uuid.UUID(i) for i in ids])))
            await audit(s, "scheduler", "retention_archive", f"file:{f.name}", {"rows": len(ids)})

        await adapters.db.run(remove, timeout_s=60)
        total += len(rows)
        log.info("retention_batch_archived", rows=len(rows), file=str(f))
        if len(rows) < BATCH:
            break
    return {"archived": total}
