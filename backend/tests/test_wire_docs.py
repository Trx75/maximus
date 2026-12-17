"""The wire tables in ``docs/ARCHITECTURE.md`` have to name every type on the wire.

Section 3 of the architecture document is the contract a client is written against, and it is
hand-maintained. A row that goes missing is not a cosmetic problem: the table is the only place
a reader can learn that a frame exists, what it carries, and whether a reconnect is handed it,
so a type with no row is a feature the documentation denies. Measured on 2026-11-02, the tables
were missing **eleven** event rows and **twelve** command rows — including ``session.gap``,
``command.failed`` and every ``mcp.*`` command — and nothing in the suite noticed, because every
other test checks the code against the code.

These tests check the document against the registries the server itself builds from: the
``EVENT_MODELS`` table in :mod:`maximus.events` and the ``AnyCommand`` union. They deliberately
check *names only*. Payload field lists are prose with nested shapes, optional markers and
deliberate elisions ("the same payload ``session.hello`` carries"), and a checker strict enough
to pin those would spend its life being loosened whenever a sentence improved. The names are the
part that must not drift: a type on the wire with no row is a hole, and a row for a type that is
no longer sent is a lie.
"""

from __future__ import annotations

import re
import typing
from pathlib import Path

import pytest

from maximus import events

DOC = Path(__file__).resolve().parents[2] / "docs" / "ARCHITECTURE.md"

#: The two tables, by their headings, in document order.
CLIENT_TO_BACKEND = "### Client → backend"
BACKEND_TO_CLIENT = "### Backend → client"

#: A table row whose first cell is one or more backticked type names. ``voice.start`` and
#: ``voice.stop`` share a row because they share a payload and a paragraph, so the cell may hold
#: more than one name; anything else in the cell (prose, a payload) is not a type name.
ROW = re.compile(r"^\|\s*((?:`[a-z][a-z0-9_.]*`\s*/?\s*)+)\|", re.M)
NAME = re.compile(r"`([a-z][a-z0-9_.]*)`")


def _section(start: str, end: str) -> str:
    """The text between two headings, so a name mentioned in the rules is not counted as a row."""
    text = DOC.read_text(encoding="utf-8")
    head = text.index(start)
    tail = text.index(end, head)
    return text[head:tail]


def _row_names(start: str, end: str) -> set[str]:
    names: set[str] = set()
    for cell in ROW.findall(_section(start, end)):
        names.update(NAME.findall(cell))
    return names


@pytest.fixture(scope="module")
def doc_tables() -> tuple[set[str], set[str]]:
    return (
        _row_names(CLIENT_TO_BACKEND, BACKEND_TO_CLIENT),
        _row_names(BACKEND_TO_CLIENT, "Rules:"),
    )


def command_wire_names() -> set[str]:
    """Every command type a client may send, read off the discriminated union itself.

    The wire name is the ``type`` literal, not the class name: ``McpAddCommand`` arrives as
    ``mcp.add``. Both spellings exist in the models — some declare a default, some only the
    ``Literal`` — so the literal's own arguments are the reliable source.
    """
    inner = typing.get_args(events.AnyCommand)
    if len(inner) == 2 and not hasattr(inner[0], "model_fields"):
        inner = typing.get_args(inner[0])  # Annotated[union, Field(discriminator="type")]
    names: set[str] = set()
    for model in inner:
        field = model.model_fields.get("type")
        if field is None:
            continue
        literals = typing.get_args(field.annotation)
        if literals:
            names.add(str(literals[0]))
        elif field.default is not None and str(field.default) != "PydanticUndefined":
            names.add(str(field.default))
    return names


def test_every_event_type_has_a_row(doc_tables: tuple[set[str], set[str]]) -> None:
    _, event_rows = doc_tables
    missing = sorted(set(events.EVENT_MODELS) - event_rows)
    assert not missing, (
        f"docs/ARCHITECTURE.md §3 has no backend→client row for: {missing}. The frame is sent by "
        "this build; a reader cannot find out it exists, what it carries, or whether a reconnect "
        "receives it."
    )


def test_every_command_type_has_a_row(doc_tables: tuple[set[str], set[str]]) -> None:
    command_rows, _ = doc_tables
    missing = sorted(command_wire_names() - command_rows)
    assert not missing, (
        f"docs/ARCHITECTURE.md §3 has no client→backend row for: {missing}. The server accepts "
        "these; the table is where a client author learns the payload and the refusal that comes "
        "back."
    )


def test_no_row_names_a_type_this_build_does_not_send(
    doc_tables: tuple[set[str], set[str]]
) -> None:
    """The other direction: a row for a type that is no longer on the wire is a stale promise."""
    _, event_rows = doc_tables
    stale_events = sorted(event_rows - set(events.EVENT_MODELS) - command_wire_names())
    assert not stale_events, (
        f"docs/ARCHITECTURE.md lists backend→client rows for types no event model declares: "
        f"{stale_events}"
    )
