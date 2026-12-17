"""The cue an asked card plays, and the four branches that must stay silent (ADR-153, sounded
by ADR-175).

Three things are pinned here, and the third is the reason the first two exist:

* **The asset is the one this tree carries.** The cue is a committed WAV — the person's own
  recording, converted once and added at their request (ADR-175) — so "it exists" is not
  enough: it has to parse at its *exactly committed shape* and be audible. The scar aimed at
  is the 2026-11-06 one (a cue that parsed perfectly and quacked not at all, then a temp WAV
  of exact zeros before that), and a committed binary answers to anyone with an ffmpeg on
  their PATH, so its identity — size, header fields, real signal in a real audible region —
  gets pinned. Swapping the sound is the person's decision and these numbers move with it;
  any other swap of the bytes is a loud failure.
* **The player keeps its promises.** ``quack`` means one winmm call against the shipped asset
  path (async memory is a combination winmm refuses outright — the live tier caught that on
  2026-11-06, and a fake that accepts any flags could not have), ``off`` means no call at
  all, a custom file means that path, and every failure — missing file, a missing asset, a
  winmm that refuses, a platform without ``winsound`` — arrives as a returned reason, never
  as a raise.
* **Silence is branch-exact.** The cue fires only where a card is genuinely asked. A
  pre-approved call, a policy refusal, and a call that could not even ask all stay mute, so
  the sound keeps exactly one meaning at the speakers: *a card wants your hand*.
"""

from __future__ import annotations

import asyncio
import logging
import math
import types
import wave
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from maximus.agent.tools import ToolRunner
from maximus.config import PermissionsConfig
from maximus.llm.types import ToolCall
from maximus.mcp.client import McpHub, ToolResult
from maximus.mcp.registry import ToolRegistry
from maximus.permissions import sounds
from maximus.permissions.approvals import MAX_PENDING, ApprovalLedger
from maximus.permissions.policy import Policy
from maximus.permissions.sounds import CUE_PATH, ApprovalSound
from maximus.settings import LIVE_FIELDS, options_for

SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {"accept": {"type": "boolean"}},
    "required": ["accept"],
    "additionalProperties": False,
}

DIALOGUE = {"name": "browser_handle_dialog", "description": "d", "inputSchema": SCHEMA}
EVALUATE = {
    "name": "browser_evaluate",
    "description": "e",
    "inputSchema": {
        "type": "object",
        "properties": {"function": {"type": "string"}},
        "required": ["function"],
        "additionalProperties": False,
    },
}


# ---------------------------------------------------------------------- the asset
#
# The committed binary's identity, measured 2026-11-11 off the file itself: 101,454 bytes,
# mono s16le at 44,100 Hz, 50,688 frames; peak 28,527, whole-file RMS 3,034, RMS of the first
# 300 ms 5,891; the audible signal (|sample| > 8) runs from frame ~350 to frame 15,230 — the
# quack is ~0.37 s, and the rest of the container is the source file's own silent padding.
# (ffprobe called the mp3 source 1.1755 s; the WAV header says 1.1494 s and the header is
# what winmm reads.) These numbers move only when the person swaps the sound — which is the
# point: any other re-encode, truncation or silence-into-the-name is a loud failure.


def _frames() -> tuple[list[int], int]:
    with wave.open(str(CUE_PATH)) as wav:
        n = wav.getnframes()
        raw = wav.readframes(n)
    return [int.from_bytes(raw[i : i + 2], "little", signed=True) for i in range(0, len(raw), 2)], n


def test_the_shipped_cue_parses_at_exactly_its_committed_shape() -> None:
    assert CUE_PATH.is_file(), CUE_PATH
    assert CUE_PATH.stat().st_size == 101_454
    with wave.open(str(CUE_PATH)) as wav:
        params = wav.getparams()
    assert params.nchannels == 1
    assert params.sampwidth == 2
    assert params.framerate == 44_100
    assert params.nframes == 50_688


def test_the_cue_is_audible_and_never_past_full_scale() -> None:
    vals, _n = _frames()
    peak = max(abs(v) for v in vals)
    rms = math.sqrt(sum(v * v for v in vals) / len(vals))
    # The floors sit well under the measured peak 28,527 / RMS 3,034 and above silence,
    # scaled-down silence, or corrupt bytes — the old zero-quantization scar aimed at a file
    # nobody synthesizes anymore but anyone with a converter can replace.
    assert 10_000 < peak <= 32_767
    assert rms > 1_000
    assert min(vals) >= -32_768


