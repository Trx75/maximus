"""The settings service: what may change at runtime, what may not, and what is remembered.

The property these tests exist to protect is that a settings response describes what
actually happened. A patch that is refused changes nothing and says so; a change that
could not be written to disk is reported as live-but-not-persisted rather than "saved".
"""

from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Callable
from datetime import UTC, datetime, time
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from maximus.agent.runtime import DEFAULT_SYSTEM_PROMPT, TurnRuntime
from maximus.clock import AppClock
from maximus.config import (
    BrowserConfig,
    ClockConfig,
    DelegationConfig,
    DocumentsConfig,
    DreamConfig,
    JobsConfig,
    LLMConfig,
    LoggingConfig,
    McpConfig,
    MemoryConfig,
    PathsConfig,
    PermissionsConfig,
    RagConfig,
    ServerConfig,
    SessionConfig,
    ShellConfig,
    SkillsConfig,
    VoiceConfig,
    load_config,
)
from maximus.delegation.service import DelegationService
from maximus.diagnostics.logging_setup import RedactionFilter
from maximus.dream import DreamPipeline, DreamScheduler
from maximus.events import SettingDescription
from maximus.jobs.queue import QueueEngine
from maximus.jobs.scheduler import JobScheduler
from maximus.llm import registry as llm_registry
from maximus.llm.anthropic import AnthropicProvider
from maximus.llm.ollama import OllamaProvider
from maximus.llm.registry import ProviderHandle
from maximus.llm.types import ContentDelta, GenerationParams, Message
from maximus.rag.scheduler import DocumentsScheduler
from maximus.rag.service import DocumentsService
from maximus.server.bus import EventBus
from maximus.settings import (
    ALIAS_FIELDS,
    LIVE_FIELDS,
    REFUSED_FIELDS,
    RESTART_FIELDS,
    VOICE_ORDER,
    SettingsError,
    SettingsService,
    described_paths,
    fold_overlay,
    is_sequence,
    mask_secrets,
    options_for,
    overlay_patch,
    recall_for,
)
from maximus.settings_help import HELP
from maximus.skills import SkillsService, SkillStore
from maximus.store.conversations import ConversationStore
from maximus.store.db import connect, migrate
from maximus.store.documents import DocumentsStore
from maximus.store.dream import DreamStore
from maximus.store.jobs import JobStore
from maximus.store.memory import MemoryStore
from maximus.store.queue import QueueStore
from maximus.voice.availability import VoiceAvailability
from maximus.voice.pipeline import VoicePipeline
from maximus.voice.whisper import CACHE_PREFIX, models_dir
from tests.conftest import FakeProvider


def service_at(
    tmp_path: Path, *, env: dict[str, str] | None = None
) -> tuple[SettingsService, TurnRuntime]:
    """A service over a clean config, with the overlay in a temp dir — never the user's."""
    config = load_config(tmp_path / "absent.toml", env=env or {})
    runtime = TurnRuntime(FakeProvider(), EventBus(replay_size=64))
    return SettingsService(config, runtime, overlay_path=tmp_path / "settings.json"), runtime


class _RecordingVoice(VoicePipeline):
    """The real pipeline, recording what the service handed it.

    Real rather than a duck-typed stand-in on purpose: part of what is under test is that
    ``SettingsService`` calls ``apply_config`` with the signature the pipeline actually has,
    and a fake would keep passing after that contract moved. An empty ``VoiceAvailability``
    means nothing is installed, so no process is involved and the TTS parameter push is
    skipped — the VAD rebuild is the whole of the observable effect.
    """

    def __init__(self, *, config: VoiceConfig, runtime: TurnRuntime, bus: EventBus) -> None:
        super().__init__(config=config, availability=VoiceAvailability(), runtime=runtime, bus=bus)
        self.applied: list[VoiceConfig] = []

    def apply_config(self, config: VoiceConfig) -> None:
        super().apply_config(config)
        self.applied.append(config)


def test_a_generation_setting_reaches_the_runtime(tmp_path: Path):
    service, runtime = service_at(tmp_path)
    report = service.update({"llm": {"max_tokens": 512, "temperature": 0.1}})

    assert runtime._params.max_tokens == 512
    assert runtime._params.temperature == 0.1
    assert report.changed == {"llm.max_tokens": 512, "llm.temperature": 0.1}
    assert report.persisted is True


def test_the_service_adopts_the_startup_config_for_the_runtime(tmp_path: Path):
    """Constructing the service is enough; a patch is not needed to get into sync.

    A runtime built without the config's parameters would answer turns at the built-in
    defaults while the panel reported the configured values — two halves of the same
    sentence disagreeing, and no event to explain it.
    """
    config = load_config(tmp_path / "absent.toml", env={"MAXIMUS_LLM_MAX_TOKENS": "6144"})
    runtime = TurnRuntime(FakeProvider(), EventBus(replay_size=64))  # deliberately unwired
    assert runtime._params.max_tokens != 6144

    SettingsService(config, runtime, overlay_path=tmp_path / "settings.json")
    assert runtime._params.max_tokens == 6144


def test_a_setting_the_panel_may_not_set_at_all_is_refused_by_name(tmp_path: Path):
    """Storing `server.port` and echoing it back as saved would be a fake success.

    ADR-051 made the restart-required rows editable, and this one is still refused. It is the
    exception that proves the rule: the shell starts this process with ``--port 0`` and reads the
    port back out of the handshake, so a port written to the overlay is overridden before anything
    reads it. Staging it would be the same fake success, one launch later — and a fixed port could
    also collide with something already listening and take the app down at startup.
    """
    service, _ = service_at(tmp_path)
    before = service.config.server.port

    with pytest.raises(SettingsError, match="not set from the panel") as exc:
        service.update({"server": {"port": 9999}})

    assert exc.value.fields == ("server.port",)
    assert "port of its own choosing" in exc.value.message, "the refusal says why"
    assert service.config.server.port == before
    assert service.pending_restart() == {}, "and it is not staged for the next launch either"
    assert not (tmp_path / "settings.json").exists(), "a refused patch writes no file at all"


def test_opening_the_microphone_cannot_be_a_live_setting(tmp_path: Path):
    """``voice.enabled`` decides launch, so it is staged — never applied to this session.

    A settings patch can come from a file on disk or from a client the user is not looking
    at. If it could open a capture device, a preference change would have turned the
    microphone on — so the value waits for the next launch, and the only way in *now* is the
    ``voice.start`` command, which can only arrive from a connected UI.

    The row is editable now (ADR-051), which is a different claim from "it takes effect now". What
    is asserted here is that the two are still different: the patch is accepted, the microphone
    stays off, and the value that would turn it on is sitting in the file the next launch reads.
    """
    service, _ = service_at(tmp_path)

    report = service.update({"voice": {"enabled": True}})

    assert report.changed == {}, "nothing took effect in this process"
    assert report.staged == {"voice.enabled": True}, "and the report does not pretend otherwise"
    assert service.config.voice.enabled is False, "the microphone is still off"
    assert service.pending_restart() == {"voice.enabled": True}
    assert json.loads((tmp_path / "settings.json").read_text(encoding="utf-8")) == {
        "voice": {"enabled": True}
    }, "the staged value is on disk, which is the whole point of staging it"

    row = {item.path: item for item in service.describe()}["voice.enabled"]
    assert row.patchable is True and row.live is False
    assert row.value is False, "the row shows what is running"
    assert row.pending is True and row.has_pending is True, "and what the next launch would use"
    assert "microphone control" in (row.restart_reason or ""), "the row says why it is waiting"


def test_a_live_voice_change_reaches_the_running_pipeline(tmp_path: Path):
    """The settings panel and the microphone must not be two halves of one sentence arguing.

    ``vad_threshold`` is a live field, which is a claim about the pipeline, not about the
    config object — so the pipeline is what gets checked. The VAD is rebuilt rather than
    retuned in place, which is why an utterance in mid-flight is dropped and logged.
    """
    config = load_config(tmp_path / "absent.toml", env={})
    bus = EventBus(replay_size=64)
    runtime = TurnRuntime(FakeProvider(), bus)
    voice = _RecordingVoice(config=config.voice, runtime=runtime, bus=bus)
    vad_before = voice._vad

    service = SettingsService(
        config, runtime, overlay_path=tmp_path / "settings.json", voice=voice
    )
    assert len(voice.applied) == 1, "construction alone already syncs the pipeline"

    report = service.update({"voice": {"vad_threshold": 0.05, "auto_speak": False}})

    assert report.changed == {"voice.vad_threshold": 0.05, "voice.auto_speak": False}
    assert voice._config.vad_threshold == 0.05, "the pipeline adopted the number"
    assert voice._config.auto_speak is False
    assert voice._vad is not vad_before, "a retuned detector is a new object, not a patched one"


def test_the_voice_language_is_live_and_reaches_the_pipeline(tmp_path: Path):
    """A language change lands on the next sentence, not on the next launch.

    Whisper takes the language as an argument to the call rather than as something baked into
    the loaded weights, and the synthesis host switches voice on a line of stdin — so nothing
    here needs a restart. That matters most while someone is testing whether a language works
    at all: restarting the app to try French would make the test of the feature the feature.
    """
    config = load_config(tmp_path / "absent.toml", env={})
    bus = EventBus(replay_size=64)
    runtime = TurnRuntime(FakeProvider(), bus)
    voice = _RecordingVoice(config=config.voice, runtime=runtime, bus=bus)
    service = SettingsService(
        config, runtime, overlay_path=tmp_path / "settings.json", voice=voice
    )

    report = service.update({"voice": {"language": "en"}})

    assert report.changed == {"voice.language": "en"}
    assert report.persisted is True, "and the next launch starts in the language it was left in"
    assert voice._config.language == "en", "the running pipeline adopted it"
    assert len(voice.applied) == 2, "construction alone already syncs the pipeline, then this"
    assert '"language"' in (tmp_path / "settings.json").read_text(encoding="utf-8")


def test_the_wake_word_settings_are_live_and_reach_the_running_pipeline(tmp_path: Path):
    """Someone who just heard "maximum" fixes it while standing at the microphone.

    All four wake settings are live, and "live" is a claim about the pipeline: the matcher is
    rebuilt from the new phrases on the next frame, not on the next launch. None of them is a
    capability switch — that is what makes them safe to take mid-conversation.
    """
    config = load_config(tmp_path / "absent.toml", env={})
    bus = EventBus(replay_size=64)
    runtime = TurnRuntime(FakeProvider(), bus)
    voice = _RecordingVoice(config=config.voice, runtime=runtime, bus=bus)
    service = SettingsService(
        config, runtime, overlay_path=tmp_path / "settings.json", voice=voice
    )
    # ADR-197: the person ruled the wake word ON after the fresh-VM report.
    assert config.voice.wake_word is True, "the shipped default arms the gate"

    report = service.update(
        {
            "voice": {
                "wake_word": True,
                "wake_words": ["maximus", "maximum"],
                "sleep_words": ["merci maximus"],
                "wake_timeout_s": 30.0,
            }
        }
    )

    assert report.changed == {
        "voice.wake_word": True,
        # The switch rides this dict even though the ADR-197 default already read True, and
        # that is the mechanism's own law, measured on this row's first take: the LIVE half
        # of ``ChangeReport`` names every live row the patch touched — no-op pruning at
        # ``update`` guards only the staged half, because a staged no-op is a restart offer
        # that should vanish while a live no-op is an idempotent re-apply the consumers can
        # absorb. Re-sending an unchanged live switch stays named here, not silently dropped.
        "voice.wake_words": ["maximus", "maximum"],
        "voice.sleep_words": ["merci maximus"],
        "voice.wake_timeout_s": 30.0,
    }
    assert voice._config.wake_word is True, "armed by default, still armed after the retune"
    assert voice._config.wake_words == ("maximus", "maximum")
    assert voice._config.wake_timeout_s == 30.0
    assert len(voice.applied) == 2, "construction alone already syncs the pipeline, then this"


def test_the_wake_settings_are_live_while_the_microphone_switch_is_not(tmp_path: Path):
    """The line the whole feature sits on, drawn where the panel can see it.

    The wake settings decide how speech from a microphone that is *already open* gets routed, so
    changing one cannot turn a capture device on. ``voice.enabled`` is the switch that opens the
    device, and it stays restart-required for that reason: a settings patch can arrive from a
    file on disk or from a client the person at the machine is not looking at.
    """
    service, _ = service_at(tmp_path)
    described = {item.path: item for item in service.describe()}

    assert described["voice.wake_word"].live is True
    assert described["voice.wake_words"].live is True
    assert described["voice.sleep_words"].live is True
    assert described["voice.wake_timeout_s"].live is True
    assert described["voice.enabled"].live is False, "opening a microphone is not a preference edit"
    assert described["voice.enabled"].patchable is True, "a control that waits, not a caption"

    report = service.update({"voice": {"enabled": True}})
    assert report.changed == {} and report.staged == {"voice.enabled": True}
    assert service.config.voice.enabled is False, "and the wake settings never opened one"


def test_a_wake_timeout_outside_its_bounds_is_refused_with_the_field_named(tmp_path: Path):
    """A one-second window makes the microphone unusable, and a day makes the setting a lie.

    The bounds live on the model, so the refusal has to come back naming the field: a panel that
    is told "invalid value" with no path cannot say which box was wrong.

    ``0`` is on the other side of that line and is checked here for the same reason the refusals
    are: it is not the floor, it is a different arrangement — stay armed until the stop phrase —
    and a validator that treated it as "too short" would silently turn off the behaviour the
    person asked for (ADR-048's amendment).
    """
    service, _ = service_at(tmp_path)

    with pytest.raises(SettingsError, match="invalid value") as too_short:
        service.update({"voice": {"wake_timeout_s": 0.5}})
    assert too_short.value.fields == ("voice.wake_timeout_s",)

    with pytest.raises(SettingsError, match="invalid value") as too_long:
        service.update({"voice": {"wake_timeout_s": 7200.0}})
    assert too_long.value.fields == ("voice.wake_timeout_s",)

    assert service.config.voice.wake_timeout_s == 0.0, "nothing moved — and that is the default"

    service.update({"voice": {"wake_timeout_s": 0.0}})
    assert service.config.voice.wake_timeout_s == 0.0, "0 is a setting, not a refusal"

    service.update({"voice": {"wake_timeout_s": 2.0}})
    assert service.config.voice.wake_timeout_s == 2.0, "the floor itself is accepted"


#: Every setting the panel may patch whose value is a list of words. Written out here so that the
#: schema and this list have to agree: a `tuple[str, ...]` added to `config.py` and made patchable
#: fails the assertion in the test below until it appears here, which is where the next one gets
#: caught — and not on the screen of a person being told "Input should be a valid tuple".
LIST_SETTINGS = (
    "voice.wake_words",
    "voice.sleep_words",
    "mcp.servers",
    "mcp.register_tools",
    "permissions.allow",
    "permissions.confirm",
    "permissions.deny",
)


def test_a_list_setting_takes_a_list_and_takes_comma_separated_text(tmp_path: Path):
    """The row that answered "Input should be a valid tuple", and the six that share its shape.

    Measured 2026-10-19: the panel showed ``voice.wake_words`` as ``["maximus"]`` — JSON inside a
    text box — and sent whatever the person then edited back as a *string*. pydantic answers a
    string handed to a ``tuple[str, ...]`` with "Input should be a valid tuple", so the row
    reported "not changed — invalid value", and the one interface built to change the wake word
    could not change it.

    The page now marshals these rows as comma-separated words in both directions. This test is the
    backend's half of that, because the wire is public: a page-side fix alone leaves a hand-written
    patch, a script and the next client meeting the same refusal. The comma spelling is not invented
    for the patch either — it is what ``config.toml`` writes for these fields and what
    ``MAXIMUS_MCP_SERVERS`` and ``MAXIMUS_ALLOWED_ORIGINS`` already take.
    """
    service, _ = service_at(tmp_path)
    described = {item.path: item for item in service.describe()}

    # Which rows are lists is the schema's decision, read off the same fields the patch is validated
    # against. `server.allowed_origins` is a sequence too and is excluded here because no patch may
    # name it at all — it has no control to get this wrong.
    assert {p for p, row in described.items() if is_sequence(p) and row.patchable} == set(
        LIST_SETTINGS
    )
    for path in LIST_SETTINGS:
        # A tuple in the description, a JSON array on the wire — which is why the page sees a list
        # and why it has to send one back rather than the text of the box it drew.
        assert isinstance(described[path].value, (list, tuple)), (
            f"{path} is described to the panel as a list"
        )
        assert described[path].patchable is True

    for path in LIST_SETTINGS:
        section, field = path.split(".")
        report = service.update({section: {field: "alpha, beta ,"}})
        landed = report.changed.get(path, report.staged.get(path))
        assert landed == ["alpha", "beta"], f"{path} took the text form: {report}"

    # A patch that already sends a list still works. That half was never broken — and it is the half
    # the wire tests covered, which is exactly how the string half went unnoticed for this long.
    report = service.update({"voice": {"wake_words": ["maximus", "maximum"]}})
    assert report.changed == {"voice.wake_words": ["maximus", "maximum"]}
    assert service.config.voice.wake_words == ("maximus", "maximum")

    # One word with no comma is a one-entry list, not a string the field rejects.
    assert service.update({"voice": {"wake_words": "maximus"}}).changed == {
        "voice.wake_words": ["maximus"]
    }
    # Compared as a list, because the assertion two lines up has already told the type checker how
    # many entries that tuple has — and it is right about *that* patch, not about this one.
    assert list(service.config.voice.wake_words) == ["maximus"], "and the running pipeline has it"


