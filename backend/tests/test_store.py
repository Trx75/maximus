"""The storage layer on its own: migrations, pragmas, and the append-only rules.

Everything here runs against a real SQLite file in a tmp dir. An in-memory database would
skip exactly the things worth testing — WAL, file creation, and what survives a reopen.
"""

from __future__ import annotations

import base64
import sqlite3
from pathlib import Path

import pytest

from maximus.agent.runtime import INTERRUPTED_MARKER, TurnRecord
from maximus.answer_pictures import (
    MAX_ANSWER_IMAGE_TOTAL_BYTES,
    AnswerPictures,
    answer_pictures_hook,
    frame_budget_problem,
)
from maximus.events import ToolImage
from maximus.store import db as db_module
from maximus.store.attachments import AttachmentStore
from maximus.store.conversations import (
    SNIPPET_CHARS,
    TRANSCRIPT_LIMIT,
    TRANSCRIPT_TEXT_BUDGET_BYTES,
    ConversationStore,
    StoredMessage,
)
from maximus.store.db import SchemaTooNew, connect, current_version, migrate
from maximus.store.dream import DreamStore
from maximus.store.memory import MemoryStore
from maximus.store.migrations import LATEST_VERSION, MIGRATIONS, Migration


@pytest.fixture
def conn(tmp_path: Path):
    connection = connect(tmp_path / "maximus.db")
    migrate(connection)
    yield connection
    connection.close()


def store_of(conn) -> ConversationStore:
    return ConversationStore(conn)


# ------------------------------------------------------------------------ migrations


