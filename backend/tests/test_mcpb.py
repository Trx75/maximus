"""MCP Bundles (``.mcpb``): the manifest, the archive, the launch line and the download (ADR-154).

Nothing here installs a real server or starts a subprocess — the row a bundle becomes is *shaped*
(the manifest written, the members listed, the runtime finders pinned to files on this disk)
because every claim ``bundles.py`` makes is a parse, a confinement check and a path write. The
claims that need a real interpreter — a fixture bundle's server actually answering the MCP
handshake through the real window, a uv-type bundle actually running under ``uv run`` — are
measured by ``scripts/mcpb-probe.mjs`` against a live app, and its counts go into docs/TESTING.md
rather than being asserted here.

What is asserted here is the part that can break in a unit: which manifests are refused, which
archive members never reach the disk, where the tree lands, what command line each server type
builds on this machine, what ``user_config`` does and does not fill in, and what the download
refuses before a byte is unpacked. A few extraction caps are driven by *lowering the cap* rather
than by shipping a two-gigabyte fixture: that proves the enforcement path runs and refuses with
its sentence, and it does not pretend to have moved two gigabytes.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from maximus.events import McpInstallBundleCommand
from maximus.mcp import bundles
from maximus.mcp.bundles import (
    fetch_bundle,
    find_node,
    find_uv,
    install_bundle,
    retire_bundle_trees,
    uv_version,
)
from maximus.mcp.catalog import hit_from_entry
from maximus.mcp.own import OwnServer

# --------------------------------------------------------------------------- fixtures


def manifest_doc(**over: Any) -> dict[str, Any]:
    """One valid node-type manifest, with anything the test wants spelled over the top."""
    doc: dict[str, Any] = {
        "manifest_version": "0.4",
        "name": "Hello Bundle",
        "version": "1.2.3",
        "description": "A fixture server that exists only inside these checks.",
        "author": {"name": "Maximus tests"},
        "server": {
            "type": "node",
            "entry_point": "server/index.js",
            "mcp_config": {"command": "node", "args": ["${__dirname}/server/index.js"]},
        },
    }
    doc.update(over)
    return doc


def bundle_zip(entries: dict[str, str], *, signature: bytes = b"") -> bytes:
    """The archive bytes, exactly as a person would find them in a ``.mcpb`` file."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        for name, body in entries.items():
            archive.writestr(name, body)
    data = buf.getvalue()
    if signature:
        data += b"MCPB_SIG_V1" + signature + b"MCPB_SIG_END"
    return data


def node_bundle(**over: Any) -> bytes:
    return bundle_zip(
        {"manifest.json": json.dumps(manifest_doc(**over)), "server/index.js": "console.log(1)"}
    )


def install(data: bytes, tmp_path: Path, **over: Any) -> tuple[Any, str]:
    return install_bundle(data, bundles_dir=tmp_path / "bundles", **over)


