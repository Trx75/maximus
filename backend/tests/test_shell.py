"""A shell the model can ask for, and the two ways it can be run (ADR-034).

What this file pins down is the set of claims the shell feature makes, because every one of
them was measured before it was written and most of them are the opposite of what a first
attempt produced:

* the executable is **found**, not assumed — and a configured path that is not a file is
  reported with the path in the message rather than swapped for whichever shell is there;
* a multi-line command actually runs. ``-Command -`` read a multi-line block line by line,
  produced *nothing at all* and exited 0 — a silent no-op wearing a success, which is the
  failure mode ``-EncodedCommand`` exists to avoid;
* the exit code is the program's and not the shell's. Measured in both shells:
  ``cmd /c exit 3`` left the shell reporting **1**;
* a visible console and a captured pipe are mutually exclusive for the same stream. Attaching
  a pipe to a ``CREATE_NEW_CONSOLE`` child sent its output to the parent and left the window
  empty, so head mode captures from the other side, through the shell's own ``Tee-Object``;
* when its error stream is a pipe, PowerShell **serialises** it instead of rendering it —
  ``#< CLIXML`` and an ``<Objs>`` document with the message spelled in ``_x000D_`` escapes — and
  the marker and the document do not arrive together, so the reading side has to undo it and keep
  the stdout that landed in between (measured 2026-10-16; the same command used to be reported
  with exit 1 hidden and exit 0 visible, which is what the shared exit rule now prevents);
* a command the shell **cannot parse** is reported with the parser's own sentence in both modes.
  Measured the same day: ``cmd /c echo oops 1>&2`` reached the model as 135 characters hidden and
  as an empty string in a window, exit 1 both times — the command text is embedded in the wrapper
  script, so a parse error in it takes the wrapper down with it, handler and capture file included;
* the output bound is stated *inside* the text the model reads, so a cut-off tail is never
  mistaken for the end of a list;
* and a command is refused before anything runs unless the permission table names it — the
  effect is ``code-execution``, whose default is deny, so the capability and the permission
  are two separate switches and both have to be thrown on purpose.

The process-spawning tests use whatever shell this machine has, discovered the same way the
service discovers it at startup, and skip with the reason if there is none.
"""

from __future__ import annotations

import asyncio
import base64
import json
import re
import subprocess
import sys
import threading
import tracemalloc
from io import StringIO
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from maximus.__main__ import _build_settings, _build_tools
from maximus.agent.builtins import SHELL_RUN_SCHEMA, shell_tool
from maximus.agent.runtime import TurnRuntime
from maximus.agent.tools import ToolRunner
from maximus.browser import BrowserProbe, BrowserSession
from maximus.clock import AppClock
from maximus.config import AppConfig, ShellConfig, load_config
from maximus.delegation.service import DelegationService
from maximus.events import Payload
from maximus.llm.registry import ProviderHandle
from maximus.llm.types import ToolCall
from maximus.mcp.client import McpHub, ToolResult
from maximus.mcp.discovery import DiscoveryReport
from maximus.mcp.registry import ToolRegistry
from maximus.permissions.approvals import ApprovalLedger
from maximus.permissions.approvals import Decision as Answer
from maximus.permissions.policy import Policy
from maximus.server.app import create_app
from maximus.server.bus import EventBus
from maximus.settings import SettingsService, generation_params
from maximus.shell.service import (
    CLIXML_MARKER,
    PIPE_CHUNK_CHARS,
    ShellResult,
    ShellService,
    decode_clixml,
    drain_pipe,
    find_shell,
    head_script,
    headless_script,
    parse_check_script,
    parse_error,
    read_capture,
    strip_ansi,
)
from maximus.skills import SkillsService, SkillStore
from tests.conftest import FakeProvider

SHELL_TOOL = "maximus_shell_run"
TOKEN = "0123456789abcdef0123456789abcdef0123456789abcdef"

#: Discovered once, by the same call the service makes at startup. Every test that spawns a
#: process carries the mark below, so a machine without a PowerShell reports a skip naming what
#: was looked for rather than a failure that reads like a bug in this build.
SHELL, SHELL_PROBLEM = find_shell()
needs_shell = pytest.mark.skipif(SHELL is None, reason=f"no shell on this machine: {SHELL_PROBLEM}")


def service_at(tmp_path: Path, **overrides: Any) -> ShellService:
    """A service over a temporary data directory, with the config fields a test cares about."""
    return ShellService(ShellConfig(**overrides), data_dir=tmp_path)


# ------------------------------------------------------------------------ discovery


def test_the_shell_on_this_machine_is_found_and_named():
    """The capability is offered because this machine has it, not because a file said so."""
    shell, problem = find_shell()
    assert problem == ""
    assert shell is not None and Path(shell).is_file()


def test_a_configured_path_that_is_not_a_file_is_reported_with_the_path_in_it(tmp_path: Path):
    """Silently switching shells would move the ground under the model's commands.

    A typo in ``shell_path`` has to cost a message naming the typo, not a different shell whose
    syntax differs in ways the model was never told about.
    """
    missing = tmp_path / "pwsh7.exe"
    shell, problem = find_shell(str(missing))
    assert shell is None
    assert str(missing) in problem


def test_a_configured_path_that_exists_is_used_verbatim():
    """Any real file is accepted — this build does not second-guess what a shell is.

    ``sys.executable`` stands in for a file that certainly exists, and it is never run here,
    only resolved: what is under test is the acceptance rule, not the interpreter.
    """
    shell, problem = find_shell(sys.executable)
    assert shell == sys.executable and problem == ""


def test_the_fallback_is_the_powershell_that_ships_with_windows(tmp_path: Path, monkeypatch):
    """A PATH that cannot see either name is a broken PATH, not a machine with no shell.

    The planted file under a fake ``%SystemRoot%`` is what makes this testable anywhere: the
    assertion is about where the fallback looks, not about what this install has.
    """
    planted = tmp_path / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    planted.parent.mkdir(parents=True)
    planted.write_bytes(b"")
    empty = tmp_path / "empty-path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.setenv("SystemRoot", str(tmp_path))

    shell, problem = find_shell()
    assert shell == str(planted)
    assert problem == ""


def test_a_shell_that_cannot_be_found_says_where_it_looked(tmp_path: Path, monkeypatch):
    """The refusal has to be actionable: which names, and which directory."""
    empty = tmp_path / "empty-path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.setenv("SystemRoot", str(tmp_path / "nowhere"))

    shell, problem = find_shell()
    assert shell is None
    assert "pwsh" in problem and "powershell" in problem
    assert "SystemRoot" in problem


# -------------------------------------------------------------------------- scripts


def test_both_scripts_switch_the_console_to_utf8_before_anything_else():
    """Measured: Windows PowerShell 5.1 printed a French failure as ``acc�s`` through a pipe.

    The same message decoded cleanly — ``caractère``, ``café`` — once the console encoding was
    set, so the preamble is part of the contract and not a nicety: without it the model reads
    mojibake and repeats it back as though the user had typed it.
    """
    for script in (headless_script("Write-Output 'x'"), head_script("Write-Output 'x'")):
        assert script.startswith("[Console]::OutputEncoding=[System.Text.Encoding]::UTF8")
        assert "$ProgressPreference='SilentlyContinue'" in script


