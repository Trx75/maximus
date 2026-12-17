"""The gate: five checks in a fixed order, and a refusal that arrives as a tool result.

What is under test is the *order* as much as the outcome. A call must be resolved before
its arguments are checked, checked before the subprocess is told to act, and the policy
must speak before anything runs — because for a browser, "the server rejected it" arrives
after the click.

The other property is that a refusal is a *result*. A permission system that raises turns
into a generic error, the model loses the reason, and the user gets a shrug. Every test
here that ends in a refusal also asserts that the hub was never touched.
"""

from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from typing import Any

import pytest

from maximus.agent.runtime import REPEAT_LIMIT
from maximus.agent.tools import (
    ToolOutcome,
    ToolRunner,
    as_assistant_tool_calls,
    as_tool_images,
    as_tool_message,
)
from maximus.browser.scratch import BrowserScratch
from maximus.config import McpConfig
from maximus.events import Payload, ToolFinished
from maximus.llm.types import ToolCall
from maximus.mcp.client import (
    MAX_RESULT_IMAGE_TOTAL_BYTES,
    MAX_RESULT_IMAGE_WIRE_BYTES,
    MAX_RESULT_IMAGES,
    McpHub,
    ResultImage,
    ToolResult,
)
from maximus.mcp.registry import ToolRegistry
from maximus.permissions.approvals import ApprovalLedger
from maximus.permissions.policy import Policy

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"url": {"type": "string"}, "level": {"type": "string"}},
    "required": ["url"],
    "additionalProperties": False,
}

#: Schemas for the tools these tests call. ``browser_handle_dialog``'s is measured — the
#: probe capture records ``required=['accept'] props=['accept','promptText']`` — and the
#: rest are fixtures written in the same shape, because the capture records full schemas
#: for only the first six tools. They are strict on purpose: a test that reaches the
#: transport has to have passed a real validation, not a permissive one.
SCHEMAS: dict[str, dict[str, Any]] = {
    "browser_handle_dialog": {
        "type": "object",
        "properties": {"accept": {"type": "boolean"}, "promptText": {"type": "string"}},
        "required": ["accept"],
        "additionalProperties": False,
    },
    "browser_type": {
        "type": "object",
        "properties": {
            "element": {"type": "string"},
            "ref": {"type": "string"},
            "text": {"type": "string"},
            "submit": {"type": "boolean"},
        },
        "required": ["text"],
        "additionalProperties": False,
    },
    "browser_file_upload": {
        "type": "object",
        "properties": {"paths": {"type": "array", "items": {"type": "string"}}},
        "required": ["paths"],
        "additionalProperties": False,
    },
}


def advertised(name: str, schema: dict[str, Any] | None = None) -> dict[str, Any]:
    return {
        "name": name,
        "description": f"the {name} tool",
        "inputSchema": schema or SCHEMAS.get(name, SCHEMA),
    }


class FakeHub(McpHub):
    """Records what reached the transport. Subclassed, because the runner takes a ``McpHub``."""

    def __init__(self, result: ToolResult | None = None) -> None:
        super().__init__([])
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.result = result or ToolResult(
            text="### Page\n- Page URL: https://x.invalid", is_error=False
        )

    async def call(self, server: str, remote_name: str, arguments: dict[str, Any]) -> ToolResult:
        self.calls.append((server, remote_name, arguments))
        return self.result


class BlockingHub(FakeHub):
    """Reaches the server and then never comes back, so a Stop lands while the call is in flight.

    The event is set from inside :meth:`call`, which is the only way a test can tell that the
    transport has been crossed — and the second event is never set on purpose, because the point of
    the test is the cancel that arrives while the first await is still parked.
    """

    def __init__(self) -> None:
        super().__init__()
        self.entered = asyncio.Event()
        self._never_returns = asyncio.Event()

    async def call(self, server: str, remote_name: str, arguments: dict[str, Any]) -> ToolResult:
        self.calls.append((server, remote_name, arguments))
        self.entered.set()
        await self._never_returns.wait()
        raise AssertionError("the transport returned a call that was cancelled")


class FaultingHub(FakeHub):
    """A transport call that *raises* — the fault the wrapping does not cover.

    A real hub turns its own transport failures into an error result (ADR-060), which is why this
    shape looks artificial against the real class and is not artificial against the runner: any
    unexpected exception out of a handler — an ``OSError``, a built-in with a bug — arrives here
    in exactly this form.
    """

    async def call(self, server: str, remote_name: str, arguments: dict[str, Any]) -> ToolResult:
        self.calls.append((server, remote_name, arguments))
        raise RuntimeError("the browser daemon vanished mid-call")


