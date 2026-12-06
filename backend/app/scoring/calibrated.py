"""Picklable calibrated stacker (lives in the serving package so artifacts unpickle without ml/)."""

from __future__ import annotations

from typing import Any

import numpy as np


class FastECOD:
    """ECOD (Li et al., 2022, 'Empirical Cumulative Distribution-based Outlier Detection') with the
    per-feature ECDFs precomputed, so scoring one transaction is O(d log n) instead of PyOD's
    O(n*d) recomputation over the training matrix (~1 s per call at n=200k).

    Same aggregation as PyOD's reference implementation:
        U_l = -log F(x),  U_r = -log F(-x)  (left / right tail ECDFs per feature)
        U_skew = U_l if skew<0, U_r if skew>0, U_l+U_r if skew==0
        score  = sum_j max(U_l_j, U_r_j, U_skew_j)
    """

    def __init__(self, X: Any) -> None:
        X = np.asarray(X, dtype=float)
        self.n = X.shape[0]
        self.sorted = np.sort(X, axis=0)
        mu, sd = X.mean(0), X.std(0) + 1e-12
        self.skew_sign = np.sign((((X - mu) / sd) ** 3).mean(0))

    def decision_function(self, X: Any) -> np.ndarray:
        X = np.atleast_2d(np.asarray(X, dtype=float))
        d = X.shape[1]
        out = np.empty(X.shape[0])
        for i, row in enumerate(X):
            le = np.array([np.searchsorted(self.sorted[:, j], row[j], side="right") for j in range(d)])
            ge = self.n - np.array(
                [np.searchsorted(self.sorted[:, j], row[j], side="left") for j in range(d)]
            )
            ul = -np.log(np.clip(le / self.n, 1 / self.n, 1))  # P(X <= x)
            ur = -np.log(np.clip(ge / self.n, 1 / self.n, 1))  # P(X >= x)
            us = np.where(self.skew_sign < 0, ul, np.where(self.skew_sign > 0, ur, ul + ur))
            out[i] = np.maximum(np.maximum(ul, ur), us).sum()
        return out


class QuantileScaler:
    """Maps an unsupervised anomaly score (ECOD) to its percentile in the training distribution.
    0-1 meaning 'how unusual', NOT a fraud probability (the stacker learns how much it matters)."""

    def __init__(self, scores: Any, n_quantiles: int = 1001) -> None:
        qs = np.linspace(0, 1, n_quantiles)
        self.knots = np.quantile(np.asarray(scores, dtype=float), qs)
        self.qs = qs

    def predict(self, x: Any) -> np.ndarray:
        return np.interp(np.asarray(x, dtype=float), self.knots, self.qs)


class PassThrough:
    """Stacker stand-in that forwards one input column (used when the learned stacker does not beat
    the best single calibrated model on held-out data)."""

    def __init__(self, column: int, name: str) -> None:
        self.column, self.name = column, name

    def predict_proba(self, X: Any) -> np.ndarray:
        p = np.clip(np.asarray(X, dtype=float)[:, self.column], 0, 1)
        return np.column_stack([1 - p, p])


class CalibratedLR:
    """LogisticRegression (class-weighted) + isotonic recalibration to the natural prevalence."""

    def __init__(self, lr: Any, iso: Any) -> None:
        self.lr, self.iso = lr, iso

    def predict_proba(self, X: Any) -> np.ndarray:
        p = np.clip(self.iso.predict(self.lr.predict_proba(X)[:, 1]), 0, 1)
        return np.column_stack([1 - p, p])
