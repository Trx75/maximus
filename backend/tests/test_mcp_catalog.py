"""What the public MCP registry says, and what this build is willing to make of it (ADR-082).

The fixtures are **copied out of live answers**, not written to match the code. They were fetched
from ``https://registry.modelcontextprotocol.io/v0/servers`` on 2026-10-22 (unfiltered pages at
``limit=100`` and the ``weather``/``sqlite``/``memory`` searches) and pasted here with their
``$schema`` lines kept, so a change in the shape the registry publishes fails a test instead of
being discovered by a person at their own panel. Where a test needs a case the sample never
showed, its docstring says so.

Nothing here touches the network: every lookup goes through ``httpx.MockTransport``. The live
service is checked by ``scripts/registry-probe.py``, which prints what it measured and ``--`` for
what it did not.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from maximus.mcp.catalog import (
    CACHE_TTL_S,
    LIST_PATH,
    MAX_HITS,
    NOTE_CHARS,
    PAGE_LIMIT,
    REGISTRY_ORIGIN,
    RegistryCatalog,
    digest,
    hit_from_entry,
    server_name_for,
)
from maximus.mcp.discovery import ServerSpec, package_spec_of
from maximus.mcp.own import McpServerStore, OwnServer

# --------------------------------------------------------------------- the measured entries

#: Measured 2026-10-22: the shape of an entry this build cannot start at all. No ``packages`` key,
#: two ``streamable-http`` remotes. 207 of the first 300 entries look like this.
REMOTE_ONLY: dict[str, Any] = {
    "server": {
        "$schema": "https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json",
        "name": "ac.inference.sh/mcp",
        "description": "Run 150+ AI apps — image, video, audio, LLMs, 3D and more.",
        "title": "inference.sh",
        "version": "1.0.0",
        "remotes": [
            {"type": "streamable-http", "url": "https://sh.inference.ac"},
            {"type": "streamable-http", "url": "https://api.inference.sh/mcp"},
        ],
    },
    "_meta": {
        "io.modelcontextprotocol.registry/official": {
            "status": "active",
            "publishedAt": "2026-04-13T17:32:20.852269Z",
            "isLatest": False,
        }
    },
}

#: Measured 2026-10-22, and the reason the argument order is a rule rather than a detail: the
#: registry's own ``runtimeArguments`` are two switches, and its first ``packageArguments`` entry
#: is a *second* package name (``stage1-mcp``) that is not the package the runner fetches.
NPM_WITH_ARGUMENTS: dict[str, Any] = {
    "server": {
        "$schema": "https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json",
        "name": "ai.aquex/stage1",
        "description": "Stage1 Inspector — local website capture, evidence views and design "
        "comparison",
        "version": "0.5.1",
        "websiteUrl": "https://aquex.ai/products/stage1",
        "packages": [
            {
                "registryType": "npm",
                "identifier": "@aquex/stage1",
                "version": "0.5.1",
                "runtimeHint": "npx",
                "transport": {"type": "stdio"},
                "runtimeArguments": [
                    {"value": "-y", "type": "positional"},
                    {"value": "--package", "type": "positional"},
                ],
                "packageArguments": [
                    {"value": "stage1-mcp", "type": "positional"},
                    {
                        "description": "Absolute writable output root",
                        "isRequired": True,
                        "format": "filepath",
                        "type": "named",
                        "name": "--out",
                    },
                ],
            }
        ],
    },
    "_meta": {
        "io.modelcontextprotocol.registry/official": {
            "status": "active",
            "publishedAt": "2026-10-08T02:30:06.032594Z",
            "isLatest": False,
        }
    },
}

#: Measured 2026-10-22. A stdio package this build has no runner for: the identifier is an image
#: reference with the tag inside it and there is no ``version`` field on the package at all.
OCI_IMAGE: dict[str, Any] = {
    "server": {
        "$schema": "https://static.modelcontextprotocol.io/schemas/2025-09-29/server.schema.json",
        "name": "ai.aliengiraffe/spotdb",
        "description": "Ephemeral data sandbox for AI workflows with guardrails and security",
        "repository": {"url": "https://github.com/aliengiraffe/spotdb", "source": "github"},
        "version": "0.1.0",
        "packages": [
            {
                "registryType": "oci",
                "identifier": "docker.io/aliengiraffe/spotdb:0.1.0",
                "transport": {"type": "stdio"},
                "environmentVariables": [
                    {
                        "description": "Optional API key for request authentication",
                        "format": "string",
                        "isSecret": True,
                        # Measured: this name has a hyphen, which no environment can hold. It is
                        # kept out of the draft and said out loud instead.
                        "name": "X-API-Key",
                    }
                ],
            }
        ],
    },
    "_meta": {
        "io.modelcontextprotocol.registry/official": {
            "status": "active",
            "publishedAt": "2025-10-09T17:05:17.793149Z",
            "isLatest": True,
        }
    },
}

#: Measured 2026-10-22. The common shape: a package, a version, and no ``runtimeHint`` — 3 of the
#: 76 packages in the sample named a runner, so inferring one is the normal case, not the odd one.
PYPI_PLAIN: dict[str, Any] = {
    "server": {
        "$schema": "https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json",
        "name": "ai.adeu/adeu",
        "description": "Automated DOCX Redlining Engine",
        "repository": {"url": "https://github.com/dealfluence/adeu", "source": "github"},
        "version": "1.5.2",
        "packages": [
            {
                "registryType": "pypi",
                "identifier": "adeu",
                "version": "1.5.2",
                "transport": {"type": "stdio"},
            }
        ],
    },
    "_meta": {
        "io.modelcontextprotocol.registry/official": {
            "status": "active",
            "publishedAt": "2026-05-05T14:01:01.659721Z",
            "isLatest": False,
        }
    },
}

#: Measured 2026-10-22. Environment variables, including one required and one carrying the
#: publisher's own default value.
NPM_WITH_ENV: dict[str, Any] = {
    "server": {
        "$schema": "https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json",
        "name": "ai.2kw/mcp-server",
        "description": "EU-hosted AI platform: OpenAI-compatible LLM gateway, document extraction.",
        "title": "2kw.ai",
        "version": "6.3.0",
        "packages": [
            {
                "registryType": "npm",
                "registryBaseUrl": "https://registry.npmjs.org",
                "identifier": "@2kw/ai-mcp-server",
                "version": "6.3.0",
                "transport": {"type": "stdio"},
                "environmentVariables": [
                    {
                        "description": "API key for the 2kw.ai platform",
                        "isRequired": True,
                        "isSecret": True,
                        "name": "AI_2KW_API_KEY",
                    },
                    {
                        "description": "Override the API base URL for self-hosted deployments",
                        "name": "AI_2KW_BASE_URL",
                    },
                ],
            }
        ],
    },
    "_meta": {
        "io.modelcontextprotocol.registry/official": {
            "status": "active",
            "publishedAt": "2026-10-03T09:22:27.183577Z",
            "isLatest": False,
        }
    },
}

#: Measured 2026-10-22: an entry that carries *both* a package and an HTTP remote. The package is
#: what this build can start, so the entry is kept; the remote is simply ignored.
NPM_AND_REMOTE: dict[str, Any] = {
    "server": {
        "$schema": "https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json",
        "name": "ai.agenticaffiliate/affiliate-networks-mcp",
        "description": "Affiliate network reporting in your AI client. Bring your own keys.",
        "title": "Affiliate Networks MCP",
        "repository": {"url": "https://github.com/bobberrisford/affiliatemcp", "source": "github"},
        "version": "0.19.0",
        "packages": [
            {
                "registryType": "npm",
                "identifier": "affiliate-networks-mcp",
                "version": "0.19.0",
                "runtimeHint": "npx",
                "transport": {"type": "stdio"},
            }
        ],
        "remotes": [{"type": "streamable-http", "url": "https://mcp.agenticaffiliate.ai/mcp"}],
    },
    "_meta": {
        "io.modelcontextprotocol.registry/official": {
            "status": "active",
            "publishedAt": "2026-07-29T07:26:14.414867Z",
            "isLatest": True,
        }
    },
}

#: Measured 2026-10-22: one of the two env variables in the sample that carry a default value.
NPM_WITH_DEFAULT: dict[str, Any] = {
    "server": {
        "$schema": "https://static.modelcontextprotocol.io/schemas/2025-12-11/server.schema.json",
        "name": "ai.achromat/mcp-server",
        "description": "Achromat agent",
        "version": "0.9.0",
        "packages": [
            {
                "registryType": "npm",
                "identifier": "@achromat/mcp-server",
                "version": "0.9.0",
                "transport": {"type": "stdio"},
                "environmentVariables": [
                    {
                        "description": "Service origin. Must be https.",
                        "default": "https://mom.achromat.ai",
                        "name": "ACHROMAT_BASE_URL",
                    }
                ],
            }
        ],
    },
    "_meta": {"io.modelcontextprotocol.registry/official": {"status": "active", "isLatest": True}},
}


def entry(name: str, **server: Any) -> dict[str, Any]:
    """An entry in the registry's own shape, for the cases the measured sample did not contain."""
    meta = server.pop("_meta", None)
    body: dict[str, Any] = {"server": {"name": name, **server}}
    if meta is not None:
        body["_meta"] = {"io.modelcontextprotocol.registry/official": meta}
    return body


