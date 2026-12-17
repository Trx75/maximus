"""Looking a tool server up in the public MCP registry, and what a hit becomes here.

ADR-082. The ask was a search: *"I would like to let the user to search for mcp server that fits
his needs and maybe do a direct install of MCP from the tools panels."* What this module does is
the half of that anyone can get wrong quietly — read the registry, decide what this build could
actually start, and turn the survivor into a command line. It never writes anything. The person
reads the command line and presses the existing **add server** button, which goes through the
existing ``mcp.add`` path with its existing pin rule. A search result is a suggestion, not an
install.

Four rules, all enforced here rather than left to the panel.

**The registry's address is a constant.** ``REGISTRY_ORIGIN`` is not a setting and not a field on
any command. Every other outbound address in this build belongs to a subsystem the operator
configured — the inference engine, the speech engines — and a search box that could be pointed
anywhere would turn a search into a connection nobody reviewed. What is fetched is metadata, over
HTTPS, from one host, with redirects refused rather than followed.

That paragraph was written when this build dialled nothing a person had typed. It no longer is that
build: ADR-133 let a tool server be an address, so a user-dialled outbound connection does exist
now, and the reason the registry origin stays a constant is the difference between the two paths. A
search result is read by this process and shown to a person; a remote server is *connected to*, and
what stands at that door is ``mcp.add`` (a human command the model cannot reach),
``discovery.url_problem`` (cleartext to a remote host, and a credential inside a url, both refused)
and classification (a tool this build has never seen is never offered). The search itself still
talks to one host and no other.

**What this build can act on is decided here, by transport.** The registry describes servers
reachable over ``streamable-http`` and ``sse`` as well as stdio, and a hit is only worth showing if
``mcp/discovery.py`` could take the definition. Measured on 2026-10-22 over the first 300 entries in
the registry's own order: **207 of them carry no package at all** — they are remote HTTP servers —
and only 76 carry a package. Until 2026-11-01 those 207 were dropped, because this build spoke stdio
only. Since ADR-133 it speaks ``streamable-http`` as well, so a remote entry is listed with its url
on the row and its ``use this`` chip filling the other form. What is still dropped is an entry
offering neither: an ``oci`` image with no stdio package, or an ``sse`` endpoint.

The line drawn is transport, not runner. A server with a stdio package this build has no runner for
— an ``oci`` image — is kept and says so on its row, because the person can write the ``docker``
line themselves; that is a sentence, not a dead end. A remote entry is kept with whatever url the
registry gives, and the url rule (``discovery.url_problem``) prints its refusal on the row rather
than silently dropping a server whose address happens to be cleartext.

**A registry string is data, never a command line.** Every value that reaches a candidate row is
cleaned (control characters refused, lengths capped), the runner has to be one this build already
treats as a package runner, and the finished candidate is put through the *store's own* pin check
— :meth:`maximus.mcp.own.OwnServer.pin_problem` — rather than through a second rule written here.
A hit whose arguments the pin rule would refuse is still shown, with that refusal printed on it,
because the person can fix the line in the form; hiding it would be this build deciding that a
server it has not run is not worth the person's time.

**Nothing here is a permission.** A hit says a package exists at a version. It does not say the
package is safe: the registry verifies namespace ownership at publish time and hosts no artifacts,
and of the 76 packages in that sample **none carried a ``fileSha256``**. The tools a new server
advertises stay unclassified, and an unclassified tool is not offered — see
``mcp/registry.py`` and ``permissions/policy.py``.
"""

from __future__ import annotations

import logging
import re
import time
from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, replace
from typing import Any

import httpx

from .discovery import PACKAGE_RUNNERS, URL_MAX_LENGTH, normalize_transport, url_problem
from .own import OwnServer

log = logging.getLogger("maximus.mcp")

