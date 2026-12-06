"""6b. Transaction-context agent: LightGBM on type/category, distance and time (Sparkov-style)."""

from __future__ import annotations

from app.agents.base import AgentInput, AgentResult, context_confidence, fallback_reason
from app.features.features import city_distance_km, context_vector, last_location


class ContextAgent:
    name = "context"

    async def run(self, inp: AgentInput) -> AgentResult:
        f, t = inp.feats, inp.txn
        prev = last_location(inp.profile)
        score = inp.bundle.context(context_vector(f, t.location, prev))
        dist = city_distance_km(t.location, prev)
        confidence = context_confidence(t.location, prev)
        reasons = []
        if dist > 300:
            reasons.append(f"location {round(dist):,} km from the last known location")
        if f.get("is_night"):
            reasons.append(f"initiated at {int(f['hour']):02d}:00 IST")
        if t.type in ("CASH_OUT", "TRANSFER") and f.get("amount_to_balance_ratio", 0) > 0.9:
            reasons.append(f"{t.type} of nearly the whole balance")
        if f.get("sender_account_age_days", 99) < 3:
            reasons.append("sender account opened in the last 3 days")
        if t.type == "RTGS" and t.amount < 2_00_000:
            reasons.append("RTGS below the usual Rs.2 lakh minimum")
        return AgentResult(
            self.name,
            score,
            confidence,
            "; ".join(reasons[:3])
            or fallback_reason(
                score, "context (type, time, place) looks normal", "type/time/place combination"
            ),
            {"distance_km": round(dist, 1), "type": t.type, "hour_ist": int(f.get("hour", 0))},
        )
