"""The tool servers Maximus owns: a file the user can edit, and the rules around editing it.

ADR-022 was written when the only MCP servers on this machine belonged to someone else, and the
rule then was "read their configuration, never write it". That rule still holds — nothing in
this file opens ``~/.claude.json`` or ``.mcp.json`` for writing, and ``mcp/discovery.py`` still
refuses a floating version. What was missing is the other half: a person who wants to give this
assistant a *new* tool server had nowhere to say so except by editing a file that belongs to
another tool. This is that somewhere else.

Three rules, all enforced rather than described:

**One file, Maximus's own.** ``<data dir>/mcp_servers.json``, written atomically the way
``settings.json`` is. A hand-edit is welcome — the format is the same shape as the standard
``mcpServers`` object, so an entry can be copied straight between tools — and a corrupt file is
reported and skipped rather than taking every other server with it. When the *whole* file cannot
be parsed, that report now also stops the write path: memory holding older rows would otherwise
overwrite the person's unparseable hand-edit on the next panel click, so every change is refused
until the file parses again (2026-11-12 audit).

The file holds six keys: ``servers``, the definitions; ``disabled``, the names this build must not
start; ``dismissed``, the names it must neither start nor list; ``disabled_tools``, the tools of
any server that this build must not offer; ``head_allowed``, the servers this build may use
while the person is watching (ADR-092); and ``head_refused``, the watched surfaces — the browser
window and any server acting on the desktop — that a person has taken *back* from head mode
(ADR-110). The second exists because a server can be *declared*
somewhere Maximus reads and must not be switched off by editing the file that declares it — see
:meth:`McpServerStore.set_disabled`. The third is that argument one step further along, for the one
row whose command line is in no file at all: the browser this build assembled from what it measured,
where the only thing a removal can record is that this build should stop assembling it — see
:meth:`McpServerStore.dismiss`. The fourth is the same veto one level down, and the same shape:
naming the exceptions, so a tool that is not named is allowed and a tool a server starts advertising
next week needs nothing written for it to appear with its own switch (ADR-068).

The fifth is the only one of them that *grants* rather than refuses, and it is keyed by name for the
same reason the vetoes are: a server declared in another tool's configuration has no definition
here, and the decision to let it run while you watch is still this build's to make. Its absence
means refusal — the opposite polarity to the other three, and the direction is argued in
:meth:`McpServerStore.set_head_allowed`. The sixth is that one's mirror, and the only key whose
absence means *permission*: the exempt rows start allowed because the chip is about them, so
naming one is the person taking it back. The two lists are kept apart rather than folded into
one because a folded list cannot answer "is this absence a permission or a refusal?" without
knowing which rows are exempt — and exemption is read off an advertisement, which this file
never sees.

**A definition is not a permission.** Adding a server says a process may start. It says nothing
about what its tools do: each one still has to be classified by name to be offered at all, and
the policy still decides per call. The pin rule applies here first, because a server Maximus
owns has no excuse for floating. What the third key adds runs the other way: a person can take
one advertised tool away from the model, and nothing in this file can grant a tool that
classification or the policy has refused.

**Names are checked against collisions, not just syntax.** ``maximus`` is the pseudo-server the
built-in tools are filed under, so a real server with that name would have its tools shadowed by
``ToolRegistry.resolve`` — a silent, confusing failure. It is refused with the reason.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError, ValidationInfo, field_validator

from .bundled import MODULES, bundled_server, is_bundled_command
from .discovery import (
    URL_MAX_LENGTH,
    ServerSpec,
    headers_problem,
    normalize_transport,
    package_spec_of,
    pin_spelling,
    runner_of,
    url_problem,
    version_floats,
    version_of,
)
from .limits import MAX_CONCURRENT_MAX, MIN_GAP_MS_MAX, ServerLimits

log = logging.getLogger("maximus.mcp")

#: The name the built-in tools are filed under in ``mcp/registry.py``. A server may not take it.
RESERVED_NAMES = frozenset({"maximus"})

#: A server name has to survive being part of a tool name the model sees
#: (``<server>_<remote>``), so it is lower-case, starts with a digit or a letter, and holds no
#: characters that would make a tool name ambiguous.
_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")

#: A tool name is whatever the server advertises, so this is not a name *rule* — it is the
#: minimum that keeps a veto from being written in a shape that can never match. The desktop
#: server advertises ``ExecuteCommand`` in upper case and other servers use dots, so anything
#: stricter than "no whitespace, no control characters" would silently refuse a real name.
_TOOL = re.compile(r"^[^\s\x00-\x1f\x7f]{1,128}$")


class McpStoreError(ValueError):
    """A definition was refused. ``fields`` names every offending path."""

    def __init__(self, message: str, fields: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.message = message
        self.fields = fields


class ServerEntry(BaseModel):
    """One server as its owner wrote it. The shape is the standard ``mcpServers`` entry.

    ``extra="forbid"`` is the point: a typo like ``"cmd"`` instead of ``"command"`` would
    otherwise be accepted, the server would start with no command, and the user would be left
    with a mystery. A rejected entry says which key is not understood.
    """

    model_config = ConfigDict(extra="forbid")

    # Two transports, and naming them in the schema is what refuses a third — ``sse`` above all —
    # with a sentence rather than accepting the entry and then doing nothing with it. The
    # spellings the ecosystem does not agree on are folded to one here, so a file written by
    # Claude Desktop (``streamableHttp``) or by the older spec text (``http``) reads as the entry
    # this file writes.
    type: Literal["stdio", "streamable-http"] = "stdio"
    #: Required for a stdio entry, refused on a remote one, which has no program to start.
    command: str = Field(default="", max_length=500)
    args: tuple[str, ...] = ()
    env: dict[str, str] = {}
    #: The endpoint, for a remote entry. Checked by :func:`discovery.url_problem` — the same rule
    #: the hub applies at its own door, so a file hand-written with cleartext http to a remote
    #: host is a problem line naming the key, not a connection this build goes ahead and makes.
    url: str = Field(default="", max_length=URL_MAX_LENGTH)
    #: Request headers, for a remote entry: where a bearer token goes. Values are written to this
    #: file and never sent back to the page, exactly as ``env`` values have always been.
    headers: dict[str, str] = {}
    enabled: bool = True
    #: Why this server is here, in the user's own words. Shown in the panel; nothing reads it.
    note: str = Field(default="", max_length=300)
    #: How many calls to this server may be in flight at once; ``0`` is no cap (ADR-091). The
    #: bounds are here as well as in the command so that a hand-edit past them is a problem line
    #: naming the key rather than a number the gate has to guess the meaning of.
    max_concurrent: int = Field(default=0, ge=0, le=MAX_CONCURRENT_MAX)
    #: The smallest spacing, in milliseconds, between the moments two calls to this server may
    #: start; ``0`` is no spacing. Milliseconds rather than seconds because the useful range for a
    #: search engine is one to a few thousand, and a box that takes ``1.5`` is a box whose empty
    #: value means something else.
    min_gap_ms: int = Field(default=0, ge=0, le=MIN_GAP_MS_MAX)

    @field_validator("type", mode="before")
    @classmethod
    def _known_transport(cls, value: Any) -> str:
        """One canonical spelling, and an unknown one refused with what it was.

        ``mode="before"`` is what keeps the refusal readable: validating ``"sse"`` against the
        ``Literal`` would report *our* two names instead of the person's one, and the difference
        matters most for ``sse``, where the useful sentence is the one that names the transport
        that replaced it.
        """
        transport = normalize_transport(value)
        if transport == "sse":
            raise ValueError(
                "sse was dropped from the specification in favour of streamable-http"
            )
        return transport

    @field_validator("command")
    @classmethod
    def _command_fits_the_transport(cls, value: str, info: ValidationInfo) -> str:
        if info.data.get("type") != "streamable-http":
            if not value.strip():
                raise ValueError("needs a command")
            return value
        if value:
            raise ValueError(
                "a streamable-http server is connected to, not started — remove the command"
            )
        return value

    @field_validator("args")
    @classmethod
    def _args_need_a_child(
        cls, value: tuple[str, ...], info: ValidationInfo
    ) -> tuple[str, ...]:
        if info.data.get("type") == "streamable-http" and value:
            raise ValueError("a streamable-http server has no process to pass arguments to")
        return value

    @field_validator("env")
    @classmethod
    def _env_needs_a_child(cls, value: dict[str, str], info: ValidationInfo) -> dict[str, str]:
        if info.data.get("type") == "streamable-http" and value:
            raise ValueError("a streamable-http server has no process to pass env to — use headers")
        return value

    @field_validator("url")
    @classmethod
    def _url_fits_the_transport(cls, value: str, info: ValidationInfo) -> str:
        if info.data.get("type") != "streamable-http":
            if value:
                raise ValueError("a stdio server has no url to dial")
            return value
        problem = url_problem(value)
        if problem is not None:
            raise ValueError(problem)
        return value

    @field_validator("headers")
    @classmethod
    def _headers_fit_the_transport(
        cls, value: dict[str, str], info: ValidationInfo
    ) -> dict[str, str]:
        if info.data.get("type") != "streamable-http":
            if value:
                raise ValueError("a stdio server sends no request headers — a token goes in env")
            return value
        problem = headers_problem(value)
        if problem is not None:
            raise ValueError(problem)
        return value


def _file_stamp(path: Path) -> int | None:
    """The file's change stamp, or ``None`` when there is no file to stamp."""
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return None


