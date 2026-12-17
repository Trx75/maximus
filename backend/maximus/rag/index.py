"""The indexing run: walk, digest, read, split, embed, write (ADR-161).

This is where the two memories meet — ``DocumentsStore`` (what the last run decided) and the
person's Qdrant (the vectors themselves) — and it is deliberately the *only* place that talks
to both, because the incremental rule is a promise about their agreement: a file gets new
points only when its bytes changed, a file's old points go away only with its row, and the
sentence in a ``failed`` row is the sentence ``extract.py`` raised.

The rules, stated once here and cited nowhere else:

* **Identity is content-addressed.** A point's id is ``uuid5`` over
  ``maximus:documents:{sha256}:{ordinal}`` — so the same chunk of the same file generation
  always hashes to the same id, re-upserting it is a replacement and never a duplicate, and a
  file whose chunks changed shape still gets its *old* points deleted by payload filter first
  (``delete_points_by_payload`` — deleting by id would require re-chunking identically forever,
  a promise ``chunking.py`` refuses to make across a re-tuned cap).
* **Reading is paid for by change.** The digest decides: a matching digest with a non-failed
  verdict means the file is not opened at all this run. Files the extension allow-list does
  not read are passed by without a row *or* a digest — their bytes are never touched.
* **One bad file never ends the run.** Extraction failures become ``failed`` rows carrying one
  sentence, and the walk continues: 115 real PDFs is the population this was built for, and
  the ADR-160 lesson stands — one exotic document must not punish the other 114. Extraction
  runs behind ``extract_text_guarded``'s process wall for the stronger case the corpus showed:
  a file whose parser *never returns* (measured: 300 s and counting on one 27 MB PDF) becomes a
  failed row too, and a file that takes a parser down with it can no longer take this process down.
* **The corpus is read-only, in the strongest sense.** Nothing here writes, moves, renames or
  deletes a single file under an indexed root — the person's correction, quoted in the ROADMAP
  row, made this sentence load-bearing rather than stylistic. What gets deleted is *points*,
  in the person's own database, and only in the two shapes their intent asked for: this file
  changed, or this file no longer exists.
"""

from __future__ import annotations

import hashlib
import logging
import os
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path

from ..config import RagConfig
from ..store.documents import DocumentsStore
from .chunking import CHUNK_CAP_CHARS, CHUNK_OVERLAP_CHARS, chunk_text
from .embedder import EmbedderSession
from .extract import (
    MAX_FILE_BYTES,
    SUPPORTED_EXTENSIONS,
    ExtractionError,
    extract_text_guarded,
)
from .qdrant import QdrantClient

log = logging.getLogger("maximus.rag")

#: Point identity is a hash of a spelled sentence, and the sentence is a promise: re-hashing the
#: same chunk of the same file at the same path must give the same id in 2030, in a re-wrapped
#: build, with the collection untouched. Changing any part of this format retires every point id
#: — which is a corpus-wide re-embed, and a decision for an ADR, not an afternoon. ADR-161 made
#: that decision while the cost was zero: their Qdrant held **no collection at all** on
#: 2026-11-08 (``GET /collections`` → ``[]``, read twice), so no vector anywhere had to be
#: re-made for the sentence to change.
ID_NAMESPACE = uuid.UUID("6f9619ff-6c99-4a81-a0a0-3f9f6ad7dd0e")


def point_id(path: str, sha256: str, ordinal: int) -> str:
    """The one id for one chunk of one file, at one path, in one content generation.

    The three parts are the point's own payload, spelled in the same order: a point says which
    file it came from (``path``), which generation of that file's bytes (``sha256``) and which
    piece of it (``ordinal``), and the id means exactly the same triple. ``ordinal`` is why two
    chunks of one file are two points; the uuid5 keeps the id inside the one shape Qdrant's REST
    API accepts everywhere (unsigned integer or UUID string) — a raw ``sha256:3`` is neither.

    **Why the path is in here** (measured on the person's own corpus, not reasoned about): 143 of
    their files answered with text and gave **138 distinct digests** — five of them are
    byte-identical copies of another path, including a pair with completely unrelated names
    (``accuse-enregistrement-dces.pdf`` ≡ ``AEC_50806061_FF-551-GL_92677671.pdf``) and one file
    kept in three directories. Content-only ids made those twins one point: the second file's
    upsert silently replaced the first's, the surviving point carried only the last writer's
    path, and the first file was left a green ``indexed`` row whose points a later retirement of
    the twin deleted for good — ``unchanged()`` then skipped it forever. Putting the path in the
    id makes each file own its points, which is what the delete-before-upsert (``"path", key``)
    and the retirement (``delete_points_by_payload("path", …)``) already assumed they did. What
    it gives up is free dedup — two identical files are embedded twice, here five files out of
    one hundred forty-three — and dedup is a *display* question the payload's ``sha256`` already
    answers for ADR-162's panel.
    """
    name = f"maximus:documents:{path}:{sha256}:{ordinal}"
    return str(uuid.uuid5(ID_NAMESPACE, name))


