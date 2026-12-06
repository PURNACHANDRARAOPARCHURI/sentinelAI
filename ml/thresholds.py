"""Choose APPROVE / STEP_UP / REVIEW thresholds by expected cost (Rs.), not by accuracy.

cost(APPROVE) = p * amount * loss_fraction
cost(STEP_UP) = stepup_cost + p * amount * loss_fraction * otp_leak      (OTP stops most, not all, fraud)
cost(REVIEW)  = review_cost                                               (+ customer friction on legit)
Grid-search (lo, hi) on the validation split to minimise the realised total cost.
"""

from __future__ import annotations

from typing import Any

import numpy as np

from app.scoring.decision import DEFAULT_SETTINGS


def realised_cost(
    y: np.ndarray,
    p: np.ndarray,
    amount: np.ndarray,
    lo: float,
    hi: float,
    s: dict[str, Any],
    otp_leak: float = 0.3,
) -> float:
    loss = amount * float(s["fraud_loss_fraction"])
    approve, review = p < lo, p >= hi
    stepup = ~approve & ~review
    c = np.where(approve, y * loss, 0.0)
    c += np.where(stepup, float(s["cost_stepup_inr"]) + y * loss * otp_leak, 0.0)
    c += np.where(review, float(s["cost_review_inr"]), 0.0)
    return float(c.sum())


def choose_thresholds(
    y: np.ndarray,
    p: np.ndarray,
    amount: np.ndarray,
    settings: dict[str, Any] | None = None,
    max_review_rate: float = 0.03,
) -> dict[str, float]:
    s = {**DEFAULT_SETTINGS, **(settings or {})}
    grid = np.round(np.arange(0.05, 0.96, 0.01), 2)
    best: tuple[float, float, float, float] | None = None
    for lo in grid:
        for hi in grid[grid > lo + 0.05]:
            if (p >= hi).mean() > max_review_rate:  # analyst capacity constraint
                continue
            c = realised_cost(y, p, amount, lo, hi, s)
            # ties are common with near-binary calibrated scores: prefer the pair closest to 0.3 / 0.7
            # (minimal customer friction / analyst load for the same expected loss)
            tie_break = abs(lo - 0.3) + abs(hi - 0.7)
            if best is None or c < best[0] - 1e-6 or (abs(c - best[0]) <= 1e-6 and tie_break < best[3]):
                best = (c, float(lo), float(hi), tie_break)
    if best is None:
        return {
            "approve_below": 0.3,
            "review_at": 0.7,
            "expected_cost_inr": float("nan"),
        }
    baseline = realised_cost(y, p, amount, 0.3, 0.7, s)
    return {
        "approve_below": best[1],
        "review_at": best[2],
        "expected_cost_inr": round(best[0], 2),
        "baseline_cost_inr_0.3_0.7": round(baseline, 2),
    }
