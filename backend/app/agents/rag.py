"""6c. RAG evidence agent.

- builds a PII-free query from the transaction pattern
- Qdrant hybrid query on policy_chunks (dense + BM25 prefetch, server-side RRF) - top 5
- similarity queries on case_memory for confirmed fraud and legitimate cases (concurrently)
- small calibrated model: [max_sim_fraud, max_sim_legit, red_flag_hits] -> score
Qdrant down/paused => neutral score, confidence 0, reason "evidence unavailable".
"""

from __future__ import annotations

import asyncio

from app.adapters.resilience import ServiceUnavailable
from app.agents.base import AgentInput, AgentResult, neutral, rag_confidence
from app.features.features import amount_band


def pattern_summary(inp: AgentInput) -> str:
    return summarize(inp.txn.type, inp.txn.amount, inp.feats)


def summarize(txn_type: str, amount: float, f: dict[str, float]) -> str:
    """Masked, PII-free description of the payment pattern. The SAME function builds the live RAG
    query, the case_memory summaries (feedback loop) and the training-time RAG features.

    v2: the receiver phrase is split by in-degree (a busy merchant with a high fan-in ratio is not a mule),
    the blacklist link by distance, and the amount band gets an "upper end" marker. On the golden set this
    lifted the RAG agent's PR-AUC from 0.85 to 0.97 (the v1 text capped it near 0.81-0.92 whatever the
    model). After changing this text, re-embed case_memory (make reembed) and retrain."""
    parts = [f"{txn_type} payment of {amount_band(amount)} rupees"]
    if 5_000 <= amount < 10_000 or 25_000 <= amount < 50_000:
        parts.append("upper end of that range")
    if f.get("new_receiver"):
        parts.append("to a new receiver")
    if f.get("amount_zscore", 0) >= 3:
        parts.append(f"amount {f.get('amount_to_mean_ratio', 1):.0f} times the usual")
    if f.get("is_night"):
        parts.append("at night")
    if f.get("new_device"):
        parts.append("from a new device")
    if f.get("new_location"):
        parts.append("from an unusual city")
    if 0 <= f.get("sender_account_age_days", 9999) < 30:
        parts.append("from a recently opened account")
    if f.get("sender_txn_count_1h", 0) >= 5:
        parts.append("rapid burst of transfers")
    elif f.get("sender_txn_count_24h", 0) >= 8:
        parts.append("many transfers today")
    if 45_000 <= f.get("amount", 0) < 50_000:
        parts.append("just below the Rs.50,000 reporting threshold")
    in_deg = f.get("recv_in_degree", 0)
    if f.get("recv_mule_score", 0) > 0.5 or f.get("recv_fan_in_ratio", 0) > 0.6:
        if in_deg >= 100:
            parts.append("receiver is a busy established payee with many customers")
        elif in_deg >= 12:
            parts.append("receiver collects money from dozens of unrelated accounts like a mule")
        else:
            parts.append("receiver gets money from a handful of accounts")
    hops = f.get("recv_hops_to_blacklist", 99)
    if hops <= 1:
        parts.append("receiver directly linked to blacklisted accounts")
    elif hops <= 2:
        parts.append("receiver indirectly linked to blacklisted accounts")
    if f.get("amount_to_balance_ratio", 0) > 0.9:
        parts.append("empties the account balance")
    elif f.get("amount_to_balance_ratio", 0) > 0.4:
        parts.append("uses most of the balance")
    if txn_type == "UPI" and f.get("new_receiver") and f.get("amount", 0) > 10_000:
        parts.append("possible collect request or QR code scam")
    return ", ".join(parts)


def rag_vector(fraud_sims: list[float], legit_sims: list[float], red: int) -> list[float]:
    """RAG_COLUMNS order. The SAME function builds the training features (ml/train_all.py)."""
    f = sorted(fraud_sims, reverse=True)
    lg = sorted(legit_sims, reverse=True)
    top = sorted([(x, 1) for x in f] + [(x, 0) for x in lg], reverse=True)[:5]
    return [
        f[0] if f else 0.0,
        lg[0] if lg else 0.0,
        float(red),
        sum(f[:3]) / len(f[:3]) if f else 0.0,
        sum(lg[:3]) / len(lg[:3]) if lg else 0.0,
        sum(lab for _, lab in top) / len(top) if top else 0.5,
    ]


class RagAgent:
    name = "rag"

    async def run(self, inp: AgentInput) -> AgentResult:
        a = inp.adapters
        if a is None or "qdrant" in inp.degraded:
            return neutral(self.name, "evidence unavailable")
        query = pattern_summary(inp)
        try:
            dense = (await asyncio.to_thread(a.embedder.dense, [query]))[0]
            sparse = a.embedder.sparse_query(query)
            policy, fraud, legit = await asyncio.gather(
                a.vector.hybrid_policy_search(dense, sparse, limit=5),
                a.vector.similar_cases(dense, "fraud", limit=5),
                a.vector.similar_cases(dense, "legit", limit=5),
            )
        except ServiceUnavailable:
            inp.degraded.add("qdrant")
            return neutral(self.name, "evidence unavailable")
        max_f = max((h.score for h in fraud), default=0.0)
        max_l = max((h.score for h in legit), default=0.0)
        red = sum(1 for h in policy if h.payload.get("red_flag"))
        score = inp.bundle.rag(rag_vector([h.score for h in fraud], [h.score for h in legit], red))
        confidence = rag_confidence(len(fraud) + len(legit), len(policy))
        snippets = [
            {
                "title": h.payload.get("title"),
                "section": h.payload.get("section"),
                "source": h.payload.get("source"),
                "url": h.payload.get("url"),
                "text": (h.payload.get("text") or "")[:280],
                "red_flag": bool(h.payload.get("red_flag")),
            }
            for h in policy
        ]
        similar = [
            {
                "label": h.payload.get("label"),
                "typology": h.payload.get("typology"),
                "amount_band": h.payload.get("amount_band"),
                "similarity": round(h.score, 3),
                "summary": (h.payload.get("summary") or "")[:200],
            }
            for h in [*fraud, *legit]
        ]
        if max_f > max_l + 0.05 and max_f > 0.6:
            reason = f"resembles confirmed fraud cases (similarity {max_f:.2f})"
        elif red:
            reason = f"matches {red} policy red-flag indicator{'s' if red > 1 else ''}"
        elif max_l > max_f:
            reason = "closest past cases were legitimate"
        else:
            reason = "no strong policy or case evidence"
        if red and "red-flag" not in reason:
            reason += f"; {red} red-flag policy match{'es' if red > 1 else ''}"
        return AgentResult(
            self.name,
            score,
            confidence,
            reason,
            {
                "query": query,
                "policy": snippets,
                "similar_cases": similar,
                "max_sim_fraud": round(max_f, 3),
                "max_sim_legit": round(max_l, 3),
                "red_flag_hits": red,
            },
        )
