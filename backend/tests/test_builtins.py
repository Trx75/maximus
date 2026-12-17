"""A built-in tool goes through the same gate as a server's, and signs its own name.

Two properties are worth pinning down, and both are about the temptation to shortcut.

The first is that "the code is ours" must not become a second, unchecked path. A built-in is
resolved by name, validated against a schema, classified, decided by the policy table and
approved before its handler runs — the same five checks, in the same order, as a browser
call. These tests assert the refusals reach neither the store nor the hub.

The second is provenance. Everything the model stores is marked as its own inference, and a
note that contradicts something the user said outright is overruled and *says so* in the tool
result, rather than being reported as a successful memory that will never be recalled.
"""

from __future__ import annotations

import asyncio
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal

import pytest

from maximus.__main__ import _build_tools
from maximus.agent.builtins import documents_search_tool, documents_status_tool, memory_tool
from maximus.agent.tools import ToolRunner
from maximus.config import AppConfig
from maximus.events import Payload
from maximus.llm.types import ToolCall
from maximus.mcp.client import McpHub, ToolResult
from maximus.mcp.discovery import DiscoveryReport, ServerSpec
from maximus.mcp.registry import ToolRegistry
from maximus.permissions.approvals import ApprovalLedger
from maximus.permissions.policy import Policy
from maximus.rag.search import MAX_LIMIT, MAX_QUERY_CHARS
from maximus.store.db import connect, migrate
from maximus.store.memory import MemoryStore

MEMORY_TOOL = "maximus_memory_remember"


@pytest.fixture
def memory(tmp_path: Path) -> Iterator[MemoryStore]:
    conn = connect(tmp_path / "maximus.db")
    migrate(conn)
    yield MemoryStore(conn)
    conn.close()


class SilentHub(McpHub):
    """No MCP server is involved here. A call reaching this is the bug being tested for."""

    def __init__(self) -> None:
        super().__init__([])
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def call(self, server: str, remote_name: str, arguments: dict[str, Any]) -> ToolResult:
        self.calls.append((server, remote_name, arguments))
        return ToolResult(text="an MCP server was called; it should not have been", is_error=True)


def build(
    memory: MemoryStore,
    *,
    policy: Policy | None = None,
    wire_handler: bool = True,
) -> tuple[ToolRunner, SilentHub, ApprovalLedger, list[tuple[str, Payload]]]:
    registry = ToolRegistry()
    spec, handler = memory_tool(memory)
    assert registry.register_local([spec]) == (), "the built-in's own schema must compile"
    hub = SilentHub()
    ledger = ApprovalLedger()
    events: list[tuple[str, Payload]] = []
    runner = ToolRunner(
        registry,
        hub,
        policy or Policy(),
        ledger,
        approval_timeout_s=5.0,
        local_tools={spec.name: handler} if wire_handler else {},
    )
    return runner, hub, ledger, events


def publish_into(events: list[tuple[str, Payload]]):
    def publish(event_type: str, payload: Payload) -> None:
        events.append((event_type, payload))

    return publish


def call(arguments: dict[str, Any]) -> ToolCall:
    return ToolCall(id="call-1", name=MEMORY_TOOL, arguments=arguments)


async def answer(ledger: ApprovalLedger, decision: Literal["allow", "deny"]) -> None:
    """Say "yes" or "no" a moment after the card opens, the way a person does."""
    await asyncio.sleep(0.02)
    ledger.decide("ap1", decision)


# ------------------------------------------------------------------------ the offer


def test_the_built_in_is_offered_by_name_with_an_effect(memory):
    """The model sees a qualified name and the panel sees an effect, exactly as for a server."""
    spec, _ = memory_tool(memory)
    assert spec.name == MEMORY_TOOL and spec.effect == "reversible-write"
    assert spec.confirm_first is True
    assert "later conversations" in spec.confirm_reason


