"""How often one tool server may be asked, and what happens when it is asked too often (ADR-091).

Three layers, tested apart because each answers a different question:

* the gate itself — pure asyncio, no server, no file. It is the part with a queue in it, and a queue
  is where a cancelled caller can quietly take a slot it never held.
* the definitions file — the two numbers are a row's, so they have to survive a write and a read,
  and a hand-edit has to meet the same bounds a click meets.
* the hub — the one place every tool call passes through, which is where the gate has to sit for the
  cap to mean anything at all.

What is *not* claimed here is what the far end of any rate-limited server does with a rate. That is
the reason the feature exists (the shipped search server that motivated ADR-091 was retired on
2026-11-14 — ADR-183 — the gate and the two numbers stay for every row, shipped or hand-written)
and it is not something this build can measure; the tests below are about this side of the wire
only. The fixture rows are named `metered` because what a fixture tests is the mechanism, not a
server name.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from maximus.mcp.client import McpHub
from maximus.mcp.discovery import ServerSpec
from maximus.mcp.limits import (
    MAX_CONCURRENT_MAX,
    MIN_GAP_MS_MAX,
    CallGate,
    ServerLimits,
)
from maximus.mcp.own import McpServerStore, McpStoreError, OwnServer

# ── the gate ─────────────────────────────────────────────────────────────────

#: How long a test waits for a slot it expects to be handed. Generous enough that a slow machine
#: cannot turn a real property into a flake, small enough that a hang is still a failure and not a
#: twenty-second wait.
SETTLE_S = 0.02


class Held:
    """One caller: it takes a slot, records the moment it got in, and gives it back on request.

    The release lives in a ``finally`` because that is what ``McpHub.call`` does with it, and
    because the interesting case is the caller that is cancelled while it holds — a slot nobody
    gave back is a row that stops answering after ``max_concurrent`` calls with nothing in the log
    to say why.
    """

    def __init__(self, gate: CallGate, label: str, order: list[str]) -> None:
        self.gate = gate
        self.label = label
        self.order = order
        self.start = -1.0
        self.released = asyncio.Event()

    async def run(self) -> None:
        await self.gate.acquire()
        self.start = asyncio.get_running_loop().time()
        self.order.append(self.label)
        try:
            await self.released.wait()
        finally:
            self.gate.release()

    @property
    def got(self) -> bool:
        return self.start >= 0.0


async def test_a_cap_of_one_never_lets_two_calls_be_running_at_once():
    gate = CallGate(ServerLimits(max_concurrent=1))
    order: list[str] = []
    first, second = Held(gate, "first", order), Held(gate, "second", order)
    a, b = asyncio.create_task(first.run()), asyncio.create_task(second.run())
    await asyncio.sleep(SETTLE_S)
    assert first.got and not second.got, "the second call has not been sent at all"
    assert gate.in_flight == 1

    first.released.set()
    await asyncio.sleep(SETTLE_S)
    assert second.got, "the slot went to the caller that was waiting"
    assert gate.in_flight == 1, "and the cap moved with it rather than doubling"

    second.released.set()
    await asyncio.gather(a, b)
    assert (gate.in_flight, gate.waiting) == (0, 0), "both slots came back"
    assert order == ["first", "second"]


async def test_a_cap_of_three_lets_three_in_and_holds_the_fourth():
    gate = CallGate(ServerLimits(max_concurrent=3))
    order: list[str] = []
    held = [Held(gate, str(index), order) for index in range(4)]
    tasks = [asyncio.create_task(one.run()) for one in held]
    await asyncio.sleep(SETTLE_S)
    assert [one.got for one in held] == [True, True, True, False]
    assert (gate.in_flight, gate.waiting) == (3, 1)

    for one in held[:3]:
        one.released.set()
    await asyncio.sleep(SETTLE_S)
    assert held[3].got
    held[3].released.set()
    await asyncio.gather(*tasks)
    assert gate.in_flight == 0


async def test_a_caller_that_arrives_behind_a_queue_goes_behind_the_queue():
    """FIFO, and the case that makes it a rule rather than an accident.

    ``third`` arrives while ``second`` is already waiting. If a free slot were handed to whoever
    happened to check first, the spacing a row asked for would depend on the order the loop got
    round to, and the person watching the panel could not say what their own number does.
    """
    gate = CallGate(ServerLimits(max_concurrent=1))
    order: list[str] = []
    first, second, third = (
        Held(gate, "first", order),
        Held(gate, "second", order),
        Held(gate, "third", order),
    )
    a = asyncio.create_task(first.run())
    await asyncio.sleep(SETTLE_S)
    b = asyncio.create_task(second.run())
    await asyncio.sleep(SETTLE_S)
    c = asyncio.create_task(third.run())
    await asyncio.sleep(SETTLE_S)
    assert gate.waiting == 2

    first.released.set()
    await asyncio.sleep(SETTLE_S)
    assert second.got and not third.got
    second.released.set()
    await asyncio.sleep(SETTLE_S)
    assert third.got
    third.released.set()
    await asyncio.gather(a, b, c)
    assert order == ["first", "second", "third"]


async def test_a_gap_holds_the_second_start_until_the_first_is_old_enough():
    gate = CallGate(ServerLimits(min_gap_ms=100))
    loop = asyncio.get_running_loop()
    started: list[float] = []
    for _ in range(3):
        await gate.acquire()
        started.append(loop.time())
        gate.release()
    assert started[1] - started[0] >= 0.09, started
    assert started[2] - started[1] >= 0.09, started
    assert started[2] - started[0] < 0.4, "the spacing is a floor, not a runaway queue"


async def test_the_gap_is_measured_between_starts_and_not_between_a_finish_and_the_next_start():
    """The shape the far end counts, which is requests per minute and not calls per idle moment.

    A scraped page and a desktop click take wildly different times; spacing them finish-to-start
    would let a fast server be hammered and a slow one be idle, and neither is what the row asked
    for. So the second call is allowed to start while the first is still running.
    """
    gate = CallGate(ServerLimits(min_gap_ms=100))
    order: list[str] = []
    first, second = Held(gate, "first", order), Held(gate, "second", order)
    a = asyncio.create_task(first.run())
    await asyncio.sleep(SETTLE_S)
    b = asyncio.create_task(second.run())
    await asyncio.sleep(0.15)
    assert second.got, "the second started while the first was still holding its slot"
    assert not first.released.is_set()
    assert second.start - first.start >= 0.09

    first.released.set()
    second.released.set()
    await asyncio.gather(a, b)


async def test_two_callers_that_arrive_together_are_queued_a_gap_apart():
    """The start time is reserved under no ``await``, so two callers cannot both be told "now"."""
    gate = CallGate(ServerLimits(min_gap_ms=100))
    loop = asyncio.get_running_loop()
    started: list[float] = []

    async def take() -> None:
        await gate.acquire()
        started.append(loop.time())
        gate.release()

    await asyncio.gather(take(), take())
    assert len(started) == 2
    assert started[1] - started[0] >= 0.09, started


async def test_zero_on_both_boxes_asks_for_nothing_at_all():
    """The default, and the reason an existing row is untouched by this feature.

    The hub never builds a gate for a row that asks for nothing, but the gate has to answer the same
    way if it is ever handed zeros: five callers, five slots, nobody waiting.
    """
    gate = CallGate(ServerLimits())
    assert gate.limits.off
    order: list[str] = []
    held = [Held(gate, str(index), order) for index in range(5)]
    tasks = [asyncio.create_task(one.run()) for one in held]
    await asyncio.sleep(SETTLE_S)
    assert all(one.got for one in held)
    assert gate.in_flight == 5 and gate.waiting == 0
    for one in held:
        one.released.set()
    await asyncio.gather(*tasks)


async def test_a_caller_cancelled_while_it_holds_a_slot_gives_the_slot_back():
    gate = CallGate(ServerLimits(max_concurrent=1))
    order: list[str] = []
    first, second = Held(gate, "first", order), Held(gate, "second", order)
    a = asyncio.create_task(first.run())
    await asyncio.sleep(SETTLE_S)
    b = asyncio.create_task(second.run())
    first.released.set()
    await asyncio.sleep(SETTLE_S)
    assert second.got and gate.in_flight == 1

    b.cancel()
    with pytest.raises(asyncio.CancelledError):
        await b
    assert gate.in_flight == 0, "the cancelled call gave its slot back"

    third = Held(gate, "third", order)
    c = asyncio.create_task(third.run())
    await asyncio.sleep(SETTLE_S)
    assert third.got, "and the row still answers afterwards"
    third.released.set()
    await asyncio.gather(a, c)


async def test_a_caller_cancelled_in_the_queue_does_not_take_a_slot_it_never_had():
    """The other half of cancellation: the deque no longer says who was handed a slot.

    Without that distinction a cancelled waiter would hand back a slot it never held, and the cap
    would drift down by one every time a turn was cancelled — until a row answered nothing at all.
    """
    gate = CallGate(ServerLimits(max_concurrent=1))
    order: list[str] = []
    first, queued = Held(gate, "first", order), Held(gate, "queued", order)
    a = asyncio.create_task(first.run())
    await asyncio.sleep(SETTLE_S)
    b = asyncio.create_task(queued.run())
    await asyncio.sleep(SETTLE_S)
    assert gate.waiting == 1

    b.cancel()
    with pytest.raises(asyncio.CancelledError):
        await b
    assert gate.waiting == 0
    assert gate.in_flight == 1, "the cap is still one, not zero"

    first.released.set()
    await asyncio.gather(a)
    later = Held(gate, "later", order)
    c = asyncio.create_task(later.run())
    await asyncio.sleep(SETTLE_S)
    assert later.got
    later.released.set()
    await c


async def test_a_wait_that_runs_out_leaves_the_count_exactly_where_it_was():
    """The deadline lives inside the gate, so a refusal cannot lose the slot it was waiting for.

    This is the shape the panel's two boxes make: one call at a time, and a turn that gives up
    before its turn comes. A refusal that booked a slot nobody holds costs the row one call of
    capacity every time someone changes their mind, and nothing in the log says so — a server that
    stops answering with no reason attached is the failure this file exists to keep out.
    """
    gate = CallGate(ServerLimits(max_concurrent=1))
    assert await gate.acquire() is True, "the only slot"
    assert await gate.acquire(wait_s=0.05) is False, "the second caller is refused"
    assert (gate.in_flight, gate.waiting) == (1, 0), "and the count still says one call, not two"

    gate.release()
    assert (gate.in_flight, gate.waiting) == (0, 0)
    assert await gate.acquire(wait_s=0.05) is True, "the row still answers afterwards"
    gate.release()


async def test_a_slot_handed_to_a_waiter_that_was_just_cancelled_is_taken_back():
    """The ordering a caller cannot see from outside, and the reason `_granted` exists.

    The wait is cancelled and the slot is handed over before the cancelled coroutine gets a chance
    to leave the queue. The handover booked it, so the gate has to notice and take it back —
    otherwise the cap drifts down by one every time a turn is cancelled.
    """
    gate = CallGate(ServerLimits(max_concurrent=1))
    assert await gate.acquire() is True, "the only slot"
    waiter = asyncio.create_task(gate.acquire(wait_s=5.0))
    await asyncio.sleep(SETTLE_S)
    assert gate.waiting == 1

    waiter.cancel()
    gate.release()
    assert gate.in_flight == 1, "the handover booked the slot before the waiter woke up"
    with pytest.raises(asyncio.CancelledError):
        await waiter
    assert (gate.in_flight, gate.waiting) == (0, 0), "and the gate took it back"

    assert await gate.acquire(wait_s=0.05) is True, "the row still answers"
    gate.release()


async def test_a_wait_that_refuses_early_burns_no_gap_for_the_callers_behind_it():
    """Refuse before reserving a start, so three refusals do not push the row three gaps out."""
    gate = CallGate(ServerLimits(min_gap_ms=5000))
    assert await gate.acquire(wait_s=0.05) is True, "the first call may start now"
    reserved = gate.next_start
    gate.release()

    for _ in range(3):
        assert await gate.acquire(wait_s=0.02) is False, "the next legal start is five seconds off"
    assert gate.next_start == reserved, "and refusing did not move it"
    assert (gate.in_flight, gate.waiting) == (0, 0)


async def test_raising_the_cap_hands_a_slot_to_someone_already_waiting():
    gate = CallGate(ServerLimits(max_concurrent=1))
    order: list[str] = []
    first, second = Held(gate, "first", order), Held(gate, "second", order)
    a = asyncio.create_task(first.run())
    await asyncio.sleep(SETTLE_S)
    b = asyncio.create_task(second.run())
    await asyncio.sleep(SETTLE_S)
    assert not second.got

    gate.configure(ServerLimits(max_concurrent=2))
    await asyncio.sleep(SETTLE_S)
    assert second.got, "a wider cap is a promise the waiting caller can use immediately"
    assert gate.in_flight == 2

    first.released.set()
    second.released.set()
    await asyncio.gather(a, b)


async def test_lowering_the_cap_binds_the_next_call_and_cancels_nothing_in_flight():
    """A half-finished tool call is a page that was clicked and a file that was written.

    So a lowered cap is not enforced by cutting a call short; it binds once the calls that were
    already running are done.
    """
    gate = CallGate(ServerLimits(max_concurrent=3))
    order: list[str] = []
    running = [Held(gate, str(index), order) for index in range(3)]
    tasks = [asyncio.create_task(one.run()) for one in running]
    await asyncio.sleep(SETTLE_S)
    assert gate.in_flight == 3

    gate.configure(ServerLimits(max_concurrent=1))
    assert gate.in_flight == 3, "nothing was cancelled to make room"

    fourth = Held(gate, "fourth", order)
    d = asyncio.create_task(fourth.run())
    for one in running:
        one.released.set()
    await asyncio.gather(*tasks)
    await asyncio.sleep(SETTLE_S)
    assert fourth.got and gate.in_flight == 1

    fifth = Held(gate, "fifth", order)
    e = asyncio.create_task(fifth.run())
    await asyncio.sleep(SETTLE_S)
    assert not fifth.got, "and the new cap holds from here on"
    fourth.released.set()
    await asyncio.sleep(SETTLE_S)
    assert fifth.got
    fifth.released.set()
    await d
    await e


# ── the definitions file ─────────────────────────────────────────────────────


def _store(tmp_path: Path) -> McpServerStore:
    store = McpServerStore(tmp_path / "mcp_servers.json")
    store.load()
    return store


def test_the_two_numbers_survive_the_file(tmp_path: Path):
    store = _store(tmp_path)
    store.add(
        OwnServer(name="metered", command="uvx", args=("some-server==0.3.2",))
    )
    store.set_limits("metered", ServerLimits(max_concurrent=1, min_gap_ms=1500))

    written = json.loads(store.path.read_text(encoding="utf-8"))
    row = written["servers"]["metered"]
    assert row["max_concurrent"] == 1
    assert row["min_gap_ms"] == 1500

    again = McpServerStore(store.path)
    again.load()
    entry = again.get("metered")
    assert entry is not None
    assert entry.limits() == ServerLimits(1, 1500), "and a restart reads the same numbers back"
    assert again.problems == ()


def test_a_row_that_asks_for_nothing_writes_neither_key(tmp_path: Path):
    """Zero is "no limit", which is what the file said before these keys existed.

    Writing the key anyway would be writing a decision nobody made, and — worse — a row that was
    limited and is not any more would keep the keys at zero forever, which reads as though someone
    chose it.
    """
    store = _store(tmp_path)
    store.add(OwnServer(name="one", command="npx", args=("a-mcp==1.0.0",)))
    row = json.loads(store.path.read_text(encoding="utf-8"))["servers"]["one"]
    assert "max_concurrent" not in row and "min_gap_ms" not in row

    store.set_limits("one", ServerLimits(max_concurrent=2, min_gap_ms=0))
    row = json.loads(store.path.read_text(encoding="utf-8"))["servers"]["one"]
    assert row["max_concurrent"] == 2
    assert "min_gap_ms" not in row, "only the box that was filled in is written"

    store.set_limits("one", ServerLimits())
    row = json.loads(store.path.read_text(encoding="utf-8"))["servers"]["one"]
    assert "max_concurrent" not in row and "min_gap_ms" not in row, "and both go away again"


def test_limiting_a_name_that_is_not_here_names_the_name_field(tmp_path: Path):
    store = _store(tmp_path)
    with pytest.raises(McpStoreError) as caught:
        store.set_limits("nope", ServerLimits(max_concurrent=1, min_gap_ms=0))
    assert caught.value.fields == ("name",)
    assert "another tool" in caught.value.message


@pytest.mark.parametrize(
    ("limits", "field"),
    [
        (ServerLimits(MAX_CONCURRENT_MAX + 1, 0), "max_concurrent"),
        (ServerLimits(-1, 0), "max_concurrent"),
        (ServerLimits(0, MIN_GAP_MS_MAX + 1), "min_gap_ms"),
        (ServerLimits(0, -1), "min_gap_ms"),
    ],
)
def test_a_number_out_of_its_bounds_is_refused_naming_the_field(
    tmp_path: Path, limits: ServerLimits, field: str
):
    """Checked here as well as on the wire, because a caller that skipped the wire model must not
    hand a gate a negative number."""
    store = _store(tmp_path)
    store.add(OwnServer(name="one", command="npx", args=("a-mcp==1.0.0",)))
    with pytest.raises(McpStoreError) as caught:
        store.set_limits("one", limits)
    assert caught.value.fields == (field,)
    saved = store.get("one")
    assert saved is not None and saved.limits() == ServerLimits(), "nothing half-written was left"


def test_a_number_written_by_hand_out_of_range_is_refused_on_load(tmp_path: Path):
    """A hand-edit meets the same bounds as a click, and loses the same argument as every other
    broken entry: that one row, named, with the rest of the file left alone."""
    path = tmp_path / "mcp_servers.json"
    path.write_text(
        json.dumps(
            {
                "servers": {
                    "one": {
                        "type": "stdio",
                        "command": "npx",
                        "args": ["a-mcp==1.0.0"],
                        "max_concurrent": MAX_CONCURRENT_MAX + 1,
                    },
                    "two": {"type": "stdio", "command": "npx", "args": ["b-mcp==1.0.0"]},
                }
            }
        ),
        encoding="utf-8",
    )
    store = McpServerStore(path)
    store.load()
    assert [server.name for server in store.entries()] == ["two"]
    assert len(store.problems) == 1
    assert "max_concurrent" in store.problems[0]


def test_the_store_hands_the_hub_only_the_rows_that_ask_for_something(tmp_path: Path):
    """The hub's whole rule — a gate exists exactly for the names in here — starts in here."""
    store = _store(tmp_path)
    store.add(OwnServer(name="quiet", command="npx", args=("a-mcp==1.0.0",)))
    store.add(OwnServer(name="loud", command="npx", args=("b-mcp==1.0.0",)))
    store.set_limits("loud", ServerLimits(max_concurrent=1, min_gap_ms=2000))
    assert store.limits == {"loud": ServerLimits(1, 2000)}


