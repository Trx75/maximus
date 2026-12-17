"""A reconnect names the process that drew its cursor (ADR-130).

Every ``seq`` this bus hands out is drawn from a counter that dies with the process, so a cursor a
window carries across a relaunch is not a position in this sequence. Measured before this file was
written (``dist/bus-cursor-check.py``, against the real ``EventBus``): a bus that has counted **5**
frames answers ``replay=0, gap=None`` to a cursor of **900** — a number from a dead process — and
answers the same pair of values to a cursor of **5**, which is the ordinary case of a window that
saw everything. The digits cannot tell those apart, so the handshake carries the label.

What this does *not* do is make the events durable. ADR-016 and ADR-111 chose the transcript frame
over a replayed event log, and the case that tempts one — a window that missed a whole process's
worth of frames — is answered here with no replay and one log sentence, because replaying this
buffer on top of the transcript opens a second assistant row for a turn already on screen. The same
reasoning closes the other end of the cursor space, which is pinned here too: a fresh page names no
cursor at all, and the buffer is not its history either — the transcript frame is (ADR-155).
"""

from __future__ import annotations

from maximus.agent.runtime import TurnRecord
from maximus.events import TokenDelta
from maximus.server.bus import EventBus
from tests.conftest import FakeProvider
from tests.test_server_ws import (
    build_client,
    drain_replay,
    open_socket_at,
    read_until,
    store_at,
)


def deltas(bus: EventBus, count: int) -> list[int]:
    """Publish ``count`` buffered frames and say what numbers they got."""
    return [bus.publish("token.delta", TokenDelta(text="x" * 8)).seq for _ in range(count)]


# ------------------------------------------------------------------------ the bus


def test_a_cursor_from_another_process_replays_nothing_and_says_which_process_it_was() -> None:
    """The case the measurement found: a bus at 5, a cursor of 900.

    Before this rule the bus answered that with ``replay=0, gap=None`` — the same pair of values it
    gives a window that genuinely saw everything — so the handshake asserted that nothing was
    missing about a stream this process never published. Now the subscriber comes back holding the
    id, so the handler has one question to ask rather than re-deriving it.
    """
    bus = EventBus()
    deltas(bus, 5)

    sub = bus.subscribe(replay_from=900, resume_launch="some-other-process")

    assert sub.replay == []
    assert sub.gap is None, "a gap would subtract another process's cursor from this bus's history"
    assert sub.stale_cursor == "some-other-process"


def test_a_stale_cursor_stops_handing_the_window_one_stray_frame() -> None:
    """The phantom half, which is the part that changes what a window receives.

    A bus that has counted six frames and a cursor of five: taken as a position, that is a resume
    with one frame owed, and the window is handed a frame of a stream it never watched — no gap, no
    context, and a ``token.delta`` is exactly the kind of frame a reducer appends to a bubble. Taken
    as what it is, the window is handed nothing and its history arrives on the transcript frame.

    The contrast on the second half of the test is the reason the label is needed: the same number
    against the same bus, named as this process's own, still gets its frame.
    """
    bus = EventBus(replay_size=4)
    numbers = deltas(bus, 6)

    stale = bus.subscribe(replay_from=numbers[-2], resume_launch="a-process-that-is-gone")
    assert [event.seq for event in stale.replay] == []
    assert stale.stale_cursor == "a-process-that-is-gone"

    honest = bus.subscribe(replay_from=numbers[-2], resume_launch=bus.launch_id)
    assert [event.seq for event in honest.replay] == [numbers[-1]]
    assert honest.stale_cursor is None


def test_a_cursor_from_this_process_is_still_a_cursor() -> None:
    """The regression that matters most: every dropped socket in production uses this path.

    A window that names this bus and a cursor inside the buffer is owed the tail, and the label must
    not cost it anything.
    """
    bus = EventBus()
    numbers = deltas(bus, 6)

    sub = bus.subscribe(replay_from=numbers[1], resume_launch=bus.launch_id)

    assert [event.seq for event in sub.replay] == numbers[2:]
    assert sub.gap is None
    assert sub.stale_cursor is None


def test_a_cursor_this_process_lost_still_reports_a_gap() -> None:
    """A hole in this bus's own stream keeps the frame that reports holes.

    The stale rule must not swallow it: both are "the cursor cannot be honoured", and only one of
    them has a meaningful count of what is gone.
    """
    bus = EventBus(replay_size=4)
    numbers = deltas(bus, 10)

    sub = bus.subscribe(replay_from=numbers[0], resume_launch=bus.launch_id)

    assert sub.stale_cursor is None
    assert sub.gap is not None
    assert sub.gap.resume_from == numbers[0]
    assert sub.gap.missing > 0
    assert [event.seq for event in sub.replay] == numbers[-4:]


