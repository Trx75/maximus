"""Piper: the voice directory, what a machine reports about it, and the engine itself.

Three things make this file worth having, and each shapes how it is written.

**The library is a seam, not a requirement.** ``tts_piper`` imports ``piper`` lazily, inside the
two functions that need it, so a stand-in module in ``sys.modules`` drives the whole sentence loop
— the codes, the load-once rule, the interruption, the WAV lifetime — without 63 MB of weights or
an ONNX runtime. That is the same reason the engine works at all on a machine that has no extra
installed, and it is why almost all of these tests run in the default dependency set. One test at
the end drops the stand-in and loads a real pinned voice, because a hash that verifies is not the
same claim as a voice that speaks.

**Nothing here puts sound on this machine's speakers** except the two tests that run the player
this build ships, and those play 50 ms of digital silence. The engine's own tests point
``host_path`` at a PowerShell script that logs the sentences it was handed instead of playing
them — which also gives them something the real player cannot: a record of *when* each sentence
reached the player relative to when each was synthesised.

**The numbers are measured, not chosen.** 22 050 Hz, 16-bit, mono, and the duration curve behind
``length_scale`` are all this machine's answers, recorded at the top of ``voice/tts_piper.py``.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import threading
import time
import types
import wave
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, ClassVar, cast

import pytest

from maximus.config import VoiceConfig, default_data_dir
from maximus.voice import availability as availability_module
from maximus.voice.availability import VoiceAvailability, probe
from maximus.voice.hostproc import SHELL_ARGS, find_shell, host_path
from maximus.voice.pipeline import _build_tts
from maximus.voice.tts_http import speed_for
from maximus.voice.tts_piper import (
    DEFAULT_VOICES,
    KNOWN_VOICES,
    MODEL_SUBPATH,
    PACKAGE,
    PLAYER,
    VOICE_ENV,
    PiperTts,
    _load_voice,
    _write_temp_wav,
    config_path,
    discover,
    fetch_hint,
    inventory,
    length_scale_for,
    locale_of,
    models_dir,
    models_roots,
    package_present,
    shipped_models_dir,
    voice_path,
    voice_present,
    voice_status,
)
from tests.conftest import wait_for

# ------------------------------------------------------------------------ the voice directory


def a_voice(root: Path, name: str, *, locale: str = "fr_FR") -> Path:
    """One voice, on disk, as Piper's own loader expects to find it.

    The config is written with ``language.code`` in Piper's underscored spelling (``fr_FR``),
    because that is what the real model cards say — the hyphenated ``fr-FR`` this product matches
    on is a translation this codebase makes, and a fixture that wrote the translated form would
    never catch the translation going missing.
    """
    root.mkdir(parents=True, exist_ok=True)
    onnx = voice_path(root, name)
    onnx.write_bytes(b"\x00" * 16)
    config_path(onnx).write_text(
        json.dumps({"audio": {"sample_rate": 22050}, "language": {"code": locale}}),
        encoding="utf-8",
    )
    return onnx


def test_the_sidecar_is_the_weights_name_with_json_appended() -> None:
    """``<name>.onnx.json``, not ``<name>.json``.

    ``Path.with_suffix(".json")`` is the obvious way to write this and it is wrong: the suffix of
    ``fr_FR-siwis-medium.onnx`` is ``.onnx``, so ``with_suffix`` replaces it and looks for a file
    Piper's loader never reads. The assertion is against the wrong spelling on purpose — a test
    that only restated the implementation would pass either way.
    """
    onnx = Path("models/piper/fr_FR-siwis-medium.onnx")
    assert config_path(onnx).name == "fr_FR-siwis-medium.onnx.json"
    assert config_path(onnx) != onnx.with_suffix(".json")


def test_the_locale_is_read_from_the_config_and_hyphenated(tmp_path: Path) -> None:
    """The language picker is built from the model card, and the card says ``fr_FR``.

    Four shapes, because each is a different way a voice could be offered and then fail: a code
    with no config at all, a config with no ``language``, a blank code, and the real thing.
    """
    onnx = a_voice(tmp_path, "fr_FR-siwis-medium")
    assert locale_of(onnx) == "fr-FR"

    (tmp_path / "bare.onnx").write_bytes(b"\x00" * 16)
    assert locale_of(tmp_path / "bare.onnx") is None, "weights with no config are not a voice"

    a_voice(tmp_path, "no_language")
    config_path(tmp_path / "no_language.onnx").write_text('{"audio": {}}', encoding="utf-8")
    assert locale_of(tmp_path / "no_language.onnx") is None

    a_voice(tmp_path, "blank")
    config_path(tmp_path / "blank.onnx").write_text(
        '{"language": {"code": "  "}}', encoding="utf-8"
    )
    assert locale_of(tmp_path / "blank.onnx") is None


def test_a_directory_lists_the_voices_it_can_actually_speak(tmp_path: Path) -> None:
    """A voice with weights and no config is skipped, not listed.

    Piper's loader opens the config unconditionally, so listing that half-voice would put a broken
    control in the settings panel and a guaranteed failure in the next sentence.
    """
    a_voice(tmp_path, "en_US-lessac-medium", locale="en_US")
    a_voice(tmp_path, "fr_FR-siwis-medium")
    (tmp_path / "half_a_voice.onnx").write_bytes(b"\x00" * 16)

    assert discover(tmp_path) == (
        ("en_US-lessac-medium", "en-US"),
        ("fr_FR-siwis-medium", "fr-FR"),
    ), "in name order, and without the half-voice"


def test_the_directory_a_person_controls_is_searched_first(tmp_path: Path) -> None:
    """Both roots, in the order they are trusted.

    The data directory is the one the fetch script writes into and the one the settings row names;
    a bundle's own copy is a fallback. If that order flipped, a voice the person fetched on purpose
    would be shadowed by whatever the bundle happened to carry, and the path in the log would not
    be the path they were told about.
    """
    data = tmp_path / "runtime"
    bundle = tmp_path / "bundle"
    a_voice(models_dir(data), "fr_FR-siwis-medium")
    a_voice(bundle, "fr_FR-siwis-medium")

    assert models_roots(data) == (models_dir(data),)
    assert models_roots(data, bundle) == (models_dir(data), bundle)
    found, root = voice_present("fr_FR-siwis-medium", data_dir=data, shipped_dir=bundle)
    assert found and root == models_dir(data)


def test_a_bundle_can_be_told_where_its_voices_are(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The environment override, and the ``None`` that a development run has to give.

    A venv run is not a bundle: returning the repository's own ``models/piper`` here would let a
    development machine certify voices it never fetched. The override exists for a portable bundle
    unpacked anywhere, and it is honoured only when the directory is really there — a path that
    points at nothing is reported as missing rather than searched.
    """
    monkeypatch.delenv(VOICE_ENV, raising=False)
    assert shipped_models_dir() is None, "a venv run is not a bundle"

    monkeypatch.setenv(VOICE_ENV, str(tmp_path))
    assert shipped_models_dir() == tmp_path

    monkeypatch.setenv(VOICE_ENV, str(tmp_path / "not-here"))
    assert shipped_models_dir() is None, "an override that points at nothing is no override"

    assert models_dir(Path("D:/data")) == Path("D:/data").joinpath(*MODEL_SUBPATH)


