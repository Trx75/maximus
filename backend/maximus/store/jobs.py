"""Scheduled jobs and their run log.

Two tables, and the split is the point (see ``migrations.py`` M9): ``jobs`` is what the
person asked for and may edit at any moment, ``job_runs`` is what actually happened. A
"last run" column on the job row would let an edit to the schedule rewrite its own history,
and the question this feature exists to answer — *when did it run, and did anything break* —
would then be answerable only about the schedule as it is now.

Nothing here decides whether a job may run. That is ``jobs/scheduler.py``, which asks about
the clock, the idle gate and the one inference slot; this module answers "what is recorded"
and "what did it cost".
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime

from ..clock import AppClock
from ..events import (
    JobDefinition,
    JobFrequency,
    JobRun,
    JobRunStatus,
    JobSurface,
    new_id,
    now_iso,
)
from ..jobs.recurrence import next_occurrence, parse_clock

#: Runs the panel lists. Older ones stay in the table and in the log file; this is the
#: window the UI paints, and ``truncated`` says when it is not the whole story.
RUN_LIMIT = 40
#: Jobs one surface carries. A person with more than this has a different problem than a
#: panel that needs pagination.
JOB_LIMIT = 100

@dataclass(frozen=True)
class Job:
    """One row of ``jobs``, as stored.

    ``start_at`` is the stored local wall-clock string; ``start`` is the parsed form, and
    ``None`` there means the row holds something this build cannot read. The scheduler
    reports that on the panel instead of treating the job as one with no runs scheduled —
    "this job is broken, here is the value" is a sentence the person can act on.
    """

    id: str
    name: str
    base_prompt: str
    recurring_prompt: str
    start_at: str
    frequency: str
    #: How many of ``frequency`` sit between two occurrences. 1 is what every row written before
    #: the column existed means, which is why the migration backfills it rather than guessing.
    every: int
    enabled: bool
    created_at: str
    updated_at: str

    @property
    def start(self) -> datetime | None:
        return parse_clock(self.start_at)

    def prompt_for(self, run_index: int) -> str:
        """Which prompt the ``run_index``-th run sends (0-based).

        The brief's rule, in one place so the scheduler, the run row and the panel cannot
        each have their own opinion of it: the base prompt runs first, the recurring one
        afterwards, and a job with no recurring prompt runs the base one forever.
        """
        if run_index == 0 or not self.recurring_prompt:
            return self.base_prompt
        return self.recurring_prompt

    def next_run(self, now: datetime) -> datetime | None:
        start = self.start
        if start is None or not self.enabled:
            return None
        return next_occurrence(start, self.frequency, now, self.every)


@dataclass(frozen=True)
class JobRunRecord:
    """One row of ``job_runs``."""

    id: str
    job_id: str
    job_name: str
    started_at: str
    status: str
    requested_by: str
    prompt: str
    scheduled_for: str
    finished_at: str | None
    output: str
    error: str
    turn_id: str | None
    model: str
    note: str
    truncated: bool


class JobStore:
    """Reads and writes the job definitions and the run log."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        *,
        now: Callable[[], str] | None = None,
        clock: AppClock | None = None,
    ) -> None:
        self._conn = conn
        # The clock that decides what a stored wall-clock anchor *means*. A job row holds
        # `2026-11-02T09:00` with no offset — that is what a date control writes — and the instant
        # the panel reports for it is decided by whichever zone this process reads. Held as the
        # object rather than as a snapshot because `settings.py` mutates it in place: a live patch
        # to `[clock]` reaches the next surface without a setter here. The default is the machine's
        # own clock, and it produces byte for byte what `recurrence.to_utc` produced before ADR-136
        # moved that conversion here.
        self._clock = clock or AppClock()
        # The clock that stamps a row. A parameter for the same reason :meth:`surface` takes
        # ``now``: every interesting question about a schedule has a date in it — "did the run
        # start after the occurrence it covers" is answered by comparing two of these strings —
        # and a store that stamps them from the wall clock cannot be asked that question by a
        # test. Production passes nothing and gets ``now_iso``.
        self._now = now or now_iso

    # --------------------------------------------------------------------- definitions

    def create_job(
        self,
        *,
        name: str,
        base_prompt: str,
        recurring_prompt: str,
        start_at: str,
        frequency: JobFrequency,
        every: int = 1,
    ) -> Job:
        job_id = new_id("job")
        now = self._now()
        self._conn.execute(
            "INSERT INTO jobs (id, name, base_prompt, recurring_prompt, start_at, frequency,"
            " every, enabled, created_at, updated_at) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
            (
                job_id,
                name.strip(),
                base_prompt,
                recurring_prompt,
                start_at,
                frequency,
                every,
                now,
                now,
            ),
        )
        job = self.get_job(job_id)
        assert job is not None  # just inserted, in the same connection
        return job

    def update_job(self, job_id: str, **changes: object) -> Job | None:
        """Apply the fields that were given. Returns the job as it now is, or ``None``.

        Only the definition moves; the run log is untouched. A run that happened under the
        old prompt stays on the record with the prompt it used, which is the reason the run
        row carries its own ``prompt`` column.

        A count below one is not filtered out here and is not clamped — it reaches the column's
        ``CHECK (every >= 1)`` and raises. The wire refuses it first (``JobUpdateCommand``);
        this is the second line, and silently turning 0 into 1 would make a caller's bug look
        like a schedule.
        """
        allowed = {
            "name",
            "base_prompt",
            "recurring_prompt",
            "start_at",
            "frequency",
            "every",
            "enabled",
        }
        fields = {
            key: value
            for key, value in changes.items()
            if key in allowed and value is not None
        }
        if not fields:
            return self.get_job(job_id)
        if "name" in fields:
            fields["name"] = str(fields["name"]).strip()
        if "enabled" in fields:
            fields["enabled"] = 1 if fields["enabled"] else 0
        assignments = ", ".join(f"{key} = ?" for key in fields)
        cursor = self._conn.execute(
            f"UPDATE jobs SET {assignments}, updated_at = ? WHERE id = ?",
            (*fields.values(), self._now(), job_id),
        )
        if cursor.rowcount == 0:
            return None
        return self.get_job(job_id)

    def delete_job(self, job_id: str) -> bool:
        """Remove a job and, by cascade, its run log. False if there was no such job."""
        cursor = self._conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))
        return cursor.rowcount > 0

    def get_job(self, job_id: str) -> Job | None:
        row = self._conn.execute(
            "SELECT id, name, base_prompt, recurring_prompt, start_at, frequency, every,"
            " enabled, created_at, updated_at FROM jobs WHERE id = ?",
            (job_id,),
        ).fetchone()
        return _job(row) if row is not None else None

    def jobs(self, *, only_enabled: bool = False, limit: int = JOB_LIMIT) -> list[Job]:
        where = "WHERE enabled = 1" if only_enabled else ""
        rows = self._conn.execute(
            "SELECT id, name, base_prompt, recurring_prompt, start_at, frequency, every,"
            f" enabled, created_at, updated_at FROM jobs {where} ORDER BY created_at ASC, id ASC"
            " LIMIT ?",
            (limit,),
        ).fetchall()
        return [_job(row) for row in rows]

    def run_count(self, job_id: str) -> int:
        return int(
            self._conn.execute(
                "SELECT COUNT(*) FROM job_runs WHERE job_id = ?", (job_id,)
            ).fetchone()[0]
        )

    def sent_run_count(self, job_id: str) -> int:
        """How many of this job's runs reached the prompt — the index ``Job.prompt_for`` needs.

        ``run_count`` counts every row, and a ``skipped`` row is a run that never sent anything:
        the slot was taken, or the assistant stayed busy past the wait, and the occurrence was
        let go with a row saying so. Counting that row as a run consumed the base prompt's
        first slot, so a job whose first occurrence was skipped started its real life on the
        recurring prompt and never ran the base one at all — the brief's "base prompt runs
        first" silently became "base prompt runs first *unless the clock was busy*".

        ``cancelled`` stays counted: that prompt was sent and answered partway, and the next
        run is its second, not its first.
        """
        return int(
            self._conn.execute(
                "SELECT COUNT(*) FROM job_runs WHERE job_id = ? AND status != 'skipped'",
                (job_id,),
            ).fetchone()[0]
        )

    def run_counts(self) -> dict[str, tuple[int, int]]:
        """Every job's ``(rows, sent)`` in one query, for the panel that lists them all.

        ``run_count`` per job is correct and quadratic: a surface with thirty jobs is thirty
        queries for the cheapest column on the row. The one grouped query answers the same
        question, and a job missing from it has zero runs rather than an unknown number — the
        ``job_runs`` rows are cascade-deleted with their job, so no count can outlive the row
        it counts.

        Both halves come back together because the panel needs both and they are the same scan.
        ``rows`` is the history a person reads ("this job has run four times, twice it did not
        run"); ``sent`` is the index ``Job.prompt_for`` takes, which is what makes the chip that
        says "next run sends the base prompt" agree with the prompt the next run actually sends.
        One number cannot do both jobs, and a frame that carries only one invites the panel to
        answer the second question with the first.
        """
        rows = self._conn.execute(
            "SELECT job_id, COUNT(*) AS n,"
            " SUM(CASE WHEN status <> 'skipped' THEN 1 ELSE 0 END) AS sent"
            " FROM job_runs GROUP BY job_id"
        )
        return {str(row["job_id"]): (int(row["n"]), int(row["sent"])) for row in rows}

    # ------------------------------------------------------------------------- runs

    def start_run(
        self,
        job: Job,
        *,
        prompt: str,
        scheduled_for: str = "",
        requested_by: str = "scheduler",
        note: str = "",
    ) -> str:
        """Open a run row before the turn starts.

        Opened first and filled in afterwards, rather than written at the end: a run that
        crashes the process has to leave a row saying it began, or the question "did the
        09:00 job run" has no answer at all. ``scheduled_for`` names the occurrence, which is
        also what makes a catch-up run distinguishable from one that fired on time.
        """
        run_id = new_id("run")
        # No `job_name` column, and no copy of the name in the row: the name is joined at read time
        # (see ``_RUN_SELECT``), so renaming a job relabels its history instead of forking it. The
        # part that must not move is the prompt this run sent, and that is its own column.
        self._conn.execute(
            "INSERT INTO job_runs (id, job_id, started_at, status, prompt,"
            " scheduled_for, requested_by, note) VALUES (?, ?, ?, 'running', ?, ?, ?, ?)",
            (
                run_id,
                job.id,
                self._now(),
                prompt,
                scheduled_for,
                requested_by,
                note,
            ),
        )
        return run_id

    def record_skipped(
        self,
        job: Job,
        *,
        prompt: str,
        scheduled_for: str = "",
        requested_by: str = "scheduler",
        note: str,
    ) -> str:
        """One closed row for an occurrence that never reached the model.

        A separate write rather than ``start_run`` followed by ``finish_run``: nothing began, and
        a row that was briefly ``running`` would claim a turn existed. This is the shape that
        answers "did the 09:00 run happen" with *no, and here is why* instead of with silence.
        """
        run_id = new_id("run")
        now = self._now()
        self._conn.execute(
            "INSERT INTO job_runs (id, job_id, started_at, finished_at, status, prompt,"
            " scheduled_for, requested_by, note) VALUES (?, ?, ?, ?, 'skipped', ?, ?, ?, ?)",
            (run_id, job.id, now, now, prompt, scheduled_for, requested_by, note),
        )
        return run_id

    def attach_turn(self, run_id: str, turn_id: str) -> None:
        """Record which turn this run is. Set as soon as the runtime accepts it, because a
        run nobody can name the turn of is a run nobody can stop."""
        self._conn.execute("UPDATE job_runs SET turn_id = ? WHERE id = ?", (turn_id, run_id))

    def finish_run(
        self,
        run_id: str,
        *,
        status: JobRunStatus,
        output: str = "",
        error: str = "",
        note: str = "",
        model: str = "",
        truncated: bool = False,
    ) -> bool:
        """Close a run that is still open. ``False`` means this row already had an ending.

        The row is written once, at the end, and the guard is what makes that a property of the
        store rather than of the call order: a second close would re-date a run that finished hours
        ago and could relabel a completed answer ``cancelled`` because a ceiling fired after the
        answer landed. Same rule as ``DreamStore.decide`` refusing to re-decide a decided proposal.
        """
        # ``object`` rather than ``str``: ``truncated`` is stored as a 0/1 column, and a dict
        # inferred from the first two entries would refuse it.
        fields: dict[str, object] = {"status": status, "finished_at": self._now()}
        if output:
            fields["output"] = output
        if error:
            fields["error"] = error
        if note:
            fields["note"] = note
        if model:
            fields["model"] = model
        if truncated:
            fields["truncated"] = 1
        assignments = ", ".join(f"{key} = ?" for key in fields)
        cursor = self._conn.execute(
            f"UPDATE job_runs SET {assignments} WHERE id = ? AND status = 'running'",
            (*fields.values(), run_id),
        )
        return cursor.rowcount > 0

    def get_run(self, run_id: str) -> JobRunRecord | None:
        row = self._conn.execute(_RUN_SELECT + " WHERE r.id = ?", (run_id,)).fetchone()
        return _run(row) if row is not None else None

    def running_run(self) -> JobRunRecord | None:
        row = self._conn.execute(_RUN_SELECT + " WHERE r.status = 'running'"
                                 " ORDER BY r.started_at DESC LIMIT 1").fetchone()
        return _run(row) if row is not None else None

    def recent_runs(
        self, limit: int = RUN_LIMIT, *, job_id: str | None = None
    ) -> list[JobRunRecord]:
        where = "WHERE r.job_id = ?" if job_id else ""
        params: tuple[object, ...] = (job_id, limit) if job_id else (limit,)
        rows = self._conn.execute(
            _RUN_SELECT + f" {where} ORDER BY r.started_at DESC LIMIT ?", params
        ).fetchall()
        return [_run(row) for row in rows]

    def last_run_start(self, job_id: str) -> str | None:
        """When this job last began a run, any status. ``None`` means it never has.

        The catch-up rule reads this: an occurrence is "missed" when the most recent one at
        or before now is later than the last run that started. A run that started and failed
        still counts as that occurrence's attempt — the reason is in the scheduler, and it is
        the same one dream mode carries: retrying a broken thing on every poll spends the
        machine's only inference slot on a provider that is not answering.
        """
        row = self._conn.execute(
            "SELECT MAX(started_at) FROM job_runs WHERE job_id = ?", (job_id,)
        ).fetchone()
        return str(row[0]) if row and row[0] else None

    def abandon_interrupted(self, *, reason: str) -> list[str]:
        """Close ``running`` rows no process is running any more. Returns their ids.

        Runs before anything reads ``running_run()``: a row left by a killed process would
        otherwise claim a run is in flight forever, and the panel would show a job nobody is
        running while refusing to start a new one.
        """
        rows = self._conn.execute(
            "SELECT id FROM job_runs WHERE status = 'running'"
        ).fetchall()
        ids = [str(row["id"]) for row in rows]
        for run_id in ids:
            self._conn.execute(
                "UPDATE job_runs SET status = 'cancelled', finished_at = ?, error = ?,"
                " note = note || CASE WHEN note = '' THEN '' ELSE ' ' END || ? WHERE id = ?",
                (self._now(), reason, reason, run_id),
            )
        return ids

    def counts(self) -> dict[str, int]:
        """The numbers the chip and the panel print, counted rather than remembered."""
        jobs = int(self._conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0])
        enabled = int(
            self._conn.execute("SELECT COUNT(*) FROM jobs WHERE enabled = 1").fetchone()[0]
        )
        runs = int(self._conn.execute("SELECT COUNT(*) FROM job_runs").fetchone()[0])
        failed = int(
            self._conn.execute(
                "SELECT COUNT(*) FROM job_runs WHERE status IN ('failed', 'skipped')"
            ).fetchone()[0]
        )
        return {"jobs": jobs, "enabled": enabled, "runs": runs, "failed": failed}

    # -------------------------------------------------------------------- the surface

    def surface(
        self,
        *,
        now: datetime,
        runs_limit: int = RUN_LIMIT,
        jobs_limit: int = JOB_LIMIT,
    ) -> JobSurface:
        """The panel's paint: every job, its next occurrence, and the recent runs.

        A snapshot rather than a delta, for the reason every other surface in this codebase
        is one. ``now`` is a parameter rather than a call to ``datetime.now`` because the
        next-run column is the part of this frame a test has to be able to pin: a surface
        whose schedule arithmetic depends on the wall clock is a surface nobody can assert on.
        """
        jobs = self.jobs(limit=jobs_limit)
        runs = self.recent_runs(runs_limit)
        counts = self.counts()
        run_totals = self.run_counts()
        # Compared against what the store holds, not against the page size. A full page is only
        # "there is more" when there is more: a store with exactly `runs_limit` runs has shown all
        # of them, and a panel that says otherwise has taught the person to discount the sentence —
        # which is the one thing it needs them to do when it is finally true.
        return JobSurface(
            jobs=tuple(
                _definition(job, now, run_totals.get(job.id, (0, 0)), self._clock)
                for job in jobs
            ),
            runs=tuple(_run_payload(record) for record in runs),
            counts=counts,
            truncated=counts["runs"] > len(runs) or counts["jobs"] > len(jobs),
        )


