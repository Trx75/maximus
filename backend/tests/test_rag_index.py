"""The incremental rule, end to end between a real store and fake endpoints (ADR-161).

The store and the extractors are real (tmp trees under pytest's own directory, the same PDF
garbage as the extract file); the two seams that leave the process — Qdrant and the embedder —
are fakes that record every call, because what is under test is *who gets called when*: the
rule lives in the sequence (digest before read, delete before upsert, retire after the walk),
not in any single request's bytes, and those bytes are already pinned in
``tests/test_rag_qdrant.py``.
"""

from __future__ import annotations

import contextlib
import os
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from maximus.config import RagConfig
from maximus.rag import index as index_module
from maximus.rag.extract import extract_text
from maximus.rag.index import index_file, index_root, point_id, sha256_of
from maximus.store.db import connect, migrate
from maximus.store.documents import DocumentsStore

ROOT_TEXT = "Le premier texte. Il change plus tard."


@pytest.fixture(autouse=True)
def _in_process_extraction(monkeypatch: pytest.MonkeyPatch) -> None:
    """These files pin the *sequence* (digest before read, delete before upsert, retire last);
    the process wall around extraction changes no step of that sequence and would cost the whole
    gate ~25 spawns. The guarded call is what the product uses — its contract is tested in
    ``test_rag_extract.py``, and its necessity is measured in the ROADMAP row (one real 27 MB
    PDF: 300 s and counting in-process). Swapping it back is done here, visibly, in one place.
    """
    monkeypatch.setattr(index_module, "extract_text_guarded", extract_text)


class FakeClient:
    def __init__(self, *, exists: bool = True, refuse_start: Exception | None = None) -> None:
        self.exists = exists
        self.refuse_start = refuse_start
        self.created: tuple[str, str] | None = None
        self.deleted: list[tuple[str, str]] = []
        self.upserted: list[dict[str, Any]] = []

    def collection_exists(self, name: str) -> bool:
        if self.refuse_start is not None:
            raise self.refuse_start
        return self.exists

    def create_collection(self, name: str, embed_model: str) -> None:
        self.created = (name, embed_model)

    def delete_points_by_payload(self, name: str, key: str, value: str) -> None:
        self.deleted.append((key, value))

    def upsert_points(self, name: str, points: list[dict[str, Any]]) -> str:
        self.upserted.extend(points)
        return "acknowledged"


class FakeEmbedder:
    def __init__(self) -> None:
        self.load_calls = 0
        self.batch_sizes: list[int] = []

    def load(self) -> None:
        self.load_calls += 1

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        self.batch_sizes.append(len(texts))
        return [[0.5] * 768 for _ in texts]


@pytest.fixture()
def store(tmp_path: Path) -> Iterator[DocumentsStore]:
    conn = connect(tmp_path / "maximus.db")
    migrate(conn)
    yield DocumentsStore(conn)
    conn.close()


@pytest.fixture()
def corpus(tmp_path: Path) -> Path:
    root = tmp_path / "corpus"
    (root / "notes").mkdir(parents=True)
    (root / "note.txt").write_text(ROOT_TEXT, encoding="utf-8")
    (root / "notes" / "deux.md").write_text("Deuxieme fichier, stable.", encoding="utf-8")
    (root / "video.mp4").write_bytes(b"\x00\x01" * 50)
    return root


def run(
    root: Path, store: DocumentsStore, client: FakeClient, embedder: FakeEmbedder
) -> index_module.IndexReport:
    return index_root(
        root=str(root),
        rag=RagConfig(),
        store=store,
        client=client,  # type: ignore[arg-type]
        embedder=embedder,  # type: ignore[arg-type]
    )


# ------------------------------------------------------------------ identity


def test_point_ids_are_deterministic_scoped_and_valid_uuids() -> None:
    """Same (path, sha, ordinal) same id forever; every part scoped; Qdrant takes the string.

    The id format is the whole idempotency story — pinning it here is what turns a careless
    edit into a corpus-wide re-embed *decided in review* instead of discovered in a panel. The
    ``path`` part joined the sentence because of a measurement, not a theory: five byte-identical
    twins among the person's 143 answered files, which the next two tests pin.
    """
    first = point_id("/corpus/note.txt", "ab" * 32, 0)
    assert first == point_id("/corpus/note.txt", "ab" * 32, 0)
    assert first != point_id("/corpus/note.txt", "ab" * 32, 1)
    assert first != point_id("/corpus/note.txt", "cd" * 32, 0)
    # Their corpus's actual case: one file's bytes, two paths, two points.
    assert first != point_id("/corpus/renamed.txt", "ab" * 32, 0)
    assert uuid.UUID(first)  # parses: Qdrant's point ids are integers or UUID strings


