"""The one owner of document walks, so the socket can answer while a walk runs (ADR-162).

``index_root`` is synchronous and its measured cost is minutes to tens of minutes
(ADR-161: 547 s of extraction plus 16.5 min of embedding on this person's corpus). Something
has to stand between that function and a WebSocket that must keep answering turns, and this
module is that something: it holds the store, builds the per-run Qdrant client and embedder
from the **live** settings, runs the walk on a worker thread, and turns the walk's per-file
callbacks into ``documents.progress`` frames — the ``dream.progress`` idiom, with one new
mechanism this tree had never needed: the frames are produced on a worker thread and bridged
onto the event loop with :meth:`asyncio.loop.call_soon_threadsafe`, because the bus's
subscriber queues are asyncio objects and a worker thread putting into one is a race, not a
publish. Every *state* change (running root, stop flag, last run) still happens on the loop
thread; the worker only reads the stop flag and posts frames.

Three rules live here and nowhere else:

* **One walk at a time.** A second ``documents.index`` is refused with a sentence naming the
  root that is walking, and the surface carries ``running_root`` so the refusal matches what
  the panel can already see. Two concurrent walks over one root would race the
  delete-before-upsert that ADR-161's incremental rule is built on.
* **Stop is cooperative, at file boundaries.** The flag is ``threading.Event`` checked by
  ``index_root`` between files; a file already inside ``extract_text_guarded`` runs to its own
  120 s wall (measured on a real 27 MB PDF), and the surface's ``stopping`` flag exists so the
  panel can say "waiting for the current file" instead of looking deaf.
* **Refusals are sentences.** The extra missing, the switch off, a path that is not a
  directory, a folder this process cannot open, a database that did not answer — each is one
  printed sentence carried on the surface and the progress frame, never an exception on the
  wire (the ``command.failed`` doctrine, applied before the work starts rather than after it
  faults). The one False from :func:`~rag.qdrant.availability` that is *not* a refusal is
  ``collection_missing``: the walk is the thing that creates the collection.

The corpus law from ADR-161 binds every path through here: adding a root, walking a root and
removing a root never create, move, rename or rewrite a file under that root — and the one
deletion this service makes is of **derived** data, a root's vectors in the person's own
collection, never their files.

ADR-167 widens the press vocabulary from roots to rows: :meth:`DocumentsService.update_file`
re-walks one indexed file through the folder walk's own machinery, and
:meth:`DocumentsService.remove_file` forgets one row and deletes one path's points. The
single-flight slot, the refusal-sentence doctrine and the corpus law bind those verbs
exactly as they bind a folder walk — one sentence each, spelled once, in
:meth:`_already_walking` and :meth:`_switch_refusal`.

ADR-165 adds one collaboration: the night clock (:mod:`rag.scheduler`) owns six fields of the
panel's paint — the schedule, its switches, the next fire, the last receipt — and stamps them
onto :meth:`DocumentsService.surface` through a hook set once at the composition root. The
service stays the panel's **only** painter; the clock never publishes a frame of its own.
"""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Literal, cast

from .. import ospick
from ..config import RagConfig
from ..events import (
    DocumentsFileRow,
    DocumentsFiles,
    DocumentsMap,
    DocumentsMapLink,
    DocumentsMapNode,
    DocumentsPicked,
    DocumentsProgress,
    DocumentsRunSummary,
    DocumentsSourceSummary,
    DocumentsSurface,
    MapLayout,
    now_iso,
)
from ..osopen import hand_to_os
from ..server.bus import EventBus
from ..store.documents import DocumentsStore
from .embedder import EmbedderSession, EmbedderUnavailable, package_present
from .index import IndexReport, index_file, index_root
from .qdrant import QdrantClient, RagAvailability, availability
from .search import DEFAULT_LIMIT, search_documents, status_report

log = logging.getLogger("maximus.rag")


def documents_capability(*, store_present: bool, extra_present: bool) -> tuple[str, ...]:
    """The capability word the composition root announces, or nothing at all (ADR-162).

    Two gates, and each has its reason written where it bites, in ``serve``: the panel's whole
    picture is store data, so no store means no chip; and a build without the ``[rag]`` extra
    gets **no chip at all** rather than a panel whose one real button can only ever be a
    refusal sentence. ``rag.enabled`` is not a gate — off is the shipped default, and the panel
    is the surface that says why a walk was refused, which is the ``jobs``/``dream``/``skills``
    reasoning again. It is a function rather than an inline ``if`` because acceptance asks that
    "present with the extra, absent without it" be pinned by a test, and ``serve`` itself has
    never had one in this tree.
    """
    return ("documents",) if store_present and extra_present else ()


