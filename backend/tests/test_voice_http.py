"""The HTTP speech engines, and the pipeline's ability to build and re-build them.

No network and no audio device. This build has never made a live call to a speech endpoint,
so the request shapes asserted below are the documented ones pinned against ``respx`` mocks —
the same seam ``tests/test_llm_ollama.py`` uses for the chat engines — and the player host is
faked at its spawn seam. What the fakes still prove is the contract around the shape: what a
refusal costs, what silence costs, which command would have run with which bytes, and that
killing the player is what stopping means.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx

from maximus.config import VoiceConfig
from maximus.server.bus import EventBus
from maximus.voice import pipeline as pipeline_module
from maximus.voice import tts_http as tts_http_module
from maximus.voice.asr import Recognition
from maximus.voice.asr_http import HttpAsr
from maximus.voice.audio import pcm_to_wav
from maximus.voice.availability import VoiceAvailability
from maximus.voice.pipeline import VoicePipeline
from maximus.voice.tts import Spoken
from maximus.voice.tts_http import HttpTts
from tests.conftest import FakeProvider, make_runtime, wait_for

BASE = "http://speech.test/v1"
MODEL = "gpt-4o-mini-tts"
POWERSHELL = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
FFMPEG = r"C:\Program Files (x86)\ffmpeg\bin\ffmpeg.exe"
DEVICE = "Microphone (USB 2.0 Camera)"

#: A real WAV header over a scrap of silence. The player fake never decodes it; the point of
#: handing it through is that the bytes the server sent are the bytes the player is given.
WAV_BYTES = pcm_to_wav(b"\x00\x00" * 80)
PCM = b"\x00\x01" * 160


# ------------------------------------------------------------------ the player seam


def read_wav(command: list[str]) -> bytes:
    """Read the WAV the player was handed.

    A named sync helper rather than an inline call in an async body: ASYNC240 is right that a
    filesystem call does not belong on the event loop, and the house answer (``hostproc``) is
    to move it into a sync function, not to silence the rule.
    """
    return Path(command[-1]).read_bytes()


def wav_gone(command: list[str]) -> bool:
    """Whether the temporary WAV has been cleaned up. Same sync-helper reason."""
    return not Path(command[-1]).exists()


class FakeProcess:
    """The subprocess contract as far as the playback path uses it."""

    def __init__(self, *, exit_code: int = 0, block: bool = False) -> None:
        self.returncode: int | None = None
        self.killed = False
        self._exit_code = exit_code
        self._block = block
        self._released = asyncio.Event()

    async def communicate(self) -> tuple[bytes, bytes]:
        if self._block:
            # A live player sits in PlaySync until the sentence ends or the process dies;
            # only ``kill`` releases this, which is exactly the production behaviour the
            # stop test is about.
            await self._released.wait()
            self.returncode = -9
            return b"", b""
        self.returncode = self._exit_code
        return b"", b"" if self._exit_code == 0 else b"SoundPlayer refused the file"

    def kill(self) -> None:
        self.killed = True
        self._released.set()

    async def wait(self) -> None:
        return None


class FakePlayer:
    """Stands in for ``spawn_player``: records the command, reads the WAV while it "plays"."""

    def __init__(self, *, exit_code: int = 0, block: bool = False) -> None:
        self.commands: list[list[str]] = []
        self.played: list[bytes] = []
        self.processes: list[FakeProcess] = []
        self._exit_code = exit_code
        self._block = block

    async def __call__(self, command: list[str]) -> FakeProcess:
        self.commands.append(command)
        # Read while the "process" runs: the file only has to exist for the duration of
        # playback, and asserting on it after ``speak`` returns would be asserting on a path
        # the client has already deleted.
        self.played.append(read_wav(command))
        process = FakeProcess(exit_code=self._exit_code, block=self._block)
        self.processes.append(process)
        return process


def an_http_tts(monkeypatch: pytest.MonkeyPatch, player: FakePlayer, **overrides: Any) -> HttpTts:
    settings: dict[str, Any] = {
        "base_url": BASE,
        "api_key": "sk-test",
        "model": MODEL,
        "shell": POWERSHELL,
    }
    settings.update(overrides)
    monkeypatch.setattr(tts_http_module, "spawn_player", player)
    return HttpTts(**settings)


# --------------------------------------------------------------------- HttpTts: the wire


@respx.mock
async def test_a_200_with_wav_bytes_is_fetched_and_played(monkeypatch: pytest.MonkeyPatch) -> None:
    route = respx.post(f"{BASE}/audio/speech").mock(
        return_value=httpx.Response(200, content=WAV_BYTES, headers={"content-type": "audio/wav"})
    )
    player = FakePlayer()
    tts = an_http_tts(monkeypatch, player)

    result = await tts.speak("Bonjour")

    assert result.ok is True
    assert result.ms is not None
    payload = json.loads(route.calls[0].request.content)
    assert payload["model"] == MODEL
    assert payload["input"] == "Bonjour"
    assert payload["response_format"] == "wav"
    assert payload["speed"] == 1.0
    assert "voice" not in payload, "no voice chosen means the server's own default"

    (command,) = player.commands
    assert command[0] == POWERSHELL
    assert command[-2].endswith("tts-play-host.ps1")
    assert player.played == [WAV_BYTES], "the server's bytes are what the player was given"
    assert wav_gone(command), "the temporary WAV is gone when playback ends"


@respx.mock
@pytest.mark.parametrize(
    ("rate", "speed"),
    [(0, 1.0), (10, 2.0), (-10, 0.5)],
)
async def test_the_speed_field_tracks_the_configured_rate(
    monkeypatch: pytest.MonkeyPatch, rate: int, speed: float
) -> None:
    """0 → 1.0 is the shipped default; the ends of the SAPI range halve and double the pace."""
    route = respx.post(f"{BASE}/audio/speech").mock(
        return_value=httpx.Response(200, content=WAV_BYTES)
    )
    tts = an_http_tts(monkeypatch, FakePlayer(), rate=rate)

    assert (await tts.speak("Bonjour")).ok
    assert json.loads(route.calls[0].request.content)["speed"] == speed


@respx.mock
async def test_a_chosen_voice_travels_and_the_default_does_not(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    route = respx.post(f"{BASE}/audio/speech").mock(
        return_value=httpx.Response(200, content=WAV_BYTES)
    )
    tts = an_http_tts(monkeypatch, FakePlayer())

    await tts.speak("Bonjour")
    assert "voice" not in json.loads(route.calls[0].request.content)
    await tts.speak("Bonjour", voice="nova")
    assert json.loads(route.calls[1].request.content)["voice"] == "nova"


@respx.mock
async def test_the_key_travels_as_a_bearer_header_and_only_when_there_is_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    route = respx.post(f"{BASE}/audio/speech").mock(
        return_value=httpx.Response(200, content=WAV_BYTES)
    )
    with_key = an_http_tts(monkeypatch, FakePlayer(), api_key="sk-test")
    assert (await with_key.speak("Bonjour")).ok
    assert route.calls[0].request.headers["authorization"] == "Bearer sk-test"

    without_key = an_http_tts(monkeypatch, FakePlayer(), api_key="")
    assert (await without_key.speak("Bonjour")).ok
    assert "authorization" not in route.calls[1].request.headers


@respx.mock
async def test_a_refusal_is_a_code_carrying_the_servers_own_words(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    respx.post(f"{BASE}/audio/speech").mock(
        return_value=httpx.Response(
            401, json={"error": {"message": "Incorrect API key provided"}}
        )
    )
    player = FakePlayer()
    tts = an_http_tts(monkeypatch, player)

    with caplog.at_level(logging.WARNING, logger="maximus.voice.tts_http"):
        result = await tts.speak("Bonjour")

    assert result.ok is False
    assert result.code == "http_401"
    assert "Incorrect API key provided" in caplog.text
    assert player.commands == [], "a refused sentence never reaches the player"


@respx.mock
async def test_an_empty_model_refuses_before_the_request(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    route = respx.post(f"{BASE}/audio/speech").mock(
        return_value=httpx.Response(200, content=WAV_BYTES)
    )
    tts = an_http_tts(monkeypatch, FakePlayer(), model="")

    with caplog.at_level(logging.WARNING, logger="maximus.voice.tts_http"):
        result = await tts.speak("Bonjour")

    assert result.ok is False
    assert result.code == "no_model"
    assert route.call_count == 0, "an empty model is a configuration gap, not a request to make"
    assert "[voice].tts_model" in caplog.text


@respx.mock
async def test_an_empty_address_refuses_before_the_request(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    route = respx.post(f"{BASE}/audio/speech").mock(
        return_value=httpx.Response(200, content=WAV_BYTES)
    )
    tts = an_http_tts(monkeypatch, FakePlayer(), base_url="")

    with caplog.at_level(logging.WARNING, logger="maximus.voice.tts_http"):
        result = await tts.speak("Bonjour")

    assert result.ok is False
    assert result.code == "no_base_url"
    assert route.call_count == 0
    assert "[voice].tts_base_url" in caplog.text


# ------------------------------------------------------------------ HttpTts: the player


@respx.mock
async def test_stop_kills_the_player_and_the_sentence_reports_the_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PlaySync blocks, so the stop is a kill — and the kill is still reported, not hidden."""
    respx.post(f"{BASE}/audio/speech").mock(return_value=httpx.Response(200, content=WAV_BYTES))
    player = FakePlayer(block=True)
    tts = an_http_tts(monkeypatch, player)

    task = asyncio.create_task(tts.speak("Une phrase longue qui continue encore"))
    await wait_for(lambda: len(player.processes) == 1)
    await tts.stop()
    result = await task

    assert result.ok is False
    assert result.code == "interrupted"
    assert player.processes[0].killed is True
    assert wav_gone(player.commands[0]), "a killed player still gets its WAV cleaned up"


