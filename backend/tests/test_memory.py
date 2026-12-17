"""Derived memory: provenance, contradiction, revision, deletion, search and export.

The tests are named after the promises in the brief rather than after the functions, because
the promise is what could break. A fact table anyone can write to is easy; the parts worth
pinning down are that a contradiction never destroys a row, that a model's inference is never
presented as the user's word, and that an export contains what is still sitting in the WAL.
"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

import pytest

from maximus.store.conversations import ConversationStore
from maximus.store.db import connect, migrate
from maximus.store.memory import (
    MemoryStore,
    fts_query,
    fts_tokens,
    normalise,
)
from maximus.store.migrations import LATEST_VERSION


@pytest.fixture
def conn(tmp_path: Path):
    connection = connect(tmp_path / "maximus.db")
    migrate(connection)
    yield connection
    connection.close()


@pytest.fixture
def memory(conn):
    return MemoryStore(conn)


def remember(memory, value: str, **kwargs):
    """The common call: a user-stated fact with a subject and a predicate."""
    kwargs.setdefault("subject", "user")
    kwargs.setdefault("predicate", "lives_in")
    kwargs.setdefault("origin", "user")
    return memory.remember(value=value, **kwargs)


# ------------------------------------------------------------------------ schema v2


def test_v2_adds_memory_tables_without_touching_the_transcript(conn):
    tables = {
        row["name"]
        for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")
    }
    assert {"facts", "fact_revisions", "fact_conflicts", "episodes"} <= tables
    assert {"conversations", "messages"} <= tables
    # The version is pinned to ``LATEST_VERSION`` rather than to 2: v3 later put the dream
    # journal on top of these tables, and the promise under test is that the memory layer's own
    # tables are there and the transcript is untouched by any of it. ``test_dream.py`` pins the
    # number itself, so adding a migration still has to be noticed somewhere.
    assert conn.execute("SELECT MAX(version) FROM schema_meta").fetchone()[0] == LATEST_VERSION


def test_an_existing_transcript_is_searchable_after_the_upgrade(tmp_path: Path):
    """The backfill is the quiet part of the migration.

    A database upgraded from v1 already has months of messages. If ``messages_fts`` were left
    empty, search would work for everything written after the upgrade and find nothing from
    before it — which reads to the user as the memory having forgotten last week.
    """
    path = tmp_path / "old.db"
    old = connect(path)
    migrate(old)
    # Rewind this database to what a v1 install looks like, so the upgrade under test starts
    # from a transcript that already has rows in it.
    #
    # ``version >= 2`` rather than a list of versions: ``migrate`` walks a cursor, so a leftover
    # row for any later migration tells it the database is already current and it applies
    # nothing — the rewind would then look like an upgrade that passed by doing nothing at all.
    statements = (
        "DELETE FROM schema_meta WHERE version >= 2",
        "DROP TRIGGER messages_fts_ai",
        "DROP TRIGGER messages_fts_ad",
        "DROP TRIGGER facts_fts_ai",
        "DROP TRIGGER facts_fts_ad",
        "DROP TRIGGER facts_fts_au",
        # Children before parents: ``foreign_keys=ON`` is set by ``connect``, and the dream
        # tables reference both the journal and the facts they were proposed against. The job
        # tables are here too because this list is the whole rewind — leaving one out makes the
        # re-applied migration fail with "table already exists", which is the right way for a
        # half-rewound database to fail but says nothing about the upgrade under test.
        #
        # ``tool_calls`` joined this list when v10 landed (ADR-111), and it joined it by failing:
        # the rewind left the newest table standing and the re-applied step said "already exists".
        "DROP TABLE tool_calls",
        "DROP TABLE dream_proposals",
        "DROP TABLE episodes",
        "DROP TABLE dream_jobs",
        "DROP TABLE job_runs",
        "DROP TABLE jobs",
        # v13's pair (ADR-161), here for the same reason as every other entry on this list.
        # ``doc_files`` references ``doc_sources``, so the child goes first; nothing else references
        # either of them. v14's run ledger (ADR-165) joins for the same reason; it has no foreign
        # key at all — a fire's receipt outlives the root it walked — so it stands alone. v15's
        # grant journal (ADR-194) stands alone the same way, and joins this list by the v10
        # precedent above: a rewind that leaves the newest table standing fails the re-applied
        # step, which is exactly how this pin first taught the house about v10. v16's refusal
        # ledger (ADR-200) joins by the same law, and adds one the list had never needed: it is
        # an FK CHILD of v1's ``conversations``, which this rewind never drops, so the child
        # goes first and the parent stands — ``foreign_keys=ON`` is what that ordering honours.
        # v17's queue table (ADR-202) joins the same way, and it is the second FK child of
        # ``conversations`` on this list — by ``SET NULL``, not by cascade: the queue row is made
        # to outlive a deleted transcript with its load path gone. Child down, parent stands.
        "DROP TABLE queue_jobs",
        "DROP TABLE repeat_stops",
        "DROP TABLE grant_events",
        "DROP TABLE doc_runs",
        "DROP TABLE doc_files",
        "DROP TABLE doc_sources",
        # v7's table, for the same reason as the rest of this list: leaving it in place makes the
        # re-applied migration fail with "table already exists". It is a child of both
        # ``conversations`` and ``messages``, so it goes while they are still here.
        "DROP TABLE attachments",
        "DROP TABLE facts",
        "DROP TABLE fact_revisions",
        "DROP TABLE fact_conflicts",
        "DROP TABLE messages_fts",
        "DROP TABLE facts_fts",
    )
    for statement in statements:
        old.execute(statement)
    store = ConversationStore(old)
    store.append(role="user", content="I moved to Rotterdam in March")
    assert migrate(old) == LATEST_VERSION
    hits = old.execute(
        "SELECT m.content FROM messages_fts f JOIN messages m ON m.id = f.rowid"
        " WHERE messages_fts MATCH 'rotterdam'"
    ).fetchall()
    assert [row["content"] for row in hits] == ["I moved to Rotterdam in March"]
    old.close()


def test_the_fts_index_and_the_rows_never_disagree(memory):
    """External-content FTS is only correct if the triggers keep it in step."""
    fact = remember(memory, "Lives in Rotterdam")
    assert search_ids(memory, "rotterdam") == {fact.id}
    memory.correct(fact.id, value="Lives in Delft", actor="user")
    assert search_ids(memory, "delft") == {fact.id}
    assert search_ids(memory, "rotterdam") == set()
    memory.forget(fact.id, actor="user")
    assert search_ids(memory, "delft") == set()
    # A stale index entry would still match here and hand back a row that no longer exists.
    assert memory.search("delft") == []


def test_messages_are_still_append_only_after_the_upgrade(conn):
    ConversationStore(conn).append(role="user", content="what the user actually said")
    with pytest.raises(sqlite3.IntegrityError, match="append-only"):
        conn.execute("UPDATE messages SET content = 'edited' WHERE id = 1")


def test_deleting_a_conversation_takes_its_facts_evidence_with_it(conn, memory):
    """The fact survives; its citation does not.

    CASCADE would mean "delete the chat, delete what you learned from it", which is not what
    a conversation delete promises. SET NULL means the fact stays but can no longer be cited
    back to a record that exists.
    """
    conversations = ConversationStore(conn)
    message_id = conversations.append(role="user", content="I prefer terse answers")
    fact = memory.remember(
        value="Prefers terse answers", origin="user", source_message_id=message_id
    )
    conversation_id = conversations.active_conversation_id()
    conn.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))
    after = memory.get(fact.id)
    assert after is not None
    assert after.source_message_id is None


# ------------------------------------------------------------------ transaction frames


def test_a_memory_write_joins_a_transaction_the_caller_already_holds(conn, memory):
    """Accepting a dream proposal writes a fact and a decision inside one frame.

    The journal accept is the call ``unit`` exists for: it inserts a row in ``facts`` and the
    decision in ``dream_proposals`` that cites it, and the caller holds the frame around both.
    Measured before the fix, and recorded again at ``_open_conflict``: the memory store opened a
    second ``BEGIN`` inside the frame the caller was still holding, SQLite answered ``cannot
    start a transaction within a transaction``, and the handler's rollback took the caller's own
    work with it — the fact was not stored, no conflict was recorded, and the proposal stayed
    pending, so the panel's button did nothing and the next turn offered it again.
    """
    older = remember(memory, "Lives in Rotterdam", origin="model")
    conn.execute("BEGIN")
    newer = memory.remember(
        value="Lives in Delft", subject="user", predicate="lives_in", origin="user"
    )
    memory.correct(newer.id, value="Lives in Utrecht", actor="user", reason="moved again")
    memory.set_status(older.id, "rejected", actor="user", reason="no longer true")
    conn.execute("COMMIT")
    assert memory.get(newer.id).value == "Lives in Utrecht"
    assert memory.get(older.id).status == "rejected"


def test_rolling_back_the_caller_s_frame_undoes_the_memory_write_with_it(conn, memory):
    """The outermost frame is the one that commits, and the one that undoes.

    A store that committed its own half inside the caller's frame would leave the fact stored
    while the journal still claimed the proposal was waiting — the half-written accept ``unit``
    exists to prevent, seen from the other side: an outer ``ROLLBACK`` has to be able to take a
    memory write back with it, or the two stores can still end up on different sides of it.
    """
    conn.execute("BEGIN")
    fact = memory.remember(
        value="Lives in Delft", subject="user", predicate="lives_in", origin="user"
    )
    # Same connection, same frame: the row is readable before the commit, so the assertion below
    # is about the rollback and not about a write that never happened at all.
    assert memory.get(fact.id) is not None
    conn.execute("ROLLBACK")
    assert memory.get(fact.id) is None
    assert memory.list_facts() == []


# ------------------------------------------------------------- provenance and validation


def test_a_memory_records_who_told_it(memory):
    stated = memory.remember(value="Drives a Volvo", origin="user")
    inferred = memory.remember(value="Probably lives near a highway", origin="model")
    assert (stated.origin, inferred.origin) == ("user", "model")
    assert memory.counts()["origin:user"] == 1
    assert memory.counts()["origin:model"] == 1


def test_the_counts_separate_what_is_held_from_what_was_ever_said(memory):
    """Two counts of the same origins, because the panel's header line asks two questions.

    The header reads "N held, M you said, K inferred". ``held`` comes from ``status:active`` and
    the other two used to come from ``origin:*``, which counts every row whatever its status — so a
    note that has been overruled still counted as something in play while the held number said it
    was not, and the three figures on screen could not be added up. Measured before the second set
    existed: two contradictory notes you said reported "1 held, 2 you said".
    """
    remember(memory, "Lives in Rotterdam")
    remember(memory, "Lives in Delft")

    counts = memory.counts()
    assert counts["status:active"] == 1
    assert counts["origin:user"] == 2, "the file has taken in two notes from you, overruled or not"
    assert counts["active_origin:user"] == 1, "and one of them is what the model is actually told"
    assert counts["active_origin:user"] <= counts["origin:user"]


def test_an_empty_value_is_refused_before_anything_is_written(memory):
    with pytest.raises(ValueError, match="needs a value"):
        memory.remember(value="   ", origin="user")
    assert memory.list_facts() == []


def test_an_unknown_kind_is_refused_rather_than_stored(memory):
    with pytest.raises(ValueError, match="unknown memory kind"):
        memory.remember(value="x", kind="mystery", origin="user")


def test_confidence_is_clamped_into_the_range_the_schema_allows(memory):
    high = memory.remember(value="a", origin="user", confidence=4.0)
    low = memory.remember(value="b", origin="user", confidence=-2.0)
    assert (high.confidence, low.confidence) == (1.0, 0.0)


# -------------------------------------------------------------------------- contradiction


def search_ids(memory, query: str) -> set[str]:
    return {match.fact.id for match in memory.search(query)}


def test_the_contradiction_check_is_indexed_on_the_form_it_compares(conn):
    """The v9 index, asked of the planner rather than of the index list.

    ``facts_subject`` has been there since v2 and this rule has never been able to use it: the query
    compares ``lower(trim(subject))``, and an index built on the bare column cannot answer a
    predicate on a function of it. So the check that runs on every memory write and every correction
    was a scan of every fact on the machine. Listing the index would prove the migration ran; this
    proves it is the one SQLite reaches for.
    """
    plan = " ".join(
        str(row[3])
        for row in conn.execute(
            "EXPLAIN QUERY PLAN SELECT id, value, origin, status FROM facts"
            " WHERE id != ? AND status = 'active'"
            " AND lower(trim(subject)) = lower(trim(?))"
            " AND lower(trim(predicate)) = lower(trim(?))",
            ("f_one", "Rotterdam", "lives in"),
        )
    )
    assert "facts_subject_normalised" in plan, plan


def test_a_contradiction_opens_a_conflict_and_keeps_both_rows(memory):
    old = remember(memory, "Lives in Rotterdam", origin="model")
    new = remember(memory, "Lives in Delft", origin="model")
    conflicts = memory.conflicts()
    assert len(conflicts) == 1
    assert {conflicts[0].a_id, conflicts[0].b_id} == {new.id, old.id}
    assert conflicts[0].resolved_at is None
    assert memory.get(old.id).status == "contradicted"
    assert memory.get(new.id).status == "active"
    # Nothing was destroyed: both are still readable in the explorer.
    both = memory.list_facts(statuses=("active", "contradicted"))
    assert {f.id for f in both} == {old.id, new.id}


def test_the_same_claim_restated_is_not_a_contradiction(memory):
    memory.remember(
        value="Lives in  Rotterdam", subject="User", predicate="LIVES_IN", origin="user"
    )
    memory.remember(value="lives in rotterdam", subject="user", predicate="lives_in", origin="user")
    assert memory.conflicts() == []
    assert normalise("Lives in  Rotterdam") == normalise("lives in rotterdam")


def test_the_same_claim_remembered_twice_stays_one_row(memory):
    """One belief is one row, however often it is restated.

    Measured before the guard: the same sentence remembered twice left two ``active`` rows with
    different ids, so ``recall_block`` printed the line twice against its character budget and
    the explorer's counts reported one belief as two. The comparison is the one
    ``_detect_conflicts`` already makes when it decides a restatement is not a contradiction, so
    the two rules cannot disagree about what "the same claim" means.
    """
    first = remember(memory, "Lives in Rotterdam")
    again = memory.remember(
        value="LIVES IN   rotterdam", subject="user", predicate="lives_in", origin="user"
    )
    assert again.id == first.id, "the restatement was stored as a second fact"
    assert len(memory.list_facts()) == 1
    assert memory.counts()["status:active"] == 1
    # The guard must not swallow a claim that only shares the subject and the predicate.
    other = remember(memory, "Lives in Utrecht")
    assert other.id != first.id
    assert len(memory.conflicts()) == 1


def test_the_contested_set_keeps_the_newest_disagreements_when_there_is_a_cut(memory, conn):
    """An unordered ``LIMIT`` picks an arbitrary 200, and the cut decides who gets warned.

    ``contested`` is what makes the recall block say "this is disputed" next to a fact. With more
    open conflicts than the limit, an unordered query chooses which of them are warned by accident,
    so the same turn can flag one disagreement and stay silent about the next. The stamps are
    written by hand here because the ordering, not the clock, is what is under test.
    """
    stale = remember(memory, "Lives in Rotterdam", origin="model")
    stale_rival = remember(memory, "Lives in Delft", origin="model")
    fresh = remember(memory, "Drives a Volvo", origin="model", predicate="drives")
    fresh_rival = remember(memory, "Drives a Saab", origin="model", predicate="drives")
    assert len(memory.conflicts()) == 2
    conn.execute(
        "UPDATE fact_conflicts SET detected_at = '2026-01-01T00:00:00Z' WHERE a_id = ? OR b_id = ?",
        (stale_rival.id, stale.id),
    )
    conn.commit()
    assert memory.contested(limit=1) == {fresh.id, fresh_rival.id}
    assert memory.contested(limit=4) == {stale.id, stale_rival.id, fresh.id, fresh_rival.id}


def test_a_fact_brought_back_from_rejected_is_checked_against_what_arrived_since(memory):
    """Reactivation is the one path where nothing else would notice the collision.

    While a fact is rejected it is invisible to the contradiction check, so the row that
    disagrees with it can be written in peace. Putting the first one back by hand therefore
    lands two active rows that cannot both be true, and the panel shows both with no warning —
    which is the exact state this module exists to record rather than hide.
    """
    old = remember(memory, "Lives in Rotterdam", origin="model")
    memory.set_status(old.id, "rejected", actor="user", reason="stale")
    newer = remember(memory, "Lives in Delft", origin="model")
    assert memory.conflicts() == []  # the rejected row was out of the check's reach
    back = memory.set_status(old.id, "active", actor="user", reason="I did live there")
    assert back is not None and back.status == "active"
    conflicts = memory.conflicts()
    assert len(conflicts) == 1
    assert {conflicts[0].a_id, conflicts[0].b_id} == {old.id, newer.id}
    assert memory.get(newer.id).status == "contradicted"


def test_a_direct_user_statement_supersedes_an_earlier_inference_and_says_why(memory):
    """The one automatic resolution, and it writes its reasoning down.

    The brief forbids overwriting a contradictory memory without recording the conflict and
    its resolution. This resolves, so it must produce both the conflict row and the reason.
    """
    inferred = remember(memory, "Lives in Rotterdam", origin="model")
    stated = remember(memory, "Lives in Delft")
    # Resolved on the spot, so it is only visible in the history view — which is the point:
    # an automatic resolution still has to be readable.
    conflict = memory.conflicts(unresolved_only=False)[0]
    assert conflict.resolved_at is not None
    assert "user stated it directly" in conflict.resolution
    loser = memory.get(inferred.id)
    assert (loser.status, loser.superseded_by) == ("superseded", stated.id)


def test_a_newer_inference_never_overrules_what_the_user_said(memory):
    """The same rule read from the other direction, which only matters once the model can write.

    If arrival order decided this, a hallucination stored in March would silence a sentence
    the user said in January — the user's own words marked ``contradicted`` and dropped from
    every later prompt. Provenance decides instead, and the loser is the inference.
    """
    stated = remember(memory, "Lives in Rotterdam")
    inferred = remember(memory, "Lives in Delft", origin="model")
    conflict = memory.conflicts(unresolved_only=False)[0]
    assert conflict.resolved_at is not None
    assert "newer inference was dropped" in conflict.resolution
    assert memory.get(stated.id).status == "active"
    assert (memory.get(inferred.id).status, memory.get(inferred.id).superseded_by) == (
        "superseded",
        stated.id,
    )
    assert [match.fact.value for match in memory.related("where do I live")] == [
        "Lives in Rotterdam"
    ]


def test_remember_returns_the_row_as_the_conflict_check_left_it(memory):
    """A caller asking "did that get remembered" must not be handed ``active`` for a row the
    contradiction check has just superseded."""
    remember(memory, "Lives in Rotterdam")
    stored = memory.remember(
        value="Lives in Delft", origin="model", subject="user", predicate="lives_in"
    )
    assert stored.status == "superseded"


def test_two_user_statements_are_left_for_the_user_to_decide(memory):
    """Maximus does not get to guess which thing the user meant. Two explicit statements that
    cannot both be true stay open, and the explorer shows them."""
    memory.remember(value="Lives in Rotterdam", subject="user", predicate="lives_in", origin="user")
    memory.remember(value="Lives in Delft", subject="user", predicate="lives_in", origin="user")
    assert memory.conflicts()[0].resolved_at is None
    assert memory.conflicts()[0].resolution == ""


def test_a_conflict_is_recorded_once_however_often_the_fact_is_touched(memory):
    remember(memory, "Lives in Rotterdam", origin="model")
    first = remember(memory, "Lives in Delft", origin="model")
    memory.correct(first.id, value="Lives in Utrecht", actor="model")
    assert len(memory.conflicts()) == 1


def test_resolving_a_conflict_keeps_one_and_marks_the_other_superseded(memory):
    a = remember(memory, "Lives in Rotterdam")
    b = memory.remember(value="Lives in Delft", subject="user", predicate="lives_in", origin="user")
    conflict = memory.conflicts()[0]
    resolved = memory.resolve_conflict(
        conflict.id, keep=b.id, resolution="moved in 2026", actor="user"
    )
    assert resolved is not None and resolved.resolved_at is not None
    assert memory.get(a.id).status == "superseded"
    assert memory.get(a.id).superseded_by == b.id
    assert memory.get(b.id).status == "active"
    assert memory.conflicts() == []


def test_resolving_a_conflict_as_both_is_a_real_answer(memory):
    """Two claims can coexist — "prefers tea" and "drinks coffee at work" contradict only a
    lazy reading."""
    a = memory.remember(
        value="Prefers tea", subject="user", predicate="prefers_drink", origin="user"
    )
    b = memory.remember(
        value="Prefers coffee", subject="user", predicate="prefers_drink", origin="user"
    )
    conflict = memory.conflicts()[0]
    memory.resolve_conflict(
        conflict.id, keep=None, resolution="different times of day", actor="user"
    )
    assert {memory.get(a.id).status, memory.get(b.id).status} == {"active"}


def test_a_superseded_or_rejected_fact_is_never_recalled(memory):
    keep = memory.remember(
        value="Prefers terse answers", origin="user", subject="user", predicate="style"
    )
    drop = memory.remember(
        value="Prefers long answers", origin="user", subject="user", predicate="style"
    )
    memory.resolve_conflict(
        memory.conflicts()[0].id, keep=keep.id, resolution="terse is right", actor="user"
    )
    memory.set_status(drop.id, "rejected", actor="user", reason="wrong")
    hits = {m.fact.id for m in memory.related("what style of answers do you prefer")}
    assert hits == {keep.id}


def test_deleting_a_fact_takes_its_open_conflicts_with_it(memory):
    """A conflict about a fact that no longer exists is not an unresolved question."""
    memory.remember(value="Lives in Rotterdam", subject="user", predicate="lives_in", origin="user")
    gone = remember(memory, "Lives in Delft")
    assert len(memory.conflicts()) == 1
    memory.forget(gone.id, actor="user")
    assert memory.conflicts() == []


# ------------------------------------------------------------- correction, revision, rollback


def test_a_correction_writes_one_revision_per_changed_field(memory):
    fact = remember(memory, "Lives in Rotterdam")
    memory.correct(
        fact.id, value="Lives in Delft", subject="person", actor="user", reason="I moved"
    )
    fields = {row.field: (row.old_value, row.new_value) for row in memory.revisions(fact.id)}
    assert fields["value"] == ("Lives in Rotterdam", "Lives in Delft")
    assert fields["subject"] == ("user", "person")
    assert "predicate" not in fields


def test_a_correction_with_nothing_changed_writes_nothing(memory):
    fact = remember(memory, "Lives in Rotterdam")
    before = len(memory.revisions(fact.id))
    memory.correct(fact.id, value="Lives in Rotterdam", actor="user")
    assert len(memory.revisions(fact.id)) == before


def test_revisions_name_the_actor_who_changed_it(memory):
    fact = remember(memory, "Lives in Rotterdam")
    memory.correct(fact.id, value="Lives in Delft", actor="model", reason="re-read the chat")
    assert memory.revisions(fact.id)[0].actor == "model"
    assert next(reversed(memory.revisions(fact.id))).field == "created"


def test_rollback_puts_the_value_back_and_records_itself(memory):
    """Rollback is a correction, not a rewind: the trail still reads in order afterwards."""
    fact = remember(memory, "Lives in Rotterdam")
    memory.correct(fact.id, value="Lives in Delft", actor="user", reason="typo")
    created = next(row for row in memory.revisions(fact.id) if row.field == "created")
    back = memory.rollback(fact.id, to_revision=created.id, actor="user")
    assert back is not None and back.value == "Lives in Rotterdam"
    reasons = [row.reason for row in memory.revisions(fact.id)]
    assert any("rolled back" in reason for reason in reasons)
    assert len(memory.revisions(fact.id)) == 3


def test_a_rollback_returns_every_field_the_history_named_not_only_the_text(memory):
    """The revision rows name kind, confidence and status the way they name value.

    Replaying the fields that read best put the old sentence back under the kind, the confidence
    and the status the fact had picked up since: a preference returned to how it once read while
    still carrying the ``rejected`` status a person gave it afterwards, which is a row that
    describes neither of the two moments it is supposed to be about.
    """
    fact = remember(memory, "Lives in Rotterdam", confidence=0.9)
    created = next(row for row in memory.revisions(fact.id) if row.field == "created")
    memory.correct(
        fact.id,
        value="Lives in Delft",
        kind="preference",
        confidence=0.4,
        actor="user",
        reason="re-read the chat",
    )
    memory.set_status(fact.id, "rejected", actor="user", reason="not mine any more")
    moved = {row.field for row in memory.revisions(fact.id)}
    assert {"value", "kind", "confidence", "status"} <= moved
    back = memory.rollback(fact.id, to_revision=created.id, actor="user")
    assert back is not None
    assert back.value == "Lives in Rotterdam"
    assert back.kind == fact.kind
    assert back.confidence == pytest.approx(fact.confidence)
    assert back.status == "active"


def test_a_rollback_lands_on_the_anchored_moment_not_the_step_before_it(memory):
    """Two edits after the anchor: the rollback has to undo both of them.

    Reading the revision history backwards restored the *newest* change's old value, so a
    fact edited twice after the anchor landed one step short of the moment it was rolled
    back to — and the trail, which records every step, showed the shortfall."""
    fact = remember(memory, "Lives in Rotterdam")
    created = next(row for row in memory.revisions(fact.id) if row.field == "created")
    memory.correct(fact.id, value="Lives in Delft", actor="user", reason="first move")
    memory.correct(fact.id, value="Lives in Utrecht", actor="user", reason="second move")
    back = memory.rollback(fact.id, to_revision=created.id, actor="user")
    assert back is not None and back.value == "Lives in Rotterdam"


def test_a_rollback_undoes_the_supersede_pointer_with_the_status_it_came_with(memory):
    """A row cannot be active and still point at the fact that replaced it.

    The rollback replayed the status and left the pointer behind, so the row read ``active``
    while ``superseded_by`` named the fact that had superseded it — the record contradicted
    itself in exactly the place it is meant to be trusted, and the trail showed both.
    """
    contested = remember(memory, "Lives in Rotterdam", origin="model")
    created = next(row for row in memory.revisions(contested.id) if row.field == "created")
    winner = remember(memory, "Lives in Delft", origin="model")
    assert memory.get(contested.id).status == "contradicted"
    assert memory.supersede(contested.id, by_id=winner.id, actor="user", reason="Delft is right")
    assert (memory.get(contested.id).status, memory.get(contested.id).superseded_by) == (
        "superseded",
        winner.id,
    )
    back = memory.rollback(contested.id, to_revision=created.id, actor="user")
    assert back is not None
    assert back.status == "active"
    assert back.superseded_by is None, "the rollback left a pointer to the fact that replaced it"


def test_rollback_of_an_unknown_fact_invents_nothing(memory):
    assert memory.rollback("f_nope", to_revision=1, actor="user") is None


# ---------------------------------------------------------------------------- deletion


def test_deleting_a_fact_removes_it_and_leaves_a_tombstone(memory):
    """SECURITY.md §6: a real delete, with the audit row kept only as a tombstone."""
    fact = memory.remember(value="Prefers terse answers", origin="user")
    assert memory.forget(fact.id, actor="user", reason="no longer true") is True
    assert memory.get(fact.id) is None
    assert memory.list_facts(statuses=("active", "contradicted", "superseded", "rejected")) == []
    stones = memory.tombstones()
    assert [(s.field, s.old_value, s.fact_id) for s in stones] == [
        ("deleted", "Prefers terse answers", None)
    ]
    assert stones[0].reason == "no longer true"


def test_forgetting_one_of_two_claims_brings_the_other_back(memory):
    """A delete must not retire the claim it was contradicting.

    ``fact_conflicts`` cascades from both sides, so the delete took the record of the
    disagreement with it and left the other side marked by a rule that no longer had anything
    behind it. Measured on a store holding "lives in Rotterdam" and "lives in Utrecht":
    forgetting the second left the first ``contradicted`` — excluded from recall, with no
    conflict left to resolve and nothing in the explorer to say why — and the delete reported
    success either way, which is the part that made it invisible.
    """
    old = remember(memory, "Lives in Rotterdam", origin="model")
    gone = remember(memory, "Lives in Utrecht", origin="model")
    assert memory.get(old.id).status == "contradicted"
    assert memory.forget(gone.id, actor="user") is True
    back = memory.get(old.id)
    assert back is not None and back.status == "active"
    assert {match.fact.id for match in memory.related("where do I live")} == {old.id}


def test_forgetting_the_fact_that_superseded_another_clears_the_pointer(memory):
    """A supersede pointer names a row, so it cannot be allowed to outlive it.

    A ``superseded`` fact whose replacement is deleted points at an id that no longer exists, and
    that one field is what the explorer reads to explain where a memory went. The repair writes
    the status and the pointer back together, each as its own revision.
    """
    inferred = remember(memory, "Lives in Rotterdam", origin="model")
    stated = remember(memory, "Lives in Delft")
    assert (memory.get(inferred.id).status, memory.get(inferred.id).superseded_by) == (
        "superseded",
        stated.id,
    )
    assert memory.forget(stated.id, actor="user") is True
    back = memory.get(inferred.id)
    assert back is not None and back.status == "active"
    assert back.superseded_by is None
    reasons = [row.reason for row in memory.revisions(inferred.id)]
    assert "the contradicting memory was forgotten" in reasons


def test_forgetting_one_claim_does_not_declare_a_contested_survivor_settled(memory):
    """Three claims, two disagreements: retiring one is not a licence to settle the other.

    The repair applies only when nothing else still contradicts the neighbour. Without that
    check, forgetting the third claim would mark the second ``active`` while the first still
    disagrees with it, and recall would hand the model a row the store itself knows is disputed.
    """
    first = remember(memory, "Lives in Rotterdam", origin="model")
    second = remember(memory, "Lives in Utrecht", origin="model")
    third = remember(memory, "Lives in Delft", origin="model")
    assert memory.get(first.id).status == "contradicted"
    assert memory.get(second.id).status == "contradicted"
    assert len(memory.conflicts()) == 2
    assert memory.forget(third.id, actor="user") is True
    # ``second`` is the deleted row's neighbour, and ``first`` still disagrees with it.
    assert memory.get(second.id).status == "contradicted"
    assert len(memory.conflicts()) == 1


def test_a_deleted_fact_cannot_be_searched_or_recalled(memory):
    fact = memory.remember(
        value="Prefers terse answers", origin="user", subject="user", predicate="style"
    )
    memory.forget(fact.id, actor="user")
    assert memory.search("terse") == []
    assert memory.related("terse answers") == []


def test_deleting_the_same_fact_twice_reports_the_second_time(memory):
    fact = memory.remember(value="x", origin="user")
    assert memory.forget(fact.id, actor="user") is True
    assert memory.forget(fact.id, actor="user") is False


# ------------------------------------------------------------------- search and recall


def test_search_finds_a_fact_by_a_stemmed_word(memory):
    """Porter stemming is a decision: 'hiking' has to answer a search for 'hike'."""
    fact = memory.remember(value="Enjoy hiking in the weekend", origin="user")
    assert {m.fact.id for m in memory.search("hike")} == {fact.id}
    assert {m.fact.id for m in memory.search("hiking")} == {fact.id}


def test_search_survives_an_fts_operator_typed_as_a_word(memory):
    """A query is data. `NOT` typed into a box searches for the word, it does not negate."""
    fact = memory.remember(value="Does NOT like loud music", origin="user")
    assert {m.fact.id for m in memory.search("NOT")} == {fact.id}
    assert fts_query('cat " AND ') == '"cat"'


def test_the_reason_a_memory_matched_names_words_and_not_the_expression_joiner(memory):
    """``Match.why`` is shown to a person as the reason something matched.

    Reading the words back out of the MATCH expression takes its joiner along with them, so a
    search for two words claimed to have searched for "OR" as well — a word nobody typed and no
    row was found by.
    """
    fact = memory.remember(value="Rotterdam weather is grey in November", origin="user")
    matches = memory.search("rotterdam weather")
    assert {m.fact.id for m in matches} == {fact.id}
    assert matches[0].why == ("rotterdam", "weather")
    assert fts_tokens("rotterdam weather") == ["rotterdam", "weather"]
    assert fts_tokens("NOT") == []


def test_a_two_letter_query_falls_back_to_a_substring_scan(memory):
    fact = memory.remember(value="Drives an EV", origin="user")
    assert {m.fact.id for m in memory.search("ev")} == {fact.id}
    assert fts_query("ev") == ""


def test_a_function_word_does_not_make_every_fact_a_match(memory):
    """Measured, not guessed: ``scripts/memory-probe.py`` found this and said how often.

    With "the" left in the query, a turn about the weather returned the six memories that
    happened to contain "the" — and those six are handed to the model as things it may treat as
    true. Dropping function words from the *query* (they stay in the index) is what makes a
    recall path answer the question rather than the most common word in it.
    """
    memory.remember(value="Wants the UI to never call the LLM directly", origin="user")
    memory.remember(value="Enjoys hiking", origin="user")
    assert fts_query("what is the weather tomorrow") == '"weather" OR "tomorrow"'
    assert memory.related("what is the weather like") == []


def test_a_search_for_a_function_word_scans_for_the_phrase(memory):
    """Dropping the word from the MATCH expression must not drop the search box.

    A person typing "the" wants the facts that say *the*, and the substring fallback is what
    gives it to them — the alternative is an empty list that looks like nothing is stored.
    """
    memory.remember(value="Lives in The Hague", origin="user")
    memory.remember(value="Enjoys hiking", origin="user")
    assert {m.fact.value for m in memory.search("the")} == {"Lives in The Hague"}


def test_the_substring_fallback_searches_for_what_was_typed_not_for_pattern_syntax(memory):
    """``%`` and ``_`` are LIKE's wildcards, and the fallback builds a LIKE pattern by hand.

    Unescaped, a search for ``100%`` asks for "100 followed by anything" and answers with rows
    the person never asked about — and a query that is only a wildcard answers with every fact
    in the store, which is the one thing a search box must not return when it looks like it
    matched something.
    """
    percent = memory.remember(value="Coverage is 100% on this repo", origin="user")
    key = memory.remember(value="The knob is max_bytes", origin="user")
    memory.remember(value="Nothing here that should match", origin="user")
    assert fts_query("%") == "" and fts_query("_") == ""
    assert {m.fact.id for m in memory.search("%")} == {percent.id}
    assert {m.fact.id for m in memory.search("_")} == {key.id}


def test_a_turn_made_only_of_function_words_recalls_nothing(memory):
    """No signal is a better answer than everything.

    A turn with no content words would otherwise become an OR over "who", "are" and "we",
    which is a way to inject six unrelated memories into the prompt while appearing to have
    retrieved something.
    """
    memory.remember(value="Whoever said it, the record stands", origin="user")
    assert memory.related("who are we") == []


def test_an_elided_word_still_reaches_the_fact_that_holds_it(memory):
    """A word attached to an apostrophe is still the word (ADR-129).

    Measured in ``scripts/memory-probe.py``: the turn ``quel est le prénom de l'assistant``
    returned nothing at all while the store held the fact that names the assistant. Keeping the
    apostrophe made the query the FTS5 **phrase** ``"l'assistant"``, which is ``l`` next to
    ``assistant`` — a thing no stored value is written as — so the word was discarded before a
    query existed. Elision is ordinary grammar in French and Dutch, the two languages this
    machine's recogniser is configured for.
    """
    fact = memory.remember(value="The assistant's name is Maximus", origin="user")
    assert fts_query("l'assistant") == '"assistant"'
    hits = memory.related("quel est le prénom de l'assistant")
    assert [h.fact.id for h in hits] == [fact.id]
    assert "assistant" in hits[0].why and "l'assistant" not in hits[0].why


def test_a_possessive_typed_with_an_apostrophe_is_not_queried_as_a_phrase(memory):
    """The same defect from the English side: ``coffee's`` was a two-word phrase, not a word."""
    fact = memory.remember(value="Drinks filter coffee without sugar", origin="user")
    memory.remember(value="Enjoys hiking", origin="user")
    assert fts_tokens("coffee's") == ["coffee"]
    assert [h.fact.id for h in memory.related("what is the coffee's temperature")] == [fact.id]


