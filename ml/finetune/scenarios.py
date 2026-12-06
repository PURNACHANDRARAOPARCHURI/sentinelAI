"""Realistic, PII-free training records produced by the serving code itself.

    synth_upi.generate -> train_graph -> build_feature_frame (same features as serving)
      -> behavioral / context / network agents (real classes, real reason strings)
      -> RAG agent result (simulated from the scenario: needs no Qdrant, same reason format)
      -> evaluate_rules + stack_v1/stack_v2 + decide (same thresholds)
      -> app.llm.explain.build_context  (exactly what the LLM is sent in production)

Each record also carries `summary` (app.agents.rag.summarize, the RAG query / case-memory text) and the
ground-truth `scenario`, which the embedding fine-tune uses for supervision.
"""

from __future__ import annotations

import asyncio
import random
import re
import sys
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "backend")]

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from app.agents.base import AgentInput, AgentResult, rag_confidence  # noqa: E402
from app.agents.behavioral import BehavioralAgent  # noqa: E402
from app.agents.context import ContextAgent  # noqa: E402
from app.agents.network import NetworkAgent  # noqa: E402
from app.agents.rag import rag_vector, summarize  # noqa: E402
from app.features.features import Txn, build_feature_frame  # noqa: E402
from app.llm.explain import build_context  # noqa: E402
from app.scoring.bundle import HeuristicBundle, ModelBundle, load_bundle  # noqa: E402
from app.scoring.decision import DEFAULT_SETTINGS, decide  # noqa: E402
from app.scoring.rules import DEFAULT_RULES, evaluate_rules  # noqa: E402

FRAUD_SCENARIOS = (
    "collect_request",
    "qr_scam",
    "remote_access",
    "mule_ring",
    "circular",
)
ALL_SCENARIOS = ("normal", *FRAUD_SCENARIOS)

# corpus sections that are RELEVANT evidence for each scenario (source, section heading prefix).
# Used as retrieval labels for the embedding fine-tune and its evaluation.
RELEVANT_SECTIONS: dict[str, list[tuple[str, str]]] = {
    "collect_request": [("NPCI", "Collect request fraud"), ("SYNTHETIC", "Case S-002")],
    "qr_scam": [("NPCI", "QR code fraud"), ("SYNTHETIC", "Case S-004")],
    "remote_access": [
        ("NPCI", "Remote access and screen sharing"),
        ("SYNTHETIC", "Case S-003"),
        ("RBI", "Authentication and device controls"),
        ("FATF", "Cyber-enabled fraud"),
    ],
    "mule_ring": [
        ("FATF", "Money mules"),
        ("NPCI", "Mule accounts in UPI"),
        ("SYNTHETIC", "Case S-001"),
        ("FIU-IND", "Network indicators"),
    ],
    "circular": [("FATF", "Layering patterns"), ("SYNTHETIC", "Case S-007")],
    "normal": [("SYNTHETIC", "Case S-005"), ("SYNTHETIC", "Case S-006")],
}

# Analyst-note phrasings (masked, no PII). Two disjoint banks so evaluation measures generalisation
# to wording the embedder never saw during training.
NOTES: dict[str, tuple[list[str], list[str]]] = {
    "collect_request": (
        [
            "customer approved a collect request believing it was a refund",
            "caller posed as KYC support and asked the customer to accept a request",
            "fake cashback collect request accepted by the victim",
        ],
        [
            "victim entered UPI PIN on a request labelled as a prize credit",
            "fraudster claimed the account would be blocked unless the request was paid",
        ],
    ),
    "qr_scam": (
        [
            "buyer sent a QR code saying scanning it would receive money",
            "victim scanned several codes in quick succession for an online sale",
            "marketplace buyer scam with repeated QR payments",
        ],
        [
            "customer was told to scan a code to get the advance amount",
            "seller on a classifieds site paid a code instead of receiving funds",
        ],
    ),
    "remote_access": (
        [
            "customer installed a screen sharing app on a support call",
            "remote access session, transfers made from an unfamiliar phone late at night",
            "account drained after the caller took control of the device",
        ],
        [
            "victim shared their screen with a fake bank helpline",
            "an unknown handset logged in and moved the balance out within minutes",
        ],
    ),
    "mule_ring": (
        [
            "receiver collects small payments from many unrelated people and forwards them",
            "mule account recruited through a work from home job offer",
            "funds forwarded to an aggregator and withdrawn as cash",
        ],
        [
            "beneficiary rents out the account and passes money onward the same day",
            "dozens of victims paid the same payee which moved the funds out immediately",
        ],
    ),
    "circular": (
        [
            "money moved in a loop between three accounts to hide its origin",
            "round tripping between related accounts with no business purpose",
        ],
        [
            "transfers returned to the originator through two intermediaries",
            "layering through a small ring of accounts sending funds back and forth",
        ],
    ),
    "normal": (
        [
            "customer confirmed the payment to a family member",
            "large but expected payment for rent verified on call",
            "festival shopping, customer recognised every payment",
        ],
        [
            "verified tuition fee transfer requested by the customer",
            "customer confirmed paying a known supplier",
        ],
    ),
}


