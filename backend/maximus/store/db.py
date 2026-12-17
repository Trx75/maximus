"""SQLite connection setup, the migration runner, and the shared transaction frame.

The pragmas are the interesting part, and each one is a decision rather than boilerplate:

``journal_mode=WAL``     a reader (an export, a memory query in M5) never blocks the writer,
                         and a crash leaves a readable database rather than a truncated one.
``synchronous=NORMAL``   in WAL mode this survives an application crash but not a power cut;
                         ``FULL`` would survive both at a measurable cost on every message.
                         Stated plainly because it bounds what "durable" means here.
``foreign_keys=ON``      off by default in SQLite; the schema's invariants depend on it.
``busy_timeout``         a second connection waits rather than raising ``database is locked``.
"""

from __future__ import annotations

import contextlib
import logging
import sqlite3
from collections.abc import Iterator
from pathlib import Path

from ..events import now_iso
from .migrations import LATEST_VERSION, MIGRATIONS, SCHEMA_TABLE

log = logging.getLogger("maximus.store")


class SchemaTooNew(RuntimeError):
    """The database was written by a newer Maximus than this one, or is not ours at all."""


def connect(path: Path) -> sqlite3.Connection:
    """Open (creating the directory if needed) and apply the connection pragmas."""
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path), isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=2000")
    return conn


@contextlib.contextmanager
def unit(conn: sqlite3.Connection) -> Iterator[None]:
    """One atomic unit of work on a connection the stores share.

    Every store method already opens its own ``BEGIN``/``COMMIT``, and that is enough for a
    write that belongs to one table. It is not enough for a write that belongs to two stores:
    accepting a dream proposal inserts a row in ``facts`` and a decision in
    ``dream_proposals`` that cites it, and a process cut off between the two leaves a memory
    the journal still claims is waiting — which the person can then accept a second time and
    store twice.

    ``BEGIN`` inside a transaction is an error in SQLite, so the inner frames join the
    transaction already open instead of starting one of their own: the outermost frame is the
    one that commits, and a failure anywhere inside rolls the whole thing back. A store method
    called on its own is its own outermost frame, which is the behaviour it had before.
    """
    if conn.in_transaction:
        yield
        return
    conn.execute("BEGIN")
    try:
        yield
        conn.execute("COMMIT")
    except BaseException:
        # The failing statement may already have ended the transaction itself, and there is
        # nothing a caller can do about a rollback that had nothing to roll back. Suppressing
        # it here keeps the error that *caused* the rollback the one the caller sees.
        with contextlib.suppress(sqlite3.Error):
            conn.execute("ROLLBACK")
        raise


def current_version(conn: sqlite3.Connection) -> int:
    """The highest applied migration, or 0 for a database with no schema table yet."""
    table = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = ?", (SCHEMA_TABLE,)
    ).fetchone()
    if table is None:
        return 0
    applied = conn.execute(f"SELECT MAX(version) FROM {SCHEMA_TABLE}").fetchone()
    return int(applied[0] or 0)


def migrate(conn: sqlite3.Connection) -> int:
    """Apply every pending migration. Returns the version the database is now at.

    A database that already has tables but no ``schema_meta`` is refused: it is not ours,
    and writing into it would be a silent guess about what the existing schema means.

    ``schema_meta`` itself does not count as one of those tables. The table is created and
    committed outside the first step's transaction, so a database can legitimately be left with
    that table and no rows in it — killed between the create and v1's ``COMMIT``, or a v1 that
    failed and rolled back. Counting it would refuse exactly the file this function exists to
    finish, with a message claiming the table is absent, on every launch from then on.
    """
    version = current_version(conn)
    if version > LATEST_VERSION:
        msg = f"database schema v{version} is newer than this build (v{LATEST_VERSION})"
        raise SchemaTooNew(msg)

    if version == 0 and conn.execute(
        "SELECT COUNT(*) FROM sqlite_master "
        "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' AND name != ?",
        (SCHEMA_TABLE,),
    ).fetchone()[0]:
        msg = "refusing to migrate a database that has tables but no schema_meta"
        raise SchemaTooNew(msg)

    conn.execute(
        f"CREATE TABLE IF NOT EXISTS {SCHEMA_TABLE} ("
        "    version    INTEGER PRIMARY KEY,"
        "    name       TEXT NOT NULL,"
        "    applied_at TEXT NOT NULL"
        ")"
    )

    for step in MIGRATIONS:
        if step.version <= version:
            continue
        if step.version != version + 1:
            msg = f"migration sequence has a gap at v{step.version}"
            raise SchemaTooNew(msg)
        # A step that rebuilds a table other tables point at needs foreign keys off, and the
        # pragma has to be applied *here*: SQLite ignores ``PRAGMA foreign_keys`` inside a
        # transaction, so it cannot be a statement inside the step's own tuple. Leaving them on
        # is not a theoretical problem — dropping a referenced table runs an implicit DELETE with
        # the foreign-key actions, and the ``ON DELETE CASCADE`` on ``job_runs.job_id`` then
        # deletes the run log (measured on a copy of the v5 jobs schema: three run rows in, zero
        # out with the pragma left on, three out with it off).
        if step.foreign_keys_off:
            conn.execute("PRAGMA foreign_keys=OFF")
        # One transaction per step; SQLite's DDL is transactional, so a step that fails
        # halfway leaves neither tables nor a version row. ``executescript`` is avoided on
        # purpose — it manages the transaction itself and defeats the BEGIN below.
        conn.execute("BEGIN")
        try:
            for statement in step.statements:
                conn.execute(statement)
            conn.execute(
                f"INSERT INTO {SCHEMA_TABLE} (version, name, applied_at) VALUES (?, ?, ?)",
                (step.version, step.name, now_iso()),
            )
            conn.execute("COMMIT")
        except sqlite3.Error:
            # Nothing may be left open to roll back — the failing statement can have ended
            # the transaction itself. The original error is what matters, so it is re-raised.
            with contextlib.suppress(sqlite3.Error):
                conn.execute("ROLLBACK")
            raise
        finally:
            if step.foreign_keys_off:
                conn.execute("PRAGMA foreign_keys=ON")
        version = step.version
        log.info("applied migration v%s (%s)", step.version, step.name)

    return version