#: The transports a **package** may name. This is narrower than ``discovery.SUPPORTED_TRANSPORTS``,
#: and the difference is not an oversight: a package is a program this build would start and then
#: speak to over a pipe, so stdio is the only thing a package can be reached by here. A package that
#: declares ``streamable-http`` is a process that would sit serving HTTP on a port this build has no
#: way to learn — starting it and then having nowhere to connect is worse than dropping it, and the
#: count says it was dropped. A *remote* entry is the one that can be streamable-http, because there
#: the address is in the entry (``_remote_hit``). ADR-133 did not change this line; it changed which
#: side of the entry the transport lives on.
PACKAGE_TRANSPORTS = ("stdio",)

#: The only host this module will contact, and the only path on it. Not configurable, for the
#: reason in the module docstring: the alternative is a setting that points this process at
#: whatever address a person types, on a machine where nothing else guards the outbound side.
REGISTRY_ORIGIN = "https://registry.modelcontextprotocol.io"
LIST_PATH = "/v0/servers"

#: Measured against the live service on 2026-10-22. An unfiltered page answers in **0.70 s**; a
#: ``search`` is a different matter — 3.2 s for ``weather``, 3.2 s for ``sqlite``, 3.8 s for
#: ``memory``, 8.1 s for ``calendar``, 16.6 s and 24.9 s for ``filesystem`` at ``limit=100`` on
#: two runs, 17.2 s and 24.9 s for ``github``, 50.5 s for ``github`` at ``limit=20``, and one
#: ``filesystem`` request that never answered and was cut off at 60 s. The budget below is
#: therefore generous rather than tight: a 5-second budget would refuse most real searches, and
#: the panel says the wait is expected instead of pretending the service is quick.
#:
#: Raised from 30 s to 60 s on 2026-10-22, on the distribution above rather than on a hunch: 30 s
#: refused searches that were inside the measured range, since ``github`` at ``limit=20`` answered
#: at 50.5 s and the same ``github`` phrase stopped at **30.6 s** in one run and answered at
#: **28.0 s** in another minutes apart. What the raise does not buy is stated rather than assumed:
#: the ``filesystem`` request that never answered will not answer at 60 s either, and 60 s is now
#: the same ceiling that measurement used, so nothing slower than it is known to exist or not to.
SEARCH_TIMEOUT_S = 60.0
CONNECT_TIMEOUT_S = 5.0

#: The registry returns *every version of every match*, so a page is not a list of servers.
#: Measured: ``search=filesystem&limit=100`` gave 100 entries for **10** distinct servers, and the
#: 300-entry sample held 152 servers across 1-22 versions each. The page is wide so that the
#: distinct servers survive the version inflation; what is *shown* is capped separately.
PAGE_LIMIT = 100
MAX_HITS = 12

#: A second search for the same term should not cost another 17 seconds of a service this slow,
#: and a lookup older than this is not worth reusing — the registry is preview software whose
#: documentation says data may be reset before general availability. Failures are not cached.
CACHE_TTL_S = 600.0
CACHE_MAX = 32

#: Display ceilings. ``ServerEntry`` refuses a note longer than 300 characters and a command
#: longer than 500, and a shipped default whose note is too long does not fail loudly — it is
#: skipped by ``load()`` and the row disappears. So the caps are applied here, where a hit can
#: say what was cut, rather than at the store, where the answer is a refusal after the fact.
DESCRIPTION_CHARS = 300
NOTE_CHARS = 300
ARG_CHARS = 500
MAX_ARGS = 40
ENV_DESCRIPTION_CHARS = 200

#: Registry package types this build can start, and what starts them. ``oci`` is deliberately
#: absent: an OCI package's identifier is an image reference with the tag inside it and no
#: ``version`` field (measured: ``ghcr.io/apithreshold/apithreshold:0.1.0``, ``version=None``),
#: which is not a shape a package runner — or the pin rule — can read. Such a hit is shown with
#: the reason, and the person can write the ``docker`` line themselves.
RUNNERS: Mapping[str, str] = {"npm": "npx", "pypi": "uvx"}

#: A registry entry whose "package" is a whole **``.mcpb`` bundle file** rather than something a
#: runner fetches (ADR-154). Measured against the live service on 2026-11-07: 73 of the 6000
#: entries, each with ``identifier`` the https URL of the file in a GitHub release, ``fileSha256``
#: the digest of those bytes, and ``transport.type`` stdio. It has no runner because the answer to
#: "what starts it" is inside the file — the manifest's own ``mcp_config``.
MCPB_TYPE = "mcpb"