def test_an_emptied_optional_row_goes_back_to_its_default_and_not_to_a_folder(tmp_path: Path):
    """Deleting the text in an optional row means "unset it", in both directions.

    Measured before the rule, and three different ways wrong. ``llm.top_p`` was refused outright —
    ``invalid value … Input should be a valid number, unable to parse string as a number`` — so the
    row that exists to let the engine's own default back in could not be cleared from the panel.
    ``logging.file``, ``jobs.log_file`` and ``skills.dir`` were **accepted**, because pydantic
    builds a ``Path`` from the empty string without complaint: the stored value came out as
    ``Path('.')``, the folder this process happens to have been started in. For an installed build
    that is the install directory, which is where the skill files would then have been written.

    Every field this rule touches is one whose own annotation accepts ``None``, and for every one
    of them ``None`` is the documented default — so an empty box and an unset field are the same
    request.
    """
    service, _ = service_at(tmp_path)

    assert service.update({"llm": {"top_p": 0.9}}).changed == {"llm.top_p": 0.9}
    assert service.config.llm.top_p == 0.9
    assert service.update({"llm": {"top_p": ""}}).changed == {"llm.top_p": None}
    assert service.config.llm.top_p is None, "the engine's own default is back in play"

    for section, field in (("logging", "file"), ("jobs", "log_file"), ("skills", "dir")):
        report = service.update({section: {field: ""}})
        landed = report.changed.get(f"{section}.{field}", report.staged.get(f"{section}.{field}"))
        assert landed is None, f"{section}.{field}: {report}"

    # The other door: a launch reads the overlay this patch just wrote, and must not start with a
    # path of ``.``. This is the half that decides where the files actually go.
    reopened, _ = service_at(tmp_path)
    assert reopened.config.logging.file is None
    assert reopened.config.jobs.log_file is None
    assert reopened.config.skills.dir is None


def test_an_unset_optional_row_is_described_as_not_set_rather_than_as_nothing_said(tmp_path: Path):
    """The panel has two different sentences here, and the frame decides which one it may use.

    ``build_event`` drops a None field from a payload, so a row whose value is None arrives with no
    ``value`` key at all — and the panel reads that as "not reported", which is what it says about
    a backend that told it nothing. The backend did answer: the setting is unset, which is the
    row's own ``not set``. Sending the empty string is also what closes the round trip with the
    rule above, because an empty box patches back to None.
    """
    service, _ = service_at(tmp_path)
    described = {item.path: item for item in service.describe()}

    for path in ("llm.top_p", "logging.file", "jobs.log_file", "skills.dir"):
        assert described[path].value == "", f"{path} is described as unset"

    # A row that is not optional keeps its value, and a row that is not a path keeps its type.
    # 32768 is the person's own 2026-11-11 default (ADR-175 — they first typed 32765 and
    # corrected it to 32768 the same day). This pin is the guard that any future move of the
    # default is a decision, not an accident.
    assert described["llm.max_tokens"].value == 32768


def test_a_settings_file_holding_text_for_a_list_is_read_as_the_list(tmp_path: Path):
    """The same spelling through the other door a patch comes through.

    ``settings.json`` is user-editable text, and a person who writes the comma form there should not
    have the whole overlay dropped — dropping it is the documented answer to a file this build
    rejects, which would make a working spelling look like a corrupt one.
    """
    config = load_config(tmp_path / "absent.toml", env={})
    overlay = tmp_path / "settings.json"
    overlay.write_text('{"voice": {"wake_words": "maximus, maximum"}}', encoding="utf-8")

    patch = overlay_patch(overlay, config)
    assert patch == {"voice": {"wake_words": "maximus, maximum"}}, (
        "reading the file is not rewriting it"
    )
    assert fold_overlay(config, patch).voice.wake_words == ("maximus", "maximum")


def test_an_empty_phrase_list_is_accepted_and_says_what_it_does(tmp_path: Path):
    """Clearing the box is a real value with a silent consequence, so the row speaks for it.

    ``voice.wake._phrases`` drops blank entries because an empty phrase would match every
    utterance; an empty *list* matches nothing. The schema accepts it, so the panel cannot call it
    invalid — what it can do, in the same place the Whisper warning already lives, is say before the
    microphone goes quiet that with the wake-word switch on nothing arms it and nothing puts it back
    to sleep. While that switch is off the phrases are not read at all, and the row keeps quiet too.
    """
    service, _ = service_at(tmp_path)
    rows = {item.path: item for item in service.describe()}
    assert rows["voice.wake_words"].warning is None, "the switch is off, so the lists are not read"

    service.update({"voice": {"wake_word": True, "wake_words": "", "sleep_words": ""}})
    assert service.config.voice.wake_words == (), "an empty list is a value, not a refusal"

    rows = {item.path: item for item in service.describe()}
    assert "no phrase arms the microphone" in (rows["voice.wake_words"].warning or "")
    assert "nothing puts the microphone back to sleep" in (
        rows["voice.sleep_words"].warning or ""
    )

    # With the phrases back, the warning goes away by itself — it describes the value in force, and
    # there is nothing left to warn about.
    service.update({"voice": {"wake_words": "maximus", "sleep_words": "merci maximus"}})
    rows = {item.path: item for item in service.describe()}
    assert rows["voice.wake_words"].warning is None
    assert rows["voice.sleep_words"].warning is None


def test_putting_a_list_row_back_to_what_is_running_withdraws_the_restart(tmp_path: Path):
    """A list and a tuple of the same words are one value, and the dedup rule has to know it.

    ``mcp.servers`` is restart-required, so staging it leaves the restart banner standing; staging
    the value the process already has is not a change and withdraws it. Measured 2026-10-19 before
    the fix, that rule silently failed for *every* list row: the configuration holds a tuple, a
    patch carries a list, and ``["playwright"] == ("playwright",)`` is False in Python — so putting
    a list row back to where it started kept offering a restart for nothing.
    """
    service, _ = service_at(tmp_path)

    report = service.update({"mcp": {"servers": ["playwright"]}})
    assert report.changed == {} and report.staged == {}, "the same list of words is not a change"
    assert service.pending_restart() == {}

    report = service.update({"mcp": {"servers": "playwright"}})
    assert report.staged == {}, "nor is the text form of it"

    # And a list row that really does change still stages, with the banner and all.
    assert service.update({"mcp": {"servers": "playwright, somethingelse"}}).staged == {
        "mcp.servers": ["playwright", "somethingelse"]
    }
    assert service.pending_restart() == {"mcp.servers": ["playwright", "somethingelse"]}


def test_a_voice_patch_mixing_both_kinds_reaches_the_pipeline_with_the_live_half(
    tmp_path: Path,
):
    """One staged field must not cost the person the field that would have taken effect.

    The report says which is which. A patch mixing a live field with a restart-required one used to
    be refused whole; since ADR-051 the live half lands on the object that speaks, and the
    restart-required half waits for the launch that can honour it.

    What has not loosened is the pipeline. It is never handed the staged value, because a frame
    size the frame reader was not built with is the kind of number that makes a capture subprocess
    hand over audio the speech detector cannot time — which is why it is restart-required.
    """
    config = load_config(tmp_path / "absent.toml", env={})
    bus = EventBus(replay_size=64)
    runtime = TurnRuntime(FakeProvider(), bus)
    voice = _RecordingVoice(config=config.voice, runtime=runtime, bus=bus)
    service = SettingsService(
        config, runtime, overlay_path=tmp_path / "settings.json", voice=voice
    )

    report = service.update({"voice": {"tts_rate": 4, "frame_ms": 40}})

    assert report.changed == {"voice.tts_rate": 4}
    assert report.staged == {"voice.frame_ms": 40}
    assert voice._config.tts_rate == 4, "the live half reached the object that speaks"
    assert voice._config.frame_ms == config.voice.frame_ms, (
        "the staged half did not — a capture pipeline cannot be retuned under itself"
    )


def test_a_capture_rate_this_build_cannot_run_at_is_refused_rather_than_staged(tmp_path: Path):
    """44100 used to be accepted and staged, and nothing downstream could use it.

    The frame reader cuts ``frame_ms`` worth of *bytes*, the speech detector turns a frame back
    into milliseconds by dividing by the same constant, and Whisper's client takes a sample rate
    and ignores it. A staged 44100 was therefore a promise the next launch would capture at a
    rate the sentence splitter cannot read: every "30 ms" frame really 10 ms, every sentence cut
    at a third of ``max_segment_ms``. Refusing it where it is written, naming the field, is the
    same shape as every other value that could never work.
    """
    config = load_config(tmp_path / "absent.toml", env={})
    service = SettingsService(config, TurnRuntime(FakeProvider(), EventBus(replay_size=8)))

    with pytest.raises(SettingsError, match="invalid value") as refused:
        service.update({"voice": {"sample_rate": 44_100}})
    assert refused.value.fields == ("voice.sample_rate",)
    assert service.config.voice.sample_rate == 16_000, "nothing moved"


class _RecordingDream(DreamScheduler):
    """The real scheduler, recording what the service handed it.

    Same reason as ``_RecordingVoice``: part of the contract is that ``SettingsService`` calls
    ``apply_config`` with the signature the scheduler actually has, and a duck-typed stand-in
    would keep passing after that signature moved. ``schedule=""`` keeps the clock disarmed, so
    nothing here needs an event loop — the arming behaviour is tested in ``test_dream.py``, where
    there is a clock to move.
    """

    def __init__(
        self, *, pipeline: DreamPipeline, dreams: DreamStore, config: DreamConfig, bus: EventBus
    ) -> None:
        super().__init__(pipeline=pipeline, dreams=dreams, config=config, bus=bus)
        self.applied: list[DreamConfig] = []

    def apply_config(self, config: DreamConfig) -> None:
        super().apply_config(config)
        self.applied.append(config)


def dream_service_at(
    tmp_path: Path, *, clock: AppClock | None = None
) -> tuple[SettingsService, _RecordingDream, MemoryStore, DreamStore]:
    """A service wired to a real journal, a real memory store and a real scheduler.

    ``clock`` is optional because most of these tests never touch ``[clock]``; the two that do pass
    one, which is what ``serve()`` always does.
    """
    conn = connect(tmp_path / "maximus.db")
    migrate(conn)
    memory, journal = MemoryStore(conn), DreamStore(conn)
    bus = EventBus(replay_size=64)
    provider = FakeProvider()
    runtime = TurnRuntime(provider, bus)
    config = load_config(tmp_path / "absent.toml", env={})
    scheduler = _RecordingDream(
        pipeline=DreamPipeline(
            provider=provider,
            params=GenerationParams(model="fake-model", max_tokens=512),
            memory=memory,
            dreams=journal,
            config=config.dream,
            bus=bus,
        ),
        dreams=journal,
        config=config.dream,
        bus=bus,
    )
    service = SettingsService(
        config, runtime, overlay_path=tmp_path / "settings.json", dream=scheduler, clock=clock
    )
    return service, scheduler, memory, journal


def test_a_dream_limit_reaches_the_scheduler_and_the_pipeline(tmp_path: Path):
    """"Live" is a claim about the job, not about the config object.

    The scheduler holds the rules and the pipeline reads them per stage; if only the config
    moved, the panel would report a budget the next run ignored.
    """
    service, scheduler, _memory, _journal = dream_service_at(tmp_path)
    assert len(scheduler.applied) == 1, "construction alone already syncs the scheduler"

    report = service.update({"dream": {"token_budget": 4_000, "schedule": "04:15"}})

    assert report.changed == {"dream.token_budget": 4_000, "dream.schedule": "04:15"}
    assert scheduler._config.token_budget == 4_000
    assert scheduler._config.schedule == "04:15"
    assert scheduler._pipeline._config.token_budget == 4_000, "the worker sees it too"
    assert scheduler.surface().schedule == "04:15", "and so does the journal the user reads"


def test_catch_up_can_be_switched_from_the_panel_for_the_next_launch(tmp_path: Path):
    """Live in the sense that the process holds the value; honest about when it acts.

    By the time anyone can change this setting, tonight's missed hour has either been made up or
    it has not. A patch that also started a job would be a side effect nobody asked for, so the
    value lands and waits for the next launch — which is what the panel says next to it.
    """
    service, scheduler, _memory, _journal = dream_service_at(tmp_path)
    assert scheduler.surface().catch_up is True, "on by default: a desktop machine is off at 03:30"

    report = service.update({"dream": {"catch_up": False}})

    assert report.changed == {"dream.catch_up": False}
    assert scheduler._config.catch_up is False
    assert scheduler.applied[-1].catch_up is False, "the scheduler was handed the new block"
    assert scheduler.surface().catch_up is False, "and the journal shows the rule it holds"
    assert scheduler._loop_task is None, "changing it starts nothing"


def test_switching_dream_on_or_off_is_staged_and_never_applied(tmp_path: Path):
    """A settings patch may retune a job; it may not arm or disarm one *in this process*.

    ``dream.enabled`` decides whether a background process will call the model unattended, which
    is a decision made at launch with the rest of the machine's guarantees. ``dream.auto_commit``
    decides whether a memory may be written with nobody reading it, and a patch arriving from a
    file on disk — or from a client the user is not looking at — must not be able to turn that on
    between one run and the next.

    Both are editable from the panel now, and the value of that edit is that it waits: the arm or
    disarm happens at the next launch, with every other launch-time guarantee around it, and the
    person has asked for that launch by pressing restart.
    """
    service, scheduler, _memory, _journal = dream_service_at(tmp_path)

    for field, value, why in (
        ("enabled", True, "armed at launch"),
        ("auto_commit", True, "unreviewed"),
    ):
        report = service.update({"dream": {field: value}})
        assert report.changed == {}, "nothing landed in this process"
        assert report.staged == {f"dream.{field}": value}, "and the report names what waits"
        row = {item.path: item for item in service.describe()}[f"dream.{field}"]
        assert why in (row.restart_reason or ""), "the row says why it is waiting, in its own words"

    # The scheduler still holds exactly what the launch config said — and so does the panel, which
    # is the only way "waiting for a restart" can be a true sentence about both of them.
    assert scheduler._config.enabled is service.config.dream.enabled
    assert scheduler._config.auto_commit is service.config.dream.auto_commit
    assert len(scheduler.applied) == 1, "a staged patch never reaches the scheduler"
    # The journal's own frame is what the dream panel paints its switch from, and the row above is
    # what says a change is waiting. Both have to be true at once, or the panel's "saved for the
    # next launch" sentence is describing a state neither surface can show.
    assert scheduler.surface().auto_commit is False, (
        "the journal frame still reports what this process does"
    )


def test_a_patch_mixing_live_and_restart_fields_says_which_half_landed(tmp_path: Path):
    """ADR-051 changed this behaviour on purpose, which is worth a test of its own.

    A patch naming a restart-required field used to be refused whole, live half included. That was
    defensible while the panel could not edit those rows at all — one refusal, one sentence, nothing
    lost. It is not defensible now: the restart-required half is *staged*, which is not a failure,
    and refusing the live half beside it would throw away a change the person asked for and this
    process can honestly make.

    Atomicity still means something where it means something: an invalid value in a patch changes
    nothing at all, because there is no honest way to split a value that works from one that does
    not. The line is "cannot be done here" versus "cannot be done".
    """
    service, scheduler, _memory, _journal = dream_service_at(tmp_path)

    report = service.update({"dream": {"max_episodes": 40, "auto_commit": True}})

    assert report.changed == {"dream.max_episodes": 40}, "the half this process can honour lands"
    assert report.staged == {"dream.auto_commit": True}, "the other half is reported as waiting"
    assert scheduler._config.max_episodes == 40, "and it reached the object that runs the job"
    assert scheduler._config.auto_commit is service.config.dream.auto_commit, (
        "the capability switch did not"
    )


