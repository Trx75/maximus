"""The security journal (ADR-194): who was granted what, and what ran on it.

The person's ask, measured against what the store already held: the commands that ran on a
session grant were ALREADY rows here — v10's ``tool_calls`` carries the ``approval`` column, and
``approval = 'session'`` is exactly "executed using this grant", timestamped. What no file held
was the granting act itself: ``permissions/approvals.py`` keeps grants in memory by law ("nothing
here outlives this object"), so *which permission was given when, and when did it end* vanished
with the process. This store covers the act (``grant_events``, migration v15) and reads the two
halves as one newest-first timeline. ADR-200 added the panel's fourth list, ``repeat_stops``
(migration v16): the call the repeat guard refused before it ran. This store only READS that
table — the conversation store writes it, because the conversation column can only be truthful
where the conversation lives — and reads it under the same window and pager law as the others.

Three laws, each argued somewhere rather than assumed:

* **Append-only.** The v15 trigger blocks UPDATE, exactly as ``tool_calls``' does. This is
  evidence about what the person agreed to; a correction is a new row (a ``revoked`` event is
  that: the journal records the acts, not a mutable state).
* **One window, one predicate.** The 30-day sliding window is the person's fork (a): a *read*
  bound, applied to the list and its ``total`` together — ADR-192's pager law restated, because
  a pager whose total counts rows the list hides lies about its own page count.
* **The sweep is the store's first scheduled delete, and it is small on purpose.** The opt-in
  (fork b, ``[permissions].journal_purge_days``, default off) deletes the rows of both journal
  tables this store owns — ``grant_events`` and (since ADR-200) ``repeat_stops`` — and nothing
  else. Never ``tool_calls``: those rows are the transcript's activity witness — old
  conversations still show what they did — and they leave only through SECURITY.md §6's real
  delete, as they always have; ``repeat_stops`` rows are a guard's decisions, not the
  transcript's, so they join the purge, and they also leave with their own conversation through
  v16's cascade. And the sweep refuses to run on a clock no stored row can vouch for: a horizon
  past the newest journal row — read across BOTH journal tables, the sentence "no stored row
  vouches for this clock" cannot be made from one of them alone — is a machine whose clock
  jumped ahead, and a scheduled delete that trusts it would wipe the very trail the panel
  exists to show.
"""

from __future__ import annotations

import logging
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, cast

from ..events import now_iso
from ..permissions.policy import Effect

log = logging.getLogger("maximus.store")

#: What a journal row records. Mirrors the v15 CHECK: the two acts a grant can undergo.
JOURNAL_EVENTS = ("granted", "revoked")


def _shift(stamp: str, days: int) -> str:
    """``stamp`` (``now_iso``'s shape) moved by whole days, in the same shape."""
    moment = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    return (moment + timedelta(days=days)).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )


@dataclass(frozen=True)
class GrantEventRow:
    """One act on one grant, as the panel lists it."""

    id: int
    #: The v15 CHECK's two words, and the only two a grant can undergo — the read casts the
    #: way ``store/conversations.py:575`` does for the same column constraint.
    event: Literal["granted", "revoked"]
    tool: str
    #: The v15 CHECK keeps this inside ``permissions/policy.py``'s five words — the same
    #: coupling v10's ``tool_calls.effect`` has, and the reason the read casts the way
    #: ``store/conversations.py:575`` does.
    effect: Effect
    created_at: str


@dataclass(frozen=True)
class GatedCallRow:
    """One settled call that a person was asked about — allowed, denied, expired, or run on a
    grant — as the panel lists it. A call nobody was asked about is not security history."""

    id: int
    conversation_id: str
    turn_id: str
    tool: str
    server: str
    effect: Effect
    args_summary: str
    ok: bool
    approval: str
    error: str
    created_at: str


@dataclass(frozen=True)
class RepeatStopRow:
    """One call the repeat guard refused before it ran, as the panel lists it (ADR-200).

    No ``effect`` and no ``ok``: the refused call never resolved against a server, so there is
    no gate answer and no result to show — what the row testifies to is the refusal itself, the
    name asked for, the scrubbed arguments, and the count it was refused at.
    """

    id: int
    conversation_id: str
    turn_id: str
    tool: str
    args_summary: str
    repeats: int
    created_at: str


@dataclass(frozen=True)
class JournalPage:
    """One page of journal events, plus the total behind it."""

    rows: tuple[GrantEventRow, ...]
    total: int
    limit: int