def test_identical_bytes_at_two_paths_do_not_become_one_point(
    tmp_path: Path, store: DocumentsStore
) -> None:
    """The corpus's own shape: the same document saved twice must not collide in the collection.

    Measured in their tree (2026-11-08): 143 documents answered, **138 distinct digests** —
    ``LST_Livret Famille.pdf`` in three directories, ``CNI.pdf`` in two plus a renamed twin, and
    ``accuse-enregistrement-dces.pdf`` byte-identical to ``AEC_50806061_FF-551-GL_92677671.pdf``.
    A content-only id made each pair one point: the second upsert replaced the first, and the
    payload claimed the surviving chunk came from whichever file was written last.
    """
    root = tmp_path / "jumeaux"
    root.mkdir()
    same = "Le meme contenu, enregistre deux fois."
    (root / "original.txt").write_text(same, encoding="utf-8")
    (root / "copie.txt").write_text(same, encoding="utf-8")

    client, embedder = FakeClient(), FakeEmbedder()
    report = run(root, store, client, embedder)

    assert report.indexed == 2
    ids = [point["id"] for point in client.upserted]
    assert len(ids) == len(set(ids)), "the twins' points collided: one file would own both"
    owners = {str(point["payload"]["path"]) for point in client.upserted}
    assert owners == {str(root / "original.txt"), str(root / "copie.txt")}
    # Same bytes, so the digest in the payload is shared — the id is what differs.
    assert len({str(point["payload"]["sha256"]) for point in client.upserted}) == 1


def test_retiring_one_twin_leaves_the_other_its_points(
    tmp_path: Path, store: DocumentsStore
) -> None:
    """The loss the collision caused, seen from the other side: delete one copy, keep the other.

    Under content-only ids the survivor kept a green ``indexed`` row whose points were named for
    the deleted twin — retiring that twin deleted them, and ``unchanged()`` skipped the survivor
    forever, so retrieval lost a file sitting on disk. Here each file owns its points, and the
    only delete this run may ask for is the vanished path.
    """
    root = tmp_path / "jumeaux"
    root.mkdir()
    same = "Le meme contenu, enregistre deux fois."
    (root / "original.txt").write_text(same, encoding="utf-8")
    (root / "copie.txt").write_text(same, encoding="utf-8")
    run(root, store, FakeClient(), FakeEmbedder())

    (root / "copie.txt").unlink()
    client, embedder = FakeClient(), FakeEmbedder()
    report = run(root, store, client, embedder)

    assert report.retired == 1
    assert client.deleted == [("path", str(root / "copie.txt"))]
    survivor = store.get_file(str(root / "original.txt"))
    assert survivor is not None and survivor.status == "indexed"

    # A third run proves the survivor is genuinely done: it reads nothing and writes nothing.
    third_client, third_embedder = FakeClient(), FakeEmbedder()
    third = run(root, store, third_client, third_embedder)
    assert (third.unchanged, third.indexed, third.retired) == (1, 0, 0)
    assert third_client.upserted == [] and third_client.deleted == []


def test_sha256_of_reads_the_current_bytes(tmp_path: Path) -> None:
    path = tmp_path / "f.txt"
    path.write_bytes(b"pareil")
    digest = sha256_of(path)
    assert digest == sha256_of(path)
    path.write_bytes(b"change")
    assert sha256_of(path) != digest


# ------------------------------------------------------------------ a first run


