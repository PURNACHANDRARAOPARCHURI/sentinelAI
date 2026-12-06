"""Chunk + embed + upsert the RAG policy corpus into Qdrant `policy_chunks` (idempotent).

    python -m ml.scripts.ingest_policies [--corpus ml/corpus] [--dry-run]

* corpus files: Markdown with a front-matter block (source, title, url, version, red_flag)
* chunks of ~300-500 tokens with 50-token overlap, split on section headings first
* checksum dedupe: unchanged documents are skipped (policy_docs.checksum); deterministic point ids
  (UUIDv5 of source|version|section|chunk#) make re-ingesting a pure upsert
* payload: {source, title, section, url, doc_version, text, red_flag} - no personal data
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import re
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))

from app.adapters.vector import point_id  # noqa: E402

TOKENS_PER_WORD = 1.3
MAX_TOK, MIN_TOK, OVERLAP_TOK = 450, 300, 50


def parse(path: Path) -> tuple[dict[str, Any], str]:
    raw = path.read_text(encoding="utf-8")
    meta: dict[str, Any] = {}
    m = re.match(r"^---\n(.*?)\n---\n(.*)$", raw, re.S)
    body = raw
    if m:
        for line in m.group(1).splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                meta[k.strip()] = v.strip().strip('"')
        body = m.group(2)
    meta["red_flag"] = str(meta.get("red_flag", "false")).lower() == "true"
    meta.setdefault("source", path.stem)
    meta.setdefault("title", path.stem.replace("_", " "))
    meta.setdefault("version", "1")
    return meta, body


def chunk(body: str) -> list[tuple[str, str]]:
    """Returns (section, text) chunks: section-aware, 300-450 tokens, 50-token overlap."""
    sections = re.split(r"\n(?=#{1,3} )", body.strip())
    out: list[tuple[str, str]] = []
    max_w, ov_w = int(MAX_TOK / TOKENS_PER_WORD), int(OVERLAP_TOK / TOKENS_PER_WORD)
    for sec in sections:
        lines = sec.strip().splitlines()
        if not lines:
            continue
        title = lines[0].lstrip("# ").strip() if lines[0].startswith("#") else "Overview"
        words = " ".join(lines[1:] if lines[0].startswith("#") else lines).split()
        if not words:
            continue
        i = 0
        while i < len(words):
            piece = words[i : i + max_w]
            out.append((title, f"{title}. " + " ".join(piece)))
            if i + max_w >= len(words):
                break
            i += max_w - ov_w
    # merge tiny trailing chunks into the previous one of the same section
    merged: list[tuple[str, str]] = []
    for sec, text in out:
        if merged and merged[-1][0] == sec and len(text.split()) * TOKENS_PER_WORD < MIN_TOK / 3:
            merged[-1] = (sec, merged[-1][1] + " " + text)
        else:
            merged.append((sec, text))
    return merged


def checksum(meta: dict[str, Any], body: str, model_id: str = "") -> str:
    """Document version + text + embedding model: switching the embedder (e.g. to the fine-tuned one)
    re-embeds every document, because vectors from different models are not comparable."""
    return hashlib.sha256(f"{meta.get('version')}|{model_id}|{body}".encode()).hexdigest()


def build_points(corpus: Path, embedder: Any, only: set[str] | None = None) -> list[dict[str, Any]]:
    pts: list[dict[str, Any]] = []
    mid = getattr(embedder, "model_id", "")
    for f in sorted(corpus.glob("*.md")):
        meta, body = parse(f)
        if only is not None and checksum(meta, body, mid) not in only:
            continue
        chunks = chunk(body)
        if not chunks:
            continue
        texts = [t for _, t in chunks]
        dense, sparse = embedder.dense(texts), embedder.sparse(texts)
        for n, ((sec, text), d, s) in enumerate(zip(chunks, dense, sparse, strict=True)):
            pts.append(
                {
                    "id": point_id(meta["source"], meta["version"], sec, str(n)),
                    "dense": d,
                    "sparse": s,
                    "payload": {
                        "source": meta["source"],
                        "title": meta["title"],
                        "section": sec,
                        "url": meta.get("url"),
                        "doc_version": meta["version"],
                        "text": text,
                        "red_flag": meta["red_flag"],
                        "checksum": checksum(meta, body, mid),
                        "embed_model": mid,
                    },
                }
            )
    return pts


async def ingest(corpus: Path, dry_run: bool = False, adapters: Any = None) -> dict[str, int]:
    """`adapters` is injected by seed_demo / dev_server; standalone runs build (and close) their own."""
    from sqlalchemy import select

    from app.adapters.registry import build_adapters
    from app.db.models import PolicyDoc

    owned = adapters is None
    a = adapters or build_adapters(direct=True)
    await a.vector.ensure_collections()
    docs = [(f, *parse(f)) for f in sorted(corpus.glob("*.md"))]
    sums = {checksum(m, b, getattr(a.embedder, "model_id", "")): (f, m, b) for f, m, b in docs}

    async def known(s: Any) -> set[str]:
        return set((await s.execute(select(PolicyDoc.checksum))).scalars())

    try:
        seen = await a.db.run(known, timeout_s=30)
    except Exception:  # noqa: BLE001 - no DB: ingest everything (upserts are idempotent anyway)
        seen = set()
    todo = {c for c in sums if c not in seen}
    pts = build_points(corpus, a.embedder, only=todo)
    if not dry_run and pts:
        for i in range(0, len(pts), 64):
            await a.vector.upsert_policy_chunks(pts[i : i + 64])

        async def record(s: Any) -> None:
            for c in todo:
                f, m, _ = sums[c]
                s.add(
                    PolicyDoc(
                        source=m["source"],
                        title=m["title"],
                        url=m.get("url"),
                        version=m["version"],
                        checksum=c,
                        chunk_count=sum(1 for p in pts if p["payload"]["checksum"] == c),
                    )
                )

        try:
            await a.db.run(record, timeout_s=30)
        except Exception as e:  # noqa: BLE001
            print(f"warning: policy_docs not updated ({e}; cause: {e.__cause__!r})")
    if owned:
        await a.vector.close()
        await a.db.close()
    return {
        "documents": len(docs),
        "new_or_changed": len(todo),
        "chunks_upserted": 0 if dry_run else len(pts),
    }


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--corpus", default=str(Path(__file__).resolve().parents[1] / "corpus"))
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()
    print(asyncio.run(ingest(Path(a.corpus), a.dry_run)))


if __name__ == "__main__":
    main()
