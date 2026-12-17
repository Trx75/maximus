"""Ordered schema migrations.

Each step runs in its own transaction and is recorded in ``schema_meta`` only if that step
succeeded, so a crash between steps cannot leave a half-applied step marked applied.

Steps are a tuple of statements rather than one script because ``sqlite3.executescript``
manages transactions itself — it commits, and the explicit BEGIN around it is gone by the
time the runner tries to COMMIT. That was not a theory: the first version of this runner
failed with "cannot commit - no transaction is active". One statement per ``execute`` keeps
the transaction ours.

A database newer than this code is refused rather than downgraded or ignored. The
alternative — an older backend writing into a schema it does not understand — is the kind
of damage nobody notices until the data is read back wrong.
"""

from __future__ import annotations

from dataclasses import dataclass

SCHEMA_TABLE = "schema_meta"


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    statements: tuple[str, ...]
    #: Whether the runner must turn ``PRAGMA foreign_keys`` off for this step. Only one step
    #: needs it, and only because it rebuilds a table that another table points at — see
    #: :func:`maximus.store.db.migrate`, which applies the pragma *outside* the transaction
    #: because SQLite ignores it inside one.
    foreign_keys_off: bool = False


# M2: the raw conversation log. `messages.id` is an explicit integer key so append order is
# a property of the data, not of a timestamp that two fast writes could share.
_V1_CONVERSATIONS: tuple[str, ...] = (
    """
    CREATE TABLE conversations (
        id          TEXT PRIMARY KEY,
        title       TEXT NOT NULL DEFAULT '',
        created_at  TEXT NOT NULL,
        updated_at  TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE messages (
        id              INTEGER PRIMARY KEY,
        conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        turn_id         TEXT,
        role            TEXT NOT NULL CHECK (role IN ('system', 'user', 'assistant')),
        content         TEXT NOT NULL,
        -- A cancelled turn keeps its partial text, labelled. 'complete' is the only state
        -- that may be presented to the model as a finished answer.
        state           TEXT NOT NULL DEFAULT 'complete'
                        CHECK (state IN ('complete', 'cancelled', 'failed')),
        model           TEXT,
        finish_reason   TEXT,
        created_at      TEXT NOT NULL
    )
    """,
    "CREATE INDEX messages_by_conversation ON messages(conversation_id, id)",
    "CREATE INDEX messages_turn ON messages(turn_id)",
    # Append-only, enforced by the schema rather than by good intentions: a correction
    # becomes a new row and a derived interpretation, never a rewrite of what the model
    # actually said (ARCHITECTURE.md §5). DELETE is deliberately not blocked — SECURITY.md
    # §6 promises that deleting a conversation is a real delete, and cascades arrive here.
    """
    CREATE TRIGGER messages_no_update BEFORE UPDATE ON messages
    BEGIN
        SELECT RAISE(ABORT, 'messages is append-only; write a new row instead');
    END
    """,
)

