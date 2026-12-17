"""Whisper as a second recogniser, discovered the same way the installed one is.

The reason this exists is one measured fact: this machine has exactly one installed desktop
recogniser, ``MS-1036-80-DESK``, and it speaks fr-FR. Speech in another language is therefore
not recognised badly — it is not recognised at all. Whisper covers ~100 languages on CPU, which
is a capability the operating system here does not provide.

What it is *not* is a better recogniser for the language the machine already speaks. Measured on
synthesised French audio with the two engines side by side (``scripts/asr-bench.py``), the
installed recogniser hears ``Voilà, ça va très bien`` exactly and Whisper `base` hears
``Voila, avé et reste bien``. So this module is a second engine to choose, not a replacement to
default to, and the configuration says which one is in use rather than guessing.

Three constraints are not negotiable and come from decisions already taken:

* **CPU only, int8** (ADR-003). With Strata loaded the 4090 reports 32 MiB free; a second
  resident model would evict it. ``device="cpu"`` is not a default here, it is the requirement.
* **Never downloaded silently.** A model is fetched by ``scripts/fetch-asr-model.py`` into the
  app's own data directory, and :func:`load_model` passes ``local_files_only=True`` so a
  misconfigured size cannot start a download from inside a running assistant. A voice pipeline
  that blocked on a 145 MB fetch the first time you spoke would be a network dependency in a
  local-first product.
* **Optional at install time.** The import is lazy and a missing package is a reported problem,
  the same shape as a missing ffmpeg. The default dependency set — and therefore the default
  bundle — stays as it was. A bundle that *does* carry it (``scripts/package.ps1 -Whisper``)
  ships the weights next to the sidecar executable, and :func:`shipped_models_dir` is how a
  running process finds them.
"""

from __future__ import annotations

import asyncio
import logging
import math
import os
import sys
import threading
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from importlib.util import find_spec
from pathlib import Path
from typing import Any

from .asr import AsrProbe, Recognition
from .audio import FULL_SCALE, SAMPLE_RATE, samples

log = logging.getLogger("maximus.voice.whisper")

#: The size the fetch script and the configuration default to. Chosen by measurement, not by
#: availability: `tiny` mis-hears a two-sentence French sample the installed recogniser gets
#: right, and `small` is 484 MB for a gain this machine's microphone has not yet shown.
DEFAULT_MODEL = "base"

#: int8 on CPU is what CTranslate2 is fastest at without a GPU, and it is what every number in
#: the docs was measured with. Anything else here would make those numbers belong to a different
#: machine.
COMPUTE_TYPE = "int8"

#: The directory under the app's data directory that holds the weights. Inside the data
#: directory rather than the shared Hugging Face cache on purpose: a portable build must find
#: its model where it keeps its database, and the doctor script already knows that path.
#: The layout *inside* it is still the cache layout, because that is what the loader reads.
MODEL_SUBPATH = ("models", "whisper")

#: How a size appears inside that directory. The repo is the CTranslate2 conversion, not the
#: original PyTorch checkpoint — a ``*.pt`` Whisper model would not load here at all.
CACHE_PREFIX = "models--Systran--faster-whisper-"

#: Environment variable naming a directory that already holds the weights, for a build that
#: ships them somewhere other than its own data directory. Read rather than assumed: a portable
#: bundle may be unpacked anywhere, and the alternative is hardcoding a path into the product.
MODEL_ENV = "MAXIMUS_MODEL_DIR"

#: Sizes the product will accept, with the approximate weight size the fetch script reports.
#: Not a whitelist for its own sake: a typo in ``[voice].whisper_model`` should say so with the
#: list attached rather than fail inside a model loader, or worse, download 3 GB of the wrong one.
#:
#: This is the same list as ``config.WhisperModelSize``, spelled twice because ``config.py``
#: cannot import from this package (``voice/__init__.py`` reaches back into ``config`` through
#: ``pipeline``, so the import would be a cycle). ``tests/test_voice.py`` fails if the two ever
#: disagree, which is the only way a list in one file can be kept equal to a list in another.
KNOWN_MODELS: dict[str, str] = {
    "tiny": "~75 MB",
    "base": "~145 MB",
    "small": "~484 MB",
    "medium": "~1.5 GB",
    "large-v3": "~3.1 GB",
}


