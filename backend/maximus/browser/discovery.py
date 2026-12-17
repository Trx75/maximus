"""Which browser runtime this machine has, and the command line that drives it (ADR-035).

The brief forbids assuming a browser, a node install or a path, so this module looks — and
what it reports is what it found, with the places it looked in the problem lines when it found
nothing. Everything below was measured on the development machine on 2026-10-15:

* the pinned ``@playwright/mcp`` server starts from ``node node_modules/@playwright/mcp/cli.js``
  and advertises 25 tools;
* with **no** browser flag it opens the **chrome channel** — the installed Google Chrome — which
  is why a run here worked before any browser was downloaded;
* ``--browser msedge`` opens Edge, and ``--executable-path <ms-playwright chromium>`` opens a
  Playwright-managed chromium build. Both were driven end to end (navigate, snapshot, close);
* the revision the pinned ``playwright-core`` asks for (``chromium-1247``) is **not** installed
  here, so "the pinned Playwright has a browser" is not a safe assumption on any machine, and a
  build that wanted one would have to carry it — see ``scripts/package.ps1 -BrowserCache``.

Two rules keep this honest:

**A configured path that is not there is a problem line, never a fallback.** Silently opening a
different browser than the one the user named changes what a session means — different profile,
different engine, different rendering — and the shell's ``shell_path`` already follows this rule.

**Nothing is launched here.** This module reads the filesystem. Starting the browser is the MCP
server's job, and it happens when a tool call asks for a page, not when the assistant starts.
"""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import sys
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ..config import AppConfig
from ..mcp.discovery import ServerSpec
from .consent import supports_init_script, write_consent_script
from .scratch import BrowserScratch

log = logging.getLogger("maximus.browser")

#: The name Maximus's own browser server is registered under. It is deliberately the same name
#: the user's own ``~/.claude.json`` entry uses, so Maximus's pinned definition *overrides* that
#: entry (``discover()`` lets Maximus's own servers win) instead of sitting next to it as a
#: second browser. The user's file is never edited — see ``mcp/discovery.py``.
BROWSER_SERVER = "playwright"

#: The package whose entry point runs the server, and the CLI that drives the same session from
#: a terminal. Both are pinned here rather than resolved at launch: a floating version moves the
#: tool list the permission table is written against (ADR-022).
MCP_PACKAGE = "@playwright/mcp"
CLI_PACKAGE = "@playwright/cli"

#: Where the MCP server's entry point lives inside its package, measured from the installed
#: package's own ``bin`` field rather than guessed from a convention. The CLI's entry point is
#: spelled the same way — read from ``@playwright/cli``'s ``bin``, not from a guess — because the
#: two packages name theirs differently and a convention would find one and miss the other.
MCP_ENTRY = "cli.js"
CLI_ENTRY = "playwright-cli.js"

#: ``chromium-<revision>`` directories under a Playwright browser cache.
_CHROMIUM_DIR = re.compile(r"^chromium-(\d+)$")

#: Standard Windows install locations, in the order a person is most likely to have them.
#: Measured present on this machine: Edge at ``Program Files (x86)`` and Chrome at
#: ``Program Files``. These are the *last* candidates, after anything configured and after a
#: Playwright-managed build, because a build Playwright chose for itself matches the pinned
#: library better than whatever the machine happens to have.
_SYSTEM_BROWSERS: dict[str, str] = {
    "msedge": r"Microsoft\Edge\Application\msedge.exe",
    "chrome": r"Google\Chrome\Application\chrome.exe",
}


@dataclass(frozen=True)
class BrowserRuntime:
    """The node process that can run a Playwright MCP server, and the entry point it runs."""

    node: str
    entry: str
    #: How this pair was found: ``configured``, ``bundled`` (this build ships it), ``repo``
    #: (the development checkout's own node_modules) or ``path`` (node on PATH).
    source: str
    #: The version the entry point's own ``package.json`` declares, when it could be read.
    #: ``None`` means it was not readable — and is reported as such rather than guessed.
    version: str | None = None
    #: The version of the ``@playwright/cli`` package found next to the server, or ``None`` when
    #: this machine has no CLI. The CLI is the person's own tool — a headless job from a terminal,
    #: and the thing they reach for when they want the same session without a window — so Maximus
    #: does not run it, it only says whether it is there. Naming it in the same sentence as the
    #: server is what makes "the bundle carries both" checkable from the UI instead of from a
    #: directory listing.
    cli_version: str | None = None

    def describe(self) -> str:
        version = f" {self.version}" if self.version else ""
        cli = f" + {CLI_PACKAGE} {self.cli_version}" if self.cli_version else ", no playwright-cli"
        return f"{MCP_PACKAGE}{version}{cli} via {Path(self.node).name} ({self.source})"