@dataclass
class Record:
    scenario: str
    is_fraud: int
    txn_type: str
    amount: float
    summary: str
    ctx: dict[str, Any] | None = None


def corpus_titles(corpus_dir: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for f in sorted(corpus_dir.glob("*.md")):
        head = f.read_text(encoding="utf-8").split("---")
        if len(head) > 2:
            meta = dict(
                (k.strip(), v.strip().strip('"'))
                for k, v in (ln.split(":", 1) for ln in head[1].splitlines() if ":" in ln)
            )
            out[meta.get("source", f.stem)] = meta.get("title", f.stem)
    return out


def _simulated_rag(
    scenario: str, bundle: ModelBundle, titles: dict[str, str], rng: random.Random
) -> AgentResult:
    """Same reason grammar and evidence shape as app.agents.rag.RagAgent.run."""
    fraud = scenario != "normal"
    if fraud:
        max_f, max_l = rng.uniform(0.6, 0.93), rng.uniform(0.3, 0.6)
        red = rng.choice([1, 2, 2, 3, 4])
    else:
        max_f, max_l = rng.uniform(0.25, 0.6), rng.uniform(0.55, 0.92)
        red = rng.choice([0, 0, 0, 1])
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
    srcs = [s for s, _ in RELEVANT_SECTIONS[scenario]]
    policy = [{"title": titles.get(s, s), "red_flag": s != "RBI"} for s in dict.fromkeys(srcs)]
    return AgentResult(
        "rag",
        bundle.rag(rag_vector([max_f], [max_l], red)),
        rag_confidence(6, 5),
        reason,
        {
            "policy": policy,
            "max_sim_fraud": round(max_f, 3),
            "max_sim_legit": round(max_l, 3),
        },
    )


def generate_frame(customers: int, days: int, seed: int) -> tuple[pd.DataFrame, pd.DataFrame, dict]:
    from ml.data.synth_upi import generate
    from ml.train_all import train_graph

    df, meta = generate(customers, days, seed=seed)
    gfeat, _ = train_graph(df, set(meta["blacklist"]), meta["created"])
    F = build_feature_frame(df, receiver_graph=gfeat)
    return df, F, {"gfeat": gfeat, "blacklist": meta["blacklist"]}


def summaries_for(df: pd.DataFrame, F: pd.DataFrame) -> list[Record]:
    return [
        Record(
            str(t.scenario),
            int(t.is_fraud),
            str(t.type),
            float(t.amount),
            summarize(t.type, t.amount, f),
        )
        for t, f in zip(df.itertuples(index=False), F.to_dict("records"), strict=True)
    ]


def case_text(rec: Record, label: str, rng: random.Random, bank: int) -> str:
    """Matches app.services.cases.case_summary (what case_memory stores), with an optional note."""
    text = f"{label} case: {rec.summary}"
    if rng.random() < 0.6:
        text += f". Analyst note: {rng.choice(NOTES[rec.scenario][bank])}"
    return text


async def _agents(inp: AgentInput) -> dict[str, AgentResult]:
    b, c, n = await asyncio.gather(
        BehavioralAgent().run(inp), ContextAgent().run(inp), NetworkAgent().run(inp)
    )
    return {"behavioral": b, "context": c, "network": n}


warnings.filterwarnings("ignore", message="X does not have valid feature names")


def explanation_contexts(
    df: pd.DataFrame,
    F: pd.DataFrame,
    info: dict[str, Any],
    n: int,
    seed: int,
    *,
    artifacts_dir: str | None = None,
    corpus_dir: Path = ROOT / "ml" / "corpus",
) -> list[Record]:
    """`n` build_context() payloads, balanced across decisions and scenarios."""
    rng = random.Random(seed)
    # trained models score very confidently (few mid-range scores -> almost no STEP_UP); mixing in the
    # heuristic bundle and admin-tunable thresholds covers every decision the LLM will be asked about
    bundles: list[ModelBundle] = [HeuristicBundle()]
    if artifacts_dir:
        bundles.append(load_bundle(artifacts_dir))
    titles = corpus_titles(corpus_dir)
    gfeat = info["gfeat"]
    last_loc = df.groupby("sender")["location"].transform(lambda s: s.ffill().shift(1))
    rules_base = list(DEFAULT_RULES)
    bl_rule = {
        "name": "fiu_receiver_blacklist",
        "kind": "receiver_blacklist",
        "params": {"values": info["blacklist"]},
        "action": "REVIEW",
        "enabled": True,
    }
    # candidates: every fraud row (up to a cap per scenario) + a sample of normal rows
    idx: list[int] = []
    for sc in ALL_SCENARIOS:
        rows = np.flatnonzero(df["scenario"].values == sc)
        cap = n if sc == "normal" else max(n // 4, 50)
        idx.extend(rng.sample(list(rows), min(cap * 3 if sc == "normal" else cap, len(rows))))
    rng.shuffle(idx)
    feats_all = F.to_dict("records")
    by_decision: dict[str, list[Record]] = {"APPROVE": [], "STEP_UP": [], "REVIEW": []}
    loop = asyncio.new_event_loop()
    try:
        for i in idx:
            t = df.iloc[i]
            f = feats_all[i]
            txn = Txn(
                float(t.amount),
                str(t.type),
                float(t.ts),
                str(t.sender),
                str(t.receiver),
                t.get("location"),
                t.get("device_id"),
            )
            prev = last_loc.iloc[i]
            profile = {"locations": [prev]} if isinstance(prev, str) else {}
            bundle = rng.choice(bundles)
            settings = {
                **DEFAULT_SETTINGS,
                "approve_below": rng.uniform(0.2, 0.45),
                "review_at": rng.uniform(0.65, 0.97),
            }
            inp = AgentInput(
                txn,
                f,
                profile,
                gfeat.get(txn.sender, {}),
                gfeat.get(txn.receiver, {}),
                bundle,
                None,
            )
            res = loop.run_until_complete(_agents(inp))
            res["rag"] = _simulated_rag(str(t.scenario), bundle, titles, rng)
            base = bundle.base(f)
            s1 = bundle.stack_v1(base.scores)
            rules = rules_base + ([bl_rule] if rng.random() < 0.5 else [])
            rr = evaluate_rules(
                rules,
                sender=txn.sender,
                receiver=txn.receiver,
                amount=txn.amount,
                txn_type=txn.type,
                device_id=txn.device_id,
                velocity_1h=int(f.get("sender_txn_count_1h", 0)),
            )
            final = max(
                bundle.stack_v2(
                    s1,
                    base.scores,
                    {k: (r.score, r.confidence) for k, r in res.items()},
                ),
                rr.floor,
            )
            decision = decide(final, settings, rr.action)
            agents_out = [res[k].to_dict() for k in ("behavioral", "context", "rag", "network")]
            rules_out = [{"name": h.name, "action": h.action, "reason": h.reason} for h in rr.hits]
            ctx = build_context(
                decision,
                final,
                txn.amount,
                txn.type,
                base.shap_top,
                agents_out,
                rules_out,
            )
            bucket = by_decision[decision]
            if len(bucket) < n // 3 + 1:
                bucket.append(
                    Record(
                        str(t.scenario),
                        int(t.is_fraud),
                        txn.type,
                        txn.amount,
                        summarize(txn.type, txn.amount, f),
                        ctx,
                    )
                )
            if sum(len(v) for v in by_decision.values()) >= n:
                break
    finally:
        loop.close()
    out = [r for v in by_decision.values() for r in v][:n]
    rng.shuffle(out)
    return out


def words(text: str) -> int:
    return len(re.findall(r"\S+", text))
