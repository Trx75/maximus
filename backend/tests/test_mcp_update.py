"""What one "check for a newer release" click may do, and what it says afterwards (ADR-088).

Nothing here reaches the network or installs anything real. The index lookup is replaced with a
canned answer, and the npm install is replaced with a recorder — except in the ``install_packages``
tests at the end, which really do start a subprocess (a script named ``install`` in the temporary
project) because exit codes, stderr and the timeout are the whole content of that function.

The two paths are tested apart on purpose. ``update_server`` writes one argument in this app's own
file; ``update_browser`` runs an installer inside a package tree. They share only the comparison and
the five outcome words, and the interesting failures are different on each side.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import sys
from collections.abc import Iterable
from pathlib import Path
from typing import Any

import pytest

from maximus.mcp.discovery import ServerSpec
from maximus.mcp.lifecycle import ServerController
from maximus.mcp.limits import ServerLimits
from maximus.mcp.own import McpServerStore
from maximus.mcp.releases import Newest
from maximus.mcp.update import (
    CURRENT,
    INSTALL_TIMEOUT_S,
    NPM_INSTALL,
    OUTCOMES,
    REFUSED,
    UNAVAILABLE,
    UNCHANGED,
    UPDATED,
    BrowserRow,
    InstalledPackage,
    _install_root,
    _installed_version,
    _result,
    _verdict,
    install_packages,
    update_browser,
    update_server,
)

# ------------------------------------------------------------------------- the fixtures

#: The five words the panel has a sentence for, spelled out here so the pin below reads as a list
#: of outcomes rather than as a call around a literal.
FIVE_WORDS = frozenset({"updated", "current", "unchanged", "refused", "unavailable"})


def own_file(
    tmp_path: Path,
    servers: dict[str, Any],
    *,
    disabled: tuple[str, ...] = (),
    dismissed: tuple[str, ...] = (),
) -> McpServerStore:
    """A definitions file with the entries named, written the way the panel writes one."""
    path = tmp_path / "mcp_servers.json"
    path.write_text(
        json.dumps(
            {"servers": servers, "disabled": list(disabled), "dismissed": list(dismissed)}
        ),
        encoding="utf-8",
    )
    store = McpServerStore(path)
    store.load()
    return store


def pinned_store(tmp_path: Path, *, enabled: bool = True) -> McpServerStore:
    return own_file(
        tmp_path,
        {"windows": {"command": "uvx", "args": ["windows-mcp==0.8.7"], "enabled": enabled}},
    )


def args_of(store: McpServerStore, name: str) -> tuple[str, ...]:
    """The command-line arguments one entry now holds, with the ``None`` case made a failure."""
    entry = store.get(name)
    assert entry is not None, f"{name} is not in {store.path.name}"
    return entry.args


class FakeController:
    """The tool-server seam, with the two methods the update path doing real bookkeeping.

    The rest of :class:`~maximus.mcp.lifecycle.ServerController` is present so this is the same
    contract ``McpOwner`` satisfies rather than a duck-typed approximation of it — the protocol is
    what the app hands over, and a stub answering only part of it would let the update path be
    tested against a narrower seam than it actually holds. The last test in this file is what checks
    that claim.
    """

    def __init__(
        self,
        *,
        running: ServerSpec | None = None,
        problem: str = "",
        raises: bool = False,
    ) -> None:
        self.running = running
        self.problem = problem
        self.raises = raises
        self.restarted: list[ServerSpec] = []
        self.started: list[ServerSpec] = []
        self.stopped: list[str] = []
        self.limited: list[tuple[str, ServerLimits]] = []

    def spec_for(self, name: str) -> ServerSpec | None:
        return self.running if self.running is not None and self.running.name == name else None

    async def restart(self, spec: ServerSpec) -> str:
        self.restarted.append(spec)
        if self.raises:
            raise RuntimeError("the owner task is gone")
        return self.problem

    async def start(self) -> tuple[str, ...]:
        return ()

    async def shutdown(self) -> None:
        return None

    async def start_one(self, spec: ServerSpec) -> str:
        self.started.append(spec)
        return ""

    async def stop(self, name: str, *, reason: str = "") -> bool:
        self.stopped.append(name)
        return True

    async def set_tool_enabled(self, server: str, tool: str, enabled: bool) -> str:
        return ""

    def set_limits(self, server: str, limits: ServerLimits) -> None:
        self.limited.append((server, limits))

    def set_head_allowed(self, server: str, allowed: bool) -> None:
        """Present to keep the contract whole (ADR-092); the update path never asks."""

    def set_head_mode(
        self, *, headed: bool, allowed: Iterable[str], refused: Iterable[str]
    ) -> None:
        """Present to keep the contract whole (ADR-092, ADR-110); the update path never asks."""

    def is_head_exempt(self, server: str) -> bool:
        """Present to keep the contract whole (ADR-110); the update path never asks."""
        return False


def answering(monkeypatch: pytest.MonkeyPatch, answers: dict[str, Newest]) -> list[str]:
    """Replace the index lookup with the answers named, and record which packages were asked for."""
    asked: list[str] = []

    async def fake(package: Any, **kwargs: Any) -> Newest:
        asked.append(package.name)
        answer = answers.get(package.name)
        assert answer is not None, f"the test named no answer for {package.name!r}"
        return Newest(
            package=package.name,
            ecosystem=package.ecosystem,
            version=answer.version,
            error=answer.error,
            detail=answer.detail,
            took_ms=12.5,
        )

    monkeypatch.setattr("maximus.mcp.update.newest", fake)
    return asked


def ok(version: str) -> Newest:
    return Newest(package="", ecosystem="", version=version)


def failed(error: str, detail: str = "") -> Newest:
    return Newest(package="", ecosystem="", error=error, detail=detail)


def browser_tree(tmp_path: Path) -> tuple[Path, str]:
    """A staged browser install: a project, its ``node_modules``, and the scoped entry point.

    The layout is the measured one — ``node_modules/@playwright/mcp/cli.js`` — because
    ``_install_root`` walks for the ``node_modules`` directory rather than counting levels, and a
    scoped package is the case a fixed count gets wrong.
    """
    root = tmp_path / "proj"
    package = root / "node_modules" / "@playwright" / "mcp"
    package.mkdir(parents=True)
    (root / "package.json").write_text(
        json.dumps({"dependencies": {"@playwright/mcp": "0.0.83"}}), encoding="utf-8"
    )
    (package / "cli.js").write_text("// the entry point\n", encoding="utf-8")
    return root, str(package / "cli.js")


def write_installed(root: Path, name: str, body: str) -> None:
    """One installed package's own manifest, exactly as given — including the broken spellings."""
    manifest = root / "node_modules" / name / "package.json"
    manifest.parent.mkdir(parents=True, exist_ok=True)
    manifest.write_text(body, encoding="utf-8")


