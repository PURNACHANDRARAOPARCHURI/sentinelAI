"""Graph features (shared by graph-worker every 60 s, ml/scripts/build_graph_features.py and tests).

Input : aggregated edges (src, dst, tx_count, amount_sum, first_ts, last_ts), blacklist, account ages,
        optional hop distances already computed in SQL (recursive CTE), optional stored GNN scores.
Output: one dict per account with the account_graph_features columns.
No graph algorithm ever runs on the request path.
"""

from __future__ import annotations

import math
from collections import defaultdict, deque
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import networkx as nx

MAX_HOPS = 3
NO_PATH = 99


@dataclass
class Edge:
    src: str
    dst: str
    tx_count: int
    amount_sum: float
    first_ts: float
    last_ts: float


def hops_bfs(g: nx.DiGraph, blacklist: set[str], max_hops: int = MAX_HOPS) -> dict[str, int]:
    """Undirected multi-source BFS from blacklisted accounts (same semantics as the recursive SQL)."""
    dist: dict[str, int] = {b: 0 for b in blacklist if b in g}
    q = deque(dist)
    while q:
        u = q.popleft()
        if dist[u] >= max_hops:
            continue
        for v in (*g.successors(u), *g.predecessors(u)):
            if v not in dist:
                dist[v] = dist[u] + 1
                q.append(v)
    return dist


def three_cycles(g: nx.DiGraph) -> dict[str, int]:
    """Count directed 3-cycles a->b->c->a per node (bounded neighbourhood walk, O(E * d))."""
    counts: dict[str, int] = defaultdict(int)
    for a in g.nodes:
        for b in g.successors(a):
            if b == a:
                continue
            for c in g.successors(b):
                if c in (a, b):
                    continue
                if g.has_edge(c, a) and a < b and a < c:  # count each cycle once (smallest node first)
                    for n in (a, b, c):
                        counts[n] += 1
    return counts


def mule_score(f: dict[str, float]) -> float:
    """Node-level mule likelihood (used as a feature and as a quick watch-list flag).

    A mule COLLECTS from many senders AND FORWARDS the money on. Fan-in alone describes every
    merchant, so fan-in only counts in combination with pass-through (multiplicative term).
    """
    fan_in = min(f["fan_in_ratio"], 1.0) * min(f["in_degree"] / 4.0, 1.0)
    passthrough = min(f["pass_through_ratio"], 1.0) * (1.0 if f["in_degree"] >= 2 else 0.3)
    young = 1.0 if f["account_age_days"] < 60 else 0.0
    z = (
        -4.5
        + 4.0 * fan_in * passthrough
        + 1.2 * passthrough
        + (1.8 if f["hops_to_blacklist"] <= 1 else 0.8 if f["hops_to_blacklist"] == 2 else 0.0)
        + 0.7 * min(f["cycle_count_3"], 3)
        + 1.0 * young * fan_in
        + 2.0 * f.get("gnn_score", 0.0)
    )
    return 1 / (1 + math.exp(-z))


def compute_graph_features(
    edges: Iterable[Edge],
    *,
    now_ts: float,
    blacklist: set[str],
    account_created: dict[str, float] | None = None,
    hops: dict[str, int] | None = None,
    gnn_scores: dict[str, float] | None = None,
) -> dict[str, dict[str, Any]]:
    g = nx.DiGraph()
    in_amt: dict[str, float] = defaultdict(float)
    out_amt: dict[str, float] = defaultdict(float)
    cp24: dict[str, set[str]] = defaultdict(set)
    first_seen: dict[str, float] = {}
    for e in edges:
        g.add_edge(e.src, e.dst, weight=max(e.amount_sum, 1.0), count=e.tx_count)
        in_amt[e.dst] += e.amount_sum
        out_amt[e.src] += e.amount_sum
        if now_ts - e.last_ts <= 86_400:
            cp24[e.src].add(e.dst)
            cp24[e.dst].add(e.src)
        for n in (e.src, e.dst):
            first_seen[n] = min(first_seen.get(n, e.first_ts), e.first_ts)
    for b in blacklist:
        g.add_node(b)
    if g.number_of_nodes() == 0:
        return {}
    hop = hops if hops is not None else hops_bfs(g, blacklist)
    cyc = three_cycles(g)
    try:
        pr = nx.pagerank(g, alpha=0.85, weight="weight", max_iter=50, tol=1e-6)
    except nx.PowerIterationFailedConvergence:
        pr = {n: 1 / g.number_of_nodes() for n in g.nodes}
    created = account_created or {}
    gnn = gnn_scores or {}
    out: dict[str, dict[str, Any]] = {}
    for n in g.nodes:
        indeg, outdeg = g.in_degree(n), g.out_degree(n)
        f = {
            "in_degree": indeg,
            "out_degree": outdeg,
            "fan_in_ratio": indeg / (indeg + outdeg) if indeg + outdeg else 0.0,
            "unique_counterparties_24h": len(cp24.get(n, ())),
            "hops_to_blacklist": int(hop.get(n, NO_PATH)),
            "cycle_count_3": int(cyc.get(n, 0)),
            "pagerank": float(pr.get(n, 0.0)),
            "pass_through_ratio": min(out_amt[n] / in_amt[n], 1.0) if in_amt[n] > 0 else 0.0,
            "account_age_days": max(now_ts - created.get(n, first_seen.get(n, now_ts)), 0.0) / 86_400,
            "gnn_score": float(gnn.get(n, 0.0)),
        }
        f["mule_score"] = mule_score(f)
        out[n] = f
    return out


# Recursive SQL used by the worker for hops_to_blacklist (Postgres; undirected, depth-limited).
HOPS_SQL = """
WITH RECURSIVE bl AS (
    SELECT account_no AS acct, 0 AS depth FROM accounts WHERE is_blacklisted
    UNION
    SELECT CASE WHEN e.src_acct = bl.acct THEN e.dst_acct ELSE e.src_acct END, bl.depth + 1
    FROM graph_edges e JOIN bl ON (e.src_acct = bl.acct OR e.dst_acct = bl.acct)
    WHERE bl.depth < :max_hops
)
SELECT acct, MIN(depth) AS hops FROM bl GROUP BY acct
"""
