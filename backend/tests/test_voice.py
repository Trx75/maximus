"""The voice surface below the pipeline: sample format, detection, host contracts, discovery.

Nothing here needs a microphone, a speaker or a model. The voice path is built out of
processes with JSON-line contracts and pure arithmetic on bytes, so all of it is checkable
in a test — and it has to be, because the failure mode this build refuses ("the assistant
heard something") is invisible at the UI and obvious here.

The numbers in these tests are the numbers this machine gave back, not round figures chosen
to look tidy: ``MS-1036-80-DESK`` meaning fr-FR, the two device names ffmpeg lists, and a
1.5 s capture that measured 47 200 bytes rather than the nominal 48 000.
"""

from __future__ import annotations

import array
import asyncio
import json
import math
import subprocess
import sys
import time
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any, get_args
from wave import open as wave_open

import pytest

from maximus.config import VoiceConfig
from maximus.process_guard import parent_alive
from maximus.voice import audio
from maximus.voice import capture as capture_mod
from maximus.voice.asr import AsrClient
from maximus.voice.availability import VoiceAvailability, probe
from maximus.voice.capture import (
    BUNDLED_FFMPEG,
    CaptureError,
    PcmCapture,
    ffmpeg_origin,
    find_ffmpeg,
    list_devices,
    resolve_device,
    shipped_ffmpeg,
)
from maximus.voice.hostproc import (
    HostError,
    HostResult,
    find_shell,
    host_path,
    parse_json_line,
    run_host,
)
from maximus.voice.speech_text import speech_text
from maximus.voice.tts import _EOF, TtsHost
from maximus.voice.vad import Vad
from maximus.voice.whisper import (
    CACHE_PREFIX,
    DEFAULT_MODEL,
    KNOWN_MODELS,
    MODEL_ENV,
    WhisperClient,
    WhisperOptions,
    fetch_hint,
    inventory,
    model_present,
    models_dir,
    models_root,
    package_present,
    self_test,
    shipped_models_dir,
    size_status,
    to_float32,
)
from tests.conftest import wait_for

# --------------------------------------------------------------------- sample arithmetic


def tone(level: float, ms: int = 30) -> bytes:
    """A frame at a given RMS level: a square wave, so its rms and its peak are the same.

    Deliberately not a sine — a sine's rms is its peak over sqrt(2), and a test that has to
    carry that factor is a test whose expected value nobody can check by eye.
    """
    samples = audio.frame_bytes(ms) // audio.SAMPLE_WIDTH
    amplitude = round(level * (audio.FULL_SCALE - 1))
    return array.array("h", [amplitude if i % 2 else -amplitude for i in range(samples)]).tobytes()


def silence(ms: int = 30) -> bytes:
    return bytes(audio.frame_bytes(ms))


def test_the_frame_size_is_a_whole_number_of_milliseconds():
    """32 bytes per millisecond, so every timing in the VAD lands on a frame boundary.

    Measured against the installed microphones: a 1.5 s request comes back a little under the
    nominal 48 000 bytes — 47 616-47 840 across the two devices, and once at 40 416 — because
    ffmpeg stops at the first frame boundary past its deadline and dshow delivers in bursts.
    ``voice/audio.py`` carries those numbers; this test only pins the arithmetic they rest on.
    The safe direction: a byte count can lag the wall clock, so a segment can never be cut
    short by the clock that reads it.
    """
    assert audio.BYTES_PER_MS == 32
    assert audio.frame_bytes(1) == 32
    assert audio.frame_bytes(30) == 960
    assert 1470 * audio.BYTES_PER_MS < 47_200 < 1480 * audio.BYTES_PER_MS
    with pytest.raises(ValueError, match="at least one millisecond"):
        audio.frame_bytes(0)


def test_levels_are_normalised_against_full_scale():
    assert audio.rms(silence()) == 0.0
    assert audio.peak(silence()) == 0.0
    assert audio.rms(tone(0.5)) == pytest.approx(0.5, abs=2e-4)
    assert audio.peak(tone(0.5)) == pytest.approx(0.5, abs=2e-4)
    assert audio.rms(tone(1.0)) == pytest.approx(1.0, abs=1e-4)


def test_a_trailing_odd_byte_is_dropped_not_garbled():
    """A producer that died mid-sample must not invent a sample out of half of one."""
    frame = tone(0.5, 30) + b"\x01"
    assert len(audio.samples(frame)) == audio.frame_bytes(30) // audio.SAMPLE_WIDTH


def test_the_wav_header_is_where_the_rate_is_carried():
    """The recogniser reads the rate out of the header, so the header has to be right."""
    pcm = tone(0.4, 120)
    wav = audio.pcm_to_wav(pcm, rate=16_000)
    with wave_open(BytesIO(wav)) as reader:
        assert reader.getframerate() == 16_000
        assert reader.getnchannels() == audio.CHANNELS
        assert reader.getsampwidth() == audio.SAMPLE_WIDTH
        assert reader.readframes(reader.getnframes()) == pcm


# ------------------------------------------------------------------------------ the VAD

FAST = {"open_ms": 60, "hangover_ms": 120, "min_speech_ms": 60, "max_segment_ms": 600}


def a_vad(**overrides: int) -> Vad:
    return Vad(threshold=0.01, **{**FAST, **overrides})


def a_shipped_vad() -> Vad:
    """A VAD built exactly the way ``voice.pipeline`` builds one."""
    config = VoiceConfig()
    return Vad(
        threshold=config.vad_threshold,
        open_ms=config.vad_open_ms,
        hangover_ms=config.vad_hangover_ms,
        min_speech_ms=config.vad_min_speech_ms,
        max_segment_ms=config.max_segment_ms,
    )


def feed_all(vad: Vad, frames: list[bytes]) -> list[tuple[str, str | None]]:
    return [
        (event.kind, event.reason)
        for event in (vad.feed(frame) for frame in frames)
        if event is not None
    ]


def test_the_default_threshold_keeps_a_measured_room_out_and_speech_in():
    """The calibration behind the default, pinned as behaviour rather than as a comment.

    An earlier version of this test pinned the gap against a frame peaking at 0.0024, and
    that was the wrong measurement: it matches the virtual "Microphone (NVIDIA Broadcast)"
    feed, not the device the pipeline opens. Re-measured on the default device with nobody
    speaking, 30 ms frames reach a median of 0.0062-0.0109, a p90 of 0.0125-0.0196 and a max
    of 0.0224-0.0280 (across runs — the room is not a constant) — and replaying that audio at
    the old 0.01 opened a segment at 450 ms that never closed, because the room never went
    quiet long enough. Synthesised speech through the same frame size measures p90 0.15-0.17,
    max 0.27.

    The loud room frames are placed consecutively, which is the worst arrangement the
    measurements allow: the open clock carries voiced frames across a dip, so scattering them
    would have been the easier case.
    """
    room = [tone(0.0075)] * 40 + [tone(0.0165)] * 20 + [tone(0.028)] * 10 + [tone(0.0075)] * 40
    assert feed_all(a_shipped_vad(), room) == [], "a room nobody is speaking in is not an utterance"

    # 51 quiet frames, because the shipped hangover is 1500 ms and this test is about the
    # threshold, not about how long a pause may last.
    speech = [tone(0.0075)] * 10 + [tone(0.15)] * 14 + [tone(0.0075)] * 51
    assert feed_all(a_shipped_vad(), speech) == [("speech_start", None), ("speech_end", "silence")]

    threshold = VoiceConfig().vad_threshold
    assert 0.028 < threshold < 0.15, "above the loudest measured room frame, below speech"


def test_a_burst_shorter_than_open_ms_never_opens_a_segment():
    """A door slam is not an utterance. This is what ``open_ms`` exists for."""
    vad = a_vad()
    events = [vad.feed(tone(0.3)) for _ in range(1)] + [vad.feed(silence()) for _ in range(3)]
    assert [e.kind if e else None for e in events] == [None, None, None, None]
    assert not vad.speaking


def test_speech_opens_after_open_ms_and_closes_after_the_hangover():
    vad = a_vad()
    opened = [vad.feed(tone(0.3)) for _ in range(2)]
    assert opened[0] is None, "one frame above the threshold is not yet an utterance"
    assert opened[1] is not None and opened[1].kind == "speech_start"
    assert opened[1].ms == 60, "the position is counted from the start of the feed"

    closed = [vad.feed(silence()) for _ in range(5)]
    end = next(event for event in closed if event is not None)
    assert end.kind == "speech_end" and end.reason == "silence"
    assert end.ms == 180, "60 ms of speech plus the 120 ms hangover"
    assert not vad.speaking


def test_the_caller_holds_frames_from_the_first_voiced_frame_not_from_the_open():
    """The preroll rule, stated in the VAD rather than in the pipeline.

    ``speech_start`` arrives one ``open_ms`` late by construction, so a caller that only
    started buffering then would hand the recogniser the word after the first consonant.
    """
    vad = a_vad()
    assert not vad.capturing
    vad.feed(tone(0.3))
    assert vad.capturing, "buffering starts on the first voiced frame"
    assert not vad.speaking, "even though the segment has not opened yet"


def test_a_burst_that_opens_nothing_is_reported_so_the_caller_can_drop_it():
    """Not ignored: the caller is holding those frames and needs to be told they are dead."""
    vad = a_vad()
    events = [vad.feed(tone(0.3))] + [vad.feed(silence()) for _ in range(5)]
    aborted = next(event for event in events if event is not None)
    assert aborted.kind == "speech_aborted" and aborted.reason == "noise"
    assert not vad.capturing, "and the buffer is released"


def test_a_segment_too_short_to_be_a_word_is_aborted_rather_than_transcribed():
    vad = a_vad(min_speech_ms=90)  # allowed: hangover_ms is longer
    [vad.feed(tone(0.3)) for _ in range(2)]  # opens at 60 ms, and no more speech follows
    events = [vad.feed(silence()) for _ in range(5)]
    end = next(event for event in events if event is not None)
    assert end.kind == "speech_aborted" and end.reason == "too_short"


def test_the_shipped_defaults_accept_a_normal_utterance():
    """The regression this exists to prevent, pinned at the real numbers.

    The defaults are open 180 ms, minimum 350 ms, hangover 1500 ms. An earlier version counted
    voiced time only up to the moment a segment opened, so every segment it opened measured
    exactly 180 ms and was aborted as too short: a microphone that heard everything and sent
    the recogniser nothing at all, with one debug line to show for it.
    """
    frames = [tone(0.3) for _ in range(14)] + [silence() for _ in range(51)]  # 420 ms, then quiet
    assert feed_all(a_shipped_vad(), frames) == [("speech_start", None), ("speech_end", "silence")]


def test_the_shipped_defaults_abort_a_cough():
    """The other half of the same setting: 210 ms of noise is not a word."""
    frames = [tone(0.3) for _ in range(7)] + [silence() for _ in range(51)]  # 210 ms
    expected = [("speech_start", None), ("speech_aborted", "too_short")]
    assert feed_all(a_shipped_vad(), frames) == expected


