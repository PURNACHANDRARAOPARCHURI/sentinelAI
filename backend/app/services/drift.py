"""Evidently data-drift report: reference = training holdout features, current = recent live features."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import desc, select

from app.db.models import Prediction
from app.features.features import FEATURE_COLUMNS

log = structlog.get_logger()
KEY = [
    "amount_zscore",
    "amount",
    "sender_txn_count_1h",
    "new_receiver",
    "new_device",
    "is_night",
    "amount_to_balance_ratio",
    "recv_mule_score",
    "recv_fan_in_ratio",
    "seconds_since_last_txn",
]


async def compute_drift(adapters: Any, hours: int = 24, min_rows: int = 50) -> dict[str, Any]:
    import pandas as pd

    art = Path(adapters.settings.artifacts_dir)
    cur_file = art / "models" / "CURRENT"
    if not cur_file.exists():
        return {"available": False, "detail": "no trained model reference"}
    ref_path = art / "models" / cur_file.read_text().strip() / "reference_features.parquet"
    if not ref_path.exists():
        return {"available": False, "detail": "reference features missing"}
    ref = pd.read_parquet(ref_path).drop(columns=["is_fraud"], errors="ignore")
    since = datetime.now(UTC) - timedelta(hours=hours)

    async def q(s: Any) -> list[dict]:
        rows = (
            await s.execute(
                select(Prediction.features)
                .where(Prediction.created_at >= since, Prediction.path != "seed")
                .order_by(desc(Prediction.created_at))
                .limit(5000)
            )
        ).scalars()
        return list(rows)

    rows = await adapters.db.run(q, timeout_s=30)
    if len(rows) < min_rows:
        return {
            "available": False,
            "detail": f"only {len(rows)} live predictions in {hours}h (need {min_rows})",
        }
    cur = pd.DataFrame(rows).reindex(columns=FEATURE_COLUMNS).fillna(0.0)
    cols = [c for c in FEATURE_COLUMNS if ref[c].nunique() > 1]
    try:  # evidently >= 0.7 keeps the Report API under evidently.legacy
        from evidently.legacy.metric_preset import DataDriftPreset
        from evidently.legacy.report import Report
    except ImportError:  # evidently 0.4-0.6
        from evidently.metric_preset import DataDriftPreset  # type: ignore[no-redef,unused-ignore]
        from evidently.report import Report  # type: ignore[no-redef,unused-ignore]

    rep = Report(metrics=[DataDriftPreset(columns=cols)])
    rep.run(reference_data=ref[cols], current_data=cur[cols])
    d = rep.as_dict()
    summary: dict[str, Any] = next(
        (m["result"] for m in d["metrics"] if "share_of_drifted_columns" in m.get("result", {})), {}
    )
    by_col: dict[str, Any] = next(
        (m["result"]["drift_by_columns"] for m in d["metrics"] if "drift_by_columns" in m.get("result", {})),
        {},
    )
    out = {
        "available": True,
        "computed_at": datetime.now(UTC).isoformat(),
        "window_hours": hours,
        "rows_current": len(cur),
        "rows_reference": len(ref),
        "dataset_drift": bool(summary.get("dataset_drift")),
        "share_drifted": summary.get("share_of_drifted_columns"),
        "drifted_columns": summary.get("number_of_drifted_columns"),
        "columns": [
            {
                "column": c,
                "drift_score": round(float(v.get("drift_score", 0)), 4),
                "drift_detected": bool(v.get("drift_detected")),
                "test": v.get("stattest_name"),
            }
            for c, v in sorted(by_col.items(), key=lambda kv: (kv[0] not in KEY, kv[0]))
        ],
    }
    (art / "drift").mkdir(parents=True, exist_ok=True)
    (art / "drift" / "latest.json").write_text(json.dumps(out, indent=2))
    rep.save_html(str(art / "drift" / "latest.html"))
    return out
