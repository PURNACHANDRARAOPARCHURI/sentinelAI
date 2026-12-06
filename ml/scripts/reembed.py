"""Re-embed everything in Qdrant with the CURRENT embedder (run after switching EMBED_MODEL_DIR).

    python -m ml.scripts.reembed            (make reembed)

1. policy_chunks: re-ingest (the checksum includes the embedder id, so every document is new)
2. case_memory : re-upsert every analyst-labelled case from Postgres (deterministic point ids -> overwrite)
Idempotent; safe to re-run. Then retrain (`make train`) so the RAG model is calibrated on the new space.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT), str(ROOT / "backend")]

from app.adapters.registry import build_adapters  # noqa: E402
from app.workers.scheduler import Jobs  # noqa: E402
from ml.scripts.ingest_policies import ingest  # noqa: E402


async def main() -> None:
    a = build_adapters(direct=True)
    try:
        print(f"embedder: {a.embedder.model_id}")
        print("policy_chunks:", await ingest(ROOT / "ml" / "corpus", adapters=a))
        n = await Jobs(a).case_memory_resync(since=datetime(1970, 1, 1, tzinfo=UTC))
        print(f"case_memory: {n} labelled cases re-embedded")
    finally:
        await a.vector.close()
        await a.db.close()


if __name__ == "__main__":
    asyncio.run(main())
