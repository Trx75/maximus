"""The sidecar's guard against outliving the process that started it.

The Tauri shell kills its child on a normal close, and that path works. What it cannot do
is die *badly*: killing ``maximus.exe`` with ``TerminateProcess`` runs no atexit, no Drop
and no signal handler, and the backend keeps serving. *(measured 2026-10-13)* two dev runs
left two ``python.exe -m maximus serve`` processes listening, each holding an ephemeral
loopback port and a live session token.

So the child watches the parent instead of trusting it. The shell passes its own pid — not
its child's, which on Windows is the venv redirector and stays alive as long as this
process does — and this module notices when that pid stops existing.

The Windows path is a real process handle waited on with a timeout, which is what the
platform offers for "tell me when that process is gone". The POSIX path polls, because
``prctl(PR_SET_PDEATHSIG)`` is Linux-only and this repo also runs under CI images; it is
exercised by the same tests with the platform call injected, and the Windows branch is
exercised against real processes.

The second half of this module answers the same question one layer down, and answers it
differently. ``watch_parent`` is a **poll**: between two polls, up to ``poll_interval_s`` of
a dead parent goes unnoticed, and a child that spawns something of its own in that window is
not covered at all. For a delegated worker (ADR-028's third measurement — *a killed shell
leaves a worker alive*) a poll is the wrong strength, so this is the kernel version: a job
object with ``JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE``. The backend holds the only handle to the
job, and when that process stops existing — by any means, including ``TerminateProcess``,
which runs no atexit and no signal handler — the handle closes, the job closes, and the
kernel kills everything inside it. Nothing polls, and a grandchild spawned *after* a worker
is assigned inherits the membership.

The one window this cannot close is stated rather than hidden: the MCP SDK spawns the child,
so the earliest this build can assign it is just after the spawn returns. A worker that
forked something in the first few milliseconds of its own startup would be outside the job.
Every worker measured here was assigned before it had advertised a single tool.
"""

from __future__ import annotations

import asyncio
import contextlib
import ctypes
import logging
import os
import threading
import time
from collections.abc import Callable, Collection
from pathlib import PurePath
from typing import Any

log = logging.getLogger("maximus.guard")

#: Enough to open a process handle that can be waited on. Deliberately not
#: PROCESS_ALL_ACCESS: this code must be able to notice a parent, not touch it.
_PROCESS_QUERY_LIMITED_INFORMATION = 0x0000_1000
_SYNCHRONIZE = 0x0010_0000
_WAIT_TIMEOUT = 0x0000_0102


