"""The reasoning-leak guard (ADR-004, as amended by ADR-087).

Strata streams real chain-of-thought in ``reasoning_content``. This file is the regression
test that keeps it on the backend side of the boundary: not in logs, not in stored history,
not in the replay buffer, and not on the bus unless a window asked for it with
``thinking.show``. The boundary is a door now rather than a wall, and the four checks below
run on both sides of that door — with the channel shut they are the original ADR-004
assertions, and with it open they are the reason the amendment is narrow.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from maximus.events import ThinkingDelta
from maximus.llm.types import ContentDelta, ReasoningDelta
from maximus.server.bus import EventBus
from tests.conftest import FakeProvider, collect, make_runtime, wait_idle

SENTINEL = "PRIVATE-THOUGHT-DO-NOT-LEAK-8f21c0"


async def frames_a_window_saw(
    bus: EventBus, provider: FakeProvider, *, ask: bool | None
) -> list[dict[str, Any]]:
    """Run one turn and return the frames a window saw *while it was watching*.

    ``collect`` reads the replay buffer, which is exactly the thing under test here: a frame
    that is never buffered is invisible to it. So this subscribes first, the way a real socket
    does, and drains the live queue.

    ``ask`` is what that window did with the switch: ``True`` opened the channel, ``False``
    closed one that was already closed, and ``None`` never sent ``thinking.show`` at all — the
    only way to test the shipped default instead of a state the test itself asked for.
    """  # fmt: skip
    sub = bus.subscribe(replay_from=0)
    runtime = make_runtime(provider, bus)
    if ask is not None:
        runtime.apply_thinking_shown(ask)
    await runtime.submit("q")
    await wait_idle(runtime)
    events = list(sub.replay)
    while not sub.queue.empty():
        events.append(sub.queue.get_nowait())
    bus.unsubscribe(sub)
    return [e.model_dump(mode="json") for e in events]


async def test_reasoning_text_never_reaches_the_event_bus(bus):
    """A window that never sent ``thinking.show`` is handed no reasoning at all.

    Read off the live subscription rather than off ``collect``. An earlier draft of this check
    asserted against the replay buffer, and the buffer cannot hold a ``thinking.delta`` by
    design — the bus refuses that type — so the assertion held with the publish gate removed and
    with the channel open at startup. Measured 2026-10-24: both of those mutations passed it.
    """
    provider = FakeProvider(
        [
            ReasoningDelta(text=SENTINEL),
            ReasoningDelta(text=" more private deliberation"),
            ContentDelta(text="a clean public answer"),
        ]
    )
    frames = await frames_a_window_saw(bus, provider, ask=None)

    wire = json.dumps(frames)
    assert SENTINEL not in wire
    assert "private deliberation" not in wire
    assert "thinking.delta" not in wire
    # The guard drops a frame type, not the turn: the answer still arrives whole.
    assert [e["payload"]["text"] for e in frames if e["type"] == "token.delta"] == [
        "a clean public answer"
    ]


async def test_reasoning_is_still_consumed_to_drive_progress(bus):
    """Dropping the text must not drop the signal that the model is thinking."""
    provider = FakeProvider([ReasoningDelta(text=SENTINEL), ContentDelta(text="done")])
    runtime = make_runtime(provider, bus)
    await runtime.submit("q")
    await wait_idle(runtime)

    phases = [e["payload"]["phase"] for e in collect(bus) if e["type"] == "status.phase"]
    assert "thinking" in phases


async def test_reasoning_never_reaches_logs(bus, caplog):
    provider = FakeProvider([ReasoningDelta(text=SENTINEL), ContentDelta(text="ok")])
    runtime = make_runtime(provider, bus)
    with caplog.at_level(logging.DEBUG, logger="maximus"):
        await runtime.submit("q")
        await wait_idle(runtime)

    assert SENTINEL not in caplog.text


async def test_reasoning_never_reaches_stored_history(bus):
    provider = FakeProvider([ReasoningDelta(text=SENTINEL), ContentDelta(text="public")])
    runtime = make_runtime(provider, bus)
    await runtime.submit("q")
    await wait_idle(runtime)

    stored = json.dumps([m.model_dump() for m in runtime.history_snapshot()])
    assert SENTINEL not in stored
    assert "public" in stored


# ----------------------------------------------------------------- the door ADR-087 opened
#
# Every assertion above holds with the channel shut, which is the shipped default. These hold
# with it open, which is the only state a person can put it in.


async def test_a_window_that_asks_is_handed_the_reasoning_it_asked_for(bus):
    provider = FakeProvider(
        [
            ReasoningDelta(text=SENTINEL),
            ReasoningDelta(text=" more"),
            ContentDelta(text="public"),
        ]
    )
    frames = await frames_a_window_saw(bus, provider, ask=True)
    deltas = [e["payload"]["text"] for e in frames if e["type"] == "thinking.delta"]
    assert deltas == [SENTINEL, " more"]
    # The answer is still the answer: opening the channel adds a frame type, it does not move
    # the reasoning into the text the person reads or the row the store keeps.
    assert "".join(e["payload"]["text"] for e in frames if e["type"] == "token.delta") == "public"


async def test_an_open_channel_leaves_nothing_in_the_replay_buffer(bus):
    """The frame a reconnect would most regret replaying is the one that cannot be replayed.

    ``collect`` reads the buffer from the start, so an empty answer here is the bus's own
    ``NEVER_REPLAY_TYPES`` rule doing its job rather than a call site remembering to pass
    ``replay=False``. That is defence in depth, and it has a cost worth naming: while this rule
    stands, the call-site flag cannot be observed on its own — it was proven to matter only with
    the rule removed as well (ADR-087).
    """
    provider = FakeProvider([ReasoningDelta(text=SENTINEL), ContentDelta(text="public")])
    await frames_a_window_saw(bus, provider, ask=True)
    wire = json.dumps(collect(bus))
    assert SENTINEL not in wire
    assert "thinking.delta" not in wire


async def test_an_open_channel_still_never_reaches_logs(bus, caplog):
    provider = FakeProvider([ReasoningDelta(text=SENTINEL), ContentDelta(text="ok")])
    runtime = make_runtime(provider, bus)
    runtime.apply_thinking_shown(True)
    with caplog.at_level(logging.DEBUG, logger="maximus"):
        await runtime.submit("q")
        await wait_idle(runtime)

    assert SENTINEL not in caplog.text


async def test_an_open_channel_still_never_reaches_stored_history(bus):
    provider = FakeProvider([ReasoningDelta(text=SENTINEL), ContentDelta(text="public")])
    runtime = make_runtime(provider, bus)
    runtime.apply_thinking_shown(True)
    await runtime.submit("q")
    await wait_idle(runtime)

    stored = json.dumps([m.model_dump() for m in runtime.history_snapshot()])
    assert SENTINEL not in stored
    assert "public" in stored


def test_the_bus_will_not_buffer_reasoning_even_when_asked_to(bus):
    """The rule lives in the bus, not in the courtesy of its callers."""
    bus.publish("thinking.delta", ThinkingDelta(text=SENTINEL), replay=True)
    assert "thinking.delta" not in json.dumps(collect(bus))