class _RecordingJobs(JobScheduler):
    """The same clock, keeping every ``[jobs]`` block it was handed.

    "Live" is a claim about the object that runs the schedule, and the only way to check it is
    to ask that object. The clock is deliberately never started here: a settings patch must not
    arm one, and a test that armed it in the fixture could not tell that from the patch.
    """

    def __init__(
        self, *, jobs: JobStore, runtime: TurnRuntime, config: JobsConfig, bus: EventBus
    ) -> None:
        super().__init__(jobs=jobs, runtime=runtime, config=config, bus=bus)
        self.applied: list[JobsConfig] = []

    def apply_config(self, config: JobsConfig) -> None:
        super().apply_config(config)
        self.applied.append(config)


def jobs_service_at(
    tmp_path: Path, *, clock: AppClock | None = None
) -> tuple[SettingsService, _RecordingJobs, JobStore]:
    """A service over a real job table and a real, unarmed clock.

    The store is handed the same ``AppClock`` the service gets, which is how ``serve()`` builds
    them: the instant the panel is shown for a job and the instant the clock waits on have to come
    from one answer to what time it is.
    """
    conn = connect(tmp_path / "maximus.db")
    migrate(conn)
    store = JobStore(conn, clock=clock)
    bus = EventBus(replay_size=64)
    runtime = TurnRuntime(FakeProvider(), bus)
    config = load_config(tmp_path / "absent.toml", env={})
    scheduler = _RecordingJobs(jobs=store, runtime=runtime, config=config.jobs, bus=bus)
    service = SettingsService(
        config, runtime, overlay_path=tmp_path / "settings.json", jobs=scheduler, clock=clock
    )
    return service, scheduler, store


def test_a_job_limit_reaches_the_clock_and_the_panel(tmp_path: Path):
    """The idle gate and both limits are live, and "live" means the clock holds them.

    The panel's rule chips are painted from ``scheduler.surface()``, so a patch that moved only
    the config object would show a rule the next run ignored.
    """
    service, scheduler, _store = jobs_service_at(tmp_path)
    assert len(scheduler.applied) == 1, "construction alone already syncs the clock"

    report = service.update({"jobs": {"idle_only": False, "max_output_chars": 900}})

    assert report.changed == {"jobs.idle_only": False, "jobs.max_output_chars": 900}
    assert scheduler._config.idle_only is False
    assert scheduler.applied[-1].max_output_chars == 900, "the clock was handed the new block"
    assert scheduler.surface().idle_only is False, "and the panel shows the rule it holds"
    assert scheduler._loop_task is None, "changing it starts nothing"


class _RecordingQueue(QueueEngine):
    """A queue engine that keeps every ``[jobs]`` block it was handed (ADR-202).

    The seat ceiling's "live" claim is a claim about the object that takes the seats, and
    the only way to check it is to ask that engine. Nothing here starts a pump.
    """

    def __init__(
        self,
        *,
        queue: QueueStore,
        conversations: ConversationStore,
        runtime: TurnRuntime,
        config: JobsConfig,
        bus: EventBus,
    ) -> None:
        super().__init__(
            queue=queue, conversations=conversations, runtime=runtime, config=config, bus=bus
        )
        self.applied: list[JobsConfig] = []

    def apply_config(self, config: JobsConfig) -> None:
        super().apply_config(config)
        self.applied.append(config)


def queue_service_at(tmp_path: Path) -> tuple[SettingsService, _RecordingQueue, QueueStore]:
    """A service over a real queue table and a real, never-started engine."""
    conn = connect(tmp_path / "maximus.db")
    migrate(conn)
    store = QueueStore(conn)
    transcripts = ConversationStore(conn)
    bus = EventBus(replay_size=64)
    runtime = TurnRuntime(FakeProvider(), bus)
    config = load_config(tmp_path / "absent.toml", env={})
    engine = _RecordingQueue(
        queue=store, conversations=transcripts, runtime=runtime, config=config.jobs, bus=bus
    )
    service = SettingsService(
        config, runtime, overlay_path=tmp_path / "settings.json", queue=engine
    )
    return service, engine, store


async def test_the_seat_ceiling_patch_reaches_the_engine_that_takes_the_seats(
    tmp_path: Path,
) -> None:
    """``jobs.queue_workers`` is live in ADR-200's exact posture (ADR-202).

    The panel's box paints from ``engine.surface()``, so a patch that moved only the config
    object would paint a ceiling the next seat ignored — and the engine's ``apply_config``
    repaints ``queue.state`` itself, which is how raising the number in one window moves the
    box in the other, in the same round trip as the patch. Async only because the engine's
    pump request needs a running loop; nothing here waits on one.
    """
    service, engine, _store = queue_service_at(tmp_path)

    report = service.update({"jobs": {"queue_workers": 5}})

    assert report.changed == {"jobs.queue_workers": 5}
    assert engine.applied[-1].queue_workers == 5, "the engine was handed the new block"
    assert engine.surface().max_workers == 5, "and the panel shows the ceiling it holds"
    await engine.stop()


def test_the_job_clock_and_its_log_file_wait_for_the_next_launch(tmp_path: Path):
    """A settings patch may retune a run; it may not arm the clock or move its log file *now*.

    ``jobs.enabled`` is the same rule as ``dream.enabled``: it decides whether a background caller
    of the model exists, and that is decided at launch. ``jobs.log_file`` has its own reason — the
    handler holding the file open was opened at launch, so a patch that changed the path would leave
    this process's runs in a file the panel no longer names.

    Both are staged now rather than refused, and the log-file case shows what staging buys: the
    next launch opens the file the panel names, so the disagreement lasts exactly as long as the
    person chose to leave it, instead of being permanent and silent.
    """
    service, scheduler, _store = jobs_service_at(tmp_path)

    for field, value, why in (
        ("enabled", False, "armed at launch"),
        ("log_file", "elsewhere.log", "handler is open"),
    ):
        report = service.update({"jobs": {field: value}})
        assert report.changed == {}, "nothing landed in this process"
        assert report.staged == {f"jobs.{field}": value}, "and the report names what waits"
        row = {item.path: item for item in service.describe()}[f"jobs.{field}"]
        assert why in (row.restart_reason or ""), "the row says why it is waiting, in its own words"

    assert scheduler._config.enabled is service.config.jobs.enabled
    assert scheduler._config.log_file == service.config.jobs.log_file
    assert len(scheduler.applied) == 1, "a staged patch never reaches the clock"


def test_a_job_patch_that_mixes_both_kinds_reports_both(tmp_path: Path):
    """The live half lands; the restart half waits. Neither claim is made about the other."""
    service, scheduler, _store = jobs_service_at(tmp_path)

    report = service.update({"jobs": {"catch_up": False, "enabled": False}})

    assert report.changed == {"jobs.catch_up": False}
    assert report.staged == {"jobs.enabled": False}
    assert scheduler._config.catch_up is False, "the live half reached the clock"
    assert scheduler._config.enabled is True, "the staged half did not arm or disarm it"


class _RecordingDocuments(DocumentsScheduler):
    """The same night clock, keeping every ``[documents]`` block it was handed (ADR-165).

    The same bargain as the jobs recorder, and the reason for it is heavier here: the thing a
    patch must never do is arm an unattended walk over the person's own file tree, and a fixture
    that armed the clock could not tell that violation from normal operation.
    """

    def __init__(
        self,
        *,
        service: DocumentsService,
        store: DocumentsStore,
        config: DocumentsConfig,
        rag_source: Callable[[], RagConfig],
    ) -> None:
        super().__init__(
            service=service, store=store, config=config, rag_source=rag_source
        )
        self.applied: list[DocumentsConfig] = []

    def apply_config(self, config: DocumentsConfig) -> None:
        super().apply_config(config)
        self.applied.append(config)


def documents_service_at(
    tmp_path: Path, *, clock: AppClock | None = None
) -> tuple[SettingsService, _RecordingDocuments, DocumentsService]:
    """A service over a real documents table, a real unarmed clock, and the real panel service.

    The composition root's augment hook is installed here exactly as ``__main__.py`` installs
    it — half the claim these tests make, that a live patch repaints the drawer, is invisible
    without the hook.
    """
    conn = connect(tmp_path / "maximus.db")
    migrate(conn)
    store = DocumentsStore(conn)
    bus = EventBus(replay_size=64)
    runtime = TurnRuntime(FakeProvider(), bus)
    config = load_config(tmp_path / "absent.toml", env={})
    service = DocumentsService(
        rag_source=lambda: config.rag,
        store=store,
        data_dir=tmp_path,
        bus=bus,
        client_factory=lambda _rag: None,  # type: ignore[arg-type,return-value]
        embedder_factory=lambda **_kw: None,  # type: ignore[arg-type]
    )
    scheduler = _RecordingDocuments(
        service=service,
        store=store,
        config=config.documents,
        rag_source=lambda: config.rag,
    )
    service.set_state_augment(scheduler.augment)
    settings = SettingsService(
        config,
        runtime,
        overlay_path=tmp_path / "settings.json",
        documents=scheduler,
        clock=clock,
    )
    return settings, scheduler, service


def test_a_documents_option_lands_on_the_running_clock(tmp_path: Path) -> None:
    """The hour and both gates are live — live means the clock this process runs holds them, and
    the drawer's paint moves with it in the same call. ``enabled`` is the exception, and the next
    test is its own."""
    service, scheduler, panel = documents_service_at(tmp_path)
    assert len(scheduler.applied) == 1, "construction alone already syncs the clock"

    report = service.update(
        {"documents": {"schedule": "03:15", "idle_only": False, "catch_up": False}}
    )
    assert report.changed == {
        "documents.schedule": "03:15",
        "documents.idle_only": False,
        "documents.catch_up": False,
    }
    assert scheduler._config.schedule == "03:15", "the clock holds the new hour"
    assert scheduler._config.idle_only is False and scheduler._config.catch_up is False
    assert scheduler._loop_task is None, "changing it starts nothing"
    assert panel.surface().schedule == "03:15", "the drawer reads the clock, not the overlay"
    assert panel.surface().next_run_at is not None, "the panel answers 'when' without a restart"


def test_the_documents_clock_waits_for_the_next_launch(tmp_path: Path) -> None:
    """``documents.enabled`` keeps ``dream.enabled``'s and ``jobs.enabled``'s law, restated for
    the heavier case: what this switch arms is an unattended walk over the person's file tree.
    Staged with its reason, and it does not so much as reach the clock."""
    service, scheduler, _panel = documents_service_at(tmp_path)

    report = service.update({"documents": {"enabled": True}})
    assert report.changed == {}, "nothing landed in this process"
    assert report.staged == {"documents.enabled": True}, "and the report names what waits"
    row = {item.path: item for item in service.describe()}["documents.enabled"]
    assert "armed at launch" in (row.restart_reason or ""), "the row says why in its own words"
    assert scheduler._config.enabled is False, "the staged half armed nothing"
    assert len(scheduler.applied) == 1, "a staged patch never reaches the clock"


def test_an_impossible_night_hour_writes_nothing_anywhere(tmp_path: Path) -> None:
    """The validator rejects before the overlay, before the clock, before the paint: the clock
    keeps the hour it had, and no settings file exists to carry the lie to the next launch."""
    service, scheduler, panel = documents_service_at(tmp_path)

    with pytest.raises(SettingsError, match="invalid value") as refused:
        service.update({"documents": {"schedule": "25:99"}})
    assert refused.value.fields == ("documents.schedule",)
    assert scheduler._config.schedule == "02:00", "the clock never saw the impossible hour"
    assert len(scheduler.applied) == 1, "construction was the only apply"
    assert panel.surface().schedule == "02:00"
    assert not (tmp_path / "settings.json").exists(), "a refused patch writes no file at all"


class _RecordingDelegation(DelegationService):
    """The real worker service, keeping every limits-block the settings layer hands it.

    A4 (2026-11-12 audit): the three ``[delegation]`` bounds sit in LIVE_FIELDS and the panel
    says a patch lands on the next delegation — but no consumer was ever handed the new
    config, so the object that ENFORCES them kept reading the snapshot startup gave it. The
    numbers below are read off the real properties, not off the recording; the recording is
    only the witness that a refusal never reaches the service.
    """

    def __init__(self, config: DelegationConfig) -> None:
        super().__init__(
            config, engine_endpoint="http://127.0.0.1:8080", engine_name="strata"
        )
        self.applied: list[DelegationConfig] = []

    def apply_limits(self, config: DelegationConfig) -> None:
        super().apply_limits(config)
        self.applied.append(config)


def test_the_three_live_delegation_bounds_reach_the_service_that_enforces_them(
    tmp_path: Path,
) -> None:
    """The trio is live in the list, in the panel's words and in the log - and now in the service.

    ``__main__._build_settings`` describes this finding's failure mode word for word ("a consumer
    left out of an argument list is not an error"); the delegation section was that consumer, left
    out whole. The staged half rides beside it, because the same patch must NOT do the one thing
    the live trio is not: a patch to ``enabled`` stages for the next launch and never arms a
    worker in this process.
    """
    config = load_config(tmp_path / "absent.toml", env={})
    bus = EventBus(replay_size=64)
    runtime = TurnRuntime(FakeProvider(), bus)
    delegation = _RecordingDelegation(config.delegation)
    settings = SettingsService(
        config,
        runtime,
        overlay_path=tmp_path / "settings.json",
        delegation=delegation,
    )
    assert len(delegation.applied) == 1, "construction syncs once, like every other consumer"

    report = settings.update(
        {"delegation": {"timeout_s": 120.0, "max_output_chars": 4000, "max_per_turn": 3}}
    )
    assert report.changed == {
        "delegation.timeout_s": 120.0,
        "delegation.max_output_chars": 4000,
        "delegation.max_per_turn": 3,
    }
    assert delegation.timeout_s == 120.0, "the enforcement point holds the new window"
    assert delegation.max_output_chars == 4000 and delegation.max_per_turn == 3
    assert delegation.status(connected=False).timeout_s == 120.0, "the panel reads the same number"
    assert len(delegation.applied) == 2, "construction, then this patch"

    staged = settings.update({"delegation": {"enabled": True}})
    assert staged.changed == {}, "nothing about existing a worker lands live"
    assert staged.staged == {"delegation.enabled": True}
    assert delegation.enabled is False, "a patch cannot start a worker; only a launch can"
    assert len(delegation.applied) == 2, "a staged patch reaches no consumer at all"


class _RecordingSkills(SkillsService):
    """The same service, keeping every ``[skills]`` block it was handed.

    "Live" here is a claim about the object that builds the injected block and answers the panel, so
    that object is what gets asked. The subclass also lets a refusal be caught red-handed: a patch
    that reached ``apply_config`` at all would append a block.
    """

    def __init__(self, **kwargs: object) -> None:
        super().__init__(**kwargs)  # type: ignore[arg-type]
        self.applied: list[SkillsConfig] = []

    def apply_config(self, config: SkillsConfig) -> None:
        super().apply_config(config)
        self.applied.append(config)


def skills_service_at(tmp_path: Path) -> tuple[SettingsService, _RecordingSkills, EventBus]:
    """A service over a real skills directory, with the bus the panel would be watching."""
    bus = EventBus(replay_size=64)
    config = load_config(tmp_path / "absent.toml", env={})
    runtime = TurnRuntime(FakeProvider(), bus)
    store = SkillStore(tmp_path / "skills")
    store.load()
    skills = _RecordingSkills(
        store=store,
        config=config.skills,
        provider=FakeProvider([]),
        params=GenerationParams(model=config.llm.model),
        conversations=None,
        slot_busy=lambda: False,
        bus=bus,
    )
    service = SettingsService(
        config, runtime, overlay_path=tmp_path / "settings.json", skills=skills
    )
    return service, skills, bus


def test_a_skills_budget_reaches_the_injected_block_and_the_panel(tmp_path: Path):
    """All four ``[skills]`` budgets are live, and "live" means the next turn honours them.

    ``max_context_chars`` is the one with a visible consequence: it decides how many activated
    skills fit, so the panel's "2 of 3 are reaching the model" has to move with the patch. A panel
    that kept the old number would report a budget the process is not using.
    """
    service, skills, bus = skills_service_at(tmp_path)
    skills.create(name="short", prompt="be brief")
    skills.create(name="long", prompt="y" * 500)
    assert len(skills.applied) == 1, "construction alone already hands the block over"

    report = service.update(
        {"skills": {"max_context_chars": 500, "distill_max_messages": 6, "distill_timeout_s": 30.0}}
    )

    assert report.changed == {
        "skills.max_context_chars": 500,
        "skills.distill_max_messages": 6,
        "skills.distill_timeout_s": 30.0,
    }
    assert skills.config.max_context_chars == 500
    assert skills.applied[-1].distill_max_messages == 6, "the service was handed the new block"
    assert skills.surface().max_context_chars == 500, "and the panel is painted from what it holds"
    assert skills.surface().omitted == 1, "the 500-character skill no longer fits"
    assert skills.context_hook()() != "", "the shorter one still reaches the turn"

    frames = [event.type for event in bus.subscribe(replay_from=0).replay]
    assert "skills.state" not in frames, "the repaint is a state frame, never a replayed one"