def test_a_first_run_indexes_every_allowed_file_and_never_the_video(
    corpus: Path, store: DocumentsStore
) -> None:
    client, embedder = FakeClient(exists=False), FakeEmbedder()
    report = run(corpus, store, client, embedder)
    assert report.ok
    assert report.seen == 2  # .mp4 is not a candidate at all — no row, not even "skipped"
    assert (report.indexed, report.chunks) == (2, 2)
    assert client.created == ("maximus_documents", "nomic-embed-text-v1.5")
    assert embedder.load_calls == 1
    paths = {p["payload"]["path"] for p in client.upserted}
    assert paths == {str(corpus / "note.txt"), str(corpus / "notes" / "deux.md")}
    point = client.upserted[0]
    assert set(point["payload"]) == {
        "path",
        "root",
        "sha256",
        "ordinal",
        "text",
        "truncated",
    }
    assert point["payload"]["root"] == str(corpus)
    assert point["payload"]["ordinal"] == 0
    assert len(point["vector"]) == 768


def test_an_unchanged_run_opens_no_file_and_calls_no_endpoint(
    corpus: Path, store: DocumentsStore
) -> None:
    """The whole point of the table, measured: second run, zero embeds, zero writes."""
    client, embedder = FakeClient(), FakeEmbedder()
    run(corpus, store, client, embedder)
    writes = len(client.upserted)
    client2, embedder2 = FakeClient(), FakeEmbedder()
    report = run(corpus, store, client2, embedder2)
    assert (report.unchanged, report.indexed, report.chunks) == (2, 0, 0)
    assert embedder2.batch_sizes == []
    assert client2.upserted == []
    assert client2.deleted == []
    assert len(client.upserted) == writes  # the first run's points were the only writes


def test_a_changed_file_drops_its_old_points_before_writing_new_ones(
    corpus: Path, store: DocumentsStore
) -> None:
    """Delete-by-path then upsert, in that order, and the payload digest moved.

    The ordering is the anti-duplication rule: upsert-only would leave a changed file findable
    once per generation forever, and a mid-run crash between delete and upsert leaves "no
    points for this file" — a retry from zero — never half of each generation.
    """
    before = sha256_of(corpus / "note.txt")
    run(corpus, store, FakeClient(), FakeEmbedder())
    (corpus / "note.txt").write_text(ROOT_TEXT + " Et un ajout.", encoding="utf-8")
    client, embedder = FakeClient(), FakeEmbedder()
    report = run(corpus, store, client, embedder)
    assert (report.unchanged, report.indexed) == (1, 1)
    assert client.deleted == [("path", str(corpus / "note.txt"))]
    assert client.upserted
    new = store.get_file(str(corpus / "note.txt"))
    current = sha256_of(corpus / "note.txt")
    assert new is not None and new.sha256 == current != before


# ------------------------------------------------------------------ failures


def test_a_broken_file_fails_as_a_row_not_as_a_run(
    corpus: Path, store: DocumentsStore
) -> None:
    """One garbage PDF costs one sentence and one row; its neighbours are indexed anyway."""
    (corpus / "casse.pdf").write_bytes(b"%PDF-1.7\nrien de structure ici")
    client, embedder = FakeClient(), FakeEmbedder()
    report = run(corpus, store, client, embedder)
    assert report.ok and report.indexed == 2 and report.chunks == 2
    assert len(report.failures) == 1
    assert "not a readable PDF" in report.failures[0][1]
    row = store.get_file(str(corpus / "casse.pdf"))
    assert row is not None and row.status == "failed" and row.chunks == 0


def test_a_failed_digest_is_retried_on_the_next_run(
    corpus: Path, store: DocumentsStore
) -> None:
    """Same bytes, second chance: a failure may be this build's fault, and the run proves it."""
    (corpus / "casse.pdf").write_bytes(b"%PDF-1.7\nrien de structure ici")
    run(corpus, store, FakeClient(), FakeEmbedder())
    client, embedder = FakeClient(), FakeEmbedder()
    report = run(corpus, store, client, embedder)
    assert report.unchanged == 2  # the txt and md stay untouched...
    assert len(report.failures) == 1  # ...and the failed file was walked and retried, not skipped


