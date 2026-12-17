"""Local persistence: conversations, derived memory, settings, and the migrations.

Two kinds of thing live here and they are kept apart on purpose. ``conversations`` is the
raw record — what was said, append-only, enforced by a trigger. ``memory`` is the
interpretation of it, and a fact cites a message id rather than editing one.
"""

from .attachments import Attachment, AttachmentRejected, AttachmentStore
from .conversations import ConversationStore, StoredMessage
from .db import connect, current_version, migrate
from .documents import DocFile, DocSource, DocumentsStore
from .dream import DreamJob, DreamStore, Episode, MessageRow, Proposal
from .jobs import Job, JobRunRecord, JobStore
from .memory import (
    Conflict,
    Fact,
    Match,
    MemoryStore,
    Revision,
    fts_query,
    normalise,
)
from .queue import QueueJobRecord, QueueStore
from .security import SecurityStore

__all__ = [
    "Attachment",
    "AttachmentRejected",
    "AttachmentStore",
    "Conflict",
    "ConversationStore",
    "DocFile",
    "DocSource",
    "DocumentsStore",
    "DreamJob",
    "DreamStore",
    "Episode",
    "Fact",
    "Job",
    "JobRunRecord",
    "JobStore",
    "Match",
    "MemoryStore",
    "MessageRow",
    "Proposal",
    "QueueJobRecord",
    "QueueStore",
    "Revision",
    "SecurityStore",
    "StoredMessage",
    "connect",
    "current_version",
    "fts_query",
    "migrate",
    "normalise",
]
