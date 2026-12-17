"""The embedder door and its two contracts, at fake depth (ADR-161).

No model is downloaded or run in this file — that is the benchmark's live tier, on purpose:
the offline tier must say what a machine *without* the extra says, and must pin the prefix
arithmetic and the width refusal that a live run would perform once and never assert again.
The fake ``fastembed`` is injected into ``sys.modules`` so the module's own lazy import is the
thing under test, door and all.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any, get_args

import pytest

from maximus.config import Embedder
from maximus.rag import embedder
from maximus.rag.embedder import (
    CACHE_DIR_ENV,
    EMBEDDER_MODELS,
    MODEL_SUBPATH,
    EmbedderSession,
    EmbedderUnavailable,
    cache_dir,
    cache_roots,
    package_present,
    resolve_cache_dir,
    shipped_cache_dir,
    weights_present,
)
from maximus.rag.qdrant import EMBEDDER_DIMENSIONS


class _FakeVectors(list[float]):
    """A vector with the one array method the session calls: ``tolist``."""

    def tolist(self) -> list[float]:
        return list(self)


class _FakeModel:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.embed_calls: list[list[str]] = []
        self.width = 768

    def embed(self, texts: list[str]) -> list[_FakeVectors]:
        self.embed_calls.append(list(texts))
        return [_FakeVectors([0.5] * self.width) for _ in texts]


@pytest.fixture()
def fake_fastembed(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[_FakeModel]]:
    """A stand-in module; the dict hands the created models back so calls can be inspected."""
    module = types.ModuleType("fastembed")
    created: list[_FakeModel] = []

    def factory(**kwargs: Any) -> _FakeModel:
        model = _FakeModel(**kwargs)
        created.append(model)
        return model

    module.TextEmbedding = factory  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fastembed", module)
    monkeypatch.setattr(embedder, "find_spec", lambda name: object())
    return {"created": created}


def test_the_three_embedder_names_are_one_list_spelled_three_times() -> None:
    """``Embedder``, ``EMBEDDER_MODELS`` and ``EMBEDDER_DIMENSIONS`` must name the same model.

    A collection created at one width and embedded at another is the quiet corruption all
    three tables exist to prevent; the pin fires the moment a fourth spelling drifts.
    """
    assert set(EMBEDDER_MODELS) == set(EMBEDDER_DIMENSIONS) == set(get_args(Embedder))


def test_the_pinned_registry_name_is_the_quantized_sibling() -> None:
    """The -Q file, not the full one: 0.13 GB on a CPU-only duty (the sizes are from
    fastembed's own registry; the benchmark is what says the quality holds)."""
    assert EMBEDDER_MODELS["nomic-embed-text-v1.5"] == "nomic-ai/nomic-embed-text-v1.5-Q"


def test_a_build_without_the_extra_says_what_to_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The door answers before the import: a missing extra is a sentence, never a traceback."""
    monkeypatch.setattr(embedder, "find_spec", lambda name: None)
    assert package_present() is False
    session = EmbedderSession(embed_model="nomic-embed-text-v1.5", data_dir=tmp_path)
    with pytest.raises(EmbedderUnavailable) as caught:
        session.load()
    assert "uv sync --extra rag" in str(caught.value)


def test_a_half_installed_extra_names_itself_as_half_installed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Distribution present, import broken: a different sentence, because it is a different fix."""
    module = types.ModuleType("fastembed")  # no TextEmbedding inside
    monkeypatch.setitem(sys.modules, "fastembed", module)
    monkeypatch.setattr(embedder, "find_spec", lambda name: object())
    session = EmbedderSession(embed_model="nomic-embed-text-v1.5", data_dir=tmp_path)
    with pytest.raises(EmbedderUnavailable) as caught:
        session.load()
    assert "half-installed" in str(caught.value)


def test_loading_is_lazy_one_time_and_cpu_pinned(
    tmp_path: Path, fake_fastembed: dict[str, list[_FakeModel]]
) -> None:
    """Constructing a session loads nothing; embedding loads once; every load says ``cuda=False``.

    The lazy half is what lets an indexing run walk the corpus while the weights open, and a
    search answer "the database is down" without ever touching onnxruntime. The ``cuda=False``
    pin is the sentence "this build's GPU duty is the LLM's" written where a refactor cannot
    quietly change it back to auto.
    """
    session = EmbedderSession(embed_model="nomic-embed-text-v1.5", data_dir=tmp_path)
    assert fake_fastembed["created"] == []
    session.embed_documents(["un"])
    session.embed_query("deux")
    assert len(fake_fastembed["created"]) == 1
    model = fake_fastembed["created"][0]
    assert model.kwargs["model_name"] == "nomic-ai/nomic-embed-text-v1.5-Q"
    assert model.kwargs["cuda"] is False
    # Spelled through the constant, the way ``test_voice_piper`` pins its own: the cache moved to
    # ``<data>/models/rag`` in ADR-164 so the bundle's ``models\rag`` and the person's copy share
    # one rule, and a test that hard-codes the old path is a test that argues with the layout.
    assert Path(model.kwargs["cache_dir"]) == tmp_path.joinpath(*MODEL_SUBPATH)


def test_nomics_task_prefixes_are_applied_at_this_boundary(
    tmp_path: Path, fake_fastembed: dict[str, list[_FakeModel]]
) -> None:
    """Document chunks go out ``search_document:``-prefixed; queries ``search_query:``.

    The model card calls these necessary and fastembed does not add them — an index built
    without the first prefix and a search done without the second is a quality loss no search
    result can distinguish from "the corpus just did not have it".
    """
    session = EmbedderSession(embed_model="nomic-embed-text-v1.5", data_dir=tmp_path)
    session.embed_documents(["Le rapport.", "Annexe 2."])
    session.embed_query("Quand ?")
    model = fake_fastembed["created"][0]
    assert model.embed_calls[0] == ["search_document: Le rapport.", "search_document: Annexe 2."]
    assert model.embed_calls[1] == ["search_query: Quand ?"]


def test_vectors_of_the_wrong_width_refuse_to_be_mixed(
    tmp_path: Path, fake_fastembed: dict[str, list[_FakeModel]]
) -> None:
    """A model that answers 3-dimensionally into a 768-wide promise is stopped at the door.

    Qdrant would take the mismatch and score garbage; refusing here is the only place the
    width is knowable before the write.
    """
    session = EmbedderSession(embed_model="nomic-embed-text-v1.5", data_dir=tmp_path)
    session.load()
    fake_fastembed["created"][0].width = 3
    with pytest.raises(EmbedderUnavailable) as caught:
        session.embed_documents(["un"])
    assert "refusing to mix widths" in str(caught.value)
    assert "768" in str(caught.value)


def test_a_load_failure_names_the_cache_dir_it_expected(
    tmp_path: Path, fake_fastembed: dict[str, list[_FakeModel]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Offline with uncached weights: the sentence says which directory is empty, because that
    is the fact a person can act on (fetch it, or copy it in)."""

    def explode(**kwargs: Any) -> _FakeModel:
        raise RuntimeError("could not download weights")

    monkeypatch.setattr(sys.modules["fastembed"], "TextEmbedding", explode)
    session = EmbedderSession(embed_model="nomic-embed-text-v1.5", data_dir=tmp_path)
    with pytest.raises(EmbedderUnavailable) as caught:
        session.embed_documents(["un"])
    assert "could not be loaded" in str(caught.value)
    assert str(tmp_path.joinpath(*MODEL_SUBPATH)) in str(caught.value)


# --- where the weights may come from (ADR-164) -------------------------------------------------
#
# ADR-164 put 131 MB of nomic weights *inside* the bundle, which created a second place they can
# live and a rule about which one wins. None of that is visible from the load path alone, and all
# of it is the kind of thing that breaks a shipped build rather than a test: a frozen sidecar that
# looks beside the wrong executable, or a read-only program directory chosen as the download
# target.


def _fake_cache(root: Path, *, graph: bool = True) -> Path:
    """A directory that looks like a fastembed cache, with or without an ONNX graph in it."""
    snapshot = root / "models--nomic-ai--nomic-embed-text-v1.5" / "snapshots" / "abc123"
    (snapshot / "onnx").mkdir(parents=True)
    if graph:
        (snapshot / "onnx" / "model_quantized.onnx").write_bytes(b"not a model")
    (root / "models--nomic-ai--nomic-embed-text-v1.5" / "refs").mkdir(parents=True)
    return root


def test_the_two_weight_slots_are_the_sibling_shape_the_voice_uses() -> None:
    """``<data>/models/rag``, next to ``models/whisper`` and ``models/piper``.

    The layout is the contract the installer writes against (``scripts/package.ps1`` stages
    ``models\\rag`` beside the executable), so it is pinned as a constant here and not inferred
    from a path built at one call site.
    """
    assert MODEL_SUBPATH == ("models", "rag")
    assert cache_dir(Path("D:/data")) == Path("D:/data").joinpath(*MODEL_SUBPATH)


def test_a_development_run_reports_no_shipped_weights(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A venv run that claims bundle weights would report a directory it does not have.

    The environment override is the exception, and it is named in the sentence of the setting it
    exists for: a probe that wants to point at a throwaway cache says so on the wire.
    """
    monkeypatch.delenv(CACHE_DIR_ENV, raising=False)
    assert shipped_cache_dir() is None
    monkeypatch.setenv(CACHE_DIR_ENV, str(tmp_path))
    assert shipped_cache_dir() == tmp_path
    monkeypatch.setenv(CACHE_DIR_ENV, str(tmp_path / "never-made"))
    assert shipped_cache_dir() is None, "a named directory that is not there is not a found one"


def test_a_frozen_sidecar_looks_beside_its_own_executable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one route that works when nobody knows where the person unpacked the bundle."""
    bundle = tmp_path / "Maximus"
    (bundle / "models" / "rag").mkdir(parents=True)
    monkeypatch.delenv(CACHE_DIR_ENV, raising=False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setattr(sys, "executable", str(bundle / "maximus-backend.exe"))
    assert shipped_cache_dir() == bundle / "models" / "rag"
    (bundle / "models" / "rag").rmdir()
    (bundle / "models").rmdir()
    assert shipped_cache_dir() is None, "a bundle that staged nothing reports nothing"


def test_the_persons_own_weights_are_the_ones_the_session_trusts_first(tmp_path: Path) -> None:
    """Order, not preference: a fetched weight beats whatever a bundle happened to carry."""
    data = tmp_path / "data"
    bundle = tmp_path / "bundle"
    assert cache_roots(data, bundle) == (cache_dir(data), bundle)
    assert cache_roots(data)[0] == cache_dir(data)


def test_weights_present_follows_the_shape_of_a_cache_not_the_pinned_name(tmp_path: Path) -> None:
    """True for a resolved snapshot with a graph in it, false for an interrupted download.

    Not keyed on the model name on purpose — the cache folder is named for the Hugging Face
    repository, and for the pinned ``-Q`` registry entry that repository is the *unquantized*
    spelling. See the docstring; the measured tree is in ``scratch/rag-shipped-weights-probe.py``.
    """
    assert weights_present(_fake_cache(tmp_path / "good"), "nomic-ai/nomic-embed-text-v1.5-Q")
    assert not weights_present(_fake_cache(tmp_path / "half", graph=False), "x")
    assert not weights_present(tmp_path / "empty", "x")


def test_a_root_that_holds_a_graph_wins_and_the_writable_root_is_the_fallback(
    tmp_path: Path,
) -> None:
    """The read-only bundle directory is never the download target.

    Falling back to it would ask a program directory — under ``Program Files`` for an installed
    build, or a read-only unpack anywhere — to receive 131 MB, and the failure would look like a
    permissions bug rather than a build that staged nothing.
    """
    data = tmp_path / "data"
    bundle = _fake_cache(tmp_path / "bundle")
    assert resolve_cache_dir(data, "nomic-ai/nomic-embed-text-v1.5-Q", bundle) == (bundle, True)
    empty = tmp_path / "empty-bundle"
    empty.mkdir()
    assert resolve_cache_dir(data, "nomic-ai/nomic-embed-text-v1.5-Q", empty) == (
        cache_dir(data),
        False,
    )


def test_bundle_weights_are_the_ones_handed_to_fastembed(
    tmp_path: Path, fake_fastembed: dict[str, list[_FakeModel]]
) -> None:
    """A session pointed at a staged tree embeds from it, and says it did."""
    bundle = _fake_cache(tmp_path / "bundle")
    session = EmbedderSession(
        embed_model="nomic-embed-text-v1.5", data_dir=tmp_path / "data", shipped_dir=bundle
    )
    session.embed_query("une phrase")
    model = fake_fastembed["created"][0]
    assert Path(model.kwargs["cache_dir"]) == bundle
    assert session.cache_used == bundle
    assert session.weights_found is True


def test_a_failure_names_both_places_it_looked(
    tmp_path: Path, fake_fastembed: dict[str, list[_FakeModel]], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two slots, one sentence: "the weights are in neither" is only actionable if both are named.

    A ``-NoRag`` build and a build whose staging step were skipped produce the same symptom in the
    panel; the two directories are what tell them apart.
    """

    def explode(**kwargs: Any) -> _FakeModel:
        raise RuntimeError("no tar.gz and local_files_only=True")

    monkeypatch.setattr(sys.modules["fastembed"], "TextEmbedding", explode)
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    session = EmbedderSession(
        embed_model="nomic-embed-text-v1.5", data_dir=tmp_path / "data", shipped_dir=bundle
    )
    with pytest.raises(EmbedderUnavailable) as caught:
        session.load()
    message = str(caught.value)
    assert str(cache_dir(tmp_path / "data")) in message
    assert str(bundle) in message
