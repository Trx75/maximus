"""The conversation queue's engine: who may take a worker seat, and what closes a row.

``store/queue.py`` answers "what is recorded". This answers the two questions that are not
records: whether a seat is free *now*, and what to do about a row whose worker died with the
process. The pump is one rule, stated once:

    while fewer rows are ``running`` than ``[jobs].queue_workers`` allows, start the oldest
    row that is still in play; every row the ceiling held back says ``paused`` — and comes
    back the moment a seat frees.

That sentence is the person's own from the ask ("if a job is added but the max jobs is over,
than this job will be paused and automaticly restarted when possible"), kept as law rather
than as a UI gesture: the *row* carries ``paused``, so the pause survives a restart, a second
window and a closed panel, and the auto-restart is the pump re-reading the table — the same
store-over-memory design the scheduler's docstring argues for.

Three things this deliberately does not do:

* **It does not give anyone more inference.** N workers means N turns overlapping their
  tool-waiting; the model calls still serialise on the provider's one slot (ADR-011). The
  panel says so, because a number named "workers" on a single-slot machine invites the wrong
  promise.
* **It does not run a worker with more permission than a typed turn has.** The worker goes
  through the same tool registry and the same approval cards (SECURITY.md §3); an unanswered
  card ends the turn with the refusal in it, exactly as it ends a scheduled run. The worker's
  instructions tell it to *say so in its report* — the engine never auto-approves, and a
  background job nobody is watching is precisely the shape §3 is written against.
* **It does not parse the answer to decide whether the job "needs the person".** A job that
  needs a tool approval needs it through ``approval.requested``, which already reaches every
  window. What this engine can honestly announce is that a worker *ended* — done, failed,
  cancelled, or interrupted by a restart — and it says that, through ``queue.notice``, in
  words about the ending rather than guesses about its contents.
"""

from __future__ import annotations

import asyncio
import logging
from typing import TYPE_CHECKING

from ..agent.runtime import TurnRecord, TurnRuntime
from ..config import JobsConfig
from ..events import QueueNotice, QueueRow, QueueSurface
from ..server.bus import EventBus
from ..store.queue import QUEUE_LIMIT

if TYPE_CHECKING:
    from ..store.conversations import ConversationStore
    from ..store.queue import QueueJobRecord, QueueStore

log = logging.getLogger("maximus.jobs.queue")

#: What "interrupted" says in a queue row whose worker died with an earlier process. The row
#: parks as ``paused`` and the pump re-runs it, so unlike the scheduler's sentence this one
#: promises the restart rather than just recording the death — because the pump will be right.
_INTERRUPTED = "the process that started this worker is gone; the queue re-runs it"

#: How much of an answer the row itself carries. The full exchange is in the worker's
#: conversation — that is what the panel's click opens — and the row's ``output`` exists so the
#: queue panel can show the tail of a finished job without loading a conversation per row.
#: Longer answers set ``truncated`` rather than pretending the copy is whole.
_OUTPUT_LIMIT = 2_000

#: How a turn's outcome becomes a row status. The words differ because they answer different
#: questions: a turn *completes*, a queue row *is done*.
_OUTCOME_TO_STATUS = {"complete": "done", "cancelled": "cancelled", "failed": "failed"}


def _snippet(text: str, limit: int = 80) -> str:
    """One prompt on one line, for a sentence. Newlines fold to spaces because the sentence
    rides a popup line; the ``…`` says the prompt was longer than what the popup can show."""
    flat = " ".join(text.split())
    return flat if len(flat) <= limit else flat[: limit - 1].rstrip() + "…"


