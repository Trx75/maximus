"""Configuration: the defaults, the file, the environment — and which of the three wins.

A default that stops working is invisible until a user hits it. That is exactly how the
token budget failed on this machine: the model on it thinks for longer than 2048 tokens and
answered nothing at all. These tests are what keep a default honest.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from maximus.config import (
    AppConfig,
    ConfigError,
    ServerConfig,
    adopt_legacy_data_dir,
    default_data_dir,
    legacy_data_dir,
    load_config,
)


def test_the_defaults_stay_on_loopback_and_discover_the_model(tmp_path: Path):
    config = load_config(tmp_path / "absent.toml", env={})
    assert config.server.bind_host == "127.0.0.1"
    assert config.server.port == 0, "0 means an ephemeral port chosen at startup"
    assert config.llm.engine == "strata", "the engine this product shipped with stays the default"
    assert config.llm.base_url == "", (
        "nobody typed an address, so nothing is stored as though they had — the endpoint belongs "
        "to the engine, not to one line in this file"
    )
    assert config.llm.resolved_base_url == "http://127.0.0.1:8080", (
        "and the engine the default names is answered on loopback, which is the guarantee this "
        "test was always about"
    )
    assert config.llm.model == "", "empty means discover it from /v1/models, never assume it"
    assert config.paths.config_file is None, "no file, no claim that one was read"


def test_each_engine_names_its_own_endpoint_and_only_custom_refuses(tmp_path: Path):
    """The table an engine picker is built from, pinned per engine.

    One default address for five engines is how a key ends up posted at a Strata URL, so the
    mapping is asserted one engine at a time rather than sampled. ``custom`` is the case that has
    to be empty: an engine whose entire point is an address the person typed must refuse when they
    have not typed one, and a default here would send their prompt to a port they never chose.
    """
    for engine, expected in [
        ("strata", "http://127.0.0.1:8080"),
        ("anthropic", "https://api.anthropic.com/v1"),
        ("openai", "https://api.openai.com/v1"),
        ("ollama", "http://127.0.0.1:11434"),
        ("custom", ""),
    ]:
        file = tmp_path / f"{engine}.toml"
        file.write_text(f'[llm]\nengine = "{engine}"\n', encoding="utf-8")
        config = load_config(file, env={})
        assert config.llm.resolved_base_url == expected, engine

    # A typed address wins over the engine's default, and the trailing slash a person pastes from
    # a browser bar does not become a doubled one in every request path.
    file = tmp_path / "typed.toml"
    file.write_text(
        '[llm]\nengine = "ollama"\nbase_url = "http://10.0.0.4:11434/"\n', encoding="utf-8"
    )
    assert load_config(file, env={}).llm.resolved_base_url == "http://10.0.0.4:11434"


def test_the_voice_engines_resolve_their_endpoints_against_the_same_table(tmp_path: Path):
    """Speech in and out resolve through their own map, not the chat one.

    ``/v1/chat/completions`` and ``/v1/audio/speech`` are different endpoints on the same server,
    so a shared default would be a trap: fixing one address would silently move the other. And a
    voice engine with no public default — ``system``, ``piper``, ``whisper``, ``none`` — resolves
    to empty, which is what lets the pipeline refuse by name instead of asking an address nobody
    chose.
    """
    file = tmp_path / "voice.toml"
    file.write_text(
        '[voice]\ntts_engine = "openai"\nasr_engine = "openai"\n'
        'tts_base_url = "http://127.0.0.1:8880/"\n',
        encoding="utf-8",
    )
    config = load_config(file, env={})
    assert config.voice.resolved_tts_base_url == "http://127.0.0.1:8880", "typed wins"
    assert config.voice.resolved_asr_base_url == "https://api.openai.com/v1", (
        "the engine names the endpoint the field left empty"
    )

    default = load_config(tmp_path / "absent.toml", env={})
    assert default.voice.tts_engine == "piper", (
        "the shipped synthesiser is the local one (ADR-101); System.Speech stays selectable"
    )
    assert default.voice.resolved_tts_base_url == "", (
        "and a synthesiser that runs in this process has no address to resolve to"
    )
    assert default.voice.resolved_asr_base_url == ""


def test_the_token_budget_leaves_room_for_a_reasoning_model(tmp_path: Path):
    """The regression this default exists to prevent, pinned as a number.

    Measured against Strata: at 2048 the model spent the whole budget on reasoning_content
    and finished with ``length`` and zero answer characters.
    """
    config = load_config(tmp_path / "absent.toml", env={})
    assert config.llm.max_tokens >= 8192
    assert config.llm.reasoning_effort == "auto", "the server decides unless told otherwise"


def test_the_environment_overrides_the_file(tmp_path: Path):
    file = tmp_path / "config.toml"
    file.write_text('[llm]\nmax_tokens = 128\nreasoning_effort = "low"\n', encoding="utf-8")

    from_file = load_config(file, env={})
    assert from_file.llm.max_tokens == 128
    assert from_file.llm.reasoning_effort == "low"

    overridden = load_config(file, env={"MAXIMUS_LLM_MAX_TOKENS": "4096"})
    assert overridden.llm.max_tokens == 4096
    assert overridden.llm.reasoning_effort == "low", "an unrelated file value must survive"


def test_reasoning_effort_is_settable_from_the_environment(tmp_path: Path):
    """A lever that was measured against the real server, not inferred from its docs."""
    config = load_config(tmp_path / "absent.toml", env={"MAXIMUS_LLM_REASONING_EFFORT": "none"})
    assert config.llm.reasoning_effort == "none"


def test_the_voice_defaults_leave_the_microphone_shut(tmp_path: Path):
    """The defaults are numbers this machine was measured with, and nothing is listening.

    16 kHz mono s16le is what the installed desktop recogniser consumes natively, and the VAD
    threshold is the number that kept a measured room out and let measured speech in — see
    ``voice/vad.py`` for the captures it came from. What the machine *has* — devices, voices,
    the recogniser's language — is not a field at all: the startup probe asks, so a default
    cannot be wrong about hardware it has never seen.
    """
    config = load_config(tmp_path / "absent.toml", env={})
    assert config.voice.enabled is False, "the microphone opens on a command, not by default"
    assert config.voice.sample_rate == 16_000
    assert config.voice.capture_device == "", "empty asks ffmpeg; a name here would be a guess"
    assert config.voice.ffmpeg_path == "" and config.voice.powershell_path == ""
    assert config.voice.tts_voice == "", "empty means the machine's own default voice"
    assert config.voice.vad_threshold == 0.03
    assert 0.028 < config.voice.vad_threshold < 0.15, "above the room, below measured speech"
    assert config.voice.auto_speak is True


def test_the_voice_settings_layer_like_every_other_section(tmp_path: Path):
    file = tmp_path / "config.toml"
    file.write_text(
        '[voice]\nvad_threshold = 0.05\nauto_speak = false\nvad_hangover_ms = 900\n',
        encoding="utf-8",
    )

    from_file = load_config(file, env={})
    assert from_file.voice.vad_threshold == 0.05
    assert from_file.voice.auto_speak is False
    assert from_file.voice.vad_hangover_ms == 900

    overridden = load_config(
        file,
        env={
            "MAXIMUS_VOICE_DEVICE": "Microphone (NVIDIA Broadcast)",
            "MAXIMUS_VOICE_VAD_THRESHOLD": "0.02",
            "MAXIMUS_VOICE_AUTO_SPEAK": "on",
        },
    )
    assert overridden.voice.capture_device == "Microphone (NVIDIA Broadcast)"
    assert overridden.voice.vad_threshold == 0.02
    assert overridden.voice.auto_speak is True, "the environment replaces, it does not AND"
    assert overridden.voice.vad_hangover_ms == 900, "an unrelated file value must survive"
    assert overridden.voice.enabled is False, "naming a device does not open it"


def test_the_voice_language_defaults_to_the_one_this_machine_measured(tmp_path: Path):
    """`fr`, pinned rather than detected — a measurement, not a taste.

    The default used to be "detect it per segment". Two live utterances through the microphone
    came back as an invented English sentence and as `'0.5℃ 0.5℃ 0.2℃ 0.5℉ 0.5℉'` with the
    language reported as `nn` (Norwegian Nynorsk) at 0.62: Whisper inventing a language for
    audio too faint to identify one. A pinned language cannot fix faint audio, and it does stop
    the engine guessing wrong out loud. ADR-032 carries the numbers.
    """
    config = load_config(tmp_path / "absent.toml", env={})
    assert config.voice.language == "fr"
    assert config.voice.spoken_language() == "fr"
    assert config.voice.whisper_language == "", "the advanced pin stays empty by default"


def test_the_plain_language_wins_over_the_advanced_pin(tmp_path: Path):
    """One precedence, decided in one place.

    The recogniser's argument, the synthesis voice and the instruction about the answer's
    language all read the effective language through `spoken_language()`. Three consumers each
    applying their own precedence is three chances to answer in one language while listening in
    another, which is exactly the disagreement this setting exists to prevent.
    """
    both = tmp_path / "both.toml"
    both.write_text('[voice]\nlanguage = "en"\nwhisper_language = "de"\n', encoding="utf-8")
    assert load_config(both, env={}).voice.spoken_language() == "en"

    pin_only = tmp_path / "pin.toml"
    pin_only.write_text('[voice]\nlanguage = ""\nwhisper_language = "de"\n', encoding="utf-8")
    assert load_config(pin_only, env={}).voice.spoken_language() == "de"

    empty = tmp_path / "empty.toml"
    empty.write_text('[voice]\nlanguage = ""\nwhisper_language = ""\n', encoding="utf-8")
    assert load_config(empty, env={}).voice.spoken_language() == "", "detection, said honestly"


def test_the_voice_language_can_be_set_from_the_environment(tmp_path: Path):
    """The launcher sets it, and the UI shows that it was the launcher and not the user."""
    config = load_config(tmp_path / "absent.toml", env={"MAXIMUS_VOICE_LANGUAGE": " ja "})
    assert config.voice.language == "ja", "surrounding spaces are not part of a language code"
    assert config.voice.spoken_language() == "ja"


def test_a_voice_value_that_could_never_work_is_a_startup_error(tmp_path: Path):
    """A frame size the reader cannot use is a message at launch, not a hung microphone."""
    for bad in (
        "[voice]\nsample_rate = 4000\n",
        "[voice]\nframe_ms = 5\n",
        "[voice]\nvad_threshold = 0.0\n",
    ):
        broken = tmp_path / "config.toml"
        broken.write_text(bad, encoding="utf-8")
        with pytest.raises(ConfigError, match="invalid configuration"):
            load_config(broken, env={})


def test_the_data_dir_can_be_moved(tmp_path: Path):
    target = tmp_path / "somewhere-else"
    config = load_config(env={"MAXIMUS_DATA_DIR": str(target)})
    assert config.paths.data_dir == target


def test_maximus_config_names_the_file(tmp_path: Path):
    chosen = tmp_path / "chosen.toml"
    chosen.write_text('[server]\nport = 4321\n', encoding="utf-8")
    config = load_config(env={"MAXIMUS_CONFIG": str(chosen)})
    assert config.server.port == 4321
    assert config.paths.config_file == chosen


def test_the_log_lives_under_the_data_dir_by_default(tmp_path: Path):
    config = load_config(tmp_path / "absent.toml", env={})
    assert config.logging.level == "INFO"
    assert config.logging.max_bytes > 0 and config.logging.backup_count >= 1
    assert config.logging.console is True, "the shell shows the sidecar's stderr"
    assert config.log_file == config.paths.data_dir / "logs" / "maximus.log"

    moved = load_config(env={"MAXIMUS_DATA_DIR": str(tmp_path)})
    assert moved.log_file == tmp_path / "logs" / "maximus.log", "moving the data moves the logs"


def test_the_log_settings_come_from_the_environment(tmp_path: Path):
    config = load_config(
        tmp_path / "absent.toml",
        env={
            "MAXIMUS_LOG_LEVEL": "debug",
            "MAXIMUS_LOG_FILE": str(tmp_path / "custom.log"),
            "MAXIMUS_LOG_MAX_BYTES": "4096",
            "MAXIMUS_LOG_BACKUPS": "1",
            "MAXIMUS_LOG_CONSOLE": "off",
        },
    )
    assert config.logging.level == "DEBUG", "case-insensitive, because people type it lowercase"
    assert config.log_file == tmp_path / "custom.log"
    assert config.logging.max_bytes == 4096
    assert config.logging.backup_count == 1
    assert config.logging.console is False


def test_a_log_level_typo_is_refused_loudly(tmp_path: Path):
    """The loader's own fallback is silent by design, so the schema is what makes it loud."""
    with pytest.raises(ConfigError, match="invalid configuration"):
        load_config(tmp_path / "absent.toml", env={"MAXIMUS_LOG_LEVEL": "chatty"})