# M5: derived memory (ARCHITECTURE.md §5). Everything here is *derived* — a fact is Maximus's
# interpretation of what was said, and `messages` remains what was actually said. The two are
# separate tables on purpose: a memory that could rewrite the transcript would destroy the
# only evidence for why the memory exists.
_V2_MEMORY: tuple[str, ...] = (
    """
    CREATE TABLE episodes (
        id              TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        started_at      TEXT NOT NULL,
        ended_at        TEXT,
        summary         TEXT NOT NULL DEFAULT '',
        -- How much this episode deserves to be consolidated later. A number the pipeline
        -- sets, not a number the user tunes.
        salience        REAL NOT NULL DEFAULT 0.5 CHECK (salience >= 0.0 AND salience <= 1.0),
        created_at      TEXT NOT NULL
    )
    """,
    "CREATE INDEX episodes_by_conversation ON episodes(conversation_id, started_at)",
    """
    CREATE TABLE facts (
        id                TEXT PRIMARY KEY,
        -- The five kinds the brief's memory section asks for: preferences, plain facts,
        -- projects, decisions, and lessons learned. `kind` decides how the UI groups them
        -- and what dream mode may consolidate.
        kind              TEXT NOT NULL
                          CHECK (kind IN ('preference', 'fact', 'project', 'decision', 'lesson')),
        subject           TEXT NOT NULL DEFAULT '',
        predicate         TEXT NOT NULL DEFAULT '',
        value             TEXT NOT NULL,
        -- Explicit vs inferred, in the schema rather than in a comment. 'user' means the user
        -- said it; 'model' means the model concluded it; 'dream' means the overnight
        -- pipeline derived it. A memory's provenance changes how much weight it gets and
        -- who is allowed to correct it.
        origin            TEXT NOT NULL CHECK (origin IN ('user', 'model', 'dream')),
        -- Which raw record this came from. SET NULL, not CASCADE: deleting a conversation
        -- must be a real delete (SECURITY.md §6), and a fact that outlives its evidence
        -- keeps its value but loses its claim to be cited.
        source_message_id INTEGER REFERENCES messages(id) ON DELETE SET NULL,
        confidence        REAL NOT NULL DEFAULT 1.0 CHECK (confidence >= 0.0 AND confidence <= 1.0),
        -- A contradiction flips this; it never deletes the row it contradicts.
        status            TEXT NOT NULL DEFAULT 'active'
                          CHECK (status IN ('active', 'contradicted', 'superseded', 'rejected')),
        created_at        TEXT NOT NULL,
        updated_at        TEXT NOT NULL,
        superseded_by     TEXT REFERENCES facts(id) ON DELETE SET NULL
    )
    """,
    "CREATE INDEX facts_status ON facts(status, updated_at)",
    # Contradiction detection looks for "same thing, said differently", and it does it with
    # an index rather than a scan.
    "CREATE INDEX facts_subject ON facts(subject, predicate)",
    """
    CREATE TABLE fact_revisions (
        id         INTEGER PRIMARY KEY,
        -- SET NULL on purpose: when a fact is deleted its revisions survive as the record
        -- that it existed and what it said. SECURITY.md §6 promises that a real delete
        -- leaves a tombstone, and a cascade would leave nothing.
        fact_id    TEXT REFERENCES facts(id) ON DELETE SET NULL,
        field      TEXT NOT NULL,
        old_value  TEXT,
        new_value  TEXT,
        reason     TEXT NOT NULL DEFAULT '',
        actor      TEXT NOT NULL CHECK (actor IN ('user', 'model', 'dream', 'system')),
        created_at TEXT NOT NULL
    )
    """,
    "CREATE INDEX revisions_by_fact ON fact_revisions(fact_id, id)",
    """
    CREATE TABLE fact_conflicts (
        id          TEXT PRIMARY KEY,
        a_id        TEXT NOT NULL REFERENCES facts(id) ON DELETE CASCADE,
        b_id        TEXT NOT NULL REFERENCES facts(id) ON DELETE CASCADE,
        detected_at TEXT NOT NULL,
        -- Empty until a person (or dream mode) decides. An unresolved conflict is shown in
        -- the explorer; it is not quietly resolved by whichever row was written last.
        resolution  TEXT NOT NULL DEFAULT '',
        resolved_at TEXT
    )
    """,
    "CREATE INDEX conflicts_open ON fact_conflicts(resolved_at, detected_at)",
    # ------------------------------------------------------------------ FTS5
    #
    # External-content tables: the text stays in `facts`/`messages` and FTS5 holds only the
    # index, so there is one copy of the user's words and one place that could drift.
    # Porter stemming is on because "remember I like hiking" should answer a search for
    # "hike"; `remove_diacritics 2` so "café" answers "cafe". No vector index — ADR-006
    # gates embeddings behind a measured retrieval failure, and M5 is where that gets measured.
    """
    CREATE VIRTUAL TABLE facts_fts USING fts5(
        value, subject, predicate,
        content='facts', content_rowid='rowid',
        tokenize='porter unicode61 remove_diacritics 2'
    )
    """,
    # The three sync triggers are the standard external-content pattern. Without them the
    # index and the rows disagree, and a search that returns a row `facts` says is
    # superseded is worse than a search that returns nothing.
    """
    CREATE TRIGGER facts_fts_ai AFTER INSERT ON facts BEGIN
        INSERT INTO facts_fts (rowid, value, subject, predicate)
        VALUES (new.rowid, new.value, new.subject, new.predicate);
    END
    """,
    """
    CREATE TRIGGER facts_fts_ad AFTER DELETE ON facts BEGIN
        INSERT INTO facts_fts (facts_fts, rowid, value, subject, predicate)
        VALUES ('delete', old.rowid, old.value, old.subject, old.predicate);
    END
    """,
    """
    CREATE TRIGGER facts_fts_au AFTER UPDATE ON facts BEGIN
        INSERT INTO facts_fts (facts_fts, rowid, value, subject, predicate)
        VALUES ('delete', old.rowid, old.value, old.subject, old.predicate);
        INSERT INTO facts_fts (rowid, value, subject, predicate)
        VALUES (new.rowid, new.value, new.subject, new.predicate);
    END
    """,
    """
    CREATE VIRTUAL TABLE messages_fts USING fts5(
        content,
        content='messages', content_rowid='id',
        tokenize='porter unicode61 remove_diacritics 2'
    )
    """,
    # No UPDATE trigger: `messages` has a BEFORE UPDATE trigger that raises, so there is no
    # such thing as an updated message row to keep in step.
    """
    CREATE TRIGGER messages_fts_ai AFTER INSERT ON messages BEGIN
        INSERT INTO messages_fts (rowid, content) VALUES (new.id, new.content);
    END
    """,
    """
    CREATE TRIGGER messages_fts_ad AFTER DELETE ON messages BEGIN
        INSERT INTO messages_fts (messages_fts, rowid, content)
        VALUES ('delete', old.id, old.content);
    END
    """,
    # A database that already has conversations gets its existing transcript indexed now.
    # Skipping this is the quiet bug: search would work for every new message and find
    # nothing from before the upgrade, which reads as "the memory forgot last week".
    "INSERT INTO messages_fts (rowid, content) SELECT id, content FROM messages",
)

