"""Where MCP servers come from: the user's own configuration, read and never written.

The brief is explicit — Playwright MCP is already installed and configured for this
development environment, and Maximus must reuse that server rather than install or reconfigure
one. So the first thing M4 did was look. *(measured 2026-10-13)* this machine has one
user-scope server in ``~/.claude.json``:

    "playwright": {"type": "stdio", "command": "npx", "args": ["@playwright/mcp@latest"]}

and a different project scope holds ``browser-use``. This repo has no ``.mcp.json``.

Two rules fall out of that, and both are enforced here rather than left to good intentions.

**Read-only.** These files decide what an assistant can reach. A tool that edits the config
which grants reach is a privilege escalation with a friendly name, so every path below is
opened for reading and nothing in this module — or anywhere in ``mcp/`` — writes to them.

**A floating version is not a pin.** The user's entry says ``@latest``, which is right for an
interactive tool and wrong for a permission policy: the tool list is what the policy is
written against, and ``@latest`` can change it between two launches of the same build. Maximus
therefore refuses to start a package-runner whose package spec floats, and says what to pin
it to. That refusal is the decision in ADR-022, made enforceable.

**A remote endpoint has no version to pin, and that gap is stated, not hidden.** Since ADR-133 an
entry can name an address instead of a program. An address has no version: what a remote server
advertises tomorrow is whatever it decides tomorrow, and no key in any file here can hold it
still. The pin rule therefore does not cover a remote server, and the guard that does is the one
in :mod:`maximus.mcp.registry` — a tool this build has never classified is never offered to the
model, whatever the server changed it into.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

log = logging.getLogger("maximus.mcp")

#: Where a spec came from. ``maximus`` means the user wrote it in Maximus's own config; the
#: others are discovered from the tooling already on the machine.
#:
#: ``browser`` is the fourth case and it is separate for a reason (ADR-035): the browser server
#: this build assembles itself, from what it measured on the machine, is the one the head/headless
#: switch can relaunch. A server with that name written by a person is theirs to launch, and the
#: switch says so instead of quietly restarting something it did not start.
Source = Literal["maximus", "claude-user", "claude-project", "browser"]

#: The transports this build speaks, and that is stated rather than silently assumed: an entry
#: on a transport that is not here is reported as a problem, not skipped, so a user is never
#: left guessing why a server they can see in their own config has no tools.
#:
#: ``streamable-http`` joined on 2026-11-01 (ADR-133). Until then this tuple was
#: ``("stdio",)`` and the registry's HTTP remotes — 207 of the first 300 entries, measured
#: 2026-10-22 — were dropped on the floor because nothing here could dial them.
SUPPORTED_TRANSPORTS = ("stdio", "streamable-http")

#: Spellings accepted for the same transport, because the ecosystem does not agree on one.
#: The registry writes ``streamable-http``, the MCP spec's older text and several clients write
#: ``http``, and Claude Desktop's own file writes ``streamableHttp``. They all mean the one
#: thing, and normalizing here is what keeps the store, the hub and the panel saying it alike.
#:
#: ``sse`` is deliberately absent. The SDK's own websocket transport says server-sent events are
#: not part of the specification and points at streamable-http instead, so an ``sse`` entry gets
#: a problem line naming the transport that replaced it rather than a silent guess.
TRANSPORT_ALIASES: Mapping[str, str] = {
    "stdio": "stdio",
    "streamable-http": "streamable-http",
    "streamablehttp": "streamable-http",
    "streamable_http": "streamable-http",
    "http": "streamable-http",
}

#: Longest URL accepted, which is the same budget a command line has (``own.ServerEntry``).
URL_MAX_LENGTH = 500

#: Header names must be a bare token; a value is a secret and is never shown back.
HEADER_NAME_MAX = 64
HEADER_VALUE_MAX = 2000
HEADERS_MAX = 16

#: Header names that would let an entry steer the transport itself rather than the request.
FORBIDDEN_HEADERS = frozenset(
    {
        "host",
        "content-length",
        "transfer-encoding",
        "connection",
        "upgrade",
        "expect",
        "mcp-session-id",
        "mcp-protocol-version",
    }
)

#: Tags that mean "whatever is current". A version is a pin only if it is a number.
FLOATING_TAGS = frozenset({"latest", "next", "beta", "alpha", "dev", "main", "master", "canary"})

#: Runners that fetch a package by name at launch. A pinned absolute path needs none of this.
PACKAGE_RUNNERS = frozenset({"npx", "npm", "pnpm", "yarn", "dlx", "bunx", "uvx", "pipx"})


@dataclass(frozen=True)
class ServerSpec:
    """One MCP server Maximus is allowed to start, as its owner configured it."""

    name: str
    command: str
    args: tuple[str, ...] = ()
    env: Mapping[str, str] = field(default_factory=dict)
    source: Source = "maximus"
    #: ``stdio`` or ``streamable-http`` — one of :data:`SUPPORTED_TRANSPORTS`, already normalized.
    #:
    #: A remote server has no command to spawn, so ``command`` is ``""`` for it and ``url`` is the
    #: whole definition. Keeping one spec type rather than two is what lets the panel's row, the
    #: store and the hub's one door keep talking about "a server" instead of two kinds of server.
    transport: str = "stdio"
    #: The endpoint, for a remote server; ``""`` for a stdio one. Validated by :func:`url_problem`
    #: at every door that accepts one, and never rewritten after that.
    url: str = ""
    #: Request headers for a remote server — where a bearer token goes.
    #:
    #: Same rule as ``env`` has always had: written to the definitions file, never sent back to the
    #: page, and only the key names appear in :meth:`describe`. A header is how a remote server
    #: authenticates, so treating its value like a command-line argument (which the panel does show)
    #: would put a secret in a text box that a screenshot of the panel reveals.
    headers: Mapping[str, str] = field(default_factory=dict)
    #: The directory the child is started in, or ``""`` for "wherever this process was".
    #:
    #: Not read from anyone's config file. No entry in ``.mcp.json``, ``~/.claude.json`` or the
    #: own-definitions file can set it, because a working directory is the one argument that
    #: decides what a relative path inside a program means, and ADR-028's rule is that it is
    #: resolved by this build and enforced by the spawn — not compared against a string. Today
    #: only :mod:`maximus.delegation` sets it, from ``[delegation].working_directory``.
    cwd: str = ""
    #: Put the child in a kill-on-close job object (``process_guard``).
    #:
    #: A delegated worker is a program with a shell in it, and ADR-028's third measurement is
    #: that a killed shell leaves no worker — so the ordinary transport close is not enough for
    #: it, and the kernel guarantee is. Other servers keep the transport close they have always
    #: had: adding every server to a job that kills on close would change the behaviour of
    #: servers this milestone did not touch.
    kernel_guard: bool = False

    def describe(self) -> dict[str, Any]:
        """What the UI and the log may show. Environment and header values are never included."""
        described = {
            "name": self.name,
            "command": self.command,
            "args": list(self.args),
            "source": self.source,
            "env_keys": sorted(self.env),
        }
        # Only present when this build chose one, so every existing reader of this mapping —
        # the panel's row, `maximus mcp`, the log — keeps the shape it has always had.
        if self.cwd:
            described["cwd"] = self.cwd
        # A stdio row is not told it is stdio: it has always been the only kind, and adding the
        # key to every row would change the shape of every row for no reader's benefit.
        if self.transport != "stdio":
            described["transport"] = self.transport
            described["url"] = self.url
            described["header_keys"] = sorted(self.headers)
        return described


@dataclass(frozen=True)
class DiscoveryReport:
    """What was found, what was refused, and where it was read from.

    ``problems`` is part of the result rather than an exception: a machine with one broken
    server entry and one good one should still get the good one's tools, and the user should
    read the reason instead of inferring it from an absent tool.
    """

    servers: tuple[ServerSpec, ...] = ()
    problems: tuple[str, ...] = ()
    read_from: tuple[str, ...] = ()
    #: Resolved to a command line and then refused because someone switched that name off.
    #:
    #: Held apart from ``servers`` rather than dropped, and apart from ``problems`` as well: a
    #: server that is off is not a broken server, and a panel that loses its row when the person
    #: clicks "turn off" leaves them with a list that no longer matches what they did. The spec
    #: travels so the row can still show the command line it is refusing to run.
    skipped: tuple[ServerSpec, ...] = ()

    def by_name(self) -> dict[str, ServerSpec]:
        return {spec.name: spec for spec in self.servers}


# --------------------------------------------------------------- the transport and its address


def normalize_transport(value: Any) -> str:
    """The canonical name of a transport spelling, or the spelling itself when it is unknown.

    Returning the unknown spelling rather than ``None`` is what lets the caller's problem line
    quote what the file actually says instead of a normalized version of it.
    """
    raw = str(value or "stdio").strip().lower().replace(" ", "")
    return TRANSPORT_ALIASES.get(raw, raw)


#: Host names that mean "this machine" without being an IP literal.
_LOOPBACK_NAMES = frozenset({"localhost", "localhost.localdomain", "ip6-localhost"})


def _is_loopback_host(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return host.rstrip(".").lower() in _LOOPBACK_NAMES


def url_problem(url: str) -> str | None:
    """Why this endpoint cannot be dialed, or ``None`` when it can.

    This is the address of the first connection this build makes to a host a person chose — the
    loopback guard in ``server/`` has always been about who may reach *us*. Five refusals, each
    naming its own fix:

    * **not http(s)** — the transport is named in the entry, so a ``ftp://`` URL is a mistake and
      saying so is better than dialing something the entry did not ask for.
    * **a credential in the URL** — ``https://user:token@host`` would be reprinted in the panel's
      row and in the log, because a URL is the one part of a remote definition the row has to
      show. A secret belongs in a header, which is never sent back to the page.
    * **cleartext to a host that is not this machine** — the header box is where a token goes, and
      over plain http that token crosses the network in the clear. Loopback http stays available,
      because that is how a local MCP server is written and it is the case that actually exists
      on a development machine.
    * **no host, or an unparseable URL** — nothing to dial.
    * **a ``{...}`` placeholder** — the registry does list templated endpoints, and a host name with
      braces in it is a shape to fill in, not an address to connect to.

    What this function cannot check is whether the host is *safe*, and it does not pretend to.
    A person typing a URL is authorizing this build to talk to that host; the standing protection
    is what happens after the connection opens — an unclassified tool is never offered.
    """
    if not url:
        return "a streamable-http server needs a url to dial"
    if len(url) > URL_MAX_LENGTH:
        return f"the url is longer than {URL_MAX_LENGTH} characters"
    if any(char.isspace() or ord(char) < 0x20 for char in url):
        return "the url contains whitespace or a control character"
    if "{" in url or "}" in url:
        # Measured 2026-11-01, straight out of the registry: a ``playwright`` search offered
        # ``https://{region}.mcp.playwright.microsoft.com/playwrightworkspaces/{workspaceId}/mcp``.
        # ``urlsplit`` parses that happily — the host is the literal string ``{region}.mcp...`` — so
        # without this the panel puts a chip on a row whose address is a **template**, and the hub
        # dials a host name with braces in it. The fix belongs to the person, so the sentence names
        # it: fill the placeholders in.
        return (
            f"the url {url!r} has a `{{...}}` placeholder in it, which is a template "
            "rather than an address — replace the braces with the values that apply to you"
        )
    try:
        parts = urlsplit(url)
        # ``.port`` is read because it is the part that raises: ``https://host:99999/`` splits
        # cleanly and only refuses when the port is asked for, and httpx would meet that later with
        # a worse sentence.
        port = parts.port
    except ValueError as exc:
        return f"the url {url!r} cannot be parsed ({exc})"
    if port == 0:
        return f"the url {url!r} names port 0, which is not an address to connect to"
    scheme = parts.scheme.lower()
    if scheme not in ("http", "https"):
        return (
            f"the url {url!r} starts with {scheme!r}; a streamable-http server is reached "
            "over http or https"
        )
    host = parts.hostname or ""
    if not host:
        return f"the url {url!r} names no host"
    if parts.username or parts.password:
        return (
            f"the url {url!r} carries a user name or password; put the credential in a header "
            "instead, where it is never shown back to the page"
        )
    if scheme == "http" and not _is_loopback_host(host):
        return (
            f"the url {url!r} is cleartext http to a host that is not this machine, so a header "
            "value sent to it travels unencrypted — use https, or a loopback url"
        )
    return None


_HEADER_NAME = re.compile(r"^[A-Za-z][A-Za-z0-9-]{0,63}$")


def headers_problem(headers: Mapping[str, str]) -> str | None:
    """Why these request headers cannot be sent, or ``None`` when they can.

    The forbidden set is not decoration. ``Host`` and ``Content-Length`` decide what the request
    *is*, and ``Mcp-Session-Id`` is how the transport addresses an existing session — a definition
    that could set them could aim one server's requests at another server's session.
    """
    if len(headers) > HEADERS_MAX:
        return f"at most {HEADERS_MAX} headers can be set"
    for key, value in headers.items():
        if not _HEADER_NAME.match(key):
            return f"header name {key!r} is not a bare token like Authorization"
        if key.lower() in FORBIDDEN_HEADERS:
            return f"header {key!r} belongs to the transport and cannot be set"
        text = str(value)
        if not text.strip():
            return f"header {key!r} has an empty value"
        if len(text) > HEADER_VALUE_MAX:
            return f"header {key!r} has a value longer than {HEADER_VALUE_MAX} characters"
        if any(ord(char) < 0x20 or ord(char) == 0x7F for char in text):
            return f"header {key!r} has a control character in its value"
    return None


# --------------------------------------------------------------------- the files on disk


def claude_user_config_path() -> Path:
    """Claude Code's user-scope config. Read-only, always.

    ``CLAUDE_CONFIG_DIR`` is honoured because that is where the tool itself looks; guessing a
    path here would be exactly the kind of assumption the brief forbids.
    """
    override = os.environ.get("CLAUDE_CONFIG_DIR")
    if override:
        return Path(override).expanduser() / ".claude.json"
    return Path.home() / ".claude.json"


def project_mcp_path(cwd: Path) -> Path:
    """A project's own ``.mcp.json``, if it has one."""
    return cwd / ".mcp.json"


