"""The log file: where it goes, that it stays bounded, and what must never be in it.

`test_reasoning_leak.py` already proves that reasoning text cannot reach a log *record*.
These tests are about the file itself — the artifact a user might attach to a bug report —
which nothing here covered until now: the process logged to stderr only, so there was no
rotating file to get wrong.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

from maximus.diagnostics.logging_setup import RedactionFilter, attach_job_log, setup_logging


@pytest.fixture
def restore_logging() -> Iterator[None]:
    """setup_logging replaces the root handlers; pytest's own must come back."""
    root = logging.getLogger()
    handlers, level = root.handlers[:], root.level
    yield
    root.handlers[:] = handlers
    root.setLevel(level)


def emit(message: str, *, name: str = "maximus.test") -> None:
    logging.getLogger(name).info(message)


def test_a_record_reaches_the_file_and_the_console(tmp_path: Path, capsys, restore_logging):
    log_file = tmp_path / "logs" / "maximus.log"

    opened = setup_logging(log_file=log_file, console=True)
    emit("VERBATIM-LINE-TO-BOTH")

    assert opened == log_file, "the caller is told which file is actually in use"
    assert "VERBATIM-LINE-TO-BOTH" in log_file.read_text(encoding="utf-8")
    assert "VERBATIM-LINE-TO-BOTH" in capsys.readouterr().err


def test_the_log_rotates_at_the_configured_size(tmp_path: Path, restore_logging):
    log_file = tmp_path / "maximus.log"
    setup_logging(log_file=log_file, max_bytes=400, backup_count=2, console=False)

    for i in range(60):
        emit(f"line {i:03d} " + "x" * 40)

    assert log_file.exists()
    backups = sorted(p.name for p in tmp_path.glob("maximus.log.*"))
    assert backups == ["maximus.log.1", "maximus.log.2"], backups
    assert not (tmp_path / "maximus.log.3").exists(), "backup_count is a bound, not a hint"

    total = sum(p.stat().st_size for p in tmp_path.glob("maximus.log*"))
    # One record larger than the limit is the most a single rollover can leave behind.
    assert total <= 3 * 400 + 200, f"the log grew past its bound: {total} bytes"
    assert "line 059" in log_file.read_text(encoding="utf-8"), "the newest record is current"


def test_the_scrub_runs_after_interpolation_not_before():
    """The exact shape that leaked, pinned at the unit level.

    The original filter scrubbed ``record.msg`` — the *format string* — and substituted the
    ``%s`` arguments afterwards, so a secret passed as an argument reached the handler
    intact. Nothing else in the suite caught it, because the other logging assertions build
    their messages with f-strings.
    """
    record = logging.LogRecord(
        "maximus.auth", logging.INFO, __file__, 1, "auth %s", ("deadbeef" * 8,), None
    )
    assert RedactionFilter().filter(record) is True
    assert record.getMessage() == "auth [redacted]"


def test_a_provider_key_in_an_echoed_header_is_scrubbed_whole():
    """``Bearer`` was the part that got redacted, and the key after it survived.

    Measured 2026-10-19 against the patterns that shipped until now: the header guard's value group
    was ``\\S+``, which stops at the scheme word, so an endpoint that echoes its own request headers
    into a 400 body — and this build logs that body — wrote
    ``Authorization: [redacted] sk-proj-Ab3…``. A provider key is also not hex, so the long-hex
    guard never covered the vendor spellings either. Both halves are pinned here.
    """
    key = "sk-proj-Ab3dEf9GhIjKlMnOpQrStUvWxYz"
    record = logging.LogRecord(
        "maximus.llm",
        logging.WARNING,
        __file__,
        1,
        "endpoint refused: Authorization: Bearer %s",
        (key,),
        None,
    )
    assert RedactionFilter().filter(record) is True
    message = record.getMessage()
    assert key not in message, message
    assert "Bearer" not in message, f"the scheme word survived with the key next to it: {message}"

    bare = logging.LogRecord(
        "maximus.llm",
        logging.WARNING,
        __file__,
        1,
        "retrying with %s",
        ("sk-ant-api03-Zz9" + "x" * 20,),
        None,
    )
    assert RedactionFilter().filter(bare) is True
    assert "sk-ant-api03" not in bare.getMessage(), bare.getMessage()


def test_the_scrubber_does_not_eat_ordinary_text():
    """A guard that redacts everything is a guard nobody reads.

    ``sk`` inside a longer word has no leading boundary, so the vendor guard leaves the words that
    merely contain it alone — and a sentence with no colon after ``token`` is not a header.
    """
    line = "task_list finished: 3 disk_space warnings, the token expired after 120 s"
    record = logging.LogRecord("maximus.jobs", logging.INFO, __file__, 1, line, None, None)
    assert RedactionFilter().filter(record) is True
    assert record.getMessage() == line


def test_the_session_token_never_reaches_the_log_file(tmp_path: Path, restore_logging):
    """The failure this exists for: a stray call site that prints the token.

    The token is 64 hex characters, so both guards apply — the exact-value list and the
    generic long-hex scrubber. A log file outlives the launch it describes, so a token in
    it is a secret on disk with no way to revoke it.
    """
    token = "9f2c" + "a" * 60
    log_file = tmp_path / "maximus.log"
    setup_logging(log_file=log_file, secrets=[token], console=False)

    logging.getLogger("maximus.auth").info("auth %s", token)
    logging.getLogger("maximus.auth").info("header: Authorization: Bearer %s", token)

    written = log_file.read_text(encoding="utf-8")
    assert token not in written
    assert written.count("[redacted]") >= 2, written


