"""Layered configuration: defaults < config.toml < environment.

Bad configuration fails at startup with a readable message, not at the first request.
"""

from __future__ import annotations

import logging
import os
import re
import tomllib
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError,
    ValidationInfo,
    field_validator,
    model_validator,
)

from .clock import normalise_zone
from .permissions.policy import EFFECTS

log = logging.getLogger("maximus.config")

LOOPBACK = {"127.0.0.1", "::1", "localhost"}

# The origins a packaged build is served from (ADR-014). A dev server origin is not here
# on purpose: it is ephemeral and must be requested by whoever started the backend.
TAURI_ORIGINS = ("tauri://localhost", "http://tauri.localhost", "https://tauri.localhost")


#: Which inference engine the main model runs on. ``strata`` is the one this application was
#: built against and the one it ships with; the others are what the person using it can point
#: it at instead. ``custom`` is an OpenAI-compatible server at an address the person names —
#: llama.cpp's ``llama-server``, vLLM, a corporate gateway — and it is a separate value rather
#: than an alias of ``openai`` because the settings panel has to be able to say *which*
#: endpoint it is about to send an API key to.
Engine = Literal["strata", "anthropic", "openai", "ollama", "custom"]

#: The endpoint each engine uses when ``base_url`` is left empty. Written down rather than
#: guessed at call time so the panel, the log and the client all name the same address.
#: Measured on this machine on 2026-10-18: Ollama 0.34.4 answers ``GET /api/version`` on
#: 127.0.0.1:11434 with ``{"version": "0.34.4"}``.
ENGINE_ENDPOINTS: dict[str, str] = {
    "strata": "http://127.0.0.1:8080",
    "anthropic": "https://api.anthropic.com/v1",
    "openai": "https://api.openai.com/v1",
    "ollama": "http://127.0.0.1:11434",
    "custom": "",
}

#: The environment variable each engine's key is conventionally kept in, read only when that
#: engine is the one selected — see ``_apply_env``.
ENGINE_KEY_ENV: dict[str, str] = {
    "anthropic": "ANTHROPIC_API_KEY",
    "openai": "OPENAI_API_KEY",
}

#: The endpoint each *voice* engine is asked at when the configuration leaves the address empty.
#: Its own map rather than a subset of ``ENGINE_ENDPOINTS`` because the two are different
#: endpoints on the same server — ``/v1/chat/completions`` against ``/v1/audio/speech`` — and a
#: shared table would invite someone to "fix" one by changing the other. Only ``openai`` is here:
#: ``system`` and ``piper`` have no address — the second runs inside this process against a model
#: file on disk — and there is no Anthropic entry because Anthropic serves no audio.
VOICE_ENGINE_ENDPOINTS: dict[str, str] = {
    "openai": "https://api.openai.com/v1",
}

#: The embedding model this build can run for retrieval (ADR-160). One member today, on purpose:
#: the settings row is a picker *before* there is a choice, because the value decides the shape
#: of every vector that goes into the collection — 768 numbers per chunk for this one, carried by
#: ``EMBEDDER_DIMENSIONS`` in ``rag/qdrant.py``. An embedder swapped in quietly is a collection
#: whose old vectors and new ones no longer line up, which is why the field waits for a restart
#: (``settings.RESTART_FIELDS``) and why the indexing half refuses to mix the two. The dict's keys
#: and this literal are one list spelled twice — the type because pydantic needs a literal and
#: the payload needs a number — pinned equal by a test.
Embedder = Literal["nomic-embed-text-v1.5"]


def _clean_credential(value: str) -> str:
    """One rule for every credential in the schema, spelled once (ADR-203).

    A key that is not printable ASCII cannot travel in an HTTP request header: httpx raises
    ``UnicodeEncodeError`` at client construction — not an ``EngineConfigError``, so nothing on
    the provider side ever caught it — and the usual way such a value arrives is a paste, where
    a no-break space (U+00A0) or a zero-width space copied from a web page sits *inside* the
    key where nobody can see it. Reproduced end to end on a real machine: the pasted key passed
    ``settings.check_engine`` (which never inspects the key), was committed and WRITTEN to
    ``settings.json``, the provider rebuild then died in httpx, and the poisoned in-memory value
    killed every later patch in the session and every later launch at boot's provider build.
    Refusing the value on the field — on all four ``settings.SECRET_FIELDS`` credentials — means
    none of that chain is entered.

    The sentence must never quote the value: a credential is never a log line's or a panel
    error's content in this build. And ends are different from the middle — ``"\\xa0".isspace()``
    is True, so ``strip()`` drops the padding a paste carries while an embedded artifact stays
    for the refusal to name.
    """
    cleaned = value.strip()
    if not cleaned.isascii() or any(not character.isprintable() for character in cleaned):
        raise ValueError(
            "a credential must be printable ASCII — an invisible character picked up from a "
            "paste (a no-break space is the usual one) cannot travel in a request header; "
            "clear the box and paste the key again"
        )
    return cleaned


class LLMConfig(BaseModel):
    engine: Engine = "strata"
    # Empty means "the endpoint this engine uses by default" (``ENGINE_ENDPOINTS``), not "no
    # endpoint". One default address for four engines is how a key ends up posted at a Strata
    # URL: the value that is right for Ollama is wrong for Anthropic, and the honest way to
    # hold that is to leave the choice to the engine rather than to hard-code one of them.
    # ``custom`` has no default on purpose — an engine whose whole point is an address the
    # person typed must refuse when they have not typed one, not pick a plausible one.
    base_url: str = ""
    #: A secret. It is never sent back to the page (``settings.describe`` masks it) and never
    #: written to a log line. It *is* written to ``settings.json`` under the data dir, in
    #: plain text, because that file is the only place this application has to remember a
    #: value across launches — the alternative is an OS credential store, which is a
    #: dependency and a platform assumption this build does not make.
    api_key: str = ""
    model: str = ""  # empty means "discover from the engine's own model list"
    timeout_s: float = Field(default=120.0, gt=0)
    connect_timeout_s: float = Field(default=5.0, gt=0)
    max_retries: int = Field(default=2, ge=0, le=5)
    # 2048 was not enough for the model actually on this machine: measured against Strata, a
    # reasoning model spent the whole budget on ``reasoning_content`` and finished with
    # ``length`` and zero answer characters. 8192 left room for a thinking phase and an
    # answer inside a 262 144-token context (also discovered, not assumed) — and the person
    # raised the shipped default to 32768 on 2026-11-11 (ADR-175): their number, their call,
    # inside a context that measures 262 144 with room to spare.
    max_tokens: int = Field(default=32768, gt=0)
    temperature: float = Field(default=0.6, ge=0.0, le=2.0)
    top_p: float | None = Field(default=None, gt=0.0, le=1.0)
    # "auto" leaves the decision to the server. Strata accepts "none" and "low" (measured:
    # "none" produced an answer with no reasoning channel at all), so this is a real lever —
    # but the default does not override the user's model without reason.
    # Anthropic has no such lever: it takes ``thinking: {type, budget_tokens}``, and the
    # provider maps each word onto a budget rather than dropping the request. Ollama has only a
    # boolean ``think``, so there the three words are one request (ollama.py).
    #
    # A Literal, and deliberately: the panel renders a control from these members
    # (``settings.options_for``) and pydantic refuses anything else, which is where the refusal
    # belongs. It used to be a free ``str``, and the page compensated by quietly rewriting
    # anything outside its own three-word list — so typing "high" on an Anthropic engine showed
    # "applied and saved" while sending "auto". The schema decides what a setting takes; the page
    # does not get to invent a value the backend never received.
    reasoning_effort: Literal["auto", "none", "low", "medium", "high"] = "auto"

    @field_validator("api_key")
    @classmethod
    def _credential_must_be_able_to_travel(cls, value: str) -> str:
        return _clean_credential(value)

    @property
    def resolved_base_url(self) -> str:
        """The endpoint this engine will actually be asked at, "" when nothing names one."""
        return (self.base_url or ENGINE_ENDPOINTS[self.engine]).rstrip("/")


