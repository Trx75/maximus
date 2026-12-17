"""The sidecar noticing that the process which started it has gone away.

The failure this guards against was measured, not imagined: killing the Tauri shell left
two backends listening, each with a loopback port and a live token. These tests use real
processes where the platform allows it, because "did the OS tell us the pid died" is the
whole question — a mock would only prove that the loop calls the mock.

The POSIX branch of `parent_alive` cannot be exercised on this machine; the loop around it
is, through the injected `alive` callable, and the gap is stated rather than glossed.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from collections.abc import Iterator
from pathlib import Path

import pytest

from maximus.process_guard import (
    child_matches_command,
    child_pids,
    child_processes,
    create_kill_on_close_job,
    parent_alive,
    watch_parent,
)

POLL = 0.05


def wait_until(condition, timeout_s: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return False


def spawn_sleeper() -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(120)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


@pytest.fixture
def reaper() -> Iterator[list[subprocess.Popen[bytes]]]:
    """Kill anything this module spawned, whatever the test does to it."""
    spawned: list[subprocess.Popen[bytes]] = []
    yield spawned
    for child in spawned:
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)


def test_the_guard_notices_a_real_process_disappear(reaper: list[subprocess.Popen[bytes]]) -> None:
    victim = spawn_sleeper()
    reaper.append(victim)
    assert parent_alive(victim.pid), "the victim was not alive to be watched"

    fired: list[bool] = []
    assert watch_parent(victim.pid, lambda: fired.append(True), poll_interval_s=POLL)

    victim.kill()
    victim.wait(timeout=5)
    assert wait_until(lambda: bool(fired)), "the guard never noticed the pid it was watching"
    assert fired == [True], "the callback must run exactly once"


def test_a_parent_that_is_already_gone_fires_at_once(reaper: list[subprocess.Popen[bytes]]) -> None:
    victim = spawn_sleeper()
    reaper.append(victim)
    victim.kill()
    victim.wait(timeout=5)
    assert not parent_alive(victim.pid)

    fired: list[bool] = []
    watch_parent(victim.pid, lambda: fired.append(True), poll_interval_s=POLL)
    assert wait_until(lambda: bool(fired), timeout_s=1.0), "a dead parent should be instant"


def test_the_guard_stays_quiet_while_the_parent_lives() -> None:
    # Our own parent is the longest-lived process in the test session, so it is the
    # honest choice for "must not fire".
    parent = os.getppid()
    assert parent_alive(parent), f"pid {parent} should be alive for this test to mean anything"

    fired: list[bool] = []
    watch_parent(parent, lambda: fired.append(True), poll_interval_s=POLL)
    time.sleep(0.4)
    assert fired == [], "the guard fired about a parent that is still running"


def test_there_is_nothing_to_watch_without_a_pid() -> None:
    for absent in (None, 0, -1, os.getpid()):
        assert watch_parent(absent, lambda: None) is None, f"{absent} started a watcher"
    # Watching yourself would end the process the moment the loop ran, which is the one
    # thing this module must never do.


def test_a_pid_that_cannot_be_opened_counts_as_gone() -> None:
    # 0x7FFFFFFF is not a process anyone owns. Treating "cannot open" as alive would keep
    # a backend listening forever, which is the failure being guarded against.
    assert not parent_alive(0x7FFF_FFFF)


def test_the_callback_runs_once_even_across_many_polls() -> None:
    fired: list[bool] = []
    seen = {"ticks": 0}

    def alive(_pid: int) -> bool:
        seen["ticks"] += 1
        return seen["ticks"] < 3

    watch_parent(4242, lambda: fired.append(True), poll_interval_s=POLL, alive=alive)
    assert wait_until(lambda: len(fired) == 1)
    time.sleep(0.3)
    assert fired == [True], "the watcher kept calling after it had already fired"


def test_a_first_tick_that_finds_no_parent_is_not_treated_as_a_crash() -> None:
    # A backend launched by hand has no supervisor to lose. The shutdown still happens,
    # but it must not read like one was interrupted.
    fired: list[bool] = []
    watch_parent(4242, lambda: fired.append(True), poll_interval_s=POLL, alive=lambda _pid: False)
    assert wait_until(lambda: bool(fired))


def test_a_supervised_backend_exits_when_its_launcher_dies(tmp_path) -> None:
    """The whole chain, not the mechanism.

    A real `maximus serve` is started with the pid of a real launcher. Killing the
    launcher must end the backend by itself — that is the difference between a guard and
    a comment. The venv's `python.exe` is a redirector, so the process that actually
    serves is a grandchild; the redirector only exits once its child does, which makes
    `wait()` on the direct child a check of the whole chain.
    """
    backend_dir = Path(__file__).resolve().parents[1]
    launcher = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(300)"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    server = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "maximus",
            "serve",
            "--port",
            "0",
            "--watch-parent",
            str(launcher.pid),
        ],
        cwd=backend_dir,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        env={**os.environ, "MAXIMUS_DATA_DIR": str(tmp_path)},
    )
    try:
        # The handshake line is the proof it got far enough to be listening.
        handshake = server.stdout
        assert handshake is not None, "the supervised backend was started without a stdout pipe"
        deadline = time.monotonic() + 30
        line = ""
        while time.monotonic() < deadline:
            assert server.poll() is None, "the supervised backend exited before it reported a port"
            line = handshake.readline()
            if line.strip().startswith("{"):
                break
        assert line.strip().startswith("{"), "no handshake line from the supervised backend"

        launcher.kill()
        launcher.wait(timeout=5)
        assert server.wait(timeout=20) is not None, (
            "the backend outlived the launcher it was told to watch"
        )
    finally:
        for orphan in (launcher, server):
            if orphan.poll() is None:
                subprocess.run(
                    ["taskkill", "/PID", str(orphan.pid), "/T", "/F"],
                    check=False,
                    capture_output=True,
                )
        server.wait(timeout=10)


def test_the_watch_interval_comes_from_configuration() -> None:
    """The wiring, not just the mechanism: `serve` must be handed the pid it was given."""
    source = (Path(__file__).resolve().parents[1] / "maximus" / "__main__.py").read_text(
        encoding="utf-8"
    )
    assert "--watch-parent" in source, "the flag disappeared from the entry point"
    assert "watch_parent(" in source, "the entry point no longer starts the guard"
    assert 'setattr(server, "should_exit"' in source, (
        "the guard must ask uvicorn to stop through its own flag, not kill the process — "
        "a hard exit would skip the store close and the graceful websocket shutdown"
    )


# ---------------------------------------------------------------------------
# The kernel guard (ADR-028's third measurement: "a killed shell leaves no worker").
#
# The poll above answers "the parent I was told to watch has gone". It cannot answer the case a
# delegated worker is in: the process that spawned it is the sidecar, and the sidecar can be killed
# outright — a job object with `JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE` is ended by the kernel when the
# last handle to it closes, which needs no code to run in the process that is dying.
#
# These tests use real processes and a real job object for the same reason the ones above do: the
# claim is about what the kernel does, and a mock would only prove that the loop calls the mock.
# ---------------------------------------------------------------------------


def spawn_lone_process() -> subprocess.Popen[bytes]:
    """A long-running process with no children of its own.

    Not `spawn_sleeper`: this project's venv `python.exe` is a trampoline that starts the real
    interpreter as a *child*, so "the pid I put in the job died" would be a claim about the
    trampoline while the process that was actually sleeping carried on. `ping.exe` is one process,
    and it is the shape the guard is used on — a worker whose pid the hub can name.
    """
    return subprocess.Popen(
        ["ping.exe", "-n", "120", "127.0.0.1"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def test_a_child_inside_the_job_dies_when_the_hold_is_given_up() -> None:
    """The whole guarantee, measured on a process this test never killed.

    Nothing here calls `TerminateProcess`, `taskkill` or `Popen.kill()`. The only thing that happens
    is that this process stops holding a handle.
    """
    job = create_kill_on_close_job("maximus-test-kill-on-close")
    assert job is not None, "this machine has job objects, so the guard is not optional here"
    victim = spawn_lone_process()
    assert job.add(victim.pid) is True, "the kernel refused to take the child"
    job.close()
    assert wait_until(lambda: not parent_alive(victim.pid), timeout_s=10.0), (
        "the child outlived the handle that was its only guard"
    )
    victim.wait(timeout=5)


def test_two_job_objects_named_the_same_are_not_the_same_object() -> None:
    """A job object is asked for anonymously, and that is not a detail.

    `CreateJobObjectW` with a name creates — or **opens** — a named kernel object. Measured with the
    name in place: a second call under the same name returns a handle to the object the first call
    made, so the members are held by *both* handles and closing one ends nothing. That is the
    guarantee failing quietly, and two shapes reach it: one process holding two hubs that protect a
    server of the same name (the suite did exactly that, and the test after the refusal reported a
    worker that had outlived its guard), and one machine running two Maximus sidecars — a dev tree
    and an installed bundle — with the same row name, where neither process can end the other's
    worker. The label survives for the log line; the kernel object does not carry a name to collide
    on.
    """
    holder = create_kill_on_close_job("maximus-test-shared-name")
    ours = create_kill_on_close_job("maximus-test-shared-name")
    assert holder is not None and ours is not None
    victim = spawn_lone_process()
    try:
        assert ours.add(victim.pid) is True, "the kernel refused to take the child"
        ours.close()
        assert wait_until(lambda: not parent_alive(victim.pid), timeout_s=10.0), (
            "closing our handle left the child running: the two names were one kernel object, and "
            "the other handle was still open"
        )
        victim.wait(timeout=5)
    finally:
        holder.close()


def test_a_guarded_child_s_own_children_are_inside_the_job_too() -> None:
    """The kernel takes the members' own children, which is what makes a launcher command holdable.

    This venv's `python.exe` is a trampoline: it starts the real interpreter as a child, so the pid
    the process list offers the guard is the launcher's and the program that actually runs is one
    level down. A worker whose command is a launcher — `npx`, a `.cmd` shim, a venv stub — is
    exactly that shape, so the question is measured rather than assumed: the worker prints its own
    pid, the guard is handed only the launcher, and closing the handle has to end the reporter too.
    """
    job = create_kill_on_close_job("maximus-test-launcher")
    assert job is not None
    before = child_pids(os.getpid())
    child = subprocess.Popen(
        [sys.executable, "-c", "import os, time; print(os.getpid(), flush=True); time.sleep(120)"],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        line = child.stdout.readline() if child.stdout else ""
        reporter = int(line.strip() or "0")
        assert reporter > 0, "the child never named itself"
        added = job.add_new_children(os.getpid(), before=before)
        assert child.pid in added, "the launcher itself was not taken"
        if reporter == child.pid:
            pytest.skip("this venv's python.exe is not a launcher here: there is no second pid")
        assert parent_alive(reporter), (
            "the interpreter the launcher started was already gone, so this check would prove "
            "nothing about what the job held"
        )
        job.close()
        assert wait_until(lambda: not parent_alive(reporter), timeout_s=10.0), (
            "the guard ended the launcher and left the interpreter it started: a worker command "
            "that is a launcher would leave a live program behind"
        )
    finally:
        job.close()
        if child.poll() is None:
            child.kill()
            child.wait(timeout=5)


def test_a_child_outside_the_job_is_left_running(reaper: list[subprocess.Popen[bytes]]) -> None:
    """The control. A guard that killed everything nearby would look like a working guard.

    The job ends its *members*, which is what makes it usable for one worker among several servers.
    """
    job = create_kill_on_close_job("maximus-test-control")
    assert job is not None
    inside, outside = spawn_lone_process(), spawn_lone_process()
    reaper.append(outside)
    assert job.add(inside.pid) is True
    job.close()
    assert wait_until(lambda: not parent_alive(inside.pid), timeout_s=10.0)
    inside.wait(timeout=5)
    assert parent_alive(outside.pid), "the guard ended a process it never held"


def test_the_guard_covers_the_child_that_appeared_after_the_snapshot(
    reaper: list[subprocess.Popen[bytes]],
) -> None:
    """`add_new_children` with before/after snapshots — exactly how `mcp/client.py` calls it.

    The MCP SDK spawns the child inside its own context manager and never hands back the process
    object, so the pid has to be found from outside, and the two snapshots are what turn "a child of
    mine" into "*this* child". The child that was already there when the snapshot was taken is left
    alone, which is the half that makes the mechanism safe to call in a process that is starting
    other servers at the same moment.
    """
    earlier = spawn_lone_process()
    reaper.append(earlier)
    before = child_pids(os.getpid())
    assert earlier.pid in before, "the snapshot has to include what was already running"

    later = spawn_lone_process()
    reaper.append(later)

    job = create_kill_on_close_job("maximus-test-new-children")
    assert job is not None
    added = job.add_new_children(os.getpid(), before=before)
    assert later.pid in added, "the child that appeared after the snapshot was not protected"
    assert earlier.pid not in added, "a child that predates the snapshot is not this spawn's"
    job.close()

    assert wait_until(lambda: not parent_alive(later.pid), timeout_s=10.0)
    later.wait(timeout=5)
    assert parent_alive(earlier.pid), "the guard ended something it was told to leave"


def test_the_snapshot_names_the_real_children_of_this_process(
    reaper: list[subprocess.Popen[bytes]],
) -> None:
    """`child_pids` reads the live process list, not a table this module maintains."""
    victim = spawn_lone_process()
    reaper.append(victim)
    assert victim.pid in child_pids(os.getpid())
    assert child_pids(0) == frozenset(), "pid 0 is not anybody's parent"
    victim.kill()
    victim.wait(timeout=5)
    assert wait_until(lambda: victim.pid not in child_pids(os.getpid()), timeout_s=5.0)


def test_the_snapshot_carries_the_exe_name_that_makes_the_diff_an_identity(
    reaper: list[subprocess.Popen[bytes]],
) -> None:
    """`child_processes` names each child for free, and the guard spends that name.

    The before/after pid diff alone answers "a child appeared", not "*the* child I started" —
    and this process starts children from other threads. The snapshot entry carries the exe
    name on the same walk, and `mcp/client.py` filters the diff by it."""
    victim = spawn_lone_process()
    reaper.append(victim)
    named = child_processes(os.getpid())
    assert victim.pid in named
    assert named[victim.pid].lower() == "ping.exe"


def test_the_identity_match_names_the_launcher_only_for_the_row_that_needs_it() -> None:
    """The pure half of the guard's identity rule, pinned without a process list.

    A ``.cmd`` row is started by ``cmd.exe`` on Windows — CreateProcess runs batch files that
    way — so the launcher name is allowed *for that row and no other*: the one place the
    guard's identity can blur is the one place the platform forces it, and the blur stays
    scoped to rows whose command actually ends in ``.cmd``/``.bat``/``.ps1``.
    """
    assert child_matches_command("python.exe", "python")
    assert child_matches_command("python.exe", r"C:\bundle\python.exe")
    assert child_matches_command("node.exe", "node.exe")
    assert child_matches_command("cmd.exe", "npx.cmd"), "the batch wrapper is the direct child"
    assert child_matches_command("powershell.exe", "host.ps1")
    assert not child_matches_command("powershell.exe", "node"), "the shell service's decoy"
    assert not child_matches_command("cmd.exe", "node.exe"), "a wrapper only serves a batch row"
    assert not child_matches_command("", "node")
    assert not child_matches_command("node.exe", "")


def test_a_pid_that_is_not_there_is_never_reported_as_protected() -> None:
    """`add` answers False, and the caller turns that into a log line rather than a shrug.

    A worker already inside someone else's job object — a debugger, a CI runner — is refused by the
    kernel, and a `True` here would be the guard claiming a hold it does not have.
    """
    job = create_kill_on_close_job("maximus-test-refusals")
    assert job is not None
    assert job.add(0) is False
    assert job.add(2**31 - 1) is False


def test_giving_up_the_hold_twice_is_the_same_as_once() -> None:
    """Idempotent, because the hub closes it and the interpreter may still be unwinding.

    A second `close()` that reused a closed handle would be a `CloseHandle` on somebody else's
    number, which is the kind of bug that shows up as an unrelated failure months later.
    """
    job = create_kill_on_close_job("maximus-test-idempotent")
    assert job is not None
    assert job.held is True and job.name == "maximus-test-idempotent"
    job.close()
    job.close()
    assert job.held is False
    assert job.add(os.getpid()) is False, "a closed job takes no new members"


def test_where_there_is_no_job_object_the_guard_answers_none(monkeypatch) -> None:
    """The POSIX gap, forced, because this machine is Windows.

    The module says out loud that a platform without job objects gets `None` rather than a guard
    that quietly does nothing, and `mcp/client.py` refuses to start a worker it cannot protect.
    That branch is unreachable on this machine by construction, so it is exercised by making the
    platform check answer the way a POSIX one would — which tests the branch, not the platform.
    """
    monkeypatch.setattr(os, "name", "posix")
    assert create_kill_on_close_job("maximus-test-posix") is None
    assert child_pids(os.getpid()) == frozenset()
