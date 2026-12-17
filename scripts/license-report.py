"""Write LICENSES.md from the licence metadata this machine actually holds.

Why a generator and not a hand-written list: a licence inventory that is typed by hand is a
document that goes wrong the day a dependency is bumped, and "we checked the licences" is worth
nothing if the check was a memory. Every line in the output is read from a file on this machine —
the installed wheel's metadata, the installed package's `package.json`, the crate source in the
local cargo registry cache — and anything that could not be read is printed as *not stated*,
which is a different claim from a licence name.

What it deliberately does not cover, and says so in the output:

* Strata itself. It is not bundled, not shipped and not a dependency (ADR-010).
* The user's MCP servers. They are reused from the user's own configuration and never installed
  by Maximus (ADR-022), so their licences belong to that installation, not to this bundle.

What it did not cover until 2026-10-27, and does now: the two tool servers a packaged build ships
in its own `tools\\mcp\\python` (ADR-095). Those are not the user's servers — Maximus pins them,
installs them and puts them inside the bundle — so their licences belong to this bundle. Measured
on this machine that day: 114 distributions, 645 MB, and neither this file nor the notices file
that travels in the bundle named one of them, GPL rows included.

What it did not cover until 2026-11-03, and does now: the ffmpeg a bundle ships in its own
`tools\\ffmpeg` (ADR-142), and the recogniser's weights beside the sidecar. Neither is a
distribution, an npm package or a crate, so no loop in this script can reach either one. Both are
sections built from what is on disk — the staged copy's own `LICENSE.txt` and `PROVENANCE.txt`, and a
directory listing that answers whether a licence file is in it. The second answer is the one worth
reading: the weights folder holds none, and this file says so rather than naming a licence it did
not find.
* The machine's own speech assets — the System.Speech recognisers and voices, which are still
  what `tts_engine = "system"` speaks and are still not ours to licence. What *is* bundled since
  ADR-101 is the Piper engine (a Python distribution, so it is in the table above) and the two
  voice model files every build stages unless it asked for `-NoPiper`, and those are listed voice
  by voice in their own section below rather than here: ADR-007 made that a standing requirement
  the day it named the GPL engine as a candidate.
* The WebView2 runtime, which is a Microsoft component already on the machine.

Run from the repository root:

    uv run --project backend python scripts/license-report.py
    uv run --project backend python scripts/license-report.py --notices <path> --mcp-env <path>|none

`--notices` additionally writes the licence *texts* that have to travel inside a bundle; `--mcp-env`
tells this script which tool-server environment the caller is shipping, so a build that ships none is
not credited with the one an older build left in `dist`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tomllib
import zipfile
from collections.abc import Iterable
from datetime import datetime
from email.message import Message
from email.parser import Parser
from importlib import metadata
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
OUT = ROOT / "LICENSES.md"

#: Where `scripts\fetch-mcp-env.ps1` builds the Python environment the two shipped tool-server
#: rows run out of, and which `package.ps1 -McpTools` copies into `tools\mcp\python` (ADR-095).
#: It is a second Python world: nothing in it is importable by the sidecar and nothing in the
#: sidecar is in it, so `python_licences()` — which reads the environment this script runs in —
#: cannot see it. That is how 645 MB of third-party code got into a bundle whose notices file
#: named none of it.
#:
#: `None` is a statement, not an absence. `package.ps1` passes `--mcp-env none` for a build that
#: stages no tool servers, and that path to the interpreter outlives the build that fetched it:
#: crediting a bundle with 114 licences it does not carry, because an older build left the
#: environment in `dist\`, is a false statement in a legal document — the same mistake pointed the
#: other way as the one `dev_group_names()` exists to stop.
MCP_ENV: Path | None = ROOT / "dist" / ".tools" / "mcp" / "python"

#: A licence file is matched by name, not by extension, because the ecosystem cannot agree:
#: `LICENSE`, `LICENSE.txt`, `LICENSE-MIT`, `COPYING`, `LICENSE.rst` — and `LICENCE`, which
#: `plist` spells the British way. Missing that spelling once reported a crate with no licence
#: when its text was sitting in the directory, which is the kind of error a generated file is
#: supposed to prevent.
LICENCE_FILE = re.compile(r"^(licence|license|copying|copyright|authors|unlicense)", re.I)

#: One licence text, capped. A component that ships a 150 KB licence is not making the bundle
#: more legal; it is making it bigger.
MAX_LICENCE_BYTES = 40_000

#: Licences that need no human review before shipping. Anything outside this set is listed under
#: "needs a look" rather than dropped — the point of the report is the short list a person has to
#: read, not a wall of MITs.
PERMISSIVE = {
    "mit",
    "apache-2.0",
    "apache-2",
    "bsd-2-clause",
    "bsd-3-clause",
    "bsd",
    "isc",
    "cc0-1.0",
    "cc0",
    "0bsd",
    "unlicense",
    "python-2.0",
    "zlib",
    "boost-1.0",
    "blueoak-1.0.0",
    "cc-by-4.0",
    "cc-by-3.0",
    "wtfpl",
    "wtfpl-2.0",
}

#: Licences this project ships without a second look. Anything else is listed under "needs a
#: look" rather than dropped — the point of the report is the short list a person has to read,
#: not a wall of MITs. MPL-2.0 is deliberately *not* here: it is file-level copyleft, and a
#: bundled MPL component obliges us to keep that file's source available, which is a decision.
PERMISSIVE |= {
    "mit-0",
    "psf",
    "psf-2.0",
    "unicode-3.0",
    "apache-2.0 WITH swift-exception",
    "cc0-1.0-universal",
    "cc-pddc",
}

#: This tree. Its licence is the project's to state, not a dependency's to report.
FIRST_PARTY = {"maximus", "maximus-backend"}

#: A licence this report could not read. Not a finding about a licence — a gap in the report, and
#: kept separate so it does not masquerade as one.
UNKNOWN = {
    "not stated in the installed metadata",
    "not stated in package.json",
    "not in the local registry cache",
    "locked at a version not unpacked on this machine",
    "no `license` field in the unpacked crate manifest",
    "not installed — run `npm install` in app/",
}

#: A cargo cache directory is `name-version`, and a crate name may itself contain dashes, so the
#: split is at the first segment that begins with a digit.
_NAME_VERSION = re.compile(r"^(.+)-\d[^\s/]*$")


def _normalise(token: str) -> str:
    text = token.strip().strip("()").lower()
    text = text.removeprefix("license:")
    text = re.sub(r"\s+license$", "", text)  # classifiers say "BSD License"
    return text.strip()


def is_permissive(expression: str) -> bool:
    """Whether every obligation in a licence expression is a permissive one.

    `AND` means both sides apply, so both have to be permissive; `or` and the old cargo `/`
    spelling mean the shipper chooses, so one permissive branch is enough. Getting this
    backwards would wave through `BSD-3-Clause AND MIT` on the strength of the MIT half.
    """
    for clause in re.split(r"\s+AND\s+", expression.strip()):
        branches = [_normalise(p) for p in re.split(r"\s+(?:or|OR)\s+|\s*/\s*", clause)]
        branches = [b for b in branches if b]
        if not branches or not any(b in PERMISSIVE for b in branches):
            return False
    return True


def classify(name: str, licence: str) -> str:
    if name in FIRST_PARTY:
        return "first-party"
    # The prefix rule is not decoration. The one UNKNOWN entry that describes a component this
    # machine does not have carries the directory its manifest would be in, so the sentence is
    # built per call site and can never equal the literal in the set. Compared as a set alone, a
    # missing npm install lands in "review" - a licence finding - instead of "unread", which is
    # the bucket that says this report has a hole in it.
    text = licence.strip().lower()
    if text in UNKNOWN or text.startswith("not installed"):
        return "unread"
    return "permissive" if is_permissive(licence) else "review"


def licence_of(msg: Message) -> str:
    """The licence one distribution's own metadata states, in the order it is trusted.

    `License-Expression` is the SPDX field and the only one guaranteed to be one expression; the
    older `License` field holds prose — "Apache Software License", "GPLv2" — which is why the
    report has free-text rows in its review list rather than SPDX tokens. A distribution that
    fills neither is asked through its classifiers, and the last answer is a placeholder, not a
    licence: `classify()` counts it as unread so a gap in this file cannot be read as a finding
    about a licence.
    """
    licence = (msg.get("License-Expression") or "").strip()
    if not licence:
        licence = (msg.get("License") or "").strip()
    if not licence or licence.lower() in {"unknown", "null", "none"}:
        classifiers = [
            c.split(" :: ")[-1]
            for c in msg.get_all("Classifier") or []
            if c.startswith("License ::")
        ]
        classifiers = [c for c in classifiers if c not in {"OSI Approved", "Unknown"}]
        licence = "; ".join(classifiers)
    if not licence:
        licence = "not stated in the installed metadata"
    return licence.splitlines()[0].strip()


def python_licences() -> list[tuple[str, str, str]]:
    """(name, version, licence) for every distribution installed in this venv."""
    rows: list[tuple[str, str, str]] = []
    for dist in metadata.distributions():
        name = dist.metadata.get("Name")
        if not name:
            continue
        rows.append((name, dist.version, licence_of(dist.metadata)))
    return sorted(rows, key=lambda row: row[0].lower())


def mcp_env_site_packages() -> Path | None:
    """The staged tool-server environment's `site-packages`, when this machine has one.

    `scripts/fetch-mcp-env.ps1` unpacks a standalone CPython under a directory named for the
    build it downloaded, so the version is a glob rather than a constant — and the answer is a
    fact about the machine, not a claim of this script. Absent means "this build did not stage
    tool servers", which the report says in words.
    """
    if MCP_ENV is None:
        return None
    # Either spelling works: the directory `package.ps1` holds is the interpreter's own root, and
    # the glob is for the person running this by hand against `dist\.tools\mcp\python`, where the
    # interpreter sits one level down under a name that carries its version.
    direct = MCP_ENV / "Lib" / "site-packages"
    if direct.is_dir():
        return direct
    for interpreter in sorted(MCP_ENV.glob("cpython-*")):
        if _is_reparse(interpreter):
            continue
        site = interpreter / "Lib" / "site-packages"
        if site.is_dir():
            return site
    return None


def _is_reparse(path: Path) -> bool:
    """Whether a path is a Windows reparse point — a junction, a symlink, a mount point.

    uv leaves one beside the environment it builds: measured on this machine, a junction called
    `cpython-3.14-windows-x86_64-none` pointing at `cpython-3.14.3-windows-x86_64-none`. One
    environment, two paths — and the shorter name sorts first, so a glob that does not look at the
    reparse bit reads the same tree under two names, and would read a *stale* one if uv ever left
    the junction pointing elsewhere. `package.ps1` already refuses a build holding two
    interpreters for the same reason; this is that rule on the reading side. `Path.is_symlink()` is
    no help: measured here, it answers False for a junction.
    """
    try:
        attributes = path.lstat().st_file_attributes
    except (AttributeError, OSError):
        return False
    return bool(attributes & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0))


def staged_mcp_distributions(site_packages: Path) -> list[tuple[str, str, Message, Path]]:
    """(name, version, metadata, its `.dist-info` directory) for one staged environment.

    Read from the `.dist-info` directories rather than by importing anything: that tree is a
    download from PyPI, and a licence inventory that runs code out of the directory it is
    inventorying would be taking instructions from the packages it is supposed to describe.
    """
    rows: list[tuple[str, str, Message, Path]] = []
    for info in sorted(site_packages.glob("*.dist-info")):
        meta = info / "METADATA"
        try:
            text = meta.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        msg = Parser().parsestr(text)
        # The directory name is `name-version` with the name normalised, so it is a fallback and
        # not the first answer: `METADATA` carries the name the project spells itself.
        rows.append(
            (
                msg.get("Name") or info.name.rsplit("-", 1)[0],
                msg.get("Version") or info.name.rsplit("-", 1)[-1],
                msg,
                info,
            )
        )
    return rows


def staged_mcp_licences() -> list[tuple[str, str, str]]:
    """(name, version, licence) for every distribution in the staged tool-server environment."""
    site = mcp_env_site_packages()
    if site is None:
        return []
    rows = [
        (name, version, licence_of(msg))
        for name, version, msg, _ in staged_mcp_distributions(site)
    ]
    return sorted(rows, key=lambda row: row[0].lower())


def staged_mcp_parents() -> dict[str, list[str]]:
    """Which distribution in the staged environment requires which.

    The same rule as :func:`python_parents`, over a different population: a licence name does not
    say why a file is in the bundle, and `fuzzywuzzy` being GPLv2 means different things depending
    on whether the desktop server asked for it or nothing did.
    """
    site = mcp_env_site_packages()
    if site is None:
        return {}
    parents: dict[str, set[str]] = {}
    for _, _, msg, _ in staged_mcp_distributions(site):
        name = msg.get("Name")
        if not name:
            continue
        for requirement in msg.get_all("Requires-Dist") or []:
            required = re.split(r"[\[\(;!<>=~ ]", requirement.strip())[0].strip()
            if required:
                parents.setdefault(required.lower(), set()).add(name)
    return {k: sorted(v) for k, v in parents.items()}


def staged_licence_files(info: Path, site_packages: Path) -> list[Path]:
    """Every file one staged distribution carries that could be its licence text.

    Three places, in the order the ecosystem puts them: the `.dist-info` directory itself, the
    `licenses/` subdirectory the newer wheels use (PEP 639 — measured here on
    `python_levenshtein`, whose text is only there), and any file the `RECORD` lists whose name
    matches, which is how `onnxruntime` carries its text at `onnxruntime/LICENSE` instead.
    """
    found: list[Path] = []
    for directory in (info, info / "licenses"):
        if not directory.is_dir():
            continue
        found += [
            entry
            for entry in sorted(directory.iterdir())
            if entry.is_file() and LICENCE_FILE.match(entry.name)
        ]
    record = info / "RECORD"
    try:
        lines = record.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        lines = []
    for line in lines:
        relative = line.split(",")[0].strip()
        if not relative:
            continue
        if not LICENCE_FILE.match(Path(relative.replace("\\", "/")).name):
            continue
        candidate = site_packages / relative
        if candidate.is_file():
            found.append(candidate)
    return found


def staged_mcp_licence_text(info: Path, site_packages: Path) -> tuple[str, str]:
    """(licence as stated, licence text) for one staged distribution, from the files it carries."""
    stated = ""
    meta = info / "METADATA"
    try:
        msg = Parser().parsestr(meta.read_text(encoding="utf-8", errors="replace"))
        stated = (msg.get("License-Expression") or msg.get("License") or "").strip()
    except OSError:
        pass
    for candidate in staged_licence_files(info, site_packages):
        try:
            text = candidate.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            continue
        if text:
            return stated, text[:MAX_LICENCE_BYTES]
    return stated, ""


def node_licences(
    package_json: Path, node_modules: Path, *, closure: bool = False
) -> list[tuple[str, str, str]]:
    """(name, version, licence) for what one `package.json` declares, as installed.

    Called twice: for the UI's own dependencies, and for the repository root's, which are the
    tools a build stages into `tools/` — the browser tooling behind `-Browser`, and the skill
    fetcher every build carries. The second set travels inside the shipped folder as files, so
    its licences have to be read from a file like any other bundled component — which is the
    claim the earlier version of this report made in the opposite direction.

    ``closure`` keeps walking one level deeper for as long as it finds something new, reading
    each installed package's own ``dependencies``. It is set for the bundled tools and not for
    the UI, because the two halves travel differently: ``scripts/package.ps1`` copies the whole
    closure into ``tools\\node_modules`` — measured 2026-10-25, ``skills@1.7.4`` is 8 packages
    between them, and only ``skills`` is in the manifest — and a licence text that is not in the
    bundle is a licence text that did not travel with the file it covers. The UI's dependencies
    are compiled into the shell by the bundler rather than copied directory for directory, and
    that half's set stays as its manifest declares it.
    """
    if not package_json.is_file():
        return []
    declared = json.loads(package_json.read_text(encoding="utf-8"))
    wanted: list[str] = [*declared.get("dependencies", {}), *declared.get("devDependencies", {})]
    rows: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    while wanted:
        name = wanted.pop(0)
        if name in seen:
            continue
        seen.add(name)
        manifest = node_modules / name / "package.json"
        if not manifest.is_file():
            rows.append(
                (
                    name,
                    "not installed",
                    f"not installed — run `npm install` in {package_json.parent}",
                )
            )
            continue
        data: dict[str, Any] = json.loads(manifest.read_text(encoding="utf-8"))
        if closure:
            # Production dependencies only. `npm install` does not install a dependency's
            # devDependencies, so anything below that line is neither on disk nor in the bundle.
            wanted += [dep for dep in data.get("dependencies", {}) if dep not in seen]
        licence = data.get("license") or data.get("licence")
        if isinstance(licence, dict):
            licence = licence.get("type")
        if not licence and data.get("licenses"):
            entries = data["licenses"]
            licence = "; ".join(e.get("type", "") for e in entries if isinstance(e, dict))
        version = str(data.get("version", "?"))
        rows.append((name, version, str(licence or "not stated in package.json")))
    # Sorted on the way out rather than walked in order: the BFS above visits in dependency order,
    # and both the tables and the notices sections are read by a person looking for one name.
    return sorted(rows, key=lambda row: row[0].lower())


def cargo_licences() -> list[tuple[str, str, str]]:
    """(name, version, licence) for every crate in the shell's lock file.

    The licence is read from the crate source in the local cargo registry cache. A crate that is
    locked but never fetched here has no local source, and that is reported as such rather than
    answered from memory.

    The reason a crate is missing is printed, because the reasons differ and only one of them is
    worth a human's attention. `Cargo.lock` records the graph for every target and every feature;
    `cargo build` for this target unpacks only the part it compiles, so Android, GTK, macOS and
    wasm crates sit in the lock file with nothing on disk. A crate whose source *is* here but
    whose manifest declares no `license` field is a third case, and the one to chase.
    """
    lock = ROOT / "app" / "src-tauri" / "Cargo.lock"
    if not lock.is_file():
        return []
    packages = re.findall(
        r'\[\[package\]\]\nname = "([^"]+)"\nversion = "([^"]+)"', lock.read_text(encoding="utf-8")
    )
    cache_root = Path.home() / ".cargo" / "registry" / "src"
    sources = list(cache_root.glob("*"))
    unpacked = {p.name for source in sources for p in source.iterdir() if p.is_dir()}
    unpacked_names = {m.group(1) for m in map(_NAME_VERSION.match, unpacked) if m}
    rows: list[tuple[str, str, str]] = []
    for name, version in sorted(packages, key=lambda row: (row[0].lower(), row[1])):
        licence = ""
        for source in sources:
            manifest = source / f"{name}-{version}" / "Cargo.toml"
            if manifest.is_file():
                text = manifest.read_text(encoding="utf-8")
                match = re.search(r'^license\s*=\s*"([^"]+)"', text, re.M)
                if match:
                    licence = match.group(1)
                elif re.search(r"^license-file\s*=", text, re.M):
                    licence = "license-file (see the crate)"
                break
        if licence:
            rows.append((name, version, licence))
        elif f"{name}-{version}" in unpacked:
            rows.append((name, version, "no `license` field in the unpacked crate manifest"))
        elif name in unpacked_names:
            rows.append((name, version, "locked at a version not unpacked on this machine"))
        else:
            rows.append((name, version, "not in the local registry cache"))
    return rows


def python_parents() -> dict[str, list[str]]:
    """Which installed distribution requires which — read from `Requires-Dist`.

    A licence name alone does not tell a packager whether the file has to travel. `certifi` and
    `pathspec` carry the same MPL-2.0 note, and the only thing that separates them is that httpx
    needs one at runtime and mypy needs the other while linting.
    """
    parents: dict[str, set[str]] = {}
    for dist in metadata.distributions():
        name = dist.metadata.get("Name")
        if not name:
            continue
        for requirement in dist.metadata.get_all("Requires-Dist") or []:
            required = re.split(r"[\[\(;!<>=~ ]", requirement.strip())[0].strip()
            if required:
                parents.setdefault(required.lower(), set()).add(name)
    return {k: sorted(v) for k, v in parents.items()}


def cargo_parents() -> dict[str, list[str]]:
    """Which crate in the lock file depends on which."""
    lock = ROOT / "app" / "src-tauri" / "Cargo.lock"
    if not lock.is_file():
        return {}
    parents: dict[str, set[str]] = {}
    current = ""
    in_deps = False
    for line in lock.read_text(encoding="utf-8").splitlines():
        if line.startswith("[[package]]"):
            in_deps = False
        elif line.startswith("name = "):
            current = line.split('"')[1]
        elif line.startswith("dependencies = ["):
            in_deps = True
        elif in_deps and line.strip().startswith('"'):
            dep = line.strip().strip('",').split()[0]
            if dep:
                parents.setdefault(dep, set()).add(current)
        elif in_deps and line == "]":
            in_deps = False
    return {k: sorted(v) for k, v in parents.items()}


def node_kinds() -> dict[str, str]:
    """`dependency` or `devDependency`, as the UI manifest declares it."""
    package_json = ROOT / "app" / "package.json"
    if not package_json.is_file():
        return {}
    declared = json.loads(package_json.read_text(encoding="utf-8"))
    kinds = {name: "dependency" for name in declared.get("dependencies", {})}
    kinds |= {name: "devDependency" for name in declared.get("devDependencies", {})}
    return kinds


def python_requires() -> dict[str, list[str]]:
    """name -> the names it requires, from the installed metadata."""
    graph: dict[str, set[str]] = {}
    for dist in metadata.distributions():
        name = dist.metadata.get("Name")
        if not name:
            continue
        edges = graph.setdefault(name.lower(), set())
        for requirement in dist.metadata.get_all("Requires-Dist") or []:
            required = re.split(r"[\[\(;!<>=~ ]", requirement.strip())[0].strip()
            if required:
                edges.add(required.lower())
    return {k: sorted(v) for k, v in graph.items()}


def declared_runtime_names() -> list[str]:
    """The names `backend/pyproject.toml` declares as runtime dependencies."""
    pyproject = ROOT / "backend" / "pyproject.toml"
    if not pyproject.is_file():
        return []
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    names: list[str] = []
    for spec in data.get("project", {}).get("dependencies", []):
        name = re.split(r"[\[\(;!<>=~ ]", str(spec).strip())[0].strip()
        if name:
            names.append(name.lower())
    return names


def declared_extra_names() -> dict[str, list[str]]:
    """group -> declared names, for `[project.optional-dependencies]`.

    An extra is a bundle switch, not a different product: `scripts/package.ps1 -Whisper` stages
    whatever the build environment has, so everything an extra pulls ends up in the folder that
    ships. Reading only `dependencies` was measured to be wrong — a `-Whisper` bundle was found
    carrying `ctranslate2`, `onnxruntime`, `av`, `numpy`, `faster_whisper` and `tokenizers` under
    `maximus-backend\\_internal\\` while the notices file beside it named none of them: six
    distributions travelling with no licence text in the bundle that carries them.
    """
    pyproject = ROOT / "backend" / "pyproject.toml"
    if not pyproject.is_file():
        return {}
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    groups: dict[str, list[str]] = {}
    for group, specs in (data.get("project", {}).get("optional-dependencies") or {}).items():
        names = []
        for spec in specs:
            name = re.split(r"[\[\(;!<>=~ ]", str(spec).strip())[0].strip()
            if name:
                names.append(name.lower())
        groups[str(group)] = names
    return groups


def default_on_extras() -> set[str]:
    """Which extras every build stages, read out of `scripts/package.ps1` instead of assumed.

    The notices file used to say, under every entry an extra reaches, that "a default bundle does
    not" carry it. That held until 2026-11-03 (ADR-142), when `whisper` and `piper` became
    default-on with `-NoWhisper` / `-NoPiper` as the escape hatches — and the sentence stayed, so a
    stranger reading the notices beside a real bundle was told the opposite of what the build did.
    The answer therefore comes from the script that decides it: an extra counts as default-on when
    `package.ps1` declares a `-No<Extra>` switch and assigns `$<Extra> = -not $No<Extra>`.
    """
    script = ROOT / "scripts" / "package.ps1"
    if not script.is_file():
        return set()
    text = script.read_text(encoding="utf-8", errors="replace")
    on: set[str] = set()
    for group in declared_extra_names():
        pascal = group[:1].upper() + group[1:]
        declared = re.search(rf"\[switch\]\s*\$No{pascal}\b", text, re.IGNORECASE)
        assigned = re.search(
            rf"^\s*\${pascal}\s*=\s*-not\s+\$No{pascal}\b", text, re.IGNORECASE | re.MULTILINE
        )
        if declared and assigned:
            on.add(group)
    return on


def extra_note(group: str, staged_by_default: bool) -> str:
    """The line printed under an entry that only an extra reaches — which says what *this* build does."""
    if staged_by_default:
        # The switch is spelled with the extra's name as `package.ps1` capitalises it — `-NoWhisper`,
        # not `-Nowhisper`, which is what the group key alone would have printed.
        pascal = group[:1].upper() + group[1:]
        return (
            f"_Reached only through the `{group}` extra, which every build stages by default; "
            f"`-No{pascal}` is the switch that takes it out, and a bundle built that way does not "
            "carry this._"
        )
    return (
        f"_Reached only through the optional `{group}` extra: a bundle built with that switch "
        "carries this, and a default bundle does not._"
    )


def dev_group_names() -> set[str]:
    """The names in `[dependency-groups]` — dev and build, never runtime.

    They have to be subtracted from the bundle set rather than merely left out of the seeds, because
    the graph reaches them: `fsspec`, `huggingface_hub`, `tokenizers`, `idna` and `setuptools` all
    declare `pytest`/`mypy`/`ruff` under an `extra ==` marker, and markers are not evaluated here.
    Measured on this machine, following those edges put five dev tools — `mypy`, `pytest`,
    `pytest-asyncio`, `pytest-timeout`, `ruff` — into the licence file of a bundle that carries none
    of them. Over-including a component whose text the build does have is the accepted trade; naming
    a tool this repository keeps in a dev group is a different claim, and it is false.
    """
    pyproject = ROOT / "backend" / "pyproject.toml"
    if not pyproject.is_file():
        return set()
    data = tomllib.loads(pyproject.read_text(encoding="utf-8"))
    names: set[str] = set()
    for group in (data.get("dependency-groups") or {}).values():
        for spec in group or []:
            name = re.split(r"[\[\(;!<>=~ ]", str(spec).strip())[0].strip()
            if name:
                names.add(name.lower())
    return names


def _reachable(graph: dict[str, list[str]], seeds: Iterable[str]) -> set[str]:
    reached: set[str] = set()
    queue = [name.split("[")[0] for name in seeds]
    while queue:
        name = queue.pop()
        if name in reached:
            continue
        reached.add(name)
        queue.extend(graph.get(name, []))
    return reached


def _installed_names() -> set[str]:
    return {(dist.metadata.get("Name") or "").lower() for dist in metadata.distributions()}


def _bundle_sets() -> tuple[set[str], set[str], dict[str, str]]:
    """(everything the bundle carries, the subset only an extra reaches, name -> which extra).

    The third element is what makes the second one readable to a stranger: `ctranslate2` is not a
    declared dependency of anything, it is what the `whisper` extra pulls, and a notices file that
    says so is a document rather than a mystery.
    """
    graph = python_requires()
    installed = _installed_names()
    runtime = [name for name in declared_runtime_names() if name in installed]
    base = _reachable(graph, runtime)
    seeds = list(runtime)
    group_of: dict[str, str] = {}
    for group, names in declared_extra_names().items():
        present = [name for name in names if name in installed]
        if not present:
            continue
        seeds.extend(present)
        for reached in _reachable(graph, present) - base:
            group_of.setdefault(reached, group)
    # Reachable *and installed here*. A requirement that is not installed — an extra for another
    # platform, a marker this interpreter excludes — has no licence text on this machine, and a
    # notices entry for it would be a heading with nothing under it. Measured: without this
    # filter the first version of this function claimed 144 components for a venv holding 60.
    dev = dev_group_names()
    whole = {name for name in _reachable(graph, seeds) if name in installed and name not in dev}
    return (
        whole,
        {name for name in group_of if name in installed and name not in dev},
        {name: group for name, group in group_of.items() if name not in dev},
    )


def shipped_python_names() -> list[str]:
    """Every distribution that travels in the sidecar bundle, transitively.

    Requirement markers (`; python_version < "3.13"`, `; extra == "standard"`) are ignored,
    which over-includes on purpose. A notices file that names something the build does not
    carry is a smaller error than one that omits a component whose licence text it does carry.
    The dev and build groups — pytest, mypy, ruff, PyInstaller — are not runtime dependencies, so
    they are not in this set, which is why `pathspec` (MPL-2.0, needed only by mypy) does not appear
    in the bundle's notices; `dev_group_names()` subtracts them rather than trusting the graph to
    miss them, because it does not. Declared *extras* are in it, because a bundle built with the
    matching switch carries them; `extra_group_labels()` says which entries depend on that switch
    and which switch it was, and the notices file prints that under them.
    """
    return sorted(_bundle_sets()[0])


def extra_group_labels() -> dict[str, str]:
    """name -> the optional extra that puts it in the bundle, for the entries that need one."""
    return _bundle_sets()[2]


def python_licence_text(name: str) -> tuple[str, str]:
    """(licence as stated, licence text) for one installed distribution, read from its files."""
    for dist in metadata.distributions():
        if (dist.metadata.get("Name") or "").lower() != name:
            continue
        stated = (dist.metadata.get("License-Expression") or dist.metadata.get("License") or "")
        for entry in dist.files or []:
            relative = str(entry)
            if not LICENCE_FILE.match(Path(relative).name):
                continue
            try:
                text = Path(dist.locate_file(relative)).read_text(
                    encoding="utf-8", errors="replace"
                )
            except OSError:
                continue
            return stated.strip(), text.strip()[:MAX_LICENCE_BYTES]
        return stated.strip(), ""
    return "", ""


def crate_directory(name: str, version: str) -> Path | None:
    """Where a locked crate's source was unpacked locally, if it was."""
    for source in (Path.home() / ".cargo" / "registry" / "src").glob("*"):
        candidate = source / f"{name}-{version}"
        if candidate.is_dir():
            return candidate
    return None