def test_migrations_create_the_schema_and_record_the_version(conn):
    tables = {
        row["name"]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert {"conversations", "messages", "schema_meta"} <= tables
    assert current_version(conn) == LATEST_VERSION


def test_migrations_are_idempotent(tmp_path: Path):
    conn = connect(tmp_path / "maximus.db")
    migrate(conn)
    migrate(conn)
    assert current_version(conn) == LATEST_VERSION
    conn.close()


def test_a_failed_migration_leaves_nothing_behind(tmp_path: Path, monkeypatch):
    """The per-step transaction, proven rather than assumed.

    The first version of the runner used ``executescript`` and failed with "cannot commit -
    no transaction is active": the script had already committed the half-built schema. This
    is the test that would have caught it first.
    """
    bad = Migration(
        1,
        "broken",
        ("CREATE TABLE half_built (id INTEGER)", "INSERT INTO nope VALUES (1)"),
    )
    monkeypatch.setattr(db_module, "MIGRATIONS", (bad,))
    conn = connect(tmp_path / "maximus.db")
    with pytest.raises(sqlite3.OperationalError):
        db_module.migrate(conn)

    tables = {
        row["name"]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert "half_built" not in tables, "a failed migration left its tables behind"
    assert current_version(conn) == 0, "a failed migration was recorded as applied"
    conn.close()


def test_the_job_interval_migration_keeps_the_run_log_it_was_never_asked_to_touch(
    tmp_path: Path, monkeypatch
):
    """v5 → v6 rebuilds the ``jobs`` table, and rebuilding it is how a run log used to die.

    A CHECK constraint cannot be widened in place, and the v5 one enumerates four frequencies, so
    the only way to accept ``minute`` is to build a new ``jobs``, copy the rows and drop the old
    one. With ``foreign_keys=ON`` — which every connection here sets — that DROP runs an implicit
    DELETE with ``ON DELETE CASCADE`` on ``job_runs.job_id`` attached, and the run log goes with
    the table. Measured on a copy of the v5 schema: three run rows in, **zero** out. The runner
    turns the pragma off for that one step; this is the test that says it worked, and that it cost
    nothing else.
    """
    monkeypatch.setattr(db_module, "MIGRATIONS", tuple(s for s in MIGRATIONS if s.version <= 5))
    conn = connect(tmp_path / "maximus.db")
    assert migrate(conn) == 5

    conn.execute(
        "INSERT INTO jobs (id, name, base_prompt, recurring_prompt, start_at, frequency,"
        " enabled, created_at, updated_at) VALUES"
        " ('job_1', 'digest', 'write the digest', '', '2026-10-17T09:00', 'day', 1,"
        " '2026-10-16T08:00:00Z', '2026-10-16T08:00:00Z')"
    )
    for run_id in ("run_1", "run_2", "run_3"):
        conn.execute(
            "INSERT INTO job_runs (id, job_id, started_at, status, prompt, scheduled_for)"
            " VALUES (?, 'job_1', '2026-10-17T07:00:00Z', 'completed', 'write the digest',"
            " '2026-10-17T09:00')",
            (run_id,),
        )
    assert conn.execute("SELECT COUNT(*) FROM job_runs").fetchone()[0] == 3

    monkeypatch.setattr(db_module, "MIGRATIONS", tuple(MIGRATIONS))
    assert migrate(conn) == LATEST_VERSION

    # The history, which is the whole point of the step's `foreign_keys_off`.
    assert conn.execute("SELECT COUNT(*) FROM job_runs").fetchone()[0] == 3, (
        "the jobs rebuild cascaded the run log away"
    )
    # The schedule, unchanged: a v5 row meant "one of these units", and that is what it says now.
    row = conn.execute("SELECT frequency, every FROM jobs WHERE id = 'job_1'").fetchone()
    assert (row["frequency"], row["every"]) == ("day", 1)
    # And the rebuild did not quietly switch off the invariant the schema depends on.
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1, (
        "the step left foreign keys off for the rest of this connection's life"
    )
    conn.execute("DELETE FROM jobs WHERE id = 'job_1'")
    assert conn.execute("SELECT COUNT(*) FROM job_runs").fetchone()[0] == 0, (
        "the rebuilt table is no longer the one job_runs points at, so a delete no longer cascades"
    )
    conn.close()


def test_a_newer_database_is_refused_not_downgraded(tmp_path: Path):
    conn = connect(tmp_path / "maximus.db")
    migrate(conn)
    conn.execute("INSERT INTO schema_meta (version, name, applied_at) VALUES (99, 'future', 'x')")
    conn.close()

    reopened = connect(tmp_path / "maximus.db")
    with pytest.raises(SchemaTooNew):
        migrate(reopened)
    reopened.close()


def test_a_database_that_is_not_ours_is_refused(tmp_path: Path):
    path = tmp_path / "someone-elses.db"
    other = sqlite3.connect(str(path))
    other.execute("CREATE TABLE widgets (id INTEGER)")
    other.commit()
    other.close()

    conn = connect(path)
    with pytest.raises(SchemaTooNew):
        migrate(conn)
    conn.close()


def test_a_database_left_with_only_the_schema_table_is_finished_not_refused(tmp_path: Path):
    """``schema_meta`` is not one of the tables that make a database "not ours".

    The table is created and committed *outside* the first migration's transaction, so a process
    cut off between that create and v1's ``COMMIT`` — or a v1 that failed and rolled back — leaves
    a file with one empty ``schema_meta`` and nothing else. That is exactly the file this function
    exists to finish, and counting the table made the guard refuse it on every launch from then on,
    with a message claiming the table was absent.
    """
    path = tmp_path / "half-built.db"
    conn = connect(path)
    conn.execute(
        "CREATE TABLE schema_meta ("
        "    version    INTEGER PRIMARY KEY,"
        "    name       TEXT NOT NULL,"
        "    applied_at TEXT NOT NULL"
        ")"
    )
    conn.commit()
    assert current_version(conn) == 0, "an empty schema table is version 0, not a version"
    conn.close()

    reopened = connect(path)
    assert migrate(reopened) == LATEST_VERSION
    assert current_version(reopened) == LATEST_VERSION
    reopened.close()


def test_pragmas_are_the_ones_the_durability_claim_rests_on(conn):
    assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 2000


# ------------------------------------------------------------------------ appending


def test_append_and_transcript_round_trip_in_insertion_order(conn):
    store = store_of(conn)
    first = store.append(role="user", content="one")
    second = store.append(role="assistant", content="two")
    assert second > first, "ids must encode append order, not a shared timestamp"

    transcript = store.transcript(limit=10)
    assert [(m.role, m.content) for m in transcript] == [("user", "one"), ("assistant", "two")]


def test_record_turn_stores_both_sides_with_their_outcome(conn):
    store = store_of(conn)
    store.record_turn(
        TurnRecord(
            turn_id="t_1",
            user_text="hello",
            assistant_text="hi there",
            outcome="complete",
            finish_reason="stop",
            model="qwen3.8-flash-next-iq3_s",
        )
    )
    rows = store.transcript()
    assert [r.role for r in rows] == ["user", "assistant"]
    assistant = rows[1]
    assert (assistant.state, assistant.model, assistant.finish_reason) == (
        "complete",
        "qwen3.8-flash-next-iq3_s",
        "stop",
    )
    assert {r.turn_id for r in rows} == {"t_1"}


def test_an_empty_assistant_turn_is_not_stored(conn):
    """An empty assistant row would occupy a slot in the next prompt and say nothing."""
    store = store_of(conn)
    store.record_turn(
        TurnRecord(turn_id="t_2", user_text="hi", assistant_text="", outcome="failed")
    )
    assert [r.role for r in store.transcript()] == ["user"]


def test_a_cancelled_partial_is_kept_and_marked_when_replayed(conn):
    store = store_of(conn)
    store.record_turn(
        TurnRecord(
            turn_id="t_3",
            user_text="tell me a long story",
            assistant_text="Once upon a time",
            outcome="cancelled",
            finish_reason="cancelled",
        )
    )
    stored = store.transcript()[-1]
    assert stored.state == "cancelled"
    assert stored.content == "Once upon a time", "the raw record must not carry the marker"

    history = store.history_for_model(limit=10)
    assert history[-1].content == f"Once upon a time{INTERRUPTED_MARKER}"


def test_a_failed_partial_is_stored_but_never_replayed_to_the_model(conn):
    store = store_of(conn)
    store.record_turn(
        TurnRecord(
            turn_id="t_4",
            user_text="hi",
            assistant_text="half an answer",
            outcome="failed",
            finish_reason="error",
        )
    )
    assert [r.state for r in store.transcript()] == ["complete", "failed"]
    assert [m.role for m in store.history_for_model(limit=10)] == ["user"]


def test_history_is_capped_at_what_was_asked_for(conn):
    store = store_of(conn)
    for i in range(12):
        store.append(role="user", content=f"m{i}")
    assert [m.content for m in store.history_for_model(limit=5)] == ["m7", "m8", "m9", "m10", "m11"]


def test_history_survives_reopening_the_database(tmp_path: Path):
    """Resume-on-launch: a new process must read back what the old one wrote."""
    path = tmp_path / "maximus.db"
    writer = connect(path)
    migrate(writer)
    ConversationStore(writer).record_turn(
        TurnRecord(turn_id="t_5", user_text="remember me", assistant_text="yes", outcome="complete")
    )
    writer.close()

    reader = connect(path)
    migrate(reader)
    history = ConversationStore(reader).history_for_model(limit=10)
    assert [(m.role, m.content) for m in history] == [
        ("user", "remember me"),
        ("assistant", "yes"),
    ]
    reader.close()


def test_the_active_conversation_is_resumed_not_recreated(tmp_path: Path):
    path = tmp_path / "maximus.db"
    conn = connect(path)
    migrate(conn)
    first = ConversationStore(conn).active_conversation_id()
    conn.close()

    reopened = connect(path)
    migrate(reopened)
    assert ConversationStore(reopened).active_conversation_id() == first
    reopened.close()


def test_a_new_conversation_does_not_inherit_the_old_one(conn):
    store = store_of(conn)
    old = store.active_conversation_id()
    store.append(role="user", content="in the old one")
    fresh = store.new_conversation("Another thread")
    assert fresh != old
    assert store.transcript() == []


def test_starting_a_new_conversation_closes_the_old_one_without_losing_it(conn):
    """The boundary the "new conversation" button asks for.

    The old exchange has to stop being the model's context and stay on disk, because the dream
    sweep is what turns it into memories. A button that deleted the transcript would be
    destroying the user's own words to clear a window.
    """
    store = store_of(conn)
    old = store.active_conversation_id()
    store.record_turn(
        TurnRecord(turn_id="t_1", user_text="I moved to Rotterdam", assistant_text="noted",
                   outcome="complete")
    )
    store.append(role="user", content="and I cycle every day")

    boundary = store.start_conversation()
    assert boundary.closed_conversation_id == old
    assert boundary.closed_messages == 3
    assert boundary.conversation_id != old
    assert store.active_conversation_id() == boundary.conversation_id
    assert store.transcript() == []

    kept = conn.execute(
        "SELECT content FROM messages WHERE conversation_id = ? ORDER BY id", (old,)
    ).fetchall()
    assert [row["content"] for row in kept] == [
        "I moved to Rotterdam",
        "noted",
        "and I cycle every day",
    ]


def test_an_empty_conversation_is_not_a_boundary(conn):
    """Nothing was said, so nothing was closed.

    Pressing the button twice in a row would otherwise fill the conversations table with empty
    rows, and the journal would report conversations that never happened.
    """
    store = store_of(conn)
    first = store.active_conversation_id()
    boundary = store.start_conversation()
    assert boundary.conversation_id == first
    assert boundary.closed_conversation_id is None
    assert boundary.closed_messages == 0
    assert conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == 1

    store.append(role="user", content="now there is something to close")
    second = store.start_conversation()
    assert second.closed_conversation_id == first
    assert second.closed_messages == 1


def test_a_closed_conversation_is_still_read_by_the_dream_sweep(conn):
    """Closing a conversation is not the same as retiring it from consolidation.

    The sweep walks message ids, not conversation ids, which is what makes "start a new
    conversation, the memories come later" work at all: the closed rows are still ahead of the
    sweep cursor.
    """
    store = store_of(conn)
    closed = store.active_conversation_id()
    store.append(role="user", content="I take my coffee black now")
    boundary = store.start_conversation()
    store.append(role="user", content="and I wake at six")

    rows = DreamStore(conn).messages_after(after_id=0, limit=10)
    assert [row.content for row in rows] == ["I take my coffee black now", "and I wake at six"]
    assert {row.conversation_id for row in rows} == {closed, boundary.conversation_id}


def test_foreign_keys_are_enforced(tmp_path: Path):
    conn = connect(tmp_path / "maximus.db")
    migrate(conn)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO messages (conversation_id, role, content, state, created_at)"
            " VALUES ('c_nope', 'user', 'x', 'complete', '2026-10-12T00:00:00.000Z')"
        )
    conn.close()


def test_the_schema_refuses_to_rewrite_a_message_row(conn):
    """Append-only is enforced by a trigger, so this tests the guarantee, not the style."""
    store = store_of(conn)
    store.record_turn(
        TurnRecord(turn_id="t_6", user_text="what I said", assistant_text="what it said",
                   outcome="complete")
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE messages SET content = 'edited after the fact' WHERE turn_id = 't_6'")

    assert [r.content for r in store.transcript()] == ["what I said", "what it said"]


def test_deleting_a_conversation_is_a_real_delete(conn):
    """SECURITY.md §6: deletion must actually delete, so the trigger must not block it."""
    store = store_of(conn)
    conversation_id = store.active_conversation_id()
    store.record_turn(
        TurnRecord(turn_id="t_7", user_text="erase me", assistant_text="done", outcome="complete")
    )
    assert store.count() == 2
    conn.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))
    assert store.count() == 0


