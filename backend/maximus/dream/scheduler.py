"""When dream runs — and whether now is allowed to be one of those times.

The pipeline answers "what does a consolidation job do". This answers the other question, and
the two are separate objects because that other question is a policy question about the user's
machine: whether the assistant is in use, whether the inference server's single slot is free
(ADR-001), whether the user asked for this run or a clock did, and whether the feature is
switched on at all.

Three things this deliberately does not do:

* **It does not run when the assistant is busy.** ``idle_only`` is the default, and a job that
  starts because a clock said 03:30 while a turn is streaming is a job that stole the answer
  the user was waiting for. A busy night waits and retries rather than skipping the run.
* **It does not decide what becomes a memory.** That is the journal's job, and the pipeline
  stages proposals; the scheduler's only write of its own is the job row.
* **It does not survive as a second process.** One scheduler per backend, in the backend's own
  event loop, so there is exactly one thing that can call the model unattended and SECURITY.md
  §3 has one place to look at.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from ..clock import AppClock
from ..config import DreamConfig
from ..events import DreamReport, DreamSurface, now_iso
from ..server.bus import EventBus
from ..store.dream import DreamStore
from .pipeline import DreamPipeline, StopReason

log = logging.getLogger("maximus.dream")

#: How long to wait before asking again when the scheduled hour arrives and the assistant is
#: busy. Long enough that polling an idle check is not a job of its own; short enough that a
#: machine left on overnight still gets the run after a late conversation.
_IDLE_RETRY_S = 120.0

#: How often the armed clock re-reads its own schedule. A poll, not a job: the longest a
#: changed schedule can take to land is this, and the cost is one comparison.
_SCHEDULE_POLL_S = 30.0

#: What "interrupted" says in a job row left by a process that is no longer here.
_INTERRUPTED = "the process that started this job is gone; the next run resumes from its stage"

#: How close the next scheduled hour has to be for a launch to leave it to the clock. Making up
#: a missed run a minute before the next one is due spends the machine's only inference slot
#: twice for one night's work (ADR-001), and the sweep is incremental, so the second run would
#: read nothing.
_CATCHUP_GRACE_S = 900.0


def _parse_clock(value: str) -> tuple[int, int] | None:
    parts = value.strip().split(":")
    if len(parts) != 2 or not all(part.isdigit() for part in parts):
        return None
    hour, minute = int(parts[0]), int(parts[1])
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour, minute


def _as_utc(value: str) -> datetime | None:
    """Read one of the store's timestamps as an aware UTC time.

    ``now_iso`` writes a ``Z`` suffix, which ``fromisoformat`` only accepts from 3.11 on; the
    replacement is for the interpreter this build may be running on, not a guess about the
    bytes. Anything unparseable returns ``None`` and the caller treats it as "no record", which
    is the safe direction: a catch-up run costs tokens, a wrong skip costs the user a night.
    """
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _next_clock_time(now: datetime, schedule: str) -> datetime | None:
    """The next local wall-clock occurrence of ``HH:MM`` after ``now``.

    Local, not UTC, and stated as such: a desktop assistant runs when the machine is on, and a
    schedule that fires at 03:30 UTC on a machine in UTC+8 is a job that runs at lunchtime —
    the opposite of the idle-only rule it was written to serve.
    """
    clock = _parse_clock(schedule)
    if clock is None:
        return None
    hour, minute = clock
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate <= now:
        candidate += timedelta(days=1)
    return candidate


def _last_clock_time(now: datetime, schedule: str) -> datetime | None:
    """The most recent local wall-clock occurrence of ``HH:MM`` at or before ``now``.

    The other half of the same question as ``_next_clock_time``: "when was this run *supposed*
    to happen" is what a missed run is measured against. A schedule that has not arrived yet
    today points at yesterday, which is the night the machine was most likely off.
    """
    clock = _parse_clock(schedule)
    if clock is None:
        return None
    hour, minute = clock
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate > now:
        candidate -= timedelta(days=1)
    return candidate


class DreamScheduler:
    """The clock, the idle gate, and the one job at a time."""

    def __init__(
        self,
        *,
        pipeline: DreamPipeline,
        dreams: DreamStore,
        config: DreamConfig,
        bus: EventBus | None = None,
        idle_probe: Callable[[], bool] | None = None,
        now: Callable[[], datetime] | None = None,
        to_utc: Callable[[datetime], datetime] | None = None,
        poll_s: float = _SCHEDULE_POLL_S,
    ) -> None:
        self._pipeline = pipeline
        self._dreams = dreams
        self._config = config
        self._bus = bus
        # "Is anything else using the assistant?" is somebody else's question to answer — the
        # runtime knows about turns, the voice pipeline knows about the microphone. The
        # scheduler only asks, which is also what lets a test say "busy" without building a
        # runtime.
        self._idle_probe = idle_probe or (lambda: True)
        # The clock is a parameter for the same reason the idle probe is: "did the 03:30 run
        # happen, and what did it do when the machine was busy" is a question with a date in it,
        # and a test that cannot say what time it is can only answer it by waiting until 03:30.
        self._now = now or datetime.now
        # The other half of the same injection. A naive wall time read off `_now`'s clock has to be
        # turned into an instant by *that* clock, and the default here is exactly what the two call
        # sites used to write inline — `astimezone(UTC)`, which asks the operating system which zone
        # this is. It is only right when `_now` is the operating system's answer too, which is why
        # it is a constructor parameter and not only something :meth:`apply_clock` sets: a launch
        # that starts on a `[clock].timezone` already in force never moves the clock, so
        # `settings.py` never re-arms it, and the catch-up below would compare a job row stamped in
        # real UTC against a scheduled hour converted by the machine's zone — a night that ran
        # looking like a night that did not. A scheduler handed a fake `now` by a test keeps the
        # default unless it is also handed a clock, which is the pair the tests below assert.
        self._to_utc: Callable[[datetime], datetime] = to_utc or (lambda wall: wall.astimezone(UTC))
        self._poll_s = poll_s
        self._loop_task: asyncio.Task[None] | None = None
        self._job_task: asyncio.Task[DreamReport] | None = None
        self._cancel: asyncio.Event | None = None
        #: The sentence for the job in flight, held in an object rather than passed by value so
        #: ``stop`` can still rewrite it on the way out. See :class:`StopReason`.
        self._stop_reason: StopReason | None = None
        self._running_id: str | None = None
        self._next_run: datetime | None = None
        # When the clock should act next: a scheduled time, or a retry-on because the assistant
        # was busy when that time arrived. ``_next_run`` is what the surface shows; ``_due`` is
        # what the loop waits for, and the two differ only while a job is in flight.
        self._due: datetime | None = None
        self._armed = ""
        self._problem = ""
        self._stopped = False
        #: The scheduled hour this launch owes a run for, set once at startup by
        #: ``_plan_catch_up`` and cleared when that run starts. One per launch.
        self._catch_up_for: datetime | None = None

    def apply_config(self, config: DreamConfig) -> None:
        """Adopt a new ``[dream]`` block, and hand it to the pipeline that does the work.

        The knobs a running process can adopt are the limits and the schedule; ``enabled`` and
        ``auto_commit`` are **staged** by ``settings.py`` for the next launch (ADR-051) and never
        applied to this process, so the block handed here still carries the values this launch
        started with. A settings patch can therefore neither arm a background job nor let a memory
        land unreviewed while one is running. A job already running keeps the budget it started
        with, which is the same rule a streaming turn applies to its own parameters.

        ``catch_up`` is adopted and simply waits: it is read once, at startup, so a change made
        in the journal takes effect at the next launch. That is the honest label for it in the
        panel — the setting is live in the sense that the process holds the new value, and the
        behaviour it governs has already happened or not by the time it is changed.
        """
        reschedule = config.schedule != self._config.schedule
        self._config = config
        self._pipeline.apply_config(config)
        if reschedule and not self._stopped:
            # The panel asks "when will this run?" and has to be answered with the new time the
            # moment the user sets it, not up to one poll later. A build that had no clock armed
            # — an empty schedule, now filled in — arms one here, because "set a schedule and
            # restart to get a schedule" is a setting that does not do what it says.
            self._arm()
        self._publish_state()

    def apply_clock(self, clock: AppClock) -> None:
        """Adopt a new app clock, and work out the scheduled hour again.

        ``03:30`` is read off whatever wall this process is reading, and the hour it is waiting for
        was computed from the wall of a moment ago. A zone change that left ``_due`` alone would arm
        the clock for a time the person had just stopped meaning, and the panel would answer "when
        will this run?" out of the old zone for as long as the loop slept — which is the sentence
        ``apply_config`` already refuses for a schedule changed in the panel.

        A run already in flight is not touched: it started under the old clock and finishes under
        it. A catch-up planned at startup keeps the hour it was planned against, for the same
        reason — it is a fact about a night that has already happened, and re-deriving it from a
        new zone would invent a second missed run in one launch.
        """
        self._now = clock.now
        self._to_utc = clock.instant
        if not self._stopped:
            self._arm()
        self._publish_state()

    def _arm(self) -> None:
        """Work out when to act next, and start the clock if there is now a time to act at.

        (ADR-179 audit, B4) One thing a re-arm must not do: eat a catch-up this launch already
        owes. ``_plan_catch_up`` sets ``_due`` to now and ``_catch_up_for`` to the missed hour;
        while that fire waits behind the busy gate or the job slot the loop parks it a retry
        ahead in ``_due``. A settings patch or a zone change lands mid-wait, and rewriting
        ``_due`` used to cancel the owed fire while its label stayed — to misdescribe some later
        ordinary run as the catch-up it never was. The owed ``_due`` stands through the
        rewrite; the new hour is adopted around it, and the fire-and-label pair stays true
        together. ``catch_up`` itself stays a startup reading (``apply_config``'s rule): what
        this rule protects is a promise this launch already made.
        """
        if self._catch_up_for is None or self._due is None:
            self._due = _next_clock_time(self._now(), self._config.schedule)
        self._armed = self._config.schedule
        self._next_run = self._due
        if self._due is not None and self._config.enabled and self._loop_task is None:
            self._loop_task = asyncio.create_task(self._loop(), name="dream-scheduler")

    def _plan_catch_up(self) -> None:
        """Arm an immediate run when the last scheduled hour passed with no job.

        A desktop machine is off at 03:30 far more often than it is on, and a schedule that
        quietly skips every such night is a schedule that quietly does nothing. So the most
        recent scheduled hour is checked against the job rows at startup, and if nothing ran
        since it, this launch owes that run.

        Three things it deliberately is not:

        * **Not a second runner.** It sets ``_due`` to now and lets the loop take it, so the idle
          gate, the busy-retry and the cancellation path are the ones a scheduled run goes
          through rather than a copy of them that can drift.
        * **Not a retry.** A run that started and failed still counts as that night's run,
          because the sweep is incremental: the next run reads from where this one stopped, so a
          failed night costs a delay and not the backlog. Re-running a failed job on every
          launch would spend the inference slot on a provider that is not answering.
        * **Not a second run when the clock is about to fire.** See ``_CATCHUP_GRACE_S``.

        Every one of those answers is said out loud. A launch that decided *not* to catch up
        used to be indistinguishable in the log from a launch that never looked, and "the machine
        owed nothing" and "the machine owed a run and was inside the grace" are two different facts
        about the same quiet night — the second one is the only place the grace window is
        observable at all, since a machine that owes nothing looks the same whatever this decides.
        """
        if not self._config.catch_up:
            log.info("dream: catch-up off ([dream].catch_up = false) — a missed hour stays missed")
            return
        now = self._now()
        missed = _last_clock_time(now, self._config.schedule)
        if missed is None:
            log.warning(
                "dream: schedule %r is not a time of day — nothing to catch up on",
                self._config.schedule,
            )
            return
        if self._next_run is not None:
            due_in = (self._next_run - now).total_seconds()
            if due_in < _CATCHUP_GRACE_S:
                # This branch returns before the store is read, so it must not claim the hour was
                # missed — it does not know. What it can say, truthfully, is what it compared and
                # what it decided to leave to the clock.
                log.info(
                    "dream: no catch-up at startup — the next %s run is %ds away, so the clock"
                    " takes it rather than spending the slot twice",
                    self._config.schedule,
                    int(due_in),
                )
                return

        last = self._dreams.last_scheduled_start()
        started = _as_utc(last) if last else None
        if started is not None and started >= self._to_utc(missed):
            log.info(
                "dream: the %s run of %s already happened at %s — no catch-up",
                self._config.schedule,
                missed.strftime("%Y-%m-%d"),
                last,
            )
            return

        self._catch_up_for = missed
        # The loop reads `_due` as "when to act", so "act now" is the whole instruction. `_armed`
        # still matches the schedule, which is what stops the loop's first pass from recomputing
        # this away as if it were a stale value.
        self._due = now
        self._next_run = now
        log.info(
            "dream: the %s run of %s did not happen on this machine — catching up at startup",
            self._config.schedule,
            missed.strftime("%Y-%m-%d"),
        )

    # --------------------------------------------------------------------- lifecycle

    async def start(self) -> None:
        """Close the corpses of interrupted runs, then start the clock if it is switched on.

        ``abandon_interrupted`` runs before anything reads ``running_job()``: a ``running`` row
        left by a killed process would otherwise claim a job is in progress forever, and the
        journal would show a run nobody is running while refusing to start a new one.
        """
        corpses = self._dreams.abandon_interrupted(reason=_INTERRUPTED)
        if corpses:
            log.warning(
                "dream: closed %d interrupted job(s) left by an earlier process (%s) — their"
                " checkpoints stay, so the work resumes",
                len(corpses),
                ", ".join(corpses[:3]),
            )
        if not self._config.enabled:
            log.info("dream: off ([dream].enabled = false) — no schedule armed")
            self._publish_state()
            return
        if not self._config.schedule:
            log.info("dream: on, but no schedule ([dream].schedule is empty) — manual runs only")
            self._publish_state()
            return
        self._stopped = False
        self._arm()
        log.info(
            "dream: armed for %s local, %s, %s",
            self._config.schedule,
            "idle-only" if self._config.idle_only else "regardless of idle",
            "dry-run" if self._config.dry_run else "committing clean candidates"
            if self._config.auto_commit
            else "staging proposals for review",
        )
        self._plan_catch_up()
        self._publish_state()

    async def stop(self) -> None:
        """Stop the clock and release any job in flight.

        The cancel event goes first: a job mid-model-call should stop at its next stage
        boundary or stream chunk, and its checkpoint stays either way, so stopping the backend
        at 03:31 costs the run its current stage and nothing already finished.
        """
        self._stopped = True
        if self._cancel is not None:
            self._cancel.set()
        if self._stop_reason is not None:
            # Rewritten before the task is cut, because the pipeline's cancellation handler is
            # the one that writes the job row and it reads this holder when it runs. Without the
            # rewrite, the row says the job ran past its ceiling — the only sentence this object
            # ever carried — about a job the backend shut down in the middle of.
            self._stop_reason.text = "the backend stopped, which stopped this job mid-stage"
            self._stop_reason.ceiling = False
        if self._job_task is not None and not self._job_task.done():
            self._job_task.cancel()
            await asyncio.gather(self._job_task, return_exceptions=True)
        if self._loop_task is not None and not self._loop_task.done():
            self._loop_task.cancel()
            await asyncio.gather(self._loop_task, return_exceptions=True)
        self._loop_task = None
        self._job_task = None

    # ----------------------------------------------------------------------- requests

    async def run_now(self, *, dry_run: bool, requested_by: str = "user") -> DreamReport | None:
        """Run one job immediately, whether or not the schedule is armed.

        Returns ``None`` when a job is already running — and says so on the bus rather than
        leaving the request to look like it was carried out. An explicit request is not the
        schedule: switching dream off stops the clock, it does not make "run it now" a command
        that does nothing.
        """
        if self._job_running:
            self._problem = "a dream job is already running; this one was not started"
            log.info("dream: run refused — %s", self._problem)
            self._publish_state()
            return None
        return await self._execute(dry_run=dry_run, requested_by=requested_by)

    def cancel(self, job_id: str) -> bool:
        """Ask a running job to stop. Its checkpoint stays, so a later run resumes."""
        if self._cancel is None or self._running_id != job_id:
            return False
        self._cancel.set()
        log.info("dream: cancellation requested for %s", job_id)
        return True

    @property
    def _job_running(self) -> bool:
        return self._job_task is not None and not self._job_task.done()

    @property
    def journal(self) -> DreamStore:
        """The store behind the journal.

        Exposed because deciding a proposal is a store operation rather than a scheduling one:
        the socket handler accepts or rejects a row, and the scheduler's only business is
        whether a job may run. Handing out the store does not widen what the UI can reach —
        every path through it still ends in the same contradiction rule.
        """
        return self._dreams

    @property
    def running_job_id(self) -> str | None:
        return self._running_id if self._job_running else None

    # --------------------------------------------------------------------- the clock

    async def _loop(self) -> None:
        """The clock. One sleep at a time, and ``_due`` is the only thing it reads.

        ``_due`` holds either the next scheduled time or — when the hour arrived and the
        assistant was busy — a retry a couple of minutes on. Keeping both in one field is what
        stops the loop from concluding "03:30 has passed, so the next one is tomorrow": a
        machine left on overnight would otherwise lose the run to two minutes of someone
        talking to it.
        """
        while not self._stopped:
            if self._due is None or self._armed != self._config.schedule:
                self._due = _next_clock_time(self._now(), self._config.schedule)
                self._armed = self._config.schedule
            if self._due is None:
                # DreamConfig validates the format, so this is a hand-written config that got
                # past nothing — and the loop stops rather than spinning on a time it cannot
                # read, with the reason in the journal where the user will see it.
                log.warning(
                    "dream: schedule %r is not a time of day — clock stopped",
                    self._config.schedule,
                )
                self._problem = f"[dream].schedule {self._config.schedule!r} is not a time of day"
                self._publish_state()
                return
            self._next_run = self._due
            self._publish_state()
            if not await self._sleep_until(self._due):
                continue
            if self._stopped:
                return
            if self._config.idle_only and not self._idle_probe():
                log.info(
                    "dream: %s reached but the assistant is busy — trying again in %ds",
                    self._config.schedule,
                    int(_IDLE_RETRY_S),
                )
                self._due = self._now() + timedelta(seconds=_IDLE_RETRY_S)
                continue
            if self._job_running:
                # A manual "run it now" holds the one job slot, and this occurrence must not be
                # spent on that. Clearing ``_due`` here would send the loop back to
                # ``_next_clock_time``, which names tomorrow's hour, and the run the clock was
                # built to make would never happen because someone pressed a button at 03:29.
                # Same answer the busy-assistant gate above gives: wait, and ask again.
                log.info(
                    "dream: %s reached but a job is already running — trying again in %ds",
                    self._config.schedule,
                    int(_IDLE_RETRY_S),
                )
                self._due = self._now() + timedelta(seconds=_IDLE_RETRY_S)
                continue
            self._due = None
            note = self._catch_up_note()
            report = await self._execute(
                dry_run=self._config.dry_run, requested_by="scheduler", note=note
            )
            log.info(
                "dream: %s run %s — %s, %d episode(s), %d candidate(s), %d committed,"
                " %d token(s)",
                "catch-up" if note else "scheduled",
                report.job_id,
                report.status,
                report.episodes,
                report.candidates,
                report.committed,
                report.tokens_used,
            )

    def _catch_up_note(self) -> str:
        """The sentence for the job row, if this run is the one the clock missed. Consumed here,
        so a second run in the same launch is described as what it is.

        (ADR-179 audit, B4) The hour named is the MISSED hour, read off the label's own
        datetime, not the live ``[dream].schedule`` — a schedule patched while the owed run
        waits must not retime the night the note names. Unpatched, the two spellings are the
        same number; every pre-audit sentence rides unchanged.
        """
        missed = self._catch_up_for
        self._catch_up_for = None
        if missed is None:
            return ""
        return (
            f"catch-up for the {missed.strftime('%H:%M')} run of {missed.strftime('%Y-%m-%d')},"
            " which this machine did not run"
        )

    async def _sleep_until(self, target: datetime) -> bool:
        """Sleep to ``target``. False means "wake and work out the schedule again".

        Bounded chunks rather than one long sleep to 03:30: a schedule changed in the settings
        panel takes effect within a minute instead of at the hour the old one named, and a
        machine that slept through a clock change would otherwise run a job the user had
        already asked it to stop doing.
        """
        while not self._stopped:
            if self._due is not None and self._due != target:
                # Something moved the next action off the time this call was handed — a catch-up
                # armed at startup, a schedule pulled forward in the panel, or one pushed *back*.
                # The last one is the case this used to get wrong: ``_arm()`` had already rewritten
                # ``_due`` to 04:00 while this call was still sleeping toward 03:30, and a check for
                # "earlier than" let the loop wake at the hour the person had just abandoned and run
                # the job there. Any difference wakes; the loop then re-reads ``_due`` and sleeps to
                # the time that is actually armed.
                return False
            remaining = (target - self._now()).total_seconds()
            if remaining <= 0:
                return True
            if self._config.schedule != self._armed:
                return False
            await asyncio.sleep(min(remaining, self._poll_s))
        return False

    async def _execute(
        self, *, dry_run: bool, requested_by: str, note: str = ""
    ) -> DreamReport:
        """One job, guarded by a task handle so ``cancel`` and ``stop`` can reach it."""
        cancel = asyncio.Event()
        self._cancel = cancel
        # A whole-job ceiling derived from the per-call one and the batch arithmetic, rather
        # than a magic number: a wedged provider must not hold the machine's only inference
        # slot until the user wakes up, and the honest bound is "every call you are allowed to
        # make, each at its own timeout, plus room to write the report".
        ceiling = self._job_ceiling_s()
        stopped = StopReason(
            text=f"the job exceeded its {ceiling:.0f}s ceiling and was stopped", ceiling=True
        )
        self._stop_reason = stopped
        self._job_task = asyncio.create_task(
            self._pipeline.run(
                dry_run=dry_run,
                requested_by=requested_by,
                cancel=cancel,
                resume=True,
                on_job_started=lambda job_id: self._note_job(job_id, note),
                # Handed in rather than returned: the pipeline is the one that writes the job row
                # when its task is cut short, and by then this call is gone. It is a holder so
                # ``stop`` can still change its mind about why the job ended.
                stop_reason=stopped,
            ),
            name=f"dream-job-{requested_by}",
        )
        try:
            async with asyncio.timeout(ceiling):
                report = await self._job_task
        except TimeoutError:
            cancel.set()
            # The ceiling report has to carry the run's real start, not the moment it died.
            # The job row opened the instant the pipeline began — ``_note_job`` learned its id
            # then — and the row is the canonical start: this report is what the journal panel
            # lines up beside that same row, and a ``started_at`` stamped here draws a run that
            # began and timed out *inside one instant*, hiding hours of work from the one view
            # whose job is to show them. The store's value, falling back to the clock only if
            # the row is somehow gone.
            running = self._dreams.get_job(self._running_id or "")
            report = DreamReport(
                job_id=self._running_id or "",
                dry_run=dry_run,
                status="failed",
                started_at=running.started_at if running is not None else now_iso(),
                finished_at=now_iso(),
                problem=stopped.text,
                stopped="timeout",
            )
            # The job row is closed by the pipeline's own cancellation handler, which runs during
            # the gather below and says the same thing this report does — including the sentence
            # handed in above. Nothing is written here, because a second writer would be a second
            # answer about one job.
            self._job_task.cancel()
            await asyncio.gather(self._job_task, return_exceptions=True)
            log.warning("dream: %s", report.problem)
        finally:
            self._cancel = None
            self._stop_reason = None
            self._job_task = None
            self._running_id = None
        self._publish_state()
        return report

    def _note_job(self, job_id: str, note: str = "") -> None:
        """Record the id of the job that has just opened its row, and tell every client.

        This is what makes ``dream.cancel`` possible at all: the id exists a moment after the
        job starts, and a cancel button that only becomes useful once the run is over is a
        button that never gets used.

        The note goes in at the same moment rather than when the job finishes, because a run that
        is cancelled or crashes mid-way still has to say why it started.
        """
        self._running_id = job_id
        if note:
            self._dreams.set_note(job_id, note)
        self._publish_state()

    def _job_ceiling_s(self) -> float:
        batches = max(1, -(-self._config.max_episodes // self._config.batch_episodes))
        return max(600.0, self._config.call_timeout_s * (batches + 2))

    # ---------------------------------------------------------------------- reporting

    def surface(self) -> DreamSurface:
        """The journal's paint, plus the rules this process is actually running under.

        The config fields ride along because "dream mode is off", "dream mode is armed for
        03:30" and "dream mode ran and found nothing" are three different states a person has
        to be able to tell apart on screen — and a schedule the UI invented would be a lie
        about when the assistant is going to be thinking.
        """
        base = self._dreams.surface()
        next_run = self._next_run
        return base.model_copy(
            update={
                "enabled": self._config.enabled,
                "schedule": self._config.schedule,
                "idle_only": self._config.idle_only,
                "dry_run": self._config.dry_run,
                "auto_commit": self._config.auto_commit,
                "catch_up": self._config.catch_up,
                "next_run_at": (
                    self._to_utc(next_run).isoformat(timespec="seconds") if next_run else None
                ),
                "running_job_id": self.running_job_id,
                "problem": self._problem or None,
            }
        )

    def _publish_state(self) -> None:
        if self._bus is None:
            return
        # ``replay=False`` and the bus's own STATE_TYPES rule both apply: this is a snapshot of
        # a moving state, and a reconnect that replayed an old one on top of the fresh
        # ``session.hello`` frame would leave two disagreeing paints with no hint which is old.
        self._bus.publish("dream.state", self.surface(), replay=False)