class ServerConfig(BaseModel):
    # Assigning to a field must run the validators too. Without this, `--host 0.0.0.0`
    # on the command line slipped past the loopback guard below: the CLI sets these
    # fields after load_config() has already validated the file.
    model_config = ConfigDict(validate_assignment=True)

    bind_host: str = "127.0.0.1"
    port: int = Field(default=0, ge=0, le=65535)  # 0 = ephemeral, resolved at startup
    health_interval_s: float = Field(default=5.0, ge=1.0)
    # How often the engine's instrument panel is read for the performance graphs. 2 s is a
    # choice with a measured floor: the engine samples its own hardware about every 1.08 s
    # (measured 2026-10-17: two reads 30.12 s apart, the 60-sample buffer shifted by 28), so a
    # poll faster than about a second cannot learn anything new, and its own monitor tab polls
    # at a comparable rate — this one is the gentler of the two.
    perf_interval_s: float = Field(default=2.0, ge=0.5, le=60.0)
    ws_replay_size: int = Field(default=2048, ge=64)
    # How often the sidecar checks that the process which started it still exists. One
    # second is the compromise: an orphaned backend holds a loopback port and a live
    # token, so it should go quickly, and the check is a single syscall.
    parent_watch_s: float = Field(default=1.0, ge=0.2, le=60.0)
    allowed_origins: tuple[str, ...] = TAURI_ORIGINS

    @field_validator("allowed_origins")
    @classmethod
    def _exact_origins_only(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        seen: list[str] = []
        for raw in value:
            origin = raw.strip().rstrip("/")
            if not origin:
                continue
            if "*" in origin:
                msg = "the CORS allowlist must name exact origins; '*' is not allowed"
                raise ValueError(msg)
            if not origin.startswith(("http://", "https://", "tauri://")):
                msg = f"{raw!r} is not an origin — expected scheme://host"
                raise ValueError(msg)
            if origin not in seen:
                seen.append(origin)
        return tuple(seen)

    @field_validator("bind_host")
    @classmethod
    def _loopback_only(cls, value: str, info: ValidationInfo) -> str:
        # Widening the bind is possible but never accidental: it needs an explicit env
        # opt-in and leaves a warning in the log (SECURITY.md §1). The opt-in is read from the
        # environment the loader was handed — ``load_config`` passes its mapping as the validation
        # context — so the mapping in play is the one that decides, exactly as every other
        # ``MAXIMUS_*`` variable does; a bare ``ServerConfig(...)`` or a settings re-validation,
        # which pass no context, fall back to the process environment. Neither channel is
        # reachable from a settings patch: ``server.bind_host`` is in ``REFUSED_FIELDS``.
        env = info.context if isinstance(info.context, Mapping) else os.environ
        if value not in LOOPBACK and env.get("MAXIMUS_ALLOW_NON_LOOPBACK") != "1":
            msg = f"refusing to bind to {value!r}; Maximus is loopback-only by default"
            raise ValueError(msg)
        if value not in LOOPBACK:
            log.warning("binding to %s — non-loopback IPC explicitly enabled", value)
        return value


#: The Whisper sizes this product can load, in the order the settings panel lists them.
#:
#: A ``Literal`` rather than a free string for one reason beyond typo-catching: the settings layer
#: reads a picker's list off the field it edits (``settings.options_for``), so a size that is a
#: member of this type appears as a choice in the panel without a page being told about it, and a
#: size that is not one cannot be patched in at all. The list is duplicated on purpose in
#: ``voice.whisper.KNOWN_MODELS``, which carries the approximate weight of each size and is what
#: the loader and the fetch script work from — ``config.py`` cannot import from ``voice`` (the
#: package's own ``__init__`` reaches back into ``config`` through ``pipeline``, so the import would
#: be a cycle). The duplication is guarded by a test that fails if the two lists ever disagree,
#: which is the only way two lists in two files can be kept honest.
WhisperModelSize = Literal["tiny", "base", "small", "medium", "large-v3"]

#: The phrases that arm the microphone and put it back to sleep, named so that the shipped default
#: and the compatibility rule for the old name (:meth:`AppConfig._wake_word_follows_the_name`)
#: point at the same two tuples instead of retyping either. Both languages are in the sleep list on
#: purpose — the recogniser answers in whichever language it guessed, and someone who switches to
#: English mid-exchange should not have to edit a config file to stop the microphone listening.
DEFAULT_WAKE_WORDS: tuple[str, ...] = ("maximus",)
# The stop phrases ship as the neutral pair, one per language. A person who says a different
# spelling of the name — or a different phrase outright — writes it in the panel; the compatibility
# rule above follows a file that holds only the old default. Someone who says either shipped
# phrase, in either language, stops the mic.
DEFAULT_SLEEP_WORDS: tuple[str, ...] = ("merci maximus", "thank you maximus")


class VoiceConfig(BaseModel):
    """Speech in and speech out.

    The defaults are the values this machine was measured with, not aspirations: 16 kHz mono
    s16le is what the installed recogniser consumes natively, and the VAD threshold is set by
    replaying real captures through the shipped ``Vad`` — see ``voice/vad.py`` for the
    numbers and for why an earlier, much lower default was wrong. What the machine *has* —
    devices, voices, the recogniser's language, which microphone the operating system
    prefers — is never configured at all; ``voice.availability`` asks for it at startup and
    advertises only what answers.

    ``enabled`` starts the microphone at launch. It is deliberately not a live setting: a
    patch that opened a microphone the user did not touch would be a privacy surprise
    dressed up as a preference change, so turning the mic on is an explicit command from the
    UI.
    """

    enabled: bool = False
    # Empty means "discover it". ffmpeg is looked for in the bundle's own `tools\ffmpeg` first and
    # then on PATH and in %SystemRoot% (voice/capture.py:find_ffmpeg, ADR-142); powershell.exe is
    # looked up on PATH and in %SystemRoot%. A configured path that does not exist is reported, not
    # ignored — an explicit choice that points at nothing is a problem to name, not a hint to
    # work around.
    ffmpeg_path: str = ""
    powershell_path: str = ""
    # Empty means "use the microphone the operating system calls the default", which is asked
    # for at startup (voice/hosts/default-input-host.ps1) and matched against the names
    # ffmpeg can open — not guessed from ffmpeg's ordering, which is unrelated to the user's
    # choice (measured: the two enumerate the same devices in opposite orders). A name here
    # overrides it, and naming a device that is not there is an error with the name in it,
    # never a silently dead microphone.
    capture_device: str = ""
    #: One rate, and a ``Literal`` rather than a range. Every consumer of the frames measures
    #: them in bytes: ``audio.BYTES_PER_MS`` is 32 because the stream is 16 kHz s16le mono, the
    #: frame reader cuts ``frame_ms * 32`` bytes, and the VAD turns a frame back into
    #: milliseconds by dividing by that same 32. Capture at 48 kHz and each "30 ms" frame is
    #: really 10 ms, so segments open and close three times too often and ``max_segment_ms``
    #: cuts a sentence a third of the way through. Whisper is the other half: its client takes a
    #: ``sample_rate`` argument and ignores it, because it was told the capture is 16 kHz. A
    #: range here was a knob that broke the microphone for any value but its default, which is
    #: the shape of value this schema already refuses at startup.
    sample_rate: Literal[16_000] = 16_000
    frame_ms: int = Field(default=30, ge=10, le=200)
    # Measured by replaying captures through the shipped Vad: 0.01 let three seconds of an
    # empty room open a segment on the default device, 0.03 let nothing through, and
    # synthesised speech (frame p90 0.15-0.17) still opened and closed at 0.03. A per-device
    # calibration is the honest fix for a loud room; this is the number that works here.
    vad_threshold: float = Field(default=0.03, gt=0.0, lt=1.0)
    vad_open_ms: int = Field(default=180, ge=30, le=2_000)
    # How long a pause may sit inside one utterance. 700 was too short on this machine: a
    # 2026-10-16 session split one sentence in two — "Non, ne le sucrez pas, mais donne-moi le
    # listing du contenu du..." (5400 ms) and "répertoire MSI dans le disque C." (3930 ms) — and
    # the user asked for time to finish a sentence. 1500 covers a thinking pause; the recogniser
    # is billed once instead of twice.
    vad_hangover_ms: int = Field(default=1_500, ge=100, le=5_000)
    vad_min_speech_ms: int = Field(default=350, ge=100, le=5_000)
    # Raised with the hangover, not after it: the two halves of that split sentence total 9330 ms,
    # so a 1500 ms hangover against an 8000 ms ceiling would just move the cut to the ceiling.
    # Nothing in the log ever reached the old 8000 (the longest single utterance measured 6300 ms),
    # and the recogniser's own cost grows with segment length, so 15000 is room, not a target.
    max_segment_ms: int = Field(default=15_000, ge=1_000, le=60_000)
    # Audio kept from just before a segment opens, so the consonant that started the word is
    # in what the recogniser sees. A frame-count choice, not a measured one.
    preroll_ms: int = Field(default=240, ge=0, le=2_000)
    # The language of the voice conversation, in one word: what the recogniser is told to
    # expect, which synthesis voice is preferred, and which language the assistant answers in.
    # It defaults to `fr` on this machine rather than to "detect it", because detection was
    # measured and lost: two live utterances through the microphone came back as an invented
    # English sentence and as `'0.5℃ 0.5℃ 0.2℃ 0.5℉ 0.5℉'` with the language reported as `nn`
    # (Norwegian Nynorsk) at 0.62 — Whisper inventing a language when the audio is too faint to
    # identify one. A pinned language cannot fix faint audio, but it stops the engine from
    # guessing wrong out loud. `""` puts detection back: per-segment for Whisper, the machine's
    # own recogniser for System.Speech, and no instruction about the answer's language.
    language: str = "fr"
    # ------------------------------------------------------------------ speech output
    # Which engine turns the answer into sound. ``piper`` is a local neural voice, on CPU, with no
    # network at run time and no dependence on what Windows happens to have installed; ``system``
    # is this machine's own synthesiser (System.Speech through a PowerShell host) and is what the
    # product shipped with until ADR-101; ``openai`` is any server speaking the OpenAI
    # ``POST /v1/audio/speech`` shape — OpenAI itself, or a local one the person points at;
    # ``none`` writes no sound at all. There is no Anthropic entry because Anthropic serves no
    # audio: offering it would be a control that answers nothing, which is the failure mode every
    # other choice in this file exists to avoid.
    #
    # ``piper`` is the default, and that is a behaviour change stated rather than slipped through:
    # a build packaged without the extra, or a machine where nobody has run
    # ``scripts/fetch-piper-voices.py``, now has *no* speech output until one of those is done,
    # and says which. It does not fall back to System.Speech behind the person's back — the
    # availability report and the settings row name the missing half, in the same shape as a
    # missing ffmpeg or unfetched Whisper weights. ``system`` stays selectable, and stays the row
    # to pick on a machine that cannot carry the extra.
    # Declaration order is panel order, so the default is written first — the same rule that puts
    # ``strata`` first in ``LLMConfig.engine`` and lets the picker offer it without a page having
    # to know which engine is current.
    tts_engine: Literal["piper", "system", "openai", "none"] = "piper"
    # Empty means "the endpoint that engine uses by default" for ``openai``
    # (https://api.openai.com/v1) and "not configured" for a server with no public default.
    tts_base_url: str = ""
    tts_api_key: str = ""
    #: The model an HTTP engine is asked for. Empty is refused by name rather than guessed at:
    #: this build has never seen a speech endpoint it could ask for a default, and picking a
    #: model name that the server behind the address does not serve is a failure the person finds
    #: out about by hearing nothing. The panel's placeholder names the documented one.
    tts_model: str = ""
    # The voice *name*, which is a different namespace per engine: a System.Speech voice is
    # "Microsoft Hortense Desktop", a Piper voice is "fr_FR-siwis-medium" (the file name in
    # ``<data dir>/models/piper``, and the name the language picker is built from), an OpenAI
    # speech voice is "alloy". One field because it is one control in the panel; the hint says
    # which namespace is in play, and the engine that gets a name it does not know says so out
    # loud rather than falling back to a voice nobody chose.
    #
    # Empty is not a gap for Piper: the voice is then chosen from ``[voice].language`` against the
    # locales the installed voices report for themselves, which is the same selection the panel's
    # language picker uses. There is no second Piper-specific voice field, and no map of
    # language-to-voice to keep in step with it.
    tts_voice: str = ""
    tts_rate: int = Field(default=0, ge=-10, le=10)
    tts_volume: int = Field(default=100, ge=0, le=100)
    auto_speak: bool = True
    #: Whether a French conversation's digits are read as prose before synthesis: `16h30`
    #: spoken *seize heures trente*, `14/07/2026` spoken as its date, `19,99 €` as a price
    #: (ADR-190). The language chip is the gate — the layer runs only when the conversation
    #: language is French — and off here means the voice reads exactly what it read before
    #: this line existed. Nothing written is touched either way: this changes only the
    #: sentence handed to the synthesiser.
    french_speech: bool = True
    # ------------------------------------------------------------- the wake word (ADR-048, ADR-197)
    # Whether the microphone waits for a name before speech becomes a request. **On by default
    # since 2026-11-16: the person at the machine heard the gate-off default on a fresh VM — the
    # chip went straight to listening and the room's speech started conversations — and ruled the
    # other way ("make the wake word enabled a default").** The old comment held that this was
    # "their choice to make and not a default to hand out"; they have now made it, aloud, for every
    # install, and the choice is recorded here rather than left for each settings.json to find.
    # The cost the old comment named is still the cost: with the gate on, the recogniser runs on
    # every utterance the room produces (a word cannot be matched before it has been heard), and
    # any sentence that *starts* with the name starts a conversation — which is the arrangement a
    # wake word *is*. `[voice].enabled` itself stays false: the microphone remains opt-in, and the
    # gate only speaks once the person has opened it.
    wake_word: bool = True
    #: The words that arm it. Compared accent-free and case-free, and only at the *start* of an
    #: utterance, so "va chez maximus" stays a sentence about a shop instead of an invocation.
    wake_words: tuple[str, ...] = DEFAULT_WAKE_WORDS
    #: The words that put it back to sleep, matched on their own or at the *end* of an utterance
    #: ("allume la lumière merci maximus" is a command and a goodbye in one breath).
    sleep_words: tuple[str, ...] = DEFAULT_SLEEP_WORDS
    #: How long the microphone stays armed while nobody talks. **0 means never**: the exchange
    #: stays open until the stop phrase is said, which is what "say the name, then talk" means to
    #: a person — an answer that takes half a minute, or a pause to think, must not cost them the
    #: exchange and make them say the name again for every sentence (ADR-048's amendment).
    #: A positive value is the other arrangement, and it exists for a room that goes quiet without
    #: saying the phrase: it finds its way back to standby by itself, rather than turning whatever
    #: the room says next into a request nobody made.
    wake_timeout_s: float = Field(default=0.0, ge=0.0, le=600.0)
    asr_timeout_s: float = Field(default=20.0, ge=2.0, le=120.0)
    # Which recogniser answers. `auto` picks Whisper when its weights are on disk and the
    # installed desktop recogniser otherwise — a choice made by measurement, not taste: on
    # synthesised sentences read by this machine's own voices (`scripts/asr-bench.py`), the
    # installed recogniser heard 42% of content words because it only speaks fr-FR and heard
    # 0% of the English ones, Whisper `base` heard 92%, and `tiny` heard 83%. `system` pins the
    # old behaviour, `whisper` fails loudly when the optional extra is missing rather than
    # falling back to a recogniser the person just declined, and `none` turns speech input off
    # without touching capture or synthesis. The shipped default is ``whisper`` (ADR-198, this
    # machine's setting): the portable payload carries the ``base`` weights (the whisper step in
    # ``scripts/package.ps1``), so the default says out loud what ``auto`` would measure on an
    # install this build ships — and fails loudly on a checkout missing the extra instead of
    # falling back to the recogniser that heard 0% of the English sentences above.
    asr_engine: Literal["auto", "system", "whisper", "openai", "none"] = "whisper"
    # Which server ``asr_engine = "openai`` asks, and with what. The shape is OpenAI's
    # ``POST /v1/audio/transcriptions`` (multipart WAV, ``model``, ``language``, and a JSON
    # answer carrying ``text``), which is also what several local servers expose, so "openai"
    # names a protocol rather than a company — the same reason ``llm.engine = "custom"`` exists.
    asr_base_url: str = ""
    asr_api_key: str = ""
    asr_model: str = "whisper-1"
    # A size, not a path: the product only loads conversions it knows the shape of, and an
    # unknown name is reported with the list attached. `base` is the default because it is the
    # smallest size that beat the installed recogniser in both languages; `tiny` is faster
    # (890 ms against 1788 ms median here) and gave up "Rotterdam" on clean audio, which is a
    # worse trade against a real microphone than against a synthesised one. ADR-198 kept this at
    # ``base`` on the person's explicit exclusion — the dev machine runs ``small``, but the model
    # size was named as an exception to the dev-settings-as-default ask, so the weight this build
    # ships with stays ``base`` and the payload size does not move.
    #
    # The type is a Literal so the panel can offer the whole list — including the sizes nobody has
    # fetched — and say next to each one whether this machine has it. Nothing here downloads a
    # model: `voice.whisper.load_model` passes `local_files_only=True`, and a size with no weights
    # on disk is reported as a choice the person has to finish by hand
    # (`voice.whisper.fetch_hint` names the command, or the directory to copy into on a packaged
    # build, where there is no `uv` to run it with).
    whisper_model: WhisperModelSize = "base"
    # The advanced pin, for a run nobody sits in front of a chip for. `[voice].language` wins
    # when it is set, so this one only decides anything when `language` is empty. Empty in both
    # places means "detect it per segment", and the transcript still reports what the engine
    # believes it heard — which is how the `nn` measurement above was noticed at all.
    whisper_language: str = ""
    # Threads one inference may use. Not zero: left alone, CTranslate2 takes every core on the
    # machine, and this one is also capturing audio and holding a conversation turn.
    whisper_threads: int = Field(default=4, ge=0, le=32)

    @field_validator("tts_api_key", "asr_api_key")
    @classmethod
    def _credentials_must_be_able_to_travel(cls, value: str) -> str:
        return _clean_credential(value)

    @field_validator("wake_timeout_s")
    @classmethod
    def _a_window_or_none(cls, value: float) -> float:
        """``0`` means "never falls back on silence"; anything under two seconds is a mistake.

        The gap between 0 and 2 is refused rather than rounded, because the two ends mean opposite
        things and a value in the gap reads like a choice someone made. A half-second window would
        put the microphone back to standby before the person has drawn breath, which is the failure
        the whole feature exists to avoid — and `0` is now a real setting rather than a way of
        writing "very long", so it cannot double as the floor.
        """
        if 0 < value < 2.0:
            msg = (
                "[voice].wake_timeout_s must be 0 (stay armed until the stop phrase) or at least "
                f"2 seconds; got {value}"
            )
            raise ValueError(msg)
        return value

    def spoken_language(self) -> str:
        """The one language this conversation runs in, or "" when nobody pinned one.

        ``language`` is the plain answer and ``whisper_language`` the advanced pin, so the
        effective value is the first non-empty of the two. Every consumer — the argument handed
        to the recogniser, the synthesis voice chosen by locale, the instruction about the
        language of the answer — reads it through here, because three places each deciding that
        precedence is three chances to disagree about what the user picked.
        """
        return self.language or self.whisper_language

    @property
    def resolved_tts_base_url(self) -> str:
        """Where speech output is asked, "" when the chosen engine has no default to fall back on.

        Same rule as ``LLMConfig.resolved_base_url``, and for the same reason: the address belongs
        to the engine, so an empty field means "the one that engine uses", not "nowhere". The
        callers that *act* on this read it through here — the probe, the pipeline, the settings
        patch — so the default is stated once; ``VoiceConfig.tts_base_url`` itself stays empty,
        which is what lets the panel show an empty box with the default in its placeholder instead
        of a value the person never typed.
        """
        return (self.tts_base_url or VOICE_ENGINE_ENDPOINTS.get(self.tts_engine, "")).rstrip("/")

    @property
    def resolved_asr_base_url(self) -> str:
        """The same sentence for speech input."""
        return (self.asr_base_url or VOICE_ENGINE_ENDPOINTS.get(self.asr_engine, "")).rstrip("/")


#: The verdicts this build ships at the settings layer (ADR-198): this machine's rulings written
#: into the default, so a fresh install's tools are available from its first turn. The 91
#: ``corresync:`` rows are byte-for-byte that server's ADR-157 floor in ``mcp/registry.py`` — the
#: anti-drift pin in ``tests/test_mcp.py`` keeps the shipped map and the floor one agreement —
#: and the ``playwright:browser_evaluate`` row restates the floor's global line for that tool at
#: the settings layer. The four ``dcc-mcp:`` rows are rulings for a server this build does not
#: carry: they change nothing until a ``dcc-mcp`` row exists, and they ship so the map is the
#: machine's map. Everything here is ordinary settings state — the panel's tier picker writes
#: into this same map, and a saved settings file replaces the whole default wholesale.
DEFAULT_CLASSIFICATION: dict[str, str] = {
    "corresync:account_add": "reversible-write",
    "corresync:account_add_commit": "destructive",
    "corresync:account_discover": "read-only",
    "corresync:account_list": "read-only",
    "corresync:account_remove": "reversible-write",
    "corresync:account_remove_commit": "destructive",
    "corresync:account_rename": "reversible-write",
    "corresync:account_rename_commit": "reversible-write",
    "corresync:account_show": "read-only",
    "corresync:account_status": "read-only",
    "corresync:agenda_list": "read-only",
    "corresync:calendar_cancel": "reversible-write",
    "corresync:calendar_cancel_commit": "destructive",
    "corresync:calendar_create": "reversible-write",
    "corresync:calendar_create_commit": "reversible-write",
    "corresync:calendar_list": "read-only",
    "corresync:calendar_list_folders": "read-only",
    "corresync:calendar_update": "reversible-write",
    "corresync:calendar_update_commit": "destructive",
    "corresync:conversation_create": "reversible-write",
    "corresync:conversation_create_commit": "reversible-write",
    "corresync:conversation_membership": "read-only",
    "corresync:conversation_membership_commit": "reversible-write",
    "corresync:event_acknowledge": "reversible-write",
    "corresync:events_list": "read-only",
    "corresync:mail_create_draft": "reversible-write",
    "corresync:mail_create_draft_commit": "reversible-write",
    "corresync:mail_delete": "reversible-write",
    "corresync:mail_delete_commit": "destructive",
    "corresync:mail_get_attachment": "read-only",
    "corresync:mail_get_attachment_commit": "read-only",
    "corresync:mail_get_body": "read-only",
    "corresync:mail_get_body_commit": "read-only",
    "corresync:mail_list": "read-only",
    "corresync:mail_list_folders": "read-only",
    "corresync:mail_move": "reversible-write",
    "corresync:mail_move_commit": "reversible-write",
    "corresync:mail_search": "read-only",
    "corresync:mail_search_all": "read-only",
    "corresync:mail_send": "reversible-write",
    "corresync:mail_send_commit": "destructive",
    "corresync:mail_send_draft": "reversible-write",
    "corresync:mail_send_draft_commit": "reversible-write",
    "corresync:mail_set_read_state": "read-only",
    "corresync:mail_set_read_state_commit": "reversible-write",
    "corresync:message_conversations": "read-only",
    "corresync:message_delete": "reversible-write",
    "corresync:message_delete_commit": "destructive",
    "corresync:message_edit": "reversible-write",
    "corresync:message_edit_commit": "destructive",
    "corresync:message_get": "read-only",
    "corresync:message_get_attachment": "read-only",
    "corresync:message_get_attachment_commit": "read-only",
    "corresync:message_get_commit": "read-only",
    "corresync:message_list": "read-only",
    "corresync:message_react": "reversible-write",
    "corresync:message_react_commit": "destructive",
    "corresync:message_search": "read-only",
    "corresync:message_send": "reversible-write",
    "corresync:message_send_commit": "destructive",
    "corresync:message_sync": "read-only",
    "corresync:monitor_status": "read-only",
    "corresync:saved_queries_list": "reversible-write",
    "corresync:saved_queries_purge": "reversible-write",
    "corresync:saved_queries_purge_commit": "destructive",
    "corresync:saved_query_delete": "reversible-write",
    "corresync:saved_query_delete_commit": "destructive",
    "corresync:saved_query_run": "read-only",
    "corresync:saved_query_save_calendar": "reversible-write",
    "corresync:saved_query_save_commit": "destructive",
    "corresync:saved_query_save_mail": "reversible-write",
    "corresync:saved_query_show": "read-only",
    "corresync:settings_show": "read-only",
    "corresync:settings_update": "reversible-write",
    "corresync:settings_update_commit": "destructive",
    "corresync:task_complete": "reversible-write",
    "corresync:task_complete_commit": "destructive",
    "corresync:task_create": "reversible-write",
    "corresync:task_create_commit": "reversible-write",
    "corresync:task_delete": "reversible-write",
    "corresync:task_delete_commit": "destructive",
    "corresync:task_get": "read-only",
    "corresync:task_list": "read-only",
    "corresync:task_list_all": "read-only",
    "corresync:task_lists": "read-only",
    "corresync:task_reopen": "reversible-write",
    "corresync:task_reopen_commit": "reversible-write",
    "corresync:task_search": "reversible-write",
    "corresync:task_sync": "reversible-write",
    "corresync:task_update": "reversible-write",
    "corresync:task_update_commit": "destructive",
    "dcc-mcp:call": "reversible-write",
    "dcc-mcp:describe": "reversible-write",
    "dcc-mcp:load_skill": "reversible-write",
    "dcc-mcp:search": "reversible-write",
    "playwright:browser_evaluate": "code-execution",
}


class McpConfig(BaseModel):
    """Tool servers: reused from what the user already configured, never installed (ADR-022).

    The defaults are what this machine was measured to have, and every one of them is
    checked against the machine at startup rather than trusted: ``servers`` names servers
    that *may* start, and a name no configuration defines is a problem line, not a failure.

    ``pins`` is the part that is not a courtesy. The user's own entry says
    ``@playwright/mcp@latest``, and a floating version means the tool list — the thing the
    permission table is written against — can change between two launches of the same
    build. Maximus therefore refuses to start a package-runner whose version floats, and the
    pin lives here, in a file the user reads, rather than in an edit to someone else's
    configuration.

    ``classify`` and ``register_tools`` are the escape hatches for a server this build has
    not read: an unknown tool is unavailable until someone says what it does, in writing.
    Since ADR-157 the writing can come from the tools panel as well as from this file: the
    panel's tier picker stages a ``server:tool`` entry into the settings overlay, which the
    startup fold lands here. Since ADR-198 ``classify`` ships a written map already —
    ``DEFAULT_CLASSIFICATION`` above carries the verdicts for the servers this build names —
    and the hatch stays the way to change or add any one of them.
    """

    enabled: bool = True
    servers: tuple[str, ...] = ("playwright",)
    pins: dict[str, str] = Field(default_factory=dict)
    # Not empty out of the box (ADR-198): DEFAULT_CLASSIFICATION above is the default, and a
    # saved settings file replaces the whole map — the panel's picker entries included.
    classify: dict[str, str] = Field(default_factory=lambda: dict(DEFAULT_CLASSIFICATION))
    # Not named `register`: pydantic's BaseModel already has that attribute, and a field
    # that shadows it is a warning the user has to read every launch.
    register_tools: tuple[str, ...] = ()
    connect_timeout_s: float = Field(default=30.0, ge=2.0, le=300.0)
    call_timeout_s: float = Field(default=60.0, ge=1.0, le=600.0)
    # A page snapshot is routinely tens of kilobytes. The bound is a context-window
    # decision, and the truncation is stated inside the text the model reads.
    max_result_chars: int = Field(default=12_000, ge=500, le=200_000)
    # How many times one turn may call tools before the backend closes the loop. A model stuck
    # navigating in circles should end with an answer, not with the token budget — but the ceiling
    # has to sit above real work, and 6 did not. Measured 2026-10-16: six turns hit 6 in one day,
    # and the log for the 18:11 one is six *different* shell commands (calls 5-10 on the session
    # grant), each exiting 0, 0.4-8.6 s apiece — a multi-step job cut off in the middle, not a
    # loop. Raising it to 12 did not settle it either: three voice turns searching for a flight hit
    # 12 the same evening (19:10:36, 19:12:23, 19:14:05), each burning all twelve rounds in about
    # thirty seconds. What made 12 worth raising is not the count but what happens at it: the loop
    # now closes and the model is asked to answer from the results it already has, so hitting the
    # ceiling costs a shorter answer instead of the whole job (ADR-042's amendment). The circles
    # case is caught by the repeat guard in ``agent/runtime.py``, which fires when one call is
    # requested ``repeat_limit`` times over whatever this number says.
    #
    # The upper bound was 60, which was a guess about what "real work" costs and turned out to be a
    # wall for exactly the jobs this setting exists for: asked for a ceiling, the answer given was
    # "sixty, and no higher". It is now open to a million, which in practice means "as many as it
    # takes" — and the thing that ends a runaway turn is not this number anyway. Three other guards
    # do that work: ``REPEAT_LIMIT`` — the default of ``repeat_limit`` below, whose row this
    # field grew at ADR-200 — closes the loop when the *same* call is asked for its limit-th
    # time, ``call_timeout_s`` bounds each call inside a round, and the context
    # the rounds pile up ends the turn by itself. A large value buys a long job; it costs that a
    # model circling through *different* calls is stopped only by the context, a timeout, or a hand
    # on the stop button.
    #
    # The default moved 20 → 100 at ADR-198 — this machine runs 100, and the ask was the dev
    # window's settings as the shipped ones. The three guards above are what end a runaway turn
    # here exactly as they did at 20; the number only decides how much multi-step work fits before
    # the "answer from what you have" close.
    max_rounds: int = Field(default=100, ge=1, le=1_000_000)
    # How many times ONE conversation may request the exact same call — same name, same
    # arguments — before the repeat guard closes the loop (ADR-200). The guard was a constant
    # nobody could reach while the person was watching it fire; this is the row they asked for.
    # The Nth identical request is refused BEFORE it runs, so 3 lets a call be asked twice and
    # stops the third ask — the shipped default is the number the guard has always used, moved
    # onto the wire, not a new policy. Live rather than restart-required for the reason its
    # neighbours in ``settings.apply_limits`` carry: it bounds how a turn behaves, never which
    # calls are allowed. The edges mirror ``max_rounds`` beside it: 1 is degenerate but honest —
    # "no tool repeats in this conversation" — and must mean that rather than crash; 0 would
    # close the loop on a tally of nothing; a million and one is a typo past meaning.
    repeat_limit: int = Field(default=3, ge=1, le=1_000_000)
    # How long one desktop call may wait for the machine to go quiet before it is dropped
    # (ADR-067). The desktop server refuses a call while a real hand is on the mouse or keyboard,
    # and its own lockout is ten seconds from the last physical event — a literal in the pinned
    # package with no flag and no key for it. So the wait cannot be shortened, only bounded: this
    # is how long Maximus is willing to keep asking. 30 buys three lockouts' worth of patience,
    # which is enough for a person to answer a card and take their hands off; 0 turns the feature
    # off and every held call fails the way it used to, with the server's reason in the result.
    # Live rather than restart-required because it bounds a wait, not a reach — the same class as
    # the other three in ``settings.apply_limits``.
    desktop_wait_s: float = Field(default=30.0, ge=0.0, le=300.0)

    @field_validator("classify")
    @classmethod
    def _known_effects(cls, value: dict[str, str]) -> dict[str, str]:
        bad = {name: effect for name, effect in value.items() if effect not in EFFECTS}
        if bad:
            msg = f"[mcp].classify values must be one of {', '.join(EFFECTS)}; got {bad!r}"
            raise ValueError(msg)
        return value


class PermissionsConfig(BaseModel):
    """Exact-name overrides of the effect defaults. Read at startup, never widened live.

    A settings patch that could relax this table would be a permission system whose weakest
    part is its own interface, so these three lists are restart-required by construction.
    """

    allow: tuple[str, ...] = ()
    confirm: tuple[str, ...] = ()
    deny: tuple[str, ...] = ()
    # Silence is not consent: when this expires, the call is refused and the card stops
    # working. Generous by default because the question is asked while the user is doing
    # something else, and a refusal they never saw is the worst outcome of the three.
    approval_timeout_s: float = Field(default=120.0, ge=5.0, le=3_600.0)
    # The audible half of that "doing something else" (ADR-153). The shipped cue is the
    # person's own recording — ``maximus/assets/approval-quack.wav``, the ``mac-quack.mp3``
    # they handed over and ordered the default on 2026-11-11 (ADR-175); the "no third-party
    # media it cannot license" law stands and this is not Apple's file — and it fires only
    # where a card is genuinely asked. Live like the timeout above: these two change how
    # loudly the ask arrives, never what may be asked, so no restart is owed.
    approval_sound: Literal["off", "quack"] = "quack"
    approval_sound_file: str = ""

    # The security journal's two dials (ADR-194, the person: "it must be time stamped and the
    # journal must rotate every 30 days … i'm ok to loose event that are more than 30 days old
    # if i opt-in"). The window is the person's fork (a): a READ bound, thirty days wide by
    # default, applied to both halves of every panel read. The purge is fork (b): an opt-in,
    # default off — nothing on this machine is deleted by a clock until the person says so —
    # and it reaches ``grant_events`` rows only, never the settled-call rows the transcript
    # still reads as its activity witness.
    journal_days: int = Field(default=30, ge=1, le=3650)
    journal_purge_days: int = Field(default=0, ge=0, le=3650)

    @field_validator("approval_sound_file")
    @classmethod
    def _wav_only(cls, value: str) -> str:
        if value and not value.lower().endswith(".wav"):
            msg = "approval_sound_file must name a .wav file (or be empty for the duck quack)"
            raise ValueError(msg)
        return value

    @model_validator(mode="after")
    def _purge_not_inside_the_window(self) -> PermissionsConfig:
        """The panel must never show a call whose granting act has already been deleted.

        A purge horizon inside the shown window is exactly that hole, so the combination is
        refused with its own sentence rather than discovered a month later as a missing row.
        Equal or wider is the person's own business — and zero, the default, is none at all.
        """
        if 0 < self.journal_purge_days < self.journal_days:
            msg = (
                "permissions.journal_purge_days cannot sit inside permissions.journal_days: the"
                f" panel shows {self.journal_days} days, and purging at"
                f" {self.journal_purge_days} would delete granting acts the panel is still"
                " listing calls for — set the purge at least as wide as the window, or 0 for"
                " never"
            )
            raise ValueError(msg)
        return self


class MemoryConfig(BaseModel):
    """Derived memory: what a turn may be told about the user, and how much of it.

    Recall is on by default because a memory nobody consults is a memory that only costs
    disk. ``enabled`` is live rather than restart-required because turning recall off removes
    context rather than granting capability, and someone who wants a clean prompt should not
    have to restart the assistant to get one. The store is opened either way: switching memory
    off is a decision about what gets *used*, and it must not make what is already stored
    invisible, uncorrectable and undeletable.

    ``remember_tool`` is the one capability question here and it is frozen for a restart: it
    decides whether the model is offered a way to write into the user's memory, and a
    settings patch that could add or remove a tool mid-session would be a permission system
    whose weakest part is its own interface.
    """

    enabled: bool = True
    recall_limit: int = Field(default=6, ge=0, le=25)
    # Characters of recalled memory one prompt may carry. A bound, not a target: six facts
    # of a sentence each is fine, six paragraphs are not.
    recall_max_chars: int = Field(default=1_200, ge=100, le=8_000)
    remember_tool: bool = True


class DreamConfig(BaseModel):
    """Overnight consolidation: what it may read, how much it may spend, and who decides.

    Off by default. A background job that calls the model, reads the user's whole
    conversation history and writes into their memory is not something to switch on by
    absence of objection, and the brief's own rule — the system stays useful when optional
    components are missing — means nothing else in Maximus depends on it.

    ``auto_commit`` is the one capability question here and it is restart-required, for the
    same reason ``memory.remember_tool`` is: it decides whether a memory can enter the store
    while nobody is looking. Even when it is on, a candidate that collides with something the
    *user* said is never committed — it is parked for a person, because "the overnight run
    decided" is not a resolution of a contradiction.

    The limits are resource limits, not tuning knobs for output quality: a job that reads
    every episode ever stored and calls the model until the context is gone is a job that
    starves the interactive assistant sharing one single-slot inference server.
    """

    enabled: bool = False
    # Local wall-clock "HH:MM", or empty for no automatic run. Deliberately not cron: a
    # desktop assistant runs when the machine is on, and a schedule nobody can read in the
    # settings panel is a schedule nobody trusts.
    schedule: str = "03:30"
    # Only start when nothing else is using the assistant: no turn in flight, no microphone
    # open, nothing being spoken. The inference server has one slot (ADR-011) and a nightly
    # job must not be the reason a question took a minute to start.
    idle_only: bool = True
    # Make up the most recent scheduled hour at launch when nothing ran since it — the machine
    # was off, or asleep, or this was the first launch after dream was switched on. On by
    # default because a desktop machine is off at 03:30 more often than it is on, and a schedule
    # that silently skips those nights is a schedule that quietly does nothing. One run per
    # launch, through the same idle gate as a scheduled run, and a run that started and failed
    # still counts as that hour's run (the sweep resumes from its checkpoint, so the backlog is
    # not lost — see dream/scheduler.py).
    catch_up: bool = True
    # What the *scheduled* run does. A run asked for from the UI defaults to dry-run
    # whatever this says — see ``DreamRunCommand``.
    dry_run: bool = False
    auto_commit: bool = False
    # Completion tokens one job may spend, counted from the provider's own usage report.
    token_budget: int = Field(default=60_000, ge=1_000, le=1_000_000)
    # Conversation records one job will read. Unconsolidated episodes accumulate; a job that
    # refuses to read more than this leaves the rest for the next night rather than spending
    # the machine's only inference slot for an hour.
    max_episodes: int = Field(default=200, ge=1, le=5_000)
    # Episodes per extraction call. A batch is a context-window decision: the prompt also
    # carries the existing memories, and a model asked about forty episodes at once starts
    # merging them.
    batch_episodes: int = Field(default=6, ge=1, le=40)
    max_proposals: int = Field(default=40, ge=1, le=500)
    # Existing memories one model call may be shown.
    max_facts: int = Field(default=120, ge=1, le=1_000)
    # Measured twice against the model this machine actually serves (qwen3.8-flash-next-iq3_s).
    #
    # 2026-10-14: a dream extraction call at 2000 completion tokens used exactly 2000 and came
    # back cut off mid-array. Before the parse rule in ADR-026 that read as "the model found
    # nothing"; after it, the stage fails and says so. A reasoning model spends most of its
    # completion budget on a channel this pipeline never sees, so the limit has to cover the
    # thinking as well as the JSON. 6000 was then the smallest value that completed the call
    # (measured: 3 calls, 8233 tokens, 10 candidates).
    #
    # 2026-10-18: 6000 was not a limit, it was a coin flip. A night of 26 episodes failed with
    # "the model did not answer with a JSON array" having spent exactly 6000 completion tokens on
    # one call — cut off, as ADR-026 describes. Replaying that same prompt at 6000 happened to
    # fit: 5073 completion tokens, of which 17 997 characters were the reasoning channel and 2 209
    # the answer. Under a thousand tokens of room on a call whose thinking varies in length is not
    # a working configuration. 12000 completed the whole night: 7 calls, 29 827 tokens, 38
    # candidates (20 from extract, 18 from summarise), 8 minutes 47 seconds by the report's own
    # `started_at` and `finished_at`. It is also comfortably inside the 240 s per-call ceiling the
    # same measurement re-confirmed (the slowest stage was extract at 5 min 53 s over five calls,
    # about 71 s each).
    max_tokens_per_call: int = Field(default=12_000, ge=100, le=16_000)
    # The same measurement: that extraction call took 112 s at 6000 tokens, where the shipped
    # 120 s ceiling left no room for it. A stage that fails at the timeout tells you nothing
    # about the model, and a nightly job is not waiting on a person.
    call_timeout_s: float = Field(default=240.0, ge=5.0, le=900.0)

    @field_validator("schedule")
    @classmethod
    def _clock_or_empty(cls, value: str) -> str:
        raw = value.strip()
        if not raw:
            return ""
        parts = raw.split(":")
        if len(parts) != 2 or not all(p.isdigit() for p in parts):
            msg = f"[dream].schedule must be 'HH:MM' or empty; got {value!r}"
            raise ValueError(msg)
        hour, minute = int(parts[0]), int(parts[1])
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            msg = f"[dream].schedule is not a time of day: {value!r}"
            raise ValueError(msg)
        return f"{hour:02d}:{minute:02d}"


class JobsConfig(BaseModel):
    """Scheduled jobs: the clock that runs a prompt on a schedule, and what one run may spend.

    **On by default**, unlike ``[dream].enabled``, and that is a decision rather than an
    oversight (ADR-045). Dream mode reads the user's whole history and writes into their
    memory, so it needs an explicit yes. A job calls the model with a prompt the person typed
    into the Jobs panel and writes its answer into a run row of its own: the authorisation is
    the act of creating the job, and a default-off switch here would make the panel's own
    "next run" column a lie. What is *not* on by default is any capability a job did not ask
    for — a job turn gets the same tool registry and the same approval cards as a typed turn
    (SECURITY.md §3), so a scheduled prompt cannot run a shell command that a typed one could
    not.

    ``enabled`` is restart-required for the same reason ``[dream].enabled`` is: the clock is
    armed at launch. A settings patch that could arm a background caller of the model would be
    a capability switch whose weakest part is its own interface.

    The two limits are resource limits, not quality knobs. Strata serves one slot (ADR-011), so
    an unbounded job turn is an unbounded wait for whoever types something afterwards.
    """

    enabled: bool = True
    # Wait until nothing else is using the assistant before starting a run. True by default:
    # the clock does not get to keep the slot from the person in front of the screen, and a run
    # that arrives while an answer is streaming waits and retries rather than skipping.
    idle_only: bool = True
    # Make up an occurrence that passed while this machine was off or asleep. On by default
    # because a desktop machine is asleep at 09:00 more often than it is awake, and a schedule
    # that silently skips those mornings is a schedule that quietly does nothing. One catch-up
    # per job per launch, through the same idle gate as a scheduled run — and a run that started
    # and failed still counts as that occurrence's attempt, so a provider that is not answering
    # is not retried on every poll (jobs/scheduler.py).
    catch_up: bool = True
    # Characters of the answer kept in the run row. The full answer still streams to the UI and
    # into the log file; this bounds what the panel has to carry. The truncation is stated in
    # the row rather than left to be inferred from a length that happens to equal the cap.
    max_output_chars: int = Field(default=4_000, ge=200, le=100_000)
    # How long one run may hold the inference slot. Generous against a typed turn (nobody is
    # waiting on it) and bounded all the same, because a wedged provider must not occupy the
    # machine's only slot until the user notices. Measured floor for context: a job turn is one
    # provider pass with the tool loop, so this is ``[mcp].call_timeout_s`` times
    # ``[mcp].max_rounds`` in the worst case — 1200 s here — and the default sits below that on
    # purpose: a job that needs the whole tool budget is a job the person should raise this for.
    run_timeout_s: float = Field(default=600.0, ge=10.0, le=3_600.0)
    # None means ``<data dir>/logs/jobs.log`` — the run log as a file, which is what the brief
    # asks to be able to read when the panel is closed.
    log_file: Path | None = None
    # (ADR-202) How many **conversation-queue workers** the queue engine keeps in flight at once.
    # This is the queue the person presses from the composer — "Send to jobs queue" — not the
    # scheduled clock above, which keeps its own one-run-in-flight rule unchanged.
    #
    # Live, read when the queue decides what to start next (the ``repeat_limit`` posture, ADR-200):
    # raising it mid-drain pulls paused rows forward, and a run already streaming keeps the
    # ceiling it started under. The queue's own law: a row that does not fit under this ceiling
    # is ``paused`` — never cancelled, never silently dropped — and the engine pulls it back when
    # a worker frees.
    #
    # What the number does NOT buy is one more inference slot. Strata serves one slot (ADR-011),
    # and a typed human turn keeps that slot from every worker: workers never take
    # ``TurnRuntime._active``, and the person at the window is never told a turn is already
    # running because a queue decided to be busy. ``N`` workers therefore means ``N`` tasks whose
    # *thinking* overlaps their tool-waiting, while the model calls themselves take turns — and
    # the panel's own sentence says so rather than letting the number promise more.
    queue_workers: int = Field(default=2, ge=1, le=8)


class SkillsConfig(BaseModel):
    """Skills: standing instructions the person keeps, and what reading a conversation costs.

    A skill is a named prompt in a file. Activated ones are injected into every turn as their
    own system message, beside the memory recall block and for the same reason (ADR-047): the
    base instructions stay byte-identical and the injected text stays separable in the request.

    **On by default**, like ``[jobs].enabled`` and unlike ``[dream].enabled``. A skill is text
    the person typed themselves or confirmed after seeing it, and they activated it by name in
    the panel; a default-off switch here would make that activation do nothing and leave the
    panel's on/off switch decorative. What is *not* on by default is anything the person did not
    activate: a skill that is switched off in the panel is not in the block, and a skill whose
    prompt does not fit the budget is reported as omitted rather than squeezed in.

    ``enabled`` and ``dir`` are restart-required. ``enabled`` because it decides whether the
    runtime is handed a skills hook at all, which is fixed when the runtime is built; ``dir``
    because the files are read at launch, and a patch that could repoint the directory would be
    a way to make the assistant start following a different set of instructions mid-conversation
    without anyone restarting it. ``node_path`` and ``cli_path`` (ADR-093) are restart-required for
    the same kind of reason one step further out: they name the program this build runs when
    someone asks for a skill from another repository. The two timeouts are live because they are
    read when a call starts, and a call already running cannot be given a new deadline.

    The budget is a character count rather than a token count because nothing in this build
    counts tokens (no tokenizer is shipped — see the gaps in docs/TESTING.md), and a count the
    panel can print next to the prompt length it applies to is worth more than a precise number
    nobody can check.
    """

    enabled: bool = True
    # None means ``<data dir>/skills`` — one ``<id>.json`` file per skill, which is the shape the
    # brief asks for: something the person can manage from outside the UI as well as from the panel.
    dir: Path | None = None
    #: The whole injected block, not per skill. A skill whose own prompt is longer than what is
    #: left is left out and counted in ``omitted`` rather than cut mid-sentence: half an
    #: instruction is a different instruction. The surface reports how many fit and how many did
    #: not, and never which one was cut — that arithmetic belongs to the store's walk, and
    #: repeating it in the panel is a second implementation that can be wrong silently (ADR-047).
    max_context_chars: int = Field(default=4_000, ge=200, le=32_000)
    # How much of the conversation the distiller reads, and what one call may spend. The window is
    # the most recent messages, which is where "what was this conversation about" is answerable
    # from; the count is stated back to the person in the proposal's ``note`` rather than left
    # implicit. Bounded because this is a second model call on the machine's only slot.
    distill_max_messages: int = Field(default=40, ge=2, le=200)
    distill_timeout_s: float = Field(default=120.0, ge=5.0, le=900.0)
    distill_max_tokens: int = Field(default=1_200, ge=100, le=8_000)
    # ------------------------------------------------------------------ downloading (ADR-093)
    #
    # Which program this build is willing to run when the panel asks for a skill from somebody
    # else's repository, and which node runtime runs it. Both are restart-required for the reason
    # ``dir`` is, stated in ``settings.py``: they decide what executes on this machine, and a patch
    # that could repoint them mid-session would be a way to run a different program without anyone
    # restarting the assistant. Empty means "find the copy this app shipped, then the copy in the
    # development checkout, then the node on PATH" — the same order the browser's runtime is found
    # in, so a portable bundle needs neither of these keys set.
    node_path: str = ""
    cli_path: str = ""
    #: How long one search may take before it is stopped. The search is a network call made by a
    #: third-party program, and measured on 2026-10-25 that program does not always exit cleanly
    #: on Windows, so the bound is what keeps a panel from waiting on a list that is not coming.
    search_timeout_s: float = Field(default=30.0, ge=2.0, le=120.0)
    #: How long one fetch may take. It clones a repository, so it is longer than the search by
    #: design; measured on 2026-10-25, a repository that does not exist produces no output and
    #: never exits, which is why this is a bound and not a suggestion.
    fetch_timeout_s: float = Field(default=120.0, ge=10.0, le=600.0)


class SessionConfig(BaseModel):
    """The one switch for "can I watch this happen?" — shell consoles and browser windows.

    ``headed`` is the canonical name for what the status bar's chip flips, and it is one
    setting rather than two because the person at the machine is making one decision: do the
    things this assistant does happen in front of me or not. The shell's own
    ``headless`` key (ADR-034) predates the browser and means the same thing, so it is kept
    as a deprecated alias and resolved here — see :meth:`AppConfig._one_visibility_switch`.

    Default ``True`` since ADR-198: this machine's ruling, the person at the keyboard wants to
    watch the browser and the consoles while the assistant works. The older shipped default was
    ``False`` — nothing appears unless someone asks, the one that cannot surprise a walked-away
    machine — and it is one panel switch or one status-bar chip away from anyone who still wants
    it; nothing about the switch itself moved.
    """

    headed: bool = True


class BrowserConfig(BaseModel):
    """Where the browser runtime is on this machine, and how Maximus launches it (ADR-035).

    Nothing here decides *whether* a browser exists: ``[mcp].servers`` already does that, and
    a second switch for the same capability is two chances to disagree. What is here is the
    part that cannot be discovered from a default — the paths, when this machine has more than
    one browser or none in the usual place.

    Every empty string means "find it", and the finding is measured at startup rather than
    assumed: the runtime (node plus the pinned ``@playwright/mcp`` entry point Maximus ships or
    finds in the repo) and the browser (a Playwright-managed chromium build, then Edge, then
    Chrome). A configured path that is not there is a problem line naming it, never a silent
    fallback to a different browser — the same rule the shell's ``shell_path`` follows.
    """

    # The browser binary. Empty means discover it, in the order this machine was measured in
    # 2026-10-15: a Playwright-managed chromium build under %LOCALAPPDATA%\ms-playwright, then
    # Edge, then Chrome. ``channel`` is the other way to say it when the binary is a standard
    # install: one of chrome, msedge, firefox, webkit.
    executable_path: str = ""
    channel: str = ""
    # The runtime that runs the MCP server: node itself, and the server's entry point. Empty
    # means look for the bundle this build ships with, then the repository's own
    # node_modules, then node on PATH.
    node_path: str = ""
    mcp_entry: str = ""
    # Keep the browser profile in memory instead of writing one to disk. True by default:
    # an assistant that leaves a signed-in profile behind has kept something about the user
    # that nobody agreed to keep, and a job that starts from a clean profile every time is a
    # job whose result does not depend on what a previous one did.
    isolated: bool = True
    # Where screenshots and traces the server names by itself are written. Empty means
    # ``<data dir>/browser`` — next to the conversation log, where the user can find them.
    output_dir: str = ""
    # Accept a cookie banner in a *visible* browser window, so the page underneath it is the thing
    # on screen (ADR-089). On by default because that is what was asked for and why: "it will be
    # easier for me to watch the ongoing actions". It is a switch rather than a law because the
    # click grants cookies on the person's behalf, and a build that grants something once, on
    # request, should be able to stop granting it when told. Headed only — a headless run has
    # nobody watching, and the request was made for the watching case.
    accept_consent: bool = True

    @field_validator("channel")
    @classmethod
    def _known_channel(cls, value: str) -> str:
        allowed = ("", "chrome", "msedge", "firefox", "webkit")
        if value not in allowed:
            msg = f"[browser].channel must be one of {', '.join(a for a in allowed if a)} or empty"
            raise ValueError(msg)
        return value


class ShellConfig(BaseModel):
    """A shell the model may ask for — and whether the person at the machine can watch it.

    Off by default, and that default is the whole design (ADR-034). The brief's rule is
    "never expose unrestricted shell execution to the LLM", and the way to honour it is not a
    cleverer prompt: it is that the capability does not exist in the process unless someone
    writes it into a file, and that when it does exist, the effect tier still refuses it unless
    the same file says what to do with it. Two independent switches, both off.

    ``headless`` is a *visibility* switch rather than a permission one: it decides whether the
    command gets a console window they can watch, not whether it runs. Measured on this machine
    2026-10-15: a
    child given a new console and no redirected standard handles reports
    ``[Console]::IsOutputRedirected = False`` and ``host = ConsoleHost`` — the window really
    does show the session — while the same command with a pipe attached sends its output to the
    pipe and leaves the window empty. So the two modes are two code paths, not one with a flag.

    ``cwd`` is where the command starts, not a boundary. A shell can reach whatever the user
    running Maximus can reach; the working directory and the approval card are what make the
    action legible, and SECURITY.md says so rather than implying containment.
    """

    enabled: bool = False
    #: Deprecated since ADR-035: the same switch now also covers browser windows, so it lives
    #: at ``[session].headed``. It is kept — and kept *in sync* by
    #: :meth:`AppConfig._one_visibility_switch`, which makes the two spellings one value rather
    #: than two that can disagree — so that a ``config.toml`` written before the rename still
    #: means what its author meant. Nothing new should read it.
    headless: bool = True
    # Empty means "discover it", in the order this machine was measured in: PowerShell 7
    # (`C:\Program Files\PowerShell\7\pwsh.EXE`) then Windows PowerShell 5.1
    # (`C:\Windows\System32\WindowsPowerShell\v1.0\powershell.EXE`), with the SystemRoot path as
    # the last candidate when PATH is broken. A configured path that is not a file is a problem
    # line at startup, never a silent fallback to a different shell.
    shell_path: str = ""
    # Empty means `<data dir>/workspace`, created at launch when the capability is on. The
    # model is never given a directory argument: where a command starts is decided before it is
    # offered one.
    cwd: str = ""
    # How long one command may run. The model cannot ask for more — a limit it could raise is
    # not a limit. Measured: a PowerShell that is merely starting costs ~500 ms of that budget.
    timeout_s: float = Field(default=60.0, ge=1.0, le=900.0)
    # Characters of output the model reads. A `dir /s` of a real project is megabytes; the
    # bound is a context-window decision, and the truncation is stated inside the text.
    max_output_chars: int = Field(default=8_000, ge=200, le=100_000)


class DelegationConfig(BaseModel):
    """A specialist worker the model may hand a task to — designed before it was built (ADR-028).

    Off by default, and every default here is the design. The tool surface refuses exactly one
    effect class — `code-execution` is denied and not registered at all (ADR-022) — which is why
    the tempting answer, one tool call into an agent that already has a shell, is the one this
    section exists to make expensive: that call would carry every capability the previous six
    milestones refused, into a process the model is talking to rather than the person. So
    delegation is not a tool. The worker joins as an MCP entry like any other — discovered,
    **pinned**, and classified — and its tools land in `code-execution` by default, which means
    *not registered*. Turning one on takes the same two entries as any other code-execution
    escape hatch: `[mcp].register_tools` naming it, and a `[permissions].allow` entry. The tools
    panel can stage that pair for the next launch (ADR-108) and nothing writes it into this
    process; and a worker tool named in `allow` is carded on every call, because ADR-028's
    sixth property outranks the permission table. One thing silences that card, and it is the
    person's own click of "allow for this session" on one of these very cards: later calls on
    that exact name then run on the grant, each one reported as such on the wire and counted
    on the grants bar (ADR-102), and the grant dies with the process.

    **Nothing here is inherited from** ``[mcp]``. A wall-clock limit set for a browser is not a
    limit for a shell, so the three numbers below are this section's own, and the code reads
    them from here rather than falling back to the tool-server ones.

    ``working_directory`` is not a boundary and does not claim to be one, in either direction.
    A worker can reach whatever the user running Maximus can reach; what this build guarantees
    is that it *starts* in the directory a person named, that the model is never given an
    argument that widens it, and that the card and the record name the directory it was really
    started in. A prefix comparison on a command string is not a sandbox, and ADR-028 says this
    will not be written as one.
    """

    #: The whole capability. Off means no worker process is spawned and no row is looked for.
    enabled: bool = False
    #: The name of the definition in `<data dir>/mcp_servers.json` that holds the worker's
    #: command line. It is a definition like any other so the pin rule applies to it: a floating
    #: `@latest` moves the tool list the permission table is written against, and ADR-022's
    #: refusal is the answer. There is no shipped default row — a worker is a program this
    #: repository does not ship and cannot name on the user's behalf.
    entry: str = "worker"
    #: Where the worker is started. Required when `enabled` is true, and **never created**: a
    #: directory that does not exist is a problem line naming it, because silently making one
    #: would turn a typo in a path into a worker running somewhere nobody chose.
    working_directory: str = ""
    #: Wall-clock limit for one delegation. Read per call, so a change lands on the next one and
    #: cannot be raised by the model. Deliberately not `[mcp].call_timeout_s`.
    timeout_s: float = Field(default=300.0, ge=5.0, le=3600.0)
    #: Characters of the worker's answer the model reads. The truncation is stated inside the
    #: text, in the same shape as every other output cap in this build.
    max_output_chars: int = Field(default=8_000, ge=200, le=100_000)
    #: How many delegations one turn may make. Checked before the card is raised, because asking
    #: a person to approve a call that is going to be refused anyway is a card that lies.
    max_per_turn: int = Field(default=1, ge=1, le=10)
    #: Which inference the worker runs on. `external` (the default) means it brings its own, and
    #: this build refuses to start one whose own configuration points at the endpoint *this*
    #: process is asking — Strata serves one request at a time (ADR-001), so a worker sharing it
    #: would hold the assistant's own answer hostage for the whole delegation. `shared` is
    #: accepted as a setting and refused at startup with that reason: the config has to say which
    #: one it is, and the answer cannot be "either".
    inference: Literal["external", "shared"] = "external"


def default_data_dir(env: Mapping[str, str] | None = None) -> Path:
    """Where this machine keeps its data, asked from the variable Windows itself sets.

    ``Path.home() / "AppData" / "Local"`` is right on the machine this project was written on and
    wrong on one where the profile is redirected — a roaming profile, a known-folder move, a
    ``HOMEDRIVE`` pointing somewhere other than where the profile actually lives. Every script
    (``doctor.ps1``, ``package.ps1``, the probes) and every document already names
    ``%LOCALAPPDATA%\\Maximus``; the backend has to name the same place or a portable build writes
    its history where nothing else looks for it. The spelled-out path stays as the answer when the
    variable is absent, which on this build's target means only "the variable was cleared".
    """
    env = os.environ if env is None else env
    local = (env.get("LOCALAPPDATA") or "").strip()
    base = Path(local) if local else Path.home() / "AppData" / "Local"
    return base / "Maximus"


#: What this application was called before 2026-10-24 (ADR-090). It survives here for exactly one
#: reason: it is the name of a *directory* that may already hold this machine's history. Nothing new
#: writes it, and it is not a spelling of the product's name.
LEGACY_APP_NAME = "Jarvis"
#: The environment variable that pointed at the data directory before the rename. Read for one
#: release, with a warning on every start, so that a person who set it does not find the
#: application starting an empty history in AppData while their real one sits where they put it.
LEGACY_DATA_DIR_ENV = "JARVIS_DATA_DIR"
#: The conversation log, and the name it had before the rename. Named once, here, because the file
#: and its WAL sidecars have to be renamed together — see :func:`adopt_legacy_data_dir`.
DATABASE_NAME = "maximus.db"
LEGACY_DATABASE_NAME = "jarvis.db"
#: SQLite names its write-ahead sidecars after the database file, so these move with it or not at
#: all: renaming the database alone would strand the commits still sitting in the ``-wal``.
DB_SIDECAR_SUFFIXES = ("-wal", "-shm")
#: The wake and stop phrases that shipped with the old name. A ``config.toml`` written before the
#: rename pins them, and a pinned value is normally the person's own — but this one was written by
#: the shipped default, not by anyone, so it is followed rather than obeyed. Anything else a person
#: typed is left alone: see :meth:`AppConfig._wake_word_follows_the_name`.
LEGACY_WAKE_WORDS: tuple[str, ...] = ("jarvis",)
LEGACY_SLEEP_WORDS: tuple[str, ...] = ("merci jarvis", "thank you jarvis")


def legacy_data_dir(env: Mapping[str, str] | None = None) -> Path:
    """The directory this build wrote its data in before the application was renamed."""
    return default_data_dir(env).parent / LEGACY_APP_NAME


def _has_database(directory: Path) -> bool:
    """Does this directory already hold a conversation log?"""
    try:
        return next(directory.glob("*.db"), None) is not None
    except OSError:
        return False


def _rename_legacy_database(directory: Path) -> None:
    """``jarvis.db`` -> ``maximus.db``, sidecars included, and only when nothing is in the way."""
    old = directory / LEGACY_DATABASE_NAME
    if not old.exists() or (directory / DATABASE_NAME).exists():
        return
    targets = [directory / DATABASE_NAME] + [
        directory / f"{DATABASE_NAME}{suffix}" for suffix in DB_SIDECAR_SUFFIXES
    ]
    blocked = [target for target in targets[1:] if target.exists()]
    if blocked:
        log.warning(
            "%s is still named %s because %s is already in the way — the database was left alone "
            "rather than merged, so the history in it is still readable by name",
            directory,
            LEGACY_DATABASE_NAME,
            ", ".join(path.name for path in blocked),
        )
        return
    sources = [old] + [
        directory / f"{LEGACY_DATABASE_NAME}{suffix}" for suffix in DB_SIDECAR_SUFFIXES
    ]
    for source, target in zip(sources, targets, strict=True):
        if not source.exists():
            continue
        try:
            source.rename(target)
        except OSError as exc:
            log.warning(
                "could not rename %s to %s: %s — the log stays under its old name",
                source,
                target,
                exc,
            )
            return


def adopt_legacy_data_dir(data_dir: Path, *, env: Mapping[str, str] | None = None) -> Path:
    """Move the old data directory onto the new name, and answer where this run should read.

    The rename moved the default data directory from ``%LOCALAPPDATA%\\Jarvis`` to
    ``%LOCALAPPDATA%\\Maximus``. Started as-is after an upgrade, the application would have found an
    empty conversation log, an empty memory store and no workspace, with nothing in any log to
    explain that the person's files were one directory over. So the first start moves them.

    Three cases, and the one that is deliberately *not* handled is the interesting one:

    * Nothing to do — the old directory is absent, or this run was pointed at a data directory of
      its own. Both are answered here rather than by the caller, because a move that is only safe
      when the caller remembered to ask is a move that will eventually not be.
    * The new name is free — one ``rename``. Within a volume that is atomic, so a tree cannot be
      half-moved, and it is why nothing here copies.
    * The new name is taken — **never merged**. Two directories holding the same file names is a
      question about whose history wins, and this module has no basis for answering it. If the new
      one already holds a database it is a live install: the old one stays exactly where it is and
      both paths go into the log. If it holds no database, it is a directory that some earlier
      start created before reading anything, and the files it does not have are moved in one at a
      time, with every collision named and left where it is.

    A failed move answers with the *old* directory. Starting a fresh history because one file was
    locked is the loss this function exists to prevent; reading the old place costs nothing and
    says so out loud.
    """
    if data_dir != default_data_dir(env):
        # Not the default location. Someone pointed the application at a directory of their own, in
        # a file or a variable, and a directory sitting next to the one they left behind is none of
        # this run's business — moving it would be a write to a place no one asked for.
        return data_dir
    legacy = legacy_data_dir(env)
    if not legacy.is_dir():
        return data_dir

    if not data_dir.exists():
        try:
            legacy.rename(data_dir)
        except OSError as exc:
            log.warning(
                "the data directory is now %s, but moving the old %s failed (%s) — this run reads "
                "%s; nothing was copied and nothing was deleted",
                data_dir,
                legacy,
                exc,
                legacy,
            )
            return legacy
        log.info(
            "the data directory moved from %s to %s — the application was renamed from %s",
            legacy,
            data_dir,
            LEGACY_APP_NAME,
        )
        _rename_legacy_database(data_dir)
        return data_dir

    if _has_database(data_dir):
        log.warning(
            "both %s and %s exist, and %s already has a database — nothing was moved, so the "
            "history in %s stays there. Move it by hand if that is the one you want.",
            legacy,
            data_dir,
            data_dir,
            legacy,
        )
        return data_dir

    moved: list[str] = []
    left: list[str] = []
    for entry in sorted(legacy.iterdir(), key=lambda path: path.name):
        target = data_dir / entry.name
        if target.exists():
            left.append(entry.name)
            continue
        try:
            entry.rename(target)
        except OSError as exc:
            log.warning("could not move %s into %s: %s", entry, data_dir, exc)
            left.append(entry.name)
            continue
        moved.append(entry.name)
    _rename_legacy_database(data_dir)
    if moved:
        log.info(
            "moved into %s: %s — the application was renamed from %s, and %s already existed",
            data_dir,
            ", ".join(moved),
            LEGACY_APP_NAME,
            data_dir,
        )
    if left:
        log.warning(
            "left in %s because %s already had its own: %s",
            legacy,
            data_dir,
            ", ".join(left),
        )
    try:
        if not any(legacy.iterdir()):
            legacy.rmdir()
    except OSError as exc:
        log.warning("the old data directory %s is empty but could not be removed: %s", legacy, exc)
    return data_dir


class PathsConfig(BaseModel):
    data_dir: Path = Field(default_factory=default_data_dir)
    config_file: Path | None = None


class LoggingConfig(BaseModel):
    level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"
    # None means "under the data dir", which is where everything else the user owns lives.
    # A packaged build's stderr may go nowhere at all, so a file is the only post-mortem.
    file: Path | None = None
    # 2 MiB x 4 files is about 8 MiB: bounded, and next to a 24 GB model nobody will notice.
    max_bytes: int = Field(default=2 * 1024 * 1024, gt=0)
    backup_count: int = Field(default=3, ge=0)
    # The Tauri shell prefixes and shows the sidecar's stderr, so the console handler is
    # what makes a dev run legible; the file is what survives it.
    console: bool = True


class ClockConfig(BaseModel):
    """The wall clock this application reads, when it is not the operating system's.

    Nothing here changes what the operating system calls local — a desktop assistant cannot, and a
    setting that implied it could would be a lie with a spinner on it. What it changes is which
    clock the process calls "now": the hour a dream job is armed for, the instant a job anchored at
    ``09:00`` actually fires at, and the timestamp the page prints beside a message.

    ``timezone`` empty means **this machine's zone**, and the resolution path returns that byte
    for byte (``maximus/clock.py``) — and the empty string is the shipped default, so an install
    that never opens the panel runs on the machine it landed on. A name is IANA (``Europe/Paris``)
    or an offset (``UTC+2``, ``-05:30``); an offset needs no zone database, which is the half that
    works on a Windows build without ``tzdata`` — measured 2026-11-01, ``ZoneInfo("Europe/Paris")``
    raised before that dependency was installed; measured 2026-11-17 it resolves, the venv and the
    frozen bundle both carrying ``tzdata``, which is what typed zone names rely on.

    ``daylight_saving`` is a **one-hour shift of the app's clock**, not a rule about summer time:
    for an offset it is the only way to get one, and for a zone that already keeps its own it is a
    double shift. The help sentence says that; the code does not try to second-guess the zone.
    Which means a typed zone with the switch on reads that zone **plus one hour on top of** its own
    summer time — measured (``clock.py``'s line prints ``Europe/Paris (UTC+01:00, CET) + 1 h
    daylight saving``) — and that consequence is why the switch ships off: the extra hour is a
    person's deliberate decision, never a default.
    """

    timezone: str = ""
    daylight_saving: bool = False

    @field_validator("timezone")
    @classmethod
    def _resolve_the_name(cls, value: str) -> str:
        """Refuse a zone this build cannot name, at the patch, and store the canonical spelling.

        A typo that fell back to the machine's zone would leave a person believing their 03:30 was
        Tokyo's 03:30 while the clock ran an hour and a half later, and the panel would show the
        typo as though it were in force. Refusing is the same call this tree makes for a bad
        ``HH:MM`` schedule; the sentence comes from ``clock.parse_zone``, which names what was tried
        and what would have worked.
        """
        return normalise_zone(value)


class RagConfig(BaseModel):
    """Retrieval over the person's own documents: where their vector database answers (ADR-160).

    **On by default** since ADR-198 — this machine's setting, and the ask was the dev window's
    settings as the shipped ones. What that ask does not change is the half that made the old
    default honest: the store this feature reads is still a database this build does not ship and
    never starts — the person runs it, today a Docker container whose ports they moved because
    Windows reserves the canonical ones (their words: *"now custom port bacause of windows
    reservation but Ip and port must be tunable in the setting panel"*). On a machine running no
    database the model's two documents tools answer plainly that the database is not there, and
    the settings panel's connection probe (ADR-196) says so in that panel before anyone asks the
    model — the honest "cannot connect" now arrives *with* the tools instead of standing in for
    them. Switching remains a restart-required capability decision like ``dream.enabled``: it
    settles what the assistant can be offered before the first request, and this half of the
    milestone logs what it finds at launch; the indexing job and the model-facing tool are the
    later ADRs.

    Host and port are **separate fields, not one URL string**, for the reason the person gave:
    the value they edit against a port reservation is a five-digit number, and both are live
    because nothing here holds a connection open — the REST tier builds one per request
    (``rag/qdrant.py``). Only the REST port is ever contacted; the gRPC port beside it speaks a
    different protocol this build does not, and the availability line names that mistake rather
    than leaving a person staring at two Docker port maps.

    ``embed_model`` is restart-required because vectors are only comparable inside one embedder:
    the collection this launch writes is shaped by the model this launch names. ``collection`` is
    one personal collection — the person's v1 answer — and its name is checked against the
    characters the request URL can actually carry. ``api_key`` is a credential in exactly the
    ``llm.api_key`` sense (``SECRET_FIELDS``): it travels to the database as a header, never as
    part of a URL, so no log line and no refused-request report can carry it.

    The default address is Qdrant's canonical loopback REST port, **not** the local Docker map
    measured on this machine (6533): a default that encodes one person's reservation workaround
    is a surprise for everyone else — and the person named this port as an explicit exclusion
    from ADR-198's flip, so 6533 stays in that machine's saved file and 6333 stays the shipped
    default. And the default posture is plain HTTP — fine on loopback,
    a credential sent in the clear if pointed across a network, which is why the help sentence
    says not to do that and the ROADMAP row names remote-TLS as an open seam rather than
    answering it here.
    """

    enabled: bool = True
    qdrant_host: str = "127.0.0.1"
    # 6333, not this machine's 6533 — the exclusion the person named when they asked for the dev
    # window's settings as the shipped ones (ADR-198).
    qdrant_port: int = Field(default=6333, ge=1, le=65535)
    api_key: str = ""
    collection: str = "maximus_documents"
    embed_model: Embedder = "nomic-embed-text-v1.5"
    #: How long one database request may take once connected. A local search is milliseconds;
    #: the bound is for a wedged container, and it is separate from the connect timeout for the
    #: same honest reason ``llm.connect_timeout_s`` is — "is anything there" and "is it slow"
    #: are different questions, and a down database should fail in seconds, not after the
    #: request bound.
    timeout_s: float = Field(default=10.0, ge=1.0, le=300.0)
    connect_timeout_s: float = Field(default=3.0, ge=0.5, le=60.0)

    @field_validator("api_key")
    @classmethod
    def _credential_must_be_able_to_travel(cls, value: str) -> str:
        return _clean_credential(value)

    @field_validator("qdrant_host")
    @classmethod
    def _trim_the_address(cls, value: str) -> str:
        """Store the address trimmed. The row shows what the request will actually use."""
        return value.strip()

    @field_validator("collection")
    @classmethod
    def _name_the_collection(cls, value: str) -> str:
        """Refuse a collection name the request URL cannot carry, at the patch.

        The name travels inside a URL path segment (``/collections/{name}``), so spaces, slashes
        and punctuation that would reshape that path are refused here with a sentence, rather
        than arriving at the server as a 404 for a collection nobody typed or — worse — a path
        that addresses a different endpoint. This is a *guardrail*, not a copy of Qdrant's own
        grammar: the server stays the authority on anything subtler, and a name this build
        accepts but Qdrant rejects answers at the create call with the server's own words.
        """
        name = value.strip()
        if not name:
            raise ValueError(
                "the collection name cannot be empty — this app reads and writes one named "
                "collection"
            )
        if len(name) > 255:
            raise ValueError("the collection name is too long for a Qdrant collection")
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]*", name):
            raise ValueError(
                f"collection name {value!r} holds characters a request URL cannot carry — "
                "use letters, digits, '_' and '-', starting with a letter or digit"
            )
        return name