def sha256_of(path: Path) -> str:
    """The digest of a file's whole current bytes, streamed — a 37 MB docx never holds a copy.

    Reading only, always: this is the read the incremental rule pays for, and the one it buys
    back on every later run.
    """
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


#: Embed one batch at a time; 32 chunks is a comfortable onnxruntime bite on a CPU that is also
#: answering conversations. The benchmark **measured at this size rather than tuning it**: 140
#: chunks through this batch shape in 58.41 s on this machine = **2.4 chunks/s**, ~13 s a batch,
#: and every projection in ADR-161 (a 192-file first index in ~27 minutes, of which 17.4 is
#: embedding) is built from that. No second batch size was measured, and this line says so — the
#: number worth beating is the 17-minute index, not a batch-size contest.
EMBED_BATCH = 32
#: Upsert points a batch at a time. Larger than the embed batch because the cost there is the
#: socket, not the model — measured on the person's own Qdrant 1.20.0: **140 points in 0.15 s**,
#: two orders of magnitude under one embed batch. The same run left one number for ADR-162's
#: panel to know before it draws a count: the collection then *reported* **135** points for those
#: 140 (see ``tests/test_rag_qdrant.py``'s live-tier note and ADR-161's row — Qdrant answers
#: ``points_count`` approximately unless the request asks it to count exactly), so a panel row
#: must never present that figure as a file-by-file truth.
UPSERT_BATCH = 128


@dataclass
class IndexReport:
    """What one root's run did, in numbers and in sentences."""

    root: str
    seen: int = 0
    unchanged: int = 0
    indexed: int = 0
    chunks: int = 0
    skipped: int = 0
    retired: int = 0
    #: (path, sentence) for every file that failed — the run keeps going; these are the rows
    #: the panel will show, and the reason the run is not simply "ok".
    failures: list[tuple[str, str]] = field(default_factory=list)
    #: Directories the walk could not open (permissions, a locked network share). Said, not
    #: swallowed: a silently incomplete walk is how "the index missed it" becomes unsolvable.
    unreadable_dirs: list[str] = field(default_factory=list)
    #: A run that could not even start (database down, extra missing) — the sentence, if any.
    fatal: str | None = None
    #: The person pressed Stop and the walk came to a boundary (ADR-162). This is an outcome,
    #: not a failure — ``ok`` stays true and rows already written stay written — but it says
    #: the walk is incomplete, which is what stops the panel calling a half-walk "up to date".
    stopped: bool = False

    @property
    def ok(self) -> bool:
        return self.fatal is None


#: Office writes these beside a document while it holds it open — ``~$Solaire.xlsx`` and two
#: more showed up in the benchmark's own refusal census (ADR-161, 4 owner/password rows), and
#: that row left the decision here: they are **skipped, not failed**. A lock artefact is not a
#: document, it dies when the Office window closes, and painting it red in the panel teaches a
#: person to ignore the failed counter — the one number the panel exists to make them read.
OWNER_FILE_PREFIX = "~$"


def is_owner_file(name: str) -> bool:
    """Whether this filename is an Office lock artefact rather than a file to index."""
    return name.startswith(OWNER_FILE_PREFIX)