def test_an_environment_value_that_is_not_a_number_is_a_config_error(tmp_path: Path):
    with pytest.raises(ConfigError, match="environment value"):
        load_config(tmp_path / "absent.toml", env={"MAXIMUS_LLM_MAX_TOKENS": "8k"})


def test_a_malformed_file_is_an_error_not_a_default(tmp_path: Path):
    broken = tmp_path / "config.toml"
    broken.write_text("[llm\nmax_tokens = ??\n", encoding="utf-8")
    with pytest.raises(ConfigError, match="could not read"):
        load_config(broken, env={})


def test_an_impossible_value_is_rejected_with_a_config_error(tmp_path: Path):
    bad = tmp_path / "config.toml"
    bad.write_text('[llm]\nmax_tokens = 0\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="invalid configuration"):
        load_config(bad, env={})


def test_the_tool_round_ceiling_opens_to_a_long_job_and_still_refuses_nonsense(tmp_path: Path):
    """How many tool rounds a turn may take is a length, not a safety bound.

    The ceiling stopped at 60, which read as a promise about what a job costs and turned into a wall
    for exactly the long browser jobs the setting exists for — asked for a limit, the answer given
    was "sixty, and no higher". A million is accepted, which in practice means "as many as it
    takes". Zero and a million and one are not: a turn with no rounds is not a turn, and a number
    past the point where it means anything is a typo that should be named rather than granted. What
    ends a runaway turn is the repeat guard, the per-call timeout and the context the rounds pile up
    — none of which this field is in charge of.
    """
    long_job = tmp_path / "long.toml"
    long_job.write_text("[mcp]\nmax_rounds = 1000000\n", encoding="utf-8")
    assert load_config(long_job, env={}).mcp.max_rounds == 1_000_000

    for bad_value in ("0", "1000001"):
        bad = tmp_path / "bad.toml"
        bad.write_text(f"[mcp]\nmax_rounds = {bad_value}\n", encoding="utf-8")
        with pytest.raises(ConfigError, match="invalid configuration"):
            load_config(bad, env={})


def test_the_repeat_limit_takes_the_number_it_ships_and_refuses_the_silly_ones(
    tmp_path: Path,
):
    """ADR-200's field, with the same shape of edges as its neighbour above.

    ``1`` is degenerate but honest — the tally reaches one on the first ask, so the guard refuses
    every call the second time it is requested; a person who wants "no tool repeats in this
    conversation" should get that behaviour, not a validation crash. ``0`` would close the loop
    on a tally of nothing, and a million and one is a typo past the point the number means.
    """
    tuned = tmp_path / "tuned.toml"
    tuned.write_text("[mcp]\nrepeat_limit = 5\n", encoding="utf-8")
    assert load_config(tuned, env={}).mcp.repeat_limit == 5

    once = tmp_path / "once.toml"
    once.write_text("[mcp]\nrepeat_limit = 1\n", encoding="utf-8")
    assert load_config(once, env={}).mcp.repeat_limit == 1, "1 means no repeats, not a crash"

    for bad_value in ("0", "1000001"):
        bad = tmp_path / "bad.toml"
        bad.write_text(f"[mcp]\nrepeat_limit = {bad_value}\n", encoding="utf-8")
        with pytest.raises(ConfigError, match="invalid configuration"):
            load_config(bad, env={})


def test_a_wildcard_origin_is_refused(tmp_path: Path):
    bad = tmp_path / "config.toml"
    bad.write_text('[server]\nallowed_origins = ["*"]\n', encoding="utf-8")
    with pytest.raises(ConfigError, match="exact origins"):
        load_config(bad, env={})


def test_the_origin_allowlist_is_replaced_not_widened(tmp_path: Path):
    config = load_config(
        tmp_path / "absent.toml",
        env={"MAXIMUS_ALLOWED_ORIGINS": "http://127.0.0.1:5180, http://127.0.0.1:5181/"},
    )
    assert config.server.allowed_origins == ("http://127.0.0.1:5180", "http://127.0.0.1:5181")


def test_binding_outside_loopback_needs_an_explicit_opt_in(tmp_path: Path):
    with pytest.raises(ConfigError, match="loopback-only"):
        load_config(tmp_path / "absent.toml", env={"MAXIMUS_BIND_HOST": "0.0.0.0"})

    # The opt-in travels in the same mapping as the host it unlocks. Until 2026-10-19 the validator
    # read `os.environ` behind the loader's back, so the environment in play was not the one the
    # caller handed over: an injected opt-in was refused, and a variable left in the ambient
    # environment answered for a caller that never set one.
    config = load_config(
        tmp_path / "absent.toml",
        env={"MAXIMUS_BIND_HOST": "192.168.1.20", "MAXIMUS_ALLOW_NON_LOOPBACK": "1"},
    )
    assert config.server.bind_host == "192.168.1.20"


def test_the_loopback_guard_survives_a_revalidation_that_carries_no_environment(
    monkeypatch: pytest.MonkeyPatch,
):
    """A bare construction keeps the guard, because that is the path `settings.py` takes.

    The opt-in now arrives as the validation context, and `AppConfig.model_validate(merged)` in
    `settings.py` passes none. If "no context" meant "no environment to consult", the panel's own
    re-validation would become the way through the loopback guard; it falls back to the process
    environment instead, which a normal run does not opt in with.
    """
    monkeypatch.delenv("MAXIMUS_ALLOW_NON_LOOPBACK", raising=False)
    with pytest.raises(ValidationError, match="loopback-only"):
        ServerConfig(bind_host="0.0.0.0")


def test_the_data_directory_is_asked_from_the_environment_in_play(tmp_path: Path):
    """One data directory on a machine that redirects its profile.

    The default used to be spelled out as `~\\AppData\\Local\\Maximus`, which is right on the
    machine this project was written on and wrong on one where the profile was moved — a roaming
    profile, a known-folder move — while every script and document already named
    `%LOCALAPPDATA%\\Maximus`. The loader now asks the same question the scripts ask, through the
    mapping it was handed, and the directory it *read* is the directory the rest of the process
    *writes*.
    """
    local = tmp_path / "localappdata"
    store = local / "Maximus"
    store.mkdir(parents=True)
    (store / "config.toml").write_text('[llm]\nengine = "ollama"\n', encoding="utf-8")

    config = load_config(None, env={"LOCALAPPDATA": str(local)})
    assert config.llm.engine == "ollama", (
        "the loader read the config.toml inside the injected directory, not this machine's own"
    )
    assert config.paths.data_dir == store, "and the database, log and workspace follow it there"
    assert config.paths.config_file == store / "config.toml"


def test_an_explicit_data_directory_still_beats_the_machine_default(tmp_path: Path):
    config = load_config(
        tmp_path / "absent.toml",
        env={
            "LOCALAPPDATA": str(tmp_path / "localappdata"),
            "MAXIMUS_DATA_DIR": str(tmp_path / "data"),
        },
    )
    assert config.paths.data_dir == tmp_path / "data"


# ------------------------------------------------------------- the rename (ADR-090)


def _redirected_local_app_data(tmp_path: Path) -> dict[str, str]:
    """An environment whose `%LOCALAPPDATA%` is a scratch directory, so no test touches this one."""
    return {"LOCALAPPDATA": str(tmp_path)}


def test_the_data_directory_and_its_predecessor_are_named_after_the_application(tmp_path: Path):
    env = _redirected_local_app_data(tmp_path)
    assert default_data_dir(env) == tmp_path / "Maximus"
    assert legacy_data_dir(env) == tmp_path / "Jarvis"


def test_a_data_directory_left_by_the_old_name_is_moved_once(tmp_path: Path):
    """The upgrade case: history in the old folder, nothing in the new one.

    Started as-is, the application would have found an empty conversation log and a memory store
    with nothing in it, one directory away from the real ones, with no line in any log to explain
    it.
    """
    env = _redirected_local_app_data(tmp_path)
    legacy = legacy_data_dir(env)
    (legacy / "logs").mkdir(parents=True)
    (legacy / "jarvis.db").write_bytes(b"the history")
    (legacy / "jarvis.db-wal").write_bytes(b"the commits not yet checkpointed")
    (legacy / "logs" / "jarvis.log").write_text("yesterday", encoding="utf-8")

    used = adopt_legacy_data_dir(default_data_dir(env), env=env)
    assert used == tmp_path / "Maximus"
    assert not legacy.exists(), "the old directory is still where it was"
    assert (used / "maximus.db").read_bytes() == b"the history"
    assert (used / "maximus.db-wal").read_bytes() == b"the commits not yet checkpointed", (
        "SQLite names the write-ahead log after the database file, so a database renamed "
        "without its -wal is a database whose most recent commits were left behind"
    )
    assert (used / "logs" / "jarvis.log").read_text(encoding="utf-8") == "yesterday"

    # And a second start has nothing left to do.
    assert adopt_legacy_data_dir(used, env=env) == used


def test_a_failed_move_reads_the_old_directory_instead_of_starting_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A locked file must not cost anyone their history.

    The tempting implementation is to carry on with the new directory, which is empty, and log a
    warning. That is the loss this function exists to prevent: the person's next conversation would
    be the first one in a brand-new log while the real one sat one directory over.
    """
    env = _redirected_local_app_data(tmp_path)
    legacy = legacy_data_dir(env)
    legacy.mkdir()
    (legacy / "jarvis.db").write_bytes(b"the history")

    def locked(self: Path, target: Path) -> None:
        raise OSError("the directory is in use")

    monkeypatch.setattr(Path, "rename", locked)
    used = adopt_legacy_data_dir(default_data_dir(env), env=env)
    assert used == legacy, "the run reads the directory that still holds the data"
    assert (legacy / "jarvis.db").read_bytes() == b"the history"
    assert not (tmp_path / "Maximus").exists(), "nothing was created next to the old directory"


def test_two_data_directories_are_never_merged(tmp_path: Path):
    """Whose history wins is not a question this module has a basis for answering."""
    env = _redirected_local_app_data(tmp_path)
    legacy, current = legacy_data_dir(env), default_data_dir(env)
    legacy.mkdir()
    current.mkdir()
    (legacy / "jarvis.db").write_bytes(b"the old history")
    (current / "maximus.db").write_bytes(b"the new one")

    used = adopt_legacy_data_dir(current, env=env)
    assert used == current
    assert (legacy / "jarvis.db").read_bytes() == b"the old history"
    assert (current / "maximus.db").read_bytes() == b"the new one"


def test_a_directory_created_before_anything_was_read_still_gets_the_history(tmp_path: Path):
    """A stray first start must not strand the real history next to an empty directory.

    A directory that holds no database has not been read by anything yet, so the files it does not
    have can be moved in. Every collision is left exactly where it is and named in the log — the
    person can see both copies and decide, which is the most this function is allowed to do.
    """
    env = _redirected_local_app_data(tmp_path)
    legacy, current = legacy_data_dir(env), default_data_dir(env)
    (legacy / "workspace").mkdir(parents=True)
    (legacy / "jarvis.db").write_bytes(b"the history")
    (legacy / "settings.json").write_text('{"session": {"headed": true}}', encoding="utf-8")
    current.mkdir()
    (current / "settings.json").write_text('{"session": {"headed": false}}', encoding="utf-8")

    used = adopt_legacy_data_dir(current, env=env)
    assert used == current
    assert (current / "maximus.db").read_bytes() == b"the history"
    assert (current / "workspace").is_dir()
    assert (current / "settings.json").read_text(encoding="utf-8") == (
        '{"session": {"headed": false}}'
    ), "a file that was already there was overwritten"
    assert (legacy / "settings.json").exists(), "the collision was left for the person to resolve"


def test_a_data_directory_the_person_chose_is_never_moved(tmp_path: Path):
    """A directory named in a file is a decision; one next to it is not this run's business."""
    env = _redirected_local_app_data(tmp_path)
    legacy = legacy_data_dir(env)
    legacy.mkdir()
    (legacy / "jarvis.db").write_bytes(b"the history")
    elsewhere = tmp_path / "on-a-big-drive"
    elsewhere.mkdir()

    used = adopt_legacy_data_dir(elsewhere, env=env)
    assert used == elsewhere
    assert legacy.is_dir() and (legacy / "jarvis.db").read_bytes() == b"the history"


def test_the_old_data_directory_variable_is_still_read(tmp_path: Path):
    """`JARVIS_DATA_DIR` was renamed, and ignoring it would be the quiet failure.

    A person who set it has their data where they put it. Dropping the variable on the floor would
    start a fresh empty history in AppData and leave theirs untouched, with nothing on screen to say
    the two are no longer the same install.
    """
    elsewhere = tmp_path / "on-a-big-drive"
    config = load_config(
        tmp_path / "absent.toml",
        env={
            "LOCALAPPDATA": str(tmp_path),
            "JARVIS_DATA_DIR": str(elsewhere),
        },
    )
    assert config.paths.data_dir == elsewhere


def test_the_new_data_directory_variable_wins_over_the_old_one(tmp_path: Path):
    config = load_config(
        tmp_path / "absent.toml",
        env={
            "LOCALAPPDATA": str(tmp_path),
            "JARVIS_DATA_DIR": str(tmp_path / "old"),
            "MAXIMUS_DATA_DIR": str(tmp_path / "new"),
        },
    )
    assert config.paths.data_dir == tmp_path / "new"


def test_the_shipped_wake_and_sleep_phrases_are_the_new_name(tmp_path: Path):
    config = load_config(tmp_path / "absent.toml", env={})
    assert config.voice.wake_words == ("maximus",)
    # The shipped stop phrases are the neutral pair, one per language.
    assert config.voice.sleep_words == ("merci maximus", "thank you maximus")


def test_the_shipped_defaults_keep_the_two_named_exclusions(tmp_path: Path):
    """What a fresh install answers, and the two defaults that never moved (ADR-198, 2026-11-17).

    The shipped defaults were moved onto measured working values, with exactly two named
    exclusions — and the exclusions are pinned *beside* the flips, because a default and an
    exception read the same until a launch proves otherwise: ``[rag].qdrant_port`` stays the
    shipped 6333 (another machine's 6533 is that machine's container), and
    ``[voice].whisper_model`` stays the bundle's ``base`` (another machine's ``small`` is that
    machine's weights). The clock pair follows the machine: empty zone, switch off. Pinned
    where the defaults live, per ADR-197's law that an implicit default is not a control.
    """
    config = load_config(tmp_path / "absent.toml", env={})
    assert config.clock.timezone == "", "a fresh install follows the machine it landed on"
    assert config.clock.daylight_saving is False, (
        "the switch is a one-hour shift on top of whatever the zone keeps; it ships off and "
        "a person reaches for it deliberately (clock.py says the consequence out loud)"
    )
    assert config.session.headed is True
    assert config.rag.enabled is True, "the switch ships on; this build still ships no database"
    assert config.rag.qdrant_port == 6333, "the named exclusion, kept a default"
    assert config.voice.asr_engine == "whisper"
    assert config.voice.whisper_model == "base", "the other named exclusion, kept a default"
    assert config.mcp.max_rounds == 100
    assert config.mcp.repeat_limit == 3, (
        "the same-call ceiling keeps the number the guard was written against (ADR-200) — the "
        "constant moves onto the settings wire, its value does not move"
    )
    assert config.voice.sleep_words == ("merci maximus", "thank you maximus")
    assert len(config.mcp.classify) == 96
    assert config.mcp.classify["corresync:mail_send_commit"] == "destructive"
    assert config.mcp.classify["dcc-mcp:call"] == "reversible-write"
    assert config.mcp.classify["playwright:browser_evaluate"] == "code-execution"


def test_the_default_system_prompt_carries_the_persons_quiet_sentence():
    """The built-in prompt is the wording the dev window answers with (ADR-198).

    ``AppConfig.system_prompt`` stays empty by default — empty uses the built-in, so the
    wording keeps one source — and the built-in now carries the ruling that bought the quiet:
    the model explains itself only when an error needs the person's attention.
    """
    from maximus.agent.runtime import DEFAULT_SYSTEM_PROMPT

    assert (
        "Don't explain what you will do or are doing until there's an error that needs the "
        "user attention." in DEFAULT_SYSTEM_PROMPT
    )
    assert DEFAULT_SYSTEM_PROMPT.startswith("You are Maximus, a local assistant")


def test_a_file_pinning_the_old_default_wake_word_follows_the_name(tmp_path: Path, caplog):
    """The pinned value was written by the shipped default, not by anyone, so it moves with it.

    Left alone, the microphone would keep answering to the old name while the panel showed the new
    one — a disagreement between two screens that nothing else in this build can see.
    """
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        "[voice]\n"
        "wake_word = true\n"
        'wake_words = ["jarvis"]\n'
        'sleep_words = ["merci jarvis", "thank you jarvis"]\n',
        encoding="utf-8",
    )
    with caplog.at_level("INFO", logger="maximus.config"):
        config = load_config(config_file, env={})
    assert config.voice.wake_words == ("maximus",)
    assert config.voice.sleep_words == ("merci maximus", "thank you maximus"), (
        "the legacy phrases follow the current shipped default, whatever it is"
    )
    assert "wake_words" in caplog.text, "the file says the old thing, so the log has to say so"