# M6: dream mode (ARCHITECTURE.md §5). Note what is *not* here: no table for memories dream
# decided to keep. A consolidated memory is a `facts` row with origin='dream', written through
# the same contradiction rule as every other memory, because a second place to store memories
# is a second place for the truth to disagree with itself. What this migration adds is the
# bookkeeping around one run: the job, its proposals, and the episodes it read.
_V3_DREAM: tuple[str, ...] = (
    """
    CREATE TABLE dream_jobs (
        id            TEXT PRIMARY KEY,
        started_at    TEXT NOT NULL,
        -- Null while the job is running. A row left 'running' with no finished_at after a
        -- restart is a crashed run, and the recovery path reads that rather than guessing.
        finished_at   TEXT,
        status        TEXT NOT NULL DEFAULT 'running'
                      CHECK (status IN ('running', 'completed', 'cancelled', 'failed')),
        -- A dry run changes nothing durable, and the record that it happened is the audit
        -- trail rather than a change to anyone's memory.
        dry_run       INTEGER NOT NULL DEFAULT 0 CHECK (dry_run IN (0, 1)),
        -- The last stage that *finished*, and the cursor the next run continues from. Both
        -- are written at a stage boundary and never inside one, which is what lets a
        -- cancelled or crashed job resume without redoing finished work.
        stage         TEXT NOT NULL DEFAULT '',
        checkpoint    TEXT NOT NULL DEFAULT '',
        report        TEXT NOT NULL DEFAULT '',
        error         TEXT NOT NULL DEFAULT '',
        model         TEXT NOT NULL DEFAULT '',
        -- Counted from the provider's own usage report, not estimated from characters.
        tokens_used   INTEGER NOT NULL DEFAULT 0,
        calls_used    INTEGER NOT NULL DEFAULT 0,
        cancel_reason TEXT NOT NULL DEFAULT '',
        requested_by  TEXT NOT NULL DEFAULT 'scheduler'
                      CHECK (requested_by IN ('scheduler', 'user'))
    )
    """,
    "CREATE INDEX dream_jobs_started ON dream_jobs(started_at DESC)",
    "CREATE INDEX dream_jobs_status ON dream_jobs(status, started_at)",
    # `episodes` shipped in v2 with no producer. This is the producer's bookkeeping: which
    # message range an episode covers (so a re-run is idempotent rather than a second copy of
    # last week), which job read it, and when it was consolidated.
    "ALTER TABLE episodes ADD COLUMN first_message_id INTEGER",
    "ALTER TABLE episodes ADD COLUMN last_message_id INTEGER",
    "ALTER TABLE episodes ADD COLUMN job_id TEXT REFERENCES dream_jobs(id) ON DELETE SET NULL",
    "ALTER TABLE episodes ADD COLUMN consolidated_at TEXT",
    "CREATE INDEX episodes_by_job ON episodes(job_id, started_at)",
    "CREATE INDEX episodes_unconsolidated ON episodes(consolidated_at, started_at)",
    """
    CREATE TABLE dream_proposals (
        id           TEXT PRIMARY KEY,
        job_id       TEXT NOT NULL REFERENCES dream_jobs(id) ON DELETE CASCADE,
        kind         TEXT NOT NULL
                     CHECK (kind IN ('preference', 'fact', 'project', 'decision', 'lesson')),
        value        TEXT NOT NULL,
        subject      TEXT NOT NULL DEFAULT '',
        predicate    TEXT NOT NULL DEFAULT '',
        confidence   REAL NOT NULL DEFAULT 0.5 CHECK (confidence >= 0.0 AND confidence <= 1.0),
        -- Why the pipeline thinks this is worth keeping, and which messages it came from.
        -- A proposal nobody can read is an instruction the user is expected to trust.
        rationale    TEXT NOT NULL DEFAULT '',
        evidence     TEXT NOT NULL DEFAULT '',
        -- 'pending' is the normal state: dream proposes, a person decides. 'duplicate' and
        -- 'conflict' are parked with a reason naming what they collide with, and they stay
        -- readable rather than vanishing.
        status       TEXT NOT NULL DEFAULT 'pending'
                     CHECK (status IN ('pending', 'accepted', 'rejected', 'duplicate', 'conflict')),
        decided_at   TEXT,
        decided_by   TEXT CHECK (decided_by IN ('user', 'system')),
        -- Set when a proposal becomes a memory. SET NULL, not CASCADE: forgetting that
        -- memory must not erase the record that it was once proposed.
        fact_id      TEXT REFERENCES facts(id) ON DELETE SET NULL,
        note         TEXT NOT NULL DEFAULT '',
        created_at   TEXT NOT NULL
    )
    """,
    "CREATE INDEX proposals_open ON dream_proposals(status, created_at)",
    "CREATE INDEX proposals_by_job ON dream_proposals(job_id, created_at)",
)

# M8: one sentence about *why* a job ran, next to the job row.
#
# ``requested_by`` answers who asked — the clock or a person — and that vocabulary is closed on
# purpose: it is the column the "did the scheduled run happen" question is asked with. A
# catch-up run *was* asked for by the clock, one morning late because the machine was off at
# 03:30, so it belongs to ``'scheduler'`` and the fact that it was late goes here instead. That
# is also why this is an ``ADD COLUMN`` rather than a rebuilt table: widening the CHECK would
# have meant dropping a table two other tables hold foreign keys to, for a distinction that is
# prose rather than a category.
_V4_DREAM_NOTE: tuple[str, ...] = (
    "ALTER TABLE dream_jobs ADD COLUMN note TEXT NOT NULL DEFAULT ''",
)

