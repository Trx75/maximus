"""Discovery, pinning and classification: what a tool *is*, before anything may run.

Every number and name asserted here is a measurement, not a guess. The 25 browser tool names are
the ones this machine's Playwright server advertised on 2026-10-14 and advertised again, unchanged,
on 2026-10-31; the 21 desktop tool names are the ones ``windows-mcp`` 0.8.8 advertises. Both are
captured in **tracked** files under ``fixtures/mcp-captures/``, written by
``scripts/mcp-capture.py`` and compared against the literal lists below by checks in this file.
(There were three servers and
three lists until 2026-11-14: the 38 search names of ``noapi-google-search-mcp`` 0.3.2 left the
project with the tool itself, on the person's word — ADR-183 — and the pins that guarded its default
row became the retirement pins below.) They used to be citations: the
browser list rested on ``data/mcp-probe/tools.txt``, a 17-line probe summary — 25 names, each with
its required keys and property names — and the desktop list on a second file in the same place, both
under the ``data/`` directory ``.gitignore`` line 48 ignores wholesale. That is the difference
between evidence and a reference to a file no one can regenerate. The point of pinning those lists
to a test is that the permission table in ``mcp/registry.py`` is written against them: if a server
changes and the table does not, this file fails rather than the assistant quietly offering a tool
nobody classified on purpose.

Nothing here starts a subprocess — except one transport test (ADR-179) that plants a real
child precisely to pin what a cancelled spawn has to do to it, and even that child is only
started, never served. Discovery is read-only by claim, and the read-only claim
is checked by comparing file bytes, not by trusting the code's intent.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import re
import socket
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from maximus.browser.discovery import BROWSER_SERVER
from maximus.config import AppConfig, McpConfig, PermissionsConfig
from maximus.mcp.client import (
    MAX_RESULT_IMAGE_BYTES,
    MAX_RESULT_IMAGE_TOTAL_BYTES,
    MAX_RESULT_IMAGES,
    McpHub,
    ResultImage,
    ServerStatus,
    _ListingTimeout,
    _result_parts,
    _Transport,
    child_environment,
    describe_start_failure,
)
from maximus.mcp.discovery import (
    DiscoveryReport,
    ServerSpec,
    apply_pin,
    claude_user_config_path,
    discover,
    headers_problem,
    package_spec_of,
    pin_problem,
    pin_spelling,
    url_problem,
)
from maximus.mcp.lifecycle import McpOwner
from maximus.mcp.own import (
    DEFAULT_SERVERS,
    McpServerStore,
    McpStoreError,
    OwnServer,
    required_version,
)
from maximus.mcp.registry import (
    MAX_ARGS_SUMMARY,
    ToolRegistry,
    classify,
    summarise_arguments,
)
from maximus.mcp.validation import InvalidSchema, compile_schema, unknown_arguments
from maximus.permissions.policy import EFFECTS
from maximus.process_guard import parent_alive
from tests.conftest import wait_for

#: The measured capture. Kept literal on purpose: a test that re-derived this list from the
#: registry would pass even if the registry had drifted from the server.
MEASURED_TOOLS = [
    "browser_close",
    "browser_resize",
    "browser_console_messages",
    "browser_handle_dialog",
    "browser_emulate_media",
    "browser_evaluate",
    "browser_file_upload",
    "browser_drop",
    "browser_find",
    "browser_fill_form",
    "browser_press_key",
    "browser_type",
    "browser_navigate",
    "browser_navigate_back",
    "browser_network_requests",
    "browser_network_request",
    "browser_run_code_unsafe",
    "browser_take_screenshot",
    "browser_snapshot",
    "browser_click",
    "browser_drag",
    "browser_hover",
    "browser_select_option",
    "browser_tabs",
    "browser_wait_for",
]

#: The second measured capture: what ``uvx windows-mcp==0.8.8 serve`` advertised on this
#: machine on 2026-10-20, in the order the server sent it. The package is 0.8.8 and the
#: server's own ``serverInfo.version`` is 4.1.1 — two different numbers for one thing, which is
#: why the pin names the package and the capture names both.
MEASURED_DESKTOP_TOOLS = [
    "App",
    "Click",
    "Clipboard",
    "ControlStatus",
    "DisplayInventory",
    "FileSystem",
    "Move",
    "MultiEdit",
    "MultiSelect",
    "Notification",
    "PowerShell",
    "Process",
    "Registry",
    "Scrape",
    "Screenshot",
    "Scroll",
    "Shortcut",
    "Snapshot",
    "Type",
    "Wait",
    "WaitFor",
]

#: The committed captures, and the only thing the lists above are allowed to be checked against.
#: They are written by ``scripts/mcp-capture.py`` — the only writer they have — and named after the
#: package version they were taken from, so a pin change lands as a new file and a stale comparison
#: fails rather than quietly measuring the old server. They used to sit under ``data/mcp-probe/``,
#: which ``.gitignore`` line 48 ignores wholesale: the lists above were typed into this file, the
#: captures that justified them were untracked local files nothing could regenerate, and
#: ``portable-probe.mjs`` read one of them as the expected desktop list for a *release*. Three
#: things that could drift with nothing noticing, which is what the checks below are for.
CAPTURE_DIR = Path(__file__).resolve().parents[2] / "fixtures" / "mcp-captures"


def capture_pin(server: str) -> str:
    """The version a capture's file name claims.

    For a shipped row that is the pin written in ``mcp_servers.json``, which is what
    ``required_version`` returns. The browser server has no row — ``browser/discovery.py`` assembles
    it from what the machine has — so its pin is the version the installed package's own
    ``package.json`` declares, and the only record of that version this repository holds is the file
    name the capture script chose. Hence the second half: exactly one browser capture, and its pin
    read back out of its own name. ``scripts/mcp-capture.py --check`` is the strict version of this
    check — it re-reads the installed package and fails when it no longer matches a committed file.
    """
    if server != BROWSER_SERVER:
        return required_version(server)
    found = sorted(CAPTURE_DIR.glob(f"{server}-*.json"))
    assert len(found) == 1, (
        f"expected exactly one committed {server} capture, found {[f.name for f in found]} — "
        "run scripts/mcp-capture.py"
    )
    return found[0].stem[len(server) + 1 :]


def capture(server: str) -> dict[str, Any]:
    """One committed capture, at the version this build pins for that server."""
    path = CAPTURE_DIR / f"{server}-{capture_pin(server)}.json"
    assert path.is_file(), f"no committed capture at {path} — run scripts/mcp-capture.py"
    loaded: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return loaded


def committed_captures() -> list[str]:
    """Every server that has a capture, read off the directory rather than typed in here."""
    return sorted(path.stem.rsplit("-", 1)[0] for path in CAPTURE_DIR.glob("*.json"))


#: Measured: ``browser_console_messages`` requires ``level``. Used below as an argument test
#: that comes from the server's own schema rather than from one we invented.
MEASURED_CONSOLE_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "level": {"type": "string", "enum": ["error", "warning", "info", "debug"]},
        "all": {"type": "boolean"},
        "filename": {"type": "string"},
    },
    "required": ["level"],
    "additionalProperties": False,
    "$schema": "http://json-schema.org/draft-07/schema#",
}


def tool(name: str, schema: dict[str, Any] | None = None) -> dict[str, Any]:
    """An advertised tool, in the shape the SDK returns (measured: ``inputSchema``)."""
    return {"name": name, "description": f"the {name} tool", "inputSchema": schema or {}}


# ------------------------------------------------------------------------ discovery


def write_user_config(path: Path, servers: dict[str, Any]) -> Path:
    path.write_text(json.dumps({"mcpServers": servers}), encoding="utf-8")
    return path


def test_the_pinned_entry_this_machine_actually_has_is_resolved(tmp_path: Path):
    """The user's own entry, with a pin applied, is what Maximus starts.

    Measured on this machine: ``~/.claude.json`` defines
    ``{"type": "stdio", "command": "npx", "args": ["@playwright/mcp@latest"]}``. The pin is
    what turns that into something startable.
    """
    user = write_user_config(
        tmp_path / ".claude.json",
        {"playwright": {"type": "stdio", "command": "npx", "args": ["@playwright/mcp@latest"]}},
    )
    report = discover(
        enabled=("playwright",),
        pins={"playwright": "@playwright/mcp@0.0.83"},
        cwd=tmp_path,
        user_config=user,
    )
    assert report.problems == ()
    assert [s.name for s in report.servers] == ["playwright"]
    assert report.servers[0].args == ("@playwright/mcp@0.0.83",)
    assert report.servers[0].source == "claude-user"
    assert str(user) in report.read_from


def test_discovery_never_writes_to_the_configuration_it_reads(tmp_path: Path):
    """ADR-022's read-only rule, proven by bytes rather than by reading the code.

    These files decide what an assistant can reach. A discovery step that "helpfully"
    rewrote one would be a privilege escalation with a friendly name, so the file has to
    come back bit-identical — including a config Maximus refused to use.
    """
    user = write_user_config(
        tmp_path / ".claude.json",
        {
            "playwright": {"command": "npx", "args": ["@playwright/mcp@latest"]},
            # Still a transport this build refuses (ADR-133 took ``http`` onto the list and left
            # ``sse`` off it), so the file holding a refused entry is the file the rule is about.
            "broken": {"type": "sse", "url": "https://example.invalid/sse"},
        },
    )
    project = tmp_path / ".mcp.json"
    project.write_text("{ not json", encoding="utf-8")
    before = (user.read_bytes(), project.read_bytes())

    report = discover(enabled=("playwright", "broken"), cwd=tmp_path, user_config=user)

    assert (user.read_bytes(), project.read_bytes()) == before
    assert report.servers == ()


def test_a_floating_version_is_refused_and_the_fix_is_named(tmp_path: Path):
    """``@latest`` is right for an interactive tool and wrong for a permission policy.

    The tool list is what the effect table is written against, so a floating version means
    the policy can change without anything in Maximus changing. The refusal has to name the
    remedy, because a refusal that only says "no" is a mystery to whoever reads it.
    """
    spec = ServerSpec(
        name="playwright",
        command="npx",
        args=("@playwright/mcp@latest",),
        source="claude-user",
    )
    problem = pin_problem(spec)
    assert problem is not None
    assert "[mcp].pins" in problem
    assert "latest" in problem
    assert discover(
        enabled=("playwright",),
        cwd=tmp_path,
        user_config=write_user_config(
            tmp_path / ".claude.json", {"playwright": {"command": "npx", "args": list(spec.args)}}
        ),
    ).servers == ()


def test_the_pin_refusal_names_the_file_the_fix_actually_belongs_in():
    """Two owners, two remedies, one rule.

    ``[mcp].pins`` is read for a server found in someone else's configuration and never for one
    this build owns, so a refusal that points an owned entry at that key sends the person to a
    setting with no effect. The refusal is one function either way — the difference is the
    sentence, not the test the version has to pass.
    """
    floating = ("@scope/pkg@1.2.x",)
    ours = ServerSpec(name="pkg", command="npx", args=floating, source="maximus")
    theirs = ServerSpec(name="pkg", command="npx", args=floating, source="claude-user")

    ours_problem = pin_problem(ours)
    theirs_problem = pin_problem(theirs)
    assert ours_problem is not None and theirs_problem is not None
    assert "this app's own server definition" in ours_problem, ours_problem
    assert "[mcp].pins" in theirs_problem, theirs_problem
    assert "[mcp].pins" not in ours_problem, "the wrong file is not offered as the fix"
    # The rule itself does not care who owns it: both are refused, and both name the tag.
    assert "1.2.x" in ours_problem and "1.2.x" in theirs_problem


def test_a_switched_off_server_is_skipped_and_still_named(tmp_path: Path):
    """Off is not absent, and it is not broken.

    The row has to survive the switch: the panel is where the same name gets turned back on, and
    a server that vanished from the report would leave "why is there no browser" answerable only
    by reading the source. The spec travels so the row can still show the command line it was
    read from, and which file declared it.
    """
    user = write_user_config(
        tmp_path / ".claude.json",
        {"github": {"command": "docker", "args": ["run", "-i", "--rm", "mcp/github"]}},
    )

    report = discover(enabled=("github",), cwd=tmp_path, user_config=user, disabled=("github",))

    assert report.servers == (), "a vetoed server is not started"
    assert report.problems == (), "a vetoed server is not a fault either"
    assert [s.name for s in report.skipped] == ["github"]
    assert report.skipped[0].command == "docker"
    assert report.skipped[0].source == "claude-user"


def test_the_veto_is_checked_before_the_version_rule(tmp_path: Path):
    """A server this build refuses to start is not also reported as a version problem.

    Both rules refuse, but they answer different questions, and the panel shows only one line
    per server. Ordering them the other way round would tell someone who has just switched a
    floating server off that its version is wrong — and invite them to fix a thing that is no
    longer running.
    """
    report = discover(
        enabled=("playwright",),
        cwd=tmp_path,
        user_config=write_user_config(
            tmp_path / ".claude.json",
            {"playwright": {"command": "npx", "args": ["@playwright/mcp@latest"]}},
        ),
        disabled=("playwright",),
    )

    assert report.problems == ()
    assert [s.args for s in report.skipped] == [("@playwright/mcp@latest",)]


def test_a_veto_overrides_a_definition_of_the_same_name_from_anywhere(tmp_path: Path):
    """The veto is a name, so it wins over every file that declares that name.

    This is the defect the list exists to close: an entry switched off in Maximus's own file used
    to be hidden from discovery, which meant the definition of that same name in
    ``~/.claude.json`` was the only one left standing — so the server started anyway, under a row
    that said it was off.
    """
    own_file = tmp_path / "own.json"
    own_file.write_text(
        json.dumps(
            {
                "servers": {"github": {"command": "uvx", "args": ["github-mcp==1.0.0"]}},
                "disabled": ["github"],
            }
        ),
        encoding="utf-8",
    )
    store = McpServerStore(own_file)
    store.load()

    report = discover(
        enabled=("github",),
        cwd=tmp_path,
        own_servers=store.definitions(),
        user_config=write_user_config(
            tmp_path / ".claude.json", {"github": {"command": "docker", "args": ["mcp/github"]}}
        ),
        disabled=store.disabled_names,
    )

    assert report.servers == ()
    # The definition that wins is the local one, so the row shows the command line the user wrote.
    assert [s.command for s in report.skipped] == ["uvx"]


def test_a_veto_matches_a_name_this_build_would_not_have_chosen(tmp_path: Path):
    """The veto names servers as the other files spell them, not as this build would.

    Measured: a key of ``"My Server"`` in ``~/.claude.json`` is discovered under that name, so a
    list that only accepted lower-case-with-dashes could not switch off a server whose name has
    a space in it. The name rule belongs to the definitions this file writes, not to the names it
    refuses to start.
    """
    user = write_user_config(
        tmp_path / ".claude.json", {"My Server": {"command": "uvx", "args": ["srv==1.0.0"]}}
    )

    report = discover(
        enabled=("My Server",), cwd=tmp_path, user_config=user, disabled=("My Server",)
    )

    assert report.servers == ()
    assert [s.name for s in report.skipped] == ["My Server"]


@pytest.mark.parametrize(
    ("command", "args", "pinned"),
    [
        ("npx", ("@playwright/mcp@0.0.83",), True),
        ("npx", ("@playwright/mcp@latest",), False),
        ("npx", ("@playwright/mcp",), False),
        ("npx", ("--yes", "@playwright/mcp@0.0.83"), True),
        ("npx", ("@playwright/mcp@^0.0.83",), False),
        ("npx", ("@playwright/mcp@1.2.x",), False),
        ("npx", ("@playwright/mcp@1.X",), False),
        ("npx", ("@playwright/mcp@1.*",), False),
        ("npx", ("@playwright/mcp@1.2",), False),
        ("npx", ("@playwright/mcp@1.2.3",), True),
        ("npx", ("@playwright/mcp@1.2.3-rc.1",), True),
        ("uvx", ("mcp-server-fetch==2025.4.10",), True),
        ("uvx", ("mcp-server-fetch>=2025.4.10",), False),
        ("uvx", ("mcp-server-fetch==1.2",), True),
        ("uvx", ("mcp-server-fetch==1.2.x",), False),
        ("uvx", ("mcp-server-fetch",), False),
        (r"C:\tools\playwright-mcp.cmd", (), True),
    ],
)
def test_the_pin_rule_applies_to_package_runners_only(command: str, args, pinned: bool):
    """An absolute path is a pin by construction; a package runner is not.

    ``@0.0.83`` and ``==2025.4.10`` are pins because each names one version. ``^0.0.83``
    is not: it names a range, and a range can move between two launches of the same build
    exactly as ``@latest`` can. ``--yes`` is a flag rather than the package name — the
    first non-flag argument is what a runner fetches.

    The two ecosystems' short forms are deliberately not treated alike. ``1.2.x`` floats
    everywhere, because the placeholder says "the newest of this line" in words. ``1.2``
    floats on npm, where it is a prefix match on every ``1.2.x``, and does not float under
    PEP 440, where ``==1.2`` names the ``1.2.0`` release and excludes ``1.2.1``. Refusing
    the second one would refuse a legitimate pin, which is why the rule is asked which
    runner it is looking at rather than reading the tag alone.
    """
    spec = ServerSpec(name="s", command=command, args=args)
    assert (pin_problem(spec) is None) is pinned


def test_a_pin_lives_in_maximus_config_and_not_in_the_users_file(tmp_path: Path):
    """The user's file keeps saying ``@latest``; the pin is ours to hold and to audit."""
    spec = ServerSpec(name="playwright", command="npx", args=("@playwright/mcp@latest",))
    pinned = apply_pin(spec, {"playwright": "@playwright/mcp@0.0.83"})
    assert pinned.args == ("@playwright/mcp@0.0.83",)
    assert spec.args == ("@playwright/mcp@latest",), "the original is never mutated"
    assert apply_pin(spec, {}) is spec
    assert package_spec_of(ServerSpec(name="x", command="node", args=("server.js",))) is None


def test_a_found_server_is_not_started_unless_it_was_enabled(tmp_path: Path):
    """Having a server configured for another tool is not the same as configuring it here."""
    user = write_user_config(
        tmp_path / ".claude.json",
        {
            "playwright": {"command": "npx", "args": ["@playwright/mcp@0.0.83"]},
            "browser-use": {"command": "uvx", "args": ["browser-use-mcp==1.2.3"]},
        },
    )
    report = discover(enabled=("playwright",), cwd=tmp_path, user_config=user)
    assert [s.name for s in report.servers] == ["playwright"]
    assert report.problems == ()


def test_enabling_a_server_that_does_not_exist_says_what_does(tmp_path: Path):
    user = write_user_config(
        tmp_path / ".claude.json", {"playwright": {"command": "npx", "args": ["x@1.0.0"]}}
    )
    report = discover(enabled=("playwright", "github"), cwd=tmp_path, user_config=user)
    assert [s.name for s in report.servers] == ["playwright"]
    assert len(report.problems) == 1
    assert "'github'" in report.problems[0]
    assert "known: playwright" in report.problems[0]


def test_an_unsupported_transport_is_reported_rather_than_skipped(tmp_path: Path):
    """A server the user can see in their own config must not vanish without a reason.

    ``sse`` is the example now. It used to be ``http``, which this build refused until ADR-133 put
    streamable-http on the supported list; the rule this test is about is not which transports are
    on the list, it is that a transport that is *not* on it gets a sentence naming what the file
    said rather than a row that quietly has no tools.
    """
    user = write_user_config(
        tmp_path / ".claude.json",
        {"remote": {"type": "sse", "url": "https://example.invalid/sse"}},
    )
    report = discover(enabled=("remote",), cwd=tmp_path, user_config=user)
    assert report.servers == ()
    assert "transport 'sse'" in report.problems[0]
    assert "streamable-http" in report.problems[0], (
        "the refusal names the transport that replaced the one the file asks for"
    )


