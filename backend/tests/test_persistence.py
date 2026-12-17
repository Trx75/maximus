"""The runtime and the store together: what a turn leaves on disk, and what a restart reads back.

The unit tests for each side cannot catch the interesting failures — a turn that streams
correctly but is never written, a cancelled answer replayed to the model as if it were
finished, reasoning text sneaking into a row because the DB is a new surface nobody
thought about (ADR-004 says it must not be).
"""

from __future__ import annotations

import asyncio
import logging
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from maximus.agent.runtime import (
    DEFAULT_SYSTEM_PROMPT,
    INTERRUPTED_MARKER,
    TurnRecord,
    TurnRuntime,
)
from maximus.events import HistoryLoadCommand
from maximus.llm.types import ContentDelta, Message, ProviderError, ReasoningDelta
from maximus.server.app import _load_conversation, _start_conversation
from maximus.server.bus import EventBus
from maximus.store.conversations import ConversationStore
from maximus.store.db import connect, migrate
from tests.conftest import (
    FakeProvider,
    collect,
    make_runtime,
    types_of,
    wait_for,
    wait_idle,
)

SENTINEL = "PRIVATE-THOUGHT-DO-NOT-PERSIST-9b7d31"


@pytest.fixture
def store(tmp_path: Path):
    conn = connect(tmp_path / "maximus.db")
    migrate(conn)
    yield ConversationStore(conn)
    conn.close()


def runtime_with_store(provider: FakeProvider, bus, store: ConversationStore) -> TurnRuntime:
    return make_runtime(provider, bus, on_turn_record=store.record_turn)


async def test_a_completed_turn_is_written_as_two_rows(bus, store):
    provider = FakeProvider([ContentDelta(text="Hel"), ContentDelta(text="lo")])
    runtime = runtime_with_store(provider, bus, store)
    await runtime.submit("greet me")
    await wait_idle(runtime)

    rows = store.transcript()
    assert [(r.role, r.content, r.state) for r in rows] == [
        ("user", "greet me", "complete"),
        ("assistant", "Hello", "complete"),
    ]
    assert {r.turn_id for r in rows} == {rows[0].turn_id}


async def test_a_cancelled_answer_is_kept_and_marked_on_reload(bus, store, tmp_path: Path):
    provider = FakeProvider(
        [ContentDelta(text="Once upon"), ContentDelta(text=" a time")], delay_s=0.05
    )
    runtime = runtime_with_store(provider, bus, store)
    turn_id, _ = await runtime.submit("a long story")
    # Cancel only once an answer has actually started. Cancelling before the first token
    # tests a different path (the runtime's backstop), and there the partial really is
    # empty — asserting a partial there would be asserting a fiction.
    await wait_for(lambda: "token.delta" in types_of(collect(bus)))
    await runtime.cancel(turn_id)
    await wait_idle(runtime)

    rows = store.transcript()
    assistant = [r for r in rows if r.role == "assistant"][-1]
    assert assistant.state == "cancelled"
    assert assistant.content.startswith("Once upon"), "the partial answer must survive"

    # A second process reading the same file must present it as truncated, not as finished.
    reopened = connect(tmp_path / "maximus.db")
    migrate(reopened)
    history = ConversationStore(reopened).history_for_model(limit=10)
    reopened.close()
    last = history[-1].content
    assert last is not None
    assert last.endswith(INTERRUPTED_MARKER)

    # And the live runtime agrees with the reloaded one.
    assert runtime.history_snapshot()[-1].content == history[-1].content


async def test_a_failed_turn_is_recorded_but_not_replayed_to_the_model(bus, store):
    # fail_after, not error: a turn that produced text and then lost the transport is the
    # case that matters. A provider that fails before streaming has no partial to record.
    provider = FakeProvider(
        [ContentDelta(text="half an answer")],
        fail_after=ProviderError("http_503", "server went away", retryable=True),
    )
    runtime = runtime_with_store(provider, bus, store)
    await runtime.submit("do the thing")
    await wait_idle(runtime)

    rows = store.transcript()
    assert [r.state for r in rows] == ["complete", "failed"], "the attempt must be on the record"
    assert [m.role for m in store.history_for_model(limit=10)] == ["user"]
    assert [m.role for m in runtime.history_snapshot()] == ["user"]


