"""The browser this build can drive, and what the head switch does about it (ADR-035).

Every claim here is a claim that was measured on the development machine before it was written,
and the point of pinning it is that the assumptions are the opposite of the obvious ones:

* the pinned ``@playwright/mcp`` server is **headed by default** — ``--headless`` is the opt-out,
  so "headless" has to be a flag on the command line and never an absence to reason about later;
* the revision the pinned ``playwright-core`` asks for is **not installed** on this machine, so a
  build that wanted a Playwright-managed browser would have to carry one;
* a configured browser path that is not there is a **problem line**, never a quiet switch to
  whichever browser is installed — the same rule the shell's ``path`` already follows;
* the newest chromium in a browser cache wins, and a revision whose executable is missing (a
  half-deleted download) is not a browser at all;
* and headedness is decided when the server **launches the browser**, so the switch is live for a
  shell console and live for a browser window only through a relaunch. The asymmetry is reported,
  not hidden.

Nothing here starts a browser. The probe reads the filesystem, and the relaunch tests hand the
session a stub owner so the command line can be inspected without a subprocess. One thing does run
a subprocess: the consent clicker is JavaScript, so what it decides is tested by evaluating the
shipped script in node against a pretend page (``fixtures/consent/clicker-dom.mjs``) — a page, not a
browser, and it opens no window and reaches no site.

The stop tests (ADR-140) are the same bargain in the other direction: they pin which server gets
asked, which tool it is asked for, and what happens when it does not answer, against a two-method
stub. That the call really does end the pages, and that the server starts a browser again
afterwards, is a claim about a real browser and is measured by ``scripts/browser-stop-probe.py``.
"""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from maximus.browser import BrowserProbe, BrowserSession, probe_browser
from maximus.browser import discovery as browser_discovery
from maximus.browser.consent import CONSENT_FILENAME, CONSENT_SCRIPT, supports_init_script
from maximus.browser.discovery import (
    BROWSER_SERVER,
    BrowserChoice,
    BrowserRuntime,
    find_browser,
    find_runtime,
)
from maximus.browser.scratch import _READ_BYTES, EXCERPT_CHARS, BrowserScratch
from maximus.browser.stop import CLOSE_TOOL, STOP_TIMEOUT_S, BrowserStop
from maximus.config import AppConfig, load_config
from maximus.mcp.discovery import ServerSpec, Source
from maximus.server.app import _rehead_browser
from maximus.server.bus import EventBus

# --------------------------------------------------------------------------- the machine


def config_at(tmp_path: Path, **env: str) -> AppConfig:
    """A configuration rooted in a temporary data directory, with the env a launcher would set."""
    return load_config(
        tmp_path / "absent.toml", env={"MAXIMUS_DATA_DIR": str(tmp_path), **env}
    )


def chromium_at(cache: Path, revision: int, *, installed: bool = True) -> Path:
    """A browser-cache entry, optionally missing its executable the way a partial download does."""
    executable = cache / f"chromium-{revision}" / "chrome-win64" / "chrome.exe"
    executable.parent.mkdir(parents=True, exist_ok=True)
    if installed:
        executable.write_text("", encoding="utf-8")
    return executable


def test_the_newest_chromium_build_in_the_cache_is_the_one_chosen(tmp_path: Path, monkeypatch):
    """Newest, and a half-deleted download is skipped rather than offered.

    A cache left by several Playwright versions otherwise resolves by directory order, which is
    whatever the filesystem felt like — and a revision with no ``chrome.exe`` is a directory, not
    a browser.
    """
    chromium_at(tmp_path, 999)
    chromium_at(tmp_path, 1248)
    chromium_at(tmp_path, 1000, installed=False)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path))

    choice, problem = find_browser(config_at(tmp_path))

    assert problem == ""
    assert choice is not None
    assert choice.label == "chromium-1248"
    assert choice.source == "playwright-cache"
    expected = tmp_path / "chromium-1248" / "chrome-win64" / "chrome.exe"
    assert choice.args == ("--executable-path", str(expected))


def test_a_configured_browser_that_is_not_there_is_a_problem_not_a_fallback(
    tmp_path: Path, monkeypatch
):
    """The no-fallback rule, applied to a browser.

    Silently opening a different browser than the one named changes what a session means —
    different profile, different engine, different rendering — so the answer is a sentence with
    the bad path in it. The install roots are redirected to an empty directory so that "nothing
    found" is reachable on a machine that does have Edge.
    """
    missing = tmp_path / "firefox.exe"
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "empty-cache"))
    for root in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        monkeypatch.setenv(root, str(tmp_path / "no-installs-here"))

    choice, problem = find_browser(config_at(tmp_path, MAXIMUS_BROWSER_PATH=str(missing)))

    assert choice is None
    assert "not a file" in problem
    assert "executable_path" in problem and missing.name in problem


def test_nothing_at_all_names_every_place_it_looked(tmp_path: Path, monkeypatch):
    """An unavailable browser is a report, not an absence.

    The assistant still starts and the browser tools are simply not offered — which is only
    distinguishable from a bug if the surface says where it looked.
    """
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "empty-cache"))
    for root in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        monkeypatch.setenv(root, str(tmp_path / "no-installs-here"))

    choice, problem = find_browser(config_at(tmp_path))

    assert choice is None
    assert "empty-cache" in problem
    assert "executable_path" in problem and "channel" in problem


def test_a_channel_is_a_channel_and_no_binary_is_claimed(tmp_path: Path):
    """``[browser].channel`` lets the server resolve its own browser.

    This build reports the channel it passed and does not claim to know which binary that turned
    out to be — a path here would be a guess wearing a measurement.
    """
    choice, problem = find_browser(config_at(tmp_path, MAXIMUS_BROWSER_CHANNEL="msedge"))

    assert problem == ""
    assert choice is not None
    assert choice.args == ("--browser", "msedge")
    assert choice.executable is None
    assert choice.describe() == "msedge (channel)"


def test_a_bundled_server_is_found_next_to_the_node_it_ships_with(
    tmp_path: Path, monkeypatch
):
    """The layout ``scripts/package.ps1 -Browser`` stages, pinned from the reader's side.

    The packaging script and the probe agree on ``tools/node_modules/@playwright/mcp/cli.js`` and
    ``tools/node.exe`` with no shared constant, which is exactly the kind of contract that drifts.
    The bundled ``node.exe`` is preferred over whatever is on PATH, because a portable bundle that
    expected a system node would only work on the machine that built it.
    """
    entry = tmp_path / "tools" / "node_modules" / "@playwright" / "mcp" / "cli.js"
    entry.parent.mkdir(parents=True)
    entry.write_text("// stub\n", encoding="utf-8")
    (tmp_path / "tools" / "node.exe").write_text("", encoding="utf-8")
    (entry.parent / "package.json").write_text(
        json.dumps({"name": "@playwright/mcp", "version": "0.0.83"}), encoding="utf-8"
    )
    monkeypatch.setattr(browser_discovery, "_bundle_roots", lambda: (tmp_path,))

    runtime, problem = find_runtime(config_at(tmp_path))

    assert problem == ""
    assert runtime is not None
    assert runtime.source == "bundled"
    assert runtime.node == str(tmp_path / "tools" / "node.exe")
    assert runtime.entry == str(entry)
    assert runtime.version == "0.0.83", "the version the installed manifest declares, not a guess"


def test_no_runtime_says_which_half_is_missing(tmp_path: Path, monkeypatch):
    """No entry point *and* no node are two different sentences, and both name the fix."""
    monkeypatch.setattr(browser_discovery, "_bundle_roots", lambda: (tmp_path,))
    monkeypatch.setattr(shutil, "which", lambda name: None)

    runtime, problem = find_runtime(config_at(tmp_path))

    assert runtime is None
    assert "@playwright/mcp/cli.js" in problem
    assert str(tmp_path / "tools") in problem, "the places it looked are part of the answer"