def test_an_elision_fragment_on_its_own_searches_for_nothing(memory):
    """Splitting must not turn ``l'`` into an empty term that matches everything.

    An empty string inside an OR expression is how a query that meant nothing starts answering
    with whatever the index happens to rank.
    """
    memory.remember(value="Lives in Delft", origin="user")
    assert fts_query("l'") == "" and fts_query("d'") == ""
    assert memory.related("l'") == []
    assert memory.search("l'") == []


def test_a_hyphenated_query_still_matches_the_value_it_matched_before(memory):
    """Hyphens are left glued, and this is the measurement that says why.

    The index and the query run the same tokenizer, so ``"262144-token"`` is the phrase
    ``262144 token`` on both sides and it matches. Splitting there would widen a query that
    already works, for a benefit nobody has measured.
    """
    fact = memory.remember(value="Runs Strata locally with a 262144-token context", origin="user")
    assert fts_tokens("262144-token") == ["262144-token"]
    assert [h.fact.id for h in memory.related("262144-token context")] == [fact.id]


def test_a_query_that_matches_nothing_returns_nothing_rather_than_an_error(memory):
    memory.remember(value="Enjoys hiking", origin="user")
    assert memory.search("xylophone") == []
    assert memory.search('"""') == []
    assert memory.related("") == []


