"""Decision engine (step 10). Thresholds live in settings (chosen offline by expected cost)."""

from __future__ import annotations

from typing import Any

DEFAULT_SETTINGS: dict[str, Any] = {
    "approve_below": 0.30,
    "review_at": 0.70,
    # expected-cost inputs used by ml/thresholds.py to choose the two thresholds
    "cost_review_inr": 150.0,  # analyst minutes
    "cost_stepup_inr": 5.0,  # OTP friction
    "fraud_loss_fraction": 1.0,  # share of amount lost on a missed fraud
    "reranker_enabled": False,
    "llm_enabled": True,
}


def decide(score: float, settings: dict[str, Any], rule_action: str = "APPROVE") -> str:
    lo = float(settings.get("approve_below", 0.3))
    hi = float(settings.get("review_at", 0.7))
    d = "APPROVE" if score < lo else ("REVIEW" if score >= hi else "STEP_UP")
    rank = {"APPROVE": 0, "STEP_UP": 1, "REVIEW": 2}
    return d if rank[d] >= rank[rule_action] else rule_action


def initial_status(decision: str) -> str:
    return {"APPROVE": "PENDING_EXECUTION", "STEP_UP": "AWAITING_OTP", "REVIEW": "HELD_FOR_REVIEW"}[decision]


def expected_cost(score: float, amount: float, decision: str, settings: dict[str, Any]) -> float:
    """Expected cost in Rs. of taking `decision` given calibrated fraud probability `score`."""
    loss = amount * float(settings.get("fraud_loss_fraction", 1.0))
    if decision == "APPROVE":
        return score * loss
    if decision == "STEP_UP":  # assume OTP stops ~70% of fraud (remote-access scams still pass)
        return float(settings.get("cost_stepup_inr", 5.0)) + score * loss * 0.3
    return float(settings.get("cost_review_inr", 150.0))
