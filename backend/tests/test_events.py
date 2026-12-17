"""The wire contract itself: closed payloads, unknown types, forward compatibility."""

from __future__ import annotations

import re
from pathlib import Path
from typing import get_args

import pytest
from pydantic import ValidationError

from maximus.events import (
    EVENT_MODELS,
    AnyCommand,
    DocumentsFileRow,
    DocumentsMap,
    DocumentsMapCommand,
    DocumentsMapNode,
    HealthUpdated,
    HelpOpenCommand,
    HelpOpened,
    HelpRefused,
    HistoryListCommand,
    LlmTestCommand,
    SecurityListCommand,
    TokenDelta,
    TurnCancelCommand,
    TurnCompleted,
    TurnSubmitCommand,
    UnknownEventType,
    VoiceInterruptCommand,
    VoiceStartCommand,
    VoiceStateUpdated,
    VoiceStopCommand,
    VoiceTranscript,
    build_event,
    parse_command,
)
from maximus.store.attachments import MAX_ATTACHMENTS_PER_MESSAGE
from maximus.store.documents import FileStatus


def test_event_carries_sequence_and_timestamp():
    event = build_event("token.delta", TokenDelta(text="hi"), seq=7, turn_id="t_1")
    dumped = event.model_dump(mode="json")

    assert dumped["v"] == 1
    assert dumped["seq"] == 7
    assert dumped["ts"].endswith("Z")
    assert dumped["turn_id"] == "t_1"
    assert dumped["payload"] == {"text": "hi"}


def test_unknown_event_type_is_rejected_at_the_boundary():
    with pytest.raises(UnknownEventType):
        build_event("mystery.event", TokenDelta(text="x"), seq=1)


def test_payload_type_must_match_the_event_type():
    with pytest.raises(TypeError):
        build_event("token.delta", HealthUpdated(state="connected"), seq=1)


def test_payloads_are_closed_and_immutable():
    with pytest.raises(ValidationError):
        TokenDelta(text="x", extra_field="sneaky")  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        TokenDelta(text="x").text = "mutated"


def test_optional_fields_are_omitted_not_nulled():
    dumped = build_event("turn.completed", TurnCompleted(finish_reason="stop"), seq=1).model_dump(
        mode="json"
    )
    # A `None` answers "this build has no such fact" and is left off the wire. An empty tuple
    # answers "this answer pointed at no picture", which is a fact the window needs in order not to
    # read silence as a broken build — so the two picture fields ride as `[]` while the four
    # optional numbers do not ride at all.
    assert dumped["payload"] == {"finish_reason": "stop", "images": [], "picture_problems": []}


def test_command_parsing_accepts_known_shapes():
    # parse_command answers with a union, so each case is narrowed before its field is
    # read. Reaching through the union would also pass if the parser handed back the
    # wrong member with the right field name on it.
    submit = parse_command({"type": "turn.submit", "text": "hello"})
    assert isinstance(submit, TurnSubmitCommand)
    assert submit.text == "hello"

    cancel = parse_command({"type": "turn.cancel", "turn_id": "t_9"})
    assert isinstance(cancel, TurnCancelCommand)
    assert cancel.turn_id == "t_9"

    assert parse_command({"type": "health.refresh"}) is not None


def test_the_probe_is_asked_for_and_cannot_be_configured():
    """ADR-076: a settings panel may ask "is this endpoint reachable", and nothing else.

    The frame that answers *names* the endpoint it reached, which is the whole point of the
    button. That is only safe while the asking side cannot choose the endpoint: a command with a
    URL on it would let a page get this process to dial a server the person never saved, and
    report back what it said. So the shape is asserted here, at the boundary, rather than left
    to the panel's good manners.
    """
    command = parse_command({"type": "llm.test"})
    assert isinstance(command, LlmTestCommand)
    assert set(LlmTestCommand.model_fields) == {"type"}, (
        "a field for a URL, a model or a credential would let a page aim the probe somewhere "
        "this process was never configured to go"
    )

    refused = parse_command({"type": "llm.test", "base_url": "http://127.0.0.1:9001"})
    assert refused is None, "the probe takes no target"