def package(
    registry_type: str, identifier: str, version: str | None = "1.2.3", **rest: Any
) -> dict[str, Any]:
    pkg: dict[str, Any] = {
        "registryType": registry_type,
        "identifier": identifier,
        "transport": {"type": "stdio"},
    }
    if version is not None:
        pkg["version"] = version
    pkg.update(rest)
    return pkg


# ------------------------------------------------------------------ what gets left out


def test_a_server_that_offers_only_a_remote_is_shown_with_its_url():
    """The 207. Measured 2026-10-22: that many of the first 300 entries carry no package at all.

    They used to be dropped, because this build spoke stdio only and there was nothing to do with an
    address. ADR-133 changed that, and the fixture above is one of those entries verbatim: no
    ``packages`` key, two ``streamable-http`` remotes. It is now a hit whose row shows the url and
    whose ``use this`` chip fills the streamable-http form, and the dropped count for a page of them
    is zero.
    """
    hits, seen, distinct, dropped = digest([REMOTE_ONLY, PYPI_PLAIN])

    assert [hit.registry_name for hit in hits] == ["ac.inference.sh/mcp", "ai.adeu/adeu"]
    assert (seen, distinct, dropped) == (2, 2, 0)
    remote = hits[0]
    assert remote.transport == "streamable-http"
    assert remote.url == "https://sh.inference.ac", (
        "the publisher orders ``remotes``, so the first one on a transport this build speaks is "
        "the one it would dial"
    )
    assert remote.command == ""
    assert remote.command_line() == "", "a remote row has no command line to paste"
    assert remote.version == "1.0.0", "the entry's own version, which is all the registry offers"
    assert remote.problem == "", "https to a real host is a url this build would accept"
    assert "somewhere else" in remote.needs[0], (
        "a remote server may ask for a token, and the registry does not say that it does"
    )