def test_a_configured_node_path_that_is_not_a_file_is_refused(tmp_path: Path, monkeypatch):
    """The same no-fallback rule, applied to the runtime."""
    entry = tmp_path / "tools" / "node_modules" / "@playwright" / "mcp" / "cli.js"
    entry.parent.mkdir(parents=True)
    entry.write_text("// stub\n", encoding="utf-8")
    monkeypatch.setattr(browser_discovery, "_bundle_roots", lambda: (tmp_path,))

    runtime, problem = find_runtime(
        config_at(tmp_path, MAXIMUS_NODE=str(tmp_path / "node-absent.exe"))
    )

    assert runtime is None
    assert "node_path" in problem and "not a file" in problem


def test_the_cli_beside_the_server_is_named_and_its_absence_is_said(tmp_path: Path, monkeypatch):
    """The bundle ships a server *and* a command-line tool, and the surface says which it found.

    The CLI is the person's own tool — a headless job from a terminal — so Maximus never runs it.
    What it owes is a sentence about whether it is there, because "the portable folder carries
    both" is otherwise a claim about a directory nobody can check from the running app.
    """
    packages = tmp_path / "tools" / "node_modules"
    mcp = packages / "@playwright" / "mcp"
    cli = packages / "@playwright" / "cli"
    shipped = (
        (mcp, "cli.js", "@playwright/mcp", "0.0.83"),
        (cli, "playwright-cli.js", "@playwright/cli", "0.1.22"),
    )
    for package, entry, name, version in shipped:
        package.mkdir(parents=True)
        (package / entry).write_text("// stub\n", encoding="utf-8")
        (package / "package.json").write_text(
            json.dumps({"name": name, "version": version}), encoding="utf-8"
        )
    (tmp_path / "tools" / "node.exe").write_text("", encoding="utf-8")
    monkeypatch.setattr(browser_discovery, "_bundle_roots", lambda: (tmp_path,))

    runtime, problem = find_runtime(config_at(tmp_path))

    assert problem == ""
    assert runtime is not None
    assert runtime.cli_version == "0.1.22"
    assert runtime.describe() == (
        "@playwright/mcp 0.0.83 + @playwright/cli 0.1.22 via node.exe (bundled)"
    )

    shutil.rmtree(cli)
    without, _ = find_runtime(config_at(tmp_path))
    assert without is not None
    assert without.cli_version is None
    assert "no playwright-cli" in without.describe(), (
        "a bundle that shipped only the server says so, rather than going quiet about the CLI"
    )


def test_a_browser_staged_in_the_bundle_beats_one_the_machine_happens_to_have(
    tmp_path: Path, monkeypatch
):
    """The one place a bundled browser outranks the machine's own.

    Everywhere else this module prefers what the machine has. For a portable folder the order
    inverts: the staged chromium is the one the build machine drove end to end, and a cache left
    by some other Playwright version — newer, or half-deleted — must not silently change which
    browser a downloaded folder opens.
    """
    staged = tmp_path / "tools" / "ms-playwright"
    staged.mkdir(parents=True)
    chromium_at(staged, 1248)
    # A newer build in the user's own cache: newest-first would pick this one, and must not.
    chromium_at(tmp_path / "user-cache", 1300)
    monkeypatch.setenv("PLAYWRIGHT_BROWSERS_PATH", str(tmp_path / "user-cache"))
    monkeypatch.setattr(browser_discovery, "_bundle_roots", lambda: (tmp_path,))

    choice, problem = find_browser(config_at(tmp_path))

    assert problem == ""
    assert choice is not None
    assert choice.label == "chromium-1248"
    assert choice.source == "bundled-cache"

    # And the same code with nothing staged takes the machine's own, so a plain build is not
    # left without a browser because a packaging switch was not passed.
    shutil.rmtree(staged)
    plain, _ = find_browser(config_at(tmp_path))
    assert plain is not None
    assert plain.label == "chromium-1300"
    assert plain.source == "playwright-cache"


# ------------------------------------------------------------------- the command line


def probe(**overrides: Any) -> BrowserProbe:
    """A probe that found everything, so the flags are the only variable left."""
    base = BrowserProbe(
        available=True,
        # The versions a `-Browser` bundle actually stages (measured 2026-10-15), so the
        # `runtime` sentence in the wire fixture below is the sentence a real bundle sends.
        runtime=BrowserRuntime(
            node="node.exe",
            entry="cli.js",
            source="bundled",
            version="0.0.83",
            cli_version="0.1.22",
        ),
        browser=BrowserChoice(
            label="chromium-1248",
            executable="chrome.exe",
            args=("--executable-path", "chrome.exe"),
            source="playwright-cache",
        ),
        headed=False,
        isolated=True,
        output_dir="out",
    )
    return replace(base, **overrides)


def test_headless_is_a_flag_on_the_command_line_not_an_absence():
    """Measured against the server's own ``--help``: it is headed by default.

    So the flag is added when the person asked *not* to watch. A build that assumed the reverse
    would show a window every time the switch said "headless" — the failure mode this whole
    module exists to avoid.
    """
    assert "--headless" in probe().browser_args()
    assert "--headless" not in probe(headed=True).browser_args()


def test_the_launch_flags_carry_isolation_and_where_screenshots_go():
    flags = list(probe().browser_args())
    assert "--isolated" in flags
    assert flags[flags.index("--output-dir") + 1] == "out"
    assert "--isolated" not in probe(isolated=False).browser_args()
    assert "--output-dir" not in probe(output_dir="").browser_args()


def test_the_server_this_build_assembles_is_marked_as_its_own():
    """``source="browser"`` is what makes the head switch allowed to relaunch it.

    ``maximus`` means "a person wrote this in ``mcp_servers.json``", and restarting something they
    wrote, behind their back, is a different act from restarting something this build started.
    """
    spec = probe().server_spec()

    assert spec is not None
    assert spec.name == BROWSER_SERVER
    assert spec.source == "browser"


def test_a_probe_that_found_nothing_contributes_no_server():
    assert probe(available=False, browser=None).server_spec() is None


def test_the_server_is_started_in_the_directory_it_is_told_to_write_in(tmp_path: Path):
    """A ``filename`` argument is resolved against the **working directory**, not ``--output-dir``.

    Measured in ``playwright-core``'s ``coreBundle.js``: ``workspaceFile`` (66732-66736) joins a
    relative ``filename`` onto ``options.cwd`` — the directory the server was started in — and
    ``checkFile`` (66753-66764) admits paths under that directory and under the output directory.
    ``--output-dir`` was already ``data\\browser`` and governed none of it, so with no ``cwd`` the
    child inherited the sidecar's and a headed search turn on 2026-11-02 wrote ``rrd-snapshot.txt``,
    ``rrd-prices.txt`` and ``rrd-page.yml`` into ``backend\\``, beside the source. One value for
    both roles leaves one place these files can land, and this module owns it.
    """
    directory = str(tmp_path / "browser")

    spec = probe(output_dir=directory).server_spec()

    assert spec is not None
    assert spec.cwd == directory
    assert spec.cwd == spec.args[spec.args.index("--output-dir") + 1]
    assert Path(spec.cwd) != Path.cwd(), "the sidecar's own directory is where they were landing"


def test_a_scratch_directory_left_by_the_last_process_is_empty_before_a_server_uses_it(
    tmp_path: Path, monkeypatch
):
    """The branch a killed process leaves behind.

    A conversation's files go when it ends and when it is deleted; a backend that was killed before
    either happened leaves a directory nobody can account for, because the conversations that filled
    it may be days gone. The sweep runs here rather than in an entry point because this is the code
    that hands the directory to a server as both its output directory and its working directory.
    """
    found_everything(monkeypatch)
    directory = tmp_path / "browser"
    directory.mkdir(parents=True, exist_ok=True)
    leftover = directory / "rrd-page.yml"
    leftover.write_text("a page's text from a conversation that ended days ago", encoding="utf-8")
    keep = directory / CONSENT_FILENAME
    keep.write_text("// not output: the flag below names this file", encoding="utf-8")

    found = probe_browser(config_at(tmp_path))

    assert found.available, "a machine with no browser has no directory to clear"
    assert not leftover.exists(), "a scratch file that outlived its conversation is nobody's"
    assert keep.exists(), "consent.js is written every launch and named on the command line"


