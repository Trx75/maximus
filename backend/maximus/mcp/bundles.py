"""MCP Bundles (``.mcpb``): a ZIP with a manifest, unpacked into a pinned server row (ADR-154).

The person asked the panel to *install* what its search finds, and the format the ecosystem
settled on is this: a ZIP archive whose ``manifest.json`` declares one local MCP server — a
``server.type`` of ``node``, ``python``, ``binary`` or ``uv``, an ``entry_point``, and an
``mcp_config`` of ``{command, args, env}`` with ``platform_overrides`` and ``${...}`` placeholders
the host fills in. The open-source implementation the ask pointed at
(modelcontextprotocol/mcpb) is MIT/Apache-2.0 and its Python loader is *us* — this module is that
host, written against ``MANIFEST.md`` and the examples in that repo, with no dependency beyond the
stdlib ``zipfile`` and the pydantic this tree already runs on.

**What an install actually is.** A bundle becomes an ordinary stdio row in the person's own
``mcp_servers.json``: the unpacked tree sits at ``<data>/mcp_bundles/<name>@<version>``, and the
row's command line is the manifest's, with ``${__dirname}`` rewritten to that absolute path and
the runtime words ``node``/``python``/``uv`` resolved to the runtimes *this build carries or can
see*. After that it is not special: the store's name rules, the pin rule (the path is the pin —
``discovery.pin_problem`` has nothing to read in an absolute path, exactly as for a bundled
``python -m`` row), the classification wall and the per-call permissions all apply to it like to
any other row. And it is not permanent either: ``mcp.remove`` on an installed row retires the
tree the install unpacked — once no other row still references it — so the control that installs
is the control that uninstalls, and a removed bundle is not third-party code left on disk. That is
the whole design: the format is a delivery mechanism, and the landing spot
is the one every other server already has.

**Why a human command, and what the trust model is.** Installing third-party code is a human act.
``mcp.install_bundle`` sits beside ``mcp.add`` as a socket command nothing the model can reach —
the model is offered tools, never this socket — and the honest sentence about it is that *a person
pressed a button*, identical in kind to hand-typing the command line the ADR-082 search already
prefills. Unpacking adds nothing to the trust picture on either side of that line.

**What the signature is, and what it is not.** The format appends a PKCS#7 signature between
``MCPB_SIG_V1`` and ``MCPB_SIG_END`` markers. The mcpb tool itself happily signs with
``--self-signed``, and the format defines no trust root — no key registry, no revocation — so this
build reports a bundle as *signed, not verified* or *unsigned* and **nothing here claims
verification**. A signed bundle is not a trusted bundle; it is an intact one from whoever held the
key. What integrity *does* come free is the registry route: measured against the live registry on
2026-11-07, every ``mcpb`` entry carries ``identifier`` (the download URL) **and** ``fileSha256``,
so a hit installed from a search result is hash-checked against the number the registry itself
said — not author trust, integrity, and the two must not be confused in any sentence this feature
writes.

**Refusals, all before anything moves.** The manifest is validated first; then the archive is
refused, member by member, for absolute paths, drive letters, ``..`` segments or symlink entries
(the confinement precedent is ``skills/downloads.py::_require_inside_sources``); then the caps —
member count, per-member and total uncompressed size — refuse the zip-bomb shape before it
touches the disk. The unpack goes to a temporary sibling and is renamed into place only complete,
and an install that the store later refuses rolls the tree back. A bundle whose
``compatibility.platforms`` exist without ``win32`` are refused rather than started into a crash;
a required ``user_config`` key with no default is refused with the key named, because this build
has no form to ask it in yet — that is a named gap, not a silent default.

**The runtimes.** ``node`` resolves to the ``tools/node.exe`` this bundle stages on every build
(the ``package.ps1`` fact), else a node on PATH in a dev checkout. ``python`` resolves through
``bundled.environment()`` — the staged CPython — else a system python, and python bundles carry
their dependencies in ``server/lib`` per the spec. ``binary`` runs the unpacked exe itself
(the spec's rule that the app appends ``.exe`` on Windows is honoured). ``uv`` resolves to the
``tools/uv/uv.exe`` this bundle now stages on every build, beside node and ffmpeg; a uv-type
bundle without any uv to find is a refusal sentence, never a silent skip. The uv launch line is
the example repo's own: ``uv run --directory <unpacked> <entry_point>`` — and the one runtime
fetch left at runtime lives there, made by the person's own install and pinned by that bundle's
own ``pyproject.toml``.

**The commands a manifest may name.** The wall is narrow by design, and one real archive showed
where it was cut too fine (ADR-156, measured against the registry's own Corresync bundle):
the allowed spellings are the runtime words; an unset command that grows the default line; a bare
name or a ``${__dirname}`` path that resolves to a program **inside the tree**; and the win32
launcher idiom those archives ship — a bare ``cmd``/``cmd.exe`` resolving to the OS's own
``System32\\cmd.exe``, never a PATH wander, whose every non-switch operand must be a file the
bundle delivered inside its tree. What stays refused is everything that would make the bundle's
install click into someone else's program: a machine-absolute command, a command that fills to
outside the tree, a ``cmd`` aimed at anything the archive did not ship, and any other bare word.
That last kind is a line for a person to type themselves in the add form — the human act stays a
human act.

**The bundles this build ships with (ADR-159).** One archive rides the install tree —
``tools/mcp_bundles/corresync_0.9.4.mcpb``, fetched and digest-pinned by the packaging recipe
exactly as ffmpeg, uv and node are — and :func:`stage_shipped_bundles` unpacks it on a first run,
when ``mcp_servers.json`` does not exist yet, before the shipped default rows are written. It goes
through the same :func:`install_bundle` door a panel install walks, because a bundle this build
carries gets no weaker unpacker than a bundle a person clicked; the integrity claim is the digest
in :data:`SHIPPED_BUNDLES`, which is the number the MCP registry itself publishes for that release
asset (``fileSha256``), checked against the staged bytes before the unpacker sees one. The row is
seeded switched off, like every shipped default, and only when the unpack actually landed. A
development checkout carries no staged artefact, ``bundle_roots()`` finds none, and staging does
nothing.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import re
import shutil
import subprocess
import zipfile
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from .bundled import bundle_roots, environment
from .own import RESERVED_NAMES, OwnServer

log = logging.getLogger("maximus.mcp")

#: The one directory name the spec fixes, and the markers the signature block sits between.
_SIG_START = b"MCPB_SIG_V1"
_SIG_END = b"MCPB_SIG_END"

#: A bundle file is read whole, so the cap is a memory decision first and a policy one second.
#: Measured on 2026-11-07 the real registry's mcpb entries point at GitHub release assets; the
#: node ones carry ``node_modules`` and the big ones are tens of MB. 400 MiB keeps the honest
#: route open without letting one click stand up gigabytes.
MAX_BUNDLE_BYTES = 400 * 1024 * 1024

#: Extraction caps. npm trees legitimately run to tens of thousands of files, so the member cap
#: is generous; the size caps are what a deflated-bomb fixture drives.
MAX_MEMBERS = 50_000
MAX_MEMBER_BYTES = 512 * 1024 * 1024
MAX_TOTAL_BYTES = 2 * 1024 * 1024 * 1024

#: The same shape bounds the store puts on hand-written rows (own.py / events.py), because the
#: bundle's row *is* one of those rows.
ARG_CHARS = 500
MAX_ARGS = 40
ENV_VALUE_CHARS = 2_000
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

#: Manifest name slugged to the store's own ``own._NAME`` alphabet. ``hello-world-uv`` passes
#: through untouched; ``Feature Board MCP`` becomes ``feature-board-mcp``.
_NAME_BAD = re.compile(r"[^a-z0-9_-]+")

#: ``${__dirname}``, ``${user_config.api_key}``, ``${/}`` — the spec's own token alphabet.
_INTERP = re.compile(r"\$\{([A-Za-z_./][A-Za-z0-9_./]*)\}")


class BundleManifest(BaseModel):
    """``manifest.json`` as the spec draws it, and the fields *this host* acts on.

    ``extra="ignore"`` is deliberate and it is the spec's own advice: a bundle written against a
    newer manifest version may carry ``localization``, ``_meta``, screenshots — fields this build
    has no use for and must not die on. What is not ignored is what is read: the five required
    keys, the four-way server type, and the launch contract.
    """

    model_config = ConfigDict(extra="ignore")

    manifest_version: Literal["0.3", "0.4"]
    name: str = Field(min_length=1, max_length=128)
    version: str = Field(min_length=1, max_length=64)
    description: str = Field(min_length=1, max_length=2000)
    display_name: str = Field(default="", max_length=200)
    author: dict[str, Any]
    server: dict[str, Any]
    compatibility: dict[str, Any] = Field(default_factory=dict)
    user_config: dict[str, dict[str, Any]] = Field(default_factory=dict)

    @field_validator("version")
    @classmethod
    def _version_is_a_number(cls, value: str) -> str:
        if not re.match(r"^\d[0-9A-Za-z.+-]*$", value):
            raise ValueError(f"{value!r} is not a version this build can pin a directory by")
        return value

    @field_validator("author")
    @classmethod
    def _author_names_someone(cls, value: dict[str, Any]) -> dict[str, Any]:
        if not str(value.get("name") or "").strip():
            raise ValueError("author must name someone")
        return value


@dataclass(frozen=True)
class InstalledBundle:
    """One bundle, unpacked, and the row it became. The handler hands the row to the store."""

    #: The row name (the manifest name slugged to the store's alphabet).
    name: str
    #: The manifest's own name and version, kept for the note and the log line.
    manifest_name: str
    manifest_version: str
    server_type: str
    command: str
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    note: str = ""
    unpacked: Path = field(default_factory=Path)
    #: Whether a signature block was found — never whether it verifies; see the module header.
    signed: bool = False


@dataclass(frozen=True)
class ShippedBundle:
    """One archive this build carries inside its own install tree, and the pin that names it.

    The digest is written once, here (ADR-159): :func:`stage_shipped_bundles` checks the staged
    artefact against it before :func:`install_bundle` sees a byte, and the fetch recipe
    (``scripts/fetch-corresync.ps1``) pins the same number because it is what *the MCP registry
    itself* publishes as ``fileSha256`` for that release asset — measured against this machine's
    download on 2026-11-08, and re-read off the live registry the same day to write this line.
    It is integrity, not trust; the module header says why no signature claim is made anywhere.
    """

    #: The row name and the manifest version, so an unpacked tree can be recognised by its
    #: directory name before anything reads it.
    name: str
    version: str
    #: Slash-separated and relative to ``bundle_roots()`` — the same address ``find_uv`` reads,
    #: under the ``tools\`` idiom ``package.ps1`` stages every third-party artefact into.
    archive: str
    sha256: str
    #: Bytes, checked before hashing: a file that is not this long is refused without a digest
    #: being computed over the wrong thing.
    size: int
    #: Measured off these exact bytes: the archive carries no ``MCPB_SIG_V1`` marker, so the
    #: honest state is ``unsigned`` — the same word the panel put in the row of the install the
    #: person made from these bytes.
    signed: bool = False
    #: The note the seeded row earns, under the store's 300-character ceiling — a longer one is
    #: not refused at write time, it is silently skipped by ``load()``, so the ceiling is asserted
    #: here where a test can catch the drift.
    note: str = ""


#: The bundles that ship inside the application. A development checkout has none of these staged,
#: and :func:`stage_shipped_bundles` is a no-op there; a portable bundle or an installed one does.
SHIPPED_BUNDLES: tuple[ShippedBundle, ...] = (
    ShippedBundle(
        name="corresync",
        version="0.9.4",
        archive="tools/mcp_bundles/corresync_0.9.4.mcpb",
        sha256="668c35a6aa5b3fe010b431c146b4959da1b4a56cb0d99cbb210ab1b6e40c402d",
        size=82_674_714,
        # No signature word here: the staging step appends exactly one (", unsigned" or
        # ", signed (not verified)"), the way `install_bundle` does for a panel install. A note
        # that said "unsigned" too would paint the row "…, unsigned, unsigned" — which is exactly
        # what the first frozen-build run of this row caught on 2026-11-08.
        note=(
            "shipped default, on at startup: Corresync 0.9.4 — local mail, calendar and tasks "
            "(corresync.org), unpacked from the MCP Bundle this build carries under "
            "tools\\mcp_bundles. Its tools ship classified here. It reads and sends your mail: "
            "switch it off in the panel if this machine should not."
        ),
    ),
)


# ------------------------------------------------------------------ the manifest, read


def _load_zip(data: bytes) -> tuple[zipfile.ZipFile | None, bool, str]:
    """Open the archive, and say what the signature markers mean. ``(zip, signed, problem)``.

    A signature block appended *after* the ZIP's end record would make ``zipfile`` read an
    oversized comment or choke, so the bytes are cut at the first marker before opening. The cut
    is also the honest display: what was cut is exactly the thing this build does not verify.
    """
    signed = False
    cut = data.find(_SIG_START)
    if cut != -1:
        signed = True
        data = data[:cut]
    try:
        archive = zipfile.ZipFile(io.BytesIO(data))
    except (zipfile.BadZipFile, OSError) as exc:
        return None, signed, f"not a readable ZIP archive: {exc}"
    return archive, signed, ""


def _manifest_from_bytes(raw: bytes) -> tuple[BundleManifest | None, str]:
    """Validate manifest bytes, whether they came out of a ZIP or off a tree. One door, one
    sentence — the tree an install unpacked and the archive it came from must never be read by
    two validators that could drift apart (ADR-159)."""
    try:
        doc = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, f"manifest.json is not UTF-8 JSON this build can read: {exc}"
    if not isinstance(doc, dict):
        return None, "manifest.json is not an object"
    try:
        return BundleManifest.model_validate(doc), ""
    except ValidationError as exc:
        parts = "; ".join(
            f"{'.'.join(str(loc) for loc in err['loc']) or 'manifest'}: {err['msg']}"
            for err in exc.errors()[:6]
        )
        return None, f"the manifest is not one this build can act on — {parts}"


def _parse_manifest(archive: zipfile.ZipFile) -> tuple[BundleManifest | None, str]:
    try:
        raw = archive.read("manifest.json")
    except KeyError:
        return None, "a bundle is a ZIP with a manifest.json at its root, and this one has none"
    except (zipfile.BadZipFile, OSError) as exc:
        return None, f"the manifest could not be read from the archive: {exc}"
    return _manifest_from_bytes(raw)


def _row_name(manifest_name: str) -> str:
    slug = _NAME_BAD.sub("-", manifest_name.strip().lower()).strip("-_")[:64]
    if not re.match(r"^[a-z0-9]", slug):
        slug = f"mcp-{slug}"[:64]
    return slug


# ------------------------------------------------------------------- the runtimes


def find_node() -> str:
    """The Node.js this build would run a node bundle with, or ``""``.

    The bundle's own ``tools/node.exe`` first — ``package.ps1`` stages it on every build — then a
    node on PATH, which is the dev-checkout case the uvx rows have always been. No install, no
    download: a node bundle that says *node* and finds no node is a refusal sentence.
    """
    for root in bundle_roots():
        candidate = root / "tools" / "node.exe"
        if candidate.is_file():
            return str(candidate)
    found = shutil.which("node")
    return found or ""


def find_uv() -> str:
    """The uv this build would run a uv-type bundle with, or ``""``.

    ``tools/uv/uv.exe`` — staged on every build since this milestone, beside node and ffmpeg —
    then a uv on PATH (the dev machine runs its own). Like ``bundled.environment()`` this is a
    *finder*, and a finder that found nothing answers with the paths it looked at, not a guess.
    """
    for root in bundle_roots():
        candidate = root / "tools" / "uv" / "uv.exe"
        if candidate.is_file():
            return str(candidate)
    found = shutil.which("uv")
    return found or ""


def uv_version(uv: str) -> str:
    """What ``uv --version`` answers, for the panel and the probe. ``""`` if it answers nothing.

    A subprocess, so this is never called on a start path — the row's pin is the bundle directory
    and the uv's own version is display, the same bargain ``bundled.py`` strikes with dist-info.
    """
    try:
        done = subprocess.run(  # a path this module resolved, not a shell line
            [uv, "--version"],
            capture_output=True,
            text=True,
            timeout=10,
            encoding="utf-8",
            errors="replace",
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    if done.returncode != 0:
        return ""
    return done.stdout.strip()


def _python_command() -> str:
    env, _problem = environment()
    if env is not None:
        return str(env.python)
    return shutil.which("python") or ""


# ------------------------------------------------------------------- interpolation


def _user_values(
    manifest: BundleManifest, supplied: Mapping[str, str]
) -> tuple[dict[str, Any], str]:
    """Resolve ``user_config`` keys to values. ``(values, refusal)``.

    A key the person supplied wins over the manifest's default; a required key with neither is a
    refusal naming every one of them — this build has no form to ask them in yet, and pretending
    an empty string was the answer would run a server configured by nobody.
    """
    values: dict[str, Any] = {}
    missing: list[str] = []
    for key, spec in sorted(manifest.user_config.items()):
        kind = str(spec.get("type") or "string")
        if kind not in ("string", "number", "boolean", "directory", "file"):
            return {}, f"user_config key {key!r} says it is a {kind!r}, which is not a type"
        raw = supplied.get(key)
        if raw is None or raw == "":
            default = spec.get("default")
            if default is None:
                if spec.get("required"):
                    missing.append(key)
                continue
            value: Any = default
        else:
            if kind == "number":
                try:
                    value = int(raw) if re.fullmatch(r"-?\d+", raw) else float(raw)
                except ValueError:
                    return {}, f"user_config {key!r} was handed {raw!r}, which is not a number"
                lo, hi = spec.get("min"), spec.get("max")
                if (lo is not None and value < float(lo)) or (hi is not None and value > float(hi)):
                    return {}, f"user_config {key!r} must be between {lo} and {hi}"
            elif kind == "boolean":
                value = raw.strip().lower() in ("1", "true", "yes", "on")
            else:
                value = raw
        if kind in ("directory", "file"):
            path = Path(str(value)).expanduser()
            check = path.is_dir if kind == "directory" else path.is_file
            if not check():
                return {}, f"user_config {key!r} names a {kind} that is not there: {path}"
            value = str(path)
        values[key] = value
    if missing:
        return {}, (
            "this bundle asks for configuration this build has no form for yet: "
            + ", ".join(missing)
            + " — a named gap (ADR-154), not a silent default"
        )
    return values, ""


def _interpolate(text: str, dest: Path, values: Mapping[str, Any]) -> tuple[str, str]:
    """Fill the spec's placeholders. ``(text, problem)`` — an unknown token is a refusal, not a
    literal: a ``${FOO}`` that survives into a command line is a bug the person finds by crash.
    """
    problem = ""

    def sub(match: re.Match[str]) -> str:
        nonlocal problem
        if problem:
            return match.group(0)
        token = match.group(1)
        if token == "__dirname":
            return str(dest)
        if token in ("pathSeparator", "/"):
            return os.sep
        if token == "HOME":
            return str(Path.home())
        if token in ("DESKTOP", "DOCUMENTS", "DOWNLOADS"):
            return str(Path.home() / token.capitalize())
        if token.startswith("user_config."):
            key = token[len("user_config.") :]
            if key not in values:
                problem = f"the launch line asks for user_config key {key!r} with no value"
                return match.group(0)
            value = values[key]
            if isinstance(value, list):
                return os.pathsep.join(str(item) for item in value)
            return str(value)
        problem = f"this build does not fill the placeholder ${{{token}}}"
        return match.group(0)

    filled = _INTERP.sub(sub, text)
    return ("", problem) if problem else (filled, "")


def _expand(value: str, dest: Path, values: Mapping[str, Any]) -> tuple[list[str], str]:
    """One argument slot to one-or-more arguments (the spec expands ``multiple: true``)."""
    token = _INTERP.fullmatch(value.strip())
    if token and token.group(1).startswith("user_config."):
        key = token.group(1)[len("user_config.") :]
        held = values.get(key)
        if isinstance(held, list):
            out: list[str] = []
            for item in held:
                filled, problem = _interpolate(str(item), dest, values)
                if problem:
                    return [], problem
                out.append(filled)
            return out, ""
    filled, problem = _interpolate(value, dest, values)
    return ([] if problem else [filled]), problem


# ---------------------------------------------------------------------- extraction


def _member_ok(name: str) -> tuple[list[str], str]:
    """A ZIP member path, confined the way ``skills/downloads.py`` confines its fetches.

    Refuses rather than sanitizes: an absolute member, a drive-letter member, a ``..`` member or a
    symlink member means the archive is not what a bundle is supposed to be, and the answer to
    that is a sentence, not a mangled write.
    """
    if name.startswith(("/", "\\")) or re.match(r"^[A-Za-z]:", name):
        return [], f"the archive carries an absolute path: {name!r}"
    parts = re.split(r"[/\\]", name)
    if any(part == ".." for part in parts):
        return [], f"the archive carries a path that climbs out of the bundle: {name!r}"
    return [part for part in parts if part and part != "."], ""


def _unpack(archive: zipfile.ZipFile, root: Path) -> str:
    """Extract every member under ``root`` (a sibling temp of the final directory).

    ``""`` or the refusal sentence; a refusal here has still written nothing into the final
    directory, because it is not the final directory.
    """
    members = archive.infolist()
    if len(members) > MAX_MEMBERS:
        return f"the archive holds {len(members)} entries, over this build's cap of {MAX_MEMBERS}"
    total = 0
    for member in members:
        parts, problem = _member_ok(member.filename)
        if problem:
            return problem
        mode = member.external_attr >> 16
        if mode and (mode & 0o170000) == 0o120000:
            return f"the archive carries a symlink entry: {member.filename!r}"
        target = root.joinpath(*parts)
        if not target.is_relative_to(root):  # belt after the suspenders: confinement, again
            return f"the archive path escapes the bundle directory: {member.filename!r}"
        if member.is_dir():
            target.mkdir(parents=True, exist_ok=True)
            continue
        if member.file_size > MAX_MEMBER_BYTES:
            return (
                f"{member.filename!r} unpacks to more than this build's per-file cap "
                f"({MAX_MEMBER_BYTES} bytes)"
            )
        target.parent.mkdir(parents=True, exist_ok=True)
        written = 0
        try:
            with archive.open(member) as src, target.open("wb") as dst:
                while chunk := src.read(1 << 20):
                    written += len(chunk)
                    total += len(chunk)
                    if written > MAX_MEMBER_BYTES or total > MAX_TOTAL_BYTES:
                        return (
                            "the archive unpacks past this build's size cap — that is the "
                            "zip-bomb shape, and nothing was renamed into place"
                        )
                    dst.write(chunk)
        except (zipfile.BadZipFile, OSError) as exc:
            return f"the archive member {member.filename!r} could not be written: {exc}"
    return ""


# ---------------------------------------------------------------- the install itself


def install_bundle(
    data: bytes, *, bundles_dir: Path, supplied_config: Mapping[str, str] | None = None
) -> tuple[InstalledBundle | None, str]:
    """One bundle file, from bytes to a row. ``(row, "")`` or ``(None, refusal sentence)``.

    The order is the module header's: manifest before members, members before disk, the rename
    last. Every refusal here leaves the bundles directory exactly as it found it.
    """
    if len(data) > MAX_BUNDLE_BYTES:
        return None, (
            f"a bundle of {len(data)} bytes is over this build's {MAX_BUNDLE_BYTES}-byte cap"
        )
    # The row's command line carries ``dest`` verbatim, so it has to be a whole path before
    # anything is built on it — a relative base would make the manifest's own ${__dirname}
    # operands relative, and a relative operand in a row nobody typed is not a path anyone can
    # read. (Measured: a relative base double-joined an operand — refused, not opened, but the
    # sentence was nonsense. The app's data directory is absolute; this is the belt.)
    bundles_dir = Path(bundles_dir).resolve()
    archive, signed, problem = _load_zip(data)
    if archive is None:
        return None, problem
    assert archive is not None  # the None arm already returned; keeps the narrowing honest
    manifest, problem = _parse_manifest(archive)
    if manifest is None:
        return None, problem
    assert manifest is not None

    platforms = manifest.compatibility.get("platforms")
    if isinstance(platforms, list) and platforms and "win32" not in platforms:
        return None, (
            "the manifest says this bundle runs on "
            + ", ".join(str(p) for p in platforms)
            + " — and not on Windows, so it was not installed"
        )

    name = _row_name(manifest.name)
    if not re.match(r"^[a-z0-9][a-z0-9_-]{0,63}$", name):
        return None, (
            f"the manifest name {manifest.name!r} slugs to {name!r}, which the store's name "
            "rule refuses"
        )
    if name in RESERVED_NAMES:
        return None, (
            f"the manifest name slugs to {name!r}, which is the name this build's own tools "
            "are filed under"
        )

    values, problem = _user_values(manifest, supplied_config or {})
    if problem:
        return None, problem

    server = manifest.server
    server_type = str(server.get("type") or "")
    if server_type not in ("node", "python", "binary", "uv"):
        return None, (
            f"the manifest says server.type {server_type!r}; this build acts on node, python, "
            "binary or uv"
        )
    entry_point = str(server.get("entry_point") or "")
    if not entry_point:
        return None, "the manifest names no entry_point"

    bundles_dir.mkdir(parents=True, exist_ok=True)
    dest = bundles_dir / f"{name}@{manifest.version}"
    if dest.exists():
        return None, (
            f"{name}@{manifest.version} is already unpacked at {dest} — removing the server row "
            "and its directory is the way to a reinstall; a running tree is never overwritten"
        )
    tmp = bundles_dir / f"{name}@{manifest.version}.tmp-{os.urandom(4).hex()}"
    problem = _unpack(archive, tmp)
    if problem:
        shutil.rmtree(tmp, ignore_errors=True)
        return None, problem
    if not (tmp / "manifest.json").is_file():
        shutil.rmtree(tmp, ignore_errors=True)
        return None, (
            "the manifest is not one this build can act on — manifest.json at the root is "
            "required"
        )
    if server_type != "binary" and not (tmp / entry_point.replace("\\", "/")).is_file():
        shutil.rmtree(tmp, ignore_errors=True)
        return None, (
            f"the manifest names entry_point {entry_point!r} and the archive does not contain it"
        )
    os.replace(tmp, dest)

    command, args, env, problem = _launch(manifest, server, dest, values)
    if problem:
        shutil.rmtree(dest, ignore_errors=True)
        return None, problem
    if any(len(a) > ARG_CHARS for a in args) or len(args) > MAX_ARGS:
        shutil.rmtree(dest, ignore_errors=True)
        return None, (
            f"the launch line the manifest builds has more or longer arguments than the store "
            f"accepts (max {MAX_ARGS} of {ARG_CHARS})"
        )
    for key, value in env.items():
        if not _ENV_NAME.match(key):
            shutil.rmtree(dest, ignore_errors=True)
            return None, f"the manifest's env names {key!r}, which is not a variable name"
        if len(value) > ENV_VALUE_CHARS:
            shutil.rmtree(dest, ignore_errors=True)
            return None, (
                f"the manifest's env value for {key!r} is over {ENV_VALUE_CHARS} characters"
            )

    note = f"Installed from MCP Bundle {manifest.name}@{manifest.version} ({server_type})"
    note += ", signed (not verified)" if signed else ", unsigned"
    return (
        InstalledBundle(
            name=name,
            manifest_name=manifest.name,
            manifest_version=manifest.version,
            server_type=server_type,
            command=command,
            args=tuple(args),
            env=env,
            note=note[:300],
            unpacked=dest,
            signed=signed,
        ),
        "",
    )


def _launch(
    manifest: BundleManifest,
    server: Mapping[str, Any],
    dest: Path,
    values: Mapping[str, Any],
) -> tuple[str, list[str], dict[str, str], str]:
    """The manifest's launch contract, resolved on this machine.

    ``(command, args, env, problem)``.
    """
    server_type = str(server.get("type") or "")
    entry_point = str(server.get("entry_point") or "")
    mcp_config = server.get("mcp_config")
    overrides: Mapping[str, Any] = {}
    config: Mapping[str, Any] = {}
    if isinstance(mcp_config, Mapping):
        config = mcp_config
        raw_overrides = mcp_config.get("platform_overrides")
        if isinstance(raw_overrides, Mapping) and isinstance(raw_overrides.get("win32"), Mapping):
            overrides = raw_overrides["win32"]
    command = str(overrides.get("command") or config.get("command") or "")
    raw_args = overrides.get("args") if "args" in overrides else config.get("args")
    raw_env = overrides.get("env") if "env" in overrides else config.get("env")

    runtimes = {"node": find_node, "uv": find_uv, "python": _python_command}
    runtime = runtimes.get(server_type, lambda: "")()
    args: list[str] | None = None
    if command in ("node", "python", "uv"):
        # The spec's meaning: these words name *the host's* runtime, and the host replaces them.
        if not runtime:
            return "", [], {}, _no_runtime(command)
        command = runtime
    elif not command:
        if server_type == "uv":
            # The example repo's own line, from hello-world-uv's manifest.
            command, raw_args = runtime, ["run", "--directory", "${__dirname}", entry_point]
        elif server_type in ("node", "python"):
            command = runtime
            raw_args = ["${__dirname}/" + entry_point]
        if not command:
            return "", [], {}, _no_runtime(server_type)
    elif "${" in command:
        # A command with a placeholder in it names *a file*, and the only file a bundle gets to
        # name this way is its own: fill the tokens, and the result has to sit inside the tree.
        # ``${__dirname}/server/launch.sh`` is the spec's own spelling and what real archives
        # write (measured on the registry's own Corresync bundle, ADR-156); a ``${HOME}`` or
        # ``${user_config}`` command fills to outside it and is refused by the same sentence,
        # before the file check ever sees an unexpanded token.
        filled, problem = _interpolate(command, dest, values)
        if problem:
            return "", [], {}, problem
        program = Path(os.path.normpath(filled))
        if not program.suffix and not program.is_file():
            program = Path(f"{program}.exe")  # the spec's auto-.exe rule, for Windows
        if not program.is_relative_to(dest):
            return "", [], {}, (
                f"the manifest's command {command!r} fills to {program}, outside the unpacked "
                "bundle — a bundle's own program has to live inside its own tree"
            )
        if not program.is_file():
            return "", [], {}, (
                f"the manifest's command {command!r} names no program inside the unpacked "
                f"bundle ({program} is missing)"
            )
        command = str(program)
    elif command.lower() in ("cmd", "cmd.exe"):
        # The win32 launcher idiom the real binary bundles ship (ADR-156, measured on that same
        # Corresync archive): ``cmd`` dispatches architecture to a script, the script dispatches
        # to a program, and both live inside the tree. The shell stays the OS's own — System32,
        # never a PATH wander — and every operand it is told to run must be a file the bundle
        # delivered. What executes remains bundle-delivered code; the wall only widened by the
        # one word that real archives use to pick their CPU.
        launcher, problem = _system_launcher()
        if problem:
            return "", [], {}, problem
        args, problem = _launcher_args(raw_args, dest, values)
        if problem:
            return "", [], {}, problem
        command = launcher
    elif Path(command).is_absolute():
        # A manifest may name its *own* program or one of the three runtime words — never a path
        # into someone else's machine. The person who wants that has ``mcp.add`` and types it
        # themselves; a bundle that arrives pre-pointed at an absolute exe is the shape this
        # refuses, so the human act stays a human act.
        return "", [], {}, (
            f"the manifest's command {command!r} is an absolute path — a bundle may name its own "
            "program (relative to the bundle) or node, python or uv, and anything else is a line "
            "for a person to write themselves in the add form"
        )
    else:
        # A binary bundle naming its own program; the spec's rule that the app appends ``.exe``
        # on Windows, then the confinement check — the program has to live inside the tree. The
        # check was the missing half (ADR-179 audit, the one finding this audit found that runs a
        # program): ``dest / command`` with ``..`` segments lands outside the tree, and Windows
        # resolves those segments lexically, so the ``.is_file()`` below answered true for
        # ``C:\\Windows\\System32\\cmd.exe`` two rows before the header's "a command that fills to
        # outside the tree" sentence promised the refusal. Same sentence as the ``${`` branch:
        # normalize, then confine, before any file check sees the escaped path.
        exe = command if Path(command).suffix else f"{command}.exe"
        candidate = Path(os.path.normpath(str(dest / exe)))
        spelled = Path(os.path.normpath(str(dest / command)))
        if not (candidate.is_relative_to(dest) and spelled.is_relative_to(dest)):
            return "", [], {}, (
                f"the manifest's command {command!r} resolves to {candidate}, outside the "
                "unpacked bundle — a bundle's own program has to live inside its own tree"
            )
        if not candidate.is_file() and not spelled.is_file():
            return "", [], {}, (
                f"the manifest's command {command!r} names no program inside the unpacked bundle "
                f"({dest / command} and {candidate} are both missing)"
            )
        command = str(candidate if candidate.is_file() else spelled)

    if args is None:
        args = []
        for item in (raw_args if isinstance(raw_args, list) else []):
            expanded, problem = _expand(str(item), dest, values)
            if problem:
                return "", [], {}, problem
            args.extend(expanded)

    env: dict[str, str] = {}
    if isinstance(raw_env, Mapping):
        for key, value in raw_env.items():
            filled, problem = _interpolate(str(value), dest, values)
            if problem:
                return "", [], {}, problem
            env[str(key)] = filled
    if server_type == "python" and not isinstance(mcp_config, Mapping):
        # A python bundle with no explicit mcp_config still has to find its own libraries; the
        # spec puts them at server/lib, and the default line says so rather than relying on cwd.
        lib = dest / "server" / "lib"
        env.setdefault("PYTHONPATH", str(lib if lib.is_dir() else dest))
    return command, args, env, ""


def _no_runtime(word: str) -> str:
    return (
        f"the bundle says {word!r} starts it, and this machine has none: a packaged build ships "
        "its own tools\\node.exe and tools\\uv\\uv.exe, and the development checkout falls back to "
        "a node/uv/python on PATH — install one of those, or write the command line yourself in "
        "the add form. Nothing was installed."
    )


def _system_launcher() -> tuple[str, str]:
    """The OS's own ``cmd.exe`` — by known location, never a PATH guess. ``(path, refusal)``.

    The launcher arm resolves *this* and only this; a bundle that names ``cmd`` does not get to
    decide which cmd answers, and a PATH planted earlier than ``System32`` does not get to
    front of the line.
    """
    # ``SYSTEMROOT`` because Windows' ``os.environ`` is case-insensitive and ruff is right that a
    # differently-cased lookup is a bug everywhere else.
    root = os.environ.get("SYSTEMROOT") or r"C:\Windows"
    candidates = [Path(root) / "System32" / "cmd.exe"]
    found = shutil.which("cmd.exe")
    if found:
        candidates.append(Path(found))
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate), ""
    return "", "the manifest asks for cmd.exe to start the bundle, and this machine has none"


def _launcher_args(
    raw_args: Any, dest: Path, values: Mapping[str, Any]
) -> tuple[list[str], str]:
    """``cmd``'s arguments, confined. ``(args, refusal)``.

    Switches pass through. Everything else is an operand — and an operand has to be a file the
    bundle delivered, inside its own tree: that is the whole of the widening ADR-156 allowed,
    and it is what keeps ``cmd`` a dispatcher rather than a door. A fully-expanded operand
    wrapped in shell quotes loses the quotes (the manifest wrote them for a shell this build
    does not use — ``create_subprocess_exec`` quotes by its own rules) and gets Windows
    separators. An operand that is not a path at all (``calc``), that points out of the tree, or
    that is not there, refuses; so does a ``cmd`` line with no operand to run.
    """
    out: list[str] = []
    operands = 0
    for item in raw_args if isinstance(raw_args, list) else []:
        expanded, problem = _expand(str(item), dest, values)
        if problem:
            return [], problem
        for piece in expanded:
            word = piece.strip()
            if (
                len(word) >= 2
                and word.startswith('"')
                and word.endswith('"')
                and '"' not in word[1:-1]
            ):
                word = word[1:-1].strip()
            if word.startswith("/"):
                out.append(word)
                continue
            operand = Path(os.path.normpath(word.replace("/", "\\")))
            if not operand.is_absolute():
                operand = dest / operand
            if not operand.is_relative_to(dest) or not operand.is_file():
                return [], (
                    f"the manifest tells cmd.exe to run {word!r}, and cmd may only run a program "
                    f"the bundle itself delivered inside its tree ({operand} is not that)"
                )
            operands += 1
            out.append(str(operand))
    if not operands:
        return [], (
            "the manifest tells cmd.exe to start the bundle but names no program for it to run "
            "— the launcher has to be a file inside the bundle"
        )
    return out, ""


# ---------------------------------------------------------------- removing what was unpacked


def _tree_under(text: str, base: Path) -> Path | None:
    """The unpacked tree a stored string names, or ``None`` if it names none.

    Absolute paths only: an installed row's ``${__dirname}`` was rewritten to one before the row
    was written, so a relative word here is somebody's own argument, not a pointer into
    ``bundles_dir``. The tree is the *first* component below the directory, so a row whose
    executable sits nested inside it still retires the whole tree rather than a subdirectory.
    """
    if not text:
        return None
    try:
        candidate = Path(text)
        if not candidate.is_absolute():
            return None
        candidate = candidate.resolve()
    except (OSError, ValueError):
        return None
    if not candidate.is_relative_to(base):
        return None
    relative = candidate.relative_to(base)
    if not relative.parts:
        return None
    return base / relative.parts[0]


def _trees_of(row: OwnServer, base: Path) -> set[Path]:
    """Every unpacked tree one row references — command, arguments **and** environment values.

    All three because the launch line names the tree differently per server type: a ``binary``
    row's command word is inside it, a ``node`` row names its entry point in an argument, and a
    ``uv`` row names the tree only in ``--directory`` while its command is the system uv.
    """
    trees = set()
    for text in (row.command, *row.args, *row.env.values()):
        tree = _tree_under(text, base)
        if tree is not None:
            trees.add(tree)
    return trees


def retire_bundle_trees(
    removed: OwnServer, kept: Iterable[OwnServer], bundles_dir: Path
) -> tuple[Path, ...]:
    """Delete the trees the removed row unpacked, when no kept row still points at them.

    ``mcp.remove`` has always deleted a definition and nothing else, because a hand-written
    definition *is* the whole definition. A row an install wrote also names an unpacked tree, and
    a remove that left that tree sitting there would leave third-party code on disk with no row to
    run it and no control left that reaches it — which is the outcome the whole design of this
    module exists to prevent. So removing an installed row retires its tree too, under two brakes.
    Only a directory *inside* ``bundles_dir`` is ever deleted: a hand-written row that happens to
    point at somebody's folder retires nothing, exactly as the hand-written add never installed
    anything. And a tree another row still references stays: the install refuses to unpack over an
    existing ``<name>@<version>``, so one tree normally has exactly one row, but a person who
    hand-wrote a second row into the same tree keeps what they pointed at.
    """
    base = bundles_dir.resolve()
    stale = _trees_of(removed, base)
    for row in kept:
        stale -= _trees_of(row, base)
    retired: list[Path] = []
    for tree in sorted(stale):
        if tree.is_dir():
            shutil.rmtree(tree, ignore_errors=True)
            retired.append(tree)
    return tuple(retired)


# ---------------------------------------------------------------- registry download


def fetch_bundle(
    url: str, sha256: str = "", *, client: httpx.Client | None = None
) -> tuple[bytes, str]:
    """Download one bundle the registry pointed at. ``(bytes, "")`` or ``(b"", refusal)``.

    The URL came from ``registry.modelcontextprotocol.io`` — a search this build already makes —
    but it is still someone else's redirect chain, so every hop has to stay on https and the size
    cap is enforced *while streaming*. ``fileSha256`` from the registry entry, when present, is
    checked before a single byte is handed to the unpacker: that is integrity from the search side,
    and it is not trust — see the module header.

    ``client`` is the seam ``RegistryCatalog`` has always taken its transport through — tests drive
    every rule below against a mock transport; the production path builds its own client with the
    redirect-following and the read timeout this download needs.
    """
    if not url.startswith("https://"):
        return b"", "a bundle download url has to be https, and this one is not"
    expected = sha256.strip().lower()
    if expected and not re.fullmatch(r"[0-9a-f]{64}", expected):
        return b"", f"the registry's fileSha256 {sha256!r} is not a sha256 hex"

    def collect(c: httpx.Client) -> tuple[bytes, str]:
        with c.stream("GET", url) as response:
            for hop in (response, *response.history):
                if not str(hop.url).startswith("https://"):
                    return b"", f"a download hop left https at {hop.url}"
                if hop.status_code >= 400:
                    return b"", f"the download answered {hop.status_code}"
            digest = hashlib.sha256()
            chunks: list[bytes] = []
            total = 0
            for chunk in response.iter_bytes():
                total += len(chunk)
                if total > MAX_BUNDLE_BYTES:
                    return b"", "the download passed this build's bundle cap before it ended"
                digest.update(chunk)
                chunks.append(chunk)
        body = b"".join(chunks)
        if expected and digest.hexdigest() != expected:
            return b"", (
                "the downloaded bytes do not match the fileSha256 the registry named — nothing "
                "was unpacked, and the mismatch is reported rather than installed around"
            )
        return body, ""

    try:
        if client is not None:
            # The same seam ``RegistryCatalog`` takes its client through: the transport is what a
            # test replaces, and every rule above still runs against it.
            return collect(client)
        with httpx.Client(
            timeout=httpx.Timeout(60.0, read=300.0),
            follow_redirects=True,
            headers={"User-Agent": "maximus-bundle-fetch"},
        ) as own:
            return collect(own)
    except (httpx.HTTPError, OSError) as exc:
        return b"", f"the bundle could not be downloaded: {type(exc).__name__}: {exc}"


# ------------------------------------------------------ the bundles this build ships (ADR-159)


def shipped_archive(archive: str) -> Path | None:
    """Where this installation carries one shipped artefact, or ``None``.

    The same ``bundle_roots()`` walk ``find_uv`` and ``bundled.environment()`` use — frozen build
    and dev checkout alike. ``None`` is the normal dev-tree answer, and staging treats it as one.
    """
    for root in bundle_roots():
        candidate = root / archive
        if candidate.is_file():
            return candidate
    return None


def _row_from_tree(ship: ShippedBundle, dest: Path) -> tuple[InstalledBundle | None, str]:
    """A row for a tree that is already unpacked: read it, never rewrite it.

    A startup re-read, or a first run whose tree predates its file (the person deleted
    ``mcp_servers.json`` but not ``mcp_bundles``), lands here instead of :func:`install_bundle` —
    which refuses an existing tree by doctrine. The tree's own manifest is held to the pin: a
    directory that is not exactly ``ship.name@ship.version`` is reported, not trusted, and a
    manifest that wants a ``user_config`` value this build never asked anyone for is the same
    refusal a download install gives.
    """
    try:
        raw = (dest / "manifest.json").read_bytes()
    except OSError as exc:
        return None, f"the unpacked tree at {dest} has no readable manifest.json: {exc}"
    manifest, problem = _manifest_from_bytes(raw)
    if manifest is None:
        return None, f"{dest}: {problem}"
    if _row_name(manifest.name) != ship.name or manifest.version != ship.version:
        return None, (
            f"the tree at {dest} is {manifest.name}@{manifest.version}, not the shipped "
            f"{ship.name}@{ship.version} — nothing was written and nothing was started"
        )
    server = manifest.server
    server_type = str(server.get("type") or "")
    values, problem = _user_values(manifest, {})
    if problem:
        return None, f"{dest}: {problem}"
    command, args, env, problem = _launch(manifest, server, dest, values)
    if problem:
        return None, f"{dest}: {problem}"
    note = ship.note or (
        f"Installed from MCP Bundle {manifest.name}@{manifest.version} ({server_type})"
    )
    note += ", signed (not verified)" if ship.signed else ", unsigned"
    return (
        InstalledBundle(
            name=ship.name,
            manifest_name=manifest.name,
            manifest_version=manifest.version,
            server_type=server_type,
            command=command,
            args=tuple(args),
            env=env,
            note=note[:300],
            unpacked=dest,
            signed=ship.signed,
        ),
        "",
    )


def stage_shipped_bundles(bundles_dir: Path) -> tuple[tuple[InstalledBundle, ...], tuple[str, ...]]:
    """Unpack the bundles this build carries into the bundles directory. ``(rows, problems)``.

    Called at startup, and only before a first seeding — the caller writes the rows only into a
    missing ``mcp_servers.json``, so this runs at most once per machine and never over a decision
    someone made (``McpServerStore.seed_defaults``). Every rule that guards a download install
    guards this one unchanged: digest first (against the build's own pin, before the unpacker sees
    a byte), then :func:`install_bundle`'s refuse-before-writing order — manifest before members,
    members before disk, the rename last. An already-unpacked tree is read by
    :func:`_row_from_tree`, never rewritten. Every refusal is a returned sentence and leaves
    nothing on disk; the caller logs it and seeds without that row, because a shipped default
    that cannot start is not a default, it is a broken thing on the panel.
    """
    rows: list[InstalledBundle] = []
    problems: list[str] = []
    bundles_dir = Path(bundles_dir).resolve()
    for ship in SHIPPED_BUNDLES:
        assert len(ship.note) <= 300, f"the {ship.name} note is over the store's 300-char ceiling"
        dest = bundles_dir / f"{ship.name}@{ship.version}"
        if dest.exists():
            row, problem = _row_from_tree(ship, dest)
            if row is None:
                problems.append(problem)
            else:
                rows.append(row)
            continue
        source = shipped_archive(ship.archive)
        if source is None:
            # No staged artefact in this tree — a development checkout. Not a problem to report:
            # there is nothing here that claims to be a shipped bundle.
            continue
        try:
            size = source.stat().st_size
            if size != ship.size:
                problems.append(
                    f"the staged bundle at {source} is {size} bytes, not the {ship.size} this "
                    "build pinned — it was not unpacked"
                )
                continue
            data = source.read_bytes()
        except OSError as exc:
            problems.append(f"the staged bundle at {source} could not be read: {exc}")
            continue
        if hashlib.sha256(data).hexdigest() != ship.sha256:
            problems.append(
                f"the staged bundle at {source} is not the bytes this build pinned — it was "
                "not unpacked, and the mismatch is reported rather than installed around"
            )
            continue
        row, problem = install_bundle(data, bundles_dir=bundles_dir)
        if row is None:
            problems.append(problem)
            continue
        # ``install_bundle`` built its note from the archive's own name and the signature markers
        # it found; the pin is the claim this module vouches for, so the shipped row carries the
        # pin's words and the digest check above is what makes "unsigned" an honest word.
        base = ship.note or (
            f"Installed from MCP Bundle {row.manifest_name}@{row.manifest_version} "
            f"({row.server_type})"
        )
        row = InstalledBundle(
            name=row.name,
            manifest_name=row.manifest_name,
            manifest_version=row.manifest_version,
            server_type=row.server_type,
            command=row.command,
            args=row.args,
            env=row.env,
            note=(base + (", signed (not verified)" if ship.signed else ", unsigned"))[:300],
            unpacked=row.unpacked,
            signed=ship.signed,
        )
        rows.append(row)
    return tuple(rows), tuple(problems)


def shipped_row(bundle: InstalledBundle) -> OwnServer:
    """One staged shipped bundle as a seeded default row: switched on (ADR-198).

    The person asked for the bundled server to start with the build, and staging is what earned
    it: ``stage_shipped_bundles`` refuses a row whose tree did not land, so a bundle reaching this
    function is one whose command line really runs. A default that can start is allowed to.
    """
    return OwnServer(
        name=bundle.name,
        command=bundle.command,
        args=bundle.args,
        env=dict(bundle.env),
        enabled=True,
        note=bundle.note,
    )
