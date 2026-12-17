"""One call, decided and run: the single place a tool call becomes an action.

The turn runtime asks this to run a call and gets back an outcome. In between, five things
have to be true, in this order, and the order is the security argument:

1. **The name was advertised.** A tool the registry never offered does not exist, whatever
   the model wrote. (The provider already refused a call whose arguments were not JSON;
   that is ``llm/strata.py``, and nothing here re-parses a raw string.)
2. **The arguments fit the schema the server published.** Checked before the subprocess is
   told to act, because for a browser "the server rejected it" arrives after the click.
3. **The effect is known.** An unclassified tool has no effect, and no effect means no run.
4. **The policy allows it** — or a person does, within a deadline, and the deadline denies. A
   person may also answer that question once for the rest of the session, from the card in
   front of them; that grant is checked here, *after* the refusal branch, so a tool the
   configuration denies can never have been granted, and every call that runs on a grant says
   so on the wire instead of pretending it was asked about.
5. Only then does anything happen.

A failure at any step is a *tool result*, not an exception: the model reads "you may not
call that, because X" and can answer the user honestly. Turning a refusal into a crashed
turn would hide the reason inside a generic error, which is how a permission system becomes
invisible the first time it works.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from time import monotonic
from typing import TYPE_CHECKING

from ..browser.discovery import BROWSER_SERVER
from ..browser.scratch import BrowserScratch
from ..config import McpConfig
from ..events import (
    ApprovalDecided,
    ApprovalRequested,
    ApprovalSurface,
    Payload,
    ToolFinished,
    ToolImage,
    ToolStarted,
)
from ..llm.types import Message, ToolCall
from ..mcp.client import McpHub, ResultImage
from ..mcp.desktop import DesktopLease
from ..mcp.registry import LOCAL_SERVER, ToolRegistry, ToolSpec, summarise_arguments
from ..permissions.approvals import ApprovalLedger
from ..permissions.policy import Effect, Policy

if TYPE_CHECKING:  # pragma: no cover - the built-ins live in this package
    from ..delegation.service import DelegationService
    from ..permissions.sounds import ApprovalSound
    from .builtins import LocalHandler

log = logging.getLogger("maximus.tools")


@dataclass(frozen=True)
class ToolOutcome:
    """What one tool call produced — including the cases where it produced nothing.

    ``images`` are the pictures worth showing the person, already inside the server boundary's
    ceiling. They are deliberately **not** part of ``content``: ``content`` is what the next round
    of the conversation is built on, and a base64 blob in there would be spent tokens the model
    cannot look at (ADR-070).
    """

    call: ToolCall
    content: str
    ok: bool
    effect: Effect
    duration_ms: int
    server: str = ""
    args_summary: str = ""
    error: str | None = None
    approval: str | None = None
    images: tuple[ResultImage, ...] = ()
    #: Files this call wrote, as absolute paths, for whoever is in charge of cleaning them up.
    #:
    #: A browser tool handed a ``filename`` saves its result and answers with a link, so the file is
    #: a real thing on this machine that outlives the call. Nothing else in this build knows where
    #: it went — the arguments are scrubbed before they reach the log — so the runner records the
    #: at the one moment it is certain of it. ``store/conversations.py`` files it on the call's row,
    #: and that is what lets a conversation delete take the file with it (ADR-138).
    files: tuple[str, ...] = ()


@dataclass(frozen=True)
class RepeatStopRecord:
    """The one fact the repeat guard produced when it closed a loop (ADR-200).

    Not a call row: the refused call never resolved, so there is no server to name, no effect
    gate to answer for, and no result — the row beside it in ``tool_calls`` vocabulary would be
    five columns of "did not happen". This record carries only what the guard actually knows at
    the moment it speaks: the qualified name asked for, v10's scrubbing rendering of the
    arguments (``summarise_arguments``, the one renderer — the repeated call may be a form fill),
    and the count it refused at. The store files it as ``repeat_stops``; the security panel reads
    that as its fourth list.
    """

    tool: str
    args_summary: str
    repeats: int


@dataclass(frozen=True)
class ToolCallRecord:
    """What one call was, and how it ended — the projection the store keeps (ADR-111).

    ``ToolOutcome`` is the value the conversation is built on: ``content`` is the text the next
    round of the model's reasoning reads. This is the other projection of the same event, and it
    deliberately holds no result text. The log's record of a turn is what the model said; the
    record of a call is what the assistant *did*, and the answer's own text is not a reliable
    account of it — a turn that acted and answered "done" said nothing about the eleven calls it
    made to get there.

    Two things are left out on purpose, and both are decisions rather than omissions:

    * **``content``.** The result text is what the model was fed, already capped at
      ``max_result_chars`` for that reason, and it can quote a page, a file or a command's output.
      ADR-070 kept the pixels out of it for the same reason it keeps them out of here.
    * **``images``.** A picture a tool produced is base64 for the window and nothing else
      (ADR-070). Storing it would be a different decision with a different cost — a screenshot is
      hundreds of kilobytes, and this table gets one row per call — so a restart still loses a
      tool's picture unless the answer's own text names the file it was written to, which is the
      path ADR-099 already re-derives.

    ``args_summary`` is the scrubbed rendering the approval card and the activity row already show
    (``mcp/registry.py``'s ``summarise_arguments``), never the arguments: the arguments are what the
    model chose, and they can hold a password a person typed into a form.
    """

    tool: str
    server: str
    effect: Effect
    args_summary: str
    ok: bool
    duration_ms: int
    error: str = ""
    approval: str = ""
    #: What the call wrote to disk, kept while ``content`` is not. The distinction is the whole
    #: point of the row: a result's *text* is a page somebody else wrote and this build will not
    #: copy it into its own database, but a file path is a fact about this machine — and without
    #: it, the file a conversation's browser tools saved belongs to nobody and nothing removes it.
    files: tuple[str, ...] = ()

    @classmethod
    def from_outcome(cls, outcome: ToolOutcome) -> ToolCallRecord:
        """The record of a call the runner just reported.

        Read off the outcome rather than rebuilt from the call: the runner is the one place that
        knows which server a name resolved against, what the gate answered, and how long the call
        actually took, and a second account of those facts is a second account that can disagree.
        """
        return cls(
            tool=outcome.call.name,
            server=outcome.server,
            effect=outcome.effect,
            args_summary=outcome.args_summary,
            ok=outcome.ok,
            duration_ms=outcome.duration_ms,
            error=outcome.error or "",
            approval=outcome.approval or "",
            files=outcome.files,
        )


#: The two sentences a cancelled call gets, and the difference between them is the whole point of
#: this pair. One is a fact this process knows: the gate refused, the card was never answered, the
#: arguments never validated — nothing was handed to anything, and saying so is what lets a person
#: retry safely. The other is the honest version of the case where a wait was cut *after* the call
#: was handed over: a PowerShell child already spawned cannot be unspawned, a JSON-RPC request
#: already written to a server's transport cannot be retracted, and a desktop click already
#: delivered is delivered. The hub's own timeout sentence has said "may or may not have taken
#: effect" for exactly this reason since ADR-060; the cancellation path used to claim the opposite.
CANCELLED_BEFORE_RUN = "the turn was cancelled before the call ran"
CANCELLED_IN_FLIGHT = (
    "the turn was cancelled while this call was in flight — the tool may already have taken "
    "effect, so check what it touched before running it again"
)


class ToolInFlightCancelled(asyncio.CancelledError):
    """A cancellation that landed after the call had been handed to the tool.

    It is a :class:`asyncio.CancelledError`, so every handler that already catches a cancellation
    keeps catching this one and the task's own cancellation bookkeeping is untouched; the subclass
    exists only to carry the one fact the runner cannot reconstruct after the fact — that the
    effect had already left this process. Without it the runner has to guess, and it guessed the
    safe-sounding way: "the turn was cancelled before the call ran", printed for a command that had
    already written its file.
    """


async def _handed_over[T](work: Awaitable[T]) -> T:
    """Await the part of a call that hands it to the tool, and label a cancellation inside it.

    The three sites this wraps are the built-in's handler, the desktop lease and the server's
    transport. None of them can promise that the effect happened — a call can be cut while it is
    queued behind a server's own gate — which is why the sentence they produce is "may already
    have taken effect" rather than "did". What they can all say is that this process is no longer
    the one holding the answer. ``T`` is whatever the awaited thing returns — a local handler's
    result, a desktop lease, a server's tool result — and the wrapper gives back exactly what it
    awaited; it takes an ``Awaitable`` rather than a ``Coroutine`` because the three sites hand it
    different shapes of thing to await.
    """
    try:
        return await work
    except asyncio.CancelledError as exc:
        raise ToolInFlightCancelled from exc


class ToolRunner:
    """Registry + hub + policy + approvals, in the order that makes them a gate."""

    def __init__(
        self,
        registry: ToolRegistry,
        hub: McpHub,
        policy: Policy,
        approvals: ApprovalLedger,
        *,
        approval_timeout_s: float = 120.0,
        max_result_chars: int = 12_000,
        # The shipped default, read from the config that owns the number rather than a second
        # literal: ADR-198 moved the default 20 → 100 and this signature's old literal drifted
        # exactly the way the pin in ``tests/test_tools.py`` says two copies drift. Production
        # call sites pass the live setting; this default is for a runner built without one.
        max_rounds: int = McpConfig().max_rounds,
        # The same-call ceiling (ADR-200), carried from the config for the same reason the line
        # above is: the runtime reads limits off the runner per turn, and a second literal here
        # is the drift the pin in ``tests/test_tools.py`` exists to catch.
        repeat_limit: int = McpConfig().repeat_limit,
        desktop_wait_s: float = 30.0,
        local_tools: Mapping[str, LocalHandler] | None = None,
        delegation: DelegationService | None = None,
        browser_scratch: BrowserScratch | None = None,
        approval_sound: ApprovalSound | None = None,
    ) -> None:
        self._registry = registry
        self._hub = hub
        self._policy = policy
        self._approvals = approvals
        self._approval_timeout_s = approval_timeout_s
        self._max_result_chars = max_result_chars
        self._max_rounds = max_rounds
        self._repeat_limit = repeat_limit
        # Name -> handler, for the tools this build implements itself. Keyed by the same
        # qualified name the registry advertises, so a call reaches a handler only through a
        # spec that was resolved, validated and decided first. An empty mapping is the
        # normal case, not a degraded one.
        self._local_tools: dict[str, LocalHandler] = dict(local_tools or {})
        # The desktop server's ownership lease, waited out rather than failed (ADR-067). Built
        # here from the same registry and hub the gate already holds, so there is exactly one
        # object that knows a desktop call may have to wait — and it cannot be forgotten at a
        # second call site, because there is no second call site.
        self._lease = DesktopLease(registry, hub, budget_s=desktop_wait_s)
        # The delegated worker's bounds (ADR-028), or ``None`` when this process has no worker
        # layer. Held as one object rather than as three numbers because the three belong to one
        # decision, and because the card sentence, the per-turn count and the output cap have to
        # agree about which server is the worker — a second copy of that answer is a way for
        # them to disagree.
        self._delegation = delegation
        # The directory the browser server was started in, or ``None`` when this build has no
        # browser row. Two jobs, both about the same file: read a saved result back into the
        # outcome so the model is never handed a link it has no way to open, and record the path
        # so the conversation that asked for the file can take it away again (ADR-138).
        self._scratch = browser_scratch
        # The audible half of a card (ADR-153), or ``None`` in builds that never ask loudly —
        # tests that do not care, and any process that has no use for a cue. Held as one object
        # because the mode, the file and the playing all belong to that one decision.
        self._approval_sound = approval_sound

    # ---------------------------------------------------------------- live settings
    #
    # Only the numbers that bound *how much* a tool may say, how long it may take, and how long
    # it may wait. Nothing that decides whether a call is allowed is settable here — see the
    # reason strings in ``settings.RESTART_FIELDS``. ``desktop_wait_s`` belongs in this group for
    # that reason: it lengthens a wait, never a reach, and a person watching a call park should
    # be able to shorten the patience without restarting the assistant (ADR-067).

    def apply_limits(
        self,
        *,
        approval_timeout_s: float,
        max_result_chars: int,
        max_rounds: int,
        repeat_limit: int,
        desktop_wait_s: float = 30.0,
        approval_sound: str | None = None,
        approval_sound_file: str | None = None,
    ) -> None:
        self._approval_timeout_s = approval_timeout_s
        self._max_result_chars = max_result_chars
        self._max_rounds = max_rounds
        self._repeat_limit = repeat_limit
        self._lease.set_budget(desktop_wait_s)
        if self._approval_sound is not None and approval_sound is not None:
            # ``None`` for the sound pair means "this caller has no opinion"; the settings patch
            # path always passes both, and turning the cue off lands on the very next ask
            # (ADR-153).
            self._approval_sound.configure(mode=approval_sound, path=approval_sound_file or "")

    @property
    def max_rounds(self) -> int:
        """How many tool rounds one turn may take. Read per turn, not per process."""
        return self._max_rounds

    @property
    def repeat_limit(self) -> int:
        """How many identical requests one conversation may make before the guard closes the
        loop. Read per turn like the round ceiling beside it — a saved setting lands on the
        next turn, not on a restart (ADR-200)."""
        return self._repeat_limit

    def _result_cap(self, spec: ToolSpec) -> int:
        """How many characters *this* call's answer may carry.

        One rule with one owner (``agent/tools.py`` is the only place a tool result is cut), and
        one exception: a delegated worker is bounded by ``[delegation].max_output_chars`` rather
        than ``[mcp].max_result_chars``, because ADR-028 refuses to let a shell inherit a limit
        that was measured against a browser. The sentence written into the text is the same
        either way — the bound changes, the honesty does not.
        """
        if self._delegation is not None and self._delegation.is_worker(spec.server):
            return self._delegation.max_output_chars
        return self._max_result_chars

    @property
    def registry(self) -> ToolRegistry:
        return self._registry

    @property
    def hub(self) -> McpHub:
        return self._hub

    @property
    def policy(self) -> Policy:
        return self._policy

    @property
    def approvals(self) -> ApprovalLedger:
        return self._approvals

    async def run(
        self,
        call: ToolCall,
        *,
        approval_id: str,
        publish: Callable[[str, Payload], None],
        turn_id: str = "",
        on_cancelled: Callable[[ToolOutcome], None] | None = None,
    ) -> ToolOutcome:
        """Resolve, validate, decide, execute — and report every step as it happens.

        ``publish`` is handed in rather than reached for, so the runner cannot decide to
        speak to a client on its own; the turn runtime owns which events carry which turn.

        ``tool.started`` always precedes the side effect, and ``tool.finished`` always
        follows it — including the calls that never ran, whose refusal is the point of the
        event. A permission system nobody can see is a permission system nobody trusts.

        A cancelled call gets its ``tool.finished`` too, and which of the two sentences it carries
        is the whole difference: ``CANCELLED_BEFORE_RUN`` is a fact this process knows, and
        ``CANCELLED_IN_FLIGHT`` is the honest admission that the effect had already left it. The
        runner files a store row for both, for the same reason it files one for a refusal.
        """
        started = monotonic()
        spec = self._registry.resolve(call.name)
        summary = summarise_arguments(call.arguments)
        effect: Effect = spec.effect if spec is not None else "unclassified"
        server = spec.server if spec is not None else ""
        publish(
            "tool.started",
            ToolStarted(tool=call.name, server=server, effect=effect, args_summary=summary),
        )
        try:
            outcome = await self._gate(
                call, spec, summary, approval_id, started, publish, turn_id
            )
        except asyncio.CancelledError as exc:
            # The rule above is that a started call is always followed by a finished one, and a
            # cancelled wait — most often a person pressing Stop while a destructive-call card is
            # open — is a call that will never run. Publishing nothing here leaves the activity row
            # holding a ``tool.started`` with nothing after it, which is the silence this rule
            # exists to prevent, and the row on screen never closes.
            #
            # Which of the two sentences it gets is decided by one ``isinstance``: the subclass
            # means the wait was cut after the call left this process, and a person pressing Stop
            # on a ``shell_run`` whose child had already spawned is about to decide whether to run
            # that command again. "It never ran" is the sentence that gets the file written twice.
            in_flight = isinstance(exc, ToolInFlightCancelled)
            error = CANCELLED_IN_FLIGHT if in_flight else CANCELLED_BEFORE_RUN
            stopped = ToolOutcome(
                call=call,
                content=error,
                ok=False,
                effect=effect,
                duration_ms=int((monotonic() - started) * 1000),
                server=server,
                args_summary=summary,
                error=error,
            )
            publish(
                "tool.finished",
                ToolFinished(
                    tool=call.name,
                    ok=False,
                    duration_ms=stopped.duration_ms,
                    effect=effect,
                    error=error,
                ),
            )
            # The store's half of the same fact. The runner owns the frame because the runner owns
            # the socket; the turn owns the journal, so the runner hands the outcome across and the
            # caller files it. Without this, a turn that clicked a button and was stopped mid-click
            # reads after a restart as a turn that never touched anything.
            if on_cancelled is not None:
                on_cancelled(stopped)
            raise
        except Exception as exc:
            # A handler that raises — a built-in with a bug, an unexpected OSError — is neither a
            # refusal nor a cancellation, and until now it was also not a settled call: the
            # exception ran out of this method, the runtime closed the *turn* as an unexpected
            # backend error, the activity row kept its `tool.started` with nothing after it (the
            # exact silence this method's docstring rule exists to prevent), and a call that may
            # already have taken an effect reached neither the journal nor the tool loop. Every
            # other path here ends by settling the call and publishing its frame; this is the same
            # treatment. The MCP hub has wrapped its own transport faults into an error result for
            # the same reason since ADR-060 — a fault is a sentence the model can be told and the
            # log can keep, not a reason to lose the accounting.
            log.exception("tools: handler for %r raised", call.name)
            error = f"the tool faulted: {type(exc).__name__}: {exc}"
            faulted = ToolOutcome(
                call=call,
                content=error,
                ok=False,
                effect=effect,
                duration_ms=int((monotonic() - started) * 1000),
                server=server,
                args_summary=summary,
                error=error,
            )
            publish(
                "tool.finished",
                ToolFinished(
                    tool=call.name,
                    ok=False,
                    duration_ms=faulted.duration_ms,
                    effect=effect,
                    error=error,
                ),
            )
            return faulted
        publish(
            "tool.finished",
            ToolFinished(
                tool=call.name,
                ok=outcome.ok,
                duration_ms=outcome.duration_ms,
                effect=outcome.effect,
                error=outcome.error,
                approval=outcome.approval,
                images=as_tool_images(outcome.images),
            ),
        )
        return outcome

    async def _gate(
        self,
        call: ToolCall,
        spec: ToolSpec | None,
        summary: str,
        approval_id: str,
        started: float,
        publish: Callable[[str, Payload], None],
        turn_id: str = "",
    ) -> ToolOutcome:
        """The five checks, in order. A failure is a tool result, never an exception."""
        if spec is None:
            # A tool the person switched off is not an unknown tool, and the difference is worth
            # saying: "unknown tool" reads as a typo in the model's own request, which invites it
            # to try a spelling, where the truth is that a human decided this one is not available
            # in this conversation (ADR-068).
            row = self._registry.row_for(call.name)
            if row is not None and row.reason == "off":
                return ToolOutcome(
                    call=call,
                    content=(
                        f"{call.name} is a tool this build knows, but the person has switched it "
                        "off in the tool panel, so it is not available in this conversation. Do "
                        "not call it again; say what you cannot do instead."
                    ),
                    ok=False,
                    effect=row.effect,
                    duration_ms=_ms(started),
                    error="tool_disabled",
                )
            if row is not None and row.reason == "head mode":
                # The same distinction, from the other switch (ADR-092): the tool exists, its
                # server is connected, and the person watching has not allowed that server to act
                # in front of them. Saying "unknown tool" here would send the model off looking
                # for another spelling of a thing that is deliberately out of reach in this mode.
                return ToolOutcome(
                    call=call,
                    content=(
                        f"{call.name} belongs to a server that is not allowed while the person is "
                        "watching: the head/headless chip is on 'head' and that row's 'Head' "
                        "switch is off, so it cannot be called in this mode. Do not call it "
                        "again; use a tool you were offered, or say what you cannot do instead."
                    ),
                    ok=False,
                    effect=row.effect,
                    duration_ms=_ms(started),
                    error="head_mode",
                )
            known = ", ".join(sorted(s.name for s in self._registry.tools())) or "none"
            return ToolOutcome(
                call=call,
                content=(
                    f"unknown tool {call.name!r}. The tools this build offers are: {known}. "
                    "Do not invent tool names; if none of them fit, say what you cannot do."
                ),
                ok=False,
                effect="unclassified",
                duration_ms=_ms(started),
                error="unknown_tool",
            )

        bad = self._registry.argument_errors(spec, call.arguments)
        if bad:
            log.warning("tool %s arguments rejected: %s", spec.name, "; ".join(bad))
            return ToolOutcome(
                call=call,
                content=(
                    f"arguments for {spec.name} were rejected before anything ran: "
                    + "; ".join(bad)
                ),
                ok=False,
                effect=spec.effect,
                duration_ms=_ms(started),
                server=spec.server,
                args_summary=summary,
                error="invalid_arguments",
            )

        decision, reason = self._policy.decide(spec)
        approval: str | None = None
        if decision == "deny":
            log.warning("tool %s refused by policy: %s", spec.name, reason)
            return ToolOutcome(
                call=call,
                content=(
                    f"this call was refused: {reason}. Nothing happened. Explain to the user "
                    "what you wanted to do and why it was refused."
                ),
                ok=False,
                effect=spec.effect,
                duration_ms=_ms(started),
                server=spec.server,
                args_summary=summary,
                error="refused_by_policy",
                approval="denied",
            )
        if (
            self._delegation is not None
            and self._delegation.is_worker(spec.server)
            and decision == "allow"
        ):
            # ADR-028's first property makes a ``[permissions].allow`` entry one of the two keys
            # that let a worker's tool be *registered* at all; its sixth says every delegation is a
            # card. Those two keys answer different questions, and the stricter answer wins: the
            # allow entry says this name may exist in the tool list, not that a call to it may run
            # with nobody asked. A ``[permissions].deny`` entry still outranks this, because it was
            # returned above — a person who wrote one meant it.
            decision = "confirm"
            reason = (
                f"{spec.name} belongs to the delegated worker, so a person decides each time: "
                "its code runs in another program, standing in another directory"
            )
            log.info(
                "delegation: %s is named in [permissions].allow, and is asked about anyway — "
                "an allow entry registers a worker's tool, it does not silence the card",
                spec.name,
            )
        # A delegated worker is bounded per turn as well as per call (ADR-028: "a maximum number
        # of delegations per turn"). The position is the argument: this is *before* the grant and
        # card branches, so a turn that has spent its delegations never raises a card it has no
        # intention of honouring. Asking someone to approve a call that is already refused is a
        # card that lies, and a lie on an approval card is worse than a refusal.
        if (
            self._delegation is not None
            and self._delegation.is_worker(spec.server)
            and self._delegation.over_turn_limit(turn_id)
        ):
            limit = self._delegation.max_per_turn
            log.warning(
                "delegation: %s refused — this turn already made %d delegation(s) and "
                "[delegation].max_per_turn is %d",
                spec.name,
                self._delegation.turn_count,
                limit,
            )
            return ToolOutcome(
                call=call,
                content=(
                    f"{spec.name} was refused: this answer has already handed "
                    f"{self._delegation.turn_count} task(s) to the delegated worker and "
                    f"[delegation].max_per_turn is {limit}. Nothing was asked of the worker. "
                    "Answer with what the earlier delegation returned, or tell the user the "
                    "limit would have to be raised."
                ),
                ok=False,
                effect=spec.effect,
                duration_ms=_ms(started),
                server=spec.server,
                args_summary=summary,
                error="delegation_limit",
            )
        # A session grant answers the question the card would have asked — that one question, for
        # that one exact name. The position is the whole safety argument: this line is *after* the
        # deny branch above, so a tool the configuration refuses never reaches a card, and a tool
        # that never reached a card can never have been granted from one.
        granted_for_session = decision == "confirm" and self._approvals.is_granted(spec.name)
        if granted_for_session:
            uses = self._approvals.note_use(spec.name)
            # Reported as "session" and not "allowed": the activity row must not imply that a
            # person was asked about *this* call. They were asked about an earlier one.
            approval = "session"
            log.info(
                "tool %s ran on a session grant, not a new approval — %d call(s) on it so far",
                spec.name,
                uses,
            )
            # The bar that carries the revoke control is republished here, and not only when the
            # grant was created. A count that moves only on clicks is a cost the user cannot see
            # accumulating, and the count is what tells them whether to take the grant back.
            publish("approvals.state", ApprovalSurface.of(self._approvals.grants()))
        if decision == "confirm" and not granted_for_session:
            # The card is the only place a person can be told what their click will do *before*
            # they make it. For a desktop call that includes a wait the server imposes and this
            # build cannot shorten — and the click itself starts that wait (ADR-067) — so the
            # card says so, rather than promising an action and delivering a stall.
            notes = [self._lease.note(spec)]
            if self._delegation is not None and self._delegation.is_worker(spec.server):
                # ADR-028's sixth property: a card naming *the directory*. The worker's own tool
                # arguments are whatever its schema takes, and none of them is a path this build
                # chose — the one fact a person needs before clicking is where the program will
                # actually be standing, and that is the directory the spawn was given, not a
                # string the model repeated.
                notes.append(self._delegation.card_note())
            note = " ".join(part for part in notes if part)
            card_reason = f"{reason.rstrip('. ')}. {note}" if note else reason
            request = self._approvals.open(
                approval_id=approval_id,
                tool=spec.name,
                server=spec.server,
                effect=spec.effect,
                args_summary=summary,
                reason=card_reason,
                timeout_s=self._approval_timeout_s,
            )
            if request is None:
                return ToolOutcome(
                    call=call,
                    content=(
                        "the call needs approval and no approval could be requested. "
                        "Nothing happened."
                    ),
                    ok=False,
                    effect=spec.effect,
                    duration_ms=_ms(started),
                    server=spec.server,
                    args_summary=summary,
                    error="approval_unavailable",
                    approval="denied",
                )
            publish(
                "approval.requested",
                ApprovalRequested(
                    approval_id=request.id,
                    tool=request.tool,
                    server=request.server,
                    effect=request.effect,
                    args_summary=request.args_summary,
                    reason=request.reason,
                    expires_in_s=request.expires_in_s,
                ),
            )
            # The cue fires only here — after a card is genuinely waiting — so a call that never
            # asked stays silent and the sound keeps exactly one meaning: *a card wants your
            # hand* (ADR-153). Playing may not fail the turn it exists to rescue: ``play`` never
            # raises, and a reason it stayed silent goes to the log, never to the outcome.
            if self._approval_sound is not None:
                problem = self._approval_sound.play()
                if problem:
                    log.warning("approval sound for %s: %s", request.tool, problem)
                else:
                    log.info(
                        "approval sound: %s played for %s",
                        self._approval_sound.describe(),
                        request.tool,
                    )
            try:
                verdict = await self._approvals.wait(request)
            except asyncio.CancelledError:
                # The turn that asked is gone, and the card on screen has to be told. The ledger
                # closed the request on its way out, so a click on that card would now resolve
                # nothing — and a card that still looks clickable over a turn that no longer
                # exists is the difference between "that question was answered" and "my click
                # did nothing". ``resolved=False`` because nobody answered it.
                publish(
                    "approval.decided",
                    ApprovalDecided(approval_id=request.id, decision="deny", resolved=False),
                )
                raise
            publish(
                "approval.decided",
                ApprovalDecided(
                    approval_id=request.id,
                    decision="allow" if verdict.granted else (
                        "expired" if verdict.kind == "expired" else "deny"
                    ),
                    resolved=verdict.granted,
                ),
            )
            approval = "allowed" if verdict.granted else verdict.kind
            if not verdict.granted:
                return ToolOutcome(
                    call=call,
                    content=(
                        f"the call was not approved ({verdict.why}). Nothing happened. Do not "
                        "retry it; tell the user what you intended."
                    ),
                    ok=False,
                    effect=spec.effect,
                    duration_ms=_ms(started),
                    server=spec.server,
                    args_summary=summary,
                    error="not_approved",
                    approval=approval,
                )

        # The one place a built-in differs from a server's tool: what runs is a function in
        # this process rather than a subprocess. Everything above this line — advertised,
        # schema-validated, classified, decided, approved — is the same, and that is the
        # whole reason a built-in is allowed to be this short.
        lease_error: str | None = None
        if spec.server == LOCAL_SERVER:
            handler = self._local_tools.get(spec.name)
            if handler is None:
                log.error("registry offered %s but no handler is wired to it", spec.name)
                return ToolOutcome(
                    call=call,
                    content=(
                        f"{spec.name} is advertised but this build cannot run it. Nothing "
                        "happened; tell the user rather than guessing at a result."
                    ),
                    ok=False,
                    effect=spec.effect,
                    duration_ms=_ms(started),
                    server=spec.server,
                    args_summary=summary,
                    error="handler_not_wired",
                    approval=approval,
                )
            local = await _handed_over(handler(call.arguments, publish))
            # A built-in of this process returns text today; the empty tuple is the shape, so a
            # built-in that starts handing back a picture needs no change here.
            text, failed = local.content, local.is_error
            images: tuple[ResultImage, ...] = ()
        else:
            # A desktop call goes through the lease, which waits out the server's ownership
            # window instead of failing inside it (ADR-067). Everything else reaches the
            # transport directly — including ``ControlStatus``, which the lease must never park
            # behind itself, and every browser tool, which has no such window.
            if self._lease.applies(spec):
                leased = await _handed_over(self._lease.run(spec, call.arguments, publish))
                result, lease_error = leased.result, leased.error
            else:
                result = await _handed_over(
                    self._hub.call(spec.server, spec.remote_name, call.arguments)
                )
            text, failed, images = result.text, result.is_error, result.images
        if self._delegation is not None and self._delegation.is_worker(spec.server):
            # Booked here, after the approval and before the answer is read, so a card nobody
            # answered spends nothing of the turn's budget and an allowed one spends exactly one.
            self._delegation.count_delegation(turn_id)
        # A browser tool handed a ``filename`` wrote its result to a file and answered with a link
        # to it instead of the content — ``addResult`` in ``playwright-core``, measured in the
        # 0.0.83 bundle at 67230-67236. The model is then holding nothing it can read: the only file
        # reader this build offers belongs to the desktop server, and that one parks while a person
        # is sitting at the machine (ADR-067) — which is exactly the headed case in which the
        # browser tools are the ones in use. Measured on 2026-11-02: a search turn called
        # ``browser_find``
        # with ``filename``, got a link back, tried ``windows-mcp_FileSystem mode=read``, sat parked
        # for 23.9 s, was cancelled, and the next turn re-planned the same navigation with no memory
        # of the blocked step. Reading the copy back here — in this process, bounded, and only for a
        # path inside the scratch directory — is what makes the result self-contained.
        saved: tuple[str, ...] = ()
        if self._scratch is not None and spec.server == BROWSER_SERVER and not failed:
            named = call.arguments.get("filename")
            if isinstance(named, str) and named:
                path = self._scratch.resolve(named)
                if path is not None and path.is_file():
                    text = f"{text}\n\n{self._scratch.excerpt(path)}"
                    saved = (str(path),)
        cap = self._result_cap(spec)
        content = text
        if len(content) > cap:
            content = (
                f"{content[:cap]}\n… truncated: the result was "
                f"{len(content)} characters and only the first {cap} were "
                "returned. Ask again with a narrower call if you need the rest."
            )
        if failed and lease_error is None:
            # Only the server's own failures get that prefix. The desktop sentences are this
            # build's words about an outcome it caused, and dressing them up as somebody else's
            # error is how a refusal the user can act on turns into a shrug.
            content = f"the tool reported an error:\n{content}"
        return ToolOutcome(
            call=call,
            content=content or "(the tool returned no text)",
            ok=not failed,
            effect=spec.effect,
            duration_ms=_ms(started),
            server=spec.server,
            args_summary=summary,
            error=lease_error or ("tool_error" if failed else None),
            approval=approval,
            images=images,
            files=saved,
        )


def as_tool_images(images: tuple[ResultImage, ...]) -> tuple[ToolImage, ...]:
    """The wire shape of the pictures a call returned: base64, no ``data:`` prefix.

    Encoding happens here rather than at the server boundary because the bytes stay raw inside the
    process — a handler that wants them should not have to decode its own argument — and the
    ceiling is enforced there, so this function cannot turn a small result into a large frame.
    """
    return tuple(
        ToolImage(
            mime=image.mime,
            data=base64.b64encode(image.data).decode("ascii"),
            size_bytes=image.size,
        )
        for image in images
    )


def _ms(started: float) -> int:
    return int((monotonic() - started) * 1000)


def as_tool_message(outcome: ToolOutcome) -> Message:
    """The tool result the next round of the conversation is built on."""
    return Message(
        role="tool",
        tool_call_id=outcome.call.id,
        name=outcome.call.name,
        content=outcome.content,
    )


def as_assistant_tool_calls(text: str, calls: list[ToolCall]) -> Message:
    """The assistant message that owns these calls, replayed as it was streamed.

    ``arguments`` is re-serialised from the parsed dict rather than echoed from the raw
    fragment text: what the model reads back is then exactly what the backend validated, so
    the two cannot drift apart and the next round cannot be argued from a different call.
    """
    return Message(
        role="assistant",
        content=text or None,
        tool_calls=[
            {
                "id": call.id,
                "type": "function",
                "function": {
                    "name": call.name,
                    "arguments": json.dumps(call.arguments, ensure_ascii=False),
                },
            }
            for call in calls
        ],
    )
