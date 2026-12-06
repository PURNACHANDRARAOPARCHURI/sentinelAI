"""Model bundle: loads trained artifacts (local dir or HF Hub snapshot) or falls back to a
transparent heuristic so the system works before the first training run.

Artifact dir layout (written by ml/train_all.py):
    artifacts/models/<version>/manifest.json + files in contracts.MANIFEST_FILES
    artifacts/models/CURRENT   -> text file containing the production version
"""

from __future__ import annotations

import json
import math
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np
import structlog

from app.features.features import (
    BEHAVIORAL_COLUMNS,
    CONTEXT_COLUMNS,
    FEATURE_COLUMNS,
    FEATURE_LABELS,
    NETWORK_COLUMNS,
)
from app.scoring.contracts import (
    MANIFEST_FILES,
    RAG_COLUMNS,
    stacker_v1_vector,
    stacker_v2_vector,
)

log = structlog.get_logger()


def sigmoid(x: float) -> float:
    return 1.0 / (1.0 + math.exp(-max(min(x, 30.0), -30.0)))


@dataclass
class BaseScores:
    scores: dict[str, float]  # xgb, lgb, cat, ecod in [0,1]
    shap_top: list[dict[str, Any]]  # [{feature, label, value, contribution}]


class ModelBundle(ABC):
    """Port for all scoring models. Implementations: HeuristicBundle, TrainedBundle."""

    version: str
    heuristic: bool
    thresholds: dict[str, float]

    @abstractmethod
    def base(self, feats: dict[str, float]) -> BaseScores: ...
    @abstractmethod
    def stack_v1(self, base: dict[str, float]) -> float: ...
    @abstractmethod
    def stack_v2(
        self, s1: float, base: dict[str, float], agents: dict[str, tuple[float, float]]
    ) -> float: ...
    @abstractmethod
    def behavioral(self, vec: list[float]) -> float: ...
    @abstractmethod
    def context(self, vec: list[float]) -> float: ...
    @abstractmethod
    def network(self, vec: list[float]) -> float: ...
    @abstractmethod
    def rag(self, vec: list[float]) -> float: ...


# ====================================================================== heuristic
_H_WEIGHTS: dict[str, tuple[float, float, float]] = {
    # feature: (weight, clip_lo, clip_hi) applied to the (possibly transformed) value
    "amount_zscore": (0.45, 0.0, 8.0),
    "new_receiver_big": (1.1, 0.0, 1.0),
    "new_device": (0.9, 0.0, 1.0),
    "new_location": (0.6, 0.0, 1.0),
    "is_night": (0.7, 0.0, 1.0),
    "burst_1h": (0.35, 0.0, 6.0),
    "drain_ratio": (2.4, 0.0, 1.0),
    "recv_mule_score": (3.2, 0.0, 1.0),
    "near_blacklist": (1.6, 0.0, 1.0),
    "orig_balance_error": (1.2, 0.0, 1.0),
    "new_account": (0.8, 0.0, 1.0),
}
_H_LABEL = {
    "new_receiver_big": "new_receiver",
    "burst_1h": "sender_txn_count_1h",
    "drain_ratio": "amount_to_balance_ratio",
    "near_blacklist": "recv_hops_to_blacklist",
    "new_account": "sender_account_age_days",
}


