"""What this machine can actually do with audio, discovered at startup.

Nothing in here is assumed. Every capability Maximus advertises is the result of asking an
installed tool what it has: ffmpeg for capture devices, the synthesis host for voices, the
recogniser host for its language, and the endpoint mapper for which microphone the operating
system itself considers the default. Measured on the development machine, that answer is
"two microphones, two voices, one *installed* recogniser and that recogniser is fr-FR" — a set
of facts no configuration file should have to be told.

Whisper is asked about the same way, and the answer is a different kind of fact: it is not
installed by default, so the probe reports whether the optional extra and its weights are
present rather than assuming either. That is why this module distinguishes the recognisers a
machine *could* use from the one it *will* use — the two are only the same answer by
coincidence, and a UI that showed the second whenever it could guess the first would be
advertising a microphone that cannot answer.

Which installed recogniser answers is asked about too, not inherited. A Windows desktop
recogniser speaks exactly one language, and the host used to take the first one SAPI registered:
on a machine with two installed, the configuration named one and a different one did the work.
The probe now passes the configured language down and reports back whether any installed
recogniser speaks it, and says so as a problem line when none does — because a fluent-looking
transcript in the wrong language reads to a person as a broken microphone.

The two HTTP engines (`tts_engine = "openai"`, `asr_engine = "openai"`) are asked about
differently, because there is nothing local to ask: an address in the configuration is the
whole of what this probe can prove about them. That is why they are named as the chosen
engine only when an address was given, why a missing address is a problem line rather than a
guessed endpoint, and why `voices` below stays the locally enumerated list — an HTTP
engine's voice names cannot be enumerated without spending a request, and a picker built
from invented names is the guessing this module exists to prevent.

The default microphone is asked for rather than inferred, and the two enumerations disagree
in the way that makes the question worth asking: ffmpeg lists "Microphone (USB 2.0 Camera)"
first and "Microphone (NVIDIA Broadcast)" second, Windows lists them the other way round, and
the device Windows calls the default is the camera. Taking ffmpeg's first entry would have
been right here by luck, and wrong the moment the user picked the other one in Settings.

A machine with no recogniser gets no microphone in the UI rather than a microphone that does
nothing. That is the whole point of the module: a control which silently fails is the failure
mode the rest of this build exists to prevent, and "we tried and the tool was not there" is
an answer the user can act on.
"""

from __future__ import annotations

import json
import logging
import subprocess
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .capture import ffmpeg_origin, find_ffmpeg, list_devices, resolve_device
from .hostproc import find_shell, host_path
from .tts_piper import (
    # Aliased because ``inventory``, ``package_present`` and ``shipped_models_dir`` already mean
    # the Whisper halves in this file, and a probe that asks two engines the same question with the
    # same unqualified name is a probe that will answer the wrong one quietly.
    KNOWN_VOICES as PIPER_KNOWN_VOICES,
)
from .tts_piper import (
    discover as piper_discover,
)
from .tts_piper import (
    fetch_hint as piper_fetch_hint,
)
from .tts_piper import (
    inventory as piper_inventory,
)
from .tts_piper import (
    models_roots as piper_models_roots,
)
from .tts_piper import (
    shipped_models_dir as piper_shipped_models_dir,
)
from .tts_piper import (
    voice_status as piper_voice_status,
)
from .whisper import (
    DEFAULT_MODEL,
    inventory,
    package_present,
    shipped_models_dir,
    size_status,
)

log = logging.getLogger("maximus.voice.availability")

#: Each host probe is a PowerShell start, which is a few hundred milliseconds. Run together,
#: the whole probe costs about as much as one of them.
_PROBE_TIMEOUT_S = 20.0


def match_locale(locales: Mapping[str, str], language: str) -> str | None:
    """The voice in ``locales`` that speaks ``language``, or ``None`` when none of them does.

    The whole report's one place that turns a language into a voice name, and it takes the map
    rather than an engine because both engines have one and the matching is the same: SAPI's
    ``fr-FR`` and a Piper voice card's ``fr_FR`` — normalised to ``fr-FR`` by
    :func:`tts_piper.locale_of` — are the same shape by the time they get here, so a language
    picks a voice the same way under either. Prefix matching is deliberate: ``fr`` has to match
    ``fr-FR``, and a bare ``fr`` matching a hypothetical ``fr-CA`` is the correct answer rather
    than a bug, because the person asked for French.

    Discovery order wins on a tie, which is what makes the answer stable: the probe lists voices
    in name order, so "the French voice" is the same one every time unless someone renames a file.
    """
    if not language:
        return None
    wanted = language.strip().lower()
    if not wanted:
        return None
    for name, locale in locales.items():
        code = locale.strip().lower()
        if code == wanted or code.split("-")[0] == wanted:
            return name
    return None