def test_switching_skills_on_or_moving_their_directory_waits_for_a_restart(tmp_path: Path):
    """A settings patch may retune the budgets; it may not decide whether turns carry skills.

    ``skills.enabled`` follows the same rule as ``jobs.enabled``: it decides whether the runtime is
    handed a skills hook at all, which is fixed when the runtime is built. ``skills.dir`` has its
    own reason — repointing the directory mid-session would be a way to make the assistant start
    following a different set of instructions in the middle of a conversation.

    Staging keeps the second reason intact. The new directory is written down and read by the *next*
    launch, so the switch still happens at the one moment the person asked for, with the turns they
    had already had behind it. What changed is that the row is a control instead of a caption.
    """
    service, skills, _bus = skills_service_at(tmp_path)

    for field, value, why in (
        ("enabled", False, "fixed when the runtime is built"),
        ("dir", "elsewhere", "read at launch"),
    ):
        report = service.update({"skills": {field: value}})
        assert report.changed == {} and report.staged[f"skills.{field}"] == value
        row = {item.path: item for item in service.describe()}[f"skills.{field}"]
        assert why in (row.restart_reason or ""), "the row says why it is waiting, in its own words"

    assert skills.config.enabled is True
    assert len(skills.applied) == 1, "a staged patch never reaches the service"


def test_a_skill_patch_that_mixes_both_kinds_reports_both(tmp_path: Path):
    """The budget lands on the next turn; the capability switch lands on the next launch."""
    service, skills, _bus = skills_service_at(tmp_path)

    report = service.update({"skills": {"max_context_chars": 500, "enabled": False}})

    assert report.changed == {"skills.max_context_chars": 500}
    assert report.staged == {"skills.enabled": False}
    assert skills.config.max_context_chars == 500
    assert skills.applied[-1].enabled is True, "the service was never handed the staged switch"


def test_an_unknown_setting_is_refused(tmp_path: Path):
    service, _ = service_at(tmp_path)
    with pytest.raises(SettingsError, match="not a setting this build knows") as exc:
        service.update({"llm": {"temperaturee": 0.2}})
    assert exc.value.fields == ("llm.temperaturee",)


def test_a_patch_with_one_bad_value_changes_nothing_at_all(tmp_path: Path):
    """Atomicity: the good half of a broken patch must not be applied."""
    service, runtime = service_at(tmp_path)
    before = service.config.llm.model_dump()

    with pytest.raises(SettingsError, match="invalid value"):
        service.update({"llm": {"max_tokens": 4096, "temperature": 99}})

    assert service.config.llm.model_dump() == before
    assert runtime._params.max_tokens != 4096


def test_a_patch_cannot_reach_the_loopback_guard_at_all(tmp_path: Path):
    """``bind_host`` is refused before it is validated — and, new since ADR-051, not staged either.

    The loopback guard is the second line of defence here, not the first. The patch used to be
    refused because the socket is already bound, which was enough while nothing the panel could
    change led anywhere. A restart is now a thing a settings patch can ask the shell for, so a
    *staged* ``bind_host`` would be a way through the guard that begins at a legitimate button — the
    panel's own. That is why these paths are refused outright rather than staged, and why the
    assertion has to cover the whole shape: refused by name, nothing pending, nothing written, and
    the row rendered as a caption with no box to type in.
    """
    service, _ = service_at(tmp_path)
    with pytest.raises(SettingsError, match="not set from the panel") as exc:
        service.update({"server": {"bind_host": "0.0.0.0"}})

    assert exc.value.fields == ("server.bind_host",)
    assert "config.toml" in exc.value.message, "the refusal says where it is actually set"
    assert service.config.server.bind_host == "127.0.0.1"
    assert service.pending_restart() == {}, "and it is not waiting on a restart a patch can ask for"
    assert not (tmp_path / "settings.json").exists(), (
        "nothing reached the file the next launch reads"
    )

    row = {item.path: item for item in service.describe()}["server.bind_host"]
    assert row.patchable is False, "the panel shows the reason, and no control"
    assert row.has_pending is False

    # The other three, for the same reason or for the reason that a saved value nothing can honour
    # is a lie either way: the origins that may open a socket here, the directory the settings file
    # itself lives in, and the port the shell picks for this process.
    for patch in (
        {"server": {"allowed_origins": ["*"]}},
        {"paths": {"data_dir": "D:/somewhere-else"}},
        {"server": {"port": 9999}},
    ):
        with pytest.raises(SettingsError, match="not set from the panel"):
            service.update(patch)
    assert service.pending_restart() == {}, "none of them is staged for the next launch"


def test_a_hand_edited_overlay_cannot_smuggle_a_refused_setting(tmp_path: Path):
    """The overlay is user-editable text, so it is filtered, not trusted.

    Without this the config object would report a port the process is not listening on, and the
    settings panel would show it back to the user as their saved setting.

    ADR-051 made the reader's filter matter more than it used to, not less: the file is now where a
    staged value lives, so the line between "staged, and the next launch will use it" and "written,
    and nothing ever can" has to be drawn by whoever reads the file as well as by whoever writes it.
    The two halves of this test are that line: ``max_tokens`` is adopted, the refused pair is
    dropped, and neither is left sitting in the pending set pretending to be a restart away.
    """
    (tmp_path / "settings.json").write_text(
        json.dumps(
            {"llm": {"max_tokens": 3072}, "server": {"port": 9999, "bind_host": "0.0.0.0"}}
        ),
        encoding="utf-8",
    )

    service, runtime = service_at(tmp_path)
    service.load_overlay()

    assert service.config.llm.max_tokens == 3072, "the half that can take effect is applied"
    assert service.config.server.port == 0, "the half that cannot is dropped, not echoed"
    assert service.config.server.bind_host == "127.0.0.1"
    assert runtime._params.max_tokens == 3072
    assert service.pending_restart() == {}, "and a dropped entry is not a pending one"


def test_a_staged_setting_is_what_the_next_launch_runs_with(tmp_path: Path):
    """The whole point of staging, taken across a restart instead of asserted about one.

    A restart-required value the panel wrote down has to be the value the next process is *built*
    with — not adopted mid-session, and not shown as saved while nothing uses it. So the round trip
    is measured: stage it in one service, build a second one the way a launch does, and read the
    value back out of the configuration its consumers are handed.
    """
    service, _ = service_at(tmp_path)
    service.update({"voice": {"enabled": True}})
    assert service.config.voice.enabled is False, "this process never turned the microphone on"

    fresh, _runtime = service_at(tmp_path)  # same overlay path, a fresh process
    fresh.load_overlay()

    assert fresh.config.voice.enabled is True, "the next launch is built with the staged value"
    assert fresh.pending_restart() == {}, "and nothing is waiting any more — it applied"
    row = {item.path: item for item in fresh.describe()}["voice.enabled"]
    assert row.value is True and row.has_pending is False, "one value on the row again"
    assert row.source == "settings", "and the panel still says the person set it"


def test_putting_a_row_back_to_what_is_running_withdraws_the_restart_offer(tmp_path: Path):
    """Staging is reversible with no "discard" control, and the file has to agree.

    The offer to restart is honest only while something is actually waiting. The way to change
    one's mind is to set the row back to the value the process is running with — at which point a
    restart would change nothing, so there is nothing to offer and nothing left in the file.
    """
    service, _ = service_at(tmp_path)
    service.update({"voice": {"enabled": True}})
    assert service.pending_restart() == {"voice.enabled": True}

    report = service.update({"voice": {"enabled": False}})
    assert report.changed == {}, "the running process had nothing to change"
    assert report.staged == {}, "and the next launch has nothing waiting either"
    assert service.pending_restart() == {}
    assert json.loads((tmp_path / "settings.json").read_text(encoding="utf-8")) == {}, (
        "the undo reached the file, not only the memory"
    )

    # And staging a value the process already uses is not a change at all, so it never becomes a
    # pending entry in the first place: a restart offer that would change nothing is noise with a
    # button on it.
    again = service.update({"voice": {"enabled": False}})
    assert again.changed == {} and again.staged == {}
    assert service.pending_restart() == {}


def test_a_restart_is_refused_while_nothing_is_waiting(tmp_path: Path):
    """A restart for nothing is a restart loop waiting for someone to click it twice.

    The shell relaunches a process that asked to be relaunched, and it does not count that as a
    crash. So the only thing standing between a stray click — or a page's own script — and an
    endless cycle of restarts is this refusal, and it has to hold before the request is recorded,
    not after.
    """
    service, _ = service_at(tmp_path)

    with pytest.raises(SettingsError, match="nothing is waiting for a restart"):
        service.request_restart()

    assert service.restart_requested is False, "a refused request asks for nothing"


def test_a_restart_request_names_what_waits_and_hands_the_exiting_to_its_owner(tmp_path: Path):
    """The settings service asks for the restart; the process that owns the server performs it.

    The handler is the only way this object can cause a graceful shutdown, and it is handed in from
    outside on purpose: a settings service that could stop the server itself would be one that could
    end the app from a patch with no shell in the loop to bring it back.
    """
    service, _ = service_at(tmp_path)
    service.update({"voice": {"enabled": True}})

    stopped: list[bool] = []
    service.set_restart_handler(lambda: stopped.append(True))

    assert service.request_restart() == ("voice.enabled",), "the paths waiting are named back"
    assert stopped == [True], "the shutdown was asked for, not performed here"
    assert service.restart_requested is True
    assert service.pending_restart() == {"voice.enabled": True}, (
        "and it stays staged — this process never used it, which is what the next one is for"
    )


