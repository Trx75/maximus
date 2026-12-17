"""Regenerate the committed tool-server captures. This script is the only writer they have.

Run with:  uv run --project backend python scripts/mcp-capture.py
       or: uv run --project backend python scripts/mcp-capture.py --check

Why this file exists. ``data/mcp-probe/windows-mcp-0.8.8.json`` has been cited since 2026-10-20
as the capture the desktop permission table was written against, and ``portable-probe.mjs`` reads
it as the expected tool list for a *release*. It sits under ``data/``, which ``.gitignore`` line 48
ignores wholesale, so the file is not in the repository; nothing in the tree can regenerate it,
because the shape it has is written by no source file (``child_env_keys`` and ``tool_count`` appear
in no ``.py``, ``.mjs`` or ``.ts`` here); and the one writer this tree does have,
``maximus mcp --connect --schemas``, emits a different shape — per-tool audit rows with ``effect``,
``offered`` and ``refusal``, which is the right thing for an audit and the wrong thing for a pin.
So the release probe has been comparing a bundled server against an untracked local file that a
fresh clone does not have, and ``readFileSync`` on a missing path throws inside the ``-McpTools``
branch rather than reporting a skip.

What this changes: the captures move to ``fixtures/mcp-captures/``, which is tracked, and this
script becomes the only thing allowed to write them. It starts the servers this build assembles
through the product's own wiring — ``_own_servers``, ``_discover_tools``, ``_build_tools``,
``stack.start()`` — so a capture records what the shipping code sees, not what an ad-hoc SDK
client saw. ``--check`` re-runs it and compares against the committed bytes apart from the
timestamp, which is the difference between a fixture and a claim.

Two servers, and they are not two of the same thing. ``windows-mcp`` is
the row this build ships in ``mcp_servers.json``, and its pin is the package version written in
that row. ``playwright`` is the server this build *assembles* from what it measured on the machine
(``browser/discovery.py``): its pin is the version the installed package's own ``package.json``
declares, and its command line is a ``node`` path rather than a ``uvx`` line. It is captured here
because the browser tier of the permission table was quoted at ``data/mcp-probe/tools.txt`` — 17 lines
under the gitignored ``data/``, written by no source file — from 2026-10-14 until this file captured the
server itself on 2026-10-31. (The third server this tuple used to name, ``google-search``, left the
product on 2026-11-14 — ADR-183 — and its capture went with it; a capture of a server no row names
would be a fixture for a row that cannot exist.)

Two refusals, both of them the defect this file was written to stop:

  * a tool advertised with no ``inputSchema``, or an empty one, stops the write and names the
    tool. A capture whose schemas are null is the artefact that let a 2026-10-24 decision read
    "the pinned server sends no schema" out of a file that in fact carried twenty-one of them.
  * a command line that reaches into ``dist\\portable`` stops the run, and the path that did it is
    named. That is the invariant; ``uvx`` is only how the shipped row happens to satisfy it.
    ``shipped_defaults()`` repoints a shipped row at the interpreter a *bundle* carries, and the
    browser probe can resolve a ``bundled`` node out of the same stage — starting a server from
    either locks the stage against the next packaging run, measured on 2026-10-30 when a dev
    window's worker held ``libcrypto-3-x64.dll`` open. The shipped rows are additionally required
    to name ``uvx``, because a capture of a bundled interpreter would not be a capture of the pin.

Nothing here calls a tool, and nothing here opens a browser. ``tools/list`` is the whole of what is
asked: the desktop server's tools move this machine's mouse and keyboard, and ``@playwright/mcp``
starts its browser when a tool runs rather than when it is listed.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
# ``timezone.utc`` rather than the ``datetime.UTC`` alias on purpose: that is how this tree spells it
# (five places under ``maximus/``), and this file sits outside the directory the ruff gate runs in
# (``backend/``), so the rule that would rewrite it never reaches it here. Checked by hand on
# 2026-10-31: mypy clean, ruff's only complaint is that alias.
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from maximus.__main__ import _build_tools, _discover_tools, _own_servers
from maximus.browser.discovery import BROWSER_SERVER
from maximus.config import load_config
from maximus.mcp.client import child_environment
from maximus.mcp.discovery import ServerSpec
from maximus.mcp.own import DEFAULT_SERVERS, McpServerStore, required_version
from maximus.mcp.registry import tool_fields

ROOT = Path(__file__).resolve().parent.parent
OUT_DIR = ROOT / "fixtures" / "mcp-captures"

#: The packaging stage, which nothing in this run may start a server out of. The browser probe
#: resolves a ``bundled`` node from here when a bundle is sitting in the tree, and a worker started
#: inside the stage holds its DLLs open against the next ``package.ps1`` run.
STAGE = (ROOT / "dist" / "portable").resolve()

#: The servers this build assembles, read off its own tables rather than typed in here. The first
#: is the shipped row and the second is the browser this build measures; another shipped
#: default has to be captured before it can be classified, and this tuple is where that becomes
#: visible — ``DEFAULT_SERVERS`` and the head of this tuple are asserted equal by the test suite,
#: and so is its tail against ``browser.discovery.BROWSER_SERVER``.
CAPTURE_SERVERS = ("windows-mcp", BROWSER_SERVER)

CONFIG_TOML = """\
[mcp]
enabled = true
"""

#: Written into every capture, because one number is not one thing. The package pin and the
#: version the server reports in ``initialize`` are different numbers, and the second one moves
#: with the environment the server runs in: the same ``windows-mcp==0.8.8`` answers **4.1.1**
#: through ``uvx`` (fastmcp 4.x) and **3.4.11** inside a bundle that holds ``mcp`` at 1.30.0
#: (fastmcp 3.4.11) — the second measured in an installed bundle's own log on 2026-10-27. A
#: capture that printed only one of them would become a false statement the moment it was read
#: beside the other.
VERSION_NOTE = (
    "server_reported_version is what the server said about itself in `initialize`, which is the "
    "version of the framework it runs on, not the package pin. `pin` is the package version this "
    "build pins and the classification table is keyed to. They disagree by design: the same "
    "windows-mcp==0.8.8 reports 4.1.1 through uvx and 3.4.11 inside a bundle that holds mcp at "
    "1.30.0."
)


def _capture_dir() -> Path:
    """A data directory of this run's own, with the shipped rows switched on in it.

    The store seeds ``DEFAULT_SERVERS`` into a file that is not there yet — the same seeding a
    first launch does — and ``set_enabled`` is the product's own write path, so the rows this run
    starts servers from are the rows the product would write, not a copy of them typed here.
    """
    root = Path(tempfile.mkdtemp(prefix="maximus-mcp-capture-"))
    (root / "config.toml").write_text(CONFIG_TOML, encoding="utf-8")
    os.environ["MAXIMUS_DATA_DIR"] = str(root)
    store = McpServerStore(root / "mcp_servers.json")
    # Seeding is a separate call from constructing, and it is the same one every entry point
    # makes (`_own_servers`): the shipped rows go into a file that is not there yet, and into no
    # other. Skipping it is how the first run of this script failed with "no server named
    # 'windows-mcp'" — the store had loaded an empty file and had nothing to switch on.
    store.seed_defaults()
    # Only the shipped rows live in this file. The browser server is not a row anyone can switch:
    # it is assembled from what the machine has, and asking the store to enable it is the same
    # `McpStoreError` the first run of this script met from the other direction.
    for name in tuple(server.name for server in DEFAULT_SERVERS):
        store.set_enabled(name, True)
    return root


def _in_stage(spec: ServerSpec) -> str | None:
    """Name the first absolute path in a resolved command line that lives in the packaging stage."""
    for part in (spec.command, *spec.args):
        candidate = Path(str(part))
        if not candidate.is_absolute():
            continue
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if resolved == STAGE or STAGE in resolved.parents:
            return str(resolved)
    return None


#: Flags whose *value* is a fact about the machine that ran the capture rather than about the
#: server: which browser binary this machine has, and where this run put its output.
_MACHINE_VALUE = {"--executable-path": "<browser>", "--output-dir": "<data-dir>"}


def _command_line(spec: ServerSpec, data_dir: Path) -> list[str]:
    """The command line in a form another machine can read, and re-run.

    Written verbatim the browser server's line carries one person's home directory (the
    ``ms-playwright`` cache it resolved a browser out of) and a throwaway temp directory that
    exists for exactly one run — so the tracked file would hold a user path, and ``--check`` would
    fail on the next run over a directory name nobody chose. Anything under the repository is
    stored relative to it; the node binary outside it becomes ``<node>``; and the two flags above
    keep their flag and lose their machine-specific value to a token. What the machine *did*
    resolve is still in the capture, in ``runtime`` and ``browser``.
    """
    line: list[str] = []
    previous = ""
    for part in (spec.command, *spec.args):
        token = str(part)
        candidate = Path(token)
        if previous in _MACHINE_VALUE:
            line.append(_MACHINE_VALUE[previous])
        elif candidate.is_absolute():
            try:
                line.append(str(candidate.relative_to(ROOT)))
            except ValueError:
                under_data = False
                try:
                    candidate.relative_to(data_dir)
                    under_data = True
                except ValueError:
                    pass
                line.append("<data-dir>" if under_data else "<node>")
        else:
            line.append(token)
        previous = token
    return line


#: Written into every capture, because a token a reader has to guess at is a token that gets
#: misread. ``command`` is the shape of the line this build ran, not its bytes.
COMMAND_NOTE = (
    "command is the command line this build resolved, with the machine-specific parts replaced: "
    "paths under the repository are relative to it, `<node>` is the node binary outside it, "
    "`<browser>` is the browser binary this machine resolved (named in `browser`), and `<data-dir>` "
    "is a throwaway directory of that run alone. Nothing in this file is an absolute path."
)


async def _capture(name: str, data_dir: Path) -> dict[str, Any]:
    """One server's capture, from the handshake and ``tools/list`` the shipping code performs."""
    config = load_config()
    store, browser = _own_servers(config)
    report = _discover_tools(config, store, browser)
    stack, wiring = _build_tools(config, report, None, disabled_tools=store.disabled_tools)
    if stack is None:
        raise RuntimeError("no tool stack — discovery refused everything")

    problems = list(await stack.start())
    try:
        status = next((s for s in stack.hub.statuses() if s.name == name), None)
        if status is None or not status.connected:
            raise RuntimeError(f"{name} never connected: {status.problem if status else 'no status'}")
        spec = stack.hub.spec_for(name)
        if spec is None:
            raise RuntimeError(f"{name} connected but carries no spec")
        reached = _in_stage(spec)
        if reached:
            raise RuntimeError(
                f"{name} resolves into the packaging stage at {reached} — a server started in "
                "dist\\portable holds that stage open against the next packaging run"
            )
        if name in {server.name for server in DEFAULT_SERVERS} and spec.command != "uvx":
            raise RuntimeError(
                f"{name} resolved to {spec.command!r}, not uvx — a capture taken out of a bundled "
                "interpreter is a capture of that bundle, not of the pin the row names"
            )

        pin = required_version(name)
        if not pin and name == BROWSER_SERVER:
            # The browser row is not in mcp_servers.json, so its version is the one the installed
            # package declares — read by the product's own probe off its `package.json`, which is
            # also the version the headless CLI beside it was installed with.
            pin = (browser.runtime.version if browser.runtime else "") or ""
        if not pin:
            raise RuntimeError(f"{name} has no version this build can name, so it gets no capture")

        tools: list[dict[str, Any]] = []
        empty: list[str] = []
        for tool in stack.hub.advertised(name):
            tool_name, description, schema = tool_fields(tool)
            if not schema:
                empty.append(tool_name)
            tools.append(
                {
                    "name": tool_name,
                    "description": description,
                    "input_schema": dict(schema),
                }
            )
        if empty:
            raise RuntimeError(
                f"{name} advertised {len(empty)} tool(s) with no inputSchema: "
                + ", ".join(sorted(empty))
            )

        tools.sort(key=lambda entry: str(entry["name"]))
        # Only the browser capture gets to name a browser. The probe runs for every server — it is
        # the same `_own_servers` call underneath — but writing `chromium-1248 (playwright-cache)`
        # into the desktop capture would state a machine fact about a server that capture is not
        # about, and would make `--check` sensitive to a browser this build did not start.
        runtime_line = (
            browser.runtime.describe()
            if name == BROWSER_SERVER and browser.runtime
            else ""
        )
        browser_line = (
            f"{browser.browser.label} ({browser.browser.source})"
            if name == BROWSER_SERVER and browser.browser
            else ""
        )
        return {
            "captured_by": "scripts/mcp-capture.py",
            "captured_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "server": name,
            "pin": pin,
            "command": _command_line(spec, data_dir),
            "command_note": COMMAND_NOTE,
            "runtime": runtime_line,
            "browser": browser_line,
            "child_env_keys": sorted(child_environment(spec)),
            "protocol": status.protocol,
            "server_reported_name": name,
            "server_reported_version": status.version,
            "version_note": VERSION_NOTE,
            "capabilities": list(status.capabilities),
            "start_problems": problems,
            "wiring_problems": list(wiring),
            "tool_count": len(tools),
            "tools": tools,
        }
    finally:
        await stack.shutdown()