def test_the_size_ceiling_skips_before_the_digest_or_a_read(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Over-ceiling is decided on ``stat``: the row's digest is empty, and that is the proof.

    A recorded sha256 would mean the bytes were read to decide — the ceiling refuses to pay
    for what it has already refused.
    """
    monkeypatch.setattr(index_module, "MAX_FILE_BYTES", 30)  # note.txt is 38 B, deux.md is 25 B
    client, embedder = FakeClient(), FakeEmbedder()
    report = run(corpus, store, client, embedder)
    assert report.skipped == 1
    assert report.indexed == 1  # the ceiling refused one file and walked past it to the next
    row = store.get_file(str(corpus / "note.txt"))
    assert row is not None
    assert row.status == "skipped" and row.sha256 == ""
    assert "nothing of it was opened" in row.error


# ------------------------------------------------------------------ retirement


def test_files_the_walk_no_longer_see_lose_their_points_then_their_rows(
    corpus: Path, store: DocumentsStore
) -> None:
    """Retirement is points-first, row-second: the row is what promises vectors exist."""
    run(corpus, store, FakeClient(), FakeEmbedder())
    (corpus / "note.txt").unlink()
    client, embedder = FakeClient(), FakeEmbedder()
    report = run(corpus, store, client, embedder)
    assert report.retired == 1
    assert client.deleted == [("path", str(corpus / "note.txt"))]
    assert store.get_file(str(corpus / "note.txt")) is None
    assert store.get_file(str(corpus / "notes" / "deux.md")) is not None


def test_a_file_that_grew_past_the_ceiling_loses_its_vectors_with_the_row(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(B1, 2026-11-12 audit) The skip row is a promise about the vectors too.

    Walk one indexed ``note.txt``; between the walks it grew past the ceiling. Walk two
    wrote the honest row - "nothing of it was opened" - and used to leave the old points
    standing: the search quoted chunks the panel swore it had never opened, and the map
    plotted the file by its old chunk count. The delete-by-payload retires them with it.
    """
    run(corpus, store, FakeClient(), FakeEmbedder())
    monkeypatch.setattr(index_module, "MAX_FILE_BYTES", 30)
    client, embedder = FakeClient(), FakeEmbedder()
    report = run(corpus, store, client, embedder)
    assert report.skipped == 1
    assert client.deleted == [("path", str(corpus / "note.txt"))]
    row = store.get_file(str(corpus / "note.txt"))
    assert row is not None and row.status == "skipped"
    assert store.get_file(str(corpus / "notes" / "deux.md")) is not None


def test_an_owner_file_row_left_by_an_earlier_build_loses_its_vectors_too(
    corpus: Path, store: DocumentsStore
) -> None:
    """The insurance half of B1: ADR-161 postdates corpora it skipped nothing of.

    Before ADR-161 the owner-prefix rule did not exist, so an ``~$notes.txt`` sitting in a
    corpus was indexed like any text file - real bytes, real points. The owner skip branch
    now refuses the name; the vectors from that older verdict have to follow the row, or
    that build's work answers searches this build says it never opened.
    """
    artefact = corpus / "~$notes.txt"
    artefact.write_text("lock artefact bytes nobody curates", encoding="utf-8")
    store.add_source(str(corpus))
    store.record_file(
        path=str(artefact),
        root=str(corpus),
        sha256="ab" * 32,
        size=artefact.stat().st_size,
        mtime=artefact.stat().st_mtime_ns,
        status="indexed",
        chunks=2,
    )
    client, embedder = FakeClient(), FakeEmbedder()
    report = run(corpus, store, client, embedder)
    assert report.skipped == 1
    # A membership check, not the whole list: this walk also indexes the two real files,
    # and a fresh ``_index_one`` deletes before it upserts - those deletions are house.
    assert ("path", str(artefact)) in client.deleted
    row = store.get_file(str(artefact))
    assert row is not None and row.status == "skipped"


# ------------------------------------------------------------------ fatal doors


def test_a_database_that_refuses_at_the_door_is_a_fatal_sentence(
    corpus: Path, store: DocumentsStore
) -> None:
    client = FakeClient(refuse_start=OSError("connection refused"))
    report = run(corpus, store, client, FakeEmbedder())
    assert not report.ok
    assert "cannot start indexing" in (report.fatal or "")


def test_a_missing_root_is_named_rather_than_walked_as_empty(
    tmp_path: Path, store: DocumentsStore
) -> None:
    report = run(tmp_path / "nada", store, FakeClient(), FakeEmbedder())
    assert not report.ok
    assert "not a directory" in (report.fatal or "")


# ------------------------------------------- the panel's hooks (ADR-162): progress, stop, owners


def test_an_owner_file_is_named_and_skipped_rather_than_failed(
    corpus: Path, store: DocumentsStore
) -> None:
    """``~$deux.xlsx`` is a lock artefact, and ADR-161 left this call to this row.

    The benchmark met these files as ``BadZipFile`` **failures** on the person's own corpus,
    and a failed row for a file that is not a document pollutes the one number the panel makes
    a person read. Named, recorded, never opened — the read-only law is not even asked to
    apply, because nothing past ``stat`` is touched.
    """
    artefact = corpus / "~$deux.xlsx"
    artefact.write_bytes(b"not a zip, and never read as one")
    client, embedder = FakeClient(), FakeEmbedder()
    report = run(corpus, store, client, embedder)
    assert report.skipped == 1
    assert report.indexed == 2  # the two real documents are untouched by the artefact
    row = store.get_file(str(artefact))
    assert row is not None
    assert row.status == "skipped"
    assert row.sha256 == ""  # never opened, so no digest — the ceiling's proof idiom again
    assert "Office owner file" in row.error
    assert "skipped without opening it" in row.error


def test_the_progress_hook_names_every_walked_file_once(
    corpus: Path, store: DocumentsStore
) -> None:
    """One frame per file, naming it, with the report's counters read at that moment.

    The corpus fixture holds exactly two supported files; the ``video.mp4`` beside them must
    never reach a frame — the allow-list decides before a frame exists.
    """
    frames: list[tuple[int, str]] = []
    report = index_root(
        root=str(corpus),
        rag=RagConfig(),
        store=store,
        client=FakeClient(),  # type: ignore[arg-type]
        embedder=FakeEmbedder(),  # type: ignore[arg-type]
        progress=lambda rep, path: frames.append((rep.seen, path)),
    )
    assert {path for _, path in frames} == {
        str(corpus / "note.txt"),
        str(corpus / "notes" / "deux.md"),
    }
    # ``seen`` counts what the walk has reached, so the two numbers rise together regardless
    # of which file the directory yielded first.
    assert [seen for seen, _ in frames] == [1, 2]
    assert report.seen == 2


def test_stop_is_observed_at_a_file_boundary_and_ends_the_walk(
    corpus: Path, store: DocumentsStore
) -> None:
    """The flag is cooperative: one file gets through, the next boundary ends the run."""
    answers = iter([False, True, True])
    report = index_root(
        root=str(corpus),
        rag=RagConfig(),
        store=store,
        client=FakeClient(),  # type: ignore[arg-type]
        embedder=FakeEmbedder(),  # type: ignore[arg-type]
        stop_requested=lambda: next(answers),
    )
    assert report.stopped is True
    assert report.seen == 1
    assert report.ok  # stopped is an outcome, not a failure — ``ok`` stays true


def test_a_stopped_walk_retires_nothing_because_its_seen_set_is_partial(
    corpus: Path, store: DocumentsStore
) -> None:
    """The correctness trap of the stop hook, pinned.

    A second file is on disk but never reached; the vanished first file has a row and points.
    Retirement over the partial ``seen`` set would retire **both** — deleting the points of a
    file that still exists, and the row of a file whose points should only go when the walk
    that removed it finished. The stopped return skips the whole retirement pass.
    """
    run(corpus, store, FakeClient(), FakeEmbedder())
    (corpus / "note.txt").unlink()
    client, embedder = FakeClient(), FakeEmbedder()
    report = index_root(
        root=str(corpus),
        rag=RagConfig(),
        store=store,
        client=client,  # type: ignore[arg-type]
        embedder=embedder,  # type: ignore[arg-type]
        stop_requested=lambda: True,
    )
    assert report.stopped is True and report.seen == 0 and report.retired == 0
    assert client.deleted == []
    assert store.get_file(str(corpus / "note.txt")) is not None
    assert store.get_file(str(corpus / "notes" / "deux.md")) is not None


# ---------------------------------------------------- recursion and linked folders (ADR-167)


@pytest.fixture()
def deep_tree(tmp_path: Path) -> Path:
    """A three-level path — because one nesting level cannot tell a whole-tree walk from one
    that stops at the second folder, and the person's own Perrin corpus is deeper than two."""
    root = tmp_path / "arbre"
    leaf = root / "un" / "deux" / "trois"
    leaf.mkdir(parents=True)
    (root / "racine.txt").write_text("Au niveau du dossier declare.", encoding="utf-8")
    (leaf / "profond.md").write_text("Tout en bas de l'arborescence.", encoding="utf-8")
    (leaf / "video.mp4").write_bytes(b"\x00\x01" * 50)
    return root


def run_file(
    path: Path, store: DocumentsStore, client: FakeClient, embedder: FakeEmbedder
) -> index_module.IndexReport:
    return index_file(
        path=str(path),
        rag=RagConfig(),
        store=store,
        client=client,  # type: ignore[arg-type]
        embedder=embedder,  # type: ignore[arg-type]
    )


def test_the_walk_descends_every_folder_at_any_depth(
    deep_tree: Path, store: DocumentsStore
) -> None:
    """The person asked for this in words ("recursive in all subdirs"), so a deep file is
    pinned, not assumed. The row and the payload carry the **declared** root — the folder the
    panel added — not the file's own parent: that is what ``files_for_root`` and retirement
    key on, and a deep file registered under its leaf folder would vanish from the panel."""
    client, embedder = FakeClient(exists=False), FakeEmbedder()
    report = run(deep_tree, store, client, embedder)
    assert report.ok and (report.seen, report.indexed) == (2, 2)
    leaf = deep_tree / "un" / "deux" / "trois"
    row = store.get_file(str(leaf / "profond.md"))
    assert row is not None and row.root == str(deep_tree)
    assert {p["payload"]["root"] for p in client.upserted} == {str(deep_tree)}


def test_a_vanished_deep_file_is_retired_like_any_other(
    deep_tree: Path, store: DocumentsStore
) -> None:
    """Recursion and retirement are one promise: the walk that reached a file at depth is the
    walk allowed to notice it is gone — through the declared root, wherever it sits."""
    run(deep_tree, store, FakeClient(), FakeEmbedder())
    leaf = deep_tree / "un" / "deux" / "trois"
    (leaf / "profond.md").unlink()
    client, embedder = FakeClient(), FakeEmbedder()
    report = run(deep_tree, store, client, embedder)
    assert report.retired == 1
    assert client.deleted == [("path", str(leaf / "profond.md"))]
    assert store.get_file(str(deep_tree / "racine.txt")) is not None


def test_a_junction_inside_a_walked_folder_is_never_entered(
    tmp_path: Path, store: DocumentsStore
) -> None:
    """The guard half of ADR-167 that was **fiction until it was measured** — full disclosure.

    The row that opened this ask claimed junctions were never descended; the module's own guard
    sentence said ``os.walk`` not following symlinks covers links out of the root. Measured the
    same day (2026-11-10, python 3.13.14, this machine): ``os.walk(followlinks=False)`` walked
    straight through a junction — ``islink`` is False for reparse points — and indexed a planted
    file in a folder nobody declared. ``_walk_files`` now prunes linked dirnames itself, and
    this test is the scar: it plants a file OUTSIDE the root, reaches it ONLY through a
    junction inside the root, and demands that the walk neither rows it nor embeds it.
    ``_winapi.CreateJunction`` needs no elevation on this machine; a machine that refuses even
    that says so through ``skip`` rather than through a silently-green assert.
    """
    root = tmp_path / "corpus_j"
    outside = tmp_path / "outside_j"
    root.mkdir()
    outside.mkdir()
    (root / "a_moi.txt").write_text("Dans le dossier declare.", encoding="utf-8")
    planted = outside / "planted.txt"
    planted.write_text("Hors du dossier declare ; le junction y mene.", encoding="utf-8")
    link = root / "link"
    try:
        import _winapi

        _winapi.CreateJunction(str(outside), str(link))
    except (ImportError, AttributeError, OSError) as exc:
        pytest.skip(f"this machine will not create a junction: {exc!r}")
    client, embedder = FakeClient(), FakeEmbedder()
    try:
        report = run(root, store, client, embedder)
    finally:
        # Removing the junction object only — the target and its file are outside this test's
        # right to touch at all, junction semantics or not.
        with contextlib.suppress(OSError):
            link.rmdir()
    assert report.ok
    assert report.seen == 1 and report.indexed == 1
    assert store.get_file(str(planted)) is None
    upserted_paths = {p["payload"]["path"] for p in client.upserted}
    assert upserted_paths == {str(root / "a_moi.txt")}


def test_a_symlinked_folder_is_never_entered_either(
    tmp_path: Path, store: DocumentsStore
) -> None:
    """The other half of the link sentence, checked rather than assumed (the followlinks
    promise is Python's, but the pruning code now claims both halves, and a claim a test never
    asks about is the defect class this row already got caught in once, above)."""
    root = tmp_path / "corpus_s"
    outside = tmp_path / "outside_s"
    root.mkdir()
    outside.mkdir()
    (root / "a_moi.txt").write_text("Dans le dossier declare.", encoding="utf-8")
    planted = outside / "planted.txt"
    planted.write_text("Hors du dossier declare ; le lien y mene.", encoding="utf-8")
    link = root / "link"
    try:
        os.symlink(str(outside), str(link), target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"this machine will not create a directory symlink without elevation: {exc!r}")
    client, embedder = FakeClient(), FakeEmbedder()
    try:
        report = run(root, store, client, embedder)
    finally:
        with contextlib.suppress(OSError):
            link.unlink()
    assert report.ok
    assert report.seen == 1 and report.indexed == 1
    assert store.get_file(str(planted)) is None
    assert {p["payload"]["path"] for p in client.upserted} == {str(root / "a_moi.txt")}


# ------------------------------------------------------- one file at a time (ADR-167)


def test_updating_a_file_the_index_never_saw_is_refused_before_any_io(
    corpus: Path, store: DocumentsStore
) -> None:
    """No row, no walk — the 166 ``walk_all`` law one layer down: this verb names files the
    index already has a verdict on, and the refusal is a sentence, not a hash of a typed path.
    The zero counters are the proof nothing was opened: no ``load()``, no door, no endpoint."""
    client, embedder = FakeClient(), FakeEmbedder()
    report = run_file(corpus / "note.txt", store, client, embedder)
    assert not report.ok
    assert "is not in the index here" in (report.fatal or "")
    assert "press index on its folder first" in (report.fatal or "")
    assert embedder.load_calls == 0
    assert client.created is None and client.upserted == [] and client.deleted == []


def test_updating_an_unchanged_file_hashes_it_and_calls_no_endpoint(
    corpus: Path, store: DocumentsStore
) -> None:
    """One press on a file nobody edited costs one hash and nothing else — the incremental
    rule serving a per-file press exactly as it serves a walk."""
    run(corpus, store, FakeClient(), FakeEmbedder())
    client, embedder = FakeClient(), FakeEmbedder()
    report = run_file(corpus / "note.txt", store, client, embedder)
    assert (report.seen, report.unchanged, report.indexed, report.retired) == (1, 1, 0, 0)
    assert embedder.batch_sizes == []
    assert client.upserted == [] and client.deleted == []


def test_updating_one_file_retires_nothing_even_when_a_sibling_is_gone(
    corpus: Path, store: DocumentsStore
) -> None:
    """The scope line of ``index_file``, pinned at its sharpest: a second file vanishes from
    disk while this press runs, and this press still may say nothing about it. Retirement is a
    statement about a whole root's walk (module docstring, the docstring's own paragraph); the
    sibling's row survives, and the NEXT full walk still owes — and pays — that retirement."""
    run(corpus, store, FakeClient(), FakeEmbedder())
    (corpus / "note.txt").write_text(ROOT_TEXT + " Et un ajout.", encoding="utf-8")
    (corpus / "notes" / "deux.md").unlink()
    client, embedder = FakeClient(), FakeEmbedder()
    report = run_file(corpus / "note.txt", store, client, embedder)
    assert (report.indexed, report.retired) == (1, 0)
    # delete-before-upsert names this file only:
    assert client.deleted == [("path", str(corpus / "note.txt"))]
    assert store.get_file(str(corpus / "notes" / "deux.md")) is not None

    # The owed retirement is not lost — it just waits for a walk with a complete ``seen``.
    later_client, later_embedder = FakeClient(), FakeEmbedder()
    later = run(corpus, store, later_client, later_embedder)
    assert later.retired == 1
    assert later_client.deleted == [("path", str(corpus / "notes" / "deux.md"))]


def test_an_update_press_retries_a_failed_row(corpus: Path, store: DocumentsStore) -> None:
    """A digest match on a failed verdict is the one match the incremental rule refuses — and
    the per-file press is exactly where that refusal pays off: fix nothing, press, watch it
    get walked again instead of being painted unchanged."""
    (corpus / "casse.pdf").write_bytes(b"%PDF-1.7\nrien de structure ici")
    run(corpus, store, FakeClient(), FakeEmbedder())
    client, embedder = FakeClient(), FakeEmbedder()
    report = run_file(corpus / "casse.pdf", store, client, embedder)
    assert report.unchanged == 0
    assert len(report.failures) == 1 and "not a readable PDF" in report.failures[0][1]
    row = store.get_file(str(corpus / "casse.pdf"))
    assert row is not None and row.status == "failed"


def test_a_file_gone_from_disk_is_said_rather_than_erased(
    corpus: Path, store: DocumentsStore
) -> None:
    """The row says the file was here; the disk says it is not. Neither half rewrites the
    other: no delete is attempted (the vectors of a file nobody removed are nobody's garbage
    yet), and the sentence names the act that ends it — the panel's own remove press."""
    run(corpus, store, FakeClient(), FakeEmbedder())
    (corpus / "note.txt").unlink()
    client, embedder = FakeClient(), FakeEmbedder()
    report = run_file(corpus / "note.txt", store, client, embedder)
    assert not report.ok
    assert "is not on disk anymore" in (report.fatal or "")
    assert "remove the row instead" in (report.fatal or "")
    assert client.deleted == []
    assert store.get_file(str(corpus / "note.txt")) is not None


def test_an_update_press_honours_the_size_ceiling(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ceiling is a law about opening bytes, so it gates the back door too: a file that
    grew past the ceiling since the last walk must not be read by an update press. The empty
    digest on the re-written row is the proof nothing was opened — the walk's idiom, kept.

    (B1, 2026-11-12 audit) The delete assertion used to read ``client.deleted == []``, which
    pinned the hole: the first walk's vectors stood behind the skip row, so search and map
    still quoted the bytes this run swore it never opened. The skip retires them."""
    run(corpus, store, FakeClient(), FakeEmbedder())
    monkeypatch.setattr(index_module, "MAX_FILE_BYTES", 30)
    client, embedder = FakeClient(), FakeEmbedder()
    report = run_file(corpus / "note.txt", store, client, embedder)
    assert (report.skipped, report.indexed, report.unchanged) == (1, 0, 0)
    assert client.upserted == []
    assert client.deleted == [("path", str(corpus / "note.txt"))]
    row = store.get_file(str(corpus / "note.txt"))
    assert row is not None and row.status == "skipped" and row.sha256 == ""
    assert "nothing of it was opened" in row.error


def test_an_update_of_an_owner_file_row_left_by_an_earlier_build_retires_the_vectors(
    corpus: Path, store: DocumentsStore
) -> None:
    """The update door's insurance half of B1, mirroring the walk's.

    A legacy corpus can hold an ``~$`` row that a pre-ADR-161 build indexed with real
    chunks; the panel offers update on it, and the owner rule now refuses the name. The
    refusal writes a skip row - and since the 2026-11-12 audit it retires that build's
    points with it, so the search cannot quote an artefact every door now refuses.
    """
    artefact = corpus / "~$report.docx"
    artefact.write_text("owner lock bytes", encoding="utf-8")
    store.add_source(str(corpus))
    store.record_file(
        path=str(artefact),
        root=str(corpus),
        sha256="cd" * 32,
        size=artefact.stat().st_size,
        mtime=artefact.stat().st_mtime_ns,
        status="indexed",
        chunks=3,
    )
    client, embedder = FakeClient(), FakeEmbedder()
    report = run_file(artefact, store, client, embedder)
    assert (report.skipped, report.indexed) == (1, 0)
    assert client.upserted == []
    assert client.deleted == [("path", str(artefact))]
    row = store.get_file(str(artefact))
    assert row is not None and row.status == "skipped"
    assert "lock artefact" in row.error