def crate_licence_text(directory: Path) -> str:
    for entry in sorted(directory.iterdir()):
        if entry.is_file() and LICENCE_FILE.match(entry.name):
            try:
                return entry.read_text(encoding="utf-8", errors="replace").strip()[
                    :MAX_LICENCE_BYTES
                ]
            except OSError:
                continue
    return ""


def node_runtime_licence() -> tuple[str, str, str]:
    """(path, version, licence text) for the `node.exe` a `-Browser` bundle copies.

    `scripts/package.ps1 -Browser` resolves the runtime with `Get-Command node` and copies whatever
    binary that finds, so what lands in `tools/` is the machine's own node — and its licence has to
    travel for the same reason the four packages' does. Whether the text can be read here is a fact
    about that machine, not a decision: the Windows install directory measured for this file held
    `node.exe`, `nodevars.bat` and the npm shims, and no licence file of any spelling, so the
    honest output is the gap stated in the bundle rather than a name in a table.
    """
    exe = shutil.which("node")
    if not exe:
        return "", "", ""
    version = ""
    try:
        version = subprocess.run(
            [exe, "--version"],
            capture_output=True,
            text=True,
            timeout=20,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        version = ""
    directory = Path(exe).parent
    try:
        entries = sorted(directory.iterdir())
    except OSError:
        entries = []
    for entry in entries:
        if entry.is_file() and LICENCE_FILE.match(entry.name):
            try:
                text = entry.read_text(encoding="utf-8", errors="replace").strip()[
                    :MAX_LICENCE_BYTES
                ]
            except OSError:
                continue
            if text:
                return exe, version or "?", text
    return exe, version or "?", ""


def licence_block(
    heading: str, stated: str, text: str, missing: str, *, note: str = ""
) -> list[str]:
    """One component's entry: what its metadata says, then the text — or the gap, in words.

    The fence has to be **closed**. The first version of this writer emitted one opening fence per
    licence text and no closing one: 300 texts, 300 fence lines, every heading after the first
    licence inside a code block, and a file whose byte count, heading count and contents all passed
    the only check that existed ("present and over 100 KB"). The shape is a property of the
    document, so it lives in one function that gets it right once.
    """
    parts = [heading, "", f"Licence as stated: {stated or 'not stated'}", ""]
    if note:
        parts += [note, ""]
    if text:
        parts += ["```", text, "```", ""]
    else:
        parts += [f"_{missing}_", ""]
    return parts


def write_notices(path: Path) -> tuple[int, int, int, int]:
    """Write the licence texts a distributed build has to carry.

    Returns (python, node, rust, mcp) — the four populations a bundle can carry, counted as they
    are written. The fourth is the tool-server environment (ADR-095); it was not in this function
    at all until 2026-10-27, and a 645 MB Python environment inside a bundle whose notices named
    none of its packages is what that omission cost.

    This is a bundle resource, not a repository document: MIT, BSD and ISC all require the
    licence text to travel with the software, and MPL-2.0 requires the covered files' licence to
    stay available. A table of licence *names* satisfies none of those.
    """
    declared = python_licences()
    version_of = {name.lower(): version for name, version, _ in declared}
    # The licence *name* the block below reports comes from the same rows the table in
    # `LICENSES.md` reports, not from `python_licence_text`: that one returns the raw
    # `License`/`License-Expression` field and falls back to nothing, while `python_licences`
    # also falls back to the license classifiers and to the `not stated in the installed
    # metadata` placeholder `classify()` counts as unread. Measured on this machine the two
    # differ for distributions that declare a licence only as a classifier, and a block that
    # called those "not stated" while the report named them would be two answers to one
    # question.
    venv_licence_of = {name.lower(): licence for name, _, licence in declared}
    # The rows this file actually carries, kept as they are written so the machine block below
    # describes *this bundle* rather than the repository. `LICENSES.md` counts the UI's npm
    # dependencies and every crate in the lock file; a bundle carries neither, and an About panel
    # reading the repository's numbers off a bundle would be reciting a list of software that is
    # not in the build it is running in.
    bundle_py: list[tuple[str, str, str]] = []
    bundle_mcp: list[tuple[str, str, str]] = []
    bundle_node: list[tuple[str, str, str]] = []
    bundle_rs: list[tuple[str, str, str]] = []
    parts = [
        "# Third-party notices",
        "",
        "Generated by `scripts/license-report.py --notices` — do not edit by hand.",
        "",
        "This file travels inside the bundle. It carries the licence text of every component",
        "the build contains, because MIT, BSD and ISC require the text to ship with the software",
        "and MPL-2.0 requires the covered files' licence to stay available. A table of licence",
        "*names* — which is what `LICENSES.md` is, for review — satisfies none of those.",
        "",
        "Where a component's text could not be read on the machine that built the bundle, the",
        "section says so in the bundle instead of staying quiet about it — which is the case for",
        "the `node.exe` every build copies, and for a staged chromium build.",
        "",
        "The set is derived, not typed: the Python half is every distribution reachable from the",
        "runtime requirements in `backend/pyproject.toml` *and* from any declared extra installed",
        "in the environment that built this file — an extra is a bundle switch, and a `-Whisper`",
        "build carries what its extra pulls (the dev and build groups are not runtime",
        "dependencies and are not in the bundle). Entries that only an extra reaches are labelled,",
        "so a reader of a default bundle's notices can see which texts that build does not need.",
        "The second Python half is the tool-server environment a `-McpTools` build copies into",
        "`tools/mcp/python` (ADR-095), read from that environment's own `.dist-info` directories —",
        "a second interpreter, separate from the sidecar's, so neither half's metadata can see the",
        "other. A build without that switch carries none of it, and the section says so in the",
        "bundle instead of going quiet.",
        "The Node half is what `scripts/package.ps1` copies into `tools/` — the skill fetcher every",
        "build carries and the browser tooling a `-Browser` build adds — together with everything",
        "those packages declare about themselves, because the recipe copies the whole closure and a",
        "licence text left out of the bundle is a licence text that did not travel with the file it",
        "covers. The Rust half is every crate in",
        "`Cargo.lock` whose source was unpacked on the machine that built this file, which is the",
        "set the build actually compiled.",
        "",
    ]
    # Where the machine-readable block goes, remembered so it can be written after the rows it
    # counts exist. The About panel finds the block by its fence, not by its position; the
    # position is for the person reading the file, who wants the counts before 400 licence
    # texts.
    block_at = len(parts)
    py_count = 0
    groups = extra_group_labels()
    default_on = default_on_extras()
    parts += ["## Python — inside the sidecar", ""]
    for name in shipped_python_names():
        stated, text = python_licence_text(name)
        version = version_of.get(name.lower(), "?")
        bundle_py.append((name, version, venv_licence_of.get(name.lower(), stated.strip())))
        parts += licence_block(
            f"### `{name}` {version}",
            stated,
            text,
            "No licence file was found in the installed distribution. The licence is named"
            " above; its text has to be obtained from the project before shipping.",
            note=extra_note(groups[name], groups[name] in default_on) if name in groups else "",
        )
        py_count += 1

    # The tool servers, in the second interpreter the bundle carries (ADR-095). Their texts have
    # to travel for the same reason the sidecar's do, and they are a separate population because
    # they are a separate environment: nothing in `tools\mcp\python` is importable by the sidecar,
    # and `python_licence_text()` — which asks the interpreter running this script — cannot see any
    # of it. Measured on this machine on 2026-10-27: 114 distributions, 645 MB, and this file
    # carried one licence text from that set. Zero, in fact: it carried none, because it never
    # looked.
    mcp_site = mcp_env_site_packages()
    mcp_count = 0
    parts += ["## Python — the tool servers, inside `tools/mcp/python`", ""]
    if mcp_site is None:
        parts += [
            "_No tool-server environment was staged on the machine that generated this file"
            " (`dist\\.tools\\mcp\\python` is absent), so there is nothing here to copy. A bundle"
            " that carries `tools\\mcp\\python` has to be reported from the machine that staged"
            " it; this section says so in the bundle rather than leaving the gap as an absence._",
            "",
        ]
    else:
        for name, version, msg, info in staged_mcp_distributions(mcp_site):
            stated, text = staged_mcp_licence_text(info, mcp_site)
            licence = licence_of(msg)
            bundle_mcp.append((name, version, licence))
            parts += licence_block(
                f"### `{name}` {version}",
                stated or licence,
                text,
                "No licence file was found in the staged distribution — not in its `.dist-info`"
                " directory, not in a `licenses/` subdirectory beside it, and not among the files"
                " its `RECORD` lists. The licence is named above; the text has to be obtained from"
                " the project before shipping.",
            )
            mcp_count += 1

    # What `tools/` holds: the skill fetcher and its closure, which every build stages, plus the
    # browser tooling when `-Browser` was used. Those directories are copied into the bundle file
    # for file, so their licence texts have to travel with them. The set is walked from the
    # manifests rather than typed here, for the reason the Python half gives above: a list goes
    # wrong the day a package gains a dependency, and the notices would then quietly stop covering
    # what the bundle carries.
    node_count = 0
    parts += ["## Node — inside `tools/`", ""]
    for name, version, licence in node_licences(
        ROOT / "package.json", ROOT / "node_modules", closure=True
    ):
        directory = ROOT / "node_modules" / name
        bundle_node.append((name, version, licence))
        parts += licence_block(
            f"### `{name}` {version}",
            licence,
            crate_licence_text(directory) if directory.is_dir() else "",
            "The installed package carries no licence file matching its declared name; the"
            " declaration above is what its `package.json` says. The text has to be obtained"
            " from the project before shipping.",
        )
        node_count += 1
    node_exe, node_version, node_text = node_runtime_licence()
    parts += ["### The node runtime itself", ""]
    if not node_exe:
        parts += [
            "_No `node` was on the PATH of the machine that generated this file, so the runtime"
            " every build copies into `tools\\node.exe` is unknown here. Every build refuses"
            " without one._",
            "",
        ]
    elif node_text:
        parts += [
            f"Copied into `tools\\node.exe` from `{node_exe}` (`{node_version}`).",
            "",
            "```",
            node_text,
            "```",
            "",
        ]
    else:
        parts += [
            f"Every build copies `{node_exe}` (`{node_version}`) into `tools\\node.exe`.",
            "",
            "_No licence file of any spelling was found beside that executable, so a bundle built"
            " here carries an ~87 MB runtime whose licence text is not in it. The Node.js project"
            " states its licence as MIT, plus a list of the licences of the components compiled"
            " into the binary — that is what the project says, not what was read on this machine,"
            " so the text is not reproduced above. Whoever ships such a bundle has to take the"
            " licence from the Node.js distribution and put it in the bundle. This section says so"
            " rather than leaving the gap as an absence._",
            "",
        ]
    parts += [
        "### A staged browser build, if `-BrowserCache` was used",
        "",
        "_A Playwright browser cache holds no licence file beside a chromium build, so there is",
        "nothing here to copy. Chromium's own licence is a BSD-style text plus a list of the",
        "components bundled into it, and whoever ships a bundle containing one has to obtain that",
        "text from the Chromium project. This section says so rather than leaving the gap as an",
        "absence._",
        "",
    ]

    # ffmpeg, since 2026-11-03 (ADR-142). It is not a Python distribution, not an npm package and
    # not a crate, so no loop above can reach it: it is a binary and seven DLLs copied into
    # `tools\ffmpeg`, and the licence it comes under is copyleft-with-permission (LGPL), which asks
    # for the text and a pointer to the source to travel with the object code. Both do — as files
    # beside the executable — and they are reproduced here as well, because the notices file is what
    # someone redistributing a bundle reads first and a pointer to a file they have not opened yet is
    # a weaker conveyance than the text.
    ffmpeg_pins = ffmpeg_pinning()
    ffmpeg_text, ffmpeg_note, ffmpeg_bytes = staged_ffmpeg()
    parts += ["## ffmpeg — inside `tools/ffmpeg`, on every build", ""]
    if not ffmpeg_bytes:
        parts += [
            "_No ffmpeg is staged at `dist\\.tools\\ffmpeg` on the machine that generated this file,"
            " so nothing about one can be read here. `scripts\\package.ps1` refuses such a build"
            " machine unless it was asked for `-NoFfmpeg`. A bundle that does carry one carries"
            " `LICENSE.txt` and `PROVENANCE.txt` beside the executable, and those two files are what"
            " this section would have reproduced._",
            "",
        ]
    else:
        parts += [
            "Every build copies the staged copy into `tools\\ffmpeg`:",
            "",
            f"- build: **{ffmpeg_pins.get('banner', 'no banner pinned in the fetch script')}**",
            f"- asset: `{ffmpeg_pins.get('asset', 'not pinned')}` from the release tag "
            f"`{ffmpeg_pins.get('tag', 'not pinned')}`",
            f"- archive: `sha256 {ffmpeg_pins.get('sha256', 'not pinned')}`, "
            f"{ffmpeg_pins.get('zipbytes', '?')} bytes of zip",
            f"- staged: {ffmpeg_bytes:,} bytes — `ffmpeg.exe` and the seven DLLs it links against. "
            "`ffprobe.exe` and `ffplay.exe` are in the upstream archive and are not staged: nothing "
            "in this product calls them.",
            "",
            "**GNU Lesser General Public License, version 3 or later.** The LGPL variant rather than"
            " the GPL one, because the capture path needs only `dshow`, `pcm_s16le` and the `s16le`"
            " muxer — all native to ffmpeg — and pays for no component that is disabled in this"
            " build. The *shared* variant is staged rather than the static one: the obligation is"
            " satisfied by dynamic linking, and the DLLs beside the exe are the library in"
            " object-code form, which is the form a recipient can relink against their own ffmpeg.",
            "",
            "Both files travel inside the bundle, beside the executable, and are reproduced below.",
            "",
        ]
        parts += licence_block(
            "### The licence text — `tools/ffmpeg/LICENSE.txt`",
            "GNU Lesser General Public License, version 3 or later",
            ffmpeg_text,
            "The staged copy carries no `LICENSE.txt`, so the text above is missing from the bundle"
            " as well. An LGPL build cannot be conveyed without it — re-run"
            " `scripts\\fetch-ffmpeg.ps1 -Force` and rebuild.",
        )
        if ffmpeg_note:
            # Not "### `tools/ffmpeg/PROVENANCE.txt`": `portable-probe.mjs` counts headings of the
            # generator's entry form — `### ` + a backticked name — and compares that count with the
            # machine block's claims, so a section heading written that way arrives as a component
            # nothing claims. Measured 2026-11-03: 429 headings against 428 claimed, and the extra
            # one was this heading. The prose prefix is what its sibling heading already uses.
            parts += [
                "### The provenance note — `tools/ffmpeg/PROVENANCE.txt`",
                "",
                "```",
                ffmpeg_note.strip(),
                "```",
                "",
            ]

    # Corresync, the first third-party *server* this build ships by default (ADR-159). No loop
    # above can reach it either: it is not a Python distribution, an npm package or a crate — it
    # is an `.mcpb` archive staged under `tools\mcp_bundles`, which the product verifies against
    # its own pinned digest and unpacks at first start. The archive declares Apache-2.0 in its
    # manifest and carries its own `LICENSE` and `third_party_licenses/` members, so unlike uv —
    # whose zip carries no text at all — the conveyance travels inside the object code itself.
    # This section reads those members out of the staged archive without extracting or running
    # anything from it: the only place those bytes execute is a person's own machine, after their
    # own switch. Headings keep the prose prefix for the ffmpeg heading-count reason above.
    cor_pins = corresync_pinning()
    cor_licence, cor_note, cor_bytes, cor_third, cor_name = staged_corresync()
    parts += ["## Corresync — inside `tools/mcp_bundles`, on every build", ""]
    if not cor_bytes:
        parts += [
            "_No `.mcpb` archive is staged at `dist\\.tools\\mcp_bundles` on the machine that",
            "generated this file, so nothing about one can be read here. `scripts\\package.ps1`",
            "refuses such a build machine outright — unlike ffmpeg, this tier has no off switch —",
            "so a bundle made elsewhere carries `corresync_0.9.4.mcpb` and its `PROVENANCE.txt`,",
            "and this section would have read the licence out of the archive itself._",
            "",
        ]
    else:
        parts += [
            "Every build copies the staged archive into `tools\\mcp_bundles`. The application then",
            "unpacks it on a first start — into the user's data directory, not into the bundle —",
            "and only after hashing those bytes against the digest pinned in",
            "`maximus\\mcp\\bundles.py::SHIPPED_BUNDLES`. The unpack itself starts nothing; the",
            "row it seeds ships switched on (ADR-198), and the application's own discovery starts",
            "the server at its first session — with no mail account added, there is nothing of",
            "anyone's for it to read, and the panel switches the row off.",
            "",
            f"- package: **corresync {cor_pins.get('version', 'not pinned')}**, release tag "
            f"`{cor_pins.get('tag', 'not pinned')}`",
            f"- archive: `{cor_name}`, {cor_bytes:,} bytes, staged file for file by "
            "`scripts\\fetch-corresync.ps1`",
            f"- digest: `sha256 {cor_pins.get('sha256', 'not pinned')}` — this is *not* a",
            "  self-measurement: it is the `fileSha256` the MCP registry publishes for this",
            "  package entry, re-read from the live registry by the fetcher on every run and",
            "  re-checked against the bytes by the product on every unpack. An archive that",
            "  drifted is refused, never unpacked.",
            "- signature: none. The archive is unsigned, and the row the unpack writes says",
            '  "unsigned" on the panel for exactly that reason.',
            "",
        ]
        parts += licence_block(
            "### The licence text carried inside the archive (`LICENSE`)",
            "Apache License, version 2.0",
            cor_licence,
            ("The staged archive carries no `LICENSE` member, so the text above is missing from the"
             " bundle as well — the manifest still declares Apache-2.0, but a declaration without"
             " the text is not a conveyance. Re-run `scripts\\fetch-corresync.ps1 -Force` and"
             " rebuild, and ask why the upstream asset changed if it comes back without one."),
        )
        if cor_third:
            parts += [
                f"**Third-party notices carried inside the archive.** The archive holds "
                f"{len(cor_third)} members",
                "under `third_party_licenses/` — the upstream author's notices for what the binary",
                "inside conveys. They travel inside the same bytes that travel to the user, and",
                "they arrive beside the server when it unpacks. They are not reproduced here:",
                "they are another project's inventory of its own components, not this one's, and",
                "the object code that needs them carries them. What *is* reproduced above is the",
                "licence the manifest itself declares.",
                "",
            ]
        else:
            parts += [
                "**No `third_party_licenses/` members in the staged archive.** What was measured at",
                "pinning time (2026-11-08) found them, so an archive that now lacks them is a",
                "different archive than the one this section describes — check the digest",
                "attribution before shipping.",
                "",
            ]
        if cor_note:
            parts += [
                "### The provenance note — `tools/mcp_bundles/PROVENANCE.txt`",
                "",
                "```",
                cor_note.strip(),
                "```",
                "",
            ]

    rs_count = 0
    parts += ["## Rust — inside the shell", ""]
    for name, version, licence in cargo_licences():
        directory = crate_directory(name, version)
        if directory is None:
            continue
        bundle_rs.append((name, version, licence))
        parts += licence_block(
            f"### `{name}` {version}",
            licence,
            crate_licence_text(directory),
            f"The crate's source is at `{directory.name}` but carries no licence file matching"
            " its declared name; the declaration above is what the manifest says.",
        )
        rs_count += 1

    # The same block `LICENSES.md` carries, over the rows this file carries. Without it a
    # packaged build's About panel has nothing to read — the repository's report does not
    # travel — and the panel would have to say "this build carries no report" about a file
    # sitting beside the executable. It counts the bundle, not the repository: the UI's npm
    # dependencies and the lock-file crates that were never unpacked are in `LICENSES.md` and
    # not in a bundle, and a panel that recited the repository's numbers from inside a build
    # would be naming software the person is not running.
    bundle_tally = counts(bundle_py + bundle_mcp + bundle_node + bundle_rs)
    # Same shape rule as the repository block above: the buckets are measured numbers, and a zero
    # bucket must not vanish from the JSON the panel reads.
    for bucket in ("permissive", "review", "unread", "first-party"):
        bundle_tally.setdefault(bucket, 0)
    parts[block_at:block_at] = [
        "The block below is the same report as data, for the application's About panel. It",
        "counts what *this file* carries, which is not what `LICENSES.md` counts: the UI's npm",
        "dependencies are compiled into the shell, and the crates this build never compiled are",
        "not here.",
        "",
        "```json",
        json.dumps(
            {
                "generated_by": "scripts/license-report.py --notices",
                "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
                "counts": {
                    "python": len(bundle_py),
                    "mcp_python": len(bundle_mcp),
                    "node_tools": len(bundle_node),
                    "rust": len(bundle_rs),
                    **bundle_tally,
                },
                "review": (
                    structured(bundle_py, "python", "review")
                    + structured(bundle_mcp, "mcp", "review")
                    + structured(bundle_node, "node", "review", annotate=False)
                    + structured(bundle_rs, "rust", "review")
                ),
            },
            indent=2,
            ensure_ascii=False,
        ),
        "```",
        "",
    ]

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(parts), encoding="utf-8")
    return py_count, node_count, rs_count, mcp_count


