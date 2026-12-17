"""Fetching a skill from somebody else's repository — and what that actually costs.

The panel asks for a keyword, lists what an index answered, and offers an install button. Behind
that button is a third-party program (`skills`, the CLI from vercel-labs/skills) that clones a
repository and writes its files out. This module is the part that deals with that program honestly:
it resolves the copy this app shipped rather than downloading one at runtime, it runs it without a
shell and with a deadline, it reads what it wrote with its own parser, and it refuses in plain
sentences when any of that does not work out.

**Everything measured below was measured on 2026-10-25** on this machine (node v24.14.0, git on
PATH, `skills@1.7.4`), and the code is written to the measurements rather than to the package's
documentation:

* `find <query>` prints results to stdout with ANSI colour codes even when piped, and `NO_COLOR`
  is not honoured — so the escapes are stripped before parsing. Its exit code is **unusable**: with
  telemetry disabled the process aborts at teardown (`Assertion failed: !(handle->flags &
  UV_HANDLE_CLOSING), src\\win\\async.c:76`, exit ``3221226505``) *after* writing a complete and
  correct list. Telemetry is left disabled — this build does not beacon to `skills.sh` about what
  someone
  searched for — so the exit code is ignored and the stdout is what is read.
* `add <source> --skill <name> --copy -a universal -y --json` answers with a JSON array on stdout
  and exits 0, and re-running it in the same directory is idempotent: the same ``hash`` comes back.
  That is the whole update mechanism — re-fetch, compare the hash.
* A skill name that is not in the repository answers fast: exit 1,
  ``[{"status":"skipped","reason":"No matching skill found in source"}]``.
* A **repository that does not exist never answers at all.** Measured twice, with telemetry on and
  off, with ``GIT_TERMINAL_PROMPT=0`` and ``stdin=DEVNULL``: no stdout, no stderr, still running
  after 90 s. So the fetch has a deadline, and the deadline is what the person hears about.
* Without git on PATH the clone fails (``spawn git ENOENT``), so git is checked before anything is
  spawned and its absence is a sentence, not a stack trace.

The child runs on the curated environment the MCP client uses (``get_default_environment()``) plus
``DISABLE_TELEMETRY=1`` and ``GIT_TERMINAL_PROMPT=0`` — never this process's own environment, for
the reason ADR-052 gives: whatever the assistant happens to hold in its environment has no business
being handed to a program that clones the internet.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from mcp.client.stdio import get_default_environment

from ..config import AppConfig, SkillsConfig
from ..events import SKILL_NAME_MAX, SKILL_SUMMARY_MAX, SkillSearchResult
from ..process_guard import kill_process_tree

log = logging.getLogger("maximus.skills")

#: The package this feature runs, and the version the bundle is built against. The pin is enforced
#: where pins are enforced in this app — ``app/package.json`` declares it exactly and
#: ``scripts/package.ps1`` aborts if the staged copy disagrees (ADR-022). It is repeated here only
#: so the startup log and the panel can say which version they are talking about.
PACKAGE = "skills"
PINNED_VERSION = "1.7.4"

#: Where the package's entry point sits inside a ``node_modules`` directory.
_ENTRY_PARTS = ("bin", "cli.mjs")

#: The agent the CLI is told to install for. ``universal`` is the one that writes a plain
#: ``.agents/skills/<name>/`` directory rather than an agent-specific one, which is the shape this
#: app reads back. It is passed explicitly rather than left to the CLI's own agent detection, which
#: probes the environment for a running coding agent and would make the output directory depend on
#: what else happens to be open.
AGENT = "universal"

#: The file the CLI's own format puts the instructions in. Everything else in the directory is
#: counted and reported, never read.
SKILL_FILE = "SKILL.md"

#: How many results the index will name. The CLI asks for 20; anything at that length is reported
#: as truncated rather than as "this is everything there is".
MAX_RESULTS = 20

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
#: ``microsoft/azure-skills@azure-prepare 567K installs`` — the measured spelling, after the
#: escapes go. The count is suffixed and rounded by the index itself (``513.3K``), which is why the
#: suffix is part of the pattern rather than something the parser hopes to never see.
_RESULT = re.compile(
    r"^(?P<source>[^\s@]+)@(?P<name>[^\s@]+)"
    r"\s+(?P<installs>[0-9.]+[KkMm]?) installs$"
)
_PAGE = re.compile(r"^└\s+(?P<url>https?://\S+)")
_NO_MATCH = re.compile(r"No skills found for\b")
#: A frontmatter value that is not a value but an instruction about the lines below it: the block
#: scalar indicator, with its optional chomping and indentation markers.
_BLOCK = re.compile(r"^[|>][-+]?\d*$")
#: A reference handed to the fetcher as one command-line argument. It may not start with a dash —
#: that is how an option is smuggled into a program this build spawns — and it may not contain
#: whitespace or a control character, which no repository or skill name has any reason to hold.
_REF = re.compile(r"^[A-Za-z0-9@._~+:/][A-Za-z0-9@._~+:/-]*$")


class DownloadError(ValueError):
    """A search or a fetch that changed nothing, in a sentence the person can act on."""

    def __init__(self, message: str, fields: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.message = message
        self.fields = fields


@dataclass(frozen=True)
class SkillCli:
    """The fetcher this machine will run, and where it came from."""

    node: str
    entry: str
    #: ``configured`` / ``bundled`` / ``repo`` — the same three labels the browser runtime uses, so
    #: a person can tell whether this is the copy the installer shipped or the checkout's own.
    source: str
    version: str

    def describe(self) -> str:
        return f"{PACKAGE}@{self.version or '?'} ({self.source}) at {self.entry}"


@dataclass(frozen=True)
class Fetched:
    """One skill, as it arrived from somebody else's repository.

    ``prompt`` is the body of the upstream ``SKILL.md`` — the instructions themselves, which is the
    only part of the download this build puts in front of a model. ``extra_files`` is everything
    else that came with it, counted rather than read: a skill that ships three scripts is a skill
    whose instructions mention three scripts, and this build has no business running them.
    """

    upstream: str
    name: str
    summary: str
    prompt: str
    hash: str
    extra_files: int
    #: A sentence about the fetch itself when the fields alone would not say it — a display name
    #: that had to be shortened, a skill that arrived with files this build will not open.
    note: str = ""


# ----------------------------------------------------------------------- finding the fetcher


def _install_roots() -> tuple[Path, ...]:
    """Directories that could hold a copy of the fetcher.

    The same walk ``browser/discovery.py`` makes, for the same reason: a packaged build is a
    PyInstaller onedir two levels below the bundle root, where ``scripts/package.ps1`` staged
    ``tools/node_modules``; a development checkout is found by walking up from this file. Written
    out again here rather than imported from the browser package, because a skills feature that
    breaks when the browser subsystem moves is not a feature I can explain to whoever reads this.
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


