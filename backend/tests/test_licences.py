"""The licence report a bundle carries, checked against the bundle it is supposed to describe.

`scripts/license-report.py` is a build script, not part of the application, and nothing tested it.
Two defects it shipped went unnoticed until 2026-10-15, and both were found by looking at the
staged bundle rather than at the script:

* a `-Whisper` bundle was carrying `ctranslate2`, `onnxruntime`, `av`, `numpy`, `faster_whisper`
  and `tokenizers` — as directories under `maximus-backend\\_internal\\`, and `tqdm`,
  `huggingface_hub`, `fsspec` and `flatbuffers` inside the executable's PYZ archive — while the
  notices file staged beside it named **none** of them. The bundle set had been read from
  `dependencies` alone, and an extra is a bundle switch, not a different product;
* every licence text opened a code fence and none closed it: 300 texts, 300 fence lines, and
  every heading after the first licence sitting inside a code block. The file's byte count, its
  heading count and its contents all passed the only check that existed for it.

Both are shape properties of a generated document, which is what these tests assert. What they do
*not* claim is that the licence contents are right for some other machine: the contents stay a
measurement of the environment the generator runs in, which is why the extra test below reads the
environment instead of asserting a fixed list.
"""

from __future__ import annotations

import importlib.util
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "license-report.py"