def notes(where: str) -> dict[str, str]:
    """Per-package context that turns a licence finding into a packaging decision."""
    if where == "python":
        # Every installed name gets an answer, not only the ones something requires: PyInstaller
        # is required by nothing and is still a GPL row a reader needs to see is build-only.
        shipped = set(shipped_python_names())
        parents = python_parents()
        installed = {(d.metadata.get("Name") or "").lower() for d in metadata.distributions()}
        annotated: dict[str, str] = {}
        for name in installed:
            pieces: list[str] = []
            found = parents.get(name, [])
            if found:
                pieces.append("required by " + ", ".join(f"`{p}`" for p in found))
            if name not in shipped:
                pieces.append("not in the bundle: nothing at runtime needs it")
            annotated[name] = " — ".join(pieces)
        return {name: note for name, note in annotated.items() if note}
    if where == "mcp":
        # A population of its own, with its own parents: the sidecar's graph says nothing about
        # what the desktop server pulled in. And "not in the bundle" — the sentence the venv
        # branch writes for a package nothing at runtime needs — would be exactly backwards here,
        # because every row in this population is in the bundle. That is the whole reason the
        # branch exists.
        annotated = {
            name: "staged for the tool servers, required by "
            + ", ".join(f"`{p}`" for p in found)
            for name, found in staged_mcp_parents().items()
        }
        # Two names, because this environment pins two packages. The third name that used to sit
        # in this tuple — the search package — left the lock and the rows it was pinned for on
        # 2026-11-14 (ADR-183), and a licence note for a package no lock names would be an
        # inventory row describing bytes no build stages.
        for pinned in ("windows-mcp", "mcp"):
            annotated.setdefault(pinned, "pinned by Maximus itself (ADR-095)")
        return {name: note for name, note in annotated.items() if note}
    if where == "rust":
        return {
            name: "in the graph via " + ", ".join(f"`{p}`" for p in found)
            for name, found in cargo_parents().items()
            if found
        }
    if where == "node":
        return {name: kind for name, kind in node_kinds().items()}
    return {}


