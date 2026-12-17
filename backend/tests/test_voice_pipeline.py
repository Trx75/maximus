"""The voice pipeline: what the microphone, the recogniser and the voice may do together.

The pipeline is where the voice claims either hold up or fall apart, and none of it needs a
microphone: capture, the recogniser and synthesis are processes with narrow contracts, so the
fakes below implement exactly those contracts and nothing else.

What these tests exist to protect is the difference between three things that look identical
in a UI: nobody spoke, the microphone is broken, and the assistant heard something and said
nothing. The first is a result, the second is an error that names the device, and the third
is a bug this build refuses to have.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from array import array
from collections.abc import AsyncIterator, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any, ClassVar

import pytest

from maximus.agent.runtime import TurnRuntime
from maximus.config import VoiceConfig
from maximus.events import Event
from maximus.llm.types import ContentDelta
from maximus.server.bus import EventBus
from maximus.voice import pipeline as pipeline_module
from maximus.voice.asr import Recognition
from maximus.voice.audio import frame_bytes, rms
from maximus.voice.availability import VoiceAvailability
from maximus.voice.capture import CaptureError, CaptureFailure
from maximus.voice.hostproc import HostError
from maximus.voice.pipeline import VoicePipeline
from maximus.voice.tts import Spoken
from tests.conftest import FakeProvider, collect, make_runtime, types_of, wait_for, wait_idle

DEVICE = "Microphone (USB 2.0 Camera)"
OTHER = "Microphone (NVIDIA Broadcast)"
VOICE = "Microsoft Hortense Desktop"

FRAME_MS = 30
ONE = frame_bytes(FRAME_MS)
SILENCE = bytes(ONE)
# 4096/32768 = 0.125: above the shipped 0.03 threshold by the same margin real speech sits
# above it (measured p90 0.15), and far below full scale.
LOUD = array("h", [4096] * (ONE // 2)).tobytes()

#: Timings an automated suite can wait through. The defaults are tuned for a room, not for a
#: test; the shape of the state machine is the same at either scale.
FAST = {
    "vad_open_ms": 60,
    "vad_hangover_ms": 100,
    "vad_min_speech_ms": 100,
    "max_segment_ms": 1_000,
    "preroll_ms": 60,
}


def a_config(**overrides: Any) -> VoiceConfig:
    # ``system`` is written rather than inherited. The shipped default moved to ``piper``, and
    # every machine these tests describe is a System.Speech one — ``FULL_MACHINE`` below registers
    # two SAPI voices and no Piper files, so a fixture left on the default would build a pipeline
    # with no speaker at all and fail on the engine rather than on the behaviour under test. The
    # Piper path is tested against a machine that has Piper voices, in ``test_voice_piper.py``.
    #
    # ``wake_word: False`` is written for the same reason since ADR-197: the shipped default
    # flipped to ON (the person ruled the gate on after his fresh-VM report), and this fixture is
    # the file's "no wake word" world — every test above the wake section states it runs matcher-
    # off, and that premise is now a fixture choice, not a default. The gate-on world starts from
    # ``wake_config`` below. That the bare ``VoiceConfig()`` now arms the gate is itself pinned in
    # ``test_settings.py``, not here.
    return VoiceConfig(
        **{"auto_speak": False, "tts_engine": "system", "wake_word": False, **FAST, **overrides}
    )


FULL_MACHINE = VoiceAvailability(
    shell=r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
    ffmpeg=r"C:\Program Files (x86)\ffmpeg\bin\ffmpeg.exe",
    devices=(DEVICE, OTHER),
    voices=(VOICE, "Microsoft Zira Desktop"),
    default_voice=VOICE,
    # Measured on this machine, and the only thing a language can be matched to: the locale the
    # synthesiser reports for each voice. Without it the pipeline cannot honour a language pick
    # and says so, rather than assuming Hortense is the French one because it sounds like one.
    voice_locales={VOICE: "fr-FR", "Microsoft Zira Desktop": "en-US"},
    asr_language="fr-FR",
    asr_recognizer="MS-1036-80-DESK",
)


class FakeCapture:
    """A microphone with a script: frames from a queue, then it blocks like a live one does.

    The blocking matters. A capture that ran out of frames would end the loop and put the
    pipeline into ``error``, and a test asserting on the transcript would pass for the wrong
    reason.
    """

    #: Every scripted value is set by ``reset`` below rather than defaulted on the class, so
    #: no test can read another test's leftovers.
    frames: asyncio.Queue[bytes]
    open_error: CaptureError | None
    read_error: CaptureError | None
    instances: list[FakeCapture]

    def __init__(
        self, *, ffmpeg: str, device: str, sample_rate: int = 16_000, frame_ms: int = FRAME_MS
    ) -> None:
        self.ffmpeg = ffmpeg
        self.device = device
        self.frame_ms = frame_ms
        self.closed = False
        self.opened = False
        FakeCapture.instances.append(self)

    async def open(self) -> None:
        if FakeCapture.open_error is not None:
            raise FakeCapture.open_error
        self.opened = True

    async def read_frame(self) -> bytes:
        if FakeCapture.read_error is not None:
            raise FakeCapture.read_error
        # Waiting on a queue, not on a timer: an empty queue is a microphone that has been
        # opened and has nothing to say, which is the state a real capture sits in for hours.
        # Returning b"" or raising here would end the loop and read as a dead device.
        return await FakeCapture.frames.get()

    async def close(self) -> None:
        self.closed = True


class FakeAsr:
    """The recogniser contract: PCM in, one ``Recognition`` out, or a ``HostError``."""

    results: list[Recognition]
    heard: list[bytes]
    delay_s: float
    error: HostError | None
    #: The language each recogniser was built with — the same record kept for the synthesiser,
    #: because the question ("does the pin reach the thing that hears?") is the same question.
    requested: list[str]

    def __init__(
        self, *, shell: str, timeout_s: float = 20.0, language: str = ""
    ) -> None:  # fmt: skip
        self.shell = shell
        self.timeout_s = timeout_s
        FakeAsr.requested.append(language)

    async def recognize(self, pcm: bytes, *, sample_rate: int = 16_000) -> Recognition:
        FakeAsr.heard.append(pcm)
        # The delay comes before the failure, because that is the order the real host has it: a
        # timeout is 20 s of nothing and then an error, not an error that arrives instantly. A
        # test that needs to know what the pipeline does with a segment that fails *later* —
        # while the assistant is already answering — has to be able to say "later".
        if FakeAsr.delay_s:
            await asyncio.sleep(FakeAsr.delay_s)
        if FakeAsr.error is not None:
            raise FakeAsr.error
        if FakeAsr.results:
            return FakeAsr.results.pop(0)
        return Recognition(ok=True, text="où sont les toilettes", confidence=0.61, language="fr-FR")


class FakeTts:
    """One sentence in, one ``Spoken`` out. ``block`` holds the sentence open on purpose."""

    spoken: list[str]
    params: list[tuple[int | None, int | None]]
    #: The voice each sentence was *asked* to use, in order. Kept apart from `Spoken.voice`,
    #: which this fake invents: the question here is which voice the pipeline chose, and a fake
    #: that reported its own guess would answer it with a guess.
    requested: list[str | None]
    block: asyncio.Event | None
    instances: list[FakeTts]

    def __init__(self, *, shell: str, voice: str = "", rate: int = 0, volume: int = 100) -> None:
        self.voice = voice
        self.stopped = False
        #: Set by the mid-sentence stop, kept apart from `stopped`: the two are different
        #: promises, and one flag could not tell "the engine was retired" from "a person asked
        #: for quiet".
        self.interrupted = False
        FakeTts.instances.append(self)

    async def speak(self, text: str, *, voice: str | None = None) -> Spoken:
        FakeTts.spoken.append(text)
        FakeTts.requested.append(voice)
        if FakeTts.block is not None:
            await FakeTts.block.wait()
        return Spoken(ok=True, ms=120, voice=voice or VOICE)

    async def set_params(self, *, rate: int | None = None, volume: int | None = None) -> None:
        FakeTts.params.append((rate, volume))

    async def stop(self) -> None:
        self.stopped = True

    async def interrupt(self) -> None:
        # A real host's interrupt ends the sentence because the process behind it dies. This fake
        # has no process, so it ends the sentence the only way it was holding it open: by
        # releasing the block. Without this line the fake would report a stop and stay talking.
        self.interrupted = True
        if FakeTts.block is not None:
            FakeTts.block.set()


@pytest.fixture(autouse=True)
def fake_hosts(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Swap the three process-backed parts for the fakes, and put the real ones back after.

    Patched rather than assigned: an assignment would leave the fakes wired in for every
    later module in the session, so a test in another file would be talking to a fake
    microphone without meaning to.
    """
    monkeypatch.setattr(pipeline_module, "PcmCapture", FakeCapture)
    monkeypatch.setattr(pipeline_module, "AsrClient", FakeAsr)
    monkeypatch.setattr(pipeline_module, "TtsHost", FakeTts)
    reset()
    yield


def reset() -> None:
    """Fresh scripts for every fake, so no test inherits another one's leftovers."""
    FakeCapture.frames = asyncio.Queue()
    FakeCapture.open_error = None
    FakeCapture.read_error = None
    FakeCapture.instances = []
    FakeAsr.results = []
    FakeAsr.heard = []
    FakeAsr.delay_s = 0.0
    FakeAsr.error = None
    FakeAsr.requested = []
    FakeTts.spoken = []
    FakeTts.params = []
    FakeTts.requested = []
    FakeTts.block = None
    FakeTts.instances = []


def build(
    bus: EventBus,
    *,
    config: VoiceConfig | None = None,
    availability: VoiceAvailability = FULL_MACHINE,
    provider: FakeProvider | None = None,
    data_dir: Path | None = None,
) -> tuple[VoicePipeline, TurnRuntime, FakeProvider]:
    provider = provider or FakeProvider()
    runtime = make_runtime(provider, bus)
    pipeline = VoicePipeline(
        config=config or a_config(),
        availability=availability,
        runtime=runtime,
        bus=bus,
        data_dir=data_dir,
    )
    return pipeline, runtime, provider


@pytest.fixture
async def voice(bus: EventBus) -> AsyncIterator[VoicePipeline]:
    """A pipeline over a full machine, shut down afterwards whatever the test asserted."""
    pipeline, _, _ = build(bus)
    yield pipeline
    await pipeline.shutdown()


def feed(*kinds: str) -> None:
    """Queue frames by name: ``feed("silence", "loud", "loud", "silence")``."""
    for kind in kinds:
        FakeCapture.frames.put_nowait(LOUD if kind == "loud" else SILENCE)


def state_of(pipeline: VoicePipeline) -> str:
    """The pipeline's state, as a plain string.

    Read through a function rather than inline: mypy narrows a ``VoiceState`` literal after
    one comparison and then calls the next comparison non-overlapping, and "the state changed
    between these two reads" is precisely what half of these tests are about.
    """
    return str(pipeline.state)


class Watcher:
    """A live view of the bus.

    ``voice.state`` is deliberately not replayed, so a test that wants it has to be listening
    when it happens - which is also what the UI has to do.
    """

    def __init__(self, bus: EventBus) -> None:
        self._sub = bus.subscribe(replay_from=bus.last_seq)
        self.events: list[Event] = []

    async def wait_for_state(self, state: str, timeout_s: float = 2.0) -> dict[str, Any]:
        """The first frame that puts the pipeline in ``state``."""
        return await self._first(lambda e: e.payload.get("state") == state, timeout_s)

    async def wait_for_detail(self, fragment: str, timeout_s: float = 2.0) -> dict[str, Any]:
        """The first state frame carrying ``fragment`` - the code, in the tool's own words.

        Waiting on the state alone would pass on the ordinary ``idle`` that follows opening
        the microphone rather than the one that reports a dead recogniser.
        """
        return await self._first(
            lambda e: fragment in str(e.payload.get("detail") or ""), timeout_s
        )

    async def wait_for_type(self, event_type: str, timeout_s: float = 2.0) -> dict[str, Any]:
        """The first frame of ``event_type``, whatever its payload.

        Separate from `wait_for_state` because the bus carries more than state: a live voice
        setting answers with a fresh `voice.status`, and a watcher that could only see state
        frames would be watching half the conversation and reporting the half it saw.
        """
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while True:
            await self._drain(max(0.0, deadline - loop.time()))
            for event in self.events:
                if event.type == event_type:
                    return dict(event.payload)
            if loop.time() > deadline:
                seen = [e.type for e in self.events]
                msg = f"no {event_type} frame; saw {seen}"
                raise AssertionError(msg)

    async def _first(self, match: Any, timeout_s: float) -> dict[str, Any]:
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        while True:
            await self._drain(max(0.0, deadline - loop.time()))
            for event in self.events:
                if event.type == "voice.state" and match(event):
                    return dict(event.payload)
            if loop.time() > deadline:
                msg = f"no voice.state matching; saw {self.states()}"
                raise AssertionError(msg)

    async def settle(self, wait_s: float = 0.15) -> None:
        """Drain whatever is queued. A subscriber has to read, or it has seen nothing."""
        await self._drain(wait_s)

    async def _drain(self, wait_s: float) -> None:
        with contextlib.suppress(TimeoutError):
            self.events.append(await asyncio.wait_for(self._sub.queue.get(), timeout=wait_s))

    def states(self) -> list[str]:
        return [
            str(e.payload["state"]) for e in self.events if e.type == "voice.state"
        ]  # fmt: skip


