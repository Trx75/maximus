"""Shared fixtures: a scripted provider that behaves like a real streaming server.

One fixture here is not a fake of anything: it is the guard that keeps this suite out of the
directory the application uses for real. It is autouse and session-scoped, so it runs before any
test can reach the filesystem.
"""

from __future__ import annotations

import asyncio
import os
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest

from maximus.agent.runtime import TurnRuntime
from maximus.config import default_data_dir
from maximus.llm.provider import LLMProvider
from maximus.llm.types import (
    ContentDelta,
    FinishReason,
    GenerationParams,
    HealthSnapshot,
    Message,
    ModelInfo,
    PerfSnapshot,
    StreamEnd,
    StreamEvent,
)
from maximus.server.bus import EventBus

FAKE_MODEL = "fake-model-for-tests"


@pytest.fixture(scope="session", autouse=True)
def _never_the_real_data_dir(tmp_path_factory: pytest.TempPathFactory) -> None:
    """Point the data directory somewhere throwaway unless the caller already did.

    Commands in ``__main__`` resolve the default data directory and then write in it: the shipped
    MCP server file appears on a first run, and since the rename (ADR-090) a first run also moves
    the directory left by the old application name into place. A test that runs one of those
    commands with nothing in the environment therefore does something to the person's own history.
    That is not hypothetical — the suite did exactly that to ``%LOCALAPPDATA%`` on 2026-10-24, and
    the only reason nothing was lost is that the file it refused to overwrite happened to be an
    older copy of the same shipped default.

    Session-scoped because the alternative is a directory per test for a suite where most tests
    never touch the filesystem, and an outer value is honoured because ``scripts/package.ps1`` and
    CI point this variable somewhere on purpose. An outer value that *is* the real default is
    replaced rather than trusted: the person who set it meant the application to use it, not the
    test suite.
    """
    real = default_data_dir().resolve()
    outer = os.environ.get("MAXIMUS_DATA_DIR")
    if outer and Path(outer).resolve() != real:
        return
    os.environ["MAXIMUS_DATA_DIR"] = str(tmp_path_factory.mktemp("data-dir"))


