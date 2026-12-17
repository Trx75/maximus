"""The documents store: the memory the incremental rule reads (ADR-161).

A migrated database, no Qdrant and no files: this table's whole job is to be honest about
what the last run decided, and the tests ask the questions the rule actually poses — *may I
skip this read*, *which rows outlived their files*, *what do I delete when a root is
withdrawn*. The cascade is tested as the one statement ADR-162's panel will run, not as a
detail.
"""

from __future__ import annotations

import sqlite3
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

from maximus.store.db import connect, migrate
from maximus.store.documents import DocumentsStore
from maximus.store.migrations import LATEST_VERSION


@pytest.fixture()
def conn(tmp_path: Path) -> Iterator[sqlite3.Connection]:
    connection = connect(tmp_path / "maximus.db")
    migrate(connection)
    yield connection
    connection.close()


@pytest.fixture()
def store(conn: sqlite3.Connection) -> DocumentsStore:
    return DocumentsStore(conn)


def seeded(store: DocumentsStore) -> None:
    """One root, one good file, one failed file, one skipped file."""
    store.add_source("C:/Users/user/Desktop")
    store.record_file(
        path="C:/Users/user/Desktop/rapport.pdf",
        root="C:/Users/user/Desktop",
        sha256="aa" * 32,
        size=1200,
        mtime=1000,
        status="indexed",
        chunks=3,
    )
    store.record_file(
        path="C:/Users/user/Desktop/casse.pdf",
        root="C:/Users/user/Desktop",
        sha256="bb" * 32,
        size=900,
        mtime=1000,
        status="failed",
        error="casse.pdf: page 2 could not be read (NotImplementedError)",
    )
    store.record_file(
        path="C:/Users/user/Desktop/film.mp4",
        root="C:/Users/user/Desktop",
        sha256="cc" * 32,
        size=999,
        mtime=1000,
        status="skipped",
        error="over the ceiling",
    )


def test_v13_lands_the_two_tables_and_the_status_check(conn: sqlite3.Connection) -> None:
    # The number this pin moves on when the chain grows: v15's grant journal (ADR-194) was the
    # next one, v16's repeat-refusal ledger (ADR-200) the one after it, and v17's queue table
    # (ADR-202) the one after that.
    assert LATEST_VERSION == 17
    tables = {
        row[1]
        for row in conn.execute("SELECT type, name FROM sqlite_master WHERE type = 'table'")
    }
    assert {"doc_sources", "doc_files"} <= tables
    store = DocumentsStore(conn)
    store.add_source("C:/docs")
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO doc_files (path, root, sha256, size, mtime, status) "
            "VALUES ('C:/docs/a.pdf', 'C:/docs', 'x', 1, 0, 'maybe')"
        )


def test_a_file_row_cannot_float_free_of_a_source(conn: sqlite3.Connection) -> None:
    """The foreign key is the reason "orphan rows" is not a state the panel can ever draw."""
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO doc_files (path, root, sha256, size, mtime, status) "
            "VALUES ('C:/nowhere/a.pdf', 'C:/nowhere', 'x', 1, 0, 'indexed')"
        )


def test_adding_the_same_root_twice_restarts_nothing(store: DocumentsStore) -> None:
    assert store.add_source("C:/docs") is True
    assert store.add_source("C:/docs") is False
    assert len(store.list_sources()) == 1


def test_a_spelling_variant_stands_no_second_intent_on_windows(store: DocumentsStore) -> None:
    """(B2, 2026-11-12 audit) One folder typed two ways stays ONE intent.

    ``INSERT OR IGNORE`` compared the exact string, so ``C:/docs`` and ``c:\\DOCS`` both
    stood - two walks, two embeddings of every file, doubled counts. The match now runs
    through ``os.path.normcase`` (identity off Windows, where these spellings are different
    folders on disk - the platform is stated, not assumed), and the row keeps the first
    spelling: it is also the payload key half of every point under it.
    """
    if sys.platform != "win32":  # pragma: no cover - the shipped build is Windows
        pytest.skip("case-insensitive folder naming is the platform being pinned")
    assert store.add_source("C:/docs") is True
    assert store.add_source("c:/docs") is False
    assert store.add_source("C:\\DOCS") is False
    assert [source.root for source in store.list_sources()] == ["C:/docs"]


