"""Metrics on time-based held-out sets. Never plain accuracy."""

from __future__ import annotations

from typing import Any

import numpy as np
from sklearn.metrics import (
    average_precision_score,
    confusion_matrix,
    f1_score,
    precision_recall_curve,
    precision_score,
    recall_score,
    roc_auc_score,
    roc_curve,
)


def recall_at_precision(y: np.ndarray, p: np.ndarray, min_precision: float = 0.80) -> tuple[float, float]:
    """Best recall achievable with precision >= min_precision, and the threshold that gives it."""
    prec, rec, thr = precision_recall_curve(y, p)
    ok = np.where(prec[:-1] >= min_precision)[0]
    if len(ok) == 0:
        return 0.0, 1.0
    i = ok[np.argmax(rec[:-1][ok])]
    return float(rec[i]), float(thr[i])


def recall_at_fpr(y: np.ndarray, p: np.ndarray, fpr_target: float = 0.01) -> float:
    fpr, tpr, _ = roc_curve(y, p)
    return float(np.interp(fpr_target, fpr, tpr))


def report(y: np.ndarray, p: np.ndarray, threshold: float | None = None, name: str = "") -> dict[str, Any]:
    y = np.asarray(y).astype(int)
    p = np.asarray(p, dtype=float)
    if y.sum() == 0 or y.sum() == len(y):
        return {"name": name, "error": "single-class split"}
    r80, t80 = recall_at_precision(y, p, 0.80)
    thr = t80 if threshold is None else threshold
    yhat = (p >= thr).astype(int)
    tn, fp, fn, tp = confusion_matrix(y, yhat, labels=[0, 1]).ravel()
    return {
        "name": name,
        "n": int(len(y)),
        "positives": int(y.sum()),
        "prevalence": round(float(y.mean()), 5),
        "roc_auc": round(float(roc_auc_score(y, p)), 4),
        "pr_auc": round(float(average_precision_score(y, p)), 4),
        "recall_at_p80": round(r80, 4),
        "threshold_at_p80": round(t80, 5),
        "recall_at_1pct_fpr": round(recall_at_fpr(y, p, 0.01), 4),
        "threshold": round(float(thr), 5),
        "precision": round(float(precision_score(y, yhat, zero_division=0)), 4),
        "recall": round(float(recall_score(y, yhat, zero_division=0)), 4),
        "f1": round(float(f1_score(y, yhat, zero_division=0)), 4),
        "minority_f1": round(float(f1_score(y, yhat, pos_label=1, zero_division=0)), 4),
        "confusion_matrix": {
            "tn": int(tn),
            "fp": int(fp),
            "fn": int(fn),
            "tp": int(tp),
        },
    }


def meets_target(rep: dict[str, Any], min_recall: float = 0.85) -> bool:
    """Acceptance target for PaySim / Sparkov: recall >= 85% at precision >= 80%."""
    return rep.get("recall_at_p80", 0.0) >= min_recall


def time_split(
    df: Any, ts_col: str = "ts", frac_train: float = 0.6, frac_valid: float = 0.2
) -> tuple[Any, Any, Any]:
    """Chronological split: train | valid (calibration + stackers + thresholds) | test (held out, later in time)."""
    df = df.sort_values(ts_col, kind="stable")
    n = len(df)
    a, b = int(n * frac_train), int(n * (frac_train + frac_valid))
    return df.iloc[:a], df.iloc[a:b], df.iloc[b:]
