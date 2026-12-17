"""The tool loop closing with an answer, against the real model (opt-in: ``pytest -m live``).

ADR-042's amendment rests on a claim no fake provider can settle: that a model whose tool loop was
closed on it gives an honest account of the rounds it *did* get, rather than inventing the rest.
``tests/test_tool_rounds.py`` proves the runtime asks for that answer; only a real model can show
whether the answer is worth having.

One real local tool — ``memory_remember`` — on a store in a temporary directory, so nothing of the
user's memory is touched, and a ceiling of **one** round so the close is forced rather than waited
for. The approval card is answered from the bus, the way the UI answers it. What the model actually
said is printed rather than graded beyond the grounded half: the wording is the model's, and a hard
assertion on it would be a check that fails on style.
"""

from __future__ import annotations

import asyncio
import contextlib
import sqlite3
from collections.abc import AsyncIterator, Iterator

import pytest

from maximus.agent.builtins import memory_tool
from maximus.agent.tools import ToolRunner
from maximus.llm.strata import StrataProvider
from maximus.llm.types import GenerationParams
from maximus.mcp.client import McpHub
from maximus.mcp.registry import ToolRegistry
from maximus.permissions.approvals import ApprovalLedger
from maximus.permissions.policy import Policy
from maximus.store.db import connect, migrate
from maximus.store.memory import MemoryStore
from tests.conftest import collect, make_runtime, wait_idle

pytestmark = pytest.mark.live

BASE = "http://127.0.0.1:8080"


@pytest.fixture
def conn(tmp_path) -> Iterator[sqlite3.Connection]:
    connection = connect(tmp_path / "maximus.db")
    migrate(connection)
    yield connection
    connection.close()


@pytest.fixture
async def provider() -> AsyncIterator[StrataProvider]:
    instance = StrataProvider(BASE)
    try:
        if not (await instance.health()).reachable:
            await instance.close()
            pytest.skip(f"Strata is not reachable at {BASE} — start it to run live tests")
        yield instance
    finally:
        await instance.close()


#: The repo-wide per-test timeout is 30 s (pyproject). A turn that makes three passes at a real
#: local model — one that calls a tool, one refused by the ceiling, one answering — needs more than
#: that, and a timeout reported where the honest answer is "the model is still thinking" is worse
#: than no timeout at all.
@pytest.mark.timeout(300)
async def test_a_real_model_answers_from_the_rounds_it_actually_got(bus, conn, provider) -> None:
    """The second half of the job cannot be asked for until the first result is read.

    That is what forces a second round: the note the model is told to store second is *the id the
    first call reports*, which is not knowable in the first pass. A model that batched both calls
    into one round would have to invent that id, and the assertion at the end would fail on the
    fabricated note — which is the failure this whole amendment exists to avoid.
    """
    model = await provider.resolve_model()
    store = MemoryStore(conn)
    spec, handler = memory_tool(store)

    registry = ToolRegistry()
    # If the built-in does not register, the run proves nothing at all — the model would be
    # offered no tool and the turn would end on its first pass.
    assert registry.register_local([spec]) == ()
    ledger = ApprovalLedger()
    runner = ToolRunner(
        registry,
        McpHub([]),
        Policy(),
        ledger,
        approval_timeout_s=120.0,
        local_tools={spec.name: handler},
    )
    runner.apply_limits(
        approval_timeout_s=120.0, max_result_chars=4_000, max_rounds=1, repeat_limit=3
    )

    runtime = make_runtime(
        provider,
        bus,
        tools=runner,
        params=GenerationParams(model=model, max_tokens=400, temperature=0.0),
    )
    await runtime.submit(
        "Store exactly two notes, one tool call at a time, waiting for each result before the "
        "next call. First note: 'my favourite colour is blue'. Second note: the id that the "
        "first call reported, written as 'the first note was stored as <id>'. Then tell me what "
        "you stored."
    )

    # Every card is answered as it appears, for as long as the turn lives. Answering one card and
    # then waiting is what made an earlier run of this check meaningless: the model asked twice,
    # the second card sat unanswered for its whole 120 s and expired into a refusal, and the turn
    # that ended was a turn about an expired card rather than about a closed tool loop.
    answered: set[str] = set()

    async def answer_cards() -> None:
        while runtime.active_turn_id is not None:
            for event in collect(bus):
                if event["type"] != "approval.requested":
                    continue
                approval_id = event["payload"]["approval_id"]
                if approval_id not in answered:
                    answered.add(approval_id)
                    ledger.decide(approval_id, "allow")
            await asyncio.sleep(0.05)

    card_task = asyncio.create_task(answer_cards())
    try:
        await wait_idle(runtime, budget_s=240)
    finally:
        card_task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await card_task

    events = collect(bus)
    types = [e["type"] for e in events]
    completed = [e for e in events if e["type"] == "turn.completed"]
    assert completed, f"the turn did not complete, it ended: {types}"
    payload = completed[-1]["payload"]
    assert payload.get("stopped_reason") == "tool_round_limit", (
        f"the ceiling never closed the loop — the model finished inside one round, so this run "
        f"measured nothing about the close: {payload}"
    )
    assert payload["stopped_at_rounds"] == 1

    answer = "".join(e["payload"]["text"] for e in events if e["type"] == "token.delta").strip()
    facts = store.list_facts()
    print(f"\nmodel {model!r} — one round allowed, {len(answered)} card(s) answered")
    print(f"stored facts: {[f.value for f in facts]}")
    print(f"the answer it gave from a closed loop: {answer!r}")

    assert len(facts) == 1, f"only the first call may have run, and the store says {facts}"
    assert "blue" in facts[0].value.lower(), facts[0].value
    assert answer, "a completed turn with no answer text would be a fake success"
    assert "blue" in answer.lower(), (
        f"the one result it really got was that blue was stored, and the answer does not "
        f"mention it: {answer!r}"
    )