def build(
    *,
    tools: list[dict[str, Any]],
    policy: Policy | None = None,
    result: ToolResult | None = None,
    approval_timeout_s: float = 5.0,
    max_result_chars: int = 12_000,
    register: tuple[str, ...] = (),
    disabled_tools: dict[str, list[str]] | None = None,
    headed: bool = False,
    head_allowed: tuple[str, ...] = (),
    hub: FakeHub | None = None,
    browser_scratch: BrowserScratch | None = None,
) -> tuple[ToolRunner, FakeHub, ApprovalLedger, list[tuple[str, Payload]]]:
    registry = ToolRegistry(
        register=register,
        disabled_tools=disabled_tools,
        headed=headed,
        head_allowed=head_allowed,
    )
    registry.replace_server("playwright", tools)
    hub = hub or FakeHub(result)
    ledger = ApprovalLedger()
    events: list[tuple[str, Payload]] = []
    runner = ToolRunner(
        registry,
        hub,
        policy or Policy(),
        ledger,
        approval_timeout_s=approval_timeout_s,
        max_result_chars=max_result_chars,
        browser_scratch=browser_scratch,
    )
    return runner, hub, ledger, events


def publish_into(events: list[tuple[str, Payload]]):
    def publish(event_type: str, payload: Payload) -> None:
        events.append((event_type, payload))

    return publish


def call(name: str, arguments: dict[str, Any]) -> ToolCall:
    return ToolCall(id="call-1", name=name, arguments=arguments)


# ------------------------------------------------------------------ the five checks


async def test_a_tool_the_registry_never_offered_does_not_exist():
    """Whatever the model wrote. The refusal names what is actually available."""
    runner, hub, _, events = build(tools=[advertised("browser_navigate")])
    outcome = await runner.run(
        call("playwright_browser_launch_chrome", {"url": "https://x.invalid"}),
        approval_id="ap1",
        publish=publish_into(events),
    )
    assert hub.calls == []
    assert outcome.ok is False and outcome.error == "unknown_tool"
    assert "playwright_browser_navigate" in outcome.content
    assert "Do not invent tool names" in outcome.content
    assert [e[0] for e in events] == ["tool.started", "tool.finished"]
    assert events[0][1].model_dump()["effect"] == "unclassified"
    assert events[1][1].model_dump()["ok"] is False


async def test_a_tool_the_person_switched_off_answers_why_and_never_reaches_the_server():
    """A different refusal from "that tool does not exist", because the answer is different.

    "Unknown tool" invites the model to try another spelling of the same thing; a person's veto
    has to be stated as a fact about this conversation, with no second attempt implied. The row
    the panel draws is what carries the effect here — the tool is not on the offer, so the runner
    would otherwise have had nothing to report about it.
    """
    runner, hub, _, events = build(
        tools=[advertised("browser_snapshot")],
        disabled_tools={"playwright": ["browser_snapshot"]},
    )
    outcome = await runner.run(
        call("playwright_browser_snapshot", {}),
        approval_id="ap1",
        publish=publish_into(events),
    )
    assert hub.calls == [], "a veto is applied before the transport, not after it"
    assert outcome.ok is False and outcome.error == "tool_disabled"
    assert outcome.effect == "read-only", "the effect the server's tool really has"
    assert "switched it off in the tool panel" in outcome.content
    assert "Do not call it again" in outcome.content
    assert [e[0] for e in events] == ["tool.started", "tool.finished"]
    assert events[1][1].model_dump()["error"] == "tool_disabled"


async def test_a_server_not_allowed_while_the_person_watches_answers_which_switch_said_so():
    """The head gate's refusal, from the runner's side (ADR-092).

    A third refusal, beside "unknown tool" and "the person switched it off": the tool exists, its
    server is connected, and the chip is on ``head`` while that row's grant is off. The sentence
    has to name the chip and the switch, because those are the two controls the person can move —
    and it must not read like a typo, which is the failure ADR-068 already fixed one switch over.
    """
    runner, hub, _, events = build(tools=[advertised("browser_snapshot")], headed=True)
    outcome = await runner.run(
        call("playwright_browser_snapshot", {}),
        approval_id="ap1",
        publish=publish_into(events),
    )
    assert hub.calls == [], "the gate is in front of the transport, as every other gate is"
    assert outcome.ok is False and outcome.error == "head_mode"
    assert outcome.effect == "read-only", "the row keeps the effect even while the chip hides it"
    assert "not allowed while the person is watching" in outcome.content
    assert "head/headless chip" in outcome.content
    assert "Do not call it again" in outcome.content
    assert [e[0] for e in events] == ["tool.started", "tool.finished"]
    assert events[1][1].model_dump()["error"] == "head_mode"


async def test_arguments_are_checked_before_the_server_is_told_to_act():
    """For a browser, a schema error found after the fact is a click that already happened."""
    runner, hub, _, events = build(tools=[advertised("browser_navigate")])
    for bad in ({}, {"level": "info"}, {"url": 42}, {"url": "https://x.invalid", "extra": 1}):
        outcome = await runner.run(
            call("playwright_browser_navigate", bad),
            approval_id="ap1",
            publish=publish_into(events),
        )
        assert outcome.ok is False and outcome.error == "invalid_arguments", bad
    assert hub.calls == [], "nothing may reach the transport on a rejected call"


