"""Fetch the embedder weights into the app's model directory, and stage a trimmed copy for a build.

Same standing rule as the two voice fetch scripts: the product never downloads a model while it
runs, and **a packaging script never downloads one either**. Weights arrive by a command a person
types, into the directory the product looks in, and ``scripts/package.ps1 -Rag`` copies them —
refusing a build machine that has not run this first.

    uv run --project backend python scripts/fetch-embedder-model.py
    uv run --project backend python scripts/fetch-embedder-model.py --list
    uv run --project backend python scripts/fetch-embedder-model.py --force

    uv run --project backend python scripts/fetch-embedder-model.py \
        --stage "<data>\\models\\rag" "dist\\sidecar-dir\\maximus-backend\\models\\rag"

``--stage`` is the part a bundle needs and a cache does not have. A Hugging Face cache stores a
model twice over: the bytes live in a content-addressed blob store and the snapshot directory holds
**links** into it. An installer payload cannot carry those links — NSIS copies files, and a link
pointing out of the payload points at nothing — and copying the tree with the links resolved into
real files writes the same 137 MB **three times**: measured 413,325,656 bytes for the whole tree
against **138,016,942** for the trimmed one this script stages. So only ``refs/``, ``trees/``,
``files_metadata.json`` and ``snapshots/**`` travel, and the destination is then loaded under
``HF_HUB_OFFLINE=1`` and asked for one vector: the staged tree is proven by this command, not
assumed. (That a load leaves the directory byte-for-byte untouched — nothing added, changed or
removed — is what lets a read-only program directory hold them; measured in
``scratch/rag-shipped-weights-probe.py``.)
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from maximus.config import Embedder, load_config  # noqa: E402
from maximus.rag import (  # noqa: E402
    EMBEDDER_MODELS,
    EmbedderSession,
    EmbedderUnavailable,
    cache_dir,
    package_present,
    weights_present,
)

#: What travels into a bundle, and what does not. ``blobs`` is the content-addressed store the
#: snapshots link into (its bytes are already counted at the snapshot path once links resolve);
#: ``.locks`` is download bookkeeping; ``CACHEDIR.TAG`` marks a cache for backup tools, and a
#: staged bundle is not a cache anyone backs up separately.
TRIM_KEEP = ("refs", "trees", "snapshots")
TRIM_KEEP_FILES = ("files_metadata.json",)
TRIM_DROP = ("blobs", ".locks", "CACHEDIR.TAG")


def human(size: int) -> str:
    return f"{size / 1024 / 1024:.1f} MB"


def tree_bytes(root: Path) -> int:
    return sum(p.stat().st_size for p in root.rglob("*") if p.is_file())


def trim_cache(src: Path, dst: Path) -> dict[str, int]:
    """Copy the snapshot-bearing half of a cache, resolving every link into real bytes."""
    copied = 0
    for repo in sorted(p for p in src.glob("models--*") if p.is_dir()):
        target = dst / repo.name
        for name in TRIM_KEEP:
            source = repo / name
            if not source.is_dir():
                continue
            for path in sorted(source.rglob("*")):
                if not path.is_file():
                    continue
                out = target / path.relative_to(repo)
                out.parent.mkdir(parents=True, exist_ok=True)
                # copyfile follows the link on purpose: the payload must hold bytes, not pointers.
                shutil.copyfile(path, out)
                copied += out.stat().st_size
        for name in TRIM_KEEP_FILES:
            source = repo / name
            if source.is_file():
                shutil.copyfile(source, target / name)
                copied += source.stat().st_size
    return {
        "copied_bytes": copied,
        "on_disk_bytes": tree_bytes(dst) if dst.exists() else 0,
        "source_bytes": tree_bytes(src),
    }


def load_offline(cache_root: Path, embed_model: Embedder) -> dict[str, object]:
    """Load and embed using only what is in ``cache_root`` — the network is closed off first."""
    os.environ["HF_HUB_OFFLINE"] = "1"
    probe_dir = Path(tempfile.mkdtemp(prefix="maximus-fetch-verify-"))
    try:
        # ``shipped_dir`` rather than ``data_dir``: the cache under test is a read-only staged tree,
        # and the writable data-directory slot is exactly what must stay empty for the proof to
        # mean anything.
        session = EmbedderSession(
            embed_model=embed_model,
            data_dir=probe_dir / "empty-data-dir",
            shipped_dir=cache_root,
        )
        started = time.perf_counter()
        vector = session.embed_query("maximus packaging verification")
        return {
            "ok": len(vector) > 0,
            "width": len(vector),
            "cache_used": str(session.cache_used),
            "weights_found": session.weights_found,
            "ms": round((time.perf_counter() - started) * 1000),
        }
    finally:
        shutil.rmtree(probe_dir, ignore_errors=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--list", action="store_true", help="show what is already on disk")
    parser.add_argument("--force", action="store_true", help="re-download weights that are present")
    parser.add_argument(
        "--cache-dir",
        type=Path,
        default=None,
        metavar="DIR",
        help="fetch somewhere other than the app's own model directory (a throwaway cache for a "
        "benchmark, most often; the product will not find weights put here)",
    )
    parser.add_argument(
        "--stage",
        type=Path,
        nargs=2,
        metavar=("SRC", "DST"),
        help="trim-copy an existing cache into a bundle directory and verify the copy loads "
        "offline; this is what scripts/package.ps1 -Rag calls",
    )
    args = parser.parse_args()

    config = load_config()
    model = config.rag.embed_model
    registry_name = EMBEDDER_MODELS[model]
    target = args.cache_dir or cache_dir(config.paths.data_dir)

    if args.stage:
        src, dst = args.stage
        if not weights_present(src, registry_name):
            print(f"no usable snapshot under {src} — nothing to stage")
            return 1
        if dst.exists() and any(dst.iterdir()):
            print(f"{dst} is not empty; refusing to stage into it")
            return 1
        dst.mkdir(parents=True, exist_ok=True)
        print(f"staging {src} -> {dst} (snapshots, refs, trees, metadata; links resolved)")
        counts = trim_cache(src, dst)
        print(
            "  staged {:,} bytes from a {:,}-byte cache; {:,} bytes on disk".format(
                counts["copied_bytes"], counts["source_bytes"], counts["on_disk_bytes"]
            )
        )
        result = load_offline(dst, model)
        print(f"  offline load: {json.dumps(result)}")
        if not result["ok"] or result.get("cache_used") != str(dst):
            print("the staged tree did not load from itself; the bundle would carry weights it "
                  "cannot find")
            return 1
        print(f"ok: {registry_name} staged in {dst} ({human(counts['on_disk_bytes'])})")
        return 0

    if args.list:
        roots = [cache_dir(config.paths.data_dir)]
        print(f"model directory: {roots[0]}")
        print(
            f"  {registry_name:<34} "
            f"{'present' if weights_present(roots[0], registry_name) else 'not downloaded'}"
        )
        return 0

    if not package_present():
        print("fastembed is not installed; it comes with the rag extra: uv sync --extra rag")
        return 1

    if weights_present(target, registry_name) and not args.force:
        print(f"{registry_name} is already in {target} — --force to fetch it again")
        return 0

    print(f"downloading {registry_name} -> {target} (over the network)")
    started = time.perf_counter()
    try:
        # ``target`` is a cache directory, and ``EmbedderSession`` takes a *data* directory and
        # builds ``<data>/models/rag`` from it — so the data directory that lands on this cache is
        # its grandparent, whichever spelling of the two the caller gave.
        session = EmbedderSession(embed_model=model, data_dir=target.parents[1])
        session.load()
        vector = session.embed_query("maximus fetch verification")
        session.close()
    except EmbedderUnavailable as exc:
        print(f"fetch failed: {exc}")
        return 1
    print(
        f"ok: {registry_name} in {target} ({human(tree_bytes(target))}, "
        f"{round(time.perf_counter() - started)} s, one {len(vector)}-dimensional vector)"
    )
    if not weights_present(target, registry_name):
        print("the download finished but this directory no longer resolves to a graph")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
