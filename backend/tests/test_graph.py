from app.graph.compute import Edge, compute_graph_features, hops_bfs, three_cycles

NOW = 1_760_000_000.0


def _e(s, d, amt=1000.0, n=1, age=3600):
    return Edge(s, d, n, amt, NOW - age, NOW - age)


def test_mule_fan_in_pass_through_and_blacklist_proximity():
    edges = [_e(f"V{i}", "MULE", 5000) for i in range(10)]  # fan-in from 10 victims
    edges += [_e("MULE", "AGG", 48000), _e("AGG", "BAD", 47000)]  # pass-through to a blacklisted sink
    edges += [_e("A", "B"), _e("B", "C")]  # benign chain
    f = compute_graph_features(edges, now_ts=NOW, blacklist={"BAD"})
    m = f["MULE"]
    assert m["in_degree"] == 10 and m["fan_in_ratio"] > 0.9
    assert m["pass_through_ratio"] > 0.9
    assert m["hops_to_blacklist"] == 2 and f["AGG"]["hops_to_blacklist"] == 1
    assert m["unique_counterparties_24h"] == 11
    assert m["mule_score"] > 0.8 > f["B"]["mule_score"]
    assert f["A"]["hops_to_blacklist"] == 99


def test_three_cycles_counted_once():
    import networkx as nx

    g = nx.DiGraph([("A", "B"), ("B", "C"), ("C", "A"), ("C", "D")])
    c = three_cycles(g)
    assert c == {"A": 1, "B": 1, "C": 1}
    assert hops_bfs(g, {"D"}) == {"D": 0, "C": 1, "A": 2, "B": 2}
