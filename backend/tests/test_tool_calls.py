"""What a turn did, kept where a restart can read it back (ADR-111).

Before this there was no table that could hold a call. The measurement that opened the milestone:
**456** `turn … ran …` lines in this machine's `data/logs/maximus.log`, **6** of its **15** stored
conversations holding turns whose calls the log knows and the store has no row for, **42** such
calls, the largest single turn at **71**. The log line is not something a window can read, so the
person who restarted the app got the words back and lost the work.

Everything here runs against a real SQLite file, for the reason `test_store.py` gives: the things
worth testing are the trigger, the cascade, and what survives a reopen.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

import pytest

from maximus.agent.runtime import TurnRecord
from maximus.agent.tools import RepeatStopRecord, ToolCallRecord
from maximus.browser.scratch import BrowserScratch
from maximus.store.conversations import (
    HISTORY_UNFINISHED_CALLS,
    TOOL_ERROR_CHARS,
    TRANSCRIPT_TOOL_CALLS_LIMIT,
    ConversationStore,
)
from maximus.store.db import connect, current_version, migrate
from maximus.store.migrations import LATEST_VERSION


@pytest.fixture
def conn(tmp_path: Path):
    connection = connect(tmp_path / "maximus.db")
    migrate(connection)
    yield connection
    connection.close()


def store_of(conn) -> ConversationStore:
    return ConversationStore(conn)


def call(tool: str = "windows_Click", **overrides) -> ToolCallRecord:
    """One settled call, with every field a settled call always has filled in."""
    fields: dict[str, Any] = {
        "tool": tool,
        "server": "windows-mcp",
        "effect": "destructive",
        "args_summary": "x=12, y=30",
        "ok": True,
        "duration_ms": 12,
    }
    fields.update(overrides)
    return ToolCallRecord(**fields)


def turn(
    turn_id: str,
    calls: tuple[ToolCallRecord, ...],
    *,
    text: str = "done",
    repeat_stop: RepeatStopRecord | None = None,
) -> TurnRecord:
    return TurnRecord(
        turn_id=turn_id,
        user_text="do the thing",
        assistant_text=text,
        outcome="complete",
        finish_reason="stop",
        model="qwen3.8-flash-next-iq3_s",
        tool_calls=calls,
        repeat_stop=repeat_stop,
    )


def rows_of(conn, conversation_id: str | None = None):
    statement = "SELECT * FROM tool_calls"
    args: tuple[str, ...] = ()
    if conversation_id is not None:
        statement += " WHERE conversation_id = ?"
        args = (conversation_id,)
    return conn.execute(statement + " ORDER BY id", args).fetchall()


# ------------------------------------------------------------------------ the schema


def test_the_call_log_arrives_at_v10(conn):
    tables = {
        row["name"]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert "tool_calls" in tables
    # The call log is v10; the schema has moved on seven times since (the proposal stage at v11,
    # ADR-126, the saved-file paths at v12, ADR-138, the documents index at v13, ADR-161, the
    # document run ledger at v14, ADR-165, the grant journal at v15, ADR-194, the repeat-stop
    # ledger at v16, ADR-200, and the conversation queue at v17, ADR-202), and this database has
    # been through all eight.
    assert LATEST_VERSION == 17
    assert current_version(conn) == 17


def test_the_step_lands_on_a_database_that_stopped_at_v9(conn):
    """The upgrade path, run rather than assumed.

    The table, its index, its trigger and its version row are removed — the state a database
    written before this step existed is actually in — and the runner is asked again.
    """
    # The table alone: dropping it takes its index, its trigger and v12's column with it, which is
    # exactly the hole the steps have to refill. The column on the *other* table goes too, because
    # the runner re-applies every version above the one the database stopped at — leaving v11's
    # column in place while deleting its version row would make the re-run raise instead of re-run.
    # v13's two tables and v14's ledger come down for the same reason a version later: a
    # ``doc_files`` left standing makes the re-applied step say "table already exists", and the
    # child goes before the parent because ``connect`` turns foreign keys on.
    for statement in (
        "DROP TABLE tool_calls",
        "ALTER TABLE dream_proposals DROP COLUMN stage",
        "DROP TABLE doc_runs",
        "DROP TABLE doc_files",
        "DROP TABLE doc_sources",
        # v15's journal goes for the same reason (ADR-194): its version row is removed below,
        # and a ``grant_events`` still standing would make the re-applied step raise, not re-run.
        "DROP TABLE grant_events",
        # v16's stop ledger goes for the same reason again (ADR-200). It points at
        # ``conversations`` with a cascade, so it comes down BEFORE the version rows — child
        # before parent is ``connect``'s law, restated in this test's own comment above.
        "DROP TABLE repeat_stops",
        # v17's queue table joins the same way (ADR-202), and it is the second ``conversations``
        # FK child on this list — by ``SET NULL`` rather than by cascade, which is the row's own
        # law: a deleted transcript leaves the queue row standing with its load path gone.
        "DROP TABLE queue_jobs",
        "DELETE FROM schema_meta WHERE version IN (10, 11, 12, 13, 14, 15, 16, 17)",
    ):
        conn.execute(statement)
    assert current_version(conn) == 9
    assert migrate(conn) == LATEST_VERSION
    # All later steps ran, not just this one: v11 (the proposal stage, ADR-126), v12 (the
    # saved-file paths, ADR-138), v13 (the documents index, ADR-161), v14 (the run ledger,
    # ADR-165), v15 (the grant journal, ADR-194), v16 (the repeat stops, ADR-200) and v17 (the
    # queue table, ADR-202) all follow.
    assert current_version(conn) == 17
    names = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master")}
    assert {"tool_calls", "tool_calls_by_conversation", "tool_calls_no_update"} <= names
    assert "grant_events" in names, "the re-applied chain stopped short of v15 (ADR-194)"
    assert {"repeat_stops", "repeat_stops_by_created", "repeat_stops_no_update"} <= names, (
        "the re-applied chain stopped short of v16 (ADR-200)"
    )

    store = store_of(conn)
    store.record_turn(turn("t_1", (call(),)))
    assert len(rows_of(conn)) == 1


def test_the_record_is_a_record_of_the_act_and_not_of_the_result(conn):
    """What the table deliberately does not hold, pinned as a column list.

    `content` and `images` are absent because putting them here would change what this table is:
    the result text is what the model was fed and can quote a page or a file, and a tool's picture
    is a few hundred kilobytes of base64 in a table that takes one row per call (ADR-070). A future
    change has to argue that in an ADR, and this is the test that makes it notice.

    `files` is the one thing on the boundary that got in, and the distinction is the point: it holds
    *paths* to bytes this build wrote into a directory it also owns, so the row stays a record of
    the act and the bytes stay on disk where a delete can reach them (ADR-138). A row that held the
    bytes themselves would still be refused by the sentence above.
    """
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(tool_calls)")}
    assert columns == {
        "id",
        "conversation_id",
        "turn_id",
        "tool",
        "server",
        "effect",
        "args_summary",
        "ok",
        "duration_ms",
        "error",
        "approval",
        "position",
        "created_at",
        "files",
    }


def test_an_effect_the_policy_does_not_know_is_refused_at_the_write(conn):
    """The CHECK and `permissions/policy.py`'s `Effect` are one list, and this is the coupling."""
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO tool_calls (conversation_id, turn_id, tool, effect, ok, duration_ms,"
            " position, created_at) VALUES ('c_1', 't_1', 'x', 'magic', 1, 0, 0, 'now')"
        )