@dataclass(frozen=True)
class BrowserChoice:
    """The browser the server will open, and the flags that say so."""

    #: A short name for the UI: ``chromium``, ``msedge``, ``chrome``.
    label: str
    #: The binary, when this build resolved one itself. ``None`` means the server's own channel
    #: resolution is being used and no path is claimed.
    executable: str | None
    #: The flags handed to the server: ``--executable-path <path>`` or ``--browser <channel>``.
    args: tuple[str, ...]
    #: Where this came from: ``configured``, ``bundled-cache`` (staged inside this build by
    #: ``-BrowserCache``), ``playwright-cache`` (downloaded by Playwright on this machine),
    #: ``system`` (an Edge or Chrome install).
    source: str

    def describe(self) -> str:
        if self.executable:
            return f"{self.label} ({self.executable})"
        return f"{self.label} (channel)"


@dataclass(frozen=True)
class BrowserProbe:
    """What this machine turned out to have, and the command line built from it.

    ``available`` is false when no runtime or no browser was found, and ``problems`` then says
    which of the two is missing and where it looked. That is the whole point of the type: the
    assistant still starts, the browser tools are simply not offered, and the reason is a
    sentence rather than an absence.
    """

    available: bool
    runtime: BrowserRuntime | None = None
    browser: BrowserChoice | None = None
    #: Whether this build was asked to use a browser at all — ``playwright`` named in
    #: ``[mcp].servers``. Kept apart from ``available`` because they are two different answers:
    #: "this machine has a browser I could drive" and "this build will drive one". The head
    #: switch draws itself from the second, so it does not offer to show a window that the
    #: configuration has already ruled out.
    enabled: bool = True
    #: The launch flags for headedness, isolation and output, decided once at startup.
    headed: bool = False
    isolated: bool = True
    output_dir: str = ""
    #: Path of the consent clicker, when this build wrote one. Empty means "not on disk here" —
    #: either the installed server is too old for the flag, or the write failed and said so. The
    #: flag itself is only added when ``headed`` is also true; see ``browser_args``.
    consent_script: str = ""
    problems: tuple[str, ...] = ()

    def server_spec(self) -> ServerSpec | None:
        """The server definition Maximus contributes to discovery, or ``None``.

        Built here rather than in ``mcp/`` because the flags are what this module measured, and
        a second place assembling them is a second place to be wrong about a browser.
        """
        if not self.available or self.runtime is None:
            return None
        args = [self.runtime.entry, *self.browser_args()]
        return ServerSpec(
            name=BROWSER_SERVER,
            command=self.runtime.node,
            args=tuple(args),
            # Not ``maximus``: that name means "the user wrote this in mcp_servers.json", and the
            # difference decides whether the head/headless switch may relaunch this server. See
            # ``mcp/discovery.py``.
            source="browser",
            # The output directory, and not only for tidiness. A ``filename`` argument on a browser
            # tool is resolved against the server's *workspace root*, which is the directory the
            # server was started in — ``workspaceFile`` in ``playwright-core``'s ``coreBundle.js``
            # (``options.cwd``, measured at 66732-66736 in the 0.0.83 bundle), and it is *not*
            # ``--output-dir``, which governs the artefacts the server names for itself. With no
            # ``cwd`` here the child inherited the sidecar's, so on 2026-11-02 a headed search turn
            # wrote ``rrd-snapshot.txt``, ``rrd-prices.txt`` and ``rrd-page.yml`` into ``backend\``,
            # next to the source. The same value is one of the two roots that server's own file
            # guard admits (``checkFile``, same bundle at 66753-66764), so this also takes the
            # source tree off the list of places a browser tool may read and write.
            cwd=self.output_dir,
        )

    def browser_args(self) -> tuple[str, ...]:
        """The flags that decide which browser opens, and whether anyone can see it."""
        flags: list[str] = []
        if self.browser is not None:
            flags.extend(self.browser.args)
        # Measured against the server's own ``--help``: it is headed by default and ``--headless``
        # opts out, so the flag is added when the person asked *not* to watch — the absence of a
        # flag is not a thing to reason about later.
        if not self.headed:
            flags.append("--headless")
        if self.isolated:
            flags.append("--isolated")
        if self.output_dir:
            flags.extend(("--output-dir", self.output_dir))
        # Headed only, on purpose. The person asked for the banners to go away so they could watch
        # the page, and a headless run has nobody watching — so a headless launch stays exactly the
        # command line it was before this existed, and the consent decision is only made in the
        # window someone can see.
        if self.headed and self.consent_script:
            flags.extend(("--init-script", self.consent_script))
        return tuple(flags)


