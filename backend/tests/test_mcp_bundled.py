"""The environment a packaged bundle carries, and the row that runs out of it (ADR-095, ADR-183).

Nothing here starts a subprocess or touches a real bundle: a staged environment is *shaped* —
``tools/mcp/python/python.exe`` and a ``.dist-info`` directory next to it in ``Lib/site-packages``
— because every claim this module makes is a filesystem read and a version comparison. The claims
that need a real interpreter (does ``python -m windows_mcp serve`` answer the MCP handshake, how
many tools does it advertise) are measured by ``scripts/portable-probe.mjs`` against the bundle
that ``scripts/package.ps1 -McpTools`` actually staged, and the numbers they print are written
into README and docs/TESTING.md rather than asserted here.

What is asserted here is the part that can break in a unit: which path is looked for, what a
version mismatch does, which rows this build is allowed to rewrite, and which rows it must not.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any

import pytest

from maximus.mcp import bundled
from maximus.mcp.bundled import (
    BUNDLED_PYTHON,
    bundle_roots,
    bundled_server,
    dist_version,
    environment,
    is_bundled_command,
)
from maximus.mcp.client import McpHub
from maximus.mcp.discovery import ServerSpec
from maximus.mcp.own import (
    DEFAULT_SERVERS,
    SUPERSEDED_DEFAULTS,
    McpServerStore,
    OwnServer,
    required_version,
    shipped_defaults,
)
from maximus.mcp.update import REFUSED, update_server

#: The one version this build pins a bundle check to, spelled the way a ``.dist-info`` directory
#: spells it. Literal on purpose: a test that read it back out of ``DEFAULT_SERVERS`` could not
#: catch a bundle check that had been loosened to accept anything. The dict used to carry the
#: retired search package beside this one — ADR-183 took that row, its package and its entry here
#: out together.
STAGED = {"windows-mcp": "0.8.8"}


def stage(root: Path, dists: dict[str, str] | None = None, *, interpreter: bool = True) -> Path:
    """Write the shape of a staged environment under ``root``; return the interpreter path.

    The directory names use underscores where the project name has a dash, which is what pip
    writes and what :func:`dist_version` has to survive.
    """
    python = root.joinpath(*BUNDLED_PYTHON)
    if interpreter:
        python.parent.mkdir(parents=True, exist_ok=True)
        python.write_bytes(b"")
    site = python.parent / "Lib" / "site-packages"
    for dist, version in (dists if dists is not None else STAGED).items():
        stem = dist.replace("-", "_")
        site.joinpath(f"{stem}-{version}.dist-info").mkdir(parents=True, exist_ok=True)
    return python


@pytest.fixture
def no_bundle(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """A machine with nothing staged, whatever the real checkout on this disk happens to hold."""
    monkeypatch.setattr(bundled, "bundle_roots", lambda: (tmp_path / "empty",))


# ---------------------------------------------------------------------------- the finder


def test_the_path_a_bundle_is_expected_at_is_the_one_package_ps1_writes():
    """One spelling of the staged path, shared by the builder and the reader.

    ``scripts/package.ps1`` builds ``tools/mcp/python`` from a string in PowerShell, and this is
    the string the backend reads. They cannot be checked against each other in a test, so the
    probe scripts assert the built bundle against this constant instead — which only works if
    this constant is the thing the reader uses, rather than a path written out at each call site.
    """
    assert BUNDLED_PYTHON == ("tools", "mcp", "python", "python.exe")
    assert bundle_roots(), "a development checkout must find at least one candidate root"


def test_nothing_staged_is_a_refusal_that_names_where_it_looked(tmp_path: Path):
    env, problem = environment((tmp_path,))
    assert env is None
    assert problem.startswith("no Python environment bundled with this build")
    assert str(tmp_path / "tools" / "mcp" / "python" / "python.exe") in problem
    # The remedy has to be in the sentence, because this is the sentence a person reads on the
    # panel: two commands they can run, not a state they have to interpret.
    assert "fetch-mcp-env.ps1" in problem and "package.ps1" in problem


def test_a_staged_environment_is_found_and_its_versions_are_read(tmp_path: Path):
    python = stage(tmp_path)
    env, problem = environment((tmp_path,))
    assert problem == ""
    assert env is not None and env.python == python
    assert env.versions == STAGED


def test_a_dist_info_name_is_matched_the_way_pip_spells_it(tmp_path: Path):
    site = tmp_path / "Lib" / "site-packages"
    # The underscore spelling pip writes, the dash spelling PyPI writes, and the case difference
    # between the two — the three ways one distribution name stops matching its own directory.
    site.joinpath("windows_mcp-0.8.8.dist-info").mkdir(parents=True)
    site.joinpath("mcp-1.30.0.dist-info").mkdir(parents=True)
    assert dist_version(site, "windows-mcp") == "0.8.8"
    assert dist_version(site, "MCP") == "1.30.0"
    assert dist_version(site, "mcp") == "1.30.0"
    assert dist_version(site, "some-missing-distribution") == ""
    assert dist_version(site / "nowhere", "mcp") == "", "a missing directory is not an error"


def test_a_bundle_at_another_version_is_refused_and_says_both_versions(tmp_path: Path):
    """A bundle nobody rebuilt after the pin moved must not run.

    A ``python -m windows_mcp serve`` line has no package spec in it for the pin rule to read —
    the path is the pin — so this comparison is the only thing between a stale ``tools/mcp`` and
    a server this build never measured and never classified a tool list for (ADR-022).
    """
    stage(tmp_path, {"windows-mcp": "0.9.0"})
    found, problem = bundled_server("windows-mcp", "0.8.8", (tmp_path,))
    assert found is None
    assert "carries windows-mcp 0.9.0" in problem and "pinned 0.8.8" in problem
    # The refusal is per row, and the sentence carries both numbers. (Until ADR-183 this check ran
    # against a two-distribution environment and asserted the other row stayed green — one stale
    # distribution was not a reason to refuse both. With one distribution there is no second row to
    # witness that; the per-row shape is still what the name and both numbers in the sentence show.)


def test_a_bundle_missing_the_package_is_refused_by_name(tmp_path: Path):
    stage(tmp_path, {"mcp": "1.30.0"})
    found, problem = bundled_server("windows-mcp", "0.8.8", (tmp_path,))
    assert found is None
    assert "has no windows-mcp installed" in problem


def test_a_name_this_build_ships_no_bundle_for_is_refused(tmp_path: Path):
    stage(tmp_path)
    found, problem = bundled_server("someones-server", "1.0.0", (tmp_path,))
    assert found is None
    assert "ships no bundled environment for that server name" in problem


def test_the_bundled_command_line_is_a_module_call_not_a_launcher(tmp_path: Path):
    """``-m <module>``, because a ``Scripts\\*.exe`` launcher is the thing that is not relocatable.

    The arguments are also what ``_repair_bundle`` matches a row against before it will rewrite
    it, so they are load-bearing in two places and are asserted here.
    """
    python = stage(tmp_path)
    found, problem = bundled_server("windows-mcp", "0.8.8", (tmp_path,))
    assert problem == "" and found is not None
    assert found.command == str(python)
    assert found.args == ("-m", "windows_mcp", "serve")
    assert found.version == "0.8.8"
    # This table used to hand back a second spelling beside this one, `-m <module>` with no
    # subcommand, for the server retired on 2026-11-14; a name the table does not carry is refused
    # rather than shaped, witnessed by the refusal test above (ADR-183).


def test_the_version_a_bundle_is_checked_against_is_the_version_the_row_names():
    """One number per row, read off the uvx line rather than written a second time.

    ``backend/requirements-mcp.txt`` is the file that decides what the bundle holds, and
    ``scripts/fetch-mcp-env.ps1`` refuses a requirements file whose headline version is not the
    one this names. That half is a build-time check; this half is the same fact from the other
    side, and together they are the reason the pin cannot drift in only one place. The second
    assertion this test used to carry pinned the retired search server — a name no row and no lock
    carries answers the empty string (ADR-183).
    """
    assert required_version("windows-mcp") == "0.8.8"
    assert required_version("nobody-ships-me") == ""


def test_is_bundled_command_reads_the_shape_and_nothing_else():
    assert is_bundled_command(r"D:\Maximus\tools\mcp\python\python.exe")
    assert is_bundled_command(r"d:\other\Tools\MCP\Python\Python.EXE"), (
        "Windows paths lie about case"
    )
    assert not is_bundled_command("uvx")
    assert not is_bundled_command(r"C:\Users\user\python.exe")
    assert not is_bundled_command(r"D:\Maximus\tools\mcp\python.exe"), (
        "one segment short is not the bundle"
    )
    assert not is_bundled_command("")


# ------------------------------------------------------------------------ the rows written


def test_seeding_a_bundle_writes_the_interpreter_that_is_actually_there(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The file has to hold the command line that will run, because the panel prints it.

    ``McpPanel.tsx`` shows ``[command, ...args]`` under the row's name. A row that runs the
    bundle while showing ``uvx`` is a panel that lies about the machine, which is why the
    resolution happens at seed time rather than at paint time.
    """
    python = stage(tmp_path)
    monkeypatch.setattr(bundled, "bundle_roots", lambda: (tmp_path,))
    store = McpServerStore(tmp_path / "mcp_servers.json")
    assert store.seed_defaults() == tuple(server.name for server in DEFAULT_SERVERS)

    raw = json.loads((tmp_path / "mcp_servers.json").read_text(encoding="utf-8"))
    servers = raw["servers"]
    # The shipped row is the only row there is to seed — the file names exactly the one default
    # this build carries (ADR-183 retired the second row that used to be seeded beside it).
    assert sorted(servers) == ["windows-mcp"]
    desktop = servers["windows-mcp"]
    assert desktop["command"] == str(python)
    assert desktop["args"] == ["-m", "windows_mcp", "serve"]
    # Off, which is the whole point of the release: the row is there to be read and
    # switched on, and nothing that reaches into the desktop starts on its own.
    assert desktop["enabled"] is False