def test_the_call_log_refuses_an_update(conn):
    """Append-only, the way `messages` is: a correction is a new row, never a rewrite."""
    store = store_of(conn)
    store.record_turn(turn("t_1", (call(),)))
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE tool_calls SET ok = 0")


def test_deleting_a_conversation_takes_its_calls_with_the_rest_of_the_cascade(conn):
    store = store_of(conn)
    closed = store.active_conversation_id()
    store.record_turn(turn("t_1", (call(), call("windows_Type"))))
    store.start_conversation()
    store.record_turn(turn("t_2", (call(),)))

    deletion = store.delete_conversation(closed)
    assert (deletion.messages, deletion.problem) == (2, "")
    assert len(rows_of(conn, closed)) == 0, "the cascade reaches this table or SECURITY.md §6 lies"
    assert len(rows_of(conn, store.active_conversation_id())) == 1


# ---------------------------------------------------------------------- writing a turn


def test_a_turn_files_one_row_per_call_in_the_order_they_settled(conn):
    store = store_of(conn)
    store.record_turn(
        turn(
            "t_1",
            (
                call("playwright_browser_navigate", args_summary="url=https://example.com"),
                call("playwright_browser_snapshot", ok=False, error="invalid_arguments"),
                call("playwright_browser_find", duration_ms=7),
            ),
        )
    )
    rows = rows_of(conn)
    assert [r["tool"] for r in rows] == [
        "playwright_browser_navigate",
        "playwright_browser_snapshot",
        "playwright_browser_find",
    ]
    assert [r["position"] for r in rows] == [0, 1, 2]
    assert [r["turn_id"] for r in rows] == ["t_1"] * 3
    assert (rows[1]["ok"], rows[1]["error"], rows[1]["effect"]) == (
        0,
        "invalid_arguments",
        "destructive",
    )
    assert rows[0]["args_summary"] == "url=https://example.com"
    assert rows[0]["server"] == "windows-mcp"


