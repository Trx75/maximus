"""The Python environment a packaged bundle carries for the servers this build ships as defaults.

The shipped defaults in :mod:`maximus.mcp.own` name exact versions — ``windows-mcp==0.8.8`` since
ADR-183 retired the search row — and start them through ``uvx``. That line is a pin *and* a
dependency at the same time: ``uvx`` is a program a fresh Windows machine does not have, and on a
machine that does have it, the first start of the row downloads that package from PyPI and
runs it. A person who installs the portable bundle, reads "shipped default" on the panel and
switches a row on would be doing a network install nobody told them about, at a moment when the
version that arrives is uv's resolution rather than the one this build measured.

So a packaged bundle carries the environment itself: ``tools/mcp/python``, a standalone CPython
with the package installed into its own ``site-packages``. ``scripts/fetch-mcp-env.ps1`` fills
it once, at build time, from ``backend/requirements-mcp.txt`` (hash-pinned, ``--require-hashes``);
``scripts/package.ps1 -McpTools`` *copies* it into the bundle. Nothing in this module installs
anything: the same line ``browser/discovery.py`` and ``skills/downloads.py`` hold, for the same
reason — a feature that quietly reached for a package manager is a feature that downloads and runs
a version nobody pinned (ADR-022). What lives here is a *finder*, and a refusal that names the
path it looked for when there is nothing to find.

**The one runtime fetch, stated where the rule is stated.** "Nothing in the backend fetches while
a server starts" is still true, and since ADR-154 it needs its one named neighbour said out loud.
The product bundle now ships its own ``tools/uv/uv.exe`` beside node and ffmpeg —
``scripts/fetch-uv.ps1`` fills ``dist\\.tools\\uv`` from one hash-pinned release and
``scripts/package.ps1`` copies it on **every** build — because an ``uv``-type MCP Bundle installed
through the tool panel (``mcp/bundles.py``) runs ``uv run --directory <unpacked tree>``, and that
line resolving the bundle's own ``pyproject.toml`` can fetch from PyPI at the moment a person
presses *install*. The fetch is made by that click, confined to that unpacked tree, and pinned by
that bundle's own dependency declarations — the shape ADR-022's rule is written against was "a
server that merely started", and a server that merely starts still fetches nothing. (The npm
update path ``mcp/update.py`` has carried the same human-pressed-button shape since ADR-088.)

**Why a standalone interpreter and not a virtual environment.** A venv records the interpreter it
was built from as an absolute path in ``pyvenv.cfg``, and its ``Scripts\\*.exe`` launchers
hardcode their own location, so a venv copied to another drive is broken. A standalone
interpreter with the packages in its own ``site-packages`` is relocatable, and that is measured
rather than assumed: on 2026-10-26 the staged tree (644.6 MB, 13 612 files) was copied from D: to
C: with the same ``Copy-Item`` ``scripts/package.ps1`` uses, this module's own ``bundled_server()``
was pointed at the copy as a bundle root, and the command line it returned was started through
``McpHub`` — both servers connected, and the desktop server advertised the same 21 tools with the
same descriptions as the reference measured through ``uvx``.

**Why the mcp pin outlived the row that needed it.** The bundle's ``mcp==1.30.0`` began as the
cure for ``noapi-google-search-mcp`` declaring ``mcp>=1.0.0`` with no upper bound and dying
importing a module mcp 2.x does not have (ADR-075) — and that row left the product with ADR-183.
The pin stays, and the reason it stays is the second half of the same paragraph: ``mcp==1.30.0``
pins ``fastmcp`` — what ``windows-mcp`` runs on — at 3.4.11, which is the version the desktop
server's 21-name offer was measured against in a bundle, so an unpinned resolution that floated
fastmcp to 4.x inside the bundle would move what the bundle runs without any row asking for it.
That coupling is only safe if the desktop server's offer does not move
with it, and it does not: measured out of the relocated copy on 2026-10-26, protocol
``2025-11-25``, capabilities ``tools,resources,prompts,logging``, and the same **21** tool names
*and* the same 21 descriptions as ``fixtures/mcp-captures/windows-mcp-0.8.8.json``, measured
through ``uvx``. The one thing that differs is the version the server reports about itself —
``3.4.11`` here, ``4.1.1`` there on 2026-10-26, and ``4.1.4`` in the capture regenerated on
2026-10-31 — which is fastmcp's own number and not the package's, and it moves whenever ``uvx``
resolves fastmcp afresh. That is exactly why the bundle's version is read off its ``dist-info``
below rather than off a handshake. One
environment is therefore both the smaller and the better pinned of the two options, and the
coupling is written down in ``backend/requirements-mcp.in`` where the build reads it.

**Why the version is checked here rather than trusted.** The bundle is a directory on disk, and a
directory can be old, half-copied or hand-edited. A row that runs ``python -m windows_mcp serve``
has no package name in it for ``discovery.pin_problem`` to read — the path *is* the pin — so the
only thing that keeps a stale bundle from running a version this build never measured is the
dist-info read below. A mismatch is a refusal, not a warning, and it is read in two places because
one was not enough: :func:`bundled_server` refuses to *choose* a command line out of a bundle that
carries the wrong version, and :func:`bundled_version_problem` refuses a row that is *already*
pointing at one. The second is the case that matters day to day — a bundle updated under a row that
never moved — and until it was checked, that row started whatever its folder happened to hold.
"""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

