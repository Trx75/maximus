"""The clock one launch runs on, and the two settings that resolve it (ADR-136).

``[clock]`` is the first setting in this tree that changes what a *number already on the wire*
means, so most of what is pinned here is the case where nothing was set:

* **The unchanged case is a call, not an equivalence.** With the section left at its defaults,
  ``now()`` is ``datetime.now()`` and a wall time is converted by ``wall.astimezone(UTC)`` — the
  same two expressions every launch before 2026-11-01 used. Asserted by replacing the module's
  ``datetime`` with a recorder, because "returns the same value" would still pass for a clock that
  reached that value by a different route, and the route is what decides whether a machine's own
  daylight-saving rules are in play.
* **A zone name is refused at the patch, not at the run.** A typo that fell back to the machine's
  zone would leave a person believing their 03:30 was Tokyo's 03:30.
* **The daylight-saving switch is one hour, applied the same way in both directions.** It is not a
  rule about when a zone switches, and the sentence for it says so; what is pinned here is that the
  hour is added to the wall clock and taken back off before an instant is named.

The instants below are written for 2026-11-02, a date on which Paris is on standard time
(``UTC+01:00``) and Tokyo is ``UTC+09:00``, so one wall clock reading names two instants eight
hours apart. That is the whole feature in one number: a job anchored at 09:00 and left alone
means a different moment depending on what this process was told the time is.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta, timezone
from typing import Any, ClassVar
from zoneinfo import ZoneInfo

import pytest
from pydantic import ValidationError

from maximus import clock as clock_module
from maximus.clock import (
    AppClock,
    UnknownZone,
    describe_offset,
    normalise_zone,
    parse_zone,
)
from maximus.config import ClockConfig

#: A wall clock in the middle of a normal November morning, used wherever a test needs one instant
#: named under two zones. Not a leap day, not a DST boundary — those have their own tests.
WALL = datetime(2026, 11, 2, 9, 0, 0)


# --------------------------------------------------------------------- the unchanged case


class _RecordingDatetime(datetime):
    """``datetime`` with a memory: it answers ``now`` from a fixed moment and records the call."""

    asked: ClassVar[list[Any]] = []
    answer: ClassVar[datetime] = datetime(2026, 11, 1, 17, 0, 0)

    @classmethod
    def now(cls, tz: Any = None) -> _RecordingDatetime:
        cls.asked.append(tz)
        return cls(2026, 11, 1, 17, 0, 0)


def test_an_untouched_clock_is_the_literal_machine_call(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Not "equivalent to" — the same calls, with no timezone argument passed to them.

    This is the assertion that keeps a feature nobody enabled from moving the 03:30 run. A clock
    that computed the machine's wall time by attaching the machine's zone would return the same
    value and be wrong about the one thing that matters: whether the operating system is asked.
    """
    _RecordingDatetime.asked = []
    monkeypatch.setattr(clock_module, "datetime", _RecordingDatetime)
    machine = AppClock()
    assert machine.follows_the_machine

    assert machine.now() == _RecordingDatetime.answer
    assert _RecordingDatetime.asked == [None], "``datetime.now()`` with no zone argument"

    # And the wall-to-instant half is the same expression `recurrence.to_utc` used, on the same
    # naive value: `astimezone(UTC)` is what asks the operating system which zone this is.
    assert machine.to_utc(_RecordingDatetime.answer) == _RecordingDatetime.answer.astimezone(
        UTC
    ).isoformat(timespec="seconds")


@pytest.mark.parametrize(
    "wall",
    [
        datetime(2026, 3, 29, 1, 30),
        datetime(2026, 3, 29, 2, 30),
        datetime(2026, 3, 29, 3, 30),
        datetime(2026, 10, 25, 2, 30),
        datetime(2026, 10, 25, 3, 30),
        datetime(2026, 11, 2, 9, 0),
    ],
)
def test_the_untouched_conversion_is_what_the_old_helper_produced(wall: datetime) -> None:
    """Byte for byte, including the two days a year a naive wall time is not neutral.

    ``recurrence.to_utc`` was the helper that did this; ADR-136 moved the job to ``AppClock`` and
    these are the dates its own DST tests were written against, so the move is checked against the
    record rather than against a claim.
    """
    assert AppClock().to_utc(wall) == wall.astimezone(UTC).isoformat(timespec="seconds")
    assert AppClock().instant(wall) == wall.astimezone(UTC)