def test_the_capture_path_travels_as_an_environment_variable():
    """A data directory containing a quote must not be able to rewrite the script.

    Interpolating the path into the script is the obvious way to write this, and it is a
    quoting bug waiting for a user profile with an apostrophe in it.
    """
    script = head_script("Get-ChildItem")
    assert "$env:MAXIMUS_SHELL_CAPTURE" in script
    assert "Tee-Object" in script
    assert "& {" in script


def test_escape_sequences_are_removed_and_text_is_not():
    """Measured output of ``Write-Error`` in a pipe, colour and all.

    ``$PSStyle.OutputRendering = 'PlainText'`` was tried first and did not stop it, so the
    codes come off here rather than being asked of the shell.
    """
    assert strip_ansi("\x1b[31;1mWrite-Error: \x1b[31;1mbad\x1b[0m") == "Write-Error: bad"


#: Captured verbatim from ``pwsh -EncodedCommand`` on 2026-10-16 — stdout and stderr merged into
#: one pipe — for ``Write-Output 'first'`` / ``Get-ChildItem C:\definitely-not-here`` /
#: ``Write-Output 'last'``. Every byte of it is what the model would otherwise have been handed.
#: Note where ``last`` sits: PowerShell wrote the marker, the command printed again, and the
#: serialised document arrived only afterwards. Wrapped across lines for the line-length rule and
#: nothing else: the concatenation was checked to reproduce the 833 captured bytes exactly.
CLIXML_CAPTURE = (
    "first\n"
    "#< CLIXML\n"
    "last\n"
    "<Objs Version=\"1.1.0.1\" "
    "xmlns=\"http://schemas.microsoft.com/powershell/2004/04\"><S "
    "S=\"Error\">_x001B_[31;1mGet-ChildItem: _x001B_[0m_x000D__x000A_</S><S "
    "S=\"Error\">_x001B_[31;1m_x001B_[36;1mLine |_x001B_[0m_x000D__x000A_</S><S"
    " S=\"Error\">_x001B_[31;1m_x001B_[36;1m_x001B_[36;1m   4 | _x001B_[0m "
    "_x001B_[36;1mGet-ChildItem C:\\definitely-not-"
    "here_x001B_[0m_x000D__x000A_</S><S S=\"Error\">_x001B_[31;1m_x001B_[36;1m_"
    "x001B_[36;1m_x001B_[0m_x001B_[36;1m_x001B_[0m_x001B_[36;1m     | "
    "_x001B_[31;1m "
    "~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~_x001B_[0m_x000D__x000A_</S><S S=\"Er"
    "ror\">_x001B_[31;1m_x001B_[36;1m_x001B_[36;1m_x001B_[0m_x001B_[36;1m_x001"
    "B_[0m_x001B_[36;1m_x001B_[31;1m_x001B_[31;1m_x001B_[36;1m     | "
    "_x001B_[31;1mCannot find path 'C:\\definitely-not-here' because it does "
    "not exist._x001B_[0m_x000D__x000A_</S></Objs>"
)


def test_a_serialised_error_stream_becomes_the_sentence_the_console_would_have_shown():
    """The whole point of the decoder, measured against the capture above rather than a made-up one.

    The colour codes are still there inside the escapes — ``_x001B_[31;1m`` — which is why the
    decode happens *before* ``strip_ansi`` and not after it.
    """
    # The literal is the capture, not a paraphrase of it: 833 is what the shell wrote.
    assert len(CLIXML_CAPTURE) == 833
    decoded = strip_ansi(decode_clixml(CLIXML_CAPTURE)).replace("\r\n", "\n").strip()
    assert CLIXML_MARKER not in decoded
    assert "<Objs" not in decoded and "</Objs>" not in decoded
    assert "_x001B_" not in decoded and "_x000D_" not in decoded
    assert "Cannot find path 'C:\\definitely-not-here' because it does not exist." in decoded
    # The stdout that landed between the marker and its document is not collateral damage: an
    # earlier version of the decoder threw that middle piece away, deleting a printed line.
    assert decoded.splitlines()[0] == "first"
    assert decoded.splitlines()[1] == "last"
    # Each serialised line carries its own newline, so a naive rejoin puts a blank line between
    # every line of one error and the model reads it as several separate failures.
    assert "\n\n" not in decoded


def test_text_that_is_not_a_serialised_error_stream_is_left_exactly_as_it_arrived():
    assert decode_clixml("plain\noutput\n") == "plain\noutput\n"


def test_a_half_written_error_stream_is_passed_through_rather_than_dropped():
    """A command stopped mid-write leaves a marker and a document that never closed.

    Deleting the error is the one way to make a failed command look like it succeeded, so the
    unreadable remainder goes to the model as it stands.
    """
    half = f"first\n{CLIXML_MARKER}\nlast\n<Objs Version=\"1.1.0.1\"><S S=\"Error\">cut off"
    decoded = decode_clixml(half)
    assert "first" in decoded and "last" in decoded and "cut off" in decoded


def test_both_scripts_count_failures_the_same_way():
    """Measured 2026-10-16: one ``Write-Error`` exited **1** hidden and **0** visible.

    In head mode the last thing in the pipeline was ``Tee-Object``, and its success is what the
    shell reported. A switch about whether a window is visible must not be able to change whether
    a command failed, so both scripts carry the same counters and the same exit rule.
    """
    for script in (headless_script("Write-Error 'x'"), head_script("Write-Error 'x'")):
        assert "$maximusThrew = $false" in script
        assert "$maximusErrors = $Error.Count" in script
        assert "if ($maximusThrew -or $Error.Count -gt $maximusErrors) { exit 1 }" in script
        assert "if ($null -ne $LASTEXITCODE) { exit $LASTEXITCODE }" in script


def test_a_visible_command_keeps_a_terminating_error_inside_its_own_handler():
    """``throw`` aborts the pipeline before ``Tee-Object`` writes anything.

    Measured: the capture file was never created, so head mode reported exit 1 with an empty
    string — a command that failed and said nothing at all. The handler appends with the **same**
    cmdlet, because 5.1's ``Tee-Object`` writes UTF-16LE and a second writer in another encoding
    would garble the tail of a file ``read_capture`` decodes from its first bytes.
    """
    script = head_script("throw 'boom'")
    assert "try {" in script and "} catch {" in script
    assert "Tee-Object -FilePath $env:MAXIMUS_SHELL_CAPTURE -Append" in script