def _parse_entry(name: str, entry: Any) -> tuple[OwnServer | None, str]:
    """One entry on its own, so one bad edit is reported with its name and costs nothing else.

    Validating the whole file at once would mean a single typo in one server takes every other
    server down with it — which is the failure mode ``load()`` promises not to have. The name is
    checked here as well as in :meth:`McpServerStore.add`, because a hand-edit never passed
    through ``add``.
    """
    if not _NAME.match(name):
        return None, (
            f"{name!r} is not a usable server name: lower-case letters, digits, '-' and '_', "
            "starting with a letter or digit, at most 64 characters"
        )
    if name in RESERVED_NAMES:
        return None, (
            f"{name!r} is reserved — it is the name this build's own tools are filed under, and "
            "a server with that name would have its tools shadowed"
        )
    if not isinstance(entry, dict):
        return None, f"{name}: a server definition must be an object, not a {type(entry).__name__}"
    try:
        parsed = ServerEntry.model_validate(entry)
    except ValidationError as exc:
        details = "; ".join(
            f"{'.'.join(str(part) for part in error['loc']) or '(the definition)'}: {error['msg']}"
            for error in exc.errors()
        )
        return None, f"{name}: {details}"
    return (
        OwnServer(
            name=name,
            command=parsed.command,
            args=parsed.args,
            env=dict(parsed.env),
            enabled=parsed.enabled,
            note=parsed.note,
            max_concurrent=parsed.max_concurrent,
            min_gap_ms=parsed.min_gap_ms,
            transport=parsed.type,
            url=parsed.url,
            headers=dict(parsed.headers),
        ),
        "",
    )


def _entry_payload(server: OwnServer) -> dict[str, Any]:
    """One definition as the file holds it.

    A remote row writes ``url`` and, when there are any, ``headers``; it does not write an empty
    ``command``, ``args`` or ``env``, because a key holding nothing is a decision nobody made —
    the same reason the note and the two rate keys are written only when they are set: a zero there
    means "no limit", which is what the file said before those keys existed, and a row that was
    limited and is not any more loses the keys rather than holding a zero. A stdio row is written
    exactly as it always was, so a file this build writes is a file an older build can still read;
    only a ``streamable-http`` row is new to it, and an older build reports that one as an unknown
    transport rather than starting it.
    """
    payload: dict[str, Any] = {"type": server.transport}
    if server.transport == "streamable-http":
        payload["url"] = server.url
    else:
        payload["command"] = server.command
        payload["args"] = list(server.args)
        payload["env"] = dict(server.env)
    payload["enabled"] = server.enabled
    if server.headers:
        payload["headers"] = dict(server.headers)
    if server.note:
        payload["note"] = server.note
    if server.max_concurrent:
        payload["max_concurrent"] = server.max_concurrent
    if server.min_gap_ms:
        payload["min_gap_ms"] = server.min_gap_ms
    return payload


@dataclass(frozen=True)
class OwnServer:
    """One entry, as loaded, with its name attached."""

    name: str
    command: str
    args: tuple[str, ...] = ()
    env: dict[str, str] = field(default_factory=dict)
    enabled: bool = True
    note: str = ""
    #: How often this server may be called (ADR-091): a cap on calls in flight and a floor on the
    #: spacing between their starts. Both zero is what every server this build ran before the
    #: panel grew the two boxes was — unlimited and unspaced — and zero stays "off" rather than
    #: becoming ``1``, because a default this person did not choose is a slowdown they did not ask
    #: for. The numbers travel to the hub as :class:`~maximus.mcp.limits.ServerLimits`.
    max_concurrent: int = 0
    min_gap_ms: int = 0
    #: ``stdio`` or ``streamable-http`` (ADR-133). A remote entry has no command and no arguments:
    #: its whole definition is the ``url``, plus ``headers`` if that endpoint asks for a token.
    transport: str = "stdio"
    url: str = ""
    headers: dict[str, str] = field(default_factory=dict)

    def limits(self) -> ServerLimits:
        """The two numbers as the hub wants them."""
        return ServerLimits(self.max_concurrent, self.min_gap_ms)

    def spec(self) -> ServerSpec:
        return ServerSpec(
            name=self.name,
            command=self.command,
            args=self.args,
            env=dict(self.env),
            source="maximus",
            transport=self.transport,
            url=self.url,
            headers=dict(self.headers),
        )

    def as_entry(self) -> dict[str, Any]:
        """The mapping ``mcp/discovery.py`` expects from ``own_servers``."""
        entry: dict[str, Any] = {
            "name": self.name,
            "type": self.transport,
            "command": self.command,
            "args": list(self.args),
            "env": dict(self.env),
        }
        # A stdio entry keeps the exact keys it always wrote, so discovery reads the same shape it
        # has always read; the two remote keys appear only on a row that has them.
        if self.transport != "stdio":
            entry["url"] = self.url
            if self.headers:
                entry["headers"] = dict(self.headers)
        return entry

    def pin_problem(self) -> str | None:
        """Why this entry's version is not pinned, or ``None`` when it is.

        The same rule ``discovery.pin_problem`` applies to a server found in someone else's
        file, applied here before the entry is even written: a server Maximus owns has no reason
        to float, and a floating one moves the tool list the permission table is written against.
        The test itself is ``discovery.version_floats``, called rather than written out again
        here — an earlier copy of it in this file was the weaker of the two (it let ``@1.2.x``
        through, which the discovery copy refused), and one entry written through the weak copy
        would then be refused by the hub at startup.
        """
        package = package_spec_of(self.spec())
        if package is None:
            return None
        tag = version_of(package)
        if tag is None:
            return (
                f"{self.name}: {package!r} names no exact version. Pin it — "
                "for example `npx` with `@playwright/mcp@0.0.83` — or this build will refuse "
                "to start it."
            )
        if version_floats(tag, runner_of(self.spec())):
            # The package without its trailing tag, so the example is this entry's own name with
            # a version that would be accepted rather than a made-up one — and spelled the way
            # this ecosystem spells it, since ``pkg==1.2.3`` and ``pkg@1.2.3`` are not the same
            # argument to two different runners. One function answers that for both this sentence
            # and :meth:`McpServerStore.repin`; an earlier copy of the rule here was the weaker of
            # the two and truncated a name that had no tag on it yet.
            separator, stem = pin_spelling(self.spec(), package)
            return (
                f"{self.name}: {package!r} floats on {tag!r}. Name an exact version — for "
                f"example `{stem}{separator}1.2.3` — or this build will refuse to start it."
            )
        return None


#: The definitions this build ships with, written into the file the first time it runs — when the
#: file is absent, never over one someone has edited.
#:
#: The desktop entry was measured on this machine through the product's own ``child_environment()``,
#: and the capture the table is keyed to is ``fixtures/mcp-captures/windows-mcp-0.8.8.json``,
#: regenerated on 2026-10-31 by ``scripts/mcp-capture.py``: ``uvx windows-mcp==0.8.8 serve`` answers
#: protocol ``2025-11-25``, advertises ``tools``/``prompts``/``resources``/``logging``, and lists 21
#: tools. The version is pinned because ADR-022's rule is a rule about the tool list, and here the
#: two version numbers in play are not even the same number — the package is 0.8.8 and the server it
#: starts reports a fastmcp number that moves with whatever ``uvx`` resolves beside it: 4.1.1 and
#: 4.1.2 on 2026-10-20, 4.1.3 on 2026-10-21, 4.1.4 on 2026-10-31, same pin, same 21 names every
#: time. Pinning the package is the only one of the two that fixes what starts.
#:
#: **This entry is shipped switched off**, and that is a change to it: it arrived switched on, in
#: a build that assumed ``uvx`` was on PATH. It is not, on a machine that has just been installed
#: from the portable bundle or the installer, so the row sat there red — a default that cannot
#: start is not a default, it is a broken thing on the panel. Off at startup means the person sees
#: the row, reads what it is, and switches it on by choice; nothing that reaches into the desktop
#: starts because a file said so. (One more default row stood beside this one until 2026-11-14:
#: ``google-search``, removed from the project and from this table on the person's word, ADR-183.
#: Every command line this product shipped for it is kept below as :data:`RETIRED_DEFAULTS`, and
#: :meth:`McpServerStore._retire_default_rows` is what takes the rows those lines seeded out of
#: files the earlier builds wrote.)
#:
#: **The command line below is the fallback, not what a bundle runs.** ``uvx`` is a pin and a
#: dependency at once, so a packaged build stages its own interpreter instead (ADR-095) and
#: :func:`shipped_defaults` writes that interpreter into the row when it finds one —
#: ``tools/mcp/python/python.exe -m windows_mcp serve``, which needs no network, no ``uv`` and no
#: first-run download. The uvx line stays here because it is what a development checkout runs, it
#: is where the pinned version is written once for both variants to read, and it is the line an
#: existing installation already holds.
#:
#: The search entry that used to stand here left the project on the person's word on 2026-11-14
#: (ADR-183): it arrived read-but-never-started — 38 tool names came out of
#: ``noapi_google_search_mcp-0.3.2-py3-none-any.whl`` on 2026-10-21, the wheel fetched from PyPI
#: into a throwaway directory, its sha256 checked against the digest PyPI publishes — and it was
#: shipped off because a definition this build had only read, for a server that scrapes Google
#: through a headless browser with anti-bot settings and takes mailbox and S3 credentials as tool
#: *arguments*, had to be the person's decision to turn on rather than this file's. Every command
#: line it ever shipped stands below as :data:`RETIRED_DEFAULTS`; two laws its scars taught
#: outlive it, and they are kept here where the next shipped row will be read. **One, from ADR-075
#: and ADR-182, both measured through the product's own start path:** ``uvx`` re-resolves every
#: dependency it was not *told* to hold, so every transitive that decides a runtime artefact — an
#: imported module, a browser binary — has to be pinned in the command line, and a pin that has to
#: match another path's number (the bundle lock's) has to *be* that number, not a nearby one. The
#: line first shipped as ``uvx noapi-google-search-mcp==0.3.2`` and never came up: the package
#: declares ``mcp>=1.0.0``, uvx resolved 2.x, and the child died importing a module mcp 2.x does
#: not have. The same shape repeated on ``playwright`` (measured 2026-11-13): the row connected,
#: advertised, and every browser call ended at ``BrowserType.launch: Executable doesn't exist
#: at ...\ms-playwright\chromium_headless_shell-1254\...``, because uvx had floated playwright to
#: 1.65.1, whose ``browsers.json`` names chromium build 1254, while the lock, the cache and the
#: staged bundle hold 1.64.1 and build 1248. The final line carried both numbers
#: (``--with=mcp==1.30.0 --with=playwright==1.64.1``); what the working browser then did with this
#: machine's queries was answer Google's ``/sorry`` wall — the other half of why the person asked
#: for the row gone.
#:
#: **Two: the ``=`` in ``--with=mcp==1.30.0`` was not a style choice, and the law outlives the
#: row.** ``discovery.package_spec_of()`` picks the first argument that does not start with ``-``,
#: and that is the one the pin rule reads; spelled ``--with mcp==1.30.0`` the pin check would be
#: looking at ``mcp`` and the package the row actually runs would go unchecked. A hand-written uvx
#: row still has to be spelled that way.
#:
#: And a note has a ceiling: ``ServerEntry`` refuses one longer than 300 characters, and a shipped
#: default whose note is too long does not fail loudly — it is skipped by ``load()`` with a
#: problem line, and the row disappears from the panel. That is why the retired entry's note lost
#: a clause rather than a fact.
#:
#: The entry is not a capability: every name still has to clear the classification table in
#: ``mcp/registry.py`` one by one before it is offered, and the ones that are not classified are
#: not offered at all.
DEFAULT_SERVERS: tuple[OwnServer, ...] = (
    OwnServer(
        name="windows-mcp",
        command="uvx",
        args=("windows-mcp==0.8.8", "serve"),
        enabled=False,
        note=(
            "shipped default, off at startup: the Windows desktop server "
            "(github.com/CursorTouch/Windows-MCP) at 0.8.8. A packaged build runs it from the "
            "Python environment it ships in tools\\mcp; anywhere else it needs uvx. Turn it on "
            "here — it moves the mouse and the keyboard."
        ),
    ),
)