async def test_reasoning_text_never_reaches_the_database(bus, store):
    """ADR-004's "never persisted" now has a new surface to hold on to: SQLite."""
    provider = FakeProvider(
        [
            ReasoningDelta(text=SENTINEL),
            ContentDelta(text="a clean public answer"),
        ]
    )
    runtime = runtime_with_store(provider, bus, store)
    await runtime.submit("think about it")
    await wait_idle(runtime)

    blob = " ".join(f"{r.role}:{r.content}" for r in store.transcript())
    assert SENTINEL not in blob
    assert blob.count("a clean public answer") == 1


async def test_a_broken_store_does_not_break_the_turn(bus, store, caplog):
    def explode(_record) -> None:
        msg = "disk on fire"
        raise RuntimeError(msg)

    provider = FakeProvider([ContentDelta(text="still answers")])
    runtime = make_runtime(provider, bus, on_turn_record=explode)
    with caplog.at_level(logging.ERROR, logger="maximus.agent"):
        await runtime.submit("hi")
        await wait_idle(runtime)

    assert store.count() == 0, "the store was never written to, which is the point"
    assert "could not record turn" in caplog.text, "a failed write must be reported, not hidden"
    assert provider.calls == 1
    assert runtime.history_snapshot(), "the conversation itself continues"


async def test_a_restarted_backend_continues_the_conversation(bus, store, tmp_path: Path):
    """Resume-on-launch, end to end: write, reopen, and check what the model is shown."""
    first = FakeProvider([ContentDelta(text="Paris")])
    runtime = runtime_with_store(first, bus, store)
    await runtime.submit("capital of France?")
    await wait_idle(runtime)

    reopened = connect(tmp_path / "maximus.db")
    migrate(reopened)
    reloaded = ConversationStore(reopened)
    second = FakeProvider([ContentDelta(text="It is Paris.")])
    restarted = TurnRuntime(
        second,
        bus,
        history=reloaded.history_for_model(limit=30),
        on_turn_record=reloaded.record_turn,
        health_interval_s=0.05,
    )
    await restarted.submit("and its population?")
    await wait_idle(restarted)

    sent = second.last_messages
    assert sent is not None
    assert [(m.role, m.content) for m in sent] == [
        ("system", DEFAULT_SYSTEM_PROMPT),
        ("user", "capital of France?"),
        ("assistant", "Paris"),
        ("user", "and its population?"),
    ]
    reopened.close()


async def test_the_record_carries_the_model_that_was_actually_serving(bus, store):
    provider = FakeProvider([ContentDelta(text="ok")])
    runtime = runtime_with_store(provider, bus, store)
    await runtime.refresh_health()  # discovers the model, as the health loop does
    await runtime.submit("hi")
    await wait_idle(runtime)

    assistant = [r for r in store.transcript() if r.role == "assistant"][-1]
    assert assistant.model == "fake-model-for-tests"


async def test_nothing_is_written_for_a_turn_that_was_never_accepted(bus, store):
    """A rejected submit must not leave a phantom user message behind."""
    provider = FakeProvider([ContentDelta(text="a")], delay_s=0.05)
    runtime = runtime_with_store(provider, bus, store)
    await runtime.submit("first")
    await wait_for(lambda: runtime.active_turn_id is not None)
    _second_id, accepted = await runtime.submit("second while busy")
    assert not accepted
    await wait_idle(runtime)

    assert [r.content for r in store.transcript() if r.role == "user"] == ["first"]


def test_the_store_survives_a_reopen_after_an_unclean_exit(tmp_path: Path):
    """WAL is the durability claim; here the file is reopened without a clean close."""
    conn = connect(tmp_path / "maximus.db")
    migrate(conn)
    ConversationStore(conn).record_turn(
        TurnRecord(turn_id="t_x", user_text="q", assistant_text="a", outcome="complete")
    )
    del conn  # no close(): the WAL file is what a crash leaves behind

    reopened = connect(tmp_path / "maximus.db")
    migrate(reopened)
    assert [m.content for m in ConversationStore(reopened).history_for_model(limit=5)] == [
        "q",
        "a",
    ]
    reopened.close()


def test_connect_creates_its_directory(tmp_path: Path):
    nested = tmp_path / "deep" / "down" / "maximus.db"
    conn = connect(nested)
    migrate(conn)
    assert nested.exists()
    conn.close()


def test_a_write_that_violates_a_check_constraint_is_not_silently_accepted(store):
    with pytest.raises(sqlite3.IntegrityError):
        # `state` is a Literal, so a typed caller cannot even write this; the database has
        # to refuse it too, because rows also arrive from a file someone else wrote.
        store.append(role="user", content="x", state="nonsense")


