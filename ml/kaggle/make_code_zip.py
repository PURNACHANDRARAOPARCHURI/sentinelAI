"""Package the repository for Kaggle (upload as a private Dataset named `sentinelai-code`).

    python ml/kaggle/make_code_zip.py            -> dist/sentinelai-code.zip

Excludes virtualenvs, node_modules, data, artifacts, caches and secrets (.env).
"""

from __future__ import annotations

import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
EXCLUDE_DIRS = {
    ".venv",
    "venv",
    "node_modules",
    "artifacts",
    "dist",
    "mlruns",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".git",
    ".vscode",
    "playwright-report",
    "DockerDesktopWSL",
}
EXCLUDE_FILES = {".env"}
# local data folders (datasets, spools) - but NOT the ml/data source package (simulator + loaders)
DATA_DIRS_KEPT = {("ml", "data")}
INCLUDE_TOP = {
    "backend",
    "ml",
    "docs",
    "Makefile",
    "README.md",
    "docker-compose.yml",
    ".env.example",
}


def main() -> None:
    out = ROOT / "dist" / "sentinelai-code.zip"
    out.parent.mkdir(exist_ok=True)
    n = 0
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as z:
        for top in sorted(INCLUDE_TOP):
            p = ROOT / top
            if not p.exists():
                continue
            files = [p] if p.is_file() else [f for f in p.rglob("*") if f.is_file()]
            for f in files:
                rel = f.relative_to(ROOT)
                data_dir = any(
                    part == "data" and tuple(rel.parts[: i + 1]) not in DATA_DIRS_KEPT
                    for i, part in enumerate(rel.parts[:-1])
                )
                if (
                    data_dir
                    or set(rel.parts) & EXCLUDE_DIRS
                    or f.name in EXCLUDE_FILES
                    or f.suffix in {".pyc", ".parquet", ".gguf", ".onnx", ".safetensors"}
                ):
                    continue
                z.write(f, Path("sentinelai") / rel)
                n += 1
    with zipfile.ZipFile(out) as z:
        names = set(z.namelist())
    for must in (
        "sentinelai/ml/data/synth_upi.py",
        "sentinelai/ml/finetune/train_llm.py",
    ):
        assert must in names, f"{must} missing from the zip"
    print(
        f"wrote {out} ({n} files, {out.stat().st_size / 1024:.0f} KB) - upload it as Kaggle dataset 'sentinelai-code'"
    )


if __name__ == "__main__":
    main()
