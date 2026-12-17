"""The replay buffer and each socket's queue are bounded by bytes as well as by frames (ADR-112).

A frame count is the right ceiling for text and the wrong one for pictures. Measured on this
machine before the bound was written: a ``token.delta`` frame is 140-234 bytes and a
``tool.finished`` with no picture 222, so 2 048 of them is 479 KB; a ``tool.finished`` carrying four
pictures at the client's own ceiling is 5 592 888 bytes, so the same count of those is
11 454 234 624 bytes. The mechanism below is tested with small ceilings, and the ceilings themselves
are pinned to the numbers that measurement produced — the same division ``test_tool_calls.py`` makes
between a bound and a constant.
"""

from __future__ import annotations

import asyncio
import base64
import json

from maximus.events import TokenDelta, ToolFinished, ToolImage, build_event
from maximus.mcp.client import MAX_RESULT_IMAGE_WIRE_BYTES
from maximus.server.bus import (
    _QUEUE_BYTES,
    _QUEUE_SIZE,
    _REPLAY_BYTES,
    _REPLAY_SIZE,
    EventBus,
    FrameQueue,
    Subscription,
    frame_size,
)


def deltas(bus: EventBus, count: int, *, chars: int = 8) -> None:
    for _ in range(count):
        bus.publish("token.delta", TokenDelta(text="x" * chars))


def drained(subscription: Subscription) -> list[str]:
    """Everything the queue is holding, in the order the socket would have sent it."""
    frames: list[str] = []
    while not subscription.queue.empty():
        frames.append(subscription.queue.get_nowait().type)
    return frames


# ------------------------------------------------------------------------ the measurement


def test_a_frame_is_measured_the_way_the_socket_writes_it() -> None:
    """The number the bound reads is the number the transport pays, not an estimate of it.

    The socket sends ``ws.send_json(event.model_dump(mode="json"))``, which serialises with
    ``json.dumps`` defaults — UTF-8 with ``ensure_ascii=True``. An accented letter is therefore six
    bytes on the wire and not two, and a bound that counted characters would understate a French
    conversation by the difference.
    """
    event = build_event(
        "token.delta", TokenDelta(text="décalage — 1 373 378 octets"), seq=4
    )
    wire = json.dumps(event.model_dump(mode="json")).encode("utf-8")
    assert frame_size(event) == len(wire)
    # The claim inside the claim: this payload is longer in bytes than in characters, so the test
    # would fail against a measurement that counted text instead of the frame.
    assert len(wire) > len(event.model_dump(mode="json")["payload"]["text"])


def test_the_pinned_ceilings_are_the_measured_numbers() -> None:
    """The two ceilings are pinned, and pinned *relative to* the client's own picture ceiling.

    A byte bound nobody can trace to a measurement is a round number with a story attached. These
    are the numbers ``logs\\tmp-frame-sizes.py`` produced on this machine, and the relationship that
    matters is the second one: one frame at the largest size the MCP client will ever produce has to
    fit inside both ceilings, because a bound that cannot hold a single legitimate frame would drop
    screenshots rather than protect memory.
    """
    assert _REPLAY_BYTES == 32 * 1024 * 1024
    assert _QUEUE_BYTES == 16 * 1024 * 1024
    assert _QUEUE_BYTES > MAX_RESULT_IMAGE_WIRE_BYTES
    assert _REPLAY_BYTES > MAX_RESULT_IMAGE_WIRE_BYTES
    # …and the frame ceilings are unchanged by this milestone: the byte bound is a second ceiling,
    # not a replacement for the one a person can already tune.
    assert _REPLAY_SIZE == 2048
    assert _QUEUE_SIZE == 2000


# --------------------------------------------------------------------- the replay buffer


def test_the_byte_ceiling_evicts_long_before_the_frame_ceiling_does() -> None:
    """Five fat frames leave a buffer that is nowhere near its frame limit.

    This is the case the milestone exists for: under the old single bound all five would have been
    held, and the buffer would have been megabytes with no ceiling anywhere saying so.
    """
    bus = EventBus(replay_size=1000, replay_bytes=20_000)
    deltas(bus, 5, chars=5_000)
    assert bus.replay_frames < 5
    assert bus.replay_bytes <= 20_000
    assert bus.evicted_by_bytes > 0
    assert bus.evicted_by_frames == 0
    # The newest survive, which is the direction the frame bound has always evicted in: a
    # reconnecting window wants the end of the turn, not its beginning.
    held = [event.seq for event, _ in bus._replay]
    assert held == sorted(held)
    assert held[-1] == bus.last_seq


