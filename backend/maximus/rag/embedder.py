"""The embedder tier: chunks in, vectors out, on this machine's CPU (ADR-161).

This is the only place the build reaches for ``fastembed``, and it reaches for it the way
``voice/tts_piper.py`` reaches for piper: ``find_spec`` answers "is the extra installed"
**without importing it** — importing fastembed pulls onnxruntime behind it, and paying that on
a startup probe to answer a question the settings panel can answer from the spec alone is worse
than the feature. The real import happens inside :meth:`EmbedderSession._load`, and a failure
there is an ``EmbedderUnavailable`` **sentence**, not a traceback at startup.

Two facts this file owns that nobody downstream can be trusted to remember:

* **The app's embedder name and fastembed's registry name are two spellings of one model.**
  ``config.Embedder`` is a literal this build chose (stable across settings files and
  collections); fastembed's registry spells the same model ``nomic-ai/nomic-embed-text-v1.5``,
  and the ``-Q`` sibling is the 0.13 GB quantized ONNX this build ships instructions for —
  measured against the full file's 0.52 GB, on a machine whose only GPU duty is the LLM
  somebody else's conversation already put there. One table maps them, and
  ``EMBEDDER_DIMENSIONS`` (``qdrant.py``) is pinned to the same keys so the collection's width
  and the vectors' width can never be spelled by two different lists.

* **nomic needs task prefixes, and fastembed does not add them for this model.** The registry's
  own description line says "Prefixes for queries/documents: necessary". Indexing without the
  document prefix and asking without the query prefix is a silent quality loss no test at the
  search layer would ever catch — so the prefixes are applied here, at the one boundary that
  sees both sides, and this sentence is their documentation.

* **Weights can come with the build, and then they are read where they stand** (ADR-164). An
  installed machine has no ``uv``, so a bundle that carries the library but not the weights has a
  switch that cannot be switched on: this module therefore searches the data directory *first*
  and the directory staged next to the frozen executable second, the same order
  ``voice/whisper.py`` uses, because a weight the person fetched deliberately should beat whatever
  a bundle happened to carry. That the staged copy can be **read without being copied again** is
  measured, not assumed: ``scratch/rag-shipped-weights-probe.py`` loaded a trimmed tree under
  ``HF_HUB_OFFLINE=1`` and took a before/after census of the directory — **added=none,
  changed=none, removed=none**, load 621 ms, one 768-wide vector in 17 ms. So nothing here
  duplicates 131 MB into the data directory, and a read-only program directory is fine.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Sequence
from dataclasses import dataclass, field
from importlib.util import find_spec
from pathlib import Path
from typing import Any

from ..config import Embedder
from .qdrant import EMBEDDER_DIMENSIONS

#: The distribution the extra installs. Named once, checked by ``find_spec``, never imported at
#: module scope — the whole voice-tier door idiom, applied here.
IMPORT_NAME = "fastembed"

#: App name -> fastembed registry model name. The ``-Q`` half of the pair is deliberate: it is
#: the same nomic-embed-text-v1.5 model, quantized, 0.13 GB instead of 0.52 GB (both numbers
#: from fastembed's own registry entry, read off the installed package on 2026-11-08).
#:
#: The benchmark ran that quantized model against this person's real corpus, and its answer is
#: half and half. **Mechanical, proven:** the weights fetch once (7.28 s into an empty cache,
#: 1.51 s re-loaded), every vector is exactly **768** wide as ``EMBEDDER_DIMENSIONS`` promises,
#: and this machine's CPU embeds **2.4 chunks/s** at the shipped cap. **Quality, not proven:** a
#: three-document French micro-probe (``scratch/rag-embed-probe.py``, which exits 1 on purpose
#: and stays failing) put the query's three cosines inside **0.014** of each other — 0.550 /
#: 0.542 / 0.536 — and ranked the matching document *second*. One sample of three sentences is
#: not a benchmark, but their whole corpus is French, and fastembed's own registry entry for
#: this model describes it as **"English"** (multimodal text/image, 8 192-token truncation) —
#: read out of ``fastembed/text/pooled_embedding.py`` in the installed 0.9.1, not inferred.
#: Which is why the unquantized swap is *not* assumed to be the remedy: the two registry entries
#: are the same HF repository (``model.onnx`` 0.52 GB vs ``model_quantized.onnx`` 0.13 GB) with
#: word-for-word the same description and the same ``dim=768``, so if the weakness is the
#: language, the bigger file changes nothing. ADR-162/163 decide that on real queries; if they
#: decide it is the language, the change is a different ``Embedder`` member and a new row in
#: ``EMBEDDER_DIMENSIONS``, not a one-line suffix swap — and re-embedding the collection is what
#: any of that costs, which is why ``embed_model`` is restart-required in the first place.
EMBEDDER_MODELS: dict[Embedder, str] = {"nomic-embed-text-v1.5": "nomic-ai/nomic-embed-text-v1.5-Q"}

#: nomic's task prefixes, necessary per its own model card, applied nowhere else in the build.
_DOCUMENT_PREFIX = "search_document: "
_QUERY_PREFIX = "search_query: "

#: Where the weights live inside the person's data directory: ``<data>/models/rag``, the sibling
#: of ``models/whisper`` and ``models/piper``, so "the weights this machine has" is one directory
#: a person can look at rather than three spellings of three engines' caches. The level *below*
#: it is huggingface_hub's own cache layout, because that is the directory fastembed is handed and
#: it is what its loader reads.
MODEL_SUBPATH = ("models", "rag")

#: A directory that already holds the weights, named from outside: the same door
#: ``MAXIMUS_MODEL_DIR`` is for Whisper. It matters for the portable tree, which can be unpacked
#: anywhere, and for a probe that wants to ask about one bundle's weights specifically.
CACHE_DIR_ENV = "MAXIMUS_RAG_MODEL_DIR"


class EmbedderUnavailable(ValueError):
    """This machine cannot embed right now, in a sentence that names what to install or fetch."""


def package_present() -> bool:
    """Whether the retrieval extra is installed, without importing it.

    Same contract as ``tts_piper.package_present``: this answers the panel's question
    (ADR-162's row can say "the extra is not installed" before a person clicks anything) at the
    cost of a spec lookup, not of loading onnxruntime into every process that asks.
    """
    return find_spec(IMPORT_NAME) is not None


def cache_dir(data_dir: Path) -> Path:
    """The cache directory this data directory owns — the one that is writable."""
    return Path(data_dir).joinpath(*MODEL_SUBPATH)


def shipped_cache_dir() -> Path | None:
    """Weights that came *with the build*, staged next to the frozen executable.

    ``models\\rag`` beside ``maximus-backend.exe`` is the one location Tauri's resource layout
    guarantees, for the reason spelled out in ``voice/whisper.py``: the shell resolves the sidecar
    to its own folder, so that folder travels wherever the app is unpacked, and a weight staged
    anywhere else would have to be found by guessing where the person put the app.
    ``scripts/package.ps1 -Rag`` puts them there; nothing else does.

    ``None`` when there is nothing to look at, which is the normal case in a venv run: pretending
    otherwise would make a development machine report weights it does not have.
    """
    configured = os.environ.get(CACHE_DIR_ENV, "").strip()
    if configured:
        root = Path(configured)
        return root if root.is_dir() else None
    # PyInstaller sets `sys.frozen`; `sys.executable` is then the sidecar exe itself rather than
    # an interpreter somewhere else on the machine.
    if not getattr(sys, "frozen", False):
        return None
    root = Path(sys.executable).resolve().parent.joinpath(*MODEL_SUBPATH)
    return root if root.is_dir() else None


def cache_roots(data_dir: Path, shipped_dir: Path | None = None) -> tuple[Path, ...]:
    """Every directory that could hold the weights, in the order they are trusted.

    The data directory first — the person's own, writable, and the place a fetched weight lands —
    then the one that shipped with the build. Same order as ``voice/whisper.py``'s, for the same
    reason: a weight the person chose should beat whatever a bundle happened to carry.
    """
    roots = [cache_dir(data_dir)]
    if shipped_dir is not None:
        roots.append(Path(shipped_dir))
    elif (bundled := shipped_cache_dir()) is not None:
        roots.append(bundled)
    return tuple(roots)


def weights_present(root: Path, model_name: str) -> bool:
    """Whether ``root`` is a fastembed cache that already holds an ONNX graph.

    Deliberately not a name match on ``model_name``. The directory huggingface_hub builds is named
    for **fastembed's `hf` source repository**, not for the registry key, and for the model this
    build pins those are two different spellings: ``nomic-ai/nomic-embed-text-v1.5-Q`` caches under
    ``models--nomic-ai--nomic-embed-text-v1.5``, because the quantized and unquantized entries are
    *the same repository* whose files differ (``model_quantized.onnx`` against ``model.onnx``). A
    check keyed on the app's name would have looked in a directory that can never exist and
    reported the shipped weights as absent — the measured shape is in
    ``scratch/rag-shipped-weights-probe.py``.

    So: some repository folder, some resolved snapshot, an ``.onnx`` graph in it. With one member
    in ``config.Embedder`` there is exactly one thing that can answer true; ADR-163 makes it a
    second and then this check has to grow a name, which is the honest reading of what it is.
    A cache that resolves to nothing (an interrupted download) fails here and falls through to
    fastembed, whose failure is the sentence below.
    """
    root = Path(root)
    return any(
        any((snapshot / "onnx").glob("*.onnx"))
        for folder in root.glob("models--*")
        for snapshot in (folder / "snapshots").glob("*")
    )


def resolve_cache_dir(
    data_dir: Path, model_name: str, shipped_dir: Path | None = None
) -> tuple[Path, bool]:
    """The cache directory to hand fastembed, and whether the weights were already found.

    The first root that already holds a graph wins; otherwise the **writable** root is returned,
    which is where a download lands. Returning the shipped directory when nothing is there would
    ask a program directory to receive 131 MB, so it cannot be the fallback even when it exists.
    """
    roots = cache_roots(data_dir, shipped_dir)
    for root in roots:
        if weights_present(root, model_name):
            return root, True
    return roots[0], False


@dataclass
class EmbedderSession:
    """One loaded (or not-yet-loaded) model, for one indexing run or one search.

    Lazy by construction: an indexing run wants the process's first seconds spent walking the
    corpus, and a search wants nothing at all when the database is unreachable. One session
    loads once and reuses the model for every batch of the run — the pooled counterpart of
    ``QdrantClient``'s per-use build, which is cheap because sockets are cheap and weights are
    not.
    """

    embed_model: Embedder
    data_dir: Path
    threads: int | None = None
    #: Weights that came with the build, when the caller already resolved them (a probe names the
    #: bundle it is asking about). Left ``None``, :func:`shipped_cache_dir` finds it from
    #: ``sys.executable``, which is the only way a frozen sidecar knows where it was unpacked.
    shipped_dir: Path | None = None
    #: What :meth:`load` actually used, for a report or a log line: the cache directory it handed
    #: fastembed, and whether a graph was already in it before this call.
    cache_used: Path | None = field(default=None, repr=False)
    weights_found: bool = field(default=False, repr=False)
    _model: Any = field(default=None, repr=False)

    def load(self) -> None:
        """Import and load the model, converting every failure into a named sentence.

        The weights are searched in the two places ADR-164 defined — ``<data_dir>/models/rag``
        first, then the ``models\\rag`` staged beside the executable — and the directory chosen is
        recorded on ``cache_used`` so a report can say where they came from rather than guessing.
        When neither holds a graph, the writable data-directory cache is handed over and fastembed
        downloads there: this code never fetches on its own initiative, it just leaves the door
        open in the one place a download can land.
        """
        if self._model is not None:
            return
        if not package_present():
            raise EmbedderUnavailable(
                f"retrieval needs the '{IMPORT_NAME}' extra, which this build does not carry — "
                f"install it with: uv sync --extra rag (from {Path(__file__).parents[2]})"
            )
        try:
            from fastembed import TextEmbedding
        except ImportError as exc:
            raise EmbedderUnavailable(
                f"the '{IMPORT_NAME}' extra is half-installed: the distribution is present "
                f"but importing it failed ({exc})"
            ) from exc
        model_name = EMBEDDER_MODELS[self.embed_model]
        root, found = resolve_cache_dir(self.data_dir, model_name, self.shipped_dir)
        self.cache_used = root
        self.weights_found = found
        try:
            self._model = TextEmbedding(
                model_name=model_name,
                cache_dir=str(root),
                # CPU, said in words: this build's machine has no GPU duty to spare (the GPU
                # already answers the LLM), and leaving the device on "auto" would let a
                # future machine quietly start a CUDA provider nobody asked for or measured.
                cuda=False,
                threads=self.threads,
            )
        except Exception as exc:
            # Broad on purpose, and narrow in effect: the realistic failures here are a
            # weight download that cannot happen (offline, Hugging Face blocked) and an
            # onnxruntime that will not start on this machine — neither is a class worth
            # naming, and both are the person's to fix from one sentence.
            searched = " or ".join(
                str(path) for path in cache_roots(self.data_dir, self.shipped_dir)
            )
            raise EmbedderUnavailable(
                f"the embedding model {model_name!r} could not be loaded on this machine "
                f"({type(exc).__name__}: {exc}) — its weights were not found ready in "
                f"{searched}"
            ) from exc

    def close(self) -> None:
        self._model = None

    def embed_documents(self, texts: Sequence[str]) -> list[list[float]]:
        """Vectors for chunks being **indexed** — the document prefix added here, once, here."""
        return self._embed(_prefixed(texts, _DOCUMENT_PREFIX))

    def embed_query(self, text: str) -> list[float]:
        """Vector for a **search** — the query prefix, the other half of nomic's contract."""
        vectors = self._embed([_QUERY_PREFIX + text])
        return vectors[0] if vectors else []

    def _embed(self, texts: Sequence[str]) -> list[list[float]]:
        if not texts:
            return []
        self.load()
        try:
            vectors = [vector.tolist() for vector in self._model.embed(texts)]
        except Exception as exc:
            raise EmbedderUnavailable(
                f"embedding {len(texts)} chunk(s) failed ({type(exc).__name__}: {exc})"
            ) from exc
        expected = EMBEDDER_DIMENSIONS[self.embed_model]
        for vector in vectors:
            if len(vector) != expected:
                raise EmbedderUnavailable(
                    f"the model {EMBEDDER_MODELS[self.embed_model]!r} answered with "
                    f"{len(vector)}-dimensional vectors, but collections are created at "
                    f"{expected} — refusing to mix widths"
                )
        return vectors


def _prefixed(texts: Sequence[str], prefix: str) -> list[str]:
    return [prefix + text for text in texts]