def test_a_turn_that_said_nothing_still_files_what_it_did(conn):
    """The case the old early return made invisible.

    A turn that acted and produced no text writes no assistant row — that rule is older than this
    one and stays. Its calls are still a fact about this machine, and they are the only thing left
    to know.
    """
    store = store_of(conn)
    store.record_turn(turn("t_1", (call(),), text=""))
    assert [r.role for r in store.transcript()] == ["user"]
    assert [r["tool"] for r in rows_of(conn)] == ["windows_Click"]


def test_a_turn_that_made_no_calls_files_nothing(conn):
    store = store_of(conn)
    store.record_turn(turn("t_1", ()))
    assert rows_of(conn) == []


def test_a_refusal_longer_than_the_column_is_cut(conn):
    """One row per call, so an unbounded reason is a table that grows at the rate of the least
    disciplined upstream traceback."""
    store = store_of(conn)
    store.record_turn(
        turn("t_1", (call(error="boom " * 400, approval="deny"),), text="it failed")
    )
    row = rows_of(conn)[0]
    assert len(row["error"]) == TOOL_ERROR_CHARS
    assert row["error"].endswith("…")
    assert row["approval"] == "deny"


# ------------------------------------------------------------------------- reading it


def test_the_transcript_frame_carries_the_calls_of_the_rows_it_paints(conn):
    store = store_of(conn)
    store.record_turn(
        turn(
            "t_1",
            (call("playwright_browser_navigate", effect="read-only", approval="session"),),
        )
    )
    frame = store.transcript_payload()
    assert len(frame.tool_calls) == 1
    entry = frame.tool_calls[0]
    assert (entry.turn_id, entry.tool, entry.ok, entry.approval) == (
        "t_1",
        "playwright_browser_navigate",
        True,
        "session",
    )
    assert entry.effect == "read-only"
    assert entry.created_at, "a call row is stamped, and the frame says when"


def test_the_frame_carries_nothing_for_a_conversation_that_used_no_tools(conn):
    store = store_of(conn)
    store.record_turn(turn("t_1", ()))
    assert store.transcript_payload().tool_calls == ()


def test_the_frame_keeps_the_newest_calls_when_a_turn_made_too_many(conn):
    """The bound, and which end it cuts.

    Measured on this machine: one real turn made **71** calls, so a limit that kept the *oldest*
    would paint the beginning of a browser session and say nothing about how it ended.
    """
    store = store_of(conn)
    total = TRANSCRIPT_TOOL_CALLS_LIMIT + 20
    store.record_turn(turn("t_1", tuple(call(f"tool_{index}") for index in range(total))))

    frame = store.transcript_payload()
    assert len(frame.tool_calls) == TRANSCRIPT_TOOL_CALLS_LIMIT
    assert frame.tool_calls[0].tool == f"tool_{total - TRANSCRIPT_TOOL_CALLS_LIMIT}"
    assert frame.tool_calls[-1].tool == f"tool_{total - 1}"
    assert len(rows_of(conn)) == total, "the bound is the frame's, not the record's"


def test_the_frame_never_carries_another_conversation_s_calls(conn):
    store = store_of(conn)
    closed = store.active_conversation_id()
    store.record_turn(turn("t_1", (call("tool_from_the_closed_one"),)))
    store.start_conversation()
    store.record_turn(turn("t_2", (call("tool_from_this_one"),)))

    frame = store.transcript_payload()
    assert [entry.tool for entry in frame.tool_calls] == ["tool_from_this_one"]
    assert closed != store.active_conversation_id()