#: The registry publishes this digest for an ``mcpb`` entry. A digest is integrity, never trust —
#: the header of ``mcp/bundles.py`` says why in full — and one that is not 64 hex characters is
#: simply not carried rather than half-believed.
_SHA256 = re.compile(r"^[0-9a-f]{64}$")

#: The key the registry's own metadata lives under, and the two fields of it this build reads.
_OFFICIAL = "io.modelcontextprotocol.registry/official"

_NAME_CHARS = re.compile(r"[^a-z0-9_-]+")
_CONTROL = re.compile(r"[\x00-\x1f\x7f]")
#: An environment variable name that is not this is not a variable, and writing it into the
#: definitions file would hand the child process a key it can never read.
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


@dataclass(frozen=True)
class CatalogEnv:
    """One environment variable the package says it wants — its name, never a value.

    ``default`` is the registry's own suggested value, carried for display only. It is never
    written into a row: an environment value is the one thing in this file that reaches a process
    with power, and a default that arrived over the network from someone else's metadata is not
    this build's choice to make.
    """

    name: str
    required: bool = False
    secret: bool = False
    description: str = ""
    default: str = ""


@dataclass(frozen=True)
class CatalogHit:
    """One server the registry describes, as far as this build is able to trust it.

    ``server_name``/``command``/``args``/``env`` are the *draft* row the panel puts in the add
    form. ``problem`` is empty when this build would accept that draft and is the store's own
    refusal sentence when it would not; ``needs`` names what only the person can supply.
    """

    registry_name: str
    title: str
    version: str
    description: str = ""
    status: str = ""
    repository: str = ""
    registry_type: str = ""
    identifier: str = ""
    server_name: str = ""
    command: str = ""
    args: tuple[str, ...] = ()
    #: Which of the panel's two forms this hit fills: a package hit prefills the command line, a
    #: remote hit prefills the url (ADR-133).
    transport: str = "stdio"
    #: The endpoint a remote entry advertises, straight from its ``remotes`` array. Whether this
    #: build would accept it is :attr:`problem`'s business, printed on the row before anyone presses
    #: anything.
    url: str = ""
    #: An ``mcpb`` hit's installable file: the URL the registry names and the digest it publishes
    #: for those bytes (ADR-154). Empty for every other kind of hit; the panel draws its *install
    #: bundle* button from exactly these two fields and sends them back on the wire unchanged,
    #: which is what lets the backend re-check the digest before a byte is unpacked.
    bundle_url: str = ""
    bundle_sha256: str = ""
    env: tuple[CatalogEnv, ...] = ()
    needs: tuple[str, ...] = ()
    note: str = ""
    problem: str = ""
    name_taken: bool = False

    def command_line(self) -> str:
        """The line the form would be filled with, or empty when this build cannot name one.

        Empty is not a missing value; it is the answer, and :attr:`problem` is the sentence that
        goes with it. Printing the bare arguments under no command would read like a line the
        person could paste. A remote hit has no command line at all — its row shows :attr:`url`.
        """
        if not self.command:
            return ""
        return " ".join((self.command, *self.args)).strip()