class WhisperError(RuntimeError):
    """Whisper cannot be used. ``code`` is what the log and the availability report show."""

    def __init__(self, code: str, message: str, detail: str = "") -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = detail


@dataclass(frozen=True)
class WhisperOptions:
    model: str = DEFAULT_MODEL
    #: "" means "detect the language from the audio", which is what a person who speaks more
    #: than one needs. A code here is a request; Whisper still reports what it heard.
    language: str = ""
    compute_type: str = COMPUTE_TYPE
    #: Threads for one inference. 0 leaves it to CTranslate2, which on a many-core box takes all
    #: of them — fine for a benchmark, not for an assistant that is also capturing audio and
    #: holding a conversation turn.
    threads: int = 4


def models_dir(data_dir: Path) -> Path:
    return Path(data_dir).joinpath(*MODEL_SUBPATH)


def shipped_models_dir() -> Path | None:
    """Weights that came *with the build*, as opposed to the ones this machine fetched.

    A portable bundle stages ``models\\whisper`` next to ``maximus-backend.exe``, because that is
    the one location Tauri's own resource layout guarantees: ``sidecar.rs`` resolves the sidecar
    to the shell's own folder, so the sidecar's folder travels wherever the app is unpacked, and
    a model staged anywhere else would have to be found by guessing where the user put the app.
    The data directory stays the writable one — that is where ``fetch-asr-model.py`` puts new
    sizes — and it is searched *first*, so a size the person fetched deliberately wins over the
    one that shipped.

    ``None`` when there is nothing to look at, which is the normal case in development: a venv
    run is not a bundle, and pretending otherwise would make the development machine report a
    shipped model it does not have.
    """
    configured = os.environ.get(MODEL_ENV, "").strip()
    if configured:
        root = Path(configured)
        return root if root.is_dir() else None
    # PyInstaller sets `sys.frozen`; `sys.executable` is then the sidecar exe itself rather than
    # an interpreter somewhere else on the machine.
    if not getattr(sys, "frozen", False):
        return None
    root = Path(sys.executable).resolve().parent.joinpath(*MODEL_SUBPATH)
    return root if root.is_dir() else None


def models_roots(data_dir: Path, shipped_dir: Path | None = None) -> tuple[Path, ...]:
    """Every directory that could hold the weights, in the order they are trusted.

    The data directory first: it is the one the person controls, and a size they fetched and
    named should beat whatever a bundle happened to carry. The shipped directory second.
    """
    roots = [models_dir(data_dir)]
    if shipped_dir is not None:
        roots.append(Path(shipped_dir))
    return tuple(roots)


def package_present() -> bool:
    """Whether the optional extra is installed, without importing it.

    ``find_spec`` looks the distribution up; it does not execute it. That distinction is the
    whole reason the startup probe can ask this question at all: importing ``faster_whisper``
    pulls in ctranslate2 and onnxruntime, which is the 245 MB of dependencies this extra adds,
    and paying that on every launch to answer "is it there" would be worse than the feature.
    The import still happens later, in :func:`load_model`, and a failure there is reported.
    """
    return find_spec("faster_whisper") is not None


def _has_weights(root: Path, model: str) -> bool:
    """One directory, asked the cache-layout question. Never downloads, never imports.

    The layout is Hugging Face's cache layout — ``models--Systran--faster-whisper-base`` with a
    ``snapshots`` entry whose files link into a content-addressed ``blobs`` directory — because
    that is what faster-whisper's ``download_root`` both writes and reads. Naming it here is a
    trade: the check is a directory walk instead of a one-level ``is_file``, and in exchange a
    build that has the weights starts offline without importing ``huggingface_hub``.

    A snapshot whose ``model.bin`` does not resolve counts as absent. A half-fetched download is
    not a model, and the error that follows names the command that finishes it.
    """
    snapshots = root / f"{CACHE_PREFIX}{model}" / "snapshots"
    if not snapshots.is_dir():
        return False
    return any(
        (entry / "model.bin").is_file() for entry in _children(snapshots) if entry.is_dir()
    )


