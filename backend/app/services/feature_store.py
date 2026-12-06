"""Feature store reads (step 3): Redis first (one pipeline), Neon PK lookups as read-through / fallback."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import select

from app.adapters.resilience import ServiceUnavailable
from app.db.models import Account, AccountFeatures, AccountGraphFeatures

GRAPH_COLS = [
    "in_degree",
    "out_degree",
    "fan_in_ratio",
    "unique_counterparties_24h",
    "hops_to_blacklist",
    "cycle_count_3",
    "pagerank",
    "pass_through_ratio",
    "account_age_days",
    "gnn_score",
    "mule_score",
]


@dataclass
class FetchedFeatures:
    profile: dict[str, Any]
    sender_graph: dict[str, Any]
    receiver_graph: dict[str, Any]
    cfg_version: str | None
    velocity_1h: int | None
    redis_ok: bool
    source: str  # redis | neon | redis+neon | none


def graph_row_to_dict(g: AccountGraphFeatures | None, balance: Any = None) -> dict[str, Any]:
    if g is None:
        return {"balance": float(balance)} if balance is not None else {}
    d = {c: getattr(g, c) for c in GRAPH_COLS}
    if balance is not None:
        d["balance"] = float(balance)
    return d


async def neon_lookup(
    adapters: Any, sender: str, receiver: str, need_profile: bool = True, need_graph: bool = True
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    async def q(s: Any) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
        profile: dict[str, Any] = {}
        if need_profile:
            af = await s.get(AccountFeatures, sender)
            profile = dict(af.features) if af else {}
            if "balance" not in profile:
                acct = await s.get(Account, sender)
                if acct is not None:
                    profile["balance"] = float(acct.balance)
                    profile.setdefault("created_ts", acct.created_at.timestamp())
        sg, rg = {}, {}
        if need_graph:
            rows = (
                (
                    await s.execute(
                        select(AccountGraphFeatures).where(
                            AccountGraphFeatures.account_no.in_([sender, receiver])
                        )
                    )
                )
                .scalars()
                .all()
            )
            by = {r.account_no: r for r in rows}
            recv_acct = await s.get(Account, receiver)
            sg = graph_row_to_dict(by.get(sender))
            rg = graph_row_to_dict(by.get(receiver), recv_acct.balance if recv_acct else None)
        return profile, sg, rg

    return await adapters.db.run(q)


async def fetch(adapters: Any, sender: str, receiver: str, now_ts: float) -> FetchedFeatures:
    try:
        hr = await adapters.hot.read_for_txn(sender, receiver, now_ts)
    except ServiceUnavailable:
        # Redis down: Neon (slower), no velocity cache
        try:
            p, sg, rg = await neon_lookup(adapters, sender, receiver)
            return FetchedFeatures(p, sg, rg, None, None, False, "neon")
        except ServiceUnavailable:
            return FetchedFeatures({}, {}, {}, None, None, False, "none")
    profile, sg, rg = hr.sender_features, hr.sender_graph, hr.receiver_graph
    source = "redis"
    if not profile:  # cold account: read-through from Neon (profile only)
        try:
            p, _, _ = await neon_lookup(adapters, sender, receiver, need_graph=False)
            profile, source = p, "redis+neon"
        except ServiceUnavailable:
            pass
    return FetchedFeatures(profile, sg, rg, hr.cfg_version, hr.velocity_1h, True, source)