def test_the_frame_ceiling_still_bites_when_the_frames_are_small() -> None:
    """Text keeps the bound it always had, and the byte ceiling stays out of the way."""
    bus = EventBus(replay_size=4, replay_bytes=10 * 1024 * 1024)
    deltas(bus, 10)
    assert bus.replay_frames == 4
    assert bus.evicted_by_frames == 6
    assert bus.evicted_by_bytes == 0


def test_text_traffic_never_reaches_the_byte_ceiling() -> None:
    """The measured property the ceiling was sized for, at the shipped numbers.

    2 048 token deltas is 479 KB on this machine, against a 32 MiB ceiling. So for a conversation
    that never reaches for a tool the byte bound is invisible and ``server.ws_replay_size`` remains
    the only thing a person tunes — the byte bound exists for pictures and says so by never firing
    without them.
    """
    bus = EventBus()
    deltas(bus, _REPLAY_SIZE + 200)
    assert bus.replay_frames == _REPLAY_SIZE
    assert bus.evicted_by_bytes == 0
    assert bus.evicted_by_frames == 200
    assert bus.replay_bytes < _REPLAY_BYTES // 4


def test_a_byte_eviction_behind_a_cursor_is_reported_as_a_gap() -> None:
    """The byte bound does not invent a new failure: it arrives through the gap frame that exists.

    A window that asks for a cursor the buffer no longer holds gets a ``Gap`` naming how many
    numbers are gone, whichever ceiling ate them. Without this, a byte eviction would be the one
    loss in the process with no sentence attached to it.
    """
    bus = EventBus(replay_size=1000, replay_bytes=20_000)
    first = bus.publish("token.delta", TokenDelta(text="x" * 5_000))
    deltas(bus, 4, chars=5_000)
    assert bus.evicted_by_bytes > 0
    subscription = bus.subscribe(replay_from=first.seq)
    assert subscription.gap is not None
    assert subscription.gap.resume_from == first.seq
    assert subscription.gap.missing > 0
    # What it does get back is the newest tail, and nothing it was never owed.
    assert [event.seq for event in subscription.replay] == list(
        range(subscription.gap.oldest_seq, bus.last_seq + 1)
    )


# ------------------------------------------------------------------ a subscriber's queue


def test_a_slow_socket_is_shed_on_bytes_and_the_loss_is_counted_in_bytes() -> None:
    """A window that stops draining is bounded by memory, not by how many frames it has not read.

    The count is kept because it is the sentence about a text turn; the bytes are kept because the
    count cannot tell a lost token from a lost screenshot, and the log line is the only trace either
    loss leaves.
    """
    bus = EventBus(queue_bytes=20_000)
    subscription = bus.subscribe()
    deltas(bus, 6, chars=5_000)
    assert subscription.dropped > 0
    assert subscription.dropped_bytes > 0
    assert subscription.queue.queued_bytes <= 20_000
    assert subscription.queue.qsize() < 6
    # The frames it still holds are the newest ones, which is what the same rule gives the buffer.
    assert subscription.queue.qsize() == len(drained(subscription))


def test_one_frame_larger_than_the_queue_ceiling_is_still_delivered() -> None:
    """The ceiling is on the queue and never on a frame.

    A bound that dropped the only frame it held would silently lose a picture nobody could ever
    send: the window that asked for a screenshot would get nothing, with no gap frame to explain it.
    Admitting one oversized frame costs memory once and the *next* frame is what gets shed.
    """
    queue = FrameQueue(max_frames=_QUEUE_SIZE, max_bytes=1_000)
    big = build_event("token.delta", TokenDelta(text="x" * 5_000), seq=1)
    assert queue.would_overload(frame_size(big)) is False  # empty queue: always admitted
    queue.put_nowait(big, frame_size(big))
    assert queue.queued_bytes > 1_000
    assert queue.qsize() == 1
    assert queue.would_overload(10) is True


def test_draining_a_queue_gives_the_room_back() -> None:
    """The byte total moves with the frames, so a socket that catches up stops losing them.

    A ceiling that only ever went up would turn a slow moment into a permanent shed: every frame
    after the first stall would be dropped for a debt the socket had already paid.
    """
    bus = EventBus(queue_bytes=20_000)
    subscription = bus.subscribe()
    deltas(bus, 6, chars=5_000)
    assert subscription.dropped > 0
    drained(subscription)
    assert subscription.queue.queued_bytes == 0
    lost_before = subscription.dropped
    deltas(bus, 3, chars=5_000)
    assert subscription.dropped == lost_before
    assert subscription.queue.qsize() == 3