# ------------------------------------------------------- the history panel's three questions

def closed_conversation(store: ConversationStore, conn, *, text: str) -> str:
    """Write a conversation, then move the append target off it so it is listable and deletable."""
    conversation_id = store.active_conversation_id()
    store.append(role="user", content=text)
    store.new_conversation()
    # The list orders by activity, and two conversations written in the same millisecond tie. The
    # stamp is this store's own column, so the test sets it rather than sleeping on a clock.
    conn.execute("UPDATE conversations SET updated_at = '2026-10-20T00:00:00.000Z' WHERE id = ?",
                 (conversation_id,))
    return conversation_id


def test_a_history_read_creates_nothing(conn):
    """Listing is a read. It must not open the conversation it is busy listing."""
    store = ConversationStore(conn)
    page = store.list_conversations()
    assert (page.total, page.conversations) == (0, ())
    assert conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == 0


def test_the_history_list_marks_the_conversation_being_typed_into(conn):
    store = store_of(conn)
    older = closed_conversation(store, conn, text="an older exchange")
    store.append(role="user", content="what is on screen now")

    page = store.list_conversations()
    by_id = {row.id: row for row in page.conversations}
    assert by_id[older].active is False
    assert by_id[store.active_conversation_id()].active is True


def test_the_history_list_counts_what_a_delete_would_take(conn, tmp_path: Path):
    """The panel says what goes with a conversation, so the counts have to come from the schema."""
    files = AttachmentStore(conn, tmp_path / "attachments")
    store = ConversationStore(conn, attachments=files)
    conversation_id = store.active_conversation_id()
    first = store.append(role="user", content="one")
    last = store.append(role="assistant", content="two")
    files.save(conversation_id=conversation_id, name="photo.png", data=b"png-bytes")

    dream = DreamStore(conn)
    job = dream.new_job(dry_run=True)  # `episodes.job_id` is a real foreign key
    swept = dream.add_episode(
        job_id=job,
        conversation_id=conversation_id,
        started_at="2026-10-20T00:00:00.000Z",
        ended_at="2026-10-20T01:00:00.000Z",
        first_message_id=first,
        last_message_id=last,
    )
    assert swept is not None
    # A second range, already read into memory: consolidating it is exactly why it must not be
    # counted, since deleting the conversation takes nothing the journal has not already kept.
    other = dream.add_episode(
        job_id=job,
        conversation_id=conversation_id,
        started_at="2026-10-21T00:00:00.000Z",
        ended_at="2026-10-21T01:00:00.000Z",
        first_message_id=last,
        last_message_id=last,
    )
    assert other is not None
    dream.mark_consolidated([other])

    row = next(r for r in store.list_conversations().conversations if r.id == conversation_id)
    assert (row.messages, row.attachments, row.episodes) == (2, 1, 1)