def test_writing_to_memory_asks_first_even_though_it_is_reversible(memory):
    """The tier table would allow it. This tool outlives the turn, so a person decides.

    A note stored today shapes answers next month, which makes it the one capability in this
    build whose effect is not undone by pressing back — and the one a hostile page has an
    incentive to get written.
    """
    _, _, _, _ = build(memory)
    registry = ToolRegistry()
    spec, _ = memory_tool(memory)
    registry.register_local([spec])
    decision, reason = Policy().decide(spec)
    assert decision == "confirm"
    assert "lasting note" in reason


def test_a_built_in_survives_a_server_re_advertising_its_tools(memory):
    """A browser restart replaces the browser's list, and nothing else.

    Filed under a fake server entry, a built-in would be collateral damage in
    ``replace_server``/``remove_server`` — a tool that vanishes mid-session with no reason
    attached, which is the failure mode ADR-022 exists to make impossible.
    """
    registry = ToolRegistry()
    spec, _ = memory_tool(memory)
    registry.register_local([spec])
    registry.replace_server("playwright", [{"name": "browser_navigate", "inputSchema": {}}])
    registry.remove_server("playwright")
    assert registry.resolve(MEMORY_TOOL) is not None
    assert [s.name for s in registry.tools()] == [MEMORY_TOOL]


# ------------------------------------------------------------------- the five checks


async def test_arguments_are_rejected_before_the_store_is_touched(memory):
    runner, hub, _, events = build(memory)
    for bad in ({}, {"value": 42}, {"value": "x", "nope": 1}, {"value": "y" * 401}):
        outcome = await runner.run(call(bad), approval_id="ap1", publish=publish_into(events))
        assert outcome.ok is False and outcome.error == "invalid_arguments", bad
    assert hub.calls == []
    assert memory.counts().get("status:active", 0) == 0
    assert [name for name, _ in events] == ["tool.started", "tool.finished"] * 4


async def test_an_unwired_built_in_says_so_instead_of_inventing_a_result(memory):
    """Advertised by the registry, no handler behind it: a bug in this build, reported as one.

    Approved first, because the missing handler is a fault in this process and the gate is
    supposed to have done its job before the fault is reached.
    """
    runner, hub, ledger, events = build(memory, wire_handler=False)
    task = asyncio.create_task(answer(ledger, "allow"))
    outcome = await runner.run(
        call({"value": "Prefers terse answers"}), approval_id="ap1", publish=publish_into(events)
    )
    await task
    assert hub.calls == []
    assert outcome.ok is False and outcome.error == "handler_not_wired"
    assert "cannot run it" in outcome.content


async def test_a_denied_memory_call_stores_nothing(memory):
    runner, hub, ledger, events = build(memory)
    task = asyncio.create_task(answer(ledger, "deny"))
    outcome = await runner.run(
        call({"value": "Prefers terse answers"}), approval_id="ap1", publish=publish_into(events)
    )
    await task
    assert hub.calls == []
    assert outcome.error == "not_approved" and outcome.approval == "denied"
    assert memory.counts().get("status:active", 0) == 0
    assert not any(name == "memory.state" for name, _ in events)


# ------------------------------------------------------------------- what gets stored


async def test_a_model_note_is_kept_as_the_models_inference(memory):
    """The provenance column is the whole design; a model may not fill it in as "user"."""
    runner, _, ledger, events = build(memory)
    task = asyncio.create_task(answer(ledger, "allow"))
    outcome = await runner.run(
        call({"value": "Probably works late", "kind": "fact", "confidence": 0.4}),
        approval_id="ap1",
        publish=publish_into(events),
    )
    await task
    assert outcome.ok is True
    fact = memory.list_facts()[0]
    assert (fact.origin, fact.kind, fact.confidence) == ("model", "fact", 0.4)
    assert "your inference" in outcome.content
    surfaces = [payload for name, payload in events if name == "memory.state"]
    assert len(surfaces) == 1 and len(surfaces[0].facts) == 1  # type: ignore[attr-defined]


