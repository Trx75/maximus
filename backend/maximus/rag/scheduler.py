"""When the document index walks again — on this person's schedule, not on a press (ADR-165).

The panel answers "what does a walk do, to which folders"; this answers "and when does it
happen when nobody clicks". The bones are ``dream/scheduler.py``'s whole and unchanged, because
the person asked for the dream panel's shape ("a scheduler with options (like for the dream
panel)") and because that clock already carries the three answers a desktop machine needs: a
busy assistant **waits and retries rather than skipping** the occurrence, a machine that was off
at the scheduled hour **makes the run up once** at the next launch inside a grace window, and a
changed hour re-arms **without a restart**. What this clock does *not* copy is the job plumbing:
there is no model call, no job row, no cancel event — ``DocumentsService.index(root)`` is already
awaited to the end of its walk while the socket keeps answering, so a fire is one ``await`` per
declared root.

Four things this deliberately is not:

* **Not a second painter.** It never publishes a frame. The six fields of the panel's paint it
  owns (schedule, its switches, the next fire, the last receipt) ride on ``DocumentsSurface``
  through the hook set at the composition root — one object, the service, publishes
  ``documents.state``, and a second publisher is two truths about one drawer.
* **Not a decider of what to index.** The panel's ``doc_sources`` rows are the standing intent;
  the clock walks them in the order they were added, and with nothing declared it fires into a
  written sentence ("no folder is declared"), not a silence.
* **Not armable by a settings patch.** ``[documents].enabled`` is RESTART_FIELDS — dream's and
  jobs' law restated, and harder here, because what this clock reaches unattended is the
  person's own file tree (read-only, per ADR-161's law, but their tree).
* **Not a resumer of severed walks.** The ledger row is written when a fire *ends*; a backend
  stop severs the awaited fire and costs it the row, and the next launch's catch-up covers the
  missed night. That is ADR-162's already-named process-exit truth, and it says which is which:
  the incremental journal resumes a cut run's *work*; this covers a cut *night*.

The named cost of building a third clock on the same bones: ``_parse_clock``/``_as_utc`` and
their two helpers now exist three times (dream, jobs, here) and the ``schedule`` validator
twice. The copy is deliberate — jobs copied dream's rather than importing privates across
packages, and this follows the precedent rather than starting a cross-module refactor this row
does not own.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from ..clock import AppClock
from ..config import DocumentsConfig, RagConfig
from ..events import DocumentsSurface
from ..store.documents import DocumentsStore
from .service import DocumentsService

log = logging.getLogger("maximus.rag")

#: How long to wait before asking again when the scheduled hour arrives and the assistant is
#: busy — or a panel walk holds the slot. Dream's number, for the same reason: long enough that
#: polling is not a job of its own, short enough that a machine left on still gets the walk.
_IDLE_RETRY_S = 120.0

#: How often the armed clock re-reads its own schedule. A poll, not a job: the longest a
#: changed schedule can take to land is this, and the cost is one comparison.
_SCHEDULE_POLL_S = 30.0

#: What "close enough to the next fire" means for the catch-up decision — dream's 900 s, and
#: the walk version of the argument: a corpus walk is minutes to tens of minutes of CPU, and
#: starting a catch-up walk a minute before the scheduled one spends the machine twice.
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
    is the safe direction: a catch-up walk costs CPU on a night's work, a wrong skip costs the
    person that night entirely.
    """
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _next_clock_time(now: datetime, schedule: str) -> datetime | None:
    """The next local wall-clock occurrence of ``HH:MM`` after ``now``.

    Local, not UTC: a desktop assistant indexes when the machine is on, and "02:00" means two
    in the morning *here* — a schedule read in UTC would walk the corpus at some other hour
    entirely, which is the opposite of the idle-only rule the ask is built on.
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
    """The most recent local occurrence of ``HH:MM`` at or before ``now``.

    The other half of the same question: "when was this walk *supposed* to happen" is what a
    missed night is measured against, and a schedule that has not arrived yet today points at
    yesterday — the night the machine was most likely off.
    """
    clock = _parse_clock(schedule)
    if clock is None:
        return None
    hour, minute = clock
    candidate = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if candidate > now:
        candidate -= timedelta(days=1)
    return candidate


class DocumentsScheduler:
    """The night clock: the schedule, the idle gate, and the fire's one ledger row."""

    def __init__(
        self,
        *,
        service: DocumentsService,
        store: DocumentsStore,
        config: DocumentsConfig,
        rag_source: Callable[[], RagConfig],
        idle_probe: Callable[[], bool] | None = None,
        now: Callable[[], datetime] | None = None,
        to_utc: Callable[[datetime], datetime] | None = None,
        poll_s: float = _SCHEDULE_POLL_S,
    ) -> None:
        # The one service the panel drives too — there is no second path to the collection, and
        # a fire and a press meeting at ``index()`` meet at its single-flight refusal.
        self._service = service
        # Both halves of the fire's memory: ``list_sources`` is what to walk, ``last_run`` is
        # whether last night ran. The clock holds no schedule state of its own beyond the clock.
        self._store = store
        self._config = config
        # ``[rag].enabled`` is restart-required, so reading it live answers the same question as
        # reading it once — and reading it from the service's own callable means one source of
        # truth for "does the retrieval layer answer at all", never a copy that can drift.
        self._rag = rag_source
        # "Is the assistant in use?" is somebody else's question — the runtime knows about
        # turns, the voice pipeline knows about the microphone. Here the gate protects the CPU:
        # the embedder measured 2.3-2.5 chunks/s on this machine (ADR-161), saturating the
        # cores the local inference server shares with the conversation the person is in.
        self._idle_probe = idle_probe or (lambda: True)
        # The clock pair, injected exactly as dream's and jobs' are (ADR-136): every question
        # this class answers has a date in it, and a test that cannot say what time it is can
        # only answer them by waiting until 02:00.
        self._now = now or datetime.now
        self._to_utc: Callable[[datetime], datetime] = to_utc or (
            lambda wall: wall.astimezone(UTC)
        )
        self._poll_s = poll_s
        self._loop_task: asyncio.Task[None] | None = None
        #: What the clock shows as the next fire (a scheduled hour, or a busy-retry a couple of
        #: minutes on — one field, dream's reason: two fields let "02:00 has passed" lose the
        #: run to two minutes of someone talking to the assistant).
        self._due: datetime | None = None
        self._next_run: datetime | None = None
        self._armed = ""
        self._stopped = False
        #: The scheduled night this launch owes a walk for, set once at startup by
        #: :meth:`_plan_catch_up` and consumed by the first fire.
        self._catch_up_for: datetime | None = None

    # ----------------------------------------------------------------------- config

    def apply_config(self, config: DocumentsConfig) -> None:
        """Adopt a new ``[documents]`` block, and re-arm if the hour moved.

        Dream's rule, restated rather than re-derived: the panel asks "when will this
        re-index run?" and must be answered with the new time the moment it is set, not up to
        one poll later — and a build with no clock armed (an empty schedule, now filled in)
        arms one here, because "set a schedule and restart to get a schedule" is a setting
        that does not do what it says. ``enabled`` cannot arrive here as a change: it is
        RESTART_FIELDS, so the block handed over carries the ``enabled`` this launch started
        with, and no patch arms or disarms anything (SECURITY.md §3 gains a line for the same
        reason dream's and jobs' clocks have one).
        """
        reschedule = config.schedule != self._config.schedule
        self._config = config
        if reschedule and not self._stopped:
            self._arm()
        self._repaint()

    def apply_clock(self, clock: AppClock) -> None:
        """Adopt a new app clock, and work out the scheduled hour again.

        ``02:00`` is read off whatever wall this process is reading; the hour it is waiting for
        was computed from the wall of a moment ago. A zone change that left ``_due`` alone would
        arm the clock for a time the person had just stopped meaning. A fire already in flight
        is not touched, and a catch-up planned at startup keeps the night it was planned
        against — re-deriving it from a new zone would invent a second missed night in one
        launch.
        """
        self._now = clock.now
        self._to_utc = clock.instant
        if not self._stopped:
            self._arm()
        self._repaint()

    def _arm(self) -> None:
        """Work out when to act next, and start the clock if there is now a time to act at.

        Two switches and a presence decide the task: ``documents.enabled``, ``rag.enabled`` as
        this process holds it, and the fact that a scheduler object exists at all (the
        composition root only builds this one when the documents capability is present). A
        walk the retrieval layer would refuse is not armed away in silence — the refusal
        sentence exists precisely so the panel and the log can print it — but a clock that
        fires nightly into a refusal it could have named at startup is noise dressed as a job.

        (ADR-179 audit, B4) A re-arm must not eat a catch-up this launch already owes:
        ``_plan_catch_up`` promises a fire now and stamps ``_catch_up_for`` with the night it
        answers, and while that fire waits behind the walk slot or the busy gate the loop parks
        it a retry ahead in ``_due``. Rewriting ``_due`` here used to cancel the owed walk while
        its label stayed — to misdescribe a later ordinary fire as the catch-up it never was
        (the same hole dream's clock had; the two schedulers share their bones). The owed
        ``_due`` stands through the rewrite, and fire and label stay true together.
        """
        if self._catch_up_for is None or self._due is None:
            self._due = _next_clock_time(self._now(), self._config.schedule)
        self._armed = self._config.schedule
        self._next_run = self._due
        if (
            self._due is not None
            and self._config.enabled
            and self._rag().enabled
            and self._loop_task is None
        ):
            self._loop_task = asyncio.create_task(self._loop(), name="documents-clock")

    # ------------------------------------------------------------------- lifecycle

    async def start(self) -> None:
        """Arm the clock if this launch was told to, then look for a missed night."""
        if not self._config.enabled:
            log.info("documents clock: off ([documents].enabled = false) — no schedule armed")
            self._repaint()
            return
        if not self._rag().enabled:
            log.info(
                "documents clock: enabled, but retrieval is switched off ([rag].enabled = false)"
                " — no clock armed; the retrieval switch needs a restart, and so does this one",
            )
            self._repaint()
            return
        if not self._config.schedule:
            log.info(
                "documents clock: on, but no schedule ([documents].schedule is empty)"
                " — panel walks only",
            )
            self._repaint()
            return
        self._stopped = False
        self._arm()
        log.info(
            "documents clock: armed for %s local, %s",
            self._config.schedule,
            "idle-only" if self._config.idle_only else "regardless of idle",
        )
        self._plan_catch_up()
        self._repaint()

    async def stop(self) -> None:
        """End the clock. It does **not** interrupt an in-flight walk.

        Cancelling the task releases the clock's coroutine wherever it waits — including
        mid-fire — and the worker thread ``rag/service.py`` built keeps walking its current
        file (a ``spawn`` parse runs out its own 120 s wall no coroutine cancel can reach).
        That is decision (5)'s sentence and ADR-162's process-exit truth, not a gap papered
        over: the fire severed here writes **no** ledger row — the row lands when a fire
        ends — and the next launch's catch-up reads the empty ledger and covers the night.
        Pressing Stop in the panel is the way to end a walk; this ends only the clock.
        """
        self._stopped = True
        if self._loop_task is not None and not self._loop_task.done():
            self._loop_task.cancel()
            await asyncio.gather(self._loop_task, return_exceptions=True)
        self._loop_task = None

    # --------------------------------------------------------------------- catch-up

    def _plan_catch_up(self) -> None:
        """Arm an immediate fire when the last scheduled hour passed with no ledger row.

        A desktop machine is off at 02:00 far more often than it is on, and a schedule that
        quietly skips every such night is a schedule that quietly does nothing. The most recent
        scheduled hour is checked against ``doc_runs`` at startup, and if nothing fired since
        it, this launch owes that walk. It is not a retry — a fire that started and refused
        every root still counts as that night's run, because the incremental rule (ADR-161:
        192 files resumed in 2.15 s on matching digests) makes the next night cheap; it is not
        a second run when the clock is about to fire (``_CATCHUP_GRACE_S``); and every one of
        those answers is said in the log, because "the night was spent" and "the night was owed
        but inside the grace" are two facts a quiet log cannot otherwise tell apart.

        One per launch, and it reaches no further back than the most recent occurrence: a
        person who switches the schedule on today owes nothing for last night, and this row
        will not pretend the catch-up reaches the past.
        """
        if not self._config.catch_up:
            log.info(
                "documents clock: catch-up off ([documents].catch_up = false)"
                " — a missed night stays missed",
            )
            return
        now = self._now()
        missed = _last_clock_time(now, self._config.schedule)
        if missed is None:
            log.warning(
                "documents clock: schedule %r is not a time of day — nothing to catch up on",
                self._config.schedule,
            )
            return
        if self._next_run is not None:
            due_in = (self._next_run - now).total_seconds()
            if due_in < _CATCHUP_GRACE_S:
                # This returns before the ledger is read, so it must not claim the night was
                # missed — it does not know. What it can say is what it compared and decided.
                log.info(
                    "documents clock: no catch-up at startup — the next %s fire is %ds away,"
                    " so the clock takes it rather than walking the corpus twice",
                    self._config.schedule,
                    int(due_in),
                )
                return

        last = self._store.last_run()
        started = _as_utc(last.started_at) if last is not None else None
        if started is not None and started >= self._to_utc(missed):
            log.info(
                "documents clock: the %s fire of %s already happened at %s — no catch-up",
                self._config.schedule,
                missed.strftime("%Y-%m-%d"),
                last.started_at if last is not None else "",
            )
            return

        self._catch_up_for = missed
        # "_due = now" is the whole instruction — the loop takes it through the same idle gate
        # and busy-retry a scheduled fire goes through, rather than a copy of them.
        self._due = now
        self._next_run = now
        log.info(
            "documents clock: the %s fire of %s did not happen on this machine — catching up"
            " at startup",
            self._config.schedule,
            missed.strftime("%Y-%m-%d"),
        )

    def _catch_up_note(self) -> str:
        """The sentence for the ledger row, if this fire is the one the clock missed. Consumed
        here, so a second fire in the same launch is described as what it is.

        (ADR-179 audit, B4) The hour in the sentence is the MISSED hour, read off the label's
        own datetime — not the live ``[documents].schedule``, which a panel patch can move
        while the owed fire waits (and a note naming the new hour would redate the night that
        was actually missed). Unpatched, the two spellings are the same number; every
        pre-audit sentence rides unchanged.
        """
        missed = self._catch_up_for
        self._catch_up_for = None
        if missed is None:
            return ""
        return (
            f"catch-up for the {missed.strftime('%H:%M')} fire of {missed.strftime('%Y-%m-%d')},"
            " which this machine did not run"
        )

    # ----------------------------------------------------------------------- clock

    async def _loop(self) -> None:
        """The clock. One sleep at a time, and ``_due`` is the only thing it reads."""
        while not self._stopped:
            if self._due is None or self._armed != self._config.schedule:
                self._due = _next_clock_time(self._now(), self._config.schedule)
                self._armed = self._config.schedule
            if self._due is None:
                # DocumentsConfig validates the format, so this is a hand-written config that
                # got past nothing — the loop stops rather than spinning, with the reason in the
                # log where the person will look.
                log.warning(
                    "documents clock: schedule %r is not a time of day — clock stopped",
                    self._config.schedule,
                )
                return
            self._next_run = self._due
            self._repaint()
            if not await self._sleep_until(self._due):
                continue
            if self._stopped:
                return
            if self._config.idle_only and not self._idle_probe():
                log.info(
                    "documents clock: %s reached but the assistant is busy — trying again in %ds",
                    self._config.schedule,
                    int(_IDLE_RETRY_S),
                )
                self._due = self._now() + timedelta(seconds=_IDLE_RETRY_S)
                continue
            if self._service.walk_running:
                # A press at 01:59 holds the one walk slot, and this occurrence must not be
                # spent on the single-flight refusal that would follow — same answer the busy
                # gate above gives: wait, and ask again.
                log.info(
                    "documents clock: %s reached but a walk is already running — trying again"
                    " in %ds",
                    self._config.schedule,
                    int(_IDLE_RETRY_S),
                )
                self._due = self._now() + timedelta(seconds=_IDLE_RETRY_S)
                continue
            self._due = None
            note = self._catch_up_note()
            await self._fire(note=note)
            # Repaint now that ``doc_runs`` has a new row: "last run last night" is a fact the
            # panel learns from the ledger, not from this call's arguments.
            self._repaint()

    async def _sleep_until(self, target: datetime) -> bool:
        """Sleep to ``target``. False means "wake and work out the schedule again".

        Bounded chunks rather than one long sleep to 02:00, and *any* change to ``_due`` wakes
        — dream's corrected lesson, carried whole: a schedule pulled forward, pushed back, or
        a catch-up armed at startup all land within a poll instead of at the hour the old one
        named, and a loop that slept past a push-back would walk the corpus at an hour the
        person had already stopped asking for.
        """
        while not self._stopped:
            if self._due is not None and self._due != target:
                return False
            remaining = (target - self._now()).total_seconds()
            if remaining <= 0:
                return True
            if self._config.schedule != self._armed:
                return False
            await asyncio.sleep(min(remaining, self._poll_s))
        return False

    # ------------------------------------------------------------------------ fire

    async def _fire(self, *, note: str) -> None:
        """One night's whole job: every declared root in order, then one ledger row.

        A fire walks the *declared* corpus, not one folder's: ADR-161's incremental rule makes
        an unchanged root cost seconds (192 files resumed from their journal in 2.15 s), so the
        sequence is affordable, and half a corpus indexed nightly is a corpus that quietly
        drifts. Each root goes through ``DocumentsService.index`` — the very call the panel's
        button makes — so the preflight sentences, the single-flight rule, the frames and the
        corpus law are identical to a press; the refusal sentence a root answers with is read
        back off the service and copied into the row, because "the fire refused" without the
        sentence is the silence every refusal doctrine here refuses to keep.
        """
        started_at = self._stamp()
        roots_walked = 0
        roots_refused = 0
        seen = unchanged = indexed = chunks = skipped = retired = failures = 0
        stopped = False
        refusals: list[str] = []
        fatals: list[str] = []

        for source in self._store.list_sources():
            summary = await self._service.index(source.root)
            if summary is None:
                roots_refused += 1
                refusals.append(f"{source.root}: {self._service.last_refusal or 'refused'}")
                continue
            roots_walked += 1
            seen += summary.seen
            unchanged += summary.unchanged
            indexed += summary.indexed
            chunks += summary.chunks
            skipped += summary.skipped
            retired += summary.retired
            failures += summary.failures
            stopped = stopped or summary.stopped
            if summary.fatal:
                fatals.append(f"{source.root}: {summary.fatal}")

        notes: list[str] = []
        if note:
            notes.append(note)
        if roots_walked + roots_refused == 0:
            notes.append("no folder is declared in the Documents panel — nothing to walk")
        notes.extend(refusals)
        self._store.record_run(
            started_at=started_at,
            finished_at=self._stamp(),
            roots_walked=roots_walked,
            roots_refused=roots_refused,
            seen=seen,
            unchanged=unchanged,
            indexed=indexed,
            chunks=chunks,
            skipped=skipped,
            retired=retired,
            failures=failures,
            stopped=stopped,
            fatal="; ".join(fatals),
            note=" | ".join(notes),
        )
        log.info(
            "documents clock: fire done — %d root(s) walked, %d refused, %d file(s) seen,"
            " %d re-indexed, %d unchanged, %d chunk(s), %d failure(s)%s",
            roots_walked,
            roots_refused,
            seen,
            indexed,
            unchanged,
            chunks,
            failures,
            f" — {refusals[0]}" if refusals else "",
        )

    def _stamp(self) -> str:
        """A ledger timestamp off the app clock pair, not the bare wall.

        The row's ``started_at`` is compared against ``to_utc(missed)`` by the catch-up rule —
        both sides of that comparison must come from the same clock pair (ADR-136), and a fake
        clock that writes a fake night is what lets the catch-up tests assert a whole night
        without waiting for a real one.
        """
        return self._to_utc(self._now()).isoformat(timespec="seconds")

    # -------------------------------------------------------------------- the paint

    def augment(self, paint: DocumentsSurface) -> DocumentsSurface:
        """Stamp the clock's six fields onto the service's paint — this is the hook.

        Set once at the composition root through ``DocumentsService.set_state_augment``; the
        clock never publishes. ``next_run_at`` uses the same ``to_utc`` conversion dream's
        ``surface()`` uses, so the panel's "when" and the clock's "due" are one instant spelled
        once; ``None`` means no fire is planned, and the panel must not paint it as a time.
        """
        next_run = self._next_run
        last = self._store.last_run()
        return paint.model_copy(
            update={
                "schedule": self._config.schedule,
                "schedule_enabled": self._config.enabled,
                "idle_only": self._config.idle_only,
                "catch_up": self._config.catch_up,
                "next_run_at": (
                    self._to_utc(next_run).isoformat(timespec="seconds") if next_run else None
                ),
                "last_run_at": last.started_at if last is not None else None,
            }
        )

    def _repaint(self) -> None:
        """Ask the service to publish. The one publisher of ``documents.state`` stays the one.
        """
        self._service.publish_state()