def test_the_quack_actually_happens_inside_its_container() -> None:
    # A container of near-silence parses perfectly, reports its honest header, and quacks not
    # at all — the 153-era scar in a new costume. The audible region gets pinned: real signal
    # must reach past a quarter of a second in (measured: to 0.345 s).
    vals, _n = _frames()
    audible = [v for v in vals if abs(v) > 8]
    assert audible, "a file of exact zeros would pass every header check and stay mute"
    assert max(i for i, v in enumerate(vals) if abs(v) > 8) >= int(0.25 * 44_100)


# ------------------------------------------------------------------- the player
#
# A stand-in for the winsound module, carrying winmm's own flag values and recording the calls
# the real one would receive. ``play`` must keep its no-raise promise against every failure
# shape — which is exactly what a fake can supply without shouting at the machine every suite.

SND_ASYNC, SND_MEMORY, SND_FILENAME = 0x0001, 0x0004, 0x00020000


class Recorder:
    def __init__(self, *, raises: Exception | None = None) -> None:
        self.calls: list[tuple[str | bytes, int]] = []
        self.raises = raises

    def PlaySound(self, data: str | bytes, flags: int) -> None:
        self.calls.append((data, flags))
        if self.raises is not None:
            raise self.raises


def fake_winsound(recorder: Recorder) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        SND_ASYNC=SND_ASYNC,
        SND_MEMORY=SND_MEMORY,
        SND_FILENAME=SND_FILENAME,
        PlaySound=recorder.PlaySound,
    )


def test_quack_mode_hands_winmm_the_shipped_asset_as_a_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = Recorder()
    monkeypatch.setattr(sounds, "_winsound", fake_winsound(recorder))
    cue = ApprovalSound()
    assert cue.play() == ""
    assert len(recorder.calls) == 1
    target, flags = recorder.calls[0]
    # A path, not a buffer: SND_MEMORY | SND_ASYNC is the combination winmm answers
    # "Cannot play asynchronously from memory" to — this suite's fake never refused it, and the
    # real card on 2026-11-06 did. Since ADR-175 that path is the shipped asset itself: the
    # temp-file detour existed only because synthesized bytes are not a path.
    assert flags == SND_FILENAME | SND_ASYNC
    assert isinstance(target, str)
    assert target == str(CUE_PATH)


