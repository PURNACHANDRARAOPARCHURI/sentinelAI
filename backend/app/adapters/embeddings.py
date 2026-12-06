"""Embedders (ONNX, CPU).

* FastEmbedder      - fastembed: BAAI/bge-small-en-v1.5 dense (384) + Qdrant/bm25 sparse
                      or, when EMBED_MODEL_DIR is set, the fine-tuned sentinel-bge-small dense model
                      (OnnxDenseEmbedder) + the same bm25 sparse model
* OnnxDenseEmbedder - any exported dir with model.onnx (pooling + L2 norm inside) + tokenizer.json +
                      embedder.json, produced by ml/finetune/train_embed.py
* HashEmbedder      - deterministic, dependency-free (tests / DATA_BACKEND=memory)

Every embedder exposes `model_id`; vectors from different models are not comparable, so ingest records it
(policy checksum) and the bundle manifest records the one its RAG model was trained with.
"""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

import numpy as np

DENSE_MODEL = "BAAI/bge-small-en-v1.5"
SPARSE_MODEL = "Qdrant/bm25"
DENSE_DIM = 384


@dataclass
class SparseVec:
    indices: list[int]
    values: list[float]


class Embedder(Protocol):
    model_id: str

    def dense(self, texts: list[str]) -> list[list[float]]: ...
    def sparse(self, texts: list[str]) -> list[SparseVec]: ...
    def sparse_query(self, text: str) -> SparseVec: ...


class OnnxDenseEmbedder:
    """Fine-tuned dense model exported by ml/finetune/train_embed.py (runtime: onnxruntime + tokenizers,
    both already fastembed dependencies - no torch in the API image)."""

    def __init__(self, model_dir: str, threads: int = 1) -> None:
        import onnxruntime as ort
        from tokenizers import Tokenizer

        d = Path(model_dir)
        man = json.loads((d / "embedder.json").read_text(encoding="utf-8"))
        if int(man.get("dim", DENSE_DIM)) != DENSE_DIM:
            raise ValueError(f"{d}: dim {man.get('dim')} != collection dim {DENSE_DIM}")
        self.model_id = str(man["name"])
        self.tok = Tokenizer.from_file(str(d / "tokenizer.json"))
        self.tok.enable_truncation(int(man.get("max_length", 512)))
        self.tok.enable_padding(
            pad_id=int(man.get("pad_id", 0)), pad_token=str(man.get("pad_token", "[PAD]"))
        )
        so = ort.SessionOptions()
        so.intra_op_num_threads = threads
        self.sess = ort.InferenceSession(str(d / "model.onnx"), so, providers=["CPUExecutionProvider"])
        self.inputs = {i.name for i in self.sess.get_inputs()}

    def dense(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for i in range(0, len(texts), 16):
            enc = self.tok.encode_batch(texts[i : i + 16])
            feeds = {
                "input_ids": np.array([e.ids for e in enc], dtype=np.int64),
                "attention_mask": np.array([e.attention_mask for e in enc], dtype=np.int64),
            }
            if "token_type_ids" in self.inputs:
                feeds["token_type_ids"] = np.array([e.type_ids for e in enc], dtype=np.int64)
            out.extend(self.sess.run(None, feeds)[0].tolist())
        return out


class FastEmbedder:
    def __init__(self, dense_dir: str | None = None) -> None:
        from fastembed import SparseTextEmbedding

        self._custom: OnnxDenseEmbedder | None = None
        if dense_dir:
            self._custom = OnnxDenseEmbedder(dense_dir)
            self.model_id = self._custom.model_id
        else:
            from fastembed import TextEmbedding

            self._dense = TextEmbedding(DENSE_MODEL, threads=1)
            self.model_id = DENSE_MODEL
        self._sparse = SparseTextEmbedding(SPARSE_MODEL)

    def dense(self, texts: list[str]) -> list[list[float]]:
        if self._custom is not None:
            return self._custom.dense(texts)
        return [v.tolist() for v in self._dense.embed(texts, batch_size=16)]

    def sparse(self, texts: list[str]) -> list[SparseVec]:
        return [SparseVec(e.indices.tolist(), e.values.tolist()) for e in self._sparse.embed(texts)]

    def sparse_query(self, text: str) -> SparseVec:
        e = next(iter(self._sparse.query_embed(text)))
        return SparseVec(e.indices.tolist(), e.values.tolist())


class HashEmbedder:
    """Deterministic, dependency-free embedder for unit tests (DATA_BACKEND=memory)."""

    model_id = "hash-384"

    def _vec(self, text: str) -> list[float]:
        v = np.zeros(DENSE_DIM, dtype=np.float32)
        for tok in text.lower().split():
            h = int(hashlib.md5(tok.encode(), usedforsecurity=False).hexdigest(), 16)
            v[h % DENSE_DIM] += 1.0
        n = np.linalg.norm(v)
        return (v / n if n else v).tolist()

    def dense(self, texts: list[str]) -> list[list[float]]:
        return [self._vec(t) for t in texts]

    def sparse(self, texts: list[str]) -> list[SparseVec]:
        return [self.sparse_query(t) for t in texts]

    def sparse_query(self, text: str) -> SparseVec:
        counts: dict[int, float] = {}
        for tok in text.lower().split():
            idx = int(hashlib.md5(tok.encode(), usedforsecurity=False).hexdigest(), 16) % 100_000
            counts[idx] = counts.get(idx, 0.0) + 1.0
        return SparseVec(list(counts), list(counts.values()))