def _retire_skipped_points(
    rag: RagConfig, client: QdrantClient, key: str, report: IndexReport
) -> None:
    """Drop the points of a file this run skipped (ADR-179 audit, B1).

    The skip branches used to write their honest row - "nothing of it was opened", "skipped
    without opening it" - and leave the deletion of that path's points to nobody. A file the
    first walk indexed and a later walk refused (it grew past the ceiling, or an old build
    indexed an owner-named ``.txt`` before ADR-161 decided what those are) kept answering:
    the search quoted chunks the panel swore it had never opened, and the map plotted it with
    the old chunk count. The row is the panel's truth, so the vectors go with it. A failed
    delete is said as a failure line - vectors that stay behind after this sentence are
    exactly the mismatch the call exists to close, and hiding that would rebuild the
    mismatch one level down.
    """
    try:
        client.delete_points_by_payload(rag.collection, "path", key)
    except Exception as exc:
        report.failures.append((key, f"points not retired for a skipped {key}: {exc}"))


def _is_link(path: Path) -> bool:
    """Symlink or junction — the two ways a Windows directory entry points somewhere else.

    This is not belt-and-braces over ``os.walk``'s ``followlinks``: it measured as a **gap** the
    day ADR-167 asked for recursion (2026-11-10, this machine): ``os.path.islink`` answers
    ``False`` for a junction — junctions are reparse points, not symlinks, and Python has said
    so since :func:`os.path.isjunction` was added to say it out loud — and an
    ``os.walk(followlinks=False)`` descended straight through one into a planted file outside
    the walked root. ``followlinks`` guards only the symlink half of the sentence this module
    has always claimed; the junction half is guarded here, on the pruned ``dirnames``.
    """
    return path.is_symlink() or os.path.isjunction(str(path))


def _walk_files(root: Path, report: IndexReport) -> Iterator[Path]:
    """Every candidate file under ``root``, at **any depth** — allow-listed suffixes only,
    linked directories never entered.

    The recursion is the whole tree: ``os.walk`` descends every folder inside the declared
    folder, and ADR-167 pinned that promise with a three-level fixture because the person
    asked for it in words ("recursive in all subdirs") and one nesting level in a fixture
    would not tell a deeper tree from a ``maxdepth=2`` accident.

    The allow-list runs on the *name*, before a byte: this is what turns the person's 1 258-file
    Desktop into ~200 documents without opening the other 1 058 (their own walk measured those
    numbers, and 29 GB of the total is video). Never entering a linked directory is not a
    shortcut here, it is a guard: a link out of the root indexes the person's *other* folders
    under a root they did not add, and a link into it can make the walk never end — and both
    halves of that link sentence are real on Windows, which is why the pruning above is explicit
    rather than trusting ``followlinks``.

    Owner files are *not* filtered here, on purpose: they must reach :func:`index_root`'s loop
    so they get a named ``skipped`` row in the store (ADR-162's decision), not a silent
    disappearance — a file the panel never mentions is a file whose *absence* a person cannot
    ask about.
    """

    def note_error(exc: OSError) -> None:
        report.unreadable_dirs.append(str(getattr(exc, "filename", root)))

    for dirpath, dirnames, filenames in os.walk(root, onerror=note_error):
        # Prune in place, which is how ``os.walk`` is told not to descend: a junction (or
        # symlink) to a folder outside the corpus would otherwise read the person's other
        # folders as if they had been declared, and one pointing upward walks forever.
        dirnames[:] = [d for d in dirnames if not _is_link(Path(dirpath) / d)]
        for name in filenames:
            path = Path(dirpath) / name
            if path.suffix.lower() in SUPPORTED_EXTENSIONS:
                yield path


