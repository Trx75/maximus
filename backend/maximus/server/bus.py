"""Ordered, replayable event bus.

Every event gets a monotonic ``seq`` at publish time. A bounded replay buffer lets a
client that dropped its socket resume without losing a turn. A subscriber that stops
draining is shed (oldest events dropped) rather than allowed to grow memory forever.

Both bounds are real, so both are counted rather than absorbed. A shed from a live queue is
recoverable — the frame is still in the replay buffer, and the next reconnect asks for the cursor
this socket stopped at and gets it back — so it is written to the log with its count. A cursor the
buffer has already overwritten is not recoverable by anything, and that one goes on the wire as a
``session.gap`` frame: a page handed the later frames with no word about the earlier ones shows a
streamed answer with its middle gone while asserting that nothing was lost.

**A ``seq`` is a position in *one* bus** (ADR-051 item 9, ADR-130). Every number here is drawn from
a counter that dies with the process, so a cursor a window carries across a relaunch is not a
position in this sequence — it is a number some other process wrote down. The bus cannot infer that
from the number: resuming from ``5`` on a bus that has counted ``5`` is the ordinary case (the
window saw everything), resuming from ``900`` on that same bus is the meaningless one, and both
answer ``replay=0, gap=None``. So the bus draws an id for its own sequence, and a reconnect names
the id its cursor came from. A mismatch is answered with no replay and one log line, not with a
``session.gap`` whose ``missing`` would be one process's history minus another's cursor.

**Both buffers are bounded twice, by frames and by bytes** (ADR-112), and the second bound exists
because the first one counts the wrong thing for half the traffic. Measured on this machine before
the byte bound was written: a ``token.delta`` frame is **140-234** bytes and a ``tool.finished``
with no picture **222**, so 2 048 of them is **479 KB** — a frame count is a perfectly good ceiling
for text. A picture is a different order of magnitude: ``MAX_RESULT_IMAGE_TOTAL_BYTES`` is 4 194 304
raw per call, which is **5 592 888** bytes of frame with four of them and **1 398 402** with one, so
the count bound alone allows **11 454 234 624 bytes** in the replay buffer, and this machine's
largest real screenshot is **1 373 378** raw (about **1 831 170** on the wire). A twelve-round
browser session parks tens of megabytes in a buffer whose only stated bound was "two thousand of
them".
"""

from __future__ import annotations

import asyncio
import json
from collections import deque
from dataclasses import dataclass, field
from secrets import token_hex

from ..events import Event, Payload, build_event

#: How many frames the replay buffer holds for a reconnecting window. A setting
#: (``server.ws_replay_size``), because it is a preference about how far back a resume reaches.
_REPLAY_SIZE = 2048
#: How many bytes that may hold. Deliberately **not** a setting, and the reason is the same one
#: ``TRANSCRIPT_TOOL_CALLS_LIMIT`` gives: it is a safety ceiling on memory, not a taste. Sized from
#: the frames this machine actually produces rather than from a round number — it holds about **6**
#: four-picture frames at the client's own ceiling, or **18** of this machine's largest real
#: screenshot, or more than **140 000** token deltas, which means for text-only traffic the byte
#: bound never is the one that bites and the frame count stays the bound a person tunes.
_REPLAY_BYTES = 32 * 1024 * 1024
#: Frames one socket's queue may hold while it drains.
_QUEUE_SIZE = 2000
#: Bytes one socket's queue may hold. Half the replay ceiling on purpose: the buffer is shared and
#: serves every resume, while a queue is one window falling behind and drains continuously, so what
#: it needs is enough to cover a burst — measured here, eight of the largest real screenshot this
#: machine has taken — and not a second copy of the session.
_QUEUE_BYTES = 16 * 1024 * 1024


def frame_size(event: Event) -> int:
    """What this frame costs on the wire, in bytes.

    The transport is ``ws.send_json(event.model_dump(mode="json"))`` (``server/app.py``), and
    ``send_json`` serialises with ``json.dumps`` defaults — UTF-8 with ``ensure_ascii=True``, so an
    accented letter costs six bytes and not two. This mirrors that call instead of estimating from
    the payload, because the whole point of a byte bound is that it is the number the socket
    actually pays. It is computed once per published frame and reused for the buffer and for every
    subscriber's queue, so the cost is one dump per frame and not one per recipient.
    """
    return len(json.dumps(event.model_dump(mode="json")).encode("utf-8"))