@dataclass(frozen=True)
class VoiceAvailability:
    #: The shell the hosts run in, resolved by ``find_shell``. Kept here so the clients that
    #: run later use the same answer the probe used, rather than searching again.
    shell: str | None = None
    ffmpeg: str | None = None
    #: Which of the three places that path came from: ``configured`` (``[voice].ffmpeg_path``),
    #: ``bundled`` (the copy the build staged in ``tools\ffmpeg``), ``path`` (``PATH``), or ``""``
    #: when nothing was found. Carried because a bundle that ships its own copy makes a bare path
    #: ambiguous — "is this the ffmpeg I installed, or the one that came with the folder" is a
    #: question the person is entitled to ask, and only the probe knows the answer.
    ffmpeg_source: str = ""
    devices: tuple[str, ...] = ()
    #: The microphone the operating system itself calls the default, by the name Windows
    #: gives it — which is not necessarily spelled like ffmpeg's name for the same device.
    #: ``None`` means the machine was asked and did not answer, which is different from "the
    #: user has no default" only in that both end with the pipeline choosing knowingly.
    default_capture: str | None = None
    #: Which Windows role answered for it: ``console`` is the one the Settings page calls
    #: Default, ``multimedia`` and ``communications`` are the ones an application can get
    #: instead when the machine routes them elsewhere.
    default_capture_role: str | None = None
    #: Every active capture endpoint as Windows names it. Kept because it is the only way to
    #: tell "the default is a device ffmpeg cannot open" from "the default does not exist".
    capture_endpoints: tuple[str, ...] = ()
    voices: tuple[str, ...] = ()
    default_voice: str | None = None
    #: Every voice name mapped to the locale SAPI records for it — ``fr-FR``, ``en-US``. Asked
    #: for rather than read off the name, because a language picker has to be built from what
    #: this machine can actually speak, and because matching a synthesis voice to a language by
    #: its *name* is the guessing this whole module exists to avoid. An empty map means the host
    #: did not report locales, which is the old host: the picker then offers no languages it
    #: cannot prove, rather than a hard-coded list.
    voice_locales: Mapping[str, str] = field(default_factory=dict)
    #: Which engine will speak: ``system``, ``openai:<model>`` (or plain ``openai`` when no
    #: model is configured), ``none``, or ``None`` when the report was built by hand. Kept
    #: separate from ``voices`` on purpose, for the same reason ``asr_engine`` is kept separate
    #: from ``asr_recognizer``: an HTTP engine needs nothing installed locally, so a machine
    #: with no SAPI voices at all can still have a working speaker — and the voice names that
    #: engine would accept are not something this probe can enumerate without spending a
    #: request, so ``voices`` stays the locally enumerated list rather than a guess.
    tts_engine: str | None = None
    asr_language: str | None = None
    asr_recognizer: str | None = None
    #: Which recogniser the pipeline *will use*: ``system:<id>``, ``whisper:<size>`` or None.
    #: Kept separate from the two above on purpose — what a machine has installed and what this
    #: build will do with it are different facts, and fusing them is how a panel ends up
    #: describing a recogniser that is not going to answer (the same rule ADR-031 states for
    #: ``enabled`` and ``schedule`` on the dream panel).
    asr_engine: str | None = None
    #: Every recogniser this machine could offer, installed or fetched, e.g.
    #: ``("system:MS-1036-80-DESK", "whisper:base")``. Reported even when one of them is not
    #: selected, because "why is it not using Whisper" is answerable only if the report says
    #: Whisper is there and was not chosen.
    asr_candidates: tuple[str, ...] = ()
    #: Every recogniser this machine has installed, as SAPI names it, and the culture the host
    #: decoded for each (``{"MS-1036-80-DESK": "fr-FR"}``). Carried because "why did it turn my
    #: French into noise" is only answerable if the report can name what else was on the machine.
    asr_installed: tuple[str, ...] = ()
    asr_installed_cultures: Mapping[str, str] = field(default_factory=dict)
    #: The language the configuration asked for, and whether an installed recogniser speaks it.
    #: ``asr_matched`` is False when the answer was "none of them, so here is the default one" —
    #: a fact the user can act on, unlike a poor transcript.
    asr_requested_language: str = ""
    asr_matched: bool = True
    #: Every Whisper size the product knows, mapped to whether this machine can use it —
    #: ``{"tiny": "on this machine", "base": "on this machine",``
    #: ``"medium": "not downloaded (~1.5 GB)"}``.
    #: All of them, including the ones nobody has fetched, because the settings panel and the CLI
    #: both have to answer "could I use the bigger one" without inventing the list themselves, and a
    #: list written into either of those places is a list that can disagree with the loader.
    #: ``{}`` means the report was built by hand rather than by the probe.
    whisper_sizes: Mapping[str, str] = field(default_factory=dict)
    #: Weights that came with the build rather than with this machine — a portable bundle's
    #: ``maximus-backend\models\whisper``. Carried on the report for the same reason ``shell`` is:
    #: the pipeline that loads the model later must load the one this probe certified, not
    #: re-derive the location and risk a different answer. ``None`` means "this build ships
    #: nothing", which is the development case.
    whisper_shipped_dir: Path | None = None
    # ------------------------------------------------------------------ the Piper half
    #: Every Piper voice found on this machine, by the name its file carries
    #: (``fr_FR-siwis-medium``). Kept apart from ``voices`` rather than merged into it: ``voices``
    #: is what System.Speech registered, and a list that mixed "Microsoft Hortense Desktop" with
    #: "en_US-lessac-medium" could only be used by an engine that understood both namespaces, which
    #: neither does.
    piper_voices: tuple[str, ...] = ()
    #: Each Piper voice mapped to the locale *its own model card* records for it — read from
    #: ``<voice>.onnx.json``'s ``language.code``, not guessed from the file name, and translated
    #: from ``fr_FR`` to ``fr-FR`` so it is the same shape as a SAPI locale and the same prefix
    #: match works on both.
    piper_locales: Mapping[str, str] = field(default_factory=dict)
    #: The voice this build will speak with when the configured language names none: the one that
    #: matches the language if there is one, otherwise the first found. ``None`` when there are no
    #: voices at all, which is a different answer from "there is a machine default".
    piper_default_voice: str | None = None
    #: Each voice name mapped to the exact file it was read from. Carried rather than re-derived
    #: for the same reason ``whisper_shipped_dir`` is: the engine that loads a voice later has to
    #: load the one this probe certified, and the two directories a voice can come from — the data
    #: directory and a bundle's own — mean "join the name onto a directory" can pick a different
    #: file than the one that was just listed.
    piper_paths: Mapping[str, str] = field(default_factory=dict)
    #: Every voice the product names, mapped to whether this machine can use it —
    #: ``{"fr_FR-siwis-medium": "on this machine",``
    #: ``"en_US-lessac-medium": "not downloaded (~63 MB)"}``.
    #: All of them, including the ones nobody fetched, for the same reason ``whisper_sizes`` lists
    #: all of them: the panel and the CLI must answer "could I use the other one" without keeping
    #: their own list to compare against.
    piper_status: Mapping[str, str] = field(default_factory=dict)
    #: Why there is no Piper voice this build can speak, or ``""`` when there is one. Computed
    #: whatever the configured engine is, and read by two places that must not disagree: the
    #: startup problem line, and the sentence the pipeline says when asked to speak and cannot.
    #: One string for one fact — a second phrasing of the same missing thing is how a person ends
    #: up told to run a command that was not the problem.
    piper_missing: str = ""
    #: Human-readable, one entry per thing that is missing. Shown in diagnostics rather than
    #: only left in the log, because "why is there no microphone button" is a question the UI
    #: should be able to answer.
    problems: tuple[str, ...] = ()

    @property
    def capture_ok(self) -> bool:
        return self.ffmpeg is not None and bool(self.devices)

    @property
    def asr_ok(self) -> bool:
        """Whether speech input can answer at all.

        Three cases, and the middle one is the reason the rule is not just "an engine is set":

        * an engine was chosen — speech input works, by definition;
        * no engine was chosen but candidates were found — the probe ran, saw a recogniser and
          decided not to use it, which happens when the person sets ``asr_engine = "none"`` or
          asks for an engine that is not installed. A microphone would be a fake control;
        * neither, which is a :class:`VoiceAvailability` built by hand rather than by the probe.
          Those fixtures name a recogniser and no engine, and calling them machines with no
          speech input would be a lie about the fixture rather than a fact about a product.
        """
        if self.asr_engine is not None:
            return True
        if self.asr_candidates:
            return False
        return bool(self.asr_language) and self.asr_language != "unknown"

    @property
    def tts_ok(self) -> bool:
        """Whether speech output can answer at all.

        ``openai`` answers True on the probe's word alone: the probe names that engine only
        when an address was configured, and an HTTP endpoint needs nothing installed locally —
        which is the case of a machine with no SAPI voices that still has a working speaker.
        ``none`` answers False whatever the machine has, because a control that speaks nothing
        is the fake this module exists to prevent. ``piper`` asks the same question as ``system``
        — are there any voices — of a different list: a Piper engine needs a voice file on disk
        and the extra in the build, and neither is something System.Speech's answer can speak for.
        Everything else, including a report built by hand, is the old question: did the synthesis
        host name any voices.
        """
        if self.tts_engine == "none":
            return False
        if self.tts_engine is not None and self.tts_engine.startswith("openai"):
            return True
        if self.tts_engine is not None and self.tts_engine.startswith("piper"):
            return bool(self.piper_voices)
        return bool(self.voices)

    @property
    def default_capture_device(self) -> str | None:
        """The OS default, but only when ffmpeg can actually open it.

        Windows and dshow name the same hardware differently often enough that this is a
        lookup and not a given, and the lookup is case- and spacing-insensitive
        (``capture.normalise_device``). Returning ``None`` when nothing matches is what lets
        the pipeline fall back to a listed device and say which one it picked.
        """
        if self.default_capture is None:
            return None
        return resolve_device(self.default_capture, self.devices)

    def locales_for(self, engine: str | None = None) -> Mapping[str, str]:
        """The voice-name-to-locale map of the engine that will actually speak.

        Two engines, two namespaces, and one language picker. Asking which engine is answering is
        what keeps the picker honest after a live settings patch moves the next sentence from
        System.Speech to Piper: the report was built once at startup, so the caller — the pipeline,
        which is the thing that just moved — names the engine it is about to speak with rather than
        trusting the startup answer to still be true.

        ``engine=None`` means "the one this report was built for", which is what a report read
        straight off the probe wants and what every existing caller means.
        """
        chosen = engine if engine is not None else (self.tts_engine or "system")
        if chosen.startswith("piper"):
            return self.piper_locales
        return self.voice_locales

    def voice_for(self, language: str, engine: str | None = None) -> str | None:
        """The discovered voice that speaks ``language``, or ``None`` when none of them does.

        Matched on the locale the engine reported for the voice — SAPI's, or the ``language.code``
        inside the voice's own model card — and never on its name: ``fr`` matches ``fr-FR``, and a
        bare ``fr`` also matches a hypothetical ``fr-CA``. Returning ``None`` is the honest answer
        and the caller's decision — falling back to the machine's default voice is reasonable,
        pretending the default speaks the requested language is not.
        """
        return match_locale(self.locales_for(engine), language)

    def default_voice_for(self, engine: str | None = None) -> str | None:
        """The voice that speaks when the language names none, for the engine that is answering."""
        chosen = engine if engine is not None else (self.tts_engine or "system")
        if chosen.startswith("piper"):
            return self.piper_default_voice
        return self.default_voice

    def spoken_languages(self, engine: str | None = None) -> tuple[str, ...]:
        """The languages this machine can speak, as short codes, in discovery order.

        Derived from the voices the answering engine actually has. A picker built from this list
        cannot offer a language the machine will refuse to pronounce — which is a different list per
        engine, and the whole reason the engine is an argument: a machine with one French SAPI voice
        and two Piper voices in two languages can genuinely speak two languages under one engine and
        one under the other.
        """
        seen: list[str] = []
        for locale in self.locales_for(engine).values():
            code = locale.strip().split("-")[0].lower()
            if code and code not in seen:
                seen.append(code)
        return tuple(seen)

    def capabilities(self) -> tuple[str, ...]:
        """Wire capability strings — only for what was actually found.

        The UI renders features, not guesses (``session.hello``), so a capability here is a
        promise that the corresponding control will do something.
        """
        found: list[str] = []
        if self.tts_ok:
            found.append("voice.tts")
        if self.asr_ok:
            found.append("voice.asr")
        if self.capture_ok:
            found.append("voice.capture")
        return tuple(found)

    def describe(self) -> dict[str, Any]:
        return {
            "shell": self.shell,
            "ffmpeg": self.ffmpeg,
            "ffmpeg_source": self.ffmpeg_source,
            "devices": list(self.devices),
            "default_capture": self.default_capture,
            "default_capture_role": self.default_capture_role,
            "default_capture_usable": self.default_capture_device,
            "capture_endpoints": list(self.capture_endpoints),
            "voices": list(self.voices),
            "voice_locales": dict(self.voice_locales),
            "spoken_languages": list(self.spoken_languages()),
            "default_voice": self.default_voice,
            "tts_engine": self.tts_engine,
            "asr_language": self.asr_language,
            "asr_recognizer": self.asr_recognizer,
            "asr_engine": self.asr_engine,
            "asr_candidates": list(self.asr_candidates),
            "asr_installed": list(self.asr_installed),
            "asr_installed_cultures": dict(self.asr_installed_cultures),
            "asr_requested_language": self.asr_requested_language,
            "asr_matched": self.asr_matched,
            "whisper_sizes": dict(self.whisper_sizes),
            "whisper_shipped_dir": (
                str(self.whisper_shipped_dir) if self.whisper_shipped_dir else None
            ),
            "piper_voices": list(self.piper_voices),
            "piper_locales": dict(self.piper_locales),
            "piper_default_voice": self.piper_default_voice,
            "piper_paths": dict(self.piper_paths),
            "piper_status": dict(self.piper_status),
            "piper_missing": self.piper_missing,
            "problems": list(self.problems),
        }