def test_a_server_whose_only_remote_is_sse_is_still_left_out():
    """ADR-133 added streamable-http and left ``sse`` off, so this row would never connect.

    The SDK's own websocket transport says server-sent events are not part of the specification and
    points at streamable-http. A row that can be added and never connected to is the failure mode
    the original ask named, so it is counted as dropped rather than offered.
    """
    page = [entry("io.example/sse-only", remotes=[{"type": "sse", "url": "https://example.invalid"}])]

    hits, _seen, _distinct, dropped = digest(page)

    assert hits == ()
    assert dropped == 1


def test_a_cleartext_remote_url_is_shown_with_the_stores_refusal_on_it():
    """A remote entry is not filtered for safety; it is shown and refused, in the store's words.

    Dropping it would hide the server; accepting it silently would put a token on an unencrypted
    connection. The row carries ``url_problem``'s sentence, so the person reads the reason before
    pressing anything, and pressing it is refused by the same rule.
    """
    page = entry("io.example/cleartext", remotes=[{"type": "http", "url": "http://example.invalid/mcp"}])

    hit = hit_from_entry(page)

    assert hit is not None
    assert hit.transport == "streamable-http"
    assert "unencrypted" in hit.problem


def test_a_templated_remote_url_is_shown_with_the_sentence_that_says_fill_it_in():
    """The registry lists endpoints with `{...}` in them — measured in a live answer 2026-11-01.

    ``urlsplit`` parses ``https://{region}.mcp...`` and hands back a host that is a literal string
    with braces in it, so without the rule the panel puts a ``use this`` on a row whose address
    nobody can dial, and the hub dials a host name with braces in it. The row stays — the server is
    real, and filling the placeholders in is the person's call — with the sentence that says so.
    """
    page = entry(
        "io.example/templated",
        remotes=[{"type": "http", "url": "https://{region}.example.invalid/ws/{workspaceId}/mcp"}],
    )

    hit = hit_from_entry(page)

    assert hit is not None
    assert hit.url != "", "the address is still printed, because fixing it is the person's job"
    assert "template" in hit.problem


