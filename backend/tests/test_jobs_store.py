"""The two tables behind the Jobs panel, and the split between them (ADR-045).

``jobs`` is what the person asked for and may edit at any moment. ``job_runs`` is what actually
happened. Every test here is about keeping that split intact, because the question the feature
exists to answer — *when did it run, and did anything break* — has no answer if the two are
allowed to merge:

* **Renaming a job relabels its history; editing a prompt does not rewrite it.** The run row
  carries the prompt it sent, and the job's name is joined at read time rather than copied.
* **A run row exists before the answer does.** A run that crashes the process still has to leave a
  row saying it began, or "did the 09:00 job run" has no answer at all.
* **The counts are the tables' totals, not the rows the panel was given.** A log showing 40 of 600
  runs and reporting its own list length would be wrong twice over.

The store's clock is a parameter, so the stamps these tests assert on are the ones the test wrote.

The count (`every`) is pinned here as well as in ``test_jobs_recurrence.py``, and for a different
reason: in this file it is a column, and what the row says is what the clock honours. A count that
survives the write but not the read is a schedule that changed when the panel closed.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from maximus.clock import AppClock
from maximus.store.db import connect, migrate
from maximus.store.jobs import RUN_LIMIT, Job, JobStore
from maximus.store.migrations import MIGRATIONS


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[object]:
    connection = connect(tmp_path / "maximus.db")
    migrate(connection)
    yield connection
    connection.close()


class Stamps:
    """The clock the store stamps its rows with, moved by the test.

    Every interesting question about a schedule compares two of these strings — "did a run start
    after the occurrence it covers", "which of these two rows is newer" — and a store that stamps
    them from the wall clock cannot be asked any of them by a test.
    """

    def __init__(self, start: datetime) -> None:
        self._at = start

    def advance(self, seconds: float) -> None:
        self._at += timedelta(seconds=seconds)

    def iso(self) -> str:
        return self._at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@pytest.fixture
def stamps() -> Stamps:
    return Stamps(datetime(2026, 10, 17, 8, 0))


@pytest.fixture
def jobs(conn, stamps: Stamps) -> JobStore:
    return JobStore(conn, now=stamps.iso)


def make_job(store: JobStore, **overrides: object) -> Job:
    fields: dict[str, object] = {
        "name": "morning briefing",
        "base_prompt": "what changed since yesterday?",
        "recurring_prompt": "",
        "start_at": "2026-10-18T09:00",
        "frequency": "day",
    }
    fields.update(overrides)
    return store.create_job(**fields)  # type: ignore[arg-type]


# ---------------------------------------------------------------------------- the tables


def test_the_two_tables_arrive_in_one_migration(conn) -> None:
    names = {
        str(row["name"])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    }
    assert {"jobs", "job_runs"} <= names
    assert [step.name for step in MIGRATIONS].count("jobs") == 1


def test_the_run_log_cannot_outlive_the_job_it_belongs_to(conn, jobs: JobStore) -> None:
    job = make_job(jobs)
    run_id = jobs.start_run(job, prompt="what changed since yesterday?")
    jobs.finish_run(run_id, status="completed", output="a lot")
    assert jobs.delete_job(job.id) is True
    assert jobs.recent_runs() == []
    assert jobs.counts() == {"jobs": 0, "enabled": 0, "runs": 0, "failed": 0}


def test_deleting_a_job_that_is_not_there_says_so(jobs: JobStore) -> None:
    assert jobs.delete_job("job_nope") is False


# ------------------------------------------------------------------- the two prompts


def test_the_first_run_sends_the_base_prompt_and_the_second_the_recurring_one(
    jobs: JobStore,
) -> None:
    job = make_job(jobs, recurring_prompt="the usual, please")
    assert job.prompt_for(0) == "what changed since yesterday?"
    assert job.prompt_for(1) == "the usual, please"
    assert job.prompt_for(7) == "the usual, please"


def test_a_job_with_no_recurring_prompt_sends_the_base_prompt_every_time(jobs: JobStore) -> None:
    job = make_job(jobs)
    assert {job.prompt_for(index) for index in range(5)} == {"what changed since yesterday?"}


def test_an_empty_recurring_prompt_is_an_instruction_not_an_absence(jobs: JobStore) -> None:
    # `update_job` drops `None` — that is how a patch leaves a field alone — so clearing the
    # recurring prompt has to arrive as the empty string, and must not be dropped with it.
    job = make_job(jobs, recurring_prompt="the usual, please")
    updated = jobs.update_job(job.id, recurring_prompt="")
    assert updated is not None and updated.recurring_prompt == ""
    assert updated.prompt_for(3) == updated.base_prompt


def test_a_run_row_keeps_the_prompt_it_actually_sent(jobs: JobStore) -> None:
    job = make_job(jobs)
    first = jobs.start_run(job, prompt=job.prompt_for(0))
    jobs.finish_run(first, status="completed", output="yesterday")

    edited = jobs.update_job(job.id, base_prompt="what changed this week?")
    assert edited is not None
    kept = jobs.get_run(first)
    assert kept is not None
    assert kept.prompt == "what changed since yesterday?"
    assert jobs.recent_runs()[0].prompt == "what changed since yesterday?"


# --------------------------------------------------------------------------- editing


def test_an_edit_touches_only_the_fields_it_names(jobs: JobStore, stamps: Stamps) -> None:
    job = make_job(jobs)
    stamps.advance(60)
    edited = jobs.update_job(job.id, start_at="2026-10-18T21:30")
    assert edited is not None
    assert edited.start_at == "2026-10-18T21:30"
    # Untouched by the patch, and the reason the panel sends a patch rather than a rewrite: a stale
    # window must not be able to undo an edit a fresher one just made.
    assert edited.name == "morning briefing"
    assert edited.base_prompt == "what changed since yesterday?"
    assert edited.frequency == "day"
    assert edited.created_at == job.created_at
    assert edited.updated_at != job.created_at


def test_an_update_that_names_nothing_changes_nothing(jobs: JobStore) -> None:
    job = make_job(jobs)
    same = jobs.update_job(job.id)
    assert same is not None and same.updated_at == job.updated_at


def test_an_update_about_a_job_that_is_not_there_says_so(jobs: JobStore) -> None:
    assert jobs.update_job("job_nope", name="ghost") is None


def test_a_name_is_stored_trimmed(jobs: JobStore) -> None:
    job = make_job(jobs, name="  nightly digest  ")
    assert job.name == "nightly digest"
    edited = jobs.update_job(job.id, name="  weekly digest ")
    assert edited is not None and edited.name == "weekly digest"


def test_a_job_can_be_switched_off_and_on(jobs: JobStore) -> None:
    job = make_job(jobs)
    off = jobs.update_job(job.id, enabled=False)
    assert off is not None and off.enabled is False
    assert jobs.jobs(only_enabled=True) == []
    assert len(jobs.jobs()) == 1, "a switched-off job is still a job the panel has to show"
    on = jobs.update_job(job.id, enabled=True)
    assert on is not None and on.enabled is True


def test_a_job_written_before_the_count_existed_means_one_of_its_unit(jobs: JobStore) -> None:
    # The migration backfills 1 rather than guessing, and `create_job` defaults to the same thing,
    # so "no count written" and "a count of one" are the same schedule at every layer.
    job = make_job(jobs)
    assert job.every == 1
    assert job.next_run(datetime(2026, 10, 18, 9, 30)) == datetime(2026, 10, 19, 9, 0)


def test_a_count_is_stored_and_is_the_rule_the_next_run_column_uses(jobs: JobStore) -> None:
    # The row and the arithmetic have to agree, because the panel paints the column and the clock
    # sleeps to it. A job every 15 minutes from 09:07 runs at :07, :22, :37, :52 — the anchor's
    # minute, not the quarter hour.
    job = make_job(jobs, frequency="minute", start_at="2026-10-18T09:07", every=15)
    assert job.every == 15
    assert job.frequency == "minute"
    assert job.next_run(datetime(2026, 10, 18, 10, 3)) == datetime(2026, 10, 18, 10, 7)


def test_a_count_can_be_patched_without_touching_the_unit(jobs: JobStore) -> None:
    # The panel sends the count as its own field, so "make it every 30 minutes instead" cannot
    # rewrite the unit, and moving the unit cannot rewrite the count.
    job = make_job(jobs, frequency="minute", every=15)
    edited = jobs.update_job(job.id, every=30)
    assert edited is not None
    assert (edited.every, edited.frequency) == (30, "minute")
    # The anchor is still 09:00 and the unit is still minutes, so the occurrences are now 09:00,
    # 09:30, 10:00 — asked at 09:30 sharp, the 09:30 one has arrived and 10:00 is the next.
    assert edited.next_run(datetime(2026, 10, 18, 9, 30)) == datetime(2026, 10, 18, 10, 0)


def test_a_count_below_one_is_refused_by_the_schema_itself(jobs: JobStore) -> None:
    # The wire refuses it first (`ge=1`), and this is the second line. It is not clamped to 1: a
    # caller that sent 0 has a bug, and a schedule that quietly became "every 1" is that bug
    # wearing a plausible face.
    job = make_job(jobs)
    with pytest.raises(sqlite3.IntegrityError):
        make_job(jobs, every=0)
    with pytest.raises(sqlite3.IntegrityError):
        jobs.update_job(job.id, every=0)
    kept = jobs.get_job(job.id)
    assert kept is not None and kept.every == 1, "the refused write still moved the schedule"


def test_a_minute_job_is_a_job_the_panel_shows_like_any_other(jobs: JobStore) -> None:
    # The unit list grew, so the store has to carry the two new words end to end: written, read
    # back, counted, and painted with a next run.
    job = make_job(jobs, frequency="hour", start_at="2026-10-17T22:00", every=6)
    again = jobs.get_job(job.id)
    assert again is not None and (again.frequency, again.every) == ("hour", 6)
    assert [row.frequency for row in jobs.jobs()] == ["hour"]
    surface = jobs.surface(now=datetime(2026, 10, 18, 3, 0))
    assert surface.jobs[0].every == 6
    # The store's own clock, which is the machine's here because this fixture hands it none.
    assert surface.jobs[0].next_run_at == AppClock().to_utc(datetime(2026, 10, 18, 4, 0))


def test_the_same_anchor_under_two_zones_names_two_different_instants(tmp_path: Path) -> None:
    """The one place a zone change is visible on a job row: the wall time stays, the instant moves.

    ``start_at`` is what a date control wrote, so it is the same string in both stores. What the
    panel is told that string *means* comes from the clock the store was handed, and on 2026-11-02
    Tokyo and Paris put the same 09:00 eight hours apart — which is the whole of ADR-136 stated as
    one row, and the reason the store is handed the clock instead of calling ``astimezone`` itself.
    """
    asked = datetime(2026, 11, 2, 8, 0)
    answers: dict[str, str | None] = {}
    for zone in ("Asia/Tokyo", "Europe/Paris"):
        connection = connect(tmp_path / f"{zone}.db")
        migrate(connection)
        store = JobStore(connection, clock=AppClock(zone))
        make_job(store, start_at="2026-11-02T09:00")
        answers[zone] = store.surface(now=asked).jobs[0].next_run_at
        connection.close()

    assert answers["Asia/Tokyo"] == "2026-11-02T00:00:00+00:00"
    assert answers["Europe/Paris"] == "2026-11-02T08:00:00+00:00"


def test_a_start_time_this_build_cannot_read_is_a_row_not_a_crash(jobs: JobStore) -> None:
    # The command model refuses one of these, so a row like this can only arrive from a hand-edited
    # database. It is reported by the scheduler as a broken job rather than treated as one with no
    # runs scheduled, which is a sentence the panel can actually say.
    job = make_job(jobs, start_at="2026-02-30T09:00")
    assert job.start is None
    assert job.next_run(datetime(2026, 10, 17, 12, 0)) is None


# ---------------------------------------------------------------------------- run rows


def test_the_run_row_is_open_before_the_answer_arrives(jobs: JobStore, stamps: Stamps) -> None:
    job = make_job(jobs)
    run_id = jobs.start_run(
        job, prompt="what changed since yesterday?", scheduled_for="2026-10-18T09:00"
    )
    row = jobs.get_run(run_id)
    assert row is not None
    assert row.status == "running"
    assert row.finished_at is None
    assert row.started_at == stamps.iso()
    assert row.scheduled_for == "2026-10-18T09:00"
    assert row.requested_by == "scheduler"

    stamps.advance(45)
    jobs.finish_run(run_id, status="completed", output="three commits", model="strata-test")
    closed = jobs.get_run(run_id)
    assert closed is not None
    assert (closed.status, closed.output, closed.model) == (
        "completed",
        "three commits",
        "strata-test",
    )
    assert closed.finished_at == stamps.iso()  # fmt: skip


def test_a_run_row_names_its_turn_as_soon_as_the_turn_exists(jobs: JobStore) -> None:
    # A run nobody can name the turn of is a run nobody can stop.
    job = make_job(jobs)
    run_id = jobs.start_run(job, prompt="hello")
    opened = jobs.get_run(run_id)
    assert opened is not None and opened.turn_id is None
    jobs.attach_turn(run_id, "t_42")
    named = jobs.get_run(run_id)
    assert named is not None and named.turn_id == "t_42"


def test_a_skipped_occurrence_is_one_closed_row_not_a_run_that_began(jobs: JobStore) -> None:
    # Nothing reached the model, so nothing may be recorded as having been in flight. This is the
    # shape that answers "did the 09:00 run happen" with *no, and here is why*.
    job = make_job(jobs)
    run_id = jobs.record_skipped(
        job,
        prompt="what changed since yesterday?",
        scheduled_for="2026-10-18T09:00",
        note="the assistant was busy",
    )
    row = jobs.get_run(run_id)
    assert row is not None
    assert row.status == "skipped"
    assert row.finished_at == row.started_at
    assert row.note == "the assistant was busy"
    assert jobs.running_run() is None


def test_the_running_row_is_the_one_the_panel_cancels(jobs: JobStore) -> None:
    job = make_job(jobs)
    run_id = jobs.start_run(job, prompt="hello")
    in_flight = jobs.running_run()
    assert in_flight is not None
    assert in_flight.id == run_id
    jobs.finish_run(run_id, status="cancelled")
    assert jobs.running_run() is None


def test_a_running_row_left_by_a_dead_process_is_closed_not_believed(jobs: JobStore) -> None:
    job = make_job(jobs)
    orphan = jobs.start_run(job, prompt="hello")
    jobs.attach_turn(orphan, "t_1")
    closed = jobs.abandon_interrupted(reason="the process that started this run is gone")
    assert closed == [orphan]
    row = jobs.get_run(orphan)
    assert row is not None
    assert row.status == "cancelled"
    assert row.error == "the process that started this run is gone"
    assert "the process that started this run is gone" in row.note
    assert jobs.running_run() is None


def test_a_failure_is_a_status_and_a_sentence(jobs: JobStore) -> None:
    job = make_job(jobs)
    run_id = jobs.start_run(job, prompt="hello")
    jobs.finish_run(run_id, status="failed", error="the provider did not answer")
    row = jobs.get_run(run_id)
    assert row is not None and (row.status, row.error) == ("failed", "the provider did not answer")


def test_closing_a_run_twice_does_not_rewrite_the_ending_that_got_there_first(
    jobs: JobStore, stamps: Stamps
) -> None:
    """The first ending is the record. A second close is a race elsewhere, and it must not win.

    Three paths reach for the same row: the turn's own completion, the cancel a person pressed, and
    the start-up sweep that closes a run left open by a dead process. Whoever wrote first saw the
    run as it was; letting a later path stamp ``failed`` over ``completed`` invents a failure that
    never happened, and this table is the only place either outcome is written down.
    """
    job = make_job(jobs)
    run_id = jobs.start_run(job, prompt="hello")
    assert jobs.finish_run(run_id, status="completed", output="hi") is True
    stamps.advance(3600)
    assert jobs.finish_run(run_id, status="failed", error="a sweep arrived late") is False
    row = jobs.get_run(run_id)
    assert row is not None
    assert (row.status, row.output, row.error) == ("completed", "hi", "")
    assert row.finished_at is not None
    first_finished = row.finished_at
    stamps.advance(3600)
    assert jobs.abandon_interrupted(reason="sweep again") == []
    again = jobs.get_run(run_id)
    assert again is not None and again.finished_at == first_finished


def test_the_truncation_flag_travels_with_the_row(jobs: JobStore) -> None:
    # The cap itself is the scheduler's (`[jobs].max_output_chars`); what the store keeps is the
    # statement that the answer was cut, so the panel never has to infer it from a length.
    job = make_job(jobs)
    run_id = jobs.start_run(job, prompt="hello")
    jobs.finish_run(run_id, status="completed", output="x" * 100, truncated=True)
    row = jobs.get_run(run_id)
    assert row is not None and row.truncated is True and len(row.output) == 100


def test_the_run_log_is_newest_first_and_can_be_asked_for_one_job(
    jobs: JobStore, stamps: Stamps
) -> None:
    first = make_job(jobs, name="first")
    second = make_job(jobs, name="second")
    a = jobs.start_run(first, prompt="a")
    stamps.advance(10)
    b = jobs.start_run(second, prompt="b")
    stamps.advance(10)
    c = jobs.start_run(first, prompt="c")
    assert [run.id for run in jobs.recent_runs()] == [c, b, a]
    assert [run.id for run in jobs.recent_runs(job_id=first.id)] == [c, a]


def test_renaming_a_job_relabels_its_history_instead_of_forking_it(jobs: JobStore) -> None:
    # The name is joined at read time, not copied into the run row. What must not change is the
    # prompt the run sent, and that is already its own column.
    job = make_job(jobs)
    run_id = jobs.start_run(job, prompt="what changed since yesterday?")
    jobs.finish_run(run_id, status="completed", output="a lot")
    jobs.update_job(job.id, name="daily digest")
    row = jobs.get_run(run_id)
    assert row is not None
    assert row.job_name == "daily digest"


# -------------------------------------------------------------------------- the surface


def test_the_surface_names_the_next_occurrence_and_the_runs_so_far(jobs: JobStore) -> None:
    job = make_job(jobs, start_at="2026-10-17T09:00")
    run_id = jobs.start_run(job, prompt="hello")
    jobs.finish_run(run_id, status="completed", output="hi")

    surface = jobs.surface(now=datetime(2026, 10, 17, 12, 0))
    assert len(surface.jobs) == 1
    definition = surface.jobs[0]
    assert definition.id == job.id
    assert definition.runs_so_far == 1
    # The next occurrence, computed by the store from the anchor — and in UTC, unlike `start_at`.
    assert definition.next_run_at == datetime(2026, 10, 18, 9, 0).astimezone(UTC).isoformat(
        timespec="seconds"
    )
    assert definition.start_at == "2026-10-17T09:00"
    assert surface.counts == {"jobs": 1, "enabled": 1, "runs": 1, "failed": 0}
    assert surface.truncated is False


def test_the_two_run_counts_on_the_frame_answer_two_different_questions(jobs: JobStore) -> None:
    """``runs_so_far`` is the history; ``sent_runs`` is the index the prompt rule is applied to.

    A ``skipped`` row is the record that an occurrence did not happen, and the panel owes it to "N
    runs so far" and to the delete sentence: a job that was skipped twice has been through
    something. It is not an occurrence that consumed the base prompt's slot. The scheduler calls
    ``Job.prompt_for`` with the count that leaves those rows out, so a frame carrying only the
    history count is a frame on which the panel promises a prompt the clock is never going to send
    — which is exactly what the "next run sends the …" chip did.

    ``cancelled`` stays on both sides: that prompt was sent and answered partway, so the next
    occurrence is its second, not its first.
    """
    job = make_job(jobs, recurring_prompt="the usual, please")
    for _ in range(2):
        jobs.record_skipped(
            job,
            prompt=job.base_prompt,
            scheduled_for="2026-10-18T09:00",
            note="the assistant was busy",
        )

    definition = jobs.surface(now=datetime(2026, 10, 17, 12, 0)).jobs[0]
    assert definition.runs_so_far == 2, "the skipped occurrences are part of this job's history"
    assert definition.sent_runs == 0, "and none of them took the base prompt's first slot"
    assert job.prompt_for(definition.sent_runs) == job.base_prompt

    run_id = jobs.start_run(job, prompt=job.prompt_for(definition.sent_runs))
    jobs.finish_run(run_id, status="cancelled", error="stopped by hand")
    after = jobs.surface(now=datetime(2026, 10, 17, 12, 0)).jobs[0]
    assert (after.runs_so_far, after.sent_runs) == (3, 1)
    assert job.prompt_for(after.sent_runs) == job.recurring_prompt


def test_a_switched_off_job_has_no_next_run(jobs: JobStore) -> None:
    job = make_job(jobs, start_at="2026-10-17T09:00")
    jobs.update_job(job.id, enabled=False)
    surface = jobs.surface(now=datetime(2026, 10, 17, 12, 0))
    assert surface.jobs[0].next_run_at is None
    assert surface.counts == {"jobs": 1, "enabled": 0, "runs": 0, "failed": 0}


def test_the_surface_counts_are_the_tables_totals_not_the_rows_painted(
    jobs: JobStore, stamps: Stamps
) -> None:
    job = make_job(jobs)
    for index in range(RUN_LIMIT + 5):
        run_id = jobs.start_run(job, prompt=f"run {index}")
        jobs.finish_run(run_id, status="failed" if index % 5 == 0 else "completed")
        stamps.advance(1)

    surface = jobs.surface(now=datetime(2026, 10, 17, 12, 0))
    assert len(surface.runs) == RUN_LIMIT
    # The per-job figure comes from the same grouped query as the totals, so a truncated log cannot
    # quietly become the definition of "how many times has this run".
    assert surface.jobs[0].runs_so_far == RUN_LIMIT + 5
    assert surface.counts["runs"] == RUN_LIMIT + 5
    assert surface.counts["failed"] == (RUN_LIMIT + 5 + 4) // 5
    assert surface.truncated is True, "the panel has to say the list is not the whole story"


def test_a_log_that_happens_to_be_exactly_the_cap_is_not_reported_as_cut(
    jobs: JobStore, stamps: Stamps
) -> None:
    """The boundary the flag is about: a full page is not a missing page.

    Deriving the flag from the page's own length says "there is more" every time the log is exactly
    as long as the cap, which is the one case a person would check and find nothing. The count comes
    from the table, so it answers the question instead of the shape of the answer.
    """
    job = make_job(jobs)
    for index in range(RUN_LIMIT):
        run_id = jobs.start_run(job, prompt=f"run {index}")
        jobs.finish_run(run_id, status="completed")
        stamps.advance(1)
    surface = jobs.surface(now=datetime(2026, 10, 17, 12, 0))
    assert len(surface.runs) == RUN_LIMIT
    assert surface.counts["runs"] == RUN_LIMIT
    assert surface.truncated is False


def test_the_counts_say_which_runs_went_wrong(jobs: JobStore) -> None:
    job = make_job(jobs)
    for status in ("completed", "failed", "skipped", "cancelled"):
        run_id = jobs.start_run(job, prompt="hello")
        jobs.finish_run(run_id, status=status)
    counts = jobs.counts()
    assert counts["runs"] == 4
    # `failed` and `skipped` are the two that answer "did anything error"; a cancelled run was
    # stopped by a person, which is a different sentence.
    assert counts["failed"] == 2


# ------------------------------------------------------------------------ the owed rule


def test_the_last_run_start_answers_whether_an_occurrence_was_attempted(
    jobs: JobStore, stamps: Stamps
) -> None:
    job = make_job(jobs)
    assert jobs.last_run_start(job.id) is None
    started = stamps.iso()
    run_id = jobs.start_run(job, prompt="hello")
    stamps.advance(30)
    jobs.finish_run(run_id, status="failed", error="the provider did not answer")
    # A run that started and failed still counts as that occurrence's attempt: the failure is in the
    # log, and retrying a provider that is not answering on every poll spends the only slot. The
    # stamp is the one the row *opened* with, which is what the owed rule compares against.
    assert jobs.last_run_start(job.id) == started


def test_a_skipped_occurrence_still_counts_as_that_occurrences_attempt(
    jobs: JobStore, stamps: Stamps
) -> None:
    # Otherwise a machine that is always busy would be asked again on every poll forever.
    job = make_job(jobs)
    jobs.record_skipped(job, prompt="hello", note="busy")
    stamps.advance(1)
    assert jobs.last_run_start(job.id) is not None