def test_withdrawing_a_root_takes_its_file_rows_with_it(store: DocumentsStore) -> None:
    """The cascade, asked as the panel's question: one call, both tables clean, count honest.

    The returned number is what ``index.py`` chains into the Qdrant point deletion, so the
    run's report can say how many files stopped being indexed because *this* withdrawal did.
    """
    seeded(store)
    retired = store.remove_source("C:/Users/user/Desktop")
    assert retired == 3
    assert store.list_sources() == []
    assert store.counts() == {"indexed": 0, "failed": 0, "skipped": 0, "chunks": 0}


def test_digest_match_on_an_indexed_file_skips_the_read(store: DocumentsStore) -> None:
    seeded(store)
    assert store.unchanged("C:/Users/user/Desktop/rapport.pdf", "aa" * 32) is True
    assert store.unchanged("C:/Users/user/Desktop/rapport.pdf", "bb" * 32) is False
    assert store.unchanged("C:/Users/user/Desktop/inconnu.pdf", "aa" * 32) is False


def test_digest_match_on_a_failed_file_retries(store: DocumentsStore) -> None:
    """A failure may have been *our* bug; a same-bytes match must not freeze it in place."""
    seeded(store)
    assert store.unchanged("C:/Users/user/Desktop/casse.pdf", "bb" * 32) is False


def test_digest_match_on_a_skipped_file_stays_skipped(store: DocumentsStore) -> None:
    """Policy is deterministic: re-deciding "too big" about identical bytes costs nothing useful."""
    seeded(store)
    assert store.unchanged("C:/Users/user/Desktop/film.mp4", "cc" * 32) is True


def test_recording_a_file_replaces_the_last_runs_verdict(store: DocumentsStore) -> None:
    """This run just read the file; the previous verdict is not a truth to merge with.

    Chunks must genuinely move 0 -> 3 and back: the panel's "3 pieces" beside a row that says
    ``failed`` is the kind of contradiction this table exists to make unrepresentable.
    """
    seeded(store)
    store.record_file(
        path="C:/Users/user/Desktop/casse.pdf",
        root="C:/Users/user/Desktop",
        sha256="dd" * 32,
        size=900,
        mtime=2000,
        status="indexed",
        chunks=5,
    )
    row = store.get_file("C:/Users/user/Desktop/casse.pdf")
    assert row is not None
    assert row.status == "indexed"
    assert row.chunks == 5
    assert row.sha256 == "dd" * 32
    assert row.error == ""


def test_vanished_files_returns_whole_rows_for_the_root_being_walked(store: DocumentsStore) -> None:
    """The walk says which files it *saw*; the store answers which rows did not get seen.

    Whole rows travel because the caller needs the paths to build Qdrant's delete filter, and
    needs the sha to be able to say *which* generation of the file is being retired.
    """
    seeded(store)
    seen = {"C:/Users/user/Desktop/rapport.pdf"}
    gone = store.vanished_files("C:/Users/user/Desktop", seen)
    assert [row.path for row in gone] == [
        "C:/Users/user/Desktop/casse.pdf",
        "C:/Users/user/Desktop/film.mp4",
    ]


def test_forgetting_a_file_whose_vectors_were_dropped_first(store: DocumentsStore) -> None:
    seeded(store)
    store.forget_file("C:/Users/user/Desktop/film.mp4")
    assert store.get_file("C:/Users/user/Desktop/film.mp4") is None


def test_files_for_root_reports_truncation_instead_of_lies(store: DocumentsStore) -> None:
    store.add_source("C:/docs")
    for n in range(6):
        store.record_file(
            path=f"C:/docs/f{n}.txt",
            root="C:/docs",
            sha256=f"{n:064x}",
            size=n,
            mtime=n,
            status="indexed",
            chunks=1,
        )
    files, truncated = store.files_for_root("C:/docs", limit=4)
    assert len(files) == 4
    assert truncated is True
    files, truncated = store.files_for_root("C:/docs", limit=10)
    assert len(files) == 6
    assert truncated is False


