"""The rule table: what an effect means for whether a call runs.

ADR-022's measured fact is that one server advertises 25 tools, and that "25 tools" is not
"25 permissions". So a tool carries an *effect* — what it does to the world — and this table
turns an effect into a decision, with a reason the UI can show.

Three defaults, in order of how much they cost to get wrong:

* **read-only** and **reversible-write** run. A browser that cannot navigate is a browser
  nobody asked for, and every call is announced on the wire as it happens, so "it ran" is
  never invisible.
* **destructive** and anything the registry marks as leaving the machine wait for a human.
  The wait has a timeout, and the timeout denies — silence is not consent.
* **code-execution** and **unclassified** do not run at all. A tool that executes arbitrary
  code is a shell with a browser attached, and a tool nobody classified is a tool whose
  effect is unknown; both are refused by default and can only be re-admitted by name, in
  configuration, by the user who owns the machine.

The lists below are exact tool names, optionally ending in ``*``. They are read from
``[permissions]`` at startup and never widened at runtime: a UI that could relax this table
mid-session would be a permission system whose weakest part is its own interface.
"""

from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatch
from typing import TYPE_CHECKING, Literal

if TYPE_CHECKING:  # pragma: no cover - import cycle only for typing
    from ..mcp.registry import ToolSpec

#: What a tool does to the world, as classified by the registry.
Effect = Literal["read-only", "reversible-write", "destructive", "code-execution", "unclassified"]

#: The same five, in the order a human should read them: harmless first, unknown last.
#: Configuration validates against this tuple, so a typo in ``[mcp].classify`` fails at
#: startup with the list in the message instead of quietly making a tool unavailable.
EFFECTS: tuple[Effect, ...] = (
    "read-only",
    "reversible-write",
    "destructive",
    "code-execution",
    "unclassified",
)

#: What the policy says about it.
Decision = Literal["allow", "confirm", "deny"]

#: Effect → decision, for a tool no explicit rule names.
EFFECT_DEFAULTS: dict[Effect, Decision] = {
    "read-only": "allow",
    "reversible-write": "allow",
    "destructive": "confirm",
    "code-execution": "deny",
    "unclassified": "deny",
}

#: Why each default is what it is, in the words the approval card and the log show.
#:
#: Written to hold for any server, because the card is one component and the sentence it prints is
#: the reason a person is being asked to trust. The first two used to speak only of browsers —
#: "outside the browser's own cache", "undone by navigating back" — which was true while the only
#: server this build could reach was one, and became a lie the day a tool that types into a real
#: window was explained to the user in the vocabulary of a page they could press Back on. A card
#: that describes a different action from the one it is asking about is worse than no card.
_EFFECT_REASONS: dict[Effect, str] = {
    "read-only": "reading cannot change anything outside what it reads",
    "reversible-write": "the change can be undone, and the call is announced as it happens",
    "destructive": "the effect may not be undoable, so a person decides",
    "code-execution": "arbitrary code is a shell, not a tool; it needs an explicit opt-in",
    "unclassified": "nobody has said what this tool does, so it does not run",
}


@dataclass(frozen=True)
class Policy:
    """Name overrides of the effect defaults, in exact names and in ``*``-terminated prefixes.

    ``deny`` beats ``confirm`` beats ``allow``: the stricter rule always wins, so a user who
    adds a name to two lists gets the safer reading rather than the one that runs code. What
    counts as "named" is ``_match``'s two spellings, spelled out there.
    """

    allow: tuple[str, ...] = ()
    confirm: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()

    def _match(self, patterns: tuple[str, ...], spec: ToolSpec) -> str | None:
        """Which entry, if any, names this tool — in the two spellings the lists really take.

        The audit of 2026-11-12 asked for the honesty-half here (A-minor): the class docstring
        says "exact-name", and one spelling is exact and the other is not. An entry that does
        NOT end in ``*`` is compared character for character against the local name and the
        remote name — every metacharacter inside it is a literal, so a name holding a ``?`` or
        a ``[`` matches only itself. An entry that ends in ``*`` goes through ``fnmatch``, which
        is what makes ``playwright_browser_*`` and the bare ``*`` work (pinned in
        ``test_permissions.py``) — and ``fnmatch`` honours ``?`` and ``[...]`` anywhere in the
        prefix too, so a prefix written with those characters matches more than it looks like it
        does. That is the rule as implemented, and the help page for these three lists now
        states the star spelling rather than leaving it to be discovered.
        """
        for pattern in patterns:
            if pattern == spec.name or pattern == spec.remote_name:
                return pattern
            if pattern.endswith("*") and (
                fnmatch(spec.remote_name, pattern) or fnmatch(spec.name, pattern)
            ):
                return pattern
        return None

    def decide(self, spec: ToolSpec) -> tuple[Decision, str]:
        """A decision and the reason for it. The reason is never empty."""
        if (rule := self._match(self.deny, spec)) is not None:
            return "deny", f"[permissions].deny names {rule!r}"
        if (rule := self._match(self.confirm, spec)) is not None:
            return "confirm", f"[permissions].confirm names {rule!r}"
        if (rule := self._match(self.allow, spec)) is not None:
            return "allow", f"[permissions].allow names {rule!r}"
        return decide_effect(spec)


def decide_effect(spec: ToolSpec) -> tuple[Decision, str]:
    """The default for this tool, from its effect and its own flags.

    A tool whose effect is reversible but which *sends something off the machine* is
    confirmed anyway: undoing a click is free, un-sending a file is not. That is the one
    place the tier table and the per-tool flag disagree on purpose.
    """
    if spec.confirm_first and EFFECT_DEFAULTS[spec.effect] == "allow":
        return "confirm", spec.confirm_reason or "this call sends something outside the machine"
    return EFFECT_DEFAULTS[spec.effect], _EFFECT_REASONS[spec.effect]