def _entries(path: Path, key: str = "mcpServers") -> tuple[dict[str, Any], list[str]]:
    """Read one config file and return its server entries.

    A missing file is normal. A file that is there but unreadable or malformed is a problem
    worth naming — silently ignoring a corrupt MCP config is how "my tools disappeared"
    becomes a mystery.
    """
    try:
        raw = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}, []
    except OSError as exc:
        return {}, [f"{path}: could not be read ({exc.strerror or exc})"]

    try:
        parsed = json.loads(raw)
    except json.JSONDecodeError as exc:
        return {}, [f"{path}: not valid JSON ({exc.msg} at line {exc.lineno})"]

    if not isinstance(parsed, Mapping):
        return {}, [f"{path}: expected a JSON object at the top level"]
    servers = parsed.get(key)
    if servers is None:
        return {}, []
    if not isinstance(servers, Mapping):
        return {}, [f"{path}: {key!r} is not an object"]
    return {str(name): value for name, value in servers.items()}, []


def _spec_from_entry(
    name: str, entry: Any, source: Source, path: Path
) -> tuple[ServerSpec | None, list[str]]:
    """One entry, or the reasons it cannot be used. Never a guess."""
    problems: list[str] = []
    if not isinstance(entry, Mapping):
        return None, [f"{path}: server {name!r} is not an object"]

    transport = normalize_transport(entry.get("type") or entry.get("transport"))
    if transport not in SUPPORTED_TRANSPORTS:
        reason = (
            "; sse was dropped from the specification in favour of streamable-http"
            if transport.lower() == "sse"
            else ""
        )
        return None, [
            f"{path}: server {name!r} uses transport {transport!r}; "
            f"this build speaks {' or '.join(SUPPORTED_TRANSPORTS)}{reason}"
        ]

    if transport == "streamable-http":
        url = entry.get("url")
        if not isinstance(url, str):
            return None, [
                f"{path}: server {name!r} is a streamable-http server with no url to dial"
            ]
        problem = url_problem(url)
        if problem is not None:
            return None, [f"{path}: server {name!r}: {problem}"]
        raw_headers = entry.get("headers", {})
        if not isinstance(raw_headers, Mapping):
            return None, [f"{path}: server {name!r} has headers that are not an object"]
        headers = {str(k): str(v) for k, v in raw_headers.items()}
        problem = headers_problem(headers)
        if problem is not None:
            return None, [f"{path}: server {name!r}: {problem}"]
        return (
            ServerSpec(
                name=name,
                command="",
                source=source,
                transport=transport,
                url=url,
                headers=headers,
            ),
            problems,
        )

    command = entry.get("command")
    if not isinstance(command, str) or not command.strip():
        return None, [f"{path}: server {name!r} has no command"]

    raw_args = entry.get("args", [])
    if not isinstance(raw_args, Sequence) or isinstance(raw_args, (str, bytes)):
        return None, [f"{path}: server {name!r} has args that are not a list"]
    args = tuple(str(item) for item in raw_args)

    raw_env = entry.get("env", {})
    if not isinstance(raw_env, Mapping):
        return None, [f"{path}: server {name!r} has env that is not an object"]
    env = {str(k): str(v) for k, v in raw_env.items()}

    return ServerSpec(name=name, command=command, args=args, env=env, source=source), problems