@dataclass(frozen=True)
class CatalogResult:
    """One lookup: what came back, what was left out, and what it cost.

    ``error`` is empty on a successful lookup and one of ``empty``/``timeout``/``unreachable``/
    ``http``/``malformed`` otherwise. Those are separate sentences in the panel because "no server
    matched" and "the registry did not answer" are different things to act on — the same rule
    ADR-075 applies to a tool server that never came up.
    """

    query: str
    hits: tuple[CatalogHit, ...] = ()
    error: str = ""
    detail: str = ""
    took_ms: float = 0.0
    #: Entries the registry returned, distinct servers among them, servers this build left out
    #: because it cannot start them, and hits it actually sent. All four, because the honest
    #: sentence needs all four: "100 entries, 10 servers, 4 of them servers this build cannot
    #: start, 6 shown".
    #:
    #: The fifth is here because the four stopped adding up on 2026-11-01, and a probe noticed
    #: (ADR-134). ``shown`` is capped at :data:`MAX_HITS`, and until ADR-133 the cap never bit: a
    #: search that matched 10 servers had 9 of them dropped for carrying no package, so
    #: ``distinct == dropped + shown`` held by accident. Once a remote entry became a row, a phrase
    #: like ``github`` answered **27 servers, 0 left out, 12 shown** — 15 servers counted nowhere.
    #: ``capped`` is those 15: neither left out nor shown, and the panel says so instead of printing
    #: three numbers that look like they reconcile.
    seen: int = 0
    distinct: int = 0
    dropped: int = 0
    shown: int = 0
    capped: int = 0
    #: How old this answer is. ``0.0`` means the registry was asked just now; anything else means
    #: the answer came from the cache, and the panel says so rather than re-measuring the claim.
    age_s: float = 0.0


def _clean(value: Any, limit: int) -> str:
    """A registry string, made safe to put in a sentence or a field. Control characters lose it."""
    text = "" if value is None else str(value)
    if _CONTROL.search(text):
        return ""
    return text.strip()[:limit]


def server_name_for(registry_name: str) -> str:
    """The row name this build would give a registry entry.

    The registry's own names are reverse-DNS with exactly one slash (measured: 152 of 152 in the
    sample), so the part after the slash is the readable half — ``ac.tandem/docs-mcp`` gives
    ``docs-mcp``. It is slugged to the store's own rule (``own.py``'s ``_NAME``) rather than to a
    copy of it. Two namespaces can publish the same tail — ``/mcp`` alone appears several times in
    the sample — which is what :attr:`CatalogHit.name_taken` is for: the panel says the name is
    taken and the person changes it in the form.
    """
    tail = str(registry_name).rpartition("/")[2]
    slug = _NAME_CHARS.sub("-", tail.strip().lower()).strip("-_")[:64]
    return slug.strip("-_")


def _package_spec(registry_type: str, identifier: str, version: str) -> str:
    """The package, pinned, in the spelling that runner expects.

    npm writes ``@scope/name@1.2.3`` and PEP 440 writes ``name==1.2.3``; ``discovery.version_of``
    reads both spellings and refuses anything else. The registry's own schema already rejects a
    version range ("``^1.2.3``, ``~1.2.3``, ``>=1.2.3``"), so a version that got published is an
    exact one — the registry and this build's pin rule agree, which is worth saying because it is
    the one place they could have disagreed.
    """
    if not identifier or not version:
        return ""
    if registry_type == "npm":
        return f"{identifier}@{version}"
    if registry_type == "pypi":
        return f"{identifier}=={version}"
    return ""


def _argument(value: Any) -> str:
    """One argument from the registry's own description of how to start the package."""
    return _clean(value, ARG_CHARS)


def _transport_type(package: Mapping[str, Any]) -> str:
    """The transport a package says it speaks.

    Measured on 2026-10-22: all 76 packages in the sample named ``stdio`` outright, so the missing
    case is one the sample never showed. It is treated as stdio, because a package that bothers to
    describe how to start it is a local one; the servers that are not local carry no package at all
    and are read from ``remotes`` instead (``_remote_hit``).
    """
    transport = package.get("transport")
    if not isinstance(transport, Mapping):
        return "stdio"
    return str(transport.get("type") or "stdio")


def _status_of(entry: Any) -> str:
    """``active`` or ``deprecated``, from the registry's own ``_meta`` extension."""
    meta = entry.get("_meta")
    official = meta.get(_OFFICIAL, {}) if isinstance(meta, Mapping) else {}
    return _clean(official.get("status") if isinstance(official, Mapping) else "", 32)


def _repository_of(server: Mapping[str, Any]) -> str:
    repository = server.get("repository")
    return _clean(repository.get("url") if isinstance(repository, Mapping) else "", 300)