class HeuristicBundle(ModelBundle):
    """Hand-weighted logistic model with exact additive attributions. Clearly marked as heuristic."""

    version = "heuristic-0"
    heuristic = True

    def __init__(self) -> None:
        self.thresholds = {"approve_below": 0.3, "review_at": 0.7}

    def _terms(self, f: dict[str, float]) -> dict[str, float]:
        x = {
            "amount_zscore": f.get("amount_zscore", 0.0),
            "new_receiver_big": f.get("new_receiver", 0.0) * (1.0 if f.get("amount", 0) > 20_000 else 0.3),
            "new_device": f.get("new_device", 0.0),
            "new_location": f.get("new_location", 0.0),
            "is_night": f.get("is_night", 0.0),
            "burst_1h": f.get("sender_txn_count_1h", 0.0) - 2,
            "drain_ratio": (f.get("amount_to_balance_ratio", 0.0) - 0.8) * 5,
            "recv_mule_score": f.get("recv_mule_score", 0.0),
            "near_blacklist": 1.0
            if f.get("recv_hops_to_blacklist", 99) <= 1
            else (0.5 if f.get("recv_hops_to_blacklist", 99) == 2 else 0.0),
            "orig_balance_error": 1.0 if abs(f.get("orig_balance_error", 0.0)) > 1 else 0.0,
            "new_account": 1.0 if f.get("sender_account_age_days", 99) < 3 else 0.0,
        }
        return {k: w * min(max(x[k], lo), hi) for k, (w, lo, hi) in _H_WEIGHTS.items()}

    def base(self, feats: dict[str, float]) -> BaseScores:
        terms = self._terms(feats)
        logit = -4.0 + sum(terms.values())
        p = sigmoid(logit)
        anomaly = sigmoid(0.6 * abs(feats.get("amount_zscore", 0.0)) + 1.5 * feats.get("new_device", 0) - 3.0)
        scores = {"xgb": p, "lgb": sigmoid(logit - 0.1), "cat": sigmoid(logit + 0.1), "ecod": anomaly}
        top = sorted(terms.items(), key=lambda kv: -abs(kv[1]))[:3]
        shap = [
            {
                "feature": _H_LABEL.get(k, k),
                "label": FEATURE_LABELS.get(_H_LABEL.get(k, k), k),
                "value": round(feats.get(_H_LABEL.get(k, k), 0.0), 3),
                "contribution": round(v, 4),
            }
            for k, v in top
            if v != 0
        ]
        return BaseScores(scores, shap)

    def stack_v1(self, base: dict[str, float]) -> float:
        return 0.8 * (base["xgb"] + base["lgb"] + base["cat"]) / 3 + 0.2 * base["ecod"]

    def stack_v2(self, s1: float, base: dict[str, float], agents: dict[str, tuple[float, float]]) -> float:
        v = stacker_v2_vector(s1, base, agents)
        sig = v[5:9]
        logit = (
            math.log(max(s1, 1e-4) / max(1 - s1, 1e-4))
            + 2.2 * sig[0]
            + 1.8 * sig[1]
            + 2.0 * sig[2]
            + 3.4 * sig[3]
        )
        return sigmoid(logit)

    def behavioral(self, vec: list[float]) -> float:
        d = dict(zip(BEHAVIORAL_COLUMNS, vec, strict=True))
        return sigmoid(
            -2.5
            + 0.5 * min(max(d["amount_zscore"], 0), 6)
            + 0.3 * min(max(d["sender_txn_count_1h"] - 2, 0), 6)
            + 0.9 * d["new_device"]
            + 0.6 * d["new_receiver"]
            + 0.6 * d["is_night"]
            + 1.5 * min(max((d["amount_to_balance_ratio"] - 0.8) * 5, 0), 1)
        )

    def context(self, vec: list[float]) -> float:
        d = dict(zip(CONTEXT_COLUMNS, vec, strict=True))
        return sigmoid(
            -2.8
            + min(d["distance_km"] / 800, 2.0)
            + 0.7 * d["is_night"]
            + 0.6 * d["new_location"]
            + 0.8
            * (d["type_CASH_OUT"] + d["type_TRANSFER"])
            * (1 if d["amount_to_balance_ratio"] > 0.9 else 0)
            + 0.5 * (1 if d["sender_account_age_days"] < 3 else 0)
        )

    def network(self, vec: list[float]) -> float:
        d = dict(zip(NETWORK_COLUMNS, vec, strict=True))
        hops = d["r_hops_to_blacklist"]
        return sigmoid(
            -3.0
            + 2.0 * min(d["r_fan_in_ratio"], 1.0)
            + 1.8 * min(d["r_pass_through_ratio"], 1.0)
            + (2.2 if hops <= 1 else 1.0 if hops == 2 else 0.0)
            + 0.8 * min(d["r_cycle_count_3"], 3)
            + 2.0 * d["r_gnn_score"]
            + 0.15 * min(d["r_unique_counterparties_24h"], 20) / 2
        )

    def rag(self, vec: list[float]) -> float:
        d = dict(zip(RAG_COLUMNS, list(vec) + [0.0] * (len(RAG_COLUMNS) - len(vec)), strict=True))
        return sigmoid(
            -0.8
            + 5.0 * (d["max_sim_fraud"] - d["max_sim_legit"])
            + 0.35 * d["red_flag_hits"]
            + 1.5 * (d["knn5_fraud_frac"] - 0.5)
        )