def test_the_history_list_is_paged_and_says_how_many_there_are(conn):
    store = store_of(conn)
    ids = []
    for index in range(5):
        conversation_id = store.new_conversation()
        store.append(role="user", content=f"thread {index}")
        ids.append(conversation_id)
        conn.execute("UPDATE conversations SET updated_at = ? WHERE id = ?",
                     (f"2026-10-0{index + 1}T00:00:00.000Z", conversation_id))
    # Pressed and abandoned: ADR-192's shape, one *New conversation* button press with
    # nothing ever typed into it. The row exists — export and load still see it — but
    # history does not count it, in the page or in the total.
    abandoned = store.new_conversation()

    page = store.list_conversations(limit=2, offset=2)
    assert page.total == 5, (
        "the total is the whole list, not the page — and an empty conversation "
        "is not in the whole list (ADR-192)"
    )
    assert page.limit == 2
    # Newest activity first, so offset 2 lands on the third-newest.
    assert [r.id for r in page.conversations] == list(reversed(ids))[2:4]
    assert all(r.messages == 1 for r in page.conversations)
    assert abandoned not in [r.id for r in store.list_conversations(limit=10).conversations]


def test_a_snippet_is_the_first_line_that_has_anything_on_it(conn):
    store = store_of(conn)
    store.append(role="user", content="\n\n   how   long   does\n   the pass take  \nmore")
    row = store.list_conversations().conversations[0]
    # One line, collapsed, and the *first* one with anything on it: leading blank lines are skipped
    # because a snippet of nothing reads as a broken row, and the rest of the message is not the
    # panel's to summarise.
    assert row.snippet == "how long does"

    long = store.new_conversation()
    store.append(role="user", content="x" * 400)
    clipped = next(r for r in store.list_conversations().conversations if r.id == long)
    assert len(clipped.snippet) == SNIPPET_CHARS
    assert clipped.snippet.endswith("…")

    # And the conversation with no messages at all is past the point of having a first
    # line: it is not in the list to have a snippet about (ADR-192, the person: "do not
    # send to history an empty conversation").
    empty = store.new_conversation()
    listed = [r.id for r in store.list_conversations().conversations]
    assert empty not in listed, "an empty conversation is not history"


def test_a_delete_refuses_the_conversation_being_typed_into(conn):
    store = store_of(conn)
    store.append(role="user", content="what is on screen now")
    live = store.active_conversation_id()

    result = store.delete_conversation(live)
    assert "the conversation you are in" in result.problem
    assert store.has_conversation(live) is True
    assert store.count() == 1, "a refused delete takes nothing"