def test_one_stale_key_does_not_cost_the_user_every_other_setting(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    """A settings.json written by a newer build must degrade, not brick the panel.

    Two granularities are checked because a stale file goes stale both ways: ``wake_word`` is a
    whole section this build has never heard of, and ``voice.input_device`` is an unknown field
    *inside* a section it does have. Neither may cost the user the settings that are recognised,
    and both must be named in the log rather than dropped in silence.

    (``wake_word`` is still the unknown *section* even though ADR-048 added a ``wake_word`` field:
    that one lives under ``[voice]``, and a top-level section by that name is a shape this build
    never wrote. The two spellings are not the same setting.)

    (``dream`` used to be the unknown section here. It is a known one now, which is the whole
    point of the test: a section that was future-proofing in one build is a setting in the next,
    and the file in between still has to load.)
    """
    (tmp_path / "settings.json").write_text(
        json.dumps(
            {
                "llm": {"max_tokens": 2048},
                "wake_word": {"phrase": "hey maximus", "sensitivity": 0.4},
                "voice": {"input_device": "MicLine", "vad_threshold": 0.05},
            }
        ),
        encoding="utf-8",
    )

    service, _ = service_at(tmp_path)
    with caplog.at_level(logging.WARNING, logger="maximus.settings"):
        service.load_overlay()

    assert service.config.llm.max_tokens == 2048, "the known half of the file still lands"
    assert not hasattr(service.config, "wake_word"), "the unknown section was dropped, not added"
    assert service.config.voice.capture_device == "", "the unknown field was dropped, not renamed"
    assert service.config.voice.vad_threshold == 0.05, "the known field beside it applied"
    assert "wake_word.phrase" in caplog.text and "voice.input_device" in caplog.text


def test_a_change_survives_a_restart(tmp_path: Path):
    service, _ = service_at(tmp_path)
    service.update({"llm": {"max_tokens": 3072}})

    reloaded, runtime = service_at(tmp_path)  # same overlay path, fresh process
    reloaded.load_overlay()
    assert reloaded.config.llm.max_tokens == 3072
    assert runtime._params.max_tokens == 3072, "the runtime starts with the remembered value"
    assert json.loads((tmp_path / "settings.json").read_text(encoding="utf-8")) == {
        "llm": {"max_tokens": 3072}
    }, "the overlay holds only what the user changed"


def test_a_corrupt_overlay_is_reported_and_ignored(tmp_path: Path):
    """One bad edit must not brick a desktop app."""
    (tmp_path / "settings.json").write_text('{"llm": {"max_tokens": -5}}', encoding="utf-8")

    startup = load_config(tmp_path / "absent.toml", env={}).llm.max_tokens
    service, _ = service_at(tmp_path)
    service.load_overlay()
    assert service.config.llm.max_tokens == startup, "the overlay was skipped, not half-applied"


def test_one_stale_bad_value_does_not_cost_the_settings_saved_beside_it(tmp_path: Path):
    """(A5, 2026-11-12 audit) Skipping a refused file at load must not become erasing it at write.

    A ``settings.json`` written by an older build holds two settings this launch would honour and
    one it cannot parse a clock out of — a ``documents.schedule`` of ``25:99``. The load law (the
    test just above) is right: the whole file is skipped, not half-applied. What was wrong is what
    happened *after* it: the service's memory held nothing but the one row the person next changed,
    and ``_write_overlay`` replaced the file with that memory — every other saved setting gone, no
    copy kept, because a value the rejected read never loaded was a value the write had never
    heard of.

    So the write now merges over what the file holds, and removes only the lines this service
    itself put there. The bad value stays in the file, named by the same log line every launch,
    until the person fixes that row — and fixing it from the panel heals everything the file kept.
    """
    (tmp_path / "settings.json").write_text(
        json.dumps(
            {
                "llm": {"max_tokens": 3072},
                "voice": {"vad_threshold": 0.05},
                "documents": {"schedule": "25:99"},
            }
        ),
        encoding="utf-8",
    )

    service, _ = service_at(tmp_path)
    service.load_overlay()
    startup = load_config(tmp_path / "absent.toml", env={})
    assert service.config.llm.max_tokens == startup.llm.max_tokens, (
        "the whole-file skip stands exactly as it did — this test moves no load law"
    )

    service.update({"llm": {"temperature": 0.3}})
    assert json.loads((tmp_path / "settings.json").read_text(encoding="utf-8")) == {
        "documents": {"schedule": "25:99"},  # refused, and kept: it is the person's line, not ours
        "llm": {"max_tokens": 3072, "temperature": 0.3},
        "voice": {"vad_threshold": 0.05},
    }, "the panel change lands beside everything the file already held"

    # And the file heals: fix the poisoned row from the panel itself, and the next launch is
    # built with every setting the file kept. This is why the bad value stays rather than being
    # quietly stripped — the person fixes the row the panel already shows.
    service.update({"documents": {"schedule": "03:30"}})
    fresh, _runtime = service_at(tmp_path)
    fresh.load_overlay()
    assert fresh.config.llm.max_tokens == 3072 and fresh.config.voice.vad_threshold == 0.05, (
        "the settings that survived the stale file take effect once the stale row is fixed"
    )
    assert fresh.config.documents.schedule == "03:30"


def test_the_file_being_replaced_is_kept_next_to_it(tmp_path: Path):
    """(A5, 2026-11-12 audit) The write is the last moment the old bytes exist — keep them.

    The merge above holds what parses. What does not parse — a hand edit that broke the braces, a
    half-written file from a power cut — is exactly what the next write must not swallow: the load
    path only logs it, and the write path replaces it. So before ``os.replace`` the previous file
    is copied to ``settings.json.bak``, byte for byte, one copy deep: whatever the person edited
    by hand while the app was down is recoverable by opening that file, not by remembering it.
    """
    broken = '{"llm": {"max_tokens": '
    (tmp_path / "settings.json").write_text(broken, encoding="utf-8")

    service, _ = service_at(tmp_path)
    report = service.update({"llm": {"max_tokens": 3072}})

    assert report.persisted is True, "the unreadable file does not stop the change from saving"
    assert (tmp_path / "settings.json.bak").read_text(encoding="utf-8") == broken, (
        "the bytes that could not be read are the bytes the backup holds"
    )
    assert json.loads((tmp_path / "settings.json").read_text(encoding="utf-8")) == {
        "llm": {"max_tokens": 3072}
    }, "and the live file is a file this build can read again"


def test_the_pins_mapping_is_one_value_that_reaches_the_next_launch(tmp_path: Path):
    """(A6, 2026-11-12 audit) ``[mcp].pins`` was restart-patchable on paper and dead in the machine.

    It is a mapping whose keys are SERVER names, and the field table never said "this dict IS
    one value" — so ``_flatten`` cut it into ``mcp.pins.windows-mcp``, a path no field table
    knows. That is the ``mcp.classify`` disease spelled out in the ``DICT_VALUE_FIELDS``
    comment, met a second time beside the very row that comment's lesson fixed. Every door
    refused it its own way: a patch from anywhere raised "not a setting this build knows", and
    a hand-written ``settings.json`` had its pins dropped by the unrecognised-settings filter
    at launch — while ``mcp/discovery.py`` tells people to "pin it to an exact version in
    [mcp].pins". One entry in that stop table opens all three doors at once, and brings the
    whole-mapping law with it: replacing the mapping replaces it whole, so a withdrawn row
    stays withdrawn through the file and into the next launch.
    """
    service, _ = service_at(tmp_path)
    report = service.update({"mcp": {"pins": {"windows-mcp": "0.4.0"}}})
    assert report.staged == {"mcp.pins": {"windows-mcp": "0.4.0"}}, (
        "the mapping stages as ONE value — and stages, because pinning is restart-required"
    )
    assert report.changed == {}, "this process already launched its servers with what it had"

    # The whole-mapping law, fought against a LOADED overlay rather than an empty one: a real
    # launch reads the old pins first, and the next patch still replaces the map whole.
    loaded, _runtime = service_at(tmp_path)
    loaded.load_overlay()
    assert loaded.config.mcp.pins == {"windows-mcp": "0.4.0"}, (
        "the launch read the pins out of its own file — the filter used to call them unrecognised"
    )
    loaded.update({"mcp": {"pins": {"playwright": "@playwright/mcp@0.0.59"}}})
    assert loaded.pending_restart() == {"mcp.pins": {"playwright": "@playwright/mcp@0.0.59"}}, (
        "the withdrawn row is not pending beside the new one; the mapping IS the pending value"
    )
    assert json.loads((tmp_path / "settings.json").read_text(encoding="utf-8")) == {
        "mcp": {"pins": {"playwright": "@playwright/mcp@0.0.59"}}
    }, "the old line left the file with its mapping instead of merging back under it"

    fresh, _ = service_at(tmp_path)
    fresh.load_overlay()
    assert fresh.config.mcp.pins == {"playwright": "@playwright/mcp@0.0.59"}, (
        "and the launch after the withdrawal runs with exactly the rows that survived it"
    )


def test_the_source_of_a_value_is_reported(tmp_path: Path):
    service, _ = service_at(tmp_path, env={"MAXIMUS_LLM_MAX_TOKENS": "4096"})
    described = {item.path: item for item in service.describe()}

    assert described["llm.max_tokens"].source == "env", "the launcher set this, not the user"
    assert described["llm.temperature"].source == "default"

    service.update({"llm": {"temperature": 0.9}})
    assert {i.path: i for i in service.describe()}["llm.temperature"].source == "settings"


def service_from_file(tmp_path: Path) -> tuple[SettingsService, TurnRuntime]:
    """A service over a written ``config.toml``, where ``service_at`` has no file.

    The provenance layer — the second config load the service makes at construction — only has
    something to reload when a file was named. Both tests below are about that load.
    """
    config = load_config(tmp_path / "config.toml")
    runtime = TurnRuntime(FakeProvider(), EventBus(replay_size=64))
    return SettingsService(config, runtime, overlay_path=tmp_path / "settings.json"), runtime


def test_a_widened_bind_with_its_opt_in_does_not_crash_the_settings_service(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second config load nearly crash-looped a launch the first load had legally accepted.

    The provenance layer re-reads the file with ``env={}`` to mean "what the file says", and used
    to hand that same empty mapping to the *guards* as well — so the loopback guard stopped seeing
    the consent this process actually has, and a non-loopback ``bind_host`` with the documented
    ``MAXIMUS_ALLOW_NON_LOOPBACK=1`` (the pair ``test_config.py`` pins as legal) raised
    ``ConfigError`` out of a second load nothing was catching. ``serve()`` builds this service
    before the handshake, and a window that dies before reporting a port is restarted by the
    shell: a crash loop over a configuration that was fine.
    """
    monkeypatch.setenv("MAXIMUS_ALLOW_NON_LOOPBACK", "1")
    (tmp_path / "config.toml").write_text(
        '[server]\nbind_host = "192.168.1.20"\n', encoding="utf-8"
    )

    service, _ = service_from_file(tmp_path)

    assert service.config.server.bind_host == "192.168.1.20", "the launch the file describes"
    assert {item.path for item in service.describe()}, "and the panel can still be fed"


def test_a_file_that_only_validates_through_the_environment_loads_with_a_warning(
    tmp_path: Path, monkeypatch, caplog
) -> None:
    """The residual case of the same reload, which has no file-only answer — so it says so.

    ``allowed_origins = ["*"]`` in the file with a valid ``MAXIMUS_ALLOWED_ORIGINS`` in the
    launcher's environment is a process that starts fine: the live value is the launcher's, and
    the refused wildcard never reaches a socket. But the *file-only* layer genuinely fails
    validation — there is no reading of that file alone that is correct — and a crash loop is
    still the wrong sentence about a process that did start. The fallback is the launch's own
    load, with provenance approximate and one warning saying so out loud.
    """
    monkeypatch.setenv("MAXIMUS_ALLOWED_ORIGINS", "https://app.example")
    (tmp_path / "config.toml").write_text(
        '[server]\nallowed_origins = ["*"]\n', encoding="utf-8"
    )
    config = load_config(tmp_path / "config.toml")
    assert config.server.allowed_origins == ("https://app.example",), "the launcher's value wins"

    with caplog.at_level(logging.WARNING, logger="maximus.settings"):
        service, _ = service_from_file(tmp_path)

    assert service.config.server.allowed_origins == ("https://app.example",)
    assert "does not validate on its own" in caplog.text


def test_restart_required_settings_are_visible_not_hidden(tmp_path: Path):
    """A panel that cannot show them would have to pretend they do not exist.

    Visible and editable are two claims, and the row has to carry both separately: ``patchable`` is
    what makes a restart-required row a control, and its absence is what makes a refused row a
    caption. ``paths.data_dir`` is here for the difference — it is shown, it is not a box.
    """
    service, _ = service_at(tmp_path)
    described = {item.path: item for item in service.describe()}

    assert described["llm.max_tokens"].live is True
    assert described["llm.max_tokens"].patchable is True
    assert described["llm.max_tokens"].restart_reason is None, "a live row waits for nothing"

    assert described["voice.enabled"].live is False
    assert described["voice.enabled"].patchable is True, "editable, and waiting"
    assert described["voice.enabled"].restart_reason

    assert described["paths.data_dir"].live is False
    assert described["paths.data_dir"].value == service.config.paths.data_dir
    assert described["paths.data_dir"].patchable is False, "shown, and not a control"
    assert "directory it names" in (described["paths.data_dir"].restart_reason or "")

    # The whole table at once: exactly the refused paths are the ones with no control, and every
    # restart-required path has one. A row drifting into the wrong half of that is a row the person
    # either cannot change or can change into something nothing reads.
    assert {item.path for item in service.describe() if not item.patchable} == set(REFUSED_FIELDS)
    assert all(
        item.patchable for item in service.describe() if item.path in RESTART_FIELDS
    ), "every restart-required row is a control"


def test_the_panel_is_offered_one_visibility_switch_and_not_two(tmp_path: Path):
    """``[shell].headless`` is a door the settings layer still walks through, not a control.

    Measured on 2026-10-17: the panel was handed both spellings, a change report names only the
    current one, and the row for the old name therefore kept the value from before the change.
    Applying ``shell.headless = true`` really did make the browser headless — the log says
    ``browser: the server is now running headless`` at 09:12:48 — while the screen went on
    showing ``false`` in that row next to a ``session.headed`` row reading ``false``. Two rows
    for one switch cannot be kept in step by a report that names one of them, so only the
    current name is offered.
    """
    service, _ = service_at(tmp_path)
    described = {item.path: item for item in service.describe()}

    assert "session.headed" in described, "the current name is offered, and editable"
    assert described["session.headed"].live is True
    assert "shell.headless" not in described, "one switch, one row"


def test_moving_the_visibility_switch_changes_what_the_model_is_told(tmp_path: Path):
    """One switch, both consumers, one patch (ADR-089).

    Relaunching the browser is the half a person sees. The other half is the sentence in the next
    prompt that tells the model to reach for the tools that are now on screen — and a patch that
    opened a window while leaving the prompt alone is a switch that half works, which reads to the
    person as the model ignoring the window they just opened.
    """
    service, runtime = service_at(tmp_path)

    def told_to_look() -> bool:
        return any(
            "Never invent a visible step" in (m.content or "")
            for m in runtime._context("hi")
            if m.role == "system"
        )

    # Since ADR-198 the shipped default is visible, so the sentence is in the prompt this process
    # starts with; the off half is still the half a patch drives, exactly as the fixture law says.
    assert told_to_look() is True, "visible ships by default now, and the prompt says so"
    service.update({"session": {"headed": False}})
    assert told_to_look() is False, "the model is un-told, in the next prompt"
    service.update({"session": {"headed": True}})
    assert told_to_look() is True, "and told again, in the one after"


def test_a_patch_in_the_old_spelling_moves_the_one_switch_and_reports_the_new_name(tmp_path: Path):
    """The rename must not break a patch, and the report must name the row the panel holds.

    This is the half that was never tested, and the half that broke: the old spelling still has
    to work for a hand-written file and for a client that has not caught up, but what comes back
    has to be the live path, because that is the only row the panel can update.
    """
    service, _ = service_at(tmp_path)
    report = service.update({"shell": {"headless": True}})

    assert report.changed == {"session.headed": False}, "the panel updates the row it actually has"
    assert service.config.session.headed is False
    assert service.config.shell.headless is True, "the deprecated mirror stays consistent"

    described = {item.path: item for item in service.describe()}
    assert described["session.headed"].value is False
    assert described["session.headed"].source == "settings"
    # What lands on disk is the current name, so the next launch does not have to translate it.
    assert json.loads((tmp_path / "settings.json").read_text(encoding="utf-8")) == {
        "session": {"headed": False}
    }


def test_a_patch_naming_both_spellings_is_resolved_in_favour_of_the_current_one(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
):
    """Not resolved by whichever key the parser reached last, and not silently."""
    service, _ = service_at(tmp_path)
    with caplog.at_level(logging.WARNING, logger="maximus.settings"):
        report = service.update({"shell": {"headless": True}, "session": {"headed": True}})

    assert report.changed == {"session.headed": True}
    assert service.config.session.headed is True
    assert service.config.shell.headless is False
    assert "one switch spelled twice" in caplog.text


def test_an_overlay_written_before_the_rename_is_still_read(tmp_path: Path, caplog):
    """A ``settings.json`` that names the old spelling must not quietly drop the user's windows."""
    config = load_config(tmp_path / "absent.toml", env={})
    runtime = TurnRuntime(FakeProvider(), EventBus(replay_size=64))
    overlay = tmp_path / "settings.json"
    overlay.write_text(json.dumps({"shell": {"headless": False}}), encoding="utf-8")
    service = SettingsService(config, runtime, overlay_path=overlay)

    with caplog.at_level(logging.INFO, logger="maximus.settings"):
        service.load_overlay()

    assert service.config.session.headed is True
    assert service.config.shell.headless is False
    assert "was renamed to session.headed" in caplog.text


def test_an_unwritable_overlay_leaves_the_change_live_but_says_so(tmp_path: Path):
    blocker = tmp_path / "settings.json"
    blocker.mkdir()  # a directory where the overlay wants to be a file

    config = load_config(tmp_path / "absent.toml", env={})
    runtime = TurnRuntime(FakeProvider(), EventBus(replay_size=64))
    service = SettingsService(config, runtime, overlay_path=blocker)

    report = service.update({"llm": {"max_tokens": 1024}})
    assert runtime._params.max_tokens == 1024, "the change is real in this process"
    assert report.persisted is False, "and it is not claimed to be durable"


def test_an_empty_system_prompt_keeps_the_default():
    """The config file hands over "" when the user wrote no prompt; that is not "none"."""
    runtime = TurnRuntime(FakeProvider(), EventBus(replay_size=64), system_prompt="")
    prompt = runtime._context("hi")[0]
    assert prompt.role == "system"
    assert prompt.content == DEFAULT_SYSTEM_PROMPT


def test_the_prompt_row_shows_the_wording_in_use_and_offers_the_way_back(tmp_path: Path):
    """An empty prompt is a placeholder, so the row has to say what it stands for.

    The panel used to draw `value`, which for this path is ``""`` until a person types something: a
    blank box standing in for six sentences of standing instruction, which meant editing one word
    of the shipped prompt required writing the whole prompt from memory, and there was no way back
    to it short of clearing the field and hoping that meant the same thing.

    The two fields fix that without making the stored value a lie. ``value`` stays the placeholder —
    overwrite it with the built-in text and ``source`` starts claiming a person chose what the build
    ships, and a patch that changed nothing starts reporting a change — and ``restore`` is sent only
    while the row is *off* the built-in, so the control cannot be drawn as a no-op.
    """
    config = load_config(tmp_path / "absent.toml", env={})
    runtime = TurnRuntime(FakeProvider(), EventBus(replay_size=64))
    service = SettingsService(config, runtime, overlay_path=tmp_path / "settings.json")
    def rows() -> dict[str, SettingDescription]:
        return {item.path: item for item in service.describe()}

    row = rows()["system_prompt"]
    assert row.value == "", "the stored value stays the placeholder: empty means no override"
    assert row.source == "default", "and nothing claims a person chose the built-in wording"
    assert row.effective == DEFAULT_SYSTEM_PROMPT, "the box is handed what the model really gets"
    assert row.restore is None, "already on the built-in, so there is nothing here to restore"

    service.update({"system_prompt": "Answer in French."})
    row = rows()["system_prompt"]
    assert row.value == "Answer in French."
    assert row.effective == "Answer in French.", "an override is its own effective value"
    assert row.restore == "", "and the way back is the patch that clears the override"

    service.update({"system_prompt": row.restore})
    row = rows()["system_prompt"]
    assert row.value == "" and row.effective == DEFAULT_SYSTEM_PROMPT
    assert row.restore is None, "the control goes away once there is nothing left to undo"
    assert runtime._context("hi")[0].content == DEFAULT_SYSTEM_PROMPT, (
        "and the runtime is really back on the built-in wording, not only the row describing it"
    )


def test_no_credential_row_reports_an_effective_value_or_a_way_back(tmp_path: Path):
    """``effective`` is a named-path rule, and the named paths are not the secret ones.

    A field whose placeholder stands for a real value is one thing; a field whose value is withheld
    from the page on purpose is another. Filling the first rule in generally would be one refactor
    away from printing a key in the field built to hide it.
    """
    config = load_config(tmp_path / "absent.toml", env={})
    runtime = TurnRuntime(FakeProvider(), EventBus(replay_size=64))
    service = SettingsService(config, runtime, overlay_path=tmp_path / "settings.json")

    secrets = [item for item in service.describe() if item.secret]
    assert secrets, "the masking this asserts about has to exist"
    for item in secrets:
        assert item.effective is None and item.restore is None, item.path


# --------------------------------------------------------------------------- the clock (ADR-136)


def test_the_clock_rows_are_live_and_offer_the_way_back(tmp_path: Path):
    """Two rows on the wire, both live, both with a button that only exists while it would do
    something.

    ``effective`` is deliberately absent. For ``system_prompt`` an empty value is a placeholder for
    a real string the page has to be handed, and the row says so; here the box carries its own
    answer — an empty box means "the zone this machine already has" — and pre-filling it with the
    machine's resolved zone would make a patch that changes nothing look like a change, and would
    let the panel claim a person chose it.
    """
    config = load_config(tmp_path / "absent.toml", env={})
    runtime = TurnRuntime(FakeProvider(), EventBus(replay_size=64))
    clock = AppClock()
    service = SettingsService(
        config, runtime, overlay_path=tmp_path / "settings.json", clock=clock
    )

    def rows() -> dict[str, SettingDescription]:
        return {item.path: item for item in service.describe()}

    zone = rows()["clock.timezone"]
    assert zone.value == "" and zone.source == "default", "the shipped pair follows the machine"
    assert zone.effective is None, "the box carries its own answer, not a placeholder for one"
    assert zone.restart_reason is None, "live: both clocks re-arm, nobody restarts for a zone"
    assert zone.restore is None, "already on what this build ships with"
    shift = rows()["clock.daylight_saving"]
    assert shift.value is False and shift.restore is None

    report = service.update({"clock": {"timezone": "Asia/Tokyo", "daylight_saving": True}})
    assert report.changed == {"clock.timezone": "Asia/Tokyo", "clock.daylight_saving": True}
    assert clock.timezone == "Asia/Tokyo" and clock.daylight_saving

    after = rows()
    assert after["clock.timezone"].restore == "", "the way back is the shipped empty box"
    assert after["clock.daylight_saving"].restore is False, "the way back off the shift is off"

    # Back on the shipped pair — empty, no shift: the machine-following half still answers byte
    # for byte, and a row that sits on the default gets no control at all.
    service.update({"clock": {"timezone": "", "daylight_saving": False}})
    assert clock.follows_the_machine, "and the patch really put the process back on the machine"
    assert rows()["clock.timezone"].restore is None, "already on what this build ships with"
    shift = rows()["clock.daylight_saving"]
    assert shift.value is False and shift.restore is None


def test_a_zone_this_build_cannot_name_is_refused_naming_the_row(tmp_path: Path):
    """Refused at the patch, with the path named and nothing written.

    A typo that fell back to the machine's zone would leave the panel showing ``Europe/Parisii``
    while the 03:30 run fired at the machine's 03:30 — the setting-that-does-not-do-what-it-says
    failure, in the one place where being wrong is eight hours and nobody is watching.
    """
    config = load_config(tmp_path / "absent.toml", env={})
    runtime = TurnRuntime(FakeProvider(), EventBus(replay_size=64))
    clock = AppClock()
    service = SettingsService(
        config, runtime, overlay_path=tmp_path / "settings.json", clock=clock
    )

    # Construction adopts `[clock]` (`_apply_live` at the tail of `__init__`), and the shipped
    # pair is the empty one — the clock follows the machine — so "the clock never saw the bad
    # value" is asserted as the clock UNMOVED from where launch put it, which holds whichever
    # pair the build ships.
    held = (clock.timezone, clock.daylight_saving)
    with pytest.raises(SettingsError, match="invalid value") as refused:
        service.update({"clock": {"timezone": "Europe/Parisii"}})
    assert refused.value.fields == ("clock.timezone",)
    assert "Europe/Parisii" in refused.value.message, "the sentence names the value that was tried"
    assert (clock.timezone, clock.daylight_saving) == held, (
        "the clock never saw the bad value — nothing was applied"
    )
    assert service.config.clock.timezone == "", "the config still holds the shipped pair"
    assert not (tmp_path / "settings.json").exists(), "and nothing was written to remember it"

    # An offset needs no zone database, so it is accepted on any machine — including one that
    # somehow lost the dependency, which is the half of the setting that keeps working there. The
    # report names what was typed and the row shows what was resolved, which is how ``+09:00``,
    # ``UTC+9`` and ``utc+9:00`` all arrive at the panel as one spelling.
    report = service.update({"clock": {"timezone": "+09:00"}})
    assert report.changed == {"clock.timezone": "+09:00"}
    assert service.config.clock.timezone == "UTC+09:00"
    assert {item.path: item for item in service.describe()}["clock.timezone"].value == "UTC+09:00"


def test_a_time_zone_change_re_arms_the_dream_clock_without_a_restart(tmp_path: Path):
    """The wall reading the person set does not move; the instant the panel reports does.

    ``03:30`` is a wall time, and the hour the loop waits for was worked out from the wall of a
    moment ago. A patch that moved the zone and left ``_due`` alone would arm the clock for an hour
    the person had just stopped meaning, and the journal would keep answering "when will this run?"
    out of the old zone for as long as the loop slept.
    """
    clock = AppClock()
    service, scheduler, _memory, _journal = dream_service_at(tmp_path, clock=clock)
    # A schedule *different* from the shipped default, because `apply_config` re-arms only when the
    # schedule moved — writing 03:30 back over the 03:30 the launch already armed is not a change.
    service.update({"dream": {"schedule": "04:15"}})
    before = scheduler.surface().next_run_at
    assert before is not None, "a schedule set from the panel arms the clock"

    # The shipped pair (ADR-198) carries the daylight switch ON, and an ON shift is an hour this
    # instant assertion would have to name; the test is about the zone-to-instant mapping, so the
    # off half of the pair is written EXPLICITLY (ADR-197's fixture law).
    service.update({"clock": {"timezone": "Asia/Tokyo", "daylight_saving": False}})

    after = scheduler.surface().next_run_at
    assert after is not None
    wall = scheduler._next_run
    assert wall is not None and wall.time() == time(4, 15), "the wall reading is what it was"
    assert datetime.fromisoformat(after) == wall.replace(tzinfo=ZoneInfo("Asia/Tokyo")).astimezone(
        UTC
    ), "the instant is that wall reading read in the zone the person just chose"
    assert scheduler._now == clock.now and scheduler._to_utc == clock.instant


def test_a_time_zone_change_moves_the_instant_a_job_row_reports(tmp_path: Path):
    """The job store and the job clock are handed one clock, and a patch reaches both.

    The anchor is a wall-clock string a date control wrote, so it does not change; what changes is
    the moment the panel is told that string names. Asserted against the store's surface rather
    than the scheduler's private state because the surface is what the person reads.
    """
    clock = AppClock()
    service, scheduler, store = jobs_service_at(tmp_path, clock=clock)
    # "No zone set" is a WRITTEN state since ADR-198 — the adopted pair at launch is a zone with
    # the shift on — so the machine-following half of this claim is put in by hand (fixture law).
    service.update({"clock": {"timezone": "", "daylight_saving": False}})
    store.create_job(
        name="morning briefing",
        base_prompt="what changed since yesterday?",
        recurring_prompt="",
        start_at="2026-11-02T09:00",
        frequency="day",
    )
    asked = datetime(2026, 11, 2, 8, 0)
    before = store.surface(now=asked).jobs[0].next_run_at
    assert before == datetime(2026, 11, 2, 9, 0).astimezone(UTC).isoformat(
        timespec="seconds"
    ), "with no zone set, 09:00 is this machine's 09:00"

    service.update({"clock": {"timezone": "Asia/Tokyo", "daylight_saving": False}})

    after = store.surface(now=asked).jobs[0].next_run_at
    assert after == "2026-11-02T00:00:00+00:00", "09:00 in Tokyo is 00:00 UTC"
    assert after != before
    assert scheduler._to_utc == clock.instant, "and the clock that waits on it agrees with the row"


def test_every_field_the_config_models_have_is_classified():
    """An unclassified field is invisible: the panel lists the classified ones, and a patch
    refuses anything outside them.

    This is how a documented setting and a real one quietly drift apart. A field added to a
    model with no entry in ``LIVE_FIELDS`` or ``RESTART_FIELDS`` answers a patch with "not a
    setting this build knows" and never appears in ``session.hello``, so the honest options
    are to classify it or to record here why it is not patchable at all. ``REFUSED_FIELDS`` is the
    fourth option, and ADR-051 is what made a fourth necessary: once a restart-required setting
    became a staged one, "the panel cannot change this *now*" stopped meaning "the panel cannot
    change this". A handful of paths have to keep meaning that — the ones that decide who may reach
    this process, and the two a launch cannot honour from the file it reads — so they are classified
    apart, refused by name, and asserted disjoint from the other three below. ``ALIAS_FIELDS`` is
    the third option, and only for a name that still means something under another path — a
    renamed field left out of all three is a field whose old spelling is silently dropped. The
    second half of the assertion is the mirror image: a classified path no model has would be a
    setting the UI offers and the config cannot hold.
    """
    declared = {
        f"{section}.{name}"
        for section, model in (
            ("llm", LLMConfig),
            ("server", ServerConfig),
            ("voice", VoiceConfig),
            ("paths", PathsConfig),
            ("logging", LoggingConfig),
            # Tools and permissions are classified here too, and the split is a security
            # statement: the three numbers that bound how much a call may say or take are
            # live, and everything that decides whether a call may run is restart-required.
            ("mcp", McpConfig),
            ("permissions", PermissionsConfig),
            # Memory splits the same way: how much of the user's past may be *read* back into
            # a prompt is live, and whether the model may *write* is fixed before it is
            # offered any tools.
            ("memory", MemoryConfig),
            # The clock is the one section that is entirely live, and it is live because the two
            # schedulers below it are already watching for a change to it: both re-arm on a
            # `clock.*` patch. A restart-required zone would be a setting that moves the 03:30 run
            # only when the person happens to relaunch, which is the silent-hour-change this
            # section exists to avoid.
            ("clock", ClockConfig),
            # Dream splits the same way a third time. When it may run and how much it may spend
            # are live; whether it runs at all, and whether a memory may land unreviewed, are
            # fixed before the process arms a background job.
            ("dream", DreamConfig),
            # Jobs split the same way a fifth time, and the split is the same one for the same
            # reason: what a run may spend and whether it waits for the slot are live, and
            # whether the clock is armed at all is fixed before the process starts one. The
            # log file is restart-required because the handler holding the file open is the
            # thing being changed.
            ("jobs", JobsConfig),
            # Skills split the same way a sixth time, and the reason is the same shape again: the
            # four budgets are live because the injected block is built per turn, while whether
            # turns carry a skills block at all — and which files it is built from — are fixed at
            # launch. Repointing the directory mid-session would be a way to change what the
            # assistant follows without anyone restarting it.
            ("skills", SkillsConfig),
            # Shell splits the same way a fourth time, and this is the sharpest case for it:
            # whether the model is offered a command at all, which executable it would be, and
            # where it starts are all fixed before the tool exists, while the one switch the
            # status bar actually flips — whether the next command gets a window — is live.
            ("shell", ShellConfig),
            # ADR-035 merged "show me the shell" and "show me the browser" into one switch, so
            # the switch is classified once, here, and `[shell].headless` is classified as the
            # deprecated spelling of it. The browser's paths are restart-required for a reason
            # that is not a convention: the server is launched with them, and the only way to
            # change a launch is to relaunch.
            ("session", SessionConfig),
            ("browser", BrowserConfig),
            # Delegation splits the same way a seventh time, and the split is the one ADR-028
            # was written to hold: what a delegation may spend is live, and whether a worker
            # exists at all — which command line, which directory, whose inference — is fixed
            # before the process is allowed to spawn anything. Repointing the directory
            # mid-session would move a code-execution tool under someone's feet.
            ("delegation", DelegationConfig),
            # Retrieval (ADR-160) splits the same way again, and its two restart-required halves
            # answer different questions: whether the assistant may read your documents at all
            # is settled before the first request, and which model gave the stored vectors
            # their shape is a fact about data already on disk, not about this process. The
            # address, the credential and the two timeouts are live because nothing here holds
            # a connection open across a patch — the REST tier asks per request — and the
            # person editing an address is the person standing at a port-reservation collision
            # that should not cost a restart to fix.
            ("rag", RagConfig),
            # The night clock (ADR-165) splits like every block with a clock: whether the clock
            # is armed at all is restart-required (``dream.enabled``/``jobs.enabled``'s law, and
            # harder here — what it walks unattended is the file tree), and its hour, its idle
            # gate and its catch-up rule are live, because the waiting clock re-arms on a patch.
            ("documents", DocumentsConfig),
        )
        for name in model.model_fields
    }
    declared.add("system_prompt")

    classified = (
        LIVE_FIELDS | set(RESTART_FIELDS) | set(REFUSED_FIELDS) | set(ALIAS_FIELDS)
    )
    unclassified = declared - classified
    assert unclassified == {"paths.config_file"}, (
        "the path of a file on disk is not a preference; everything else is classified"
    )
    assert classified - declared == set()
    # The four sets are disjoint, and that is not a style point. A path in both RESTART_FIELDS and
    # REFUSED_FIELDS would be staged by one branch of ``update`` and refused by another, and which
    # one the person meets would depend on the order of two ``if`` statements. A path in both
    # LIVE_FIELDS and either other set would be applied to this process and written for the next
    # one, and the panel would show whichever of the two it happened to read last.
    assert not (set(RESTART_FIELDS) & set(REFUSED_FIELDS)), "a path is staged or refused, not both"
    assert not (LIVE_FIELDS & (set(RESTART_FIELDS) | set(REFUSED_FIELDS))), "live is exclusive"


def test_the_recall_hook_honours_the_limits_it_is_given_and_carries_open_questions(tmp_path):
    """The config is only real if the one hook the runtime receives reads it.

    The CLI and the server both build the provider through ``recall_for``, so a limit that one
    path ignored would be a setting the panel offers and the assistant disobeys. The contested
    marker rides along for the same reason: it is a store fact, and a hook that dropped it
    would drop it from every prompt on the machine.
    """
    conn = connect(tmp_path / "maximus.db")
    migrate(conn)
    store = MemoryStore(conn)
    for index in range(10):
        store.remember(value=f"Prefers note number {index} about the weather", origin="user")
    store.remember(value="Lives in Delft", origin="user", subject="user", predicate="lives_in")
    store.remember(
        value="Lives in Rotterdam", origin="user", subject="user", predicate="lives_in"
    )

    provider = recall_for(MemoryConfig(recall_limit=3, recall_max_chars=300), store)
    assert provider is not None
    limited = provider("note weather")
    assert len([line for line in limited.splitlines() if line.startswith("- [")]) <= 3
    assert "unresolved contradiction" in provider("where do I live")

    assert recall_for(MemoryConfig(enabled=False), store) is None
    assert recall_for(MemoryConfig(), None) is None
    conn.close()


# --------------------------------------------------------------- the inference engine


def engine_service_at(
    tmp_path: Path, *, env: dict[str, str] | None = None
) -> tuple[SettingsService, TurnRuntime, ProviderHandle, FakeProvider]:
    """A service wired the way ``serve()`` wires it: one handle, held by everything.

    The handle is the whole subject of these tests. A service built with a bare provider can
    still validate and log an engine patch while the runtime keeps asking the engine it started
    on, which is the disagreement ADR-019 exists to prevent; only a service handed the handle can
    be shown not to do that.
    """
    config = load_config(tmp_path / "absent.toml", env=env or {})
    started = FakeProvider()  # names itself "strata", as the stand-in for Strata does
    handle = ProviderHandle(started)
    runtime = TurnRuntime(handle, EventBus(replay_size=64))
    service = SettingsService(
        config,
        runtime,
        overlay_path=tmp_path / "settings.json",
        provider=handle,
    )
    return service, runtime, handle, started


def test_choosing_an_engine_moves_the_provider_the_runtime_asks(tmp_path: Path):
    """The engine is a live setting, and live means *this process*, not the next launch.

    The four consumers were each handed the handle at startup, so the patch has to move what the
    handle forwards to rather than replace the handle — and the runtime has to still be holding
    that same object afterwards. Asserting the identity is the point: a swap that built a new
    provider and handed it to nobody would satisfy every other assertion here.
    """
    service, runtime, handle, started = engine_service_at(tmp_path)
    assert runtime._provider is handle, "the runtime holds the handle, not a provider"

    report = service.update({"llm": {"engine": "ollama"}})

    assert report.changed == {"llm.engine": "ollama"}
    assert handle.engine_name == "ollama"
    assert isinstance(handle.current, OllamaProvider)
    assert handle.current.base_url == "http://127.0.0.1:11434", (
        "the endpoint came from the engine, because nobody typed one"
    )
    assert runtime._provider is handle, "and the runtime is still looking at the same object"
    # The client the swap left behind is retired, not closed: a turn streaming on it would have
    # its response cut out from under it. It is released by the runtime's housekeeping tick.
    assert started.closed is False
    asyncio.run(handle.close_retired())
    assert started.closed is True, "released once nothing is in flight on it"


def test_a_retired_client_is_not_released_while_a_stream_is_open_on_it(caplog):
    """The gate is the streams open on that client, not "is a turn running".

    The housekeeping tick that releases retired clients asks the turn runtime whether a turn is in
    flight, and a consolidation job is not a turn. So a tick landing during an unattended job used
    to close the client that job was still streaming on, and the job died mid-stage on a closed
    client. The handle counts every stream that passes through it — the runtime, the dream pipeline
    and the skills distiller all ask this object for one — and a retired client with a count on it
    goes back on the list for the next tick instead of being closed. Measured against the pre-fix
    ``close_retired`` with that gate removed: the client is closed on the first tick below, and the
    stream is left reading a closed client.
    """
    started = FakeProvider([ContentDelta(text="one"), ContentDelta(text="two")], delay_s=0.05)
    handle = ProviderHandle(started)

    async def read_across_a_tick() -> None:
        stream = handle.stream([Message(role="user", content="hi")], GenerationParams())
        # One event in, and the generator is suspended: this is a consumer mid-answer, not a
        # stream that has ended. The count is taken at the call, before anything is awaited.
        first = await stream.__anext__()
        assert isinstance(first, ContentDelta)
        # The engine changes under the reader. That is the only way a client ends up retired while
        # somebody is still reading through it, so the swap lands mid-stream here.
        handle.adopt(FakeProvider())

        with caplog.at_level(logging.INFO, logger="maximus.llm"):
            await handle.close_retired()

        assert started.closed is False, (
            "a client somebody is still reading is not a client this tick may close"
        )
        assert "still have a stream open" in caplog.text, (
            "the tick says why it left the client alone, so the next one is not a mystery"
        )
        assert handle._retired == [started], "kept for the next tick, not dropped from the list"

        rest = [event async for event in stream]
        assert rest, "the stream itself is untouched by the tick that passed it by"
        await handle.close_retired()
        assert started.closed is True, "once nothing is reading it, the next tick releases it"

    asyncio.run(read_across_a_tick())


class _CloseRefuses(FakeProvider):
    """A client whose ``close()`` raises — the shape a half-dead socket answers with.

    ``failures=n`` raises on the first ``n`` attempts and lets the next one through; no argument
    means it never lets go, which is the case the give-up sentence exists for.
    """

    def __init__(self, failures: int | None = None) -> None:
        super().__init__()
        self._failures = failures
        self.close_calls = 0

    async def close(self) -> None:
        self.close_calls += 1
        if self._failures is None or self.close_calls <= self._failures:
            raise OSError("the socket refuses to let go")
        await super().close()


def test_a_retired_client_whose_close_failed_is_tried_again(caplog):
    """A close that failed is not a client that was released (A-minor, 2026-11-12 audit).

    The old code logged the failure and let the provider fall off the list, so the socket was
    never retried and nothing on this side still knew about it — one warning between here and a
    connection held open until the process ends. A failed close now goes back on the list for the
    next tick, exactly like a client with a stream on it, and the give-up sentence is only reached
    after a bounded number of tries, named when it is.
    """
    first = FakeProvider()
    stubborn = _CloseRefuses(failures=1)
    handle = ProviderHandle(first)
    handle.adopt(FakeProvider())  # `first` retires cleanly, to prove the happy path still works
    handle._retired.append(stubborn)

    with caplog.at_level("WARNING", logger="maximus.llm"):
        asyncio.run(handle.close_retired())
    assert stubborn.close_calls == 1
    assert stubborn.closed is False
    assert handle._retired == [stubborn], "a failed close is kept for the next tick, not dropped"
    assert "refuses to let go" in caplog.text

    asyncio.run(handle.close_retired())
    assert stubborn.closed is True, "the retry is what closes it"
    assert handle._retired == []


def test_a_client_that_never_lets_go_is_given_up_on_in_words(caplog):
    """The retry is bounded, and the give-up is said rather than stopped being said.

    Retrying forever would mean a tick that logs the same failure every few minutes for the rest
    of the process's life. After ``MAX_CLOSE_TRIES`` the handle stops and the log says so, because
    "we stopped trying, the socket may stay open until the process ends" is a sentence a person
    reading the log needs; silence would read as success.
    """
    hopeless = _CloseRefuses()  # every close raises
    handle = ProviderHandle(FakeProvider())
    handle._retired.append(hopeless)

    with caplog.at_level("WARNING", logger="maximus.llm"):
        for _ in range(llm_registry.MAX_CLOSE_TRIES + 2):
            asyncio.run(handle.close_retired())

    assert hopeless.close_calls == llm_registry.MAX_CLOSE_TRIES, "the tries stop at the bound"
    assert handle._retired == [], "and the client is finally let go from the list"
    assert "gave up" in caplog.text


# ----------------------------------------------------- retrieval over the person's documents


def test_the_retrieval_section_ships_on_and_its_address_moves_live(tmp_path: Path) -> None:
    """The switched-on default of ADR-198, and the port that stayed canonical at the flip.

    ``enabled`` is on because this machine's section was named as the shipped one — and the true
    sentence beside it is the other half: this build ships no vector database and starts none,
    so a machine without one hears the tools and the panel's connection probe say the database
    is not there. The address rows are live because nothing holds a connection open to the
    database across a patch — the REST tier asks per request — and the person who needs to
    change a port is standing at a Windows reservation collision, fixing a five-digit number,
    and should not have to relaunch the assistant to do it (their words, 2026-11-08).
    """
    service, _ = service_at(tmp_path)
    assert service.config.rag.enabled is True, "on since ADR-198: the ask named this machine"
    assert service.config.rag.qdrant_port == 6333, "Qdrant's canonical REST port, not 6533"

    report = service.update({"rag": {"qdrant_port": 6533, "qdrant_host": "localhost"}})

    assert report.changed == {"rag.qdrant_port": 6533, "rag.qdrant_host": "localhost"}
    assert report.staged == {}, "an address change waits for nothing"
    assert service.config.rag.qdrant_port == 6533
    assert service.pending_restart() == {}, "fixing a reserved port must not cost a restart"


def test_switching_retrieval_off_is_staged_and_never_applied(tmp_path: Path) -> None:
    """The capability question of the section, stated and settled at launch like the others.

    By ADR-163 ``rag.enabled`` decides whether a ``documents`` tool row is offered to the model
    at all; ADR-198 moved the shipped side of the switch to ``true``, so the staged direction
    this pin walks is now OFF — and the stance is unchanged: a settings patch arriving over a
    socket may retune a feature, it may not hand one to this process or take one away from it.
    """
    service, _ = service_at(tmp_path)

    report = service.update({"rag": {"enabled": False}})

    assert report.changed == {}, "nothing landed in this process"
    assert report.staged == {"rag.enabled": False}
    assert service.config.rag.enabled is True, "the row still reports what this launch does"
    row = {item.path: item for item in service.describe()}["rag.enabled"]
    assert row.has_pending, "and the row carries the waiting value beside the in-force one"
    assert "before the first request" in (row.restart_reason or "")


def test_a_pasted_url_in_the_host_field_is_refused_by_name_and_changes_nothing(
    tmp_path: Path,
) -> None:
    """The shape the box keeps collecting is refused at the patch, not stored and ignored.

    ``check_rag`` parses without connecting (ADR-160), so this gate cannot be blocked by the
    database being down — which is the point: the person who mistyped the address is often
    also the person whose container is not up, and a gate that reached the network would
    refuse their fix as well as their typo.
    """
    service, _ = service_at(tmp_path)

    with pytest.raises(SettingsError, match="URL") as refused:
        service.update({"rag": {"qdrant_host": "http://127.0.0.1:6533"}})

    assert refused.value.fields == ("rag.qdrant_host",)
    assert service.config.rag.qdrant_host == "127.0.0.1", "nothing written"
    assert service.pending_restart() == {}, "and nothing staged"


def test_a_port_spelled_onto_the_address_is_answered_with_the_field_that_holds_it(
    tmp_path: Path,
) -> None:
    """The other half of the same trap, and the sentence points at the right box."""
    service, _ = service_at(tmp_path)

    with pytest.raises(SettingsError) as refused:
        service.update({"rag": {"qdrant_host": "127.0.0.1:6533"}})

    assert refused.value.fields == ("rag.qdrant_host",)
    assert "rag.qdrant_port" in refused.value.message


@pytest.mark.parametrize("bad_port", [0, 70_000])
def test_a_port_outside_the_wire_range_names_the_field_and_writes_nothing(
    tmp_path: Path, bad_port: int
) -> None:
    service, _ = service_at(tmp_path)

    with pytest.raises(SettingsError, match="invalid value") as refused:
        service.update({"rag": {"qdrant_port": bad_port}})

    assert refused.value.fields == ("rag.qdrant_port",)
    assert service.config.rag.qdrant_port == 6333


@pytest.mark.parametrize("bad_name", ["", "my docs", "coll/ename", "_leading"])
def test_a_collection_name_the_request_url_cannot_carry_is_refused_at_the_patch(
    tmp_path: Path, bad_name: str
) -> None:
    """The name travels inside a URL path segment, so guard it before the server sees it.

    Four shapes of a bad name: empty (a collection nobody named), a space and a slash (they
    reshape the request path), and a leading underscore (starts where Qdrant's own grammar
    does not). All die at the patch with ``rag.collection`` named; none reaches a socket.
    """
    service, _ = service_at(tmp_path)

    with pytest.raises(SettingsError, match="invalid value") as refused:
        service.update({"rag": {"collection": bad_name}})

    assert refused.value.fields == ("rag.collection",)
    assert service.config.rag.collection == "maximus_documents"


def test_a_retrieval_credential_is_masked_like_the_other_credentials(tmp_path: Path) -> None:
    """A fourth secret, on the same three rules and no new ones."""
    service, _ = service_at(tmp_path)

    report = service.update({"rag": {"api_key": "sekret"}})

    assert report.changed == {"rag.api_key": "sekret"}, "the in-process report holds the value"
    masked, now_set = mask_secrets(report.changed)
    assert masked == {"rag.api_key": ""}, "the frame does not"
    assert now_set == ("rag.api_key",), "and the page is still entitled to know one is stored"
    row = {item.path: item for item in service.describe()}["rag.api_key"]
    assert row.secret is True and row.has_value is True
    assert row.value != "sekret", "and describe() never carries it either"


def test_the_embed_model_row_is_a_picker_before_there_is_a_choice(tmp_path: Path) -> None:
    """One member in the Literal, and it is the row that waits — not because of a convention.

    Vectors only line up inside the model that wrote them, so ``embed_model`` is
    restart-required in ``RESTART_FIELDS``; asserting the row is not live is asserting the
    table and the reason sentence agree without re-patching a value that has no other member
    to patch *to*.
    """
    service, _ = service_at(tmp_path)

    assert options_for("rag.embed_model") == ("nomic-embed-text-v1.5",)
    row = {item.path: item for item in service.describe()}["rag.embed_model"]
    assert not row.live, "changing the embedder never re-shapes the vectors already stored"
    assert "written by the model" in (row.restart_reason or "")


def test_the_retrieval_rows_travel_as_one_alphabetical_run() -> None:
    """Eight new paths land where alphabetical order puts them — the ``voice.`` splice aside.

    The order test this mirrors exists because row order is on the wire. ``rag.`` sorts between
    ``paths.`` and ``server.``; pinning the run is pinning that nothing special-cased it, and
    that no other section's pixels moved because a new section appeared. ``describe()`` emits
    exactly this tuple in exactly this order — asserted over the whole wire by its own test —
    so this row can read the module-level order and need no service.
    """
    order = list(described_paths())

    rag_rows = sorted(p for p in order if p.startswith("rag."))
    assert len(rag_rows) == 8
    first = order.index(rag_rows[0])
    assert order[first : first + len(rag_rows)] == rag_rows, "one contiguous, alphabetical run"
    assert order[first - 1].startswith(("paths.", "permissions."))
    assert order[first + len(rag_rows)].startswith("server.")
    # The ``voice.`` splice itself is pinned by its own tests; the property this row can break
    # is that ``rag.`` still sorts as one run that lands in its alphabetical slot, so the
    # sections either side of it are the neighbours the sentence claims.


def test_a_shutting_down_process_closes_a_retired_client_that_is_still_being_read():
    """``force`` is the other half of that gate, and the gate has to stop there.

    A client left open at exit is a socket left open, and the streams reading it are being
    cancelled with the process anyway. Without this half the rule above would turn "release it next
    tick" into "release it never", and a backend that is stopped while a job is streaming would
    leak the client instead of closing it. ``stop()`` reaches this through ``close()``.
    """
    started = FakeProvider([ContentDelta(text="one")], delay_s=0.05)
    handle = ProviderHandle(started)

    async def stop_mid_stream() -> None:
        stream = handle.stream([Message(role="user", content="hi")], GenerationParams())
        assert isinstance(await stream.__anext__(), ContentDelta)
        handle.adopt(FakeProvider())  # retired mid-stream, which is the case the gate exists for

        await handle.close_retired(force=True)

        assert started.closed is True, (
            "shutdown does not wait for a stream it is cancelling along with the process"
        )
        assert handle._retired == [], (
            "and it is off the list, not queued for a tick that is never going to come"
        )
        await stream.aclose()

    asyncio.run(stop_mid_stream())



def test_an_engine_with_no_address_is_refused_by_name_and_changes_nothing(tmp_path: Path):
    """``custom`` is a protocol with no default, so naming it alone is not a configuration.

    Pydantic accepts the word; what it cannot accept is the silence after it. The patch is
    refused *before* the config is committed, so the panel cannot be left showing an engine this
    process is not talking to — which is the failure this module's whole rule is about.
    """
    service, _runtime, handle, started = engine_service_at(tmp_path)

    with pytest.raises(SettingsError) as exc:
        service.update({"llm": {"engine": "custom"}})

    assert "llm.engine" in exc.value.fields
    assert "no default endpoint" in exc.value.message
    assert handle.current is started, "nothing moved"
    rows = {row.path: row for row in service.describe()}
    assert rows["llm.engine"].value == "strata", "and the page is told the same"
    assert not (tmp_path / "settings.json").exists(), "and nothing was written to remember it"

    # Typing the address is the whole of what was missing.
    report = service.update({"llm": {"engine": "custom", "base_url": "http://127.0.0.1:9/v1"}})
    assert report.changed == {"llm.engine": "custom", "llm.base_url": "http://127.0.0.1:9/v1"}
    assert handle.engine_name == "custom"
    assert handle.current.base_url == "http://127.0.0.1:9/v1"


def test_a_broken_engine_in_a_hand_edited_overlay_keeps_the_engine_that_works(
    tmp_path: Path, caplog
):
    """A ``settings.json`` nobody validated must not cost the process its inference entirely.

    ``update`` refuses an unbuildable engine, so this path only arrives through a file edited by
    hand. The answer is the engine that was working, named out loud, rather than a backend that
    starts and then fails every prompt.
    """
    config = load_config(tmp_path / "absent.toml", env={})
    (tmp_path / "settings.json").write_text(
        json.dumps({"llm": {"engine": "custom"}}), encoding="utf-8"
    )
    started = FakeProvider()  # names itself "strata", so the log line can name what it stays on
    handle = ProviderHandle(started)
    service = SettingsService(
        config,
        TurnRuntime(handle, EventBus(replay_size=64)),
        overlay_path=tmp_path / "settings.json",
        provider=handle,
    )
    with caplog.at_level(logging.ERROR, logger="maximus.settings"):
        service.load_overlay()

    assert handle.current is started, "still on the engine that could be built"
    assert "cannot switch to the custom engine" in caplog.text
    assert "staying on strata" in caplog.text, (
        "the line names the engine that is *still* answering, which is the half that lets a "
        "person read the log without guessing"
    )


def test_a_credential_never_travels_to_the_page_but_says_whether_it_is_set(tmp_path: Path):
    """The row carries two facts instead of the value: that it is a secret, and whether one is set.

    The page is a document in a webview, and a key typed into a field there is a key a script
    there can read. Enough to render the control, not enough to take the key anywhere.
    """
    service, _, handle, _ = engine_service_at(tmp_path)
    rows = {row.path: row for row in service.describe()}

    key = rows["llm.api_key"]
    assert key.secret is True
    assert key.value == "", "not one character of it, not even masked"
    assert key.has_value is False, "nothing set yet, which the panel shows as 'not set'"
    assert rows["voice.tts_api_key"].secret is True
    assert rows["voice.asr_api_key"].secret is True

    service.update({"llm": {"api_key": "sk-never-shown"}})
    after = {row.path: row for row in service.describe()}
    assert after["llm.api_key"].value == ""
    assert after["llm.api_key"].has_value is True, (
        "a key is set — which is the whole of what the page is allowed to know"
    )
    # ``default=str`` because some rows hold a path; the point is that the *whole* description,
    # every field of every row, is free of the key.
    assert "sk-never-shown" not in json.dumps(
        [row.model_dump() for row in service.describe()], default=str
    ), "and it is not in any other field of the description either"

    # The value still round-trips through the file, because that is where it is remembered — and
    # it reaches the provider that needs it, which is the only reason to store it at all. Strata
    # takes no key, so the engine has to move before the claim is checkable.
    assert json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))["llm"]["api_key"]
    service.update({"llm": {"engine": "anthropic"}})
    assert isinstance(handle.current, AnthropicProvider), (
        "and the provider now behind the handle is the one that puts the key in `x-api-key` — "
        "which is asserted against a scripted server in tests/test_llm_anthropic.py, not here"
    )