def test_the_capture_file_is_decoded_from_what_it_is_not_what_was_hoped_for(tmp_path: Path):
    """PowerShell 7's ``Tee-Object`` writes UTF-8; Windows PowerShell 5.1's writes UTF-16LE.

    Two shells, two encodings, one reader. A missing file is a command that printed nothing —
    measured, the file is never created in that case — and not a failure.
    """
    utf16 = tmp_path / "u16.txt"
    utf16.write_bytes("one\ntwo".encode("utf-16"))
    assert read_capture(utf16, max_bytes=1_000) == ("one\ntwo", False)

    utf8 = tmp_path / "u8.txt"
    utf8.write_text("café", encoding="utf-8")
    assert read_capture(utf8, max_bytes=1_000) == ("café", False)

    assert read_capture(tmp_path / "never-created.txt", max_bytes=1_000) == ("", False)

    big = tmp_path / "big.txt"
    big.write_text("x" * 100, encoding="utf-8")
    text, over = read_capture(big, max_bytes=10)
    assert over is True and text == "x" * 10


def test_the_capture_file_is_not_read_past_the_bound_it_was_given(tmp_path: Path):
    """Reading a prefix means reading a prefix, and not the whole file in order to cut it down.

    The visible path's text comes off a file the shell wrote for itself, and that file holds
    whatever the command printed — a command can print gigabytes. ``read_bytes`` took all of it to
    keep ten characters, which is the same unbounded buffer the hidden path had. Measured here
    instead of argued: the peak allocation across the call stays two orders of magnitude under the
    size of the file.
    """
    big = tmp_path / "big.txt"
    big.write_text("y" * 4_000_000, encoding="utf-8")

    tracemalloc.start()
    try:
        text, over = read_capture(big, max_bytes=10)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert over is True and text == "y" * 10
    assert peak < 100_000, f"a 10-byte read of a 4 MB file peaked at {peak} bytes"


def test_a_pipe_is_read_to_the_end_and_only_its_prefix_is_kept():
    """The bound sits on what is *kept*; the count runs over what was *read*.

    The hidden path used to hand the whole pipe to ``proc.communicate()`` and cut the text
    afterwards, so the cap bounded what the model read and nothing bounded what the backend held.
    Both halves of the replacement are pinned here: the buffer stops at the bound, and the number
    the truncation sentence quotes is still the length of the whole output.
    """
    payload = "".join(f"line {n} padding padding\n" for n in range(120_000))
    kept, total = drain_pipe(StringIO(payload), max_chars=1_000)

    assert kept == payload[:1_000] and len(kept) == 1_000
    assert total == len(payload) > 1_000


def test_a_pipe_that_fails_halfway_backs_what_it_had_already_read():
    class HalfThenBroken:
        def __init__(self) -> None:
            self.reads = 0

        def read(self, size: int) -> str:
            self.reads += 1
            if self.reads == 1:
                return "x" * PIPE_CHUNK_CHARS
            raise OSError("the pipe went away")

    kept, total = drain_pipe(HalfThenBroken(), max_chars=100)  # type: ignore[arg-type]
    assert kept == "x" * 100
    assert total == PIPE_CHUNK_CHARS, "the discarded part still counts toward what was printed"


# ----------------------------------------------------------------------- the surface


def test_the_default_working_directory_is_created_under_the_data_dir(tmp_path: Path):
    service = service_at(tmp_path)
    assert service.cwd == str(tmp_path / "workspace")
    assert (tmp_path / "workspace").is_dir()


def test_a_working_directory_that_is_not_there_is_reported_rather_than_created(tmp_path: Path):
    """A typo in a restart-required field should cost a warning, not a directory tree.

    Creating whatever the user typed would also be how a stray ``C:/user/projects`` becomes a tree
    at the root of a drive, built by a process that has no business building it.
    """
    missing = tmp_path / "typo-dir"
    service = service_at(tmp_path, cwd=str(missing))
    assert not missing.exists()
    assert service.cwd == str(tmp_path)
    assert any("typo-dir" in problem for problem in service.status().problems)


@needs_shell
def test_the_status_frame_names_the_shell_and_its_bounds(tmp_path: Path):
    service = service_at(
        tmp_path, enabled=True, headless=False, timeout_s=12.5, max_output_chars=500
    )
    status = service.status()
    assert status.available is True and status.enabled is True
    assert status.headless is False
    assert status.timeout_s == 12.5
    assert status.max_output_chars == 500
    assert status.running == 0
    # A name and not a path: the chip says which shell will run without putting the machine's
    # directory layout on screen.
    assert status.shell is not None
    assert "\\" not in status.shell and "/" not in status.shell


def test_a_shell_that_was_asked_for_and_not_found_reports_instead_of_running(tmp_path: Path):
    """``enabled`` is a request; ``available`` is the machine's answer to it.

    The service still gets built, the frame still goes out with the reason in ``problems``, and
    a command asked for then produces a refusal naming what was looked for. Nothing here
    invents a result.
    """
    service = ShellService(
        ShellConfig(enabled=True, shell_path=str(tmp_path / "nope.exe")), data_dir=tmp_path
    )
    assert service.available is False
    assert any("nope.exe" in problem for problem in service.status().problems)

    result = service.run_sync("Write-Output 'should never run'")
    assert result.ok is False and result.exit_code is None
    assert "nope.exe" in result.problem
    assert result.output == ""


# ---------------------------------------------------------------------- execution


@needs_shell
def test_a_hidden_command_runs_and_its_output_comes_back(tmp_path: Path):
    result = service_at(tmp_path).run_sync("Write-Output 'one'")
    assert result.ok, result.output
    assert result.exit_code == 0
    assert result.output == "one"
    assert result.headless is True
    assert result.duration_ms > 0


@needs_shell
def test_a_hidden_command_keeps_what_a_native_program_wrote_to_stderr(tmp_path: Path):
    """``stderr=STDOUT`` is the whole of the capture rule for headless mode, and it works."""
    result = service_at(tmp_path).run_sync('cmd /c "echo native-err 1>&2"')
    assert "native-err" in result.output


@needs_shell
def test_the_exit_code_is_the_programs_and_not_the_shells(tmp_path: Path):
    """Measured in both shells: without the ``$LASTEXITCODE`` suffix, ``cmd /c exit 3`` left
    the shell reporting **1**. A model reading that 1 would chase a failure that never happened.
    """
    result = service_at(tmp_path).run_sync("cmd /c exit 3")
    assert result.exit_code == 3
    assert result.ok is False


@needs_shell
def test_a_multiline_block_actually_runs(tmp_path: Path):
    """The bug this exists to avoid produced no output and exit code 0.

    ``-Command -`` executed the script line by line as it read it, so a multi-line ``if`` block
    was a sequence of incomplete statements: nothing ran, nothing was reported, and the turn was
    told the command succeeded.
    """
    result = service_at(tmp_path).run_sync(
        "if ($true) {\n  Write-Output 'branch-a'\n  Write-Output 'branch-b'\n}"
    )
    assert result.ok, result.output
    assert result.output == "branch-a\nbranch-b"


@needs_shell
def test_accents_and_quotes_survive_the_layer_between_the_two_processes(tmp_path: Path):
    """The command is handed over as base64 UTF-16LE, so there is no quoting layer to get wrong.

    The PowerShell spelling is deliberate: a doubled apostrophe inside a single-quoted string,
    which is what a model writing PowerShell will produce.
    """
    result = service_at(tmp_path).run_sync("Write-Output 'café l''été'")
    assert result.output == "café l'été"