#: Ids that are not this build's own. Every history command that takes an id is asked about these,
#: because the same string reaches SQL *and* a filename, and only the first of those has bindings.
HISTORY_ID_CANDIDATES = [
    "c_zzzzzzzzzzzzzzzz",  # right shape of prefix, wrong alphabet
    "c_0",
    "",
    "c_0123456789abcdef'; DROP TABLE conversations; --",
    "../../../../Windows/win.ini",
]


@pytest.mark.parametrize("candidate", HISTORY_ID_CANDIDATES)
def test_a_delete_refuses_an_id_this_build_never_wrote(conn, candidate: str):
    """The id becomes a filename and a SQL parameter; only this build's own shape is honoured.

    The SQL half is bound either way. What the pattern buys is the *other* half — the export writes
    a file named from the id, and a name that arrives over a socket is a string the filesystem has
    no way to check.
    """
    store = store_of(conn)
    for method in (store.delete_conversation, lambda cid: store.export_markdown(cid, Path("."))):
        result = method(candidate)
        assert "not a conversation id this build wrote" in result.problem
    assert conn.execute("SELECT COUNT(*) FROM conversations").fetchone()[0] == 0


def test_a_delete_reports_a_conversation_that_is_not_there(conn):
    store = store_of(conn)
    result = store.delete_conversation("c_0123456789abcdef")
    assert result.problem == "no conversation with that id is stored here"
    assert (result.messages, result.attachments, result.episodes) == (0, 0, 0)


def test_a_delete_takes_the_rows_the_cascade_promises_and_the_files_with_them(conn, tmp_path: Path):
    files = AttachmentStore(conn, tmp_path / "attachments")
    store = ConversationStore(conn, attachments=files)
    older = closed_conversation(store, conn, text="erase this one")
    saved = files.save(conversation_id=older, name="photo.png", data=b"png-bytes")
    store.append(role="user", content="what is on screen now")

    dream = DreamStore(conn)
    job = dream.new_job(dry_run=True)
    message_id = conn.execute(
        "SELECT id FROM messages WHERE conversation_id = ?", (older,)
    ).fetchone()["id"]
    assert dream.add_episode(
        job_id=job,
        conversation_id=older,
        started_at="2026-10-20T00:00:00.000Z",
        ended_at="2026-10-20T01:00:00.000Z",
        first_message_id=message_id,
        last_message_id=message_id,
    ) is not None

    result = store.delete_conversation(older)
    assert result.problem == ""
    assert (result.messages, result.attachments, result.episodes) == (1, 1, 1)
    assert result.files_removed == 1
    assert result.files_left == ()
    assert store.has_conversation(older) is False
    assert conn.execute("SELECT COUNT(*) FROM messages WHERE conversation_id = ?",
                        (older,)).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM episodes WHERE conversation_id = ?",
                        (older,)).fetchone()[0] == 0
    assert conn.execute("SELECT COUNT(*) FROM attachments WHERE conversation_id = ?",
                        (older,)).fetchone()[0] == 0
    assert not Path(saved.path).exists(), "the row is not the file — §6 is about the file"
    assert not (tmp_path / "attachments" / older).exists(), (
        "and an emptied conversation directory is this module's own litter"
    )
    assert store.count() == 1, "the live conversation is untouched"


def test_a_delete_keeps_the_memory_that_came_out_of_it(conn):
    """``facts`` carry ``ON DELETE SET NULL`` on purpose: a kept memory outlives the log."""
    store = store_of(conn)
    older = closed_conversation(store, conn, text="I'd rather work at night")
    message_id = conn.execute(
        "SELECT id FROM messages WHERE conversation_id = ?", (older,)
    ).fetchone()["id"]
    memory = MemoryStore(conn)
    fact = memory.remember(
        value="this person does night work",
        origin="user",
        subject="this person",
        predicate="works",
        source_message_id=message_id,
    )
    store.append(role="user", content="what is on screen now")

    assert store.delete_conversation(older).problem == ""

    kept = memory.get(fact.id)
    assert kept is not None, "deleting a conversation is not deleting what was learned from it"
    assert kept.source_message_id is None, "and the evidence link goes, because the message went"


def test_a_delete_reports_a_copy_it_could_not_remove(conn, tmp_path: Path, monkeypatch):
    """A file that will not unlink is named, not swallowed.

    The real cause is a copy open in another program — the ordinary state of a file on Windows.
    ``unlink`` is made to raise here because that is the only way to reach the branch on every
    platform; what is under test is what the store *says* when it happens, not the OS.
    """
    files = AttachmentStore(conn, tmp_path / "attachments")
    store = ConversationStore(conn, attachments=files)
    older = closed_conversation(store, conn, text="erase this one")
    saved = files.save(conversation_id=older, name="report.pdf", data=b"pdf-bytes")
    store.append(role="user", content="what is on screen now")

    def refuse(self, *args, **kwargs):
        raise PermissionError(13, "the file is in use")

    monkeypatch.setattr(Path, "unlink", refuse)
    result = store.delete_conversation(older)
    assert result.messages == 1, "the rows go whatever the disk does"
    assert result.files_removed == 0
    assert result.files_left == (str(Path(saved.path).resolve()),)


