"""Publish the live demo to a free Hugging Face Space.

    hf auth login                          # once, with a token that has WRITE access
    python deploy/demo/publish_space.py    # -> https://huggingface.co/spaces/<your-hf-name>/SentinelAI

What is uploaded:
  * the committed code only (`git archive HEAD`): nothing uncommitted, no local .env files
  * deploy/demo/Dockerfile and SPACE_README.md as the Space's Dockerfile and README.md
The Space then builds the image (training the bootstrap bundle) and starts the demo (first build: ~15 minutes).

Note: Hugging Face now hosts Docker Spaces on cpu-basic only with a PRO subscription.
The free route is Render: see render.yaml and the README section "Live demo".
"""

from __future__ import annotations

import argparse
import io
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path

from huggingface_hub import HfApi

ROOT = Path(__file__).resolve().parents[2]
SKIP_TOP = {"docs", ".github", ".vscode", ".env.selfhost"}
SKIP_SUFFIXES = (".pdf", ".jpg", ".jpeg", ".png")


def stage(dst: Path) -> None:
    tar = subprocess.run(
        ["git", "archive", "--format=tar", "HEAD"], cwd=ROOT, check=True, capture_output=True
    ).stdout
    with tarfile.open(fileobj=io.BytesIO(tar)) as tf:
        keep = [
            m
            for m in tf.getmembers()
            if m.name.split("/")[0] not in SKIP_TOP and not m.name.lower().endswith(SKIP_SUFFIXES)
        ]
        tf.extractall(dst, members=keep, filter="data")
    demo = ROOT / "deploy" / "demo"
    shutil.copy(demo / "Dockerfile", dst / "Dockerfile")
    shutil.copy(demo / "SPACE_README.md", dst / "README.md")
    print(f"staged commit {_head()}")


def _head() -> str:
    return subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, check=True, capture_output=True, text=True
    ).stdout.strip()


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--space", default="SentinelAI", help="Space name (default: SentinelAI)")
    args = ap.parse_args()

    api = HfApi()
    repo_id = f"{api.whoami()['name']}/{args.space}"
    api.create_repo(repo_id, repo_type="space", space_sdk="docker", exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        dst = Path(tmp)
        stage(dst)
        api.upload_folder(
            repo_id=repo_id,
            repo_type="space",
            folder_path=dst,
            commit_message=f"Deploy {_head()}",
        )
    host = repo_id.lower().replace("/", "-").replace("_", "-")
    print(f"Space page: https://huggingface.co/spaces/{repo_id}")
    print(f"App URL:    https://{host}.hf.space   (live once the build finishes)")


if __name__ == "__main__":
    main()
