"""Fine-tune the RAG embedder: BAAI/bge-small-en-v1.5 -> sentinel-bge-small (384-d, CLS pooling, L2 norm).

    python -m ml.finetune.train_embed --out artifacts/embed/sentinel-bge-small [--epochs 2]

What it learns: the payment-pattern language of this system. The RAG agent embeds
`app.agents.rag.summarize(...)` queries and compares them to (a) policy chunks and (b) case_memory
("fraud case: ... Analyst note: ..."). Stock bge-small has never seen that vocabulary.

Supervision (from the simulator's ground-truth scenario - no manual labels):
  every text gets the label of its scenario: pattern summaries (queries), case-memory texts with analyst
  notes, and the corpus sections relevant to that scenario (ml.finetune.scenarios.RELEVANT_SECTIONS).
  BatchAllTripletLoss with label-grouped batches pulls same-scenario texts together without the false
  in-batch negatives MultipleNegativesRankingLoss would create (many queries share a scenario).

Evaluation on a DIFFERENT simulator seed with the held-out analyst-note bank (unseen wording):
  rag_signal_roc_auc / pr_auc - (max sim to fraud memory) - (max sim to legit memory) vs is_fraud:
                                exactly the signal the RAG agent's model consumes
  case_scenario_acc@1         - nearest fraud-memory case has the query's scenario
  policy_recall@5, mrr@10     - a relevant corpus section is retrieved (dense only)
Reported for the base model, the fine-tuned model and the exported ONNX file (parity).

Output dir: model.onnx (pooling + normalisation inside the graph), tokenizer.json, embedder.json, report.json
-> set EMBED_MODEL_DIR to it (compose mounts ./artifacts), then re-embed: `make reembed`.
"""

from __future__ import annotations

import argparse
import json
import random
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np

from ml.finetune.scenarios import (
    ALL_SCENARIOS,
    RELEVANT_SECTIONS,
    ROOT,
    Record,
    case_text,
    generate_frame,
    summaries_for,
)

BASE = "BAAI/bge-small-en-v1.5"
Encoder = Callable[[list[str]], np.ndarray]


# ------------------------------------------------------------------------------------------------ data
def corpus_chunks(corpus_dir: Path) -> list[dict[str, Any]]:
    from ml.scripts.ingest_policies import chunk, parse

    out = []
    for f in sorted(corpus_dir.glob("*.md")):
        meta, body = parse(f)
        for sec, text in chunk(body):
            rel = [
                sc
                for sc, pairs in RELEVANT_SECTIONS.items()
                if any(meta["source"] == s and sec.startswith(p) for s, p in pairs)
            ]
            out.append(
                {
                    "source": meta["source"],
                    "section": sec,
                    "text": text,
                    "scenarios": rel,
                }
            )
    return out


def records(customers: int, days: int, seed: int) -> list[Record]:
    df, F, _ = generate_frame(customers, days, seed)
    return summaries_for(df, F)


def unique_by_scenario(recs: list[Record], cap: int, rng: random.Random) -> dict[str, list[Record]]:
    out: dict[str, list[Record]] = {}
    for sc in ALL_SCENARIOS:
        seen: dict[str, Record] = {}
        for r in recs:
            if r.scenario == sc and r.summary not in seen:
                seen[r.summary] = r
        vals = list(seen.values())
        rng.shuffle(vals)
        out[sc] = vals[:cap]
    return out