# ── the hub ──────────────────────────────────────────────────────────────────


class _Answering:
    """A stand-in ``ClientSession`` that records when each call reached the server.

    ``hold`` is how a test keeps a call in flight: the cap and the spacing are only observable if a
    call can be made to take a known amount of time, and a real server's timing is not something a
    test may depend on.
    """

    def __init__(self, name: str) -> None:
        self.name = name
        self.started: list[float] = []
        self.calls: list[str] = []
        self.hold: asyncio.Event | None = None
        self.refuses = False

    async def __aenter__(self) -> _Answering:
        return self

    async def __aexit__(self, *_: object) -> bool:
        return False

    async def initialize(self) -> Any:
        return SimpleNamespace(
            serverInfo=SimpleNamespace(name=self.name, version="1.0"),
            protocolVersion="2025-11-25",
            capabilities=SimpleNamespace(
                tools=True, resources=False, prompts=False, logging=False, completion=False
            ),
        )

    async def list_tools(self) -> Any:
        return SimpleNamespace(tools=[])

    async def call_tool(
        self, tool: str, arguments: Any, *, read_timeout_seconds: Any = None
    ) -> Any:
        self.started.append(asyncio.get_running_loop().time())
        self.calls.append(tool)
        if self.hold is not None:
            await self.hold.wait()
        text = "no results" if self.refuses else "ok"
        return SimpleNamespace(
            content=[SimpleNamespace(type="text", text=text)], isError=self.refuses
        )