def _entry_candidates(configured: str) -> tuple[tuple[Path, str], ...]:
    found: list[tuple[Path, str]] = []
    if configured:
        found.append((Path(configured), "configured"))
    for root in _install_roots():
        found.append((root.joinpath("tools", "node_modules", PACKAGE, *_ENTRY_PARTS), "bundled"))
        found.append((root.joinpath("node_modules", PACKAGE, *_ENTRY_PARTS), "repo"))
    return tuple(found)


def _package_version(entry: Path) -> str:
    """The version the installed copy declares about itself."""
    manifest = entry.parents[1] / "package.json"
    try:
        data: dict[str, Any] = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    version = data.get("version")
    return str(version) if version else ""


def find_cli(config: AppConfig) -> tuple[SkillCli | None, str]:
    """The fetcher on this machine, and a sentence about why there is not one. Never a guess.

    Nothing here installs anything. A portable bundle carries its own copy of the package and its
    own ``node.exe`` (ADR-037), a development checkout has the one ``app/package.json`` declares,
    and a machine with neither gets a refusal that names both places it looked — which is the same
    shape as the browser runtime's refusal, and for the same reason: a feature that quietly reached
    for ``npx`` would be a feature that downloads and runs a version nobody pinned (ADR-022).
    """
    entry: Path | None = None
    source = ""
    for candidate, label in _entry_candidates(config.skills.cli_path):
        if candidate.is_file():
            entry, source = candidate, label
            break
    if entry is None:
        looked = ", ".join(str(path) for path, _ in _entry_candidates(config.skills.cli_path))
        return None, (
            f"no skill fetcher on this machine — looked for {PACKAGE}/{'/'.join(_ENTRY_PARTS)} at: "
            f"{looked}. Set [skills].cli_path, or run scripts\\package.ps1 to bundle one"
        )

    node = config.skills.node_path
    if node and not Path(node).is_file():
        return None, f"[skills].node_path names {node!r}, which is not a file on this machine"
    if not node:
        sibling = entry.parents[3] / "node.exe" if source == "bundled" else None
        node = str(sibling) if sibling is not None and sibling.is_file() else ""
        if not node:
            node = shutil.which("node") or ""
    if not node:
        return None, (
            f"found {PACKAGE} at {entry}, but no node runtime — install Node.js, or set "
            "[skills].node_path to a node.exe"
        )
    return SkillCli(node=node, entry=str(entry), source=source, version=_package_version(entry)), ""