log = logging.getLogger("maximus.mcp")

#: Where the staged interpreter sits, relative to the bundle root. ``package.ps1`` copies the
#: *contents* of ``cpython-3.14.<x>-windows-x86_64-none`` here rather than the directory itself,
#: so the path a person's ``mcp_servers.json`` ends up holding does not change when the patch
#: version does — and the version is checked from the dist-info, not read back out of a path.
BUNDLED_PYTHON: tuple[str, ...] = ("tools", "mcp", "python", "python.exe")

#: How each shipped default is started out of that interpreter. ``-m <module>`` is what the
#: package's own console entry point does; spelling it as a module call means the bundle needs no
#: ``Scripts\\*.exe`` launcher, whose absolute path is the very thing that made a venv
#: non-relocatable. ``serve`` is the subcommand ``windows-mcp`` needs. (The ``google-search``
#: entry that started straight into the stdio server left with the server on 2026-11-14, ADR-183;
#: rows that an older bundle's installer wrote are matched by ``RETIRED_MODULES`` in
#: :mod:`maximus.mcp.own`, not by this table — this build stages no package they could run.)
MODULES: Mapping[str, tuple[str, ...]] = {
    "windows-mcp": ("windows_mcp", "serve"),
}

#: The distribution whose presence proves the row can run, per shipped name. The name is the
#: project name as PyPI spells it, which is not the module name above.
PACKAGES: Mapping[str, str] = {
    "windows-mcp": "windows-mcp",
}


def _normalize(dist: str) -> str:
    """A distribution name the way a ``.dist-info`` directory spells it (PEP 503)."""
    return re.sub(r"[-_.]+", "-", dist).lower()


def bundle_roots() -> tuple[Path, ...]:
    """Directories that could hold the staged interpreter.

    The same walk ``browser/discovery.py`` and ``skills/downloads.py`` make, for the same reason:
    a packaged build is a PyInstaller onedir two levels below the bundle root, where
    ``scripts/package.ps1`` staged ``tools/mcp``; a development checkout is found by walking up
    from this file. Written out a third time rather than imported from either of those, because a
    tool-server feature that breaks when the browser subsystem moves is not a feature anyone can
    read an explanation of.
    """
    roots: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        anchor = Path(meipass) if meipass else Path(sys.executable).parent
        roots.append(anchor.parent.parent)
    else:
        here = Path(__file__).resolve().parent
        for _ in range(6):
            here = here.parent
            roots.append(here)
    return tuple(dict.fromkeys(roots))


def python_candidates(roots: tuple[Path, ...] | None = None) -> tuple[Path, ...]:
    """Every interpreter this build would accept, in the order it would take them."""
    base = roots if roots is not None else bundle_roots()
    return tuple(root.joinpath(*BUNDLED_PYTHON) for root in base)


@dataclass(frozen=True)
class BundledEnv:
    """One staged interpreter, and what the packages in it say about themselves."""

    python: Path
    #: The dists this build has an opinion on, as ``<project name> -> <version>``. Absent means
    #: the dist is not installed, which is a different answer from an empty version.
    versions: Mapping[str, str]


def dist_version(site_packages: Path, dist: str) -> str:
    """The version a staged environment carries, read from its ``.dist-info`` directory.

    ``importlib.metadata`` is the obvious way and is wrong here: it reads the *running*
    interpreter's environment, and this build's interpreter is a Python 3.13 sidecar while the
    bundle's is a 3.14 it is looking at from outside. The directory name is the fact, and it is
    the same fact ``scripts/package.ps1`` checks the staged copy against at build time.
    """
    wanted = _normalize(dist)
    try:
        names = sorted(path.name for path in site_packages.iterdir())
    except OSError:
        return ""
    for name in names:
        if not name.endswith(".dist-info"):
            continue
        head, _, version = name[: -len(".dist-info")].rpartition("-")
        if _normalize(head) == wanted:
            return version
    return ""


def environment(roots: tuple[Path, ...] | None = None) -> tuple[BundledEnv | None, str]:
    """The staged interpreter, and a sentence about why there is not one. Never a guess.

    ``roots`` exists for the tests and for a probe that wants to point at a candidate directory
    without pretending it is the running build's own bundle.
    """
    candidates = python_candidates(roots)
    for candidate in candidates:
        if candidate.is_file():
            site = candidate.parent / "Lib" / "site-packages"
            return (
                BundledEnv(
                    python=candidate,
                    versions={
                        dist: version
                        for dist in sorted(set(PACKAGES.values()))
                        if (version := dist_version(site, dist))
                    },
                ),
                "",
            )
    looked = ", ".join(str(path) for path in candidates)
    return None, (
        "no Python environment bundled with this build — looked for "
        f"{'/'.join(BUNDLED_PYTHON)} at: {looked}. Run scripts\\fetch-mcp-env.ps1 and "
        "scripts\\package.ps1 -McpTools to bundle one, or use a uvx command line instead"
    )