def test_an_export_writes_a_file_named_from_the_conversation_itself(conn, tmp_path: Path):
    exports = tmp_path / "exports"
    store = store_of(conn)
    older = closed_conversation(store, conn, text="a conversation worth keeping")
    store.append(role="user", content="what is on screen now")

    result = store.export_markdown(older, exports)
    assert result.problem == ""
    assert result.messages == 1
    assert result.truncated is False
    path = Path(result.path)
    assert path.parent == exports, "the caller names the directory and nothing else"
    created = conn.execute(
        "SELECT created_at FROM messages WHERE conversation_id = ?", (older,)
    ).fetchone()["created_at"]
    assert path.name == f"{created[:10]}-{older}.md", (
        "the date and the id, so two exports never land on each other"
    )
    text = path.read_text(encoding="utf-8")
    assert f"`{older}`" in text
    assert "a conversation worth keeping" in text
    assert "You" in text and "Maximus" in text


def test_an_export_marks_what_a_transcript_would_quietly_drop(conn, tmp_path: Path):
    files = AttachmentStore(conn, tmp_path / "attachments")
    store = ConversationStore(conn, attachments=files)
    conversation_id = store.active_conversation_id()
    turn = store.append(role="user", content="keep going")
    store.append(role="assistant", content="a partial answer", turn_id="t_1", state="cancelled")
    saved = files.save(conversation_id=conversation_id, name="notes.txt", data=b"hello")
    files.link_turn((saved.id,), message_id=turn, turn_id="t_1")

    result = store.export_markdown(conversation_id, tmp_path / "exports")
    text = Path(result.path).read_text(encoding="utf-8")
    assert "This answer was stopped part way through." in text
    assert "*(attached file: notes.txt)*" in text
    assert saved.path not in text, "the copy's path is not something the reader asked for"


def test_an_export_says_when_it_read_only_part_of_a_long_conversation(
    conn, tmp_path: Path, monkeypatch
):
    """The file admits it is a window, in the file and in the sentence that answers the write.

    ``messages_of`` is wrapped rather than the limit lowered, because the limit is a default bound
    at import time and what is under test is the pair `total > len(rows)` makes, not the number.
    """
    store = store_of(conn)
    conversation_id = store.active_conversation_id()
    for index in range(5):
        store.append(role="user", content=f"m{index}")
    original = ConversationStore.messages_of

    def read_two(self, cid: str, *, limit: int = 2) -> list[StoredMessage]:
        return original(self, cid, limit=limit)

    monkeypatch.setattr(ConversationStore, "messages_of", read_two)

    result = store.export_markdown(conversation_id, tmp_path / "exports")
    assert result.messages == 2
    assert result.truncated is True
    assert store.message_count(conversation_id) == 5
    assert "Only the first 2 messages are here" in Path(result.path).read_text(encoding="utf-8")


def test_an_export_of_a_conversation_with_nothing_in_it_still_writes(conn, tmp_path: Path):
    """A conversation row with no messages is a thing that exists, and exporting it is honest."""
    store = store_of(conn)
    conversation_id = store.new_conversation()
    result = store.export_markdown(conversation_id, tmp_path / "exports")
    assert result.problem == ""
    assert result.messages == 0
    assert Path(result.path).read_text(encoding="utf-8").startswith("# Maximus conversation")


# ------------------------------------------------------------------- loading one back


def test_loading_an_older_conversation_moves_the_append_target_and_keeps_the_new_one(conn):
    """The button's whole promise: the older rows come back, and nothing is thrown away to do it."""
    store = store_of(conn)
    older = closed_conversation(store, conn, text="what we were working on in March")
    store.append(role="user", content="what is on screen now")
    left = store.active_conversation_id()

    loaded = store.load_conversation(older)
    assert loaded.problem == ""
    assert loaded.messages == 1
    assert [m.content for m in store.transcript()] == ["what we were working on in March"]

    store.append(role="user", content="picking it back up")
    assert store.active_conversation_id() == older
    left_rows = store.message_count(left)
    assert left_rows == 1, "the conversation that was left keeps exactly its own rows"
    assert store.message_count(older) == 2


def test_loading_a_conversation_replaces_the_history_the_model_is_told(conn):
    """The next answer has to be told the loaded conversation's past, not the one just on screen."""
    store = store_of(conn)
    older = closed_conversation(store, conn, text="the March thread")
    store.record_turn(
        TurnRecord(
            turn_id="t_1",
            user_text="today's question",
            assistant_text="today's answer",
            outcome="complete",
        )
    )
    live = store.active_conversation_id()

    store.load_conversation(older)
    told = [(m.role, m.content) for m in store.history_for_model(30)]
    assert told == [("user", "the March thread")]

    store.load_conversation(live)
    assert [m.content for m in store.history_for_model(30)] == [
        "today's question",
        "today's answer",
    ]


def test_a_load_refuses_the_conversation_already_being_written_into(conn):
    """Not a no-op dressed up as a success: the window would be told its log had been re-read."""
    store = store_of(conn)
    store.append(role="user", content="what is on screen now")
    live = store.active_conversation_id()

    result = store.load_conversation(live)
    assert result.problem == "that is the conversation you are already in"
    assert store.count() == 1


def test_a_load_reports_a_conversation_that_is_not_there(conn):
    store = store_of(conn)
    store.append(role="user", content="something")
    live = store.active_conversation_id()

    result = store.load_conversation("c_0123456789abcdef")
    assert result.problem == "no conversation with that id is stored here"
    assert result.messages == 0
    assert store.active_conversation_id() == live, "a refused load moves nothing"