def test_both_halves_or_neither(tmp_path: Path) -> None:
    """The check that decides whether a voice is offered is the check the loader would make.

    Weights without a config is the state an interrupted download leaves behind, and it is the one
    state in this file where "the file is there" and "the voice is there" come apart.
    """
    root = models_dir(tmp_path)
    a_voice(root, "fr_FR-siwis-medium")
    assert voice_present("fr_FR-siwis-medium", data_dir=tmp_path)[0] is True
    assert voice_present("en_US-lessac-medium", data_dir=tmp_path) == (False, None)

    config_path(voice_path(root, "fr_FR-siwis-medium")).unlink()
    assert voice_path(root, "fr_FR-siwis-medium").is_file()
    assert voice_present("fr_FR-siwis-medium", data_dir=tmp_path) == (False, None), (
        "weights alone are not a voice"
    )


# ------------------------------------------------------------------- what the product claims


def test_the_two_voices_are_pinned_to_bytes_and_to_a_commit() -> None:
    """The pair the product is built around, and the four hashes that identify them.

    A voice name is not an identity: ``fr_FR-siwis-medium`` at a different commit is a different
    model, and the difference is audible rather than visible. Both files are pinned because both
    are opened — the loader reads the config for the sample rate and the phoneme map — so weights
    that match beside a config that does not is a voice that loads and says something else.
    """
    assert tuple(KNOWN_VOICES) == DEFAULT_VOICES, "the pair the product names is the pair it ships"
    assert {spec.locale for spec in KNOWN_VOICES.values()} == {"fr-FR", "en-US"}

    for name, spec in KNOWN_VOICES.items():
        assert spec.name == name
        assert spec.path.endswith(f"/{name}.onnx"), f"{name}: the path must name the voice"
        assert "-" in spec.locale and "_" not in spec.locale, (
            f"{name}: the locale is stored in the shape the picker matches on"
        )
        for label, digest in (("weights", spec.sha256), ("config", spec.config_sha256)):
            assert len(digest) == 64 and all(c in "0123456789abcdef" for c in digest), (
                f"{name}: {label} is not a sha256"
            )
        assert spec.dataset_license, f"{name}: the dataset licence is recorded, not invented"


# ------------------------------------------------------------------- what a machine reports


def test_the_extra_is_looked_up_without_being_imported() -> None:
    """The startup probe asks "is the synthesiser installed" on every launch.

    Answering it by importing would pull in onnxruntime and numpy — 136 MB of distributions — on
    every launch of a build that has them and on every launch of one that does not. Measured as
    the set of modules the call added, so a machine that imported piper for another test does not
    turn this into a false failure.
    """
    before = set(sys.modules)
    package_present()
    added = set(sys.modules) - before
    assert "piper" not in added, f"{PACKAGE} was answered by importing it"


def test_the_three_reasons_a_voice_cannot_be_spoken_are_three_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each one has a different fix, so each one has to name its own.

    Collapsing them into "unavailable" is how a missing 63 MB file becomes a bug report about the
    engine, and how a person runs a command that was never their problem.
    """
    ok, why = voice_status("no_such-voice", tmp_path)
    assert not ok and "not a voice the product knows" in why
    assert "fr_FR-siwis-medium" in why, "the complaint names what is known instead"

    ok, why = voice_status("fr_FR-siwis-medium", None)
    assert not ok and "no data directory" in why

    monkeypatch.setattr("maximus.voice.tts_piper.package_present", lambda: False)
    ok, why = voice_status("fr_FR-siwis-medium", tmp_path)
    assert not ok and "uv sync --extra piper" in why, "the fix is the command that installs it"

    monkeypatch.setattr("maximus.voice.tts_piper.package_present", lambda: True)
    ok, why = voice_status("fr_FR-siwis-medium", tmp_path)
    assert not ok and "fetch-piper-voices.py" in why and str(models_dir(tmp_path)) in why, (
        "the fix is the command that fetches it, into the directory that is read"
    )

    a_voice(models_dir(tmp_path), "fr_FR-siwis-medium")
    assert voice_status("fr_FR-siwis-medium", tmp_path) == (True, "")


def test_the_inventory_splits_the_file_from_the_build(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Two missing things, two different sentences, because they are fixed differently.

    ``not downloaded`` is a fetch; ``this build has no Piper in it`` is a repackage. A panel that
    says the first about a bundle built without the extra sends someone hunting for a file that is
    not the problem — the same split ``whisper.py``'s ``ModelAvailability`` makes for the model.
    """
    monkeypatch.setattr("maximus.voice.tts_piper.package_present", lambda: False)
    notes = {item.name: item.note for item in inventory(data_dir=tmp_path)}
    assert notes == {
        "fr_FR-siwis-medium": "not in this build, and no voice on disk",
        "en_US-lessac-medium": "not in this build, and no voice on disk",
    }

    a_voice(models_dir(tmp_path), "fr_FR-siwis-medium")
    notes = {item.name: item.note for item in inventory(data_dir=tmp_path)}
    assert notes["fr_FR-siwis-medium"] == "the voice is here; this build has no Piper in it"
    assert notes["en_US-lessac-medium"] == "not in this build, and no voice on disk"

    monkeypatch.setattr("maximus.voice.tts_piper.package_present", lambda: True)
    found = inventory(data_dir=tmp_path)
    notes = {item.name: item.note for item in found}
    assert notes["fr_FR-siwis-medium"] == "on this machine"
    assert notes["en_US-lessac-medium"] == "not downloaded (~63 MB)"
    assert all(item.usable == (item.note == "on this machine") for item in found), (
        "one answer, used consistently"
    )