@dataclass(frozen=True)
class BundledServer:
    """A shipped default this bundle can start with no network and no package manager."""

    name: str
    command: str
    args: tuple[str, ...]
    #: The version the bundle actually carries, which :func:`bundled_server` has already compared
    #: against the version this build pinned. It is what the panel gets to say the row runs.
    version: str


def bundled_server(
    name: str, required: str, roots: tuple[Path, ...] | None = None
) -> tuple[BundledServer | None, str]:
    """The bundled way to start ``name``, or the reason this bundle cannot start it.

    ``required`` is the version this build pinned — read out of the shipped ``uvx`` line by the
    caller rather than written a second time here, so there is one number per row. A bundle that
    carries anything else is refused: the path is the pin for a ``python -m`` command line
    (``discovery.pin_problem`` has no package name to read in it), so a bundle nobody rebuilt
    after the pin moved would otherwise start a version this build never measured and never
    classified a tool list for.
    """
    module = MODULES.get(name)
    dist = PACKAGES.get(name)
    if module is None or dist is None:
        return None, f"{name}: this build ships no bundled environment for that server name"
    env, problem = environment(roots)
    if env is None:
        return None, problem
    have = env.versions.get(dist, "")
    if not have:
        return None, (
            f"{name}: the bundled environment at {env.python.parent} has no {dist} installed — "
            f"rebuild it with scripts\\fetch-mcp-env.ps1 and scripts\\package.ps1 -McpTools"
        )
    if have != required:
        return None, (
            f"{name}: the bundled environment carries {dist} {have}, and this build pinned "
            f"{required} — the bundle was not rebuilt after the pin moved, so neither line is "
            "used and the row keeps its uvx command line"
        )
    return BundledServer(name, str(env.python), ("-m", *module), have), ""


def bundled_version_problem(name: str, command: str, required: str) -> str | None:
    """Why the bundle a stored row points at cannot run the version this build pinned, or ``None``.

    :func:`bundled_server` refuses to *hand back* a bundled command line whose dist-info disagrees
    with the pin, and that is where the check used to stop. A row already written with a bundled
    path is looked at again only when its interpreter has gone (the repair step in ``own.py``), so
    the ordinary case — the same bundle, updated under the person, or a bundle rebuilt without the
    row ever moving — ran whatever version the folder happened to hold with nothing read from it at
    all. That is the hole the module docstring above promises is closed.

    The environment read here is the one the *row* names, not the one this build would have chosen:
    the row is the claim being tested, and a row pointing somewhere else is somebody's own Python,
    which this file has no opinion about.
    """
    if not is_bundled_command(command) or not required:
        return None
    dist = PACKAGES.get(name)
    if dist is None:
        # Not a server this build ships, so there is no pin to check it against — and a person who
        # points their own server at the bundled interpreter is allowed to, at their own risk.
        return None
    have = dist_version(Path(command).parent / "Lib" / "site-packages", dist)
    if not have:
        return (
            f"{name}: {command} is a bundled interpreter with no {dist} installed in it — the "
            "server was not started, because there is no version here to check against the one "
            f"this build pinned ({required})"
        )
    if have != required:
        return (
            f"{name}: the bundled environment this row points at carries {dist} {have}, and this "
            f"build pinned {required} — the server was not started. The tool list this build "
            f"classified was measured against {required}, and a bundle nobody rebuilt after the "
            "pin moved carries a different one. Rebuild the bundle, or point the row at an "
            "environment you chose yourself."
        )
    return None


#: (ADR-182 grew this module a ``BROWSERS_DIR`` constant and a ``staged_browser_cache()`` finder,
#: and ADR-183 removed them again on 2026-11-14: their only consumer was the stdio child of the
#: bundled ``google-search`` row, retired with the server and the bundled ``playwright``. The
#: ``tools\ms-playwright`` directory itself stays in the bundle — the node wrappers name it
#: through ``PLAYWRIGHT_BROWSERS_PATH`` (precedent older than ADR-182), and Maximus's own browser
#: row is a node server started with ``--executable-path`` into what ``browser/discovery.py``
#: finds there — but nothing in this module needs to name it.)


def is_bundled_command(command: str) -> bool:
    """Whether a stored command line is one this build wrote out of a bundle.

    The shape, not the path: ``mcp_servers.json`` holds the absolute path of the bundle the
    person's build was in when the row was written, and a portable bundle gets moved. That is the
    only thing :func:`maximus.mcp.own.McpServerStore._repair_bundle` needs to know — a row whose
    command ends in ``tools/mcp/python/python.exe`` is this build's own line, and a row that ends
    any other way is somebody's Python and stays exactly where they put it.
    """
    if not command:
        return False
    parts = Path(command).parts
    tail = tuple(part.lower() for part in parts[-len(BUNDLED_PYTHON) :])
    return tail == BUNDLED_PYTHON