@pytest.mark.parametrize("candidate", HISTORY_ID_CANDIDATES)
def test_a_load_refuses_an_id_this_build_never_wrote(conn, candidate: str):
    """The load takes the same id a delete and an export take, so it honours the same shape."""
    store = store_of(conn)
    store.append(role="user", content="something")
    live = store.active_conversation_id()

    result = store.load_conversation(candidate)
    assert "not a conversation id this build wrote" in result.problem
    assert store.active_conversation_id() == live


def test_a_load_does_not_move_the_stamp_the_list_is_ordered_by(conn):
    """Loading is not speaking. ``updated_at`` is the last message written, and none was written."""
    store = store_of(conn)
    older = closed_conversation(store, conn, text="an older exchange")
    # The conversation being typed into has something in it to type, which is also what
    # keeps it in the list at all (ADR-192: an empty conversation is not history).
    store.append(role="user", content="what is on screen now")
    live = store.active_conversation_id()
    before = conn.execute(
        "SELECT updated_at FROM conversations WHERE id = ?", (older,)
    ).fetchone()[0]

    store.load_conversation(older)

    row = conn.execute("SELECT updated_at FROM conversations WHERE id = ?", (older,)).fetchone()
    after = str(row[0])
    assert after == before, "the list would otherwise be ordered by a click, not by the log"
    by_id = {row.id: row for row in store.list_conversations().conversations}
    assert by_id[older].active is True
    assert by_id[live].active is False


def test_a_load_counts_every_message_even_when_a_window_cannot_paint_them(conn):
    """``Loaded.messages`` is the store's count, which is not the number of rows on screen."""
    store = store_of(conn)
    older = store.active_conversation_id()
    for i in range(TRANSCRIPT_LIMIT + 3):
        store.append(role="user", content=f"m{i}")
    store.new_conversation()

    loaded = store.load_conversation(older)
    assert loaded.messages == TRANSCRIPT_LIMIT + 3
    window = store.transcript_payload()
    assert len(window.messages) == TRANSCRIPT_LIMIT
    assert window.truncated is True


# ------------------------------------------------------------------ wire payload


def test_the_transcript_payload_sends_state_not_a_prose_marker(conn):
    store = store_of(conn)
    store.record_turn(
        TurnRecord(turn_id="t_9", user_text="keep going", assistant_text="a partial answer",
                   outcome="cancelled", finish_reason="cancelled")
    )
    payload = store.transcript_payload()
    assert payload.conversation_id == store.active_conversation_id()
    assert [(m.role, m.text, m.state) for m in payload.messages] == [
        ("user", "keep going", "complete"),
        ("assistant", "a partial answer", "cancelled"),
    ]
    assert INTERRUPTED_MARKER not in str(payload.messages)


def test_the_transcript_admits_when_it_is_only_a_window(conn):
    store = store_of(conn)
    for i in range(7):
        store.append(role="user", content=f"m{i}")

    window = store.transcript_payload(limit=4)
    assert [m.text for m in window.messages] == ["m3", "m4", "m5", "m6"]
    assert window.truncated is True

    whole = store.transcript_payload(limit=7)
    assert whole.truncated is False, "a complete log must not claim to be a window"


def test_a_transcript_frame_never_asks_the_transport_for_more_than_the_ceiling(conn):
    """Fifty rows bound the rows; the socket's ceiling bounds the bytes, and that one is tighter.

    ``turn.submit`` caps a message at 32 000 characters, and 50 of them is 1.6 million — which in
    UTF-8 is 4.8 MB for a CJK conversation, before the pictures the same frame carries. The socket
    refuses a frame over ``ws_max_size`` (6 116 693, ADR-070), and a refusal there is not a
    sentence: the connection drops, the page reconnects, asks for the same transcript, and drops
    again. A conversation could become unopenable.

    So the text half of the frame has a budget of its own, sized as what is left once the picture
    budget has been spent, and the rows that do not fit are the **oldest** ones — the same end
    ``limit`` already cuts, and the same claim ``truncated`` already makes. Nothing is deleted: this
    is a frame bound, not a record bound.
    """
    store = store_of(conn)
    wide = "字" * 32_000  # three bytes each in UTF-8, which is what the ceiling is counted in
    for i in range(30):
        store.append(role="user", content=f"{i}:{wide}")

    payload = store.transcript_payload()
    text_bytes = sum(len(message.text.encode("utf-8")) for message in payload.messages)
    assert text_bytes <= TRANSCRIPT_TEXT_BUDGET_BYTES, (
        f"the frame carries {text_bytes:,} bytes of text"
    )
    assert payload.messages, "and it still carries the end of the conversation"
    assert payload.messages[-1].text == f"29:{wide}", "the newest row is never the one that goes"
    assert payload.truncated is True, "and the frame says the earlier part is not shown"
    assert store.count() == 30, "a frame bound is not a record bound — the log is intact"


# ------------------------------------------------------- pictures an answer points at


def _png_head() -> bytes:
    """The first bytes of a PNG and nothing behind them.

    ``answer_pictures`` reads the type from the head of the file, so no encoder is needed to prove
    that a row carries a picture — and a test that ran one would be testing the encoder.
    """
    return b"\x89PNG\r\n\x1a\n" + b"\x00" * 40