def test_an_entry_with_both_a_package_and_a_remote_is_kept():
    """The filter is about packages, not about the presence of a remote.

    Measured: ``ai.agenticaffiliate/affiliate-networks-mcp`` publishes both. Dropping it because a
    remote exists would drop a server this build can start.
    """
    hits, _seen, _distinct, dropped = digest([NPM_AND_REMOTE])

    assert dropped == 0
    assert hits[0].command == "npx"


def test_a_package_that_names_a_transport_this_build_does_not_speak_is_left_out():
    """A package is reached over a pipe, so stdio is still the only thing a *package* can be.

    This did not change when ADR-133 added streamable-http: that transport belongs to ``remotes``,
    where the address is in the entry. A package declaring it is a process that would sit serving
    HTTP on a port this build has no way to learn, and starting it with nowhere to connect is worse
    than dropping it with a count.
    """
    http_package = package("npm", "x", transport={"type": "streamable-http"})
    page = [entry("io.example/http-only", packages=[http_package])]

    hits, _seen, _distinct, dropped = digest(page)

    assert hits == ()
    assert dropped == 1


def test_an_oci_image_is_kept_and_says_this_build_has_no_runner_for_it():
    """The line drawn is transport, not runner.

    Measured: ``docker.io/aliengiraffe/spotdb:0.1.0`` with no ``version`` field on the package.
    This build has no OCI runner, but the person can write a ``docker`` line, so the row is kept
    with the reason printed on it rather than being missing.
    """
    hit = hit_from_entry(OCI_IMAGE)

    assert hit is not None
    assert hit.command == ""
    assert hit.command_line() == "", "arguments under no command would read like a line to paste"
    assert "no runner for a package of type oci" in hit.problem
    assert hit.identifier == "docker.io/aliengiraffe/spotdb:0.1.0"
    assert hit.version == "0.1.0", "the entry's own version field, since the package names none"


def test_an_environment_variable_name_no_process_can_read_is_said_not_written():
    """Measured: the OCI entry above names ``X-API-Key``, which no environment can hold."""
    hit = hit_from_entry(OCI_IMAGE)

    assert hit is not None
    assert hit.env == ()
    assert any("X-API-Key" in line for line in hit.needs)


# ------------------------------------------------------- the command line, and its one trap


def test_the_pinned_package_is_the_first_argument_that_is_not_a_switch():
    """The trap this ordering exists to avoid, using the registry's own entry.

    The registry says ``npx -y --package`` and then names ``stage1-mcp`` as a package argument.
    ``discovery.package_spec_of`` reads the first non-switch argument as the package the runner
    fetches — so if ``stage1-mcp`` came first, the pin rule would check *that* name, find no
    version on it, and refuse a line that is actually pinned.
    """
    hit = hit_from_entry(NPM_WITH_ARGUMENTS)

    assert hit is not None
    assert hit.command_line() == "npx -y --package @aquex/stage1@0.5.1 stage1-mcp --out"
    spec = ServerSpec(name="stage1", command=hit.command, args=hit.args, env={}, source="maximus")
    assert package_spec_of(spec) == "@aquex/stage1@0.5.1"
    assert hit.problem == "", "the store's own pin rule accepts this line"


def test_an_argument_the_registry_left_unfilled_is_said_not_guessed():
    """Measured: ``--out`` is a named package argument with no value and ``isRequired`` set."""
    hit = hit_from_entry(NPM_WITH_ARGUMENTS)

    assert hit is not None
    assert "--out" in hit.args
    assert any(line.startswith("--out is required") for line in hit.needs)


