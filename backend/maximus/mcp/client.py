"""One stdio session per enabled server, owned by one object with a shutdown.

Everything here was measured against the server on this machine before it was written
(ADR-022, and ``fixtures/mcp-captures/playwright-0.0.83.json`` holds the capture — tracked, written
by ``scripts/mcp-capture.py``, and compared against the 25 names pinned as a literal list in
``tests/test_mcp.py``; until 2026-10-31 the record was an ad-hoc audit file under the gitignored
``data/``, read by nothing that runs): ``Playwright 1.64.0-alpha-1790635538000``, protocol
``2025-11-25``, capabilities **tools only**, 25 tools, results as ``content: [text]`` with
``isError: false``. Two facts from that measurement shape this file:

* **``npx`` is ``npx.CMD`` here.** ``C:\\Program Files\\nodejs\\npx.CMD`` — a batch file,
  which ``create_subprocess_exec`` will not run by bare name. Every command is resolved
  with ``shutil.which`` first, and a command that resolves to nothing is a problem line
  naming it, never a silent skip.
* **The server's stderr is not the UI's problem — except for the one line that says why it
  died.** A stdio MCP server talks JSON on two pipes and complains on a third. That third pipe
  goes to the log, because a browser driver's stack trace is evidence for whoever reads the
  post-mortem and noise for a conversation. The exception is a server that never came up: the
  panel's problem line used to carry only the symptom — ``McpError: Connection closed`` — which
  is the one thing a person cannot act on, so the last line of that server's own stderr travels
  with it now (ADR-075). A server that *is* running still talks only to the log.

The SDK's stdio transport is built on anyio cancel scopes, which are task-bound *and* nested:
entering one in the app's lifespan and exiting it from a signal handler is a crash, not a
cleanup, and exiting one scope while a scope opened after it is still open is a crash too. The
first half of that rule is why ``mcp/lifecycle.py`` exists — one owner task starts, changes and
closes every session, and everyone else asks it through a queue. The second half is why that
owner does not do the entering itself: each server's transport is opened and closed on a task of
its own (``_Transport``), so no two servers' scopes are ever nested and one server can be
restarted with another connected. ADR-064 fixed the shutdown ordering under the old shape and
measured the restart path still breaking it; ADR-065 changed the shape.
``start_server()`` and ``close_server()`` are public for that owner and for nobody else;
calling them from a socket handler is exactly the crash the first paragraph describes.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import shutil
import sys
import threading
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import get_default_environment, stdio_client

# ``create_mcp_http_client`` is re-exported by ``mcp.client.streamable_http`` from a private module
# without an ``__all__``, so strict mode cannot see the re-export. The public spelling is the one to
# import; the private module is not. Measured against mcp 1.30.0.
from mcp.client.streamable_http import (  # type: ignore[attr-defined]
    create_mcp_http_client,
    streamable_http_client,
)

from ..diagnostics.logging_setup import SECRET_PATTERNS
from ..process_guard import (
    KillOnCloseJob,
    child_matches_command,
    child_pids,
    child_processes,
    create_kill_on_close_job,
)
from .bundled import bundled_version_problem
from .discovery import ServerSpec, headers_problem, pin_problem, url_problem
from .limits import CallGate, ServerLimits
from .own import required_version

log = logging.getLogger("maximus.mcp")


#: The largest image one block may carry, the most images one call may carry, and the most bytes
#: of picture one call may carry in total. All three are ceilings with the number in the refusal,
#: like the attachment caps in ``store/attachments.py``: a screenshot of a large display is a few
#: hundred kilobytes and a 4K one is a few megabytes, and a window that renders whatever a
#: third-party server decides to send is a window that runs out of memory on somebody else's
#: schedule.
#:
#: The total is the one the socket's frame ceiling is derived from, and it is not redundant with
#: the other two: four 2 MB pictures is 8 MB of raw bytes, which base64s past any frame this build
#: would accept. Without the total, the model would be told a picture was shown and the window
#: would never receive it — a refusal that arrives as a lie.
MAX_RESULT_IMAGE_BYTES = 2 * 1024 * 1024
MAX_RESULT_IMAGES = 4
MAX_RESULT_IMAGE_TOTAL_BYTES = 4 * 1024 * 1024

#: The largest ``tool.finished`` frame those ceilings can produce, and therefore the frame ceiling
#: the socket needs. base64 is four thirds of the bytes; the half-megabyte is the event envelope,
#: the mime types and the text around the pictures. ``__main__.py`` passes this to uvicorn instead
#: of a second number, so the transport cannot be tighter than the policy that produced the frame.
MAX_RESULT_IMAGE_WIRE_BYTES = MAX_RESULT_IMAGE_TOTAL_BYTES * 4 // 3 + 512 * 1024


@dataclass(frozen=True)
class ResultImage:
    """One image a server handed back: the bytes it sent, decoded, and the type it claimed."""

    mime: str
    data: bytes

    @property
    def size(self) -> int:
        return len(self.data)


@dataclass(frozen=True)
class ToolResult:
    """A call's answer: text the model can read, the images worth showing, and whether it failed."""

    text: str
    is_error: bool
    images: tuple[ResultImage, ...] = ()


@dataclass(frozen=True)
class ServerStatus:
    """What a server turned out to be — including "it never started", with the reason."""

    name: str
    connected: bool
    version: str | None = None
    protocol: str | None = None
    capabilities: tuple[str, ...] = ()
    tools: int = 0
    problem: str | None = None


#: How many of a server's own stderr lines are kept, and how long the last one may be once it is
#: quoted inside a problem line. Both come from the failure this exists for, measured on this
#: machine on 2026-10-21 against the search server this build ships: eleven lines came down the
#: pipe, and the last one — 332 characters — was the whole diagnosis. Six slots is more than a
#: cause needs and few enough that a server which talks for hours cannot grow anything; 400
#: characters is that line plus headroom, and a traceback line longer than that is a path.
TAIL_LINES = 6
TAIL_LINE_CHARS = 400

#: How much of one stderr line is kept. A line is bounded by its newline, and a child is free not
#: to send one: a server that prints a minified page, a base64 screenshot or a progress bar to
#: stderr puts megabytes on a single line, and ``TAIL_LINES`` bounds how many lines are held, not
#: how big each may be. Eight kilobytes is more than any traceback measured on this machine and
#: less than anything a person can read on a card.
MAX_LINE_BYTES = 8192

#: How long ``start_server`` waits for the stderr reader to catch up before quoting it. The child
#: is gone by then and its lines are already in the OS pipe buffer, so this is a handoff, not a
#: poll: one second is two orders of magnitude more than the read takes and is paid only on a
#: start that already failed.
TAIL_JOIN_SECONDS = 1.0


