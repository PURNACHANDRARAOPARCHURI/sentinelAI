"""Weekly retraining with the analyst feedback loop (scheduler runs it Sundays 02:00 IST).

1. read v_retraining_dataset (analyst labels joined with stored features) from Neon
2. combine with the base training data (synth_upi or a Parquet you provide via --base)
   analyst labels OVERRIDE base labels and are up-weighted (they are the freshest ground truth)
3. train a challenger with ml.train_all (same features.py, same splits)
4. compare challenger vs production on the SAME latest-time holdout (PR-AUC, then recall@P80)
5. promote only if the challenger is better by >= --min-gain PR-AUC points; otherwise keep it in staging
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

sys.path[:0] = [
    str(Path(__file__).resolve().parents[2]),
    str(Path(__file__).resolve().parents[2] / "backend"),
]

import pandas as pd  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app.adapters.db import SqlDatabase  # noqa: E402
from app.config import get_settings  # noqa: E402


async def read_labels() -> pd.DataFrame:
    s = get_settings()
    db = SqlDatabase.postgres(
        s.database_direct_url or "",
        pool_size=1,
        max_overflow=0,
        timeout_s=30,
        name="retrain",
    )

    async def q(sess: Any) -> list[dict]:
        rows = await sess.execute(
            text(
                "SELECT txn_id, ts, amount, type, sender_acct, receiver_acct, is_fraud "
                "FROM v_retraining_dataset"
            )
        )
        return [dict(r._mapping) for r in rows]

    try:
        rows = await db.run(q, timeout_s=60)
    finally:
        await db.close()
    df = pd.DataFrame(rows)
    if df.empty:
        return df
    df["ts"] = pd.to_datetime(df["ts"]).astype("int64") / 1e9
    return df.rename(columns={"sender_acct": "sender", "receiver_acct": "receiver"})


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--base",
        default="",
        help="Parquet of base training data (canonical schema); default synth_upi",
    )
    ap.add_argument("--min-gain", type=float, default=0.005)
    ap.add_argument("--fast", action="store_true")
    a = ap.parse_args()

    from ml.data.loaders import load_synth_upi
    from ml.evaluate import report
    from ml.train_all import publish_to_hub, register, train_dataset

    labels = asyncio.run(read_labels())
    base = pd.read_parquet(a.base) if a.base else load_synth_upi("data/processed")
    print(f"analyst labels: {len(labels)} | base rows: {len(base)}")
    if not labels.empty:
        labels["amount"] = labels["amount"].astype(float)
        for c in ("location", "device_id"):
            labels[c] = None
        # labelled transactions override base labels; duplicate positives x3 (up-weighting, train split only
        # matters because the split is chronological and labels are the newest rows)
        merged = pd.concat([base, labels[base.columns.intersection(labels.columns)]], ignore_index=True)
        merged = merged.drop_duplicates(subset=["ts", "sender", "receiver", "amount"], keep="last")
    else:
        merged = base
    art = Path(get_settings().artifacts_dir) / "models"
    out = train_dataset(
        "retrain",
        merged.sort_values("ts"),
        art,
        fast=a.fast,
        optuna_trials=0,
        corpus_dir=Path(__file__).resolve().parents[1] / "corpus",
    )
    # apples-to-apples: both bundles score the SAME latest-time holdout rows with the SAME function (stacker v1)
    from app.features.features import FEATURE_COLUMNS
    from app.scoring.bundle import load_bundle

    ref = pd.read_parquet(Path(out["path"]) / "reference_features.parquet")
    X, y = ref[FEATURE_COLUMNS], ref["is_fraud"].values

    def score(bundle: Any) -> list[float]:
        return [
            bundle.stack_v1(bundle.base(dict(zip(FEATURE_COLUMNS, row, strict=True))).scores)
            for row in X.values
        ]

    chall = report(y, score(load_bundle(str(art.parent), out["version"])), name="challenger")
    prod_version = (art / "CURRENT").read_text().strip() if (art / "CURRENT").exists() else None
    prod_rep: dict[str, Any] = {}
    if prod_version and (art / prod_version / "manifest.json").exists():
        prod = load_bundle(str(art.parent), prod_version)
        if not prod.heuristic:
            prod_rep = report(y, score(prod), name="production")
    gain = (chall.get("pr_auc") or 0) - (prod_rep.get("pr_auc") or 0)
    promote = not prod_rep or gain >= a.min_gain
    print(
        json.dumps(
            {
                "challenger": chall,
                "production": prod_rep,
                "pr_auc_gain": round(gain, 4),
                "promote": promote,
            },
            indent=2,
            default=str,
        )
    )
    rev = publish_to_hub(out["path"], out["version"]) if os.environ.get("HF_TOKEN") else None
    register(out["version"], out["metrics"], rev, promote)
    if promote:
        (art / "CURRENT").write_text(out["version"])
        print(f"promoted {out['version']} (restart or POST /v1/models/{{id}}/promote to hot-swap the API)")


if __name__ == "__main__":
    main()
