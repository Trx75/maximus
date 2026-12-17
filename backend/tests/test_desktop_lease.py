"""The desktop ownership lease: a call that was allowed waits for the machine to go quiet.

ADR-067. Two safety devices collide — this build asks a person before a desktop call runs, and
the desktop server refuses a call while that person's hand is on the mouse or keyboard — and the
click that answers the card is itself the physical input that restarts the lockout. What is under
test here is the resolution: consent at the card, the lease taken later, the wait announced, and
a bound on it.

The shapes are not invented. The status text is what the pinned server answered this build over
its own transport on 2026-10-20 (``maximus.mcp.client.McpHub`` against
``uvx windows-mcp==0.8.8 serve``): ``{"state":"ready","generation":1,"wait_seconds":0.0}``. The
refusal shape is read from that package's source — ``_blocked`` raises
``ToolError(json.dumps({"code": ..., "status": ...}))`` — and **no probe here produced one on the
wire**: the server's own hooks ignore injected input (``control_hooks.py:26``, ``:62``), so a
script cannot make the desktop look held. The fallback parser and the tests below are written
against the source, and that is the honest label on them.
"""

from __future__ import annotations

import asyncio
import base64
import json
from typing import Any

import pytest
from pydantic import ValidationError

from maximus.agent.tools import ToolOutcome, ToolRunner
from maximus.events import EVENT_MODELS, ApprovalRequested, Payload, ToolParked
from maximus.llm.types import ToolCall
from maximus.mcp.client import McpHub, ResultImage, ToolResult
from maximus.mcp.desktop import (
    LEASE_NOTE,
    DesktopLease,
    LeaseStatus,
    Refusal,
    parse_refusal,
    parse_status,
)
from maximus.mcp.registry import ToolRegistry, ToolSpec
from maximus.permissions.approvals import ApprovalLedger
from maximus.permissions.policy import Policy

DESKTOP = "windows-mcp"

#: The status the pinned server actually answered, verbatim.
READY = '{"state":"ready","generation":1,"wait_seconds":0.0}'
#: The same shape with the lockout the server computes at ``control.py:151`` still running.
HELD = '{"state":"user","generation":4,"wait_seconds":9.4}'
#: ``takeover_pending`` carries no wait at all (``control.py:150-155`` fills the number only for
#: ``user``), which is the trap a wait loop has to survive: held, and nothing to sleep to.
PENDING = '{"state":"takeover_pending","generation":5,"wait_seconds":0.0}'


def refused(code: str, status: dict[str, Any] | None = None) -> ToolResult:
    """The refusal the pinned server raises, as its own ``_blocked`` builds it."""
    body: dict[str, Any] = {"code": code}
    if status is not None:
        body["status"] = status
    return ToolResult(text=json.dumps(body), is_error=True)


def advertised(name: str) -> dict[str, Any]:
    """A permissive schema on purpose.

    What these tests hold is the lease, not the argument gate — which has its own tests, against
    a measured schema, in ``test_tools.py``. A strict fixture here would only test that the gate
    works, and would fail before the lease was ever consulted.

    Not, as an earlier draft of this docstring claimed, because the pinned server sends no schema.
    That sentence was wrong about the file as well as about the server: the capture now at
    ``fixtures/mcp-captures/windows-mcp-0.8.8.json`` — and the untracked one it replaces, read on
    2026-10-31 — carries a non-null ``input_schema`` on **all 21** tools, 0 nulls, and nothing under
    ``data/mcp-probe/`` was ever written by ``scripts/mcp-probe.py``. The live server does send
    schemas, and the gate has been seen refusing a real desktop call against one (``mode: 'read>' is
    not one of ['read', 'write', ...]``, refused in 0 ms).
    """
    return {
        "name": name,
        "description": f"the {name} tool",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": True},
    }


