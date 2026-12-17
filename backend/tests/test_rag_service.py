"""The walk's owner between the socket and the index job (ADR-162).

The service is the layer with *opinions*: one walk at a time, stop at file boundaries,
refusals as printed sentences, and the frames that carry all three onto the bus. The walk
itself (``index_root``) and the database dial (``availability``) are pinned in their own
files, so they are fakes here — what is under test is the decision order and the exact
words, which is acceptance (6)'s demand: the panel prints these strings unchanged, so the
strings live in this file verbatim, and a rewording reddens a test rather than a person's
sentence. The bus is **real**, not a recorder: the worker-to-loop bridge
(``call_soon_threadsafe``) is this module's one new mechanism, and a fake bus would have
tested the fake.

The corpus law travels here too: one test asserts outright that removing a root leaves the
person's file on disk, because "remove from the index" is the sentence most likely to be
read as "remove the document".
"""

from __future__ import annotations

import asyncio
import errno
import os
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal

import pytest

from maximus.config import RagConfig
from maximus.events import Event
from maximus.rag import service as service_module
from maximus.rag.embedder import EmbedderUnavailable
from maximus.rag.index import IndexReport
from maximus.rag.qdrant import RagAvailability
from maximus.rag.service import DocumentsService, documents_capability
from maximus.server.bus import EventBus
from maximus.store.db import connect, migrate
from maximus.store.documents import DocumentsStore, FileStatus

# ------------------------------------------------------------------ the sentences (acceptance 6)

REFUSE_RUNNING = (
    "a walk for {root!r} is already running — this build walks one root at a time; "
    "press Stop, or wait for it to finish"
)
REFUSE_DISABLED = (
    "retrieval is switched off (rag.enabled); switch it on in Settings — that switch "
    "needs a restart, and no walk runs until the next launch"
)
REFUSE_EXTRA = (
    "this build cannot embed: the retrieval extra is not installed — run "
    "'uv sync --extra rag' in the dev tree, or use the packaged build, which "
    "carries it (ADR-164)"
)


# ---------------------------------------------------------------------- the harness


@pytest.fixture()
def store(tmp_path: Path) -> Iterator[DocumentsStore]:
    conn = connect(tmp_path / "maximus.db")
    migrate(conn)
    yield DocumentsStore(conn)
    conn.close()


@pytest.fixture()
def corpus(tmp_path: Path) -> Path:
    root = tmp_path / "corpus"
    root.mkdir()
    (root / "note.txt").write_text("Un texte, jamais bouge.", encoding="utf-8")
    return root


class FakeClient:
    """Context-managed and call-recording, shaped like the two methods this service calls:
    the per-file delete (ADR-167) and the map's enumerate scroll (ADR-170)."""

    def __init__(
        self,
        *,
        refuse: bool = False,
        scrolled: list[dict[str, Any]] | None = None,
    ) -> None:
        self.refuse = refuse
        self.deleted: list[tuple[str, str, str]] = []
        self.scrolled_result: list[dict[str, Any]] = scrolled if scrolled is not None else []
        self.scroll_calls: list[tuple[str, Any, int]] = []

    def __enter__(self) -> FakeClient:
        if self.refuse:
            raise OSError(errno.ECONNREFUSED, "Connection refused")
        return self

    def __exit__(self, *exc: object) -> Literal[False]:
        return False

    def delete_points_by_payload(self, name: str, key: str, value: str) -> None:
        self.deleted.append((name, key, value))

    def scroll_points(
        self, name: str, *, with_payload: Any = True, limit: int = 64
    ) -> list[dict[str, Any]]:
        self.scroll_calls.append((name, with_payload, limit))
        return list(self.scrolled_result)


def make_service(
    store: DocumentsStore,
    bus: EventBus,
    *,
    rag: RagConfig | None = None,
    client: FakeClient | None = None,
    embedder_factory: Any = None,
) -> DocumentsService:
    used = client if client is not None else FakeClient()
    return DocumentsService(
        rag_source=lambda: rag if rag is not None else RagConfig(enabled=True),
        store=store,
        data_dir=Path("C:/unused-in-these-tests"),
        bus=bus,
        client_factory=lambda _rag: used,  # type: ignore[arg-type,return-value]
        # ADR-174 opened this seam for the map's query tests; the default is the shipped
        # one: a plain map ask must never dial the factory, so what it returns is moot.
        embedder_factory=embedder_factory or (lambda **_kw: None),  # type: ignore[arg-type]
    )


def drain(subscription: Any) -> list[Event]:
    frames: list[Event] = []
    while True:
        try:
            frames.append(subscription.queue.get_nowait())
        except IndexError:
            return frames


def progress_frames(frames: list[Event]) -> list[dict[str, Any]]:
    """The progress payloads as the bus actually carries them: ``build_event`` stores
    ``model_dump(mode="json", exclude_none=True)``, so a null field is **absent**, and this
    is the same dict the frontend will read — asserting against it asserts the wire."""
    return [f.payload for f in frames if f.type == "documents.progress"]


def canned_availability(report: RagAvailability) -> Any:
    return lambda _rag: report


# ------------------------------------------------------------------ the capability word


def test_the_capability_gate_needs_store_and_extra() -> None:
    """Acceptance (8), said as a function because ``serve`` itself has never had a test.

    A build without the payload gets no chip at all — acceptance's ``-NoRag`` sentence —
    and a build without a store has nothing for the panel to paint. The two gates differ
    from ``rag.enabled``, which is deliberately **not** one: the panel is the surface
    that explains a refused walk, and hiding it while the switch is off hides the
    explanation.
    """
    assert documents_capability(store_present=True, extra_present=True) == ("documents",)
    assert documents_capability(store_present=True, extra_present=False) == ()
    assert documents_capability(store_present=False, extra_present=True) == ()
    assert documents_capability(store_present=False, extra_present=False) == ()


# ------------------------------------------------------------------ the paint


def test_the_surface_paints_the_stored_truth(
    corpus: Path, store: DocumentsStore
) -> None:
    root = str(corpus)
    store.add_source(root)
    store.record_file(
        path=str(corpus / "note.txt"),
        root=root,
        sha256="ab" * 32,
        size=24,
        mtime=0,
        status="indexed",
        chunks=3,
    )
    store.record_file(
        path=str(corpus / "gone.txt"),
        root=root,
        sha256="",
        size=0,
        mtime=0,
        status="failed",
        error="gone.txt is not a readable PDF (not a PDF)",
    )
    service = make_service(store, EventBus())
    surface = service.surface()
    assert surface.running_root == "" and surface.stopping is False
    assert surface.points_count is None  # nobody has counted — not the same as 0
    assert surface.database == "" and surface.problem is None
    assert surface.collection == "maximus_documents"
    assert len(surface.sources) == 1
    source = surface.sources[0]
    assert source.root == root
    assert (source.indexed, source.failed, source.chunks) == (1, 1, 3)


def test_files_payload_pages_the_store_verbatim(corpus: Path, store: DocumentsStore) -> None:
    root = str(corpus)
    store.add_source(root)
    store.record_file(
        path=str(corpus / "note.txt"),
        root=root,
        sha256="cd" * 32,
        size=24,
        mtime=0,
        status="skipped",
        error="note.txt is an Office owner file — words, not the real sentence",
    )
    payload = make_service(store, EventBus()).files_payload(root)
    assert payload.root == root and payload.truncated is False
    assert payload.counts == {"indexed": 0, "failed": 0, "skipped": 1, "chunks": 0}
    row = payload.files[0]
    assert row.status == "skipped" and "owner file" in row.error


# ------------------------------------------------------------------ sources


def test_add_source_refuses_a_path_that_is_not_a_directory(
    tmp_path: Path, store: DocumentsStore, corpus: Path
) -> None:
    missing = str(tmp_path / "nada")
    service = make_service(store, EventBus())
    refusal = service.add_source(missing)
    assert refusal == f"{missing} is not a directory this process can read"
    assert service.surface().problem == refusal
    assert store.list_sources() == []
    # The same sentence ``index_root`` would give as its fatal line — one spelling.
    report = IndexReport(root=missing)
    assert refusal.endswith("is not a directory this process can read")
    assert report.root == missing

    a_file = str(corpus / "note.txt")
    assert service.add_source(a_file) == f"{a_file} is not a directory this process can read"