def test_a_fresh_page_naming_no_cursor_gets_no_replay_and_not_the_buffer() -> None:
    """``-1`` is ``connection.ts`` arriving with no cursor to carry — every new page, every reload
    — and the transcript frame is that page's history (ADR-016), so the buffer is not.

    This test used to pin the other reading: FastAPI types the wire's ``resume_from`` as a plain
    ``int``, a buggy client *can* send a negative, and the clamp answered "resume from before
    everything" with the whole buffer. Measured live (ADR-155), the client that sends ``-1`` is
    this app's own frontend, and the buffer under the just-painted transcript repaints the screen:
    an earlier conversation's answers landed under the current one, and a streamed answer landed
    twice, the replayed ``token.delta`` merging into the transcript's own row. That is the same
    repaint the stale-cursor rules above refuse, coming from the other side, and the answer is the
    same: no replay, and no gap — "you missed N frames" needs a position that was once named. The
    buffer is not lost to a client that wants it: omitting the parameter is cursor ``0``, and 0
    still means everything.
    """
    bus = EventBus()
    numbers = deltas(bus, 4)

    sub = bus.subscribe(replay_from=-1, resume_launch=bus.launch_id)

    assert sub.replay == []
    assert sub.gap is None, "a gap subtracts from a position no page ever named"
    assert sub.stale_cursor is None

    deep = bus.subscribe(replay_from=-(2**62), resume_launch=bus.launch_id)
    assert deep.replay == [], "no negative number is a position, however deep"

    omitted = bus.subscribe(replay_from=0, resume_launch=bus.launch_id)
    assert [event.seq for event in omitted.replay] == numbers, (
        "the omitted parameter is still cursor 0, and 0 still means the buffer"
    )

    live = deltas(bus, 2)
    queued: list[int] = []
    while not sub.queue.empty():
        queued.append(sub.queue.get_nowait().seq)
    assert queued == live, (
        "a fresh page is still attached: everything after the hello still streams"
    )


def test_a_bus_that_declares_no_id_makes_no_verdict_about_another_process() -> None:
    """``launch_id=""`` means "do not judge", and the check is skipped rather than always firing.

    A bus that cannot name its own sequence has no ground for calling a cursor foreign, and a rule
    that guessed the other way would silently disable every replay in the process — the loudest
    failure here is the quiet one.
    """
    bus = EventBus(launch_id="")
    numbers = deltas(bus, 6)

    sub = bus.subscribe(replay_from=numbers[1], resume_launch="who-knows")

    assert sub.stale_cursor is None
    assert [event.seq for event in sub.replay] == numbers[2:]


def test_two_buses_do_not_share_a_cursor_space() -> None:
    """Two buses in one process are two sequences, which is what a relaunch amounts to.

    The id is drawn where the counter is, so no construction site can hand one process's label to
    another's numbers and make a stale cursor read as current.
    """
    first = EventBus()
    second = EventBus()
    assert first.launch_id != second.launch_id
    assert len(first.launch_id) >= 8, "an id shorter than this reads as a bus older than the field"

    numbers = deltas(first, 4)
    on_the_other_bus = second.subscribe(replay_from=numbers[-1], resume_launch=first.launch_id)
    assert on_the_other_bus.stale_cursor == first.launch_id
    assert on_the_other_bus.replay == []


# ------------------------------------------------------------------------ over a socket


def test_the_hello_names_the_bus_that_is_answering() -> None:
    """One source for the id, because two that can drift is the same defect moved elsewhere.

    The page sends this value back on a reconnect, so if the hello and the bus ever disagreed, every
    reconnect in the process would read as stale and no window would ever be replayed again.
    """
    client, bus = build_client(FakeProvider([]))

    with client, open_socket_at(client, "/ws") as ws:
        hello = ws.receive_json()
        assert hello["type"] == "session.hello"
        assert hello["payload"]["launch_id"] == bus.launch_id


def test_a_reconnect_naming_another_process_is_replayed_nothing() -> None:
    """The wire view of the first test, and the half that keeps the silence honest.

    No replay, and deliberately no ``session.gap`` either: that frame's ``missing`` is this bus's
    history minus the named cursor, and the cursor belongs to a process whose history nobody here
    knows. The window is not told it lost a countable number of frames, because it did not lose a
    countable number of frames — it was never connected to the stream they were on.
    """
    client, bus = build_client(FakeProvider([]))

    with client:
        with open_socket_at(client, "/ws") as ws:
            hello = ws.receive_json()
            assert hello["type"] == "session.hello"
        mark = deltas(bus, 6)[-1]

        path = f"/ws?resume_from={mark}&resume_launch=a-process-that-is-gone"
        with open_socket_at(client, path) as ws:
            assert ws.receive_json()["type"] == "session.hello"
            assert drain_replay(ws, mark) == [], "a stale cursor must not replay this bus's frames"
            read_until(ws, "health.updated", forbid="session.gap")