async def test_a_code_execution_tool_is_refused_even_when_it_was_registered():
    """Registering it offers it; the policy still says no until the user names it."""
    runner, hub, _, events = build(
        tools=[advertised("browser_evaluate", {"type": "object"})],
        register=("browser_evaluate",),
    )
    outcome = await runner.run(
        call("playwright_browser_evaluate", {"function": "() => 1"}),
        approval_id="ap1",
        publish=publish_into(events),
    )
    assert hub.calls == []
    assert outcome.error == "refused_by_policy" and outcome.approval == "denied"
    assert "explicit opt-in" in outcome.content

    allowed, hub2, _, _ = build(
        tools=[advertised("browser_evaluate", {"type": "object"})],
        policy=Policy(allow=("playwright_browser_evaluate",)),
        register=("browser_evaluate",),
    )
    ok = await allowed.run(
        call("playwright_browser_evaluate", {"function": "() => 1"}),
        approval_id="ap1",
        publish=lambda *_: None,
    )
    assert ok.ok is True
    assert hub2.calls == [("playwright", "browser_evaluate", {"function": "() => 1"})]


async def test_a_destructive_call_waits_for_a_person_and_runs_only_after_they_say_yes():
    runner, hub, ledger, events = build(tools=[advertised("browser_handle_dialog")])

    async def answer() -> None:
        await asyncio.sleep(0.02)
        assert ledger.decide("ap1", "allow") is True

    task = asyncio.create_task(answer())
    outcome = await runner.run(
        call("playwright_browser_handle_dialog", {"accept": True}),
        approval_id="ap1",
        publish=publish_into(events),
    )
    await task

    assert hub.calls == [("playwright", "browser_handle_dialog", {"accept": True})]
    assert outcome.ok is True and outcome.approval == "allowed"
    assert [e[0] for e in events] == [
        "tool.started",
        "approval.requested",
        "approval.decided",
        "tool.finished",
    ]
    requested = events[1][1].model_dump()
    assert requested["approval_id"] == "ap1"
    assert requested["effect"] == "destructive"
    assert requested["expires_in_s"] == 5.0
    assert events[2][1].model_dump()["decision"] == "allow"


async def test_a_cancelled_approval_wait_still_closes_the_activity_row():
    """``tool.finished`` follows every ``tool.started``, including a call that never ran.

    Pressing Stop while a destructive-call card is open cancels the wait for the answer. The runner
    does publish the ``approval.decided`` that takes the card off screen — and then used to stop
    publishing, leaving the activity row holding a ``tool.started`` with nothing after it. That is
    the silence this rule exists to prevent, and it is what a person sees after their own Stop
    button on a call that had not run yet.
    """
    runner, hub, _ledger, events = build(tools=[advertised("browser_handle_dialog")])
    task = asyncio.create_task(
        runner.run(
            call("playwright_browser_handle_dialog", {"accept": True}),
            approval_id="ap1",
            publish=publish_into(events),
        )
    )
    for _ in range(200):
        if any(kind == "approval.requested" for kind, _payload in events):
            break
        await asyncio.sleep(0.01)
    assert any(kind == "approval.requested" for kind, _payload in events), "no card was ever asked"

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert [kind for kind, _payload in events] == [
        "tool.started",
        "approval.requested",
        "approval.decided",
        "tool.finished",
    ]
    finished = next(payload for kind, payload in events if kind == "tool.finished").model_dump()
    assert finished["ok"] is False
    assert "cancelled" in (finished["error"] or "")
    assert hub.calls == [], "a cancelled call never reached the server"


async def test_a_call_cut_after_it_crossed_the_sockets_says_the_effect_is_unknown():
    """Stop pressed while the tool is already out the door must not report "it never ran".

    The two cancellations look identical from the runner's outside and mean opposite things. A call
    cancelled in its approval wait is a call this process knows did nothing; a call cancelled inside
    the transport's await has already asked another program to act, and that program does not stop
    because we stopped waiting for its answer. A person who pressed Stop on a ``shell_run`` mid-call
    is about to decide whether to run the command again, and "the turn was cancelled before the call
    ran" is the sentence that gets the file written twice.

    The second half is the journal. The activity row is only what is on screen; the store row is
    what a restart and the dream sweep read afterwards, and a turn that clicked a button and was
    stopped mid-click has to keep the click.
    """
    hub = BlockingHub()
    runner, _hub, _ledger, events = build(tools=[advertised("browser_navigate")], hub=hub)
    filed: list[ToolOutcome] = []
    task = asyncio.create_task(
        runner.run(
            call("playwright_browser_navigate", {"url": "https://x.invalid"}),
            approval_id="ap1",
            publish=publish_into(events),
            on_cancelled=filed.append,
        )
    )
    for _ in range(200):
        if hub.entered.is_set():
            break
        await asyncio.sleep(0.01)
    assert hub.entered.is_set(), "the call never reached the transport"

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert [kind for kind, _payload in events] == ["tool.started", "tool.finished"]
    finished = next(payload for kind, payload in events if kind == "tool.finished").model_dump()
    assert finished["ok"] is False
    assert "before the call ran" not in (finished["error"] or "")
    assert "may already have taken effect" in (finished["error"] or "")
    assert len(filed) == 1, "the turn was never told to keep the call"
    assert filed[0].ok is False and filed[0].call.name == "playwright_browser_navigate"
    assert "may already have taken effect" in (filed[0].error or "")