# ------------------------------------------------------------------------ the scratch area


def scratch_at(tmp_path: Path) -> BrowserScratch:
    return BrowserScratch(tmp_path / "browser")


def test_a_scratch_path_this_directory_does_not_own_is_not_ours_to_touch(tmp_path: Path):
    """``resolve`` is the guard on both halves: reading a file back, and unlinking one.

    The server resolves a relative name against its workspace root and refuses an absolute one
    outside it, so anything it actually wrote is inside. A name that is not inside is one the model
    made up, or a directory that moved under us, and neither is a path this build should open.
    """
    scratch = scratch_at(tmp_path)
    inside = tmp_path / "browser" / "page.txt"
    inside.parent.mkdir(parents=True, exist_ok=True)
    inside.write_text("kit cylindre piston", encoding="utf-8")
    outside = tmp_path / "secrets.txt"
    outside.write_text("not the browser's", encoding="utf-8")

    assert scratch.resolve("page.txt") == inside.resolve()
    assert scratch.resolve("../secrets.txt") is None
    assert scratch.resolve(str(outside)) is None
    assert scratch.resolve("") is None


def test_a_saved_file_comes_back_as_text_the_model_can_act_on(tmp_path: Path):
    """The half that stops the loop: the result is self-contained, and the bound is stated.

    A model handed ``- [Find results](page.txt)`` has no way to open it — the only file reader this
    build offers belongs to the desktop server, and that one parks while a person is at the machine
    (ADR-067), which is exactly the headed case. So the copy is read back here, and a file too big
    to paste says how big it is rather than being cut in silence.
    """
    scratch = scratch_at(tmp_path)
    small = tmp_path / "browser" / "page.txt"
    small.parent.mkdir(parents=True, exist_ok=True)
    small.write_text("Kit cylindre piston Peugeot 103 — 74,95 €", encoding="utf-8")
    big = tmp_path / "browser" / "snapshot.yml"
    big.write_text("ligne: valeur\n" * 2000, encoding="utf-8")
    picture = tmp_path / "browser" / "shot.png"
    picture.write_bytes(b"\x89PNG\r\n\x1a\n" + b"\x00" * 500)

    assert "74,95 €" in scratch.excerpt(small)
    shown = scratch.excerpt(big)
    assert f"holds at least {big.stat().st_size:,} bytes" in shown
    assert len(shown.split("\n", 1)[1]) == EXCERPT_CHARS, "the bound is the constant, not a guess"
    assert "is not text" in scratch.excerpt(picture), "a screenshot is not a prompt"
    assert scratch.excerpt(tmp_path / "browser" / "gone.txt").startswith("(the file")


def test_the_excerpt_reads_its_window_and_not_the_whole_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """(C7, 2026-11-12 audit) The cap has to bound the READ, not the bytes already in memory.

    The old code called ``read_bytes``: a saved multi-megabyte page arrived whole before four
    thousand characters survived it, so every browser result paid the file's full size in RAM to
    show a tenth of it. The pin counts what each read asks for — an unbounded read, or one past
    the window plus the single byte that answers "is there more", fails the bound. The answer text
    still has to arrive, or a bounded read that returned nothing would pass on the size check.
    """
    scratch = scratch_at(tmp_path)
    directory = tmp_path / "browser"
    directory.mkdir(parents=True, exist_ok=True)
    huge = directory / "page.txt"
    huge.write_text("x" * (10 * 1024 * 1024), encoding="utf-8")

    asks: list[int | None] = []
    real_open = Path.open

    class _Counting:
        def __init__(self, handle: Any) -> None:
            self._handle = handle

        def read(self, size: int | None = -1) -> bytes:
            asks.append(size)
            data: bytes = self._handle.read(size)
            return data

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *exc: object) -> bool:
            return bool(self._handle.__exit__(*exc))

    def counting_open(self: Path, *args: Any, **kwargs: Any) -> Any:
        return _Counting(real_open(self, *args, **kwargs))

    monkeypatch.setattr(Path, "open", counting_open)
    answer = scratch.excerpt(huge)
    assert asks, "the excerpt opened the file, so there is a read to grade"
    assert all(n is not None and 0 < n <= _READ_BYTES + 1 for n in asks), (
        f"a read asked for {asks} — the bound is the window plus one byte"
    )
    assert "holds at least" in answer, "the bound must not cost the answer"


def test_a_window_cutting_a_multibyte_letter_is_not_a_non_text_file(tmp_path: Path):
    """(C8, 2026-11-12 audit) The byte window can end mid-``é``; a French corpus bites this daily.

    The old code decoded the raw window strictly, so a 100 % valid UTF-8 page whose byte 16 000
    happened to be the first half of an accented letter was reported as "is not text". The fix
    trims a partial tail of at most three bytes (the longest UTF-8 sequence) and decodes the rest
    strictly — and the neighbours of the case keep their teeth: a file corrupt in the middle of
    the window still answers the refusal, and so does a screenshot.
    """
    scratch = scratch_at(tmp_path)
    directory = tmp_path / "browser"
    directory.mkdir(parents=True, exist_ok=True)

    split = directory / "page.txt"
    body = "a" * (_READ_BYTES - 1) + "é" + " et le reste du texte" * 2000
    split.write_text(body, encoding="utf-8")
    answer = scratch.excerpt(split)
    assert "is not text" not in answer, "the window cut the accented letter; the file is text"
    assert answer.startswith("page.txt holds at least")
    assert "a" * 100 in answer, "the excerpt itself still arrives"

    broken = directory / "broken.txt"
    broken.write_bytes(b"a" * 100 + b"\xff\xfe" + b"a" * (_READ_BYTES + 50))
    assert "is not text" in scratch.excerpt(broken), (
        "the concession is three bytes wide and no wider"
    )


def test_a_scratch_delete_never_unlinks_a_file_it_does_not_own(tmp_path: Path):
    """Same root guard as ``store/attachments.py``, for the same reason.

    The rows carry paths this build wrote, so a path outside the root means the database was edited
    by something else — and unlinking a file this module never wrote is not what ending a
    conversation is for. A file that will not unlink is reported by path, not swallowed.
    """
    scratch = scratch_at(tmp_path)
    directory = tmp_path / "browser"
    directory.mkdir(parents=True, exist_ok=True)
    ours = directory / "page.txt"
    ours.write_text("saved by browser_find", encoding="utf-8")
    theirs = tmp_path / "config.toml"
    theirs.write_text("not output", encoding="utf-8")
    consent = directory / CONSENT_FILENAME
    consent.write_text("// named on the command line", encoding="utf-8")

    paths = (str(ours), str(theirs), str(consent), str(directory / "gone.txt"))
    removed, left = scratch.remove_files(paths)

    assert removed == 1 and left == ()
    assert not ours.exists()
    assert theirs.exists() and consent.exists(), "a delete that reaches outside is a different act"


def test_a_sweep_empties_the_directory_and_keeps_the_file_the_command_line_names(tmp_path: Path):
    """``consent.js`` is not output, and a flag naming a missing file is a browser that fails."""
    scratch = scratch_at(tmp_path)
    directory = tmp_path / "browser"
    directory.mkdir(parents=True, exist_ok=True)
    for name in ("page.txt", "snapshot.yml", "shot.png"):
        (directory / name).write_text("x", encoding="utf-8")
    (directory / CONSENT_FILENAME).write_text("// keep", encoding="utf-8")
    (directory / "sub").mkdir()

    removed, left = scratch.sweep()

    assert removed == 3 and left == ()
    assert {entry.name for entry in directory.iterdir()} == {CONSENT_FILENAME, "sub"}
    assert scratch.sweep() == (0, ()), "an empty directory is not an error"