def test_off_never_touches_winmm_and_is_silence_without_a_reason(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    recorder = Recorder()
    monkeypatch.setattr(sounds, "_winsound", fake_winsound(recorder))
    cue = ApprovalSound(mode="off")
    assert cue.play() == ""
    assert recorder.calls == []


def test_a_configured_file_replaces_the_duck_and_travels_as_a_path(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    wav = tmp_path / "mine.wav"
    wav.write_bytes(b"RIFF" + b"\0" * 40)
    recorder = Recorder()
    monkeypatch.setattr(sounds, "_winsound", fake_winsound(recorder))
    cue = ApprovalSound(mode="quack", path=str(wav))
    assert cue.play() == ""
    assert recorder.calls == [(str(wav), SND_FILENAME | SND_ASYNC)]


def test_a_missing_file_is_a_reason_naming_the_path_not_an_exception(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    recorder = Recorder()
    monkeypatch.setattr(sounds, "_winsound", fake_winsound(recorder))
    cue = ApprovalSound(mode="quack", path=str(tmp_path / "gone.wav"))
    reason = cue.play()
    assert "gone.wav" in reason
    assert recorder.calls == [], "a path that is not there is never handed to winmm"


def test_a_winmm_that_refuses_arrives_as_a_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    recorder = Recorder(raises=RuntimeError("winmm said no"))
    monkeypatch.setattr(sounds, "_winsound", fake_winsound(recorder))
    reason = ApprovalSound().play()
    assert "winmm said no" in reason


def test_a_platform_without_winsound_says_so_once_and_raises_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sounds, "_winsound", None)
    assert "winsound" in ApprovalSound().play()


def test_configure_moves_both_halves_at_once() -> None:
    cue = ApprovalSound()
    cue.configure(mode="off", path="")
    assert cue.mode == "off"
    cue.configure(mode="quack", path="C:\\x\\y.wav")
    assert cue.mode == "quack" and cue.path == "C:\\x\\y.wav"
    assert cue.describe() == "file C:\\x\\y.wav"


# ---------------------------------------------------------------- the gate's branches


class FakeHub(McpHub):
    def __init__(self) -> None:
        super().__init__([])

    async def call(self, server: str, remote_name: str, arguments: dict[str, Any]) -> ToolResult:
        return ToolResult(text="ok", is_error=False)


class CueRecorder(ApprovalSound):
    """An ``ApprovalSound`` that counts asks and snapshots the frames already published.

    A real subclass rather than a duck-typed lookalike: what the gate is tested on is the
    *call*, and subclassing keeps mypy on side of that fact instead of alongside it.
    """

    def __init__(self) -> None:
        super().__init__(mode="quack", path="")
        self.plays = 0
        self.kinds_at_play: list[str] = []

    def play(self) -> str:
        self.plays += 1
        return ""

    def describe(self) -> str:
        return "recorder"

    def configure(self, *, mode: str, path: str) -> None:
        pass


class SnapshotCue(CueRecorder):
    """Records which event kinds had already been published at the moment of each play."""

    def __init__(self, events: list[tuple[str, Any]]) -> None:
        super().__init__()
        self._events = events

    def play(self) -> str:
        self.kinds_at_play = [kind for kind, _payload in self._events]
        return super().play()


def build(
    policy: Policy | None = None,
    *,
    sound: Any = None,
    register: tuple[str, ...] = (),
) -> tuple[ToolRunner, ApprovalLedger, list[tuple[str, Any]]]:
    registry = ToolRegistry(register=register)
    registry.replace_server("playwright", [DIALOGUE, EVALUATE])
    ledger = ApprovalLedger()
    events: list[tuple[str, Any]] = []
    runner = ToolRunner(
        registry,
        FakeHub(),
        policy or Policy(),
        ledger,
        approval_timeout_s=5.0,
        approval_sound=sound,
    )
    return runner, ledger, events


def dialogue_call() -> ToolCall:
    return ToolCall(
        id="call-1", name="playwright_browser_handle_dialog", arguments={"accept": True}
    )


def publish_into(events: list[tuple[str, Any]]) -> Any:
    def publish(event_type: str, payload: Any) -> None:
        events.append((event_type, payload))

    return publish


async def ask_and_allow(runner: ToolRunner, ledger: ApprovalLedger, publish: Any) -> Any:
    """One destructive call, answered *allow* from a parallel task, as the window would."""

    async def answer() -> None:
        await asyncio.sleep(0.02)
        assert ledger.decide("ap1", "allow") is True

    task = asyncio.create_task(answer())
    outcome = await runner.run(dialogue_call(), approval_id="ap1", publish=publish)
    await task
    return outcome


async def test_an_asked_card_plays_exactly_once_after_the_card_frame(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # The real player against a fake winmm, so this also pins the INFO line the gate promises:
    # one log entry naming what played, which is what the live probe greps for.
    recorder = Recorder()
    monkeypatch.setattr(sounds, "_winsound", fake_winsound(recorder))
    runner, ledger, events = build(sound=ApprovalSound())
    with caplog.at_level(logging.INFO, logger="maximus.tools"):
        outcome = await ask_and_allow(runner, ledger, publish_into(events))
    assert outcome.ok is True and outcome.approval == "allowed"
    assert len(recorder.calls) == 1
    target, flags = recorder.calls[0]
    assert flags == SND_FILENAME | SND_ASYNC
    # The target is the shipped asset itself — no temp file, and no reading that file inside
    # this async test either: re-reading it here would be exactly the blocking call ASYNC240
    # exists to refuse, so the path equality is the whole proof, and the asset's bytes have
    # their own sync tests above.
    assert target == str(sounds.CUE_PATH)
    assert "quack played" in caplog.text
    assert [kind for kind, _payload in events] == [
        "tool.started",
        "approval.requested",
        "approval.decided",
        "tool.finished",
    ]


async def test_the_play_lands_after_the_frame_that_draws_the_card() -> None:
    # Order, not just count: a cue that fired *before* ``approval.requested`` would be sounding
    # a promise the window had not yet made. The snapshot is taken inside ``play`` itself.
    runner: ToolRunner
    events: list[tuple[str, Any]] = []
    cue = SnapshotCue(events)
    registry = ToolRegistry()
    registry.replace_server("playwright", [DIALOGUE])
    ledger = ApprovalLedger()
    runner = ToolRunner(
        registry, FakeHub(), Policy(), ledger, approval_timeout_s=5.0, approval_sound=cue
    )
    outcome = await ask_and_allow(runner, ledger, publish_into(events))
    assert outcome.ok is True
    assert cue.plays == 1
    assert "approval.requested" in cue.kinds_at_play, "the cue never fires ahead of the card"


async def test_a_preapproved_call_makes_no_sound() -> None:
    cue = CueRecorder()
    runner, _ledger, events = build(Policy(allow=("playwright_browser_handle_dialog",)), sound=cue)
    outcome = await runner.run(dialogue_call(), approval_id="ap1", publish=publish_into(events))
    assert outcome.ok is True
    assert cue.plays == 0
    assert [kind for kind, _ in events] == ["tool.started", "tool.finished"]


async def test_a_policy_refusal_with_no_card_makes_no_sound() -> None:
    cue = CueRecorder()
    runner, _ledger, events = build(sound=cue, register=("browser_evaluate",))
    # Valid arguments on purpose: validation runs before the policy, and a rejection at the
    # schema stage would test the schema's silence, not the policy's.
    outcome = await runner.run(
        ToolCall(id="c", name="playwright_browser_evaluate", arguments={"function": "() => 1"}),
        approval_id="ap1",
        publish=publish_into(events),
    )
    assert outcome.error == "refused_by_policy"
    assert cue.plays == 0


async def test_a_call_that_could_not_even_ask_makes_no_sound() -> None:
    cue = CueRecorder()
    runner, ledger, events = build(sound=cue)
    for i in range(MAX_PENDING):
        ledger.open(
            approval_id=f"fill{i}",
            tool="playwright_browser_handle_dialog",
            server="playwright",
            effect="destructive",
            args_summary="x",
            reason="filler",
            timeout_s=60.0,
        )
    outcome = await runner.run(dialogue_call(), approval_id="ap1", publish=publish_into(events))
    assert outcome.error == "approval_unavailable"
    assert cue.plays == 0


async def test_turning_the_cue_off_lands_on_the_next_ask_without_a_restart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The real player against a fake winmm: a counting stand-in for the cue itself could not
    # fail this test, because it would keep counting regardless of what ``off`` was configured
    # to mean. What is asserted is the number of winmm calls the *machine* would receive.
    recorder = Recorder()
    monkeypatch.setattr(sounds, "_winsound", fake_winsound(recorder))
    runner, ledger, _events = build(sound=ApprovalSound())
    await ask_and_allow(runner, ledger, lambda *_: None)
    assert len(recorder.calls) == 1
    runner.apply_limits(
        approval_timeout_s=5.0,
        max_result_chars=12_000,
        max_rounds=20,
        repeat_limit=3,
        approval_sound="off",
        approval_sound_file="",
    )
    await ask_and_allow(runner, ledger, lambda *_: None)
    assert len(recorder.calls) == 1, "off meant off, and it landed without a restart"
    runner.apply_limits(
        approval_timeout_s=5.0,
        max_result_chars=12_000,
        max_rounds=20,
        repeat_limit=3,
        approval_sound="quack",
        approval_sound_file="",
    )
    await ask_and_allow(runner, ledger, lambda *_: None)
    assert len(recorder.calls) == 2, "and back on lands just as live"


# ------------------------------------------------------------- config and settings rows


def test_the_default_is_the_duck() -> None:
    config = PermissionsConfig()
    assert config.approval_sound == "quack"
    assert config.approval_sound_file == ""


def test_off_is_a_spelled_choice_not_a_typo_hole() -> None:
    assert PermissionsConfig(approval_sound="off").approval_sound == "off"
    with pytest.raises(ValidationError, match="approval_sound"):
        # The type checker refusing this value at compile time is the same refusal pydantic
        # makes at load time; the test exists for the runtime sentence, so one line overrules
        # the checker on purpose.
        PermissionsConfig(approval_sound="quackish")  # type: ignore[arg-type]


def test_a_custom_cue_must_name_a_wav() -> None:
    kept = PermissionsConfig(approval_sound_file="C:\\Windows\\Media\\ding.wav")
    assert kept.approval_sound_file.endswith(".wav")
    with pytest.raises(ValidationError, match=r"\.wav"):
        PermissionsConfig(approval_sound_file="C:\\Windows\\Media\\ding.mp3")


# ADR-194: the security journal's two dials, in the same [permissions] block as the ones above.


def test_the_journal_window_is_a_read_and_the_purge_is_opt_in() -> None:
    config = PermissionsConfig()
    assert config.journal_days == 30, "the 30-day sliding window is the ask, as a read bound"
    assert config.journal_purge_days == 0, "nothing scheduled deletes anything unless opted in"


def test_purging_inside_the_window_you_show_is_refused() -> None:
    """A purge horizon that sits INSIDE the shown window would make the panel print calls whose
    granting act has already been deleted — the store's first scheduled delete does not get to
    shoot holes in the view it feeds. Equal or wider is the person's own business."""
    with pytest.raises(ValidationError, match="journal_purge_days"):
        PermissionsConfig(journal_days=30, journal_purge_days=15)
    assert PermissionsConfig(journal_days=30, journal_purge_days=30).journal_purge_days == 30
    assert PermissionsConfig(journal_days=30, journal_purge_days=0).journal_purge_days == 0


def test_the_two_keys_are_live_rows_with_the_choice_spelled() -> None:
    assert "permissions.approval_sound" in LIVE_FIELDS
    assert "permissions.approval_sound_file" in LIVE_FIELDS
    assert options_for("permissions.approval_sound") == ("off", "quack")
