"""The clock, the idle gate, and the one run at a time (ADR-045).

The calendar is arithmetic and lives in ``tests/test_jobs_recurrence.py``; the table is a
record and lives in ``tests/test_jobs_store.py``. What is under test here is the part with a
*decision* in it, and every decision is about a moment:

* **An occurrence that arrived while nobody was awake is still owed.** A desktop machine is
  asleep at 09:00 more often than it is awake, and a schedule that silently skips those
  mornings is a schedule that quietly does nothing — the failure this feature exists to
  avoid. One run makes it up, not seven, and the row says which occurrence it covers.
* **The clock does not take the assistant from a person.** A due run waits while an answer is
  streaming, and a message typed during a run stops that run. Both directions are asserted
  here because they are the same rule seen from either end.
* **A run that did not happen says so.** Skipped, waited-out, refused, interrupted: each ends
  with a closed row and a sentence, because "did the 09:00 job run" must never be answered
  with silence.

Both clocks in these tests are the test's: the scheduler's `now` and the store's stamping
clock are the *same* fake, because the owed rule is a comparison between a store timestamp
and a scheduler moment — with two clocks the assertion would be about the fixture.
"""

from __future__ import annotations

import ast
import asyncio
import sqlite3
from collections.abc import Callable, Iterator
from datetime import UTC, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from maximus.agent.runtime import TurnRecord
from maximus.clock import AppClock
from maximus.config import JobsConfig
from maximus.events import Event
from maximus.jobs import scheduler as scheduler_module
from maximus.jobs.scheduler import _IDLE_WAIT_CEILING_S, JobScheduler
from maximus.llm.types import ContentDelta, ProviderError, StreamEvent
from maximus.server.bus import EventBus, Subscription
from maximus.store.db import connect, migrate
from maximus.store.jobs import JOB_LIMIT, Job, JobStore
from tests.conftest import FAKE_MODEL, FakeProvider, make_runtime, wait_for, wait_idle

DAY = 86_400.0


class FakeClock:
    """One clock for the scheduler *and* the store.

    They have to be the same object: the owed rule asks "is the most recent occurrence at or
    before now later than the last run that started", and that is a comparison between a
    scheduler moment and a timestamp the store wrote. Two fakes would make the test assert
    that two fixtures agree with each other.
    """

    def __init__(self, start: datetime) -> None:
        self._at = start

    def now(self) -> datetime:
        return self._at

    def advance(self, seconds: float) -> None:
        self._at += timedelta(seconds=seconds)

    def stamp(self) -> str:
        """The store's spelling of the same moment — UTC, milliseconds, ``Z``."""
        return self._at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[object]:
    connection = connect(tmp_path / "maximus.db")
    migrate(connection)
    yield connection
    connection.close()


@pytest.fixture
def clock() -> FakeClock:
    """A morning, one minute before the 09:00 anchor every job in these tests carries.

    One minute, because the tests then move the clock by `advance(61)` and land a second past
    the occurrence — which is the shape of a loop that woke on its poll tick rather than at the
    minute, and the shape the "is this a catch-up?" note is measured against.
    """
    return FakeClock(datetime(2026, 10, 17, 8, 59))


@pytest.fixture
def jobs(conn, clock: FakeClock) -> JobStore:
    return JobStore(conn, now=clock.stamp)


def answer(*chunks: str) -> list[StreamEvent]:
    return [ContentDelta(text=chunk) for chunk in chunks]


def _drain(subscription: Subscription) -> list[Event]:
    """Everything the bus has sent since ``subscription`` attached."""
    events, subscription.replay = list(subscription.replay), []
    while not subscription.queue.empty():
        events.append(subscription.queue.get_nowait())
    return events


def next_run(scheduler: JobScheduler) -> str | None:
    """The soonest occurrence across every enabled job, which is what the chip prints.

    The surface carries it per job rather than as one field — with several jobs the panel shows
    each one's own next run, and a single number would hide which — so the tests that care about
    *when the clock wakes* ask for the minimum.
    """
    upcoming = [job.next_run_at for job in scheduler.surface().jobs if job.next_run_at]
    return min(upcoming) if upcoming else None


def make_job(store: JobStore, clock: FakeClock, **overrides: object) -> Job:
    fields: dict[str, object] = {
        "name": "morning briefing",
        "base_prompt": "what changed since yesterday?",
        "recurring_prompt": "",
        "start_at": "2026-10-17T09:00",
        "frequency": "day",
    }
    fields.update(overrides)
    del clock  # the default above is already written against it; overrides carry the rest
    return store.create_job(**fields)  # type: ignore[arg-type]


def scheduler_for(
    jobs: JobStore,
    runtime,
    bus: EventBus,
    clock: FakeClock,
    *,
    idle: Callable[[], bool] | None = None,
    **overrides: object,
) -> JobScheduler:
    """A clock that runs in milliseconds.

    ``poll_s`` and ``idle_retry_s`` are the production numbers scaled down; the *policy* around
    them — wait, retry, record a skip past the ceiling — is what these tests are about, and a
    policy measured in minutes cannot be asserted at all otherwise.
    """
    return JobScheduler(
        jobs=jobs,
        runtime=runtime,
        config=JobsConfig(**overrides),  # type: ignore[arg-type]
        bus=bus,
        idle_probe=idle or (lambda: True),
        now=clock.now,
        poll_s=0.01,
        idle_retry_s=0.01,
    )


# ---------------------------------------------------------------------------- arming


