"""What the document index remembers, so it can refuse to redo work (ADR-161).

The vectors live in the person's Qdrant; **this table is why an index run does not re-read the
corpus**. It answers three questions and no other component holds their answers: which roots
were asked for (a `doc_sources` row is a standing intent, not a run log), what the last runs
decided file by file (`doc_files`, one row per file the walk could name), and — the incremental
rule's whole basis — *is this file the one I already read* (digest equality, with the status
next to the digest precisely because a digest match on a failed file means "try again", not
"leave it broken").

A fourth table, `doc_runs` (ADR-165), belongs to the night clock and answers a question the
three above cannot: *did last night's fire run at all*. One row per fire, written when the
fire ends, including the fires that refused — the catch-up rule reads it to decide whether
the night is spent, and the panel reads it to say so in words.

Two boundaries this module keeps straight. It never touches a file or Qdrant: `index.py` reads
and writes both, and this is the memory of what it decided — the same division ``AttachmentStore``
and the store of saved files keep from their callers. And the row's `error` is not a debug
field: it is the sentence the panel will show in that file's row (ADR-162), written by
``extract.py`` at the moment of the failure and carried here unchanged.
"""

from __future__ import annotations

import os
import sqlite3
from dataclasses import dataclass
from typing import Literal

from ..events import now_iso
from .db import unit

#: The three states a person can act on, pinned in the schema's CHECK too — both spellings,
#: because a CHECK the Python type does not share drifts, and a Literal the CHECK does not
#: share lets SQLite accept a word the panel cannot render.
FileStatus = Literal["indexed", "failed", "skipped"]


@dataclass(frozen=True)
class DocSource:
    """One directory the person asked the index to carry."""

    root: str
    added_at: str


@dataclass(frozen=True)
class DocFile:
    """One file the walk named, as the last run left it."""

    path: str
    root: str
    sha256: str
    size: int
    mtime: int
    status: FileStatus
    chunks: int
    error: str
    indexed_at: str


@dataclass(frozen=True)
class DocRun:
    """One scheduled fire's receipt (ADR-165), written when the fire ends.

    The counts are the fire's **sum across every root it reached** — a fire walks the declared
    roots in sequence, and a person reading "last night" asks about the night, not about one
    folder. ``roots_walked`` and ``roots_refused`` stay separate on purpose: a fire that walked
    nothing and refused everything still RAN, and the catch-up rule must count it as spent.
    """

    id: int
    started_at: str
    finished_at: str
    roots_walked: int
    roots_refused: int
    seen: int
    unchanged: int
    indexed: int
    chunks: int
    skipped: int
    retired: int
    failures: int
    stopped: bool
    fatal: str
    note: str