@pytest.mark.parametrize(
    ("spelling", "expected"),
    [
        ("streamable-http", "streamable-http"),
        ("streamableHttp", "streamable-http"),
        ("http", "streamable-http"),
        ("stdio", "stdio"),
    ],
)
def test_the_transport_spellings_the_ecosystem_disagrees_on_all_read_alike(
    tmp_path: Path, spelling: str, expected: str
):
    """Claude Desktop writes ``streamableHttp``, the older spec text writes ``http``.

    One canonical name in the spec is what keeps the store, the hub and the panel describing the
    same entry in the same words; the aliases live in one table in ``discovery`` rather than in a
    comparison at each of the three doors.
    """
    entry: dict[str, Any] = {"type": spelling}
    if expected == "streamable-http":
        entry["url"] = "https://example.invalid/mcp"
    else:
        entry["command"] = "npx"
        entry["args"] = ["@playwright/mcp@0.0.83"]
    user = write_user_config(tmp_path / ".claude.json", {"remote": entry})
    report = discover(enabled=("remote",), cwd=tmp_path, user_config=user)
    assert report.problems == (), report.problems
    assert report.servers[0].transport == expected


def test_a_remote_entry_in_someone_elses_config_is_resolved_not_refused(tmp_path: Path):
    """ADR-133: an ``http`` entry in ``~/.claude.json`` was a problem line. It is a server now.

    The headers travel with it, and the spec carries no command — a remote definition is connected
    to, not started, and a spec that kept an empty command field would let a reader assume the
    command was lost somewhere.
    """
    user = write_user_config(
        tmp_path / ".claude.json",
        {
            "remote": {
                "type": "http",
                "url": "https://example.invalid/mcp",
                "headers": {"Authorization": "Bearer something"},
            }
        },
    )
    report = discover(enabled=("remote",), cwd=tmp_path, user_config=user)
    assert report.problems == (), report.problems
    spec = report.servers[0]
    assert spec.transport == "streamable-http"
    assert spec.url == "https://example.invalid/mcp"
    assert spec.command == ""
    assert spec.headers == {"Authorization": "Bearer something"}
    described = spec.describe()
    assert described["url"] == "https://example.invalid/mcp"
    assert described["header_keys"] == ["Authorization"], (
        "the row carries the header's name and never its value, as env_keys have always done"
    )
    assert "something" not in json.dumps(described)


@pytest.mark.parametrize(
    ("url", "needle"),
    [
        ("ftp://example.invalid/mcp", "starts with 'ftp'"),
        ("https://user:token@example.invalid/mcp", "never shown back to the page"),
        ("http://example.invalid/mcp", "travels unencrypted"),
        ("https://", "names no host"),
        ("https://example.invalid:99999/mcp", "cannot be parsed"),
        ("https://example.invalid:0/mcp", "port 0"),
        ("https://example.invalid/a b", "whitespace"),
        # Measured in a live registry answer on 2026-11-01, not invented: the `playwright` search
        # offered this as a server this build could dial.
        ("https://{region}.mcp.example.invalid/ws/{workspaceId}/mcp", "a template rather than an"),
        ("https://example.invalid/{path}", "a template rather than an"),
        ("https://" + "a" * 500, "longer than 500"),
        ("", "needs a url"),
    ],
)
def test_a_url_that_cannot_be_dialed_is_refused_with_its_own_sentence(url: str, needle: str):
    """Every refusal is a different sentence, because every one has a different fix.

    The cleartext case is the one worth arguing about. A header is where a remote server's token
    goes, and over plain http to a host that is not this machine that token crosses the network in
    the clear — so this build refuses it and names https as the fix, which is the same shape as
    ADR-022's refusal: the unsafe thing is not silently allowed, and the sentence says what to do.
    """
    problem = url_problem(url)
    assert problem is not None
    assert needle in problem, f"{url!r} answered {problem!r}, which does not say {needle!r}"


@pytest.mark.parametrize(
    "url",
    [
        "https://example.invalid/mcp",
        "https://example.invalid",
        "http://127.0.0.1:9001/mcp",
        "http://localhost:9001/mcp",
        "http://[::1]:9001/mcp",
        "https://example.invalid/mcp?token=1",
    ],
)
def test_a_url_that_can_be_dialed_is_accepted(url: str):
    assert url_problem(url) is None


@pytest.mark.parametrize(
    "headers",
    [
        {"Authorization": "Bearer x"},
        {"X-Api-Key": "k"},
    ],
)
def test_an_ordinary_header_is_accepted(headers: dict[str, str]):
    assert headers_problem(headers) is None


@pytest.mark.parametrize(
    ("headers", "needle"),
    [
        ({"Authorization": ""}, "empty value"),
        ({"Bad Header": "x"}, "bare token"),
        ({"X-Y": "a\nb"}, "control character"),
        ({"Host": "example.invalid"}, "belongs to the transport"),
        ({"Mcp-Session-Id": "abc"}, "belongs to the transport"),
        ({f"X-Key-{n}": "v" for n in range(20)}, "at most 16"),
        ({"X-Key": "x" * 2001}, "longer than 2000"),
    ],
)
def test_a_header_that_would_steer_the_transport_is_refused(headers: dict[str, str], needle: str):
    """``Host`` and ``Mcp-Session-Id`` decide what the request *is*, so a row cannot set them."""
    problem = headers_problem(headers)
    assert problem is not None
    assert needle in problem


def test_a_malformed_config_is_a_problem_line_not_a_silent_skip(tmp_path: Path):
    bad = tmp_path / ".claude.json"
    bad.write_text("{ not json", encoding="utf-8")
    report = discover(enabled=("playwright",), cwd=tmp_path, user_config=bad)
    assert report.servers == ()
    assert any("not valid JSON" in p for p in report.problems)

    wrong = tmp_path / "wrong.json"
    wrong.write_text(
        json.dumps({"mcpServers": {"a": {"command": "npx", "args": "not-a-list"}}}),
        encoding="utf-8",
    )
    report = discover(enabled=("a",), cwd=tmp_path, user_config=wrong)
    assert any("args that are not a list" in p for p in report.problems)

    nameless = tmp_path / "nameless.json"
    nameless.write_text(json.dumps({"mcpServers": {"a": {"args": ["x@1.0.0"]}}}), encoding="utf-8")
    report = discover(enabled=("a",), cwd=tmp_path, user_config=nameless)
    assert any("has no command" in p for p in report.problems)


def test_maximus_own_entries_win_over_a_discovered_one(tmp_path: Path):
    """An override that does not require editing anyone else's configuration."""
    user = write_user_config(
        tmp_path / ".claude.json",
        {"playwright": {"command": "npx", "args": ["@playwright/mcp@0.0.47"]}},
    )
    report = discover(
        enabled=("playwright",),
        cwd=tmp_path,
        user_config=user,
        own_servers=[
            {"name": "playwright", "command": "npx", "args": ["@playwright/mcp@0.0.83"]}
        ],
    )
    assert report.servers[0].source == "maximus"
    assert report.servers[0].args == ("@playwright/mcp@0.0.83",)


def test_describe_never_shows_environment_values():
    """A server's env may hold a token; the UI and the log get the key names only."""
    spec = ServerSpec(
        name="s", command="npx", args=("x@1.0.0",), env={"API_TOKEN": "super-secret"}
    )
    described = json.dumps(spec.describe())
    assert "super-secret" not in described
    assert "API_TOKEN" in described


def test_a_server_gets_its_declared_env_and_not_this_process_environment(monkeypatch):
    """A server added from the panel is third-party code.

    It gets the variables its own configuration declares, plus the SDK's curated base — and
    not the environment of the process that starts it, which is where the model credential
    sits. The code this test pins used to merge ``os.environ`` whenever a server declared one
    variable, on the theory that the SDK would otherwise wipe ``PATH``; measured against
    mcp 1.30.0 the SDK merges onto its own allowlist, so the merge bought only the leak
    (ADR-052).
    """
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-must-not-travel")
    monkeypatch.setenv("MAXIMUS_LLM_API_KEY", "maximus-must-not-travel")
    spec = ServerSpec(
        name="s",
        command="npx",
        args=("x@1.0.0",),
        env={"API_TOKEN": "declared-by-the-owner"},
    )
    child = child_environment(spec)
    assert child["API_TOKEN"] == "declared-by-the-owner"
    assert "sk-must-not-travel" not in child.values()
    assert "maximus-must-not-travel" not in child.values()
    # The property the discarded merge claimed to protect: PATH still reaches the child.
    assert child["PATH"] == os.environ["PATH"]


def test_a_declared_variable_wins_over_the_inherited_base():
    """An owner who writes ``PATH`` into a server's own entry means it."""
    spec = ServerSpec(name="s", command="npx", env={"PATH": "/chosen/by/the/owner"})
    assert child_environment(spec)["PATH"] == "/chosen/by/the/owner"


# The two tests that stood here pinned ADR-182's ``child_environment`` naming of a staged
# ``tools\ms-playwright`` for stdio children — a mechanism introduced for the bundled
# ``google-search`` row and retired with that row on 2026-11-14 (ADR-183). The node-side wrappers
# keep their own ``PLAYWRIGHT_BROWSERS_PATH`` line inside their ``.cmd`` files, and
# ``browser/discovery.py`` reads the staged cache for its own ``--executable-path`` decision, in
# the environment it runs in — neither goes through ``child_environment``. The ADR-052 sealing
# tests above are what ``child_environment`` now has to answer to, with no conditional name on the
# base at all.


def test_the_user_config_path_honours_claude_config_dir(monkeypatch, tmp_path: Path):
    """Guessing this path would be exactly the assumption the brief forbids."""
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    assert claude_user_config_path() == tmp_path / ".claude.json"
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert claude_user_config_path() == Path.home() / ".claude.json"


def test_an_empty_report_is_a_shape_not_a_crash():
    report = DiscoveryReport()
    assert report.by_name() == {}
    assert discover(enabled=(), cwd=Path.cwd(), user_config=Path("does-not-exist.json")) == (
        DiscoveryReport(servers=(), problems=(), read_from=())
    )


# ------------------------------------------------------------------ Maximus's own servers


def store_at(tmp_path: Path) -> McpServerStore:
    return McpServerStore(tmp_path / "mcp_servers.json")


def own(name: str, *args: str, **kwargs: Any) -> OwnServer:
    return OwnServer(name=name, command=kwargs.pop("command", "npx"), args=args, **kwargs)


def test_the_store_round_trips_a_definition_through_the_file_it_writes(tmp_path: Path):
    """A definition added from the panel has to be there after a restart.

    The file is the durable thing; the in-memory dict is a cache of it. Reloading from disk is
    the only way to tell the two apart in a test.
    """
    store = store_at(tmp_path)
    store.add(own("filesystem", "mcp-server-filesystem==1.4.2", note="the project folder"))

    reloaded = store_at(tmp_path)
    reloaded.load()

    assert reloaded.problems == ()
    kept = reloaded.get("filesystem")
    assert kept is not None, "the entry that was just written has to read back"
    assert kept == store.get("filesystem")
    assert kept.note == "the project folder"


def test_an_edit_made_to_the_file_while_the_backend_runs_survives_the_next_click(
    tmp_path: Path,
):
    """The write path used to treat its startup snapshot as the file's only truth.

    A definition hand-edited into ``mcp_servers.json`` while the app was up met the next panel
    action — a toggle, a limit, an update click — as a rewrite from that snapshot: the person's
    row was gone, and no line said so. The rest of the module already concedes the file can
    move (the pin check is re-run at the spawn door for exactly that reason); the write path
    was the half that still assumed it could not. The mutators re-read on a changed stamp now,
    and this test is the round trip of the case that used to eat an edit.
    """
    store = store_at(tmp_path)
    store.add(own("filesystem", "mcp-server-filesystem==1.4.2"))

    # What a hand edit is observable as from inside this process: the file says something
    # this store has not read. Another store object over the same path stands in for the
    # editor, because the file — not the object — is the thing being preserved.
    editor = store_at(tmp_path)
    editor.load()
    editor.add(own("hand-added", "some-server==2.3.4"))

    store.set_enabled("filesystem", False)

    after = store_at(tmp_path)
    after.load()
    assert after.get("hand-added") is not None, "the toggle rewrote the file over the hand edit"
    kept = after.get("filesystem")
    assert kept is not None and not kept.enabled, "and the toggle itself still has to land"


def test_a_file_this_build_cannot_parse_is_never_written_over(tmp_path: Path):
    """(C10, 2026-11-12 audit) A corrupt file is reported, kept, and never overwritten.

    The read half always reported whole-file corruption and kept the last good state in memory;
    the write half then chose a side anyway. A person whose hand-edit left a trailing comma saw
    the panel carry on from the startup rows, and the next click wrote the file from memory:
    every row they had typed - including the one with the comma they were about to fix - gone,
    with no refusal saying so. The refusal now lands on the write: the bytes stay exactly as
    their edit left them until the file parses again.
    """
    store = store_at(tmp_path)
    store.add(own("filesystem", "mcp-server-filesystem==1.4.2"))
    path = tmp_path / "mcp_servers.json"

    def hand_write(text: str) -> None:
        """Leave bytes the way a human edit leaves them - and a stamp the store cannot miss.

        ``_file_stamp`` is ``st_mtime_ns``, and a store write plus a fixture write can land in
        one clock tick; an un-bumped mtime would exercise the stamp-match branch, not the
        corrupt-file one. A person's edit is always a new timestamp.
        """
        path.write_text(text, encoding="utf-8")
        stamp = path.stat()
        os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 10_000_000))

    broken = (
        '{"servers": {"hand-row": {"command": "uvx", "args": ["hand-mcp==1.0.0"]}},, '
        '"disabled": ["filesystem"]}'
    )
    hand_write(broken)

    with pytest.raises(McpStoreError) as refused:
        store.set_enabled("filesystem", False)

    assert "could not be read" in refused.value.message
    assert "Expecting" in refused.value.message, "the parse error travels with the refusal"
    assert path.read_text(encoding="utf-8") == broken, "the person's file was written over"
    assert store.problems, "the file's own problem line is still on the record"

    # And the refusal is the file's state, not one click's: it lifts when the file parses.
    hand_write(
        json.dumps({"servers": {"hand-row": {"command": "uvx", "args": ["hand-mcp==1.0.0"]}}})
    )
    store.add(own("third-row", "third-mcp==3.0.0"))  # no raise: the edit fixed the file
    after = store_at(tmp_path)
    after.load()
    row = after.get("hand-row")
    assert row is not None and row.command == "uvx", "the hand row rode through, as edited"
    assert after.get("third-row") is not None, "and the next write extended the repaired file"
    assert after.get("filesystem") is None, "memory wrote its old rows back - another side-choice"


def test_a_floating_version_is_refused_while_the_form_is_still_open(tmp_path: Path):
    """The pin rule, applied before the entry is written rather than in a log line later.

    A server Maximus owns has no excuse for floating: ``@latest`` moves the tool list the
    permission table is written against (ADR-022), and a user who hears about it after a restart
    has already lost the context to fix it.
    """
    store = store_at(tmp_path)

    with pytest.raises(McpStoreError) as refused:
        store.add(own("playwright", "@playwright/mcp@latest"))

    assert refused.value.fields == ("args",)
    assert "for example `@playwright/mcp@" in refused.value.message, (
        "the refusal names a version that would be accepted, in this entry's own package"
    )
    assert store.entries() == (), "and nothing was written"
    assert not (tmp_path / "mcp_servers.json").exists()


def test_the_reserved_name_is_refused_with_the_reason_it_is_reserved(tmp_path: Path):
    """``maximus`` is where the built-in tools are filed; a server taking it is shadowed."""
    store = store_at(tmp_path)

    with pytest.raises(McpStoreError) as refused:
        store.add(own("maximus", "anything@1.0.0"))

    assert refused.value.fields == ("name",)
    assert "shadowed" in refused.value.message


@pytest.mark.parametrize("name", ["PlayWright", "has space", "-lead", "_lead", ""])
def test_a_name_that_could_make_a_tool_name_ambiguous_is_refused(tmp_path: Path, name: str):
    """Tool names are ``<server>_<remote>``, so a name with punctuation makes them unreadable."""
    store = store_at(tmp_path)

    with pytest.raises(McpStoreError) as refused:
        store.add(own(name, "anything@1.0.0"))

    assert refused.value.fields == ("name",)


def test_removing_a_server_someone_else_owns_says_where_it_lives(tmp_path: Path):
    """The panel can only delete what Maximus's own file defines.

    A server found in ``~/.claude.json`` is listed here because listing is read-only; deleting it
    from this file would be a no-op that looked like a success, and editing their file is the
    rule ADR-022 keeps.
    """
    store = store_at(tmp_path)

    with pytest.raises(McpStoreError) as refused:
        store.remove("playwright")

    assert "another tool's configuration" in refused.value.message
    assert refused.value.fields == ("name",)


def test_one_bad_entry_does_not_take_the_good_ones_with_it(tmp_path: Path):
    """The promise ``load`` makes, checked against a hand-edit.

    A typo in one server must not cost every other server, and must not stop the assistant from
    starting. The bad entry is reported with its name so the fix is obvious.
    """
    path = tmp_path / "mcp_servers.json"
    path.write_text(
        json.dumps(
            {
                "servers": {
                    "good": {"command": "npx", "args": ["good-mcp@1.0.0"]},
                    "typo": {"cmd": "npx", "args": ["typo-mcp@1.0.0"]},
                    "maximus": {"command": "npx", "args": ["x@1.0.0"]},
                }
            }
        ),
        encoding="utf-8",
    )
    store = store_at(tmp_path)

    problems = store.load()

    assert [server.name for server in store.entries()] == ["good"]
    assert len(problems) == 2
    assert any("typo" in problem and "cmd" in problem for problem in problems)
    assert any("maximus" in problem and "reserved" in problem for problem in problems)


def test_the_standard_mcp_servers_spelling_is_accepted(tmp_path: Path):
    """The format is close enough to the standard one that an entry copies straight across."""
    path = tmp_path / "mcp_servers.json"
    path.write_text(
        json.dumps({"mcpServers": {"copied": {"command": "uvx", "args": ["srv==2.0.0"]}}}),
        encoding="utf-8",
    )
    store = store_at(tmp_path)

    assert store.load() == ()
    assert [server.name for server in store.entries()] == ["copied"]


def test_a_corrupt_file_is_a_problem_line_and_not_a_crash(tmp_path: Path):
    path = tmp_path / "mcp_servers.json"
    path.write_text("{ not json", encoding="utf-8")
    store = store_at(tmp_path)

    problems = store.load()

    assert len(problems) == 1 and "could not be read" in problems[0]
    assert store.entries() == ()


def test_a_disabled_entry_is_listed_but_not_started(tmp_path: Path):
    """"Why is there no browser" needs an answer, so off is shown rather than hidden."""
    store = store_at(tmp_path)
    store.add(own("one", "a-mcp@1.0.0"))
    store.add(own("two", "b-mcp@1.0.0"))
    store.set_enabled("two", False)

    assert [server.name for server in store.entries()] == ["one", "two"]
    # Every entry is handed to discovery, on and off alike. Hiding the off one is how a
    # switched-off server let a *different* definition of the same name win — the one sitting in
    # ~/.claude.json — while the panel said this build had turned that name off.
    assert [entry["name"] for entry in store.definitions()] == ["one", "two"]
    assert store.is_disabled("two") is False, "an entry's own flag is not the file's veto list"

    reloaded = store_at(tmp_path)
    reloaded.load()
    off = reloaded.get("two")
    assert off is not None, "the entry has to read back before its switch can be read"
    assert off.enabled is False, "off survives a restart, as written"