def desktop_registry(*, with_control: bool = True) -> ToolRegistry:
    """The real classification table, over the names the pinned server actually advertises."""
    registry = ToolRegistry()
    names = ["Click", "Screenshot"] + (["ControlStatus"] if with_control else [])
    registry.replace_server(DESKTOP, [advertised(name) for name in names])
    registry.replace_server("playwright", [advertised("browser_navigate")])
    return registry


class ScriptedHub(McpHub):
    """Answers calls from a script, in order, matched on the tool's own name.

    Subclassed rather than duck-typed because the runner takes an ``McpHub``, and because the
    whole point of these tests is which calls reached the transport *and in what order* — a
    ControlStatus read that should not have happened is a bug, not noise.
    """

    def __init__(self, script: list[tuple[str, ToolResult]] | None = None) -> None:
        super().__init__([])
        self.script = list(script or [])
        self.calls: list[tuple[str, str]] = []
        self.default = ToolResult(text="clicked", is_error=False)

    async def call(
        self, server: str, remote_name: str, arguments: dict[str, Any]
    ) -> ToolResult:
        self.calls.append((server, remote_name))
        for index, (name, result) in enumerate(self.script):
            if name == remote_name:
                self.script.pop(index)
                return result
        return self.default


def build(
    *,
    hub: ScriptedHub,
    registry: ToolRegistry | None = None,
    desktop_wait_s: float = 30.0,
    policy: Policy | None = None,
) -> tuple[ToolRunner, list[tuple[str, Payload]]]:
    registry = registry or desktop_registry()
    events: list[tuple[str, Payload]] = []
    runner = ToolRunner(
        registry,
        hub,
        policy or Policy(allow=(f"{DESKTOP}_Click", f"{DESKTOP}_Screenshot")),
        ApprovalLedger(),
        desktop_wait_s=desktop_wait_s,
    )
    return runner, events


def publish_into(events: list[tuple[str, Payload]]):
    def publish(event_type: str, payload: Payload) -> None:
        events.append((event_type, payload))

    return publish


def call(name: str, arguments: dict[str, Any] | None = None) -> ToolCall:
    return ToolCall(id="call-1", name=name, arguments=arguments or {})


def parked(events: list[tuple[str, Payload]]) -> list[ToolParked]:
    """The wait frames this run published, typed as what they are."""
    return [
        payload
        for name, payload in events
        if name == "tool.parked" and isinstance(payload, ToolParked)
    ]


def cards(events: list[tuple[str, Payload]]) -> list[ApprovalRequested]:
    """The approval cards this run drew, typed as what they are."""
    return [
        payload
        for name, payload in events
        if name == "approval.requested" and isinstance(payload, ApprovalRequested)
    ]


def spec(registry: ToolRegistry, name: str) -> ToolSpec:
    """A resolved tool, or a failure that names the name the fixture registry does not hold."""
    found = registry.resolve(name)
    assert found is not None, f"{name} is not in the fixture registry"
    return found


async def run(
    runner: ToolRunner, tool_call: ToolCall, events: list[tuple[str, Payload]]
) -> ToolOutcome:
    """One call through the whole gate. The approval id and the publisher never change."""
    return await runner.run(tool_call, approval_id="ap1", publish=publish_into(events))


# ------------------------------------------------------------------ reading the server


def test_the_status_read_is_the_shape_the_server_actually_answered():
    """Verbatim from the live probe. A parser written against a guess would have drifted here."""
    status = parse_status(READY)
    assert status == LeaseStatus(state="ready", wait_seconds=0.0, generation=1)
    assert status.held is False


def test_a_held_desktop_reports_the_lockout_left():
    status = parse_status(HELD)
    assert status is not None
    assert status.state == "user" and status.wait_seconds == 9.4
    assert status.held is True


def test_a_takeover_is_held_even_though_the_server_reports_no_wait_for_it():
    """``wait_seconds`` is filled in only for ``user``; a loop that sleeps to a number spins."""
    status = parse_status(PENDING)
    assert status is not None
    assert status.wait_seconds == 0.0 and status.held is True