# M9: scheduled jobs (ADR-045). Two tables, and the split is the whole design: `jobs` is what
# the person asked for and can edit at any moment, `job_runs` is what actually happened. They
# are not one table with a "last run" column because an edited schedule must not rewrite its
# own history — a job whose start time moved to 09:30 still ran at 09:00 on Tuesday, and the
# row that says so has to survive the edit that would otherwise "explain" it away.
_V5_JOBS: tuple[str, ...] = (
    """
    CREATE TABLE jobs (
        id               TEXT PRIMARY KEY,
        name             TEXT NOT NULL,
        -- The prompt for the first run, and for every run when there is no recurring one.
        base_prompt      TEXT NOT NULL,
        -- The prompt for every run after the first. Empty means `base_prompt` every time,
        -- which is the brief's "optional recurring prompt" stated as a value rather than as
        -- a nullable column a reader has to guess the meaning of.
        recurring_prompt TEXT NOT NULL DEFAULT '',
        -- Local wall-clock start, 'YYYY-MM-DDTHH:MM', no offset. Local on purpose: a desktop
        -- assistant runs when this machine is on, and "every morning at 09:00" is a sentence
        -- about this machine's morning (the same reasoning dream/scheduler.py gives for its
        -- local HH:MM schedule).
        start_at         TEXT NOT NULL,
        frequency        TEXT NOT NULL
                         CHECK (frequency IN ('day', 'week', 'month', 'year')),
        enabled          INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
        created_at       TEXT NOT NULL,
        updated_at       TEXT NOT NULL
    )
    """,
    # The clock's own query: enabled jobs, ordered by when they next want to run.
    "CREATE INDEX jobs_enabled ON jobs(enabled, start_at)",
    """
    CREATE TABLE job_runs (
        id            TEXT PRIMARY KEY,
        -- CASCADE, unlike the memory tables' SET NULL: a run row is only ever read next to
        -- the job it belongs to, and SECURITY.md §6 promises that deleting a thing is a real
        -- delete rather than a row that outlives its subject.
        job_id        TEXT NOT NULL REFERENCES jobs(id) ON DELETE CASCADE,
        started_at    TEXT NOT NULL,
        -- Null while it runs. A row left 'running' with no finished_at after a restart is a
        -- process that died mid-turn, and the recovery path reads that rather than guessing —
        -- the same rule dream_jobs carries.
        finished_at   TEXT,
        status        TEXT NOT NULL DEFAULT 'running'
                      CHECK (status IN ('running', 'completed', 'cancelled', 'failed',
                                        'skipped')),
        -- Which prompt this run actually sent. Derivable from the job's two prompts and the
        -- run count, and stored anyway: "what did it ask the model on the 14th" is a question
        -- with an answer in the row, not a reconstruction from a schedule that may have been
        -- edited since.
        prompt        TEXT NOT NULL DEFAULT '',
        output        TEXT NOT NULL DEFAULT '',
        error         TEXT NOT NULL DEFAULT '',
        -- The occurrence this run belongs to, as a local wall-clock string; empty for a run
        -- someone asked for by hand. This is what makes "did the 09:00 run happen today" a
        -- lookup rather than an inference, and it is what a catch-up run names.
        scheduled_for TEXT NOT NULL DEFAULT '',
        requested_by  TEXT NOT NULL DEFAULT 'scheduler'
                      CHECK (requested_by IN ('scheduler', 'user')),
        -- The turn this run took. Set as soon as the runtime accepts it, which is what makes
        -- "stop it" possible at all, and what ties the run to the rows in `messages`.
        turn_id       TEXT,
        model         TEXT NOT NULL DEFAULT '',
        note          TEXT NOT NULL DEFAULT '',
        -- Whether `output` is the whole answer or the front of it. Stated in the row rather
        -- than left to be inferred from a length that happens to equal the cap.
        truncated     INTEGER NOT NULL DEFAULT 0 CHECK (truncated IN (0, 1))
    )
    """,
    "CREATE INDEX job_runs_by_job ON job_runs(job_id, started_at DESC)",
    "CREATE INDEX job_runs_started ON job_runs(started_at DESC)",
    "CREATE INDEX job_runs_status ON job_runs(status, started_at)",
)

# M10: a job can repeat every *n* of its unit, and the unit list grows to minutes and hours.
#
# This one rebuilds `jobs` rather than altering it, and the reason is the CHECK: SQLite cannot
# widen a CHECK in place, and the v5 one enumerates four frequencies, so a row saying `minute`
# is refused by the schema itself (measured: "CHECK constraint failed: frequency IN (...)").
#
# The rebuild is the documented recipe — build the new table, copy, drop the old, rename, put
# the index back — and it has one footgun worth writing down rather than discovering: dropping a
# table that another table references runs an implicit DELETE with the foreign-key actions, so
# with `foreign_keys=ON` the `ON DELETE CASCADE` on `job_runs.job_id` **deletes the run log**.
# Measured both ways on a copy of the v5 schema: three run rows in, **zero** out with the pragma
# left on, three out with it off. Hence `foreign_keys_off=True` on this step, applied by the
# runner outside the transaction — inside one the pragma is a no-op, which is the other half of
# why this cannot be written as an ordinary statement in the tuple.
_V6_JOB_INTERVAL: tuple[str, ...] = (
    """
    CREATE TABLE jobs_new (
        id               TEXT PRIMARY KEY,
        name             TEXT NOT NULL,
        base_prompt      TEXT NOT NULL,
        recurring_prompt TEXT NOT NULL DEFAULT '',
        start_at         TEXT NOT NULL,
        frequency        TEXT NOT NULL
                         CHECK (frequency IN ('minute', 'hour', 'day', 'week', 'month', 'year')),
        -- How many of the chosen unit one occurrence is from the next: `15` + `minute` is a
        -- quarter hour, `2` + `week` is a fortnight. One rule for every unit rather than a
        -- count that is meaningful for two of them and must be remembered to ignore for the
        -- rest. `1` is exactly what v5 meant, and every copied row gets it.
        every            INTEGER NOT NULL DEFAULT 1 CHECK (every >= 1),
        enabled          INTEGER NOT NULL DEFAULT 1 CHECK (enabled IN (0, 1)),
        created_at       TEXT NOT NULL,
        updated_at       TEXT NOT NULL
    )
    """,
    "INSERT INTO jobs_new (id, name, base_prompt, recurring_prompt, start_at, frequency,"
    " every, enabled, created_at, updated_at)"
    " SELECT id, name, base_prompt, recurring_prompt, start_at, frequency, 1, enabled,"
    " created_at, updated_at FROM jobs",
    "DROP TABLE jobs",
    "ALTER TABLE jobs_new RENAME TO jobs",
    # The index went with the dropped table; the clock's query needs it on the new one.
    "CREATE INDEX jobs_enabled ON jobs(enabled, start_at)",
)

