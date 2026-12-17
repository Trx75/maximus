"""The voice pipeline: microphone → VAD → recogniser → turn → speech output.

Half-duplex, and honest about being half-duplex. The microphone is *gated* while the
assistant speaks, because the measured capture path has no echo cancellation: an open mic
would hear the synthesiser, read its own voice as an interruption, cut the sentence off and
start again. That is a missing feature, not a bug to paper over with a timer, so the gate
stays and the reason is written here. The capture loop and the speak path are separate tasks
precisely so that adding echo cancellation later changes one condition in one place — no
full-duplex capability is claimed anywhere in this build, and barge-in is not implemented.

Two facts the pipeline refuses to blur. Silence is a result, not a failure: the recogniser
answers ``no_match`` for a quiet room, and that is logged as "no speech in N ms of audio" so
that "the microphone is dead" and "nobody spoke" stay distinguishable — they look identical
in the UI. And a device that is not there is an error carrying its name, never an empty
stream.

A wake word, when one is configured, sits between the recogniser and the runtime (ADR-048). It
gates *routing*, not capture: the microphone stays open, the recogniser still runs on every
utterance the room produces, and an utterance becomes a request only after the name has been
heard. That distinction is what the two states the chip shows are for — an open microphone
waiting for a name and an open microphone taking requests look identical in ``state`` and are
not identical in what they do to the conversation.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections import deque
from collections.abc import Coroutine
from dataclasses import replace
from pathlib import Path
from typing import Any, Protocol

from ..agent.runtime import TurnRuntime
from ..config import VoiceConfig
from ..events import VoiceState, VoiceStateUpdated, VoiceStatus, VoiceTranscript, VoiceWake
from ..server.bus import EventBus, Subscription
from .asr import AsrClient, Recognition
from .asr_http import HttpAsr
from .audio import BYTES_PER_MS, SAMPLE_RATE
from .availability import VoiceAvailability
from .capture import CaptureError, PcmCapture, list_devices, resolve_device
from .hostproc import HostError
from .speech_fr import french_speech
from .speech_text import speech_text
from .tts import Spoken, TtsHost
from .tts_http import HttpTts
from .tts_piper import PiperTts
from .vad import Vad
from .wake import WakeMatcher
from .whisper import WhisperClient, WhisperOptions, size_status

log = logging.getLogger("maximus.voice")


class Recogniser(Protocol):
    """What the pipeline needs from a recogniser, which both engines provide.

    Deliberately one method. The two clients differ in everything else — one starts a PowerShell
    process per utterance and the other holds a 145 MB model open, one reports its own latency
    and the other has none to report — and the pipeline is the place where those differences
    must not leak.
    """

    async def recognize(self, pcm: bytes, *, sample_rate: int = SAMPLE_RATE) -> Recognition: ...


class Speaker(Protocol):
    """What the pipeline needs from a speaker, which both engines provide.

    Deliberately four methods. The two implementations differ in everything else — one holds
    a PowerShell process open across sentences and the other fetches a WAV from an HTTP
    endpoint and hands it to a short-lived player — and they stop the same way, by killing a
    process, because both playback paths block. The pipeline is where that difference must not
    leak.

    ``stop`` and ``interrupt`` are both here because the pipeline asks for them at different
    moments and one of them cannot be used for the other. ``stop`` is the shutdown stop: the
    SAPI host asks its process to quit politely, and it takes the same lock an in-flight
    ``speak()`` holds for its whole duration, so asking it mid-sentence is a stop that arrives
    after the words. ``interrupt`` is the mid-sentence stop, and neither implementation may take
    a lock it cannot have.
    """

    async def speak(self, text: str, *, voice: str | None = None) -> Spoken: ...

    async def set_params(self, *, rate: int | None = None, volume: int | None = None) -> None: ...

    async def stop(self) -> None: ...

    async def interrupt(self) -> None: ...


def _asr_engine(
    config: VoiceConfig, availability: VoiceAvailability, data_dir: Path | None
) -> str | None:
    """Which recogniser this build will hold, in the probe's spelling.

    One function rather than a rule in two places, because the pipeline both *builds* the
    recogniser and *reports* it: ``status()`` answers "which recogniser will answer this
    microphone", and an answer read straight off the startup report goes stale the moment a live
    patch moves the engine — the same disagreement ADR-019 refuses to leave standing, and the one
    ``speaker`` already avoids by reading the live configuration.

    The probe's answer is a fact about the machine and does not move when the configuration does,
    so it is followed for the engines that *are* the machine. Two things do move after startup:
    an HTTP endpoint needs no certification at all, and whether the Whisper weights are on disk is
    a filesystem question the person can answer themselves by fetching them. Both are re-read
    here instead of frozen at probe time, so a patch that names an engine the probe never saw
    gets the engine it names rather than the log line claiming it did.
    """
    engine = availability.asr_engine
    if engine is None:
        return None
    wanted = config.asr_engine
    if wanted == "openai" and not engine.startswith("openai"):
        return f"openai:{config.asr_model}"
    if wanted == "system" and not engine.startswith("system:"):
        # The probe listed what the machine could offer; if the system recogniser is on that
        # list it is installed, and naming it is a choice rather than a guess.
        for candidate in availability.asr_candidates:
            if candidate.startswith("system:"):
                return candidate
    if wanted == "whisper" and not engine.startswith("whisper:"):
        # A stat and an import lookup, not a probe: the weights may have arrived after startup,
        # and the extra may have been installed by the same person who just changed this field.
        usable, _why = size_status(
            config.whisper_model, data_dir, availability.whisper_shipped_dir
        )
        if usable:
            return f"whisper:{config.whisper_model}"
    return engine


def _build_asr(
    config: VoiceConfig, availability: VoiceAvailability, shell: str | None, data_dir: Path | None
) -> Recogniser | None:
    """Turn the availability report's answer into a recogniser, or into nothing.

    The pipeline does not choose an engine. ``voice.availability`` already asked the machine
    which ones exist and which one to use; a second decision here would be a second answer to
    keep in agreement with the first, and the two disagreeing is how a UI ends up advertising a
    microphone that cannot answer. ``_asr_engine`` is that one decision, and it is the same
    function ``status()`` reads from.
    """
    engine = _asr_engine(config, availability, data_dir)
    if engine is None:
        # An availability built by hand — every test fixture, and any caller that names a
        # recogniser without naming an engine — still means a machine with a recogniser.
        if shell is not None and availability.asr_ok:
            return AsrClient(
                shell=shell,
                timeout_s=config.asr_timeout_s,
                language=config.spoken_language(),
            )
        return None
    if engine.startswith("whisper:"):
        if data_dir is None:
            log.error(
                "voice: the availability report chose %s but no data directory reached the "
                "pipeline, so no weights could be found; speech input is off",
                engine,
            )
            return None
        return WhisperClient(
            WhisperOptions(
                model=config.whisper_model,
                # The conversation language, with the advanced pin behind it. Passing
                # `whisper_language` alone here would mean the language someone picks in the
                # status bar decides the voice and the answer but not what is heard.
                language=config.spoken_language(),
                threads=config.whisper_threads,
            ),
            data_dir=data_dir,
            timeout_s=config.asr_timeout_s,
            # The directory the probe certified, not a fresh search: a bundle that ships its
            # weights loads the ones it ships, and a machine that fetched them loads the ones it
            # fetched, without this file deciding which of the two it is.
            shipped_dir=availability.whisper_shipped_dir,
        )
    if engine.startswith("openai"):
        return HttpAsr(
            # Resolved, not raw: an empty field means "the endpoint that engine uses", and the
            # default lives in one place (``config.VOICE_ENGINE_ENDPOINTS``) rather than being
            # re-guessed here.
            base_url=config.resolved_asr_base_url,
            api_key=config.asr_api_key,
            model=config.asr_model,
            # The conversation language, same as Whisper: a pinned language decides what is
            # heard, not only what is spoken.
            language=config.spoken_language(),
            timeout_s=config.asr_timeout_s,
        )
    if shell is None:
        return None
    return AsrClient(
        shell=shell,
        timeout_s=config.asr_timeout_s,
        # The same pin the availability probe was asked with, so the recogniser that certified
        # itself and the one transcribing are chosen by the same rule.
        language=config.spoken_language(),
    )


def _build_tts(
    config: VoiceConfig, availability: VoiceAvailability, shell: str | None
) -> Speaker | None:
    """Turn the configuration and the availability report into a speaker, or into nothing.

    The pipeline does not choose an engine by asking the machine — ``voice.availability``
    already answered which engines exist, and what it answered is what the UI advertises. What
    this follows is the engine the person configured, because that is the half a live settings
    patch moves; the probe's machine facts — which voices SAPI registered, which Piper voices are
    on disk and where, which shell exists — do not move with it. ``availability`` is the argument
    for the same reason ``shell`` is: the build and the advertisement must be built from one
    report about the machine, and this is where the two meet.
    """
    if config.tts_engine == "none":
        return None
    if config.tts_engine == "openai":
        # No address, nothing to ask; no shell, nothing that can play the answer. Both are
        # said by ``_unavailable_reason`` rather than guessed at here.
        if not config.resolved_tts_base_url or shell is None:
            return None
        return HttpTts(
            base_url=config.resolved_tts_base_url,
            api_key=config.tts_api_key,
            model=config.tts_model,
            voice=config.tts_voice,
            rate=config.tts_rate,
            shell=shell,
        )
    if config.tts_engine == "piper":
        # The voices the startup probe certified, at the exact files it read them from — not
        # re-derived from a directory here, for the reason ``availability`` is an argument at all.
        # A voice can live in either of two roots (the data directory, or a bundle's own), and
        # joining the name onto one of them can pick a different file than the one that was just
        # listed to the panel.
        #
        # An empty map is not a reason to fall back to System.Speech. The person asked for Piper;
        # ``_unavailable_reason`` says which half is missing — the extra in the build, or the
        # voice on disk — and the settings row shows the same sentence.
        voices = {name: Path(path) for name, path in availability.piper_paths.items()}
        if not voices or shell is None:
            return None
        return PiperTts(
            voices=voices,
            # The probe's answer, not a recomputation: this is the voice for the language the
            # report was built for, and the per-sentence choice is made live by
            # :meth:`VoicePipeline._speech_voice`, which is what a language pick moves.
            default_voice=availability.piper_default_voice or "",
            rate=config.tts_rate,
            volume=config.tts_volume,
            shell=shell,
        )
    if shell is None:
        return None
    return TtsHost(
        shell=shell,
        voice=config.tts_voice,
        rate=config.tts_rate,
        volume=config.tts_volume,
    )


def _speaker_words(config: VoiceConfig, availability: VoiceAvailability) -> str:
    """What the next sentence will be spoken by, phrased for the log line that says so.

    The Piper line names the voice rather than the engine, because that is the fact a person
    reading a log about a wrong-sounding answer wants: which of the two files on disk spoke.
    """
    if config.tts_engine == "none":
        return "off — nothing will be spoken"
    if config.tts_engine == "openai":
        return (
            f"the HTTP speech engine ({config.tts_model or 'no model named'} at "
            f"{config.resolved_tts_base_url or 'no address'})"
        )
    if config.tts_engine == "piper":
        voice = config.tts_voice or availability.piper_default_voice
        return f"Piper, voice {voice}" if voice else "Piper, no voice installed"
    return "the system synthesiser"


def _recogniser_words(config: VoiceConfig, engine: str | None) -> str:
    """The same sentence for the recogniser half.

    Read from the engine this build actually resolved, not from the word in the configuration.
    The two differ when the machine cannot honour the word — weights that were never fetched, a
    recogniser that is not installed — and a line that read the word would announce a switch that
    did not happen, which is the one thing a log written to explain a silent microphone cannot do.
    """
    if engine is None:
        return "off — speech input will not answer"
    if engine.startswith("whisper:"):
        return f"Whisper {engine.partition(':')[2]}"
    if engine.startswith("openai"):
        return (
            f"the HTTP recogniser ({config.asr_model or 'no model named'} at "
            f"{config.resolved_asr_base_url or 'no address'})"
        )
    return "the installed recogniser"


class VoicePipeline:
    """One microphone, one recogniser, one voice — and one turn at a time behind them."""

    def __init__(
        self,
        *,
        config: VoiceConfig,
        availability: VoiceAvailability,
        runtime: TurnRuntime,
        bus: EventBus,
        data_dir: Path | None = None,
    ) -> None:
        self._config = config
        self._availability = availability
        self._runtime = runtime
        self._bus = bus
        self._state: VoiceState = "off"
        self._device: str | None = None
        self._task: asyncio.Task[None] | None = None
        self._asr_task: asyncio.Task[None] | None = None
        self._speak_task: asyncio.Task[Spoken] | None = None
        self._follow_task: asyncio.Task[None] | None = None
        self._follow_sub: Subscription | None = None
        #: Fire-and-forget work (a live settings change reaching the host) kept referenced.
        self._scheduled: set[asyncio.Task[Any]] = set()
        self._stopping = False
        self._speaking = False
        self._capture: PcmCapture | None = None
        self._vad = self._new_vad()
        #: The wake word's phrase table, or None when no wake word is configured — which is the
        #: state every build was in before ADR-048, and the state a `wake_word = false` build is
        #: still in: speech becomes a request the moment the recogniser answers.
        self._wake = self._new_matcher()
        #: Whether the name has been heard and the stop phrase has not. Meaningless while
        #: ``_wake`` is None, and kept False in that case rather than None, so the surface can
        #: send one bool and let ``wake_enabled`` carry the three-valued question.
        self._armed = False
        #: When an armed microphone falls back to standby, on the monotonic clock. None while it
        #: is not armed. Monotonic and not wall-clock: a clock change mid-conversation must not
        #: decide whether the microphone is listening.
        self._armed_until: float | None = None
        #: The last language this pipeline complained about for want of a voice. One line per
        #: language, not one per sentence: the gap is a property of the machine, and a log that
        #: repeats it is a log that gets ignored.
        self._warned_language: str | None = None
        # The answer being streamed, per turn, so it can be read aloud when it finishes.
        # Bounded by the runtime's one-turn-at-a-time rule (ADR-011).
        self._answers: dict[str, list[str]] = {}

        #: Kept for the same reason the probe keeps ``shell``: a live settings patch rebuilds
        #: the recogniser, and the rebuild must find the weights the startup probe certified.
        self._data_dir = data_dir
        shell = availability.shell
        self._asr = _build_asr(config, availability, shell, data_dir)
        self._tts: Speaker | None = _build_tts(config, availability, shell)
        self._note_language_voice()

    # ------------------------------------------------------------------- what exists

    def capabilities(self) -> tuple[str, ...]:
        """Only what the probe actually found. The UI renders these, not guesses."""
        return self._availability.capabilities()

    def status(self) -> VoiceStatus:
        """Everything a fresh connection needs to decide whether to show a microphone."""
        availability = self._availability
        language = self._config.spoken_language()
        return VoiceStatus(
            available=availability.capabilities(),
            state=self._state,
            devices=availability.devices,
            default_device=availability.default_capture_device,
            voices=availability.voices,
            language=availability.asr_language,
            # The engine this pipeline is *holding*, not the one the probe reported at startup. A
            # live patch to `asr_engine` rebuilds the recogniser in `apply_config`, and a panel
            # still reading the startup answer would be describing a microphone that is not there
            # — the same disagreement the `speaker` line below refuses to leave standing for the
            # output half. One function answers both halves, so they cannot drift.
            recognizer=_asr_engine(self._config, availability, self._data_dir),
            # Which engine will make the sound. From the *live* config rather than from the probe's
            # report, unlike ``recognizer`` above: the probe had to answer "auto" by measuring the
            # machine, but ``tts_engine`` is a word the person wrote, and a live patch to it is
            # exactly what ``apply_config`` acts on. Read from the startup report, the panel would
            # keep saying "system" after the pick that moved the next sentence to an HTTP engine —
            # the disagreement ADR-019 refuses to leave standing.
            speaker=self._config.tts_engine,
            # The language the person chose, kept apart from `language` above, which is what the
            # engine reports about itself. They are different facts: a machine whose installed
            # recogniser speaks fr-FR has an `asr_language` of "fr-FR" whether or not the
            # conversation is pinned to anything, and a picker built from that instead of from
            # this field would show a language nobody selected.
            speech_language=language or None,
            # Only the languages the synthesiser on this machine was *asked* about and answered
            # for. A dropdown built from a list of language codes written into this file would
            # offer languages the machine cannot pronounce. Asked of the engine that is answering,
            # for the reason ``speaker`` above is: a machine with one French Windows voice and two
            # Piper voices in two languages really does speak two languages under one engine and
            # one under the other, and the pick that moved between them is live.
            spoken_languages=availability.spoken_languages(self._config.tts_engine),
            speech_voice=self._speech_voice(),
            # The wake word as this process runs it, phrases included. The phrases travel because
            # the sentence a person needs is "say maximus", not "a wake word is on": a chip that
            # cannot name the word is a chip that leaves them guessing, and guessing at a wake
            # word in front of a live microphone means saying a stranger's name to the room.
            wake_enabled=self._wake is not None,
            wake_words=self._wake.wake_phrases() if self._wake is not None else (),
            sleep_words=self._wake.sleep_phrases() if self._wake is not None else (),
            armed=self._armed,
            wake_timeout_s=self._config.wake_timeout_s if self._wake is not None else None,
            problems=availability.problems,
        )

    def _speech_voice(self) -> str | None:
        """Which synthesis voice reads the next sentence, or None for the machine's default.

        An explicit ``[voice].tts_voice`` always wins — it is a name someone chose, and a
        language picker has no business overruling it. Otherwise the language decides, through
        the locale the synthesiser reports for each voice rather than through a name that
        happens to sound French: SAPI's for a System.Speech voice, the ``language.code`` inside a
        Piper voice's own model card for a Piper one. ``None`` is not a failure: the engine's own
        default voice still speaks, and the gap is said once in :meth:`_note_language_voice`
        rather than once per sentence.

        Asked of the engine this pipeline is *holding*, not of the one the probe saw at startup:
        a live patch to ``tts_engine`` rebuilds the speaker without rebuilding the report, and a
        Piper voice name handed to System.Speech is a sentence spoken by a voice nobody chose.
        """
        configured = self._config.tts_voice
        if configured:
            return configured
        language = self._config.spoken_language()
        if not language:
            return None
        return self._availability.voice_for(language, self._config.tts_engine)

    def _note_language_voice(self) -> None:
        """Say once, per language, when this machine has no voice that speaks it.

        Logged rather than raised: a machine with only an English voice can still hold a French
        conversation, and the recogniser is a separate question from the synthesiser. But saying
        nothing is how "I picked French and it still sounds English" becomes a bug report about
        the picker instead of the missing voice it actually is.
        """
        language = self._config.spoken_language()
        if not language or self._tts is None or self._config.tts_voice:
            return
        engine = self._config.tts_engine
        if self._availability.voice_for(language, engine) is not None:
            return
        if self._warned_language == language:
            return
        self._warned_language = language
        log.warning(
            "voice: the conversation language is %r and no installed voice speaks it — this "
            "machine speaks %s, so answers will be read in %r",
            language,
            ", ".join(self._availability.spoken_languages(engine)) or "nothing",
            self._availability.default_voice_for(engine) or "the default voice",
        )

    def _speaks_french(self) -> bool:
        """Whether the next sentence is read as French prose (ADR-190).

        The gate is the language chip, in both directions: a pinned `fr` normalizes even on
        a machine whose only voice and recogniser are English — the person chose that
        language — and a pinned `en` never normalizes, whatever the machine happens to
        speak. When nobody pinned a language, the two facts this machine reports about
        itself decide, in the order a listener would notice them: the recogniser's culture,
        then the locale of the voice that is actually about to read, both read from the
        per-engine reports the language picker is built from.
        """
        if not self._config.french_speech:
            return False
        language = self._config.spoken_language()
        if language:
            return language.lower().startswith("fr")
        asr = (self._availability.asr_language or "").lower()
        if asr.startswith("fr"):
            return True
        engine = self._config.tts_engine
        voice = self._speech_voice() or self._availability.default_voice_for(engine) or ""
        return self._availability.locales_for(engine).get(voice, "").lower().startswith("fr")

    #: States in which the microphone is live, so a turn may have arrived by voice. `off` and
    #: `error` are absent on purpose: a capture path that died is not a French conversation.
    _LIVE_STATES: frozenset[VoiceState] = frozenset(
        {"idle", "listening", "recognising", "speaking"}
    )

    def _apply_reply_language(self) -> None:
        """Tell the runtime what language the *answer* should be in.

        Only while the microphone is live. The setting is the language of the voice conversation,
        and someone typing English into the text box while the microphone is shut has given no
        reason at all to be answered in French. When the microphone *is* open, the pinned language
        is the only language information there is — a transcript arrives as text with no accent on
        it, and the measured live transcripts were "Allo, allo" and `'0.5℃ 0.5℃'`, which do not
        identify a language by themselves — so it is what the answer gets written in.
        """
        live = self._state in self._LIVE_STATES
        self._runtime.apply_reply_language(self._config.spoken_language() if live else "")

    @property
    def state(self) -> VoiceState:
        return self._state

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    # --------------------------------------------------------------------- lifecycle

    async def start(self) -> bool:
        """Open the microphone if the configuration asked for it at launch."""
        if self._config.enabled:
            return await self.enable()
        return False

    async def enable(self, device: str | None = None) -> bool:
        """Start listening. The reason for a refusal goes out on the bus, not only the log."""
        if self.running:
            return True

        # Ask the machine what microphones it has *now* before the choice or the refusal reads
        # the boot probe's answer (ADR-179 audit) - and before `_unavailable_reason`, whose
        # "ffmpeg found no audio capture devices" sentence must not be spoken from a stale
        # empty list about a machine that has one since.
        ffmpeg = self._availability.ffmpeg
        if ffmpeg is not None:
            await self._refresh_capture_devices(ffmpeg)

        missing = self._unavailable_reason()
        if missing is not None:
            self._set_state("error", detail=missing)
            log.warning("voice cannot start: %s", missing)
            return False

        if ffmpeg is None:  # pragma: no cover - _unavailable_reason covers it
            self._set_state("error", detail="ffmpeg was not found")
            return False

        chosen, reason = self._choose_device(device)
        if chosen is None:
            # ``_unavailable_reason`` already refused the run when ffmpeg or the device list
            # is missing, so the only way here is a configured name that is not on the
            # machine — and the machine's actual names are what makes that recoverable.
            requested = device or self._config.capture_device
            self._set_state(
                "error",
                detail=(
                    f"no capture device named {requested!r}; this machine has "
                    f"{', '.join(self._availability.devices) or 'none'}"
                ),
            )
            return False

        self._device = chosen
        log.info("voice capture device: %s (%s)", chosen, reason)
        # A new session starts in standby whatever the previous one was doing: the name that armed
        # a microphone which has since been closed is not evidence about this one. Said out loud
        # rather than left implicit — a window that kept the last wake frame would otherwise draw
        # "armed" over a microphone that has just opened and is waiting for the name.
        self._reset_wake("the microphone opened")
        self._note_wake()
        self._stopping = False
        self._release_follow()
        # Subscribed here rather than inside the task. A task does not run until the loop
        # yields, so a turn submitted in the same tick as this call would have published its
        # whole answer before the queue existed - and the first thing the assistant heard
        # would be the one thing it never read aloud.
        self._follow_sub = self._bus.subscribe(replay_from=self._bus.last_seq)
        self._task = asyncio.create_task(self._run(ffmpeg))
        self._follow_task = asyncio.create_task(self._follow_turns(self._follow_sub))
        return True

    async def disable(self) -> None:
        """Stop listening and stop talking. Idempotent."""
        self._stopping = True
        tasks = [self._task, self._asr_task, self._speak_task, self._follow_task]
        for task in tasks:
            if task is not None and not task.done():
                task.cancel()
        await asyncio.gather(*[t for t in tasks if t is not None], return_exceptions=True)
        self._task = None
        self._asr_task = None
        self._speak_task = None
        self._follow_task = None

        if self._follow_sub is not None:
            self._bus.unsubscribe(self._follow_sub)
            self._follow_sub = None
        if self._capture is not None:
            await self._capture.close()
            self._capture = None
        if self._tts is not None:
            await self._tts.stop()

        self._answers.clear()
        self._device = None
        self._speaking = False
        self._reset_wake("the microphone closed")
        self._set_state("off")

    async def shutdown(self) -> None:
        await self.disable()

    async def _refresh_capture_devices(self, ffmpeg: str) -> None:
        """Ask ffmpeg which microphones exist *now*, right before opening one (ADR-179 audit).

        The startup probe's device tuple used to be the machine's answer for the life of the
        process: unplug the camera microphone, plug a USB one in, press enable - and the name
        just plugged was "not there", the refusal recited the dead camera, and nothing short of
        a restart could open the microphone now sitting on the desk. One bounded
        ``-list_devices`` - the same call the probe made, the same 15 s cap, on a worker thread
        because the event loop must not wait on a subprocess - replaces the tuple in this
        pipeline's copy of the report; the choice, the refusal's name-list and the ``capture_ok``
        gate all read the fresh one.

        An ffmpeg that fails to answer keeps the boot list: a machine that could hear you at
        boot is not refused because one listing had a bad moment, and if the device really is
        gone the capture open says so at its own door. An ffmpeg that answers honestly with
        *nothing* is taken at its word - an unplugged machine has no microphone to open, and
        saying so beats opening a name it just listed as absent.
        """
        devices, failure = await asyncio.to_thread(list_devices, ffmpeg)
        if failure is not None and failure.code != "no_devices":
            log.info(
                "voice: the live device listing failed (%s: %s); keeping the list from boot",
                failure.code,
                failure.detail,
            )
            return
        if devices == self._availability.devices:
            return
        log.info(
            "voice: the capture devices moved since boot - now %s; using the live listing",
            ", ".join(devices) or "none",
        )
        self._availability = replace(self._availability, devices=devices)

    def _choose_device(self, requested_device: str | None) -> tuple[str | None, str]:
        """Which microphone to open, and in one clause why that one.

        Three answers in order of who asked. A device named by the caller or in the config
        wins — it is the only way to say "not the one Windows prefers". Otherwise the
        operating system's own default, which is what someone who changed the microphone in
        Windows settings expects to get. And only if that cannot be matched to something
        dshow can open, the first device ffmpeg lists, with the reason recorded rather than
        the substitution hidden.

        The fallback used to be the whole policy, and it was luck: measured on this machine,
        ffmpeg lists "Microphone (USB 2.0 Camera)" first while Windows lists it *last*, so the
        two enumerations agree on nothing except, by chance, on which device is the default.
        """
        devices = self._availability.devices
        requested = requested_device or self._config.capture_device
        if requested:
            # ffmpeg is the one that has to open the device, so the machine's own spelling is
            # what gets used even when the configured name differs only in case or spacing.
            found = resolve_device(requested, devices)
            return (found, "named in the configuration") if found else (None, "")

        default = self._availability.default_capture_device
        if default is not None:
            role = self._availability.default_capture_role or "default"
            return default, f"the Windows default for the {role} role"
        if devices:
            return devices[0], "the first device ffmpeg lists; the Windows default was unavailable"
        return None, "no device"

    def _release_follow(self) -> None:
        """Drop any previous session's bus subscription before a new one starts.

        A capture path that died leaves the follow task running — the answer-reading half has
        no reason to stop just because the microphone half did — while ``running`` goes false.
        Starting a second session on top of that would orphan the first subscription, leaving
        the bus holding a queue nobody drains, and give one answer two would-be speakers.
        """
        if self._follow_task is not None and not self._follow_task.done():
            self._follow_task.cancel()
        self._follow_task = None
        if self._follow_sub is not None:
            # ``unsubscribe`` discards, so the task's own ``finally`` running this same call
            # is not a double release.
            self._bus.unsubscribe(self._follow_sub)
            self._follow_sub = None

    def _unavailable_reason(self) -> str | None:
        availability = self._availability
        # Named separately now that the two halves have different causes: Whisper needs no
        # PowerShell at all, so "powershell.exe was not found" would be the wrong explanation for
        # a machine that can hear you and cannot speak. The same argument runs the other way for
        # an HTTP engine: the synthesis happens on someone else's machine, and PowerShell is only
        # ever needed to play the answer — so each sentence names the thing that is actually
        # missing, whether that is the address, the model, or the player.
        if self._asr is None:
            return "no speech recogniser is available on this machine"
        if self._tts is None:
            if self._config.tts_engine == "none":
                return 'speech output is switched off ([voice].tts_engine = "none")'
            if self._config.tts_engine == "openai":
                # Resolved, because that is what ``_build_tts`` tested when it refused. Reading
                # the raw field here invented a second reason for a refusal that had only one:
                # an empty field with an engine that has a default *has* an address, and the
                # only thing that can stop an HTTP speaker then is the player — PowerShell —
                # which the next sentence already names.
                if not self._config.resolved_tts_base_url:
                    return (
                        "speech output is set to an HTTP engine, but there is no address to "
                        "ask: [voice].tts_base_url is empty and this engine has no default"
                    )
                return "powershell.exe was not found, so the HTTP answer could not be played"
            if self._config.tts_engine == "piper":
                # The startup report's own sentence, from the same walk that decided whether to
                # advertise a Piper engine at all. A second phrasing of the same missing file here
                # is how a person is told to run a command that was not their problem.
                if availability.piper_missing:
                    return (
                        "speech output is set to Piper, but it cannot speak: "
                        f"{availability.piper_missing}"
                    )
                # The report called the voices usable, so the only thing left that can stop this
                # build is the player — Piper plays through PowerShell like every other engine.
                return "powershell.exe was not found, so a Piper sentence could not be played"
            return "powershell.exe was not found, so speech synthesis is unavailable"
        if self._config.tts_engine == "openai" and not self._config.tts_model:
            return (
                "speech output is set to an HTTP engine, but [voice].tts_model is empty — this "
                "build has never seen a speech endpoint it could take a default model from, so "
                "it will not invent one"
            )
        if not availability.asr_ok:
            return "no speech recogniser is registered on this machine"
        if not availability.capture_ok:
            return "ffmpeg found no audio capture devices"
        return None

    # ------------------------------------------------------------ live configuration

    def apply_config(self, config: VoiceConfig) -> None:
        """Adopt what a running process can adopt.

        The VAD is rebuilt rather than retuned in place: its thresholds are the whole of its
        behaviour, and half-old, half-new numbers would be a state nobody can reason about.
        The cost is that an utterance in mid-flight is dropped, which is what the log line
        says rather than what it hides. The two engines are rebuilt the same way when their
        fields move — an engine, an address, a key or a model — because a speaker is its
        configuration too: a half-old one would fetch a sentence from one endpoint and play it
        through another. A rate change is not an engine change; it reaches the live speaker
        through ``set_params`` at the end of this method.
        """
        retuned = (
            config.vad_threshold != self._config.vad_threshold
            or config.vad_open_ms != self._config.vad_open_ms
            or config.vad_hangover_ms != self._config.vad_hangover_ms
            or config.vad_min_speech_ms != self._config.vad_min_speech_ms
            or config.max_segment_ms != self._config.max_segment_ms
        )
        before = self._config
        retuned_language = config.spoken_language() != before.spoken_language()
        retuned_wake = (
            config.wake_word != before.wake_word
            or config.wake_words != before.wake_words
            or config.sleep_words != before.sleep_words
            or config.wake_timeout_s != before.wake_timeout_s
        )
        # The engine fields. Not the tuning fields: a rate change reaches the live speaker
        # below, but these four decide *which object* speaks the next sentence, and that
        # cannot be patched in place — an HTTP client holds a connection pool to an address,
        # and a model name is baked into every request it will ever make.
        # Compared resolved, on purpose: typing the address the engine would have used anyway is
        # not a change of endpoint, and tearing down a live speaker — dropping the sentence it was
        # mid-way through — for a patch that lands on the same address would be a real cost paid
        # for nothing.
        retuned_tts = (
            config.tts_engine != before.tts_engine
            or config.resolved_tts_base_url != before.resolved_tts_base_url
            or config.tts_api_key != before.tts_api_key
            or config.tts_model != before.tts_model
        )
        retuned_asr = (
            config.asr_engine != before.asr_engine
            or config.resolved_asr_base_url != before.resolved_asr_base_url
            or config.asr_api_key != before.asr_api_key
            or config.asr_model != before.asr_model
        )
        # What the UI draws for voice — which voice will read the answer, which languages the
        # picker may offer — depends on the language and on an explicit voice name. Either one
        # moving makes the panel that offered the pick a stale sentence about a conversation that
        # is no longer happening, so the surface goes back out whenever one of them does.
        surface_changed = (
            retuned_language or config.tts_voice != before.tts_voice or retuned_wake
        )
        self._config = config
        if retuned:
            self._vad = self._new_vad()
            log.info("voice: the VAD was retuned; any segment in progress was dropped")
        if retuned_wake:
            self._wake = self._new_matcher()
            # Disarmed on every change to the phrases, in both directions. Switching the wake word
            # off mid-exchange leaves the microphone taking requests, which is what was asked for;
            # switching it on, or renaming it, must not leave a microphone armed on the strength of
            # a word that is no longer the wake word.
            self._reset_wake("the wake settings changed")
            log.info(
                "voice: the wake word is now %s",
                "off — every utterance is a request again"
                if self._wake is None
                else ", ".join(repr(p) for p in self._wake.wake_phrases()),
            )
            self._note_wake()
        if retuned_tts:
            old_speaker = self._tts
            self._tts = _build_tts(config, self._availability, self._availability.shell)
            # The sentence being spoken belongs to the engine that is going away, and cancelling
            # it is what makes the line below true. Without the cancel the retired host says the
            # whole sentence first: ``TtsHost.stop()`` takes the same lock an in-flight
            # ``speak()`` holds for its entire duration, so the kill queues behind the words it
            # was meant to cut short — and the log has been claiming a dropped sentence that was
            # never dropped.
            in_flight = self._speak_task is not None and not self._speak_task.done()
            if self._speak_task is not None:
                self._speak_task.cancel()
                self._speak_task = None
            if old_speaker is not None:
                self._schedule(self._retire_speaker(old_speaker))
            # Said out loud, in the same voice the VAD line uses: a sentence that was playing
            # is over now, and the person deserves to know which of the two silences they are
            # hearing.
            log.info(
                "voice: speech output is now %s%s",
                _speaker_words(config, self._availability),
                " — an answer was mid-sentence and was dropped" if in_flight else "",
            )
        # A language change reaches a recogniser one of two ways. Whisper takes it as an argument
        # to the next call, so it moves without reloading 145 MB of weights. The other two carry
        # it inside the object: the Windows host chooses *which* recogniser to construct by
        # culture, and an HTTP client puts the language in every request it will ever make. For
        # those the only honest change is a new object — and for the Windows one that is free,
        # because the product already starts a host process per utterance.
        takes_language_live = hasattr(self._asr, "set_language")
        if retuned_asr or (retuned_language and not takes_language_live):
            old_recogniser, in_flight_asr = self._asr, self._asr_task
            # A segment already being recognised finishes on the old recogniser — its task
            # holds the reference — so nothing is dropped here, and the line does not claim
            # otherwise.
            self._asr = _build_asr(
                config, self._availability, self._availability.shell, self._data_dir
            )
            if old_recogniser is not None and old_recogniser is not self._asr:
                self._schedule(self._retire_recogniser(old_recogniser, in_flight_asr))
            chosen = _asr_engine(config, self._availability, self._data_dir)
            log.info("voice: speech input is now %s", _recogniser_words(config, chosen))
            if config.asr_engine == "whisper" and not (chosen or "").startswith("whisper:"):
                # Asked for Whisper, not getting it. The weights are a file the person can put
                # there, so this says which one is missing instead of leaving a worse transcript
                # and a log line that claimed the switch happened.
                log.warning(
                    'voice: [voice].asr_engine is "whisper" but this build is using %s — the '
                    "%s weights are not usable here; fetch them and restart",
                    chosen or "nothing",
                    config.whisper_model,
                )
        if retuned_language:
            language = config.spoken_language()
            set_language = getattr(self._asr, "set_language", None)
            if set_language is not None:
                set_language(language)
            elif self._asr is not None:
                # The recogniser was rebuilt above for the new language. Which recogniser Windows
                # will actually hand back for it is still the machine's answer, not ours — and if
                # none of them speaks it, the startup probe already said so in its problem lines.
                log.info(
                    "voice: the conversation language is now %s; the recogniser was rebuilt to "
                    "match (this machine reports %s)",
                    language or "detected per utterance",
                    self._availability.asr_language or "unknown",
                )
            self._note_language_voice()
            self._apply_reply_language()
            voice = self._speech_voice()
            log.info(
                "voice: the conversation language is now %s%s",
                language or "detected per utterance",
                f", read aloud by {voice!r}" if voice else "",
            )
        if surface_changed:
            # Replayed, because it is a surface and not a moment: a window that reconnects after
            # the pick still has to be told which voice will read it.
            self._bus.publish("voice.status", self.status(), replay=True)
        if self._tts is not None:
            self._schedule(
                self._tts.set_params(rate=config.tts_rate, volume=config.tts_volume)
            )  # fmt: skip

    async def _retire_speaker(self, speaker: Speaker) -> None:
        """Stop the old voice and release what it holds, off the calling thread.

        Scheduled rather than awaited because ``apply_config`` is synchronous: a settings
        patch must not wait on a process kill. The kill is not optional either — a player
        left running keeps talking after the engine that made it is gone, and a retired HTTP
        client keeps a connection pool to an address the person may have just taken away.
        """
        await speaker.stop()
        close = getattr(speaker, "close", None)
        if close is not None:
            await close()

    async def _retire_recogniser(
        self, recogniser: Recogniser, in_flight: asyncio.Task[None] | None
    ) -> None:
        """Release what the old recogniser held, once its last utterance is in.

        The Windows host starts a process per utterance and has nothing to keep; an HTTP client
        holds a connection pool, and Whisper holds a model. Closing either of those under a
        request that is still running loses a sentence the person already spoke, which is why the
        task that was transcribing it is waited for first — the same reason the patch itself does
        not cancel it.
        """
        if in_flight is not None and not in_flight.done():
            await asyncio.gather(in_flight, return_exceptions=True)
        close = getattr(recogniser, "close", None)
        if close is not None:
            await close()

    def _new_vad(self) -> Vad:
        config = self._config
        return Vad(
            threshold=config.vad_threshold,
            open_ms=config.vad_open_ms,
            hangover_ms=config.vad_hangover_ms,
            min_speech_ms=config.vad_min_speech_ms,
            max_segment_ms=config.max_segment_ms,
        )

    def _new_matcher(self) -> WakeMatcher | None:
        """The phrase table for the current configuration, or nothing.

        Rebuilt rather than edited in place, for the reason the VAD is rebuilt: the phrases are
        the whole of its behaviour, and a microphone half-matched against two different word lists
        is a state nobody can reason about.
        """
        if not self._config.wake_word:
            return None
        return WakeMatcher(
            wake_words=self._config.wake_words,
            sleep_words=self._config.sleep_words,
        )

    def _note_wake(self) -> None:
        """Say, once per session, which words this microphone is waiting for.

        The same reasoning as the capture-device line: a person who cannot tell which word the
        machine is listening for has to say every candidate out loud to find out, in front of a
        microphone that is already open.
        """
        if self._wake is None:
            return
        sleep = " / ".join(repr(p) for p in self._wake.sleep_phrases()) or "nothing"
        wake = " / ".join(repr(p) for p in self._wake.wake_phrases()) or "nothing"
        if self._config.wake_timeout_s <= 0:
            # The sentence a person needs is the one that tells them they may stop saying the
            # name. Saying "silence for 0 s" would be worse than silence: it reads as a bug.
            log.info(
                "voice: the wake word is on — say %s to ask, and it stays open until you say %s",
                wake,
                sleep,
            )
            return
        log.info(
            "voice: the wake word is on — say %s to ask, %s to stop, and silence for %d s puts "
            "it back on its own",
            wake,
            sleep,
            int(self._config.wake_timeout_s),
        )

    def _schedule(self, coro: Coroutine[Any, Any, None]) -> None:
        """Run a coroutine on the loop if there is one.

        ``apply_config`` is called from the settings service, which is synchronous and may
        run before the event loop exists (the startup overlay) or inside it (a settings
        patch). Scheduling onto a loop that is not running would raise, and raising there
        would fail a settings change that has already been applied — so the change simply
        waits for the next host start instead.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            coro.close()
            return
        # Held in a set until it finishes: an unreferenced task can be garbage collected
        # before it runs, which would drop the change with nothing to show for it.
        task = loop.create_task(coro)
        self._scheduled.add(task)
        task.add_done_callback(self._scheduled.discard)

    # ------------------------------------------------------------------------ states

    def _set_state(self, state: VoiceState, *, detail: str | None = None) -> None:
        if state == self._state and detail is None:
            return
        self._state = state
        # replay=False: this is state, not history. A reconnecting client must not be told
        # the assistant was mid-sentence an hour ago — see EventBus.publish and ADR-016.
        self._bus.publish(
            "voice.state",
            VoiceStateUpdated(
                state=state,
                device=self._device,
                language=self._availability.asr_language,
                detail=detail,
            ),
            replay=False,
        )
        # Here rather than in `enable`/`disable`, because this is the one place every liveness
        # change passes through — including the capture path dying on its own, which never runs
        # `disable` and would otherwise leave a dead microphone still instructing the model to
        # answer in French.
        self._apply_reply_language()

    # ----------------------------------------------------------------- capture loop

    async def _run(self, ffmpeg: str) -> None:
        config = self._config
        capture = PcmCapture(
            ffmpeg=ffmpeg,
            device=self._device or "",
            sample_rate=config.sample_rate,
            frame_ms=config.frame_ms,
        )
        self._capture = capture
        try:
            await capture.open()
        except CaptureError as exc:
            self._set_state("error", detail=f"{exc.code}: {exc.detail or exc.message}")
            self._capture = None
            return

        self._set_state("idle")
        segment: list[bytes] = []
        preroll_frames = max(1, config.preroll_ms // config.frame_ms)
        preroll: deque[bytes] = deque(maxlen=preroll_frames)
        try:
            while not self._stopping:
                try:
                    frame = await capture.read_frame()
                except CaptureError as exc:
                    # Reached when ffmpeg is gone: the device was unplugged, or another
                    # process took it. Named, sequenced and visible — not a silent stop.
                    self._set_state("error", detail=f"{exc.code}: {exc.detail or exc.message}")
                    log.warning("capture from %r ended: %s", self._device, exc.message)
                    return

                if self._speaking:
                    # The half-duplex gate. Everything the microphone hears while the
                    # assistant talks is its own voice, so it is discarded rather than
                    # segmented — and the VAD is reset so a sentence that started before the
                    # assistant spoke is not resumed after it stops.
                    if segment or self._vad.capturing:
                        self._vad.reset()
                        segment.clear()
                    continue

                # An armed microphone that nobody is talking to goes back to standby by itself —
                # only when it was configured to: with `wake_timeout_s = 0` there is no deadline
                # to read, and the exchange ends on the stop phrase and on nothing else.
                # Checked here, on a frame the loop is already reading, rather than from a timer
                # task: this loop runs exactly as long as the microphone is open, so a timer would
                # be a second thing to start, cancel and keep in step with it — and a timer that
                # outlives `disable` would arm or disarm a closed microphone. Deliberately not
                # checked while the assistant is talking: a long answer is not the person failing
                # to speak, and putting the microphone to sleep in the middle of an exchange would
                # make them say the name again for no reason.
                if self._armed_until is not None and time.monotonic() >= self._armed_until:
                    self._disarm(
                        reason=f"nothing was said for {int(self._config.wake_timeout_s)} s"
                    )

                event = self._vad.feed(frame)
                if self._vad.capturing:
                    segment.append(frame)
                else:
                    preroll.append(frame)

                if event is None:
                    continue
                if event.kind == "speech_start":
                    # The preroll is what makes the first consonant part of the word rather
                    # than part of the silence before it.
                    segment = list(preroll) + segment
                    preroll.clear()
                    self._set_state("listening")
                elif event.kind == "speech_aborted":
                    segment.clear()
                    preroll.clear()
                    log.debug("dropped %d ms of audio (%s)", event.ms, event.reason)
                    self._set_state("idle")
                elif event.kind == "speech_end":
                    pcm = b"".join(segment)
                    segment.clear()
                    preroll.clear()
                    self._recognise(pcm)
        finally:
            await capture.close()
            if self._capture is capture:
                self._capture = None

    # -------------------------------------------------------------------- recogniser

    def _recognise(self, pcm: bytes) -> None:
        """Hand a finished segment to the recogniser without stopping the capture loop.

        Capture keeps draining while the recogniser works, so ffmpeg never blocks on a full
        pipe. A second segment that arrives while the first is still being recognised is
        dropped and logged — queueing speech nobody asked about would grow without bound and
        answer the wrong question.
        """
        client = self._asr
        if client is None:
            return
        if self._asr_task is not None and not self._asr_task.done():
            log.info(
                "recogniser busy — dropped %d ms of speech", len(pcm) // BYTES_PER_MS
            )
            return  # fmt: skip
        task = asyncio.create_task(self._recognise_now(client, pcm))
        self._asr_task = task
        task.add_done_callback(self._asr_finished)

    def _asr_finished(self, task: asyncio.Task[None]) -> None:
        if self._asr_task is task:
            self._asr_task = None

    async def _recognise_now(self, client: Recogniser, pcm: bytes) -> None:
        duration_ms = len(pcm) // BYTES_PER_MS
        self._set_state("recognising")
        try:
            recognition = await client.recognize(pcm, sample_rate=self._config.sample_rate)
        except HostError as exc:
            # A host that died or timed out is recoverable: the next segment starts a new
            # process. Going to "error" and staying there would turn one bad utterance into
            # a dead microphone.
            log.warning("recognition failed: %s (%s)", exc.code, exc.detail or exc.message)
            # Only while this call still owns the state. An answer that began playing while the
            # recogniser was still running put "speaking" there, and one failed segment of audio
            # does not get to announce an idle microphone over a voice still talking — the panel
            # would read "ready" while the room is not.
            if self._state == "recognising":
                self._set_state("idle", detail=f"{exc.code}: {exc.message}")
            return
        if self._state == "recognising":
            self._set_state("idle")

        if not recognition.ok:
            log.info("no speech in %d ms of audio (%s)", duration_ms, recognition.code)
            return

        self._bus.publish(
            "voice.transcript",
            VoiceTranscript(
                text=recognition.text,
                confidence=recognition.confidence,
                language=recognition.language,
                latency_ms=recognition.latency_ms,
                truncated=recognition.truncated,
                # The engine this pipeline would build *now*, not the one the startup probe
                # certified. ``status()`` already answers live for the same reason (ADR-019): a
                # live patch can move the recogniser between two sentences, and a transcript
                # that names the engine from startup attributes a sentence to a client that no
                # longer exists — which matters because the confidence numbers of the engines
                # are not on the same scale, and the UI shows the engine next to them.
                engine=_asr_engine(self._config, self._availability, self._data_dir),
            ),
        )
        log.info(
            "heard %r (confidence %s) from %d ms of audio",
            recognition.text,
            recognition.confidence,
            duration_ms,
        )
        await self._route(recognition.text)

    # ---------------------------------------------------------------------- the wake word

    async def _route(self, text: str) -> None:
        """Decide whether what was heard is a request, and run it if it is.

        With no wake word configured this is one line, and it is the line every build of this
        pipeline ran on before ADR-048: the recogniser answered, so somebody spoke.
        """
        matcher = self._wake
        if matcher is None:
            await self._submit(text)
            return

        match = matcher.match(text, armed=self._armed)

        if not self._armed:
            if match.kind != "wake":
                # Standby, and the room said something. This is the price of the wake word, paid
                # out loud: a microphone that hears everything and answers nothing looks exactly
                # like a microphone that hears nothing, and the near-miss line is the one that
                # turns "it never works" into "it heard 'maximum' — add that alias".
                if match.near:
                    log.info("not the wake word: %s (heard %r)", match.near, text)
                else:
                    log.debug("standby: %r is not the wake word", text)
                return
            self._arm(phrase=match.phrase, heard=text, command=match.command or None)
            if match.command:
                # "maximus allume la lumière" is one breath. Making someone say the request twice
                # because they got the name and the request into the same utterance would be a
                # wake word that costs a turn instead of saving one.
                await self._submit(match.command)
            return

        if match.kind == "sleep":
            self._disarm(phrase=match.phrase, heard=text, command=match.command or None)
            if match.command:
                # "…merci maximus" with a command in front of it: the thanks closes the exchange and
                # the thing in front of it still has to run.
                await self._submit(match.command)
            return
        if match.kind == "wake":
            # The name again, inside an exchange that is already open: not a request, and not a
            # no-op either — it is someone re-asserting that they are the one talking.
            self._touch()
            return
        self._touch()
        await self._submit(text)

    def _arm(self, *, phrase: str, heard: str, command: str | None = None) -> None:
        self._armed = True
        self._touch()
        self._publish_wake(
            armed=True, reason=f"heard {phrase!r}", phrase=phrase, heard=heard, command=command
        )

    def _disarm(
        self,
        *,
        phrase: str | None = None,
        heard: str | None = None,
        reason: str | None = None,
        command: str | None = None,
    ) -> None:
        """Put the microphone back to standby, and say which of the two ways it happened.

        Either the stop phrase was heard or nobody spoke; those are different sentences, and the
        chip and the log both need to tell them apart, because one of them means the phrases are
        wrong and the other one means the timeout is.

        ``command`` rides along when the stop phrase also carried a request — "allume la lumière
        merci maximus" closes the exchange *and* runs the head. The arm frame carries the command
        it woke on, and a sleep frame that dropped the one it ran would leave the two frames
        describing the same event in two different shapes.
        """
        self._armed = False
        self._armed_until = None
        self._publish_wake(
            armed=False,
            reason=reason or f"heard {phrase!r}",
            phrase=phrase,
            heard=heard,
            command=command,
        )

    def _reset_wake(self, reason: str) -> None:
        """End any exchange for a reason that is not a phrase, and say which.

        Three things do this: the microphone opened, the microphone closed, and the wake settings
        moved. None of them is a person speaking, so none of them belongs in `_disarm`, and all
        three leave a window holding a wake frame that is no longer true unless something says
        otherwise. Published only when a wake word is configured — with no matcher there is no
        exchange to end, and a frame about nothing would be noise.
        """
        self._armed = False
        self._armed_until = None
        if self._wake is not None:
            self._publish_wake(armed=False, reason=reason, phrase=None, heard=None)

    def _touch(self) -> None:
        """Push the fall-back-to-standby deadline out, without announcing it.

        Silent on purpose: an open exchange refreshes on every utterance, and a frame per
        utterance would be a stream of frames saying that nothing changed.

        ``wake_timeout_s = 0`` clears the deadline instead of setting one: the exchange then ends
        on the stop phrase and on nothing else, which is the arrangement the person at this
        machine asked for (ADR-048's amendment). Leaving `_armed_until` at None rather than at a
        time far in the future is deliberate — the capture loop's check reads "is there a
        deadline", and a deadline that does not exist is a fact the code states once instead of
        a number that happens to be big.
        """
        if not self._armed:
            return
        timeout = self._config.wake_timeout_s
        self._armed_until = None if timeout <= 0 else time.monotonic() + timeout

    def _publish_wake(
        self,
        *,
        armed: bool,
        reason: str,
        phrase: str | None,
        heard: str | None,
        command: str | None = None,
    ) -> None:
        self._bus.publish(
            "voice.wake",
            VoiceWake(armed=armed, reason=reason, phrase=phrase, heard=heard, command=command),
            # Not replayed: this is a moment with a reason attached, and the standing answer to
            # "is it armed right now" travels on `voice.status`, where a window that connects late
            # reads it (ADR-016).
            replay=False,
        )

    async def _submit(self, text: str) -> None:
        """Hand the words to the runtime, and say when it refused."""
        _turn_id, accepted = await self._runtime.submit(text)
        if not accepted:
            log.info("a turn is already running — the spoken request was refused")

    # ---------------------------------------------------------------------- speech

    async def _follow_turns(self, subscription: Subscription) -> None:
        """Watch the bus so answers can be read aloud.

        A listener rather than a callback from the runtime: the pipeline is one consumer of
        turns among several, and having it subscribe is what keeps the runtime from knowing
        anything about voice at all. The subscription is handed in, made in ``enable``.
        """
        try:
            while not self._stopping:
                event = await subscription.queue.get()
                if event.type == "token.delta" and event.turn_id:
                    self._answers.setdefault(event.turn_id, []).append(
                        str(event.payload.get("text", ""))
                    )
                elif event.type in {"turn.completed", "turn.cancelled", "turn.failed"}:
                    parts = self._answers.pop(event.turn_id, []) if event.turn_id else []
                    if event.type == "turn.completed" and self._config.auto_speak:
                        written = "".join(parts).strip()
                        if written:
                            # The transcript is Markdown (ADR-039) and the voice is not a reader of
                            # it: read the projection, keep the answer itself on screen.
                            spoken = speech_text(written)
                            if spoken:
                                if self._speaks_french():
                                    # The voice reads French prose where the screen shows
                                    # digits (ADR-190). The written answer, the history and
                                    # the store keep the digits — only the sentence handed to
                                    # the synthesiser changes — and a rule that throws must
                                    # never silence the answer it failed on.
                                    try:
                                        spoken = french_speech(spoken)
                                    except Exception:
                                        log.warning(
                                            "voice: the french speech layer failed — reading "
                                            "the answer exactly as written",
                                            exc_info=True,
                                        )
                                if len(spoken) < len(written):
                                    log.info(
                                        "speaking %d of the %d characters written — code and "
                                        "markup stay on screen",
                                        len(spoken),
                                        len(written),
                                    )
                                self._say(spoken)
                            else:
                                log.info(
                                    "nothing to speak: the answer was code and markup only "
                                    "(%d characters, on screen)",
                                    len(written),
                                )
        except asyncio.CancelledError:
            raise
        finally:
            self._bus.unsubscribe(subscription)

    def _say(self, text: str) -> None:
        if self._speak_task is not None and not self._speak_task.done():
            # One voice. A second answer waits rather than interleaving into a garbled
            # sentence — and waiting is logged, because a silent pause needs a reason.
            log.info("not speaking a second answer — still speaking the first")
            return
        self._speak_task = asyncio.create_task(self.speak(text))

    async def speak(self, text: str) -> Spoken:
        """Read one sentence aloud, gating the microphone for the duration."""
        tts = self._tts
        if tts is None:
            return Spoken(ok=False, code="no_shell")
        before = self._state
        self._speaking = True
        self._set_state("speaking")
        try:
            # Resolved per sentence, not cached: the language is a live setting, and the host
            # switches voice on a line of stdin, so the sentence after a pick is spoken by the
            # voice that language was chosen for.
            result = await tts.speak(text, voice=self._speech_voice())
        finally:
            self._speaking = False
            # The state goes back on the way out rather than after the try, so a sentence that
            # was cancelled — by a stop, by `disable`, by a live swap of the engine — does not
            # leave the panel reading "speaking" over a room that is silent.
            if self._state == "speaking":
                # Back to whatever the microphone's state was before this sentence, not to
                # "idle". Two cases the unconditional reset flattened: a capture path that died
                # while the assistant was talking left `error` behind, and an answer that has
                # now finished does not get to erase the one fact the panel was showing; and a
                # person who started another utterance while the answer was being written is
                # still being heard.
                #
                # `recognising` is held to the same rule as `speaking`, and it is the mirror of
                # the guard in `_recognise_now`: a segment that failed while this sentence played
                # was not allowed to write its own "idle" over a voice that was talking, so this
                # is the only place that write can still land. Restoring the state the recogniser
                # was interrupted out of would put "recognising" back on a panel whose recogniser
                # has already returned, and nothing would ever correct it. A recogniser still in
                # flight costs only a moment of "idle": it publishes its own state the second it
                # ends. An activity is not a condition to restore.
                if before in ("speaking", "recognising"):
                    self._set_state("idle" if self.running else "off")
                else:
                    self._set_state(before)
            # The window is measured from the last moment anyone was talking, and the assistant
            # talking counts. Without this, a 40-second answer spends a 12-second window before
            # the person gets a turn to speak again: the capture loop skips the deadline check
            # while `_speaking` is set, so nothing *disarms* mid-answer, but the deadline itself
            # has already passed by the time the answer ends, and the next sentence lands in
            # standby. That is the difference between "the window does not expire while it
            # answers" and "the answer does not cost me the window", and only the second one is
            # what the person experiences (ADR-048's amendment).
            self._touch()
        if not result.ok and result.code != "interrupted":
            log.warning("speech output failed: %s", result.code)
        return result

    async def interrupt(self) -> bool:
        """Stop the sentence being read aloud. Returns whether there was one to stop.

        This is the button a person presses when the answer has gone on too long, so it changes
        the one thing they asked about and nothing else: the microphone stays open, the wake
        window stays where it was, the answer stays on screen, and the conversation is not
        closed. ``speak()`` puts the state back on the way out — to whatever the panel showed
        before the sentence, which for the person who asked mid-answer is "idle" with the wake
        word still armed, and for one whose capture path died while the assistant was talking is
        still "error" — so no state is invented here.

        Idempotent rather than an error when nothing is talking: two windows can be open over one
        pipeline, and the second click should be silence, not a fault notice.
        """
        tts = self._tts
        task = self._speak_task
        if tts is None or task is None or task.done():
            return False
        await tts.interrupt()
        log.info("stopped reading an answer aloud, on request")
        return True
