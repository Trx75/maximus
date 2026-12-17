"""How often one tool server may be asked (ADR-091).

Two numbers per server, both set from the tools panel: how many calls may be in flight at once,
and the smallest spacing between the moments two calls are allowed to start. They exist because a
server that is *reachable* is not a server that is *welcome*: the shipped search entry scrapes a
search engine through a headless browser, and asking it too often is what makes the other side
answer with a bot check instead of results. A refusal from the far end is not something this build
can argue with, so the throttle goes on this side of the wire.

Both are **off at zero**, and that is deliberate rather than lazy: every server this build ran
before this file existed was unlimited, and a default of ``1`` would have made the search row
slower on the strength of a guess about what the far end minds.

The gate is deliberately not a ``threading`` object and deliberately holds no ``asyncio.Lock``.
Everything here runs on one event loop, and no critical section below contains an ``await``, so a
plain counter and a FIFO of futures are the whole mechanism — and, unlike a lock or a condition,
``release`` can be synchronous, which matters because the release happens in a ``finally`` on a
task that may be mid-cancellation. (The loop-keyed lock in ``mcp/update.py`` exists because that
one is module-level and outlives the loop it was made on; a gate belongs to one hub and is built
lazily against whichever loop is running.)
"""

from __future__ import annotations

import asyncio
import contextlib
from collections import deque
from dataclasses import dataclass
from typing import Any

#: The widest cap the panel may ask for. A server is a subprocess, and this build starts one per
#: definition; a "concurrency" of hundreds would be a queue in front of a single process.
MAX_CONCURRENT_MAX = 16

#: The longest spacing the panel may ask for: ten minutes. Anything past that is not a rate limit,
#: it is a server that should be switched off, and the switch is already on the row.
MIN_GAP_MS_MAX = 600_000


@dataclass(frozen=True)
class ServerLimits:
    """What one row says about how often its server may be called."""

    #: Calls allowed at the same moment. ``0`` means no cap.
    max_concurrent: int = 0
    #: Milliseconds between the moments two calls may start. ``0`` means no spacing.
    min_gap_ms: int = 0

    @property
    def off(self) -> bool:
        """Whether this row asks for nothing, which is how a gate comes to not exist at all."""
        return self.max_concurrent <= 0 and self.min_gap_ms <= 0

    def describe(self) -> str:
        """The two numbers in words, for the log line and for a refusal that names its own cause."""
        parts: list[str] = []
        if self.max_concurrent > 0:
            parts.append(f"{self.max_concurrent} call(s) at a time")
        if self.min_gap_ms > 0:
            parts.append(f"one call every {self.min_gap_ms / 1000.0:g}s")
        return " and ".join(parts) if parts else "no limit"


