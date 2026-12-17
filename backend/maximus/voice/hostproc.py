"""Running the PowerShell voice hosts, and finding the shell that runs them.

The hosts are separate processes on purpose — see ``hosts/*.ps1``. ``System.Speech`` is a
.NET API with no supported path from CPython without a dependency nobody has installed, and
a recogniser or synthesiser that hangs has to be killable without taking the backend with
it. A process is also the only unit Windows can interrupt mid-``Speak()``.

Everything here is discovery rather than assumption. The shell is resolved from ``PATH`` and
then from ``%SystemRoot%``, with the measured location as the last candidate: a machine where
``powershell.exe`` lives elsewhere gets a capability gap with a reason attached, not a
crash at the first utterance.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any

log = logging.getLogger("maximus.voice.host")

HOST_DIR = Path(__file__).parent / "hosts"

#: Common to both hosts. ``-ExecutionPolicy Bypass`` is process-scoped and changes nothing
#: on the machine: without it a locked-down policy refuses our own bundled script, and the
#: answer the user gets would be a silent no-op rather than a missing capability.
SHELL_ARGS = ("-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File")


def host_path(name: str) -> Path:
    return HOST_DIR / name


def find_shell(configured: str = "") -> str | None:
    """Where ``powershell.exe`` is, or ``None`` if this machine will not run the hosts."""
    if configured:
        return configured if Path(configured).is_file() else None
    found = shutil.which("powershell")
    if found:
        return found
    # Measured on the development machine: C:\Windows\System32\WindowsPowerShell\v1.0\
    # powershell.exe. Windows PowerShell 5.1 is present on every Windows install, which is
    # why the hosts target 5.1 and not 7 — pwsh is an optional install.
    # The variable really is spelled `SystemRoot` on Windows (ruff's SIM112 preference for
    # SYSTEMROOT is right about the case-insensitive lookup and wrong about what the API
    # hands back), so the mixed-case name is kept and the lookup is guarded either way.
    system_root = (
        os.environ.get("SystemRoot") or os.environ.get("SYSTEMROOT") or r"C:\Windows"  # noqa: SIM112
    )
    candidate = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    return str(candidate) if candidate.is_file() else None


@dataclass(frozen=True)
class HostResult:
    returncode: int
    stdout: str
    #: Diagnostics only, never parsed. Decoded as UTF-8 with replacement: measured, PowerShell
    #: writes its own error text in the console's OEM codepage, so a French error message
    #: arrives as mojibake. That is acceptable precisely because nothing reads it — the JSON
    #: on stdout is the contract, and it is UTF-8 (also measured).
    stderr: str

    @property
    def stderr_tail(self) -> str:
        lines = [line for line in self.stderr.splitlines() if line.strip()]
        return " | ".join(lines[-3:])


class HostError(RuntimeError):
    """The host process itself failed — missing, refused, or unresponsive.

    Distinct from a host that answered "I heard nothing": that is a result, this is not.
    """

    def __init__(self, code: str, message: str, *, detail: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail


def _require(shell: str, script: Path) -> None:
    """Refuse to exec something that is not there.

    A synchronous helper rather than two inline stats in the coroutine: the async path should
    not be doing filesystem work, which is what ASYNC240 protects. These two are microseconds
    on local files, but the check belongs with the decision to run a host at all, which is
    made before a coroutine exists.
    """
    if not Path(shell).is_file():
        msg = f"the voice shell is missing: {shell}"
        raise HostError("shell_missing", msg)
    if not script.is_file():
        msg = f"the voice host script is missing: {script}"
        raise HostError("host_missing", msg)


async def run_host(
    shell: str,
    script: Path,
    args: tuple[str, ...] = (),
    *,
    stdin: bytes | None = None,
    timeout_s: float = 20.0,
) -> HostResult:
    """One host invocation, with a deadline.

    The deadline is not decoration: a recogniser that never returns would otherwise hold a
    voice segment — and the turn waiting behind it — open indefinitely.
    """
    _require(shell, script)
    try:
        process = await asyncio.create_subprocess_exec(
            shell,
            *SHELL_ARGS,
            str(script),
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
    except OSError as exc:
        msg = f"could not start {script.name}: {exc}"
        raise HostError("host_start_failed", msg, detail=str(exc)) from exc

    try:
        out, err = await asyncio.wait_for(
            process.communicate(stdin), timeout=timeout_s
        )  # fmt: skip
    except TimeoutError:
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        msg = f"{script.name} did not answer within {timeout_s:.0f}s and was killed"
        raise HostError("host_timeout", msg) from None
    except asyncio.CancelledError:
        # (ADR-179 audit) The module's founding promise — "a recogniser or synthesiser that
        # hangs has to be killable" — held only for the deadline path. ``disable()`` mid-
        # recognise cancels the caller, and the ``CancelledError`` unwound past the handler
        # above: a powershell.exe kept holding the SAPI recogniser and a core for up to its
        # own internal wall clock (asr-host.ps1 computes its own deadline; up to ~115 s at
        # the shipped maximum) while the panel showed the mic off. Kill, wait, re-raise.
        with contextlib.suppress(ProcessLookupError):
            process.kill()
        await process.wait()
        raise

    return HostResult(
        returncode=process.returncode if process.returncode is not None else -1,
        stdout=out.decode("utf-8", errors="replace"),
        stderr=err.decode("utf-8", errors="replace"),
    )


def parse_json_line(text: str) -> dict[str, Any]:
    """The last JSON object a host printed.

    "Last", not "first": a host that emits a warning line before its answer is still
    answering, and a host that emits two answers has broken its contract in a way the caller
    should see as a parse of the final one rather than a silent pick of the first.
    """
    for line in reversed(text.splitlines()):
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            parsed = json.loads(line)
        except ValueError:
            continue
        if isinstance(parsed, dict):
            return parsed
    msg = f"the voice host printed no JSON on stdout: {text.strip()[:200]!r}"
    raise HostError("bad_host_output", msg)
