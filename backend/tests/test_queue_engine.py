"""The seats, the pump, and the endings — the queue's decisions, run for real (ADR-202).

``test_queue_store.py`` pins the table; this file pins the one rule the ask is made of, in
the shape the person said it:

    add a job; over the max it is PAUSED; it comes back AUTOMATICALLY when a seat frees.

That sentence is graded here through the REAL runtime and the real stores — the workers are
real turns over the scripted provider, the transcripts are rows in the same database the
panel reads — because the promise spans the seam between the three, and a fake runtime would
make every interesting assertion a conversation between two fixtures. (The scheduler suite
made the same call for the same reason; the shared ``FakeProvider`` and ``make_runtime`` come
from ``conftest``.)

What each pin protects:

* **The seat ceiling is the engine's, read from the live config every seat.** At the ceiling
  the row says ``paused`` and no worker was ever started for it; ``apply_config`` moves the
  number and the very next pump honours it — ADR-200's live-knob posture, in a third seat.
* **The auto-restart has no timer.** The finish of one worker is the event that starts the
  next; a restart parks the rows whose workers died and its first pump re-runs them — into
  the transcript they already had, so one job reads as one exchange.
* **The row's ending is written once, by whoever reaches it first** — a cancel of a running
  worker closes through the turn's own record, not by hand.
* **The exchange is filed where the click can find it, before the bell rings.** The worker's
  answer lands in the worker's own conversation, and the human's append target never moved;
  the notice then announces the ending in words about the ending.
* **§6 with files** — removing a row deletes its conversation first, and a refusal to delete
  keeps the row too.

The scripted provider's ``delay_s`` is load-bearing: these tests ask about a row *while its
worker is streaming*, and a provider that answers instantly turns "running" into a state no
poll can catch. It is pacing, not policy — the asserted facts are the statuses, ids and
sentences.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest

from maximus.config import JobsConfig
from maximus.events import Event
from maximus.jobs.queue import QueueEngine
from maximus.llm.types import ContentDelta, ProviderUnavailable
from maximus.server.bus import EventBus, Subscription
from maximus.store.conversations import ConversationStore
from maximus.store.db import connect, migrate
from maximus.store.queue import QueueStore
from tests.conftest import FakeProvider, make_runtime, wait_for

# A worker's answer, streamed in two chunks with a beat between them: long enough that the
# tests can ask what the row says while it is still true, short enough that the suite does
# not notice.
ANSWER = ["working on it", " — all done"]
STREAM_DELAY = 0.05


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[object]:
    connection = connect(tmp_path / "maximus.db")
    migrate(connection)
    yield connection
    connection.close()


class Stamps:
    """The store's clock, moved by the test — the queue is an ordering; see the store file."""

    def __init__(self, start: datetime) -> None:
        self._at = start

    def iso(self) -> str:
        return self._at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def provider_answer(*, delay: float = STREAM_DELAY) -> FakeProvider:
    return FakeProvider(events=[ContentDelta(text=chunk) for chunk in ANSWER], delay_s=delay)


def make_engine(
    conn,
    bus: EventBus,
    provider: FakeProvider,
    transcripts: ConversationStore,
    *,
    workers: int,
) -> tuple[QueueEngine, QueueStore, FakeProvider]:
    stamps = Stamps(datetime(2026, 11, 24, 9, 0, tzinfo=UTC))
    store = QueueStore(conn, now=stamps.iso)
    runtime = make_runtime(provider, bus)
    engine = QueueEngine(
        queue=store,
        conversations=transcripts,
        runtime=runtime,
        config=JobsConfig(queue_workers=workers),
        bus=bus,
    )
    return engine, store, provider


def _drain(subscription: Subscription) -> list[Event]:
    """Everything the bus has sent since ``subscription`` attached."""
    events, subscription.replay = list(subscription.replay), []
    while not subscription.queue.empty():
        events.append(subscription.queue.get_nowait())
    return events


def notices(subscription: Subscription) -> list[dict[str, object]]:
    return [
        event.model_dump(mode="json")["payload"]
        for event in _drain(subscription)
        if event.type == "queue.notice"
    ]


def status_of(store: QueueStore, job_id: str) -> str:
    row = store.get(job_id)
    assert row is not None, "the row vanished"
    return row.status


async def wait_status(store: QueueStore, job_id: str, wanted: str, budget_s: float = 3.0) -> None:
    await wait_for(lambda: status_of(store, job_id) == wanted, budget_s)