# ------------------------------------------------------- the folder-agnostic search (ADR-167)


def test_search_files_spans_every_root_not_one_root_slice(store: DocumentsStore) -> None:
    """The person's own wording for why this query exists: "this search/filter button must be
    folder agnostic and search all indexed files". A match in a *second* declared folder is
    what tells this test apart from ``files_for_root`` with a filter bolted on."""
    store.add_source("C:/docs")
    store.add_source("D:/autres")
    for path, root in [
        ("C:/docs/rapport_2024.pdf", "C:/docs"),
        ("D:/autres/sous-dossier/rapport mars.pdf", "D:/autres"),
        ("D:/autres/billet.txt", "D:/autres"),
    ]:
        store.record_file(
            path=path, root=root, sha256="aa", size=1, mtime=0, status="indexed", chunks=1
        )
    files, truncated = store.search_files("rapport")
    assert {f.path for f in files} == {
        "C:/docs/rapport_2024.pdf",
        "D:/autres/sous-dossier/rapport mars.pdf",
    }
    assert truncated is False
    # The needle matches stored *paths* (folders included), not file contents — the same
    # fact the panel's empty-search sentence spells out.
    assert store.search_files("mars")[0][0].root == "D:/autres"


def test_search_files_escapes_the_person_s_own_wildcards(store: DocumentsStore) -> None:
    """A person typing ``rapport_2024`` means the underscore, not "any single character".

    Without the escaping (and the explicit ``ESCAPE '\\'`` clause), the needle becomes a
    pattern the person never wrote — and the discriminating row here is ``rapportX2024``:
    an unescaped ``_`` matches it, which is exactly the lie this test reddens on.
    """
    store.add_source("C:/docs")
    for path in [
        "C:/docs/rapport_2024.pdf",
        "C:/docs/rapportX2024.pdf",
        "C:/docs/pourcent%note.pdf",
        "C:\\docs\\back\\note.txt",
    ]:
        store.record_file(
            path=path, root="C:/docs", sha256="aa", size=1, mtime=0, status="indexed", chunks=1
        )
    assert [f.path for f in store.search_files("rapport_2024")[0]] == ["C:/docs/rapport_2024.pdf"]
    assert [f.path for f in store.search_files("%note")[0]] == ["C:/docs/pourcent%note.pdf"]
    # Backslash is the ESCAPE character itself, so it must survive being doubled for the
    # match to mean itself — and Windows paths are made of it, so this is not exotic:
    assert [f.path for f in store.search_files("C:\\docs\\back")[0]] == [
        "C:\\docs\\back\\note.txt"
    ]
    assert store.search_files("nothing matches this")[0] == []


def test_a_search_page_answers_truncation_the_same_way_as_a_root_page(
    store: DocumentsStore,
) -> None:
    """Same ``limit + 1`` idiom, same honest ``truncated`` flag: whichever page the panel is
    drawing, "is this the whole story" gets one answer-shape, not two."""
    store.add_source("C:/docs")
    for n in range(7):
        store.record_file(
            path=f"C:/docs/same-{n}.txt",
            root="C:/docs",
            sha256="aa",
            size=1,
            mtime=0,
            status="indexed",
            chunks=1,
        )
    files, truncated = store.search_files("same", limit=4)
    assert len(files) == 4 and truncated is True
    files, truncated = store.search_files("same", limit=10)
    assert len(files) == 7 and truncated is False


def test_counts_answer_root_and_whole_index_from_one_spelling(store: DocumentsStore) -> None:
    seeded(store)
    store.add_source("C:/other")
    store.record_file(
        path="C:/other/note.txt",
        root="C:/other",
        sha256="ee" * 32,
        size=10,
        mtime=1,
        status="indexed",
        chunks=2,
    )
    assert store.counts("C:/Users/user/Desktop") == {
        "indexed": 1,
        "failed": 1,
        "skipped": 1,
        "chunks": 3,
    }
    assert store.counts() == {"indexed": 2, "failed": 1, "skipped": 1, "chunks": 5}


