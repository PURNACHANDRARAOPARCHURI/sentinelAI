"""One-off graph feature rebuild (same code as the 60 s graph-worker).

python -m ml.scripts.build_graph_features
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "backend"))

from app.adapters.registry import build_adapters  # noqa: E402
from app.graph.job import GraphJob  # noqa: E402


async def main() -> None:
    a = build_adapters(direct=True)
    print(await GraphJob(a).run_once())
    await a.hot.close()
    await a.db.close()


if __name__ == "__main__":
    asyncio.run(main())
