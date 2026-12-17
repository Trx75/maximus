"""A file the person attached to a message, and where its bytes went.

The rule this module exists to keep: **the client sends a name and bytes; the backend decides the
path.** A path that arrived over the socket would be a path this process trusts with its own disk,
and the name a browser reports is a display string, not a location — WebView2 hands the page a file
*name* and no directory at all (the shell is granted no Tauri capabilities, so there is no native
dialog that could report one). So the bytes are written under the attachments directory with a name
this module chose, and the path the model is later handed is that path and nothing else.

Two consequences worth stating rather than discovering:

* The file the model opens is **a copy**, in a directory this app owns. The person's original is
  never opened by this process, and deleting the copy cannot damage what they attached.
* Nothing here reads the bytes **to act on them**. An attachment is stored and named; reaching
  inside a text or code file takes a tool, and the only tool that can read a file on this machine
  is ``shell_run``, which is confirm-first. That is the whole reason attaching a file is not new
  reach — see SECURITY.md §3 for what happens once those bytes are read and end up in front of
  the model. One reading is now made as part of sending, and it changes nothing about the rules
  above: :func:`model_image_for` lifts a picture's bytes out of the copy to show them to the model
  as a picture (ADR-152). It sniffs the bytes, refuses types it cannot promise to send, and hands
  over base64 — it does not interpret, run, or route anything. A picture's content in front of a
  model is the same data-not-instructions surface SECURITY.md §3 describes, reached without the
  confirm-first click text files still require; that is the deliberate trade this module's doc-
  string records rather than hides.
"""

from __future__ import annotations

import base64
import contextlib
import hashlib
import os
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from ..answer_pictures import mime_of
from ..events import new_id, now_iso

#: Per file, before base64. A conversation is a discussion, not a file share: the point is to hand
#: the model something it can read, and a model reading a 4 MB file through a shell tool is already
#: past what this is for. The cap is a refusal with a reason, not a truncation — a half-file the
#: model reads without knowing it is half is worse than a file that never arrived.
MAX_ATTACHMENT_BYTES = 4 * 1024 * 1024

#: Per message. More than this and the composer is a file manager.
MAX_ATTACHMENTS_PER_MESSAGE = 4

#: The ceiling on a picture whose bytes are shown to the model as a picture (ADR-152). The
#: upload ceiling above already bounds every file at 4 MiB before this is consulted; this one is
#: deliberately the *other* 2 MiB this codebase keeps — ``MAX_ANSWER_IMAGE_BYTES`` in
#: ``answer_pictures.py`` — for the same reason stated there. A vision encoder resamples a picture
#: to far fewer pixels than 2 MiB of JPEG carries, so bytes above this are mostly cost the request
#: pays and hardly any information the model can use.
#: ``test_the_model_picture_ceiling_is_the_answer_picture_ceiling`` pins the two numbers as the
#: same number instead of trusting this sentence.
MAX_MODEL_IMAGE_BYTES = 2 * 1024 * 1024

#: The picture types this send is promised to survive (ADR-152): the window's paintable set minus
#: svg and avif. The sandbox that makes ``<svg>`` safe inside an ``<img>`` says nothing about the
#: model's side, where there is no renderer to sandbox, and avif support across the vision APIs
#: these providers front is not uniform enough to promise. A picture that misses the cut is not a
#: failed turn: its text line in the prompt block says it was not shown, and the copy and path
#: are still named for anything a tool can legitimately do with the bytes.
MODEL_IMAGE_MIME = frozenset({"image/png", "image/jpeg", "image/gif", "image/webp"})

#: Per conversation, and the reason it exists is the directory rather than the prompt. A
#: conversation's files are only ever removed with the conversation itself
#: (:meth:`AttachmentStore.delete_for_conversation`), so while a conversation is open a bound is
#: what stops it accumulating every file it was ever shown, forever. The advice that comes back
#: with the refusal is the honest one: start a new conversation.
MAX_ATTACHMENTS_PER_CONVERSATION = 32

# A display name is a string the UI prints and the model is told about. It is never used to build a
# path, but it is still worth keeping free of control characters and of the shapes that make a
# terminal or a shell do something surprising when the name is echoed back.
_MAX_NAME_CHARS = 180
_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f​‎‏]")
#: A suffix is kept only if it looks like one: short, alphanumeric, no separators.
_SUFFIX = re.compile(r"^\.[A-Za-z0-9]{1,8}$")

