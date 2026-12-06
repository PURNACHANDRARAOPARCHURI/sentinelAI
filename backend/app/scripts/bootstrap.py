"""`make seed`: migrate -> (train bootstrap models if none) -> register -> seed demo data. Idempotent."""

from __future__ import annotations

import json
import os
import subprocess  # noqa: S404 - fixed argv
import sys
from pathlib import Path

from app.config import get_settings
from app.scripts import wait_and_migrate


def main() -> int:
    s = get_settings()
    wait_and_migrate.main()
    models = Path(s.artifacts_dir) / "models"
    current = models / "CURRENT"
    if not current.exists():
        print("no trained models found -> training the synth_upi bootstrap bundle (~2-4 min on CPU)")
        rc = subprocess.call(
            [
                sys.executable,
                "-m",
                "ml.train_all",
                "--dataset",
                "synth_upi",
                "--fast",  # noqa: S603
                "--data-root",
                "data/processed",
                "--out",
                str(models),
            ]
        )
        if rc != 0:
            print("training failed - the API will run on the heuristic bundle (degraded: models:heuristic)")
    if current.exists():
        version = current.read_text().strip()
        report = models / version / "report.json"
        metrics = json.loads(report.read_text()) if report.exists() else {}
        try:
            from ml.train_all import register

            os.environ.setdefault("DATABASE_DIRECT_URL", s.database_direct_url or "")
            register(
                version,
                {k: metrics.get(k) for k in ("dataset", "network_lift", "target_recall85_at_p80")}
                | {"final_stack": metrics.get("test", {}).get("final_stack")},
                None,
                promote=False,
            )
        except Exception as e:  # noqa: BLE001 - duplicate registration on re-run is fine
            print(f"model registry: {type(e).__name__}: {str(e)[:120]}")
    return subprocess.call([sys.executable, "-m", "ml.scripts.seed_demo"])  # noqa: S603


if __name__ == "__main__":
    sys.exit(main())
