"""The desktop server's ownership lease, waited out instead of failed.

ADR-067 exists for a collision between two safety devices. This build asks a person before a
desktop call runs; the desktop server refuses a call while that person's own hand is on the
mouse or keyboard. **Answering the card is a mouse click**, so the consent restarts the very
clock that then blocks the thing that was just consented to — and the model is left explaining
to the user that they "have the hand" on their own machine.

Measured in the pinned package (``uvx windows-mcp==0.8.8``, whose source sits in the uv cache;
the capture of what it advertises is ``fixtures/mcp-captures/windows-mcp-0.8.8.json``, written by
``scripts/mcp-capture.py``):

* ``desktop/control.py:151`` computes the wait as ``max(0, last_physical_event + 10.0 - now)``;
  ``:207`` moves ``ready → user`` on any physical event inside ten seconds, and ``:214`` moves
  it back only after ten seconds of quiet. Ten seconds is a literal in three places, and
  ``infrastructure/config.py`` offers exactly two keys — ``mouse_takeover_units`` and
  ``mouse_takeover_pixels``, both *distance* thresholds for taking a call back mid-flight.
  ``serve --help`` names no flag for it. So the wait cannot be shortened; it can only be waited
  out, which is what this file does.
* Both input hooks ignore injected events (``desktop/control_hooks.py:26`` for the mouse,
  ``:62`` for the keyboard, and ``:105-110`` reads raw device input), so the assistant's own
  ``SendInput`` never trips the guard. Only a real hand does.

Three more measured facts are what make waiting *safe* rather than merely patient:

* **A refusal means nothing ran.** ``ControlToolGate.on_call_tool``
  (``tools/control_notifications.py:203-253``) decides ownership *before* ``call_next(context)``,
  so ``USER_CONTROL``, ``TAKEOVER_PENDING`` and ``PHYSICAL_INPUT_HELD`` arrive with no side
  effect taken. Retrying one of those is not repeating a click.
* **One refusal is different, and is never retried.** ``CONTROL_PREEMPTED``
  (``control.py:284``, and ``control_notifications.py:258-268``) is raised from ``checkpoint``
  *during* a call, and the status it carries counts the steps that already ran. Part of that
  call happened. It is reported, not retried.
* **The status read is free.** ``ControlStatus`` is exempt from the gate
  (``control_notifications.py:206-207``; ``__main__.py:469`` keeps it registered even when the
  other tools are turned off), this build classifies it ``read-only``, and it answers a dict —
  measured live on this machine on 2026-10-20 through the product's own ``McpHub``:
  ``{"state":"ready","generation":1,"wait_seconds":0.0}``, in the text block *and* in
  ``structuredContent``. Asking it takes no lease and no approval card.

**Not measured:** that a refusal was ever watched on the wire in this build. The refusal's shape
is read from the pinned source — ``_blocked`` raises
``ToolError(json.dumps({"code": ..., "status": ...}))`` (``control_notifications.py:170-177``) —
and no probe here could produce one: the guard's own hooks refuse to count synthetic input, and
the desktop was idle when the status read above ran. The parser below is therefore written to
survive a server that words it differently: JSON object first, bare code names in the text as a
fallback.
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass
from time import monotonic
from typing import Any

from ..events import Payload, ToolParked
from ..permissions.policy import Effect
from .client import McpHub, ToolResult
from .registry import LOCAL_SERVER, STATUS_TOOL, ToolRegistry, ToolSpec

log = logging.getLogger("maximus.mcp")

# ``STATUS_TOOL`` — the tool every version of this server keeps registered, and the only way to
# ask who owns the desktop — is defined in ``registry.py``, because that file needs the same fact
# for the head gate (ADR-092) and this one imports from it. Its presence in a server's advertised
# list is what identifies a desktop server here, rather than a hardcoded server name a user could
# rename away from.

#: Refusals that mean "nothing happened", so waiting and retrying is honest.
HELD_CODES = frozenset({"USER_CONTROL", "TAKEOVER_PENDING", "PHYSICAL_INPUT_HELD"})
#: Raised mid-call. Some steps ran; the sentence has to say so and nothing retries it.
PREEMPTED_CODE = "CONTROL_PREEMPTED"
#: The server's own input hooks failed open. Waiting will not bring them back.
UNAVAILABLE_CODE = "CONTROL_UNAVAILABLE"

#: Every code this file knows the meaning of, in the order it looks for them in bare text.
_KNOWN_CODES = (*sorted(HELD_CODES), PREEMPTED_CODE, UNAVAILABLE_CODE)

#: The server's own table, copied from ``control.py:247-249``: the state a status read reports is
#: the code the same server would raise if a call were asked now. Used to answer a call *without*
#: asking it, once a wait has run out on a desktop that is still held.
#:
#: It is not a complete prediction. ``begin_call`` raises ``PHYSICAL_INPUT_HELD`` on a key or
#: button that is *down right now* (``control.py:238-240``) before it looks at the state at all,
#: so a status of ``ready`` can still be refused — which is what the one retry in ``run`` is for.
_CODE_FOR_STATE = {
    "user": "USER_CONTROL",
    "takeover_pending": "TAKEOVER_PENDING",
    "unavailable": UNAVAILABLE_CODE,
}

#: How often the status is re-read while parked. The server's own wait is ten seconds, so a
#: half-second poll is fine enough to catch the moment it clears without turning a wait into a
#: query loop.
POLL_S = 0.5

#: The sentence added to the approval card. The card is the only place a person can be told what
#: their click will do *before* they make it, and until now it promised an action while the guard
#: delivered a wait — which is how the collision read as the assistant stalling.
LEASE_NOTE = (
    "after you allow this, it waits until this machine has seen no mouse or keyboard movement "
    "for about ten seconds — keep your hands off once you click, and Stop cancels it"
)


@dataclass(frozen=True)
class LeaseStatus:
    """Who owns the desktop right now, and how long is left on the lockout."""

    state: str
    wait_seconds: float
    generation: int
    #: How many desktop steps had already run when a call was taken back. Only ever present on a
    #: ``CONTROL_PREEMPTED`` status — the server adds it at ``control.py:283`` and at
    #: ``control_notifications.py:262``, and it is the difference between "nothing happened" and
    #: "half of it happened", which is the sentence the model most needs.
    executed_steps: int | None = None

    @property
    def held(self) -> bool:
        """Whether a call asked now would be refused.

        ``ready`` and ``ai`` are the two states the server's own gate lets through
        (``control_notifications.py:214``). Everything else — ``user``, ``takeover_pending``,
        ``unavailable`` — is a refusal, and note that ``takeover_pending`` carries
        ``wait_seconds == 0.0`` (``control.py:150-155`` only fills it in for ``user``), so a
        wait has to be re-read rather than slept out to a number.
        """
        return self.state not in ("ready", "ai")


@dataclass(frozen=True)
class Refusal:
    """A desktop call the server turned down, as this file reads it."""

    code: str
    status: LeaseStatus | None

    @property
    def retryable(self) -> bool:
        """Only the refusals that provably took no effect (see the module docstring)."""
        return self.code in HELD_CODES


def parse_status(text: str) -> LeaseStatus | None:
    """The status dict, from the JSON this server answers with. ``None`` if it is not one."""
    data = _json_object(text)
    if data is None or not isinstance(data.get("state"), str):
        return None
    wait = data.get("wait_seconds")
    generation = data.get("generation")
    steps = data.get("executed_steps")
    return LeaseStatus(
        state=str(data["state"]),
        wait_seconds=float(wait) if isinstance(wait, (int, float)) else 0.0,
        generation=int(generation) if isinstance(generation, (int, float)) else 0,
        executed_steps=int(steps) if isinstance(steps, (int, float)) else None,
    )


def parse_refusal(text: str) -> Refusal | None:
    """The refusal a gated call comes back with, or ``None`` if this is not one.

    Two shapes, deliberately. The measured one is a JSON object with a ``code``; the fallback
    looks for the bare code names in the text, because a refusal that arrives as prose is still
    the same refusal and the alternative is to hand the model a blob it cannot act on.
    """
    data = _json_object(text)
    if data is not None:
        code = data.get("code")
        if isinstance(code, str) and code in _KNOWN_CODES:
            inner = data.get("status")
            status = parse_status(json.dumps(inner)) if isinstance(inner, dict) else None
            return Refusal(code=code, status=status)
    for code in _KNOWN_CODES:
        if code in text:
            return Refusal(code=code, status=None)
    return None


def _json_object(text: str) -> dict[str, Any] | None:
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return None
    return data if isinstance(data, dict) else None


@dataclass(frozen=True)
class LeasedCall:
    """What a desktop call turned out to be, plus the code this file decided on.

    ``error`` is ``None`` when the call reached the server, whatever the server then said about
    its own arguments — this file only claims a code for the outcomes it caused: a wait that ran
    out, a takeover, a server that will not touch input at all.
    """

    result: ToolResult
    error: str | None = None


class DesktopLease:
    """Waits out the desktop's ownership window, then makes the call.

    One object, held by the tool runner, consulted per call. It owns no state between calls on
    purpose: the question "is the desktop quiet" is only ever answerable by asking the server,
    and a cached answer is a claim about someone else's hand.
    """

    def __init__(self, registry: ToolRegistry, hub: McpHub, *, budget_s: float = 30.0) -> None:
        self._registry = registry
        self._hub = hub
        self._budget_s = budget_s

    def set_budget(self, budget_s: float) -> None:
        """How long one call may wait for the desktop. ``0`` means do not wait at all."""
        self._budget_s = budget_s

    @property
    def budget_s(self) -> float:
        return self._budget_s

    def applies(self, spec: ToolSpec) -> bool:
        """Whether this tool is one the server will only run while it owns the desktop.

        Keyed on the server *advertising* ``ControlStatus`` rather than on the server's name, so a
        user who renames their desktop entry or adds a second one is still covered. The status tool
        itself is exempt from the gate and must never be parked behind itself.

        The question is what the server advertises, not what is currently clickable
        (``registry.advertises``): a person who switches off the status tool — a fair thing to want,
        it is a read of their own machine — must not thereby switch off the lease for every other
        tool this server offers. Keyed on the live offer, that is exactly what happened: the gate
        stopped waiting for quiet, and the next click landed on top of their hand.
        """
        if spec.server == LOCAL_SERVER or spec.remote_name == STATUS_TOOL:
            return False
        return self._registry.advertises(spec.server, STATUS_TOOL)

    def note(self, spec: ToolSpec) -> str:
        """The sentence to add to this call's approval card, or "" if it needs none."""
        return LEASE_NOTE if self.applies(spec) else ""

    async def status(self, server: str) -> LeaseStatus | None:
        """Ask the server who owns the desktop. ``None`` means it would not say."""
        result = await self._hub.call(server, STATUS_TOOL, {})
        if result.is_error:
            log.info("desktop: %s could not report control: %s", server, result.text[:200])
            return None
        return parse_status(result.text)

    async def park(
        self,
        server: str,
        tool: str,
        effect: Effect,
        publish: Callable[[str, Payload], None],
        *,
        budget_s: float | None = None,
    ) -> LeaseStatus | None:
        """Wait until the desktop is free, or until the budget is gone.

        Returns the last status seen, or ``None`` if the server would not say — in which case the
        caller should just try the call, because guessing "held" and refusing is a worse answer
        than asking the server that owns the question.

        The frame is published when the wait starts and again whenever the remaining lockout
        *grows*, which is the one thing a person needs to be told while they watch: it means
        they touched something again and the ten seconds started over.
        """
        budget = self._budget_s if budget_s is None else budget_s
        if budget <= 0:
            return None
        deadline = monotonic() + budget
        waited = 0.0
        announced = False
        last_wait = -1.0
        while True:
            status = await self.status(server)
            if status is None or not status.held:
                if announced:
                    log.info("desktop: %s is free after %.1fs of waiting", tool, waited)
                return status
            if status.state == "unavailable":
                # No frame, and no wait. The server's own table maps this state straight to
                # ``CONTROL_UNAVAILABLE`` (``control.py:247-249``): its input hooks failed open, so
                # the quiet this loop is waiting for is not the thing that will let the call
                # through. Announcing a wait here would promise a wait that cannot help.
                return status
            # Re-read on every tick rather than sleeping to ``wait_seconds``. That number is only
            # true while nobody touches the machine, and noticing that someone did is the whole
            # reason to watch: ``control.py:207`` restarts the ten seconds from the new event, so
            # a sleep to the old number would sit out a lockout that has already moved. The read
            # is free (module docstring), so the polling costs nothing the lease would pay anyway.
            remaining = min(POLL_S, max(deadline - monotonic(), 0.0))
            if not announced or status.wait_seconds > last_wait:
                announced = True
                last_wait = status.wait_seconds
                publish(
                    "tool.parked",
                    ToolParked(
                        tool=tool,
                        server=server,
                        effect=effect,
                        reason=status.state,
                        wait_seconds=status.wait_seconds,
                        waited_s=waited,
                        budget_s=budget,
                    ),
                )
                log.info(
                    "desktop: %s parked — the desktop is held (%s), %.1fs of lockout left, "
                    "%.1fs of the %.1fs budget used",
                    tool,
                    status.state,
                    status.wait_seconds,
                    waited,
                    budget,
                )
            if remaining <= 0:
                return status
            await asyncio.sleep(remaining)
            waited = budget - max(deadline - monotonic(), 0.0)
            if monotonic() >= deadline:
                return status

    async def run(
        self,
        spec: ToolSpec,
        arguments: dict[str, Any],
        publish: Callable[[str, Payload], None],
    ) -> LeasedCall:
        """Make a desktop call, parking first if the desktop is held, and once more if refused.

        The retry is bounded to one, and only for the codes the server's own gate raises before
        ``call_next`` — see the module docstring for why that is the whole safety argument. The
        wait budget is a ceiling on the *call*, not on each wait: whatever is left of it after the
        first park is all the retry may spend, so the number in ``[mcp].desktop_wait_s`` is one a
        person can read off the settings panel and trust.
        """
        started = monotonic()
        status = await self.park(spec.server, spec.name, spec.effect, publish)
        if status is not None and status.held:
            # The budget ran out on a desktop the server still calls held. Asking it anyway would
            # buy a refusal whose shape we already have, with a gate we have already read as
            # closed — so the call is dropped here instead. A ``None`` status is the opposite case:
            # the server would not say, and guessing "held" about someone else's machine is worse
            # than asking it.
            code = _CODE_FOR_STATE.get(status.state, UNAVAILABLE_CODE)
            log.warning(
                "desktop: %s dropped — still held (%s) after %.1fs of waiting",
                spec.name,
                status.state,
                self._budget_s,
            )
            if code == UNAVAILABLE_CODE:
                return self._unavailable(spec)
            return _held(spec, code, self._budget_s)
        result = await self._hub.call(spec.server, spec.remote_name, arguments)
        refusal = parse_refusal(result.text) if result.is_error else None
        if refusal is None:
            return LeasedCall(result=result)
        if refusal.code == PREEMPTED_CODE:
            return self._preempted(spec, refusal)
        if refusal.code == UNAVAILABLE_CODE:
            log.warning("desktop: %s refused — the server's input hooks are unavailable", spec.name)
            return self._unavailable(spec)
        # Held. One more wait, then one more call — and if that is refused too, say so plainly
        # rather than letting the model read a JSON blob and improvise a shrug.
        left = self._budget_s - (monotonic() - started)
        if left <= 0:
            return _held(spec, refusal.code, self._budget_s)
        status = await self.park(spec.server, spec.name, spec.effect, publish, budget_s=left)
        if status is not None and status.held:
            return _held(spec, refusal.code, self._budget_s)
        result = await self._hub.call(spec.server, spec.remote_name, arguments)
        if not result.is_error:
            return LeasedCall(result=result)
        again = parse_refusal(result.text)
        if again is None:
            return LeasedCall(result=result)
        if again.code == PREEMPTED_CODE:
            # The retry got through and was taken back part-way. The sentence below — "nothing
            # happened" — is only true of a call that was never let in, and this one ran steps
            # before the hand came down. The checkpoint count decides which, here exactly as it
            # does on the first attempt.
            return self._preempted(spec, again)
        if again.code == UNAVAILABLE_CODE:
            # The server's hooks failed open between the two attempts. Waiting was never the fix,
            # and saying the desktop is "still held" would send the model off asking for quiet.
            return self._unavailable(spec)
        return LeasedCall(
            result=ToolResult(
                text=(
                    f"{spec.name} did not run: the desktop was still held when it was asked a "
                    f"second time ({again.code}). Nothing happened. Ask the user to keep their "
                    "hands off the mouse and keyboard before trying again."
                ),
                is_error=True,
            ),
            error="desktop_held",
        )

    def _preempted(self, spec: ToolSpec, refusal: Refusal) -> LeasedCall:
        """The sentence for a call the person took back by hand, mid-call.

        One helper because the same refusal can arrive on the first attempt or on the retry after
        a wait, and the second site used to answer it with the held sentence — "nothing happened" —
        which contradicts what this file says about the code two lines up. The count is the
        server's own (``control.py:283``), and it decides the sentence: a checkpoint taken before
        the call runs reports 0, which means nothing happened, while a checkpoint taken between two
        inputs means the screen is now something neither side chose. Guessing "nothing happened"
        about the second one is how a half-finished form gets submitted twice.
        """
        steps = refusal.status.executed_steps if refusal.status is not None else None
        if steps == 0:
            said = (
                "The desktop was taken back before its first step, so nothing happened — but "
                "the user reached for the machine, so ask before doing it again."
            )
        elif steps:
            said = (
                f"It was taken back after {steps} step(s) had already run, so part of it took "
                "effect. Do not retry it as if it had not run, and look at the screen "
                "(Screenshot or Snapshot) before touching that window again."
            )
        else:
            said = (
                "It was taken back part-way through and the server did not say how far it "
                "got, so assume some of it took effect and look at the screen before doing "
                "anything else with that window."
            )
        log.warning("desktop: %s was taken back by a physical hand (steps=%s)", spec.name, steps)
        return LeasedCall(
            result=ToolResult(
                text=(
                    f"{spec.name} was interrupted: the desktop was taken back by a real "
                    f"hand. {said}"
                ),
                is_error=True,
            ),
            error="desktop_preempted",
        )

    def _unavailable(self, spec: ToolSpec) -> LeasedCall:
        """The server will not touch input at all. One sentence, because waiting cannot help."""
        return LeasedCall(
            result=ToolResult(
                text=(
                    f"{spec.name} did not run: the desktop server says its own input hooks are "
                    "unavailable, so it will not touch the mouse or keyboard at all. Waiting does "
                    "not fix this — the server has to be restarted from the tools panel. "
                    "Nothing happened."
                ),
                is_error=True,
            ),
            error="desktop_unavailable",
        )


def _held(spec: ToolSpec, code: str, budget_s: float) -> LeasedCall:
    """A call dropped because the desktop stayed held — in the two sentences the two cases need.

    Both say *nothing happened*, because that is the fact the model most needs and the one a
    server's JSON blob does not state. They differ on what to do next: a wait that ran out is
    worth asking about, and a wait that was turned off is a setting the user can change.
    """
    said = (
        "[mcp].desktop_wait_s is 0, so nothing was waited for. Nothing happened. Ask the user to "
        "keep their hands off the mouse and keyboard, then offer to do it again."
        if budget_s <= 0
        else (
            f"It stayed held longer than the {budget_s:g}s this build is willing to wait. "
            "Nothing happened. Either ask the user to keep their hands off while you work, or do "
            "it another way — do not retry it silently."
        )
    )
    return LeasedCall(
        result=ToolResult(
            text=(
                f"{spec.name} did not run: the mouse and keyboard were held by a real hand "
                f"({code}). {said}"
            ),
            is_error=True,
        ),
        error="desktop_held",
    )
