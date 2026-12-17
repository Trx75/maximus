"""The tool stack as one object the app can start and stop.

Discovery, sessions, the registry, the policy and the approval ledger are five pieces, and
the order they come up in is the argument for keeping them together: a server is connected,
*then* its advertised list is classified, *then* the model is told what exists. Reverse two
of those and the model is offered tools nobody classified, which is the exact failure
ADR-022 exists to prevent.

``surface()`` is what a fresh socket sees in ``session.hello`` — the same refusals the log
carries, because a tool that quietly disappeared from a user's own configuration is a
mystery unless someone says why.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import TYPE_CHECKING

from ..events import McpServerStatus, ToolOnOffer, ToolSurface
from ..permissions.approvals import ApprovalLedger
from ..permissions.policy import Policy
from .client import McpHub
from .discovery import ServerSpec
from .registry import ToolRegistry

if TYPE_CHECKING:  # pragma: no cover - the runner belongs to the agent layer
    from ..agent.tools import ToolRunner

log = logging.getLogger("maximus.mcp")


class ToolStack:
    """Hub + registry + policy + approvals, with a start, a shutdown and a report."""

    def __init__(
        self,
        hub: McpHub,
        registry: ToolRegistry,
        policy: Policy,
        approvals: ApprovalLedger,
        runner: ToolRunner,
    ) -> None:
        self.hub = hub
        self.registry = registry
        self.policy = policy
        self.approvals = approvals
        # The runner is handed in rather than built here: it belongs to the agent layer,
        # and this package must not grow an import back into the thing that calls it.
        self.runner = runner
        self._problems: tuple[str, ...] = ()

    async def start(self) -> tuple[str, ...]:
        """Connect, then classify. Returns every problem found, for the log and the UI."""
        problems = list(await self.hub.start())
        for status in self.hub.statuses():
            if status.connected:
                self.registry.replace_server(status.name, self.hub.advertised(status.name))
        problems.extend(self.registry.problems())
        self._problems = tuple(problems)
        # Not logged here, and that is deliberate. Measured on this machine on 2026-10-27: a
        # desktop server that ran out of handshake time appeared in the log twice, once as an error
        # naming what the child had said before it died and once as a warning repeating the same
        # sentence — and the two playwright refusals were repeated the same way, under a second
        # prefix. Every line in this list is written by the code that found it: ``McpHub`` logs a
        # start failure where the start failed, and ``ToolRegistry`` logs a classification where it
        # classified. Re-logging the whole accumulated list at the end turns one failure into two
        # entries at two levels, which is how a log ends up read as two failures. What is returned
        # here is for the report and the panel, which is a different job from the log.
        log.info(
            "mcp: %d server(s) connected, %d tool(s) offered to the model",
            len(self.hub.connected),
            len(self.registry.tools()),
        )
        return self._problems

    async def shutdown(self) -> None:
        """Deny anything still waiting, then close the servers. Never raises."""
        self.approvals.cancel_all()
        await self.hub.shutdown()

    # ----------------------------------------------------------- one server at a time

    async def start_server(self, spec: ServerSpec) -> str:
        """Start one server that is not running, and classify what it advertises."""
        problem = await self.hub.start_server(spec)
        if not problem:
            self.registry.replace_server(spec.name, self.hub.advertised(spec.name))
        self._refresh_problems()
        return problem

    async def restart_server(self, spec: ServerSpec) -> str:
        """Close one server and open it again with this command line.

        The order is the whole care: close first, *then* remove its tools from the registry, so
        there is no moment in which the model is offered a tool whose session is already gone.
        Re-classifying after the new session answers is not a formality either — a different
        version of the same server can advertise a different list, and the offer has to match
        the one that is actually connected (ADR-022).
        """
        await self.hub.close_server(spec.name, reason="restarted")
        self.registry.remove_server(spec.name)
        problem = await self.hub.start_server(spec)
        if not problem:
            self.registry.replace_server(spec.name, self.hub.advertised(spec.name))
        else:
            log.warning("mcp: %s did not come back after the restart", spec.name)
        self._refresh_problems()
        return problem

    async def stop_server(self, name: str, *, reason: str = "") -> bool:
        """Close one server and take its tools away. Returns whether a session had been open."""
        opened = await self.hub.close_server(name, reason=reason or "stopped")
        self.registry.remove_server(name)
        self._refresh_problems()
        return opened

    def set_tool_enabled(self, server: str, tool: str, enabled: bool) -> str:
        """Switch one advertised tool in or out of the offer, without touching its server.

        The session is not involved: the server stays connected and keeps advertising, and what
        changes is which of its advertised tools this build puts in front of the model. The
        decision is written to disk by the caller before this runs, so a process with no tool
        servers at all still keeps it, and the next start filters by it (ADR-068).

        Runs on the owner task, like every other change to a server — the registry is only ever
        rewritten by one task, and that is the whole reason a panel click cannot race a restart.
        """
        problem = self.registry.set_tool_enabled(server, tool, enabled)
        self._refresh_problems()
        return problem

    def set_head_allowed(self, server: str, allowed: bool) -> None:
        """One row's "Head" switch: may this server act while the person watches (ADR-092)?

        No session is involved, and nothing is awaited: the server stays connected and keeps
        advertising, and what changes is whether its tools are in the offer. That is what puts it
        beside ``set_limits`` rather than beside a restart — see
        ``mcp/lifecycle.py::ServerController.set_head_allowed``.
        """
        self.registry.set_head_allowed(server, allowed)
        self._refresh_problems()

    def set_head_mode(
        self, *, headed: bool, allowed: Iterable[str], refused: Iterable[str]
    ) -> None:
        """The chip moved: re-gate every server it speaks for, in both of the gate's halves
        (ADR-092, ADR-110)."""
        self.registry.set_head_mode(headed=headed, allowed=allowed, refused=refused)
        self._refresh_problems()

    def _refresh_problems(self) -> None:
        """Re-derive the problem list after a per-server change.

        ``start()`` builds it once; a restart changes which servers answered, so a stale list
        would keep reporting a refusal that has since been fixed — or hide one that just
        happened.
        """
        problems = [status.problem for status in self.hub.statuses() if status.problem]
        problems.extend(self.registry.problems())
        self._problems = tuple(problems)

    def surface(self) -> ToolSurface:
        """What this process will tell a fresh socket it can do with tools.

        Sorted by name so the panel is stable between reconnects, and carrying the effect
        because "23 tools available" is not an answer to "what may it do to my browser".
        """
        return ToolSurface(
            servers=tuple(
                McpServerStatus(
                    name=status.name,
                    connected=status.connected,
                    version=status.version,
                    protocol=status.protocol,
                    tools=status.tools,
                    problem=status.problem,
                )
                for status in self.hub.statuses()
            ),
            tools=tuple(
                ToolOnOffer(
                    name=spec.name, effect=spec.effect, confirm_first=spec.confirm_first
                )
                for spec in sorted(self.registry.tools(), key=lambda s: s.name)
            ),
            problems=self._problems,
        )
