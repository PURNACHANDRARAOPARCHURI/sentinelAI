"""Merged HF checkpoint -> GGUF for the llama.cpp server (the `llama` compose service).

    python -m ml.finetune.export_gguf --merged /tmp/sentinel-qwen3-4b --out /kaggle/working/artifacts/llm

Steps: clone llama.cpp (pinned tag) -> convert_hf_to_gguf.py (f16) -> build llama-quantize (CPU) ->
quantize Q4_K_M (~2.5 GB, same quantisation as the default model). If the build fails, falls back to a
direct q8_0 conversion (~4.3 GB, no compilation). `--server` also builds llama-server so the notebook
can evaluate the exact file that will be deployed. Writes llm_manifest.json with the sha256.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path

LLAMA_CPP_REPO = "https://github.com/ggml-org/llama.cpp"
DEFAULT_TAG = "b6500"


def sh(cmd: list[str], **kw: object) -> None:
    print("+", " ".join(cmd), flush=True)
    subprocess.run(cmd, check=True, **kw)  # noqa: S603 - fixed argv


# python deps of convert_hf_to_gguf.py (its own requirements file pins torch, so install only these)
CONVERT_DEPS = ["mistral-common", "sentencepiece", "protobuf"]


def ensure_llama_cpp(path: Path, tag: str) -> Path:
    sh([sys.executable, "-m", "pip", "install", "-q", *CONVERT_DEPS])
    if not (path / "convert_hf_to_gguf.py").exists():
        try:
            sh(
                [
                    "git",
                    "clone",
                    "--depth",
                    "1",
                    "--branch",
                    tag,
                    LLAMA_CPP_REPO,
                    str(path),
                ]
            )
        except subprocess.CalledProcessError:
            print(f"tag {tag} not found, using the default branch")
            sh(["git", "clone", "--depth", "1", LLAMA_CPP_REPO, str(path)])
    return path


def build(path: Path, targets: list[str]) -> Path:
    b = path / "build"
    sh(
        [
            "cmake",
            "-S",
            str(path),
            "-B",
            str(b),
            "-DCMAKE_BUILD_TYPE=Release",
            "-DGGML_NATIVE=OFF",
            "-DLLAMA_CURL=OFF",
            "-DLLAMA_BUILD_TESTS=OFF",
        ]
    )
    sh(
        [
            "cmake",
            "--build",
            str(b),
            "--config",
            "Release",
            "-j",
            str(os.cpu_count() or 2),
            "--target",
            *targets,
        ]
    )
    return b / "bin"


def sha256(p: Path) -> str:
    h = hashlib.sha256()
    with p.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def export(
    merged: Path,
    out: Path,
    name: str,
    quant: str,
    llama_dir: Path,
    tag: str,
    tmp: Path,
    server: bool,
) -> dict[str, object]:
    ensure_llama_cpp(llama_dir, tag)
    env = {
        **os.environ,
        "PYTHONPATH": str(llama_dir / "gguf-py") + os.pathsep + os.environ.get("PYTHONPATH", ""),
    }
    convert = [sys.executable, str(llama_dir / "convert_hf_to_gguf.py"), str(merged)]
    out.mkdir(parents=True, exist_ok=True)
    tmp.mkdir(parents=True, exist_ok=True)
    final = out / f"{name}-{quant}.gguf"
    try:
        bin_dir = build(llama_dir, ["llama-quantize", *(["llama-server"] if server else [])])
        f16 = tmp / f"{name}-f16.gguf"
        sh([*convert, "--outfile", str(f16), "--outtype", "f16"], env=env)
        sh([str(bin_dir / "llama-quantize"), str(f16), str(final), quant])
        f16.unlink(missing_ok=True)
    except (subprocess.CalledProcessError, FileNotFoundError) as e:
        print(f"quantize path failed ({e}); falling back to q8_0 conversion")
        quant = "Q8_0"
        final = out / f"{name}-{quant}.gguf"
        sh([*convert, "--outfile", str(final), "--outtype", "q8_0"], env=env)
    man = {
        "file": final.name,
        "quant": quant,
        "bytes": final.stat().st_size,
        "sha256": sha256(final),
        "llama_cpp_tag": tag,
        "created_at": datetime.now(UTC).isoformat(),
    }
    (out / "llm_manifest.json").write_text(json.dumps(man, indent=2))
    print(json.dumps(man, indent=2))
    return man


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--merged", required=True)
    ap.add_argument("--out", default="artifacts/llm")
    ap.add_argument("--name", default="sentinel-qwen3-4b")
    ap.add_argument("--quant", default="Q4_K_M")
    ap.add_argument("--llama-cpp", default="/tmp/llama.cpp")  # noqa: S108 - Kaggle scratch disk
    ap.add_argument("--tag", default=DEFAULT_TAG)
    ap.add_argument("--tmp", default="/tmp/gguf")  # noqa: S108 - Kaggle scratch disk
    ap.add_argument("--server", action="store_true", help="also build llama-server for evaluation")
    a = ap.parse_args()
    export(
        Path(a.merged),
        Path(a.out),
        a.name,
        a.quant,
        Path(a.llama_cpp),
        a.tag,
        Path(a.tmp),
        a.server,
    )


if __name__ == "__main__":
    main()