# ====================================================================== trained
class TrainedBundle(ModelBundle):
    heuristic = False

    def __init__(self, path: Path) -> None:
        import joblib
        import lightgbm as lgb
        import xgboost as xgb
        from catboost import CatBoostClassifier

        man = json.loads((path / "manifest.json").read_text())
        files = {**MANIFEST_FILES, **man.get("files", {})}
        self.version = man["version"]
        self.embed_model: str | None = man.get("embed_model")  # embedder the RAG model was trained with
        _check_lib_versions(self.version, man.get("libs") or {})
        self.thresholds = man.get("thresholds", {"approve_below": 0.3, "review_at": 0.7})
        self.columns: list[str] = man.get("feature_columns", FEATURE_COLUMNS)
        if self.columns != FEATURE_COLUMNS:
            raise ValueError("feature contract mismatch: retrain with the current features.py")
        self._xgb_mod = xgb
        self.xgb = xgb.Booster()
        self.xgb.load_model(str(path / files["xgb"]))
        self.lgb = lgb.Booster(model_file=str(path / files["lgb"]))
        self.cat = CatBoostClassifier()
        self.cat.load_model(str(path / files["cat"]))
        self.ecod = joblib.load(path / files["ecod"])
        self.cal: dict[str, Any] = joblib.load(path / files["calibrators"])
        self.s1 = joblib.load(path / files["stacker_v1"])
        self.s2 = joblib.load(path / files["stacker_v2"])

        def _opt_lgb(key: str) -> Any:
            p = path / files[key]
            return lgb.Booster(model_file=str(p)) if p.exists() else None

        self.m_beh, self.m_ctx, self.m_net = _opt_lgb("behavioral"), _opt_lgb("context"), _opt_lgb("network")
        rp = path / files["rag"]
        self.m_rag = joblib.load(rp) if rp.exists() else None
        self._fallback = HeuristicBundle()
        self._warm_up()

    def _warm_up(self) -> None:
        """First predict() of LightGBM/CatBoost/XGBoost is slow (lazy init) - pay it at load, not per request."""
        zero = {c: 0.0 for c in self.columns}
        for _ in range(3):
            b = self.base(zero)
            s1 = self.stack_v1(b.scores)
            self.stack_v2(s1, b.scores, {})
        self.behavioral([0.0] * len(BEHAVIORAL_COLUMNS))
        self.context([0.0] * len(CONTEXT_COLUMNS))
        self.network([0.0] * len(NETWORK_COLUMNS))

    def _cal(self, name: str, raw: float) -> float:
        c = self.cal.get(name)
        return float(np.clip(c.predict([raw])[0], 0, 1)) if c is not None else float(raw)

    def base(self, feats: dict[str, float]) -> BaseScores:
        x = np.asarray([[feats.get(c, 0.0) for c in self.columns]], dtype=np.float32)
        dm = self._xgb_mod.DMatrix(x, feature_names=self.columns)
        raw = {
            "xgb": float(self.xgb.predict(dm)[0]),
            "lgb": float(self.lgb.predict(x)[0]),
            "cat": float(self.cat.predict_proba(x)[0, 1]),
            "ecod": float(self.ecod.decision_function(x)[0]),
        }
        scores = {k: self._cal(k, v) for k, v in raw.items()}
        contribs = self.xgb.predict(dm, pred_contribs=True)[0][:-1]  # last column = bias
        order = np.argsort(-np.abs(contribs))[:3]
        shap = [
            {
                "feature": self.columns[i],
                "label": FEATURE_LABELS.get(self.columns[i], self.columns[i]),
                "value": round(float(x[0, i]), 3),
                "contribution": round(float(contribs[i]), 4),
            }
            for i in order
        ]
        return BaseScores(scores, shap)

    def stack_v1(self, base: dict[str, float]) -> float:
        return float(self.s1.predict_proba([stacker_v1_vector(base)])[0, 1])

    def stack_v2(self, s1: float, base: dict[str, float], agents: dict[str, tuple[float, float]]) -> float:
        return float(self.s2.predict_proba([stacker_v2_vector(s1, base, agents)])[0, 1])

    def behavioral(self, vec: list[float]) -> float:
        return (
            float(self.m_beh.predict([_fit(vec, self.m_beh)])[0])
            if self.m_beh
            else self._fallback.behavioral(vec)
        )

    def context(self, vec: list[float]) -> float:
        return (
            float(self.m_ctx.predict([_fit(vec, self.m_ctx)])[0])
            if self.m_ctx
            else self._fallback.context(vec)
        )

    def network(self, vec: list[float]) -> float:
        return (
            float(self.m_net.predict([_fit(vec, self.m_net)])[0])
            if self.m_net
            else self._fallback.network(vec)
        )

    def rag(self, vec: list[float]) -> float:
        if not self.m_rag:
            return self._fallback.rag(vec)
        x = list(vec)[: int(getattr(self.m_rag, "n_features_in_", len(vec)))]  # v1 models: first 3 columns
        names = getattr(self.m_rag, "feature_names_in_", None)
        if names is not None:  # bundles trained on a DataFrame expect the same column names
            import pandas as pd

            return float(self.m_rag.predict_proba(pd.DataFrame([x], columns=names))[0, 1])
        return float(self.m_rag.predict_proba([x])[0, 1])


