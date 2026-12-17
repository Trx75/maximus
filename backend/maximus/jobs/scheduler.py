"""When a job runs — and whether now is allowed to be one of those times.

``recurrence.py`` answers "when does this schedule repeat". This answers the two questions that
are not arithmetic: whether the assistant may be interrupted to run it, and what to do about an
occurrence that arrived while nobody was awake. The store answers a third, and answering it from
the store rather than from memory is the design of this file: *has this occurrence already run* is
a question the ``job_runs`` table can answer after a restart, a crash and an edit to the schedule.

The loop is one rule, stated once:

    for every enabled job, take its most recent occurrence at or before now; if no run row
    started after it, that occurrence is owed, so run it.

Everything else follows from that sentence, including the catch-up a desktop machine needs. It
replaces the "plan a catch-up at startup, then watch the clock" split the dream scheduler uses,
and it is worth the rewrite because there are many jobs here rather than one schedule: the same
rule covers an occurrence that passed while the machine slept, one that passed while *another*
job held the inference slot, and one the clock overslept by a poll — with no separate path that
can drift out of agreement with the scheduled one.

Three things this deliberately does not do:

* **It does not take the inference slot from a person.** A job turn never preempts anything
  (``TurnRuntime.submit_job`` refuses), and when the clock arrives while an answer is streaming,
  the run waits and retries. The reverse holds in ``TurnRuntime.submit``: a message typed while a
  job is running stops that job. The clock asked for the turn; a human asked for one.
* **It does not run a job with more permission than a typed turn has.** A job turn goes through
  the same tool registry and the same approval cards (SECURITY.md §3). A scheduled prompt that
  needs a shell command raises the same card a typed one would — and if nobody is there to answer
  it, the run ends with the refusal in its ``error`` column, which is the honest outcome rather
  than a silent one.
* **It does not make up every missed occurrence.** Only the most recent one, once. A machine
  asleep for a week with a daily job gets one run, not seven, because seven identical prompts
  against a single-slot server is a queue nobody asked for — and the note on the row says which
  occurrence it covers. The rule is stated in occurrences, not in units, so it costs nothing to
  add the sub-day ones: a machine asleep for an hour with an every-minute job also gets one run,
  not sixty.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from ..agent.runtime import TurnRecord, TurnRuntime
from ..clock import AppClock
from ..config import JobsConfig
from ..events import JobSurface
from ..server.bus import EventBus
from .recurrence import describe_interval, format_clock, previous_occurrence

if TYPE_CHECKING:
    from ..store.jobs import Job, JobRunRecord, JobStore

log = logging.getLogger("maximus.jobs")

#: How long to wait before asking again when an occurrence arrives and the assistant is busy.
#: The same compromise dream mode makes: long enough that polling an idle check is not a job of
#: its own, short enough that a run is not lost to two minutes of someone talking.
_IDLE_RETRY_S = 120.0

#: How long a due run may go on waiting for the assistant to be idle before it is recorded as
#: skipped. Waiting is right for a conversation that outlasts a schedule and wrong for a machine
#: that is *always* busy, and the second case is the one where a run log that never closes stops
#: answering "did it run". Thirty minutes is a conversation someone is having; past that, the
#: honest answer is no.
_IDLE_WAIT_CEILING_S = 1_800.0

#: How often the clock re-reads the job table. A poll, not a job: it is the longest a newly
#: created job can wait before the clock notices it, and the cost is one query and one comparison.
_SCHEDULE_POLL_S = 30.0

#: What "interrupted" says in a run row left by a process that is no longer here.
_INTERRUPTED = "the process that started this run is gone; the schedule continues"

#: How late a run has to be before its row says so. A run that starts eleven seconds after the
#: minute it was scheduled for is a run that started on time; one that starts forty minutes late
#: is a catch-up, and the person reading the log the next morning should be able to tell.
_LATE_NOTE_S = 180.0

#: How long a stopped job turn is given to write its own record. The turn's unwinding is local
#: work — file the answer, publish the terminal event — so this is generous, and the row is
#: written by hand if it does not arrive.
_SETTLE_TIMEOUT_S = 5.0

#: How a turn's outcome becomes a run status. The words differ because they answer different
#: questions: a turn *completes*, a run *completed*.
_OUTCOME_TO_STATUS = {"complete": "completed", "cancelled": "cancelled", "failed": "failed"}


def _as_utc(value: str) -> datetime | None:
    """Read one of the store's timestamps as an aware UTC time.

    ``now_iso`` writes a ``Z`` suffix, which ``fromisoformat`` only accepts from 3.11 on; the
    replacement is for the interpreter this build may be running on, not a guess about the bytes.
    Anything unparseable returns ``None``, and the caller treats that as "no record" — the safe
    direction, because a run that is not owed costs nothing while a run that should have happened
    and did not is the failure this feature exists to prevent.
    """
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


class JobScheduler:
    """The clock, the idle gate, and the one run at a time."""

    def __init__(
        self,
        *,
        jobs: JobStore,
        runtime: TurnRuntime,
        config: JobsConfig,
        bus: EventBus | None = None,
        idle_probe: Callable[[], bool] | None = None,
        now: Callable[[], datetime] | None = None,
        to_utc: Callable[[datetime], datetime] | None = None,
        poll_s: float = _SCHEDULE_POLL_S,
        idle_retry_s: float = _IDLE_RETRY_S,
    ) -> None:
        self._store = jobs
        self._runtime = runtime
        self._config = config
        self._bus = bus
        # "Is anything else using the assistant?" is somebody else's question: the runtime knows
        # about turns, the voice pipeline knows about the microphone. The scheduler only asks,
        # which is also what lets a test answer "busy" without building either.
        self._idle_probe = idle_probe or (lambda: True)
        # The clock is a parameter for the same reason the idle probe is. Every interesting
        # question here has a date in it — "did the 09:00 run happen, and what happened when the
        # machine was off at 09:00" — and a test that cannot say what time it is can only answer
        # by waiting until 09:00.
        self._now = now or datetime.now
        # The other half of that injection, and the reason a job anchored at `09:00` means one
        # instant and not another: a naive wall time from `_now`'s clock is turned into an instant
        # by the same clock. The default is the call this line used to be — `astimezone(UTC)`,
        # which asks the operating system — and it is only right when `_now` is also the
        # operating system's answer.
        #
        # Which is why it is a constructor parameter and not only something `apply_clock` sets.
        # `serve()` hands a scheduler `now=clock.now` for a `[clock].timezone` that is already in
        # force at launch, and a settings patch that writes the *same* zone back is not a move —
        # `AppClock.apply` says so — so `apply_clock` never runs on that launch. Handing only the
        # wall half then leaves the two halves reading different zones: the due-check compares a
        # run row stamped in real UTC against an occurrence converted by the machine's zone, and a
        # job that just ran looks like it never did. Measured on this machine 2026-11-01 with
        # `[clock].timezone = "UTC+05:00"`: one extra run per 30 s poll for four hours.
        self._to_utc: Callable[[datetime], datetime] = to_utc or (lambda wall: wall.astimezone(UTC))
        self._poll_s = poll_s
        # How long the idle gate sleeps before asking again. A parameter for the same reason the
        # clock is one: the wait is measured in minutes in production and has to be measurable in
        # milliseconds in a test, and the *policy* around it — wait, retry, and eventually record a
        # skip rather than lose the run silently — is what is under test.
        self._idle_retry_s = idle_retry_s
        self._loop_task: asyncio.Task[None] | None = None
        self._next_run: datetime | None = None
        self._published_run: datetime | None = None
        #: The run this process is executing, if any. Both ids are kept: the panel cancels by run
        #: id, and the runtime cancels by turn id.
        self._running_run_id: str | None = None
        self._running_turn_id: str | None = None
        self._in_flight = False
        #: Occurrence the clock is currently waiting on the assistant for, and since when.
        self._waiting_for: str = ""
        self._waiting_since: datetime | None = None
        #: When this process armed the clock. ``[jobs].catch_up = false`` means "make up nothing
        #: that was already missed before I started", which is only expressible against a moment.
        self._started_at: datetime | None = None
        self._problems: list[str] = []
        self._note = ""
        self._stopped = False

    # --------------------------------------------------------------------- lifecycle

    async def start(self) -> None:
        """Close the corpses of interrupted runs, then arm the clock if it is switched on.

        ``abandon_interrupted`` runs before anything reads ``running_run()``: a ``running`` row
        left by a killed process would otherwise claim a run is in flight forever, and the panel
        would show a job nobody is running while refusing to start a new one.
        """
        corpses = self._store.abandon_interrupted(reason=_INTERRUPTED)
        if corpses:
            log.warning(
                "jobs: closed %d interrupted run(s) left by an earlier process (%s)",
                len(corpses),
                ", ".join(corpses[:3]),
            )
        self._recompute()
        defined = self._store.jobs()
        if not self._config.enabled:
            log.info(
                "jobs: off ([jobs].enabled = false) — no clock armed, %d job(s) defined",
                len(defined),
            )
            self._publish_state()
            return
        if not any(job.enabled for job in defined):
            log.info(
                "jobs: clock armed, no job defined yet — "
                "the Jobs panel is where the first one is written"
            )
            self._publish_state()
            return
        self._stopped = False
        self._started_at = self._now()
        self._ensure_loop()
        log.info(
            "jobs: armed for %d job(s), %s, %s",
            sum(1 for job in defined if job.enabled),
            "idle-only" if self._config.idle_only else "regardless of idle",
            "catching up missed occurrences" if self._config.catch_up else "no catch-up",
        )
        self._publish_state()

    async def stop(self) -> None:
        """Stop the clock and release any run in flight.

        The turn is cancelled first: a run mid-model-call should stop at its next stream chunk,
        and its partial answer is filed in its run row either way. The loop task is cancelled
        after, which is what lands in ``_execute``'s cancellation branch when the run was started
        by the clock rather than by a person.
        """
        self._stopped = True
        if self._running_turn_id is not None:
            await self._runtime.cancel(self._running_turn_id, reason="system")
        if self._loop_task is not None and not self._loop_task.done():
            self._loop_task.cancel()
            await asyncio.gather(self._loop_task, return_exceptions=True)
        self._loop_task = None

    def apply_config(self, config: JobsConfig) -> None:
        """Adopt a new ``[jobs]`` block.

        The idle gate, the catch-up rule and both limits are live: none of them grants a
        capability, and someone watching a run wait should be able to change how long it waits.
        ``enabled`` is refused by ``settings.py`` before it reaches here, for the same reason
        ``[dream].enabled`` is — the clock is armed at launch, and a settings patch that could arm
        a background caller of the model would be a capability switch whose weakest part is its own
        interface. A run already in flight keeps the ceiling it started with, which is the rule a
        streaming turn applies to its own parameters.
        """
        self._config = config
        self._recompute()
        self._ensure_loop()
        self._publish_state()

    def apply_clock(self, clock: AppClock) -> None:
        """Adopt a new app clock, and work out every job's next occurrence again.

        Every anchor in the ``jobs`` table is a wall-clock string a person typed into a date
        control, and the instant it means is decided by the clock this process reads. Leaving
        ``_next_run`` alone across a zone change would keep the panel printing a next run computed
        from a zone that stopped being this process's zone a moment ago, and the due-check below
        would compare an occurrence against timestamps the other clock converted. So the whole
        schedule is recomputed against the new one, which is the same act ``apply_config``
        performs for a changed limit.

        A run already in flight keeps the occurrence it started on: it was owed by the old clock,
        and re-deriving it would either drop a run the machine already owed or invent one it did
        not.
        """
        self._now = clock.now
        self._to_utc = clock.instant
        self._recompute()
        self._ensure_loop()
        self._publish_state()

    # ------------------------------------------------------------------ job definitions
    #
    # The scheduler is the only writer of the ``jobs`` table. Not a rule for its own sake: the
    # clock's whole state is derived from that table, so a mutation that could skip it is a way
    # for the panel to show a next run the clock has no intention of honouring.

    def create(
        self,
        *,
        name: str,
        base_prompt: str,
        recurring_prompt: str,
        start_at: str,
        frequency: str,
        every: int = 1,
    ) -> Job:
        job = self._store.create_job(
            name=name,
            base_prompt=base_prompt,
            recurring_prompt=recurring_prompt,
            start_at=start_at,
            frequency=frequency,  # type: ignore[arg-type]
            every=every,
        )
        recurring = (
            f"{len(job.recurring_prompt)} char(s)"
            if job.recurring_prompt
            else "none (base prompt every time)"
        )
        log.info(
            "jobs: %r created — %s from %s, base prompt %d char(s), recurring prompt %s",
            job.name,
            describe_interval(job.frequency, job.every),
            job.start_at,
            len(job.base_prompt),
            recurring,
        )
        self._after_mutation()
        return job

    def update(self, job_id: str, **changes: object) -> Job | None:
        job = self._store.update_job(job_id, **changes)
        if job is None:
            self._note = f"no job with id {job_id!r}"
            self._publish_state()
            return None
        log.info(
            "jobs: %r updated — %s from %s, %s",
            job.name,
            describe_interval(job.frequency, job.every),
            job.start_at,
            "enabled" if job.enabled else "disabled",
        )
        self._after_mutation()
        return job

    def delete(self, job_id: str) -> bool:
        job = self._store.get_job(job_id)
        if not self._store.delete_job(job_id):
            self._note = f"no job with id {job_id!r}"
            self._publish_state()
            return False
        # The run log goes with it, by cascade. Deleting a job is a real delete (SECURITY.md §6),
        # and a run row naming a job that no longer exists is a record of something the user has
        # asked not to keep.
        log.info(
            "jobs: %r deleted, with its %d recorded run(s)",
            job.name if job else job_id,
            self._store.run_count(job_id),
        )
        self._after_mutation()
        return True

    def _after_mutation(self) -> None:
        self._recompute()
        # A job written in the panel arms the clock on the spot. "Create a job and restart to get
        # a job" is a button that does not do what it says — the same reasoning dream mode applies
        # to a schedule set in the settings panel.
        self._ensure_loop()
        self._publish_state()

    # ----------------------------------------------------------------------- requests

    async def run_now(self, job_id: str, *, requested_by: str = "user") -> JobRunRecord | None:
        """Run one job immediately, whether or not the clock is armed.

        ``None`` when a run is already in flight, and the refusal is said out loud on the bus
        rather than left to look like it was carried out. An explicit request is not the schedule:
        switching jobs off stops the clock, it does not make "run it now" a command that silently
        does nothing.
        """
        job = self._store.get_job(job_id)
        if job is None:
            self._note = f"no job with id {job_id!r}"
            log.info("jobs: run refused — %s", self._note)
            self._publish_state()
            return None
        if self._in_flight:
            self._note = "a job run is already in flight; this one was not started"
            log.info("jobs: run of %r refused — %s", job.name, self._note)
            self._publish_state()
            return None
        return await self._execute(job, scheduled_for=None, requested_by=requested_by)

    async def cancel_run(self, run_id: str) -> bool:
        """Ask a running run to stop. Its partial answer is kept in its row."""
        if self._running_run_id != run_id or self._running_turn_id is None:
            return False
        log.info("jobs: cancellation requested for run %s", run_id)
        return await self._runtime.cancel(self._running_turn_id, reason="user")

    @property
    def running_run_id(self) -> str | None:
        return self._running_run_id if self._in_flight else None

    @property
    def journal(self) -> JobStore:
        """The store behind the run log, for the same reason dream mode exposes its journal:
        reading history is a store operation, and this object's business is whether a run may
        start."""
        return self._store

    # --------------------------------------------------------------------- the clock

    def _recompute(self) -> None:
        """Work out when the next occurrence is due, and which rows are unreadable.

        The panel's "next run" column and the time the loop sleeps to are the same number, so they
        are computed in one place. A ``start_at`` this build cannot read is reported rather than
        skipped quietly: "this job is broken, here is the value" is a sentence the user can act on,
        and "this job has no runs scheduled" is not.
        """
        now = self._now()
        best: datetime | None = None
        problems: list[str] = []
        for job in self._store.jobs(only_enabled=True):
            if job.start is None:
                problems.append(
                    f"job {job.name!r} has a start time this build cannot read: {job.start_at!r}"
                )
                continue
            upcoming = job.next_run(now)
            if upcoming is not None and (best is None or upcoming < best):
                best = upcoming
        self._next_run = best
        self._problems = problems

    def _ensure_loop(self) -> None:
        """Arm the clock, if there is a loop to arm it on and a reason to.

        The no-loop case is not an error and is not rare: ``SettingsService.__init__`` adopts the
        overlay — and therefore calls :meth:`apply_config` — while ``serve()`` is still building
        the process, before uvicorn has a loop for the lifespan to run on. The values are adopted
        there and the clock is armed by :meth:`start`, which is the call that owns the loop and
        re-reads them. Refusing to arm is the honest answer to "arm a background task now" when
        "now" has no task group; the alternative — raising — would make a settings file a way to
        stop the assistant from starting.
        """
        if self._loop_task is not None and not self._loop_task.done():
            return
        if not self._config.enabled or self._stopped:
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            log.debug("jobs: no event loop yet — the clock will be armed by start()")
            return
        self._loop_task = asyncio.create_task(self._loop(), name="job-scheduler")

    async def _loop(self) -> None:
        while not self._stopped:
            try:
                self._recompute()
                if self._problems:
                    log.warning("jobs: %s", "; ".join(self._problems))
                if self._next_run != self._published_run:
                    self._published_run = self._next_run
                    self._publish_state()
                # The rule, asked on every wake rather than only when a sleep has expired. An
                # occurrence at or before now with no run after it is owed *now*, and asking that
                # question first is the whole of the catch-up a desktop machine needs: a loop that
                # asked it only at the end of its own sleep would sleep past the missed occurrence
                # to the next one — so a machine that woke at 14:00 would wait until tomorrow's
                # 09:00 to notice today's, and an occurrence it had paused because the assistant
                # was busy would never be retried at all. Both were measured, in
                # tests/test_jobs_scheduler.py.
                await self._run_arrived()
            except asyncio.CancelledError:
                # ``stop()`` and shutdown cancel this task; that is the loop ending, not an error.
                raise
            except Exception:
                # One bad pass must not end the clock for the rest of the process's life. Nothing
                # awaits this task, so an exception that escaped here — a store that threw once on a
                # locked database, a job row a hand edit made unreadable — would leave every job the
                # user wrote never running again, with nothing on the panel saying so. The sleep
                # below is deliberately not skipped: an error that repeats every pass must cost one
                # poll each, not a spin.
                log.exception("jobs: the clock hit an unexpected error and will try again")
            if not await self._sleep_a_bit():
                return

    async def _sleep_a_bit(self) -> bool:
        """Sleep to the next occurrence, but never longer than one poll. False means stop.

        The next occurrence is the wake-up the schedule wants; the poll ceiling is what makes
        this loop notice a job written in the panel, a schedule that moved while it slept, and
        an occurrence it is waiting on the assistant to free up. Bounded chunks rather than one
        long sleep: a yearly job's next occurrence is months away, and a job created in the
        panel during those months would otherwise wait until the year was up.
        """
        seconds = self._poll_s
        if self._next_run is not None:
            seconds = min(seconds, max((self._next_run - self._now()).total_seconds(), 0.0))
        await asyncio.sleep(seconds)
        return not self._stopped

    async def _run_arrived(self) -> None:
        """Run the earliest occurrence that has no run row after it. One per pass.

        One at a time, and re-derived from the table every pass, so two jobs due at the same minute
        both run (in occurrence order) and a run that took an hour does not lose the occurrence that
        arrived during it.
        """
        now = self._now()
        owed: tuple[datetime, Job] | None = None
        for job in self._store.jobs(only_enabled=True):
            start = job.start
            if start is None:
                continue
            occurrence = previous_occurrence(start, job.frequency, now, job.every)
            if occurrence is None:
                continue
            if not self._catch_up_allowed(occurrence):
                continue
            if self._has_run_since(job.id, occurrence, job.created_at):
                continue
            if owed is None or occurrence < owed[0]:
                owed = (occurrence, job)
        if owed is None:
            return
        occurrence, job = owed
        if not await self._wait_until_idle(job, occurrence):
            return
        late = (now - occurrence).total_seconds()
        note = (
            "catch-up for the "
            f"{format_clock(occurrence)} occurrence, which this machine did not run"
            if late > _LATE_NOTE_S
            else ""
        )
        await self._execute(job, scheduled_for=occurrence, requested_by="scheduler", note=note)

    def _catch_up_allowed(self, occurrence: datetime) -> bool:
        """Whether an occurrence that passed before this process started is still owed.

        ``[jobs].catch_up = false`` means "a missed occurrence stays missed", and the moment that
        separates *missed before I started* from *missed while I was running* is the launch. An
        occurrence that arrives while the clock is awake is still handled — that is not catch-up,
        that is the schedule.
        """
        return self._started_at is None or self._config.catch_up or occurrence >= self._started_at

    def _has_run_since(self, job_id: str, occurrence: datetime, created_at: str) -> bool:
        """Whether this occurrence already has a run after it.

        Two floors, and the second one matters. A run row is the obvious answer, and it is what
        survives a restart. The job's own ``created_at`` is the other: **a job cannot owe a run for
        an occurrence that predates its own creation.** Without it, creating a yearly job with a
        start time last year would fire immediately, and creating a daily job at 09:05 would fire
        for the 09:00 occurrence the machine had simply not been asked about yet.

        A run that started and failed still counts as this occurrence's attempt. That is deliberate
        and it is the same rule dream mode carries: retrying a broken thing on every poll spends
        the machine's only inference slot on a provider that is not answering, and the failure is
        already in the log where the user can see it.
        """
        floors = [created_at]
        last = self._store.last_run_start(job_id)
        if last:
            floors.append(last)
        moments = [parsed for parsed in (_as_utc(value) for value in floors) if parsed is not None]
        if not moments:
            return False
        return max(moments) >= self._to_utc(occurrence)

    async def _wait_until_idle(self, job: Job, occurrence: datetime) -> bool:
        """The idle gate. False means this occurrence is not running now — waited, or given up.

        Waiting rather than skipping is the default because the common case is a conversation that
        happens to outlast a schedule, and a run lost to two minutes of talking is a bad trade. The
        ceiling exists because the other case is a machine that is never idle, and there a run that
        waits forever is a log that never closes.
        """
        if not self._config.idle_only or self._idle_probe():
            self._waiting_for = ""
            self._waiting_since = None
            return True
        # Keyed on the job, not on the occurrence. Keying on ``job.id@occurrence`` made the wait
        # restart every time the occurrence advanced, which for a job more frequent than the
        # ceiling is every poll: ``waited`` never reached ``_IDLE_WAIT_CEILING_S``,
        # ``record_skipped`` was unreachable, and a never-idle machine logged neither a run nor a
        # skip for that job forever — exactly the case the ceiling's own docstring names. One
        # skip against the newest occurrence retires the older owed ones too, because
        # ``_has_run_since`` counts any run row after an occurrence as that occurrence's attempt.
        key = job.id
        now = self._now()
        if self._waiting_for != key:
            self._waiting_for, self._waiting_since = key, now
        waited = (now - (self._waiting_since or now)).total_seconds()
        if waited < _IDLE_WAIT_CEILING_S:
            log.info(
                "jobs: %r is due but the assistant is busy — trying again in %ds (%d min waited)",
                job.name,
                int(self._idle_retry_s),
                int(waited // 60),
            )
            await asyncio.sleep(self._idle_retry_s)
            return False
        note = (
            f"the assistant was busy for {int(waited // 60)} minutes and this run was not started"
        )
        self._store.record_skipped(
            job,
            prompt=job.prompt_for(self._store.sent_run_count(job.id)),
            scheduled_for=format_clock(occurrence),
            note=note,
        )
        log.warning("jobs: %r — %s", job.name, note)
        self._waiting_for = ""
        self._waiting_since = None
        self._publish_state()
        return False

    async def _execute(
        self,
        job: Job,
        *,
        scheduled_for: datetime | None,
        requested_by: str,
        note: str = "",
    ) -> JobRunRecord | None:
        """One run: open the row, hand the prompt to the runtime, close the row with what happened.

        The row opens *before* the turn starts. A run that crashes the process has to leave a row
        saying it began, or the question "did the 09:00 job run" has no answer at all — and the
        recovery path (``abandon_interrupted``) reads exactly that shape.
        """
        # The count of runs that *sent a prompt*, not of rows: a skipped occurrence wrote a
        # row without sending anything, and counting it here consumed the base prompt's
        # first slot — a job whose first occurrence hit a busy assistant started on the
        # recurring prompt and never ran the base one.
        prompt = job.prompt_for(self._store.sent_run_count(job.id))
        run_id = self._store.start_run(
            job,
            prompt=prompt,
            scheduled_for=format_clock(scheduled_for) if scheduled_for is not None else "",
            requested_by=requested_by,
            note=note,
        )
        self._in_flight = True
        self._running_run_id = run_id
        self._note = ""

        done = asyncio.Event()
        settled: list[TurnRecord] = []

        def on_end(record: TurnRecord) -> None:
            settled.append(record)
            done.set()

        try:
            turn_id, accepted = await self._runtime.submit_job(
                prompt, job_name=job.name, job_id=job.id, on_end=on_end
            )
            if accepted:
                self._running_turn_id = turn_id
                self._store.attach_turn(run_id, turn_id)
        except Exception:
            # The slot this took has to be given back. ``_in_flight`` is how every later occurrence
            # learns this machine is busy, so a flag left set by a failure here skips every job the
            # user has written for the rest of the process's life, and the panel keeps naming a run
            # that stopped existing. The row is closed as failed rather than left ``running`` for
            # ``abandon_interrupted``: this process knows what happened, so it says so now.
            self._in_flight = False
            self._running_run_id = None
            self._running_turn_id = None
            log.exception("jobs: run %s of %r could not be started", run_id, job.name)
            self._close_run(
                run_id,
                status="failed",
                record=None,
                error="the run could not be started; see the log",
                note="",
            )
            self._publish_state()
            return self._store.get_run(run_id)
        if not accepted:
            # Someone's own turn has the slot. Recorded as skipped rather than queued: a queue the
            # user cannot see or cancel is worse than a run that says it did not happen.
            self._in_flight = False
            self._running_run_id = None
            self._store.finish_run(
                run_id,
                status="skipped",
                note="the assistant was answering someone else when this run was asked for",
            )
            log.info("jobs: run %s of %r skipped — the slot was taken", run_id, job.name)
            self._log_run(run_id)
            self._publish_state()
            return self._store.get_run(run_id)

        self._publish_state()
        when = (
            f"scheduled for {format_clock(scheduled_for)}"
            if scheduled_for is not None
            else "on demand"
        )
        log.info(
            "jobs: run %s of %r started — %s, %d char(s) of prompt, turn %s",
            run_id,
            job.name,
            when,
            len(prompt),
            turn_id,
        )

        stopped_reason = ""
        try:
            await asyncio.wait_for(done.wait(), self._config.run_timeout_s)
        except TimeoutError:
            stopped_reason = (
                f"the run exceeded its {self._config.run_timeout_s:.0f} s ceiling"
                " ([jobs].run_timeout_s) and was stopped"
            )
            log.warning("jobs: run %s of %r — %s", run_id, job.name, stopped_reason)
            await self._runtime.cancel(turn_id, reason="timeout")
            # The turn normally unwinds within the settle window; a turn that does not is a race
            # this suite cannot reach, and the row is written either way.
            with contextlib.suppress(TimeoutError):  # pragma: no cover - the turn would not unwind
                await asyncio.wait_for(done.wait(), _SETTLE_TIMEOUT_S)
        except asyncio.CancelledError:
            # The clock was stopped, or the backend is shutting down, while this run had the slot.
            # The turn is cancelled so its stream closes, and the row is written here rather than
            # left ``running`` for ``abandon_interrupted`` to find on the next launch: this process
            # knows what happened, so it should say so.
            await self._runtime.cancel(turn_id, reason="system")
            # The same settle wait the timeout branch above pays, for the same reason: ``cancel()``
            # does not wait for the turn to unwind, and the unwind re-suspends inside the provider
            # stream's close. Reading ``settled`` without waiting for ``done`` closes the row while
            # the record is still in flight, and the late ``finish_run`` is refused by the store's
            # own ``WHERE status = 'running'`` guard — the partial answer ``stop()``'s docstring
            # promises to file would be silently dropped. Bounded by the same settle window, so a
            # turn that never unwinds cannot hold shutdown open forever.
            with contextlib.suppress(TimeoutError):  # pragma: no cover - the turn would not unwind
                await asyncio.wait_for(done.wait(), _SETTLE_TIMEOUT_S)
            self._close_run(
                run_id,
                status="cancelled",
                record=settled[0] if settled else None,
                error="",
                note="the backend stopped while this run was in flight",
            )
            raise
        finally:
            self._in_flight = False
            self._running_run_id = None
            self._running_turn_id = None

        record = settled[0] if settled else None
        if record is None:
            self._close_run(
                run_id,
                status="failed",
                record=None,
                error=stopped_reason or "the turn ended without reporting an outcome",
                note="",
            )
        else:
            # The turn's own reason, when it had one: `outcome` says *that* it failed and
            # `finish_reason` says what kind, but the sentence the person needs in a log they
            # read the next morning is "the engine was not answering", which is what the runtime
            # published on `turn.failed` and what the record now carries.
            self._close_run(
                run_id,
                status=_OUTCOME_TO_STATUS[record.outcome],
                record=record,
                error=stopped_reason or record.error,
                note="",
            )
        self._publish_state()
        return self._store.get_run(run_id)

    def _close_run(
        self,
        run_id: str,
        *,
        status: str,
        record: TurnRecord | None,
        error: str,
        note: str,
    ) -> None:
        """Write the row's ending, and say so in the run log.

        The answer is stored up to ``[jobs].max_output_chars`` with the truncation stated in the
        row. The full text streamed to the UI while it was being written and the first lines of it
        are in the log; the row is what the panel reads, and a panel that carried megabytes per run
        to show a summary is a panel that cannot show forty runs.
        """
        output = ""
        truncated = False
        if record is not None and record.assistant_text:
            limit = self._config.max_output_chars
            output = record.assistant_text
            if len(output) > limit:
                output = output[:limit]
                truncated = True
        closed = self._store.finish_run(
            run_id,
            status=status,  # type: ignore[arg-type]
            output=output,
            error=error,
            note=note,
            model=record.model or "" if record is not None else "",
            truncated=truncated,
        )
        if not closed:
            # Two paths reached for the same row. The store kept the first ending, which is the
            # right answer for the panel; the log is where the disagreement is visible, because a
            # run whose row says one thing and whose turn did another is the kind of thing that
            # gets debugged from the journal the next morning.
            log.warning(
                "jobs: run %s was already closed when this path tried to close it as %s",
                run_id,
                status,
            )
        self._log_run(run_id)

    def _log_run(self, run_id: str) -> None:
        """One line per finished run in ``maximus.jobs``, which is what ``logs/jobs.log`` holds.

        Written from the row rather than from memory so the panel and the file cannot disagree
        about what happened. The answer itself is not repeated here — the row has it, and a log file
        that duplicated every answer would rotate the schedule lines away, which are the thing this
        file exists to keep.
        """
        run = self._store.get_run(run_id)
        if run is None:  # pragma: no cover - the row was just written
            return
        detail = (
            f"{len(run.output)} char(s) of answer"
            f"{', truncated' if run.truncated else ''}"
            f"{f', model {run.model}' if run.model else ''}"
        )
        line = (
            f"run {run.id} of {run.job_name!r}: {run.status} — started {run.started_at},"
            f" finished {run.finished_at or '-'}, {run.requested_by},"
            f" occurrence {run.scheduled_for or 'on demand'}, {detail}"
        )
        for extra in (run.error, run.note):
            if extra:
                line = f"{line} — {extra}"
        if run.status in ("failed", "skipped", "cancelled"):
            log.warning(line)
        else:
            log.info(line)

    # ---------------------------------------------------------------------- reporting

    def surface(self) -> JobSurface:
        """The table's paint, plus the rules this process is actually running under.

        The config fields ride along because "the clock is off in config.toml", "no job is
        defined", "a job is waiting for the assistant to be idle" and "a run is in flight right
        now" are four different sentences on screen, and a UI that invented any of them would be a
        lie about when the assistant is going to be thinking.
        """
        base = self._store.surface(now=self._now())
        return base.model_copy(
            update={
                "enabled": self._config.enabled,
                "idle_only": self._config.idle_only,
                "catch_up": self._config.catch_up,
                "running_run_id": self.running_run_id,
                "problem": self._problem_text(),
            }
        )

    def _problem_text(self) -> str | None:
        parts = [*self._problems]
        if self._note:
            parts.append(self._note)
        return "; ".join(parts) or None

    def _publish_state(self) -> None:
        if self._bus is None:
            return
        # ``replay=False`` and the bus's own STATE_TYPES rule both apply: this is a snapshot of a
        # moving state, and a reconnect that replayed an old one on top of the fresh
        # ``session.hello`` frame would leave two disagreeing paints with no hint which is old.
        self._bus.publish("jobs.state", self.surface(), replay=False)