async def test_a_note_that_contradicts_the_user_is_overruled_and_says_so(memory):
    """The user's own words outrank a newer guess, whichever of them arrived first.

    The tool result is the interesting part: "remembered" would be a false report about a row
    that is stored, kept for the record, and never going to be recalled.
    """
    memory.remember(
        value="Lives in Rotterdam",
        origin="user",
        subject="user",
        predicate="lives_in",
    )
    runner, _, ledger, _ = build(memory)
    task = __import__("asyncio").create_task(answer(ledger, "allow"))
    outcome = await runner.run(
        call({"value": "Lives in Amsterdam", "subject": "user", "predicate": "lives_in"}),
        approval_id="ap1",
        publish=publish_into([]),
    )
    await task
    assert outcome.ok is True
    assert "contradicts something the user said" in outcome.content
    held = {
        fact.value: fact.status
        for fact in memory.list_facts(
            statuses=("active", "contradicted", "superseded"), limit=20
        )
    }
    assert held == {"Lives in Rotterdam": "active", "Lives in Amsterdam": "superseded"}
    assert [m.fact.value for m in memory.related("where do I live")] == ["Lives in Rotterdam"]


async def test_the_store_refusing_is_reported_and_not_raised(memory, tmp_path: Path):
    """A database that fails mid-write is a tool result, not a crashed turn."""

    class Broken(MemoryStore):
        def remember(self, **kwargs: Any) -> Any:
            raise sqlite3.OperationalError("disk full")

    runner, hub, ledger, _ = build(Broken(memory))
    task = __import__("asyncio").create_task(answer(ledger, "allow"))
    outcome = await runner.run(
        call({"value": "Prefers terse answers"}), approval_id="ap1", publish=publish_into([])
    )
    await task
    assert hub.calls == []
    assert outcome.ok is False and outcome.error == "tool_error"
    assert "disk full" in outcome.content
    assert (tmp_path / "maximus.db").exists()


# ----------------------------------------------------------------------- the entry point


def test_a_built_in_tool_survives_mcp_being_switched_off(memory):
    """Disabling the browser is a decision about the browser.

    The stack used to be ``None`` whenever no MCP server resolved, which would have taken the
    tools this process implements itself along with them — a capability quietly removed by an
    unrelated setting.
    """
    config = AppConfig()
    config = config.model_copy(update={"mcp": config.mcp.model_copy(update={"enabled": False})})
    stack, problems = _build_tools(config, DiscoveryReport(), memory)
    assert problems == ()
    assert stack is not None
    assert [spec.name for spec in stack.registry.tools()] == [MEMORY_TOOL]
    assert stack.hub.statuses() == (), "no server may be started by a setting that disabled them"


def test_no_stack_at_all_when_there_is_nothing_to_offer(memory):
    """No servers and no built-ins (no store) is the one case that really means no tools."""
    stack, problems = _build_tools(AppConfig(), DiscoveryReport(), None)
    assert stack is None and problems == ()


def test_the_stack_the_entry_point_builds_hands_its_grants_to_the_journal(memory):
    """ADR-194: the wiring itself, which no other tier can see.

    The sink's behaviour is pinned in ``test_permissions.py`` and the store's read in
    ``test_security_journal.py``; neither notices if ``_build_tools`` stops handing the
    journal to the ledger, and the security panel then stays an empty list forever with
    every tier green. This pin is the one that goes red on that dropped line.
    """
    events: list[tuple[str, str, str]] = []

    def record(event: str, tool: str, effect: str) -> None:
        events.append((event, tool, effect))

    config = AppConfig()
    config = config.model_copy(update={"mcp": config.mcp.model_copy(update={"enabled": False})})
    stack, _ = _build_tools(config, DiscoveryReport(), memory, grant_journal=record)
    assert stack is not None
    stack.approvals.grant("maximus_memory_remember", "reversible-write")
    assert events == [("granted", "maximus_memory_remember", "reversible-write")]