def test_a_pause_to_think_does_not_end_the_sentence():
    """Why the hangover is 1500 ms and not 700, measured off the log rather than chosen.

    A 2026-10-16 session heard ``'Non, ne le sucrez pas, mais donne-moi le listing du contenu
    du...'`` from 5400 ms of audio and then ``'répertoire MSI dans le disque C.'`` from 3930 ms
    of audio — one sentence, cut at a pause of a second or so, and the user asked for time to
    finish. The two halves total 9330 ms, which is also why the ceiling had to move with the
    hangover: a longer pause allowance against an 8000 ms ceiling would only relocate the cut.
    """
    frames = (
        [tone(0.3) for _ in range(14)]  # 420 ms of speech
        + [silence() for _ in range(40)]  # 1200 ms of thinking
        + [tone(0.3) for _ in range(14)]  # and the rest of the sentence
        + [silence() for _ in range(51)]  # 1530 ms, which is the end
    )
    assert feed_all(a_shipped_vad(), frames) == [
        ("speech_start", None),
        ("speech_end", "silence"),
    ], "one pause in the middle is still one utterance"

    # The same audio under the old allowance, so the change is a measured difference and not a
    # number that nobody can check.
    old = a_vad(hangover_ms=700, max_segment_ms=15_000)
    assert [kind for kind, _ in feed_all(old, frames)] == [
        "speech_start",
        "speech_end",
        "speech_start",
        "speech_end",
    ], "700 ms of hangover split it in two"

    shipped = VoiceConfig()
    assert shipped.max_segment_ms > 9_330, "longer than the longest real utterance measured here"


def test_a_monologue_is_cut_at_max_segment_ms():
    """The buffer cannot grow without bound, however long someone talks."""
    vad = a_vad(max_segment_ms=150)
    events = [vad.feed(tone(0.3)) for _ in range(10)]
    end = next(event for event in events if event is not None and event.kind == "speech_end")
    assert end.reason == "max_length"


def test_reset_forgets_a_half_spoken_segment():
    """The gate closes mid-sentence; what came before it must not be resumed after it."""
    vad = a_vad()
    [vad.feed(tone(0.3)) for _ in range(3)]
    assert vad.speaking
    vad.reset()
    assert not vad.speaking and not vad.capturing
    assert vad.feed(silence()) is None


def test_a_contradictory_vad_is_refused_at_construction():
    """A minimum longer than both timings can never be met, so it is refused, not run."""
    with pytest.raises(ValueError, match="no segment could ever be accepted"):
        Vad(threshold=0.01, open_ms=60, hangover_ms=120, min_speech_ms=500)


def test_a_threshold_outside_a_signal_range_is_refused():
    for bad in (0.0, 1.0, -0.5):
        with pytest.raises(ValueError, match="between 0 and 1"):
            Vad(threshold=bad)


# ------------------------------------------------------------------------ host contracts


def test_the_answer_is_the_last_json_object_not_the_first_line():
    """A host that warns before it answers is still answering."""
    payload = parse_json_line('a warning\n{"ok": true, "text": "bonjour"}\n')
    assert payload["text"] == "bonjour"
    assert parse_json_line('{"ok": false}\n{"ok": true, "n": 2}\n')["n"] == 2


def test_a_host_that_prints_no_json_is_an_error_not_an_empty_answer():
    with pytest.raises(HostError, match="no JSON on stdout") as exc:
        parse_json_line("PowerShell ran, said nothing useful")
    assert exc.value.code == "bad_host_output"


def test_stderr_is_diagnostics_and_never_parsed():
    """Measured: PowerShell writes its own errors in the console OEM codepage.

    That is tolerable only because nothing reads it, so the shape that is checked here is the
    one the log gets - the last three non-blank lines, joined.
    """
    result = HostResult(returncode=1, stdout="", stderr="one\n\ntwo\nthree\nfour\n")
    assert result.stderr_tail == "two | three | four"


def test_a_configured_shell_that_is_not_there_is_not_a_shell():
    """A path in the config is a claim to verify, not a fact to trust."""
    assert find_shell(r"C:\definitely\not\here\powershell.exe") is None
    assert find_shell(str(host_path("asr-host.ps1"))) == str(host_path("asr-host.ps1"))


def test_the_shell_is_found_without_being_configured():
    """Windows PowerShell 5.1 is present on every Windows install; pwsh is not."""
    shell = find_shell()
    assert shell is not None and shell.lower().endswith("powershell.exe")


async def test_a_host_that_ignores_its_deadline_is_killed_at_it(tmp_path: Path):
    """The deadline is not decoration.

    A recogniser that never returns would otherwise hold a voice segment - and the turn
    waiting behind it - open indefinitely, so the test asserts both the code and the wall
    clock: the script sleeps for half a minute and the call must not wait for it.
    """
    shell = find_shell()
    if shell is None:  # pragma: no cover - the hosts need Windows PowerShell
        pytest.skip("no Windows PowerShell on this machine")
    script = tmp_path / "sleeps.ps1"
    script.write_text("Start-Sleep -Seconds 30\n", encoding="utf-8")

    started = time.monotonic()
    with pytest.raises(HostError) as exc:
        await run_host(shell, script, timeout_s=1.0)
    elapsed = time.monotonic() - started

    assert exc.value.code == "host_timeout"
    assert "killed" in exc.value.message
    assert elapsed < 10.0, f"the deadline was honoured, not waited out ({elapsed:.1f}s)"


async def test_a_host_cancelled_mid_flight_is_killed_not_orphaned(tmp_path: Path):
    """(ADR-179 audit) The killable promise has to hold for cancellation, not only deadlines.

    ``disable()`` mid-recognise cancels the caller, and ``CancelledError`` - a BaseException -
    used to unwind past the timeout handler: a powershell.exe kept holding the SAPI recogniser
    and a core until its own internal wall clock expired (asr-host.ps1 computes its own
    deadline from the budget it was handed; up to ~115 s at the shipped maximum), while the
    panel showed the mic off. The script writes its own pid and then sits; the witness is the
    OS process itself gone after the cancel, read with ``process_guard.parent_alive``.
    """
    shell = find_shell()
    if shell is None:  # pragma: no cover - the hosts need Windows PowerShell
        pytest.skip("no Windows PowerShell on this machine")
    pid_file = tmp_path / "pid.txt"
    script = tmp_path / "reports-then-sits.ps1"
    script.write_text(
        f'Set-Content -Path "{pid_file}" -Value $PID\nStart-Sleep -Seconds 30\n',
        encoding="utf-8",
    )

    task = asyncio.create_task(run_host(shell, script, timeout_s=30.0))
    for _ in range(200):  # the child exists from exec; the file is proof of the pid to chase
        if pid_file.exists():
            break
        await asyncio.sleep(0.05)
    assert pid_file.exists(), "the host never reported a pid (fixture bug)"
    pid = int(pid_file.read_text().strip())
    assert parent_alive(pid), "the host died before the test could cancel it (fixture bug)"

    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    for _ in range(100):
        if not parent_alive(pid):
            break
        await asyncio.sleep(0.05)
    assert not parent_alive(pid), f"the host survived its caller's cancellation (pid {pid})"


async def test_a_missing_script_or_shell_is_refused_before_anything_runs(tmp_path: Path):
    """Both checks happen before ``exec``, so a typo costs nothing rather than a process."""
    shell = find_shell() or "powershell"
    with pytest.raises(HostError, match="voice shell is missing") as missing_shell:
        await run_host(r"C:\definitely\not\here\powershell.exe", host_path("asr-host.ps1"))
    assert missing_shell.value.code == "shell_missing"

    with pytest.raises(HostError, match="host script is missing") as missing_script:
        await run_host(shell, tmp_path / "nope.ps1")
    assert missing_script.value.code == "host_missing"


# ------------------------------------------------------------------------- the recogniser


class FakeAsrHost:
    """Stands in for ``asr-host.ps1``: records what it was fed, answers with a payload."""

    def __init__(self) -> None:
        self.payload: dict[str, object] = {"ok": True, "text": "bonjour"}
        self.stdin: bytes | None = None
        self.stdout: str | None = None
        self.error: HostError | None = None
        self.args: tuple[str, ...] = ()

    async def __call__(
        self,
        shell: str,
        script: Path,
        args: tuple[str, ...] = (),
        *,
        stdin: bytes | None = None,
        timeout_s: float = 20.0,
    ) -> HostResult:
        self.stdin = stdin
        self.args = args
        if self.error is not None:
            raise self.error
        return HostResult(
            returncode=0,
            stdout=self.stdout if self.stdout is not None else json.dumps(self.payload),
            stderr="",
        )


@pytest.fixture
def asr_host(monkeypatch: pytest.MonkeyPatch) -> FakeAsrHost:
    fake = FakeAsrHost()
    monkeypatch.setattr("maximus.voice.asr.run_host", fake)
    return fake


async def test_a_transcript_carries_the_hosts_own_confidence(asr_host: FakeAsrHost):
    asr_host.payload = {
        "ok": True,
        "text": "Où sont les toilettes",
        "confidence": 0.61,
        "language": "fr-FR",
        "phrases": 2,
        "truncated": False,
        "latency_ms": 812,
    }
    heard = await AsrClient(shell="powershell").recognize(tone(0.4, 240))
    assert heard.ok and heard.text == "Où sont les toilettes"
    assert heard.confidence == 0.61 and heard.phrases == 2 and heard.latency_ms == 812
    assert heard.language == "fr-FR", "decoded from the token by the host, never defaulted"


async def test_the_segment_reaches_the_host_as_a_wav_that_states_its_rate(asr_host: FakeAsrHost):
    """The header is the only place the capture rate and the recogniser meet."""
    pcm = tone(0.4, 240)
    await AsrClient(shell="powershell").recognize(pcm, sample_rate=24_000)
    assert asr_host.stdin is not None
    with wave_open(BytesIO(asr_host.stdin)) as reader:
        assert reader.getframerate() == 24_000
        assert reader.readframes(reader.getnframes()) == pcm


async def test_heard_nothing_is_a_result_and_not_a_failure(asr_host: FakeAsrHost):
    """Measured: 1.5 s of a quiet room produces ``no_match`` — a correct answer about silence.

    It must not reach the user as a failure, and must not reach them as a transcript of
    nothing either.
    """
    asr_host.payload = {"ok": False, "code": "no_match", "language": "fr-FR", "latency_ms": 40}
    heard = await AsrClient(shell="powershell").recognize(silence(1500))
    assert not heard.ok and heard.code == "no_match"
    assert heard.text == "" and heard.confidence is None


async def test_a_broken_host_is_an_error_rather_than_a_silence(asr_host: FakeAsrHost):
    asr_host.error = HostError("host_timeout", "asr-host.ps1 did not answer within 20s")
    with pytest.raises(HostError, match="did not answer"):
        await AsrClient(shell="powershell").recognize(tone(0.4, 240))


async def test_a_host_that_prints_nothing_useful_is_reported_as_broken(asr_host: FakeAsrHost):
    asr_host.stdout = "PowerShell started and said nothing parseable"
    with pytest.raises(HostError) as exc:
        await AsrClient(shell="powershell").recognize(tone(0.4, 240))
    assert exc.value.code == "bad_host_output"