# ---------------------------------------------------------------------------- the runtime


def _package_version(entry: Path) -> str | None:
    """The version the installed package declares, read from its own manifest."""
    manifest = entry.parent / "package.json"
    try:
        data: dict[str, Any] = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    version = data.get("version")
    return str(version) if version else None


def _bundle_roots() -> tuple[Path, ...]:
    """Directories that could hold a bundled or checked-out copy of the server.

    A packaged build is a PyInstaller onedir next to the rest of the bundle, so its tools live
    two levels up from the ``_internal`` directory. A development checkout is found by walking
    up from this file — which is how the same code finds the repo's ``node_modules`` without
    anyone writing the repo's path into a config file.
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


def _package_candidates(
    configured: str, package: str, entry: str
) -> tuple[tuple[Path, str], ...]:
    """Every place one package's entry point could be, with a label for each.

    Shared by the server and the CLI on purpose: they are staged into the same ``tools/``
    directory by the same packaging step, and two lists of places to look is two lists that can
    disagree about where the bundle put things.
    """
    found: list[tuple[Path, str]] = []
    if configured:
        found.append((Path(configured), "configured"))
    for root in _bundle_roots():
        # ``tools/`` is the layout ``scripts/package.ps1 -Browser`` stages into; a bare
        # ``node_modules`` is the development checkout. Both are checked at every root.
        found.append((root / "tools" / "node_modules" / package / entry, "bundled"))
        found.append((root / "node_modules" / package / entry, "repo"))
    return tuple(found)


def _entry_candidates(configured: str) -> tuple[tuple[Path, str], ...]:
    return _package_candidates(configured, MCP_PACKAGE, MCP_ENTRY)


def _cli_entry() -> Path | None:
    """The CLI's entry point on this machine, or ``None`` when it has none.

    Its own function because two questions need the same answer — "is the command-line tool here at
    all" at startup, and "what version is it now" after an install replaced its files (ADR-088) —
    and two lists of places to look is two lists that can disagree.
    """
    for candidate, _label in _package_candidates("", CLI_PACKAGE, CLI_ENTRY):
        if candidate.is_file():
            return candidate
    return None


def find_runtime(config: AppConfig) -> tuple[BrowserRuntime | None, str]:
    """The runtime, and a sentence about why there is not one. Never a guess."""
    entry: Path | None = None
    source = ""
    for candidate, label in _entry_candidates(config.browser.mcp_entry):
        if candidate.is_file():
            entry, source = candidate, label
            break
    if entry is None:
        looked = ", ".join(str(path) for path, _ in _entry_candidates(config.browser.mcp_entry))
        return None, (
            "no Playwright MCP server on this machine — looked for "
            f"{MCP_PACKAGE}/{MCP_ENTRY} at: {looked}. Set [browser].mcp_entry, or run "
            "scripts\\package.ps1 -Browser to bundle one"
        )

    node = config.browser.node_path
    if node and not Path(node).is_file():
        return None, f"[browser].node_path names {node!r}, which is not a file on this machine"
    if not node:
        # A bundled node.exe travels with the staged packages; a development machine has node on
        # PATH. Both are measured here rather than assumed, because a bundle that expected a
        # system node would be a bundle that only works on the machine that built it.
        sibling = entry.parents[3] / "node.exe" if source == "bundled" else None
        node = str(sibling) if sibling is not None and sibling.is_file() else ""
        if not node:
            found = shutil.which("node")
            node = found or ""
    if not node:
        return None, (
            f"found {MCP_PACKAGE} at {entry}, but no node runtime — install Node.js, or set "
            "[browser].node_path to a node.exe"
        )
    # The CLI is looked for, not assumed: a bundle built without `-Browser` has neither, a
    # development checkout has both, and a machine where someone installed the server on its own
    # has one. `describe()` says which of the three this is, so the UI can answer "is the headless
    # command-line tool there?" without anyone running a directory listing.
    cli_entry = _cli_entry()
    cli_version = _package_version(cli_entry) if cli_entry is not None else None
    return (
        BrowserRuntime(
            node=node,
            entry=str(entry),
            source=source,
            version=_package_version(entry),
            cli_version=cli_version,
        ),
        "",
    )


def refresh_runtime(runtime: BrowserRuntime) -> BrowserRuntime:
    """Re-read the versions one installed runtime declares, leaving everything else alone (ADR-088).

    Only the two version numbers move. The node binary, the entry point and how it was found stay
    exactly as they were measured at startup, which is the same rule ``BrowserSession.probe_for``
    applies to the head switch: a relaunch must use the command line this build already has, not a
    second opinion taken mid-session that could pick a different binary and call it the same
    capability. A manifest that cannot be read comes back as ``None`` rather than keeping the old
    number, because after an install the honest answer to "what is installed" is the one this call
    read.
    """
    entry = Path(runtime.entry)
    cli = _cli_entry()
    return replace(
        runtime,
        version=_package_version(entry),
        cli_version=_package_version(cli) if cli is not None else None,
    )


# ----------------------------------------------------------------------------- the browser


def _playwright_cache() -> Path | None:
    """Where Playwright keeps its downloaded browsers, honouring its own override."""
    override = os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
    if override:
        return Path(override)
    local = os.environ.get("LOCALAPPDATA")
    return Path(local) / "ms-playwright" if local else None


def _bundled_caches() -> tuple[Path, ...]:
    """A browser cache staged next to this build, by `scripts/package.ps1 -BrowserCache`.

    Searched *before* the user's own cache, which inverts the order this module uses everywhere
    else. A portable bundle is the one case where "the browser this build was packaged with"
    beats "whatever this machine happens to have": the staged chromium is the one that was driven
    end to end on the machine that built the bundle, and a cache left there by some other
    Playwright version — newer, older, or half-deleted — should not silently change which browser
    a downloaded folder opens.
    """
    return tuple(root / "tools" / "ms-playwright" for root in _bundle_roots())


def _chromium_builds(cache: Path) -> list[tuple[int, Path]]:
    """``(revision, executable)`` for every chromium build in a browser cache, newest first.

    The newest is preferred because it is the one closest to the pinned library, and because a
    cache left by several Playwright versions otherwise resolves by directory order, which is
    whatever the filesystem felt like. A revision whose executable is missing — a partially
    deleted download — is skipped rather than reported as a browser.
    """
    try:
        entries = list(cache.iterdir())
    except OSError:
        return []
    builds: list[tuple[int, Path]] = []
    for entry in entries:
        match = _CHROMIUM_DIR.match(entry.name)
        if not match:
            continue
        executable = entry / "chrome-win64" / "chrome.exe"
        if executable.is_file():
            builds.append((int(match.group(1)), executable))
    return sorted(builds, key=lambda item: item[0], reverse=True)


def _system_browser(label: str) -> Path | None:
    """A standard Windows browser install, from the drive the system lives on."""
    # Windows environment variables are case-insensitive, so the capitalisation here is a
    # spelling rather than a lookup that could miss.
    roots = [
        os.environ.get("PROGRAMFILES(X86)"),
        os.environ.get("PROGRAMFILES"),
        os.environ.get("LOCALAPPDATA"),
    ]
    name = _SYSTEM_BROWSERS.get(label)
    if name is None:
        return None
    for root in roots:
        if not root:
            continue
        candidate = Path(root) / name
        if candidate.is_file():
            return candidate
    return None


def find_browser(config: AppConfig) -> tuple[BrowserChoice | None, str]:
    """Which browser to open, and a sentence about why there is no way to know.

    The order is deliberate: what the user said, then what Playwright downloaded for itself,
    then what the operating system ships. The last two are both measured on this machine, and
    both were driven through the pinned server — the cache build with ``--executable-path``,
    Edge with ``--browser msedge``, and Chrome with nothing at all.
    """
    configured = config.browser.executable_path
    if configured:
        if Path(configured).is_file():
            return (
                BrowserChoice(
                    label=Path(configured).stem,
                    executable=str(configured),
                    args=("--executable-path", str(configured)),
                    source="configured",
                ),
                "",
            )
        return None, f"[browser].executable_path names {configured!r}, which is not a file"

    if config.browser.channel:
        # A channel is the user naming a browser without naming a path; the server resolves it,
        # and this build does not claim to know which binary that turned out to be.
        return (
            BrowserChoice(
                label=config.browser.channel,
                executable=None,
                args=("--browser", config.browser.channel),
                source="configured",
            ),
            "",
        )

    caches: list[tuple[Path, str]] = [
        (path, "bundled-cache") for path in _bundled_caches() if path.is_dir()
    ]
    user_cache = _playwright_cache()
    if user_cache is not None:
        caches.append((user_cache, "playwright-cache"))
    for cache, source in dict.fromkeys(caches):
        builds = _chromium_builds(cache)
        if builds:
            revision, executable = builds[0]
            return (
                BrowserChoice(
                    label=f"chromium-{revision}",
                    executable=str(executable),
                    args=("--executable-path", str(executable)),
                    source=source,
                ),
                "",
            )

    for label in ("msedge", "chrome"):
        found = _system_browser(label)
        if found is not None:
            return (
                BrowserChoice(
                    label=label,
                    executable=str(found),
                    args=("--browser", label),
                    source="system",
                ),
                "",
            )

    searched = "; ".join(
        f"{path} (no chromium build)" if path.is_dir() else str(path) for path, _ in caches
    )
    return None, (
        "no browser on this machine — looked at [browser].executable_path, [browser].channel, "
        f"the browser caches ({searched or 'none found'}), and the standard Edge and Chrome "
        "install paths. Set [browser].executable_path, or run scripts\\package.ps1 -BrowserCache "
        "to bundle one"
    )


# ---------------------------------------------------------------------------- assembly


def probe_browser(config: AppConfig) -> BrowserProbe:
    """Look once, at startup, and answer with what is there.

    Cheap by design: a handful of ``is_file()`` calls and one small JSON read. It runs before
    the model is asked anything, so the first ``session.hello`` can already say which browser
    this build will use and what it will look like when it does.
    """
    problems: list[str] = []
    runtime, problem = find_runtime(config)
    if runtime is None:
        problems.append(problem)
    browser, problem = find_browser(config)
    if browser is None:
        problems.append(problem)

    available = runtime is not None and browser is not None
    output_dir = str(config.browser_output_dir)
    consent_script = ""
    if available:
        assert runtime is not None  # narrowed by `available`
        directory_ready = True
        try:
            Path(output_dir).mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            # Screenshots have somewhere to go or the server's own tool call fails later with a
            # message nobody can act on. A directory that cannot be created is said now.
            problems.append(f"could not create the browser output directory {output_dir}: {exc}")
            directory_ready = False
        # Written whether or not this build starts visible. The head switch is live, and the
        # relaunch it triggers is built from this same probe (``browser/session.py``), so a flag
        # naming a file that was never written would be a browser that fails to start.
        if directory_ready:
            # Empty the directory before anything is pointed at it. The files in here are what a
            # browser tool saved while a conversation was running — a page's text, a snapshot — and
            # the conversations that asked for them may be days gone. They are removed when a
            # conversation ends and when it is deleted (``store/conversations.py``); this is the
            # branch for the process that was killed before either happened. Done here rather than
            # in an entry point, because this is the code that hands the directory to a server as
            # its output directory and its working directory, and the invariant "it is empty when a
            # server starts using it" belongs next to the hand-over. ``consent.js`` survives: it is
            # not output, and the flag below names it.
            BrowserScratch(Path(output_dir)).sweep()
        if config.browser.accept_consent and directory_ready:
            if supports_init_script(runtime.version):
                consent_script = write_consent_script(Path(output_dir))
            else:
                log.info(
                    "browser: %s does not take --init-script, so consent banners stay on screen",
                    runtime.version or "a runtime with an unreadable version",
                )

    probe = BrowserProbe(
        available=available,
        runtime=runtime,
        browser=browser,
        enabled=BROWSER_SERVER in config.mcp.servers,
        headed=config.session.headed,
        isolated=config.browser.isolated,
        output_dir=output_dir,
        consent_script=consent_script,
        problems=tuple(problems),
    )
    if available:
        assert runtime is not None and browser is not None  # narrowed by `available`
        log.info(
            "browser: %s, %s, %s",
            runtime.describe(),
            browser.describe(),
            "windows will be visible" if probe.headed else "headless",
        )
        if probe.headed and probe.consent_script:
            # Named by path, because the file is the decision: a person who wants to know what this
            # build clicks on their behalf can open the path the log gives them and read it.
            log.info(
                "browser: consent banners will be accepted in visible windows: %s",
                probe.consent_script,
            )
        if not probe.enabled:
            # Worth one line, because the head switch will still be on screen for the shell and a
            # person who flips it expecting a browser window needs to find this sentence in the
            # log rather than infer it from an absence.
            log.info(
                "browser: %s is not in [mcp].servers, so no browser window will appear whatever "
                "the head switch says",
                BROWSER_SERVER,
            )
    else:
        for line in problems:
            log.warning("browser: %s", line)
    return probe
