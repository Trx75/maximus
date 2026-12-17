"""The conversation queue's rows: what the person pressed, and what became of it (ADR-202).

One table, ``queue_jobs`` (migration v17), and — like the scheduled pair in ``jobs.py`` — this
module answers only "what is recorded". Whether a row may start is ``jobs/queue.py``'s
question; this answers what a row holds and what survives a restart.

The difference from ``job_runs`` that shapes every method here: a queue row is opened by a
person pressing "Send to jobs queue", and it outlives its turn. A ``job_runs`` row closes and
becomes history; a queue row keeps a ``conversation_id`` so the panel can hand the person to
the worker's whole exchange through the ordinary ``history.load`` path. That also means a row
changes status more than once (``queued → running → done``, or ``paused`` between), which is
why this table carries no append-only trigger — the status changes *are* the record.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass

from ..events import new_id, now_iso

#: Rows one surface carries, newest first. A queue someone cannot read at a glance is a queue
#: they stop trusting; past this the panel says so rather than going quiet.
QUEUE_LIMIT = 100

#: The status words, spelled once. ``queued`` means the engine may start it next; ``paused``
#: means it waited for a free worker and the engine will pull it back — the person's own
#: "if the max jobs is over, this job will be paused and automatically restarted when possible",
#: kept as two words in the row rather than inferred from the absence of a turn.
STATUSES = ("queued", "running", "paused", "done", "failed", "cancelled")


@dataclass(frozen=True)
class QueueJobRecord:
    """One row of ``queue_jobs``.

    ``conversation_id`` is ``None`` until a worker starts (the conversation is opened with the
    worker, not before it), and stays ``None`` if the person later deletes that conversation
    from the History panel — the v17 ``SET NULL`` law: the queue row's own sentence stands with
    its load path gone.
    """

    id: str
    prompt: str
    status: str
    conversation_id: str | None
    turn_id: str
    created_at: str
    started_at: str
    finished_at: str
    output: str
    error: str
    truncated: bool

    @property
    def open(self) -> bool:
        """Still in play — a worker could still run it, or is running it."""
        return self.status in ("queued", "running", "paused")


class QueueStore:
    """Reads and writes ``queue_jobs``. No scheduling decisions live here."""

    def __init__(self, conn: sqlite3.Connection, *, now: Callable[[], str] | None = None) -> None:
        self._conn = conn
        # A stamp parameter for the store-law reason every sibling module states: rows stamped
        # from the wall clock cannot be ordered by a test, and this table's whole panel is an
        # ordering.
        self._now = now or now_iso

    # ----------------------------------------------------------------------- writing

    def add(self, prompt: str, *, status: str = "queued") -> QueueJobRecord:
        """Open a row for one pressed prompt. The engine decides ``queued`` vs ``paused``."""
        if status not in STATUSES:  # pragma: no cover - a code bug, not user text
            raise ValueError(f"unknown queue status {status!r}")
        job_id = new_id("q")
        now = self._now()
        with self._conn:
            # The press order is stated as data, not inferred from a stamp or a random id — the
            # v10 law. The subquery reads the same connection's own table inside the transaction,
            # so two presses in one clock tick still land one apart.
            self._conn.execute(
                "INSERT INTO queue_jobs (id, prompt, status, created_at, seq)"
                " VALUES (?, ?, ?, ?, (SELECT COALESCE(MAX(seq), 0) + 1 FROM queue_jobs))",
                (job_id, prompt, status, now),
            )
        return self.get(job_id)  # type: ignore[return-value]

    def attach_turn(self, job_id: str, *, turn_id: str, conversation_id: str) -> bool:
        """Mark a row running and name the turn and the conversation it was filed into.

        The conversation exists before the turn is accepted (``create_quiet_conversation``), so
        both ids arrive together here — a row ``running`` without a conversation would be a
        panel row the click cannot serve, and refusing that shape is cheaper than healing it.
        """
        with self._conn:
            moved = self._conn.execute(
                "UPDATE queue_jobs SET status = 'running', turn_id = ?, conversation_id = ?,"
                " started_at = ? WHERE id = ? AND status IN ('queued', 'paused')",
                (turn_id, conversation_id, self._now(), job_id),
            ).rowcount
        return moved == 1

    def finish(
        self,
        job_id: str,
        *,
        status: str,
        output: str = "",
        error: str = "",
        truncated: bool = False,
    ) -> bool:
        """Close a running row. The ``WHERE status = 'running'`` guard is the jobs-store law
        restated: whoever reaches the row first writes its ending, and a second path is logged
        by its caller rather than rewriting history."""
        if status not in ("done", "failed", "cancelled"):  # pragma: no cover - a code bug
            raise ValueError(f"not a closing status: {status!r}")
        with self._conn:
            moved = self._conn.execute(
                "UPDATE queue_jobs SET status = ?, output = ?, error = ?, truncated = ?,"
                " finished_at = ? WHERE id = ? AND status = 'running'",
                (status, output, error, int(truncated), self._now(), job_id),
            ).rowcount
        return moved == 1

    def set_status(
        self, job_id: str, *, status: str, expect: tuple[str, ...], error: str = ""
    ) -> bool:
        """Move a row between the waiting words, guarded by the statuses it may move FROM.

        Pause (``queued → paused``), resume (``paused → queued``), cancel from either waiting
        word. The ``expect`` guard is why the engine can race itself — a row cancelled while a
        pump was about to start it must not be started — and lose.
        """
        if status not in STATUSES or status == "running":  # pragma: no cover - a code bug
            raise ValueError(f"not a waiting status: {status!r}")
        marks = ", ".join("?" for _ in expect)
        with self._conn:
            moved = self._conn.execute(
                f"UPDATE queue_jobs SET status = ?, error = ? WHERE id = ? AND status IN ({marks})",
                (status, error, job_id, *expect),
            ).rowcount
        return moved == 1

    def abandon_interrupted(self, *, reason: str) -> list[str]:
        """Re-open rows whose worker died with the process, as ``paused``.

        The mirror of ``JobStore.abandon_interrupted`` with a different promise: a scheduled
        occurrence that died is closed (the occurrence stays owed and the clock re-runs it), but
        a queue worker that died is *parked* — the person pressed it, and the engine's first
        pump of the next launch pulls it back like any other paused row. The row keeps a
        ``turn_id`` of a turn that no longer exists; ``reason`` is the sentence the panel shows
        so the stale id is never mistaken for live work.
        """
        rows = self._conn.execute(
            "SELECT id FROM queue_jobs WHERE status = 'running'"
        ).fetchall()
        ids = [row["id"] for row in rows]
        if ids:
            marks = ", ".join("?" for _ in ids)
            with self._conn:
                self._conn.execute(
                    f"UPDATE queue_jobs SET status = 'paused', error = ?, finished_at = ''"
                    f" WHERE id IN ({marks})",
                    (reason, *ids),
                )
        return ids

    def remove(self, job_id: str) -> bool:
        """Delete the row. Deleting its CONVERSATION is the engine's act (``delete_conversation``
        refuses the active conversation and cleans files — the store row alone would leave the
        exchange behind, which §6 forbids); this deletes only the queue's own record."""
        with self._conn:
            return (
                self._conn.execute("DELETE FROM queue_jobs WHERE id = ?", (job_id,)).rowcount == 1
            )

    # ------------------------------------------------------------------------ reading

    def get(self, job_id: str) -> QueueJobRecord | None:
        row = self._conn.execute(
            "SELECT * FROM queue_jobs WHERE id = ?", (job_id,)
        ).fetchone()
        return self._record(row) if row is not None else None

    def rows(self, *, limit: int = QUEUE_LIMIT) -> list[QueueJobRecord]:
        """Newest first, for the panel's paint."""
        rows = self._conn.execute(
            "SELECT * FROM queue_jobs ORDER BY created_at DESC, seq DESC LIMIT ?", (limit,)
        ).fetchall()
        return [self._record(row) for row in rows]

    def waiting(self) -> list[QueueJobRecord]:
        """Rows eligible to start, OLDEST first — the FIFO the pump walks."""
        rows = self._conn.execute(
            "SELECT * FROM queue_jobs WHERE status = 'queued' ORDER BY created_at ASC, seq ASC"
        ).fetchall()
        return [self._record(row) for row in rows]

    def paused(self) -> list[QueueJobRecord]:
        rows = self._conn.execute(
            "SELECT * FROM queue_jobs WHERE status = 'paused' ORDER BY created_at ASC, seq ASC"
        ).fetchall()
        return [self._record(row) for row in rows]

    def waiting_count(self) -> int:
        """Rows owed work — ``queued`` and ``paused`` — however many there are.

        The whole-queue count the chip and the panel's sentence need, kept apart from
        ``waiting()`` (the pump's oldest-first starting list): past ``QUEUE_LIMIT`` rows the
        painted list is a window, and a count taken from that window would change when the
        panel scrolls.
        """
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM queue_jobs WHERE status IN ('queued', 'paused')"
        ).fetchone()
        return int(row["n"])

    def running_count(self) -> int:
        row = self._conn.execute(
            "SELECT COUNT(*) AS n FROM queue_jobs WHERE status = 'running'"
        ).fetchone()
        return int(row["n"])

    def _record(self, row: sqlite3.Row) -> QueueJobRecord:
        return QueueJobRecord(
            id=row["id"],
            prompt=row["prompt"],
            status=row["status"],
            conversation_id=row["conversation_id"],
            turn_id=row["turn_id"],
            created_at=row["created_at"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            output=row["output"],
            error=row["error"],
            truncated=bool(row["truncated"]),
        )