def _fit(vec: list[float], booster: Any) -> list[float]:
    """Agent feature lists only ever grow by APPENDING columns, so a model trained on an older list scores the
    prefix it knows (keeps the serving bundle working until the next retrain)."""
    try:
        n = int(booster.num_feature())
    except Exception:  # noqa: BLE001
        return vec
    return vec[:n]


# ====================================================================== loading
_bundle: ModelBundle | None = None


def _check_lib_versions(version: str, trained: dict[str, str]) -> None:
    """Saved models are only guaranteed to load/score identically with the library versions that wrote
    them (ml/requirements-models.lock). Warn loudly on drift instead of failing silently later."""
    import importlib

    diff = {}
    for mod, v in trained.items():
        try:
            have = str(importlib.import_module(mod).__version__)
        except Exception:  # noqa: BLE001
            have = "missing"
        if have != v:
            diff[mod] = {"trained": v, "serving": have}
    if diff:
        log.warning("bundle_lib_version_mismatch", version=version, libs=diff)


def models_root(artifacts_dir: str) -> Path:
    return Path(artifacts_dir) / "models"


def load_bundle(artifacts_dir: str, version: str | None = None) -> ModelBundle:
    root = models_root(artifacts_dir)
    if version is None and (root / "CURRENT").exists():
        version = (root / "CURRENT").read_text().strip()
    if version and (root / version / "manifest.json").exists():
        try:
            b = TrainedBundle(root / version)
            log.info("model_bundle_loaded", version=b.version)
            return b
        except Exception as e:  # noqa: BLE001 - fall back, never crash the API
            log.error("model_bundle_load_failed", version=version, error=str(e))
    log.warning("using_heuristic_bundle", reason="no trained artifacts found; run `make train`")
    return HeuristicBundle()


def fetch_from_hub(
    repo: str, revision: str, version: str, artifacts_dir: str, token: str | None
) -> Path | None:
    """Download a model version from the private HF Hub repo (folder = version)."""
    try:
        from huggingface_hub import snapshot_download

        local = models_root(artifacts_dir)
        snapshot_download(
            repo_id=repo,
            revision=revision,
            allow_patterns=[f"{version}/*"],
            local_dir=str(local),
            token=token,
        )
        return local / version
    except Exception as e:  # noqa: BLE001
        log.warning("hf_download_failed", repo=repo, error=str(e))
        return None


def get_bundle() -> ModelBundle:
    global _bundle
    if _bundle is None:
        from app.config import get_settings

        _bundle = load_bundle(get_settings().artifacts_dir)
    return _bundle


def set_bundle(b: ModelBundle) -> None:
    global _bundle
    _bundle = b