def test_the_file_also_holds_names_it_refuses_to_start(tmp_path: Path):
    """A name with no definition here can still be switched off here.

    The servers this build can see come from three files, and it may only write its own. So the
    off switch for a server declared somewhere else has to be a name in *this* file — which is
    what makes the panel able to offer a switch on a row it cannot edit.
    """
    store = store_at(tmp_path)
    store.load()

    store.set_disabled("github", True)

    reloaded = store_at(tmp_path)
    reloaded.load()
    assert reloaded.problems == ()
    assert reloaded.disabled_names == frozenset({"github"})
    assert reloaded.is_disabled("github") is True
    assert json.loads((tmp_path / "mcp_servers.json").read_text(encoding="utf-8"))["disabled"] == [
        "github"
    ]

    store.set_disabled("github", False)
    again = store_at(tmp_path)
    again.load()
    assert again.disabled_names == frozenset(), "turning it back on has to be written, not recalled"
    assert "disabled" not in json.loads(
        (tmp_path / "mcp_servers.json").read_text(encoding="utf-8")
    ), "an empty veto list is not written at all"


def test_the_veto_list_refuses_a_name_this_file_already_defines(tmp_path: Path):
    """Two switches for one server is how a server ends up on while its row says off.

    An entry written here carries its own ``enabled`` flag. Naming that same entry in the veto
    list would leave the file holding two answers to one question, and the panel showing one of
    them.
    """
    store = store_at(tmp_path)
    store.add(own("one", "a-mcp@1.0.0"))

    with pytest.raises(McpStoreError) as refused:
        store.set_disabled("one", True)
    assert "its own `enabled` flag" in str(refused.value)
    assert store.disabled_names == frozenset()


def test_a_bad_name_in_the_veto_list_is_a_problem_line_and_not_a_crash(tmp_path: Path):
    """The file is meant to be edited by hand, so a hand-typed mistake gets a sentence.

    A name with a space in it is *not* one of those mistakes. Measured: discovery accepts
    ``{"My Server": {...}}`` from ``~/.claude.json`` and the veto matches it, so the list this
    file holds has to accept what the other files can declare — even though this file would
    refuse the same string as the name of one of its own definitions.
    """
    path = tmp_path / "mcp_servers.json"
    path.write_text(
        json.dumps({"servers": {}, "disabled": ["github", "My Server", 7]}), encoding="utf-8"
    )
    store = store_at(tmp_path)

    problems = store.load()

    assert store.disabled_names == frozenset({"github", "My Server"}), "the good names still count"
    assert len(problems) == 1 and "not a server name" in problems[0], problems


def test_a_dismissed_name_reads_back_after_a_restart(tmp_path: Path):
    """A row removed from the panel has to stay removed, or the removal was only a scroll.

    The browser row has no definition to delete, so the only thing a removal can write is the name
    (ADR-081). If that name does not come back, the next start assembles the command line again and
    the row reappears in front of the person who just removed it.
    """
    store = store_at(tmp_path)
    store.load()

    store.dismiss("playwright", True)

    written = json.loads((tmp_path / "mcp_servers.json").read_text(encoding="utf-8"))
    assert written["dismissed"] == ["playwright"]

    reloaded = store_at(tmp_path)
    reloaded.load()
    assert reloaded.problems == ()
    assert reloaded.dismissed_names == frozenset({"playwright"})
    assert reloaded.is_dismissed("playwright") is True
    assert reloaded.disabled_names == frozenset(), "a dismissal is its own key, not the veto list"

    store.dismiss("playwright", False)
    again = store_at(tmp_path)
    again.load()
    assert again.dismissed_names == frozenset(), "bringing it back has to be written, not recalled"
    assert "dismissed" not in json.loads(
        (tmp_path / "mcp_servers.json").read_text(encoding="utf-8")
    ), "an empty dismissal list is not written at all"


def test_a_dismissal_refuses_a_name_this_file_defines(tmp_path: Path):
    """A definition written here has a remove that deletes it, and that is the one to use.

    Dismissing one would leave the file holding a definition and a decision that it is not to be
    listed: two answers to one question, and a row that comes back with the definition the person
    believed they had deleted.
    """
    store = store_at(tmp_path)
    store.add(own("one", "a-mcp@1.0.0"))

    with pytest.raises(McpStoreError) as refused:
        store.dismiss("one", True)
    assert "its own remove" in str(refused.value)
    assert store.dismissed_names == frozenset()


def test_writing_a_definition_lifts_a_dismissal_of_the_same_name(tmp_path: Path):
    """A definition and a dismissal of one name cannot both stand, and the definition wins.

    The resolution :meth:`load` already applies to a file hand-written that way, applied where the
    collision is *created* rather than found. A dismissed ``playwright`` plus a ``playwright``
    definition the person just wrote would leave a row the panel hides, a server running with no
    row, and a ``bring back`` the store refuses to honour — a dead end with a button on it
    (ADR-081).
    """
    store = store_at(tmp_path)
    store.dismiss("playwright", True)

    store.add(own("playwright", "@playwright/mcp@0.0.40"))

    assert store.dismissed_names == frozenset()
    assert [entry.name for entry in store.entries()] == ["playwright"]
    assert "dismissed" not in json.loads(
        (tmp_path / "mcp_servers.json").read_text(encoding="utf-8")
    ), "the lifted dismissal is not left behind in the file"

    reloaded = store_at(tmp_path)
    reloaded.load()
    assert reloaded.problems == ()
    assert reloaded.is_dismissed("playwright") is False


def test_a_dismissal_written_by_hand_next_to_a_definition_is_a_sentence(tmp_path: Path):
    """The file is meant to be edited by hand, and this is the mistake a hand would make.

    The dismissal is dropped rather than honoured, and said: a definition written here is switched
    off with its own flag, so silently preferring one of the two answers would leave the panel
    showing a row the same file claims is both defined and gone.
    """
    path = tmp_path / "mcp_servers.json"
    path.write_text(
        json.dumps(
            {
                "servers": {"one": {"command": "npx", "args": ["a-mcp@1.0.0"]}},
                "dismissed": ["one", "playwright", 7],
            }
        ),
        encoding="utf-8",
    )
    store = store_at(tmp_path)

    problems = store.load()

    assert store.dismissed_names == frozenset({"playwright"}), "the rest of the list still counts"
    assert len(problems) == 2, problems
    assert any('"dismissed" holds 7' in p for p in problems), problems
    assert any("which this file also defines" in p for p in problems), problems


def test_a_tool_switched_off_by_hand_reads_back_after_a_restart(tmp_path: Path):
    """The per-tool switch is a decision, so it lives in the file and not in the process.

    What is written is the name the *server* uses — ``browser_navigate``, not
    ``playwright_browser_navigate`` — because a qualified name cannot be split back apart: a
    server name may itself contain an underscore, so ``my_server_close`` is two possible answers.
    """
    store = store_at(tmp_path)
    store.load()

    store.set_tool_disabled("playwright", "browser_navigate", True)

    written = json.loads((tmp_path / "mcp_servers.json").read_text(encoding="utf-8"))
    assert written["disabled_tools"] == {"playwright": ["browser_navigate"]}

    reloaded = store_at(tmp_path)
    reloaded.load()
    assert reloaded.problems == ()
    assert reloaded.disabled_tools == {"playwright": ("browser_navigate",)}
    assert reloaded.is_tool_disabled("playwright", "browser_navigate") is True

    store.set_tool_disabled("playwright", "browser_navigate", False)
    again = store_at(tmp_path)
    again.load()
    assert again.disabled_tools == {}
    assert "disabled_tools" not in json.loads(
        (tmp_path / "mcp_servers.json").read_text(encoding="utf-8")
    ), "an empty veto list is not written at all"


def test_a_tool_that_starts_advertising_next_week_needs_nothing_written(tmp_path: Path):
    """The *shape* of the key is the answer to "and the tools installed later".

    A per-tool record would need a row created for every tool and cleaned up for every tool that
    went away, and either half can be missed. A veto needs neither: not-named means allowed, so a
    tool a server starts advertising appears with its switch already on, and a tool that vanishes
    leaves no stale entry to explain. This test exists because the other shape is one refactor
    away and would pass every other test here.
    """
    store = store_at(tmp_path)
    store.load()
    store.set_tool_disabled("playwright", "browser_navigate", True)

    assert store.is_tool_disabled("playwright", "browser_closing") is False
    assert store.is_tool_disabled("windows-mcp", "Screenshot") is False
    assert store.is_tool_disabled("a-server-never-installed", "anything") is False
    assert store.disabled_tools == {"playwright": ("browser_navigate",)}, (
        "and nothing was written for the tools that were never switched"
    )


def test_a_tool_veto_is_allowed_for_a_server_this_file_defines(tmp_path: Path):
    """The rule that refuses a *server* veto does not carry down a level, and that is deliberate.

    Naming a server of our own in ``disabled`` is refused because that entry already has an
    ``enabled`` flag — two switches for one question. A tool veto answers a different question, so
    it has to work on our own servers too; the desktop server is defined here, and its tools are
    the ones a person is most likely to want one at a time.
    """
    store = store_at(tmp_path)
    store.add(own("windows-mcp", "windows-mcp@0.8.8"))

    store.set_tool_disabled("windows-mcp", "PowerShell", True)

    reloaded = store_at(tmp_path)
    reloaded.load()
    assert reloaded.is_tool_disabled("windows-mcp", "PowerShell") is True
    kept = reloaded.get("windows-mcp")
    assert kept is not None and kept.enabled is True, (
        "switching one tool off does not switch the server off"
    )
    assert reloaded.disabled_names == frozenset()


def test_a_tool_name_that_could_never_match_is_refused_with_the_rule_it_broke(tmp_path: Path):
    """The store cannot check a tool name against an advertisement — it sees no advertisements.

    So the only thing it can check is the shape, and the shape has to be loose enough for what
    servers really send: ``ExecuteCommand`` and ``browser_navigate`` are both measured names on
    this machine, one upper-case and one dotted-adjacent, so anything stricter than "no
    whitespace, no control characters" would refuse a real tool and read like a bug in the panel.
    """
    store = store_at(tmp_path)
    store.load()

    for bad in ("", "   ", "browser navigate", "browser\nnavigate", "x" * 129):
        with pytest.raises(McpStoreError) as refused:
            store.set_tool_disabled("playwright", bad, True)
        assert refused.value.fields == ("tool",), bad
    assert store.disabled_tools == {}

    for bad_server in ("", "Playwright", "my server", "one two"):
        with pytest.raises(McpStoreError) as refused:
            store.set_tool_disabled(bad_server, "browser_navigate", True)
        assert refused.value.fields == ("server",), bad_server


def test_a_hand_written_tool_veto_is_read_and_a_mistake_is_a_sentence(tmp_path: Path):
    """The file is meant to be edited by hand, so a hand-typed mistake gets a sentence.

    The key rule here is the same rule the panel writes under, on purpose: a name the file
    honours has to be a name the panel could have written, or the two ways of editing one file
    disagree about what is in it.
    """
    path = tmp_path / "mcp_servers.json"
    path.write_text(
        json.dumps(
            {
                "servers": {},
                "disabled_tools": {
                    "playwright": ["browser_navigate", "bad name", 7, ""],
                    "Bad Server": ["x"],
                    "windows-mcp": "Screenshot",
                },
            }
        ),
        encoding="utf-8",
    )
    store = store_at(tmp_path)

    problems = store.load()

    assert store.disabled_tools == {"playwright": ("browser_navigate",)}, "the good ones count"
    assert len(problems) == 5, problems
    assert any("not a tool name" in p for p in problems), problems
    assert any("not a server name" in p for p in problems), problems
    assert any("must be a list of tool names" in p for p in problems), problems


def test_the_shipped_defaults_are_written_once_and_never_overwritten(tmp_path: Path):
    """A default that re-writes itself on every launch is a default that deletes edits.

    The shipped desktop server has to exist on a first run — that is what "a default and enabled
    one like the browser" means — and has to stop existing as a default the moment the file
    exists, so that switching it off survives the next launch.
    """
    store = store_at(tmp_path)

    seeded = store.seed_defaults()
    assert seeded == tuple(server.name for server in DEFAULT_SERVERS)

    edited = store_at(tmp_path)
    edited.load()
    edited.set_enabled("windows-mcp", False)

    untouched = store_at(tmp_path)
    assert untouched.seed_defaults() == ()
    untouched.load()
    kept = untouched.get("windows-mcp")
    assert kept is not None, "a default that was switched off is still a definition"
    assert kept.enabled is False, "the second run must not undo the first"


def test_a_row_from_a_bundle_the_build_carries_seeds_once(tmp_path: Path):
    """The staged-bundle row goes through the same seeding door as the static ones (ADR-159).

    ``seed_defaults(extra=...)`` exists because a row whose command line names an unpacked tree
    under this machine's data directory cannot be written from a static definition — but the
    rule must not move: an extra row lands only in a file that does not exist, and an existing
    file is still a decision someone made. What the door writes is the row as the build ships
    it — since ADR-198, that is switched ON for the bundled mail row; the ON itself is pinned
    where the default lives (``test_mcpb.py``), this pin is the door.
    """
    store = store_at(tmp_path)
    extra = (
        OwnServer(
            name="corresync",
            command="C:\\Windows\\System32\\cmd.exe",
            args=("/d", "/s", "/c", "tree\\server\\launch.cmd"),
            enabled=True,
            note="shipped default, on at startup: a fixture row.",
        ),
    )
    seeded = store.seed_defaults(extra)
    assert seeded == (*tuple(s.name for s in DEFAULT_SERVERS), "corresync")

    reloaded = store_at(tmp_path)
    reloaded.load()
    entry = reloaded.get("corresync")
    assert entry is not None, "the bundle row belongs in the file the bundle default seeds"
    assert entry.enabled is True, "the door writes the bundled row as this build ships it — on"

    again = store_at(tmp_path)
    assert again.seed_defaults(extra) == (), "a second run writes nothing extra either"


def test_the_mail_server_ships_the_persons_verdicts_as_a_floor():
    """The 91 tiers the person at this machine typed by hand (ADR-157) are this build's floor.

    Measured out of that machine's ``settings.json`` on 2026-11-08: **34 read-only,
    40 reversible-write, 17 destructive** over the 91 tools ``corresync@0.9.4`` advertised when
    it ran there. The scoping is checked here too: the tiers ship because the bundle ships, and
    an ordinary word like ``task_list`` must not classify the next server that uses it.
    """
    from maximus.mcp import registry

    cor = {k: v for k, v in registry._CLASSIFICATION.items() if k.startswith("corresync:")}
    assert len(cor) == 91
    counts = {
        tier: sum(1 for value in cor.values() if value == tier)
        for tier in ("read-only", "reversible-write", "destructive")
    }
    assert counts == {"read-only": 34, "reversible-write": 40, "destructive": 17}
    # Spot lookups through the door the hub actually uses, including a preview/commit pair whose
    # tiers differ on purpose — the person's judgement, not a derivation.
    assert classify("mail_send", {}, "corresync")[0] == "reversible-write"
    assert classify("mail_send_commit", {}, "corresync")[0] == "destructive"
    assert classify("task_list", {}, "corresync")[0] == "read-only"
    # Scoped: the shipped verdict is Corresync's floor, not a universal one…
    assert classify("task_list", {}, "some-next-server")[0] == "unclassified"
    # …and an override still wins over the shipped table, as over any other line.
    assert classify("task_list", {"corresync:task_list": "destructive"}, "corresync")[0] == (
        "destructive"
    )


def test_the_seeded_verdicts_and_the_floor_are_one_agreement():
    """ADR-198 seeded the person's ``[mcp].classify`` table as the settings default; ADR-157's
    floor is the floor. The two layers carry the same 91 Corresync verdicts — the table was
    measured out of the same machine's file the floor was born from — and a drift between them
    would be two answers about one tool. This pin makes that unconstructible.
    """
    from maximus.mcp import registry

    default = McpConfig().classify
    cor_default = {k: v for k, v in default.items() if k.startswith("corresync:")}
    cor_floor = {k: v for k, v in registry._CLASSIFICATION.items() if k.startswith("corresync:")}
    assert cor_default == cor_floor, "a shipped tier drifting between layer and floor"
    # The browser verdict: the settings row is scoped, the floor's line is global, and they
    # rule alike — the same ``code-execution`` the floor already answers.
    assert default["playwright:browser_evaluate"] == registry._CLASSIFICATION["browser_evaluate"]
    # And the four dcc-mcp verdicts are the only names the default table carries for a server
    # this build ships no row of: a ruling waiting for a row, not a row of its own.
    dcc = {k for k in default if k.startswith("dcc-mcp:")}
    assert len(dcc) == 4 and not dcc & set(registry._CLASSIFICATION)


def test_no_shipped_default_is_the_search_server_any_more(tmp_path: Path):
    """The person asked for the tool gone — and the seed is where "shipped" is decided (ADR-183).

    "Remove it completely, also all references to it", 2026-11-14, after this machine watched the
    tool drive its browser into Google's ``/sorry`` wall twice (ADR-182's acceptance tier, and the
    person's own request-capture inspection the same evening). A fresh install therefore writes
    exactly one row: the desktop server. The switch-throwing half of the old seed test — a person
    turning the search row on and it surviving a reload — retires with the row; ``set_enabled`` is
    pinned on other rows elsewhere.
    """
    store = store_at(tmp_path)
    assert store.seed_defaults() == ("windows-mcp",)

    reloaded = store_at(tmp_path)
    reloaded.load()
    assert reloaded.get("google-search") is None
    on_disk = json.loads((tmp_path / "mcp_servers.json").read_text(encoding="utf-8"))
    assert "google-search" not in on_disk["servers"]

    assert [server.name for server in DEFAULT_SERVERS] == ["windows-mcp"]
    for server in DEFAULT_SERVERS:
        for arg in server.args:
            assert "google" not in arg.lower(), f"{server.name} still names the removed package"
            assert "playwright" not in arg.lower(), f"{server.name} still pins the browser library"


def test_neither_lock_file_names_the_search_package_or_its_browser_library():
    """The bundle environment loses the root and the direct browser pin — checked in both files.

    ``requirements-mcp.in`` named ``noapi-google-search-mcp==0.3.2`` as a root and
    ``playwright==1.64.1`` as a direct constraint (ADR-182's one-number law: the uvx row and the
    bundle demanded the same chromium build). With the row gone the law has no second consumer to
    keep one number across, and the lock regenerated without the root. ``mcp==1.30.0`` STAYS:
    written because the search package needed it, kept because windows-mcp's 21-name fixture was
    measured on the fastmcp that pin freezes — the ``.in`` comment says so where the root used to
    be. ``playwright`` stays on the Node side (``@playwright/mcp``, the browser server this build
    assembles) and that half is untouched; this check is about the Python environment only.
    """
    root = Path(__file__).resolve().parents[2]
    for name in ("requirements-mcp.in", "requirements-mcp.txt"):
        text = (root / "backend" / name).read_text(encoding="utf-8")
        requirements = [
            line for line in text.splitlines() if line and not line.lstrip().startswith("#")
        ]
        # Scoped to the requirement lines, and that scoping is the honest shape of the law: the
        # comments in both files now *have* to name the removed package — that is where the
        # retirement is recorded, and the regenerated lock's header says so in its own words. A
        # comment naming a package no requirement names is history; a requirement naming it is the
        # defect. (Instrument retell, 2026-11-14, caught before the next run rather than witnessed
        # red: this check first asserted `"noapi" not in text` over the WHOLE file, which the
        # retold ``.in`` history comment would have reddened on — a whole-file negative is aimed
        # too wide for a file whose job now includes naming what left.)
        assert not any(
            "noapi" in line.lower() for line in requirements
        ), f"{name} still requires the removed package"
        assert not any(
            line.strip().startswith("playwright==") for line in requirements
        ), f"{name} still pins the Python playwright library"
        assert "windows-mcp==0.8.8" in text, f"{name} lost the desktop server's pin"
        assert any(
            line.strip().startswith("mcp==1.30.0") for line in requirements
        ), f"{name} floated mcp — windows-mcp's measured fastmcp is what that pin freezes"