async def test_a_number_that_is_not_a_number_is_dropped_not_coerced(asr_host: FakeAsrHost):
    """Python accepts ``True`` as an int, so the narrowing has to be explicit.

    A host that reported ``"latency_ms": true`` would otherwise hand a bool to a counter, and
    the nonsense that reached the UI would carry no trace of where it came from.
    """
    asr_host.payload = {
        "ok": True,
        "text": "bonjour",
        "confidence": "0.6",
        "latency_ms": True,
        "phrases": None,
    }
    heard = await AsrClient(shell="powershell").recognize(tone(0.4, 240))
    assert heard.ok and heard.text == "bonjour", "the usable part of a sloppy host is still used"
    assert heard.confidence is None and heard.latency_ms is None and heard.phrases is None


async def test_the_probe_reports_the_installed_recogniser_and_its_language(asr_host: FakeAsrHost):
    asr_host.payload = {
        "ok": True,
        "id": "MS-1036-80-DESK",
        "language": "fr-FR",
        "installed": ["MS-1036-80-DESK"],
    }
    client = AsrClient(shell="powershell")
    found = await client.probe()
    assert asr_host.args == ("-ProbeOnly", "-TimeoutSec", "15")
    assert found.language == "fr-FR" and found.recognizer == "MS-1036-80-DESK"
    assert client.language == "fr-FR"


async def test_a_machine_with_no_recogniser_says_so_with_a_code(asr_host: FakeAsrHost):
    asr_host.payload = {"ok": False, "code": "no_recognizer"}
    with pytest.raises(HostError) as exc:
        await AsrClient(shell="powershell").probe()
    assert exc.value.code == "no_recognizer"
    assert AsrClient(shell="powershell").language is None, "no probe, no claim about a language"


async def test_the_configured_language_reaches_the_host_on_both_calls(asr_host: FakeAsrHost):
    """A desktop recogniser speaks exactly one language, so the pin has to reach the chooser.

    Before this, the host took ``InstalledRecognizers()[0]`` and the Python side never told it
    what the conversation was in: on a machine with two recognisers installed, the panel could
    read "fr" while an en-US recogniser did the transcribing.
    """
    asr_host.payload = {
        "ok": True,
        "id": "MS-1036-80-DESK",
        "language": "fr-FR",
        "installed": ["MS-1036-80-DESK"],
    }
    client = AsrClient(shell="powershell", language="fr")
    await client.probe()
    asked = asr_host.args
    assert asked == ("-ProbeOnly", "-TimeoutSec", "15", "-Language", "fr")
    await client.recognize(tone(0.4, 240))
    transcribing = asr_host.args
    assert transcribing == ("-TimeoutSec", "15", "-Language", "fr"), (
        "the same pin on the call that transcribes"
    )


async def test_no_language_means_no_argument_rather_than_an_empty_one(asr_host: FakeAsrHost):
    """Empty is "no preference", and it has to look like it: an empty ``-Language ''`` would be
    a host asked to match "" and answering that nothing matches."""
    asr_host.payload = {"ok": True, "id": "MS-1036-80-DESK", "language": "fr-FR"}
    await AsrClient(shell="powershell", language="   ").probe()
    assert asr_host.args == ("-ProbeOnly", "-TimeoutSec", "15")


async def test_the_hosts_own_clock_is_cut_to_the_configured_timeout(
    asr_host: FakeAsrHost,
) -> None:
    """The host's built-in 15 s walk cap outlasts a 2-second ask: the person who set
    ``asr_timeout_s = 2`` would get a killed process instead of the phrases the host managed
    before it stopped answering. The client hands its own cap down, five seconds short of
    the kill, so the host always gets to end the walk itself. The default 20 s still yields
    the 15 s the host has always run with."""
    asr_host.payload = {"ok": True, "id": "MS-1036-80-DESK", "language": "fr-FR"}
    await AsrClient(shell="powershell", timeout_s=2.0).probe()
    assert asr_host.args == ("-ProbeOnly", "-TimeoutSec", "1")
    await AsrClient(shell="powershell", timeout_s=120.0).probe()
    assert asr_host.args == ("-ProbeOnly", "-TimeoutSec", "115")


async def test_a_language_no_installed_recogniser_speaks_comes_back_as_a_fact(
    asr_host: FakeAsrHost,
):
    """Measured 2026-10-19 against the real host: ``-Language en`` on a machine with one fr-FR
    recogniser answers ``matched: false`` and still names the fr-FR one."""
    asr_host.payload = {
        "ok": True,
        "id": "MS-1041-80-DESK",
        "language": "en-US",
        "installed": ["MS-1041-80-DESK"],
        "cultures": {"MS-1041-80-DESK": "en-US"},
        "requested_language": "fr",
        "matched": False,
    }
    found = await AsrClient(shell="powershell", language="fr").probe()
    assert found.matched is False and found.requested_language == "fr"
    assert found.cultures == {"MS-1041-80-DESK": "en-US"}
    assert found.recognizer == "MS-1041-80-DESK", "the fallback is named, not hidden"


async def test_an_older_host_printing_no_match_field_is_not_read_as_a_mismatch(
    asr_host: FakeAsrHost,
):
    asr_host.payload = {"ok": True, "id": "MS-1036-80-DESK", "language": "fr-FR"}
    found = await AsrClient(shell="powershell", language="fr").probe()
    assert found.matched is True, "no field means the host was never asked, not that it refused"


# --------------------------------------------------------------------- the synthesis host

#: The real host's contract (``hosts/tts-host.ps1``), with ``Speak`` replaced by a sleep: a
#: sentence that will not end by itself is the only way to measure a stop that is supposed to
#: end it. The marker file is how the test knows the host had actually started talking —
#: waiting on a timer instead would pass on a machine slow enough that the interrupt landed
#: before the sentence ever began.
TALKS_FOREVER_PS1 = """
param([string]$Voice = '', [int]$Rate = 0, [int]$Volume = 100)
$ErrorActionPreference = 'Stop'
function Write-Json($object) {
    ConvertTo-Json -InputObject $object -Compress
    [Console]::Out.Flush()
}
Write-Json @{
    cmd = 'ready'
    voices = @('Fake Voice')
    locales = @{'Fake Voice' = 'fr-FR'}
    default = 'Fake Voice'
}
while ($true) {
    $line = [Console]::In.ReadLine()
    if ($null -eq $line) { break }
    if ($line -notmatch 'speak') { continue }
    Write-Json @{ cmd = 'begin'; chars = 7; voice = 'Fake Voice' }
    [IO.File]::WriteAllText('__MARKER__', 'speaking')
    Start-Sleep -Seconds 30
    Write-Json @{ cmd = 'end'; ms = 30000; voice = 'Fake Voice' }
}
"""


