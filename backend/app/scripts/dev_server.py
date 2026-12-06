"""Zero-dependency dev/e2e server: whole stack in ONE process on the in-memory adapters.

    python -m app.scripts.dev_server            # http://localhost:8000  (then: cd frontend && npm run dev)

* SQLite + fakeredis + in-process Qdrant (DATA_BACKEND=memory) - nothing to install or sign up for
* seeds the same demo data as `make seed` (users, 5k txns, mule ring, policies, case memory)
* runs the outbox-worker and graph-job loops in-process so execution status reaches COMPLETED
Not for production: state is lost on exit.
"""

from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path
from typing import Any

os.environ.setdefault("DATA_BACKEND", "memory")
os.environ.setdefault("LLM_PROVIDER", "none")
os.environ.setdefault("OUTBOX_WAKE_HOST", "127.0.0.1")
os.environ.setdefault("GRAPH_WAKE_HOST", "127.0.0.1")
os.environ.setdefault("OUTBOX_IDLE_MAX_S", "1")  # read at import time by the worker module
os.environ.setdefault("LOKY_MAX_CPU_COUNT", str(os.cpu_count() or 1))  # joblib: no `wmic` on Windows 11
os.environ.setdefault("SMTP_HOST", "127.0.0.1")  # built-in dev inbox (app.scripts.dev_inbox), not MailHog
ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT), str(ROOT / "backend")]


async def main() -> None:
    import uvicorn

    from app.adapters.registry import build_adapters
    from app.config import get_settings
    from app.db.models import Base
    from app.graph.job import GraphJob
    from app.main import create_app
    from app.workers.outbox_worker import OutboxWorker

    s = get_settings()
    if s.smtp_host in ("127.0.0.1", "localhost"):
        from app.scripts import dev_inbox

        try:
            await dev_inbox.start(s.smtp_port, 8025)
            print("  dev inbox (OTP SMS / e-mail): http://localhost:8025", flush=True)
        except OSError as e:  # port taken, e.g. a real MailHog is already running
            print(f"  dev inbox not started ({e}); using whatever listens on :{s.smtp_port}", flush=True)
    a = build_adapters(s)
    async with a.db.engine.begin() as c:
        await c.run_sync(Base.metadata.create_all)

    import ml.scripts.seed_demo as sd

    out = await sd.seed(int(os.environ.get("DEV_SEED_ROWS", "5000")), adapters=a)
    demo = out["demo"]
    print(
        f"\n  demo users: {', '.join(demo['users'])}  password: Sentinel@123"
        f"\n  customer account: {demo['customer_account']}   mule to test: {demo['mule_account_to_test']}"
        f"   normal receiver: {demo['normal_receiver']}\n",
        flush=True,
    )

    stop = asyncio.Event()
    worker = OutboxWorker(a, consumer="dev")
    job = GraphJob(a)

    async def graph_loop() -> None:
        while not stop.is_set():
            await asyncio.sleep(float(os.environ.get("DEV_GRAPH_INTERVAL_S", "15")))
            try:
                await job.run_once()
            except Exception as e:  # noqa: BLE001
                print("graph job:", e)

    app: Any = create_app(a)
    if frontend_dir := os.environ.get("FRONTEND_DIR"):  # public demo: React build + /api on one port
        from app.scripts.demo_site import with_frontend

        app = with_frontend(app, frontend_dir)
    port = int(os.environ.get("PORT", "8000"))
    host = os.environ.get("HOST", "127.0.0.1")
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning"))
    tasks = [asyncio.create_task(worker.run(stop)), asyncio.create_task(graph_loop())]
    try:
        await server.serve()
    finally:
        stop.set()
        for t in tasks:
            t.cancel()
        for close in (a.hot.close, a.vector.close, a.db.close):
            await close()


if __name__ == "__main__":
    asyncio.run(main())