def test_the_definition_and_the_hub_apply_one_pin_rule():
    """One entry, two checkpoints, and they cannot disagree about what is pinned.

    ``own.py`` used to carry its own copy of the version test, and the copy was the weaker one: it
    refused ``@latest`` and accepted ``@1.2.x``, which the discovery copy refused. An entry written
    through the weak copy passed the panel, sat in the file marked enabled, and was then refused at
    startup by the strong copy — a row that said "on" beside a server the process would not run,
    with the complaint only in a log line. The same predicate now answers both, so the pair of
    answers is not constructible.
    """
    for tag, floats in (
        ("1.2.x", True),
        ("1.X", True),
        ("1.*", True),
        ("1.2", True),
        ("^1.2.3", True),
        ("~1.2.3", True),
        ("1.2.3", False),
        ("1.2.3-rc.1", False),
    ):
        entry = OwnServer(name="pkg", command="npx", args=(f"@scope/pkg@{tag}",), enabled=True)
        assert (entry.pin_problem() is None) is not floats, tag
        assert (pin_problem(entry.spec()) is None) is not floats, (
            f"{tag}: the panel's rule and the startup rule disagree about one entry"
        )


def _write_retired_search_default(directory: Path, which: int, **changes: Any) -> Path:
    """A search entry exactly as some earlier build's ``seed_defaults`` wrote it.

    Built from the ``RETIRED_DEFAULTS`` table rather than typed, so the history the retirement
    matches against and the history this test writes cannot drift apart unnoticed. ``which``
    counts the historical ``uvx`` lines in table order — 0 is the oldest; the last is the
    three-pin browser-pinned line the 0.4.1 build inherited from ADR-182 and what
    ``data\\mcp_servers.json`` holds on the machine that installed 0.4.0.
    """
    from maximus.mcp.own import RETIRED_DEFAULTS

    old = RETIRED_DEFAULTS[which]
    entry: dict[str, Any] = {
        "type": "stdio",
        "command": old.command,
        "args": list(old.args),
        "env": {},
        "enabled": old.enabled,
        "note": old.note,
    }
    entry.update(changes)
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "mcp_servers.json"
    path.write_text(json.dumps({"servers": {old.name: entry}}, indent=2), encoding="utf-8")
    return path