def test_the_probe_reports_both_halves_and_creates_the_output_directory(tmp_path: Path):
    """One look, at startup, before the model is asked anything.

    The output directory is created there rather than at the first screenshot, because a
    directory that cannot be made is a sentence worth hearing at startup instead of a tool call
    that fails later with a message nobody can act on.
    """
    config = config_at(tmp_path)

    found = probe_browser(config)

    assert found.output_dir == str(tmp_path / "browser")
    assert (tmp_path / "browser").is_dir()
    assert found.headed is True, "headed is the shipped default since ADR-198: it watches itself"
    if not found.available:
        assert found.problems, "and when this machine has no browser, the reason is on the surface"


def test_a_machine_with_a_browser_and_a_build_that_will_not_use_it_are_two_answers(tmp_path: Path):
    """``available`` and ``enabled`` are separate, and the chip reads the second.

    ``[mcp].servers`` decides whether a browser server exists at all. A switch that offered to
    show a window the configuration has already ruled out would be a control that changes
    nothing — the failure mode every other capability check in this app exists to prevent.
    """
    enabled = probe_browser(config_at(tmp_path, MAXIMUS_MCP_SERVERS="playwright"))
    off = probe_browser(config_at(tmp_path, MAXIMUS_MCP_SERVERS=""))

    assert enabled.enabled is True
    assert off.enabled is False
    assert off.available == enabled.available, "the machine did not change, the configuration did"


# ------------------------------------------------------------------ the consent clicker


def found_everything(monkeypatch, version: str | None = "0.0.83") -> None:
    """Make the probe's two lookups answer, so the only variable left is the configuration.

    The version defaults to what this repository has installed, which is the release whose own
    ``--help`` was read to find ``--init-script`` (measured 2026-10-24, 388 ms).
    """
    monkeypatch.setattr(
        browser_discovery,
        "find_runtime",
        lambda config: (
            BrowserRuntime(node="node.exe", entry="cli.js", source="repo", version=version),
            "",
        ),
    )
    monkeypatch.setattr(
        browser_discovery,
        "find_browser",
        lambda config: (
            BrowserChoice(label="chromium", executable=None, args=(), source="system"),
            "",
        ),
    )


def config_written(tmp_path: Path, body: str) -> AppConfig:
    """A configuration file rather than an environment variable, for the fields env cannot set."""
    path = tmp_path / "config.toml"
    path.write_text(body, encoding="utf-8")
    return load_config(path, env={"MAXIMUS_DATA_DIR": str(tmp_path)})


def test_the_clicker_is_written_at_startup_even_for_a_headless_start(tmp_path: Path, monkeypatch):
    """The file is there before anyone asks for a window, because the head switch is live.

    Flipping it relaunches the browser from this same probe (``browser/session.py``), so a flag
    naming a file that was never written is a browser that fails to start — which is a worse
    outcome than a banner.
    """
    found_everything(monkeypatch)

    # Headless is now a written state: the shipped default has the switch ON since ADR-198, so
    # this fixture names the side its own test name promises rather than inheriting a default.
    probe = probe_browser(config_written(tmp_path, "[session]\nheaded = false\n"))
    written = tmp_path / "browser" / CONSENT_FILENAME

    assert probe.consent_script == str(written)
    assert written.read_text(encoding="utf-8") == CONSENT_SCRIPT
    assert written.read_bytes().isascii(), "a guessed encoding leaves the banner up"
    assert "--init-script" not in probe.browser_args(), "headless stays the command line it was"


def test_a_visible_start_carries_the_flag_to_the_server_it_starts(tmp_path: Path, monkeypatch):
    """Not just in ``browser_args``: in the definition the server is launched from."""
    found_everything(monkeypatch)

    probe = probe_browser(config_written(tmp_path, "[session]\nheaded = true\n"))
    spec = probe.server_spec()

    assert probe.consent_script, "a visible start on a new enough runtime writes the clicker"
    assert spec is not None
    assert "--init-script" in spec.args
    assert spec.args[spec.args.index("--init-script") + 1] == probe.consent_script


def test_a_switch_off_leaves_no_file_and_no_flag(tmp_path: Path, monkeypatch):
    """The click grants cookies on the person's behalf, so it has to be stoppable.

    Off is not "click nothing this once": the file is not written either, so there is nothing for a
    later headed relaunch to name.
    """
    found_everything(monkeypatch)

    off = config_written(tmp_path, "[session]\nheaded = true\n[browser]\naccept_consent = false\n")
    probe = probe_browser(off)

    assert probe.consent_script == ""
    assert "--init-script" not in probe.browser_args()
    assert not (tmp_path / "browser" / CONSENT_FILENAME).exists()


def test_an_older_runtime_gets_no_flag_it_would_refuse_to_start_on(tmp_path: Path, monkeypatch):
    """An unknown flag is a server that exits, and an exited server has no browser tools at all.

    So the conservative direction is the one that keeps the capability: an old or unreadable
    version keeps its banners.
    """
    found_everything(monkeypatch, version="0.0.82")

    probe = probe_browser(config_written(tmp_path, "[session]\nheaded = true\n"))

    assert probe.consent_script == ""
    assert "--init-script" not in probe.browser_args()
    assert not (tmp_path / "browser" / CONSENT_FILENAME).exists()


def test_the_flag_is_a_headed_thing_and_never_a_lone_flag():
    """Two independent reasons for absence: nobody watching, and nothing on disk to name."""
    script = r"C:\data\browser\consent.js"
    flags = list(probe(headed=True, consent_script=script).browser_args())
    assert flags[flags.index("--init-script") + 1] == script
    assert "--init-script" not in probe(consent_script=script).browser_args()
    assert "--init-script" not in probe(headed=True).browser_args()


def test_the_version_gate_orders_releases_rather_than_comparing_strings():
    """``"0.0.9" > "0.0.83"`` as text, and a server launched on that mistake does not start."""
    assert supports_init_script("0.0.83") is True
    assert supports_init_script("0.0.82") is False
    assert supports_init_script("0.0.9") is False
    assert supports_init_script("0.1.0") is True
    assert supports_init_script(None) is False, "an unreadable manifest gets no flag"
    assert supports_init_script("latest") is False, "a floating tag gets no flag either"


# ------------------------------------------- what the clicker decides to click, run as behaviour


#: The pretend page the clicker is run against. The clicker is JavaScript, so its decision can only
#: be tested by running it; this is the smallest thing that is a page enough to exercise every
#: predicate it has, and it is deliberately not a browser — see the header of the file itself.
DOM_HARNESS = Path(__file__).resolve().parents[2] / "fixtures" / "consent" / "clicker-dom.mjs"


def page(name: str, *, boxes: list[Any], controls: list[dict[str, Any]]) -> dict[str, Any]:
    """One pretend page: boxes outermost-first, controls inside the innermost one by default."""
    return {"name": name, "boxes": boxes, "controls": controls}


#: The consent manager's own branding link, as it sat inside a real banner on 2026-11-02: a label
#: that starts with an acceptance word, and an href that takes the window to the vendor's site.
BRANDING_LINK = {
    "tag": "a",
    "attrs": {"href": "https://www.consentmanager.net"},
    "text": "consentmanager.net",
}


