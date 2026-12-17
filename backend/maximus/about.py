"""What this build can say about itself: its version, its date, and what it is built from.

The About panel asks for one thing the rest of the application never had to answer — *what am I
running, and when was it made* — and the honest answer turns out to be different for every way the
program can be started. Three routes, and the file says which one it took:

* **A stamped bundle.** ``scripts/package.ps1`` writes ``build-info.json`` at the bundle root
  with the commit and the date the build was made. That is the only route that can name a
  *release* date, because it is the only one taken at build time — and the only one a person
  running the portable folder can reach, since a bundle carries no git history to ask.
* **A git checkout.** A development run can read its own history: the commit it is on, its date, how
  many commits the tree holds, and whether the working tree is dirty. Dirty matters — a window
  showing "253bb07" while holding uncommitted changes is describing a build that does not exist.
* **Neither.** A bundle that was staged without the stamp, or a checkout with no git, says so, and
  says what it looked for. This is the route that decides whether the whole feature is trustworthy:
  a panel that prints the file's modification time as "built on" would be reporting the moment
  someone copied the folder, which is a date about the copy and not about the software.

The licence list comes from the report ``scripts/license-report.py`` generates, read from its
machine-readable block rather than parsed out of the prose. It is *not* re-derived at window open:
the walk covers 400-plus crates and a venv, a packaged build has no venv to walk, and the numbers a
person should see are the ones taken when the build was made, not the ones this machine happens to
have today.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
import tomllib
from datetime import datetime
from pathlib import Path
from typing import Any

from . import __version__

log = logging.getLogger("maximus.about")

#: The stamp a packaged build carries, named by ``scripts/package.ps1`` and read here.
BUILD_INFO = "build-info.json"
#: The licence report, in the two places it can be: the repository's, and the bundle's notices file.
REPO_REPORT = "LICENSES.md"
BUNDLE_REPORT = "THIRD-PARTY-NOTICES.md"
#: Override for tests and for an installation that keeps its report somewhere else.
REPORT_ENV = "MAXIMUS_LICENCE_REPORT"

#: The manifests whose version a reader may want to compare. A bundle has none of them, which is a
#: fact about the package rather than an error, and the panel says which ones it could not read.
MANIFESTS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("backend", ("backend", "pyproject.toml")),
    ("window (npm)", ("app", "package.json")),
    ("window (tauri)", ("app", "src-tauri", "tauri.conf.json")),
    ("shell (cargo)", ("app", "src-tauri", "Cargo.toml")),
)

#: Who made this, in the three kinds the ask named. This is the one part of the panel that is
#: authored rather than measured, and it is here rather than in the component so that the help page
#: and the window can be checked against one sentence instead of two.
CREDITS: tuple[tuple[str, str, str], ...] = (
    (
        "people",
        "trx75",
        "set out what Maximus should be, decided what it is allowed to do, and is the person who "
        "answers for it.",
    ),
    (
        "agents",
        "the AI agents that wrote, reviewed and tested most of this code",
        "Claude Code sessions driven by trx75, and the models that ran inside them. Every decision "
        "in docs/DECISIONS.md was argued with an agent and taken by the person.",
    ),
    (
        "models",
        "the open-source models this application runs on",
        "Maximus ships no model of its own. The answer comes from whatever the machine is pointed "
        "at — Ollama, an OpenAI-compatible server, Anthropic, or Strata — and the speech-to-text "
        "from Whisper when the weights are installed. Each carries its own licence, and the report "
        "below lists what this build was assembled with.",
    ),
)


def roots() -> tuple[Path, ...]:
    """Where this build could be living, in the order they are trusted.

    Two directories for a packaged build, and the reason is the bundle's own layout
    (``scripts/package.ps1``, section 4): the sidecar is
    ``<bundle>\\maximus-backend\\maximus-backend.exe``, so the executable's own folder holds the
    help and the models, while the stamp and the notices file are staged one level up, at the bundle
    root. ``_MEIPASS`` is how
    :func:`maximus.browser.discovery._bundle_roots` reaches that level and stays correct when the
    sidecar stops being a onedir; falling back to the executable's parent keeps this working in a
    process that was frozen some other way.

    A development run gets exactly one root — the repository, found by walking up from this file. A
    packaged build never falls back to a source tree that happens to be on the machine. That rule is
    ``helppages.help_roots()``'s, and it is here for the same reason: a bundle's About panel must
    describe the bundle.
    """
    if getattr(sys, "frozen", False):
        exe = Path(sys.executable).resolve().parent
        meipass = getattr(sys, "_MEIPASS", None)
        anchor = Path(meipass) if meipass else exe
        return (exe, anchor.parent.parent)
    # This file is <root>/backend/maximus/about.py, so the repository root is three levels up.
    return (Path(__file__).resolve().parent.parent.parent,)


def _version_of(path: Path) -> str:
    """The version one manifest declares, or ``""`` when it does not declare one readably.

    Two tables in the one ``.toml`` branch, and both are needed: ``pyproject.toml`` declares its
    version under ``[project]`` (PEP 621) and ``Cargo.toml`` under ``[package]``. Reading only the
    first was measured on this checkout — the shell's own manifest carries ``version = "0.1.0"`` on
    its third line and the panel reported "no version this build could read", which is a wrong
    answer about a file it had just opened.
    """
    try:
        if path.suffix == ".toml":
            data: Any = tomllib.loads(path.read_text(encoding="utf-8"))
            for table in ("project", "package"):
                section = data.get(table)
                if not isinstance(section, dict):
                    continue
                declared = str(section.get("version", ""))
                if declared:
                    return declared
            return ""
        data = json.loads(path.read_text(encoding="utf-8"))
        return str(data.get("version", ""))
    except (OSError, ValueError, tomllib.TOMLDecodeError):
        return ""


def _find(where: tuple[Path, ...], *parts: str) -> Path | None:
    """The first of ``where`` that holds ``*parts``, or ``None``.

    Searching every root rather than the first one is what lets a packaged build find a file staged
    at the bundle root while a development run finds the same name in the repository — one list of
    names, and no branch on ``frozen``.
    """
    for root in where:
        candidate = root.joinpath(*parts)
        if candidate.is_file():
            return candidate
    return None


def manifests(where: tuple[Path, ...]) -> tuple[dict[str, str], ...]:
    """Each manifest this build can read, and the version it declares.

    Four files can disagree, and the panel prints all four rather than picking one: the day
    they do, a single number on the screen would be a guess about which half was rebuilt. A
    packaged build reads none of them, and says "not in this build" per row rather than
    showing an empty table — the bundle is not a checkout, and a blank panel would read as a
    failure to look.
    """
    lines: list[dict[str, str]] = []
    for name, parts in MANIFESTS:
        path = _find(where, *parts)
        if path is None:
            lines.append(
                {
                    "name": name,
                    "path": str(where[0].joinpath(*parts)),
                    "version": "",
                    "problem": "not in this build",
                }
            )
            continue
        declared = _version_of(path)
        lines.append(
            {
                "name": name,
                "path": str(path),
                "version": declared,
                "problem": "" if declared else "no version this build could read",
            }
        )
    return tuple(lines)


def _build_info(where: tuple[Path, ...]) -> dict[str, Any] | None:
    found = _find(where, BUILD_INFO)
    if found is None:
        return None
    candidate = found
    try:
        data = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        log.warning("about: %s is unreadable: %s", candidate, exc)
        return None
    return data if isinstance(data, dict) else None


def _git(root: Path) -> dict[str, Any] | None:
    """The checkout's own history, read read-only. ``None`` when there is no git or no repository.

    Bounded and never raised through: a window that cannot ask git still shows its version, and the
    reason it has no commit is a sentence in the panel rather than a stack trace in the log.
    """
    def ask(*arguments: str) -> str | None:
        """One fixed git command in one fixed directory, or ``None`` if it did not answer.

        The command line is a literal here and nothing reaches it from the client, which is
        the whole reason no shell is involved: ``subprocess`` gets a list, ``cwd`` is this
        build's own root, and the timeout is what keeps a hung credential helper from
        hanging the About panel.
        """
        try:
            answer = subprocess.run(
                ["git", *arguments],
                cwd=root,
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        return answer.stdout.strip() if answer.returncode == 0 else None

    head = ask("log", "-1", "--format=%h|%aI")
    if head is None or "|" not in head:
        return None
    commit, _, commit_date = head.partition("|")
    counted = ask("rev-list", "--count", "HEAD")
    changed = ask("status", "--porcelain")
    return {
        "commit": commit,
        "commit_date": commit_date,
        # 0 means "could not count", which the panel prints as no count at all rather than as
        # a tree with no history — the second would be a claim about the repository, and this
        # is a failure to ask it.
        "commits": int(counted) if counted is not None and counted.isdigit() else 0,
        "dirty": bool(changed) if changed is not None else False,
    }


def source(where: tuple[Path, ...]) -> dict[str, Any]:
    """Where this build came from, by the first route that can say.

    The order is not a preference: a stamp is a statement made at build time, and a git read is a
    statement about the files on this machine right now. A development run has no stamp, so it takes
    the second; a bundle staged without one has neither, and says which files it looked at.

    Git is asked only of a source checkout. A bundle sitting inside some folder that happens
    to be a repository would otherwise report *that* repository's newest commit as its own
    origin — a date about where someone unzipped it, presented as the date the software was
    made, which is exactly the mistake this file exists to avoid.
    """
    stamped = _build_info(where)
    if stamped is not None:
        return {
            "origin": "build-info",
            "commit": str(stamped.get("commit", "")),
            "commit_date": str(stamped.get("commit_date", "")),
            "built_at": str(stamped.get("built_at", "")),
            "commits": int(stamped.get("commits", 0) or 0),
            "dirty": bool(stamped.get("dirty", False)),
            "reason": f"stamped by {BUILD_INFO} beside the executable",
        }
    if not getattr(sys, "frozen", False):
        found = _git(where[0])
        if found is not None:
            found["origin"] = "git"
            found["built_at"] = ""
            found["reason"] = (
                "this is a source checkout, so the date is the newest commit's, not a build date"
            )
            return found
    return {
        "origin": "none",
        "commit": "",
        "commit_date": "",
        "built_at": "",
        "commits": 0,
        "dirty": False,
        "reason": (
            f"no {BUILD_INFO} beside the executable"
            + (
                " (a packaged build reads no git history)"
                if getattr(sys, "frozen", False)
                else f" and no git history in {where[0]}"
            )
            + " — this build cannot name the moment it was made"
        ),
    }


def report_path() -> Path | None:
    """The licence report this build carries, or ``None`` when it carries neither."""
    configured = os.environ.get(REPORT_ENV, "").strip()
    if configured:
        path = Path(configured)
        return path if path.is_file() else None
    for root in roots():
        for name in (BUNDLE_REPORT, REPO_REPORT):
            candidate = root / name
            if candidate.is_file():
                return candidate
    # A frozen build's report sits beside the executable; a development run's sits at the repository
    # root, which `roots()` already is. Nothing else is guessed at.
    return None


def licences() -> dict[str, Any]:
    """The licence summary, read from the machine block of the report this build carries.

    Three answers, and the panel paints all three differently: a block it could read, a report
    with no block (an older generator, or a hand-edited file), and no report at all. The second
    is the one worth distinguishing — it means the file is there and stale, and regenerating it
    is the fix.
    """

    def refused(where: Path | None, why: str) -> dict[str, Any]:
        return {
            "path": str(where) if where is not None else "",
            "generated_at": "",
            "counts": {},
            "review": (),
            "unread_reasons": {},
            "problem": why,
        }

    path = report_path()
    if path is None:
        return refused(None, f"this build carries no {BUNDLE_REPORT} or {REPO_REPORT}")
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        return refused(path, f"unreadable: {exc}")
    fenced = text.split("```json\n")
    if len(fenced) < 2:
        return refused(
            path,
            "the report has no machine-readable block — regenerate it with "
            "scripts/license-report.py",
        )
    try:
        data = json.loads(fenced[1].split("\n```")[0])
    except ValueError as exc:
        return refused(path, f"the report's machine block is not valid JSON: {exc}")
    review = data.get("review", [])
    return {
        "path": str(path),
        "generated_at": str(data.get("generated_at", "")),
        "counts": {str(k): int(v) for k, v in (data.get("counts") or {}).items()},
        "unread_reasons": {
            str(k): int(v) for k, v in (data.get("unread_reasons") or {}).items()
        },
        "review": tuple(
            {
                "name": str(entry.get("name", "")),
                "version": str(entry.get("version", "")),
                "kind": str(entry.get("kind", "")),
                "licence": str(entry.get("licence", "")),
                "note": str(entry.get("note", "")),
            }
            for entry in review
            if isinstance(entry, dict)
        ),
        "problem": "",
    }


def describe(started_at: datetime) -> dict[str, Any]:
    """Everything the About panel paints, in one dict that matches ``events.AboutState``.

    Reads the filesystem and, on a checkout, asks git three bounded questions. It is called off the
    event loop (``anyio.to_thread`` in the socket handler) rather than made async: nothing here is
    concurrent, and a cold page cache on a spinning disk is not something an ``await`` fixes.
    """
    where = roots()
    return {
        "version": __version__,
        "started_at": started_at.astimezone().isoformat(timespec="seconds"),
        "manifests": manifests(where),
        "source": source(where),
        "licences": licences(),
        "credits": tuple(
            {"group": group, "who": who, "what": what} for group, who, what in CREDITS
        ),
    }