# --------------------------------------------------------------------------- credentials


@pytest.mark.parametrize(
    "poisoned",
    ["sk-abc\xa0key", "sk-abc" + chr(0x200B) + "key", "sk-abc\nkey", "sk-clé"],
    ids=["embedded-nbsp", "embedded-zero-width", "embedded-newline", "accented-letter"],
)
@pytest.mark.parametrize(
    ("section", "field"),
    [
        ("llm", "api_key"),
        ("voice", "tts_api_key"),
        ("voice", "asr_api_key"),
        ("rag", "api_key"),
    ],
)
def test_a_credential_a_request_header_cannot_carry_is_refused_naming_its_field(
    section: str, field: str, poisoned: str
) -> None:
    """The crash class ADR-203 reproduced, stopped at the field.

    A key pasted with an invisible character inside it used to sail through `check_engine`
    (which never looks at the key), get WRITTEN to settings.json at the commit point, and only
    then kill the provider rebuild — `httpx.AsyncClient(headers=…)` raises `UnicodeEncodeError`
    at client construction, which is not an `EngineConfigError`, so it escaped every guard,
    poisoned the running config and the file, and killed every later patch in the session AND
    every later launch at boot's provider build. httpx rejects the value because a header is
    ASCII; that is the line this schema now draws, on all four `SECRET_FIELDS` credentials,
    before any of them can be stored.
    """
    with pytest.raises(ValidationError) as raised:
        AppConfig.model_validate({section: {field: poisoned}})
    assert field in str(raised.value)
    assert "printable ASCII" in str(raised.value), "the sentence says what a credential may be"


