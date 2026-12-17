"""The calendar rule behind a job: six words, a count, and one anchor time (ADR-045, ADR-046).

Nothing here touches a database or a model, because the ways a schedule goes wrong are
arithmetic, and arithmetic is what a test can pin to a date:

* **A daily job that means "09:00" must not mean "24 hours later".** On the two days a year when
  the day is 23 or 25 hours long, the wall-clock reading is the one the person set the job against.
* **A monthly job anchored on the 31st must not silently do nothing three times a year.** It runs
  on the 28th of February and comes back to the 31st in March — and the clamp must not move the
  anchor, or the job drifts to the 28th for good.
* **A count belongs to the anchor, not to the top of the hour.** "Every 15 minutes" from a job
  started at 09:07 means :07, :22, :37 and :52, and "every 3 months" from 31 January keeps
  clamping from 31 January. A count measured from anything else is a schedule the person did not
  write.

The clock is naive and local on purpose, and the cost of that choice is stated in the module and
asserted here rather than discovered by a user in March.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import get_args

import pytest

from maximus.clock import AppClock
from maximus.events import JobFrequency
from maximus.jobs.recurrence import (
    FREQUENCIES,
    add_months,
    describe_interval,
    format_clock,
    next_occurrence,
    parse_clock,
    previous_occurrence,
)

#: The wall-to-instant conversion, from the clock an install that never opened the time zone box
#: runs on. It used to live in ``recurrence`` as ``to_utc``; ADR-136 moved that job to
#: ``AppClock``, which is the only thing allowed to say what a naive wall time means, and these two
#: DST tests are the record of what the machine's own zone does to it.
to_utc = AppClock().to_utc

#: Whether this machine's clock jumps 02:00 → 03:00 on 2026-03-29, which is what the two DST tests
#: at the end of this file describe. The *naive* arithmetic they assert is machine-independent —
#: ``recurrence`` never asks the operating system what time it is — but the instants do, and a test
#: that asserted those on a machine whose spring jump falls in a different month would fail for a
#: reason that has nothing to do with this code. ``skipif`` says so in the run log instead of
#: passing quietly, which is the difference between "not applicable here" and "not checked".
_SPRING_JUMP = datetime(2026, 3, 29, 2, 30).astimezone(UTC) == datetime(
    2026, 3, 29, 3, 30
).astimezone(UTC)

#: The same question for the autumn jump, 03:00 → 02:00 on 2026-10-25: the hour repeats, so the
#: wall clock 02:30 happens twice and 03:30 is an hour later in real time than the first 02:30 was.
#: Measured here as +02:00 and +01:00. ``astimezone()`` first, because ``utcoffset()`` on a *naive*
#: datetime is ``None`` — the first version of this predicate compared ``None != None``, found
#: nothing, and skipped a test that this machine can answer.
_AUTUMN_JUMP = datetime(2026, 10, 25, 2, 30).astimezone().utcoffset() != datetime(
    2026, 10, 25, 3, 30
).astimezone().utcoffset()

needs_spring_jump = pytest.mark.skipif(
    not _SPRING_JUMP, reason="this machine does not jump 02:00 → 03:00 on 2026-03-29"
)
needs_autumn_jump = pytest.mark.skipif(
    not _AUTUMN_JUMP, reason="this machine does not repeat the hour on 2026-10-25"
)

# --------------------------------------------------------------------- the clock format


def test_a_start_time_is_local_wall_clock_with_no_offset() -> None:
    parsed = parse_clock("2026-10-14T09:00")
    assert parsed == datetime(2026, 10, 14, 9, 0)
    assert parsed is not None and parsed.tzinfo is None


def test_the_reader_tolerates_the_shapes_a_date_control_produces() -> None:
    # A space where the `T` should be, and the seconds a `datetime-local` step can emit: both are
    # the same instant, and refusing them would be refusing the browser's own output.
    assert parse_clock("2026-10-14 09:00") == datetime(2026, 10, 14, 9, 0)
    assert parse_clock("2026-10-14T09:00:30") == datetime(2026, 10, 14, 9, 0, 30)
    assert parse_clock("  2026-10-14T09:00  ") == datetime(2026, 10, 14, 9, 0)


def test_a_date_that_does_not_exist_is_not_a_start_time() -> None:
    # `2026-02-30` matches the shape of the pattern in `events.py`, which is why that validator
    # parses rather than pattern-matches. A row like this is reported on the panel as a broken job,
    # not treated as one with no runs scheduled.
    assert parse_clock("2026-02-30T09:00") is None
    assert parse_clock("2026-10-14") is None
    assert parse_clock("09:00") is None
    assert parse_clock("") is None


def test_the_stored_spelling_is_the_one_the_wire_carries() -> None:
    assert format_clock(datetime(2026, 10, 14, 9, 0)) == "2026-10-14T09:00"
    # The round trip is what lets the panel show a job's own start time back to it unchanged,
    # including one the reader had to forgive a space or some seconds for.
    parsed = parse_clock("2026-10-14 09:00:30")
    assert parsed is not None and format_clock(parsed) == "2026-10-14T09:00"


def test_a_local_time_becomes_utc_without_moving_the_instant() -> None:
    # The offset is the machine's own — `astimezone` on a naive time asks the operating system,
    # which is the only honest answer, because the job was set against this machine's clock. What
    # is asserted is that converting back gives the wall clock that went in: no instant is lost, and
    # the panel's "next run … UTC" is the same moment as the "from 09:00 local" above it.
    local = datetime(2026, 10, 14, 9, 0)
    aware = datetime.fromisoformat(to_utc(local))
    assert aware.tzinfo is not None
    assert aware.astimezone().replace(tzinfo=None) == local


# ------------------------------------------------------------------------ the vocabulary


def test_the_six_words_are_the_whole_vocabulary() -> None:
    # The wire's `Literal`, the calendar's tuple and the schema's CHECK list are one list, and this
    # is the assertion that keeps them one list: a frequency added to one and not the other is a job
    # the panel offers and the clock answers with `None` — or a row the database refuses to hold.
    assert get_args(JobFrequency) == FREQUENCIES


def test_a_word_outside_the_vocabulary_is_refused_rather_than_guessed() -> None:
    # Not "hour": that word used to be this test's example of an unknown unit, and it is a known
    # one now. The point of the test is a word no rule owns, so it needs a word that never did.
    start = datetime(2026, 10, 14, 9, 0)
    now = datetime(2026, 10, 20, 12, 0)
    for word in ("fortnight", "workday", ""):
        assert next_occurrence(start, word, now) is None
        assert previous_occurrence(start, word, now) is None


def test_every_word_in_the_vocabulary_is_answered() -> None:
    # The other half of the same fact, and the half that broke when the two sub-day units arrived:
    # each word must give an occurrence in both directions, or a job the panel offers is a job the
    # clock will never run.
    start = datetime(2026, 10, 14, 9, 0)
    now = datetime(2026, 10, 20, 12, 0)
    for word in FREQUENCIES:
        assert next_occurrence(start, word, now) is not None, word
        assert previous_occurrence(start, word, now) is not None, word


# --------------------------------------------------------------------------- day and week


def test_a_daily_job_is_the_same_time_tomorrow_not_twenty_four_hours_later() -> None:
    # 2026-03-29 is the day the European clock jumps: the day is 23 hours long. A job set at 09:00
    # the evening before still means 09:00, because the rule is calendar arithmetic on the wall
    # clock the person set the job against.
    anchor = datetime(2026, 3, 28, 9, 0)
    # Asked late on the 28th: the 29th at 09:00, a day that is only 23 hours long.
    asked_late = next_occurrence(anchor, "day", datetime(2026, 3, 28, 23, 59))
    assert asked_late == datetime(2026, 3, 29, 9, 0)
    # Asked before the hour on the 29th: that day's occurrence is still ahead.
    asked_early = next_occurrence(anchor, "day", datetime(2026, 3, 29, 8, 0))
    assert asked_early == datetime(2026, 3, 29, 9, 0)
    # Asked at the occurrence itself: an occurrence that has arrived is not the *next* one, it is
    # the one the clock owes, so the next is tomorrow's.
    asked_at = next_occurrence(anchor, "day", datetime(2026, 3, 29, 9, 0))
    assert asked_at == datetime(2026, 3, 30, 9, 0)


def test_a_weekly_job_keeps_its_weekday() -> None:
    tuesday = datetime(2026, 10, 13, 21, 30)  # a Tuesday
    following = next_occurrence(tuesday, "week", datetime(2026, 10, 20, 21, 29))
    assert following == datetime(2026, 10, 20, 21, 30)
    assert following is not None and following.weekday() == tuesday.weekday()


def test_next_occurrence_is_strictly_after_the_moment_asked_about() -> None:
    # The half the loop sleeps to. Asking at the exact minute and getting that same minute back
    # would make the clock wake, sleep zero seconds, and wake again — a spin, not a schedule.
    anchor = datetime(2026, 10, 14, 9, 0)
    assert next_occurrence(anchor, "day", anchor) == datetime(2026, 10, 15, 9, 0)
    # A start time still ahead is the first occurrence; nothing is skipped on the way to it.
    assert next_occurrence(anchor, "day", datetime(2026, 10, 1, 0, 0)) == anchor


def test_previous_occurrence_is_at_or_before_the_moment_asked_about() -> None:
    # The half the catch-up rule is measured with: "the 09:00 occurrence of the 16th" exists at
    # 09:00 sharp, and asking a minute earlier must not invent it.
    anchor = datetime(2026, 10, 14, 9, 0)
    assert previous_occurrence(anchor, "day", anchor) == anchor
    assert previous_occurrence(anchor, "day", datetime(2026, 10, 14, 9, 1)) == anchor
    assert previous_occurrence(anchor, "day", datetime(2026, 10, 14, 8, 59)) is None


def test_an_occurrence_far_in_the_past_is_found_without_walking_there_one_step_at_a_time() -> None:
    # A machine that has been off for a year with a daily job: the answer is one division, and the
    # loop that follows it exists to correct an off-by-one, not to do the work.
    anchor = datetime(2025, 1, 1, 6, 0)
    now = datetime(2026, 10, 17, 12, 0)
    found = previous_occurrence(anchor, "day", now)
    assert found == datetime(2026, 10, 17, 6, 0)
    assert next_occurrence(anchor, "day", now) == datetime(2026, 10, 18, 6, 0)


# ------------------------------------------------------------------------ month and year


def test_a_month_on_the_31st_runs_on_the_28th_of_february_and_returns_in_march() -> None:
    # The failure this shape exists to avoid: skipping the months that do not have the anchor day
    # is a job that quietly does nothing three times a year.
    anchor = datetime(2026, 1, 31, 9, 0)
    assert add_months(anchor, 1) == datetime(2026, 2, 28, 9, 0)
    assert add_months(anchor, 2) == datetime(2026, 3, 31, 9, 0)
    assert add_months(anchor, 3) == datetime(2026, 4, 30, 9, 0)


def test_the_clamp_is_measured_from_the_anchor_and_not_from_the_previous_run() -> None:
    # Chaining "previous + 1 month" loses the day the person typed and leaves the job on the 28th
    # for good. The clamp is applied to the anchor, so the 31st comes back whenever it exists.
    anchor = datetime(2026, 1, 31, 9, 0)
    assert [add_months(anchor, step).day for step in range(6)] == [31, 28, 31, 30, 31, 30]


def test_a_monthly_job_reaches_the_occurrence_after_a_clamped_one() -> None:
    anchor = datetime(2026, 1, 31, 9, 0)
    # Asked on the 28th of February at 10:00 — the clamped occurrence has arrived, so the next one
    # is the 31st of March, not a phantom 31st of February.
    found = next_occurrence(anchor, "month", datetime(2026, 2, 28, 10, 0))
    assert found == datetime(2026, 3, 31, 9, 0)
    back = previous_occurrence(anchor, "month", datetime(2026, 2, 28, 10, 0))
    assert back == datetime(2026, 2, 28, 9, 0)


def test_a_yearly_job_never_offers_a_month_it_was_never_anchored_in() -> None:
    # The bug this pins: the first estimate of "how many periods have passed" is a *month* count,
    # and for a yearly job that estimate lands in the middle of a year. Asked on 1 November 2026
    # about a job anchored on 10 May, the answer is 10 May 2027 — not 10 November 2026, which is
    # not an occurrence of this schedule at all. The same slip on the `previous` side would make
    # the clock believe a yearly job is owed a run it never had.
    anchor = datetime(2024, 5, 10, 9, 0)
    asked = datetime(2026, 11, 1, 0, 0)
    assert next_occurrence(anchor, "year", asked) == datetime(2027, 5, 10, 9, 0)
    assert previous_occurrence(anchor, "year", asked) == datetime(2026, 5, 10, 9, 0)


def test_a_yearly_job_on_the_29th_of_february_waits_for_a_leap_year_and_clamps_until_then() -> None:
    anchor = datetime(2024, 2, 29, 9, 0)
    assert add_months(anchor, 12) == datetime(2025, 2, 28, 9, 0)
    assert add_months(anchor, 24) == datetime(2026, 2, 28, 9, 0)
    assert add_months(anchor, 36) == datetime(2027, 2, 28, 9, 0)
    assert add_months(anchor, 48) == datetime(2028, 2, 29, 9, 0)
    # The occurrence the clock would honour in a non-leap year, and the one after it.
    clamped = next_occurrence(anchor, "year", datetime(2026, 3, 1, 0, 0))
    assert clamped == datetime(2027, 2, 28, 9, 0)
    after_the_clamp = next_occurrence(anchor, "year", datetime(2027, 3, 1, 0, 0))
    assert after_the_clamp == datetime(2028, 2, 29, 9, 0)


# ------------------------------------------------------------------------ minute and hour


def test_every_fifteen_minutes_keeps_the_minute_the_job_was_started_at() -> None:
    # The count is measured from the anchor, not from the top of the hour. A job written at 09:07
    # runs at :07, :22, :37 and :52 — the occurrences the person started — and not at the quarter
    # hours, which are a schedule nobody wrote. This is the property a reader is most likely to
    # assume the wrong way round, so it is pinned by an anchor that is not on a quarter.
    anchor = datetime(2026, 10, 17, 9, 7)
    asked = datetime(2026, 10, 17, 10, 3)
    assert next_occurrence(anchor, "minute", asked, 15) == datetime(2026, 10, 17, 10, 7)
    assert previous_occurrence(anchor, "minute", asked, 15) == datetime(2026, 10, 17, 9, 52)


def test_a_count_bigger_than_an_hour_is_still_counted_in_minutes() -> None:
    # 90 minutes is a legitimate thing to ask for, and it is not "the top of the hour and the half
    # hour": from 09:00 the occurrences are 10:30, 12:00, 13:30. Asked at 12:00 sharp, 12:00 is the
    # occurrence that has arrived and 13:30 is the next one.
    anchor = datetime(2026, 10, 17, 9, 0)
    asked = datetime(2026, 10, 17, 12, 0)
    assert previous_occurrence(anchor, "minute", asked, 90) == datetime(2026, 10, 17, 12, 0)
    assert next_occurrence(anchor, "minute", asked, 90) == datetime(2026, 10, 17, 13, 30)


def test_an_hourly_job_with_a_count_crosses_midnight_without_losing_the_anchor() -> None:
    # Every 6 hours from 22:00: the occurrences are 04:00, 10:00, 16:00, 22:00. Asked at 03:00 the
    # next morning, the most recent one is the previous evening's 22:00 and the next is 04:00 — the
    # day rolls over, the anchor's hour does not drift.
    anchor = datetime(2026, 10, 17, 22, 0)
    asked = datetime(2026, 10, 18, 3, 0)
    assert next_occurrence(anchor, "hour", asked, 6) == datetime(2026, 10, 18, 4, 0)
    assert previous_occurrence(anchor, "hour", asked, 6) == datetime(2026, 10, 17, 22, 0)
    # Asked at an occurrence itself: the same two halves as the day units, one level down.
    at = datetime(2026, 10, 18, 4, 0)
    assert previous_occurrence(anchor, "hour", at, 6) == at
    assert next_occurrence(anchor, "hour", at, 6) == datetime(2026, 10, 18, 10, 0)


def test_a_minute_job_asks_the_same_two_questions_a_daily_job_does() -> None:
    # 40 seconds past the minute: the occurrence that has arrived is this one, the next is a minute
    # away. The scheduler sleeps to the second and owes the first, and both halves have to agree or
    # the clock either spins (next == now) or loses a run (prev skips a minute).
    anchor = datetime(2026, 10, 17, 9, 0)
    asked = datetime(2026, 10, 17, 9, 0, 40)
    assert previous_occurrence(anchor, "minute", asked) == datetime(2026, 10, 17, 9, 0)
    assert next_occurrence(anchor, "minute", asked) == datetime(2026, 10, 17, 9, 1)


def test_a_count_below_one_is_not_a_schedule_in_either_direction() -> None:
    # The wire refuses it (`ge=1`) and the schema refuses it (`CHECK (every >= 1)`); this is the
    # third line, and it returns `None` rather than treating 0 as 1 — a caller's bug should read as
    # "no occurrence", not as a schedule that quietly changed.
    anchor = datetime(2026, 10, 14, 9, 0)
    asked = datetime(2026, 10, 20, 12, 0)
    for count in (0, -1):
        assert next_occurrence(anchor, "minute", asked, count) is None
        assert previous_occurrence(anchor, "minute", asked, count) is None


def test_a_count_that_leaves_the_date_range_says_so_rather_than_inventing_a_date() -> None:
    # 1 000 minutes from the year 1, asked at the last minute Python can name: the answer is not a
    # date, and `None` is the panel's "no occurrence ahead". The backward direction still answers,
    # which is the asymmetry worth keeping — a schedule that cannot say what is next can still say
    # that nothing is owed.
    anchor = datetime(1, 1, 1, 0, 0)
    asked = datetime(9999, 12, 31, 23, 59)
    assert next_occurrence(anchor, "minute", asked, 1_000) is None
    assert previous_occurrence(anchor, "minute", asked, 1_000) == datetime(9999, 12, 31, 8, 0)


# ------------------------------------------------------------- the count on the calendar units


def test_every_three_days_and_every_two_weeks_keep_the_anchor_time() -> None:
    anchor = datetime(2026, 10, 17, 9, 0)  # a Saturday
    asked = datetime(2026, 10, 20, 8, 0)
    assert next_occurrence(anchor, "day", asked, 3) == datetime(2026, 10, 20, 9, 0)
    assert previous_occurrence(anchor, "day", asked, 3) == datetime(2026, 10, 17, 9, 0)
    fortnight = datetime(2026, 12, 1, 9, 0)
    assert next_occurrence(anchor, "week", fortnight, 2) == datetime(2026, 12, 12, 9, 0)
    assert previous_occurrence(anchor, "week", fortnight, 2) == datetime(2026, 11, 28, 9, 0)


def test_every_three_months_from_the_31st_clamps_from_the_anchor_and_comes_back() -> None:
    # The month-end clamp and the count have to compose: the occurrences of a job anchored on
    # 31 January with `every = 3` are 30 April, 31 July, 31 October — clamped in April, back on the
    # 31st as soon as the month has one. A clamp chained from the previous occurrence would leave
    # the job on the 30th forever.
    anchor = datetime(2026, 1, 31, 9, 0)
    assert next_occurrence(anchor, "month", datetime(2026, 2, 1, 0, 0), 3) == datetime(
        2026, 4, 30, 9, 0
    )
    assert previous_occurrence(anchor, "month", datetime(2026, 2, 1, 0, 0), 3) == anchor
    assert next_occurrence(anchor, "month", datetime(2026, 5, 1, 0, 0), 3) == datetime(
        2026, 7, 31, 9, 0
    )
    assert previous_occurrence(anchor, "month", datetime(2026, 5, 1, 0, 0), 3) == datetime(
        2026, 4, 30, 9, 0
    )


def test_every_two_years_from_the_29th_of_february_waits_for_the_next_leap_year() -> None:
    # The two rules that only exist together: a count of 2 years must not offer the odd years, and
    # the anchor's leap day must come back when a leap year does. Asked in 2025 the answer is
    # 2026-02-28 (clamped); asked after that it is 2028-02-29, the day the person actually typed.
    anchor = datetime(2024, 2, 29, 9, 0)
    assert next_occurrence(anchor, "year", datetime(2025, 1, 1, 0, 0), 2) == datetime(
        2026, 2, 28, 9, 0
    )
    assert previous_occurrence(anchor, "year", datetime(2025, 1, 1, 0, 0), 2) == anchor
    assert next_occurrence(anchor, "year", datetime(2027, 6, 1, 0, 0), 2) == datetime(
        2028, 2, 29, 9, 0
    )
    assert previous_occurrence(anchor, "year", datetime(2027, 6, 1, 0, 0), 2) == datetime(
        2026, 2, 28, 9, 0
    )


def test_a_count_is_said_the_way_the_panel_says_it() -> None:
    # One rule for the log line and the UI. The count decides the plural, not the unit — every unit
    # in the vocabulary pluralises regularly, which is what lets this be one line of code.
    assert describe_interval("minute", 15) == "every 15 minutes"
    assert describe_interval("hour", 1) == "every 1 hour"
    assert describe_interval("week", 2) == "every 2 weeks"
    assert describe_interval("year", 3) == "every 3 years"


# ------------------------------------------------------------------- DST and the sub-day units


def test_an_hourly_job_on_the_spring_jump_has_an_occurrence_at_a_time_that_never_happened() -> None:
    # The naive arithmetic, which is machine-independent because `recurrence` never asks the
    # operating system what time it is: an hourly job anchored at 01:30 has an occurrence at 02:30
    # on 2026-03-29, and 02:30 is a wall clock this machine never showed. Asked at 02:15 — itself a
    # time that never happened — the most recent occurrence is still 01:30 and the next is 02:30;
    # asked at 02:45, the 02:30 one is the occurrence the clock owes.
    anchor = datetime(2026, 3, 28, 1, 30)
    assert next_occurrence(anchor, "hour", datetime(2026, 3, 29, 2, 15)) == datetime(
        2026, 3, 29, 2, 30
    )
    assert previous_occurrence(anchor, "hour", datetime(2026, 3, 29, 2, 15)) == datetime(
        2026, 3, 29, 1, 30
    )
    assert previous_occurrence(anchor, "hour", datetime(2026, 3, 29, 2, 45)) == datetime(
        2026, 3, 29, 2, 30
    )
    assert next_occurrence(anchor, "hour", datetime(2026, 3, 29, 3, 15)) == datetime(
        2026, 3, 29, 3, 30
    )


@needs_spring_jump
def test_the_two_occurrences_on_the_spring_jump_are_the_same_instant() -> None:
    # The cost, stated as what the machine says rather than as a worry. 02:30 and 03:30 on
    # 2026-03-29 are both 03:30+02:00 — one instant. So the clock runs the 02:30 occurrence as soon
    # as it can see it and the 03:30 one on the next pass: two runs inside half an hour where the
    # schedule meant one, and the run log names the occurrence each one covers. A daily job never
    # meets this, because 09:00 exists on both sides of the jump; an hourly one meets it twice a
    # year.
    missing = datetime(2026, 3, 29, 2, 30)
    real = datetime(2026, 3, 29, 3, 30)
    assert to_utc(missing) == to_utc(real) == "2026-03-29T01:30:00+00:00"
    # And the hour before the jump is a normal hour: 01:30 is still +01:00 there.
    assert to_utc(datetime(2026, 3, 29, 1, 30)) == "2026-03-29T00:30:00+00:00"


@needs_autumn_jump
def test_the_repeated_hour_on_the_autumn_jump_is_named_once() -> None:
    # The other half of the same trade. On 2026-10-25 the clock goes back from 03:00 to 02:00, so
    # 02:30 happens twice in real time — and a naive clock can only name it once. The occurrence is
    # the first of the two (02:30+02:00), and the second one is never owed: an hourly job gets 23
    # runs that day, not 24. Asserted because "the clock is wrong on the repeated hour" is only
    # useful if someone wrote down which way it is wrong.
    anchor = datetime(2026, 10, 24, 1, 30)
    for asked in (datetime(2026, 10, 25, 2, 45), datetime(2026, 10, 25, 3, 15)):
        assert previous_occurrence(anchor, "hour", asked) == datetime(2026, 10, 25, 2, 30)
    assert to_utc(datetime(2026, 10, 25, 2, 30)) == "2026-10-25T00:30:00+00:00"
    assert to_utc(datetime(2026, 10, 25, 3, 30)) == "2026-10-25T02:30:00+00:00"