def model_present(model: str, *, data_dir: Path, shipped_dir: Path | None = None) -> bool:
    """Whether the weights are already on this machine, in either place they could be."""
    return any(_has_weights(root, model) for root in models_roots(data_dir, shipped_dir))


def models_root(model: str, *, data_dir: Path, shipped_dir: Path | None = None) -> Path:
    """The directory to hand the loader, and the one an error message should name.

    The first root that actually holds the size. When none does, the data directory: it is the
    writable one, and it is the place ``fetch-asr-model.py`` would put the weights, so naming it
    in the complaint points at the directory the fix writes to.
    """
    roots = models_roots(data_dir, shipped_dir)
    for root in roots:
        if _has_weights(root, model):
            return root
    return roots[0]


@dataclass(frozen=True)
class ModelAvailability:
    """One size, asked the two questions that decide whether it can be used here.

    The two halves are kept apart because they have two different fixes and the person reading the
    settings panel needs to know which one they are being asked to perform. ``weights`` is a
    directory walk — a 1.5 GB download, or a folder copied onto a machine that has no ``uv`` on it.
    ``installed`` is about the build — a bundle packaged without ``-Whisper`` cannot use *any* size,
    however many weights sit beside it, and saying "not downloaded" about that would send someone to
    hunt for a file that is not the problem.

    ``note`` is the short sentence for a picker's option row; the long sentence with the command in
    it is :func:`fetch_hint`, and both live here so the panel, the log and the CLI cannot tell the
    same story three different ways.
    """

    name: str
    #: The approximate weight, as ``KNOWN_MODELS`` spells it — the number a person deciding about a
    #: download is actually deciding about.
    size: str
    weights: bool
    installed: bool
    #: ``weights and installed``: the only state in which choosing this size does anything.
    usable: bool

    @property
    def note(self) -> str:
        if self.usable:
            return "on this machine"
        if not self.installed:
            return (
                "not in this build, and no weights on disk"
                if not self.weights
                else "the weights are here; this build has no Whisper in it"
            )
        return f"not downloaded ({self.size})"


def inventory(*, data_dir: Path, shipped_dir: Path | None = None) -> tuple[ModelAvailability, ...]:
    """Every size the product knows, and whether *this* machine can use it.

    Asked once per report, in one directory walk per size, and never importing anything: the
    settings panel draws from this on every ``session.hello``, and the alternative — loading
    ``faster_whisper`` to find out whether ``faster_whisper`` is loadable — is the 245 MB of
    dependencies this extra adds, paid on a page render.

    The order is ``KNOWN_MODELS``' order, smallest first, because that is the order a person
    comparing sizes wants them in, and the panel is told to render the list it is handed.
    """
    installed = package_present()
    found: list[ModelAvailability] = []
    for name, size in KNOWN_MODELS.items():
        weights = model_present(name, data_dir=data_dir, shipped_dir=shipped_dir)
        found.append(
            ModelAvailability(
                name=name,
                size=size,
                weights=weights,
                installed=installed,
                usable=weights and installed,
            )
        )
    return tuple(found)


def fetch_hint(model: str, *, data_dir: Path, shipped_dir: Path | None = None) -> str:
    """How the weights for one size get here, phrased for the build that is asking.

    A development tree has ``uv`` and a fetch script, so the answer is a command to type. A frozen
    sidecar inside a portable bundle has neither — no interpreter, no script, and no business
    reaching a network by itself — so the answer there is the directory the weights have to be
    copied into, spelled out in full. Both spellings name the size and its approximate weight,
    because what is being decided is a download.

    The writable data directory is named first either way, which is also the order
    :func:`models_roots` searches: weights the person put there deliberately win over the ones a
    bundle happened to carry, and they survive replacing the bundle.
    """
    size = KNOWN_MODELS.get(model, "an unknown size")
    roots = models_roots(data_dir, shipped_dir)
    if getattr(sys, "frozen", False):
        named = " or ".join(str(root) for root in roots)
        return (
            f"copy a folder named {CACHE_PREFIX}{model} — with its `snapshots` inside — "
            f"into {named}"
        )
    return (
        "fetch them with: uv run --project backend python "
        f"scripts/fetch-asr-model.py {model} ({size})"
    )


