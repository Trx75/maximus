"""The security journal store (ADR-194): the grant journal, the gated-calls read, the sweep.

Three laws, each pinned here before the mechanism existed (fail-first kept):

* the journal is **append-only**, like the transcript beside it — an UPDATE raises;
* the 30-day window is **one predicate over both halves** of every read — the list and its
  ``total`` move together, ADR-192's pager law restated for a new table;
* the opt-in sweep is the store's **first scheduled delete**, and it refuses to run on a clock
  no stored row can vouch for — and it touches ``grant_events`` only, never ``tool_calls``,
  whose rows the transcript still reads as its activity witness.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from maximus.store.conversations import ConversationStore
from maximus.store.db import connect, migrate
from maximus.store.security import SecurityStore

#: Fixed stamps share ``now_iso``'s exact shape: UTC, milliseconds, a trailing Z. Lexicographic
#: order in that shape *is* chronological order, which is what every window predicate below uses.


def _shift(stamp: str, days: int) -> str:
    """Same shape as ``now_iso``, ``days`` away — the tests' frozen clock."""
    moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return (moment + timedelta(days=days)).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )


@pytest.fixture()
def conn(tmp_path: Path):
    connection = connect(tmp_path / "maximus.db")
    migrate(connection)
    yield connection
    connection.close()


def _calls(
    conn: sqlite3.Connection, conversation_id: str, approvals: list[tuple[str, str]]
) -> None:
    """Raw settled-call rows: the store's own insert path needs a whole turn, and this tier
    is about the READ, so the rows go in the way v10's schema describes them."""
    for position, (tool, approval) in enumerate(approvals):
        conn.execute(
            "INSERT INTO tool_calls (conversation_id, turn_id, tool, server, effect,"
            " args_summary, ok, duration_ms, error, approval, position, created_at)"
            " VALUES (?, ?, ?, 'windows-mcp', 'destructive', 'a key', 1, 12, '', ?, ?, ?)",
            (conversation_id, f"t{position}", tool, approval, position, _shift(_NOW, -position)),
        )


_NOW = "2026-11-15T12:00:00.000Z"


def test_the_journal_appends_events_and_reads_them_newest_first(conn: sqlite3.Connection):
    journal = SecurityStore(conn)
    journal.append_event("granted", "windows-mcp/Registry", "destructive", now=_NOW)
    journal.append_event("revoked", "windows-mcp/Registry", "destructive", now=_shift(_NOW, 1))
    page = journal.journal_page(limit=50, offset=0, since="")
    assert page.total == 2
    assert [row.event for row in page.rows] == ["revoked", "granted"]
    assert page.rows[1].tool == "windows-mcp/Registry"
    assert page.rows[1].effect == "destructive"
    assert page.rows[0].created_at == _shift(_NOW, 1)


def test_the_window_hides_old_events_from_both_the_list_and_its_total(
    conn: sqlite3.Connection,
):
    """ADR-192's pager law, restated: total counts what the list shows, nothing else."""
    journal = SecurityStore(conn)
    journal.append_event("granted", "a.old_tool", "code-execution", now=_shift(_NOW, -40))
    journal.append_event("granted", "a.new_tool", "code-execution", now=_shift(_NOW, -3))
    page = journal.journal_page(limit=50, offset=0, since=_shift(_NOW, -30))
    assert page.total == 1, "the 40-day-old grant must be out of total as well as the list"
    assert [row.tool for row in page.rows] == ["a.new_tool"]


def test_the_calls_timeline_keeps_only_gated_calls_under_the_same_window(
    conn: sqlite3.Connection,
):
    conversation = ConversationStore(conn)
    conversation_id = conversation.new_conversation()
    _calls(
        conn,
        conversation_id,
        [
            ("maximus_shell_run", "session"),  # ran on a grant — the ask's centre
            ("windows-mcp/Click", "allow"),  # one card, allowed
            ("windows-mcp/Registry", "deny"),  # a card answered no
            ("maximus_documents_search", ""),  # never gated — not a security event
        ],
    )
    journal = SecurityStore(conn)
    page = journal.calls_page(limit=50, offset=0, since="")
    assert page.total == 3, "the ungated call is not security history"
    assert [row.approval for row in page.rows] == ["session", "allow", "deny"]  # newest first
    assert page.rows[0].tool == "maximus_shell_run"

    narrow = journal.calls_page(limit=50, offset=0, since=_shift(_NOW, -1))
    assert narrow.total == 2, "list and total move on one predicate, again"
    assert [row.approval for row in narrow.rows] == ["session", "allow"]


def test_grant_events_are_append_only(conn: sqlite3.Connection):
    journal = SecurityStore(conn)
    journal.append_event("granted", "windows-mcp/FileSystem", "destructive", now=_NOW)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE grant_events SET event = 'revoked' WHERE 1 = 1")


def test_the_sweep_deletes_only_journal_rows_past_the_horizon(conn: sqlite3.Connection):
    journal = SecurityStore(conn)
    journal.append_event("granted", "a.gone", "code-execution", now=_shift(_NOW, -31))
    journal.append_event("granted", "a.kept", "code-execution", now=_shift(_NOW, -29))
    conversation = ConversationStore(conn)
    _calls(conn, conversation.new_conversation(), [("windows-mcp/Registry", "session")])

    deleted, horizon = journal.sweep(purge_days=30, now=_NOW)
    assert deleted == 1
    assert horizon == _shift(_NOW, -30)
    remaining = journal.journal_page(limit=50, offset=0, since="")
    assert [row.tool for row in remaining.rows] == ["a.kept"]
    # The transcript's witness stays: the sweep belongs to the journal, not to tool_calls.
    assert conn.execute("SELECT COUNT(*) FROM tool_calls").fetchone()[0] == 1