#: Event types that are *state*, so the bus refuses to buffer them however the caller sets
#: ``replay``. A caller is exactly the thing that forgets: the memory explorer's frame is
#: published from two places — the socket handler, which passes ``replay=False``, and the
#: model-facing memory tool, which goes through the turn runtime's publisher and cannot say
#: anything. A reconnect would then replay an old surface on top of the fresh one the
#: ``session.hello`` just painted, and the two would disagree with no hint which is stale.
#:
#: ``dream.state`` is the same shape of frame — a snapshot of jobs, open proposals and the
#: schedule — published from the scheduler's loop, the socket handler and the hello path, so
#: it is in the set for the same reason rather than by analogy. ``dream.progress`` and
#: ``dream.report`` are *not*: those are history, and a window that opens mid-run wants the
#: stages that already happened.
#:
#: ``approvals.state`` is the session grant list, and it is the one frame in this set where
#: getting the staleness wrong is a security problem rather than a cosmetic one: a reconnect
#: that replayed the grants of a previous process would show permissions that no longer exist,
#: and a user who sees a grant they never gave has lost the ability to tell what is open.
#:
#: ``jobs.state`` joins for the same reason ``dream.state`` does — a snapshot of definitions,
#: runs and the clock's own rules, published from the scheduler's loop, the socket handler and
#: the hello path. The run *history* is not in this set and does not need a frame of its own:
#: the rows are in ``job_runs``, and a window that opens late asks for them.
#:
#: ``skills.state`` joins for the same reason. Its one difference from the four above is what is
#: *not* in this set: ``skills.proposal`` is a question asked of one window, not a state the
#: process holds, so it is published with ``replay=False`` and a window that connects later is not
#: handed a proposal out of a conversation it never showed anyone.
#: ``about.state`` joins last, and is the only member published from one place today — the
#: socket handler, which already passes ``replay=False``. It is here for what the set is for:
#: the frame is a snapshot of files on disk, so a reconnect that replayed one from before a
#: rebuild would paint a version and a licence list off a build that is no longer running, over
#: the ones this process read when it started. ``about.report`` is not in the set — that one
#: reports a click.
#:
#: ``mcp.servers`` joins last. Its three call sites all say ``replay=False`` today — the launch
#: repaint in ``__main__``, the ``mcp.*`` command handler, and the head-switch repaint in the
#: settings path — and each of them says so in its own comment. That is the argument for the set
#: existing, not an argument against it: the frame lists every tool server and which switches are
#: on, so the *fourth* caller that forgets would let a reconnect paint a panel where a server looks
#: enabled when the person switched it off two minutes ago, and the button they then press acts on
#: the file, not on the picture. Measured 2026-11-02 while writing this sentence: the previous
#: version of this paragraph claimed the three sites passed ``replay=True``, which is the opposite
#: of what the code does, and a comment that argues for a guard by describing a violation nobody
#: committed is worth less than no comment at all.
STATE_TYPES = frozenset(
    {
        "memory.state",
        "dream.state",
        "jobs.state",
        "approvals.state",
        "skills.state",
        "about.state",
        # The Documents panel (ADR-162). A snapshot like the rest: a walk mutates it mid-run, and
        # a reconnect must paint from ``session.hello``, not from the walk's third frame.
        "documents.state",
        "mcp.servers",
        # The conversation list. A snapshot like the rest, and the one of them that is *not* carried
        # in ``session.hello`` — a window that opens mid-session has no list until it opens the
        # drawer, which is the point of the drawer. Not buffering it is what stops a reconnect
        # painting a list from before a delete another window just made.
        "history.state",
        # The security journal (ADR-194). Same shape as the history list for the same reasons —
        # it grows for the life of the machine, so the handshake stays small — and one of the
        # reasons is sharper here than for any other frame: a replayed security surface would
        # paint a standing permission that another window revoked two minutes ago. For a panel
        # whose whole job is saying which doors are open, the stale picture is not a cosmetic
        # staleness, it is the failure mode.
        "security.state",
        # The conversation queue (ADR-202). A snapshot like ``jobs.state`` above it, for the same
        # reason — a row's status changes under the engine's hands (``queued → running → done``),
        # so a reconnect replaying an old surface would show a job still waiting after its worker
        # finished. Its announcements (``queue.notice``) are deliberately NOT here and NOT in the
        # buffer at all: a ring is not a state, and re-ringing a finished job at a late window is
        # an alert about news the panel already tells.
        "queue.state",
    }
)