class QueueEngine:
    """The seats, the pump, and the rows' endings."""

    def __init__(
        self,
        *,
        queue: QueueStore,
        conversations: ConversationStore,
        runtime: TurnRuntime,
        config: JobsConfig,
        bus: EventBus | None = None,
    ) -> None:
        self._store = queue
        self._conversations = conversations
        self._runtime = runtime
        self._config = config
        self._bus = bus
        #: The one pump, as a task, not as a poll loop. The scheduler needs a clock because
        #: occurrences arrive at wall times; the queue has no times in it — every fact that can
        #: change the set of eligible rows (a press, an ending, a cancel, a ceiling patch) is an
        #: event in this process, so the pump drains when asked and sleeps otherwise.
        self._pump_task: asyncio.Task[None] | None = None
        self._stopped = False

    # --------------------------------------------------------------------- lifecycle

    async def start(self) -> None:
        """Park the workers an earlier process died holding, tell the windows, and drain.

        ``abandon_interrupted`` runs before anything counts running rows: a ``running`` row left
        by a killed process would otherwise hold a seat forever, and a seat held by a ghost is
        the queue's version of the failure the scheduler's startup sentence exists for — with
        one difference, stated in ``QueueStore.abandon_interrupted``: the dead occurrence here
        is not closed, it is parked, and this method's pump is the "automatically restarted
        when possible" half of the ask, arriving on the next launch rather than in some
        window's memory.
        """
        corpses = self._store.abandon_interrupted(reason=_INTERRUPTED)
        if corpses:
            log.warning(
                "queue: parked %d interrupted job(s) from an earlier process (%s)",
                len(corpses),
                ", ".join(corpses[:3]),
            )
            for job_id in corpses:
                row = self._store.get(job_id)
                if row is None:  # pragma: no cover - the row we just stamped
                    continue
                self._publish_notice(
                    QueueNotice(
                        queue_id=job_id,
                        kind="interrupted",
                        sentence=(
                            f"A queued job — {_snippet(row.prompt)} — was interrupted when "
                            "this app restarted. It is queued again."
                        ),
                        conversation_id=row.conversation_id or "",
                    )
                )
        self._publish_state()
        self._request_pump()

    async def stop(self) -> None:
        """Stop draining. The workers themselves belong to the runtime.

        The runtime's ``stop()`` settles worker turns the same way it settles the person's, and
        each settled turn's record still reaches the sink here — rows close, notices publish,
        and ``_request_pump`` is refused by ``_stopped`` so nothing starts after the point of
        no return. Only the pump task is this method's to cancel.
        """
        self._stopped = True
        if self._pump_task is not None and not self._pump_task.done():
            self._pump_task.cancel()
            await asyncio.gather(self._pump_task, return_exceptions=True)
        self._pump_task = None

    def apply_config(self, config: JobsConfig) -> None:
        """Adopt a new ``[jobs]`` block — ADR-200's live-knob posture, restated.

        Raising the ceiling takes effect on the next pump, which this call runs; lowering it
        does not stop a worker already running (the seat it holds is the record of a turn in
        flight, and yanking a running worker would be the engine breaking its own row) — the
        new ceiling binds on the next seat taken. ``max_workers`` repaints on the panel with
        the new number because the surface reads the config, not a remembered copy.
        """
        self._config = config
        self._publish_state()
        self._request_pump()

    # ----------------------------------------------------------------- commands

    def enqueue(self, prompt: str) -> QueueJobRecord:
        """Open a row for one pressed prompt, and ask for a seat."""
        row = self._store.add(prompt)
        log.info("queue: row %s added (%d char(s) of prompt)", row.id, len(prompt))
        self._publish_state()
        self._request_pump()
        return row

    async def cancel(self, queue_id: str) -> bool:
        """Stop one job. Waiting rows leave play here; a running one closes through its sink.

        A ``running`` row is cancelled at the turn — the same cancellation a Stop button
        drives — and its row is written by the turn's own record, not by hand here: whoever
        reaches a running row first writes its ending, which is the store's law and this
        method's restraint.
        """
        row = self._store.get(queue_id)
        if row is None:
            return False
        if row.status == "running":
            if not row.turn_id:  # pragma: no cover - attach_turn always names a turn
                return self._store.set_status(
                    queue_id, status="cancelled", expect=("running",), error="no turn to cancel"
                )
            cancelled = await self._runtime.cancel(row.turn_id, reason="user")
            if not cancelled:
                # The turn is already gone — its record was written, or never arrived. Close
                # the row rather than leave it holding a seat for a ghost.
                self._store.finish(queue_id, status="cancelled")
            self._publish_state()
            return True
        moved = self._store.set_status(queue_id, status="cancelled", expect=("queued", "paused"))
        self._publish_state()
        return moved

    def remove(self, queue_id: str) -> str:
        """Drop a row and its worker conversation together. Returns a problem, or "" for done.

        The delete order is §6's and it is not negotiable: the conversation goes first, and if
        the store refuses the conversation delete — the worker's exchange became the active
        conversation somehow, or the id is stale — the *row stays too*. A row without its
        conversation is a panel row whose click leads nowhere, and the alternative (delete the
        row, keep the transcript) is the orphan this law exists to prevent.
        """
        row = self._store.get(queue_id)
        if row is None:
            return "no queued job with that id is stored here"
        if row.status == "running":
            return "that job is still running — cancel it before removing it"
        if row.conversation_id:
            deletion = self._conversations.delete_conversation(row.conversation_id)
            if deletion.problem:
                return f"the worker's conversation could not be deleted: {deletion.problem}"
        removed = self._store.remove(queue_id)
        self._publish_state()
        return "" if removed else "no queued job with that id is stored here"

    # --------------------------------------------------------------------- the pump

    def _request_pump(self) -> None:
        """Ask for a drain, coalescing. One pump at a time; a request during a drain is a
        drain that will re-read the table on its next pass, so the request is not lost.

        A request before this process has a running loop is DROPPED ON PURPOSE, and the drop
        costs nothing: the facts a drain acts on are rows in a table, not promises in memory,
        and ``start()``'s own pump runs the moment the loop exists. The shape is not
        hypothetical — ``serve()`` builds the settings service before the server starts, and
        ``SettingsService.__init__`` hands the engine its ``[jobs]`` block from there. Handing
        ``asyncio.create_task`` that call was a ``RuntimeError: no running event loop`` at
        every launch of a supervised backend; the process-guard test died on it, and the
        launch it would have killed is the one the person presses.
        """
        if self._stopped:
            return
        if self._pump_task is not None and not self._pump_task.done():
            return
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return
        self._pump_task = asyncio.create_task(self._drain())

    async def _drain(self) -> None:
        while not self._stopped:
            started = await self._pump_once()
            if not started:
                break

    async def _pump_once(self) -> bool:
        """Take one seat, if a seat is free and a row is in play. True means something moved."""
        if self._store.running_count() >= self._config.queue_workers:
            # The person's sentence, said by the rows: at the ceiling, every not-yet-started
            # row says ``paused`` — including one added seconds ago. A queue that hides why
            # its rows wait is a queue they cannot reason about.
            paused = False
            for row in self._store.waiting():
                if self._store.set_status(row.id, status="paused", expect=("queued",)):
                    paused = True
            if paused:
                self._publish_state()
            return False
        candidates = sorted(
            (*self._store.waiting(), *self._store.paused()),
            key=lambda row: (row.created_at, row.id),
        )
        for row in candidates:
            if self._stopped:
                return False
            if await self._start(row):
                return True
        return False

    async def _start(self, row: QueueJobRecord) -> bool:
        """One row into a worker: the conversation first, then the turn, then the stamp.

        The conversation exists before the turn is accepted so that ``attach_turn`` can name
        both ids at once — a row ``running`` without a conversation would be a panel row the
        click cannot serve — and so a start lost to a racing cancel has exactly one orphan to
        clean, an empty conversation, which is deleted here rather than left behind. A retried
        row (parked by a restart) keeps its existing conversation when it still exists, so one
        job reads as one exchange rather than one exchange per crash.
        """
        conversation_id = ""
        if row.conversation_id and self._conversations.has_conversation(row.conversation_id):
            conversation_id = row.conversation_id
        else:
            conversation_id = self._conversations.create_quiet_conversation()

        def on_end(record: TurnRecord) -> None:
            self._close(row.id, conversation_id, record)

        try:
            turn_id, accepted = await self._runtime.submit_worker(
                row.prompt, queue_id=row.id, on_end=on_end
            )
        except Exception:
            log.exception("queue: worker for row %s could not be started", row.id)
            self._discard_conversation(conversation_id)
            self._store.set_status(
                row.id,
                status="failed",
                expect=("queued", "paused"),
                error="the worker could not be started; see the log",
            )
            self._publish_state()
            return False
        if not accepted:  # pragma: no cover - the worker track never refuses
            self._discard_conversation(conversation_id)
            self._store.set_status(
                row.id,
                status="failed",
                expect=("queued", "paused"),
                error="the runtime refused the worker",
            )
            self._publish_state()
            return False
        if not self._store.attach_turn(row.id, turn_id=turn_id, conversation_id=conversation_id):
            # The row left play while this worker was being started — cancelled, or removed by
            # another window. Unwind both halves of the start: the turn the person cancelled a
            # moment before we took it, and the conversation that now names nothing.
            log.info("queue: row %s left play before its worker attached; unwinding", row.id)
            await self._runtime.cancel(turn_id, reason="system")
            self._discard_conversation(conversation_id)
            return False
        log.info(
            "queue: row %s running — worker turn %s in conversation %s",
            row.id,
            turn_id,
            conversation_id,
        )
        self._publish_state()
        return True

    def _close(self, job_id: str, conversation_id: str, record: TurnRecord) -> None:
        """One worker's whole ending, run as the runtime hands over the record.

        The order is the ask's own sequence: *file the exchange where the click can find it*,
        then close the row, then ring the bell. The filing is first because everything after it
        describes a job whose report is already readable; if the filing fails — the person
        deleted the worker's conversation while it ran, and the v17 ``SET NULL`` cleared the
        row's pointer underneath us — the answer is not lost, it lands in the row's ``output``
        and the notice says it ended, and the failure is logged rather than swallowed.
        """
        status = _OUTCOME_TO_STATUS.get(record.outcome, "failed")
        try:
            self._conversations.file_turn(conversation_id, record)
        except Exception:
            log.exception(
                "queue: could not file worker turn %s into conversation %s",
                record.turn_id,
                conversation_id,
            )
        output = record.assistant_text
        truncated = len(output) > _OUTPUT_LIMIT
        if truncated:
            output = output[:_OUTPUT_LIMIT]
        if not self._store.finish(
            job_id,
            status=status,
            output=output,
            error=record.error,
            truncated=truncated,
        ):
            log.warning(
                "queue: row %s was already closed when worker turn %s ended",
                job_id,
                record.turn_id,
            )
        row = self._store.get(job_id)
        # The row can be gone between the finish and this read only in a build that lets a
        # removal race a closing worker; the notice keeps its sentence about the ending and
        # loses its pointer, which is the same shape the v17 SET NULL law paints.
        prompt = row.prompt if row is not None else ""
        conversation_id = (row.conversation_id or "") if row is not None else ""
        self._publish_notice(
            QueueNotice(
                queue_id=job_id,
                kind=status,  # type: ignore[arg-type]
                sentence=self._sentence(status, prompt, record),
                conversation_id=conversation_id,
            )
        )
        self._publish_state()
        # A seat just freed. This is the "automatically restarted when possible" half of the
        # ask arriving on its own legs: the paused row one finish made eligible is started by
        # the pump this line asks for.
        self._request_pump()

    @staticmethod
    def _sentence(status: str, prompt: str, record: TurnRecord) -> str:
        who = f"A queued job — {_snippet(prompt)}"
        if status == "done":
            return f"{who} finished. Open Jobs queue to read its report."
        if status == "failed":
            reason = _snippet(record.error or "no reason recorded", 120)
            return f"{who} failed: {reason}. Open Jobs queue to read what it got."
        if status == "cancelled":
            return f"{who} was cancelled. Its partial answer is in its conversation."
        return f"A queued job — {_snippet(prompt)} — ended ({status})."

    def _discard_conversation(self, conversation_id: str) -> None:
        """Throw away a conversation a start that lost created. §6: no orphan transcripts."""
        deletion = self._conversations.delete_conversation(conversation_id)
        if deletion.problem:  # pragma: no cover - the row is minutes old and nobody's target
            log.warning(
                "queue: orphan conversation %s could not be discarded: %s",
                conversation_id,
                deletion.problem,
            )

    # ------------------------------------------------------------------- the surface

    def surface(self) -> QueueSurface:
        rows = self._store.rows()
        return QueueSurface(
            rows=tuple(
                QueueRow(
                    id=row.id,
                    prompt=row.prompt,
                    status=row.status,  # type: ignore[arg-type]
                    conversation_id=row.conversation_id,
                    turn_id=row.turn_id,
                    created_at=row.created_at,
                    started_at=row.started_at,
                    finished_at=row.finished_at,
                    output=row.output,
                    error=row.error,
                    truncated=row.truncated,
                )
                for row in rows
            ),
            #: The ceiling read off the live config, every frame — ADR-200's posture: the
            #: panel's number is the number this engine is applying now, not the one painted
            #: before somebody else's window patched it.
            max_workers=self._config.queue_workers,
            running=self._store.running_count(),
            #: Whole-queue, not this page's window — the chip's number is a claim about the
            #: queue, and past QUEUE_LIMIT rows the painted list proves only the window.
            waiting=self._store.waiting_count(),
            truncated=len(rows) >= QUEUE_LIMIT,
        )

    def _publish_state(self) -> None:
        if self._bus is None:
            return
        self._bus.publish("queue.state", self.surface(), replay=False)

    def _publish_notice(self, notice: QueueNotice) -> None:
        if self._bus is None:
            return
        self._bus.publish("queue.notice", notice, replay=False)