def test_the_hint_names_the_directory_the_product_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Telling someone where to put a voice in a directory nobody opens is a second bug.

    The frozen branch is the one that must not offer a command: a portable bundle has no ``uv``, no
    fetch script and no business reaching a network by itself, so its answer is a directory and the
    names to copy into it.
    """
    hint = fetch_hint(data_dir=tmp_path)
    assert str(models_dir(tmp_path)) in hint and "fetch-piper-voices.py" in hint

    monkeypatch.setattr(sys, "frozen", True, raising=False)
    bundle = tmp_path / "bundle"
    frozen = fetch_hint(data_dir=tmp_path, shipped_dir=bundle)
    assert "fetch-piper-voices.py" not in frozen, "a bundle cannot be told to run a command"
    assert str(bundle) in frozen and "fr_FR-siwis-medium" in frozen


# ---------------------------------------------------------------------------- the rate


def test_a_rate_of_zero_is_the_voice_at_its_own_pace() -> None:
    """``0`` is the identity here as it is under System.Speech.

    The one number a person can compare across engines, so it has to mean the same thing in both.
    """
    assert length_scale_for(0) == 1.0


def test_the_rate_moves_the_audio_by_the_measured_curve() -> None:
    """``length_scale`` is not the reciprocal of the speed, and the difference is audible.

    Measured on this machine: ``length_scale=0.5`` produced 0.603x and 0.605x of the reference
    duration, not 0.5x, and the fit across the range was ``duration_ratio = 0.9917 x
    length_scale^0.7766``. So the engine inverts through that exponent, and this asserts the round
    trip — a rate asked for is the pace heard — rather than the exponent itself.
    """
    for rate in (-10, -3, 3, 10):
        wanted = 1.0 / speed_for(rate)
        heard = 0.9917 * length_scale_for(rate) ** 0.7766
        assert abs(heard - wanted) / wanted < 0.03, (
            f"rate {rate}: asked for {wanted:.3f}x the duration, the curve gives {heard:.3f}x"
        )
    assert length_scale_for(10) < 1.0 < length_scale_for(-10), "faster is shorter"


# ------------------------------------------------------------------ the engine, against a fake


class FakeChunk:
    """One sentence of audio, in the shape ``piper.audio_utils.AudioChunk`` has.

    Deliberately untyped as anything: the real class is only visible to a type checker when the
    extra is installed, and these tests run in the dependency set where it is not.
    """

    def __init__(self, frames: int, *, sample_rate: int = 22_050) -> None:
        self.sample_rate = sample_rate
        self.sample_width = 2
        self.sample_channels = 1
        self.audio_int16_bytes = b"\x00\x00" * frames


#: Where a sentence ends. Deliberately crude: the engine never splits text itself — Piper does — so
#: all that matters to these tests is that an answer naming three sentences produces three chunks.
_SENTENCE_END = re.compile(r"[.!?]")


class FakeVoice:
    """What ``PiperVoice.load`` returns: a generator of chunks, and a record of what it was asked.

    **One chunk per sentence, counted from the text.** That is what the real library does, and a
    fixture that yielded a fixed number whatever it was handed would make the streaming assertion
    below a statement about the fixture. It also breaks the honest way: an engine that asked for the
    next sentence twice would go unnoticed.

    Three observations matter here. ``configs`` is how the rate and the volume are checked.
    ``plays_seen`` records, before producing each sentence after the first, how many sentences the
    player had already been handed — the only way a test can see streaming happen. And ``gate``
    stops the producer until the test says so, which is how a stop between sentences is made
    deterministic instead of raced.
    """

    def __init__(
        self, *, frames: int = 220, log: Path | None = None, gate: threading.Event | None = None
    ) -> None:
        self.frames = frames
        self.log = log
        self.gate = gate
        self.texts: list[str] = []
        self.configs: list[Any] = []
        self.plays_seen: list[int] = []
        self.produced = 0

    def synthesize(self, text: str, *, syn_config: Any = None) -> Iterator[Any]:
        self.texts.append(text)
        self.configs.append(syn_config)
        for index in range(max(1, len(_SENTENCE_END.findall(text)))):
            if index == 1 and self.gate is not None:
                self.gate.wait(timeout=10.0)
            if index and self.log is not None:
                self.plays_seen.append(_plays(self.log))
            self.produced += 1
            yield FakeChunk(self.frames)


class FakeSynthesisConfig:
    """``piper.SynthesisConfig``: keyword arguments, kept."""

    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs


def fake_piper(
    voice: FakeVoice | None = None, *, load_error: Exception | None = None
) -> types.ModuleType:
    """A stand-in for the ``piper`` distribution, injected into ``sys.modules``.

    The engine's two imports of it are inside the functions that need them, so this is enough to
    drive everything above the ONNX runtime — and it records the arguments of ``PiperVoice.load``,
    which is where the CPU-only requirement is actually stated.
    """
    module = types.ModuleType("piper")

    class Voice:
        # Per call, not per module: each ``fake_piper()`` defines a fresh class, which is what keeps
        # one test's recorded loads from showing up in the next one's assertion.
        loads: ClassVar[list[tuple[str, bool]]] = []

        @classmethod
        def load(cls, path: str, *, use_cuda: bool = True) -> Any:
            cls.loads.append((path, use_cuda))
            if load_error is not None:
                raise load_error
            return voice if voice is not None else FakeVoice()

    # Cast once, at the seam: a module built at run time has no attributes to a type checker, and
    # that is the point of building it this way. Everything else here is ordinary code.
    stub = cast(Any, module)
    stub.PiperVoice = Voice
    stub.SynthesisConfig = FakeSynthesisConfig
    stub.AudioChunk = FakeChunk
    return module


def loads_of(module: types.ModuleType) -> list[tuple[str, bool]]:
    """The ``(path, use_cuda)`` pairs one fake module saw at its ``PiperVoice.load``.

    Cast rather than an attribute chain, for the same reason the attributes above are set through
    one: the alternative — a parallel list handed out beside the module — would let the two drift
    apart.
    """
    return cast(list[tuple[str, bool]], cast(Any, module).PiperVoice.loads)


#: The real queue host's contract (``hosts/tts-play-queue-host.ps1``) with the player replaced by a
#: line in a log file. The engine's tests must not put sound on this machine's speakers, and they
#: need something the real player cannot give them: a record of which sentences reached the player,
#: and whether the file it was pointed at existed at the moment it was pointed. ``__SLEEP__`` is how
#: a sentence is made to outlast the stop meant to end it, and ``__QUIT__`` how a player is made to
#: die in the middle of an answer.
PLAYER_PS1 = """
$ErrorActionPreference = 'Stop'
$Log = '__LOG__'
$SleepSeconds = __SLEEP__
function Write-Json($object) {
    ConvertTo-Json -InputObject $object -Compress
    [Console]::Out.Flush()
}
Write-Json @{ cmd = 'ready' }
while ($true) {
    $line = [Console]::In.ReadLine()
    if ($null -eq $line) { break }
    $request = $line | ConvertFrom-Json
    if ($request.cmd -eq 'quit') { break }
    if ($request.cmd -ne 'play') {
        Write-Json @{ cmd = 'error'; code = 'unknown_command' }
        continue
    }
    [IO.File]::AppendAllText($Log, "$($request.file)`t$([IO.File]::Exists($request.file))`n")
    Write-Json @{ cmd = 'begin' }
    if ($SleepSeconds -gt 0) { Start-Sleep -Seconds $SleepSeconds }
    Write-Json @{ cmd = 'end'; ms = 1 }
    if (__QUIT__ -eq 1) { break }
}
"""


def a_player(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    sleep_s: float = 0.0,
    quit_after_one: bool = False,
) -> Path:
    """Point the engine at a stand-in player; hand back the log it writes.

    The seam is the host *script*, not the shell: ``PiperTts`` always runs the host this build
    ships, so pointing it elsewhere is the only way to get a sentence that outlasts its own
    interruption without asking this machine's speakers for half a minute of noise.
    """
    log = tmp_path / "plays.log"
    script = tmp_path / "player.ps1"
    script.write_text(
        PLAYER_PS1.replace("__LOG__", str(log))
        .replace("__SLEEP__", str(sleep_s))
        .replace("__QUIT__", "1" if quit_after_one else "0"),
        encoding="utf-8",
    )
    monkeypatch.setattr("maximus.voice.tts_piper.host_path", lambda _name: script)
    return log


def _plays(log: Path) -> int:
    """How many sentences the player has been handed so far."""
    if not log.exists():
        return 0
    return len([line for line in log.read_text(encoding="utf-8").splitlines() if line.strip()])


def _survivors(entries: list[tuple[str, bool]]) -> list[str]:
    """Which of the paths the player was handed are still on disk.

    A function rather than a comprehension in the test, because ``Path.exists`` is a blocking call
    and this suite runs on an event loop (``ASYNC240``) — the same reason the engine does its
    filesystem checks in the thread that is already waiting on the model.
    """
    return [path for path, _ in entries if Path(path).exists()]


def _logged(log: Path) -> list[tuple[str, bool]]:
    """``(path, existed when the player was told)`` for every sentence."""
    out: list[tuple[str, bool]] = []
    for line in log.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        path, _, existed = line.partition("\t")
        out.append((path, existed.strip() == "True"))
    return out


#: Paths that are not on disk. Enough for the checks that happen before any file is opened — empty
#: text, no voice named, a voice this engine never discovered — and wrong for anything that reaches
#: the loader, which is why everything past that builds its voices with :func:`voices_on`.
NOWHERE = {name: Path("models/piper") / f"{name}.onnx" for name in DEFAULT_VOICES}


def voices_on(root: Path) -> dict[str, Path]:
    """The two voices, as files, under ``root/models/piper``.

    Real files, because ``_load_voice`` checks both halves before it imports anything: an engine
    pointed at a path nobody wrote answers ``no_model_file``, which is a correct answer and not the
    one most of these tests are asking about. The bytes are sixteen zeroes — the stand-in
    ``PiperVoice.load`` never reads them, and the one test that uses the real loader reads the
    voices the fetch script installed instead.
    """
    return {
        name: a_voice(models_dir(root), name, locale=locale)
        for name, locale in (
            ("fr_FR-siwis-medium", "fr_FR"),
            ("en_US-lessac-medium", "en_US"),
        )
    }


def an_engine(voices: Mapping[str, Path], **overrides: Any) -> PiperTts:
    """A Piper engine, on the voices handed to it, with the stand-in player doing the speaking.

    Every test that calls this and gets a player started has to ``close()`` the engine before it
    ends. The player is a PowerShell process attached to a pipe, and a test that drops the engine
    instead leaves it running against an event loop that is already gone — which is what the
    ``_ProactorBasePipeTransport`` resource warning at the end of a run means, and one lingering
    process per test is a machine with forty of them.
    """
    settings: dict[str, Any] = {
        "voices": voices,
        "default_voice": "fr_FR-siwis-medium",
        "load_timeout_s": 5.0,
        "play_timeout_s": 10.0,
    }
    return PiperTts(**{**settings, **overrides})


@pytest.fixture
def shell() -> str:
    found = find_shell()
    if found is None:  # pragma: no cover - the playback hosts need Windows PowerShell
        pytest.skip("no Windows PowerShell on this machine")
    return found


async def test_an_empty_answer_is_refused_before_anything_is_loaded() -> None:
    """No text, no model load.

    The order matters: a voice costs four seconds, and an answer that is only markdown markers
    reaches ``speak`` more often than anyone expects.
    """
    spoken = await an_engine(NOWHERE).speak("  \n  ")
    assert not spoken.ok and spoken.code == "empty_text"


async def test_no_voice_named_and_nothing_to_choose_from_is_said_rather_than_guessed() -> None:
    """The configuration is the fix.

    A random voice from the directory would be a language nobody picked, which is the mistake this
    product already made once with ``tts_voice`` and a Windows voice nobody asked for.
    """
    spoken = await an_engine(NOWHERE, default_voice="").speak("Bonjour.")
    assert not spoken.ok and spoken.code == "no_voice"


async def test_a_voice_this_engine_did_not_discover_is_named_with_what_it_knows() -> None:
    """A pinned ``tts_voice`` that is not on disk fails locally, with both names in the log.

    This is why the missing-voice case needs no second sentence from the pipeline: the engine
    already says what it was asked for and what it has.
    """
    spoken = await an_engine(NOWHERE).speak("Bonjour.", voice="de_DE-eva-medium")
    assert not spoken.ok and spoken.code == "unknown_voice"
    assert spoken.voice == "de_DE-eva-medium"


async def test_a_voice_with_no_config_beside_its_weights_names_the_missing_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The guard runs before the library is called, so the code names a file and not a stack.

    Without it, piper's loader opens the config unconditionally and the failure arrives as an
    onnxruntime or JSON error naming a path nobody typed.
    """
    monkeypatch.setitem(sys.modules, "piper", fake_piper())
    voices = voices_on(tmp_path)
    config_path(voices["fr_FR-siwis-medium"]).unlink()

    spoken = await an_engine(voices).speak("Bonjour.")
    assert not spoken.ok and spoken.code == "no_config_file"


