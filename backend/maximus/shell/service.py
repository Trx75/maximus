"""One command, run: discovered, bounded, and either hidden from the screen or on it.

ADR-022 refused to register a code-execution tool that arrived from someone else's
configuration. This is the other half of that decision (ADR-034): a shell Maximus implements
itself, with its effect named in a source file, offered only when a person wrote
``enabled = true`` in a file, and still refused by the permission table unless that same file
says what to do with it. Nothing here makes running a command *safe* — a shell reaches whatever
the user running Maximus can reach — so what this module implements is the set of controls that
are real: off by default, the executable discovered rather than assumed, the working directory
chosen before the model is asked anything, the output bounded with the bound stated inside the
text, and a command that overruns its time stopped along with what it started.

The head/headless split is not one code path with a flag on it. Measured on this machine
2026-10-15:

* with ``CREATE_NO_WINDOW`` and both streams merged into one pipe, the process has no window at
  all and everything it writes is captured — including a native program's stderr;
* with ``CREATE_NEW_CONSOLE`` and **no** redirected standard handles, the child reports
  ``[Console]::IsOutputRedirected = False`` and ``host = ConsoleHost``: it owns a real console
  and the person at the machine watches it. Attaching a pipe to that same child sends its output
  into the pipe and leaves the window empty — measured, and the failure mode this split exists
  to avoid.

So head mode captures from the other side: the shell writes a copy of its own output to a file
(``Tee-Object``) while the window gets the original. Measured, that copy holds the shell's own
output, native stdout, and — in PowerShell 7 — native stderr and PowerShell error records as
well. In Windows PowerShell 5.1 a native program's stderr arrives there as an error record
instead of as plain text, which is a rendering difference between two shells and is reported
rather than smoothed over.

**Re-measured 2026-10-16, and two holes this file had.** The split above made the *streams*
right and left the *error text* wrong:

* headless: with stderr merged into a pipe, PowerShell serialises its error stream instead of
  rendering it. ``Write-Error 'bad'`` came back as ``#< CLIXML`` followed by an ``<Objs>``
  document whose message sat inside ``_x001B_[31;1m…_x000D__x000A_`` escapes. The model read
  XML. ``decode_clixml`` turns that document back into the sentence the console would have
  shown; merging with ``2>&1`` inside the shell does **not** avoid it (measured), and neither
  does ``| Out-String`` for a terminating error.
* head: a *terminating* error — ``throw``, or a cmdlet under ``-ErrorAction Stop`` — aborts the
  pipeline before ``Tee-Object`` has written anything, so the capture file was never created and
  the model was handed exit 1 with **nothing** to read. The script now catches, appends the
  error to the same file through the same cmdlet (one writer, so one encoding — 5.1's
  ``Tee-Object`` writes UTF-16LE and mixing a second writer into that file would garble the
  tail), and exits 1.

The two modes also used to disagree about *whether a command failed*: the same ``Write-Error``
exited 1 hidden and 0 visible, because in head mode the last thing in the pipeline was
``Tee-Object``. Both scripts now end with the same rule — the program's ``$LASTEXITCODE`` if
there is one, otherwise 1 if an error record or a terminating error was produced — so flipping
the visibility switch cannot change what a command means.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import itertools
import logging
import os
import re
import shutil
import subprocess
import threading
import time
import xml.etree.ElementTree as ElementTree
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import IO

from ..config import ShellConfig
from ..events import ShellStatus
from ..server.bus import EventBus

log = logging.getLogger("maximus.shell")

#: ``subprocess`` exposes the Windows creation flags but not the constants, so they are spelled
#: out here. Both are ignored on other platforms, which is why this module is Windows-only in
#: everything but its import.
CREATE_NO_WINDOW = 0x0800_0000
CREATE_NEW_CONSOLE = 0x0000_0010

#: Tried in this order, measured on the development machine 2026-10-15: PowerShell 7 at
#: ``C:\Program Files\PowerShell\7\pwsh.EXE`` and Windows PowerShell 5.1 at
#: ``C:\Windows\System32\WindowsPowerShell\v1.0\powershell.EXE``. The newer one first because it
#: writes UTF-8 into a pipe while 5.1 writes its own error text in the console's OEM codepage,
#: and because ``2>&1`` in 7 carries a native program's stderr where 5.1 turns it into an error
#: record.
SHELL_NAMES = ("pwsh", "powershell")

#: Run before anything the model wrote. Measured: Windows PowerShell 5.1 printed a French
#: ``Get-ChildItem`` failure as ``chemin d'acc�s ��D:\\nope��`` through a pipe, and the same
#: message decoded cleanly (``caractère``, ``café``) once the console was switched to UTF-8.
#: ``$ProgressPreference`` is silenced because a progress bar redraws its own line dozens of
#: times, and in head mode those redraws land in the captured copy as literal noise.
_PREAMBLE = (
    "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8; "
    "$OutputEncoding=[System.Text.Encoding]::UTF8; "
    "$ProgressPreference='SilentlyContinue'; "
)

#: The shell's exit code is not the exit code of the program it ran. Measured in both shells:
#: ``cmd /c exit 3`` left the shell reporting **1**. ``$LASTEXITCODE`` holds the real one, but
#: it is only defined once a native program has run, so the exit is conditional — an
#: unconditional ``exit $LASTEXITCODE`` after a PowerShell-only command is an error rather than
#: the zero that command deserves (also measured).
#:
#: The second line is the two modes' agreement, measured 2026-10-16. The same ``Write-Error``
#: used to exit **1** hidden and **0** visible, because in head mode the last thing in the
#: pipeline was ``Tee-Object`` and its success is what the shell reported. A visibility switch
#: must not be able to change whether a command failed, so both scripts count the error records
#: the command produced and exit 1 when there were any and no program's own code applies.
_PROLOGUE = "$maximusThrew = $false\n$maximusErrors = $Error.Count\n"
_EXIT_SUFFIX = (
    "\nif ($null -ne $LASTEXITCODE) { exit $LASTEXITCODE }\n"
    "if ($maximusThrew -or $Error.Count -gt $maximusErrors) { exit 1 }\n"
)

#: Colour codes PowerShell writes even into a pipe. Measured: ``Write-Error`` came back as
#: ``\x1b[31;1mWrite-Error: \x1b[31;1mbad\x1b[0m``, and setting ``$PSStyle.OutputRendering =
#: 'PlainText'`` first did **not** stop it. So the codes are removed here rather than asked of
#: the shell, and the model reads text instead of escape sequences.
_ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


def strip_ansi(text: str) -> str:
    """Remove the escape sequences a terminal would interpret and a model would only repeat."""
    return _ANSI.sub("", text)


def find_shell(configured: str = "") -> tuple[str | None, str]:
    """Where the shell is, and a sentence about why it is not. Never a guess.

    A configured path that is not a file is reported with the path in it rather than replaced by
    whichever shell *is* there: silently switching shells would change what the model's commands
    mean while telling nobody that the ground had moved.
    """
    if configured:
        if Path(configured).is_file():
            return configured, ""
        return None, f"[shell].shell_path names '{configured}', which is not a file on this machine"
    for name in SHELL_NAMES:
        found = shutil.which(name)
        if found:
            return found, ""
    # Windows PowerShell is part of the operating system, so a machine where PATH cannot find it
    # has a broken PATH rather than no shell. The measured location is the last candidate, the
    # same fallback voice/hostproc.py uses for the voice hosts.
    system_root = (
        os.environ.get("SystemRoot") or os.environ.get("SYSTEMROOT") or r"C:\Windows"  # noqa: SIM112
    )
    candidate = Path(system_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    if candidate.is_file():
        return str(candidate), ""
    return None, (
        "no PowerShell on this machine — looked for "
        + ", ".join(SHELL_NAMES)
        + " on PATH and in %SystemRoot%\\System32\\WindowsPowerShell\\v1.0"
    )


def _encode(script: str) -> str:
    """Hand the script to the shell as base64 UTF-16LE, which both shells accept.

    Measured, and the reason this is not a plain argument: ``-Command -`` (read the script from
    stdin) executes line by line, so a multi-line ``if`` block read that way produced *nothing
    at all* and exited 0 — a silent no-op wearing a success. ``-EncodedCommand`` has no quoting
    layer to get wrong, and takes multi-line scripts, here-strings and quotes verbatim.
    """
    return base64.b64encode(script.encode("utf-16-le")).decode("ascii")


def headless_script(command: str) -> str:
    """The script for a command nobody can see: the user's text, with only the preamble, the
    two counters the exit rule needs, and the exit rule around it."""
    return _PREAMBLE + _PROLOGUE + command + _EXIT_SUFFIX


def head_script(command: str) -> str:
    """The script for a command the person can watch.

    ``& { … } 2>&1 | Tee-Object`` is what makes one run produce two things: the console gets the
    output because nothing redirected it, and the file gets a copy because the pipeline says so.
    The path comes from an environment variable rather than being written into the script, so a
    data directory containing a quote cannot break the script or move the file.

    The ``try``/``catch`` is not decoration. Measured 2026-10-16: a *terminating* error aborts
    the pipeline before ``Tee-Object`` writes anything, so the capture file was never created and
    the model was handed exit 1 with an empty string — a command that failed and said nothing.
    The handler appends the error to the same file **with the same cmdlet**, because 5.1's
    ``Tee-Object`` writes UTF-16LE and a second writer with a different encoding would garble the
    tail of a file ``read_capture`` decodes from its first bytes.
    """
    return (
        _PREAMBLE
        + _PROLOGUE
        + "try {\n"
        + "  & {\n"
        + command
        + "\n  } 2>&1 | Tee-Object -FilePath $env:MAXIMUS_SHELL_CAPTURE\n"
        + "} catch {\n"
        + "  $maximusThrew = $true\n"
        + "  $_ | Out-String | Tee-Object -FilePath $env:MAXIMUS_SHELL_CAPTURE -Append\n"
        + "}\n"
        + _EXIT_SUFFIX
    )


#: How long the parse check is allowed to take. It runs no user code, so anything past this is the
#: shell failing to start rather than a command being slow, and the caller treats a timeout as "no
#: answer" rather than as a verdict about the command.
PARSE_CHECK_TIMEOUT_S = 10.0


def parse_check_script(command: str) -> str:
    """A script that asks the shell to *parse* a command, and runs none of it.

    The command travels as base64 UTF-16LE for the same reason the whole script does — no quoting
    layer to get wrong — and the answer travels back as base64 UTF-8 for a different reason,
    measured 2026-10-16: printing the parser's French sentence as a plain string through a pipe gave
    Windows PowerShell 5.1 bytes that were not UTF-8 at all (``Au caract`` followed by a replacement
    character), while the base64 form arrived as ``b'Au caract\\xc3\\xa8re'`` — the accents intact.
    The same trick the ordinary error path already relies on, since CLIXML carries UTF-8.

    ``$_.Exception.InnerException.Message`` rather than the error record, measured in both shells:
    the record points at the check's own line —
    ``$maximusBlock = [ScriptBlock]::Create($maximusCmd)`` — which is a line the model did not write
    and cannot fix. The inner message points at line 1 of
    the command, with a caret under the operator that broke it.
    """
    payload = base64.b64encode(command.encode("utf-16-le")).decode("ascii")
    return (
        _PREAMBLE
        + "$maximusCmd = [Text.Encoding]::Unicode.GetString("
        + f"[Convert]::FromBase64String('{payload}'))\n"
        "try {\n"
        "  $null = [ScriptBlock]::Create($maximusCmd)\n"
        "} catch {\n"
        "  $maximusNote = $_.Exception.InnerException.Message\n"
        "  if ($null -eq $maximusNote) { $maximusNote = $_.Exception.Message }\n"
        "  [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($maximusNote))\n"
        "  exit 1\n"
        "}\n"
    )


def parse_error(command: str, shell: str, *, timeout_s: float = PARSE_CHECK_TIMEOUT_S) -> str:
    """What the parser says about a command it cannot parse, or ``""`` when it can.

    Measured on this machine's ``pwsh`` and on Windows PowerShell 5.1: a command that runs produces
    nothing at all — including one that fails at runtime, which parses fine — and a command that
    does not produces the parser's own sentence. ``Set-Content`` in a command that fails to parse
    does not create its file, which is the whole point of asking before believing.

    An empty string is also the answer when the check itself cannot run. That is deliberate: the
    command already ran and failed, and inventing a reason for the failure is worse than leaving the
    model with the exit code it really got.
    """
    script = parse_check_script(command)
    argv = [shell, "-NoProfile", "-NonInteractive", "-EncodedCommand", _encode(script)]
    proc: subprocess.Popen[str] | None = None
    try:
        proc = subprocess.Popen(
            argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            creationflags=CREATE_NO_WINDOW,
            text=True,
            encoding="utf-8",
            errors="replace",
        )
        text, _ = proc.communicate(timeout=timeout_s)
    except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
        # A child this far is a child somebody owns. It is not in `_procs` — only a real command
        # gets registered there — so `stop_running()` cannot reach it and the tree kill below is the
        # only thing standing between a wedged parse check and a `powershell.exe` that outlives the
        # process that started it. The check only compiles the command, so what leaks is an idle
        # process and not an escape; it still meets the rule this module keeps, which is that no
        # child this starts is left running with nobody responsible for it.
        if proc is not None:
            with contextlib.suppress(Exception):
                terminate(proc)
            _quiet(proc.wait)
        log.warning("the parse check could not run: %s: %s", type(exc).__name__, exc)
        return ""
    assert proc is not None  # the only way here is a Popen that answered
    if proc.returncode == 0:
        return ""
    payload = "".join(strip_ansi(decode_clixml(text or "")).split())
    if not payload:
        return ""
    try:
        # ``validate`` rather than the forgiving default: without it, arbitrary text decodes into
        # bytes and a model would be handed mojibake wearing a diagnosis.
        note = base64.b64decode(payload, validate=True).decode("utf-8")
    except (ValueError, UnicodeDecodeError):
        # Not the payload this script prints. Whatever arrived, it is not a sentence about the
        # command, so it does not go near the model.
        log.warning("the parse check answered with something that is not its payload")
        return ""
    return note.replace("\r\n", "\n").strip()


#: How much of a hidden command's pipe is read at a time. The number is a chunk size and not a
#: limit: the reader keeps pulling until the pipe closes so the child is never left blocked on a
#: full buffer, and what bounds the *memory* is ``drain_pipe``'s ``max_chars``.
PIPE_CHUNK_CHARS = 8192


def drain_pipe(stream: IO[str], *, max_chars: int) -> tuple[str, int]:
    """Read a child's pipe to the end, keeping at most ``max_chars`` of it.

    Returns what was kept and **how many characters the command printed in total** — the count
    runs over everything read, not only what was kept, which is what lets the truncation sentence
    name a real number while the buffer stays bounded.

    The head path has always bounded the text it hands back. The headless path used to call
    ``proc.communicate()``, which buffers *everything* the command printed and only then applied
    ``max_output_chars``, so the cap bounded what the model read and nothing at all bounded what
    the backend held. Measured cost of that: a command approved from a card showing its first 77
    characters — ``Get-ChildItem C:\\ -Recurse | Out-String`` is the ordinary shape of it — grows
    that buffer until the process dies, and the thing that dies is the backend, with the
    conversation in it.

    Discarding rather than stopping is deliberate. A reader that stops early leaves the child
    blocked writing to a full pipe, and the command is then reported as having run past its
    timeout — a wrong diagnosis of a command that ran fine and printed too much.
    """
    kept: list[str] = []
    kept_chars = 0
    total_chars = 0
    while True:
        try:
            chunk = stream.read(PIPE_CHUNK_CHARS)
        except (OSError, ValueError) as exc:
            log.warning("the shell's output pipe failed mid-read: %s", exc)
            return "".join(kept), max(total_chars, kept_chars)
        if not chunk:
            return "".join(kept), total_chars
        total_chars += len(chunk)
        if kept_chars >= max_chars:
            continue
        take = chunk[: max_chars - kept_chars]
        kept.append(take)
        kept_chars += len(take)


def read_capture(path: Path, *, max_bytes: int) -> tuple[str, bool]:
    """The copy a head-mode shell wrote for itself, and whether this read stopped early.

    The encoding is read from the file rather than assumed: measured, PowerShell 7's
    ``Tee-Object`` writes UTF-8 and Windows PowerShell 5.1's writes UTF-16LE with a BOM. A
    missing file is a command that printed nothing (measured — the file is never created in that
    case), not a failure.

    Only the first ``max_bytes`` are read. The file is the copy of whatever a command printed, and
    a command can print gigabytes: reading all of it to keep a prefix of it is the same unbounded
    buffer the headless path used to have.
    """
    try:
        with path.open("rb") as handle:
            raw = handle.read(max_bytes + 1)
    except FileNotFoundError:
        return "", False
    except OSError as exc:
        log.warning("the shell's own capture file could not be read: %s", exc)
        return f"<the shell's capture could not be read: {exc}>", False
    over = len(raw) > max_bytes
    head = raw[:max_bytes]
    if head[:2] in (b"\xff\xfe", b"\xfe\xff"):
        text = head.decode("utf-16", errors="replace")
    elif head[:3] == b"\xef\xbb\xbf":
        text = head[3:].decode("utf-8", errors="replace")
    else:
        text = head.decode("utf-8", errors="replace")
    return text, over


#: PowerShell serialises its error stream rather than rendering it, when that stream is a pipe.
#: Measured 2026-10-16 in headless mode: ``Write-Error 'bad'`` arrived as ``#< CLIXML`` followed
#: by an ``<Objs>`` document whose message sat inside ``_x001B_[31;1m…_x000D__x000A_`` escapes.
#: Merging with ``2>&1`` inside the shell does not avoid it, and neither does ``| Out-String`` for
#: a terminating error, so the reading side has to undo it.
CLIXML_MARKER = "#< CLIXML"
_CLIXML_OPEN = "<Objs"
_CLIXML_CLOSE = "</Objs>"

#: The spelling PowerShell uses for a character XML cannot carry: ``_x000D_`` is a carriage
#: return, ``_x001B_`` is the escape that starts a colour code.
_ESCAPED = re.compile(r"_x([0-9A-Fa-f]{4})_")


def _unescape(text: str) -> str:
    return _ESCAPED.sub(lambda match: chr(int(match.group(1), 16)), text)


def _error_text(document: str) -> str:
    """The sentences inside one serialised error stream, in the order they were written."""
    try:
        root = ElementTree.fromstring(document)
    except ElementTree.ParseError as exc:
        # A command stopped mid-write leaves a half document. Passing it through unreadable is
        # better than dropping it: deleting the error is the one way to make a failed command
        # look like it succeeded.
        log.warning("a PowerShell error stream could not be parsed (%s); passing it through", exc)
        return document
    # Each serialised line already carries its own ``_x000D__x000A_``, so the lines are trimmed to
    # their content and rejoined with one newline each; joining them raw puts a blank line between
    # every line of the error, which is how the model then repeats the message back.
    return "\n".join(_unescape(node).rstrip() for node in root.itertext() if node.strip())


def decode_clixml(text: str) -> str:
    """Replace each serialised error stream with the text the console would have shown.

    The interleaving survives. Measured, the marker and its document do **not** arrive together
    — a command that writes to stdout after an error puts that output between them, which is where
    ``Write-Output 'last'`` sat in the sample below — so the text before the marker, the text
    between the marker and its document, and the text after the document are all kept, in order.
    Dropping the middle piece, as an earlier version of this function did, silently deleted a line
    the command had really printed.
    """
    if CLIXML_MARKER not in text:
        return text
    parts: list[str] = []
    rest = text
    while CLIXML_MARKER in rest:
        plain, rest = rest.split(CLIXML_MARKER, 1)
        parts.append(plain)
        start = rest.find(_CLIXML_OPEN)
        end = rest.find(_CLIXML_CLOSE, start) if start >= 0 else -1
        if start < 0 or end < start:
            # A marker with no document, or a document that never closed: let the rest through as
            # text rather than discarding the half of it that is readable.
            parts.append(rest)
            rest = ""
            break
        parts.append(rest[:start])
        parts.append(_error_text(rest[start : end + len(_CLIXML_CLOSE)]))
        rest = rest[end + len(_CLIXML_CLOSE) :]
    parts.append(rest)
    return "\n".join(part.strip("\r\n") for part in parts if part.strip())


def terminate(proc: subprocess.Popen[str]) -> str:
    """Stop the command, and what it started if this machine has a way to do that.

    Measured 2026-10-15: ``taskkill /PID <pid> /T /F`` exited 0 and the child PowerShell it was
    holding was gone from the process list a second later, where killing the shell process alone
    leaves whatever the command launched running with nobody responsible for it. ``taskkill`` is
    part of Windows; when it is not on PATH the fallback is the shell alone, and the caller is
    *told* which of the two happened rather than being allowed to assume the stronger one.
    """
    killer = shutil.which("taskkill")
    if killer is not None:
        try:
            done = subprocess.run(
                [killer, "/PID", str(proc.pid), "/T", "/F"],
                capture_output=True,
                timeout=10.0,
            )
            if done.returncode == 0:
                return "the command and everything it started were stopped"
        except (OSError, subprocess.TimeoutExpired) as exc:
            log.warning("taskkill could not stop the shell tree: %s", exc)
    proc.kill()
    return "only the shell process was stopped; anything it launched may still be running"


def _quiet(call: Callable[[], object]) -> None:
    """Run a cleanup call and ignore a second timeout.

    The command is already stopped by then; a second ``TimeoutExpired`` escaping here would
    replace the honest "it ran out of time" with a traceback from the cleanup.
    """
    with contextlib.suppress(subprocess.TimeoutExpired, OSError, ValueError):
        call()


@dataclass(frozen=True)
class ShellResult:
    """What one command did. Every field here came from the process, not from a hope."""

    ok: bool
    exit_code: int | None
    #: What the model reads: the command's own text, already bounded, and already saying so when
    #: what follows is a prefix rather than the whole of it.
    output: str
    truncated: bool
    timed_out: bool
    headless: bool
    cwd: str
    shell: str
    duration_ms: int
    #: Set when the command could not be started at all, or was stopped in a way the person
    #: should know about. Empty means nothing was wrong beyond the exit code.
    problem: str = ""
    #: How many characters the output really was, when ``truncated`` says the text is a prefix.
    #: ``0`` with ``truncated`` true means the capture was larger than the read that produced
    #: this text, which is a different sentence and gets different words.
    total_chars: int = 0


class ShellService:
    """The shell surface: what was found, where a command starts, and how it is run.

    Built once at startup, because everything that decides *what this capability is* — the
    executable, the working directory — is decided before the model is offered a tool, and a
    running process that re-resolved them mid-session would be a capability the model could
    watch change underneath it.
    """

    def __init__(
        self,
        config: ShellConfig,
        *,
        data_dir: Path,
        bus: EventBus | None = None,
    ) -> None:
        self._config = config
        self._bus = bus
        self._shell, problem = find_shell(config.shell_path)
        self._problems: tuple[str, ...] = (problem,) if problem else ()
        self._data_dir = data_dir
        self._capture_dir = data_dir / "shell"
        self._sequence = itertools.count(1)
        self._running = 0
        self._cwd = self._resolve_cwd(config.cwd)
        # The commands in flight, by process. ``run`` waits on a worker thread that asyncio
        # cannot cancel — giving up on the await does not stop the thread, and certainly not the
        # process — so a turn that is stopped while its command runs would otherwise leave that
        # command running with nobody responsible for it. These are the handles that make "stop"
        # mean stop. The lock is not decoration: the set is written from a worker thread and
        # read from the event loop, and snapshotting a set that another thread is resizing
        # raises.
        self._proc_lock = threading.Lock()
        self._procs: set[subprocess.Popen[str]] = set()
        #: Why each of those was stopped, so the command's own result can say so to the model.
        self._stopped: dict[subprocess.Popen[str], str] = {}
        #: When a stop was last asked for, and why, on this clock. A command that has begun but
        #: has not reached its ``Popen`` yet is in flight all the same, and there is no handle in
        #: ``_procs`` for a stop to find during that window. This is what reaches it: the command
        #: knows when it started, so it can tell a stop that was asked for while it was starting
        #: from one that belongs to an older command and has already been carried out.
        self._stop_at: float | None = None
        self._stop_reason = ""

    # ------------------------------------------------------------------- discovery

    def _resolve_cwd(self, configured: str) -> str:
        """Where a command starts, created if it is the default and does not exist yet.

        A configured directory that is not there is a problem line rather than a ``mkdir`` of
        wherever the user typed: a typo in a restart-required field should cost a warning, not a
        surprise directory tree.
        """
        if configured:
            path = Path(configured)
            if path.is_dir():
                return str(path)
            self._problems = (
                *self._problems,
                f"[shell].cwd names {configured!r}, which is not a directory",
            )
            return str(self._data_dir)
        path = self._data_dir / "workspace"
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._problems = (*self._problems, f"could not create {path}: {exc}")
            return str(self._data_dir)
        return str(path)

    @property
    def available(self) -> bool:
        """A shell executable was found on this machine at startup."""
        return self._shell is not None

    @property
    def cwd(self) -> str:
        return self._cwd

    @property
    def running(self) -> int:
        return self._running

    def status(self) -> ShellStatus:
        """The surface as this process holds it, for ``hello`` and for ``shell.status``."""
        config = self._config
        return ShellStatus(
            available=self.available,
            enabled=config.enabled,
            headless=config.headless,
            shell=Path(self._shell).name if self._shell else None,
            cwd=self._cwd,
            timeout_s=config.timeout_s,
            max_output_chars=config.max_output_chars,
            running=self._running,
            problems=self._problems,
        )

    # --------------------------------------------------------------- live settings

    def apply_config(self, config: ShellConfig) -> None:
        """Adopt the fields a running process can adopt, and repaint the control.

        Which ones those are is decided in ``settings.LIVE_FIELDS`` — the visibility switch and
        the two bounds. Nothing that decides whether a command may run, where it runs, or with
        which executable is reachable from here; see the reason strings in ``RESTART_FIELDS``.
        """
        before = self._config
        self._config = config
        if (
            before.headless != config.headless
            or before.timeout_s != config.timeout_s
            or before.max_output_chars != config.max_output_chars
        ):
            log.info(
                "shell: commands are now %s",
                "hidden" if config.headless else "visible in a console window",
            )
            if self._bus is not None:
                # Replayed, because it is a surface and not a moment: a window that reconnects
                # after the flip still has to be told whether the next command will have a window.
                self._bus.publish("shell.status", self.status(), replay=True)

    # ------------------------------------------------------------------- execution

    async def run(self, command: str) -> ShellResult:
        """Run one command without blocking the event loop.

        The blocking part — spawn, wait, read — happens in a worker thread, the same shape
        ``voice/whisper.py`` uses for a model it cannot interrupt. The counter either side of it
        is what the status frame's ``running`` reports, so the control can show that a command is
        in flight instead of leaving the user to notice a window.
        """
        loop = asyncio.get_running_loop()
        self._running += 1
        if self._bus is not None:
            self._bus.publish("shell.status", self.status(), replay=True)
        try:
            return await loop.run_in_executor(None, lambda: self.run_sync(command))
        finally:
            self._running -= 1
            if self._bus is not None:
                self._bus.publish("shell.status", self.status(), replay=True)

    def run_sync(self, command: str) -> ShellResult:
        """The synchronous half, so a test can drive it without an event loop."""
        config = self._config
        shell = self._shell
        started = time.monotonic()
        if shell is None:
            return ShellResult(
                ok=False,
                exit_code=None,
                output="",
                truncated=False,
                timed_out=False,
                headless=config.headless,
                cwd=self._cwd,
                shell="",
                duration_ms=0,
                problem="; ".join(self._problems) or "no shell was found at startup",
            )

        headless = config.headless
        capture: Path | None = None
        if headless:
            script = headless_script(command)
            env = None
        else:
            capture = self._capture_path()
            script = head_script(command)
            env = {**os.environ, "MAXIMUS_SHELL_CAPTURE": str(capture)}

        argv = [shell, "-NoProfile", "-NonInteractive", "-EncodedCommand", _encode(script)]
        try:
            if headless:
                proc = subprocess.Popen(
                    argv,
                    cwd=self._cwd,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    creationflags=CREATE_NO_WINDOW,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                )
            else:
                # No stdin/stdout/stderr arguments at all, on purpose: passing any of them makes
                # CPython set STARTF_USESTDHANDLES, and the child then inherits this process's
                # handles instead of its new console's — measured, the output went to the
                # backend's own stdout and the window stayed empty.
                proc = subprocess.Popen(
                    argv,
                    cwd=self._cwd,
                    env=env,
                    creationflags=CREATE_NEW_CONSOLE,
                    text=True,
                )
        except OSError as exc:
            log.warning("the shell could not be started: %s: %s", type(exc).__name__, exc)
            return ShellResult(
                ok=False,
                exit_code=None,
                output="",
                truncated=False,
                timed_out=False,
                headless=headless,
                cwd=self._cwd,
                shell=shell,
                duration_ms=int((time.monotonic() - started) * 1000),
                problem=f"the shell could not be started: {exc}",
            )

        with self._proc_lock:
            self._procs.add(proc)
            # The stop that was asked for while this command was still starting. Measured on this
            # machine on 2026-10-27 under load: the turn was declared cancelled, ``stop_running``
            # found an empty ``_procs`` and reported zero, and the PowerShell it had just spawned
            # ran the full thirty seconds it was given — exit 0, the opposite of stopped. The
            # comparison is against this command's own start, so a stop that was asked for before
            # this command existed stays with the command it was meant for.
            late_stop = self._stop_at is not None and self._stop_at >= started
            if late_stop:
                self._stopped[proc] = self._stop_reason
        if late_stop:
            note = terminate(proc)
            log.info(
                "shell: stopped a command that had not finished starting (pid %s): %s — %s",
                proc.pid,
                note,
                self._stop_reason,
            )

        timed_out = False
        stopped = ""
        problem = ""
        text = ""
        capture_over = False
        #: How many characters the command printed. Exact for a hidden command, whose pipe is read
        #: to the end even past the bound; a lower bound for a visible one, whose copy is read only
        #: as far as the bound and no further.
        printed = 0
        box: list[tuple[str, int]] = []
        reader: threading.Thread | None = None
        if headless:
            # Drained on its own thread while this thread waits on the process, so the bound is
            # applied as the text arrives instead of after all of it has arrived. A daemon thread
            # because a grandchild that inherited the pipe and outlived the shell must not be able
            # to keep this call — or interpreter shutdown — waiting on it.
            def drain() -> None:
                if proc.stdout is None:
                    return
                box.append(drain_pipe(proc.stdout, max_chars=(config.max_output_chars + 1) * 4))

            reader = threading.Thread(target=drain, name="maximus-shell-pipe", daemon=True)
            reader.start()
        try:
            proc.wait(timeout=config.timeout_s)
        except subprocess.TimeoutExpired:
            timed_out = True
            problem = terminate(proc)
            if not headless:
                _quiet(lambda: proc.wait(timeout=5.0))
        finally:
            # Out of the tracked set either way, and the stop reason is claimed here rather than
            # left behind: a dict keyed on a Popen nobody can reach again is a leak.
            with self._proc_lock:
                self._procs.discard(proc)
                stopped = self._stopped.pop(proc, "")
        if reader is not None:
            # The child is gone by now — it either exited or ``terminate`` stopped its whole tree —
            # so the pipe closes and the drain returns with whatever it managed to keep. Bounded
            # anyway: a grandchild holding the write end open is not a reason to hang here.
            reader.join(timeout=5.0)
            if box:
                text, printed = box[0]
            elif not timed_out:
                log.warning("the shell's output pipe returned nothing")
        if not headless and capture is not None:
            text, capture_over = read_capture(
                capture, max_bytes=(config.max_output_chars + 1) * 4
            )
            # The text has gone to the model and into the conversation log; a second copy on
            # disk of whatever the user's commands printed is a file nobody asked for.
            try:
                capture.unlink(missing_ok=True)
            except OSError as exc:
                log.warning("the shell capture file %s could not be removed: %s", capture, exc)

        # Decoded before the colour codes are stripped, because in the serialised form the escape
        # is spelled ``_x001B_`` and no amount of stripping would find it.
        text = strip_ansi(decode_clixml(text or "")).replace("\r\n", "\n").strip()
        if not headless and not text and not timed_out and proc.returncode not in (0, None):
            # A visible command that failed and left nothing behind is the one shape where the
            # two modes still disagreed, measured 2026-10-16: ``cmd /c echo oops 1>&2`` reached
            # the model as 135 characters hidden and as an empty string in a window, exit 1 both.
            # command text is embedded in the wrapper script, so a parse error in it makes the
            # wrapper unparseable too — the handler never runs and the capture file is never made.
            # Asking the shell to parse the command costs ~350 ms and only on a run that already
            # failed with nothing to show, which is why the check is here rather than before every
            # spawn: a pre-flight check would also stop a window flashing for a command that could
            # never run, and would charge that 350 ms to every command instead.
            note = parse_error(command, shell)
            if note:
                text = f"the command was never run: the shell could not parse it.\n{note}"
                log.info("shell: the command did not parse, so the empty run is reported as such")
        # A hidden command's pipe was read to the end, so ``printed`` is what it actually wrote —
        # including the part dropped to keep the buffer bounded. A visible command's copy is read
        # only as far as the bound, so its real length is not known here: ``capture_over`` is the
        # only honest statement that there was more.
        total = printed if headless else len(text)
        truncated = total > config.max_output_chars or capture_over
        if truncated:
            text = text[: config.max_output_chars]
            if capture_over:
                text += (
                    "\n… output truncated: the command printed more than this could capture. Ask "
                    "again with a narrower command."
                )
            else:
                text += (
                    f"\n… output truncated: the command printed {total} characters and only the "
                    f"first {config.max_output_chars} are shown. Ask again with a narrower command "
                    "if you need the rest."
                )
        duration_ms = int((time.monotonic() - started) * 1000)
        exit_code = proc.returncode
        if stopped and exit_code == 0:
            # The command finished under its own steam a moment before the stop reached it. The
            # stop did not cause this, so it does not get described as if it did.
            log.info("shell: a stop was requested after the command had already finished")
            stopped = ""
        if timed_out:
            problem = (
                f"the command was stopped after {config.timeout_s:.0f} s without finishing; "
                f"{problem}"
            )
        elif stopped:
            problem = f"the command was stopped before it finished: {stopped}"
        log.info(
            "shell: %s %s in %d ms (exit %s, %d characters%s)",
            Path(shell).name,
            "hidden" if headless else "in a window",
            duration_ms,
            exit_code,
            total,
            ", truncated" if truncated else "",
        )
        return ShellResult(
            ok=not timed_out and not stopped and exit_code == 0,
            exit_code=exit_code,
            output=text,
            truncated=truncated,
            timed_out=timed_out,
            headless=headless,
            cwd=self._cwd,
            shell=shell,
            duration_ms=duration_ms,
            problem=problem,
            total_chars=total,
        )

    def stop_running(self, reason: str) -> int:
        """Stop every command in flight; return how many were stopped.

        Cancelling a turn does not reach a command. ``run`` awaits the command on a worker
        thread, and asyncio gives up on the *await*, not on the thread — so the turn can be
        declared cancelled while the process it started keeps running on this machine. This is
        the half that makes a stop real, and it is the reason a "new conversation" can be
        accepted mid-command.

        ``terminate`` is the measured tree-kill (its docstring has the numbers), so what the
        command launched goes with it. The reason is recorded against the process so the
        command's own result can tell the model why it died, rather than handing back a bare
        non-zero exit code.

        Blocking, and deliberately so: ``taskkill`` is a subprocess. Call it from a thread if
        the caller is an event loop.

        The count is of the processes this call could see. A command that had begun but had not
        reached its ``Popen`` yet is not in that number, and is not lost either: the moment it
        registers it sees this call in ``_stop_at`` and stops itself, which is what the count
        could not promise a moment earlier.
        """
        with self._proc_lock:
            procs = list(self._procs)
            self._stop_at = time.monotonic()
            self._stop_reason = reason
            for proc in procs:
                self._stopped[proc] = reason
        for proc in procs:
            note = terminate(proc)
            log.info("shell: stopped a command in flight (pid %s): %s", proc.pid, note)
        if procs:
            log.info("shell: %d command(s) stopped — %s", len(procs), reason)
        return len(procs)

    def _capture_path(self) -> Path:
        """A capture file of our own, under the data dir, named by the clock and a counter.

        Not a system temporary directory: this is a copy of what the user's own commands
        printed, and it belongs next to the conversation log rather than somewhere another
        process could have left a file with the same name first.
        """
        self._capture_dir.mkdir(parents=True, exist_ok=True)
        stamp = time.strftime("%Y%m%d-%H%M%S")
        return self._capture_dir / f"{stamp}-{os.getpid()}-{next(self._sequence)}.txt"