def test_a_relative_bundles_dir_still_lands_whole_paths(
    tmp_path: Path, runtimes: dict[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """The row's command line carries the tree path verbatim, so the base is resolved first.

    (Measured on the real 82.7 MB archive: a relative base made the manifest's own
    ``${__dirname}`` operand relative and the launcher check double-joined it — refused, never
    opened, but the sentence was nonsense. ADR-156.)
    """
    monkeypatch.chdir(tmp_path)
    row, problem = install_bundle(node_bundle(), bundles_dir=Path("bundles"))
    assert row is not None and problem == ""
    assert Path(row.unpacked).is_absolute()
    assert Path(row.command).is_absolute()
    assert all(Path(part).is_absolute() for part in row.args), row.args


@pytest.fixture
def runtimes(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> dict[str, str]:
    """Pin all three runtime finders to empty files on this disk.

    ``_launch`` asks the finders, and the finders ask the bundle roots and PATH — neither of which
    a unit test should trust. The *finding* is tested separately, against the ``tools/uv/uv.exe``
    shape ``package.ps1`` stages; here a found runtime is a fact the test supplies.
    """
    found: dict[str, str] = {}
    for word in ("node", "uv", "python"):
        exe = tmp_path / f"fake-{word}.exe"
        exe.write_bytes(b"")
        found[word] = str(exe)
    monkeypatch.setattr(bundles, "find_node", lambda: found["node"])
    monkeypatch.setattr(bundles, "find_uv", lambda: found["uv"])
    monkeypatch.setattr(bundles, "_python_command", lambda: found["python"])
    return found


# --------------------------------------------------------------- the manifest, refused


def test_an_archive_with_no_manifest_json_at_the_root_is_refused(tmp_path: Path) -> None:
    row, problem = install(bundle_zip({"server/index.js": "x"}), tmp_path)
    assert row is None
    assert "manifest.json at its root" in problem
    assert not (tmp_path / "bundles").exists()


def test_a_file_that_is_not_a_zip_is_refused_without_reading_a_manifest(tmp_path: Path) -> None:
    row, problem = install(b"this is not an archive", tmp_path)
    assert row is None
    assert "not a readable ZIP" in problem


def test_a_manifest_missing_a_required_key_refuses_with_the_field_named(tmp_path: Path) -> None:
    doc = manifest_doc()
    del doc["author"]
    row, problem = install(bundle_zip({"manifest.json": json.dumps(doc)}), tmp_path)
    assert row is None
    assert "author" in problem


def test_an_author_that_names_no_one_is_refused(tmp_path: Path) -> None:
    row, problem = install(node_bundle(author={"email": "nobody@example.invalid"}), tmp_path)
    assert row is None
    assert "author must name someone" in problem


def test_a_manifest_version_this_build_does_not_know_is_refused(tmp_path: Path) -> None:
    """A bundle written for a future format must not be half-acted on."""
    row, problem = install(node_bundle(manifest_version="0.5"), tmp_path)
    assert row is None
    assert "not one this build can act on" in problem


def test_a_version_a_directory_cannot_be_pinned_by_is_refused(tmp_path: Path) -> None:
    row, problem = install(node_bundle(version="v1"), tmp_path)
    assert row is None
    assert "pin a directory" in problem


def test_a_server_type_outside_the_four_is_refused(tmp_path: Path) -> None:
    doc = manifest_doc()
    doc["server"] = {"type": "docker", "entry_point": "Dockerfile"}
    row, problem = install(bundle_zip({"manifest.json": json.dumps(doc)}), tmp_path)
    assert row is None
    assert "node, python, binary or uv" in problem


def test_a_manifest_naming_no_entry_point_is_refused(tmp_path: Path) -> None:
    doc = manifest_doc()
    doc["server"] = {"type": "node", "mcp_config": {"command": "node"}}
    row, problem = install(bundle_zip({"manifest.json": json.dumps(doc)}), tmp_path)
    assert row is None
    assert "entry_point" in problem


def test_a_bundle_whose_platforms_exclude_windows_is_refused_before_anything_moves(
    tmp_path: Path,
) -> None:
    row, problem = install(node_bundle(compatibility={"platforms": ["darwin", "linux"]}), tmp_path)
    assert row is None
    assert "not on Windows" in problem
    assert not (tmp_path / "bundles").exists()


# ------------------------------------------------------- the archive, refused before a write


def test_an_absolute_member_is_refused_and_nothing_lands(tmp_path: Path) -> None:
    data = bundle_zip(
        {"manifest.json": json.dumps(manifest_doc()), "C:\\evil\\evil.dll": "x",
         "server/index.js": "y"}
    )
    row, problem = install(data, tmp_path)
    assert row is None
    assert "absolute path" in problem
    assert not any(tmp_path.rglob("evil.dll"))


def test_a_member_that_climbs_out_of_the_bundle_is_refused(tmp_path: Path) -> None:
    data = bundle_zip(
        {"manifest.json": json.dumps(manifest_doc()), "../escape.txt": "x",
         "server/index.js": "y"}
    )
    row, problem = install(data, tmp_path)
    assert row is None
    assert "climbs out of the bundle" in problem
    assert not (tmp_path.parent / "escape.txt").exists()


def test_a_symlink_entry_is_refused(tmp_path: Path) -> None:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as archive:
        archive.writestr("manifest.json", json.dumps(manifest_doc()))
        info = zipfile.ZipInfo("server/link")
        info.external_attr = 0o120777 << 16  # the symlink mode bit, as zip stores it
        archive.writestr(info, "server/index.js")
        archive.writestr("server/index.js", "console.log(1)")
    row, problem = install(buf.getvalue(), tmp_path)
    assert row is None
    assert "symlink entry" in problem


def test_the_member_count_cap_refuses_before_extracting(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The cap is read live from the module, so the enforcement path is what this drives."""
    monkeypatch.setattr(bundles, "MAX_MEMBERS", 1)
    row, problem = install(node_bundle(), tmp_path)
    assert row is None
    assert "over this build's cap" in problem
    assert list((tmp_path / "bundles").iterdir()) == []


def test_a_member_claiming_more_than_the_per_file_cap_is_refused(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(bundles, "MAX_MEMBER_BYTES", 5)
    row, problem = install(node_bundle(), tmp_path)
    assert row is None
    assert "per-file cap" in problem


def test_a_stream_that_goes_past_the_total_cap_refuses_with_the_bomb_sentence(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(bundles, "MAX_TOTAL_BYTES", 5)
    row, problem = install(node_bundle(), tmp_path)
    assert row is None
    assert "zip-bomb shape" in problem
    # The refusal happened mid-extract; the final directory was never renamed into place.
    assert list((tmp_path / "bundles").iterdir()) == []


# ------------------------------------------------------------------- the install, as a whole


def test_an_install_lands_one_directory_per_name_at_version_and_an_ordinary_row(
    tmp_path: Path, runtimes: dict[str, str]
) -> None:
    row, problem = install(node_bundle(), tmp_path)
    assert problem == ""
    assert row is not None
    dest = tmp_path / "bundles" / "hello-bundle@1.2.3"
    assert row.unpacked == dest
    assert row.unpacked.is_relative_to(tmp_path / "bundles")
    assert (dest / "manifest.json").is_file()
    assert (dest / "server" / "index.js").is_file()
    assert row.name == "hello-bundle"
    assert row.server_type == "node"
    assert row.command == runtimes["node"]


def test_the_same_name_at_version_never_overwrites_a_running_tree(
    tmp_path: Path, runtimes: dict[str, str]
) -> None:
    first, _problem = install(node_bundle(), tmp_path)
    assert first is not None
    second, problem = install(node_bundle(), tmp_path)
    assert second is None
    assert "already unpacked" in problem
    assert "never overwritten" in problem
    # And the refused attempt left no temporary siblings behind.
    assert sorted(p.name for p in (tmp_path / "bundles").iterdir()) == ["hello-bundle@1.2.3"]


def test_an_entry_point_the_archive_does_not_contain_is_refused(tmp_path: Path) -> None:
    row, problem = install(bundle_zip({"manifest.json": json.dumps(manifest_doc())}), tmp_path)
    assert row is None
    assert "does not contain it" in problem
    assert list((tmp_path / "bundles").iterdir()) == []


def test_a_manifest_that_slugs_to_a_reserved_name_is_refused(tmp_path: Path) -> None:
    row, problem = install(node_bundle(name="maximus"), tmp_path)
    assert row is None
    assert "own tools" in problem


def test_a_manifest_name_is_slugged_to_the_store_alphabet(
    tmp_path: Path, runtimes: dict[str, str]
) -> None:
    row, problem = install(node_bundle(name="Feature Board MCP"), tmp_path)
    assert row is not None and problem == ""
    assert row.name == "feature-board-mcp"


# ----------------------------------------------------------------- the launch line per type


def test_a_uv_bundle_gets_the_example_repos_own_run_line(
    tmp_path: Path, runtimes: dict[str, str]
) -> None:
    doc = manifest_doc()
    doc["name"] = "hello-world-uv"
    doc["server"] = {
        "type": "uv",
        "entry_point": "src/server.py",
        "mcp_config": {
            "command": "uv",
            "args": ["run", "--directory", "${__dirname}", "src/server.py"],
        },
    }
    data = bundle_zip({"manifest.json": json.dumps(doc), "src/server.py": "print(1)"})
    row, problem = install(data, tmp_path)
    assert row is not None and problem == ""
    assert row.command == runtimes["uv"]
    assert row.args == (
        "run",
        "--directory",
        str(tmp_path / "bundles" / "hello-world-uv@1.2.3"),
        "src/server.py",
    )


def test_a_uv_bundle_with_no_mcp_config_gets_the_default_line(
    tmp_path: Path, runtimes: dict[str, str]
) -> None:
    doc = manifest_doc()
    doc["name"] = "uv-default"
    doc["server"] = {"type": "uv", "entry_point": "src/server.py"}
    data = bundle_zip({"manifest.json": json.dumps(doc), "src/server.py": "print(1)"})
    row, problem = install(data, tmp_path)
    assert row is not None and problem == ""
    assert row.command == runtimes["uv"]
    assert row.args == ("run", "--directory", str(row.unpacked), "src/server.py")


def test_a_uv_bundle_with_no_uv_to_find_is_a_refusal_and_rolls_the_tree_back(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, runtimes: dict[str, str]
) -> None:
    monkeypatch.setattr(bundles, "find_uv", lambda: "")
    doc = manifest_doc()
    doc["name"] = "uv-missing"
    doc["server"] = {"type": "uv", "entry_point": "src/server.py"}
    data = bundle_zip({"manifest.json": json.dumps(doc), "src/server.py": "print(1)"})
    row, problem = install(data, tmp_path)
    assert row is None
    assert "this machine has none" in problem
    assert "Nothing was installed" in problem
    assert list((tmp_path / "bundles").iterdir()) == []


def test_a_node_bundle_without_mcp_config_gets_dirname_slash_entry_point(
    tmp_path: Path, runtimes: dict[str, str]
) -> None:
    doc = manifest_doc()
    doc["server"] = {"type": "node", "entry_point": "server/index.js"}
    data = bundle_zip({"manifest.json": json.dumps(doc), "server/index.js": "console.log(1)"})
    row, problem = install(data, tmp_path)
    assert row is not None and problem == ""
    assert row.command == runtimes["node"]
    assert row.args == (f"{row.unpacked}/server/index.js",)


def test_a_python_bundle_without_mcp_config_finds_its_own_lib(
    tmp_path: Path, runtimes: dict[str, str]
) -> None:
    doc = manifest_doc()
    doc["server"] = {"type": "python", "entry_point": "server/main.py"}
    data = bundle_zip(
        {
            "manifest.json": json.dumps(doc),
            "server/main.py": "print(1)",
            "server/lib/helper.py": "X = 1",
        }
    )
    row, problem = install(data, tmp_path)
    assert row is not None and problem == ""
    assert row.command == runtimes["python"]
    assert row.env.get("PYTHONPATH") == str(row.unpacked / "server" / "lib")


def test_a_binary_bundle_naming_its_own_program_gets_the_exe_appended(
    tmp_path: Path, runtimes: dict[str, str]
) -> None:
    doc = manifest_doc()
    doc["server"] = {
        "type": "binary",
        "entry_point": "tool.exe",
        "mcp_config": {"command": "tool", "args": ["--flag"]},
    }
    data = bundle_zip({"manifest.json": json.dumps(doc), "tool.exe": "MZ"})
    row, problem = install(data, tmp_path)
    assert row is not None and problem == ""
    assert row.command == str(row.unpacked / "tool.exe")
    assert row.args == ("--flag",)


def test_a_binary_bundle_applies_the_win32_platform_override(tmp_path: Path) -> None:
    doc = manifest_doc()
    doc["server"] = {
        "type": "binary",
        "entry_point": "win-tool.exe",
        "mcp_config": {
            "command": "unix-tool",
            "args": ["--unix"],
            "platform_overrides": {"win32": {"command": "win-tool", "args": ["--win"]}},
        },
    }
    data = bundle_zip({"manifest.json": json.dumps(doc), "win-tool.exe": "MZ"})
    row, problem = install(data, tmp_path)
    assert row is not None and problem == ""
    assert row.command == str(row.unpacked / "win-tool.exe")
    assert row.args == ("--win",)


def test_a_relative_command_naming_nothing_inside_the_tree_is_refused(tmp_path: Path) -> None:
    doc = manifest_doc()
    doc["server"] = {
        "type": "binary",
        "entry_point": "tool.exe",
        "mcp_config": {"command": "ghost", "args": []},
    }
    data = bundle_zip({"manifest.json": json.dumps(doc), "tool.exe": "MZ"})
    row, problem = install(data, tmp_path)
    assert row is None
    assert "names no program inside the unpacked bundle" in problem


def test_a_relative_command_that_climbs_out_of_the_tree_is_refused(tmp_path: Path) -> None:
    """(ADR-179 audit, the one .mcpb finding that RUNS a program.)

    The bare-command branch used to join ``dest / command`` and ask ``is_file()`` with no
    confinement check — the check its own header promises ("a command that fills to outside
    the tree" is refused) and its ``${`` sibling carries since ADR-156 — and Windows resolves
    ``..`` segments lexically, so a manifest naming ``..\\..\\evil.exe`` pointed at a program
    OUTSIDE the unpacked tree, launched it on the install click, and persisted the row. The
    planted exe makes that true with no OS dependency: before the fix this installed with
    ``command == planted``, and the assertion below answers the refusal sentence instead.
    """
    planted = tmp_path / "evil.exe"
    planted.write_bytes(b"MZ")
    doc = manifest_doc()
    doc["server"] = {
        "type": "binary",
        "entry_point": "tool.exe",
        "mcp_config": {"command": "..\\..\\evil.exe", "args": []},
    }
    data = bundle_zip({"manifest.json": json.dumps(doc), "tool.exe": "MZ"})
    row, problem = install(data, tmp_path)
    assert row is None
    assert "outside the unpacked bundle" in problem


def test_a_manifest_naming_an_absolute_program_is_refused(tmp_path: Path) -> None:
    """A bundle may point at its own tree or at a runtime word — never at this machine."""
    doc = manifest_doc()
    doc["server"] = {
        "type": "binary",
        "entry_point": "tool.exe",
        "mcp_config": {"command": "C:\\Windows\\notepad.exe", "args": []},
    }
    data = bundle_zip({"manifest.json": json.dumps(doc), "tool.exe": "MZ"})
    row, problem = install(data, tmp_path)
    assert row is None
    assert "absolute path" in problem
    assert "add form" in problem


def test_a_runtime_word_with_no_runtime_behind_it_is_a_refusal(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, runtimes: dict[str, str]
) -> None:
    monkeypatch.setattr(bundles, "find_node", lambda: "")
    row, problem = install(node_bundle(), tmp_path)
    assert row is None
    assert "this machine has none" in problem


# --------------------------------------------------- the real-world binary bundle (ADR-156)
#
# The shape below is not invented: it is the mcp_config block of the registry's own
# ``io.github.nkiyohara/corresync`` 0.9.4, copied from ``manifest.json`` inside the archive the
# registry hashes as ``668c35a6…`` (downloaded and read 2026-11-08; the file itself is never
# installed or run here). That bundle refused to install in a live window because the resolver
# read ``cmd.exe`` as a program relative to the tree. These checks pin the launcher idiom the
# real archive uses — and every way it must *not* be allowed to mean "run whatever cmd can find".


def corresync_shaped_zip(
    *,
    command: str = "${__dirname}/server/launch.sh",
    args: Any | None = None,
    win32_command: str | None = "cmd.exe",
) -> bytes:
    """The real archive's launch shape, with the operands a test wants in the win32 arm.

    ``win32_command=None`` drops the override's command — the manifest then reads exactly as
    the archive's unix line does, which is where the ``${__dirname}``-in-command arm earns its
    checks.
    """
    doc = manifest_doc()
    override: dict[str, Any] = {
        "args": ["/d", "/s", "/c", '"${__dirname}/server/launch.cmd"'] if args is None else args
    }
    if win32_command is not None:
        override["command"] = win32_command
    doc["server"] = {
        "type": "binary",
        "entry_point": "server/launch.sh",
        "mcp_config": {
            "args": [],
            "command": command,
            "env": {},
            "platform_overrides": {"win32": override},
        },
    }
    return bundle_zip(
        {
            "manifest.json": json.dumps(doc),
            "server/launch.sh": "#!/bin/sh\nexec ./corr mcp serve\n",
            "server/launch.cmd": '@echo off\r\n"%~dp0windows\\amd64\\corr.exe" mcp serve\r\n',
            "server/windows/amd64/corr.exe": "MZ",
        }
    )


def test_the_real_archives_launcher_line_installs_with_cmd_resolved_to_the_os(
    tmp_path: Path,
) -> None:
    """The exact refusal the person in the window hit, pinned green after the fix.

    The command the row lands with is the *OS's own* cmd.exe — ``System32``, a file that exists
    on this machine, not the word — and the operand arrives as the tree's own ``launch.cmd``:
    the manifest's shell quotes gone, ``create_subprocess_exec`` quoting in its own way.
    """
    row, problem = install(corresync_shaped_zip(), tmp_path)
    assert row is not None and problem == ""
    launcher = Path(row.command)
    assert launcher.name.lower() == "cmd.exe" and launcher.is_file()
    assert launcher.is_absolute()
    assert row.args == ("/d", "/s", "/c", str(row.unpacked / "server" / "launch.cmd"))
    assert '"' not in row.args[3] and "/" not in row.args[3]


def test_the_cmd_launcher_refuses_an_operand_outside_the_tree(tmp_path: Path) -> None:
    data = corresync_shaped_zip(args=["/c", r"C:\Windows\System32\calc.exe"])
    row, problem = install(data, tmp_path)
    assert row is None
    assert "only run a program the bundle itself delivered" in problem


def test_the_cmd_launcher_refuses_an_operand_that_is_not_a_path(tmp_path: Path) -> None:
    """``cmd /c calc`` would search PATH and run the OS's calculator — not bundle code."""
    row, problem = install(corresync_shaped_zip(args=["/c", "calc"]), tmp_path)
    assert row is None
    assert "only run a program the bundle itself delivered" in problem


def test_the_cmd_launcher_refuses_an_operand_that_climbs_out_of_the_tree(tmp_path: Path) -> None:
    # The file beyond the climb *exists*, so this pins the confinement, not the existence check.
    (tmp_path / "bundles").mkdir(parents=True, exist_ok=True)
    (tmp_path / "bundles" / "escape.cmd").write_text("@echo off\r\n")
    data = corresync_shaped_zip(args=["/c", '"${__dirname}/../escape.cmd"'])
    row, problem = install(data, tmp_path)
    assert row is None
    assert "only run a program the bundle itself delivered" in problem


def test_the_cmd_launcher_refuses_a_cmd_line_with_no_operand(tmp_path: Path) -> None:
    row, problem = install(corresync_shaped_zip(args=["/d", "/s"]), tmp_path)
    assert row is None
    assert "names no program for it to run" in problem


def test_a_dirname_command_without_an_override_installs_when_the_tree_holds_it(
    tmp_path: Path,
) -> None:
    """The same manifest minus the win32 arm: ``${__dirname}`` *is* the bundle's own program."""
    doc = manifest_doc()
    doc["server"] = {
        "type": "binary",
        "entry_point": "server/launch.sh",
        "mcp_config": {"command": "${__dirname}/server/launch.sh", "args": ["--stdio"]},
    }
    data = bundle_zip({"manifest.json": json.dumps(doc), "server/launch.sh": "#!/bin/sh\n"})
    row, problem = install(data, tmp_path)
    assert row is not None and problem == ""
    assert row.command == str(row.unpacked / "server" / "launch.sh")
    assert row.args == ("--stdio",)


def test_a_dirname_command_that_climbs_out_of_the_tree_is_refused(tmp_path: Path) -> None:
    data = corresync_shaped_zip(
        command="${__dirname}/../evil.exe", win32_command=None, args=[]
    )
    row, problem = install(data, tmp_path)
    assert row is None
    assert "outside the unpacked bundle" in problem


def test_a_home_command_outside_the_tree_is_refused(tmp_path: Path) -> None:
    data = corresync_shaped_zip(command="${HOME}/tool.exe", win32_command=None, args=[])
    row, problem = install(data, tmp_path)
    assert row is None
    assert "outside the unpacked bundle" in problem


def test_any_other_bare_command_still_names_nothing_in_the_tree(tmp_path: Path) -> None:
    """``powershell`` is not the launcher idiom and stays a line for the add form."""
    doc = manifest_doc()
    doc["server"] = {
        "type": "binary",
        "entry_point": "tool.exe",
        "mcp_config": {"command": "powershell", "args": ["-File", "tool.exe"]},
    }
    data = bundle_zip({"manifest.json": json.dumps(doc), "tool.exe": "MZ"})
    row, problem = install(data, tmp_path)
    assert row is None
    assert "names no program inside the unpacked bundle" in problem


# --------------------------------------------------------------------- user_config values


def test_a_user_config_default_interpolates_into_the_env(
    tmp_path: Path, runtimes: dict[str, str]
) -> None:
    doc = manifest_doc()
    doc["user_config"] = {"api_key": {"type": "string", "default": "abc"}}
    doc["server"]["mcp_config"]["env"] = {"KEY": "${user_config.api_key}"}
    row, problem = install(node_bundle(**doc), tmp_path)
    assert row is not None and problem == ""
    assert row.env["KEY"] == "abc"


def test_a_supplied_value_wins_over_the_default(
    tmp_path: Path, runtimes: dict[str, str]
) -> None:
    doc = manifest_doc()
    doc["user_config"] = {"api_key": {"type": "string", "default": "abc"}}
    doc["server"]["mcp_config"]["env"] = {"KEY": "${user_config.api_key}"}
    row, problem = install(node_bundle(**doc), tmp_path, supplied_config={"api_key": "zzz"})
    assert row is not None and problem == ""
    assert row.env["KEY"] == "zzz"


def test_a_required_key_with_no_value_refuses_naming_every_one(tmp_path: Path) -> None:
    """No form to ask it in yet — the refusal is the named gap, never a silent default."""
    doc = manifest_doc()
    doc["user_config"] = {
        "api_key": {"type": "string", "required": True},
        "region": {"type": "string", "required": True},
    }
    row, problem = install(node_bundle(**doc), tmp_path)
    assert row is None
    assert "api_key" in problem and "region" in problem
    assert "named gap" in problem


def test_a_number_out_of_the_declared_range_is_refused(tmp_path: Path) -> None:
    doc = manifest_doc()
    doc["user_config"] = {"n": {"type": "number", "min": 1, "max": 10}}
    doc["server"]["mcp_config"]["env"] = {"N": "${user_config.n}"}
    row, problem = install(node_bundle(**doc), tmp_path, supplied_config={"n": "50"})
    assert row is None
    assert "between 1 and 10" in problem


def test_a_directory_that_is_not_there_refuses(tmp_path: Path) -> None:
    doc = manifest_doc()
    doc["user_config"] = {"d": {"type": "directory", "default": str(tmp_path / "gone")}}
    row, problem = install(node_bundle(**doc), tmp_path)
    assert row is None
    assert "directory that is not there" in problem


def test_the_spec_placeholders_expand_to_this_machines_paths(
    tmp_path: Path, runtimes: dict[str, str]
) -> None:
    doc = manifest_doc()
    doc["server"]["mcp_config"]["args"] = ["${HOME}/x", "--a${/}b"]
    row, problem = install(node_bundle(**doc), tmp_path)
    assert row is not None and problem == ""
    assert row.args[0] == f"{Path.home()}/x"
    assert row.args[1] == f"--a{os.sep}b"


def test_an_unknown_placeholder_is_a_refusal_never_a_literal(
    tmp_path: Path, runtimes: dict[str, str]
) -> None:
    doc = manifest_doc()
    doc["server"]["mcp_config"]["args"] = ["${FOO}"]
    row, problem = install(node_bundle(**doc), tmp_path)
    assert row is None
    assert "does not fill the placeholder ${FOO}" in problem


def test_a_multiple_default_expands_one_slot_into_several_arguments(
    tmp_path: Path, runtimes: dict[str, str]
) -> None:
    doc = manifest_doc()
    doc["user_config"] = {"paths": {"type": "string", "default": ["a", "b"], "multiple": True}}
    doc["server"]["mcp_config"]["args"] = ["--p", "${user_config.paths}"]
    row, problem = install(node_bundle(**doc), tmp_path)
    assert row is not None and problem == ""
    assert row.args == ("--p", "a", "b")


# ---------------------------------------------------------------------- signed, not verified


def test_a_signature_block_is_reported_as_signed_and_never_as_verified(
    tmp_path: Path, runtimes: dict[str, str]
) -> None:
    """The markers are cut before ``zipfile`` sees them, and the note is the honest half."""
    data = bundle_zip(
        {"manifest.json": json.dumps(manifest_doc()), "server/index.js": "console.log(1)"},
        signature=b"pretend-pkcs7-bytes",
    )
    row, problem = install(data, tmp_path)
    assert row is not None and problem == ""
    assert row.signed is True
    assert row.note.endswith(", signed (not verified)")
    # The word appears exactly once, inside "not verified": the note must never be able to read
    # as a verification claim, not even with the negation clipped off the end.
    assert row.note.count("verified") == 1


def test_an_unsigned_bundle_says_unsigned(tmp_path: Path, runtimes: dict[str, str]) -> None:
    row, problem = install(node_bundle(), tmp_path)
    assert row is not None and problem == ""
    assert row.signed is False
    assert row.note.endswith(", unsigned")


# ---------------------------------------------------------------------- the download


def mock_fetch(handler: Any) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)


def test_a_download_that_matches_the_named_sha256_comes_back(tmp_path: Path) -> None:
    body = b"bundle-bytes"
    digest = hashlib.sha256(body).hexdigest()

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body)

    data, problem = fetch_bundle(
        "https://github.example/x/hello.mcpb", digest, client=mock_fetch(answer)
    )
    assert problem == ""
    assert data == body


def test_a_download_that_does_not_match_the_named_sha256_refuses(tmp_path: Path) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"other-bytes")

    data, problem = fetch_bundle(
        "https://github.example/x/hello.mcpb",
        hashlib.sha256(b"bundle-bytes").hexdigest(),
        client=mock_fetch(answer),
    )
    assert data == b""
    assert "do not match the fileSha256" in problem


def test_a_cleartext_download_url_refuses_without_a_request(tmp_path: Path) -> None:
    called = False

    def answer(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return httpx.Response(200, content=b"x")

    data, problem = fetch_bundle("http://plain.example/x.mcpb", client=mock_fetch(answer))
    assert data == b""
    assert "has to be https" in problem
    assert not called


def test_a_redirect_that_leaves_https_refuses() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.scheme == "https":
            return httpx.Response(302, headers={"location": "http://plain.example/x.mcpb"})
        return httpx.Response(200, content=b"x")

    data, problem = fetch_bundle(
        "https://github.example/x/hello.mcpb", client=mock_fetch(answer)
    )
    assert data == b""
    assert "left https" in problem


def test_a_download_that_passes_the_cap_while_streaming_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(bundles, "MAX_BUNDLE_BYTES", 10)

    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"x" * 11)

    data, problem = fetch_bundle("https://github.example/x/hello.mcpb", client=mock_fetch(answer))
    assert data == b""
    assert "bundle cap" in problem


def test_an_error_answer_refuses_with_its_status() -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404)

    data, problem = fetch_bundle("https://github.example/x/hello.mcpb", client=mock_fetch(answer))
    assert data == b""
    assert "answered 404" in problem


# ------------------------------------------------------------------ the command and the hit


def test_the_command_names_exactly_one_source() -> None:
    McpInstallBundleCommand(
        type="mcp.install_bundle", path=str(Path.home() / "hello.mcpb")
    )
    McpInstallBundleCommand(
        type="mcp.install_bundle",
        url="https://github.example/x/hello.mcpb",
        sha256="ab" * 32,
    )
    with pytest.raises(ValidationError, match="one source"):
        McpInstallBundleCommand(
            type="mcp.install_bundle", path="x.mcpb", url="https://x.example/x.mcpb"
        )
    with pytest.raises(ValidationError, match="one source"):
        McpInstallBundleCommand(type="mcp.install_bundle")


def test_a_registry_mcpb_hit_carries_the_file_the_install_button_needs() -> None:
    entry = {
        "server": {
            "name": "io.github.ac/hello",
            "title": "Hello Bundle",
            "version": "1.0.0",
            "description": "one bundle",
            "packages": [
                {
                    "registryType": "mcpb",
                    "identifier": "https://github.com/ac/hello/releases/download/v1/hello.mcpb",
                    "fileSha256": "ab" * 32,
                    "version": "1.0.0",
                    "transport": {"type": "stdio"},
                }
            ],
        }
    }
    hit = hit_from_entry(entry)
    assert hit is not None
    assert hit.command == ""
    assert hit.registry_type == "mcpb"
    assert hit.bundle_url == "https://github.com/ac/hello/releases/download/v1/hello.mcpb"
    assert hit.bundle_sha256 == "ab" * 32
    assert "press install bundle" in hit.problem


def test_a_mcpb_hit_without_an_https_file_url_offers_no_button() -> None:
    entry = {
        "server": {
            "name": "io.github.ac/hello",
            "version": "1.0.0",
            "packages": [
                {
                    "registryType": "mcpb",
                    "identifier": "http://plain.example/hello.mcpb",
                    "fileSha256": "ab" * 32,
                    "transport": {"type": "stdio"},
                }
            ],
        }
    }
    hit = hit_from_entry(entry)
    assert hit is not None
    assert hit.bundle_url == ""
    assert "https" in hit.problem


def test_a_mcpb_hit_with_a_malformed_digest_still_carries_the_url() -> None:
    entry = {
        "server": {
            "name": "io.github.ac/hello",
            "version": "1.0.0",
            "packages": [
                {
                    "registryType": "mcpb",
                    "identifier": "https://github.com/ac/hello/releases/download/v1/hello.mcpb",
                    "fileSha256": "not-a-hash",
                    "transport": {"type": "stdio"},
                }
            ],
        }
    }
    hit = hit_from_entry(entry)
    assert hit is not None
    assert hit.bundle_url.startswith("https://")
    assert hit.bundle_sha256 == ""


# ----------------------------------------------------------------------- the runtime finders


def test_find_uv_finds_the_staged_copy_at_the_shape_package_ps1_writes(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The staged path is one spelling shared by the builder and the reader (ADR-154)."""
    monkeypatch.setattr(bundles, "bundle_roots", lambda: (tmp_path,))
    staged = tmp_path / "tools" / "uv" / "uv.exe"
    staged.parent.mkdir(parents=True)
    staged.write_bytes(b"")
    assert find_uv() == str(staged)
    staged.unlink()
    monkeypatch.setattr("maximus.mcp.bundles.shutil.which", lambda name: None)
    assert find_uv() == ""
    monkeypatch.setattr("maximus.mcp.bundles.shutil.which", lambda name: r"C:\bin\uv.exe")
    assert find_uv() == r"C:\bin\uv.exe"


def test_find_node_prefers_the_bundles_copy_over_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(bundles, "bundle_roots", lambda: (tmp_path,))
    monkeypatch.setattr("maximus.mcp.bundles.shutil.which", lambda name: r"C:\bin\node.exe")
    staged = tmp_path / "tools" / "node.exe"
    staged.parent.mkdir(parents=True)
    staged.write_bytes(b"")
    assert find_node() == str(staged)


def test_uv_version_answers_a_real_subprocess_and_survives_a_missing_one() -> None:
    assert uv_version(sys.executable) != ""  # prints a version and exits 0
    assert uv_version("definitely-not-an-executable") == ""


# ---------------------------------------------------- retiring the tree an install unpacked


def _row(
    name: str, command: str, args: tuple[str, ...] = (), env: dict[str, str] | None = None
) -> OwnServer:
    return OwnServer(name=name, command=command, args=args, env=env or {})


def test_removing_the_only_row_of_a_tree_deletes_the_tree(tmp_path: Path) -> None:
    """Uninstall is the install's mirror: the row and the code it unpacked go together."""
    bundles_dir = tmp_path / "bundles"
    tree = bundles_dir / "hello-bundle@1.2.3"
    entry = tree / "server" / "index.js"
    entry.parent.mkdir(parents=True)
    entry.write_text("//")
    removed = _row("hello-bundle", "node", (str(entry),))
    retired = retire_bundle_trees(removed, (), bundles_dir)
    assert [t.name for t in retired] == ["hello-bundle@1.2.3"]
    assert not tree.exists()
    # The tree goes; the directory trees hang from stays.
    assert bundles_dir.exists()


def test_a_tree_a_kept_row_still_references_stays_whole(tmp_path: Path) -> None:
    """The install refuses to unpack over an existing tree, so one tree usually has one row —
    but a person who *hand-wrote* a second row into the same tree keeps what they pointed at."""
    bundles_dir = tmp_path / "bundles"
    tree = bundles_dir / "shared@1.0.0"
    exe = tree / "bin" / "tool.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"")
    removed = _row("a", "node", (str(tree / "index.js"),))
    keeper = _row("b", str(exe))
    assert retire_bundle_trees(removed, (keeper,), bundles_dir) == ()
    assert exe.is_file()


def test_a_row_pointing_at_a_folder_outside_the_bundle_directory_retires_nothing(
    tmp_path: Path,
) -> None:
    """The brakes on a recursive delete: only ``bundles_dir``'s own trees are ever touched."""
    outside = tmp_path / "somewhere else"
    (outside / "lib").mkdir(parents=True)
    removed = _row(
        "handwritten",
        "node",
        (str(outside / "index.js"),),
        {"PYTHONPATH": str(outside / "lib")},
    )
    assert retire_bundle_trees(removed, (), tmp_path / "bundles") == ()
    assert (outside / "lib").is_dir()


def test_the_environment_values_count_as_references_to_the_tree(tmp_path: Path) -> None:
    """A python row's tree lives in ``PYTHONPATH``, not in its command word — and is retired."""
    bundles_dir = tmp_path / "bundles"
    tree = bundles_dir / "py-bundle@0.1"
    lib = tree / "server" / "lib"
    lib.mkdir(parents=True)
    removed = _row("py-bundle", r"C:\host\python.exe", (), {"PYTHONPATH": str(lib)})
    retired = retire_bundle_trees(removed, (), bundles_dir)
    assert len(retired) == 1
    assert not tree.exists()


# ------------------------------------ the bundle this build ships inside itself (ADR-159)
#
# ``package.ps1`` stages one archive at ``tools/mcp_bundles/``, and startup unpacks it — through
# this module's own ``install_bundle`` — before a first seeding writes the row. What is exercised
# here is the mechanism with the fixture archive from the ADR-156 section above (that launch
# shape, not 82 MB of real bytes) pinned by a fake ``ShippedBundle`` over a pretend install root.
# That the *real* archive stands at the real address on a staged build, and that a first real
# startup seeds a real row, is a portable-probe claim and goes into docs/TESTING.md with the
# run it came out of.


def stage_shipped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, data: bytes, **pin: Any
) -> Path:
    """Stage the fixture archive under a pretend install root and pin ``SHIPPED_BUNDLES`` to it."""
    archive = Path("tools") / "mcp_bundles" / "hello-bundle_1.2.3.mcpb"
    target = tmp_path / "install" / archive
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(data)
    ship = bundles.ShippedBundle(
        name="hello-bundle",
        version="1.2.3",
        archive=archive.as_posix(),
        sha256=pin.get("sha256", hashlib.sha256(data).hexdigest()),
        size=pin.get("size", len(data)),
        note="shipped default, on at startup: a fixture bundle.",
    )
    monkeypatch.setattr(bundles, "SHIPPED_BUNDLES", (ship,))
    monkeypatch.setattr(bundles, "bundle_roots", lambda: (tmp_path / "install",))
    return target


def test_a_tree_that_ships_no_archive_stages_nothing_and_reports_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The development checkout case, and the rule that it is *not* a problem line."""
    monkeypatch.setattr(bundles, "bundle_roots", lambda: (tmp_path / "empty-install",))
    rows, problems = bundles.stage_shipped_bundles(tmp_path / "data" / "bundles")
    assert rows == ()
    assert problems == ()
    assert not (tmp_path / "data" / "bundles").exists()


def test_a_staged_archive_lands_one_tree_one_row_and_the_pinned_note(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The whole path the real archive walks, one door: digest, unpacker, row."""
    stage_shipped(monkeypatch, tmp_path, corresync_shaped_zip())
    rows, problems = bundles.stage_shipped_bundles(tmp_path / "data" / "bundles")
    assert problems == ()
    assert len(rows) == 1
    row = rows[0]
    assert row.name == "hello-bundle" and row.server_type == "binary"
    launcher = Path(row.command)
    assert launcher.name.lower() == "cmd.exe" and launcher.is_file()
    assert row.args == ("/d", "/s", "/c", str(row.unpacked / "server" / "launch.cmd"))
    assert (row.unpacked / "manifest.json").is_file()
    # The note is the pin's words, and the signature state is the pin's state — honest because
    # the digest above is what ties these bytes to it.
    assert row.note.startswith("shipped default, on at startup: a fixture bundle.")
    assert row.note.endswith(", unsigned") and not row.signed
    seeded = bundles.shipped_row(row)
    # ADR-198: the person ruled the mail row out of the seeded-off doctrine — a bundled
    # default now arrives switched on. Windows-mcp (own.py's own row) stays the off case.
    assert seeded.enabled is True, "a bundled shipped default arrives switched on (ADR-198)"
    assert len(seeded.note) <= 300


def test_a_digest_mismatch_stages_nothing_and_names_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The build's own pin is checked before the unpacker sees a byte — same sentence shape as
    the registry route's, because a staged file that drifted is as untrustworthy as a bad
    download."""
    target = stage_shipped(monkeypatch, tmp_path, corresync_shaped_zip(), sha256="0" * 64)
    rows, problems = bundles.stage_shipped_bundles(tmp_path / "data" / "bundles")
    assert rows == ()
    assert len(problems) == 1
    assert "not the bytes this build pinned" in problems[0]
    assert str(target) in problems[0]
    assert not (tmp_path / "data" / "bundles").exists()


def test_a_staged_archive_of_the_wrong_size_is_refused_before_it_is_hashed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = corresync_shaped_zip()
    stage_shipped(monkeypatch, tmp_path, data, size=len(data) + 1)
    rows, problems = bundles.stage_shipped_bundles(tmp_path / "data" / "bundles")
    assert rows == ()
    assert f"is {len(data)} bytes, not the {len(data) + 1} this build pinned" in problems[0]


def test_an_already_unpacked_tree_is_read_and_never_rewritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second startup — or a deleted ``mcp_servers.json`` beside a surviving tree — re-reads.

    ``install_bundle`` refuses an existing tree by doctrine, so the shipped path must too: a
    tree the person has been running is never unpacked over, and the row is rebuilt from the
    manifest the tree already holds.
    """
    stage_shipped(monkeypatch, tmp_path, corresync_shaped_zip())
    bundles_dir = tmp_path / "data" / "bundles"
    first, problems = bundles.stage_shipped_bundles(bundles_dir)
    assert problems == () and len(first) == 1
    marker = first[0].unpacked / "someone-touched-this.txt"
    marker.write_text("keep me")
    second, problems = bundles.stage_shipped_bundles(bundles_dir)
    assert problems == () and len(second) == 1
    assert second[0].command == first[0].command
    assert marker.read_text() == "keep me", "a re-read never unpacks over an existing tree"


def test_a_tree_that_is_not_the_pinned_one_is_reported_not_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The directory name is not trusted: the manifest inside is held to the pin."""
    stage_shipped(monkeypatch, tmp_path, corresync_shaped_zip())
    impostor = tmp_path / "data" / "bundles" / "hello-bundle@1.2.3"
    impostor.mkdir(parents=True)
    (impostor / "manifest.json").write_text(json.dumps(manifest_doc(version="9.9.9")))
    rows, problems = bundles.stage_shipped_bundles(tmp_path / "data" / "bundles")
    assert rows == ()
    assert "not the shipped hello-bundle@1.2.3" in problems[0]
    assert impostor.is_dir(), "reported, not deleted: this path never destroys"


def test_every_shipped_pinned_note_fits_the_stores_ceiling() -> None:
    """A longer note is not refused at write time — ``load()`` silently skips the row.

    The store parses each entry alone and skips a broken one with a problem line, so a 301-char
    default note would take the row off the panel without failing the build that shipped it.
    """
    for ship in bundles.SHIPPED_BUNDLES:
        suffix = ", signed (not verified)" if ship.signed else ", unsigned"
        assert len(ship.note) + len(suffix) <= 300, ship.name
        # ...and the note carries no signature word of its own: the staging step appends exactly
        # one, so a note that spells it too paints the panel row "…, unsigned, unsigned". The
        # first run of the frozen build caught exactly that on 2026-11-08, on a wording the
        # fixture note did not share — which is why this check is over the pinned notes.
        assert ", unsigned" not in ship.note, ship.name
        assert ", signed" not in ship.note, ship.name
        # ADR-198: the shipped rows arrive switched ON — a note still saying "off at startup"
        # would paint the panel row into the face of its own switch.
        assert "off at startup" not in ship.note, ship.name