class _FakeTransport:
    def __init__(self, name: str) -> None:
        self.name = name

    async def __aenter__(self) -> tuple[str, str]:
        return self.name, self.name

    async def __aexit__(self, *_: object) -> bool:
        return False


def _hub(
    monkeypatch: pytest.MonkeyPatch,
    names: tuple[str, ...],
    *,
    limits: dict[str, ServerLimits] | None = None,
    call_timeout_s: float = 60.0,
) -> tuple[McpHub, dict[str, _Answering]]:
    """The real hub over a session fake, so the gate is the real thing in the real call path.

    The hub is not faked on purpose: which calls reach a server, and when, is decided inside it.
    """
    answers: dict[str, _Answering] = {}

    def fake_stdio_client(params: Any, *, errlog: Any = None) -> Any:
        return _FakeTransport(str(params.args[0]))

    def fake_session(read: Any, write: Any) -> Any:
        return answers.setdefault(str(read), _Answering(str(read)))

    monkeypatch.setattr("maximus.mcp.client.stdio_client", fake_stdio_client)
    monkeypatch.setattr("maximus.mcp.client.ClientSession", fake_session)
    hub = McpHub(
        [ServerSpec(name=name, command=sys.executable, args=(name,)) for name in names],
        call_timeout_s=call_timeout_s,
        limits=limits,
    )
    return hub, answers