def test_a_stack_built_without_a_journal_still_grants(memory):
    """No sink wired is not a failure: the ledger stays bare and the grant still works.

    This is the no-persistence path — a process whose database would not open has no
    journal to hand, and the permission layer must not care.
    """
    config = AppConfig()
    config = config.model_copy(update={"mcp": config.mcp.model_copy(update={"enabled": False})})
    stack, _ = _build_tools(config, DiscoveryReport(), memory)
    assert stack is not None
    stack.approvals.grant("maximus_memory_remember", "reversible-write")
    assert stack.approvals.is_granted("maximus_memory_remember")


def test_remember_tool_false_drops_the_tool_and_keeps_the_memory(memory):
    """The capability question is separate from the storage question.

    A server spec is supplied so the stack exists at all — otherwise "no tools offered" would
    be true for the wrong reason. The stack is never started, so nothing is launched.
    """
    config = AppConfig()
    config = config.model_copy(
        update={"memory": config.memory.model_copy(update={"remember_tool": False})}
    )
    report = DiscoveryReport(servers=(ServerSpec(name="playwright", command="npx"),))
    stack, _ = _build_tools(config, report, memory)
    assert stack is not None
    assert [spec.name for spec in stack.registry.tools()] == []
    assert memory.remember(value="Prefers terse answers", origin="user") is not None


# ------------------------------------------------------ the documents pair (ADR-163)

DOCUMENTS_SEARCH = "maximus_documents_search"
DOCUMENTS_STATUS = "maximus_documents_status"


class FakeDocumentsService:
    """The panel's one owner, at the depth this file works at: sentences in, no state.

    The search mechanism and its refusal sentences are pinned in ``tests/test_rag_search.py``,
    the status composition in ``tests/test_rag_service.py``. What lives here is what this file
    has always owned: what is offered, at what tier, and how a sentence becomes a tool result.
    """

    def __init__(
        self,
        *,
        text: str = "2 passages from maximus_documents, best first.",
        failed: bool = False,
    ) -> None:
        self.text = text
        self.failed = failed
        self.searches: list[tuple[str, int]] = []
        self.status_calls = 0

    async def model_search(self, query: str, limit: int = 5) -> tuple[str, bool]:
        self.searches.append((query, limit))
        return self.text, self.failed

    async def model_status(self) -> tuple[str, bool]:
        self.status_calls += 1
        return (
            "retrieval posture: Qdrant 1.20.0 answers at 127.0.0.1:6533, "
            "but it has no collection named 'maximus_documents'",
            False,
        )


def rag_on() -> AppConfig:
    config = AppConfig()
    return config.model_copy(
        update={"rag": config.rag.model_copy(update={"enabled": True})}
    )


def rag_off() -> AppConfig:
    """The off side, written EXPLICITLY. Since ADR-198 `AppConfig()` is the ON side, so a test
    of the off door has to say so — an implicit default is not a control (ADR-197's fixture law)."""
    config = AppConfig()
    return config.model_copy(
        update={"rag": config.rag.model_copy(update={"enabled": False})}
    )


def documents_build(
    service: FakeDocumentsService, *, policy: Policy | None = None
) -> tuple[ToolRunner, SilentHub, ApprovalLedger, list[tuple[str, Payload]]]:
    registry = ToolRegistry()
    pairs = [documents_search_tool(service), documents_status_tool(service)]  # type: ignore[arg-type]
    assert registry.register_local([spec for spec, _ in pairs]) == (), "both schemas must compile"
    hub = SilentHub()
    ledger = ApprovalLedger()
    events: list[tuple[str, Payload]] = []
    runner = ToolRunner(
        registry,
        hub,
        policy or Policy(),
        ledger,
        approval_timeout_s=5.0,
        local_tools={spec.name: handler for spec, handler in pairs},
    )
    return runner, hub, ledger, events