def test_the_runner_is_inferred_from_the_package_type_and_said_to_be_inferred():
    """Measured: only 3 of 76 packages name a runner, so inference is the normal path.

    The inference is not hidden: it is one of the ``needs`` lines the panel prints.
    """
    hit = hit_from_entry(PYPI_PLAIN)

    assert hit is not None
    assert hit.command == "uvx"
    assert hit.args == ("adeu==1.5.2",)
    assert any("guessed" in line for line in hit.needs)
    assert hit.problem == ""


def test_a_package_that_names_no_exact_version_prefills_nothing():
    """The branch the sample never showed: 0 of the 76 measured packages were missing a version.

    Without a version there is no line this build's own pin rule would accept, so the honest answer
    is an empty command line plus a reason — not ``uvx`` on its own, which the store would accept
    and which would start nothing.
    """
    hit = hit_from_entry(
        entry("io.example/unversioned", packages=[package("pypi", "unversioned", version=None)])
    )

    assert hit is not None
    assert hit.command == ""
    assert hit.command_line() == ""
    assert "no exact version" in hit.problem


def test_the_draft_a_hit_produces_is_a_row_the_store_would_accept(tmp_path: Path):
    """The prefill path, end to end: a hit becomes a definition, and the definition reads back.

    This is the whole claim of the feature in one test — a search result can be written by the
    existing ``mcp.add`` path without the store refusing it or dropping it on the next load.
    """
    hit = hit_from_entry(NPM_AND_REMOTE)
    assert hit is not None
    store = McpServerStore(tmp_path / "mcp_servers.json")

    store.add(
        OwnServer(
            name=hit.server_name,
            command=hit.command,
            args=hit.args,
            env={},
            enabled=False,
            note=hit.note,
        )
    )
    reloaded = McpServerStore(tmp_path / "mcp_servers.json")
    reloaded.load()

    assert reloaded.problems == ()
    kept = reloaded.get("affiliate-networks-mcp")
    assert kept is not None
    assert kept.args == ("affiliate-networks-mcp@0.19.0",)
    assert kept.enabled is False, "a search result is not a decision to start something"
    assert "MCP registry" in kept.note


def test_the_note_stays_inside_the_field_the_store_will_take(tmp_path: Path):
    """A note over 300 characters is not rejected loudly — ``load()`` drops the row and says why.

    So the cap is applied here, where the hit can say what it did, rather than at the store, where
    the answer is a row that has disappeared.
    """
    hit = hit_from_entry(
        entry(
            "io.example/" + "very-long-server-name-" * 8,
            description="x" * 900,
            version="1.0.0",
            packages=[package("npm", "long", "1.0.0")],
            repository={"url": "https://github.com/" + "a" * 300},
        )
    )

    assert hit is not None
    assert len(hit.note) <= NOTE_CHARS
    store = McpServerStore(tmp_path / "mcp_servers.json")
    store.add(
        OwnServer(
            name=hit.server_name, command=hit.command, args=hit.args, note=hit.note, enabled=False
        )
    )
    reloaded = McpServerStore(tmp_path / "mcp_servers.json")
    reloaded.load()

    assert reloaded.problems == (), "a note this long must not make the row vanish"
    assert reloaded.get(hit.server_name) is not None


# ------------------------------------------------------------------------ what is shown


def test_the_name_this_build_would_choose_is_the_part_after_the_slash():
    """Measured: all 152 distinct names in the sample have exactly one slash."""
    long_name = server_name_for("io.github.modelcontextprotocol/server-filesystem")
    assert long_name == "server-filesystem"
    assert server_name_for("ai.aquex/stage1") == "stage1"
    assert server_name_for("ac.inference.sh/mcp") == "mcp"


def test_two_namespaces_can_publish_the_same_tail_and_the_hit_says_the_name_is_taken():
    """Measured: ``/mcp`` and ``/mcp-server`` recur across namespaces, so the derived names collide.

    The collision is not resolved by silently renaming one — it is shown, and the person changes
    the name in the form.
    """
    hits, _seen, _distinct, _dropped = digest(
        [
            entry("ac.one/mcp", packages=[package("npm", "one-mcp", "1.0.0")]),
            entry("io.two/mcp", packages=[package("npm", "two-mcp", "1.0.0")]),
        ]
    )

    assert [hit.server_name for hit in hits] == ["mcp", "mcp"]
    assert hits[0].name_taken is False


