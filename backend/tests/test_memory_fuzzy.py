"""The mistyped-word path (ADR-113): what it corrects, what it refuses, and when it runs at all.

``scripts/memory-probe.py`` reports the quality of this path over a corpus; these tests pin the
rules themselves, because the harness reports a score and a score does not say *why* a word was
refused. The refusals matter more than the hits: every correction is a word the person did not
type, so a rule that is too wide puts a fact in the prompt that nothing in the conversation
asked for. Each case below is a pair — the correction that is allowed, and the near-miss that
is not — because a rule with no counter-example is not a rule.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from maximus.store.db import connect, migrate
from maximus.store.memory import (
    MAX_CORRECTIONS,
    MIN_CORRECTED_LENGTH,
    MemoryStore,
    corrections,
    edit_distance,
    fts_tokens,
)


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


# --------------------------------------------------------------------- the distance itself


def test_the_distance_is_the_edit_count_and_stops_when_it_passes_the_limit():
    assert edit_distance("cofee", "coffee", limit=2) == 1
    assert edit_distance("coffee", "coffee", limit=2) == 0
    # Past the limit the exact number is not wanted, and returning it would be the slow answer:
    # the caller scans a vocabulary and needs to abandon a row as early as it can.
    assert edit_distance("kitten", "sitting", limit=2) == 3
    assert edit_distance("computer", "commute", limit=1) == 2
    # A length gap bigger than the limit is the same answer without touching the table.
    assert edit_distance("briefing", "brief", limit=1) == 2


# ------------------------------------------------------------------------ what is corrected


def test_a_mistyped_word_finds_the_fact_that_holds_the_real_one(memory):
    remember(memory, "Drinks filter coffee without sugar", predicate="drinks")
    hits = memory.related("cofee")
    assert [match.fact.value for match in hits] == ["Drinks filter coffee without sugar"]


def test_the_match_names_the_word_it_matched_and_the_word_that_was_typed(memory):
    remember(memory, "Wants a morning briefing at 07:30", predicate="wants")
    match = memory.related("brifing")[0]
    assert match.why == ("brifing", "briefing")


def test_an_inflected_form_reaches_the_stored_word():
    """Two edits, and the whole word up to the ending is shared: an inflection, not a new word."""
    assert corrections("allergies", {"allergic"}) == ("allergic",)


def test_a_word_shorter_than_the_floor_is_never_corrected():
    """Four letters is not a typo, it is a different word one edit away.

    ``cats``/``eats`` and ``oven``/``over`` are both one edit and both real words; the harness
    carries turns like them as turns nothing in the store should answer.
    """
    assert corrections("cats", {"eats"}) == ()
    assert corrections("oven", {"over"}) == ()
    assert len("cats") < MIN_CORRECTED_LENGTH


def test_two_edits_are_refused_when_the_prefix_is_short():
    """``computer`` is two edits from ``commute`` and is not a mistyping of it."""
    assert corrections("computer", {"commute"}) == ()


def test_two_edits_are_refused_when_the_stored_word_is_shorter_by_two():
    """The second edit is only allowed at the end of a word, where an inflection lives.

    ``shorcut`` is two edits from ``short`` — the missing letter is in the middle — and the
    first version of this path corrected it there, which put "prefers short commit messages"
    in front of a person asking about keyboard shortcuts.
    """
    assert corrections("shorcut", {"short"}) == ()


def test_a_capital_in_a_stored_value_is_not_a_different_word(memory):
    """The index folds case, so the vocabulary has to as well.

    Left as written, ``sleeps`` sits one edit from ``Sleeps`` and spends a correction slot on a
    word that matches what was typed anyway.
    """
    remember(memory, "Sleeps badly when the bedroom is warm", predicate="sleeps")
    vocabulary = memory._word_vocabulary()
    assert "sleeps" in vocabulary
    assert "Sleeps" not in vocabulary
    assert memory.related("sleeps")[0].why == ("sleeps",)


def test_corrections_are_ordered_nearest_then_shortest_then_alphabetical():
    found = corrections("cofee", {"coftee", "coffees", "coffee"})
    # ``coffees`` is two letters longer than the token, which is the shape of a different word.
    assert found == ("coffee", "coftee")


def test_corrections_are_capped():
    """A correction that floods the expression replaces one bad recall with arbitrary ones."""
    vocabulary = {f"coffee{letter}" for letter in "abcdefg"}
    found = corrections("coffee", vocabulary)
    assert len(found) == MAX_CORRECTIONS
    assert all(edit_distance("coffee", word, limit=1) == 1 for word in found)


def test_a_query_is_capped_across_all_of_its_tokens(memory):
    """The ceiling is on the query, not on the token.

    Four mistyped words in one sentence would otherwise put four substitutions — and with three
    candidates each, twelve — into a single expression, which is the flood the ceiling exists to
    stop. ``why`` is the evidence: the tokens it was asked with, then the substitutions it used.
    """
    remember(memory, "Drinks filter coffee without sugar", predicate="drinks")
    remember(memory, "Wants a morning briefing at 07:30", predicate="wants")
    remember(memory, "Is allergic to peanuts", predicate="allergic_to")
    remember(memory, "Owns a steel coffee grinder", predicate="owns")
    query = "cofee brifing allergie grindar"
    hits = memory.related(query)
    assert hits
    used = hits[0].why[len(fts_tokens(query)) :]
    assert len(used) == MAX_CORRECTIONS


# ------------------------------------------------------------------------ when it runs at all


def test_a_query_that_matched_is_never_expanded(memory):
    """The trigger is "matched nothing", not "matched little".

    An expansion beside a working query can only make the ranking worse, and ``why`` is the
    evidence that it did not happen.
    """
    remember(memory, "Drinks filter coffee without sugar", predicate="drinks")
    remember(memory, "Prefers a coffee grinder with a burr", predicate="owns")
    hits = memory.related("coffee")
    assert len(hits) == 2
    assert all(match.why == ("coffee",) for match in hits)


def test_the_vocabulary_grows_when_a_fact_is_added(memory):
    assert corrections("cofee", memory._word_vocabulary()) == ()
    remember(memory, "Drinks filter coffee without sugar", predicate="drinks")
    assert corrections("cofee", memory._word_vocabulary()) == ("coffee",)


def test_a_forgotten_fact_takes_its_words_out_of_the_vocabulary(memory):
    """A word that survives only in a tombstone cannot rescue a query.

    It would be a correction that matches nothing, and it would cost one of the slots a word
    that could answer is waiting for.
    """
    fact = remember(memory, "Wants the kettle report at nine", predicate="wants")
    assert [match.fact.value for match in memory.related("kettl")] == [
        "Wants the kettle report at nine"
    ]
    memory.forget(fact.id, actor="user", reason="that habit ended")
    assert memory.related("kettl") == []


def test_a_rejected_fact_takes_its_words_out_too(memory):
    fact = remember(memory, "Wants the kettle report at nine", predicate="wants")
    memory.set_status(fact.id, "rejected", actor="user", reason="not a rule any more")
    assert memory.related("kettl") == []


# ------------------------------------------------------------------------ what stays as it was


def test_the_explorer_still_searches_for_what_was_typed(memory):
    """``search`` is the substring promise, and a correction would break it.

    The explorer's box shows a person what they typed and lists what contains it. Correcting it
    there would be a search that silently answers a different question.
    """
    remember(memory, "Drinks filter coffee without sugar", predicate="drinks")
    assert memory.search("cofee") == []
    assert memory.related("cofee") != []


def test_a_query_with_no_surviving_word_still_returns_nothing(memory):
    """The expansion needs tokens; a query that has none never reaches it."""
    remember(memory, "Drinks filter coffee without sugar", predicate="drinks")
    assert memory.related("of the a") == []
    assert memory.related("") == []


def test_the_fuzzy_path_cannot_recall_a_fact_the_query_path_would_not(memory):
    """Ranking and status filters are shared, not reimplemented.

    A superseded fact is unreachable through the exact query; it has to stay unreachable through
    a corrected one, or the second path would be a second — weaker — door.
    """
    older = remember(memory, "Lives in Delft, near the market", predicate="lives_in")
    newer = remember(memory, "Lives in Utrecht since spring", predicate="lives_in")
    memory.supersede(older.id, by_id=newer.id, actor="user")
    assert memory.related("Delft") == []
    assert all(match.fact.id != older.id for match in memory.related("Delfft"))


def test_the_recall_limit_holds_for_a_corrected_query(memory):
    remember(memory, "Drinks filter coffee without sugar", predicate="drinks")
    for index in range(12):
        remember(
            memory,
            f"Coffee note {index} with the grinder and the scale",
            predicate=f"note_{index}",
        )
    assert len(memory.related("cofee")) <= 6