async def test_a_voice_with_no_weights_at_all_names_the_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The other half of the same guard, for the state a deleted file leaves behind."""
    monkeypatch.setitem(sys.modules, "piper", fake_piper())
    voices = voices_on(tmp_path)
    voices["fr_FR-siwis-medium"].unlink()

    spoken = await an_engine(voices).speak("Bonjour.")
    assert not spoken.ok and spoken.code == "no_model_file"


async def test_a_build_without_the_extra_fails_at_the_import_not_at_the_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``no_package`` is a different answer from ``no_model_file``, and it comes from the import.

    The module injected here has no ``PiperVoice`` in it, so the engine's own
    ``from piper import PiperVoice`` is what raises — the state of a distribution that was there
    and is not importable, rather than one that was never installed. Both files are on disk, so a
    path-shaped answer would be a lie.
    """
    weights = tmp_path / "fr_FR-siwis-medium.onnx"
    weights.write_bytes(b"\x00" * 16)
    config_path(weights).write_text('{"language": {"code": "fr_FR"}}', encoding="utf-8")
    monkeypatch.setitem(sys.modules, "piper", types.ModuleType("piper"))

    spoken = await an_engine(voices={"fr_FR-siwis-medium": weights}).speak("Bonjour.")
    assert not spoken.ok and spoken.code == "no_package"