class _StderrPipe:
    """A server's stderr, forwarded to the logger a line at a time.

    *(measured 2026-10-14 against the installed SDK, ``mcp 1.30.0``)* The parameter is
    annotated ``errlog: TextIO``, and the obvious reading of that — an object with a
    ``write`` method — is wrong. The SDK never writes to it: it passes the value straight
    to ``anyio.open_process``/``subprocess.Popen`` as ``stderr=``
    (``mcp/client/stdio/__init__.py:106``, ``mcp/os/win32/utilities.py:176``). Only a real
    file descriptor survives that, so this is an OS pipe: the child writes one end, a
    thread reads the other, and each line becomes a log record.

    A thread rather than ``loop.connect_read_pipe`` because the read must not depend on
    which event-loop policy uvicorn picked, and *daemon* because a child that refuses to
    die must not be able to hold the interpreter open at exit.

    Deliberately not the log file itself: ``setup_logging`` owns that file and rotates it,
    and a second writer would fight the rotation. Going through the logger is also what
    keeps the token scrubbing in force for anything a browser driver prints.

    It also keeps the last few lines, which is new (ADR-075): a server that died on the way
    up used to leave the panel with ``McpError: Connection closed`` and nothing else, while the
    reason sat in this pipe. Bounded the way ``voice/capture.py`` bounds ffmpeg's chatter — a
    server that talks for hours must not grow a buffer nobody reads — but keeping the *last*
    line rather than joining everything, because what it keeps is going on screen.
    """

    def __init__(self, server: str) -> None:
        self._server = server
        self._read_fd, self._write_fd = os.pipe()
        # The child has to be able to inherit the write end; on Windows that is a property
        # of the handle, not of the spawn call.
        os.set_inheritable(self._write_fd, True)
        # Written by the reader thread, read by the event loop. A deque append and a read of
        # its length are atomic under the GIL, which is all this needs: the two sides are never
        # asked to agree on a snapshot.
        self._tail: deque[str] = deque(maxlen=TAIL_LINES)
        # Every line, not just the ones still in the deque: the sentence the tail produces says
        # how many earlier lines a person can go and read, and that number is not six.
        self._seen = 0
        self._thread = threading.Thread(
            target=self._drain, name=f"maximus-mcp-stderr-{server}", daemon=True
        )
        self._thread.start()

    @property
    def child_fd(self) -> int:
        """The descriptor the child should write its stderr to."""
        return self._write_fd

    def hand_off(self) -> None:
        """Close our copy of the write end, once the child has its own.

        Without this the pipe can never report EOF — we would still be holding the end we
        handed away — and the reader thread would sit there for the life of the process.
        """
        if self._write_fd >= 0:
            os.close(self._write_fd)
            self._write_fd = -1

    def close(self) -> None:
        """Idempotent cleanup for a server that never came up."""
        self.hand_off()

    def wait_closed(self, timeout: float) -> None:
        """Wait up to ``timeout`` for the reader thread to reach EOF.

        Only needed by a caller that is about to read ``tail()``: closing the write end is what
        ends the read, and the last lines a child wrote are already in the OS pipe buffer, but
        nothing orders the reader thread against the caller. Without this the cause is usually
        there and sometimes missing, which is the worst possible property for a message whose
        whole job is to be read.
        """
        if self._thread is not threading.current_thread():
            self._thread.join(timeout)

    def tail(self) -> str:
        """The last thing this server said about itself, or "" if it said nothing.

        One line, because one line is what carries a cause: the measured failure this exists for
        is an eleven-line traceback whose last line — ``ModuleNotFoundError: No module named
        'mcp.server.fastmcp'. This is mcp 2.x, where FastMCP was renamed to MCPServer … or pin
        'mcp<2' to keep running v1 code`` — is both the diagnosis and the fix. The ten lines above
        it are file paths, and they are already in the log, which is what the sentence appended
        below points at.

        Scrubbed through ``SECRET_PATTERNS`` like everything else that reaches a screen
        (``registry.summarise_arguments``), because a third-party server prints its own
        environment on the way out more often than it should.
        """
        if not self._tail:
            return ""
        last = self._tail[-1].strip()
        for pattern in SECRET_PATTERNS:
            last = pattern.sub("[redacted]", last)
        if len(last) > TAIL_LINE_CHARS:
            last = f"{last[: TAIL_LINE_CHARS - 1]}…"
        if self._seen > 1:
            return f"{last} (its last line; {self._seen - 1} earlier line(s) went to the log)"
        return last

    def _drain(self) -> None:
        buffer = b""
        dropped = 0
        try:
            while True:
                chunk = os.read(self._read_fd, 4096)
                if not chunk:
                    break
                # Each line is cut at ``MAX_LINE_BYTES`` and the rest of it counted rather than
                # kept. It is still read, because a pipe that stops being drained blocks the child
                # that wrote to it, which looks exactly like a server that stopped answering.
                pieces = chunk.split(b"\n")
                for index, piece in enumerate(pieces):
                    room = MAX_LINE_BYTES - len(buffer)
                    if len(piece) > room:
                        buffer += piece[:room]
                        dropped += len(piece) - room
                    else:
                        buffer += piece
                    if index != len(pieces) - 1:
                        self._emit(buffer, dropped)
                        buffer, dropped = b"", 0
        except OSError:
            # The pipe closed under us. Whatever is still buffered is reported below.
            pass
        finally:
            if buffer.strip() or dropped:
                self._emit(buffer, dropped)
            with contextlib.suppress(OSError):
                os.close(self._read_fd)

    def _emit(self, raw: bytes, dropped: int = 0) -> None:
        text = raw.decode("utf-8", "replace").rstrip("\r")
        if dropped:
            # Said rather than left out, because the part that was cut is usually where the cause
            # sits: a line truncated at eight kilobytes is a line whose ending is not in what
            # follows, and the count says how much a person is missing when they go to the log.
            # The note goes *before* the kept text: ``tail()`` cuts a line at ``TAIL_LINE_CHARS``
            # on its way to a card, and a note at the end of an eight-kilobyte line never survives
            # that cut, while the beginning of the line — where a module name usually sits —
            # survives either way.
            text = f"[{dropped} more byte(s) on this line, not kept] {text}"
        if text.strip():
            log.warning("mcp[%s]: %s", self._server, text)
            # The log gets the line as it was written; the tail gets it stripped, because the
            # tail is the one that ends up inside a sentence on screen.
            self._seen += 1
            self._tail.append(text.strip())


def resolve_command(command: str) -> str | None:
    """The executable to actually run, or ``None`` with no guess.

    An absolute path that exists is used as written. Anything else goes through
    ``shutil.which``, which is the only thing on Windows that knows ``npx`` means
    ``npx.CMD``.
    """
    candidate = Path(command)
    if candidate.is_absolute() and candidate.is_file():
        return str(candidate)
    found = shutil.which(command)
    if found is None and sys.platform == "win32":
        found = shutil.which(f"{command}.cmd") or shutil.which(f"{command}.exe")
    return found


def child_environment(spec: ServerSpec) -> dict[str, str]:
    """The environment a server's process is started with.

    The SDK's own curated base — ``DEFAULT_INHERITED_ENV_VARS``, thirteen names on Windows
    with ``PATH`` and ``SYSTEMROOT`` among them — plus the variables *this server's own
    configuration* declares. Never
    ``os.environ``: a server added from the panel is third-party code, and inheriting the
    process environment handed it every ``MAXIMUS_*`` value and whatever the vendor variables
    held, so "I added a browser server" would also mean "I gave it my model credential".
    The comment at the call site used to claim the SDK *replaces* the child's environment
    when ``env`` is not ``None``, so merging ``os.environ`` was the only way to keep ``PATH``.
    Measured against mcp 1.30.0 that is not what it does — it merges onto
    ``get_default_environment()`` itself — so the merge bought nothing but the leak. The base
    is spelled out here anyway rather than left to the SDK's default, so the claim survives
    an SDK upgrade (ADR-052).

    One conditional name rode the base from ADR-182 until ADR-183: a bundle that staged a
    Playwright browser cache under ``tools\\ms-playwright`` got it named as
    ``PLAYWRIGHT_BROWSERS_PATH``, because the bundled ``google-search`` row was spawned by this
    process, went through no ``.cmd`` wrapper, and looked for a browser build the lock named in an
    account cache a freshly installed machine does not have. The server, the row and the bundled
    ``playwright`` were all retired on 2026-11-14, and nothing this process spawns as a stdio
    child needs a browser path named at it any more: the node tools that do carry that line
    inside their own ``.cmd`` files, and Maximus's own browser row is assembled by
    ``browser/discovery.py``, which passes ``--executable-path`` instead of an environment
    variable. The rule the conditional never bent still stands — never ``os.environ``, and a row
    that declares a variable itself wins, because ``spec.env`` is merged last.
    """
    base = dict(get_default_environment())
    return {**base, **spec.env}