async def test_a_capped_server_runs_one_call_at_a_time(monkeypatch: pytest.MonkeyPatch):
    hub, answers = _hub(
        monkeypatch, ("metered",), limits={"metered": ServerLimits(max_concurrent=1)}
    )
    assert await hub.start() == ()
    server = answers["metered"]
    server.hold = asyncio.Event()

    a = asyncio.create_task(hub.call("metered", "measured_tool", {}))
    await asyncio.sleep(SETTLE_S)
    assert server.calls == ["measured_tool"]
    b = asyncio.create_task(hub.call("metered", "measured_tool", {}))
    await asyncio.sleep(SETTLE_S)
    assert len(server.calls) == 1, "the second call was never sent to the server"

    server.hold.set()
    first, second = await asyncio.gather(a, b)
    assert (first.is_error, second.is_error) == (False, False)
    assert len(server.calls) == 2
    await hub.shutdown()


async def test_a_spacing_holds_the_second_call_at_the_hub(monkeypatch: pytest.MonkeyPatch):
    hub, answers = _hub(
        monkeypatch, ("metered",), limits={"metered": ServerLimits(min_gap_ms=120)}
    )
    assert await hub.start() == ()
    server = answers["metered"]
    await hub.call("metered", "measured_tool", {})
    await hub.call("metered", "measured_tool", {})
    assert len(server.started) == 2
    assert server.started[1] - server.started[0] >= 0.11, server.started
    await hub.shutdown()