async def settle(engine: QueueEngine) -> None:
    """Stop the pump so no task outlives the test that started it."""
    await engine.stop()


# ------------------------------------------------------------------- a press takes a seat


async def test_a_pressed_prompt_opens_a_row_and_a_worker_runs_it(conn, bus: EventBus) -> None:
    transcripts = ConversationStore(conn)
    engine, store, provider = make_engine(conn, bus, provider_answer(), transcripts, workers=2)
    await engine.start()
    sub = bus.subscribe(replay_from=0)
    row = engine.enqueue("recount the downloads folder")

    await wait_status(store, row.id, "running")
    live = store.get(row.id)
    assert live is not None and live.turn_id != ""  # ``running`` always names its worker's turn
    await wait_status(store, row.id, "done")
    await settle(engine)

    closed = store.get(row.id)
    assert closed is not None
    assert closed.output == "".join(ANSWER)  # the whole answer rides the row, up to its limit
    assert closed.truncated is False
    assert provider.calls == 1
    # The bell rang, in words about the ending and carrying the prompt's own words.
    fired = notices(sub)
    assert len(fired) == 1
    assert fired[0]["kind"] == "done"
    assert "recount the downloads folder" in str(fired[0]["sentence"])
    assert fired[0]["conversation_id"] == closed.conversation_id


# ------------------------------------------------------------------ the seat ceiling


async def test_over_the_ceiling_the_new_row_says_paused_and_no_worker_was_ever_started(
    conn, bus: EventBus
) -> None:
    transcripts = ConversationStore(conn)
    engine, store, provider = make_engine(conn, bus, provider_answer(), transcripts, workers=1)
    await engine.start()
    first = engine.enqueue("first job")
    await wait_status(store, first.id, "running")

    second = engine.enqueue("second job")
    await wait_status(store, second.id, "paused")
    paused = store.get(second.id)
    assert paused is not None
    assert paused.turn_id == ""  # the pause kept its promise: nothing was ever run for it
    assert paused.conversation_id is None  # and no transcript was opened for a row that waited
    # The surface tells the whole story the panel paints: one seat, one taken, one owed.
    surface = engine.surface()
    assert surface.max_workers == 1 and surface.running == 1 and surface.waiting == 1

    # The auto-restart, arriving on its own legs: the first worker's finish is the event.
    await wait_status(store, second.id, "running")
    await wait_status(store, second.id, "done")
    await wait_status(store, first.id, "done")
    await settle(engine)
    assert provider.calls == 2  # two rows, two workers — the second started by the finish


async def test_a_live_patch_to_the_ceiling_takes_the_next_seats_without_a_restart(
    conn, bus: EventBus
) -> None:
    transcripts = ConversationStore(conn)
    engine, store, _ = make_engine(conn, bus, provider_answer(), transcripts, workers=1)
    await engine.start()
    first = engine.enqueue("job one")
    await wait_status(store, first.id, "running")
    second = engine.enqueue("job two")
    third = engine.enqueue("job three")
    await wait_status(store, second.id, "paused")
    await wait_status(store, third.id, "paused")

    engine.apply_config(JobsConfig(queue_workers=3))
    assert engine.surface().max_workers == 3  # the panel's number is the engine's, this second
    # The raised ceiling binds on the next seats taken — both paused rows are pulled back.
    await wait_status(store, second.id, "done")
    await wait_status(store, third.id, "done")
    await settle(engine)


def test_a_live_patch_at_boot_before_the_loop_exists_does_not_kill_the_launch(
    conn, bus: EventBus
) -> None:
    # The supervised launch's own shape, and a corpus run found it: ``serve()`` builds the
    # settings service before the server starts, and ``SettingsService.__init__`` folds the
    # saved overlay into ``apply_config`` there — no running loop yet. Handing
    # ``asyncio.create_task`` that call was ``RuntimeError: no running event loop``, and the
    # process-guard test died on a ``maximus serve`` that exited 1 before reporting a port:
    # every launch of every backend, killed by its own new queue. A dropped pump request
    # costs nothing at this point — the rows are the state, and ``start()``'s first pump
    # drains them once the loop exists. This test is SYNC on purpose: no loop is the shape.
    transcripts = ConversationStore(conn)
    engine, store, _ = make_engine(conn, bus, provider_answer(), transcripts, workers=1)
    engine.apply_config(JobsConfig(queue_workers=3))
    row = engine.enqueue("pressed before the loop existed")
    assert store.get(row.id) is not None
    assert engine._pump_task is None, "no task was started, and none could have been"