def test_seeding_without_a_bundle_writes_the_uvx_line(no_bundle: None, tmp_path: Path):
    """A development checkout keeps the line it has always had.

    The fallback is not a courtesy: it is what makes ``maximus mcp`` on this machine mean the
    same thing it meant before the bundle existed, and it is the line the two
    :data:`SUPERSEDED_DEFAULTS` entries below are written against.
    """
    store = McpServerStore(tmp_path / "mcp_servers.json")
    store.seed_defaults()
    raw = json.loads((tmp_path / "mcp_servers.json").read_text(encoding="utf-8"))
    assert raw["servers"]["windows-mcp"]["command"] == "uvx"
    assert raw["servers"]["windows-mcp"]["args"] == ["windows-mcp==0.8.8", "serve"]
    assert shipped_defaults() == DEFAULT_SERVERS


def test_a_shipped_default_note_fits_the_field_that_holds_it():
    """``ServerEntry`` refuses a note over 300 characters, and a refused default disappears.

    Not loudly: ``load()`` skips the broken entry and reports it, so an over-long note edits a
    row out of the panel rather than failing the build. The ceiling is therefore a trap, and a
    default whose note trips it is a default nobody sees.
    """
    for server in DEFAULT_SERVERS:
        assert len(server.note) <= 300, f"{server.name}: its note is {len(server.note)} characters"
        assert server.enabled is False, f"{server.name}: shipped defaults arrive switched off"