class CallGate:
    """One server's queue: a cap on calls in flight, and a floor on the spacing between starts.

    The spacing is measured between *starts*, not between a finish and the next start. That is
    the shape that answers what the far end actually counts — requests per minute — and it is the
    shape that stays honest when the calls themselves take wildly different times, which a search
    call and a desktop click very much do.
    """

    def __init__(self, limits: ServerLimits) -> None:
        self._limits = limits
        self._inflight = 0
        self._waiters: deque[Any] = deque()
        #: Waiters that have already been handed a slot. A cancelled waiter needs to know whether
        #: it is giving back a slot it was handed or dropping one it never got, and the deque no
        #: longer says which.
        self._granted: set[Any] = set()
        self._next_start = 0.0

    @property
    def limits(self) -> ServerLimits:
        return self._limits

    @property
    def in_flight(self) -> int:
        return self._inflight

    @property
    def waiting(self) -> int:
        return len(self._waiters)

    @property
    def next_start(self) -> float:
        """The loop-time of the next reserved start, ``0.0`` before the first call.

        Diagnostic rather than part of the contract: it is how a test can see that a refused wait
        did not push everyone behind it a gap further out, and how a log line could name a wait
        instead of guessing at one.
        """
        return self._next_start

    def configure(self, limits: ServerLimits) -> None:
        """Move the two numbers while calls may be running.

        A lowered cap binds the moment the calls in flight finish — nothing is cancelled to make
        room, because a half-finished tool call is a page that was clicked and a file that was
        written. A raised cap is handed to a waiter immediately.
        """
        self._limits = limits
        self._wake()

    async def acquire(self, wait_s: float | None = None) -> bool:
        """Wait for a slot, then for this call's turn to start.

        ``wait_s`` is how long this caller is willing to stand in the queue. Returns ``True`` when
        the caller holds a slot and must call :meth:`release`, and ``False`` when the wait ran out
        first — in which case nothing was taken and nothing is owed.

        The timeout belongs *inside* this method rather than around it in the caller. A caller
        wrapping this in ``asyncio.wait_for`` cannot tell the two endings apart: when the wait is
        cut short in the same instant the gate hands the slot over, a slot has been booked and
        nobody holds it. That slot is never given back — and a row capped at one call at a time,
        which is exactly what the panel's rate-limit boxes are for, stops answering after enough
        of those. Inside this class the handover is a future it created and a :attr:`_granted` set
        it owns, so the answer is a lookup rather than a guess.
        """
        loop = asyncio.get_running_loop()
        deadline = None if wait_s is None else loop.time() + wait_s
        if not await self._slot(deadline):
            return False
        try:
            if not await self._space(deadline):
                self.release()
                return False
        except BaseException:
            self.release()
            raise
        return True

    def release(self) -> None:
        """Give the slot back. Synchronous on purpose: this runs in a ``finally``."""
        self._inflight -= 1
        self._wake()

    # ---------------------------------------------------------------------------- internals

    async def _slot(self, deadline: float | None) -> bool:
        cap = self._limits.max_concurrent
        if cap <= 0 or (self._inflight < cap and not self._waiters):
            self._inflight += 1
            return True
        # A queue is FIFO by construction here: a caller that arrives while others are already
        # waiting goes behind them even if a slot happens to be free, because letting it jump
        # would make the spacing this row asked for depend on who happened to arrive when.
        loop = asyncio.get_running_loop()
        waiter = loop.create_future()
        self._waiters.append(waiter)
        try:
            if deadline is None:
                await waiter
            else:
                await asyncio.wait_for(waiter, timeout=max(0.0, deadline - loop.time()))
        except TimeoutError:
            # The caller's patience ran out. Whether a slot was booked for this waiter in the same
            # instant is not a guess: `_wake` books it and marks `_granted` synchronously, and a
            # future it had already resolved would have made `wait_for` return instead of raising.
            # So the lookup below is exact, and it is what keeps a timed-out wait from losing the
            # count by one.
            self._abandon(waiter)
            return False
        except BaseException:
            self._abandon(waiter)
            raise
        self._granted.discard(waiter)
        return True

    def _abandon(self, waiter: Any) -> None:
        """Leave the queue, giving back a slot that was already booked for this waiter."""
        handed = waiter in self._granted
        self._granted.discard(waiter)
        with contextlib.suppress(ValueError):
            self._waiters.remove(waiter)
        if handed:
            self.release()

    async def _space(self, deadline: float | None) -> bool:
        gap_ms = self._limits.min_gap_ms
        if gap_ms <= 0:
            return True
        loop = asyncio.get_running_loop()
        now = loop.time()
        # The start time is *reserved* here, under no await, so two callers that arrive together
        # are queued a gap apart rather than both told they may go now.
        start = now if now >= self._next_start else self._next_start
        if deadline is not None and start > deadline:
            # The next legal start is later than the caller is willing to wait. Refusing before
            # reserving is deliberate: burning a gap for a call that is about to be refused would
            # push everyone behind it further out for nothing.
            return False
        self._next_start = start + (gap_ms / 1000.0)
        if start > now:
            if deadline is None:
                await asyncio.sleep(start - now)
                return True
            try:
                await asyncio.wait_for(
                    asyncio.sleep(start - now), timeout=max(0.0, deadline - now)
                )
            except TimeoutError:
                # The reservation above stands. The next call starts a gap after a call that never
                # happened, which is slower than the row asked for and never faster.
                return False
        return True

    def _wake(self) -> None:
        cap = self._limits.max_concurrent
        while self._waiters and (cap <= 0 or self._inflight < cap):
            waiter = self._waiters.popleft()
            # The slot is booked at the moment it is handed over, not when the waiter wakes up:
            # between the two there is room for another caller to take it twice.
            self._inflight += 1
            self._granted.add(waiter)
            if not waiter.done():
                waiter.set_result(None)