@needs_shell
def test_colour_codes_do_not_reach_the_model(tmp_path: Path):
    """Strengthened 2026-10-16: this test passed while the output was serialised garbage.

    ``"\x1b[" not in output`` was satisfied by the CLIXML form, in which the escape is spelled
    ``_x001B_`` — the assertion that mattered was the one nobody had written. A test that a bug
    passes is worse than no test, because it is read as evidence.
    """
    result = service_at(tmp_path).run_sync("Write-Error 'bad'")
    assert "\x1b[" not in result.output
    assert CLIXML_MARKER not in result.output
    assert "<Objs" not in result.output and "_x001B_" not in result.output
    assert "bad" in result.output
    assert result.exit_code == 1


@needs_shell
def test_a_terminating_error_is_reported_in_both_visibility_modes(tmp_path: Path):
    """The other hole: head mode exited 1 and handed over nothing to read.

    Both modes now have to produce a sentence, because "it failed" with no reason is a model
    retrying the same command and blaming the machine for it.
    """
    for headless in (True, False):
        result = service_at(tmp_path, headless=headless).run_sync("throw 'boom'")
        assert result.exit_code == 1, (headless, result.exit_code)
        assert "boom" in result.output, (headless, result.output)


@needs_shell
def test_a_command_the_shell_cannot_parse_says_so_in_both_visibility_modes(tmp_path: Path):
    """The last place a window and a pipe disagreed, found by running one command both ways.

    ``1>&2`` is reserved for future use in both shells, so this is a command that cannot be parsed
    at all — and a command that cannot be parsed never runs. The file it would have written is the
    proof of that, and the reason the report is allowed to say "never run" rather than hedge.
    """
    marker = tmp_path / "never-created.txt"
    command = f"Set-Content -Path '{marker}' -Value 'ran'\ncmd /c echo oops 1>&2"
    for headless in (True, False):
        result = service_at(tmp_path, headless=headless).run_sync(command)
        assert result.exit_code not in (0, None), (headless, result.exit_code)
        assert "1>&2" in result.output, (headless, result.output)
        assert not marker.exists(), (headless, "a command the shell could not parse ran anyway")


@needs_shell
def test_the_parse_check_stays_quiet_about_everything_that_is_not_a_syntax_error():
    """A diagnosis is only worth having if it is wrong about nothing else.

    Measured on this machine's ``pwsh`` and on Windows PowerShell 5.1: a runtime failure, a native
    program's non-zero exit, a multi-line block and a here-string all parse cleanly, and the check
    answers with an empty string for every one of them.
    """
    shell, problem = find_shell()
    assert shell is not None, problem
    for command in (
        "Get-Date",
        "Get-ChildItem C:\\definitely-not-here",
        "cmd /c exit 3",
        "if ($true) {\n  'yes'\n}",
        "@'\nliteral $stuff\n'@",
    ):
        assert parse_error(command, shell) == "", command


def test_the_parse_check_carries_the_command_as_base64_and_not_as_text():
    """No quoting layer, in either direction.

    The command goes in as base64 UTF-16LE, so an apostrophe inside it cannot close a string in the
    check's own script. The parser's answer comes back as base64 UTF-8 for the other half of the
    same reason: a plain string through a pipe loses its accents on Windows PowerShell 5.1.
    Measured — ``Au caract`` and a replacement character, where the base64 form decodes to
    ``Au caractère``.
    """
    command = "Write-Output 'it''s got quotes'"
    script = parse_check_script(command)
    assert "Write-Output" not in script
    payload = re.search(r"FromBase64String\('([A-Za-z0-9+/=]+)'\)", script)
    assert payload is not None, script
    assert base64.b64decode(payload.group(1)).decode("utf-16-le") == command


@needs_shell
def test_the_two_modes_report_the_same_exit_code_for_the_same_command(tmp_path: Path):
    """One switch about whether a window is visible; nothing else about the command may move.

    Measured before the fix: ``Write-Error 'bad'`` exited 1 through a pipe and 0 through a
    console, so the model's read of whether something had gone wrong depended on a UI toggle.
    """
    for command in ("Write-Error 'bad'", "cmd /c exit 3", "Write-Output 'fine'"):
        hidden = service_at(tmp_path, headless=True).run_sync(command)
        visible = service_at(tmp_path, headless=False).run_sync(command)
        assert hidden.exit_code == visible.exit_code, (command, hidden.exit_code, visible.exit_code)
        assert hidden.ok is visible.ok, command


@needs_shell
def test_what_a_command_printed_after_it_failed_is_still_there(tmp_path: Path):
    """The interleaving the decoder has to preserve, run through the real shell.

    ``last`` arrives between the CLIXML marker and its document. Dropping the middle piece — what
    an earlier decoder did — lost a line the command had really printed.
    """
    result = service_at(tmp_path).run_sync(
        "Write-Output 'first'\nGet-ChildItem C:\\definitely-not-here\nWrite-Output 'last'"
    )
    assert result.exit_code == 1
    assert CLIXML_MARKER not in result.output
    assert "first" in result.output and "last" in result.output
    assert "Cannot find path" in result.output


@needs_shell
def test_a_command_that_overruns_its_time_is_stopped_and_says_so(tmp_path: Path):
    """The bound is real, the stop is reported, and what printed first is still readable.

    The wording of ``problem`` matters: it says the command was stopped, which is a different
    fact from "it failed", and a model that conflates the two retries the same long command and
    blames the machine.
    """
    service = service_at(tmp_path, timeout_s=1.0)
    result = service.run_sync("Write-Output 'before'; Start-Sleep -Seconds 30")
    assert result.timed_out is True
    assert result.ok is False
    assert "stopped after 1 s" in result.problem
    assert "before" in result.output


@needs_shell
async def test_a_command_in_flight_can_be_stopped_from_outside_itself(tmp_path: Path):
    """A turn that is stopped has to take its command with it.

    ``run`` waits on a worker thread, and asyncio gives up on the *await*, not on the thread —
    so a cancelled turn leaves the PowerShell it started running on this machine with nobody
    responsible for it. That is what the tracked-process handle is for, and this measures it:
    the command really dies, the await comes back, and the result says who stopped it rather
    than handing back a bare non-zero exit code.
    """
    service = service_at(tmp_path, timeout_s=60.0)
    task = asyncio.create_task(
        service.run("Write-Output 'before'; Start-Sleep -Seconds 30")
    )
    # The process is registered inside the worker thread, so wait for the fact the stop needs
    # rather than for a sleep nobody measured. And the fact it needs is the *handle*, not the
    # counter: ``run`` raises ``running`` the moment it is entered, hundreds of milliseconds
    # before the worker thread has a process to register. Measured on this machine on 2026-10-27,
    # waiting on the counter and calling the stop an instant later reached an empty set, reported
    # zero, and left the command running its full thirty seconds.
    registered = 0
    for _ in range(200):
        with service._proc_lock:
            registered = len(service._procs)
        if registered:
            break
        await asyncio.sleep(0.02)
    assert registered == 1, "the command never got as far as a process"
    assert service.status().running == 1, "the surface lost a command it was holding"

    assert service.stop_running("a new conversation was started") == 1
    result = await asyncio.wait_for(task, timeout=15.0)

    assert result.ok is False
    assert result.timed_out is False, "this was a stop, not a timeout"
    assert "a new conversation was started" in result.problem
    assert service.status().running == 0, "the command left the surface when it died"