# ------------------------------------------------------------------------ the pin policy


def runner_of(spec: ServerSpec) -> str | None:
    """The package runner this entry asks to start, or ``None`` when it asks for none.

    ``npx.CMD`` and ``npx.exe`` are the same runner — ``shutil.which`` answers that way on this
    machine, and a spec written with the suffix should be read the same way. The name is needed
    on its own because the *runner* decides what a version string means: see
    :func:`version_floats`.
    """
    runner = Path(spec.command).name.lower().removesuffix(".cmd").removesuffix(".exe")
    return runner if runner in PACKAGE_RUNNERS else None


def package_spec_of(spec: ServerSpec) -> str | None:
    """The package a runner was told to fetch, if it was told to fetch one."""
    if runner_of(spec) is None:
        return None
    return next((arg for arg in spec.args if not arg.startswith("-")), None)


#: A version is a pin only if it is one exact version. ``^0.0.83`` names a range, and the
#: range can move between two launches of the same build just as ``@latest`` can.
_RANGE_CHARS = "^~*<>|"

#: Runners that read a short version as a prefix rather than as a release. ``pkg@1.2`` means
#: "every 1.2.x" to npm, pnpm, yarn and Bun. PEP 440 reads the same three characters as one
#: exact release — ``==1.2`` matches ``1.2.0`` and not ``1.2.1`` — so whether a two-part
#: version floats is a fact about the runner, not about the tag.
_PREFIX_RUNNERS = frozenset({"npx", "npm", "pnpm", "yarn", "dlx", "bunx"})


