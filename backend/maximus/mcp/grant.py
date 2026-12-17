"""The two entries that let a code-execution tool be offered, and how a panel writes them (ADR-108).

``mcp/registry.py`` refuses a tool whose effect is ``code-execution`` before the tool panel has
anything to say about it, and ``permissions/policy.py`` denies it again afterwards. Getting one
past both takes two names in two lists — ``[mcp].register_tools`` and ``[permissions].allow`` — and
for three weeks the only way to write them was to open a file. The panel printed that sentence next
to a button that read **allow** and granted nothing, which is the shape of defect this file exists
to end: a control whose label promises an action the backend does not take.

**Two spellings, because the two lists answer different questions.** ``register_tools`` is keyed the
way ``[mcp].classify`` is — the bare name, or ``<server>:<name>`` — and the qualified form is what
this writes, because it is the only form that says *which* server's ``run_command`` a name means and
``registry.py`` accepts both. ``permissions.allow`` is matched against a :class:`ToolSpec`, whose
``name`` is ``<server>_<remote>``; that is what this writes, and it is unambiguous in a way the bare
remote name is not — two servers can advertise ``run_command`` and one grant would speak for both.

**The page mirrors these two spellings, and says so.** ``app/src/components/McpPanel.tsx`` needs
them to tell a staged grant from an in-force one, from a removal staged against a grant this process
is still running with, and from no grant at all — the settings rows carry the
two lists, and only these names say whether this tool is in them. Its test asserts both spelled
names appear in the sentence the row prints, so a change here fails there rather than drifting, and
the mirror reads state: it decides nothing about what a grant may do.

**What this file does not do.** It never touches a running process. Everything here is pure: it
computes names and merges lists. The write goes through ``SettingsService.update``, which keeps a
restart-required value out of this process's configuration on purpose, so the tool stays refused
until the next launch reads the file. A button that could widen the permission table of the session
that pressed it would make the permission system's weakest part its own interface, which is the
sentence ``settings.py`` and ``policy.py`` both carry and neither of these functions changes.
"""

from __future__ import annotations

from collections.abc import Sequence
from fnmatch import fnmatch

#: The two settings paths a grant writes, spelled the way ``settings.py`` keys its tables.
REGISTER_PATH = "mcp.register_tools"
ALLOW_PATH = "permissions.allow"

#: The table ADR-157's picker stages into: one tool's effect tier, keyed ``<server>:<tool>``.
CLASSIFY_PATH = "mcp.classify"

#: The two that can make a grant pointless, and are checked before one is staged.
DENY_PATH = "permissions.deny"
CONFIRM_PATH = "permissions.confirm"


def register_entry(server: str, remote: str) -> str:
    """The name ``[mcp].register_tools`` needs: ``<server>:<tool>``.

    Qualified rather than bare on purpose. ``registry.py`` matches either, and its own comment says
    why a person would reach for the qualified form — it is the neighbouring hatch's spelling, and
    the only one that distinguishes two servers advertising the same tool name. Writing the bare
    form here would let one grant cover every server that ever advertises ``run_command``.
    """

    return f"{server}:{remote}"


def allow_entry(server: str, remote: str) -> str:
    """The name ``[permissions].allow`` needs: ``<server>_<tool>``, the model-facing name."""

    return f"{server}_{remote}"


def matching_rule(patterns: Sequence[str], server: str, remote: str) -> str:
    """The first pattern in ``patterns`` that speaks for this tool, or ``""``.

    The same three tests :meth:`permissions.policy.Policy._match` runs — exact against the
    model-facing name, exact against the name the server advertises, then a trailing ``*`` glob
    against either — because a grant that ignored a glob would stage an entry the policy then
    overrules, and the panel would be offering a button that does nothing. ``deny`` beats ``allow``
    in that table, so this is how the panel knows to refuse instead.
    """

    qualified, bare = allow_entry(server, remote), remote
    for pattern in patterns:
        if pattern in (qualified, bare):
            return pattern
        if pattern.endswith("*") and (fnmatch(qualified, pattern) or fnmatch(bare, pattern)):
            return pattern
    return ""


def merge(entries: Sequence[str], entry: str, granted: bool) -> tuple[str, ...]:
    """Put one entry in or take it out, keeping every other entry and the order they were in.

    A settings patch replaces a whole list, so a grant has to carry the list it is joining. Dropping
    the entries that were already there would turn "allow this one tool" into "allow this one tool
    and forget the three you allowed last month", and the file would not say so.
    """

    kept = [item for item in entries if item != entry]
    if granted:
        kept.append(entry)
    return tuple(kept)