class DocumentsConfig(BaseModel):
    """The night clock for the document index (ADR-165).

    These fields govern **when** the declared folders are re-walked, not what the walk does —
    the walk itself is unchanged and still read-only against the corpus. The section is separate
    from ``[rag]`` because that one answers "where does the database answer" and this one answers
    "when does this process go and read the folders"; conflating them would put a schedule next
    to an address and invite the next reader to think the clock is part of the connection.

    ``enabled`` is **restart-required** and off, on dream's and jobs' exact law
    (``settings.py``: "the dream clock is armed at launch, not by a settings patch"): a settings
    patch is a thing a UI can send, and it must not arm an unattended job that walks the
    person's file tree while they sleep. ``schedule``, ``idle_only`` and ``catch_up`` are live —
    the running clock re-arms on a patch exactly like dream's, and the panel answers "when will
    this run?" with the new time the moment it is set.

    The shipped schedule is ``02:00`` because the ask says "at night" — but the shipped posture
    is **off**: enabling is the person's decision, taken in the panel, staged to the next
    launch. ``idle_only`` is not about the single inference slot here (an indexing walk never
    calls the model) — it is about the CPU: the embedder measured 2.3-2.5 chunks/s on this
    machine (ADR-161), saturating cores the local inference server shares, so a walk that starts
    mid-conversation waits and retries on the same 120 s idempoll dream's clock uses.
    ``catch_up`` is dream's argument verbatim: a desktop machine is off at 02:00 far more often
    than it is on, and a schedule that silently skips those nights is a schedule that quietly
    does nothing.
    """

    enabled: bool = False
    schedule: str = "02:00"
    idle_only: bool = True
    catch_up: bool = True

    @field_validator("schedule")
    @classmethod
    def _clock_or_empty(cls, value: str) -> str:
        """``HH:MM`` or empty — the same grammar as ``[dream].schedule``, for the same reason.

        The validator is deliberately a second copy rather than an import of dream's: a config
        section that imports another section's validator couples two blocks the panel and the
        help text describe separately. The duplication is named in ADR-165 as a standing cost.
        """
        raw = value.strip()
        if not raw:
            return ""
        parts = raw.split(":")
        if len(parts) != 2 or not all(p.isdigit() for p in parts):
            msg = f"[documents].schedule must be 'HH:MM' or empty; got {value!r}"
            raise ValueError(msg)
        hour, minute = int(parts[0]), int(parts[1])
        if not (0 <= hour <= 23 and 0 <= minute <= 59):
            msg = f"[documents].schedule is not a time of day: {value!r}"
            raise ValueError(msg)
        return f"{hour:02d}:{minute:02d}"