def voice_pinning() -> tuple[str, str, list]:
    """The pinned voice repository, the pinned commit, and the voices pinned at it.

    Not restated in this script: the same four hashes are what `scripts/fetch-piper-voices.py`
    verifies a download against and what `voice_status()` checks on disk, so a voice bumped in the
    code moves this file with it, while a voice bumped *only* here would leave a licence inventory
    describing bytes the product never fetches. Importing the module is cheap — `piper` itself is
    imported inside the functions that need it, not at module scope.
    """
    from maximus.voice import tts_piper  # noqa: PLC0415

    return (
        tts_piper.VOICE_REPO,
        tts_piper.VOICE_REVISION,
        list(tts_piper.KNOWN_VOICES.values()),
    )


def ffmpeg_pinning() -> dict[str, str]:
    """The ffmpeg a bundle carries: release tag, asset name, sha256, zip bytes, version banner.

    Read out of `scripts/fetch-ffmpeg.ps1`, which is the only place the download happens and the
    only place those values are written down. Restating them here would be a second copy of a hash,
    and a licence inventory naming bytes the recipe no longer fetches is worse than one that says it
    cannot tell. The fetch script's own header is where the honest qualifier lives: these releases
    publish no checksum asset, so that hash is what the pinning machine measured, not an upstream
    attestation.
    """
    script = ROOT / "scripts" / "fetch-ffmpeg.ps1"
    if not script.is_file():
        return {}
    text = script.read_text(encoding="utf-8", errors="replace")
    pins: dict[str, str] = {}
    for name in ("Tag", "Asset", "Sha256", "ZipBytes", "Banner"):
        # The optional quotes are not decoration: `$ZipBytes = 76576512` is a bare number in the
        # fetch script and the other four are quoted strings, and a pattern that required quotes
        # printed `(? bytes)` into the report — a placeholder where a measured figure belongs.
        found = re.search(rf"^\${name}\s*=\s*'?([^'\r\n]+?)'?\s*$", text, re.MULTILINE)
        if found:
            pins[name.lower()] = found.group(1)
    return pins