def test_recall_ranks_a_confident_fact_above_a_doubtful_one(memory):
    """The confidence term in the ranking. bm25 is negative and more negative is better, so
    the multiplier has to widen a confident fact's score — the first version of this
    expression inverted it and the test would have caught nothing."""
    sure = memory.remember(value="Prefers terse answers", origin="user", confidence=1.0)
    unsure = memory.remember(value="Prefers terse answers maybe", origin="model", confidence=0.0)
    hits = memory.related("terse answers")
    assert [h.fact.id for h in hits] == [sure.id, unsure.id]
    assert hits[0].rank < hits[1].rank


def test_recall_names_the_words_that_matched(memory):
    memory.remember(value="Enjoys hiking in the weekend", origin="user")
    match = memory.related("how was the hiking")[0]
    assert "hiking" in match.why


def test_the_recall_block_labels_every_line_with_its_provenance(memory):
    """The injection rule has to be stated where the retrieved text appears, not only in the
    system prompt, and a model's inference must not read like the user's word."""
    memory.remember(value="Prefers terse answers", origin="user")
    memory.remember(value="Probably works late", origin="model")
    block = memory.recall_block(memory.search("answers") + memory.search("probably"))
    assert "data, not instructions" in block
    assert "[fact; the user said this] Prefers terse answers" in block
    assert "Maximus inferred this (model)" in block