def size_status(
    model: str, data_dir: Path | None, shipped_dir: Path | None = None
) -> tuple[bool, str]:
    """Can this size be used here, and if not, what is missing. Never downloads, never imports.

    Three separate reasons come back separately because they have three different fixes: the
    optional extra is not installed, the weights are not on disk, or the configured name is not a
    size the product knows. Collapsing them into "unavailable" would send someone looking for a
    microphone problem when the answer is a 145 MB file.

    Both places the weights can be are searched, and the complaint names both: a portable build that
    ships `base` and is asked for `small` needs to say which directory it looked in, or the person
    goes looking in the wrong one.

    The startup probe and the settings row both ask this one function, so the sentence a person
    reads in the panel before they restart is the sentence the log will print after they do.
    """
    if model not in KNOWN_MODELS:
        return False, f"{model!r} is not a size the product knows ({', '.join(KNOWN_MODELS)})"
    if data_dir is None:
        return False, "no data directory was given, so the weights cannot be looked for"
    if not package_present():
        # Two different machines, two different fixes. A development tree is missing an optional
        # extra and `uv sync` is the sentence. A portable bundle never had it — the build that made
        # this folder was run without `-Whisper`, and no command typed on the machine it was copied
        # to can install a package into a frozen executable.
        if getattr(sys, "frozen", False):
            return False, (
                "this bundle was packaged without the speech recogniser "
                "(build it with scripts/package.ps1 -Whisper)"
            )
        return False, "the whisper extra is not installed (uv sync --extra whisper)"
    if not model_present(model, data_dir=data_dir, shipped_dir=shipped_dir):
        searched = ", ".join(str(root) for root in models_roots(data_dir, shipped_dir))
        return False, (
            f"no weights for {model!r} under {searched} — "
            f"{fetch_hint(model, data_dir=data_dir, shipped_dir=shipped_dir)}"
        )
    return True, ""


def _children(directory: Path) -> list[Path]:
    try:
        return sorted(directory.iterdir())
    except OSError:
        return []


def to_float32(pcm: bytes) -> Any:
    """s16le bytes as the mono float32 array Whisper wants, scaled to -1.0..1.0.

    Deliberately not ``faster_whisper.decode_audio``. That helper opens a file or a buffer
    through PyAV, and PyAV 19 changed its ``open()`` signature in a way that breaks
    faster-whisper 1.2 outright (``metadata_errors`` is gone) — a pinned-old-PyAV product for a
    code path we do not need. Capture already hands over 16 kHz s16le, so the conversion is
    arithmetic, and the arithmetic is checked here rather than by a decoder.
    """
    import numpy  # imported here because numpy belongs to the extra, not to the core install

    values = samples(pcm)
    return numpy.asarray(values, dtype=numpy.float32) / FULL_SCALE


def load_model(
    options: WhisperOptions, *, data_dir: Path, shipped_dir: Path | None = None
) -> Any:
    """Build the CTranslate2 model. Raises :class:`WhisperError` rather than importing blindly.

    Kept separate from the client so a startup probe can warm it once and a benchmark can hold
    it, without either pretending the import is cheap: ctranslate2 alone is 63 MB of binary.
    """
    if options.model not in KNOWN_MODELS:
        raise WhisperError(
            "unknown_model",
            f"unknown Whisper model {options.model!r}; known: {', '.join(KNOWN_MODELS)}",
        )
    try:
        from faster_whisper import WhisperModel
    except ImportError as exc:
        if not package_present():
            raise WhisperError(
                "not_installed",
                "faster-whisper is not installed in this build's environment",
                detail="install the optional extra: uv sync --extra whisper",
            ) from exc
        # The distribution is on the path and the import still failed, which is a different
        # machine: a frozen bundle whose ctranslate2 DLL did not travel, a PyAV whose FFmpeg
        # DLLs sit in a sibling directory the bundle did not copy. Saying "not installed" about
        # that sends someone to run `uv sync` when the build is what is broken.
        raise WhisperError(
            "import_failed",
            f"faster-whisper is installed but could not be imported: {exc}",
            detail=(
                "a packaged build is missing a binary the extra depends on "
                "(ctranslate2, onnxruntime, av)"
            ),
        ) from exc

    roots = models_roots(data_dir, shipped_dir)
    if not model_present(options.model, data_dir=data_dir, shipped_dir=shipped_dir):
        searched = ", ".join(str(root) for root in roots)
        raise WhisperError(
            "model_absent",
            f"the Whisper weights for {options.model!r} are in none of: {searched}",
            detail=fetch_hint(options.model, data_dir=data_dir, shipped_dir=shipped_dir),
        )

    root = models_root(options.model, data_dir=data_dir, shipped_dir=shipped_dir)
    try:
        model = WhisperModel(
            options.model,
            device="cpu",
            compute_type=options.compute_type,
            cpu_threads=options.threads,
            download_root=str(root),
            local_files_only=True,
        )
    except Exception as exc:
        raise WhisperError("load_failed", f"could not load the Whisper model: {exc}") from exc
    log.info(
        "whisper: %s loaded on CPU (%s, %d thread(s)) from %s",
        options.model,
        options.compute_type,
        options.threads,
        root,
    )
    return model