def staged_ffmpeg() -> tuple[str, str, int]:
    """The staged copy's licence text, its provenance note, and how many bytes are staged.

    Read from `dist\\.tools\\ffmpeg` — the directory `scripts/package.ps1` copies into the bundle —
    so what this reports is the bytes that will travel rather than a description of them. Empty
    strings and a zero count mean this machine has no staged copy, which is a fact the output says
    out loud instead of leaving as an absence.
    """
    directory = ROOT / "dist" / ".tools" / "ffmpeg"
    if not directory.is_dir():
        return "", "", 0
    files = [entry for entry in directory.iterdir() if entry.is_file()]
    licence = directory / "LICENSE.txt"
    note = directory / "PROVENANCE.txt"
    return (
        licence.read_text(encoding="utf-8", errors="replace") if licence.is_file() else "",
        note.read_text(encoding="utf-8", errors="replace") if note.is_file() else "",
        sum(entry.stat().st_size for entry in files),
    )


def corresync_pinning() -> dict[str, str]:
    """The archive this build ships with: release tag, version, asset name, sha256, byte count.

    Read out of `scripts/fetch-corresync.ps1`, which is the only place the download happens —
    ffmpeg's rule, and it bites harder here because this hash is not a self-measurement at all:
    it is the `fileSha256` the MCP registry publishes for the package entry, which the fetcher
    re-reads from the live registry on every run. Restating it in this file would be a fourth
    copy of the number (fetcher, backend, artefact list) and the one here could go stale without
    anything noticing.
    """
    script = ROOT / "scripts" / "fetch-corresync.ps1"
    if not script.is_file():
        return {}
    text = script.read_text(encoding="utf-8", errors="replace")
    pins: dict[str, str] = {}
    for name in ("Tag", "Version", "Asset", "Sha256", "ArcBytes"):
        found = re.search(rf"^\${name}\s*=\s*'?([^'\r\n]+?)'?\s*(?:#.*)?$", text, re.MULTILINE)
        if found:
            pins[name.lower()] = found.group(1)
    return pins


def staged_corresync() -> tuple[str, str, int, list[str], str]:
    """The licence text *inside* the staged archive, its provenance note, its bytes, its
    third-party-licence members, and its file name.

    The archive is read, never extracted and never run: `zipfile` reads the central directory and
    one member. That restraint is the whole posture of ADR-159 — the binary inside belongs to
    somebody else, and the only place this repository executes it is the person's own machine, on
    their own switch. An empty name and zero bytes mean this machine has no staged archive, which
    the output says out loud rather than leaving as an absence.
    """
    directory = ROOT / "dist" / ".tools" / "mcp_bundles"
    archives = sorted(directory.glob("*.mcpb")) if directory.is_dir() else []
    if not archives:
        return "", "", 0, [], ""
    archive = archives[0]
    note = directory / "PROVENANCE.txt"
    licence_text = ""
    third: list[str] = []
    with zipfile.ZipFile(archive) as zf:
        if "LICENSE" in zf.namelist():
            licence_text = zf.read("LICENSE").decode("utf-8", errors="replace")
        third = [name for name in zf.namelist() if name.startswith("third_party_licenses/") and not name.endswith("/")]
    return (
        licence_text,
        note.read_text(encoding="utf-8", errors="replace") if note.is_file() else "",
        archive.stat().st_size,
        third,
        archive.name,
    )


def report_data_dir() -> Path:
    """The data directory the application on this machine actually reads.

    The same three-way rule `scripts/package.ps1` and the dev launchers use, for the same reason: on
    this machine the fetched models live under `<repo>/data`, because `dev.ps1` and `dev-tauri.ps1`
    both run against it, and a report that looked only at `%LOCALAPPDATA%` would say "no weights"
    about the folder the application reads.
    """
    local = os.environ.get("LOCALAPPDATA", "")
    return (
        Path(os.environ["MAXIMUS_DATA_DIR"])
        if os.environ.get("MAXIMUS_DATA_DIR")
        else ROOT / "data"
        if (ROOT / "data").is_dir()
        else Path(local) / "Maximus"
        if local
        else ROOT / "data"
    )