def test_the_vector_database_probe_is_a_command_that_carries_no_target():
    """ADR-076's boundary law, restated for the settings panel's second probe (ADR-196).

    The same reason, unchanged: a host, a port, a collection or a credential on the command
    would let a page get this process to dial a database the person never stored and report
    what it said. The probe can only describe what this process is already configured with —
    which is also why the second probe is honest about measuring the *stored* address.
    """
    command = parse_command({"type": "rag.test"})
    assert command is not None and command.type == "rag.test"
    assert set(type(command).model_fields) == {"type"}, (
        "a field for a host, a port, a collection or a credential would let a page aim the "
        "probe at a database this process was never configured to reach"
    )

    refused = parse_command({"type": "rag.test", "host": "10.0.0.9"})
    assert refused is None, "the probe takes no target"


def test_the_microphone_is_opened_by_a_command_and_not_by_a_setting():
    """Opening a capture device has to be something the user did, in this session.

    A settings patch can arrive from a file on disk, from a restart, or from a client that
    is not the one the user is looking at. This shape can only come from a connected UI, so
    the split is enforced at the protocol boundary and not left to the UI's good manners.
    """
    start = parse_command({"type": "voice.start"})
    assert isinstance(start, VoiceStartCommand)
    assert start.device is None, "no device named means the machine's own first device"

    named = parse_command({"type": "voice.start", "device": "Microphone (NVIDIA Broadcast)"})
    assert isinstance(named, VoiceStartCommand)
    assert named.device == "Microphone (NVIDIA Broadcast)"

    assert isinstance(parse_command({"type": "voice.stop"}), VoiceStopCommand)
    # A device name is a dshow string, and "42" is not one. Rejecting it here is what stops
    # a capture subprocess being spawned with a nonsense argument.
    assert parse_command({"type": "voice.start", "device": 42}) is None


def test_being_quiet_mid_sentence_is_its_own_command_and_not_a_microphone_close():
    """``voice.stop`` takes the capture path down with the voice; this one only stops the voice.

    No fields, and that is the property rather than an omission: exactly one sentence is being
    read aloud, so there is nothing for a client to name. The closed union does the rest — a
    device, a turn or a conversation cannot be smuggled into a request to be quiet, and a typo
    in the type is a dropped message rather than something else being stopped.
    """
    quiet = parse_command({"type": "voice.interrupt"})
    assert isinstance(quiet, VoiceInterruptCommand)
    assert quiet.model_dump() == {"type": "voice.interrupt"}, "one sentence, so nothing to name"

    assert parse_command({"type": "voice.interrupt", "device": "Mic"}) is None
    assert parse_command({"type": "voice.interrupt", "turn_id": "t_1"}) is None
    assert parse_command({"type": "voice.interruptt"}) is None


def test_the_help_is_asked_for_and_not_pointed_at():
    """``help.open`` has no fields, and that is the security property, not an omission.

    The sidecar answers this by handing a file to the operating system. A command carrying a path or
    a URL would put it in the business of opening whatever a client names — on a socket any loopback
    process holding a token can reach. So the shape accepts the request and nothing else: the file
    opened is the one this build ships with, and the only thing the client decides is whether.
    """
    opened = parse_command({"type": "help.open"})
    assert isinstance(opened, HelpOpenCommand)
    assert opened.model_dump() == {"type": "help.open"}, "no path, no url, no target"

    # The closed union does the rest: a client cannot smuggle a destination in as an extra field,
    # and a typo in the type is a dropped message rather than a browser opened somewhere odd.
    assert parse_command({"type": "help.open", "path": "C:/Windows"}) is None
    assert parse_command({"type": "help.openn"}) is None

    # Both answers are on the wire, and neither is a state frame: "the help was handed over" is a
    # moment, and a window that connects later must not be told it just read the help.
    assert build_event("help.opened", HelpOpened(path="C:/x/help/index.html"), seq=1).model_dump(
        mode="json"
    )["payload"] == {"path": "C:/x/help/index.html"}
    assert build_event(
        "help.refused", HelpRefused(reason="no application is associated with HTML files"), seq=2
    ).model_dump(mode="json")["payload"]["reason"]