def installed(root: Path, name: str, version: str) -> None:
    write_installed(root, name, json.dumps({"name": name, "version": version}))


def row(
    entry: str, *, source: str = "staged", versions: dict[str, str] | None = None
) -> BrowserRow:
    return BrowserRow(
        entry=entry,
        source=source,
        packages=tuple(
            InstalledPackage(name=name, version=version)
            for name, version in (versions or {"@playwright/mcp": "0.0.83"}).items()
        ),
    )


def recording_install(
    monkeypatch: pytest.MonkeyPatch, *, problem: str = "", write: bool = True
) -> list[list[str]]:
    """Replace the installer with a recorder of the specs it was handed, and an optional failure.

    ``write`` says whether the pretend install leaves the new version in the tree. A real npm that
    exits 0 does, and one held back by a lock file or an ``overrides`` entry does not — the second
    case is the one ``_installed_version`` exists to catch.
    """
    calls: list[list[str]] = []

    async def fake(npm: str, where: Path, specs: Any) -> str:
        taken = list(specs)
        calls.append(taken)
        if write:
            for spec in taken:
                name, _, version = spec.rpartition("@")
                installed(where, name, version)
        return problem

    monkeypatch.setattr("maximus.mcp.update.install_packages", fake)
    return calls


# ------------------------------------------------------------------- the words on the wire


def test_the_five_outcomes_are_the_whole_vocabulary() -> None:
    """``app/src/components/McpPanel.test.tsx`` pins the same five words in TypeScript.

    Nothing else keeps the two lists together: the panel has a sentence per word, and a sixth word
    arriving over the socket would be a state with nothing printed in front of it.
    """
    assert OUTCOMES == FIVE_WORDS


def test_a_word_outside_the_five_is_refused_where_it_is_made() -> None:
    """The guard sits at the construction site, so a typo cannot reach the socket."""
    with pytest.raises(ValueError):
        _result("windows", "upgraded")


def test_the_three_comparisons_are_internal_and_never_reach_the_panel() -> None:
    """``take``/``keep``/``unknown`` are the shared judgement; each path writes its own sentence."""
    assert _verdict("0.8.8", "0.8.7") == "take"
    assert _verdict("0.8.7", "0.8.8") == "keep"
    assert _verdict("0.8.8", "0.8.8") == "keep"
    assert _verdict("1.2.3rc1", "1.2.3") == "unknown"


def test_an_unpinned_row_takes_the_index_answer() -> None:
    """Nothing installed to compare against, and ADR-022 already refuses to start such a row.

    The newest release is the remedy for an unpinned row rather than a risk, which is why an empty
    ``current`` is ``take`` and not ``unknown``.
    """
    assert _verdict("0.8.8", "") == "take"


# ------------------------------------------------------------- one definition this build owns


async def test_a_row_at_the_newest_release_is_told_so_rather_than_shown_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """"There was nothing to do" and "nothing happened" are different sentences."""
    store = pinned_store(tmp_path)
    asked = answering(monkeypatch, {"windows-mcp": ok("0.8.7")})
    controller = FakeController(running=store.get("windows").spec())  # type: ignore[union-attr]

    result = await update_server("windows", store=store, mcp=controller)

    assert asked == ["windows-mcp"]
    assert result.outcome == CURRENT
    assert result.applied == "", "nothing was restarted, because nothing changed"
    assert result.latest == "0.8.7"
    assert result.index == "pypi"
    assert "nothing was changed" in result.detail
    assert controller.restarted == []
    assert args_of(store, "windows") == ("windows-mcp==0.8.7",)