# v7: a file the person attached to a message. The bytes are *not* in here — they live in a file
# under the attachments directory, and this row is what makes that file findable, attributable and
# impossible to spoof. `path` is written by the backend, never by the client: the client sends a
# name and bytes, and the name is only ever a display name (see ``store/attachments.py``), because
# a path that arrived over the socket is a path the backend would be trusting with its own disk.
# `message_id` is nullable on purpose: picking a file and sending it are two moments, and a file
# that was picked and never sent is still a file this process wrote.
_V7_ATTACHMENTS: tuple[str, ...] = (
    """
    CREATE TABLE attachments (
        id              TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL
                        REFERENCES conversations(id) ON DELETE CASCADE,
        -- Set when a turn carrying this attachment is recorded. A turn that was cancelled before
        -- it wrote its rows leaves this null, which is the honest state rather than a lie about
        -- the message it "belonged" to.
        message_id      INTEGER REFERENCES messages(id) ON DELETE CASCADE,
        turn_id         TEXT,
        name            TEXT NOT NULL,
        path            TEXT NOT NULL,
        bytes           INTEGER NOT NULL CHECK (bytes >= 0),
        -- Order, stated as data and not left to the rowid. The order a person picked files in is
        -- what the transcript and a later prompt both show them, and a rebuild of this table (the
        -- v6 pattern shows the app does rebuild tables) would reassign rowids and quietly shuffle
        -- two files. Set at insert from how many files this conversation already holds.
        position        INTEGER NOT NULL,
        -- Not a display detail: two turns can attach files with the same name, and the digest is
        -- the only thing that tells them apart afterwards.
        sha256          TEXT NOT NULL,
        media_type      TEXT NOT NULL DEFAULT '',
        created_at      TEXT NOT NULL
    )
    """,
    # The transcript query is "what belongs to this conversation, in the order they were picked",
    # and it runs on every connect.
    "CREATE INDEX attachments_conversation ON attachments(conversation_id, position)",
)

# v8: the two attachment lookups v7 left unindexed. Both run per paint, not per upload: the
# transcript joins chips onto message rows by ``message_id``, and the activity list pulls the
# pictures a turn produced by ``turn_id`` (ADR-070). The v7 index answers neither — an index on
# ``(conversation_id, position)`` cannot serve a predicate on a column it does not lead with, so
# each of those queries was a scan of every attachment this machine has ever held. Two small
# indexes, and no table rebuild, which is why this step needs no ``foreign_keys_off``.
_V8_ATTACHMENT_LOOKUPS: tuple[str, ...] = (
    "CREATE INDEX attachments_message ON attachments(message_id)",
    "CREATE INDEX attachments_turn ON attachments(turn_id)",
)

# v9: an index the contradiction rule can reach. ``facts_subject`` (v2) leads with the raw column,
# and the rule compares *normalised* text — ``lower(trim(subject))`` — because "Lives in  Rotterdam"
# and "lives in rotterdam" are one claim restated rather than two facts that look different. A
# function around a column puts that column out of reach of an index built on it, so the check that
# runs on every memory write and every correction was a scan of every fact this machine holds. The
# expression on both sides of the query is the same expression as the one below, which is what lets
# the planner use it; ``status`` is the query's other predicate.
_V9_CONFLICT_LOOKUP: tuple[str, ...] = (
    "CREATE INDEX facts_subject_normalised"
    " ON facts(lower(trim(subject)), lower(trim(predicate)), status)",
)

# v10: the record of what a turn *did*, which until now existed only as a line in the log file and
# as frames on a bus that lives as long as the process. A person who restarts the app got the words
# back and lost the work — measured on this machine before the step was written: **456**
# `turn … ran …` lines in `data/logs/maximus.log`, **6** of the **15** stored conversations holding
# turns whose calls the log knows and the store has no table for, **42** such calls, the largest
# single turn at **71** (ADR-111).
#
# One row per settled call, and only settled: `tool.started` has no counterpart here because a
# call that never finished has no outcome to record, and the window's own rule for a half-seen
# call is the same (`server/bus.py`, `tool.parked` — a row with no way to close is a worse
# answer than the outcome row).
#
# `turn_id` is deliberately **not** a foreign key. `record_turn` writes an assistant row only when
# the model produced text, so a turn that acted and said nothing has no assistant row to point at,
# and its calls are still a fact about what happened. The join the transcript frame needs is on the
# turn — the same key ADR-074 chose for putting a picture in the answer it was taken for.
#
# `effect` carries the CHECK the Python literal has, exactly as `messages.role` and `messages.state`
# do — and with the same coupling: the other half of the list is `permissions/policy.py`'s `Effect`,
# and adding a sixth effect there without adding it here makes the write fail loudly rather than
# store a word the policy does not know.
_V10_TOOL_CALLS: tuple[str, ...] = (
    """
    CREATE TABLE tool_calls (
        id              INTEGER PRIMARY KEY,
        conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        turn_id         TEXT NOT NULL,
        tool            TEXT NOT NULL,
        -- The server the call resolved against, as `ToolSpec.server` named it. Empty means the
        -- runner could not resolve the name at all, which is a refusal this table still records.
        server          TEXT NOT NULL DEFAULT '',
        effect          TEXT NOT NULL
                        CHECK (effect IN ('read-only', 'reversible-write', 'destructive',
                                          'code-execution', 'unclassified')),
        -- The scrubbed rendering the approval card and the activity row already show
        -- (`mcp/registry.py`'s `summarise_arguments`), not the arguments. The arguments are what
        -- the model chose, and they can hold a password a person typed into a form.
        args_summary    TEXT NOT NULL DEFAULT '',
        ok              INTEGER NOT NULL CHECK (ok IN (0, 1)),
        duration_ms     INTEGER NOT NULL CHECK (duration_ms >= 0),
        -- Why a call that did not run did not run, in the backend's own words: the code when there
        -- is one (`invalid_arguments`, `refused_by_policy`) and the server's sentence when there is
        -- not.
        error           TEXT NOT NULL DEFAULT '',
        -- How the gate answered: `allow`, `deny`, `expired`, `session`, or empty when nothing was
        -- asked.
        approval        TEXT NOT NULL DEFAULT '',
        -- Order within the turn, stated as data and not left to the rowid — the v7 reasoning: a
        -- rebuild of this table would reassign rowids and quietly shuffle two calls.
        position        INTEGER NOT NULL,
        created_at      TEXT NOT NULL
    )
    """,
    # The read is the transcript frame's: this conversation's calls, newest first, bounded. It runs
    # on every connect, which is the whole point of the step.
    "CREATE INDEX tool_calls_by_conversation ON tool_calls(conversation_id, id)",
    # Append-only for the same reason `messages` is: this is evidence about what the assistant did
    # to this machine, and a correction has to be a new row. DELETE stays open — SECURITY.md §6's
    # real delete arrives here through the cascade.
    """
    CREATE TRIGGER tool_calls_no_update BEFORE UPDATE ON tool_calls
    BEGIN
        SELECT RAISE(ABORT, 'tool_calls is append-only; write a new row instead');
    END
    """,
)