def _human_size(count: int) -> str:
    """A byte count the model and the transcript can both read."""
    if count < 1024:
        return f"{count} B"
    if count < 1024 * 1024:
        return f"{count / 1024:.0f} KB"
    return f"{count / (1024 * 1024):.1f} MB"


def _result_parts(result: Any) -> tuple[str, tuple[ResultImage, ...]]:
    """Flatten a ``CallToolResult`` into text, and pull out the images worth showing.

    Measured: the browser server returns ``content: [text]``. Images and resources are reported
    as omitted rather than dropped without a trace — a model that sees an empty string will say
    "the page was blank", and that is a different sentence from "there was a picture I cannot
    show you".

    An image block is different from a resource block: it is the one thing a tool returns that
    the *person* can look at, so it is kept and handed to the window (ADR-070). The model still
    gets no pixels — it gets a sentence saying an image was shown, which is the honest version of
    "what did the screenshot say" and does not pretend a base64 blob in a tool result is a picture
    the engine can read. Every refusal to keep one names its own number, in the same shape as the
    attachment caps: a server that decides to return a 40 MB frame is refused by this build's
    ceiling, not by its own.
    """
    parts: list[str] = []
    images: list[ResultImage] = []
    for block in getattr(result, "content", None) or []:
        block_type = getattr(block, "type", None)
        if block_type == "text":
            parts.append(str(getattr(block, "text", "")))
            continue
        if block_type == "image":
            mime = str(getattr(block, "mimeType", "") or "image/unknown")
            raw = getattr(block, "data", None)
            if raw is None:
                # Checked before the decode, because ``str(None)`` is four base64 characters and
                # ``b64decode("None", validate=True)`` answers with three bytes of garbage
                # (measured 2026-10-21). A block that carried no data has to say that, or the
                # window paints a broken image from a server that returned nothing.
                parts.append(f"[{mime} image block carried no data]")
                continue
            try:
                data = base64.b64decode(str(raw), validate=True)
            except (ValueError, TypeError):
                parts.append(f"[{mime} image block carried base64 this build could not decode]")
                continue
            if len(data) > MAX_RESULT_IMAGE_BYTES:
                parts.append(
                    f"[{mime}, {_human_size(len(data))} — not shown: over this build's "
                    f"{_human_size(MAX_RESULT_IMAGE_BYTES)} image ceiling]"
                )
                continue
            if len(images) >= MAX_RESULT_IMAGES:
                parts.append(
                    f"[{mime}, {_human_size(len(data))} — not shown: this call already "
                    f"returned {MAX_RESULT_IMAGES} image(s)]"
                )
                continue
            kept = sum(image.size for image in images)
            if kept + len(data) > MAX_RESULT_IMAGE_TOTAL_BYTES:
                parts.append(
                    f"[{mime}, {_human_size(len(data))} — not shown: this call's pictures "
                    f"would pass this build's {_human_size(MAX_RESULT_IMAGE_TOTAL_BYTES)} "
                    "total for one result]"
                )
                continue
            images.append(ResultImage(mime=mime, data=data))
            parts.append(
                f"[{mime}, {_human_size(len(data))} — shown to the person in the conversation; "
                "the bytes are not in this result]"
            )
            continue
        parts.append(f"[{block_type or 'unknown'} content omitted]")
    if not parts:
        structured = getattr(result, "structuredContent", None)
        if structured is not None:
            parts.append(json.dumps(structured, ensure_ascii=False, default=str))
    return "\n".join(parts).strip(), tuple(images)


class GuardUnavailable(RuntimeError):
    """A server that asked for the kernel guard could not be given it, so it does not start.

    The refusal is the point. ADR-028's eighth property is that a delegated worker carries the
    orphan guard, and a worker that started *without* it would leave the sentence true in the
    documentation and false on the machine — the exact shape this repository calls a fake
    success. On POSIX, where there are no job objects, and on any platform where the kernel
    refuses the assignment, the worker does not run and the row says why.
    """


class _ListingTimeout(TimeoutError):
    """The handshake was answered and the tool listing was not.

    Both asks run under the same clock, and a plain ``TimeoutError`` cannot tell them apart on the
    way out — which would make a server that negotiated and then blocked in its own tool discovery
    be described as one that never started. The first sentence sends the person to the process
    launch; the second sends them to the server's own startup work. One class is what keeps the
    sentence attached to the clock that actually expired.
    """


def describe_start_failure(
    exc: Exception, connect_timeout_s: float, *, remote: bool = False
) -> str:
    """One sentence about a server that did not come up, in words a person can act on.

    What this produced before was ``TimeoutError:  — the server was not started``: a colon with
    nothing after it, because ``str()`` of the exception a slow start raises is empty. Measured on
    this machine on 2026-10-27, where ``uvx windows-mcp==0.8.8 serve`` spent 8.8 s installing 86
    packages and then missed the handshake window — the row was switched on, the row was real, and
    the only thing the log said about it was that a clock had run out. Which clock, and for how
    long, is exactly what makes the row fixable: the number says whether to wait, to switch to a
    build that ships the environment, or to start it once while watching so the download happens
    in front of the person rather than inside the window.

    A timeout therefore names what was waited for and how long it was waited for. Any other
    exception keeps its class name and its own words, and keeps them without a bare colon when it
    has no words of its own.

    ``remote`` is the other half of the same care. For an endpoint there is no process, so "the
    server was not started" is a sentence about a thing that was never going to happen, and the
    uvx-download explanation — the one that made the stdio timeout fixable — would send the reader
    off to look for a package that does not exist.
    """
    outcome = "the endpoint was not connected" if remote else "the server was not started"
    if isinstance(exc, _ListingTimeout):
        return (
            f"it answered the handshake and then did not list its tools within "
            f"{connect_timeout_s:.0f}s — {outcome}. Its own tool discovery is "
            "what ran out of clock; it answered the handshake and stopped answering after it."
        )
    if isinstance(exc, TimeoutError):
        if remote:
            return (
                f"it did not answer the MCP handshake within {connect_timeout_s:.0f}s — "
                f"{outcome}. The address answered the connection and the server behind it did not "
                "complete the handshake; check the path and whether that service is running."
            )
        return (
            f"it did not answer the MCP handshake within {connect_timeout_s:.0f}s — {outcome}. "
            "A first run through uvx downloads the package before it answers, "
            "and that download is what usually spends the window."
        )
    # An anyio task group reports what its children raised as a group, and for a failed connection
    # the group holds exactly one thing: ``ExceptionGroup('unhandled errors in a TaskGroup',
    # [ConnectError('All connection attempts failed')])`` is what the streamable-http transport
    # answers with. The group is a wrapper around the sentence, not the sentence, so the leaf is
    # what a person reads. Measured against mcp 1.30.0 on 2026-11-01.
    leaf: BaseException = exc
    while isinstance(leaf, BaseExceptionGroup) and leaf.exceptions:
        leaf = leaf.exceptions[0]
    message = str(leaf).strip()
    reason = f"{type(leaf).__name__}: {message}" if message else type(leaf).__name__
    # There used to be two more lines here that recomputed `reason` from `exc` again, silently
    # undoing the unwrap two lines above them: an unreachable half, and the reason the missing
    # grouped-exception test survived. The group's own text — "unhandled errors in a TaskGroup
    # (1 sub-exception)" — is the wrapper, and the rule just stated is that the wrapper is not
    # the sentence.
    return f"{reason} — {outcome}"


