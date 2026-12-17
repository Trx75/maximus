"""Can *this executable* read a document and embed a sentence? (ADR-164)

The question a packaging step has to ask about a payload it cannot see inside. A bundle can pass
every static check — the distribution is in ``_internal``, the weights are staged next to the
executable, ``find_spec`` answers true — and still fail the first time ADR-162's panel points the
indexer at a directory, because the failure lives in an ONNX runtime that will not start, a cache
layout the loader cannot resolve, or a compiled extension PyInstaller did not collect. The voice
tier learned this the expensive way and wrote it down (``voice/whisper.py``: "survives
``import piper``, survives ``PiperVoice.load``, dies on the first sentence"), and this module is
the same door for the retrieval payload: one command, a report, and a non-zero exit.

Two proofs, and they are deliberately different shapes:

* **Extract.** :func:`synthetic_pdf_with_text` writes a one-page PDF that draws a sentence this
  module chose, and the proof is that the same sentence comes back. That exercises the one
  dependency the retrieval series added to the *core* set — ``pypdf`` — through the extractor the
  indexer actually calls, and it also drives the spawn guard, which is a separate risk in a frozen
  build (a ``spawn`` child of a PyInstaller executable re-enters the entry point; whether that
  works is measured by this call and not assumed).
* **Embed.** One sentence in, one vector out, and the width checked against
  ``EMBEDDER_DIMENSIONS`` before anything is reported as fine. The environment decides whether a
  network was available — ``scripts/package.ps1`` sets ``HF_HUB_OFFLINE=1`` and points
  ``MAXIMUS_DATA_DIR`` at an empty directory, so a success can only have come from the weights
  staged beside the executable.

Nothing here raises. Every failure is a ``code`` and a ``detail``, the way the voice self-tests
report, because a build that cannot print a report is a build that prints a traceback and exits
for a reason the log cannot carry.
"""

from __future__ import annotations

import os
import shutil
import tempfile
import time
from importlib.util import find_spec
from pathlib import Path
from typing import Any

from ..config import Embedder
from .chunking import CHUNK_CAP_CHARS
from .embedder import (
    EMBEDDER_MODELS,
    EmbedderSession,
    EmbedderUnavailable,
    cache_roots,
    package_present,
)
from .extract import Extracted, extract_text, extract_text_guarded
from .qdrant import EMBEDDER_DIMENSIONS

#: The sentence the synthetic PDF draws, and the sentence the embedder is asked about. Both are
#: written in ASCII on purpose: a non-ASCII probe would make the check depend on the console
#: codepage of the build machine, and this build has already been bitten by that
#: (``_utf8_streams`` in ``__main__``).
PDF_SENTENCE = "Maximus document self-test 0123456789"
QUERY_SENTENCE = "Maximus document self-test: what width does the embedder answer?"


def synthetic_pdf_with_text(text_line: str) -> bytes:
    """A one-page PDF that really draws ``text_line``, with the xref offsets computed here.

    This is the extractor's test fixture, promoted to production code for one reason: the packaged
    build has to prove it can read a PDF, and it can only prove that against a file whose text it
    already knows. The alternatives were worse. pypdf writes pages but cannot draw text into one;
    a checked-in binary fixture is a blob nobody can read in review; and pointing the check at a PDF
    that happens to be on the build machine makes the build depend on that machine. Hand-writing the
    dozen objects of a minimal PDF keeps the fixture inspectable as text — and the test that used to
    carry this helper (``tests/test_rag_extract.py``) now calls this one function instead of keeping
    a second copy of the byte layout.
    """
    content = f"BT /F1 24 Tf 72 720 Td ({text_line}) Tj ET".encode("ascii")
    bodies = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 4 0 R "
        b"/Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.7\n")
    offsets: list[int] = []
    for number, body in enumerate(bodies, start=1):
        offsets.append(len(out))
        out += f"{number} 0 obj\n".encode() + body + b"\nendobj\n"
    xref_at = len(out)
    out += f"xref\n0 {len(bodies) + 1}\n0000000000 65535 f \n".encode()
    for offset in offsets:
        out += f"{offset:010d} 00000 n \n".encode()
    out += (
        f"trailer\n<< /Size {len(bodies) + 1} /Root 1 0 R >>\n"
        f"startxref\n{xref_at}\n%%EOF\n"
    ).encode()
    return bytes(out)


