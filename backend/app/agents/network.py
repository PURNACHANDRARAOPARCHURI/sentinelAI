"""6d. Network-graph agent: precomputed gfeat:{acct} (graph-worker, every 60 s) -> LightGBM
(+ stored offline GNN score). No graph algorithm runs online."""

from __future__ import annotations

from typing import Any

from app.agents.base import AgentInput, AgentResult, fallback_reason, network_confidence
from app.features.features import network_vector


def _f(d: dict[str, Any], k: str, default: float = 0.0) -> float:
    try:
        return float(d.get(k, default))
    except (TypeError, ValueError):
        return default


class NetworkAgent:
    name = "network"

    async def run(self, inp: AgentInput) -> AgentResult:
        s, r = inp.sender_graph, inp.receiver_graph
        score = inp.bundle.network(network_vector(s, r, inp.feats))
        have = bool(r) or bool(s)
        confidence = network_confidence(s, r)
        reasons: list[str] = []
        hops = int(_f(r, "hops_to_blacklist", 99))
        if hops == 0:
            reasons.append("receiver is a blacklisted account")
        elif hops <= 2:
            reasons.append(f"receiver is {hops} hop{'s' if hops > 1 else ''} from a blacklisted account")
        if _f(r, "fan_in_ratio") > 0.6 and _f(r, "in_degree") >= 5:
            reasons.append(
                f"fan-in: receives from {int(_f(r, 'in_degree'))} senders, "
                f"{int(_f(r, 'unique_counterparties_24h'))} in the last 24h"
            )
        if _f(r, "pass_through_ratio") > 0.7:
            reasons.append(
                f"pass-through: forwards {_f(r, 'pass_through_ratio'):.0%} of inflows (mule pattern)"
            )
        if _f(r, "cycle_count_3") >= 1:
            reasons.append("receiver is part of a circular (3-cycle) transfer")
        if _f(s, "out_degree") >= 15 and _f(s, "fan_in_ratio") < 0.2:
            reasons.append(f"sender fans out to {int(_f(s, 'out_degree'))} accounts")
        if _f(r, "gnn_score") > 0.7:
            reasons.append("graph neural network flags the receiver's neighbourhood")
        if _f(r, "pagerank") > 0.01:
            reasons.append("unusually central receiver (PageRank anomaly)")
        if not have:
            reasons.append("no graph history for these accounts yet")
        reason = "; ".join(reasons[:3]) or fallback_reason(
            score, "no mule-ring or suspicious network pattern", "counterparty network"
        )
        evidence = {
            "receiver": {
                k: _f(r, k)
                for k in (
                    "in_degree",
                    "fan_in_ratio",
                    "pass_through_ratio",
                    "hops_to_blacklist",
                    "cycle_count_3",
                    "mule_score",
                    "gnn_score",
                )
            },
            "sender_out_degree": _f(s, "out_degree"),
        }
        return AgentResult(self.name, score, confidence, reason, evidence)