# ---------------------------------------------------------------------------- the child process


def _child_env() -> dict[str, str]:
    """The environment the fetcher runs with.

    The MCP client's curated base (ADR-052) — twelve names on Windows, PATH and USERPROFILE among
    them, which is everything node and git need and nothing else — plus two additions.
    ``DISABLE_TELEMETRY`` because the package beacons to ``skills.sh`` otherwise, and this build
    does not report what someone searched for. ``GIT_TERMINAL_PROMPT=0`` because the fetch clones a
    repository over https, and a git that decides to ask for credentials has no terminal here to
    ask on.
    """
    env = get_default_environment()
    env["DISABLE_TELEMETRY"] = "1"
    env["GIT_TERMINAL_PROMPT"] = "0"
    return env


def _clean_line(text: str, limit: int = 400) -> str:
    """One line of a program's own output, safe to put in a sentence.

    ANSI stripped, collapsed to a single line, cut at a bound: the fetcher's diagnostics are
    multi-hundred-line colour output, and a refusal that pastes all of it is a refusal nobody reads.
    """
    flat = " ".join(_ANSI.sub("", text).split())
    return flat[:limit] + ("…" if len(flat) > limit else "")


def _clean_ref(value: str, field: str) -> str:
    ref = value.strip()
    if not ref:
        raise DownloadError(f"a {field} is needed to fetch a skill", (field,))
    if not _REF.match(ref):
        raise DownloadError(
            f"the {field} {ref!r} is not something this build will hand to the fetcher — it has to "
            "start with a letter or digit and hold no spaces or control characters",
            (field,),
        )
    if any(segment == ".." for segment in ref.split("/")):
        # The class above lets a dot through, so ``..`` is a legal match — and a reference is one
        # argument to a program that resolves it against a directory this build hands it. A name
        # holding ``..`` is not a repository; it is a walk out of the one the person named, into
        # whichever one sits beside it, and the copy that lands in staging is then not the one
        # whose name went into the record.
        raise DownloadError(
            f"the {field} {ref!r} walks out of the directory it was given — it holds '..'",
            (field,),
        )
    return ref


