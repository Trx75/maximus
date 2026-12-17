"""Fetch Whisper weights into the app's own model directory — by hand, never by itself.

The product refuses to download a speech model while it runs (``voice/whisper.py`` passes
``local_files_only=True`` for exactly that reason), so the weights have to arrive some other
way. This is that way: a command you type, that says what it is about to pull and where, and
that stops if the size is not one the product knows.

    uv run --project backend python scripts/fetch-asr-model.py base
    uv run --project backend python scripts/fetch-asr-model.py base --list

The weights come from the CTranslate2 conversions published by Systran, which is what
faster-whisper loads; a Hugging Face ``*.pt`` checkpoint would not work here at all. They land
under the data directory next to the database, not in the shared Hugging Face cache, so a
portable build finds its model where it keeps everything else.
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from maximus.config import load_config  # noqa: E402
from maximus.voice.whisper import (  # noqa: E402
    KNOWN_MODELS,
    WhisperError,
    model_present,
    models_dir,
)


def human(size: int) -> str:
    return f"{size / 1024 / 1024:.1f} MB"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "model",
        nargs="?",
        help=f"one of: {', '.join(KNOWN_MODELS)}",
    )
    parser.add_argument("--list", action="store_true", help="show what is already on disk")
    parser.add_argument("--force", action="store_true", help="re-download weights that are present")
    args = parser.parse_args()

    config = load_config()
    root = models_dir(config.paths.data_dir)

    if args.list or args.model is None:
        print(f"model directory: {root}")
        for name, size in KNOWN_MODELS.items():
            here = model_present(name, data_dir=config.paths.data_dir)
            print(f"  {name:<9} {size:>8}  {'present' if here else 'not downloaded'}")
        if args.model is None:
            print("\nnaming a size downloads it: fetch-asr-model.py base")
        return 0

    if args.model not in KNOWN_MODELS:
        print(f"unknown size {args.model!r}; the product knows: {', '.join(KNOWN_MODELS)}")
        return 1

    if model_present(args.model, data_dir=config.paths.data_dir) and not args.force:
        print(f"{args.model} is already in {root} — --force to fetch it again")
        return 0

    try:
        from huggingface_hub import snapshot_download
    except ImportError:
        print(
            "huggingface_hub is not installed; it comes with the whisper extra: "
            "uv sync --extra whisper"
        )
        return 1

    repo = f"Systran/faster-whisper-{args.model}"
    print(f"downloading {repo} -> {root}  ({KNOWN_MODELS[args.model]}, over the network)")
    try:
        # cache_dir, not local_dir: faster-whisper resolves a size through the Hugging Face
        # cache layout, and writing a flat directory here would produce weights it cannot find.
        snapshot = Path(snapshot_download(repo_id=repo, cache_dir=str(root)))
    except Exception as exc:
        print(f"download failed: {exc}")
        return 1

    if not model_present(args.model, data_dir=config.paths.data_dir):
        print(f"the download finished but {root} has no resolvable model.bin for {args.model}")
        return 1

    # The snapshot entries are links into a content-addressed blob store, so the bytes this size
    # costs are the link targets — which is why the sum walks the snapshot of *this* size and
    # follows its links, rather than adding up every blob under the model directory. The latter
    # reported "1675.3 MB on disk" after fetching `medium` into a directory that also holds
    # `tiny` and `base`, where the size it just fetched is 1459.7 MB.
    total = sum(p.stat().st_size for p in snapshot.rglob("*") if p.is_file())
    print(f"ok: {args.model} in {root} ({human(total)} for this size)")
    print(f"set it with [voice] asr_engine = \"whisper\" and whisper_model = \"{args.model}\"")
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except WhisperError as exc:  # pragma: no cover - the fetch path should not need the loader
        print(f"{exc.code}: {exc.message}")
        raise SystemExit(1) from exc