def test_a_turn_older_than_the_transcript_window_takes_its_calls_with_it(conn):
    """The calls are bounded by the turns the frame paints, not by a query of their own.

    A frame showing the last fifty rows of a long conversation must not show the activity of a turn
    whose words are not on it: the window would be told about a call it cannot place.
    """
    store = store_of(conn)
    for index in range(4):
        store.record_turn(turn(f"t_{index}", (call(f"tool_{index}"),)))

    # Two rows is one turn's worth: the prompt and the answer, both stamped `t_3`.
    narrow = store.transcript_payload(limit=2)
    assert [entry.turn_id for entry in narrow.tool_calls] == ["t_3"]
    assert [entry.tool for entry in narrow.tool_calls] == ["tool_3"]
    wide = store.transcript_payload(limit=4)
    assert [entry.turn_id for entry in wide.tool_calls] == ["t_2", "t_3"]


# --------------------------------------------------- what the next turn is told (ADR-138)


def last_user_message(store: ConversationStore) -> str:
    """The person's row as the next prompt will see it, block and all."""
    users = [m.content or "" for m in store.history_for_model(10) if m.role == "user"]
    return users[-1]


def test_a_turn_blocked_mid_call_says_so_in_the_history_of_the_next_one(conn):
    """The measured failure, pinned.

    A headed search turn saved a page to a file, tried to read it back through the desktop server,
    was parked by the presence gate because a person was sitting at the machine, and was cancelled.
    The next turn re-planned the identical navigation, because ``history_for_model`` read only
    ``messages`` and a failed call was never fed back at all. What is added here is the thinner
    fact — that a named call did not complete, with this build's own sentence about why — and not
    the server's error standing in for an answer, which stays refused.
    """
    store = store_of(conn)
    store.record_turn(
        turn(
            "t_1",
            (
                call("playwright_browser_find", effect="read-only"),
                call(
                    "windows-mcp_FileSystem",
                    args_summary="mode=read, path=C:\\data\\browser\\page.txt",
                    ok=False,
                    error="cancelled_in_flight",
                ),
            ),
            # No answer at all: a turn stopped mid-call may have no assistant row, and the fact the
            # next turn needs has to survive that.
            text="",
        )
    )

    content = last_user_message(store)
    assert "<calls-that-did-not-complete" in content
    assert (
        "- windows-mcp_FileSystem (mode=read, path=C:\\data\\browser\\page.txt):"
        " cancelled_in_flight" in content
    )
    assert "playwright_browser_find" not in content, "a call that completed is not in the list"
    assert content.startswith("do the thing"), "the person's own words still come first"


def test_the_block_is_built_on_the_way_out_and_never_stored(conn):
    """The same rule as ``INTERRUPTED_MARKER``: the log keeps what happened, the prompt the reading.

    Storing it would put the same sentence into the transcript frame a person sees, and would let a
    turn's block ride along into every later prompt that window happens to replay.
    """
    store = store_of(conn)
    store.record_turn(turn("t_1", (call(ok=False, error="refused_by_policy"),), text=""))

    assert "<calls-that-did-not-complete" in last_user_message(store)
    stored = [row for row in store.transcript() if row.role == "user"]
    assert [row.content for row in stored] == ["do the thing"]


def test_a_turn_that_finished_its_calls_gets_no_block_at_all(conn):
    store = store_of(conn)
    store.record_turn(turn("t_1", (call(), call("windows_Type"))))
    assert last_user_message(store) == "do the thing"


def test_a_turn_blocked_many_times_names_eight_and_counts_the_rest(conn):
    """The bound, and the sentence that says the bound was reached.

    One real turn on this machine made **71** calls; a block that listed every failure in it would
    be a prompt made of nothing but refusals.
    """
    store = store_of(conn)
    total = HISTORY_UNFINISHED_CALLS + 3
    store.record_turn(
        turn(
            "t_1",
            tuple(call(f"tool_{index}", ok=False, error="not_approved") for index in range(total)),
            text="",
        )
    )

    content = last_user_message(store)
    assert f"- … and {total - HISTORY_UNFINISHED_CALLS} more in the same turn" in content
    assert content.count("\n- tool_") == HISTORY_UNFINISHED_CALLS


# ------------------------------------------------ the files a browser call saved (ADR-138)


def scratch_store(conn, tmp_path: Path) -> tuple[ConversationStore, BrowserScratch]:
    """A store wired the way ``__main__`` wires it: the paths here, the directory over there."""
    scratch = BrowserScratch(tmp_path / "browser")
    scratch.root.mkdir(parents=True, exist_ok=True)
    return ConversationStore(conn, scratch=scratch), scratch


def saved(scratch: BrowserScratch, name: str) -> Path:
    path = scratch.root / name
    path.write_text("a page's text, saved by a browser tool", encoding="utf-8")
    return path