# ---------------------------------------------------------------------------- discovery


def test_the_status_a_new_connection_gets_is_the_probe_answer(voice: VoicePipeline) -> None:
    """The UI decides whether to draw a microphone from this, so it carries the machine."""
    status = voice.status()
    assert status.available == ("voice.tts", "voice.asr", "voice.capture")
    assert status.devices == (DEVICE, OTHER)
    assert status.language == "fr-FR"
    assert status.state == "off"


async def test_the_microphone_starts_closed_and_the_control_is_what_opens_it(
    bus: EventBus,
) -> None:
    """Launch does not open a microphone; the status bar does.

    The chip reads "mic off" because the pipeline's own initial state is ``off``, and
    ``start()`` — the call the entry point makes at launch — only opens it if the configuration
    asked for that. The shipped default is closed, and on 2026-10-17 the person at this machine
    asked for the running instance to start that way too: the development ``config.toml`` said
    ``enabled = true``, which is why the window came up listening.
    """
    pipeline, _, _ = build(bus, config=a_config())
    assert state_of(pipeline) == "off", "the state a new window is shown before anyone clicks"

    assert await pipeline.start() is False, "launch was not asked for a microphone, so none opened"
    assert FakeCapture.instances == [], "not even a capture object was built"
    assert state_of(pipeline) == "off"

    assert await pipeline.enable() is True, "and the control still opens it on the same pipeline"
    assert pipeline.running is True
    await pipeline.shutdown()


def test_a_machine_with_nothing_installed_advertises_no_control() -> None:
    pipeline, _, _ = build(EventBus(replay_size=64), availability=VoiceAvailability())
    assert pipeline.capabilities() == ()


async def test_a_microphone_needs_a_recogniser_before_it_is_offered(bus: EventBus) -> None:
    """No recogniser means no microphone, and one that records into nothing is a fake control.

    The message names the recogniser rather than the shell. That is not cosmetics: Whisper needs
    no PowerShell at all, so "powershell.exe was not found" would send a user to install
    something their machine already has while the actual gap is a model nobody fetched.
    """
    pipeline, _, _ = build(bus, availability=VoiceAvailability(ffmpeg="ffmpeg", devices=(DEVICE,)))
    watch = Watcher(bus)
    assert await pipeline.enable() is False
    payload = await watch.wait_for_state("error")
    assert "recogniser" in str(payload["detail"])
    assert FakeCapture.instances == [], "and no capture process was started"


async def test_a_device_that_is_not_there_is_refused_with_the_name_in_it(
    voice: VoicePipeline, bus: EventBus
) -> None:
    """A typo in the config must not look like a broken microphone.

    The names this machine actually has go in the message, because that is the difference
    between a user fixing a setting and a user reinstalling the app.
    """
    watch = Watcher(bus)
    assert await voice.enable("Microphone (Does Not Exist)") is False
    payload = await watch.wait_for_state("error")
    detail = str(payload["detail"])
    assert "Microphone (Does Not Exist)" in detail
    assert DEVICE in detail and OTHER in detail
    assert FakeCapture.instances == []


# ----------------------------------------------------------------- which microphone


def a_machine(**overrides: Any) -> VoiceAvailability:
    """The measured machine with one fact about it changed."""
    return replace(FULL_MACHINE, **overrides)


async def device_that_opens(
    bus: EventBus, *, availability: VoiceAvailability, config: VoiceConfig
) -> str | None:
    """The device string the capture process was actually handed, or ``None`` if none opened.

    ``enable`` returns as soon as the capture task exists, and the task is what constructs
    the capture object, so the instance has to be waited for rather than read.
    """
    pipeline, _, _ = build(bus, availability=availability, config=config)
    try:
        if not await pipeline.enable():
            return None
        await wait_for(lambda: bool(FakeCapture.instances))
        return FakeCapture.instances[-1].device
    finally:
        await pipeline.shutdown()


async def test_the_microphone_windows_calls_the_default_is_the_one_that_opens(
    bus: EventBus,
) -> None:
    """The whole point of asking the operating system instead of ffmpeg.

    The two enumerate this machine's microphones in opposite orders — measured, ffmpeg lists
    the camera first and Windows lists it last — so with Windows calling the *other* one the
    default, "take the first device" and "take the user's microphone" are different answers.
    This test is the second one.
    """
    machine = a_machine(default_capture=OTHER, default_capture_role="console")
    assert machine.devices == (DEVICE, OTHER), "ffmpeg's order, unchanged by the default"
    assert await device_that_opens(bus, availability=machine, config=a_config()) == OTHER


async def test_a_configured_device_beats_the_operating_system_default(bus: EventBus) -> None:
    """Naming a device is the only way to say "not the one Windows prefers"."""
    machine = a_machine(default_capture=OTHER, default_capture_role="console")
    config = a_config(capture_device=DEVICE)
    assert await device_that_opens(bus, availability=machine, config=config) == DEVICE


async def test_a_configured_name_that_differs_only_in_case_reaches_ffmpeg_as_ffmpeg_spells_it(
    bus: EventBus,
) -> None:
    """The configured spelling is a lookup key; ffmpeg's spelling is what gets exec'd.

    dshow matches on the exact string, so handing it the user's capitalisation would be a
    device-not-found error for a device that is plainly there.
    """
    config = a_config(capture_device="  microphone (USB 2.0 CAMERA) ")
    assert await device_that_opens(bus, availability=a_machine(), config=config) == DEVICE


async def test_no_default_reported_falls_back_to_the_first_listed_device_and_says_which(
    bus: EventBus, caplog: pytest.LogCaptureFixture
) -> None:
    """The fallback survives, but it no longer passes for knowledge.

    The chosen device and the reason for choosing it go to the log, because "which microphone
    is this" is a question the user is entitled to ask of a machine where the default could
    not be read.
    """
    with caplog.at_level(logging.INFO, logger="maximus.voice"):
        opened = await device_that_opens(
            bus, availability=a_machine(default_capture=None, default_capture_role=None),
            config=a_config(),
        )
    assert opened == DEVICE
    lines = [record.message for record in caplog.records if "capture device" in record.message]
    assert lines and "first device ffmpeg lists" in lines[0]


async def test_a_microphone_plugged_in_after_boot_opens_without_a_restart(
    bus: EventBus, monkeypatch: pytest.MonkeyPatch
) -> None:
    """(C12, 2026-11-12 audit) The boot probe's list is not the machine forever.

    The camera microphone was unplugged and a USB one plugged in while the app ran, and the
    person typed the new name into the settings. The enable click resolved it against the
    frozen boot tuple: the microphone sitting on the desk was "not there", the refusal
    recited the dead camera's name, and a restart was the fix nobody said out loud. The
    enable path re-runs the bounded ``-list_devices`` first now; this fixture's ffmpeg
    answers with the machine as it is now. ``raising=False`` because the pre-fix module has
    no such name to patch - the red is the outcome (the person's microphone not opening),
    not a missing attribute.
    """
    monkeypatch.setattr(
        pipeline_module, "list_devices", lambda ffmpeg: ((OTHER,), None), raising=False
    )
    machine = a_machine(default_capture=None, default_capture_role=None, devices=(DEVICE,))
    config = a_config(capture_device=OTHER)
    opened = await device_that_opens(bus, availability=machine, config=config)
    assert opened == OTHER, "the hot-plugged microphone, named by the person, opened"