def test_a_refusal_is_read_from_the_shape_the_server_raises():
    refusal = parse_refusal(
        '{"code":"USER_CONTROL","status":{"state":"user","generation":4,"wait_seconds":9.4}}'
    )
    assert refusal == Refusal(
        code="USER_CONTROL", status=LeaseStatus("user", 9.4, 4, None)
    )
    assert refusal is not None and refusal.retryable is True


def test_a_refusal_is_still_read_when_it_arrives_as_prose():
    """The fallback exists because a refusal in a different wrapper is still the same refusal."""
    refusal = parse_refusal("Tool failed: TAKEOVER_PENDING, the user is moving the mouse")
    assert refusal is not None and refusal.code == "TAKEOVER_PENDING"
    assert refusal.retryable is True


def test_a_preemption_is_never_retried_because_it_counts_what_already_ran():
    refusal = parse_refusal(
        '{"code":"CONTROL_PREEMPTED","status":{"state":"ai","generation":7,"wait_seconds":0.0,'
        '"executed_steps":3}}'
    )
    assert refusal is not None and refusal.retryable is False
    assert refusal.status is not None and refusal.status.executed_steps == 3


def test_an_ordinary_tool_error_is_not_read_as_a_refusal():
    """A server complaining about its own arguments must not be waited out and retried."""
    text = "2 validation errors for call[wait_tool]\nduration\n  Missing required argument"
    assert parse_refusal(text) is None


def test_a_status_that_is_not_a_status_is_no_answer():
    assert parse_status("not json at all") is None
    assert parse_status('{"state": 3}') is None


# ------------------------------------------------------------------------ who owns a lease


def test_only_a_server_that_offers_a_control_read_owns_a_lease():
    """Keyed on the server advertising ``ControlStatus``, not on a name a user can rename away."""
    registry = desktop_registry()
    lease = DesktopLease(registry, ScriptedHub())
    assert lease.applies(spec(registry, f"{DESKTOP}_Click")) is True
    assert lease.applies(spec(registry, "playwright_browser_navigate")) is False
    assert lease.note(spec(registry, "playwright_browser_navigate")) == ""


def test_the_status_read_is_never_parked_behind_itself():
    """The server exempts it; parking it behind itself would be a wait with no way out."""
    registry = desktop_registry()
    lease = DesktopLease(registry, ScriptedHub())
    assert lease.applies(spec(registry, f"{DESKTOP}_ControlStatus")) is False


def test_a_server_that_stops_offering_the_control_read_stops_being_parked():
    registry = desktop_registry(with_control=False)
    problems = registry.problems()
    assert not [p for p in problems if "Click" in p], problems
    lease = DesktopLease(registry, ScriptedHub())
    assert lease.applies(spec(registry, f"{DESKTOP}_Click")) is False


def test_switching_off_the_status_read_does_not_lift_the_lease():
    """The person's switch is about that one tool, not about every other tool the server offers.

    Keyed on the live offer, switching off ``ControlStatus`` — a read of their own machine, which
    someone may reasonably not want the assistant making — also switched off the lease for the whole
    server. The next click then stopped waiting for quiet and landed on top of their hand, which is
    the collision the lease exists to prevent. The server still advertises the tool; that is the
    fact the gate is keyed on.
    """
    registry = desktop_registry()
    assert registry.set_tool_enabled(DESKTOP, "ControlStatus", False) == ""
    assert registry.resolve(f"{DESKTOP}_ControlStatus") is None, "the tool itself is off the offer"
    lease = DesktopLease(registry, ScriptedHub())
    assert lease.applies(spec(registry, f"{DESKTOP}_Click")) is True
    assert lease.note(spec(registry, f"{DESKTOP}_Click")) != ""


# ---------------------------------------------------------------------------- the wait