def test_a_superseded_uvx_row_becomes_the_bundled_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """An installation that predates the bundle gets the row it never touched, once.

    The person who installed in October holds the uvx line this build shipped then. They never
    edited it — the panel cannot edit a command line — and this build can run the same pinned
    package without a network, so the row is rewritten and the two lines are logged.

    The switch is **not** kept, and this test used to assert that it was. The build that wrote
    that row shipped it switched *on*, so a store holding it on has not necessarily decided
    anything: the file cannot tell a person's switch from an older build's default. Measured on
    2026-10-27 while installing a bundle into a throwaway directory, the repair repointed the row
    at the bundle's interpreter, kept the on, and the run that followed started a desktop-control
    server nobody asked for (`mcp: windows-mcp connected … 21 tool(s)`). Since the repair is
    changing what the row runs, it now re-arms what this build ships — off — and says so.
    """
    python = stage(tmp_path)
    monkeypatch.setattr(bundled, "bundle_roots", lambda: (tmp_path,))
    old = next(
        server
        for server in SUPERSEDED_DEFAULTS
        if server.name == "windows-mcp" and server.command == "uvx"
    )
    path = tmp_path / "mcp_servers.json"
    path.write_text(
        json.dumps(
            {
                "servers": {
                    "windows-mcp": {
                        "command": old.command,
                        "args": list(old.args),
                        "enabled": True,
                        "note": old.note,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    store = McpServerStore(path)
    store.load()
    entry = store.get("windows-mcp")
    assert entry is not None
    assert entry.command == str(python), "the repaired row runs the bundle"
    assert entry.args == ("-m", "windows_mcp", "serve")
    assert entry.enabled is False, "an older build's default does not survive a new command line"
    assert entry.note != old.note
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written["servers"]["windows-mcp"]["command"] == str(python), "the repair is durable"
    assert written["servers"]["windows-mcp"]["enabled"] is False, "and so is the switch"


def test_a_switch_that_can_only_be_theirs_survives_the_same_repair(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The other half of that rule, and the half that keeps it from becoming a build that
    switches things off whenever it likes.

    A superseded row that shipped switched *off*, held switched on, can only have got that from
    the panel: the repair still rewrites its command line — there is a bundle on this machine —
    but it leaves the switch alone, because the only hand that could have moved it is the person's.
    The shipped row this law was witnessed on left the product on 2026-11-14, and the supersede
    entry that remains shipped switched ON, so the witness is now WRITTEN rather than picked from
    the table: a synthetic desktop entry spelling today's uvx line as an older build's
    off-at-startup default (ADR-183).
    """
    python = stage(tmp_path)
    monkeypatch.setattr(bundled, "bundle_roots", lambda: (tmp_path,))
    old = OwnServer(
        name="windows-mcp",
        command="uvx",
        args=("windows-mcp==0.8.8", "serve"),
        enabled=False,
        note="shipped default, off at startup: an earlier build's sentence, kept short on purpose",
    )
    monkeypatch.setattr("maximus.mcp.own.SUPERSEDED_DEFAULTS", (old,))
    path = tmp_path / "mcp_servers.json"
    path.write_text(
        json.dumps(
            {
                "servers": {
                    "windows-mcp": {
                        "command": old.command,
                        "args": list(old.args),
                        "enabled": True,
                        "note": old.note,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    store = McpServerStore(path)
    store.load()
    entry = store.get("windows-mcp")
    assert entry is not None
    assert entry.command == str(python), "the row is still repaired"
    assert entry.enabled is True, "and the switch that can only be theirs is kept"


def test_a_repair_that_changes_nothing_about_what_runs_keeps_the_switch(
    no_bundle: None, tmp_path: Path
):
    """The re-arm is tied to a change in what the row *runs*, not to the row being touched.

    In a development checkout the superseded desktop row holds the very command line this build
    ships, so the only field the repair can move is the note beside it. Nothing the machine was
    running has changed, so the switch stays where it is even though the earlier default was on.
    A re-arm keyed to "this row was repaired" rather than to "this row runs something else now"
    would switch a desktop server off for no reason at all.
    """
    old = next(
        server
        for server in SUPERSEDED_DEFAULTS
        if server.name == "windows-mcp" and server.enabled is True
    )
    path = tmp_path / "mcp_servers.json"
    path.write_text(
        json.dumps(
            {
                "servers": {
                    "windows-mcp": {
                        "command": old.command,
                        "args": list(old.args),
                        "enabled": True,
                        "note": old.note,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    store = McpServerStore(path)
    store.load()
    entry = store.get("windows-mcp")
    assert entry is not None
    assert entry.command == "uvx", "nothing staged, so the line this build ships is the uvx one"
    assert entry.note != old.note, "the note was still refreshed"
    assert entry.enabled is True, "and the switch was left alone"


def test_a_superseded_row_this_build_still_ships_says_which_half_changed(
    no_bundle: None,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
):
    """The sentence about a repair has to match what the repair did — command unchanged, note moved.

    Measured on this machine on 2026-10-27, in a development checkout: a superseded row held the
    very command line this build still ships wherever nothing is staged, the only field the
    repair could move was the note — and the log said the command line "is not one it ships
    any more" and then printed that line twice. A person reading it has no way to tell which half
    to believe, and the honest answer is that the row was left alone.

    ADR-182 moved the shipped search line — a third pin, the browser library — and ADR-183 retired
    that row out of the table altogether, leaving the desktop entry as the table's one row. The
    branch itself is not history: any future build that moves only the note beside an unchanged
    line reaches it again. So the witness has stayed WRITTEN rather than picked from the table —
    now spelling this build's own shipped line: a synthetic historical entry with today's command
    and arguments and an older note, the file holding exactly that, and the rule's whole point
    asserted — the command line and arguments stay, the note is refreshed, the switch is kept, and
    the sentence says "is still the one it ships" instead of contradicting itself. The table's one
    real row and its replacement are witnessed by the repair test above (the October desktop line
    becoming the bundled one, switch re-armed) and by the machine's own ``maximus.log``.
    """
    current = next(server for server in shipped_defaults() if server.name == "windows-mcp")
    old = OwnServer(
        name="windows-mcp",
        command=current.command,
        args=tuple(current.args),
        enabled=False,
        note=(
            "shipped default, off at startup: an earlier build's sentence, kept short on purpose — "
            "this is not the note this build writes"
        ),
    )
    monkeypatch.setattr("maximus.mcp.own.SUPERSEDED_DEFAULTS", (old,))
    path = tmp_path / "mcp_servers.json"
    path.write_text(
        json.dumps(
            {
                "servers": {
                    "windows-mcp": {
                        "command": old.command,
                        "args": list(old.args),
                        "enabled": True,
                        "note": old.note,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    store = McpServerStore(path)
    with caplog.at_level(logging.WARNING, logger="maximus.mcp"):
        store.load()

    entry = store.get("windows-mcp")
    assert entry is not None
    assert entry.command == old.command, "the line this build still ships is not a stale one"
    assert entry.args == tuple(old.args)
    assert entry.note != old.note, "the note that ships is the one that explains this build's row"
    assert entry.note == current.note, "and what lands is this build's own note, not a paraphrase"
    assert entry.enabled is True, "the switch is theirs"

    said = [
        r.getMessage()
        for r in caplog.records
        if "switch you set" in r.getMessage() and "windows-mcp" in r.getMessage()
    ]
    assert len(said) == 1, f"the change has to be announced once, got {said}"
    assert "is still the one it ships" in said[0], said[0]
    assert "is not one it ships any more" not in said[0], said[0]
    assert "switch you set (on) was kept" in said[0], said[0]
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written["servers"]["windows-mcp"]["args"] == list(old.args), "durable, and unchanged"


# ------------------------------------------------------------------- a bundle that moved


def bundled_row(python: Path, **changes: Any) -> dict[str, Any]:
    """A row this build wrote, in the shape the file holds it."""
    row: dict[str, Any] = {
        "command": str(python),
        "args": ["-m", "windows_mcp", "serve"],
        "enabled": True,
        "note": "shipped default, off at startup: the Windows desktop server",
    }
    row.update(changes)
    return row


def store_with(tmp_path: Path, name: str, row: dict[str, Any]) -> McpServerStore:
    path = tmp_path / "mcp_servers.json"
    path.write_text(json.dumps({"servers": {name: row}}), encoding="utf-8")
    store = McpServerStore(path)
    store.load()
    return store


def test_a_moved_bundle_is_repointed_and_the_two_paths_are_logged(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """A portable bundle is a folder people move, and no switch on the panel edits a path.

    The row was written against ``E:\\Maximus``; the folder is now on ``D:``. Repointing it is the
    only repair available to a person who cannot edit a command line from the panel, and it is
    logged with both paths because this build has just edited a file the person never touched.
    """
    moved_away = tmp_path / "E" / "Maximus"
    here = stage(tmp_path / "D" / "Maximus")
    monkeypatch.setattr(bundled, "bundle_roots", lambda: (tmp_path / "D" / "Maximus",))
    moved = moved_away / "tools" / "mcp" / "python" / "python.exe"
    store = store_with(tmp_path, "windows-mcp", bundled_row(moved))
    entry = store.get("windows-mcp")
    assert entry is not None and entry.command == str(here)
    assert entry.enabled is True
    assert "is not on this machine" in caplog.text and str(here) in caplog.text
    written = json.loads((tmp_path / "mcp_servers.json").read_text(encoding="utf-8"))
    assert written["servers"]["windows-mcp"]["command"] == str(here)


def test_a_row_whose_arguments_someone_edited_is_left_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Arguments that are not the shipped ones mean somebody is running their own thing.

    Even when the interpreter they named is gone, this build has no way to know what they meant,
    and guessing on their behalf is how a repair stops being a repair.
    """
    moved_away = tmp_path / "E" / "Maximus"
    stage(tmp_path / "D" / "Maximus")
    monkeypatch.setattr(bundled, "bundle_roots", lambda: (tmp_path / "D" / "Maximus",))
    stale = moved_away / "tools" / "mcp" / "python" / "python.exe"
    fork = bundled_row(stale, args=["-m", "my_windows_mcp_fork", "serve"])
    store = store_with(tmp_path, "windows-mcp", fork)
    entry = store.get("windows-mcp")
    assert entry is not None and entry.command == str(stale)


def test_somebody_elses_python_is_left_exactly_where_they_put_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A command that does not end in ``tools/mcp/python/python.exe`` is not this build's line."""
    stage(tmp_path / "D" / "Maximus")
    monkeypatch.setattr(bundled, "bundle_roots", lambda: (tmp_path / "D" / "Maximus",))
    mine = tmp_path / "venvs" / "desktop" / "Scripts" / "python.exe"
    store = store_with(tmp_path, "windows-mcp", bundled_row(mine))
    entry = store.get("windows-mcp")
    assert entry is not None and entry.command == str(mine)


def test_a_bundled_row_with_no_bundle_at_all_is_left_and_says_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
):
    """No fallback to uvx: that would be this build changing what an installation runs.

    The row will fail to start, and the sentence says so in terms of what the person can do —
    switch it off, or restore the bundle.
    """
    gone = tmp_path / "E" / "Maximus" / "tools" / "mcp" / "python" / "python.exe"
    monkeypatch.setattr(bundled, "bundle_roots", lambda: (tmp_path / "nothing",))
    store = store_with(tmp_path, "windows-mcp", bundled_row(gone))
    entry = store.get("windows-mcp")
    assert entry is not None and entry.command == str(gone)
    assert "no bundled environment to point it at" in caplog.text
    written = json.loads((tmp_path / "mcp_servers.json").read_text(encoding="utf-8"))
    assert written["servers"]["windows-mcp"]["command"] == str(gone), "nothing was written"


def test_a_bundled_row_whose_interpreter_is_there_is_not_touched(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The repair step repoints a path; it is not where the version is checked.

    The version of a row that is already pointing at a bundle that exists is the hub's question,
    asked before anything is spawned — see
    ``test_the_hub_refuses_a_bundled_row_whose_bundle_moved``.
    """
    python = stage(tmp_path)
    monkeypatch.setattr(bundled, "bundle_roots", lambda: (tmp_path,))
    store = store_with(tmp_path, "windows-mcp", bundled_row(python))
    entry = store.get("windows-mcp")
    assert entry is not None and entry.command == str(python)


# --------------------------------------------------------------------- the version of a row

# The case the seeding check cannot reach: the row was written against a bundle, and the bundle was
# then rebuilt — or not rebuilt — under it. The row's command line has no package name in it, so
# `pin_problem` reads nothing from it, and until this check existed the row simply started whatever
# its folder held.


def test_a_row_whose_bundle_carries_another_version_is_refused_naming_both(tmp_path: Path):
    python = stage(tmp_path / "bundle", dists={**STAGED, "windows-mcp": "0.7.0"})
    problem = bundled.bundled_version_problem("windows-mcp", str(python), "0.8.8")
    assert problem is not None
    assert "carries windows-mcp 0.7.0" in problem, problem
    assert "pinned 0.8.8" in problem, problem


def test_a_row_whose_bundle_carries_the_pinned_version_is_left_alone(tmp_path: Path):
    python = stage(tmp_path / "bundle")
    assert (
        bundled.bundled_version_problem(
            "windows-mcp", str(python), required_version("windows-mcp")
        )
        is None
    )


def test_a_bundled_row_missing_the_package_is_refused_by_name(tmp_path: Path):
    python = stage(tmp_path / "bundle", dists={"mcp": "1.30.0"})
    problem = bundled.bundled_version_problem("windows-mcp", str(python), "0.8.8")
    assert problem is not None and "no windows-mcp installed" in problem, problem


def test_this_check_has_no_opinion_about_someone_elses_command_line(tmp_path: Path):
    """Two ways a row is not this build's: a path that is not a bundle, and a name it does not
    ship."""
    assert (
        bundled.bundled_version_problem(
            "windows-mcp", str(tmp_path / "envs" / "own" / "python.exe"), "0.8.8"
        )
        is None
    )
    python = stage(tmp_path / "bundle")
    assert bundled.bundled_version_problem("my-own-server", str(python), "0.8.8") is None


async def test_the_hub_refuses_a_bundled_row_whose_bundle_moved(tmp_path: Path):
    """The refusal is at the door every server comes through, not only where the row was written.

    Nothing is spawned: the check runs before ``resolve_command``, so the empty ``python.exe`` this
    fixture writes is never executed — which is also the point. A stale bundle is refused, not run
    and then noticed.
    """
    python = stage(tmp_path / "bundle", dists={**STAGED, "windows-mcp": "0.7.0"})
    hub = McpHub([])
    spec = ServerSpec(
        name="windows-mcp", command=str(python), args=("-m", "windows_mcp", "serve")
    )

    problem = await hub.start_server(spec)

    assert "carries windows-mcp 0.7.0" in problem, problem
    statuses = {status.name: status for status in hub.statuses()}
    assert statuses["windows-mcp"].connected is False
    held = statuses["windows-mcp"].problem
    assert held is not None and "pinned" in held


# -------------------------------------------------------------------------- the update row


async def test_the_update_button_names_the_version_a_bundled_row_carries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A bundled row has a version; it is just not one an index can be asked about.

    The old refusal — "the path is what pins it" — is true of this row and useless to the person
    who clicked, because the bundle does carry a version and there is a file that decides it.
    Nothing is fetched here: the refusal returns before the index is asked, which is the point.
    """
    python = stage(tmp_path)
    monkeypatch.setattr(bundled, "bundle_roots", lambda: (tmp_path,))
    store = store_with(tmp_path, "windows-mcp", bundled_row(python))
    result = await update_server("windows-mcp", store=store, mcp=None)
    assert result.outcome == REFUSED
    assert "0.8.8" in result.detail
    assert "requirements-mcp.txt" in result.detail
    assert result.package == "windows-mcp==0.8.8"


def test_a_bundled_environment_never_reaches_for_a_package_manager():
    """The claim ADR-022 is about, checked against this module's own imports.

    ``bundled.py`` is the file that decides what runs out of a bundle. If it ever imports a
    subprocess, a fetcher or an installer, the "nothing here installs anything" sentence in its
    docstring has stopped being true — and that sentence is the reason the module is allowed to
    exist at all. The imports are read out of the syntax tree rather than grepped, because the
    docstring has to be *allowed* to name uvx: it explains what this build avoids, in the same
    breath as what it does instead.
    """
    import ast
    import inspect

    tree = ast.parse(inspect.getsource(bundled))
    imported: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module.split(".")[0])
    assert imported == {
        "__future__",
        "logging",
        "re",
        "sys",
        "collections",
        "dataclasses",
        "pathlib",
    }, f"bundled.py imports {sorted(imported)}"
    assert not any(name in imported for name in ("subprocess", "asyncio", "os", "shutil", "urllib"))