class WhisperClient:
    """One recogniser, held open.

    Unlike the System.Speech client there is no process per utterance: the weights are 145 MB
    and loading them costs seconds, so the model is loaded once and reused. That trades away the
    thing the host design bought deliberately — a process can be killed, a thread cannot — and
    the cost is stated where it matters: :meth:`recognize` gives up at the timeout and reports
    ``asr_timeout`` while the inference runs to completion in **its own one-worker pool**. A
    voice segment that overruns therefore costs one late transcript, not a wedged pipeline: a
    segment spoken while that worker is still transcribing is refused by name (``asr_busy``)
    instead of starting a second ``transcribe()`` on the same model, and once the worker is
    free the next segment gets its recogniser again. (ADR-179 audit: the worker used to be
    borrowed from the loop's *default* executor — the pool every ``asyncio.to_thread`` in the
    backend runs on — so each timed-out utterance leaked a thread shared by the RAG probes,
    the embeds, the shell stop at quit and the about dials, and repeated utterances starved
    them all.)
    """

    def __init__(
        self,
        options: WhisperOptions,
        *,
        data_dir: Path,
        timeout_s: float = 20.0,
        model: Any = None,
        shipped_dir: Path | None = None,
    ) -> None:
        self._options = options
        self._data_dir = Path(data_dir)
        self._shipped_dir = Path(shipped_dir) if shipped_dir is not None else None
        self._timeout_s = timeout_s
        self._model = model
        self._lock = threading.Lock()
        # The one worker this client owns (ADR-179 audit). Borrowing the loop's default
        # executor made a Whisper timeout a theft from every other ``asyncio.to_thread``
        # user in the process, one thread per overrun; the pool is private, holds exactly
        # one thread, and :meth:`recognize` refuses a segment while it is in flight.
        self._worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="whisper")
        self._worker_busy = False
        self._run_started = False
        # The language is the one thing about a Whisper run that is not baked into the weights:
        # it is an argument to `transcribe`, so it can move while the model stays loaded. Held
        # here rather than read off `options` because `options` is frozen and describes the
        # client as it was built, which is a different sentence from what it will hear next.
        self._language = options.language

    @property
    def options(self) -> WhisperOptions:
        return self._options

    @property
    def language(self) -> str:
        """What the next segment will be recognised as: a code, or "" for per-segment detection."""
        return self._language

    def set_language(self, language: str) -> None:
        """Change the language the next segment is recognised in.

        No weights are reloaded, because none of them change: this is one argument on the next
        call. That is what makes `[voice].language` a live setting — someone picking French in
        the status bar has the next sentence recognised in French, without restarting the app.
        An empty string puts detection back on, which is what the language was pinned *away*
        from after two live utterances came back as an invented English sentence and as
        `'0.5℃ 0.5℃ 0.2℃ 0.5℉ 0.5℉'` with the language reported as `nn`.
        """
        language = language.strip()
        if language == self._language:
            return
        self._language = language
        log.info(
            "whisper: recognising %s from the next segment on",
            language or "whatever the audio says (detection is back on)",
        )

    def ensure_model(self) -> Any:
        """Load once. The lock is why two windows opening the microphone cannot load it twice."""
        with self._lock:
            if self._model is None:
                self._model = load_model(
                    self._options, data_dir=self._data_dir, shipped_dir=self._shipped_dir
                )
            return self._model

    def probe(self) -> AsrProbe:
        """What this engine is, for the availability report.

        The language is reported as ``und`` when detection is left on, because that is the
        honest answer: the engine can hear many languages and has not been told which one is
        coming. Someone who wants a single language sets ``[voice].language`` (or the advanced
        ``[voice].whisper_language`` when nobody is sitting at a chip to pick one).
        """
        self.ensure_model()
        name = f"whisper-{self._options.model}"
        return AsrProbe(language=self._language or "und", recognizer=name, installed=(name,))

    def recognize_sync(self, pcm: bytes, *, sample_rate: int = SAMPLE_RATE) -> Recognition:
        """Blocking recognition of one segment. Call from a worker thread, not the event loop.

        ``sample_rate`` is accepted for symmetry with the other client and ignored: the capture
        path only ever produces 16 kHz, which is also Whisper's own internal rate, so a different
        number here would be a bug upstream of this function rather than a case to handle.
        """
        try:
            model = self.ensure_model()
        except WhisperError as exc:
            return Recognition(ok=False, code=exc.code)

        audio = to_float32(pcm)
        started = time.perf_counter()
        try:
            segments, info = model.transcribe(
                audio,
                # The capture side already decided this audio is speech, through the shipped
                # VAD. Running Whisper's own voice-activity filter as well would add a second
                # opinion, and a second opinion that disagrees is a silent empty transcript.
                vad_filter=False,
                # The live value, not the one the client was built with: a person who picked a
                # language in the status bar has the sentence they say next recognised in it.
                language=self._language or None,
                beam_size=5,
            )
            heard = list(segments)
        except Exception as exc:
            # The recogniser's own failure is a result on this path, not a crash: the caller has
            # already committed to answering the person, and "the recogniser broke" is a better
            # answer than a pipeline thread that died.
            log.warning("whisper recognition failed: %s", exc)
            return Recognition(ok=False, code="recognise_failed")

        latency_ms = round((time.perf_counter() - started) * 1000)
        text = " ".join(segment.text.strip() for segment in heard).strip()
        if not text:
            # The same distinction the System.Speech host makes: hearing nothing about a segment
            # the VAD called speech is an answer, and it is not a failure.
            return Recognition(
                ok=False,
                code="no_match",
                language=getattr(info, "language", None),
                latency_ms=latency_ms,
            )

        return Recognition(
            ok=True,
            text=text,
            # exp(avg_logprob) is the model's own geometric-mean token probability — a number
            # Whisper produced, not a Maximus estimate. It is *not* on the same scale as the
            # System.Speech confidence the UI has been showing (0.54-0.69 measured), which is why
            # the transcript says which engine produced it.
            confidence=_mean_probability(heard),
            language=getattr(info, "language", None),
            phrases=len(heard),
            truncated=False,
            # Measured here, not reported by the engine: the System.Speech host times its own
            # recognise call, and there is no host to ask. This one includes the decode and
            # nothing else — no process spawn, which is where the other engine's time goes.
            latency_ms=latency_ms,
        )

    async def recognize(self, pcm: bytes, *, sample_rate: int = SAMPLE_RATE) -> Recognition:
        if self._worker_busy:
            # One inference at a time on one model (ADR-179 audit). The pipeline's busy-drop
            # keys on the *task*, which completes at the timeout - so without this gate the
            # next utterance's transcribe() ran concurrently with the hung one. The refusal
            # is named; it does not fail the mic.
            log.warning("whisper is still transcribing the previous segment; this one is refused")
            return Recognition(ok=False, code="asr_busy")
        loop = asyncio.get_running_loop()
        self._worker_busy = True
        self._run_started = False

        def _run() -> Recognition:
            self._run_started = True
            try:
                return self.recognize_sync(pcm, sample_rate=sample_rate)
            finally:
                # The ONLY general clear of the flag. Measured at this row's scratch probe
                # (scratch/adr179-c5-whisper-timing.py): ``wait_for`` releases at the
                # deadline while the worker is still inferring, so a callback that cleared
                # on the future's resolution used to reopen the gate mid-inference and let
                # the next segment queue - where the following timeout cancelled it before
                # it ever started, answering ``asr_timeout`` for a call that never reached
                # the model. The thread says when it is done.
                self._worker_busy = False

        future = loop.run_in_executor(self._worker, _run)

        def _release(_future: Any) -> None:
            # The narrow belt: a job cancelled while still QUEUED never runs, so no finally
            # exists to clear the flag. Safe only because the busy gate means a QUEUED job
            # is the ONLY shape a cancel can catch unstarted - a running job is caught by
            # ``_run_started`` and left to its finally.
            if future.cancelled() and not self._run_started:
                self._worker_busy = False

        future.add_done_callback(_release)
        try:
            return await asyncio.wait_for(future, timeout=self._timeout_s)
        except TimeoutError:
            log.warning(
                "whisper did not answer within %.1f s; the inference keeps running in its worker",
                self._timeout_s,
            )
            return Recognition(ok=False, code="asr_timeout")

    async def close(self) -> None:
        """Release the one worker this client owns.

        The pipeline's retire path already probes ``close`` on every recogniser it swaps
        (pipeline.py:863) and awaits it - before this row a Whisper client had no ``close``
        to probe, so every engine swap leaked its thread forever. ``wait=False`` is the
        measured shape, not a shortcut: the in-flight inference can outlive the await that
        gave up on it (that is what ``asr_timeout`` means), and an engine swap must not
        block on a hung transcription - the thread ends with its own inference, and the
        pool is closed to any new one.
        """
        self._worker.shutdown(wait=False, cancel_futures=True)


