"""Scheduled jobs: a prompt, a start time, and how often it repeats — plus the queue the
person presses prompts into (ADR-202).

Three objects and nothing else. ``JobScheduler`` owns the clock, the idle gate and the run log's
bookkeeping; ``recurrence`` answers when a schedule repeats; ``queue.QueueEngine`` owns the
conversation queue's seats — who may take a worker now, who waits ``paused``, and what closes
a row. The split is the point — one is a policy question about this machine (may the assistant
be interrupted, was this occurrence already run, does the person at the keyboard still win),
the other is calendar arithmetic that a test can pin to a date, and the third is seat
arithmetic a test can pin to a ceiling.

Nothing here reaches the UI except through the socket's six ``job.*`` commands and four
``queue.*`` commands, and a job or worker turn is an ordinary turn: same tool registry, same
approval cards, same single inference slot (SECURITY.md §3, ADR-011). A schedule is a *when*
and a queue is a *who*; neither is a permission.
"""

from .queue import QueueEngine
from .recurrence import (
    FREQUENCIES,
    Frequency,
    format_clock,
    next_occurrence,
    parse_clock,
    previous_occurrence,
)
from .scheduler import JobScheduler

__all__ = [
    "FREQUENCIES",
    "Frequency",
    "JobScheduler",
    "QueueEngine",
    "format_clock",
    "next_occurrence",
    "parse_clock",
    "previous_occurrence",
]