# --------------------------------------------------------------------- what a zone may be


@pytest.mark.parametrize(
    ("typed", "stored"),
    [
        ("", ""),
        ("   ", ""),
        ("Europe/Paris", "Europe/Paris"),
        ("Asia/Tokyo", "Asia/Tokyo"),
        ("UTC", "UTC"),
        ("utc", "UTC"),
        ("GMT", "UTC"),
        ("Z", "UTC"),
        ("UTC+2", "UTC+02:00"),
        ("+2", "UTC+02:00"),
        ("utc+2:00", "UTC+02:00"),
        ("-05:30", "UTC-05:30"),
        ("+00:00", "UTC"),
    ],
)
def test_a_zone_spelled_several_ways_arrives_at_the_panel_as_one_thing(
    typed: str, stored: str
) -> None:
    """The row shows the value the code resolved, so ``+2`` and ``UTC+2:00`` cannot look different.

    An IANA name is kept exactly as typed — a person who wrote ``Europe/Paris`` should read
    ``Europe/Paris`` back — and an offset is rewritten, because it has no canonical spelling of its
    own and three people type three of them.
    """
    assert normalise_zone(typed) == stored
    assert AppClock(typed).timezone == stored


@pytest.mark.parametrize("typed", ["Europe/Parisii", "Mars/Olympus", "Paris", "CET+13"])
def test_a_name_this_build_cannot_resolve_is_refused_naming_the_value(typed: str) -> None:
    """Refused at the patch, with the accepted spellings in the sentence.

    "invalid" tells a person nothing they can type back, and a silent fallback to the machine's
    zone is the setting-that-does-not-do-what-it-says failure this tree already refuses elsewhere.
    """
    with pytest.raises(UnknownZone) as raised:
        parse_zone(typed)
    message = str(raised.value)
    assert typed in message, "the value that was tried has to be in the sentence shown"
    assert "Europe/Paris" in message, "and so does something they can type instead"
    with pytest.raises(UnknownZone):
        normalise_zone(typed)


def test_an_offset_of_a_day_or_more_is_refused_rather_than_passed_to_datetime() -> None:
    """``datetime.timezone`` would answer with a message about ``days``, which reads as a bug."""
    with pytest.raises(UnknownZone) as raised:
        parse_zone("+25:00")
    assert "not a place on Earth" in str(raised.value)


def test_the_config_validator_is_what_refuses_at_the_patch() -> None:
    """The refusal sits on the field, so the settings service's existing chain reports it.

    A bad zone reaches the panel as ``settings.rejected`` naming ``clock.timezone`` — the same
    route a bad ``HH:MM`` schedule already takes — because the validator raised, not because
    ``update`` knows about this section.
    """
    with pytest.raises(ValidationError) as raised:
        ClockConfig(timezone="Europe/Parisii")
    assert "clock.timezone" in str(raised.value) or "timezone" in str(raised.value)
    assert ClockConfig(timezone="  +2 ").timezone == "UTC+02:00"
    # The shipped pair is the empty one: an install that never opens the panel follows its own
    # machine, and a typed zone with the shift on is a written choice, never a default.
    assert ClockConfig().timezone == "" and ClockConfig().daylight_saving is False


def test_the_zone_database_travels_with_the_backend() -> None:
    """The dependency this section needed, pinned as a measurement rather than as a hope.

    Measured on this machine on 2026-11-01, before ``tzdata`` was declared: ``ZoneInfo`` raised
    ``ZoneInfoNotFoundError`` for every IANA name, because Windows ships no zone database. Without
    the line in ``pyproject.toml`` the time zone box would refuse every zone name a person types.
    """
    assert ZoneInfo("Europe/Paris") is not None
    assert ZoneInfo("Asia/Tokyo") is not None


# --------------------------------------------------------------------- what it answers