def test_an_answer_naming_a_file_reaches_the_window_as_bytes_and_no_path(conn, tmp_path: Path):
    """The bug these tests exist for, in the shape it arrived in.

    The model wrote ``![Graphique des prix du Nutella](file:///D:/…/nutella_prix.png)`` and the
    window drew a chip with the alt text under it, because the page is granted no file APIs and its
    CSP loads media from itself only. The file was there the whole time.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    picture = workspace / "nutella_prix.png"
    picture.write_bytes(_png_head())
    store = ConversationStore(conn, answer_pictures=answer_pictures_hook(workspace))
    store.record_turn(
        TurnRecord(
            turn_id="t_nutella",
            user_text="prix du nutella ?",
            assistant_text=f"![Graphique des prix du Nutella]({picture.as_uri()})",
            outcome="complete",
            finish_reason="stop",
        )
    )

    row = store.transcript_payload().messages[-1]
    (image,) = row.images
    assert image.mime == "image/png"
    assert image.size_bytes == len(_png_head())
    assert base64.b64decode(image.data) == picture.read_bytes()
    # The picture carries no location in any form. The row's *text* still names the path — that is
    # what the model said, and it is the record — but nothing handed to an <img> does.
    assert set(image.model_dump(mode="json")) == {"mime", "data", "size_bytes"}
    assert row.picture_problems == ()


def test_the_picture_is_read_again_on_every_load_so_a_deleted_file_is_reported(
    conn, tmp_path: Path
):
    """Re-derivation, exercised rather than asserted in a docstring.

    Storing the bytes beside the row would have made this test a lie: the window would paint a
    chart from a copy nobody made, for a file that is gone.
    """
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    picture = workspace / "nutella_prix.png"
    picture.write_bytes(_png_head())
    store = ConversationStore(conn, answer_pictures=answer_pictures_hook(workspace))
    store.record_turn(
        TurnRecord(
            turn_id="t_gone",
            user_text="draw it",
            assistant_text="![chart](nutella_prix.png)",
            outcome="complete",
            finish_reason="stop",
        )
    )
    assert len(store.transcript_payload().messages[-1].images) == 1

    picture.unlink()
    row = store.transcript_payload().messages[-1]
    assert row.images == ()
    assert row.picture_problems == ("the answer points at `nutella_prix.png`, which is not there",)
    assert "nutella_prix.png" in row.text, "the row still records what the model claimed"


def test_the_persons_own_words_are_never_read_as_a_picture_reference(conn):
    """Only an answer makes a claim about a file, so only an answer is checked.

    A pasted image reference in the person's own message is text they typed, and showing it verbatim
    is the whole rule. The hook is not even called for it, which is what keeps a user row from
    reaching the disk at all.
    """
    read: list[str] = []

    def hook(text: str) -> AnswerPictures:
        read.append(text)
        return AnswerPictures()

    store = ConversationStore(conn, answer_pictures=hook)
    store.append(role="user", content="![look](../../Users/user/.ssh/id_rsa)")
    store.append(role="assistant", content="I see nothing")

    payload = store.transcript_payload()
    assert [m.text for m in payload.messages] == [
        "![look](../../Users/user/.ssh/id_rsa)",
        "I see nothing",
    ], "the person's words are shown verbatim, reference and all"
    assert read == ["I see nothing"], "a user row must not reach the disk at all"
    assert payload.messages[0].images == () and payload.messages[0].picture_problems == ()


def test_one_frame_shares_one_budget_and_drops_rows_whole_from_the_oldest_back(conn):
    """Fifty rows of unbounded pictures is a frame the transport refuses.

    ``__main__.py`` derives the socket's frame ceiling from the picture ceilings, so the store has
    to stop before it. The budget is filled from the newest row backwards because that is where a
    person is looking when they open a conversation, and a row's pictures are dropped whole because
    half a chart is not a thing.
    """

    def hook(_text: str) -> AnswerPictures:
        image = ToolImage(mime="image/png", data="AA==", size_bytes=1_800_000)
        return AnswerPictures(images=(image,))

    store = ConversationStore(conn, answer_pictures=hook)
    for i in range(3):
        store.record_turn(
            TurnRecord(
                turn_id=f"t_{i}",
                user_text=f"u{i}",
                assistant_text=f"a{i}",
                outcome="complete",
                finish_reason="stop",
            )
        )

    payload = store.transcript_payload()
    answers = [m for m in payload.messages if m.role == "assistant"]
    assert [len(m.images) for m in answers] == [0, 1, 1]
    assert answers[0].picture_problems == (frame_budget_problem(),)
    assert answers[1].picture_problems == ()
    assert answers[2].picture_problems == ()
    total = sum(image.size_bytes for m in payload.messages for image in m.images)
    assert total <= MAX_ANSWER_IMAGE_TOTAL_BYTES


def test_two_connections_on_the_same_file_do_not_corrupt_each_other(tmp_path: Path):
    """WAL plus busy_timeout is a claim about concurrent access; here it is exercised."""
    path = tmp_path / "maximus.db"
    writer = connect(path)
    migrate(writer)
    reader = connect(path)

    ConversationStore(writer).record_turn(
        TurnRecord(turn_id="t_8", user_text="concurrent", assistant_text="yes", outcome="complete")
    )
    seen = ConversationStore(reader).transcript(limit=10)
    assert [m.content for m in seen] == ["concurrent", "yes"]
    writer.close()
    reader.close()