def test_a_transcript_travels_with_the_recognisers_own_confidence():
    """Confidence is part of the payload because the measured numbers are not reassuring.

    Synthesised speech replayed through this machine's recogniser scored 0.54 to 0.69. A UI
    that rendered a transcript as certain would be claiming more than the tool produced, so
    the number has to reach the UI rather than stay in the log. The other half of the same
    honesty is the shape of an absent score: it is omitted, while a definite ``False`` for
    "was the audio cut off" is sent, because those are different claims.
    """
    dumped = build_event(
        "voice.transcript",
        VoiceTranscript(text="où sont les toilettes", confidence=0.61, language="fr-FR"),
        seq=3,
    ).model_dump(mode="json")
    assert dumped["payload"]["confidence"] == 0.61
    assert dumped["payload"]["language"] == "fr-FR"

    unknown = build_event("voice.transcript", VoiceTranscript(text="bonjour"), seq=4).model_dump(
        mode="json"
    )
    assert "confidence" not in unknown["payload"], "a score the host never gave is absent"
    assert unknown["payload"]["truncated"] is False, "a definite no is still information"

    cut = build_event(
        "voice.transcript", VoiceTranscript(text="une phrase longue", truncated=True), seq=5
    ).model_dump(mode="json")
    assert cut["payload"]["truncated"] is True, "a cut-off utterance must be visible"


def test_a_voice_error_frame_carries_the_reason_it_failed():
    """``error`` alone is not something a user can act on.

    The detail is the code plus ffmpeg's or the host's own words, which is the difference
    between "the microphone is broken" and "no device named Microhone (USB 2.0 Camera)".
    """
    dumped = build_event(
        "voice.state",
        VoiceStateUpdated(
            state="error",
            device="Microphone (USB 2.0 Camera)",
            language="fr-FR",
            detail="no_device: device not found",
        ),
        seq=5,
    ).model_dump(mode="json")
    assert dumped["type"] == "voice.state"
    assert dumped["payload"]["detail"] == "no_device: device not found"
    assert dumped["payload"]["device"] == "Microphone (USB 2.0 Camera)"


def test_command_parsing_rejects_bad_input_without_raising():
    assert parse_command({"type": "not.a.command"}) is None
    assert parse_command({"type": "turn.submit"}) is None  # missing text
    assert parse_command({"type": "turn.submit", "text": ""}) is None  # empty
    assert parse_command({"type": "turn.submit", "text": "hi", "sneaky": 1}) is None
    # A socket frame can decode to anything at all, and the parser must return None rather
    # than raise. The argument is deliberately not a dict — that is the case under test, so
    # the type error is the point and is suppressed rather than hidden by casting.
    assert parse_command("not a dict") is None  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# The other half of the contract, in the other language.
#
# `app/src/lib/protocol.ts` says it mirrors this file one-for-one, and until now the only thing
# enforcing that was the comment saying so. The failure mode is silent in both directions: an
# event this backend sends that the page does not know is dropped by `parseEvent` (a feature that
# works and is never seen), and a command the page sends that this backend does not know returns
# None from `parse_command` (a button that does nothing). Neither fails a test on either side.
# ---------------------------------------------------------------------------

PROTOCOL_TS = Path(__file__).resolve().parents[2] / "app" / "src" / "lib" / "protocol.ts"


def _protocol_source() -> str:
    assert PROTOCOL_TS.is_file(), f"{PROTOCOL_TS} is not where the UI half of the contract lives"
    return PROTOCOL_TS.read_text(encoding="utf-8")


def _backend_command_types() -> set[str]:
    # Read off the discriminator's own Literal rather than a table kept beside it: the union is
    # discriminated on this field, so a member whose type is not a literal could not be resolved
    # at all, and saying so here is cheaper than explaining it later.
    types: set[str] = set()
    for model in get_args(get_args(AnyCommand)[0]):
        annotation = model.model_fields["type"].annotation
        literals = [arg for arg in get_args(annotation) if isinstance(arg, str)]
        assert literals, f"{model.__name__}.type is not a Literal, so the union cannot resolve it"
        types.update(literals)
    return types


def test_the_page_understands_every_event_this_backend_can_send():
    declared = set(
        re.findall(
            r'"([a-z][a-z0-9_]*\.[a-z][a-z0-9_]*)"\s*:',
            _protocol_source()
            .split("export const EVENT_TYPES = Object.keys({", 1)[1]
            .split("} satisfies", 1)[0],
        )
    )
    assert declared == set(EVENT_MODELS), (
        f"only in the page: {sorted(declared - set(EVENT_MODELS))}; "
        f"only in the backend: {sorted(set(EVENT_MODELS) - declared)}"
    )