#: The one read shape for a run row. The job's name is *joined*, not copied into ``job_runs``:
#: renaming a job should relabel its history rather than fork it, and the run row already carries
#: the thing that must not change — the prompt it actually sent. The join cannot drop rows, because
#: ``job_runs.job_id`` is ``NOT NULL`` with ``ON DELETE CASCADE``, so a run row without a job is a
#: row this database cannot hold.
_RUN_SELECT = (
    "SELECT r.id, r.job_id, j.name AS job_name, r.started_at, r.status, r.requested_by,"
    " r.prompt, r.scheduled_for, r.finished_at, r.output, r.error, r.turn_id, r.model,"
    " r.note, r.truncated FROM job_runs r JOIN jobs j ON j.id = r.job_id"
)


def _job(row: sqlite3.Row) -> Job:
    return Job(
        id=str(row["id"]),
        name=str(row["name"]),
        base_prompt=str(row["base_prompt"]),
        recurring_prompt=str(row["recurring_prompt"] or ""),
        start_at=str(row["start_at"]),
        frequency=str(row["frequency"]),
        every=int(row["every"]),
        enabled=bool(row["enabled"]),
        created_at=str(row["created_at"]),
        updated_at=str(row["updated_at"]),
    )


def _run(row: sqlite3.Row) -> JobRunRecord:
    return JobRunRecord(
        id=str(row["id"]),
        job_id=str(row["job_id"]),
        job_name=str(row["job_name"]),
        started_at=str(row["started_at"]),
        status=str(row["status"]),
        requested_by=str(row["requested_by"]),
        prompt=str(row["prompt"] or ""),
        scheduled_for=str(row["scheduled_for"] or ""),
        finished_at=row["finished_at"],
        output=str(row["output"] or ""),
        error=str(row["error"] or ""),
        turn_id=row["turn_id"],
        model=str(row["model"] or ""),
        note=str(row["note"] or ""),
        truncated=bool(row["truncated"]),
    )


