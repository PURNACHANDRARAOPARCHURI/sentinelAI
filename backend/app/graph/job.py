"""Graph feature rebuild job (graph-worker every 60 s; also ml/scripts/build_graph_features.py).

1. load graph_edges (last 90 days) + blacklist (accounts.is_blacklisted + blacklist rules)
2. hops_to_blacklist via recursive SQL on Postgres (BFS fallback elsewhere)
3. networkx features (app.graph.compute) + stored GNN scores
4. upsert account_graph_features (Neon) and HSET gfeat:{acct} (Redis) ONLY for accounts whose
   features changed since the previous run -> Upstash command usage stays proportional to activity
"""

from __future__ import annotations

import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import structlog
from sqlalchemy import select, text

from app.adapters.resilience import ServiceUnavailable
from app.db.models import Account, AccountGraphFeatures, GraphEdge, Rule
from app.graph.compute import HOPS_SQL, MAX_HOPS, Edge, compute_graph_features
from app.services.feature_store import GRAPH_COLS
from app.services.persistence import _insert

log = structlog.get_logger()
WINDOW_DAYS = 90


def _round(d: dict[str, Any]) -> tuple:
    return tuple(round(float(d[c]), 4) for c in GRAPH_COLS) + (round(float(d.get("balance", 0)), 0),)


def load_gnn_scores(artifacts_dir: str) -> dict[str, float]:
    scores: dict[str, float] = {}
    try:
        import pandas as pd

        for f in sorted(Path(artifacts_dir).glob("gnn_scores_*.parquet")):
            df = pd.read_parquet(f)
            scores.update(dict(zip(df["account"].astype(str), df["gnn_score"].astype(float), strict=True)))
    except Exception as e:  # noqa: BLE001
        log.warning("gnn_scores_unavailable", error=str(e))
    return scores


class GraphJob:
    def __init__(self, adapters: Any) -> None:
        self.a = adapters
        self._last: dict[str, tuple] = {}
        self._gnn: dict[str, float] | None = None

    async def _load(self, s: Any) -> dict[str, Any]:
        since = datetime.now(UTC) - timedelta(days=WINDOW_DAYS)
        edges = [
            Edge(
                e.src_acct,
                e.dst_acct,
                e.tx_count,
                float(e.amount_sum),
                e.first_ts.timestamp(),
                e.last_ts.timestamp(),
            )
            for e in (await s.execute(select(GraphEdge).where(GraphEdge.last_ts >= since))).scalars()
        ]
        accts = {a.account_no: a for a in (await s.execute(select(Account))).scalars()}
        blacklist = {k for k, a in accts.items() if a.is_blacklisted}
        for r in (
            await s.execute(select(Rule).where(Rule.kind == "receiver_blacklist", Rule.enabled.is_(True)))
        ).scalars():
            blacklist |= set((r.params or {}).get("values", []))
        hops = None
        if s.bind.dialect.name == "postgresql":
            hops = {
                row.acct: int(row.hops) for row in await s.execute(text(HOPS_SQL), {"max_hops": MAX_HOPS})
            }
            for b in blacklist:
                hops[b] = 0
        stored_gnn = {
            g.account_no: g.gnn_score
            for g in (await s.execute(select(AccountGraphFeatures))).scalars()
            if g.gnn_score
        }
        return {
            "edges": edges,
            "accts": accts,
            "blacklist": blacklist,
            "hops": hops,
            "stored_gnn": stored_gnn,
        }

    async def run_once(self) -> dict[str, Any]:
        t0 = time.perf_counter()
        data = await self.a.db.run(self._load, timeout_s=60)
        if self._gnn is None:
            self._gnn = load_gnn_scores(self.a.settings.artifacts_dir)
        gnn = {**data["stored_gnn"], **self._gnn}
        created = {k: a.created_at.timestamp() for k, a in data["accts"].items()}
        feats = compute_graph_features(
            data["edges"],
            now_ts=time.time(),
            blacklist=data["blacklist"],
            account_created=created,
            hops=data["hops"],
            gnn_scores=gnn,
        )
        for k, f in feats.items():
            acct = data["accts"].get(k)
            if acct is not None:
                f["balance"] = float(
                    acct.balance
                )  # receiver balance rides along in gfeat (dest-balance feature)
        changed = {k: f for k, f in feats.items() if self._last.get(k) != _round(f)}

        if changed:

            async def upsert(s: Any) -> None:
                now = datetime.now(UTC)
                rows = [
                    {"account_no": k, **{c: f[c] for c in GRAPH_COLS}, "updated_at": now}
                    for k, f in changed.items()
                ]
                for i in range(0, len(rows), 500):
                    stmt = _insert(s, AccountGraphFeatures).values(rows[i : i + 500])
                    await s.execute(
                        stmt.on_conflict_do_update(
                            index_elements=[AccountGraphFeatures.account_no],
                            set_={c: getattr(stmt.excluded, c) for c in [*GRAPH_COLS, "updated_at"]},
                        )
                    )

            await self.a.db.run(upsert, timeout_s=60)
            try:
                items = {
                    f"gfeat:{k}": {**{c: f[c] for c in GRAPH_COLS}, "balance": f["balance"]}
                    for k, f in changed.items()
                    if "balance" in f
                }
                items.update(
                    {
                        f"gfeat:{k}": {c: f[c] for c in GRAPH_COLS}
                        for k, f in changed.items()
                        if "balance" not in f
                    }
                )
                keys = list(items)
                for i in range(0, len(keys), 200):
                    await self.a.hot.hset_many({k: items[k] for k in keys[i : i + 200]})
            except ServiceUnavailable:
                log.warning(
                    "gfeat_redis_write_skipped"
                )  # Neon has them; the API falls back to Neon PK lookups
                changed = {}  # retry the Redis write next cycle
        for k, f in feats.items():
            if k in changed or k not in self._last:
                self._last[k] = _round(f)
        stats = {
            "nodes": len(feats),
            "edges": len(data["edges"]),
            "changed": len(changed),
            "blacklist": len(data["blacklist"]),
            "seconds": round(time.perf_counter() - t0, 2),
        }
        log.info("graph_rebuild", **stats)
        return stats