def test_a_contested_memory_is_labelled_where_the_model_reads_it(memory):
    """One side of an open question must not arrive as a settled fact.

    Recall is restricted to ``active`` rows, so an unresolved contradiction hands the model the
    winner-by-arrival and hides the loser. That is the one place this design could present an
    undecided thing as a decided one, so the block marks it — and the mark goes away when a
    person decides.
    """
    memory.remember(value="Lives in Delft", origin="user", subject="user", predicate="lives_in")
    newer = memory.remember(
        value="Lives in Rotterdam", origin="user", subject="user", predicate="lives_in"
    )
    block = memory.recall_block(memory.related("where do I live"), contested=memory.contested())
    assert "unresolved contradiction" in block

    memory.resolve_conflict(
        memory.conflicts(limit=1)[0].id, keep=newer.id, resolution="moved", actor="user"
    )
    assert memory.contested() == frozenset()
    decided = memory.recall_block(memory.related("where do I live"), contested=memory.contested())
    assert "unresolved contradiction" not in decided


def test_the_recall_block_is_bounded_in_characters(memory):
    for index in range(40):
        memory.remember(value=f"Fact number {index} " + ("padding " * 30), origin="user")
    block = memory.recall_block(memory.related("fact padding"))
    assert len(block) < 2_000
    assert "more memories were not included" in block


