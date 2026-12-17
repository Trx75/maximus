"""The clock line: what the model is told about *now*, and what is never stored.

ADR-189: the person asked for the model to know the current date and time **without paying a
tool call for it each time**. The answer is one system line written per ask from the app's own
shared `AppClock`, and the failures this module guards are the ones that design invites:

* a line that reaches the provider request only **once**, never as a second base prompt, and
  rides the identifiable-system-message shape the language pin and visibility line already wear;
* placement: below the skills block, above the recall block — the skills comment's cut ("above
  it, text the person wrote or confirmed; below it, data pulled from a store") stays ONE cut,
  and the clock's line is the application's own utterance, which belongs above store data;
* the not-stored law: a date frozen into `_history`, a `TurnRecord` or the replayed rows is a
  lie one ask later — the line rides the outgoing request and nothing else, and every ask
  re-computes it (the hook fires once per ask, not once per process);
* the zero-movement law: a runtime **without** the hook — every fixture that predates this row
  and a build that wires no clock — must see no extra message at all;
* a hook that throws must not take the turn down (the `_skills()` law, one row later);
* the live-clock law (ADR-110's shared object): `settings` *mutates* the one `AppClock`, so the
  bound `clock.time_note` sees a `[clock].timezone` patch on the very next note — no applier,
  no restart.
"""

from __future__ import annotations

import re
from datetime import datetime

from maximus.agent.runtime import DEFAULT_SYSTEM_PROMPT
from maximus.clock import AppClock
from maximus.llm.types import ContentDelta
from maximus.server.bus import EventBus
from tests.conftest import FakeProvider, make_runtime, wait_idle

# Distinctive on purpose: this exact text must appear once per request and nowhere in the
# stored conversation, so the marker is the assertion.
NOTE = "the clock line the test hook wrote (CLOCK-LINE-2f9c)"


def system_texts(messages) -> list[str]:
    return [message.content for message in messages if message.role == "system"]


async def test_a_turn_is_told_the_clock_line_as_its_own_system_message(bus: EventBus) -> None:
    provider = FakeProvider([ContentDelta(text="it is Thursday")])
    runtime = make_runtime(provider, bus, time_note_hook=lambda: NOTE)
    await runtime.submit("what day is it?")
    await wait_idle(runtime)
    assert provider.last_messages is not None
    texts = system_texts(provider.last_messages)
    assert NOTE in texts, texts
    assert texts.count(NOTE) == 1, "the line rides exactly once per request"


async def test_the_line_rides_below_the_skills_and_above_the_recall(bus: EventBus) -> None:
    provider = FakeProvider([ContentDelta(text="ok")])
    runtime = make_runtime(
        provider,
        bus,
        skills_provider=lambda: "SKILLS-BLOCK",
        context_provider=lambda _query: "RECALL-BLOCK",
        time_note_hook=lambda: NOTE,
    )
    await runtime.submit("anything")
    await wait_idle(runtime)
    texts = system_texts(provider.last_messages)
    assert [
        text for text in texts if text in {"SKILLS-BLOCK", NOTE, "RECALL-BLOCK"}
    ] == ["SKILLS-BLOCK", NOTE, "RECALL-BLOCK"]
    assert texts.index("SKILLS-BLOCK") < texts.index(NOTE) < texts.index("RECALL-BLOCK")


async def test_the_hook_runs_exactly_once_per_ask(bus: EventBus) -> None:
    calls: list[int] = []

    def hook() -> str:
        calls.append(len(calls) + 1)
        return f"{NOTE} #{len(calls)}"

    provider = FakeProvider([ContentDelta(text="ok")])
    runtime = make_runtime(provider, bus, time_note_hook=hook)
    await runtime.submit("first")
    await wait_idle(runtime)
    await runtime.submit("second")
    await wait_idle(runtime)
    assert calls == [1, 2]
    # The second request carries the second computation — and only it. A note from the first
    # ask that survived into the second request's history is the lie this law refuses.
    texts = system_texts(provider.all_messages[-1])
    assert texts.count(f"{NOTE} #2") == 1
    assert f"{NOTE} #1" not in "\n".join(texts)