def version_floats(tag: str, runner: str | None) -> bool:
    """Whether a version tag names something that can move between two launches.

    Three shapes get past "the first character is a digit" and still move. A range operator
    says so in its own characters (``^1.2.3``, ``~1.2``, ``>=1.0``). An x-range says it with a
    placeholder component (``1.2.x``, ``1.X``, ``1.*``), which is the spelling a person writes
    when they mean "the newest of this line" — the exact thing ADR-022 refuses. And a partial
    version says it only on the npm-family runners, which is why the runner is an argument
    rather than a guess from the tag: refusing ``uvx pkg==1.2`` would refuse a legitimate pin.

    A prerelease or build suffix is not a range. ``1.2.3rc1`` and ``1.2.3.post1`` name one
    release each, so only the numeric components before the first ``-`` are examined for
    placeholders.
    """
    if tag in FLOATING_TAGS or not tag[:1].isdigit() or any(c in tag for c in _RANGE_CHARS):
        return True
    parts = tag.split("+", 1)[0].split("-", 1)[0].split(".")
    if any(part in ("x", "X", "*") for part in parts):
        return True
    return runner in _PREFIX_RUNNERS and len(parts) < 3


def version_of(package: str) -> str | None:
    """The exact version a package spec names, or ``None`` when it names none.

    Two spellings are understood because both appear in the configs on this machine's
    tooling: npm's ``@scope/name@1.2.3`` and PEP 440's ``name==1.2.3``. Anything else —
    a bare name, a range, a tag — names nothing fixed.
    """
    if "==" in package:
        _, _, tag = package.partition("==")
        return tag.split("[", 1)[0] or None
    name, separator, tag = package.rpartition("@")
    if not separator or not name:
        return None
    return tag or None