def test_a_named_zone_reads_its_own_wall_clock_and_hands_it_over_naive() -> None:
    """Naive on purpose: the schedulers' calendar arithmetic is unchanged by this class.

    Compared against ``zoneinfo`` rather than against a hand-written offset, because the point is
    that the answer comes from the zone database and not from a number copied into a test.
    """
    tokyo = AppClock("Asia/Tokyo")
    expected = datetime.now(ZoneInfo("Asia/Tokyo")).replace(tzinfo=None)
    moment = tokyo.now()
    assert moment.tzinfo is None, "a wall clock, not an instant"
    assert abs((expected - moment).total_seconds()) < 5, f"{moment} against {expected}"
    assert not tokyo.follows_the_machine


def test_the_daylight_switch_moves_that_wall_clock_by_exactly_one_hour() -> None:
    """One hour, whatever the zone answers — including a zone that already keeps summer time.

    That double shift is the documented cost of the switch, and it is asserted here rather than
    left to the help sentence, because the alternative is a switch whose effect nobody measured.
    """
    plain = AppClock("Asia/Tokyo").now()
    shifted = AppClock("Asia/Tokyo", True).now()
    assert abs(((shifted - plain) - timedelta(hours=1)).total_seconds()) < 5


def test_the_same_wall_reading_under_two_zones_names_two_instants_eight_hours_apart() -> None:
    """The feature in one number: 09:00 is not one moment.

    Eight hours on this date, not seven — Paris is on standard time in November. The number is
    written out because a test that computed the difference from the same two zones would assert
    nothing about which of the two is which.
    """
    tokyo = AppClock("Asia/Tokyo").instant(WALL)
    paris = AppClock("Europe/Paris").instant(WALL)
    assert tokyo == datetime(2026, 11, 2, 0, 0, tzinfo=UTC)
    assert paris == datetime(2026, 11, 2, 8, 0, tzinfo=UTC)
    assert paris - tokyo == timedelta(hours=8)


def test_the_shift_is_taken_off_before_the_zone_is_attached() -> None:
    """The person wrote the wall time on a clock that already reads an hour ahead.

    So the instant is the one the zone itself would have shown an hour earlier: 09:00 on a Tokyo
    clock switched on for summer time is 08:00 Tokyo, which is 23:00 UTC the night before.
    """
    assert AppClock("Asia/Tokyo", True).to_utc(WALL) == "2026-11-01T23:00:00+00:00"
    assert AppClock("Asia/Tokyo").to_utc(WALL) == "2026-11-02T00:00:00+00:00"


def test_a_shift_with_no_zone_name_is_answered_by_the_machines_rules_for_that_day() -> None:
    """No zone name does not mean no rules — and the rules belong to the day being converted.

    ``[clock].timezone`` empty means "this machine's zone", and the machine's zone is a *rule*, not
    the offset it happens to be showing right now. The conversion used to attach
    ``datetime.now().astimezone().tzinfo``, which is a fixed-offset snapshot of the moment it was
    asked: read back onto a wall time six months away it names the wrong hour, so a person who
    switched on ``daylight_saving`` beside an empty zone — "one hour ahead of whatever the zone
    answers" — would have had every anchor on the other side of the switch converted an hour out,
    on a machine that already keeps summer time.

    The assertion is written as a difference rather than as an absolute instant so that it says the
    same thing on a machine in either hemisphere: two wall times nine months apart, each read under
    the machine's own rules for its own day.
    """
    winter = datetime(2026, 1, 15, 9, 0, 0)
    summer = datetime(2026, 7, 15, 9, 0, 0)
    winter_offset = winter.astimezone().utcoffset()
    summer_offset = summer.astimezone().utcoffset()
    if winter_offset is None or summer_offset is None or winter_offset == summer_offset:
        pytest.skip("this machine's zone keeps no summer time, so there is nothing to tell apart")
    clock = AppClock("", True)
    assert clock.instant(summer) - clock.instant(winter) == (
        summer - winter - (summer_offset - winter_offset)
    ), "the hour the zone adds or removes was read off the wrong day"
    # The shift is taken off the wall before the rules are consulted, exactly as it is for a named
    # zone: the time was written on a clock that already reads an hour ahead.
    assert clock.instant(winter) == (winter - timedelta(hours=1)).astimezone(UTC)