class AppConfig(BaseModel):
    llm: LLMConfig = Field(default_factory=LLMConfig)
    server: ServerConfig = Field(default_factory=ServerConfig)
    paths: PathsConfig = Field(default_factory=PathsConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    voice: VoiceConfig = Field(default_factory=VoiceConfig)
    mcp: McpConfig = Field(default_factory=McpConfig)
    permissions: PermissionsConfig = Field(default_factory=PermissionsConfig)
    memory: MemoryConfig = Field(default_factory=MemoryConfig)
    dream: DreamConfig = Field(default_factory=DreamConfig)
    jobs: JobsConfig = Field(default_factory=JobsConfig)
    skills: SkillsConfig = Field(default_factory=SkillsConfig)
    shell: ShellConfig = Field(default_factory=ShellConfig)
    delegation: DelegationConfig = Field(default_factory=DelegationConfig)
    session: SessionConfig = Field(default_factory=SessionConfig)
    browser: BrowserConfig = Field(default_factory=BrowserConfig)
    clock: ClockConfig = Field(default_factory=ClockConfig)
    rag: RagConfig = Field(default_factory=RagConfig)
    documents: DocumentsConfig = Field(default_factory=DocumentsConfig)
    system_prompt: str = ""

    @model_validator(mode="after")
    def _one_visibility_switch(self) -> AppConfig:
        """Keep ``[shell].headless`` and ``[session].headed`` describing one value.

        The rename is the kind that silently changes behaviour if it is done by deleting the
        old key: a ``config.toml`` or a ``settings.json`` written before it would stop being
        recognised, its value dropped, and the user's windows would vanish with nothing in the
        log to explain it. So the old spelling is read, and the two fields are kept in step
        here — the one place that can see both — rather than in whichever consumer asks first.

        Precedence when both are spelled out: ``[session].headed`` wins, because it is the
        current name. The contradiction that can produce — ``headless = false`` next to
        ``headed = false`` — is reported by :func:`_warn_on_visibility_conflict`, where the file
        that contains both is still in hand, and not here: this validator also runs on a
        re-validated full dump, where ``[shell].headless`` is always the stale mirror of the
        other one and a warning would be a lie about a file nobody wrote.
        """
        wrote_old = "headless" in self.shell.model_fields_set
        wrote_new = "headed" in self.session.model_fields_set
        if wrote_new:
            self.shell.headless = not self.session.headed
        elif wrote_old:
            self.session.headed = not self.shell.headless
            log.info(
                "[shell].headless was renamed to [session].headed, which now covers browser "
                "windows too — headless=%s is read as [session].headed=%s",
                self.shell.headless,
                self.session.headed,
            )
        else:
            self.shell.headless = not self.session.headed
        return self

    @model_validator(mode="after")
    def _wake_word_follows_the_name(self) -> AppConfig:
        """Follow the old *default* wake and sleep phrases to the new name; leave anything else.

        The application was renamed, and the word a person says to it went with the name (ADR-090).
        A ``config.toml`` or a ``settings.json`` written before the rename pins the old phrases
        explicitly, so the new defaults would never be reached and the microphone would still answer
        to the old name — with the panel showing that name and the recogniser matching it, which is
        the kind of agreement nothing here can see from the outside.

        The rule is deliberately narrow: it fires only when the value is *exactly* the old
        shipped default, because that value was written by the default and not by anyone. A
        person who chose a word of their own — an alias, a different name, one language instead of
        two — keeps it, and a person who wants the old word back has only to write it again. It is
        logged rather than silent for the same reason the visibility rename above is: the file still
        says the old thing, and the answer on screen will not match it.
        """
        if tuple(self.voice.wake_words) == LEGACY_WAKE_WORDS:
            self.voice.wake_words = DEFAULT_WAKE_WORDS
            log.info(
                "[voice].wake_words still holds the name this application had before it was "
                "renamed (%s) — it is read as %s. To keep the old word, write it BESIDE another "
                "word (%r): a list that is exactly the old default is the spelling a pre-rename "
                "file writes, so this rule follows it, and writing that same one-word list back "
                "is followed again — the sentence this line used to print promised exactly that "
                "impossible way back (A-minor, 2026-11-12 audit).",
                " and ".join(LEGACY_WAKE_WORDS),
                " and ".join(DEFAULT_WAKE_WORDS),
                [*LEGACY_WAKE_WORDS, *DEFAULT_WAKE_WORDS],
            )
        if tuple(self.voice.sleep_words) == LEGACY_SLEEP_WORDS:
            self.voice.sleep_words = DEFAULT_SLEEP_WORDS
            log.info(
                "[voice].sleep_words followed the rename the same way: %s is read as %s",
                " / ".join(LEGACY_SLEEP_WORDS),
                " / ".join(DEFAULT_SLEEP_WORDS),
            )
        return self

    @property
    def log_file(self) -> Path:
        """Where the log goes, resolved against the data dir the process actually uses."""
        return self.logging.file or self.paths.data_dir / "logs" / "maximus.log"

    @property
    def jobs_log_file(self) -> Path:
        """Where the job run log goes, resolved against the data dir the process actually uses.

        A file of its own next to ``maximus.log`` rather than more lines inside it: the brief asks
        for a log of runs that can be read on its own — *when did it run, did anything error* —
        and a run log interleaved with voice captures, tool calls and provider warnings is a file
        you have to filter before it answers that question. It rotates with the same size bounds
        as the main log (``diagnostics/logging_setup.py``).
        """
        return self.jobs.log_file or self.paths.data_dir / "logs" / "jobs.log"

    @property
    def skills_dir(self) -> Path:
        """Where the skill files live, resolved against the data dir the process actually uses.

        A directory of files rather than a table, because that is what the feature is for: a
        skill is text the person owns, and the panel is one way of editing it rather than the only
        way. ``mcp_servers.json`` (ADR-036) made the same choice for tool servers; here it is one
        file per skill instead of one file for all of them, so a hand-edit touches one skill and a
        corrupt file costs one skill rather than the list.
        """
        return self.skills.dir or self.paths.data_dir / "skills"

    @property
    def skill_sources_dir(self) -> Path:
        """Where the copies this machine *fetched* from other repositories live (ADR-093).

        Deliberately not the skills directory. That one holds the records this person owns — one
        JSON file each, hand-editable, the thing the runtime reads. This holds what the fetcher
        wrote out of somebody else's repository: their ``SKILL.md`` and whatever else came with it,
        in a directory of their own, one per skill. Kept apart for three reasons: nothing a stranger
        shipped sits in the directory the assistant reads for its standing instructions; an update
        can tell whether the person edited the record by comparing it against the copy that was
        installed; and deleting the skill removes both together instead of leaving a directory
        nobody can account for.
        """
        return self.paths.data_dir / "skill-sources"

    @property
    def browser_output_dir(self) -> Path:
        """Where the browser's own output files go, resolved against the data dir."""
        return Path(self.browser.output_dir) if self.browser.output_dir else (
            self.paths.data_dir / "browser"
        )

    @property
    def attachments_dir(self) -> Path:
        """Where a file the person attached to a message is copied to.

        Deliberately **not** a config knob, unlike ``skills_dir`` and ``browser_output_dir``. Those
        point at things the person may already keep somewhere else; this one holds copies this
        process writes of files it was handed, and a setting that could point it at an arbitrary
        directory is a write-reach preference with no use case behind it. The original file stays
        wherever it was — nothing here opens it.
        """
        return self.paths.data_dir / "attachments"

    @property
    def exports_dir(self) -> Path:
        """Where the history panel writes a conversation it was asked to export.

        Not a config knob either, and for a different reason than ``attachments_dir``. That one is
        not a knob because it is internal; this one is not a knob because it is *external* — the
        file is written for the person to open, so the answer to "where did it go" has to be a
        sentence they can act on, and the surface names this directory on every paint. A knob would
        put a path widget in the settings panel that decides where this process may write, which is
        the reach SECURITY.md §6 keeps off the page; the panel's own answer, plus a filename
        made from the conversation's date and id, is what makes the file findable instead.
        """
        return self.paths.data_dir / "exports"

    @property
    def mcp_bundles_dir(self) -> Path:
        """Where an installed MCP Bundle unpacks, one ``<name>@<version>`` directory per install
        (ADR-154).

        Not a config knob, and the reason is the same one ``attachments_dir`` carries: this holds
        copies this process *writes* from files it was handed, and a setting that could point it
        at an arbitrary directory would be a write-reach preference with no use case behind it —
        worse than attachments, because a bundle tree is code. Pinning lives in the name: the
        version is part of the directory, so an update lands beside the old version instead of
        underneath it, and the row's absolute path *is* its pin (the rule ``bundled.py`` states
        for the ``python -m`` rows). The tree stays under the data dir so one row removal can
        take its code with it.
        """
        return self.paths.data_dir / "mcp_bundles"


class ConfigError(RuntimeError):
    pass


def _deep_merge(base: dict[str, Any], extra: Mapping[str, Any]) -> dict[str, Any]:
    merged = dict(base)
    for key, value in extra.items():
        if isinstance(value, Mapping) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def _apply_env(data: dict[str, Any], env: Mapping[str, str]) -> None:
    llm = data.setdefault("llm", {})
    server = data.setdefault("server", {})
    paths = data.setdefault("paths", {})

    if env.get("MAXIMUS_LLM_ENGINE"):
        llm["engine"] = env["MAXIMUS_LLM_ENGINE"]
    if env.get("MAXIMUS_LLM_BASE_URL"):
        llm["base_url"] = env["MAXIMUS_LLM_BASE_URL"]
    if env.get("MAXIMUS_LLM_API_KEY"):
        llm["api_key"] = env["MAXIMUS_LLM_API_KEY"]
    # The two engines whose vendors publish an environment variable of their own take it, but
    # only for the engine actually selected, and only when MAXIMUS_LLM_API_KEY did not already
    # name one. Resolving it *here* rather than inside the provider is the point: the config
    # object then holds the key the process will really use, so the settings panel's "stored"
    # and its provenance ("env") describe the same fact the client acts on. A provider that
    # quietly read ANTHROPIC_API_KEY itself would leave the panel saying "not set" over a
    # request that carried one — two halves of one sentence, disagreeing (ADR-019).
    engine = str(llm.get("engine") or "strata")
    key_env = ENGINE_KEY_ENV.get(engine)
    if key_env and env.get(key_env) and not llm.get("api_key"):
        llm["api_key"] = env[key_env]
    # ``ANTHROPIC_BASE_URL`` is how a proxy in front of that vendor is usually configured, and
    # a Maximus that ignored it would fail on a machine already wired for the vendor. Only when
    # the engine is that one and no base_url was written anywhere: an explicit address in
    # config.toml, a settings patch or MAXIMUS_LLM_BASE_URL always wins.
    if engine == "anthropic" and env.get("ANTHROPIC_BASE_URL") and not llm.get("base_url"):
        llm["base_url"] = env["ANTHROPIC_BASE_URL"]
    if env.get("MAXIMUS_LLM_MODEL"):
        llm["model"] = env["MAXIMUS_LLM_MODEL"]
    if env.get("MAXIMUS_LLM_TIMEOUT_S"):
        llm["timeout_s"] = float(env["MAXIMUS_LLM_TIMEOUT_S"])
    if env.get("MAXIMUS_LLM_MAX_TOKENS"):
        llm["max_tokens"] = int(env["MAXIMUS_LLM_MAX_TOKENS"])
    if env.get("MAXIMUS_LLM_TEMPERATURE"):
        llm["temperature"] = float(env["MAXIMUS_LLM_TEMPERATURE"])
    if env.get("MAXIMUS_LLM_REASONING_EFFORT"):
        llm["reasoning_effort"] = env["MAXIMUS_LLM_REASONING_EFFORT"]
    if env.get("MAXIMUS_BIND_HOST"):
        server["bind_host"] = env["MAXIMUS_BIND_HOST"]
    if env.get("MAXIMUS_PORT"):
        server["port"] = int(env["MAXIMUS_PORT"])
    if env.get("MAXIMUS_ALLOWED_ORIGINS"):
        # Replaces the built-in origins rather than adding to them: whoever sets this
        # owns the policy and should get exactly the list they wrote.
        origins = [o for o in env["MAXIMUS_ALLOWED_ORIGINS"].split(",") if o.strip()]
        server["allowed_origins"] = origins
    if env.get("MAXIMUS_DATA_DIR"):
        paths["data_dir"] = env["MAXIMUS_DATA_DIR"]
    elif env.get(LEGACY_DATA_DIR_ENV):
        # The variable was renamed with the application. Ignoring it would be the quiet failure:
        # the person's data would stay exactly where they put it while the application started a
        # fresh empty history in AppData. So it is read, and said out loud on every start until the
        # person renames it — which is the only thing that makes the warning go away.
        paths["data_dir"] = env[LEGACY_DATA_DIR_ENV]
        log.warning(
            "%s was renamed to MAXIMUS_DATA_DIR — %s is still used as the data directory. Rename "
            "the variable to stop this line.",
            LEGACY_DATA_DIR_ENV,
            env[LEGACY_DATA_DIR_ENV],
        )
    elif env.get("LOCALAPPDATA"):
        # The same lookup that found ``config.toml`` a few lines up, so the directory the loader
        # *read* is the directory the rest of the process *writes*: a probe that injects an
        # environment gets a whole install inside it, and a machine with a redirected profile gets
        # one data directory instead of a config in one place and a database in another.
        paths["data_dir"] = str(default_data_dir(env))

    voice = data.setdefault("voice", {})
    if env.get("MAXIMUS_VOICE_ENABLED") is not None:
        voice["enabled"] = env["MAXIMUS_VOICE_ENABLED"].strip().lower() not in {
            "0",
            "false",
            "no",
            "off",
        }
    if env.get("MAXIMUS_VOICE_DEVICE"):
        voice["capture_device"] = env["MAXIMUS_VOICE_DEVICE"]
    if env.get("MAXIMUS_VOICE_FFMPEG"):
        voice["ffmpeg_path"] = env["MAXIMUS_VOICE_FFMPEG"]
    if env.get("MAXIMUS_VOICE_SHELL"):
        voice["powershell_path"] = env["MAXIMUS_VOICE_SHELL"]
    if env.get("MAXIMUS_VOICE_TTS_ENGINE"):
        voice["tts_engine"] = env["MAXIMUS_VOICE_TTS_ENGINE"].strip()
    if env.get("MAXIMUS_VOICE_TTS_BASE_URL"):
        voice["tts_base_url"] = env["MAXIMUS_VOICE_TTS_BASE_URL"].strip()
    if env.get("MAXIMUS_VOICE_TTS_VOICE"):
        voice["tts_voice"] = env["MAXIMUS_VOICE_TTS_VOICE"]
    # Speech input: the same three, plus the model name, because an HTTP recogniser is named
    # by the server rather than by a size on disk.
    if env.get("MAXIMUS_VOICE_ASR_ENGINE"):
        voice["asr_engine"] = env["MAXIMUS_VOICE_ASR_ENGINE"].strip()
    if env.get("MAXIMUS_VOICE_ASR_BASE_URL"):
        voice["asr_base_url"] = env["MAXIMUS_VOICE_ASR_BASE_URL"].strip()
    if env.get("MAXIMUS_VOICE_ASR_MODEL"):
        voice["asr_model"] = env["MAXIMUS_VOICE_ASR_MODEL"].strip()
    if env.get("MAXIMUS_VOICE_AUTO_SPEAK") is not None:
        voice["auto_speak"] = env["MAXIMUS_VOICE_AUTO_SPEAK"].strip().lower() not in {
            "0",
            "false",
            "no",
            "off",
        }
    if env.get("MAXIMUS_VOICE_VAD_THRESHOLD"):
        voice["vad_threshold"] = float(env["MAXIMUS_VOICE_VAD_THRESHOLD"])
    if env.get("MAXIMUS_VOICE_LANGUAGE") is not None:
        voice["language"] = env["MAXIMUS_VOICE_LANGUAGE"].strip()

    mcp = data.setdefault("mcp", {})
    if env.get("MAXIMUS_MCP_ENABLED") is not None:
        mcp["enabled"] = env["MAXIMUS_MCP_ENABLED"].strip().lower() not in {
            "0",
            "false",
            "no",
            "off",
        }
    if env.get("MAXIMUS_MCP_SERVERS") is not None:
        # Replaces the default list rather than adding to it: whoever sets this is saying
        # which servers *this* launch may start, and a name that no configuration on the
        # machine defines is reported at startup rather than quietly ignored.
        mcp["servers"] = [s.strip() for s in env["MAXIMUS_MCP_SERVERS"].split(",") if s.strip()]

    session = data.setdefault("session", {})
    if env.get("MAXIMUS_HEADED") is not None:
        session["headed"] = env["MAXIMUS_HEADED"].strip().lower() not in {
            "0",
            "false",
            "no",
            "off",
        }

    browser = data.setdefault("browser", {})
    if env.get("MAXIMUS_BROWSER_PATH"):
        browser["executable_path"] = env["MAXIMUS_BROWSER_PATH"]
    if env.get("MAXIMUS_BROWSER_CHANNEL"):
        browser["channel"] = env["MAXIMUS_BROWSER_CHANNEL"].strip().lower()
    if env.get("MAXIMUS_NODE"):
        browser["node_path"] = env["MAXIMUS_NODE"]
    if env.get("MAXIMUS_BROWSER_MCP"):
        browser["mcp_entry"] = env["MAXIMUS_BROWSER_MCP"]
    if env.get("MAXIMUS_BROWSER_OUTPUT_DIR"):
        browser["output_dir"] = env["MAXIMUS_BROWSER_OUTPUT_DIR"]
    if env.get("MAXIMUS_BROWSER_ISOLATED") is not None:
        browser["isolated"] = env["MAXIMUS_BROWSER_ISOLATED"].strip().lower() not in {
            "0",
            "false",
            "no",
            "off",
        }

    shell = data.setdefault("shell", {})
    if env.get("MAXIMUS_SHELL_ENABLED") is not None:
        shell["enabled"] = env["MAXIMUS_SHELL_ENABLED"].strip().lower() not in {
            "0",
            "false",
            "no",
            "off",
        }
    if env.get("MAXIMUS_SHELL_HEADLESS") is not None:
        shell["headless"] = env["MAXIMUS_SHELL_HEADLESS"].strip().lower() not in {
            "0",
            "false",
            "no",
            "off",
        }
    if env.get("MAXIMUS_SHELL_PATH"):
        shell["shell_path"] = env["MAXIMUS_SHELL_PATH"]

    log_cfg = data.setdefault("logging", {})
    if env.get("MAXIMUS_LOG_LEVEL"):
        log_cfg["level"] = env["MAXIMUS_LOG_LEVEL"].strip().upper()
    if env.get("MAXIMUS_LOG_FILE"):
        log_cfg["file"] = env["MAXIMUS_LOG_FILE"]
    if env.get("MAXIMUS_LOG_MAX_BYTES"):
        log_cfg["max_bytes"] = int(env["MAXIMUS_LOG_MAX_BYTES"])
    if env.get("MAXIMUS_LOG_BACKUPS"):
        log_cfg["backup_count"] = int(env["MAXIMUS_LOG_BACKUPS"])
    if env.get("MAXIMUS_LOG_CONSOLE") is not None:
        log_cfg["console"] = env["MAXIMUS_LOG_CONSOLE"].strip().lower() not in {
            "0",
            "false",
            "no",
            "off",
        }


def _warn_on_visibility_conflict(data: Mapping[str, Any]) -> None:
    """Say so when one file spells the same switch twice and means two different things.

    ``[shell].headless = false`` next to ``[session].headed = false`` is a contradiction a
    person wrote, and ``AppConfig._one_visibility_switch`` resolves it by preferring the current
    name. Resolving it silently would be the failure: the user would read the wrong line back as
    the answer. It is reported here rather than in the validator because this is the only place
    the raw file is in hand — a re-validated dump always carries both spellings, and warning
    about that would cry wolf on every settings change.
    """
    shell = data.get("shell")
    session = data.get("session")
    if not isinstance(shell, Mapping) or not isinstance(session, Mapping):
        return
    if "headless" not in shell or "headed" not in session:
        return
    if shell["headless"] == session["headed"]:
        log.warning(
            "[shell].headless=%r and [session].headed=%r are one switch under two names and "
            "ask for opposite things — [session].headed=%r is used and [shell].headless is "
            "ignored (renamed by ADR-035)",
            shell["headless"],
            session["headed"],
            session["headed"],
        )


def load_config(
    config_file: Path | None = None,
    *,
    env: Mapping[str, str] | None = None,
    guard_env: Mapping[str, str] | None = None,
) -> AppConfig:
    """Load the configuration, optionally through an injected environment mapping.

    ``env`` is the value layer: what ``_apply_env`` folds in, and what the loopback guard's
    consent flag is read from by default. ``guard_env`` overrides only the second — the mapping
    the *guards* see — and exists for the settings service's provenance reload, which must see
    the file's values with no environment folded in (``env={}``) while the process's own consent
    to a widened bind stays visible to the guard. Handing that reload ``{}`` as the guard context
    too used to crash the second load of a launch the first load had legally accepted — a
    non-loopback ``bind_host`` with ``MAXIMUS_ALLOW_NON_LOOPBACK=1`` in the real environment,
    the exact pair ``test_config.py`` pins as legal.
    """
    env = os.environ if env is None else env
    data: dict[str, Any] = {}

    # A missing file is normal *here*: the settings overlay and a fresh data directory both
    # point at a path that may not exist yet, and the loader has to answer with defaults.
    # The place where a named-but-missing file is a mistake is the command line, and
    # ``main()`` refuses one rather than quietly loading something else.
    candidate = config_file or (Path(env["MAXIMUS_CONFIG"]) if env.get("MAXIMUS_CONFIG") else None)
    if candidate is None:
        # The same lookup ``PathsConfig`` falls back to, through the same injected mapping, so a
        # probe that hands the loader an environment finds its own ``config.toml`` and not the one
        # sitting in this machine's real data directory.
        named = env.get("MAXIMUS_DATA_DIR") or env.get(LEGACY_DATA_DIR_ENV)
        candidate = (Path(named) if named else default_data_dir(env)) / "config.toml"
    if candidate.is_file():
        try:
            data = tomllib.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, tomllib.TOMLDecodeError) as exc:
            raise ConfigError(f"could not read {candidate}: {exc}") from exc

    try:
        _apply_env(data, env)
    except ValueError as exc:
        # An environment variable that is not a number — `MAXIMUS_LLM_MAX_TOKENS=8k` — is a
        # configuration error with a name attached, not a traceback from inside the loader.
        raise ConfigError(f"invalid configuration: environment value: {exc}") from exc

    _warn_on_visibility_conflict(data)

    try:
        # The mapping goes in as the validation context so the one guard that is not a plain
        # value override — the loopback bind, ``ServerConfig._loopback_only`` — reads the same
        # environment the rest of this function just read, unless ``guard_env`` names a
        # different one for the guards alone (see the docstring above).
        config = AppConfig.model_validate(
            data, context=env if guard_env is None else guard_env
        )
    except ValidationError as exc:
        raise ConfigError(f"invalid configuration: {exc}") from exc

    config.paths.config_file = candidate if candidate.is_file() else None
    return config