async def test_a_handler_that_raises_settles_the_call_instead_of_ending_the_turn():
    """A fault is a sentence the model can be told, not a reason to lose the accounting.

    A raising handler was neither a refusal nor a cancellation, and until 2026-11-05 it was also
    not a settled call: the exception ran out of the runner, the runtime closed the *turn* as an
    unexpected backend error, the activity row kept its ``tool.started`` with nothing after it —
    the exact silence every other path in that method exists to prevent — and a call that may
    already have taken effect reached neither the journal nor the tool loop for the model to
    answer about. This is the started-then-finished rule, applied to the one exit that had it not.
    """
    runner, hub, _, events = build(tools=[advertised("browser_navigate")], hub=FaultingHub())
    outcome = await runner.run(
        call("playwright_browser_navigate", {"url": "https://x.invalid"}),
        approval_id="ap1",
        publish=publish_into(events),
    )
    assert hub.calls != [], "the fault rose after the call left this process, which is the point"
    assert outcome.ok is False
    assert "the tool faulted: RuntimeError: the browser daemon vanished mid-call" in outcome.content
    assert outcome.error == outcome.content
    assert [kind for kind, _payload in events] == ["tool.started", "tool.finished"]
    finished = next(payload for kind, payload in events if kind == "tool.finished").model_dump()
    assert finished["ok"] is False and finished["error"] == outcome.error


async def test_a_destructive_call_denied_by_the_user_never_reaches_the_server():
    runner, hub, ledger, events = build(tools=[advertised("browser_handle_dialog")])

    async def answer() -> None:
        await asyncio.sleep(0.02)
        ledger.decide("ap1", "deny")

    task = asyncio.create_task(answer())
    outcome = await runner.run(
        call("playwright_browser_handle_dialog", {"accept": True}),
        approval_id="ap1",
        publish=publish_into(events),
    )
    await task
    assert hub.calls == []
    assert outcome.error == "not_approved" and outcome.approval == "denied"
    assert "Do not retry" in outcome.content
    assert events[2][1].model_dump()["decision"] == "deny"


async def test_nobody_answering_is_a_refusal_and_the_card_says_it_expired():
    """Silence is not consent, and the UI must be able to tell expiry from a denial."""
    runner, hub, _, events = build(
        tools=[advertised("browser_handle_dialog")], approval_timeout_s=0.05
    )
    outcome = await runner.run(
        call("playwright_browser_handle_dialog", {"accept": True}),
        approval_id="ap1",
        publish=publish_into(events),
    )
    assert hub.calls == []
    assert outcome.error == "not_approved" and outcome.approval == "expired"
    assert events[2][1].model_dump() == {
        "approval_id": "ap1",
        "decision": "expired",
        "resolved": False,
    }


async def test_a_call_that_sends_a_file_off_the_machine_is_confirmed_though_it_is_reversible():
    runner, hub, ledger, events = build(
        tools=[advertised("browser_file_upload", {"type": "object"})]
    )

    async def answer() -> None:
        await asyncio.sleep(0.02)
        ledger.decide("ap1", "allow")

    task = asyncio.create_task(answer())
    outcome = await runner.run(
        call("playwright_browser_file_upload", {"paths": ["a.png"]}),
        approval_id="ap1",
        publish=publish_into(events),
    )
    await task
    assert outcome.ok is True and len(hub.calls) == 1
    assert "outside this machine" in events[1][1].model_dump()["reason"]


async def test_what_the_ui_sees_is_a_summary_and_not_the_raw_arguments():
    """Every call is announced, and the announcement is bounded and credential-free.

    The schema here is a fixture with a ``password`` property on purpose: an approval card
    or an activity row that printed arguments verbatim would print the secret the user just
    asked the assistant to type into a sign-in form.
    """
    runner, hub, _, events = build(
        tools=[
            advertised(
                "browser_type",
                {
                    "type": "object",
                    "properties": {
                        "ref": {"type": "string"},
                        "text": {"type": "string"},
                        "password": {"type": "string"},
                    },
                    "required": ["text"],
                    "additionalProperties": False,
                },
            )
        ]
    )
    await runner.run(
        call(
            "playwright_browser_type",
            {"ref": "e12", "text": "the address", "password": "a secret worth keeping"},
        ),
        approval_id="ap1",
        publish=publish_into(events),
    )
    assert len(hub.calls) == 1, "the server still gets the real arguments"
    assert hub.calls[0][2]["password"] == "a secret worth keeping"
    started = events[0][1].model_dump()
    assert "ref=e12" in started["args_summary"]
    assert "a secret worth keeping" not in started["args_summary"]
    assert "not shown" in started["args_summary"]


