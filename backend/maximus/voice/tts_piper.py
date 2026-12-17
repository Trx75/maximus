"""Piper as a speech engine: local neural synthesis, on CPU, with no network at run time.

Two earlier decisions frame this file. ADR-007 asked for ``piper-tts`` (OHF-Voice/piper1-gpl
1.8.0) to be evaluated against ``kokoro-onnx`` on CPU and left the choice open; ADR-032 rejected
piper on its licence, and ADR-006's note recorded both as "untouched, not resolved". This module
is the evaluation half, run on the two voices the person named. **The licence half is not decided
here** — ``piper-tts`` is GPL-3.0-or-later, ``fr_FR-siwis-medium``'s dataset is CC-BY 4.0 and
``en_US-lessac-medium``'s is the Blizzard-2013 licence, which is not a free-for-use licence. Those
are recorded in ``LICENSES.md`` and left to whoever ships a bundle; nothing in this file downloads
a voice or a wheel, and a build that carries neither still starts and says so.

What is measured, on this machine, 2026-10-29, with the two voices below and the CPU provider:

* **Loading a voice costs 3.7 s to 4.1 s** (six loads: 3696, 3738, 3797, 3798, 3988, 4064 ms; a
  second voice in the same process costs the same, so espeak-ng is not the wait). That is why
  :meth:`PiperTts._voice` keeps every voice it has loaded for the life of the engine rather than
  loading one per sentence — the requirement the person wrote, in milliseconds.
* **Synthesising is not the wait.** A three-sentence answer (6.06 s and 6.34 s of audio) took
  268 ms and 288 ms for the French voice, 202 ms and 206 ms for the English one: 22x to 27x
  realtime. The first sentence in a fresh process costs 93 ms to 103 ms, the same as the ones
  after it, so there is no warm-up call to schedule.
* **The player is the wait.** One invocation of ``hosts/tts-play-host.ps1`` against a 0.20 s WAV
  took 749 ms, 768 ms and 1097 ms. Piper hands back one chunk per sentence, so a player per
  sentence would put two-thirds of a second between every sentence the assistant says. That is
  what ``hosts/tts-play-queue-host.ps1`` exists to avoid: one process per answer, one line per
  sentence.

Three constraints are not negotiable, and they are the same three ``whisper.py`` states:

* **CPU only.** ``PiperVoice.load`` is called with ``use_cuda=False``, which selects
  ``CPUExecutionProvider`` and nothing else. There is no configuration key to turn a GPU on.
* **Never downloaded silently.** A voice is fetched by ``scripts/fetch-piper-voices.py`` into the
  app's own model directory, and :meth:`PiperTts._voice` opens a path it was handed — it has no
  code path that reaches a network. A voice that is not on disk is a reported problem, not a
  fetch.
* **Optional at install time.** ``piper-tts`` is an extra, the import is lazy, and a missing
  package is a reported problem in the shape of a missing ffmpeg. The default dependency set —
  and therefore the default bundle — stays as it was.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import math
import os
import sys
import tempfile
import time
import wave
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .hostproc import SHELL_ARGS, host_path
from .tts import Spoken
from .tts_http import speed_for

if TYPE_CHECKING:
    from piper import AudioChunk, PiperVoice

log = logging.getLogger("maximus.voice.tts_piper")

#: The distribution the extra installs, and the import it provides. Named apart because they are
#: not the same string: the wheel is ``piper-tts``, the package inside it is ``piper``.
PACKAGE = "piper-tts"
IMPORT_NAME = "piper"

#: The directory under the app's data directory that holds the voices. The same convention as
#: ``models/whisper``: inside the data directory rather than a shared cache, because a portable
#: build has to find its assets where it keeps its database.
MODEL_SUBPATH = ("models", "piper")

#: Environment variable naming a directory that already holds the voices, for a build that ships
#: them somewhere other than its own data directory. Read rather than assumed — a portable bundle
#: can be unpacked anywhere, and the alternative is hardcoding a path into the product.
VOICE_ENV = "MAXIMUS_PIPER_DIR"

#: The two voices this product is built around, in the order they are offered. Not a whitelist for
#: its own sake: a name typed into ``[voice].tts_voice`` that is not one of these still works if
#: its files are on disk — this list is what the fetch script downloads and what the settings
#: panel can promise, and a typo gets the list attached to the complaint instead of failing
#: inside a model loader.
DEFAULT_VOICES = ("fr_FR-siwis-medium", "en_US-lessac-medium")


@dataclass(frozen=True)
class VoiceSpec:
    """One voice the product knows how to obtain, and everything known about it.

    The hash and the commit are not decoration. ``scripts/fetch-piper-voices.py`` checks the
    download against ``sha256``, and the URL is pinned to a commit rather than to a branch, so the
    file that arrives is the file whose bytes were measured here. A branch name would let the
    weights under a voice change without the name changing, and a voice that sounds different from
    the one the documentation describes is a bug nobody can bisect.
    """

    name: str
    #: The locale as ``VoiceAvailability.voice_locales`` spells it — ``fr-FR``, hyphenated. Piper's
    #: own config writes ``fr_FR``, and ``voice_for`` matches on ``split("-")``, so the underscore
    #: has to be translated before the two halves meet.
    locale: str
    #: The size a person deciding about a download is deciding about.
    size: str
    sha256: str
    #: The hash of the sidecar, ``<path>.json``. Both files are pinned because both are opened: the
    #: loader reads the config for the sample rate and the phoneme id map, so a weights file that
    #: matches and a config that does not is a voice that loads and says something else.
    config_sha256: str
    #: Path inside the Hugging Face repository, resolved at ``REVISION``.
    path: str
    #: What the corpus the voice was trained on is licensed under. Recorded, not decided.
    dataset_license: str


#: The repository the voices come from, and the commit pinned. ``main`` moves; a pinned commit and
#: a pinned hash are the only way "download this voice" means the same thing in a year.
VOICE_REPO = "rhasspy/piper-voices"
VOICE_REVISION = "5041a7a49ae5b3a0f30e6837769eb03fdbb231bd"

#: The two voices, with all four hashes computed from the files that were downloaded and
#: synthesised against on 2026-10-29 (63 201 294 B of weights each, 4 875 B and 4 885 B of config).
#: The ``.onnx`` hashes agree with the LFS object ids the repository reports for the same paths,
#: which is a second, independent computation of the same bytes.
KNOWN_VOICES: dict[str, VoiceSpec] = {
    spec.name: spec
    for spec in (
        VoiceSpec(
            name="fr_FR-siwis-medium",
            locale="fr-FR",
            size="~63 MB",
            sha256="641d1ab097da2b81128c076810edb052b385decc8be3381814802a64a73baf99",
            config_sha256="39479916c2db192b5ac9764daddd0c744d83e023ad890c6976c0633ae4df8959",
            path="fr/fr_FR/siwis/medium/fr_FR-siwis-medium.onnx",
            dataset_license="CC-BY 4.0 (siwis)",
        ),
        VoiceSpec(
            name="en_US-lessac-medium",
            locale="en-US",
            size="~63 MB",
            sha256="5efe09e69902187827af646e1a6e9d269dee769f9877d17b16b1b46eeaaf019f",
            config_sha256="efe19c417bed055f2d69908248c6ba650fa135bc868b0e6abb3da181dab690a0",
            path="en/en_US/lessac/medium/en_US-lessac-medium.onnx",
            dataset_license=(
                "Blizzard-2013 challenge licence (lessac) — see "
                "https://www.cstr.ed.ac.uk/projects/blizzard/2013/lessac_blizzard2013/license.html"
            ),
        ),
    )
}

#: The rate every engine in this product is configured in — System.Speech's -10..10 — and the
#: exponent that turns a playback *speed* into Piper's ``length_scale``.
#:
#: ``length_scale`` is not a duration multiplier, and assuming it is one is wrong in a way you can
#: hear: measured 2026-10-29, ``length_scale=0.5`` produced 0.603x and 0.605x of the same
#: sentence's duration, not 0.5x. A ten-point curve against the same two sentences fits
#: ``duration_ratio = 0.9917 x length_scale ** 0.7766`` with a maximum deviation of 0.087, so the
#: inverse of that fit is what makes ``tts_rate`` mean the same pace here that it means under SAPI.
#: The constant is a measurement, not a theory: it belongs to these two voices on this machine, and
#: a voice trained differently would need it re-measured.
_DURATION_EXPONENT = 0.7766

#: The host that plays the sentences, and the reason it is not ``tts-play-host.ps1``: see the
#: module docstring's third bullet.
PLAYER = "tts-play-queue-host.ps1"


class PiperError(RuntimeError):
    """Piper cannot be used. ``code`` is what the log and the availability report show."""

    def __init__(self, code: str, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail


def models_dir(data_dir: Path) -> Path:
    return Path(data_dir).joinpath(*MODEL_SUBPATH)


def shipped_models_dir() -> Path | None:
    """Voices that came *with the build*, as opposed to the ones this machine fetched.

    The same rule as Whisper's: a portable bundle stages ``models\\piper`` next to the sidecar
    executable, because that is the one location the sidecar's own resolution guarantees, and a
    bundle may be unpacked anywhere. ``None`` in development, which is the normal case — a venv run
    is not a bundle, and pretending otherwise would make this machine report voices it has not
    fetched.
    """
    configured = os.environ.get(VOICE_ENV, "").strip()
    if configured:
        root = Path(configured)
        return root if root.is_dir() else None
    if not getattr(sys, "frozen", False):
        return None
    root = Path(sys.executable).resolve().parent.joinpath(*MODEL_SUBPATH)
    return root if root.is_dir() else None


def models_roots(data_dir: Path, shipped_dir: Path | None = None) -> tuple[Path, ...]:
    """Every directory that could hold a voice, in the order it is trusted.

    The data directory first: it is the one the person controls, and a voice they fetched on
    purpose beats one a bundle happened to carry.
    """
    roots = [models_dir(data_dir)]
    if shipped_dir is not None:
        roots.append(Path(shipped_dir))
    return tuple(roots)


def package_present() -> bool:
    """Whether the extra is installed, without importing it.

    ``find_spec`` looks the distribution up; it does not execute it. The distinction is what lets
    the startup probe answer the question at all: importing ``piper`` pulls in onnxruntime, and
    paying that on every launch to find out whether speech output exists would be worse than the
    feature. The import happens later, in :meth:`PiperTts._voice`, and a failure there is reported.
    """
    return find_spec(IMPORT_NAME) is not None


def voice_path(root: Path, name: str) -> Path:
    """Where one voice's weights live inside one directory. Flat by design: the name already
    carries the language, the quality and the speaker, and a directory per voice would only add a
    level for a person copying files by hand to get wrong."""
    return Path(root) / f"{name}.onnx"


def config_path(onnx: Path) -> Path:
    """The sidecar Piper's own loader reads: ``<model>.onnx.json``.

    Concatenated rather than ``with_suffix``: the suffix of ``fr_FR-siwis-medium.onnx`` is
    ``.onnx``, so ``with_suffix(".json")`` would look for ``fr_FR-siwis-medium.json`` and find
    nothing. Piper's loader appends to the whole name, and this has to append the same way.
    """
    return Path(f"{onnx}.json")


def locale_of(onnx: Path) -> str | None:
    """The locale a voice speaks, read from its own config, or ``None`` if it cannot be read.

    This is the whole reason a language picker can be built for Piper at all: the voice name says
    ``fr_FR``, and that *looks* French, but matching a voice to a language by how its name looks is
    the guessing ``availability`` exists to avoid. ``language.code`` is what the model was trained
    on, and it is what the picker is built from.

    The underscore is translated to a hyphen here rather than at every call site, so that a Piper
    locale and a SAPI locale are the same shape and ``voice_for``'s prefix match works on both.

    Never imports Piper: this is a JSON read, which is what lets the startup probe answer the
    question without loading 63 MB of weights and an ONNX runtime.
    """
    try:
        with config_path(onnx).open(encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        # A weights file with no config is not a voice: Piper's own loader would fail on it too,
        # and it is reported as missing rather than offered and failing mid-answer.
        return None
    language = data.get("language") if isinstance(data, dict) else None
    code = language.get("code") if isinstance(language, dict) else None
    if not isinstance(code, str) or not code.strip():
        return None
    return code.strip().replace("_", "-")


def discover(root: Path) -> tuple[tuple[str, str], ...]:
    """Every voice in one directory, as ``(name, locale)`` pairs, in name order.

    A voice whose config is missing or unreadable is skipped rather than listed: the loader needs
    that file, and offering a voice that cannot load is a broken control.
    """
    found: list[tuple[str, str]] = []
    try:
        candidates = sorted(root.glob("*.onnx"))
    except OSError:
        return ()
    for onnx in candidates:
        locale = locale_of(onnx)
        if locale is not None:
            found.append((onnx.name[: -len(".onnx")], locale))
    return tuple(found)


def voice_present(
    name: str, *, data_dir: Path, shipped_dir: Path | None = None
) -> tuple[bool, Path | None]:
    """Whether one voice is on this machine, and in which directory.

    Both halves, because the two answers are needed together and separately: the path is the one
    the loader must open — the same directory the probe certified — and the boolean is what a
    problem line is written from.
    """
    for root in models_roots(data_dir, shipped_dir):
        onnx = voice_path(root, name)
        # Both files or neither. Piper's loader opens the config unconditionally, so weights
        # without a config are a voice that fails to load rather than a voice that exists.
        if onnx.is_file() and config_path(onnx).is_file():
            return True, root
    return False, None


@dataclass(frozen=True)
class PiperVoiceAvailability:
    """One voice, asked the two questions that decide whether it can be used here.

    The split is Whisper's ``ModelAvailability``, for the same reason: ``weights`` is a file the
    person has to fetch, ``installed`` is a build they have to repackage, and a panel that says
    "not downloaded" about a bundle built without the extra sends someone hunting for a file that
    is not the problem. Named apart from ``availability.VoiceAvailability``, which is the whole
    machine's report rather than one voice's answer.
    """

    name: str
    locale: str
    size: str
    weights: bool
    installed: bool
    usable: bool

    @property
    def note(self) -> str:
        if self.usable:
            return "on this machine"
        if not self.installed:
            return (
                "not in this build, and no voice on disk"
                if not self.weights
                else "the voice is here; this build has no Piper in it"
            )
        return f"not downloaded ({self.size})"


def inventory(
    *, data_dir: Path, shipped_dir: Path | None = None
) -> tuple[PiperVoiceAvailability, ...]:
    """Every voice the product names, and whether *this* machine can use it.

    A directory walk and a ``find_spec``, never an import: the settings panel draws from this on
    every ``session.hello``.
    """
    installed = package_present()
    found: list[PiperVoiceAvailability] = []
    for name, spec in KNOWN_VOICES.items():
        weights, _ = voice_present(name, data_dir=data_dir, shipped_dir=shipped_dir)
        found.append(
            PiperVoiceAvailability(
                name=name,
                locale=spec.locale,
                size=spec.size,
                weights=weights,
                installed=installed,
                usable=weights and installed,
            )
        )
    return tuple(found)


def voice_status(
    name: str, data_dir: Path | None, shipped_dir: Path | None = None
) -> tuple[bool, str]:
    """Can this voice be spoken here, and if not, what is missing. Never downloads, never imports.

    The three reasons come back separately because they have three different fixes — the extra is
    not installed, the voice is not on disk, the name is not one the product knows — and collapsing
    them into "unavailable" is how a missing 63 MB file becomes a bug report about the engine.

    Both directories the voices could be in are searched and both are named in the complaint, and
    the startup probe and the settings row ask this one function, so the sentence a person reads
    before they restart is the sentence the log prints after they do.
    """
    spec = KNOWN_VOICES.get(name)
    if spec is None:
        return False, f"{name!r} is not a voice the product knows ({', '.join(KNOWN_VOICES)})"
    if data_dir is None:
        return False, "no data directory was given, so the voices cannot be looked for"
    if not package_present():
        if getattr(sys, "frozen", False):
            return False, (
                "this bundle was packaged without the speech synthesiser (it was built with "
                '-NoPiper) — set voice.tts_engine = "system" to speak with a voice Windows '
                "installed"
            )
        return False, "the piper extra is not installed (uv sync --extra piper)"
    if not voice_present(name, data_dir=data_dir, shipped_dir=shipped_dir)[0]:
        searched = ", ".join(str(root) for root in models_roots(data_dir, shipped_dir))
        return False, (
            f"no voice {name!r} under {searched} — "
            f"{fetch_hint(data_dir=data_dir, shipped_dir=shipped_dir)}"
        )
    return True, ""


def fetch_hint(*, data_dir: Path, shipped_dir: Path | None = None) -> str:
    """How the voices get here, phrased for the build that is asking.

    A development tree has ``uv`` and a fetch script, so the answer is a command. A frozen sidecar
    inside a portable bundle has neither and has no business reaching a network by itself, so the
    answer there is the directory the files have to be copied into.
    """
    roots = models_roots(data_dir, shipped_dir)
    names = " and ".join(KNOWN_VOICES)
    if getattr(sys, "frozen", False):
        return (
            f"copy {names} (each as `<name>.onnx` and `<name>.onnx.json`) into "
            f"{roots[-1]}; this build cannot download them"
        )
    return (
        f"run `uv run --extra piper python scripts/fetch-piper-voices.py` — it writes into "
        f"{roots[0]}"
    )


def length_scale_for(rate: int) -> float:
    """``[voice].tts_rate`` — System.Speech's -10..10 step — as Piper's ``length_scale``.

    Built on :func:`tts_http.speed_for`, so ``0`` is exactly 1.0 here as it is there and a rate
    means the same pace under either engine. Then inverted through the measured exponent — see
    :data:`_DURATION_EXPONENT` — because a speed of 2.0 has to produce half the duration, and
    ``length_scale=0.5`` does not.
    """
    speed = speed_for(rate)
    return round(math.pow(speed, -1.0 / _DURATION_EXPONENT), 4)


def _write_temp_wav(chunk: AudioChunk) -> Path:
    """One sentence, as a WAV file, at a path no other sentence can collide with.

    The file is not a detour: ``System.Media.SoundPlayer`` — the player the voice path uses, and
    the one every Windows install already carries — reads uncompressed PCM from a file. The cost is
    a 44-byte header around samples Piper already produced, and the file is deleted the moment the
    host says the sentence is over. (Since ADR-153 this is not the product's only player: the
    approval cue plays in process through winmm, because a half-second attention cue has none of
    the wait-for-end and kill-to-interrupt contract that made the host process right for speech.)
    """
    handle, name = tempfile.mkstemp(prefix="maximus-tts-", suffix=".wav")
    path = Path(name)
    try:
        with os.fdopen(handle, "wb") as stream, wave.open(stream, "wb") as wav:
            wav.setframerate(chunk.sample_rate)
            wav.setsampwidth(chunk.sample_width)
            wav.setnchannels(chunk.sample_channels)
            wav.writeframes(chunk.audio_int16_bytes)
    except OSError:
        path.unlink(missing_ok=True)
        raise
    return path


def _load_voice(path: Path) -> PiperVoice:
    """Open one voice. Blocking, and run in a thread by :meth:`PiperTts._voice`.

    The two existence checks live here rather than in the async caller because they are filesystem
    calls, and the honest place for a filesystem call is the thread that is already waiting on the
    model. ``PiperError`` carries the code out; the caller turns it into a ``Spoken``.

    ``use_cuda=False`` is written out rather than left to the default: CPU-only is a requirement
    (ADR-003), and a call that reads "it probably uses the CPU" is a call that will be reading a
    different machine's memory in six months.
    """
    from piper import PiperVoice

    if not path.is_file():
        raise PiperError("no_model_file", f"no voice weights at {path}")
    if not config_path(path).is_file():
        # Piper's loader opens this file unconditionally, so the failure would otherwise arrive as
        # an onnxruntime or JSON error naming a path nobody typed.
        raise PiperError("no_config_file", f"no voice config at {config_path(path)}")
    return PiperVoice.load(str(path), use_cuda=False)


def _next_chunk(chunks: Iterator[AudioChunk]) -> AudioChunk | None:
    """One sentence out of Piper's generator, or ``None`` when the answer is done.

    A named function rather than a lambda because it is what gets handed to ``asyncio.to_thread``,
    and because ``next(gen, None)`` on a generator that raises is a different failure from a
    generator that ended — the caller sees the exception either way and reports it.
    """
    return next(chunks, None)


class PiperTts:
    """Speech synthesis through Piper, played through one long-lived host.

    Satisfies the ``Speaker`` protocol ``pipeline`` holds: four methods, and it never raises —
    every failure comes back as a :class:`Spoken` with a code, because a voice assistant that dies
    on a missing model file is a worse assistant than one that answers in text and says the voice
    is broken.

    Two things are kept alive across sentences and for a reason. The **voices**, because loading
    one costs 3.7 s to 4.1 s and the person asked not to pay that per sentence. The **player**,
    because starting a PowerShell costs 0.75 s to 1.1 s and Piper hands back one chunk per
    sentence, so a player per sentence would put a hesitation between every sentence of every
    answer.
    """

    def __init__(
        self,
        *,
        voices: Mapping[str, Path],
        default_voice: str = "",
        rate: int = 0,
        volume: int = 100,
        shell: str | None = None,
        load_timeout_s: float = 60.0,
        play_timeout_s: float = 120.0,
    ) -> None:
        #: Voice name → the weights file, as the availability probe found them. The paths are
        #: handed over rather than re-derived so the engine loads the voice the probe certified,
        #: which is the same rule ``whisper_shipped_dir`` states for the recogniser.
        self._voices = dict(voices)
        self._default_voice = default_voice
        self._rate = rate
        self._volume = volume
        self._shell = shell
        self._load_timeout_s = load_timeout_s
        self._play_timeout_s = play_timeout_s
        #: Loaded Piper sessions, kept for the life of the engine.
        self._loaded: dict[str, PiperVoice] = {}
        self._load_lock = asyncio.Lock()
        self._process: asyncio.subprocess.Process | None = None
        #: Held while one answer owns the host. ``interrupt`` deliberately does not take it —
        #: ADR-086 — because a stop that queues behind the sentence it is trying to end is not a
        #: stop.
        self._lock = asyncio.Lock()
        self._interrupted = False

    @property
    def voices(self) -> tuple[str, ...]:
        """The voices this engine can be asked for, in the order it was given them."""
        return tuple(self._voices)

    async def speak(self, text: str, *, voice: str | None = None) -> Spoken:
        """Synthesise one answer sentence by sentence, playing each as it is ready.

        Never raises: every failure is a code.

        The sentence loop is the point of this engine. Piper yields one chunk per sentence on its
        own, so a long answer starts sounding after its first sentence is synthesised — about
        100 ms in, measured — instead of after the whole answer. ``pipeline`` still calls
        ``speak`` once per answer; nothing about the caller had to change to get the streaming.
        """
        if not text.strip():
            return Spoken(ok=False, code="empty_text")

        name = voice or self._default_voice
        if not name:
            # No voice named and no language to choose one from. Said rather than guessed at: the
            # fix is a configuration field, and a random voice from the directory would be a
            # language nobody picked.
            log.warning(
                "speech output refused before the request: no voice is named and this machine has "
                "no voice to choose, so there is nothing to load"
            )
            return Spoken(ok=False, code="no_voice")

        path = self._voices.get(name)
        if path is None:
            log.warning(
                "voice %r is not one this build discovered; it knows %s",
                name,
                ", ".join(self._voices) or "nothing",
            )
            return Spoken(ok=False, code="unknown_voice", voice=name)

        # One answer at a time through the host. The pipeline already refuses a second concurrent
        # answer (`_say` logs it), so this lock is not the feature — it is the guarantee that two
        # callers can never interleave lines on one host's stdin, which is the kind of fault that
        # would otherwise show up as a sentence played out of order rather than as an error.
        async with self._lock:
            self._interrupted = False
            started = time.perf_counter()
            voice_or_code = await self._voice(name, path)
            if isinstance(voice_or_code, str):
                return Spoken(ok=False, code=voice_or_code, voice=name)
            code, sentences = await self._speak_sentences(voice_or_code, text, name)
            ms = round((time.perf_counter() - started) * 1000)
        if code is not None:
            return Spoken(ok=False, ms=ms, voice=name, code=code)
        log.debug("voice %s spoke %d sentence(s) in %d ms", name, sentences, ms)
        return Spoken(ok=True, ms=ms, voice=name)

    async def _voice(self, name: str, path: Path) -> PiperVoice | str:
        """The loaded session for one voice, loading it once. Returns a code on failure.

        Under a lock, because two answers arriving at once must not each load the same 63 MB of
        weights, and because the load takes seconds — long enough for a second sentence to arrive
        while the first is still waiting.
        """
        loaded = self._loaded.get(name)
        if loaded is not None:
            return loaded
        async with self._load_lock:
            # Re-checked inside the lock: whoever arrived second should use the voice the first
            # one loaded rather than loading it again.
            loaded = self._loaded.get(name)
            if loaded is not None:
                return loaded
            try:
                voice = await asyncio.wait_for(
                    asyncio.to_thread(_load_voice, path), timeout=self._load_timeout_s
                )
            except TimeoutError:
                log.warning("the voice %r did not load within %.0f s", name, self._load_timeout_s)
                return "load_timeout"
            except ImportError as exc:
                # The package was there a moment ago and is not importable — a broken install
                # rather than a missing one, and worth the distinction in a log.
                log.warning("could not import %s: %s", PACKAGE, exc)
                return "no_package"
            except PiperError as exc:
                log.warning("%s", exc.message)
                return exc.code
            except Exception as exc:
                # onnxruntime raises bare Exception from InferenceSession for a model it cannot
                # read, so this is as narrow as that call gets. The alternative — letting it out —
                # is a sidecar traceback where a code and a log line belong.
                log.warning("the voice %r failed to load: %s", name, exc)
                return "load_failed"
            self._loaded[name] = voice
            log.info("voice %s loaded from %s", name, path)
            return voice

    async def _speak_sentences(
        self, voice: PiperVoice, text: str, name: str
    ) -> tuple[str | None, int]:
        """Synthesise and play one answer. Returns ``(failure code or None, sentences played)``.

        One sentence is synthesised, played, and only then is the next one synthesised. That is the
        backpressure: a five-sentence answer does not produce five WAV files at once, and a stop
        between two sentences costs nothing beyond the sentence already in the speakers.

        ``piper`` and onnxruntime raise plain ``Exception`` from their loaders and their phonemiser,
        not a private error type, so the ``except`` below is as narrow as that library allows and is
        deliberate: a synthesis failure mid-answer must come back as a code, not travel out through
        ``VoicePipeline.speak`` and take the microphone with it.
        """
        from piper import SynthesisConfig

        config = SynthesisConfig(
            length_scale=length_scale_for(self._rate),
            volume=self._volume / 100.0,
        )
        host_code = await self._start_host()
        if host_code is not None:
            return host_code, 0

        try:
            chunks = iter(voice.synthesize(text, syn_config=config))
        except Exception as exc:
            log.warning("the voice %r could not phonemise the answer: %s", name, exc)
            return "synthesis_failed", 0

        sentences = 0
        while True:
            try:
                chunk = await asyncio.to_thread(_next_chunk, chunks)
            except Exception as exc:
                log.warning("the voice %r stopped mid-answer: %s", name, exc)
                return "synthesis_failed", sentences
            if chunk is None:
                return None, sentences
            code = await self._play(chunk)
            if code is not None:
                return code, sentences
            sentences += 1

    async def _start_host(self) -> str | None:
        """Bring up the player if it is not already up. Returns a code, or ``None``.

        Called inside the lock, and only once per answer: the whole point of the queue host is that
        the process start is paid once rather than once per sentence.
        """
        if self._shell is None:
            return "no_shell"
        if self._interrupted:
            # A stop that arrived while the voice was still loading. There was no process to kill,
            # so the only honest reading of the flag is "do not start one" — the same reasoning
            # ``HttpTts._play`` gives for the same window.
            return "interrupted"
        process = self._process
        if process is not None and process.returncode is None:
            return None
        command = [self._shell, *SHELL_ARGS, str(host_path(PLAYER))]
        try:
            process = await asyncio.create_subprocess_exec(
                *command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
        except OSError as exc:
            log.warning("could not start the playback host: %s", exc)
            return "host_start_failed"
        self._process = process
        event = await self._await_event(("ready", "error"), timeout_s=15.0)
        if event is None:
            await self._kill(graceful=False)
            return "host_gone"
        if event.get("cmd") == "error":
            log.warning("the playback host refused to start: %s", event.get("code", "unknown"))
            await self._kill(graceful=False)
            return str(event.get("code") or "host_unavailable")
        return None

    async def _play(self, chunk: AudioChunk) -> str | None:
        """Hand one sentence to the host and wait for it to finish. Returns a code, or ``None``."""
        if self._interrupted:
            # Checked before the file is written, not after: the person asked for quiet, and
            # synthesising the rest of an answer into a file nobody will hear is the behaviour they
            # just asked not to have.
            return "interrupted"
        process = self._process
        if process is None or process.returncode is not None or process.stdin is None:
            return "host_gone"

        path = _write_temp_wav(chunk)
        try:
            try:
                request = json.dumps({"cmd": "play", "file": str(path)}) + "\n"
                process.stdin.write(request.encode())
                await process.stdin.drain()
            except (ConnectionResetError, BrokenPipeError, OSError) as exc:
                log.warning("the playback host would not take a sentence: %s", exc)
                return "host_gone"
            event = await self._await_event(("end", "error"), timeout_s=self._play_timeout_s)
        finally:
            # Deleted as soon as the host has answered, whatever it answered. It ``Load()``s the
            # file before the sound starts, so the handle is already released; a temp directory
            # full of everything the assistant ever said is a leak with the person's words in it.
            with contextlib.suppress(OSError):
                path.unlink(missing_ok=True)

        if self._interrupted:
            return "interrupted"
        if event is None:
            return "host_gone"
        if event.get("cmd") == "error":
            log.warning(
                "the playback host could not play a sentence: %s %s",
                event.get("code", "unknown"),
                str(event.get("detail", ""))[:200],
            )
            return str(event.get("code") or "player_failed")
        return None

    async def _await_event(
        self, wanted: tuple[str, ...], *, timeout_s: float
    ) -> dict[str, object] | None:
        """Read host lines until one of ``wanted`` arrives, or the host stops answering.

        ``begin`` is read and ignored: it says a sentence started, which is worth logging and worth
        nothing else. A closed stdout is reported as ``None`` rather than as a timeout, because the
        two have different fixes — a killed host is expected during an interruption, a hung one is
        a bug. A timeout goes through ``_kill`` as well, reaping the child and detaching it from
        ``self._process`` on the way: a host that has stopped answering is not going to start,
        and the next answer must find no host at all rather than a corpse that still looks alive
        — the reuse check is ``returncode is None``, and a killed-but-unwaited child passes it
        until the loop has noticed the death, which is a race the first sentence of the next
        answer used to lose.
        """
        process = self._process
        if process is None or process.stdout is None:
            return None
        deadline = time.monotonic() + timeout_s
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                log.warning("the playback host said nothing for %.0f s", timeout_s)
                await self._kill(graceful=False)
                return None
            try:
                line = await asyncio.wait_for(process.stdout.readline(), timeout=remaining)
            except TimeoutError:
                log.warning("the playback host said nothing for %.0f s", timeout_s)
                await self._kill(graceful=False)
                return None
            if not line:
                return None
            try:
                event = json.loads(line.decode("utf-8", errors="replace").strip())
            except ValueError:
                continue
            if not isinstance(event, dict):
                continue
            cmd = str(event.get("cmd") or "")
            if cmd in wanted:
                return event
            if cmd == "begin":
                log.debug("the playback host began a sentence")

    async def set_params(self, *, rate: int | None = None, volume: int | None = None) -> None:
        """Change the rate or the volume; the next sentence carries the new values.

        Both are real here, unlike the HTTP engine where volume has no field to travel in. Piper
        takes a ``length_scale`` and a ``volume`` per synthesis call, so the next sentence is built
        with whatever was just asked for — and the sentence already in the speakers is not, which is
        the same "next sentence, not mid-word" boundary the SAPI host documents.
        """
        if rate is not None:
            self._rate = rate
        if volume is not None:
            self._volume = volume

    async def stop(self) -> None:
        """Stop talking now, mid-sentence, by killing the host.

        ``PlaySync`` blocks inside the host, so a "stop" line written to stdin would not be read
        until the sentence had already been played — the reason ``tts.py`` and ``tts_http.py`` both
        kill, and the reason this does too. The queue adds a second, cheaper stop the caller does
        not have to ask for: the sentence loop checks ``_interrupted`` before writing the next file,
        so a stop between sentences costs nothing.
        """
        self._interrupted = True
        await self._kill(graceful=False)

    async def interrupt(self) -> None:
        """Stop talking now, mid-sentence.

        The same act as ``stop()`` here, and kept as a separate name because the pipeline asks for
        the two separately: ``stop()`` when an engine is being retired, ``interrupt()`` when a
        person has had enough of a sentence (ADR-086). Neither takes ``self._lock``, and that is the
        point — a stop that queues behind the sentence it is trying to end is not a stop.
        """
        self._interrupted = True
        await self._kill(graceful=False)

    async def _kill(self, *, graceful: bool) -> None:
        """End the host, and wake whatever is waiting on it.

        Putting the sentinel on stdin is what wakes a waiter on a *graceful* stop: the reader is
        blocked in ``readline``, and closing stdin makes it return. A kill is for the case where the
        reader is inside a sound.
        """
        process = self._process
        self._process = None
        if process is None or process.returncode is not None:
            return
        if graceful and process.stdin is not None:
            with contextlib.suppress(Exception):
                process.stdin.write((json.dumps({"cmd": "quit"}) + "\n").encode())
                await process.stdin.drain()
                process.stdin.close()
            try:
                await asyncio.wait_for(process.wait(), timeout=5.0)
                return
            except (TimeoutError, OSError):
                pass
        with contextlib.suppress(Exception):
            process.kill()
        with contextlib.suppress(Exception):
            await process.wait()

    async def close(self) -> None:
        """Release the host and the voices.

        The pipeline calls this when a live settings patch replaces the engine, so a rebuild does
        not leave a PowerShell and a couple of hundred megabytes of ONNX session attached to a
        speaker nobody will use again.
        """
        self._interrupted = True
        await self._kill(graceful=True)
        self._loaded.clear()


#: The sentence the self-test speaks. Two of them, because one chunk per sentence is the property
#: the whole streaming design rests on, and a one-sentence probe could watch that break and report
#: success.
SELF_TEST_TEXT = "Bonjour. Voici un test."


def self_test(*, voice_name: str, path: Path) -> dict[str, Any]:
    """Load one voice and synthesise it; return a report, never raise.

    The question ``scripts/package.ps1`` asks at the end of every build that stages the voices: a
    bundle can pass
    ``find_spec`` and a directory walk and still be missing the DLL that only *loading* a model
    discovers. This runs the two calls the engine runs — ``PiperVoice.load`` and ``synthesize`` —
    and stops there.

    Nothing is played. A build machine is not required to have working speakers, and playback is
    the part of the path a packaging step cannot break: the host script is staged by the same copy
    that staged the executable.

    It is not a claim about how the voice sounds. The rate curve, the sample format and the
    CPU-only provider are asserted in ``tests/test_voice_piper.py``; this reports that the bytes
    arrived and that the library accepted them.
    """
    report: dict[str, Any] = {"voice": voice_name, "path": str(path)}
    started = time.perf_counter()
    try:
        voice = _load_voice(path)
    except PiperError as exc:
        return {**report, "ok": False, "code": exc.code, "detail": exc.detail or exc.message}
    except Exception as exc:
        # onnxruntime raises bare ``Exception`` from ``InferenceSession``; the same narrow catch
        # ``PiperTts._voice`` makes, for the same reason — a bundle that cannot load its own voice
        # should report that, not print a traceback into a build log.
        return {**report, "ok": False, "code": "load_failed", "detail": str(exc)}
    report["load_ms"] = round((time.perf_counter() - started) * 1000)

    started = time.perf_counter()
    try:
        chunks = list(voice.synthesize(SELF_TEST_TEXT))
    except Exception as exc:
        return {**report, "ok": False, "code": "synthesis_failed", "detail": str(exc)}
    report["synthesis_ms"] = round((time.perf_counter() - started) * 1000)
    report["sentences"] = len(chunks)
    if chunks:
        report["sample_rate"] = chunks[0].sample_rate
        report["channels"] = chunks[0].sample_channels
        report["sample_width"] = chunks[0].sample_width
        report["bytes"] = sum(len(chunk.audio_int16_bytes) for chunk in chunks)
    # Two chunks for a two-sentence answer. One would mean the voice produced audio but not
    # sentences, which is the half of the contract the packaging step is meant to protect.
    report["ok"] = len(chunks) >= 2
    if not report["ok"]:
        report["detail"] = f"{len(chunks)} chunk(s) for a two-sentence answer"
    return report
