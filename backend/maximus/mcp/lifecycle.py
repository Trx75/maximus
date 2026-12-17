"""One task owns every tool-server session, so a server can be restarted (ADR-036).

``mcp/client.py`` states the constraint: the SDK's stdio transport is built on anyio cancel
scopes, and a cancel scope entered by one task cannot be exited by another. Before this module
that was satisfied by never needing a restart — every server started in the app's lifespan and
closed in the same lifespan, on the same task.

Two things the browser work needs break that arrangement:

* the head/headless switch is live, and a Playwright MCP server decides headedness when it
  launches the browser, so honouring the switch means closing and reopening that one server;
* a server the user adds from the panel should start now, not at the next launch.

Both are the same operation: *do something to a session on the task that owns it*. So this
module keeps one task alive for the life of the process, runs the initial start on it, and
funnels every later request through a queue. A socket handler that wants a server restarted
asks this object, and the work happens on the owner task — which is the only place it can
correctly happen.

The failure mode this exists to avoid is not subtle: exiting a cancel scope from the wrong task
raises inside the SDK's cleanup, and the usual result is a shutdown that hangs or a server whose
subprocess is left running with nobody responsible for it. Neither is visible until someone
restarts a browser, which is why the rule is structural here rather than a comment.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol

from .client import ServerStatus
from .discovery import ServerSpec
from .limits import ServerLimits
from .stack import ToolStack

log = logging.getLogger("maximus.mcp")


class BrowserRelauncher(Protocol):
    """The part of the tool-server layer the browser half of the head switch uses (ADR-035).

    Two methods, and writing them down is the point: that half does not need a queue, a stack
    or a shutdown path — it needs to know what is running, and to ask for one restart. Naming
    the seam also means a test can hand over a stub with exactly these two and be exercising
    the same contract the real owner satisfies, rather than a duck-typed approximation of it.
    """

    def spec_for(self, name: str) -> ServerSpec | None: ...

    async def restart(self, spec: ServerSpec) -> str: ...


class ServerController(BrowserRelauncher, Protocol):
    """The whole tool-server seam the app's lifespan and the panel both talk through (ADR-036).

    ``McpOwner`` is the only implementation: every method here is a request queued to the one
    task that owns the sessions, which is the whole reason the panel can start a server at all,
    and why shutdown is *asked for* rather than performed by whoever happens to be closing.
    """

    async def start(self) -> tuple[str, ...]: ...

    async def shutdown(self) -> None: ...

    async def start_one(self, spec: ServerSpec) -> str: ...

    async def stop(self, name: str, *, reason: str = "") -> bool: ...

    async def set_tool_enabled(self, server: str, tool: str, enabled: bool) -> str:
        """Move one advertised tool in or out of the model's offer (ADR-068)."""
        ...

    def set_limits(self, server: str, limits: ServerLimits) -> None:
        """Say how often one server may be called, in force from the next call (ADR-091).

        Not queued to the owner task, and not an oversight: every queued kind changes a
        *connection*, where ordering is the whole point — two sockets must not start and stop the
        same server at once. A limit is a number beside a queue of waiting callers. It closes
        nothing, restarts nothing, and a call already in flight keeps the gate it was queued on, so
        there is no ordering to protect. :meth:`set_head_allowed` and :meth:`set_head_mode` are out
        of the queue for the same reason, one level up.
        """
        ...

    def set_head_allowed(self, server: str, allowed: bool) -> None:
        """Say whether one server may act while the person watches, in force now (ADR-092).

        Not queued, for the reason given above: it awaits nothing, so it cannot land in the middle
        of another task's rewrite of the registry, and it changes no connection — the server stays
        open and keeps advertising, and its next advertisement re-derives the same gate from the
        same state.
        """
        ...

    def set_head_mode(
        self, *, headed: bool, allowed: Iterable[str], refused: Iterable[str]
    ) -> None:
        """The chip moved: re-gate every server it speaks for, in both of the gate's halves
        (ADR-092, ADR-110)."""
        ...

    def is_head_exempt(self, server: str) -> bool:
        """Whether this row is one of the watched surfaces (ADR-092, as ADR-110 re-read it).

        Read-only, and asked rather than assumed: the registry is the only object here that has seen
        an advertisement, and since ADR-110 the answer decides *which of two file keys* a switch
        writes, with opposite defaults. Guessing it wrong records a decision that does nothing.
        """
        ...


#: How long the owner task is given to close every session, and how long it is given once it has
#: been asked and stopped answering. Both are bounds on *waiting*, not permission to leave a
#: subprocess running: measured on this machine on 2026-10-20 with two servers open, the sessions
#: were closed 0.25 s after the guard asked for a shutdown, and the process still sat in
#: ``shutdown()`` for the whole 30 s because the task that had already been cancelled could not
#: answer the request it was asked to answer. A grace period that outlives the thing it is
#: waiting for is not a grace period, it is a delay before the port is released.
SHUTDOWN_GRACE_S = 30.0