def pin_spelling(spec: ServerSpec, package: str) -> tuple[str, str]:
    """``(separator, name)`` — how to write a new version onto this entry's package argument.

    Three shapes. A PEP 440 argument spells its pin ``name==1.2.3``. An npm argument spells it
    ``name@1.2.3``, and a scoped one keeps everything up to the *last* ``@``, which is what makes
    ``@playwright/mcp@0.0.83`` one package rather than two. And an argument with no version on it
    at all — which loads without a problem line and is only refused when the hub starts it — has no
    separator to copy, so the runner decides: ``uvx windows-mcp`` wants ``==`` and ``npx
    @playwright/mcp`` wants ``@``.

    The third shape is why this is a function rather than two lines at the call site.
    ``package[: package.rfind("@")]`` on an argument with no ``@`` answers ``windows-mc``, because
    ``rfind`` returns ``-1``, and a truncated name then parses as a perfectly good exact pin — so
    the corruption is *accepted* by the pin rule instead of refused by it. Measured 2026-10-24.
    """
    if "==" in package:
        return "==", package.split("==", 1)[0]
    if "@" in package[1:]:
        return "@", package[: package.rfind("@")]
    return ("@" if runner_of(spec) in _PREFIX_RUNNERS else "=="), package


def pin_remedy(spec: ServerSpec) -> str:
    """Where the pin goes, which is decided by whose file the entry came from.

    A server found in someone else's configuration is not ours to edit (ADR-022), so the only
    place its pin can live is ``[mcp].pins``. A definition this build owns is edited where it is
    written, and sending someone to a key that is never read for their own entry is advice that
    costs them a trip to the wrong file.
    """
    if spec.source == "maximus":
        return (
            "name an exact version in this app's own server definition, or the tool list may "
            "differ between launches"
        )
    return (
        "pin it to an exact version in [mcp].pins, or the tool list may differ between launches"
    )


