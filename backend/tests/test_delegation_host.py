"""The spawn side of delegation: which command line, in which directory, with which environment,
inside which kernel guard.

ADR-028's properties 3, 4 and 8 are all about the process, not about the tool call:

* the working directory is resolved at startup and handed to the spawn, and is not read from any
  configuration file a third party owns;
* no credential this process holds travels to the worker;
* the worker is inside a kill-on-close job object, and a worker that *cannot* be put in one does not
  start.

The last one is tested against a real process and a real job object, because the claim is about what
the kernel does. What a mock would prove is that the loop calls the mock.

The end-to-end version — a real stdio worker, a real hub session, a killed shell — is
``scripts/delegation-probe.py``; nothing in this file starts an MCP server.
"""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from pathlib import Path

import pytest

from maximus import process_guard
from maximus.__main__ import _repoint_worker
from maximus.config import DelegationConfig
from maximus.delegation import DelegationService
from maximus.mcp.client import GuardUnavailable, McpHub, child_environment
from maximus.mcp.discovery import DiscoveryReport, ServerSpec
from maximus.mcp.own import OwnServer
from maximus.process_guard import child_pids, parent_alive

WORKER = "worker"


def armed_service(tmp_path: Path) -> DelegationService:
    service = DelegationService(
        DelegationConfig(enabled=True, entry=WORKER, working_directory=str(tmp_path)),
        engine_endpoint="http://127.0.0.1:8080",
        engine_name="strata",
    )
    assert service.prepare(
        [OwnServer(name=WORKER, command="node", args=("C:\\tools\\worker\\index.js",))]
    ).spec is not None
    return service