def test_an_exception_block_is_scrubbed_like_the_message_above_it(
    tmp_path: Path, restore_logging
):
    """The filter runs before the formatter, and the formatter hangs the traceback *under*
    the message — so the filter-only setup scrubbed the line and wrote the key in full
    beneath it. Measured 2026-10-26, before the formatter layer existed: the exception text
    reached the file verbatim. An exception message is the likeliest line in the log to
    carry a header or a credentialed URL, because it quotes the request that failed.
    """
    key = "sk-ant-api03-Sup3rS3cr3tValue1234567890"
    log_file = tmp_path / "maximus.log"
    setup_logging(log_file=log_file, secrets=[key], console=False)

    try:
        raise RuntimeError(f"request failed: Authorization: Bearer {key}")
    except RuntimeError:
        logging.getLogger("maximus.llm").exception("call failed")

    written = log_file.read_text(encoding="utf-8")
    assert key not in written, written
    assert "[redacted]" in written


def test_the_level_is_honoured(tmp_path: Path, restore_logging):
    log_file = tmp_path / "maximus.log"
    setup_logging(log_file=log_file, level="WARNING", console=False)

    logging.getLogger("maximus.test").info("below-threshold")
    logging.getLogger("maximus.test").warning("at-threshold")

    written = log_file.read_text(encoding="utf-8")
    assert "at-threshold" in written
    assert "below-threshold" not in written


def test_console_can_be_switched_off_without_switching_off_logging(
    tmp_path: Path, capsys, restore_logging
):
    log_file = tmp_path / "maximus.log"
    setup_logging(log_file=log_file, console=False)
    emit("FILE-ONLY")

    assert "FILE-ONLY" in log_file.read_text(encoding="utf-8")
    assert "FILE-ONLY" not in capsys.readouterr().err


def test_an_unwritable_log_path_does_not_stop_the_process(tmp_path: Path, capsys, restore_logging):
    """A log that cannot be opened is a degraded diagnosis, not a dead assistant.

    `logs` is a file here, so creating the log's parent directory fails — the shape of
    several real problems (a read-only disk, a permissions change, a data dir that is
    actually a symlink to something odd).
    """
    blocker = tmp_path / "logs"
    blocker.write_text("not a directory", encoding="utf-8")

    opened = setup_logging(log_file=blocker / "maximus.log", console=True)
    emit("STILL-LOGGING")

    assert opened is None, "no file is claimed when none was opened"
    captured = capsys.readouterr().err
    assert "cannot write logs to" in captured
    assert "STILL-LOGGING" in captured, "the console handler took over"


# ------------------------------------------------------- the scheduled-job run log


@pytest.fixture
def restore_job_logging() -> Iterator[None]:
    """`attach_job_log` puts a handler and a level on `maximus.jobs`; both must come back."""
    jobs = logging.getLogger("maximus.jobs")
    handlers, level = jobs.handlers[:], jobs.level
    yield
    jobs.handlers[:] = handlers
    jobs.setLevel(level)


def test_the_run_log_survives_a_quiet_console(tmp_path: Path, restore_logging, restore_job_logging):
    """The job log is a record, so the console's volume must not be able to cancel it.

    A completed run is logged at INFO, and a person who sets `[logging].level = "warning"` to
    quiet the console would otherwise find only failures in `jobs.log` after a week — the "when
    did it run" half of the question this file exists to answer, gone silently. The main log and
    the console stay at the configured level, which is what they were asked to be.
    """
    main = tmp_path / "maximus.log"
    job_log = tmp_path / "logs" / "jobs.log"
    setup_logging(log_file=main, level="WARNING", console=False)
    attach_job_log(job_log)

    logging.getLogger("maximus.jobs").info(
        "jobs: run of 'briefing' completed — 240 char(s) of answer"
    )
    logging.getLogger("maximus.jobs").warning(
        "jobs: run of 'briefing' failed — the engine is not answering"
    )
    logging.getLogger("maximus.mcp").info("MCP-INFO-SHOULD-STAY-OUT")

    runs = job_log.read_text(encoding="utf-8")
    assert "completed — 240 char(s) of answer" in runs, "the run that worked is in the run log"
    assert "failed — the engine is not answering" in runs
    assert "MCP-INFO-SHOULD-STAY-OUT" not in runs, "this file holds run lines, not everything"

    written = main.read_text(encoding="utf-8")
    assert "failed — the engine is not answering" in written, "warnings still reach the main log"
    assert "completed — 240 char(s) of answer" not in written, "and INFO still does not"


def test_the_run_log_writes_each_line_once_however_often_it_is_attached(
    tmp_path: Path, restore_logging, restore_job_logging
):
    """Idempotence, because a doubled run log is worse than none.

    A second attach happens on any path that starts the app twice in one process. Additive
    handlers would write every run line twice, then three times, and "did this job run twice"
    would stop having an answer.
    """
    main = tmp_path / "maximus.log"
    job_log = tmp_path / "jobs.log"
    setup_logging(log_file=main, console=False)
    attach_job_log(job_log)
    attach_job_log(job_log)

    logging.getLogger("maximus.jobs").info("jobs: run of 'briefing' completed")

    runs = job_log.read_text(encoding="utf-8")
    assert runs.count("run of 'briefing' completed") == 1, runs


def test_an_unopenable_job_log_is_reported_and_costs_nothing(
    tmp_path: Path, capsys, restore_logging, restore_job_logging
):
    """Same rule as the main log: a log that will not open must not stop the assistant.

    The run rows still go to the database and the panel still shows them; only the file copy is
    missing, and the launch says so.
    """
    blocker = tmp_path / "jobs.log"
    blocker.write_text("not a directory", encoding="utf-8")

    setup_logging(log_file=tmp_path / "maximus.log", console=False)
    opened = attach_job_log(blocker / "nested" / "jobs.log")

    assert opened is None
    assert "cannot write the job log to" in capsys.readouterr().err