async def test_the_surface_counts_the_queue_not_the_starting_list(conn, bus: EventBus) -> None:
    # A sync check before the pump gets a beat: ``enqueue`` requests a drain, it does not run
    # one inline — and the surface between the press and the pump must still count honestly.
    transcripts = ConversationStore(conn)
    engine, _, _ = make_engine(conn, bus, provider_answer(delay=0.0), transcripts, workers=1)
    row_a = engine.enqueue("first")
    row_b = engine.enqueue("second")
    surface = engine.surface()
    assert [entry.id for entry in surface.rows] == [row_b.id, row_a.id]  # newest first
    assert surface.running == 0 and surface.waiting == 2 and surface.truncated is False
    await settle(engine)


# --------------------------------------------------------- the exchange, filed where it lives


async def test_the_answer_is_filed_in_the_workers_own_conversation_and_the_human_never_moves(
    conn, bus: EventBus
) -> None:
    transcripts = ConversationStore(conn)
    mine = transcripts.new_conversation()  # the person's append target, a worker can never take
    engine, store, _ = make_engine(conn, bus, provider_answer(), transcripts, workers=1)
    await engine.start()
    row = engine.enqueue("read the invoices")
    await wait_status(store, row.id, "done")
    await settle(engine)

    closed = store.get(row.id)
    assert closed is not None and closed.conversation_id is not None
    messages = conn.execute(
        "SELECT role, content FROM messages WHERE conversation_id = ? ORDER BY rowid",
        (closed.conversation_id,),
    ).fetchall()
    assert [(row_["role"], row_["content"]) for row_ in messages] == [
        ("user", "read the invoices"),
        ("assistant", "".join(ANSWER)),
    ]
    # The quiet law at the seam the engine shares: the filing moved the target for one
    # ``record_turn`` and moved it back — the person's next words are still theirs.
    assert transcripts.active_conversation_id() == mine
    transcripts.append(role="user", content="and now something of my own")
    mine_rows = conn.execute(
        "SELECT conversation_id FROM messages WHERE content = ?", ("and now something of my own",)
    ).fetchall()
    assert [row_["conversation_id"] for row_ in mine_rows] == [mine]


# ------------------------------------------------------------------------ the endings


async def test_cancelling_a_waiting_row_takes_it_out_before_anything_runs(
    conn, bus: EventBus
) -> None:
    transcripts = ConversationStore(conn)
    engine, store, provider = make_engine(conn, bus, provider_answer(), transcripts, workers=1)
    await engine.start()
    first = engine.enqueue("the one that runs")
    await wait_status(store, first.id, "running")
    second = engine.enqueue("the one that waits")
    await wait_status(store, second.id, "paused")

    assert await engine.cancel(second.id) is True
    await wait_status(store, second.id, "cancelled")
    cancelled = store.get(second.id)
    assert cancelled is not None and cancelled.turn_id == ""
    assert store.get(first.id) is not None and status_of(store, first.id) in ("running", "done")
    await wait_status(store, first.id, "done")
    await settle(engine)
    assert provider.calls == 1  # the cancelled row never reached the model


async def test_cancelling_a_running_row_closes_it_through_its_own_turn(conn, bus: EventBus) -> None:
    transcripts = ConversationStore(conn)
    engine, store, _ = make_engine(conn, bus, provider_answer(), transcripts, workers=1)
    await engine.start()
    row = engine.enqueue("too slow, stop it")
    await wait_status(store, row.id, "running")
    live = store.get(row.id)
    assert live is not None and live.turn_id != ""

    assert await engine.cancel(row.id) is True
    await wait_status(store, row.id, "cancelled")
    # The ending was written by the turn's record, not by hand: the exchange it got before
    # the stop is filed in its conversation, and the notice says "cancelled", not "failed".
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM messages WHERE conversation_id = ?",
        (live.conversation_id,),
    ).fetchone()["n"] > 0
    await settle(engine)