def required_version(name: str) -> str:
    """The version this build pins for a shipped default, read off the uvx line that names it.

    One number per row, written once. The bundled environment has to carry exactly that version
    before this build will run out of it, and a second copy of the number in ``mcp/bundled.py``
    would be a second thing to keep in step with ``backend/requirements-mcp.txt``.
    """
    for server in DEFAULT_SERVERS:
        if server.name == name:
            return version_of(package_spec_of(server.spec()) or "") or ""
    return ""


def shipped_defaults() -> tuple[OwnServer, ...]:
    """:data:`DEFAULT_SERVERS` with each command line set to what this machine can run.

    The one place that decides between the bundled interpreter and ``uvx``, and it decides once,
    at the moment a row is written — not at the moment the panel paints it. That matters more than
    it looks like it does: the panel prints the row's command line under its name
    (``McpPanel.tsx``), and a row that *runs* one thing while *showing* another is a panel that
    lies about what is on this machine. The browser runtime has the same problem and solves it the
    other way, by having no row of its own to lie with; a row this build owns has to carry the
    truth in the file.

    So the resolution happens here, and the file ends up holding the absolute path of the
    interpreter that will actually be started. A portable bundle moves between drives, which would
    strand that path, and :meth:`McpServerStore._repair_bundle` is what notices and rewrites it —
    the same narrow, logged repair :meth:`_repair_superseded` makes for a command line an earlier
    build shipped.
    """
    resolved: list[OwnServer] = []
    for server in DEFAULT_SERVERS:
        required = required_version(server.name)
        if not required:
            resolved.append(server)
            continue
        found, problem = bundled_server(server.name, required)
        if found is None:
            if problem:
                log.info("mcp servers: %s — keeping the uvx line for %s", problem, server.name)
            resolved.append(server)
            continue
        resolved.append(replace(server, command=found.command, args=found.args))
    return tuple(resolved)

#: A command line an earlier build of this one shipped as a default, and no longer ships.
#:
#: ``seed_defaults`` writes the defaults only into a file that does not exist, which is right for
#: a definition someone has edited and wrong for one they never touched. The person who installed
#: this build in October got the desktop line below as an uvx row; had that line stopped working
#: underneath them, no switch of theirs could have fixed it — the panel can turn a definition on
#: and off and veto a tool, but it cannot edit a command line, and the file is not a place this
#: build tells anyone to edit. So an entry that is still *exactly* the line an earlier build
#: wrote — command,
#: arguments and note, with only the enabled flag allowed to differ, since that is the one field
#: the panel writes — is replaced by what this build ships now, and the replacement is logged
#: with both lines rather than done quietly.
#:
#: That clause has a consequence this table did not state until it was measured. The enabled flag
#: is also the one field an *earlier build* wrote on a person's behalf, so a row that arrived
#: switched on is indistinguishable in the file from one a person switched on — and the entry
#: below shipped on, while what this build ships for the same name is off.
#: :meth:`McpServerStore._repair_superseded` therefore re-arms this build's default when it is
#: changing what the row runs and the earlier default was on; the comment there carries the
#: measurement, which came from installing a bundle into a throwaway directory and watching the
#: desktop server start.
#:
#: Anything that differs in any other way is someone's own definition and is left alone, even when
#: it is the same package at the same version: the rule is about a default nobody touched, not
#: about a package this build happens to have an opinion on.
#:
#: What the replacement is is :func:`shipped_defaults`, not :data:`DEFAULT_SERVERS` — so on a
#: machine with a staged environment the repaired row runs the bundle's interpreter, and on one
#: without it runs uvx. The entry below is the uvx line people are already holding, which is why
#: it is written out here in full rather than generated: a superseded default is a historical
#: fact about a released build, and a fact that is derived from the current source stops being
#: one the moment the current source changes. A default this build does not replace but *removed
#: from the product outright* is not in this table — see :data:`RETIRED_DEFAULTS`.
SUPERSEDED_DEFAULTS: tuple[OwnServer, ...] = (
    OwnServer(
        name="windows-mcp",
        command="uvx",
        args=("windows-mcp==0.8.8", "serve"),
        enabled=True,
        note=(
            "shipped default: the Windows desktop server (github.com/CursorTouch/Windows-MCP), "
            "started through uvx at the version measured on this machine. Needs `uv`/`uvx` on "
            "PATH; switch it off from this panel if this machine has no uv."
        ),
    ),
)

#: Every command line this product ever shipped as the ``google-search`` default, in shipping
#: order — the historical facts written out in full rather than derived, for the same reason
#: :data:`SUPERSEDED_DEFAULTS` is: a historical fact about a released build stops being one the
#: moment it is generated from the current source. The server left the project and this build
#: ships no row for it (ADR-183, 2026-11-14), but a default that stops being shipped does not
#: stop being *held* by every installation the builds above wrote, and the panel cannot edit a
#: command line — a row left behind is red forever with no control that can clear it. So
#: :meth:`McpServerStore._retire_default_rows` removes the rows these lines seeded, and only
#: those rows: the same byte-exact match on command, arguments and note that makes
#: :meth:`_repair_superseded` safe, with the panel-written fields — the switch and the two limit
#: numbers — allowed to differ, and a row whose note, arguments or command were edited staying
#: exactly where its owner left it.
#:
#: Matching the whole table and not just the last line is what reaches every installation: the
#: fourth entry is the line ADR-182 repaired *into* existence — the shape
#: ``data\mcp_servers.json`` holds on the machine that installed 0.4.0 and switched the row on by
#: hand — and a machine that stopped at an earlier build holds one of the first three. The bundled
#: shape, whose command is an absolute path no table can hold byte-exact, is matched by the same
#: law :meth:`_repair_bundle` identifies a row by: a command ending in ``tools/mcp/python/
#: python.exe``, arguments exactly ``-m <module>``, read through :data:`RETIRED_MODULES`.
RETIRED_DEFAULTS: tuple[OwnServer, ...] = (
    OwnServer(
        name="google-search",
        command="uvx",
        args=("noapi-google-search-mcp==0.3.2",),
        enabled=False,
        note=(
            "shipped default, off at startup: the noapi search/feeds server "
            "(github.com/engram-ae/noapi-google-search-mcp), pinned to the wheel this build read "
            "without running. Turn it on here when you want it: it needs uvx and a Chromium "
            "build, and its mail and storage tools take credentials as arguments."
        ),
    ),
    OwnServer(
        name="google-search",
        command="uvx",
        args=("--with=mcp==1.30.0", "noapi-google-search-mcp==0.3.2"),
        enabled=False,
        note=(
            "shipped default, off at startup: the noapi search/feeds server "
            "(github.com/engram-ae/noapi-google-search-mcp), pinned to the wheel this build read, "
            "and held to mcp 1.30.0 because 2.x dropped the module it imports. Needs uvx and "
            "Chromium; its mail and storage tools take credentials as arguments."
        ),
    ),
    # The line 0.4.0's installer wrote — note kept byte for byte, because the match that lets the
    # retirement see this shape at all is byte-exact.
    OwnServer(
        name="google-search",
        command="uvx",
        args=("--with=mcp==1.30.0", "noapi-google-search-mcp==0.3.2"),
        enabled=False,
        note=(
            "shipped default, off at startup: the noapi search/feeds server "
            "(github.com/engram-ae/noapi-google-search-mcp) at 0.3.2, held to mcp 1.30.0 because "
            "2.x dropped the module it imports. Runs from tools\\mcp in a bundle, else uvx; its "
            "mail and storage tools take credentials as arguments."
        ),
    ),
    # The line ADR-182's repair wrote: the three-pin browser-pinned line, and the exact shape
    # ``data\mcp_servers.json`` holds on the machine that installed 0.4.0 and switched the row on.
    OwnServer(
        name="google-search",
        command="uvx",
        args=(
            "--with=mcp==1.30.0",
            "--with=playwright==1.64.1",
            "noapi-google-search-mcp==0.3.2",
        ),
        enabled=False,
        note=(
            "shipped default, off at startup: the noapi search/feeds server "
            "(github.com/engram-ae/noapi-google-search-mcp) at 0.3.2, held to mcp 1.30.0 because "
            "2.x dropped the module it imports. Runs from tools\\mcp in a bundle, else uvx; its "
            "mail and storage tools take credentials as arguments."
        ),
    ),
)

