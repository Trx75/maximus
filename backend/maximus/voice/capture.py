"""Microphone capture, through ffmpeg's dshow input.

ffmpeg rather than a Python audio library for one reason: it is already installed here
(measured: the 2024-04-29-git-cf4af4b full build at ``C:\\Program Files (x86)\\ffmpeg\\bin``)
and it is the only capture path that needs no new dependency. Device names come from ffmpeg's
own device list, so nothing in the configuration has to name a microphone this machine does
not have.

**Which ffmpeg a run uses, and in what order.** Since 2026-11-03 (ADR-142) there are three
answers rather than two, and :func:`find_ffmpeg` walks them in this order:

1. ``[voice].ffmpeg_path``, when it names a file — and *nothing at all* when it names something
   that is not a file. That refusal is old and deliberate: a configured path is a person's
   explicit choice, and a typo in it turning into "we used whatever was on PATH" is how a
   machine that has ffmpeg starts behaving like one that does not.
2. **The copy that came with the build** — ``tools\\ffmpeg\\ffmpeg.exe`` under the bundle root,
   or whatever ``MAXIMUS_FFMPEG_DIR`` names. New, and the reason a portable bundle no longer
   needs ffmpeg installed on the machine it lands on.
3. ``PATH``, as before.

The bundle beats ``PATH``, which is a behaviour change for anyone who installed ffmpeg
deliberately and did not name it in the configuration; :func:`ffmpeg_origin` exists so the
availability report can say which of the three answered rather than leaving a bare path to be
guessed at. A development checkout has no ``tools\\ffmpeg``, so a venv run keeps answering from
``PATH`` and reports ``path`` — it is not a bundle and does not pretend to be one.

A missing device is an error carrying the device's name, never an empty stream. Measured:
ffmpeg exits -5 (4294967291) with zero bytes of output and
``Could not find audio only device with name [Microphone (Does Not Exist)] among source
devices of type audio``. A pipeline that read that as silence would report an assistant
politely listening to nothing, which is the exact shape of fake success this build refuses.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import shutil
import subprocess
import sys
from collections import deque
from dataclasses import dataclass
from pathlib import Path

from .audio import CHANNELS, SAMPLE_RATE, frame_bytes

log = logging.getLogger("maximus.voice.capture")

# ``MULTILINE`` is not decoration. Without it ``^`` anchors to the start of the whole output,
# so only the first line could ever match — measured, the unanchored version returned
# ``no_devices`` on a machine with two microphones, because ffmpeg's first line names a video
# device. The failure was total and silent: no capture capability, and a probe that looked like
# a machine with no microphone rather than a broken regular expression.
# The anchor is the ``(audio)`` suffix and not the bracketed prefix, which is a measured choice
# rather than a stylistic one. Two builds on this machine spell the same listing two ways. The
# installed one writes ``[dshow @ 000001d8b7e4a1c0] "Microphone (USB 2.0 Camera)" (audio)`` under a
# ``DirectShow audio devices`` header; the build bundled since ADR-142 (n9.0.2) writes
# ``[in#0 @ 000002052fc20600] "Microphone (USB 2.0 Camera)" (audio)`` in one flat list, with
# ``(video)`` and ``(none)`` entries and NVIDIA ``[INFO] [VCAMDS]`` logging interleaved. The first
# version of this pattern required the prefix to say ``dshow``, and so the bundle reported
# ``no_devices`` on a machine with two microphones: a name ffmpeg uses internally for its own input
# context decided whether a person had a microphone, and it looked like a machine with no capture
# hardware rather than a regular expression. ``(audio)`` is what dshow puts after a device it can
# open; the prefix is matched as "some bracketed ffmpeg log context" because every spelling
# measured has one.
_DEVICE_LINE = re.compile(r'^\s*\[[^\]]*\]\s*"(?P<name>[^"]+)"\s*\(audio\)', re.MULTILINE)


class CaptureError(RuntimeError):
    def __init__(self, code: str, message: str, *, detail: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail


#: Where a bundle keeps its own copy, relative to the bundle root. ``tools\`` is the directory
#: ``scripts/package.ps1`` already stages everything else a bundle carries into — the Node
#: runtime, the pinned tool servers — and ``mcp/bundled.py`` reads the interpreter it ships from
#: the same place. Only ``ffmpeg.exe`` and the DLLs it links against: the upstream archive also
#: holds ``ffprobe.exe`` and ``ffplay.exe``, and nothing in this product calls either.
BUNDLED_FFMPEG: tuple[str, ...] = ("tools", "ffmpeg", "ffmpeg.exe")

#: A directory holding that copy, or the copy itself, named from outside the build. The same shape
#: as ``whisper.MODEL_ENV``: a bundle is unpacked wherever the person puts it, and the alternative
#: to reading an environment variable is hardcoding a path into the product.
FFMPEG_ENV = "MAXIMUS_FFMPEG_DIR"


def _bundle_roots() -> tuple[Path, ...]:
    """Directories that could hold the bundle's own ``tools\\``.

    The walk ``mcp/bundled.py``, ``browser/discovery.py`` and ``skills/downloads.py`` each write
    out for themselves, for the reason they all give: a packaged build is a PyInstaller onedir two
    levels below the bundle root, and a development checkout is found by walking up from this
    file. Written a fourth time rather than imported, because the microphone should not depend on
    where the tool-server code happens to live.
    """
    roots: list[Path] = []
    if getattr(sys, "frozen", False):
        meipass = getattr(sys, "_MEIPASS", None)
        anchor = Path(meipass) if meipass else Path(sys.executable).parent
        roots.append(anchor.parent.parent)
    else:
        here = Path(__file__).resolve().parent
        for _ in range(6):
            here = here.parent
            roots.append(here)
    return tuple(dict.fromkeys(roots))


def shipped_ffmpeg() -> Path | None:
    """The copy that came *with the build*, or ``None`` when the build carried none.

    ``MAXIMUS_FFMPEG_DIR`` wins when it is set, and may name either the executable or the
    directory holding it — the two spellings someone reaches for when they move a bundle by hand.
    Then the staged location, under every root this build could plausibly be sitting in.

    ``None`` is the normal answer in development, and saying so is the point: a venv run is not a
    bundle, and a finder that reported the repository's own ``dist\\`` as a shipped copy would
    make a development machine claim it was holding a binary it never staged.
    """
    configured = os.environ.get(FFMPEG_ENV, "").strip()
    if configured:
        candidate = Path(configured)
        if candidate.is_file():
            return candidate
        candidate = candidate / BUNDLED_FFMPEG[-1]
        return candidate if candidate.is_file() else None
    for root in _bundle_roots():
        candidate = root.joinpath(*BUNDLED_FFMPEG)
        if candidate.is_file():
            return candidate
    return None


def find_ffmpeg(configured: str = "") -> str | None:
    """Where ``ffmpeg`` is, or ``None``. Configured, then shipped, then ``PATH``.

    A configured path that is not a file answers ``None`` rather than falling through to the
    other two. That is old behaviour and it is pinned: a configured path is an explicit choice,
    and a typo in it quietly becoming "whatever is on PATH" is how a machine that has ffmpeg
    starts behaving like one that does not.
    """
    if configured:
        return configured if Path(configured).is_file() else None
    shipped = shipped_ffmpeg()
    if shipped is not None:
        return str(shipped)
    return shutil.which("ffmpeg")


def ffmpeg_origin(resolved: str | None, configured: str = "") -> str:
    """Which of the three answers a :func:`find_ffmpeg` result came from, in words.

    ``""`` when nothing was found, then ``configured``, ``bundled`` or ``path``. Compared by
    normalised path rather than by string, because ``PATH`` and a hand-typed path reach the same
    file through different spellings — ``C:\\Windows\\FFMPEG.EXE`` and ``c:/windows/ffmpeg.exe`` —
    and a report that called one of them ``path`` while the person had named it would be lying
    about which answer the run is using. Normalising folds case and separators; it does not
    resolve an 8.3 short name into the long one, and no check here claims otherwise.
    """
    if not resolved:
        return ""
    if configured and os.path.normcase(resolved) == os.path.normcase(configured):
        return "configured"
    shipped = shipped_ffmpeg()
    if shipped is not None and os.path.normcase(resolved) == os.path.normcase(str(shipped)):
        return "bundled"
    return "path"


@dataclass(frozen=True)
class CaptureFailure:
    """Why the device list could not be read, with ffmpeg's own words attached."""

    code: str
    detail: str