async def test_a_voice_that_takes_too_long_to_load_costs_one_answer(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The four-second load is bounded, and the bound is one sentence rather than a wedged voice.

    A thread cannot be killed, so the caller gives up and the load finishes in the background —
    the same trade ``whisper.py`` records for a segment that runs late.
    """

    def slow(_path: Path) -> Any:
        time.sleep(0.5)
        return FakeVoice()

    monkeypatch.setattr("maximus.voice.tts_piper._load_voice", slow)
    monkeypatch.setitem(sys.modules, "piper", fake_piper())
    spoken = await an_engine(NOWHERE, load_timeout_s=0.05).speak("Bonjour.")
    assert not spoken.ok and spoken.code == "load_timeout"


async def test_a_loader_that_fails_for_any_other_reason_is_still_a_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """onnxruntime raises bare ``Exception`` for a model it cannot read.

    Letting that out would take the microphone with it; the pipeline's contract is that an engine
    reports and does not raise.
    """

    def broken(_path: Path) -> Any:
        raise RuntimeError("InferenceSession refused the model")

    monkeypatch.setattr("maximus.voice.tts_piper._load_voice", broken)
    monkeypatch.setitem(sys.modules, "piper", fake_piper())
    spoken = await an_engine(NOWHERE).speak("Bonjour.")
    assert not spoken.ok and spoken.code == "load_failed"


async def test_a_piper_sentence_needs_a_player_and_says_so_without_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The synthesis is local; the sound is not.

    Without PowerShell there is no ``SoundPlayer``, and the honest code is ``no_shell`` rather than
    a synthesis that produces a file nobody will ever hear. The voices have to be real for that
    answer to mean anything: the engine loads the voice before it looks for a player, so a fake path
    here would report the missing file instead of the missing shell.
    """
    monkeypatch.setitem(sys.modules, "piper", fake_piper(FakeVoice()))
    spoken = await an_engine(voices_on(tmp_path), shell=None).speak("Bonjour.")
    assert not spoken.ok and spoken.code == "no_shell"


async def test_a_voice_is_loaded_once_and_kept_for_the_life_of_the_engine(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell: str
) -> None:
    """The requirement, in milliseconds: 3.7 s to 4.1 s per voice, paid once.

    Counting the loader is the only assertion that can fail here — a second answer would sound
    correct either way and cost four seconds more. ``close()`` is the other half: a live settings
    patch rebuilds the engine, and the old one's session has to go with it.
    """
    calls: list[str] = []

    def counting_load(path: Path) -> Any:
        calls.append(str(path))
        return FakeVoice()

    monkeypatch.setattr("maximus.voice.tts_piper._load_voice", counting_load)
    monkeypatch.setitem(sys.modules, "piper", fake_piper())
    a_player(tmp_path, monkeypatch)

    voices = voices_on(tmp_path)
    engine = an_engine(voices, shell=shell)
    assert (await engine.speak("Première réponse.")).ok
    assert (await engine.speak("Deuxième réponse.")).ok
    assert calls == [str(voices["fr_FR-siwis-medium"])], "one load for two answers"

    await engine.close()
    assert (await engine.speak("Après la fermeture.")).ok
    assert len(calls) == 2, "close released the session, so the next answer loaded it again"


async def test_two_answers_at_once_share_one_voice_and_one_player(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell: str
) -> None:
    """Two answers in flight, one 63 MB session, one host, no interleaved sentences.

    The load takes seconds, which is long enough for a second sentence to arrive inside it, and one
    host's stdin is a shared file: two writers would put the sentences back to front rather than
    report a fault.
    """
    calls: list[str] = []

    def counting_load(path: Path) -> Any:
        calls.append(str(path))
        time.sleep(0.2)
        return FakeVoice()

    monkeypatch.setattr("maximus.voice.tts_piper._load_voice", counting_load)
    monkeypatch.setitem(sys.modules, "piper", fake_piper())
    log = a_player(tmp_path, monkeypatch)

    engine = an_engine(voices_on(tmp_path), shell=shell)
    first, second = await asyncio.gather(engine.speak("Une."), engine.speak("Deux."))
    assert first.ok and second.ok
    assert len(calls) == 1, f"two answers, one load: {calls}"
    assert _plays(log) == 2, "both answers reached the player, in order"
    await engine.close()


async def test_a_long_answer_reaches_the_player_sentence_by_sentence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell: str
) -> None:
    """Streaming, asserted as an ordering rather than as a claim.

    Piper yields one chunk per sentence, and the engine plays each before asking for the next. A
    batched implementation would sound the same and read ``[0, 0]`` here: the player would have
    been handed nothing at the moment the second and third sentences were produced.
    """
    log = a_player(tmp_path, monkeypatch)
    voice = FakeVoice(log=log)
    monkeypatch.setitem(sys.modules, "piper", fake_piper(voice))

    engine = an_engine(voices_on(tmp_path), shell=shell)
    spoken = await engine.speak("Une. Deux. Trois.")
    await engine.close()

    assert spoken.ok and spoken.voice == "fr_FR-siwis-medium"
    assert voice.texts == ["Une. Deux. Trois."], "the splitting is Piper's, not ours"
    assert voice.plays_seen == [1, 2], (
        "the player already had one sentence when the second was made, and two when the third was"
    )
    assert _plays(log) == 3


async def test_the_wav_a_sentence_was_written_to_is_gone_once_the_player_has_answered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell: str
) -> None:
    """Both halves, because either alone passes a wrong implementation.

    The file has to exist when the player is pointed at it — a path written after the player read
    it is silence — and it has to be gone afterwards. A temporary directory full of everything the
    assistant ever said is a leak with the person's words in it.
    """
    log = a_player(tmp_path, monkeypatch)
    monkeypatch.setitem(sys.modules, "piper", fake_piper(FakeVoice()))

    engine = an_engine(voices_on(tmp_path), shell=shell)
    spoken = await engine.speak("Une. Deux. Trois.")
    await engine.close()
    assert spoken.ok
    logged = _logged(log)
    assert len(logged) == 3
    assert all(existed for _, existed in logged), "the player was pointed at a file that was there"
    assert not _survivors(logged), "and none of them survived the sentence"


async def test_one_player_serves_a_whole_answer_and_the_next_answer_reuses_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell: str
) -> None:
    """0.75 s to 1.1 s per PowerShell start, measured — so one process, not one per sentence.

    A player per sentence would put two-thirds of a second between every sentence the assistant
    says, which is the hesitation the queue host exists to remove.
    """
    log = a_player(tmp_path, monkeypatch)
    monkeypatch.setitem(sys.modules, "piper", fake_piper(FakeVoice()))

    engine = an_engine(voices_on(tmp_path), shell=shell)
    assert (await engine.speak("Une. Deux.")).ok
    process = engine._process
    assert process is not None and process.returncode is None, "the player is still up"
    assert (await engine.speak("Trois.")).ok
    assert engine._process is process, "the same process, not a new one"
    assert _plays(log) == 3, "three sentences, one process"