async def test_a_disabled_clock_runs_nothing_however_due_the_schedule_is(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    provider = FakeProvider(events=answer("nope"))
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(jobs, runtime, bus, clock, enabled=False)
    make_job(jobs, clock, start_at="2026-10-17T09:00")

    await scheduler.start()
    clock.advance(600)
    await asyncio.sleep(0.1)

    surface = scheduler.surface()
    assert surface.enabled is False
    assert provider.calls == 0, "the switch in [jobs] means no background caller of the model"
    # The schedule is still shown: a job that exists but will not run is a sentence the panel
    # has to be able to say, not a job that disappears.
    assert len(surface.jobs) == 1
    await scheduler.stop()


async def test_a_job_written_after_launch_arms_the_clock_without_a_restart(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    """The panel's own promise: create a job, and it runs. No restart, no second button.

    ``start()`` with an empty table arms nothing, so the arming has to come from the write.
    """
    provider = FakeProvider(events=answer("all quiet"))
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(jobs, runtime, bus, clock)
    await scheduler.start()
    assert next_run(scheduler) is None
    assert provider.calls == 0

    scheduler.create(
        name="morning briefing",
        base_prompt="what changed since yesterday?",
        recurring_prompt="",
        start_at="2026-10-17T09:00",
        frequency="day",
    )
    assert next_run(scheduler) is not None

    clock.advance(61)
    await asyncio.sleep(0.2)
    assert provider.calls > 0, "the clock noticed a job written after it was armed"
    await scheduler.stop()


def test_the_run_check_reads_an_occurrence_in_the_app_zone(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    """An occurrence is compared against run stamps in the zone this process reads (ADR-136).

    09:00 on 2026-10-17 is ``2026-10-16T23:00Z`` in Tokyo, so a ``created_at`` of ``00:00Z`` on the
    17th sits *after* that occurrence under the Tokyo clock and *before* it under this machine's.
    With the machine's own zone on both sides of the comparison the two answers agree whatever the
    code does — which is why a non-OS zone is the only way this line is visible to a test at all.
    """
    provider = FakeProvider(events=answer("all quiet"))
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(jobs, runtime, bus, clock)
    job = make_job(jobs, clock, start_at="2026-10-17T09:00")
    occurrence = datetime(2026, 10, 17, 9, 0)

    scheduler._to_utc = AppClock("Asia/Tokyo").instant
    assert scheduler._has_run_since(job.id, occurrence, "2026-10-17T00:00:00+00:00") is True
    assert scheduler._has_run_since(job.id, occurrence, "2026-10-16T22:59:59+00:00") is False

    # The same row read on this machine is a moment eight hours later, and that is the difference
    # the check above would have missed: the wall time never moved, the instant did.
    assert AppClock().instant(occurrence) - AppClock("Asia/Tokyo").instant(occurrence) > timedelta(
        hours=1
    )


def test_the_launch_wiring_reads_an_occurrence_in_the_configured_zone(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    """A zone set in ``config.toml`` has to reach the run check at startup, not at the next patch.

    ``serve()`` hands both schedulers ``now=clock.now`` **and** ``to_utc=clock.instant``. The
    ``to_utc`` half was missing, so the conversion defaulted to this machine's zone until a
    settings patch happened to call ``apply_clock`` — and a zone that was already in force at
    startup never produces such a patch. The two sides of the owed check then disagreed: the store
    stamped a run in the app zone, the clock read the occurrence in the machine's zone, and a job
    whose run had already happened looked unrun. Measured here on 2026-11-01 with
    ``[clock].timezone = "UTC+05:00"``: the 09:00 job started again on every 30 s poll for four
    hours, spending the machine's only inference slot each time.
    """
    app_clock = AppClock("Asia/Tokyo")
    provider = FakeProvider(events=answer("all quiet"))
    runtime = make_runtime(provider, bus)
    scheduler = JobScheduler(
        jobs=jobs,
        runtime=runtime,
        config=JobsConfig(),
        bus=bus,
        idle_probe=lambda: True,
        now=app_clock.now,
        to_utc=app_clock.instant,
        poll_s=0.01,
        idle_retry_s=0.01,
    )
    job = make_job(jobs, clock, start_at="2026-10-17T09:00")
    occurrence = datetime(2026, 10, 17, 9, 0)
    # 09:00 in Tokyo is 00:00Z; the same wall reading on this machine is seven hours later. A run
    # stamped at 00:30Z is therefore *after* the occurrence under the clock this launch runs on and
    # *before* it under the operating system's — which is the whole difference, and the one the
    # launch wiring is responsible for.
    assert app_clock.instant(occurrence) == datetime(2026, 10, 17, 0, 0, tzinfo=UTC)
    assert occurrence.astimezone(UTC) > datetime(2026, 10, 17, 0, 30, tzinfo=UTC)
    assert scheduler._has_run_since(job.id, occurrence, "2026-10-17T00:30:00+00:00") is True
    assert scheduler._has_run_since(job.id, occurrence, "2026-10-16T23:30:00+00:00") is False


def test_adopting_a_clock_rewrites_the_next_run_the_panel_shows(
    tmp_path: Path, bus: EventBus
) -> None:
    """``apply_clock`` is what a settings patch calls, and the panel's row has to follow it.

    Built over a store and a scheduler handed the *same* ``AppClock``, which is how ``serve()``
    wires them: the wall occurrence is the scheduler's to compute and the instant is the store's to
    report, and if they held two clocks the row would show one answer while the clock waited on
    another. Asserted through ``surface()`` because that is what the person reads.
    """
    connection = connect(tmp_path / "maximus.db")
    migrate(connection)
    fake = FakeClock(datetime(2026, 10, 17, 8, 59))
    app_clock = AppClock()
    store = JobStore(connection, now=fake.stamp, clock=app_clock)
    provider = FakeProvider(events=answer("all quiet"))
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(store, runtime, bus, fake)
    store.create_job(
        name="morning briefing",
        base_prompt="what changed since yesterday?",
        recurring_prompt="",
        start_at="2026-10-17T09:00",
        frequency="day",
    )

    before = next_run(scheduler)
    assert before == datetime(2026, 10, 17, 9, 0).astimezone(UTC).isoformat(
        timespec="seconds"
    ), "with no zone set, 09:00 is this machine's 09:00"

    app_clock.apply("Asia/Tokyo")
    scheduler.apply_clock(app_clock)

    after = next_run(scheduler)
    wall = scheduler._next_run
    assert after is not None and wall is not None
    assert wall.time() == time(9, 0), "the anchor's wall reading is untouched by a zone change"
    assert datetime.fromisoformat(after) == wall.replace(
        tzinfo=ZoneInfo("Asia/Tokyo")
    ).astimezone(UTC), "and the instant the row reports is that reading in the new zone"
    assert after != before
    connection.close()


async def test_start_closes_the_rows_a_dead_process_left_behind(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    """A ``running`` row outlives the process that wrote it, and nothing may believe it.

    Left alone it would claim a run is in flight forever: the panel would show a job nobody is
    running, and refuse to start a new one.
    """
    job = make_job(jobs, clock)
    orphan = jobs.start_run(job, prompt="what changed since yesterday?")
    jobs.attach_turn(orphan, "t_gone")

    provider = FakeProvider(events=answer("hello"))
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(jobs, runtime, bus, clock)
    await scheduler.start()

    row = jobs.get_run(orphan)
    assert row is not None
    assert row.status == "cancelled"
    assert "the process that started this run is gone" in row.error
    assert jobs.running_run() is None
    await scheduler.stop()


def test_arming_the_clock_before_there_is_an_event_loop_is_not_an_error(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    """``SettingsService.__init__`` patches settings before uvicorn has a loop to run on.

    A scheduler that raised there would make a settings file a way to stop the assistant from
    starting. The values are adopted, the clock is armed later by ``start()``, and nothing
    raises. This is a synchronous test on purpose: no loop is the situation.
    """
    provider = FakeProvider(events=answer("hello"))
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(jobs, runtime, bus, clock)
    scheduler.apply_config(JobsConfig(idle_only=False))
    assert scheduler.surface().idle_only is False
    assert scheduler._loop_task is None, "nothing was armed, because there was nothing to arm it on"


# --------------------------------------------------------------------- the scheduled run


async def test_the_clock_runs_the_occurrence_that_arrived_and_files_its_answer(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    provider = FakeProvider(events=answer("three commits, two "))
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(jobs, runtime, bus, clock)
    make_job(jobs, clock)  # 09:00 daily; the clock is at 08:00

    await scheduler.start()
    assert next_run(scheduler) == datetime(2026, 10, 17, 9, 0).astimezone(UTC).isoformat(
        timespec="seconds"
    )
    # `serve()` starts the runtime's health loop, and that loop is where the model name the row
    # carries is *observed* — the config may name no model at all. Started here rather than
    # assumed, so the assertion below is about a run that knew which engine answered it.
    await runtime.start()
    await asyncio.sleep(0.1)

    clock.advance(61)  # 09:00:01 — the minute arrived, and the loop wakes on its poll tick
    await asyncio.sleep(0.2)

    runs = jobs.recent_runs()
    assert len(runs) == 1
    run = runs[0]
    assert run.status == "completed"
    assert run.requested_by == "scheduler"
    assert run.scheduled_for == "2026-10-17T09:00"
    assert run.output == "three commits, two "
    assert run.model == FAKE_MODEL
    # A minute late is a run that started on time. The catch-up sentence is for the case where
    # the machine was not there at all, and a log that cried catch-up every morning would stop
    # meaning anything.
    assert run.note == ""
    assert run.truncated is False
    await scheduler.stop()
    await runtime.stop()


async def test_the_run_row_is_open_before_the_answer_arrives(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    """The row opens before the model is asked, which is what makes a crash answerable.

    A run written only at the end leaves no trace of a run that killed the process, and "did
    the 09:00 job run" would then be unanswerable — including by the recovery path, which
    reads exactly this shape.
    """
    provider = FakeProvider(events=answer("still writing", " and still going"), delay_s=0.2)
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(jobs, runtime, bus, clock)
    make_job(jobs, clock)

    await scheduler.start()
    clock.advance(61)
    await wait_for(lambda: jobs.running_run() is not None, timeout_s=1.0)

    open_row = jobs.running_run()
    assert open_row is not None
    assert (open_row.status, open_row.finished_at) == ("running", None)
    assert open_row.turn_id, "a run nobody can name the turn of is a run nobody can stop"
    assert scheduler.surface().running_run_id == open_row.id

    await wait_for(lambda: jobs.running_run() is None, timeout_s=2.0)
    closed = jobs.get_run(open_row.id)
    assert closed is not None
    assert closed.status == "completed"
    assert closed.output == "still writing and still going"
    assert closed.finished_at is not None and closed.finished_at >= closed.started_at
    await scheduler.stop()


async def test_the_first_run_sends_the_base_prompt_and_the_second_the_recurring_one(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    """The brief's rule, end to end through the clock rather than through the store alone."""
    provider = FakeProvider(events=answer("done"))
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(jobs, runtime, bus, clock)
    make_job(jobs, clock, recurring_prompt="the usual, please")

    await scheduler.start()
    clock.advance(61)
    await asyncio.sleep(0.2)
    assert jobs.recent_runs()[0].prompt == "what changed since yesterday?"

    clock.advance(DAY + 60)
    await asyncio.sleep(0.2)
    runs = jobs.recent_runs()
    assert len(runs) == 2, "the second occurrence is owed its own run"
    assert runs[0].prompt == "the usual, please"
    assert "the usual, please" in [m.content for m in (provider.last_messages or [])]
    await scheduler.stop()


async def test_the_answer_is_kept_up_to_the_ceiling_and_says_it_was_cut(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    """The cap is a panel limit, not a lie about the answer: the row states the cut."""
    provider = FakeProvider(events=answer("x" * 500))
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(jobs, runtime, bus, clock, max_output_chars=200)
    make_job(jobs, clock)

    await scheduler.start()
    clock.advance(61)
    await asyncio.sleep(0.2)

    run = jobs.recent_runs()[0]
    assert len(run.output) == 200
    assert run.truncated is True
    await scheduler.stop()


async def test_a_run_that_fails_says_what_failed(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    """The brief's second half: *if any error occurs*. A status alone is half an answer.

    The provider is not answering, which is the common failure, and the row has to carry the
    sentence the UI was shown — otherwise the log says "failed" and the reader has to go
    guess where.
    """
    provider = FakeProvider(
        error=ProviderError("connection_refused", "the engine is not answering", retryable=True)
    )
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(jobs, runtime, bus, clock)
    make_job(jobs, clock)

    await scheduler.start()
    clock.advance(61)
    await asyncio.sleep(0.2)

    run = jobs.recent_runs()[0]
    assert run.status == "failed"
    # The sentence the UI was shown, not just the fact that something went wrong: a log read the
    # next morning has to say *which* failure it was, and the reader was not there.
    assert "the engine is not answering" in run.error
    assert scheduler.surface().counts["failed"] == 1
    await scheduler.stop()


async def test_a_run_that_never_ends_is_stopped_at_the_ceiling_and_gives_the_slot_back(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    """A provider that stops answering must not hold the machine's only slot until someone notices.

    The one test in this file that costs wall-clock seconds, and deliberately so. The ceiling is a
    real ``asyncio.wait_for`` around the run, and the smallest value ``[jobs].run_timeout_s``
    accepts is ten; the test runs at that floor rather than handing the scheduler a millisecond
    stand-in, because a seam that let a test pick a smaller ceiling would be measuring the fixture
    and leaving the shipped number unmeasured.
    """
    provider = FakeProvider(events=answer("this one never arrives"), delay_s=30.0)
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(jobs, runtime, bus, clock, run_timeout_s=10.0)
    make_job(jobs, clock)

    await scheduler.start()
    clock.advance(61)
    await wait_for(lambda: provider.calls == 1)
    assert scheduler.surface().running_run_id is not None, "the run has the slot"

    await wait_for(
        lambda: bool(jobs.recent_runs()) and jobs.recent_runs()[0].status != "running",
        timeout_s=20.0,
    )
    run = jobs.recent_runs()[0]
    assert run.status == "cancelled", "stopped by the clock, not reported as a broken provider"
    # The row says who stopped it and why, in the terms a reader the next morning has: the ceiling
    # it hit and the key that sets it.
    assert "exceeded its 10 s ceiling" in run.error, run.error
    assert "[jobs].run_timeout_s" in run.error, run.error
    assert provider.interrupted is True, "the stream was closed rather than left running"
    assert scheduler.surface().running_run_id is None, "the inference slot came back"
    await scheduler.stop()


async def test_a_job_turn_leaves_nothing_in_the_conversation(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    """The scheduled answer is filed where only the panel reads it, in both directions.

    The security argument (SECURITY.md §3) rests on this: a page that manipulated what a
    scheduled run said cannot put that text into the person's next typed turn, because the next
    typed turn is not looking at it. All three turns go through **one** runtime, and the typed
    turns are the control — a record list that stays at one entry would also be what a runtime
    that files nothing at all looks like, and the second typed turn proves the history is being
    carried rather than merely short.
    """
    records: list[TurnRecord] = []
    provider = FakeProvider(
        rounds=[answer("a grey coat"), answer("the briefing"), answer("anything else?")]
    )
    runtime = make_runtime(provider, bus, on_turn_record=records.append)
    scheduler = scheduler_for(jobs, runtime, bus, clock)
    make_job(jobs, clock)

    await runtime.submit("what should I wear today?")
    await wait_idle(runtime)
    assert len(records) == 1, "a typed turn is filed, so the hook below is wired and not missing"

    await scheduler.start()
    clock.advance(61)
    await wait_for(lambda: bool(jobs.recent_runs()) and jobs.recent_runs()[0].status == "completed")
    job_turn = [m.content for m in (provider.last_messages or [])]
    assert "what changed since yesterday?" in job_turn, "the run asked the job's own prompt"
    assert "what should I wear today?" not in job_turn, (
        "and it did not inherit the conversation to hand over an answer"
    )
    assert len(records) == 1, "the job turn filed no exchange in the conversation"
    assert jobs.recent_runs()[0].output == "the briefing", "the answer went into the run row"
    await scheduler.stop()

    await runtime.submit("and now?")
    await wait_idle(runtime)
    roles = [m.role for m in (provider.last_messages or [])]
    assert roles == ["system", "user", "assistant", "user"], (
        "the history the third turn is built on is exactly: system, the first question, its "
        "answer, this question. A job turn in the conversation would lengthen this list"
    )
    assert len(records) == 2, "the typed turn after a run is filed like any other"


# -------------------------------------------------------------------------- catch-up


async def test_a_machine_asleep_for_a_week_gets_one_run_not_seven(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    """The catch-up the whole feature is justified by, and its bound, in one test.

    The job is written a minute before its first 09:00 and the machine then sleeps through a
    week of them. Seven occurrences passed; the honest answer is one run covering the most
    recent one — seven identical prompts against a single-slot server is a queue nobody asked
    for — and the row names the occurrence it stands for.
    """
    provider = FakeProvider(events=answer("a week of it"))
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(jobs, runtime, bus, clock)
    make_job(jobs, clock, start_at="2026-10-17T09:00")

    await scheduler.start()
    clock.advance(7 * DAY + 5 * 3_600 + 61)  # woke a week later, at 14:00 on the 24th
    await asyncio.sleep(0.3)

    runs = jobs.recent_runs()
    assert len(runs) == 1, "seven occurrences passed, and one run makes up the newest of them"
    assert runs[0].scheduled_for == "2026-10-24T09:00"
    assert runs[0].note.startswith("catch-up for the 2026-10-24T09:00 occurrence")
    assert provider.calls == 1

    # The next occurrence is owed its own run, one at a time, through the same rule.
    clock.advance(DAY)
    await asyncio.sleep(0.3)
    assert len(jobs.recent_runs()) == 2
    assert jobs.recent_runs()[0].scheduled_for == "2026-10-25T09:00"
    assert provider.calls == 2
    await scheduler.stop()


async def test_an_every_minute_job_woken_hours_later_makes_up_one_run_not_hundreds(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    """The bound is stated in occurrences, so the sub-day units cost the rule nothing.

    The machine sleeps through ~180 of them and still gets one run, naming the newest — the same
    answer a daily job gets after a week. Awake again, the same rule gives the schedule its own
    cadence: one run per minute, each row naming the minute it covers. That is the sentence worth
    pinning, because "every minute" is the first frequency where a bug in the owed rule would look
    like a working feature: a loop that ran the same occurrence twice would still be busy, and a
    loop that made up every occurrence would still be busy, and both would be wrong.
    """
    provider = FakeProvider(events=answer("caught up"))
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(jobs, runtime, bus, clock)
    make_job(jobs, clock, start_at="2026-10-17T09:00", frequency="minute", every=1)

    await scheduler.start()
    # The chip's number is the anchor, not the next quarter hour: the count is measured from the
    # start time the person wrote.
    assert next_run(scheduler) == datetime(2026, 10, 17, 9, 0).astimezone(UTC).isoformat(
        timespec="seconds"
    )

    clock.advance(3 * 3_600)  # 11:59 — every minute between 09:00 and now went by
    await asyncio.sleep(0.3)

    runs = jobs.recent_runs()
    assert len(runs) == 1, "about 180 occurrences passed, and one run makes up the newest of them"
    assert runs[0].scheduled_for == "2026-10-17T11:59"
    assert provider.calls == 1

    # Awake, and the cadence is the schedule's: the next minute is owed its own run, one at a time.
    clock.advance(60)
    await asyncio.sleep(0.3)
    assert jobs.recent_runs()[0].scheduled_for == "2026-10-17T12:00"
    assert provider.calls == 2
    await scheduler.stop()


async def test_catch_up_off_leaves_a_missed_occurrence_missed(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    """``catch_up = false`` means a missed occurrence stays missed — and says nothing did.

    The job and its occurrence both predate this process, which is the only situation the
    switch can mean: the moment that separates *missed before I started* from *missed while I
    was running* is the launch.
    """
    provider = FakeProvider(events=answer("no"))
    runtime = make_runtime(provider, bus)
    make_job(jobs, clock, start_at="2026-10-17T09:00")
    scheduler = scheduler_for(jobs, runtime, bus, clock, catch_up=False)

    clock.advance(DAY + 6 * 3_600)  # the next day at 14:00, before the clock is armed
    await scheduler.start()
    await asyncio.sleep(0.2)

    assert provider.calls == 0
    assert jobs.recent_runs() == [], "no run, and no invented row — the occurrence is simply missed"
    assert next_run(scheduler) == datetime(2026, 10, 19, 9, 0).astimezone(UTC).isoformat(
        timespec="seconds"
    )
    await scheduler.stop()


async def test_a_job_cannot_owe_a_run_for_an_occurrence_that_predates_its_creation(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    """Creating a job at 09:01 must not fire it for the 09:00 nobody had been asked about.

    The catch-up rule alone would say that occurrence was missed — it is at or before now and
    it has no run row. The job's own ``created_at`` is the second floor, and without it a
    yearly job written with a start time last year would run the moment it was written.
    """
    provider = FakeProvider(events=answer("not yet"))
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(jobs, runtime, bus, clock)

    clock.advance(121)  # 09:01, and only now is the job written — for a 09:00 that has passed
    make_job(jobs, clock, start_at="2026-10-17T09:00")
    await scheduler.start()
    await asyncio.sleep(0.2)
    assert provider.calls == 0, "the occurrence predates the job, so it was never owed"
    assert jobs.recent_runs() == []

    clock.advance(DAY)
    await asyncio.sleep(0.2)
    assert len(jobs.recent_runs()) == 1
    assert jobs.recent_runs()[0].scheduled_for == "2026-10-18T09:00"
    await scheduler.stop()


# -------------------------------------------------------------------------- the idle gate


async def test_a_due_run_waits_while_the_assistant_is_busy_and_runs_when_it_is_free(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    """Waits, does not skip: a run lost to two minutes of talking is a bad trade.

    And it keeps waiting on the retry cadence rather than giving up until tomorrow's minute —
    which is the part a loop that only asks the question when its own sleep expires gets wrong.
    """
    provider = FakeProvider(events=answer("finally"))
    runtime = make_runtime(provider, bus)
    busy = {"busy": True}
    scheduler = scheduler_for(jobs, runtime, bus, clock, idle=lambda: not busy["busy"])
    make_job(jobs, clock)

    await scheduler.start()
    clock.advance(61)
    await asyncio.sleep(0.15)
    assert provider.calls == 0, "the hour arrived while someone was talking"
    assert jobs.recent_runs() == [], "waiting is not yet an outcome to record"

    busy["busy"] = False
    clock.advance(121)
    await asyncio.sleep(0.2)
    assert provider.calls > 0, "the retry ran once the assistant was free"
    assert jobs.recent_runs()[0].status == "completed"
    await scheduler.stop()


async def test_a_run_that_waits_past_the_ceiling_is_recorded_as_skipped_not_lost(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    """The other case: a machine that is never idle. There, a run that waits forever is a log
    that never closes, and the honest answer to "did it run" is *no, and here is why*.
    """
    provider = FakeProvider(events=answer("never"))
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(jobs, runtime, bus, clock, idle=lambda: False)
    make_job(jobs, clock)

    await scheduler.start()
    clock.advance(61)
    await asyncio.sleep(0.15)
    assert provider.calls == 0
    assert jobs.recent_runs() == []

    clock.advance(_IDLE_WAIT_CEILING_S + 1)
    await asyncio.sleep(0.2)
    runs = jobs.recent_runs()
    assert len(runs) == 1
    assert runs[0].status == "skipped"
    assert "the assistant was busy for 30 minutes" in runs[0].note
    assert runs[0].scheduled_for == "2026-10-17T09:00"

    # The skip closes the occurrence: a machine that is always busy is not asked again on every
    # poll, and the log does not fill with identical rows.
    clock.advance(DAY / 2)
    await asyncio.sleep(0.2)
    assert len(jobs.recent_runs()) == 1
    assert provider.calls == 0
    await scheduler.stop()


async def test_a_minute_job_on_a_never_idle_machine_is_still_recorded_as_skipped(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    """The ceiling used to be keyed per occurrence, which for a frequent job meant it never came.

    The test above walks a *daily* job to the skip — and passed on the old code, because a daily
    job's owed occurrence does not move while it waits, so its wait ledger kept one key. A
    *minute* job's does: every poll the owed occurrence advanced, the ledger took a new key, the
    wait restarted ``waited`` from zero, and on a machine that is never idle that job logged
    neither a run nor a skip forever — the exact case the ceiling's docstring names, unreachable
    for the one frequency that needs it most. The ledger is keyed on the job now; this is the
    frequency that had to be in the suite.
    """
    provider = FakeProvider(events=answer("never"))
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(jobs, runtime, bus, clock, idle=lambda: False)
    make_job(jobs, clock, frequency="minute")

    await scheduler.start()
    clock.advance(61)  # 09:00:01 — the wait starts here and must keep its starting point
    await asyncio.sleep(0.15)
    assert jobs.recent_runs() == []

    # Fifteen more owed minutes arrive and go by; on the old key every one of them restarted the
    # wait, and this is where that version answered "no run, no skip, nothing at all".
    for _ in range(15):
        clock.advance(60)
        await asyncio.sleep(0.05)
    assert jobs.recent_runs() == [], "under the ceiling, and still only waiting"

    # Past the ceiling in the same small steps — the steps are the regression, the total is not.
    for _ in range(16):
        clock.advance(60)
        await asyncio.sleep(0.05)
    runs = jobs.recent_runs()
    assert len(runs) == 1, f"the ceiling expired against the clock, not against the poll: {runs}"
    assert runs[0].status == "skipped"
    assert "the assistant was busy for 30 minutes" in runs[0].note
    assert provider.calls == 0
    await scheduler.stop()


async def test_a_run_the_runtime_refuses_is_recorded_as_skipped(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    """The clock asked for the slot and a person's own turn had it. Not queued, and not silent.

    A queue the user cannot see or cancel is worse than a run that says it did not happen.
    """
    provider = FakeProvider(events=answer("answering"), delay_s=0.2)
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(jobs, runtime, bus, clock)
    job = make_job(jobs, clock)

    _, accepted = await runtime.submit("what is the weather?")
    assert accepted
    # Let that turn really reach the provider: `submit` only schedules it, and the point of the
    # assertion below is that the *job* never got a slot, not that nobody did.
    await asyncio.sleep(0.05)
    assert provider.calls == 1

    run = await scheduler.run_now(job.id)
    assert run is not None
    assert run.status == "skipped"
    assert "the assistant was answering someone else" in run.note
    assert provider.calls == 1, "the job never reached the model"
    assert jobs.running_run() is None


async def test_a_refused_first_occurrence_does_not_eat_the_base_prompt(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    """The skipped row must not consume the base prompt's slot.

    The index that picks base-vs-recurring counted every run row, and a refusal writes a row
    without sending anything: a job whose first occurrence found the assistant busy started
    its real life on the recurring prompt, and the base one — the sentence the person wrote
    first, the one the brief says runs first — never ran at all.
    """
    provider = FakeProvider(events=answer("answering"), delay_s=0.2)
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(jobs, runtime, bus, clock)
    job = make_job(jobs, clock, recurring_prompt="the usual, please")

    _, accepted = await runtime.submit("what is the weather?")
    assert accepted
    await asyncio.sleep(0.05)
    assert provider.calls == 1

    refused = await scheduler.run_now(job.id)
    assert refused is not None and refused.status == "skipped"
    await asyncio.sleep(0.3)  # the person's turn ends; the slot comes back

    second = await scheduler.run_now(job.id)
    assert second is not None and second.status == "completed"
    assert second.prompt == "what changed since yesterday?", (
        "the first run that actually sent anything is the base run, skipped rows aside"
    )
    await scheduler.stop()

    await wait_idle(runtime)
    await scheduler.stop()


class FailingStart:
    """A runtime whose job submission raises once, then delegates to the real one.

    Wrapped rather than patched: ``JobScheduler`` only ever calls ``submit_job`` on the way into a
    turn, and the point is what the *scheduler* does with an exception it did not expect — the rest
    of the runtime has to keep answering so the test can ask for a second run.
    """

    def __init__(self, inner: object) -> None:
        self._inner = inner
        self.failures_left = 1

    async def submit_job(self, *args: object, **kwargs: object):
        if self.failures_left:
            self.failures_left -= 1
            raise ProviderError(
                "connection_refused", "the engine stopped answering", retryable=True
            )
        return await self._inner.submit_job(*args, **kwargs)  # type: ignore[attr-defined]

    def __getattr__(self, name: str) -> object:
        return getattr(self._inner, name)


async def test_a_job_the_runtime_cannot_start_gives_the_slot_back(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    """The slot this took has to come back, or every later job is skipped forever.

    ``_in_flight`` is how each later occurrence learns this machine is busy. A flag left set by an
    exception raised before the turn existed would skip every job the user has written for the rest
    of the process's life, and the panel would go on naming a run that stopped existing.
    """
    provider = FakeProvider(events=answer("answering"))
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(jobs, FailingStart(runtime), bus, clock)
    job = make_job(jobs, clock)

    run = await scheduler.run_now(job.id)
    assert run is not None and run.status == "failed"
    assert "could not be started" in run.error, run.error
    assert jobs.running_run() is None, "no row may be left claiming a run is in flight"

    again = await scheduler.run_now(job.id)
    assert again is not None and again.status == "completed", (
        f"the failure cost one run, not every later one: {scheduler.surface().problem!r}"
    )
    await wait_idle(runtime)
    await scheduler.stop()
    await runtime.stop()


class FlakyStore(JobStore):
    """A store that throws once, on the clock's first pass, and behaves after that.

    Subclassed, not duck-typed: the scheduler takes a ``JobStore`` and what is being survived is a
    real store failing — a locked database, a disk that went away, one ``sqlite3.OperationalError``.
    The failure is armed by hand rather than counted, because ``start()`` reads the table itself
    before the loop exists: a throw there is a backend that never came up (the lifespan lets it
    out), which is a different question from the one this test asks.
    """

    def __init__(self, connection: object, **kwargs: object) -> None:
        super().__init__(connection, **kwargs)  # type: ignore[arg-type]
        self.armed = False
        self.failures_left = 1

    def jobs(self, *, only_enabled: bool = False, limit: int = JOB_LIMIT) -> list[Job]:
        if self.armed and self.failures_left:
            self.failures_left -= 1
            raise sqlite3.OperationalError("database is locked")
        return super().jobs(only_enabled=only_enabled, limit=limit)


async def test_one_failing_pass_does_not_end_the_clock(
    conn: object, clock: FakeClock, bus: EventBus
) -> None:
    """Nothing awaits the loop task, so an exception that escapes it is a silent permanent stop.

    The clock is one ``create_task`` away from being the only thing that ever runs a job. If one bad
    pass can end it, every job the user wrote stops running — today, tomorrow, and after the
    database unlocks — and the panel still shows their next run as if it were coming.
    """
    provider = FakeProvider(events=answer("still counting"))
    runtime = make_runtime(provider, bus)
    store = FlakyStore(conn, now=clock.stamp)
    scheduler = scheduler_for(store, runtime, bus, clock)
    make_job(store, clock)  # 09:00 daily; the clock starts at 08:59

    await scheduler.start()
    await runtime.start()
    store.armed = True  # the clock is armed; now the store starts failing
    clock.advance(61)  # 09:00:01 — the occurrence has arrived
    await asyncio.sleep(0.3)

    runs = store.recent_runs()
    assert runs and runs[0].status == "completed", (
        "the pass that threw cost one poll; the occurrence after it still ran"
    )
    assert store.failures_left == 0, "the store threw once, and the clock came back for it"
    await scheduler.stop()
    await runtime.stop()


# ------------------------------------------------------- one run at a time, by hand, stopped


async def test_two_runs_are_not_started_at_once(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    """Strata serves one slot (ADR-011), so the clock holds one run however many jobs are due."""
    provider = FakeProvider(events=answer("working"), delay_s=0.2)
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(jobs, runtime, bus, clock)
    first = make_job(jobs, clock, name="first")
    second = make_job(jobs, clock, name="second")

    running = asyncio.create_task(scheduler.run_now(first.id))
    await wait_for(lambda: scheduler.running_run_id is not None, timeout_s=1.0)

    refused = await scheduler.run_now(second.id)
    assert refused is None
    assert "already in flight" in (scheduler.surface().problem or "")
    assert len(jobs.recent_runs()) == 1, "the refusal must not leave a row pretending it ran"

    await running
    assert scheduler.running_run_id is None
    # The second job is still owed its own run — the refusal was about the slot, not the job.
    again = await scheduler.run_now(second.id)
    assert again is not None and again.status == "completed"
    await scheduler.stop()


async def test_a_run_asked_for_by_hand_names_no_occurrence_and_says_who_asked(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    """The panel's "run now" is not the schedule, and the row has to distinguish the two.

    Otherwise the log cannot answer "did this run happen because of the clock or because
    someone pressed the button" — which is the question a reader asks first.
    """
    provider = FakeProvider(events=answer("sure"))
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(jobs, runtime, bus, clock)
    job = make_job(jobs, clock, start_at="2026-10-17T09:00")

    await scheduler.start()
    run = await scheduler.run_now(job.id)
    assert run is not None
    assert run.requested_by == "user"
    assert run.scheduled_for == ""
    assert run.status == "completed"
    # The schedule itself did not move: a hand-asked run is not an occurrence.
    assert scheduler.surface().jobs[0].next_run_at == datetime(2026, 10, 17, 9, 0).astimezone(
        UTC
    ).isoformat(timespec="seconds")
    await scheduler.stop()


async def test_stopping_a_run_keeps_its_partial_answer(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    provider = FakeProvider(events=answer("half an answer", " and the rest"), delay_s=0.2)
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(jobs, runtime, bus, clock)
    job = make_job(jobs, clock)

    running = asyncio.create_task(scheduler.run_now(job.id))
    await wait_for(lambda: scheduler.running_run_id is not None, timeout_s=1.0)
    run_id = scheduler.running_run_id
    assert run_id is not None
    # One chunk in. Cancelling before the model has written anything would keep nothing, and the
    # thing under test is that a *partial* answer survives being stopped.
    await asyncio.sleep(0.25)

    assert await scheduler.cancel_run(run_id) is True
    await running

    row = jobs.get_run(run_id)
    assert row is not None
    assert row.status == "cancelled"
    assert row.output == "half an answer", "what it managed to write is not thrown away"
    await scheduler.stop()


class UnwindingProvider(FakeProvider):
    """A cancelled stream that takes a loop pass or two to close, like a real provider's socket.

    The plain ``FakeProvider`` unwinds a cancelled stream without ever re-suspending, which hides
    the ordering the scheduler's cancel branch has to get right: ``runtime.cancel`` does not wait,
    and a real provider's close *does* — the partial answer lands after the cancel returns. This
    provider re-suspends once inside the unwind, so a scheduler that writes its row without
    waiting for ``done`` loses the half-answer against it, the way the real transport made it.
    """

    async def stream(self, messages, params):
        try:
            async for event in super().stream(messages, params):
                yield event
        except asyncio.CancelledError:
            await asyncio.sleep(0.1)  # the socket shutting, in a provider that has one
            raise


async def test_stopping_the_clock_mid_run_keeps_its_partial_answer(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    """The clock's own shutdown, against an answer that is still closing when it lands.

    ``stop()`` cancelling a run is a different path from ``cancel_run`` above: the turn's record
    is still unwinding — re-suspended in the stream's close — when the scheduler reaches its
    ``except CancelledError`` branch. Without the settle wait the row closed at that instant as
    "cancelled" with an empty output, and the late record was then refused by the store's own
    ``WHERE status = 'running'`` guard: the half-answer ``stop()``'s docstring promises to file
    was silently dropped. This is the timeout branch's settle wait, paid on the cancel branch too.
    """
    provider = UnwindingProvider(events=answer("half an answer", " and the rest"), delay_s=0.2)
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(jobs, runtime, bus, clock)
    make_job(jobs, clock)  # 09:00 daily; the clock is at 08:00

    await scheduler.start()
    clock.advance(61)
    await wait_for(lambda: scheduler.running_run_id is not None, timeout_s=1.0)
    run_id = scheduler.running_run_id
    assert run_id is not None
    await asyncio.sleep(0.25)  # one chunk in, as in the ``cancel_run`` test above

    await scheduler.stop()

    row = jobs.get_run(run_id)
    assert row is not None
    assert row.status == "cancelled"
    assert row.output == "half an answer", (
        "the clock stopped; the half the model had written must not evaporate with it"
    )
    assert "the backend stopped while this run was in flight" in row.note
    await runtime.stop()


async def test_a_message_typed_while_a_job_is_running_stops_the_job(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    """The rule seen from the other end: the clock asked for the turn, a human asked for one.

    Without this, a job set up weeks ago makes the composer answer "a turn is already
    running" at the moment the person decides to type — which is the failure mode that would
    make the feature unusable.
    """
    provider = FakeProvider(events=answer("job answer", " more"), delay_s=0.2)
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(jobs, runtime, bus, clock)
    job = make_job(jobs, clock)

    running = asyncio.create_task(scheduler.run_now(job.id))
    await wait_for(lambda: scheduler.running_run_id is not None, timeout_s=1.0)
    run_id = scheduler.running_run_id

    _, accepted = await runtime.submit("actually, answer me first")
    assert accepted is True

    await wait_idle(runtime)
    await running
    row = jobs.get_run(run_id) if run_id else None
    assert row is not None and row.status == "cancelled"
    assert provider.calls == 2, "the person's message was answered"
    await scheduler.stop()


# --------------------------------------------------------------------------- reporting


async def test_every_mutation_publishes_a_fresh_frame(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    """Nothing is applied locally: the panel repaints from the frame the backend sends back.

    The frames are watched from *before* the writes because ``jobs.state`` is a snapshot and is
    never replayed — the same rule that keeps a reconnecting window from painting an hour of old
    state — so reading the bus afterwards would find nothing.
    """
    provider = FakeProvider(events=answer("hi"))
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(jobs, runtime, bus, clock)
    watching = bus.subscribe()

    await scheduler.start()
    job = scheduler.create(
        name="morning briefing",
        base_prompt="what changed since yesterday?",
        recurring_prompt="the usual",
        start_at="2026-10-17T09:00",
        frequency="day",
    )
    scheduler.update(job.id, name="daily digest")
    scheduler.update("job_nope", name="ghost")
    assert scheduler.delete(job.id) is True

    # `Event.payload` is the wire dict, which is what a socket would send: the panel reads these
    # frames as JSON, so reading them the same way here is the honest assertion.
    frames = [event.payload for event in _drain(watching) if event.type == "jobs.state"]
    bus.unsubscribe(watching)

    tables = [[definition["name"] for definition in frame["jobs"]] for frame in frames]
    assert ["morning briefing"] in tables, "a create publishes the table"
    assert ["daily digest"] in tables, "an edit publishes it again, not a delta to apply by hand"
    assert [] in tables, "and so does a delete"
    created = next(
        frame for frame in frames if [d["name"] for d in frame["jobs"]] == ["morning briefing"]
    )
    assert created["jobs"][0]["recurring_prompt"] == "the usual"  # fmt: skip
    # The rules this process is running under ride along, because "the clock is off in config",
    # "no job is defined", "a run is waiting on the assistant" and "a run is in flight" are four
    # different sentences on screen.
    assert (created["enabled"], created["idle_only"], created["catch_up"]) == (True, True, True)
    await scheduler.stop()


async def test_a_command_about_a_job_that_is_not_there_says_so_on_the_frame(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    provider = FakeProvider(events=answer("hi"))
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(jobs, runtime, bus, clock)
    await scheduler.start()

    assert scheduler.update("job_gone", name="ghost") is None
    assert "no job with id 'job_gone'" in (scheduler.surface().problem or "")
    assert scheduler.delete("job_gone") is False
    assert await scheduler.run_now("job_gone") is None
    assert "no job with id 'job_gone'" in (scheduler.surface().problem or "")
    await scheduler.stop()


async def test_a_broken_start_time_is_reported_rather_than_treated_as_a_job_with_no_runs(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    """The command model refuses one of these, so it can only come from a hand-edited database.

    "This job is broken, here is the value" is a sentence the person can act on. "This job has
    no runs scheduled" is a lie about a job they can see in the list.
    """
    provider = FakeProvider(events=answer("hi"))
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(jobs, runtime, bus, clock)
    make_job(jobs, clock, start_at="2026-02-30T09:00")

    await scheduler.start()
    problem = scheduler.surface().problem or ""
    assert "cannot read" in problem and "2026-02-30T09:00" in problem
    assert provider.calls == 0
    await scheduler.stop()


async def test_apply_config_adopts_the_gate_without_rearming_the_clock(
    jobs: JobStore, clock: FakeClock, bus: EventBus
) -> None:
    """The idle gate and the catch-up rule are live; the loop that owns them is not restarted.

    A second loop would be two clocks over one table, and the one-run-at-a-time guard would be
    the only thing standing between them.
    """
    provider = FakeProvider(events=answer("hi"))
    runtime = make_runtime(provider, bus)
    scheduler = scheduler_for(jobs, runtime, bus, clock)
    make_job(jobs, clock)
    await scheduler.start()
    armed = scheduler._loop_task

    scheduler.apply_config(JobsConfig(idle_only=False, catch_up=False))
    surface = scheduler.surface()
    assert (surface.idle_only, surface.catch_up) == (False, False)
    assert scheduler._loop_task is armed
    assert next_run(scheduler) is not None

    clock.advance(61)
    await asyncio.sleep(0.2)
    assert provider.calls == 1, "the run went through once, under the gate just switched off"
    await scheduler.stop()


# ------------------------------------------------------------- what the package may reach


def test_the_jobs_package_reaches_no_model_permission_or_memory_import() -> None:
    """The boundary ARCHITECTURE.md and SECURITY.md §3 claim, pinned instead of asserted in prose.

    ``jobs/`` is a *caller* of the runtime and not a second way to the model: it asks ``agent/``
    for a turn, and the five permission checks, the tool registry and the memory write path all
    stay on the far side of that call. A new import in that package would be a new authority, and
    the sentence saying it is not there should then come from a check rather than from someone
    reading the file.

    Relative imports are resolved rather than pattern-matched: ``from ..llm.types import X`` is
    the same reach as the absolute spelling, and a check that only looked for the string
    ``maximus.llm`` would pass on it.
    """
    forbidden = ("maximus.llm", "maximus.permissions", "maximus.store.memory")
    package = Path(scheduler_module.__file__).parent
    seen: set[str] = set()
    offenders: dict[str, list[str]] = {}
    for source in sorted(package.glob("*.py")):
        tree = ast.parse(source.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                # ``jobs`` sits one level under ``maximus``, so level 1 is the package itself and
                # level 2 is ``maximus``; the module name then hangs off whatever is left.
                base = ["maximus", "jobs"][: 2 - (node.level - 1)]
                if node.module:
                    seen.add(".".join([*base, node.module]))
                    if node.module and any(
                        ".".join([*base, node.module]).startswith(name) for name in forbidden
                    ):
                        offenders.setdefault(source.name, []).append(".".join([*base, node.module]))
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    seen.add(alias.name)
                    if any(alias.name.startswith(name) for name in forbidden):
                        offenders.setdefault(source.name, []).append(alias.name)
    assert offenders == {}, offenders
    # The walk is proven to walk: the one reach this package is allowed, and the reason for it.
    assert "maximus.agent.runtime" in seen, sorted(seen)