def index_root(
    *,
    root: str,
    rag: RagConfig,
    store: DocumentsStore,
    client: QdrantClient,
    embedder: EmbedderSession,
    cap: int = CHUNK_CAP_CHARS,
    overlap: int = CHUNK_OVERLAP_CHARS,
    progress: Callable[[IndexReport, str], None] | None = None,
    stop_requested: Callable[[], bool] | None = None,
) -> IndexReport:
    """Bring one root's slice of the collection up to date. Never raises for a *file*.

    The two things that can stop the whole run are the database refusing to be used and the
    embedder being missing on this machine; both come back as ``fatal`` sentences, because a
    caller this close to a person's settings deserves a word to show rather than a traceback to
    log. Everything below that line is per-file, and per-file failures are data.

    The two hooks are ADR-162's, and their granularity is a measured decision, not an
    accident. ``progress(report, path)`` fires **once per file**, naming the file just
    finished — on this person's corpus that is ~200
    frames for a whole-corpus run, and a corpus of their stated "1 000 plus more later" is
    ~1 000 small frames against a run measured in *tens of minutes* (547 s extraction +
    16.5 min embedding, ADR-161): per-file is the finest reporting the run's own cost can
    afford to make cheap. ``stop_requested`` is checked at the same boundary and is
    **cooperative**: a file already inside ``extract_text_guarded`` runs to its own 120 s
    wall before the flag can be seen, and the panel says exactly that, because ADR-161
    measured that wall on a real 27 MB PDF (120.11 s). The alternative — killing the worker
    mid-parse — would strand the guard's spawn child, which is the one thing that guard's
    three leak paths exist to prevent.
    """
    report = IndexReport(root=root)
    root_path = Path(root)
    if not root_path.is_dir():
        report.fatal = f"{root} is not a directory this process can read"
        return report

    try:
        if not client.collection_exists(rag.collection):
            client.create_collection(rag.collection, rag.embed_model)
        embedder.load()
    except Exception as exc:  # the two fatal doors above, and only them worth catching whole
        report.fatal = f"cannot start indexing {root}: {exc}"
        return report

    # The foreign key states the rule the panel will spell out in words (ADR-162): a file row
    # belongs to a standing intent, and *this call is that intent* — nobody walks a corpus
    # into a collection without meaning to. ``add_source`` is the standing-once register: a
    # re-run does not re-register and a re-index of an added root is not a fresh start; only
    # ``remove_source`` (the panel's withdrawal, with its cascade) ends it.
    store.add_source(root)

    seen: set[str] = set()
    for path in _walk_files(root_path, report):
        if stop_requested is not None and stop_requested():
            # Stopping is an outcome, not a failure: the rows written so far are true, and the
            # report says the walk is not. The ``return`` past this point is the load-bearing
            # part — see the retirement guard below.
            report.stopped = True
            return report
        key = str(path)
        seen.add(key)
        report.seen = len(seen)
        try:
            stat = path.stat()
        except OSError as exc:
            report.failures.append((key, f"cannot stat {path.name}: {exc.strerror or exc}"))
            if progress is not None:
                progress(report, key)
            continue

        if stat.st_size > MAX_FILE_BYTES:
            store.record_file(
                path=key,
                root=root,
                sha256="",
                size=stat.st_size,
                mtime=stat.st_mtime_ns,
                status="skipped",
                error=(
                    f"{path.name} is {stat.st_size:,} bytes, over the "
                    f"{MAX_FILE_BYTES:,}-byte ceiling; nothing of it was opened"
                ),
            )
            _retire_skipped_points(rag, client, key, report)
            report.skipped += 1
            if progress is not None:
                progress(report, key)
            continue

        if is_owner_file(path.name):
            # ADR-161 left this call here and this is it: the benchmark met these files as
            # ``BadZipFile`` *failures* on the person's own corpus, and a failed row for a file
            # that no document is turns the one number the panel makes them read into noise.
            # Named, recorded, not opened — the read-only law never even gets asked to apply,
            # because no byte past ``stat`` is touched.
            store.record_file(
                path=key,
                root=root,
                sha256="",
                size=stat.st_size,
                mtime=stat.st_mtime_ns,
                status="skipped",
                error=(
                    f"{path.name} is an Office owner file — a lock artefact a running Office "
                    "program leaves beside a document, not a document; skipped without opening it"
                ),
            )
            _retire_skipped_points(rag, client, key, report)
            report.skipped += 1
            if progress is not None:
                progress(report, key)
            continue

        try:
            digest = sha256_of(path)
        except OSError as exc:
            report.failures.append((key, f"cannot read {path.name}: {exc.strerror or exc}"))
            if progress is not None:
                progress(report, key)
            continue

        if store.unchanged(key, digest):
            report.unchanged += 1
            if progress is not None:
                progress(report, key)
            continue

        _index_one(
            path=path,
            key=key,
            root=root,
            digest=digest,
            size=stat.st_size,
            mtime=stat.st_mtime_ns,
            rag=rag,
            store=store,
            client=client,
            embedder=embedder,
            cap=cap,
            overlap=overlap,
            report=report,
        )
        if progress is not None:
            progress(report, key)

    # The stop returns above, and this early return is the same decision spelled for the
    # reader: a half-walk's ``seen`` set is a partial truth, and ``vanished_files(root, seen)``
    # over it would name every file the walk had not reached yet as gone — deleting points
    # for files that are sitting on disk, which is the corpus law inverted by an accident of
    # where the Stop button happened to land. A stopped run defers all retirement; the next
    # complete walk does it, with a complete ``seen``.
    if report.stopped:
        return report

    # Retirement second, after every current file has been accounted for: a file that exists
    # but failed this run keeps its old row (and its points, if its bytes did not change), and
    # only files the walk did not see at all lose both.
    for row in store.vanished_files(root, seen):
        try:
            client.delete_points_by_payload(rag.collection, "path", row.path)
        except Exception as exc:
            report.failures.append((row.path, f"points not retired for {row.path}: {exc}"))
            continue
        store.forget_file(row.path)
        report.retired += 1

    return report