async def test_interrupting_the_synthesis_host_cuts_the_sentence_rather_than_waiting_for_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The mid-sentence stop, measured against a host that will not stop by itself.

    Two traps, both of which leave the button doing nothing while looking like it worked.
    ``stop()`` takes the lock an in-flight ``speak()`` holds for its whole duration, so a stop
    written that way queues behind the words it was called to end. And killing the host cancels
    the reader task that was going to report the death, which would leave the sentence parked in
    ``_await_event`` until its own 120 s timeout — silent at the speakers, "speaking" on screen
    for two more minutes. The wall clock is the assertion: the script sleeps for half a minute,
    and neither the interrupt nor the sentence may wait for it.
    """
    shell = find_shell()
    if shell is None:  # pragma: no cover - the hosts need Windows PowerShell
        pytest.skip("no Windows PowerShell on this machine")
    marker = tmp_path / "speaking.txt"
    script = tmp_path / "talks-forever.ps1"
    script.write_text(TALKS_FOREVER_PS1.replace("__MARKER__", str(marker)), encoding="utf-8")
    # The seam is the host *script*, not the shell: `TtsHost` always runs the host this build
    # ships, so pointing it elsewhere is the only way to get a sentence that outlasts its own
    # deadline without asking the speakers on this machine to talk for half a minute.
    monkeypatch.setattr("maximus.voice.tts.host_path", lambda name: script)

    host = TtsHost(shell=shell, start_timeout_s=20.0, speak_timeout_s=120.0)
    sentence = asyncio.create_task(host.speak("une phrase qui ne veut pas finir"))
    try:
        # The host writes this file the moment it starts the sentence, so the test never waits
        # out a timer on a process that had not got there yet.
        await wait_for(lambda: marker.exists(), timeout_s=20.0)

        started = time.monotonic()
        await asyncio.wait_for(host.interrupt(), timeout=5.0)
        elapsed = time.monotonic() - started
        result = await asyncio.wait_for(sentence, timeout=5.0)
    finally:
        await host.stop()

    assert elapsed < 5.0, f"the stop landed at once, not after the sentence ({elapsed:.1f}s)"
    assert result.ok is False
    assert result.code == "interrupted", "a stop the person asked for, reported as one"
    assert host.running is False, "the host is gone; the next sentence starts a new one"


class _QuietProcess:
    """A host process as far as ``_kill`` looks at one: already gone, and it said nothing.

    Shaped by hand rather than started for real: the three attributes ``_kill`` touches are the
    whole contract here, and a live process would mean a second host to observe one line of
    bookkeeping.
    """

    def __init__(self) -> None:
        self.returncode: int | None = 0
        self.stdin = None

    def terminate(self) -> None:
        return None

    def kill(self) -> None:
        return None

    async def wait(self) -> None:
        return None


async def test_a_host_closed_under_a_waiter_wakes_that_waiter_itself() -> None:
    """The close says what the reader would have said, when the cancel got there first.

    Usually the pipe reports the death on its own: measured on this machine, killing the host
    delivers an EOF that the reader turns into the line a waiter is parked on, and the
    wall-clock test above passes with or without the line pinned here. What this covers is the
    other ordering. The process exit and the end of the pipe are two separate completions, and
    ``_kill`` cancels the reader as soon as the first one lands — if the second had not been
    processed yet, whoever is parked in ``speak()`` would sit out its own 120 s timeout: silent
    at the speakers, "speaking" on the screen for two more minutes.
    """
    host = TtsHost(shell="powershell.exe")
    process: Any = _QuietProcess()
    host._process = process
    host._reader = asyncio.create_task(asyncio.sleep(30))

    await host._kill()

    assert host._events.get_nowait()["cmd"] == _EOF, "the waiter was handed the news, not left"


# ---------------------------------------------------------------------------- capture

#: Verbatim in shape from the ffmpeg build installed on this machine: video devices listed first,
#: the audio ones marked ``(audio)``, and an exit code of 1 whatever it finds.
MEASURED_DEVICE_LIST = b"""
[dshow @ 000001d8b7e4a1c0] DirectShow video devices (some may be incompatible with dshow)
[dshow @ 000001d8b7e4a1c0] "Integrated Camera" (video)
[dshow @ 000001d8b7e4a1c0] DirectShow audio devices
[dshow @ 000001d8b7e4a1c0] "Microphone (USB 2.0 Camera)" (audio)
[dshow @ 000001d8b7e4a1c0] "Microphone (NVIDIA Broadcast)" (audio)
"""

#: The same machine, asked of the ffmpeg a bundle now carries (n9.0.2, ADR-142), captured verbatim
#: from ``stderr`` on 2026-11-03 — CRLF and all, split across source lines only because the
#: alternative names run past 100 characters. It is a different shape in three ways that all matter:
#: the log prefix names ffmpeg's input context (``in#0``) instead of the demuxer (``dshow``), there
#: is no ``DirectShow audio devices`` header, and video, audio and unusable ``(none)`` devices sit
#: in one flat list with a third-party filter's own logging pushed between them. The pattern that
#: required ``[dshow`` matched none of it, and the bundle reported a machine with no microphone.
BUNDLED_DEVICE_LIST = (
    b'[in#0 @ 000002052fc20600] "USB 2.0 Camera" (video)\r\n'
    b'[in#0 @ 000002052fc20600]   Alternative name '
    b'"@device_pnp_\\\\?\\usb#vid_0c45&pid_636b&mi_00#7&315a9f63&0&0000'
    b'#{65e8773d-8f56-11d0-a3b9-00a0c9223196}\\global"\r\n'
    b"I2026-11-03 18:58:30.225625 (63476) [INFO] [VCAMDS] ffmpeg.exe\r\n"
    b"I2026-11-03 18:58:30.226626 (63476) [INFO] [VCAMDS] Creating WndMsg Listener Window\r\n"
    b'[in#0 @ 000002052fc20600] "Camera (NVIDIA Broadcast)" (video)\r\n'
    b'[in#0 @ 000002052fc20600] "OBS Virtual Camera" (none)\r\n'
    b'[in#0 @ 000002052fc20600]   Alternative name '
    b'"@device_sw_{860BB310-5D01-11D0-BD3B-00A0C911CE86}'
    b'\\{A3FCE0F5-3493-419F-958A-ABA1250EC20B}"\r\n'
    b'[in#0 @ 000002052fc20600] "Microphone (USB 2.0 Camera)" (audio)\r\n'
    b'[in#0 @ 000002052fc20600]   Alternative name '
    b'"@device_cm_{33D9A762-90C8-11D0-BD43-00A0C911CE86}'
    b'\\wave_{87E1B5C8-96D8-432A-9938-45E10A4170AA}"\r\n'
    b'[in#0 @ 000002052fc20600] "Microphone (NVIDIA Broadcast)" (audio)\r\n'
    b"[in#0 @ 000002052fc20600] Error opening input file dummy.\r\n"
)


class FakeRun:
    def __init__(
        self, *, stderr: bytes = b"", error: Exception | None = None, returncode: int = 1
    ) -> None:
        self.stderr = stderr
        self.error = error
        self.returncode = returncode
        self.commands: list[list[str]] = []

    def __call__(self, command: list[str], **kwargs: object) -> SimpleNamespace:
        self.commands.append(command)
        if self.error is not None:
            raise self.error
        return SimpleNamespace(stderr=self.stderr, returncode=self.returncode, stdout=b"")


@pytest.fixture
def fake_ffmpeg(monkeypatch: pytest.MonkeyPatch):
    """Replace the subprocess module capture uses, so the test needs neither ffmpeg nor a mic.

    The fake exits 1 because the installed build does (measured) — a fake that always returned 0
    would let a bug that reads the return code pass unnoticed. The bundled build exits 0, and the
    check that reads its output says so explicitly: neither code is the answer.
    """

    def install(run: FakeRun) -> FakeRun:
        monkeypatch.setattr(
            capture_mod,
            "subprocess",
            SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired),
        )
        return run

    return install


@pytest.fixture
def an_ffmpeg(tmp_path: Path) -> str:
    """A path that exists, because ``list_devices`` checks before it runs.

    The bytes do not matter — nothing execs this file, the subprocess module is replaced.
    """
    fake = tmp_path / "ffmpeg.exe"
    fake.write_bytes(b"MZ")
    return str(fake)


def test_the_device_list_is_ffmpegs_own_words(fake_ffmpeg, an_ffmpeg: str) -> None:
    run = fake_ffmpeg(FakeRun(stderr=MEASURED_DEVICE_LIST))
    devices, failure = list_devices(an_ffmpeg)
    assert failure is None
    assert devices == ("Microphone (USB 2.0 Camera)", "Microphone (NVIDIA Broadcast)")
    assert "Integrated Camera" not in devices, "a video device is not a microphone"
    assert run.commands[0][-2:] == ["-i", "dummy"]


def test_the_bundled_builds_flat_listing_gives_the_same_microphones(
    fake_ffmpeg, an_ffmpeg: str
) -> None:
    """The copy a bundle carries spells the same machine differently, and still has to answer.

    Captured from the staged ``tools\\ffmpeg\\ffmpeg.exe`` on 2026-11-03: the two microphones are
    the same two, but the listing is flat, prefixed with ffmpeg's own input context instead of the
    demuxer's name, with a ``(none)`` camera and a third-party filter's logging pushed in between.
    The pattern that required ``[dshow`` in the prefix read that output as a machine with no
    microphone, which is the only reason this check exists.
    """
    run = fake_ffmpeg(FakeRun(stderr=BUNDLED_DEVICE_LIST, returncode=0))
    devices, failure = list_devices(an_ffmpeg)
    assert failure is None
    assert devices == ("Microphone (USB 2.0 Camera)", "Microphone (NVIDIA Broadcast)")
    assert "USB 2.0 Camera" not in devices, "the camera is a video device, not a microphone"
    assert "OBS Virtual Camera" not in devices, "a (none) device is not a microphone either"
    assert not any(d.startswith("Alternative name") for d in devices), "those are not devices"
    assert run.commands[0][-2:] == ["-i", "dummy"]


def test_a_flat_listing_with_no_audio_device_reports_ffmpegs_words(
    fake_ffmpeg, an_ffmpeg: str
) -> None:
    """The other half: a machine that really has no microphone still says so, in its own words.

    The bundled listing with every ``(audio)`` turned into ``(none)`` is what a machine with only
    cameras looks like to this parser, and the answer has to be a failure carrying ffmpeg's first
    line — not an empty device list that a caller could read as "no microphone configured".
    """
    fake_ffmpeg(FakeRun(stderr=BUNDLED_DEVICE_LIST.replace(b"(audio)", b"(none)"), returncode=0))
    devices, failure = list_devices(an_ffmpeg)
    assert devices == ()
    assert failure is not None and failure.code == "no_devices"
    assert "USB 2.0 Camera" in failure.detail, "ffmpeg's own words, not a guess"


def test_a_machine_with_no_microphone_reports_why(fake_ffmpeg, an_ffmpeg: str) -> None:
    fake_ffmpeg(FakeRun(stderr=b"[dshow] Could not find a device\n"))
    devices, failure = list_devices(an_ffmpeg)
    assert devices == ()
    assert failure is not None and failure.code == "no_devices"
    assert "Could not find a device" in failure.detail, "ffmpeg's own words, not a guess"


def test_a_probe_that_cannot_run_ffmpeg_is_a_failure_with_a_code(
    fake_ffmpeg, an_ffmpeg: str
) -> None:
    fake_ffmpeg(FakeRun(error=OSError("Access is denied")))
    devices, failure = list_devices(an_ffmpeg)
    assert devices == () and failure is not None
    assert failure.code == "ffmpeg_failed"

    devices, failure = list_devices(r"C:\not\here\ffmpeg.exe")
    assert devices == () and failure is not None and failure.code == "ffmpeg_missing"


def test_a_configured_ffmpeg_path_is_verified_not_trusted(tmp_path: Path) -> None:
    real = tmp_path / "ffmpeg.exe"
    real.write_bytes(b"")
    assert find_ffmpeg(str(real)) == str(real)
    assert find_ffmpeg(r"C:\not\here\ffmpeg.exe") is None


#: A copy on ``PATH``, for the checks that have to know the bundle did *not* win.
PATH_COPY = r"C:\Windows\ffmpeg.exe"


def _a_bundled_copy(tmp_path: Path) -> Path:
    """The staged layout — ``tools\\ffmpeg\\ffmpeg.exe`` under a stand-in for a bundle root.

    An empty file, because nothing here runs it: these checks are about *which* path the finder
    answers with, and the binary that answers is the bundle's own, measured by
    ``scripts/portable-probe.mjs`` against a real staged tree.
    """
    directory = tmp_path.joinpath(*BUNDLED_FFMPEG[:-1])
    directory.mkdir(parents=True)
    exe = directory / BUNDLED_FFMPEG[-1]
    exe.write_bytes(b"")
    return exe


def test_a_copy_named_by_the_environment_beats_the_one_on_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bundled = _a_bundled_copy(tmp_path)
    monkeypatch.setenv("MAXIMUS_FFMPEG_DIR", str(tmp_path / "tools" / "ffmpeg"))
    monkeypatch.setattr("maximus.voice.capture.shutil.which", lambda _name: PATH_COPY)

    assert find_ffmpeg() == str(bundled)
    assert ffmpeg_origin(str(bundled)) == "bundled"


def test_the_environment_variable_may_name_the_executable_itself(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both spellings someone uses when moving a bundle by hand: the folder, or the exe."""
    bundled = _a_bundled_copy(tmp_path)
    monkeypatch.setattr("maximus.voice.capture.shutil.which", lambda _name: PATH_COPY)

    monkeypatch.setenv("MAXIMUS_FFMPEG_DIR", str(bundled))
    assert shipped_ffmpeg() == bundled
    monkeypatch.setenv("MAXIMUS_FFMPEG_DIR", str(bundled.parent))
    assert shipped_ffmpeg() == bundled


def test_an_environment_variable_that_points_nowhere_leaves_path_answering(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("MAXIMUS_FFMPEG_DIR", str(tmp_path / "no-such-directory"))
    monkeypatch.setattr("maximus.voice.capture.shutil.which", lambda _name: PATH_COPY)

    assert shipped_ffmpeg() is None
    assert find_ffmpeg() == PATH_COPY
    assert ffmpeg_origin(PATH_COPY) == "path"


def test_a_bundled_copy_does_not_rescue_a_configured_path_that_is_not_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The no-fallback rule, now with a bundle in the way.

    A bundle that carries ffmpeg makes "just use the other one" the tempting thing to do about a
    typo in ``[voice].ffmpeg_path``. It is still refused: the configured path is an explicit
    choice, and a machine that has two copies and uses neither is a machine the person should be
    told about rather than one that quietly works.
    """
    _a_bundled_copy(tmp_path)
    monkeypatch.setenv("MAXIMUS_FFMPEG_DIR", str(tmp_path / "tools" / "ffmpeg"))
    monkeypatch.setattr("maximus.voice.capture.shutil.which", lambda _name: PATH_COPY)

    assert find_ffmpeg(r"C:\not\here\ffmpeg.exe") is None
    assert ffmpeg_origin(None, r"C:\not\here\ffmpeg.exe") == ""


def test_a_development_checkout_reports_no_bundled_copy(monkeypatch: pytest.MonkeyPatch) -> None:
    """A venv run is not a bundle, and must not report a binary it never staged.

    ``MAXIMUS_FFMPEG_DIR`` is cleared rather than set: the answer this check makes is about the
    walk from this file, and an ambient variable would answer a different question.
    """
    monkeypatch.delenv("MAXIMUS_FFMPEG_DIR", raising=False)

    assert shipped_ffmpeg() is None
    assert ffmpeg_origin(r"C:\Program Files (x86)\ffmpeg\bin\ffmpeg.exe") == "path"


def test_the_origin_folds_case_and_separators_and_nothing_else(tmp_path: Path) -> None:
    real = tmp_path / "ffmpeg.exe"
    real.write_bytes(b"")
    assert ffmpeg_origin(str(real), configured=str(real).upper().replace("\\", "/")) == "configured"
    assert ffmpeg_origin(str(real), configured=str(tmp_path / "other.exe")) == "path"
    assert ffmpeg_origin(None) == ""


def test_the_probe_says_which_copy_it_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``ffmpeg_source`` in the report, for the case a bundle makes ambiguous.

    A machine with ffmpeg installed *and* a bundle carrying its own has two real answers to "which
    ffmpeg is the microphone using", and the path alone does not say which won.
    """
    bundled = _a_bundled_copy(tmp_path)
    monkeypatch.setattr(capture_mod, "shipped_ffmpeg", lambda: bundled)
    monkeypatch.setattr(
        "maximus.voice.availability.find_ffmpeg", lambda _path: str(bundled)
    )
    monkeypatch.setattr("maximus.voice.availability.find_shell", lambda _: "powershell.exe")
    monkeypatch.setattr("maximus.voice.availability.list_devices", lambda _: (("Mic",), None))
    monkeypatch.setattr(
        "maximus.voice.availability._run_probe", lambda *_a: {"ok": False, "code": "no_voice"}
    )

    machine = probe(asr_engine="none", data_dir=tmp_path / "data")

    assert machine.ffmpeg == str(bundled)
    assert machine.ffmpeg_source == "bundled"
    assert machine.describe()["ffmpeg_source"] == "bundled"


async def test_an_unopened_capture_is_an_error_with_the_device_in_it() -> None:
    capture = PcmCapture(ffmpeg="ffmpeg", device="Microphone (USB 2.0 Camera)")
    with pytest.raises(CaptureError) as exc:
        await capture.read_frame()
    assert exc.value.code == "not_open"
    assert "Microphone (USB 2.0 Camera)" in exc.value.message


async def test_opening_without_a_device_is_refused_rather_than_guessing() -> None:
    capture = PcmCapture(ffmpeg="ffmpeg", device="")
    with pytest.raises(CaptureError) as exc:
        await capture.open()
    assert exc.value.code == "no_device"


# --------------------------------------------------------------------------- discovery


def test_a_capability_is_advertised_only_for_the_part_that_answered() -> None:
    """The UI renders capabilities as controls, so each one is a promise.

    A machine with voices but no microphone gets a synthesis control and no microphone
    control — which is the whole reason this module exists.
    """
    only_tts = VoiceAvailability(ffmpeg=None, devices=(), voices=("Microsoft Hortense Desktop",))
    assert only_tts.capabilities() == ("voice.tts",)
    assert not only_tts.capture_ok and only_tts.tts_ok

    only_capture = VoiceAvailability(ffmpeg=r"C:\ffmpeg\bin\ffmpeg.exe", devices=("Mic",))
    assert only_capture.capabilities() == ("voice.capture",)


def test_an_unknown_language_is_not_a_language() -> None:
    """The host answers ``unknown`` when it cannot decode its own token.

    Treating that as a language would put "unknown" in the UI where a user would read it as
    a fact about their microphone.
    """
    availability = VoiceAvailability(asr_language="unknown", devices=("Mic",), ffmpeg="ffmpeg")
    assert not availability.asr_ok
    assert "voice.asr" not in availability.capabilities()


def test_a_machine_with_nothing_installed_advertises_nothing() -> None:
    assert VoiceAvailability().capabilities() == ()


def test_the_default_microphone_is_matched_to_a_name_ffmpeg_can_open() -> None:
    """Windows and dshow are two enumerations, and the capture path speaks only the second.

    Measured on this machine: ffmpeg lists the camera first and the Broadcast feed second,
    Windows lists them the other way round. So the default arrives as a name to be looked up,
    never as an index into someone else's list.
    """
    machine = VoiceAvailability(
        ffmpeg="ffmpeg",
        devices=("Microphone (USB 2.0 Camera)", "Microphone (NVIDIA Broadcast)"),
        default_capture="Microphone (NVIDIA Broadcast)",
        default_capture_role="console",
    )
    assert machine.default_capture_device == "Microphone (NVIDIA Broadcast)"


def test_a_default_that_ffmpeg_cannot_open_is_not_a_device() -> None:
    """A default Windows can name and dshow cannot open is reported, not quietly replaced.

    The pipeline still captures — from the first listed device — but the availability probe
    puts the substitution in ``problems``, where the UI shows it, rather than letting the
    user find out by hearing themselves through the wrong microphone.
    """
    machine = VoiceAvailability(
        ffmpeg="ffmpeg",
        devices=("Microphone (USB 2.0 Camera)",),
        default_capture="Headset Earphone (Bluetooth)",
        default_capture_role="communications",
    )
    assert machine.default_capture_device is None


def test_no_default_is_not_reported_as_the_first_device() -> None:
    """``None`` means the machine was asked and did not answer.

    Collapsing that into ``devices[0]`` here would put the guess where the fact was, and the
    pipeline's own fallback — which names itself as a fallback — would never run.
    """
    machine = VoiceAvailability(ffmpeg="ffmpeg", devices=("Microphone (USB 2.0 Camera)",))
    assert machine.default_capture is None
    assert machine.default_capture_device is None


def test_case_and_spacing_are_not_part_of_a_devices_name() -> None:
    """The lookup is forgiving; what gets handed to ffmpeg is exact.

    dshow matches the string verbatim, so a configured name that differs only in case still
    has to resolve to ffmpeg's own spelling rather than to the user's.
    """
    devices = ("Microphone (USB 2.0 Camera)", "Microphone (NVIDIA Broadcast)")
    assert resolve_device("microphone (usb 2.0 camera)", devices) == devices[0]
    assert resolve_device("Microphone (NVIDIA   Broadcast)", devices) == devices[1]
    assert resolve_device("Microhone (USB 2.0 Camera)", devices) is None


def test_the_probe_answer_is_what_the_ui_is_told() -> None:
    availability = VoiceAvailability(
        shell=r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
        ffmpeg=r"C:\ffmpeg\bin\ffmpeg.exe",
        devices=("Microphone (USB 2.0 Camera)", "Microphone (NVIDIA Broadcast)"),
        voices=("Microsoft Hortense Desktop", "Microsoft Zira Desktop"),
        default_voice="Microsoft Hortense Desktop",
        asr_language="fr-FR",
        asr_recognizer="MS-1036-80-DESK",
    )
    described = availability.describe()
    assert described["asr_language"] == "fr-FR"
    assert described["devices"] == [
        "Microphone (USB 2.0 Camera)",
        "Microphone (NVIDIA Broadcast)",
    ]
    assert described["problems"] == []


# --------------------------------------------------------------------- the second engine
#
# Everything below runs without faster-whisper: the client takes a model object, and these
# tests hand it one. That is not a shortcut around the dependency, it is the boundary the
# product already has — `load_model` is the only place that imports the library, so the
# behaviour of the recogniser (what counts as hearing nothing, what counts as a broken
# engine, what a timeout costs) is checkable on any machine, including one that never
# installed the extra.


class FakeModel:
    """Stands in for a CTranslate2 Whisper model: answers with segments, or fails."""

    def __init__(
        self,
        segments: list[SimpleNamespace] | None = None,
        *,
        language: str = "fr",
        error: Exception | None = None,
        delay_s: float = 0.0,
    ) -> None:
        self.segments = segments if segments is not None else []
        self.language = language
        self.error = error
        self.delay_s = delay_s
        self.calls: list[dict[str, object]] = []

    def transcribe(self, audio: object, **kwargs: object) -> tuple[list[SimpleNamespace], object]:
        self.calls.append({"audio": audio, **kwargs})
        if self.delay_s:
            time.sleep(self.delay_s)
        if self.error is not None:
            raise self.error
        return list(self.segments), SimpleNamespace(
            language=self.language, language_probability=0.91
        )


def _segment(text: str, avg_logprob: float = -0.5) -> SimpleNamespace:
    return SimpleNamespace(text=text, avg_logprob=avg_logprob)


def _client(model: object, **options: object) -> WhisperClient:
    return WhisperClient(
        WhisperOptions(**options),  # type: ignore[arg-type]
        data_dir=Path("unused-in-this-test"),
        model=model,
        timeout_s=0.2,
    )


def test_weights_are_present_only_when_a_snapshot_resolves(tmp_path: Path) -> None:
    """The cache layout, checked rather than assumed.

    Measured on this machine: `download_root` writes ``models--Systran--faster-whisper-base``
    with a ``snapshots`` entry whose ``model.bin`` is a *link* into a content-addressed blob
    store. A check that looked for ``<dir>/base/model.bin`` would report every real download
    as missing, and one that only looked for the directory would call a half-fetched download
    a model.
    """
    assert not model_present("base", data_dir=tmp_path)

    snapshot = (
        tmp_path
        / "models"
        / "whisper"
        / "models--Systran--faster-whisper-base"
        / "snapshots"
        / "abc123"
    )
    snapshot.mkdir(parents=True)
    assert not model_present("base", data_dir=tmp_path), "an empty snapshot is not a model"

    (snapshot / "model.bin").write_bytes(b"\x00" * 16)
    assert model_present("base", data_dir=tmp_path)
    assert not model_present("small", data_dir=tmp_path)


def test_float_samples_are_scaled_the_way_the_model_expects() -> None:
    """s16le to float32, with full scale at 1.0.

    The scaling is the whole contract between capture and the model: get it wrong by a factor
    of 32768 and the audio is either silence or clipping, and Whisper still returns a
    confident answer. Checked against the shipped ``FULL_SCALE`` rather than a literal so the
    two cannot drift apart.
    """
    import numpy

    pcm = array.array("h", [0, 32767, -32768, 16384]).tobytes()
    values = to_float32(pcm)
    assert isinstance(values, numpy.ndarray) and values.dtype == numpy.float32
    assert values[0] == 0.0
    # Full scale is 32767/32768, not 1.0: the positive half of s16le is one count shorter than
    # the negative half, and a test that demanded 1.0 would fail on correct code.
    assert abs(values[1] - 32767 / audio.FULL_SCALE) < 1e-6
    assert abs(values[2] + 1.0) < 1e-6
    assert abs(values[3] - 0.5) < 1e-6


def test_the_extra_is_looked_up_without_being_imported() -> None:
    """The question is "is it installed", and answering it must not cost the import.

    Importing faster-whisper pulls in ctranslate2 and onnxruntime — the 245 MB this extra adds.
    The startup probe asks this question on every launch, so importing here would make every
    launch on a machine that has no speech model pay for a model it does not have.

    Asserting the answer against ``find_spec`` restates the implementation and cannot fail: the
    two sides are the same expression. What *can* fail is the call reaching into
    ``sys.modules`` — measured here as the set of modules it added, so a machine that already
    loaded the extra for another test does not turn this into a false failure.
    """
    before = set(sys.modules)
    package_present()
    added = set(sys.modules) - before
    assert "faster_whisper" not in added, (
        "package_present asked whether the extra is installed by importing it"
    )


async def test_a_transcript_carries_the_models_own_probability() -> None:
    """``exp(avg_logprob)`` is the number the model produced, and it is not the host's number."""
    client = _client(FakeModel(segments=[_segment(" Bonjour tout le monde ", -0.5108)]))
    result = client.recognize_sync(b"\x00" * 64)
    assert result.ok and result.text == "Bonjour tout le monde"
    assert result.confidence is not None
    assert abs(result.confidence - math.exp(-0.5108)) < 1e-6
    assert result.language == "fr"
    assert result.phrases == 1
    assert result.latency_ms is not None


async def test_two_segments_join_and_their_probabilities_average() -> None:
    client = _client(FakeModel(segments=[_segment("un", -1.0), _segment("deux", 0.0)]))
    result = client.recognize_sync(b"\x00" * 64)
    assert result.ok and result.text == "un deux"
    assert result.phrases == 2
    assert result.confidence is not None
    assert abs(result.confidence - math.exp(-0.5)) < 1e-6


async def test_heard_nothing_is_the_same_answer_the_host_gives() -> None:
    """The distinction the System.Speech host makes has to survive the engine swap.

    A segment the VAD called speech and the model transcribed to nothing is an answer, not a
    fault: the pipeline logs it and stays idle. Turning it into an error would put the
    microphone into "error" over a cough.
    """
    client = _client(FakeModel(segments=[]))
    result = client.recognize_sync(b"\x00" * 64)
    assert not result.ok and result.code == "no_match"
    assert result.language == "fr", "and the language it detected still travels"


async def test_a_model_that_raises_is_a_result_and_not_a_dead_pipeline() -> None:
    client = _client(FakeModel(error=RuntimeError("ct2 blew up")))
    result = client.recognize_sync(b"\x00" * 64)
    assert not result.ok and result.code == "recognise_failed"


async def test_a_model_that_never_answers_costs_one_late_transcript() -> None:
    """The trade the design makes, pinned.

    A process can be killed; a thread cannot. So the caller gives up at the timeout and the
    inference finishes in the background — which is why the next segment still gets a
    recogniser instead of a wedged pipeline.
    """
    client = _client(FakeModel(segments=[_segment("tard")], delay_s=0.5))
    result = await client.recognize(b"\x00" * 64)
    assert not result.ok and result.code == "asr_timeout"


async def test_a_hung_inference_holds_its_own_worker_not_the_shared_pool() -> None:
    """(ADR-179 audit) The default executor was the wrong room to leak into.

    A Whisper timeout used to occupy a thread of the loop's DEFAULT executor - the pool every
    ``asyncio.to_thread`` in the backend uses (the RAG probes and embeds, the shell stop at
    quit, the about dials), one per over-running utterance - and admitted a SECOND
    ``transcribe()`` on the same model for the next segment. The client now owns one worker,
    and a segment spoken while it is in flight is refused by name.
    """
    model = FakeModel(segments=[_segment("tard")], delay_s=0.5)
    client = _client(model)  # timeout_s=0.2
    assert client._worker._max_workers == 1, "the pool is private and holds exactly one thread"

    # Two calls genuinely in flight at once (fixture read: on this Python ``wait_for`` does
    # NOT release before an un-cancellable executor future completes, so a sequential
    # first-then-second pair arrives with the worker already free - my take 1 of this test
    # failed exactly there, kept in this comment). The concurrency is driven by tasks.
    running = asyncio.create_task(client.recognize(b"\x00" * 64))
    for _ in range(100):  # the worker has started: the model call landed, it is still sleeping
        if model.calls:
            break
        await asyncio.sleep(0.02)
    second = await client.recognize(b"\x00" * 64)
    assert not second.ok and second.code == "asr_busy", "no second transcribe on one model"
    first = await running
    assert not first.ok and first.code == "asr_timeout"
    assert len(model.calls) == 1, "only the refused call's gate closed, never the model"

    # The await returned at the deadline while the thread is STILL inferring - measured at
    # scratch/adr179-c5-whisper-timing.py - so the gate must still be shut at this instant:
    # a fourth call right here is refused too, and this is the assertion that reddened the
    # first version of the fix (a future-resolution callback used to reopen the gate early).
    fourth = await client.recognize(b"\x00" * 64)
    assert not fourth.ok and fourth.code == "asr_busy", "the thread, not the await, owns the gate"

    # And the refusal is a posture, not a verdict: once the worker really frees (the fake
    # sleeps 0.5 from t=0), the next segment is admitted again. It times out too - what is
    # pinned is that it reached the MODEL, i.e. the gate let it through.
    await asyncio.sleep(0.5)
    fifth = await client.recognize(b"\x00" * 64)
    assert not fifth.ok and fifth.code == "asr_timeout"
    assert len(model.calls) == 2, "the busy gate opened when the worker freed"
    await client.close()


async def test_a_missing_engine_is_reported_per_utterance_not_at_construction() -> None:
    """A client built on a machine without the extra must still be constructible.

    The probe decides whether to build one; if it is wrong, or the weights are deleted while
    running, the failure belongs to the utterance that needed them.
    """
    client = WhisperClient(WhisperOptions(model="base"), data_dir=Path("definitely-not-here"))
    result = client.recognize_sync(b"\x00" * 64)
    assert not result.ok and result.code in {"not_installed", "model_absent"}


async def test_the_language_moves_between_utterances_without_reloading_anything() -> None:
    """The one thing about a Whisper run that is not baked into the weights.

    Pinned because it is what makes `[voice].language` a live setting: the same loaded model
    answers the sentence after the pick, so changing language costs an argument rather than the
    seconds it takes to load 145 MB. The model object is the assertion — a client that rebuilt
    it would still answer in the new language, and would be slow enough in a live conversation
    for that to be the bug.
    """
    model = FakeModel(segments=[_segment("bonjour")])
    client = _client(model, language="fr")

    client.recognize_sync(b"\x00" * 64)
    assert model.calls[-1]["language"] == "fr"

    client.set_language("en")
    client.recognize_sync(b"\x00" * 64)
    heard = model.calls[-1]["language"]
    assert heard == "en", "the same loaded model, the next argument"
    assert client.language == "en"


async def test_an_empty_language_puts_detection_back_on_as_the_model_reads_it() -> None:
    """`""` has to reach `transcribe` as None, not as an empty string.

    Whisper treats `language=""` as "no preference" only by accident of its own argument
    handling; the product's contract is None, and the difference is whether the engine detects
    or errors.
    """
    model = FakeModel(segments=[_segment("bonjour")])
    client = _client(model, language="fr")
    client.set_language("")
    client.recognize_sync(b"\x00" * 64)
    assert model.calls[-1]["language"] is None
    assert client.probe().language == "und"


#: What this machine's synthesiser reports, measured: Hortense is fr-FR and Zira is en-US.
#: Spelled with the locale beside the name because that is the only form a language picker can
#: be built from — the name alone says nothing about what a voice speaks.
VOICES = ["Microsoft Hortense Desktop", "Microsoft Zira Desktop"]
LOCALES = {"Microsoft Hortense Desktop": "fr-FR", "Microsoft Zira Desktop": "en-US"}


def _probe_machine(
    monkeypatch: pytest.MonkeyPatch,
    *,
    installed: bool = True,
    weights: bool | None = True,
    recogniser: str | None = "MS-1036-80-DESK",
    answer_language: str = "fr-FR",
    requested: str = "",
    matched: bool = True,
    shipped: Path | None = None,
    locales: dict[str, str] | None = None,
) -> None:
    """Patch the four things `probe` asks the machine, and the three it asks about Whisper.

    ``shipped`` is patched rather than left to the real discovery so a test run on a machine
    that happens to set ``MAXIMUS_MODEL_DIR`` — or that is running a frozen build — still gets the
    machine this helper describes.

    ``answer_language``/``requested``/``matched`` describe the recognisers installed and the
    language asked for, in the shape the host answers in: the host is the thing that decodes a
    culture out of an id token, so a test that wanted "this Windows speaks en-US" has to say so
    through the host's payload rather than through the probe's arguments.
    """
    answers = {
        "asr-host.ps1": (
            {
                "ok": True,
                "language": answer_language,
                "id": recogniser,
                "installed": [recogniser],
                "cultures": {recogniser: answer_language},
                "requested_language": requested,
                "matched": matched,
            }
            if recogniser
            else {"ok": False, "code": "no_recogniser"}
        ),
        "tts-host.ps1": {
            "ok": True,
            "voices": ["Microsoft Hortense Desktop"],
            "default": "Microsoft Hortense Desktop",
            # Absent unless a test asks for it: that is what an older host answers, and the
            # picker has to cope with it by offering nothing rather than a guessed list.
            **(
                {"locales": locales, "voices": [*(locales or {})]} if locales is not None else {}
            ),
        },
        "default-input-host.ps1": {
            "ok": True,
            "default": "Mic",
            "role": "console",
            "endpoints": ["Mic"],
        },
    }
    monkeypatch.setattr("maximus.voice.availability.find_shell", lambda _: "powershell.exe")
    monkeypatch.setattr("maximus.voice.availability.find_ffmpeg", lambda _: "ffmpeg.exe")
    monkeypatch.setattr("maximus.voice.availability.list_devices", lambda _: (("Mic",), None))
    monkeypatch.setattr(
        "maximus.voice.availability._run_probe",
        lambda shell, script, args: answers.get(script, {}),
    )
    monkeypatch.setattr("maximus.voice.availability.package_present", lambda: installed)
    monkeypatch.setattr("maximus.voice.whisper.package_present", lambda: installed)
    monkeypatch.setattr("maximus.voice.availability.shipped_models_dir", lambda: shipped)
    if weights is not None:
        # Patched on `whisper`, not on `availability`: the probe no longer asks the presence
        # question itself, it asks `size_status` and `inventory`, and those live in `whisper.py`.
        # Patching the old name would leave the size inventory answering from the real disk.
        monkeypatch.setattr(
            "maximus.voice.whisper.model_present",
            lambda model, *, data_dir, shipped_dir=None: weights,
        )
    # `weights=None` leaves the real directory walk in place, for a test that built the cache
    # layout on disk and wants the product's own answer about it.


def test_auto_uses_the_engine_the_measurement_favours(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whisper when it is there, because 92% of content words beat 42% (scripts/asr-bench.py)."""
    _probe_machine(monkeypatch)
    machine = probe(asr_engine="auto", data_dir=Path("data"))
    assert machine.asr_engine == "whisper:base"
    assert machine.asr_candidates == ("system:MS-1036-80-DESK", "whisper:base")
    assert machine.asr_language is None, "detection left on has no single language to name"
    assert machine.problems == ()
    assert "voice.asr" in machine.capabilities()


def test_auto_falls_back_and_says_the_weights_are_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The extra installed and the weights not is a half-finished setup, and it is reported."""
    _probe_machine(monkeypatch, weights=False)
    machine = probe(asr_engine="auto", data_dir=Path("data"))
    assert machine.asr_engine == "system:MS-1036-80-DESK"
    assert machine.asr_candidates == ("system:MS-1036-80-DESK",)
    assert any("Whisper was not used" in p and "fetch-asr-model.py" in p for p in machine.problems)


def test_a_machine_without_the_extra_is_the_default_and_gets_no_problem_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Not installing an optional extra is not a fault, and must not read like one."""
    _probe_machine(monkeypatch, installed=False, weights=False)
    machine = probe(asr_engine="auto", data_dir=Path("data"))
    assert machine.asr_engine == "system:MS-1036-80-DESK"
    assert machine.problems == ()


def test_a_language_this_machine_cannot_hear_is_said_out_loud(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The portable bundle on a machine that is not this one: the configuration says fr, and the
    only desktop recogniser installed speaks en-US.

    That combination does not fail. It transcribes, confidently, into the wrong language —
    measured against the real host on 2026-10-19, an English sentence handed to this machine's
    fr-FR recogniser came back as *"On est en voie de la Grèce week-end générale le Guern"* at
    0.16 confidence. A report that stays silent about the mismatch sends the person looking for
    a microphone fault that is not there.
    """
    _probe_machine(
        monkeypatch,
        installed=False,
        weights=False,
        recogniser="MS-1041-80-DESK",
        answer_language="en-US",
        requested="fr",
        matched=False,
    )
    machine = probe(asr_engine="auto", language="fr", data_dir=Path("data"))
    assert machine.asr_engine == "system:MS-1041-80-DESK", "the default recogniser is still used"
    assert machine.asr_matched is False and machine.asr_requested_language == "fr"
    assert machine.asr_installed_cultures == {"MS-1041-80-DESK": "en-US"}
    line = next(p for p in machine.problems if "conversation language" in p)
    assert "en-US" in line and "-Whisper" in line, "the fix has to be in the sentence"


def test_a_language_the_machine_does_speak_costs_no_problem_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _probe_machine(monkeypatch, installed=False, weights=False, requested="fr")
    machine = probe(asr_engine="auto", language="fr", data_dir=Path("data"))
    assert machine.problems == ()
    assert machine.asr_matched and machine.asr_requested_language == "fr"


def test_the_complaint_is_about_the_engine_in_use(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whisper hears ~100 languages, so a Windows recogniser of another language stops being a
    problem the moment Whisper is the engine — the report describes what will answer."""
    _probe_machine(
        monkeypatch,
        recogniser="MS-1041-80-DESK",
        answer_language="en-US",
        requested="fr",
        matched=False,
    )
    machine = probe(asr_engine="auto", language="fr", data_dir=Path("data"))
    assert machine.asr_engine == "whisper:base"
    assert not any("conversation language" in p for p in machine.problems)


def test_asking_for_whisper_and_not_having_it_says_why(monkeypatch: pytest.MonkeyPatch) -> None:
    """`whisper` is a request, so falling back to the other engine would be ignoring it."""
    _probe_machine(monkeypatch, weights=False)
    machine = probe(asr_engine="whisper", whisper_model="base", data_dir=Path("data"))
    assert machine.asr_engine is None
    assert not machine.asr_ok and "voice.asr" not in machine.capabilities()
    assert any("Whisper was asked for" in p for p in machine.problems)


def test_an_unknown_size_is_reported_with_the_sizes_that_exist(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _probe_machine(monkeypatch)
    machine = probe(asr_engine="whisper", whisper_model="ultra", data_dir=Path("data"))
    assert machine.asr_engine is None
    assert any("ultra" in p and "large-v3" in p for p in machine.problems)


def test_no_data_directory_is_a_reason_and_not_a_crash(monkeypatch: pytest.MonkeyPatch) -> None:
    _probe_machine(monkeypatch)
    machine = probe(asr_engine="whisper", data_dir=None)
    assert machine.asr_engine is None
    assert any("data directory" in p for p in machine.problems)


def test_engine_none_switches_input_off_without_touching_the_microphone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _probe_machine(monkeypatch)
    machine = probe(asr_engine="none", data_dir=Path("data"))
    assert machine.asr_engine is None and not machine.asr_ok
    assert machine.capture_ok and machine.tts_ok
    assert any('"none"' in p for p in machine.problems)


def test_the_languages_the_ui_may_offer_are_the_ones_the_synth_reported(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The picker's list is a measurement, not a constant.

    A hard-coded list of language codes would offer languages this machine cannot pronounce,
    and would keep doing so on a machine with one voice installed. What the host reported for
    its own voices is the only thing this can be built from.
    """
    _probe_machine(monkeypatch, locales=LOCALES)
    machine = probe(asr_engine="none", data_dir=Path("data"))
    assert machine.voice_locales == LOCALES
    assert machine.spoken_languages() == ("fr", "en")
    assert machine.describe()["spoken_languages"] == ["fr", "en"]


def test_a_voice_is_chosen_by_the_locale_it_reports_and_not_by_its_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`voice_for` answers "which of these speaks French", and answers None when none does.

    Matching on the name would be the guessing this module exists to avoid: "Microsoft Hortense
    Desktop" contains no hint that survives contact with a voice pack, and a language nobody
    installed is a real case on a real machine.
    """
    _probe_machine(monkeypatch, locales=LOCALES)
    machine = probe(asr_engine="none", data_dir=Path("data"))
    assert machine.voice_for("fr") == "Microsoft Hortense Desktop"
    assert machine.voice_for("EN") == "Microsoft Zira Desktop", "a code is not case-sensitive"
    assert machine.voice_for("de") is None
    assert machine.voice_for("") is None


def test_a_host_that_reports_no_locales_offers_no_languages(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The old host answered names only, and the picker must go quiet rather than guess.

    This is the shape of a build running against a `tts-host.ps1` that predates the locales
    field, which is exactly what happens when a portable bundle's script is older than its
    Python. An empty list is a true answer; a list of codes from a file is not.
    """
    _probe_machine(monkeypatch)
    machine = probe(asr_engine="none", data_dir=Path("data"))
    assert machine.voice_locales == {}
    assert machine.spoken_languages() == ()
    assert machine.voice_for("fr") is None


def _cache_with(root: Path, model: str = "base") -> Path:
    """Build the Hugging Face cache layout for one size, the way the fetch script leaves it.

    ``root`` is the directory a caller would hand the loader — what `models_dir(data_dir)` or a
    bundle's shipped directory resolves to — so a test that means "the data directory has them"
    passes ``tmp_path / "data" / "models" / "whisper"`` and not ``tmp_path / "data"``.

    A directory the product's own presence check accepts, rather than a fixture shaped by hand:
    the layout is what `download_root` writes on this machine, symlinks and all, and the check
    follows them.
    """
    snapshot = root / f"{CACHE_PREFIX}{model}" / "snapshots" / "deadbeef"
    snapshot.mkdir(parents=True)
    (snapshot / "model.bin").write_bytes(b"\x00" * 32)
    (snapshot / "config.json").write_text('{"a": 1}', encoding="utf-8")
    return root


def test_weights_shipped_with_the_build_are_found_without_the_data_dir_having_them(
    tmp_path: Path,
) -> None:
    """A portable bundle carries its own weights, and the loader looks next to the executable.

    The data directory stays empty here on purpose: that is the state of a bundle on a machine
    that has never fetched anything, and it is the state the packaging step proves with
    `maximus-backend.exe voice --load-model`.
    """
    data, shipped = tmp_path / "data", tmp_path / "bundle" / "models" / "whisper"
    _cache_with(shipped)
    assert model_present("base", data_dir=data, shipped_dir=shipped)
    assert not model_present("base", data_dir=data), "and it is the bundle, not the machine"
    assert models_root("base", data_dir=data, shipped_dir=shipped) == shipped


def test_a_size_fetched_on_this_machine_wins_over_the_one_that_shipped(tmp_path: Path) -> None:
    """Both directories have it, and the writable one answers.

    The order is a decision rather than an accident: the data directory is the one the person
    controls, so a size they fetched and named should beat whatever a bundle happened to carry.
    """
    data = tmp_path / "data"
    _cache_with(data / "models" / "whisper")
    shipped = _cache_with(tmp_path / "bundle")
    assert models_root("base", data_dir=data, shipped_dir=shipped) == data / "models" / "whisper"


def test_a_missing_size_names_every_directory_it_looked_in(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """"No weights" has to say where it looked, once there is more than one place.

    A portable build that ships `base` and is asked for `small` is one edit away from working,
    and a message naming only the data directory sends the person to fetch into a directory the
    bundle was already reading from.
    """
    shipped = tmp_path / "bundle"
    _probe_machine(monkeypatch, weights=False, shipped=shipped)
    machine = probe(asr_engine="whisper", whisper_model="small", data_dir=tmp_path / "data")
    assert machine.asr_engine is None
    lines = " ".join(machine.problems)
    assert str(tmp_path / "data" / "models" / "whisper") in lines
    assert str(shipped) in lines


def test_the_shipped_directory_is_only_ever_a_directory_that_exists(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The environment form, and the refusal to invent a path.

    ``MAXIMUS_MODEL_DIR`` exists so a bundle unpacked anywhere can be told where its weights are;
    pointing it at something that is not a directory answers ``None`` rather than "a directory
    that does not exist", because every caller treats a path here as a promise that it can be
    walked.
    """
    monkeypatch.delenv(MODEL_ENV, raising=False)
    assert shipped_models_dir() is None, "a venv run is not a bundle"

    monkeypatch.setenv(MODEL_ENV, str(tmp_path / "nope"))
    assert shipped_models_dir() is None

    real = tmp_path / "models" / "whisper"
    real.mkdir(parents=True)
    monkeypatch.setenv(MODEL_ENV, str(real))
    assert shipped_models_dir() == real


def test_a_bundle_that_ships_weights_uses_them(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The probe's answer for a portable build: the weights are there, so the engine is chosen.

    Nothing is patched except the shell probes and the shipped-directory discovery — the presence
    check is the real one, walking a cache layout built above, because the thing under test is
    exactly that lookup.
    """
    shipped = _cache_with(tmp_path / "bundle" / "models" / "whisper")
    _probe_machine(monkeypatch, weights=None, shipped=shipped)
    machine = probe(asr_engine="auto", data_dir=tmp_path / "data")
    assert machine.asr_engine == "whisper:base"
    assert machine.asr_candidates == ("system:MS-1036-80-DESK", "whisper:base")
    assert machine.whisper_shipped_dir == shipped
    assert machine.describe()["whisper_shipped_dir"] == str(shipped)
    assert not machine.problems


# ------------------------------------------------------------------ every size, and this machine


def test_the_sizes_the_panel_is_offered_are_the_sizes_the_loader_accepts() -> None:
    """The list exists twice, so something has to compare the two copies.

    ``config.WhisperModelSize`` is what the settings layer builds a picker from and what refuses a
    patch naming anything else; ``KNOWN_MODELS`` is what the loader, the fetch script, the
    benchmark and the availability report work from. ``config.py`` cannot import from this package
    (``voice/__init__.py`` reaches back into ``config`` through ``pipeline``, so the import would
    be a cycle), which leaves one list in each of two files. This test is the only thing keeping
    them equal, and it checks the order too because the panel renders the list it is handed,
    smallest first, and a picker that jumped from ``base`` to ``large-v3`` would be a lie about
    size.
    """
    declared = get_args(VoiceConfig.model_fields["whisper_model"].annotation)
    assert declared == tuple(KNOWN_MODELS)
    assert DEFAULT_MODEL in KNOWN_MODELS, "the default has to be a size the loader knows"


def test_the_inventory_answers_for_every_size_not_only_the_configured_one(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The picker's notes, from one walk per size and no import.

    ``installed`` is patched because whether the optional extra happens to be in the venv running
    the test is not the thing under test; what is under test is that all five sizes come back, in
    order, each with the weight a person deciding about a download is deciding about.
    """
    monkeypatch.setattr("maximus.voice.whisper.package_present", lambda: True)
    data = tmp_path / "data"
    _cache_with(models_dir(data), "tiny")

    entries = inventory(data_dir=data)
    assert [entry.name for entry in entries] == list(KNOWN_MODELS)
    by_name = {entry.name: entry for entry in entries}

    assert by_name["tiny"].usable and by_name["tiny"].note == "on this machine"
    medium = by_name["medium"]
    assert not medium.weights and not medium.usable
    assert medium.size == KNOWN_MODELS["medium"] == "~1.5 GB"
    assert medium.note == "not downloaded (~1.5 GB)"


def test_weights_without_a_library_are_not_reported_as_a_missing_download(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Two faults that look identical from the microphone's side and are not the same fix.

    A bundle packaged without ``-Whisper`` can have every weight on disk and no way to read them.
    Calling that "not downloaded" sends the person to fetch 1.5 GB that would then sit there unused,
    which is the ADR-055 complaint in a new costume.
    """
    monkeypatch.setattr("maximus.voice.whisper.package_present", lambda: False)
    data = tmp_path / "data"
    _cache_with(models_dir(data), "base")

    by_name = {entry.name: entry for entry in inventory(data_dir=data)}
    assert by_name["base"].weights and not by_name["base"].usable
    assert by_name["base"].note == "the weights are here; this build has no Whisper in it"
    assert by_name["medium"].note == "not in this build, and no weights on disk"


def test_the_hint_is_a_command_here_and_a_directory_in_a_bundle(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The developer has ``uv``, a repo and a script; the portable tester has none of the three.

    Neither may be told to attempt the other's fix, and neither may be told to let the product
    download anything by itself. The frozen sentence names both directories the weights can be
    copied into, in the order :func:`models_roots` searches them — the writable one first, because
    those weights survive replacing the bundle.
    """
    data = tmp_path / "data"
    shipped = tmp_path / "bundle" / "models" / "whisper"

    dev = fetch_hint("medium", data_dir=data, shipped_dir=shipped)
    assert "scripts/fetch-asr-model.py medium" in dev and "~1.5 GB" in dev

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    bundle = fetch_hint("medium", data_dir=data, shipped_dir=shipped)
    assert f"{CACHE_PREFIX}medium" in bundle and "snapshots" in bundle
    assert str(models_dir(data)) in bundle and str(shipped) in bundle
    assert "uv run" not in bundle, "there is no uv, no repo and no script inside a bundle"
    assert bundle.index(str(models_dir(data))) < bundle.index(str(shipped))


def test_size_status_keeps_the_three_reasons_apart(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An unknown name, no data directory and a file nobody fetched are three different sentences.

    Collapsed into "unavailable" they send someone hunting for a microphone fault that is not there.

    ``installed`` is patched True because whether the optional extra happens to sit in the venv
    running pytest decides which of these sentences comes back, and the split — not the venv — is
    what is under test. The two other tests below cover the not-installed half on both machines.
    """
    monkeypatch.setattr("maximus.voice.whisper.package_present", lambda: True)
    data = tmp_path / "data"

    ok, why = size_status("base", None)
    assert not ok and "data directory" in why

    ok, why = size_status("ultra", data)
    assert not ok and "ultra" in why and "large-v3" in why, "the fix is to pick one of these"

    ok, why = size_status("base", data)
    assert not ok and "no weights for 'base'" in why and "fetch-asr-model.py base" in why

    fetched = tmp_path / "fetched"
    _cache_with(models_dir(fetched), "base")
    ok, why = size_status("base", fetched)
    assert ok and why == "", "the same question about a directory that does hold them"


def test_a_bundle_built_without_the_recogniser_names_the_build_not_a_command(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """No command typed on the tester's machine can install a package into a frozen executable.

    Measured on the portable bundle of 2026-10-19: it was staged without ``-Whisper``, so every
    Whisper question it could answer was "not installed" — and the sentence that told the tester to
    run ``uv sync`` was a sentence about a machine they did not have.
    """
    monkeypatch.setattr("maximus.voice.whisper.package_present", lambda: False)
    monkeypatch.setattr(sys, "frozen", True, raising=False)

    ok, why = size_status("base", tmp_path / "data")
    assert not ok and "package.ps1 -Whisper" in why and "uv sync" not in why


def test_the_probe_reports_every_size_alongside_the_engine_it_chose(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The CLI report and the settings row read the same map, so they cannot disagree.

    A report naming only the size in use cannot answer "could I use the bigger one", which is the
    question the panel is about to ask — and the panel is not allowed to keep its own list to
    compare against.
    """
    data = tmp_path / "data"
    _cache_with(models_dir(data), "tiny")
    _probe_machine(monkeypatch, weights=None)

    machine = probe(asr_engine="auto", whisper_model="tiny", data_dir=data)
    sizes = machine.describe()["whisper_sizes"]
    assert list(sizes) == list(KNOWN_MODELS)
    assert sizes["tiny"] == "on this machine"
    assert "1.5 GB" in sizes["medium"]
    assert machine.asr_engine == "whisper:tiny" and machine.problems == ()


def test_the_self_test_reports_an_engine_that_ran_even_though_silence_says_nothing(
    tmp_path: Path,
) -> None:
    """The packaging check, and what its answer means.

    Silence is the only audio available without a microphone, and the expected answer to it is
    "nothing said". So ``ok`` here means the import worked, the weights resolved and the
    inference ran — which is precisely what a bundle cannot prove by looking at its own files.
    """
    silent = FakeModel(segments=[])
    report = self_test(WhisperOptions(model="base"), data_dir=tmp_path, model=silent)
    assert report["ok"] is True
    assert report["code"] == "no_match"
    assert report["latency_ms"] is not None
    assert "load_ms" not in report, "a model handed in was not loaded by this call"


def test_the_self_test_names_the_reason_when_the_engine_cannot_load(tmp_path: Path) -> None:
    """A bundle missing a binary says so instead of reporting a working microphone."""
    report = self_test(WhisperOptions(model="base"), data_dir=tmp_path / "definitely-not-here")
    assert report["ok"] is False
    assert report["code"] in {"not_installed", "import_failed", "model_absent"}
    assert report["detail"]


def test_the_self_test_fails_when_the_engine_runs_and_breaks(tmp_path: Path) -> None:
    report = self_test(
        WhisperOptions(model="base"),
        data_dir=tmp_path,
        model=FakeModel(error=RuntimeError("no provider")),
    )
    assert report["ok"] is False and report["code"] == "recognise_failed"


# --------------------------------------------------------------- what the voice reads aloud

#: An answer of the shape this app actually produces: a French sentence, a fenced command, and
#: markup the transcript (ADR-039) renders and a synthesiser would pronounce.
ANSWER = (
    "Voici le **résultat** de la commande :\n\n"
    "```powershell\nGet-ChildItem C:\\ MSI | Format-Table Name, Length\n```\n\n"
    "Deux fichiers sont présents, dont `setup.msi`."
)


def test_a_code_block_is_never_read_aloud():
    """The request this exists for: the answer on screen and the words spoken are not the same."""
    spoken = speech_text(ANSWER)
    assert spoken == (
        "Voici le résultat de la commande :\n\n"
        "Deux fichiers sont présents, dont setup.msi."
    )
    assert "Get-ChildItem" not in spoken, "the command stays on screen, where code belongs"
    assert "Format-Table" not in spoken
    assert "**" not in spoken and "`" not in spoken


def test_an_unclosed_fence_still_goes_silent():
    """A model that stops mid-block must not have the rest of its program dictated."""
    assert speech_text("Voici :\n```powershell\nGet-ChildItem -Recurse\nplus de code") == "Voici :"


def test_the_markers_around_words_are_dropped_and_the_words_are_not():
    marked = (
        "## Résultat\n"
        "- **échoué**\n"
        "* existe déjà\n"
        "1. premier\n"
        "> cité\n"
        "---\n"
        "~~barré~~ et __souligné__ et ***les trois***"
    )
    # The horizontal rule becomes the paragraph break it was marking.
    assert speech_text(marked) == (
        "Résultat\néchoué\nexiste déjà\npremier\ncité\n\nbarré et souligné et les trois"
    )


def test_an_inline_code_span_is_spoken_because_the_sentence_is_about_it():
    """The deliberate exception: dropping this one leaves "run now"."""
    assert speech_text("Lancez `Get-Date` tout de suite.") == "Lancez Get-Date tout de suite."


def test_a_link_is_spoken_as_its_text_and_not_as_its_address():
    spoken = speech_text("Voir [la documentation](https://learn.microsoft.com/powershell).")
    assert spoken == "Voir la documentation."


def test_a_bare_address_is_not_read_out_either():
    """A URL in the middle of a sentence, with no brackets to take the text from.

    The comma goes with it: the address runs to the end of its token, and "sur , sinon" is not
    more listenable than "sur sinon".
    """
    assert speech_text("Détails sur https://example.com/docs, sinon demandez.") == (
        "Détails sur sinon demandez."
    )


def test_a_table_becomes_a_phrase_and_its_separator_row_disappears():
    table = "| Fichier | Taille |\n|---|---:|\n| a.txt | 12 Ko |\n| b.txt | 3 Ko |"
    assert speech_text(table) == "Fichier, Taille\na.txt, 12 Ko\nb.txt, 3 Ko"


def test_an_identifier_keeps_its_underscores():
    """Single underscores are how names are spelled; only paired emphasis is markup."""
    assert speech_text("Réglez `max_output_chars` et `vad_hangover_ms`.") == (
        "Réglez max_output_chars et vad_hangover_ms."
    )


def test_an_answer_that_is_only_code_says_nothing():
    """Silence, and a log line explaining it, rather than reading a backtick at the person."""
    assert speech_text("```powershell\nGet-ChildItem\n```") == ""
    assert speech_text("   \n\n  ") == ""


def test_prose_survives_untouched():
    plain = "Le répertoire MSI contient deux installateurs."
    assert speech_text(plain) == plain