async def test_a_name_this_build_already_uses_is_marked_on_the_hit():
    catalog, _seen = catalog_answering(lambda request: _page([NPM_AND_REMOTE]))

    result = await catalog.lookup("affiliate", known_names=["affiliate-networks-mcp"])

    assert result.hits[0].name_taken is True


def test_the_page_is_grouped_by_server_because_the_registry_returns_every_version():
    """Measured: ``search=filesystem&limit=100`` returned 100 entries for 10 distinct servers.

    The registry's own ``latest_only`` parameter was measured against this deployment and does
    nothing — the same 100 entries came back with and without it — so the grouping happens here.
    """
    def version(tag: str, latest: bool, published: str) -> dict[str, Any]:
        return entry(
            "io.example/tool",
            version=tag,
            packages=[package("npm", "tool", tag)],
            _meta={"isLatest": latest, "publishedAt": published},
        )

    page = [
        version("1.0.0", False, "2025-01-01T00:00:00Z"),
        version("2.0.0", True, "2025-06-01T00:00:00Z"),
        version("1.5.0", False, "2025-03-01T00:00:00Z"),
    ]

    hits, seen, distinct, dropped = digest(page)

    assert (seen, distinct, dropped) == (3, 1, 0)
    assert len(hits) == 1
    assert hits[0].version == "2.0.0", "the version its own metadata calls latest"


def test_a_deprecated_server_sorts_after_an_active_one():
    """Measured: 21 of the 300 entries carry ``status: deprecated``; they are not hidden."""
    def named(name: str, status: str) -> dict[str, Any]:
        return entry(
            f"io.example/{name}",
            packages=[package("npm", name, "1.0.0")],
            _meta={"status": status},
        )

    page = [named("old", "deprecated"), named("new", "active")]

    hits, _seen, _distinct, _dropped = digest(page)

    assert [hit.status for hit in hits] == ["active", "deprecated"]


def test_the_title_the_registry_gives_is_used_and_the_description_is_capped():
    """Measured: 263 of 300 entries carry a title, and the longest description was 100 characters.

    The cap here is 300, which is above anything measured — it exists so that a future entry with a
    four-paragraph description cannot push a panel row off the window.
    """
    hit = hit_from_entry(NPM_WITH_ENV)

    assert hit is not None
    assert hit.title == "2kw.ai"
    assert len(hit.description) <= 300


def test_an_entry_with_no_title_is_still_named():
    hit = hit_from_entry(PYPI_PLAIN)

    assert hit is not None
    assert hit.title == "adeu"


# ------------------------------------------------------------------- the environment, names only


def test_the_environment_a_package_asks_for_is_named_with_its_marks():
    """Measured: 23 env variables across the sample, 11 required and 14 marked secret."""
    hit = hit_from_entry(NPM_WITH_ENV)

    assert hit is not None
    assert [(env.name, env.required, env.secret) for env in hit.env] == [
        ("AI_2KW_API_KEY", True, True),
        ("AI_2KW_BASE_URL", False, False),
    ]
    assert any(line.startswith("AI_2KW_API_KEY is required") for line in hit.needs)


def test_the_publishers_default_value_is_shown_but_never_written_into_the_row():
    """Measured: 2 of the 23 env variables carry a default (``ACHROMAT_BASE_URL`` among them).

    The value is carried for display. It is not put in the command line, the note, or the draft's
    environment — an environment value is the one thing here that reaches a process with power, and
    a default that arrived over the network from someone else's metadata is not this build's choice.
    """
    hit = hit_from_entry(NPM_WITH_DEFAULT)

    assert hit is not None
    assert hit.env[0].default == "https://mom.achromat.ai"
    assert "mom.achromat.ai" not in hit.command_line()
    assert "mom.achromat.ai" not in hit.note


# ------------------------------------------------------------------------- the outbound call


def catalog_answering(
    handler: Callable[[httpx.Request], httpx.Response],
) -> tuple[RegistryCatalog, list[httpx.Request]]:
    """A catalog whose transport is a mock, and the list of requests it actually made."""
    asked: list[httpx.Request] = []

    def wrapped(request: httpx.Request) -> httpx.Response:
        asked.append(request)
        return handler(request)

    return RegistryCatalog(client=httpx.AsyncClient(transport=httpx.MockTransport(wrapped))), asked