def test_a_saved_file_is_recorded_on_the_row_that_saved_it(conn, tmp_path: Path):
    """The column's whole purpose: a path this build wrote, at the moment it wrote it.

    Not re-derived from ``args_summary``, which is the scrubbed rendering an approval card shows —
    a delete that parsed that to work out what to unlink would be guessing at paths.
    """
    store, scratch = scratch_store(conn, tmp_path)
    page = saved(scratch, "page.txt")
    store.record_turn(turn("t_1", (call("playwright_browser_find", files=(str(page),)),)))

    assert json.loads(rows_of(conn)[0]["files"]) == [str(page)]
    assert store.scratch_paths_for_conversation(store.active_conversation_id()) == (str(page),)


def test_ending_a_conversation_takes_its_scratch_files_with_it(conn, tmp_path: Path):
    """The ask, verbatim: *"these temporary files must not survive when a conversation ends."*

    The rows stay — the dream sweep and the history panel both read them afterwards — and the links
    in them go on pointing at names that no longer resolve. That is the honest state of a scratch
    directory, and the person who reloads the conversation from the history panel is told the
    transcript is a transcript, not a folder.
    """
    store, scratch = scratch_store(conn, tmp_path)
    page = saved(scratch, "rrd-page.yml")
    snapshot = saved(scratch, "ebay-snap.yml")
    store.record_turn(
        turn("t_1", (call("playwright_browser_find", files=(str(page), str(snapshot))),))
    )

    boundary = store.start_conversation()

    assert (boundary.scratch_files, boundary.scratch_removed, boundary.scratch_left) == (2, 2, ())
    assert not page.exists() and not snapshot.exists()
    assert boundary.closed_messages == 2, "the rows go to the history; only the bytes leave"


def test_deleting_a_conversation_reaches_a_scratch_file_its_close_missed(
    conn, tmp_path: Path, monkeypatch
):
    """Delete is the second chance at these bytes, not a second copy of the close.

    A conversation the panel offers for deletion has already been closed, and closing one takes its
    scratch files — so the files a delete can still find are the ones that close could not remove:
    a copy locked by another program at the time, or rows written by a build that had no scratch
    area. Those are the leftovers a person is entitled to have taken away when they press delete,
    and the close has already named them once.
    """
    store, scratch = scratch_store(conn, tmp_path)
    closed = store.active_conversation_id()
    ours = saved(scratch, "page.txt")
    store.record_turn(turn("t_1", (call("playwright_browser_find", files=(str(ours),)),)))

    def refuse(self, *args, **kwargs):
        raise PermissionError(13, "the file is in use")

    monkeypatch.setattr(Path, "unlink", refuse)
    boundary = store.start_conversation()
    assert boundary.scratch_left == (str(ours),), "the close said so rather than hiding it"
    monkeypatch.undo()

    theirs = saved(scratch, "keep.txt")
    store.record_turn(turn("t_2", (call("playwright_browser_find", files=(str(theirs),)),)))

    deletion = store.delete_conversation(closed)

    assert (deletion.scratch_files, deletion.scratch_removed, deletion.scratch_left) == (1, 1, ())
    assert not ours.exists(), "a real delete reaches these bytes too"
    assert theirs.exists(), "the live conversation's work is not this delete's business"


def test_a_scratch_file_that_will_not_unlink_is_named_rather_than_reported_gone(
    conn, tmp_path: Path, monkeypatch
):
    """The same branch ``store/attachments.py`` has, for the same reason.

    The real cause is a file open in another program — the ordinary state of a file on Windows — and
    ``unlink`` is made to raise here because that is the only way to reach the branch on every
    platform. What is under test is what the store says when it happens.
    """
    store, scratch = scratch_store(conn, tmp_path)
    page = saved(scratch, "page.txt")
    store.record_turn(turn("t_1", (call("playwright_browser_find", files=(str(page),)),)))

    def refuse(self, *args, **kwargs):
        raise PermissionError(13, "the file is in use")

    monkeypatch.setattr(Path, "unlink", refuse)
    boundary = store.start_conversation()

    assert (boundary.scratch_files, boundary.scratch_removed) == (1, 0)
    assert boundary.scratch_left == (str(page),), "a leftover has to be findable by path"


