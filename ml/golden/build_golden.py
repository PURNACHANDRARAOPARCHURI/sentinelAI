"""Build the GOLDEN evaluation set (frozen; never used for training, tuning or threshold selection).

It is a separate simulated world (different seed, different customers, mule rings and fraudsters than any
training run) with every fraud typology and every hard-legitimate case oversampled, so each one has enough
rows for a per-scenario detection rate. The first 60% of the timeline is HISTORY (profiles, the transaction
graph, confirmed cases for the RAG memory - what a bank has already seen); the last 40% is EVALUATED.

    python -m ml.golden.build_golden            # writes data/golden/golden_v1.parquet + meta + manifest

Re-running reproduces identical data (same seed -> same content hash, locked in golden_v1.lock.json) so an
accidental change to the generator is detected instead of silently moving the benchmark.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from ml.data.synth_upi import FRAUD_SCENARIOS, GENERATOR_VERSION, LEGIT_HARD, generate  # noqa: E402

GOLDEN_VERSION = "golden_v1"
GOLDEN_SEED = 20261110  # NOT the training seed (7)
EVAL_FROM = 0.60  # share of the timeline used as history
LOCK = Path(__file__).with_name(
    f"{GOLDEN_VERSION}.lock.json"
)  # expected content hash, shipped with the code


def content_hash(df) -> str:  # noqa: ANN001 - over the DATA, not the parquet bytes (stable across pyarrow)
    import pandas as pd

    return hashlib.sha256(
        pd.util.hash_pandas_object(df, index=True).values.tobytes()
    ).hexdigest()


def fingerprint(df) -> dict:  # noqa: ANN001
    """What the benchmark depends on, robust to last-bit float differences between platforms (Windows vs
    Linux libm give 1-ulp different lognormal draws, so a byte/bit hash of the data is NOT portable)."""
    ev = df[df["eval"] == 1]
    return {
        "rows": int(len(df)),
        "eval_rows": int(len(ev)),
        "eval_frauds": int(ev.is_fraud.sum()),
        "eval_by_scenario": {
            k: int(v) for k, v in sorted(ev.scenario.value_counts().items())
        },
        "amount_total": float(round(df.amount.sum(), -3)),
    }


def same(a: dict, b: dict) -> bool:
    exact = all(
        a[k] == b[k] for k in ("rows", "eval_rows", "eval_frauds", "eval_by_scenario")
    )
    return exact and abs(a["amount_total"] - b["amount_total"]) <= 1e-4 * max(
        abs(b["amount_total"]), 1.0
    )


def ensure(golden_dir: Path) -> None:
    """Build the golden set if it is absent (Kaggle / fresh clone) and verify it against the lock."""
    import pandas as pd

    data = golden_dir / f"{GOLDEN_VERSION}.parquet"
    if not data.exists():
        build(golden_dir)
    if LOCK.exists():
        want = json.loads(LOCK.read_text())["fingerprint"]
        got = fingerprint(pd.read_parquet(data))
        if not same(got, want):
            raise RuntimeError(
                f"golden set changed: {got} != locked {want} (bump GOLDEN_VERSION)"
            )


def build(out_dir: Path) -> dict:
    import pandas as pd

    df, meta = generate(
        n_customers=1500,
        days=30,
        fraud_rate=0.05,  # oversampled: every typology needs enough rows to measure
        seed=GOLDEN_SEED,
        n_mule_rings=8,
        hard_legit_rate=0.35,
    )
    t_cut = df.ts.min() + EVAL_FROM * (df.ts.max() - df.ts.min())
    df["eval"] = (df.ts >= t_cut).astype(int)
    out_dir.mkdir(parents=True, exist_ok=True)
    data = out_dir / f"{GOLDEN_VERSION}.parquet"
    df.to_parquet(data, index=False)
    (out_dir / f"{GOLDEN_VERSION}_meta.json").write_text(
        json.dumps(
            {
                "blacklist": meta["blacklist"],
                "created": meta["created"],
                "mules": meta["mules"],
            }
        )
    )
    ev = df[df["eval"] == 1]
    counts = ev.groupby("scenario")["is_fraud"].size().to_dict()
    missing = [s for s in (*FRAUD_SCENARIOS, *LEGIT_HARD) if counts.get(s, 0) < 15]
    manifest = {
        "version": GOLDEN_VERSION,
        "generator_version": GENERATOR_VERSION,
        "seed": GOLDEN_SEED,
        "rows": len(df),
        "eval_rows": len(ev),
        "eval_frauds": int(ev.is_fraud.sum()),
        "eval_from_ts": float(t_cut),
        "eval_counts_by_scenario": {k: int(v) for k, v in sorted(counts.items())},
        "thin_scenarios": missing,
        "content_sha256": content_hash(pd.read_parquet(data)),  # this platform only
        "fingerprint": fingerprint(pd.read_parquet(data)),
        "note": "synthetic; measures regressions and per-typology coverage, not real-world accuracy",
    }
    (out_dir / f"{GOLDEN_VERSION}_manifest.json").write_text(
        json.dumps(manifest, indent=2)
    )
    return manifest


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "data" / "golden"))
    ap.add_argument(
        "--lock",
        action="store_true",
        help="record this build as the expected golden content",
    )
    a = ap.parse_args()
    m = build(Path(a.out))
    if a.lock:
        LOCK.write_text(
            json.dumps(
                {"version": GOLDEN_VERSION, "fingerprint": m["fingerprint"]},
                indent=2,
            )
        )
    print(json.dumps(m, indent=2))


if __name__ == "__main__":
    main()