def test_the_page_sends_no_command_this_backend_would_drop():
    union = _protocol_source().split("export type Command =", 1)[1].split(
        "export const TERMINAL_TYPES", 1
    )[0]
    sent = set(re.findall(r'type:\s*"([a-z][a-z0-9_]*\.[a-z][a-z0-9_]*)"', union))
    backend = _backend_command_types()
    assert sent, "no commands were read out of the page's Command union — the split is wrong"
    assert sent == backend, (
        f"only in the page: {sorted(sent - backend)} (the backend answers None); "
        f"only in the backend: {sorted(backend - sent)} (the page cannot ask for it)"
    )


# The same argument for one number rather than a set of names. The composer's bubble tells a person
# why the box stops where it does, so the number they read off the bubble has to be the number the
# command enforces: a box that accepts more than the field allows is a turn that is refused after it
# was typed, which is the one outcome the limit exists to prevent. Read out of the schema rather
# than restated here, so the test cannot pass by agreeing with itself.
COMPOSER_TSX = Path(__file__).resolve().parents[2] / "app" / "src" / "components" / "Composer.tsx"


def test_the_box_that_types_the_turn_stops_where_the_command_allows():
    source = COMPOSER_TSX.read_text(encoding="utf-8")
    declared = re.search(r"export const MAX_INPUT = ([0-9_]+);", source)
    assert declared is not None, "Composer.tsx no longer declares MAX_INPUT"
    schema = TurnSubmitCommand.model_json_schema()["properties"]["text"]
    assert int(declared[1].replace("_", "")) == schema["maxLength"], (
        f"the box stops at {declared[1]} characters, the command allows {schema['maxLength']}"
    )
    # The other end of the same field: an empty box is refused by the backend, so the page has to
    # grey the button out rather than send a command that fails validation.
    assert schema["minLength"] == 1


def test_the_box_that_attaches_stops_where_the_command_and_the_store_stop():
    """Three copies of one number, joined by nothing but comments until this test.

    The store's cap is the one that matters. A command wider than the store is a message the
    backend half reads: ``resolve`` keeps the first ``MAX_ATTACHMENTS_PER_MESSAGE`` ids and drops
    the rest with a log line, so the person named five files, the model saw four, and nothing on
    screen said which. Read off the schema and the store constant rather than restated here, so the
    test cannot pass by agreeing with itself.
    """
    source = COMPOSER_TSX.read_text(encoding="utf-8")
    declared = re.search(r"export const MAX_ATTACHMENTS = ([0-9_]+);", source)
    assert declared is not None, "Composer.tsx no longer declares MAX_ATTACHMENTS"
    schema = TurnSubmitCommand.model_json_schema()["properties"]["attachments"]
    limit = int(declared[1].replace("_", ""))
    assert limit == schema["maxItems"], (
        f"the box stops at {limit} files, the command allows {schema['maxItems']}"
    )
    assert limit == MAX_ATTACHMENTS_PER_MESSAGE, (
        f"the command allows {schema['maxItems']} ids and the store keeps "
        f"{MAX_ATTACHMENTS_PER_MESSAGE} — the rest are dropped with a log line"
    )


