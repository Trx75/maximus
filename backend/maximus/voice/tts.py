"""Client for the synthesis host (``hosts/tts-host.ps1``).

One long-lived process, not one per sentence: PowerShell takes a few hundred milliseconds to
start, and an assistant that hesitates before every sentence is not an assistant. The host
announces its voices at startup, so a voice name is never guessed — the settings panel offers
what ``GetInstalledVoices`` actually returned (measured here: *Microsoft Hortense Desktop*,
fr-FR and default, and *Microsoft Zira Desktop*, en-US).

Stopping is done by killing the process, and that is a documented design choice rather than
a workaround: ``Speak()`` is synchronous, so a "stop" line written to stdin would not be read
until the sentence had already been spoken. SAPI goes silent the moment its process is gone.
The consequence is honest and stated in the pipeline — this gives an immediate stop, but no
way to hear the user over our own voice, and no full-duplex claim is made anywhere.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from .hostproc import HostError, host_path

log = logging.getLogger("maximus.voice.tts")

HOST = "tts-host.ps1"
_EOF = "__eof__"


@dataclass(frozen=True)
class Spoken:
    """How a sentence ended. ``ok=False`` always carries a code — never a silent maybe."""

    ok: bool
    ms: int | None = None
    voice: str | None = None
    code: str | None = None


class TtsHost:
    def __init__(
        self,
        *,
        shell: str,
        voice: str = "",
        rate: int = 0,
        volume: int = 100,
        start_timeout_s: float = 15.0,
        speak_timeout_s: float = 120.0,
    ) -> None:
        self._shell = shell
        self._voice = voice
        self._rate = rate
        self._volume = volume
        self._start_timeout_s = start_timeout_s
        self._speak_timeout_s = speak_timeout_s
        self._process: asyncio.subprocess.Process | None = None
        self._reader: asyncio.Task[None] | None = None
        self._events: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._voices: tuple[str, ...] = ()
        self._default_voice: str | None = None
        self._interrupted = False
        self._lock = asyncio.Lock()

    @property
    def running(self) -> bool:
        return self._process is not None and self._process.returncode is None

    @property
    def voices(self) -> tuple[str, ...]:
        return self._voices

    @property
    def default_voice(self) -> str | None:
        return self._default_voice

    async def start(self) -> tuple[str, ...]:
        """Start the host and wait for its ``ready`` line, which carries the voices."""
        async with self._lock:
            await self._start_locked()
            return self._voices

    async def _start_locked(self) -> None:
        if self.running:
            return
        args = [str(host_path(HOST)), "-Rate", str(self._rate), "-Volume", str(self._volume)]
        if self._voice:
            args += ["-Voice", self._voice]
        try:
            self._process = await asyncio.create_subprocess_exec(
                self._shell,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                *args,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            msg = f"could not start the synthesis host: {exc}"
            raise HostError("host_start_failed", msg, detail=str(exc)) from exc

        self._interrupted = False
        self._events = asyncio.Queue()
        self._reader = asyncio.create_task(self._read_events())

        ready = await self._await_event(self._start_timeout_s)
        if ready.get("cmd") != "ready":
            code = str(ready.get("code", ready.get("cmd", "no_ready")))
            detail = ready.get("detail") or ""
            await self._kill()
            msg = f"the synthesis host did not report ready: {code}"
            raise HostError(code, msg, detail=str(detail))
        self._voices = tuple(str(name) for name in ready.get("voices", ()))
        self._default_voice = str(ready.get("default") or "") or None
        if not self._voices:
            await self._kill()
            msg = "the synthesis host reported no voices"
            raise HostError("no_voice", msg)

    async def _read_events(self) -> None:
        process = self._process
        if process is None or process.stdout is None:
            self._events.put_nowait({"cmd": _EOF})
            return
        while True:
            line = await process.stdout.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace").strip()
            if not text.startswith("{"):
                continue
            try:
                parsed = json.loads(text)
            except ValueError:
                log.warning("synthesis host emitted non-JSON: %r", text[:120])
                continue
            if isinstance(parsed, Mapping):
                self._events.put_nowait(dict(parsed))
        self._events.put_nowait({"cmd": _EOF, "exit": process.returncode})

    async def _await_event(self, timeout_s: float) -> dict[str, Any]:
        try:
            return await asyncio.wait_for(self._events.get(), timeout=timeout_s)
        except TimeoutError:
            log.warning("the synthesis host was silent for %.0fs; killing it", timeout_s)
            await self._kill()
            return {"cmd": _EOF, "code": "host_timeout"}

    async def speak(self, text: str, *, voice: str | None = None) -> Spoken:
        """Speak one sentence, and report how it ended.

        Serialised by a lock: one host, one voice, and two sentences interleaved into one
        process would come out as one garbled utterance.
        """
        if not text.strip():
            return Spoken(ok=False, code="empty_text")

        async with self._lock:
            try:
                await self._start_locked()
            except HostError as exc:
                return Spoken(ok=False, code=exc.code)

            process = self._process
            if process is None or process.stdin is None:
                return Spoken(ok=False, code="host_unavailable")

            payload: dict[str, Any] = {"cmd": "speak", "text": text}
            chosen = voice or self._voice
            if chosen:
                payload["voice"] = chosen
            try:
                process.stdin.write((json.dumps(payload) + "\n").encode())
                await process.stdin.drain()
            except (ConnectionResetError, BrokenPipeError, OSError):
                await self._kill()
                return Spoken(ok=False, code="host_gone")

            voice_name: str | None = None
            while True:
                event = await self._await_event(self._speak_timeout_s)
                cmd = str(event.get("cmd", ""))
                if cmd == "begin":
                    voice_name = str(event.get("voice") or "") or voice_name
                elif cmd == "end":
                    elapsed = event.get("ms")
                    return Spoken(
                        ok=True,
                        ms=int(elapsed) if isinstance(elapsed, int | float) else None,
                        voice=str(event.get("voice") or "") or voice_name,
                    )
                elif cmd == "error":
                    return Spoken(
                        ok=False,
                        code=str(event.get("code", "unknown")),
                        voice=voice_name,
                    )
                elif cmd == _EOF:
                    # An interrupted host is a stop the user asked for, not a failure to
                    # report as one — but it is still reported, so the log knows the
                    # sentence never finished.
                    code = "interrupted"
                    if not self._interrupted:
                        code = str(event.get("code", "host_gone"))
                    return Spoken(ok=False, code=code, voice=voice_name)
                # `voices`, `params` and anything else the host volunteers mid-speak are
                # not the end of the sentence; keep waiting for one.

    async def interrupt(self) -> None:
        """Stop talking now, mid-sentence. Kills the host; the next ``speak`` starts a new one.

        Deliberately *not* taken under ``self._lock``, and that is the whole reason this method
        is separate from ``stop()``. ``speak()`` holds that lock for the entire sentence, so a
        stop that asks for it queues behind the words it was called to cut short — the same trap
        ``pipeline.py`` writes up for the engine swap, which cancels the task first for exactly
        this reason. Killing without the lock is safe: an in-flight ``speak()`` is parked in
        ``_await_event``, and the reader's ``_EOF`` line is what releases it, into the
        ``code="interrupted"`` branch this class already has for a host that died mid-sentence.
        """
        self._interrupted = True
        await self._kill()

    async def set_params(self, *, rate: int | None = None, volume: int | None = None) -> None:
        """Change rate or volume. Takes effect on the next sentence, not mid-word."""
        if rate is not None:
            self._rate = rate
        if volume is not None:
            self._volume = volume
        async with self._lock:
            if not self.running:
                return  # the next start passes them as arguments
            process = self._process
            if process is None or process.stdin is None:
                return
            command: dict[str, Any] = {"cmd": "params"}
            if rate is not None:
                command["rate"] = rate
            if volume is not None:
                command["volume"] = volume
            try:
                process.stdin.write((json.dumps(command) + "\n").encode())
                await process.stdin.drain()
            except (ConnectionResetError, BrokenPipeError, OSError):
                await self._kill()

    async def stop(self) -> None:
        async with self._lock:
            await self._kill(graceful=True)

    async def _kill(self, *, graceful: bool = False) -> None:
        process = self._process
        if process is not None and process.returncode is None:
            if graceful and process.stdin is not None:
                with contextlib.suppress(ConnectionResetError, BrokenPipeError, OSError):
                    process.stdin.write((json.dumps({"cmd": "quit"}) + "\n").encode())
                    await process.stdin.drain()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(process.wait(), timeout=2.0)
            if process.returncode is None:
                process.terminate()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(process.wait(), timeout=3.0)
                if process.returncode is None:
                    process.kill()
                    await process.wait()
        if self._reader is not None:
            self._reader.cancel()
            await asyncio.gather(self._reader, return_exceptions=True)
            self._reader = None
            # Whoever is parked in ``speak()`` is waiting on the reader's last line, and
            # cancelling the reader can take that line away before it is ever put. The sentence
            # would then sit in ``_await_event`` until its own timeout — a stop that lands
            # minutes after the words it was meant to end. So the close says what the reader
            # would have said. A sentinel nobody was waiting for cannot leak into a later
            # sentence: ``_start_locked`` replaces the queue whenever a host starts.
            self._events.put_nowait(
                {"cmd": _EOF, "exit": process.returncode if process is not None else None}
            )
        self._process = None