async def test_a_stop_lands_at_once_and_not_at_the_end_of_the_sentence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell: str
) -> None:
    """ADR-086, measured against a sentence that will not end by itself.

    ``interrupt()`` must not take the lock ``speak()`` holds, and killing the player must not leave
    the waiter parked on its own timeout — silent at the speakers and "speaking" on screen for two
    more minutes. The script sleeps for half a minute; neither the stop nor the answer may wait.
    """
    log = a_player(tmp_path, monkeypatch, sleep_s=30.0)
    monkeypatch.setitem(sys.modules, "piper", fake_piper(FakeVoice()))

    engine = an_engine(voices_on(tmp_path), shell=shell, play_timeout_s=120.0)
    sentence = asyncio.create_task(engine.speak("Une phrase qui ne veut pas finir."))
    await wait_for(lambda: _plays(log) >= 1, timeout_s=20.0)

    started = time.monotonic()
    await asyncio.wait_for(engine.interrupt(), timeout=5.0)
    elapsed = time.monotonic() - started
    spoken = await asyncio.wait_for(sentence, timeout=5.0)

    assert elapsed < 5.0, f"the stop landed at once, not after the sentence ({elapsed:.1f}s)"
    assert not spoken.ok and spoken.code == "interrupted", "a stop the person asked for, as one"


async def test_a_stop_between_sentences_does_not_synthesise_the_rest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell: str
) -> None:
    """The queue stops, rather than writing files for a sentence nobody will hear.

    The gate is what makes this deterministic instead of raced: the producer is held until the
    stop has been delivered, so the engine's check of ``_interrupted`` is being tested and not
    coincidentally passed.
    """
    log = a_player(tmp_path, monkeypatch)
    gate = threading.Event()
    voice = FakeVoice(log=log, gate=gate)
    monkeypatch.setitem(sys.modules, "piper", fake_piper(voice))

    engine = an_engine(voices_on(tmp_path), shell=shell)
    answer = asyncio.create_task(engine.speak("Une. Deux. Trois."))
    await wait_for(lambda: _plays(log) >= 1, timeout_s=20.0)
    await engine.interrupt()
    gate.set()
    spoken = await asyncio.wait_for(answer, timeout=5.0)

    assert not spoken.ok and spoken.code == "interrupted"
    assert _plays(log) == 1, "nothing after the stop reached the player"


async def test_a_player_that_dies_mid_answer_is_a_code_and_not_a_hang(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell: str
) -> None:
    """One dead process, three sentences, one answer that ends.

    The engine notices the exit rather than writing into a closed pipe and waiting out its own
    timeout, so the pipeline gets its ``Spoken`` and the next answer gets a fresh player.
    """
    log = a_player(tmp_path, monkeypatch, quit_after_one=True)
    monkeypatch.setitem(sys.modules, "piper", fake_piper(FakeVoice()))

    engine = an_engine(voices_on(tmp_path), shell=shell)
    spoken = await engine.speak("Une. Deux. Trois.")
    assert not spoken.ok and spoken.code == "host_gone"
    assert _plays(log) == 1

    # The engine's own test that a dead player is noticed is the one above; this half is about the
    # answer *after* that. ``_start_host`` reuses a process only while its exit has not been
    # observed, so the wait is the test saying "the death is now visible" rather than racing the
    # event loop's reap of it.
    dead = engine._process
    assert dead is not None
    await asyncio.wait_for(dead.wait(), timeout=10.0)
    assert (await engine.speak("Reprise.")).ok, "the next answer started a new player"
    await engine.close()


async def test_a_host_that_stops_answering_a_sentence_is_reaped_and_detached(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell: str
) -> None:
    """The timeout kill must not leave a corpse that still looks alive to the next answer.

    ``_start_host`` reuses a process while its ``returncode`` is ``None``, and a killed-but-
    unwaited child passes that check until the event loop happens to notice the death — so the
    answer after a hung host used to write its first sentence into a dead stdin. The kill now
    goes through ``_kill``: reap and detach first, so the next answer starts from no host at
    all rather than from a race it sometimes wins.
    """
    log = a_player(tmp_path, monkeypatch, sleep_s=30.0)
    monkeypatch.setitem(sys.modules, "piper", fake_piper(FakeVoice()))

    engine = an_engine(voices_on(tmp_path), shell=shell, play_timeout_s=1.0)
    spoken = await engine.speak("Une. Deux. Trois.")
    assert not spoken.ok and spoken.code == "host_gone"
    assert engine._process is None, "the killed host is still attached to the engine"
    assert _plays(log) == 1, "the timeout fired on the first hanging sentence"

    spoken_after = await asyncio.wait_for(engine.speak("Reprise."), timeout=30.0)
    assert not spoken_after.ok and spoken_after.code == "host_gone", (
        "the second answer met the same hanging player — of a fresh host"
    )
    assert _plays(log) == 2, (
        "the next answer reached a player at all; before the fix it reached a stdin that had "
        "already closed, and never logged a second sentence"
    )
    await engine.close()


async def test_the_rate_and_the_volume_reach_the_next_sentence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell: str
) -> None:
    """Both are real here, unlike the HTTP engine where volume has no field to travel in.

    Piper takes them per synthesis call, so the boundary is the next sentence and not the word
    already in the speakers — the same boundary the System.Speech host documents.
    """
    a_player(tmp_path, monkeypatch)
    voice = FakeVoice()
    monkeypatch.setitem(sys.modules, "piper", fake_piper(voice))

    engine = an_engine(voices_on(tmp_path), shell=shell, rate=0, volume=100)
    assert (await engine.speak("Une.")).ok
    assert voice.configs[-1].kwargs["length_scale"] == 1.0
    assert voice.configs[-1].kwargs["volume"] == pytest.approx(1.0)

    await engine.set_params(rate=4, volume=60)
    assert (await engine.speak("Deux.")).ok
    moved = voice.configs[-1].kwargs
    assert moved["length_scale"] == length_scale_for(4)
    assert moved["length_scale"] < 1.0, "a faster rate is a shorter scale"
    assert moved["volume"] == pytest.approx(0.6)
    await engine.close()


async def test_the_voice_is_loaded_on_the_cpu_provider_and_nowhere_else(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell: str
) -> None:
    """CPU-only is a call argument, so it is asserted as one.

    ``use_cuda=False`` is written out in ``_load_voice`` rather than left to the default, and this
    is the assertion that keeps it written out: a GPU provider appearing here would mean a
    different machine's memory and a different bundle's requirements.
    """
    module = fake_piper(FakeVoice())
    monkeypatch.setitem(sys.modules, "piper", module)
    a_player(tmp_path, monkeypatch)

    voices = voices_on(tmp_path)
    engine = an_engine(voices, shell=shell)
    spoken = await engine.speak("Bonjour.")
    await engine.close()

    assert spoken.ok
    assert loads_of(module) == [(str(voices["fr_FR-siwis-medium"]), False)]