# The same argument again, one number and one side further out. `protocol.ts` says in its own
# comment that these two constants are "Pinned from the backend (`tests/test_events.py`)" — the
# comment was written before the pin existed, which is the worst version of this arrangement:
# the page states a guarantee nothing checks, and the drift it warns about is the drift that
# then happens.
def test_the_history_panel_stops_where_the_history_command_stops():
    """The page's two paging numbers, against the field bounds they name.

    `HistoryPanel.tsx` prints both in a sentence a person reads — "500 is the widest window the
    backend answers, and this panel stops there" — and that sentence stays true only while the `le`
    on `HistoryListCommand.limit` still says 500. Nothing fails on either side when one moves. A
    page that asks for 501 fails validation at the boundary and is answered with a refusal frame
    the panel paints as an empty list, so the "show N more" button stops doing anything; a
    backend that lowers its own ceiling leaves the panel promising a window it can no longer fill.
    Read out of the model's own field bounds and the page's own constants rather than restated
    here, so the test cannot pass by agreeing with itself.
    """
    source = _protocol_source()
    page = re.search(r"export const HISTORY_PAGE = ([0-9_]+);", source)
    ceiling = re.search(r"export const HISTORY_LIMIT_MAX = ([0-9_]+);", source)
    assert page is not None, "protocol.ts no longer declares HISTORY_PAGE"
    assert ceiling is not None, "protocol.ts no longer declares HISTORY_LIMIT_MAX"
    asked = int(page[1].replace("_", ""))
    widest = int(ceiling[1].replace("_", ""))

    # Off the schema and not off `model_fields`: pydantic v2 keeps `ge`/`le` in the field's
    # metadata rather than as attributes, and the schema is also what the socket enforces at the
    # boundary, which is the half that answers 501 with a refusal.
    limit = HistoryListCommand.model_json_schema()["properties"]["limit"]
    assert asked == limit["default"], (
        f"the panel asks for {asked} rows on its first page and a `history.list` with no "
        f"`limit` answers {limit['default']} — the button's own number"
    )
    assert widest == limit["maximum"], (
        f"the panel stops at {widest} and calls it the backend's ceiling; the command "
        f"allows {limit['maximum']}"
    )
    # The page sends `limit` back out of a surface it painted, so the page size has to sit inside
    # the field rather than merely agree with two of its bounds: a `ge` raised above it would make
    # the very first ask a refusal.
    assert limit["minimum"] <= asked <= limit["maximum"], (
        f"the first page asks for {asked}; the field accepts "
        f"[{limit['minimum']}, {limit['maximum']}]"
    )


def test_the_security_panel_stops_where_the_security_command_stops():
    """ADR-194: the same law one drawer further out, with its own two numbers.

    ``SecurityListCommand`` deliberately copies ``HistoryListCommand``'s bounds — one paging
    law, not two — and the security panel prints both numbers the way the history panel prints
    its pair. Read off the model's own field bounds and the page's own constants, so the test
    cannot pass by agreeing with itself.
    """
    source = _protocol_source()
    page = re.search(r"export const SECURITY_PAGE = ([0-9_]+);", source)
    ceiling = re.search(r"export const SECURITY_LIMIT_MAX = ([0-9_]+);", source)
    assert page is not None, "protocol.ts no longer declares SECURITY_PAGE"
    assert ceiling is not None, "protocol.ts no longer declares SECURITY_LIMIT_MAX"
    asked = int(page[1].replace("_", ""))
    widest = int(ceiling[1].replace("_", ""))

    limit = SecurityListCommand.model_json_schema()["properties"]["limit"]
    assert asked == limit["default"], (
        f"the panel asks for {asked} rows on its first page and a `security.list` with no "
        f"`limit` answers {limit['default']} — the button's own number"
    )
    assert widest == limit["maximum"], (
        f"the panel stops at {widest} and calls it the backend's ceiling; the command "
        f"allows {limit['maximum']}"
    )
    assert limit["minimum"] <= asked <= limit["maximum"], (
        f"the first page asks for {asked}; the field accepts "
        f"[{limit['minimum']}, {limit['maximum']}]"
    )


# ADR-162: one verdict about a file, spelled in modules that cannot import each other.
# The docstrings on `DocumentsFileRow` and `DocumentsMapNode` in `events.py` point at this
# test by name — if it ever goes missing, those comments are the lie this pin prevents.
def test_the_panel_and_the_store_agree_on_file_status():
    """The wire Literals and the store's column Literal, read out of all three.

    ``DocumentsFileRow.status`` is what the Documents panel draws as a per-file chip;
    ``DocumentsMapNode.status`` is what the tenth drawer dims a ball by (ADR-170);
    ``FileStatus`` is what ``doc_files.status``'s CHECK constraint accepts at write time.
    They live in modules joined by nothing — ``store/documents.py`` imports ``events``
    for ``now_iso``, so the wire cannot import the store back without a cycle — and nothing
    else keeps the triples equal. Drift one way and the panel carries chip styling for a
    verdict no row can ever produce; drift the other and the database refuses a write with
    a word the wire carried happily, mid-walk. Read out of the three definitions rather
    than restated a fourth time, so the test cannot pass by agreeing with itself — and
    compared as ordered tuples, because an order-only diff means someone retyped the list
    by hand. The map node joined this pin the day its docstring promised it would: three
    spellings of one verdict is one more drift door, and a scan that stops at two is the
    stale-roster failure (166/169) in type-form.
    """
    wire = get_args(DocumentsFileRow.model_fields["status"].annotation)
    geometry = get_args(DocumentsMapNode.model_fields["status"].annotation)
    column = get_args(FileStatus)
    assert wire == column, f"the wire row spells {wire}, the store column accepts {column}"
    assert geometry == column, f"the map node spells {geometry}, the store column accepts {column}"