#: Types the buffer must never hold, whatever the call site asks for.
#:
#: ``STATE_TYPES`` keeps frames out of the buffer because they are *snapshots* and a reconnect
#: would replay a stale one over the fresh copy ``session.hello`` just carried. This set is here
#: for the opposite reason, and it is a separate set so the reason stays written down:
#: ``thinking.delta`` carries the model's own reasoning (ADR-087), and a buffer holding it means
#: a window that reconnects gets handed private traces nobody asked to see — the resume path
#: being worse than the live one, which is exactly the failure SECURITY.md §6 calls out. One
#: forgotten ``replay=False`` at one call site is a leak here and only a stale number
#: everywhere else, so the bus refuses rather than remembering for us.
#:
#: The three ``*.rejected`` frames join it for a different reason, and it is worth stating because
#: it is the same failure in a smaller size: each one is the answer to one command — a patch this
#: build refuses, a server name it will not take, a skills layer that is not in this build — and a
#: reconnect that replays it hands a window a refusal of something it never asked for — the
#: sequence being a patch refused in one window and a second window opening afterwards to a toast
#: about the first one's click. They are listed here rather than at the call
#: sites for the reason the paragraph above gives: a rule written at every call site is a rule one
#: of them will forget.
NEVER_REPLAY_TYPES = frozenset(
    {"thinking.delta", "settings.rejected", "mcp.rejected", "skills.rejected"}
)


@dataclass(frozen=True)
class Gap:
    """The hole a reconnect asked the buffer to fill and it could not.

    ``resume_from`` is the cursor the client named, ``oldest_seq`` the oldest frame the buffer
    still holds, and ``missing`` how many events sit between the two — the count of what this
    socket will never be handed. A subscriber that lost nothing comes back with ``None`` rather
    than a zero-length gap, so the socket handler has one question to ask.

    ``missing`` counts *event numbers*, which is an upper bound on what a resume could have
    returned: the range also covers frames the buffer never holds by design — the state snapshots
    in ``STATE_TYPES`` and the reasoning traces in ``NEVER_REPLAY_TYPES``. Those are events this
    socket did not receive, so the sentence the window paints from this number is not wrong, but
    the state ones come back through ``session.hello`` anyway. The bus cannot be exact here: the
    sequence numbers it skipped are gone, and being precise would mean remembering every number
    it ever refused to hold, which is a second unbounded buffer bought to shave a few off a count
    whose only job is to say "something above you is missing".
    """

    resume_from: int
    oldest_seq: int
    missing: int