async def test_a_call_that_waits_too_long_is_refused_and_names_its_own_limit(
    monkeypatch: pytest.MonkeyPatch,
):
    """A row set wider than a turn is willing to wait gets a sentence, not a hang.

    The refusal also says nothing was asked of the server, because that is the part the person
    acting on it needs: the anti-bot page they are trying to avoid was not provoked by this call.
    """
    hub, answers = _hub(
        monkeypatch,
        ("metered",),
        limits={"metered": ServerLimits(max_concurrent=1, min_gap_ms=60_000)},
        call_timeout_s=0.05,
    )
    assert await hub.start() == ()
    server = answers["metered"]
    server.hold = asyncio.Event()

    a = asyncio.create_task(hub.call("metered", "measured_tool", {}))
    await asyncio.sleep(SETTLE_S)
    second = await hub.call("metered", "measured_tool", {})
    assert second.is_error is True
    assert "1 call(s) at a time" in second.text
    assert "Nothing was asked of the server" in second.text
    assert len(server.calls) == 1, "the refused call never reached the server"

    server.hold.set()
    first = await a
    assert first.is_error is False
    await hub.shutdown()


async def test_moving_the_numbers_binds_the_next_call_without_a_restart(
    monkeypatch: pytest.MonkeyPatch,
):
    """The panel's two boxes are live, and that is a claim about the running process.

    Nothing here closes or reopens a session: the gate belongs to the hub, and moving the numbers
    reaches the callers already waiting on it.
    """
    hub, answers = _hub(
        monkeypatch, ("metered",), limits={"metered": ServerLimits(max_concurrent=1)}
    )
    assert await hub.start() == ()
    server = answers["metered"]
    server.hold = asyncio.Event()

    a = asyncio.create_task(hub.call("metered", "measured_tool", {}))
    await asyncio.sleep(SETTLE_S)
    b = asyncio.create_task(hub.call("metered", "measured_tool", {}))
    await asyncio.sleep(SETTLE_S)
    assert len(server.calls) == 1

    hub.set_limits("metered", ServerLimits(max_concurrent=2))
    await asyncio.sleep(SETTLE_S)
    assert len(server.calls) == 2, "the waiting call went out without anything being restarted"
    assert hub.connected == ("metered",)
    assert hub.limits_for("metered") == ServerLimits(max_concurrent=2)

    server.hold.set()
    await asyncio.gather(a, b)
    await hub.shutdown()