@pytest.mark.parametrize("which", range(4))
def test_every_line_this_product_shipped_for_the_search_server_is_taken_out_of_an_existing_file(
    which: int, tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    """A build that stops shipping a default removes the row IT seeded — and only that row.

    ``seed_defaults`` writes once, into a file that does not exist, and the panel cannot edit a
    command line. So if removing the default left the seeded row behind, every machine this build
    visits would carry a red row forever with no control that could fix it — 182's lesson from the
    other end. ``_retire_default_rows`` therefore matches command, arguments and note byte-exact,
    with only panel-written fields allowed to differ: the switch (which this machine's holder threw
    by hand) and the two limit numbers (set through the panel's boxes, which is exactly what
    ``data\\mcp_servers.json`` carried here — ``max_concurrent: 1, min_gap_ms: 5000``). Matching
    the whole historical table, not just the last line, is the point of the parametrisation: the
    person who installed 0.3.x and never got the 0.4.0 repair retires too. The removal writes to
    disk, is logged, and the name goes with it out of the veto and grant lists.
    """
    from maximus.mcp.own import RETIRED_DEFAULTS

    assert len(RETIRED_DEFAULTS) == 4, (
        "the history table grows only by shipping a NEW search line, which is not a thing "
        "this build does — four is every line this product ever wrote"
    )
    path = _write_retired_search_default(
        tmp_path / f"r{which}", which, enabled=True, max_concurrent=1, min_gap_ms=5000
    )
    store = store_at(tmp_path / f"r{which}")
    with caplog.at_level(logging.WARNING, logger="maximus.mcp"):
        problems = store.load()
    assert problems == (), "a retired row is not a broken row"

    assert store.get("google-search") is None
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert "google-search" not in on_disk["servers"], "the removal has to reach the file"

    said = [r.getMessage() for r in caplog.records if "no longer ships" in r.getMessage()]
    assert len(said) == 1, f"the removal has to be announced once, got {said}"
    assert "google-search" in said[0], said[0]


def test_retirement_clears_the_names_the_panel_wrote_around_the_row(tmp_path: Path):
    """The row is gone, so its tool vetoes and its head grants would name a server that is not.

    Every list in the file is keyed by server name; leaving ``google-search`` in ``head_allowed``
    after the row left would be a permission pointed at nothing — the same hazard
    portable-probe's classification check refuses for tools. ``windows-mcp``'s entries in the
    same lists are untouched, because this is a retirement, not a sweep.
    """
    path = _write_retired_search_default(tmp_path, 3, enabled=True)
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw["head_allowed"] = ["google-search", "windows-mcp"]
    raw["head_refused"] = ["google-search"]
    raw["disabled"] = ["google-search"]
    raw["dismissed"] = ["google-search"]
    raw["disabled_tools"] = {
        "google-search": ["google_search"],
        "windows-mcp": ["PowerShell"],
    }
    path.write_text(json.dumps(raw, indent=2), encoding="utf-8")

    store = store_at(tmp_path)
    store.load()
    assert store.get("google-search") is None
    assert "google-search" not in store.head_allowed_names
    assert "google-search" not in store.head_refused_names
    assert "google-search" not in store.disabled_names
    assert "google-search" not in store.dismissed_names
    assert "google-search" not in store.disabled_tools
    on_disk = json.loads(path.read_text(encoding="utf-8"))
    assert on_disk["head_allowed"] == ["windows-mcp"]
    assert on_disk["disabled_tools"] == {"windows-mcp": ["PowerShell"]}


def test_a_bundled_search_row_is_retired_by_the_same_law_it_is_repaired_by(tmp_path: Path):
    """A bundled row's command is an absolute path that moves — the ``_repair_bundle`` shape is
    the identification, and it retires on it too (ADR-183).

    An installed 0.4.0 bundle seeded
    ``<bundle>\\tools\\mcp\\python\\python.exe -m google_search_mcp``; comparing that command
    byte-for-byte against a table would match only the bundle that wrote
    this very file. So the same law the bundle repair already uses — command ending in
    ``tools/mcp/python/python.exe``, arguments exactly ``-m google_search_mcp`` — identifies the
    row, and a row whose ARGUMENTS were edited is nobody's default and stays (the repair's
    counter-case, kept).
    """
    from maximus.mcp.bundled import BUNDLED_PYTHON

    exe = str(tmp_path / "Maximus" / Path(*BUNDLED_PYTHON))
    path = tmp_path / "mcp_servers.json"
    path.write_text(
        json.dumps(
            {
                "servers": {
                    "google-search": {
                        "type": "stdio",
                        "command": exe,
                        "args": ["-m", "google_search_mcp"],
                        "env": {},
                        "enabled": True,
                        "note": "shipped default, off at startup: the noapi search/feeds server",
                    }
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    store = store_at(tmp_path)
    store.load()
    assert store.get("google-search") is None
    assert "google_search_mcp" not in path.read_text(encoding="utf-8")

    # The counter-case: arguments edited by hand is not this build's line, even on a bundled
    # interpreter — it stays and this build says nothing.
    path.write_text(
        json.dumps(
            {
                "servers": {
                    "google-search": {
                        "type": "stdio",
                        "command": exe,
                        "args": ["-m", "my_search_mcp"],
                        "env": {},
                        "enabled": True,
                        "note": "whatever",
                    }
                }
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    again = store_at(tmp_path)
    again.load()
    kept = again.get("google-search")
    assert kept is not None and kept.args == ("-m", "my_search_mcp"), (
        "a row whose arguments are not the shipped module is somebody's own definition"
    )


@pytest.mark.parametrize(
    ("label", "changes"),
    [
        # The note is free text, and rewriting it means someone read the entry and made it theirs.
        ("note", {"note": "mine now — I know what this server does"}),
        # One argument out of place and the line is no longer the one this build wrote.
        ("args", {"args": ["noapi-google-search-mcp==0.4.0"]}),
        ("command", {"command": "uv"}),
    ],
)
def test_a_search_row_somebody_made_their_own_survives_the_retirement(
    tmp_path: Path, label: str, changes: dict[str, Any]
):
    """The narrowness did not move with the removal: edited rows are not this build's to delete.

    Same name, same file, one field changed by hand — and this build has lost not the right to
    rewrite it but the right to remove it. If a person re-pointed their ``google-search`` row at
    their own package or runner, that row is a definition like any other, and the retirement of
    the product's default must walk past it in silence.
    """
    path = _write_retired_search_default(tmp_path / label, 3, enabled=True, **changes)
    store = store_at(tmp_path / label)
    store.load()
    entry = store.get("google-search")
    assert entry is not None, f"the {label} row was removed — the match is too wide"
    from maximus.mcp.own import RETIRED_DEFAULTS

    old = RETIRED_DEFAULTS[3]
    assert entry.command == changes.get("command", old.command)
    assert entry.args == tuple(changes.get("args", old.args))
    assert entry.note == changes.get("note", old.note)
    assert entry.enabled is True
    assert "google-search" in json.loads(path.read_text(encoding="utf-8"))["servers"]


def test_no_shipped_default_starts_on_a_first_run(tmp_path: Path):
    """"Off at startup" is a claim about one function, so it is checked in that function.

    An entry written ``enabled: false`` that the resolver never vetoes starts anyway — the same
    class of defect ADR-051 caught from the other side, where a switch the panel honoured was
    ignored by the restart path. ``_server_veto`` is where a definition's own flag becomes a
    refusal the resolver honours, and it reads the store and nothing else.

    Both shipped rows are in scope now. The desktop one arrived switched on, in a build that
    assumed ``uvx`` was on PATH, and on a machine installed from the portable bundle that
    assumption was false — a default that cannot start is a red row, not a default. The
    assertion is written against ``DEFAULT_SERVERS`` rather than against two names, so a third
    shipped default that arrives switched on fails this test instead of arriving quietly.
    """
    from maximus.__main__ import _server_veto

    store = store_at(tmp_path)
    seeded = store.seed_defaults()
    store.load()

    assert set(seeded) == {server.name for server in DEFAULT_SERVERS}
    veto = _server_veto(store)
    assert veto >= set(seeded), "no shipped default may start before anyone switches it on"


def test_a_dismissed_name_is_vetoed_at_startup_as_well_as_hidden(tmp_path: Path):
    """A hidden row whose process is still running is a hiding worth nothing (ADR-081).

    The panel's filter is what makes the row disappear; this is what makes the *server* disappear.
    One list feeds both, which is the only reason the two can not disagree about whether the
    browser this build assembled is running behind a panel that says it was removed.
    """
    from maximus.__main__ import _server_veto

    store = store_at(tmp_path)
    store.load()
    store.dismiss("playwright", True)

    assert "playwright" in _server_veto(store)


def test_the_startup_log_names_the_servers_it_left_alone(caplog):
    """A server switched off is not a failure, and the log must not read like one.

    The line this build already prints counts what connected, and a person with a third
    definition in the file cannot tell from "2 server(s) connected" whether the third was
    ignored, refused or crashed — which is exactly the question a shipped default that starts
    off puts to them. ``_build_tools`` is where a discovery report becomes a log line, and the
    report is handed to it here, so no server is started by this test.
    """
    from maximus.__main__ import _build_tools
    from maximus.mcp.discovery import DiscoveryReport, ServerSpec

    report = DiscoveryReport(
        servers=(ServerSpec(name="windows-mcp", command="uvx"),),
        skipped=(ServerSpec(name="someone-elses-server", command="uvx"),),
    )
    with caplog.at_level(logging.INFO, logger="maximus.main"):
        _build_tools(AppConfig(), report, None)

    lines = [r.getMessage() for r in caplog.records if "switched off" in r.getMessage()]
    assert len(lines) == 1, f"expected one sentence about it, got {lines}"
    assert "someone-elses-server" in lines[0], lines[0]
    assert "windows-mcp" not in lines[0], "the server that did start is not in the off list"
    assert all(r.levelname == "INFO" for r in caplog.records if "switched off" in r.getMessage())


def test_a_definition_written_by_hand_survives_a_change_made_from_the_panel(tmp_path: Path):
    """The file is meant to be edited both ways, so neither side may lose the other's work."""
    path = tmp_path / "mcp_servers.json"
    path.write_text(
        json.dumps({"servers": {"hand": {"command": "npx", "args": ["hand-mcp@3.1.0"]}}}),
        encoding="utf-8",
    )
    store = store_at(tmp_path)
    store.load()

    store.add(own("panel", "panel-mcp@1.0.0"))

    reloaded = store_at(tmp_path)
    reloaded.load()
    assert [server.name for server in reloaded.entries()] == ["hand", "panel"]


# ---------------------------------------------------------------- moving one pin (ADR-088)


@pytest.mark.parametrize(
    ("command", "package", "separator", "stem"),
    [
        ("uvx", "windows-mcp==0.8.7", "==", "windows-mcp"),
        ("npx", "@playwright/mcp@0.0.83", "@", "@playwright/mcp"),
        ("npx", "hand-mcp@3.1.0", "@", "hand-mcp"),
        ("uvx", "windows-mcp[pdf]==0.8.8", "==", "windows-mcp[pdf]"),
        ("uvx", "windows-mcp", "==", "windows-mcp"),
        ("npx", "@playwright/mcp", "@", "@playwright/mcp"),
        ("pnpm", "some-server", "@", "some-server"),
    ],
)
def test_the_pin_spelling_comes_from_the_ecosystem_and_not_from_a_guess(
    command: str, package: str, separator: str, stem: str
):
    """Where the name ends and the version starts is a fact about the runner, not about ``@``.

    The last three rows are the ones that used to be wrong: an argument with no version on it has no
    separator to copy, and ``package[: package.rfind("@")]`` on such an argument cuts the name short
    because ``rfind`` answers ``-1``.
    """
    spec = ServerSpec(name="row", command=command, args=(package,), source="maximus")

    assert pin_spelling(spec, package) == (separator, stem)


def test_repinning_moves_the_version_and_nothing_else_on_the_command_line(tmp_path: Path):
    """The other arguments are the row: a rewrite of them is a different server, not a newer one."""
    store = store_at(tmp_path)
    store.add(
        own(
            "web",
            "-y",
            "@playwright/mcp@0.0.83",
            "--isolated",
            command="npx",
            env={"HOME": "/tmp"},
            note="measured 2026-10-14",
        )
    )

    updated = store.repin("web", "0.0.84")

    assert updated.args == ("-y", "@playwright/mcp@0.0.84", "--isolated")
    assert updated.env == {"HOME": "/tmp"}
    assert updated.note == "measured 2026-10-14"
    assert updated.enabled is True


def test_repinning_keeps_the_second_pin_a_uvx_row_carries(tmp_path: Path):
    """``--with=…==X`` is a pin, not an argument to tidy up — the shape the search row used.

    The retired row was held to mcp 1.30.0 because 2.x dropped the module the package imports, and
    ADR-182 grew a second ``--with`` for the browser library; repinning the package may rewrite the
    package argument and nothing else. The row here is synthetic for that shape — no shipped
    default carries it any more since ADR-183 removed the server — because the law belongs to
    ``repin``, not to any one row.
    """
    store = store_at(tmp_path)
    store.add(
        own(
            "pkg",
            "--with=mcp==1.30.0",
            "pkg-mcp==0.3.2",
            command="uvx",
        )
    )

    updated = store.repin("pkg", "0.4.0")

    assert "--with=mcp==1.30.0" in updated.args
    assert updated.args[-1] == "pkg-mcp==0.4.0"


def test_repinning_an_unpinned_row_pins_it_with_the_separator_its_runner_wants(tmp_path: Path):
    """The regression this method's spelling function exists for.

    Measured on 2026-10-24 before the fix: ``uvx windows-mcp`` came back as ``windows-mc@9.9.9`` —
    the name cut short by an ``rfind`` that answered ``-1`` — and the pin rule *accepted* it,
    because a truncated name is still an exact version. A scoped npm row lost its whole name the
    same way and was refused, with a sentence about ``'@9.9.9'`` that named no package at all.
    """
    path = tmp_path / "mcp_servers.json"
    path.write_text(
        json.dumps(
            {
                "servers": {
                    "windows": {"command": "uvx", "args": ["windows-mcp"]},
                    "web": {"command": "npx", "args": ["@playwright/mcp"]},
                }
            }
        ),
        encoding="utf-8",
    )
    store = store_at(tmp_path)
    store.load()
    assert store.problems == (), "an unpinned entry loads quietly and is refused at startup"

    assert store.repin("windows", "0.8.8").args == ("windows-mcp==0.8.8",)
    assert store.repin("web", "0.0.84").args == ("@playwright/mcp@0.0.84",)


def test_a_repin_reads_back_from_the_file_after_a_restart(tmp_path: Path):
    """The panel's answer is about the file, so the file has to hold it."""
    store = store_at(tmp_path)
    store.add(own("windows", "windows-mcp==0.8.7", command="uvx"))

    store.repin("windows", "0.8.8")

    reloaded = store_at(tmp_path)
    reloaded.load()
    assert reloaded.problems == ()
    assert [server.args for server in reloaded.entries()] == [("windows-mcp==0.8.8",)]


def test_repinning_a_name_this_file_does_not_define_is_refused_with_where_it_lives(tmp_path: Path):
    """A server in another tool's configuration is updated in that file, not here (ADR-022)."""
    store = store_at(tmp_path)
    store.add(own("windows", "windows-mcp==0.8.7", command="uvx"))

    with pytest.raises(McpStoreError) as raised:
        store.repin("github", "1.0.0")

    assert "another tool's configuration" in str(raised.value)
    assert raised.value.fields == ("name",)


def test_repinning_a_row_whose_command_is_a_path_is_refused(tmp_path: Path):
    """The path is the pin, and there is no release of it for this build to name."""
    store = store_at(tmp_path)
    store.add(own("local", "--stdio", command=r"D:\tools\mcp-server.exe"))

    with pytest.raises(McpStoreError) as raised:
        store.repin("local", "1.0.0")

    assert "the path is what pins it" in str(raised.value)
    assert raised.value.fields == ("args",)


def test_repinning_onto_a_floating_version_is_refused_by_the_same_rule(tmp_path: Path):
    """The update control is not a way around ADR-022, whatever an index answers.

    The update path compares before it calls this, so a floating answer normally stops earlier;
    this is the second line of defence, and the one that also covers any other caller.
    """
    store = store_at(tmp_path)
    store.add(own("windows", "windows-mcp==0.8.7", command="uvx"))
    before = (tmp_path / "mcp_servers.json").read_bytes()

    for floating in ("latest", "1.2.x", "^0.8.8"):
        with pytest.raises(McpStoreError) as raised:
            store.repin("windows", floating)
        assert "floats" in str(raised.value)

    assert (tmp_path / "mcp_servers.json").read_bytes() == before
    row = store.get("windows")
    assert row is not None and row.args == ("windows-mcp==0.8.7",)


def test_the_pin_rule_and_the_repin_agree_on_what_a_pinned_argument_looks_like(tmp_path: Path):
    """Whatever this method writes has to pass the rule that reads it, on every spelling."""
    for command, package in (
        ("uvx", "windows-mcp==0.8.7"),
        ("npx", "@playwright/mcp@0.0.83"),
        ("uvx", "windows-mcp[pdf]==0.8.7"),
        ("uvx", "windows-mcp"),
        ("npx", "@playwright/mcp"),
    ):
        store = store_at(tmp_path)
        path = tmp_path / "mcp_servers.json"
        path.write_text(
            json.dumps({"servers": {"row": {"command": command, "args": [package]}}}),
            encoding="utf-8",
        )
        store.load()

        updated = store.repin("row", "9.9.9")

        assert updated.pin_problem() is None, f"{command} {package} -> {updated.args}"


# --------------------------------------------------------------------- classification


@pytest.mark.parametrize("name", MEASURED_TOOLS)
def test_every_advertised_tool_has_an_effect(name: str):
    """25 advertised tools, 25 classified. An unclassified tool is not offered at all."""
    effect, problem = classify(name, {}, "playwright")
    assert problem is None, f"{name} is not classified: {problem}"
    assert effect in EFFECTS


@pytest.mark.parametrize("name", MEASURED_DESKTOP_TOOLS)
def test_every_advertised_desktop_tool_has_an_effect(name: str):
    """21 advertised tools, 21 classified — the same rule, checked against the second server.

    A second server is the first real test of the claim that an unclassified tool is never
    offered: with one server, a missing row in the table could hide behind the browser's own
    names.
    """
    effect, problem = classify(name, {}, "windows-mcp")
    assert problem is None, f"{name} is not classified: {problem}"
    assert effect in EFFECTS


def test_the_measured_tables_match_the_registry():
    """The captures and the code are one fact, checked in both directions.

    A name added to the table without appearing on a server is a claim about a tool we never
    measured; a name on a server and missing from the table is a tool that silently
    disappears. Both are failures. The two servers measured over the wire are keyed on the bare
    tool name, so their captures may not overlap — a name two servers share would inherit the
    first server's verdict for both, which is why the union is asserted rather than a per-server
    map. The server whose verdicts this build wrote from its own reading — Corresync's mail
    tools, since ADR-159 — is keyed ``<server>:<name>``, and that is the fix for exactly that
    hazard: ``task_list``, ``subscribe`` and ``read_document`` are ordinary words, and a verdict
    about what one server does with them must not be handed to the next server that uses them.
    """
    from maximus.mcp import registry

    browser, desktop = set(MEASURED_TOOLS), set(MEASURED_DESKTOP_TOOLS)
    assert not (browser & desktop), "two servers sharing a tool name share one verdict"
    bare = {key for key in registry._CLASSIFICATION if ":" not in key}
    scoped = {key for key in registry._CLASSIFICATION if ":" in key}
    assert bare == browser | desktop
    # One scoped server since ADR-183 retired the search block with the server itself; the mail
    # block's own test pins its count and tiers, this one pins that nothing else is scoped and
    # nothing scoped leaked into bare.
    cor = {key for key in scoped if key.startswith("corresync:")}
    assert len(cor) == 91
    assert scoped == cor, "a scoped block without a server this build reads is an unowned verdict"


def test_a_scoped_verdict_does_not_travel_to_a_server_nobody_has_read():
    """The scoping is the point: a bare ``task_list`` stays a stranger until someone reads it.

    Retargeted from the retired search block onto the one scoped block that stands: the law was
    never about that server, it is about what a ``:`` in a classification key means.
    """
    assert classify("task_list", {}, "corresync")[0] == "read-only"
    effect, problem = classify("task_list", {}, "some-other-server")
    assert effect == "unclassified", "another server's ``task_list`` inherits nothing"
    assert problem is not None


def test_the_committed_captures_cover_every_server_this_build_ships():
    """A server this build starts with no capture is a policy written against a server unread.

    The file name carries the pin, so this check is also the one that fires when a pin moves and
    nobody re-captures: ``capture()`` looks for ``<name>-<pin>.json``, and a pin bumped without a
    new capture is a missing file rather than a stale comparison against the old server.

    Two servers, and the second is not a row. ``windows-mcp`` is the row this build ships since
    ADR-183 retired the search default; ``playwright`` is assembled by ``browser/discovery.py``
    from what the machine has, and the browser tier of the permission table has been written
    against its 25 names since
    2026-10-14 with no capture anyone could regenerate. Coverage means both.
    """
    assert [server.name for server in DEFAULT_SERVERS] == ["windows-mcp"], (
        "a new shipped default has to be captured before it is classified"
    )
    assert set(committed_captures()) == {row.name for row in DEFAULT_SERVERS} | {BROWSER_SERVER}, (
        "the captures on disk are not the servers this build starts a session with"
    )
    for name in committed_captures():
        captured = capture(name)
        assert captured["captured_by"] == "scripts/mcp-capture.py"
        assert captured["server"] == name
        assert captured["pin"] == capture_pin(name)
        # The capture has to be of the command line this build ships, not of whichever interpreter
        # was nearest when it ran: one taken out of a bundle's copied environment describes that
        # bundle, and the pin it is supposed to evidence is the one the row names. The browser
        # server has no row to compare against, so its line is checked for shape, not equality, in
        # the test below that is about it.
        row = next((r for r in DEFAULT_SERVERS if r.name == name), None)
        if row is not None:
            assert captured["command"] == [row.command, *row.args]
            # A capture states facts about its own server. The browser probe runs for every server,
            # because it is the same `_own_servers` call underneath, so without this the desktop
            # capture would carry this machine's browser build id — and `--check` would care about a
            # browser that capture never started.
            assert captured["runtime"] == "", f"{name} names a runtime it does not use"
            assert captured["browser"] == "", f"{name} names a browser it does not use"
        names = [entry["name"] for entry in captured["tools"]]
        assert captured["tool_count"] == len(names) == len(set(names))


def test_no_captured_tool_arrives_without_a_schema():
    """The shape a 2026-10-24 decision read as "the pinned server sends no schema".

    The file did not in fact carry null schemas — measured 2026-10-31, **21** ``input_schema``
    keys and **0** nulls — but nothing pinned that either, which is what let the claim be written
    and the file be unable to answer it. ``mcp-capture.py`` refuses to write such a capture; this
    check is the one that catches one that got in anyway.
    """
    for name in committed_captures():
        for entry in capture(name)["tools"]:
            label = f"{name}:{entry['name']}"
            assert entry["input_schema"], f"{label} carries no inputSchema"
            assert entry["input_schema"].get("type") == "object", f"{label} schema is not an object"
            assert entry["description"], f"{label} arrives with no description"


def test_the_desktop_capture_is_the_twenty_one_names_the_table_is_written_against():
    """The capture and the literal list in this file are one measurement, not two.

    They used to be two: the list typed here, the capture an untracked local file, and the only
    thing that ever compared them a release probe reading a path a fresh clone does not have.
    """
    assert sorted(entry["name"] for entry in capture("windows-mcp")["tools"]) == sorted(
        MEASURED_DESKTOP_TOOLS
    )


def test_the_browser_capture_is_the_twenty_five_names_the_browser_tier_is_written_against():
    """The 25 names the permission table was written against, now from the server itself.

    Since 2026-10-14 the record of those names has been a 17-line probe summary under the gitignored
    ``data/``, and the list in this file has been the only copy the repository held. The capture
    re-measured them on 2026-10-31 — same 25, unchanged — so the literal list and the server are now
    one measurement with a check between them, and the check runs against the registry's own
    browser-tier keys rather than against this file's list alone.
    """
    from maximus.mcp import registry

    names = sorted(entry["name"] for entry in capture(BROWSER_SERVER)["tools"])
    assert names == sorted(MEASURED_TOOLS)
    bare = {key for key in registry._CLASSIFICATION if ":" not in key}
    assert bare - set(MEASURED_DESKTOP_TOOLS) == set(names), (
        "the browser tier of the table is not the browser server's tool list"
    )


def test_the_browser_capture_names_the_package_and_the_line_this_build_assembles():
    """A capture of an assembled server has to say what it assembled, or it is just a tool list.

    The browser server has no pin in ``mcp_servers.json``, so its version comes from the installed
    package's own ``package.json`` — read by the product's probe, and written into ``runtime`` here.
    The command line is stored with the machine-specific parts replaced (``<node>``, ``<browser>``,
    ``<data-dir>``), which is what makes it readable on another machine and re-runnable by
    ``--check``; the machine's own answers stay in ``runtime`` and ``browser``.
    """
    captured = capture(BROWSER_SERVER)
    pin = capture_pin(BROWSER_SERVER)
    assert captured["pin"] == pin, "the pin in the file and the pin in its name disagree"
    assert f"@playwright/mcp {pin}" in captured["runtime"], captured["runtime"]

    command = captured["command"]
    assert command[0] == "<node>", "the browser server is started by node, not by a path"
    assert command[1].endswith(f"@playwright{os.sep}mcp{os.sep}cli.js"), command
    # Headless and isolated are not incidental: they are what this build asks for, and a capture
    # taken from a headed server would be a capture of a browser a person can see being driven.
    assert "--headless" in command and "--isolated" in command, command
    assert "--output-dir" in command and "--executable-path" in command, command

    # The strict half: when the package is installed in this checkout, the capture has to be of it.
    # ``node_modules/`` is gitignored, so a fresh clone has nothing to compare — there,
    # ``scripts/mcp-capture.py --check`` is the check that fails when the two move apart.
    declared = CAPTURE_DIR.parents[1] / "node_modules" / "@playwright" / "mcp" / "package.json"
    if declared.is_file():
        installed = json.loads(declared.read_text(encoding="utf-8")).get("version", "")
        assert installed == pin, f"the installed @playwright/mcp is {installed}, captured at {pin}"


def test_no_committed_capture_holds_a_path_of_the_machine_that_wrote_it():
    """A tracked fixture naming one person's home directory is a leak and a broken comparison.

    The first browser capture did exactly that: ``--executable-path
    C:\\Users\\<user>\\AppData\\Local\\ms-playwright\\chromium-1248\\...`` and an ``--output-dir``
    under a temp directory that existed for one run. The second would have failed ``--check`` on the
    next run over a directory name nobody chose, and the first would have put a user path in the
    repository. This is about *paths*, not about backslashes: a ``windows-mcp`` tool description
    spells registry keys as ``HKCU:\\Software\\…``, and that is a fact about the server.
    """
    home = str(Path.home()).lower()
    repo = str(CAPTURE_DIR.parents[1]).lower()
    for path in sorted(CAPTURE_DIR.glob("*.json")):
        text = path.read_text(encoding="utf-8").lower()
        for needle, what in ((home, "this machine's home directory"), (repo, "this checkout")):
            assert needle not in text, f"{path.name} names {what}: {needle!r}"
        captured = json.loads(path.read_text(encoding="utf-8"))
        for token in captured["command"]:
            assert not Path(str(token)).is_absolute(), f"{path.name}: absolute path {token}"


def test_the_two_code_execution_tools_are_the_measured_ones():
    assert classify("browser_evaluate", {}, "playwright")[0] == "code-execution"
    assert classify("browser_run_code_unsafe", {}, "playwright")[0] == "code-execution"


def test_the_desktop_server_has_exactly_one_shell_and_it_is_refused_by_name():
    """The desktop server advertises a second way to run anything, and it is not offered.

    Measured: 21 tools, one of them ``PowerShell``. It is classified ``code-execution`` rather
    than ``destructive`` on purpose — a tool that takes a command line has no effect worth
    describing, and the effect table refuses code without an explicit opt-in.
    """
    assert classify("PowerShell", {}, "windows-mcp")[0] == "code-execution"

    registry = ToolRegistry()
    problems = registry.replace_server(
        "windows-mcp", [tool(name) for name in MEASURED_DESKTOP_TOOLS]
    )
    assert registry.resolve("windows-mcp_PowerShell") is None
    assert len(problems) == 1 and "PowerShell" in problems[0]
    assert len(registry.tools()) == len(MEASURED_DESKTOP_TOOLS) - 1


def test_a_desktop_card_explains_the_desktop_action_and_not_a_page():
    """The sentence on a card is the reason a person is being asked to trust it.

    The two servers that can be confirmed both say what they do to *this machine*, in the
    words of that machine: a clipboard sentence for the clipboard, a window sentence for a
    click. A card that borrows the browser's vocabulary for a tool that types into a real
    window describes an action the user cannot press Back on.
    """
    registry = ToolRegistry()
    registry.replace_server(
        "windows-mcp", [tool("Click"), tool("Clipboard"), tool("Screenshot")]
    )
    click = registry.resolve("windows-mcp_Click")
    clipboard = registry.resolve("windows-mcp_Clipboard")
    shot = registry.resolve("windows-mcp_Screenshot")

    assert click is not None and click.confirm_first is True
    assert clipboard is not None and clipboard.confirm_first is True
    assert shot is not None and shot.confirm_first is False, "reading the screen is not an action"
    assert click.confirm_reason and "window" in click.confirm_reason
    assert clipboard.confirm_reason and "clipboard" in clipboard.confirm_reason
    # And the two servers' sentences are their own: neither borrows the other's nouns.
    assert "page" not in click.confirm_reason and "browser" not in click.confirm_reason


def test_a_tool_that_leaves_the_machine_must_be_confirmed_even_though_it_is_reversible():
    """Un-clicking a button is free; taking back a file on someone else's server is not."""
    registry = ToolRegistry()
    registry.replace_server("playwright", [tool("browser_file_upload"), tool("browser_click")])
    upload = registry.resolve("playwright_browser_file_upload")
    click = registry.resolve("playwright_browser_click")
    assert upload is not None and upload.confirm_first is True
    assert upload.confirm_reason and "outside this machine" in upload.confirm_reason
    assert click is not None and click.confirm_first is False


def test_an_unknown_tool_is_unavailable_and_says_how_to_make_it_known():
    effect, problem = classify("browser_teleport", {}, "playwright")
    assert effect == "unclassified"
    assert problem is not None and "[mcp].classify" in problem

    registry = ToolRegistry()
    problems = registry.replace_server("playwright", [tool("browser_teleport")])
    assert registry.resolve("playwright_browser_teleport") is None
    assert len(problems) == 1 and "[mcp].classify" in problems[0]


def test_two_servers_that_would_share_a_qualified_name_do_not():
    """``a`` + ``b_c`` and ``a_b`` + ``c`` are the same name, and one of them has to lose it.

    The qualified name is the key of two maps at once: the offer, and the compiled validator and
    schema the runner checks a call against. A collision therefore does not merely hide a tool —
    the model can be shown one tool, have its arguments checked against the *other* server's
    schema, and be answered by whichever server registered first. The first server keeps the name;
    the second is refused by name, with a row that says so rather than a row that vanished.
    """
    strict_x = {
        "type": "object",
        "properties": {"x": {"type": "string"}},
        "additionalProperties": False,
    }
    strict_y = {
        "type": "object",
        "properties": {"y": {"type": "string"}},
        "additionalProperties": False,
    }

    registry = ToolRegistry(
        classify_overrides={"a:b_c": "read-only", "a_b:c": "read-only"},
    )
    registry.replace_server("a", [tool("b_c", strict_x)])
    problems = registry.replace_server("a_b", [tool("c", strict_y)])

    winner = registry.resolve("a_b_c")
    assert winner is not None and (winner.server, winner.remote_name) == ("a", "b_c")
    assert len(problems) == 1 and "a_b_c" in problems[0], problems

    # The half that fails silently: the validator and the schema behind that name are still the
    # winner's own. Without the refusal, the second server's schema would have been written over
    # the first one's under the same key, and this call would have been checked against a schema
    # for a tool the model was never offered.
    assert registry.argument_errors(winner, {"x": "hi"}) == [], (
        "the winner's own schema is still the one behind the shared name"
    )
    assert [e for e in registry.argument_errors(winner, {"y": "hi"}) if "y" in e], (
        "and the other server's argument is still refused"
    )

    rows = registry.rows("a_b")
    assert len(rows) == 1, "the refused tool keeps its row"
    assert (rows[0].offered, rows[0].reason) == (False, "name collision")
    assert [s.name for s in registry.tools()] == ["a_b_c"]


def test_a_tool_switched_back_on_cannot_take_a_name_another_server_already_holds():
    """The one path that puts a name back after the advertisement has to ask the same question.

    A tool switched off at startup leaves its qualified name unclaimed, and a second server can
    take it while it is off. Switching the first one back on would then overwrite the second
    server's entry in the offer and in the validator map — a live change to a tool the person is
    not looking at, made from a row they are.
    """
    strict_x = {
        "type": "object",
        "properties": {"x": {"type": "string"}},
        "additionalProperties": False,
    }
    strict_y = {
        "type": "object",
        "properties": {"y": {"type": "string"}},
        "additionalProperties": False,
    }

    registry = ToolRegistry(
        classify_overrides={"a:b_c": "read-only", "a_b:c": "read-only"},
        disabled_tools={"a": ["b_c"]},
    )
    registry.replace_server("a", [tool("b_c", strict_x)])
    assert registry.resolve("a_b_c") is None, "switched off, so the name is free"
    registry.replace_server("a_b", [tool("c", strict_y)])
    assert registry.resolve("a_b_c") is not None

    problem = registry.set_tool_enabled("a", "b_c", True)
    assert "a_b_c" in problem and "already holds" in problem, problem
    kept = registry.resolve("a_b_c")
    assert kept is not None and kept.remote_name == "c", "the other server keeps what it was given"


def test_a_user_classification_is_accepted_and_a_wrong_one_is_refused():
    """The escape hatch is a written decision, and a typo in it is an error, not a default."""
    effect, problem = classify("browser_teleport", {"browser_teleport": "read-only"})
    assert effect == "read-only" and problem is None

    effect, problem = classify("browser_teleport", {"browser_teleport": "probably-fine"})
    assert effect == "unclassified"
    assert problem is not None and "not one of" in problem

    # A per-server key wins, so classifying one server's tool does not classify another's.
    effect, _ = classify(
        "browser_teleport",
        {
            "playwright:browser_teleport": "destructive",
            "browser_teleport": "read-only",
        },
        "playwright",
    )
    assert effect == "destructive"


def test_code_execution_is_not_registered_unless_it_is_asked_for():
    registry = ToolRegistry()
    problems = registry.replace_server(
        "playwright", [tool("browser_evaluate"), tool("browser_snapshot")]
    )
    assert registry.resolve("playwright_browser_evaluate") is None
    assert registry.resolve("playwright_browser_snapshot") is not None
    assert any("executes arbitrary code" in p for p in problems)

    offered = ToolRegistry(register=("browser_evaluate",))
    offered.replace_server("playwright", [tool("browser_evaluate")])
    spec = offered.resolve("playwright_browser_evaluate")
    assert spec is not None and spec.effect == "code-execution"


def test_the_refusal_names_a_config_key_the_reader_can_actually_write():
    """The advice inside a refusal is text someone types into a file, so it has to be a real key.

    Unknown config keys are *ignored* — pydantic's default — so a person who follows a message
    naming a key that does not exist writes a line that changes nothing and is told nothing. The
    message named ``[mcp].register`` from the day it was written while the field has always been
    ``register_tools`` (``config.py:396``; it is deliberately not called ``register``, because
    ``BaseModel`` owns that attribute). Found on 2026-10-19 while writing the instructions that
    ship inside the release bundle, which had copied the wrong key out of the message. This reads
    the keys out of the message and looks each one up on the model that parses the file, so
    renaming a field moves the advice with it instead of stranding it.
    """
    registry = ToolRegistry()
    problems = registry.replace_server("playwright", [tool("browser_evaluate")])
    refusal = next(p for p in problems if "executes arbitrary code" in p)

    named = re.findall(r"\[(\w+)\]\.(\w+)", refusal)
    assert named, "a refusal that tells the reader to add something has to say where"
    # The field maps are read off the classes, not off a dict of the classes: through a
    # `type[McpConfig]` value mypy resolves the attribute on pydantic's metaclass and reports a
    # name that exists. The runtime is right and the checker is wrong, and the fix is to not
    # give it the indirection.
    fields = {"mcp": McpConfig.model_fields, "permissions": PermissionsConfig.model_fields}
    for section, field in named:
        assert field in fields[section], (
            f"{refusal}\n— {section}.{field} is not a field of the config the loader parses"
        )


def test_a_server_that_reattributes_its_list_leaves_no_stale_tool_behind():
    """A tool that disappears cannot be called a turn later because an old entry survived."""
    registry = ToolRegistry()
    registry.replace_server("playwright", [tool("browser_navigate"), tool("browser_closing")])
    registry.replace_server("playwright", [tool("browser_navigate")])
    assert [s.name for s in registry.tools()] == ["playwright_browser_navigate"]
    assert registry.resolve("playwright_browser_closing") is None

    navigate = registry.resolve("playwright_browser_navigate")
    assert navigate is not None, "the surviving tool keeps its compiled validator"
    assert registry.argument_errors(navigate, {"url": "https://x.invalid"}) == []


def test_replacing_a_server_clears_its_old_problem_lines():
    registry = ToolRegistry()
    registry.replace_server("playwright", [tool("browser_teleport")])
    assert any("browser_teleport" in p for p in registry.problems())
    registry.replace_server("playwright", [tool("browser_navigate")])
    assert not any("browser_teleport" in p for p in registry.problems())
    registry.remove_server("playwright")
    assert registry.tools() == () and registry.problems() == ()


def test_names_are_qualified_so_two_servers_cannot_collide():
    registry = ToolRegistry()
    registry.replace_server("playwright", [tool("browser_navigate")])
    registry.replace_server("puppeteer", [tool("browser_navigate")])
    assert {s.name for s in registry.tools()} == {
        "playwright_browser_navigate",
        "puppeteer_browser_navigate",
    }
    assert registry.resolve("browser_navigate") is None


def test_openai_tools_pass_the_servers_own_schema_through():
    """Rewriting a schema would be a claim about a tool we did not make."""
    registry = ToolRegistry()
    registry.replace_server(
        "playwright", [tool("browser_console_messages", MEASURED_CONSOLE_SCHEMA)]
    )
    offered = registry.openai_tools()
    assert offered[0]["function"]["name"] == "playwright_browser_console_messages"
    assert offered[0]["function"]["parameters"]["required"] == ["level"]


# ---------------------------------------------------------------- per-tool switches (ADR-068)


def test_a_tool_switched_off_in_the_panel_is_not_offered_and_says_why():
    """The veto is read at startup, before the offer is built, not after.

    A tool that is filtered out of ``openai_tools()`` but still resolvable would be callable by a
    model that guessed the name, which is the opposite of what a switch drawn on screen means.
    """
    registry = ToolRegistry(disabled_tools={"playwright": ["browser_navigate"]})
    registry.replace_server("playwright", [tool("browser_navigate"), tool("browser_snapshot")])

    assert [s.name for s in registry.tools()] == ["playwright_browser_snapshot"]
    assert [t["function"]["name"] for t in registry.openai_tools()] == [
        "playwright_browser_snapshot"
    ]
    assert registry.resolve("playwright_browser_navigate") is None

    row = registry.row_for("playwright_browser_navigate")
    assert row is not None
    assert (row.enabled, row.offered, row.reason) == (False, False, "off")


def test_the_panel_lists_every_advertised_tool_offered_or_not():
    """One row per advertised tool, including the ones no switch can turn on.

    The count is the measured one for the browser server: 25 advertised, 2 refused before this
    panel was asked about, 23 offered. A list built from the *offer* would show 23 switches and
    leave the person to discover the other two by trying them.
    """
    registry = ToolRegistry()
    problems = registry.replace_server(
        "playwright", [tool(name) for name in MEASURED_TOOLS]
    )

    rows = registry.rows()
    assert len(rows) == len(MEASURED_TOOLS) == 25
    assert sum(1 for r in rows if r.offered) == 23
    assert sorted(r.remote_name for r in rows if r.reason == "code-execution") == [
        "browser_evaluate",
        "browser_run_code_unsafe",
    ]
    assert len(problems) == 2, problems
    assert registry.rows("playwright") == rows, "naming a server narrows the same rows"
    assert registry.rows("no-such-server") == ()


def test_switching_a_tool_off_and_on_moves_it_out_of_the_offer_and_back():
    """Live in both directions, and the pool it comes back from is the one already classified.

    Re-advertising is not needed to put a tool back, and that is the point: the switch cannot ask
    a server for a new list, so it cannot smuggle in a name this build never classified.
    """
    registry = ToolRegistry()
    registry.replace_server("playwright", [tool("browser_navigate"), tool("browser_snapshot")])

    assert registry.set_tool_enabled("playwright", "browser_navigate", False) == ""
    assert [s.name for s in registry.tools()] == ["playwright_browser_snapshot"]
    row = registry.row_for("playwright_browser_navigate")
    assert row is not None and (row.enabled, row.offered, row.reason) == (False, False, "off")

    assert registry.set_tool_enabled("playwright", "browser_navigate", True) == ""
    assert sorted(s.name for s in registry.tools()) == [
        "playwright_browser_navigate",
        "playwright_browser_snapshot",
    ]
    back = registry.row_for("playwright_browser_navigate")
    assert back is not None and (back.enabled, back.offered, back.reason) == (True, True, "")
    navigate = registry.resolve("playwright_browser_navigate")
    assert navigate is not None, "and it keeps the validator the server's own schema compiled"
    assert registry.argument_errors(navigate, {"url": "https://x.invalid"}) == []


def test_a_tool_veto_survives_the_server_advertising_again():
    """A restart is not an undo. The veto is a decision about a name, not about a session.

    ``remove_server`` drops the rows — there is nothing to say about a tool this process can no
    longer see — and the veto stays, which is what makes the next advertisement filtered.
    """
    registry = ToolRegistry()
    registry.replace_server("playwright", [tool("browser_navigate")])
    registry.set_tool_enabled("playwright", "browser_navigate", False)

    registry.remove_server("playwright")
    assert registry.rows() == ()
    assert registry.row_for("playwright_browser_navigate") is None

    registry.replace_server("playwright", [tool("browser_navigate"), tool("browser_snapshot")])
    assert [s.name for s in registry.tools()] == ["playwright_browser_snapshot"]
    row = registry.row_for("playwright_browser_navigate")
    assert row is not None and (row.enabled, row.offered, row.reason) == (False, False, "off")


def test_a_switch_cannot_offer_a_tool_that_a_gate_refused():
    """The switch is the last gate, so it only ever narrows — and the row says so.

    ``enabled`` and ``offered`` are different fields for exactly this case: a person can turn
    ``PowerShell`` on here and it is still not offered, because the code-execution rule and
    ``[mcp].register_tools`` sit in front. A row that reported it as offered would be a control
    that does nothing, with no sentence anywhere to say why.
    """
    registry = ToolRegistry()
    registry.replace_server(
        "windows-mcp", [tool("PowerShell"), tool("Screenshot"), tool("browser_teleport")]
    )

    refused = {r.remote_name: r.reason for r in registry.rows() if not r.offered}
    assert refused == {"PowerShell": "code-execution", "browser_teleport": "unclassified"}

    assert registry.set_tool_enabled("windows-mcp", "PowerShell", True) == ""
    row = registry.row_for("windows-mcp_PowerShell")
    assert row is not None and row.enabled is True and row.offered is False
    assert row.reason == "code-execution", "the reason that actually blocks it, not 'off'"
    assert registry.resolve("windows-mcp_PowerShell") is None

    registered = ToolRegistry(register=("PowerShell",))
    registered.replace_server("windows-mcp", [tool("PowerShell")])
    assert [s.name for s in registered.tools()] == ["windows-mcp_PowerShell"]


def test_a_switch_for_a_tool_no_server_ever_advertised_says_so():
    """A typo is refused to the person's face, not filed away where it matches nothing.

    A veto list is read for years, and a name in it that never matched anything reads, for years,
    like a decision somebody made.
    """
    registry = ToolRegistry()
    registry.replace_server("playwright", [tool("browser_navigate")])

    problem = registry.set_tool_enabled("playwright", "browser_navigat", False)
    assert "has advertised no tool named" in problem
    assert registry.set_tool_enabled("puppeteer", "browser_navigate", False) != ""
    assert [s.name for s in registry.tools()] == ["playwright_browser_navigate"]


# -------------------------------------------------------------------------- validation


def test_arguments_are_checked_against_the_schema_the_server_published():
    registry = ToolRegistry()
    registry.replace_server(
        "playwright", [tool("browser_console_messages", MEASURED_CONSOLE_SCHEMA)]
    )
    spec = registry.resolve("playwright_browser_console_messages")
    assert spec is not None

    assert registry.argument_errors(spec, {"level": "error"}) == []
    errors = registry.argument_errors(spec, {})
    assert any("level" in e for e in errors), errors
    assert any("level" in e for e in registry.argument_errors(spec, {"level": "shouting"}))
    assert any("forbids" in e for e in registry.argument_errors(spec, {"level": "info", "x": 1}))


def test_a_tool_with_no_schema_takes_no_arguments_rather_than_any_arguments():
    """An absent schema is an empty object schema, not an open gate."""
    registry = ToolRegistry()
    registry.replace_server("playwright", [tool("browser_close")])
    spec = registry.resolve("playwright_browser_close")
    assert spec is not None
    assert registry.argument_errors(spec, {}) == []


def test_a_malformed_schema_is_a_problem_not_an_open_gate():
    registry = ToolRegistry()
    problems = registry.replace_server(
        "playwright", [tool("browser_broken", {"type": "object", "required": 7})]
    )
    assert registry.resolve("playwright_browser_broken") is None
    assert len(problems) == 1 and "browser_broken" in problems[0]

    with pytest.raises(InvalidSchema):
        compile_schema({"type": "object", "properties": {"a": {"type": 5}}})


def test_extra_arguments_are_only_refused_when_the_schema_says_so():
    strict = {"type": "object", "properties": {"a": {}}, "additionalProperties": False}
    loose = {"type": "object", "properties": {"a": {}}}
    assert unknown_arguments({"a": 1, "b": 2}, strict) == ["b"]
    assert unknown_arguments({"a": 1, "b": 2}, loose) == []


# ---------------------------------------------------------------------- argument safety


def test_the_summary_shown_to_a_human_never_prints_a_credential():
    """An approval card that prints arguments in full can print a password the user typed."""
    summary = summarise_arguments(
        {"password": "hunter2-hunter2", "Authorization": "Bearer abc", "url": "https://x.invalid"}
    )
    assert "hunter2" not in summary and "Bearer abc" not in summary
    assert "<15 chars, not shown>" in summary
    assert "url=https://x.invalid" in summary


def test_the_summary_scrubs_a_credential_sitting_under_a_neutral_name():
    """The name guard cannot see a secret in a *value*, and that is where the model puts one.

    ``browser_type`` sends the typed text under ``text`` and ``browser_navigate`` under ``url``,
    so a card whose reason is "the page can be undone by navigating back" used to print the
    password in the same sentence — and that card is broadcast to every open window. The log's
    own patterns now run over the rendered value, which is the same rule applied to the same
    bytes twice rather than two lists that drift.
    """
    summary = summarise_arguments(
        {
            "element": "the password field",
            "text": "Authorization: Bearer sk-proj-Ab3dEf9GhIjKlMnOpQrStUvWxYz",
            "url": "https://admin:hunter2@intranet.invalid/login",
        }
    )
    assert "sk-proj-" not in summary, summary
    assert "hunter2" not in summary, summary
    assert "https://[redacted]@intranet.invalid/login" in summary, summary
    assert "the password field" in summary, "what a person needs in order to decide stays visible"


def test_a_long_value_is_scrubbed_before_it_is_cut():
    """Cutting first can leave a credential in a piece too short for the pattern to see.

    The vendor pattern asks for twelve characters after ``sk-``. A value truncated at eighty
    characters keeps whatever of a token happened to fall inside that window, and a fourteen
    character prefix is not a match for the pattern — so the card printed the front of a live key
    in the clear while its own reason described the action. Scrubbing the whole value first means
    the only thing a cut can remove is text that is already safe to show.
    """
    filler = "the page asks for the account key and then the answer is typed into "
    secret = "sk-abcdefghijklmnop"
    assert len(filler) == 68, "the token has to straddle the cut at 77 for this to bite"

    summary = summarise_arguments({"text": f"{filler}{secret}trailing"})
    assert "sk-" not in summary, summary
    # The marker is there in full, where the token was: what must not survive is the token, and
    # the only reason it does not is that it was replaced before the cut ran.
    assert "typed into [redacted]" in summary, summary


def test_the_summary_is_bounded_however_long_the_arguments_are():
    summary = summarise_arguments({"text": "y" * 5_000, "more": "z" * 5_000})
    assert len(summary) <= MAX_ARGS_SUMMARY
    assert summary.endswith("…")


def test_the_summary_keeps_the_shapes_a_person_needs_to_decide():
    summary = summarise_arguments({"ref": 3, "doubleClick": True, "paths": ["a.png"]})
    assert summary == "ref=3, doubleClick=true, paths=[\"a.png\"]"


# --------------------------------------------------------- images in a result (ADR-070)


def _result(*blocks: Any, structured: Any = None) -> Any:
    """A ``CallToolResult`` shape, without pulling the SDK's model into a unit test.

    The attributes are the ones the SDK's ``CallToolResult`` actually carries (``content``,
    ``structuredContent``), which is what ``_result_parts`` reads through ``getattr``.
    """
    return SimpleNamespace(content=list(blocks), structuredContent=structured)


def _image_block(mime: str, data: bytes) -> Any:
    return SimpleNamespace(type="image", mimeType=mime, data=base64.b64encode(data).decode())


def test_an_image_block_is_kept_and_the_model_is_told_it_was_shown():
    """The person sees the picture; the model gets a sentence about it, never the pixels."""
    png = b"\x89PNG\r\n\x1a\n" + b"pixels" * 40
    text, images = _result_parts(
        _result(
            SimpleNamespace(type="text", text="screenshot taken"),
            _image_block("image/png", png),
        )
    )
    assert images == (ResultImage(mime="image/png", data=png),)
    assert text.startswith("screenshot taken")
    assert "[image/png, 248 B — shown to the person in the conversation" in text
    assert "the bytes are not in this result]" in text
    assert base64.b64encode(png).decode() not in text, "the model must not be handed the pixels"


def test_the_size_named_to_the_model_is_the_decoded_size_not_the_base64_length():
    """A base64 blob is a third longer than the bytes it holds, and the transcript says which."""
    data = b"a" * 4096
    text, images = _result_parts(_result(_image_block("image/jpeg", data)))
    assert images[0].size == 4096
    assert "[image/jpeg, 4 KB —" in text, text
    assert "5 KB" not in text, "the encoded length is a transport detail, not the image's size"


def test_an_image_bigger_than_the_ceiling_is_refused_and_names_both_numbers():
    """A server that decides to return a huge frame is stopped by this build's number."""
    data = b"\x00" * (MAX_RESULT_IMAGE_BYTES * 3)
    text, images = _result_parts(_result(_image_block("image/png", data)))
    assert images == ()
    assert "6.0 MB" in text, "what the server actually sent"
    assert "not shown: over this build's 2.0 MB image ceiling" in text


def test_the_fifth_image_of_one_call_is_refused_and_says_the_call_already_returned_four():
    blocks = [_image_block("image/png", bytes([i]) * 8) for i in range(MAX_RESULT_IMAGES + 1)]
    text, images = _result_parts(_result(*blocks))
    assert len(images) == MAX_RESULT_IMAGES
    assert text.count("shown to the person") == MAX_RESULT_IMAGES
    assert f"not shown: this call already returned {MAX_RESULT_IMAGES} image(s)" in text


def test_pictures_whose_total_would_pass_the_ceiling_are_refused_from_the_one_that_breaks_it():
    """The count is not the only bound: four 2 MB pictures is 8 MB, and no frame carries that.

    The boundary is exact — two 2 MB pictures fill the 4 MB total and the next byte is refused —
    because the socket's frame ceiling is derived from this number, and a frame the transport
    drops is a picture the model was told the person saw.
    """
    full = b"\x00" * MAX_RESULT_IMAGE_BYTES
    text, images = _result_parts(
        _result(
            _image_block("image/png", full),
            _image_block("image/png", full),
            _image_block("image/png", b"\x00" * 1024),
        )
    )
    assert [image.size for image in images] == [MAX_RESULT_IMAGE_BYTES, MAX_RESULT_IMAGE_BYTES]
    assert sum(image.size for image in images) == MAX_RESULT_IMAGE_TOTAL_BYTES
    assert "not shown: this call's pictures would pass this build's 4.0 MB total" in text


def test_an_image_block_with_no_data_says_so_instead_of_decoding_the_word_none():
    """Found while writing this: ``b64decode("None", validate=True)`` answers with 3 bytes.

    A block whose ``data`` attribute is missing would otherwise become a three-byte "image"
    the window tries to paint, and the model would be told a picture was shown.
    """
    text, images = _result_parts(
        _result(SimpleNamespace(type="image", mimeType="image/png", data=None))
    )
    assert images == (), "no bytes means no image"
    assert "image block carried no data" in text


def test_base64_that_is_not_base64_is_reported_rather_than_swallowed():
    text, images = _result_parts(
        _result(SimpleNamespace(type="image", mimeType="image/webp", data="not base64 at all!!"))
    )
    assert images == ()
    assert "image/webp image block carried base64 this build could not decode" in text


def test_a_resource_block_is_still_reported_as_omitted_and_not_turned_into_a_picture():
    """Only an ``image`` block becomes a picture; everything else keeps the old sentence."""
    text, images = _result_parts(_result(SimpleNamespace(type="resource", resource=object())))
    assert images == ()
    assert text == "[resource content omitted]"


def test_a_result_with_no_content_blocks_still_falls_back_to_its_structured_content():
    text, images = _result_parts(_result(structured={"ok": True}))
    assert text == '{"ok": true}'
    assert images == ()


# ----------------------------------------------------------- a server that never came up


def test_the_stderr_tail_keeps_the_last_line_and_says_where_the_rest_went():
    """One line on screen, and a sentence that names the log for the rest.

    Measured on this machine on 2026-10-21 against the search server this build ships: eleven
    lines came down the pipe, and the last one was the whole diagnosis — ``ModuleNotFoundError:
    No module named 'mcp.server.fastmcp'. This is mcp 2.x, where FastMCP was renamed to MCPServer
    … or pin 'mcp<2' to keep running v1 code``. The ten above it are file paths, which belong in a
    post-mortem and not in a row of a panel. The count in the sentence is the count of *every*
    line, not the number of slots the buffer has, because a person following it into the log will
    find eleven.
    """
    from maximus.mcp.client import _StderrPipe

    pipe = _StderrPipe("probe")
    for number in range(1, 12):
        pipe._emit(f"line {number}".encode())
    assert pipe.tail() == "line 11 (its last line; 10 earlier line(s) went to the log)"
    pipe.close()

    quiet = _StderrPipe("probe")
    assert quiet.tail() == "", "a server that said nothing must not be given a sentence"
    quiet._emit(b"only this")
    assert quiet.tail() == "only this", "and one line needs no count"
    quiet.close()


def test_the_stderr_tail_is_scrubbed_and_bounded_the_way_everything_on_screen_is():
    """The log's own secret patterns, because this line goes to a panel (ADR-052's rule).

    A third-party server printing its own configuration on the way out is not hypothetical, and
    the tail is the first piece of a server's stderr this build puts in front of a person rather
    than in a file they have to go looking for.
    """
    from maximus.mcp.client import TAIL_LINE_CHARS, _StderrPipe

    pipe = _StderrPipe("probe")
    pipe._emit(b"connecting with token=sk-proj-abcdefghijklmnopqrstuvwxyz123456")
    tail = pipe.tail()
    assert "sk-proj" not in tail, tail
    assert "[redacted]" in tail, tail

    long_pipe = _StderrPipe("probe")
    long_pipe._emit(b"x" * (TAIL_LINE_CHARS + 100))
    long_tail = long_pipe.tail()
    assert len(long_tail) == TAIL_LINE_CHARS, len(long_tail)
    assert long_tail.endswith("…")
    pipe.close()
    long_pipe.close()


def test_a_stderr_line_longer_than_the_cap_is_counted_rather_than_kept():
    """A server can put megabytes on one line, and the deque's length bound does not see that.

    ``TAIL_LINES`` bounds how many lines are held, never how big one may be, so a child printing a
    minified page, a base64 screenshot or an unbroken progress bar to stderr grows a single entry
    without limit. The bytes are still read — a pipe that stops being drained blocks the child that
    wrote to it, which looks like a server that stopped answering — but only the first
    ``MAX_LINE_BYTES`` of a line are kept, and the line says how much was dropped.
    """
    from maximus.mcp.client import MAX_LINE_BYTES, TAIL_JOIN_SECONDS, TAIL_LINE_CHARS, _StderrPipe

    pipe = _StderrPipe("rambler")
    os.write(pipe.child_fd, b"y" * (MAX_LINE_BYTES + 5_000) + b"\n")
    pipe.hand_off()
    pipe.wait_closed(TAIL_JOIN_SECONDS)

    tail = pipe.tail()
    assert "5000 more byte(s) on this line, not kept" in tail, tail
    assert len(tail) <= TAIL_LINE_CHARS, len(tail)
    held = pipe._tail[0]
    assert len(held) <= MAX_LINE_BYTES + 64, (
        f"what is *held* is bounded, not only what is shown: {len(held)} bytes"
    )
    assert held.startswith("[5000 more byte(s)"), "the note survives the card's own cut"
    pipe.close()


async def test_a_server_that_dies_on_the_way_up_says_why_in_the_problem_line():
    """The symptom is not the diagnosis, and the row is the only thing most people read.

    A real subprocess here, on purpose: a Python that writes one line to stderr and exits without
    speaking the protocol. The transport can only report ``Connection closed`` — which is all the
    panel said about the shipped search server for as long as it shipped, on a machine where the
    child had been explaining a missing module the whole time — so what the child said has to
    travel with it.
    """
    hub = McpHub([])
    spec = ServerSpec(
        name="dies",
        command=sys.executable,
        args=(
            "-c",
            "import sys; print('ModuleNotFoundError: no such module', file=sys.stderr); "
            "sys.exit(3)",
        ),
    )
    problem = await hub.start_server(spec)
    assert "the server was not started" in problem, problem
    assert "What it said before it died: ModuleNotFoundError: no such module" in problem, problem

    statuses = [status for status in hub.statuses() if status.name == "dies"]
    assert len(statuses) == 1
    assert statuses[0].connected is False
    assert statuses[0].problem == problem, "the panel reads the status, not the return value"
    await hub.shutdown()


def test_a_start_that_ran_out_of_time_says_which_clock_ran_out():
    """A slow start is reported as a window, not as an empty colon.

    Measured on this machine on 2026-10-27: ``uvx windows-mcp==0.8.8 serve`` on a machine with no
    cached environment spent 8.8 s installing 86 packages and then missed the handshake, and the
    line the panel and the log both carried was ``TimeoutError:  — the server was not started``.
    ``str()`` of that exception is empty, so the sentence ended with a colon and nothing after it:
    it said a clock ran out and not which clock, how long it was, or that a first run downloads
    before it answers. The row was real and switchable, and the number is what makes it so.
    """
    slow = describe_start_failure(TimeoutError(), 30.0)
    assert "did not answer the MCP handshake within 30s" in slow, slow
    assert "the server was not started" in slow, slow
    assert "uvx" in slow, "the sentence has to name the thing that spends the window"
    assert "TimeoutError: " not in slow, f"an empty message must not leave a bare colon: {slow}"

    # The other two shapes, unchanged apart from the colon that was never wanted.
    said = describe_start_failure(RuntimeError("connection closed"), 30.0)
    assert said == "RuntimeError: connection closed — the server was not started", said
    quiet = describe_start_failure(RuntimeError(), 30.0)
    assert quiet == "RuntimeError — the server was not started", quiet


def test_a_handshake_timeout_and_a_listing_timeout_are_not_the_same_sentence():
    """The two clocks stay two sentences, and this is where that pair is pinned.

    Both asks run under ``connect_timeout_s``, so what comes back is a ``TimeoutError`` either way
    and the sentence has to be chosen by class rather than by the exception's own words — which is
    empty for both. One wording for two clocks is a wrong direction: a server that never launched
    is a question about the process launch and the package a first run downloads, a server that
    negotiated and then blocked in its own tool discovery is a question about that server's startup
    work. The listing now raises ``_ListingTimeout`` so the sentence follows the clock that expired;
    asserting the two sentences against each other is what stops them collapsing back into one.
    """
    handshake = describe_start_failure(TimeoutError(), 30.0)
    listing = describe_start_failure(
        _ListingTimeout("playwright: the tool listing did not answer"), 30.0
    )

    assert listing != handshake, "one wording for two clocks is the bug this keeps apart"
    assert "did not answer the MCP handshake within 30s" in handshake, handshake
    assert "list its tools" not in handshake, "the handshake sentence does not mention the listing"
    assert "answered the handshake" in listing, listing
    assert "did not list its tools within 30s" in listing, listing
    assert "the server was not started" in listing, "both are still a refusal to call it up"
    assert isinstance(_ListingTimeout(), TimeoutError), (
        "it is still a timeout, so every caller that catches one keeps catching it"
    )


def test_a_grouped_connect_failure_reports_the_leaf_not_the_wrapper():
    """The unwrap this module comments at length about, pinned with the exception it exists for.

    A failed dial comes back from the SDK's task group as
    ``ExceptionGroup("unhandled errors in a TaskGroup (1 sub-exception)", [ConnectError(...)])``
    — and until a recomputation two lines below the unwrap overwrote its answer, the person
    read the wrapper. A grouped exception was the one shape no test handed it, which is how the
    dead half survived: a check that cannot fail is a defect, and so is one that never passes.
    """
    inner = ConnectionError("All connection attempts failed")
    # The real SDK shape, and the one the docstring above quotes: an ExceptionGroup, whose parent
    # BaseExceptionGroup the product's unwrap also accepts. Handing the wrapper's parent here would
    # keep the check green while describing a shape no task group ever raises.
    group = ExceptionGroup("unhandled errors in a TaskGroup (1 sub-exception)", [inner])
    sentence = describe_start_failure(group, 30.0)
    assert "ConnectionError: All connection attempts failed" in sentence, sentence
    assert "unhandled errors in a TaskGroup" not in sentence, "the wrapper is not the sentence"


# ------------------------------------------------------------------- the hub's own honesty


async def test_a_closed_server_stops_being_reported_as_connected():
    """Found by the gate probe against the real server, and pinned here so it stays fixed.

    ``shutdown()`` closed the session and left ``connected`` naming the server, so a report
    written after shutdown — ``maximus mcp --connect`` writes one, and a late ``session.hello``
    could too — said a browser was open on a machine that had just closed one.

    The status is seeded directly because the alternative is a subprocess: the invariant
    under test is what ``shutdown()`` does to the report, not what a server does to a pipe.
    """
    hub = McpHub([])
    hub._statuses["playwright"] = ServerStatus(
        name="playwright",
        connected=True,
        version="1.64.0-alpha-1790635538000",
        protocol="2025-11-25",
        tools=25,
    )
    assert hub.connected == ("playwright",)
    await hub.shutdown()
    assert not hub.connected
    status = hub.statuses()[0]
    assert status.connected is False
    assert "shut down" in (status.problem or "")
    assert status.protocol == "2025-11-25", "what the server was stays true; only reach changed"


async def test_closing_twice_is_not_an_error():
    """Shutdown runs from the lifespan and from a signal path; the second one must be quiet."""
    hub = McpHub([])
    await hub.shutdown()
    await hub.shutdown()
    assert hub.connected == ()


async def test_sessions_are_closed_in_the_opposite_order_they_were_opened():
    """Kept for the log, not for legality — see the two checks after this one.

    The order used to be what anyio required: one task held every transport, the scopes nested in
    opening order, and they had to be exited innermost-first (ADR-064). ADR-065 gave each
    transport its own task, so nothing nests and the order no longer decides whether a close is
    legal. It is still asserted, because a shutdown that closes the browser before the desktop
    server it was driving reads wrong in a log even when nothing requires the other way round.
    """
    closed: list[str] = []
    hub = McpHub([])
    for name in ("playwright", "windows-mcp"):
        stop = asyncio.Event()

        async def serve(name: str = name, stop: asyncio.Event = stop) -> None:
            await stop.wait()
            closed.append(name)

        hub._transports[name] = _Transport(task=asyncio.create_task(serve()), stop=stop)
        hub._statuses[name] = ServerStatus(name=name, connected=True, tools=1)

    await hub.shutdown()

    assert closed == ["windows-mcp", "playwright"]
    assert not hub.connected


class _TaskScopedScopes:
    """What anyio enforces about cancel scopes, modelled per task.

    A scope has to be exited on the task that entered it, and innermost-first *within* that task.
    The hub used to hold every server's scopes on one task, which made them nest: closing the
    first-opened server exited a scope while a later one was still open. Measured on this machine
    on 2026-10-20 with the browser and the desktop server connected — restarting the browser one
    raised "Attempted to exit a cancel scope that isn't the current task's current cancel scope"
    out of the SDK's own cleanup, and the tool-server owner task died with it. This fake raises
    that sentence so the rule is enforced by the check rather than remembered by the reader, and
    records the offence so the assertion can name which server committed it.
    """

    def __init__(self) -> None:
        self._open: dict[Any, list[str]] = {}
        self.violations: list[str] = []
        #: Every session this harness built, in start order — so a test can reach the object the
        #: hub is holding (the hub hands it out nowhere else) and make it fail on purpose.
        self.sessions: list[Any] = []

    def enter(self, name: str) -> None:
        self._open.setdefault(asyncio.current_task(), []).append(name)

    def exit(self, name: str) -> None:
        stack = self._open.get(asyncio.current_task()) or []
        if not stack or stack[-1] != name:
            self.violations.append(name)
            msg = (
                "Attempted to exit a cancel scope that isn't the current task's "
                "current cancel scope"
            )
            raise RuntimeError(msg)
        stack.pop()


class _ScopedTransport:
    """A stdio transport that opens one scope, and a session context that opens another.

    Two per server, because that is what the SDK does — a task group around the pipes and one
    inside the session — and the inner/outer relationship is exactly what went wrong. The
    read/write pair is opaque to the hub, so the fake carries the server's name in it and hands
    it to the session.
    """

    def __init__(self, name: str, scopes: _TaskScopedScopes) -> None:
        self.name = name
        self._scopes = scopes

    async def __aenter__(self) -> tuple[str, str]:
        self._scopes.enter(f"{self.name}:transport")
        return self.name, self.name

    async def __aexit__(self, *_: object) -> bool:
        self._scopes.exit(f"{self.name}:transport")
        return False


class _ScopedSession:
    """A stand-in ``ClientSession`` that answers the two calls a start makes."""

    def __init__(self, name: str, scopes: _TaskScopedScopes) -> None:
        self.name = name
        self._scopes = scopes

    async def __aenter__(self) -> _ScopedSession:
        self._scopes.enter(f"{self.name}:session")
        return self

    async def __aexit__(self, *_: object) -> bool:
        self._scopes.exit(f"{self.name}:session")
        return False

    async def initialize(self) -> Any:
        return SimpleNamespace(
            serverInfo=SimpleNamespace(name=self.name, version="1.0"),
            protocolVersion="2025-11-25",
            capabilities=SimpleNamespace(
                tools=True, resources=False, prompts=False, logging=False, completion=False
            ),
        )

    async def list_tools(self) -> Any:
        return SimpleNamespace(tools=[])

    #: The base-protocol ping the real session has and the park asks for. A spec-compliant
    #: server answers one; set ``fail_ping`` to the exception a dead one raises instead.
    fail_ping: BaseException | None = None

    async def send_ping(self) -> None:
        if self.fail_ping is not None:
            raise self.fail_ping


class _TransportThatNeverAnswers:
    """A stdio transport whose spawn never returns — the shape of a mid-handshake stall."""

    async def __aenter__(self) -> Any:
        await asyncio.Event().wait()
        raise AssertionError("unreachable")

    async def __aexit__(self, *_: object) -> bool:
        return False


def _scoped_hub(
    scopes: _TaskScopedScopes,
    monkeypatch: pytest.MonkeyPatch,
    *,
    keepalive_s: float | None = 30.0,
) -> McpHub:
    """A real ``McpHub`` whose transport and session are the scoped fakes above.

    The hub itself is not faked: the point is which task enters and exits what, and that decision
    lives inside the hub.
    """

    def fake_stdio_client(params: Any, *, errlog: Any = None) -> Any:
        return _ScopedTransport(str(params.args[0]), scopes)

    def fake_session(read: Any, write: Any) -> Any:
        session = _ScopedSession(str(read), scopes)
        scopes.sessions.append(session)
        return session

    monkeypatch.setattr("maximus.mcp.client.stdio_client", fake_stdio_client)
    monkeypatch.setattr("maximus.mcp.client.ClientSession", fake_session)
    return McpHub(
        [
            ServerSpec(name=name, command=sys.executable, args=(name,))
            for name in ("playwright", "windows-mcp")
        ],
        keepalive_s=keepalive_s,
    )


async def test_closing_one_server_does_not_disturb_an_older_one(monkeypatch: pytest.MonkeyPatch):
    """The rule the shared-task shape could not hold, and the reason each transport has a task.

    ``playwright`` is opened first, so under the old shape its scope was the *outer* one and
    closing it while ``windows-mcp`` was still connected was illegal — the restart path hit this
    every time the head switch relaunched the browser, which is how a settings toggle came to
    kill every tool server in the process.
    """
    scopes = _TaskScopedScopes()
    hub = _scoped_hub(scopes, monkeypatch)

    assert await hub.start() == ()
    assert hub.connected == ("playwright", "windows-mcp")

    assert await hub.close_server("playwright", reason="switched off in the server panel") is True
    assert scopes.violations == [], "closing the first-opened server broke the other one's scopes"
    assert [s.name for s in hub.statuses() if s.connected] == ["windows-mcp"], (
        "the other server is untouched"
    )

    await hub.shutdown()
    assert scopes.violations == []
    assert not hub.connected


async def test_restarting_one_server_leaves_the_other_one_connected(
    monkeypatch: pytest.MonkeyPatch,
):
    """The head switch's exact move, with the desktop server in the way.

    A restart is a close and an open, so it inherits the ordering rule — and the shipped default
    configuration now has two servers, so "in the way" is the normal case rather than an edge.
    """
    scopes = _TaskScopedScopes()
    hub = _scoped_hub(scopes, monkeypatch)
    assert await hub.start() == ()

    spec = hub.spec_for("playwright")
    assert spec is not None
    # The two calls ``mcp/stack.py::restart_server`` makes, in that order: close, then open.
    assert await hub.close_server(spec.name, reason="restarted") is True
    assert await hub.start_server(spec) == ""
    assert scopes.violations == [], "a restart broke the other server's scopes"
    assert {s.name for s in hub.statuses() if s.connected} == {"playwright", "windows-mcp"}

    await hub.shutdown()
    assert scopes.violations == []


async def test_starting_a_name_that_is_already_connected_refuses_instead_of_replacing(
    monkeypatch: pytest.MonkeyPatch,
):
    """A second command line for a live name would orphan the first server's process.

    ``_transports[name]`` is the only handle on the task that entered that server's scopes and on
    the child it holds, and it is also what ``close_server`` and ``shutdown`` look up. Overwriting
    it leaves a running tool server that nothing in the product can stop: the panel's switch closes
    the *new* session, and the old one is reaped only when this process exits. The panel reaches
    this by adding a definition whose name matches a server found in someone else's configuration —
    the store's name check covers its own file and nobody else's.
    """
    scopes = _TaskScopedScopes()
    hub = _scoped_hub(scopes, monkeypatch)
    assert await hub.start() == ()
    spec = hub.spec_for("playwright")
    assert spec is not None

    problem = await hub.start_server(spec)
    assert problem and "already open" in problem, problem
    assert len(hub._transports) == 2, "the live transport was replaced rather than refused"
    assert hub.connected == ("playwright", "windows-mcp")

    # And the session that was already there is still the one the product can close.
    assert await hub.close_server("playwright", reason="switched off in the server panel") is True
    assert scopes.violations == []
    await hub.shutdown()
    assert scopes.violations == []


async def test_a_second_start_while_the_first_is_still_handshaking_refuses(
    monkeypatch: pytest.MonkeyPatch,
):
    """The same rule, one handshake earlier — the version the refusal could not see.

    ``_transports[name]`` is written only after the handshake answers, so the refusal above has
    nothing to see while a start of the same name is mid-handshake; the second call would pass
    it, spawn its own child, and the second assignment would drop the only handle on the first
    — the exact orphan the refusal's comment says it exists to prevent. The hub keeps its own
    in-flight ledger rather than trusting that every caller is the single-owner queue.
    """
    monkeypatch.setattr(
        "maximus.mcp.client.stdio_client",
        lambda params, *, errlog=None: _TransportThatNeverAnswers(),
    )
    hub = McpHub([ServerSpec(name="solo", command=sys.executable, args=("solo",))])
    spec = hub.spec_for("solo")
    assert spec is not None, "the hub was built with this spec, so it names it"
    first = asyncio.create_task(hub.start_server(spec))
    await asyncio.sleep(0.05)  # the spawn is entered and stuck; the ledger alone knows it

    problem = await hub.start_server(spec)
    assert problem and "already in flight" in problem, problem
    assert not hub.connected, "the refusal started nothing"

    # Give the stalled first start its give-up back, the way `lifecycle.shutdown` would.
    first.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await first
    assert hub._starting == set(), "the flight ended but its ledger entry did not"
    await hub.shutdown()


async def test_a_give_up_inside_the_spawn_window_kills_the_child_it_had_started(
    monkeypatch: pytest.MonkeyPatch,
):
    """The orphan shape ADR-064's give-up branch left open, pinned against a real child.

    ``stdio_client``'s ``__aenter__`` starts the child and then finishes its own setup. A
    cancellation landing in that window unwinds the SDK's frames after the spawn and before it
    hands back a process object — and the give-up branch is exactly that: ``lifecycle.shutdown()``
    reaches it when a close does not answer. The cleanup the transport task then runs attempts
    ``stack.__aexit__``, which on a manager that never entered cleans nothing, so the child kept
    serving until this process exited. The snapshot diff in ``_reap_cancelled_spawn`` is the
    claimed fix, so the pin plants a real child, gives up mid-spawn, and asks whether it dies —
    a fake that only recorded a ``kill`` call would certify nothing about the process list.
    """
    pids: list[int] = []

    class _SpawnsThenStalls:
        """The SDK's shape as the audit read it: the spawn happens, its return never does."""

        async def __aenter__(self) -> Any:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-c",
                "import time; time.sleep(60)",
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            pids.append(proc.pid)
            await asyncio.Event().wait()  # the setup that follows the spawn never completes
            raise AssertionError("unreachable")

        async def __aexit__(self, *_: object) -> bool:
            # What the handler actually attempts here: nothing, because nothing was entered.
            return False

    monkeypatch.setattr(
        "maximus.mcp.client.stdio_client",
        lambda params, *, errlog=None: _SpawnsThenStalls(),
    )
    hub = McpHub([ServerSpec(name="solo", command=sys.executable, args=("solo",))])
    spec = hub.spec_for("solo")
    assert spec is not None, "the hub was built with this spec, so it names it"
    first = asyncio.create_task(hub.start_server(spec))
    # The window opens only once the child exists; the pin has to give up inside it, not before.
    await wait_for(lambda: len(pids) == 1, timeout_s=5.0)
    assert parent_alive(pids[0]), "the planted child was not alive to be reaped"

    first.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await first

    # The give-up branch joins the transport task before raising, so by here the reaper has run;
    # the poll absorbs only the kernel's own timing, not a missing mechanism.
    await wait_for(lambda: not parent_alive(pids[0]), timeout_s=5.0)
    assert not hub.connected, "a reaped start still shows a server"
    assert hub._starting == set(), "the flight ended but its ledger entry did not"
    await hub.shutdown()


async def test_a_connected_server_that_stops_answering_is_reported_dropped(
    monkeypatch: pytest.MonkeyPatch,
):
    """A child killed outside this build must not stay green on the panel forever.

    The park used to wait on nothing but ``stop``, and nothing sets ``stop`` for a child the OS
    reaped: the status, ``surface()``, and ``browser/stop.py``'s decision about a cancelled
    turn's browser all kept reading a dead pipe as a live server. The park now asks each
    connected session for a base-protocol ping; a refused pong closes the server and rewrites
    every ledger the product reads.
    """
    scopes = _TaskScopedScopes()
    hub = _scoped_hub(scopes, monkeypatch, keepalive_s=0.02)
    assert await hub.start() == ()
    assert hub.connected == ("playwright", "windows-mcp")

    session = next(s for s in scopes.sessions if s.name == "playwright")
    session.fail_ping = ConnectionError("the child died")

    # A bounded poll, not a deadline while-loop: the keepalive runs every 0.02 s, so 250 turns of
    # 0.02 s is the same ~5 s budget the loop had, and it ends on its own if the probe never fires.
    for _ in range(250):
        if "playwright" not in hub.connected:
            break
        await asyncio.sleep(0.02)
    assert "playwright" not in hub.connected, "the ping probe never noticed the death"

    status = next(s for s in hub.statuses() if s.name == "playwright")
    assert not status.connected and "stopped answering" in (status.problem or ""), status
    assert "playwright" not in hub._transports, "the dead transport is still in the ledger"
    assert "playwright" not in hub._sessions, "the closed session is still callable"
    assert [s.name for s in hub.statuses() if s.connected] == ["windows-mcp"], (
        "the other server is untouched by this one's death"
    )
    assert scopes.violations == [], "closing the dropped server broke its own scopes"

    await hub.shutdown()
    assert scopes.violations == []
    assert not hub.connected


async def test_a_transport_cancelled_after_connecting_stops_being_reported_connected(
    monkeypatch: pytest.MonkeyPatch,
):
    """The other half of the same honesty: a transport that dies under its own cancel scope.

    The branch that answers a cancellation this build did not ask for had a case it never
    finished: when the cancellation arrived after the handshake, the scopes were exited and the
    task returned, but every dict still described a live server — ``connected=True``, a closed
    session in ``_sessions``, a finished task in ``_transports``. Every later answer was a lie
    with a green row in front of it.
    """
    scopes = _TaskScopedScopes()
    hub = _scoped_hub(scopes, monkeypatch)
    assert await hub.start() == ()

    transport = hub._transports["playwright"]
    transport.task.cancel()
    with contextlib.suppress(asyncio.CancelledError):
        await transport.task

    status = next(s for s in hub.statuses() if s.name == "playwright")
    assert not status.connected and "dropped" in (status.problem or ""), status
    assert "playwright" not in hub._transports
    assert "playwright" not in hub._sessions
    assert [s.name for s in hub.statuses() if s.connected] == ["windows-mcp"]

    await hub.shutdown()
    assert scopes.violations == []


async def test_a_server_cancelled_mid_handshake_is_closed_and_not_orphaned(
    monkeypatch: pytest.MonkeyPatch,
):
    """Whoever asked for a server can give up before it answers, and the child goes with them.

    ``lifecycle.shutdown()`` cancels the owner task when a close does not answer. A server still
    shaking hands when that happened had no handler for the cancellation: the transport task
    finished connecting, parked, and held a subprocess whose name never reached ``_transports``, so
    no later close or shutdown could find it. Exiting the two scopes is the observable fact here —
    exiting them *is* the SDK's cleanup, and the cleanup is the only code holding the subprocess
    handle (ADR-064).
    """
    entered = asyncio.Event()
    handshake = asyncio.Event()
    exited: list[str] = []

    class _RecordingScopes(_TaskScopedScopes):
        def exit(self, name: str) -> None:
            exited.append(name)
            super().exit(name)

    class _SlowSession(_ScopedSession):
        async def __aenter__(self) -> Any:
            session = await super().__aenter__()
            entered.set()
            return session

        async def initialize(self) -> Any:
            await handshake.wait()
            return await super().initialize()

    scopes = _RecordingScopes()
    monkeypatch.setattr(
        "maximus.mcp.client.stdio_client",
        lambda params, *, errlog=None: _ScopedTransport(str(params.args[0]), scopes),
    )
    monkeypatch.setattr(
        "maximus.mcp.client.ClientSession", lambda read, write: _SlowSession(str(read), scopes)
    )

    spec = ServerSpec(name="playwright", command=sys.executable, args=("playwright",))
    hub = McpHub([spec])
    task = asyncio.create_task(hub.start_server(spec))
    await wait_for(lambda: entered.is_set())
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert sorted(exited) == ["playwright:session", "playwright:transport"], (
        f"the handshake was abandoned with these scopes still open: {exited}"
    )
    assert scopes.violations == []
    assert not hub.connected
    assert hub._transports == {}, "nothing was left behind for a later close to miss"


async def test_a_server_that_goes_quiet_after_the_handshake_does_not_hang_the_boot(
    monkeypatch: pytest.MonkeyPatch,
):
    """A server that answers the handshake and then says nothing is not a booted server.

    The SDK gives ``list_tools()`` no clock of its own — both of ``ClientSession``'s timeout knobs
    default to ``None`` in the installed mcp 1.30.0 — so the ask used to sit open until the child
    chose to answer it. ``start()`` waits on that ask, so the sidecar never finished booting, and
    every later connection change is queued behind the same owner task: a panel switch and a stop
    hung behind it too. The listing is now bounded by the handshake's own clock, and what the person
    gets is a problem line and a server that is not connected. The outer ``wait_for`` below is the
    test's own deadline: with no clock on the listing this hangs to it instead of failing fast.
    """
    exited: list[str] = []

    class _RecordingScopes(_TaskScopedScopes):
        def exit(self, name: str) -> None:
            exited.append(name)
            super().exit(name)

    class _QuietSession(_ScopedSession):
        async def list_tools(self) -> Any:
            # Answers nothing, forever: the shape of a server that negotiates and then blocks on a
            # tool discovery of its own that never returns.
            await asyncio.Event().wait()

    scopes = _RecordingScopes()
    monkeypatch.setattr(
        "maximus.mcp.client.stdio_client",
        lambda params, *, errlog=None: _ScopedTransport(str(params.args[0]), scopes),
    )
    monkeypatch.setattr(
        "maximus.mcp.client.ClientSession", lambda read, write: _QuietSession(str(read), scopes)
    )

    spec = ServerSpec(name="playwright", command=sys.executable, args=("playwright",))
    hub = McpHub([spec], connect_timeout_s=1.0)
    try:
        problem = await asyncio.wait_for(hub.start_server(spec), timeout=10.0)
    except TimeoutError:  # pragma: no cover - the failure this test exists to catch
        pytest.fail("the listing was never bounded: start_server is still waiting on the child")

    assert problem, "a server that never listed its tools has to be reported, not awaited"
    assert "playwright" in problem and "the server was not started" in problem, problem
    assert "answered the handshake" in problem and "list its tools" in problem, (
        "the clock that expired was the listing's, and a sentence about a handshake this server "
        "did answer sends the person to the process launch instead of to the server's own startup"
    )
    assert not hub.connected
    assert hub._transports == {}, "the child that never answered was not left behind"
    assert sorted(exited) == ["playwright:session", "playwright:transport"], (
        "the scopes the child was started in were exited, which is the SDK's only cleanup"
    )
    assert scopes.violations == []
    await hub.shutdown()


async def test_the_hub_refuses_a_floating_version_it_was_handed_directly():
    """The panel can hand a command line to the hub without discovery ever looking at it.

    Discovery checks the version when it resolves the startup list, from the file as it was at
    startup. A definition edited by hand afterwards, or added from the panel in the same session,
    reaches ``start_server`` with no such check — and ADR-022's rule is about *starting* a floating
    version, because starting is the moment the tool list the permission table is written against
    can change underneath it.
    """
    hub = McpHub([])
    spec = ServerSpec(name="pkg", command="npx", args=("@scope/pkg@1.2.x",))

    problem = await hub.start_server(spec)
    assert "floats on the version '1.2.x'" in problem, problem
    assert "this app's own server definition" in problem, "the remedy for an entry this build owns"
    assert hub._transports == {}, "nothing was spawned to be refused afterwards"

    statuses = [status for status in hub.statuses() if status.name == "pkg"]
    assert len(statuses) == 1
    assert statuses[0].connected is False and statuses[0].problem == problem, (
        "the panel reads the status, not the return value"
    )


# ------------------------------------------- a real server over a real socket (ADR-133)


def _free_port() -> int:
    """A loopback port the operating system picks, so the test never collides with a fixed one."""
    with contextlib.closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def _serve_streamable_mcp(port: int, seen: list[str]) -> None:
    """The SDK's own server, on loopback, in a thread with an event loop of its own.

    ``FastMCP`` is what third-party MCP servers are written with, so the two halves here are the
    SDK's real streamable-http client and its real streamable-http server. A fake transport would
    prove that ``_run_transport`` calls the right function; this proves the connection works, the
    handshake completes, the listing arrives and the request headers get there.
    """
    import uvicorn
    from mcp.server.fastmcp import FastMCP

    server = FastMCP("probe", host="127.0.0.1", port=port)

    @server.tool()
    def probe_tool(text: str) -> str:
        """Echo one string back."""
        return text

    inner = server.streamable_http_app()

    async def record(scope: Any, receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            for name, value in scope.get("headers") or ():
                if name == b"x-probe-key":
                    seen.append(value.decode())
        await inner(scope, receive, send)

    config = uvicorn.Config(
        record, host="127.0.0.1", port=port, log_level="critical", lifespan="on"
    )
    uvicorn.Server(config).run()


def _wait_for_port(port: int, timeout_s: float = 20.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            with contextlib.closing(socket.socket(socket.AF_INET, socket.SOCK_STREAM)) as probe:
                probe.settimeout(0.5)
                probe.connect(("127.0.0.1", port))
            return True
        except OSError:
            time.sleep(0.1)
    return False


async def test_the_hub_connects_to_a_real_server_over_streamable_http():
    """The transport, measured end to end on loopback.

    Nothing external is contacted and no inference slot is used: the server is a process-internal
    ASGI app bound to ``127.0.0.1`` on a port the operating system chose. What is *not* faked is the
    transport — the SDK's client talking to the SDK's server, over HTTP, with the hub's own session,
    handshake, bounded listing and close running exactly as they do for a stdio child.
    """
    port = _free_port()
    seen: list[str] = []
    thread = threading.Thread(
        target=_serve_streamable_mcp, args=(port, seen), daemon=True, name="probe-streamable-mcp"
    )
    thread.start()
    if not _wait_for_port(port):
        pytest.fail(f"the loopback probe server never listened on port {port}")

    hub = McpHub([], connect_timeout_s=15.0)
    spec = ServerSpec(
        name="probe",
        command="",
        transport="streamable-http",
        url=f"http://127.0.0.1:{port}/mcp",
        headers={"X-Probe-Key": "s3cret"},
    )

    problem = await hub.start_server(spec)

    assert problem == "", problem
    status = next(row for row in hub.statuses() if row.name == "probe")
    assert status.connected, status.problem
    assert status.tools == 1
    assert [tool.name for tool in hub._advertised["probe"]] == ["probe_tool"]
    assert hub._pipes == {}, "an endpoint has no child, so it has no stderr pipe"
    assert seen and seen[0] == "s3cret", "the header reached the server that asked for it"
    assert "s3cret" not in json.dumps(spec.describe()), (
        "the row carries the header's name and never its value"
    )

    await hub.shutdown()
    assert not hub.connected, "the session and the httpx client were closed, not left on a token"


async def test_an_endpoint_that_is_not_there_is_a_problem_line_and_not_a_hang():
    """A refused connection comes back as a sentence, on the same door that refuses a bad command.

    The port is one the operating system handed out and then gave back, so nothing is listening —
    the ordinary state of a row whose service is not running.
    """
    port = _free_port()
    hub = McpHub([], connect_timeout_s=10.0)
    spec = ServerSpec(
        name="absent", command="", transport="streamable-http", url=f"http://127.0.0.1:{port}/mcp"
    )

    problem = await hub.start_server(spec)

    assert problem.startswith("absent:"), problem
    assert "the endpoint was not connected" in problem, (
        "no process was started, so a sentence about a server that was not started is a sentence "
        "about a thing that never happened"
    )
    assert not hub.connected
    assert hub._transports == {}


async def test_the_hub_refuses_a_cleartext_endpoint_before_dialing_it():
    """The url rule is checked at the hub's door as well as the store's.

    ``example.invalid`` is reserved by RFC 2606 and nothing is listening there, so a test that
    reached the network would fail for the wrong reason. It does not: the refusal is returned before
    a request is made — which is the point of checking it here rather than letting httpx answer.
    """
    hub = McpHub([], connect_timeout_s=5.0)
    spec = ServerSpec(
        name="cleartext", command="", transport="streamable-http", url="http://example.invalid/mcp"
    )

    problem = await hub.start_server(spec)

    assert "unencrypted" in problem, problem
    assert not hub.connected
    assert hub._transports == {}


async def test_a_remote_row_is_not_asked_for_a_version_it_cannot_have():
    """ADR-022's pin rule and the bundle check are both about programs on this machine.

    A remote row has no command, so running either check on it would report a missing command or a
    floating package for a definition that has neither — and the honest answer about a remote server
    is that there is nothing here to pin (ADR-133), which is why classification, not a pin, is what
    stands between it and the model.
    """
    hub = McpHub([], connect_timeout_s=5.0)
    spec = ServerSpec(
        name="remote", command="", transport="streamable-http", url="https://example.invalid/mcp"
    )

    problem = await hub.start_server(spec)

    assert "floats" not in problem and "was not found on this machine" not in problem, problem
    assert not hub.connected


# ------------------------------------------------------------------- the owner task


class _CountingStack:
    """The two methods ``McpOwner`` calls on a stack, and nothing else.

    ``hang_first_close`` stands for the transport that does not answer its close handshake — the
    shape the loop's teardown interrupts, and the reason the owner can be cancelled mid-shutdown.
    """

    def __init__(self, *, hang_first_close: bool = False) -> None:
        self.closes = 0
        self._hang = hang_first_close

    async def start(self) -> tuple[str, ...]:
        return ()

    async def shutdown(self) -> None:
        self.closes += 1
        if self._hang and self.closes == 1:
            await asyncio.Event().wait()


async def test_the_owner_task_answers_a_shutdown_it_was_asked_for():
    stack = _CountingStack()
    owner = McpOwner(stack)  # type: ignore[arg-type]
    await owner.start()

    await owner.shutdown()

    assert stack.closes == 1
    assert owner.running is False


async def test_a_shutdown_does_not_wait_for_a_task_that_has_already_stopped():
    """Thirty seconds of a listening port, for an answer that could never arrive.

    Measured on this machine on 2026-10-20 with two tool servers open: the sessions were closed
    0.25 s after the parent-death guard asked for a shutdown, the owner task had already been
    cancelled by the loop coming down, and the process still sat in ``shutdown()`` for the whole
    grace period waiting on a future only that task could have resolved. The reach into ``_task``
    is deliberate — the event being pinned is the loop cancelling a task, and no public call can
    cause it.
    """
    stack = _CountingStack(hang_first_close=True)
    owner = McpOwner(stack)  # type: ignore[arg-type]
    await owner.start()

    asked = asyncio.create_task(owner.shutdown())
    await asyncio.sleep(0.05)
    task = owner._task
    assert task is not None
    task.cancel()

    try:
        await asyncio.wait_for(asked, timeout=2.0)
    except TimeoutError:  # pragma: no cover - the failure being pinned
        msg = "shutdown() waited out its grace period for a task that had already stopped"
        raise AssertionError(msg) from None
    assert stack.closes == 2, "the cancelled owner still closed what it could"
    assert owner.running is False


class _LeakingStack:
    """A stack whose one request leaks a ``CancelledError`` out of the SDK's own teardown.

    That is what restarting a server did under the shared-task shape: the anyio scope teardown
    raised ``CancelledError``, which is a ``BaseException``, so the owner's ordinary failure
    handler never saw it.
    """

    def __init__(self) -> None:
        self.restarts = 0

    async def start(self) -> tuple[str, ...]:
        return ()

    async def shutdown(self) -> None:
        return None

    async def restart_server(self, spec: ServerSpec) -> str:
        self.restarts += 1
        raise asyncio.CancelledError


async def test_a_request_that_leaks_a_cancellation_does_not_kill_the_owner():
    """One server's broken teardown must not cost the person every other server.

    Measured on this machine on 2026-10-20: a restart whose anyio teardown raised took the owner
    task down with it, the command that leaked never got an answer at all, and every MCP command
    after it — the tool-server panel's switch included — raised "the tool-server owner task is
    not running" for the rest of the session. The owner has to tell this request from a real
    cancellation of itself, and answer it.
    """
    stack = _LeakingStack()
    owner = McpOwner(stack)  # type: ignore[arg-type]
    await owner.start()
    spec = ServerSpec(name="playwright", command="node", args=("cli.js",))

    answer = await asyncio.wait_for(owner.restart(spec), timeout=2.0)

    assert "interrupted" in answer, "the caller gets a sentence, not a hang"
    assert owner.running is True, "the owner survived a request that leaked a cancellation"

    answer_again = await asyncio.wait_for(owner.restart(spec), timeout=2.0)
    assert "interrupted" in answer_again, "and the next request is answered too"
    assert stack.restarts == 2

    await owner.shutdown()
    assert owner.running is False


class _FailingStartStack:
    """A stack that cannot start at all — the shape of a command line the person broke by hand."""

    def __init__(self) -> None:
        self.closes = 0

    async def start(self) -> tuple[str, ...]:
        raise RuntimeError("the tool server could not be started: " + "x" * 120)

    async def shutdown(self) -> None:
        self.closes += 1


async def test_a_start_that_fails_answers_with_one_sentence_not_a_tuple_of_letters():
    """``start()`` returns startup problems, and both failure paths answer with a *sentence*.

    ``tuple(sentence)`` is a tuple of single characters, and the caller logs one problem per entry:
    a broken start printed a hundred and fifty one-letter "problems", and the one sentence that
    would have explained them was scattered across them one character at a time.
    """
    stack = _FailingStartStack()
    owner = McpOwner(stack)  # type: ignore[arg-type]

    problems = await owner.start()

    assert len(problems) == 1, [problem[:12] for problem in problems]
    assert "could not be started" in problems[0]
    await owner.shutdown()
    assert stack.closes == 1