def _write(name: str, capture: dict[str, Any], check_only: bool) -> bool:
    """Write it, or compare against what is committed. Returns True when they agree."""
    path = OUT_DIR / f"{name}-{capture['pin']}.json"
    text = json.dumps(capture, indent=2, ensure_ascii=False) + "\n"
    if not check_only:
        OUT_DIR.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        print(f"  ok    {name}: {capture['tool_count']} tools, every one with a schema -> {path}")
        return True

    if not path.is_file():
        print(f"  FAIL  {name}: no committed capture at {path}")
        return False
    committed = json.loads(path.read_text(encoding="utf-8"))
    fresh = json.loads(text)
    # `captured_at` is the one field allowed to differ; everything else is a statement about the
    # pinned server, and a pinned server does not change its tool list between two runs.
    committed.pop("captured_at", None)
    fresh.pop("captured_at", None)
    if committed == fresh:
        print(f"  ok    {name}: {capture['tool_count']} tools match the committed capture")
        return True
    differences = [key for key in set(committed) | set(fresh) if committed.get(key) != fresh.get(key)]
    print(f"  FAIL  {name}: the committed capture disagrees on {', '.join(sorted(differences))}")
    return False


async def main(check_only: bool) -> int:
    shipped = tuple(server.name for server in DEFAULT_SERVERS)
    if shipped != CAPTURE_SERVERS[: len(shipped)] or CAPTURE_SERVERS[len(shipped) :] != (BROWSER_SERVER,):
        print(
            f"FAIL  this script captures {CAPTURE_SERVERS}, but the tree ships {shipped} and "
            f"assembles one browser server named {BROWSER_SERVER!r}",
            file=sys.stderr,
        )
        return 1

    data_dir = _capture_dir()
    failures = 0
    for name in CAPTURE_SERVERS:
        try:
            capture = await _capture(name, data_dir)
        except (RuntimeError, OSError) as exc:
            print(f"  FAIL  {name}: {exc}")
            failures += 1
            continue
        if not _write(name, capture, check_only):
            failures += 1
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main("--check" in sys.argv[1:])))