def load_report() -> Any:
    """The generator, loaded by path. It is a script, so it has no importable name."""
    spec = importlib.util.spec_from_file_location("license_report", SCRIPT)
    assert spec is not None and spec.loader is not None, (
        f"the generator has to be where the docs say it is: {SCRIPT}"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# --------------------------------------------------------------------- the document's shape


def test_a_licence_text_is_a_block_that_closes() -> None:
    report = load_report()
    body = "\n".join(
        report.licence_block("### `example` 1.0", "MIT", "Permission is hereby granted.", "unused")
    )
    assert body.count("```") == 2, (
        "a licence text needs an opening and a closing fence — the shipped version emitted one "
        "per entry, so every heading after the first licence was inside a code block"
    )
    assert "Permission is hereby granted." in body


def test_a_missing_text_says_so_instead_of_printing_an_empty_block() -> None:
    report = load_report()
    body = "\n".join(report.licence_block("### `gone` 2.0", "MIT", "", "obtain it upstream"))
    assert "```" not in body, "an empty fence is worse than a sentence: it looks like a licence"
    assert "_obtain it upstream_" in body
    assert "Licence as stated: MIT" in body, "the name is worth recording even when the text is not"


def test_the_extra_note_travels_with_the_entry_it_belongs_to() -> None:
    report = load_report()
    body = "\n".join(
        report.licence_block(
            "### `ctranslate2` 4.8.3",
            "MIT",
            "text",
            "unused",
            note="_Reached only through the optional `whisper` extra._",
        )
    )
    assert "optional `whisper` extra" in body
    assert body.index("optional `whisper` extra") < body.index("```")


# ------------------------------------------------------------------- which components ship


def test_an_installed_extra_is_in_the_bundle_set_and_names_the_extra() -> None:
    report = load_report()
    installed = importlib.util.find_spec("faster_whisper") is not None
    shipped = set(report.shipped_python_names())
    labels = report.extra_group_labels()
    assert ("faster-whisper" in shipped) is installed, (
        "the bundle set follows the environment it runs in, and this one "
        + ("has the whisper extra installed" if installed else "does not")
    )
    if not installed:
        return
    assert labels.get("faster-whisper") == "whisper"
    for name in ("ctranslate2", "onnxruntime", "numpy"):
        assert name in shipped, f"{name} is what the whisper extra installs — it ships"
        assert labels.get(name) == "whisper", (
            f"{name} is not a declared dependency of anything in the default bundle, so the "
            "notices file has to say which switch brings it"
        )


def test_a_runtime_dependency_is_not_labelled_as_an_extra() -> None:
    report = load_report()
    labels = report.extra_group_labels()
    # `tzdata` belongs here and not under an extra because the product needs it to answer a
    # question the settings panel now asks: `ZoneInfo("Europe/Paris")` raises
    # `ZoneInfoNotFoundError` on Windows without it (measured 2026-11-01, before ADR-136 added the
    # line), so a bundle that shipped without it would carry a time zone box that refuses every
    # zone name.
    for name in ("fastapi", "httpx", "mcp", "jsonschema", "tzdata"):
        assert name in set(report.shipped_python_names()), f"{name} is a runtime dependency"
        assert name not in labels, f"{name} is a runtime dependency, not an extra's doing"


def test_a_dev_or_build_tool_never_reaches_the_bundle_set() -> None:
    """The dependency graph *does* reach the dev tools; the set has to refuse them.

    Measured on this machine: `fsspec`, `huggingface_hub`, `tokenizers`, `idna` and `setuptools`
    each declare `pytest`, `mypy` or `ruff` under an `extra == "test"`-style marker, and the
    generator does not evaluate markers — it ignores them, on purpose, for the platform cases
    where evaluating them would under-include. Following those edges put five names this
    repository keeps in `[dependency-groups]` (`mypy`, `pytest`, `pytest-asyncio`,
    `pytest-timeout`, `ruff`) into the licence file of a bundle that carries none of them.
    Over-including a component whose text really is in the build is the documented trade; naming a
    tool that is not in the bundle at all is a false statement in a legal document, so
    `dev_group_names()` subtracts them.
    """
    report = load_report()
    dev = report.dev_group_names()
    assert {"mypy", "pytest", "ruff"} <= dev, (
        "the dev and build groups are read from pyproject.toml, not typed into this test"
    )
    shipped = set(report.shipped_python_names())
    leaked = sorted(shipped & dev)
    assert not leaked, f"these reached the bundle set through a marker edge: {leaked}"


# ------------------------------------------------- the tool servers staged into tools/mcp/python
#
# ADR-095 put a second Python environment inside the bundle — measured on this machine on
# 2026-10-27: 114 distributions, 645 MB, under `tools\mcp\python` — and neither generated file
# named one of them. The generator read `backend/.venv`, and that interpreter cannot see the other
# one. These tests build a staged environment in a temporary directory instead of reading `dist/`:
# whether this machine staged one is a fact about a build, and the coverage has to hold on a
# machine that never did.


def _staged(
    site_packages: Path,
    name: str,
    version: str,
    licence: str,
    *,
    requires: tuple[str, ...] = (),
    licence_text: str = "",
    where: str = "dist-info",
) -> Path:
    """One distribution in a fake staged environment, laid out the way a wheel lays out files.

    `where` picks which of the three places a wheel really puts its licence: in the `.dist-info`
    directory (`fuzzywuzzy` here), in a `licenses/` subdirectory (`python_levenshtein`), or among
    the installed files the `RECORD` lists — `onnxruntime`, whose text sits in its package
    directory instead.
    """
    info = site_packages / f"{name}-{version}.dist-info"
    info.mkdir(parents=True, exist_ok=True)
    lines = ["Metadata-Version: 2.4", f"Name: {name}", f"Version: {version}"]
    if licence:
        lines.append(f"License-Expression: {licence}")
    lines += [f"Requires-Dist: {parent}" for parent in requires]
    (info / "METADATA").write_text("\n".join(lines) + "\n", encoding="utf-8")
    if not licence_text:
        return info
    if where == "licenses":
        (info / "licenses").mkdir(exist_ok=True)
        (info / "licenses" / "LICENSE").write_text(licence_text, encoding="utf-8")
    elif where == "record":
        package = site_packages / name.lower().replace("-", "_")
        package.mkdir(parents=True, exist_ok=True)
        (package / "LICENSE").write_text(licence_text, encoding="utf-8")
        (info / "RECORD").write_text(
            f"{package.name}/LICENSE,,{len(licence_text)}\n{info.name}/METADATA,,1\n",
            encoding="utf-8",
        )
    else:
        (info / "LICENSE.txt").write_text(licence_text, encoding="utf-8")
    return info


def test_a_staged_tool_environment_is_counted_and_its_copyleft_row_is_named(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = load_report()
    env = tmp_path / "mcp" / "python" / "cpython-3.14.3-windows-x86_64-none"
    site = env / "Lib" / "site-packages"
    _staged(
        site,
        "windows-mcp",
        "0.8.8",
        "MIT",
        requires=("fuzzywuzzy",),
        licence_text="MIT text of the desktop server",
    )
    _staged(
        site,
        "fuzzywuzzy",
        "0.18.0",
        "GPLv2",
        licence_text="GNU GENERAL PUBLIC LICENSE text",
        where="licenses",
    )
    monkeypatch.setattr(report, "MCP_ENV", tmp_path / "mcp" / "python")

    rows = report.staged_mcp_licences()
    assert [name for name, _, _ in rows] == ["fuzzywuzzy", "windows-mcp"]
    assert {licence for _, _, licence in rows} == {"GPLv2", "MIT"}

    review = report.bucketed(rows, "mcp", "review", with_notes=True)
    assert len(review) == 1, "only the copyleft row is outside the permissive set"
    assert "fuzzywuzzy" in review[0] and "(mcp)" in review[0], (
        "the row has to say which environment it came from — a bundle now carries two Python "
        "environments, and a reader told only that something is GPLv2 cannot ask which one"
    )
    assert "staged for the tool servers, required by `windows-mcp`" in review[0], (
        "the finding a packager can act on is which shipped component pulled the copyleft in"
    )
    data = report.structured(rows, "mcp", "review")
    assert [entry["name"] for entry in data] == ["fuzzywuzzy"]
    assert data[0]["kind"] == "mcp"


def test_a_staged_licence_text_is_read_from_where_the_wheel_puts_it(tmp_path: Path) -> None:
    report = load_report()
    site = tmp_path / "site-packages"
    for where in ("dist-info", "licenses", "record"):
        _staged(
            site,
            f"pkg-{where}",
            "1.0",
            "MIT",
            licence_text=f"the text of the {where} layout",
            where=where,
        )
    for info in sorted(site.glob("*.dist-info")):
        _, text = report.staged_mcp_licence_text(info, site)
        assert "the text of the" in text and "layout" in text, (
            f"{info.name}: a licence text that is in the bundle has to be the one the notices "
            "file reproduces — MIT, BSD and ISC require the text to travel"
        )


def test_a_staged_distribution_with_no_text_anywhere_says_so(tmp_path: Path) -> None:
    report = load_report()
    site = tmp_path / "site-packages"
    info = _staged(site, "ctranslate2", "4.8.4", "MIT")
    stated, text = report.staged_mcp_licence_text(info, site)
    assert stated == "MIT"
    assert text == "", (
        "measured on this machine: five of the 114 staged distributions carry a licence name and "
        "no licence file at all. The notices file has to say that in the bundle; an empty code "
        "fence would read as a licence."
    )


def test_a_junction_beside_the_staged_environment_is_not_read_as_a_second_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The finder skips reparse points, the way the recipe does.

    uv leaves a junction called `cpython-3.14-windows-x86_64-none` beside the real
    `cpython-3.14.3-windows-x86_64-none` it built — measured on this machine, one environment under
    two paths, and the shorter name sorts first. A real junction is not something a test can build
    everywhere, so the reparse answer is faked and the *rule* is what is pinned.
    """
    report = load_report()
    root = tmp_path / "python"
    for name in ("cpython-3.14-windows-x86_64-none", "cpython-3.14.3-windows-x86_64-none"):
        _staged(
            root / name / "Lib" / "site-packages",
            "windows-mcp",
            "0.8.8",
            "MIT",
        )
    monkeypatch.setattr(report, "MCP_ENV", root)
    monkeypatch.setattr(
        report,
        "_is_reparse",
        lambda path: path.name == "cpython-3.14-windows-x86_64-none",
    )
    found = report.mcp_env_site_packages()
    assert found is not None
    assert found.parts[-3] == "cpython-3.14.3-windows-x86_64-none", (
        f"the finder read {found.parts[-3]} — the junction, not the environment it points at"
    )


def test_a_staged_environment_that_is_not_there_reports_as_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = load_report()
    monkeypatch.setattr(report, "MCP_ENV", tmp_path / "nothing-staged")
    assert report.mcp_env_site_packages() is None
    assert report.staged_mcp_licences() == []
    assert report.staged_mcp_parents() == {}, (
        "no environment is not the same claim as an environment with nothing in it — the report "
        "prints a sentence about the first and a table about the second"
    )


def test_a_name_that_spells_itself_with_a_capital_still_gets_its_note(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The annotation lookup is case-folded on both sides.

    Measured, not hypothetical: covering the staged environment put `Levenshtein` — a distribution
    that spells its own name with a capital — into the review bucket, and `bucketed()` tested
    `name.lower() in annotations` and then indexed `annotations[name]`. The membership test passed
    and the index raised `KeyError`, so the generator died on the first row of the population it
    had just been taught to read. `structured()` had the lookup right all along, which is how the
    pair of renderings came to disagree about something as ordinary as capitalisation.
    """
    report = load_report()
    monkeypatch.setattr(
        report, "notes", lambda where: {"levenshtein": "required by `python-Levenshtein`"}
    )
    rows = [("Levenshtein", "0.27.5", "GPL-2.0-or-later")]
    bullets = report.bucketed(rows, "mcp", "review", with_notes=True)
    assert len(bullets) == 1
    assert "required by `python-Levenshtein`" in bullets[0]


def test_the_committed_report_counts_the_tool_servers_a_bundle_ships() -> None:
    text = (Path(__file__).resolve().parents[2] / "LICENSES.md").read_text(encoding="utf-8")
    data = json.loads(text.split("```json\n")[1].split("\n```")[0])
    assert "mcp_python" in data["counts"], (
        "the About panel has a label for this key, and a report that omits it tells a person "
        "this build carries no tool-server Python in a build that carries 114 distributions of it"
    )


# ------------------------------------------------------------------ the runtime inside tools/


def _point_at(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, report: Any) -> Path:
    """Make the generator believe `node` is a file in `tmp_path` — one that cannot run."""
    exe = tmp_path / "node.exe"
    exe.write_bytes(b"not an interpreter")
    monkeypatch.setattr(report, "shutil", SimpleNamespace(which=lambda name: str(exe)))
    return exe


def test_a_node_with_no_licence_beside_it_is_reported_as_a_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = load_report()
    exe = _point_at(tmp_path, monkeypatch, report)
    found, version, text = report.node_runtime_licence()
    assert Path(found) == exe
    assert text == "", "nothing was placed beside it, so there is nothing to reproduce"
    assert version == "?", "a runtime that cannot answer --version was still one that was found"


def test_a_node_that_ships_a_licence_has_that_text_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    report = load_report()
    _point_at(tmp_path, monkeypatch, report)
    (tmp_path / "LICENSE").write_text("Copyright Doe, MIT-ish text for node", encoding="utf-8")
    _, _, text = report.node_runtime_licence()
    assert "MIT-ish text for node" in text, (
        "on a machine whose Node distribution does ship its licence, the text belongs in the "
        "bundle — this is the branch this machine cannot take"
    )


# ------------------------------------------------------------------- the machine-readable block
#
# The application's About panel names the components outside the permissive set by reading the JSON
# block the same run writes, rather than parsing the sentences above it. That only holds if the two
# renderings are the same report, so the pair is pinned here — and so is the shape of the block,
# because a panel reading a key that is not there shows a blank where a warning should be.


def test_the_machine_block_and_the_bullets_are_the_same_rows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = load_report()
    monkeypatch.setattr(report, "notes", lambda where: {})
    rows = [
        ("alpha", "1.0", "MIT"),
        ("beta", "2.0", "MPL-2.0"),
        ("gamma", "3.0", "not stated in the installed metadata"),
        ("delta", "4.0", "MPL-2.0"),
    ]
    bullets = report.bucketed(rows, "python", "review", with_notes=True)
    data = report.structured(rows, "python", "review")
    assert [entry["name"] for entry in data] == ["beta", "delta"], (
        "the panel must list exactly the components the report lists, in the same order"
    )
    assert len(bullets) == len(data)
    assert "`beta` 2.0" in bullets[0]
    assert {entry["licence"] for entry in data} == {"MPL-2.0"}
    assert {entry["kind"] for entry in data} == {"python"}


def test_the_committed_report_carries_the_block_the_panel_reads() -> None:
    text = (Path(__file__).resolve().parents[2] / "LICENSES.md").read_text(encoding="utf-8")
    blocks = [part for part in text.split("```json\n")[1:]]
    assert blocks, "the committed report has no machine block for the About panel to read"
    data = json.loads(blocks[0].split("\n```")[0])
    assert {"generated_by", "generated_at", "counts", "review"} <= set(data)
    assert {"permissive", "review", "unread", "first-party"} <= set(data["counts"])
    assert all({"name", "version", "kind", "licence"} <= set(entry) for entry in data["review"])
    assert data["generated_by"] == "scripts/license-report.py"


def test_the_report_never_prints_a_placeholder_it_forgot_to_fill() -> None:
    # Measured, not hypothetical: the shipped file carried the literal text `**{len(tools)}**` for
    # as long as it has existed, because that line of the generator was a plain string in a list of
    # them. A generated document that prints its own template is a document nobody reading it can
    # trust, and the count it should have carried was a number the script already had.
    text = (Path(__file__).resolve().parents[2] / "LICENSES.md").read_text(encoding="utf-8")
    header = text.split("```json")[0]
    assert "{" not in header, (
        f"an unfilled placeholder is still in the prose of the report: "
        f"{[line for line in header.splitlines() if '{' in line][:3]}"
    )


# ------------------------------------------------------ the tree's own licence (ADR-103)
#
# SECURITY.md §8 stated the same gap three times: "this tree states no licence of its own — no
# `license` field in `backend/pyproject.toml` or `app/src-tauri/Cargo.toml`". The author picked
# MIT on 2026-10-30; these tests pin the declaration where a packager reads it — the manifests,
# the LICENSE text, the installer's licence page, the staging step, and the report's own section
# — so the sentence cannot quietly become true again.


def _root() -> Path:
    return Path(__file__).resolve().parents[2]


def test_the_tree_declares_its_own_licence_in_both_manifests() -> None:
    """The two fields SECURITY.md §8 named by name now carry MIT.

    A `license` line in a manifest is what everything else hangs off: the wheel's
    `License-Expression` metadata, `cargo metadata`, and the terms a packager ships under.
    The pin is on the fields, not on prose about the fields.
    """
    pyproject = (_root() / "backend" / "pyproject.toml").read_text(encoding="utf-8")
    assert 'license = "MIT"' in pyproject, "backend/pyproject.toml must declare MIT"
    cargo = (_root() / "app" / "src-tauri" / "Cargo.toml").read_text(encoding="utf-8")
    assert 'license = "MIT"' in cargo, "app/src-tauri/Cargo.toml must declare MIT"


def test_the_licence_file_is_the_mit_text_with_a_filled_copyright_line() -> None:
    """`LICENSE` at the root: the MIT permission text, and a copyright line that is not a template.

    The holder is the git identity and the year the first commit's — both the author's to
    correct — but a line still spelling `<year> <copyright holders>` would ship a template
    inside a bundle, which is the same class of defect as the unfilled `{len(tools)}` this
    file already refuses in the report.
    """
    text = (_root() / "LICENSE").read_text(encoding="utf-8")
    assert "Permission is hereby granted, free of charge" in text
    assert "THE SOFTWARE IS PROVIDED" in text
    line = [ln for ln in text.splitlines() if ln.startswith("Copyright (c) ")]
    assert len(line) == 1, f"expected exactly one copyright line, read {len(line)}"
    assert re.fullmatch(r"Copyright \(c\) \d{4} [^<>]+", line[0]), (
        f"the copyright line must name a real year and holder, no placeholder: {line[0]!r}"
    )


def test_the_installer_shows_the_licence_and_carries_it_in_metadata() -> None:
    """The setup program's licence page and `LegalCopyright` key.

    Both were deliberately absent while the tree stated no terms — the old comments in
    `installer.nsi` said so, and makensis warning about the missing key every build was the
    honest state rather than a complaint to silence. Now the page is inserted from a define
    that `make-installer.ps1` guards (a missing LICENSE fails the build, not the page), and
    the version key carries the terms. makensis compiling the script at build time is what
    proves the page is real; this pins that the script still asks for it.
    """
    nsi = (_root() / "scripts" / "installer.nsi").read_text(encoding="utf-8")
    assert "MUI_PAGE_LICENSE" in nsi, "the installer must show the tree's terms"
    assert "LegalCopyright" in nsi and "MIT" in nsi
    ps1 = (_root() / "scripts" / "make-installer.ps1").read_text(encoding="utf-8")
    assert "/DLICENSE=" in ps1, "the licence path is passed in, not resolved against a cwd"
    assert "no LICENSE at" in ps1, "a missing LICENSE fails the installer build"


def test_the_recipe_stages_the_licence_and_the_probe_checks_it_travels() -> None:
    """A bundle that carries 295 licence texts of other people's code carries its own too."""
    recipe = (_root() / "scripts" / "package.ps1").read_text(encoding="utf-8")
    assert "Join-Path $stage 'LICENSE'" in recipe, "package.ps1 stages LICENSE at the bundle root"
    probe = (_root() / "scripts" / "portable-probe.mjs").read_text(encoding="utf-8")
    assert "the bundle carries the tree's own licence" in probe, (
        "the staged copy is checked by the probe, not just staged — prose without a check is "
        "how the gap survived a year"
    )


def test_the_committed_report_states_the_tree_s_own_licence() -> None:
    """The *This tree* section of the generated report says MIT, not 'neither declares one'."""
    text = (_root() / "LICENSES.md").read_text(encoding="utf-8")
    section = text.split("## This tree")[1].split("\n## ")[0]
    assert "**MIT**" in section, "the report must state the licence the tree declares"
    assert "Neither declares a licence" not in section, (
        "the old sentence is the gap; if it came back, §8 would be open again"
    )
