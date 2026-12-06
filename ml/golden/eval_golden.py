"""Score a model bundle on the GOLDEN set through the SERVING code (app.scoring.bundle.TrainedBundle) and check
it against the project benchmarks - overall and per fraud typology / hard-legitimate case.

    python -m ml.golden.eval_golden --bundle artifacts/models/<version> [--strict]

Writes <bundle>/golden_report.json. --strict exits 1 when a benchmark fails (CI / promotion gate).

Serving parity: features via build_feature_frame (the offline twin of compute_features), the same agent
vectors, the same RAG featurizer and Qdrant query as the live agent, the fast path rule (stacker v1 below
`approve_below` and no watch-listed counterparty skips the agents) and the same decide() thresholds.
Not replayed: admin-configured hard rules (none are seeded by default) - so this is the MODEL benchmark.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import pandas as pd

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT))

from app.agents.base import rag_confidence  # noqa: E402
from app.features.features import build_feature_frame  # noqa: E402
from app.scoring.bundle import TrainedBundle  # noqa: E402
from app.scoring.contracts import RAG_COLUMNS  # noqa: E402
from app.scoring.decision import decide  # noqa: E402
from ml.data.synth_upi import FRAUD_SCENARIOS, LEGIT_HARD  # noqa: E402
from ml.evaluate import report  # noqa: E402
from ml.golden.build_golden import GOLDEN_VERSION, ensure  # noqa: E402

# ---- the benchmarks (one place; the training report and the UI quote these)
BENCH = {
    "system_recall_at_p80": 0.85,  # project target: >= 85% of fraud caught at >= 80% precision
    "fraud_scenario_caught": 0.80,  # each typology: >= 80% not auto-approved (OTP or analyst review)
    "legit_hard_false_review": 0.10,  # each hard-legit case: <= 10% held for analyst review
    "normal_false_review": 0.01,  # everyday payments: <= 1% held for review
    "normal_friction": 0.05,  # everyday payments: <= 5% asked for OTP or review
    "agent_pr_auc": 0.90,  # each AI agent on its own
    "model_pr_auc": 0.90,  # each supervised base model and the v1 stacker on their own
}
AGENTS = ("behavioral", "context", "rag", "network")
# supervised scorers gated on golden; ECOD is an unsupervised anomaly detector that only feeds the stacker,
# so it is reported but not gated (its PR-AUC is not meant to stand on its own)
MODELS = ("xgb", "lgb", "cat", "stacker_v1")
MODELS_INFO = ("ecod",)


def _f(d: dict[str, Any], k: str, default: float = 0.0) -> float:
    try:
        return float(d.get(k, default))
    except (TypeError, ValueError):
        return default


def evaluate(bundle_dir: Path, golden_dir: Path, corpus_dir: Path) -> dict[str, Any]:
    from app.adapters.registry import make_embedder
    from ml.train_all import RagFeaturizer, agent_frames, summaries, train_graph

    t0 = time.time()
    ensure(golden_dir)
    df = pd.read_parquet(golden_dir / f"{GOLDEN_VERSION}.parquet")
    meta = json.loads((golden_dir / f"{GOLDEN_VERSION}_meta.json").read_text())
    hist, ev = df.index[df["eval"] == 0], df.index[df["eval"] == 1]
    gfeat, _ = train_graph(df.loc[hist], set(meta["blacklist"]), meta["created"])
    F = build_feature_frame(df, receiver_graph=gfeat).fillna(0.0)
    A = agent_frames(df, F, gfeat)
    y = df["is_fraud"].to_numpy()

    emb = make_embedder(os.environ.get("EMBED_MODEL_DIR") or None)
    S = summaries(df, F)
    rag = RagFeaturizer(
        emb, S.loc[hist], y[hist], corpus_dir
    )  # confirmed history = case memory

    b = TrainedBundle(bundle_dir)
    th = b.thresholds
    rows = []
    for i in ev:
        feats = {k: float(v) for k, v in F.loc[i].items()}
        base = b.base(feats)
        s1 = b.stack_v1(base.scores)
        rg, sg = gfeat.get(df.at[i, "receiver"], {}), gfeat.get(df.at[i, "sender"], {})
        watch = (
            _f(rg, "mule_score") > 0.5
            or _f(rg, "hops_to_blacklist", 99) <= 1
            or _f(sg, "mule_score") > 0.5
        )
        rv = rag.features(S.at[i])
        ag = {
            "behavioral": (
                b.behavioral(list(A["behavioral"][i])),
                float(A["conf_behavioral"][i]),
            ),
            "context": (b.context(list(A["context"][i])), float(A["conf_context"][i])),
            "network": (b.network(list(A["network"][i])), float(A["conf_network"][i])),
            "rag": (
                b.rag(list(rv[: len(RAG_COLUMNS)])),
                rag_confidence(int(rv[-2]), int(rv[-1])),
            ),
        }
        fast = s1 < float(th.get("approve_below", 0.3)) and not watch
        final = s1 if fast else b.stack_v2(s1, base.scores, ag)
        rows.append(
            {"i": i, "final": final, "fast": fast, "decision": decide(final, th)}
            | {f"agent_{k}": v[0] for k, v in ag.items()}
            | {f"model_{k}": float(v) for k, v in base.scores.items()}
            | {"model_stacker_v1": s1}
        )
    R = pd.DataFrame(rows).set_index("i").join(df[["scenario", "is_fraud", "amount"]])

    out: dict[str, Any] = {
        "golden": json.loads(
            (golden_dir / f"{GOLDEN_VERSION}_manifest.json").read_text()
        )["fingerprint"]["eval_rows"],
        "bundle": bundle_dir.name,
        "thresholds": th,
        "system": report(R.is_fraud, R.final, name="system"),
        "agents": {
            a: report(R.is_fraud, R[f"agent_{a}"], name=a)["pr_auc"] for a in AGENTS
        },
        "models": {
            m: report(R.is_fraud, R[f"model_{m}"], name=m)["pr_auc"]
            for m in (*MODELS, *MODELS_INFO)
            if f"model_{m}" in R
        },
        "fast_path_share": round(float(R.fast.mean()), 4),
        "scenarios": {},
        "seconds": round(time.time() - t0, 1),
    }
    for sc, g in R.groupby("scenario"):
        d = g.decision.value_counts(normalize=True)
        out["scenarios"][sc] = {
            "n": len(g),
            "fraud": bool(g.is_fraud.iloc[0]),
            "approve": round(float(d.get("APPROVE", 0)), 4),
            "step_up": round(float(d.get("STEP_UP", 0)), 4),
            "review": round(float(d.get("REVIEW", 0)), 4),
            "median_score": round(float(g.final.median()), 4),
        }
    out["checks"] = checks(out)
    out["passed"] = all(c["ok"] for c in out["checks"])
    return out


def checks(r: dict[str, Any]) -> list[dict[str, Any]]:
    c: list[dict[str, Any]] = []

    def add(name: str, value: float, limit: float, higher_is_better: bool) -> None:
        ok = value >= limit if higher_is_better else value <= limit
        c.append(
            {"check": name, "value": round(value, 4), "limit": limit, "ok": bool(ok)}
        )

    add(
        "system recall@P80",
        r["system"]["recall_at_p80"],
        BENCH["system_recall_at_p80"],
        True,
    )
    sc = r["scenarios"]
    for s in FRAUD_SCENARIOS:
        if s in sc:
            add(
                f"{s}: caught",
                1 - sc[s]["approve"],
                BENCH["fraud_scenario_caught"],
                True,
            )
    for s in LEGIT_HARD:
        if s in sc:
            add(
                f"{s}: false review",
                sc[s]["review"],
                BENCH["legit_hard_false_review"],
                False,
            )
    if "normal" in sc:
        add(
            "normal: false review",
            sc["normal"]["review"],
            BENCH["normal_false_review"],
            False,
        )
        add(
            "normal: friction",
            1 - sc["normal"]["approve"],
            BENCH["normal_friction"],
            False,
        )
    for a, v in r["agents"].items():
        add(f"agent {a}: PR-AUC", v, BENCH["agent_pr_auc"], True)
    for m, v in r.get("models", {}).items():
        if m in MODELS:
            add(f"model {m}: PR-AUC", v, BENCH["model_pr_auc"], True)
    return c


def print_report(r: dict[str, Any]) -> None:
    s = r["system"]
    print(
        f"GOLDEN {r['golden']} | bundle {r['bundle']} | {r['seconds']} s | fast path {r['fast_path_share']:.1%}"
    )
    print(
        f"  system PR-AUC {s['pr_auc']}  recall@P80 {s['recall_at_p80']}  ROC-AUC {s['roc_auc']}"
    )
    print("  models  " + "  ".join(f"{k} {v}" for k, v in r.get("models", {}).items()))
    print("  agents  " + "  ".join(f"{k} {v}" for k, v in r["agents"].items()))
    print(f"  {'scenario':<20}{'n':>6} {'approve':>8} {'OTP':>6} {'review':>7}")
    for k, v in sorted(
        r["scenarios"].items(), key=lambda kv: (not kv[1]["fraud"], kv[0])
    ):
        print(
            f"  {k:<20}{v['n']:>6} {v['approve']:>8.1%} {v['step_up']:>6.1%} {v['review']:>7.1%}"
        )
    for ch in r["checks"]:
        print(
            f"  {'PASS' if ch['ok'] else 'FAIL'}  {ch['check']:<34} {ch['value']:<8} limit {ch['limit']}"
        )
    print("GOLDEN PASSED" if r["passed"] else "GOLDEN FAILED")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--bundle", required=True)
    ap.add_argument("--golden", default=str(ROOT / "data" / "golden"))
    ap.add_argument("--corpus", default=str(ROOT / "ml" / "corpus"))
    ap.add_argument("--strict", action="store_true")
    a = ap.parse_args()
    r = evaluate(Path(a.bundle), Path(a.golden), Path(a.corpus))
    Path(a.bundle, "golden_report.json").write_text(
        json.dumps(r, indent=2, default=str)
    )
    print_report(r)
    if a.strict and not r["passed"]:
        sys.exit(1)


if __name__ == "__main__":
    main()