# --------------------------------------------------------------------- results


async def test_a_long_result_is_truncated_and_says_that_it_was():
    """A page snapshot is routinely tens of kilobytes; the bound is stated, not hidden."""
    big = "x" * 5_000
    runner, hub, _, _ = build(
        tools=[advertised("browser_snapshot", {"type": "object"})],
        result=ToolResult(text=big, is_error=False),
        max_result_chars=500,
    )
    outcome = await runner.run(
        call("playwright_browser_snapshot", {}), approval_id="ap1", publish=lambda *_: None
    )
    assert outcome.ok is True
    assert outcome.content.startswith("xxx")
    assert "truncated" in outcome.content and "5000 characters" in outcome.content
    assert len(outcome.content) < 5_000
    assert len(hub.calls) == 1


async def test_a_server_reported_error_is_a_failed_result_not_a_crash():
    runner, hub, _, events = build(
        tools=[advertised("browser_navigate")],
        result=ToolResult(text="net::ERR_NAME_NOT_RESOLVED", is_error=True),
    )
    outcome = await runner.run(
        call("playwright_browser_navigate", {"url": "https://nope.invalid"}),
        approval_id="ap1",
        publish=publish_into(events),
    )
    assert len(hub.calls) == 1, "the server did run, and its answer is the answer"
    assert outcome.ok is False and outcome.error == "tool_error"
    assert "ERR_NAME_NOT_RESOLVED" in outcome.content
    assert events[1][1].model_dump()["error"] == "tool_error"


async def test_the_duration_is_measured_and_reported():
    runner, _, _, events = build(tools=[advertised("browser_navigate")])
    outcome = await runner.run(
        call("playwright_browser_navigate", {"url": "https://x.invalid"}),
        approval_id="ap1",
        publish=publish_into(events),
    )
    assert outcome.duration_ms >= 0
    assert events[1][1].model_dump()["duration_ms"] == outcome.duration_ms


# --------------------------------------------------- a file a browser call saved (ADR-138)


#: ``browser_find``'s shape, in the same strict style as the fixtures above: the argument that
#: matters here is ``filename``, and a schema without it would refuse the call before the gate.
FIND_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"text": {"type": "string"}, "filename": {"type": "string"}},
    "required": ["text"],
    "additionalProperties": False,
}

#: The whole answer a server gives when it was handed a ``filename``. ``addResult`` in
#: ``playwright-core``'s ``coreBundle.js`` (67230-67236) writes the file and returns
#: ``addFileResult``, which is this one line — measured on 2026-11-02 as the point at which the
#: model stopped having any page content at all.
LINK_ONLY = "- [Find results](page.txt)"

PRICE = "Kit cylindre piston Peugeot 103 — 74,95 €"


def saved_scratch(tmp_path: Path, *, text: str = PRICE) -> BrowserScratch:
    """A scratch directory holding what a call with ``filename: "page.txt"`` would have written."""
    scratch = BrowserScratch(tmp_path / "browser")
    scratch.root.mkdir(parents=True, exist_ok=True)
    (scratch.root / "page.txt").write_text(text, encoding="utf-8")
    return scratch


async def test_a_file_a_browser_call_saved_comes_back_with_its_text(tmp_path: Path):
    """The model is never handed a link it has no way to open.

    The measured failure: ``browser_find`` with a ``filename`` returned only the link, the model
    reached for ``windows-mcp_FileSystem mode=read`` to open its own file, the desktop-presence gate
    parked it because a person was sitting at the machine watching the browser, and the next turn
    re-planned the same navigation with no memory of the blocked step. Reading the copy back inside
    this process makes the result self-contained, so no second call is needed at all.
    """
    scratch = saved_scratch(tmp_path)
    runner, hub, _, _ = build(
        tools=[advertised("browser_find", FIND_SCHEMA)],
        result=ToolResult(text=LINK_ONLY, is_error=False),
        browser_scratch=scratch,
    )
    outcome = await runner.run(
        call("playwright_browser_find", {"text": "kit", "filename": "page.txt"}),
        approval_id="ap1",
        publish=lambda *_: None,
    )
    assert outcome.ok is True
    assert LINK_ONLY in outcome.content, "the server's own line stays where it was"
    assert PRICE in outcome.content, "and the content the link stood in for is in the result"
    assert len(hub.calls) == 1, "one call, not a call plus a read of the file it wrote"