@dataclass
class _Transport:
    """One connected server's transport, and the task that owns the scopes wrapped around it.

    The task is not a convenience, and it is not the owner task of ``mcp/lifecycle.py``.
    ``stdio_client`` is an anyio context manager: entering it opens a cancel scope that anyio
    ties to the entering task *and* requires to be exited last-opened-first. With every server's
    scopes open on one shared task they nest, so closing the first-opened server while a later
    one is still open is illegal. Measured on this machine on 2026-10-20 with the browser and the
    desktop server both connected: restarting the browser one raised "Attempted to exit a cancel
    scope that isn't the current task's current cancel scope" out of the SDK's own cleanup, the
    tool-server owner task died with it, and the restart's own answer never arrived — the caller
    waited 45 seconds for a reply that could not. One task per server means no two servers'
    scopes are nested, and any one of them can be closed without touching the others.
    """

    #: Runs ``_run_transport``: enters the scopes, answers the readiness future, parks, exits.
    task: asyncio.Task[None]
    #: Set by ``close_server`` to ask that task to exit what it entered.
    stop: asyncio.Event


class McpHub:
    """Starts the enabled servers, keeps their sessions, and closes them on shutdown."""

    def __init__(
        self,
        specs: Sequence[ServerSpec],
        *,
        connect_timeout_s: float = 30.0,
        call_timeout_s: float = 60.0,
        limits: Mapping[str, ServerLimits] | None = None,
        call_timeout_overrides: Mapping[str, float] | None = None,
        keepalive_s: float | None = 30.0,
    ) -> None:
        self._specs = list(specs)
        self._connect_timeout_s = connect_timeout_s
        self._call_timeout_s = call_timeout_s
        #: How often a *connected* server is asked for a base-protocol ping while the transport
        #: task parks. The park used to be unwatched: a stdio child that dies on its own — killed,
        #: crashed, reaped — leaves the SDK's task parked on its dead pipe forever, and the SDK
        #: watches nothing either (measured against mcp 1.30.0, mcp/client/stdio/__init__.py
        #: 182-194: the body past the spawn is a bare ``yield``). ``None`` disables the probe.
        self._keepalive_s = keepalive_s
        #: A per-server wall clock, for the one server this build refuses to let inherit the
        #: shared one. ADR-028: "It does not inherit [mcp]'s values: a limit set for a browser is
        #: not a limit for a shell." The delegation worker's number comes from
        #: ``[delegation].timeout_s`` and is handed in here rather than read from a second place,
        #: so ``[mcp].call_timeout_s`` stays exactly what it always was for every other row.
        self._call_timeout_overrides: dict[str, float] = dict(call_timeout_overrides or {})
        self._sessions: dict[str, ClientSession] = {}
        #: How often each server may be called, as its row says (ADR-091). A row that asks for
        #: nothing has no entry here at all, so an unlimited server pays no gate and no queue.
        self._gates: dict[str, CallGate] = {
            name: CallGate(asked)
            for name, asked in sorted((limits or {}).items())
            if not asked.off
        }
        #: Insertion order is the order the servers were opened, which ``shutdown()`` still
        #: walks in reverse — see ``_Transport`` for why that order no longer decides anything.
        self._transports: dict[str, _Transport] = {}
        #: Names whose start has spawned but not finished handshaking. The refusal below tests
        #: ``_transports``, and that entry only exists once the handshake *answers* — so two
        #: overlapping starts of one name both passed the guard, spawned two children, and the
        #: second assignment orphaned the first with no reachable handle: the exact failure the
        #: refusal's own comment says it exists to prevent. Today every caller goes through the
        #: single-owner queue in ``mcp/lifecycle.py``, which serialises starts on its own; this
        #: ledger is the hub enforcing its own rule rather than trusting its caller.
        self._starting: set[str] = set()
        self._pipes: dict[str, _StderrPipe] = {}
        self._advertised: dict[str, tuple[Any, ...]] = {}
        self._statuses: dict[str, ServerStatus] = {}
        #: The spec each connected server came from, so ``mcp/lifecycle.py`` can restart one
        #: with the same command line — or report which one it was started with.
        self._specs_by_name: dict[str, ServerSpec] = {spec.name: spec for spec in self._specs}
        #: The kill-on-close job, created the first time a server asks for one (``kernel_guard``).
        #: One per hub, because the guarantee is about *this process* holding a handle: the kernel
        #: ends the members when the last handle closes, and this process is the only holder.
        self._job: KillOnCloseJob | None = None

    # --------------------------------------------------------------------- lifecycle

    async def start(self) -> tuple[str, ...]:
        """Connect every enabled server. Returns the problems; never raises.

        A server that will not start is a problem line, not a dead process: the assistant
        still answers, the other servers still offer their tools, and the user reads why
        one is missing instead of inferring it from an absent tool.
        """
        problems: list[str] = []
        for spec in self._specs:
            problem = await self.start_server(spec)
            if problem:
                problems.append(problem)
        return tuple(problems)

    async def start_server(self, spec: ServerSpec) -> str:
        """Connect one server and keep its session. Returns "" or the problem line.

        Public because ``mcp/lifecycle.py`` restarts one server at a time — to change its
        command line, or to start a server the user just added — without disturbing the others.
        The task-bound rule still applies to it, in the shape ``_Transport`` gives it: the scopes
        around one server's transport are entered and exited on a task of their own, which the
        owner task starts and joins and no socket ever touches.

        Two refusals come before anything is spawned, and both are about a process that would
        otherwise be started and then lose the only reference that could close it.
        """
        if spec.name in self._transports:
            # A command line handed to a name that already has a session. Assigning the new
            # transport over the old one drops the only handle on the task that entered the first
            # server's scopes and holds its child: ``close_server`` and ``shutdown`` look the name
            # up in that same dict, so nothing downstream could close the first process, and it
            # would outlive every control the panel has until this one exits. The control that
            # means "change this server" is a restart, which closes before it opens.
            problem = (
                f"{spec.name}: a session was already open for this name, so it was not started "
                "again — restart it to change its command line"
            )
            log.warning("mcp: %s", problem)
            return problem
        if spec.name in self._starting:
            # The same rule one handshake earlier. The refusal above can only see started
            # servers; a second start that arrives while the first is still handshaking would
            # have passed it, and the second assignment to ``_transports`` would have dropped
            # the only handle on the first child.
            problem = (
                f"{spec.name}: a start for this name was already in flight, so it was not "
                "started a second time — restart it to change its command line"
            )
            log.warning("mcp: %s", problem)
            return problem

        remote = spec.transport == "streamable-http"
        if remote:
            # The address is checked again here, at the same door every server comes through, for
            # the same reason the pin rule is checked here: discovery and the store saw the file as
            # it was, and a definition edited by hand since then has passed through neither. A
            # cleartext URL to a remote host is refused before a request leaves this machine, not
            # after.
            refusal = url_problem(spec.url) or headers_problem(spec.headers)
            if refusal is not None:
                refusal = f"{spec.name}: {refusal}"
                self._statuses[spec.name] = ServerStatus(
                    name=spec.name, connected=False, problem=refusal
                )
                log.error("mcp: %s", refusal)
                return refusal

        unpinned = pin_problem(spec)
        if unpinned is not None:
            # Checked here as well as in ``discover()`` because this is the one door every server
            # comes through. Discovery only sees the file as it was at startup: a definition can
            # be edited by hand afterwards, and the panel can start it in the same session
            # without discovery running again. A floating version moves the tool list the
            # permission table is written against, which is why ADR-022's rule is about starting.
            self._statuses[spec.name] = ServerStatus(
                name=spec.name, connected=False, problem=unpinned
            )
            log.error("mcp: %s", unpinned)
            return unpinned

        # The two checks that exist because a stdio server is a *program on this machine* — the
        # bundle's version, and whether the command is there at all — have nothing to look at for an
        # endpoint, and running them would report a remote row as a missing command.
        executable = ""
        if not remote:
            stale = bundled_version_problem(spec.name, spec.command, required_version(spec.name))
            if stale is not None:
                # The other half of the same rule, and the half that used to be missing. A
                # bundled row has no package name in its command line, so `pin_problem` has
                # nothing to read in it — the path is the pin. `bundled_server()` refuses to
                # *choose* such a line out of a bundle carrying the wrong version, but a row
                # that was already written and whose bundle was then updated under it met no
                # check at all: it started whatever the folder held, which is a tool list this
                # build never classified. Checked here, at the same door every server comes
                # through, so a hand-edited file and a panel click meet one rule.
                self._statuses[spec.name] = ServerStatus(
                    name=spec.name, connected=False, problem=stale
                )
                log.error("mcp: %s", stale)
                return stale

            resolved = resolve_command(spec.command)
            if resolved is None:
                problem = (
                    f"{spec.name}: command {spec.command!r} was not found on this machine — "
                    "the server was not started"
                )
                self._statuses[spec.name] = ServerStatus(
                    name=spec.name, connected=False, problem=problem
                )
                log.error("mcp: %s", problem)
                return problem
            executable = resolved

        pipe = None if remote else _StderrPipe(spec.name)
        loop = asyncio.get_running_loop()
        ready: asyncio.Future[tuple[ClientSession, Any, list[Any]]] = loop.create_future()
        stop = asyncio.Event()
        transport = _Transport(
            task=asyncio.create_task(
                self._run_transport(spec, executable, pipe, ready, stop),
                name=f"maximus-mcp-{spec.name}",
            ),
            stop=stop,
        )
        self._starting.add(spec.name)
        try:
            session, info, tools = await ready
        except asyncio.CancelledError:
            # Whoever asked for this server gave up while it was still shaking hands, and the
            # transport task does not know that: it would finish connecting, park, and hold a
            # child process that nothing has a reference to — ``_transports`` never got the entry,
            # so no later close or shutdown could find it. This is reachable from the outside:
            # ``lifecycle.shutdown()`` cancels the owner task when a close does not answer, and a
            # server that was mid-handshake when that happened was orphaned by it. Telling that
            # task to stop is the only way this child is reaped by the code that started it, and
            # the wait is for its own cleanup, which is the only code holding the subprocess
            # handle (ADR-064).
            transport.stop.set()
            transport.task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await transport.task
            # The pipe was never stored in ``_pipes`` either, so this is the only call that will
            # ever close our end of it. Idempotent, and a no-op when the transport got far enough
            # to hand the write end to the child. An endpoint has no child and therefore no pipe.
            if pipe is not None:
                pipe.close()
            raise
        except Exception as exc:
            problem = (
                f"{spec.name}: "
                f"{describe_start_failure(exc, self._connect_timeout_s, remote=remote)}"
            )
            if pipe is not None:
                # The transport task closed the pipe before answering the future with this
                # exception, so the read has ended and the child's own words are in the buffer; the
                # join is what makes reading them ordered rather than probable.
                await asyncio.to_thread(pipe.wait_closed, TAIL_JOIN_SECONDS)
                cause = pipe.tail()
                if cause:
                    problem = f"{problem}. What it said before it died: {cause}"
            self._statuses[spec.name] = ServerStatus(
                name=spec.name, connected=False, problem=problem
            )
            log.error("mcp: %s", problem)
            return problem
        finally:
            # Every way out of the wait — the answer, a failure, a give-up — ends the flight.
            # A name left in this ledger reads as "still starting" forever, and the next honest
            # restart of a server whose start had once failed would be refused by its own past.
            self._starting.discard(spec.name)

        self._transports[spec.name] = transport
        self._sessions[spec.name] = session
        if pipe is not None:
            self._pipes[spec.name] = pipe
        self._advertised[spec.name] = tuple(tools)
        self._specs_by_name[spec.name] = spec
        self._statuses[spec.name] = ServerStatus(
            name=spec.name,
            connected=True,
            version=getattr(info.serverInfo, "version", None),
            protocol=info.protocolVersion,
            capabilities=tuple(
                name
                for name in ("tools", "resources", "prompts", "logging", "completion")
                if getattr(info.capabilities, name, None) is not None
            ),
            tools=len(tools),
        )
        log.info(
            "mcp: %s connected (%s %s, protocol %s, %d tool(s))",
            spec.name,
            info.serverInfo.name,
            info.serverInfo.version,
            info.protocolVersion,
            len(tools),
        )
        return ""

    async def _run_transport(
        self,
        spec: ServerSpec,
        executable: str,
        pipe: _StderrPipe | None,
        ready: asyncio.Future[tuple[ClientSession, Any, list[Any]]],
        stop: asyncio.Event,
    ) -> None:
        """Enter one server's transport, report what it answered, park, and close it.

        Every line of this runs on one task, which is what anyio asks of the cancel scopes
        ``stdio_client`` opens — and what makes closing *this* server legal while another one is
        still connected, which the shared-task shape could not do (``_Transport``). The task
        finishes when ``close_server`` sets ``stop``; a start that fails answers the readiness
        future with the exception instead of a session, and the caller turns it into a problem
        line.

        ``streamable_http_client`` is an anyio context manager in the same shape, so the branch is
        two lines at the top and everything after it — the session, the bounded handshake, the
        bounded listing, the park, the reverse-order close — is one path for both transports. That
        is the reason there is one method rather than two: the rules that make a stdio server safe
        to start are mostly rules about what happens *after* the transport opens, and a second
        copy of them for the second transport is a second place for one of them to go missing.
        """
        stack: Any = None
        session_cm: Any = None
        http_client: httpx.AsyncClient | None = None
        # (ADR-179 audit) What a *cancelled* spawn still owes: the child list snapshotted just
        # before the SDK is asked to spawn, and a flag saying the SDK never handed its process
        # object back. While that flag stands the child belongs to nobody — not this build, which
        # has never seen it, and not the SDK, whose own cleanup lives inside the ``__aenter__``
        # frames the cancellation did not finish. ``_reap_cancelled_spawn`` is that debt.
        before: frozenset[int] = frozenset()
        mid_spawn = False
        try:
            if spec.transport == "streamable-http":
                # The SDK closes an httpx client it created itself and deliberately leaves one it
                # was handed, so this build creates it and this task closes it. The client is what
                # carries the request headers, and a client that outlives its session is a live
                # credential with nothing holding it.
                http_client = create_mcp_http_client(headers=dict(spec.headers) or None)
                stack = streamable_http_client(spec.url, http_client=http_client)
                read, write, _session_id = await stack.__aenter__()
            else:
                # ``start_server`` allocates a stderr pipe for every stdio spec and none for an
                # endpoint, so a stdio transport reaching here without one is a caller that skipped
                # that door. Asserting it keeps the invariant in the code rather than in a comment.
                assert pipe is not None
                params = StdioServerParameters(
                    command=executable,
                    args=list(spec.args),
                    # Curated base plus this server's own declared variables — not os.environ
                    # (child_environment, and ADR-052 for what that used to be).
                    env=child_environment(spec),
                    # ``""`` means "wherever this process was", which is what every server this
                    # build started before delegation existed, and it stays that way for them. A
                    # resolved directory goes to the spawn as an absolute path: the child starts
                    # there because the operating system put it there, not because this build
                    # compared a string (ADR-028's third property).
                    cwd=spec.cwd or None,
                )
                # The SDK's annotation asks for a TextIO; what it does with the value is
                # pass it to subprocess as `stderr=` (see _StderrPipe). A descriptor is the
                # only thing that works, and this is the one place that mismatch surfaces.
                stack = stdio_client(params, errlog=pipe.child_fd)  # type: ignore[arg-type]
                # Taken *before* the spawn enters, because the process list is the only way to tell
                # "a child of mine" from "the child I just started" — the SDK keeps the process
                # object inside its own context manager. It is taken for *every* stdio spec now,
                # not only a guarded one: the same snapshot is what lets a cancelled start find
                # the child it already started (ADR-179 audit — a ``CancelledError`` landing
                # between the spawn and ``__aenter__`` returning left that child running while
                # nothing owned it, because the ``stack.__aexit__`` a cancel handler attempts
                # cleans nothing on a manager that never entered).
                before = child_pids(os.getpid())
                mid_spawn = True
                read, write = await stack.__aenter__()
                mid_spawn = False
                if spec.kernel_guard:
                    self._protect_child(spec, before)
                pipe.hand_off()
            session_cm = ClientSession(read, write)
            session = await session_cm.__aenter__()
            # initialize() is where the protocol is negotiated; the answer is the only
            # place the server's own name, version and capability list exist.
            info = await asyncio.wait_for(
                session.initialize(), timeout=self._connect_timeout_s
            )
            # Bounded with the same clock as `initialize()`, and for the same reason. The SDK gives
            # `list_tools()` no timeout of its own — both of `ClientSession`'s timeout knobs default
            # to `None` in mcp 1.30.0 — so a server that answers the handshake and then goes quiet
            # would park this `await` forever. That is not a slow server: `start_all` waits on this
            # task, so the sidecar never finishes booting, and every later connection change is
            # queued behind the same owner task, so every panel switch and stop hangs too.
            # Re-raised as its own class rather than left a bare `TimeoutError`: the two asks share
            # a clock, and the sentence the person reads has to name the one that ran out.
            try:
                listing = await asyncio.wait_for(
                    session.list_tools(), timeout=self._connect_timeout_s
                )
            except TimeoutError as exc:
                raise _ListingTimeout(f"{spec.name}: the tool listing did not answer") from exc
            tools = list(getattr(listing, "tools", None) or [])
            ready.set_result((session, info, tools))
            # Parked here for the life of the session, with this server's scopes open on this
            # task and no other server's scopes nested inside them — but the park now *watches*
            # for the life to end. A stdio child killed from outside this build leaves no event
            # this task can see: the pipe is dead, the SDK is not watching (the yield above is
            # still yielding), and nothing downstream ever rechecks ``connected``. The only
            # portable probe there is on a live session is its own base-protocol ping, which the
            # spec requires every server to answer, so the park asks for one on a timer and a
            # missed pong ends the session as a dropped connection rather than as a permanent
            # pretence.
            probe_failure: str | None = None
            while True:
                try:
                    if self._keepalive_s is None:
                        await stop.wait()
                    else:
                        await asyncio.wait_for(stop.wait(), timeout=self._keepalive_s)
                    break
                except TimeoutError:
                    pass
                try:
                    await asyncio.wait_for(session.send_ping(), timeout=self._connect_timeout_s)
                except Exception:
                    probe_failure = "stopped answering between calls"
                    break
            # The close runs here for the same reason the open did. A close that raises is
            # reported and does not stop the other half from being closed.
            try:
                await session_cm.__aexit__(None, None, None)
            except Exception:  # pragma: no cover - the transport close below is the real cleanup
                log.debug("mcp: %s session close reported %s", spec.name, "an error", exc_info=True)
            try:
                await stack.__aexit__(None, None, None)
            except Exception:
                log.warning("mcp: could not close %s cleanly", spec.name, exc_info=True)
            if http_client is not None:
                with contextlib.suppress(Exception):
                    await http_client.aclose()
            if probe_failure is not None:
                # Nobody asked for this close, so nobody is going to run ``close_server`` and
                # take the ledger with it. ``_note_dropped`` is that ledger, applied from the
                # only task that can be here: it cannot call ``close_server`` itself, because
                # that method would await this very task.
                self._note_dropped(
                    spec.name,
                    f"the server {probe_failure} — the connection was closed instead of "
                    "pretending",
                )
        except asyncio.CancelledError:
            if not stop.is_set():
                # A cancellation this build did not ask for, which for a remote server means the
                # transport died under its own cancel scope. Every path this build uses to stop a
                # server sets ``stop`` first — ``close_server``, ``shutdown``, and the
                # caller-gave-up branch of ``start_server`` — so a ``CancelledError`` with ``stop``
                # still unset did not come from this build.
                #
                # Measured against mcp 1.30.0 on 2026-11-01, dialling a loopback port with nothing
                # behind it: ``initialize()`` raises ``CancelledError('Cancelled via cancel scope
                # …')`` and the actual reason — ``ConnectError('All connection attempts failed')`` —
                # only surfaces from the transport's own exit, wrapped in an ExceptionGroup.
                # Re-raising the cancellation would answer the panel with a cancellation nobody
                # asked for and lose the reason entirely, so the scopes are exited, whatever they
                # report becomes the answer, and the caller turns it into a problem line like any
                # other failed start.
                cause: BaseException | None = None
                if session_cm is not None:
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        await session_cm.__aexit__(None, None, None)
                if stack is not None:
                    try:
                        await stack.__aexit__(None, None, None)
                    except Exception as exc:
                        cause = exc
                if http_client is not None:
                    with contextlib.suppress(Exception, asyncio.CancelledError):
                        await http_client.aclose()
                if mid_spawn:
                    # The cancellation landed inside the spawn's window, so the ``__aexit__``
                    # attempt above cleaned nothing — the manager never entered. The child it
                    # had already started is nobody's unless this handler reaps it here.
                    await self._reap_cancelled_spawn(spec, before)
                if pipe is not None:
                    pipe.close()
                if not ready.done():
                    ready.set_exception(
                        cause or ConnectionError(f"{spec.name}: the connection closed")
                    )
                else:
                    # The cancellation arrived after this server had *connected*. The scopes are
                    # exited above, the child (if there was one) is gone with them, and the
                    # session object this hub is still holding is closed — but the ledger still
                    # says ``connected=True``, the panel still shows the row green, ``surface()``
                    # still advertises its tools to every reconnecting window, and a call into
                    # the closed session would fail while being reported as live.
                    self._note_dropped(
                        spec.name,
                        "the connection closed unexpectedly (the transport ended under its own "
                        "cancel scope, not at this build's request)",
                    )
                return
            # Cancelled rather than failed, which the block below cannot see: ``CancelledError`` is
            # a ``BaseException``, so an ``except Exception`` written for a broken server does not
            # cover a caller that gave up. The scopes still have to be exited, and only this task
            # may exit them — they are task-bound, and this is the task that entered them. Leaving
            # them open is how a tool server outlives the process that started it (ADR-064), and
            # the cancellation goes back out whether or not the cleanup was quiet.
            if session_cm is not None:
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await session_cm.__aexit__(None, None, None)
            if stack is not None:
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await stack.__aexit__(None, None, None)
            if http_client is not None:
                # The transport was entered on this task, so this task is the only one allowed to
                # put it away — and the client is the half the SDK does not own.
                with contextlib.suppress(Exception, asyncio.CancelledError):
                    await http_client.aclose()
            if mid_spawn:
                # The give-up landed while ``__aenter__`` was still in flight: the child is
                # already running and the context manager has never handed over anything to
                # close. Reap what the spawn had started before the cancellation goes back out
                # to the caller that gave up (ADR-179 audit).
                await self._reap_cancelled_spawn(spec, before)
            if pipe is not None:
                pipe.close()
            raise
        except Exception as exc:
            if not ready.done():
                # The start never finished. Close in the reverse of the order the scopes were
                # entered, on the only task that is allowed to, and hand the exception over.
                if session_cm is not None:  # pragma: no cover - a session that opened, then failed
                    with contextlib.suppress(Exception):
                        await session_cm.__aexit__(None, None, None)
                if stack is not None:
                    with contextlib.suppress(Exception):
                        await stack.__aexit__(None, None, None)
                if http_client is not None:
                    with contextlib.suppress(Exception):
                        await http_client.aclose()
                # A server that never came up must not leave a reader thread parked on a
                # pipe nobody is writing to. Closing our write end is what ends the read.
                if pipe is not None:
                    pipe.close()
                ready.set_exception(exc)
            # else: the session was open and its close raised. The two blocks above already
            # said which half did not go quietly; a task that dies after answering is not a
            # second answer.
        finally:
            if not ready.done():
                # Cancelled between entering and answering: the caller must not wait forever.
                ready.cancel()

    async def _reap_cancelled_spawn(self, spec: ServerSpec, before: frozenset[int]) -> None:
        """Kill a child ``stdio_client`` had spawned when its ``__aenter__`` was cancelled.

        The diff against the snapshot is the mechanism and the exe name is the identity — the
        same pair ``_protect_child`` runs, for the same reason: without the name check this
        would kill *any* child that happened to start inside the window, including one another
        subsystem of this process owns. The SDK's own cleanup for that child runs inside the
        frames of ``__aenter__``, which a cancellation after the spawn never finishes, and
        ``__aexit__`` on a manager that never entered cleans nothing — so between that
        cancellation and process exit, this diff is the only owner the child has (ADR-179
        audit).

        ``process_guard.kill_process_tree`` has no twin here because it takes a handle and
        there is none — a pid is all the process list yields — so the tree kill is spelled
        out in the pattern that method uses: ``/T`` so a batch row's ``cmd.exe`` wrapper takes
        the real program with it, ``/F`` because a child that will never be talked to has
        nothing to save. A pid that died in the meantime answers an error code, which is
        success wearing a different face. The residual bound is the one ``_protect_child``
        documents: a batch row matches on the launcher name.
        """
        processes = child_processes(os.getpid())
        for pid, name in sorted(processes.items()):
            if pid in before or not child_matches_command(name, spec.command):
                continue
            log.warning(
                "mcp: %s was cancelled mid-spawn; killing the child it had already started "
                "(pid %s, %s)",
                spec.name,
                pid,
                name,
            )
            try:
                killer = await asyncio.create_subprocess_exec(
                    "taskkill",
                    "/PID",
                    str(pid),
                    "/T",
                    "/F",
                    stdout=asyncio.subprocess.DEVNULL,
                    stderr=asyncio.subprocess.DEVNULL,
                )
                await asyncio.wait_for(killer.wait(), timeout=5.0)
            except (OSError, TimeoutError):
                # Nothing else in this build can reach that pid, and the line above has already
                # named it: saying so once here is the whole ledger.
                log.warning("mcp: the orphaned child %s of %s was not killed", pid, spec.name)

    def _protect_child(self, spec: ServerSpec, before: frozenset[int]) -> tuple[int, ...]:
        """Put the child that was just spawned into a kill-on-close job, or refuse the server.

        Called on the transport task, immediately after the SDK's spawn. The SDK keeps the
        process object inside its own context manager, so the pid is found from the process
        list: every child of this process that was not there a moment ago — and of those, only
        the ones whose exe name can belong to this spec's command.

        Raising is the only honest answer to a failure. A worker that runs unprotected is a
        capability whose one kernel-level guarantee became a sentence in a document, and this
        repository's rule about that is that it fails loudly.

        The pids it took are returned, because "a child was protected" and "*this* child was
        protected" are different claims and the caller is the one that knows which one it started.
        """
        fresh = self._job is None
        if self._job is None:
            job = create_kill_on_close_job(f"maximus-{spec.name}")
            if job is None:
                raise GuardUnavailable(
                    "this platform offers no kill-on-close job object, so nothing can promise "
                    f"that {spec.name} dies with this process — the worker was not started"
                )
            self._job = job
        # The pid-diff is the mechanism; the exe name is the identity. Without the name check
        # this guard passed on *any* child that happened to be new inside the window: the shell
        # service runs ``powershell.exe`` checks on executor threads, a skills fetch runs ``git``,
        # and an unrelated child satisfying the check would have (a) filed the log line below
        # about a process that was not the worker and (b) put that innocent child into a job
        # this hub closes, while the worker ran unguarded. A candidate has to carry the
        # command's name — and a pid reused from a dead child that sits in ``before`` is now a
        # refusal rather than a silent skip, which is this module's rule for a guard that
        # cannot see its subject. The residual bound is the batch wrapper: CreateProcess runs a
        # ``.cmd`` row by starting ``cmd.exe``, so a batch row still matches on the launcher
        # name (``child_matches_command``).
        processes = child_processes(os.getpid())
        added = tuple(
            pid
            for pid, name in sorted(processes.items())
            if pid not in before
            and child_matches_command(name, spec.command)
            and self._job.add(pid)
        )
        if not added:
            # Nothing that can be *identified as this spec's* child was found, so nothing is
            # being held — and a handle with no member behind it is a handle that outlives the
            # refusal. Only when *this* call made the job: an earlier server's child is inside
            # it, and closing the handle would end that process on the way to refusing this one.
            if fresh:
                self._job.close()
                self._job = None
            raise GuardUnavailable(
                "the worker process was started but could not be found to protect it, so it "
                "was not kept"
            )
        log.info(
            "guard: %s (pid %s) is inside job %s — if this process dies, the kernel ends it",
            spec.name,
            ", ".join(str(pid) for pid in added),
            self._job.name,
        )
        return tuple(sorted(added))

    def _note_dropped(self, name: str, problem: str) -> None:
        """Record that a connected server went away by itself, and make every answer agree.

        The same ledger ``close_server`` keeps — transport out, session out, advertised list
        out, pipe closed, status no longer ``connected`` — applied without the polite half:
        nobody asked for this close, so nobody calls ``close_server``, and the task that owns
        the scopes cannot call it on its own server (the method would await that same task).
        Everything that reads the hub afterwards — the panel, ``ToolStack.surface()`` to a
        reconnecting window, ``browser/stop.py`` deciding whether a cancelled turn still has a
        browser to close — then reads the death instead of a green row and a dead pipe.
        """
        self._transports.pop(name, None)
        self._sessions.pop(name, None)
        self._advertised.pop(name, None)
        pipe = self._pipes.pop(name, None)
        if pipe is not None:
            with contextlib.suppress(Exception):
                pipe.close()
        status = self._statuses.get(name)
        if status is not None and status.connected:
            self._statuses[name] = replace(
                status, connected=False, tools=0, problem=f"dropped: {problem}"
            )
        log.warning("mcp: %s: %s", name, problem)

    async def close_server(self, name: str, *, reason: str = "") -> bool:
        """Close one server's session and transport. Idempotent; returns whether one was open.

        The reason matters because "closed because this process is exiting" and "closed because
        you turned it off" are two different sentences, and the second one is the one a person
        reading the panel needs.

        Asking is a handshake, not a cancel: ``stop`` tells the task that entered this server's
        scopes to exit them, and the wait is for that task to finish. It is unbounded for the
        reason ADR-064 left the close unbounded — the SDK's cleanup is the only code holding the
        subprocess handle, and abandoning it mid-way is how a tool server outlives the process
        that started it.
        """
        transport = self._transports.pop(name, None)
        was_open = transport is not None
        if transport is not None:
            transport.stop.set()
            with contextlib.suppress(asyncio.CancelledError):
                await transport.task
        self._sessions.pop(name, None)
        # The child is gone, so its end of the stderr pipe is closed and the reader thread
        # will see EOF on its own; closing ours is what makes that prompt rather than
        # dependent on the thread being scheduled.
        pipe = self._pipes.pop(name, None)
        if pipe is not None:
            pipe.close()
        self._advertised.pop(name, None)
        # A closed session is not a connected server. Measured on this machine (the gate
        # probe): before this line, ``connected`` still named every server after shutdown,
        # so anything that asked the hub afterwards — a late ``session.hello``, a report, a
        # test — was told a browser was open when the process had just closed one.
        status = self._statuses.get(name)
        if status is not None and status.connected:
            self._statuses[name] = replace(
                status, connected=False, tools=0, problem=reason or "closed"
            )
        return was_open

    async def shutdown(self) -> None:
        """Close every session, last opened first. Idempotent, and never raises into a shutdown.

        The order used to be the whole argument. When one task held every transport, the scopes
        nested in the order the servers started and anyio required them to be exited in the
        opposite order — closing them by name broke that the day a second server appeared, and
        ADR-064 fixed the shutdown by walking ``reversed``. That fix is still here, but it is no
        longer what makes the shutdown legal: each transport now owns a task (``_Transport``), so
        nothing is nested and a single server can be closed in the middle of a restart. The order
        is kept because last-opened-first is still the least surprising thing to watch in a log,
        and because a shutdown that closes the browser before the desktop server it was driving
        reads wrong even when nothing requires it.
        """
        stragglers = [name for name in sorted(self._statuses) if name not in self._transports]
        for name in [*reversed(list(self._transports)), *stragglers]:
            await self.close_server(name, reason="closed when this process shut down")
        # Last, and only after every polite close has had its turn. Closing the handle is what
        # triggers the kill, so anything still inside is a child that did not answer a session
        # close — which is exactly what this is for.
        if self._job is not None:
            self._job.close()
            self._job = None
        log.info("mcp: all servers closed")

    # ------------------------------------------------------------------------ calls

    def set_limits(self, server: str, limits: ServerLimits) -> None:
        """Move one server's rate limits, live (ADR-091).

        No session is touched, so this does not go through the owner queue that every change to a
        *connection* goes through: a gate is a number and a queue of callers, not a subprocess. A
        call already in flight keeps the gate it was queued on even when the row is switched off
        mid-call, because the gate object it holds is what gives its slot back.
        """
        if limits.off:
            gate = self._gates.pop(server, None)
            if gate is not None:
                log.info(
                    "mcp: %s is no longer throttled (%d call(s) still queued behind it)",
                    server,
                    gate.waiting,
                )
            return
        gate = self._gates.get(server)
        if gate is None:
            self._gates[server] = CallGate(limits)
        else:
            gate.configure(limits)
        log.info("mcp: %s is limited to %s", server, limits.describe())

    def limits_for(self, server: str) -> ServerLimits:
        """What one server's gate currently says. Unlimited, answered, for a server with no gate."""
        gate = self._gates.get(server)
        return gate.limits if gate is not None else ServerLimits()

    async def call(
        self, server: str, remote_name: str, arguments: dict[str, Any]
    ) -> ToolResult:
        """Run one tool call, bounded by a timeout in both directions.

        The SDK's own ``read_timeout_seconds`` bounds waiting for a response; the outer
        ``wait_for`` bounds a transport that has stopped making progress at all. A hung
        browser must not be able to hold a turn open forever.

        What that bound does NOT claim, said because the audit of 2026-11-12 asked for the
        honesty-half of it (A9): it bounds the WAIT, not the work on the other end of the
        transport. A shell command that outlives the wait is still running when this function
        returns its refusal, and a delegated worker keeps its turn — and the inference slot with
        it — until its own budget or timeout ends it. This process stops listening; it does not
        stop the server. The other half, actually killing what was started, is a live-behaviour
        design decision this tree has not made: there is no per-call child of ours on the stdio
        side to kill, and a worker's turn belongs to the worker's own laws. So the sentence this
        path returns says the true thing instead of the comfortable one.

        Before either bound starts, the call waits its turn behind this server's gate (ADR-091).
        Waiting is bounded by the same ``call_timeout_s`` as the call itself, so a row set to a
        spacing longer than a call is willing to wait gets a refusal naming the limit rather than
        a turn that hangs.
        """
        session = self._sessions.get(server)
        if session is None:
            return ToolResult(
                text=f"the {server} server is not connected", is_error=True
            )
        # One number for this server, read once, used by both bounds and by the wait behind the
        # gate. A delegated worker gets its own clock (`call_timeout_overrides`) because
        # `[mcp].call_timeout_s` was measured against a browser and ADR-028 refuses to let a
        # shell inherit it; every other row answers with the shared number it always used.
        # The override picks how long this process WAITS for the worker, not how long the worker
        # runs: a worker whose turn outlives the wait keeps running over there (A9, 2026-11-12
        # audit), which is why the refusal below refuses to say the work stopped.
        budget = self._call_timeout_overrides.get(server, self._call_timeout_s)
        gate = self._gates.get(server)
        # The deadline goes into the gate rather than around it. Wrapping `gate.acquire()` in
        # `asyncio.wait_for` loses a slot whenever the timeout lands in the same instant the gate
        # hands one over: the slot is booked, the caller never learns it holds it, and the `finally`
        # below — the only `release()` on this path — is never reached. A row capped at one call at
        # a time dies after enough of those, quietly.
        if gate is not None and not await gate.acquire(wait_s=budget):
            return ToolResult(
                text=(
                    f"{remote_name} was not sent: {server} is limited to "
                    f"{gate.limits.describe()}, and this call waited "
                    f"{budget:.0f}s for its turn. Nothing was asked of the "
                    "server."
                ),
                is_error=True,
            )
        try:
            result = await asyncio.wait_for(
                session.call_tool(
                    remote_name,
                    arguments,
                    read_timeout_seconds=timedelta(seconds=budget),
                ),
                timeout=budget + 10.0,
            )
        except TimeoutError:
            return ToolResult(
                text=(
                    f"{remote_name} did not answer within {budget:.0f}s. The "
                    "call may or may not have taken effect, and the server may "
                    "still be working on it — this bound stopped the waiting, "
                    "not the work. Check the page or the file it touches before "
                    "retrying."
                ),
                is_error=True,
            )
        except Exception as exc:
            log.warning("mcp: %s.%s failed: %s", server, remote_name, exc)
            return ToolResult(
                text=f"{server}.{remote_name} failed: {type(exc).__name__}: {exc}", is_error=True
            )
        finally:
            # The slot goes back whatever happened — an error result, a timeout, or a turn that
            # was cancelled while this was running. A slot that is never given back is a row that
            # stops answering after ``max_concurrent`` calls, with nothing in the log to say why.
            if gate is not None:
                gate.release()
        text, images = _result_parts(result)
        return ToolResult(
            text=text,
            is_error=bool(getattr(result, "isError", False)),
            images=images,
        )

    # -------------------------------------------------------------------- reporting

    def is_connected(self, name: str) -> bool:
        """Whether this exact server has a live session right now.

        A one-line question the reporting layer asks instead of rebuilding the status list and
        searching it, and asked by name because "a server is connected" and "*this* server is
        connected" are different claims when three are configured.
        """
        status = self._statuses.get(name)
        return bool(status is not None and status.connected)

    def statuses(self) -> tuple[ServerStatus, ...]:
        return tuple(self._statuses[name] for name in sorted(self._statuses))

    def spec_for(self, server: str) -> ServerSpec | None:
        """The spec a server was last started from, or ``None`` if it never was.

        Read by the server panel, which shows the command line a running server actually has —
        including the ``--headless`` flag the head/headless switch decides.
        """
        return self._specs_by_name.get(server)

    def advertised(self, server: str) -> list[Any]:
        """The raw tool list a connected server advertised at startup.

        Exposed for the registry and for ``maximus mcp``; the list is the one taken during
        ``start()``, which is what the classification was written against.
        """
        return list(self._advertised.get(server, ()))

    @property
    def connected(self) -> tuple[str, ...]:
        return tuple(name for name, status in self._statuses.items() if status.connected)