async def test_an_answer_less_turn_is_recorded_but_never_replayed_as_an_answer(bus, store):
    provider = FakeProvider([ReasoningDelta(text="thinking")], finish="length")
    runtime = runtime_with_store(provider, bus, store)
    await runtime.submit("list everything")
    await wait_idle(runtime)

    assert [r.role for r in store.transcript()] == ["user"], "no phantom assistant row"
    assert [m.role for m in store.history_for_model(limit=10)] == ["user"]


class _ARestartingTurn:
    """A runtime-shaped seam whose OLD turn settles and a NEW one lands during the stop.

    The race shape itself, not a real TurnRuntime: ``_load_conversation`` only ever reads
    ``active_turn_id`` and calls ``load_history`` on the runtime, and this object answers
    exactly those. (A3, 2026-11-12 audit: the sibling ``_start_conversation`` has guarded
    this window since 2026-10-16; ``_load_conversation`` copied its docstring's atomicity
    claim without copying the guard, and this class is the window that claim denied.)
    """

    def __init__(self) -> None:
        self.active_turn_id: str | None = "turn-1"
        self.history_loaded: list[Message] | None = None

    async def cancel_and_settle(self, turn_id: str, *, reason: str = "user") -> bool:
        assert turn_id == "turn-1" and reason == "user"
        self.active_turn_id = None
        await asyncio.sleep(0.05)  # the handler's awaits are where the window sits
        self.active_turn_id = "turn-2"
        return True

    def load_history(self, history: list[Message]) -> bool:
        self.history_loaded = history
        return self.active_turn_id is None


async def test_a_turn_started_midway_through_a_load_moves_no_boundary(bus, store):
    """The load must be able to say no after its awaits, like its sibling already does.

    ``_record`` files an exchange under whatever conversation is current when the turn
    FINISHES — the invariant both boundary docstrings cite. If the handler pressed on after
    a mid-stop restart, the store's append target would have moved (``load_conversation``)
    while the runtime refused the history swap, and the new turn's exchange would land in
    the conversation that was just loaded. The refusal sentence is the sibling's, word for
    word: the person gets the same answer from the same race at either boundary.
    """
    old = store.active_conversation_id()
    store.append(role="user", content="in the older conversation")
    current = store.new_conversation()
    store.append(role="user", content="kept in the current conversation")

    runtime = _ARestartingTurn()
    # The refusal frame is published replay=False, so it has to be watched for, not read out
    # of the replay buffer afterwards - a collect() after the fact sees nothing either way.
    sub = bus.subscribe(replay_from=0)
    await _load_conversation(
        HistoryLoadCommand(type="history.load", conversation_id=old), runtime, store, bus, None
    )
    frames = list(sub.replay)
    while not sub.queue.empty():
        frames.append(sub.queue.get_nowait())
    bus.unsubscribe(sub)

    loaded = [e.model_dump(mode="json") for e in frames if e.type == "conversation.loaded"]
    assert loaded, "the load answered one way or the other"
    assert (
        "a new turn started while the running one was being stopped"
        in (loaded[-1]["payload"].get("problem") or "")
    )
    assert runtime.history_loaded is None, "the in-memory history was never swapped"
    assert store.active_conversation_id() == current, "the append target never moved"
    assert [m.content for m in store.history_for_model(limit=10)] == [
        "kept in the current conversation"
    ]


class _ASlowStoppingTurn:
    """A runtime-shaped seam that stays inside the stop until the test lets it go.

    The single-flight shape itself (A-minor, 2026-11-12 audit): both boundary handlers await
    ``cancel_and_settle`` before they touch the store, so a second press that lands during
    that await runs its own ``turn_id`` check while the FIRST press is still mid-stop — the
    turn is not settled yet, so the second press sees a turn, starts stopping it too, and
    both go on to move the store. A fake runtime whose settle waits on an event makes that
    window deterministic instead of raced. It answers exactly what the handlers read:
    ``active_turn_id``, ``cancel_and_settle`` and ``start_new_conversation``.
    """

    def __init__(self) -> None:
        self.active_turn_id: str | None = "turn-1"
        self.settling = asyncio.Event()
        self._release = asyncio.Event()

    async def cancel_and_settle(self, turn_id: str, *, reason: str = "user") -> bool:
        self.settling.set()
        await self._release.wait()
        self.active_turn_id = None
        return True

    def start_new_conversation(self) -> bool:
        return self.active_turn_id is None

    def load_history(self, history: list[Message]) -> bool:
        # The load boundary's one move after the stop, mirrored with the real
        # TurnRuntime's rule (refuse while a turn is in flight). This fake rides BOTH
        # boundaries' double-press tests; the checker now names each boundary's seam
        # (app.py's ConversationNewRuntime / ConversationLoadRuntime, 2026-11-12 audit),
        # and a fixture for the load window that cannot answer its own move is a fixture
        # whose flow only avoids the call by luck.
        return self.active_turn_id is None