def index_file(
    *,
    path: str,
    rag: RagConfig,
    store: DocumentsStore,
    client: QdrantClient,
    embedder: EmbedderSession,
    cap: int = CHUNK_CAP_CHARS,
    overlap: int = CHUNK_OVERLAP_CHARS,
) -> IndexReport:
    """Bring exactly **one file's** slice of the collection up to date (ADR-167).

    The panel's per-file *update* press calls this so a person who edited one PDF does not pay
    for a folder re-walk — and it is the same machinery, not a second copy of it: the digest
    first, the same ``unchanged()`` rule (a ``failed`` row retries, because a digest match on a
    failed verdict is the one match the incremental rule refuses to honour), then
    :func:`_index_one` — the very function the folder walk calls per file, delete-before-upsert
    and all. The report is a one-file ``IndexReport`` whose counts read ``seen=1`` plus one of
    ``unchanged`` / ``indexed`` / ``skipped`` / ``failures``, so the caller's finished frame is
    the same sentence-shape a folder walk's summary already is.

    Two things the folder walk does, this deliberately does not:

    * **No retirement phase.** Retirement is a statement about a *root* — "the walk saw
      everything, and what it did not see is gone". One file's update can say nothing of the
      kind, and running one over the root's rows on a stale ``seen`` set would delete points for
      every file this call never looked at. The per-file sibling of that statement is the
      panel's own *remove* press, which names the file.
    * **No ``add_source``.** A one-file update is not a new standing intent; the intent is the
      root's row the panel already carries — which is exactly where this call reads the file's
      root from: **the store row**. No row, no walk — this function refuses a file the panel
      never indexed rather than hashing a path typed at it, the 166 ``walk_all`` law (a press
      can only act on what is already declared) restated one layer down. The caller in
      ``service.py`` refuses with the person-facing sentence first; this door exists so the
      refusal cannot be forgotten by a future caller.

    It writes no ``doc_runs`` row either — that ledger's one writer is the night clock (ADR-165),
    and a press stays a press (ADR-166's deviation, kept).
    """
    row = store.get_file(path)
    if row is None:
        report = IndexReport(root="")
        report.fatal = (
            f"{path} is not in the index here — press index on its folder first; a one-file "
            "update can only name a file this index already has a verdict on"
        )
        return report

    report = IndexReport(root=row.root)
    file_path = Path(path)
    key = row.path

    try:
        # The same two fatal doors as a root walk — the collection refusing to exist and the
        # payload refusing to load — and nothing else caught whole, for the same reason.
        if not client.collection_exists(rag.collection):
            client.create_collection(rag.collection, rag.embed_model)
        embedder.load()
    except Exception as exc:
        report.fatal = f"cannot start indexing {file_path.name}: {exc}"
        return report

    try:
        stat = file_path.stat()
    except OSError as exc:
        # The row says the file was here; the disk says it is not. Neither half gets rewritten:
        # a stale row is a fact the panel can show and act on (remove), and "reading is paid
        # for by change" says nothing about bytes that are gone. The OS reason rides in
        # parentheses for the rare case where "gone" is a permission story, not a deletion.
        report.fatal = (
            f"{file_path.name} is not on disk anymore — its row is stale, and this update "
            f"changed nothing; remove the row instead ({exc.strerror or exc})"
        )
        return report

    if stat.st_size > MAX_FILE_BYTES:
        # The ceiling is a law about opening bytes, so it gates here too: a file that grew past
        # it since the last walk must not be read by the back door of an update press.
        store.record_file(
            path=key,
            root=row.root,
            sha256="",
            size=stat.st_size,
            mtime=stat.st_mtime_ns,
            status="skipped",
            error=(
                f"{file_path.name} is {stat.st_size:,} bytes, over the "
                f"{MAX_FILE_BYTES:,}-byte ceiling; nothing of it was opened"
            ),
        )
        _retire_skipped_points(rag, client, key, report)
        report.skipped += 1
        return report

    if is_owner_file(file_path.name):
        store.record_file(
            path=key,
            root=row.root,
            sha256="",
            size=stat.st_size,
            mtime=stat.st_mtime_ns,
            status="skipped",
            error=(
                f"{file_path.name} is an Office owner file — a lock artefact a running Office "
                "program leaves beside a document, not a document; skipped without opening it"
            ),
        )
        _retire_skipped_points(rag, client, key, report)
        report.skipped += 1
        return report

    try:
        digest = sha256_of(file_path)
    except OSError as exc:
        report.failures.append((key, f"cannot read {file_path.name}: {exc.strerror or exc}"))
        return report

    report.seen = 1
    if store.unchanged(key, digest):
        report.unchanged = 1
        return report

    _index_one(
        path=file_path,
        key=key,
        root=row.root,
        digest=digest,
        size=stat.st_size,
        mtime=stat.st_mtime_ns,
        rag=rag,
        store=store,
        client=client,
        embedder=embedder,
        cap=cap,
        overlap=overlap,
        report=report,
    )
    return report


