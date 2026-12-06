"""Hard rules (step 5). Pure functions over cached rule definitions: no I/O, ~microseconds.

Rule kinds and params:
  sender_blacklist / receiver_blacklist / device_blacklist : {"values": [...]}
  velocity        : {"max_per_hour": 10}
  amount_cap      : {"max_amount": 500000}
  type_amount_cap : {"type": "UPI", "max_amount": 100000}
Actions raise the decision floor: STEP_UP (score >= 0.5) or REVIEW (score >= 0.9).

Default limits are the bank's amount policy, independent of the models: a payment can look "normal" to the
models (known payee, usual device) and still be too large to release without a check. Channel caps follow the
NPCI per-transaction limits (UPI Rs.1 lakh, IMPS Rs.5 lakh); the two high-value tiers are this bank's own
policy and are meant to be tuned by an admin on the Rules page.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

ACTION_RANK = {"APPROVE": 0, "STEP_UP": 1, "REVIEW": 2}
ACTION_FLOOR = {"APPROVE": 0.0, "STEP_UP": 0.5, "REVIEW": 0.9}

DEFAULT_RULES: list[dict[str, Any]] = [
    {
        "name": "amount_cap_rtgs_10cr",
        "kind": "amount_cap",
        "params": {"max_amount": 10_00_00_000},
        "action": "REVIEW",
        "enabled": True,
    },
    {
        "name": "high_value_review_10l",  # above Rs.10 lakh on any channel: held for an analyst
        "kind": "amount_cap",
        "params": {"max_amount": 10_00_000},
        "action": "REVIEW",
        "enabled": True,
    },
    {
        "name": "high_value_otp_2l",  # above Rs.2 lakh on any channel: OTP confirmation
        "kind": "amount_cap",
        "params": {"max_amount": 2_00_000},
        "action": "STEP_UP",
        "enabled": True,
    },
    {
        "name": "imps_per_txn_limit",
        "kind": "type_amount_cap",
        "params": {"type": "IMPS", "max_amount": 5_00_000},
        "action": "REVIEW",
        "enabled": True,
    },
    {
        "name": "upi_per_txn_limit",
        "kind": "type_amount_cap",
        "params": {"type": "UPI", "max_amount": 1_00_000},
        "action": "STEP_UP",
        "enabled": True,
    },
    {
        "name": "velocity_10_per_hour",
        "kind": "velocity",
        "params": {"max_per_hour": 10},
        "action": "STEP_UP",
        "enabled": True,
    },
    {
        "name": "receiver_blacklist",
        "kind": "receiver_blacklist",
        "params": {"values": []},
        "action": "REVIEW",
        "enabled": True,
    },
    {
        "name": "sender_blacklist",
        "kind": "sender_blacklist",
        "params": {"values": []},
        "action": "REVIEW",
        "enabled": True,
    },
    {
        "name": "device_blacklist",
        "kind": "device_blacklist",
        "params": {"values": []},
        "action": "REVIEW",
        "enabled": True,
    },
]


@dataclass
class RuleHit:
    name: str
    action: str
    reason: str


@dataclass
class RuleResult:
    hits: list[RuleHit]

    @property
    def action(self) -> str:
        return max((h.action for h in self.hits), key=ACTION_RANK.__getitem__, default="APPROVE")

    @property
    def floor(self) -> float:
        return ACTION_FLOOR[self.action]


def evaluate_rules(
    rules: list[dict[str, Any]],
    *,
    sender: str,
    receiver: str,
    amount: float,
    txn_type: str,
    device_id: str | None,
    velocity_1h: int | None,
) -> RuleResult:
    hits: list[RuleHit] = []
    for r in rules:
        if not r.get("enabled", True):
            continue
        k, p, act, name = r["kind"], r.get("params") or {}, r.get("action", "REVIEW"), r["name"]
        vals = set(p.get("values") or [])
        if k == "sender_blacklist" and sender in vals:
            hits.append(RuleHit(name, act, "sender account is blacklisted"))
        elif k == "receiver_blacklist" and receiver in vals:
            hits.append(RuleHit(name, act, "receiver account is blacklisted"))
        elif k == "device_blacklist" and device_id and device_id in vals:
            hits.append(RuleHit(name, act, "device is blacklisted"))
        elif k == "velocity" and velocity_1h is not None and velocity_1h > int(p.get("max_per_hour", 10**9)):
            hits.append(RuleHit(name, act, f"{velocity_1h} transactions in the last hour"))
        elif k == "amount_cap" and amount > float(p.get("max_amount", float("inf"))):
            hits.append(RuleHit(name, act, f"amount above cap Rs.{p['max_amount']:,}"))
        elif (
            k == "type_amount_cap"
            and txn_type == p.get("type")
            and amount > float(p.get("max_amount", float("inf")))
        ):
            hits.append(RuleHit(name, act, f"{txn_type} amount above Rs.{p['max_amount']:,}"))
    return RuleResult(hits)