# ------------------------------------- ADR-174: the ask widens, the receipts ride (the map)


def test_a_map_ask_grows_keywords_and_projection_without_growing_the_union():
    """ADR-174 rode the EXISTING ``documents.map`` type — one read, three parameters.

    A bare ask parses to ``query == ""`` and the layout nobody chose, which since ADR-180
    is ``"galaxies"`` — forgetting the dropdown is still a non-event on this wire (the
    173 sentence, moved: the panel's plain re-ask stays byte-compatible with the command
    the panel itself sends), but the posture it lands in is now the map the person asked
    for, not the 170 economy default. ADR-181 moved the cap's DEFAULT — the person's
    ask, verbatim: "i want he default cap value to be raised from 200 to 1000" — while
    ``ge=1, le=2000`` stands untouched: the raised number is THEIRS, typed into this row,
    and the ceiling that kept the hairball out still refuses at the same place. The
    bounds refuse at the door, in
    ``parse_command``'s None: keywords past the 400-char law (``rag/search.py``'s
    ``MAX_QUERY_CHARS`` restated — a box that accepts more than the field allows is an
    ask refused after it was typed), and a projection name nobody computes.
    """
    bare = parse_command({"type": "documents.map"})
    assert isinstance(bare, DocumentsMapCommand)
    assert (bare.max_nodes, bare.query, bare.layout) == (1000, "", "galaxies")

    asked = parse_command(
        {"type": "documents.map", "query": "lane keeping assist", "layout": "umap"}
    )
    assert isinstance(asked, DocumentsMapCommand)
    assert asked.query == "lane keeping assist" and asked.layout == "umap"

    assert parse_command({"type": "documents.map", "query": "x" * 401}) is None
    assert parse_command({"type": "documents.map", "query": "x" * 400}) is not None
    assert parse_command({"type": "documents.map", "layout": "kde"}) is None


def test_the_map_frame_echoes_the_layout_that_drew_and_carries_the_search_receipt():
    """The frame's three new fields are receipts, and 172's theorem rides the new one.

    ``layout`` says which projection DREW these coordinates (usually the ask, honestly
    ``"pca"`` when a tiny cloud moved it); ``searched`` repeats the keywords; the pair
    ``search_files``/``search_best`` is the ranking's own count and best cosine, omitted
    (not nulled) on a plain map like every optional number on this wire. And
    ``search_best`` carries ``ge=-1, le=1`` for 172's exact reason: the cosine is clamped
    where it is born in ``rag/map.py`` — loosening the validator instead would be the row
    lying to its own count-beside-claim discipline.
    """
    plain = build_event("documents.map", DocumentsMap(nodes=(), points=0), seq=1).model_dump(
        mode="json"
    )
    assert plain["payload"]["layout"] == "pca"
    assert plain["payload"]["searched"] == ""
    assert "search_files" not in plain["payload"] and "search_best" not in plain["payload"], (
        "a plain map answers with no ranking receipt at all — absence, not a null that "
        'the panel would have to distinguish from "the ranking saw zero"'
    )

    searched = DocumentsMap(
        nodes=(),
        points=5,
        layout="umap",
        searched="lane keeping",
        search_files=522,
        search_best=1.0,
    )
    assert searched.search_best == 1.0  # the theorem's edge, allowed
    with pytest.raises(ValidationError):
        DocumentsMap(search_best=1.0000000000000004)  # 172's input_value, refused at the door
    with pytest.raises(ValidationError):
        DocumentsMap(search_best=-1.5)
    with pytest.raises(ValidationError):
        # mypy refusing this line statically is the OTHER half of the pin: the type says
        # "kde" is not a layout, and pydantic must agree at runtime — the ignore marks
        # the deliberate lie this test tells on purpose, same shape as the closed-payload
        # `extra_field="sneaky"` ignore near the top of this file.
        DocumentsMap(layout="kde")  # type: ignore[arg-type]


