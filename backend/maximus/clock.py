"""What this process means by "now", and the only place allowed to answer that.

Until 2026-11-01 the answer was the operating system's, everywhere and silently: both schedulers
took ``now or datetime.now`` (naive, local), ``jobs/recurrence.py:to_utc`` said out loud that
``astimezone`` on a naive datetime "asks the operating system which timezone this is", and the page
printed a message timestamp with ``toLocaleTimeString``. A person whose machine clock sits in the
wrong zone — a laptop carried between two of them, a desktop set to the wrong one, a VM built with
UTC inside — had no way to tell the assistant what time it is, and the one setting that reads as a
local time, ``[dream].schedule = "03:30"``, silently meant the machine's.

Three rules this module owns, and they are the ones a reader cannot get from the code:

* **Empty means the machine, and it means it exactly.** With ``timezone = ""`` and
  ``daylight_saving = false`` — the shipped default of every build, the pair an install holds
  until someone opens the panel — :meth:`AppClock.now` returns ``datetime.now()`` and
  :meth:`AppClock.to_utc` is ``value.astimezone(UTC)``. Not "equivalent to": the same calls. That
  is asserted, because the alternative is that a feature nobody enabled moved the 03:30 run.
  A person who types a zone name moves off that pair, and the third bullet below is what they
  should be reading before they also reach for the daylight switch.
* **A wall clock is naive on purpose.** The schedulers do calendar arithmetic on naive local
  ``datetime`` values — ``09:00 + 1 day`` is tomorrow's 09:00, which is what
  ``jobs/recurrence.py``'s module docstring spends a paragraph on. This class hands them a naive
  wall clock in *its* zone, so none of that arithmetic changes; what changes is which wall the
  numbers are read off. Converting a stored wall time to an instant is the class's job, and it is
  the only place the zone is allowed to enter one.
* **The daylight-saving switch is a shift, not a rule.** ``daylight_saving = true`` means the
  app's clock reads one hour ahead of whatever the zone answers. For a fixed offset that is the
  only way to get summer time at all, and it is why the switch exists beside the zone field rather
  than inside it. For an IANA zone that already keeps its own summer time it is a double shift —
  which is what the help sentence for the setting says, rather than what the code would rather
  hide. It is deliberately not "force this zone into DST": a name carries its own rules, and a
  switch that silently overrode them would be a second, contradicting answer to what time it is.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

#: A fixed offset spelled by hand: ``UTC``, ``UTC+2``, ``UTC-05:30``, ``+05:30``, ``-5``. Accepted
#: because it needs no zone database, which matters on Windows: measured here on 2026-11-01,
#: ``ZoneInfo("Europe/Paris")`` raised :class:`zoneinfo.ZoneInfoNotFoundError` in this project's
#: own venv, because the operating system ships no IANA database and ``tzdata`` was not installed.
#: Re-measured 2026-11-17: ``tzdata`` is a dependency of the backend now and the frozen bundle
#: carries it, the name resolves in both, and the shipped default (ADR-198) is exactly such a
#: name — the offset spellings stay accepted for the honest older reason, a machine with no zone
#: database still reads them.
_OFFSET = re.compile(
    r"^(?:utc|gmt|z)?(?P<sign>[+-])(?P<hh>\d{1,2})(?::?(?P<mm>\d{2}))?$", re.IGNORECASE
)

#: The bare spellings of "no offset at all", which are names rather than offsets only by habit.
_BARE_UTC = {"UTC", "GMT", "Z", "ETC/UTC", "ETC/GMT"}

#: Offsets outside this range are not a place on Earth, and ``datetime.timezone`` refuses them
#: with a message about ``days`` that reads like a bug report rather than a typo.
_MAX_OFFSET = timedelta(hours=24)

#: The one hour ``daylight_saving`` adds, named once so the sentence and the arithmetic agree.
_DST_SHIFT = timedelta(hours=1)


class UnknownZone(ValueError):
    """A zone name this build cannot resolve, with the sentence the settings panel shows.

    It is raised at the patch, not at the run: a name that silently fell back to the machine's zone
    would leave a person believing their 03:30 was Tokyo's 03:30 while the clock ran an hour and a
    half later. That is the same failure this tree already refuses for a bad ``HH:MM`` schedule and
    for a ``voice.enabled`` patch, and the message names the value that was tried and says what was
    accepted, because "invalid" tells a person nothing they can type back.
    """


def parse_zone(text: str) -> tzinfo | None:
    """Resolve a zone spelling. ``None`` means "this machine's zone", which is what empty means.

    Raises :class:`UnknownZone` for a name this build has no database for — including the case
    where the database is missing entirely, which on Windows is the case until ``tzdata`` is
    installed, and is reported as that rather than as a typo.
    """
    raw = text.strip()
    if not raw:
        return None
    if raw.upper() in _BARE_UTC:
        return UTC
    match = _OFFSET.match(raw)
    if match is not None:
        offset = timedelta(hours=int(match.group("hh")), minutes=int(match.group("mm") or 0))
        if match.group("sign") == "-":
            offset = -offset
        if not -_MAX_OFFSET < offset < _MAX_OFFSET:
            raise UnknownZone(
                f"{raw!r} is an offset of a day or more, which is not a place on Earth. Use a "
                "zone name such as Europe/Paris, or an offset between -23:59 and +23:59."
            )
        return UTC if offset == timedelta(0) else timezone(offset)
    try:
        return ZoneInfo(raw)
    except (ZoneInfoNotFoundError, ValueError, KeyError) as exc:
        raise UnknownZone(
            f"{raw!r} is not a zone this build can name. A zone is an IANA name such as "
            "Europe/Paris or Asia/Tokyo, or an offset such as UTC+2 or -05:30."
        ) from exc


def normalise_zone(text: str) -> str:
    """The stored spelling of a zone: trimmed, and an offset written the way it is read back.

    An IANA name is kept exactly as typed, because it is already canonical and a person who wrote
    ``Europe/Paris`` should see ``Europe/Paris`` in the row. An offset is rewritten to ``UTC+02:00``
    so that ``+2``, ``UTC+2`` and ``utc+2:00`` all arrive at the panel as one thing, and so the
    value the row shows is the value the code resolved.
    """
    raw = text.strip()
    if not raw:
        return ""
    zone = parse_zone(raw)
    if zone is None:
        return ""
    if isinstance(zone, timezone):
        offset = zone.utcoffset(None) or timedelta(0)
        total = int(offset.total_seconds())
        if total == 0:
            return "UTC"
        sign = "+" if total > 0 else "-"
        total = abs(total)
        return f"UTC{sign}{total // 3600:02d}:{total % 3600 // 60:02d}"
    return raw


def describe_offset(offset: timedelta | None) -> str:
    """``UTC+02:00`` for an offset, and the sentence a missing one deserves."""
    if offset is None:
        return "no offset"
    total = int(offset.total_seconds())
    sign = "+" if total >= 0 else "-"
    total = abs(total)
    return f"UTC{sign}{total // 3600:02d}:{total % 3600 // 60:02d}"


class AppClock:
    """The clock one launch runs on, resolved from ``[clock]``.

    Mutable by one path only — :meth:`apply` — because a settings patch can change the zone while
    the process is up, and the two schedulers and the job store all hold a reference to this
    object. They read it at the moment they ask, so a change reaches them without a setter on each
    one; what they cannot notice by themselves is a next-run time already computed in the old zone,
    which is why both schedulers are re-armed by ``settings.py`` when this moves.
    """

    def __init__(self, timezone: str = "", daylight_saving: bool = False) -> None:
        self.timezone = normalise_zone(timezone)
        self.daylight_saving = bool(daylight_saving)
        self._zone = parse_zone(self.timezone)

    # --------------------------------------------------------------------- resolution

    @property
    def zone(self) -> tzinfo | None:
        """The zone this clock reads, or ``None`` for the operating system's own."""
        return self._zone

    @property
    def shift(self) -> timedelta:
        """How far the app's clock sits ahead of the zone's answer."""
        return _DST_SHIFT if self.daylight_saving else timedelta(0)

    @property
    def follows_the_machine(self) -> bool:
        """Whether this clock is exactly ``datetime.now()`` — the state every install starts in."""
        return self._zone is None and not self.daylight_saving

    def apply(self, timezone: str = "", daylight_saving: bool = False) -> bool:
        """Adopt a new ``[clock]`` pair. True means the answer actually moved.

        The return value is what tells the schedulers whether their next-run times have to be
        worked out again: a patch that writes the same zone back is not a reason to re-arm a clock
        that is waiting on an hour it already named.
        """
        normalised = normalise_zone(timezone)
        if normalised == self.timezone and bool(daylight_saving) == self.daylight_saving:
            return False
        self.timezone = normalised
        self.daylight_saving = bool(daylight_saving)
        self._zone = parse_zone(self.timezone)
        return True

    # --------------------------------------------------------------------- the answers

    def now(self) -> datetime:
        """The wall clock right now, naive, in this clock's zone.

        Naive because that is what both schedulers take and what all of their calendar arithmetic
        assumes (see the module docstring). The unchanged case is the literal ``datetime.now()``
        call, not a reconstruction of it.
        """
        if self.follows_the_machine:
            return datetime.now()
        base = datetime.now(self._zone) if self._zone is not None else datetime.now().astimezone()
        return (base + self.shift).replace(tzinfo=None)

    def time_note(self) -> str:
        """One sentence naming today and the hour, written for the model's request. ADR-189.

        The model has no clock of its own and used to pay a tool call for one. The line rides the
        outgoing request — computed fresh per ask, never stored — so the date the model reads is
        the date this process writes, and a date from an earlier ask can never survive in replayed
        history as a second answer to what time it is (that is why the sentence says so itself).

        Two honesty rules decide the wording. The wall time is :meth:`now` — the same naive wall
        both schedulers run on, ``daylight_saving`` shift included — so the sentence matches the
        clock the jobs fire on, not a different reading of it. And the offset is computed from
        that wall against the instant :meth:`instant` resolves for it, which keeps name and offset
        agreeing even when the shift is on: the parenthesised offset is this clock's true distance
        from UTC right now, whatever the zone's own answer happens to be today. A configured zone
        is named as stored — an offset written as a zone needs no second spelling — and a
        machine-following clock takes the operating system's own abbreviation, the same fact
        :meth:`describe` offers.
        """
        wall = self.now()
        offset = wall.replace(tzinfo=UTC) - self.instant(wall)
        if self.timezone:
            label = self.timezone
        else:
            moment = (
                datetime.now(self._zone) if self._zone is not None else datetime.now().astimezone()
            )
            label = moment.tzname() or describe_offset(offset)
        return (
            f"Today is {wall:%Y-%m-%d} ({wall:%A}), {wall:%H:%M} in {label} "
            f"({describe_offset(offset)}). The application wrote this line at the start of this "
            "request; treat older dates in the conversation as stale."
        )

    def to_utc(self, wall: datetime) -> str:
        """A naive wall time from this clock's zone as the ISO instant the whole wire uses.

        The same call-for-call identity as ``recurrence.to_utc`` holds when the clock follows the
        machine, which is what keeps a job written before this section firing at the instant it has
        always fired at.
        """
        return self.instant(wall).isoformat(timespec="seconds")

    def instant(self, wall: datetime) -> datetime:
        """:meth:`to_utc` as an aware ``datetime`` rather than as a string."""
        if self.follows_the_machine:
            return wall.astimezone(UTC)
        if self._zone is None:
            # No zone name, so the machine's own rules answer — and they have to be its *rules*,
            # not its offset today. ``datetime.now().astimezone().tzinfo`` is a fixed-offset
            # snapshot of the moment it was asked: used to interpret a wall time six months away it
            # answers with the wrong hour, and a person who switched on ``daylight_saving`` — "one
            # hour ahead of whatever the zone answers" — would get anchors converted an hour out for
            # half the year, on a machine that already keeps summer time. A naive ``astimezone``
            # asks the operating system to resolve the wall time, DST and all, which is the same
            # question :meth:`now` asks. The shift is undone first because the time was written on a
            # clock that already reads an hour ahead.
            return (wall - self.shift).astimezone(UTC)
        return (wall - self.shift).replace(tzinfo=self._zone).astimezone(UTC)

    def describe(self) -> str:
        """One sentence naming the clock this process is using, for the log and the panel.

        Written by the process that resolved it, so the page never has to hold a copy of the zone
        database to say what time it thinks it is. The abbreviation is the zone's own — ``CEST``
        rather than a claim about summer time — because that is the fact ``zoneinfo`` actually
        has, and a sentence that inferred "summer time" from a rule would be a second answer to
        what time it is.
        """
        if self._zone is None:
            offset = datetime.now().astimezone().utcoffset()
            base = f"this machine's clock ({describe_offset(offset)})"
        else:
            moment = datetime.now(self._zone)
            spelled = describe_offset(moment.utcoffset())
            # An IANA name is the interesting part of the sentence, so it leads and the offset sits
            # beside it. A hand-written offset has no name beyond the offset, so saying it twice
            # would be one word too many; `UTC` is the exception, because that is what a person
            # typed and what they should see back.
            name = getattr(self._zone, "key", None) or (
                "UTC" if spelled == "UTC+00:00" else spelled
            )
            abbreviation = moment.tzname()
            details = [d for d in (spelled, abbreviation) if d and d != name]
            base = name + (f" ({', '.join(details)})" if details else "")
        return base + (" + 1 h daylight saving" if self.daylight_saving else "")