#: Windows device names. A file the model is told to open called `CON` is a file that hangs the
#: thing that tries to open it, and the name arrives from a browser, where it is perfectly legal.
_RESERVED = frozenset(
    {
        "con",
        "prn",
        "aux",
        "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)


class AttachmentRejected(Exception):
    """A file this build will not take. The message is shown to the person, so it says what
    happened and not merely that something was refused."""


@dataclass(frozen=True)
class Attachment:
    """One stored file: the row, and the path this process wrote it to."""

    id: str
    conversation_id: str
    name: str
    path: str
    bytes: int
    sha256: str
    media_type: str
    created_at: str
    message_id: int | None = None
    turn_id: str | None = None
    #: This file's place among the files this conversation has taken in, counting from one. The
    #: id is random, so it orders nothing; without this the transcript and a replayed prompt would
    #: show a person's files in an order that changes when the table is rebuilt.
    position: int = 0

    def display(self) -> str:
        return f"{self.name} ({self.bytes:,} bytes)"


def display_name(reported: str) -> str:
    """The name we will show and tell the model about, from whatever the page reported.

    Only the last component of anything that arrives is kept, so a name carrying a path — real or
    invented — cannot steer where the file goes or make the transcript look like a directory
    listing.
    """
    tail = reported.replace("\\", "/").rsplit("/", 1)[-1]
    tail = _CONTROL_CHARS.sub(" ", tail).strip()
    tail = " ".join(tail.split())
    if not tail or tail in {".", ".."}:
        raise AttachmentRejected("the file has no usable name")
    if tail.lower().split(".")[0] in _RESERVED:
        tail = f"_{tail}"
    if len(tail) > _MAX_NAME_CHARS:
        # Keep the end: an extension cut off at 180 characters is a file the model cannot tell the
        # type of, and the beginning of a long name is the least informative part of it.
        tail = f"…{tail[-_MAX_NAME_CHARS:]}"
    return tail


def _suffix_of(name: str) -> str:
    suffix = Path(name).suffix.lower()
    return suffix if _SUFFIX.match(suffix) else ""


def model_image_for(attachment: Attachment) -> tuple[str, str] | None:
    """What the copy's **bytes** say about showing it to the model (ADR-152), three ways:

    * ``(media_type, base64)`` — a picture this send carries, and the model sees.
    * ``(media_type, "")`` — a picture of a sendable type that is too large to send. The type
      still rides along so the prompt block can say *"its picture was too large to show you"*
      instead of silently describing a photograph as some other kind of file.
    * ``None`` — not a picture of a type this send promises (svg, avif, or the file named
      ``chart.png`` whose first eight bytes are not a PNG signature), or the copy stopped
      existing. The name and path in the block are still true; only the copy changed.

    The bytes decide, never the suffix or the type the page reported — the same rule
    ``answer_pictures.py`` applies in the other direction, and now literally the same sniffing
    function. This read is the one exception this module's "nothing here reads the bytes" rule
    makes, and it stays narrow: no interpretation, no routing, one ceiling.
    """
    path = Path(attachment.path)
    try:
        with path.open("rb") as handle:
            head = handle.read(32)
            mime = mime_of(head)
            if mime not in MODEL_IMAGE_MIME:
                return None
            # One read to the ceiling plus one byte: the byte that tips the file over is read on
            # purpose, so "too large" is measured from what was read rather than from a
            # ``stat`` that a file swapped between calls could move under.
            data = head + handle.read(MAX_MODEL_IMAGE_BYTES + 1)
    except OSError:
        return None
    if len(data) > MAX_MODEL_IMAGE_BYTES:
        return mime, ""
    return mime, base64.b64encode(data).decode("ascii")


class AttachmentStore:
    """Writes attached files under one directory and keeps a row for each."""

    def __init__(self, conn: sqlite3.Connection, root: Path) -> None:
        self._conn = conn
        #: Everything this module ever writes lives under here, one subdirectory per conversation.
        self._root = root

    @property
    def root(self) -> Path:
        return self._root

    def save(
        self, *, conversation_id: str, name: str, data: bytes, media_type: str = ""
    ) -> Attachment:
        """Take one file. Raises ``AttachmentRejected`` rather than writing something odd."""
        if not data:
            raise AttachmentRejected("the file is empty")
        if len(data) > MAX_ATTACHMENT_BYTES:
            raise AttachmentRejected(
                f"the file is {len(data):,} bytes and the limit is {MAX_ATTACHMENT_BYTES:,}"
            )
        taken = self.count_for_conversation(conversation_id)
        if taken >= MAX_ATTACHMENTS_PER_CONVERSATION:
            raise AttachmentRejected(
                f"this conversation already holds {taken} attached files — start a new "
                "conversation to attach more"
            )
        shown = display_name(name)
        attachment_id = new_id("att")
        directory = self._root / conversation_id
        directory.mkdir(parents=True, exist_ok=True)
        target = directory / f"{attachment_id}{_suffix_of(shown)}"

        # Write-then-rename: a file that appears complete or not at all. A half-written attachment
        # the model then reads is a silent lie about its own contents.
        staging = target.with_name(f"{target.name}.part")
        staging.write_bytes(data)
        os.replace(staging, target)

        now = now_iso()
        record = Attachment(
            id=attachment_id,
            conversation_id=conversation_id,
            name=shown,
            path=str(target),
            bytes=len(data),
            sha256=hashlib.sha256(data).hexdigest(),
            media_type=media_type.strip()[:120],
            created_at=now,
            # The count the cap check just took doubles as the ordinal: this is the file number
            # `taken + 1` this conversation has taken in, and nothing here deletes a row, so it
            # cannot collide with an earlier one.
            position=taken + 1,
        )
        try:
            self._conn.execute(
                "INSERT INTO attachments (id, conversation_id, message_id, turn_id, name,"
                " path, bytes, sha256, media_type, created_at, position)"
                " VALUES (?, ?, NULL, NULL, ?, ?, ?, ?, ?, ?, ?)",
                (
                    record.id,
                    conversation_id,
                    record.name,
                    record.path,
                    record.bytes,
                    record.sha256,
                    record.media_type,
                    record.created_at,
                    record.position,
                ),
            )
        except sqlite3.Error:
            # The row is what makes the file findable. A file on disk with no row is an orphan
            # nobody can name, so the file goes with the failed insert.
            with contextlib.suppress(OSError):
                target.unlink()
            raise
        return record

    def count_for_conversation(self, conversation_id: str) -> int:
        """How many files this conversation has ever taken in, rows and not files on disk."""
        return int(
            self._conn.execute(
                "SELECT COUNT(*) FROM attachments WHERE conversation_id = ?",
                (conversation_id,),
            ).fetchone()[0]
        )

    def paths_for_conversation(self, conversation_id: str) -> tuple[str, ...]:
        """Where this conversation's copies are, read **before** its rows go away.

        Split out from :meth:`remove_files` for one reason: the paths live in the rows, and the
        rows go in a transaction that must not be holding open while the disk is being touched.
        So the read happens first, the rows are deleted second, and the unlinking happens once the
        delete is committed — which is the only ordering in which a failed delete leaves the files
        alone.
        """
        return tuple(
            str(row["path"])
            for row in self._conn.execute(
                "SELECT path FROM attachments WHERE conversation_id = ?", (conversation_id,)
            ).fetchall()
        )

    def remove_files(self, paths: tuple[str, ...]) -> tuple[int, tuple[str, ...]]:
        """Unlink copies this store wrote. Returns (files removed, paths left behind).

        This is the half of the history panel's delete that reaches the disk. The
        ``ON DELETE CASCADE`` on ``attachments.conversation_id`` takes the *row*, which is only the
        record that a file exists; the copy this process wrote of somebody's document stays where it
        is unless someone unlinks it, and SECURITY.md §6's promise that deleting a conversation is a
        real delete is false until that happens.

        A path is honoured only if it sits under this store's own root. The rows are written by
        :meth:`save`, so a path outside the tree means the database was edited by something other
        than this build, and deleting a file this module never wrote is not what a conversation
        delete is for. A file that will not unlink is reported by path rather than swallowed: the
        conversation is gone either way, and a leftover copy is a thing the person has to be able to
        find.
        """
        root = self._root.resolve()
        removed = 0
        left: list[str] = []
        directories: list[Path] = []
        for raw in paths:
            path = Path(raw)
            try:
                resolved = path.resolve()
            except OSError:
                left.append(raw)
                continue
            if not resolved.is_relative_to(root):
                continue
            if not resolved.is_file():
                continue
            try:
                resolved.unlink()
            except OSError:
                left.append(str(resolved))
                continue
            removed += 1
            directories.append(resolved.parent)
        # A conversation's files live in a directory named after it, so an empty one afterwards is
        # this module's own litter rather than something the person put there. ``rmdir`` only ever
        # removes an empty directory, which is what makes it safe to try unconditionally.
        for directory in dict.fromkeys(directories):
            with contextlib.suppress(OSError):
                directory.rmdir()
        return removed, tuple(left)

    def get(self, attachment_id: str) -> Attachment | None:
        row = self._conn.execute(
            "SELECT id, conversation_id, message_id, turn_id, name, path, bytes, sha256,"
            " media_type, created_at, position FROM attachments WHERE id = ?",
            (attachment_id,),
        ).fetchone()
        return self._row(row) if row else None

    def resolve(
        self, attachment_ids: tuple[str, ...], conversation_id: str
    ) -> tuple[Attachment, ...]:
        """The stored files behind ids a client named, in the order they were named.

        Two things are checked here rather than trusted: the id must exist, and it must belong to
        the conversation that is now speaking. An id from another conversation is not a typo worth
        honouring — it is one process's user naming another's file.
        """
        found: list[Attachment] = []
        for attachment_id in attachment_ids[:MAX_ATTACHMENTS_PER_MESSAGE]:
            record = self.get(attachment_id)
            if record is None or record.conversation_id != conversation_id:
                continue
            if not Path(record.path).is_file():
                continue
            found.append(record)
        return tuple(found)

    def link_turn(self, attachment_ids: tuple[str, ...], *, message_id: int, turn_id: str) -> None:
        """Say which message these files arrived with.

        This is the one UPDATE this area of the schema issues, and it is not a rewrite of history:
        the row was written when the file landed, and this only fills in a fact that did not exist
        at that moment. ``message_id IS NULL`` is what makes that true. A client may name the same
        ids on a later message — the composer keeps the chips of a message that failed to send, and
        a retry that then succeeds links them again — and without the guard the second link moves
        the file off the message that really carried it, so the transcript of the first message
        loses its attachment and the turn it points at is the wrong one.
        """
        if not attachment_ids:
            return
        marks = ",".join("?" for _ in attachment_ids)
        self._conn.execute(
            f"UPDATE attachments SET message_id = ?, turn_id = ? "
            f"WHERE id IN ({marks}) AND message_id IS NULL",
            (message_id, turn_id, *attachment_ids),
        )

    def names_for_message(self, message_ids: tuple[int, ...]) -> dict[int, tuple[str, ...]]:
        """Display names grouped by the message they belong to — what the transcript paints."""
        if not message_ids:
            return {}
        marks = ",".join("?" for _ in message_ids)
        rows = self._conn.execute(
            f"SELECT message_id, name FROM attachments WHERE message_id IN ({marks})"
            " ORDER BY position",
            message_ids,
        ).fetchall()
        grouped: dict[int, list[str]] = {}
        for row in rows:
            grouped.setdefault(int(row["message_id"]), []).append(str(row["name"]))
        return {key: tuple(value) for key, value in grouped.items()}

    def attachments_for_turns(self, turn_ids: tuple[str, ...]) -> dict[str, tuple[Attachment, ...]]:
        """The files behind past turns, for rebuilding what the model was told about them.

        A file that is no longer on disk is left out rather than named. A prompt that hands the
        model a path it cannot open is worse than one that does not mention the file: the first
        sends it chasing a location that stopped existing, the second is just a conversation where
        a file is no longer in play. The transcript still shows the name — the person attached it,
        and that stays true however long the copy sits around.

        This is the only turn-grouped read on purpose. The first draft of this module had two more
        beside it, nothing called either, and one of them contained a SQL syntax error that no test
        could have caught because nothing ever ran it.
        """
        if not turn_ids:
            return {}
        marks = ",".join("?" for _ in turn_ids)
        rows = self._conn.execute(
            f"SELECT id, conversation_id, message_id, turn_id, name, path, bytes, sha256,"
            f" media_type, created_at, position FROM attachments WHERE turn_id IN ({marks})"
            " ORDER BY position",
            turn_ids,
        ).fetchall()
        grouped: dict[str, list[Attachment]] = {}
        for row in rows:
            record = self._row(row)
            if not Path(record.path).is_file():
                continue
            grouped.setdefault(str(row["turn_id"]), []).append(record)
        return {key: tuple(value) for key, value in grouped.items()}

    @staticmethod
    def _row(row: sqlite3.Row) -> Attachment:
        return Attachment(
            id=str(row["id"]),
            conversation_id=str(row["conversation_id"]),
            name=str(row["name"]),
            path=str(row["path"]),
            bytes=int(row["bytes"]),
            sha256=str(row["sha256"]),
            media_type=str(row["media_type"]),
            created_at=str(row["created_at"]),
            message_id=int(row["message_id"]) if row["message_id"] is not None else None,
            turn_id=str(row["turn_id"]) if row["turn_id"] else None,
            position=int(row["position"]),
        )
