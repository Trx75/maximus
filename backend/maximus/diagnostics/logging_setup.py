"""Logging with redaction and size-bounded rotation.

The IPC token and anything that looks like a secret are scrubbed on the way out of every
handler, so a stray ``log.info("auth %s", token)`` cannot leak into a log file that a user
might later share for debugging. Two layers do that, and both are needed: the filter scrubs
the rendered message, and the formatter scrubs the *whole block* it writes — because the
stdlib's formatter appends the exception traceback after every filter has run, and an
``httpx`` or ``OSError`` message is exactly the kind of line that carries a header or a
credentialed URL. The file rotates, because a log that grows without a bound is a disk-full
bug waiting for a chatty error path.
"""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Sequence
from logging.handlers import RotatingFileHandler
from pathlib import Path

# Long hex/base64 runs are almost always credentials, ids we do not want in logs, or
# model dumps. Scrubbing them is cheaper than trusting every call site.
#
# The third pattern is not redundant with the first two, and the second one's shape is a
# measured correction. Measured 2026-10-19 against what shipped until now: a line echoing a
# request header came back as ``… [redacted] sk-proj-Ab3…`` — the value group was ``\S+``, which
# stopped at the *scheme* word, so the guard ate ``Bearer`` and printed the key after it. The
# optional scheme group is what makes the whole ``name: Bearer <key>`` span one match.
#
# And a provider key is not hex. ``sk-proj-``, ``sk-ant-``, ``ghp_``: the long-hex guard never saw
# them, so a key that reached a log line at all reached it in full whenever the spelling was the
# vendor's rather than this process's own 64-hex token.
#
# Public because it is not only a logging concern: ``mcp.registry.summarise_arguments`` runs the
# same set over what an approval card will show. One set, two surfaces — a credential that is safe
# to write to disk is by that same rule safe to put on screen, and the alternative is two lists that
# drift, which is how the header spelling above survived in the first place.
SECRET_PATTERNS = (
    re.compile(r"\b[0-9a-fA-F]{32,}\b"),
    re.compile(r"(?i)\b(bearer|authorization|api[_-]?key|token)\b\s*[:=]\s*(?:[a-z]+[ \t]+)?\S+"),
    # The vendor spellings, not this process's own token shapes: OpenAI and Anthropic (`sk-`,
    # `sk-proj-`, `sk-ant-`), Stripe (`sk_live_`), GitHub, GitLab, Slack, Google. The leading word
    # boundary is what keeps this from eating ordinary text — in `disk_space` or `task_list` there
    # is no boundary before `sk`, so neither matches.
    re.compile(
        r"\b(?:sk|pk|ghp|glpat|xox[baprs])[-_][A-Za-z0-9_\-]{12,}"
        r"|\bAIza[0-9A-Za-z_\-]{20,}"
    ),
    # A URL that carries its own credentials — ``https://user:hunter2@host/…``. It is the one
    # credential spelling that arrives inside a *value* rather than behind a header name: a proxy
    # setting, a DSN, a browser navigation argument. The lookarounds keep the scheme and the host,
    # which are the parts someone reading the line needs, and drop the userinfo, which they do not.
    re.compile(r"(?<=://)[^/\s@]*:[^/\s@]*(?=@)"),
)


def _scrub(text: str, secrets: tuple[str, ...]) -> str:
    """One pass of the exact-secret replaces and the pattern set.

    Shared by the filter and the formatter so the two layers cannot hold different rules —
    the same "one set, two surfaces" argument that made ``SECRET_PATTERNS`` public for
    ``mcp.registry.summarise_arguments``.
    """
    for secret in secrets:
        if secret in text:
            text = text.replace(secret, "[redacted]")
    for pattern in SECRET_PATTERNS:
        text = pattern.sub("[redacted]", text)
    return text


class RedactionFilter(logging.Filter):
    def __init__(self, secrets: Sequence[str] = ()) -> None:
        super().__init__()
        self._secrets = tuple(s for s in secrets if len(s) >= 8)

    def filter(self, record: logging.LogRecord) -> bool:
        """Scrub the *rendered* message.

        Interpolating after the scrub is the bug this shape exists to avoid, and it was the
        original: patterns ran against ``record.msg`` — the format string — and ``%s``
        arguments were substituted afterwards, so ``log.info("auth %s", token)`` wrote the
        token out in full. The docstring promised the opposite. ``getMessage()`` is the
        stdlib's own interpolation, including its fallback when the arguments do not fit
        the format, so the patterns now see exactly what the handler is about to write.

        This is the *message* only. The traceback the formatter hangs under it is scrubbed
        by :class:`RedactingFormatter`, because a filter runs before the formatter and can
        never see what the formatter appends.
        """
        record.msg = _scrub(record.getMessage(), self._secrets)
        record.args = None
        return True


class RedactingFormatter(logging.Formatter):
    """Scrub the whole formatted block — message *and* exception traceback.

    ``logging.Formatter.format`` renders ``record.exc_text`` after every filter has run, so
    the filter above cannot reach it, and an exception message is the likeliest line in the
    file to carry a credential: a failed request quotes the URL it asked, a proxy error quotes
    the header. Measured 2026-10-26: with the filter alone, ``log.exception`` on an error
    whose text held ``Authorization: Bearer sk-ant-…`` wrote the key in full under a scrubbed
    message line.
    """

    def __init__(
        self, fmt: str, secrets: Sequence[str] = (), datefmt: str | None = None
    ) -> None:
        super().__init__(fmt, datefmt)
        self._secrets = tuple(s for s in secrets if len(s) >= 8)

    def format(self, record: logging.LogRecord) -> str:
        return _scrub(super().format(record), self._secrets)