async def test_a_held_desktop_is_waited_out_and_the_wait_is_announced(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr("maximus.mcp.desktop.POLL_S", 0.01)
    hub = ScriptedHub([("ControlStatus", ToolResult(text=HELD, is_error=False))])
    runner, events = build(hub=hub, desktop_wait_s=5.0)
    outcome = await run(
        runner, call(f"{DESKTOP}_Click", {"x": 10, "y": 20}), events
    )
    assert outcome.ok is True
    # Not an exact call list: the wait re-reads the status on every tick, so how many reads happen
    # is a function of the poll interval and of when the machine goes quiet. What must not change
    # is that the only thing asked of the desktop before the click is the free status read.
    assert hub.calls[-1] == (DESKTOP, "Click")
    assert all(name == "ControlStatus" for _, name in hub.calls[:-1])
    assert hub.calls[0] == (DESKTOP, "ControlStatus")
    frames = parked(events)
    assert len(frames) == 1
    assert frames[0].reason == "user"
    assert frames[0].wait_seconds == 9.4
    assert frames[0].tool == f"{DESKTOP}_Click"
    assert frames[0].budget_s == 5.0


async def test_the_wait_is_announced_again_when_the_lockout_starts_over(
    monkeypatch: pytest.MonkeyPatch,
):
    """The one thing worth interrupting someone for: their hand moved and the clock reset."""
    monkeypatch.setattr("maximus.mcp.desktop.POLL_S", 0.01)
    hub = ScriptedHub(
        [
            ("ControlStatus", ToolResult(text=HELD, is_error=False)),
            (
                "ControlStatus",
                ToolResult(
                    text='{"state":"user","generation":4,"wait_seconds":9.9}', is_error=False
                ),
            ),
        ]
    )
    runner, events = build(hub=hub, desktop_wait_s=5.0)
    outcome = await run(runner, call(f"{DESKTOP}_Click"), events)
    assert outcome.ok is True
    frames = parked(events)
    assert [frame.wait_seconds for frame in frames] == [9.4, 9.9]
    assert frames[1].waited_s > 0


async def test_a_takeover_with_no_number_is_polled_and_not_slept_to(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr("maximus.mcp.desktop.POLL_S", 0.01)
    hub = ScriptedHub([("ControlStatus", ToolResult(text=PENDING, is_error=False))])
    runner, events = build(hub=hub, desktop_wait_s=5.0)
    outcome = await run(runner, call(f"{DESKTOP}_Screenshot"), events)
    assert outcome.ok is True
    assert parked(events)[0].reason == "takeover_pending"
    assert hub.calls.count((DESKTOP, "ControlStatus")) > 1


async def test_the_wait_runs_out_and_the_call_is_dropped_with_the_reason(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr("maximus.mcp.desktop.POLL_S", 0.01)
    hub = ScriptedHub([("ControlStatus", ToolResult(text=HELD, is_error=False))] * 200)
    runner, events = build(hub=hub, desktop_wait_s=0.1)
    outcome = await run(runner, call(f"{DESKTOP}_Click"), events)
    assert (DESKTOP, "Click") not in hub.calls, "a held call must never reach the desktop"
    assert outcome.ok is False and outcome.error == "desktop_held"
    assert "Nothing happened" in outcome.content
    # The budget is quoted back, and quoted truthfully: a 0.1 s ceiling must not round to "0s",
    # which would read as though nothing was tried when something was.
    assert "0.1s" in outcome.content


async def test_waiting_is_off_means_no_polling_and_the_reason_still_arrives():
    """``desktop_wait_s = 0`` is the old behaviour plus a sentence, not a silent failure."""
    hub = ScriptedHub([("Click", refused("USER_CONTROL", {"state": "user", "wait_seconds": 9.4}))])
    runner, events = build(hub=hub, desktop_wait_s=0.0)
    outcome = await run(runner, call(f"{DESKTOP}_Click"), events)
    assert hub.calls == [(DESKTOP, "Click")], "no status read, no retry"
    assert parked(events) == []
    assert outcome.error == "desktop_held"
    assert "desktop_wait_s is 0" in outcome.content


async def test_a_refusal_that_arrives_anyway_is_waited_out_and_retried_once():
    """The race the wait cannot close: held at the read, free a moment later, refused anyway."""
    hub = ScriptedHub(
        [
            (
                "Click",
                refused("USER_CONTROL", {"state": "user", "generation": 4, "wait_seconds": 9}),
            ),
            ("ControlStatus", ToolResult(text=READY, is_error=False)),
        ]
    )
    runner, events = build(hub=hub, desktop_wait_s=5.0)
    outcome = await run(runner, call(f"{DESKTOP}_Click"), events)
    assert outcome.ok is True and outcome.content == "clicked"
    assert hub.calls == [
        (DESKTOP, "ControlStatus"),
        (DESKTOP, "Click"),
        (DESKTOP, "ControlStatus"),
        (DESKTOP, "Click"),
    ]


async def test_a_preempted_call_is_reported_and_never_retried():
    """``CONTROL_PREEMPTED`` is raised mid-call: some of it ran, so a retry is a second action."""
    hub = ScriptedHub(
        [
            (
                "Click",
                refused(
                    "CONTROL_PREEMPTED",
                    {"state": "ai", "generation": 7, "wait_seconds": 0.0, "executed_steps": 3},
                ),
            )
        ]
    )
    runner, events = build(hub=hub)
    outcome = await run(runner, call(f"{DESKTOP}_Click"), events)
    assert hub.calls.count((DESKTOP, "Click")) == 1
    assert outcome.error == "desktop_preempted"
    assert "3 step(s) had already run" in outcome.content
    assert "the tool reported an error" not in outcome.content


async def test_a_preemption_before_the_first_step_says_so():
    hub = ScriptedHub(
        [("Click", refused("CONTROL_PREEMPTED", {"state": "ai", "executed_steps": 0}))]
    )
    runner, events = build(hub=hub)
    outcome = await run(runner, call(f"{DESKTOP}_Click"), events)
    assert outcome.error == "desktop_preempted"
    assert "before its first step, so nothing happened" in outcome.content


async def test_a_preemption_on_the_retry_says_how_far_it_got():
    """The retry can be taken back mid-call too, and "nothing happened" is a guess there.

    The second refusal used to be answered with the held sentence whatever its code, so a call that
    had already clicked twice was reported as a call that never ran — the exact reading that lets a
    half-finished form get submitted again.
    """
    hub = ScriptedHub(
        [
            (
                "Click",
                refused("USER_CONTROL", {"state": "user", "generation": 4, "wait_seconds": 9}),
            ),
            ("ControlStatus", ToolResult(text=READY, is_error=False)),
            (
                "Click",
                refused(
                    "CONTROL_PREEMPTED",
                    {"state": "ai", "generation": 8, "wait_seconds": 0.0, "executed_steps": 2},
                ),
            ),
        ]
    )
    runner, events = build(hub=hub, desktop_wait_s=5.0)
    outcome = await run(runner, call(f"{DESKTOP}_Click"), events)
    assert hub.calls.count((DESKTOP, "Click")) == 2, "the retry was asked, and taken back"
    assert outcome.error == "desktop_preempted"
    assert "2 step(s) had already run" in outcome.content
    assert "Nothing happened" not in outcome.content


async def test_hooks_that_fail_open_between_the_two_attempts_are_reported_not_waited_on():
    """The other code the retry can meet: the server has stopped being able to touch input at all.

    "The desktop was still held" would send the model off asking for quiet, which is a request that
    cannot help — the sentence has to be the one that names the hooks.
    """
    hub = ScriptedHub(
        [
            (
                "Click",
                refused("USER_CONTROL", {"state": "user", "generation": 4, "wait_seconds": 9}),
            ),
            ("ControlStatus", ToolResult(text=READY, is_error=False)),
            ("Click", refused("CONTROL_UNAVAILABLE")),
        ]
    )
    runner, events = build(hub=hub, desktop_wait_s=5.0)
    outcome = await run(runner, call(f"{DESKTOP}_Click"), events)
    assert outcome.error == "desktop_unavailable"
    assert "input hooks are" in outcome.content
    assert "still held" not in outcome.content


async def test_a_screenshot_taken_through_the_lease_still_carries_its_picture():
    """The path ADR-070 exists for: a desktop screenshot reaching the person's window.

    The lease writes its own results for its own outcomes — a wait that ran out, a preemption —
    so a call that *did* run has to hand the server's result back untouched, image blocks
    included. A picture dropped inside the lease is a screenshot nobody ever sees, and nothing
    downstream could tell that it was ever there.
    """
    png = b"\x89PNG\r\n\x1a\n" + b"pixels" * 40
    hub = ScriptedHub(
        [
            ("ControlStatus", ToolResult(text=READY, is_error=False)),
            (
                "Screenshot",
                ToolResult(
                    text="captured",
                    is_error=False,
                    images=(ResultImage(mime="image/png", data=png),),
                ),
            ),
        ]
    )
    runner, events = build(hub=hub)
    outcome = await run(runner, call(f"{DESKTOP}_Screenshot"), events)
    assert outcome.ok is True
    assert outcome.images == (ResultImage(mime="image/png", data=png),)
    finished = [
        payload for name, payload in events if name == "tool.finished"
    ][-1].model_dump(mode="json")
    (image,) = finished["images"]
    assert image["mime"] == "image/png" and image["size_bytes"] == len(png)
    assert image["data"] == base64.b64encode(png).decode(), "raw base64, no ``data:`` prefix"


async def test_a_server_that_will_not_touch_input_is_reported_not_waited_on():
    """``CONTROL_UNAVAILABLE`` is the hooks failing open. Patience cannot fix that."""
    hub = ScriptedHub([("Click", refused("CONTROL_UNAVAILABLE"))])
    runner, events = build(hub=hub)
    outcome = await run(runner, call(f"{DESKTOP}_Click"), events)
    assert outcome.error == "desktop_unavailable"
    assert "restarted from the tools panel" in outcome.content
    assert hub.calls.count((DESKTOP, "Click")) == 1


async def test_a_status_that_says_the_hooks_are_broken_ends_the_wait_at_once():
    """The state and the code are one fact: ``control.py:247-249`` maps the first onto the second.

    A wait is for a machine that will go quiet. A server whose input hooks failed open will not
    touch the mouse however quiet the desktop gets, so the honest answer is the sentence about
    restarting it — not ten seconds of polling a hook that has already failed, announced as a wait.
    """
    hub = ScriptedHub(
        [
            (
                "ControlStatus",
                ToolResult(
                    text='{"state":"unavailable","generation":2,"wait_seconds":0.0}', is_error=False
                ),
            )
        ]
    )
    runner, events = build(hub=hub, desktop_wait_s=5.0)
    outcome = await run(runner, call(f"{DESKTOP}_Click"), events)
    assert outcome.error == "desktop_unavailable"
    assert hub.calls == [(DESKTOP, "ControlStatus")], "no call, and no second poll of a dead hook"
    assert parked(events) == [], "a wait that cannot help should not be announced as a wait"


async def test_a_status_that_will_not_answer_does_not_refuse_the_call():
    """Guessing "held" and doing nothing is worse than asking the server that owns the question."""
    hub = ScriptedHub(
        [("ControlStatus", ToolResult(text="the server is not connected", is_error=True))]
    )
    runner, events = build(hub=hub)
    outcome = await run(runner, call(f"{DESKTOP}_Click"), events)
    assert outcome.ok is True
    assert hub.calls == [(DESKTOP, "ControlStatus"), (DESKTOP, "Click")]
    assert parked(events) == []


async def test_a_parked_call_is_cancelled_by_the_stop_button():
    """The wait is a task like any other: a person can end it, and nothing reaches the desktop."""
    class HeldHub(ScriptedHub):
        """Announces the first status read, so the test can cancel while it is parked."""

        def __init__(self) -> None:
            super().__init__([("ControlStatus", ToolResult(text=HELD, is_error=False))] * 200)
            self.first_read = asyncio.Event()

        async def call(
            self, server: str, remote_name: str, arguments: dict[str, Any]
        ) -> ToolResult:
            if remote_name == "ControlStatus":
                self.first_read.set()
            return await super().call(server, remote_name, arguments)

    hub = HeldHub()
    runner, events = build(hub=hub, desktop_wait_s=30.0)
    task = asyncio.create_task(run(runner, call(f"{DESKTOP}_Click"), events))
    await hub.first_read.wait()
    task.cancel()
    try:
        await task
    except asyncio.CancelledError:
        pass
    else:  # pragma: no cover - the whole point of the test
        raise AssertionError("a parked call must be cancellable")
    assert (DESKTOP, "Click") not in hub.calls


# --------------------------------------------------------------------- the card and the wire


async def test_the_card_for_a_desktop_call_says_what_the_click_will_do():
    """The click starts the lockout. The card is the only place that can be said beforehand."""
    registry = desktop_registry()
    hub = ScriptedHub()
    events: list[tuple[str, Payload]] = []
    ledger = ApprovalLedger()
    runner = ToolRunner(registry, hub, Policy(), ledger, desktop_wait_s=30.0)

    async def answer() -> None:
        await asyncio.sleep(0.02)
        assert ledger.decide("ap1", "allow") is True

    task = asyncio.create_task(answer())
    outcome = await runner.run(
        call(f"{DESKTOP}_Click", {"x": 10, "y": 20}),
        approval_id="ap1",
        publish=publish_into(events),
    )
    await task
    requested = cards(events)
    assert len(requested) == 1
    assert "ten seconds" in requested[0].reason
    assert LEASE_NOTE in requested[0].reason
    assert outcome.ok is True


async def test_a_browser_card_carries_no_desktop_sentence():
    registry = ToolRegistry()
    registry.replace_server(
        "playwright",
        [
            {
                "name": "browser_handle_dialog",
                "description": "answer a dialog",
                "inputSchema": {
                    "type": "object",
                    "properties": {"accept": {"type": "boolean"}},
                    "required": ["accept"],
                },
            }
        ],
    )
    hub = ScriptedHub()
    events: list[tuple[str, Payload]] = []
    ledger = ApprovalLedger()
    runner = ToolRunner(registry, hub, Policy(), ledger)

    async def answer() -> None:
        await asyncio.sleep(0.02)
        ledger.decide("ap2", "allow")

    task = asyncio.create_task(answer())
    await runner.run(
        call("playwright_browser_handle_dialog", {"accept": True}),
        approval_id="ap2",
        publish=publish_into(events),
    )
    await task
    requested = cards(events)
    assert requested and "ten seconds" not in requested[0].reason
    assert hub.calls == [("playwright", "browser_handle_dialog")]


def test_the_wait_is_a_frame_the_page_can_be_told_about():
    assert "tool.parked" in EVENT_MODELS


def test_the_parked_frame_is_closed_like_every_other_payload():
    assert EVENT_MODELS["tool.parked"] is ToolParked
    frame = ToolParked(
        tool="windows-mcp_Click",
        server=DESKTOP,
        effect="reversible-write",
        reason="user",
        wait_seconds=9.4,
        waited_s=1.2,
        budget_s=30.0,
    )
    assert frame.model_dump()["reason"] == "user"
    with pytest.raises(ValidationError):
        ToolParked(**frame.model_dump(), extra_field="sneaky")  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        frame.effect = "code-execution"