async def test_the_line_never_reaches_history_or_a_record(bus: EventBus) -> None:
    records: list[object] = []
    provider = FakeProvider([ContentDelta(text="ok")])
    runtime = make_runtime(
        provider, bus, time_note_hook=lambda: NOTE, on_turn_record=records.append
    )
    await runtime.submit("first")
    await wait_idle(runtime)
    await runtime.submit("second")
    await wait_idle(runtime)
    messages = provider.all_messages[-1]
    # Exactly one NOTE in the whole second request, and it is the system line of *this*
    # assembly — no copy of it sits in any user or assistant history message.
    assert sum(1 for message in messages if message.content == NOTE) == 1
    assert all(message.role == "system" for message in messages if message.content == NOTE)
    assert not any(NOTE in str(record) for record in records)


async def test_a_job_turn_gets_the_line_too(bus: EventBus) -> None:
    provider = FakeProvider([ContentDelta(text="briefed")])
    runtime = make_runtime(provider, bus, time_note_hook=lambda: NOTE)
    await runtime.submit_job(
        "give the morning brief", job_name="morning brief", job_id="job_1", on_end=lambda _r: None
    )
    await wait_idle(runtime)
    assert NOTE in system_texts(provider.last_messages)


async def test_no_hook_adds_no_line(bus: EventBus) -> None:
    # Every fixture that predates ADR-189, and a build with no clock wired, sees the request
    # shape it always saw. This is the zero-movement pin of the row.
    provider = FakeProvider([ContentDelta(text="ok")])
    runtime = make_runtime(provider, bus)
    await runtime.submit("hello")
    await wait_idle(runtime)
    assert system_texts(provider.last_messages) == [DEFAULT_SYSTEM_PROMPT]


async def test_a_hook_that_throws_still_leaves_a_turn(bus: EventBus) -> None:
    def hook() -> str:
        raise RuntimeError("the clock layer is on fire")

    provider = FakeProvider([ContentDelta(text="ok anyway")])
    runtime = make_runtime(provider, bus, time_note_hook=hook)
    await runtime.submit("hello")
    await wait_idle(runtime)
    assert system_texts(provider.last_messages) == [DEFAULT_SYSTEM_PROMPT]
    assert provider.calls == 1, "the turn still reached the provider"


def test_the_app_clock_writes_a_zone_named_line() -> None:
    clock = AppClock("Europe/Paris")
    before = clock.now()
    note = clock.time_note()
    shape = (
        r"^Today is \d{4}-\d{2}-\d{2} \([A-Za-z]+\), \d{2}:\d{2} in Europe/Paris "
        r"\(UTC[+-]\d{2}:\d{2}\)\. The application wrote this line at the start of this "
        r"request; treat older dates in the conversation as stale\.$"
    )
    assert re.fullmatch(shape, note), note
    assert note.startswith(f"Today is {before:%Y-%m-%d}")
    # Second-precision races are the instrument, not the mechanism: when the minute did not
    # turn between the bracket and the note, the minute in the note is the bracket's minute.
    after = clock.now()
    if before.strftime("%H:%M") == after.strftime("%H:%M"):
        assert before.strftime("%H:%M") in note


def test_the_machine_following_clock_names_this_machines_zone() -> None:
    clock = AppClock("")
    note = clock.time_note()
    # The naive `now()` has no tzname — the mechanism must ask an AWARE moment for the
    # machine's own abbreviation, which is what this pin checks.
    machine = datetime.now().astimezone()
    label = machine.tzname()
    # `tzname()` may honestly answer None; the mechanism's fallback for that case is the
    # offset string, which always carries "UTC" — so the pin follows the same fork.
    assert (label or "UTC") in note, note
    assert re.search(r"\(UTC[+-]\d{2}:\d{2}\)\.", note), note


def test_a_live_clock_change_reaches_the_next_note() -> None:
    # The ADR-110 shared object, reached through the bound method __main__ hands the runtime:
    # settings mutates this clock, and the very next note must speak the new zone.
    clock = AppClock("Europe/Paris")
    first = clock.time_note()
    assert "Europe/Paris" in first
    assert clock.apply("Asia/Tokyo") is True
    second = clock.time_note()
    assert "Asia/Tokyo" in second
    assert "Europe/Paris" not in second