class FrameQueue:
    """One subscriber's pending frames, bounded by count **and** by bytes.

    ``asyncio.Queue`` counts items, and for this bus an item is anything from a 140-byte token to a
    5.6 MB screenshot — so a count is not a ceiling on memory (ADR-112). The surface is the one the
    bus and the socket pumps already use (``full``, ``empty``, ``qsize``, ``put_nowait``,
    ``get_nowait``, ``get``) so no call site had to change; what is added is that every frame
    arrives with the size the transport will pay for it, and that the byte total moves back down
    when a frame is handed to the socket.

    The byte ceiling is a ceiling on the **queue**, never on a frame: ``would_overload`` is false
    for an empty queue however large the frame is. Dropping a frame that could never fit would be a
    silent loss — the window that asked for a screenshot would simply never get one, with no
    ``session.gap`` to say why — where admitting it costs one oversized frame and the next one is
    what gets shed.
    """

    def __init__(self, *, max_frames: int, max_bytes: int) -> None:
        self.max_frames = max_frames
        self.max_bytes = max_bytes
        self._frames: deque[tuple[Event, int]] = deque()
        self._bytes = 0
        self._not_empty = asyncio.Event()

    def __len__(self) -> int:
        return len(self._frames)

    def full(self) -> bool:
        return len(self._frames) >= self.max_frames

    def empty(self) -> bool:
        return not self._frames

    def qsize(self) -> int:
        return len(self._frames)

    @property
    def queued_bytes(self) -> int:
        return self._bytes

    def would_overload(self, size: int) -> bool:
        """Would admitting a frame of this size push the queue past its byte ceiling?"""
        return bool(self._frames) and self._bytes + size > self.max_bytes

    def put_nowait(self, event: Event, size: int) -> None:
        self._frames.append((event, size))
        self._bytes += size
        self._not_empty.set()

    def shed(self) -> int:
        """Drop the oldest frame and say what it cost, so the loss can be counted in bytes too.

        Raises nothing on its own; the caller checks ``empty()`` first, which is why the shed loop
        in ``publish`` reads the way it does.
        """
        _, size = self._frames.popleft()
        self._bytes -= size
        if not self._frames:
            self._not_empty.clear()
        return size

    def get_nowait(self) -> Event:
        event, size = self._frames.popleft()
        self._bytes -= size
        if not self._frames:
            self._not_empty.clear()
        return event

    async def get(self) -> Event:
        while not self._frames:
            # Cleared before waiting so a shed that empties the queue cannot leave a waiter
            # asleep on a set flag with nothing in it: the loop re-checks and clears again.
            self._not_empty.clear()
            await self._not_empty.wait()
        event, size = self._frames.popleft()
        self._bytes -= size
        if not self._frames:
            self._not_empty.clear()
        return event


@dataclass(eq=False)
class Subscription:
    """One socket's hold on the bus.

    ``eq=False`` because the bus tracks these by identity: two windows on one backend are two
    subscribers, and a value-equal pair would let one stand in for the other when the set is
    built and torn down.
    """

    queue: FrameQueue
    replay: list[Event] = field(default_factory=list)
    #: Frames this subscriber never received because its queue was full — by count or by bytes —
    #: when one arrived. Counted where it happens rather than reconstructed later: a socket that
    #: lost frames mid-turn has no other way to find out, and a log line naming the count is the
    #: only trace the loss leaves.
    dropped: int = 0
    #: What those frames cost. The count is the honest sentence about a text turn and the wrong one
    #: about a picture turn, which is the whole argument for the byte bound (ADR-112).
    dropped_bytes: int = 0
    #: What the replay could not cover, or ``None`` when it covered everything it was asked for.
    gap: Gap | None = None
    #: The id of the process that drew a cursor this bus cannot honour, or ``None``. This is not a
    #: :class:`Gap`: a gap is a hole in a stream this process published and the buffer ate, and its
    #: numbers are meaningful because both ends of the subtraction are the same bus. A cursor from
    #: another process has no such subtraction to make (ADR-130), so it is reported as what it is
    #: — a label, for the log — and nothing is replayed on the strength of it.
    stale_cursor: str | None = None