def test_add_source_refuses_a_folder_this_process_cannot_open(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``is_dir()`` answers True for an unreadable folder; the open check is what says so.

    A walk started on one comes back looking merely empty — ``os.walk`` reports the
    unreadable directory per directory, after the run has begun — so the door in front
    opens the folder once before promising anything about it.
    """

    def boom(_path: Path) -> None:
        raise PermissionError(errno.EACCES, "Access is denied", str(corpus))

    monkeypatch.setattr(os, "scandir", boom)
    service = make_service(store, EventBus())
    refusal = service.add_source(str(corpus))
    assert refusal == f"cannot open {corpus}: Access is denied"
    assert store.list_sources() == []


def test_add_source_is_an_intent_that_can_be_given_once(
    corpus: Path, store: DocumentsStore
) -> None:
    service = make_service(store, EventBus())
    assert service.add_source(str(corpus)) is None
    assert service.add_source(str(corpus)) is None  # neither an error nor a re-index
    assert len(store.list_sources()) == 1
    assert service.surface().problem is None


def test_a_retyped_spelling_of_a_standing_root_gives_no_second_intent(
    corpus: Path, store: DocumentsStore
) -> None:
    """(B2, 2026-11-12 audit) The panel's add box is free text: the SAME folder can arrive as
    ``C:\\docs`` once and ``c:\\DOCS`` once more, and Windows opens both spellings at the
    door. Two standing intents would walk the folder twice, embed every file twice and count
    the corpus twice. The variant answers exactly what a re-add answers - no refusal, no
    second row. Off Windows these spellings really are different folders (normcase is
    identity), so the platform being pinned is stated, not assumed.
    """
    if sys.platform != "win32":  # pragma: no cover - the shipped build is Windows
        pytest.skip("case-insensitive folder naming is the platform being pinned")
    service = make_service(store, EventBus())
    assert service.add_source(str(corpus)) is None
    assert service.add_source(str(corpus).lower()) is None
    assert [source.root for source in store.list_sources()] == [str(corpus)]
    assert service.surface().problem is None


def test_removing_a_root_deletes_vectors_never_files(
    corpus: Path, store: DocumentsStore
) -> None:
    """The corpus law, asserted where it could be broken: the file outlives the removal.

    The one deletion this service makes is of **derived** data — the root's vectors in the
    person's own collection — and the store rows cascade with the intent. The person's
    correction from ADR-161 (*"don't delete my stuff"*) is this assertion.
    """
    root = str(corpus)
    store.add_source(root)
    store.record_file(
        path=str(corpus / "note.txt"),
        root=root,
        sha256="ef" * 32,
        size=24,
        mtime=0,
        status="indexed",
        chunks=2,
    )
    client = FakeClient()
    service = make_service(store, EventBus(), client=client)
    service._points_count = 7  # a stale receipt must not survive its subject
    asyncio.run(service.remove_source(root))
    assert client.deleted == [("maximus_documents", "root", root)]
    assert store.list_sources() == []
    files, _ = store.files_for_root(root)
    assert files == []
    assert (corpus / "note.txt").is_file()  # the corpus law, outright
    assert service.surface().points_count is None  # the old count is no longer a fact
    assert service.surface().problem is None


def test_a_refused_root_delete_leaves_both_halves_standing_naming_so(
    corpus: Path, store: DocumentsStore
) -> None:
    """(B3, 2026-11-12 audit) Re-told in place: this pin used to be
    ``test_a_failed_vector_delete_says_which_half_went``, and its last line —
    ``list_sources() == []`` — pinned the broken ordering. Rows cascaded first, then the
    socket half failed, and the failure was the unrecoverable kind: the vectors stayed in
    the collection, the rows that NAMED them were gone, and the panel had lost the row whose
    button was the retry. The delete is points-first now, exactly the per-file one's order
    (see the sibling pin ``test_a_refused_vector_delete_leaves_both_halves_standing_naming_so``):
    a refused delete leaves row AND vectors standing, and the sentence says nothing went.
    """
    root = str(corpus)
    store.add_source(root)
    store.record_file(
        path=str(corpus / "note.txt"),
        root=root,
        sha256="aa" * 32,
        size=24,
        mtime=0,
        status="indexed",
    )
    service = make_service(store, EventBus(), client=FakeClient(refuse=True))
    asyncio.run(service.remove_source(root))
    note = service.surface().problem or ""
    assert note.startswith(
        f"{root}: its rows are still in the index and its vectors are still in the "
        "collection — nothing was removed ("
    )
    assert note.endswith(")")
    assert [source.root for source in store.list_sources()] == [root]  # the retry stands
    files, _ = store.files_for_root(root)
    assert len(files) == 1, "the cascade went anyway"
    # And the retry actually works: same call, willing socket, both halves go.
    willing = make_service(store, EventBus(), client=FakeClient())
    asyncio.run(willing.remove_source(root))
    assert store.list_sources() == []
    files, _ = store.files_for_root(root)
    assert files == []


# ------------------------------------------------------------------ stop


def test_stop_reports_whether_anything_was_signalled(store: DocumentsStore) -> None:
    service = make_service(store, EventBus())
    assert service.stop() is False  # nothing walking — the route turns this into a sentence
    service._running_root = "D:/walked"
    assert service.stop("D:/other") is False  # names the wrong root, touches nothing
    assert service.stop() is True  # empty means "whatever is running"
    assert service._stopping is True


# ------------------------------------------------------------------ index() refusals (acceptance 6)


def refusing_service(
    store: DocumentsStore, monkeypatch: pytest.MonkeyPatch, *, extra: bool = True
) -> tuple[DocumentsService, EventBus]:
    bus = EventBus()
    if not extra:
        monkeypatch.setattr(service_module, "package_present", lambda: False)
    return make_service(store, bus), bus


def refusal_detail(frames: list[Event]) -> str:
    failed = [f for f in progress_frames(frames) if f["status"] == "failed"]
    assert len(failed) == 1
    sentence: str = failed[0]["detail"]
    return sentence


def test_a_second_walk_is_refused_naming_the_root_that_walks(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, bus = refusing_service(store, monkeypatch)
    service._running_root = "D:/other"
    # The single-flight check answers first even when *everything* else is also wrong
    # (switch off, extra missing): cheapest-check-first is the order a person can act in,
    # and "another walk is running" is the one sentence they can act on right now.
    service._rag = lambda: RagConfig(enabled=False)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.index(str(corpus)))
    frames = drain(sub)
    assert refusal_detail(frames) == REFUSE_RUNNING.format(root="D:/other")
    assert service.surface().problem == REFUSE_RUNNING.format(root="D:/other")
    assert service._running_root == "D:/other"  # the refusal does not disturb the real walk


def test_the_switch_off_is_a_sentence_naming_the_switch(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, bus = refusing_service(store, monkeypatch, extra=False)
    service._rag = lambda: RagConfig(enabled=False)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.index(str(corpus)))
    assert refusal_detail(drain(sub)) == REFUSE_DISABLED


def test_the_missing_extra_names_the_command_that_fixes_it(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, bus = refusing_service(store, monkeypatch, extra=False)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.index(str(corpus)))
    assert refusal_detail(drain(sub)) == REFUSE_EXTRA


def test_a_walk_is_refused_before_a_dead_database(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Acceptance (6)'s three answers, arriving as the panel's words (the reason strings are
    ``availability``'s own, printed unchanged — the three are pinned in test_rag_qdrant)."""
    service, bus = refusing_service(store, monkeypatch)
    dead = "nothing is listening on 127.0.0.1:6333 — is the container running?"
    monkeypatch.setattr(
        service_module, "availability", canned_availability(RagAvailability(False, dead))
    )
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.index(str(corpus)))
    frames = drain(sub)
    assert refusal_detail(frames) == dead
    assert service._running_root is None  # the claimed slot came back
    assert service._stopping is False
    assert "started" not in [f["status"] for f in progress_frames(frames)]
    assert service.surface().database == dead


