"""Download the SenseVoice-Small ONNX model used to transcribe Btime video news.

Usage (from the repository root)::

    python -m scripts.download_asr_model
    python -m scripts.download_asr_model --endpoint https://hf-mirror.com

The files land in ``ASR_SENSEVOICE_MODEL_DIR`` (default ``models/sensevoice``).
``HF_ENDPOINT`` is honoured too, so a Hugging Face mirror can be used where
huggingface.co is slow or unreachable.
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import requests

from src.adapters.asr_sensevoice import HF_MODEL_REPO, MODEL_FILENAME, TOKENS_FILENAME, model_dir

DEFAULT_ENDPOINT = "https://huggingface.co"


def _download(url: str, target: Path) -> None:
    partial = target.with_suffix(target.suffix + ".part")
    with requests.get(url, stream=True, timeout=60) as response:
        response.raise_for_status()
        total = int(response.headers.get("Content-Length") or 0)
        done = 0
        with partial.open("wb") as handle:
            for block in response.iter_content(1 << 20):
                if not block:
                    continue
                handle.write(block)
                done += len(block)
                if total:
                    print(f"\r  {target.name}: {done * 100 // total}%", end="", flush=True)
    print()
    partial.replace(target)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--endpoint",
        default=os.getenv("HF_ENDPOINT") or DEFAULT_ENDPOINT,
        help="Hugging Face endpoint or mirror (default: HF_ENDPOINT or huggingface.co)",
    )
    parser.add_argument("--force", action="store_true", help="re-download existing files")
    args = parser.parse_args(argv)

    directory = model_dir()
    directory.mkdir(parents=True, exist_ok=True)
    base = f"{args.endpoint.rstrip('/')}/{HF_MODEL_REPO}/resolve/main"
    for filename in (TOKENS_FILENAME, MODEL_FILENAME):
        target = directory / filename
        if target.is_file() and target.stat().st_size > 0 and not args.force:
            print(f"  {target} already exists; skipped.")
            continue
        print(f"Downloading {filename} -> {target}")
        try:
            _download(f"{base}/{filename}", target)
        except requests.RequestException as exc:
            print(f"Download failed: {exc}", file=sys.stderr)
            return 1
    print(f"SenseVoice model ready in {directory}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