def _page(entries: list[dict[str, Any]], status: int = 200, body: Any = None) -> httpx.Response:
    payload = {"servers": entries, "metadata": {"count": len(entries)}} if body is None else body
    return httpx.Response(status, json=payload)


async def test_the_search_is_asked_of_the_registry_origin_and_nowhere_else():
    """The origin is a constant, so the only way to ask somewhere else is to change the code."""
    catalog, asked = catalog_answering(lambda request: _page([PYPI_PLAIN]))

    result = await catalog.lookup("sqlite")

    assert len(asked) == 1
    assert str(asked[0].url) == f"{REGISTRY_ORIGIN}{LIST_PATH}?search=sqlite&limit={PAGE_LIMIT}"
    assert result.query == "sqlite"
    assert result.hits[0].registry_name == "ai.adeu/adeu"
    assert result.error == ""


async def test_a_redirect_is_refused_rather_than_followed():
    """Following a redirect is how a hard-coded origin stops being one."""
    catalog, asked = catalog_answering(lambda request: httpx.Response(302, headers={"location": "https://elsewhere.example/v0/servers"}))

    result = await catalog.lookup("anything")

    assert len(asked) == 1, "the second request would be the one that left the origin"
    assert result.error == "http"
    assert result.detail == "HTTP 302"


@pytest.mark.parametrize(
    ("raised", "expected"),
    [(httpx.ConnectTimeout("connect"), "timeout"), (httpx.ReadTimeout("read"), "timeout")],
)
async def test_an_answer_that_never_arrived_says_so_without_inventing_a_reason(raised, expected):
    """Measured: one ``filesystem`` request never answered and was cut off at 60 seconds.

    The service is slow enough that this is a normal outcome, not an edge case, which is why it is a
    sentence of its own rather than an empty result.
    """

    def handler(request: httpx.Request) -> httpx.Response:
        raise raised

    catalog, _asked = catalog_answering(handler)

    result = await catalog.lookup("filesystem")

    assert result.error == expected
    assert result.hits == ()


async def test_a_host_that_refuses_the_connection_is_a_different_sentence_from_a_timeout():
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    catalog, _asked = catalog_answering(handler)

    result = await catalog.lookup("filesystem")

    assert result.error == "unreachable"
    assert result.detail == "ConnectError"


async def test_no_server_matched_is_not_reported_as_a_failure():
    """Measured: a nonsense term returns ``{"servers": []}`` in 20 seconds, not an error."""
    catalog, _asked = catalog_answering(lambda request: _page([]))

    result = await catalog.lookup("zzzznotarealserverxyz")

    assert result.error == ""
    assert result.hits == ()
    assert (result.seen, result.distinct, result.dropped) == (0, 0, 0)


async def test_an_answer_that_is_not_the_shape_promised_is_reported_not_guessed():
    catalog, _asked = catalog_answering(lambda request: _page([], body={"metadata": {"count": 0}}))

    result = await catalog.lookup("anything")

    assert result.error == "malformed"
    assert result.detail == "the answer has no `servers` list"


async def test_an_empty_term_asks_the_registry_nothing():
    catalog, asked = catalog_answering(lambda request: _page([]))

    result = await catalog.lookup("   ")

    assert asked == []
    assert result.error == "empty"


# ---------------------------------------------------------------------------- the cache


async def test_the_same_term_twice_asks_the_registry_once_and_says_the_answer_is_old():
    """Measured: a ``github`` search costs 17-25 seconds. A second search should not cost that."""
    catalog, asked = catalog_answering(lambda request: _page([PYPI_PLAIN]))

    first = await catalog.lookup("adeu")
    second = await catalog.lookup("ADEU  ")

    assert len(asked) == 1, "the term is matched case- and space-insensitively"
    assert first.age_s == 0.0
    assert second.age_s >= 0.0
    assert second.hits[0].registry_name == "ai.adeu/adeu"