@needs_shell
async def test_a_stop_asked_for_while_a_command_is_still_starting_still_reaches_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The gap between "in flight" and "has a process" is not a gap a stop falls through.

    ``run`` counts a command as in flight the moment it is entered; the handle appears only once
    the worker thread has spawned it, which on this machine is a few hundred milliseconds under
    load. Measured on 2026-10-27 with two suites running side by side: the turn was cancelled,
    ``stop_running`` found nothing in ``_procs``, reported zero, and the log line that followed
    said the command had finished on its own — exit 0 after 30 434 ms. The user had pressed stop
    and the machine kept running the command, which is the exact thing this control exists to
    prevent. The command knows when it started, so it can see the stop the moment it registers.

    The spawn is frozen rather than raced, because the window is a few hundred milliseconds wide
    and a test that hopes to land in it is a test that fails on a busy machine.
    """
    service = service_at(tmp_path, timeout_s=60.0)
    real = subprocess.Popen
    spawned = threading.Event()
    release = threading.Event()
    calls = threading.local()

    def slow_popen(*args: Any, **kwargs: Any) -> subprocess.Popen[str]:
        if getattr(calls, "n", 0) == 0:
            calls.n = 1
            spawned.set()
            release.wait(10.0)
        return real(*args, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", slow_popen)
    task = asyncio.create_task(
        service.run("Write-Output 'before'; Start-Sleep -Seconds 30")
    )
    assert await asyncio.to_thread(spawned.wait, 10.0), "the command never reached its spawn"

    # The stop arrives inside the window, and there is genuinely nothing for it to see yet.
    assert service.stop_running("a new conversation was started") == 0
    release.set()

    result = await asyncio.wait_for(task, timeout=20.0)
    assert result.ok is False
    assert result.timed_out is False, "this was a stop, not a timeout"
    assert "a new conversation was started" in result.problem, result.problem
    assert result.duration_ms < 20_000, f"the command ran its sleep anyway: {result.duration_ms} ms"
    assert service.status().running == 0


@needs_shell
async def test_a_stop_older_than_a_command_does_not_follow_it_around(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The stop belongs to the commands that were in flight when it was asked for.

    The other half of the same fix. A stop is not a mode the shell stays in: a command started
    after the stop was asked for is a new decision, and killing it because an older turn was
    cancelled once would be a shell that stops working by itself.
    """
    service = service_at(tmp_path, timeout_s=60.0)
    assert service.stop_running("a turn that was already over") == 0

    result = await asyncio.wait_for(
        asyncio.create_task(service.run("Write-Output 'still here'")), timeout=30.0
    )
    assert result.ok is True, result.problem
    assert "still here" in result.output


@needs_shell
async def test_stopping_when_nothing_is_running_says_so_rather_than_inventing_one(tmp_path: Path):
    service = service_at(tmp_path)
    assert service.stop_running("a new conversation was started") == 0


@needs_shell
def test_the_output_bound_is_stated_inside_the_text_the_model_reads(tmp_path: Path):
    """A truncated result has to say it was truncated, in the text itself.

    The model sees only what this returns. A prefix handed over silently is a model reporting
    "there are 40 files" about a directory that has four hundred.
    """
    service = service_at(tmp_path, max_output_chars=200)
    result = service.run_sync('1..200 | ForEach-Object { "line $_ padding padding padding" }')
    assert result.truncated is True
    assert result.total_chars > 200
    assert "only the first 200 are shown" in result.output
    assert result.output.startswith("line 1 ")


@needs_shell
def test_a_hidden_command_printing_past_the_bound_still_runs_to_its_own_end(tmp_path: Path):
    """The cap bounds what is kept. It must not stop the reading.

    A reader that stops at the cap leaves the child blocked writing into a full pipe, and the
    command is then reported as having run past its timeout — a wrong diagnosis of a command that
    ran fine and printed too much. So the pipe is drained to the end and the prefix is what gets
    kept, which is also what lets the sentence quote the real length instead of the kept length.
    """
    service = service_at(tmp_path, max_output_chars=200)
    result = service.run_sync("Write-Output ('x' * 6000)")

    assert result.ok, result.output
    assert result.timed_out is False, "a command that printed too much is not a command that hung"
    assert result.truncated is True
    assert result.total_chars >= 6_000, "the reader stopped at the cap instead of draining the pipe"
    assert f"the command printed {result.total_chars} characters" in result.output
    assert len(result.output) < 1_000


@needs_shell
def test_a_visible_command_opens_a_console_and_still_reports_what_it_printed(tmp_path: Path):
    """The other code path, and the one that cannot use a pipe.

    Measured: a ``CREATE_NEW_CONSOLE`` child given redirected standard handles wrote into the
    parent's stdout and left its own window empty. So nothing is redirected here, the child owns
    its console — ``[Console]::IsOutputRedirected`` reports ``False`` and ``Get-Host`` reports
    ``ConsoleHost`` — and the text comes back through the copy the script made for itself. That
    copy holds the shell's own output, a native program's stdout, and in PowerShell 7 a native
    program's stderr and PowerShell error records too.
    """
    service = service_at(tmp_path, headless=False)
    result = service.run_sync(
        "Write-Output 'visible-one'\ncmd /c echo native-two\nWrite-Error 'ps-error'"
    )
    assert result.headless is False
    assert result.ok, result.output
    assert "visible-one" in result.output
    assert "native-two" in result.output
    assert "ps-error" in result.output
    # The copy is a working file and not a record to keep: it holds whatever the user's own
    # commands printed, and that text has already gone to the model and into the log.
    assert list((tmp_path / "shell").glob("*.txt")) == []


@needs_shell
async def test_running_is_counted_on_the_surface_while_a_command_is_in_flight(tmp_path: Path):
    """``running`` is the chip's dot, so it moves with the process and not with a guess.

    The counter sits either side of the worker call, which is also what keeps a blocking
    ``Popen.wait`` off the event loop: a shell that froze the loop would freeze the turn that
    asked for it, and every other turn with it.
    """
    bus = EventBus(replay_size=64)
    subscription = bus.subscribe(replay_from=0)
    service = ShellService(ShellConfig(), data_dir=tmp_path, bus=bus)
    assert service.running == 0

    result = await service.run("Write-Output 'counted'")
    assert result.ok, result.output
    assert service.running == 0, "the counter is released even when the command succeeds"

    frames = []
    while not subscription.queue.empty():
        frames.append(subscription.queue.get_nowait())
    bus.unsubscribe(subscription)

    statuses = [frame for frame in frames if frame.type == "shell.status"]
    assert statuses, "a command in flight repaints the surface"
    assert [frame.payload["running"] for frame in statuses] == [1, 0]


# ---------------------------------------------------------------------------- gate