def test_the_change_log_names_a_credential_by_its_length_only(tmp_path: Path, caplog):
    """The log explains that the key changed without carrying the key into a bug report."""
    service, _, _, _ = engine_service_at(tmp_path)
    secret = "sk-never-in-the-log"
    with caplog.at_level(logging.INFO, logger="maximus.settings"):
        service.update({"llm": {"engine": "ollama", "api_key": secret}})

    assert secret not in caplog.text
    assert f"llm.api_key set ({len(secret)} characters)" in caplog.text
    assert "llm.engine='ollama'" in caplog.text

    # Clearing it is a change too, and the line says which one it was — "unchanged" would read as
    # though nothing happened, which is a different sentence from "no key now".
    with caplog.at_level(logging.INFO, logger="maximus.settings"):
        service.update({"llm": {"api_key": ""}})
    last = caplog.text.splitlines()[-1]
    assert "llm.api_key empty" in last, "the change is recorded, without the value being needed"
    assert secret not in last


def test_the_credential_sentence_survives_the_log_scrubber(tmp_path: Path, caplog):
    """The sentence above has to be the one that reaches the *file*.

    ``diagnostics/logging_setup.py`` runs a last-resort scrubber over every rendered line, and
    its pattern for "this looks like a credential" is ``api_key=…``. The first version of the
    sentence was written as ``llm.api_key=<set, 24 characters>``, and the scrubber ate the
    marker: the engine probe's first run read ``llm.[redacted] 24 characters>`` out of the real
    log. The check that would have caught it is this one — the settings test above only ever saw
    the record before the handler's filter ran, which is the difference between a sentence that
    is written and a sentence that is filed.
    """
    service, _, _, _ = engine_service_at(tmp_path)
    secret = "sk-never-in-the-log"
    with caplog.at_level(logging.INFO, logger="maximus.settings"):
        service.update({"llm": {"engine": "ollama", "api_key": secret}})
    written = [r.getMessage() for r in caplog.records if "settings changed" in r.getMessage()]
    assert written, "the change has to be logged at all before anything can mangle it"

    record = logging.LogRecord(
        "maximus.settings", logging.INFO, __file__, 1, written[-1], None, None
    )
    RedactionFilter().filter(record)
    filed = record.getMessage()

    assert f"llm.api_key set ({len(secret)} characters)" in filed, "the length is still there"
    assert "llm.engine='ollama'" in filed, "and so is the engine it changed to"
    assert secret not in filed, "and the scrubber has still never had a reason to fire on this line"


