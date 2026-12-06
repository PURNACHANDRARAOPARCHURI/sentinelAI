"""Agent contract: every agent returns score + reason + confidence (+ evidence)."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import TYPE_CHECKING, Any, Protocol

from app.scoring.contracts import NEUTRAL

if TYPE_CHECKING:
    from app.adapters.registry import Adapters
    from app.features.features import Txn
    from app.scoring.bundle import ModelBundle


@dataclass
class AgentInput:
    txn: Txn
    feats: dict[str, float]
    profile: dict[str, Any]
    sender_graph: dict[str, Any]
    receiver_graph: dict[str, Any]
    bundle: ModelBundle
    adapters: Adapters | None
    degraded: set[str] = field(default_factory=set)


@dataclass
class AgentResult:
    agent: str
    score: float
    confidence: float
    reason: str
    evidence: dict[str, Any] = field(default_factory=dict)
    duration_ms: float = 0.0
    timed_out: bool = False

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["score"], d["confidence"], d["duration_ms"] = (
            round(self.score, 4),
            round(self.confidence, 3),
            round(self.duration_ms, 1),
        )
        return d


# --- confidence functions: shared by the live agents AND ml/train_all.py (stacker v2 parity)
def behavioral_confidence(feats: dict[str, float]) -> float:
    return min(1.0, 0.2 + feats.get("sender_txn_total", 0.0) / 25.0)


def context_confidence(location: str | None, last_location: str | None) -> float:
    return 0.8 if (location and last_location) else 0.45


def network_confidence(sender_graph: dict[str, Any], receiver_graph: dict[str, Any]) -> float:
    return 0.9 if receiver_graph else (0.4 if sender_graph else 0.15)


def rag_confidence(n_case_hits: int, n_policy_hits: int) -> float:
    if not (n_case_hits or n_policy_hits):
        return 0.1
    return min(1.0, 0.3 + 0.15 * n_case_hits + 0.05 * n_policy_hits)


def neutral(agent: str, reason: str, *, timed_out: bool = False, duration_ms: float = 0.0) -> AgentResult:
    return AgentResult(agent, NEUTRAL, 0.0, reason, {}, duration_ms, timed_out)


class Agent(Protocol):
    name: str

    async def run(self, inp: AgentInput) -> AgentResult: ...


def fallback_reason(score: float, normal_text: str, what: str) -> str:
    """Reason when none of the agent's explicit rules fired. A high model score must not be explained as
    'normal' (that contradicts the score the analyst sees), so say the model flagged it instead."""
    if score >= 0.6:
        return f"model flags this {what} as unusual (score {score:.2f}) without a single dominant rule"
    return normal_text