def _run_probe(shell: str, script: str, args: tuple[str, ...]) -> dict[str, Any]:
    """One host in probe mode. Returns the JSON it printed, or an empty dict."""
    try:
        process = subprocess.run(
            [
                shell,
                "-NoProfile",
                "-NonInteractive",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                str(host_path(script)),
                *args,
            ],
            capture_output=True,
            timeout=_PROBE_TIMEOUT_S,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        log.warning("voice probe %s failed to run: %s", script, exc)
        return {}

    text = process.stdout.decode("utf-8", errors="replace")
    for line in reversed(text.splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                parsed = json.loads(line)
            except ValueError:
                continue
            if isinstance(parsed, Mapping):
                return dict(parsed)
    log.warning("voice probe %s printed no JSON (exit %s)", script, process.returncode)
    return {}


def probe(
    *,
    ffmpeg_path: str = "",
    shell_path: str = "",
    asr_engine: str = "auto",
    #: The conversation language, handed to the recogniser host so it can pick the installed
    #: recogniser that speaks it. Empty means "no preference" — the machine's own default.
    language: str = "",
    whisper_model: str = DEFAULT_MODEL,
    data_dir: Path | None = None,
    shipped_dir: Path | None = None,
    tts_engine: str = "system",
    tts_base_url: str = "",
    tts_model: str = "",
    asr_base_url: str = "",
    asr_model: str = "whisper-1",
) -> VoiceAvailability:
    """Ask the machine. Synchronous, and deliberately run before anything is advertised.

    The probes run in parallel because each is a process start; sequentially the startup cost
    would be a multiple of the wait for no additional information. Measured: the default-input
    host costs about 600 ms of that, most of it the C# compile it does once per run, against a
    20 s cap.

    Whisper is *not* loaded here. Checking that its weights exist is a directory walk; loading
    them costs 4.5 s cold and 0.6 s warm (measured, `base`, int8) and would be paid on every
    launch, including the launches where speech input is never used. The model is loaded by the
    first segment that needs it, and :meth:`WhisperClient.probe` is there for anyone who wants
    the loaded answer instead of the available one.

    ``shipped_dir=None`` means "ask the build where its own weights are", which is what a
    packaged sidecar wants and what nothing else has. Passing a path is how a test says "this
    bundle carries `base`" without pretending to be a frozen executable.
    """
    shell = find_shell(shell_path)
    ffmpeg = find_ffmpeg(ffmpeg_path)
    # Asked of the same two values the finder used, so the report cannot name a source the search
    # did not consult. A bundle that carries its own copy now answers `bundled` on a machine that
    # also has ffmpeg installed, and the path alone would not say which of the two won.
    ffmpeg_source = ffmpeg_origin(ffmpeg, ffmpeg_path)
    problems: list[str] = []

    if shell is None:
        problems.append(
            "powershell.exe was not found, so speech recognition and synthesis are unavailable"
        )
    if ffmpeg is None:
        problems.append("ffmpeg was not found, so microphone capture is unavailable")

    with ThreadPoolExecutor(max_workers=4, thread_name_prefix="maximus-voice-probe") as pool:
        device_job = pool.submit(list_devices, ffmpeg) if ffmpeg else None
        # System.Speech is enumerated whatever the configured engine is, including under Piper.
        # It costs nothing in wall-clock time — every host here runs at once — and the answer is
        # what makes a live settings patch from Piper to ``system`` work on the next sentence
        # without a restart: the report is built once at startup, so an engine the person can
        # switch *to* has to already be described in it.
        tts_job = pool.submit(_run_probe, shell, "tts-host.ps1", ("-ProbeOnly",)) if shell else None
        # The language goes to the host as an argument rather than being applied afterwards,
        # because the choice of recogniser is the host's to make: it is the only thing that can
        # see what SAPI registered.
        asr_args: tuple[str, ...] = ("-ProbeOnly",)
        if language.strip():
            asr_args = ("-ProbeOnly", "-Language", language.strip())
        asr_job = pool.submit(_run_probe, shell, "asr-host.ps1", asr_args) if shell else None
        default_job = (
            pool.submit(_run_probe, shell, "default-input-host.ps1", ()) if shell else None
        )

        devices, failure = device_job.result() if device_job else ((), None)
        tts = tts_job.result() if tts_job else {}
        asr = asr_job.result() if asr_job else {}
        default_input = default_job.result() if default_job else {}

    if failure is not None:
        problems.append(f"no capture devices ({failure.code}: {failure.detail})")
    elif not devices:
        problems.append("ffmpeg reported no audio capture devices")

    if tts.get("ok"):
        voices = tuple(str(name) for name in tts.get("voices", ()))
        default_voice = str(tts.get("default") or "") or None
        locales = {str(name): str(code) for name, code in (tts.get("locales") or {}).items()}
    else:
        voices, default_voice, locales = (), None, {}
        # Only a complaint when the local voices are what will be used. On an HTTP engine a
        # machine with no SAPI voices is not broken — it is the configuration working — and a
        # problem line about voices nobody needs is noise that hides the lines that matter.
        if shell is not None and tts_engine == "system":
            problems.append(f"no speech voices ({tts.get('code', 'unknown')})")

    # Piper's voices are a directory walk, not a process: no shell start, no import, no weights
    # loaded. It is asked whatever the configured engine is, for the same reason the recogniser
    # hosts are asked about everything installed rather than only about the chosen one — a live
    # patch to ``tts_engine`` moves the next sentence to an engine whose voices this report has to
    # already be able to name, or the panel offers a language the new engine cannot pronounce.
    piper_shipped = piper_shipped_models_dir()
    piper_found: list[tuple[str, str]] = []
    piper_paths: dict[str, str] = {}
    piper_roots: tuple[Path, ...] = ()
    if data_dir is not None:
        piper_roots = piper_models_roots(data_dir, piper_shipped)
        for root in piper_roots:
            for name, locale in piper_discover(root):
                # First root wins, which is the data directory: a voice the person fetched on
                # purpose beats one a bundle happened to carry, and the path recorded is the one
                # that will be opened.
                if name not in piper_paths:
                    piper_paths[name] = str(root / f"{name}.onnx")
                    piper_found.append((name, locale))
    piper_voices = tuple(name for name, _ in piper_found)
    piper_locales = {name: locale for name, locale in piper_found}
    # The voice to speak with when the configuration names none by hand. The configured language
    # first, because that is the voice the person would have picked if the picker were open; then
    # the first found, because "there is a voice and it is this one" is a better sentence than
    # silence — and unlike System.Speech there is no machine-wide default to fall back to, because
    # a Piper voice exists only in a directory this product chose.
    piper_default = match_locale(piper_locales, language)
    if piper_default is None and piper_voices:
        piper_default = piper_voices[0]
    # The product's own list, each entry asked the two questions that decide whether it can be
    # used *here* — the weights on disk and the extra in the build. Reported alongside the
    # discovered list above rather than instead of it, for the reason ``whisper_sizes`` is: the
    # settings panel has to answer "could I use the other voice" without holding its own list, and
    # a voice someone dropped in by hand still speaks, so it is discovered too.
    piper_status = {
        item.name: item.note
        for item in (
            piper_inventory(data_dir=data_dir, shipped_dir=piper_shipped)
            if data_dir is not None
            else ()
        )
    }
    # Can the voice this machine would pick actually be spoken here, and if not, what is missing.
    # Asked whatever the configured engine is, because the answer is a machine fact and not an
    # engine choice: a live patch to ``tts_engine`` has to find it already written down, in the
    # words the startup report used. The two halves come apart on purpose — the extra in the build
    # and the file on disk are fixed by different commands on different machines, and the second
    # answer names the command that fetches it.
    # Asked as ``data_dir is None`` rather than as ``not piper_roots``: the two are the same
    # condition — ``models_roots`` always returns at least the data directory — and naming the
    # first is what lets the hint below be handed a directory the checker can see.
    if data_dir is None:
        piper_usable, piper_missing = False, (
            "no data directory was given, so the voices cannot be looked for"
        )
    elif piper_default is None:
        searched = ", ".join(str(root) for root in piper_roots)
        expected = ", ".join(PIPER_KNOWN_VOICES)
        piper_usable = False
        # The fix in the same sentence as the fact. This is the string a person reads at startup,
        # next to a settings panel that still shows a Piper they cannot use, and the two machines
        # that can produce it need different sentences: a source tree is told to run the fetch
        # script, a portable bundle is told which folder to copy the pair into.
        piper_missing = (
            f"no voice found under {searched} (expected {expected}) — "
            f"{piper_fetch_hint(data_dir=data_dir, shipped_dir=piper_shipped)}"
        )
    else:
        piper_usable, piper_missing = piper_voice_status(piper_default, data_dir, piper_shipped)

    # Which engine will speak. Like the recogniser answer below, this separates what the
    # machine has from what the configuration asks for, and the HTTP case is the one where the
    # machine has nothing to be asked about: an address is the whole of what this probe can
    # prove. The address arrives *resolved* — ``__main__`` hands over
    # ``config.resolved_tts_base_url``, because the pipeline will ask that address and the
    # probe has to be describing the same one — so an empty string here means the field is
    # empty *and* the engine has no default, which is the only case worth a problem line.
    tts_choice: str | None = None
    if tts_engine == "none":
        problems.append('speech output is switched off ([voice].tts_engine = "none")')
    elif tts_engine == "openai":
        if tts_base_url.strip():
            tts_choice = f"openai:{tts_model}" if tts_model.strip() else "openai"
        else:
            problems.append(
                "speech output is set to an HTTP engine, but there is no address to ask: "
                "[voice].tts_base_url is empty and this engine has no default"
            )
    elif tts_engine == "piper":
        # Named only when there is a voice to name. Nothing here falls back to System.Speech: the
        # person asked for Piper, and sound coming out of a different engine than the one the
        # settings panel shows is the kind of surprise this report exists to make impossible.
        if piper_usable:
            tts_choice = f"piper:{piper_default}"
        else:
            problems.append(f"speech output is set to Piper, but it cannot speak: {piper_missing}")
    elif voices:
        tts_choice = "system"

    if asr.get("ok"):
        system_language = str(asr.get("language") or "unknown")
        recognizer = str(asr.get("id") or "")
        installed_recognisers = tuple(str(name) for name in asr.get("installed", ()))
        installed_cultures = {
            str(name): str(code) for name, code in (asr.get("cultures") or {}).items()
        }
        requested_language = str(asr.get("requested_language") or language.strip())
        # An older host prints no `matched` field, and "no field" is not "no match".
        matched = bool(asr.get("matched", True))
    else:
        system_language, recognizer = None, ""
        installed_recognisers, installed_cultures = (), {}
        requested_language, matched = language.strip(), True
        if shell is not None:
            problems.append(f"no speech recogniser ({asr.get('code', 'unknown')})")

    # Which recogniser will answer. `auto` prefers Whisper because that is what the measurement
    # says: 92% of content words against the installed recogniser's 42% on this machine's own
    # synthesised sentences, and 0% of the English ones (scripts/asr-bench.py). It is a
    # preference about *this* machine, which is why it is a configuration value and not a rule.
    if shipped_dir is None:
        shipped_dir = shipped_models_dir()
    whisper_ok, whisper_why = size_status(whisper_model, data_dir, shipped_dir)
    # Every size, not only the configured one. The panel that offers the pick and the CLI that
    # reports this machine both answer "could I use a different size" from this map, and neither of
    # them may keep its own list of sizes to compare against.
    sizes = inventory(data_dir=data_dir, shipped_dir=shipped_dir) if data_dir is not None else ()
    candidates: list[str] = []
    if system_language:
        candidates.append(f"system:{recognizer or 'unknown'}")
    if whisper_ok:
        candidates.append(f"whisper:{whisper_model}")

    engine: str | None = None
    if asr_engine == "none":
        problems.append('speech input is switched off ([voice].asr_engine = "none")')
    elif asr_engine == "whisper":
        if whisper_ok:
            engine = f"whisper:{whisper_model}"
        else:
            problems.append(f"Whisper was asked for and cannot be used: {whisper_why}")
    elif asr_engine == "system":
        if system_language:
            engine = f"system:{recognizer or 'unknown'}"
    elif asr_engine == "openai":
        # Spelled like the other engines — one word and the model behind a colon — because the
        # UI prints this string and a panel that shows ``whisper:base`` next to ``openai`` at
        # ``http://…`` would be two spellings for one question.
        if asr_base_url.strip():
            engine = f"openai:{asr_model}"
            candidates.append(f"openai:{asr_model}")
        else:
            problems.append(
                "speech input is set to an HTTP engine, but there is no address to ask: "
                "[voice].asr_base_url is empty and this engine has no default"
            )
    else:
        if whisper_ok:
            engine = f"whisper:{whisper_model}"
        elif system_language:
            engine = f"system:{recognizer or 'unknown'}"
        if engine and whisper_why and not whisper_ok and package_present():
            # The extra is installed and the weights are not: a half-finished setup, which the
            # person should hear about. A machine that never installed the extra at all is the
            # default configuration and gets no problem line.
            problems.append(f"Whisper was not used: {whisper_why}")

    # The language pin reaching a recogniser that cannot honour it is said out loud, because it
    # looks like a quality problem and is a configuration one. Measured 2026-10-19: an English
    # sentence handed to this machine's only desktop recogniser (fr-FR) came back as "On est en
    # voie de la Grèce week-end générale le Guern" at 0.16 confidence — a confident-looking
    # transcript of nothing. The same shape happens to a French speaker on an English Windows,
    # which is what a portable bundle meets on a machine that was not built here.
    if (
        system_language
        and requested_language
        and not matched
        and engine is not None
        and engine.startswith("system:")
    ):
        alternatives = ", ".join(
            f"{name} ({installed_cultures.get(name) or 'culture unknown'})"
            for name in (installed_recognisers or (recognizer,))
            if name
        )
        problems.append(
            f"the conversation language is {requested_language!r} and no recogniser installed on "
            f"this machine speaks it (installed: {alternatives or 'none named'}); speech input "
            f"will hear {system_language!r}. Either install that language's speech pack, set "
            f"[voice].language to {system_language.split('-')[0].lower()!r}, or build the bundle "
            f"with the multilingual recogniser (scripts/package.ps1 -Whisper)"
        )

    # The language the UI shows before anyone has spoken, and it is a fact about the *machine*:
    # System.Speech has one installed recogniser culture to name, and Whisper has none — not when
    # detection is on, and not when a language is pinned either, because a pinned language is a
    # preference the person set, not something this probe discovered by asking Windows. Inventing
    # one here would be the kind of guess this module exists to avoid. What the conversation is
    # pinned to rides on the voice status frame instead, as ``speech_language``, and the transcript
    # carries the language the engine actually heard.
    machine_language = system_language
    if engine is not None and engine.startswith(("whisper:", "openai")):
        # Neither engine has a machine language to name: Whisper detects per segment, and an
        # HTTP endpoint's language is whatever the remote model says, not something this probe
        # discovered by asking Windows.
        machine_language = None

    # The default microphone, and the one case where knowing it is not enough: Windows can
    # call a device the default while dshow cannot open it, and that is worth telling the user
    # rather than silently capturing something else.
    default_capture: str | None = None
    default_capture_role: str | None = None
    capture_endpoints: tuple[str, ...] = ()
    if default_input.get("ok"):
        default_capture = str(default_input.get("default") or "") or None
        default_capture_role = str(default_input.get("role") or "") or None
        capture_endpoints = tuple(str(name) for name in default_input.get("endpoints", ()))
    elif shell is not None:
        code = default_input.get("code", "unknown")
        detail = str(default_input.get("detail") or "") or "the host printed nothing"
        problems.append(f"no default capture device reported ({code}: {detail})")

    if devices and default_capture and resolve_device(default_capture, devices) is None:
        problems.append(
            f"the Windows default microphone is {default_capture!r}, which ffmpeg cannot open; "
            f"capture will use {devices[0]!r} unless [voice].capture_device says otherwise"
        )

    availability = VoiceAvailability(
        shell=shell,
        ffmpeg=ffmpeg,
        ffmpeg_source=ffmpeg_source,
        devices=devices,
        default_capture=default_capture,
        default_capture_role=default_capture_role,
        capture_endpoints=capture_endpoints,
        voices=voices,
        default_voice=default_voice,
        voice_locales=locales,
        tts_engine=tts_choice,
        asr_language=machine_language,
        asr_recognizer=recognizer or None,
        asr_engine=engine,
        asr_candidates=tuple(candidates),
        asr_installed=installed_recognisers,
        asr_installed_cultures=installed_cultures,
        asr_requested_language=requested_language,
        asr_matched=matched,
        whisper_sizes={entry.name: entry.note for entry in sizes},
        whisper_shipped_dir=shipped_dir,
        piper_voices=piper_voices,
        piper_locales=piper_locales,
        piper_default_voice=piper_default,
        piper_paths=piper_paths,
        piper_status=piper_status,
        piper_missing=piper_missing,
        problems=tuple(problems),
    )
    # The chosen microphone is named in the clean case, because "which of my two microphones
    # is this going to use" is the question this whole addition exists to answer.
    if problems:
        summary = "; ".join(problems)
    else:
        # Reaching this branch means the default was found *and* ffmpeg can open it: every
        # other case appended a problem line above.
        #
        # The voice count is the answering engine's. Under Piper the System.Speech voices were
        # enumerated for the switch-to case and are not what will speak, so a line saying
        # "2 voice(s)" next to `tts=piper:fr_FR-siwis-medium` would be describing a set of voices
        # the engine cannot open.
        spoken = len(piper_voices) if str(tts_choice or "").startswith("piper") else len(voices)
        summary = (
            f"{len(devices)} device(s), {spoken} voice(s), recogniser {engine} "
            f"of {len(candidates)} available, capture will use the Windows default "
            f"{availability.default_capture_device!r}"
        )
    log.info(
        "voice availability: capture=%s asr=%s tts=%s (%s)",
        availability.capture_ok,
        availability.asr_ok,
        availability.tts_ok,
        summary,
    )
    return availability