def test_a_poisoned_credential_is_refused_by_name_and_the_file_never_sees_it(tmp_path: Path):
    """The persist-before-apply scar, pinned at the scar (ADR-203).

    Reproduced end to end off this machine's history: a key pasted with a no-break space inside
    it passed ``check_engine`` (which never inspects the key), COMMITTED into the running config,
    was WRITTEN to settings.json, and only then the provider rebuild raised ``UnicodeEncodeError``
    from inside httpx — not an ``EngineConfigError``, so it escaped the guard beside it and reached
    the panel as "the settings service failed unexpectedly". After that the session was dead (every
    later patch validated against the poisoned in-memory config) and every later launch was dead
    too, at boot's provider build. The schema now refuses the value on the field, so none of that
    chain is reached: a refused patch commits nothing, writes nothing, applies nothing.
    """
    service, _ = service_at(tmp_path)
    body = "sk-poison"
    with pytest.raises(SettingsError) as refused:
        service.update({"llm": {"api_key": f"{body}\xa0{body}"}})
    assert refused.value.fields == ("llm.api_key",), "the panel is told which box to clear"
    sentence = str(refused.value)
    assert "printable ASCII" in sentence, "the panel is told what a credential may be"
    assert body not in sentence, "the sentence explains the paste without quoting the credential"
    assert not (tmp_path / "settings.json").exists(), "and the refused value never reaches the file"


