"""Train every model the API serves, for one or more datasets, with time-based splits.

    python -m ml.train_all --dataset synth_upi --fast                 # bootstrap (CPU, minutes)
    python -m ml.train_all --dataset paysim --data-root /kaggle/input # Kaggle / Colab
    python -m ml.train_all --dataset all --deploy synth_upi           # full report + deployable bundle

Methodology
  * chronological split 60 / 20 / 20  -> train | valid (= cal half + stack half) | test (held out)
  * graph features + "known-bad" list are built from TRAIN-period edges only (no look-ahead)
  * class imbalance: scale_pos_weight / class weights; NO resampling on valid/test
  * base models fit on train; isotonic calibrators fit on the valid-cal half (out-of-sample)
  * stackers v1/v2 fit on the valid-stack half using out-of-fold (never-seen-by-base-model) scores
  * thresholds chosen by expected cost (Rs.) on the valid-stack half
  * metrics on test: precision, recall, F1, PR-AUC, ROC-AUC, recall@1% FPR, recall@P>=0.80, confusion matrix
Synthetic-data metrics are NOT evidence of real-world performance.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

sys.path.insert(
    0, str(Path(__file__).resolve().parents[1] / "backend")
)  # repo checkout (Kaggle)
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.agents.base import (  # noqa: E402
    behavioral_confidence,
    context_confidence,
    network_confidence,
    rag_confidence,
)
from app.agents.rag import rag_vector, summarize  # noqa: E402
from app.features.features import (  # noqa: E402
    BEHAVIORAL_COLUMNS,
    CONTEXT_COLUMNS,
    FEATURE_COLUMNS,
    NETWORK_COLUMNS,
    behavioral_vector,
    build_feature_frame,
    context_vector,
    network_vector,
)
from app.graph.compute import Edge, compute_graph_features  # noqa: E402
from app.scoring.calibrated import CalibratedLR, FastECOD, PassThrough, QuantileScaler  # noqa: E402
from app.scoring.contracts import (
    AGENTS,
    BASE_MODELS,
    MANIFEST_FILES,
    RAG_COLUMNS,
    stacker_v1_vector,
    stacker_v2_vector,
)  # noqa: E402
from ml.data.loaders import LOADERS  # noqa: E402
from ml.evaluate import meets_target, report, time_split  # noqa: E402
from ml.thresholds import choose_thresholds  # noqa: E402

GRAPH_FEATS = [c for c in FEATURE_COLUMNS if c.startswith("recv_")]


def log(msg: str) -> None:
    print(f"[{datetime.now(UTC):%H:%M:%S}] {msg}", flush=True)


# ============================================================================ graph (train period only)
def train_graph(
    train: pd.DataFrame,
    extra_blacklist: set[str] | None = None,
    account_created: dict[str, float] | None = None,
) -> tuple[dict[str, dict], set[str]]:
    agg = (
        train.groupby(["sender", "receiver"])
        .agg(
            tx_count=("amount", "size"),
            amount_sum=("amount", "sum"),
            first_ts=("ts", "min"),
            last_ts=("ts", "max"),
        )
        .reset_index()
    )
    edges = [
        Edge(
            r.sender,
            r.receiver,
            int(r.tx_count),
            float(r.amount_sum),
            float(r.first_ts),
            float(r.last_ts),
        )
        for r in agg.itertuples(index=False)
    ]
    # "known bad" = what an FIU / NPCI watch-list would realistically hold: intelligence that is OLDER
    # (first half of the train window) and INCOMPLETE (50% sample). Using every fraud receiver in the
    # whole window put every mule on the list (hops=0) and the model never learned "1-2 hops from a
    # known-bad account" - exactly the case that matters at serving time.
    older = train[train.ts <= train.ts.quantile(0.5)]
    cand = sorted(
        older.loc[older.is_fraud == 1, "receiver"]
        .value_counts()
        .loc[lambda s: s >= 2]
        .index
    )
    rng = np.random.default_rng(13)
    bad = {a for a in cand if rng.random() < 0.5}
    bad |= extra_blacklist or set()
    # account age: real opening dates when the dataset has them (serving uses accounts.created_at),
    # otherwise first-seen time as the best available proxy
    created = {
        **train.groupby("sender")["ts"].min().to_dict(),
        **(account_created or {}),
    }
    gfeat = compute_graph_features(
        edges, now_ts=float(train.ts.max()), blacklist=bad, account_created=created
    )
    return gfeat, bad


# ============================================================================ base models
MODEL_LIBS = ("numpy", "pandas", "sklearn", "xgboost", "lightgbm", "catboost", "joblib")


def model_lib_versions() -> dict[str, str]:
    import importlib

    out = {}
    for m in MODEL_LIBS:
        try:
            out[m] = str(importlib.import_module(m).__version__)
        except Exception:  # noqa: BLE001
            out[m] = "missing"
    return out


def lgb_params(y: np.ndarray, **over: Any) -> dict[str, Any]:
    """LightGBM under extreme imbalance (PaySim 0.4%, IBM AML 0.16%): the raw neg/pos ratio (250-600x) as
    scale_pos_weight makes leaf values explode and the model collapses (PR-AUC 0.006 on IBM AML in run 1).
    sqrt(ratio) + max_delta_step bound each update; probabilities are re-calibrated (isotonic) afterwards."""
    ratio = float((y == 0).sum() / max((y == 1).sum(), 1))
    return {
        "objective": "binary",
        "learning_rate": 0.05,
        "num_leaves": 31,
        "min_data_in_leaf": 50,
        "feature_fraction": 0.8,
        "bagging_fraction": 0.8,
        "bagging_freq": 1,
        "scale_pos_weight": float(np.sqrt(ratio)),
        "max_delta_step": 2.0,
        "min_sum_hessian_in_leaf": 1e-2,
        "metric": "average_precision",
        "num_threads": os.cpu_count()
        or 4,  # explicit: the API image sets OMP_NUM_THREADS=1 for serving
        "verbose": -1,
        **over,
    }


def fit_lgb_early(
    X: np.ndarray,
    y: np.ndarray,
    params: dict[str, Any],
    rounds: int,
    feature_name: list[str] | None,
) -> Any:
    """Early stopping on the most recent 10% of the (time-ordered) training rows - never on test data."""
    import lightgbm as lgb

    k = int(len(y) * 0.9)
    if y[k:].sum() < 5 or y[:k].sum() < 5:  # too few positives to validate: plain fit
        return lgb.train(
            params,
            lgb.Dataset(X, y, feature_name=feature_name or "auto"),
            num_boost_round=rounds,
        )
    dtr = lgb.Dataset(X[:k], y[:k], feature_name=feature_name or "auto")
    dva = lgb.Dataset(X[k:], y[k:], reference=dtr)
    return lgb.train(
        params,
        dtr,
        num_boost_round=rounds,
        valid_sets=[dva],
        callbacks=[lgb.early_stopping(50, verbose=False)],
    )


def fit_base(
    X: pd.DataFrame, y: np.ndarray, fast: bool, xgb_params: dict | None = None
) -> dict[str, Any]:
    import xgboost as xgb
    from catboost import CatBoostClassifier
    from pyod.models.ecod import ECOD

    spw = float((y == 0).sum() / max((y == 1).sum(), 1))
    n = 200 if fast else 800
    p = {
        "objective": "binary:logistic",
        "eval_metric": "aucpr",
        "tree_method": "hist",
        "max_depth": 6,
        "eta": 0.08,
        "subsample": 0.8,
        "colsample_bytree": 0.8,
        "min_child_weight": 3,
        "scale_pos_weight": spw,
        "nthread": os.cpu_count() or 4,
        **(xgb_params or {}),
    }
    dm = xgb.DMatrix(
        X.values.astype(np.float32), label=y, feature_names=list(X.columns)
    )
    m_xgb = xgb.train(p, dm, num_boost_round=n)
    m_lgb = fit_lgb_early(
        X.values, y, lgb_params(y, num_leaves=63, min_data_in_leaf=40), n, None
    )
    m_cat = CatBoostClassifier(
        iterations=n,
        depth=6,
        learning_rate=0.08,
        auto_class_weights="Balanced",
        verbose=False,
        thread_count=os.cpu_count() or 4,
    )
    m_cat.fit(X.values, y)
    ecod_rows = (
        X.values if len(X) <= 200_000 else X.sample(200_000, random_state=7).values
    )
    m_ecod = FastECOD(ecod_rows)
    # sanity: identical ordering to PyOD's reference implementation on a sample
    ref = ECOD(contamination=0.01).fit(ecod_rows[:5000])
    probe = ecod_rows[:200]
    from scipy.stats import spearmanr

    rho = spearmanr(
        ref.decision_function(probe),
        FastECOD(ecod_rows[:5000]).decision_function(probe),
    ).statistic
    log(f"FastECOD vs PyOD ECOD rank correlation: {rho:.3f}")
    return {"xgb": m_xgb, "lgb": m_lgb, "cat": m_cat, "ecod": m_ecod}


def predict_base_raw(models: dict[str, Any], X: pd.DataFrame) -> dict[str, np.ndarray]:
    import xgboost as xgb

    x = X.values.astype(np.float32)
    return {
        "xgb": models["xgb"].predict(
            xgb.DMatrix(x, feature_names=models["xgb"].feature_names)
        ),
        "lgb": models["lgb"].predict(x),
        "cat": models["cat"].predict_proba(x)[:, 1],
        "ecod": models["ecod"].decision_function(x),
    }


def tune_xgb(
    X: pd.DataFrame, y: np.ndarray, Xv: pd.DataFrame, yv: np.ndarray, trials: int
) -> dict:
    import optuna
    import xgboost as xgb
    from sklearn.metrics import average_precision_score

    spw = float((y == 0).sum() / max((y == 1).sum(), 1))
    dtr = xgb.DMatrix(
        X.values.astype(np.float32), label=y, feature_names=list(X.columns)
    )
    dva = xgb.DMatrix(
        Xv.values.astype(np.float32), label=yv, feature_names=list(Xv.columns)
    )

    def obj(t: optuna.Trial) -> float:
        p = {
            "objective": "binary:logistic",
            "eval_metric": "aucpr",
            "tree_method": "hist",
            "max_depth": t.suggest_int("max_depth", 3, 10),
            "eta": t.suggest_float("eta", 0.02, 0.3, log=True),
            "subsample": t.suggest_float("subsample", 0.5, 1.0),
            "colsample_bytree": t.suggest_float("colsample_bytree", 0.5, 1.0),
            "min_child_weight": t.suggest_float("min_child_weight", 1, 20, log=True),
            "scale_pos_weight": spw * t.suggest_float("spw_mult", 0.25, 2.0, log=True),
        }
        m = xgb.train(
            p,
            dtr,
            num_boost_round=400,
            evals=[(dva, "v")],
            early_stopping_rounds=40,
            verbose_eval=False,
        )
        return float(average_precision_score(yv, m.predict(dva)))

    optuna.logging.set_verbosity(optuna.logging.WARNING)
    st = optuna.create_study(direction="maximize")
    st.optimize(obj, n_trials=trials)
    best = dict(st.best_params)
    best["scale_pos_weight"] = spw * best.pop("spw_mult")
    log(f"optuna best PR-AUC {st.best_value:.4f} {best}")
    return best


# ============================================================================ agent views
def agent_frames(
    df: pd.DataFrame, F: pd.DataFrame, gfeat: dict[str, dict]
) -> dict[str, np.ndarray]:
    last_loc = df.groupby("sender")["location"].transform(lambda s: s.ffill().shift(1))
    beh = np.array([behavioral_vector(r) for r in F.to_dict("records")])
    ctx = np.array(
        [
            context_vector(r, loc, prev if isinstance(prev, str) else None)
            for r, loc, prev in zip(
                F.to_dict("records"), df["location"], last_loc, strict=True
            )
        ]
    )
    net = np.array(
        [
            network_vector(gfeat.get(s, {}), gfeat.get(r, {}), f)
            for s, r, f in zip(
                df["sender"], df["receiver"], F.to_dict("records"), strict=True
            )
        ]
    )
    conf = {
        "behavioral": np.array(
            [behavioral_confidence(f) for f in F.to_dict("records")]
        ),
        "context": np.array(
            [
                context_confidence(
                    loc if isinstance(loc, str) else None,
                    p if isinstance(p, str) else None,
                )
                for loc, p in zip(df["location"], last_loc, strict=True)
            ]
        ),
        "network": np.array(
            [
                network_confidence(gfeat.get(s, {}), gfeat.get(r, {}))
                for s, r in zip(df["sender"], df["receiver"], strict=True)
            ]
        ),
    }
    return {
        "behavioral": beh,
        "context": ctx,
        "network": net,
        **{f"conf_{k}": v for k, v in conf.items()},
    }


def fit_lgb_small(X: np.ndarray, y: np.ndarray, cols: list[str], fast: bool) -> Any:
    return fit_lgb_early(X, y, lgb_params(y), 150 if fast else 400, cols)


# ============================================================================ RAG features (same retrieval as serving)
class RagFeaturizer:
    """Case memory = train-period fraud/legit pattern summaries; policy = ingested corpus.
    Uses the same embedder and the same Qdrant hybrid query as the live agent (in-memory Qdrant)."""

    def __init__(
        self,
        embedder: Any,
        train_summaries: pd.Series,
        train_y: np.ndarray,
        corpus_dir: Path,
    ) -> None:
        import asyncio

        from app.adapters.vector import VectorStore, make_qdrant_client
        from ml.scripts.ingest_policies import build_points

        self.e = embedder
        self.loop = asyncio.new_event_loop()
        self.vs = VectorStore(make_qdrant_client(":memory:", None), timeout_s=30)
        self.loop.run_until_complete(self.vs.ensure_collections())
        pts = build_points(corpus_dir, embedder)
        if pts:
            self.loop.run_until_complete(self.vs.upsert_policy_chunks(pts))
        self.mem: dict[str, np.ndarray] = {}
        for label, mask in (("fraud", train_y == 1), ("legit", train_y == 0)):
            uniq = train_summaries[mask].drop_duplicates().head(3000).tolist()
            self.mem[label] = (
                np.asarray(self.e.dense(uniq)) if uniq else np.zeros((0, 384))
            )
        self._cache: dict[str, tuple[float, float, float, int, int]] = {}

    def features(self, summary: str) -> tuple[float, float, float, int, int]:
        if summary in self._cache:
            return self._cache[summary]
        q = np.asarray(self.e.dense([summary])[0])
        sims = {
            k: (np.sort(m @ q)[-5:] if len(m) else np.array([]))
            for k, m in self.mem.items()
        }
        sp = self.e.sparse_query(summary)
        policy = self.loop.run_until_complete(
            self.vs.hybrid_policy_search(q.tolist(), sp, limit=5)
        )
        red = sum(1 for h in policy if h.payload.get("red_flag"))
        vec = rag_vector(
            sims["fraud"].tolist(), sims["legit"].tolist(), red
        )  # same as the live agent
        out = (*vec, len(sims["fraud"]) + len(sims["legit"]), len(policy))
        self._cache[summary] = out
        return out


def fit_rag_model(X: np.ndarray, y: np.ndarray) -> Any:
    """RAG agent head. The similarity features interact non-linearly (a high fraud similarity means little when
    the legit neighbours are just as close), which a linear model cannot express: on synth_upi a small boosted
    tree model scored PR-AUC 0.874 vs 0.722 for logistic regression. Both are tried; 3-fold CV picks one."""
    from sklearn.ensemble import HistGradientBoostingClassifier
    from sklearn.linear_model import LogisticRegression
    from sklearn.metrics import average_precision_score
    from sklearn.model_selection import StratifiedKFold, cross_val_predict
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler

    cands = {
        "hist_gb": HistGradientBoostingClassifier(
            max_iter=200,
            learning_rate=0.05,
            max_leaf_nodes=15,
            l2_regularization=1.0,
            random_state=42,
        ),
        "logreg": make_pipeline(
            StandardScaler(), LogisticRegression(class_weight="balanced", max_iter=2000)
        ),
    }
    if int(y.sum()) < 10:  # too few frauds to cross-validate: the stable linear model
        return cands["logreg"].fit(X, y)
    cv = StratifiedKFold(n_splits=3, shuffle=True, random_state=42)
    scores = {
        k: float(
            average_precision_score(
                y, cross_val_predict(m, X, y, cv=cv, method="predict_proba")[:, 1]
            )
        )
        for k, m in cands.items()
    }
    best = max(scores, key=lambda k: scores[k])
    log(f"RAG head CV PR-AUC {scores} -> {best}")
    return cands[best].fit(X, y)


def summaries(df: pd.DataFrame, F: pd.DataFrame) -> pd.Series:
    out = [
        summarize(str(t.type), float(t.amount), f)
        for t, f in zip(df.itertuples(index=False), F.to_dict("records"), strict=True)
    ]
    return pd.Series(out, index=df.index)


# ============================================================================ main per-dataset training
def train_dataset(
    name: str,
    df: pd.DataFrame,
    out_root: Path,
    *,
    fast: bool,
    optuna_trials: int,
    corpus_dir: Path,
    extra_blacklist: set[str] | None = None,
    account_created: dict[str, float] | None = None,
) -> dict[str, Any]:
    import joblib
    from sklearn.isotonic import IsotonicRegression
    from sklearn.linear_model import LogisticRegression

    from app.adapters.embeddings import HashEmbedder
    from app.adapters.registry import make_embedder

    t_start = time.time()
    log(f"{name}: {len(df):,} rows, prevalence {df.is_fraud.mean():.4%}")
    tr, va, te = time_split(df)
    gfeat, bad = train_graph(tr, extra_blacklist, account_created)
    log(f"graph: {len(gfeat):,} nodes, {len(bad)} known-bad accounts")
    F = build_feature_frame(df, receiver_graph=gfeat)
    # datasets without balances / devices / locations yield NaN features; serving always computes a number
    # (0 when the input is absent), and ECOD cannot take NaN -> same convention here, and say so
    extras = [c for c in df.columns if c.startswith("x_")]
    if (
        extras
    ):  # benchmark-only signals: improve the benchmark, make the bundle non-deployable
        F = pd.concat([F, df[extras].astype(float)], axis=1)
        log(f"benchmark extra features: {extras}")
    nan_cols = {c: int(v) for c, v in F.isna().sum().items() if v}
    if nan_cols:
        log(f"filled NaN with 0 in {len(nan_cols)} feature(s): {nan_cols}")
        F = F.fillna(0.0)
    y = df["is_fraud"].values
    itr, iva, ite = tr.index, va.index, te.index
    half = len(iva) // 2
    ical, istk = iva[:half], iva[half:]
    log(
        f"features built ({time.time() - t_start:.0f}s); split train={len(itr):,} cal={len(ical):,} "
        f"stack={len(istk):,} test={len(ite):,}"
    )

    xgb_params = (
        tune_xgb(F.loc[itr], y[itr], F.loc[ical], y[ical], optuna_trials)
        if optuna_trials
        else None
    )
    base = fit_base(F.loc[itr], y[itr], fast, xgb_params)
    raw = {
        k: predict_base_raw(base, F.loc[idx])
        for k, idx in (("cal", ical), ("stk", istk), ("te", ite))
    }
    cal: dict[str, Any] = {
        m: IsotonicRegression(out_of_bounds="clip", y_min=0, y_max=1).fit(
            raw["cal"][m], y[ical]
        )
        for m in ("xgb", "lgb", "cat")
    }
    cal["ecod"] = QuantileScaler(
        base["ecod"].decision_function(F.loc[itr].values[:200_000])
    )  # percentile, not P(fraud)
    calp = {k: {m: cal[m].predict(v[m]) for m in BASE_MODELS} for k, v in raw.items()}

    # agents
    A = agent_frames(df, F, gfeat)
    agent_models = {
        "behavioral": fit_lgb_small(
            A["behavioral"][itr], y[itr], BEHAVIORAL_COLUMNS, fast
        ),
        "context": fit_lgb_small(A["context"][itr], y[itr], CONTEXT_COLUMNS, fast),
        "network": fit_lgb_small(A["network"][itr], y[itr], NETWORK_COLUMNS, fast),
    }
    # same choice as serving: EMBED_MODEL_DIR (fine-tuned) -> stock bge-small -> hash
    emb: Any = make_embedder(os.environ.get("EMBED_MODEL_DIR") or None)
    if isinstance(emb, HashEmbedder):
        log(
            "WARNING: fastembed unavailable - RAG features use HashEmbedder (retrain in the Docker image for parity)"
        )
    log(f"embedder: {emb.model_id}")
    S = summaries(df, F)
    rag = RagFeaturizer(emb, S.loc[itr], y[itr], corpus_dir)
    R = np.array([rag.features(s) for s in S.loc[ical.append(istk).append(ite)]])
    R = pd.DataFrame(
        R, index=ical.append(istk).append(ite), columns=[*RAG_COLUMNS, "nc", "np"]
    )
    rag_model = fit_rag_model(
        R.loc[ical, RAG_COLUMNS].to_numpy(), y[ical]
    )  # arrays: serving passes lists
    log(f"RAG features: {len(rag._cache)} unique summaries embedded")

    def agent_scores(idx: pd.Index) -> dict[str, tuple[np.ndarray, np.ndarray]]:
        out = {
            a: (agent_models[a].predict(A[a][idx]), A[f"conf_{a}"][idx])
            for a in ("behavioral", "context", "network")
        }
        rr = R.loc[idx]
        out["rag"] = (
            rag_model.predict_proba(rr[RAG_COLUMNS].to_numpy())[:, 1],
            np.array(
                [
                    rag_confidence(int(c), int(p))
                    for c, p in zip(rr.nc, rr.np, strict=True)
                ]
            ),
        )
        return out

    def stack_inputs(k: str, idx: pd.Index) -> tuple[np.ndarray, np.ndarray]:
        b = calp[k]
        v1 = np.array(
            [
                stacker_v1_vector({m: b[m][i] for m in BASE_MODELS})
                for i in range(len(idx))
            ]
        )
        ag = agent_scores(idx)
        v2 = np.array(
            [
                stacker_v2_vector(
                    0.0,
                    {m: b[m][i] for m in BASE_MODELS},
                    {a: (ag[a][0][i], ag[a][1][i]) for a in AGENTS},
                )
                for i in range(len(idx))
            ]
        )
        return v1, v2

    v1_stk, v2_stk = stack_inputs("stk", istk)
    # class-weighted LR is not calibrated to the natural prevalence -> isotonic on top
    s1 = LogisticRegression(class_weight="balanced", max_iter=1000).fit(v1_stk, y[istk])
    s1_cal: Any = CalibratedLR(
        s1,
        IsotonicRegression(out_of_bounds="clip").fit(
            s1.predict_proba(v1_stk)[:, 1], y[istk]
        ),
    )

    # Gate: keep the learned stacker only if it beats the best single calibrated model on rows it was
    # NOT fit on (2-fold within the stack slice; the test split is never used for selection).
    from sklearn.metrics import average_precision_score

    h = len(istk) // 2
    ya, yb = y[istk][:h], y[istk][h:]
    gate = {"stacker_kept": True}
    if ya.sum() and yb.sum():
        lr_a = LogisticRegression(class_weight="balanced", max_iter=1000).fit(
            v1_stk[:h], ya
        )
        lr_b = LogisticRegression(class_weight="balanced", max_iter=1000).fit(
            v1_stk[h:], yb
        )
        stack_ap = (
            average_precision_score(yb, lr_a.predict_proba(v1_stk[h:])[:, 1])
            + average_precision_score(ya, lr_b.predict_proba(v1_stk[:h])[:, 1])
        ) / 2
        single = {
            m: average_precision_score(y[istk], v1_stk[:, i])
            for i, m in enumerate(BASE_MODELS)
        }
        best_m = max(single, key=single.__getitem__)
        gate = {
            "stacker_pr_auc_cv": round(stack_ap, 4),
            "best_single": best_m,
            "best_single_pr_auc": round(single[best_m], 4),
            "stacker_kept": stack_ap >= single[best_m] - 0.002,
        }
        if not gate["stacker_kept"]:
            s1_cal = PassThrough(BASE_MODELS.index(best_m), best_m)
    log(f"stacker v1 gate: {gate}")
    v2_stk[:, 0] = s1_cal.predict_proba(v1_stk)[
        :, 1
    ]  # serving feeds the CALIBRATED s1 into v2
    s2 = LogisticRegression(class_weight="balanced", max_iter=1000).fit(v2_stk, y[istk])
    s2_cal = CalibratedLR(
        s2,
        IsotonicRegression(out_of_bounds="clip").fit(
            s2.predict_proba(v2_stk)[:, 1], y[istk]
        ),
    )

    p_stk = s2_cal.predict_proba(v2_stk)[:, 1]
    thresholds = choose_thresholds(y[istk], p_stk, df.loc[istk, "amount"].values)
    log(f"thresholds by expected cost: {thresholds}")

    # ------------------------------------------------------------------ test report
    v1_te, v2_te = stack_inputs("te", ite)
    s1_te = s1_cal.predict_proba(v1_te)[:, 1]
    v2_te[:, 0] = s1_te
    final_te = s2_cal.predict_proba(v2_te)[:, 1]
    yt = y[ite]
    reports = {m: report(yt, calp["te"][m], name=m) for m in BASE_MODELS}
    reports["stacker_v1"] = report(yt, s1_te, name="stacker_v1")
    reports["final_stack"] = report(yt, final_te, name="final_stack")
    ag_te = agent_scores(ite)
    for a in AGENTS:
        reports[f"agent_{a}"] = report(yt, ag_te[a][0], name=f"agent_{a}")
    # network lift: GBDT without graph features vs with
    import xgboost as xgb

    nog = [c for c in F.columns if c not in GRAPH_FEATS]
    m_nog = xgb.XGBClassifier(
        n_estimators=200 if fast else 600,
        max_depth=6,
        learning_rate=0.08,
        tree_method="hist",
        scale_pos_weight=float((y[itr] == 0).sum() / max((y[itr] == 1).sum(), 1)),
    )
    m_nog.fit(F.loc[itr, nog], y[itr])
    reports["no_graph_baseline"] = report(
        yt, m_nog.predict_proba(F.loc[ite, nog])[:, 1], name="no_graph_baseline"
    )
    lift = {
        "pr_auc_no_graph": reports["no_graph_baseline"].get("pr_auc"),
        "pr_auc_gbdt_only": reports["xgb"].get("pr_auc"),
        "pr_auc_full_stack": reports["final_stack"].get("pr_auc"),
    }

    # ------------------------------------------------------------------ save bundle
    version = f"{datetime.now(UTC):%Y%m%d-%H%M}-{name}"
    out = out_root / version
    out.mkdir(parents=True, exist_ok=True)
    base["xgb"].save_model(str(out / MANIFEST_FILES["xgb"]))
    base["lgb"].save_model(str(out / MANIFEST_FILES["lgb"]))
    base["cat"].save_model(str(out / MANIFEST_FILES["cat"]))
    joblib.dump(base["ecod"], out / MANIFEST_FILES["ecod"])
    joblib.dump(cal, out / MANIFEST_FILES["calibrators"])
    joblib.dump(s1_cal, out / MANIFEST_FILES["stacker_v1"])
    joblib.dump(s2_cal, out / MANIFEST_FILES["stacker_v2"])
    for a in ("behavioral", "context", "network"):
        agent_models[a].save_model(str(out / MANIFEST_FILES[a]))
    joblib.dump(rag_model, out / MANIFEST_FILES["rag"])
    # drift reference + promotion holdout (labels kept; drift code drops is_fraud)
    F.loc[ite].assign(is_fraud=y[ite]).sample(
        min(5000, len(ite)), random_state=7
    ).to_parquet(out / "reference_features.parquet")
    metrics = {
        "dataset": name,
        "test": reports,
        "network_lift": lift,
        "stacker_gate": gate,
        "target_recall85_at_p80": meets_target(reports["final_stack"]),
        "train_seconds": round(time.time() - t_start),
        "rows": len(df),
        "embedder": emb.model_id,
        "disclaimer": "time-based held-out split; synthetic datasets do not establish real-world accuracy",
    }
    manifest = {
        "version": version,
        "dataset": name,
        "feature_columns": list(F.columns),
        # bundles trained with benchmark-only x_ features cannot be served (the API computes FEATURE_COLUMNS)
        "deployable": list(F.columns) == FEATURE_COLUMNS,
        "files": MANIFEST_FILES,
        "embed_model": emb.model_id,
        "libs": model_lib_versions(),  # must match the API image (ml/requirements-models.lock)
        "thresholds": {
            k: v for k, v in thresholds.items() if k in ("approve_below", "review_at")
        },
        "metrics": {
            "pr_auc": reports["final_stack"].get("pr_auc"),
            "roc_auc": reports["final_stack"].get("roc_auc"),
            "recall_at_p80": reports["final_stack"].get("recall_at_p80"),
        },
        "created_at": datetime.now(UTC).isoformat(),
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2))
    (out / "report.json").write_text(
        json.dumps({**metrics, "thresholds": thresholds}, indent=2, default=str)
    )
    (out / "graph_meta.json").write_text(json.dumps({"known_bad": sorted(bad)[:5000]}))
    log(
        f"{name}: final stack PR-AUC={reports['final_stack'].get('pr_auc')} ROC-AUC={reports['final_stack'].get('roc_auc')} "
        f"recall@P80={reports['final_stack'].get('recall_at_p80')} -> {out}"
    )
    _mlflow_log(name, metrics, out)
    return {
        "version": version,
        "path": str(out),
        "metrics": metrics,
        "manifest": manifest,
    }


def _mlflow_log(name: str, metrics: dict, out: Path) -> None:
    try:
        import mlflow
    except ImportError:
        return
    mlflow.set_experiment("sentinelai")
    with mlflow.start_run(run_name=name):
        for k, r in metrics["test"].items():
            for m in ("pr_auc", "roc_auc", "recall_at_p80", "recall_at_1pct_fpr", "f1"):
                if isinstance(r.get(m), int | float):
                    mlflow.log_metric(f"{k}.{m}", r[m])
        mlflow.log_artifacts(str(out))


# ============================================================================ publish / register
def publish_to_hub(path: str, version: str) -> str | None:
    repo, token = os.environ.get("HF_MODEL_REPO"), os.environ.get("HF_TOKEN")
    if not (repo and token):
        log("HF_MODEL_REPO/HF_TOKEN not set - skipping Hub upload")
        return None
    from huggingface_hub import HfApi

    api = HfApi(token=token)
    api.create_repo(repo, private=True, exist_ok=True)
    info = api.upload_folder(
        folder_path=path,
        repo_id=repo,
        path_in_repo=version,
        commit_message=f"model {version}",
    )
    log(f"uploaded to hf://{repo}/{version}")
    return getattr(info, "oid", None) or "main"


def register(version: str, metrics: dict, revision: str | None, promote: bool) -> None:
    if not (os.environ.get("DATABASE_DIRECT_URL") or os.environ.get("NEON_DIRECT_URL")):
        log("no DB url - skipping model_registry insert")
        return
    import asyncio

    from sqlalchemy import select, update

    from app.adapters.db import SqlDatabase
    from app.config import get_settings
    from app.db.models import ModelRegistry

    async def go() -> None:
        db = SqlDatabase.postgres(
            get_settings().database_direct_url or "",
            pool_size=1,
            max_overflow=0,
            timeout_s=30,
        )

        async def q(s: Any) -> None:
            has_prod = (
                await s.execute(
                    select(ModelRegistry).where(
                        ModelRegistry.name == "sentinel",
                        ModelRegistry.stage == "production",
                    )
                )
            ).first()
            stage = "production" if (promote or not has_prod) else "staging"
            if stage == "production":
                await s.execute(
                    update(ModelRegistry)
                    .where(
                        ModelRegistry.name == "sentinel",
                        ModelRegistry.stage == "production",
                    )
                    .values(stage="archived")
                )
            s.add(
                ModelRegistry(
                    name="sentinel",
                    version=version,
                    hf_repo=os.environ.get("HF_MODEL_REPO"),
                    hf_revision=revision,
                    metrics=metrics,
                    stage=stage,
                    promoted_at=datetime.now(UTC) if stage == "production" else None,
                )
            )

        await db.run(q, timeout_s=30)
        await db.close()

    asyncio.run(go())
    log(f"registered {version} in model_registry")


def golden_gate(bundle: Path, corpus: Path) -> bool:
    """Score the new serving bundle on the frozen golden set (through the serving code). Never crashes training."""
    try:
        from ml.golden.eval_golden import evaluate, print_report

        r = evaluate(
            bundle, Path(__file__).resolve().parents[1] / "data" / "golden", corpus
        )
        (bundle / "golden_report.json").write_text(json.dumps(r, indent=2, default=str))
        print_report(r)
        return bool(r["passed"])
    except Exception as e:  # noqa: BLE001
        log(f"golden evaluation failed: {type(e).__name__}: {e}")
        return False


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--dataset", default="synth_upi", help=f"one of {list(LOADERS)} or 'all'"
    )
    ap.add_argument(
        "--data-root", default=os.environ.get("DATA_ROOT", "data/processed")
    )
    ap.add_argument(
        "--out", default=os.environ.get("ARTIFACTS_DIR", "artifacts") + "/models"
    )
    ap.add_argument("--max-rows", type=int, default=None)
    ap.add_argument("--fast", action="store_true")
    ap.add_argument("--optuna-trials", type=int, default=0)
    ap.add_argument(
        "--deploy", default="synth_upi", help="dataset whose bundle becomes CURRENT"
    )
    ap.add_argument(
        "--publish",
        action="store_true",
        help="upload to HF Hub + register in model_registry",
    )
    ap.add_argument("--promote", action="store_true")
    ap.add_argument(
        "--no-golden", action="store_true", help="skip the golden benchmark gate"
    )
    ap.add_argument(
        "--allow-golden-fail",
        action="store_true",
        help="move CURRENT even if the golden benchmark fails",
    )
    ap.add_argument("--corpus", default=str(Path(__file__).parent / "corpus"))
    a = ap.parse_args()

    names = list(LOADERS) if a.dataset == "all" else a.dataset.split(",")
    out_root = Path(a.out)
    results: dict[str, Any] = {}
    for n in names:
        try:
            df = LOADERS[n](a.data_root, a.max_rows)
        except (FileNotFoundError, ValueError) as e:
            log(f"skip {n}: {e}")
            continue
        extra, created = None, None
        if n == "synth_upi":
            meta_file = Path(a.data_root) / "synth_upi_meta.json"
            if meta_file.exists():
                meta = json.loads(meta_file.read_text())
            else:  # loader generated the default dataset in-process: regenerate the same metadata
                from ml.data.synth_upi import generate

                _, meta = generate()
            extra, created = set(meta["blacklist"]), meta["created"]
        results[n] = train_dataset(
            n,
            df,
            out_root,
            fast=a.fast,
            optuna_trials=a.optuna_trials,
            corpus_dir=Path(a.corpus),
            extra_blacklist=extra,
            account_created=created,
        )
    if not results:
        sys.exit("no dataset trained")
    sfile = out_root / "summary.json"
    summary = (
        json.loads(sfile.read_text()) if sfile.exists() else {}
    )  # one run per dataset: MERGE, never overwrite
    summary |= {
        n: {
            "version": r["version"],
            **{
                k: r["metrics"]["test"]["final_stack"].get(k)
                for k in ("pr_auc", "roc_auc", "recall_at_p80", "minority_f1")
            },
            "meets_85_at_80": r["metrics"]["target_recall85_at_p80"],
        }
        for n, r in results.items()
    }
    sfile.write_text(json.dumps(summary, indent=2))
    print(json.dumps(summary, indent=2))
    # CURRENT only moves to the --deploy dataset; a benchmark run (e.g. paysim) never replaces the serving
    # bundle. With no CURRENT yet, the first bundle is used so the API has something to load.
    cur = out_root / "CURRENT"
    dep = results.get(a.deploy)
    if dep is None and not cur.exists():
        dep = next(iter(results.values()))
    if dep is not None and a.deploy in results and not a.no_golden:
        gate = golden_gate(Path(dep["path"]), Path(a.corpus))
        if not gate and cur.exists() and not a.allow_golden_fail:
            log(
                f"CURRENT unchanged ({cur.read_text().strip()}): {dep['version']} FAILED the golden benchmark"
            )
            dep = None
    if dep is not None:
        cur.write_text(dep["version"])
        log(f"CURRENT -> {dep['version']}")
    else:
        log(
            f"CURRENT unchanged ({cur.read_text().strip()}); {a.deploy} was not trained in this run"
        )
    if a.publish and dep is not None:
        rev = publish_to_hub(dep["path"], dep["version"])
        register(dep["version"], dep["metrics"], rev, a.promote)


if __name__ == "__main__":
    main()