def _installs(text: str) -> int:
    """``567K`` → 567000. The index publishes a rounded, suffixed count; it is carried as a number
    so the panel can sort on it, and it stays what it is: the index's own rounding, not a count this
    machine took."""
    suffix = text[-1:].upper()
    number = text[:-1] if suffix in ("K", "M") else text
    try:
        value = float(number)
    except ValueError:
        return 0
    # Rounded rather than truncated: ``513.3 * 1000`` is 513299.999… in binary floating point, and a
    # count that arrives one short of the number the index printed is a count this build invented.
    return round(value * (1_000_000 if suffix == "M" else 1_000 if suffix == "K" else 1))


def parse_find(stdout: str) -> tuple[tuple[SkillSearchResult, ...], bool]:
    """The list ``find`` printed, and whether it said there was nothing.

    Returns ``(results, said_nothing)``. The second flag matters because an empty list has two
    completely different meanings — the index found nothing, and the index never got as far as
    answering — and the panel has to be able to tell them apart.
    """
    results: list[SkillSearchResult] = []
    pending: SkillSearchResult | None = None
    said_nothing = False
    for raw in _ANSI.sub("", stdout).splitlines():
        line = raw.strip()
        if not line:
            continue
        if _NO_MATCH.search(line):
            said_nothing = True
            continue
        match = _RESULT.match(line)
        if match:
            pending = SkillSearchResult(
                name=match["name"],
                source=match["source"],
                installs=_installs(match["installs"]),
            )
            results.append(pending)
            continue
        page = _PAGE.match(line)
        if page and pending is not None:
            results[-1] = pending.model_copy(update={"page": page["url"]})
            pending = None
    return tuple(results[:MAX_RESULTS]), said_nothing


# ------------------------------------------------------------------- reading what came back


def read_skill_md(text: str) -> tuple[dict[str, str], str]:
    """The frontmatter and the body of a ``SKILL.md``, with no YAML library.

    The package's format is a YAML block between two ``---`` lines and then the instructions. This
    build ships no YAML parser (``pyproject.toml`` has pydantic, httpx, fastapi, mcp and
    jsonschema — nothing else), and pulling one in to read two keys would be a new dependency for
    one file. So the reader is deliberately a strict subset: ``key: value`` pairs, a value continued
    on an indented line folded onto it, and everything after the closing fence is the body. A file
    with no opening fence is not a skill file at all, and says so.

    Unknown keys are ignored rather than refused. Real published skills carry ``license``,
    ``allowed-tools`` and ``metadata``; refusing a skill because it declared its licence would be
    this build making the catalogue wrong about itself.

    The one YAML feature beyond ``key: value`` that gets handled is the block scalar, because the
    published skills measured on 2026-10-25 write their descriptions that way — ``description: >``
    with the text indented underneath. ``>`` folds its lines onto one, ``|`` keeps them; a blank
    line inside one is dropped, which is the first place this subset stops being YAML.
    """
    # A byte-order mark is not whitespace, so a file saved as UTF-8 with a mark reaches the fence
    # check with an invisible character in front of its first ``-`` and is refused as a file that
    # "does not open with a frontmatter fence". Dropped here rather than at each reader, because
    # the same text also arrives from a subprocess's stdout, where no encoding choice was made.
    text = text.removeprefix("\ufeff")
    lines = text.replace("\r\n", "\n").split("\n")
    if not lines or lines[0].strip() != "---":
        raise DownloadError("the downloaded skill file does not open with a frontmatter fence")
    fields: dict[str, str] = {}
    last_key = ""
    literal_block = False
    body_from = -1
    for index, line in enumerate(lines[1:], start=1):
        if line.strip() == "---":
            body_from = index + 1
            break
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if line[:1] in (" ", "\t"):
            if last_key:
                joiner = "\n" if literal_block else " "
                fields[last_key] = f"{fields[last_key]}{joiner}{line.strip()}".strip()
            continue
        key, sep, value = line.partition(":")
        if not sep:
            continue
        last_key = key.strip()
        value = value.strip()
        block = _BLOCK.match(value)
        literal_block = bool(block) and value.startswith("|")
        fields[last_key] = "" if block else value.strip("\"'")
    if body_from < 0:
        raise DownloadError("the downloaded skill file has no closing frontmatter fence")
    return fields, "\n".join(lines[body_from:]).strip()