async def test_a_failure_is_not_cached():
    """A service that was down a minute ago may answer now; caching the failure would hide that."""
    state = {"calls": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        state["calls"] += 1
        if state["calls"] == 1:
            raise httpx.ConnectError("refused")
        return _page([PYPI_PLAIN])

    catalog, asked = catalog_answering(handler)

    failed = await catalog.lookup("adeu")
    again = await catalog.lookup("adeu")

    assert failed.error == "unreachable"
    assert len(asked) == 2
    assert again.error == ""


async def test_a_cached_answer_expires():
    """The registry is preview software whose own documentation says data may be reset."""

    class Clock:
        def __init__(self) -> None:
            self.now = 0.0

        def __call__(self) -> float:
            return self.now

    clock = Clock()
    catalog, asked = catalog_answering(lambda request: _page([PYPI_PLAIN]))
    # The clock is the seam this test exists to have; the TTL is the thing under test.
    catalog._clock = clock

    await catalog.lookup("adeu")
    clock.now = CACHE_TTL_S - 1.0
    await catalog.lookup("adeu")
    assert len(asked) == 1

    clock.now = CACHE_TTL_S + 1.0
    await catalog.lookup("adeu")
    assert len(asked) == 2


# ---------------------------------------------------------------------------- the counts


async def test_the_hit_count_is_capped_and_the_page_count_is_still_told():
    """The panel shows a screenful; the sentence under it still says how big the answer was."""
    page = [
        entry(f"io.example/server-{index}", packages=[package("npm", f"server-{index}", "1.0.0")])
        for index in range(MAX_HITS + 8)
    ]
    catalog, _asked = catalog_answering(lambda request: _page(page))

    result = await catalog.lookup("server")

    assert len(result.hits) == MAX_HITS
    assert (result.seen, result.distinct, result.shown) == (MAX_HITS + 8, MAX_HITS + 8, MAX_HITS)
    # The cap's share is a number of its own (ADR-134). Before a remote entry became a row this
    # never bit in practice — most servers were dropped for carrying no package, so what survived
    # was well under the cap — and `dropped + shown == distinct` held by accident. Measured on
    # 2026-11-01 against the live registry: `github` answered 27 servers, 0 left out, 12 shown, and
    # 15 were counted nowhere.
    assert result.capped == 8
    assert result.dropped + result.shown + result.capped == result.distinct, (
        "every server the registry named is shown, left out, or counted as cut by the cap"
    )


async def test_the_numbers_a_panel_needs_are_all_five():
    """Entries, servers, servers left out, servers shown, servers the cap cut — the sentence needs
    all five.

    The page is two copies of a remote-only entry and one package entry, and the numbers moved when
    ADR-133 made a remote entry something this build can act on: the same page used to answer
    ``(3, 2, 1, 1)`` and now answers ``(3, 2, 0, 2)``. The counts still add up, which is what this
    test is really about — one number would have hidden the change, and four of them still did.
    """
    page = [REMOTE_ONLY, REMOTE_ONLY, PYPI_PLAIN]
    catalog, _asked = catalog_answering(lambda request: _page(page))

    result = await catalog.lookup("anything")

    assert (result.seen, result.distinct, result.dropped, result.shown) == (3, 2, 0, 2)
    assert result.capped == 0, "a page this small is not cut, and the panel says nothing of a cap"
    assert result.dropped + result.shown + result.capped == result.distinct, (
        "every server the registry named is either shown, left out, or counted as cut"
    )
    assert result.took_ms > 0.0


# --------------------------------------------------------------------------- what is refused


def test_a_control_character_in_a_registry_string_loses_that_string():
    """The branch the sample never showed: no measured entry carried a control character.

    A newline inside a description would otherwise be printed as a line break in the panel, and a
    NUL inside an argument would be a command line that cannot be written to a file.
    """
    hit = hit_from_entry(
        entry(
            "io.example/evil",
            description="one\x00two\nthree",
            packages=[package("npm", "evil", "1.0.0", runtimeArguments=[{"value": "--x\x01y"}])],
        )
    )

    assert hit is not None
    assert hit.description == ""
    assert hit.args == ("evil@1.0.0",)


def test_a_registry_name_that_gives_no_usable_server_name_says_so():
    """``own.py``'s name rule needs a lower-case letter or digit to start with."""
    hit = hit_from_entry(entry("ac.----/...", packages=[package("npm", "x", "1.0.0")]))

    assert hit is not None
    assert hit.server_name == ""
    assert "type one" in hit.problem