def doc_call(name: str, arguments: dict[str, Any]) -> ToolCall:
    return ToolCall(id="call-1", name=name, arguments=arguments)


def test_the_documents_pair_is_offered_only_behind_the_retrieval_switch(memory):
    """Acceptance (2): behind the switch, neither door exists. The switch itself now SHIPS on
    (ADR-198), so the off half of this claim is a written state, not the default one — and it
    still means NEITHER.

    The gate is the built-in's own off-switch idiom (``remember_tool`` works exactly this way
    above), not a json row: a running process cannot widen its own door (ADR-108), so the
    model's way into the person's documents opens only at a launch where the person threw the
    switch and the process restarted to honour it.
    """
    service = FakeDocumentsService()
    stack, _ = _build_tools(
        rag_off(),
        DiscoveryReport(),
        memory,
        documents=service,  # type: ignore[arg-type]
    )
    assert stack is not None
    offered = [s.name for s in stack.registry.tools()]
    assert offered == [MEMORY_TOOL], "switch off must mean NEITHER"

    stack_on, problems = _build_tools(
        rag_on(),
        DiscoveryReport(),
        memory,
        documents=service,  # type: ignore[arg-type]
    )
    assert problems == ()
    assert stack_on is not None
    names = {s.name for s in stack_on.registry.tools()}
    assert names == {MEMORY_TOOL, DOCUMENTS_SEARCH, DOCUMENTS_STATUS}, (
        "exactly these two — a third documents tool reddens HERE (acceptance 3)"
    )


def test_nothing_on_the_model_side_can_add_remove_or_index(memory):
    """Acceptance (9), the 157 stance, asserted as ABSENCE.

    The verbs that change the index belong to the panel; a model that could see
    ``documents_index`` would make every classification in this file lie.
    """
    stack, _ = _build_tools(
        rag_on(),
        DiscoveryReport(),
        memory,
        documents=FakeDocumentsService(),  # type: ignore[arg-type]
    )
    assert stack is not None
    remotes = {s.remote_name for s in stack.registry.tools()}
    assert remotes == {"memory_remember", "documents_search", "documents_status"}
    for verb in ("index", "add_source", "remove_source", "stop"):
        assert f"documents_{verb}" not in remotes, verb
    for spec in stack.registry.tools():
        if spec.remote_name.startswith("documents_"):
            assert spec.effect == "read-only" and spec.server == "maximus", spec.remote_name


async def test_read_only_documents_calls_ask_nobody_and_are_logged(memory):
    """The tier's default for ``read-only`` is ``allow``, and this row adds no ``confirm_first``.

    "Visible, classified, logged" (ADR-160's law) is not a card: it is the started/finished
    pair on every call, the effect on the outcome, and an approval ledger nobody opened.
    """
    service = FakeDocumentsService()
    runner, hub, _ledger, events = documents_build(service)
    outcome = await runner.run(
        doc_call(DOCUMENTS_SEARCH, {"query": "montant de l'imposition 2025"}),
        approval_id="ap1",
        publish=publish_into(events),
    )
    assert outcome.ok and outcome.error is None
    assert outcome.approval is None, "allow means no card AND no session grant to remember"
    assert service.searches == [("montant de l'imposition 2025", 5)]
    assert outcome.content == service.text
    assert outcome.effect == "read-only"
    assert [name for name, _ in events] == ["tool.started", "tool.finished"]
    assert hub.calls == [], "a built-in never routes through the MCP transport"