def staged_whisper_weights() -> tuple[str, list[str], bool, str]:
    """Where the weights were read from, what files a snapshot holds, and whether any is a licence.

    The weights are not a distribution, so nothing in the tables above covers them, and the question
    a licence report has to answer is what is actually in the folder that travels. Three places are
    tried, in that order: the staged bundle, the sidecar directory a `-SkipSidecar` run reuses, and
    the data directory the fetcher wrote — which is what a build stages *from*, so a checkout that
    has never been packaged can still be told what the four files are and whether one of them is a
    licence. The fourth element says which of the three it was, because "the folder that travels" and
    "the folder a build would copy" are different sentences.

    The boolean is the honest part: this reads a directory, not a model card, and it reports *no
    licence file* when that is what the directory holds.
    """
    for label, candidate in (
        (
            "the staged bundle",
            ROOT / "dist" / "portable" / "Maximus" / "maximus-backend" / "models" / "whisper",
        ),
        (
            "the sidecar directory a build reuses",
            ROOT / "dist" / "sidecar-dir" / "maximus-backend" / "models" / "whisper",
        ),
        ("the data directory the fetcher wrote", report_data_dir() / "models" / "whisper"),
    ):
        if not candidate.is_dir():
            continue
        for snapshot in sorted(candidate.glob("*/snapshots/*")):
            names = sorted(entry.name for entry in snapshot.iterdir() if entry.is_file())
            if names:
                return (
                    str(snapshot),
                    names,
                    any(name.upper().startswith(("LICENSE", "COPYING")) for name in names),
                    label,
                )
    return "", [], False, ""


def staged_rag_weights() -> tuple[str, list[str], bool, str, int, tuple[int, str] | None]:
    """Where the embedder weights were read from, what the snapshot holds, and the tree's bytes.

    The same question the recogniser's weights get, and the same three places tried in the same
    order (ADR-164). What differs is the shape being looked for, and it is looked for rather than
    named: fastembed's registry entry for the quantized `nomic-ai/nomic-embed-text-v1.5-Q` caches
    under the **unquantized** repository directory, because the two entries are one repository
    whose files differ. Matching a pinned directory name here would be a second copy of that quirk,
    so this walks a snapshot holding an `onnx` graph, which is exactly what
    `maximus.rag.embedder.weights_present()` does.

    File names come back *relative to the snapshot*: the one file worth naming in this list is a
    level down (`onnx/model_quantized.onnx`), and a bare basename would hide that the graph is not
    beside its configs. The fifth element is the whole tree as it travels — `refs/`, `trees/`,
    `files_metadata.json` and `snapshots/**`, with the cache's `blobs/` deliberately left behind —
    because the number a bundle's readme quotes is that tree and not one file. The sixth is that
    one large file hashed off the tree the bundle carries: `(bytes, sha256)`, read from disk rather
    than looked up, because `fetch-embedder-model.py` pins nothing and a reader of a shipped bundle
    deserves to ask *which bytes* — a measurement after the fact, not a pin.
    """
    for label, candidate in (
        (
            "the staged bundle",
            ROOT / "dist" / "portable" / "Maximus" / "maximus-backend" / "models" / "rag",
        ),
        (
            "the sidecar directory a build reuses",
            ROOT / "dist" / "sidecar-dir" / "maximus-backend" / "models" / "rag",
        ),
        ("the data directory the fetcher wrote", report_data_dir() / "models" / "rag"),
    ):
        if not candidate.is_dir():
            continue
        tree = sum(p.stat().st_size for p in candidate.rglob("*") if p.is_file())
        for snapshot in sorted(candidate.glob("*/snapshots/*")):
            names = sorted(
                p.relative_to(snapshot).as_posix() for p in snapshot.rglob("*") if p.is_file()
            )
            if not names:
                continue
            digest: tuple[int, str] | None = None
            graph = next((name for name in names if name.endswith(".onnx")), "")
            if graph:
                handle = snapshot / graph
                hasher = hashlib.sha256()
                with handle.open("rb") as stream:
                    for block in iter(lambda: stream.read(1 << 20), b""):
                        hasher.update(block)
                digest = (handle.stat().st_size, hasher.hexdigest())
            return (
                str(snapshot),
                names,
                any(
                    Path(name).name.upper().startswith(("LICENSE", "COPYING")) for name in names
                ),
                label,
                tree,
                digest,
            )
    return "", [], False, "", 0, None


def table(rows: list[tuple[str, str, str]]) -> str:
    if not rows:
        return "_nothing found_\n"
    lines = ["| package | version | licence |", "|---|---|---|"]
    lines += [f"| `{n}` | {v} | {lic} |" for n, v, lic in rows]
    return "\n".join(lines) + "\n"


def bucketed(
    rows: list[tuple[str, str, str]],
    where: str,
    wanted: str,
    show_licence: bool = True,
    with_notes: bool = False,
) -> list[str]:
    """The rows in one classification bucket, as markdown bullets.

    `show_licence` is off for the first-party bucket. The tree's own licence is stated — MIT,
    since ADR-103, in `LICENSE` and in both manifests, and the *This tree* section below says so
    in prose — but this function reads licences off installed metadata and the local cargo
    registry cache, and a path crate is not in that cache, so the rust row's licence field is
    still the placeholder "not in the local registry cache". Printing it would be a sentence
    about the cache rather than about the code.
    """
    annotations = notes(where) if with_notes else {}
    return [
        f"- **`{name}` {version}** ({where})"
        + (f": `{licence}`" if show_licence else "")
        # Looked up lower-cased, the way :func:`structured` looks it up. The two used to differ:
        # this line tested `name.lower() in annotations` and then indexed with `annotations[name]`,
        # so a distribution whose metadata spells its own name with a capital — `Levenshtein`,
        # `PyYAML` — passed the test and raised `KeyError` on the index. Measured on this machine
        # on 2026-10-27, where covering the staged tool servers turned it into a crash.
        + (f" — {annotations[name.lower()]}" if name.lower() in annotations else "")
        for name, version, licence in rows
        if classify(name, licence) == wanted
    ]


def counts(rows: list[tuple[str, str, str]]) -> dict[str, int]:
    tally: dict[str, int] = {}
    for name, _, licence in rows:
        bucket = classify(name, licence)
        tally[bucket] = tally.get(bucket, 0) + 1
    return tally


def structured(
    rows: list[tuple[str, str, str]], where: str, wanted: str, *, annotate: bool = True
) -> list[dict[str, str]]:
    """The same bucket :func:`bucketed` prints, as data instead of bullets.

    The bullets are for a person reading the file; this is for the application's About panel, which
    has to name the components outside the permissive set without parsing prose. Two renderings of
    one bucket is a drift risk, and it is pinned:
    ``test_the_machine_block_and_the_bullets_are_the_same_rows`` compares the two for a bucket.

    ``annotate=False`` drops the per-package note. The notes come from :func:`notes`, which
    answers for one population per kind — for ``node`` that is the *UI* manifest — so the
    notices file, whose Node rows are the bundled browser tooling, has to ask for the rows
    without the notes rather than print what the UI's manifest says about a package the UI does
    not declare.
    """
    annotations = notes(where) if annotate else {}
    return [
        {
            "name": name,
            "version": version,
            "kind": where,
            "licence": licence,
            "note": annotations.get(name.lower(), ""),
        }
        for name, version, licence in rows
        if classify(name, licence) == wanted
    ]