def test_a_build_with_no_scratch_area_says_so_instead_of_answering_none(conn, tmp_path: Path):
    """The rows say files exist. A store that cannot remove them reports them, never zero.

    ``ConversationStore`` is built without a scratch object by tests and by any caller that has no
    browser; answering "nothing to remove" would be a delete that lied about the disk.
    """
    scratch = BrowserScratch(tmp_path / "browser")
    scratch.root.mkdir(parents=True, exist_ok=True)
    page = saved(scratch, "page.txt")
    store = store_of(conn)
    store.record_turn(turn("t_1", (call("playwright_browser_find", files=(str(page),)),)))

    boundary = store.start_conversation()

    assert boundary.scratch_files == 1, "the rows say a file exists, so the count is not zero"
    assert boundary.scratch_removed == 0
    assert boundary.scratch_left == (str(page),)
    assert page.exists()


def test_a_row_whose_paths_will_not_parse_does_not_take_the_read_down_with_it(
    conn, tmp_path: Path
):
    """This is a cleanup path: one bad row must not hide the files worth removing.

    The column is written by this build, so a row that will not parse means the database was edited
    by something else — and the honest answer is to skip that row and keep going.
    """
    store, scratch = scratch_store(conn, tmp_path)
    good = saved(scratch, "page.txt")
    store.record_turn(turn("t_1", (call("playwright_browser_find", files=(str(good),)),)))
    # Appended, not updated: the table's own trigger refuses a rewrite, so a corrupt row has to
    # arrive the way any other row does.
    conn.execute(
        "INSERT INTO tool_calls (conversation_id, turn_id, tool, effect, ok, duration_ms,"
        " position, created_at, files) VALUES (?, 't_1', 'broken', 'read-only', 1, 0, 1, 'now',"
        " 'not json')",
        (store.active_conversation_id(),),
    )

    assert store.scratch_paths_for_conversation(store.active_conversation_id()) == (str(good),)


# ---------------------------------------------------------------- ADR-200: the guard's stop, filed.
# The repeat guard already told the model and the log; the person asked for the security tab to
# say it too. The row arrives on the turn's record — the runtime never names a table and never
# learns a conversation id — and THIS store owns both facts, which is why the conversation
# column here can be truthful when no other layer could make it so.


def test_a_repeat_stop_on_the_record_becomes_a_row_on_the_conversation(conn):
    """The record carries the fact; the store files it — the same handoff as ``tool_calls``."""
    store = store_of(conn)
    conversation_id = store.new_conversation()
    store.record_turn(
        turn(
            "t_rep",
            (call("playwright_browser_navigate"),),
            text="I stopped repeating it",
            repeat_stop=RepeatStopRecord(
                tool="playwright_browser_navigate",
                args_summary="url=https://a.invalid",
                repeats=3,
            ),
        )
    )

    row = conn.execute(
        "SELECT conversation_id, turn_id, tool, args_summary, repeats, created_at"
        " FROM repeat_stops"
    ).fetchone()
    assert row is not None, "the stop outlives the process, which is the whole point"
    assert row[:5] == (
        conversation_id,
        "t_rep",
        "playwright_browser_navigate",
        "url=https://a.invalid",
        3,
    )
    assert row[5], "a row without its stamp cannot join the panel's window"


def test_a_turn_with_no_repeat_stop_files_no_repeat_row(conn):
    """The absence is the default; nothing is filed for a guard that never spoke."""
    store = store_of(conn)
    store.new_conversation()
    store.record_turn(turn("t_1", (call(),)))
    assert conn.execute("SELECT COUNT(*) FROM repeat_stops").fetchone()[0] == 0


def test_the_real_delete_takes_the_repeat_stops_with_the_conversation(conn):
    """v16's conversation column carries the cascade, like every table that points at
    ``conversations`` — SECURITY.md §6's delete must not leave a security fact pointing at a
    conversation that no longer exists."""
    store = store_of(conn)
    conversation_id = store.new_conversation()
    store.record_turn(
        turn(
            "t_rep",
            (),
            repeat_stop=RepeatStopRecord(
                tool="windows-mcp/Click", args_summary="x=1, y=2", repeats=2
            ),
        )
    )
    assert conn.execute("SELECT COUNT(*) FROM repeat_stops").fetchone()[0] == 1

    # The append target has to move before the delete is allowed at all — §6 refuses the
    # conversation you are in, which is the same refusal the panel's button lives by. Only then
    # does the real delete run, and only then is the cascade the thing being tested.
    store.new_conversation()
    deletion = store.delete_conversation(conversation_id)
    assert deletion.problem == "", "the delete itself must have run, not its refusal"

    assert conn.execute("SELECT COUNT(*) FROM repeat_stops").fetchone()[0] == 0