def hit_from_entry(entry: Any) -> CatalogHit | None:
    """One registry entry, or ``None`` when this build could do nothing with what it describes.

    ``None`` is the filter the ask asked for, and what it means moved on 2026-11-01 (ADR-133). It
    used to be "no package on a stdio transport", which dropped the majority of the registry:
    measured on 2026-10-22, 207 of the first 300 entries carry no package at all and name only HTTP
    remotes. This build can dial one of those now, so an entry offering a ``streamable-http`` remote
    is a hit with a url on its row. What ``None`` means today is an entry offering *neither* half —
    no package this build could start and no remote on a transport it speaks — which is what the
    same measurement found in 17 entries. Dropped servers are counted and said out loud in the panel
    rather than shown as a row that could not start.
    """
    if not isinstance(entry, Mapping):
        return None
    server = entry.get("server")
    if not isinstance(server, Mapping):
        return None
    registry_name = _clean(server.get("name"), 200)
    if not registry_name:
        return None

    stdio = [
        pkg
        for pkg in (server.get("packages") or ())
        if isinstance(pkg, Mapping)
        and normalize_transport(_transport_type(pkg)) in PACKAGE_TRANSPORTS
    ]
    remotes = [
        remote
        for remote in (server.get("remotes") or ())
        if isinstance(remote, Mapping) and _clean(remote.get("url"), URL_MAX_LENGTH)
    ]
    if not stdio:
        return _remote_hit(entry, server, registry_name, remotes)
    # A package this build has a runner for wins; otherwise the first stdio one is kept so the row
    # can say *why* it cannot be started rather than being missing.
    package = next(
        (pkg for pkg in stdio if str(pkg.get("registryType") or "") in RUNNERS), stdio[0]
    )

    registry_type = str(package.get("registryType") or "")
    identifier = _clean(package.get("identifier"), 200)
    version = _clean(package.get("version"), 64) or _clean(server.get("version"), 64)
    hint = _clean(package.get("runtimeHint"), 64)
    needs: list[str] = []
    problems: list[str] = []

    bundle_url = ""
    bundle_sha256 = ""
    if registry_type == MCPB_TYPE:
        # The two fields the panel's *install bundle* button is built from, and the only reading
        # this module does of them: the URL must be one ``fetch_bundle`` could answer to (https,
        # every hop — it checks that again at fetch time), and the digest must be one it could
        # compare. Anything else and the hit carries no button; it stays the hand-type row it was
        # before ADR-154, with the same honest problem line.
        bundle_url = _clean(package.get("identifier"), URL_MAX_LENGTH)
        if not bundle_url.startswith("https://"):
            bundle_url = ""
        else:
            digest = str(package.get("fileSha256") or "").strip().lower()
            bundle_sha256 = digest if _SHA256.fullmatch(digest) else ""

    if hint:
        command = hint if hint in PACKAGE_RUNNERS else ""
        if not command:
            problems.append(
                f"the registry says {hint!r} starts it, which this build does not treat as a "
                "package runner — the command line below is what this build would have to be told"
            )
    else:
        command = RUNNERS.get(registry_type, "")
        if registry_type == MCPB_TYPE:
            # Not a refusal, and not a runner-less dead end either since ADR-154: the answer to
            # "what starts it" is the manifest inside the file, and this build reads that. There
            # is still no command line to prefill — a bundle's command is decided by its manifest,
            # against this machine's runtimes, only at install time — so the row says what to
            # press instead of what to type.
            problems.append(
                "this is an MCP Bundle (.mcpb) file: there is no command line to prefill, its "
                "manifest decides that at install time — press install bundle"
                if bundle_url
                else "this is an MCP Bundle (.mcpb) file, but the registry names no https file "
                "URL for it, and this build fetches bundles over https only"
            )
        elif not command:
            problems.append(
                f"this build has no runner for a package of type {registry_type or 'unknown'}, "
                "so the command line has to be written by hand"
            )
        elif identifier:
            needs.append(
                f"{command} was guessed for this {registry_type} package — the registry named "
                "no runner"
            )

    spec = _package_spec(registry_type, identifier, version)
    if identifier and spec == "" and registry_type in RUNNERS:
        # No exact version means no line this build's own pin rule would accept, so there is
        # nothing to prefill. Measured on 2026-10-22: the registry's schema rejects a version
        # range at publish time, and 0 of the 76 packages in the sample were missing one — this
        # is the branch the sample never showed.
        command = ""
        problems.append(
            "the package names no exact version, so there is no command line this build's own "
            "pin rule would accept"
        )

    # The order is not cosmetic. ``discovery.package_spec_of`` reads the *first argument that does
    # not start with a dash* as the package, and that is the argument the pin rule checks — so the
    # pinned spec has to be that argument, whatever runtime arguments the registry listed first.
    args: list[str] = []
    placed = False
    for raw in package.get("runtimeArguments") or ():
        value = _argument(raw.get("value") if isinstance(raw, Mapping) else raw)
        if not value:
            continue
        if not placed and not value.startswith("-"):
            if spec:
                args.append(spec)
            placed = True
        args.append(value)
    if not placed and spec:
        args.append(spec)

    for raw in package.get("packageArguments") or ():
        if not isinstance(raw, Mapping):
            continue
        value = _argument(raw.get("value"))
        name = _argument(raw.get("name"))
        token = value or name
        if not token:
            continue
        if "{" in token:
            needs.append(f"{token} is a placeholder the registry left unfilled")
        args.append(token)
        if not value and raw.get("isRequired"):
            needs.append(f"{name} is required by the package and needs a value")

    if len(args) > MAX_ARGS:
        problems.append(f"the registry listed {len(args)} arguments; only {MAX_ARGS} are shown")
        args = args[:MAX_ARGS]

    env: list[CatalogEnv] = []
    for raw in package.get("environmentVariables") or ():
        if not isinstance(raw, Mapping):
            continue
        key = str(raw.get("name") or "").strip()
        if not _ENV_NAME.match(key):
            if key:
                needs.append(f"{key!r} is not a usable environment variable name")
            continue
        env.append(
            CatalogEnv(
                name=key,
                required=bool(raw.get("isRequired")),
                secret=bool(raw.get("isSecret")),
                description=_clean(raw.get("description"), ENV_DESCRIPTION_CHARS),
                default=_clean(raw.get("default"), 120),
            )
        )
    for item in env:
        if item.required:
            needs.append(f"{item.name} is required by the package")

    server_name = server_name_for(registry_name)
    if not server_name:
        problems.append("this entry's name does not give a usable server name — type one")

    note = _note(registry_name, version, registry_type, str(server.get("repository") or ""))
    candidate = OwnServer(
        name=server_name or "registry-server",
        command=command,
        args=tuple(args),
        env={},
        enabled=False,
        note=note,
    )
    # The store's own rule, not a second version of it: if this draft would be refused when the
    # person presses `add server`, say so on the hit now, in the store's own words.
    pin = candidate.pin_problem() if command else ""
    if pin:
        problems.append(pin)

    return CatalogHit(
        registry_name=registry_name,
        title=_clean(server.get("title"), 120) or server_name or registry_name,
        version=version,
        description=_clean(server.get("description"), DESCRIPTION_CHARS),
        status=_status_of(entry),
        repository=_repository_of(server),
        registry_type=registry_type,
        identifier=identifier,
        server_name=server_name,
        command=command,
        args=tuple(args),
        env=tuple(env),
        needs=tuple(needs),
        note=note,
        problem="; ".join(problems),
        bundle_url=bundle_url,
        bundle_sha256=bundle_sha256,
    )