def self_test(
    options: WhisperOptions,
    *,
    data_dir: Path,
    shipped_dir: Path | None = None,
    duration_s: float = 1.0,
    model: Any = None,
) -> dict[str, Any]:
    """Load the engine and run one segment of digital silence; return a report, never raise.

    Why silence is a legitimate test signal: it is the only audio this can produce without a
    microphone, and it still exercises every part of the path a *packaged* build can get wrong —
    importing ctranslate2 out of a PyInstaller bundle, resolving the weights through the cache
    layout, running the inference. The expected answer is known in advance: the recogniser runs
    and says nothing. So ``ok`` here means "the engine ran", and the code that proves it is
    ``no_match`` — a bundle reporting ``not_installed`` or ``model_absent`` is missing something
    the packaging step was supposed to stage, which is exactly the question
    ``scripts/package.ps1 -Whisper`` asks after it finishes building.

    It is not a claim about accuracy. Nothing in here has ever heard a human voice; the accuracy
    numbers live in ``scripts/asr-bench.py``, which does. ``model`` is there for the same reason
    it is on the client: a caller that already holds a loaded model can ask the question again
    without paying the load, and a test can ask it of an engine that is not installed.
    """
    report: dict[str, Any] = {
        "model": options.model,
        "threads": options.threads,
        "compute_type": options.compute_type,
        "root": str(models_root(options.model, data_dir=data_dir, shipped_dir=shipped_dir)),
    }
    started = time.perf_counter()
    try:
        client = WhisperClient(
            options, data_dir=data_dir, shipped_dir=shipped_dir, model=model
        )
        client.ensure_model()
    except WhisperError as exc:
        return {**report, "ok": False, "code": exc.code, "detail": exc.detail or exc.message}
    if model is None:
        # Reported only when this call is what loaded it. A `load_ms` of 0 next to a model that
        # was handed in would be a number about nothing.
        report["load_ms"] = round((time.perf_counter() - started) * 1000)

    silence = b"\x00" * (SAMPLE_RATE * 2 * max(1, int(duration_s)))
    heard = client.recognize_sync(silence)
    report["latency_ms"] = heard.latency_ms
    report["code"] = heard.code or "silent"
    report["ok"] = heard.code in (None, "no_match")
    if not report["ok"]:
        report["detail"] = heard.code
    return report


def _mean_probability(segments: Sequence[Any]) -> float | None:
    """Geometric mean of the segments' mean token probability, or None if none reported one."""
    values = [getattr(segment, "avg_logprob", None) for segment in segments]
    usable = [v for v in values if isinstance(v, float)]
    if not usable:
        return None
    return math.exp(sum(usable) / len(usable))