class _CountingShell(ShellService):
    """A shell that never spawns anything: the question is whether the handler was reached."""

    def __init__(self, data_dir: Path) -> None:
        super().__init__(ShellConfig(enabled=True), data_dir=data_dir)
        self.seen: list[str] = []

    async def run(self, command: str) -> ShellResult:
        self.seen.append(command)
        return ShellResult(
            ok=True,
            exit_code=0,
            output="stubbed, nothing was run",
            truncated=False,
            timed_out=False,
            headless=True,
            cwd=self.cwd,
            shell="stub",
            duration_ms=1,
        )


class _SilentHub(McpHub):
    """No MCP server is involved here. A call reaching this is the bug being tested for."""

    def __init__(self) -> None:
        super().__init__([])
        self.calls: list[tuple[str, str, dict[str, Any]]] = []

    async def call(self, server: str, remote_name: str, arguments: dict[str, Any]) -> ToolResult:
        self.calls.append((server, remote_name, arguments))
        return ToolResult(text="an MCP server was called; it should not have been", is_error=True)


def build_runner(
    shell: ShellService, *, policy: Policy | None = None
) -> tuple[ToolRunner, _SilentHub, ApprovalLedger, list[tuple[str, Payload]]]:
    registry = ToolRegistry()
    spec, handler = shell_tool(shell)
    assert registry.register_local([spec]) == (), "the built-in's own schema must compile"
    hub = _SilentHub()
    ledger = ApprovalLedger()
    events: list[tuple[str, Payload]] = []
    runner = ToolRunner(
        registry,
        hub,
        policy or Policy(),
        ledger,
        approval_timeout_s=5.0,
        local_tools={spec.name: handler},
    )
    return runner, hub, ledger, events


def publish_into(events: list[tuple[str, Payload]]):
    def publish(event_type: str, payload: Payload) -> None:
        events.append((event_type, payload))

    return publish


def call(arguments: dict[str, Any]) -> ToolCall:
    return ToolCall(id="call-1", name=SHELL_TOOL, arguments=arguments)


async def answer(ledger: ApprovalLedger, verdict: Answer) -> None:
    """Say "yes" or "no" a moment after the card opens, the way a person does.

    ``Answer`` is the ledger's word for it; the rule table has its own ``Decision`` with a
    ``confirm`` in it, and the two are not interchangeable.
    """
    await asyncio.sleep(0.02)
    ledger.decide("ap1", verdict)


def test_the_shell_tool_is_classified_as_what_it_is(tmp_path: Path):
    """The effect is named in a source file, and the table's default for it is deny.

    That pairing is the whole security property of this feature: offering the tool is one
    decision and permitting a command is another, and neither one is implied by the other.
    """
    spec, _ = shell_tool(_CountingShell(tmp_path))
    assert spec.name == SHELL_TOOL and spec.remote_name == "shell_run"
    assert spec.effect == "code-execution"
    assert spec.confirm_first is True
    assert "not a limit on what it can reach" in spec.confirm_reason

    decision, reason = Policy().decide(spec)
    assert decision == "deny"
    assert "explicit opt-in" in reason


def test_the_schema_takes_a_command_and_nothing_else():
    """No ``cwd``, no timeout, no shell: those are decided before the model is asked anything.

    A model that could choose the working directory could choose anywhere; a model that could
    choose the timeout could choose "no limit". Either argument would be a permission surface
    wearing a parameter.
    """
    assert set(SHELL_RUN_SCHEMA["properties"]) == {"command"}
    assert SHELL_RUN_SCHEMA["additionalProperties"] is False
    assert SHELL_RUN_SCHEMA["required"] == ["command"]


async def test_a_command_is_refused_before_anything_runs(tmp_path: Path):
    """The capability is on, the permission table says nothing, so nothing runs.

    The refusal is a result the model can read, not an exception, and the shell is never
    touched — which is the property that lets "enabled by default in this config" and "refused
    by default in that table" both be true at once. The runner says which kind of "no" this is:
    a rule table that denies is a different fact from a person who said no to a card.
    """
    shell = _CountingShell(tmp_path)
    runner, hub, _, events = build_runner(shell)
    outcome = await runner.run(
        call({"command": "Get-ChildItem"}), approval_id="ap1", publish=publish_into(events)
    )
    assert outcome.ok is False and outcome.error == "refused_by_policy"
    assert outcome.approval == "denied"
    assert shell.seen == [] and hub.calls == []
    assert "explicit opt-in" in outcome.content


async def test_a_named_command_waits_for_a_person_and_runs_only_after_they_say_yes(
    tmp_path: Path,
):
    """``[permissions].confirm = ["shell_run"]`` — the entry the shipped config ships with.

    The card is the point: a command on the user's own machine is shown to them before it runs,
    with the reason the tool carries attached to it.
    """
    shell = _CountingShell(tmp_path)
    runner, hub, ledger, events = build_runner(shell, policy=Policy(confirm=("shell_run",)))
    task = asyncio.create_task(answer(ledger, "allow"))
    outcome = await runner.run(
        call({"command": "git --version"}), approval_id="ap1", publish=publish_into(events)
    )
    await task

    assert outcome.ok is True, outcome.content
    assert shell.seen == ["git --version"]
    assert hub.calls == []
    requested = [payload for name, payload in events if name == "approval.requested"]
    assert requested, "the person at the machine is asked before anything starts"


async def test_a_command_the_schema_refuses_never_reaches_the_shell(tmp_path: Path):
    """An empty command and an unknown argument are both refused before the gate is reached."""
    shell = _CountingShell(tmp_path)
    runner, hub, _, events = build_runner(shell, policy=Policy(confirm=("shell_run",)))
    for bad in ({}, {"command": ""}, {"command": "dir", "cwd": "C:\\"}):
        outcome = await runner.run(call(bad), approval_id="ap1", publish=publish_into(events))
        assert outcome.ok is False and outcome.error == "invalid_arguments", bad
    assert shell.seen == [] and hub.calls == []


def test_the_shell_tool_is_offered_only_when_a_service_was_built(tmp_path: Path):
    """``[shell].enabled`` decides whether the model is offered a command at all.

    ``shell=None`` is the shipped default, and the tool list then has no shell in it — not a
    shell that refuses, which would be a different and noisier answer.
    """
    config = AppConfig()
    assert config.shell.enabled is False, "the shipped default is no shell capability at all"
    stack, problems = _build_tools(config, DiscoveryReport(), None, shell=None)
    assert problems == ()
    assert stack is None, "nothing configured means no tool stack, not an empty one"

    shell_config = config.shell.model_copy(update={"enabled": True})
    enabled = config.model_copy(update={"shell": shell_config})
    service = ShellService(shell_config, data_dir=tmp_path)
    stack, problems = _build_tools(enabled, DiscoveryReport(), None, shell=service)
    assert stack is not None and problems == ()
    assert [spec.name for spec in stack.registry.tools()] == [SHELL_TOOL]