def _definition(
    job: Job, now: datetime, totals: tuple[int, int], clock: AppClock
) -> JobDefinition:
    upcoming = job.next_run(now)
    return JobDefinition(
        id=job.id,
        name=job.name,
        base_prompt=job.base_prompt,
        recurring_prompt=job.recurring_prompt,
        frequency=job.frequency,  # type: ignore[arg-type]
        every=job.every,
        start_at=job.start_at,
        enabled=job.enabled,
        created_at=job.created_at,
        updated_at=job.updated_at,
        next_run_at=clock.to_utc(upcoming) if upcoming is not None else None,
        runs_so_far=totals[0],
        sent_runs=totals[1],
    )


def _run_payload(record: JobRunRecord) -> JobRun:
    return JobRun(
        id=record.id,
        job_id=record.job_id,
        job_name=record.job_name,
        started_at=record.started_at,
        status=record.status,  # type: ignore[arg-type]
        requested_by=record.requested_by,  # type: ignore[arg-type]
        prompt=record.prompt,
        finished_at=record.finished_at,
        output=record.output,
        error=record.error,
        scheduled_for=record.scheduled_for,
        turn_id=record.turn_id,
        model=record.model,
        note=record.note,
        truncated=record.truncated,
    )


__all__ = ["JOB_LIMIT", "RUN_LIMIT", "Job", "JobRunRecord", "JobStore"]