def test_the_persons_cosine_floor_rides_the_same_read_and_echoes_only_when_it_applied():
    """ADR-178's wire half: one more optional parameter on the ONE `documents.map` read
    (172/174's shape — no new command type, no new frame type), and the frame grows the
    floor's own two receipts.

    ``min_cosine`` carries ``ge=-1, le=1`` because a cosine may not claim a number outside
    the theorem's domain — 172's law, moved to the door the person types through. The
    frame's ``min_cosine`` is an ECHO: it rides only when a floor actually cut (the
    layout-echo law of 174), and ``search_kept`` is how many files cleared it BEFORE the
    cap, so the sentence can tell the floor's cut from the cap's. A bare ask still parses
    to 173/174's exact command — forgetting the box is a non-event on this wire.
    """
    bare = parse_command({"type": "documents.map"})
    assert isinstance(bare, DocumentsMapCommand)
    assert bare.min_cosine is None, "no floor typed = the machine chose nothing"

    floored = parse_command({"type": "documents.map", "query": "report", "min_cosine": 0.55})
    assert isinstance(floored, DocumentsMapCommand)
    assert floored.min_cosine == 0.55 and floored.query == "report"

    assert parse_command({"type": "documents.map", "min_cosine": 1.0000000000000004}) is None
    assert parse_command({"type": "documents.map", "min_cosine": -1.5}) is None
    assert parse_command({"type": "documents.map", "min_cosine": -1.0}) is not None
    assert parse_command({"type": "documents.map", "min_cosine": 1.0}) is not None

    plain = build_event("documents.map", DocumentsMap(nodes=(), points=0), seq=1).model_dump(
        mode="json"
    )
    assert "min_cosine" not in plain["payload"] and "search_kept" not in plain["payload"], (
        "a map no floor cut answers with NO floor receipt — absence, not a null the panel "
        "would have to distinguish from 'a floor of zero ran'"
    )

    floored_frame = DocumentsMap(
        nodes=(),
        points=6,
        searched="report",
        search_files=6,
        search_kept=4,
        min_cosine=0.5,
    )
    assert floored_frame.search_kept == 4 and floored_frame.min_cosine == 0.5
    with pytest.raises(ValidationError):
        DocumentsMap(search_kept=-1)
    with pytest.raises(ValidationError):
        DocumentsMap(min_cosine=1.0000000000000004)


def test_every_map_ball_carries_its_distance_and_the_door_refuses_a_negative_one():
    """ADR-176's node field, at the wire door: the colour grade's number rides every ball,
    and its ``ge=0.0`` states the theorem the same way 172's ``le=1.0`` stated that of a
    cosine — ``rag/map.py`` clamps the cosine it subtracts from 1 where it is born, so a
    distance below 0 (the -2.2e-16 a twin file against its own twin query would answer
    unclamped) or above 2 (opposite directions, the far edge) has no honest birth and the
    frame must not carry it. The field has **no default**, and this test pins that too:
    a conversion site that forgets it reddens here, not as a ball silently drawn at the
    gradient's low end forever."""
    node = DocumentsMapNode(
        path="C:/docs/a.md", root="C:/docs", status="indexed", distance=0.5, community=0
    )
    assert node.distance == 0.5
    for edge in (0.0, 2.0):
        assert DocumentsMapNode(
            path="a", root="r", status="indexed", distance=edge, community=0
        ).distance == edge
    with pytest.raises(ValidationError):
        DocumentsMapNode(path="a", root="r", status="indexed", distance=-1e-9, community=0)
    with pytest.raises(ValidationError):
        DocumentsMapNode(path="a", root="r", status="indexed", distance=2.5, community=0)
    # The requiredness is demanded THROUGH model_validate, not the typed call: mypy
    # itself refuses `DocumentsMapNode(path=..., root=..., status=...)` (call-arg), so
    # that form never reaches pydantic's door at runtime. A dict is what the wire
    # actually delivers, so validating one pins the door a conversion site really hits.
    with pytest.raises(ValidationError):
        DocumentsMapNode.model_validate({"path": "a", "root": "r", "status": "indexed"})