def setup_logging(
    *,
    level: str = "INFO",
    log_file: Path | None = None,
    secrets: Sequence[str] = (),
    max_bytes: int = 2 * 1024 * 1024,
    backup_count: int = 3,
    console: bool = True,
) -> Path | None:
    """Install the process's handlers; return the log file that was actually opened.

    Rotation is size-bounded, not date-bounded: what fills a log here is a chatty error
    path, not a day of ordinary turns, and a bounded file is a bounded disk cost next to a
    24 GB model. `backup_count` keeps the recent history that explains a crash — the
    current file alone is the one that got overwritten by the failure.

    A log file that cannot be opened is reported on stderr and does not stop the process.
    Logging is diagnostics; it must not become a reason the assistant fails to start. The
    conversation store follows the same rule, and for the same reason: the fallback is
    "less observable", not "broken".
    """
    handlers: list[logging.Handler] = []
    opened: Path | None = None

    if log_file is not None:
        try:
            log_file.parent.mkdir(parents=True, exist_ok=True)
            handlers.append(
                RotatingFileHandler(
                    log_file, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8"
                )
            )
            opened = log_file
        except OSError as exc:
            # Before the root logger has handlers of its own, so this cannot go through
            # logging — and it must not be swallowed by the thing it is reporting.
            print(
                f"maximus: cannot write logs to {log_file}: {type(exc).__name__}: {exc}",
                file=sys.stderr,
            )

    if console or not handlers:
        # Never zero handlers: with none attached, the stdlib's last-resort handler prints
        # only WARNING and above to stderr, and an INFO-level startup trace would vanish
        # exactly when someone is trying to work out why the process did not start.
        handlers.append(logging.StreamHandler(sys.stderr))

    formatter = RedactingFormatter(
        "%(asctime)s %(levelname)-7s %(name)-22s %(message)s", secrets
    )
    for handler in handlers:
        # Per-handler, not on the logger: one record can go to the file and to stderr, and
        # each destination has to be scrubbed on its own way out.
        handler.addFilter(RedactionFilter(secrets))
        handler.setFormatter(formatter)
        # The level belongs on the handler as well as the root logger. The root logger's level
        # decides which records exist at all, which is the wrong place to gate one destination:
        # ``attach_job_log`` pins ``maximus.jobs`` at INFO so that a run log survives a console set
        # to WARNING, and without a level here those lines would leak into ``maximus.log`` and the
        # console too. Gating per destination is what keeps "quiet console" meaning "quiet
        # console" rather than "less record".
        handler.setLevel(getattr(logging, level.upper(), logging.INFO))

    root = logging.getLogger()
    root.handlers[:] = handlers
    # An unrecognised level falls back to INFO rather than raising: this runs before the
    # config's own Literal has a chance to, and a typo in a log level is not a reason to
    # refuse to start. config.LoggingConfig is what makes the typo loud.
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    # uvicorn's access log is disabled outright: request lines would put query strings
    # (which carry the short-lived WS ticket) on disk.
    logging.getLogger("uvicorn.access").disabled = True
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    return opened


def attach_job_log(
    log_file: Path,
    *,
    secrets: Sequence[str] = (),
    max_bytes: int = 2 * 1024 * 1024,
    backup_count: int = 3,
) -> Path | None:
    """Attach the scheduled-job run log. Returns the file that was opened, or ``None``.

    A second file rather than more lines inside ``maximus.log``: the question this one exists to
    answer is *when did the job run, and did anything error*, and a run log interleaved with voice
    captures, tool calls and provider warnings is a file you have to filter before it answers it.
    The same size bounds apply, because the reason the main log rotates — a chatty error path —
    applies to a job that fails every hour as exactly.

    ``maximus.jobs`` keeps propagating, so these lines still reach the console and the main log;
    this handler is an extra copy in the file that is only run lines. What is *not* here is the
    answer a run produced: that is in the ``job_runs`` table, and copying every answer into a
    rotating file would rotate away the schedule lines, which are the thing this file is for.

    Like every other logging failure in this module, an unopenable file is reported and does not
    stop the process. The run rows are still written, and the panel still shows them.
    """
    try:
        log_file.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(
            log_file, maxBytes=max_bytes, backupCount=backup_count, encoding="utf-8"
        )
    except OSError as exc:
        print(
            f"maximus: cannot write the job log to {log_file}: {type(exc).__name__}: {exc}",
            file=sys.stderr,
        )
        return None

    handler.addFilter(RedactionFilter(secrets))
    handler.setFormatter(
        RedactingFormatter("%(asctime)s %(levelname)-7s %(name)-12s %(message)s", secrets)
    )
    jobs = logging.getLogger("maximus.jobs")
    # Idempotent rather than additive: a second call — a test that starts the app twice, a future
    # reload path — would otherwise write every run line two and then three times, which is the
    # exact confusion this file exists to prevent.
    for existing in list(jobs.handlers):
        jobs.removeHandler(existing)
    jobs.addHandler(handler)
    # Pinned at INFO whatever ``[logging].level`` says, because this file is the record the brief
    # asks for and not a debug channel. A record refused by the originating logger's effective
    # level never reaches any handler, so a person who set the level to ``warning`` to quiet the
    # console would open ``jobs.log`` after a week and find only the failures — the "when did it
    # run" half of the question gone, silently. The main log and the console stay gated at the
    # configured level by the handler levels in ``setup_logging``, so this buys the record without
    # turning up the volume anywhere anyone asked to be quiet.
    jobs.setLevel(logging.INFO)
    return log_file