def _drain(bus: EventBus, sub: Any) -> list[dict[str, Any]]:
    frames = [e.model_dump(mode="json") for e in sub.replay]
    while not sub.queue.empty():
        frames.append(sub.queue.get_nowait().model_dump(mode="json"))
    bus.unsubscribe(sub)
    return frames


async def test_two_new_conversation_presses_move_exactly_one_boundary(bus: EventBus, store) -> None:
    """One boundary per press, and the second press is ANSWERED, not swallowed.

    Two ``conversation.new`` frames in a row — the double-click on the same button — must not
    close the conversation twice: that would open a conversation, close it empty a moment
    later, and hand every window two ``conversation.started`` frames whose conversation ids
    disagree. The refusal keeps the house shape of every other boundary refusal: an honest
    ``problem`` sentence on the same frame type, replayed to nobody.
    """
    old = store.active_conversation_id()
    store.append(role="user", content="worth a boundary")
    runtime = _ASlowStoppingTurn()
    sub = bus.subscribe(replay_from=0)

    # The second press rides as its own task, because that is exactly what _spawn does with
    # its frame; the test awaiting it inline would sit inside the SECOND press's own stop
    # before the release line runs - the unguarded tree hangs the fixture that way, and the
    # hung fixture is a test bug, not the finding.
    first = asyncio.create_task(_start_conversation(runtime, store, bus))
    await runtime.settling.wait()  # the first press is now mid-stop, inside its await
    second = asyncio.create_task(_start_conversation(runtime, store, bus))
    await asyncio.sleep(0.05)  # let the second press reach its refusal, or its own stop
    runtime._release.set()
    await asyncio.gather(first, second)

    frames = _drain(bus, sub)
    started = [e for e in frames if e["type"] == "conversation.started"]
    assert len(started) == 2, "both presses answered on the wire"
    boundaries = [e for e in started if e["payload"].get("conversation_id")]
    refusals = [e for e in started if e["payload"].get("problem")]
    assert len(boundaries) == 1, f"the store moved once: {started}"
    assert boundaries[0]["payload"]["closed_conversation_id"] == old
    assert "already being started" in refusals[0]["payload"]["problem"]
    assert store.active_conversation_id() == boundaries[0]["payload"]["conversation_id"]


async def test_a_load_that_lands_while_a_boundary_runs_is_refused(bus: EventBus, store) -> None:
    """The guard covers BOTH boundary shapes — a load racing a new is the same double move.

    ``history.load`` and ``conversation.new`` both stop a turn and then move the store's
    append target; whichever pair presses twice, the second one must be told to wait rather
    than quietly moving a second boundary under the first.
    """
    # The load target must be a PAST conversation: the store's own refusal - "that is the
    # conversation you are already in" - fires synchronously on a current one and answers
    # before the guard's window is ever reached. (Red 1's witness of this test caught the
    # fixture spelling it wrong; the retake below is the red that pins the finding.)
    store.append(role="user", content="the first conversation")
    older = store.new_conversation()
    store.append(role="user", content="the older conversation")
    store.new_conversation()
    store.append(role="user", content="the current conversation")
    current = store.active_conversation_id()

    runtime = _ASlowStoppingTurn()
    sub = bus.subscribe(replay_from=0)
    first = asyncio.create_task(_start_conversation(runtime, store, bus))
    await runtime.settling.wait()
    second = asyncio.create_task(
        _load_conversation(
            HistoryLoadCommand(type="history.load", conversation_id=older),
            runtime,
            store,
            bus,
            None,
        )
    )
    await asyncio.sleep(0.05)
    runtime._release.set()
    await asyncio.gather(first, second)

    frames = _drain(bus, sub)
    loaded = [e for e in frames if e["type"] == "conversation.loaded"]
    assert loaded, "the load answered one way or the other"
    assert "already being started" in (loaded[-1]["payload"].get("problem") or "")
    assert store.active_conversation_id() != current, "only the new-conversation boundary moved it"