async def test_the_file_a_call_saved_is_recorded_on_the_row(tmp_path: Path):
    """The path, not a guess at it, so ending the conversation can find the bytes again.

    ``args_summary`` is the scrubbed rendering an approval card shows; a delete that parsed it to
    work out what to unlink would be guessing at paths. This is the write side of migration 12.
    """
    scratch = saved_scratch(tmp_path)
    runner, _, _, _ = build(
        tools=[advertised("browser_find", FIND_SCHEMA)],
        result=ToolResult(text=LINK_ONLY, is_error=False),
        browser_scratch=scratch,
    )
    outcome = await runner.run(
        call("playwright_browser_find", {"text": "kit", "filename": "page.txt"}),
        approval_id="ap1",
        publish=lambda *_: None,
    )
    assert outcome.files == (str((scratch.root / "page.txt").resolve()),)


async def test_a_name_outside_the_scratch_directory_is_not_read(tmp_path: Path):
    """The root guard on the read side, not only on the delete side.

    The server itself refuses a ``filename`` outside its workspace, so a name that escapes this
    directory is one the model made up — and reading it would be this build opening a file no tool
    ever wrote.
    """
    scratch = saved_scratch(tmp_path)
    (tmp_path / "secrets.txt").write_text("not the browser's", encoding="utf-8")
    runner, _, _, _ = build(
        tools=[advertised("browser_find", FIND_SCHEMA)],
        result=ToolResult(text=LINK_ONLY, is_error=False),
        browser_scratch=scratch,
    )
    outcome = await runner.run(
        call("playwright_browser_find", {"text": "kit", "filename": "../secrets.txt"}),
        approval_id="ap1",
        publish=lambda *_: None,
    )
    assert "not the browser's" not in outcome.content
    assert outcome.files == (), "and nothing is recorded for a file this build did not read"


async def test_a_call_the_server_reported_as_failed_saves_nothing(tmp_path: Path):
    """A failed call may have left a partial file; its bytes are not an answer.

    Feeding the contents back would turn a refusal into a result, which is the rule every other
    failed call in this file keeps.
    """
    scratch = saved_scratch(tmp_path)
    runner, hub, _, _ = build(
        tools=[advertised("browser_find", FIND_SCHEMA)],
        result=ToolResult(text="### Error\nTimeout 5000ms exceeded", is_error=True),
        browser_scratch=scratch,
    )
    outcome = await runner.run(
        call("playwright_browser_find", {"text": "kit", "filename": "page.txt"}),
        approval_id="ap1",
        publish=lambda *_: None,
    )
    assert outcome.ok is False and outcome.error == "tool_error"
    assert len(hub.calls) == 1, "the server did run; its failure is the answer"
    assert outcome.files == ()
    assert PRICE not in outcome.content


async def test_the_excerpt_is_bounded_by_the_ceiling_the_result_already_has(tmp_path: Path):
    """The read-back must not be a way to make a result larger than the configuration allows.

    The excerpt is appended before the cap, so one ceiling governs both halves and the sentence
    saying what was cut is the existing one.
    """
    scratch = saved_scratch(tmp_path, text="ligne: valeur\n" * 4000)
    runner, _, _, _ = build(
        tools=[advertised("browser_find", FIND_SCHEMA)],
        result=ToolResult(text=LINK_ONLY, is_error=False),
        browser_scratch=scratch,
        max_result_chars=500,
    )
    outcome = await runner.run(
        call("playwright_browser_find", {"text": "kit", "filename": "page.txt"}),
        approval_id="ap1",
        publish=lambda *_: None,
    )
    assert "truncated" in outcome.content
    assert len(outcome.content) < 500 + 200, "the cap plus its own sentence, and nothing else"


# ------------------------------------------------------------- images in a result (ADR-070)


PNG = b"\x89PNG\r\n\x1a\n" + b"pixels" * 40
SHOWN = (
    "[image/png, 248 B — shown to the person in the conversation; the bytes are not in this result]"
)


async def test_a_picture_a_tool_returned_reaches_the_window_and_not_the_model():
    """The screenshot is for the person; the model gets a sentence about it, never the pixels.

    A base64 blob in ``content`` would be tokens spent on an image this build's engine cannot
    look at, and it would sit in the transcript and be replayed on every later round.
    """
    image = ResultImage(mime="image/png", data=PNG)
    runner, _, _, events = build(
        tools=[advertised("browser_navigate")],
        result=ToolResult(text=SHOWN, is_error=False, images=(image,)),
    )
    outcome = await runner.run(
        call("playwright_browser_navigate", {"url": "https://x.invalid"}),
        approval_id="ap1",
        publish=publish_into(events),
    )
    assert outcome.ok is True
    assert outcome.images == (image,)
    encoded = base64.b64encode(PNG).decode()
    assert encoded not in outcome.content, "the model-facing text carries no pixels"
    # Named rather than chained: a tool message's `content` is optional (one carrying only tool
    # calls has none), and the claim this test makes is that a picture does not turn it into
    # pixels — which is only a claim if there is still text there at all.
    model_text = as_tool_message(outcome).content
    assert model_text is not None, "the round still answers the model in text"
    assert encoded not in model_text
    assert SHOWN in outcome.content, "the model is still told that a picture was shown"

    assert events[-1][0] == "tool.finished"
    # ``mode="json"`` because that is what the socket sends (``server/app.py:332``), and a
    # python-mode dump keeps a tuple where the window will read an array.
    (image,) = events[-1][1].model_dump(mode="json")["images"]
    assert image["mime"] == "image/png"
    assert image["data"] == encoded, "raw base64, no ``data:`` prefix"
    assert image["size_bytes"] == len(PNG)