def test_the_async_pump_hands_the_frame_over_and_gives_the_bytes_back() -> None:
    """The socket's own read path — ``await queue.get()`` — works on the bounded queue.

    ``pump_out`` in ``server/app.py`` is one line of this, and it is the only thing standing between
    this class and a window that never receives anything, so it is exercised rather than reasoned
    about.
    """
    queue = FrameQueue(max_frames=_QUEUE_SIZE, max_bytes=_QUEUE_BYTES)
    event = build_event("token.delta", TokenDelta(text="hello"), seq=1)
    size = frame_size(event)

    async def pump() -> tuple[str, int]:
        queue.put_nowait(event, size)
        assert queue.queued_bytes == size
        received = await asyncio.wait_for(queue.get(), timeout=1)
        return received.type, queue.queued_bytes

    assert asyncio.run(pump()) == ("token.delta", 0)


# --------------------------------------------------------------- the same two claims, on a socket


def test_a_picture_frame_reaches_a_real_socket_untouched() -> None:
    """A 1.3 MB frame goes through the new queue and out of ``send_json`` whole.

    ``FrameQueue`` sits on the only path a frame can take to a window, so the question is not
    whether it counts bytes but whether a big frame still arrives — the window that asked for a
    screenshot is the case where a wrong answer is a picture that never appears.
    """
    from tests.conftest import FakeProvider
    from tests.test_server_ws import build_client, open_socket, read_until

    client, bus = build_client(FakeProvider([]))
    raw = b"\x11" * (1024 * 1024)
    image = ToolImage(mime="image/png", data=base64.b64encode(raw).decode(), size_bytes=len(raw))
    with client, open_socket(client) as ws:
        assert ws.receive_json()["type"] == "session.hello"
        bus.publish(
            "tool.finished",
            ToolFinished(
                tool="playwright_browser_take_screenshot",
                ok=True,
                duration_ms=900,
                effect="read-only",
                images=(image,),
            ),
        )
        frame = read_until(ws, "tool.finished", forbid="session.gap")
        assert base64.b64decode(frame["payload"]["images"][0]["data"]) == raw
        assert bus.replay_bytes > len(raw)


def test_a_byte_eviction_reaches_a_reconnecting_window_as_a_gap_frame() -> None:
    """The byte ceiling is a real loss, and it arrives through the frame that reports losses.

    This is the half that keeps a memory ceiling from being a silent one: the window asked to
    resume from a cursor, the buffer could not honour it because of bytes rather than frames, and
    what it is handed is the same ``session.gap`` the frame ceiling produces — with the count of
    what it will never see.
    """
    from tests.conftest import FakeProvider
    from tests.test_server_ws import build_client, open_socket_at

    client, bus = build_client(FakeProvider([]))
    # The harness has a knob for the frame ceiling and none for this one, and the ceiling is what
    # is under test, so it is set here rather than plumb a third argument through every caller.
    bus._replay_byte_limit = 20_000
    with client:
        with open_socket_at(client, "/ws") as ws:
            cursor = ws.receive_json()["seq"]
            for _ in range(6):
                bus.publish("token.delta", TokenDelta(text="x" * 5_000))
        assert bus.evicted_by_bytes > 0
        assert bus.evicted_by_frames == 0
        with open_socket_at(client, f"/ws?resume_from={cursor}") as ws:
            assert ws.receive_json()["type"] == "session.hello"
            gap = ws.receive_json()
            assert gap["type"] == "session.gap"
            assert gap["payload"]["resume_from"] == cursor
            assert gap["payload"]["missing"] > 0


def test_a_waiting_reader_wakes_when_a_frame_arrives() -> None:
    """A getter parked on an empty queue is woken by the put, not by a poll.

    ``asyncio.Event`` is set on every put and cleared when the queue empties, so the wake-up is the
    same one the standard queue gives — and the clear-before-wait ordering is what keeps a shed that
    empties the queue from leaving a window asleep on a flag that is still set.
    """
    queue = FrameQueue(max_frames=_QUEUE_SIZE, max_bytes=_QUEUE_BYTES)

    async def scenario() -> str:
        reader = asyncio.create_task(queue.get())
        await asyncio.sleep(0)
        assert not reader.done()
        event = build_event("token.delta", TokenDelta(text="wake"), seq=1)
        queue.put_nowait(event, frame_size(event))
        return str((await asyncio.wait_for(reader, timeout=1)).payload["text"])

    assert asyncio.run(scenario()) == "wake"