def wait_until(condition, timeout_s: float = 10.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


def spawn_lone_process() -> subprocess.Popen[bytes]:
    """A long-running process with no children of its own.

    ``ping.exe`` rather than this project's venv ``python.exe``, which is a trampoline that starts
    the real interpreter as a child — a guard test written against the trampoline would be a claim
    about the wrong process.
    """
    return subprocess.Popen(
        ["ping.exe", "-n", "120", "127.0.0.1"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


# ----------------------------------------------------------------- the row the hub is told to start


def test_the_worker_row_is_replaced_by_the_one_delegation_resolved(tmp_path: Path) -> None:
    """Same name, same pinned command line, plus the directory and the guard.

    Discovery already resolved this row like any other server. Starting *that* spec would give the
    worker no working directory of ours, no kernel guard and no code-execution default, so the spawn
    is what gets swapped — and everything downstream stays the machinery that runs for every other
    server.
    """
    ordinary = ServerSpec(name=WORKER, command="node", args=("C:\\tools\\worker\\index.js",))
    other = ServerSpec(name="playwright", command="npx", args=("@playwright/mcp@0.0.83",))
    report = DiscoveryReport(servers=(ordinary, other), skipped=())

    swapped = _repoint_worker(report, armed_service(tmp_path))
    by_name = swapped.by_name()

    worker = by_name[WORKER]
    assert worker.cwd == str(tmp_path.resolve())
    assert worker.kernel_guard is True
    assert worker.command == "node" and worker.args == ("C:\\tools\\worker\\index.js",), (
        "the pin is untouched: delegation does not rewrite a command line"
    )
    assert by_name["playwright"] == other, "one row swapped, the rest of the list left alone"
    assert len(swapped.servers) == 2


def test_a_refused_delegation_leaves_the_discovered_row_alone(tmp_path: Path) -> None:
    """No plan, no swap. A row that resolved normally still runs normally, as an ordinary server."""
    ordinary = ServerSpec(name=WORKER, command="node")
    refused = DelegationService(
        DelegationConfig(enabled=True, entry=WORKER, working_directory=str(tmp_path / "gone"))
    )
    refused.prepare([OwnServer(name=WORKER, command="node")])
    report = DiscoveryReport(servers=(ordinary,))
    assert _repoint_worker(report, refused).servers == (ordinary,)


def test_no_service_means_no_swap() -> None:
    ordinary = ServerSpec(name=WORKER, command="node")
    report = DiscoveryReport(servers=(ordinary,), skipped=(ServerSpec(name="old", command="x"),))
    kept = _repoint_worker(report, None)
    assert kept == report


def test_a_swapped_row_is_removed_from_the_skipped_list_too(tmp_path: Path) -> None:
    """A name cannot be both started and reported as refused to start.

    ``skipped`` is what the panel paints as "this build will not start it"; leaving the ordinary
    spec there beside the guarded one would show the same server as running and refused.
    """
    off = ServerSpec(name=WORKER, command="node")
    service = armed_service(tmp_path)
    report = DiscoveryReport(servers=(), skipped=(off,))
    swapped = _repoint_worker(report, service)
    assert swapped.skipped == ()
    assert [spec.name for spec in swapped.servers] == [WORKER]


# ------------------------------------------------------------------- what the child is given


def test_the_worker_gets_its_declared_environment_and_none_of_this_process_s(
    monkeypatch, tmp_path: Path
) -> None:
    """Property 4, at the one place an environment is ever assembled for a child.

    The base is the SDK's curated thirteen names, not ``os.environ``: a worker is third-party code,
    and inheriting this process's environment would hand it the model credential, the session token
    and the path to the store.
    """
    for name, value in (
        ("MAXIMUS_TOKEN", "a-token-nobody-should-see"),
        ("MAXIMUS_DATA_DIR", str(tmp_path)),
        ("OPENAI_API_KEY", "sk-the-assistants-own"),
        ("ANTHROPIC_API_KEY", "sk-also-the-assistants"),
    ):
        monkeypatch.setenv(name, value)

    spec = armed_service(tmp_path).plan.spec
    assert spec is not None
    env = child_environment(spec)
    for name in ("MAXIMUS_TOKEN", "MAXIMUS_DATA_DIR", "OPENAI_API_KEY", "ANTHROPIC_API_KEY"):
        assert name not in env, f"{name} travelled to a program that was never given it"
    assert env.get("PATH"), "the child still needs a working system environment"

    declared = ServerSpec(name=WORKER, command="node", env={"WORKER_MODE": "headless"})
    assert child_environment(declared)["WORKER_MODE"] == "headless"


def test_the_spawn_is_handed_the_directory_rather_than_checking_a_command_string() -> None:
    """Property 3's enforcement point, read where it happens.

    The directory is an argument to the spawn. A prefix comparison on a command line would be a
    suggestion, and ADR-028 says so; this test exists so the argument cannot quietly become one.
    """
    source = (Path(__file__).resolve().parents[1] / "maximus" / "mcp" / "client.py").read_text(
        encoding="utf-8"
    )
    assert "cwd=spec.cwd or None" in source, (
        "the resolved directory must reach StdioServerParameters, not a string check"
    )
    assert "kernel_guard" in source, "the hub no longer asks for the guard at all"


# ------------------------------------------------------------------- the kernel guard


def test_a_guarded_worker_is_inside_the_job_and_the_hub_gives_the_hold_up_at_shutdown(
    tmp_path: Path,
) -> None:
    """The mechanism, and the lifecycle that ends it.

    A real process is put in a real job object by the same call the transport task makes, and then
    ``McpHub.shutdown()`` — the polite close every server already gets — is what gives the hold up.
    Nothing here kills the process; the kernel does.
    """
    hub = McpHub([])
    spec = ServerSpec(name=WORKER, command="ping.exe", kernel_guard=True)
    before = child_pids(os.getpid())

    victim = spawn_lone_process()
    try:
        added = hub._protect_child(spec, before)
        assert victim.pid in added, (
            f"the guard reported {added}, which is not the process this test started "
            f"({victim.pid}) — it protected something else and this one was never held"
        )
        assert victim.pid in child_pids(os.getpid()), "the child was not started"

        asyncio.run(hub.shutdown())

        assert wait_until(lambda: not parent_alive(victim.pid)), (
            "the worker outlived the hub that was its only guard"
        )
    finally:
        if victim.poll() is None:
            victim.kill()
            victim.wait(timeout=5)


def test_a_worker_that_cannot_be_guarded_does_not_start(
    monkeypatch, tmp_path: Path
) -> None:
    """The refusal, which is the part that makes the guard a control rather than a comment.

    ``create_kill_on_close_job`` answers ``None`` where the platform has no job objects. Starting
    the worker anyway would ship ADR-028's eighth property as a sentence in a document, so the hub
    raises and that sentence goes to the panel as a problem line.
    """
    # Patched where the hub looks it up, not where it is defined: ``mcp/client.py`` imports the
    # name, so an attribute on ``process_guard`` would be a different object entirely.
    monkeypatch.setattr("maximus.mcp.client.create_kill_on_close_job", lambda name="": None)
    hub = McpHub([])
    with pytest.raises(GuardUnavailable) as raised:
        hub._protect_child(ServerSpec(name=WORKER, command="node", kernel_guard=True), frozenset())
    message = str(raised.value)
    assert WORKER in message
    assert "was not started" in message


def test_a_guarded_spawn_that_cannot_be_found_is_refused(tmp_path: Path) -> None:
    """The other half of the same rule.

    The SDK keeps the process object inside its own context manager, so the pid is found from the
    process list. If nothing new is there, this build does not know what it would be protecting —
    and "we started a worker and hope the guard found it" is the failure this file exists to refuse.
    """
    hub = McpHub([])
    before = child_pids(os.getpid())
    with pytest.raises(GuardUnavailable) as raised:
        hub._protect_child(ServerSpec(name=WORKER, command="node", kernel_guard=True), before)
    assert "could not be found to protect it" in str(raised.value)
    assert hub._job is None, (
        "the refusal left the handle it had just taken open: a job with no member behind it is a "
        "handle that outlives the refusal, and in the suite it outlived the next test's worker too"
    )


def test_a_guarded_spawn_is_identified_by_name_and_not_just_by_being_new() -> None:
    """The other way the pid-diff could lie: protecting *something*.

    The before/after snapshots turn "a child of mine" into "*this* child" only while nothing
    else in this process starts a process inside the window — and this process does start
    processes from other threads: the shell service runs a ``powershell.exe`` parse check, a
    skills fetch runs ``git``. An unrelated new child used to satisfy the check: the log
    promised the worker was inside the job, the innocent child landed in a job this hub closes,
    and the worker ran unguarded with nobody saying so. A candidate now has to carry the
    command's name, and the refusal is what an unmatched window gets.
    """
    hub = McpHub([])
    spec = ServerSpec(name=WORKER, command="no-such-worker-exists.exe", kernel_guard=True)
    before = child_pids(os.getpid())

    decoy = spawn_lone_process()
    try:
        with pytest.raises(GuardUnavailable) as raised:
            hub._protect_child(spec, before)
        assert "could not be found to protect it" in str(raised.value)
        assert hub._job is None, (
            "the refusal closed its fresh job instead of keeping the process it cannot name"
        )
        assert decoy.poll() is None, "the decoy landed inside a job that this hub then closed"
    finally:
        if decoy.poll() is None:
            decoy.kill()
            decoy.wait(timeout=5)


def test_an_unguarded_server_never_creates_a_job() -> None:
    """The guard is asked for by the worker's spec and by nothing else.

    Putting every server inside a kill-on-close job would change the shutdown behaviour of servers
    these tests are not about; the flag travels on the spec, and the transport only reads it there.
    """
    hub = McpHub([ServerSpec(name="playwright", command="npx")])
    assert hub._job is None
    assert hub.is_connected("playwright") is False
    assert hub.is_connected("") is False


# ------------------------------------------------------------------- the worker's own clock


def test_the_worker_s_call_budget_is_read_per_server() -> None:
    """``[mcp].call_timeout_s`` keeps meaning what it meant for every other row.

    The worker's limit is ``[delegation].timeout_s``, and it is applied to that one server. A shared
    number would either give a browser a five-minute call or cut a delegation off at a browser's
    timeout, which is the inheritance ADR-028's second property refuses.
    """
    source = (Path(__file__).resolve().parents[1] / "maximus" / "mcp" / "client.py").read_text(
        encoding="utf-8"
    )
    assert "self._call_timeout_overrides.get(server, self._call_timeout_s)" in source, (
        "the per-server override is what the call reads"
    )
    hub = McpHub([], call_timeout_s=60.0, call_timeout_overrides={WORKER: 300.0})
    assert hub._call_timeout_overrides == {WORKER: 300.0}
    assert hub._call_timeout_s == 60.0


def test_the_entry_point_wires_the_service_into_discovery_and_the_runner() -> None:
    """The three places the service has to be handed over, or the layer is dead code.

    Read from the entry point rather than restated as constants: what breaks in practice is a
    refactor that builds the service and forgets to pass it to one of the three.
    """
    source = (Path(__file__).resolve().parents[1] / "maximus" / "__main__.py").read_text(
        encoding="utf-8"
    )
    assert "DelegationService(" in source
    assert "_repoint_worker(report, delegation)" in source
    assert "worker_servers=(worker,)" in source
    assert "call_timeout_overrides=({worker: config.delegation.timeout_s}" in source
    assert "delegation=delegation" in source
    assert '"delegation"' in source, "the capability is advertised only when the section is on"


@pytest.mark.skipif(sys.platform != "win32", reason="ping.exe is a Windows fixture")
def test_a_worker_already_in_someone_else_s_job_is_still_protected_by_ours() -> None:
    """Measured, not assumed, because the assumption was wrong when it was first written.

    A worker may arrive already inside a job object — a CI runner's, a debugger's. The earlier
    reading of the Windows docs was that the kernel refuses a second assignment; run against a real
    process on Windows 11 (10.0.26200), the assignment is **accepted**, ``IsProcessInJob`` then
    reports the process inside both, and closing either one ends it. So the guard still holds on a
    machine that was already guarding the process, which is the answer that matters — and this test
    is where that measurement lives, because a docstring cannot be re-run.
    """
    first = process_guard.create_kill_on_close_job("maximus-test-holder-first")
    ours = process_guard.create_kill_on_close_job("maximus-test-holder-ours")
    assert first is not None and ours is not None
    victim = spawn_lone_process()
    try:
        assert first.add(victim.pid) is True, "the pre-existing guard did not take the process"
        assert ours.add(victim.pid) is True, (
            "the kernel refused a second job object — the guard's answer needs revisiting"
        )
        ours.close()
        assert wait_until(lambda: not parent_alive(victim.pid)), (
            "our job closed and the process carried on: we were never really holding it"
        )
    finally:
        first.close()
        if victim.poll() is None:
            victim.kill()
            victim.wait(timeout=5)