def pin_problem(spec: ServerSpec) -> str | None:
    """Why this server's version is not pinned, or ``None`` if it is.

    Measured on this machine: the user's own entry is ``@playwright/mcp@latest``. Starting
    that means the tool list — and therefore the permission policy written against it — can
    change without anything in Maximus changing. The fix is not to edit the user's file; it is
    to pin in Maximus's own config, which is what ``[mcp] pins`` is for.

    One rule, called from three places: here, before a discovered server is resolved into the
    startup list; from :meth:`maximus.mcp.own.OwnServer.pin_problem`, before a definition is
    written; and from :meth:`maximus.mcp.client.McpHub.start_server`, before any session is
    opened. The last one is what makes the other two a courtesy rather than the only defence —
    the panel can hand a command line to the hub mid-session without passing through discovery
    at all, and a file edited by hand since startup is not covered by the check that ran when
    the entry was first added.
    """
    package = package_spec_of(spec)
    if package is None:
        return None
    tag = version_of(package)
    if tag is None:
        return f"{spec.name}: {package!r} names no exact version — {pin_remedy(spec)}"
    if version_floats(tag, runner_of(spec)):
        return f"{spec.name}: {package!r} floats on the version {tag!r} — {pin_remedy(spec)}"
    return None


def apply_pin(spec: ServerSpec, pins: Mapping[str, str]) -> ServerSpec:
    """Replace a runner's package spec with the pinned one from Maximus's config.

    The user's file is never touched; the pin lives here, where it can be read and audited.
    """
    wanted = pins.get(spec.name)
    package = package_spec_of(spec)
    if wanted is None or package is None:
        return spec
    args = tuple(wanted if arg == package else arg for arg in spec.args)
    log.info("mcp: pinning %s to %s (its own config says %s)", spec.name, wanted, package)
    # ``replace``, not a reconstruction. The old call spelled out five fields by hand and quietly
    # dropped the other five — including ``cwd`` and ``kernel_guard``, the two that carry process
    # supervision — so pinning a row that had a working directory or an orphan guard moved both
    # into the file without saying so (ADR-028's guard is a property of the row, not of the pin).
    return replace(spec, args=args)