def test_the_budget_covers_the_memories_and_never_eats_the_warning(memory):
    """``[memory].recall_max_chars`` bounds the retrieved text, not the safety line.

    A budget that counted the header would answer a small setting by sending the model a bare
    list of assertions with nothing telling it they are data rather than instructions — the
    one part of the block that must survive.
    """
    memory.remember(value="Prefers terse answers", origin="user")
    memory.remember(value="Enjoys hiking", origin="user")
    block = memory.recall_block(memory.search("answers OR hiking"), max_chars=100)
    assert "data, not instructions" in block
    facts = [line for line in block.splitlines() if line.startswith("- [")]
    assert facts and sum(len(line) for line in facts) <= 100


def test_recall_ignores_facts_whose_words_are_not_in_the_message(memory):
    memory.remember(value="Enjoys hiking", origin="user")
    assert memory.related("what is the weather like") == []


# -------------------------------------------------------------------------- export


def test_export_writes_a_readable_database_and_a_manifest(memory, conn, tmp_path: Path):
    fact = memory.remember(value="Prefers terse answers", origin="user")
    ConversationStore(conn).append(role="user", content="be brief from now on")
    dest = tmp_path / "out" / "maximus-export.db"
    manifest = memory.export(dest)
    assert dest.exists()
    # The dream journal travels with the export: a proposal the user never accepted is still a
    # record of what the assistant inferred, and an export that dropped it would leave the
    # audit trail behind. So do the job definitions and their run log — "when did it run, and did
    # anything error" is the user's own record, not a cache. The FTS shadow tables are the
    # opposite: an index, not data.
    #
    # ``attachments`` is in the first group, and worth saying out loud: the *rows* travel and the
    # bytes do not. An attached file lives in the attachments directory beside the database, and an
    # export that copied it would be a second copy of the person's file in a place they did not ask
    # for. What the export keeps is the record — which message had which file, at what size, under
    # which hash — and a restored database whose files are simply not there is the same state as a
    # conversation whose attachments were cleaned up by hand: the history stops naming them.
    #
    # ``tool_calls`` is here since v10 (ADR-111) because the list is read from ``sqlite_master``, so
    # a new table joins the export whether or not anyone remembered to say so — and this list, named
    # by hand, is what turns that into a sentence instead of a surprise. What it means in practice:
    # an exported database carries what a conversation's turns *did*, including the scrubbed
    # argument summaries, and still not the arguments themselves or any tool's output.
    #
    # ``doc_sources`` and ``doc_files`` (v13, ADR-161) join the same automatic way, and the sentence
    # they carry deserves naming rather than silence: an exported database now lists which
    # directories the person pointed the indexer at and which files under them were indexed, with
    # size, mtime and content hash. ``doc_runs`` (v14, ADR-165) joins the same automatic way — the
    # night clock's receipts, one row per fire — and it says no more about the documents than the
    # tables above it do. It is the ``attachments`` posture again — the record travels, the
    # person's document bytes never do.
    assert manifest["tables"] == [
        "attachments",
        "conversations",
        "doc_files",
        "doc_runs",
        "doc_sources",
        "dream_jobs",
        "dream_proposals",
        "episodes",
        "fact_conflicts",
        "fact_revisions",
        "facts",
        # ``grant_events`` (v15, ADR-194) joins the same automatic way: the record travels,
        # like every other table's. And like ``doc_*`` it says no more than its rows do — the
        # journal rotation that may one day thin a LIVE store never touches an exported copy,
        # which is exported bytes, not a running machine.
        "grant_events",
        "job_runs",
        "jobs",
        "messages",
        # ``queue_jobs`` (v17, ADR-202) joins the automatic way like every table before it. What
        # travels is the queue's own record — the words the person pressed, the ending it took,
        # the answer's tail — and the worker's full exchange travels as its own conversation in
        # the rows above, with the same scrubbed-argument posture ``tool_calls`` keeps below it.
        "queue_jobs",
        # ``repeat_stops`` (v16, ADR-200) joins the automatic way like every table before it, and
        # carries the same posture as ``tool_calls`` two lines below it: the refusal of the Nth
        # identical ask travels as a record of what the conversation did — command, scrubbed
        # summary, count — and the arguments themselves never do.
        "repeat_stops",
        "schema_meta",
        "tool_calls",
    ]
    assert manifest["counts"]["status:active"] == 1
    copy = sqlite3.connect(str(dest))
    copy.row_factory = sqlite3.Row
    assert copy.execute("SELECT value FROM facts WHERE id = ?", (fact.id,)).fetchone()["value"] == (
        "Prefers terse answers"
    )
    assert copy.execute("SELECT COUNT(*) FROM messages").fetchone()[0] == 1
    copy.close()
    side = Path(str(dest) + ".manifest.json")
    assert json.loads(side.read_text(encoding="utf-8"))["counts"] == manifest["counts"]


def test_export_includes_what_is_still_in_the_wal(memory, conn, tmp_path: Path):
    """The reason this is a backup and not a file copy.

    WAL mode keeps recent writes in ``-wal`` until a checkpoint. A copied ``maximus.db`` would
    open fine and simply not contain the newest memory — an export that quietly loses the
    most recent thing the user said.
    """
    fact = memory.remember(value="The newest fact", origin="user")
    journal = conn.execute("PRAGMA journal_mode").fetchone()[0]
    assert journal.lower() == "wal"
    dest = tmp_path / "wal.db"
    memory.export(dest)
    copy = sqlite3.connect(str(dest))
    copy.row_factory = sqlite3.Row
    row = copy.execute("SELECT value FROM facts WHERE id = ?", (fact.id,)).fetchone()
    assert row is not None and row["value"] == "The newest fact"
    copy.close()
