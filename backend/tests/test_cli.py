"""The command line, because a flag that is parsed and dropped is a silent failure.

Three properties are checked here, and all three were found by reading the call site
rather than by trusting the help text:

* ``--config`` has to reach ``load_config``. It was not reaching it, so a probe run that
  looked like it used its own configuration used the user's real one.
* A named configuration file that does not exist is an error. Falling back to defaults
  while the command line names another file is how a measurement ends up describing the
  wrong machine.
* ``mcp --connect`` reports what it measured, including the case where nothing connected.
* ``voice --load-model`` reaches the loader, and nowhere else. It is the check that decides
  whether a bundle with a speech recogniser in it is allowed to exist, so a flag that was
  parsed and dropped would let a broken bundle ship as a working one.
* ``voice --synthesise`` reaches the synthesiser, on the path the probe certified. Same reason,
  other direction of the audio: a Piper bundle can pass ``find_spec`` and a directory walk and
  still be missing the DLL that only loading a model finds.
* ``documents`` and ``documents --self-test`` (ADR-164): same shape for the retrieval payload. A
  bundle can stage 131 MB of weights and collect ``fastembed`` and still not be able to embed, so
  the flag that decides whether the bundle may exist has to reach a self-test and an exit code.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from maximus.__main__ import main
from maximus.config import load_config
from maximus.voice import VoiceAvailability


def write_config(path: Path, body: str) -> Path:
    path.write_text(body, encoding="utf-8")
    return path


def test_config_is_loaded_from_the_file_the_command_line_named(tmp_path: Path, capsys):
    """The whole point of the flag: this file, not the one in %LOCALAPPDATA%."""
    config = write_config(tmp_path / "config.toml", "[mcp]\nenabled = false\n")
    assert main(["mcp", "--config", str(config)]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["enabled"] is False


def test_the_loader_itself_still_answers_with_defaults(tmp_path: Path):
    """The loader may be pointed at a path that does not exist yet, and must not raise.

    The settings overlay and a fresh data directory both do this, which is why the refusal
    of a missing ``--config`` lives in the CLI and not in ``load_config``.
    """
    assert load_config(tmp_path / "nope.toml").paths.config_file is None


def test_the_default_config_location_may_be_absent(tmp_path: Path):
    """A first run has no config file. That is normal, and must stay silent."""
    config = load_config(env={**{}, "MAXIMUS_DATA_DIR": str(tmp_path / "fresh")})
    assert config.paths.config_file is None


def test_a_missing_named_config_is_reported_on_stderr_and_exits_two(
    tmp_path: Path, capsys
):
    code = main(["mcp", "--config", str(tmp_path / "nope.toml")])
    captured = capsys.readouterr()
    assert code == 2
    assert "nope.toml" in captured.err


def test_connect_reports_a_server_this_machine_cannot_start(
    tmp_path: Path, monkeypatch, capsys
):
    """Nothing connected is a real answer, and it has to say why rather than print `{}`.

    The server is defined in a throwaway Claude config through ``CLAUDE_CONFIG_DIR`` — the
    same variable the discovery code honours — so the test never reads or writes the
    user's real ``~/.claude.json``.

    ``MAXIMUS_DATA_DIR`` gets the same treatment for the same reason, and with a twist: this
    command now writes its own server file when there is none, because a shipped default has to
    appear on a first run. The file is pre-created empty here so the premise stays the premise —
    one server, and this machine cannot start it — rather than depending on whether this machine
    happens to have ``uv``.
    """
    fake_home = tmp_path / "claude"
    fake_home.mkdir()
    (fake_home / ".claude.json").write_text(
        json.dumps(
            {
                "mcpServers": {
                    "bogus": {"command": "maximus-no-such-command", "args": ["pkg@1.2.3"]}
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(fake_home))
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    (data_dir / "mcp_servers.json").write_text(json.dumps({"servers": {}}), encoding="utf-8")
    monkeypatch.setenv("MAXIMUS_DATA_DIR", str(data_dir))

    config = write_config(tmp_path / "config.toml", '[mcp]\nservers = ["bogus"]\n')
    offer = tmp_path / "offer.json"
    code = main(["mcp", "--schemas", str(offer), "--config", str(config)])

    assert code == 1, "a report that found nothing is not a success"
    payload = json.loads(capsys.readouterr().out)
    assert payload["servers"][0]["connected"] is False
    assert "maximus-no-such-command" in payload["servers"][0]["problem"]
    # Nothing advertised means an empty audit file, not an absent one: the file is the
    # answer, and its emptiness is the finding.
    assert json.loads(offer.read_text(encoding="utf-8")) == []


def test_load_model_is_refused_on_a_command_that_cannot_use_it(capsys) -> None:
    """A flag accepted by a command that ignores it is the ``--config`` bug, arriving again."""
    assert main(["mcp", "--load-model"]) == 2
    assert "--load-model" in capsys.readouterr().err


def test_the_voice_report_loads_the_engine_only_when_asked(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    """``voice --load-model`` is the packaging check, so the flag has to reach the loader.

    The machine probe and the model loader are both replaced: what is under test is that the
    report carries a ``model_load`` section when asked and no such section when not, and that a
    load which fails changes the exit code — the number ``scripts/package.ps1`` reads to decide
    whether the bundle it just built is allowed to exist.
    """
    machine = VoiceAvailability(
        shell="powershell.exe",
        ffmpeg="ffmpeg.exe",
        devices=("Mic",),
        voices=("Hortense",),
        asr_language="fr-FR",
    )
    monkeypatch.setattr("maximus.__main__._voice_probe", lambda config: machine)
    calls: list[str] = []

    def fake_load(
        options: Any, *, data_dir: Path, shipped_dir: Path | None = None
    ) -> dict[str, Any]:
        calls.append(options.model)
        return {"ok": True, "model": options.model, "code": "no_match", "load_ms": 4210}

    monkeypatch.setattr("maximus.__main__.whisper_self_test", fake_load)
    config = write_config(tmp_path / "config.toml", '[voice]\nwhisper_model = "tiny"\n')

    assert main(["voice", "--config", str(config)]) == 0
    assert "model_load" not in json.loads(capsys.readouterr().out)
    assert calls == [], "loading a 145 MB model is not something a status report does unprompted"

    assert main(["voice", "--load-model", "--config", str(config)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert calls == ["tiny"], "the configured size is the one loaded"
    assert payload["model_load"]["code"] == "no_match"

    monkeypatch.setattr(
        "maximus.__main__.whisper_self_test",
        lambda options, *, data_dir, shipped_dir=None: {
            "ok": False,
            "code": "import_failed",
            "detail": "no DLL named ctranslate2.dll",
        },
    )
    assert main(["voice", "--load-model", "--config", str(config)]) == 1
    assert "ctranslate2" in json.loads(capsys.readouterr().out)["model_load"]["detail"]


def test_synthesise_is_refused_on_a_command_that_cannot_use_it(capsys) -> None:
    assert main(["mcp", "--synthesise"]) == 2
    assert "--synthesise" in capsys.readouterr().err


def a_machine_with_piper(tmp_path: Path) -> VoiceAvailability:
    """A machine that can speak, with one Piper voice certified at an exact path.

    Built by hand rather than probed: what is under test is which path the flag passes on and what
    the report does with the answer, and a probe would decide both by looking at this machine.
    """
    return VoiceAvailability(
        shell="powershell.exe",
        ffmpeg="ffmpeg.exe",
        devices=("Mic",),
        voices=("Hortense",),
        asr_language="fr-FR",
        piper_voices=("fr_FR-siwis-medium",),
        piper_locales={"fr_FR-siwis-medium": "fr-FR"},
        piper_default_voice="fr_FR-siwis-medium",
        piper_paths={
            "fr_FR-siwis-medium": str(tmp_path / "models" / "piper" / "fr_FR-siwis-medium.onnx")
        },
    )


def test_the_voice_report_synthesises_the_voice_the_probe_certified(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    """The packaging check for the speech *output*, and the path it is allowed to use.

    The path matters more than it looks: the probe searches the data directory and then a bundle's
    own ``models\\piper``, and an engine asked to resolve a voice again could pick the other one.
    The exit code matters the same way ``--load-model``'s does — ``scripts/package.ps1`` reads it to
    decide whether the bundle it just built is allowed to exist.
    """
    machine = a_machine_with_piper(tmp_path)
    monkeypatch.setattr("maximus.__main__._voice_probe", lambda config: machine)
    asked: list[tuple[str, Path]] = []

    def fake_speak(*, voice_name: str, path: Path) -> dict[str, Any]:
        asked.append((voice_name, path))
        return {
            "ok": True,
            "voice": voice_name,
            "sentences": 2,
            "sample_rate": 22050,
            "load_ms": 3900,
        }

    monkeypatch.setattr("maximus.__main__.piper_self_test", fake_speak)
    config = write_config(tmp_path / "config.toml", '[voice]\ntts_engine = "piper"\n')

    assert main(["voice", "--config", str(config)]) == 0
    assert "speech_self_test" not in json.loads(capsys.readouterr().out)
    assert asked == [], "loading a 60 MB voice is not something a status report does unprompted"

    assert main(["voice", "--synthesise", "--config", str(config)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert asked == [("fr_FR-siwis-medium", Path(machine.piper_paths["fr_FR-siwis-medium"]))]
    assert payload["speech_self_test"]["sentences"] == 2

    monkeypatch.setattr(
        "maximus.__main__.piper_self_test",
        lambda *, voice_name, path: {
            "ok": False,
            "code": "load_failed",
            "detail": "no DLL named onnxruntime.dll",
        },
    )
    assert main(["voice", "--synthesise", "--config", str(config)]) == 1
    assert "onnxruntime" in json.loads(capsys.readouterr().out)["speech_self_test"]["detail"]


def test_synthesise_without_a_voice_says_the_reason_the_probe_gave(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    """The machine can speak through System.Speech and still have no Piper voice.

    The report has to carry the probe's own sentence rather than a second phrasing of the same
    missing thing, and the exit code has to be the self-test's failure and not the machine's: the
    capabilities half of this report is fine, which is exactly the case where a person needs the
    reason and the non-zero exit in the same answer.
    """
    machine = a_machine_with_piper(tmp_path)
    machine = replace(
        machine,
        piper_voices=(),
        piper_locales={},
        piper_default_voice=None,
        piper_paths={},
        piper_missing=(
            "no voice found under C:\\Users\\user\\AppData\\Local\\Maximus\\models\\piper"
        ),
    )
    monkeypatch.setattr("maximus.__main__._voice_probe", lambda config: machine)
    config = write_config(tmp_path / "config.toml", '[voice]\ntts_engine = "piper"\n')

    assert main(["voice", "--synthesise", "--config", str(config)]) == 1
    payload = json.loads(capsys.readouterr().out)["speech_self_test"]
    assert payload["code"] == "no_voice"
    assert "models\\piper" in payload["detail"]


# --- the retrieval payload (ADR-164) ------------------------------------------------------------


def test_the_documents_report_names_the_payload_and_dials_nothing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    """``documents`` answers "what can this machine do with files" without a socket or a model.

    The two seams the report refuses to cross: it never dials Qdrant (that is
    ``availability()``'s question, and a build machine has no database), and it never loads
    131 MB of weights — the ``self_test`` section exists only when ``--self-test`` asked for it.
    The exit code is the *payload* answer, not the reachability answer, because the packaging
    step that reads this number is asking whether the bundle carries what it claims.
    """
    monkeypatch.setenv("MAXIMUS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.delenv("MAXIMUS_RAG_MODEL_DIR", raising=False)
    config = write_config(
        tmp_path / "config.toml", '[rag]\nenabled = true\nqdrant_port = 6533\n'
    )

    code = main(["documents", "--config", str(config)])
    payload = json.loads(capsys.readouterr().out)
    assert payload["enabled"] is True
    assert payload["collection"] == "maximus_documents"
    assert payload["address"] == "127.0.0.1:6533"
    assert payload["embed_model"] == "nomic-embed-text-v1.5"
    assert payload["registry_model"] == "nomic-ai/nomic-embed-text-v1.5-Q"
    assert payload["dimensions"] == 768
    # A development run reports the one slot it has. Inventing a bundle directory here would make
    # this report claim weights this machine never shipped.
    assert payload["cache_roots"] == [str(tmp_path / "data" / "models" / "rag")]
    assert payload["weights_found"] is False
    assert "self_test" not in payload, "a status report does not load a model it was not asked for"
    assert payload["reachability"].startswith("not asked here")
    assert code == (0 if payload["extra_present"] and payload["pypdf_present"] else 1)

    # The environment override is how a probe points this command at a staged tree: the second
    # root is the bundle, and the report shows both rather than only the winner.
    monkeypatch.setenv("MAXIMUS_RAG_MODEL_DIR", str(tmp_path / "bundle" / "models" / "rag"))
    (tmp_path / "bundle" / "models" / "rag").mkdir(parents=True)
    main(["documents", "--config", str(config)])
    payload = json.loads(capsys.readouterr().out)
    assert payload["cache_roots"][1] == str(tmp_path / "bundle" / "models" / "rag")


def test_a_bundle_without_the_extra_reports_the_gap_it_was_built_with(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    """A ``-NoRag`` build says so, in the same shape the build reads.

    ``find_spec`` is the door ADR-161 put in front of the import; this pins that the report walks
    through that door rather than importing ``fastembed`` to find out it is missing.
    """
    monkeypatch.setattr("maximus.rag.embedder.find_spec", lambda name: None)
    config = write_config(tmp_path / "config.toml", '[rag]\nenabled = true\n')

    assert main(["documents", "--config", str(config)]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert payload["extra_present"] is False


def test_the_documents_self_test_is_the_exit_code_a_build_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys
) -> None:
    """The flag reaches the self-test, and a failed self-test is a failed build.

    The self-test itself is replaced: what is under test here is the wiring — that ``--self-test``
    asks for the section, that the configured model and this run's data directory are what it is
    handed, and that ``ok: false`` turns into the non-zero exit ``scripts/package.ps1`` treats as
    "this bundle may not exist".
    """
    monkeypatch.setenv("MAXIMUS_DATA_DIR", str(tmp_path / "data"))
    config = write_config(tmp_path / "config.toml", '[rag]\nenabled = true\n')
    calls: list[tuple[str, Path]] = []

    def fake(
        *, embed_model: str, data_dir: Path, shipped_dir: Path | None = None
    ) -> dict[str, Any]:
        calls.append((embed_model, Path(data_dir)))
        return {"ok": True, "code": "ok", "extract": {"ok": True}, "embed": {"ok": True}}

    monkeypatch.setattr("maximus.rag.documents_self_test", fake)
    assert main(["documents", "--config", str(config)]) == 0
    assert "self_test" not in json.loads(capsys.readouterr().out)
    assert calls == [], "loading weights is not what a status report does unprompted"

    assert main(["documents", "--self-test", "--config", str(config)]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert calls == [("nomic-embed-text-v1.5", tmp_path / "data")]
    assert payload["self_test"]["code"] == "ok"

    monkeypatch.setattr(
        "maximus.rag.documents_self_test",
        lambda **kwargs: {"ok": False, "code": "embed:unavailable", "detail": "no onnxruntime.dll"},
    )
    assert main(["documents", "--self-test", "--config", str(config)]) == 1
    assert "onnxruntime" in json.loads(capsys.readouterr().out)["self_test"]["detail"]


# --- the dialog doors (ADR-195) -------------------------------------------------------------------


def test_the_picker_report_answers_which_dialog_doors_this_build_carries(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: Any
) -> None:
    """``picker`` answers "can this build open a native dialog" without opening one.

    ADR-195: the person's fresh VM pressed browse and got the door's own refusal sentence, and
    the reason was a packaging ``excludes`` line that outvotes the import graph — so "the module
    imports cleanly" was never the claim a bundle owed. This report is the cheap half of the
    answer: the import door's state and nothing more. NO Tk root is created here, because a
    status report that instantiates the toolkit it is only being asked about is the side effect
    the documents report's own law forbids. The exit code is the presence answer, the documents
    payload-answer shape restated.
    """
    monkeypatch.setenv("MAXIMUS_DATA_DIR", str(tmp_path / "data"))

    assert main(["picker"]) == 0
    payload = json.loads(capsys.readouterr().out)
    # This venv answers True — measured 2026-11-11, Tk 8.6 importable — and the state this pin
    # keeps honest is the other answer: an interpreter without Tk says False and exits 1, which
    # is what every installed bundle said on the sidecar's own door until the excludes line came
    # off (and nothing anywhere in the build ever asked the sidecar that question).
    assert payload["tkinter"] is True
    assert "self_test" not in payload, "a status report creates no Tk root unprompted"


def test_the_picker_self_test_is_the_exit_code_a_build_reads(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: Any
) -> None:
    """The flag reaches the door, and a build that cannot make a Tk root is a failed build.

    Wiring only, patched at the door module per the fake-tier law (``ospick``'s own attribute,
    the way ``fake_dialog`` patches ``pick_directory``): what is under test is that ``--self-test``
    asks for the section, that plain ``picker`` never does, and that ``ok: false`` becomes the
    non-zero exit ``scripts/package.ps1`` treats as "this bundle may not exist". The fake failure
    is ``tk:root`` with an ``init.tcl`` detail on purpose — a bundle that collects the DLLs but
    not the Tcl/Tk script library imports cleanly and dies exactly there, which is the shape this
    command exists to catch.
    """
    monkeypatch.setenv("MAXIMUS_DATA_DIR", str(tmp_path / "data"))
    calls: list[int] = []

    def fake() -> dict[str, Any]:
        calls.append(1)
        return {
            "ok": True,
            "code": "ok",
            "tkinter_version": 8.6,
            "folder_dialog": True,
            "save_dialog": True,
        }

    monkeypatch.setattr("maximus.ospick.picker_self_test", fake)
    assert main(["picker"]) == 0
    assert "self_test" not in json.loads(capsys.readouterr().out)
    assert calls == [], "no window, no root: a status report asks the door, it does not knock"

    assert main(["picker", "--self-test"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert calls == [1]
    assert payload["self_test"]["code"] == "ok"

    monkeypatch.setattr(
        "maximus.ospick.picker_self_test",
        lambda: {
            "ok": False,
            "code": "tk:root",
            "detail": "TclError: Can't find a usable init.tcl",
        },
    )
    assert main(["picker", "--self-test"]) == 1
    assert "init.tcl" in json.loads(capsys.readouterr().out)["self_test"]["detail"]


def test_the_real_picker_self_test_makes_a_withdrawn_root_and_shows_nothing() -> None:
    """The one honest witness of the packaging fix, run against this machine's interpreter.

    The two pins above pin the wiring; this pin is the fix's claim itself: a root CAN be
    created, both dialog callables answer, and the root is destroyed before the call returns —
    no dialog, no window, nothing left behind. No skip: an interpreter without Tk fails this
    pin on purpose, because that is exactly the state ``picker --self-test`` now refuses to let
    a bundle ship in, and a skipped pin on the machine that builds the bundles is the hole this
    row is closing.
    """
    from maximus import ospick

    report = ospick.picker_self_test()
    assert report["ok"] is True, report
    assert report["code"] == "ok"
    assert report["folder_dialog"] is True
    assert report["save_dialog"] is True
    assert report["tkinter_version"] >= 8
    assert ospick.tk_present() is True


def test_self_test_is_refused_on_a_command_that_cannot_use_it(capsys: Any) -> None:
    """Same rule as ``--load-model``: a flag a command ignores is a configuration lie."""
    assert main(["voice", "--self-test"]) == 2
    assert "--self-test" in capsys.readouterr().err
