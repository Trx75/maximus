"""The packaging self-test, at fake depth (ADR-164).

`maximus documents --self-test` is the step that decides whether a bundle with the retrieval
payload in it is allowed to exist, so the property that matters here is not what the payload does
— the live tier (the frozen build's own run) measures that — but that this report **always
answers**. A check that raises instead of reporting is a build that prints a traceback and an
exit code the log cannot explain. Every test below breaks one half and asserts the sentence and
the code that come back, and one test runs the PDF round trip for real, because a fixture that
round-trips only against a fake proves nothing about ``pypdf``.
"""

from __future__ import annotations

import sys
import types
from pathlib import Path
from typing import Any

import pytest

from maximus.rag import embedder, selftest
from maximus.rag.embedder import EmbedderUnavailable
from maximus.rag.selftest import (
    PDF_SENTENCE,
    documents_self_test,
    embed_self_test,
    extract_self_test,
    synthetic_pdf_with_text,
)


class _FakeVectors(list[float]):
    def tolist(self) -> list[float]:
        return list(self)


@pytest.fixture()
def fake_fastembed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The same stand-in ``tests/test_rag_embedder.py`` injects, for the same reason."""
    module = types.ModuleType("fastembed")

    def factory(**kwargs: Any) -> Any:
        class _Model:
            def embed(self, texts: list[str]) -> list[_FakeVectors]:
                return [_FakeVectors([0.5] * 768) for _ in texts]

        return _Model()

    module.TextEmbedding = factory  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fastembed", module)
    monkeypatch.setattr(embedder, "find_spec", lambda name: object())


def _fake_cache(root: Path) -> Path:
    snapshot = root / "models--nomic-ai--nomic-embed-text-v1.5" / "snapshots" / "abc123"
    (snapshot / "onnx").mkdir(parents=True)
    (snapshot / "onnx" / "model_quantized.onnx").write_bytes(b"not a model")
    return root


def test_the_fixture_is_a_pdf_the_shipped_extractor_reads_for_real() -> None:
    """Bytes this module wrote, the sentence back, and the guard route proven beside it.

    ``pypdf`` is a core dependency (ADR-161), so unlike the embedder half this half runs against
    the real library in the offline tier: what is under test is that the fixture the build will
    check itself against is a file the extractor accepts, both in-process and through the wall.
    """
    report = extract_self_test()
    assert report["pypdf_present"] is True
    assert report["ok"] is True, report
    assert report["code"] == "ok"
    assert report["in_process"]["chars"] > 0
    assert PDF_SENTENCE in report["sentence"]
    assert report["guarded"]["ok"] is True, "the spawn route is the one the indexer will use"


def test_a_pdf_route_that_refuses_is_a_code_and_not_an_exception(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard can die in a frozen build; the report has to say so and keep going."""

    def explode(path: Path) -> Any:
        raise RuntimeError("spawn child re-entered the entry point")

    monkeypatch.setattr(selftest, "extract_text_guarded", explode)
    report = extract_self_test()
    assert report["in_process"]["ok"] is True
    assert report["ok"] is False
    assert report["code"] == "refused"
    assert "re-entered the entry point" in report["guarded"]["detail"]


def test_a_build_with_no_pypdf_says_so_before_writing_a_fixture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(selftest, "find_spec", lambda name: None)
    report = extract_self_test()
    assert report == {
        "pypdf_present": False,
        "sentence": PDF_SENTENCE,
        "ok": False,
        "code": "pypdf_absent",
        "detail": "the core dependency the PDF extractor imports is not in this build",
    }


def test_the_embed_half_reports_which_slot_the_weights_came_from(
    tmp_path: Path, fake_fastembed: None
) -> None:
    """``from_bundle`` is the answer the build wants: not "it worked" but "it worked off the
    weights the installer is carrying"."""
    bundle = _fake_cache(tmp_path / "bundle")
    report = embed_self_test(
        embed_model="nomic-embed-text-v1.5", data_dir=tmp_path / "data", shipped_dir=bundle
    )
    assert report["ok"] is True, report
    assert report["width"] == 768
    assert report["expected_width"] == 768
    assert report["weights_found"] is True
    assert Path(report["cache_used"]) == bundle
    assert report["from_bundle"] is True
    assert [Path(p) for p in report["cache_roots"]] == [
        (tmp_path / "data" / "models" / "rag"),
        bundle,
    ]


def test_a_build_with_no_extra_fails_the_embed_half_with_the_install_sentence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``-NoRag`` bundle is a real shape of this report, and the fix is one command line."""
    monkeypatch.setattr(embedder, "find_spec", lambda name: None)
    report = embed_self_test(embed_model="nomic-embed-text-v1.5", data_dir=Path("D:/nowhere"))
    assert report["ok"] is False
    assert report["code"] == "unavailable"
    assert "uv sync --extra rag" in report["detail"]
    assert report["weights_found"] is False


def test_the_report_says_which_half_died(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two halves, one code line: ``extract:refused,embed:unavailable`` names both fixes."""

    def refuse(path: Path) -> Any:
        raise RuntimeError("no reader for this file")

    class _NoSession:
        cache_used = None
        weights_found = False

        def __init__(self, **kwargs: Any) -> None:
            pass

        def embed_query(self, text: str) -> list[float]:
            raise EmbedderUnavailable("no weights anywhere")

        def close(self) -> None:
            pass

    monkeypatch.setattr(selftest, "extract_text", refuse)
    monkeypatch.setattr(selftest, "extract_text_guarded", refuse)
    monkeypatch.setattr(selftest, "EmbedderSession", _NoSession)
    report = documents_self_test(embed_model="nomic-embed-text-v1.5", data_dir=tmp_path)
    assert report["ok"] is False
    assert report["code"] == "extract:refused,embed:unavailable"
    assert report["extract"]["ok"] is False
    assert report["embed"]["detail"] == "no weights anywhere"


def test_both_halves_passing_is_the_only_way_to_get_a_zero(
    tmp_path: Path, fake_fastembed: None
) -> None:
    """The exit code the build reads: an ok extract and an ok embed, never one of the two."""
    report = documents_self_test(
        embed_model="nomic-embed-text-v1.5",
        data_dir=tmp_path / "data",
        shipped_dir=_fake_cache(tmp_path / "bundle"),
    )
    assert report["ok"] is True, report
    assert report["code"] == "ok"
    assert report["extra_present"] is True
    assert report["extract"]["ok"] is True and report["embed"]["ok"] is True


def test_the_synthetic_fixture_stays_a_one_page_document() -> None:
    """The check claims one page; a fixture that grew is a check that stopped proving it.

    ``extract_self_test`` reports ``fixture_too_big`` rather than trusting its own layout, and
    this pins the layout it trusts: a tiny file whose whole content is the sentence.
    """
    pdf = synthetic_pdf_with_text(PDF_SENTENCE)
    assert pdf.startswith(b"%PDF-1.7")
    assert pdf.count(b"/Type /Page ") == 1
    assert pdf.count(b"/Type /Pages ") == 1
    assert len(pdf) < 2000