@dataclass(frozen=True)
class CallsPage:
    """One page of gated calls, plus the total behind it."""

    rows: tuple[GatedCallRow, ...]
    total: int
    limit: int


@dataclass(frozen=True)
class RepeatsPage:
    """One page of repeat-guard refusals, plus the total behind it (ADR-200)."""

    rows: tuple[RepeatStopRow, ...]
    total: int
    limit: int


class SecurityStore:
    """Reads and writes the grant journal, and reads the calls the gate was asked about —
    and since ADR-200, reads the calls the repeat guard refused (it is only a READER of
    ``repeat_stops``; the conversation store writes those, where the conversation id lives)."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn

    # ------------------------------------------------------------------ the journal

    def append_event(self, event: str, tool: str, effect: str, *, now: str = "") -> None:
        """Record one act on one grant, at ``now_iso``'s shape.

        Called from the approval ledger's sink at the exact mutation points — never from the
        wire, and never with a name the wire supplied: the ledger passes the same qualified name
        it keys its own grants under. A store error here is the caller's to survive, not this
        method's to swallow.
        """
        if event not in JOURNAL_EVENTS:  # pragma: no cover - the only callers pass literals
            msg = f"unknown grant event {event!r}, expected one of {JOURNAL_EVENTS}"
            raise ValueError(msg)
        with self._conn:
            self._conn.execute(
                "INSERT INTO grant_events (event, tool, effect, created_at) VALUES (?, ?, ?, ?)",
                (event, tool, effect, now or now_iso()),
            )

    def journal_page(self, *, limit: int, offset: int, since: str) -> JournalPage:
        """Journal events since ``since`` (empty = no window), newest first.

        ``total`` carries the same window predicate as the list — the ADR-192 law, and the
        reason both statements below share one ``where`` rather than each spelling its own.
        """
        where, params = ("WHERE created_at >= ?", (since,)) if since else ("", ())
        total = int(
            self._conn.execute(
                f"SELECT COUNT(*) FROM grant_events {where}", params
            ).fetchone()[0]
        )
        rows = self._conn.execute(
            f"SELECT id, event, tool, effect, created_at FROM grant_events {where}"
            " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
        return JournalPage(
            rows=tuple(
                GrantEventRow(
                    id=int(row["id"]),
                    event=cast(Literal["granted", "revoked"], str(row["event"])),
                    tool=str(row["tool"]),
                    effect=cast(Effect, str(row["effect"])),
                    created_at=str(row["created_at"]),
                )
                for row in rows
            ),
            total=total,
            limit=limit,
        )

    # ------------------------------------------------------------------ the calls read

    def calls_page(self, *, limit: int, offset: int, since: str) -> CallsPage:
        """Gated calls since ``since``, newest first — the timeline beside the journal.

        The predicate is ``approval != ''``: v10 wrote a row for every *settled* call and put
        how the gate answered in this column, so "a card was drawn for it" is exactly what the
        person is asking to trace — allowed, allowed-for-session, denied, and expired all
        count, because a call someone refused is security history too. The ungated calls
        (``approval = ''``) are the transcript's business, not this panel's.
        """
        clauses = ["approval != ''"]
        params: list[object] = []
        if since:
            clauses.append("created_at >= ?")
            params.append(since)
        where = " WHERE " + " AND ".join(clauses)
        total = int(
            self._conn.execute(
                f"SELECT COUNT(*) FROM tool_calls {where}", tuple(params)
            ).fetchone()[0]
        )
        rows = self._conn.execute(
            "SELECT id, conversation_id, turn_id, tool, server, effect, args_summary, ok,"
            " approval, error, created_at"
            f" FROM tool_calls {where}"
            " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
        return CallsPage(
            rows=tuple(
                GatedCallRow(
                    id=int(row["id"]),
                    conversation_id=str(row["conversation_id"]),
                    turn_id=str(row["turn_id"]),
                    tool=str(row["tool"]),
                    server=str(row["server"]),
                    effect=cast(Effect, str(row["effect"])),
                    args_summary=str(row["args_summary"]),
                    ok=bool(row["ok"]),
                    approval=str(row["approval"]),
                    error=str(row["error"]),
                    created_at=str(row["created_at"]),
                )
                for row in rows
            ),
            total=total,
            limit=limit,
        )

    # ------------------------------------------------------- the repeat guard's refusals (ADR-200)

    def repeats_page(self, *, limit: int, offset: int, since: str) -> RepeatsPage:
        """Refusals the repeat guard made since ``since``, newest first — the fourth list.

        No extra predicate: unlike ``tool_calls``, this table exists ONLY to be this panel's
        list (the guard wrote every row in it), so the single window predicate is the whole
        read — and ``total`` carries it exactly like the pager law above, because the frame
        answers one question with one horizon over all four lists.
        """
        where, params = ("WHERE created_at >= ?", (since,)) if since else ("", ())
        total = int(
            self._conn.execute(
                f"SELECT COUNT(*) FROM repeat_stops {where}", params
            ).fetchone()[0]
        )
        rows = self._conn.execute(
            "SELECT id, conversation_id, turn_id, tool, args_summary, repeats, created_at"
            f" FROM repeat_stops {where}"
            " ORDER BY created_at DESC, id DESC LIMIT ? OFFSET ?",
            (*params, limit, offset),
        ).fetchall()
        return RepeatsPage(
            rows=tuple(
                RepeatStopRow(
                    id=int(row["id"]),
                    conversation_id=str(row["conversation_id"]),
                    turn_id=str(row["turn_id"]),
                    tool=str(row["tool"]),
                    args_summary=str(row["args_summary"]),
                    repeats=int(row["repeats"]),
                    created_at=str(row["created_at"]),
                )
                for row in rows
            ),
            total=total,
            limit=limit,
        )

    # ------------------------------------------------------------------ the opt-in sweep

    def window_start(self, window_days: int, *, now: str = "") -> str:
        """The horizon the panel reads from: ``now`` minus the window, same stamp shape.

        The window is a read bound, not a delete — fork (a) of the person's decision. A clock
        that jumps around moves what the panel *shows*; it destroys nothing, which is exactly
        why the read half needed no guard and the delete half below got one.
        """
        return _shift(now or now_iso(), -window_days)

    def sweep(self, *, purge_days: int, now: str = "") -> tuple[int, str]:
        """Delete journal rows older than ``purge_days`` — if the opt-in is on and the clock
        can be vouched for. Returns ``(deleted, horizon)``; an empty horizon says the sweep
        skipped, and the caller logs that sentence.

        Three skips before a single row goes, each named: the setting off (the default —
        nothing on this machine is deleted by a clock unless the person opts in), nothing
        journaled yet, and the clock guard. The guard refuses when the horizon sits *past the
        newest row*: on an honest clock that state means the journal is entirely ancient, and
        its rows are small; on a jumped-ahead clock it is the whole journal about to go. A
        scheduled delete cannot tell those apart from one reading, and the house rule is that
        the delete that might be wrong does not happen — the next grant event moves the newest
        row and makes the clock vouchable again.

        This is the store's first scheduled delete (measured: no age-based DELETE existed
        anywhere before ADR-194). Since ADR-200 it reaches BOTH journal tables it owns —
        ``grant_events`` and ``repeat_stops`` — and nothing else. ``tool_calls`` is argued in
        the module docstring and left alone here on purpose. And the clock guard reads the
        newest row across BOTH tables, because the guard's sentence is "no stored row can
        vouch for this clock" — a young repeat stop beside an ancient grant event still vouches
        for nothing, and a guard that looked only at grants would delete it.
        """
        if purge_days <= 0:
            return 0, ""
        base = now or now_iso()
        horizon = _shift(base, -purge_days)
        newest = self._conn.execute(
            "SELECT MAX(created_at) FROM ("
            " SELECT created_at FROM grant_events"
            " UNION ALL SELECT created_at FROM repeat_stops)"
        ).fetchone()[0]
        if newest is None:
            return 0, ""
        if horizon > str(newest):
            log.warning(
                "grant journal sweep skipped: the clock reads %s, whose horizon %s sits past"
                " the newest journal row %s — refusing to purge on a clock this store cannot"
                " vouch for",
                base,
                horizon,
                newest,
            )
            return 0, ""
        with self._conn:
            grants = self._conn.execute(
                "DELETE FROM grant_events WHERE created_at < ?", (horizon,)
            )
            stops = self._conn.execute(
                "DELETE FROM repeat_stops WHERE created_at < ?", (horizon,)
            )
            deleted = grants.rowcount + stops.rowcount
        if deleted:
            log.info(
                "grant journal sweep removed %d row(s) older than %s (opt-in, %d-day purge)",
                deleted,
                horizon,
                purge_days,
            )
        return deleted, horizon