def test_a_shell_that_was_enabled_but_not_found_offers_no_tool(tmp_path: Path):
    """The capability is not in this build, so the model is not told that it is.

    Offering a tool that can only ever answer "no shell was found" is a claim about the machine
    that the startup discovery already denied.
    """
    shell_config = AppConfig().shell.model_copy(update={"enabled": True})
    config = AppConfig().model_copy(update={"shell": shell_config})
    service = ShellService(
        shell_config.model_copy(update={"shell_path": str(tmp_path / "nope.exe")}),
        data_dir=tmp_path,
    )
    stack, _ = _build_tools(config, DiscoveryReport(), None, shell=service)
    assert stack is None


def test_the_entry_point_hands_the_visibility_switch_to_both_consumers(tmp_path: Path):
    """The wiring at the call site, which is the place this actually broke.

    A consumer left out of an argument list is not an error. The patch is validated, applied to
    the config, logged as changed and written to the overlay — and the process that will run the
    next command never hears about it, so the switch works in every test that hands the service
    its consumers and does nothing at all in the one process that matters. A real window measured
    that: two accepted ``shell.headless`` patches in the log, and a chip that never moved.

    ADR-035 made the same argument twice over: one switch now drives a shell console *and* a
    browser window, so both consumers have to be in that argument list. A browser consumer left
    out would fail the same way and be harder to notice, because the chip would move and the
    window would not.
    """
    config = load_config(tmp_path / "absent.toml", env={"MAXIMUS_SHELL_ENABLED": "1"})
    bus = EventBus(replay_size=64)
    subscription = bus.subscribe(replay_from=0)
    runtime = TurnRuntime(
        FakeProvider([]),
        bus,
        params=generation_params(config.llm),
        system_prompt=config.system_prompt,
        health_interval_s=config.server.health_interval_s,
    )
    shell = ShellService(config.shell, data_dir=tmp_path, bus=bus)
    browser = BrowserSession(BrowserProbe(available=False, headed=False), bus=bus)
    # A real skills service over an empty directory, not ``None``: ``_build_settings`` requires it
    # for the reason it requires ``browser`` — a consumer left out of that call is a settings patch
    # that is validated, logged, saved and never applied.
    skills = SkillsService(
        store=SkillStore(tmp_path / "skills"),
        config=config.skills,
        provider=FakeProvider([]),
        params=generation_params(config.llm),
        conversations=None,
        slot_busy=lambda: False,
        bus=bus,
    )
    settings = _build_settings(
        config,
        runtime,
        voice=None,
        stack=None,
        memory=None,
        dream=None,
        jobs=None,
        # ADR-165's night clock: absent in this fixture the way the rag layer is absent, and a
        # *required* keyword anyway — which is the whole reason this test exists. The first take of
        # it after the row landed died on exactly that: ``TypeError: _build_settings() missing 1
        # required keyword-only argument: 'documents'``.
        documents=None,
        skills=skills,
        shell=shell,
        browser=browser,
        # The third consumer of the same argument, and the one with the largest blast radius: a
        # patch to ``llm.engine`` that reached the config and the overlay but no provider handle
        # would leave the panel naming Ollama while this runtime kept asking Strata.
        provider=ProviderHandle(FakeProvider([])),
        # Required since ADR-051, and required-empty here: ``serve()`` has read the overlay and
        # folded it into the config before building anything, so the service is told what that file
        # held. This fixture starts from no file at all, which is the same thing as an empty patch.
        overlay={},
        # Required since ADR-136 for the same reason as the four above it: a settings service with
        # no clock accepts a time zone, writes it, and leaves every consumer on the old one. The
        # default clock is the machine's, which is what this test's config says as well.
        clock=AppClock(),
        # The fifth consumer, and the audit's confirmation that this fixture's law still bites
        # (A4, 2026-11-12): the [delegation] trio in LIVE_FIELDS had no consumer at all, so the
        # patch was validated, logged, saved - and never reached the worker service. A real
        # service, off as the shipped default is off; the point is that the argument is HERE.
        delegation=DelegationService(config.delegation),
        # The sixth consumer, required-empty here exactly as ``jobs`` and ``documents`` are:
        # ``jobs.queue_workers`` (ADR-202) reaches the queue engine only through this object,
        # and the argument was missing from this fixture for one corpus run — which is the
        # failure this test was written to catch, answering on its own terms.
        queue=None,
    )

    # The switch ships ON since ADR-198, so this wiring test patches it the other way. The
    # direction was never the subject — a consumer left out of the argument list is — but a
    # patch back onto the value the config already holds stops repainting the surfaces, and a
    # silent surface is exactly the failure this test hunts.
    report = settings.update({"session": {"headed": False}})

    assert report.changed == {"session.headed": False}
    assert shell.status().headless is True, "the service that runs the command adopted the patch"
    assert browser.wanted is False, "and so did the one that decides what a window looks like"
    frames = []
    while not subscription.queue.empty():
        frames.append(subscription.queue.get_nowait())
    bus.unsubscribe(subscription)
    repaints = [frame for frame in frames if frame.type == "shell.status"]
    assert [frame.payload["headless"] for frame in repaints] == [True], (
        "and the surface the chip reads moved with it"
    )
    wanted = [frame for frame in frames if frame.type == "browser.status"]
    # Two frames, and the mechanism says why: the construction's `_apply_live` adoption moves
    # the browser from its bare-probe default to the shipped visible pair (ADR-198) and that
    # move repaints — the surface is painted from launch, not only from patches — and the
    # patch's own move is the second. The shell consumer publishes on command activity, not
    # adoption, which is why only the patch's frame is in the repaint list above.
    assert [frame.payload["wanted_headed"] for frame in wanted] == [True, False], (
        "launch hands the visible default to the browser surface too, and the patch moves it back"
    )


# --------------------------------------------------------------- hello and live patch


def build_shell_client(
    tmp_path: Path, *, enabled: bool = True
) -> tuple[TestClient, SettingsService, ShellService | None]:
    """An app, a settings service and a shell service over one runtime and one bus.

    Sharing them is the test: a patch arriving on the socket has to be adopted by the process
    that answers turns, and the frame that repaints the chip has to come from the same object
    that will run the next command. The capability is switched here the way a launcher would
    switch it — through the environment — so the config, the service and the app all agree.
    """
    config = load_config(
        tmp_path / "absent.toml", env={"MAXIMUS_SHELL_ENABLED": "1" if enabled else "0"}
    )
    provider = FakeProvider([])
    bus = EventBus(replay_size=256)
    runtime = TurnRuntime(
        provider,
        bus,
        params=generation_params(config.llm),
        system_prompt=config.system_prompt,
        health_interval_s=config.server.health_interval_s,
    )
    shell = ShellService(config.shell, data_dir=tmp_path, bus=bus) if config.shell.enabled else None
    settings = SettingsService(
        config, runtime, overlay_path=tmp_path / "settings.json", shell=shell
    )
    app = create_app(
        runtime=runtime,
        bus=bus,
        provider=provider,
        token=TOKEN,
        capabilities=("chat.stream", "settings"),
        settings=settings,
        shell=shell,
    )
    return TestClient(app), settings, shell


