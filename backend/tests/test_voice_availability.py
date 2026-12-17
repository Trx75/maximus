"""The availability probe's answers about the HTTP speech engines.

The probe suite for the local machine lives in ``tests/test_voice.py``; this file holds the
half that appeared with the HTTP engines, where the probe has nothing local to ask and can
only report what the configuration named. The machine described here is deliberately the
other kind: a shell and ffmpeg present, no SAPI voices, no installed recogniser — a machine
whose speech both lives on another host, which is exactly the case where "no voices found"
used to mean "no speech output" and must stop meaning it.
"""

from __future__ import annotations

from typing import Any

import pytest

from maximus.voice import availability as availability_module
from maximus.voice.availability import probe

POWERSHELL = r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe"
FFMPEG = r"C:\Program Files (x86)\ffmpeg\bin\ffmpeg.exe"
DEVICE = "Microphone (USB 2.0 Camera)"
ADDRESS = "http://127.0.0.1:8880/v1"


def _fake_run_probe(_shell: str, script: str, _args: tuple[str, ...]) -> dict[str, Any]:
    """The hosts of a machine with nothing speech-related installed."""
    if script == "tts-host.ps1":
        return {"ok": False, "code": "no_voice"}
    if script == "asr-host.ps1":
        return {"ok": False, "code": "no_recognizer"}
    return {
        "ok": True,
        "default": DEVICE,
        "role": "console",
        "endpoints": [DEVICE],
    }


@pytest.fixture
def http_only_machine(monkeypatch: pytest.MonkeyPatch) -> None:
    """Patch the probe's seams at the same places ``tests/test_voice.py`` patches its machine."""
    monkeypatch.setattr(availability_module, "find_shell", lambda _path: POWERSHELL)
    monkeypatch.setattr(availability_module, "find_ffmpeg", lambda _path: FFMPEG)
    monkeypatch.setattr(
        availability_module, "list_devices", lambda _ffmpeg: ((DEVICE,), None)
    )
    monkeypatch.setattr(availability_module, "_run_probe", _fake_run_probe)
    monkeypatch.setattr(availability_module, "package_present", lambda: False)
    monkeypatch.setattr(availability_module, "shipped_models_dir", lambda: None)


def test_an_http_speaker_is_advertised_on_a_machine_with_no_local_voices(
    http_only_machine: None,
) -> None:
    report = probe(
        tts_engine="openai",
        tts_base_url=ADDRESS,
        tts_model="tts-1",
        asr_engine="none",
    )

    assert report.tts_engine == "openai:tts-1"
    assert report.tts_ok is True
    assert "voice.tts" in report.capabilities()
    # The local enumerations stay honest: an HTTP engine's voice names cannot be enumerated
    # without spending a request, so a picker built from this report offers nothing it cannot
    # prove — rather than a list of model voices written into a file.
    assert report.voices == ()
    assert report.spoken_languages() == ()
    assert not any("no speech voices" in problem for problem in report.problems)


def test_an_http_speaker_without_an_address_is_not_advertised(http_only_machine: None) -> None:
    report = probe(tts_engine="openai", tts_base_url="", asr_engine="none")

    assert report.tts_engine is None
    assert report.tts_ok is False
    assert "voice.tts" not in report.capabilities()
    assert any("[voice].tts_base_url" in problem for problem in report.problems)


def test_speech_output_switched_off_is_advertised_as_off(http_only_machine: None) -> None:
    report = probe(tts_engine="none", tts_base_url=ADDRESS, asr_engine="none")

    assert report.tts_engine is None
    assert report.tts_ok is False
    assert "voice.tts" not in report.capabilities()
    assert any('tts_engine = "none"' in problem for problem in report.problems)


def test_an_http_recogniser_is_named_by_its_model(http_only_machine: None) -> None:
    report = probe(asr_engine="openai", asr_base_url=ADDRESS, tts_engine="none")

    assert report.asr_engine == "openai:whisper-1"
    assert report.asr_candidates == ("openai:whisper-1",)
    assert report.asr_ok is True
    assert "voice.asr" in report.capabilities()
    # Nothing local named a language, and an HTTP endpoint has no machine language either.
    assert report.asr_language is None


def test_an_http_recogniser_without_an_address_is_a_problem_not_an_engine(
    http_only_machine: None,
) -> None:
    report = probe(asr_engine="openai", asr_base_url="", tts_engine="none")

    assert report.asr_engine is None
    assert report.asr_ok is False
    assert "voice.asr" not in report.capabilities()
    assert any("[voice].asr_base_url" in problem for problem in report.problems)


def test_the_default_probe_still_answers_for_the_local_machine(http_only_machine: None) -> None:
    """Every new keyword argument defaults to the old question, so old callers get old answers."""
    report = probe()

    assert report.tts_engine is None
    assert report.tts_ok is False
    assert any("no speech voices" in problem for problem in report.problems)
    assert any("no speech recogniser" in problem for problem in report.problems)