# ------------------------------------------------------------------------- the discovery


def discover(
    *,
    enabled: Sequence[str] = (),
    pins: Mapping[str, str] | None = None,
    own_servers: Sequence[Mapping[str, Any]] = (),
    cwd: Path | None = None,
    user_config: Path | None = None,
    disabled: Collection[str] = (),
) -> DiscoveryReport:
    """Resolve the servers this build may start.

    ``enabled`` names them. Nothing is started because it was merely *found*: a machine that
    has a server configured for another tool does not have it configured for this assistant.

    ``disabled`` vetoes names, and it is checked **before** the pin rule. The order matters more
    than it looks: a switched-off server that also floats would otherwise be reported as a
    version problem, and the person who just clicked "turn off" would read a complaint about
    something they are not asking this build to start. Refusing it by name first is the honest
    answer, and it keeps the row showing the command line it is not running.
    """
    pins = pins or {}
    working_dir = cwd or Path.cwd()
    user_path = user_config if user_config is not None else claude_user_config_path()

    found: dict[str, tuple[ServerSpec, Source]] = {}
    problems: list[str] = []
    read_from: list[str] = []

    # Maximus's own entries win, so a user can override a discovered one without editing
    # anyone else's configuration.
    for entry in own_servers:
        name = str(entry.get("name") or "")
        if not name:
            problems.append("[mcp].servers: an entry has no name")
            continue
        spec, entry_problems = _spec_from_entry(name, entry, "maximus", Path("config.toml"))
        problems.extend(entry_problems)
        if spec is not None:
            found[name] = (spec, "maximus")

    sources: tuple[tuple[Path, Source], ...] = (
        (project_mcp_path(working_dir), "claude-project"),
        (user_path, "claude-user"),
    )
    for path, source in sources:
        entries, file_problems = _entries(path)
        problems.extend(file_problems)
        if path.is_file():
            read_from.append(str(path))
        for name, entry in entries.items():
            if name in found:
                continue
            spec, entry_problems = _spec_from_entry(name, entry, source, path)
            problems.extend(entry_problems)
            if spec is not None:
                found[name] = (spec, source)

    servers: list[ServerSpec] = []
    skipped: list[ServerSpec] = []
    for name in enabled:
        if name not in found:
            known = ", ".join(sorted(found)) or "none"
            problems.append(
                f"[mcp].enabled names {name!r}, which no configuration on this machine "
                f"defines (known: {known})"
            )
            continue
        spec = apply_pin(found[name][0], pins)
        if name in disabled:
            skipped.append(spec)
            continue
        problem = pin_problem(spec)
        if problem is not None:
            problems.append(problem)
            continue
        servers.append(spec)

    return DiscoveryReport(
        servers=tuple(servers),
        problems=tuple(problems),
        read_from=tuple(read_from),
        skipped=tuple(skipped),
    )