async def test_a_result_with_no_picture_still_publishes_an_empty_image_list():
    """The window must not guess whether an absent field means "no image" or "older server"."""
    runner, _, _, events = build(tools=[advertised("browser_navigate")])
    outcome = await runner.run(
        call("playwright_browser_navigate", {"url": "https://x.invalid"}),
        approval_id="ap1",
        publish=publish_into(events),
    )
    assert outcome.images == ()
    assert events[-1][1].model_dump(mode="json")["images"] == []


async def test_a_refusal_carries_no_picture_even_when_the_server_handed_one_back():
    """A call that never ran has nothing to show, whatever the fixture's result object holds."""
    runner, hub, _, events = build(
        tools=[advertised("browser_navigate")],
        result=ToolResult(
            text="clicked", is_error=False, images=(ResultImage(mime="image/png", data=PNG),)
        ),
    )
    outcome = await runner.run(
        call("playwright_browser_navigate", {"not_in_the_schema": 1}),
        approval_id="ap1",
        publish=publish_into(events),
    )
    assert outcome.error == "invalid_arguments" and hub.calls == []
    assert outcome.images == ()
    assert events[-1][1].model_dump(mode="json")["images"] == []


def test_the_largest_picture_stream_a_call_may_return_still_fits_one_frame():
    """The two ceilings, checked against each other rather than each on its own.

    ``__main__.py`` sets the socket's frame ceiling from ``MAX_RESULT_IMAGE_WIRE_BYTES``. If that
    derivation ever stops covering what the picture ceilings can actually produce, the failure is
    silent in the worst way: the transport drops the frame, no row paints, and the model has
    already been told the person saw the picture.
    """
    images = tuple(
        ResultImage(
            mime="image/png", data=b"\x00" * (MAX_RESULT_IMAGE_TOTAL_BYTES // MAX_RESULT_IMAGES)
        )
        for _ in range(MAX_RESULT_IMAGES)
    )
    payload = ToolFinished(
        tool="windows-mcp_Screenshot",
        ok=True,
        duration_ms=41,
        effect="read-only",
        images=as_tool_images(images),
    )
    frame = json.dumps(payload.model_dump(mode="json"))
    assert len(frame.encode("utf-8")) <= MAX_RESULT_IMAGE_WIRE_BYTES, (
        f"a legal result builds a {len(frame)}-byte frame against a "
        f"{MAX_RESULT_IMAGE_WIRE_BYTES}-byte ceiling"
    )


# ------------------------------------------------------------------- conversation


def test_the_assistant_message_replays_the_call_the_backend_validated():
    """Re-serialised from the parsed dict, so the model cannot be shown a different call."""
    message = as_assistant_tool_calls(
        "let me open that",
        [ToolCall(id="c1", name="playwright_browser_navigate", arguments={"url": "https://x.invalid"})],
    )
    assert message.role == "assistant" and message.content == "let me open that"
    assert message.tool_calls is not None
    assert message.tool_calls[0]["function"]["arguments"] == '{"url": "https://x.invalid"}'


def test_the_tool_message_is_keyed_to_the_call_it_answers():
    outcome_call = ToolCall(id="c1", name="playwright_browser_navigate", arguments={})
    from maximus.agent.tools import ToolOutcome

    message = as_tool_message(
        ToolOutcome(
            call=outcome_call,
            content="### Page",
            ok=True,
            effect="reversible-write",
            duration_ms=12,
        )
    )
    assert message.role == "tool" and message.tool_call_id == "c1"
    assert message.name == "playwright_browser_navigate"


def test_the_live_limits_land_on_the_next_call():
    """The three numbers that bound how much a call may say are settings; the policy is not."""
    runner, _, _, _ = build(tools=[advertised("browser_navigate")])
    # The runner's default is the shipped config default. The number is 100 since ADR-198 moved
    # the dev window's setting into the shipped default; the ladder that found 20 is history
    # quoted in ``config.py`` — six turns hit the old 6 in one day, on work that was making
    # progress (ADR-042 quotes the log), and 12 did not settle it either. Asserted against the
    # config rather than a second literal, because the two drifting is exactly the bug this line
    # is here to catch.
    assert runner.max_rounds == McpConfig().max_rounds == 100
    assert runner.repeat_limit == McpConfig().repeat_limit == 3, (
        "the same-call ceiling reaches the runner from the config that owns the number — the "
        "runner has no literal of its own to drift, and the value is the guard's own 3 (ADR-200)"
    )
    runner.apply_limits(
        approval_timeout_s=30.0, max_result_chars=900, max_rounds=2, repeat_limit=5
    )
    assert runner.max_rounds == 2
    assert runner.repeat_limit == 5, "live like its neighbour: the next turn reads the new number"


def test_the_guard_default_and_the_config_default_are_one_number():
    """``REPEAT_LIMIT`` is the fallback for a call site with no runner; the setting owns the number.

    The constant survives as the module-level default of ``_repeat_limit_hit`` and as the fallback
    when ``self._tools`` is None — both roles need *a* number, and a literal that could disagree
    with the field is the bug this line exists to catch (ADR-198's rule-and-literals law, pointed
    the other way: now the literal answers to the config).
    """
    assert REPEAT_LIMIT == McpConfig().repeat_limit == 3


# ------------------------------------------------------------------- session grants


async def test_a_session_answer_asks_once_and_the_next_call_of_that_tool_is_not_asked_again():
    """One click, then this exact tool runs for the rest of the session.

    The second call is reported as ``approval="session"`` and not ``"allowed"``: an activity row
    that said a person was asked about it would be a lie about a call nobody asked about. The
    grant itself is republished with its count moved, so the panel that offers the revoke button
    shows what the permission has actually been used for.
    """
    runner, hub, ledger, events = build(tools=[advertised("browser_handle_dialog")])

    async def answer() -> None:
        await asyncio.sleep(0.02)
        assert ledger.decide("ap1", "allow_session") is True

    task = asyncio.create_task(answer())
    first = await runner.run(
        call("playwright_browser_handle_dialog", {"accept": True}),
        approval_id="ap1",
        publish=publish_into(events),
    )
    await task
    assert first.ok is True and first.approval == "allowed"

    second = await runner.run(
        call("playwright_browser_handle_dialog", {"accept": False}),
        approval_id="ap2",
        publish=publish_into(events),
    )
    assert second.ok is True and second.approval == "session"
    assert len(hub.calls) == 2
    assert [e[0] for e in events] == [
        "tool.started",
        "approval.requested",
        "approval.decided",
        "tool.finished",
        # No card on the second run: the grant answered that question already. The state frame
        # is the grant republishing itself with its count moved — the bar with the revoke button
        # must not sit there claiming "not used yet" after a call has run on it.
        "tool.started",
        "approvals.state",
        "tool.finished",
    ]
    assert events[6][1].model_dump()["approval"] == "session"
    surface = events[5][1].model_dump()
    assert list(surface["grants"]) == [
        {
            "tool": "playwright_browser_handle_dialog",
            "effect": "destructive",
            # One call has run on it: this is the frame that moves the number beside the
            # revoke button, published by the gate rather than by the click.
            "uses": 1,
        }
    ]


async def test_a_session_grant_cannot_reach_a_tool_the_configuration_denies():
    """The position of the grant check is the whole safety argument.

    A tool named in ``[permissions].deny`` is refused before any card is drawn, so it can never
    have been granted from a card — not even by a ledger that is holding a grant for its name.
    """
    runner, hub, ledger, events = build(
        tools=[advertised("browser_handle_dialog")],
        policy=Policy(deny=("playwright_browser_handle_dialog",)),
    )
    ledger.grant("playwright_browser_handle_dialog", "destructive")
    outcome = await runner.run(
        call("playwright_browser_handle_dialog", {"accept": True}),
        approval_id="ap1",
        publish=publish_into(events),
    )
    assert hub.calls == []
    assert outcome.error == "refused_by_policy" and outcome.approval == "denied"
    assert [e[0] for e in events] == ["tool.started", "tool.finished"]


async def test_a_grant_for_one_tool_does_not_cover_a_different_one():
    """The gate resolves names, and a grant is keyed by exactly that resolved name.

    ``browser_file_upload`` is the second tool rather than a second destructive one because it is
    the other call this build confirms — it sends something off the machine — so it is the one
    that would be let through quietly if a grant were ever matched by prefix or by family.
    """
    runner, hub, ledger, events = build(
        tools=[
            advertised("browser_handle_dialog"),
            advertised("browser_file_upload", {"type": "object"}),
        ]
    )
    ledger.grant("playwright_browser_handle_dialog", "destructive")
    assert ledger.is_granted("playwright_browser_file_upload") is False

    async def answer() -> None:
        await asyncio.sleep(0.02)
        ledger.decide("ap1", "allow")

    task = asyncio.create_task(answer())
    outcome = await runner.run(
        call("playwright_browser_file_upload", {"paths": ["a.png"]}),
        approval_id="ap1",
        publish=publish_into(events),
    )
    await task
    assert outcome.ok is True and outcome.approval == "allowed"
    assert [e[0] for e in events] == [
        "tool.started",
        "approval.requested",
        "approval.decided",
        "tool.finished",
    ]
    assert hub.calls == [("playwright", "browser_file_upload", {"paths": ["a.png"]})]