def _remote_hit(
    entry: Any, server: Mapping[str, Any], registry_name: str, remotes: list[Mapping[str, Any]]
) -> CatalogHit | None:
    """An entry that offers an address instead of a package (ADR-133).

    The publisher orders ``remotes``, so the first one on a transport this build speaks is the one
    it would dial. An entry offering only ``sse`` returns ``None`` and is counted as dropped: the
    SDK's own websocket transport says server-sent events are not part of the specification and
    points at streamable-http instead, so a row that could never connect is exactly the dead end
    this module's docstring refuses to show.

    The url is not cleaned into something safe — it is cleaned into something *short and printable*,
    the same rule every other registry string gets — and then it goes through the store's own
    :func:`discovery.url_problem`, whose sentence is printed on the row. A cleartext remote url is
    shown with that refusal rather than hidden, for the reason a floating package is shown with
    its: the person can act on a row that tells them what is wrong.
    """
    wanted = [
        remote
        for remote in remotes
        if normalize_transport(remote.get("type")) == "streamable-http"
    ]
    if not wanted:
        return None
    url = _clean(wanted[0].get("url"), URL_MAX_LENGTH)
    server_name = server_name_for(registry_name)
    version = _clean(server.get("version"), 64)
    repository = _repository_of(server)
    host = ""
    match = re.match(r"^[a-z+]+://([^/]+)", url) if url else None
    if match:
        host = match[1]
    note = f"from the MCP registry as {registry_name}"
    if version:
        note += f" at {version}"
    note += f" (remote streamable-http server, {host})" if host else " (a remote server)"
    problems: list[str] = []
    if not server_name:
        problems.append("this entry's name does not give a usable server name — type one")
    refusal = url_problem(url)
    if refusal:
        problems.append(refusal)
    return CatalogHit(
        registry_name=registry_name,
        title=_clean(server.get("title"), 120) or server_name or registry_name,
        version=version,
        description=_clean(server.get("description"), DESCRIPTION_CHARS),
        status=_status_of(entry),
        repository=repository,
        server_name=server_name,
        transport="streamable-http",
        url=url,
        needs=(
            "this is a server running somewhere else: if it asks for a token that goes in the "
            "headers box, and the registry does not say what it asks for",
        ),
        note=note[:NOTE_CHARS],
        problem="; ".join(problems),
    )