# ------------------------------------------------------------------ the run ledger (ADR-165)


def test_v14_lands_the_run_ledger_with_empty_rows(conn: sqlite3.Connection) -> None:
    """The ladder line, run: v14 creates ``doc_runs`` and owes nobody a row.

    A database stopped at v13 (the state every upgrade test above rewinds to and re-applies)
    must come up with the table *empty*: the ledger starts counting at the first fire this
    build runs, and an upgrade that invented a row would be the catch-up rule reading a night
    that never happened.
    """
    tables = {
        row[1]
        for row in conn.execute("SELECT type, name FROM sqlite_master WHERE type = 'table'")
    }
    assert "doc_runs" in tables
    assert conn.execute("SELECT COUNT(*) FROM doc_runs").fetchone()[0] == 0
    assert DocumentsStore(conn).last_run() is None


def test_record_run_reads_back_the_fires_whole_arithmetic(store: DocumentsStore) -> None:
    """One row per fire, sums across roots, and ``stopped``/``fatal`` survive the round trip."""
    run_id = store.record_run(
        started_at="2026-11-08T02:00:00+00:00",
        finished_at="2026-11-08T02:31:00+00:00",
        roots_walked=2,
        roots_refused=1,
        seen=40,
        unchanged=33,
        indexed=5,
        chunks=18,
        skipped=2,
        retired=1,
        failures=1,
        stopped=True,
        fatal="C:/gone: cannot start indexing",
        note="C:/locked: access denied",
    )
    assert run_id > 0
    last = store.last_run()
    assert last is not None
    assert last.started_at == "2026-11-08T02:00:00+00:00"
    assert (last.roots_walked, last.roots_refused) == (2, 1)
    assert (last.seen, last.unchanged, last.indexed, last.chunks) == (40, 33, 5, 18)
    assert (last.skipped, last.retired, last.failures) == (2, 1, 1)
    assert last.stopped is True
    assert last.fatal == "C:/gone: cannot start indexing"
    assert last.note == "C:/locked: access denied"


def test_the_ledger_keeps_a_fire_that_walked_nothing(store: DocumentsStore) -> None:
    """A refused fire is still a fire — the catch-up rule must read the night as spent.

    This is the row's whole argument for existing: catch-up without a persisted record of the
    last scheduled fire is a scheduler that quietly re-fires every launch. Zero roots walked,
    zero refused, a note saying why — and it is still *the* last run.
    """
    store.record_run(
        started_at="2026-11-08T02:00:00+00:00",
        finished_at="2026-11-08T02:00:01+00:00",
        roots_walked=0,
        roots_refused=0,
        seen=0,
        unchanged=0,
        indexed=0,
        chunks=0,
        skipped=0,
        retired=0,
        failures=0,
        stopped=False,
        note="no folder is declared in the Documents panel — nothing to walk",
    )
    last = store.last_run()
    assert last is not None
    assert (last.roots_walked, last.roots_refused) == (0, 0)
    assert "nothing to walk" in last.note


def test_last_run_is_the_newest_fire_not_the_largest(store: DocumentsStore) -> None:
    """Insertion order, not arithmetic, decides what "last night" means."""
    for minute, seen in (("02:00:00", 5), ("03:00:00", 9)):
        store.record_run(
            started_at=f"2026-11-08T{minute}+00:00",
            finished_at=f"2026-11-08T{minute}+00:01",
            roots_walked=1,
            roots_refused=0,
            seen=seen,
            unchanged=0,
            indexed=seen,
            chunks=seen,
            skipped=0,
            retired=0,
            failures=0,
            stopped=False,
        )
    last = store.last_run()
    assert last is not None
    assert last.started_at == "2026-11-08T03:00:00+00:00"
    assert last.seen == 9


