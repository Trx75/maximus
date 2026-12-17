"""Dream mode's bookkeeping: runs, the episodes they read, and what they proposed.

Three tables and no fourth. A memory that dream decided to keep is a row in ``facts`` with
``origin = 'dream'``, written through the same contradiction rule as every other memory —
there is deliberately no separate store of "consolidated memories", because a second place to
keep memories is a second place for the truth to disagree with itself. What lives here is the
record around one run: how far it got, what it read, what it wanted to remember, and who
decided.

The job row is the resume point. ``stage`` and ``checkpoint`` are written at a *stage
boundary* and never inside one, so a job that was cancelled, crashed or lost with the process
restarts at the next unfinished stage rather than redoing finished work — and rather than
proposing the same thing twice.
"""

from __future__ import annotations

import contextlib
import json
import sqlite3
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast

from ..events import (
    DreamJobStatus,
    DreamJobSummary,
    DreamProposal,
    DreamSurface,
    MemoryKind,
    ProposalStage,
    ProposalStatus,
    new_id,
    now_iso,
)
from .db import unit as shared_unit
from .memory import normalise

#: How many rows one journal paint carries. The journal is a browsing surface, not an export.
JOURNAL_LIMIT = 20
PROPOSAL_LIMIT = 50

#: The proposal rows a journal paint carries.
#:
#: ``pending`` is obvious. ``duplicate`` and ``conflict`` are here because the pipeline parked
#: them *instead of* asking, and a journal that reported "3 parked as a conflict" in its counts
#: while showing no row for any of them would be a number with nothing behind it — the note
#: saying what each collided with is the part a person needs to read. ``accepted`` and
#: ``rejected`` stay out: they are settled history, and their totals are in ``counts()``.
OPEN_STATUSES: tuple[ProposalStatus, ...] = ("pending", "duplicate", "conflict")


@dataclass(frozen=True)
class Episode:
    """One stretch of conversation the pipeline is allowed to consolidate.

    ``first_message_id`` / ``last_message_id`` are the range it covers, and they are what make
    a re-run idempotent: the episode's id is derived from that range, so sweeping the same
    week twice produces one row rather than two copies of last week.
    """

    id: str
    conversation_id: str
    started_at: str
    ended_at: str | None
    summary: str
    salience: float
    first_message_id: int
    last_message_id: int
    consolidated_at: str | None


@dataclass(frozen=True)
class DreamJob:
    id: str
    started_at: str
    status: DreamJobStatus
    dry_run: bool
    stage: str
    finished_at: str | None = None
    error: str = ""
    model: str = ""
    tokens_used: int = 0
    calls_used: int = 0
    cancel_reason: str = ""
    requested_by: str = "scheduler"
    #: Why this job ran, in one sentence, when ``requested_by`` alone would mislead — the
    #: catch-up run after a night the machine was off is the clock's job, and late.
    note: str = ""
    checkpoint: Mapping[str, Any] | None = None
    report: Mapping[str, Any] | None = None


@dataclass(frozen=True)
class Proposal:
    id: str
    job_id: str
    kind: MemoryKind
    value: str
    status: ProposalStatus
    created_at: str
    #: Which pipeline stage wrote this row, and therefore whether an empty ``evidence`` is a
    #: fact about the row or a hole in it (ADR-126). ``extract`` candidates always cite a
    #: message; ``summarise`` candidates restate held memories and cite nothing.
    stage: ProposalStage = "extract"
    subject: str = ""
    predicate: str = ""
    confidence: float = 0.5
    rationale: str = ""
    evidence: tuple[int, ...] = ()
    note: str = ""
    decided_at: str | None = None
    decided_by: str | None = None
    fact_id: str | None = None


@dataclass(frozen=True)
class MessageRow:
    """A conversation row as the sweep reads it — the raw record, not an interpretation."""

    id: int
    conversation_id: str
    turn_id: str | None
    role: str
    content: str
    state: str
    created_at: str