class FakeProvider:
    """Stands in for Strata. Records how it was used and can be cancelled mid-stream."""

    # The two names every real provider carries and the settings layer reads: the log line about
    # an engine swap asks for both, the panel's engine row reads the first, and the tests about a
    # live engine patch assert on them through the handle. Declared here rather than patched on
    # from outside, so the fake is the same shape as what it stands in for and a test cannot
    # assert its way past a missing attribute.
    engine_name = "strata"
    base_url = "fake://provider"

    def __init__(
        self,
        events: list[StreamEvent] | None = None,
        *,
        health: HealthSnapshot | None = None,
        perf: PerfSnapshot | None = None,
        delay_s: float = 0.0,
        error: Exception | None = None,
        fail_after: Exception | None = None,
        finish: FinishReason | None = "stop",
        rounds: list[list[StreamEvent]] | None = None,
    ) -> None:
        self.events = events or []
        # A tool-using turn asks the provider more than once, and each pass answers
        # differently: the first ends in a tool call, the last in text. ``rounds`` is
        # consumed one list per call; once it is empty the scripted ``events`` replay, so a
        # test about the *first* pass keeps working unchanged.
        self.rounds = list(rounds) if rounds is not None else []
        self.health_snapshot = health or HealthSnapshot(
            reachable=True, loaded=True, model=FAKE_MODEL, max_context=4096, busy=False, queued=0
        )
        # The instrument panel, as a stand-in for the one a real engine publishes. Deliberately
        # sparse: a test that wants a number on the performance panel sets it, and a test that
        # wants to see the panel say "the engine is not answering" passes an unreachable
        # snapshot. The defaults are the shape of an idle engine, which is what the measured one
        # sends — `live` all nulls, hardware still sampled.
        self.perf_snapshot = perf or PerfSnapshot(reachable=True, model=FAKE_MODEL)
        self.metrics_calls = 0
        self.delay_s = delay_s
        # `error` fails instead of streaming; `fail_after` streams the scripted events and
        # *then* fails, which is the shape a mid-generation transport error has. Tests about
        # partial answers need the second one.
        self.error = error
        self.fail_after = fail_after
        # The finish_reason the scripted stream ends with. A reasoning model that spends its
        # whole budget thinking reports "length" with no content at all, and the runtime has
        # to tell that apart from a normal stop.
        self.finish = finish
        self.calls = 0
        self.closed = False
        self.interrupted = False
        # None until the first call: a test that reads it must check the provider really
        # was called rather than comparing against an empty list and passing by accident.
        self.last_messages: list[Message] | None = None
        self.all_messages: list[list[Message]] = []
        # The generation parameters of the most recent call. A settings change is only
        # proven to be adopted if the next request carries the new value.
        self.last_params: GenerationParams | None = None

    async def health(self) -> HealthSnapshot:
        return self.health_snapshot

    async def metrics(self) -> PerfSnapshot:
        self.metrics_calls += 1
        return self.perf_snapshot

    async def list_models(self) -> list[ModelInfo]:
        return [ModelInfo(id=FAKE_MODEL, context=4096, status="loaded")]

    async def resolve_model(self) -> str:
        return FAKE_MODEL

    async def stream(self, messages, params) -> AsyncGenerator[StreamEvent]:
        self.calls += 1
        self.last_messages = messages
        self.last_params = params
        # Every pass, in order: a multi-round turn has to be asserted on the second and
        # third request, not only on the last one.
        self.all_messages.append(list(messages))
        events = self.rounds.pop(0) if self.rounds else self.events
        if self.error is not None:
            raise self.error
        try:
            for event in events:
                if self.delay_s:
                    await asyncio.sleep(self.delay_s)
                yield event
            if self.fail_after is not None:
                raise self.fail_after
            yield StreamEnd(finish_reason=self.finish, request_id="chatcmpl-fake")
        except asyncio.CancelledError:
            self.interrupted = True
            raise

    async def complete(self, messages, params) -> str:
        return "".join(e.text for e in self.events if isinstance(e, ContentDelta))

    async def close(self) -> None:
        self.closed = True


@pytest.fixture
def bus() -> EventBus:
    return EventBus(replay_size=256)


def make_runtime(provider: LLMProvider, bus: EventBus, **kwargs: Any) -> TurnRuntime:
    """Wrap TurnRuntime the way the server does, with a health poll fast enough to test.

    The provider is typed as the protocol rather than as FakeProvider because
    test_cancel_transport passes the real StrataProvider through this same helper — the
    runtime only ever sees the protocol, and the helper should not be stricter than it is.
    """
    return TurnRuntime(provider, bus, health_interval_s=0.05, **kwargs)


async def wait_idle(runtime, budget_s: float = 2.0) -> None:
    """Wait for the active turn to reach a terminal event. Fails loudly if it never does."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + budget_s
    while runtime.active_turn_id is not None:
        await asyncio.sleep(0.01)
        if loop.time() > deadline:
            msg = "turn never reached a terminal event"
            raise AssertionError(msg)


async def wait_for(predicate, timeout_s: float = 2.0) -> None:
    """Poll until a condition holds. Fails loudly rather than hanging the suite."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while not predicate():
        await asyncio.sleep(0.01)
        if loop.time() > deadline:
            raise AssertionError("condition never became true")


def collect(bus: EventBus) -> list[dict[str, Any]]:
    """Everything the bus holds, as wire-format dicts.

    Replayed history and live queue are read together: a subscriber sees the replay
    buffer first, then anything published after it attached.
    """
    sub = bus.subscribe(replay_from=0)
    events = list(sub.replay)
    while not sub.queue.empty():
        events.append(sub.queue.get_nowait())
    bus.unsubscribe(sub)
    return [e.model_dump(mode="json") for e in events]


def types_of(events: list[dict[str, Any]]) -> list[str]:
    return [e["type"] for e in events]


def text_of(events: list[dict[str, Any]]) -> str:
    return "".join(e["payload"]["text"] for e in events if e["type"] == "token.delta")