def _fetched_from(staging: Path, upstream: str, record: dict[str, Any]) -> Fetched:
    """Turn what the fetcher wrote on disk into the record this app keeps.

    The path comes back from the fetcher's own JSON, and it is checked against the directory this
    build told it to write into before a single byte of it is read. A program that clones the
    internet and then reports where it put things is not a program whose report this build should
    trust blindly — the files it names have to be inside the box it was given.
    """
    raw_path = str(record.get("path") or "")
    if not raw_path:
        raise DownloadError("the fetcher reported success without saying where it wrote the skill")
    where = Path(raw_path)
    root = staging.resolve()
    if not where.is_absolute():
        where = root / where
    where = where.resolve()
    if root not in where.parents and where != root:
        raise DownloadError(
            f"the fetcher wrote {where} outside the directory it was given ({root}) — nothing was "
            "kept"
        )
    skill_file = where / SKILL_FILE
    if not skill_file.is_file():
        raise DownloadError(f"the fetched skill has no {SKILL_FILE} in {where}")
    try:
        text = skill_file.read_text(encoding="utf-8", errors="replace")
    except OSError as exc:
        raise DownloadError(f"could not read {skill_file}: {exc}") from exc

    fields, body = read_skill_md(text)
    if not body:
        raise DownloadError(
            f"the fetched skill {upstream!r} has no instructions after its frontmatter — the "
            "instructions are the skill"
        )
    # No length bound here (ADR-094). A long `SKILL.md` is a long instruction, not a malformed one:
    # it is stored, listed, and then either reaches a turn or is left out of the block whole and
    # counted, which is the store's decision against the live budget, made where the person can see
    # it and change it.
    extra = sum(1 for path in where.rglob("*") if path.is_file() and path != skill_file)
    note = ""
    display = (fields.get("name") or "").strip() or upstream
    if len(display) > SKILL_NAME_MAX:
        display = display[:SKILL_NAME_MAX].rstrip()
        note = (
            f"the name the skill gave itself is longer than {SKILL_NAME_MAX} characters, so it was "
            "shortened for the list"
        )
    if extra:
        note = " ".join(part for part in (note, _extra_note(extra)) if part)
    return Fetched(
        upstream=upstream,
        name=display,
        summary=(fields.get("description") or "").strip()[:SKILL_SUMMARY_MAX],
        prompt=body,
        hash=str(record.get("hash") or ""),
        extra_files=extra,
        note=note,
    )


def _extra_note(extra: int) -> str:
    return (
        f"it arrived with {extra} other file(s) besides its instructions; this build counted them "
        "and did not read or run them"
    )


# ------------------------------------------------------------------------------- the fetcher