@respx.mock
async def test_the_mid_sentence_stop_kills_the_player_as_well(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pipeline asks for a mid-sentence stop, which is not this engine's shutdown stop.

    ``interrupt`` is a separate name on the ``Speaker`` contract because the system host cannot
    use its own ``stop()`` mid-sentence — that one queues behind the sentence it is meant to cut.
    For this client the two are the same act, and this test is what keeps "the same act" from
    quietly meaning "a method the pipeline calls and this class does not have": without it the
    click raises inside the pipeline and the sentence keeps playing.
    """
    respx.post(f"{BASE}/audio/speech").mock(return_value=httpx.Response(200, content=WAV_BYTES))
    player = FakePlayer(block=True)
    tts = an_http_tts(monkeypatch, player)

    task = asyncio.create_task(tts.speak("Une phrase qui dure trop longtemps"))
    await wait_for(lambda: len(player.processes) == 1)
    await tts.interrupt()
    result = await task

    assert result.ok is False
    assert result.code == "interrupted"
    assert player.processes[0].killed is True, "the words stopped, not just the promise to stop"


@respx.mock
async def test_cancelling_the_speak_task_kills_the_player_it_was_blocking(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(ADR-179 audit) ``disable()``, an engine swap and quit all CANCEL this task.

    ``CancelledError`` is a ``BaseException`` and used to unwind past the timeout arm without
    a kill, and the ``finally`` cleared ``self._player`` before ``stop()`` could find it — the
    orphaned host sat in ``PlaySync`` with the whole rest of the answer audible while the panel
    showed the voice off. This is the cancellation path no test in this family touched (grep
    ``CancelledError`` across the four voice test files answered zero before this row).
    """
    respx.post(f"{BASE}/audio/speech").mock(return_value=httpx.Response(200, content=WAV_BYTES))
    player = FakePlayer(block=True)
    tts = an_http_tts(monkeypatch, player)

    task = asyncio.create_task(tts.speak("Une phrase qu'une coupure doit taire"))
    await wait_for(lambda: len(player.processes) == 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    assert player.processes[0].killed is True, "the room went quiet, not just the task"
    assert tts._player is None


@respx.mock
async def test_a_stop_inside_the_spawn_window_kills_the_player_that_just_appeared(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """(ADR-179 audit) The stop button during the ~0.75-1.1 s this host takes to spawn.

    ``stop()`` inside the spawn await had no handle to kill — it set the flag and the play
    then walked straight into ``communicate``, sounding the entire remaining sentence before
    the flag "reported" it interrupted (``pipeline.interrupt`` even answered True, "there was
    a sentence to stop"). The flag now gets honoured the moment the player appears.
    """
    respx.post(f"{BASE}/audio/speech").mock(return_value=httpx.Response(200, content=WAV_BYTES))
    player = FakePlayer(block=True)
    tts = an_http_tts(monkeypatch, player)

    spawn_released = asyncio.Event()

    async def slow_spawn(command: list[str]) -> FakeProcess:
        process = await player(command)  # the FakePlayer bookkeeping, unchanged
        await spawn_released.wait()  # the person's stop lands inside this await
        return process

    monkeypatch.setattr(tts_http_module, "spawn_player", slow_spawn)

    task = asyncio.create_task(tts.speak("Une phrase qu'un bouton stop doit couper"))
    await wait_for(lambda: len(player.processes) == 1)
    await tts.stop()
    spawn_released.set()
    result = await task

    assert result.ok is False
    assert result.code == "interrupted"
    assert player.processes[0].killed is True, "the sentence was cut, not played and renamed"


@respx.mock
async def test_a_stop_during_the_request_starts_no_player_at_all(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stop that lands before the WAV arrives means "do not start one", not "kill none".

    ``stop()`` had no process to kill here, so the flag is the only thing carrying the
    request. Ignoring it plays the sentence a second after the person asked for quiet — and
    reports it as having been interrupted, which is a lie about the one thing they asked for.
    """
    asked = asyncio.Event()
    release = asyncio.Event()

    async def slow(_request: httpx.Request) -> httpx.Response:
        asked.set()
        await release.wait()
        return httpx.Response(200, content=WAV_BYTES)

    respx.post(f"{BASE}/audio/speech").mock(side_effect=slow)
    player = FakePlayer()
    tts = an_http_tts(monkeypatch, player)

    task = asyncio.create_task(tts.speak("Une phrase qu'on ne veut pas entendre"))
    await wait_for(lambda: asked.is_set())
    await tts.stop()
    release.set()
    result = await task

    assert result.ok is False
    assert result.code == "interrupted"
    assert player.commands == [], "no playback host was started for a stopped sentence"


@respx.mock
async def test_a_player_that_exits_nonzero_is_a_failure_with_a_code(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    respx.post(f"{BASE}/audio/speech").mock(return_value=httpx.Response(200, content=WAV_BYTES))
    player = FakePlayer(exit_code=2)
    tts = an_http_tts(monkeypatch, player)

    with caplog.at_level(logging.WARNING, logger="maximus.voice.tts_http"):
        result = await tts.speak("Bonjour")

    assert result.ok is False
    assert result.code == "player_failed"
    assert "SoundPlayer refused the file" in caplog.text
    assert wav_gone(player.commands[0])


# --------------------------------------------------------------------- HttpAsr: the wire


def an_http_asr(**overrides: Any) -> HttpAsr:
    settings: dict[str, Any] = {"base_url": BASE, "api_key": "sk-test", "model": "whisper-1"}
    settings.update(overrides)
    return HttpAsr(**settings)


def form_fields(request: httpx.Request) -> dict[str, str]:
    """The non-file form fields of a multipart request, decoded."""
    boundary = request.headers["content-type"].split("boundary=")[1].strip('"')
    fields: dict[str, str] = {}
    for part in request.content.split(b"--" + boundary.encode()):
        header, _, value = part.partition(b"\r\n\r\n")
        name = re.search(rb'name="([^"]+)"', header)
        if name is not None and b"filename" not in header:
            fields[name.group(1).decode()] = value.rstrip(b"\r\n").decode()
    return fields


@respx.mock
async def test_a_transcript_carries_the_answer_and_the_language_the_engine_named() -> None:
    route = respx.post(f"{BASE}/audio/transcriptions").mock(
        return_value=httpx.Response(
            200, json={"text": "où sont les toilettes", "language": "fr"}
        )
    )

    heard = await an_http_asr().recognize(PCM)

    assert heard.ok is True
    assert heard.text == "où sont les toilettes"
    assert heard.language == "fr"
    assert heard.latency_ms is not None, "measured by this process; the endpoint says nothing"
    request = route.calls[0].request
    assert request.headers["authorization"] == "Bearer sk-test"
    fields = form_fields(request)
    assert fields["model"] == "whisper-1"
    assert fields["response_format"] == "json"
    assert b'filename="speech.wav"' in request.content
    assert b"audio/wav" in request.content
    assert pcm_to_wav(PCM) in request.content, "the segment travels as a WAV of itself"


@respx.mock
async def test_an_empty_transcript_is_no_match_not_an_exception() -> None:
    respx.post(f"{BASE}/audio/transcriptions").mock(
        return_value=httpx.Response(200, json={"text": ""})
    )

    heard = await an_http_asr().recognize(PCM)

    assert heard.ok is False
    assert heard.code == "no_match"


@respx.mock
async def test_a_server_error_is_a_code_and_never_an_exception(
    caplog: pytest.LogCaptureFixture,
) -> None:
    respx.post(f"{BASE}/audio/transcriptions").mock(
        return_value=httpx.Response(500, json={"error": {"message": "model overloaded"}})
    )

    with caplog.at_level(logging.WARNING, logger="maximus.voice.asr_http"):
        heard = await an_http_asr().recognize(PCM)

    assert heard.ok is False
    assert heard.code == "http_500"
    assert "model overloaded" in caplog.text


@respx.mock
async def test_a_dead_endpoint_is_a_code_and_never_an_exception() -> None:
    respx.post(f"{BASE}/audio/transcriptions").mock(
        side_effect=httpx.ConnectError("connection refused")
    )

    heard = await an_http_asr().recognize(PCM)

    assert heard.ok is False
    assert heard.code == "transport_failed"


@respx.mock
async def test_a_slow_endpoint_times_out_as_a_code() -> None:
    respx.post(f"{BASE}/audio/transcriptions").mock(side_effect=httpx.ReadTimeout("no answer"))

    heard = await an_http_asr().recognize(PCM)

    assert heard.ok is False
    assert heard.code == "asr_timeout"


@respx.mock
async def test_the_pinned_language_is_sent_but_never_reported_as_detected() -> None:
    """A pinned language is a preference the person set; the answer's language is a fact."""
    route = respx.post(f"{BASE}/audio/transcriptions").mock(
        return_value=httpx.Response(200, json={"text": "bonjour"})
    )

    heard = await an_http_asr(language="fr").recognize(PCM)

    assert form_fields(route.calls[0].request)["language"] == "fr"
    assert heard.ok is True
    assert heard.language is None


@respx.mock
async def test_set_language_moves_the_next_request() -> None:
    route = respx.post(f"{BASE}/audio/transcriptions").mock(
        return_value=httpx.Response(200, json={"text": "hallo"})
    )
    asr = an_http_asr()

    await asr.recognize(PCM)
    asr.set_language("de")
    await asr.recognize(PCM)

    assert "language" not in form_fields(route.calls[0].request)
    assert form_fields(route.calls[1].request)["language"] == "de"


@respx.mock
async def test_an_empty_address_is_a_code_not_an_exception(
    caplog: pytest.LogCaptureFixture,
) -> None:
    route = respx.post(f"{BASE}/audio/transcriptions").mock(
        return_value=httpx.Response(200, json={"text": "bonjour"})
    )

    with caplog.at_level(logging.WARNING, logger="maximus.voice.asr_http"):
        heard = await an_http_asr(base_url="").recognize(PCM)

    assert heard.ok is False
    assert heard.code == "no_base_url"
    assert route.call_count == 0
    assert "[voice].asr_base_url" in caplog.text


# ------------------------------------------------------- the pipeline builds and re-builds


SPEAKERS: list[FakeSpeaker] = []
RECOGNISERS: list[FakeHttpAsr] = []


class FakeSpeaker:
    """Both speaker contracts in one base; the subclasses say which engine they stand for."""

    def __init__(self, *, shell: str, voice: str = "", rate: int = 0) -> None:
        self.shell = shell
        self.rate = rate
        self.stopped = False
        self.interrupted = False
        self.closed = False
        self.params: list[tuple[int | None, int | None]] = []
        self.spoken: list[str] = []

    async def speak(self, text: str, *, voice: str | None = None) -> Spoken:
        self.spoken.append(text)
        return Spoken(ok=True, ms=10, voice=voice)

    async def set_params(self, *, rate: int | None = None, volume: int | None = None) -> None:
        self.params.append((rate, volume))

    async def stop(self) -> None:
        self.stopped = True

    async def interrupt(self) -> None:
        # Recorded apart from `stop` on purpose: the two are different promises, and a test that
        # let them share a flag could not tell a mid-sentence stop from a shutdown one.
        self.interrupted = True

    async def close(self) -> None:
        self.closed = True


class FakeSystemSpeaker(FakeSpeaker):
    """Stands in for ``TtsHost`` with exactly its constructor shape."""

    def __init__(self, *, shell: str, voice: str = "", rate: int = 0, volume: int = 100) -> None:
        super().__init__(shell=shell, voice=voice, rate=rate)
        SPEAKERS.append(self)


class FakeHttpSpeaker(FakeSpeaker):
    """Stands in for ``HttpTts``; records what the pipeline asked it to talk to."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str = "",
        model: str = "",
        voice: str = "",
        rate: int = 0,
        shell: str | None = None,
    ) -> None:
        super().__init__(shell=shell or "", voice=voice, rate=rate)
        self.base_url = base_url
        self.api_key = api_key
        self.model = model
        SPEAKERS.append(self)


class FakeHttpAsr:
    """The recogniser half of a rebuild: constructed, not called."""

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str = "",
        model: str = "whisper-1",
        language: str = "",
        timeout_s: float = 20.0,
    ) -> None:
        self.base_url = base_url
        self.model = model
        RECOGNISERS.append(self)

    async def recognize(self, pcm: bytes, *, sample_rate: int = 16_000) -> Recognition:
        return Recognition(ok=False, code="no_match")


class FakeAsrHost:
    """Stands in for ``AsrClient`` so a hand-built fixture never reaches a real host."""

    def __init__(
        self, *, shell: str, timeout_s: float = 20.0, language: str = ""
    ) -> None:  # fmt: skip
        self.shell = shell
        self.language = language

    async def recognize(self, pcm: bytes, *, sample_rate: int = 16_000) -> Recognition:
        return Recognition(ok=False, code="no_match")


@pytest.fixture
def fake_engines(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(pipeline_module, "TtsHost", FakeSystemSpeaker)
    monkeypatch.setattr(pipeline_module, "HttpTts", FakeHttpSpeaker)
    monkeypatch.setattr(pipeline_module, "AsrClient", FakeAsrHost)
    monkeypatch.setattr(pipeline_module, "HttpAsr", FakeHttpAsr)
    SPEAKERS.clear()
    RECOGNISERS.clear()
    yield


#: Probe-shaped rather than hand-built: ``asr_engine`` set is what a real probe answers, and
#: the live-patch path only has an old engine answer to override when there is one.
PROBED_MACHINE = VoiceAvailability(
    shell=POWERSHELL,
    ffmpeg=FFMPEG,
    devices=(DEVICE,),
    voices=("Microsoft Hortense Desktop",),
    voice_locales={"Microsoft Hortense Desktop": "fr-FR"},
    asr_language="fr-FR",
    asr_recognizer="MS-1036-80-DESK",
    asr_engine="system:MS-1036-80-DESK",
)


def a_config(**overrides: Any) -> VoiceConfig:
    """The configuration ``a_pipeline`` starts on, with the named fields moved.

    ``tts_engine`` is pinned to ``system`` rather than inherited: the shipped default is ``piper``
    now, and ``PROBED_MACHINE`` above registers a System.Speech voice and no Piper files. A patch
    built from the bare default would move the engine as well as the field under test, and a test
    about a rate would end up asserting about a rebuild it never asked for.
    """
    return VoiceConfig(**{"tts_engine": "system", **overrides})


def a_pipeline(bus: EventBus) -> VoicePipeline:
    return VoicePipeline(
        config=a_config(),
        availability=PROBED_MACHINE,
        runtime=make_runtime(FakeProvider(), bus),
        bus=bus,
    )


async def test_a_live_engine_change_rebuilds_the_speaker_and_retires_the_old_one(
    bus: EventBus, fake_engines: None, caplog: pytest.LogCaptureFixture
) -> None:
    pipeline = a_pipeline(bus)
    (first,) = SPEAKERS
    assert isinstance(first, FakeSystemSpeaker)

    with caplog.at_level(logging.INFO, logger="maximus.voice"):
        pipeline.apply_config(a_config(tts_engine="openai", tts_base_url=BASE, tts_model=MODEL))

    assert len(SPEAKERS) == 2
    second = SPEAKERS[1]
    assert isinstance(second, FakeHttpSpeaker)
    assert second.base_url == BASE and second.model == MODEL
    await wait_for(lambda: first.stopped and first.closed)
    assert "speech output is now" in caplog.text

    # The pipeline talks to the new one, not merely about it.
    result = await pipeline.speak("Bonjour")
    assert result.ok and second.spoken == ["Bonjour"]
    assert first.spoken == []
    await pipeline.shutdown()


async def test_a_rate_change_reaches_the_speaker_without_rebuilding_it(
    bus: EventBus, fake_engines: None
) -> None:
    """A rate is a parameter, not an engine: the live speaker takes it, no new object."""
    pipeline = a_pipeline(bus)
    (only,) = SPEAKERS

    pipeline.apply_config(a_config(tts_rate=-3))

    assert len(SPEAKERS) == 1
    assert pipeline._tts is only
    await wait_for(lambda: only.params == [(-3, 100)])
    await pipeline.shutdown()


async def test_a_live_asr_change_rebuilds_the_recogniser(
    bus: EventBus, fake_engines: None, caplog: pytest.LogCaptureFixture
) -> None:
    pipeline = a_pipeline(bus)
    assert RECOGNISERS == [], "the startup build followed the probe's system engine"

    with caplog.at_level(logging.INFO, logger="maximus.voice"):
        pipeline.apply_config(a_config(asr_engine="openai", asr_base_url=BASE))

    assert len(RECOGNISERS) == 1
    assert RECOGNISERS[0].base_url == BASE
    assert "speech input is now" in caplog.text
    await pipeline.shutdown()