def test_the_ledger_survives_the_withdrawal_of_the_root_it_walked(store: DocumentsStore) -> None:
    """The history of what ran stays when its subject goes — no cascade, no FK, no surprise.

    v13's cascade takes a root's *file verdicts* with it; v14's deliberately does not. Removing
    a source rewrites nobody's receipt: an audit trail that deletes itself when its subject is
    removed is a receipt that vanishes with the purchase.
    """
    seeded(store)
    store.record_run(
        started_at="2026-11-08T02:00:00+00:00",
        finished_at="2026-11-08T02:01:00+00:00",
        roots_walked=1,
        roots_refused=0,
        seen=3,
        unchanged=0,
        indexed=1,
        chunks=3,
        skipped=1,
        retired=0,
        failures=1,
        stopped=False,
    )
    assert store.remove_source("C:/Users/user/Desktop") == 3
    last = store.last_run()
    assert last is not None
    assert last.seen == 3
    assert store.counts() == {"indexed": 0, "failed": 0, "skipped": 0, "chunks": 0}


# ---------------------------------------------------- the whole-corpus listing (ADR-170)


def test_all_files_asks_the_table_once_across_every_root(
    store: DocumentsStore, conn: sqlite3.Connection
) -> None:
    """The map's "what does the corpus hold", pinned as ONE question (ADR-170).

    ``all_files`` exists because the map must not page the corpus root-by-root and call N
    answers one collection — ADR-160's law seen from this end — and because ``search_files("%")``
    would be a listing wearing a search's coat. The discriminating shape is a row living in a
    *second* declared root: one root's slice can never answer this.

    The rows go in by SQL, not by ``record_file``, because this test pins the ORDER and
    ``record_file`` stamps wall-clock time: an ordering test that raced the clock would pin
    nothing. (The store's own FK law still applies — both roots are declared first.)
    """
    store.add_source("C:/docs")
    store.add_source("D:/autres")
    for path, root, at in [
        ("C:/docs/older.md", "C:/docs", "2026-11-09T00:00:00+00:00"),
        ("D:/autres/newer.md", "D:/autres", "2026-11-11T00:00:00+00:00"),
        ("C:/docs/middle.md", "C:/docs", "2026-11-10T00:00:00+00:00"),
    ]:
        conn.execute(
            "INSERT INTO doc_files (path, root, sha256, size, mtime, status, indexed_at) "
            "VALUES (?, ?, 'aa', 1, 0, 'indexed', ?)",
            (path, root, at),
        )
    files, truncated = store.all_files()
    assert [f.path for f in files] == [
        "D:/autres/newer.md",
        "C:/docs/middle.md",
        "C:/docs/older.md",
    ]
    assert truncated is False
    # Newest-first is `search_files`'s order, and a tie inside one instant breaks on the path —
    # pinned both ways at once: the same-second rows sit in DIFFERENT roots, so the tie-break is
    # not accidentally "insertion order" or "root order" wearing the path's name.
    conn.execute(
        "INSERT INTO doc_files (path, root, sha256, size, mtime, status, indexed_at) "
        "VALUES ('C:/docs/zebra.md', 'C:/docs', 'aa', 1, 0, 'indexed', "
        "'2026-11-11T00:00:00+00:00')"
    )
    assert [f.path for f in store.all_files()[0]][:2] == [
        "C:/docs/zebra.md",
        "D:/autres/newer.md",
    ]


def test_all_files_caps_honestly_the_limit_plus_one_way(store: DocumentsStore) -> None:
    """The map hands its node cap to this method, so "did I see everything" must answer the
    way every other page in this store answers it: ``limit + 1`` asks, the extra row flips
    ``truncated``, and the returned page stays at ``limit`` rows. A cap of 0 is not "nothing
    and nothing truncated" — it is the loudest truncation there is."""
    store.add_source("C:/docs")
    for n in range(7):
        store.record_file(
            path=f"C:/docs/same-{n}.txt",
            root="C:/docs",
            sha256="aa",
            size=1,
            mtime=0,
            status="indexed",
            chunks=1,
        )
    files, truncated = store.all_files(limit=5)
    assert len(files) == 5
    assert truncated is True
    files, truncated = store.all_files(limit=7)
    assert len(files) == 7
    assert truncated is False
    files, truncated = store.all_files(limit=0)
    assert files == []
    assert truncated is True