def test_a_stale_cursor_writes_one_log_sentence_naming_both_processes(caplog) -> None:
    """The only thing this case owes anyone: a sentence in the log, with both ids in it.

    Without it, "the window missed the job's report" has no trace at all — the reconnect looked
    successful, the replay was empty, and nothing in the process says why. It is written at ``INFO``
    because a relaunch is a normal thing to happen to this socket: the shell brings a dead backend
    back on its own (ADR-020), and the shipped log level is ``INFO``, so the sentence is there to be
    read without anyone raising a level first.
    """
    client, bus = build_client(FakeProvider([]))

    with client:
        with open_socket_at(client, "/ws") as ws:
            ws.receive_json()
        mark = deltas(bus, 3)[-1]

        path = f"/ws?resume_from={mark}&resume_launch=the-previous-run"
        with caplog.at_level("INFO", logger="maximus.server"), open_socket_at(client, path) as ws:
            ws.receive_json()

    text = caplog.text
    assert "the-previous-run" in text, text
    assert bus.launch_id in text, "the sentence names which process answered as well as which died"
    assert "none replayed" in text, text


def test_a_reconnect_naming_this_process_is_still_replayed() -> None:
    """The path every dropped window uses, pinned against the new rule.

    A reconnect that names the process still on the other end of the socket is owed the frames the
    drop lost, exactly as before: the label is what makes a foreign cursor detectable, not a tax on
    the ordinary one.
    """
    client, bus = build_client(FakeProvider([]))

    with client:
        with open_socket_at(client, "/ws") as ws:
            hello = ws.receive_json()
            launch = hello["payload"]["launch_id"]
        mark = deltas(bus, 4)[-1]

        path = f"/ws?resume_from={hello['seq']}&resume_launch={launch}"
        with open_socket_at(client, path) as ws:
            assert ws.receive_json()["type"] == "session.hello"
            replayed = drain_replay(ws, mark)
            assert replayed.count("token.delta") == 4, replayed


def test_a_window_that_names_no_process_is_answered_exactly_as_before() -> None:
    """An older window sends no ``resume_launch``, and the backend must not start judging it.

    Compatibility is the whole shape of this change: the parameter is optional, and a window that
    cannot name its process is served the contract it was written against — including the gap frame
    for a cursor this bus really did lose.
    """
    client, bus = build_client(FakeProvider([]), replay_size=4)

    with client:
        with open_socket_at(client, "/ws") as ws:
            cursor = ws.receive_json()["seq"]
        mark = deltas(bus, 10)[-1]

        with open_socket_at(client, f"/ws?resume_from={cursor}") as ws:
            assert ws.receive_json()["type"] == "session.hello"
            gap = ws.receive_json()
            assert gap["type"] == "session.gap"
            assert gap["payload"]["resume_from"] == cursor
            assert gap["payload"]["missing"] > 0
            assert drain_replay(ws, mark) == ["token.delta"] * 4


def test_a_page_that_sends_no_cursor_receives_its_history_and_nothing_else(tmp_path) -> None:
    """The socket view of a page reload — the ADR-155 regression, at the wire.

    ``connection.ts`` opens ``/ws?…&resume_from=-1`` for a document with no cursor. The clamp this
    file used to ship replayed the whole buffer under the transcript frame, and the live window
    measured what that pair does: hello at seq 1249, **1076** frames received, **1073** of them at
    or below the hello — earlier conversations painted under the stored one, and the marker's
    answer showing twice. What the fresh page must still receive is the history frame itself, so
    this pins the exact set: hello, the transcript, and no frame at or below the mark besides the
    transcript.
    """
    store = store_at(tmp_path)
    store.record_turn(
        TurnRecord(turn_id="t_old", user_text="say hi", assistant_text="hi there",
                   outcome="complete", finish_reason="stop", model="qwen-test")
    )
    client, bus = build_client(FakeProvider([]), load_transcript=store.transcript_payload)

    with client:
        mark = deltas(bus, 4)[-1]

        with open_socket_at(client, "/ws?resume_from=-1") as ws:
            assert ws.receive_json()["type"] == "session.hello"
            replayed = drain_replay(ws, mark)
            assert replayed == ["conversation.transcript"], (
                f"a fresh page gets its history frame and no buffer: {replayed}"
            )
            read_until(ws, "health.updated", forbid="session.gap")