async def test_putting_both_boxes_back_to_zero_takes_the_gate_away(
    monkeypatch: pytest.MonkeyPatch,
):
    hub, answers = _hub(
        monkeypatch, ("metered",), limits={"metered": ServerLimits(max_concurrent=1)}
    )
    assert await hub.start() == ()
    assert hub.limits_for("metered") == ServerLimits(max_concurrent=1)

    hub.set_limits("metered", ServerLimits())
    assert hub.limits_for("metered").off
    server = answers["metered"]
    server.hold = asyncio.Event()
    a = asyncio.create_task(hub.call("metered", "measured_tool", {}))
    b = asyncio.create_task(hub.call("metered", "measured_tool", {}))
    await asyncio.sleep(SETTLE_S)
    assert len(server.calls) == 2, "unlimited means both calls are in flight"
    server.hold.set()
    await asyncio.gather(a, b)
    await hub.shutdown()


async def test_a_row_that_asked_for_nothing_pays_no_gate_at_all(
    monkeypatch: pytest.MonkeyPatch,
):
    hub, answers = _hub(monkeypatch, ("playwright",))
    assert await hub.start() == ()
    assert hub.limits_for("playwright").off
    server = answers["playwright"]
    server.hold = asyncio.Event()
    tasks = [
        asyncio.create_task(hub.call("playwright", "browser_navigate", {})) for _ in range(3)
    ]
    await asyncio.sleep(SETTLE_S)
    assert len(server.calls) == 3
    server.hold.set()
    await asyncio.gather(*tasks)
    await hub.shutdown()