def parent_alive(pid: int) -> bool:
    """Is `pid` still a running process?

    A pid we cannot open is treated as gone: the only reason ``OpenProcess`` refuses a
    live pid in the same user session is that it has already exited or is exiting, and a
    guard that guesses "alive" would keep a backend listening forever — the exact failure
    this module exists to prevent.
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_bool, ctypes.c_uint32)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.WaitForSingleObject.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
        kernel32.WaitForSingleObject.restype = ctypes.c_uint32
        kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
        kernel32.CloseHandle.restype = ctypes.c_bool

        handle = kernel32.OpenProcess(
            _SYNCHRONIZE | _PROCESS_QUERY_LIMITED_INFORMATION, False, pid
        )
        if not handle:
            return False
        try:
            status: int = kernel32.WaitForSingleObject(handle, 0)
            return status == _WAIT_TIMEOUT
        finally:
            kernel32.CloseHandle(handle)

    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # Exists, just not ours to signal. A guard that reports "gone" here would kill a
        # healthy backend because of a permission detail.
        return True
    return True


def watch_parent(
    pid: int | None,
    on_parent_gone: Callable[[], None],
    *,
    poll_interval_s: float = 1.0,
    alive: Callable[[int], bool] = parent_alive,
) -> threading.Thread | None:
    """Call `on_parent_gone` exactly once, when `pid` stops existing.

    Returns the watcher thread, or ``None`` when there is nothing to watch (no pid, or a
    pid that is this process). The thread is a daemon: it must never be the reason a
    shutdown waits, and it must never be the reason a shutdown *does not* happen either,
    so every wait inside it is bounded by `poll_interval_s`.
    """
    if not pid or pid <= 0 or pid == os.getpid():
        return None

    def loop() -> None:
        # A parent that is already gone is the common case for a hand-launched backend,
        # and it must not produce a scary log line for a process that was never supervised.
        first = True
        while True:
            if alive(pid):
                first = False
                time.sleep(poll_interval_s)
                continue
            if not first:
                log.warning(
                    "the process that started this backend (pid %d) is gone — shutting down "
                    "so nothing is left listening",
                    pid,
                )
            on_parent_gone()
            return

    thread = threading.Thread(target=loop, name="maximus-parent-guard", daemon=True)
    thread.start()
    return thread


# ------------------------------------------------------------------------ the job object
#
# Everything below is the second guard, and it exists because the first one is a poll.

#: The one flag this needs. Everything else in the extended-limits structure stays zero, which
#: means "no memory cap, no CPU cap, no process cap" — this is a lifetime rule, not a resource
#: rule, and a worker throttled by a number nobody chose would be a defect wearing a safety hat.
_JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x0000_2000
_JOB_OBJECT_EXTENDED_LIMIT_INFORMATION = 9

#: Enough to put a process in a job and to have the kernel end it. Not PROCESS_ALL_ACCESS.
_PROCESS_SET_QUOTA = 0x0000_0100
_PROCESS_TERMINATE = 0x0000_0001

_TH32CS_SNAPPROCESS = 0x0000_0002
_MAX_PATH = 260
_INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value


class _BasicLimitInformation(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _IoCounters(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_uint64),
        ("WriteOperationCount", ctypes.c_uint64),
        ("OtherOperationCount", ctypes.c_uint64),
        ("ReadTransferCount", ctypes.c_uint64),
        ("WriteTransferCount", ctypes.c_uint64),
        ("OtherTransferCount", ctypes.c_uint64),
    ]


class _ExtendedLimitInformation(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _BasicLimitInformation),
        ("IoInfo", _IoCounters),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class _ProcessEntry32W(ctypes.Structure):
    _fields_ = [
        ("dwSize", ctypes.c_uint32),
        ("cntUsage", ctypes.c_uint32),
        ("th32ProcessID", ctypes.c_uint32),
        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
        ("th32ModuleID", ctypes.c_uint32),
        ("cntThreads", ctypes.c_uint32),
        ("th32ParentProcessID", ctypes.c_uint32),
        ("pcPriClassBase", ctypes.c_long),
        ("dwFlags", ctypes.c_uint32),
        ("szExeFile", ctypes.c_wchar * _MAX_PATH),
    ]


def _kernel32() -> Any:
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CloseHandle.argtypes = (ctypes.c_void_p,)
    kernel32.CloseHandle.restype = ctypes.c_bool
    return kernel32


def child_processes(parent_pid: int) -> dict[int, str]:
    """Every process whose recorded parent is `parent_pid`, as pid → exe file name.

    A snapshot of the process list, not a handle table: the MCP SDK spawns the worker inside
    its own context manager and never hands back the process object, so the pid has to be
    found from outside. The snapshot entry carries the exe name at no extra cost, and the
    guard needs it: "a child appeared in the last moment" and "*the* child I just started
    appeared" are different claims when other threads in this process are also starting
    processes, and the name is the only identity the snapshot offers.

    Empty on POSIX, and the caller treats that as "no guard available" rather than as "there
    are no children" — the same honest gap :class:`KillOnCloseJob` reports.
    """
    if os.name != "nt" or parent_pid <= 0:
        return {}
    kernel32 = _kernel32()
    kernel32.CreateToolhelp32Snapshot.argtypes = (ctypes.c_uint32, ctypes.c_uint32)
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    kernel32.Process32FirstW.argtypes = (ctypes.c_void_p, ctypes.POINTER(_ProcessEntry32W))
    kernel32.Process32FirstW.restype = ctypes.c_bool
    kernel32.Process32NextW.argtypes = (ctypes.c_void_p, ctypes.POINTER(_ProcessEntry32W))
    kernel32.Process32NextW.restype = ctypes.c_bool

    snapshot = kernel32.CreateToolhelp32Snapshot(_TH32CS_SNAPPROCESS, 0)
    if snapshot is None or snapshot == _INVALID_HANDLE_VALUE:
        return {}
    try:
        entry = _ProcessEntry32W()
        entry.dwSize = ctypes.sizeof(_ProcessEntry32W)
        found: dict[int, str] = {}
        ok = kernel32.Process32FirstW(snapshot, ctypes.byref(entry))
        while ok:
            if entry.th32ParentProcessID == parent_pid:
                found[int(entry.th32ProcessID)] = str(entry.szExeFile)
            ok = kernel32.Process32NextW(snapshot, ctypes.byref(entry))
        return found
    finally:
        kernel32.CloseHandle(snapshot)


def child_pids(parent_pid: int) -> frozenset[int]:
    """Every process whose recorded parent is `parent_pid`. See :func:`child_processes`."""
    return frozenset(child_processes(parent_pid))


def child_matches_command(child_name: str, command: str) -> bool:
    """Whether a snapshot exe name can be the direct child of a spawn of `command`.

    The honest bound of the pid-diff guard. Two child pids appearing inside the spawn window
    are otherwise indistinguishable, and an unrelated one passing for the worker would file a
    log line swearing the worker is inside the kill-on-close job when it is not. So each
    candidate has to carry the command's name: ``node.exe`` for a ``node.exe`` row,
    ``python.exe`` for a bundle-interpreter row. A row whose command is a ``.cmd``/``.bat``
    batch wrapper gets the one concession the platform forces — ``CreateProcess`` runs batch
    files by starting ``cmd.exe`` — and that concession is the residual bound: an unrelated
    ``cmd.exe`` in the same window against a batch row still reads as a match.
    """
    entry = (child_name or "").lower()
    stem = PurePath(command or "").name.lower()
    if not entry or not stem:
        return False
    base, ext = os.path.splitext(stem)
    if entry in (stem, base, base + ".exe"):
        return True
    if ext in (".cmd", ".bat") and entry in ("cmd", "cmd.exe"):
        return True
    # ruff's SIM103 wants this returned directly, and it is right: the condition *is* the answer.
    return ext == ".ps1" and entry in ("powershell", "powershell.exe", "pwsh", "pwsh.exe")


async def kill_process_tree(process: asyncio.subprocess.Process) -> bool:
    """Stop the whole tree `process` started, and report whether the tree kill is what ran.

    ``taskkill /T /F`` is the only thing here that reaches the grandchild a batch wrapper
    spawns; ``process.kill()`` stops the wrapper and nothing below it — which for a fetcher
    that had already started a ``git`` means the clone keeps writing into a directory the
    caller is about to delete. The fallback covers a ``taskkill`` that is missing or a pid
    already gone, and the caller's sentence names which of the two happened instead of
    claiming the stronger one.
    """
    if process.returncode is not None:
        return False
    code: int | None = None
    try:
        killer = await asyncio.create_subprocess_exec(
            "taskkill",
            "/PID",
            str(process.pid),
            "/T",
            "/F",
            stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL,
        )
        await asyncio.wait_for(killer.wait(), timeout=5.0)
        code = killer.returncode
    except (OSError, TimeoutError):
        code = None
    with contextlib.suppress(ProcessLookupError):
        # The event loop still has to see its own child die, whatever killed it.
        process.kill()
    return code == 0


class KillOnCloseJob:
    """A job object that ends its members when this process stops holding it.

    ``None`` is not one of these. :func:`create_kill_on_close_job` answers ``None`` where the
    platform has no job objects, and the caller says so out loud — a delegation that started
    with no guard and no sentence about it is a control that quietly became a comment.
    """

    def __init__(self, handle: Any, name: str) -> None:
        self._handle = handle
        self._name = name
        self._closed = False

    @property
    def name(self) -> str:
        return self._name

    @property
    def held(self) -> bool:
        return not self._closed and self._handle is not None

    def add(self, pid: int) -> bool:
        """Put `pid` in the job. False means it is not protected, and the caller logs that.

        Windows 8 and later let a running process be assigned, which is what makes this usable at
        all: the SDK spawned the child, this build did not.

        Measured on Windows 11 (10.0.26200) rather than assumed: a process already inside another
        job object — a CI runner's, a debugger's — is *accepted* here, and ``IsProcessInJob`` then
        reports it inside both, and closing either one ends it. So a worker that arrived already
        guarded by somebody else still ends up inside ours. On an older Windows the same call fails
        with access denied, and the honest answer is a log line and a ``False``, not a silent True.
        """
        if not self.held or pid <= 0:
            return False
        kernel32 = _kernel32()
        kernel32.OpenProcess.argtypes = (ctypes.c_uint32, ctypes.c_bool, ctypes.c_uint32)
        kernel32.OpenProcess.restype = ctypes.c_void_p
        kernel32.AssignProcessToJobObject.argtypes = (ctypes.c_void_p, ctypes.c_void_p)
        kernel32.AssignProcessToJobObject.restype = ctypes.c_bool

        process = kernel32.OpenProcess(_PROCESS_SET_QUOTA | _PROCESS_TERMINATE, False, pid)
        if not process:
            log.warning(
                "guard: could not open pid %d to protect it (error %d) — it is not covered by "
                "the kill-on-close job %s",
                pid,
                ctypes.get_last_error(),
                self._name,
            )
            return False
        try:
            if not kernel32.AssignProcessToJobObject(self._handle, process):
                log.warning(
                    "guard: could not put pid %d in job %s (error %d) — it may outlive this "
                    "process if the parent is killed outright",
                    pid,
                    self._name,
                    ctypes.get_last_error(),
                )
                return False
            return True
        finally:
            kernel32.CloseHandle(process)

    def add_new_children(self, parent_pid: int, *, before: Collection[int] = ()) -> tuple[int, ...]:
        """Protect every child of `parent_pid` that was not in `before`. Returns the pids added.

        Called immediately after a spawn. The window between the child existing and this
        running is the one gap in the whole mechanism, and it is written in the module
        docstring rather than left for someone to find.
        """
        added: list[int] = []
        for pid in child_pids(parent_pid):
            if pid in before:
                continue
            if self.add(pid):
                added.append(pid)
        return tuple(added)

    def close(self) -> None:
        """Give up this process's hold on the job, which ends everything still inside it.

        Idempotent, and the *last* thing done to a worker: a polite session close should have
        ended it already, and this is the backstop for the ones that did not. Closing the
        handle is what triggers the kill — that is the whole flag — so a job left open at
        interpreter exit would be the guard not running.
        """
        if self._closed or self._handle is None:
            return
        self._closed = True
        handle, self._handle = self._handle, None
        if not _kernel32().CloseHandle(handle):
            log.warning("guard: could not close the kill-on-close job %s", self._name)


def create_kill_on_close_job(name: str = "") -> KillOnCloseJob | None:
    """A job object that kills its members when the last handle to it closes, or ``None``.

    ``None`` means this platform has no job objects (POSIX), or the kernel refused to make one.
    Callers must treat that as a missing control and say so: ADR-028's third property is that a
    killed shell leaves no worker, and a build that cannot promise it on the platform it is
    running on has to print that instead of shipping the sentence.

    ``name`` is a **label for this process's log**, and is deliberately never handed to the kernel.
    A named job object is a shared one: ``CreateJobObjectW`` with a name opens the object that name
    already has, and then the members are held by every handle to it and closing one ends nothing.
    Measured on Windows 11 (10.0.26200) — two ``create_kill_on_close_job`` calls under one name, a
    child put in the second, the second closed, and the child still running because the first handle
    was open. Two shapes reach that: one process with two hubs protecting a row of the same name,
    and one machine running two Maximus sidecars — a dev tree and an installed bundle — with the
    same row. An anonymous object belongs to the process that made it, which is the whole
    guarantee.
    """
    if os.name != "nt":
        return None
    kernel32 = _kernel32()
    kernel32.CreateJobObjectW.argtypes = (ctypes.c_void_p, ctypes.c_wchar_p)
    kernel32.CreateJobObjectW.restype = ctypes.c_void_p

    handle = kernel32.CreateJobObjectW(None, None)
    if not handle:
        log.warning("guard: could not create a job object (error %d)", ctypes.get_last_error())
        return None

    info = _ExtendedLimitInformation()
    info.BasicLimitInformation.LimitFlags = _JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
    kernel32.SetInformationJobObject.argtypes = (
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_uint32,
    )
    kernel32.SetInformationJobObject.restype = ctypes.c_bool
    if not kernel32.SetInformationJobObject(
        handle,
        _JOB_OBJECT_EXTENDED_LIMIT_INFORMATION,
        ctypes.byref(info),
        ctypes.sizeof(info),
    ):
        error = ctypes.get_last_error()
        kernel32.CloseHandle(handle)
        log.warning(
            "guard: a job object was created but not armed with kill-on-close (error %d)", error
        )
        return None
    return KillOnCloseJob(handle, name or "maximus-children")