class EventBus:
    def __init__(
        self,
        *,
        replay_size: int = _REPLAY_SIZE,
        replay_bytes: int = _REPLAY_BYTES,
        queue_bytes: int = _QUEUE_BYTES,
        launch_id: str | None = None,
    ) -> None:
        #: Which sequence of numbers this bus owns. Drawn here rather than passed in, because the
        #: thing it identifies is this object's own counter: a construction site that forgets to
        #: supply one still cannot mix two processes' cursors. An explicit ``""`` says "do not
        #: judge", and ``subscribe`` then skips the check rather than calling every cursor stale.
        self._launch_id = token_hex(8) if launch_id is None else launch_id
        self._seq = 0
        # Not ``deque(maxlen=…)`` any more, and that is the change this class exists for: a maxlen
        # deque can enforce exactly one number, and this buffer enforces two — frames and bytes —
        # with the eviction in one place rather than in two that cannot see each other.
        self._replay: deque[tuple[Event, int]] = deque()
        self._replay_frame_limit = replay_size
        self._replay_byte_limit = replay_bytes
        self._queue_bytes = queue_bytes
        self._replay_bytes = 0
        #: Which ceiling took each frame. Two counters because the two reasons mean different
        #: sentences: "this window resumed from further back than it asked" is one of them, and
        #: "the pictures in this session outgrew the buffer" is the other.
        self._evicted_by_frames = 0
        self._evicted_by_bytes = 0
        self._subscribers: set[Subscription] = set()

    @property
    def last_seq(self) -> int:
        return self._seq

    @property
    def launch_id(self) -> str:
        """The id of the process that owns these sequence numbers.

        ``session.hello`` carries it, so the number a window sends back on a reconnect arrives with
        the label of whoever drew it. It is a label and not a credential: the socket is authorised
        by its single-use ticket, and a reconnect naming a wrong id is answered honestly rather
        than refused.
        """
        return self._launch_id

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    @property
    def replay_frames(self) -> int:
        return len(self._replay)

    @property
    def replay_bytes(self) -> int:
        """What the replay buffer is holding right now, in wire bytes."""
        return self._replay_bytes

    @property
    def evicted_by_frames(self) -> int:
        return self._evicted_by_frames

    @property
    def evicted_by_bytes(self) -> int:
        return self._evicted_by_bytes

    def publish(
        self,
        event_type: str,
        payload: Payload,
        *,
        turn_id: str | None = None,
        request_id: str | None = None,
        replay: bool = True,
    ) -> Event:
        """Emit one event. ``replay=False`` is for *state*, not history.

        A transcript delta has to survive a reconnect; "the microphone is listening" does not
        — a client that reconnects and replays an hour of old state frames would end up
        believing the assistant was mid-sentence. Those frames are still sequenced, so a
        client resuming from a cursor is not confused by the gap. Same reasoning as ADR-016's
        exemption for ``session.hello``; this is that rule made reusable.

        A type in ``STATE_TYPES`` is never buffered even with ``replay=True``, because the
        alternative is trusting every call site to remember. A type in ``NEVER_REPLAY_TYPES``
        is never buffered for the other reason — what it carries should not survive the turn
        that streamed it — and both rules are enforced here rather than at the call sites.
        """
        self._seq += 1
        event = build_event(
            event_type, payload, seq=self._seq, turn_id=turn_id, request_id=request_id
        )
        buffered = (
            replay and event_type not in STATE_TYPES and event_type not in NEVER_REPLAY_TYPES
        )
        # One serialisation per published frame, reused by the buffer and by every subscriber's
        # queue. A frame that nothing would hold anywhere — not buffered, and no window listening —
        # pays no measurement at all.
        size = frame_size(event) if buffered or self._subscribers else 0
        if buffered:
            self._admit(event, size)
        for subscription in self._subscribers:
            queue = subscription.queue
            # Shed the oldest rather than block the producer, and keep both counts: a subscriber
            # that drains slowly is losing frames of a turn it is painting, and "the answer
            # stopped making sense" with no number behind it is the version of this that gets
            # blamed on the model. The byte ceiling is the one that bites when the frames are
            # pictures, which is precisely when a count of frames says nothing about memory.
            while not queue.empty() and (queue.full() or queue.would_overload(size)):
                subscription.dropped += 1
                subscription.dropped_bytes += queue.shed()
            queue.put_nowait(event, size)
        return event

    def _admit(self, event: Event, size: int) -> None:
        """Put one frame in the replay buffer, then enforce both ceilings from the oldest end.

        The byte ceiling is checked first, so a frame that left because the pictures outgrew the
        buffer is counted against bytes and not silently folded into the frame count. Both bounds
        evict from the oldest end, which is the same direction the frame bound has always used:
        the frames a reconnecting window most wants are the newest ones.
        """
        self._replay.append((event, size))
        self._replay_bytes += size
        while self._replay and (
            len(self._replay) > self._replay_frame_limit
            or self._replay_bytes > self._replay_byte_limit
        ):
            by_bytes = self._replay_bytes > self._replay_byte_limit
            _, evicted = self._replay.popleft()
            self._replay_bytes -= evicted
            if by_bytes:
                self._evicted_by_bytes += 1
            else:
                self._evicted_by_frames += 1

    def subscribe(self, *, replay_from: int = 0, resume_launch: str = "") -> Subscription:
        """Attach a subscriber, optionally replaying everything after ``replay_from``.

        A cursor the buffer has already overwritten is not answered with less and no word about
        it: the subscriber comes back holding a :class:`Gap`, and the socket handler puts that on
        the wire. The alternative is a page that replays from frame 900 onward believing it missed
        nothing — a streamed answer with its middle gone, which is what ``resume_from`` exists to
        prevent and which the count alone makes visible.

        ``resume_launch`` names the process that drew ``replay_from``. When it is not this bus's id
        the number is not a position in this sequence, so nothing is replayed and no :class:`Gap` is
        computed — the subscriber comes back holding ``stale_cursor`` instead. Replaying this
        buffer at such a window is the tempting half and the wrong one: the transcript frame already
        carries its history (ADR-016), and a replayed ``turn.*`` on top of it opens a second
        assistant row for a turn that is already on screen. And the number a gap would report is
        one process's history minus another process's cursor, which is not a count of anything.

        The check needs the label because the number cannot answer it. On a bus that has counted
        five frames, a cursor of ``5`` is the ordinary reconnect — the window saw everything, it is
        owed nothing — and a cursor of ``900`` is a number from a dead process; both would answer
        ``replay=0`` with no gap, and only one of them means it.

        A negative ``replay_from`` is not a position to clamp either. It is this app's own fresh
        window: ``connection.ts`` sends ``resume_from=-1`` whenever it has no cursor to carry —
        every new page, every reload — and its comment promises the backend reads that as "no
        replay". Clamping it to 0 replays the whole buffer *under* the transcript frame that every
        hello already sends, and that pairing repaints the screen: the transcript paints the stored
        conversation, replayed ``turn.*`` frames then append turns that are over, from conversations
        the person already left, and replayed ``token.delta`` frames merge into the rows just
        painted and double their text. It is the same repaint the ``stale_cursor`` rule above
        refuses, arriving from the other side (measured live, ADR-155). No gap is owed here either:
        "you missed N frames" has no referent for a window that never named a position. A client
        that wants the buffer omits the parameter, which is cursor ``0``, and gets it — the answer
        to silence that an earlier reading of this method feared is the transcript frame, as
        ADR-016 has always held.
        """
        # ``-1`` is the page arriving with no cursor; any negative names no position. Cursor 0 —
        # the parameter omitted — still means "from the beginning", for clients that mean it.
        fresh_page = replay_from < 0

        stale = bool(
            replay_from > 0
            and resume_launch
            and self._launch_id
            and resume_launch != self._launch_id
        )
        if fresh_page or stale:
            replay, gap = [], None
        else:
            replay = [e for e, _ in self._replay if e.seq > replay_from]
            gap = self._gap_behind(replay_from) if replay_from > 0 else None
        subscription = Subscription(
            queue=FrameQueue(max_frames=_QUEUE_SIZE, max_bytes=self._queue_bytes),
            replay=replay,
            gap=gap,
            stale_cursor=resume_launch if stale else None,
        )
        self._subscribers.add(subscription)
        return subscription

    def _gap_behind(self, replay_from: int) -> Gap | None:
        """What this cursor has already lost, or ``None`` when the buffer still holds it."""
        oldest = self._replay[0][0].seq if self._replay else 0
        if oldest > replay_from + 1:
            return Gap(
                resume_from=replay_from, oldest_seq=oldest, missing=oldest - replay_from - 1
            )
        if not self._replay and self._seq > replay_from:
            # The empty-buffer case taken to its end: the head has moved past this cursor and
            # there is nothing left to hand back at all. That happens on a backend whose every
            # frame since the cursor was a state frame the buffer refuses to hold.
            return Gap(resume_from=replay_from, oldest_seq=0, missing=self._seq - replay_from)
        return None

    def unsubscribe(self, subscription: Subscription) -> None:
        self._subscribers.discard(subscription)
