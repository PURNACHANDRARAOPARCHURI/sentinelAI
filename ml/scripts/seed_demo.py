"""Seed demo data (idempotent - safe to run twice).

    python -m ml.scripts.seed_demo [--rows 5000]

* 3 demo users: customer / analyst / admin  (password printed at the end)
* ~5,000 historical transactions from synth_upi, time-shifted to end ~1 hour ago,
  including mule rings (fan-in + pass-through + cash-out), a fan-in case, circular transfers
* accounts + balances, graph_edges, behavioural profiles (Neon account_features + Redis feat:*)
* scores from the serving bundle -> decisions; high-risk frauds become open review cases,
  some older ones are pre-labelled -> case_memory (Qdrant, PII-free)
* graph features rebuilt once; RAG corpus ingested
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import time
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

sys.path[:0] = [
    str(Path(__file__).resolve().parents[2]),
    str(Path(__file__).resolve().parents[2] / "backend"),
]

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402
from sqlalchemy import select  # noqa: E402

from app.adapters.registry import build_adapters  # noqa: E402
from app.core.security import hash_password  # noqa: E402
from app.db.models import (  # noqa: E402
    Account,
    AccountFeatures,
    AnalystLabel,
    GraphEdge,
    Prediction,
    ReviewCase,
    Transaction,
    User,
)
from app.features.features import Txn, amount_band, compute_features, update_profile  # noqa: E402
from app.graph.job import GraphJob  # noqa: E402
from app.scoring.bundle import get_bundle  # noqa: E402
from app.scoring.decision import DEFAULT_SETTINGS, decide  # noqa: E402
from app.services.cases import case_summary, typology  # noqa: E402
from app.services.config_cache import ConfigCache  # noqa: E402
from app.services.persistence import _insert  # noqa: E402
from ml.data.synth_upi import generate  # noqa: E402

NS = uuid.UUID("2b0f7c55-2f4e-4a4e-8f0e-1d3c9b7a6e10")
PASSWORD = "Sentinel@123"  # noqa: S105 - public demo credential, printed by the seed
DEMO_USERS = [  # (email, name, role, mobile) - fictional numbers; login works with e-mail OR mobile
    ("customer@sentinel.demo", "Asha Customer", "customer", "+919876500001"),
    ("analyst@sentinel.demo", "Vikram Analyst", "analyst", "+919876500002"),
    ("admin@sentinel.demo", "Meera Admin", "admin", "+919876500003"),
]


def build_dataset(rows: int) -> tuple[pd.DataFrame, dict]:
    df, meta = generate(n_customers=220, days=21, fraud_rate=0.03, seed=11, n_mule_rings=3)
    fraud, normal = df[df.is_fraud == 1], df[df.is_fraud == 0]
    keep = max(rows - len(fraud), 0)
    normal = normal.sample(n=min(keep, len(normal)), random_state=11)
    df = pd.concat([fraud, normal]).sort_values("ts", kind="stable").reset_index(drop=True)
    offset = time.time() - 3600 - df["ts"].max()  # end ~1 h ago
    df["ts"] = df["ts"] + offset
    # shift account creation dates by the SAME offset, otherwise every account looks ~1 year older
    # than in training (account age is a strong mule signal)
    meta["created"] = {k: v + offset for k, v in meta["created"].items()}
    return df, meta


async def seed(rows: int, adapters: Any = None) -> dict[str, Any]:
    """`adapters` injected by the dev server (shared in-memory stack); otherwise built and closed here."""
    owned = adapters is None
    a = adapters or build_adapters(direct=True)
    await a.vector.ensure_collections()
    df, meta = build_dataset(rows)
    bundle = get_bundle()
    customer_acct = meta["customers"][0]
    demo_mule = next(m for m in meta["mules"] if m.startswith("MU00000000"))

    # ---- replay features/profiles and score with the serving bundle (same code as the API)
    profiles: dict[str, dict] = {}
    scored: list[dict] = []
    for r in df.itertuples(index=False):
        t = Txn(
            float(r.amount),
            str(r.type),
            float(r.ts),
            str(r.sender),
            str(r.receiver),
            r.location,
            r.device_id,
        )
        prof = profiles.get(
            t.sender,
            {
                "balance": float(r.old_balance_orig),
                "created_ts": meta["created"].get(t.sender, t.ts),
            },
        )
        f = compute_features(t, prof, {})
        b = bundle.base(f)
        s1 = bundle.stack_v1(b.scores)
        if r.is_fraud and r.scenario == "mule_ring":
            s1 = max(s1, 0.72)  # graph context (not available during replay) would push these into review
        d = decide(s1, DEFAULT_SETTINGS)
        status = (
            ("COMPLETED" if r.executed else "FAILED")
            if d == "APPROVE"
            else ("BLOCKED" if r.is_fraud else "COMPLETED")
        )
        scored.append(
            {
                "row": r,
                "feats": f,
                "s1": s1,
                "decision": d,
                "status": status,
                "shap": b.shap_top,
                "scores": b.scores,
            }
        )
        profiles[t.sender] = update_profile(prof, t)

    accounts = set(df.sender) | set(df.receiver)
    bal = meta["final_balances"]
    users = {}

    async def tx(s: Any) -> dict[str, int]:
        existing = {u.email: u for u in (await s.execute(select(User))).scalars()}
        for email, name, role, phone in DEMO_USERS:
            if email not in existing:
                u = User(
                    id=uuid.uuid5(NS, email),
                    email=email,
                    phone=phone,
                    phone_verified=True,
                    email_verified=True,
                    password_hash=hash_password(PASSWORD),
                    full_name=name,
                    role=role,
                )
                s.add(u)
                existing[email] = u
            elif not existing[email].phone:  # demo users from before mobiles existed
                existing[email].phone, existing[email].phone_verified = phone, True
            users[role] = existing[email]
        await s.flush()
        acct_rows = [
            {
                "account_no": acc,
                "holder_name": f"Holder {acc[-4:]}",
                "balance": Decimal(str(round(max(bal.get(acc, 0.0), 0.0), 2))),
                "user_id": users["customer"].id if acc == customer_acct else None,
                "is_blacklisted": acc in set(meta["blacklist"]),
                "created_at": datetime.fromtimestamp(
                    min(meta["created"].get(acc, time.time() - 400 * 86400), time.time()),
                    tz=UTC,
                ),
            }
            for acc in accounts
        ]
        acct_rows.append(
            {
                "account_no": customer_acct,
                "holder_name": "Asha Customer",
                "balance": Decimal("250000"),
                "user_id": users["customer"].id,
                "is_blacklisted": False,
                "created_at": datetime.fromtimestamp(time.time() - 800 * 86400, tz=UTC),
            }
        )
        dedup = {r["account_no"]: r for r in acct_rows}
        for chunk in _chunks(list(dedup.values()), 500):
            await s.execute(_insert(s, Account).values(chunk).on_conflict_do_nothing())

        txn_rows, pred_rows, case_rows, label_rows = [], [], [], []
        for i, sc in enumerate(scored):
            r = sc["row"]
            tid = uuid.uuid5(NS, f"seed-{i}-{r.sender}-{r.ts}")
            sc["txn_id"] = tid
            txn_rows.append(
                {
                    "id": tid,
                    "ts": datetime.fromtimestamp(r.ts, tz=UTC),
                    "sender_acct": r.sender,
                    "receiver_acct": r.receiver,
                    "amount": Decimal(str(r.amount)),
                    "type": r.type,
                    "location": r.location,
                    "device_id": r.device_id,
                    "status": sc["status"],
                    "final_score": round(sc["s1"], 4),
                    "decision": sc["decision"],
                    "latency_ms": {"seeded": True},
                    "created_by": users["customer"].id if r.sender == customer_acct else None,
                }
            )
            pred_rows.append(
                {
                    "txn_id": tid,
                    "model_version": bundle.version,
                    "scores": sc["scores"],
                    "breakdown": {"stacker_v1": sc["s1"], "final": sc["s1"]},
                    "shap_top": sc["shap"],
                    "features": {k: round(v, 4) for k, v in sc["feats"].items()},
                    "degraded": [],
                    "path": "seed",
                }
            )
            if sc["decision"] == "REVIEW" or (r.is_fraud and sc["s1"] >= 0.5):
                cid = uuid.uuid5(tid, "case")
                old = r.ts < time.time() - 7 * 86400
                case_rows.append(
                    {
                        "id": cid,
                        "txn_id": tid,
                        "priority": round(sc["s1"], 4),
                        "status": "closed" if old else "open",
                    }
                )
                if old:
                    label_rows.append(
                        {
                            "case_id": cid,
                            "txn_id": tid,
                            "analyst_id": users["analyst"].id,
                            "label": "fraud" if r.is_fraud else "legit",
                            "comment": f"seeded {r.scenario}",
                        }
                    )
        for chunk in _chunks(txn_rows, 500):
            await s.execute(_insert(s, Transaction).values(chunk).on_conflict_do_nothing())
        for chunk in _chunks(pred_rows, 500):
            await s.execute(_insert(s, Prediction).values(chunk).on_conflict_do_nothing())
        for chunk in _chunks(case_rows, 500):
            await s.execute(_insert(s, ReviewCase).values(chunk).on_conflict_do_nothing())
        if label_rows and not (await s.execute(select(AnalystLabel.id).limit(1))).first():
            for chunk in _chunks(label_rows, 500):
                await s.execute(_insert(s, AnalystLabel).values(chunk))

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
        edge_rows = [
            {
                "src_acct": e.sender,
                "dst_acct": e.receiver,
                "tx_count": int(e.tx_count),
                "amount_sum": Decimal(str(round(e.amount_sum, 2))),
                "first_ts": datetime.fromtimestamp(e.first_ts, tz=UTC),
                "last_ts": datetime.fromtimestamp(e.last_ts, tz=UTC),
            }
            for e in agg.itertuples(index=False)
        ]
        for chunk in _chunks(edge_rows, 500):
            await s.execute(_insert(s, GraphEdge).values(chunk).on_conflict_do_nothing())
        prof_rows = [
            {"account_no": k, "features": v, "updated_at": datetime.now(UTC)} for k, v in profiles.items()
        ]
        for chunk in _chunks(prof_rows, 500):
            stmt = _insert(s, AccountFeatures).values(chunk)
            await s.execute(
                stmt.on_conflict_do_update(
                    index_elements=[AccountFeatures.account_no],
                    set_={"features": stmt.excluded.features},
                )
            )
        return {
            "transactions": len(txn_rows),
            "cases": len(case_rows),
            "labels": len(label_rows),
            "edges": len(edge_rows),
            "accounts": len(dedup),
        }

    counts = await a.db.run(tx, timeout_s=300)
    await ConfigCache.seed_defaults(a)

    # ---- hot store: profiles (balances from Neon so the first live payment sees the real balance)
    async def balances(s: Any) -> dict[str, float]:
        return {x.account_no: float(x.balance) for x in (await s.execute(select(Account))).scalars()}

    real_bal = await a.db.run(balances, timeout_s=60)
    hot = {f"feat:{k}": {**v, "balance": real_bal.get(k, v.get("balance", 0.0))} for k, v in profiles.items()}
    hot.setdefault(f"feat:{customer_acct}", {})
    hot[f"feat:{customer_acct}"].update({"balance": 250000.0, "created_ts": time.time() - 800 * 86400})
    keys = list(hot)
    for i in range(0, len(keys), 200):
        await a.hot.hset_many({k: hot[k] for k in keys[i : i + 200]})

    graph = await GraphJob(a).run_once()

    # ---- case_memory from labelled seeded cases (PII-free summaries)
    mem = 0
    for sc in scored:
        r = sc["row"]
        if r.ts >= time.time() - 7 * 86400 or not (
            sc["decision"] == "REVIEW" or (r.is_fraud and sc["s1"] >= 0.5)
        ):
            continue
        label = "fraud" if r.is_fraud else "legit"
        summ = case_summary(sc["feats"], r.type, float(r.amount), label, None)
        await a.vector.upsert_case(
            str(sc["txn_id"]),
            a.embedder.dense([summ])[0],
            {
                "label": label,
                "typology": typology(sc["feats"], r.type),
                "amount_band": amount_band(float(r.amount)),
                "type": r.type,
                "month": datetime.fromtimestamp(r.ts, tz=UTC).strftime("%Y-%m"),
                "score_at_time": round(sc["s1"], 4),
                "summary": summ,
            },
        )
        mem += 1
        if mem >= 300:
            break
    legit_samples = [sc for sc in scored if not sc["row"].is_fraud][:150:3]
    for sc in legit_samples:
        r = sc["row"]
        summ = case_summary(sc["feats"], r.type, float(r.amount), "legit", None)
        await a.vector.upsert_case(
            str(sc["txn_id"]),
            a.embedder.dense([summ])[0],
            {
                "label": "legit",
                "typology": "normal",
                "amount_band": amount_band(float(r.amount)),
                "type": r.type,
                "month": datetime.fromtimestamp(r.ts, tz=UTC).strftime("%Y-%m"),
                "score_at_time": round(sc["s1"], 4),
                "summary": summ,
            },
        )
        mem += 1

    from ml.scripts.ingest_policies import ingest

    policies = await ingest(Path(__file__).resolve().parents[1] / "corpus", adapters=a)
    if owned:
        await a.vector.close()
        await a.hot.close()
        await a.db.close()
    return {
        **counts,
        "graph": graph,
        "case_memory": mem,
        "policies": policies,
        "demo": {
            "users": {e: PASSWORD for e, _, _, _ in DEMO_USERS},
            "mobiles": {e: ph for e, _, _, ph in DEMO_USERS},
            "customer_account": customer_acct,
            "mule_account_to_test": demo_mule,
            "blacklisted": meta["blacklist"],
            "normal_receiver": meta["merchants"][1],
        },
    }


def _chunks(xs: list, n: int) -> list[list]:
    return [xs[i : i + n] for i in range(0, len(xs), n)]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--rows", type=int, default=5000)
    a = ap.parse_args()
    out = asyncio.run(seed(a.rows))
    print(json.dumps(out, indent=2, default=str))
    np.random.seed(0)


if __name__ == "__main__":
    main()