class DocumentsService:
    """One root walking at a time, its frames on the bus, its truth in the store.

    ``rag_source`` is a callable rather than a :class:`RagConfig` because host, port and
    collection are **live** settings (ADR-160): a service that held a snapshot of them would be
    a second copy of the address, the exact thing ``qdrant.py`` refuses to keep open. Each walk
    reads the config once when it starts and runs on that snapshot — a patch landing mid-walk
    applies to the *next* walk, which is what a person watching a progress frame should expect,
    and this line is where that promise is written.
    """

    def __init__(
        self,
        *,
        rag_source: Callable[[], RagConfig],
        store: DocumentsStore,
        data_dir: Path,
        bus: EventBus,
        client_factory: Callable[[RagConfig], QdrantClient] = QdrantClient,
        embedder_factory: Callable[..., EmbedderSession] = EmbedderSession,
        # The ADR-163 seam, spelled like ``client_factory`` for the same reason: a test must be
        # able to answer "the container is down" without a socket, and 162's lesson says the
        # fake must REFUSE the states it did not stage, not answer whatever arrives.
        availability_probe: Callable[[RagConfig], RagAvailability] = availability,
    ) -> None:
        self._rag = rag_source
        self._store = store
        self._data_dir = data_dir
        self._bus = bus
        self._client_factory = client_factory
        self._embedder_factory = embedder_factory
        self._probe = availability_probe
        # All four mutate on the event-loop thread only; the worker thread reads the Event and
        # posts frames (see the module docstring), it never touches these.
        self._running_root: str | None = None
        self._stopping = False
        self._stop_event = threading.Event()
        self._last_run: DocumentsRunSummary | None = None
        self._points_count: int | None = None
        self._database_line = ""
        self._problem: str | None = None
        # The ADR-163 query embedder: created on the loop thread by ``_query_embedder``,
        # then used from ``asyncio.to_thread`` workers — an ONNX session is safe to run from
        # several threads, and there is at most one walk competing with it.
        self._query_session: EmbedderSession | None = None
        # The night clock's stamp on the paint (ADR-165); set once, at the composition root.
        self._augment: Callable[[DocumentsSurface], DocumentsSurface] | None = None

    # ------------------------------------------------------------------ the paint

    def surface(self) -> DocumentsSurface:
        """The panel's whole picture, built fresh — the ``dream.surface()`` idiom.

        The per-source counts are N+1 queries by design: the sources are directories a person
        added a handful at a time, not a table that grows, and one query per row beats a join
        that drifts from ``DocumentsStore.counts``'s arithmetic.
        """
        rag = self._rag()
        sources = []
        for source in self._store.list_sources():
            counts = self._store.counts(source.root)
            sources.append(
                DocumentsSourceSummary(
                    root=source.root,
                    added_at=source.added_at,
                    indexed=counts["indexed"],
                    failed=counts["failed"],
                    skipped=counts["skipped"],
                    chunks=counts["chunks"],
                )
            )
        return self._augment_or(
            DocumentsSurface(
                sources=tuple(sources),
                running_root=self._running_root or "",
                stopping=self._stopping,
                enabled=rag.enabled,
                extra_present=package_present(),
                collection=rag.collection,
                database=self._database_line,
                points_count=self._points_count,
                last_run=self._last_run,
                problem=self._problem,
            )
        )

    def set_state_augment(
        self, hook: Callable[[DocumentsSurface], DocumentsSurface] | None
    ) -> None:
        """Let the night clock stamp its six fields onto the one paint (ADR-165).

        The service remains the only publisher of ``documents.state`` and the only builder of
        the panel's picture; the clock owns six fields of it and nothing else. A hook rather
        than a scheduler reference keeps the import direction honest — ``rag/scheduler.py``
        imports this module, never the reverse — and it is set exactly once, by the
        composition root, before anything is served. It runs inside :meth:`surface` and not
        inside :meth:`publish_state` on purpose: ``session.hello`` paints from ``surface()``
        directly, and there must be no paint that skips the clock's words.
        """
        self._augment = hook

    def _augment_or(self, paint: DocumentsSurface) -> DocumentsSurface:
        if self._augment is None:
            return paint
        return self._augment(paint)

    def publish_state(self) -> None:
        self._bus.publish("documents.state", self.surface(), replay=False)

    def files_payload(self, root: str, query: str = "") -> DocumentsFiles:
        """One page of rows: a root's own page, or the whole corpus filtered (ADR-167).

        A non-empty ``query`` ignores ``root`` on purpose — the search is folder-agnostic by
        the person's own wording ("this search/filter button must be folder agnostic and
        search all indexed files"), and the corpus is one collection, so there is nothing for
        a folder scope to protect. The page comes back with ``root=""`` and the ``query``
        echoed, so the heading the panel draws states which of the two pages it is showing.
        """
        if query:
            files, truncated = self._store.search_files(query)
            page_root = ""
            counts = self._store.counts(None)
        else:
            files, truncated = self._store.files_for_root(root)
            page_root = root
            counts = self._store.counts(root)
        return DocumentsFiles(
            root=page_root,
            query=query,
            files=tuple(
                DocumentsFileRow(
                    path=row.path,
                    status=row.status,
                    chunks=row.chunks,
                    error=row.error,
                    size=row.size,
                    indexed_at=row.indexed_at,
                )
                for row in files
            ),
            truncated=truncated,
            counts=counts,
        )

    def wants_database_line(self) -> bool:
        """Whether the panel has never been told what the database says, and could be.

        The refresh is one dial per process, asked for when a panel opens and answered
        off-loop — the same reasoning as the startup line (ADR-160): the line is what tells a
        person whose switch is on whether the container is up, and it must not cost a blocked
        event loop when the answer is a timeout.
        """
        if self._database_line or self._running_root is not None:
            return False
        rag = self._rag()
        return rag.enabled and package_present()

    async def refresh_database_line(self) -> None:
        """Ask :func:`availability` once, off-loop, and repaint with what it said."""
        rag = self._rag()
        report = await asyncio.to_thread(availability, rag)
        self._database_line = report.reason
        if report.ok:
            self._points_count = report.points
        self.publish_state()

    # ------------------------------------------------------- the model's reads (ADR-163)

    def _query_embedder(self) -> EmbedderSession:
        """One query embedder per process, created lazily.

        The cache is measured, not tidy: the first embed on this machine costs **1 897 ms**
        (weights) and every one after it **19-25 ms** (the 2026-11-09 quality tier) — a fresh
        session per tool call would make the model pay the weights bill on every question.
        It cannot drift from the settings either way: ``rag.embed_model`` is restart-required
        (ADR-160, because vectors in one collection are only comparable within the embedder
        that wrote them), so no live patch can make a cached session the wrong one.
        """
        if self._query_session is None:
            self._query_session = self._embedder_factory(
                embed_model=self._rag().embed_model,
                data_dir=self._data_dir,
            )
        return self._query_session

    async def model_search(self, query: str, limit: int = DEFAULT_LIMIT) -> tuple[str, bool]:
        """The model's question, answered off-loop: embed once, search, render best-first.

        :meth:`asyncio.to_thread` for the same reason ``refresh_database_line`` uses it —
        a cold embed is ~1.9 s and a timeout dial up to ``connect_timeout_s``; a turn's tool
        round must not park the socket that every window is reading. Sentences back, never
        exceptions (``rag/search.py``), in the built-ins' ``(text, failed)`` shape.
        """
        rag = self._rag()
        # No payload means no embedder object at all — ``search_documents`` speaks that
        # refusal itself, and the service creates nothing behind it.
        session = self._query_embedder() if package_present() else None
        return await asyncio.to_thread(
            search_documents,
            rag,
            session,
            query,
            limit=limit,
            probe=self._probe,
            client_factory=self._client_factory,
        )

    async def model_status(self) -> tuple[str, bool]:
        """The model's posture question: availability sentence, roots, counts, refusals."""
        rag = self._rag()
        return await asyncio.to_thread(status_report, rag, self._store, probe=self._probe)

    # ------------------------------------------------------------- the clock's reads (ADR-165)

    @property
    def walk_running(self) -> bool:
        """A walk holds the slot right now.

        The night clock asks before firing, and waits rather than spending the occurrence on
        this service's own single-flight refusal — dream's "a job is already running" branch,
        against this module's one slot.
        """
        return self._running_root is not None

    @property
    def last_refusal(self) -> str | None:
        """The last refusal sentence this process gave, verbatim.

        The night clock copies it into its ledger row after an ``index`` returned ``None`` —
        read on the loop thread immediately after that call, so it can only be the sentence for
        the root just attempted. The panel sees the same string on its problem line; the ledger
        keeps it after the panel repaints past it.
        """
        return self._problem

    # ------------------------------------------------------------------ sources

    def _check_root(self, root: str) -> str | None:
        """Is this a directory this process can open? Sentences, never exceptions.

        The not-a-directory line is ``index_root``'s own fatal sentence verbatim — one spelling
        of that refusal between the walk and the door in front of it. The open check is
        deliberate: ``is_dir()`` answers True for a folder the process cannot read, and a walk
        that starts on one comes back looking merely empty (``os.walk`` reports the unreadable
        directory per directory, after the run has already begun).
        """
        path = Path(root)
        if not path.is_dir():
            return f"{root} is not a directory this process can read"
        try:
            with os.scandir(path) as entries:
                next(iter(entries), None)
        except OSError as exc:
            return f"cannot open {root}: {exc.strerror or exc}"
        return None

    def add_source(self, root: str) -> str | None:
        """Stand a root up as an intent. Returns the refusal sentence, or ``None``.

        Re-adding an existing root is neither an error nor a re-index (``DocumentsStore.
        add_source``'s rule); the surface repaints and says the same thing it did.
        """
        refusal = self._check_root(root)
        if refusal is not None:
            self._problem = refusal
            return refusal
        self._store.add_source(root)
        self._problem = None
        return None

    async def remove_source(self, root: str) -> None:
        """Withdraw a root: vectors deleted off-loop first, rows by cascade after.

        (ADR-179 audit, B3) The halves used to go in the other order — cascade first, socket
        second, on the theory that the cascade cannot fail and only the socket can. The
        failure it planned for was the unrecoverable one: when the socket half failed, the
        rows that *named* those vectors were already gone, the panel had lost the row whose
        button the person would press again, and the root's vectors stood orphaned in the
        collection with nobody left to point at them. The order is now the per-file
        removal's, one sentence in ``remove_file``'s docstring: a delete-by-payload is
        idempotent, so both halves are this call's to attempt — a refused socket delete
        leaves row AND vectors standing, nothing half-gone, the row keeps its retry, and the
        note says so. On success the rows cascade after, and the collected count is
        forgotten unless a walk of this very root is still running to re-answer it.
        """
        rag = self._rag()
        note = await asyncio.to_thread(self._delete_root_points, rag, root)
        if note is None:
            self._store.remove_source(root)
            if self._running_root != root:
                # Nobody has counted the collection since its vectors moved; the receipt
                # from the last walk is no longer a fact about *this* collection.
                self._points_count = None
        self._problem = note
        self.publish_state()

    def _delete_root_points(self, rag: RagConfig, root: str) -> str | None:
        """One root's points, off the loop. ``None`` means gone; a sentence says nothing went."""
        try:
            with self._client_factory(rag) as client:
                client.delete_points_by_payload(rag.collection, "root", root)
        except Exception as exc:
            return (
                f"{root}: its rows are still in the index and its vectors are still in the "
                f"collection — nothing was removed ({exc})"
            )
        return None

    # ------------------------------------------------------------------ walking

    def stop(self, root: str = "") -> bool:
        """Ask the running walk to stop at the next file boundary.

        Returns whether anything was signalled. The honest latency of the word "stopped" is
        ``extract_text_guarded``'s 120 s wall when a parse is in flight — ADR-161 measured it
        on a real 27 MB PDF — and the ``stopping`` flag plus the frame below are what let the
        panel show that wait instead of pretending the press did nothing.
        """
        if self._running_root is None:
            return False
        if root and root != self._running_root:
            return False
        self._stopping = True
        self._stop_event.set()
        self._bus.publish(
            "documents.progress",
            DocumentsProgress(root=self._running_root, status="stopping"),
            replay=False,
        )
        self.publish_state()
        return True

    async def index(self, root: str) -> DocumentsRunSummary | None:
        """Walk one root: preflight in sentences, the run off-loop, the receipt after.

        The preflight order is the order a person can act in — is something else walking, is
        the feature even on here, does this build carry the extra, is the path a folder they
        can open, does the database answer — cheapest check first, each refusal a printed
        sentence. Setting ``_running_root`` *before* the database dial is deliberate: the dial
        can take ``connect_timeout_s``, and a second click during it must meet the single-flight
        refusal rather than start a second dial and a second walk.

        ADR-165 gave the walk a return value: the run's own :class:`DocumentsRunSummary`, or
        ``None`` when the attempt was refused before it started. The socket ignores both; the
        night clock is the reader — a fire walks several roots in sequence and needs each
        one's numbers to write its single ``doc_runs`` receipt without re-querying the store.
        """
        rag = self._rag()
        if self._running_root is not None:
            self._refuse(root, self._already_walking())
            return None
        sentence = self._switch_refusal()
        if sentence is not None:
            self._refuse(root, sentence)
            return None
        refusal = self._check_root(root)
        if refusal is not None:
            self._refuse(root, refusal)
            return None

        # Claim the slot, then ask the database — the order of the two is deliberate. The dial can
        # take ``connect_timeout_s`` (three seconds of a wedged container is a long time to double-
        # click through), and a second press during it must meet the single-flight refusal above,
        # not start a second dial and a second walk. The ``started`` frame waits until after the
        # gate so one press never publishes ``started`` and then ``failed`` over a database that
        # was never reachable; the refusal sentence is :func:`availability`'s own reason, printed
        # unchanged — that is acceptance (6)'s three answers arriving as the panel's words.
        self._running_root = root
        self._stopping = False
        self._stop_event.clear()
        self._problem = None

        probe = await asyncio.to_thread(availability, rag)
        self._database_line = probe.reason
        if not probe.ok and not probe.collection_missing:
            self._running_root = None
            self._stopping = False
            self._refuse(root, probe.reason)
            return None

        self._bus.publish(
            "documents.progress", DocumentsProgress(root=root, status="started"), replay=False
        )
        self.publish_state()

        loop = asyncio.get_running_loop()
        report, points = await asyncio.to_thread(self._walk, root, loop)

        # Back on the loop thread. The run is over whether it finished, stopped, or failed; the
        # surface and one closing frame say which.
        self._running_root = None
        self._stopping = False
        self._last_run = DocumentsRunSummary(
            root=report.root,
            seen=report.seen,
            unchanged=report.unchanged,
            indexed=report.indexed,
            chunks=report.chunks,
            skipped=report.skipped,
            retired=report.retired,
            failures=len(report.failures),
            stopped=report.stopped,
            fatal=report.fatal or "",
            finished_at=now_iso(),
        )
        self._points_count = points
        # Annotated because the frame's field is a ``Literal`` and a bare ``str`` local would
        # widen it (the same reason ``DocumentsFileRow`` spells the store's ``FileStatus`` out).
        status: Literal["failed", "stopped", "finished"] = (
            "failed"
            if report.fatal is not None
            else "stopped"
            if report.stopped
            else "finished"
        )
        if report.fatal is not None:
            self._problem = report.fatal
        self._bus.publish(
            "documents.progress",
            DocumentsProgress(
                root=root,
                status=status,
                seen=report.seen,
                indexed=report.indexed,
                unchanged=report.unchanged,
                skipped=report.skipped,
                chunks=report.chunks,
                failures=len(report.failures),
                detail=report.fatal or "",
            ),
            replay=False,
        )
        self.publish_state()
        return self._last_run

    async def walk_all(self) -> list[tuple[str, DocumentsRunSummary | None]]:
        """Walk every declared root, in order, on one press (ADR-166).

        The night clock's fire loop in the person's own hands: each root goes through
        :meth:`index` — the very call the row button makes — so the preflight sentences,
        the single-flight rule and the corpus law are identical to a press, and the frames
        the panel paints are the same frames. Two deviations from the fire, named:

        * This press writes **no ``doc_runs`` row**. ADR-165's deviation stands: the
          ledger's only writer is the clock, and a press lives or dies on the panel's own
          state line, not on a nightly receipt.
        * A **stopped** root ends the sequence. The fire keeps its loop because severing a
          fire is a disconnect, not a Stop; a person pressing Stop said *stop* to this
          whole walk, and the folders after the one that stopped were never asked for. A
          refused or fatally-failed root does **not** end it — the fire walks past those,
          and so does a press, each answer a sentence on the panel.

        The return value is for the tests and any later reader; the socket ignores it, like
        it ignores ``index``'s — the frames are the answer.
        """
        if self._running_root is not None:
            self._refuse("", self._already_walking())
            return []
        sources = self._store.list_sources()
        if not sources:
            # The clock's own empty-corpus sentence, verbatim: one spelling of this fact
            # between the fire's note and the press's refusal line.
            self._refuse("", "no folder is declared in the Documents panel — nothing to walk")
            return []
        results: list[tuple[str, DocumentsRunSummary | None]] = []
        for source in sources:
            summary = await self.index(source.root)
            results.append((source.root, summary))
            if summary is not None and summary.stopped:
                break
        return results

    # ------------------------------------------------------- the person's per-file verbs (ADR-167)

    def _already_walking(self) -> str:
        """The single-flight refusal, spelled **once** for every walk-shaped press.

        ``index``, ``walk_all`` and ``update_file`` all meet the same law — one slot — and a
        sentence duplicated three times is three sentences waiting to drift. The wording is
        162's, unchanged; ``_running_root`` is what makes it a fact the panel can verify.
        """
        return (
            f"a walk for {self._running_root!r} is already running — this build walks one "
            "root at a time; press Stop, or wait for it to finish"
        )

    def _switch_refusal(self) -> str | None:
        """The two switch refusals — off, or no extra in this build — one spelling each.

        Sentences verbatim from :meth:`index`'s preflight (162's and 164's words), now shared
        with the per-file update, because "no walk runs until the next launch" is just as true
        of one file as of a folder. ``remove_file`` does **not** ask this: deleting derived
        data is cleanup, and refusing cleanup because a switch is off would strand the rows
        and points the switch is about — the same reason ``remove_source`` never checked.
        """
        rag = self._rag()
        if not rag.enabled:
            return (
                "retrieval is switched off (rag.enabled); switch it on in Settings — that "
                "switch needs a restart, and no walk runs until the next launch"
            )
        if not package_present():
            return (
                "this build cannot embed: the retrieval extra is not installed — run "
                "'uv sync --extra rag' in the dev tree, or use the packaged build, which "
                "carries it (ADR-164)"
            )
        return None

    async def update_file(self, path: str, query: str = "") -> DocumentsRunSummary | None:
        """Re-walk ONE indexed file: digest first, and the vectors only if the bytes moved.

        The per-file press of 166's law — it can only name a row the panel already shows, so
        the press can never point the walk at a path nobody declared. Everything below the
        preflight is :func:`~rag.index.index_file`, which is the folder walk's own
        :func:`~rag.index._index_one` with the folder parts taken off: same incremental rule
        (a file nobody edited costs one hash and lands ``unchanged 1``; a ``failed`` row
        retries), same delete-before-upsert, same read-only law — the file is only ever read.

        The slot it claims is the file's **root** (read from the store row, never from the
        path's parent — the row owns which root it belongs to), so the surface's
        ``running_root`` and every greying rule the panel already has are true of this press
        too, and the started/finished frames ride that root with ``path`` naming the file.
        Two named deviations from a folder walk:

        * **No stop half.** One file has no file boundary left to stop at — the press *is* the
          file — so a Stop landing mid-update leaves the cooperative wait exactly what 162
          said it is (the current parse's wall) and the update answers ``finished``. Nothing
          pretends otherwise: the ``stopping`` flag paints while it waits.
        * **No ``doc_runs`` row** (165's rule, 166's deviation kept) and no retirement —
          :func:`~rag.index.index_file`'s two absences, restated here because this is where a
          reader decides whether to add them back.

        After the run, the fresh page for that root rides back on ``documents.files`` — the
        acted-on row repaints from the store's new verdict without the person re-pressing
        files. Refusals arrive as ``_refuse``'s pair (frame + surface line), rootless frame
        like a walk-all refusal: no root of its own until the row says one.
        """
        if self._running_root is not None:
            self._refuse("", self._already_walking())
            return None
        sentence = self._switch_refusal()
        if sentence is not None:
            self._refuse("", sentence)
            return None
        row = self._store.get_file(path)
        if row is None:
            self._refuse(
                "",
                f"{path} is not in the index here — press index on its folder first; a "
                "one-file update can only name a file this index already has a verdict on",
            )
            return None

        # Claim first, dial second — index()'s measured order, kept for the same reason: the
        # availability dial can take connect_timeout_s and a second press inside it must meet
        # the single-flight refusal, not a second dial.
        self._running_root = row.root
        self._stopping = False
        self._stop_event.clear()
        self._problem = None

        probe = await asyncio.to_thread(availability, self._rag())
        self._database_line = probe.reason
        if not probe.ok and not probe.collection_missing:
            self._running_root = None
            self._stopping = False
            self._refuse(row.root, probe.reason)
            return None

        self._bus.publish(
            "documents.progress",
            DocumentsProgress(root=row.root, status="started", path=path),
            replay=False,
        )
        self.publish_state()

        report, points = await asyncio.to_thread(self._update_one, path)

        self._running_root = None
        self._stopping = False
        self._last_run = DocumentsRunSummary(
            root=report.root,
            seen=report.seen,
            unchanged=report.unchanged,
            indexed=report.indexed,
            chunks=report.chunks,
            skipped=report.skipped,
            retired=0,
            failures=len(report.failures),
            stopped=False,
            fatal=report.fatal or "",
            finished_at=now_iso(),
        )
        self._points_count = points
        status: Literal["failed", "finished"] = "failed" if report.fatal else "finished"
        if report.fatal is not None:
            self._problem = report.fatal
        self._bus.publish(
            "documents.progress",
            DocumentsProgress(
                root=report.root or row.root,
                status=status,
                path=path,
                seen=report.seen,
                indexed=report.indexed,
                unchanged=report.unchanged,
                skipped=report.skipped,
                chunks=report.chunks,
                failures=len(report.failures),
                # For one file the failure sentence *is* the news of the run; a folder walk
                # leaves it to the rows because it has hundreds. The row itself carries the
                # same words — this is the frame saying out loud what it just wrote down.
                detail=report.fatal or (report.failures[0][1] if report.failures else ""),
            ),
            replay=False,
        )
        self.publish_state()
        # The page that rides back is the one the press was made from (``query`` echoed from the
        # command): a file updated from a search repaints the search, not the folder's list.
        self._bus.publish(
            "documents.files", self.files_payload(row.root, query), replay=False
        )
        return self._last_run

    def _update_one(self, path: str) -> tuple[IndexReport, int | None]:
        """One file, on a worker thread — the client, the payload and the receipt dial all
        off-loop, exactly like :meth:`_walk` except for the per-file frame bridge: there is
        one file, and the started/finished frames already name it."""
        rag = self._rag()
        try:
            embedder = self._embedder_factory(
                embed_model=rag.embed_model, data_dir=self._data_dir
            )
            with self._client_factory(rag) as client:
                report = index_file(
                    path=path,
                    rag=rag,
                    store=self._store,
                    client=client,
                    embedder=embedder,
                )
        except Exception as exc:  # a factory refused before index_file's fatal could speak
            report = IndexReport(root="", fatal=f"cannot start indexing {path}: {exc}")
        receipt = availability(rag)
        self._database_line = receipt.reason
        return report, (receipt.points if receipt.ok else None)

    async def remove_file(self, path: str, query: str = "") -> None:
        """Forget ONE file's row and delete ITS points — the file on disk is never in reach.

        The per-file sibling of :meth:`remove_source`, and since the 2026-11-12 audit it
        inherits that method's ordering whole: **both** halves are this call's to attempt,
        so the points go first and a refused delete leaves the pair as it was — row and
        vectors both standing, nothing half-gone, and the note saying so. (The root
        withdrawal used to run the other way round, cascade first; that ordering is what
        this sentence once justified, and the audit found it the unrecoverable half — see
        :meth:`remove_source`.) Success forgets the row after, clears the collected count
        (nobody has counted the collection since its vectors moved), and rides the same
        fresh page as :meth:`update_file`.

        It claims no slot and asks no switch. No slot: the delete is idempotent by payload,
        two of it can run back to back, and painting a folder as "walking" over a milliseconds
        request would be a surface lying. No switch: cleanup of derived data is exactly what
        a person whose retrieval is off may still need (``remove_source``'s reasoning, and
        refusal would strand the rows the switch is about). And the corpus law is what the
        armed panel button prints: one delete, of points and a row, never of the file.
        """
        if self._running_root is not None:
            self._refuse("", self._already_walking())
            return
        row = self._store.get_file(path)
        if row is None:
            self._refuse(
                "",
                f"{path} is not in the index here — press index on its folder first; a "
                "per-file remove can only name a file this index already has a row for",
            )
            return
        self._problem = None
        note = await asyncio.to_thread(self._delete_file_points, self._rag(), path)
        if note is None:
            self._store.forget_file(path)
            self._points_count = None
        self._problem = note
        self.publish_state()
        # Same page-context echo as the update press: the list the person is looking at
        # repaints without their row, whatever folder that file happened to live in.
        self._bus.publish(
            "documents.files", self.files_payload(row.root, query), replay=False
        )

    def _delete_file_points(self, rag: RagConfig, path: str) -> str | None:
        """One path's points, off the loop. ``None`` means gone; a sentence says nothing went."""
        try:
            with self._client_factory(rag) as client:
                client.delete_points_by_payload(rag.collection, "path", path)
        except Exception as exc:
            return (
                f"{path}: its row is still in the index and its vectors are still in the "
                f"collection — nothing was removed ({exc})"
            )
        return None

    def _refuse(self, root: str, sentence: str) -> None:
        """One refusal, printed twice: a closing frame for this press, a surface line for
        every window and every repaint after it."""
        self._problem = sentence
        # Not "documents.index": a walk-all press's refusals come through here too, with no
        # root of their own (ADR-166), and as of ADR-170 neither do the map and open_file
        # refusals — the verb word widened once more, from "walk" to "press". The sentence is
        # the fact; the label must not invent one.
        log.info("documents press refused at %r: %s", root or "(no root)", sentence)
        self._bus.publish(
            "documents.progress",
            DocumentsProgress(root=root, status="failed", detail=sentence),
            replay=False,
        )
        self.publish_state()

    async def get_map(
        self,
        # ADR-181: the person raised the default 200 -> 1000; `map.py`'s constant is the source.
        max_nodes: int = 1000,
        layout: str = "galaxies",
        query: str = "",
        min_cosine: float | None = None,
    ) -> None:
        """Answer one ``documents.map`` ask with the corpus as geometry (ADR-170).

        A read of derived data, so it asks no switch — ``remove_file``'s reasoning widened:
        seeing what your vectors actually say is exactly what a person whose retrieval is
        switched off may still want. It claims no slot for itself either, but it still MEETS
        the slot: a scroll racing a live walk returns a collection mid-write, and a map drawn
        from a half-written truth is the one lie this panel will not tell — so a running walk
        answers the same ``_already_walking`` sentence every other press meets, and the map
        frame arrives only over a still corpus.

        The availability door is the walk's own door, carrying the walk's one exception (the
        module docstring's rule): ``collection_missing`` is not a refusal here either — the
        map over an absent collection is the EMPTY map with ``points=0``, because "plot what
        the collection says" over nothing honestly IS nothing, and the panel has its own
        posture for that. A database that refused the dial answers its sentence, like every
        door in this module.

        ADR-174 grew the ask without growing the read. ``query`` carries the person's own
        keywords, embedded sidecar-side through the SAME cached :meth:`_query_embedder`
        session the model's ``documents_search`` uses — one session per process, first embed
        measured 1 897 ms, every embed after 19-25 ms — and ``layout`` names the projection.
        The session object is created on the loop thread exactly where ``model_search``
        creates it (construction loads nothing; fastembed's door is inside ``_load``), but
        the EMBED itself runs on the worker inside ``_map_work``'s sentence-catch, so a
        missing extra or missing weights answers the embedder's own install sentence rather
        than a refusal invented here. The empty-collection posture does not move for a
        searched ask: keywords over no collection honestly IS the empty map — and nothing
        was embedded to say otherwise, so the frame's ``searched`` stays ``""``.

        ADR-178 grows that one read a fourth parameter, ``min_cosine`` — the person's own
        cosine floor, forwarded untouched to ``build_map``, which applies it only while a
        ranking ran and echoes the truth of that back on the frame. No new embed, no new
        scroll, no new door: the floor filters the SAME scored list the ranking produced.

        ADR-180 moves no parameter and adds no door — it only moves this read's DEFAULT
        layout from ``"pca"`` to ``"galaxies"``, matching the command's: opening the drawer
        asks the person's map now, not the 170 economy default. The empty-collection
        posture does not move for it (an absent collection is the empty map whoever the
        layout is), and every refusal the galaxies door meets is the umap door's sentence,
        already written here to name whatever layout the ask carried.
        """
        if self._running_root is not None:
            self._refuse("", self._already_walking())
            return
        rag = self._rag()
        probe = await asyncio.to_thread(availability, rag)
        self._database_line = probe.reason
        if not probe.ok and not probe.collection_missing:
            self._refuse("", probe.reason)
            return
        if probe.collection_missing:
            self._problem = None
            self._bus.publish("documents.map", DocumentsMap(nodes=(), points=0), replay=False)
            self.publish_state()
            return
        # No keywords, no embedder object at all — the plain map asks nothing of the model
        # machinery, and creating nothing behind an empty box is ``model_search``'s posture.
        session = self._query_embedder() if query else None
        body, sentence = await asyncio.to_thread(
            self._map_work, rag, max_nodes, layout, query, min_cosine, session
        )
        if body is None:
            self._refuse("", sentence or "the map could not be built")
            return
        self._problem = None
        # The scroll counted the collection — a fresh truth, and the surface may say it.
        self._points_count = body.points
        self._bus.publish("documents.map", body, replay=False)
        self.publish_state()

    def _map_work(
        self,
        rag: RagConfig,
        max_nodes: int,
        layout: str = "galaxies",
        query: str = "",
        min_cosine: float | None = None,
        session: EmbedderSession | None = None,
    ) -> tuple[DocumentsMap | None, str | None]:
        """Scroll, embed (when keywords came), aggregate, project — one client on a worker
        thread, and no frame until the whole answer exists: half a map is not a posture, it
        is either the map or a sentence.

        The numpy door is HERE, at the import, not for tidiness: a module-scope import would
        make this whole module — chip, panel, refusals, ledger — unimportable in a build
        without the ``[rag]`` extra, and that is ``embedder.py``'s fastembed rule restated
        for the map's math. A build without the extra never reaches this line anyway: its
        composition root answers the extra-missing sentence with no chip to press
        (:func:`documents_capability`). The LAYOUT cargo (sklearn, umap) rides behind a
        second door of the same rule — inside ``map._lay_out`` — and its ``ImportError``
        lands here as a refusal SENTENCE naming the extra, because a panel that drew PCA
        while the dropdown said UMAP is a receipt lying about its own picture.
        """
        from .map import CorpusPoint, MapRow, build_map

        try:
            with self._client_factory(rag) as client:
                scrolled = client.scroll_points(rag.collection, with_payload=["path", "root"])
        except Exception as exc:  # a refused scroll is a sentence, like every socket here
            return None, f"the map could not read the collection: {exc}"
        points: list[CorpusPoint] = []
        for item in scrolled:
            payload = item.get("payload") or {}
            vector = item.get("vector")
            path = str(payload.get("path") or "")
            root = str(payload.get("root") or "")
            if path and root and isinstance(vector, list) and vector:
                points.append(CorpusPoint(path=path, root=root, vector=[float(v) for v in vector]))
        # The keywords, embedded on THIS thread through the model tool's own session and its
        # own door (ADR-174): `EmbedderUnavailable` already carries the install-or-fetch
        # sentence, so it travels verbatim — `rag/search.py`'s refusal shape, no prose
        # invented here. A refused embed is a refusal, never a silently unranked map: the
        # person chose the filter, and the panel must hear that it did not run.
        query_vector: list[float] | None = None
        if query:
            if session is None:  # get_map hands one in for every non-empty query
                return None, "the map could not embed the keywords: no embedder was created"
            try:
                query_vector = session.embed_query(query)
            except EmbedderUnavailable as exc:
                return None, f"the map could not embed the keywords: {exc} Nothing was drawn."
            except (OSError, ValueError) as exc:  # a weights download that cannot reach the net
                log.warning("documents.map: the embedder failed: %s: %s", type(exc).__name__, exc)
                return None, (
                    "the map could not turn the keywords into a vector "
                    f"({type(exc).__name__}: {exc}). Nothing was drawn."
                )
        # The store, not the collection, says which files exist to be plotted (the corpus law
        # of 166/167) — and the paging now ALWAYS widens to every row the store has, searched
        # or not (ADR-174 widened it for the ranking; ADR-180 made it the only posture).
        # The acceptance tier caught the old split on the live window: unsearched, the store
        # paged to the cap, so the community partition ran over the recency page and ONE
        # collection answered DIFFERENT galaxies per posture (8/69 -> 33/5 on a search
        # press) — the flicker the ID-stability law forbids. The cap is build_map's DRAW
        # ceiling, not the math's input: ``geometry.truncated`` keeps the "node cap cut it"
        # sentence whatever the page. ``counts(None)`` is one exact SQL count, so this
        # ceiling is measured, not invented.
        counts = self._store.counts(None)
        every_row = max(counts["indexed"] + counts["failed"] + counts["skipped"], 1)
        rows, truncated_at_store = self._store.all_files(limit=every_row)
        try:
            geometry = build_map(
                points,
                [
                    MapRow(path=r.path, root=r.root, status=r.status, chunks=r.chunks, size=r.size)
                    for r in rows
                ],
                max_nodes=max_nodes,
                layout=layout,
                query_vector=query_vector,
                # ADR-178: the person's floor rides to the pure math, which applies it only
                # behind a real ranking and answers which floor actually ran.
                min_cosine=min_cosine,
            )
        except ImportError as exc:  # the layout's lazy door (sklearn / umap)
            return None, (
                f"the {layout!r} layout needs cargo this build does not carry "
                f"({type(exc).__name__}: {exc}) — install it with: uv sync --extra rag "
                f"(from {Path(__file__).parents[2]}). Nothing was drawn."
            )
        by_path = {r.path: r for r in rows}
        nodes = tuple(
            DocumentsMapNode(
                path=n.path,
                root=n.root,
                x=n.x,
                y=n.y,
                z=n.z,
                chunks=n.chunks,
                size=n.size,
                # The row answers for the verdict, so the ball and the file list print the
                # same words about the same file.
                status=by_path[n.path].status,
                # ADR-176: the colour grade's number rides straight from the pure math —
                # born against the real vectors there, drawn from on this side.
                distance=n.distance,
                # ADR-180: the community id rides the same way — computed there, over the
                # full plottable set, never re-derived on this side or in the scene.
                community=n.community,
                neighbours=tuple(
                    DocumentsMapLink(path=link.path, sim=link.sim) for link in n.neighbours
                ),
            )
            for n in geometry.nodes
        )
        return (
            DocumentsMap(
                nodes=nodes,
                points=geometry.points,
                truncated=geometry.truncated or truncated_at_store,
                # ADR-174's receipts: the echo of the layout THAT DREW (map.py chose it,
                # and a tiny cloud or a runtime refusal moved it to PCA honestly), the
                # keywords this map was ranked by, and the ranking's own count and best
                # cosine — claim beside number, and the person judges. The cast is the
                # seam between pure math and the wire's Literal: `_lay_out` returns only
                # members of `map.LAYOUTS` by construction, and test_wire_docs pins that
                # tuple equal to this Literal, so the fact is real and typed — not skipped.
                layout=cast(MapLayout, geometry.layout),
                searched=query,
                search_files=geometry.search_files,
                search_best=geometry.search_best,
                # ADR-178's receipts travel straight from the math: the floor THAT RAN
                # (None = it did not, whatever was typed) and how many cleared it before
                # the cap. The bottom line's numbers are these, not the panel's arithmetic.
                min_cosine=geometry.min_cosine,
                search_kept=geometry.search_kept,
                # ADR-180's pair, same straight ride: how many galaxies the corpus fell
                # into and how many field stars stand outside them, over the FULL set —
                # present only when the partition ran, absent when it did not.
                community_count=geometry.community_count,
                noise_count=geometry.noise_count,
            ),
            None,
        )

    async def open_file(self, path: str) -> None:
        """Hand ONE indexed file to the person's own OS association (ADR-170).

        Keyed on the store's row first, ``update_file``/``remove_file``'s keying word for
        word: a press can only name a file this index already created a row for. That check
        is what makes a path carried on the wire safe where ``about.open_report`` had to
        refuse paths outright — its command names the worry, ADR-167 found the answer. A row
        whose file left disk answers its own sentence after exactly one ``stat`` — and even
        that stat rides a worker thread, because ASYNC240 caught me putting a filesystem call
        on the event loop and the rule is exactly this panel's loop-must-keep-answering law:
        this verb never reads, writes, moves or deletes the file's bytes in either direction
        — it hands the PATH to Windows and stands back, and that sentence is the corpus law
        spoken by a third verb now.

        No slot (``startfile`` is milliseconds — ``remove_file``'s reasoning; painting a
        folder "walking" over it would be a lying surface), no switch (opening is not
        retrieval), no ``doc_runs`` row (the ledger keeps its one writer, the clock). And the
        success word is the hand-off's own, inherited with the helper from ``helppages``: the
        answer says the request was HANDED OVER and ACCEPTED, never promises a window
        appeared — nothing in this process can observe that, and the frame repeats only what
        was measured.
        """
        if self._running_root is not None:
            self._refuse("", self._already_walking())
            return
        row = self._store.get_file(path)
        if row is None:
            self._refuse(
                "",
                f"{path} is not in the index here — press index on its folder first; the map "
                "can only open a file this index already has a row for",
            )
            return
        if not await asyncio.to_thread(Path(path).is_file):
            self._refuse(
                row.root,
                f"{path} has a row but no longer sits on disk — nothing was handed to the "
                "operating system. The row and its vectors retire at that folder's next walk.",
            )
            return
        handed, detail = await asyncio.to_thread(hand_to_os, Path(path), what=path)
        if handed:
            log.info("documents handed %r to the operating system (%s)", path, detail)
            self._problem = None
            self._bus.publish(
                "documents.progress",
                DocumentsProgress(
                    root=row.root,
                    status="finished",
                    path=path,
                    detail=f"handed to the operating system, which accepted it: {detail}",
                ),
                replay=False,
            )
        else:
            # Not a refusal — the press passed every gate this side owns; the machine
            # answered no. It goes to the panel as the machine's sentence, verbatim.
            self._problem = detail
            self._bus.publish(
                "documents.progress",
                DocumentsProgress(root=row.root, status="failed", path=path, detail=detail),
                replay=False,
            )
        self.publish_state()

    async def pick_folder(self) -> None:
        """Answer one ``documents.pick_folder`` press by opening the machine's own
        folder dialog (ADR-172) — and changing **nothing**.

        The webview cannot ask this: zero Tauri permissions by written law, and a
        Chromium folder pick carries no absolute path (both halves measured, at
        :mod:`ospick`). So the dialog is the sidecar's to open — ``open_file``'s
        hand, the second OS act this panel makes — and it answers exactly one frame,
        ``documents.pick_folder``, carrying the chosen path (or ``""`` for the
        cancel) and a sentence. The frame adds nothing; the write stays the person's
        own ``add_source`` press with all of its keying and existence checks, which
        is what keeps the corpus law whole one layer down.

        No slot, and — unlike the map — it does not even MEET one: a dialog asks the
        OS for a path, not the collection for its contents, so a running walk cannot
        make it lie, and a dialog refused mid-walk would be the card-that-lies shape
        of 099 at OS scale (the ``add_source`` it feeds is allowed during a walk
        too). It asks no switch and needs no availability probe for the same reason
        ``add_source`` needs none: an intent is a store row, not a database read.
        The dialog blocks its worker thread for as long as the person takes — that
        is what a dialog IS — while the event loop keeps answering the socket.
        """
        try:
            chosen = await asyncio.to_thread(ospick.pick_directory)
        except ospick.PickerUnavailable as exc:
            # A sentence, not a traceback — and since ADR-195 the sentence names a shape the
            # person can act on: Tk left the packaging ``excludes`` line the day the fresh VM
            # proved it was missing, and the build steps now prove the bundle carries it, so
            # a machine that still answers this has an incomplete installation, not a
            # posture the next wrap would replace.
            self._refuse("", f"this build cannot open a folder dialog ({exc}) — an installed "
                             "bundle carries this toolkit, so this installation is incomplete: "
                             "reinstall from the current release")
            return
        except Exception as exc:  # a desktop that refuses the dialog answers its sentence
            self._refuse("", f"the folder dialog could not open: {exc}")
            return
        self._problem = None
        if chosen == "":
            log.info("documents folder dialog closed without a choice")
            self._bus.publish(
                "documents.pick_folder",
                DocumentsPicked(
                    root="",
                    sentence="you closed the folder dialog without choosing — nothing was "
                    "added, nothing was read, and this panel is exactly as it was.",
                ),
                replay=False,
            )
            return
        log.info("documents folder dialog picked %r", chosen)
        self._bus.publish(
            "documents.pick_folder",
            DocumentsPicked(
                root=chosen,
                sentence=f"picked {chosen} — the dialog adds nothing; press add this folder "
                "to stand it up as a standing intent, and even that press walks nothing.",
            ),
            replay=False,
        )

    def _walk(
        self, root: str, loop: asyncio.AbstractEventLoop
    ) -> tuple[IndexReport, int | None]:
        """The whole run, on a worker thread. Returns the report and the collection's count.

        The progress bridge is this function's one crossing: ``index_root`` calls it on this
        thread, and it hands a **built** frame (the counters are copied here, from the state of
        the report right now) to :meth:`loop.call_soon_threadsafe` — pydantic construction is
        self-contained, and the bus publish then happens where the bus's queues live. The
        receipt read (``availability``) rides the same thread for the same reason: it is a
        socket, and sockets belong off-loop.
        """
        rag = self._rag()

        def on_progress(report: IndexReport, path: str) -> None:
            frame = DocumentsProgress(
                root=root,
                status="file",
                path=path,
                seen=report.seen,
                indexed=report.indexed,
                unchanged=report.unchanged,
                skipped=report.skipped,
                chunks=report.chunks,
                failures=len(report.failures),
            )
            loop.call_soon_threadsafe(
                lambda: self._bus.publish("documents.progress", frame, replay=False)
            )

        try:
            embedder = self._embedder_factory(
                embed_model=rag.embed_model, data_dir=self._data_dir
            )
            with self._client_factory(rag) as client:
                report = index_root(
                    root=root,
                    rag=rag,
                    store=self._store,
                    client=client,
                    embedder=embedder,
                    progress=on_progress,
                    stop_requested=self._stop_event.is_set,
                )
        except Exception as exc:  # a factory refused before the walk's own fatal could speak
            report = IndexReport(root=root, fatal=f"cannot start indexing {root}: {exc}")

        receipt = availability(rag)
        self._database_line = receipt.reason
        return report, (receipt.points if receipt.ok else None)
