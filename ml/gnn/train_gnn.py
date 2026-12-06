"""OFFLINE GNN (never in the API image): node-level mule/laundering scores with edge features.

    python -m ml.gnn.train_gnn --dataset ibm_aml_hi_small --data-root /kaggle/input --out artifacts
    python -m ml.gnn.train_gnn --dataset elliptic --data-root /kaggle/input --out artifacts

Model: 2-layer GINE (GIN with edge features: log tx_count, log amount_sum, recency) + optional SAGE skip,
node features = the same graph features the network agent uses (app.graph.compute).
Labels: an account is positive if it sent or received a labelled fraud/laundering txn.
Split: by account first-seen time (train older accounts, test newer) - no random node split.
Writes gnn_scores.parquet (account, gnn_score); the graph-worker copies them into
account_graph_features.gnn_score, and the network agent uses gnn_score as a feature.
Reports PR-AUC of GNN vs graph-features-only LightGBM ("lift over GBDT").
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

sys.path[:0] = [
    str(Path(__file__).resolve().parents[2]),
    str(Path(__file__).resolve().parents[2] / "backend"),
]

from app.features.features import GRAPH_FIELDS  # noqa: E402
from app.graph.compute import Edge, compute_graph_features  # noqa: E402
from ml.data.loaders import LOADERS  # noqa: E402

NODE_FEATS = [f for f in GRAPH_FIELDS if f != "gnn_score"]


def build_graph(df: pd.DataFrame) -> tuple[pd.DataFrame, pd.DataFrame, pd.Series]:
    agg = (
        df.groupby(["sender", "receiver"])
        .agg(
            tx_count=("amount", "size"),
            amount_sum=("amount", "sum"),
            first_ts=("ts", "min"),
            last_ts=("ts", "max"),
        )
        .reset_index()
    )
    pos = set(df.loc[df.is_fraud == 1, "sender"]) | set(df.loc[df.is_fraud == 1, "receiver"])
    gf = compute_graph_features(
        [
            Edge(*r)
            for r in agg[["sender", "receiver", "tx_count", "amount_sum", "first_ts", "last_ts"]].itertuples(
                index=False, name=None
            )
        ],
        now_ts=float(df.ts.max()),
        blacklist=set(),
    )
    nodes = pd.DataFrame.from_dict(gf, orient="index")[NODE_FEATS]
    nodes["label"] = nodes.index.isin(pos).astype(int)
    first_seen = (
        pd.concat([df.groupby("sender").ts.min(), df.groupby("receiver").ts.min()]).groupby(level=0).min()
    )
    return nodes, agg, first_seen.reindex(nodes.index)


def load_elliptic(root: str) -> tuple[pd.DataFrame, pd.DataFrame, pd.Series]:
    import glob

    f = lambda p: sorted(glob.glob(f"{root}/**/{p}", recursive=True))[0]  # noqa: E731
    feats = pd.read_csv(f("elliptic_txs_features.csv"), header=None)
    classes = pd.read_csv(f("elliptic_txs_classes.csv"))
    edges = pd.read_csv(f("elliptic_txs_edgelist.csv"))
    feats.columns = ["txId", "time_step"] + [f"f{i}" for i in range(feats.shape[1] - 2)]
    nodes = feats.merge(classes, on="txId").set_index("txId")
    nodes = nodes[nodes["class"] != "unknown"]
    nodes["label"] = (nodes["class"].astype(str) == "1").astype(int)
    agg = edges.rename(columns={"txId1": "sender", "txId2": "receiver"})
    agg = agg[agg.sender.isin(nodes.index) & agg.receiver.isin(nodes.index)]
    agg["tx_count"], agg["amount_sum"], agg["last_ts"] = 1, 1.0, 0.0
    return nodes.drop(columns=["class"]), agg, nodes["time_step"].astype(float)


def train(
    nodes: pd.DataFrame, agg: pd.DataFrame, order: pd.Series, epochs: int = 200
) -> tuple[pd.Series, dict]:
    import torch
    from sklearn.metrics import average_precision_score
    from torch import nn
    from torch_geometric.nn import GINEConv, SAGEConv

    idx = {a: i for i, a in enumerate(nodes.index)}
    e = agg[agg.sender.isin(idx) & agg.receiver.isin(idx)]
    ei = torch.tensor([[idx[s] for s in e.sender], [idx[r] for r in e.receiver]], dtype=torch.long)
    ei = torch.cat([ei, ei.flip(0)], 1)  # message passing in both directions
    ea = np.column_stack(
        [
            np.log1p(e.tx_count),
            np.log1p(e.amount_sum),
            np.log1p(e.last_ts - e.last_ts.min() + 1),
        ]
    )
    ea = torch.tensor(np.vstack([ea, ea]), dtype=torch.float)
    feat_cols = [c for c in nodes.columns if c != "label"]
    X = nodes[feat_cols].astype(float).values
    X = (X - X.mean(0)) / (X.std(0) + 1e-6)
    x = torch.tensor(X, dtype=torch.float)
    y = torch.tensor(nodes.label.values, dtype=torch.float)
    cut = order.quantile(0.7)
    tr = torch.tensor((order <= cut).values)
    te = ~tr
    hid = 64

    class Net(nn.Module):
        def __init__(self) -> None:
            super().__init__()

            def mlp(i: int) -> nn.Module:
                return nn.Sequential(nn.Linear(i, hid), nn.ReLU(), nn.Linear(hid, hid))

            self.c1, self.c2 = (
                GINEConv(mlp(x.shape[1]), edge_dim=3),
                GINEConv(mlp(hid), edge_dim=3),
            )
            self.skip = SAGEConv(x.shape[1], hid)
            self.out = nn.Linear(hid, 1)

        def forward(self) -> torch.Tensor:
            h = torch.relu(self.c1(x, ei, ea) + self.skip(x, ei))
            h = torch.relu(self.c2(h, ei, ea))
            return self.out(h).squeeze(-1)

    net = Net()
    opt = torch.optim.Adam(net.parameters(), lr=0.005, weight_decay=1e-4)
    pw = torch.tensor((1 - y[tr].mean()) / max(y[tr].mean(), 1e-4))
    lossf = nn.BCEWithLogitsLoss(pos_weight=pw)
    for ep in range(epochs):
        net.train()
        opt.zero_grad()
        loss = lossf(net()[tr], y[tr])
        loss.backward()
        opt.step()
        if ep % 50 == 0:
            print(f"epoch {ep} loss {loss.item():.4f}")
    net.eval()
    with torch.no_grad():
        p = torch.sigmoid(net()).numpy()
    import lightgbm as lgb

    gb = lgb.LGBMClassifier(n_estimators=300, verbose=-1, class_weight="balanced").fit(
        X[tr.numpy()], y[tr].numpy()
    )
    pg = gb.predict_proba(X[te.numpy()])[:, 1]
    yt = y[te].numpy()
    rep = {
        "gnn_pr_auc": round(float(average_precision_score(yt, p[te.numpy()])), 4),
        "gbdt_node_pr_auc": round(float(average_precision_score(yt, pg)), 4),
        "test_nodes": int(te.sum()),
        "positives": int(yt.sum()),
    }
    rep["lift_over_gbdt"] = round(rep["gnn_pr_auc"] - rep["gbdt_node_pr_auc"], 4)
    return pd.Series(p, index=nodes.index, name="gnn_score"), rep


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--dataset", default="ibm_aml_hi_small")
    ap.add_argument("--data-root", default="/kaggle/input")
    ap.add_argument("--out", default="artifacts")
    ap.add_argument("--max-rows", type=int, default=3_000_000)
    ap.add_argument("--epochs", type=int, default=200)
    a = ap.parse_args()
    if a.dataset == "elliptic":
        nodes, agg, order = load_elliptic(a.data_root)
    else:
        nodes, agg, order = build_graph(LOADERS[a.dataset](a.data_root, a.max_rows))
    scores, rep = train(nodes, agg, order, a.epochs)
    out = Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    scores.rename_axis("account").reset_index().to_parquet(
        out / f"gnn_scores_{a.dataset}.parquet", index=False
    )
    (out / f"gnn_report_{a.dataset}.json").write_text(json.dumps(rep, indent=2))
    print(json.dumps(rep, indent=2))


if __name__ == "__main__":
    main()
