"""When a job repeats — a unit, a count, and one anchor time, instead of a cron expression.

The brief asks for a start time and a frequency of day/week/month/year, and for a count of
minutes or hours next to the two sub-day units. That is a *schedule* rule, not a cron rule,
and the difference matters on a desktop machine: cron fires at an instant and silently skips
the ones nobody was awake for, while a rule like this one can be asked "which occurrences
passed?" and answer honestly — which is what makes the catch-up in ``scheduler.py`` possible
at all.

Four rules this module owns, stated here because they are the ones a reader cannot derive
from the code:

* **Local, naive, wall-clock.** Every time in here is a naive ``datetime``, and the arithmetic is
  calendar arithmetic on the wall clock. ``09:00 + 1 day`` is tomorrow's 09:00, not 24 hours
  later: on the two days a year when the day is 23 or 25 hours long, "every morning at 09:00"
  still means 09:00 on the clock the person set the job against. Which wall that is stopped being
  a given on 2026-11-01 (ADR-136): ``maximus/clock.py``'s ``AppClock`` can be told a zone, and it
  hands the schedulers a naive clock read in *that* zone. Nothing in this module notices, which is
  the point of keeping the values naive — and the one place a zone has to enter is the conversion
  from a wall occurrence to an instant, which is ``AppClock.to_utc``, not anything here.
* **The two kinds of unit, and what the second costs at a DST change.** ``day``/``week``/
  ``month``/``year`` step on the calendar; ``minute``/``hour`` step by elapsed time from the
  anchor, which is what "every 90 minutes" has to mean. The count is measured **from the
  anchor**, not from the top of the hour: a job anchored at 09:07 with ``every = 15`` runs at
  :07, :22, :37 and :52, because those are the occurrences the person started.
  Both kinds are still computed on the naive clock, and on the two days a year that is not
  neutral. Measured here, on a UTC+2 machine that jumped 02:00 → 03:00 on 2026-03-29 and
  03:00 → 02:00 on 2026-10-25, for an hourly job anchored at 01:30: on the spring day the
  schedule has an occurrence at 02:30 — a wall-clock time this machine never showed — and it
  resolves to the *same instant* as the 03:30 one, so the clock runs the first as soon as it
  can and the second on the next pass: two runs inside half an hour where the schedule meant
  one. On the autumn day 02:30 happens twice in real time and a naive clock can name it once,
  so one of the two is never owed. Both halves are asserted in ``tests/test_jobs_recurrence.py``,
  and both leave a run row naming the occurrence they cover — which is the difference between
  a clock that is wrong and a clock that is wrong *and legible*. A daily job never meets this;
  an hourly one meets it twice a year.
* **Month-end clamp.** A monthly job anchored on the 31st runs on the 28th of February and
  the 30th of April, and returns to the 31st in March. The alternative — skipping months
  that do not have the anchor day — is a job that quietly does nothing three times a year,
  which is the failure mode this whole feature exists to avoid. The clamp is applied from the
  anchor, so ``every = 3`` months keeps the anchor's day-of-month too.
* **Strictly-after / at-or-before.** ``next_occurrence`` never returns the anchor's own
  instant when the caller asks "after now", and ``previous_occurrence`` does. The scheduler
  needs both halves to tell "the occurrence due right now" apart from "the next one".
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Literal

Frequency = Literal["minute", "hour", "day", "week", "month", "year"]

FREQUENCIES: tuple[Frequency, ...] = ("minute", "hour", "day", "week", "month", "year")

#: The clock format the wire and the schema both use. No offset: see the module docstring.
CLOCK_FORMAT = "%Y-%m-%dT%H:%M"

_MINUTE = timedelta(minutes=1)
_HOUR = timedelta(hours=1)
_DAY = timedelta(days=1)
_WEEK = timedelta(days=7)

#: The units that step by a fixed duration. ``month`` and ``year`` are absent because a month
#: is not a fixed number of days, and adding 30 of them to an anchor is a different schedule
#: from the one the person typed.
_FIXED_UNITS: dict[str, timedelta] = {
    "minute": _MINUTE,
    "hour": _HOUR,
    "day": _DAY,
    "week": _WEEK,
}

#: The units that step by calendar months, and how many months one occurrence is worth.
_MONTHLY_UNITS: dict[str, int] = {"month": 1, "year": 12}


def parse_clock(value: str) -> datetime | None:
    """Read a stored or supplied start time. ``None`` means it is not one of ours.

    Tolerant of the seconds a browser's ``datetime-local`` step can produce and of a space
    where a ``T`` should be, strict about everything else. A row that cannot be parsed is
    reported by the scheduler as a problem on the panel rather than treated as a job that
    never repeats — the difference between "this job is broken, here is why" and "this job
    has no runs scheduled", which is a sentence the UI cannot otherwise tell.
    """
    raw = value.strip().replace("T", " ")
    for fmt in (CLOCK_FORMAT.replace("T", " "), "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


def format_clock(value: datetime) -> str:
    """The stored spelling of one occurrence, as the panel shows it."""
    return value.strftime(CLOCK_FORMAT)


def describe_interval(frequency: str, every: int = 1) -> str:
    """One schedule, said out loud: ``every 15 minutes``, ``every 1 hour``.

    The log line and the panel both need this and must not disagree about it, so the rule lives
    here; ``JobsPanel.tsx`` mirrors it in TypeScript and says so. Every unit pluralises
    regularly, which is why the count — not the unit — decides the ``s``.
    """
    return f"every {every} {frequency}" + ("" if every == 1 else "s")


def add_months(anchor: datetime, months: int) -> datetime:
    """``anchor`` moved by whole calendar months, clamped to the end of a shorter month.

    The clamp is applied to the *anchor's* day-of-month rather than to the previous
    occurrence's, which is what keeps a job anchored on the 31st coming back to the 31st in
    March instead of drifting to the 28th for good. That drift is the bug this shape avoids:
    a chain of "previous + 1 month" steps loses the anchor the person typed.
    """
    total = anchor.year * 12 + (anchor.month - 1) + months
    year, month = divmod(total, 12)
    month += 1
    return anchor.replace(year=year, month=month, day=min(anchor.day, _days_in_month(year, month)))


def _days_in_month(year: int, month: int) -> int:
    if month == 12:
        return 31
    return (datetime(year, month + 1, 1) - datetime(year, month, 1)).days


def next_occurrence(
    start: datetime, frequency: str, after: datetime, every: int = 1
) -> datetime | None:
    """The first occurrence strictly after ``after``.

    ``None`` means this is not a schedule this build can step: an unknown unit, a count below
    one, or an anchor so far from ``after`` that the answer is not a date Python can name. The
    caller says "no occurrence ahead" rather than inventing one, which is the difference
    between a panel that is honest and a panel that is confidently wrong.

    ``every`` is how many of ``frequency`` sit between two occurrences — 15 with ``minute`` is
    a quarter hour, 2 with ``week`` is a fortnight, and 1 is what every job written before the
    field meant.
    """
    if frequency not in FREQUENCIES or every < 1:
        return None
    if start > after:
        return start

    unit = _FIXED_UNITS.get(frequency)
    if unit is not None:
        period = unit * every
        step = int((after - start) // period) + 1
        try:
            candidate = start + step * period
            # The division is an estimate of how many periods have passed and can be one short
            # of the truth, so the walk finishes the job. Each step moves a whole period
            # forward, so it ends; the date range is what can fail, and it fails as `None`.
            while candidate <= after:
                step += 1
                candidate = start + step * period
        except OverflowError:
            return None
        return candidate

    months = _MONTHLY_UNITS[frequency] * every
    # The month difference is an estimate of how many steps have passed, and it can be one
    # step short of the truth when the clamp pulled an occurrence earlier in the month — so
    # the loop walks forward until it is past `after`. It terminates in one or two steps for
    # any real date; the bound is there so a hand-written row cannot hang the clock.
    #
    # The division by `months` is not an optimisation. A yearly job's steps are whole years, and
    # starting from a raw month count offers a candidate in the middle of a year — 2026-11-10 for
    # a job anchored on 10 May — which is not an occurrence of this schedule at all. Measured,
    # and asserted in tests/test_jobs_recurrence.py. With a count it is the same trap one level
    # up: `every = 2` years must not offer 2027-05-10 for a job anchored on 10 May 2026.
    step = ((after.year - start.year) * 12 + (after.month - start.month)) // months
    try:
        candidate = add_months(start, step * months)
        for _ in range(26):
            if candidate > after:
                return candidate
            step += 1
            candidate = add_months(start, step * months)
    except (ValueError, OverflowError):
        return None
    return None  # pragma: no cover - unreachable for a date the parser accepted


def previous_occurrence(
    start: datetime, frequency: str, before: datetime, every: int = 1
) -> datetime | None:
    """The most recent occurrence at or before ``before``; ``None`` if there is none.

    The half the catch-up rule is measured with: "the 09:00 occurrence of 2026-10-16" is
    ``previous_occurrence`` evaluated at the moment the machine woke up, and whether a run
    row exists after it is the whole of "did it happen". For a minute or hour job the same
    question is asked of the quarter-hour that passed, which is why the count belongs here and
    not only in the forward direction: get it wrong on this side and the clock believes an
    occurrence is owed that the schedule never had.
    """
    if frequency not in FREQUENCIES or every < 1 or start > before:
        return None

    unit = _FIXED_UNITS.get(frequency)
    if unit is not None:
        period = unit * every
        step = int((before - start) // period)
        try:
            candidate = start + step * period
            while candidate > before:
                step -= 1
                candidate = start + step * period
        except OverflowError:
            return None
        return candidate

    months = _MONTHLY_UNITS[frequency] * every
    # The same rounding as :func:`next_occurrence`, and it matters here for a sharper reason: this
    # is the half the catch-up rule is measured with, and a phantom "most recent occurrence" makes
    # the clock believe an occurrence is owed that the schedule never had — a yearly job run twice
    # in one year.
    step = ((before.year - start.year) * 12 + (before.month - start.month)) // months
    try:
        candidate = add_months(start, step * months)
        for _ in range(26):
            if candidate <= before:
                return candidate
            step -= 1
            if step < 0:
                return None
            candidate = add_months(start, step * months)
    except (ValueError, OverflowError):
        # A count so large that the answer is not a date Python can name. `None` here means
        # "nothing is owed", which is the safe direction: the alternative is a clock that
        # invents an occurrence and spends the inference slot on it.
        return None
    return None  # pragma: no cover - unreachable for a date the parser accepted
