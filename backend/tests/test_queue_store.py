"""The queue's rows: what a press wrote, and what the guards refuse (ADR-202).

``jobs/queue.py`` owns the decisions — seats, pauses, restarts — and its tests live in
``test_queue_engine.py``. This file pins the *table*, because the ask's promises outlive any
one process and the table is what they outlive in:

* **"Over the max, the job is paused" is a word in the row, not a feeling in the engine.**
  A pause a window cannot see is indistinguishable from a pause that never happened, and a
  restart has to find it. So ``queued``/``paused``/``running`` are guarded transitions, and
  every guard here is graded from the row the store answers back.
* **Whoever reaches a row first writes its ending.** Two paths closing one row is the race
  the ``WHERE`` clauses lose on purpose — the second ``finish`` answers False and history
  keeps the first sentence.
* **The conversation is the load path, and the row survives losing it.** v17 points
  ``conversation_id`` at ``conversations`` with a ``SET NULL``: delete the worker's
  transcript from History and the row stays, with its prompt and its ending and no way to
  open what is gone. The FK is pinned as an error, and the surviving row is pinned next to
  it, because the CHECK and the promise are the same column seen from two sides.
* **The counts are the table's totals, not the window the panel was handed.** Past
  ``QUEUE_LIMIT`` rows a count taken off ``rows()`` shrinks as the list scrolls; the chip's
  number comes from ``waiting_count`` and this file says so with more rows than the window.

The clock is the store's parameter (``now=``), so every stamp asserted here is one the test
wrote — the same law ``test_jobs_store.py`` states for its tables. The FK being live
(``connect`` turns ``foreign_keys`` on) shapes the fixtures too: every conversation these
rows point at was opened by ``create_quiet_conversation`` for real, because a pointing row
with nothing to point at is exactly the shape the constraint exists to refuse.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from maximus.store.conversations import ConversationStore
from maximus.store.db import connect, migrate
from maximus.store.migrations import MIGRATIONS
from maximus.store.queue import QUEUE_LIMIT, QueueStore


@pytest.fixture
def conn(tmp_path: Path) -> Iterator[object]:
    connection = connect(tmp_path / "maximus.db")
    migrate(connection)
    yield connection
    connection.close()


class Stamps:
    """The clock the store stamps its rows with, moved by the test.

    The queue is an ordering — the panel reads newest first, the pump walks oldest first —
    and a store that stamps from the wall clock cannot be asked which row is which.
    """

    def __init__(self, start: datetime) -> None:
        self._at = start

    def advance(self, seconds: float) -> None:
        self._at += timedelta(seconds=seconds)

    def iso(self) -> str:
        return self._at.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


@pytest.fixture
def stamps() -> Stamps:
    # tz-aware, not naive: ``Stamps.iso`` converts with ``astimezone(UTC)``, and a naive
    # datetime is *local* to that conversion — this machine sits on Europe/Paris, and the
    # first take of these pins read 08:00Z where it asserted 09:00Z. The instant is written
    # in UTC so the exact strings below hold on any machine, at any offset.
    return Stamps(datetime(2026, 11, 24, 9, 0, tzinfo=UTC))


@pytest.fixture
def queue(conn, stamps: Stamps) -> QueueStore:
    return QueueStore(conn, now=stamps.iso)


@pytest.fixture
def conversations(conn) -> ConversationStore:
    return ConversationStore(conn)


def seat(store: QueueStore, transcripts: ConversationStore, prompt: str) -> str:
    """A row that has taken a seat — the shape ``attach_turn`` writes, built in one call.

    The conversation is opened for real: the v17 FK is on, and a row naming a transcript
    nobody wrote is the orphan the constraint refuses (pinned as an error below).
    """
    row = store.add(prompt)
    conversation_id = transcripts.create_quiet_conversation()
    store.attach_turn(row.id, turn_id=f"t_{row.id}", conversation_id=conversation_id)
    return row.id


# ---------------------------------------------------------------------------- the table


def test_the_queue_table_arrives_at_v17(conn) -> None:
    names = {
        str(row["name"])
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    }
    assert "queue_jobs" in names
    assert [step.name for step in MIGRATIONS].count("conversation queue") == 1


def test_the_status_check_is_a_column_constraint_not_only_a_python_one(conn, queue) -> None:
    # ``QueueStore.add`` refuses unknown statuses in Python, but the CHECK is what stands
    # between this table and anything that writes it without going through the store — the
    # six words spelled once, in the schema as well as in the code.
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO queue_jobs (id, prompt, status, created_at)"
            " VALUES ('q_forged', 'x', 'half-done', '2026-11-24T09:00:00Z')"
        )


def test_a_pressed_prompt_opens_a_queued_row(queue) -> None:
    row = queue.add("recount the downloads folder")
    assert row.id.startswith("q_")
    assert row.status == "queued"
    # The conversation is opened WITH the worker, not before it: a row nobody has started has
    # no transcript yet, and a pointer to one that does not exist would be the FK error below.
    assert row.conversation_id is None
    assert row.turn_id == ""
    assert row.created_at == "2026-11-24T09:00:00.000Z"
    assert row.started_at == ""
    assert row.finished_at == ""
    assert row.output == ""
    assert row.error == ""
    assert row.truncated is False
    assert row.open is True


# ------------------------------------------------------------------- the seat transitions


def test_a_row_takes_a_seat_by_naming_its_turn_and_its_conversation(
    queue, conversations: ConversationStore
) -> None:
    row = queue.add("read the invoices")
    conversation_id = conversations.create_quiet_conversation()
    assert queue.attach_turn(row.id, turn_id="t_first", conversation_id=conversation_id)
    seen = queue.get(row.id)
    assert seen is not None
    assert seen.status == "running"
    assert seen.turn_id == "t_first"
    assert seen.conversation_id == conversation_id
    assert seen.started_at == "2026-11-24T09:00:00.000Z"


def test_only_a_waiting_row_can_take_a_seat(queue, conversations: ConversationStore) -> None:
    # ``paused`` is a seat half-taken — the engine pulled it back, not the person — so the
    # resume law says a paused row may attach again. A CLOSED row may not: a second worker
    # for a finished job is the row rewriting its own history.
    paused = queue.add("paused one")
    queue.set_status(paused.id, status="paused", expect=("queued",))
    assert queue.attach_turn(
        paused.id, turn_id="t_back", conversation_id=conversations.create_quiet_conversation()
    )
    again = queue.get(paused.id)
    assert again is not None and again.turn_id == "t_back"

    done = seat(queue, conversations, "finished one")
    assert queue.finish(done, status="done")
    assert not queue.attach_turn(
        done, turn_id="t_second", conversation_id=conversations.create_quiet_conversation()
    )


def test_a_row_cannot_point_at_a_transcript_nobody_opened(conn, queue) -> None:
    # The FK is the sentence "the panel's click leads somewhere": a row ``running`` with a
    # conversation id that was never inserted is a load button that loads nothing.
    with pytest.raises(sqlite3.IntegrityError):
        queue.attach_turn(
            queue.add("orphan").id, turn_id="t_orphan", conversation_id="c_gone0000000001"
        )


def test_the_pause_needs_a_row_that_is_still_waiting(queue) -> None:
    row = queue.add("over the ceiling")
    assert queue.set_status(row.id, status="paused", expect=("queued",)) is True
    # A second pump pass must not "pause" a row that already says paused, and a cancelled row
    # never comes back: the ``expect`` guard is how the engine may race itself and lose.
    assert queue.set_status(row.id, status="paused", expect=("queued",)) is False
    assert queue.set_status(row.id, status="cancelled", expect=("queued",)) is False
    assert queue.set_status(row.id, status="cancelled", expect=("queued", "paused")) is True


def test_running_is_not_a_word_set_status_may_write(queue) -> None:
    # ``running`` belongs to ``attach_turn``, which names the turn and the conversation with
    # it. A bare status write that skipped both is the half-start this split exists to prevent.
    with pytest.raises(ValueError, match="not a waiting status"):
        queue.set_status(queue.add("sneak").id, status="running", expect=("queued",))


# ------------------------------------------------------------------------ the endings


def test_the_first_path_to_close_a_row_writes_the_ending(queue, conversations) -> None:
    job_id = seat(queue, conversations, "summarise the log")
    mid = queue.get(job_id)
    assert mid is not None and mid.finished_at == ""
    assert queue.finish(job_id, status="done", output="fourteen files") is True
    row = queue.get(job_id)
    assert row is not None
    assert row.status == "done"
    assert row.output == "fourteen files"
    assert row.truncated is False
    assert row.finished_at == "2026-11-24T09:00:00.000Z"
    # Whoever reaches the row first writes its ending — the jobs-store law, restated: the
    # second closer answers False and history keeps the first sentence whole.
    assert queue.finish(job_id, status="failed", error="too late") is False
    kept = queue.get(job_id)
    assert kept is not None and kept.status == "done" and kept.error == ""


def test_only_a_running_row_can_be_finished(queue) -> None:
    # A ``queued`` row has no worker to have ended; writing an ending onto it would be the
    # engine closing a row it never opened.
    assert queue.finish(queue.add("never started").id, status="done") is False


def test_the_closing_words_are_exactly_three(queue, conversations) -> None:
    # ``paused`` is not an ending and ``interrupted`` is not a status — a parked row is still
    # in play, which is the whole difference between this table and ``job_runs``.
    with pytest.raises(ValueError, match="not a closing status"):
        queue.finish(seat(queue, conversations, "x"), status="paused")


# ------------------------------------------------------------------ the restart's half


def test_a_worker_that_died_with_the_process_parks_rather_than_closes(queue, conversations) -> None:
    dead = seat(queue, conversations, "half-written report")
    finished = seat(queue, conversations, "already done")
    assert queue.finish(finished, status="done")
    waiting = queue.add("has not started")

    corpses = queue.abandon_interrupted(reason="the process that started this worker is gone")
    assert corpses == [dead]
    row = queue.get(dead)
    assert row is not None
    assert row.status == "paused"
    assert row.error == "the process that started this worker is gone"
    # ``finished_at`` stays empty on purpose: the row has not ended, it is waiting — parking
    # it as ended would be the store contradicting the pump that is about to re-run it.
    assert row.finished_at == ""
    assert row.turn_id != ""  # the stale id stands, explained by the error sentence
    assert queue.get(waiting.id) is not None and queue.get(waiting.id).status == "queued"
    # ``seat`` answers the row's id, not the row — the ids is what every method here takes.
    assert queue.get(finished) is not None and queue.get(finished).status == "done"
    # And the parked row is a row again: the resume the promise promises, back into the
    # transcript it already had — one job reads as one exchange, not one per crash.
    assert queue.attach_turn(
        dead, turn_id="t_again", conversation_id=row.conversation_id or "c_missing00000001"
    )


# ------------------------------------------------------------------- removing a row


def test_removing_a_row_takes_the_record_and_says_whether_it_was_there(queue) -> None:
    row = queue.add("old news")
    assert queue.remove(row.id) is True
    assert queue.get(row.id) is None
    assert queue.remove(row.id) is False


# ------------------------------------------------------------------------- the orders


def test_the_panel_reads_rows_newest_first(queue, stamps: Stamps) -> None:
    first = queue.add("first in")
    stamps.advance(1)
    second = queue.add("second in")
    stamps.advance(1)
    third = queue.add("third in")
    assert [row.id for row in queue.rows()] == [third.id, second.id, first.id]


def test_the_pump_walks_the_waiting_rows_oldest_first(queue, stamps: Stamps) -> None:
    # A queue that started its newest job first would starve whatever was pressed first —
    # and this order is the store's, so the pump's promise holds across processes.
    first = queue.add("press me first")
    stamps.advance(1)
    second = queue.add("press me second")
    assert [row.id for row in queue.waiting()] == [first.id, second.id]
    queue.set_status(second.id, status="paused", expect=("queued",))
    # Only ``queued`` rows are on the starting list; paused rows wait for the pump to pull
    # them back, oldest first on their own list.
    assert [row.id for row in queue.waiting()] == [first.id]
    assert [row.id for row in queue.paused()] == [second.id]


def test_rows_stamped_in_one_clock_tick_keep_their_press_order(queue, stamps: Stamps) -> None:
    # The clock never moves: this is what two prompts pressed in a breath look like for real,
    # because Windows quantises the wall clock to ~15.6 ms and both rows get one stamp. A
    # tie-break on the random ``id`` made the panel's newest-first a dice roll — the corpus
    # caught it on ``test_the_surface_counts_the_queue_not_the_starting_list``, and this pin
    # is the law the fix states: the ``seq`` column, not the hex, says which press is newer.
    first = queue.add("pressed first")
    second = queue.add("pressed second")
    third = queue.add("pressed third")
    assert first.created_at == third.created_at, "the fixture must plant one shared stamp"
    assert [row.id for row in queue.rows()] == [third.id, second.id, first.id]
    assert [row.id for row in queue.waiting()] == [first.id, second.id, third.id]
    queue.set_status(third.id, status="paused", expect=("queued",))
    assert [row.id for row in queue.paused()] == [third.id]


# ---------------------------------------------------------------------- honest counts


def test_the_running_count_counts_rows_not_the_paint(queue, conversations) -> None:
    assert queue.running_count() == 0
    seat(queue, conversations, "one")
    seat(queue, conversations, "two")
    assert queue.running_count() == 2


def test_the_waiting_count_spans_both_waiting_words(queue, conversations) -> None:
    queue.add("queued one")
    paused = queue.add("paused one")
    queue.set_status(paused.id, status="paused", expect=("queued",))
    seat(queue, conversations, "running one")
    done = seat(queue, conversations, "done one")
    queue.finish(done, status="done")
    assert queue.waiting_count() == 2
    assert len(queue.waiting()) == 1  # the pump's list is ``queued`` only...
    # ...the chip's count is not: it spans both waiting words.
    assert queue.waiting_count() == len(queue.waiting()) + len(queue.paused())


def test_the_waiting_count_outruns_the_surface_window(queue) -> None:
    # The chip says "N waiting". Past ``QUEUE_LIMIT`` rows the painted list is a window, and
    # a number read off that window would move when nobody pressed anything.
    for index in range(QUEUE_LIMIT + 5):
        queue.add(f"job number {index}")
    assert len(queue.rows()) == QUEUE_LIMIT
    assert queue.waiting_count() == QUEUE_LIMIT + 5


# --------------------------------------------------------- the conversation, seen from the row


def test_a_deleted_transcript_leaves_the_row_with_its_load_path_gone(
    conn, queue, conversations: ConversationStore
) -> None:
    # SECURITY.md §6 runs the other way from here: deleting a conversation is a real delete —
    # and this pin is the side the queue panel has to survive. The row keeps its prompt, its
    # ending and its stamps; only the pointer clears, and the panel paints no load button.
    conversation_id = conversations.create_quiet_conversation()
    job_id = queue.add("the worker's exchange").id
    queue.attach_turn(job_id, turn_id="t_whole", conversation_id=conversation_id)
    queue.finish(job_id, status="done")
    deletion = conversations.delete_conversation(conversation_id)
    assert deletion.problem == ""  # a quiet conversation is nobody's append target: deletable
    row = queue.get(job_id)
    assert row is not None
    assert row.conversation_id is None
    assert row.status == "done" and row.output == ""
    assert conversations.has_conversation(conversation_id) is False


def test_the_worker_conversation_is_not_where_the_person_is_typing(
    conn, conversations: ConversationStore
) -> None:
    # The quiet law, pinned at the seam the engine shares: ``create_quiet_conversation`` opens
    # a row without moving the append target, so the next typed turn lands in the human's
    # conversation and not in a stranger worker's transcript.
    mine = conversations.new_conversation()
    worker = conversations.create_quiet_conversation()
    assert worker != mine
    conversations.append(role="user", content="mine, not the worker's")
    rows = conn.execute(
        "SELECT conversation_id FROM messages WHERE content = ?", ("mine, not the worker's",)
    ).fetchall()
    assert [row["conversation_id"] for row in rows] == [mine]
