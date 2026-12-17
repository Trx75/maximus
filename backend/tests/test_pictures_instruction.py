"""The pictures line: what the model is told it is allowed to show (ADR-191).

The mechanism has existed since ADR-099 — ``answer_pictures.py`` reads an
``![alt](target)`` out of a finished answer, checks it, and paints the bytes into the
window — and the SVG half of the person's 2026-11-15 ask ("add a way to display directly
a svg file in the conversation") turned out to be already built end to end: the one
sniffer says ``image/svg+xml`` and ``ResultPicture.tsx`` paints it. What was missing was
knowability: nothing in the request ever told the model the form exists, so the only
answers that ever carried a picture were the ones where a model happened to remember a
markdown idiom from somewhere else. The failures this module guards:

* **the claim matches the mechanism** — the form, the six types, the three ceilings, and
  the working-directory rule are named because the reader on the other end enforces
  exactly those, and a capability line wider than its mechanism is a stream of refusal
  sentences dressed as mystery;
* **the honesty clause** — a reference that fails a check arrives to the PERSON as a
  sentence, and the line must tell the model to describe what it referenced, not what it
  hopes appeared;
* **placement**: below the time line, above the recall cut — the application's own
  utterance, not store data (the ADR-189 shape);
* **the gate**: a runtime that wires no answer-picture reader gets NO line. A fixture
  predating this row — including every pin in ``test_time_note.py`` — sees the request
  shape it always saw, because a capability a build does not have must not be promised;
* **the job-path law**: the claim is false of a scheduled run — ``_terminal_pictures``
  carries no pictures for a job turn — so the line must not ride ``_job_context``, and
  the absence here is a pin, not an oversight.
"""

from __future__ import annotations

from maximus.answer_pictures import (
    MAX_ANSWER_IMAGE_BYTES,
    MAX_ANSWER_IMAGE_TOTAL_BYTES,
    MAX_ANSWER_IMAGES,
    AnswerPictures,
)
from maximus.llm.types import ContentDelta
from maximus.server.bus import EventBus
from tests.conftest import FakeProvider, make_runtime, wait_idle

STARTS = "You can show the person a picture"


def system_texts(messages) -> list[str]:
    return [message.content for message in messages if message.role == "system"]


def picture_lines(messages) -> list[str]:
    return [text for text in system_texts(messages) if text.startswith(STARTS)]


async def test_a_runtime_that_reads_answer_pictures_is_told_the_form(bus: EventBus) -> None:
    provider = FakeProvider([ContentDelta(text="here it is")])
    runtime = make_runtime(provider, bus, answer_pictures=lambda _text: AnswerPictures())
    await runtime.submit("draw me a chart")
    await wait_idle(runtime)
    assert provider.last_messages is not None
    lines = picture_lines(provider.last_messages)
    assert len(lines) == 1, "exactly one pictures line per request, never a second copy"


async def test_the_line_rides_below_the_time_note_and_above_the_recall(bus: EventBus) -> None:
    provider = FakeProvider([ContentDelta(text="ok")])
    runtime = make_runtime(
        provider,
        bus,
        skills_provider=lambda: "SKILLS-BLOCK",
        context_provider=lambda _query: "RECALL-BLOCK",
        time_note_hook=lambda: "CLOCK-LINE-9d1a",
        answer_pictures=lambda _text: AnswerPictures(),
    )
    await runtime.submit("anything")
    await wait_idle(runtime)
    texts = system_texts(provider.last_messages)
    pictures = picture_lines(provider.last_messages)[0]
    assert "SKILLS-BLOCK" in texts and "CLOCK-LINE-9d1a" in texts and "RECALL-BLOCK" in texts
    assert (
        texts.index("SKILLS-BLOCK")
        < texts.index("CLOCK-LINE-9d1a")
        < texts.index(pictures)
        < texts.index("RECALL-BLOCK")
    ), "the application's own words stay one cut above the store's"


async def test_the_claim_names_svg_the_ceilings_and_the_working_directory(bus: EventBus) -> None:
    provider = FakeProvider([ContentDelta(text="ok")])
    runtime = make_runtime(provider, bus, answer_pictures=lambda _text: AnswerPictures())
    await runtime.submit("anything")
    await wait_idle(runtime)
    line = picture_lines(provider.last_messages)[0]
    # The types, spelled: SVG is the type this row's ask named, and it must be said by name.
    for word in ("svg", "png", "jpeg", "gif", "webp", "avif"):
        assert word in line, line
    # The form, in both spellings the reader accepts.
    assert "![" in line and "file://" in line
    # The ceilings, read off the very constants the reader enforces — the numbers in the
    # claim and the numbers at the gate cannot drift, because they are the same objects.
    assert str(MAX_ANSWER_IMAGES) in line
    assert f"{MAX_ANSWER_IMAGE_BYTES // (1024 * 1024)} MB" in line
    assert f"{MAX_ANSWER_IMAGE_TOTAL_BYTES // (1024 * 1024)} MB" in line
    # The two honesty halves: where a file may live, and what happens when a reference
    # fails — a sentence, never silence.
    assert "working directory" in line
    assert "never silently" in line or "never left silent" in line


async def test_the_line_names_the_motion_the_window_can_paint(bus: EventBus) -> None:
    # ADR-197: the person asked for "animated svg and gif in the conversation". The door was
    # already standing — the sniffer takes GIF89a and SVG, the bytes ride to the window
    # base64-untouched, and ResultPicture paints both types through an ``<img>`` the sandbox
    # runs motion in — but NOTHING in the request ever told the model motion survives, and a
    # model that is not told converts its own output to be safe. This pin is the claim line
    # carrying the mechanism's own fact: no re-encode exists between the file and the paint,
    # so a looping gif and a self-animating .svg arrive moving or not at all, exactly as saved.
    provider = FakeProvider([ContentDelta(text="ok")])
    runtime = make_runtime(provider, bus, answer_pictures=lambda _text: AnswerPictures())
    await runtime.submit("anything")
    await wait_idle(runtime)
    line = picture_lines(provider.last_messages)[0]
    assert "animated" in line, line
    assert "never flattened" in line, line


async def test_a_runtime_that_reads_no_answer_pictures_promises_nothing(bus: EventBus) -> None:
    # The gate, and the zero-movement of every fixture that predates this row — the two
    # ``test_time_note.py`` pins that assert an exact system-message list stay green
    # precisely because of what this pin checks.
    provider = FakeProvider([ContentDelta(text="ok")])
    runtime = make_runtime(provider, bus, time_note_hook=lambda: "CLOCK-LINE-4b7e")
    await runtime.submit("hello")
    await wait_idle(runtime)
    assert picture_lines(provider.last_messages) == []


async def test_a_job_turn_is_not_told_it_can_show_pictures(bus: EventBus) -> None:
    # The claim is false of a scheduled run: its terminal frames carry no pictures
    # (``_terminal_pictures`` answers empty for a job turn), so a job prompt that made it
    # would be a line the mechanism contradicts. Absence pinned, not assumed.
    provider = FakeProvider([ContentDelta(text="briefed")])
    runtime = make_runtime(provider, bus, answer_pictures=lambda _text: AnswerPictures())
    await runtime.submit_job(
        "give the morning brief", job_name="morning brief", job_id="job_1", on_end=lambda _r: None
    )
    await wait_idle(runtime)
    assert picture_lines(provider.last_messages) == []