def open_socket(client: TestClient) -> Any:
    ticket: str = client.post(
        "/api/session", headers={"Authorization": f"Bearer {TOKEN}"}
    ).json()["ticket"]
    return client.websocket_connect(f"/ws?ticket={ticket}")


def read_frames(ws: Any, wanted: tuple[str, ...], limit: int = 40) -> dict[str, dict[str, Any]]:
    """Read until every frame in ``wanted`` has arrived. Health frames may land in between.

    Both halves of one patch are read together rather than one after the other, because the
    order they arrive in is the service's business and not the test's: the surface frame is
    published from inside the settings service, and the answer frame from the socket handler
    that called it.
    """
    seen: dict[str, dict[str, Any]] = {}
    for _ in range(limit):
        event: dict[str, Any] = ws.receive_json()
        if event["type"] in wanted:
            seen[event["type"]] = event
        if set(wanted) == set(seen):
            return seen
    raise AssertionError(f"only saw {sorted(seen)} of {list(wanted)} in {limit} reads")


def test_hello_carries_the_shell_surface_the_machine_answered(tmp_path: Path):
    client, _, _ = build_shell_client(tmp_path)
    with client, open_socket(client) as ws:
        hello = ws.receive_json()

    shell = hello["payload"]["shell"]
    assert shell["enabled"] is True
    assert shell["headless"] is False, (
        "the frame reports this process, and the shipped default runs visible since ADR-198"
    )
    assert shell["available"] is True
    assert shell["cwd"] == str(tmp_path / "workspace")
    assert shell["running"] == 0
    assert shell["problems"] == []


def test_a_build_that_was_never_asked_for_a_shell_has_no_shell_field_at_all(tmp_path: Path):
    """Absent and unavailable are different claims, and the protocol has to say which.

    A frame saying "no shell" would draw a control for a capability this process does not have;
    the absence of the field is what keeps the chip off the bar.
    """
    client, _, shell = build_shell_client(tmp_path, enabled=False)
    assert shell is None
    with client, open_socket(client) as ws:
        hello = ws.receive_json()
    assert "shell" not in hello["payload"]


def test_a_live_patch_flips_the_mode_and_repaints_the_surface(tmp_path: Path):
    """The chip's whole job, end to end: patch out, new surface back, next command differs.

    The frame is replayed as well as broadcast, because it is a surface and not a moment: a
    window that reconnects after the flip still has to be told whether the next command will
    have a window. And the flip goes both ways, because the control is a toggle.

    The name patched is ``session.headed`` (ADR-035) — one switch for shell consoles and browser
    windows — and the shell's own surface still reports it as ``headless``, because that is the
    word for what happens to a command.
    """
    client, settings, shell = build_shell_client(tmp_path)
    assert shell is not None

    # The direction pair now starts by asking for a hidden command, because the shipped
    # default since ADR-198 is the visible side (the fixture law: with the default armed, the
    # test writes the state it starts from).
    with client, open_socket(client) as ws:
        hello = ws.receive_json()
        assert hello["payload"]["shell"]["headless"] is False

        ws.send_json({"type": "settings.update", "patch": {"session": {"headed": False}}})
        frames = read_frames(ws, ("settings.updated", "shell.status"))
        assert frames["settings.updated"]["payload"]["changed"] == {"session.headed": False}
        assert frames["shell.status"]["payload"]["headless"] is True

        ws.send_json({"type": "settings.update", "patch": {"session": {"headed": True}}})
        back = read_frames(ws, ("settings.updated", "shell.status"))
        assert back["shell.status"]["payload"]["headless"] is False

    assert settings.config.session.headed is True
    assert settings.config.shell.headless is False, "the deprecated mirror still tracks the switch"
    assert shell.status().headless is False


def test_the_old_spelling_of_the_switch_still_moves_it(tmp_path: Path):
    """A rename must not silently change what a file on disk means.

    ``settings.json`` on this machine says ``{"shell": {"headless": false}}`` because someone
    clicked the chip before the rename. Read as a dead key, that file would come back as
    headless at the next launch — the windows the person switched on gone, with nothing in the
    log to explain it. So the old name is translated, and the answer it produces is the new
    name's, because that is the setting that now exists.
    """
    client, settings, shell = build_shell_client(tmp_path)
    assert shell is not None

    # The shipped default is the visible side since ADR-198, so the old-name patch that MOVES
    # the switch asks for the hidden side — the fixture law again, and the reason the direction
    # was measured and not remembered: a patch onto the value the config already holds is
    # pruned to a no-op, the repaint never publishes, and this round trip reads frames forever.
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "settings.update", "patch": {"shell": {"headless": True}}})
        frames = read_frames(ws, ("settings.updated", "shell.status"))

    assert frames["settings.updated"]["payload"]["changed"] == {"session.headed": False}
    assert frames["shell.status"]["payload"]["headless"] is True
    assert settings.config.session.headed is False
    assert shell.status().headless is True
    # The overlay is rewritten in the current spelling, so the translation happens once rather
    # than on every launch forever.
    overlay = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert overlay == {"session": {"headed": False}}


def test_the_executable_and_the_working_directory_are_not_live(tmp_path: Path):
    """What a command may reach is decided before the model is asked anything.

    A settings patch is a message a page's own script can help make the UI send. The one field
    the chip touches is the one that cannot widen a command's reach: whether anyone can watch
    it.

    Since ADR-051 the two launch-time fields are staged rather than refused, and the assertion that
    matters is the same one with a longer horizon: the running shell keeps the executable and the
    directory it was started with, and the answer names them as waiting rather than as changed. The
    next launch would use them — which is the same guarantee one process later, with a restart the
    person asked for in the middle of it.
    """
    client, settings, shell = build_shell_client(tmp_path)
    assert shell is not None
    before = shell.cwd

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {
                "type": "settings.update",
                "patch": {"shell": {"cwd": "C:\\", "shell_path": "C:\\Windows\\explorer.exe"}},
            }
        )
        updated = read_frames(ws, ("settings.updated",))["settings.updated"]

    assert updated["payload"]["changed"] == {}, "nothing took effect in this process"
    assert set(updated["payload"]["staged"]) == {"shell.cwd", "shell.shell_path"}
    assert shell.cwd == before, "the running shell still starts commands where it was started"
    assert settings.config.shell.cwd == "", "and the service reports the value it is running with"
    assert settings.pending_restart() == {
        "shell.cwd": "C:\\",
        "shell.shell_path": "C:\\Windows\\explorer.exe",
    }, "the next launch is the thing that would use them"


def test_the_timeout_and_the_output_bound_are_live(tmp_path: Path):
    """The two bounds are read when a command starts, so the next one gets the new numbers."""
    client, settings, shell = build_shell_client(tmp_path)
    assert shell is not None

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {
                "type": "settings.update",
                "patch": {"shell": {"timeout_s": 5.0, "max_output_chars": 900}},
            }
        )
        frames = read_frames(ws, ("settings.updated", "shell.status"))

    assert frames["shell.status"]["payload"]["timeout_s"] == 5.0
    assert frames["shell.status"]["payload"]["max_output_chars"] == 900
    assert settings.config.shell.timeout_s == 5.0