# M11: which pipeline stage produced a proposal row (ADR-126). The column is the point — the
# question "may this row cite nothing?" has a different answer per stage, and it was being asked of
# `kind`, which is a label the model gives itself. The live run returned two preference-shaped
# statements as `kind: "project"`, and both citation checks passed on the strength of that word.
# A stage is not a label: it is which code appended the candidate, and only the pipeline knows it.
# No CHECK here, because SQLite will not add a constrained column and a vocabulary enforced in
# Python (`store/dream.py`'s `ProposalStage`) is honest about what it is; the default is
# 'extract' so a row written before this migration reads as what it actually was.
_V11_PROPOSAL_STAGE: tuple[str, ...] = (
    "ALTER TABLE dream_proposals ADD COLUMN stage TEXT NOT NULL DEFAULT 'extract'",
)

# M12: the files a browser call saved, on the row for the call that saved them (ADR-138).
#
# A column on `tool_calls` rather than a table of its own, because the question every reader of it
# asks is already this table's key: *which conversation* wrote this file. A separate table would
# carry `conversation_id` and `turn_id` again, and the cascade that makes a conversation delete a
# real delete would have to be written twice.
#
# JSON and not a newline-joined list, because a path is allowed to contain almost anything and this
# is read back by a program that is about to unlink it. Not re-derived from `args_summary` at
# delete time, either: that column is a scrubbed, truncated rendering written for an approval card,
# and guessing at a path in order to delete the file behind it is the wrong direction to be wrong
# in.
#
# Empty string, not NULL, for the same reason `error` and `approval` are: every other column here is
# NOT NULL with a default, and a row that saved nothing reads as `[]` rather than as unknown.
_V12_SCRATCH_FILES: tuple[str, ...] = (
    "ALTER TABLE tool_calls ADD COLUMN files TEXT NOT NULL DEFAULT '[]'",
)

# M13: what the document index remembers about the files under the roots a person added (ADR-161).
#
# Two tables, and the split is the one every other pair here makes: `doc_sources` is what the
# person pointed the indexer at — a directory, and the standing intent that it be indexed — while
# `doc_files` is what the runs found under it, file by file. The cascade is the point of the
# second: "stop indexing this directory" answers "which of my files are in the collection" in one
# statement, and a re-add starts from an honest empty, because the vectors behind a removed root
# may already have been dropped from Qdrant and a stale `indexed` row would then lie about files
# the database has never heard of.
#
# `sha256` is the incremental rule's key: a file whose digest matches its row was not opened by
# the last run and will not be opened by this one — except where the row's status says the last
# run *failed*, which is exactly why the status is stored next to the digest instead of the digest
# being trusted alone. `mtime` rides as a cheap hint for a future walk and nothing more; digest,
# not clock, is the promise, because copying a folder back with fresh timestamps must not re-embed
# a corpus whose bytes never changed.
#
# The status vocabulary is three words because a person can act on three states: `indexed` (the
# vectors are in the collection, and `chunks` says how many), `failed` (`error` carries the one
# sentence `extract.py` raised — the same words the panel will show), and `skipped` (the file is
# real and legible policy refused it — over the size ceiling mostly). Files whose extension the
# allow-list does not read never get a row at all: the *walk* refuses them, and 1 058 rows of "not
# a document" per folder would be the panel drowning in a fact it already knows.
_V13_DOCUMENTS: tuple[str, ...] = (
    """
    CREATE TABLE doc_sources (
        root TEXT PRIMARY KEY,
        added_at TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE doc_files (
        path TEXT PRIMARY KEY,
        root TEXT NOT NULL REFERENCES doc_sources(root) ON DELETE CASCADE,
        sha256 TEXT NOT NULL,
        size INTEGER NOT NULL,
        mtime INTEGER NOT NULL,
        status TEXT NOT NULL CHECK (status IN ('indexed', 'failed', 'skipped')),
        chunks INTEGER NOT NULL DEFAULT 0,
        error TEXT NOT NULL DEFAULT '',
        indexed_at TEXT NOT NULL DEFAULT ''
    )
    """,
    # The panel lists one root's files (ADR-162) and the walk counts a root's rows before it
    # plans a run; both reads name this index.
    "CREATE INDEX doc_files_by_root ON doc_files(root)",
)