def test_a_missing_collection_is_a_walk_not_a_refusal(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one False from ``availability`` the walk proceeds on — the walk creates it.

    ADR-160's refusal to create the collection at startup lands here: nobody dials a
    create before an indexing job knows the width.
    """
    service, bus = refusing_service(store, monkeypatch)
    missing = RagAvailability(
        False, "Qdrant answers but there is no collection named maximus_documents",
        collection_missing=True,
    )
    monkeypatch.setattr(service_module, "availability", canned_availability(missing))
    walked: list[str] = []

    def walk(**kwargs: Any) -> IndexReport:
        walked.append(kwargs["root"])
        return IndexReport(root=kwargs["root"])

    monkeypatch.setattr(service_module, "index_root", walk)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.index(str(corpus)))
    assert walked == [str(corpus)]
    # The refusal gate let the walk speak for itself: its own frames, not a failed line.
    assert [f["status"] for f in progress_frames(drain(sub))] == ["started", "finished"]
    assert service.surface().problem is None


# ------------------------------------------------------------------ index() running


def test_a_walk_reports_started_file_and_finished_with_a_receipt(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    service, bus = refusing_service(store, monkeypatch)
    receipt = RagAvailability(
        True, "collection maximus_documents has 7 points", points=7
    )
    monkeypatch.setattr(service_module, "availability", canned_availability(receipt))

    def walk(**kwargs: Any) -> IndexReport:
        report = IndexReport(root=kwargs["root"], seen=2, indexed=2, chunks=5)
        progress = kwargs["progress"]
        progress(report, str(corpus / "note.txt"))
        return report

    monkeypatch.setattr(service_module, "index_root", walk)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.index(str(corpus)))
    frames = progress_frames(drain(sub))
    statuses = [f["status"] for f in frames]
    assert statuses == ["started", "file", "finished"]
    file_frame = frames[1]
    assert file_frame["path"] == str(corpus / "note.txt") and file_frame["seen"] == 2
    closing = frames[2]
    assert (closing["seen"], closing["indexed"], closing["chunks"], closing["failures"]) == (
        2,
        2,
        5,
        0,
    )
    surface = service.surface()
    assert surface.running_root == "" and surface.stopping is False
    assert surface.last_run is not None
    assert surface.last_run.chunks == 5 and surface.last_run.finished_at != ""
    assert surface.points_count == 7  # the receipt, read once at the walk's end
    assert surface.database == "collection maximus_documents has 7 points"


def test_the_stop_flag_crosses_to_a_running_walk_between_files(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Service-level stop: the walk sees the flag at its own boundary, and the panel gets
    ``stopping`` while it waits and ``stopped`` when it lands (the route-level socket test
    in ``test_server_ws.py`` is what proves the socket stays answering throughout)."""
    service, bus = refusing_service(store, monkeypatch)
    monkeypatch.setattr(
        service_module,
        "availability",
        canned_availability(RagAvailability(True, "ok", points=0)),
    )
    # ``threading.Event``, not an asyncio one: the walk runs on a worker thread, and an
    # asyncio.Event set from off-loop is exactly the race the service itself refuses. The
    # loop side polls it with ``await sleep`` so the loop keeps running — which is the
    # whole point of the service, so the test has to practise it too.
    started = threading.Event()

    def walk(**kwargs: Any) -> IndexReport:
        report = IndexReport(root=kwargs["root"])
        started.set()
        deadline = time.monotonic() + 10.0  # generous: a missed wake is a bug, not a timeout
        while not kwargs["stop_requested"]():
            if time.monotonic() > deadline:
                raise AssertionError("the stop never reached the walk")
            time.sleep(0.01)
        report.seen = 1
        report.stopped = True
        return report

    monkeypatch.setattr(service_module, "index_root", walk)
    sub = bus.subscribe(replay_from=0)

    async def main() -> None:
        task = asyncio.create_task(service.index(str(corpus)))
        deadline = time.monotonic() + 10.0
        while not started.is_set():
            if time.monotonic() > deadline:
                raise AssertionError("the walk never started")
            await asyncio.sleep(0.02)
        assert service.stop(str(corpus)) is True
        await task

    asyncio.run(main())
    frames = progress_frames(drain(sub))
    statuses = [f["status"] for f in frames]
    assert statuses == ["started", "stopping", "stopped"]
    surface = service.surface()
    assert surface.last_run is not None and surface.last_run.stopped is True
    assert surface.running_root == "" and surface.stopping is False


# ------------------------------------------------------------------ the database line


def test_the_database_line_is_asked_once_per_process(
    store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(service_module, "package_present", lambda: True)
    service = make_service(store, EventBus(), rag=RagConfig(enabled=False))
    assert service.wants_database_line() is False  # off: the startup line is the sentence
    service._rag = lambda: RagConfig(enabled=True)
    assert service.wants_database_line() is True
    service._running_root = "D:/walked"
    assert service.wants_database_line() is False  # a dial over a live walk counts stale
    service._running_root = None
    monkeypatch.setattr(
        service_module,
        "availability",
        canned_availability(RagAvailability(True, "1.20.0, collection ready", points=3)),
    )
    asyncio.run(service.refresh_database_line())
    assert service.surface().database == "1.20.0, collection ready"
    assert service.surface().points_count == 3
    assert service.wants_database_line() is False  # asked once; the answer is on the panel


# ------------------------------------------------------- the model's reads (ADR-163)


class FakeEmbedder:
    """The one method the read path needs from the embedder."""

    def __init__(self) -> None:
        self.queries: list[str] = []

    def embed_query(self, query: str) -> list[float]:
        self.queries.append(query)
        return [0.2] * 8


class SearchClient:
    """A client that only answers ``search_points`` — and records the limit it was handed."""

    def __init__(self, hits: list[dict[str, Any]] | None = None) -> None:
        self.hits = hits if hits is not None else []
        self.searched: list[tuple[str, int]] = []

    def __enter__(self) -> SearchClient:
        return self

    def __exit__(self, *exc: object) -> None:
        return None

    def search_points(
        self, name: str, vector: list[float], limit: int = 4
    ) -> list[dict[str, Any]]:
        self.searched.append((name, limit))
        return self.hits


OK_PROBE = RagAvailability(
    True,
    "Qdrant 1.20.0 answers at 127.0.0.1:6533, collection maximus_documents holds 49 points",
    points=49,
)


def default_embedder(**_kw: Any) -> FakeEmbedder:
    return FakeEmbedder()


def model_service(
    store: DocumentsStore,
    *,
    probe: Any,
    embedder_factory: Any = None,
    client: SearchClient | None = None,
) -> DocumentsService:
    made = client if client is not None else SearchClient()
    factory = embedder_factory if embedder_factory is not None else default_embedder
    return DocumentsService(
        rag_source=lambda: RagConfig(
            enabled=True, qdrant_port=6533, collection="maximus_documents"
        ),
        store=store,
        data_dir=Path("C:/unused-in-these-tests"),
        bus=EventBus(),
        client_factory=lambda _rag: made,  # type: ignore[arg-type,return-value]
        embedder_factory=factory,  # type: ignore[arg-type]
        availability_probe=probe,
    )


def test_model_search_refuses_the_payload_before_anything_is_built(
    store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No payload: no embedder object, no probe, one sentence with the install door in it."""
    monkeypatch.setattr(service_module, "package_present", lambda: False)

    def no_embedder(**_kw: Any) -> Any:
        raise AssertionError("an embedder was built without the payload")

    def no_probe(_rag: RagConfig) -> Any:
        raise AssertionError("the database was probed without the payload")

    service = model_service(store, probe=no_probe, embedder_factory=no_embedder)
    text, failed = asyncio.run(service.model_search("quel impot ?"))
    assert failed is True
    assert "uv sync --extra rag" in text


def test_model_search_answers_the_probe_sentence_verbatim_when_the_database_is_down(
    store: DocumentsStore,
) -> None:
    down = RagAvailability(
        False, "nothing is listening at 127.0.0.1:6533 - is the container running?"
    )
    embedder = FakeEmbedder()
    service = model_service(store, probe=canned_availability(down))
    text, failed = asyncio.run(service.model_search("x"))
    assert failed is True
    assert "is the container running?" in text, "160's sentence, unchanged, in the model's ear"
    assert embedder.queries == [], "a dead database is refused BEFORE the CPU is paid for"


def test_the_query_embedder_is_one_object_for_the_whole_process(store: DocumentsStore) -> None:
    """The measured economics (2026-11-09): cold embed 1 897 ms, warm 19-25 ms. A fresh
    session per call would make the model pay the weights bill on every question."""
    built: list[FakeEmbedder] = []

    def factory(**_kw: Any) -> FakeEmbedder:
        fresh = FakeEmbedder()
        built.append(fresh)
        return fresh

    client = SearchClient(
        hits=[
            {
                "score": 0.7,
                "payload": {"path": "C:\\x\\a.pdf", "ordinal": 1, "text": "t"},
            }
        ]
    )
    service = model_service(
        store,
        probe=canned_availability(OK_PROBE),
        embedder_factory=factory,
        client=client,
    )
    first, f1 = asyncio.run(service.model_search("une"))
    _second, f2 = asyncio.run(service.model_search("deux"))
    assert (f1, f2) == (False, False)
    assert len(built) == 1, "two questions, one embedder"
    assert built[0].queries == ["une", "deux"]
    assert client.searched == [("maximus_documents", 5), ("maximus_documents", 5)]
    assert "score 0.700" in first


def test_model_status_names_the_refused_files_in_the_extractor_s_words(
    store: DocumentsStore,
) -> None:
    """Acceptance (7): posture, counts and the refused NAMES — the quality tier's finding is
    that a search cannot say "this file was refused", so the status answer must."""
    root = "C:\\Users\\user\\Desktop\\Valmont\\Perrin"
    store.add_source(root)
    store.record_file(
        path=f"{root}\\Acte_naissance_LEO.PDF",
        root=root,
        sha256="aa",
        size=1,
        mtime=0,
        status="failed",
        error="image-only pages (a scan) get no text from this build, which does not OCR",
    )
    store.record_file(
        path=f"{root}\\LMNP.pdf",
        root=root,
        sha256="bb",
        size=2,
        mtime=0,
        status="indexed",
        chunks=31,
    )
    service = model_service(store, probe=canned_availability(OK_PROBE))
    text, failed = asyncio.run(service.model_status())
    assert failed is False
    assert OK_PROBE.reason in text, "availability's sentence travels unchanged"
    assert "49 vectors" in text
    assert "1 indexed, 1 refused, 0 skipped — 31 passages hold text" in text
    assert "Acte_naissance_LEO.PDF" in text
    assert "image-only pages (a scan) get no text" in text, "161's sentence, quoted once"
    assert "present on disk" in text, "the refusal line the row exists to draw"


def test_model_status_never_paints_an_uncounted_count_as_zero(store: DocumentsStore) -> None:
    uncounted = RagAvailability(
        True, "Qdrant 1.20.0 answers at 127.0.0.1:6533, collection maximus_documents", points=None
    )
    service = model_service(store, probe=canned_availability(uncounted))
    text, failed = asyncio.run(service.model_status())
    assert failed is False
    assert "were not counted" in text
    assert "0 vectors" not in text, "162's rule, now in the model's copy of the surface too"


def test_model_status_without_sources_names_the_human_path(store: DocumentsStore) -> None:
    service = model_service(store, probe=canned_availability(OK_PROBE))
    text, _failed = asyncio.run(service.model_status())
    assert "no folders have been added yet" in text
    assert "never this tool" in text, "the index decision stays the person's (ADR-157 stance)"


# ------------------------------------------------------- the night clock's view (ADR-165)


def test_a_walk_hands_the_clock_its_own_summary(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fire sums several roots into one ``doc_runs`` row without re-querying the store:
    ``index``'s return value is the walk's own receipt, and the night clock is its only reader.

    The socket still ignores the value — ADR-162's frames carry the same numbers to the panel —
    but the row is written by a caller that is not a socket, and re-reading the store mid-walk
    would read the *next* root's rows as this one's."""
    service, _bus = refusing_service(store, monkeypatch)
    monkeypatch.setattr(
        service_module,
        "availability",
        canned_availability(RagAvailability(True, "ok", points=7)),
    )

    def walk(**kwargs: Any) -> IndexReport:
        return IndexReport(root=kwargs["root"], seen=2, unchanged=1, indexed=1, chunks=5)

    monkeypatch.setattr(service_module, "index_root", walk)
    summary = asyncio.run(service.index(str(corpus)))
    assert summary is not None
    assert summary.root == str(corpus)
    assert (summary.seen, summary.unchanged, summary.indexed, summary.chunks) == (2, 1, 1, 5)
    assert summary.failures == 0 and summary.stopped is False and summary.fatal == ""
    assert summary.finished_at != "", "the row the clock writes needs a closing instant"


def test_a_refused_walk_hands_the_clock_nothing_to_sum(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``None`` is the refusal travelling as a value; ``last_refusal`` is the sentence the panel
    just watched. Both together are what makes the fire's row name the refusal instead of
    counting the root as walked."""
    service, _bus = refusing_service(store, monkeypatch)
    service._rag = lambda: RagConfig(enabled=False)
    assert asyncio.run(service.index(str(corpus))) is None
    assert service.last_refusal == REFUSE_DISABLED
    service._rag = lambda: RagConfig(enabled=True)
    service._running_root = "D:/walking"
    assert asyncio.run(service.index(str(corpus))) is None
    assert service.last_refusal == REFUSE_RUNNING.format(root="D:/walking")


def test_the_augment_hook_paints_inside_every_surface(store: DocumentsStore) -> None:
    """The one painter of ``documents.state`` — hello *and* frames — carries the clock's fields
    from inside ``surface()``. This is what lets the scheduler own no bus at all: a second
    publisher would be two truths about one drawer, and the hook is where they stay one."""
    bus = EventBus()
    service = make_service(store, bus)
    assert service.surface().schedule == ""  # no clock installed: the paint says so

    service.set_state_augment(
        lambda paint: paint.model_copy(
            update={"schedule": "04:30", "schedule_enabled": True}
        )
    )
    assert service.surface().schedule == "04:30"
    sub = bus.subscribe(replay_from=0)
    service.publish_state()
    frames = [f for f in drain(sub) if f.type == "documents.state"]
    assert len(frames) == 1 and frames[0].payload["schedule"] == "04:30"

    service.set_state_augment(None)
    assert service.surface().schedule == "", "removing the hook removes the fields, not a patch"


def test_walk_running_and_last_refusal_answer_the_clocks_two_questions(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Asked before firing (does a press at 01:59 hold the slot?) and after (what did the panel
    just print?) — the fire defers on the first and writes its refusal sentence on the second."""
    service, _bus = refusing_service(store, monkeypatch)
    assert service.walk_running is False and service.last_refusal is None

    service._rag = lambda: RagConfig(enabled=False)
    asyncio.run(service.index(str(corpus)))
    assert service.walk_running is False, "the refusal never claimed the slot"
    assert service.last_refusal == REFUSE_DISABLED

    monkeypatch.setattr(
        service_module,
        "availability",
        canned_availability(RagAvailability(True, "ok", points=0)),
    )
    monkeypatch.setattr(
        service_module, "index_root", lambda **kw: IndexReport(root=kw["root"])
    )
    service._rag = lambda: RagConfig(enabled=True)
    asyncio.run(service.index(str(corpus)))
    assert service.last_refusal is None, "a walk that went through clears the old refusal"


# ------------------------------------------------------------------ walk_all (ADR-166)

REFUSE_EMPTY = "no folder is declared in the Documents panel — nothing to walk"


def walking_seams(monkeypatch: pytest.MonkeyPatch, recorder: list[str]) -> None:
    """The two dial-outs faked the way every walk test here fakes them, recording order."""

    def walk(**kwargs: Any) -> IndexReport:
        recorder.append(kwargs["root"])
        return IndexReport(root=kwargs["root"])

    monkeypatch.setattr(
        service_module,
        "availability",
        canned_availability(RagAvailability(True, "ok", points=0)),
    )
    monkeypatch.setattr(service_module, "index_root", walk)


def test_walk_all_walks_every_declared_root_in_listed_order(
    tmp_path: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """One press, the fire's loop: each declared root through ``index``, in ``list_sources``
    order — the order the panel lists them, which is the order a person can point at."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    store.add_source(str(a))
    store.add_source(str(b))
    bus = EventBus()
    service = make_service(store, bus)
    walked: list[str] = []
    walking_seams(monkeypatch, walked)
    sub = bus.subscribe(replay_from=0)
    results = asyncio.run(service.walk_all())

    assert walked == [str(a), str(b)]
    assert [root for root, _ in results] == [str(a), str(b)]
    assert all(summary is not None for _, summary in results)
    frames = progress_frames(drain(sub))
    assert [f["status"] for f in frames] == ["started", "finished", "started", "finished"]
    assert [f["root"] for f in frames] == [str(a), str(a), str(b), str(b)]


def test_walk_all_with_nothing_declared_refuses_with_the_clocks_own_sentence(
    store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The empty-corpus fact gets ONE spelling between the fire's ledger note and a press's
    refusal line — and the press says it before any dial-out, the way the fire never dials."""
    bus = EventBus()
    service = make_service(store, bus)
    walked: list[str] = []
    walking_seams(monkeypatch, walked)
    sub = bus.subscribe(replay_from=0)
    assert asyncio.run(service.walk_all()) == []
    assert walked == []
    assert refusal_detail(drain(sub)) == REFUSE_EMPTY
    assert service.surface().problem == REFUSE_EMPTY


def test_a_walk_all_press_while_a_root_walks_meets_the_single_flight_sentence(
    store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The one-slot rule is not a per-folder rule — it is a per-process rule, and a press
    that walks *all* folders is asking for the slot the walking folder already holds. The
    refusal frame carries no root of its own: the press named none."""
    bus = EventBus()
    service = make_service(store, bus)
    service._running_root = "D:/other"
    walked: list[str] = []
    walking_seams(monkeypatch, walked)
    sub = bus.subscribe(replay_from=0)
    assert asyncio.run(service.walk_all()) == []
    frames = progress_frames(drain(sub))
    assert len(frames) == 1
    assert frames[0]["root"] == "", "the press has no root; the frame must not invent one"
    assert frames[0]["detail"] == REFUSE_RUNNING.format(root="D:/other")
    assert walked == []
    assert service._running_root == "D:/other"  # the refusal does not disturb the real walk


def test_a_stopped_root_ends_the_walk_all_sequence(
    tmp_path: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The deviation from the fire, pinned: a Stop press says *stop* to this walk, and the
    folders still after the one that stopped were never asked for. The fire does not break —
    severing a fire is a disconnect, not a Stop — and this does."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    store.add_source(str(a))
    store.add_source(str(b))
    bus = EventBus()
    service = make_service(store, bus)
    walked: list[str] = []

    def walk(**kwargs: Any) -> IndexReport:
        walked.append(kwargs["root"])
        return IndexReport(root=kwargs["root"], stopped=kwargs["root"] == str(a))

    monkeypatch.setattr(
        service_module,
        "availability",
        canned_availability(RagAvailability(True, "ok", points=0)),
    )
    monkeypatch.setattr(service_module, "index_root", walk)
    results = asyncio.run(service.walk_all())
    assert walked == [str(a)], "the sequence kept walking after the person said Stop"
    assert len(results) == 1 and results[0][1] is not None and results[0][1].stopped


def test_a_refused_root_does_not_end_the_walk_all_sequence(
    tmp_path: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other half of that deviation: a folder that fell off the disk refuses in its own
    sentence and the sequence walks on — exactly what the fire does past a refusal, because
    one unreadable folder must not silently cancel the night, nor a person's press."""
    # Names chosen so the store's own order (``added_at, root`` — same-second adds tie on
    # root) and the insertion order are the SAME order: the refused root sits between the
    # two walkable ones no matter how the timestamps land.
    a = tmp_path / "a1-keep"
    a.mkdir()
    ghost = str(tmp_path / "b2-gone")  # stored by the store, which does not check; ``index`` does
    c = tmp_path / "c3-keep"
    c.mkdir()
    store.add_source(str(a))
    store.add_source(ghost)
    store.add_source(str(c))
    bus = EventBus()
    service = make_service(store, bus)
    walked: list[str] = []
    walking_seams(monkeypatch, walked)
    sub = bus.subscribe(replay_from=0)
    results = asyncio.run(service.walk_all())

    assert walked == [str(a), str(c)]
    assert [root for root, summary in results] == [str(a), ghost, str(c)]
    assert results[1][1] is None
    failed = [f for f in progress_frames(drain(sub)) if f["status"] == "failed"]
    assert len(failed) == 1
    assert failed[0]["root"] == ghost
    assert failed[0]["detail"] == f"{ghost} is not a directory this process can read"


def test_a_walk_all_press_writes_no_run_ledger_row(
    tmp_path: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-165's deviation, still standing after 166: the ledger's only writer is the night
    clock. A press lives or dies on the panel's state line — a person's walk that answered
    the drawer's own last-run line would also, wrongfully, answer last night's receipt."""
    a = tmp_path / "a"
    a.mkdir()
    store.add_source(str(a))
    bus = EventBus()
    service = make_service(store, bus)
    walking_seams(monkeypatch, [])
    asyncio.run(service.walk_all())
    assert store.last_run() is None, "a press wrote the clock's ledger"
    assert service.surface().last_run is not None  # the panel's line is still painted


# ------------------------------------------------- the person's per-file verbs (ADR-167)

REFUSE_NO_ROW_UPDATE = (
    "{path} is not in the index here — press index on its folder first; a one-file update "
    "can only name a file this index already has a verdict on"
)
REFUSE_NO_ROW_REMOVE = (
    "{path} is not in the index here — press index on its folder first; a per-file remove "
    "can only name a file this index already has a row for"
)
# ADR-170's two open_file refusals, spelled verbatim as `service.open_file` prints them.
REFUSE_NO_ROW_OPEN = (
    "{path} is not in the index here — press index on its folder first; the map "
    "can only open a file this index already has a row for"
)
REFUSE_GONE_FROM_DISK = (
    "{path} has a row but no longer sits on disk — nothing was handed to the operating "
    "system. The row and its vectors retire at that folder's next walk."
)


def indexed_row(store: DocumentsStore, corpus: Path) -> str:
    """The panel-visible precondition every per-file press needs: a declared root and a row."""
    root = str(corpus)
    store.add_source(root)
    path = str(corpus / "note.txt")
    store.record_file(
        path=path, root=root, sha256="aa" * 32, size=24, mtime=0, status="indexed", chunks=2
    )
    return path


def files_frames(frames: list[Event]) -> list[dict[str, Any]]:
    return [f.payload for f in frames if f.type == "documents.files"]


def fake_index_file(monkeypatch: pytest.MonkeyPatch, report: IndexReport) -> list[str]:
    """Fakes the one seam that leaves for the collection, recording the named path."""
    called: list[str] = []

    def fake(*, path: str, **_kw: Any) -> IndexReport:
        called.append(path)
        return report

    monkeypatch.setattr(service_module, "index_file", fake)
    return called


def test_an_update_press_meets_the_single_flight_sentence_naming_the_walking_root(
    corpus: Path, store: DocumentsStore
) -> None:
    """Cheapest-check-first, restated for the new verb: the slot check answers before the
    switches, before the row lookup, before any dial — and the refusal frame carries **no
    root of its own** (the press named a file, not a folder; 166's rootless rule)."""
    bus = EventBus()
    service = make_service(store, bus)
    service._running_root = "D:/other"
    sub = bus.subscribe(replay_from=0)
    assert asyncio.run(service.update_file(str(corpus / "note.txt"))) is None
    frames = progress_frames(drain(sub))
    assert len(frames) == 1
    assert frames[0]["root"] == ""
    assert frames[0]["detail"] == REFUSE_RUNNING.format(root="D:/other")


@pytest.mark.parametrize("switch_off", [True, False], ids=["switch-off", "extra-missing"])
def test_an_update_press_asks_the_same_switch_sentences_as_a_walk(
    corpus: Path,
    store: DocumentsStore,
    monkeypatch: pytest.MonkeyPatch,
    switch_off: bool,
) -> None:
    """One spelling each (``_switch_refusal``), and the per-file press asks both: "no walk
    runs until the next launch" is just as true of one file as of a folder."""
    monkeypatch.setattr(service_module, "package_present", lambda: switch_off)
    bus = EventBus()
    rag = RagConfig(enabled=not switch_off)
    service = make_service(store, bus, rag=rag)
    sub = bus.subscribe(replay_from=0)
    assert asyncio.run(service.update_file(str(corpus / "note.txt"))) is None
    frames = progress_frames(drain(sub))
    assert len(frames) == 1 and frames[0]["root"] == ""
    assert frames[0]["detail"] == (REFUSE_DISABLED if switch_off else REFUSE_EXTRA)


def test_an_update_press_on_an_unrowed_file_refuses_by_name(
    corpus: Path, store: DocumentsStore
) -> None:
    """166's law one layer down: the press names files, and only files THIS index already
    has a verdict on — a typed path with no row gets the sentence, not a hash."""
    bus = EventBus()
    service = make_service(store, bus)
    sub = bus.subscribe(replay_from=0)
    path = str(corpus / "jamais-indexe.txt")
    assert asyncio.run(service.update_file(path)) is None
    assert refusal_detail(drain(sub)) == REFUSE_NO_ROW_UPDATE.format(path=path)
    assert service.surface().problem == REFUSE_NO_ROW_UPDATE.format(path=path)


def test_an_update_press_claims_the_row_s_root_and_frames_the_one_file(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The running shape: the slot is the **row's** root (never the path's parent), the
    started/finished frames name the file, the receipt repaints the panel, and the fresh
    page rides back without a second press. No ``doc_runs`` row — the ledger's one writer
    stays the clock (165's rule, 166's deviation, kept a third time)."""
    path = indexed_row(store, corpus)
    bus = EventBus()
    service = make_service(store, bus)
    monkeypatch.setattr(
        service_module,
        "availability",
        canned_availability(RagAvailability(True, "ok", points=7)),
    )
    called = fake_index_file(
        monkeypatch,
        IndexReport(root=str(corpus), seen=1, indexed=1, chunks=4),
    )
    sub = bus.subscribe(replay_from=0)
    summary = asyncio.run(service.update_file(path))
    assert called == [path]

    frames = drain(sub)
    progress = progress_frames(frames)
    assert [f["status"] for f in progress] == ["started", "finished"]
    assert {f["root"] for f in progress} == {str(corpus)}
    assert {f["path"] for f in progress} == {path}
    closing = progress[1]
    assert (closing["seen"], closing["indexed"], closing["chunks"], closing["failures"]) == (
        1,
        1,
        4,
        0,
    )
    assert summary is not None
    assert summary.retired == 0 and summary.stopped is False
    assert summary.root == str(corpus) and summary.chunks == 4
    surface = service.surface()
    assert surface.running_root == "" and surface.stopping is False
    assert surface.points_count == 7  # the walk's end-of-run receipt dial, kept per press
    assert store.last_run() is None, "a per-file press wrote the clock's ledger"
    pages = files_frames(frames)
    assert len(pages) == 1
    assert pages[0]["root"] == str(corpus) and pages[0]["query"] == ""
    assert [row["path"] for row in pages[0]["files"]] == [path]


def test_a_failed_update_names_the_file_s_sentence_in_the_closing_frame(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """For ONE file the failure sentence is the news of the run, so the frame says out loud
    what the row wrote down — a folder walk leaves this to its hundreds of rows; this has one."""
    path = indexed_row(store, corpus)
    bus = EventBus()
    service = make_service(store, bus)
    monkeypatch.setattr(
        service_module,
        "availability",
        canned_availability(RagAvailability(True, "ok", points=0)),
    )
    report = IndexReport(root=str(corpus), seen=1)
    report.failures.append((path, "note.txt: indexing failed (RuntimeError: embedder exploded)"))
    fake_index_file(monkeypatch, report)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.update_file(path))
    closing = progress_frames(drain(sub))[-1]
    assert closing["status"] == "finished"  # a per-file failure is still a completed press
    assert closing["detail"] == "note.txt: indexing failed (RuntimeError: embedder exploded)"
    assert closing["failures"] == 1


def test_a_fatally_failed_update_fails_the_frame_and_says_why(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fatal shapes (payload refused before the walk, collection gone mid-press) close
    the press as ``failed`` and put the sentence on the surface — the panel must not paint
    an update that never ran as a quiet success."""
    path = indexed_row(store, corpus)
    bus = EventBus()
    service = make_service(store, bus)
    monkeypatch.setattr(
        service_module,
        "availability",
        canned_availability(RagAvailability(True, "ok", points=0)),
    )
    fake_index_file(
        monkeypatch, IndexReport(root="", fatal="cannot start indexing note.txt: no weights")
    )
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.update_file(path))
    closing = progress_frames(drain(sub))[-1]
    assert closing["status"] == "failed"
    assert "no weights" in closing["detail"]
    assert service.surface().problem == "cannot start indexing note.txt: no weights"


def test_a_dead_database_refuses_an_update_and_gives_the_slot_back(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Claim-first, dial-second stays true here — and the claimed slot comes back, exactly
    as ``index()``'s dead-database test pins for a folder walk."""
    path = indexed_row(store, corpus)
    bus = EventBus()
    service = make_service(store, bus)
    dead = "nothing is listening on 127.0.0.1:6333 — is the container running?"
    monkeypatch.setattr(
        service_module, "availability", canned_availability(RagAvailability(False, dead))
    )
    called = fake_index_file(monkeypatch, IndexReport(root=str(corpus)))
    sub = bus.subscribe(replay_from=0)
    assert asyncio.run(service.update_file(path)) is None
    frames = progress_frames(drain(sub))
    assert [f["status"] for f in frames] == ["failed"]
    assert frames[0]["detail"] == dead
    assert called == [], "the refusal stopped the press before the collection was dialled"
    assert service._running_root is None


def test_a_press_from_a_search_page_repaints_the_search_not_the_folder(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The ``query`` echo earns its place on the command: the person pressed update from
    the page they were LOOKING AT, and that page must repaint — not the folder list they
    had left behind. Without the echo the row would vanish from the search page while its
    verdict changed underneath."""
    path = indexed_row(store, corpus)
    bus = EventBus()
    service = make_service(store, bus)
    monkeypatch.setattr(
        service_module,
        "availability",
        canned_availability(RagAvailability(True, "ok", points=0)),
    )
    fake_index_file(monkeypatch, IndexReport(root=str(corpus), seen=1, indexed=1, chunks=1))
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.update_file(path, query="note"))
    pages = files_frames(drain(sub))
    assert pages[0]["query"] == "note"
    assert pages[0]["root"] == "", "a search page is corpus-wide; it has no folder root"
    assert pages[0]["counts"] == {"indexed": 1, "failed": 0, "skipped": 0, "chunks": 2}

    # And the folder page still comes back for a press made from it (query empty).
    sub2 = bus.subscribe(replay_from=0)
    asyncio.run(service.update_file(path))
    pages = files_frames(drain(sub2))
    assert pages[0]["query"] == "" and pages[0]["root"] == str(corpus)


def test_a_remove_press_forgets_one_row_and_deletes_only_its_points(
    corpus: Path, store: DocumentsStore
) -> None:
    """The per-file sibling of the corpus-law test above it: delete ONE file's vectors and
    ONE row, and the file on disk outlives it — the armed panel button prints this promise,
    and this assertion is the sentence made checkable."""
    path = indexed_row(store, corpus)
    client = FakeClient()
    bus = EventBus()
    service = make_service(store, bus, client=client)
    service._points_count = 9  # a stale receipt must not survive its subject (162's rule)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.remove_file(path))
    assert client.deleted == [("maximus_documents", "path", path)]
    assert store.get_file(path) is None
    assert (corpus / "note.txt").is_file()  # the corpus law, at the per-file depth
    assert service.surface().points_count is None
    assert service.surface().problem is None
    pages = files_frames(drain(sub))
    assert pages[0]["files"] == []
    assert store.last_run() is None, "no press signs the clock's ledger"


def test_a_remove_press_never_asks_a_switch(
    corpus: Path, store: DocumentsStore
) -> None:
    """The named asymmetry (docstring, ``_switch_refusal``): cleanup of derived data is
    exactly what a person whose retrieval is switched off may still need — refusing it
    would strand the rows and points the switch is about. ``remove_source`` never checked,
    and neither does this."""
    path = indexed_row(store, corpus)
    client = FakeClient()
    service = make_service(store, EventBus(), client=client, rag=RagConfig(enabled=False))
    asyncio.run(service.remove_file(path))
    assert client.deleted == [("maximus_documents", "path", path)]
    assert store.get_file(path) is None


def test_a_remove_press_while_a_root_walks_refuses_without_touching_anything(
    corpus: Path, store: DocumentsStore
) -> None:
    """The one shared refusal the remove press DOES meet — the slot a real walk holds — and
    it stops everything, row included: mid-walk, the panel's per-file buttons are greyed;
    over the wire, a late click gets this sentence and a still-standing row."""
    path = indexed_row(store, corpus)
    client = FakeClient()
    bus = EventBus()
    service = make_service(store, bus, client=client)
    service._running_root = str(corpus)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.remove_file(path))
    frames = progress_frames(drain(sub))
    assert len(frames) == 1 and frames[0]["root"] == ""
    assert frames[0]["detail"] == REFUSE_RUNNING.format(root=str(corpus))
    assert client.deleted == []
    assert store.get_file(path) is not None


def test_a_remove_press_on_an_unrowed_file_refuses_by_name(
    corpus: Path, store: DocumentsStore
) -> None:
    path = str(corpus / "jamais-indexe.txt")
    bus = EventBus()
    service = make_service(store, bus)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.remove_file(path))
    assert refusal_detail(drain(sub)) == REFUSE_NO_ROW_REMOVE.format(path=path)


def test_a_refused_vector_delete_leaves_both_halves_standing_naming_so(
    corpus: Path, store: DocumentsStore
) -> None:
    """The reversal of ``remove_source``'s ordering, pinned by its consequence: here BOTH
    halves are this call's to attempt, so points go first and a refused delete leaves
    row AND vectors standing — nothing half-gone — with the sentence saying exactly that."""
    path = indexed_row(store, corpus)
    service = make_service(store, EventBus(), client=FakeClient(refuse=True))
    asyncio.run(service.remove_file(path))
    note = service.surface().problem or ""
    assert note.startswith(
        f"{path}: its row is still in the index and its vectors are still in the "
        "collection — nothing was removed ("
    )
    assert note.endswith(")")
    assert store.get_file(path) is not None, "the row went anyway"


def test_a_search_page_is_a_payload_the_service_answers_whole(
    tmp_path: Path, store: DocumentsStore
) -> None:
    """``files_payload``'s query branch: folder-agnostic rows, corpus-wide counts, and the
    page says WHICH page it is (``root == ""`` plus the echoed needle) — the frontend draws
    this payload's words, it does not invent them."""
    a, b = tmp_path / "a", tmp_path / "b"
    a.mkdir()
    b.mkdir()
    store.add_source(str(a))
    store.add_source(str(b))
    for path, root, chunks in [
        (str(a / "rapport2024.txt"), str(a), 2),
        (str(b / "sub" / "rapport2023.pdf"), str(b), 5),
        (str(b / "billet.txt"), str(b), 1),
    ]:
        store.record_file(
            path=path, root=root, sha256="aa", size=1, mtime=0, status="indexed", chunks=chunks
        )
    payload = make_service(store, EventBus()).files_payload(str(a), query="rapport")
    assert payload.root == "" and payload.query == "rapport"
    assert {f.path for f in payload.files} == {
        str(a / "rapport2024.txt"),
        str(b / "sub" / "rapport2023.pdf"),
    }
    assert payload.counts == {"indexed": 3, "failed": 0, "skipped": 0, "chunks": 8}
    assert payload.truncated is False


# ------------------------------------------------------- the map and the open press (ADR-170)


def map_frames(frames: list[Event]) -> list[dict[str, Any]]:
    return [f.payload for f in frames if f.type == "documents.map"]


def picked_frames(frames: list[Event]) -> list[dict[str, Any]]:
    return [f.payload for f in frames if f.type == "documents.pick_folder"]


def fake_dialog(
    monkeypatch: pytest.MonkeyPatch, *, returns: str, raises: str | None = None
) -> list[int]:
    """ADR-172's fake-tier law, copied from ``fake_os_hand_off``: the folder dialog is
    patched at its door, so NO test ever opens a real window on the machine running the
    gate. ``raises`` answers with ``PickerUnavailable`` — the sentence a build without Tk
    owes — and the returned list COUNTS the calls, because a refusal that still dialled
    the dialog is a dialog that opens to lie."""
    from maximus import ospick

    calls: list[int] = []

    def pick_directory() -> str:
        calls.append(1)
        if raises is not None:
            raise ospick.PickerUnavailable(raises)
        return returns

    # Patch ``ospick``'s OWN door, not ``service.ospick`` — the service holds the module by
    # reference, the fake-tier law says patch the door, and mypy names the difference
    # (a module does not re-export its imports for attribute access).
    monkeypatch.setattr(ospick, "pick_directory", pick_directory)
    return calls


def ok_availability() -> Any:
    return canned_availability(RagAvailability(True, "1.20.0, collection ready", points=0))


def scrolled_point(path: str, root: str, vector: list[float]) -> dict[str, Any]:
    return {"payload": {"path": path, "root": root}, "vector": vector}


def fake_os_hand_off(
    monkeypatch: pytest.MonkeyPatch, *, raise_with: str | None = None
) -> list[str]:
    """The ONE fake ADR-170's probe law demands at test depth: the OS hand-off is faked,
    so no test ever launches a real program. Windows asks via ``os.startfile`` (the door
    ``osopen.hand_to_os`` takes); the never-shipped non-Windows branch is answered through
    its own door so the fake tier tells the same story on any gate machine."""
    handed: list[str] = []

    def startfile(target: str) -> None:
        if raise_with is not None:
            raise OSError(raise_with)
        handed.append(target)

    if sys.platform == "win32":
        monkeypatch.setattr(os, "startfile", startfile)
    else:  # pragma: no cover - the shipped build is Windows; the fake mirrors the other branch
        import webbrowser

        def open_uri(_uri: str) -> bool:
            if raise_with is not None:
                raise OSError(raise_with)
            return True

        monkeypatch.setattr(webbrowser, "open", open_uri)
    return handed


def test_the_map_over_a_running_walk_meets_the_slot_without_claiming_it(
    store: DocumentsStore,
) -> None:
    """The docstring's one asymmetry, pinned: ``get_map`` takes no slot — but a scroll
    racing a live walk would return a collection mid-write, and half-written geometry is
    the one lie this panel will not tell. So the map MEETS the slot with the same sentence
    every other press meets, and the collection is never dialled."""
    bus = EventBus()
    client = FakeClient()
    service = make_service(store, bus, client=client)
    service._running_root = "D:/marche"
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.get_map())
    frames = drain(sub)
    assert map_frames(frames) == []
    assert refusal_detail(frames) == REFUSE_RUNNING.format(root="D:/marche")
    assert client.scroll_calls == [], "the refusal stopped the ask before the scroll"


def test_the_map_refuses_a_database_that_will_not_answer_with_its_own_sentence(
    store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    dead = "nothing is listening on 127.0.0.1:6533 — is the container running?"
    monkeypatch.setattr(
        service_module, "availability", canned_availability(RagAvailability(False, dead))
    )
    bus = EventBus()
    client = FakeClient()
    service = make_service(store, bus, client=client)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.get_map())
    frames = drain(sub)
    assert map_frames(frames) == []
    assert refusal_detail(frames) == dead
    assert client.scroll_calls == []
    # The door's line still paints the panel, map press or not — the same database line
    # the walk's refusals leave standing.
    assert service.surface().database == dead


def test_the_map_over_an_absent_collection_is_an_empty_map_not_a_refusal(
    store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The availability door's ONE exception, widened to this verb on purpose: "plot what
    the collection says" over nothing honestly IS nothing. The panel has its own posture
    for that posture; a refusal would be the panel inventing an emergency the corpus does
    not have."""
    missing = RagAvailability(
        False, "collection 'maximus_documents' is not in this database", collection_missing=True
    )
    monkeypatch.setattr(service_module, "availability", canned_availability(missing))
    bus = EventBus()
    client = FakeClient()
    service = make_service(store, bus, client=client)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.get_map())
    frames = drain(sub)
    assert [f["status"] for f in progress_frames(frames)] == [], "no refusal frame"
    # ADR-174 grew the frame, so this exact-shape pin grew with it — honestly: no
    # collection means NO layout drew (PCA is the never-drew default) and nothing was
    # embedded, so `searched` stays "" and the ranking receipt stays absent. A searched
    # ask over a missing collection answers this same frame, keywords unembedded.
    assert map_frames(frames) == [
        {"nodes": [], "points": 0, "truncated": False, "layout": "pca", "searched": ""}
    ]
    assert client.scroll_calls == [], "the door answered before the scroll was dialled"
    assert service.surface().problem is None


def test_the_map_draws_one_ball_per_store_row_from_the_scrolled_vectors(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole read path at once: scroll in, aggregate per path, project, and the
    FRAME the panel will paint. Pinned at this depth because every layer above just moves
    this payload. The geometry itself is pinned in ``test_rag_map.py``; what is pinned HERE
    is the wiring — points counted from the scroll including the ghost the store has no row
    for, nodes in the store's order with the store's verdicts, links where the vectors
    agree, and a fresh ``points_count`` on the surface the chip reads."""
    root = str(corpus)
    store.add_source(root)
    # b first, a second: the store pages `indexed_at DESC`, and with path ASC as the tie-
    # break, BOTH orders put a first — so the asserted order cannot come from a clock tie.
    # Annotated with the store's OWN verdict type (the three-way pin's lesson in import form:
    # read the spelling off the definition, never restate it as str):
    verdicts: list[tuple[str, FileStatus, int]] = [("b.md", "indexed", 1), ("a.md", "failed", 2)]
    for name, status, chunks in verdicts:
        store.record_file(
            path=str(corpus / name),
            root=root,
            sha256="aa",
            size=1234 if name == "a.md" else 77,
            mtime=0,
            status=status,
            chunks=chunks,
        )
    client = FakeClient(
        scrolled=[
            scrolled_point(str(corpus / "a.md"), root, [1.0, 0.0, 0.0]),
            scrolled_point(str(corpus / "a.md"), root, [0.8, 0.2, 0.0]),  # second chunk, same file
            scrolled_point(str(corpus / "b.md"), root, [0.9, 0.435889894354067, 0.0]),
            scrolled_point(str(corpus / "ghost.md"), root, [0.0, 0.0, 1.0]),  # no row: invisible
        ]
    )
    monkeypatch.setattr(service_module, "availability", ok_availability())
    bus = EventBus()
    service = make_service(store, bus, client=client)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.get_map())
    frames = drain(sub)
    body = map_frames(frames)
    assert len(body) == 1
    assert body[0]["points"] == 4  # the scroll's receipt, ghost included
    nodes = body[0]["nodes"]
    assert [n["path"] for n in nodes] == [str(corpus / "a.md"), str(corpus / "b.md")]
    assert nodes[0]["chunks"] == 2 and nodes[0]["size"] == 1234
    # The row answers for the verdict, so a `failed` ball and the file list print the same word:
    assert nodes[0]["status"] == "failed" and nodes[1]["status"] == "indexed"
    assert "ghost.md" not in str(nodes)
    # a's mean vector sits at cosine ~0.94 from b — above the floor, so they link each other:
    assert [n["path"] for n in nodes[0]["neighbours"]] == [str(corpus / "b.md")]
    assert 0.9 < nodes[0]["neighbours"][0]["sim"] < 1.0
    assert body[0]["truncated"] is False
    assert service.surface().points_count == 4, "the scroll's count reaches the chip's line"
    assert client.scroll_calls == [("maximus_documents", ["path", "root"], 64)]


def test_the_map_asks_no_switch(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seeing what your vectors actually say is exactly what a person whose retrieval is
    switched off may still want — ``remove_file``'s named asymmetry, widened to the map:
    no ``REFUSE_DISABLED`` frame, one map frame."""
    root = str(corpus)
    store.add_source(root)
    store.record_file(
        path=str(corpus / "note.txt"),
        root=root,
        sha256="aa",
        size=24,
        mtime=0,
        status="indexed",
        chunks=1,
    )
    monkeypatch.setattr(service_module, "availability", ok_availability())
    client = FakeClient(scrolled=[scrolled_point(str(corpus / "note.txt"), root, [1.0, 0.0, 0.0])])
    bus = EventBus()
    service = make_service(store, bus, client=client, rag=RagConfig(enabled=False))
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.get_map())
    frames = drain(sub)
    assert [f["status"] for f in progress_frames(frames)] == []
    assert len(map_frames(frames)) == 1
    assert map_frames(frames)[0]["nodes"][0]["path"] == str(corpus / "note.txt")


def test_the_map_says_truncated_when_the_node_cap_cut_the_drawing(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Retold by ADR-180's paging fix, NAME and docstring only — the ASSERTIONS moved
    NONE, and that non-movement is the testimony: the store no longer cuts the page (it
    pages every row), so the "the node cap cut it" flag now stands on exactly one door,
    ``build_map`` seeing five plottable rows against a cap of two. Same two drawn balls,
    same whole-scroll receipt, same flag."""
    root = str(corpus)
    store.add_source(root)
    axes = [[1, 0, 0], [0, 1, 0], [0, 0, 1], [1, 1, 0], [1, 0, 1]]
    # Recorded newest-to-oldest by name so the store's order is a.md, b.md regardless of ties.
    for name, _axis in reversed(list(zip("abcde", axes, strict=True))):
        store.record_file(
            path=str(corpus / f"{name}.md"),
            root=root,
            sha256="aa",
            size=10,
            mtime=0,
            status="indexed",
            chunks=1,
        )
    monkeypatch.setattr(service_module, "availability", ok_availability())
    client = FakeClient(
        scrolled=[scrolled_point(str(corpus / f"{c}.md"), root, [float(v) for v in vec])
                  for c, vec in zip("abcde", axes, strict=True)]
    )
    bus = EventBus()
    service = make_service(store, bus, client=client)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.get_map(max_nodes=2))
    body = map_frames(drain(sub))[0]
    assert [n["path"] for n in body["nodes"]] == [str(corpus / "a.md"), str(corpus / "b.md")]
    assert body["points"] == 5, "the receipt counts the whole scroll, cap or no cap"
    assert body["truncated"] is True


def test_duplicate_files_whose_cosine_floats_over_one_still_build_a_frame(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-172 pinned at the tier the fault actually fired on: the ValidationError came
    from ``_map_work`` building ``DocumentsMapLink`` — the person pressed the map chip on
    250 duplicate-shaped documents and got "the backend faulted", twice, identically
    (maximus.log:1869/:1904, ``input_value=1.0000000000000004``). The fixture is the
    log's own shape: two files with one identical float32 payload vector each, whose
    normalized dot product is 1.0000000000000002. Before the clamp in ``rag/map.py`` this
    test dies with the log's own ``less_than_equal`` error; after it, the frame builds and
    the link says 1.0 — because the math was fixed, not because ``le=1.0`` moved."""
    import numpy as np  # the map math's own door; this tier needs it to reach the fault

    root = str(corpus)
    store.add_source(root)
    for name in ("dup1.md", "dup2.md"):
        store.record_file(
            path=str(corpus / name),
            root=root,
            sha256="aa",
            size=10,
            mtime=0,
            status="indexed",
            chunks=1,
        )
    twin = [float(v) for v in (np.arange(1, 769) * 0.1).astype(np.float32)]
    monkeypatch.setattr(service_module, "availability", ok_availability())
    client = FakeClient(
        scrolled=[
            scrolled_point(str(corpus / "dup1.md"), root, twin),
            scrolled_point(str(corpus / "dup2.md"), root, twin),
        ]
    )
    bus = EventBus()
    service = make_service(store, bus, client=client)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.get_map())
    body = map_frames(drain(sub))[0]
    assert len(body["nodes"]) == 2
    # Frame construction IS the assertion — DocumentsMapLink's ge/le refused this value
    # inside `_map_work` before the clamp — but the number itself is pinned too:
    sims = [link["sim"] for node in body["nodes"] for link in node["neighbours"]]
    assert sims == [1.0, 1.0]


def test_a_refused_scroll_refuses_with_a_map_sentence_not_an_empty_map(
    store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The collection was dialled and answered badly — that is NOT "0 points" (the honest
    empty posture above): it is the map's own sentence, and the stale receipt must not
    move."""
    monkeypatch.setattr(service_module, "availability", ok_availability())
    bus = EventBus()
    service = make_service(store, bus, client=FakeClient(refuse=True))
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.get_map())
    frames = drain(sub)
    assert map_frames(frames) == []
    detail = refusal_detail(frames)
    assert detail.startswith("the map could not read the collection: ")
    assert "Connection refused" in detail
    assert service.surface().points_count is None


# ---------------------------------- ADR-174: map search and layout choice, at the wiring


class FakeQueryEmbedder:
    """The map's query door faked — the same shape ``FakeEmbedder`` gives the model tool.

    ``queries`` records every embedding so a test can prove the box embedded ONCE per ask
    (one ask, one query vector, the whole cloud ranked against it — not one embed per file),
    and the vector is the test's own, so the asserted order is arithmetic, not luck."""

    def __init__(self, vector: list[float]) -> None:
        self.vector = vector
        self.queries: list[str] = []

    def embed_query(self, query: str) -> list[float]:
        self.queries.append(query)
        return self.vector


def map_corpus(store: DocumentsStore, corpus: Path, names_axes: list[tuple[str, list[int]]]) -> str:
    """Rows newest-to-oldest so the store's page order is a,b,c,... whatever the names are —
    the order the ranking must MOVE away from is therefore visible in the assertions."""
    root = str(corpus)
    store.add_source(root)
    for name, _axis in reversed(names_axes):
        store.record_file(
            path=str(corpus / name),
            root=root,
            sha256="aa",
            size=10,
            mtime=0,
            status="indexed",
            chunks=1,
        )
    return root


def map_scrolled(
    root: str, corpus: Path, names_axes: list[tuple[str, list[int]]]
) -> list[dict[str, Any]]:
    return [
        scrolled_point(str(corpus / name), root, [float(v) for v in axis])
        for name, axis in names_axes
    ]


def test_a_searched_map_orders_the_balls_by_the_query_and_carries_the_receipt(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Keywords in, relevance order out — and the frame says HOW it ordered.

    The un-normalised query ``[2,0,0]`` pins two laws at once: ``map.py`` normalises it
    (cosines are scale-free), and the ranking ran against the SAME per-file vectors the
    balls and links ride, so rank, ball and link cannot disagree. ``ghost.md`` has a point
    and no row: plotted by nothing (170's corpus law), and NOT counted in ``search_files``
    either — the receipt counts only what the map may draw, never ghosts. The embedder is
    dialled exactly once for the whole ask: one query vector ranks the whole cloud, zero
    extra Qdrant calls (the scroll was already this map's)."""
    axes = [("near.md", [1, 0, 0]), ("mid.md", [1, 1, 0]), ("far.md", [0, 0, 1])]
    root = map_corpus(store, corpus, axes)
    monkeypatch.setattr(service_module, "availability", ok_availability())
    client = FakeClient(
        scrolled=[
            *map_scrolled(root, corpus, axes),
            scrolled_point(str(corpus / "ghost.md"), root, [1.0, 0.0, 0.0]),
        ]
    )
    embedder = FakeQueryEmbedder([2.0, 0.0, 0.0])
    bus = EventBus()
    service = make_service(store, bus, client=client, embedder_factory=lambda **_kw: embedder)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.get_map(query="lane keeping assist"))
    body = map_frames(drain(sub))[0]
    assert embedder.queries == ["lane keeping assist"], "one ask, one embed — not one per file"
    assert [n["path"] for n in body["nodes"]] == [
        str(corpus / name) for name, _ in axes
    ], "relevance order, not the store's recency order"
    assert body["searched"] == "lane keeping assist", "the frame says WHICH slice it drew"
    assert body["search_files"] == 3, "ghosts are not ranked and not counted"
    assert body["search_best"] == pytest.approx(1.0)
    assert body["layout"] == "pca"
    assert body["points"] == 4, "the scroll's receipt counts the whole scroll, ghost included"


def test_a_searched_map_ranks_the_whole_corpus_not_the_recency_page(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-174's paging law, pinned by the ONLY posture that separates it from the old one.

    Five files, cap 2: the shipped paging would hand the ranking just the two recency rows
    (a, b) and the least-relevant tail would be cut from a PARTIAL cloud. With the widened
    paging the ranking sees all five — and the two drawn balls are the two most RELEVANT
    (e, a), which the recency page could never produce because e is the OLDEST row. The cap
    cuts the least-relevant tail while a search is on; ``search_files == 5`` is the proof
    the whole corpus was ranked, and ``truncated`` still tells the truth."""
    axes = [
        ("a.md", [1, 0, 0]),
        ("b.md", [0, 1, 0]),
        ("c.md", [0, 0, 1]),
        ("d.md", [1, 1, 0]),
        ("e.md", [1, 0, 1]),
    ]
    root = map_corpus(store, corpus, axes)
    monkeypatch.setattr(service_module, "availability", ok_availability())
    client = FakeClient(scrolled=map_scrolled(root, corpus, axes))
    embedder = FakeQueryEmbedder([1.0, 0.0, 0.5])  # e .949, a .894, d .632, c .447, b 0
    bus = EventBus()
    service = make_service(store, bus, client=client, embedder_factory=lambda **_kw: embedder)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.get_map(max_nodes=2, query="lane"))
    body = map_frames(drain(sub))[0]
    assert [n["path"] for n in body["nodes"]] == [str(corpus / "e.md"), str(corpus / "a.md")], (
        "the cap cut the LEAST-RELEVANT tail; the two oldest-but-closest files stand, "
        "and the recency page (a, b) was not the cloud the ranking saw"
    )
    assert body["search_files"] == 5, "the ranking covered every row the store has"
    assert body["truncated"] is True
    assert body["points"] == 5
    assert body["search_best"] == pytest.approx(1.5 / (2**0.5 * 1.25**0.5), rel=1e-9)


def test_an_unsearched_map_partitions_the_whole_corpus_not_the_recency_page(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """THE ADR-180 fail-first witness — the acceptance tier earned its keep on this one
    (scratch/adr180-window-check.mjs take 1, 2026-11-12: on the live window the community
    receipts moved 8 galaxies / 69 field stars -> 33 / 5 the moment the person pressed
    search, because the unsearched posture paged the STORE to the cap while the searched
    one widened to every row. The partition runs on the rows it is handed, so one
    collection answered with DIFFERENT galaxies per posture — the flicker the ID-stability
    law forbids, and the battery was green because nothing pinned it).

    Twelve files in ``test_rag_map.galaxy_fixture``'s own shape (six of family A, five of
    family B, one lonely star), cap 6: the store's recency page is family A, so the
    unfixed seam partitions SIX TWINS ALONE — and the measured red answered ``0 galaxies,
    6 field stars`` (twins without a neighbourhood to stand out in are noise to HDBSCAN's
    outlier selection; my first draft of this docstring predicted 1/0 and was corrected
    against the run, not against the mechanism's reputation). The fixed seam partitions
    the corpus: 2 and 1. The DRAW is still cut by the cap — six balls, ``truncated``
    still true — the fix moves what the MATH sees, not what the panel draws."""
    axes: list[tuple[str, list[float]]] = [
        *[(f"a{i}.md", [1.0, 0.02 + 0.01 * i, 0.0, 0.0]) for i in range(6)],
        *[(f"b{i}.md", [0.0, 1.0, 0.02 + 0.012 * i, 0.0]) for i in range(5)],
        ("lonely.md", [0.0, 0.0, 1.0, 0.0]),
    ]
    root = str(corpus)
    store.add_source(root)
    for name, _v in reversed(axes):  # so the recency page is the a-family, visibly
        store.record_file(
            path=str(corpus / name),
            root=root,
            sha256="aa",
            size=10,
            mtime=0,
            status="indexed",
            chunks=1,
        )
    monkeypatch.setattr(service_module, "availability", ok_availability())
    client = FakeClient(
        scrolled=[
            scrolled_point(str(corpus / name), root, list(vec)) for name, vec in axes
        ]
    )
    bus = EventBus()
    service = make_service(store, bus, client=client)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.get_map(max_nodes=6))
    body = map_frames(drain(sub))[0]
    assert body["community_count"] == 2 and body["noise_count"] == 1, (
        f"the partition must see the WHOLE corpus whatever the posture — the seam handed "
        f"it rows that made it answer {body['community_count']} galaxies, "
        f"{body['noise_count']} field stars"
    )
    assert [n["path"] for n in body["nodes"]] == [
        str(corpus / f"a{i}.md") for i in range(6)
    ], "the cap still cuts the DRAW to the recency six — the fix moved no drawing"
    assert [n["community"] for n in body["nodes"]] == [0] * 6, (
        "and the drawn balls wear the corpus ids: family A is community 0 whether the "
        "B-family reached the math or not"
    )
    assert body["truncated"] is True, "build_map's own ceiling keeps telling the truth"
    assert body["points"] == 12, "the scroll's receipt counts the whole scroll, cap or no cap"


def test_the_persons_cosine_floor_forwards_and_the_frame_answers_the_two_cuts(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-178 at the seam where wires become math: ``get_map`` forwards the typed floor
    UNTOUCHED — one embed, one scroll, no extra door — and the frame answers the floor's
    receipts beside the claim: the echo of the floor that actually ran, and the kept count
    before the cap. The plain re-ask of the SAME service then omits both keys, because the
    wire's absence-not-null law rides the bus too: no floor ran, so no floor receipt
    travels — the panel's floor clause stays silent for the same reason the math did."""
    axes = [
        ("near.md", [1, 0, 0]),  # cos 1.0 — clears 0.5
        ("mid.md", [1, 1, 0]),  # cos ~0.707 — clears it
        ("far.md", [1, 2, 0]),  # cos ~0.447 — does not
        ("none.md", [0, 1, 0]),  # cos 0.0 — does not
    ]
    root = map_corpus(store, corpus, axes)
    monkeypatch.setattr(service_module, "availability", ok_availability())
    client = FakeClient(scrolled=map_scrolled(root, corpus, axes))
    embedder = FakeQueryEmbedder([1.0, 0.0, 0.0])
    bus = EventBus()
    service = make_service(store, bus, client=client, embedder_factory=lambda **_kw: embedder)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.get_map(query="report", min_cosine=0.5))
    body = map_frames(drain(sub))[0]
    assert embedder.queries == ["report"], "the floor is NOT a second embed — one ask, one vector"
    assert [n["path"] for n in body["nodes"]] == [
        str(corpus / "near.md"),
        str(corpus / "mid.md"),
    ], "the plotted set answers the floor; the cap never bit"
    assert body["search_kept"] == 2
    assert body["min_cosine"] == 0.5, "the echo of the floor that RAN"
    assert body["search_files"] == 4, "the ranking still covered all four"
    assert body["truncated"] is False

    sub2 = bus.subscribe(replay_from=0)
    asyncio.run(service.get_map(query="report"))
    plain = map_frames(drain(sub2))[0]
    assert "min_cosine" not in plain and "search_kept" not in plain, (
        "no floor ran, no floor receipt rides — absence, not a null"
    )


def test_a_plain_map_ask_builds_no_embedder_object_at_all(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``model_search``'s posture at the map: an empty box creates nothing behind it.

    The factory RAISES if dialled — and the map still answers whole, because a plain ask
    never touches the embedder machinery. ``searched == ""`` and no ranking receipt ride
    the frame: the plain map is not "the search with an empty query", it is the unfiltered
    corpus, and the frame must not look like the other thing."""
    axes = [("a.md", [1, 0, 0]), ("b.md", [0, 1, 0])]
    root = map_corpus(store, corpus, axes)
    monkeypatch.setattr(service_module, "availability", ok_availability())
    client = FakeClient(scrolled=map_scrolled(root, corpus, axes))

    def no_embedder(**_kw: Any) -> Any:
        raise AssertionError("an embedder was built behind an empty search box")

    bus = EventBus()
    service = make_service(store, bus, client=client, embedder_factory=no_embedder)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.get_map())
    body = map_frames(drain(sub))[0]
    assert body["searched"] == ""
    assert "search_files" not in body and "search_best" not in body


def test_a_refused_embed_refuses_the_map_with_the_embedder_s_own_sentence(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The person chose the filter; a refused embed is a REFUSAL, never a silently unfiltered
    map. The sentence is the embedder's own (``EmbedderUnavailable`` carries the install door
    verbatim, ``rag/search.py``'s law) — the service adds its frame, invents no prose."""
    axes = [("a.md", [1, 0, 0])]
    root = map_corpus(store, corpus, axes)
    monkeypatch.setattr(service_module, "availability", ok_availability())
    client = FakeClient(scrolled=map_scrolled(root, corpus, axes))

    def refusing(**_kw: Any) -> Any:
        class Refuser:
            def embed_query(self, _q: str) -> list[float]:
                raise EmbedderUnavailable(
                    "retrieval needs the 'fastembed' extra, which this build does not carry — "
                    "install it with: uv sync --extra rag"
                )

        return Refuser()

    bus = EventBus()
    service = make_service(store, bus, client=client, embedder_factory=refusing)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.get_map(query="lane keeping"))
    frames = drain(sub)
    assert map_frames(frames) == [], "no picture over a refused filter"
    detail = refusal_detail(frames)
    assert detail.startswith("the map could not embed the keywords: ")
    assert "uv sync --extra rag" in detail, "the install door travels verbatim"
    assert "Nothing was drawn." in detail


def test_a_tiny_cloud_asked_for_a_neighbour_layout_draws_pca_and_the_frame_says_so(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The fallback echo at the WIRING tier: two files, t-SNE asked.

    Perplexity and ``n_neighbors`` have no neighbourhood at n=2, ``map._lay_out`` falls back
    to PCA, and the frame's ``layout`` field — not the dropdown's memory — is what says so.
    No cargo import is needed for this posture, which is exactly why it answers in a build
    that HAS the extra too: the echo, not an ImportError, carries it."""
    axes = [("a.md", [1, 0, 0]), ("b.md", [0, 1, 0])]
    root = map_corpus(store, corpus, axes)
    monkeypatch.setattr(service_module, "availability", ok_availability())
    client = FakeClient(scrolled=map_scrolled(root, corpus, axes))
    bus = EventBus()
    service = make_service(store, bus, client=client)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.get_map(layout="tsne"))
    body = map_frames(drain(sub))[0]
    assert body["layout"] == "pca", "the echo names what DREW, never what was asked"
    assert "tsne" not in str(body), "the asked name must not survive anywhere in the answer"


def test_a_layout_ask_without_its_cargo_refuses_with_a_sentence_naming_the_extra(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The lazy-door ImportError, caught at the service and answered as a SENTENCE.

    ``sys.modules`` carries the door closed (a ``None`` entry makes ``import umap`` raise
    ``ImportError`` — the same fake shape ``package_present`` guards at the embedder), over a
    cloud big enough to REACH the layout branch (n=4 clears ``NEIGHBOUR_MIN``; the tiny-cloud
    test above proves the other branch is an echo, not this sentence). A build without the
    cargo must answer "install it with: uv sync --extra rag" — never PCA silently labelled
    UMAP, and never a traceback: a panel drawing a picture whose label lies is the one
    failure mode the frame's echo law exists to make impossible, and a refusal that still
    drew PCA would be that failure wearing a straight face."""
    axes = [
        ("a.md", [1, 0, 0]),
        ("b.md", [0, 1, 0]),
        ("c.md", [0, 0, 1]),
        ("d.md", [1, 1, 0]),
    ]
    root = map_corpus(store, corpus, axes)
    monkeypatch.setattr(service_module, "availability", ok_availability())
    client = FakeClient(scrolled=map_scrolled(root, corpus, axes))
    monkeypatch.setitem(sys.modules, "umap", None)
    bus = EventBus()
    service = make_service(store, bus, client=client)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.get_map(layout="umap"))
    frames = drain(sub)
    assert map_frames(frames) == [], "a refused layout draws nothing, least of all a lie"
    detail = refusal_detail(frames)
    assert detail.startswith("the 'umap' layout needs cargo this build does not carry")
    assert "uv sync --extra rag" in detail
    assert "Nothing was drawn." in detail


def test_a_folder_pick_arrives_as_one_inert_frame_and_writes_nothing(
    store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-172's whole design in one assertion pair: the dialog's chosen path comes back
    as exactly one ``documents.pick_folder`` frame, and NOTHING was added, read or
    walked — the pick is inert until the person's own ``add_source`` press. The dialog is
    patched at its door (``fake_dialog``): no gate machine ever sees a Tk window.

    It also pins that the pick needs neither the availability door nor the enable
    switch: a pick asks the OS for a path, not the collection for its contents, exactly
    like ``add_source`` — so it must NOT dial the client factory. If it did, a person on
    a stopped database could never even choose a folder to add."""
    dialed = fake_dialog(monkeypatch, returns="D:/test/Perrin")
    bus = EventBus()
    client = FakeClient()
    service = make_service(store, bus, client=client, rag=RagConfig(enabled=False))
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.pick_folder())
    frames = drain(sub)
    assert dialed == [1], "the one press dialled the dialog exactly once"
    body = picked_frames(frames)
    assert len(body) == 1
    assert body[0]["root"] == "D:/test/Perrin"
    assert "D:/test/Perrin" in body[0]["sentence"]
    assert "adds nothing" in body[0]["sentence"], "the frame must say the pick is inert"
    # The corpus is untouched: no source written, no scroll, no refusal line, receipt still null.
    assert service.surface().sources == ()
    assert client.scroll_calls == [], "a pick never dials the collection"
    assert [f["status"] for f in progress_frames(frames)] == [], "not a refusal"
    assert service.surface().problem is None


def test_a_cancelled_pick_answers_a_sentence_not_a_refusal_and_changes_nothing(
    store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closing the dialog without choosing is an ANSWER, not a failure: it arrives as a
    pick frame with ``root=""`` and a sentence, and it does NOT go through ``_refuse``
    (no ``documents.progress`` failure frame, no lingering ``problem`` line). A cancel
    that left the panel red would be the panel inventing an emergency the person did not
    have."""
    fake_dialog(monkeypatch, returns="")  # the cancel shape: askdirectory returns ""
    bus = EventBus()
    service = make_service(store, bus)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.pick_folder())
    frames = drain(sub)
    body = picked_frames(frames)
    assert len(body) == 1 and body[0]["root"] == ""
    assert "without choosing" in body[0]["sentence"]
    assert [f["status"] for f in progress_frames(frames)] == [], "a cancel is not a refusal"
    assert service.surface().problem is None
    assert service.surface().sources == ()


def test_a_build_without_a_dialog_answers_a_sentence_not_a_traceback(
    store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The numpy-door promise for the pick: a wheel packaged without Tk raises
    ``PickerUnavailable`` at the door, and that becomes a refusal sentence the panel can
    print — not the "backend faulted" banner ADR-172's map bug is. The sentence names a
    shape the person can act on (the next wrap), and the dialog was dialled exactly once
    on the way to that sentence — never opened, then failed silently."""
    fake_dialog(monkeypatch, returns="", raises="tkinter is not in the packaged interpreter")
    bus = EventBus()
    service = make_service(store, bus)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.pick_folder())
    frames = drain(sub)
    assert picked_frames(frames) == []
    detail = refusal_detail(frames)
    assert "cannot open a folder dialog" in detail
    assert "tkinter is not in the packaged interpreter" in detail


def test_the_open_press_refuses_a_path_with_no_row_before_touching_the_disk(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The keying that makes a wire path safe where ``about.open_report`` had to refuse
    paths outright — and it is keyed on the ROW, not the disk: the file really exists here,
    and the answer is still the refusal. The stat and the hand-off are counted to prove
    the refusal happened before either: zero IO for an unrowed path."""
    stats: list[str] = []
    real_is_file = Path.is_file

    def counting_is_file(self: Path) -> bool:
        stats.append(str(self))
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", counting_is_file)
    handed = fake_os_hand_off(monkeypatch)
    path = str(corpus / "note.txt")  # on disk, unrowed
    bus = EventBus()
    service = make_service(store, bus)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.open_file(path))
    frames = drain(sub)
    assert refusal_detail(frames) == REFUSE_NO_ROW_OPEN.format(path=path)
    assert stats == [], "the row check answers first; the disk is not even asked"
    assert handed == []
    assert store.last_run() is None, "the ledger keeps its one writer, the clock"


def test_the_open_press_names_a_row_whose_file_left_disk_after_one_stat(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row-vs-disk gap the panel's own walk retires, printed here as its own sentence:
    exactly ONE ``stat``, then the sentence — no hand-off, and the sentence says what
    retires the row (that folder's next walk), not that this press did."""
    stats: list[str] = []
    real_is_file = Path.is_file

    def counting_is_file(self: Path) -> bool:
        stats.append(str(self))
        return real_is_file(self)

    monkeypatch.setattr(Path, "is_file", counting_is_file)
    handed = fake_os_hand_off(monkeypatch)
    store.add_source(str(corpus))
    ghost = str(corpus / "jamais-sur-disk.txt")
    store.record_file(
        path=ghost, root=str(corpus), sha256="bb", size=5, mtime=0, status="indexed", chunks=1
    )
    bus = EventBus()
    service = make_service(store, bus)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.open_file(ghost))
    frames = drain(sub)
    assert stats == [ghost], "one stat, no more"
    assert handed == []
    failed = next(f for f in progress_frames(frames) if f["status"] == "failed")
    assert failed["detail"] == REFUSE_GONE_FROM_DISK.format(path=ghost)
    # The frame names the ROW's root — the panel can point at the folder whose walk retires it:
    assert failed["root"] == str(corpus)
    assert store.get_file(ghost) is not None, "the press retires nothing itself"
    assert store.last_run() is None


def test_the_open_press_hands_the_path_over_and_reports_only_the_hand_off(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The success word is the hand-off's own: HANDED OVER and ACCEPTED, never "a window
    appeared" — nothing in this process can observe the window. ``os.startfile`` (or the
    non-Windows branch's ``webbrowser``) is faked here; the real one is never run by any
    test, ADR-170's probe law at test depth. What is NOT faked is the chain around it:
    row check, one stat, the real ``hand_to_os`` resolving the path."""
    handed = fake_os_hand_off(monkeypatch)
    path = indexed_row(store, corpus)
    bus = EventBus()
    service = make_service(store, bus)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.open_file(path))
    frames = drain(sub)
    resolved = Path(path).resolve()
    if sys.platform == "win32":
        assert handed == [os.fspath(resolved)], "ShellExecute over the RESOLVED path"
    done = [f for f in progress_frames(frames) if f["status"] == "finished"]
    assert len(done) == 1
    assert done[0]["detail"] == f"handed to the operating system, which accepted it: {resolved}"
    assert done[0]["root"] == str(corpus) and done[0]["path"] == path
    assert (corpus / "note.txt").is_file(), "the hand-off touched no byte"
    assert store.get_file(path) is not None
    assert store.last_run() is None, "no press signs the ledger — not even this one"


def test_an_open_the_machine_refuses_travels_as_the_machine_s_sentence(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every gate this side owns was passed; the ASSOCIATION said no. That "no" is the
    machine's fact, not a refusal of ours to invent — it rides to the panel verbatim,
    and the row stands."""
    reason = "no application is bound to this extension"
    handed = fake_os_hand_off(monkeypatch, raise_with=reason)
    path = indexed_row(store, corpus)
    bus = EventBus()
    service = make_service(store, bus)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.open_file(path))
    assert handed == []
    frames = drain(sub)
    assert refusal_detail(frames) == f"the operating system refused to open it: {reason}"
    # And it rides as the machine's own failed frame — not a `failed` map-style refusal
    # with an empty root: the frame keeps the ROW's root, because the row is what the
    # panel is standing on when the machine answers no.
    failed = next(f for f in progress_frames(frames) if f["status"] == "failed")
    assert failed["root"] == str(corpus) and failed["path"] == path
    assert store.get_file(path) is not None
    assert store.last_run() is None


def test_the_open_press_meets_a_running_walk_before_any_lookup(
    corpus: Path, store: DocumentsStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The shared slot sentence again — and it answers BEFORE the row check: mid-walk the
    panel greys the buttons, and a late wire click gets the slot's words with the row
    and the disk untouched."""
    handed = fake_os_hand_off(monkeypatch)
    path = indexed_row(store, corpus)
    bus = EventBus()
    service = make_service(store, bus)
    service._running_root = str(corpus)
    sub = bus.subscribe(replay_from=0)
    asyncio.run(service.open_file(path))
    frames = drain(sub)
    assert len(progress_frames(frames)) == 1
    assert progress_frames(frames)[0]["detail"] == REFUSE_RUNNING.format(root=str(corpus))
    assert handed == []
    assert store.get_file(path) is not None