# ------------------------------------------------------------------- the player this build ships


#: 50 ms of digital silence at the rate the shipped voices use: long enough for the real
#: ``SoundPlayer`` to take the file, short enough that this machine does not hear it.
SILENCE_FRAMES = 1_102


def _wav_bytes(frames: int) -> bytes:
    """A PCM WAV of ``frames`` samples of silence, 22 050 Hz mono 16-bit.

    Written by the engine's own writer rather than assembled by hand, so the header the player
    reads is the header the engine produces — and the assertion here is that it states the rate the
    voice used instead of a default the player would happily guess.
    """
    path = _write_temp_wav(cast(Any, FakeChunk(frames)))
    try:
        with wave.open(str(path), "rb") as handle:
            assert (handle.getframerate(), handle.getnchannels(), handle.getsampwidth()) == (
                22_050,
                1,
                2,
            ), "the header carries the rate the voice produced, not a default"
            return path.read_bytes()
    finally:
        path.unlink(missing_ok=True)


async def _send(process: asyncio.subprocess.Process, payload: dict[str, str]) -> None:
    assert process.stdin is not None
    process.stdin.write((json.dumps(payload) + "\n").encode())
    await process.stdin.drain()


async def _read_event(
    process: asyncio.subprocess.Process, *, want: tuple[str, ...] = ("end", "error")
) -> dict[str, Any] | None:
    assert process.stdout is not None
    while True:
        line = await asyncio.wait_for(process.stdout.readline(), timeout=30.0)
        if not line:
            return None
        try:
            event = json.loads(line.decode("utf-8", errors="replace").strip())
        except ValueError:
            continue
        if isinstance(event, dict) and str(event.get("cmd")) in want:
            return event


async def test_the_shipped_player_takes_a_wav_and_answers_the_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, shell: str
) -> None:
    """The real ``hosts/tts-play-queue-host.ps1``, end to end, with nothing audible.

    Everything above this line tests the engine against a stand-in player; this is where the two
    halves are put together once, against the script this build actually ships: ``ready``, then
    ``begin``/``end`` per sentence, one process across two answers, and a graceful exit that the
    engine's own ``close()`` causes rather than a kill.
    """
    voice = FakeVoice(frames=SILENCE_FRAMES)
    monkeypatch.setitem(sys.modules, "piper", fake_piper(voice))

    engine = an_engine(voices_on(tmp_path), shell=shell)
    first = await engine.speak("Une phrase. Et une autre.")
    assert first.ok, f"the shipped player refused a shipped sentence: {first.code}"
    process = engine._process
    assert process is not None and process.returncode is None

    assert (await engine.speak("Encore.")).ok
    assert engine._process is process, "one process for both answers"

    await engine.close()
    assert process.returncode == 0, "quit, not a kill: the host exits cleanly on stdin close"


