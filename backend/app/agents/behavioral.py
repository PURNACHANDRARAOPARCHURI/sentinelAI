"""6a. Behavioral agent: rolling profile (already fetched from Redis) + small LightGBM."""

from __future__ import annotations

from app.agents.base import AgentInput, AgentResult, behavioral_confidence, fallback_reason
from app.features.features import behavioral_vector


class BehavioralAgent:
    name = "behavioral"

    async def run(self, inp: AgentInput) -> AgentResult:
        f = inp.feats
        score = inp.bundle.behavioral(behavioral_vector(f))
        n = f.get("sender_txn_total", 0.0)
        confidence = behavioral_confidence(f)  # thin history => low confidence
        reasons = []
        if f.get("amount_zscore", 0) >= 3:
            reasons.append(f"amount is {f['amount_to_mean_ratio']:.1f}x this account's usual")
        if f.get("sender_txn_count_1h", 0) >= 5:
            reasons.append(f"{int(f['sender_txn_count_1h'])} transactions in the last hour")
        if f.get("new_device"):
            reasons.append("new device for this account")
        if f.get("new_receiver") and f.get("amount", 0) > 20_000:
            reasons.append("large first-time payment to this receiver")
        if f.get("amount_to_balance_ratio", 0) > 0.9:
            reasons.append("transfer drains almost the entire balance")
        if f.get("is_night"):
            reasons.append("unusual night-time activity")
        if n < 3:
            reasons.append("little history for this account")
        reason = "; ".join(reasons[:3]) or fallback_reason(
            score, "consistent with the account's usual behaviour", "spending pattern"
        )
        return AgentResult(
            self.name,
            score,
            confidence,
            reason,
            {
                "history_txns": int(n),
                "amount_zscore": round(f.get("amount_zscore", 0), 2),
                "velocity_1h": int(f.get("sender_txn_count_1h", 0)),
            },
        )