class DocumentsStore:
    """Sources, per-file verdicts, the fire ledger, and the cascade that forgets a root cleanly."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    # ------------------------------------------------------------------ sources

    def add_source(self, root: str) -> bool:
        """Record a standing intent to index ``root``. ``False`` if it was already standing.

        Re-adding is not an error and not a re-index: adding a root that is already there must
        not become the accidental way to restart a corpus-wide embedding run.

        (ADR-179 audit, B2) "Already standing" is decided the way the filesystem under the
        root decides it: on Windows ``C:\\docs`` and ``c:\\DOCS`` name ONE folder, and two
        standing intents would walk it twice, embed every file twice and count the corpus
        twice. ``os.path.normcase`` spells that sameness for the comparison — identity off
        Windows, where those spellings really are different folders. The row keeps the first
        spelling the person typed, because it is also the Qdrant payload key half of every
        point under it; only the match is normalised.
        """
        wanted = os.path.normcase(root)
        if any(
            os.path.normcase(row[0]) == wanted
            for row in self._conn.execute("SELECT root FROM doc_sources")
        ):
            return False
        cur = self._conn.execute(
            "INSERT OR IGNORE INTO doc_sources (root, added_at) VALUES (?, ?)", (root, now_iso())
        )
        return cur.rowcount == 1

    def remove_source(self, root: str) -> int:
        """Delete the source and, by cascade, every file row under it.

        Returns how many file rows went with it — the number ``index.py`` needs before it asks
        Qdrant to drop the root's points, so "the vectors are gone" can be a report and not a
        hope. The point deletion is the caller's; this function only says which root is now
        nobody's, and it does not pretend to have touched the database that holds the vectors.
        """
        with unit(self._conn):
            files = self._conn.execute(
                "SELECT COUNT(*) FROM doc_files WHERE root = ?", (root,)
            ).fetchone()[0]
            self._conn.execute("DELETE FROM doc_sources WHERE root = ?", (root,))
        return int(files)

    def list_sources(self) -> list[DocSource]:
        rows = self._conn.execute(
            "SELECT root, added_at FROM doc_sources ORDER BY added_at, root"
        ).fetchall()
        return [DocSource(root=row[0], added_at=row[1]) for row in rows]

    # ------------------------------------------------------------------ per-file verdicts

    def get_file(self, path: str) -> DocFile | None:
        row = self._conn.execute(
            "SELECT path, root, sha256, size, mtime, status, chunks, error, indexed_at "
            "FROM doc_files WHERE path = ?",
            (path,),
        ).fetchone()
        if row is None:
            return None
        return DocFile(
            path=row[0],
            root=row[1],
            sha256=row[2],
            size=row[3],
            mtime=row[4],
            status=row[5],
            chunks=row[6],
            error=row[7],
            indexed_at=row[8],
        )

    def unchanged(self, path: str, sha256: str) -> bool:
        """The incremental rule, asked as one question: *skip this read entirely*.

        True when the stored digest matches **and** the stored status is not ``failed``.
        ``indexed`` and ``skipped`` both pass: a skipped verdict is deterministic policy — the
        size ceiling is measured by ``stat``, so a second look at the same bytes would decide
        the same thing — while a failed verdict may have been this build's fault (an extractor
        since fixed), and a digest match must not hide that fix forever.
        """
        row = self._conn.execute(
            "SELECT status FROM doc_files WHERE path = ? AND sha256 = ?", (path, sha256)
        ).fetchone()
        return row is not None and row[0] in ("indexed", "skipped")

    def record_file(
        self,
        *,
        path: str,
        root: str,
        sha256: str,
        size: int,
        mtime: int,
        status: FileStatus,
        chunks: int = 0,
        error: str = "",
    ) -> None:
        """One file's verdict for this run, replacing whatever the last run said.

        Insert-or-replace is honest here because *this run just read the file*: there is no
        older truth to merge with, and a run that indexed 12 chunks over a previous 9 must not
        leave the 9 readable by anything.
        """
        self._conn.execute(
            "INSERT OR REPLACE INTO doc_files "
            "(path, root, sha256, size, mtime, status, chunks, error, indexed_at) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (path, root, sha256, size, mtime, status, chunks, error, now_iso()),
        )

    def forget_file(self, path: str) -> None:
        """Drop the row of a file that no longer exists. The caller drops its vectors first."""

        self._conn.execute("DELETE FROM doc_files WHERE path = ?", (path,))

    def vanished_files(self, root: str, existing: set[str]) -> list[DocFile]:
        """Rows under ``root`` whose files the walk did not see this time.

        Returns whole rows, not paths: a future run retiring them needs each one's *path* to
        filter its points, and a caller should not have to remember which of its own keys
        Qdrant matches on.
        """
        rows = self._conn.execute(
            "SELECT path, root, sha256, size, mtime, status, chunks, error, indexed_at "
            "FROM doc_files WHERE root = ?",
            (root,),
        ).fetchall()
        return [
            DocFile(
                path=row[0],
                root=row[1],
                sha256=row[2],
                size=row[3],
                mtime=row[4],
                status=row[5],
                chunks=row[6],
                error=row[7],
                indexed_at=row[8],
            )
            for row in rows
            if row[0] not in existing
        ]

    # ------------------------------------------------------------------ counts

    def files_for_root(self, root: str, limit: int = 500) -> tuple[list[DocFile], bool]:
        """A root's rows, panel order (newest first), and whether the list is the whole story."""
        rows = self._conn.execute(
            "SELECT path, root, sha256, size, mtime, status, chunks, error, indexed_at "
            "FROM doc_files WHERE root = ? ORDER BY indexed_at DESC, path LIMIT ?",
            (root, limit + 1),
        ).fetchall()
        truncated = len(rows) > limit
        files = [
            DocFile(
                path=row[0],
                root=row[1],
                sha256=row[2],
                size=row[3],
                mtime=row[4],
                status=row[5],
                chunks=row[6],
                error=row[7],
                indexed_at=row[8],
            )
            for row in rows[:limit]
        ]
        return files, truncated

    def search_files(self, query: str, limit: int = 500) -> tuple[list[DocFile], bool]:
        """Rows whose *stored path* contains ``query``, across every root (ADR-167).

        The search is folder-agnostic by construction: the corpus is one collection (ADR-160)
        and the person asking "where is the file about X" has no folder in mind, so this asks
        the table, not one root's slice of it. A client-side filter over the 500-row page
        would search a page and call it the corpus — the whole reason this lives here.

        ``LIKE`` with an explicit ``ESCAPE '\'`` and the needle's own wildcards escaped first:
        a person typing ``report_2024`` means the underscore, not "any character", and without
        the ESCAPE clause SQLite would read their needle as a pattern they never wrote. Ordering
        and the ``limit + 1`` truncation trick are ``files_for_root``'s, unchanged, so both
        pages answer "is this the whole story" the same way. Case: SQLite's ``LIKE`` is
        case-insensitive for ASCII, which is what a person hunting a filename expects; the
        non-ASCII half stays case-sensitive and the panel says the needle back verbatim rather
        than promising more than the match.
        """
        needle = query.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        rows = self._conn.execute(
            "SELECT path, root, sha256, size, mtime, status, chunks, error, indexed_at "
            "FROM doc_files WHERE path LIKE ? ESCAPE '\\' ORDER BY indexed_at DESC, path LIMIT ?",
            (f"%{needle}%", limit + 1),
        ).fetchall()
        truncated = len(rows) > limit
        files = [
            DocFile(
                path=row[0],
                root=row[1],
                sha256=row[2],
                size=row[3],
                mtime=row[4],
                status=row[5],
                chunks=row[6],
                error=row[7],
                indexed_at=row[8],
            )
            for row in rows[:limit]
        ]
        return files, truncated

    def all_files(self, limit: int = 500) -> tuple[list[DocFile], bool]:
        """Every row in the table, newest first, capped the ``files_for_root`` way (ADR-170).

        The map asks "what does the corpus hold" as ONE question; paging it root-by-root
        would be N answers called one corpus, which is ADR-160's law seen from the other
        end. Same ``ORDER BY indexed_at DESC, path`` and same ``limit + 1`` truncation as
        ``search_files`` — deliberately not ``search_files("%")``: a ``LIKE '%%'`` scan is
        a search pretending to be a listing, and an explicit method says what it is. The
        cap is the caller's (the map's own node cap), so one honest ``truncated`` answers
        "did I see everything" at every surface that uses it.
        """
        rows = self._conn.execute(
            "SELECT path, root, sha256, size, mtime, status, chunks, error, indexed_at "
            "FROM doc_files ORDER BY indexed_at DESC, path LIMIT ?",
            (limit + 1,),
        ).fetchall()
        truncated = len(rows) > limit
        files = [
            DocFile(
                path=row[0],
                root=row[1],
                sha256=row[2],
                size=row[3],
                mtime=row[4],
                status=row[5],
                chunks=row[6],
                error=row[7],
                indexed_at=row[8],
            )
            for row in rows[:limit]
        ]
        return files, truncated

    def counts(self, root: str | None = None) -> dict[str, int]:
        """How many files sit in each state — and ``chunks`` as their sum.

        One query, three numbers: the panel header (ADR-162) and the run summary (today the
        only reader) ask the same question at different moments, and neither should own a
        private count that can drift from the other's.
        """
        where = "WHERE root = ?" if root is not None else ""
        args: tuple[object, ...] = (root,) if root is not None else ()
        rows = self._conn.execute(
            f"SELECT status, COUNT(*), SUM(chunks) FROM doc_files {where} GROUP BY status",
            args,
        ).fetchall()
        out = {"indexed": 0, "failed": 0, "skipped": 0, "chunks": 0}
        for status, number, chunks in rows:
            out[str(status)] = int(number)
            out["chunks"] += int(chunks or 0)
        return out

    # ------------------------------------------------------------------ fire ledger

    def record_run(
        self,
        *,
        started_at: str,
        finished_at: str,
        roots_walked: int,
        roots_refused: int,
        seen: int,
        unchanged: int,
        indexed: int,
        chunks: int,
        skipped: int,
        retired: int,
        failures: int,
        stopped: bool,
        fatal: str = "",
        note: str = "",
    ) -> int:
        """One night clock fire's receipt, kept whether or not any root walked.

        Written **after** the fire, never before: a process killed mid-walk leaves no row, and
        the next launch reading "no receipt for last night" is the documented posture — catch-up
        covers the missed night, not the severed fire — while a half-written row painted as a
        completed receipt would be the exact lie the ledger exists to prevent. A refusal before
        any walk is still a fire, so it lands here too, with its sentences in ``note``.
        """
        with unit(self._conn):
            cur = self._conn.execute(
                "INSERT INTO doc_runs (started_at, finished_at, roots_walked, roots_refused, "
                "seen, unchanged, indexed, chunks, skipped, retired, failures, stopped, "
                "fatal, note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    started_at,
                    finished_at,
                    roots_walked,
                    roots_refused,
                    seen,
                    unchanged,
                    indexed,
                    chunks,
                    skipped,
                    retired,
                    failures,
                    int(stopped),
                    fatal,
                    note,
                ),
            )
            return int(cur.lastrowid or 0)

    def last_run(self) -> DocRun | None:
        """The newest fire's receipt, whatever it decided — the panel's "last night" line.

        Ordered by ``started_at`` then ``id``, both descending: clock timestamps share a
        second easily (a refused fire starts and ends in one), and ``id`` breaks the tie in
        the only order that is also insertion order.
        """
        row = self._conn.execute(
            "SELECT id, started_at, finished_at, roots_walked, roots_refused, seen, unchanged, "
            "indexed, chunks, skipped, retired, failures, stopped, fatal, note "
            "FROM doc_runs ORDER BY started_at DESC, id DESC LIMIT 1"
        ).fetchone()
        if row is None:
            return None
        return DocRun(
            id=row[0],
            started_at=row[1],
            finished_at=row[2],
            roots_walked=row[3],
            roots_refused=row[4],
            seen=row[5],
            unchanged=row[6],
            indexed=row[7],
            chunks=row[8],
            skipped=row[9],
            retired=row[10],
            failures=row[11],
            stopped=bool(row[12]),
            fatal=row[13],
            note=row[14],
        )