class SkillFetcher:
    """The one object that talks to the fetcher program, on behalf of the panel."""

    def __init__(self, config: AppConfig) -> None:
        self._skills = config.skills
        self._sources = config.skill_sources_dir
        self.cli, self.problem = find_cli(config)
        #: Whether git is on PATH. Measured: without it the fetcher's clone dies with
        #: ``spawn git ENOENT``, which is a stack trace rather than a sentence, so the absence is
        #: noticed before anything is spawned and said in words instead.
        self.git = shutil.which("git") or ""

    @property
    def available(self) -> bool:
        return self.cli is not None

    def apply_config(self, skills: SkillsConfig) -> None:
        """Take a live settings patch. Only the two timeouts are live; which program runs was
        decided at launch, and ``settings.py`` refuses the keys that would change it."""
        self._skills = skills

    def describe(self) -> str:
        if self.cli is None:
            return self.problem
        return f"{self.cli.describe()}; git {'found' if self.git else 'not found'}"

    def staging_for(self, skill_id: str) -> Path:
        """The directory one skill's fetched copy lives in."""
        return self._sources / skill_id

    # ------------------------------------------------------------------------- search

    async def search(
        self, query: str, owner: str = ""
    ) -> tuple[tuple[SkillSearchResult, ...], str]:
        """Ask the index for a keyword, and say what came back — including nothing.

        The exit code is not consulted, and that is a measured decision rather than an oversight:
        with telemetry disabled the program aborts at process teardown on Windows after printing a
        complete list, so the code says "crashed" about a search that worked. What is read is the
        stdout, and what is reported when the stdout holds no list is the reason, not an empty
        panel.
        """
        cli = self._require_cli()
        words = " ".join(query.split())
        if not words:
            raise DownloadError("a search needs a word to search for", ("query",))
        if words.startswith("-"):
            raise DownloadError(
                f"a search for {words!r} would be read as an option to the fetcher, not as a "
                "search term",
                ("query",),
            )
        args = ["find", words]
        who = owner.strip()
        if who:
            args += ["--owner", _clean_ref(who, "owner")]

        cwd = self._scratch(".search")
        code, out, err = await self._run(
            cli, args, cwd=cwd, limit_s=self._skills.search_timeout_s
        )
        results, said_nothing = parse_find(out)
        log.info(
            "skills: search %r returned %d result(s) (exit %s, %d chars of stdout)",
            words,
            len(results),
            code,
            len(out),
        )
        note = ""
        if code is None:
            note = (
                f"the search did not answer within {self._skills.search_timeout_s:.0f} s — the "
                "index may be unreachable from this machine"
            )
        elif not results:
            if said_nothing:
                note = f"nothing on the index matched {words!r}"
            else:
                said = _clean_line(err)
                note = "the search answered with nothing this build could read" + (
                    f" — {said}" if said else ""
                )
        elif len(results) >= MAX_RESULTS:
            note = f"the index names at most {MAX_RESULTS} skills, so this is not the whole list"
        return results, note

    # -------------------------------------------------------------------------- install

    async def fetch(self, source: str, skill: str, staging: Path) -> Fetched:
        """Fetch one named skill into one directory, and read it back.

        ``--copy`` is not a nicety: the CLI's default is a symlink into a temporary clone, and on
        Windows a symlink needs privileges the app does not ask for. ``-a universal`` is what makes
        the output directory predictable (see :data:`AGENT`). ``-y`` is there because there is no
        terminal — and it is safe here only because the two arguments are validated above and the
        result is not activated: nothing this fetch does is a yes to running the skill.
        """
        cli = self._require_cli()
        if not self.git:
            raise DownloadError(
                "git is not on this machine's PATH, and fetching a skill clones a repository with "
                "it — install git, or add the skill by hand as a file in the skills directory"
            )
        repo = _clean_ref(source, "source")
        name = _clean_ref(skill, "skill")
        self._require_inside_sources(staging)

        self._reset(staging)

        args = ["add", repo, "--skill", name, "--copy", "-a", AGENT, "-y", "--json"]
        code, out, err = await self._run(
            cli, args, cwd=staging, limit_s=self._skills.fetch_timeout_s
        )
        if code is None:
            self.discard(staging)
            raise DownloadError(
                f"the fetch of {repo}@{name} did not finish within "
                f"{self._skills.fetch_timeout_s:.0f} s and was stopped — a repository that does "
                "not exist, or is not reachable from this machine, behaves exactly like this "
                "(measured: it produces no output at all and never exits)"
            )

        try:
            fetched = self._read_back(staging, repo, name, out, err)
        except DownloadError:
            # A refusal that leaves the download on disk is a half-installed skill nobody asked
            # for, and the next update would compare the person's file against a copy that was
            # never installed. Nothing was kept, so nothing stays behind.
            self.discard(staging)
            raise
        return fetched

    @staticmethod
    def _read_back(staging: Path, repo: str, name: str, stdout: str, stderr: str) -> Fetched:
        """What the fetcher answered, turned into a record or into a refusal."""
        records = _records(stdout)
        record = next((item for item in records if item.get("name") == name), None)
        if record is None:
            detail = _clean_line(stdout) or _clean_line(stderr) or "no output at all"
            raise DownloadError(
                f"the fetch of {repo}@{name} answered with nothing this build could read — {detail}"
            )
        status = str(record.get("status") or "")
        if status != "installed":
            reason = str(record.get("reason") or record.get("error") or "")
            raise DownloadError(
                f"{repo}@{name} was not fetched"
                + (f": {_clean_line(reason) or status}" if reason or status else "")
            )
        fetched = _fetched_from(staging, name, record)
        log.info(
            "skills: fetched %s@%s (%d chars, %d extra file(s), hash %.16s)",
            repo,
            name,
            len(fetched.prompt),
            fetched.extra_files,
            fetched.hash,
        )
        return fetched

    def same_hash(self, fetched_hash: str, stored_hash: str) -> bool:
        """Whether a re-fetch is the same content this machine already installed.

        Both have to be non-empty for that to mean anything: a skill installed by an older build, or
        by a hand-edit, has no hash, and "no hash on either side" is not evidence of agreement.
        """
        return bool(fetched_hash) and fetched_hash == stored_hash

    def read_fetched(self, staging: Path) -> str:
        """The instructions of the copy this machine installed, or ``""`` if it is gone.

        This is what lets an update tell whether the person edited the skill's own file: the fetched
        copy is what was installed, the record is what is in effect, and if those two disagree
        somebody changed one of them by hand.
        """
        # ``-a universal`` puts the copy at ``<staging>/.agents/skills/<name>/SKILL.md``, and the
        # search is deliberately deep rather than spelled out: the point is to find the instructions
        # this machine installed whatever the fetcher's layout for this agent turned out to be.
        #
        # Shallowest first, and ordered rather than left to the walk. A fetched tree is somebody
        # else's directory layout, and a ``SKILL.md`` planted deeper down is then read as the
        # installed one — which decides whether an update is refused as "you edited this by hand",
        # on the strength of a file nobody installed.
        for path in sorted(
            staging.rglob(SKILL_FILE), key=lambda found: (len(found.parts), str(found))
        ):
            try:
                _, body = read_skill_md(path.read_text(encoding="utf-8", errors="replace"))
            except (OSError, DownloadError):
                return ""
            return body
        return ""

    def discard(self, staging: Path) -> None:
        """Remove a staging directory. Used when a fetch was refused and must not leave a mess."""
        self._require_inside_sources(staging)
        shutil.rmtree(staging, ignore_errors=True)

    def forget(self, skill_id: str) -> bool:
        """Remove the fetched copy of a deleted skill. ``True`` if there was one to remove."""
        staging = self.staging_for(skill_id)
        # Checked, even though today every id reaching here is one the store already holds and
        # the store only mints its own: the boundary rule is on the destructive call, not on the
        # caller's care, and this call builds its target from a *string* — the two calls here
        # were the only deletions in this class that skipped the check their siblings make.
        self._require_inside_sources(staging)
        existed = staging.is_dir()
        if existed:
            shutil.rmtree(staging, ignore_errors=True)
        return existed

    def promote(self, staging: Path, skill_id: str) -> Path:
        """Move a fetched copy from scratch space to the directory that will hold it forever."""
        self._require_inside_sources(staging)
        final = self.staging_for(skill_id)
        self._require_inside_sources(final)
        if final.exists():
            shutil.rmtree(final, ignore_errors=True)
        self._sources.mkdir(parents=True, exist_ok=True)
        shutil.move(str(staging), str(final))
        return final

    # ---------------------------------------------------------------------------- internals

    def _scratch(self, name: str) -> Path:
        """A working directory the fetcher can be pointed at.

        Synchronous on purpose: making a directory is a blocking call, and doing it inline in an
        ``async`` method would be the event loop doing filesystem work between awaits.
        """
        directory = self._sources / name
        directory.mkdir(parents=True, exist_ok=True)
        return directory

    def _reset(self, directory: Path) -> None:
        """Empty one staging directory and make sure it exists.

        A fetch is given an empty directory because the alternative is reading a directory that
        holds a previous fetch's files and calling it the new one — and because the extra-file count
        this build reports has to be the count of *this* download.
        """
        self._require_inside_sources(directory)
        if directory.exists():
            shutil.rmtree(directory, ignore_errors=True)
        directory.mkdir(parents=True, exist_ok=True)

    def _require_cli(self) -> SkillCli:
        if self.cli is None:
            raise DownloadError(self.problem)
        return self.cli

    def _require_inside_sources(self, path: Path) -> None:
        """Refuse to delete or move anything outside the fetched-copies directory.

        Every destructive call in this class takes a path, and the one thing that must not be
        possible is a path that points somewhere else — so the check is on the path itself rather
        than left to the caller's care.
        """
        root = self._sources.resolve()
        resolved = path.resolve()
        if resolved != root and root not in resolved.parents:
            raise DownloadError(
                f"refused to touch {resolved}, which is outside the fetched-skills directory "
                f"({root})"
            )

    async def _run(
        self, cli: SkillCli, args: list[str], *, cwd: Path, limit_s: float
    ) -> tuple[int | None, str, str]:
        """Run the fetcher. No shell, no terminal, and a deadline that kills rather than waits.

        ``stdin=DEVNULL`` is part of the deadline story: measured on 2026-10-25, a fetch of a
        repository that does not exist never produces output and never exits, and a child attached
        to a terminal could also be waiting for a credential prompt nobody can answer. Killing it is
        the only honest answer available, and the caller turns it into a sentence.

        The kill is a tree kill (``process_guard.kill_process_tree``): killing only the process
        this call spawned leaves a ``git`` the fetcher had already started cloning into the
        staging directory that ``discard`` is about to ``rmtree`` — the survivor re-creates what
        the delete removed, and a later ``read_fetched`` or ``promote`` then runs against a
        half-written checkout nobody owns. The npm update path has used this same kill for the
        same batch-wrapper reason since ADR-088; the two are one helper now.
        """
        process = await asyncio.create_subprocess_exec(
            cli.node,
            cli.entry,
            *args,
            cwd=str(cwd),
            env=_child_env(),
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        try:
            async with asyncio.timeout(limit_s):
                out, err = await process.communicate()
        except TimeoutError:
            await kill_process_tree(process)
            # Deterministic reap before the caller goes on to `discard` the staging directory:
            # the loop's child watcher would get there eventually, and "eventually" is exactly
            # how a delete once again raced a child.
            await process.wait()
            return None, "", ""
        code = process.returncode
        return (
            code,
            out.decode("utf-8", "replace"),
            _clean_line(err.decode("utf-8", "replace")) if code else "",
        )


def _records(stdout: str) -> list[dict[str, Any]]:
    """The JSON array ``add --json`` answers with, tolerant of anything printed around it."""
    start, end = stdout.find("["), stdout.rfind("]")
    if start < 0 or end <= start:
        return []
    try:
        data = json.loads(stdout[start : end + 1])
    except ValueError:
        return []
    if not isinstance(data, list):
        return []
    return [item for item in data if isinstance(item, dict)]


__all__ = [
    "AGENT",
    "MAX_RESULTS",
    "PACKAGE",
    "PINNED_VERSION",
    "DownloadError",
    "Fetched",
    "SkillCli",
    "SkillFetcher",
    "find_cli",
    "kill_process_tree",
    "parse_find",
    "read_skill_md",
]