def _index_one(
    *,
    path: Path,
    key: str,
    root: str,
    digest: str,
    size: int,
    mtime: int,
    rag: RagConfig,
    store: DocumentsStore,
    client: QdrantClient,
    embedder: EmbedderSession,
    cap: int,
    overlap: int,
    report: IndexReport,
) -> None:
    """One file: extract, split, embed, replace its points, write its row. Failures are rows."""
    try:
        # Guarded on purpose: the corpus is a directory nobody curated, and one real 27 MB PDF in
        # this person's own files spends five-plus minutes inside pypdf. An in-process extractor
        # can neither interrupt nor survive that; the guard turns it into one failed row. (Tests
        # that pin *ordering* monkeypatch this back to the in-process function for speed.)
        extracted = extract_text_guarded(path)
    except ExtractionError as exc:
        store.record_file(
            path=key,
            root=root,
            sha256=digest,
            size=size,
            mtime=mtime,
            status="failed",
            error=str(exc),
        )
        report.failures.append((key, str(exc)))
        return

    chunks = chunk_text(extracted.text, cap=cap, overlap=overlap)
    try:
        # Old points go first: upserting new ids without dropping the old ones would leave
        # a changed file findable twice, once per generation, forever.
        client.delete_points_by_payload(rag.collection, "path", key)
        for start in range(0, len(chunks), EMBED_BATCH):
            batch = chunks[start : start + EMBED_BATCH]
            vectors = embedder.embed_documents(batch)
            points = [
                {
                    "id": point_id(key, digest, start + offset),
                    "vector": vector,
                    "payload": {
                        "path": key,
                        "root": root,
                        "sha256": digest,
                        "ordinal": start + offset,
                        "text": text,
                        "truncated": extracted.truncated,
                    },
                }
                for offset, (text, vector) in enumerate(zip(batch, vectors, strict=True))
            ]
            for upsert_start in range(0, len(points), UPSERT_BATCH):
                client.upsert_points(
                    rag.collection, points[upsert_start : upsert_start + UPSERT_BATCH]
                )
    except Exception as exc:
        # Embedding or the database refused *this file*: the run continues, but the row must
        # say failed — a row claiming `indexed` with no vectors behind it is the lie this
        # module's whole ordering exists to prevent, and the delete above makes "half the old
        # points kept, half the new ones missing" impossible: a retry starts from zero.
        message = f"{path.name}: indexing failed ({type(exc).__name__}: {exc})"
        store.record_file(
            path=key,
            root=root,
            sha256=digest,
            size=size,
            mtime=mtime,
            status="failed",
            error=message,
        )
        report.failures.append((key, message))
        return

    store.record_file(
        path=key,
        root=root,
        sha256=digest,
        size=size,
        mtime=mtime,
        status="indexed",
        chunks=len(chunks),
    )
    report.indexed += 1
    report.chunks += len(chunks)