async def test_a_layer_refusal_arrives_marked_as_an_error_to_the_model(memory):
    """The ``(text, failed)`` shape: the layer's sentence travels, and the runner says whose
    error it is — the tool's, not this build's (``agent/tools.py:784-788``)."""
    service = FakeDocumentsService(
        text=(
            "the retrieval database says: nothing is listening at 127.0.0.1:6533 - "
            "is the container running? Nothing was searched."
        ),
        failed=True,
    )
    runner, _, _, _ = documents_build(service)
    outcome = await runner.run(
        doc_call(DOCUMENTS_SEARCH, {"query": "x"}), approval_id="ap1", publish=lambda *_a: None
    )
    assert outcome.ok is False and outcome.error == "tool_error"
    assert outcome.content.startswith("the tool reported an error:\n")
    assert "is the container running?" in outcome.content


async def test_a_bad_call_never_wakes_the_service(memory):
    """Gate order: the schema runs before the handler (the memory file's precedent)."""
    service = FakeDocumentsService()
    runner, _, _, events = documents_build(service)
    bad_calls: tuple[dict[str, Any], ...] = (
        {},
        {"query": ""},
        {"query": "x" * (MAX_QUERY_CHARS + 1)},
        {"query": "ok", "limit": 0},
        {"query": "ok", "limit": MAX_LIMIT + 1},
    )
    for bad in bad_calls:
        outcome = await runner.run(
            doc_call(DOCUMENTS_SEARCH, bad), approval_id="ap1", publish=publish_into(events)
        )
        assert outcome.error == "invalid_arguments", bad
    assert service.searches == []


async def test_the_status_needs_no_arguments(memory):
    service = FakeDocumentsService()
    runner, _, _, _ = documents_build(service)
    outcome = await runner.run(
        doc_call(DOCUMENTS_STATUS, {}), approval_id="ap1", publish=lambda *_a: None
    )
    assert outcome.ok and service.status_calls == 1
    assert "retrieval posture:" in outcome.content


def test_a_person_can_force_a_card_or_a_refusal_on_either_tool(memory):
    """Acceptance (4), the escalation half: policy may raise, never widen, and these tools
    trust the table rather than overriding it — the shell block's stance, inverted for a
    tool the table defaults to *allow*."""
    search_spec, _ = documents_search_tool(FakeDocumentsService())  # type: ignore[arg-type]
    status_spec, _ = documents_status_tool(FakeDocumentsService())  # type: ignore[arg-type]
    decision, _ = Policy().decide(search_spec)
    assert decision == "allow"
    decision, _ = Policy(confirm=(DOCUMENTS_SEARCH,)).decide(search_spec)
    assert decision == "confirm"
    decision, _ = Policy(deny=(DOCUMENTS_STATUS,)).decide(status_spec)
    assert decision == "deny"


def test_the_two_specs_reach_the_provider_with_the_pinned_numbers(memory):
    """The payload shape is the registry's (name, description ≤1 024, parameters) — and the
    schema's numbers are ONE spelling: the layer's own constants, not literals here."""
    registry = ToolRegistry()
    pairs = [
        documents_search_tool(FakeDocumentsService()),  # type: ignore[arg-type]
        documents_status_tool(FakeDocumentsService()),  # type: ignore[arg-type]
    ]
    accepted = registry.register_local([spec for spec, _ in pairs])
    assert accepted == (), "the schemas must compile at registration, as the memory file pins"
    by_name = {t["function"]["name"]: t for t in registry.openai_tools()}
    search = by_name[DOCUMENTS_SEARCH]["function"]
    assert len(search["description"]) <= 1_024
    query = search["parameters"]["properties"]["query"]
    assert query["maxLength"] == MAX_QUERY_CHARS and query["minLength"] == 1
    limit = search["parameters"]["properties"]["limit"]
    assert limit["maximum"] == MAX_LIMIT and limit["minimum"] == 1
    assert search["parameters"]["required"] == ["query"]
    assert search["parameters"]["additionalProperties"] is False
    status = by_name[DOCUMENTS_STATUS]["function"]
    assert status["parameters"] == {
        "type": "object",
        "properties": {},
        "additionalProperties": False,
    }