def _note(registry_name: str, version: str, registry_type: str, repository: str) -> str:
    """Provenance, in the one field of a definition that is allowed to be wrong.

    Capped at the store's own ceiling on purpose: a note that is too long is not rejected loudly,
    it is dropped by ``load()`` with a problem line and the row vanishes from the panel.
    """
    host = ""
    match = re.match(r"^[a-z+]+://([^/]+)", repository.strip()) if repository.strip() else None
    if match:
        host = match[1]
    parts = [f"from the MCP registry as {registry_name}"]
    if version:
        parts.append(f"at {version}")
    if registry_type:
        parts.append(f"({registry_type} package")
        parts.append(f", {host})" if host else ")")
    elif host:
        parts.append(f"(from {host})")
    return "".join(parts)[:NOTE_CHARS]


def digest(entries: Any) -> tuple[tuple[CatalogHit, ...], int, int, int]:
    """Group, filter and rank a page of entries: hits, entries seen, servers seen, servers dropped.

    The registry answers a search with every version of every match, so the entries are grouped by
    registry name and one version per name is kept — the one its own metadata calls ``isLatest``,
    or failing that the one with the newest ``publishedAt``, or failing that the first seen. The
    registry's own ``latest_only`` parameter was measured against this deployment and does nothing
    (``search=filesystem&limit=100`` returned an identical 100 entries with and without it), so
    the grouping has to happen here.
    """
    if not isinstance(entries, list):
        return (), 0, 0, 0
    best: dict[str, tuple[tuple[Any, ...], Any]] = {}
    for entry in entries:
        server = entry.get("server") if isinstance(entry, Mapping) else None
        if not isinstance(server, Mapping):
            continue
        name = _clean(server.get("name"), 200)
        if not name:
            continue
        meta = entry.get("_meta") if isinstance(entry, Mapping) else None
        official = meta.get(_OFFICIAL, {}) if isinstance(meta, Mapping) else {}
        latest = bool(official.get("isLatest")) if isinstance(official, Mapping) else False
        published = str(official.get("publishedAt") or "") if isinstance(official, Mapping) else ""
        rank = (latest, published)
        if name not in best or rank > best[name][0]:
            best[name] = (rank, entry)

    hits: list[CatalogHit] = []
    for _name, (_rank, entry) in best.items():
        hit = hit_from_entry(entry)
        if hit is not None:
            hits.append(hit)
    # Active before deprecated, then by registry name so the same query gives the same order.
    hits.sort(key=lambda hit: (hit.status == "deprecated", hit.registry_name))
    return tuple(hits), len(entries), len(best), len(best) - len(hits)


