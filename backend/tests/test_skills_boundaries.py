"""What the skills package may reach, pinned by a walk instead of by someone reading the files.

SECURITY.md §2 and §8 both claim that `maximus/skills/` holds no `permissions/` import, no
`maximus.mcp` import and no memory-write import: the feature injects text and — since ADR-093 —
runs one pinned program, and neither of those is a route to a tool call. Until now that sentence
was re-checked **by hand** each time the package grew, and ADR-093 grew it by a module whose whole
job is spawning a child process, which is the kind of change after which a hand-check stops being
worth much. This file closes the gap for this package; `maximus.dream` is still the hand-checked
one, and §8 says so.

Relative imports are resolved rather than pattern-matched: `from ..config import X` is the same
reach as the absolute spelling, and a check looking for the string `maximus.config` would pass on
it. An absolute import is kept absolute for the opposite reason — `from mcp.client.stdio import …`
in `downloads.py` is the installed MCP SDK, not this repository's `maximus/mcp/`, and a resolver
that prefixed every `ImportFrom` with the package name would report that line as a reach into the
tool layer. A false alarm of that shape is how a check like this gets distrusted and then skipped.
"""

from __future__ import annotations

import ast
from pathlib import Path

from maximus.skills import downloads


def test_the_skills_package_reaches_no_permission_tool_or_memory_import() -> None:
    forbidden = ("maximus.permissions", "maximus.mcp", "maximus.store.memory")
    package = Path(downloads.__file__).parent
    sources = sorted(package.glob("*.py"))
    assert len(sources) >= 4, [source.name for source in sources]

    seen: set[str] = set()
    offenders: dict[str, list[str]] = {}
    for source in sources:
        tree = ast.parse(source.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                if node.level == 0:
                    # Absolute: the name is the reach, whatever package the file sits in.
                    full = node.module or ""
                else:
                    # `skills` sits one level under `maximus`, so level 1 is the package itself and
                    # level 2 is `maximus`; the module name hangs off whatever is left.
                    base = ["maximus", "skills"][: 2 - (node.level - 1)]
                    full = ".".join([*base, node.module]) if node.module else ".".join(base)
                if full:
                    seen.add(full)
                    if any(full.startswith(name) for name in forbidden):
                        offenders.setdefault(source.name, []).append(full)
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    seen.add(alias.name)
                    if any(alias.name.startswith(name) for name in forbidden):
                        offenders.setdefault(source.name, []).append(alias.name)

    assert offenders == {}, offenders
    # The walk is proven to walk. Without these, a resolver that resolved nothing at all would look
    # exactly like a package that reaches nothing forbidden.
    allowed = {"maximus.llm.provider", "maximus.store.conversations", "maximus.agent.runtime"}
    assert allowed <= seen, sorted(seen)
    # And the reach that *looks* forbidden and is not: the MCP SDK's curated child environment,
    # which is what `downloads.py` hands the fetcher instead of this process's own environment.
    assert "mcp.client.stdio" in seen, sorted(seen)