def list_devices(
    ffmpeg: str, *, timeout_s: float = 15.0
) -> tuple[tuple[str, ...], CaptureFailure | None]:
    """The audio devices dshow can open. Never raises: a probe reports, it does not fail.

    ``-list_devices`` writes to stderr at info level, and the return code says nothing here: on this
    machine the installed build exits 1 whatever it finds and the bundled n9.0.2 exits 0.
    Either way the device lines are the only answer, and the two microphones measured are
    ``"Microphone (USB 2.0 Camera)"`` and ``"Microphone (NVIDIA Broadcast)"`` — what both builds
    list, in the two shapes :data:`_DEVICE_LINE` has to match.
    """
    if not Path(ffmpeg).is_file():
        return (), CaptureFailure("ffmpeg_missing", ffmpeg)
    try:
        process = subprocess.run(
            [ffmpeg, "-hide_banner", "-f", "dshow", "-list_devices", "true", "-i", "dummy"],
            capture_output=True,
            timeout=timeout_s,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return (), CaptureFailure("ffmpeg_failed", f"{type(exc).__name__}: {exc}")

    text = process.stderr.decode("utf-8", errors="replace")
    devices = tuple(
        dict.fromkeys(match.group("name") for match in _DEVICE_LINE.finditer(text))
    )  # fmt: skip
    if devices:
        return devices, None
    first = next((line.strip() for line in text.splitlines() if line.strip()), "no output")
    return (), CaptureFailure("no_devices", first[:300])


def normalise_device(name: str) -> str:
    """A device name with everything that is not its identity folded away.

    Two independent enumerations have to be compared here: dshow's, which the capture path
    uses, and the endpoint mapper's, which is where the operating system's default comes from.
    Neither spelling is authoritative over the other — measured on this machine, the two list
    the same two microphones in opposite orders — so the comparison ignores case and runs of
    whitespace, which are not part of any device's identity. What gets handed to ffmpeg is
    still ffmpeg's own spelling, never the configured one.
    """
    return " ".join(name.split()).casefold()


def resolve_device(name: str, devices: tuple[str, ...]) -> str | None:
    """The dshow name for ``name``, or ``None`` if this machine has no such device.

    Returning the *listed* name rather than the requested one is the point: a configured
    device that differs only in case still has to reach ffmpeg exactly as ffmpeg wrote it.
    """
    wanted = normalise_device(name)
    for candidate in devices:
        if normalise_device(candidate) == wanted:
            return candidate
    return None


class PcmCapture:
    """A live microphone, read as fixed-size s16le mono frames.

    One frame at a time, sized in milliseconds rather than bytes, because every timing in
    the VAD is written in milliseconds and a frame boundary that does not match the clock is
    how a hangover timer quietly drifts.
    """

    def __init__(
        self,
        *,
        ffmpeg: str,
        device: str,
        sample_rate: int = SAMPLE_RATE,
        frame_ms: int = 30,
    ) -> None:
        self._ffmpeg = ffmpeg
        self._device = device
        self._sample_rate = sample_rate
        self._frame_bytes = frame_bytes(frame_ms)
        self._process: asyncio.subprocess.Process | None = None
        self._stderr: asyncio.Task[None] | None = None
        # Bounded: ffmpeg talks at loglevel error, which is rarely, but an unbounded buffer
        # next to a microphone that runs for hours is a leak with a long fuse.
        self._stderr_lines: deque[str] = deque(maxlen=40)

    @property
    def device(self) -> str:
        return self._device

    @property
    def alive(self) -> bool:
        return self._process is not None and self._process.returncode is None

    @property
    def stderr_tail(self) -> str:
        return " | ".join(line for line in self._stderr_lines if line.strip())

    async def open(self) -> None:
        if not self._device:
            msg = "no capture device was selected"
            raise CaptureError("no_device", msg)

        # No existence check here on purpose: the probe already located ffmpeg, and statting
        # it again on the event loop would only open a window in which the answer could go
        # stale. If it is gone by the time this execs, the operating system says so and that
        # becomes a CaptureError with the same shape as every other capture failure.
        #
        # dshow takes `audio=<name>`; a name containing `=` would need escaping, and none of
        # the measured device names on this machine do.
        try:
            process = await asyncio.create_subprocess_exec(
                self._ffmpeg,
                "-hide_banner",
                "-loglevel",
                "error",
                "-nostdin",
                "-f",
                "dshow",
                "-i",
                f"audio={self._device}",
                "-vn",
                "-ac",
                str(CHANNELS),
                "-ar",
                str(self._sample_rate),
                "-c:a",
                "pcm_s16le",
                "-f",
                "s16le",
                "-",
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            msg = f"could not start capture from {self._device!r}: {exc}"
            raise CaptureError("capture_start_failed", msg, detail=str(exc)) from exc
        self._process = process
        # stderr has to be drained continuously or ffmpeg blocks once the pipe fills, and the
        # process blocking on a pipe it wrote to looks exactly like a microphone that stopped.
        self._stderr = asyncio.create_task(self._drain_stderr())

    async def _drain_stderr(self) -> None:
        process = self._process
        if process is None or process.stderr is None:
            return
        while True:
            chunk = await process.stderr.readline()
            if not chunk:
                return
            self._stderr_lines.append(chunk.decode("utf-8", errors="replace").strip())

    async def read_frame(self) -> bytes:
        """The next frame. Raises ``CaptureError`` when the stream ends, with the reason.

        "ffmpeg exited" and "the microphone is silent" are different facts, and this is the
        place that tells them apart: an exit is an error carrying ffmpeg's own last lines,
        while silence keeps arriving as frames of near-zero level that the VAD ignores.
        """
        process = self._process
        if process is None or process.stdout is None:
            msg = f"capture from {self._device!r} was never opened"
            raise CaptureError("not_open", msg)

        try:
            frame = await process.stdout.readexactly(self._frame_bytes)
        except asyncio.IncompleteReadError as exc:
            # exc.partial is what arrived before the pipe closed — usually nothing.
            detail = self.stderr_tail or f"exit {process.returncode}"
            msg = f"capture from {self._device!r} ended after {len(exc.partial)} byte(s)"
            raise CaptureError("capture_ended", msg, detail=detail) from None
        return frame

    async def close(self) -> None:
        process = self._process
        if process is not None and process.returncode is None:
            process.terminate()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(process.wait(), timeout=3.0)
            if process.returncode is None:  # terminate ignored — a stuck ffmpeg
                process.kill()
                await process.wait()
        if self._stderr is not None:
            self._stderr.cancel()
            await asyncio.gather(self._stderr, return_exceptions=True)
            self._stderr = None
        self._process = None