def test_a_key_poisoned_on_disk_skips_the_overlay_and_says_so_without_the_key(
    tmp_path: Path, caplog
):
    """The other machine's recovery, pinned at the door (ADR-203).

    With the refusal on the field, a ``settings.json`` an older build already poisoned stops
    killing the launch: boot validates the file, the load law skips the whole overlay and leaves
    the file where it is (the A5 law above), and the sidecar comes up on the startup
    configuration — where the person can fix the box from the panel.

    The second half is the scar this fix would have created: the "ignoring" line renders the
    exception, and pydantic's default rendering of a validation error QUOTES THE INPUT — for a
    credential field that writes the key into the log, which is the one law every other seam of
    these tests protects. The line has to name the field and the rule, never the value.
    """
    body = "sk-disk-poison"
    (tmp_path / "settings.json").write_text(
        json.dumps({"llm": {"api_key": f"{body}\xa0{body}", "temperature": 0.9}}),
        encoding="utf-8",
    )

    startup = load_config(tmp_path / "absent.toml", env={})
    service, _ = service_at(tmp_path)
    with caplog.at_level(logging.ERROR, logger="maximus.settings"):
        service.load_overlay()

    assert service.config.llm.api_key == "", "the poisoned value is not adopted"
    assert (
        service.config.llm.temperature == startup.llm.temperature
    ), "the overlay was skipped whole, not half-applied"
    assert "llm.api_key" in caplog.text, "the line names the box to clear"
    assert body not in caplog.text, "and the credential never travels in the log line"


def test_the_recognition_rows_travel_together(tmp_path: Path):
    """The row that reads `whisper-1` and the picker for the weights on this machine are neighbours.

    The ask was a person who could not find the Whisper model (ADR-144). Alphabetical order
    inside ``voice.`` separated the two by 28 rows and 1 594 px of a real drawer, because
    ``asr_model`` sorts near the top of a thirty-three-row section and ``whisper_model`` near
    the bottom. The expectation below is spelled out rather than compared against
    ``VOICE_ORDER``, because a test that reads the module constant it is checking would only
    prove the module agrees with itself.
    """
    service, _ = service_at(tmp_path)
    paths = [row.path for row in service.describe()]

    assert paths[paths.index("voice.asr_engine") : paths.index("voice.asr_timeout_s") + 1] == [
        "voice.asr_engine",
        "voice.asr_base_url",
        "voice.asr_api_key",
        "voice.asr_model",
        "voice.whisper_model",
        "voice.whisper_language",
        "voice.whisper_threads",
        "voice.asr_timeout_s",
    ]
    # The defect, as a number: the picker sits one row below the row whose box reads `whisper-1`.
    assert paths.index("voice.whisper_model") == paths.index("voice.asr_model") + 1


def test_the_voice_order_names_every_voice_setting_exactly_once():
    """``VOICE_ORDER`` covers the voice fields, and covers nothing that is not one.

    The source is the classification the config models produce, not the order list: a field added to
    ``VoiceConfig`` and left out of the hand-written order breaks here, naming the path, instead of
    arriving at the panel in a slot nobody chose. ``described_paths()`` also appends whatever it did
    not place, so the worst a stale list can do is misplace a row — a row can never disappear.
    """
    described = LIVE_FIELDS | set(RESTART_FIELDS) | set(REFUSED_FIELDS)
    voice: set[str] = {p for p in described if p.startswith("voice.")}
    assert set(VOICE_ORDER) == voice, (
        f"unplaced: {sorted(voice - set(VOICE_ORDER))}; "
        f"placed but not a voice setting: {sorted(set(VOICE_ORDER) - voice)}"
    )
    assert len(VOICE_ORDER) == len(set(VOICE_ORDER)), "a path listed twice would be drawn twice"

    placed = [p for p in described_paths() if p.startswith("voice.")]
    assert len(placed) == len(voice), "describe() emits every voice row once, and only voice rows"


def test_ordering_the_voice_rows_moves_no_other_section():
    """Everything except ``voice.`` is still alphabetical, and ``voice.`` is still one run.

    The row order is on the wire, so a change that shifted another section would move rows a
    person did not ask about. Sorting the non-voice paths is asserted as *sorted*, not against
    a list copied from the module, and the run is asserted by position rather than by name.
    """
    paths = list(described_paths())
    non_voice = [p for p in paths if not p.startswith("voice.")]
    assert non_voice == sorted(non_voice), "every other section keeps the order it always had"

    positions = [i for i, p in enumerate(paths) if p.startswith("voice.")]
    assert positions == list(range(positions[0], positions[-1] + 1)), (
        "the voice rows are one contiguous block, which is what lets them be re-ordered without "
        "moving anything else a pixel"
    )


def test_the_wire_sends_the_order_the_backend_decided(tmp_path: Path):
    """``describe()`` emits exactly ``described_paths()``, in that order.

    This is the half the compatibility risk named: the page renders the wire order and sorts nothing
    itself, so the order has to be decided in one place and pinned in both directions.
    """
    service, _ = service_at(tmp_path)
    assert [row.path for row in service.describe()] == list(described_paths())


def test_the_panel_is_handed_the_engine_names_from_the_schema_not_from_a_list_here(tmp_path: Path):
    """A picker's options are read off the field it edits, so the two cannot drift apart.

    The order is the declaration's order, which is why ``config.py`` puts the measured default
    first: the panel offers Strata before anything else without a page having to know that.
    """
    service, _, _, _ = engine_service_at(tmp_path)
    rows = {row.path: row for row in service.describe()}

    assert rows["llm.engine"].options == ("strata", "anthropic", "openai", "ollama", "custom")
    assert rows["voice.tts_engine"].options == ("piper", "system", "openai", "none")
    assert rows["voice.asr_engine"].options == ("auto", "system", "whisper", "openai", "none")
    # An address is not a choice from a list, and the schema says so: the page draws a text box.
    assert rows["llm.base_url"].options == ()
    assert rows["llm.api_key"].options == ()


def _whisper_weights(data_dir: Path, *sizes: str) -> Path:
    """Lay out the cache layout for the named sizes, the way the fetch script leaves them.

    Handed to the service as ``MAXIMUS_DATA_DIR`` so the availability these tests assert on belongs
    to a machine this test built — not to whichever machine is running pytest, and never to the real
    user data directory, which a probe must not walk while pretending to be a product.
    """
    root = models_dir(data_dir)
    for size in sizes:
        snapshot = root / f"{CACHE_PREFIX}{size}" / "snapshots" / "deadbeef"
        snapshot.mkdir(parents=True)
        (snapshot / "model.bin").write_bytes(b"\x00" * 16)
    return root


def test_the_size_row_carries_every_size_and_what_this_machine_has(tmp_path: Path):
    """The options come from the schema; the notes come from a directory walk.

    Both halves ride on one row so the page can offer all five sizes without pretending this machine
    has all five, and cannot describe a size from a guess. A picker of bare names would offer a
    1.5 GB download exactly like it offered a setting.
    """
    data = tmp_path / "data"
    _whisper_weights(data, "tiny", "base")
    service, _, _, _ = engine_service_at(tmp_path, env={"MAXIMUS_DATA_DIR": str(data)})
    row = {r.path: r for r in service.describe()}["voice.whisper_model"]

    assert row.options == ("tiny", "base", "small", "medium", "large-v3")
    assert set(row.option_notes) == set(row.options), "every option is marked, none invented"
    assert row.option_notes["base"] == "on this machine"
    assert row.option_notes["small"] == "not downloaded (~484 MB)"
    assert row.option_notes["medium"] == "not downloaded (~1.5 GB)"
    # The size in use is a size that is here, so there is nothing to warn about yet.
    assert row.value == "base" and row.warning is None


def test_a_size_nobody_fetched_is_warned_about_before_the_launch_that_would_use_it(
    tmp_path: Path,
):
    """The complaint arrives while the person is still deciding, not after the mic goes quiet.

    The product never fetches weights by itself (``load_model`` passes ``local_files_only=True``),
    so a staged size that has no weights is a next launch with no speech input. The sentence has to
    name what is missing and the command that fixes it, and it has to be the sentence the startup
    probe will log — one ``size_status`` call, not two wordings.
    """
    data = tmp_path / "data"
    _whisper_weights(data, "base")
    service, _, _, _ = engine_service_at(tmp_path, env={"MAXIMUS_DATA_DIR": str(data)})

    # This test's claim is the AUTO half of the sentence — the fallback recogniser clause. Since
    # ADR-198 the shipped default pins whisper outright, so auto is a written state here, never
    # an implicit one (ADR-197's fixture law); the pinned-whisper half has its own test beside.
    service.update({"voice": {"asr_engine": "auto"}})

    report = service.update({"voice": {"whisper_model": "medium"}})
    assert report.staged == {"voice.whisper_model": "medium"}
    assert report.changed == {}, "a restart-required path is staged, not applied"

    row = {r.path: r for r in service.describe()}["voice.whisper_model"]
    assert row.value == "base" and row.pending == "medium" and row.has_pending
    warning = row.warning
    assert warning is not None
    assert "the next launch would use Whisper medium" in warning
    assert f"no weights for 'medium' under {models_dir(data)}" in warning
    assert "scripts/fetch-asr-model.py medium (~1.5 GB)" in warning
    assert (
        "speech input keeps using the recogniser Windows has installed" in warning
    ), "`auto` still hears you in the meantime, and the row says so"


def test_a_pinned_whisper_engine_says_the_microphone_will_answer_nothing(tmp_path: Path):
    """The other half of the sentence, and the one that decides whether this is urgent.

    With ``asr_engine = "whisper"`` there is no fallback recogniser, so the same missing weights
    mean a microphone that answers nothing rather than one that is merely not the best available.
    """
    data = tmp_path / "data"
    _whisper_weights(data, "base")
    service, _, _, _ = engine_service_at(tmp_path, env={"MAXIMUS_DATA_DIR": str(data)})
    service.update({"voice": {"asr_engine": "whisper"}})

    report = service.update({"voice": {"whisper_model": "large-v3"}})
    row = {r.path: r for r in service.describe()}["voice.whisper_model"]
    assert report.staged == {"voice.whisper_model": "large-v3"}
    warning = row.warning or ""
    assert "the next launch would use Whisper large-v3" in warning
    assert "will not answer at all" in warning and "pinned to whisper" in warning
    assert "~3.1 GB" in warning, "the size being decided about is in the sentence"


def test_the_size_warning_stays_quiet_when_whisper_is_not_the_engine(tmp_path: Path):
    """A complaint about weights nobody will load is noise that buries the lines that matter."""
    data = tmp_path / "data"
    _whisper_weights(data, "base")
    service, _, _, _ = engine_service_at(tmp_path, env={"MAXIMUS_DATA_DIR": str(data)})
    service.update({"voice": {"asr_engine": "system", "whisper_model": "medium"}})

    row = {r.path: r for r in service.describe()}["voice.whisper_model"]
    assert row.pending == "medium" and row.has_pending
    assert row.warning is None
    # The notes still answer: the picker is not claiming the size is usable, it is saying what a
    # person would get if they switched the engine too.
    assert row.option_notes["medium"] == "not downloaded (~1.5 GB)"


def test_every_voice_and_engine_field_the_config_models_have_is_live(tmp_path: Path):
    """Switching an engine is a preference, not a relaunch.

    ADR-019's original table put ``llm.base_url`` and the ASR engine in the restart column because
    the provider connection was built at startup. That premise is what the provider handle removes:
    with the handle, "live" means the next turn asks the new engine, which is the bound the ADR
    already states for every other live field. A field left in the restart column would be refused
    by name in a patch, and the panel would show an output the person cannot change.
    """
    for path in (
        "llm.engine",
        "llm.base_url",
        "llm.api_key",
        "llm.timeout_s",
        "llm.connect_timeout_s",
        "llm.max_retries",
        "voice.tts_engine",
        "voice.tts_base_url",
        "voice.tts_api_key",
        "voice.tts_model",
        "voice.asr_engine",
        "voice.asr_base_url",
        "voice.asr_api_key",
        "voice.asr_model",
    ):
        assert path in LIVE_FIELDS, path
        assert path not in RESTART_FIELDS, path


def test_every_described_setting_arrives_with_its_own_explanation(tmp_path: Path):
    """A row the person can change is a row they can be told something about.

    The panel renders an info bubble on every control, and the sentence in it comes from
    ``settings_help.HELP`` through this row. That makes the table's completeness a property of the
    protocol rather than of one page: a setting added to a config model and described, but missing
    from the table, reaches the window as a control with an empty bubble — which reads as "there is
    nothing to know about this", on a setting whose whole point is that there is.

    The other direction is checked too. A table entry naming a path that is no longer described is
    prose nobody reads, and it is the shape a rename leaves behind.
    """
    service, _ = service_at(tmp_path)
    rows = {row.path: row for row in service.describe()}

    silent = sorted(path for path, row in rows.items() if not (row.help or "").strip())
    assert not silent, f"described settings with no help text: {silent}"
    assert set(HELP) == set(rows), (
        f"help for paths nothing describes: {sorted(set(HELP) - set(rows))}; "
        f"described paths with no help: {sorted(set(rows) - set(HELP))}"
    )

    for path, row in rows.items():
        text = row.help or ""
        assert text[0].isupper() and text.endswith("."), f"{path}: one plain sentence"
        assert "\n" not in text, f"{path}: a bubble is one paragraph"
        assert len(text) <= 400, f"{path}: {len(text)} characters is an essay, not a bubble"
        # Three fields answer three questions. Help that repeats one of them is two sentences
        # about the same fact, free to disagree with each other in the next edit.
        assert text != row.restart_reason and text != row.warning, path