async def test_an_honest_empty_relisting_refuses_instead_of_opening_a_dead_name(
    bus: EventBus, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The re-listing is two-way: what came out as well as what went in.

    An ffmpeg that answers honestly "no capture devices" - every microphone unplugged since
    boot - is taken at its word, and the enable is refused with the sentence that says so.
    The stale boot list used to open a name the machine had just listed as absent; the red
    this pin saw at HEAD was that dead capture opening.
    """
    monkeypatch.setattr(
        pipeline_module,
        "list_devices",
        lambda ffmpeg: ((), CaptureFailure("no_devices", "ffmpeg reported no audio devices")),
        raising=False,
    )
    opened = await device_that_opens(bus, availability=a_machine(), config=a_config())
    assert opened is None, "the boot list's microphone is not on the machine any more"


async def test_an_ffmpeg_that_stops_answering_keeps_the_boot_certified_list(
    bus: EventBus, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A re-listing is an upgrade, not a new dependency that can break enable.

    The boot probe certified the machine already; an ffmpeg that fails to answer this time
    is stepped over with a log line, not a refusal - the microphone that worked at boot stays
    openable through a bad moment in one listing. This pin was green the day it was written
    and is recorded as seam insurance, not as a fail-first scar.
    """
    monkeypatch.setattr(
        pipeline_module,
        "list_devices",
        lambda ffmpeg: ((), CaptureFailure("ffmpeg_failed", "TimeoutExpired: 15 s")),
        raising=False,
    )
    opened = await device_that_opens(bus, availability=a_machine(), config=a_config())
    assert opened == DEVICE


async def test_the_status_a_new_connection_gets_names_the_default(bus: EventBus) -> None:
    """Before the mic opens, the UI can still answer "which microphone would this use"."""
    pipeline, _, _ = build(
        bus, availability=a_machine(default_capture=OTHER, default_capture_role="console")
    )
    try:
        assert pipeline.status().default_device == OTHER
    finally:
        await pipeline.shutdown()


# ------------------------------------------------------------------------ listening in


async def test_a_segment_of_speech_becomes_a_transcript_and_a_turn(
    voice: VoicePipeline, bus: EventBus
) -> None:
    watch = Watcher(bus)
    feed(*(["silence"] * 3 + ["loud"] * 4 + ["silence"] * 5))
    assert await voice.enable() is True
    await wait_for(lambda: len(FakeAsr.heard) == 1)

    events = collect(bus)
    assert "voice.transcript" in types_of(events)
    transcript = next(e for e in events if e["type"] == "voice.transcript")
    assert transcript["payload"]["text"] == "où sont les toilettes"
    assert transcript["payload"]["confidence"] == 0.61

    started = next(e for e in events if e["type"] == "turn.started")
    assert started["payload"]["text"] == "où sont les toilettes", "the turn came from the mic"

    await wait_for(lambda: state_of(voice) == "idle")
    await watch.wait_for_state("recognising")
    assert "listening" in watch.states()


async def test_the_preroll_keeps_the_consonant_that_started_the_word(
    voice: VoicePipeline,
) -> None:
    """``speech_start`` arrives one ``open_ms`` late, so the buffer has to reach back.

    Without the preroll the recogniser is handed audio from the middle of the first word, and
    the transcript is wrong in a way no log line explains.
    """
    feed(*(["silence"] * 3 + ["loud"] * 4 + ["silence"] * 5))
    await voice.enable()
    await wait_for(lambda: len(FakeAsr.heard) == 1)

    pcm = FakeAsr.heard[0]
    assert len(pcm) >= 6 * ONE, "2 preroll + 4 voiced, plus the trailing hangover frames"
    assert rms(pcm[:ONE]) == 0.0, "the frame before the speech is in the segment"
    assert rms(pcm[2 * ONE : 3 * ONE]) > 0.01, "and so is the first voiced frame"


async def test_silence_is_reported_as_no_speech_and_never_as_a_transcript(
    voice: VoicePipeline, bus: EventBus, caplog: pytest.LogCaptureFixture
) -> None:
    """Measured: a quiet room produces ``no_match``. That is an answer, not a failure.

    The two things a user cannot tell apart from the UI - "nobody spoke" and "the microphone
    is dead" - have to stay apart in the log.
    """
    FakeAsr.results = [Recognition(ok=False, code="no_match", language="fr-FR")]
    feed(*(["loud"] * 4 + ["silence"] * 5))
    with caplog.at_level(logging.INFO, logger="maximus.voice"):
        await voice.enable()
        await wait_for(lambda: len(FakeAsr.heard) == 1)
        await wait_for(lambda: "no speech in" in caplog.text)

    assert "voice.transcript" not in types_of(collect(bus))
    assert state_of(voice) == "idle", "a quiet room is not an error"


async def test_a_broken_recogniser_is_an_error_that_leaves_the_microphone_open(
    voice: VoicePipeline, bus: EventBus
) -> None:
    """One bad utterance must not become a dead microphone.

    The host is restarted by the next segment; going to ``error`` and staying there would
    need an app restart to hear anything again.
    """
    watch = Watcher(bus)
    FakeAsr.error = HostError("host_timeout", "asr-host.ps1 did not answer within 20s")
    feed(*(["loud"] * 4 + ["silence"] * 5))
    await voice.enable()
    await wait_for(lambda: len(FakeAsr.heard) == 1)
    payload = await watch.wait_for_detail("host_timeout")

    assert payload["state"] == "idle", "the microphone stays where a user can use it again"
    assert "host_timeout" in str(payload["detail"]), "the code is reported, not swallowed"
    assert FakeCapture.instances[0].closed is False


async def test_a_failed_segment_does_not_announce_an_idle_microphone_over_a_voice_that_is_talking(
    voice: VoicePipeline, bus: EventBus, caplog: pytest.LogCaptureFixture
) -> None:
    """By the time the segment fails, the state belongs to somebody else.

    A segment can still be in the recogniser when the answer to an earlier exchange starts
    playing: the half-duplex gate closes the microphone, but the task already running keeps
    running, and a real host takes its 20 s to time out. The handler used to write ``idle`` over
    whatever was there, so the panel read "ready" while the room was not, and the one place the
    UI looks stopped saying the assistant was talking. The failure is still logged — what it lost
    is the right to repaint.
    """
    FakeAsr.delay_s = 0.4
    FakeAsr.error = HostError("host_timeout", "asr-host.ps1 did not answer within 20s")
    feed(*(["loud"] * 4 + ["silence"] * 5))
    with caplog.at_level(logging.WARNING, logger="maximus.voice"):
        await voice.enable()
        await wait_for(lambda: len(FakeAsr.heard) == 1)
        await wait_for(lambda: state_of(voice) == "recognising")

        FakeTts.block = asyncio.Event()
        speaking = asyncio.create_task(voice.speak("Voici la réponse."))
        await wait_for(lambda: state_of(voice) == "speaking")
        await asyncio.sleep(0.6)  # the recogniser gives up while the voice is still talking

        assert state_of(voice) == "speaking", (
            "one bad segment of audio does not get to announce a ready microphone over a voice "
            "that is still talking"
        )
        assert "recognition failed" in caplog.text, (
            "the failure is still reported — what it lost is the right to repaint"
        )

        FakeTts.block.set()
        assert (await speaking).ok


async def test_a_segment_that_fails_mid_sentence_leaves_the_panel_ready_when_the_voice_ends(
    voice: VoicePipeline, bus: EventBus
) -> None:
    """An activity is not a condition to restore.

    The mirror of the guard above: the failed segment is not allowed to write its own "idle" over
    a voice that is talking, so the only write that can still land is the one ``speak`` makes on
    its way out — and that write used to hand back the state it found on entry, which here was
    "recognising". By then the recogniser had already returned, so the panel was left reading
    "recognising" over a microphone recognising nothing, and nothing was left to correct it: the
    capture loop publishes a state only when a VAD event ends a segment, and no segment was in
    flight. Measured against the pre-fix restore (``recognising`` handed back as it was), the
    state after the sentence is ``recognising`` and it stays that way for as long the test looks.
    A state is a fact about the microphone, and "a recogniser was running a moment ago" is not one.
    """
    FakeAsr.delay_s = 0.4
    FakeAsr.error = HostError("host_timeout", "asr-host.ps1 did not answer within 20s")
    feed(*(["loud"] * 4 + ["silence"] * 5))
    await voice.enable()
    await wait_for(lambda: len(FakeAsr.heard) == 1)
    await wait_for(lambda: state_of(voice) == "recognising")

    FakeTts.block = asyncio.Event()
    speaking = asyncio.create_task(voice.speak("Voici la réponse."))
    await wait_for(lambda: state_of(voice) == "speaking")
    await asyncio.sleep(0.6)  # the recogniser gives up while the voice is still talking
    assert state_of(voice) == "speaking", "the sentence still owns the panel while it plays"

    FakeTts.block.set()
    assert (await speaking).ok
    assert state_of(voice) == "idle", (
        "the recogniser that failed is not an activity to restore: the panel goes back to the one "
        "state a person can act on, and the microphone is still running under it"
    )
    assert voice.running is True
    await asyncio.sleep(0.2)
    assert state_of(voice) == "idle", "and nothing resurrects the interrupted recogniser later"


async def test_a_microphone_that_stops_is_an_error_naming_the_device(
    voice: VoicePipeline, bus: EventBus
) -> None:
    """Measured: an unplugged device exits with ffmpeg's own line, never an empty stream."""
    watch = Watcher(bus)
    FakeCapture.read_error = CaptureError(
        "capture_ended",
        f"capture from {DEVICE!r} ended after 0 byte(s)",
        detail="Could not find audio only device with name",
    )
    await voice.enable()
    payload = await watch.wait_for_state("error")
    detail = str(payload["detail"])
    assert "capture_ended" in detail and "Could not find audio only device" in detail


async def test_reopening_after_a_dead_capture_leaves_one_subscriber_and_one_voice(
    bus: EventBus,
) -> None:
    """A capture that died leaves the answer-reading half running; reopening must not stack.

    ``running`` follows the capture loop, so it goes false while the follow task and its bus
    subscription are still alive. Starting a second session on top of that orphans a queue
    the bus keeps filling, and gives one answer two would-be speakers — a duplicate sentence
    out loud, which is the kind of defect nobody reports because it looks like a feature.
    """
    provider = FakeProvider(events=[ContentDelta(text="Oui.")])
    pipeline, runtime, _ = build(bus, config=a_config(auto_speak=True), provider=provider)

    FakeCapture.read_error = CaptureError("capture_ended", "capture from the device ended")
    await pipeline.enable()
    await wait_for(lambda: state_of(pipeline) == "error")
    assert bus.subscriber_count == 1, "the follow subscription is still held, correctly"

    FakeCapture.read_error = None
    assert await pipeline.enable() is True
    await wait_for(lambda: state_of(pipeline) == "idle")
    assert bus.subscriber_count == 1, "the previous session's queue was released, not orphaned"
    assert len(FakeCapture.instances) == 2, "and the microphone really did reopen"

    await runtime.submit("salut")
    await wait_idle(runtime)
    await wait_for(lambda: FakeTts.spoken == ["Oui."])
    await asyncio.sleep(0.2)
    assert FakeTts.spoken == ["Oui."], "one answer, one voice"

    await pipeline.shutdown()
    assert bus.subscriber_count == 0, "and nothing is left attached"


async def test_a_second_segment_while_the_recogniser_is_busy_is_dropped_said_so(
    voice: VoicePipeline, caplog: pytest.LogCaptureFixture
) -> None:
    """Queueing speech nobody asked about would grow without bound and answer the wrong thing.

    The drop is logged, because a silent pause needs a reason.
    """
    FakeAsr.delay_s = 0.4
    feed(*(["loud"] * 4 + ["silence"] * 5) * 2)
    with caplog.at_level(logging.INFO, logger="maximus.voice"):
        await voice.enable()
        await wait_for(lambda: len(FakeAsr.heard) == 1)
        await wait_for(lambda: "recogniser busy" in caplog.text)

    assert len(FakeAsr.heard) == 1, "the second segment was dropped, not queued"


# ------------------------------------------------------------------------ half duplex


async def test_the_microphone_is_closed_while_the_assistant_is_talking(
    voice: VoicePipeline,
) -> None:
    """The half-duplex gate, tested rather than asserted in a comment.

    There is no echo cancellation on this machine - measured, the capture path hears the
    synthesiser - so an open microphone during speech would transcribe the assistant's own
    sentence and answer itself. The gate is the honest substitute for that missing feature,
    and no full-duplex or barge-in capability is claimed anywhere in this build.
    """
    FakeTts.block = asyncio.Event()
    await voice.enable()
    await wait_for(lambda: state_of(voice) == "idle")

    speaking = asyncio.create_task(voice.speak("Voici la réponse."))
    await wait_for(lambda: state_of(voice) == "speaking")

    feed(*(["loud"] * 4 + ["silence"] * 6))
    await asyncio.sleep(0.2)
    assert FakeAsr.heard == [], "nothing the microphone heard during speech reaches the ASR"
    assert state_of(voice) == "speaking"

    FakeTts.block.set()
    assert (await speaking).ok
    await wait_for(lambda: state_of(voice) == "idle")

    feed(*(["loud"] * 4 + ["silence"] * 6))
    await wait_for(lambda: len(FakeAsr.heard) == 1)


async def test_an_answer_is_read_aloud_only_when_the_user_asked_for_it(bus: EventBus) -> None:
    """``auto_speak`` is a live setting, and the default is the user's choice, not ours."""
    provider = FakeProvider(events=[ContentDelta(text="Bonjour.")])
    pipeline, runtime, _ = build(bus, config=a_config(auto_speak=True), provider=provider)
    await pipeline.enable()
    await runtime.submit("salut")
    await wait_idle(runtime)
    await wait_for(lambda: FakeTts.spoken == ["Bonjour."])
    await pipeline.shutdown()


async def test_an_answer_stays_silent_when_auto_speak_is_off(bus: EventBus) -> None:
    provider = FakeProvider(events=[ContentDelta(text="Bonjour.")])
    pipeline, runtime, _ = build(bus, config=a_config(auto_speak=False), provider=provider)
    await pipeline.enable()
    await runtime.submit("salut")
    await wait_idle(runtime)
    await asyncio.sleep(0.2)
    assert FakeTts.spoken == []
    await pipeline.shutdown()


async def test_a_markdown_answer_is_spoken_as_prose(bus: EventBus) -> None:
    """The transcript is Markdown (ADR-039); a synthesiser is not a reader of it.

    The answer is the shape a shell answer takes — a French sentence, a fenced command, inline
    code, emphasis. The sentence is what gets spoken; the code stays on screen.
    """
    answer = (
        "Voici le **résultat** :\n\n"
        "```powershell\nGet-ChildItem C:\\\n```\n\n"
        "Un fichier, `setup.msi`."
    )
    provider = FakeProvider(events=[ContentDelta(text=answer)])
    pipeline, runtime, _ = build(bus, config=a_config(auto_speak=True), provider=provider)
    await pipeline.enable()
    await runtime.submit("liste")
    await wait_idle(runtime)
    await wait_for(lambda: FakeTts.spoken == ["Voici le résultat :\n\nUn fichier, setup.msi."])
    await pipeline.shutdown()


async def test_an_answer_that_is_only_code_is_not_spoken_at_all(bus: EventBus) -> None:
    """Silence with a log line behind it, rather than reading a backtick at the person."""
    provider = FakeProvider(events=[ContentDelta(text="```powershell\nGet-ChildItem C:\\\n```")])
    pipeline, runtime, _ = build(bus, config=a_config(auto_speak=True), provider=provider)
    await pipeline.enable()
    await runtime.submit("liste")
    await wait_idle(runtime)
    await asyncio.sleep(0.2)
    assert FakeTts.spoken == []
    await pipeline.shutdown()


# ---------------------------------------------------------------- the French speech layer (ADR-190)
#
# What these pins read is what the speaker was HANDED: `FakeTts.spoken` is the sentence the
# synthesiser got, so a pin there is the gate itself under test. The unit rules live in
# `test_speech_fr.py`; these ask only WHEN the layer runs.


async def test_a_french_conversation_is_spoken_as_french_prose(bus: EventBus) -> None:
    """The chip says French, so the synthesiser is handed prose where the screen shows digits."""
    provider = FakeProvider(events=[ContentDelta(text="Départ à 16h30, billet 19,99 €.")])
    pipeline, runtime, _ = build(
        bus, config=a_config(auto_speak=True, language="fr"), provider=provider
    )
    await pipeline.enable()
    await runtime.submit("salut")
    await wait_idle(runtime)
    await wait_for(
        lambda: FakeTts.spoken == [
            "Départ à seize heures trente, billet dix-neuf euros quatre-vingt-dix-neuf centimes."
        ]
    )
    await pipeline.shutdown()


async def test_an_english_conversation_never_meets_the_french_layer(bus: EventBus) -> None:
    """The chip is the gate BOTH ways: `en` on a machine that speaks French changes nothing."""
    provider = FakeProvider(events=[ContentDelta(text="Leave at 16h30, ticket 19,99 €.")])
    pipeline, runtime, _ = build(
        bus, config=a_config(auto_speak=True, language="en"), provider=provider
    )
    await pipeline.enable()
    await runtime.submit("hello")
    await wait_idle(runtime)
    await wait_for(lambda: FakeTts.spoken == ["Leave at 16h30, ticket 19,99 €."])
    await pipeline.shutdown()


async def test_an_unpinned_french_machine_still_reads_prose(bus: EventBus) -> None:
    """Nobody pinned a language: FULL_MACHINE's fr-FR recogniser culture opens the gate."""
    provider = FakeProvider(events=[ContentDelta(text="Départ à 16h30.")])
    pipeline, runtime, _ = build(
        bus, config=a_config(auto_speak=True, language="", whisper_language=""), provider=provider
    )
    await pipeline.enable()
    await runtime.submit("salut")
    await wait_idle(runtime)
    await wait_for(lambda: FakeTts.spoken == ["Départ à seize heures trente."])
    await pipeline.shutdown()


async def test_an_unpinned_english_machine_is_left_exactly_as_written(bus: EventBus) -> None:
    """The mirror pin: no pin, an English recogniser and an English default voice — no layer."""
    english_machine = replace(
        FULL_MACHINE,
        voices=("Microsoft Zira Desktop",),
        default_voice="Microsoft Zira Desktop",
        voice_locales={"Microsoft Zira Desktop": "en-US"},
        asr_language="en-US",
        asr_recognizer="MS-1033-80-DESK",
    )
    provider = FakeProvider(events=[ContentDelta(text="Départ à 16h30.")])
    pipeline, runtime, _ = build(
        bus,
        config=a_config(auto_speak=True, language="", whisper_language=""),
        availability=english_machine,
        provider=provider,
    )
    await pipeline.enable()
    await runtime.submit("salut")
    await wait_idle(runtime)
    await wait_for(lambda: FakeTts.spoken == ["Départ à 16h30."])
    await pipeline.shutdown()


async def test_the_french_layer_switched_off_speaks_the_answer_as_written(bus: EventBus) -> None:
    """The setting off means the voice reads exactly what it read before ADR-190 existed."""
    provider = FakeProvider(events=[ContentDelta(text="Départ à 16h30.")])
    pipeline, runtime, _ = build(
        bus,
        config=a_config(auto_speak=True, language="fr", french_speech=False),
        provider=provider,
    )
    await pipeline.enable()
    await runtime.submit("salut")
    await wait_idle(runtime)
    await wait_for(lambda: FakeTts.spoken == ["Départ à 16h30."])
    await pipeline.shutdown()


async def test_reading_prose_aloud_leaves_the_history_the_answer_that_was_written(
    bus: EventBus,
) -> None:
    """The not-touched law, witnessed: the store and the replayed history keep the digits.

    Only the sentence handed to the synthesiser was prose — the answer the person reads, and
    the answer the NEXT request replays, stay `16h30`. Same witness shape as ADR-087's
    reasoning-leak pins: the runtime's own history snapshot, dumped, searched both ways.
    """
    provider = FakeProvider(events=[ContentDelta(text="Départ à 16h30.")])
    pipeline, runtime, _ = build(
        bus, config=a_config(auto_speak=True, language="fr"), provider=provider
    )
    await pipeline.enable()
    await runtime.submit("salut")
    await wait_idle(runtime)
    await wait_for(lambda: FakeTts.spoken == ["Départ à seize heures trente."])
    stored = json.dumps([m.model_dump() for m in runtime.history_snapshot()])
    assert "16h30" in stored, "the history kept the answer as written"
    assert "seize heures trente" not in stored, "the prose reached the voice only"
    await pipeline.shutdown()


async def test_a_half_spoken_segment_does_not_resume_after_the_assistant_stops(
    voice: VoicePipeline,
) -> None:
    """The VAD is reset by the gate, so a sentence interrupted by speech is dropped."""
    FakeTts.block = asyncio.Event()
    await voice.enable()
    await wait_for(lambda: state_of(voice) == "idle")

    feed("loud", "loud")  # voiced, but never reaches open_ms
    speaking = asyncio.create_task(voice.speak("Non."))
    await wait_for(lambda: state_of(voice) == "speaking")
    FakeTts.block.set()
    await speaking

    feed(*(["silence"] * 6))
    await asyncio.sleep(0.1)
    assert FakeAsr.heard == [], "the abandoned frames were not carried across the speech"


# --------------------------------------------------------------------- live retuning


async def test_a_vad_change_rebuilds_the_detector_instead_of_retuning_it(
    voice: VoicePipeline,
) -> None:
    """Half-old, half-new thresholds would be a state nobody can reason about."""
    await voice.enable()
    await wait_for(lambda: state_of(voice) == "idle")

    voice.apply_config(a_config(vad_threshold=0.9))
    feed(*(["loud"] * 4 + ["silence"] * 6))
    await asyncio.sleep(0.2)
    assert FakeAsr.heard == [], "0.9 is above what these frames carry, so nothing opens"

    voice.apply_config(a_config(vad_threshold=0.01))
    feed(*(["loud"] * 4 + ["silence"] * 6))
    await wait_for(lambda: len(FakeAsr.heard) == 1)


async def test_a_rate_change_reaches_the_synthesis_host_without_a_restart(
    voice: VoicePipeline,
) -> None:
    voice.apply_config(a_config(tts_rate=-2, tts_volume=60))
    await wait_for(lambda: FakeTts.params == [(-2, 60)])


# ------------------------------------------------------------------ stopping, twice


async def test_stopping_a_stopped_microphone_is_not_an_event(
    voice: VoicePipeline, bus: EventBus
) -> None:
    await voice.enable()
    await wait_for(lambda: state_of(voice) == "idle")
    await voice.disable()
    before = bus.last_seq
    await voice.disable()

    assert state_of(voice) == "off"
    assert bus.last_seq == before, "idempotent means silent, not merely harmless"
    assert FakeCapture.instances[0].closed is True
    assert FakeTts.instances[0].stopped is True


async def test_the_microphone_is_closed_even_when_the_recogniser_died_mid_segment(
    bus: EventBus,
) -> None:
    pipeline, _, _ = build(bus)
    FakeAsr.error = HostError("host_timeout", "asr-host.ps1 did not answer within 20s")
    feed(*(["loud"] * 4 + ["silence"] * 5))
    await pipeline.enable()
    await wait_for(lambda: len(FakeAsr.heard) == 1)
    await pipeline.shutdown()

    assert FakeCapture.instances[0].closed is True
    assert state_of(pipeline) == "off"


# -------------------------------------------------------------------- replay policy


async def test_voice_state_is_not_replayed_but_a_transcript_is(
    voice: VoicePipeline, bus: EventBus
) -> None:
    """State is where the assistant is now; a reconnecting client must not be told the past.

    A transcript is history and belongs in the replay buffer like any other event - see
    ADR-016 and ``EventBus.publish(replay=False)``.
    """
    watch = Watcher(bus)
    feed(*(["loud"] * 4 + ["silence"] * 5))
    await voice.enable()
    await wait_for(lambda: len(FakeAsr.heard) == 1)
    await watch.settle()

    assert "idle" in watch.states(), "live subscribers still see the state frames"
    replayed = types_of(collect(bus))
    assert "voice.state" not in replayed
    assert "voice.transcript" in replayed


# --------------------------------------------------------------- the second engine, wired in
#
# The pipeline is not supposed to know which recogniser it has — `voice.availability` decides
# that by asking the machine, and a second decision here would be a second answer to keep in
# agreement. What these tests pin is the handover: the engine the report named is the client
# that gets built, with the data directory it needs, and the transcript says which engine
# produced it because the two engines' confidence numbers are not the same measurement.


class FakeWhisper:
    """The WhisperClient contract as the pipeline sees it, recording how it was constructed."""

    built: ClassVar[list[dict[str, Any]]] = []
    #: The clients themselves, so a test can ask one what it was told without reaching through
    #: the pipeline's private attributes.
    instances: ClassVar[list[FakeWhisper]] = []

    def __init__(
        self,
        options: Any,
        *,
        data_dir: Path,
        timeout_s: float = 20.0,
        model: Any = None,
        shipped_dir: Path | None = None,
    ) -> None:
        FakeWhisper.built.append(
            {
                "options": options,
                "data_dir": data_dir,
                "timeout_s": timeout_s,
                "model": model,
                "shipped_dir": shipped_dir,
            }
        )
        self.language = getattr(options, "language", "")
        #: Every `set_language` call, in order. Recorded rather than applied: the question these
        #: tests ask is whether the pipeline told the recogniser about a live pick, and with what.
        self.language_changes: list[str] = []
        FakeWhisper.instances.append(self)

    def set_language(self, language: str) -> None:
        self.language_changes.append(language)
        self.language = language

    async def recognize(self, pcm: bytes, *, sample_rate: int = 16_000) -> Recognition:
        FakeAsr.heard.append(pcm)
        return Recognition(
            ok=True, text="where are the toilets", confidence=0.69, language="en", latency_ms=1790
        )


WHISHER_MACHINE = replace(
    FULL_MACHINE,
    asr_language=None,
    asr_engine="whisper:base",
    asr_candidates=("system:MS-1036-80-DESK", "whisper:base"),
)


async def test_the_engine_the_probe_chose_is_the_client_that_answers(
    bus: EventBus, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Whisper named, Whisper built, Whisper asked — and the PowerShell host never was."""
    monkeypatch.setattr(pipeline_module, "WhisperClient", FakeWhisper)
    FakeWhisper.built = []
    pipeline, _, _ = build(bus, availability=WHISHER_MACHINE, data_dir=tmp_path)
    try:
        feed(*(["silence"] * 3 + ["loud"] * 4 + ["silence"] * 5))
        assert await pipeline.enable() is True
        await wait_for(lambda: len(FakeAsr.heard) == 1)

        assert len(FakeWhisper.built) == 1, "one recogniser, built once"
        built = FakeWhisper.built[0]
        assert built["data_dir"] == tmp_path, "weights are looked for in this process's data dir"
        assert built["options"].model == "base"
        assert built["timeout_s"] == a_config().asr_timeout_s
        assert built["shipped_dir"] is None, "this machine fetched nothing and ships nothing"

        transcript = next(e for e in collect(bus) if e["type"] == "voice.transcript")
        assert transcript["payload"]["language"] == "en"
        assert transcript["payload"]["engine"] == "whisper:base", (
            "the transcript says which engine produced it: 0.69 from Whisper and 0.61 from "
            "System.Speech are not the same measurement, and the UI must not average them"
        )
    finally:
        await pipeline.shutdown()


async def test_the_status_names_the_recogniser_that_will_answer() -> None:
    """The UI shows one recogniser line, and it is the chosen one, not the installed one."""
    bus = EventBus(replay_size=64)
    whisper, _, _ = build(bus, availability=WHISHER_MACHINE, data_dir=Path("d"))
    assert whisper.status().recognizer == "whisper:base"
    assert whisper.status().language is None, "detection left on has no language to promise"

    installed, _, _ = build(EventBus(replay_size=64))
    assert installed.status().recognizer is None
    assert installed.status().language == "fr-FR"


#: A machine whose probe chose the Windows recogniser. ``FULL_MACHINE`` leaves ``asr_engine``
#: empty — that is the hand-built fixture every other test uses — and the live-patch tests
#: below need a probe answer to be wrong about, which requires there to be one.
SYSTEM_MACHINE = replace(
    FULL_MACHINE,
    asr_engine="system:MS-1036-80-DESK",
    asr_candidates=("system:MS-1036-80-DESK",),
)


async def test_the_status_follows_a_live_switch_of_the_recogniser() -> None:
    """The panel names the recogniser that will answer next, not the one the probe picked.

    ``speaker`` has read the live configuration since ADR-019 was signed for exactly this
    disagreement; ``recognizer`` was still quoting the startup report, so a person who moved
    ``[voice].asr_engine`` to an HTTP endpoint got a panel saying ``system:MS-1036-80-DESK``
    over a microphone that was posting WAVs somewhere else.
    """
    pipeline, _, _ = build(
        EventBus(replay_size=64), availability=SYSTEM_MACHINE, data_dir=Path("d")
    )
    try:
        assert pipeline.status().recognizer == "system:MS-1036-80-DESK"
        pipeline.apply_config(a_config(asr_engine="openai"))
        assert pipeline.status().recognizer == "openai:whisper-1", (
            "the report follows the configuration, because the configuration is what moved"
        )
    finally:
        await pipeline.shutdown()


async def test_a_transcript_names_the_engine_that_answered_not_the_one_the_probe_picked(
    bus: EventBus, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The per-sentence engine has to follow a live switch the way the status line does.

    The confidence numbers of the engines are not on the same scale — 0.61 from the Windows
    recogniser, 0.69 from Whisper, both measured on this machine — and the UI prints the
    engine next to the number. A transcript that kept naming the startup engine attributed
    the sentence after a switch to a recogniser that no longer answers; the frame's own
    docstring promises "a machine can change engine between two sentences", and until this
    test it only promised it per session.
    """
    monkeypatch.setattr(pipeline_module, "WhisperClient", FakeWhisper)
    monkeypatch.setattr(
        pipeline_module, "size_status", lambda *seen: (True, "the weights are here")
    )
    FakeWhisper.built = []
    # ``auto`` is written EXPLICITLY at startup (ADR-197's fixture law): the shipped default now
    # pins whisper outright, and this test's first sentence belongs to the SYSTEM recogniser —
    # the live switch below onto whisper is the half under test, and it needs a switch to make.
    pipeline, _, _ = build(
        bus, availability=SYSTEM_MACHINE, data_dir=tmp_path, config=a_config(asr_engine="auto")
    )
    try:
        feed(*(["silence"] * 3 + ["loud"] * 4 + ["silence"] * 5))
        assert await pipeline.enable() is True
        await wait_for(lambda: len(FakeAsr.heard) == 1)
        first = [e for e in collect(bus) if e["type"] == "voice.transcript"][-1]
        assert first["payload"]["engine"] == "system:MS-1036-80-DESK"

        pipeline.apply_config(a_config(asr_engine="whisper"))
        feed(*(["silence"] * 3 + ["loud"] * 4 + ["silence"] * 5))
        await wait_for(lambda: len(FakeAsr.heard) == 2)
        second = [e for e in collect(bus) if e["type"] == "voice.transcript"][-1]
        assert second["payload"]["engine"] == "whisper:base", (
            "the sentence after the switch is named by the client that answered it"
        )
    finally:
        await pipeline.shutdown()


async def test_weights_that_arrived_after_startup_are_used_by_a_live_switch_to_them(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Fetching the weights and flipping the field are two steps, and the second one works.

    The startup probe certified "no weights here" and that is a fact about a moment, not about
    the filesystem forever: ``scripts/fetch-asr-model.py`` can land them ten minutes later, in
    which case a patch to ``asr_engine = "whisper"`` has to build Whisper. Reading the probe's
    answer here instead would keep the system recogniser and log a switch that did not happen.
    """
    monkeypatch.setattr(pipeline_module, "WhisperClient", FakeWhisper)
    monkeypatch.setattr(
        pipeline_module, "size_status", lambda *seen: (True, "the weights are here")
    )
    FakeWhisper.built = []
    FakeWhisper.instances = []
    pipeline, _, _ = build(
        EventBus(replay_size=64), availability=SYSTEM_MACHINE, data_dir=tmp_path
    )
    try:
        pipeline.apply_config(a_config(asr_engine="whisper"))
        assert pipeline.status().recognizer == "whisper:base"
        assert len(FakeWhisper.built) == 1, "and the client was really built, not only reported"
        assert FakeWhisper.built[0]["data_dir"] == tmp_path
    finally:
        await pipeline.shutdown()


async def test_a_live_switch_to_weights_that_are_not_there_keeps_the_recogniser_and_says_so(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Asked for Whisper, no weights: the microphone keeps working and the log says which is off.

    Not a silent fallback and not a dead microphone — the person can fix this one by fetching
    the weights, so the message has to name the model that is missing.
    """
    monkeypatch.setattr(pipeline_module, "WhisperClient", FakeWhisper)
    monkeypatch.setattr(pipeline_module, "size_status", lambda *seen: (False, "no weights on disk"))
    FakeWhisper.built = []
    # The recogniser being SWITCHED onto is the whole claim, so the starting engine is written
    # as ``auto`` explicitly — the shipped default pins whisper since ADR-198, and a pipeline
    # that already starts on whisper has no switch left for this test to describe.
    pipeline, _, _ = build(
        EventBus(replay_size=64),
        availability=SYSTEM_MACHINE,
        data_dir=tmp_path,
        config=a_config(asr_engine="auto"),
    )
    try:
        with caplog.at_level(logging.WARNING, logger="maximus.voice"):
            pipeline.apply_config(a_config(asr_engine="whisper", whisper_model="large-v3"))
        assert pipeline.status().recognizer == "system:MS-1036-80-DESK", (
            "the recogniser that answers is still the one that exists"
        )
        assert FakeWhisper.built == [], "nothing was built from weights that are not there"
        assert "not usable" in caplog.text
        assert "large-v3" in caplog.text, "and the message names the model to go and fetch"
    finally:
        await pipeline.shutdown()


class FakePoolAsr:
    """An HTTP recogniser: something held, and an utterance that can be mid-flight.

    The Windows host has no ``close`` — it starts a process per utterance and keeps nothing —
    so the pipeline's "retire the old recogniser" path is only reachable through the clients
    that do hold something: a connection pool, or a model in memory.
    """

    instances: ClassVar[list[FakePoolAsr]] = []
    #: How many utterances were being recognised when each ``close`` ran, in close order.
    closed_while_busy: ClassVar[list[int]] = []
    #: Utterances in flight right now, across every instance.
    busy: ClassVar[int] = 0
    delay_s: ClassVar[float] = 0.0

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str = "",
        model: str = "",
        language: str = "",
        timeout_s: float = 20.0,
    ) -> None:
        self.base_url = base_url
        self.closed = False
        FakePoolAsr.instances.append(self)

    async def recognize(self, pcm: bytes, *, sample_rate: int = 16_000) -> Recognition:
        FakePoolAsr.busy += 1
        FakeAsr.heard.append(pcm)
        try:
            await asyncio.sleep(FakePoolAsr.delay_s)
            return Recognition(
                ok=True, text="where are the toilets", confidence=0.69, language="en"
            )
        finally:
            FakePoolAsr.busy -= 1

    async def close(self) -> None:
        self.closed = True
        FakePoolAsr.closed_while_busy.append(FakePoolAsr.busy)


async def test_a_replaced_recogniser_is_closed_after_its_utterance_not_during_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The segment already being heard finishes on the recogniser that heard it.

    ``apply_config`` rebuilds the recogniser and retires the old one, and the old one is the
    object the in-flight task holds. Closing a pool under a request that is still reading is
    how a transcript turns into a transport error the person cannot explain — and the log line
    above that code promises nothing was dropped, so the code has to keep the promise.
    """
    monkeypatch.setattr(pipeline_module, "HttpAsr", FakePoolAsr)
    FakePoolAsr.instances = []
    FakePoolAsr.closed_while_busy = []
    FakePoolAsr.busy = 0
    FakePoolAsr.delay_s = 0.3
    machine = replace(
        SYSTEM_MACHINE,
        asr_engine="openai:whisper-1",
        asr_candidates=("openai:whisper-1",),
    )
    pipeline, _, _ = build(
        EventBus(replay_size=64), config=a_config(asr_engine="openai"), availability=machine,
        data_dir=tmp_path,
    )
    try:
        feed(*(["loud"] * 4 + ["silence"] * 5))
        assert await pipeline.enable() is True
        await wait_for(lambda: FakePoolAsr.busy == 1)
        assert len(FakePoolAsr.instances) == 1

        pipeline.apply_config(a_config(asr_engine="openai", asr_base_url="http://127.0.0.1:9/v1"))
        assert len(FakePoolAsr.instances) == 2, "the new endpoint got its own client"
        assert FakePoolAsr.instances[0].closed is False, "not while the utterance is still in"

        await wait_for(lambda: FakePoolAsr.instances[0].closed)
        assert FakePoolAsr.closed_while_busy == [0], (
            "closed once the utterance that was in flight had come back"
        )
    finally:
        FakePoolAsr.delay_s = 0.0
        await pipeline.shutdown()


async def test_swapping_the_speaker_stops_the_sentence_the_old_speaker_was_saying(
    bus: EventBus, caplog: pytest.LogCaptureFixture
) -> None:
    """The log line claims the sentence was dropped; the code has to drop it.

    ``TtsHost.stop()`` takes the same lock an in-flight ``speak()`` holds for its whole
    duration, so retiring the old speaker by asking it to stop queues the kill behind the
    words it was meant to cut short. The person changes the voice, hears the old voice finish
    the sentence anyway, and reads a log saying it was dropped.
    """
    provider = FakeProvider(events=[ContentDelta(text="Bonjour.")])
    pipeline, runtime, _ = build(bus, config=a_config(auto_speak=True), provider=provider)
    try:
        FakeTts.block = asyncio.Event()
        await pipeline.enable()
        await runtime.submit("salut")
        await wait_idle(runtime)
        await wait_for(lambda: state_of(pipeline) == "speaking")

        with caplog.at_level(logging.INFO, logger="maximus.voice"):
            pipeline.apply_config(a_config(auto_speak=True, tts_engine="openai"))
        # Nothing ever set the block: the only way this sentence ends is by being cancelled.
        await wait_for(lambda: state_of(pipeline) == "idle")
        assert FakeTts.instances[0].stopped is True, "and the old speaker was told to stop"
        assert "an answer was mid-sentence and was dropped" in caplog.text
    finally:
        FakeTts.block = None
        await pipeline.shutdown()


async def test_the_speaking_chip_cuts_the_sentence_and_lands_back_where_it_was(
    bus: EventBus, caplog: pytest.LogCaptureFixture
) -> None:
    """The click that means "this answer has gone on long enough".

    Before this there was no way to be quiet mid-sentence: the only command that stopped the
    voice was ``voice.stop``, which takes the capture path down with it, so a person who had
    heard enough of an answer lost their microphone as the price. What this test holds still is
    everything except the voice: the microphone open, the engine not retired, the state back to
    the one the panel showed before the sentence. And the chip redraws from the ``voice.state``
    frame the pipeline publishes on the way out, not from anything the command returns — so the
    frame is asserted on, not just the pipeline's own state.
    """
    provider = FakeProvider(events=[ContentDelta(text="Bonjour.")])
    pipeline, runtime, _ = build(bus, config=a_config(auto_speak=True), provider=provider)
    try:
        FakeTts.block = asyncio.Event()
        await pipeline.enable()
        await runtime.submit("salut")
        await wait_idle(runtime)
        await wait_for(lambda: state_of(pipeline) == "speaking")
        watcher = Watcher(bus)

        with caplog.at_level(logging.INFO, logger="maximus.voice"):
            assert await pipeline.interrupt() is True, "there was a sentence to stop"

        frame = await watcher.wait_for_state("idle")
        assert state_of(pipeline) == "idle", "the state from before the sentence, wake still armed"
        assert frame["state"] == "idle", "the frame the chip redraws from"

        speaker = FakeTts.instances[0]
        assert speaker.interrupted is True, "the mid-sentence stop, not the shutdown one"
        assert speaker.stopped is False, "the engine was not retired — the next answer is spoken"
        assert FakeCapture.instances[0].closed is False, "the microphone stayed open"
        assert pipeline.running is True
        assert "stopped reading an answer aloud, on request" in caplog.text
    finally:
        FakeTts.block = None
        await pipeline.shutdown()


async def test_asking_for_quiet_while_nothing_is_talking_is_silence_and_not_a_fault(
    bus: EventBus,
) -> None:
    """Two windows over one pipeline; the second click should not produce a notice.

    Nothing is published either. A room that is already quiet getting a ``voice.state`` frame
    about being quiet is how a status line ends up reporting something that never happened.
    """
    pipeline, _, _ = build(bus, config=a_config(auto_speak=True))
    await pipeline.enable()
    await wait_for(lambda: state_of(pipeline) == "idle")
    watcher = Watcher(bus)

    assert await pipeline.interrupt() is False, "nothing was being read aloud"
    assert not any(instance.interrupted for instance in FakeTts.instances), (
        "no speaker was asked to be quiet, so none was"
    )
    assert state_of(pipeline) == "idle", "the state the person was already looking at"

    await watcher.settle()
    assert watcher.states() == [], "a quiet room gets no frame about being quiet"
    await pipeline.shutdown()


async def test_cutting_a_sentence_does_not_erase_a_dead_microphone(bus: EventBus) -> None:
    """The same restore as an answer that ends naturally, because it is the same way out.

    The panel is showing ``error`` — the capture path died while the assistant was talking — and
    an interrupt that reset to "idle" would hand that person a status line saying everything is
    fine over a microphone that is gone. The state is not invented here; it is the one that was
    there before the sentence.
    """
    provider = FakeProvider(events=[ContentDelta(text="Oui.")])
    pipeline, runtime, _ = build(bus, config=a_config(auto_speak=True), provider=provider)
    try:
        FakeCapture.read_error = CaptureError("capture_ended", "capture from the device ended")
        await pipeline.enable()
        await wait_for(lambda: state_of(pipeline) == "error")

        FakeTts.block = asyncio.Event()
        await runtime.submit("salut")
        await wait_idle(runtime)
        await wait_for(lambda: state_of(pipeline) == "speaking")

        assert await pipeline.interrupt() is True
        await wait_for(lambda: state_of(pipeline) == "error")
        assert state_of(pipeline) == "error", "the sentence ended; the dead device stayed dead"
    finally:
        FakeTts.block = None
        await pipeline.shutdown()


async def test_an_answer_that_ends_does_not_erase_a_dead_microphone(bus: EventBus) -> None:
    """The state goes back to what it was, not to "idle".

    The capture path died and the panel is showing ``error``; the follow task is still alive,
    so an answer can still be read aloud. Resetting to "idle" on the way out of that sentence
    throws away the one fact the panel was drawing, and the person has to notice a dead
    microphone through a status line that says everything is fine.
    """
    provider = FakeProvider(events=[ContentDelta(text="Oui.")])
    pipeline, runtime, _ = build(bus, config=a_config(auto_speak=True), provider=provider)
    FakeCapture.read_error = CaptureError("capture_ended", "capture from the device ended")
    await pipeline.enable()
    await wait_for(lambda: state_of(pipeline) == "error")

    await runtime.submit("salut")
    await wait_idle(runtime)
    await wait_for(lambda: FakeTts.spoken == ["Oui."])
    assert state_of(pipeline) == "error", "the answer ended; the dead device did not get better"
    await pipeline.shutdown()


async def test_a_whisper_engine_with_no_data_directory_is_refused_loudly(
    bus: EventBus, caplog: pytest.LogCaptureFixture
) -> None:
    """Not a fallback. Building a Whisper client with nowhere to look would be a guess.

    The startup probe always passes the data directory; this is the misuse path, and the
    answer is an error in the log and a microphone that refuses to start — never a silent
    switch to the other engine.
    """
    pipeline, _, _ = build(bus, availability=WHISHER_MACHINE, data_dir=None)
    watch = Watcher(bus)
    with caplog.at_level(logging.ERROR, logger="maximus.voice"):
        assert await pipeline.enable() is False
    assert "no data directory" in caplog.text
    payload = await watch.wait_for_state("error")
    assert "recogniser" in str(payload["detail"])
    assert FakeCapture.instances == [], "and no capture process was started"


async def test_a_bundle_that_ships_weights_loads_the_ones_it_ships(
    bus: EventBus, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The directory the probe certified is the directory the pipeline loads from.

    Discovering it twice would be two answers to keep in agreement, and the disagreement that
    buys is a bundle that decided at startup to use its own weights and then looked in the empty
    data directory when someone spoke — a microphone that starts and answers nothing.
    """
    monkeypatch.setattr(pipeline_module, "WhisperClient", FakeWhisper)
    FakeWhisper.built = []
    shipped = tmp_path / "maximus-backend" / "models" / "whisper"
    machine = replace(WHISHER_MACHINE, whisper_shipped_dir=shipped)
    pipeline, _, _ = build(bus, availability=machine, data_dir=tmp_path / "data")
    try:
        feed(*(["silence"] * 3 + ["loud"] * 4 + ["silence"] * 5))
        assert await pipeline.enable() is True
        await wait_for(lambda: len(FakeAsr.heard) == 1)
        assert FakeWhisper.built[0]["shipped_dir"] == shipped
        assert FakeWhisper.built[0]["data_dir"] == tmp_path / "data"
    finally:
        await pipeline.shutdown()


# ------------------------------------------------------- the language of the conversation
#
# One setting decides three things — what the recogniser is told to expect, which voice reads
# the answer, and which language the answer is written in — and the measurements that made it
# default to `fr` are in ADR-032: two live utterances came back as an invented English sentence
# and as `'0.5℃ 0.5℃ 0.2℃ 0.5℉ 0.5℉'` with the language reported as Norwegian Nynorsk. The
# tests below are about the three things moving together, because three places each deciding
# which language won is three chances to answer in one language while listening in another.


async def test_the_surface_names_the_pinned_language_and_the_voice_that_speaks_it(
    bus: EventBus,
) -> None:
    """What a fresh connection is told, before it asks.

    `speech_language` is the user's pick and `language` is the engine's own report; the UI needs
    both, and needs them apart, because a picker built from the engine's language would offer
    languages nobody chose.
    """
    pipeline, _, _ = build(bus)
    try:
        status = pipeline.status()
        assert status.speech_language == "fr", "the shipped default on this machine"
        assert status.speech_voice == VOICE, "chosen by the locale the host reported, not by name"
        assert status.spoken_languages == ("fr", "en")
        assert status.language == "fr-FR", "and the engine's own language is still its own"
    finally:
        await pipeline.shutdown()


async def test_an_explicit_voice_wins_over_the_language(bus: EventBus) -> None:
    """A name someone typed is a decision; a language is a preference.

    Otherwise the picker would silently undo `[voice].tts_voice`, and the settings panel would
    be showing a voice that is not the one speaking.
    """
    pipeline, _, _ = build(bus, config=a_config(tts_voice="Microsoft Zira Desktop"))
    try:
        assert pipeline.status().speech_voice == "Microsoft Zira Desktop"
    finally:
        await pipeline.shutdown()


async def test_a_language_no_installed_voice_speaks_is_said_once(
    bus: EventBus, caplog: pytest.LogCaptureFixture
) -> None:
    """The gap between the language asked for and the voices installed is reported, once.

    Not an error: a machine with only an English voice can still hold a French conversation, and
    the recogniser is a separate question from the synthesiser. But silence about it is how "I
    picked French and it still sounds English" becomes a bug report about the picker.
    """
    with caplog.at_level(logging.WARNING, logger="maximus.voice"):
        pipeline, _, _ = build(bus, config=a_config(language="de"))
        await pipeline.speak("hallo")
        await pipeline.speak("hallo wieder")
    try:
        lines = [r.message for r in caplog.records if "no installed voice speaks" in r.message]
        assert len(lines) == 1, f"one line per language, not one per sentence: {lines}"
        assert "fr, en" in lines[0], "and it names what this machine can actually do"
        assert pipeline.status().speech_voice is None
    finally:
        await pipeline.shutdown()


async def test_the_answer_is_read_by_the_voice_the_language_picked(bus: EventBus) -> None:
    """The sentence goes to the host with the voice the language chose attached to it.

    Asserted on what the pipeline *asked* for, not on what the fake answered: a fake that
    reported its own guess would be answering this question with a guess.
    """
    pipeline, _, _ = build(bus)
    try:
        await pipeline.speak("Bonjour")
        assert FakeTts.requested == [VOICE]
    finally:
        await pipeline.shutdown()


async def test_the_recogniser_is_built_with_the_conversation_language(bus: EventBus) -> None:
    """The pin has to reach the client that transcribes, not only the probe that certified it.

    The Windows host chooses *which* recogniser to construct by culture, and it can only do that
    when the call names one: a pipeline that stayed silent about the language got whichever one
    Windows happened to prefer, on any machine with more than one installed. Asserted on what the
    pipeline asked for, as the synthesiser's equivalent does.
    """
    pipeline, _, _ = build(bus, config=a_config(language="en"))
    try:
        assert FakeAsr.requested == ["en"]
    finally:
        await pipeline.shutdown()


async def test_a_language_change_rebuilds_a_recogniser_that_cannot_take_it_live(
    bus: EventBus,
) -> None:
    """The Windows host picks the recogniser *by culture when it is constructed*, so a language
    change has to build a new client; the old one was built for the other culture.

    Whisper is the exception and is asserted by the test below: it takes the language per call,
    and rebuilding it would reload 145 MB of weights to change a word.
    """
    pipeline, _, _ = build(bus, config=a_config(language="fr"))
    try:
        assert FakeAsr.requested == ["fr"]
        pipeline.apply_config(a_config(language="en"))
        assert FakeAsr.requested == ["fr", "en"], "a new client, carrying the new language"
    finally:
        await pipeline.shutdown()


async def test_a_language_change_reaches_the_recogniser_the_answer_and_the_bus(
    bus: EventBus, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """One patch, three consumers, no restart.

    The recogniser takes it as an argument to the next call, the runtime takes it as an
    instruction about the answer's language, and the bus gets a fresh `voice.status` so the
    control that offered the pick stops showing the voice that was true before it.
    """
    monkeypatch.setattr(pipeline_module, "WhisperClient", FakeWhisper)
    FakeWhisper.built = []
    FakeWhisper.instances = []
    pipeline, runtime, provider = build(
        bus, availability=WHISHER_MACHINE, data_dir=tmp_path / "data"
    )
    watch = Watcher(bus)
    try:
        assert await pipeline.enable() is True
        recogniser = FakeWhisper.built[0]["options"].language
        assert recogniser == "fr", "built with the pinned language, not with detection"

        pipeline.apply_config(a_config(language="en"))

        assert FakeWhisper.instances[-1].language_changes == ["en"]
        status = await watch.wait_for_type("voice.status")
        assert status["speech_language"] == "en"
        assert status["speech_voice"] == "Microsoft Zira Desktop"

        await runtime.submit("hello there")
        await wait_idle(runtime)
        prompt = provider.last_messages or []
        instruction = [
            str(m.content)
            for m in prompt
            if m.role == "system" and "ISO 639-1" in str(m.content)
        ]
        assert len(instruction) == 1, f"the answer language, once: {instruction}"
        assert "'en'" in instruction[0]
    finally:
        await pipeline.shutdown()


async def test_the_answer_language_follows_the_microphone(bus: EventBus) -> None:
    """The instruction is attached while the microphone is live and not otherwise.

    The setting is the language of the *voice* conversation. Someone typing English with the
    microphone shut has given no reason at all to be answered in French, and a dead capture
    path is not a French conversation either — which is why this follows the published state
    rather than the `enable`/`disable` calls.
    """
    pipeline, runtime, provider = build(bus)
    try:
        await runtime.submit("hello")
        await wait_idle(runtime)
        before = provider.last_messages or []
        assert not any("ISO 639-1" in str(m.content) for m in before if m.role == "system")

        assert await pipeline.enable() is True
        await wait_for(lambda: state_of(pipeline) == "idle")
        await runtime.submit("bonjour")
        await wait_idle(runtime)
        during = provider.last_messages or []
        assert any("ISO 639-1" in str(m.content) for m in during if m.role == "system")

        await pipeline.disable()
        await runtime.submit("hello again")
        await wait_idle(runtime)
        after = provider.last_messages or []
        assert not any("ISO 639-1" in str(m.content) for m in after if m.role == "system")
    finally:
        await pipeline.shutdown()


# ------------------------------------------------------------------------ the wake word
#
# The phrase logic has its own file — ``tests/test_voice_wake.py`` — because which words count is
# a decision, and a decision that small is worth testing against every shape a recogniser can
# produce. What is under test here is the machine around it: who gets armed, what reaches the
# runtime, and what a window is told.
#
# Every test above this line runs with no wake word, and keeps passing for the reason ADR-048
# gives: with no matcher configured, the recogniser answered, so somebody spoke, and that is the
# line every build of this pipeline ran on before the wake word existed.


def wake_config(**overrides: Any) -> VoiceConfig:
    return a_config(wake_word=True, **overrides)


async def utter(text: str, *, nth: int) -> None:
    """One breath into the microphone, and wait until the recogniser has answered for it."""
    FakeAsr.results.append(Recognition(ok=True, text=text, confidence=0.6, language="fr-FR"))
    feed(*(["silence"] * 3 + ["loud"] * 4 + ["silence"] * 5))
    await wait_for(lambda: len(FakeAsr.heard) == nth)


async def wait_for_wake(
    watch: Watcher, accept: Any, timeout_s: float = 2.0
) -> dict[str, Any]:
    """The first ``voice.wake`` frame ``accept`` agrees with, draining until one turns up.

    A predicate rather than the ``armed`` bool, because there are now four ways a frame says
    ``armed: false`` — the stop phrase, the timeout, the microphone closing, the settings moving —
    and a test that matched on the bool alone would pass on whichever of those happened first
    while asserting about a different one.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout_s
    while True:
        await watch.settle(0.05)
        for event in watch.events:
            if event.type == "voice.wake" and accept(event.payload):
                return dict(event.payload)
        if loop.time() > deadline:
            seen = [dict(e.payload) for e in watch.events if e.type == "voice.wake"]
            msg = f"no voice.wake frame matched; saw {seen}"
            raise AssertionError(msg)


def armed(payload: dict[str, Any]) -> bool:
    return payload.get("armed") is True


def slept(payload: dict[str, Any]) -> bool:
    return payload.get("armed") is False


async def drain_all(watch: Watcher, rounds: int = 60) -> None:
    """Read every frame the bus has sent, stopping at the first round that brings nothing.

    ``Watcher.settle`` reads one event per call, so a test that counted frames after a single
    settle would pass on an empty list it never drained — and "this change published nothing" is
    exactly the kind of assertion that has to fail when something did publish.
    """
    for _ in range(rounds):
        before = len(watch.events)
        await watch.settle(0.05)
        if len(watch.events) == before:
            return


def wake_frames(watch: Watcher) -> list[dict[str, Any]]:
    """The ``voice.wake`` frames this watcher has actually read.

    Read through a function because the wire format drops ``None`` fields
    (``build_event(exclude_none=True)``): a frame with no command has no ``command`` key at all,
    and a test that indexed it would be asserting a shape the client never receives.
    """
    return [dict(e.payload) for e in watch.events if e.type == "voice.wake"]  # fmt: skip


class FakeClock:
    """A monotonic clock the test turns by hand.

    The armed window is measured on the monotonic clock, and a suite that waited out twelve
    seconds of real silence per test would be a suite nobody runs. Patched onto the pipeline
    module rather than onto ``time`` itself: the pipeline reads one function from that module, and
    replacing the standard library's clock in-process would move every other timer in the test
    session along with it.
    """

    def __init__(self) -> None:
        self.now = 0.0

    def monotonic(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def test_the_wake_word_a_window_sees_before_one_is_configured(voice: VoicePipeline) -> None:
    """No wake word means the surface says so, rather than sending empty lists and a guess.

    ``wake_timeout_s`` is ``None`` for the same reason ``wake_words`` is empty: a chip that was
    given no word to print has no window to print either. It is not ``0``, and the difference
    matters now that ``0`` is a real setting: ``None`` means "there is no wake word", ``0`` means
    "there is one, and silence never closes the exchange it opens".
    """
    status = voice.status()
    assert status.wake_enabled is False
    assert status.wake_words == ()
    assert status.sleep_words == ()
    assert status.armed is False
    assert status.wake_timeout_s is None


async def test_the_phrases_a_chip_has_to_print_travel_on_the_status(bus: EventBus) -> None:
    """The sentence a person needs is "say maximus", not "a wake word is on".

    A chip that cannot name the word leaves them guessing at it, and guessing at a wake word is
    how a working microphone gets reported as a broken one. The phrases are the person's own
    spelling, not a normalised echo of it.

    The timeout is asserted at the shipped default rather than at an override, because the
    default is the arrangement most people will run, and it is a sentence of its own: ``0`` is
    "this exchange ends on the stop phrase and on nothing else" (ADR-048's amendment), not
    "closes immediately".
    """
    pipeline, _, _ = build(bus, config=wake_config())
    try:
        status = pipeline.status()
        assert status.wake_enabled is True
        assert status.wake_words == ("maximus",)
        # The shipped pair (both languages) — the chip prints whatever the person's list holds,
        # and with no list written this is what it holds, which is exactly the sentence this
        # test rides on.
        assert status.sleep_words == ("merci maximus", "thank you maximus")
        assert status.wake_timeout_s == 0.0
        assert status.armed is False, "the microphone is not even open yet"
    finally:
        await pipeline.shutdown()


async def test_standby_hears_the_room_and_starts_no_turn(bus: EventBus) -> None:
    """The whole point of the wake word, and the whole cost of it, in one test.

    The transcript still arrives — a microphone that hears everything and answers nothing has to
    look different from a microphone that hears nothing — and no turn is started. This is also
    where the price is paid: the recogniser ran over a sentence nobody asked it about.
    """
    pipeline, _, _ = build(bus, config=wake_config())
    watch = Watcher(bus)
    try:
        assert await pipeline.enable() is True
        await utter("où sont les toilettes", nth=1)
        await watch.settle()

        events = types_of(collect(bus))
        assert "voice.transcript" in events, "the room has to see that the machine heard it"
        assert "turn.started" not in events
        assert pipeline.status().armed is False
        assert len(FakeAsr.heard) == 1, "one recogniser pass, spent on nothing"
    finally:
        await pipeline.shutdown()


async def test_a_standby_near_miss_is_said_out_loud_and_arms_nothing(
    bus: EventBus, caplog: pytest.LogCaptureFixture
) -> None:
    """The failure a person experiences as "the wake word never works".

    The word is measured, not invented: on 2026-10-24 this build's recogniser wrote "Maximeus" for
    "Maximus" when the sentence was spoken by this machine's own French voice. The fix — add the
    alias the person is actually getting — is something only they can do. A log line at DEBUG would
    never be found, and treating the near miss as a hit would let a word one letter from the
    name start a conversation in a room where someone else is talking.
    """
    pipeline, _, _ = build(bus, config=wake_config())
    try:
        with caplog.at_level(logging.INFO, logger="maximus.voice"):
            await pipeline.enable()
            await utter("maximeus allume la lumière", nth=1)
            await wait_for(lambda: "one letter from" in caplog.text)

        assert "maximeus" in caplog.text
        assert pipeline.status().armed is False, "a near miss never arms"
        assert "turn.started" not in types_of(collect(bus))
    finally:
        await pipeline.shutdown()


async def test_the_name_arms_the_microphone_and_asks_nothing(bus: EventBus) -> None:
    watch = Watcher(bus)
    pipeline, _, _ = build(bus, config=wake_config())
    try:
        await pipeline.enable()
        await utter("Maximus.", nth=1)

        frame = await wait_for_wake(watch, armed)
        assert frame["phrase"] == "maximus", "quoted as the configuration spells it"
        assert frame["heard"] == "Maximus.", "and as the recogniser wrote it"
        assert "command" not in frame, "no request came with the name, and the wire says so"
        assert pipeline.status().armed is True

        await asyncio.sleep(0.2)
        assert "turn.started" not in types_of(collect(bus)), "the name alone is not a request"
    finally:
        await pipeline.shutdown()


async def test_the_name_and_the_request_in_one_breath_run_the_request(bus: EventBus) -> None:
    """"maximus allume la lumière" is one breath, and making someone say it twice is a bug.

    A wake word that costs a turn instead of saving one is not worth configuring. The command
    reaching the runtime keeps its accents, because it was sliced out of the surface text.
    """
    pipeline, _, _ = build(bus, config=wake_config())
    watch = Watcher(bus)
    try:
        await pipeline.enable()
        await utter("Maximus allume la lumière", nth=1)
        await wait_for(lambda: "turn.started" in types_of(collect(bus)))

        started = next(e for e in collect(bus) if e["type"] == "turn.started")
        assert started["payload"]["text"] == "allume la lumière"
        assert pipeline.status().armed is True, "and the exchange is open for the next one"

        frame = await wait_for_wake(watch, armed)
        assert frame["command"] == "allume la lumière", "the frame names what it woke on"
    finally:
        await pipeline.shutdown()


async def test_once_armed_the_next_utterance_is_a_request(bus: EventBus) -> None:
    """The second half of the exchange needs no name.

    Making the wake word precede every sentence in a conversation is the thing people mean by
    "wake words are annoying", and it is why the armed state exists at all.
    """
    pipeline, _, _ = build(bus, config=wake_config())
    try:
        await pipeline.enable()
        await utter("Maximus", nth=1)
        await wait_for(lambda: pipeline.status().armed is True)

        await utter("où sont les toilettes", nth=2)
        await wait_for(lambda: "turn.started" in types_of(collect(bus)))
        started = next(e for e in collect(bus) if e["type"] == "turn.started")
        assert started["payload"]["text"] == "où sont les toilettes"
    finally:
        await pipeline.shutdown()


async def test_the_stop_phrase_closes_the_exchange_and_the_room_goes_back_to_standby(
    bus: EventBus,
) -> None:
    """The stop phrase, then proof that it worked.

    The third utterance is the assertion: after "merci maximus", a sentence in the room is a
    sentence again. Without that, the stop phrase is a courtesy the machine does not honour.
    """
    pipeline, _, _ = build(bus, config=wake_config())
    watch = Watcher(bus)
    try:
        await pipeline.enable()
        await utter("Maximus", nth=1)
        await wait_for(lambda: pipeline.status().armed is True)

        await utter("Merci Maximus.", nth=2)
        frame = await wait_for_wake(
            watch, lambda p: slept(p) and p.get("phrase") == "merci maximus"
        )
        assert frame["reason"] == "heard 'merci maximus'", "the phrase, not a timeout"
        assert pipeline.status().armed is False

        await utter("où sont les toilettes", nth=3)
        await watch.settle()
        assert "turn.started" not in types_of(collect(bus)), "standby, not a conversation"
    finally:
        await pipeline.shutdown()


async def test_the_english_stop_phrase_closes_the_exchange_too(bus: EventBus) -> None:
    """Both languages are in one list because the recogniser picks the language, not the person.

    A stop phrase that only exists in the configured language stops working the moment the
    engine guesses wrong, which is the one thing a person cannot work around from the sofa.
    """
    pipeline, _, _ = build(bus, config=wake_config())
    watch = Watcher(bus)
    try:
        await pipeline.enable()
        await utter("Maximus", nth=1)
        await wait_for(lambda: pipeline.status().armed is True)
        await utter("thank you maximus", nth=2)
        frame = await wait_for_wake(
            watch, lambda p: slept(p) and p.get("phrase") == "thank you maximus"
        )
        assert frame["reason"] == "heard 'thank you maximus'"
    finally:
        await pipeline.shutdown()


async def test_a_command_in_front_of_the_thanks_runs_and_still_closes(bus: EventBus) -> None:
    """The person thanks the assistant at the end of the exchange, after the request.

    The head is a request that has to run and the tail is what closes, which is why the stop
    phrase is matched at the end of an utterance rather than anywhere in it.
    """
    pipeline, _, _ = build(bus, config=wake_config())
    watch = Watcher(bus)
    try:
        await pipeline.enable()
        await utter("Maximus", nth=1)
        await wait_for(lambda: pipeline.status().armed is True)

        await utter("allume la lumière merci maximus", nth=2)
        await wait_for(lambda: "turn.started" in types_of(collect(bus)))
        started = next(e for e in collect(bus) if e["type"] == "turn.started")
        assert started["payload"]["text"] == "allume la lumière"
        frame = await wait_for_wake(
            watch, lambda p: slept(p) and p.get("command") == "allume la lumière"
        )
        assert frame["phrase"] == "merci maximus", "the frame says both what ran and what closed"
    finally:
        await pipeline.shutdown()


async def test_the_name_again_while_armed_refreshes_the_window_and_spends_no_turn(
    bus: EventBus,
) -> None:
    """The bare name inside an open exchange is somebody re-asserting that they are talking.

    It is not a request — the model can only answer a name with a question — and it is not a
    no-op either. The refresh is deliberately silent: an open exchange re-arms on every
    utterance, and a frame per utterance would be a stream of frames saying nothing changed.
    """
    pipeline, _, _ = build(bus, config=wake_config())
    watch = Watcher(bus)
    try:
        await pipeline.enable()
        await utter("Maximus", nth=1)
        await wait_for_wake(watch, armed)
        await drain_all(watch)
        published = len(wake_frames(watch))

        await utter("Maximus", nth=2)
        await asyncio.sleep(0.2)
        await drain_all(watch)
        assert "turn.started" not in types_of(collect(bus))
        assert pipeline.status().armed is True
        assert len(wake_frames(watch)) == published, "the refresh published nothing"
    finally:
        await pipeline.shutdown()


async def test_an_armed_microphone_nobody_talks_to_goes_back_to_standby(
    bus: EventBus, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stop phrase is not always said, and a microphone left open is a promise broken.

    The reason names the timeout rather than saying "timed out", because the two ways a
    microphone sleeps are different sentences: one means the phrases are wrong and the other
    means the timeout is.
    """
    clock = FakeClock()
    monkeypatch.setattr(pipeline_module, "time", clock)
    pipeline, _, _ = build(bus, config=wake_config(wake_timeout_s=2.0))
    watch = Watcher(bus)
    try:
        await pipeline.enable()
        await utter("Maximus", nth=1)
        await wait_for_wake(watch, armed)

        clock.advance(2.0)
        feed("silence")  # the deadline is read on a frame the loop is already taking
        frame = await wait_for_wake(
            watch, lambda p: slept(p) and "nothing was said" in str(p.get("reason"))
        )
        assert frame["reason"] == "nothing was said for 2 s"
        assert pipeline.status().armed is False

        await utter("où sont les toilettes", nth=2)
        await watch.settle()
        assert "turn.started" not in types_of(collect(bus))
    finally:
        await pipeline.shutdown()


async def test_the_armed_window_does_not_expire_while_the_assistant_is_answering(
    bus: EventBus, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A long answer is not the person failing to speak.

    Putting the microphone to sleep mid-exchange would make them say the name again for no
    reason, and the half-duplex gate already discards everything the microphone hears while the
    assistant talks — so the window would otherwise expire on an answer the person was listening
    to. Once the assistant stops, a deadline does fire: the one measured from the end of the
    answer, which is the next test's subject.
    """
    clock = FakeClock()
    monkeypatch.setattr(pipeline_module, "time", clock)
    pipeline, _, _ = build(bus, config=wake_config(wake_timeout_s=2.0))
    watch = Watcher(bus)
    try:
        await pipeline.enable()
        await utter("Maximus", nth=1)
        await wait_for_wake(watch, armed)
        await drain_all(watch)
        published = len(wake_frames(watch))

        FakeTts.block = asyncio.Event()
        speaking = asyncio.create_task(pipeline.speak("Voici la réponse."))
        await wait_for(lambda: state_of(pipeline) == "speaking")

        clock.advance(30.0)
        feed(*(["silence"] * 6))
        await asyncio.sleep(0.2)
        await drain_all(watch)
        assert pipeline.status().armed is True, "the answer did not spend the person's window"
        assert len(wake_frames(watch)) == published, "and no sleep frame was published behind it"

        FakeTts.block.set()
        assert (await speaking).ok
        await wait_for(lambda: state_of(pipeline) == "idle")

        clock.advance(30.0)
        feed("silence")
        await wait_for_wake(
            watch, lambda p: slept(p) and "nothing was said" in str(p.get("reason"))
        )
        assert pipeline.status().armed is False
    finally:
        await pipeline.shutdown()


async def test_a_long_answer_does_not_cost_the_person_the_exchange(
    bus: EventBus, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The window is measured from the last moment anyone talked, and the assistant counts.

    The test above proves the deadline is not *read* during an answer. That is not the property a
    person feels. With the deadline set when they spoke, a 30-second answer leaves it expired the
    moment the answer ends: the next sentence lands in standby, and they say the name again for
    every sentence in the conversation. A window that survives an answer and a window an answer
    spends are different things, and only the second one is what the room notices.
    """
    clock = FakeClock()
    monkeypatch.setattr(pipeline_module, "time", clock)
    pipeline, _, _ = build(bus, config=wake_config(wake_timeout_s=2.0))
    watch = Watcher(bus)
    try:
        await pipeline.enable()
        await utter("Maximus", nth=1)
        await wait_for_wake(watch, armed)
        await drain_all(watch)
        published = len(wake_frames(watch))

        FakeTts.block = asyncio.Event()
        speaking = asyncio.create_task(pipeline.speak("Voici la réponse."))
        await wait_for(lambda: state_of(pipeline) == "speaking")
        clock.advance(30.0)  # the answer alone is fifteen times the whole window
        FakeTts.block.set()
        assert (await speaking).ok
        await wait_for(lambda: state_of(pipeline) == "idle")

        await drain_all(watch)
        assert pipeline.status().armed is True, "the answer spent the window it was answering"
        assert len(wake_frames(watch)) == published, "and no sleep frame came with it"

        # The sentence the feature exists to make possible: a request with no name in front of it,
        # straight after an answer longer than the window.
        await utter("allume la lumière", nth=2)
        await wait_for(lambda: "turn.started" in types_of(collect(bus)))
    finally:
        await pipeline.shutdown()


async def test_with_no_silence_window_only_the_stop_phrase_ends_the_exchange(
    bus: EventBus, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``wake_timeout_s = 0``: say the name once, then talk until you say the phrase.

    The arrangement the person at the machine asked for, and the one the first version of this
    feature got wrong — an exchange that falls back to standby on its own still makes someone say
    the name again, which is the thing they were asking to stop. The clock is turned by hand
    rather than slept through, and the hour it advances is not a stress test: no number of seconds
    closes this is the point.
    """
    clock = FakeClock()
    monkeypatch.setattr(pipeline_module, "time", clock)
    pipeline, _, _ = build(bus, config=wake_config(wake_timeout_s=0.0))
    watch = Watcher(bus)
    try:
        await pipeline.enable()
        assert pipeline.status().wake_timeout_s == 0.0, "the surface has to say 0, not nothing"

        await utter("Maximus", nth=1)
        await wait_for_wake(watch, armed)
        await drain_all(watch)
        published = len(wake_frames(watch))

        clock.advance(3600.0)
        feed(*(["silence"] * 8))
        await asyncio.sleep(0.2)
        await drain_all(watch)
        assert pipeline.status().armed is True, "an hour of silence closed an open exchange"
        assert len(wake_frames(watch)) == published, "and it published a frame about doing so"

        await utter("allume la lumière", nth=2)
        await wait_for(lambda: "turn.started" in types_of(collect(bus)))

        await utter("Merci Maximus", nth=3)
        await wait_for_wake(watch, lambda p: slept(p) and "heard" in str(p.get("reason")))
        assert pipeline.status().armed is False

        started = types_of(collect(bus)).count("turn.started")
        await utter("allume la lumière", nth=4)
        await asyncio.sleep(0.2)
        await drain_all(watch)
        assert types_of(collect(bus)).count("turn.started") == started, (
            "the same sentence asked again after the exchange closed"
        )
    finally:
        await pipeline.shutdown()


async def test_renaming_the_wake_word_is_live_and_disarms_in_both_directions(
    bus: EventBus,
) -> None:
    """The wake settings are live, and a change to them cannot leave the old word armed.

    Someone who just heard "maximum" fixes it from the settings panel while standing at the
    microphone. The microphone itself stays open — the switch that decides whether a microphone
    is open at all is the one that stays restart-required.
    """
    pipeline, _, _ = build(bus, config=wake_config())
    watch = Watcher(bus)
    try:
        await pipeline.enable()
        await utter("Maximus", nth=1)
        await wait_for(lambda: pipeline.status().armed is True)

        pipeline.apply_config(wake_config(wake_words=("ordinateur",)))
        armed_on_a_dead_word = pipeline.status().armed
        assert armed_on_a_dead_word is False, "the old word no longer holds the microphone open"
        assert pipeline.status().wake_words == ("ordinateur",)

        await utter("Maximus", nth=2)
        await watch.settle()
        assert pipeline.status().armed is False, "the old name no longer wakes anything"
        assert "turn.started" not in types_of(collect(bus))

        await utter("Ordinateur", nth=3)
        await wait_for(lambda: pipeline.status().armed is True)

        pipeline.apply_config(a_config())
        assert pipeline.status().wake_enabled is False
        await utter("où sont les toilettes", nth=4)
        await wait_for(lambda: "turn.started" in types_of(collect(bus)))
        assert pipeline.status().armed is False, "no matcher, so no armed state to report"
    finally:
        await pipeline.shutdown()


async def test_closing_the_microphone_ends_the_exchange(bus: EventBus) -> None:
    """A closed microphone is never reported armed.

    The chip would otherwise say "wake · armed" over a microphone that is shut, which is the
    same class of lie as a chip that says "listening" over a dead device.
    """
    pipeline, _, _ = build(bus, config=wake_config())
    try:
        await pipeline.enable()
        await utter("Maximus", nth=1)
        await wait_for(lambda: pipeline.status().armed is True)

        await pipeline.disable()
        assert pipeline.status().armed is False
        assert state_of(pipeline) == "off"
    finally:
        await pipeline.shutdown()


async def test_opening_and_closing_the_microphone_end_any_exchange_out_loud(
    bus: EventBus,
) -> None:
    """Three of the four ways an exchange ends are not a person speaking.

    The microphone opened, the microphone closed, and the wake settings moved. A window holding
    the last wake frame would otherwise draw "armed" over a microphone that has just opened and
    is waiting for the name — the same class of lie as a chip that says "listening" over a dead
    device. The frame names which of the three it was, because the person reading the chip
    cannot tell them apart from the state alone.
    """
    pipeline, _, _ = build(bus, config=wake_config())
    watch = Watcher(bus)
    try:
        await pipeline.enable()
        opened = await wait_for_wake(watch, lambda p: p.get("reason") == "the microphone opened")
        assert opened["armed"] is False
        assert "phrase" not in opened, "nobody said anything, and the wire says so"

        await utter("Maximus", nth=1)
        await wait_for_wake(watch, armed)

        await pipeline.disable()
        closed = await wait_for_wake(watch, lambda p: p.get("reason") == "the microphone closed")
        assert closed["armed"] is False

        # And the chip is right when the microphone comes back: the open frame is what says so,
        # not a window guessing from the absence of a frame.
        await pipeline.enable()
        await wait_for_wake(watch, lambda p: p.get("reason") == "the microphone opened")
        assert pipeline.status().armed is False
    finally:
        await pipeline.shutdown()


async def test_no_wake_word_publishes_no_wake_frames(bus: EventBus) -> None:
    """With the switch off there is no exchange to end, and a frame about nothing is noise.

    The reset runs on every open and close of the microphone; this is what keeps it from
    putting a `voice.wake` frame on the wire for a build that has no wake word at all.
    """
    pipeline, _, _ = build(bus, config=a_config())
    watch = Watcher(bus)
    try:
        await pipeline.enable()
        await utter("Maximus", nth=1)
        await wait_for(lambda: "turn.started" in types_of(collect(bus)))
        await pipeline.disable()
        await drain_all(watch)
        assert wake_frames(watch) == []
    finally:
        await pipeline.shutdown()


async def test_a_wake_frame_is_not_replayed_and_the_armed_answer_is(
    bus: EventBus,
) -> None:
    """A wake is a moment with a reason attached; "is it armed now" is a standing answer.

    The moment is not replayed, like ``voice.state`` (ADR-016). The standing answer is what
    ``status()`` returns, and that is the object ``session.hello`` carries — so a window that
    connects in the middle of an exchange draws the chip correctly without being handed a
    transcript of every arm and sleep that already happened.
    """
    pipeline, _, _ = build(bus, config=wake_config())
    watch = Watcher(bus)
    try:
        await pipeline.enable()
        await utter("Maximus", nth=1)
        await wait_for_wake(watch, armed)

        assert "voice.wake" not in types_of(collect(bus)), "not replayed"
        assert pipeline.status().armed is True, "the standing answer says armed"
    finally:
        await pipeline.shutdown()