def run_clicker(tmp_path: Path, pages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The shipped script, evaluated by node over pretend pages, answering what each one produced.

    ``CONSENT_SCRIPT`` is written out rather than pointed at in the source, so what is tested is the
    text this build hands to ``--init-script`` and not a copy someone kept in a fixture.
    """
    node = shutil.which("node")
    if node is None:
        pytest.skip("the clicker is JavaScript, and there is no node on PATH to run it")
    assert DOM_HARNESS.is_file(), f"the DOM harness is missing at {DOM_HARNESS}"

    script = tmp_path / CONSENT_FILENAME
    script.write_text(CONSENT_SCRIPT, encoding="utf-8")
    cases = tmp_path / "cases.json"
    cases.write_text(json.dumps(pages), encoding="utf-8")
    done = subprocess.run(
        [node, str(DOM_HARNESS), str(script), str(cases)],
        capture_output=True,
        text=True,
        # node writes UTF-8; this machine's console code page is cp1252, and decoding a clicked
        # label like "Accepter la sélection" with it turns a click into a mismatch.
        encoding="utf-8",
        timeout=60,
    )
    assert done.returncode == 0, f"the harness failed: {done.stderr}"
    produced: list[dict[str, Any]] = json.loads(done.stdout)
    return produced


def by_name(pages: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {page["name"]: page for page in pages}


def test_the_clicker_is_actually_running_in_the_harness(tmp_path: Path):
    """The anti-vacuity check: every pretend page has to say the script installed.

    A harness that silently failed to evaluate the script would report "nothing clicked" for every
    case below, which is exactly what a passing suite looks like.
    """
    pages = by_name(
        run_clicker(
            tmp_path,
            [page("empty", boxes=["a cookie notice about consent"], controls=[])],
        )
    )
    assert any("consent clicker installed" in line for line in pages["empty"]["logged"]), (
        "the harness reported nothing, which is not the same as the clicker refusing to click"
    )


def test_the_installed_line_follows_the_setup_it_describes():
    """The report is a receipt, not a wish.

    The harness above shows the line appears when a well-behaved page lets the clicker in; the
    pretend DOM always obliges, so it cannot show the line being *withheld* when the observer or
    the first scan throws. That is the whole of the 2026-11-05 fix — the line used to print before
    ``observer.observe`` ran — so the property is read off the shipped text: every setup step sits
    before the line, and a thrown setup has a branch that says so instead of staying silent.
    """
    line = 'console.info("maximus: consent clicker installed")'
    install = CONSENT_SCRIPT.index(line)
    before = CONSENT_SCRIPT[:install]
    for step in ("observer.observe(root", "scan();", "setTimeout(scan, 4000);"):
        assert step in before, f"the clicker reports {line!r} before doing {step!r}"
    assert 'console.error("maximus: the consent clicker failed to install' in CONSENT_SCRIPT, (
        "and a setup that throws has to be reported, not mistaken for a quiet page"
    )


def test_a_link_back_to_the_page_it_is_already_on_is_never_clicked(tmp_path: Path):
    """The 2026-11-02 loop, as a fixture.

    ``consentmanager.net/fr/banniere-relative-aux-cookies/`` carries two anchors labelled
    "Consent Management Platform" in its own navigation, and one of them has
    ``href=/fr/banniere-relative-aux-cookies/`` — the page it is on. Clicking it reloads the page,
    the init script runs again, and the loop is self-sustaining: 1 035 clicks and about 450 reloads
    in 103 seconds, read out of that page's own console log.
    """
    pages = by_name(
        run_clicker(
            tmp_path,
            [
                page(
                    "vendor-navigation",
                    boxes=[
                        "Produits Consent Management Platform Cookies RGPD",
                        'Header: Main menu — Produits, Consent Management Platform, Cookies',
                    ],
                    controls=[
                        {
                            "tag": "a",
                            "attrs": {"href": "/fr/banniere-relative-aux-cookies/"},
                            "text": "Consent Management Platform",
                        }
                    ],
                )
            ],
        )
    )
    found = pages["vendor-navigation"]
    assert found["clicked"] == [], "a wordmark link is not a consent accept"
    assert any("because it navigates" in line for line in found["logged"]), (
        "the refusal has to be visible in the console log, not inferred from a missing line"
    )
    assert any("/fr/banniere-relative-aux-cookies/" in line for line in found["logged"])


def test_the_consent_managers_own_branding_link_does_not_get_clicked(tmp_path: Path):
    """The click that left the shop in the first place: a link inside a real banner."""
    pages = by_name(
        run_clicker(
            tmp_path,
            [
                page(
                    "banner-branding",
                    boxes=["Ce site utilise des cookies. consentmanager.net Tout accepter"],
                    controls=[BRANDING_LINK],
                )
            ],
        )
    )
    assert pages["banner-branding"]["clicked"] == []


def test_a_button_that_accepts_is_still_clicked(tmp_path: Path):
    """The rule is about navigation, not about the word list: the real accept still works."""
    pages = by_name(
        run_clicker(
            tmp_path,
            [
                page(
                    "maxiscoot",
                    boxes=["Ce site utilise des cookies pour mesurer son audience. Tout accepter"],
                    controls=[{"tag": "button", "attrs": {}, "text": "Tout accepter"}],
                )
            ],
        )
    )
    assert pages["maxiscoot"]["clicked"] == ["Tout accepter"]


def test_the_two_banners_measured_in_a_real_browser_are_still_clicked(tmp_path: Path):
    """ADR-089's two live measurements, re-run offline: both accept controls are buttons.

    Sourcepoint's is ``BUTTON.message-component.message-button`` labelled "Consent and continue" —
    which is also the reason bare ``consent`` stays in the acceptance list — and Didomi's measured
    **0x0** on screen, covered by a paywall layer, and still answers to a click.
    """
    pages = by_name(
        run_clicker(
            tmp_path,
            [
                page(
                    "sourcepoint",
                    boxes=[
                        "Vos paramètres de confidentialité",
                        "Nous utilisons des cookies et technologies similaires",
                    ],
                    controls=[{"tag": "button", "attrs": {}, "text": "Consent and continue"}],
                ),
                page(
                    "didomi",
                    boxes=["Exprimez vos choix", "Ce site utilise des cookies"],
                    controls=[
                        {"tag": "button", "attrs": {}, "text": "Accepter & Fermer", "box": [0, 0]},
                    ],
                ),
            ],
        )
    )
    assert pages["sourcepoint"]["clicked"] == ["Consent and continue"]
    assert pages["didomi"]["clicked"] == ["Accepter & Fermer"], (
        "a covered control still answers to a click"
    )


def test_an_anchor_that_cannot_navigate_is_still_clicked(tmp_path: Path):
    """The anchor-shaped accept button some managers use, in both of its harmless spellings."""
    pages = by_name(
        run_clicker(
            tmp_path,
            [
                page(
                    "anchor-hash",
                    boxes=["Ce site utilise des cookies. Accepter"],
                    controls=[
                        {"tag": "a", "attrs": {"href": "#", "role": "button"}, "text": "Accepter"},
                    ],
                ),
                page(
                    "anchor-fragment",
                    boxes=["Ce site utilise des cookies. Accept"],
                    controls=[{"tag": "a", "attrs": {"href": "#privacy"}, "text": "Accept"}],
                ),
            ],
        )
    )
    assert pages["anchor-hash"]["clicked"] == ["Accepter"]
    assert pages["anchor-fragment"]["clicked"] == ["Accept"]


def test_a_refused_link_does_not_suppress_the_real_button_beside_it(tmp_path: Path):
    """The refusal marks the link and not its container, or the fix would break the feature."""
    pages = by_name(
        run_clicker(
            tmp_path,
            [
                page(
                    "banner-with-branding-and-button",
                    boxes=["Ce site utilise des cookies. consentmanager.net Tout accepter"],
                    controls=[
                        BRANDING_LINK,
                        {"tag": "button", "attrs": {}, "text": "Tout accepter"},
                    ],
                )
            ],
        )
    )
    found = pages["banner-with-branding-and-button"]
    assert found["clicked"] == ["Tout accepter"]
    assert any("because it navigates" in line for line in found["logged"])


def test_a_refused_link_is_refused_once_per_page(tmp_path: Path):
    """The refusal is logged, and a MutationObserver would otherwise print it thousands of times."""
    pages = by_name(
        run_clicker(
            tmp_path,
            [
                page(
                    "one-refusal",
                    boxes=["Ce site utilise des cookies. consentmanager.net"],
                    controls=[BRANDING_LINK],
                )
            ],
        )
    )
    logged = [line for line in pages["one-refusal"]["logged"] if "because it navigates" in line]
    assert len(logged) == 1


def test_the_new_rule_is_not_what_stops_an_unrelated_ok_button(tmp_path: Path):
    """The topic predicate still does its own job, with no help from the navigation rule."""
    pages = by_name(
        run_clicker(
            tmp_path,
            [
                page(
                    "login-dialog",
                    boxes=["Se connecter", "Mot de passe oublié ?"],
                    controls=[{"tag": "button", "attrs": {}, "text": "OK"}],
                )
            ],
        )
    )
    found = pages["login-dialog"]
    assert found["clicked"] == []
    assert not any("because it navigates" in line for line in found["logged"]), (
        "this control was never consent-shaped; the navigation rule should not have been reached"
    )


# --------------------------------------------------- the three reads ADR-141 closed, and the budget


#: The control that looped ``rrd-preparation.com`` on 2026-11-03, transcribed from the page's own
#: console log: an anchor whose ``href`` is empty, whose ``target`` is ``_blank``, which reports a
#: 0x0 box, and which sits inside a modal the site's own stylesheet hides. Every one of those four
#: facts is load-bearing, and each of the three rules below closes one of them.
RRD_BADGE = {
    "tag": "a",
    "attrs": {
        "class": "lgcookieslaw-badge lgcookieslaw-user-consent-download",
        "role": "tooltip",
        "title": "Cliquez pour télécharger le consentement",
        "target": "_blank",
        "href": "",
    },
    "text": "Consentement",
    "box": [0, 0],
}


def test_the_rrd_document_clicks_its_banner_and_refuses_the_badge(tmp_path: Path):
    """The 2026-11-03 loop as a fixture: three real accepts, and the badge that opened a tab.

    The page had a visible banner and a hidden modal at once, and the harness had no way to say that
    until a control could name which box it sits in — so this case is also the reason the harness
    grew one. The three labels are the three the incident actually clicked; the fourth label it
    clicked, ``Consentement``, is the badge, and it is the one that opened a new tab.
    """
    pages = by_name(
        run_clicker(
            tmp_path,
            [
                page(
                    "rrd-carburateur",
                    boxes=[
                        "Pièces détachées — carburateur PHBL AM6",
                        "Ce site utilise des cookies pour améliorer votre expérience.",
                        {"text": "Télécharger le consentement", "style": {"display": "none"}},
                    ],
                    controls=[
                        {"tag": "button", "attrs": {}, "text": "J'accepte", "in": 1},
                        {"tag": "button", "attrs": {}, "text": "Accepter la sélection", "in": 1},
                        {"tag": "button", "attrs": {}, "text": "Accepter tous", "in": 1},
                        RRD_BADGE,
                    ],
                )
            ],
        )
    )
    found = pages["rrd-carburateur"]
    assert found["clicked"] == ["J'accepte", "Accepter la sélection", "Accepter tous"], (
        "the banner still has to be accepted; the fix is about the badge, not about the feature"
    )
    assert not found["capped"], "the harness kept asking; a short click list here is a real refusal"
    refusals = [line for line in found["logged"] if "left a consent-shaped link alone" in line]
    assert len(refusals) == 1, refusals
    assert "target=_blank" in refusals[0], "the reason named has to be the one that fired"
    assert '-> ""' in refusals[0], "the empty href is the evidence, so the log has to print it"


def test_an_empty_href_is_a_destination(tmp_path: Path):
    """ADR-139 allowed ``href=""`` so an anchor-shaped accept button would work. It was the hole.

    Resolved against a document, an empty ``href`` *is* that document: clicking it reloads the page,
    the init script runs again, and the same control is there to click. The two spellings an
    anchor-shaped accept button really uses — ``#`` and a bare fragment — are still clicked, in
    ``test_an_anchor_that_cannot_navigate_is_still_clicked``.
    """
    pages = by_name(
        run_clicker(
            tmp_path,
            [
                page(
                    "empty-href",
                    boxes=["Ce site utilise des cookies. Accepter"],
                    controls=[{"tag": "a", "attrs": {"href": ""}, "text": "Accepter"}],
                )
            ],
        )
    )
    found = pages["empty-href"]
    assert found["clicked"] == []
    assert any("navigates to the page it is already on" in line for line in found["logged"])


def test_a_target_that_is_not_this_window_is_refused_whatever_the_href_says(tmp_path: Path):
    """A new browsing context is not a dismissal, and a fragment href does not make it one.

    The rrd badge had both an empty ``href`` and a ``target="_blank"``, so either rule alone would
    have stopped that page. This case separates them: a real href, and a harmless fragment, each
    with a ``target`` that opens a window anyway.
    """
    pages = by_name(
        run_clicker(
            tmp_path,
            [
                page(
                    "target-blank-href",
                    boxes=["Ce site utilise des cookies. Tout accepter"],
                    controls=[
                        {
                            "tag": "a",
                            "attrs": {"href": "https://www.consentmanager.net", "target": "_blank"},
                            "text": "Tout accepter",
                        }
                    ],
                ),
                page(
                    "target-blank-fragment",
                    boxes=["Ce site utilise des cookies. Accepter"],
                    controls=[
                        {
                            "tag": "a",
                            "attrs": {"href": "#privacy", "target": "_blank"},
                            "text": "Accepter",
                        }
                    ],
                ),
                page(
                    "target-self",
                    boxes=["Ce site utilise des cookies. Accepter"],
                    controls=[
                        {
                            "tag": "a",
                            "attrs": {"href": "#privacy", "target": "_self"},
                            "text": "Accepter",
                        }
                    ],
                ),
            ],
        )
    )
    for name in ("target-blank-href", "target-blank-fragment"):
        found = pages[name]
        assert found["clicked"] == [], name
        assert any("opens a new window (target=_blank)" in line for line in found["logged"]), name
    assert pages["target-self"]["clicked"] == ["Accepter"], "_self is this window"


def test_a_navigating_anchor_around_the_labelled_control_is_refused_too(tmp_path: Path):
    """(C6, 2026-11-12 audit) The click obeys the action chain; the guard used to read the leaf.

    The CMP pattern the audit read: the accept label rides a ``<span role="button">`` while the
    navigation rides the ``<a target="_blank">`` wrapped around it. A leaf-only attribute read
    called that span immovable and clicked it — and ``el.click()`` activates the nearest
    actionable ancestor, so the click activated the anchor: the person's page moved while every
    refusal sentence stayed silent. The eight-hop walk (the same bound the topic and layout
    predicates use) closes it, and this case is why the harness learned to sit one control inside
    another. The second page guards the walk's other edge: the anchor-shaped accept button, label
    on an ``href="#"`` anchor, is still accepted — an allowed ``#`` keeps the walk walking, it
    cannot stop it, since anchors cannot nest.
    """
    pages = by_name(
        run_clicker(
            tmp_path,
            [
                page(
                    "wrapped-span",
                    boxes=["Ce site utilise des cookies pour améliorer votre expérience."],
                    controls=[
                        {
                            "tag": "a",
                            "attrs": {"target": "_blank", "href": "https://cmp.example/branding"},
                            "text": "",
                        },
                        {
                            "tag": "span",
                            "attrs": {"role": "button"},
                            "text": "Accepter",
                            "under": 0,
                        },
                    ],
                ),
                page(
                    "wrapped-hash",
                    boxes=["Ce site utilise des cookies. Tout accepter"],
                    controls=[
                        {"tag": "a", "attrs": {"href": "#"}, "text": "Tout accepter"},
                        {"tag": "span", "attrs": {"role": "button"}, "text": "", "under": 0},
                    ],
                ),
            ],
        )
    )
    found = pages["wrapped-span"]
    assert found["clicked"] == [], (
        "the click on the span activated the anchor: that is the carry-away"
    )
    refusals = [line for line in found["logged"] if "left a consent-shaped link alone" in line]
    assert len(refusals) == 2, "the anchor refuses at its own leaf; the span refuses by the walk"
    assert all("target=_blank" in line for line in refusals), (
        "the reason named has to be the one that fired"
    )
    assert all(line.endswith('-> "https://cmp.example/branding"') for line in refusals), (
        "the log prints the offending node's href, not the leaf's empty one"
    )

    accepted = pages["wrapped-hash"]
    assert accepted["clicked"] == ["Tout accepter"], (
        "an anchor-shaped accept button is still accepted"
    )
    assert not any("left a consent-shaped link alone" in line for line in accepted["logged"]), (
        "a walk that refuses what cannot move is the bug this fix must not become"
    )


def test_a_control_the_page_takes_out_of_the_layout_is_left_alone(tmp_path: Path):
    """The branch the rrd badge walked through, without its ``target`` or its ``href``.

    ``el.click()`` is a DOM call and not a hit test, so a handler inside a hidden container runs.
    The 0x0 box on its own is not the reason — Didomi's accept button measured 0x0 and is still
    clicked, because nothing on that page had taken it out of the layout.
    """
    hidden = {
        "tag": "div",
        "attrs": {"role": "button"},
        "text": "Tout accepter",
        "box": [0, 0],
    }
    pages = by_name(
        run_clicker(
            tmp_path,
            [
                page(
                    "hidden-modal",
                    boxes=[
                        "Ce site utilise des cookies.",
                        {"text": "Télécharger le consentement", "style": {"display": "none"}},
                    ],
                    controls=[hidden, {"tag": "button", "attrs": {}, "text": "Accepter", "in": 0}],
                ),
                page(
                    "same-control-visible",
                    boxes=["Ce site utilise des cookies. Tout accepter"],
                    controls=[hidden],
                ),
            ],
        )
    )
    refused = pages["hidden-modal"]
    assert refused["clicked"] == ["Accepter"], "the visible accept is still the accept"
    lines = [line for line in refused["logged"] if "out of the layout" in line]
    assert len(lines) == 1, (
        "a hidden control is scanned again after every click, so the refusal has to be said once"
    )
    assert pages["same-control-visible"]["clicked"] == ["Tout accepter"], (
        "the same control in a box the page has not hidden is still clicked"
    )


def test_a_page_that_keeps_offering_accepts_spends_its_budget_and_says_so(tmp_path: Path):
    """Nothing counted before 2026-11-03, which is how one page reached 1 035 clicks.

    Five acceptance-shaped controls in one consent box is not a shape a real manager uses; the
    measured shapes need one click each. The budget is there for the page that does, and spending it
    is a log line rather than a silence, so "it stopped" is distinguishable from "it found nothing".
    """
    pages = by_name(
        run_clicker(
            tmp_path,
            [
                page(
                    "five-accepts",
                    boxes=["Ce site utilise des cookies pour mesurer son audience."],
                    controls=[
                        {"tag": "button", "attrs": {}, "text": f"Accepter {letter}"}
                        for letter in "abcde"
                    ],
                )
            ],
        )
    )
    found = pages["five-accepts"]
    assert found["clicked"] == ["Accepter a", "Accepter b", "Accepter c"]
    assert not found["capped"], "the clicker stopped on its own, not because the harness gave up"
    assert any(
        "clicked 3 consent-shaped controls in this page and stopped looking for more" in line
        for line in found["logged"]
    )


# ----------------------------------------------------------------------- the live switch


def frames_of(subscription: Any, event_type: str) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    while not subscription.queue.empty():
        frame = subscription.queue.get_nowait()
        if frame.type == event_type:
            frames.append(frame.payload)
    return frames


def test_the_switch_moves_the_surface_before_anything_is_relaunched(tmp_path: Path):
    """``wanted`` and ``launched`` are separate facts, and the surface says both.

    The settings layer cannot relaunch a tool server — a session belongs to the task that opened
    it — so the honest paint is "this is what is wanted, this is what is running, and they
    differ". A chip that read ``wanted`` alone would claim a change that had not happened.
    """
    bus = EventBus(replay_size=16)
    subscription = bus.subscribe(replay_from=0)
    session = BrowserSession(probe(headed=False), bus=bus)

    session.apply_config(config_at(tmp_path, MAXIMUS_HEADED="1"))

    painted = frames_of(subscription, "browser.status")
    assert painted == [
        {
            "available": True,
            "enabled": True,
            "headed": False,
            "wanted_headed": True,
            "pending_restart": True,
            "browser": "chromium-1248",
            "browser_path": "chrome.exe",
            "browser_source": "playwright-cache",
            "runtime": "@playwright/mcp 0.0.83 + @playwright/cli 0.1.22 via node.exe (bundled)",
            "isolated": True,
            "output_dir": "out",
            "problems": [],
        }
    ]
    bus.unsubscribe(subscription)


def test_a_relaunch_clears_the_pending_state_with_what_it_actually_started(tmp_path: Path):
    bus = EventBus(replay_size=16)
    subscription = bus.subscribe(replay_from=0)
    session = BrowserSession(probe(headed=False), bus=bus)
    session.apply_config(config_at(tmp_path, MAXIMUS_HEADED="1"))
    assert session.pending is True

    session.mark_launched(headed=True)

    assert session.pending is False and session.launched is True
    painted = frames_of(subscription, "browser.status")
    assert [frame["pending_restart"] for frame in painted] == [True, False]
    bus.unsubscribe(subscription)


def test_a_switch_that_could_not_be_applied_says_why_in_the_problems_field(tmp_path: Path):
    """"The switch moved and nothing happened" is only honest if the surface says so.

    The common case is a server the person defined themselves, which this build will not restart
    behind their back.
    """
    bus = EventBus(replay_size=16)
    subscription = bus.subscribe(replay_from=0)
    session = BrowserSession(probe(headed=False), bus=bus)
    session.apply_config(config_at(tmp_path, MAXIMUS_HEADED="1"))

    session.mark_pending("the playwright server was defined by you, not by this build")

    status = session.status()
    assert status.pending_restart is True
    assert status.problems[-1] == "the playwright server was defined by you, not by this build"
    painted = frames_of(subscription, "browser.status")
    assert "defined by you" in painted[-1]["problems"][-1]
    bus.unsubscribe(subscription)


def test_a_relaunch_reuses_the_runtime_and_browser_this_build_measured():
    """Nothing is re-resolved mid-session.

    A second opinion taken while the switch moves could pick a different binary and call it the
    same capability — a different profile and a different engine, with the chip unchanged.
    """
    session = BrowserSession(probe(headed=False))

    flipped = session.probe_for(True)

    assert flipped.headed is True
    assert flipped.runtime == session.probe.runtime
    assert flipped.browser == session.probe.browser
    assert flipped.isolated == session.probe.isolated


# --------------------------------------------------------------------- the relaunch


class StubOwner:
    """The two methods ``_rehead_browser`` uses, recording what it asked them for."""

    def __init__(self, spec: ServerSpec | None, *, problem: str = "") -> None:
        self._spec = spec
        self.problem = problem
        self.restarted: list[ServerSpec] = []

    def spec_for(self, name: str) -> ServerSpec | None:
        if self._spec is None or self._spec.name != name:
            return None
        return self._spec

    async def restart(self, spec: ServerSpec) -> str:
        self.restarted.append(spec)
        return self.problem


def running_spec(*, source: Source = "browser") -> ServerSpec:
    """A browser server that is up right now, started headless.

    The command line is the one the probe would have built with the switch off, so the test can
    tell a relaunch that carried the new flag from one that resent the old arguments.
    """
    return ServerSpec(
        name=BROWSER_SERVER,
        command="node.exe",
        args=("cli.js", "--headless", "--isolated"),
        source=source,
    )


async def test_the_head_switch_relaunches_the_server_this_build_started(tmp_path: Path):
    """The half of the switch that is not free, done properly.

    A shell console is decided per command, so that half is already live. A browser window is
    decided when the server launches it, so this half costs a relaunch — and the relaunched
    command line is what the switch asked for, not the one that was already running.
    """
    bus = EventBus(replay_size=16)
    subscription = bus.subscribe(replay_from=0)
    session = BrowserSession(probe(headed=False), bus=bus)
    session.apply_config(config_at(tmp_path, MAXIMUS_HEADED="1"))
    owner = StubOwner(running_spec())

    await _rehead_browser(session, owner, dismissed=False)

    assert len(owner.restarted) == 1
    assert "--headless" not in owner.restarted[0].args
    assert session.launched is True and session.pending is False
    painted = frames_of(subscription, "browser.status")
    assert painted[-1]["headed"] is True, "the surface the chip reads follows the relaunch"
    bus.unsubscribe(subscription)


async def test_a_server_the_user_defined_is_not_restarted_behind_their_back(tmp_path: Path):
    """``source="maximus"`` means a person wrote that command line.

    Rewriting it would be editing their configuration through a UI that never mentioned it, so
    the switch declines and says what to do instead.
    """
    session = BrowserSession(probe(headed=False), bus=EventBus(replay_size=16))
    session.apply_config(config_at(tmp_path, MAXIMUS_HEADED="1"))
    owner = StubOwner(running_spec(source="maximus"))

    await _rehead_browser(session, owner, dismissed=False)

    assert owner.restarted == [], "nothing was restarted"
    assert session.launched is False, "and the surface still says the window is hidden"
    assert "defined by you" in session.status().problems[-1]


async def test_a_row_removed_from_the_panel_is_not_started_again_by_the_switch(tmp_path: Path):
    """A removal is a decision, and a settings toggle does not get to overrule it.

    The hub keeps the command line after a stop, so this is the one path that could start the
    removed server again mid-session: the panel would go on hiding a row while a browser server ran
    behind it, which is the state ADR-081's remove exists to prevent. The answer is a sentence in
    the same field the other refusals use, because the switch did move — for the shell half.
    """
    session = BrowserSession(probe(headed=False), bus=EventBus(replay_size=16))
    session.apply_config(config_at(tmp_path, MAXIMUS_HEADED="1"))
    owner = StubOwner(running_spec())

    await _rehead_browser(session, owner, dismissed=True)

    assert owner.restarted == [], "the removed server stays stopped"
    assert session.launched is False and session.pending is True
    assert "removed from the server panel" in session.status().problems[-1]


async def test_a_relaunch_that_did_not_come_back_is_reported_not_claimed(tmp_path: Path):
    """A server that failed to restart is not a server running in the new mode.

    The old process is already gone by then, so claiming success would leave the chip saying
    "visible windows" about a browser that is not running at all.
    """
    session = BrowserSession(probe(headed=False), bus=EventBus(replay_size=16))
    session.apply_config(config_at(tmp_path, MAXIMUS_HEADED="1"))
    owner = StubOwner(running_spec(), problem="the server exited before it answered")

    await _rehead_browser(session, owner, dismissed=False)

    assert session.launched is False and session.pending is True
    assert "could not be restarted" in session.status().problems[-1]


async def test_no_running_server_still_answers_instead_of_going_silent(tmp_path: Path):
    """The switch moved and there is nothing to relaunch — which is a sentence, not a no-op."""
    session = BrowserSession(probe(headed=False), bus=EventBus(replay_size=16))
    session.apply_config(config_at(tmp_path, MAXIMUS_HEADED="1"))
    owner = StubOwner(None)

    await _rehead_browser(session, owner, dismissed=False)

    assert owner.restarted == []
    assert "not running" in session.status().problems[-1]


# --------------------------------------------------------------- the stop that reaches a page


class StubHub:
    """The two hub methods the stop asks, and a record of what it was told to do.

    Not a subclass of ``McpHub``: ``BrowserStop`` names the two methods it uses and nothing else,
    so the fake is two methods and a list rather than a hub with its gates, pipes and transports.
    """

    def __init__(
        self,
        *,
        connected: bool = True,
        text: str = "the browser was closed",
        is_error: bool = False,
        never_answers: bool = False,
    ) -> None:
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self._connected = connected
        self._text = text
        self._is_error = is_error
        self._never_answers = never_answers

    def is_connected(self, name: str) -> bool:
        return self._connected

    async def call(
        self, server: str, remote_name: str, arguments: dict[str, Any]
    ) -> SimpleNamespace:
        self.calls.append((server, remote_name, arguments))
        if self._never_answers:
            # A parked await with nothing that will ever set it: the only honest way to stand in
            # for a server that has stopped making progress.
            await asyncio.Event().wait()
        return SimpleNamespace(text=self._text, is_error=self._is_error)


async def test_a_turn_that_drove_the_browser_has_its_browser_closed():
    hub = StubHub()
    said = await BrowserStop(hub)(("playwright",))
    assert hub.calls == [("playwright", CLOSE_TOOL, {})]
    assert "closed the browser" in said


async def test_a_turn_that_never_touched_the_browser_closes_nothing():
    """A Stop pressed over a turn that never opened a window must not close one that is open.

    The window may be there from something else entirely, and the person watching it pressed Stop
    about the answer, not about the browser.
    """
    hub = StubHub()
    assert await BrowserStop(hub)(("windows-mcp",)) == ""
    assert hub.calls == []


async def test_no_servers_means_no_call_rather_than_a_guess_about_the_browser():
    hub = StubHub()
    assert await BrowserStop(hub)(()) == ""
    assert hub.calls == []


async def test_a_browser_server_named_something_else_is_left_alone():
    """The name comes from the probe, so a build on a different browser row is not stopped."""
    hub = StubHub()
    assert await BrowserStop(hub, server="browser")(("playwright",)) == ""
    assert hub.calls == []


def test_the_tool_it_asks_for_is_one_the_pinned_server_advertises():
    """The whole design rests on one remote tool name, so the capture is what pins it.

    A name invented here would pass every other test in this file and fail in a real browser. Sync
    on purpose: it reads a tracked file, and an async test doing that trips the async-path lint.
    """
    capture = (
        Path(__file__).resolve().parents[2]
        / "fixtures"
        / "mcp-captures"
        / "playwright-0.0.83.json"
    )
    advertised = {tool["name"] for tool in json.loads(capture.read_text(encoding="utf-8"))["tools"]}
    assert CLOSE_TOOL in advertised, f"{CLOSE_TOOL} is not a tool of the pinned server"


async def test_one_call_ends_every_page_rather_than_one_call_per_tab():
    """The measured chain opened a tab every 1.24 s; closing them one at a time loses that race."""
    hub = StubHub()
    await BrowserStop(hub)(("playwright",))
    assert len(hub.calls) == 1


async def test_a_server_that_is_not_connected_is_answered_without_being_asked():
    hub = StubHub(connected=False)
    said = await BrowserStop(hub)(("playwright",))
    assert hub.calls == []
    assert "not connected" in said


async def test_a_server_that_answers_with_a_problem_is_reported_and_not_raised():
    """A stop that fails is a sentence in the log, never an exception inside a cancelled turn."""
    hub = StubHub(text="the browser is already gone", is_error=True)
    said = await BrowserStop(hub)(("playwright",))
    assert "the browser is already gone" in said


async def test_a_server_that_never_answers_is_given_up_on_inside_its_own_budget():
    hub = StubHub(never_answers=True)
    started = asyncio.get_running_loop().time()
    said = await BrowserStop(hub, timeout_s=0.05)(("playwright",))
    elapsed = asyncio.get_running_loop().time() - started
    assert elapsed < 1.0, f"the stop's own clock did not fire: {elapsed:.2f} s"
    assert "did not answer" in said


def test_the_stop_cannot_outlive_the_time_a_cancelled_turn_is_given_to_settle():
    """``cancel_and_settle`` waits ``SETTLE_TIMEOUT_S`` for a turn to finish recording.

    A stop that could take longer than that would make the "new conversation" button refuse over a
    Stop that worked, which is the one mistake that button was rebuilt to stop making.
    """
    from maximus.agent.runtime import SETTLE_TIMEOUT_S

    assert STOP_TIMEOUT_S < SETTLE_TIMEOUT_S
