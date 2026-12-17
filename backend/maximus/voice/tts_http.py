"""Speech synthesis over HTTP: the OpenAI ``POST /audio/speech`` shape, played locally.

The request shape below is the documented one, pinned in ``tests/test_voice_http.py``
against ``respx`` mocks rather than measured: this build has never made a live call to a
speech endpoint, and a module that quoted a latency it has never seen would be inventing
exactly the kind of claim the rest of this package refuses to make. What *is* local and
measurable is the playback half, and it follows ``tts.py`` for the same reasons.

Two engines meet in one file. The synthesiser is remote — OpenAI itself, or any server the
person points ``[voice].tts_base_url`` at that speaks this shape — but the sound still has
to leave this machine, and the backend holds no audio device of its own: the WAV bytes are
written to a temporary file and played by ``hosts/tts-play-host.ps1`` through
``System.Media.SoundPlayer``, the same process-for-the-sound arrangement the SAPI host uses.

Stopping kills the player process, for the reason ``tts.py`` gives for its own host:
``PlaySync`` blocks, so a "stop" line written to stdin would not be read until the sentence
had already been played. A process is the only thing that can be interrupted mid-playback.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import tempfile
import time
from pathlib import Path

import httpx

from ..llm.wire import error_detail
from .hostproc import SHELL_ARGS, host_path
from .tts import Spoken

log = logging.getLogger("maximus.voice.tts_http")

#: The one host this client runs, and its only argument is the WAV to play. Short-lived on
#: purpose: unlike the SAPI host there is no session to keep open — the synthesis already
#: happened on someone else's machine, and the player exists only to move bytes to speakers.
PLAYER = "tts-play-host.ps1"


def speed_for(rate: int) -> float:
    """``[voice].tts_rate`` — System.Speech's -10..10 step — as this API's ``speed`` multiplier.

    The mapping is ``2 ** (rate / 10)``: the two ends of the SAPI range halve and double the
    pace, and 0 — the shipped default — is exactly 1.0, so the sentence someone heard before
    the engine changed is still spoken at the same pace after it. A linear guess would put
    -10 at 0.0, which is not a speed any server accepts, and the whole range lands inside the
    documented 0.25..4.0 without clamping.
    """
    return round(math.pow(2.0, rate / 10.0), 3)


async def spawn_player(command: list[str]) -> asyncio.subprocess.Process:
    """Start the playback host.

    A named seam rather than an inline call: the player has to be a real, killable process in
    production and a recorded command in a suite that has no audio device to play through.
    """
    return await asyncio.create_subprocess_exec(
        *command,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )


def _write_temp_wav(audio: bytes) -> Path:
    """Put the answer where no other answer can collide with it, and hand back the path.

    ``mkstemp`` rather than a name of our own: two sentences queued back to back must not
    overwrite each other's audio, and the collision-freedom is the whole reason. A sync
    helper, so the blocking filesystem calls stay out of the event loop.
    """
    handle, name = tempfile.mkstemp(prefix="maximus-tts-", suffix=".wav")
    path = Path(name)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(audio)
    except OSError:
        path.unlink(missing_ok=True)
        raise
    return path


class HttpTts:
    """One sentence fetched as WAV and played through a PowerShell host.

    The HTTP client is long-lived even though the player is not: the connection pool is the
    thing worth keeping, and a fresh handshake before every sentence is the same hesitation
    ``tts.py`` documents for a fresh PowerShell.
    """

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str = "",
        model: str = "",
        voice: str = "",
        rate: int = 0,
        shell: str | None = None,
        request_timeout_s: float = 60.0,
        play_timeout_s: float = 120.0,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._voice = voice
        self._rate = rate
        self._shell = shell
        self._play_timeout_s = play_timeout_s
        self._owns_client = client is None
        headers = {"Authorization": f"Bearer {api_key}"} if api_key else {}
        self._client = client or httpx.AsyncClient(
            base_url=self._base_url,
            headers=headers,
            timeout=httpx.Timeout(request_timeout_s, connect=5.0, write=10.0),
        )
        self._player: asyncio.subprocess.Process | None = None
        self._interrupted = False

    async def speak(self, text: str, *, voice: str | None = None) -> Spoken:
        """Fetch one sentence as WAV and play it. Never raises: every failure is a code.

        ``Spoken.voice`` names the voice this client *asked for*, not one it confirmed: a
        server that ignores the field still answers 200, and claiming the server's own choice
        would be a guess the SAPI host never has to make because it reads that choice back.
        """
        if not text.strip():
            return Spoken(ok=False, code="empty_text")
        if not self._model:
            # Refused before the request rather than sent and rejected: an empty model is a
            # configuration gap, and the fix is naming the field that has it.
            log.warning(
                "speech output refused before the request: [voice].tts_model is empty, and "
                "this build has never seen a speech endpoint it could take a default from"
            )
            return Spoken(ok=False, code="no_model")
        if not self._base_url:
            log.warning(
                "speech output refused before the request: [voice].tts_base_url is empty, "
                "so there is no address to ask"
            )
            return Spoken(ok=False, code="no_base_url")

        chosen = voice or self._voice or None
        payload: dict[str, object] = {
            "model": self._model,
            "input": text,
            "response_format": "wav",
            "speed": speed_for(self._rate),
        }
        if chosen:
            payload["voice"] = chosen

        self._interrupted = False
        started = time.perf_counter()
        try:
            response = await self._client.post("/audio/speech", json=payload)
        except httpx.HTTPError as exc:
            log.warning("the speech endpoint did not answer: %s", exc)
            return Spoken(ok=False, code="transport_failed")
        if response.status_code != 200:
            # The server's own words, not just the number: *invalid api key* and *model not
            # found* are different fixes, and both arrive as a 4xx.
            log.warning(
                "the speech endpoint refused (%d): %s",
                response.status_code,
                error_detail(response),
            )
            return Spoken(ok=False, code=f"http_{response.status_code}")

        code = await self._play(response.content)
        ms = round((time.perf_counter() - started) * 1000)
        if code is not None:
            return Spoken(ok=False, ms=ms, voice=chosen, code=code)
        return Spoken(ok=True, ms=ms, voice=chosen)

    async def _play(self, audio: bytes) -> str | None:
        """Write the WAV, play it, delete it. Returns a failure code, or ``None``.

        The file is removed as soon as the player is done with it, whatever the player did:
        a temp directory full of everything the assistant ever said is a leak with the
        person's words in it.
        """
        if self._shell is None:
            return "no_shell"
        if self._interrupted:
            # A stop that arrived while the request was still in flight. `stop()` had no player
            # to kill — there was no process yet — so the only honest reading of the flag is "do
            # not start one". Ignoring it plays the sentence the person just asked to be quiet
            # about, one second later, and reports it as having been interrupted.
            return "interrupted"
        path = _write_temp_wav(audio)
        try:
            command = [self._shell, *SHELL_ARGS, str(host_path(PLAYER)), str(path)]
            try:
                process = await spawn_player(command)
            except OSError as exc:
                log.warning("could not start the playback host: %s", exc)
                return "host_start_failed"
            self._player = process
            if self._interrupted:
                # (ADR-179 audit) A stop that landed inside the spawn await — the ~0.75-1.1 s
                # measured for exactly this host (``tts_piper.py``) — had no handle to kill, so
                # ``stop()`` set the flag and returned, and this used to walk straight into the
                # play: the whole sentence sounded, then line by line the flag "reported" it as
                # interrupted. The honest reading of the flag the moment the player appears is
                # to kill the player that just appeared.
                process.kill()
                await process.wait()
                return "interrupted"
            try:
                out, err = await asyncio.wait_for(
                    process.communicate(), timeout=self._play_timeout_s
                )
            except TimeoutError:
                process.kill()
                await process.wait()
                return "play_timeout"
            except asyncio.CancelledError:
                # (ADR-179 audit) ``disable()``, an engine swap and quit all cancel this task.
                # ``CancelledError`` is a ``BaseException``: it unwound past the timeout arm, and
                # the ``finally`` below cleared ``self._player`` before ``stop()`` could find it —
                # the orphan kept speaking while the panel showed the voice off. Kill the host
                # this object owns, then let the cancellation travel.
                with contextlib.suppress(ProcessLookupError):
                    process.kill()
                await process.wait()
                raise
            finally:
                self._player = None
        finally:
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)

        if self._interrupted:
            # A stop the person asked for, reported rather than hidden — the same honesty
            # ``tts.py`` keeps about its own killed host.
            return "interrupted"
        if process.returncode != 0:
            tail = (err or out or b"").decode("utf-8", errors="replace").strip()
            log.warning("the playback host exited %s: %s", process.returncode, tail[:200])
            return "player_failed"
        return None

    async def set_params(self, *, rate: int | None = None, volume: int | None = None) -> None:
        """Change the rate; the next sentence carries the new speed.

        ``volume`` is accepted and ignored, and says so: the speech shape has no volume
        field, and pretending otherwise would be a setting that silently does nothing. The
        person can still turn the speakers down — this client does not own the mixer.
        """
        if rate is not None:
            self._rate = rate
        if volume is not None:
            log.debug(
                "volume %d has no HTTP equivalent; the next sentence plays at system volume",
                volume,
            )

    async def stop(self) -> None:
        """Stop playing now, by killing the player.

        ``PlaySync`` blocks, so a stop line on stdin would not be read until the sentence had
        finished — the same reason ``TtsHost`` kills its process, and the same trade: an
        immediate stop, and no hearing the room over our own voice.
        """
        self._interrupted = True
        process = self._player
        if process is not None and process.returncode is None:
            process.kill()

    async def interrupt(self) -> None:
        """Stop talking now, mid-sentence.

        For this client that is the same act as ``stop()`` — set the flag, kill the player — and
        it is kept as a separate name because the pipeline asks for the two things separately:
        ``stop()`` when an engine is being retired, ``interrupt()`` when a person has had enough
        of a sentence. Both are immediate because neither can be negotiated: ``PlaySync`` blocks,
        so a stop line on stdin would not be read until the sentence had finished.

        A stop that arrives before the player exists — while the WAV is still being fetched — is
        honoured by ``_play``, which refuses to start a player it has been told to be quiet about.
        """
        await self.stop()

    async def close(self) -> None:
        """Release the connection pool.

        The pipeline calls this when a live settings patch replaces the engine, so a rebuild
        does not leave a pool open that nobody will use again.
        """
        await self.stop()
        if self._owns_client:
            await self._client.aclose()