async def test_a_slot_comes_back_after_a_call_the_server_refused(
    monkeypatch: pytest.MonkeyPatch,
):
    """An error result is still a finished call.

    A slot that is only given back on success is a row that stops answering after ``max_concurrent``
    failures — which, for a rate-limited server, is exactly the failure the person is trying to
    diagnose.
    """
    hub, answers = _hub(
        monkeypatch, ("metered",), limits={"metered": ServerLimits(max_concurrent=1)}
    )
    assert await hub.start() == ()
    server = answers["metered"]
    server.refuses = True

    first = await hub.call("metered", "measured_tool", {})
    second = await hub.call("metered", "measured_tool", {})
    assert (first.is_error, second.is_error) == (True, True)
    assert len(server.calls) == 2, "the second call was sent, so the slot came back"
    await hub.shutdown()


async def test_the_gate_sits_in_front_of_every_call_the_hub_makes(
    monkeypatch: pytest.MonkeyPatch,
):
    """The reason the gate is in ``call`` and not in the agent: there is one way in.

    Four call sites — the agent, the desktop lease's status poll, and the lease's run and retry —
    all reach the same method, so a cap named on a row holds for all of them. This checks the shape
    the tests above depend on: every call this hub makes is a call to ``call_tool``.
    """
    hub, answers = _hub(
        monkeypatch, ("windows-mcp",), limits={"windows-mcp": ServerLimits(max_concurrent=2)}
    )
    assert await hub.start() == ()
    server = answers["windows-mcp"]
    results = await asyncio.gather(
        *[hub.call("windows-mcp", f"tool_{index}", {}) for index in range(5)]
    )
    assert all(not result.is_error for result in results)
    assert len(server.calls) == 5
    assert len(server.started) == 5
    await hub.shutdown()
