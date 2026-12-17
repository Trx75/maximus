"""A delegated worker through the gate: classified, registered, asked about, bounded.

``test_delegation.py`` covers what ``[delegation]`` resolves to. This file covers what happens when
a model calls the thing it resolved to, which is where ADR-028's properties are actually enforced:

* its tools are ``code-execution`` by what the worker *is*, and stay unregistered until
  ``[mcp].register_tools`` names them exactly (property 1);
* an ``[permissions].allow`` entry registers a worker's tool and does **not** silence the card —
  the two keys answer different questions and the stricter one wins (properties 1 and 6);
* the card names the directory the spawn was given, which is the one fact the model was never
  given (property 6);
* silence is a refusal, and ``tool.started`` / ``tool.finished`` bracket the refused call too;
* the per-turn cap is checked *before* a card is raised, so no card is ever asked about a call that
  was already refused;
* the worker's answer is cut at ``[delegation].max_output_chars`` — not at the tool-server limit —
  with the truncation named inside the text (property 5).

The hub is a fake that records calls, and every refusal here asserts the hub was never touched:
for a worker, "the server rejected it" would arrive after a program had already run.
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from maximus.agent.tools import ToolRunner
from maximus.config import DelegationConfig
from maximus.delegation import DelegationService
from maximus.events import Payload, ToolFinished
from maximus.llm.types import ToolCall
from maximus.mcp.client import McpHub, ToolResult
from maximus.mcp.own import OwnServer
from maximus.mcp.registry import ToolRegistry
from maximus.permissions.approvals import ApprovalLedger
from maximus.permissions.policy import Policy

WORKER = "worker"

#: A tool name a worker would invent for itself. It is in no built-in classification table, which
#: is the point: the worker's vocabulary is its own, and the gate has to decide what to do about a
#: name nobody has ever read before.
TASK_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"task": {"type": "string"}},
    "required": ["task"],
    "additionalProperties": False,
}


def advertised(name: str, schema: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "name": name,
        "description": f"the {name} tool",
        "inputSchema": schema or TASK_SCHEMA,
    }


class FakeHub(McpHub):
    """Records what reached the transport. Subclassed, because the runner takes a ``McpHub``."""

    def __init__(self, result: ToolResult | None = None) -> None:
        super().__init__([])
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.result = result or ToolResult(text="the worker's answer", is_error=False)

    async def call(self, server: str, remote_name: str, arguments: dict[str, Any]) -> ToolResult:
        self.calls.append((server, remote_name, arguments))
        return self.result


def armed_service(tmp_path: Path, **over: object) -> DelegationService:
    """A service that resolved a worker, because ``is_worker`` answers from the resolved plan.

    Built the way ``__main__`` builds it — config, then ``prepare`` over the definitions — rather
    than by poking a private attribute: the gate's behaviour depends on the plan being real.
    """
    service = DelegationService(
        DelegationConfig(
            enabled=True,
            entry=WORKER,
            working_directory=str(tmp_path),
            **over,  # type: ignore[arg-type]
        ),
        engine_endpoint="http://127.0.0.1:8080",
        engine_name="strata",
    )
    plan = service.prepare(
        [OwnServer(name=WORKER, command="node", args=("C:\\tools\\worker\\index.js",))]
    )
    assert plan.spec is not None, "these tests are about an armed worker: " + "; ".join(
        plan.problems
    )
    return service


def build(
    tmp_path: Path,
    *,
    tools: list[dict[str, Any]],
    policy: Policy | None = None,
    register: tuple[str, ...] = (),
    worker_servers: tuple[str, ...] = (WORKER,),
    approval_timeout_s: float = 5.0,
    max_result_chars: int = 12_000,
    result: ToolResult | None = None,
    delegation_over: dict[str, object] | None = None,
) -> tuple[ToolRunner, FakeHub, ApprovalLedger, list[tuple[str, Payload]], DelegationService]:
    registry = ToolRegistry(register=register, worker_servers=worker_servers)
    registry.replace_server(WORKER, tools)
    hub = FakeHub(result)
    ledger = ApprovalLedger()
    delegation = armed_service(tmp_path, **(delegation_over or {}))
    events: list[tuple[str, Payload]] = []
    runner = ToolRunner(
        registry,
        hub,
        policy or Policy(),
        ledger,
        approval_timeout_s=approval_timeout_s,
        max_result_chars=max_result_chars,
        delegation=delegation,
    )
    return runner, hub, ledger, events, delegation


def publish_into(events: list[tuple[str, Payload]]):
    def publish(event_type: str, payload: Payload) -> None:
        events.append((event_type, payload))

    return publish


def call(name: str, arguments: dict[str, Any]) -> ToolCall:
    return ToolCall(id="call-1", name=name, arguments=arguments)


# ------------------------------------------------------- what a worker's tools are classified as


async def test_a_worker_s_own_tool_names_are_code_execution_and_stay_unregistered(
    tmp_path: Path,
) -> None:
    """Property 1, from the registry's side.

    ``run_task`` is in no classification table, so the ordinary answer would be "unclassified — add
    it to ``[mcp].classify``". For a worker that sentence is wrong twice over: the verdict is not a
    formality waiting to be filled in, and the honest label is the one that says a program with a
    shell inside it is what it is. It is still not registered, and the problem line says which two
    keys would change that.
    """
    runner, hub, _, events, _ = build(tmp_path, tools=[advertised("run_task")])
    outcome = await runner.run(
        call("worker_run_task", {"task": "run the tests"}),
        approval_id="ap1",
        publish=publish_into(events),
    )
    assert hub.calls == [], "nothing reaches a worker without a registration and a person"
    # "Not registered" is not a policy refusal: the name never reached the offer, so the model is
    # told the tool does not exist. The *panel* is where the real reason is readable, in the row
    # the registry keeps for every advertised tool.
    assert outcome.ok is False and outcome.error == "unknown_tool"
    assert [e[0] for e in events] == ["tool.started", "tool.finished"]

    rows = {row.remote_name: row for row in runner.registry.rows(WORKER)}
    assert rows["run_task"].effect == "code-execution"
    assert rows["run_task"].reason == "code-execution", "not 'unclassified' — the panel says why"
    problems = " ".join(runner.registry.problems())
    assert "executes arbitrary code and is not registered" in problems
    assert "[mcp].register_tools" in problems and "[permissions].allow" in problems


async def test_a_registered_worker_tool_still_needs_an_explicit_allow_entry(
    tmp_path: Path,
) -> None:
    """The second key, and the refusal that comes before any card.

    ``[mcp].register_tools`` puts the name on the offer; the effect default for ``code-execution``
    is still ``deny``, so a registered worker tool with no ``[permissions]`` entry is refused and no
    card is raised for it. A card would imply the only thing missing was someone clicking yes.
    """
    runner, hub, _, events, _ = build(
        tmp_path, tools=[advertised("run_task")], register=("run_task",)
    )
    outcome = await runner.run(
        call("worker_run_task", {"task": "run the tests"}),
        approval_id="ap1",
        turn_id="turn-1",
        publish=publish_into(events),
    )
    assert hub.calls == []
    assert outcome.ok is False and outcome.error == "refused_by_policy"
    assert outcome.effect == "code-execution"
    assert outcome.approval == "denied"
    assert "explicit opt-in" in outcome.content
    assert [e[0] for e in events] == ["tool.started", "tool.finished"], "no card was raised"


async def test_the_same_tool_on_an_ordinary_server_is_still_refused_by_classification(
    tmp_path: Path,
) -> None:
    """The control on the test above: the worker default belongs to the worker row.

    Without this, "every unclassified tool is code execution" would pass the first test and quietly
    change what the panel says about every server this build has never read.
    """
    runner, hub, _, events, _ = build(
        tmp_path, tools=[advertised("run_task")], worker_servers=()
    )
    outcome = await runner.run(
        call("worker_run_task", {"task": "run the tests"}),
        approval_id="ap1",
        publish=publish_into(events),
    )
    assert hub.calls == []
    assert outcome.error == "unknown_tool", "an unclassified tool was never offered at all"
    rows = {row.remote_name: row for row in runner.registry.rows(WORKER)}
    assert rows["run_task"].reason == "unclassified"
    assert "is not classified" in " ".join(runner.registry.problems())


async def test_a_worker_tool_that_borrows_a_built_in_name_keeps_the_worker_floor(
    tmp_path: Path,
) -> None:
    """(A1, 2026-11-12 audit) The floor reads what a worker IS, not whether the table had a word.

    At HEAD the worker floor fired only when classification FAILED, so a worker that invents a
    tool whose bare name happens to sit in ``_CLASSIFICATION`` — ``browser_click`` is one —
    borrowed the built-in verdict, and a program with a shell inside it read as reversible-write
    with the worker label nowhere. The one thing that still beats the floor is a person's own
    ``[mcp].classify`` row: that half rides here too, because the fix must not flatten ADR-028's
    exception clause.
    """
    runner, _, _, _, _ = build(tmp_path, tools=[advertised("browser_click")])
    rows = {row.remote_name: row for row in runner.registry.rows(WORKER)}
    assert rows["browser_click"].effect == "code-execution", "not the built-in table's verdict"
    assert rows["browser_click"].reason == "code-execution", "the panel says which floor stopped it"
    assert "executes arbitrary code and is not registered" in " ".join(
        runner.registry.problems()
    )

    person = ToolRegistry(
        classify_overrides={f"{WORKER}:browser_click": "read-only"},
        worker_servers=(WORKER,),
    )
    person.replace_server(WORKER, [advertised("browser_click")])
    kept = {row.remote_name: row for row in person.rows(WORKER)}
    assert kept["browser_click"].effect == "read-only", "a person's verdict still beats the floor"


async def test_registering_a_worker_tool_offers_it_and_an_allow_entry_lets_a_card_be_asked(
    tmp_path: Path,
) -> None:
    """The two keys, doing the two different things they each do.

    ``[mcp].register_tools`` puts the name on the offer; ``[permissions].allow`` is what ADR-028
    names as the second key — and it does *not* mean the call runs with nobody asked. The card is
    raised anyway, and the log says why, because a person who wrote the allow entry is owed that
    sentence.
    """
    runner, hub, ledger, events, _ = build(
        tmp_path,
        tools=[advertised("run_task")],
        register=("run_task",),
        policy=Policy(allow=("worker_run_task",)),
    )

    async def answer() -> None:
        await asyncio.sleep(0.02)
        assert ledger.decide("ap1", "allow") is True

    task = asyncio.create_task(answer())
    outcome = await runner.run(
        call("worker_run_task", {"task": "run the tests"}),
        approval_id="ap1",
        turn_id="turn-1",
        publish=publish_into(events),
    )
    await task

    assert hub.calls == [(WORKER, "run_task", {"task": "run the tests"})]
    assert outcome.ok is True and outcome.approval == "allowed"
    assert [e[0] for e in events] == [
        "tool.started",
        "approval.requested",
        "approval.decided",
        "tool.finished",
    ]
    requested = events[1][1].model_dump()
    assert requested["effect"] == "code-execution"
    assert "delegated worker" in requested["reason"], (
        "the card says this is a worker, not merely that it is destructive"
    )


async def test_the_card_names_the_directory_the_spawn_was_given(tmp_path: Path) -> None:
    """Property 6's one fact: where the program will be standing.

    The worker's own arguments are whatever its schema takes, and none of them is a path this build
    chose. The sentence is built from the resolved plan, so a card cannot be talked into naming a
    directory the model wanted.
    """
    runner, hub, ledger, events, delegation = build(
        tmp_path,
        tools=[advertised("run_task")],
        register=("worker:run_task",),
        policy=Policy(allow=("worker_run_task",)),
    )

    async def answer() -> None:
        await asyncio.sleep(0.02)
        ledger.decide("ap1", "allow")

    task = asyncio.create_task(answer())
    await runner.run(
        call("worker_run_task", {"task": "look in the current directory"}),
        approval_id="ap1",
        turn_id="turn-1",
        publish=publish_into(events),
    )
    await task
    reason = events[1][1].model_dump()["reason"]
    # Read off the service rather than re-resolved here: the card has to name the directory the
    # plan resolved, and a test that resolved it a second way would be checking its own arithmetic.
    assert delegation.working_directory in reason
    assert "separate program" in reason
    assert "no session token" in reason
    assert hub.calls == [(WORKER, "run_task", {"task": "look in the current directory"})]
    assert delegation.turn_count == 1


async def test_nobody_answering_a_worker_card_is_a_refusal(tmp_path: Path) -> None:
    """Silence is a refusal, and the refused call is still bracketed by the two activity frames."""
    runner, hub, _, events, delegation = build(
        tmp_path,
        tools=[advertised("run_task")],
        register=("run_task",),
        policy=Policy(allow=("worker_run_task",)),
        approval_timeout_s=0.05,
    )
    outcome = await runner.run(
        call("worker_run_task", {"task": "run the tests"}),
        approval_id="ap1",
        turn_id="turn-1",
        publish=publish_into(events),
    )
    assert hub.calls == []
    assert outcome.error == "not_approved" and outcome.approval == "expired"
    assert [e[0] for e in events] == [
        "tool.started",
        "approval.requested",
        "approval.decided",
        "tool.finished",
    ]
    assert events[2][1].model_dump() == {
        "approval_id": "ap1",
        "decision": "expired",
        "resolved": False,
    }
    finished = events[3][1]
    assert isinstance(finished, ToolFinished)
    assert finished.ok is False and finished.effect == "code-execution"
    assert delegation.turn_count == 0, "a card nobody answered spends none of the turn's budget"


async def test_a_denied_worker_card_runs_nothing(tmp_path: Path) -> None:
    runner, hub, ledger, events, delegation = build(
        tmp_path,
        tools=[advertised("run_task")],
        register=("run_task",),
        policy=Policy(allow=("worker_run_task",)),
    )

    async def answer() -> None:
        await asyncio.sleep(0.02)
        ledger.decide("ap1", "deny")

    task = asyncio.create_task(answer())
    outcome = await runner.run(
        call("worker_run_task", {"task": "run the tests"}),
        approval_id="ap1",
        turn_id="turn-1",
        publish=publish_into(events),
    )
    await task
    assert hub.calls == []
    assert outcome.error == "not_approved" and outcome.approval == "denied"
    assert "Do not retry" in outcome.content
    assert delegation.turn_count == 0


async def test_a_deny_entry_outranks_the_worker_default(tmp_path: Path) -> None:
    """``[permissions].deny`` is returned before any worker rule runs.

    A person who wrote one meant it, and an upgrade-to-confirm that ran first would turn their "no"
    into a question.
    """
    runner, hub, _, events, _ = build(
        tmp_path,
        tools=[advertised("run_task")],
        register=("run_task",),
        policy=Policy(allow=("worker_run_task",), deny=("worker_run_task",)),
    )
    outcome = await runner.run(
        call("worker_run_task", {"task": "run the tests"}),
        approval_id="ap1",
        turn_id="turn-1",
        publish=publish_into(events),
    )
    assert hub.calls == []
    assert outcome.error == "refused_by_policy" and outcome.approval == "denied"
    assert [e[0] for e in events] == ["tool.started", "tool.finished"]


# ------------------------------------------------------------------- one turn's worth of delegation


async def test_the_per_turn_cap_is_checked_before_a_card_is_raised(tmp_path: Path) -> None:
    """A card about a call that was already refused is a card that lies.

    The first delegation is approved and runs; the second is refused with no second card, and the
    sentence names the number and the setting that holds it.
    """
    runner, hub, ledger, events, _ = build(
        tmp_path,
        tools=[advertised("run_task")],
        register=("run_task",),
        policy=Policy(allow=("worker_run_task",)),
        delegation_over={"max_per_turn": 1},
    )

    async def answer() -> None:
        await asyncio.sleep(0.02)
        ledger.decide("ap1", "allow")

    task = asyncio.create_task(answer())
    first = await runner.run(
        call("worker_run_task", {"task": "first"}),
        approval_id="ap1",
        turn_id="turn-1",
        publish=publish_into(events),
    )
    await task
    assert first.ok is True

    second = await runner.run(
        call("worker_run_task", {"task": "second"}),
        approval_id="ap2",
        turn_id="turn-1",
        publish=publish_into(events),
    )
    assert hub.calls == [(WORKER, "run_task", {"task": "first"})], "the second never ran"
    assert second.ok is False and second.error == "delegation_limit"
    assert [e[0] for e in events] == [
        "tool.started",
        "approval.requested",
        "approval.decided",
        "tool.finished",
        # The refusal is an activity row of its own, and no card between its two frames.
        "tool.started",
        "tool.finished",
    ]
    assert events[5][1].model_dump()["error"] == "delegation_limit"
    assert "already handed 1 task(s)" in second.content
    assert "[delegation].max_per_turn is 1" in second.content


async def test_a_second_turn_starts_the_count_again(tmp_path: Path) -> None:
    """The cap is per answer, not per process (ADR-028's second property)."""
    runner, hub, ledger, events, _ = build(
        tmp_path,
        tools=[advertised("run_task")],
        register=("run_task",),
        policy=Policy(allow=("worker_run_task",)),
        delegation_over={"max_per_turn": 1},
    )
    for turn, approval_id in (("turn-1", "ap1"), ("turn-2", "ap2")):

        async def answer(approval_id: str = approval_id) -> None:
            await asyncio.sleep(0.02)
            ledger.decide(approval_id, "allow")

        task = asyncio.create_task(answer())
        outcome = await runner.run(
            call("worker_run_task", {"task": f"work for {turn}"}),
            approval_id=approval_id,
            turn_id=turn,
            publish=publish_into(events),
        )
        await task
        assert outcome.ok is True, turn
    assert len(hub.calls) == 2


async def test_a_session_grant_carries_over_and_is_reported_as_a_grant(tmp_path: Path) -> None:
    """What the worker rule does *not* do: overrule a grant a person asked for.

    The upgrade to ``confirm`` makes the first call of a name a card. "Allow for this session" on
    that card is a person answering the same question about the same exact name in advance, and the
    activity row says ``session`` rather than ``allowed`` so nothing claims this call was asked
    about. The per-turn cap still bounds how far that carries.
    """
    runner, hub, ledger, events, _ = build(
        tmp_path,
        tools=[advertised("run_task")],
        register=("run_task",),
        policy=Policy(allow=("worker_run_task",)),
        delegation_over={"max_per_turn": 2},
    )

    async def answer() -> None:
        await asyncio.sleep(0.02)
        assert ledger.decide("ap1", "allow_session") is True

    task = asyncio.create_task(answer())
    first = await runner.run(
        call("worker_run_task", {"task": "first"}),
        approval_id="ap1",
        turn_id="turn-1",
        publish=publish_into(events),
    )
    await task
    assert first.ok is True and first.approval == "allowed"

    second = await runner.run(
        call("worker_run_task", {"task": "second"}),
        approval_id="ap2",
        turn_id="turn-1",
        publish=publish_into(events),
    )
    assert second.ok is True and second.approval == "session"
    assert len(hub.calls) == 2
    assert [e[0] for e in events].count("approval.requested") == 1, "the second asked no question"
    # The activity rows say which of the two calls a person was actually asked about.
    finished = [
        payload
        for kind, payload in events
        if kind == "tool.finished" and isinstance(payload, ToolFinished)
    ]
    assert [row.approval for row in finished] == ["allowed", "session"]
    assert any(kind == "approvals.state" for kind, _ in events), (
        "the grant bar is republished, because the count on it is what tells a person whether to "
        "take the grant back"
    )

    third = await runner.run(
        call("worker_run_task", {"task": "third"}),
        approval_id="ap3",
        turn_id="turn-1",
        publish=publish_into(events),
    )
    assert third.error == "delegation_limit", "a grant does not lift the per-turn cap"


# ------------------------------------------------------------------- its answer is data, bounded


async def test_the_worker_s_answer_is_cut_at_its_own_bound_and_says_so(tmp_path: Path) -> None:
    """Property 5, and the bound is ``[delegation]``'s own.

    The truncation is named *inside* the text the model reads, because a cut that is not stated is a
    model that believes it read the whole answer. The number in the sentence is the number this
    section holds, not the tool servers' — a limit measured against a browser is not a limit for a
    shell.
    """
    long_answer = "x" * 5_000
    runner, hub, ledger, events, _ = build(
        tmp_path,
        tools=[advertised("run_task")],
        register=("run_task",),
        policy=Policy(allow=("worker_run_task",)),
        result=ToolResult(text=long_answer, is_error=False),
        max_result_chars=12_000,
        delegation_over={"max_output_chars": 1_000},
    )

    async def answer() -> None:
        await asyncio.sleep(0.02)
        ledger.decide("ap1", "allow")

    task = asyncio.create_task(answer())
    outcome = await runner.run(
        call("worker_run_task", {"task": "read the log"}),
        approval_id="ap1",
        turn_id="turn-1",
        publish=publish_into(events),
    )
    await task
    assert outcome.ok is True
    assert hub.calls == [(WORKER, "run_task", {"task": "read the log"})]
    assert outcome.content.startswith("x" * 1_000)
    assert "truncated: the result was 5000 characters and only the first 1000 were returned" in (
        outcome.content
    )
    assert len(outcome.content) < 5_000


async def test_an_ordinary_server_s_answer_is_still_cut_at_the_tool_server_bound(
    tmp_path: Path,
) -> None:
    """The control: the delegation bound applies to the worker and to nothing else.

    A cap that leaked onto the browser row would change the behaviour of a server these tests are
    not about, which is the mistake ADR-028's second property exists to prevent.
    """
    # The browser row is classified the way the shipped table classifies a read: the point of this
    # test is which *cap* its answer gets, not whether it is offered.
    registry = ToolRegistry(
        register=("browser_read",),
        classify_overrides={"browser_read": "read-only"},
        worker_servers=(WORKER,),
    )
    registry.replace_server("playwright", [advertised("browser_read", TASK_SCHEMA)])
    registry.replace_server(WORKER, [advertised("run_task")])
    hub = FakeHub(ToolResult(text="y" * 5_000, is_error=False))
    delegation = armed_service(tmp_path, max_output_chars=1_000)
    runner = ToolRunner(
        registry,
        hub,
        Policy(allow=("playwright_browser_read",)),
        ApprovalLedger(),
        max_result_chars=2_000,
        delegation=delegation,
    )
    outcome = await runner.run(
        call("playwright_browser_read", {"task": "a page"}),
        approval_id="ap1",
        turn_id="turn-1",
        publish=lambda *_: None,
    )
    assert outcome.ok is True
    assert "truncated: the result was 5000 characters and only the first 2000 were returned" in (
        outcome.content
    )


async def test_a_worker_answer_that_is_short_enough_is_not_marked(tmp_path: Path) -> None:
    """The sentence appears when something was cut, and not otherwise.

    A marker on a whole answer teaches a model to distrust every worker reply, which is the opposite
    of what an honest bound is for.
    """
    runner, hub, ledger, events, _ = build(
        tmp_path,
        tools=[advertised("run_task")],
        register=("run_task",),
        policy=Policy(allow=("worker_run_task",)),
        result=ToolResult(text="x" * 1_000, is_error=False),
        delegation_over={"max_output_chars": 1_000},
    )

    async def answer() -> None:
        await asyncio.sleep(0.02)
        ledger.decide("ap1", "allow")

    task = asyncio.create_task(answer())
    outcome = await runner.run(
        call("worker_run_task", {"task": "read the log"}),
        approval_id="ap1",
        turn_id="turn-1",
        publish=publish_into(events),
    )
    await task
    assert len(hub.calls) == 1
    assert outcome.content == "x" * 1_000
    assert "truncated" not in outcome.content