# ADR-165's night clock needs a memory the two v13 tables cannot give it: the v13 row of a file
# whose bytes never changed says nothing about whether last night's scheduled walk *happened*, and
# catch-up without that answer is a scheduler that quietly does nothing on exactly the machines
# (off at 02:00) it was written for. One row per fire — not per root, and not per file: the file
# verdicts already live in `doc_files`, and a fire is the unit the clock asks about. Counts are
# sums over the roots that one fire walked, with `roots_walked` and `roots_refused` kept apart
# because a fire whose every walk refused still RAN — that is the fact the grace window and the
# "a started-and-failed night still counts" rule read, and it must survive as a row, not a hope.
# `note` carries the refusal sentences joined, so the panel can print what a quiet failed night
# decided; `stopped` counts walks that a Stop cut short (the user's own button, mid-night).
#
# Deliberately NO foreign key to `doc_sources`: removing a source cascades its *file verdicts*
# away (v13's law) but must not rewrite the history of what ran — a run log that deletes itself
# when its subject is removed is a receipt that vanishes with the purchase.
_V14_DOC_RUNS: tuple[str, ...] = (
    """
    CREATE TABLE doc_runs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        started_at TEXT NOT NULL,
        finished_at TEXT NOT NULL DEFAULT '',
        roots_walked INTEGER NOT NULL DEFAULT 0,
        roots_refused INTEGER NOT NULL DEFAULT 0,
        seen INTEGER NOT NULL DEFAULT 0,
        unchanged INTEGER NOT NULL DEFAULT 0,
        indexed INTEGER NOT NULL DEFAULT 0,
        chunks INTEGER NOT NULL DEFAULT 0,
        skipped INTEGER NOT NULL DEFAULT 0,
        retired INTEGER NOT NULL DEFAULT 0,
        failures INTEGER NOT NULL DEFAULT 0,
        stopped INTEGER NOT NULL DEFAULT 0,
        fatal TEXT NOT NULL DEFAULT '',
        note TEXT NOT NULL DEFAULT ''
    )
    """,
    # Catch-up reads "when did the clock last fire", and the panel reads "last nightly run" —
    # both are one index scan by started_at.
    "CREATE INDEX doc_runs_by_started ON doc_runs(started_at)",
)

# v15: the grant journal (ADR-194, the person: "a new panel called security where we can trace
# all approved grants by the user then all commande that vhave been executed using this grant.
# it must be time stamped"). Session grants were memory-only — ``permissions/approvals.py``'s
# law, "nothing here outlives this object" — so *which permission was given when, and when did
# it end* survived in no file, and the ``approval='session'`` rows v10 added could be counted
# but never traced back to the act that granted them. This table is the missing act: one row
# per grant event — a grant recorded, a grant revoked — at ``now_iso``'s shape.
#
# Two things it deliberately is not. It is not a second command journal: the commands that RAN
# on a grant are already v10's ``tool_calls`` rows with ``approval = 'session'``, and a second
# copy would be two authorities over one list. And it is not the settings write the ledger's
# docstring forbids ("Nothing here is written to settings.json or to config.toml") — the grant
# itself stays in memory and dies with the process; this is the witness that it happened, which
# is a different thing from the permission being live.
#
# Append-only for the same reason as its sibling: this is evidence about what the person agreed
# to. The sweep (``[permissions].journal_purge_days``, opt-in, default off) is the one DELETE
# path and is argued in ``store/security.py``, not hidden here.
_V15_GRANT_JOURNAL: tuple[str, ...] = (
    """
    CREATE TABLE grant_events (
        id         INTEGER PRIMARY KEY AUTOINCREMENT,
        -- The two acts a grant can undergo. ``clear_grants`` on shutdown is deliberately absent:
        -- a process ending is not a decision, and the journal records decisions.
        event      TEXT NOT NULL CHECK (event IN ('granted', 'revoked')),
        -- The qualified name the registry advertised — the exact key ``approvals.py`` stores its
        -- grant under, so a journal row and a live grant name each other without a pattern.
        tool       TEXT NOT NULL,
        -- The five-value CHECK and its coupling law are v10's, restated for the sibling table:
        -- the other half of the list is ``permissions/policy.py``'s ``Effect``.
        effect     TEXT NOT NULL
                   CHECK (effect IN ('read-only', 'reversible-write', 'destructive',
                                     'code-execution', 'unclassified')),
        created_at TEXT NOT NULL
    )
    """,
    """
    CREATE TRIGGER grant_events_no_update BEFORE UPDATE ON grant_events
    BEGIN
        SELECT RAISE(ABORT, 'grant_events is append-only; write a new row instead');
    END
    """,
    # The window read is the security panel's: journal events since one horizon, newest first.
    "CREATE INDEX grant_events_by_created ON grant_events(created_at)",
)