# ------------------------------------------ ADR-180: the galaxy map rides the same read


def test_every_star_carries_its_community_and_the_frame_counts_the_galaxies():
    """ADR-180's wire half: one integer per ball — which community it belongs to, ``-1``
    for a field star — and the frame's two corpus-wide receipts, omitted when no partition
    ran.

    ``ge=-1`` states the domain the way 176's ``ge=0`` states the distance's: ``-1`` is
    the only negative this law admits, ``-2`` has no honest birth. Required, no default,
    for the same reason moved whole: a conversion site that forgets it must redden at the
    door, not draw a whole corpus in field-star grey. The pair
    ``community_count``/``noise_count`` is 178's absence-not-null law pointed at the
    corpus: a map whose partition never ran says NOTHING about galaxies, a partitioned
    map says how many there were and how many stars stand outside — ``0`` communities is
    a covered statement, absence is a shrug, and the legend tells those postures apart
    because the wire keeps them apart.
    """
    star = DocumentsMapNode(
        path="C:/docs/a.md", root="C:/docs", status="indexed", distance=0.5, community=-1
    )
    assert star.community == -1, "the field star's id is a first-class value, not an error state"
    assert (
        DocumentsMapNode(
            path="a", root="r", status="indexed", distance=0.0, community=0
        ).community
        == 0
    )
    with pytest.raises(ValidationError):
        DocumentsMapNode(path="a", root="r", status="indexed", distance=0.5, community=-2)
    with pytest.raises(ValidationError):
        # A dict missing ONLY community — the conversion-site forgetful that must redden
        # at pydantic's door, not just at mypy's (typed-call call-arg), same shape as the
        # distance requiredness pin above.
        DocumentsMapNode.model_validate(
            {"path": "a", "root": "r", "status": "indexed", "distance": 0.5}
        )

    plain = build_event("documents.map", DocumentsMap(nodes=(), points=0), seq=1).model_dump(
        mode="json"
    )
    assert "community_count" not in plain["payload"] and "noise_count" not in plain["payload"], (
        "a map whose partition never ran carries NO galaxy receipt — absence, not a null "
        "the panel would have to distinguish from 'the corpus fell into zero galaxies'"
    )
    all_field = DocumentsMap(nodes=(), points=6, community_count=0, noise_count=6)
    assert all_field.community_count == 0, "zero galaxies is a covered answer, not an absence"
    dumped = build_event("documents.map", all_field, seq=1).model_dump(mode="json")
    assert dumped["payload"]["community_count"] == 0
    assert dumped["payload"]["noise_count"] == 6
    with pytest.raises(ValidationError):
        DocumentsMap(community_count=-1)
    with pytest.raises(ValidationError):
        DocumentsMap(noise_count=-1)


def test_the_layouts_the_wire_names_are_the_layouts_the_map_math_draws():
    """The law ``map.py``'s and ``events.py``'s comments both claim — pinned here, so the
    comments cannot outlive their pin.

    ``events`` owns the wire's Literal and ``rag/map.py`` owns a pure-math tuple (that
    module imports nothing from here), which is TWO spellings of one set unless something
    joins them: this test reads both out of the definitions and compares them, so the
    dropdown can never offer a projection the math would answer with a sentence, and the
    math can never grow a layout the frame would refuse to name. The ``rag`` extra is
    optional — numpy arrives with it — so the import door is the same one every other
    rag-tier test walks.
    """
    pytest.importorskip("maximus.rag.map")  # needs numpy; a build without the extra has no math
    import maximus.rag.map as map_math

    command = get_args(DocumentsMapCommand.model_fields["layout"].annotation)
    frame = get_args(DocumentsMap.model_fields["layout"].annotation)
    assert command == frame, f"the ask spells {command}, the frame echoes {frame}"
    assert set(command) == set(map_math.LAYOUTS), (
        f"the wire offers {command}, `rag/map.py` draws {map_math.LAYOUTS} — one list, one truth"
    )