async def test_a_worker_that_cannot_answer_fails_the_row_in_words(conn, bus: EventBus) -> None:
    transcripts = ConversationStore(conn)
    asleep = FakeProvider(error=ProviderUnavailable("the engine is not answering"))
    engine, store, _ = make_engine(conn, bus, asleep, transcripts, workers=1)
    await engine.start()
    sub = bus.subscribe(replay_from=0)
    row = engine.enqueue("ask the sleeping engine")
    await wait_status(store, row.id, "failed")
    closed = store.get(row.id)
    assert closed is not None and closed.error != ""
    # The notice says it failed AND says why — the sentence the popup paints, built from the
    # record's own failure words rather than from a shrug.
    fired = [entry for entry in notices(sub) if entry["kind"] == "failed"]
    assert len(fired) == 1
    assert "ask the sleeping engine" in str(fired[0]["sentence"])
    await settle(engine)


# -------------------------------------------------------------------- the restart's half


async def test_a_launch_parks_rows_whose_workers_died_and_the_first_pump_reruns_them(
    conn, bus: EventBus
) -> None:
    # The dead row is planted, not run: it stands exactly where a killed process left it —
    # ``running``, with a turn id that no longer names anything.
    transcripts = ConversationStore(conn)
    stamps = Stamps(datetime(2026, 11, 24, 9, 0, tzinfo=UTC))
    store = QueueStore(conn, now=stamps.iso)
    dead_conversation = transcripts.create_quiet_conversation()
    planted = store.add("the report it never finished")
    store.attach_turn(
        planted.id, turn_id="t_from_a_dead_process", conversation_id=dead_conversation
    )

    provider = provider_answer()
    runtime = make_runtime(provider, bus)
    engine = QueueEngine(
        queue=store,
        conversations=transcripts,
        runtime=runtime,
        config=JobsConfig(queue_workers=1),
        bus=bus,
    )
    sub = bus.subscribe(replay_from=0)
    await engine.start()

    await wait_status(store, planted.id, "running")  # parked as paused, then re-run, same launch
    row = store.get(planted.id)
    assert row is not None
    assert row.conversation_id == dead_conversation  # the reuse law: one job, one exchange
    assert row.turn_id != "t_from_a_dead_process"  # a new worker, not the ghost's id
    fired = notices(sub)
    interrupted = [entry for entry in fired if entry["kind"] == "interrupted"]
    assert len(interrupted) == 1
    # The sentence promises the restart rather than just recording the death — and it names
    # the conversation the re-run went back into, so "read it" works from the popup too.
    assert "restarted" in str(interrupted[0]["sentence"])
    assert interrupted[0]["conversation_id"] == dead_conversation
    await wait_status(store, planted.id, "done")
    await settle(engine)


# ------------------------------------------------------------------- §6 at the queue's seam


async def test_remove_refuses_a_running_row_and_says_what_to_do_instead(
    conn, bus: EventBus
) -> None:
    transcripts = ConversationStore(conn)
    engine, store, _ = make_engine(conn, bus, provider_answer(), transcripts, workers=1)
    await engine.start()
    row = engine.enqueue("still working")
    await wait_status(store, row.id, "running")

    problem = engine.remove(row.id)
    assert "still running" in problem
    assert store.get(row.id) is not None  # the refusal changed nothing
    await wait_status(store, row.id, "done")
    await settle(engine)
    assert engine.remove(row.id) == ""
    assert store.get(row.id) is None


async def test_removing_a_closed_row_deletes_the_conversation_with_it_first(
    conn, bus: EventBus
) -> None:
    transcripts = ConversationStore(conn)
    engine, store, _ = make_engine(conn, bus, provider_answer(), transcripts, workers=1)
    await engine.start()
    row = engine.enqueue("finished business")
    await wait_status(store, row.id, "done")
    await settle(engine)
    closed = store.get(row.id)
    assert closed is not None and closed.conversation_id is not None
    conversation_id = closed.conversation_id

    assert engine.remove(row.id) == ""
    assert store.get(row.id) is None
    assert transcripts.has_conversation(conversation_id) is False  # §6: the exchange goes first
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM messages WHERE conversation_id = ?", (conversation_id,)
    ).fetchone()["n"] == 0  # and its rows with it — no orphan transcript


async def test_removing_a_row_that_is_not_there_says_so(conn, bus: EventBus) -> None:
    transcripts = ConversationStore(conn)
    engine, _, _ = make_engine(conn, bus, provider_answer(), transcripts, workers=1)
    assert engine.remove("q_nope") == "no queued job with that id is stored here"
