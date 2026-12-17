"""What one "check for a newer release" click is allowed to do (ADR-088).

The panel's update control asks two questions, and the two have very different blast radii. *Is
there a newer release* is one HTTP GET to the package index that owns the row's pin
(``mcp/releases.py``). *Take it* is a write. There are exactly two writes this module may make, and
both are named here rather than discovered by reading the code:

1. **One argument of one command line, in this app's own definitions file.**
   ``McpServerStore.repin`` replaces the version tag on the package a runner was told to fetch and
   nothing else — not the package name, not the runner, not the other arguments, not the
   ``--with=`` pins it carries beside the package — the retired shipped ``google-search`` row had
   two of those and a hand-written row can still carry the shape (ADR-075, ADR-182). The new tag
   goes back through the entry's own ``pin_problem`` before anything is written, so the update
   control is not a way around ADR-022.
2. **An ``npm install`` into the package tree the built-in browser row was read out of.** That row
   has no definition to rewrite: its command line is ``node <path>/cli.js``, assembled at startup
   from what the machine had (ADR-035). It is the one row where "take it" means running a package
   installer, and the guards on it are below.

Nothing else changes. No tool is added, no permission is granted, no configuration file that grants
reach is touched — ``~/.claude.json`` and ``.mcp.json`` stay read-only, and a row found in one of
them is refused here rather than edited. When a restarted server advertises a different tool list,
``mcp/registry.py`` classifies it again from scratch, so a name nobody has classified is not offered
by the new version either (ADR-022, ADR-082); the per-tool vetoes are keyed by name and survive.

**The five outcomes** are the answer the panel branches on, and each one is something a person can
act on. ``current`` exists because "there was nothing to do" and "nothing happened" are different
sentences, and the first is the common case on a machine that has not changed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from weakref import WeakKeyDictionary

from ..process_guard import kill_process_tree
from . import bundled
from .bundled import bundled_server
from .discovery import ServerSpec, package_spec_of
from .lifecycle import ServerController
from .own import McpServerStore, required_version
from .releases import Newest, Package, compare, newest, package_of

log = logging.getLogger("maximus.mcp")

UPDATED = "updated"
CURRENT = "current"
UNCHANGED = "unchanged"
REFUSED = "refused"
UNAVAILABLE = "unavailable"

#: The whole vocabulary the panel knows. A sixth word would be a state with no sentence in front of
#: it, which is why ``app/src/components/McpPanel.test.tsx`` and ``tests/test_mcp_update.py`` both
#: pin this set: the two lists are in different languages and nothing else keeps them together.
OUTCOMES = frozenset({UPDATED, CURRENT, UNCHANGED, REFUSED, UNAVAILABLE})

#: The three things a comparison can come to. Not on the wire — an internal word for the one
#: judgement both paths share, so the sentence each of them writes can differ while the decision
#: cannot.
TAKE = "take"
KEEP = "keep"
UNKNOWN = "unknown"

#: npm, told to install exactly one version and to run nothing of what it fetched.
#:
#: ``--save-exact`` keeps the manifest in the shape the pin rule reads: measured 2026-10-24 in a
#: scratch directory, the flag wrote ``"ms": "2.1.3"`` and not ``"^2.1.3"``.
#:
#: ``--ignore-scripts`` is the one that matters for trust. A package's ``preinstall`` and
#: ``postinstall`` run arbitrary code at install time, and Playwright's own installs a browser —
#: 437 MB (``scripts/package.ps1 -BrowserCache``, measured 2026-10-15) — which a person who clicked
#: "update the tool" did not ask for. What the flag does *not* buy is worth saying plainly: npm
#: still fetches and unpacks whatever the index serves at that version, and that code runs the
#: moment the server starts. The guard on that side is ``mcp/registry.py``, which offers no tool
#: whose name has not been classified by hand, and a version change does not weaken it.
NPM_INSTALL = ("install", "--save-exact", "--ignore-scripts", "--no-audit", "--no-fund")

#: An install is a download and an unpack, and the alternative to a bound is a click that never
#: comes back. Generous on purpose: one small package took 2 s in the scratch directory measured
#: 2026-10-24, and a package index having a bad day should produce a sentence, not a spinner.
INSTALL_TIMEOUT_S = 180.0


@dataclass(frozen=True)
class UpdateResult:
    """One click's whole answer, before it becomes a frame.

    ``applied`` is the same three words as ``McpSurface.applied`` for the same reason: a version
    written into a file is not a server that restarted, and the panel has to say which it did.
    """

    name: str
    outcome: str
    package: str = ""
    latest: str = ""
    detail: str = ""
    index: str = ""
    applied: str = ""
    took_ms: float = 0.0


@dataclass(frozen=True)
class InstalledPackage:
    """One npm package this build has installed, as its own manifest says."""

    name: str
    version: str


@dataclass(frozen=True)
class BrowserRow:
    """The built-in browser row, as the caller's browser layer describes it.

    A record rather than an import of ``maximus.browser``: ``browser/`` already depends on ``mcp/``
    (its command line is built from ``mcp.discovery.ServerSpec``), and importing back the other way
    would fuse the two packages into one unit. The caller already holds a ``BrowserRuntime`` and the
    package names; these are the fields this decision reads off them. The names are this build's own
    constants (``MCP_PACKAGE``, ``CLI_PACKAGE``), never text off the socket — the socket carries
    only a row name.
    """

    entry: str
    source: str
    packages: tuple[InstalledPackage, ...] = ()


def _result(
    name: str,
    outcome: str,
    *,
    package: str = "",
    latest: str = "",
    detail: str = "",
    index: str = "",
    applied: str = "",
    took_ms: float = 0.0,
) -> UpdateResult:
    if outcome not in OUTCOMES:  # pragma: no cover - a typo here is a frame the UI has no words for
        raise ValueError(f"unknown update outcome {outcome!r}")
    return UpdateResult(
        name=name,
        outcome=outcome,
        package=package,
        latest=latest,
        detail=detail,
        index=index,
        applied=applied,
        took_ms=took_ms,
    )


def _verdict(latest: str, current: str) -> str:
    """Whether the index's answer should replace what is installed.

    The one judgement both paths share. ``UNKNOWN`` is an answer rather than a shrug: a version this
    build cannot order against the installed one must leave the row alone and say so, because a sort
    that happened to like the other string is not a reason to move a pin.
    """
    if not current:
        # Nothing installed to compare against. For a package row that means the row is unpinned,
        # which ADR-022 already refuses to start it — the index's newest is the remedy, not a risk.
        return TAKE
    order = compare(latest, current)
    if order is None:
        return UNKNOWN
    return TAKE if order > 0 else KEEP


#: One update at a time, per event loop.
#:
#: Commands run on their own tasks (``server/app.py::_spawn``), so two clicks can be in flight at
#: once, and the panel's disabled button is a courtesy rather than a guard: a second window, or a
#: second row pressed while the first is still out, reaches here anyway. Two ``repin`` calls read
#: the same snapshot of the definitions file and the later write loses the earlier one; two installs
#: into one ``node_modules`` tree is worse than that. The wait a queue can cost is bounded by
#: ``INSTALL_TIMEOUT_S``, and an update is not a control anyone presses in bulk.
#:
#: Keyed by loop rather than built at import, because an ``asyncio.Lock`` binds itself to the first
#: loop it is used on and raises ``RuntimeError`` on any other: a module-level one would belong to
#: whichever loop happened to touch this module first, which is a different failure in the test
#: suite than in the app. This build runs one loop (``server/app.py``), so the queue is
#: process-wide in practice; a second loop in one process would have its own queue, and nothing in
#: this build creates one.
_SERIALS: WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = WeakKeyDictionary()


def _serial() -> asyncio.Lock:
    loop = asyncio.get_running_loop()
    lock = _SERIALS.get(loop)
    if lock is None:
        lock = _SERIALS[loop] = asyncio.Lock()
    return lock


async def update_server(
    name: str,
    *,
    store: McpServerStore,
    mcp: ServerController | None,
    clock: Callable[[], float] = time.monotonic,
) -> UpdateResult:
    """Check one definition this build owns against its index, and move its pin if there is newer.

    The row's own package spec is what is checked, because that is the argument the runner fetches
    and the argument the pin rule reads. A row whose command is an executable path has no release to
    name and is refused: the path *is* its pin.
    """
    async with _serial():
        return await _owned(name, store=store, mcp=mcp, clock=clock)


async def _owned(
    name: str,
    *,
    store: McpServerStore,
    mcp: ServerController | None,
    clock: Callable[[], float],
) -> UpdateResult:
    started = clock()
    entry = store.get(name)
    if entry is None:
        return _result(
            name,
            REFUSED,
            detail=(
                f"no server named {name!r} is defined in {store.path.name} — a server found in "
                "another tool's configuration is updated in that file, not here"
            ),
            took_ms=_took(started, clock),
        )
    spec = entry.spec()
    package = package_of(spec)
    if package is None:
        # Two different reasons for the same refusal, and the panel should hear the one that
        # applies. A row started out of the environment this build shipped (ADR-095) does have a
        # version — the bundle carries one, and it is readable — it just is not a version an index
        # can be asked about, because nothing on this machine fetches packages. Saying "the path is
        # what pins it" to that row is true and useless; naming the version and the file that
        # decides it is what the person can act on.
        found, _ = bundled_server(name, required_version(name))
        if found is not None:
            return _result(
                name,
                REFUSED,
                package=f"{bundled.PACKAGES.get(name, name)}=={found.version}",
                detail=(
                    f"{name} runs {found.version} out of the Python environment this build "
                    "shipped (tools\\mcp\\python), not out of a package index — there is no "
                    "release to update to here. The bundle is what pins it: "
                    "backend\\requirements-mcp.txt is the file that decides that version, and "
                    "scripts\\package.ps1 -McpTools is the command that rebuilds it."
                ),
                took_ms=_took(started, clock),
            )
        return _result(
            name,
            REFUSED,
            detail=(
                f"{name} runs `{spec.command} {' '.join(spec.args)}`, which starts an executable "
                "rather than fetching a package — there is no release of it for this build to "
                "name, because the path is what pins it"
            ),
            took_ms=_took(started, clock),
        )

    answer = await newest(package)
    # The argument exactly as the definitions file writes it, not re-spelled. An npm row pins
    # ``pkg@1.2.3`` and a uvx row pins ``pkg==1.2.3``; the row on screen already shows this same
    # string (``__main__.py`` reads it with the same call), and the browser path sends its own
    # spelling too. A field that rewrote the separator would put two spellings of one row in one
    # window, which is how a version string stops being checkable against the file.
    pinned = package_spec_of(spec) or package.name
    if answer.error:
        return _result(
            name,
            UNAVAILABLE,
            package=pinned,
            latest="",
            index=package.ecosystem,
            detail=_index_failed(package, answer),
            took_ms=_took(started, clock),
        )

    verdict = _verdict(answer.version, package.current)
    if verdict == UNKNOWN:
        return _result(
            name,
            UNCHANGED,
            package=pinned,
            latest=answer.version,
            index=package.ecosystem,
            detail=(
                f"the {package.ecosystem} index names {answer.version} and this row is pinned to "
                f"{package.current}, which this build cannot order against it — the pin was left "
                "where it is"
            ),
            took_ms=_took(started, clock),
        )
    if verdict == KEEP:
        return _result(
            name,
            CURRENT,
            package=pinned,
            latest=answer.version,
            index=package.ecosystem,
            detail=(
                f"{package.name} {package.current} is the newest release the {package.ecosystem} "
                "index names — nothing was changed, because there was nothing to change"
            ),
            took_ms=_took(started, clock),
        )

    try:
        updated = store.repin(name, answer.version)
    except Exception as exc:  # ``McpStoreError`` and anything the file write itself raises
        # The pin rule refusing the index's answer is the designed case here: an index that names
        # ``latest`` or ``1.2.x`` meets the same rule a hand-typed floating pin meets.
        log.warning("mcp update: %s was not written — %s", name, exc)
        return _result(
            name,
            REFUSED,
            package=pinned,
            latest=answer.version,
            index=package.ecosystem,
            detail=str(exc),
            took_ms=_took(started, clock),
        )

    moved = f"{package.name} {package.current or '(unpinned)'} → {answer.version}"
    if not updated.enabled:
        return _result(
            name,
            UPDATED,
            package=pinned,
            latest=answer.version,
            index=package.ecosystem,
            applied="restart",
            detail=(
                f"{moved} in {store.path.name}. The row is switched off, so nothing was started; "
                "switching it on starts the new version"
            ),
            took_ms=_took(started, clock),
        )
    problem = await _restart(mcp, updated.spec())
    if problem:
        return _result(
            name,
            UPDATED,
            package=pinned,
            latest=answer.version,
            index=package.ecosystem,
            applied="restart",
            detail=f"{moved} in {store.path.name}, but the server did not come back: {problem}",
            took_ms=_took(started, clock),
        )
    return _result(
        name,
        UPDATED,
        package=pinned,
        latest=answer.version,
        index=package.ecosystem,
        applied="live",
        detail=f"{moved} in {store.path.name}, and the server was restarted on it",
        took_ms=_took(started, clock),
    )


async def update_browser(
    name: str,
    *,
    store: McpServerStore,
    mcp: ServerController | None,
    row: BrowserRow,
    clock: Callable[[], float] = time.monotonic,
) -> UpdateResult:
    """Update the built-in browser row by installing newer packages into the tree it came from.

    Six checks run before anything is fetched, and each one stops the click rather than working
    around it:

    * **no browser runtime** — this process has no browser row at all, so there is nothing to name.
    * **``configured``** — ``[browser].mcp_entry`` pointed this build at an install the person made.
      Writing into a directory this build did not create is not what an update button means.
    * **no ``node_modules`` ancestor** — there is no package tree here to install into.
    * **no ``package.json`` beside it** — measured 2026-10-24: run from a directory with no
      manifest, npm walks *up* to the nearest project and installs there. An install started in a
      bare ``tools/`` directory would have written next to the bundle rather than inside it, so a
      tree that is not an npm project is refused. (A staged bundle is exactly that: ``package.ps1``
      copies ``node_modules`` and writes no manifest, which is the other half of why a bundle is
      updated by rebuilding it.)
    * **no npm** — a bundle carries ``node.exe`` and nothing else, so there is no installer to ask.
    * **the row's packages cannot be named** — an install needs a package name, and guessing one
      from the entry path would be a write to a directory chosen by string matching.

    Afterwards the installed version is read back out of the tree rather than taken from npm's exit
    code, and only a version that came back matching is claimed. A row that is switched off or
    removed still gets its files updated, because that is what the click asked for, but nothing is
    started: a removed row whose process comes back is the state ADR-081 exists to prevent.
    """
    async with _serial():
        return await _browser(name, store=store, mcp=mcp, row=row, clock=clock)


async def _browser(
    name: str,
    *,
    store: McpServerStore,
    mcp: ServerController | None,
    row: BrowserRow,
    clock: Callable[[], float],
) -> UpdateResult:
    started = clock()
    if not row.entry:
        return _result(
            name,
            REFUSED,
            detail=(
                "this build has no browser runtime installed, so there is nothing here to update"
            ),
            took_ms=_took(started, clock),
        )
    if row.source == "configured":
        return _result(
            name,
            REFUSED,
            detail=(
                f"the browser server runs {row.entry}, which [browser].mcp_entry named — an "
                "install you made, and this build does not write into a directory it did not "
                "stage. Update it yourself, or clear the setting and let this build use the copy "
                "it staged"
            ),
            took_ms=_took(started, clock),
        )
    root = _install_root(Path(row.entry))
    if root is None:
        return _result(
            name,
            REFUSED,
            detail=(
                f"{row.entry} is not inside a node_modules directory, so there is no package tree "
                "here for an installer to write into"
            ),
            took_ms=_took(started, clock),
        )
    if not (root / "package.json").is_file():
        return _result(
            name,
            REFUSED,
            detail=(
                f"{root} holds the node_modules this build reads but no package.json, so it is not "
                "an npm project — and npm installs into the nearest project *above* the one it was "
                "run from (measured 2026-10-24), which would be outside this build. A staged "
                "bundle is updated by rebuilding it: scripts\\package.ps1 -Browser"
            ),
            took_ms=_took(started, clock),
        )
    npm = shutil.which("npm")
    if npm is None:
        return _result(
            name,
            UNAVAILABLE,
            detail=(
                "this build carries its browser tooling as files staged next to it, and there is "
                "no npm on this machine to fetch a newer one — rebuild the bundle with "
                "scripts\\package.ps1 -Browser"
            ),
            took_ms=_took(started, clock),
        )
    if not row.packages:
        return _result(
            name,
            REFUSED,
            detail="this build cannot say which packages its browser row runs, so it cannot name a "
            "newer one",
            took_ms=_took(started, clock),
        )

    behind: list[tuple[InstalledPackage, str]] = []
    seen: list[str] = []
    for installed in row.packages:
        package = Package(name=installed.name, ecosystem="npm", current=installed.version)
        answer = await newest(package)
        if answer.error:
            return _result(
                name,
                UNAVAILABLE,
                package=f"{installed.name}@{installed.version}",
                index="npm",
                detail=_index_failed(package, answer),
                took_ms=_took(started, clock),
            )
        verdict = _verdict(answer.version, installed.version)
        if verdict == UNKNOWN:
            return _result(
                name,
                UNCHANGED,
                package=f"{installed.name}@{installed.version}",
                latest=answer.version,
                index="npm",
                detail=(
                    f"this row runs {installed.name} {installed.version} and npm names "
                    f"{answer.version}, which this build cannot order against it — nothing was "
                    "installed"
                ),
                took_ms=_took(started, clock),
            )
        seen.append(f"{installed.name} {installed.version} (npm names {answer.version})")
        if verdict == TAKE:
            behind.append((installed, answer.version))

    if not behind:
        return _result(
            name,
            CURRENT,
            package="; ".join(seen),
            index="npm",
            detail=(
                "already the newest releases npm names: " + "; ".join(seen) + " — nothing was "
                "changed, because there was nothing to change"
            ),
            took_ms=_took(started, clock),
        )

    specs = [f"{installed.name}@{version}" for installed, version in behind]
    problem = await install_packages(npm, root, specs)
    if problem:
        return _result(
            name,
            UNAVAILABLE,
            package=", ".join(specs),
            index="npm",
            detail=problem,
            took_ms=_took(started, clock),
        )

    moved: list[str] = []
    for installed, version in behind:
        now = _installed_version(root, installed.name)
        if now != version:
            # npm exited 0 and the tree says otherwise — a lock file, a cache, an ``overrides``
            # entry. The panel is not told about a version this build did not read.
            return _result(
                name,
                UNCHANGED,
                package=", ".join(specs),
                latest=", ".join(version for _installed, version in behind),
                index="npm",
                detail=(
                    f"npm reported success and {installed.name} still reads "
                    f"{now or 'no version at all'} in its own manifest, not the {version} it was "
                    "asked for — nothing was restarted"
                ),
                took_ms=_took(started, clock),
            )
        moved.append(f"{installed.name} {installed.version} → {version}")

    detail = "installed " + "; ".join(moved) + f" into {root}"
    if store.is_dismissed(name):
        return _result(
            name,
            UPDATED,
            index="npm",
            applied="restart",
            detail=detail
            + f" — the {name} row is removed from the panel, so nothing was started; bring it back "
            "and it runs the new version",
            took_ms=_took(started, clock),
        )
    if store.is_disabled(name):
        return _result(
            name,
            UPDATED,
            index="npm",
            applied="restart",
            detail=detail + " — the row is switched off, so switching it on starts the new version",
            took_ms=_took(started, clock),
        )
    spec = mcp.spec_for(name) if mcp is not None else None
    if spec is None:
        return _result(
            name,
            UPDATED,
            index="npm",
            applied="restart",
            detail=detail
            + " — the browser server is not running in this process, so the next one runs the new "
            "version",
            took_ms=_took(started, clock),
        )
    # The command line does not change: the entry point is a path, and the install replaced the
    # files behind that path. So the restart is the same spec the server is already on, which is
    # also what keeps a ``--headless`` flag decided by the head switch from being rewritten here.
    problem = await _restart(mcp, spec)
    if problem:
        return _result(
            name,
            UPDATED,
            index="npm",
            applied="restart",
            detail=f"{detail}, but the browser server did not come back: {problem}",
            took_ms=_took(started, clock),
        )
    return _result(
        name,
        UPDATED,
        index="npm",
        applied="live",
        detail=f"{detail}, and the browser server was restarted on it",
        took_ms=_took(started, clock),
    )


async def _kill_tree(process: asyncio.subprocess.Process) -> bool:
    """Stop the whole tree ``process`` started, and report whether the tree kill is what ran.

    The body moved to ``process_guard.kill_process_tree`` when the skills fetcher needed the
    same kill for the same reason — a timeout that leaves a ``git`` cloning into a directory
    the caller then deletes is one defect with two homegrown fixes. The name stays, and
    stays the one thing its callers and tests call.
    """
    return await kill_process_tree(process)


async def install_packages(npm: str, root: Path, specs: Sequence[str]) -> str:
    """Run one npm install in ``root``. Returns "" or the sentence for the panel. Never raises."""
    argv = (npm, *NPM_INSTALL, *specs)
    log.info("mcp update: running %s in %s", " ".join(argv[1:]), root)
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            cwd=str(root),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        return f"npm could not be started ({type(exc).__name__}: {exc})"
    try:
        _stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=INSTALL_TIMEOUT_S)
    except TimeoutError:  # ``asyncio.TimeoutError`` is this class since 3.11
        # The tree, not the child. `npm` resolves to `npm.CMD` on Windows — this module's own
        # sibling in `client.py` opens by saying what that means — so the pid this started is
        # `cmd.exe`, and `process.kill()` stops the batch wrapper while the `node.exe` npm launched
        # keeps writing into `root\node_modules`. The panel would read "the install was stopped"
        # over a tree that is still being written, and the next start or the next click would run
        # against it. `shell/service.py` states the rule this follows: killing the process the shell
        # started "leaves whatever the command launched running with nobody responsible for it".
        killed = await _kill_tree(process)
        await process.communicate()
        return (
            f"npm did not finish within {INSTALL_TIMEOUT_S:.0f} s and "
            f"{'its whole process tree was stopped' if killed else 'was stopped'} — nothing was "
            "restarted, and the tree may be half written"
        )
    if process.returncode != 0:
        # npm's own words are the only place the reason is written down. Shortened, because its
        # failure output ends in a stack trace and an ``npm help`` footer that say nothing new.
        text = " ".join(stderr.decode(errors="replace").split())
        return f"npm stopped with exit {process.returncode}" + (f": {text[:400]}" if text else "")
    return ""


async def _restart(mcp: ServerController | None, spec: ServerSpec) -> str:
    """Restart one server, and turn a dead owner task into a sentence rather than an exception.

    The same rule ``server/app.py::_start_process`` carries: the change is already on disk by the
    time this runs, so a fault here must cost the person an explanation, not the answer to the click
    they made.
    """
    if mcp is None:
        return "this process has no tool servers running"
    try:
        return await mcp.restart(spec)
    except Exception as exc:  # the owner task can be gone; the version has still moved
        log.warning("mcp update: could not restart %s: %s", spec.name, exc)
        return f"the server could not be restarted ({type(exc).__name__}: {exc})"


def _index_failed(package: Package, answer: Newest) -> str:
    """One index's failure, in the words a person can act on."""
    named = f"{package.ecosystem} index"
    if answer.detail:
        named = f"{named} ({answer.detail})"
    return f"the {named} did not answer for {package.name} — nothing was changed"


def _install_root(entry: Path) -> Path | None:
    """The directory whose ``node_modules`` this entry point was read out of.

    Walked rather than counted: a scoped package sits two levels below ``node_modules``
    (``node_modules/@playwright/mcp/cli.js``), so a fixed count would be a fact about the layout of
    one package at one version.
    """
    for parent in entry.parents:
        if parent.name == "node_modules":
            return parent.parent
    return None


def _installed_version(root: Path, name: str) -> str:
    """What the installed package's own manifest says, read after the install.

    ``name`` is one of this build's own package constants, never text from the socket, so it is a
    relative package directory and not something to be sanitised.
    """
    manifest = root / "node_modules" / name / "package.json"
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    version = data.get("version")
    return str(version) if version else ""


def _took(started: float, clock: Callable[[], float]) -> float:
    return round((clock() - started) * 1000.0, 1)