async def test_the_shipped_player_refuses_a_file_that_is_not_a_wav_and_survives_it(
    tmp_path: Path, shell: str
) -> None:
    """One bad sentence costs one sentence.

    The host is long-lived, so a refusal that also ended the process would turn a single unreadable
    file into silence for the rest of the session. Driven directly rather than through the engine,
    because the engine only ever hands it files it wrote itself.
    """
    process = await asyncio.create_subprocess_exec(
        shell,
        *SHELL_ARGS,
        str(host_path(PLAYER)),
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    try:
        ready = await _read_event(process, want=("ready", "error"))
        assert ready is not None and ready["cmd"] == "ready", f"the host did not start: {ready}"

        not_a_wav = tmp_path / "sentence.txt"
        not_a_wav.write_text("this is not a wav file", encoding="utf-8")
        await _send(process, {"cmd": "play", "file": str(not_a_wav)})
        bad = await _read_event(process)
        assert bad is not None and bad["cmd"] == "error"
        assert bad["code"] == "not_a_wav", f"the refusal named the wrong thing: {bad}"

        wav = tmp_path / "silence.wav"
        wav.write_bytes(_wav_bytes(SILENCE_FRAMES))
        await _send(process, {"cmd": "play", "file": str(wav)})
        begun = await _read_event(process, want=("begin", "error"))
        assert begun is not None and begun["cmd"] == "begin", f"the host refused silence: {begun}"
        done = await _read_event(process, want=("end", "error"))
        assert done is not None and done["cmd"] == "end"

        await _send(process, {"cmd": "quit"})
        assert await asyncio.wait_for(process.wait(), timeout=10.0) == 0
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()


# ------------------------------------------------------------------ what the probe answers


@pytest.fixture
def quiet_hosts(monkeypatch: pytest.MonkeyPatch) -> None:
    """The host probes silenced, so the piper half is the only thing being asked.

    Patched at the same seams ``tests/test_voice_availability.py`` patches its machine, plus
    ``piper``'s own two: whether the extra is in the build, and whether the build carries voices.
    """
    monkeypatch.setattr(availability_module, "find_shell", lambda _path: "powershell.exe")
    monkeypatch.setattr(availability_module, "find_ffmpeg", lambda _path: "ffmpeg.exe")
    monkeypatch.setattr(availability_module, "list_devices", lambda _ffmpeg: ((), None))
    monkeypatch.setattr(
        availability_module,
        "_run_probe",
        lambda _shell, script, _args: (
            {"ok": False, "code": "no_voice"}
            if script == "tts-host.ps1"
            else {"ok": False, "code": "no_recognizer"}
        ),
    )
    monkeypatch.setattr(availability_module, "package_present", lambda: False)
    monkeypatch.setattr(availability_module, "shipped_models_dir", lambda: None)
    monkeypatch.setattr(availability_module, "piper_shipped_models_dir", lambda: None)
    monkeypatch.setattr("maximus.voice.tts_piper.package_present", lambda: True)


def test_piper_with_no_voice_on_disk_is_a_problem_naming_the_directory(
    tmp_path: Path, quiet_hosts: None
) -> None:
    """No silent fallback to System.Speech, and the searched path in the sentence.

    The person asked for Piper. Sound coming out of a different engine than the one the settings
    panel shows is the surprise this report exists to make impossible, so the answer is a problem
    line that names where it looked.
    """
    report = probe(tts_engine="piper", language="fr", asr_engine="none", data_dir=tmp_path)

    assert report.tts_engine is None
    assert report.piper_voices == ()
    assert report.tts_ok is False
    assert str(models_dir(tmp_path)) in report.piper_missing
    assert any("set to Piper" in problem for problem in report.problems)


def test_the_language_picks_the_voice_from_what_each_voice_reports(
    tmp_path: Path, quiet_hosts: None
) -> None:
    """``fr`` is siwis and ``en`` is lessac, through each voice's own ``language.code``.

    Nothing here matches on the name's prefix: the picker is built from the model card, which is
    the only thing in the directory that knows what the model speaks.
    """
    root = models_dir(tmp_path)
    a_voice(root, "fr_FR-siwis-medium", locale="fr_FR")
    a_voice(root, "en_US-lessac-medium", locale="en_US")

    report = probe(tts_engine="piper", language="fr", asr_engine="none", data_dir=tmp_path)

    assert report.tts_engine == "piper:fr_FR-siwis-medium"
    assert report.tts_ok is True
    assert report.piper_locales == {
        "fr_FR-siwis-medium": "fr-FR",
        "en_US-lessac-medium": "en-US",
    }
    assert report.voice_for("fr", "piper") == "fr_FR-siwis-medium"
    assert report.voice_for("en", "piper") == "en_US-lessac-medium"
    assert report.voice_for("de", "piper") is None, "a language no installed voice speaks"
    assert report.spoken_languages("piper") == ("en", "fr"), "in discovery order"
    assert report.piper_paths["fr_FR-siwis-medium"] == str(root / "fr_FR-siwis-medium.onnx")


def test_the_default_voice_follows_the_language_and_not_the_directory_order(
    tmp_path: Path, quiet_hosts: None
) -> None:
    """English asked, English spoken, even though siwis sorts first.

    ``tts_engine = "piper"`` with no ``tts_voice`` is the shipped configuration, so this is the
    path every default install takes.
    """
    root = models_dir(tmp_path)
    a_voice(root, "fr_FR-siwis-medium", locale="fr_FR")
    a_voice(root, "en_US-lessac-medium", locale="en_US")

    report = probe(tts_engine="piper", language="en", asr_engine="none", data_dir=tmp_path)
    assert report.tts_engine == "piper:en_US-lessac-medium"
    assert report.default_voice_for("piper") == "en_US-lessac-medium"


def test_a_build_without_the_extra_reports_the_voices_it_cannot_use(
    tmp_path: Path, quiet_hosts: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The file is there and the build is not, and the problem line says which.

    Otherwise a person re-fetches 126 MB of voices that were never the problem.
    """
    root = models_dir(tmp_path)
    a_voice(root, "fr_FR-siwis-medium", locale="fr_FR")
    monkeypatch.setattr("maximus.voice.tts_piper.package_present", lambda: False)

    report = probe(tts_engine="piper", language="fr", asr_engine="none", data_dir=tmp_path)

    assert report.piper_voices == ("fr_FR-siwis-medium",), "the walk still found it"
    assert report.tts_engine is None
    assert "uv sync --extra piper" in report.piper_missing
    assert report.describe()["piper_missing"] == report.piper_missing


# ------------------------------------------------------------------- what the pipeline builds


def test_the_pipeline_hands_the_engine_the_paths_the_probe_certified(tmp_path: Path) -> None:
    """The engine loads the file the probe found, not a path it re-derived for itself.

    The same rule ``whisper_shipped_dir`` states for the recogniser, and for the same reason: two
    independent resolutions drift, and the drift shows up as a voice that the panel says is
    installed and the engine says is missing.
    """
    root = models_dir(tmp_path)
    siwis = a_voice(root, "fr_FR-siwis-medium", locale="fr_FR")
    lessac = a_voice(root, "en_US-lessac-medium", locale="en_US")
    availability = VoiceAvailability(
        piper_paths={
            "fr_FR-siwis-medium": str(siwis),
            "en_US-lessac-medium": str(lessac),
        },
        piper_default_voice="fr_FR-siwis-medium",
    )

    speaker = _build_tts(VoiceConfig(tts_engine="piper"), availability, "powershell.exe")

    assert isinstance(speaker, PiperTts)
    assert speaker.voices == ("fr_FR-siwis-medium", "en_US-lessac-medium")
    assert speaker._voices == {
        "fr_FR-siwis-medium": siwis,
        "en_US-lessac-medium": lessac,
    }, "the paths are the ones the probe certified"
    assert speaker._default_voice == "fr_FR-siwis-medium"


def test_the_pipeline_builds_no_piper_speaker_when_there_is_nothing_to_load(
    tmp_path: Path,
) -> None:
    """``None``, so the pipeline can say why out loud.

    A speaker built on an empty voice map would answer every sentence with ``no_voice`` and no
    explanation of what was missing; refusing to build one is what lets the report name it. The
    second half is the player: Piper synthesises in this process and cannot make a sound without
    PowerShell, so a machine with voices and no shell gets no speaker either.
    """
    no_voices = VoiceAvailability()
    assert _build_tts(VoiceConfig(tts_engine="piper"), no_voices, "powershell.exe") is None

    with_voice = VoiceAvailability(
        piper_paths={"fr_FR-siwis-medium": str(models_dir(tmp_path) / "x.onnx")},
        piper_default_voice="fr_FR-siwis-medium",
    )
    assert _build_tts(VoiceConfig(tts_engine="piper"), with_voice, None) is None


# ------------------------------------------------------------------- against the real library


async def test_a_pinned_voice_loads_and_speaks_on_this_machine() -> None:
    """The one test here that uses the real library, and the reason it exists.

    Everything above this line is written against a stand-in, which means it would keep passing if
    a pinned hash described a file that no longer loads. This is the check that the four hashes in
    ``KNOWN_VOICES`` correspond to a voice ``PiperVoice.load`` accepts, at the sample rate the WAV
    writer assumes, on the CPU provider — measured at 3.7 s to 4.1 s to load and 22x to 27x
    realtime to synthesise.

    It is in the default set rather than marked ``live`` because it needs no server and no
    microphone, only the extra and the voices the fetch script installs; a machine without either
    skips, which is a state the product supports.

    ``default_data_dir`` rather than ``load_config``: the session fixture that points
    ``MAXIMUS_DATA_DIR`` at a throwaway directory exists so no test can write into the person's own
    history (``conftest._never_the_real_data_dir``, and the date in its docstring), and this test
    writes nothing. It opens two files that ``scripts/fetch-piper-voices.py`` put there and reads
    them, which is the only way the hashes above can be checked against bytes that exist.
    """
    if not package_present():
        pytest.skip(f"this build has no {PACKAGE} in it (uv sync --extra piper)")
    data_dir = default_data_dir()
    present, root = voice_present("fr_FR-siwis-medium", data_dir=data_dir)
    if not present or root is None:
        pytest.skip(f"no voice under {models_dir(data_dir)} (scripts/fetch-piper-voices.py)")

    voice = await asyncio.to_thread(_load_voice, voice_path(root, "fr_FR-siwis-medium"))
    chunks = list(voice.synthesize("Bonjour. Voici un test."))

    assert len(chunks) >= 2, f"one chunk per sentence, and this answer has two: {len(chunks)}"
    first = chunks[0]
    assert (first.sample_rate, first.sample_channels, first.sample_width) == (22_050, 1, 2), (
        "the shape the WAV writer and the player are built around"
    )
    assert first.audio_int16_bytes, "a sentence with samples in it"