class DreamStore:
    """Jobs, episodes and proposals over the one connection Maximus already holds."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    def unit(self) -> contextlib.AbstractContextManager[None]:
        """A frame in which a write spanning two stores lands as one.

        Accepting a proposal writes a ``facts`` row and the ``dream_proposals`` decision that
        cites it. Both stores sit on one connection, so the frame is the same one
        ``MemoryStore.remember`` joins: either both rows are there afterwards or neither is,
        and a journal row cannot outlive the memory it was supposed to point at.
        """
        return shared_unit(self._conn)

    # ------------------------------------------------------------------------ jobs

    def new_job(self, *, dry_run: bool, requested_by: str = "scheduler") -> str:
        job_id = new_id("dream")
        self._conn.execute(
            "INSERT INTO dream_jobs (id, started_at, status, dry_run, requested_by)"
            " VALUES (?, ?, 'running', ?, ?)",
            (job_id, now_iso(), 1 if dry_run else 0, requested_by),
        )
        return job_id

    def set_stage(
        self, job_id: str, stage: str, checkpoint: Mapping[str, Any] | None = None
    ) -> None:
        """Record that ``stage`` finished, and the cursor the next run continues from."""
        self._conn.execute(
            "UPDATE dream_jobs SET stage = ?, checkpoint = ? WHERE id = ?",
            (stage, json.dumps(checkpoint or {}, ensure_ascii=False), job_id),
        )

    def set_model(self, job_id: str, model: str) -> None:
        self._conn.execute("UPDATE dream_jobs SET model = ? WHERE id = ?", (model, job_id))

    def add_usage(self, job_id: str, *, tokens: int, calls: int = 1) -> None:
        self._conn.execute(
            "UPDATE dream_jobs SET tokens_used = tokens_used + ?, calls_used = calls_used + ?"
            " WHERE id = ?",
            (max(0, tokens), max(0, calls), job_id),
        )

    def finish_job(
        self,
        job_id: str,
        *,
        status: DreamJobStatus,
        error: str = "",
        cancel_reason: str = "",
        report: Mapping[str, Any] | None = None,
    ) -> bool:
        """Close a job row that is still open, and say whether this call is the one that did.

        The ``status = 'running'`` in the ``WHERE`` is the rule, not an optimisation. Two places
        can end one job inside one process — the pipeline when its stages stop, the scheduler
        when a whole-job ceiling cuts the task short — and a second close rewriting the first
        would replace a recorded reason with a vaguer one. The same guard ``JobStore.finish_run``
        carries for the same reason.
        """
        cursor = self._conn.execute(
            "UPDATE dream_jobs SET status = ?, finished_at = ?, error = ?, cancel_reason = ?,"
            " report = ? WHERE id = ? AND status = 'running'",
            (
                status,
                now_iso(),
                error,
                cancel_reason,
                json.dumps(report or {}, ensure_ascii=False),
                job_id,
            ),
        )
        return cursor.rowcount > 0

    def set_note(self, job_id: str, note: str) -> None:
        """Say why this job ran, when ``requested_by`` would not make it clear.

        Written by the scheduler rather than the pipeline, because "the 03:30 run did not
        happen and this is it" is a fact about the clock and the machine, and the pipeline does
        not know either.
        """
        self._conn.execute("UPDATE dream_jobs SET note = ? WHERE id = ?", (note, job_id))

    def last_scheduled_start(self) -> str | None:
        """When the most recent clock-driven job started, or ``None`` if there never was one.

        This is the column the catch-up question is asked with: "has the 03:30 run happened
        since 03:30?" A run that started and failed still counts, because the sweep is
        incremental — the next run reads from where this one stopped rather than from the
        beginning, so a failed night costs a delay and not the backlog.
        """
        row = self._conn.execute(
            "SELECT MAX(started_at) FROM dream_jobs WHERE requested_by = 'scheduler'"
        ).fetchone()
        return str(row[0]) if row and row[0] is not None else None

    def get_job(self, job_id: str) -> DreamJob | None:
        row = self._conn.execute("SELECT * FROM dream_jobs WHERE id = ?", (job_id,)).fetchone()
        return _job(row) if row else None

    def running_job(self) -> DreamJob | None:
        """The job this process is running, if any. There is one at a time (ADR-001)."""
        row = self._conn.execute(
            "SELECT * FROM dream_jobs WHERE status = 'running' ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
        return _job(row) if row else None

    def recent_jobs(self, limit: int = JOURNAL_LIMIT) -> list[DreamJob]:
        rows = self._conn.execute(
            "SELECT * FROM dream_jobs ORDER BY started_at DESC LIMIT ?", (limit,)
        ).fetchall()
        return [_job(row) for row in rows]

    def abandon_interrupted(self, *, reason: str) -> list[str]:
        """Close job rows left ``running`` by a process that is no longer here.

        A row in that state after a restart is not a job in progress; it is a corpse. Leaving
        it means two things at once: the journal claims a run is happening that nobody is
        running, and ``running_job()`` refuses to start a new one because one appears to be
        open. Marking it ``failed`` with the reason is the honest answer, and its checkpoint
        stays, so the work resumes.
        """
        rows = self._conn.execute(
            "SELECT id FROM dream_jobs WHERE status = 'running'"
        ).fetchall()
        ids = [str(row["id"]) for row in rows]
        for job_id in ids:
            self.finish_job(job_id, status="failed", error=reason)
        return ids

    # ------------------------------------------------------------------- episodes

    def messages_after(self, after_id: int, *, limit: int) -> list[MessageRow]:
        """Conversation rows newer than ``after_id``, oldest first.

        ``state != 'complete'`` rows are included: a cancelled turn is still evidence that the
        user asked for something and did not get it, which is exactly the kind of thing a
        lesson is made of. It is labelled in what the pipeline is shown, never silently
        rewritten as an answer.
        """
        rows = self._conn.execute(
            "SELECT id, conversation_id, turn_id, role, content, state, created_at"
            " FROM messages WHERE id > ? ORDER BY id LIMIT ?",
            (after_id, limit),
        ).fetchall()
        return [
            MessageRow(
                id=int(row["id"]),
                conversation_id=str(row["conversation_id"]),
                turn_id=row["turn_id"],
                role=str(row["role"]),
                content=str(row["content"]),
                state=str(row["state"]),
                created_at=str(row["created_at"]),
            )
            for row in rows
        ]

    def messages_in_range(
        self, first_id: int, last_id: int, *, conversation_id: str = ""
    ) -> list[MessageRow]:
        """The rows one episode covers, in order.

        ``conversation_id`` is the filter that makes the range safe to read. An episode is cut
        from one conversation, but ``messages.id`` is one log of all of them, so the window an
        episode spans also holds whatever was being said somewhere else at the same moment.
        Handed to the model unfiltered, two exchanges read as one conversation, and an
        extraction prompt built that way invents an exchange that never happened.

        An empty ``conversation_id`` reads the whole window, which is what a caller looking at
        a range of ids rather than at one episode wants.
        """
        scope = " AND conversation_id = ?" if conversation_id else ""
        args: tuple[Any, ...] = (
            (first_id, last_id, conversation_id) if conversation_id else (first_id, last_id)
        )
        rows = self._conn.execute(
            "SELECT id, conversation_id, turn_id, role, content, state, created_at"
            f" FROM messages WHERE id >= ? AND id <= ?{scope} ORDER BY id",
            args,
        ).fetchall()
        return [
            MessageRow(
                id=int(row["id"]),
                conversation_id=str(row["conversation_id"]),
                turn_id=row["turn_id"],
                role=str(row["role"]),
                content=str(row["content"]),
                state=str(row["state"]),
                created_at=str(row["created_at"]),
            )
            for row in rows
        ]

    def latest_message_id(self) -> int:
        row = self._conn.execute("SELECT MAX(id) FROM messages").fetchone()
        return int(row[0]) if row and row[0] is not None else 0

    def has_message(self, message_id: int) -> bool:
        """Whether a record a proposal cites is still in the database.

        Asked when a proposal is accepted, which can be days after the run that made it.
        ``facts.source_message_id`` has a foreign key, so citing a row that is not here is an
        insert that fails — and a journal click that kills the socket is a worse answer than a
        memory written without a citation. Nothing in this build deletes records yet, so the
        reachable case is a journal row whose evidence no longer resolves; the check is what
        keeps a future delete path from turning into a crash.
        """
        row = self._conn.execute("SELECT 1 FROM messages WHERE id = ?", (message_id,)).fetchone()
        return row is not None

    def latest_swept_message_id(self) -> int:
        """The newest message any episode already covers.

        The sweep starts here rather than at zero, which is what makes it incremental across
        *jobs*, not only within one: a completed job's episodes would otherwise be swept again
        the next night, and a pipeline that re-reads last week every night proposes last week's
        memories every night.
        """
        row = self._conn.execute("SELECT MAX(last_message_id) FROM episodes").fetchone()
        return int(row[0]) if row and row[0] is not None else 0

    def get_episode(self, episode_id: str) -> Episode | None:
        row = self._conn.execute("SELECT * FROM episodes WHERE id = ?", (episode_id,)).fetchone()
        return _episode(row) if row else None

    def add_episode(
        self,
        *,
        job_id: str,
        conversation_id: str,
        started_at: str,
        ended_at: str,
        first_message_id: int,
        last_message_id: int,
        salience: float = 0.5,
        summary: str = "",
    ) -> str | None:
        """Record one episode. Returns its id, or ``None`` when that range was already swept.

        The id is derived from the message range rather than random, which is what makes the
        sweep idempotent: a job cancelled halfway and resumed the next night does not read
        the same week twice, and a user who runs the dry-run report three times gets the same
        ``episodes`` count three times.
        """
        episode_id = f"ep_{first_message_id}_{last_message_id}"
        cursor = self._conn.execute(
            "INSERT OR IGNORE INTO episodes"
            " (id, conversation_id, started_at, ended_at, summary, salience, created_at,"
            "  first_message_id, last_message_id, job_id)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                episode_id,
                conversation_id,
                started_at,
                ended_at,
                summary,
                max(0.0, min(1.0, salience)),
                now_iso(),
                first_message_id,
                last_message_id,
                job_id,
            ),
        )
        return episode_id if cursor.rowcount else None

    def episodes(self, *, limit: int, only_unconsolidated: bool = True) -> list[Episode]:
        where = "WHERE consolidated_at IS NULL " if only_unconsolidated else ""
        rows = self._conn.execute(
            f"SELECT * FROM episodes {where} ORDER BY started_at LIMIT ?", (limit,)
        ).fetchall()
        return [_episode(row) for row in rows]

    def episode_count(self, *, only_unconsolidated: bool = True) -> int:
        where = "WHERE consolidated_at IS NULL" if only_unconsolidated else ""
        row = self._conn.execute(f"SELECT COUNT(*) FROM episodes {where}").fetchone()
        return int(row[0])

    def mark_consolidated(self, ids: Sequence[str], *, at: str | None = None) -> int:
        if not ids:
            return 0
        stamp = at or now_iso()
        placeholders = ",".join("?" for _ in ids)
        cursor = self._conn.execute(
            f"UPDATE episodes SET consolidated_at = ? WHERE id IN ({placeholders})",
            (stamp, *ids),
        )
        return cursor.rowcount

    # ----------------------------------------------------------------- proposals

    def add_proposal(
        self,
        *,
        job_id: str,
        kind: MemoryKind,
        value: str,
        subject: str = "",
        predicate: str = "",
        confidence: float = 0.5,
        rationale: str = "",
        evidence: Sequence[int] = (),
        status: ProposalStatus = "pending",
        note: str = "",
        stage: ProposalStage = "extract",
    ) -> Proposal | None:
        """Stage one candidate. Returns ``None`` when the journal already answers it.

        The dedupe key is ``_dedupe_key`` of the value, not the raw one: "Prefers terse
        answers" and "prefers terse answers." are one proposal, and two nights of the same run
        producing the same candidate would otherwise fill the journal with copies of a
        decision the user has not made yet. A decision they *have* made — refused — counts for
        the same purpose; see ``held_value_status``.

        ``stage`` defaults to ``extract`` because that is what every row written before this
        column existed actually was, and a test fixture that does not name a stage is asking
        for that reading rather than for a third one.
        """
        if not value.strip():
            return None
        if self.held_value_status(value) is not None:
            return None
        proposal_id = new_id("prop")
        self._conn.execute(
            "INSERT INTO dream_proposals"
            " (id, job_id, kind, value, subject, predicate, confidence, rationale, evidence,"
            "  status, note, created_at, stage)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                proposal_id,
                job_id,
                kind,
                value.strip(),
                subject,
                predicate,
                max(0.0, min(1.0, confidence)),
                rationale,
                ",".join(str(message_id) for message_id in evidence),
                status,
                note,
                now_iso(),
                stage,
            ),
        )
        return self.get_proposal(proposal_id)

    def held_value_status(self, value: str) -> ProposalStatus | None:
        """The status of a journal row that already carries this value, if one exists.

        ``pending``, ``conflict`` and ``duplicate`` are still waiting, and staging one again is
        the copy ``add_proposal`` exists to prevent. ``rejected`` is the case that used to slip
        through: a refused value never became a fact, so the memory-side dedupe cannot see it,
        and a model that reaches for the same sentence every night re-asked a question the
        person had already answered — every night, forever. A refusal is a decision, and a
        journal that asks again tomorrow is a journal that did not record the answer.

        ``accepted`` is deliberately not a collision: that value became a memory, and the memory
        store is where it is held from then on. If the person later forgets it, the dream is
        allowed to notice it again.
        """
        needle = _dedupe_key(value)
        if not needle:
            return None
        found = {
            str(row["status"])
            for row in self._conn.execute(
                "SELECT value, status FROM dream_proposals WHERE status != 'accepted'"
            ).fetchall()
            if _dedupe_key(str(row["value"])) == needle
        }
        # Refusal first: a value that was refused once and is also still waiting somewhere is
        # worth explaining as a refusal, which is the part the person would not guess.
        for status in ("rejected", "conflict", "duplicate", "pending"):
            if status in found:
                return cast(ProposalStatus, status)
        return None

    def get_proposal(self, proposal_id: str) -> Proposal | None:
        row = self._conn.execute(
            "SELECT * FROM dream_proposals WHERE id = ?", (proposal_id,)
        ).fetchone()
        return _proposal(row) if row else None

    def proposals(
        self,
        *,
        status: ProposalStatus | None = None,
        statuses: Sequence[ProposalStatus] | None = None,
        limit: int = PROPOSAL_LIMIT,
    ) -> list[Proposal]:
        clauses: list[str] = []
        args: list[Any] = []
        if status is not None:
            clauses.append("status = ?")
            args.append(status)
        if statuses:
            # Placeholders from the count of names, values bound as parameters: the status set
            # is a fixed vocabulary, and it stays that way in the SQL.
            clauses.append(f"status IN ({', '.join('?' for _ in statuses)})")
            args.extend(statuses)
        where = f"WHERE {' AND '.join(clauses)} " if clauses else ""
        args.append(limit)
        rows = self._conn.execute(
            f"SELECT * FROM dream_proposals {where}ORDER BY created_at DESC LIMIT ?",
            tuple(args),
        ).fetchall()
        return [_proposal(row) for row in rows]

    def decide(
        self,
        proposal_id: str,
        *,
        status: ProposalStatus,
        actor: str,
        note: str = "",
        fact_id: str | None = None,
    ) -> Proposal | None:
        """Record a decision about one proposal.

        No decision is recorded for a proposal that already has one: a second click must not
        rewrite ``decided_at`` and make the journal claim the user changed their mind about
        something they only accepted once.

        The set a decision can be taken *from* is ``OPEN_STATUSES``, spelled out of that constant
        rather than written as a literal, so the statement and the module's own name for "a row a
        person can still act on" cannot drift apart. It used to be ``pending`` alone, which made a
        row the pipeline parked as ``duplicate`` or ``conflict`` undecidable forever: it stayed in
        every open count, and the only way to stop it counting was to delete a journal row. A
        parked row can now be closed by a decision — what that decision is *allowed to do* is the
        handler's question, not this one (``server/app.py::_decide_proposal`` refuses to write a
        memory over a parked row, and says why).

        The guard is in the ``UPDATE``, not in a read before it. A read-then-write pair is two
        statements, and anything that runs between them — a handler moved onto a thread, a second
        process on the same file — can move the row out of ``pending`` first, and then both
        callers write and both report success. Making the check part of the statement means
        exactly one caller is told it moved the row, which is what the paragraph above promises.
        """
        placeholders = ", ".join("?" for _ in OPEN_STATUSES)
        cursor = self._conn.execute(
            f"UPDATE dream_proposals SET status = ?, decided_at = ?, decided_by = ?, note = ?,"
            f" fact_id = ? WHERE id = ? AND status IN ({placeholders})",
            (status, now_iso(), actor, note, fact_id, proposal_id, *OPEN_STATUSES),
        )
        if cursor.rowcount == 0:
            return None
        return self.get_proposal(proposal_id)

    def counts(self) -> dict[str, int]:
        rows = self._conn.execute(
            "SELECT status, COUNT(*) AS n FROM dream_proposals GROUP BY status"
        ).fetchall()
        out = {f"proposal_{row['status']}": int(row["n"]) for row in rows}
        out["episodes_unconsolidated"] = self.episode_count()
        out["jobs"] = int(
            self._conn.execute("SELECT COUNT(*) FROM dream_jobs").fetchone()[0]
        )
        return out

    # --------------------------------------------------------------------- surface

    def surface(
        self,
        *,
        jobs_limit: int = JOURNAL_LIMIT,
        proposals_limit: int = PROPOSAL_LIMIT,
    ) -> DreamSurface:
        """The journal's paint: recent runs and open proposals.

        A snapshot, never a delta — the same rule as ``memory.state``, and enforced by the bus
        refusing to buffer either type. A window that connected mid-run gets the truth in one
        frame instead of a stage list that started before it arrived.
        """
        jobs = self.recent_jobs(jobs_limit)
        open_proposals = self.proposals(statuses=OPEN_STATUSES, limit=proposals_limit)
        counts = self.counts()
        # Counted against what the journal holds rather than against the page size, for the reason
        # ``JobStore.surface`` gives: a full page of a store that holds exactly a page is a complete
        # answer, and "older runs are not shown" about a complete answer is a sentence that stops
        # being read the first time it is wrong.
        held_proposals = sum(counts.get(f"proposal_{status}", 0) for status in OPEN_STATUSES)
        return DreamSurface(
            jobs=tuple(_job_summary(job) for job in jobs),
            proposals=tuple(_proposal_payload(p) for p in open_proposals),
            counts=counts,
            truncated=counts["jobs"] > len(jobs) or held_proposals > len(open_proposals),
        )


def _job(row: sqlite3.Row) -> DreamJob:
    checkpoint = _load(row["checkpoint"])
    report = _load(row["report"])
    return DreamJob(
        id=str(row["id"]),
        started_at=str(row["started_at"]),
        status=str(row["status"]),  # type: ignore[arg-type]
        dry_run=bool(row["dry_run"]),
        stage=str(row["stage"]),
        finished_at=row["finished_at"],
        error=str(row["error"] or ""),
        model=str(row["model"] or ""),
        tokens_used=int(row["tokens_used"] or 0),
        calls_used=int(row["calls_used"] or 0),
        cancel_reason=str(row["cancel_reason"] or ""),
        requested_by=str(row["requested_by"]),
        note=str(row["note"] or ""),
        checkpoint=checkpoint,
        report=report,
    )


def _episode(row: sqlite3.Row) -> Episode:
    return Episode(
        id=str(row["id"]),
        conversation_id=str(row["conversation_id"]),
        started_at=str(row["started_at"]),
        ended_at=row["ended_at"],
        summary=str(row["summary"] or ""),
        salience=float(row["salience"]),
        first_message_id=int(row["first_message_id"] or 0),
        last_message_id=int(row["last_message_id"] or 0),
        consolidated_at=row["consolidated_at"],
    )


def _proposal(row: sqlite3.Row) -> Proposal:
    raw_evidence = str(row["evidence"] or "")
    evidence = tuple(
        int(part) for part in raw_evidence.split(",") if part.strip().lstrip("-").isdigit()
    )
    return Proposal(
        id=str(row["id"]),
        job_id=str(row["job_id"]),
        kind=str(row["kind"]),  # type: ignore[arg-type]
        value=str(row["value"]),
        status=str(row["status"]),  # type: ignore[arg-type]
        created_at=str(row["created_at"]),
        stage=str(row["stage"] or "extract"),  # type: ignore[arg-type]
        subject=str(row["subject"] or ""),
        predicate=str(row["predicate"] or ""),
        confidence=float(row["confidence"]),
        rationale=str(row["rationale"] or ""),
        evidence=evidence,
        note=str(row["note"] or ""),
        decided_at=row["decided_at"],
        decided_by=row["decided_by"],
        fact_id=row["fact_id"],
    )


def _job_summary(job: DreamJob) -> DreamJobSummary:
    # The three counts come out of the report the run wrote for itself rather than being
    # denormalised into columns: the report is already the authoritative record of one job, and
    # a second copy of its numbers is a second place to be wrong. A row whose report predates a
    # field, or never reached the stage that fills it in, reads as 0 — and the row also carries
    # the stage it stopped at, which is what tells the two apart.
    report = job.report or {}
    return DreamJobSummary(
        id=job.id,
        started_at=job.started_at,
        status=job.status,
        dry_run=job.dry_run,
        stage=job.stage,
        finished_at=job.finished_at,
        error=job.error,
        model=job.model,
        tokens_used=job.tokens_used,
        calls_used=job.calls_used,
        cancel_reason=job.cancel_reason,
        requested_by=job.requested_by,  # type: ignore[arg-type]
        note=job.note,
        episodes=_count(report.get("episodes")),
        candidates=_count(report.get("candidates")),
        committed=_count(report.get("committed")),
    )


def _count(value: Any) -> int:
    """A number out of a stored report, or 0 when that report does not carry one."""
    return int(value) if isinstance(value, int) else 0


def _proposal_payload(proposal: Proposal) -> DreamProposal:
    return DreamProposal(
        id=proposal.id,
        job_id=proposal.job_id,
        kind=proposal.kind,
        value=proposal.value,
        status=proposal.status,
        created_at=proposal.created_at,
        stage=proposal.stage,
        subject=proposal.subject,
        predicate=proposal.predicate,
        confidence=proposal.confidence,
        rationale=proposal.rationale,
        evidence=proposal.evidence,
        note=proposal.note,
        decided_at=proposal.decided_at,
        decided_by=proposal.decided_by,  # type: ignore[arg-type]
        fact_id=proposal.fact_id,
    )


def _dedupe_key(value: str) -> str:
    """The comparison form of a candidate: ``normalise`` plus the trailing punctuation.

    One step wider than the contradiction rule's key on purpose. Two memories that differ by
    a full stop are one claim about the world, and the contradiction rule still has to treat
    them as one; two *proposals* that differ by a full stop are one decision the user has not
    made yet, and showing them twice is noise that teaches the user to stop reading the
    journal.
    """
    return normalise(value).strip(" \t.,;:!?-()[]{}\"'")


def _load(raw: str | None) -> dict[str, Any] | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError:
        # A checkpoint written by a version we do not understand is no checkpoint at all. The
        # honest answer is "start over", not "assume what the bytes meant".
        return None
    return parsed if isinstance(parsed, dict) else None
