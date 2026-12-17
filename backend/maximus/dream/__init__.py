"""Dream mode: the scheduled background pipeline that turns a day of conversation into memory.

Two objects and nothing else. ``DreamPipeline`` runs one job through its nine stages;
``DreamScheduler`` decides when a job may run at all — the configured hour, and only when the
assistant is idle. The split is the point: the pipeline has no clock, no idea whether the user
is talking, and no reference to a tool runner, so "the background job gained permissions" is
not a thing that can happen to it by accident (SECURITY.md §3).

Nothing in this package is reachable from the UI except through the socket's four ``dream.*``
commands, and the pipeline never imports the socket.
"""

from .pipeline import STAGES, Candidate, DreamPipeline
from .scheduler import DreamScheduler

__all__ = ["STAGES", "Candidate", "DreamPipeline", "DreamScheduler"]