# M16: the repeat guard's own journal (ADR-200) — the call the loop refused *before it ran*,
# asked for by the person who wanted the security tab to say which command repeated too many
# times. Written by the conversation store (``record_turn`` files it beside the turn's calls,
# because the conversation column can only be truthful where the conversation lives), read by
# ``store/security.py`` as the panel's fourth list. There are no ``server``/``effect``/``ok``
# columns: the refused call never resolved, so there is no server to name, no effect gate that
# answered, and no result — and the runtime's record carries only tool, scrubbed summary and
# count anyway (its SQLite-ignorance law). The cascade mirrors every table that points at
# ``conversations``: SECURITY.md §6's real delete takes the stop with the conversation it was
# stopped inside.
_V16_REPEAT_STOPS: tuple[str, ...] = (
    """
    CREATE TABLE repeat_stops (
        id              INTEGER PRIMARY KEY AUTOINCREMENT,
        conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
        turn_id         TEXT NOT NULL,
        -- The qualified name the model asked for, and the scrubbed rendering of its arguments —
        -- v10's write-time summary law restated for this table: the repeated call may be a form
        -- fill, and the security tab must not print what the approval card hid.
        tool            TEXT NOT NULL,
        args_summary    TEXT NOT NULL,
        -- The count the guard spoke at: the Nth identical request, refused before it ran.
        -- v16's shape carries AUTOINCREMENT where v10's does not — this is a new table with a
        -- journal's need (a reused id would let a deleted row's number reappear as a new fact),
        -- stated rather than inherited.
        repeats         INTEGER NOT NULL,
        created_at      TEXT NOT NULL
    )
    """,
    """
    CREATE TRIGGER repeat_stops_no_update BEFORE UPDATE ON repeat_stops
    BEGIN
        SELECT RAISE(ABORT, 'repeat_stops is append-only; write a new row instead');
    END
    """,
    "CREATE INDEX repeat_stops_by_created ON repeat_stops(created_at)",
)

# (ADR-202) The conversation queue: prompts the person pressed from the composer, and what
# became of them. This is deliberately NOT the ``jobs``/``job_runs`` pair — that pair answers
# "did the 09:00 occurrence run", and its rows are opened by a clock. These rows answer "what
# did I send to the background, and where is its conversation": opened by a person, kept until
# the person removes them, and linked by ``conversation_id`` to the conversation the worker's
# record was filed into (``ConversationStore.file_turn``), which is what makes "click a job,
# load it like history" the ordinary ``history.load`` path and not a second transcript.
#
# No append-only trigger: unlike the journals, a queue row's status changing IS its record —
# the same shape as ``job_runs``, which closes its own row. No ``ON DELETE CASCADE`` either, and
# the direction is the reason: the queue row is not inside the conversation, it is the record
# that spawned it. Deleting the conversation from the History panel leaves the queue row's own
# sentence standing with its load path gone (``SET NULL`` — the panel then says the conversation
# is gone); deleting the queue row is the real delete, and the engine runs it through
# ``delete_conversation`` so the exchange goes too (SECURITY.md §6).
_V17_QUEUE_JOBS: tuple[str, ...] = (
    """
    CREATE TABLE queue_jobs (
        id              TEXT PRIMARY KEY,
        -- The prompt exactly as pressed. A queued job whose text the person cannot re-read is a
        -- job they cannot judge from the panel.
        prompt          TEXT NOT NULL,
        status          TEXT NOT NULL CHECK (status IN
                        ('queued', 'running', 'paused', 'done', 'failed', 'cancelled')),
        -- NULL until the worker starts; the conversation its turn was filed into. SET NULL, not
        -- CASCADE, for the ownership direction stated above.
        conversation_id TEXT REFERENCES conversations(id) ON DELETE SET NULL,
        turn_id         TEXT NOT NULL DEFAULT '',
        -- The press order, stated as data and not left to the rowid or to a random id — the v10
        -- law, and this row learned it the hard way in its own corpus: Windows quantises the wall
        -- clock to ~15.6 ms, so two prompts pressed in a breath share a ``created_at``, and an
        -- ``id`` tie-break is a dice roll over hex. The panel's newest-first and the pump's
        -- oldest-first both walk this column.
        seq             INTEGER NOT NULL,
        created_at      TEXT NOT NULL,
        started_at      TEXT NOT NULL DEFAULT '',
        finished_at     TEXT NOT NULL DEFAULT '',
        -- The answer's tail, bounded by ``[jobs].max_output_chars`` like a run row, with the
        -- truncation stated in the row. The full exchange lives in the conversation.
        output          TEXT NOT NULL DEFAULT '',
        error           TEXT NOT NULL DEFAULT '',
        truncated       INTEGER NOT NULL DEFAULT 0
    )
    """,
    "CREATE INDEX queue_jobs_by_created ON queue_jobs(created_at)",
    "CREATE INDEX queue_jobs_by_status ON queue_jobs(status)",
)

MIGRATIONS: tuple[Migration, ...] = (
    Migration(1, "conversations", _V1_CONVERSATIONS),
    Migration(2, "memory", _V2_MEMORY),
    Migration(3, "dream", _V3_DREAM),
    Migration(4, "dream note", _V4_DREAM_NOTE),
    Migration(5, "jobs", _V5_JOBS),
    Migration(6, "job interval", _V6_JOB_INTERVAL, foreign_keys_off=True),
    Migration(7, "attachments", _V7_ATTACHMENTS),
    Migration(8, "attachment lookups", _V8_ATTACHMENT_LOOKUPS),
    Migration(9, "normalised subject lookup", _V9_CONFLICT_LOOKUP),
    Migration(10, "tool call log", _V10_TOOL_CALLS),
    Migration(11, "proposal stage", _V11_PROPOSAL_STAGE),
    Migration(12, "saved-file paths", _V12_SCRATCH_FILES),
    Migration(13, "documents index", _V13_DOCUMENTS),
    Migration(14, "document run log", _V14_DOC_RUNS),
    Migration(15, "grant journal", _V15_GRANT_JOURNAL),
    Migration(16, "repeat stops", _V16_REPEAT_STOPS),
    Migration(17, "conversation queue", _V17_QUEUE_JOBS),
)

LATEST_VERSION = MIGRATIONS[-1].version if MIGRATIONS else 0
