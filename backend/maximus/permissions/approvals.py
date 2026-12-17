"""The waiting room for a call that needs a person.

A confirmation is a question with a deadline. Three rules make that real rather than
decorative:

* **A timeout denies.** If nobody answers, the answer is no. A confirmation that waited
  forever would turn "the user approved it" into "nobody was there to stop it".
* **An unknown or expired id is refused, not ignored.** A decision that arrives after the
  timeout must not resurrect a call — the user may have clicked "allow" on a card the
  backend had already given up on, and running it then is the worst possible reading of
  that click.
* **Shutdown denies everything pending.** A process that exits while a card is open must not
  leave a turn parked on a future nobody will ever resolve.

**The third button, and what it is allowed to be** (added 2026-10-16, at the user's request,
after a morning of clicking "allow" six times for the same shell). "Allow for this session" is a
*session grant*: one exact tool name, held in this object's memory, never written to disk, gone
when the process is, visible in the UI with a revoke button next to it. Four things keep it from
becoming the hole this docstring used to warn about:

* it is keyed by the **qualified name the registry advertised** — never a pattern, never a
  prefix, never a family — and the name is taken from the pending request, not from the wire, so
  a client cannot grant a tool it was never shown;
* it sits *after* the policy, never instead of it: a tool named in ``[permissions].deny`` is
  refused before any card is drawn, so no click on a card can reach it;
* the rule table itself is still only ever edited in ``config.toml`` — a grant widens nothing
  about which tools exist or how they are classified;
* every call that ran on a grant says so on the wire (``approval="session"``) and counts itself,
  so the panel can show "this grant has let 4 calls through" rather than a bare name.

**Acts get a witness; permissions do not** (ADR-194). The composition root may hand the ledger a
sink (``journal=``) that appends one ``granted``/``revoked`` row per act to the store's append-only
``grant_events`` table, so the security panel can trace who was granted what and when it ended.
That witness changes nothing said above: the grant itself is still memory-only, still forgotten at
process exit, and the sink failing costs no grant and no revocation.

An entry in ``[permissions].allow`` is still the calm, permanent way to pre-approve — written into
the file, or staged from the tool's row in the tools panel (ADR-108) and read at the next launch.
This is the tired way, and it is deliberately the forgetful kind: it forgets itself when the
process exits.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Literal

from .policy import Effect

log = logging.getLogger("maximus.permissions")

#: How many cards may be open at once. More than this means something is wrong — a stuck
#: turn, or a model trying to bury the user — and a new card would only hide the old ones.
MAX_PENDING = 32

#: ``allow_session`` answers this card *and* records a grant for the tool it was about. It is
#: not a scope field: the wire never names a tool, so the only thing a client can grant is the
#: exact tool the card in front of it was showing.
Decision = Literal["allow", "deny", "allow_session"]


@dataclass(frozen=True)
class Grant:
    """One tool the user said "for this session" about.

    ``uses`` counts the calls that ran because of it. A grant the user cannot see the cost of is
    a grant they will not revoke.
    """

    tool: str
    effect: Effect
    uses: int = 0


@dataclass(frozen=True)
class ApprovalRequest:
    """One question, as the UI sees it and as the answer refers back to it."""

    id: str
    tool: str
    server: str
    effect: Effect
    args_summary: str
    reason: str
    expires_in_s: float


#: How a wait ended. ``kind`` is a code rather than something to be read out of ``why``:
#: the caller has to tell the UI "the card expired" from "the user said no", and those two
#: sentences must not depend on the wording of a log message.
Outcome = Literal["allowed", "denied", "expired", "unaskable"]


@dataclass(frozen=True)
class ApprovalResult:
    granted: bool
    kind: Outcome
    why: str


#: A witness for the acts a grant undergoes (ADR-194): ``(event, tool, effect)`` with the event
#: one of ``granted`` / ``revoked``, the tool the same qualified name this ledger keys its grants
#: under, and the effect exactly as the request carried it. The ledger stays pure — it is handed
#: this sink by the composition root and never imports the store that writes it — and the write
#: is a WITNESS, not a permission: the grant itself remains memory-only, "gone when the process
#: is" stays literally true, and what the journal adds is that the act happened, timestamped.
JournalSink = Callable[[str, str, str], None]


class ApprovalLedger:
    """Pending approvals and the answers that arrive for them."""

    def __init__(self, journal: JournalSink | None = None) -> None:
        self._futures: dict[str, asyncio.Future[bool]] = {}
        # The grant journal (ADR-194). ``None`` — the shape every fixture and every
        # no-persistence path already passes by saying nothing — means this build writes no
        # witness, and the grant behaves exactly as it did before this sink existed.
        self._journal = journal
        self._requests: dict[str, ApprovalRequest] = {}
        # Set when something other than the user closed a card. The turn reads this rather
        # than being handed the generic "the user denied it", because a model that is told a
        # person refused when the process was actually shutting down will go on to explain a
        # refusal that never happened.
        self._closed_reasons: dict[str, str] = {}
        # Tool name -> grant, in memory only. Nothing here is written to settings.json or to
        # config.toml, and nothing here outlives this object: a new process starts with none,
        # which is what "for this session" is supposed to mean.
        self._grants: dict[str, Grant] = {}

    def pending(self) -> tuple[str, ...]:
        return tuple(self._requests)

    # ------------------------------------------------------------------ session grants

    def grants(self) -> tuple[Grant, ...]:
        """Every grant this process is holding, in the order they were given."""
        return tuple(self._grants.values())

    def is_granted(self, tool: str) -> bool:
        """Whether this exact name was granted. Reads nothing and changes nothing."""
        return tool in self._grants

    def grant(self, tool: str, effect: Effect) -> None:
        """Record a grant for one exact tool name. Granting it twice is not two grants."""
        fresh = tool not in self._grants
        self._grants.setdefault(tool, Grant(tool=tool, effect=effect))
        if fresh:
            # The witness rides the act, not the repeat: one ``granted`` row per grant, never
            # one per click. A failing sink is logged and does not cost the grant — the
            # permission lives here regardless, and a witness lost to a closed store must not
            # read as a denial (nor a failed revoke as a standing grant).
            self._journal_event("granted", tool, effect)
        log.info("session grant recorded for %s — it ends when this process does", tool)

    def note_use(self, tool: str) -> int:
        """Count a call that ran on a grant, and return the running total for the UI."""
        grant = self._grants.get(tool)
        if grant is None:  # pragma: no cover - the caller checked
            return 0
        self._grants[tool] = replace(grant, uses=grant.uses + 1)
        return self._grants[tool].uses

    def revoke(self, tool: str) -> bool:
        """Drop one grant. False means there was no such grant to drop."""
        gone = self._grants.pop(tool, None)
        if gone is None:
            return False
        self._journal_event("revoked", gone.tool, gone.effect)
        log.info("session grant for %s revoked", tool)
        return True

    def _journal_event(self, event: str, tool: str, effect: Effect) -> None:
        """Hand one grant act to the witness sink, if this build has one."""
        if self._journal is None:
            return
        try:
            self._journal(event, tool, effect)
        except Exception:  # a missing witness must never change a permission
            log.exception(
                "grant journal write failed for %s %s — the grant stands in memory; the act"
                " has no witness row",
                event,
                tool,
            )

    def clear_grants(self) -> None:
        """Drop every grant. Called on shutdown, so a process that is restarted in-process
        cannot inherit permissions from the one that ended."""
        if self._grants:
            log.info("clearing %d session grant(s)", len(self._grants))
        self._grants.clear()

    def open(
        self,
        *,
        approval_id: str,
        tool: str,
        server: str,
        effect: Effect,
        args_summary: str,
        reason: str,
        timeout_s: float,
    ) -> ApprovalRequest | None:
        """Register a question. ``None`` means there is no room to ask.

        No room is a refusal the caller has to explain, not a silent pass: the turn ends
        with the reason in it.
        """
        if approval_id in self._requests:
            return None
        if len(self._requests) >= MAX_PENDING:
            log.warning("refusing an approval for %s — %d already pending", tool, MAX_PENDING)
            return None
        request = ApprovalRequest(
            id=approval_id,
            tool=tool,
            server=server,
            effect=effect,
            args_summary=args_summary,
            reason=reason,
            expires_in_s=timeout_s,
        )
        self._requests[approval_id] = request
        self._futures[approval_id] = asyncio.get_running_loop().create_future()
        return request

    async def wait(self, request: ApprovalRequest) -> ApprovalResult:
        """Wait for the answer, and always clean up.

        Cancellation propagates — a cancelled turn must not be held open by a card the user
        can still click — and the pending entry goes away either way, so a later click
        resolves nothing.
        """
        future = self._futures.get(request.id)
        if future is None:  # pragma: no cover - the caller just opened it
            return ApprovalResult(False, "unaskable", "the approval was already closed")
        closed_by: str | None = None
        try:
            granted = await asyncio.wait_for(future, timeout=request.expires_in_s)
        except TimeoutError:
            log.warning(
                "approval %s for %s expired after %.0fs — treated as a refusal",
                request.id,
                request.tool,
                request.expires_in_s,
            )
            return ApprovalResult(
                False,
                "expired",
                f"no answer within {request.expires_in_s:.0f}s, so the call was refused",
            )
        except asyncio.CancelledError:
            # The cancellation is the answer this task gets; the shutdown reason recorded
            # beside it is dropped rather than kept, because the task that would have read it
            # is the one being cancelled.
            raise
        finally:
            # ``_close`` takes the recorded reason with it, on every path. Reading it in a line
            # after the ``finally`` instead — which this used to do — left the entry behind for
            # any wait that ended by cancellation: an id nobody will ever ask about again,
            # holding a sentence nobody will ever read.
            closed_by = self._close(request.id)
        if closed_by is not None:
            return ApprovalResult(False, "denied", closed_by)
        if not granted:
            return ApprovalResult(False, "denied", "the user denied it")
        return ApprovalResult(True, "allowed", "the user allowed it")

    def decide(self, approval_id: str, decision: Decision) -> bool:
        """Answer a pending question. False means nothing was waiting for that id.

        The False case is reported to the caller rather than logged into the void, because
        the UI has to say *why* its card did nothing — usually that it had already expired,
        which is a fact the user needs in order to not click it again.
        """
        future = self._futures.get(approval_id)
        request = self._requests.get(approval_id)
        if future is None or request is None:
            log.info("approval %s is not pending (expired, answered, or never asked)", approval_id)
            return False
        if future.done():  # pragma: no cover - defensive: decided twice over two sockets
            return False
        granted = decision in ("allow", "allow_session")
        if decision == "allow_session":
            # The name comes from the request this id belongs to and never from the answer, so
            # the only tool a client can grant is the one the card in front of it was showing.
            self.grant(request.tool, request.effect)
        outcome = {
            "allow": "allowed",
            "allow_session": "allowed, and for the rest of this session",
            "deny": "denied",
        }[decision]
        log.info("approval %s for %s: %s", approval_id, request.tool, outcome)
        future.set_result(granted)
        return True

    def cancel_all(self, reason: str = "the backend is shutting down") -> None:
        """Deny everything still open, so no turn outlives the process that asked."""
        for approval_id in list(self._requests):
            future = self._futures.get(approval_id)
            if future is not None and not future.done():
                # The reason is left behind on purpose, for the waiter to read when its wait
                # ends; the entry itself goes now, so no socket can answer a question that is
                # already being refused.
                self._closed_reasons[approval_id] = reason
                future.set_result(False)
            self._forget(approval_id)
            log.info("approval %s closed: %s", approval_id, reason)

    def _forget(self, approval_id: str) -> None:
        """Stop taking answers for this id, leaving any recorded reason where it is."""
        self._requests.pop(approval_id, None)
        self._futures.pop(approval_id, None)

    def _close(self, approval_id: str) -> str | None:
        """Drop everything this id owns, and hand back the reason it was closed, if one was set.

        The reason travels with the close rather than sitting in a dictionary the waiter has to
        remember to drain: the entry and the question it explains have the same lifetime, and a
        reason left behind by a wait that ended another way is a leak with a sentence in it.
        """
        self._forget(approval_id)
        return self._closed_reasons.pop(approval_id, None)