def test_the_ends_of_a_pasted_credential_are_whitespace_and_get_dropped() -> None:
    """Padding around a paste is not part of the key, so it is dropped rather than refused.

    The whole shape of the ADR-203 bug is a no-break space — and `"\xa0".isspace()` is True, so
    `str.strip()` removes the paste artifact at the ENDS while an embedded one survives for the
    refusal above to name. An ASCII key with clean ends is untouched, and an empty box stays an
    empty box: clearing a credential is a value, not a refusal.
    """
    config = AppConfig.model_validate({"llm": {"api_key": " \xa0sk-clean-abc123\xa0 "}})
    assert config.llm.api_key == "sk-clean-abc123"
    assert AppConfig.model_validate({"llm": {"api_key": ""}}).llm.api_key == ""


def test_the_way_back_this_rule_promises_is_a_way_that_works(tmp_path: Path, caplog):
    """The escape hatch has to be a hatch (A-minor, 2026-11-12 audit).

    The line used to print "Write ['jarvis'] into [voice].wake_words to keep it" — and writing
    exactly that one-word list is exactly what the rule follows to the new name, so the promise
    was unreachable: the file would say jarvis, the panel would say maximus, and pressing the
    way back the log named changed nothing. The sentence now names the way that reaches itself,
    and this test is the proof that the way it names works.
    """
    config_file = tmp_path / "follow.toml"
    config_file.write_text('[voice]\nwake_words = ["jarvis"]\n', encoding="utf-8")
    with caplog.at_level("INFO", logger="maximus.config"):
        followed = load_config(config_file, env={})
    assert followed.voice.wake_words == ("maximus",)
    assert "BESIDE another word" in caplog.text, "the sentence names a way back that stands"
    assert "to keep it" not in caplog.text, "and the unreachable promise is gone"

    kept = tmp_path / "kept.toml"
    kept.write_text('[voice]\nwake_words = ["jarvis", "maximus"]\n', encoding="utf-8")
    assert load_config(kept, env={}).voice.wake_words == ("jarvis", "maximus")


def test_a_wake_word_the_person_chose_is_left_exactly_as_written(tmp_path: Path):
    """The rule fires on the old *default*, not on any value that contains the old name."""
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        "[voice]\n"
        'wake_words = ["jarvis", "maximus", "the computer"]\n'
        'sleep_words = ["good night"]\n',
        encoding="utf-8",
    )
    config = load_config(config_file, env={})
    assert config.voice.wake_words == ("jarvis", "maximus", "the computer")
    assert config.voice.sleep_words == ("good night",)


def test_a_test_run_never_resolves_the_real_data_directory() -> None:
    """The guard in ``conftest.py`` is load-bearing, and this is the line that proves it is on.

    ``adopt_legacy_data_dir`` moves a real directory, so a test that reaches the default path is a
    test that rearranges the person's own history — which this suite did on 2026-10-24, before the
    guard existed, and got away with because the one file it refused to overwrite happened to be an
    older copy of the same shipped default. The session fixture sets ``MAXIMUS_DATA_DIR`` for every
    test in the run; if it ever stops doing that, this fails here rather than leaving someone to
    notice their conversation log is somewhere else.
    """
    assert load_config().paths.data_dir != default_data_dir()