def test_the_sweep_refuses_when_the_clock_reads_past_the_newest_row(
    conn: sqlite3.Connection,
):
    """The store's first scheduled delete declines a clock no stored row can vouch for."""
    journal = SecurityStore(conn)
    journal.append_event("granted", "a.recent", "code-execution", now=_NOW)
    deleted, horizon = journal.sweep(purge_days=30, now=_shift(_NOW, +365))
    assert deleted == 0, "a year-ahead clock must not wipe the journal"
    assert horizon == "", "the sweep says it skipped, and the caller logs that it skipped"
    assert journal.journal_page(limit=50, offset=0, since="").total == 1


def test_the_sweep_is_off_when_the_setting_is_off(conn: sqlite3.Connection):
    journal = SecurityStore(conn)
    journal.append_event("granted", "a.old", "code-execution", now=_shift(_NOW, -400))
    deleted, _horizon = journal.sweep(purge_days=0, now=_NOW)
    assert deleted == 0
    assert journal.journal_page(limit=50, offset=0, since="").total == 1


# ----------------------------------------------------------------- ADR-200: the guard's own list.
# The panel's fourth fact: a call the loop refused before it ran. The rows are WRITTEN by the
# conversation store (pinned in ``test_tool_calls.py`` — they arrive on a turn's record, which is
# the only place a truthful ``conversation_id`` exists), and they are READ here under the same
# one-window pager law as the other two lists. The read tests seed rows raw, exactly like the
# ``_calls`` helper above, so a broken read cannot hide behind a write that happens to match.


def _repeat_stops(conn, conversation_id: str, rows: list[tuple[str, str, int, str]]) -> None:
    """Raw inserts of ``(tool, args_summary, repeats, created_at)`` — the read's own fixture."""
    for tool, summary, repeats, when in rows:
        conn.execute(
            "INSERT INTO repeat_stops (conversation_id, turn_id, tool, args_summary, repeats,"
            " created_at) VALUES (?, 't_rep', ?, ?, ?, ?)",
            (conversation_id, tool, summary, repeats, when),
        )


def test_the_repeat_stops_list_reads_newest_first_under_the_same_window(
    conn: sqlite3.Connection,
):
    conversation = ConversationStore(conn)
    conversation_id = conversation.new_conversation()
    _repeat_stops(
        conn,
        conversation_id,
        [
            ("playwright_browser_navigate", "url=https://a.invalid", 3, _shift(_NOW, -40)),
            ("windows-mcp/Click", "x=12, y=30", 5, _shift(_NOW, -3)),
        ],
    )
    journal = SecurityStore(conn)
    page = journal.repeats_page(limit=50, offset=0, since="")
    assert page.total == 2
    assert [row.tool for row in page.rows] == [
        "windows-mcp/Click",
        "playwright_browser_navigate",
    ]
    assert page.rows[0].repeats == 5
    assert page.rows[0].args_summary == "x=12, y=30"
    assert page.rows[0].turn_id == "t_rep"
    assert page.rows[0].conversation_id == conversation_id

    narrow = journal.repeats_page(limit=50, offset=0, since=_shift(_NOW, -30))
    assert narrow.total == 1, "list and total move on one predicate, the pager law restated"
    assert [row.tool for row in narrow.rows] == ["windows-mcp/Click"]


def test_repeat_stops_are_append_only(conn: sqlite3.Connection):
    """The v16 trigger mirrors v15's: this is evidence about a decision the loop made."""
    conversation = ConversationStore(conn)
    _repeat_stops(
        conn, conversation.new_conversation(), [("windows-mcp/Click", "x=1", 3, _NOW)]
    )
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE repeat_stops SET repeats = 1 WHERE 1 = 1")


def test_the_sweep_reaches_repeat_stops_and_the_guard_reads_the_whole_journal(
    conn: sqlite3.Connection,
):
    """The purge is the journal's, and the journal is now two tables.

    Two facts in one run. First the skip: the newest row anywhere is a young repeat stop, so a
    clock a year ahead must be refused even though the NEWEST GRANT EVENT beside it is ancient —
    a guard that reads only ``grant_events`` would let that young row die on a clock this store
    cannot vouch for. Then the same sweep on an honest clock: old rows go in BOTH tables and the
    young rows stay in both.
    """
    conversation = ConversationStore(conn)
    conversation_id = conversation.new_conversation()
    journal = SecurityStore(conn)
    journal.append_event("granted", "a.old", "code-execution", now=_shift(_NOW, -40))
    _repeat_stops(
        conn,
        conversation_id,
        [
            ("windows-mcp/Click", "x=1", 3, _shift(_NOW, -40)),  # old: goes when the sweep runs
            ("windows-mcp/Registry", "x=2", 4, _NOW),  # young: the guard must see it
        ],
    )

    deleted, horizon = journal.sweep(purge_days=30, now=_shift(_NOW, +365))
    assert deleted == 0, "the newest row in the journal is a repeat stop, and the guard sees it"
    assert horizon == "", "the sweep says it skipped, and the caller logs that it skipped"

    deleted, horizon = journal.sweep(purge_days=30, now=_shift(_NOW, +1))
    assert deleted == 2, "one grant event and one repeat stop, across the two journal tables"
    assert horizon == _shift(_NOW, -29)
    assert journal.journal_page(limit=50, offset=0, since="").total == 0
    assert [row.tool for row in journal.repeats_page(limit=50, offset=0, since="").rows] == [
        "windows-mcp/Registry"
    ], "the young stop stays: the horizon is a date, not a mood"