def _extract_one(path: Path, *, guarded: bool) -> tuple[bool, str, dict[str, Any]]:
    """Run one route, in-process or through the guard, and say what came back."""
    route: dict[str, Any] = {}
    started = time.perf_counter()
    try:
        extracted: Extracted = extract_text_guarded(path) if guarded else extract_text(path)
    except ImportError as exc:
        return False, "pypdf_absent", {"detail": str(exc)}
    except Exception as exc:  # a refusal here is a result, not a crash
        return False, "refused", {"detail": f"{type(exc).__name__}: {exc}"}
    route["ms"] = round((time.perf_counter() - started) * 1000)
    route["chars"] = len(extracted.text)
    route["truncated"] = extracted.truncated
    if PDF_SENTENCE not in extracted.text:
        return False, "text_missing", route
    if len(extracted.text) > CHUNK_CAP_CHARS:
        # Not a failure of the payload, but a fixture that stopped proving what it claims: the
        # sentence is in a 12-page document as much as in a one-page one.
        return False, "fixture_too_big", route
    return True, "ok", route


def extract_self_test(*, guarded: bool = True) -> dict[str, Any]:
    """The PDF round trip: bytes this build wrote, text this build expected, both routes."""
    report: dict[str, Any] = {
        "pypdf_present": find_spec("pypdf") is not None,
        "sentence": PDF_SENTENCE,
    }
    if not report["pypdf_present"]:
        return {**report, "ok": False, "code": "pypdf_absent",
                "detail": "the core dependency the PDF extractor imports is not in this build"}
    directory = Path(tempfile.mkdtemp(prefix="maximus-documents-selftest-"))
    try:
        path = directory / "selftest.pdf"
        path.write_bytes(synthetic_pdf_with_text(PDF_SENTENCE))
        report["fixture_bytes"] = path.stat().st_size
        ok, code, route = _extract_one(path, guarded=False)
        report["in_process"] = {"ok": ok, "code": code, **route}
        if not ok:
            return {**report, "ok": False, "code": code}
        if not guarded:
            return {**report, "ok": True, "code": "ok"}
        # The second route is the one the indexer will use: a wall, a pipe and a `spawn` child. In a
        # frozen executable that child re-enters this program's entry point, which is a question
        # about the bundle rather than about the extractor, and it has never been asked before.
        ok2, code2, route2 = _extract_one(path, guarded=True)
        report["guarded"] = {"ok": ok2, "code": code2, **route2}
        return {**report, "ok": ok2, "code": code2 if not ok2 else "ok"}
    finally:
        shutil.rmtree(directory, ignore_errors=True)


def embed_self_test(
    *, embed_model: Embedder, data_dir: Path, shipped_dir: Path | None = None
) -> dict[str, Any]:
    """One sentence in, one vector out, and the width checked before anything is called ok."""
    report: dict[str, Any] = {
        "model": EMBEDDER_MODELS[embed_model],
        "expected_width": EMBEDDER_DIMENSIONS[embed_model],
        "cache_roots": [str(path) for path in cache_roots(data_dir, shipped_dir)],
        "hf_offline": os.environ.get("HF_HUB_OFFLINE", "").strip() or None,
    }
    session = EmbedderSession(embed_model=embed_model, data_dir=data_dir, shipped_dir=shipped_dir)
    started = time.perf_counter()
    try:
        vector = session.embed_query(QUERY_SENTENCE)
    except EmbedderUnavailable as exc:
        session.close()
        return {
            **report,
            "ok": False,
            "code": "unavailable",
            "detail": str(exc),
            "cache_used": str(session.cache_used) if session.cache_used else None,
            "weights_found": session.weights_found,
        }
    session.close()
    report["load_and_embed_ms"] = round((time.perf_counter() - started) * 1000)
    report["width"] = len(vector)
    report["cache_used"] = str(session.cache_used) if session.cache_used else None
    report["weights_found"] = session.weights_found
    report["from_bundle"] = bool(
        session.cache_used and session.cache_used != cache_roots(data_dir, shipped_dir)[0]
    )
    if not vector:
        return {**report, "ok": False, "code": "no_vector"}
    if len(vector) != EMBEDDER_DIMENSIONS[embed_model]:
        return {**report, "ok": False, "code": "wrong_width"}
    return {**report, "ok": True, "code": "ok"}


def documents_self_test(
    *,
    embed_model: Embedder,
    data_dir: Path,
    shipped_dir: Path | None = None,
    guarded: bool = True,
) -> dict[str, Any]:
    """The whole documents payload, proven in one report that never raises."""
    extract = extract_self_test(guarded=guarded)
    embed = embed_self_test(
        embed_model=embed_model, data_dir=data_dir, shipped_dir=shipped_dir
    )
    report: dict[str, Any] = {
        "extra_present": package_present(),
        "extract": extract,
        "embed": embed,
    }
    parts = (("extract", extract), ("embed", embed))
    failed = [(name, part["code"]) for name, part in parts if not part["ok"]]
    report["ok"] = not failed
    report["code"] = "ok" if not failed else ",".join(f"{name}:{code}" for name, code in failed)
    return report