def test_a_zone_written_as_an_offset_names_the_same_instant_as_the_zone_it_stands_for() -> None:
    """``UTC+09:00`` and ``Asia/Tokyo`` agree on 2026-11-02, which is the point of allowing both.

    They part company in March, and that is the sentence the help text for the setting says: an
    offset is a fact about one day, a name is a rule about a place.
    """
    assert AppClock("UTC+09:00").instant(WALL) == AppClock("Asia/Tokyo").instant(WALL)


def test_a_shift_on_an_offset_needs_no_zone_database_at_all() -> None:
    """The half of the setting that works on a build that somehow lacks ``tzdata``."""
    clock = AppClock("+05:30", True)
    assert clock.to_utc(WALL) == "2026-11-02T02:30:00+00:00"


# --------------------------------------------------------------------- adopting a change


def test_apply_says_whether_the_answer_moved() -> None:
    """The return value is what tells both schedulers whether to re-arm.

    A patch that writes the same zone back is not a reason to re-time a clock that is already
    waiting on the hour it named, so "did this change" has to be an answer the clock gives rather
    than something each consumer guesses.
    """
    clock = AppClock()
    assert clock.apply("", False) is False
    assert clock.apply("Asia/Tokyo", False) is True
    assert clock.apply("Asia/Tokyo", False) is False
    assert clock.apply("Asia/Tokyo", True) is True
    assert clock.daylight_saving is True
    assert clock.apply("", False) is True
    assert clock.follows_the_machine


def test_apply_resolves_the_new_name_before_anything_reads_the_clock() -> None:
    """A half-written clock is a scheduler reading a zone it cannot name."""
    clock = AppClock()
    with pytest.raises(UnknownZone):
        clock.apply("Europe/Parisii")
    assert clock.follows_the_machine, "the refused patch left the clock where it was"


# --------------------------------------------------------------------- what it says about itself


def test_describe_names_the_zone_the_offset_and_the_hour_it_added() -> None:
    """The sentence the log prints and the panel could show, written by the process that resolved
    it — so the page never has to hold a copy of the zone database."""
    assert "Asia/Tokyo" in AppClock("Asia/Tokyo").describe()
    assert "UTC+09:00" in AppClock("Asia/Tokyo").describe()
    assert AppClock("Asia/Tokyo", True).describe().endswith("+ 1 h daylight saving")
    assert AppClock("UTC+02:00").describe().startswith("UTC+02:00")
    assert "this machine's clock" in AppClock().describe()


def test_describe_never_says_the_same_thing_twice() -> None:
    """A hand-written offset has no name beyond the offset, so the offset is not repeated."""
    described = AppClock("+02:00").describe()
    assert described.count("UTC+02:00") == 1, described
    assert AppClock("UTC").describe().count("UTC+00:00") == 1


def test_describe_offset_is_the_one_spelling_the_tree_uses() -> None:
    assert describe_offset(timedelta(hours=2)) == "UTC+02:00"
    assert describe_offset(timedelta(hours=-5, minutes=-30)) == "UTC-05:30"
    assert describe_offset(timedelta(0)) == "UTC+00:00"
    assert describe_offset(None) == "no offset"


def test_the_machine_answer_and_a_named_zone_of_the_same_offset_agree_right_now() -> None:
    """A guard on the tests above: this machine is on ``UTC+01:00`` in November, and a clock told
    that offset should read the same wall time. If the machine moves into another zone the test
    says so instead of failing for a reason that has nothing to do with this code."""
    machine_offset = datetime.now().astimezone().utcoffset()
    if machine_offset is None:  # pragma: no cover - a machine with no answer
        pytest.skip("this machine reports no offset")
    spelled = describe_offset(machine_offset)
    if spelled == "UTC+00:00":
        pytest.skip("a UTC machine cannot tell a named zone from the machine's own clock")
    expected = datetime.now(timezone(machine_offset)).replace(tzinfo=None)
    assert abs((expected - AppClock(spelled).now()).total_seconds()) < 5