def training_texts(
    recs: list[Record], chunks: list[dict[str, Any]], rng: random.Random, cap: int
) -> list[tuple[str, int]]:
    lab = {sc: i for i, sc in enumerate(ALL_SCENARIOS)}
    by = unique_by_scenario(recs, cap, rng)
    rows: list[tuple[str, int]] = []
    for sc, rs in by.items():
        label = "legit" if sc == "normal" else "fraud"
        for r in rs:
            rows.append((r.summary, lab[sc]))  # RAG query form
            rows.append((case_text(r, label, rng, bank=0), lab[sc]))  # case_memory form
        rel = [c for c in chunks if sc in c["scenarios"]]
        for _ in range(max(len(rs) // 4, len(rel))):  # oversample the (few) relevant policy chunks
            if rel:
                rows.append((rng.choice(rel)["text"], lab[sc]))
    rng.shuffle(rows)
    return rows


def policy_triplets(
    recs: list[Record], chunks: list[dict[str, Any]], rng: random.Random, cap: int
) -> list[tuple[str, str, str, int]]:
    """(query, relevant section, hard negative = a section relevant to ANOTHER scenario, label).
    Explicit negatives: no in-batch false negatives even though many queries share a scenario."""
    lab = {sc: i for i, sc in enumerate(ALL_SCENARIOS)}
    out = []
    for sc, rs in unique_by_scenario(recs, cap, rng).items():
        pos = [c for c in chunks if sc in c["scenarios"]]
        neg = [c for c in chunks if c["scenarios"] and sc not in c["scenarios"]]
        if not pos or not neg:
            continue
        for r in rs:
            out.append((r.summary, rng.choice(pos)["text"], rng.choice(neg)["text"], lab[sc]))
    rng.shuffle(out)
    return out


# ------------------------------------------------------------------------------------------------ eval
def evaluate(
    enc: Encoder,
    test: list[Record],
    memory: list[Record],
    chunks: list[dict[str, Any]],
    seed: int,
) -> dict[str, Any]:
    from sklearn.metrics import average_precision_score, roc_auc_score

    rng = random.Random(seed)
    by_q = unique_by_scenario(test, 150, rng)
    queries = [r for rs in by_q.values() for r in rs]
    by_m = unique_by_scenario(memory, 120, rng)
    mem_f = [r for sc, rs in by_m.items() if sc != "normal" for r in rs]
    mem_l = by_m["normal"]
    qv = enc([r.summary for r in queries])
    fv = enc([case_text(r, "fraud", rng, bank=1) for r in mem_f])
    lv = enc([case_text(r, "legit", rng, bank=1) for r in mem_l])
    sf, sl = qv @ fv.T, qv @ lv.T
    signal = sf.max(1) - sl.max(1)
    y = np.array([r.is_fraud for r in queries])
    fq = [i for i, r in enumerate(queries) if r.is_fraud]
    acc = np.mean([mem_f[int(sf[i].argmax())].scenario == queries[i].scenario for i in fq]) if fq else 0.0

    cv = enc([c["text"] for c in chunks])
    sp = qv @ cv.T
    rec5, mrr = [], []
    for i, r in enumerate(queries):
        rel = {j for j, c in enumerate(chunks) if r.scenario in c["scenarios"]}
        if not rel:
            continue
        order = list(np.argsort(-sp[i]))
        rank = next((k for k, j in enumerate(order) if j in rel), 999)
        rec5.append(rank < 5)
        mrr.append(1.0 / (rank + 1) if rank < 10 else 0.0)
    return {
        "queries": len(queries),
        "memory_fraud": len(mem_f),
        "memory_legit": len(mem_l),
        "rag_signal_roc_auc": round(float(roc_auc_score(y, signal)), 4),
        "rag_signal_pr_auc": round(float(average_precision_score(y, signal)), 4),
        "case_scenario_acc@1": round(float(acc), 4),
        "policy_recall@5": round(float(np.mean(rec5)), 4) if rec5 else None,
        "policy_mrr@10": round(float(np.mean(mrr)), 4) if mrr else None,
    }


def st_encoder(model: Any) -> Encoder:
    def enc(texts: list[str]) -> np.ndarray:
        return np.asarray(
            model.encode(texts, batch_size=64, normalize_embeddings=True, show_progress_bar=False)
        )

    return enc


# ------------------------------------------------------------------------------------------------ export
def export_onnx(model: Any, out: Path, name: str) -> None:
    """CLS pooling + L2 normalisation baked into the graph -> the runtime only tokenises and runs."""
    import torch

    model = model.to("cpu")  # export on CPU: sample inputs and weights must share a device
    bert = model[0].auto_model.eval()
    tok = model.tokenizer
    max_len = int(getattr(model, "max_seq_length", 512) or 512)

    class Pooled(torch.nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.bert = bert

        def forward(self, input_ids: Any, attention_mask: Any, token_type_ids: Any) -> Any:
            h = self.bert(
                input_ids=input_ids,
                attention_mask=attention_mask,
                token_type_ids=token_type_ids,
            )[0][:, 0]
            return torch.nn.functional.normalize(h, p=2, dim=1)

    out.mkdir(parents=True, exist_ok=True)
    d = tok(
        ["export sample", "a second, longer export sample"],
        padding=True,
        return_tensors="pt",
    )
    args = (d["input_ids"], d["attention_mask"], d["token_type_ids"])
    kw: dict[str, Any] = {
        "input_names": ["input_ids", "attention_mask", "token_type_ids"],
        "output_names": ["embedding"],
        "dynamic_axes": {
            "input_ids": {0: "batch", 1: "seq"},
            "attention_mask": {0: "batch", 1: "seq"},
            "token_type_ids": {0: "batch", 1: "seq"},
            "embedding": {0: "batch"},
        },
        "opset_version": 17,
    }
    with torch.no_grad():
        try:
            torch.onnx.export(Pooled(), args, str(out / "model.onnx"), dynamo=False, **kw)
        except TypeError:  # torch < 2.5 has no `dynamo` argument
            torch.onnx.export(Pooled(), args, str(out / "model.onnx"), **kw)
    tok.save_pretrained(str(out))  # tokenizer.json (+ vocab) for the `tokenizers` runtime
    (out / "embedder.json").write_text(
        json.dumps(
            {
                "name": name,
                "base": BASE,
                "dim": int(
                    getattr(
                        model,
                        "get_embedding_dimension",
                        model.get_sentence_embedding_dimension,
                    )()
                ),
                "pooling": "cls",
                "normalize": True,
                "max_length": max_len,
                "pad_id": int(tok.pad_token_id or 0),
                "pad_token": tok.pad_token or "[PAD]",
                "created_at": datetime.now(UTC).isoformat(),
            },
            indent=2,
        )
    )


def onnx_encoder(path: Path) -> Encoder:
    import sys

    sys.path.insert(0, str(ROOT / "backend"))
    from app.adapters.embeddings import OnnxDenseEmbedder

    e = OnnxDenseEmbedder(str(path), threads=2)
    return lambda texts: np.asarray(e.dense(texts))


# ------------------------------------------------------------------------------------------------ main
def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "artifacts" / "embed" / "sentinel-bge-small"))
    ap.add_argument("--base", default=BASE)
    ap.add_argument("--customers", type=int, default=2500)
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--cap", type=int, default=600, help="unique summaries per scenario")
    ap.add_argument("--epochs", type=float, default=2)
    ap.add_argument("--batch", type=int, default=64)
    ap.add_argument("--lr", type=float, default=3e-5)
    ap.add_argument("--max-steps", type=int, default=-1)
    ap.add_argument("--margin", type=float, default=0.2)
    ap.add_argument("--seed", type=int, default=13)
    ap.add_argument("--name", default="sentinel-bge-small")
    a = ap.parse_args()

    from datasets import Dataset
    from sentence_transformers import (
        SentenceTransformer,
        SentenceTransformerTrainer,
        SentenceTransformerTrainingArguments,
        losses,
    )

    try:
        from sentence_transformers.sentence_transformer.training_args import (
            BatchSamplers,
        )
    except ImportError:  # sentence-transformers < 5.x
        from sentence_transformers.training_args import BatchSamplers

    rng = random.Random(a.seed)
    t0 = time.time()
    chunks = corpus_chunks(ROOT / "ml" / "corpus")
    train_recs = records(a.customers, a.days, a.seed)
    test_recs = records(max(a.customers // 3, 600), a.days, a.seed + 1000)
    mem_recs = records(max(a.customers // 3, 600), a.days, a.seed + 2000)
    rows = training_texts(train_recs, chunks, rng, a.cap)
    trip = policy_triplets(train_recs, chunks, rng, a.cap)
    print(
        f"data: {len(rows)} clustering texts, {len(trip)} policy triplets, {len(chunks)} corpus chunks "
        f"({time.time() - t0:.0f}s)"
    )

    base = SentenceTransformer(a.base)
    rep: dict[str, Any] = {"base_model": a.base, "training_texts": len(rows)}
    rep["base"] = evaluate(st_encoder(base), test_recs, mem_recs, chunks, a.seed)
    print("base:", rep["base"])

    model = SentenceTransformer(a.base)
    ds = {
        "cluster": Dataset.from_dict({"sentence": [t for t, _ in rows], "label": [lab for _, lab in rows]}),
        "policy": Dataset.from_dict(
            {
                "anchor": [t[0] for t in trip],
                "positive": [t[1] for t in trip],
                "negative": [t[2] for t in trip],
                "label": [t[3] for t in trip],  # only used by the label-grouped sampler
            }
        ),
    }
    out = Path(a.out)
    args = SentenceTransformerTrainingArguments(
        output_dir=str(out.parent / f".{out.name}-ckpt"),
        num_train_epochs=a.epochs,
        max_steps=a.max_steps,
        per_device_train_batch_size=a.batch,
        learning_rate=a.lr,
        warmup_ratio=0.1,
        batch_sampler=BatchSamplers.GROUP_BY_LABEL,
        save_strategy="no",
        logging_steps=20,
        report_to="none",
        seed=a.seed,
    )
    loss = {
        "cluster": losses.BatchAllTripletLoss(model),
        "policy": losses.TripletLoss(
            model,
            distance_metric=losses.TripletDistanceMetric.COSINE,
            triplet_margin=a.margin,
        ),
    }
    trainer = SentenceTransformerTrainer(model=model, args=args, train_dataset=ds, loss=loss)
    t1 = time.time()
    trainer.train()
    rep["train_minutes"] = round((time.time() - t1) / 60, 1)
    rep["finetuned"] = evaluate(st_encoder(model), test_recs, mem_recs, chunks, a.seed)
    print("finetuned:", rep["finetuned"])

    export_onnx(model, out, a.name)
    probe = [r.summary for r in test_recs[:64]]
    a_st, a_ox = st_encoder(model)(probe), onnx_encoder(out)(probe)
    rep["onnx_parity_min_cosine"] = round(float(np.min(np.sum(a_st * a_ox, axis=1))), 6)
    rep["onnx"] = evaluate(onnx_encoder(out), test_recs, mem_recs, chunks, a.seed)
    rep["delta"] = {
        k: round(rep["finetuned"][k] - rep["base"][k], 4)
        for k in rep["base"]
        if isinstance(rep["base"][k], float) and isinstance(rep["finetuned"].get(k), float)
    }
    # deployment gate (same idea as the stacker gate): ship only if neither retrieval task regresses
    b, f = rep["base"], rep["finetuned"]
    rep["recommended"] = bool(
        f["rag_signal_pr_auc"] >= b["rag_signal_pr_auc"] - 0.005
        and (f["policy_recall@5"] or 0) >= (b["policy_recall@5"] or 0) - 0.01
    )
    (out / "report.json").write_text(json.dumps(rep, indent=2))
    print(json.dumps(rep, indent=2))
    print(
        "RECOMMENDED: use it (set EMBED_MODEL_DIR)"
        if rep["recommended"]
        else "NOT recommended: keep stock bge-small"
    )
    assert rep["onnx_parity_min_cosine"] > 0.999, "ONNX export does not match the trained model"


if __name__ == "__main__":
    main()
