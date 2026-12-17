"""The raw conversation log.

Append-only by convention and by shape: rows have an integer key that encodes order, and
nothing in this module issues an UPDATE. Editing a stored message in place would destroy
the distinction between "what the model said" and "what we later decided it meant", which
is the distinction the memory design in ARCHITECTURE.md §5 depends on.

The one exception is not in this module's own table: an attachment row was written when the
file landed, before anyone knew which message it would end up on, and ``record_turn`` fills in
that fact once (``store/attachments.py``). A message row is still never rewritten.

Append-only is not the same as undeletable, and the history panel (:meth:`delete_conversation`)
is where that distinction is exercised. Nothing here edits a row that a later turn might read
back; a whole conversation can be thrown away, on purpose, by the person it belongs to — which is
the reading SECURITY.md §6 already assumes, since the schema has carried ``ON DELETE CASCADE`` on
every table that points at ``conversations`` from the first migration.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, cast

from .. import __version__
from ..agent.runtime import INTERRUPTED_MARKER, AttachedFile, attachment_block
from ..answer_pictures import (
    MAX_ANSWER_IMAGE_TOTAL_BYTES,
    AnswerPictures,
    frame_budget_problem,
)
from ..events import (
    ConversationTranscript,
    MessageState,
    Role,
    TranscriptMessage,
    TranscriptToolCall,
    new_id,
    now_iso,
)
from ..llm.types import Message
from ..permissions.policy import Effect
from .attachments import Attachment, AttachmentStore

if TYPE_CHECKING:
    from ..agent.runtime import TurnRecord
    from ..agent.tools import RepeatStopRecord, ToolCallRecord
    from ..browser.scratch import BrowserScratch

DEFAULT_TITLE = "Conversation"
TRANSCRIPT_LIMIT = 50

#: How many conversations one history paint covers. A page size and not a ceiling: the panel asks
#: for the next one, and the surface carries the total so it can say how many it has not shown.
HISTORY_LIMIT = 50

#: The first line of the first thing said in a conversation, which is how the list tells its rows
#: apart. The ``title`` column has never been written with anything but its default, so a list built
#: on titles would be the word "Conversation" printed once per row.
SNIPPET_CHARS = 120

#: An export reads the whole conversation rather than the last ``TRANSCRIPT_LIMIT`` rows the
#: transcript paints. The number is a guard against a conversation so large it would be a megabyte
#: of markdown in one file, not a feature: hitting it says so in the file itself.
EXPORT_MESSAGE_LIMIT = 5000

#: How many of a conversation's tool calls one transcript frame carries (ADR-111). The store keeps
#: every call it was ever given; the **frame** is what has to be bounded, because the window beside
#: it holds twelve rows (`MAX_ACTIVITY`, ``app/src/state/reducer.ts``) and a frame nobody sized is a
#: frame the transport refuses. Sized against the socket's own ceiling (``ws_max_size`` 6 116 693,
#: ADR-070): the widest row this table can produce is a 240-character argument summary
#: (``MAX_ARGS_SUMMARY``, ``mcp/registry.py``) plus a ``TOOL_ERROR_CHARS`` reason — well under a
#: kilobyte — so sixty of them cannot approach it. The **newest** are what survives, so a window
#: reconnecting paints the activity it would have been watching rather than the first dozen calls
#: of an old turn.
TRANSCRIPT_TOOL_CALLS_LIMIT = 60

#: The **text** half of one transcript frame, counted in UTF-8 bytes.
#:
#: ``TRANSCRIPT_LIMIT`` bounds rows, and rows are not bytes. ``turn.submit`` caps a message at
#: 32 000 characters (``TurnSubmitCommand``, ``events.py``), so fifty of them is 1.6 million
#: characters: 4.8 MB of UTF-8 for a CJK conversation, before the pictures the same frame carries.
#: The socket refuses a frame over ``ws_max_size`` (``MAX_RESULT_IMAGE_WIRE_BYTES``, 6 116 693),
#: and a refusal there is not a sentence the person can read: the connection drops, the page
#: reconnects, asks for the same transcript, and drops again. A conversation could stop being
#: openable at all.
#:
#: The number is what is left of that ceiling once the rest of the frame has spent its share: the
#: picture budget base64s to 5 592 405 (``MAX_ANSWER_IMAGE_TOTAL_BYTES`` of 4 MiB at 4/3), the tool
#: calls cost at most 60 rows of about a kilobyte (the arithmetic above
#: ``TRANSCRIPT_TOOL_CALLS_LIMIT``), and the ids, timestamps and JSON structure of fifty rows are
#: another ~10 KB. That leaves ~452 KB;
#: this takes 384 KB and lets the estimate be wrong by a sixth.
TRANSCRIPT_TEXT_BUDGET_BYTES = 384 * 1024

#: A refusal's sentence, cut. A tool server can answer a failed call with a traceback, and this
#: table takes one row per call, so an unbounded reason is a table that grows at whatever rate the
#: least disciplined upstream error message grows. The codes (``invalid_arguments``,
#: ``refused_by_policy``) are always short; it is the free-text half that needs the ceiling.
TOOL_ERROR_CHARS = 400


def _clip(text: str, limit: int) -> str:
    """Cut to ``limit`` characters, with the ellipsis inside the limit rather than past it."""
    return text if len(text) <= limit else f"{text[: limit - 1]}…"


#: The shape ``events.new_id("c")`` writes. Checked rather than only bound because the history
#: panel uses an id that arrived over a socket as part of a *filename* — and a filename has no
#: parameter binding. SQL would have been safe with either; the filesystem is not.
_CONVERSATION_ID = re.compile(r"^c_[0-9a-f]{16}$")


@dataclass(frozen=True)
class StoredMessage:
    """One row of the log.

    ``role`` and ``state`` are Literals because the schema's CHECK constraints make them
    so — a row that somehow says otherwise cannot be read back as a valid one.
    """

    id: int
    conversation_id: str
    turn_id: str | None
    role: Role
    content: str
    state: MessageState
    model: str | None
    finish_reason: str | None
    created_at: str


@dataclass(frozen=True)
class ConversationBoundary:
    """What closing one conversation and opening the next actually did.

    ``closed_messages`` is the store's own count, which is not the number of rows a window is
    showing: the transcript frame is capped at ``TRANSCRIPT_LIMIT`` and a long conversation is
    truncated on the way to the UI. Telling the user how much went into the history is a
    question for the database.
    """

    conversation_id: str
    closed_conversation_id: str | None = None
    closed_messages: int = 0
    #: The scratch files the closed conversation had saved, and how many of them went (ADR-138).
    #: A browser tool that was handed a ``filename`` wrote a real file into this build's scratch
    #: directory, and the conversation that asked for it is now over — so the files go with it.
    #: ``scratch_left`` is what would not unlink, reported rather than swallowed: a leftover file is
    #: something the person has to be able to find.
    scratch_files: int = 0
    scratch_removed: int = 0
    scratch_left: tuple[str, ...] = ()


@dataclass(frozen=True)
class ConversationRow:
    """One conversation, as the history panel lists it.

    Everything on it is something the panel cannot work out for itself and should not have to ask
    three questions for. ``episodes`` is the count the overnight pass has not consolidated yet, so
    a delete can say what else goes with the conversation instead of leaving the journal to
    discover it. ``active`` is the row the append target is on: the conversation being typed into
    is the one row the panel must not offer to delete out from under the person.
    """

    id: str
    created_at: str
    updated_at: str
    messages: int
    snippet: str
    attachments: int
    episodes: int
    active: bool


@dataclass(frozen=True)
class HistoryPage:
    """One page of the list, plus the total behind it."""

    conversations: tuple[ConversationRow, ...]
    total: int
    limit: int


@dataclass(frozen=True)
class Deletion:
    """What deleting one conversation actually took.

    The three counts are reported rather than assumed, because the cascade in the schema reaches
    three tables and a person deciding to delete a conversation is entitled to know that it also
    took four attached files and two episodes the overnight pass had not finished with.

    ``attachments`` counts the *rows* the cascade took; ``files_removed`` and ``files_left`` are
    about the disk, and the two do not always agree. A conversation whose copies were already
    deleted by hand has rows and no files; one whose file is open in another program has rows and
    a file that will not unlink. Collapsing those into one number is how a delete ends up reported
    as complete when something is still on this machine.

    The two kinds of file this build owns are reported apart, not summed. ``files_removed`` and
    ``files_left`` are the copies of documents the person attached; ``scratch_*`` is what a browser
    tool saved on that conversation's behalf (ADR-138). Different directories, different routes, and
    one number across both would make "the attached copy is still on this machine" indistinguishable
    from "a page dump is still on this machine" — and the first is a promise SECURITY.md §6 made.
    ``scratch_files`` is how many paths the conversation had recorded, so a delete that found
    nothing to unlink still says it looked.
    """

    conversation_id: str
    messages: int = 0
    episodes: int = 0
    attachments: int = 0
    files_removed: int = 0
    files_left: tuple[str, ...] = ()
    scratch_files: int = 0
    scratch_removed: int = 0
    scratch_left: tuple[str, ...] = ()
    problem: str = ""


@dataclass(frozen=True)
class Export:
    """One conversation written out as markdown."""

    conversation_id: str
    path: str = ""
    messages: int = 0
    truncated: bool = False
    problem: str = ""


@dataclass(frozen=True)
class Loaded:
    """What adopting one stored conversation did.

    ``messages`` is what that conversation holds in total. It is not the number of rows a window
    paints: the transcript frame is capped at ``TRANSCRIPT_LIMIT``, and the difference is stated
    rather than left for the person to count on screen — the same difference
    ``ConversationBoundary.closed_messages`` draws when a conversation is closed.
    """

    conversation_id: str
    messages: int = 0
    problem: str = ""


#: How many unfinished calls one history row may name. A turn that had a bad run can produce dozens,
#: and the point of the block is that the next turn knows *which step was blocked*, not that it
#: should read a list. Eight is more than any turn in this machine's stores produced on one step;
#: the count of what was left out is stated rather than dropped.
HISTORY_UNFINISHED_CALLS = 8


def unfinished_calls_block(calls: list[tuple[str, str, str]]) -> str:
    """The calls a past turn asked for and did not get, as a block the next turn can read.

    This is the deliberate exception to ``agent/runtime.py``'s rule that a failed row is never fed
    back to the model. That rule is about an *error message* standing in for an answer, and it still
    holds: nothing here quotes a server's traceback as a result. What is added is the thinner fact —
    that a named call did not complete, and the build's own sentence about why — and without it a
    model that was blocked mid-job starts the next turn with no idea the step happened at all.
    Measured on 2026-11-02: a headed search turn saved a page to a file, was blocked reading it by
    the desktop lease, was stopped, and the next turn re-planned the identical navigation because
    nothing in its history said the first one had got that far.

    ``args_summary`` is the scrubbed rendering the approval card shows, which is why it is safe to
    put in a prompt at all.
    """
    if not calls:
        return ""
    lines = [
        f"- {tool}"
        + (f" ({args})" if args else "")
        + f": {reason or 'no reason was recorded'}"
        for tool, args, reason in calls[:HISTORY_UNFINISHED_CALLS]
    ]
    if len(calls) > HISTORY_UNFINISHED_CALLS:
        lines.append(f"- … and {len(calls) - HISTORY_UNFINISHED_CALLS} more in the same turn")
    return (
        "\n\n<calls-that-did-not-complete in this turn — recorded facts, not results: a call named"
        " here never produced an answer, so do not assume its outcome. Do not re-run one whose"
        " reason says it may already have taken effect.\n"
        + "\n".join(lines)
        + "\n</calls-that-did-not-complete>"
    )


def _snippet(text: str) -> str:
    """The first line that has anything on it, in one line and no longer than the column."""
    for line in text.splitlines():
        collapsed = " ".join(line.split())
        if collapsed:
            if len(collapsed) <= SNIPPET_CHARS:
                return collapsed
            return f"{collapsed[: SNIPPET_CHARS - 1].rstrip()}…"
    return ""


class ConversationStore:
    """Reads and writes the conversation log for one active conversation."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        conversation_id: str | None = None,
        *,
        attachments: AttachmentStore | None = None,
        answer_pictures: Callable[[str], AnswerPictures] | None = None,
        scratch: BrowserScratch | None = None,
    ) -> None:
        self._conn = conn
        self._conversation_id = conversation_id
        # Files travel on their own table and their own directory, but they belong to a
        # conversation, and a turn's rows should be written by the call that writes the turn. So
        # the conversation store holds the attachment store rather than the app remembering to
        # call both. ``None`` means this build takes no files at all — the endpoint says so, and a
        # turn that arrives with ids is refused out loud (ADR-066).
        self._attachments = attachments
        # The same arrangement for a picture the answer's own text points at: the store asks a
        # function what a piece of text refers to and never learns that a working directory exists.
        # ``None`` means this build reads no pictures, and the row then carries no reference to one
        # — the window's chip stays the only trace of the reference, which is what it was before.
        self._answer_pictures = answer_pictures
        # And the same again for the browser's scratch files, one step further round: the *paths*
        # are in this store (``tool_calls.files``, migration 12), because they are facts about a
        # conversation, and the *directory* is that object's, because the store has no business
        # knowing a working directory exists. So this store asks the conversation which paths it
        # wrote and hands them to an object that only unlinks what sits under its own root.
        # ``None`` means this build has no browser scratch area, and a conversation with recorded
        # files then reports them as left where they are rather than pretending they went.
        self._scratch = scratch

    @property
    def attachments(self) -> AttachmentStore | None:
        """The store that holds attached files, when this build has one."""
        return self._attachments

    # ------------------------------------------------------------------ conversations

    def active_conversation_id(self) -> str:
        """The conversation turns are being written to, created on first use.

        Resumed rather than recreated: the newest conversation is the one the user was
        already looking at, and opening a fresh one on every launch would scatter a single
        discussion across many.
        """
        if self._conversation_id is None:
            row = self._conn.execute(
                "SELECT id FROM conversations ORDER BY updated_at DESC, id DESC LIMIT 1"
            ).fetchone()
            self._conversation_id = row["id"] if row else self.new_conversation()
        return self._conversation_id

    def new_conversation(self, title: str = DEFAULT_TITLE) -> str:
        conversation_id = new_id("c")
        now = now_iso()
        self._conn.execute(
            "INSERT INTO conversations (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (conversation_id, title, now, now),
        )
        self._conversation_id = conversation_id
        return conversation_id

    def create_quiet_conversation(self, title: str = DEFAULT_TITLE) -> str:
        """Open a conversation row WITHOUT moving the append target (ADR-202).

        ``new_conversation`` is the *person's* boundary button: pressing it means "what I type
        next goes there". A queue worker's conversation is nobody's boundary — the human's next
        typed turn must land in the human's conversation, not in a worker's. So the row exists,
        the target does not move, and the only writer to this conversation is
        :meth:`file_turn` below.
        """
        conversation_id = new_id("c")
        now = now_iso()
        self._conn.execute(
            "INSERT INTO conversations (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (conversation_id, title, now, now),
        )
        return conversation_id

    def file_turn(self, conversation_id: str, record: TurnRecord) -> None:
        """Record one finished turn into a NAMED conversation, not the live append target.

        The queue worker's whole persistence law in one method (ADR-202). The worker's turn went
        through the runtime's no-history path — it is not in ``_active``, it never entered the
        model's history, and nothing may file it into whoever happens to be typing elsewhere.
        This moves the target to the worker's own conversation for the length of one
        ``record_turn`` and moves it back, ``try/finally`` doing the restoring.

        The atomicity premise is stated because it is load-bearing: ``record_turn`` and
        everything it calls are synchronous SQLite work with no ``await``, so the event loop
        cannot interleave another filing inside this window, and the target swap is invisible to
        every other caller in this process. A future refactor that puts an ``await`` inside
        ``record_turn`` breaks this method first — the pin on it files two turns from two paths
        and demands each land in its own conversation.
        """
        previous = self._conversation_id
        self._conversation_id = conversation_id
        try:
            self.record_turn(record)
        finally:
            self._conversation_id = previous

    def start_conversation(self, title: str = DEFAULT_TITLE) -> ConversationBoundary:
        """Close the conversation in use and open the next one.

        No *row* is deleted and none can be, from here: the log stays, the append target moves, and
        the closed conversation becomes material the consolidation pass reads. The append-only rule
        in this module's docstring is what makes "start a new conversation" a safe button to put in
        front of a user — the old one cannot be lost by pressing it.

        One thing does go, and it is not a row: the scratch files the closed conversation's browser
        tools saved (ADR-138). They are not part of the record of what was said — they are what a
        tool wrote so the model could read it, and the conversation that asked for it is over. The
        transcript keeps the links it kept, pointing at files that are no longer there, and a
        conversation reloaded from the panel later is expected to show exactly that.

        An empty conversation is *not* closed. Pressing the button twice in a row, or pressing it
        before anything has been said, would otherwise leave a conversation row with no messages
        in it and report to the user that a conversation with zero messages was stored — and no
        scratch cleanup either, since there was no conversation to end.
        """
        closed_id = self.active_conversation_id()
        stored = self.count()
        if stored == 0:
            return ConversationBoundary(conversation_id=closed_id)
        # Before the new conversation exists: the counts belong to the one being closed, and this
        # store has no logger of its own — the sentence about what went, and what would not unlink,
        # is the server's to write (``server/app.py``, the line that reports the close).
        recorded, removed, left = self.discard_scratch(closed_id)
        return ConversationBoundary(
            conversation_id=self.new_conversation(title),
            closed_conversation_id=closed_id,
            closed_messages=stored,
            scratch_files=recorded,
            scratch_removed=removed,
            scratch_left=left,
        )

    # ---------------------------------------------------------------------- writing

    def append(
        self,
        *,
        role: Role,
        content: str,
        turn_id: str | None = None,
        state: MessageState = "complete",
        model: str | None = None,
        finish_reason: str | None = None,
    ) -> int:
        now = now_iso()
        conversation_id = self.active_conversation_id()
        # Explicit transaction: the connection is opened in autocommit mode, so `with conn`
        # would commit nothing and the insert/touch pair would not be atomic.
        self._conn.execute("BEGIN")
        try:
            cursor = self._conn.execute(
                "INSERT INTO messages (conversation_id, turn_id, role, content, state, model,"
                " finish_reason, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (conversation_id, turn_id, role, content, state, model, finish_reason, now),
            )
            self._conn.execute(
                "UPDATE conversations SET updated_at = ? WHERE id = ?", (now, conversation_id)
            )
            self._conn.execute("COMMIT")
        except sqlite3.Error:
            with contextlib.suppress(sqlite3.Error):
                self._conn.execute("ROLLBACK")  # may already have ended on its own
            raise
        return int(cursor.lastrowid or 0)

    def record_turn(self, record: TurnRecord) -> None:
        """Write one finished turn: the user's text, then the answer as it ended.

        The user's message is always stored. An assistant row is stored only if the model
        actually produced text — an empty assistant row would occupy a slot in the next
        prompt's history and say nothing.

        The stored user text is **what the person typed**, with no ``<attached-files>`` block in
        it: that block is what the model was told, and putting it in the log would show the user
        a path they never wrote and let a later turn's history carry a location the log never
        claimed. The attachment rows are linked instead, and ``history_for_model`` rebuilds the
        block from them — the same arrangement as ``INTERRUPTED_MARKER``, which is likewise added
        on the way to the model and never stored.

        The turn's tool calls are filed beside the rows (ADR-111), and they are filed **whatever**
        the answer looked like — including no answer at all. A turn that acted and said nothing is
        precisely the turn whose activity nobody can reconstruct from the text, and it is the case
        the early return below used to make invisible.
        """
        message_id = self.append(
            role="user",
            content=record.user_text,
            turn_id=record.turn_id,
            state="complete",
        )
        if self._attachments is not None and record.attachment_ids:
            self._attachments.link_turn(
                record.attachment_ids, message_id=message_id, turn_id=record.turn_id
            )
        if record.assistant_text:
            self.append(
                role="assistant",
                content=record.assistant_text,
                turn_id=record.turn_id,
                state=record.outcome,
                model=record.model,
                finish_reason=record.finish_reason,
            )
        self._append_calls(record.turn_id, record.tool_calls)
        self._append_repeat_stop(record.turn_id, record.repeat_stop)

    def _append_repeat_stop(self, turn_id: str, stop: RepeatStopRecord | None) -> None:
        """File the call the repeat guard refused, when the guard refused one (ADR-200).

        The same handoff shape as the call rows above it: the runtime carried the fact — name,
        scrubbed summary, the count it refused at — and this store adds the two things no other
        layer can state truthfully, the conversation id (its own active conversation, the value
        the v16 cascade depends on for §6's delete) and the clock. One statement, its own
        transaction beside the calls': a stop that fails to file must not take the turn's text
        or its activity rows down with it, the same degradation law ``_append_calls`` argues.
        ``created_at`` is stamped here at the turn's end, exactly as for the call rows, because
        this store has no per-round clock either — the panel reads the guard's row within the
        turn it happened in, and that is what both stamps honestly say.
        """
        if stop is None:
            return
        with self._conn:
            self._conn.execute(
                "INSERT INTO repeat_stops (conversation_id, turn_id, tool, args_summary,"
                " repeats, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (
                    self.active_conversation_id(),
                    turn_id,
                    stop.tool,
                    stop.args_summary,
                    stop.repeats,
                    now_iso(),
                ),
            )

    def _append_calls(self, turn_id: str, calls: tuple[ToolCallRecord, ...]) -> None:
        """File what a turn did, one row per call, in the order the calls settled.

        Its own transaction, after the message rows, and that ordering is deliberate: the text rows
        are the record of the conversation and the call rows are the record of the activity, so a
        write that fails on an effect word this schema does not know loses the activity and leaves
        the conversation alone. It degrades to exactly what every build before ADR-111 did, which is
        the only degradation available.

        ``created_at`` is stamped here, at the turn's end, and not at the moment each call ran: the
        runtime hands the whole turn over once it has settled, and this store has no per-call clock.
        ``position`` is what orders the calls, which is why the column exists (the v7 reasoning
        about attachments, restated for a table a rebuild could reach).
        """
        if not calls:
            return
        conversation_id = self.active_conversation_id()
        now = now_iso()
        self._conn.execute("BEGIN")
        try:
            for position, call in enumerate(calls):
                self._conn.execute(
                    "INSERT INTO tool_calls (conversation_id, turn_id, tool, server, effect,"
                    " args_summary, ok, duration_ms, error, approval, position, created_at, files)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        conversation_id,
                        turn_id,
                        call.tool,
                        call.server,
                        call.effect,
                        call.args_summary,
                        1 if call.ok else 0,
                        call.duration_ms,
                        _clip(call.error, TOOL_ERROR_CHARS),
                        call.approval,
                        position,
                        now,
                        # The files this call saved, as absolute paths in JSON. Written here and not
                        # re-derived later: this is the one moment the exact paths are known — the
                        # runner resolved them against the scratch directory a moment earlier — and
                        # ``args_summary`` beside it is a scrubbed rendering for an approval card.
                        json.dumps(list(call.files), ensure_ascii=False),
                    ),
                )
            self._conn.execute("COMMIT")
        except sqlite3.Error:
            with contextlib.suppress(sqlite3.Error):
                self._conn.execute("ROLLBACK")
            raise

    # ---------------------------------------------------------------------- reading

    def transcript(self, limit: int = TRANSCRIPT_LIMIT) -> list[StoredMessage]:
        """The most recent rows, oldest first — what the UI paints on connect."""
        rows = self._conn.execute(
            "SELECT id, conversation_id, turn_id, role, content, state, model, finish_reason,"
            " created_at FROM messages WHERE conversation_id = ? ORDER BY id DESC LIMIT ?",
            (self.active_conversation_id(), limit),
        ).fetchall()
        return [StoredMessage(**dict(row)) for row in reversed(rows)]

    def transcript_calls(
        self,
        turn_ids: tuple[str, ...],
        limit: int = TRANSCRIPT_TOOL_CALLS_LIMIT,
    ) -> tuple[TranscriptToolCall, ...]:
        """The calls those turns made, oldest first, bounded from the **newest** end.

        One statement, not one per turn: the frame paints up to ``TRANSCRIPT_LIMIT`` rows and a
        conversation whose every turn reached for a tool would otherwise turn one connect into fifty
        queries. The ``IN`` list is built from turn ids this store read a moment earlier, and the
        only thing interpolated into the SQL is the run of ``?`` marks.

        The bound keeps the newest, because the question a reconnecting window is asking is "what
        was this conversation doing", and the answer to that is at the bottom of it. What fell off
        the front stays in the database — this is a frame bound, not a record bound, and the
        difference is the same one ``EXPORT_MESSAGE_LIMIT`` draws for an export.
        """
        wanted = tuple(turn_id for turn_id in turn_ids if turn_id)
        if not wanted:
            return ()
        marks = ", ".join("?" for _ in wanted)
        rows = self._conn.execute(
            f"SELECT turn_id, tool, server, effect, args_summary, ok, duration_ms, error, approval,"
            f" created_at FROM tool_calls WHERE conversation_id = ? AND turn_id IN ({marks})"
            " ORDER BY id DESC LIMIT ?",
            (self.active_conversation_id(), *wanted, limit),
        ).fetchall()
        return tuple(
            TranscriptToolCall(
                turn_id=str(row["turn_id"]),
                tool=str(row["tool"]),
                server=str(row["server"]),
                # The CHECK on the table is what makes this an `Effect`; the cast is where that
                # coupling is stated to the checker instead of assumed by it.
                effect=cast(Effect, str(row["effect"])),
                args_summary=str(row["args_summary"]),
                ok=bool(row["ok"]),
                duration_ms=int(row["duration_ms"]),
                error=str(row["error"]),
                approval=str(row["approval"]),
                created_at=str(row["created_at"]),
            )
            for row in reversed(rows)
        )

    @staticmethod
    def _within_text_budget(rows: list[StoredMessage]) -> list[StoredMessage]:
        """The newest run of rows whose text fits one frame, still oldest first.

        Cut from the front, which is the end ``TRANSCRIPT_LIMIT`` already cuts: the frame that
        arrives is a shorter window over the same log rather than a hole in the middle of one, and
        ``truncated`` — computed from the row count afterwards — says "earlier messages are not
        shown" about the rows this budget removed as honestly as it says it about the rows the limit
        removed. Nothing is deleted from the table; the export path reads the same rows in full.
        """
        used = sum(len(row.content.encode("utf-8")) for row in rows)
        while rows and used > TRANSCRIPT_TEXT_BUDGET_BYTES:
            used -= len(rows.pop(0).content.encode("utf-8"))
        return rows

    def transcript_payload(self, limit: int = TRANSCRIPT_LIMIT) -> ConversationTranscript:
        """The stored log as a wire payload — what a fresh page paints on connect.

        The text is the raw record, with no ``INTERRUPTED_MARKER``: the marker is what the
        *model* is told, and putting it in the UI's copy would show the user words they
        never saw. ``state`` carries the same fact in a form the UI can render.

        A picture the answer points at is **re-derived from the row's text** rather than stored
        beside it. That is what keeps this row's record what the model said — the append-only rule
        in this module's docstring is about the text, and a picture is a fact about the disk on the
        day it is read. The cost is one `stat` and one read per reference per connect, which for
        the charts this produces (tens of kilobytes) is nothing beside the socket write it pays for.

        The calls those turns made ride the same frame (ADR-111), bounded by
        :meth:`transcript_calls`. They are the reason a restart stops being a loss: the words came
        back off this table before, and nothing else did. They are **not** re-derived from the text
        the way a picture is, because they are not a claim about the disk — they are a record of
        what this process did, made at the moment it did it, and a person deciding whether to trust
        an assistant that has been driving their mouse is entitled to the record rather than to an
        inference from its own prose about it.

        The pictures of one frame share one budget, and the budget is not redundant with the
        per-answer one: ``__main__.py`` derives the socket's frame ceiling from the picture
        ceilings, and fifty rows of unbounded pictures is a frame the transport refuses — a refusal
        that would arrive as a dropped connection rather than as a sentence. It is filled from the
        **newest** row backwards, because the picture a person is looking at when they open a
        conversation is at the bottom of it, and a row's pictures are dropped whole rather than one
        at a time, because half a chart is not a thing and a row showing one of its two with no
        word about the other has to be re-read to be understood.

        The **words** of the frame are bounded the same way and from the same end, for the same
        reason and by a budget of their own — see :data:`TRANSCRIPT_TEXT_BUDGET_BYTES`. Fifty
        rows of 32 000-character messages are a frame the transport refuses just as surely as fifty
        pictures are; the row limit bounds rows, and rows are not bytes.
        """
        rows = self._within_text_budget(self.transcript(limit))
        names = (
            self._attachments.names_for_message(tuple(row.id for row in rows))
            if self._attachments is not None
            else {}
        )
        # Only an answer can point at a picture this process reads. The person's own words are shown
        # verbatim, and a message they typed is not a claim about a file this app should open.
        found = {
            row.id: (
                self._answer_pictures(row.content)
                if self._answer_pictures is not None and row.role == "assistant"
                else AnswerPictures()
            )
            for row in rows
        }
        budget = MAX_ANSWER_IMAGE_TOTAL_BYTES
        over: set[int] = set()
        for row in reversed(rows):
            used = sum(image.size_bytes for image in found[row.id].images)
            if used > budget:
                over.add(row.id)
            else:
                budget -= used
        return ConversationTranscript(
            conversation_id=self.active_conversation_id(),
            messages=tuple(
                TranscriptMessage(
                    role=row.role,
                    text=row.content,
                    state=row.state,
                    turn_id=row.turn_id,
                    model=row.model,
                    created_at=row.created_at,
                    attachments=names.get(row.id, ()),
                    images=() if row.id in over else found[row.id].images,
                    picture_problems=(
                        (*found[row.id].problems, frame_budget_problem())
                        if row.id in over
                        else found[row.id].problems
                    ),
                )
                for row in rows
            ),
            # The activity of exactly these rows, so a window painting a conversation it never
            # watched also knows what that conversation did.
            tool_calls=self.transcript_calls(
                tuple(str(row.turn_id) for row in rows if row.turn_id is not None)
            ),
            # Asserted, not guessed: "earlier messages are not shown" is only honest if the
            # count behind it is real.
            truncated=self.count() > len(rows),
        )

    def history_for_model(self, limit: int) -> list[Message]:
        """Recent history in the shape the provider takes, oldest first.

        The state rules mirror ``TurnRuntime._record`` so a restarted backend hands the
        model the same context it would have had in memory: a cancelled answer is present
        and marked as truncated, a failed one is absent. Keeping the marker in one place
        (``INTERRUPTED_MARKER``) is what makes that a fact rather than a hope.

        The ``<attached-files>`` block is rebuilt here for the same reason, and that is why the
        block is a function and not a string the runtime happens to be holding: a file attached
        three turns ago is only useful if a later turn can still be told where the copy is. It is
        rebuilt from the attachment rows and not from the message text, because the text never
        held it — the log keeps what the person typed.
        """
        rows = self._conn.execute(
            "SELECT role, content, state, turn_id FROM messages WHERE conversation_id = ?"
            " AND state != 'failed' ORDER BY id DESC LIMIT ?",
            (self.active_conversation_id(), limit),
        ).fetchall()
        turn_ids = tuple(str(row["turn_id"]) for row in rows if row["turn_id"])
        attached: dict[str, tuple[Attachment, ...]] = {}
        if self._attachments is not None:
            attached = self._attachments.attachments_for_turns(turn_ids)
        unfinished = self._unfinished_calls(turn_ids)
        history: list[Message] = []
        for row in reversed(rows):
            content = row["content"]
            if row["state"] == "cancelled" and row["role"] == "assistant":
                content = f"{content}{INTERRUPTED_MARKER}"
            if row["role"] == "user":
                # Hung on the question, not on the answer, for one reason: a turn that was stopped
                # mid-call may have no assistant row at all, and the fact the next turn needs is
                # true whether or not this one ever said anything. The ``<attached-files>`` block
                # below already uses this row as its host for the same reason — it is the row that
                # is always there.
                content += unfinished.get(str(row["turn_id"] or ""), "")
            files = attached.get(str(row["turn_id"] or ""))
            if row["role"] == "user" and files:
                content += attachment_block(
                    [
                        AttachedFile(
                            name=item.name,
                            path=item.path,
                            bytes=item.bytes,
                            media_type=item.media_type,
                            id=item.id,
                        )
                        for item in files
                    ]
                )
            history.append(Message(role=row["role"], content=content))
        return history

    def _unfinished_calls(self, turn_ids: tuple[str, ...]) -> dict[str, str]:
        """One block per turn, naming the calls that did not complete — see
        :func:`unfinished_calls_block` for why these are fed back at all.

        One statement for the whole window, for the reason ``transcript_calls`` gives: a history of
        thirty turns must not become thirty queries on every prompt. ``ok = 0`` is the whole filter,
        and it covers both kinds of unfinished — refused before it ran, and cut while it was in
        flight — because the row already carries which of the two sentences it is.
        """
        if not turn_ids:
            return {}
        marks = ", ".join("?" for _ in turn_ids)
        rows = self._conn.execute(
            f"SELECT turn_id, tool, args_summary, error FROM tool_calls"
            f" WHERE conversation_id = ? AND ok = 0 AND turn_id IN ({marks}) ORDER BY id",
            (self.active_conversation_id(), *turn_ids),
        ).fetchall()
        grouped: dict[str, list[tuple[str, str, str]]] = {}
        for row in rows:
            grouped.setdefault(str(row["turn_id"]), []).append(
                (str(row["tool"]), str(row["args_summary"]), str(row["error"]))
            )
        return {turn: unfinished_calls_block(calls) for turn, calls in grouped.items()}

    def count(self) -> int:
        return int(
            self._conn.execute(
                "SELECT COUNT(*) FROM messages WHERE conversation_id = ?",
                (self.active_conversation_id(),),
            ).fetchone()[0]
        )

    # ---------------------------------------------------------------------- history

    def list_conversations(self, *, limit: int = HISTORY_LIMIT, offset: int = 0) -> HistoryPage:
        """Every conversation this store holds that has anything in it, newest activity first.

        One statement, with the counts as subqueries rather than a loop of queries per row: the
        panel paints this on open, and a store with a few hundred conversations would otherwise
        turn one paint into a thousand round trips.

        The active conversation is read off ``self._conversation_id`` rather than through
        :meth:`active_conversation_id`, which would *create* one. A list command that wrote a row
        would be a read that changes what it is listing, and it would change it in the one way the
        panel is asking about.

        **A conversation nobody has spoken in is not history** (ADR-192, the person: "do not send
        to history an empty conversation"). The row is still born at the *New conversation* press —
        :meth:`new_conversation` stays eager, because ``append``, uploads and the resume law all
        need an append target the moment the first thing arrives — but the list and its ``total``
        carry the same predicate and claim only rows that hold at least one message. A pager whose
        total counts rows the list hides lies about its own page count, so both halves move
        together. Hiding is not deleting: export, load, delete and the resume law still see an
        empty conversation as a thing that exists; the list just no longer calls the press of a
        button a conversation.
        """
        active = self._conversation_id or ""
        has_messages = "EXISTS (SELECT 1 FROM messages m WHERE m.conversation_id = c.id)"
        total = int(
            self._conn.execute(
                f"SELECT COUNT(*) FROM conversations c WHERE {has_messages}"
            ).fetchone()[0]
        )
        rows = self._conn.execute(
            "SELECT c.id, c.created_at, c.updated_at,"
            "       (SELECT COUNT(*) FROM messages m WHERE m.conversation_id = c.id) AS messages,"
            "       (SELECT COUNT(*) FROM attachments a WHERE a.conversation_id = c.id)"
            "          AS attachments,"
            "       (SELECT COUNT(*) FROM episodes e WHERE e.conversation_id = c.id"
            "          AND e.consolidated_at IS NULL) AS episodes,"
            "       (SELECT m.content FROM messages m WHERE m.conversation_id = c.id"
            "          ORDER BY m.id LIMIT 1) AS snippet"
            "  FROM conversations c"
            f" WHERE {has_messages}"
            " ORDER BY c.updated_at DESC, c.id DESC LIMIT ? OFFSET ?",
            (limit, offset),
        ).fetchall()
        return HistoryPage(
            conversations=tuple(
                ConversationRow(
                    id=str(row["id"]),
                    created_at=str(row["created_at"]),
                    updated_at=str(row["updated_at"]),
                    messages=int(row["messages"] or 0),
                    snippet=_snippet(str(row["snippet"] or "")),
                    attachments=int(row["attachments"] or 0),
                    episodes=int(row["episodes"] or 0),
                    active=str(row["id"]) == active,
                )
                for row in rows
            ),
            total=total,
            limit=limit,
        )

    def messages_of(
        self, conversation_id: str, *, limit: int = EXPORT_MESSAGE_LIMIT
    ) -> list[StoredMessage]:
        """One conversation's whole log, oldest first — more than the transcript ever paints."""
        rows = self._conn.execute(
            "SELECT id, conversation_id, turn_id, role, content, state, model, finish_reason,"
            " created_at FROM messages WHERE conversation_id = ? ORDER BY id LIMIT ?",
            (conversation_id, limit + 1),
        ).fetchall()
        return [StoredMessage(**dict(row)) for row in rows[:limit]]

    def message_count(self, conversation_id: str) -> int:
        return int(
            self._conn.execute(
                "SELECT COUNT(*) FROM messages WHERE conversation_id = ?", (conversation_id,)
            ).fetchone()[0]
        )

    def has_conversation(self, conversation_id: str) -> bool:
        return (
            self._conn.execute(
                "SELECT 1 FROM conversations WHERE id = ?", (conversation_id,)
            ).fetchone()
            is not None
        )

    def scratch_paths_for_conversation(self, conversation_id: str) -> tuple[str, ...]:
        """Every file the browser tools saved for one conversation, as the runner recorded it.

        Read from ``tool_calls.files`` — the column written at the moment the call settled — and not
        from ``args_summary``, which is a scrubbed, truncated rendering meant for an approval card.
        Guessing at a path in order to unlink the file behind it is the wrong direction to be wrong
        in, which is the same reason ``store/attachments.py`` keeps its own ``path`` column.

        A row whose JSON will not parse contributes nothing rather than taking the whole read down:
        this is a cleanup path, and the files behind the other rows are still worth removing.
        """
        found: list[str] = []
        for row in self._conn.execute(
            "SELECT files FROM tool_calls WHERE conversation_id = ? AND files != '[]'",
            (conversation_id,),
        ).fetchall():
            try:
                named = json.loads(str(row["files"]))
            except ValueError:
                continue
            if isinstance(named, list):
                found.extend(str(item) for item in named if isinstance(item, str))
        return tuple(found)

    def discard_scratch(self, conversation_id: str) -> tuple[int, int, tuple[str, ...]]:
        """Throw away the scratch files one conversation left in the browser's directory.

        Returns (paths recorded, files removed, paths left behind). The three are reported apart
        because they answer different questions: "did this build look" is the first, "is the disk
        cleaner" is the second, and the third is the one a person needs in order to finish the job
        by hand. A build with no scratch object reports every path as left behind rather than
        pretending the count is zero — the rows say files exist, and a delete that answered "none"
        would be a delete that lied.

        Called when a conversation *ends*, which is not the same moment as when it is deleted:
        closing one and opening the next is the point at which nobody is still working with what the
        browser saved. A conversation reloaded from the history panel afterwards shows links to
        files that are no longer there, and that is the honest state of a scratch directory.
        """
        paths = self.scratch_paths_for_conversation(conversation_id)
        if not paths:
            return 0, 0, ()
        if self._scratch is None:
            return len(paths), 0, paths
        removed, left = self._scratch.remove_files(paths)
        return len(paths), removed, left

    def delete_conversation(self, conversation_id: str) -> Deletion:
        """Throw one conversation away: its rows, what cascades off them, and its files.

        Three things go, and the schema already decided they would. ``messages``, ``episodes`` and
        ``attachments`` all carry ``ON DELETE CASCADE`` on ``conversation_id`` — the first
        migration wrote those clauses before anything in the build could delete a row, on the
        reading that SECURITY.md §6's "deleting a conversation is a real delete" is a promise about
        the schema rather than about a button. ``facts`` deliberately do *not* cascade: a memory
        this person kept out of that conversation outlives it, with its evidence link cleared.

        The conversation being typed into is refused rather than deleted. The panel is a list of
        *older* conversations, and deleting the live one would leave a window showing rows that no
        longer exist and an append target that points at nothing.

        The files are unlinked after the delete commits, which is the only ordering where a failed
        delete leaves them alone. A copy that will not unlink is reported by path: the conversation
        is gone either way, and a leftover file is something the person has to be able to find.
        """
        if not _CONVERSATION_ID.match(conversation_id):
            return Deletion(
                conversation_id=conversation_id,
                problem="that is not a conversation id this build wrote",
            )
        if conversation_id == (self._conversation_id or ""):
            return Deletion(
                conversation_id=conversation_id,
                problem=(
                    "that is the conversation you are in — start a new one before deleting this one"
                ),
            )
        if not self.has_conversation(conversation_id):
            return Deletion(
                conversation_id=conversation_id,
                problem="no conversation with that id is stored here",
            )

        counts = self._conn.execute(
            "SELECT (SELECT COUNT(*) FROM messages WHERE conversation_id = ?) AS messages,"
            "       (SELECT COUNT(*) FROM episodes WHERE conversation_id = ?"
            "          AND consolidated_at IS NULL) AS episodes,"
            "       (SELECT COUNT(*) FROM attachments WHERE conversation_id = ?) AS attachments",
            (conversation_id, conversation_id, conversation_id),
        ).fetchone()
        # Read while the rows are still there: the paths are in the attachment rows, and the rows
        # are what the cascade is about to take.
        paths = (
            self._attachments.paths_for_conversation(conversation_id) if self._attachments else ()
        )
        # Same ordering, same reason, for the browser's scratch files: the paths are in the
        # ``tool_calls`` rows the cascade is about to take, so they are read here and unlinked
        # below, once the delete has committed.
        scratch_paths = self.scratch_paths_for_conversation(conversation_id)

        self._conn.execute("BEGIN")
        try:
            self._conn.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))
            self._conn.execute("COMMIT")
        except sqlite3.Error:
            with contextlib.suppress(sqlite3.Error):
                self._conn.execute("ROLLBACK")
            raise

        removed_files, files_left = (
            self._attachments.remove_files(paths) if self._attachments else (0, ())
        )
        # The scratch files go the same way, through the object that owns that directory rather
        # than through anything in this module. A build with no scratch object reports every path
        # as left behind: the rows it just deleted said those files exist, and a delete that
        # answered "nothing was on disk" would be a delete that lied about this machine.
        scratch_removed, scratch_left = (
            self._scratch.remove_files(scratch_paths) if self._scratch else (0, scratch_paths)
        )
        return Deletion(
            conversation_id=conversation_id,
            messages=int(counts["messages"] or 0),
            episodes=int(counts["episodes"] or 0),
            attachments=int(counts["attachments"] or 0),
            files_removed=removed_files,
            files_left=files_left,
            scratch_files=len(scratch_paths),
            scratch_removed=scratch_removed,
            scratch_left=scratch_left,
        )

    def export_markdown(self, conversation_id: str, dest_dir: Path) -> Export:
        """Write one conversation out as a markdown file the person can keep or send.

        The path is built here, from the conversation's own date and id, and never taken from the
        wire — the same rule ``store/attachments.py`` opens with, for the same reason: a name that
        arrives over a socket is a string, and the filesystem has no parameter binding. The id is
        in the filename so two exports of two conversations never land on each other, and the write
        is staged and renamed so the file is either complete or not there at all.
        """
        if not _CONVERSATION_ID.match(conversation_id):
            return Export(
                conversation_id=conversation_id,
                problem="that is not a conversation id this build wrote",
            )
        if not self.has_conversation(conversation_id):
            return Export(
                conversation_id=conversation_id,
                problem="no conversation with that id is stored here",
            )

        rows = self.messages_of(conversation_id)
        total = self.message_count(conversation_id)
        names = (
            self._attachments.names_for_message(tuple(row.id for row in rows))
            if self._attachments
            else {}
        )
        created = rows[0].created_at if rows else self._created_at_of(conversation_id)
        text = self._markdown(conversation_id, created, rows, names, truncated=total > len(rows))

        # Both halves of the name are already constrained: the id matched the pattern above, and the
        # date is the ten characters before the `T` of a timestamp this store wrote. There is no
        # client string in here at all, which is the property the check on the id exists to keep.
        stem = f"{created[:10]}-{conversation_id}" if created else conversation_id
        dest_dir.mkdir(parents=True, exist_ok=True)
        target = dest_dir / f"{stem}.md"
        staging = target.with_name(f"{target.name}.part")
        try:
            staging.write_text(text, encoding="utf-8")
            os.replace(staging, target)
        except OSError as exc:
            with contextlib.suppress(OSError):
                staging.unlink()
            return Export(
                conversation_id=conversation_id,
                problem=f"the file could not be written: {exc.strerror or exc}",
            )
        return Export(
            conversation_id=conversation_id,
            path=str(target),
            messages=len(rows),
            truncated=total > len(rows),
        )

    def load_refusal(self, conversation_id: str) -> str:
        """Why this conversation cannot be adopted, or ``""`` when it can.

        Split out from :meth:`load_conversation` because the server has to ask it **before** it
        stops a running turn: an answer destroyed to make room for a load that was then refused is
        an answer nobody asked to lose.

        Three refusals, all of them sentences rather than a status code. An id this build did not
        write is refused for the same reason a delete refuses it — the same string is used as part
        of a filename elsewhere, and a filename has no parameter binding. A conversation that is not
        here is refused because adopting it would point the append target at nothing and the next
        answer would be written into a row the list does not show. And the conversation already
        being written to is refused rather than treated as a no-op: a window that "loads" the
        conversation it is in would be told its transcript had been re-read, and the runtime would
        drop an in-memory history that may be ahead of the log.

        ``has_conversation`` is checked first so that ``active_conversation_id`` below cannot create
        a conversation while answering a question about one — the rule ``list_conversations`` states
        about reading the active id.
        """
        if not _CONVERSATION_ID.match(conversation_id):
            return "that is not a conversation id this build wrote"
        if not self.has_conversation(conversation_id):
            return "no conversation with that id is stored here"
        if conversation_id == self.active_conversation_id():
            return "that is the conversation you are already in"
        return ""

    def load_conversation(self, conversation_id: str) -> Loaded:
        """Move the append target onto a stored conversation, leaving the current one intact.

        The mirror of :meth:`start_conversation`, and it keeps that method's promise: nothing is
        deleted, nothing is written, and the conversation being left becomes material the
        consolidation pass reads. The only thing that changes is which row the next message is
        inserted against.

        ``updated_at`` deliberately does **not** move. It is the stamp of the last message written,
        and the list marks the append target with ``active`` whatever that stamp says — so loading a
        conversation from last March does not shuffle the list into an order the log never produced.
        The stamp moves on its own the moment anything is said in the adopted conversation.
        """
        problem = self.load_refusal(conversation_id)
        if problem:
            return Loaded(conversation_id=conversation_id, problem=problem)
        self._conversation_id = conversation_id
        return Loaded(conversation_id=conversation_id, messages=self.message_count(conversation_id))

    def _created_at_of(self, conversation_id: str) -> str:
        row = self._conn.execute(
            "SELECT created_at FROM conversations WHERE id = ?", (conversation_id,)
        ).fetchone()
        return str(row["created_at"]) if row else ""

    def _markdown(
        self,
        conversation_id: str,
        created_at: str,
        rows: list[StoredMessage],
        names: dict[int, tuple[str, ...]],
        *,
        truncated: bool,
    ) -> str:
        """The file's text.

        The header answers "which conversation is this and how complete is it" before anything
        else, because a markdown file with no provenance in it is indistinguishable from one
        somebody typed. A cancelled or failed answer is marked rather than dropped: the person
        watching a turn stop knows it stopped, and a transcript that quietly omits it reads as if
        the answer had never been asked for.
        """
        who = {"user": "You", "assistant": "Maximus", "system": "System"}
        parts = [
            f"# Maximus conversation — {created_at[:16].replace('T', ' ')} UTC",
            "",
            f"- Conversation: `{conversation_id}`",
            f"- Messages: {len(rows)}",
            f"- Exported: {now_iso()}",
            f"- Backend: Maximus {__version__}",
        ]
        if rows:
            parts.insert(4, f"- From {rows[0].created_at} to {rows[-1].created_at}")
        if truncated:
            parts.append(
                f"- **Only the first {len(rows)} messages are here** — this conversation holds"
                f" more than the export reads."
            )
        parts.append("")
        for row in rows:
            label = who.get(row.role, row.role)
            suffix = f" · {row.model}" if row.model else ""
            parts.append(f"## {label} — {row.created_at}{suffix}")
            parts.append("")
            if row.state == "cancelled":
                parts.append("> _This answer was stopped part way through._\n")
            elif row.state == "failed":
                parts.append("> _This answer failed._\n")
            parts.append(row.content)
            for name in names.get(row.id, ()):
                parts.append(f"\n*(attached file: {name})*")
            parts.append("")
        return "\n".join(parts).rstrip() + "\n"