async def test_a_newer_release_moves_the_pin_and_restarts_the_server(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = pinned_store(tmp_path)
    before = (tmp_path / "mcp_servers.json").read_bytes()
    answering(monkeypatch, {"windows-mcp": ok("0.8.8")})
    controller = FakeController(running=store.get("windows").spec())  # type: ignore[union-attr]

    result = await update_server("windows", store=store, mcp=controller)

    assert result.outcome == UPDATED
    assert result.applied == "live"
    assert "windows-mcp 0.8.7 → 0.8.8" in result.detail
    assert "restarted on it" in result.detail
    assert args_of(store, "windows") == ("windows-mcp==0.8.8",)
    assert [spec.args for spec in controller.restarted] == [("windows-mcp==0.8.8",)]
    written = (tmp_path / "mcp_servers.json").read_bytes()
    assert written != before
    assert b"windows-mcp==0.8.8" in written


async def test_the_answer_names_the_package_the_way_the_row_writes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An npm row's pin is spelled with ``@`` on the wire, not with the ``==`` this build prefers.

    The panel already shows the argument as written (``__main__.py`` reads it with
    ``package_spec_of``), and the browser path sends ``@playwright/mcp@0.0.83``. A field that
    re-spelled the separator would put two different strings for one pin in one window, and the
    sentence about the update would stop being checkable against the file it describes.
    """
    store = own_file(
        tmp_path,
        {"browser": {"command": "npx", "args": ["-y", "@playwright/mcp@0.0.83"]}},
    )
    answering(monkeypatch, {"@playwright/mcp": ok("0.0.84")})
    controller = FakeController(running=store.get("browser").spec())  # type: ignore[union-attr]

    result = await update_server("browser", store=store, mcp=controller)

    assert result.outcome == UPDATED
    assert result.index == "npm"
    assert result.package == "@playwright/mcp@0.0.83"
    assert result.latest == "0.0.84"
    assert args_of(store, "browser") == ("-y", "@playwright/mcp@0.0.84")


async def test_an_unpinned_row_is_pinned_by_the_update_rather_than_left_floating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``uvx windows-mcp`` loads, is refused only when the hub starts it, and names no version.

    The index's newest is the remedy for that row, so the click writes one: the separator comes from
    the runner (``discovery.pin_spelling``), and the row that used to name nothing now names
    ``0.8.8``. An earlier copy of ``repin`` cut the name short instead — ``windows-mc@0.8.8`` — and
    the pin rule accepted the result, because a truncated name is still an exact version.
    """
    store = own_file(tmp_path, {"windows": {"command": "uvx", "args": ["windows-mcp"]}})
    before = store.get("windows")
    assert before is not None and before.pin_problem() is not None, "an unpinned row loads, refused"
    answering(monkeypatch, {"windows-mcp": ok("0.8.8")})

    result = await update_server("windows", store=store, mcp=None)

    assert result.outcome == UPDATED
    assert result.package == "windows-mcp"
    assert "(unpinned) → 0.8.8" in result.detail
    assert args_of(store, "windows") == ("windows-mcp==0.8.8",)
    after = store.get("windows")
    assert after is not None and after.pin_problem() is None, "startable after the click"


async def test_the_extra_pins_a_uv_row_carries_beside_its_package_survive_an_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``uvx --with=mcp==1.30.0 --with=somelib==1.64.1 some-server==0.3.2`` — the
    ``--with`` pins are held there on purpose.

    A uv row can carry pins on runtime dependencies beside its package, and an update that rewrote
    either ``--with`` argument would break the row it was refreshing. The shape is the one the
    shipped search row carried — a pin on mcp because 2.x dropped the module the package imports
    (ADR-075) and, from ADR-182, a pin on the browser library whose manifest names the chromium
    build its tools launch — and the row that carried it, and its pins, left with ADR-183. So the
    row here is invented rather than shipped, which is what a ``--with`` row is now: one a person
    wrote themselves.
    """
    store = own_file(
        tmp_path,
        {
            "carries": {
                "command": "uvx",
                "args": [
                    "--with=mcp==1.30.0",
                    "--with=somelib==1.64.1",
                    "some-server==0.3.2",
                ],
            }
        },
    )
    answering(monkeypatch, {"some-server": ok("0.4.0")})

    result = await update_server("carries", store=store, mcp=None)

    assert result.outcome == UPDATED
    args = args_of(store, "carries")
    assert "--with=mcp==1.30.0" in args, "the second pin is not the one being updated"
    # Every `--with` argument survives exactly as it stood — no version spelled a second time here.
    assert [a for a in args if a.startswith("--with=")] == [
        "--with=mcp==1.30.0",
        "--with=somelib==1.64.1",
    ], "a repin moves the package version and no other pin"
    assert args[-1] == "some-server==0.4.0"


async def test_a_switched_off_definition_is_written_but_not_started(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = pinned_store(tmp_path, enabled=False)
    answering(monkeypatch, {"windows-mcp": ok("0.8.8")})
    controller = FakeController()

    result = await update_server("windows", store=store, mcp=controller)

    assert result.outcome == UPDATED
    assert result.applied == "restart"
    assert "switched off" in result.detail
    assert controller.restarted == []


async def test_a_row_whose_command_is_a_path_is_refused_rather_than_guessed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The path *is* the pin, and there is no index that knows about ``D:\\tools\\server.exe``."""
    store = own_file(
        tmp_path, {"local": {"command": r"D:\tools\mcp-server.exe", "args": ["--stdio"]}}
    )
    asked = answering(monkeypatch, {})

    result = await update_server("local", store=store, mcp=None)

    assert result.outcome == REFUSED
    assert asked == [], "a row with no package must not ask an index anything"
    assert "the path is what pins it" in result.detail


async def test_a_row_defined_in_another_tool_s_configuration_is_not_touched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The name is not in this file, so this build has nothing to write. (ADR-022)"""
    store = pinned_store(tmp_path)
    before = (tmp_path / "mcp_servers.json").read_bytes()
    answering(monkeypatch, {})

    result = await update_server("github", store=store, mcp=None)

    assert result.outcome == REFUSED
    assert "another tool's configuration" in result.detail
    assert (tmp_path / "mcp_servers.json").read_bytes() == before


async def test_an_index_that_did_not_answer_changes_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = pinned_store(tmp_path)
    before = (tmp_path / "mcp_servers.json").read_bytes()
    answering(monkeypatch, {"windows-mcp": failed("unreachable", "ConnectError")})

    result = await update_server("windows", store=store, mcp=FakeController())

    assert result.outcome == UNAVAILABLE
    assert result.latest == ""
    assert result.index == "pypi"
    assert "pypi index (ConnectError)" in result.detail
    assert (tmp_path / "mcp_servers.json").read_bytes() == before


async def test_an_index_naming_an_older_release_leaves_the_row_higher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A person who installed a newer version by hand is not moved backwards by a click."""
    store = own_file(tmp_path, {"windows": {"command": "uvx", "args": ["windows-mcp==0.9.0"]}})
    answering(monkeypatch, {"windows-mcp": ok("0.8.8")})

    result = await update_server("windows", store=store, mcp=FakeController())

    assert result.outcome == CURRENT
    assert args_of(store, "windows") == ("windows-mcp==0.9.0",)


async def test_a_version_this_build_cannot_order_leaves_the_pin_and_says_which_two(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``1.2.3rc1`` is an exact pin the pin rule accepts, and it is not comparable here.

    The refusal is the point: a sort that happened to like the other string is not a reason to move
    a row, so the two strings are named and the file is left byte-identical.
    """
    store = own_file(tmp_path, {"edgy": {"command": "uvx", "args": ["edgy-pkg==1.2.3rc1"]}})
    before = (tmp_path / "mcp_servers.json").read_bytes()
    answering(monkeypatch, {"edgy-pkg": ok("1.2.3")})

    result = await update_server("edgy", store=store, mcp=None)

    assert result.outcome == UNCHANGED
    assert "cannot order against it" in result.detail
    assert "1.2.3rc1" in result.detail and "1.2.3" in result.detail
    assert (tmp_path / "mcp_servers.json").read_bytes() == before


async def test_an_index_answering_a_floating_tag_never_reaches_the_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The comparison refuses it before the pin rule is ever asked.

    No real index answers ``latest`` as a version — which is why the PyPI lookup reads the releases
    map rather than a dist-tag — but the case is what the guard is for. Measured here: the answer is
    ``unchanged`` and not ``refused``, because ``compare`` cannot order ``latest`` and stops there,
    so ``store.repin`` is not called at all. The pin rule is the second line of defence rather than
    the first, and its own refusal is pinned in ``tests/test_mcp.py``.
    """
    store = pinned_store(tmp_path)
    before = (tmp_path / "mcp_servers.json").read_bytes()
    answering(monkeypatch, {"windows-mcp": ok("latest")})
    controller = FakeController(running=store.get("windows").spec())  # type: ignore[union-attr]

    result = await update_server("windows", store=store, mcp=controller)

    assert result.outcome == UNCHANGED
    assert result.latest == "latest"
    assert "cannot order against it" in result.detail
    assert controller.restarted == []
    assert (tmp_path / "mcp_servers.json").read_bytes() == before
    assert args_of(store, "windows") == ("windows-mcp==0.8.7",)


async def test_a_server_that_does_not_come_back_still_reports_the_version_that_moved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The change is on disk; the sentence has to say both halves."""
    store = pinned_store(tmp_path)
    answering(monkeypatch, {"windows-mcp": ok("0.8.8")})
    controller = FakeController(problem="the process exited before it advertised")

    result = await update_server("windows", store=store, mcp=controller)

    assert result.outcome == UPDATED
    assert result.applied == "restart"
    assert "did not come back: the process exited" in result.detail


async def test_a_dead_owner_task_is_a_sentence_and_not_a_lost_click(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = pinned_store(tmp_path)
    answering(monkeypatch, {"windows-mcp": ok("0.8.8")})
    controller = FakeController(raises=True)

    result = await update_server("windows", store=store, mcp=controller)

    assert result.outcome == UPDATED
    assert "RuntimeError: the owner task is gone" in result.detail


async def test_a_process_with_no_tool_servers_running_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = pinned_store(tmp_path)
    answering(monkeypatch, {"windows-mcp": ok("0.8.8")})

    result = await update_server("windows", store=store, mcp=None)

    assert result.applied == "restart"
    assert "no tool servers running" in result.detail


async def test_the_answer_carries_how_long_the_request_took(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The panel prints a duration, so the number has to be the request's and not a guess."""
    store = pinned_store(tmp_path)
    calls = iter([100.0, 100.4])
    answering(monkeypatch, {"windows-mcp": ok("0.8.7")})

    result = await update_server("windows", store=store, mcp=None, clock=lambda: next(calls))

    assert result.took_ms == 400.0


async def test_two_clicks_do_not_write_the_definitions_file_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The panel's disabled button is a courtesy; the guard is ``mcp/update.py::_serial``.

    Commands run on their own tasks, so two clicks really can overlap, and two ``repin`` calls read
    the same snapshot of the file — the later write loses the earlier one. The order list is what
    proves the queue: with the lock removed, the two lookups interleave and this fails.
    """
    store = own_file(
        tmp_path,
        {
            "a": {"command": "uvx", "args": ["pkg-a==1.0.0"]},
            "b": {"command": "uvx", "args": ["pkg-b==1.0.0"]},
        },
    )
    order: list[str] = []

    async def slow(package: Any, **kwargs: Any) -> Newest:
        order.append(f"start {package.name}")
        await asyncio.sleep(0.02)
        order.append(f"end {package.name}")
        return Newest(package=package.name, ecosystem="pypi", version="2.0.0")

    monkeypatch.setattr("maximus.mcp.update.newest", slow)

    first, second = await asyncio.gather(
        update_server("a", store=store, mcp=None),
        update_server("b", store=store, mcp=None),
    )

    assert (first.outcome, second.outcome) == (UPDATED, UPDATED)
    assert order in (
        ["start pkg-a", "end pkg-a", "start pkg-b", "end pkg-b"],
        ["start pkg-b", "end pkg-b", "start pkg-a", "end pkg-a"],
    ), f"the two updates interleaved: {order}"
    assert args_of(store, "a") == ("pkg-a==2.0.0",)
    assert args_of(store, "b") == ("pkg-b==2.0.0",)


# ------------------------------------------------------------- the built-in browser row


async def test_a_build_with_no_browser_runtime_says_there_is_nothing_to_update(
    tmp_path: Path,
) -> None:
    store = own_file(tmp_path, {})
    result = await update_browser(
        "playwright", store=store, mcp=None, row=BrowserRow(entry="", source="none")
    )

    assert result.outcome == REFUSED
    assert "no browser runtime installed" in result.detail


async def test_an_install_the_person_pointed_at_is_not_written_into(tmp_path: Path) -> None:
    """``[browser].mcp_entry`` named a directory this build did not stage. (ADR-035)"""
    store = own_file(tmp_path, {})
    result = await update_browser(
        "playwright",
        store=store,
        mcp=None,
        row=BrowserRow(
            entry=r"C:\someone\else\node_modules\@playwright\mcp\cli.js", source="configured"
        ),
    )

    assert result.outcome == REFUSED
    assert "[browser].mcp_entry" in result.detail
    assert "did not stage" in result.detail


async def test_an_entry_point_outside_a_package_tree_is_refused(tmp_path: Path) -> None:
    store = own_file(tmp_path, {})
    loose = tmp_path / "tools" / "cli.js"
    loose.parent.mkdir()
    loose.write_text("// not a package\n", encoding="utf-8")

    result = await update_browser("playwright", store=store, mcp=None, row=row(str(loose)))

    assert result.outcome == REFUSED
    assert "not inside a node_modules directory" in result.detail


async def test_a_tree_with_no_manifest_is_refused_because_npm_installs_above_it(
    tmp_path: Path,
) -> None:
    """Measured 2026-10-24: run from a directory with no ``package.json``, npm walks *up*.

    A staged bundle is exactly this shape — ``scripts/package.ps1`` copies ``node_modules`` and
    writes no manifest — so the refusal names the rebuild instead of writing next to the bundle.
    """
    store = own_file(tmp_path, {})
    root, entry = browser_tree(tmp_path)
    (root / "package.json").unlink()

    result = await update_browser("playwright", store=store, mcp=None, row=row(entry))

    assert result.outcome == REFUSED
    assert "no package.json" in result.detail
    assert "nearest project" in result.detail
    assert "package.ps1" in result.detail


async def test_a_machine_with_no_npm_is_told_how_its_bundle_is_updated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A bundle carries ``node.exe`` and nothing else, so there is no installer to ask."""
    store = own_file(tmp_path, {})
    root, entry = browser_tree(tmp_path)
    monkeypatch.setattr("maximus.mcp.update.shutil.which", lambda name: None)

    result = await update_browser("playwright", store=store, mcp=None, row=row(entry))

    assert result.outcome == UNAVAILABLE
    assert "no npm on this machine" in result.detail
    assert "package.ps1" in result.detail
    assert (root / "package.json").is_file(), "a refusal must not have touched the tree"


async def test_a_row_whose_packages_are_unknown_is_refused(tmp_path: Path) -> None:
    """Naming a newer version requires knowing which version is running now."""
    store = own_file(tmp_path, {})
    _, entry = browser_tree(tmp_path)

    result = await update_browser(
        "playwright", store=store, mcp=None, row=BrowserRow(entry=entry, source="staged")
    )

    assert result.outcome == REFUSED
    assert "cannot say which packages" in result.detail


async def test_both_packages_already_newest_installs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The common case on a machine that has not changed, and the one that must not run npm.

    The two versions are the measured ones for this repo's ``node_modules`` on 2026-10-24, which is
    why every row on this machine reports this outcome today.
    """
    store = own_file(tmp_path, {})
    _, entry = browser_tree(tmp_path)
    asked = answering(
        monkeypatch, {"@playwright/mcp": ok("0.0.83"), "@playwright/cli": ok("0.1.22")}
    )
    installs = recording_install(monkeypatch)

    result = await update_browser(
        "playwright",
        store=store,
        mcp=None,
        row=row(entry, versions={"@playwright/mcp": "0.0.83", "@playwright/cli": "0.1.22"}),
    )

    assert result.outcome == CURRENT
    assert result.index == "npm"
    assert asked == ["@playwright/mcp", "@playwright/cli"]
    assert installs == []
    assert "already the newest releases npm names" in result.detail


async def test_one_package_behind_installs_that_one_and_restarts_the_same_command_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The entry point is a path, so the restart reuses the spec already in use.

    That is also what keeps a ``--headless`` flag decided by the head switch from being rewritten
    here: the install replaced the files behind the path, not the arguments.
    """
    store = own_file(tmp_path, {})
    root, entry = browser_tree(tmp_path)
    answering(monkeypatch, {"@playwright/mcp": ok("0.0.84"), "@playwright/cli": ok("0.1.22")})
    installs = recording_install(monkeypatch)
    running = ServerSpec(
        name="playwright", command="node", args=(entry, "--headless"), source="browser"
    )
    controller = FakeController(running=running)

    result = await update_browser(
        "playwright",
        store=store,
        mcp=controller,
        row=row(entry, versions={"@playwright/mcp": "0.0.83", "@playwright/cli": "0.1.22"}),
    )

    assert result.outcome == UPDATED
    assert result.applied == "live"
    assert installs == [["@playwright/mcp@0.0.84"]], "only the package behind is installed"
    assert controller.restarted == [running]
    assert "@playwright/mcp 0.0.83 → 0.0.84" in result.detail
    assert f"into {root}" in result.detail
    assert "restarted on it" in result.detail


async def test_an_index_that_did_not_answer_for_one_package_installs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = own_file(tmp_path, {})
    _, entry = browser_tree(tmp_path)
    answering(monkeypatch, {"@playwright/mcp": failed("timeout", "ReadTimeout")})
    installs = recording_install(monkeypatch)

    result = await update_browser("playwright", store=store, mcp=None, row=row(entry))

    assert result.outcome == UNAVAILABLE
    assert result.package == "@playwright/mcp@0.0.83"
    assert installs == []
    assert "npm index (ReadTimeout)" in result.detail


async def test_an_index_answering_something_that_is_not_a_version_installs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """npm's ``version`` field is only required to be a non-empty string (see ``_newest_npm``).

    So a registry can hand this module a word, and the row must be left where it is with both
    strings printed rather than installed at. Not a shape the measured ``@playwright/mcp`` answer
    showed — its ``version`` is ``0.0.83``.
    """
    store = own_file(tmp_path, {})
    _, entry = browser_tree(tmp_path)
    answering(monkeypatch, {"@playwright/mcp": ok("next")})
    installs = recording_install(monkeypatch)

    result = await update_browser("playwright", store=store, mcp=None, row=row(entry))

    assert result.outcome == UNCHANGED
    assert installs == []
    assert "cannot order against it" in result.detail
    assert "next" in result.detail


async def test_a_build_suffix_version_compares_as_its_base_and_installs_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Measured, and worth pinning because it reads as a bug until you see the sentence.

    ``release_numbers`` drops everything after the first ``-`` or ``+``, so an installed
    ``0.0.84-alpha`` compares *equal* to npm's ``0.0.84`` and the row is reported ``current``.
    Nothing is installed and nothing is restarted — the safe direction — and the detail prints both
    strings verbatim, so the discrepancy is visible rather than hidden. Treating a semver
    prerelease as older than its base would be a different rule, and a wrong one for the
    ``1.2.3-1`` epochs the same split also handles.
    """
    store = own_file(tmp_path, {})
    _, entry = browser_tree(tmp_path)
    answering(monkeypatch, {"@playwright/mcp": ok("0.0.84")})
    installs = recording_install(monkeypatch)

    result = await update_browser(
        "playwright",
        store=store,
        mcp=None,
        row=row(entry, versions={"@playwright/mcp": "0.0.84-alpha"}),
    )

    assert result.outcome == CURRENT
    assert installs == []
    assert "0.0.84-alpha (npm names 0.0.84)" in result.detail


async def test_an_installer_that_fails_reports_npm_s_own_words(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = own_file(tmp_path, {})
    _, entry = browser_tree(tmp_path)
    answering(monkeypatch, {"@playwright/mcp": ok("0.0.84")})
    recording_install(monkeypatch, problem="npm stopped with exit 1: EACCES permission denied")
    controller = FakeController(
        running=ServerSpec(name="playwright", command="node", source="browser")
    )

    result = await update_browser("playwright", store=store, mcp=controller, row=row(entry))

    assert result.outcome == UNAVAILABLE
    assert "EACCES" in result.detail
    assert controller.restarted == [], "a failed install must not restart a server onto nothing"


async def test_a_green_installer_that_left_the_tree_alone_is_not_reported_as_updated(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The version is read back out of the tree rather than taken from npm's exit code.

    A lock file, a cache or an ``overrides`` entry can leave the old version in place while npm
    exits 0. The panel is not told about a version this build did not read.
    """
    store = own_file(tmp_path, {})
    root, entry = browser_tree(tmp_path)
    installed(root, "@playwright/mcp", "0.0.83")
    answering(monkeypatch, {"@playwright/mcp": ok("0.0.84")})
    recording_install(monkeypatch, write=False)
    controller = FakeController(
        running=ServerSpec(name="playwright", command="node", source="browser")
    )

    result = await update_browser("playwright", store=store, mcp=controller, row=row(entry))

    assert result.outcome == UNCHANGED
    assert "still reads 0.0.83 in its own manifest" in result.detail
    assert controller.restarted == []


async def test_a_removed_row_updates_its_files_and_starts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A dismissed row whose process comes back is the state ADR-081 exists to prevent."""
    store = own_file(tmp_path, {}, dismissed=("playwright",))
    _, entry = browser_tree(tmp_path)
    answering(monkeypatch, {"@playwright/mcp": ok("0.0.84")})
    recording_install(monkeypatch)
    controller = FakeController(
        running=ServerSpec(name="playwright", command="node", source="browser")
    )

    result = await update_browser("playwright", store=store, mcp=controller, row=row(entry))

    assert result.outcome == UPDATED
    assert result.applied == "restart"
    assert "removed from the panel" in result.detail
    assert controller.restarted == []


async def test_a_switched_off_row_updates_its_files_and_starts_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = own_file(tmp_path, {}, disabled=("playwright",))
    _, entry = browser_tree(tmp_path)
    answering(monkeypatch, {"@playwright/mcp": ok("0.0.84")})
    recording_install(monkeypatch)
    controller = FakeController(
        running=ServerSpec(name="playwright", command="node", source="browser")
    )

    result = await update_browser("playwright", store=store, mcp=controller, row=row(entry))

    assert result.outcome == UPDATED
    assert "switched off" in result.detail
    assert controller.restarted == []


async def test_a_browser_server_not_running_in_this_process_says_which_one_will(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = own_file(tmp_path, {})
    _, entry = browser_tree(tmp_path)
    answering(monkeypatch, {"@playwright/mcp": ok("0.0.84")})
    recording_install(monkeypatch)

    result = await update_browser("playwright", store=store, mcp=FakeController(), row=row(entry))

    assert result.outcome == UPDATED
    assert result.applied == "restart"
    assert "not running in this process" in result.detail


async def test_a_browser_server_that_does_not_come_back_still_reports_the_install(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = own_file(tmp_path, {})
    _, entry = browser_tree(tmp_path)
    answering(monkeypatch, {"@playwright/mcp": ok("0.0.84")})
    recording_install(monkeypatch)
    controller = FakeController(
        running=ServerSpec(name="playwright", command="node", source="browser"),
        problem="the process exited before it advertised",
    )

    result = await update_browser("playwright", store=store, mcp=controller, row=row(entry))

    assert result.outcome == UPDATED
    assert "did not come back" in result.detail


async def test_two_browser_updates_do_not_install_into_one_tree_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two installs into one ``node_modules`` tree is worse than two writes losing one.

    Same lock as the definitions file, same shape of proof: the recorder says when each install
    started and finished, and the two intervals must not overlap.
    """
    store = own_file(tmp_path, {})
    _, entry = browser_tree(tmp_path)
    order: list[str] = []

    async def slow_newest(package: Any, **kwargs: Any) -> Newest:
        return Newest(package=package.name, ecosystem="npm", version="0.0.90")

    async def slow_install(npm: str, where: Path, specs: Any) -> str:
        order.append("start")
        await asyncio.sleep(0.02)
        order.append("end")
        return ""

    monkeypatch.setattr("maximus.mcp.update.newest", slow_newest)
    monkeypatch.setattr("maximus.mcp.update.install_packages", slow_install)

    await asyncio.gather(
        update_browser("playwright", store=store, mcp=None, row=row(entry)),
        update_browser("playwright", store=store, mcp=None, row=row(entry)),
    )

    assert order == ["start", "end", "start", "end"], f"two installs overlapped: {order}"


# ------------------------------------------------------------------ the installer itself


def test_the_installer_is_told_to_take_exactly_one_version_and_run_nothing_it_fetches() -> None:
    """``--ignore-scripts`` is the flag that matters for trust.

    A package's ``preinstall`` and ``postinstall`` run arbitrary code at install time, and
    Playwright's own installs a browser — 437 MB (``scripts/package.ps1 -BrowserCache``, measured
    2026-10-15) — which a person who clicked "update the tool" did not ask for. ``--save-exact``
    keeps the manifest in the shape the pin rule reads: measured 2026-10-24, it wrote
    ``"ms": "2.1.3"`` and not ``"^2.1.3"``.
    """
    assert NPM_INSTALL[0] == "install"
    assert "--ignore-scripts" in NPM_INSTALL
    assert "--save-exact" in NPM_INSTALL


def test_an_install_is_given_three_minutes_and_says_so() -> None:
    """The alternative to a bound is a click that never comes back.

    Generous on purpose: one small package took 2 s in the scratch directory measured 2026-10-24,
    and an index having a bad day should produce a sentence rather than a spinner.
    """
    assert INSTALL_TIMEOUT_S == 180.0


async def test_the_installer_reports_a_non_zero_exit_with_npm_s_own_words(tmp_path: Path) -> None:
    """npm's stderr is the only place the reason is written down, so it is passed through.

    The subprocess is real and the script is named ``install`` because that is the first argument
    the function puts after the executable — which is also what makes the test honest about the
    argument order the real npm would receive.
    """
    script = tmp_path / "install"
    script.write_text(
        "import sys\nprint('npm ERR! code EACCES', file=sys.stderr)\nsys.exit(1)\n",
        encoding="utf-8",
    )

    problem = await install_packages(sys.executable, tmp_path, ["pkg@1.0.0"])

    assert "npm stopped with exit 1" in problem
    assert "EACCES" in problem


async def test_the_installer_stops_an_install_that_never_comes_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The bound is enforced and not merely stated; the tree may be half written when it bites."""
    monkeypatch.setattr("maximus.mcp.update.INSTALL_TIMEOUT_S", 0.3)
    script = tmp_path / "install"
    script.write_text("import time\ntime.sleep(30)\n", encoding="utf-8")

    problem = await install_packages(sys.executable, tmp_path, ["pkg@1.0.0"])

    assert "did not finish within" in problem
    assert "may be half written" in problem


async def test_the_installer_names_the_failure_when_there_is_nothing_to_run(tmp_path: Path) -> None:
    problem = await install_packages(str(tmp_path / "no-such-npm"), tmp_path, ["pkg@1.0.0"])

    assert "could not be started" in problem
    assert "FileNotFoundError" in problem or "NotADirectoryError" in problem


# ------------------------------------------------------------------- the two path helpers


def test_the_install_root_is_the_directory_whose_node_modules_the_entry_came_out_of(
    tmp_path: Path,
) -> None:
    """Walked rather than counted: a scoped package sits two levels below ``node_modules``."""
    root, entry = browser_tree(tmp_path)

    assert _install_root(Path(entry)) == root


def test_an_entry_point_with_no_node_modules_ancestor_has_no_install_root(tmp_path: Path) -> None:
    assert _install_root(tmp_path / "tools" / "cli.js") is None


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (json.dumps({"name": "@playwright/mcp", "version": "0.0.84"}), "0.0.84"),
        (json.dumps({"name": "@playwright/mcp"}), ""),
        (json.dumps({"name": "@playwright/mcp", "version": ""}), ""),
        (json.dumps({"version": [1, 2]}), "[1, 2]"),
        ("[]", ""),
        ("{ not json", ""),
    ],
    ids=["version", "no key", "empty", "list value", "array body", "unparseable"],
)
def test_the_installed_version_is_a_string_whatever_the_manifest_says(
    tmp_path: Path, body: str, expected: str
) -> None:
    """A missing or unreadable manifest is ``""`` and not a crash — the caller compares it to one.

    The list-valued case is the one that could otherwise return a list and compare unequal to every
    version string forever: the value is stringified, so a manifest holding ``"version": [1, 2]``
    reads as ``"[1, 2]"`` and the caller reports the mismatch rather than looping.
    """
    root, _ = browser_tree(tmp_path)
    write_installed(root, "@playwright/mcp", body)

    assert _installed_version(root, "@playwright/mcp") == expected


def test_the_controller_seam_the_update_path_uses_is_the_one_the_app_hands_over() -> None:
    """The fake above is checked against the protocol, so a widened seam fails here."""
    controller: ServerController = FakeController()

    assert controller.spec_for("playwright") is None


@pytest.mark.parametrize(
    ("function", "expected"),
    [
        (update_server, ["name", "store", "mcp", "clock"]),
        (update_browser, ["name", "store", "mcp", "row", "clock"]),
    ],
    ids=["owned", "browser"],
)
def test_the_way_in_takes_a_row_name_and_this_build_s_own_records(
    function: Any, expected: list[str]
) -> None:
    """The socket carries a row *name* and nothing else (``mcp.update`` in ``lib/protocol.ts``).

    So there is no path from a frame to a package name, a version or a directory: the store, the
    controller and the ``BrowserRow`` all come from this process. The signatures are pinned rather
    than trusted, because a parameter added later that took a string off the wire would have to be
    argued for in this test before it could be written anywhere else.
    """
    assert list(inspect.signature(function).parameters) == expected