class RegistryCatalog:
    """The one place this process asks the registry anything.

    Held by the launcher and handed to the socket, the way the other outbound seams are held, so
    there is one address, one timeout and one cache rather than one per window.
    """

    def __init__(
        self,
        *,
        client: httpx.AsyncClient | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._client = client
        self._clock = clock
        self._cache: dict[str, tuple[float, CatalogResult]] = {}

    async def lookup(self, query: str, *, known_names: Collection[str] = ()) -> CatalogResult:
        """Search, filter, and mark the hits whose name this build has already used.

        ``known_names`` is read from the definitions store at call time rather than cached with
        the answer: whether ``docs-mcp`` is free is a fact about this machine right now, not a
        fact about the registry ten minutes ago.
        """
        cleaned = query.strip()
        if not cleaned:
            return CatalogResult(query="", error="empty", detail="no search term was given")

        key = cleaned.lower()
        now = self._clock()
        cached = self._cache.get(key)
        if cached is not None and now - cached[0] < CACHE_TTL_S:
            return _stamp(cached[1], known_names, age_s=round(now - cached[0], 1))

        result = await self._fetch(cleaned)
        if result.error == "":
            if len(self._cache) >= CACHE_MAX:
                # Oldest first, which is what a dict gives for free: insertion order is arrival
                # order, and the arrival order of a cache keyed by arrival time *is* age order.
                self._cache.pop(next(iter(self._cache)))
            self._cache[key] = (self._clock(), result)
        return _stamp(result, known_names)

    async def _fetch(self, query: str) -> CatalogResult:
        started = self._clock()
        borrowed = self._client is not None
        client = self._client or httpx.AsyncClient(
            timeout=httpx.Timeout(SEARCH_TIMEOUT_S, connect=CONNECT_TIMEOUT_S, write=10.0),
            headers={"accept": "application/json"},
            # Refused rather than followed: a redirect is how a constant origin stops being one.
            follow_redirects=False,
        )
        try:
            response = await client.get(
                f"{REGISTRY_ORIGIN}{LIST_PATH}", params={"search": query, "limit": PAGE_LIMIT}
            )
        except httpx.TimeoutException as exc:
            return self._failed(query, "timeout", type(exc).__name__, started)
        except httpx.HTTPError as exc:
            return self._failed(query, "unreachable", type(exc).__name__, started)
        finally:
            if not borrowed:
                await client.aclose()

        if response.status_code != 200:
            return self._failed(query, "http", f"HTTP {response.status_code}", started)
        try:
            body = response.json()
        except ValueError as exc:
            return self._failed(query, "malformed", type(exc).__name__, started)
        if not isinstance(body, Mapping) or not isinstance(body.get("servers"), list):
            return self._failed(query, "malformed", "the answer has no `servers` list", started)

        hits, seen, distinct, dropped = digest(body["servers"])
        return CatalogResult(
            query=query,
            hits=hits[:MAX_HITS],
            took_ms=round((self._clock() - started) * 1000.0, 1),
            seen=seen,
            distinct=distinct,
            dropped=dropped,
            shown=min(len(hits), MAX_HITS),
            # Counted here rather than derived in the panel, because the panel cannot: it receives
            # the truncated list and has no way to know how many survivors the cap cut.
            capped=max(0, len(hits) - MAX_HITS),
        )

    def _failed(self, query: str, error: str, detail: str, started: float) -> CatalogResult:
        log.warning("mcp registry: %s while searching for %r (%s)", error, query, detail)
        return CatalogResult(
            query=query,
            error=error,
            detail=detail,
            took_ms=round((self._clock() - started) * 1000.0, 1),
        )


def _stamp(
    result: CatalogResult, known_names: Collection[str], *, age_s: float = 0.0
) -> CatalogResult:
    """Mark the hits whose name this build already uses, and how old this answer is."""
    taken = {name.lower() for name in known_names}
    return replace(
        result,
        age_s=age_s,
        hits=tuple(
            replace(hit, name_taken=hit.server_name.lower() in taken) for hit in result.hits
        ),
    )