#: The module a bundled ``google-search`` row pointed its interpreter at, for the bundled-shape
#: half of the retirement above. Kept apart from :data:`bundled.MODULES` on purpose: that table
#: says what this build *can* run — and this build can run none of this — while this one says
#: what an older build's row *did* run.
RETIRED_MODULES: dict[str, tuple[str, ...]] = {"google-search": ("google_search_mcp",)}


class McpServerStore:
    """``<data dir>/mcp_servers.json``: loaded, validated, and written atomically."""

    def __init__(self, path: Path) -> None:
        self._path = path
        self._servers: dict[str, OwnServer] = {}
        #: Names declared elsewhere that this build must not start. A veto, not a definition.
        self._disabled: set[str] = set()
        #: Names this build was told to stop assembling and stop listing. One step past
        #: :attr:`_disabled`: a veto keeps the row on the panel and says it is off, a dismissal
        #: takes the row away — and says where it went. See :meth:`dismiss`.
        self._dismissed: set[str] = set()
        #: Per server, the advertised tools this build must not offer. The same kind of veto one
        #: level down (ADR-068): what is *not* named here is allowed, so a tool a server starts
        #: advertising tomorrow needs no entry to appear in the panel with its own switch.
        self._disabled_tools: dict[str, set[str]] = {}
        #: The servers this build may use while the person is watching (ADR-092). The one list in
        #: this file whose *absence* is the decision: a name not written here is refused in head
        #: mode, so a server added next week arrives blocked instead of arriving open.
        self._head_allowed: set[str] = set()
        #: The watched surfaces this build must *not* use while the person watches (ADR-110). The
        #: mirror of the list above, for the rows ADR-092 exempted from the chip: those start
        #: allowed, so here it is the *absence* that is the permission and a written name that is
        #: the refusal.
        self._head_refused: set[str] = set()
        self._problems: tuple[str, ...] = ()
        #: The line saying why a read found the file there but could not parse it; empty when the
        #: file is readable or absent. While it stands every write is refused (ADR-179 audit):
        #: the person's unparseable hand-edit is the only copy of their rows, and memory holding
        #: older rows must not write itself over the edit it was told it could not read. See
        #: :meth:`_refuse_unreadable_write`.
        self._unreadable: str = ""
        #: A fingerprint of the file contents this object last read or wrote. The mutators
        #: compare the file on disk against it before changing anything (see
        #: :meth:`_reload_if_changed`), so a definition hand-edited while the backend runs is
        #: folded into the next write instead of being silently reverted by it.
        self._file_stamp = _file_stamp(self._path)

    @property
    def path(self) -> Path:
        return self._path

    @property
    def problems(self) -> tuple[str, ...]:
        return self._problems

    def entries(self) -> tuple[OwnServer, ...]:
        return tuple(self._servers[name] for name in sorted(self._servers))

    def get(self, name: str) -> OwnServer | None:
        return self._servers.get(name)

    @property
    def disabled_names(self) -> frozenset[str]:
        """Names declared in someone else's configuration that this build must not start."""
        return frozenset(self._disabled)

    def is_disabled(self, name: str) -> bool:
        return name in self._disabled

    @property
    def dismissed_names(self) -> frozenset[str]:
        """Names this build must neither start nor list. What the panel's removed line shows."""
        return frozenset(self._dismissed)

    def is_dismissed(self, name: str) -> bool:
        return name in self._dismissed

    @property
    def disabled_tools(self) -> dict[str, tuple[str, ...]]:
        """Every tool veto on disk, per server, sorted — what the registry is seeded from."""
        return {
            server: tuple(sorted(tools)) for server, tools in sorted(self._disabled_tools.items())
        }

    def is_tool_disabled(self, server: str, tool: str) -> bool:
        return tool in self._disabled_tools.get(server, set())

    @property
    def head_allowed_names(self) -> frozenset[str]:
        """Every ``head_allowed`` name on disk — what the registry is seeded from (ADR-092)."""
        return frozenset(self._head_allowed)

    def is_head_allowed(self, name: str) -> bool:
        return name in self._head_allowed

    @property
    def head_refused_names(self) -> frozenset[str]:
        """Every ``head_refused`` name on disk — the watched surfaces taken back (ADR-110)."""
        return frozenset(self._head_refused)

    def is_head_refused(self, name: str) -> bool:
        return name in self._head_refused

    @property
    def limits(self) -> dict[str, ServerLimits]:
        """Every row's two numbers, and only the rows that ask for something (ADR-091).

        A row that asks for nothing is left out rather than carried as a zero, so the hub's rule is
        one rule: a gate exists exactly for the names in here. That also keeps the read-only rows —
        the ones declared in another tool's configuration, which this build may start but not
        restamp — out of the mapping by construction instead of by a check at every use.
        """
        return {
            server.name: server.limits()
            for server in self.entries()
            if not server.limits().off
        }

    def definitions(self) -> tuple[dict[str, Any], ...]:
        """Every entry, on or off, as ``discover(own_servers=...)`` reads it.

        Leaving the off ones out used to be safe, and the reason was written in the method this
        replaces: a name outside ``[mcp].servers`` was not started anyway. That stopped being
        true the day an entry defined here began starting on its own flag — and once it is not
        true, hiding an off entry from discovery is worse than useless. It means a definition
        switched off here leaves a *different* definition of the same name in charge: the one in
        ``~/.claude.json``. Turning your own browser off would have handed the browser to Claude's
        configuration. Showing every entry and applying the veto afterwards is what keeps "off"
        meaning off, and it keeps the row on the panel with its command line under it.
        """
        return tuple(server.as_entry() for server in self.entries())

    # --------------------------------------------------------------------------- load

    def seed_defaults(self, extra: tuple[OwnServer, ...] = ()) -> tuple[str, ...]:
        """Write the shipped defaults, but only into a file that does not exist yet.

        A file that exists — even one holding ``{"servers": {}}`` — is a decision someone made,
        and writing over it would be this build editing a person's configuration without being
        asked. A file that is absent is the same state as every other shipped default this build
        has: the default applies until it is overridden, and the way to override this one is the
        panel's own switch, which writes to this file. Deleting the file is not a documented way
        to turn the default off, and the sentence above is where that is said rather than
        discovered.

        Returns the names written, so the caller can log which servers arrived on their own.

        The rows written are :func:`shipped_defaults`, which is what decides between the bundled
        interpreter and ``uvx`` — a fresh install of a portable bundle gets a row whose command
        line is the interpreter sitting next to the exe, and a development checkout gets the uvx
        line. They ship in different states now (ADR-198): the desktop server named by ``shipped_
        defaults`` stays switched off — the ask named the bundled server, not this one — and the
        bundled corresync row arrives switched on. Both are on the panel with the command line
        that will really be run printed under them.

        ``extra`` is where a default this build cannot write from a static definition arrives
        (ADR-159): the rows staged from the bundles the application itself carries, whose command
        lines name an unpacked tree under this machine's data directory and so cannot exist until
        the caller has unpacked it. Same rule, same moment — a caller that staged nothing passes
        nothing, and an existing file still earns no rows at all.
        """
        if self._path.exists():
            return ()
        before = dict(self._servers)
        defaults = shipped_defaults() + extra
        for server in defaults:
            self._servers[server.name] = server
        try:
            self._write()
        except McpStoreError:
            self._servers = before
            raise
        return tuple(server.name for server in defaults)

    def load(self) -> tuple[str, ...]:
        """Read the file. A missing file is normal; a broken entry is reported and skipped.

        Skipping rather than failing is the same choice the settings overlay makes: one bad edit
        must not cost the user every server they were using, and must not stop the assistant from
        starting at all. So each entry is parsed on its own, and the problems name the entry that
        is wrong rather than the file that contains it.

        A whole-file failure is the other case - unreadable, not an object, ``servers`` not an
        object - and it keeps its memory and arms the write refusal of
        :meth:`_refuse_unreadable_write`: the file on disk is then the only copy of what the
        person typed, and this build has just said it cannot read it.

        Every field this object holds is reset here, on every branch — including when the file is
        gone — because :meth:`_reload_if_changed` now calls this method mid-session, and a reset
        that misses one field would carry a decision into a state that no longer holds it.
        """
        self._file_stamp = _file_stamp(self._path)
        if not self._path.is_file():
            self._servers = {}
            self._disabled = set()
            self._dismissed = set()
            self._disabled_tools = {}
            self._head_allowed = set()
            self._head_refused = set()
            self._problems = ()
            self._unreadable = ""
            return ()
        try:
            raw = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            self._problems = (f"{self._path}: could not be read ({type(exc).__name__}: {exc})",)
            self._unreadable = self._problems[0]
            log.error("mcp servers: %s", self._problems[0])
            return self._problems
        if not isinstance(raw, dict):
            self._problems = (
                f'{self._path}: expected an object with a "servers" key, '
                f"found {type(raw).__name__}",
            )
            self._unreadable = self._problems[0]
            log.error("mcp servers: %s", self._problems[0])
            return self._problems
        self._unreadable = ""

        # ``mcpServers`` is the spelling every other tool uses, and this file's format is
        # deliberately close enough to theirs that an entry can be copied across. Accepting the
        # standard key costs one line; refusing it would make the copy-paste claim in the module
        # docstring false. ``servers`` is what this build writes.
        entries = raw.get("servers", raw.get("mcpServers", {}))
        unknown = sorted(
            set(raw)
            - {
                "servers",
                "mcpServers",
                "disabled",
                "dismissed",
                "disabled_tools",
                "head_allowed",
                "head_refused",
            }
        )
        problems: list[str] = []
        if unknown:
            problems.append(
                f"{self._path}: ignoring unknown key(s) "
                + ", ".join(repr(key) for key in unknown)
                + " — the file holds `servers`, `disabled`, `dismissed`, `disabled_tools`, "
                "`head_allowed` and `head_refused`"
            )
        if not isinstance(entries, dict):
            bad_shape = f'{self._path}: "servers" must be an object of name -> definition'
            problems.append(bad_shape)
            self._problems = tuple(problems)
            self._unreadable = bad_shape
            for problem in problems:
                log.error("mcp servers: %s", problem)
            return self._problems

        servers: dict[str, OwnServer] = {}
        for name, entry in entries.items():
            server, problem = _parse_entry(str(name), entry)
            if server is None:
                problems.append(f"{self._path}: {problem}")
                continue
            servers[name] = server
        self._servers = servers

        # ``disabled`` is a list of names, not definitions, so it is not validated against
        # ``ServerEntry``: a veto cannot grant anything, and refusing a name here would mean a
        # server found in another tool's configuration could not be switched off at all if its
        # name happened to be one this file would not accept as its own.
        disabled: set[str] = set()
        raw_disabled = raw.get("disabled", [])
        if not isinstance(raw_disabled, list):
            problems.append(f'{self._path}: "disabled" must be a list of server names')
        else:
            for item in raw_disabled:
                if isinstance(item, str) and item.strip():
                    disabled.add(item.strip())
                else:
                    problems.append(
                        f'{self._path}: "disabled" holds {item!r}, which is not a server name'
                    )
        self._disabled = disabled

        # ``dismissed`` is read the way ``disabled`` is, and for the same reason: it is a list of
        # names rather than definitions, so a name this file would not accept as its own can still
        # be dismissed. What differs is what a dismissal claims — that this build should stop
        # assembling the name and stop listing it — which is why a name this file *does* define is
        # dropped from it rather than honoured. A definition written here is switched off by its own
        # flag and deleted by ``remove``; letting a second key make the same row disappear would be
        # two authorities over one row, and the panel would show a row it also claims is gone.
        dismissed: set[str] = set()
        raw_dismissed = raw.get("dismissed", [])
        if not isinstance(raw_dismissed, list):
            problems.append(f'{self._path}: "dismissed" must be a list of server names')
        else:
            for item in raw_dismissed:
                if isinstance(item, str) and item.strip():
                    dismissed.add(item.strip())
                else:
                    problems.append(
                        f'{self._path}: "dismissed" holds {item!r}, which is not a server name'
                    )
        for name in sorted(dismissed & set(servers)):
            dismissed.discard(name)
            problems.append(
                f'{self._path}: "dismissed" names {name!r}, which this file also defines — a '
                "definition written here is switched off with its own flag, so the dismissal "
                "is dropped"
            )
        self._dismissed = dismissed

        # ``disabled_tools`` is a map of server name to the tools of that server this build must
        # not offer. The *server* key is checked the way a server name is checked everywhere
        # else, because a key that cannot name a server is a veto that matches nothing; a tool
        # name is checked only for shape, for the reason given on :meth:`set_tool_disabled`.
        disabled_tools: dict[str, set[str]] = {}
        raw_tools = raw.get("disabled_tools", {})
        if not isinstance(raw_tools, dict):
            problems.append(
                f'{self._path}: "disabled_tools" must be an object of server name -> tool names'
            )
        else:
            for key, names in raw_tools.items():
                owner = str(key).strip()
                if not _NAME.match(owner):
                    problems.append(
                        f'{self._path}: "disabled_tools" names {key!r}, which is not a server name'
                    )
                    continue
                if not isinstance(names, list):
                    problems.append(
                        f'{self._path}: "disabled_tools[{owner}]": must be a list of tool names'
                    )
                    continue
                kept: set[str] = set()
                for item in names:
                    if isinstance(item, str) and _TOOL.match(item.strip()):
                        kept.add(item.strip())
                    else:
                        problems.append(
                            f'{self._path}: "disabled_tools[{owner}]" holds {item!r}, '
                            "which is not a tool name"
                        )
                if kept:
                    disabled_tools[owner] = kept
        self._disabled_tools = disabled_tools

        # ``head_allowed`` is read the way ``disabled`` is — a list of names, checked for shape and
        # not against any advertisement — with the polarity turned around: what is named here is
        # allowed while the person is watching, and everything else is not. Unlike ``dismissed``,
        # this list is allowed to name a server this file also defines: that row's own ``enabled``
        # flag says whether it starts, and this says whether it may be used once it has, which are
        # two questions with two answers. Nothing here can offer a tool that classification, the
        # code-execution rule or the policy has refused — it narrows the offer and never widens it.
        head_allowed: set[str] = set()
        raw_head = raw.get("head_allowed", [])
        if not isinstance(raw_head, list):
            problems.append(f'{self._path}: "head_allowed" must be a list of server names')
        else:
            for item in raw_head:
                if isinstance(item, str) and item.strip():
                    head_allowed.add(item.strip())
                else:
                    problems.append(
                        f'{self._path}: "head_allowed" holds {item!r}, which is not a server name'
                    )
        self._head_allowed = head_allowed

        # ``head_refused`` is the same list, with the polarity of ADR-092's exemption on it
        # (ADR-110). The exempt rows — the browser window this build assembled, and any server
        # acting on the desktop — start allowed, because the chip is *about* them, so absence there
        # means allowed and naming one is the person taking it back. Two lists with opposite
        # defaults, kept apart rather than folded into one with a flag, because a folded list has
        # to answer "is this row's absence a permission or a refusal?" and the only honest answer
        # is "it depends on a row this file has never seen" — the exemption is read off an
        # advertisement, and this file reads none.
        head_refused: set[str] = set()
        raw_refused = raw.get("head_refused", [])
        if not isinstance(raw_refused, list):
            problems.append(f'{self._path}: "head_refused" must be a list of server names')
        else:
            for item in raw_refused:
                if isinstance(item, str) and item.strip():
                    head_refused.add(item.strip())
                else:
                    problems.append(
                        f'{self._path}: "head_refused" holds {item!r}, which is not a server name'
                    )
        self._head_refused = head_refused

        # Removal first. A default this build took out of the product entirely has the row its
        # earlier build seeded deleted before the two repairs that *rewrite* rows run — there is
        # nothing to rewrite a retired row into, and a bundled search row with a missing
        # interpreter must not be the bundle repair's to repoint at an environment this build no
        # longer stages for that package.
        for line in self._retire_default_rows():
            log.warning("mcp servers: %s", line)
        for line in self._repair_superseded():
            log.warning("mcp servers: %s", line)
        # The other repair, for the other way a shipped row can go stale: that one fixes a command
        # line an older build shipped, this one fixes a path this build wrote on another machine.
        # Order does not matter between those two — the first only ever touches uvx lines, the
        # second only ever touches bundled ones — and all three log what they changed rather than
        # doing it quietly, because a file the person never edited has just been edited by this
        # build.
        for line in self._repair_bundle():
            log.warning("mcp servers: %s", line)

        self._problems = tuple(problems)
        for problem in problems:
            log.error("mcp servers: %s", problem)
        if self._servers:
            log.info("mcp servers: %d defined in %s", len(self._servers), self._path)
        vetoed = sum(len(tools) for tools in self._disabled_tools.values())
        if vetoed:
            log.info(
                "mcp servers: %d tool(s) switched off by hand in %s", vetoed, self._path
            )
        if self._head_allowed:
            # Named out loud for the same reason the vetoes are: in head mode this list is the
            # difference between a tool the model can reach and one it cannot, and a person
            # wondering why a server is silent while they watch should not have to open the file.
            log.info(
                "mcp servers: %d server(s) allowed in head mode by hand in %s: %s",
                len(self._head_allowed),
                self._path,
                ", ".join(sorted(self._head_allowed)),
            )
        if self._head_refused:
            # Named for the same reason, from the other side: these are the surfaces the chip would
            # otherwise speak for by default, and a person wondering why the browser or the desktop
            # is silent while they watch should be told a decision was taken, not left to guess one.
            log.info(
                "mcp servers: %d watched surface(s) refused in head mode by hand in %s: %s",
                len(self._head_refused),
                self._path,
                ", ".join(sorted(self._head_refused)),
            )
        return self._problems

    def _retire_default_rows(self) -> list[str]:
        """Delete the rows an earlier build seeded for a default this build no longer ships at all.

        Returns one sentence per row it removed, for the log. The rule and its narrowness are on
        :data:`RETIRED_DEFAULTS`; what differs from :meth:`_repair_superseded` is that there is
        nothing to write in the row's place, so the row and the name go. The two limit numbers are
        panel-written and are not compared: a row that carries them is the same default with
        numbers under it — measured on this machine, the live search row held exactly
        ``max_concurrent: 1, min_gap_ms: 5000`` set through the panel's boxes, and a retirement
        that refused that row over its numbers would leave behind the one installation this whole
        mechanism exists for. The switch is not consulted either, and for the opposite reason the
        supersede repair has: leaving a row switched on, pointing at a package this build stopped
        shipping and cannot run, is not respecting a decision — it is preserving a red row.

        A row that matched also takes its name out of the five lists around it (``disabled``,
        ``dismissed``, ``disabled_tools``, ``head_allowed``, ``head_refused``). Those are decisions
        about a row; with the row gone they would name a server this file no longer holds, the
        same pointed-at-nothing hazard the bundle's classification check refuses for tool vetoes.
        """
        changed: list[str] = []
        for name, server in list(self._servers.items()):
            shipped_shape = any(
                old.name == name
                and server.command == old.command
                and tuple(server.args) == tuple(old.args)
                and server.note == old.note
                for old in RETIRED_DEFAULTS
            )
            module = RETIRED_MODULES.get(name)
            bundled_shape = (
                module is not None
                and is_bundled_command(server.command)
                and tuple(server.args) == ("-m", *module)
            )
            if not (shipped_shape or bundled_shape):
                continue
            was = " ".join([server.command, *server.args])
            del self._servers[name]
            self._disabled.discard(name)
            self._dismissed.discard(name)
            self._head_allowed.discard(name)
            self._head_refused.discard(name)
            self._disabled_tools.pop(name, None)
            changed.append(
                f"{name}: this build no longer ships a default for this server, so the row an "
                f"earlier build that did wrote (`{was}`) has been removed from "
                f"{self._path.name}, along with any veto or grant that named it. A row you "
                "edited yourself — different note, different arguments — would have been left "
                "exactly where you left it; if you want a server under this name anyway, add one "
                "from the MCP panel and it is yours."
            )
        if not changed:
            return []
        try:
            self._write()
        except McpStoreError as exc:
            changed.append(
                f"{self._path}: retired a shipped default for this run but could not write it "
                f"back ({exc.message}) — it will be retired again at the next start"
            )
        return changed

    def _repair_superseded(self) -> list[str]:
        """Replace a shipped default this build no longer ships, when nobody touched it.

        Returns one sentence per entry it changed, for the log. The rule and the reason it is
        drawn this narrowly are on :data:`SUPERSEDED_DEFAULTS`; the write is here rather than in
        that table because a repair that only lives in memory would be re-decided at every start
        and would leave the panel showing a command line the file does not hold.

        A write failure is reported and does not undo the repair: this run works with the line
        this build knows, and the next one is told the same thing again. That is the same shape
        :meth:`add` already has, where a failed write leaves the in-memory entry changed.
        """
        changed: list[str] = []
        shipped = shipped_defaults()
        for old in SUPERSEDED_DEFAULTS:
            server = self._servers.get(old.name)
            current = next((s for s in shipped if s.name == old.name), None)
            if server is None or current is None:
                continue
            if (
                server.command != old.command
                or tuple(server.args) != tuple(old.args)
                # The note is free text, and rewriting it means someone read the entry and made
                # it theirs — which is the one thing this may not overwrite.
                or server.note != old.note
            ):
                continue
            was = " ".join([old.command, *old.args])
            now = " ".join([current.command, *current.args])
            # A row that is still exactly what an earlier build wrote has never been edited by
            # hand, so the one field that may differ from that build's default is the switch —
            # and the switch is also the one field that *build* wrote on the person's behalf. The
            # file cannot tell "they turned it on" from "the build that seeded this row shipped it
            # on", and for this row the difference is a desktop-control server. Measured on
            # 2026-10-27 while installing the bundle into a throwaway directory: the store held a
            # `windows-mcp` row switched on because the build that wrote it shipped it on (see
            # :data:`SUPERSEDED_DEFAULTS`), this repair repointed it at the bundle's interpreter,
            # and the run that followed started it — `mcp: windows-mcp connected (windows-mcp
            # 3.4.11, protocol 2025-11-25, 21 tool(s))`. The permission guard refused the one
            # code-executing tool, which is why nothing worse happened.
            #
            # So when the repair is changing *what the row runs*, and the earlier default was on
            # while this build's is off, the switch goes back to this build's default and the
            # sentence below says who moved it. Two halves of that condition are load-bearing: a
            # row whose command line is unchanged keeps its switch, because nothing about what it
            # runs has changed; and a row whose earlier default was off keeps whatever the person
            # switched on, because then the switch can only be theirs. This can never turn anything
            # on, and it never touches a row somebody edited.
            rearm_off = was != now and old.enabled and not current.enabled
            self._servers[old.name] = replace(
                server,
                command=current.command,
                args=tuple(current.args),
                note=current.note,
                enabled=False if rearm_off else server.enabled,
            )
            if was == now:
                # Reachable: the entry below holds the very line this build ships wherever there
                # is no bundle, so on a development checkout the only thing the repair can change
                # is the sentence under the row (the shape was first measured on this machine on
                # 2026-10-27, on a search entry since retired). Saying "is not one it ships any
                # more" and then printing the same line twice is a log that argues with itself,
                # and a person reading it has no way to tell which half to believe. So the
                # sentence names what actually moved.
                changed.append(
                    f"{old.name}: the command line this build used to ship as a default (`{was}`) "
                    "is still the one it ships, so it has been left alone; what has been replaced "
                    f"in {self._path.name} is the note beside it, which describes how an earlier "
                    f"build of this one ran the row. The switch you set "
                    f"({'on' if server.enabled else 'off'}) was kept."
                )
            elif rearm_off:
                changed.append(
                    f"{old.name}: the command line this build used to ship as a default "
                    f"(`{was}`) is not one it ships any more, so it has been replaced with "
                    f"`{now}` in {self._path.name}. The row was switched on — which is how an "
                    "earlier build of this one shipped it, and this build ships it off — so since "
                    "what it runs has just changed, it is switched off now. If that switch was "
                    "yours, turn it back on in the MCP panel: one click, against leaving a server "
                    "that moves the mouse and the keyboard running on an older build's decision."
                )
            else:
                changed.append(
                    f"{old.name}: the command line this build used to ship as a default "
                    f"(`{was}`) is not one it ships any more, so it has been replaced with "
                    f"`{now}` in {self._path.name}. The switch you set "
                    f"({'on' if server.enabled else 'off'}) was kept."
                )
        if not changed:
            return []
        try:
            self._write()
        except McpStoreError as exc:
            changed.append(
                f"{self._path}: repaired a shipped default for this run but could not write it "
                f"back ({exc.message}) — it will be repaired again at the next start"
            )
        return changed

    def _repair_bundle(self) -> list[str]:
        """Point a bundled row at the bundle this build is in, when it is pointing somewhere else.

        A portable bundle is a folder people move. The rows :meth:`seed_defaults` wrote hold an
        absolute path, because that is what ``mcp/client.py`` starts and what the panel prints, and
        a moved bundle therefore leaves both rows pointing at a drive they are no longer on — with
        no switch on the panel that could fix it, since the panel cannot edit a command line. So a
        row that is *exactly* one this build wrote (a command ending in ``tools/mcp/python/
        python.exe``, arguments exactly ``-m <module>`` for that server) and whose interpreter is
        gone is repointed at the interpreter found from where the build sits now, and the two paths
        are logged.

        Everything else is left alone, including the case that matters most: a command that ends
        any other way is somebody's own Python, at a path this build has no way to know the
        intentions behind. And a row whose arguments have been edited is not this build's line
        either, even when the interpreter is missing — the person is running something of their own
        through it, and repointing it would be guessing.

        When there is no bundle to point at, the row is left exactly as it is and the sentence says
        so. Falling back to the uvx line would be this build quietly changing what a person's
        installation runs, which is the one thing the narrowness above exists to prevent.
        """
        changed: list[str] = []
        stuck: list[str] = []
        for name, server in list(self._servers.items()):
            if not is_bundled_command(server.command) or Path(server.command).is_file():
                continue
            module = MODULES.get(name)
            if module is None or tuple(server.args) != ("-m", *module):
                continue
            found, problem = bundled_server(name, required_version(name))
            if found is None:
                stuck.append(
                    f"{name}: {server.command} is not a file on this machine and there is no "
                    f"bundled environment to point it at instead ({problem}) — the row is left as "
                    "it is, so it will not start until you switch it off or restore the bundle"
                )
                continue
            self._servers[name] = replace(server, command=found.command)
            changed.append(
                f"{name}: the bundled interpreter this row was written against "
                f"({server.command}) is not on this machine, so it now runs "
                f"{found.command} — the bundle this build is in. The switch you set "
                f"({'on' if server.enabled else 'off'}) and the version it carries "
                f"({found.version}) were kept."
            )
        # ``stuck`` lines are returned rather than logged here: the caller logs every line this
        # method produces, and logging in both places would print one sentence twice.
        if not changed:
            return stuck
        try:
            self._write()
        except McpStoreError as exc:
            changed.append(
                f"{self._path}: repointed a bundled row for this run but could not write it "
                f"back ({exc.message}) — it will be repointed again at the next start"
            )
        return changed + stuck

    # -------------------------------------------------------------------------- write

    def add(self, server: OwnServer) -> None:
        """Add or replace one definition, then write the file.

        Raises :class:`McpStoreError` before anything changes if the entry is not usable —
        including a floating version, which is refused here as well as at startup, so a user
        hears about it while they are still looking at the form rather than in a log line after
        a restart.
        """
        if not _NAME.match(server.name):
            raise McpStoreError(
                f"{server.name!r} is not a usable server name: lower-case letters, digits, "
                "'-' and '_', starting with a letter or digit",
                ("name",),
            )
        if server.name in RESERVED_NAMES:
            raise McpStoreError(
                f"{server.name!r} is reserved — it is the name this build's own tools are "
                "filed under, and a server with that name would have its tools shadowed",
                ("name",),
            )
        # What has to be there depends on the transport. A stdio row needs a command; a remote row
        # needs a URL that passes the same rule the hub applies when it dials it, so a definition
        # written through the panel and a file hand-edited while the app was shut are refused by one
        # rule rather than two. The pin rule is not called for a remote row: an address has no
        # version to pin, which is why ``pin_problem`` answers ``None`` for it and why the guard
        # there is classification rather than a pin (ADR-133).
        if server.transport == "streamable-http":
            refusals = (
                ("url", url_problem(server.url)),
                ("headers", headers_problem(server.headers)),
                (
                    "command",
                    None
                    if not server.command.strip()
                    else "a streamable-http server is connected to, not started",
                ),
            )
            for field_name, problem in refusals:
                if problem is not None:
                    raise McpStoreError(problem, (field_name,))
        elif not server.command.strip():
            raise McpStoreError("a server needs a command", ("command",))
        problem = server.pin_problem()
        if problem is not None:
            raise McpStoreError(problem, ("args",))
        self._reload_if_changed()
        self._servers[server.name] = server
        # A definition and a dismissal of the same name contradict each other, and the resolution is
        # the one :meth:`load` already applies to a file hand-written that way: the definition wins
        # and the dismissal goes. Keeping the dismissal would hide the row this person just wrote,
        # and would leave the panel's ``bring back`` pointing at a name that :meth:`dismiss` now
        # refuses — a dead end with a button on it (ADR-081).
        self._dismissed.discard(server.name)
        self._write()

    def remove(self, name: str) -> OwnServer:
        self._reload_if_changed()
        server = self._servers.pop(name, None)
        if server is None:
            raise McpStoreError(
                f"no server named {name!r} in {self._path.name} — only servers defined here can "
                "be removed; one found in another tool's configuration is removed there",
                ("name",),
            )
        self._write()
        return server

    def set_enabled(self, name: str, enabled: bool) -> OwnServer:
        self._reload_if_changed()
        server = self._servers.get(name)
        if server is None:
            raise McpStoreError(
                f"no server named {name!r} in {self._path.name}",
                ("name",),
            )
        # ``replace`` rather than a written-out construction: this record has grown fields twice
        # now, and a hand-listed copy of every field is a field that gets dropped the next time
        # one is added — silently, because the dropped one has a default.
        updated = replace(server, enabled=enabled)
        self._servers[name] = updated
        self._write()
        return updated

    def set_limits(self, name: str, limits: ServerLimits) -> OwnServer:
        """Move one entry's rate limits, and write the file (ADR-091).

        Only the two numbers move. Nothing about the command line is touched, so this cannot become
        a way around the pin rule, and it works on a row that is switched off — the limits belong to
        the definition, and a server that is off today may be switched on tomorrow with the numbers
        it was given.

        The bounds are checked here as well as on the wire, because a hand-edit of the file meets
        them too (``ServerEntry`` refuses an out-of-range value on load) and a value that arrives
        from a caller that skipped the wire model must not reach a gate as a negative number.
        """
        self._reload_if_changed()
        server = self._servers.get(name)
        if server is None:
            raise McpStoreError(
                f"no server named {name!r} in {self._path.name} — only servers defined here can "
                "be limited; one found in another tool's configuration is limited there",
                ("name",),
            )
        if not 0 <= limits.max_concurrent <= MAX_CONCURRENT_MAX:
            raise McpStoreError(
                f"{name}: {limits.max_concurrent} is not a usable cap. Name 0 for no limit, or "
                f"one to {MAX_CONCURRENT_MAX} calls at a time.",
                ("max_concurrent",),
            )
        if not 0 <= limits.min_gap_ms <= MIN_GAP_MS_MAX:
            raise McpStoreError(
                f"{name}: {limits.min_gap_ms} ms is not a usable spacing. Name 0 for no spacing, "
                f"or up to {MIN_GAP_MS_MAX} ms between calls.",
                ("min_gap_ms",),
            )
        updated = replace(
            server, max_concurrent=limits.max_concurrent, min_gap_ms=limits.min_gap_ms
        )
        self._servers[name] = updated
        self._write()
        return updated

    def repin(self, name: str, version: str) -> OwnServer:
        """Move one entry's own package to a new exact version, and write the file (ADR-088).

        Only the version moves. The package name, the runner, every other argument and the
        ``enabled`` flag stay exactly as they were, which matters for any row that carries pins
        beside its package: the retired search row was held to mcp 1.30.0 *because* 2.x dropped
        the module the package imports (ADR-075), and held to playwright 1.64.1 because that
        library's own manifest names the chromium build its browser tools launch (ADR-182) — an
        update that rewrote either ``--with`` argument would have broken the row it was trying to
        refresh, and a hand-written uvx row carrying that shape today is refreshed the same way.
        ``package_spec_of`` picks the first argument that does not start with ``-`` — the same
        argument the pin rule reads — and that one argument is the only thing replaced.

        An entry whose argument carries no version at all — which loads without a problem line and
        is refused only when the hub starts it — is *pinned* by this: the separator comes from the
        runner, so ``uvx windows-mcp`` becomes ``uvx windows-mcp==0.8.8``. An earlier copy of this
        method wrote ``windows-mc@0.8.8`` instead, the name cut short by an ``rfind`` that answered
        ``-1``, and the pin rule accepted the result because a truncated name is still an exact
        version. That is why the spelling lives in ``discovery.pin_spelling`` rather than in two
        lines here.

        The new tag goes back through the entry's own :meth:`OwnServer.pin_problem` before anything
        is written, so an index that answered ``latest`` or ``1.2.x`` is refused here by the same
        rule that refuses a hand-typed floating pin. That is deliberate: the update control must not
        be a way around ADR-022, and the only thing it adds to the store is a version number.
        """
        self._reload_if_changed()
        server = self._servers.get(name)
        if server is None:
            raise McpStoreError(
                f"no server named {name!r} in {self._path.name} — only servers defined here can "
                "be updated; one found in another tool's configuration is updated there",
                ("name",),
            )
        if server.transport != "stdio":
            raise McpStoreError(
                f"{name}: {server.url!r} is an endpoint, not a package, so there is no release "
                "this build can move it to — what a remote server advertises is its own decision "
                "to make",
                ("url",),
            )
        package = package_spec_of(server.spec())
        if package is None:
            raise McpStoreError(
                f"{name}: `{server.command} {' '.join(server.args)}` starts an executable rather "
                "than fetching a package, so there is no release for this build to move it to — "
                "the path is what pins it",
                ("args",),
            )
        # The spelling this entry's ecosystem uses, so `pkg==1.2` stays PEP 440 and `pkg@1.2` stays
        # npm — and an entry with no tag on it yet gets the separator its runner wants rather than a
        # name cut short by a `rfind` that answered -1. See ``discovery.pin_spelling``.
        separator, stem = pin_spelling(server.spec(), package)
        updated = replace(
            server,
            args=tuple(
                f"{stem}{separator}{version}" if arg == package else arg for arg in server.args
            ),
        )
        problem = updated.pin_problem()
        if problem is not None:
            raise McpStoreError(problem, ("args",))
        self._servers[name] = updated
        self._write()
        return updated

    def set_disabled(self, name: str, disabled: bool) -> None:
        """Switch a server whose definition lives somewhere else, by name.

        This is the only way to turn off a server found in another tool's configuration, and it is
        deliberately a name in Maximus's own file rather than an edit to the file that declares it.
        ``mcp/discovery.py`` has refused to write those files since ADR-022 — "a tool that edits
        the config which grants reach is a privilege escalation with a friendly name" — and a
        switch that reaches into ``~/.claude.json`` to flip a server off would break that rule in
        the friendliest possible direction, by changing a configuration another tool owns in
        response to a click in this one.

        A name defined in this file is refused, because it already has a switch: its own
        ``enabled`` flag. Two ways to say the same thing about one row is two ways to disagree.
        """
        cleaned = name.strip()
        if not cleaned or len(cleaned) > 64 or any(c.isspace() for c in cleaned):
            raise McpStoreError(
                f"{name!r} is not a server name — no spaces, at most 64 characters",
                ("name",),
            )
        self._reload_if_changed()
        if cleaned in self._servers:
            raise McpStoreError(
                f"{cleaned!r} is defined in {self._path.name} — it has its own `enabled` flag, "
                "so switch that one rather than naming it here",
                ("name",),
            )
        if disabled:
            self._disabled.add(cleaned)
        else:
            self._disabled.discard(cleaned)
        self._write()

    def dismiss(self, name: str, dismissed: bool) -> None:
        """Take a server this build assembled itself out of the panel, or put it back.

        A *dismissal* is one step past :meth:`set_disabled`. A veto keeps the row on the panel and
        paints it off, because a server found in someone else's configuration is still there and
        still worth naming; a dismissal takes the row away. It exists for one row in particular —
        the browser this build assembles from a runtime and a browser it found on disk (ADR-035).
        That command line is in no file, so there is nothing here to delete, and the only honest
        thing a "remove" button can do is record that this build should stop assembling it and stop
        listing what it assembled.

        It is reversible for the same reason it is not a deletion. The row was not this person's
        work, so taking it away for good would be this build un-measuring the machine because of one
        click; the name stays in this file until it is brought back.

        A name defined in this file is refused, exactly as :meth:`set_disabled` refuses one: a
        definition this file holds is deleted by :meth:`remove`, and a second way to make the same
        row disappear is a second way to disagree about whether it is there.
        """
        cleaned = name.strip()
        if not cleaned or len(cleaned) > 64 or any(c.isspace() for c in cleaned):
            raise McpStoreError(
                f"{name!r} is not a server name — no spaces, at most 64 characters",
                ("name",),
            )
        self._reload_if_changed()
        if cleaned in self._servers:
            raise McpStoreError(
                f"{cleaned!r} is defined in {self._path.name} — it has its own remove, which "
                "deletes the definition rather than dismissing the row",
                ("name",),
            )
        if dismissed:
            self._dismissed.add(cleaned)
        else:
            self._dismissed.discard(cleaned)
        self._write()

    def set_tool_disabled(self, server: str, tool: str, disabled: bool) -> None:
        """Switch one advertised tool off, or back on, by server and name (ADR-068).

        A veto again, for the same reason as :meth:`set_disabled` and one level down. The tool
        belongs to the server that advertises it, and that server's definition may live in
        another tool's configuration — which this build reads and never writes. So the decision
        is a name in Maximus's own file, and it only ever *narrows* what the model is offered:
        nothing here can offer a tool that classification, the code-execution rule or the policy
        has refused.

        The name is not checked against any advertisement, because this file has no idea what any
        server advertises — that check belongs to the command handler, which can see the rows the
        panel is showing. What is checked here is only the shape, so that a stray space or an
        empty name cannot be written into a list where it would match nothing forever.
        """
        cleaned_server = server.strip()
        cleaned_tool = tool.strip()
        if not _NAME.match(cleaned_server):
            raise McpStoreError(
                f"{server!r} is not a usable server name: lower-case letters, digits, '-' and "
                "'_', starting with a letter or digit",
                ("server",),
            )
        if not _TOOL.match(cleaned_tool):
            raise McpStoreError(
                f"{tool!r} is not a usable tool name — it has to be the name the server "
                "advertises, with no spaces and at most 128 characters",
                ("tool",),
            )
        self._reload_if_changed()
        tools = self._disabled_tools.setdefault(cleaned_server, set())
        if disabled:
            tools.add(cleaned_tool)
        else:
            tools.discard(cleaned_tool)
        if not tools:
            # An empty list is not a decision, and leaving it in the file would mean a server
            # that advertises nothing yet still owns a key, and a person reading the file could
            # not tell "everything allowed" from "nothing decided".
            del self._disabled_tools[cleaned_server]
        self._write()

    def set_head_allowed(self, server: str, allowed: bool) -> None:
        """Let one server be used while the person is watching, or take that back (ADR-092).

        A grant rather than a veto, and the only one in this file — which is why the list is written
        in the direction it is. The three veto lists name the exceptions, so a tool or a server that
        appears next week needs nothing written for it to be usable. This one names the permissions,
        so a server added next week is *not* usable in head mode until it is named: the state a new
        row starts in is the state the person chose for every row they can see, and a default of
        "allowed" would be that choice made for them by whoever wrote the server.

        Keyed by name, and not checked against any definition or advertisement, for the same reason
        :meth:`set_tool_disabled` is: the row may be declared in a file this build reads and never
        writes, and this file has no idea what any server advertises. Which rows the panel may offer
        the control for is the command handler's question — it can see the rows.

        The name is checked for shape only, so a stray space cannot be filed away in a list where it
        would match nothing and read, for years, like a decision.
        """
        cleaned = server.strip()
        if not _NAME.match(cleaned):
            raise McpStoreError(
                f"{server!r} is not a usable server name: lower-case letters, digits, '-' and "
                "'_', starting with a letter or digit",
                ("name",),
            )
        self._reload_if_changed()
        if allowed:
            self._head_allowed.add(cleaned)
        else:
            self._head_allowed.discard(cleaned)
        self._write()

    def set_head_refused(self, server: str, refused: bool) -> None:
        """Take one watched surface out of head mode, or put it back (ADR-110).

        The mirror of :meth:`set_head_allowed`, and it exists because the two lists answer
        opposite questions. ``head_allowed`` names permissions, so a server that appears next week
        is refused until it is named — ADR-092's argument, and it still holds for every ordinary
        row. The exempt rows are the surfaces the chip is *about*: the browser window and the
        desktop are what "head" means, so they start allowed and a person names one to take that
        back. Writing a refusal into the allow-list would be the wrong shape twice over — it would
        need a marker saying which kind of entry each name is, and it would put a decision about
        the watched surfaces in the list whose absence already means "no".

        Same shape checks, same no-check-against-definitions rule, same reason: this file reads no
        advertisement, and which rows are exempt is the registry's answer, asked of the rows it has
        seen. The command handler can see the rows, and it is what picks which of these two methods
        to call.
        """
        cleaned = server.strip()
        if not _NAME.match(cleaned):
            raise McpStoreError(
                f"{server!r} is not a usable server name: lower-case letters, digits, '-' and "
                "'_', starting with a letter or digit",
                ("name",),
            )
        self._reload_if_changed()
        if refused:
            self._head_refused.add(cleaned)
        else:
            self._head_refused.discard(cleaned)
        self._write()

    def _refuse_unreadable_write(self) -> None:
        """Refuse to overwrite a file this build could not read (ADR-179 audit).

        The read half has always reported a whole-file failure and kept the last good state in
        memory - :meth:`_reload_if_changed`'s "refusing to merge beats silently choosing a
        side". The write half used to choose that side anyway, one line after the report: the
        next panel click rewrote the file from memory, and every row the person had just typed
        by hand - the comma they were about to fix included - was gone with no refusal saying
        so. The file on disk is the durable thing; while it cannot be parsed, memory holds rows
        that are demonstrably not its contents, so nothing writes until it parses again.
        """
        if not self._unreadable:
            return
        raise McpStoreError(
            f"{self._path} could not be read, so this build will not write its own copy over "
            f"it: {self._unreadable} — repair that file by hand and the panel's changes work "
            "again"
        )

    def _write(self) -> None:
        """Write the file atomically, so a crash cannot leave a half-file behind."""
        self._refuse_unreadable_write()
        # The decisions are written only when they are non-empty: an empty list is not a decision,
        # and a file full of empty keys is a file a person cannot read for what it says. Three of
        # the five are vetoes and two are the head gate's opposite halves, and the rule is the same
        # for all five — a row put back the way it was loses its key rather than holding an empty
        # one, which is also how a ``head_allowed`` row goes back to being refused in head mode and
        # a ``head_refused`` row back to being allowed in it.
        decisions: dict[str, Any] = {}
        if self._disabled:
            decisions["disabled"] = sorted(self._disabled)
        if self._dismissed:
            decisions["dismissed"] = sorted(self._dismissed)
        if self._disabled_tools:
            decisions["disabled_tools"] = {
                server: sorted(tools) for server, tools in sorted(self._disabled_tools.items())
            }
        if self._head_allowed:
            decisions["head_allowed"] = sorted(self._head_allowed)
        if self._head_refused:
            decisions["head_refused"] = sorted(self._head_refused)
        payload: dict[str, Any] = {
            **decisions,
            "servers": {
                name: _entry_payload(server)
                for name, server in sorted(self._servers.items())
            }
        }
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._path.with_name(self._path.name + ".tmp")
            tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
            os.replace(tmp, self._path)  # atomic on Windows and POSIX
        except OSError as exc:
            log.warning("mcp servers: could not write %s: %s", self._path, exc)
            raise McpStoreError(f"could not write {self._path}: {exc}") from exc
        self._file_stamp = _file_stamp(self._path)
        log.info("mcp servers: wrote %d definition(s) to %s", len(self._servers), self._path)

    def _reload_if_changed(self) -> None:
        """Re-read the file if it moved under us, so the next write extends it, not reverts it.

        This object's memory used to be the file's only truth: a person who hand-edited a
        definition into it while the backend ran found the next panel action — a tool toggle, a
        head switch, an update click — rewriting the file from the startup snapshot, their edit
        gone and no line saying so. The rest of this module already concedes the file can move
        (the pin check is re-run at the spawn door for exactly that reason); the write path was
        the half that still assumed it could not. The comparison is a cheap ``stat`` and it only
        re-reads when the stamp disagrees, so the common case costs nothing. When a re-read finds
        a file it cannot parse, the memory keeps the last good state and the file's own problem
        lines say what is wrong with it — refusing to merge beats silently choosing a side.
        That sentence used to describe only the read: one line later the next mutator wrote that
        kept state over the unparseable file anyway, which is the side-choice the sentence
        disclaims. Since the 2026-11-12 audit the refusal is real: a failed re-read arms
        :meth:`_refuse_unreadable_write`, and every mutator calls this method before it changes
        anything, so the refusal lands while the person is still looking at the click and the
        file keeps its bytes. A stamp that has not moved is checked too - the failure may be the
        startup read's, and memory then holds rows that are not in the file at all.
        """
        if _file_stamp(self._path) == self._file_stamp:
            self._refuse_unreadable_write()
            return
        problems = self.load()
        for problem in problems:
            log.warning("mcp servers: re-read after an edit outside this process: %s", problem)
        self._refuse_unreadable_write()