#: The close itself is deliberately unbounded. The SDK's cleanup is the only code holding the
#: subprocess handle, so abandoning a close mid-way is how a tool server outlives the process that
#: started it — which is the failure this whole layer exists to prevent. A close that never
#: returns is instead cut short by the grace above cancelling the owner task, which leaves that
#: task's best-effort shutdown asking each server's own task to unwind the SDK's cleanup.
@dataclass
class _Request:
    """One unit of work for the owner task, and the future its answer arrives in."""

    kind: str
    done: asyncio.Future[Any] = field(repr=False)
    spec: ServerSpec | None = None
    name: str = ""
    reason: str = ""
    #: For ``set_tool``: the remote name the server advertises, and the state it is being moved to.
    tool: str = ""
    enabled: bool = True


class McpOwner:
    """The single task that starts, changes and closes every tool-server session.

    It is not the task that enters the transports: each server gets one of its own for that
    (``mcp/client.py::_Transport``). What stays single is the *decision* — one queue, handled in
    order, so two sockets cannot start and stop the same server at once, and so a change to one
    server can never take the manager down for the others.
    """

    def __init__(
        self,
        stack: ToolStack,
        *,
        on_change: Callable[[str], None] | None = None,
    ) -> None:
        self._stack = stack
        self._queue: asyncio.Queue[_Request] = asyncio.Queue()
        self._task: asyncio.Task[None] | None = None
        #: Called after any change to one server, with its name. The app uses it to repaint the
        #: tool surface and the browser surface, both of which are derived from what is connected.
        self._on_change = on_change

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def start(self) -> tuple[str, ...]:
        """Spawn the owner task and let it connect everything. Returns the startup problems."""
        if self._task is not None:
            return ()
        loop = asyncio.get_running_loop()
        request = _Request(kind="start_all", done=loop.create_future())
        self._queue.put_nowait(request)
        self._task = asyncio.create_task(self._run(), name="maximus-mcp-owner")
        answer = await request.done
        # The answer is whatever this task's handler made of the request, and both of its failure
        # paths answer with a *sentence* — the leaked-cancellation path below and the ordinary
        # exception path. For ``start_all`` that sentence is not a list of problems, and
        # ``tuple(sentence)`` is a tuple of single characters: the caller logs one startup problem
        # per character, so a broken start prints a hundred and fifty one-letter "problems" and the
        # one sentence that would have explained them is scattered across them.
        return (answer,) if isinstance(answer, str) else tuple(answer)

    async def shutdown(self) -> None:
        """Ask the owner task to close everything, and wait until it has.

        Two things can end the wait, and both are answers: the request came back, or the task
        that would have answered it no longer exists. The second one used to be missed — the
        wait was on the answer alone — so a process whose owner task had already been cancelled
        by the loop tearing down spent the whole grace period waiting for a reply that could
        never arrive, holding a listening port and a live token for 30 seconds after the reason
        for the shutdown had gone.
        """
        task = self._task
        if task is None:
            return
        loop = asyncio.get_running_loop()
        request = _Request(kind="shutdown", done=loop.create_future())
        self._queue.put_nowait(request)
        try:
            done, _ = await asyncio.wait(
                (request.done, task),
                timeout=SHUTDOWN_GRACE_S,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                raise TimeoutError
            if request.done not in done:
                # The task ended without answering: it was cancelled while closing, and its own
                # handler closed what it could. Saying so is the whole point — the alternative
                # is a shutdown that looks like it hung and a log that says nothing.
                log.warning("mcp: the owner task ended before it could confirm the shutdown")
                await asyncio.gather(task, return_exceptions=True)
        except (TimeoutError, asyncio.CancelledError):
            log.warning("mcp: the owner task did not confirm shutdown — cancelling it")
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._task = None

    async def restart(self, spec: ServerSpec) -> str:
        """Close and reopen one server with this command line. Returns "" or the problem line."""
        return str(await self._ask("restart", spec=spec))

    async def start_one(self, spec: ServerSpec) -> str:
        """Start a server that is not running. Returns "" or the problem line."""
        return str(await self._ask("start", spec=spec))

    async def stop(self, name: str, *, reason: str = "") -> bool:
        """Close one server and leave it closed. Returns whether a session had been open."""
        return bool(await self._ask("stop", name=name, reason=reason))

    async def set_tool_enabled(self, server: str, tool: str, enabled: bool) -> str:
        """Switch one advertised tool off or on, leaving its server alone (ADR-068).

        Returns "" or the reason it could not be done. Queued like every other request, so a
        switch cannot land between a restart's close and its reopen and leave a tool offered by a
        session that is on its way out.
        """
        return str(await self._ask("set_tool", name=server, tool=tool, enabled=enabled))

    def set_limits(self, server: str, limits: ServerLimits) -> None:
        """Move one server's rate limits on the hub, in force from its next call (ADR-091).

        Not queued, and deliberately so — see :meth:`ServerController.set_limits`. The hub keeps
        the gate, so this reaches the callers already waiting on it; the owner has nothing to
        order against.
        """
        self._stack.hub.set_limits(server, limits)

    def set_head_allowed(self, server: str, allowed: bool) -> None:
        """Move one row's head grant on the registry, in force for the next turn (ADR-092).

        Not queued, and deliberately so — see :meth:`ServerController.set_head_allowed`. The
        registry keeps the gate, and every path into it is synchronous, so there is nothing to
        order against.
        """
        self._stack.set_head_allowed(server, allowed)

    def set_head_mode(
        self, *, headed: bool, allowed: Iterable[str], refused: Iterable[str]
    ) -> None:
        """The chip moved: re-gate every server it speaks for, in both of the gate's halves
        (ADR-092, ADR-110).

        Not queued for the same reason, and it is the one controller call that reaches every
        server at once — which is safe precisely because no session is touched. Both lists travel,
        because the gate has two halves and the chip moves the whole gate (ADR-110).
        """
        self._stack.set_head_mode(headed=headed, allowed=allowed, refused=refused)

    def is_head_exempt(self, server: str) -> bool:
        """Whether this row names a watched surface — the registry's answer, not this file's guess.

        A pass-through, and a synchronous one like the two writes above: the registry keeps the
        advertisement it was asked about, so there is nothing to await and nothing to order against.
        """
        return self._stack.registry.is_head_exempt(server)

    async def _ask(
        self,
        kind: str,
        *,
        spec: ServerSpec | None = None,
        name: str = "",
        reason: str = "",
        tool: str = "",
        enabled: bool = True,
    ) -> Any:
        task = self._task
        if task is None or task.done():
            raise RuntimeError(
                "the tool-server owner task is not running — servers can only be changed while "
                "the app is running"
            )
        request = _Request(
            kind=kind,
            spec=spec,
            name=name or (spec.name if spec is not None else ""),
            reason=reason,
            tool=tool,
            enabled=enabled,
            done=asyncio.get_running_loop().create_future(),
        )
        self._queue.put_nowait(request)
        return await request.done

    # ------------------------------------------------------------------- the owner task

    async def _run(self) -> None:
        """Handle requests in order, on this task, until asked to stop.

        The initial start is the first request, so every session in the process is opened and
        closed by a task that this one started and joined. Nothing else in the codebase touches
        them.
        """
        try:
            while True:
                request = await self._queue.get()
                try:
                    result = await self._handle(request)
                except asyncio.CancelledError as exc:
                    # Two different things arrive here and telling them apart is the whole check.
                    # A cancellation *of this task* comes from the loop tearing down or from
                    # ``shutdown()`` giving up on a close that never returned; the answer is to
                    # close what is open and get out. A CancelledError that leaked out of a
                    # request is that request's failure, and this task has to stay alive to
                    # answer the next one. Measured on this machine on 2026-10-20: the leaked
                    # version killed the owner, the command that leaked never got an answer at
                    # all, and every MCP command after it — including the panel's switch — raised
                    # "the tool-server owner task is not running".
                    current = asyncio.current_task()
                    if current is not None and current.cancelling():
                        raise
                    log.warning(
                        "mcp: %s of %s was interrupted by its own transport; the owner survives",
                        request.kind,
                        request.name or "a server",
                        exc_info=exc,
                    )
                    result = (
                        f"{request.kind} failed: the server's own cleanup was interrupted — "
                        "the tool servers are still being managed, so try again"
                    )
                except Exception as exc:  # a failed change must not kill the owner
                    log.exception("mcp: %s of %s failed", request.kind, request.name or "a server")
                    result = f"{request.kind} failed: {type(exc).__name__}: {exc}"
                if not request.done.done():
                    request.done.set_result(result)
                if request.kind == "shutdown":
                    return
        except asyncio.CancelledError:
            # Best effort: the process is going away, and sessions entered on this task can only
            # be exited by it. If the loop is too far down to run this, the subprocesses are
            # reaped by the OS — and the log says which of the two happened.
            log.warning("mcp: the owner task was cancelled — closing what it can")
            await self._stack.shutdown()
            raise

    async def _handle(self, request: _Request) -> Any:
        if request.kind == "start_all":
            return await self._stack.start()
        if request.kind == "shutdown":
            await self._stack.shutdown()
            return None
        if request.kind == "stop":
            opened = await self._stack.stop_server(request.name, reason=request.reason)
            self._changed(request.name)
            return opened
        if request.kind == "set_tool":
            problem = self._stack.set_tool_enabled(request.name, request.tool, request.enabled)
            self._changed(request.name)
            return problem
        spec = request.spec
        if spec is None:
            return f"{request.kind} named no server"
        if request.kind == "restart":
            problem = await self._stack.restart_server(spec)
        elif request.kind == "start":
            problem = await self._stack.start_server(spec)
        else:
            return f"unknown tool-server request {request.kind!r}"
        self._changed(spec.name)
        return problem

    def _changed(self, name: str) -> None:
        if self._on_change is None:
            return
        try:
            self._on_change(name)
        except Exception:  # pragma: no cover - a repaint must not undo a server change
            log.exception("mcp: repainting after a change to %s failed", name)

    # ----------------------------------------------------------------------- reporting

    def statuses(self) -> tuple[ServerStatus, ...]:
        return self._stack.hub.statuses()

    def spec_for(self, name: str) -> ServerSpec | None:
        return self._stack.hub.spec_for(name)