def main() -> int:
    global MCP_ENV
    # `--mcp-env <path>|none`: what the caller is about to put in the bundle. `package.ps1` passes
    # the environment it is staging for a `-McpTools` build and `none` for every other one, because
    # the fetched environment sits in `dist\` and outlives the build that fetched it. Without the
    # flag the default glob stands, which is right for a person running this by hand in a checkout
    # and wrong for a recipe that knows what it is shipping.
    env_at = sys.argv.index("--mcp-env") if "--mcp-env" in sys.argv else -1
    if env_at != -1:
        if len(sys.argv) <= env_at + 1:
            print("--mcp-env needs a path, or `none`", file=sys.stderr)
            return 2
        value = sys.argv[env_at + 1].strip()
        MCP_ENV = None if value.lower() == "none" else Path(value)
    py = python_licences()
    mcp_py = staged_mcp_licences()
    js = node_licences(ROOT / "app" / "package.json", ROOT / "app" / "node_modules")
    tools = node_licences(ROOT / "package.json", ROOT / "node_modules", closure=True)
    rs = cargo_licences()
    voice_repo, voice_revision, voices = voice_pinning()
    # The two things a bundle ships that are not distributions: the ffmpeg binary in `tools\ffmpeg`
    # and the CTranslate2 weights beside the sidecar. Neither appears in a table above, and both are
    # on every build since 2026-11-03, so both get a section of their own rather than a bullet.
    ffmpeg_pins = ffmpeg_pinning()
    ffmpeg_text, ffmpeg_note, ffmpeg_bytes = staged_ffmpeg()
    weights_dir, weights_files, weights_licence, weights_from = staged_whisper_weights()
    # ADR-164's payload: the same kind of thing (not a distribution, staged beside the sidecar, on
    # every build unless asked not to) and the same three-way read.
    rag_dir, rag_files, rag_licence, rag_from, rag_bytes, rag_graph = staged_rag_weights()
    rag_graph_name = next((name for name in rag_files if name.endswith(".onnx")), "")
    rag_graph_bytes, rag_graph_sha = rag_graph if rag_graph else (0, "")
    # Built here rather than inline in the document below, because both halves have a second case:
    # a build machine that never ran the fetcher, and a checkout with no weights staged. Saying "I
    # could not read one" is a different set of lines from naming a build, and neither is left as
    # an absence.
    ffmpeg_lines = (
        [
            f"- build: **{ffmpeg_pins.get('banner', 'no banner pinned in the fetch script')}**",
            f"- archive: `{ffmpeg_pins.get('asset', 'not pinned')}` from the release tag "
            f"`{ffmpeg_pins.get('tag', 'not pinned')}`, `sha256 {ffmpeg_pins.get('sha256', 'not pinned')}` "
            f"({ffmpeg_pins.get('zipbytes', '?')} bytes)",
            f"- staged: {ffmpeg_bytes:,} bytes — `ffmpeg.exe` and the seven DLLs it links against. "
            "`ffprobe.exe` and `ffplay.exe` are in the archive and are not staged: nothing in this "
            "product calls them.",
            "",
            "**GNU Lesser General Public License, version 3 or later.** The LGPL variant rather than "
            "the GPL one, because the capture path needs only `dshow`, `pcm_s16le` and the `s16le` "
            "muxer — all native to ffmpeg — and this build has libx264, libx265 and libxvid "
            "disabled, so nothing here pays for a copyleft component it does not use. The *shared* "
            "variant is staged rather than the static one: the obligation is met by dynamic linking, "
            "and the DLLs beside the exe are the library in object-code form, which is what a "
            "recipient would need in order to relink against their own ffmpeg.",
            "",
            "The licence text (`LICENSE.txt`, the LGPL v3 text as the archive carries it) and a note "
            "naming the build, the URL, the hash and where the source is (`PROVENANCE.txt`) are "
            "staged beside the executable and travel inside the bundle; `--notices` reproduces both "
            "in `THIRD-PARTY-NOTICES.md`.",
            "",
            "One honest qualifier, taken from the fetch script's own header: these releases publish "
            "no checksum asset, so the sha256 above is what the machine that took the pin measured "
            "from the bytes that URL served, cross-checked against the banner the binary prints and "
            "against the byte count the release API reported for the asset. That is a weaker claim "
            "than the PyPI-sourced hashes in `requirements-mcp.txt`, and it is stated here rather "
            "than smoothed over.",
            "",
        ]
        if ffmpeg_bytes
        else [
            "_No ffmpeg is staged at `dist\\.tools\\ffmpeg` on the machine that generated this file, "
            "so nothing about one can be read here. `scripts\\package.ps1` refuses such a build "
            "machine unless it was asked for `-NoFfmpeg`. A bundle that does carry one carries "
            "`LICENSE.txt` and `PROVENANCE.txt` beside the executable._",
            "",
        ]
    )
    cor_pins_m = corresync_pinning()
    cor_m_licence, cor_m_note, cor_m_bytes, cor_m_third, cor_m_name = staged_corresync()
    corresync_lines = (
        [
            f"- archive: **`{cor_m_name}`**, {cor_m_bytes:,} bytes, staged by "
            "`scripts\\fetch-corresync.ps1` and copied into `tools\\mcp_bundles` on every build",
            f"- digest: `sha256 {cor_pins_m.get('sha256', 'not pinned')}` — this one is not a "
            "self-measurement: it is the `fileSha256` the MCP registry publishes for the `mcpb` "
            f"entry of `io.github.nkiyohara/corresync` {cor_pins_m.get('version', '?')}; the fetcher "
            "re-reads that attestation from the live registry on every run, and the application "
            "re-checks the bytes against its own copy of the pin at every unpack",
            "- declared licence: **Apache License 2.0**, and the archive carries its own `LICENSE` "
            f"member and {len(cor_m_third)} `third_party_licenses/` members — read out of the staged "
            "archive by this script through the ZIP API, without extracting or running anything",
            "- signature: none — the archive is unsigned, and the seeded server row's own note says "
            "so on the panel.",
            "",
            "The full licence text and the provenance note are reproduced in the bundle's own "
            "`THIRD-PARTY-NOTICES.md` (`--notices`), not restated here. This is the first "
            "third-party **binary** the build ships as a default (ADR-159): a mail, calendar and "
            "tasks server, seeded **switched on** since ADR-198 and started by the application's "
            "own discovery at its first session — with no mail account configured it has nothing "
            "of anyone's to read, and the tool panel is where the row is switched off. "
            "The per-tool classification that ships with it is that person's recorded verdicts, and "
            "nothing in this repository executes the binary — this file read it as a zip.",
            "",
        ]
        if cor_m_bytes
        else [
            "_No `.mcpb` archive is staged at `dist\\.tools\\mcp_bundles` on the machine that "
            "generated this file. `scripts\\package.ps1` refuses such a build machine outright — "
            "this tier is on every build and has no off switch — so a bundle made elsewhere "
            "carries the archive, its `PROVENANCE.txt`, and the licence read out of the archive._",
            "",
        ]
    )
    weights_lines = (
        [
            f"Read from {weights_from}, at `{weights_dir}`:",
            "",
            "- files: " + ", ".join(f"`{name}`" for name in weights_files),
            "- a licence file among them: "
            + ("**yes**" if weights_licence else "**no — none, of any spelling**"),
            "",
            "That last line is read from the directory, not from a model card, and it is the open "
            "item: the terms the *model* is under are not inside the bytes a bundle ships. Making "
            "the weights the default moved that item into every bundle; it did not close it. "
            "Whoever ships them has to obtain the terms for the model itself — the upstream "
            "project's model card is where they would be found, and this script did not read it.",
            "",
        ]
        if weights_files
        else [
            "_No weights are staged under `dist\\` on the machine that generated this file, so the "
            "folder that would travel cannot be listed here. `scripts\\package.ps1` refuses such a "
            "build machine unless it was asked for `-NoWhisper`._",
            "",
        ]
    )
    rag_weights_lines = (
        [
            f"Read from {rag_from}, at `{rag_dir}`:",
            "",
            "- files, relative to that snapshot: " + ", ".join(f"`{name}`" for name in rag_files),
            "- a licence file among them: "
            + ("**yes**" if rag_licence else "**no — none, of any spelling**"),
            f"- the whole tree that travels into the bundle: {rag_bytes:,} bytes",
            *(
                [
                    f"- the graph itself, `{rag_graph_name}`: {rag_graph_bytes:,} bytes, sha256 "
                    f"`{rag_graph_sha}` — hashed off the file that travels. Nothing in the build "
                    "compares that digest against an expected value, so it is a measurement of "
                    "which bytes shipped, not a pin: ADR-164 leaves the pin open."
                ]
                if rag_graph
                else []
            ),
            "",
            "That tree is a *trimmed* Hugging Face cache, and the trim is why this row needs a "
            "section of its own. A cache stores a model twice over: the bytes live in a "
            "content-addressed `blobs/` store and `snapshots/**` holds links into it. NSIS copies "
            "files, so a payload cannot carry those links, and copying the tree with the links "
            "resolved into bytes writes the same graph three times — measured 413,325,656 bytes "
            "for the whole cache against 138,016,942 for the trimmed copy. `scripts"
            "\\fetch-embedder-model.py --stage` keeps `refs/`, `trees/`, `files_metadata.json` "
            "and `snapshots/**`, then loads the result under `HF_HUB_OFFLINE=1` and refuses a "
            "tree that did not answer from itself: a bundle cannot carry weights its own loader "
            "cannot find.",
            "",
            "The open item is the recogniser's open item, found again from a different directory. "
            "The *distributions* that fetch and run this model are in the table above with their "
            "licences read from their own metadata; the **model** is not a distribution, and its "
            "terms are not inside the bytes a bundle ships. The pinned registry name is not even "
            "the repository name (`nomic-ai/nomic-embed-text-v1.5-Q` caches under "
            "`models--nomic-ai--nomic-embed-text-v1.5`, because the quantized and unquantized "
            "entries are one repository whose files differ), so a person chasing the terms needs "
            "that spelling too. The card itself was not read by this script, which read a "
            "directory.",
            "",
        ]
        if rag_files
        else [
            "_No embedder weights are staged under `dist\\` or in this machine's data directory, "
            "so the folder that would travel cannot be listed here. "
            "`scripts\\fetch-embedder-model.py` is the command that fetches them, and "
            "`scripts\\package.ps1` refuses a `-Rag` build machine that has not run it._",
            "",
        ]
    )
    # One list for the buckets, two for the tables: the UI's dependencies and the bundled browser
    # tooling are different sets of files in different directories, and a `-Browser` build ships
    # the second one. Collapsing them into one table would lose which is which.
    node = js + tools
    if not py and not mcp_py and not node and not rs:
        print(
            "nothing to report: no venv, no staged tool servers, no node_modules, no Cargo.lock",
            file=sys.stderr,
        )
        return 1

    # `--notices <path>` additionally writes the file that travels inside the bundle: the
    # licence *texts*, not the names, for exactly what the build contains.
    at = sys.argv.index("--notices") if "--notices" in sys.argv else -1
    if at != -1 and not (len(sys.argv) > at + 1):
        print("--notices needs a path to write to", file=sys.stderr)
        return 2

    # Three buckets, not two. A crate locked for a platform this build does not compile is never
    # fetched into the local registry cache, so its licence cannot be read here — and printing
    # that as "outside the permissive set" would bury the handful of real findings under hundreds
    # of rows that say nothing about any licence.
    review = (
        bucketed(py, "python", "review", with_notes=True)
        + bucketed(mcp_py, "mcp", "review", with_notes=True)
        + bucketed(node, "node", "review", with_notes=True)
        + bucketed(rs, "rust", "review", with_notes=True)
    )
    unread = (
        bucketed(py, "python", "unread")
        + bucketed(mcp_py, "mcp", "unread")
        + bucketed(node, "node", "unread")
        + bucketed(rs, "rust", "unread")
    )
    tally = counts(py + mcp_py + node + rs)
    # The four classification buckets are part of the block's shape *at zero*. Measured 2026-11-05:
    # a `cargo metadata` that fills the registry cache moved every rust licence out of unread, the
    # bucket went from 164 to nothing, and `**tally` dropped the key — which reads to a consumer as
    # "the generator forgot a count", not as "nothing is unread", and it broke the panel's shape
    # test. A zero is a measurement; absence is not.
    for bucket in ("permissive", "review", "unread", "first-party"):
        tally.setdefault(bucket, 0)
    # Why each unread row is unread, counted rather than asserted. "The lock file holds
    # other-platform crates" is a claim about this machine until the report prints the split, and
    # one of these reasons — a crate that is unpacked here and still declares no licence — is a
    # thing to chase rather than a thing to explain away.
    reasons: dict[str, int] = {}
    for name, _, licence in py + mcp_py + node + rs:
        if classify(name, licence) == "unread":
            reasons[licence] = reasons.get(licence, 0) + 1
    reason_line = "; ".join(
        f"**{n}** {reason}" for reason, n in sorted(reasons.items(), key=lambda kv: -kv[1])
    )
    tally_line = (
        f"Of those, **{tally.get('permissive', 0)}** are permissive, "
        f"**{tally.get('review', 0)}** are outside that set and listed below, "
        f"**{tally.get('unread', 0)}** have no licence readable from a file on this machine, "
        f"and **{tally.get('first-party', 0)}** are this tree's own."
    )

    # The same numbers, as data. The About panel of the application reads this block rather than
    # parsing the sentences above it, so a reworded report cannot silently change what a person is
    # told about the software this build carries. It is a fenced block inside a markdown file on
    # purpose: one file, one generator, and the human half and the machine half cannot be edited
    # apart.
    summary = {
        "generated_by": "scripts/license-report.py",
        "generated_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "counts": {
            "python": len(py),
            "mcp_python": len(mcp_py),
            "node_ui": len(js),
            "node_tools": len(tools),
            "rust": len(rs),
            **tally,
        },
        "review": (
            structured(py, "python", "review")
            + structured(mcp_py, "mcp", "review")
            + structured(node, "node", "review")
            + structured(rs, "rust", "review")
        ),
        "unread_reasons": reasons,
    }

    parts = [
        "# Licences",
        "",
        "Generated by `scripts/license-report.py` — do not edit by hand. Regenerate with:",
        "",
        "```powershell",
        "uv run --project backend python scripts\\license-report.py",
        "```",
        "",
        f"Read from the metadata installed on this machine: **{len(py)}** Python distributions in",
        f"`backend/.venv`, **{len(js)}** npm packages declared by `app/package.json` (the UI, not",
        f"shipped as source), **{len(tools)}** npm packages behind the repository root's",
        "`package.json` — what it declares plus what those declare about themselves, which is the",
        "closure a build copies into `tools/`: the skill fetcher every build stages and the browser",
        "tooling a `-Browser` build adds — and",
        f"**{len(rs)}** crates in `app/src-tauri/Cargo.lock`.",
        "",
        (
            f"Plus **{len(mcp_py)}** distributions in the tool-server environment at"
            " `dist\\.tools\\mcp\\python`, which `package.ps1 -McpTools` copies into"
            " `tools\\mcp\\python` inside the bundle (ADR-095). It is a second Python world, not"
            " the sidecar's: `backend/.venv` cannot see it, and until 2026-10-27 neither could"
            " this file — which is how 645 MB of third-party code reached a bundle whose notices"
            " named none of it."
            if mcp_py
            else "_No tool-server environment on this machine: `dist\\.tools\\mcp\\python` is"
            " absent, so this run made no `-McpTools` build and has no staged environment to read._"
        ),
        "",
        tally_line,
        "",
        "The block below is the same report as data, for the application's About panel. It is",
        "generated in the same run as the sentences above it, and a test compares the two.",
        "",
        "```json",
        json.dumps(summary, indent=2, ensure_ascii=False),
        "```",
        "",
        "## Needs a look before shipping anything",
        "",
        "Everything below is outside the permissive set (MIT, Apache-2.0, BSD, ISC, CC0, 0BSD,",
        "Zlib, Boost, BlueOak, Python-2.0, Unlicense, CC-BY, WTFPL, PSF, Unicode-3.0, CC-PDDC).",
        "An SPDX `OR` expression counts as permissive when one branch does, which is how",
        "`MIT OR Apache-2.0` is handled; an `AND` expression counts only when both sides do.",
        "MPL-2.0 is deliberately *not* in the permissive set: it is file-level copyleft, and a",
        "bundled MPL component obliges us to keep that file's source available, which is a",
        "decision for a person and not a bucket for a script.",
        "",
        ("\n".join(review) if review else "_nothing outside the permissive set_"),
        "",
        "What the findings above have in common is that they are all MPL-2.0, which is file-level",
        "copyleft: it does not reach the code around it. What it asks of a distributed binary is",
        "that the covered files stay under MPL-2.0, that their source remains obtainable, and that",
        "the licence text travels with the build. A packaged Maximus therefore needs a notices file",
        "naming these components and where their source lives — `certifi` travels inside the",
        "sidecar bundle because httpx needs it at runtime, and the Rust five travel inside the",
        "shell binary because `dom_query` (used by `tauri-utils` and `wry`) and `dirs-sys` need",
        "them. `pathspec` does not travel at all: mypy needs it while linting. This script lists",
        "what has to appear; whether a given build does appear it is a check on the build, not on",
        "this file.",
        "",
        "## Licences this script could not read",
        "",
        "These rows are not findings about a licence. They are places this script has no file to",
        "read, and each needs a lookup rather than a judgement. Counted on this machine:",
        "",
        reason_line,
        "",
        "`Cargo.lock` records the graph for every target and feature; `cargo build` for this",
        "target unpacks only the part it compiles, which is why the Android, GTK, macOS and wasm",
        "crates in the lock file have nothing on disk. A crate that *is* unpacked here and still",
        "declares no licence is the one row in this section worth chasing.",
        "",
        ("\n".join(unread) if unread else "_every licence here was read from a file_"),
        "",
        "## This tree",
        "",
        "The two packages below are this project's own code, and they declare their licence:",
        "**MIT**. The text is `LICENSE` at the root of the tree, and the name is in",
        '`license = "MIT"` in `backend/pyproject.toml` and in `app/src-tauri/Cargo.toml`',
        "(ADR-103, 2026-10-30). `scripts/package.ps1` stages `LICENSE` into the bundle beside",
        "the notices file this run writes, and the setup program shows it as a licence page —",
        "so anyone packaging a build ships under stated terms. What this section does *not*",
        "claim: that the licence was chosen by this script. It was chosen by the author; this",
        "file only reports it, and `backend/tests/test_licences.py` pins that the report and the",
        "manifests agree.",
        "",
        "\n".join(
            bucketed(py, "python", "first-party", show_licence=False)
            + bucketed(rs, "rust", "first-party", show_licence=False)
        ),
        "",
        "## Speech assets — the voices every bundle ships",
        "",
        "The engine is a Python distribution, so it is in the tables above: `piper-tts` is",
        "**GPL-3.0-or-later**, and `onnxruntime` and `numpy` ride with it. The **voices** are not",
        "distributions. They are two model files and their configs, fetched by an explicit command",
        "and staged into every bundle by `scripts/package.ps1` — since 2026-10-30 that is the",
        "default, and only a build that asked for `-NoPiper` leaves them out (ADR-101). ADR-007 made",
        "listing them voice by voice a standing requirement the day it named the GPL engine as a",
        "candidate. Every field below is read from `backend/maximus/voice/tts_piper.py`, which is",
        "the same table the fetcher verifies a download against and `voice_status()` checks on disk.",
        "",
        f"Fetched from `{voice_repo}` at commit `{voice_revision}` — a commit rather than a",
        "branch, so that the bytes under a name cannot move without the name moving with them.",
        "",
        "\n".join(
            f"- **`{spec.name}`** — speaks **{spec.locale}**, {spec.size} of weights, "
            f"`sha256 {spec.sha256}`, config `sha256 {spec.config_sha256}`; "
            f"corpus: **{spec.dataset_license}**"
            for spec in voices
        ),
        "",
        "The corpus licence is what the *recordings* the voice was trained on are under, which is a",
        "different question from the licence of the weights file and is not a finding about whether",
        "this project may ship the voice. The project's own licence is still undecided (SECURITY.md",
        "§8), `piper-tts` is copyleft in a way that interacts with that undecided thing, and the",
        "Blizzard-2013 challenge licence is not a free-for-use licence. Recorded here so whoever",
        "decides has the two corpora and the four hashes in one place.",
        "",
        "## ffmpeg — the copy every bundle ships for its own microphone",
        "",
        "Not a distribution, so no table above reaches it. `scripts\\fetch-ffmpeg.ps1` downloads one",
        "pinned archive, and `scripts\\package.ps1` copies the result into `tools\\ffmpeg` on every",
        "build — since 2026-11-03 that is the default, and only a build that asked for `-NoFfmpeg`",
        "leaves it out (ADR-142). It is the copy the microphone is opened through: `find_ffmpeg`",
        "prefers it over anything on `PATH`, which is what lets a bundle reach a machine with no",
        "ffmpeg installed and still hear — the risk ADR-084 carried for a year.",
        "",
        *ffmpeg_lines,
        "## Corresync — the server archive every bundle ships (ADR-159)",
        "",
        "Not a distribution either, and not a folder of binaries: the whole server travels as one",
        "pinned `.mcpb` archive. On a first start — and only when the servers file does not exist",
        "yet — the application hashes the archive against the digest pinned in",
        "`maximus\\mcp\\bundles.py::SHIPPED_BUNDLES`, unpacks it through its own verified bundle",
        "installer into the user's data directory, and seeds a `corresync` row **switched on** "
        "(ADR-198) — no mail account is configured by the archive, so until the person adds one "
        "the server has nothing of anyone's to read.",
        "The per-tool classification that ships with it lives in `maximus\\mcp\\registry.py` and is",
        "the person at the build machine's hand-recorded verdicts, not this build's reading.",
        "",
        *corresync_lines,
        "## The recogniser's weights, and what is not known about them",
        "",
        "The engine is distributions — `faster-whisper`, `ctranslate2`, `onnxruntime`, `PyAV` — so",
        "it is in the tables above. The **weights** are not: a CTranslate2 conversion, fetched by an",
        "explicit command (`scripts\\fetch-asr-model.py`) and staged beside the sidecar executable on",
        "every build — since 2026-11-03 the default, and only a build that asked for `-NoWhisper`",
        "leaves it out.",
        "",
        *weights_lines,
        "## The embedder's weights — what a bundle carries so it can embed at all (ADR-164)",
        "",
        "The *library* is distributions. The `[rag]` extra pulls `fastembed`, `huggingface_hub`,",
        "`mmh3`, `py_rust_stemmers`, `PIL`, `tqdm`, `loguru` and `flatbuffers` into the sidecar",
        "bundle, `onnxruntime` and `numpy` come along behind them, and `pypdf` rides in the base",
        "set because the PDF extractor imports it directly — so all of those are in the table",
        "above, with the licences read from their own metadata. The **weights** are not a",
        "distribution: one quantized ONNX graph and four small JSON files, fetched by an explicit",
        "command (`scripts\\fetch-embedder-model.py`) into `<data>\\models\\rag`, then",
        "trimmed-copied beside the sidecar executable by `scripts\\package.ps1` — on every build",
        "unless the build asked for `-NoRag`, the same shape as `-NoWhisper` and `-NoPiper`. A",
        "*packaging* run never dials the network for them: `package.ps1` copies, and refuses a",
        "build machine that never ran the fetch command. What is left open on purpose is the",
        "product's own door — `maximus/rag/embedder.py` hands fastembed the writable",
        "data-directory cache when neither slot holds a graph, which is how a `-NoRag` install can",
        "still get weights, at the cost of a download over the person's connection rather than a",
        "copy from the bundle.",
        "",
        *rag_weights_lines,
        "## Not covered by this file, on purpose",
        "",
        "- **Strata.** Not bundled, not shipped, not a dependency. Maximus connects to a server the",
        "  user started (ADR-010), so its licence belongs to that installation.",
        "- **The user's MCP servers.** Reused from the user's own configuration, never installed",
        "  by Maximus (ADR-022). Their licences belong to that installation, not to this bundle.",
        "  The browser tooling in the table above is a different thing: Maximus ships its own",
        "  pinned copy (ADR-035) rather than running the floating `@latest` entry in the user's",
        "  own file. So is the desktop and search server behind the two shipped rows (ADR-095):",
        "  those are pinned, installed and bundled, and they are in the table above rather than",
        "  here — which is the distinction this bullet used to blur.",
        "- **A browser binary, in a `-BrowserCache` build.** The Playwright browser cache holds no",
        "  licence file next to a chromium build, so this script cannot read one and the notices",
        "  file says that in words. Chromium's licence is a BSD-style text plus a list of bundled",
        "  components, and obtaining it is a step for whoever ships such a bundle — which is one",
        "  reason the staged browser is a separate, opt-in switch.",
        "- **The machine's own speech assets.** The System.Speech recognisers and voices — what",
        "  `tts_engine = \"system\"` still speaks, and what the voice probes and the ASR bench",
        "  used as a stimulus that costs nothing — belong to Windows, not to",
        "  this bundle. What *is* ours to name is in the section above: the Piper engine, and the",
        "  two voices every build stages unless it asked for `-NoPiper`.",
        "- **WebView2.** A Microsoft runtime already on this machine, not something we distribute.",
        "- **The operating system's own components** (PowerShell, and the Visual Studio build tools",
        "  used to compile the shell). Build tools are not shipped. ffmpeg used to belong in this",
        "  bullet — what the microphone opened through was whatever the machine happened to have —",
        "  and since 2026-11-03 it does not: the bundle ships its own copy, and the section above",
        "  names which build and under what licence.",
        "- **NSIS, the installer compiler.** `scripts\\make-installer.ps1` fetches NSIS 3.10 — pinned,",
        "  unpacked only if its SHA-256 matches the value in that script — into `dist\\.tools\\`, never",
        "  installed, and none of it travels inside the *installed program*. It does sit inside the",
        "  **setup exe**, which is a distribution medium rather than the bundle this file covers, so",
        "  it is named here rather than in the tables below. NSIS is zlib/libpng-licensed, **except",
        "  its LZMA compression module, which is the Common Public License version 1.0** — and the",
        "  release installer is built with lzma compression, so that module is in the setup exe. The",
        "  compiler's own `COPYING` sits beside it in `dist\\.tools\\nsis-3.10\\`.",
        "",
        "## Python — `backend/.venv`",
        "",
        table(py),
        "## Python — the tool servers staged into `tools/mcp/python`",
        "",
        (
            f"The {len(mcp_py)} distributions below travel as files inside `tools\\mcp\\python`: a"
            " standalone CPython that `scripts\\fetch-mcp-env.ps1` builds from"
            " `backend\\requirements-mcp.txt` and `package.ps1 -McpTools` copies into the bundle"
            " (ADR-095). They are Maximus's own pinned copy, not the user's MCP configuration, so"
            " their licences belong to this bundle and their texts have to travel in it — which is"
            " what `--notices` writes beside the executable."
            if mcp_py
            else "_Nothing here: `dist\\.tools\\mcp\\python` is absent on this machine, so this run"
            " staged no tool servers. A bundle that carries them is reported from the machine that"
            " staged them._"
        ),
        "",
        table(mcp_py),
        "## Node — `app/node_modules` (the UI)",
        "",
        "The UI is compiled into the shell binary; its dependencies do not travel as a directory.",
        "",
        table(js),
        "## Node — `node_modules` (the tooling staged into `tools/`)",
        "",
        f"All {len(tools)} travel as files inside `tools/`, so their licence texts travel with them —",
        "`license-report.py --notices` writes them into the notices file the bundle carries. The skill",
        "fetcher and its closure are staged by every build; the Playwright packages only by a `-Browser`",
        "one. The number above is counted from the manifests, not typed into this script.",
        "",
        table(tools),
        "## Rust — `app/src-tauri/Cargo.lock`",
        "",
        table(rs),
    ]
    OUT.write_text("\n".join(parts), encoding="utf-8")
    print(f"wrote {OUT}")
    print(f"  read: {len(py)} python, {len(node)} node, {len(rs)} rust")
    print(
        "  buckets: "
        f"{tally.get('permissive', 0)} permissive, {tally.get('review', 0)} to review, "
        f"{tally.get('unread', 0)} unread, {tally.get('first-party', 0)} first-party"
    )
    # The console carries the list a person has to act on, and nothing else. Printing the unread
    # rows here would be hundreds of lines about crates this build does not even compile.
    for line in review:
        print(f"    {line.lstrip('- ')}")
    if not review:
        print("    nothing outside the permissive set")

    if at != -1:
        # Resolved against the repository root and then normalised, so `--notices ../dist/x.md`
        # means the repository's `dist/`, not a directory outside it. The first version of this
        # line wrote the file one level above the project.
        notices_path = Path(sys.argv[at + 1])
        if not notices_path.is_absolute():
            notices_path = (ROOT / notices_path).resolve()
        py_n, node_n, rs_n, mcp_n = write_notices(notices_path)
        print(
            f"wrote {notices_path}: {py_n} Python distributions in the sidecar, "
            f"{mcp_n} in the tool servers, "
            f"{node_n} npm packages in tools/, {rs_n} crates compiled into the shell"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
