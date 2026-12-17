"""IPC surface: the token/ticket handshake and a full streamed turn over WebSocket."""

from __future__ import annotations

import json
import os
import sys
import threading
import time
from collections.abc import Callable, Iterable
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from maximus.__main__ import _mcp_surface
from maximus.agent.runtime import (
    DEFAULT_SYSTEM_PROMPT,
    INTERRUPTED_MARKER,
    TurnRecord,
    TurnRuntime,
)
from maximus.agent.tools import ToolCallRecord, ToolRunner
from maximus.config import (
    DEFAULT_CLASSIFICATION,
    AppConfig,
    DelegationConfig,
    DreamConfig,
    JobsConfig,
    RagConfig,
    ShellConfig,
    VoiceConfig,
    load_config,
)
from maximus.delegation import DelegationService
from maximus.dream import DreamPipeline, DreamScheduler
from maximus.events import (
    EVERY_MAX,
    PROTOCOL_VERSION,
    ConversationTranscript,
    McpSurface,
    MemorySurface,
    SkillSearchResult,
    StatusPhase,
    TokenDelta,
    VoiceTranscript,
    now_iso,
)
from maximus.jobs.queue import QueueEngine
from maximus.jobs.scheduler import JobScheduler
from maximus.llm.types import (
    ContentDelta,
    GenerationParams,
    ReasoningDelta,
    StreamEnd,
    StreamEvent,
    ToolCall,
    ToolCallReady,
    Usage,
)
from maximus.mcp.catalog import RegistryCatalog
from maximus.mcp.client import McpHub
from maximus.mcp.discovery import DiscoveryReport, ServerSpec
from maximus.mcp.limits import ServerLimits
from maximus.mcp.own import McpServerStore, OwnServer
from maximus.mcp.registry import ToolRegistry
from maximus.mcp.stack import ToolStack

# ``Decision`` here is the ledger's — allow / deny / allow_session — which is the vocabulary an
# ``approval.decide`` command carries. The policy's same-named type (allow / confirm / deny) is
# what the backend decides *before* asking, and the two must not be confused in a test that is
# answering a card.
from maximus.permissions.approvals import ApprovalLedger, Decision
from maximus.permissions.policy import Policy
from maximus.rag import service as rag_service
from maximus.rag.index import IndexReport
from maximus.rag.qdrant import RagAvailability
from maximus.rag.service import DocumentsService
from maximus.server.app import create_app
from maximus.server.bus import EventBus
from maximus.settings import SettingsService, fold_overlay, generation_params, overlay_patch
from maximus.shell.service import ShellService
from maximus.skills import SkillsService, SkillStore
from maximus.skills.downloads import SkillFetcher
from maximus.store.attachments import AttachmentStore
from maximus.store.conversations import ConversationStore
from maximus.store.db import connect, migrate
from maximus.store.documents import DocumentsStore
from maximus.store.dream import DreamStore
from maximus.store.jobs import JobStore
from maximus.store.memory import Actor, FactKind, FactOrigin, MemoryStore
from maximus.store.queue import QueueStore
from maximus.store.security import SecurityStore
from maximus.voice.availability import VoiceAvailability
from maximus.voice.pipeline import VoicePipeline
from tests.conftest import FAKE_MODEL, FakeProvider, collect, types_of
from tests.test_skills_service import StubFetcher, fetched_from

TOKEN = "0" * 64  # test-only constant; real tokens come from secrets.token_hex(32)

#: What this machine's probe answers, written out once so the socket tests assert on the
#: values the UI would really receive. They are measurements, not placeholders: the second
#: device is a virtual one, and the language comes from the only recogniser registered.
DEVICE = "Microphone (USB 2.0 Camera)"
OTHER = "Microphone (NVIDIA Broadcast)"
MEASURED_MACHINE = VoiceAvailability(
    shell=r"C:\Windows\System32\WindowsPowerShell\v1.0\powershell.exe",
    ffmpeg=r"C:\Program Files (x86)\ffmpeg\bin\ffmpeg.exe",
    devices=(DEVICE, OTHER),
    voices=("Microsoft Hortense Desktop", "Microsoft Zira Desktop"),
    default_voice="Microsoft Hortense Desktop",
    asr_language="fr-FR",
    asr_recognizer="MS-1036-80-DESK",
)


class StoppingShell(ShellService):
    """A shell surface that records being asked to stop, and runs no ``taskkill``.

    Subclassed rather than duck-typed on purpose: ``create_app`` takes a ``ShellService``, and
    the type check is part of the point — this has to stay a stand-in the real signature
    accepts. What is under test here is the *wiring* (does closing a conversation ask the shell
    to stop), not the kill itself, which ``tests/test_shell.py`` measures against a real
    PowerShell.
    """

    def __init__(self, config: ShellConfig, *, data_dir: Path) -> None:
        super().__init__(config, data_dir=data_dir)
        self.reasons: list[str] = []

    def stop_running(self, reason: str) -> int:
        self.reasons.append(reason)
        return 1


def build_client(
    provider: FakeProvider,
    load_transcript: Callable[[], ConversationTranscript] | None = None,
    conversations: ConversationStore | None = None,
    *,
    shell: ShellService | None = None,
    tools: ToolStack | None = None,
    memory: MemoryStore | None = None,
    exports_dir: Path | None = None,
    replay_size: int = 256,
    on_turn_record: Callable[[TurnRecord], None] | None = None,
    delegation: DelegationService | None = None,
    security: SecurityStore | None = None,
) -> tuple[TestClient, EventBus]:
    """The socket harness. ``on_turn_record`` is off by default and load-bearing when set.

    Most of these tests assert on frames, and a turn answered over a socket reaching the store
    would only add rows they have to account for. The tests that ask where an exchange was filed
    pass the store's own ``record_turn``, which is exactly how ``__main__`` wires the process —
    without it, "the row landed in conversation X" is a claim nothing in the harness can make.
    """
    bus = EventBus(replay_size=replay_size)
    runtime = TurnRuntime(
        provider, bus, health_interval_s=0.05, on_turn_record=on_turn_record
    )
    app = create_app(
        runtime=runtime,
        bus=bus,
        provider=provider,
        token=TOKEN,
        capabilities=("chat.stream",),
        load_transcript=load_transcript,
        conversations=conversations,
        shell=shell,
        tools=tools,
        memory=memory,
        exports_dir=exports_dir,
        delegation=delegation,
        security=security,
    )
    return TestClient(app), bus


def build_settings_client(
    provider: FakeProvider, tmp_path: Path, *, config_body: str | None = None
) -> tuple[TestClient, SettingsService]:
    """A client whose app and settings service share one runtime.

    Sharing matters: the point of these tests is that a patch arriving on the socket is
    adopted by the process that answers turns, so the service under test has to be the one
    holding that runtime — a second service over a second runtime would prove nothing.

    ``config_body`` is for the tests that need a written config rather than the defaults —
    a written state is the only honest way to name the side of a switch that the shipped
    default now sits on the other side of (ADR-197's fixture law).
    """
    config_file = tmp_path / "absent.toml"
    if config_body is not None:
        config_file.write_text(config_body, encoding="utf-8")
    config = load_config(config_file, env={})
    bus = EventBus(replay_size=256)
    runtime = TurnRuntime(
        provider,
        bus,
        params=generation_params(config.llm),
        system_prompt=config.system_prompt,
        health_interval_s=config.server.health_interval_s,
    )
    service = SettingsService(config, runtime, overlay_path=tmp_path / "settings.json")
    app = create_app(
        runtime=runtime,
        bus=bus,
        provider=provider,
        token=TOKEN,
        capabilities=("chat.stream", "settings"),
        settings=service,
    )
    return TestClient(app), service


def open_socket(client: TestClient) -> Any:
    """Exchange a ticket and hand back an unopened socket context."""
    ticket = client.post("/api/session", headers={"Authorization": f"Bearer {TOKEN}"}).json()[
        "ticket"
    ]
    return client.websocket_connect(f"/ws?ticket={ticket}")


def store_at(tmp_path: Path) -> ConversationStore:
    """A real store on a real file: the socket test is about the path, not a mock."""
    conn = connect(tmp_path / "maximus.db")
    migrate(conn)
    return ConversationStore(conn)


def journal_at(tmp_path: Path) -> DreamStore:
    """The same file, read the way the dream sweep reads it.

    A second connection rather than the store's own: the sweep runs on a process that opens the
    database itself, and a test that reached through a private attribute would not be testing
    that committed rows are what the next night's job sees.
    """
    conn = connect(tmp_path / "maximus.db")
    migrate(conn)
    return DreamStore(conn)


def ticket_for(client: TestClient) -> str:
    issued: str = client.post(
        "/api/session", headers={"Authorization": f"Bearer {TOKEN}"}
    ).json()["ticket"]
    return issued


def test_status_endpoint_leaks_nothing_sensitive():
    provider = FakeProvider([])
    client, _ = build_client(provider)
    with client:
        res = client.get("/api/status")
    assert res.status_code == 200
    body = res.json()
    assert body["service"] == "maximus"
    assert "model" not in body and "token" not in body


def test_session_requires_the_token():
    client, _ = build_client(FakeProvider([]))
    with client:
        assert client.post("/api/session").status_code in (401, 403)
        assert (
            client.post("/api/session", headers={"Authorization": "Bearer wrong-token"}).status_code
            == 401
        )
        ok = client.post("/api/session", headers={"Authorization": f"Bearer {TOKEN}"})
        assert ok.status_code == 200
        assert len(ok.json()["ticket"]) >= 24


def test_websocket_without_a_valid_ticket_is_refused():
    client, _ = build_client(FakeProvider([]))
    with (
        client,
        pytest.raises(WebSocketDisconnect),
        client.websocket_connect("/ws?ticket=not-a-real-ticket"),
    ):
        pass


def test_a_ticket_is_single_use():
    client, _ = build_client(FakeProvider([]))
    with client:
        ticket = client.post("/api/session", headers={"Authorization": f"Bearer {TOKEN}"}).json()[
            "ticket"
        ]
        with client.websocket_connect(f"/ws?ticket={ticket}") as ws:
            assert ws.receive_json()["type"] == "session.hello"
        with pytest.raises(WebSocketDisconnect), client.websocket_connect(f"/ws?ticket={ticket}"):
            pass


def test_hello_names_the_process_it_came_from():
    """The id a page uses to tell a reconnect from a relaunch (the bus's own ``launch_id``).

    Two sockets on one backend have to agree on it: a page that dropped and reconnected is not
    looking at a new process, and treating it as one would throw away the approval cards it still
    has to answer. And the id has to be a real one, because an empty field is what a backend older
    than the field sends — which is the case the UI answers with the version instead, and the case
    the bus answers by making no judgement about whose cursor it was given (ADR-130).
    """
    client, _ = build_client(FakeProvider([]))

    def hello() -> dict[str, Any]:
        ticket = client.post(
            "/api/session", headers={"Authorization": f"Bearer {TOKEN}"}
        ).json()["ticket"]
        with client.websocket_connect(f"/ws?ticket={ticket}") as ws:
            frame = ws.receive_json()
            assert frame["type"] == "session.hello"
            payload: dict[str, Any] = frame["payload"]
            return payload

    with client:
        first, second = hello(), hello()
        assert len(first["launch_id"]) >= 8, "an empty id reads as a backend older than the field"
        assert first["launch_id"] == second["launch_id"], "one process, one id"


def test_the_hello_frame_is_a_frame_like_every_other_one() -> None:
    """The hello goes through ``build_event`` now, and the two things that adds are pinned (A12).

    It used to be spelled out by hand on its way to the socket. That made the first frame a
    window ever reads the only frame on this wire that had never been checked against
    ``EVENT_MODELS`` — a hello whose payload drifted would have reached the page unvalidated
    while every later frame was refused for the same drift — and the only frame with no ``ts``
    on it, so a log or a recording could not say when a connection opened. The shape the page
    reads is unchanged in every field it reads; what moved is what the frame is built from.
    """
    client, _ = build_client(FakeProvider([]))
    with client:
        ticket = client.post(
            "/api/session", headers={"Authorization": f"Bearer {TOKEN}"}
        ).json()["ticket"]
        with client.websocket_connect(f"/ws?ticket={ticket}") as ws:
            frame = ws.receive_json()
    assert frame["type"] == "session.hello"
    assert frame["v"] == PROTOCOL_VERSION
    assert isinstance(frame["seq"], int)
    ts = frame.get("ts")
    assert isinstance(ts, str) and ts, "the first frame of a connection carries a time too"


def _hello_payload(client: TestClient) -> dict[str, Any]:
    ticket = client.post(
        "/api/session", headers={"Authorization": f"Bearer {TOKEN}"}
    ).json()["ticket"]
    with client.websocket_connect(f"/ws?ticket={ticket}") as ws:
        frame = ws.receive_json()
        assert frame["type"] == "session.hello"
        payload: dict[str, Any] = frame["payload"]
        return payload


def test_hello_carries_no_delegation_field_when_the_section_is_off() -> None:
    """A disabled `[delegation]` sends no field at all — the contract, pinned (ADR-102).

    The contract is stated three times (`events.py`, the factory's comment at `server/app.py`,
    `DelegationService.status`) and was broken once, at the `create_app` call site, which handed
    over the service whatever the config said. Measured in the real window on 2026-10-30: the
    shipped default state — `[mcp].enabled` true, `[delegation].enabled` false — painted
    *"Delegation is on in this build's configuration, and it started no worker. The reason is on
    the `worker` row above"* in every tool-server panel, naming a row that does not exist,
    because `DelegationConfig.entry` defaults to `"worker"` and the panel draws the *on-but-
    refused* sentence for any frame that arrives unarmed. Absence is the honest paint; this is
    the pin the defect slipped past.
    """
    off = DelegationService(
        DelegationConfig(enabled=False),
        engine_endpoint="http://127.0.0.1:8080",
        engine_name="strata",
    )
    client, _ = build_client(FakeProvider([]), delegation=off)
    with client:
        assert "delegation" not in _hello_payload(client), (
            "a disabled build sends no field — a frame makes the panel claim the capability is on"
        )

    on = DelegationService(
        DelegationConfig(enabled=True),
        engine_endpoint="http://127.0.0.1:8080",
        engine_name="strata",
    )
    client_on, _ = build_client(FakeProvider([]), delegation=on)
    with client_on:
        payload = _hello_payload(client_on)
    assert payload["delegation"]["enabled"] is True
    assert payload["delegation"]["armed"] is False, "nothing was prepared, so nothing armed"


def test_full_turn_streams_over_the_socket():
    provider = FakeProvider([ContentDelta(text="Hello "), ContentDelta(text="world")])
    client, _ = build_client(provider)
    received: list[dict[str, Any]] = []

    with client:
        ticket = client.post("/api/session", headers={"Authorization": f"Bearer {TOKEN}"}).json()[
            "ticket"
        ]
        with client.websocket_connect(f"/ws?ticket={ticket}") as ws:
            hello = ws.receive_json()
            assert hello["type"] == "session.hello"
            assert hello["payload"]["model"] == "fake-model-for-tests"
            assert "chat.stream" in hello["payload"]["capabilities"]

            ws.send_json({"type": "turn.submit", "text": "greet me"})

            while True:
                event = ws.receive_json()
                received.append(event)
                if event["type"] in ("turn.completed", "turn.cancelled", "turn.failed"):
                    break

    types = [e["type"] for e in received]
    assert "turn.started" in types
    assert (
        "".join(e["payload"]["text"] for e in received if e["type"] == "token.delta")
        == "Hello world"
    )
    assert types[-1] == "turn.completed"
    assert all(e["type"] != "session.hello" for e in received[1:])


def test_reasoning_reaches_the_socket_only_after_the_window_asks():
    """ADR-087 over a real socket: the channel starts shut, and one command is what opens it.

    Two turns on one connection, because the interesting part is not that the frame exists — it
    is that the same backend, before the command, put nothing on the wire.
    """
    private = "PRIVATE-THOUGHT-DO-NOT-LEAK-8f21c0"
    provider = FakeProvider([ReasoningDelta(text=private), ContentDelta(text="public")])
    client, _ = build_client(provider)

    with client:
        ticket = client.post("/api/session", headers={"Authorization": f"Bearer {TOKEN}"}).json()[
            "ticket"
        ]
        with client.websocket_connect(f"/ws?ticket={ticket}") as ws:
            assert ws.receive_json()["type"] == "session.hello"

            def one_turn() -> list[dict[str, Any]]:
                ws.send_json({"type": "turn.submit", "text": "think out loud"})
                events: list[dict[str, Any]] = []
                while True:
                    event = ws.receive_json()
                    events.append(event)
                    if event["type"] in ("turn.completed", "turn.cancelled", "turn.failed"):
                        return events

            before = one_turn()
            assert "thinking.delta" not in [e["type"] for e in before]
            assert private not in json.dumps(before)

            ws.send_json({"type": "thinking.show", "shown": True})
            after = one_turn()

    deltas = [e["payload"]["text"] for e in after if e["type"] == "thinking.delta"]
    assert deltas == [private]
    assert "".join(e["payload"]["text"] for e in after if e["type"] == "token.delta") == "public"


def test_unrecognised_client_message_does_not_kill_the_socket():
    provider = FakeProvider([ContentDelta(text="still here")])
    client, _ = build_client(provider)

    with client:
        ticket = client.post("/api/session", headers={"Authorization": f"Bearer {TOKEN}"}).json()[
            "ticket"
        ]
        with client.websocket_connect(f"/ws?ticket={ticket}") as ws:
            ws.receive_json()
            ws.send_json({"type": "some.future.command", "payload": {}})
            ws.send_json({"type": "turn.submit", "text": "are you alive?"})

            got_terminal = False
            for _ in range(20):
                event = ws.receive_json()
                if event["type"] == "turn.completed":
                    got_terminal = True
                    break
            assert got_terminal


class FaultyMemory(MemoryStore):
    """A memory layer that raises where a constraint would.

    Subclassed rather than duck-typed for the reason ``StoppingShell`` says: ``create_app`` takes a
    ``MemoryStore``, and what is under test is the socket's behaviour when a real handler raises.
    The signature is the real one on purpose — it is the call ``_answer_memory`` makes, so this file
    says out loud which write the person pressed a button for.
    """

    def remember(
        self,
        *,
        value: str,
        kind: FactKind = "fact",
        origin: FactOrigin,
        subject: str = "",
        predicate: str = "",
        source_message_id: int | None = None,
        confidence: float = 1.0,
        reason: str = "",
        actor: Actor | None = None,
    ) -> Any:
        raise RuntimeError("a constraint this store did not expect")


def open_socket_at(client: TestClient, path: str) -> Any:
    """Open a socket on a path that already carries a query string of its own."""
    ticket = client.post("/api/session", headers={"Authorization": f"Bearer {TOKEN}"}).json()[
        "ticket"
    ]
    joiner = "&" if "?" in path else "?"
    return client.websocket_connect(f"{path}{joiner}ticket={ticket}")


def test_a_service_fault_answers_and_keeps_the_socket(tmp_path: Path) -> None:
    """The backend's bug, answered. It used to be the person's dropped window.

    ``_apply_settings`` has carried the rule since it was written — a bug in the service must not
    drop the socket — and the memory, dream, job and skill branches never picked it up. A store
    raising an ``IntegrityError`` ran out of the read loop, took the write loop and every queued
    command with it, and the only thing on screen was a reconnect.
    """
    provider = FakeProvider([])
    conn = connect(tmp_path / "maximus.db")
    migrate(conn)
    client, _ = build_client(provider, memory=FaultyMemory(conn))

    with client, open_socket_at(client, "/ws") as ws:
        ws.receive_json()
        ws.send_json({"type": "memory.remember", "value": "I live in Delft"})

        failure = read_until(ws, "command.failed")
        assert failure["payload"]["command"] == "memory.remember"
        # A sentence, not a traceback: the exception's text and the stack behind it belong to
        # the log, and a page that showed them would be shown a path on this machine.
        assert "faulted" in failure["payload"]["reason"]
        assert "constraint" not in failure["payload"]["reason"]

        # And the socket is still a socket: the next command is answered normally.
        ws.send_json({"type": "memory.list", "query": ""})
        read_until(ws, "memory.state", forbid="command.failed")


def test_a_frame_that_is_not_json_is_answered_and_the_socket_survives():
    """One client's malformed frame is not a reason to end a session that may be mid-turn."""
    provider = FakeProvider([])
    client, _ = build_client(provider)

    with client, open_socket_at(client, "/ws") as ws:
        ws.receive_json()
        ws.send_text("this was never going to parse")

        failure = read_until(ws, "command.failed")
        assert failure["payload"]["command"] == "<frame>"
        assert "not JSON" in failure["payload"]["reason"]

        ws.send_json({"type": "health.refresh"})
        read_until(ws, "health.updated")


def test_a_binary_frame_is_answered_and_not_treated_as_a_disconnect():
    """``receive_json`` raised ``KeyError`` on a bytes frame, and that ended the session."""
    provider = FakeProvider([])
    client, _ = build_client(provider)

    with client, open_socket_at(client, "/ws") as ws:
        ws.receive_json()
        ws.send_bytes(b"\x00\x01not a command")

        failure = read_until(ws, "command.failed")
        assert "not a text message" in failure["payload"]["reason"]

        ws.send_json({"type": "health.refresh"})
        read_until(ws, "health.updated")


def test_a_command_this_backend_refuses_is_answered_rather_than_dropped():
    """A known type with a field this backend will not take is a button someone pressed.

    The contract has always answered an *unknown* type by ignoring it — a newer page against an
    older backend must not meet a wall of refusals — and that rule used to cover this case too,
    because both arrive as one ``ValidationError``. The panel that sent the frame waits for a reply
    that will never come.
    """
    provider = FakeProvider([])
    client, _ = build_client(provider)

    with client, open_socket_at(client, "/ws") as ws:
        ws.receive_json()
        ws.send_json({"type": "turn.submit", "text": "x" * 40_000})

        failure = read_until(ws, "command.failed")
        assert failure["payload"]["command"] == "turn.submit"
        reason = failure["payload"]["reason"]
        # The field and the bound, so the panel can say which box was too long rather than
        # "something was wrong with your message".
        assert reason.startswith("text")
        assert "32000" in reason


def test_an_unknown_command_type_is_still_ignored_in_silence():
    """The other half of the rule above, pinned so the fix cannot swallow it."""
    provider = FakeProvider([])
    client, bus = build_client(provider)

    with client, open_socket_at(client, "/ws") as ws:
        ws.receive_json()
        ws.send_json({"type": "some.future.command", "payload": {}})
        ws.send_json({"type": "health.refresh"})

        # The unknown frame produced no answer of its own: the only fault-shaped frame on this
        # socket would be the refusal this fix is careful *not* to send.
        read_until(ws, "health.updated", forbid="command.failed")
        assert bus.subscriber_count == 1


def test_a_fault_inside_a_spawned_command_reaches_the_page(
    monkeypatch: pytest.MonkeyPatch,
):
    """A task nobody awaits is a fault nobody sees, unless the done callback says otherwise.

    ``help.open`` leaves the read loop for a thread, which is the right thing to do and also the
    reason its failure used to vanish: asyncio prints an unretrieved task exception to the log and
    the click is followed by nothing at all.
    """
    from maximus import helppages

    def boom() -> Path:
        raise RuntimeError("the help directory could not be read")

    monkeypatch.setattr(helppages, "index_page", boom)
    provider = FakeProvider([])
    client, _ = build_client(provider)

    with client, open_socket_at(client, "/ws") as ws:
        ws.receive_json()
        ws.send_json({"type": "help.open"})

        failure = read_until(ws, "command.failed")
        assert failure["payload"]["command"] == "help.open"
        assert "faulted" in failure["payload"]["reason"]


def test_the_bus_refuses_to_hold_a_server_list_frame() -> None:
    """``mcp.servers`` is a snapshot of a file, and all three call sites say ``replay=True``.

    That combination is the reason the set exists rather than a convention at the call sites. A
    window that reconnects after someone switched a server off would be handed the list from
    before the change, painted over the current one its hello just carried — and that panel is
    the one the person then clicks, on the picture rather than on the file.
    """
    bus = EventBus(replay_size=8)
    bus.publish("mcp.servers", McpSurface(path="mcp_servers.json"), replay=True)
    assert "mcp.servers" not in types_of(collect(bus))


def test_a_reconnect_behind_the_replay_buffer_is_told_what_it_lost():
    """The hole is real, so the wire says so.

    A cursor older than the oldest buffered frame cannot be honoured by anything, and a page handed
    the frames that *are* still held reads them as the whole story: a streamed answer with its
    middle missing and nothing on screen saying a middle existed.
    """
    provider = FakeProvider([])
    client, bus = build_client(provider, replay_size=4)

    with client:
        with open_socket_at(client, "/ws") as ws:
            hello = ws.receive_json()
            assert hello["type"] == "session.hello"
            cursor = hello["seq"]
            for _ in range(10):
                bus.publish("status.phase", StatusPhase(phase="thinking"))
        # Reconnect from that cursor, into a buffer that now holds only the last four frames.
        with open_socket_at(client, f"/ws?resume_from={cursor}") as ws:
            assert ws.receive_json()["type"] == "session.hello"
            gap = ws.receive_json()
            assert gap["type"] == "session.gap"
            assert gap["payload"]["resume_from"] == cursor
            assert gap["payload"]["missing"] > 0
            assert gap["payload"]["oldest_seq"] > cursor + 1
            # The frame is stamped with the bus cursor, like ``session.hello``, so it sits *above*
            # the replay it introduces rather than reading as a frame the page has already seen.
            assert gap["seq"] >= bus.last_seq
            replayed = [ws.receive_json() for _ in range(4)]
            assert all(frame["seq"] >= gap["payload"]["oldest_seq"] for frame in replayed)


def test_a_reconnect_the_buffer_still_covers_gets_no_gap_frame():
    """The other half: a cursor the buffer still holds must not be told it lost anything."""
    provider = FakeProvider([])
    client, bus = build_client(provider, replay_size=64)

    with client:
        with open_socket_at(client, "/ws") as ws:
            cursor = ws.receive_json()["seq"]
            for _ in range(3):
                bus.publish("status.phase", StatusPhase(phase="thinking"))
        with open_socket_at(client, f"/ws?resume_from={cursor}") as ws:
            assert ws.receive_json()["type"] == "session.hello"
            for _ in range(3):
                read_until(ws, "status.phase", forbid="session.gap")


def test_disconnect_releases_the_bus_subscription():
    """A dropped socket must not leave a handler or a subscriber behind."""
    import time

    provider = FakeProvider([ContentDelta(text="x")], delay_s=0.02)
    client, bus = build_client(provider)

    with client:
        ticket = client.post("/api/session", headers={"Authorization": f"Bearer {TOKEN}"}).json()[
            "ticket"
        ]
        with client.websocket_connect(f"/ws?ticket={ticket}") as ws:
            ws.receive_json()
            ws.send_json({"type": "turn.submit", "text": "hi"})
            ws.receive_json()
        deadline = time.monotonic() + 2.0
        while bus.subscriber_count > 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert bus.subscriber_count == 0, "websocket handler leaked its subscription"


def test_reconnect_replays_events_the_client_missed():
    provider = FakeProvider([ContentDelta(text="first answer")])
    client, _bus = build_client(provider)

    with client:

        def ticket() -> str:
            # .json() hands back Any, so the field this helper depends on is pinned by an
            # annotation instead of flowing through untyped.
            issued: str = client.post(
                "/api/session", headers={"Authorization": f"Bearer {TOKEN}"}
            ).json()["ticket"]
            return issued

        with client.websocket_connect(f"/ws?ticket={ticket()}") as ws:
            ws.receive_json()
            ws.send_json({"type": "turn.submit", "text": "hello"})
            for _ in range(20):
                if ws.receive_json()["type"] == "turn.completed":
                    break

        # A new socket that says "I saw up to seq 0" gets the whole turn back.
        with client.websocket_connect(f"/ws?ticket={ticket()}&resume_from=0") as ws:
            replayed = []
            for _ in range(20):
                event = ws.receive_json()
                replayed.append(event)
                if event["type"] == "turn.completed":
                    break
            assert any(e["type"] == "turn.completed" for e in replayed), replayed
            assert any(e["type"] == "token.delta" for e in replayed)


# ------------------------------------------------------------------ stored conversation


def test_a_stored_conversation_is_painted_on_connect(tmp_path):
    store = store_at(tmp_path)
    store.record_turn(
        TurnRecord(turn_id="t_a", user_text="capital of France?", assistant_text="Paris",
                   outcome="complete", finish_reason="stop", model="qwen-test")
    )
    store.record_turn(
        TurnRecord(turn_id="t_b", user_text="tell me a story", assistant_text="Once upon",
                   outcome="cancelled", finish_reason="cancelled")
    )

    client, _ = build_client(FakeProvider([]), load_transcript=store.transcript_payload)
    with client, client.websocket_connect(f"/ws?ticket={ticket_for(client)}") as ws:
        hello = ws.receive_json()
        assert hello["type"] == "session.hello"
        frame = ws.receive_json()

    assert frame["type"] == "conversation.transcript"
    # The cursor, not a new event: the log is per-connection state and must not consume a
    # sequence number the replay machinery would later hand out.
    assert frame["seq"] == hello["seq"]
    rows = frame["payload"]["messages"]
    assert [(r["role"], r["text"], r["state"]) for r in rows] == [
        ("user", "capital of France?", "complete"),
        ("assistant", "Paris", "complete"),
        ("user", "tell me a story", "complete"),
        ("assistant", "Once upon", "cancelled"),
    ]
    assert rows[1]["model"] == "qwen-test"
    assert frame["payload"]["truncated"] is False


def test_the_transcript_never_carries_the_model_facing_marker(tmp_path):
    """The UI gets `state`; the INTERRUPTED_MARKER belongs to the prompt, not to the copy."""
    store = store_at(tmp_path)
    store.record_turn(
        TurnRecord(turn_id="t_c", user_text="go on", assistant_text="half a sentence",
                   outcome="cancelled", finish_reason="cancelled")
    )
    client, _ = build_client(FakeProvider([]), load_transcript=store.transcript_payload)
    with client, client.websocket_connect(f"/ws?ticket={ticket_for(client)}") as ws:
        ws.receive_json()
        frame = ws.receive_json()

    assert INTERRUPTED_MARKER not in str(frame)


def test_an_empty_store_sends_no_transcript_frame(tmp_path):
    """No log means no frame — the UI's empty state, not an empty payload to interpret."""
    store = store_at(tmp_path)
    provider = FakeProvider([ContentDelta(text="hi")])
    client, _ = build_client(provider, load_transcript=store.transcript_payload)
    with client, client.websocket_connect(f"/ws?ticket={ticket_for(client)}") as ws:
        assert ws.receive_json()["type"] == "session.hello"
        ws.send_json({"type": "turn.submit", "text": "hi"})
        seen: list[str] = []
        while True:
            event = ws.receive_json()
            seen.append(event["type"])
            if event["type"] == "turn.started":
                break
        # The claim is "no transcript frame", not "turn.started is next": the health loop
        # publishes on its own schedule and may legitimately arrive first.
        assert "conversation.transcript" not in seen, seen


def test_the_transcript_is_connection_state_and_survives_a_reconnect(tmp_path):
    store = store_at(tmp_path)
    store.record_turn(
        TurnRecord(turn_id="t_d", user_text="earlier", assistant_text="older answer",
                   outcome="complete")
    )
    provider = FakeProvider([ContentDelta(text="fresh answer")])
    client, _ = build_client(provider, load_transcript=store.transcript_payload)

    with client:
        with client.websocket_connect(f"/ws?ticket={ticket_for(client)}") as ws:
            ws.receive_json()
            ws.send_json({"type": "turn.submit", "text": "hello"})
            while ws.receive_json()["type"] != "turn.completed":
                pass

        # A reconnect that lost everything: hello, the stored log, then the replayed turn.
        with client.websocket_connect(f"/ws?ticket={ticket_for(client)}&resume_from=0") as ws:
            hello = ws.receive_json()
            transcript = ws.receive_json()
            assert transcript["type"] == "conversation.transcript"
            assert transcript["seq"] == hello["seq"]

            replayed = []
            while True:
                event = ws.receive_json()
                replayed.append(event)
                if event["type"] == "turn.completed":
                    break
            assert [e["seq"] for e in replayed] == sorted(e["seq"] for e in replayed)
            assert all(e["type"] != "conversation.transcript" for e in replayed), (
                "the log was replayed as if it were a bus event"
            )


# ------------------------------------------------------------- a new conversation over the wire


def test_starting_a_new_conversation_answers_with_the_boundary(tmp_path):
    """The frame the "new conversation" button needs, and the log it must not destroy.

    The UI cannot infer a boundary from the transcript frame: the reducer only paints a
    transcript onto an empty window, so a re-sent log would leave the old exchange on screen.
    The boundary is its own event, carrying what was closed and how much of it was kept.
    """
    store = store_at(tmp_path)
    closed = store.active_conversation_id()
    store.record_turn(
        TurnRecord(turn_id="t_e", user_text="I moved to Rotterdam", assistant_text="noted",
                   outcome="complete")
    )
    store.record_turn(
        TurnRecord(turn_id="t_f", user_text="I cycle every day", assistant_text="good",
                   outcome="complete")
    )
    client, _bus = build_client(
        FakeProvider([]), load_transcript=store.transcript_payload, conversations=store
    )
    with client, open_socket(client) as ws:
        hello = ws.receive_json()
        assert hello["type"] == "session.hello"
        assert ws.receive_json()["type"] == "conversation.transcript"

        ws.send_json({"type": "conversation.new"})
        frame = read_until(ws, "conversation.started")

    payload = frame["payload"]
    # ``exclude_none`` on the way out: a refusal carries ``problem``, and a boundary that went
    # through simply does not have that key.
    assert "problem" not in payload
    assert payload["closed_conversation_id"] == closed
    assert payload["closed_messages"] == 4
    assert payload["conversation_id"] not in (None, closed)
    assert store.active_conversation_id() == payload["conversation_id"]


def test_a_new_conversation_keeps_every_row_it_closed(tmp_path):
    """The closed half is what the dream sweep reads, so it has to still be on disk.

    Asserted through the sweep's own query rather than through a store method, because the
    promise the user was given is "this will be consolidated tonight", not "this row is still
    in a table".
    """
    store = store_at(tmp_path)
    closed = store.active_conversation_id()
    store.record_turn(
        TurnRecord(turn_id="t_g", user_text="I take my coffee black now", assistant_text="noted",
                   outcome="complete")
    )
    client, _bus = build_client(
        FakeProvider([]), load_transcript=store.transcript_payload, conversations=store
    )
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.receive_json()
        ws.send_json({"type": "conversation.new"})
        read_until(ws, "conversation.started")

    journal = journal_at(tmp_path)
    rows = journal.messages_after(after_id=0, limit=10)
    assert [(r.conversation_id, r.content) for r in rows] == [
        (closed, "I take my coffee black now"),
        (closed, "noted"),
    ]


def test_a_new_conversation_on_a_build_with_no_store_answers_instead_of_going_silent(tmp_path):
    """A click that did nothing and said nothing is the failure mode this refuses.

    ``build_client`` without a store is the shape a stripped-down build has; the button would
    still be there, so the answer has to name the reason.
    """
    client, _bus = build_client(FakeProvider([]))
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "conversation.new"})
        frame = read_until(ws, "conversation.started")
    assert "no conversation store" in frame["payload"]["problem"]


def test_a_new_conversation_stops_the_running_turn_and_closes_anyway(tmp_path):
    """The button is not greyed out any more, and the invariant it protected still holds.

    The invariant was never "a turn may not be running"; it was "the exchange must be filed
    under the conversation that was current when the turn *finished*". So the turn is stopped
    first and waited for, and only then does the boundary move. What the user sees is one
    answer stopped and one conversation closed, in that order, on one click.
    """
    store = store_at(tmp_path)
    store.record_turn(
        TurnRecord(turn_id="t_e", user_text="I moved to Rotterdam", assistant_text="noted",
                   outcome="complete")
    )
    before = store.active_conversation_id()
    provider = FakeProvider([ContentDelta(text="par"), ContentDelta(text="tial")], delay_s=0.05)
    shell = StoppingShell(ShellConfig(), data_dir=tmp_path)
    client, _bus = build_client(
        provider,
        load_transcript=store.transcript_payload,
        conversations=store,
        shell=shell,
    )
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "turn.submit", "text": "a slow one"})
        read_until(ws, "turn.started")
        ws.send_json({"type": "conversation.new"})

        # The order is the point, and it is not incidental: ``turn.cancelled`` is the end of the
        # old conversation's business, so it has to arrive before the frame that clears the
        # screen. Read in the other order and the reducer would paint a "stopped by you" row
        # into the conversation that was supposed to start empty.
        cancelled = read_until(ws, "turn.cancelled")
        assert cancelled["payload"]["cancelled_by"] == "user"
        frame = read_until(ws, "conversation.started")
        # Read while the socket is the only thing that has ended. Exiting `with client`
        # below runs the shutdown path, which asks the shell to stop as well — a different
        # claim, pinned by `test_closing_the_backend_asks_the_shell_to_stop_with_it`.
        # Asserting on `shell.reasons` after that would be one claim about two handshakes.
        asked = list(shell.reasons)

    payload = frame["payload"]
    assert "problem" not in payload
    assert payload["cancelled_turn"] is True, "the frame says an answer was stopped with it"
    assert payload["closed_conversation_id"] == before
    assert payload["closed_messages"] == 2, "the question and the answer it got"
    assert payload["conversation_id"] not in (None, before)
    assert store.active_conversation_id() == payload["conversation_id"]
    assert asked == ["a new conversation was started"], (
        "a command in flight belongs to the conversation being closed, so it goes with it"
    )


def test_cancelling_a_turn_stops_the_command_it_was_running(tmp_path):
    """Stop stops the machine, not only the text.

    A shell command runs in a worker thread, and cancelling the ``await`` on it reaches neither the
    thread nor the process that thread started. So a Stop pressed on a turn that was running
    ``Remove-Item`` used to stop the answer on screen while the deletion carried on — the same gap
    ``conversation.new`` closed on 2026-10-16, one level down, and the reason
    ``TurnRuntime.cancel``'s own comment points at ``ShellService.stop_running``.
    """
    provider = FakeProvider([ContentDelta(text="par"), ContentDelta(text="tial")], delay_s=0.05)
    shell = StoppingShell(ShellConfig(), data_dir=tmp_path)
    client, _bus = build_client(provider, shell=shell)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "turn.submit", "text": "a slow one"})
        started = read_until(ws, "turn.started")
        ws.send_json({"type": "turn.cancel", "turn_id": started["turn_id"]})
        cancelled = read_until(ws, "turn.cancelled")
        asked = list(shell.reasons)  # before shutdown asks too — see the note above
    assert cancelled["payload"]["cancelled_by"] == "user"
    assert asked == ["the turn was cancelled"], (
        "the turn is over, so whatever it started on this machine goes with it"
    )


def test_cancelling_a_turn_that_is_not_the_running_one_stops_nothing(tmp_path):
    """A stale turn id is not permission to kill what this machine is doing.

    Two windows, one slow: the second one's Stop can arrive after the turn it described ended and
    a new one started. Killing the new turn's command on the strength of the old id would be the
    same bug wearing the opposite face.
    """
    # Slow on purpose: the cancel has to arrive while the turn is still the live one, or the test
    # would pass for the wrong reason (an id that matches nothing because nothing was running).
    provider = FakeProvider([ContentDelta(text="done")], delay_s=0.05)
    shell = StoppingShell(ShellConfig(), data_dir=tmp_path)
    client, _bus = build_client(provider, shell=shell)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "turn.submit", "text": "the live one"})
        started = read_until(ws, "turn.started")
        ws.send_json({"type": "turn.cancel", "turn_id": f"{started['turn_id']}-not-this-one"})
        completed = read_until(ws, "turn.completed")
        asked = list(shell.reasons)  # before shutdown asks too — see the note above
    assert completed["turn_id"] == started["turn_id"], "the live turn was never touched"
    assert asked == [], "no turn-level ask reached the shell at all"


def test_closing_the_backend_asks_the_shell_to_stop_with_it(tmp_path):
    """A window closed over a command in flight does not leave the process tree running.

    The four tests above cover the three turn-level paths, which call `stop_running` themselves.
    Nothing else in the shutdown order did: `runtime.stop()` says in its own docstring that a
    command running on a worker thread is not part of it, so closing the window over a running
    `Remove-Item` left the whole tree alive with no timeout budget left to stop it — the case the
    tree kill in `shell/service.py` exists to prevent. The lifespan asks the shell now, before it
    asks the runtime; this pins that the ask happens, and with the reason the command's own result
    will hand back to the model rather than a bare non-zero exit.
    """
    shell = StoppingShell(ShellConfig(), data_dir=tmp_path)
    client, _bus = build_client(FakeProvider([]), shell=shell)
    with client, open_socket(client) as ws:
        ws.receive_json()
        assert shell.reasons == [], "an open socket asked the shell for nothing"
    assert shell.reasons == ["the backend stopped"], (
        "shutdown stops the shell before the runtime that started it, so a command outlives no one"
    )



def test_a_new_conversation_while_idle_does_not_claim_it_stopped_anything(tmp_path):
    """``cancelled_turn`` is a fact about this click, not a constant on the frame."""
    store = store_at(tmp_path)
    client, _bus = build_client(
        FakeProvider([]), load_transcript=store.transcript_payload, conversations=store
    )
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.receive_json()
        ws.send_json({"type": "conversation.new"})
        frame = read_until(ws, "conversation.started")
    assert frame["payload"]["cancelled_turn"] is False


def test_a_malformed_new_conversation_frame_is_refused_and_the_socket_survives(tmp_path):
    """The command union is ``extra="forbid"``: a frame that invents a field is not a request.

    A client that asked to delete the old conversation must not get one, and must not be able
    to smuggle the intent through as an unknown key.
    """
    store = store_at(tmp_path)
    before = store.active_conversation_id()
    store.record_turn(
        TurnRecord(turn_id="t_i", user_text="something worth keeping", assistant_text="kept",
                   outcome="complete")
    )
    client, _bus = build_client(
        FakeProvider([]), load_transcript=store.transcript_payload, conversations=store
    )
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "conversation.new", "delete_old": True})
        ws.send_json({"type": "conversation.new"})
        frame = read_until(ws, "conversation.started")

    # Had the invented field been honoured, this boundary would be the second one and would
    # carry no ``closed_conversation_id`` at all — an empty conversation is not a boundary.
    assert frame["payload"]["closed_conversation_id"] == before
    assert store.active_conversation_id() != before


def test_the_boundary_is_not_replayed_onto_a_reconnecting_window(tmp_path):
    """``replay=False``: a boundary is a moment, not history.

    A window that reconnects gets the conversation this process is writing to — which after a
    boundary is the new, empty one — and replaying the boundary frame on top of that would tell
    a window to clear a transcript it is correctly showing. The user would watch their history
    disappear on a reconnect.
    """
    store = store_at(tmp_path)
    store.record_turn(
        TurnRecord(turn_id="t_h", user_text="earlier today", assistant_text="an answer",
                   outcome="complete")
    )
    client, _bus = build_client(
        FakeProvider([]), load_transcript=store.transcript_payload, conversations=store
    )
    with client:
        with open_socket(client) as ws:
            ws.receive_json()
            assert ws.receive_json()["type"] == "conversation.transcript"
            ws.send_json({"type": "conversation.new"})
            boundary = read_until(ws, "conversation.started")

        with client.websocket_connect(f"/ws?ticket={ticket_for(client)}&resume_from=0") as ws:
            assert ws.receive_json()["type"] == "session.hello"
            # Everything at or below the boundary's own sequence number is what this window was
            # replayed; the frame above it is live. Reading a fixed few and stopping at the first
            # health frame stops inside that replay, where the boundary would have been.
            seen = drain_replay(ws, boundary["seq"])
            assert "conversation.started" not in seen, seen
            assert "conversation.transcript" not in seen, (
                "the closed conversation was re-sent as if it were the live one"
            )


# ------------------------------------------------------- the conversation history over the wire


def stamp(tmp_path: Path, conversation_id: str, at: str) -> None:
    """Fix one conversation's activity stamp, from a second connection.

    Which conversation a fresh store resumes is decided by ``updated_at DESC, id DESC``, and two
    conversations written in the same millisecond tie on the first key — leaving the winner to a
    random hex id. These tests are about which conversation the *store* refuses to delete, so the
    order has to be a fact the test wrote rather than a coin this machine flips.
    """
    writer = connect(tmp_path / "maximus.db")
    migrate(writer)
    writer.execute(
        "UPDATE conversations SET updated_at = ? WHERE id = ?", (at, conversation_id)
    )
    writer.close()


def history_client(
    tmp_path: Path,
    *,
    exports_dir: Path | None = None,
    store: ConversationStore | None = None,
) -> TestClient:
    """A window over a real store, with an exports directory unless the test wants none.

    The store is on a file rather than in memory because the delete under test reaches the disk: the
    cascade takes rows, and the copy of an attached file is a separate thing that has to go too.

    ``store`` hands in the object the test asserts on. The delete and export tests do not need it —
    they read rows off the disk — but a load moves an append target that lives in one store object's
    memory, and a second store over the same file answers "which conversation is current" by the
    newest stamp instead of by the first one's choice.
    """
    store = store if store is not None else store_at(tmp_path)
    client, _bus = build_client(
        FakeProvider([]),
        load_transcript=store.transcript_payload,
        conversations=store,
        exports_dir=exports_dir,
    )
    return client


def test_the_history_surface_arrives_only_when_asked(tmp_path: Path):
    """The one snapshot with neither half of the usual pair: not in hello, and not replayed.

    Both halves matter. The list grows for the life of the machine, so carrying it into every hello
    would make a window pay for a read it may never look at; and replaying it would show a reconnect
    a list from before whatever another window deleted in the meantime.
    """
    store = store_at(tmp_path)
    store.record_turn(
        TurnRecord(turn_id="t_i", user_text="earlier", assistant_text="an answer",
                   outcome="complete")
    )
    client = history_client(tmp_path, exports_dir=tmp_path / "exports")
    with client:
        with open_socket(client) as ws:
            hello = ws.receive_json()
            assert hello["type"] == "session.hello"
            assert "history" not in str(hello["payload"])
            assert ws.receive_json()["type"] == "conversation.transcript"

            ws.send_json({"type": "history.list"})
            frame = read_until(ws, "history.state")
            mark = frame["seq"]
            assert frame["payload"]["total"] == 1

        with client.websocket_connect(f"/ws?ticket={ticket_for(client)}&resume_from=0") as ws:
            ws.receive_json()
            ws.receive_json()  # the transcript, which *is* handed over unasked
            seen = drain_replay(ws, mark)
            assert "history.state" not in seen, seen


def test_the_history_list_answers_with_the_page_that_was_asked_for(tmp_path: Path):
    store = store_at(tmp_path)
    # Each conversation has something in it: since ADR-192 an empty conversation is not
    # history, and a wire fixture built from bare presses would answer total 0.
    ids = []
    for _ in range(4):
        conversation_id = store.new_conversation()
        store.append(role="user", content="something was said here")
        ids.append(conversation_id)
    # The list orders by activity, and four conversations opened in the same millisecond tie. The
    # stamps are this store's own column, so the test sets them from a second connection rather than
    # reaching into the store's private one — the same reason `journal_at` opens its own.
    writer = connect(tmp_path / "maximus.db")
    migrate(writer)
    for index, conversation_id in enumerate(ids):
        writer.execute(
            "UPDATE conversations SET updated_at = ? WHERE id = ?",
            (f"2026-10-0{index + 1}T00:00:00.000Z", conversation_id),
        )
    writer.close()
    client = history_client(tmp_path, exports_dir=tmp_path / "exports")
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "history.list", "limit": 2, "offset": 2})
        payload = read_until(ws, "history.state")["payload"]

    assert payload["total"] == 4, "the total is the whole list, not the page"
    assert payload["limit"] == 2 and payload["offset"] == 2
    assert [c["id"] for c in payload["conversations"]] == list(reversed(ids))[2:4]
    assert payload["exports_dir"] == str(tmp_path / "exports")
    assert payload["notice"] == "" and payload["problem"] == ""
    assert set(payload["conversations"][0]) == {
        "id", "created_at", "updated_at", "messages", "snippet",
        "attachments", "episodes", "active",
    }


def test_the_live_conversation_is_refused_over_the_socket(tmp_path: Path):
    """The refusal is the store's, whatever the panel drew.

    A page that hid the button is a courtesy. The sentence has to come from the process that owns
    the rows, because a second window — or a page with a stale list — can ask for exactly this id.
    """
    store = store_at(tmp_path)
    store.record_turn(
        TurnRecord(turn_id="t_j", user_text="what is on screen", assistant_text="yes",
                   outcome="complete")
    )
    live = store.active_conversation_id()
    client = history_client(tmp_path, exports_dir=tmp_path / "exports")
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "history.delete", "conversation_id": live})
        payload = read_until(ws, "history.state")["payload"]

    assert "the conversation you are in" in payload["problem"]
    assert store.has_conversation(live) is True
    assert store.count() == 2, "a refused delete takes nothing"


@pytest.mark.parametrize("candidate", ["../../Windows/win.ini", "c_zzzzzzzzzzzzzzzz", "c_1"])
def test_a_history_command_never_hands_a_string_to_the_filesystem(tmp_path: Path, candidate: str):
    store = store_at(tmp_path)
    store.append(role="user", content="something worth keeping")
    live = store.active_conversation_id()
    client = history_client(tmp_path, exports_dir=tmp_path / "exports")
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "history.export", "conversation_id": candidate})
        payload = read_until(ws, "history.state")["payload"]
        ws.send_json({"type": "history.load", "conversation_id": candidate})
        loaded = read_until(ws, "conversation.loaded")["payload"]

    assert "not a conversation id this build wrote" in payload["problem"]
    assert not (tmp_path / "exports").exists(), "a refused export writes nothing at all"
    assert "not a conversation id this build wrote" in loaded["problem"]
    assert loaded["messages"] == [], "a refused load hands the window nothing to paint"
    assert store.active_conversation_id() == live, "and it moves nothing"


def test_a_delete_answers_with_one_frame_naming_what_went(tmp_path: Path):
    """The sentence and the list arrive together, on the page the panel was looking at.

    A separate acknowledgement frame can land for a list the panel stopped showing — a sentence
    about a conversation nobody is looking at is a sentence about nothing. And a delete that reset
    the page would drop a person reading the third page of a long list back to the first.
    """
    store = store_at(tmp_path)
    older = store.active_conversation_id()
    store.record_turn(
        TurnRecord(turn_id="t_k", user_text="erase this one", assistant_text="done",
                   outcome="complete")
    )
    store.new_conversation()
    store.record_turn(
        TurnRecord(turn_id="t_l", user_text="what is on screen", assistant_text="yes",
                   outcome="complete")
    )
    live = store.active_conversation_id()
    stamp(tmp_path, older, "2026-10-20T00:00:00.000Z")
    stamp(tmp_path, live, "2026-10-21T00:00:00.000Z")
    client = history_client(tmp_path, exports_dir=tmp_path / "exports")
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "history.delete", "conversation_id": older, "limit": 1, "offset": 1})
        payload = read_until(ws, "history.state", forbid="command.failed")["payload"]

    assert payload["problem"] == ""
    assert payload["notice"] == "deleted 2 message(s)"
    assert payload["limit"] == 1 and payload["offset"] == 1, "the page the panel was on, not page 1"
    assert payload["total"] == 1
    assert [c["id"] for c in payload["conversations"]] != [older]
    assert store.has_conversation(older) is False


def test_a_delete_reports_a_copy_the_disk_would_not_give_up(tmp_path: Path, monkeypatch):
    """Rows gone and a file left behind is a half-delete, and it is said in ``problem``.

    ``Path.unlink`` is made to raise because a copy open in another program is the ordinary cause,
    and the only portable way to reach the branch. What is under test is that the socket says so.
    """
    conn = connect(tmp_path / "maximus.db")
    migrate(conn)
    files = AttachmentStore(conn, tmp_path / "attachments")
    store = ConversationStore(conn, attachments=files)
    older = store.active_conversation_id()
    store.append(role="user", content="erase this one")
    saved = files.save(conversation_id=older, name="report.pdf", data=b"pdf-bytes")
    live = store.new_conversation()
    stamp(tmp_path, older, "2026-10-20T00:00:00.000Z")
    stamp(tmp_path, live, "2026-10-21T00:00:00.000Z")

    def refuse(self, *args, **kwargs):
        raise PermissionError(13, "the file is in use")

    monkeypatch.setattr(Path, "unlink", refuse)
    client, _bus = build_client(
        FakeProvider([]), conversations=store, exports_dir=tmp_path / "exports"
    )
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "history.delete", "conversation_id": older})
        payload = read_until(ws, "history.state")["payload"]

    assert payload["notice"] == "deleted 1 message(s) and 1 attached file(s)"
    assert payload["problem"].startswith(
        "the rows are gone, but this attached copy could not be removed"
    )
    assert str(Path(saved.path).resolve()) in payload["problem"]
    assert Path(saved.path).exists()


def test_an_export_writes_where_the_backend_said_and_names_the_file(tmp_path: Path):
    """Nothing about a path travels on the wire, and the answer names the file that got written."""
    store = store_at(tmp_path)
    older = store.active_conversation_id()
    store.record_turn(
        TurnRecord(turn_id="t_m", user_text="keep this", assistant_text="noted", outcome="complete")
    )
    store.new_conversation()
    exports = tmp_path / "exports"
    client = history_client(tmp_path, exports_dir=exports)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "history.export", "conversation_id": older})
        payload = read_until(ws, "history.state")["payload"]

    assert payload["problem"] == ""
    written = exports
    assert written.exists(), "the directory is created by the export, not by the operator"
    files = sorted(written.iterdir())
    assert len(files) == 1 and files[0].suffix == ".md"
    assert payload["notice"] == f"wrote 2 message(s) to {files[0]}"
    assert not list(written.glob("*.part")), "a staged write leaves nothing else behind"


def test_an_export_is_refused_when_this_build_has_no_exports_directory(tmp_path: Path):
    store = store_at(tmp_path)
    conversation_id = store.active_conversation_id()
    store.append(role="user", content="keep this")
    client = history_client(tmp_path)  # no exports_dir: the build has nowhere to write
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "history.export", "conversation_id": conversation_id})
        payload = read_until(ws, "history.state")["payload"]

    assert payload["exports_dir"] == ""
    assert payload["problem"] == "this build has no exports directory, so nothing was written"


def test_loading_a_conversation_answers_with_its_rows_and_repaints_the_list(tmp_path: Path):
    """Two frames answer one click, and both of them are needed.

    ``conversation.loaded`` carries the rows because no command asks for a transcript — a window
    cannot go and fetch the conversation it has just been given. ``history.state`` repaints the
    panel for a less obvious reason: adopting a conversation makes it the one being typed into, and
    a row still offering delete would be offering to remove the log under the open window.
    """
    store = store_at(tmp_path)
    older = store.active_conversation_id()
    store.record_turn(
        TurnRecord(turn_id="t_n", user_text="the March thread", assistant_text="where we left it",
                   outcome="complete")
    )
    store.new_conversation()
    store.record_turn(
        TurnRecord(turn_id="t_o", user_text="what is on screen", assistant_text="yes",
                   outcome="complete")
    )
    live = store.active_conversation_id()
    stamp(tmp_path, older, "2026-10-20T00:00:00.000Z")
    stamp(tmp_path, live, "2026-10-21T00:00:00.000Z")

    client = history_client(tmp_path, exports_dir=tmp_path / "exports", store=store)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "history.load", "conversation_id": older, "limit": 2, "offset": 0})
        loaded = read_until(ws, "conversation.loaded", forbid="command.failed")["payload"]
        page = read_until(ws, "history.state", forbid="command.failed")["payload"]

    assert "problem" not in loaded, loaded
    assert loaded["conversation_id"] == older
    assert [m["text"] for m in loaded["messages"]] == ["the March thread", "where we left it"]
    assert loaded["loaded_messages"] == 2
    assert loaded["cancelled_turn"] is False
    assert store.active_conversation_id() == older, "the store moved, not only the window"

    by_id = {row["id"]: row for row in page["conversations"]}
    assert by_id[older]["active"] is True, "the row just adopted must not offer delete"
    assert by_id[live]["active"] is False
    assert (page["limit"], page["offset"]) == (2, 0), "the page the panel was reading"
    assert page["problem"] == "" and "opened" in page["notice"]


def test_a_load_refusal_leaves_the_transcript_where_it_was(tmp_path: Path):
    """A refused load paints nothing and moves nothing — the fake success this socket refuses.

    The conversation being typed into is the ordinary case, and the panel should not have offered
    it; the store refuses it anyway, because a window showing rows it is still appending to is a
    state nothing here can paint.
    """
    store = store_at(tmp_path)
    store.record_turn(
        TurnRecord(turn_id="t_p", user_text="what is on screen", assistant_text="yes",
                   outcome="complete")
    )
    live = store.active_conversation_id()
    client = history_client(tmp_path, exports_dir=tmp_path / "exports", store=store)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "history.load", "conversation_id": live})
        loaded = read_until(ws, "conversation.loaded")["payload"]
        page = read_until(ws, "history.state")["payload"]

    assert loaded["problem"] == "that is the conversation you are already in"
    assert loaded["messages"] == [], "a refusal carries no transcript to paint over the live one"
    assert "conversation_id" not in loaded, "a refusal names no conversation as now live"
    assert page["problem"] == loaded["problem"]
    assert store.active_conversation_id() == live
    assert {row["id"]: row["active"] for row in page["conversations"]} == {live: True}


def test_every_open_window_sees_the_conversation_that_was_loaded(tmp_path: Path):
    """The append target belongs to the store, so a second window has to move with it.

    A window that kept showing its own conversation while a second one typed into it would be the
    multi-window bug this app has closed from the start: two windows, one log.
    """
    store = store_at(tmp_path)
    older = store.active_conversation_id()
    store.append(role="user", content="the March thread")
    store.new_conversation()
    store.append(role="user", content="what is on screen")
    stamp(tmp_path, older, "2026-10-20T00:00:00.000Z")

    client = history_client(tmp_path, exports_dir=tmp_path / "exports", store=store)
    with client, open_socket(client) as first, open_socket(client) as second:
        first.receive_json()
        second.receive_json()
        first.send_json({"type": "history.load", "conversation_id": older})
        mine = read_until(first, "conversation.loaded")["payload"]
        theirs = read_until(second, "conversation.loaded")["payload"]

    assert mine["conversation_id"] == theirs["conversation_id"] == older
    assert [m["text"] for m in theirs["messages"]] == ["the March thread"]


def test_the_conversation_being_loaded_brought_its_own_activity(tmp_path: Path) -> None:
    """ADR-111: opening an older conversation paints what that conversation *did*.

    No command asks for a transcript, so the calls have to ride the frame that moves the append
    target. Left off it, the thread on screen becomes the one thing in the window whose history the
    window cannot show — the words arrive and the work does not.
    """
    store = store_at(tmp_path)
    older = store.active_conversation_id()
    store.record_turn(
        TurnRecord(
            turn_id="t_march",
            user_text="open the page",
            assistant_text="it is open",
            outcome="complete",
            tool_calls=(
                ToolCallRecord(
                    tool="playwright_browser_navigate",
                    server="playwright",
                    effect="read-only",
                    args_summary="url=https://example.com",
                    ok=True,
                    duration_ms=601,
                ),
            ),
        )
    )
    store.new_conversation()
    store.record_turn(
        TurnRecord(turn_id="t_now", user_text="what is on screen", assistant_text="yes",
                   outcome="complete")
    )
    stamp(tmp_path, older, "2026-10-20T00:00:00.000Z")

    client = history_client(tmp_path, exports_dir=tmp_path / "exports", store=store)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "history.load", "conversation_id": older})
        loaded = read_until(ws, "conversation.loaded")["payload"]

    assert [entry["tool"] for entry in loaded["tool_calls"]] == ["playwright_browser_navigate"]
    assert loaded["tool_calls"][0]["turn_id"] == "t_march"
    assert loaded["tool_calls"][0]["duration_ms"] == 601


def test_a_load_stops_a_running_turn_before_the_append_target_moves(tmp_path: Path):
    """The boundary's invariant, applied to the other direction.

    ``_record`` files an exchange under whatever conversation is current when the turn *finishes*.
    So the answer is stopped and waited for, and only then does the target move — which is why the
    stopped exchange lands in the conversation that was left and not in the one being adopted.
    """
    store = store_at(tmp_path)
    older = store.active_conversation_id()
    store.record_turn(
        TurnRecord(turn_id="t_q", user_text="the March thread", assistant_text="where we left it",
                   outcome="complete")
    )
    store.new_conversation()
    store.record_turn(
        TurnRecord(turn_id="t_r", user_text="what is on screen", assistant_text="yes",
                   outcome="complete")
    )
    live = store.active_conversation_id()
    stamp(tmp_path, older, "2026-10-20T00:00:00.000Z")
    stamp(tmp_path, live, "2026-10-21T00:00:00.000Z")

    provider = FakeProvider([ContentDelta(text="par"), ContentDelta(text="tial")], delay_s=0.05)
    shell = StoppingShell(ShellConfig(), data_dir=tmp_path)
    client, _bus = build_client(
        provider,
        load_transcript=store.transcript_payload,
        conversations=store,
        shell=shell,
        exports_dir=tmp_path / "exports",
        on_turn_record=store.record_turn,
    )
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "turn.submit", "text": "a slow one"})
        read_until(ws, "turn.started")
        # An answer already on screen, not one that has not started: a turn cancelled before its
        # first token files no assistant row at all, and the ordering this test is about would have
        # nothing to be about.
        read_until(ws, "token.delta")
        ws.send_json({"type": "history.load", "conversation_id": older})

        cancelled = read_until(ws, "turn.cancelled")
        assert cancelled["payload"]["cancelled_by"] == "user"
        loaded = read_until(ws, "conversation.loaded")["payload"]
        asked = list(shell.reasons)  # before shutdown asks too — see the note above

    assert "problem" not in loaded, loaded
    assert loaded["cancelled_turn"] is True, (
        "an answer was stopped to take the conversation from it"
    )
    assert [m["text"] for m in loaded["messages"]] == ["the March thread", "where we left it"]
    assert store.active_conversation_id() == older
    assert store.message_count(older) == 2, "the adopted conversation keeps exactly its own rows"
    assert store.message_count(live) == 4, "the stopped exchange was filed where it was asked"
    assert asked == ["an older conversation was loaded"]


def test_the_loaded_frame_is_not_replayed_onto_a_reconnecting_window(tmp_path: Path):
    """``replay=False``, like the boundary: a reconnect gets what is current from its own frame."""
    store = store_at(tmp_path)
    older = store.active_conversation_id()
    store.append(role="user", content="the March thread")
    store.new_conversation()
    store.append(role="user", content="what is on screen")
    stamp(tmp_path, older, "2026-10-20T00:00:00.000Z")

    client = history_client(tmp_path, exports_dir=tmp_path / "exports", store=store)
    with client:
        with open_socket(client) as ws:
            ws.receive_json()
            ws.send_json({"type": "history.load", "conversation_id": older})
            frame = read_until(ws, "conversation.loaded")

        with client.websocket_connect(f"/ws?ticket={ticket_for(client)}&resume_from=0") as ws:
            assert ws.receive_json()["type"] == "session.hello"
            # What a reconnect paints comes from its own transcript frame, which the store now
            # builds from the adopted conversation. That is the whole reason the load frame is not
            # replayed: a window reconnecting an hour later needs the current log, not a stale
            # instruction.
            transcript = ws.receive_json()
            assert transcript["type"] == "conversation.transcript"
            assert transcript["payload"]["conversation_id"] == older
            seen = drain_replay(ws, frame["seq"])
            assert "conversation.loaded" not in seen, seen


def test_a_load_on_a_build_with_no_store_says_why_and_answers(tmp_path: Path):
    client, _bus = build_client(FakeProvider([]))
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "history.load", "conversation_id": "c_0123456789abcdef"})
        frame = read_until(ws, "conversation.loaded")

    assert "no conversation store" in frame["payload"]["problem"]


def test_a_history_command_on_a_build_with_no_store_says_so(tmp_path: Path):
    """The panel is not drawn at all without the capability, but a command can still arrive."""
    client, _bus = build_client(FakeProvider([]))
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "history.list"})
        payload = read_until(ws, "history.state")["payload"]

    assert payload["problem"] == "this build has no conversation store"
    assert payload["conversations"] == []


def test_a_malformed_history_command_is_answered_not_swallowed(tmp_path: Path):
    """``limit`` is bounded on the wire, so a page of ten thousand is refused out loud."""
    client = history_client(tmp_path, exports_dir=tmp_path / "exports")
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "history.list", "limit": 10_000})
        frame = read_until(ws, "command.failed")

    assert "limit" in str(frame["payload"])


# --------------------------------------------------------- security journal over the wire
#
# ADR-194: the person's ask — "a new panel called security where we can trace all approved
# grants by the user then all commande that have been executed using this grant. it must be
# time stamped and the journal must rotate every 30 days". The store half lives in
# ``store/security.py`` (pinned in ``test_security_journal.py``) and the ledger's sink in
# ``permissions/approvals.py`` (pinned in ``test_permissions.py``); these four hold the wire:
# one command, one state frame, the window applied to BOTH halves at once, and the two
# refusals. Paging bounds mirror history's exactly, pinned in ``test_events.py`` beside the
# history pair.


def security_at(tmp_path: Path) -> SecurityStore:
    """The journal on the same file, opened the way ``journal_at`` opens the sweep's.

    A second connection on purpose: the answering store object must not be the one the fixture
    seeded through, or "the reader sees committed rows" goes unwitnessed.
    """
    conn = connect(tmp_path / "maximus.db")
    migrate(conn)
    return SecurityStore(conn)


def _ago(days: int) -> str:
    """``now_iso``'s shape, ``days`` back — the fixture stamps against the SAME clock the
    answer reads its 30-day window from, so the window rows sit inside and outside whatever
    day this test runs."""
    moment = datetime.fromisoformat(now_iso().replace("Z", "+00:00"))
    return (moment - timedelta(days=days)).isoformat(timespec="milliseconds").replace(
        "+00:00", "Z"
    )


def test_the_security_surface_answers_journal_and_calls_with_one_window(tmp_path: Path):
    """One frame, three lists, one window — and the ADR-192 pager law on every ``*_total``.

    Four rows deliberately do NOT come back, each hidden by exactly one predicate: a journal
    event older than the window (hidden by the window only — a ``revoked`` is as much a
    security fact as a ``granted``), a gated call older than the window, a refused repeat
    older than the window (ADR-200's list inherited the same horizon rather than negotiating
    a new one), and an UNGATED call inside it (hidden by ``approval != ''`` only — nobody was
    ever asked about it, so it is the transcript's business, not this panel's). The three
    totals each sitting at 1 rather than 2, 3 and 2 is the proof that list and count carry
    the same predicate; a pager that counted the whole table would lie about its own page
    count.
    """
    conversations = store_at(tmp_path)
    conversation_id = conversations.new_conversation()
    journal = security_at(tmp_path)
    journal.append_event("granted", "windows-mcp/FileSystem", "destructive")
    journal.append_event("revoked", "windows-mcp/Registry", "destructive", now=_ago(400))

    writer = connect(tmp_path / "maximus.db")
    migrate(writer)
    for approval, when in (("session", _ago(2)), ("deny", _ago(400)), ("", _ago(2))):
        writer.execute(
            "INSERT INTO tool_calls (conversation_id, turn_id, tool, server, effect,"
            " args_summary, ok, duration_ms, error, approval, position, created_at)"
            " VALUES (?, 't_gate', 'windows-mcp/FileSystem', 'windows-mcp', 'destructive',"
            " 'path=C:\\secrets', 1, 12, '', ?, 0, ?)",
            (conversation_id, approval, when),
        )
    # ADR-200's fourth list, raw for the same reason the gated calls are raw: the frame's read
    # is being graded, not the turn-record write (that is pinned in test_tool_calls.py).
    for when in (_ago(2), _ago(400)):
        writer.execute(
            "INSERT INTO repeat_stops (conversation_id, turn_id, tool, args_summary, repeats,"
            " created_at) VALUES (?, 't_rep', 'playwright_browser_navigate',"
            " 'url=https://loop.invalid', 3, ?)",
            (conversation_id, when),
        )
    writer.close()

    client, _bus = build_client(FakeProvider([]), security=journal)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "security.list"})
        payload = read_until(ws, "security.state")["payload"]

    assert payload["problem"] == ""
    assert payload["limit"] == 50 and payload["offset"] == 0
    assert payload["since"] and payload["since"] < now_iso(), (
        "the window line is the panel's scope sentence: rows before it are not hidden, they"
        " are simply outside what this read claims to cover"
    )
    assert [(e["event"], e["tool"]) for e in payload["events"]] == [
        ("granted", "windows-mcp/FileSystem")
    ], "the 400-day-old revocation is outside the window, in the list AND in the total"
    assert payload["events_total"] == 1
    assert [c["approval"] for c in payload["calls"]] == ["session"], (
        "the old denial is outside the window, and the ungated call was never a security"
        " question — the two predicates are separate and each hides its own row"
    )
    assert payload["calls_total"] == 1
    assert [(r["tool"], r["repeats"]) for r in payload["repeats"]] == [
        ("playwright_browser_navigate", 3)
    ], "the same window hides the 400-day stop from list AND total — four lists, one horizon"
    assert payload["repeats_total"] == 1
    assert set(payload["repeats"][0]) == {
        "id",
        "conversation_id",
        "turn_id",
        "tool",
        "args_summary",
        "repeats",
        "created_at",
    }
    assert set(payload["events"][0]) == {"id", "event", "tool", "effect", "created_at"}
    assert set(payload["calls"][0]) == {
        "id", "conversation_id", "turn_id", "tool", "server", "effect",
        "args_summary", "ok", "approval", "error", "created_at",
    }
    # Scrubbed at write time by v10's own law — the panel shows the summary, never the
    # arguments, and this frame must not become the leak the column comment exists to prevent.
    assert payload["calls"][0]["args_summary"] == "path=C:\\secrets"


def test_the_security_surface_arrives_only_when_asked(tmp_path: Path):
    """Neither half of the usual pair, exactly like the history list: not in hello, not replayed.

    The journal grows for the life of the machine just as the conversation list does, and a
    replay would be worse here than anywhere else on this socket: a reconnect would paint a
    security panel from before a grant another window revoked two minutes ago — a stale picture
    of a standing permission is the one thing this panel must never show.
    """
    store_at(tmp_path)  # the file and its schema, which the journal lives in
    journal = security_at(tmp_path)
    journal.append_event("granted", "windows-mcp/FileSystem", "destructive")
    client, _bus = build_client(FakeProvider([]), security=journal)
    with client:
        with open_socket(client) as ws:
            hello = ws.receive_json()
            assert hello["type"] == "session.hello"
            assert "security" not in str(hello["payload"])

            ws.send_json({"type": "security.list"})
            frame = read_until(ws, "security.state")
            mark = frame["seq"]
            assert frame["payload"]["events_total"] == 1

        with client.websocket_connect(f"/ws?ticket={ticket_for(client)}&resume_from=0") as ws:
            ws.receive_json()  # the hello, which carries no journal
            seen = drain_replay(ws, mark)
            assert "security.state" not in seen, seen


def test_a_security_ask_on_a_build_with_no_journal_says_so(tmp_path: Path):
    """The refusal is the answering process's, not the panel's: a window can always ask."""
    client, _bus = build_client(FakeProvider([]))
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "security.list"})
        payload = read_until(ws, "security.state")["payload"]

    assert "journal" in payload["problem"], payload["problem"]
    assert payload["events"] == [] and payload["calls"] == []
    # No window to name when there is nothing to read it against.
    assert payload["since"] == ""


def test_a_malformed_security_command_is_answered_not_swallowed(tmp_path: Path):
    """Same ceiling as history's, same refusal — the paging bounds are one law, not two."""
    store_at(tmp_path)
    journal = security_at(tmp_path)
    client, _bus = build_client(FakeProvider([]), security=journal)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "security.list", "limit": 10_000})
        frame = read_until(ws, "command.failed")

    assert "limit" in str(frame["payload"])


# ---------------------------------------------------------------------- settings over the wire


def read_until(
    ws: Any, event_type: str, limit: int = 40, *, forbid: str | None = None
) -> dict[str, Any]:
    """Read frames until ``event_type`` arrives. Health frames may land in between.

    ``forbid`` names a frame that must not appear on the way. Half of the socket contract is "this
    frame did not arrive", and a test that only waits for the frame it wants passes by accident when
    the unwanted one is simply further down the queue.
    """
    for _ in range(limit):
        event: dict[str, Any] = ws.receive_json()
        if forbid is not None and event["type"] == forbid:
            raise AssertionError(f"unexpected {forbid} frame: {event['payload']}")
        if event["type"] == event_type:
            return event
    raise AssertionError(f"never saw a {event_type} frame in {limit} reads")


def drain_replay(ws: Any, mark: int, limit: int = 64) -> list[str]:
    """Every frame a late window is *replayed*, stopping at the first one that is live.

    ``mark`` is the sequence number of the last frame published before that window connected — the
    frame the test itself waited for on the first socket. The replay is delivered ahead of anything
    live, so the first frame above the mark is the boundary between the two.

    This replaces a loop that read a few frames and stopped at the first ``health.updated``. That
    stops partway *into* the replay, which is exactly where the frame the test claims is absent
    would have been: measured 2026-10-24, a replayed ``mcp.update`` arrives third, after
    ``health.updated`` and ``perf.status``, and all three non-replay checks passed with
    ``replay=False`` flipped to ``True``.
    """
    seen: list[str] = []
    for _ in range(limit):
        event: dict[str, Any] = ws.receive_json()
        if event["seq"] > mark:
            return seen
        seen.append(event["type"])
    raise AssertionError(f"no live frame within {limit} reads of the replay mark {mark}")


def test_hello_carries_the_settings_this_process_is_using(tmp_path: Path):
    provider = FakeProvider([])
    client, service = build_settings_client(provider, tmp_path)
    service.update({"llm": {"max_tokens": 1234}})

    with client, open_socket(client) as ws:
        hello = ws.receive_json()
        assert hello["type"] == "session.hello"
        described = {item["path"]: item for item in hello["payload"]["settings"]}

        assert described["llm.max_tokens"]["value"] == 1234
        assert described["llm.max_tokens"]["source"] == "settings"
        assert described["llm.max_tokens"]["live"] is True
        assert described["paths.data_dir"]["live"] is False, (
            "a setting that needs a restart is shown, not hidden"
        )


def test_a_settings_patch_is_adopted_by_the_next_turn(tmp_path: Path):
    """The whole point of the service: the process changes, not just the record of it."""
    provider = FakeProvider([ContentDelta(text="ok")])
    client, _ = build_settings_client(provider, tmp_path)

    with client, open_socket(client) as ws:
        ws.receive_json()  # hello
        ws.send_json({"type": "settings.update", "patch": {"llm": {"max_tokens": 777}}})
        updated = read_until(ws, "settings.updated")
        assert updated["payload"]["changed"] == {"llm.max_tokens": 777}
        assert updated["payload"]["persisted"] is True

        ws.send_json({"type": "turn.submit", "text": "go"})
        read_until(ws, "turn.completed")

    assert provider.last_params is not None
    assert provider.last_params.max_tokens == 777
    assert (tmp_path / "settings.json").read_text(encoding="utf-8").count("777") == 1


def test_a_settings_patch_redescribes_the_rows_it_touched(tmp_path: Path):
    """A value is not the whole of a row, and the page folds values into a description.

    Measured 2026-11-01 in the dev window, over a socket, with the real panel: clearing the system
    prompt reached the file and the process — ``settings changed: system_prompt=''`` in the log —
    while the panel went on showing the 505 characters of the prompt that had just been removed.
    The row it was drawing still carried the ``effective`` from before the patch, because a map of
    changed values carries no such field and the fold had nothing else to take. So the frame that
    reports a change now re-describes the paths it touched: this is the only place the built-in
    wording, and the patch that gets back to it, are known.
    """
    provider = FakeProvider([ContentDelta(text="ok")])
    client, _ = build_settings_client(provider, tmp_path)

    with client, open_socket(client) as ws:
        ws.receive_json()  # hello

        ws.send_json({"type": "settings.update", "patch": {"system_prompt": "Answer in French."}})
        rows = {row["path"]: row for row in read_until(ws, "settings.updated")["payload"]["rows"]}
        assert rows["system_prompt"]["value"] == "Answer in French."
        assert rows["system_prompt"]["effective"] == "Answer in French."
        assert rows["system_prompt"]["restore"] == "", "and the way back travels with the change"

        ws.send_json({"type": "settings.update", "patch": {"system_prompt": ""}})
        rows = {row["path"]: row for row in read_until(ws, "settings.updated")["payload"]["rows"]}
        assert rows["system_prompt"]["value"] == ""
        assert rows["system_prompt"]["effective"] == DEFAULT_SYSTEM_PROMPT, (
            "the box the panel draws is filled from this field, so this is where the built-in has "
            "to come back on the frame that cleared the override"
        )
        assert rows["system_prompt"].get("restore") is None, "nothing left to undo, nothing to send"

    # Only the touched paths are re-described: a frame that carried all 125 rows on every patch
    # would be a snapshot in disguise, and the snapshot already travels in hello.
    assert set(rows) == {"system_prompt"}


def test_a_list_setting_is_patched_over_the_socket_in_both_spellings(tmp_path: Path):
    """The row the panel got wrong, measured where the two halves meet.

    Nothing had ever patched a list setting over the socket: the service tests sent a list and
    passed, the page sent a string, and the wire between them was the untested middle. Both
    spellings are checked because the wire is public — the panel sends a list, and a hand-written
    client is entitled to the comma form that ``config.toml`` and ``MAXIMUS_MCP_SERVERS`` use.
    """
    provider = FakeProvider([ContentDelta(text="ok")])
    client, service = build_settings_client(provider, tmp_path)

    with client, open_socket(client) as ws:
        ws.receive_json()  # hello

        # What the panel sends now.
        ws.send_json(
            {"type": "settings.update", "patch": {"voice": {"wake_words": ["maximus", "maximum"]}}}
        )
        updated = read_until(ws, "settings.updated")
        assert updated["payload"]["changed"] == {"voice.wake_words": ["maximus", "maximum"]}

        # What a hand-written client may send, in the spelling `config.toml` uses.
        patch = {"voice": {"wake_words": "maximus, maximum, maxims"}}
        ws.send_json({"type": "settings.update", "patch": patch})
        updated = read_until(ws, "settings.updated")
        assert updated["payload"]["changed"] == {
            "voice.wake_words": ["maximus", "maximum", "maxims"]
        }

    assert service.config.voice.wake_words == ("maximus", "maximum", "maxims"), (
        "and the process is running with the last one, whichever spelling brought it"
    )


def test_a_refused_patch_answers_with_the_field_and_changes_nothing(tmp_path: Path):
    """A refused path poisons the whole patch; a staged one does not.

    That distinction is ADR-051's, and this is the half of it that has to stay true: ``server.port``
    is not "cannot apply now", it is "the panel may not set this at all", so the live half of the
    same patch is refused with it. A patch naming a *staged* field instead answers with
    ``settings.updated`` carrying a ``staged`` block, which the shell suite now measures over a
    websocket as well as in the service.
    """
    provider = FakeProvider([ContentDelta(text="ok")])
    client, service = build_settings_client(provider, tmp_path)
    before = service.config.llm.max_tokens

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {
                "type": "settings.update",
                "patch": {"llm": {"max_tokens": 4096}, "server": {"port": 9999}},
            }
        )
        rejected = read_until(ws, "settings.rejected")
        assert rejected["payload"]["fields"] == ["server.port"]
        assert "not set from the panel" in rejected["payload"]["reason"]

        ws.send_json({"type": "turn.submit", "text": "go"})
        read_until(ws, "turn.completed")

    assert service.config.llm.max_tokens == before, "the good half of the patch was not applied"
    assert provider.last_params is not None
    assert provider.last_params.max_tokens == before
    assert service.pending_restart() == {}, "and it was not staged for the next launch either"


def test_a_settings_answer_reaches_every_open_window(tmp_path: Path):
    """Two windows on one backend: a change made in one is visible in the other."""
    provider = FakeProvider([])
    client, _ = build_settings_client(provider, tmp_path)

    with client, open_socket(client) as asker, open_socket(client) as bystander:
        asker.receive_json()
        bystander.receive_json()
        asker.send_json({"type": "settings.update", "patch": {"llm": {"temperature": 0.9}}})

        seen = read_until(bystander, "settings.updated")
        assert seen["payload"]["changed"] == {"llm.temperature": 0.9}, (
            "the answer goes to every window, not only the one that asked"
        )
        assert read_until(asker, "settings.updated")["payload"]["persisted"] is True


def test_every_answer_names_the_whole_waiting_set_and_not_only_the_last_patch(tmp_path: Path):
    """``pending`` is a surface, and that is what makes a withdrawal visible.

    Putting a row back to the value the process already runs with stages nothing and changes
    nothing, so the frame reporting it has no delta to carry. Presence in the waiting set is the
    only thing that can say "this row stopped waiting" — and a window that never heard it would go
    on offering a restart for a plan that is gone, and offer to relaunch the app for nothing.
    """
    client, service = build_settings_client(FakeProvider([]), tmp_path)
    running = service.config.logging.max_bytes

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "settings.update", "patch": {"logging": {"max_bytes": 4096}}})
        read_until(ws, "settings.updated")

        ws.send_json({"type": "settings.update", "patch": {"logging": {"console": False}}})
        second = read_until(ws, "settings.updated")
        assert second["payload"]["staged"] == {"logging.console": False}
        assert second["payload"]["pending"] == {
            "logging.max_bytes": 4096,
            "logging.console": False,
        }, "the plan staged by the first patch is still waiting, and this window has to know that"

        ws.send_json({"type": "settings.update", "patch": {"logging": {"max_bytes": running}}})
        third = read_until(ws, "settings.updated")
        assert third["payload"]["staged"] == {}, "putting a row back stages nothing"
        assert third["payload"]["pending"] == {"logging.console": False}, (
            "and the row that went back is out of the set the next launch will read"
        )


def test_a_restart_is_refused_while_nothing_is_waiting(tmp_path: Path):
    """The only thing between a stray click and a restart loop.

    The shell relaunches the sidecar on the exit code this request produces, so a request asking for
    a restart that would change nothing is a restart for nothing — and one that lands twice is a
    loop. The refusal answers on the same socket, which stays open and usable.
    """
    provider = FakeProvider([ContentDelta(text="still here")])
    client, service = build_settings_client(provider, tmp_path)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "settings.restart"})
        rejected = read_until(ws, "settings.rejected")
        assert "nothing is waiting for a restart" in rejected["payload"]["reason"]
        assert service.restart_requested is False

        ws.send_json({"type": "turn.submit", "text": "are you there?"})
        assert read_until(ws, "turn.completed")["payload"]["finish_reason"] == "stop"


def test_a_restart_is_announced_before_the_process_is_asked_to_exit(tmp_path: Path):
    """The frame that explains the disconnect has to be queued before the shutdown is requested.

    ``_request_restart`` runs inside the socket's own read task, so the queue it fills is drained
    before uvicorn's shutdown gets a turn. Announcing afterwards races the shutdown against the one
    message whose whole job is to explain it, and the window that loses that race shows
    "connection lost" for a thing the person asked for. Every window hears it, not only the one that
    asked: each panel builds its offer off its own rows, so a second window must stop offering too.
    """
    client, service = build_settings_client(FakeProvider([]), tmp_path)

    with client, open_socket(client) as asker, open_socket(client) as bystander:
        asker.receive_json()
        bystander.receive_json()
        asker.send_json({"type": "settings.update", "patch": {"logging": {"max_bytes": 4096}}})
        updated = read_until(asker, "settings.updated")
        assert updated["payload"]["staged"] == {"logging.max_bytes": 4096}
        assert read_until(bystander, "settings.updated")["payload"]["pending"] == {
            "logging.max_bytes": 4096
        }

        asker.send_json({"type": "settings.restart"})
        restarting = read_until(asker, "settings.restarting")
        assert restarting["payload"]["paths"] == ["logging.max_bytes"]
        assert read_until(bystander, "settings.restarting")["payload"]["paths"] == [
            "logging.max_bytes"
        ]

    assert service.restart_requested is True, "the process was asked to exit for it"
    assert service.pending_restart() == {"logging.max_bytes": 4096}, (
        "and the plan survives the request — the next launch is what reads it"
    )


def test_an_empty_settings_patch_is_ignored_without_killing_the_socket(tmp_path: Path):
    provider = FakeProvider([ContentDelta(text="still here")])
    client, _ = build_settings_client(provider, tmp_path)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "settings.update", "patch": {}})
        ws.send_json({"type": "turn.submit", "text": "are you alive?"})
        assert read_until(ws, "turn.completed")["type"] == "turn.completed"


# --------------------------------------------------------------------------- voice


class _SpyVoice(VoicePipeline):
    """A pipeline that records the commands the socket sent, answering with real frames.

    Subclassed rather than duck-typed: ``create_app`` takes a ``VoicePipeline``, and an object
    that merely happens to have the same method names would keep compiling after the real
    contract moved. The state frames come from the pipeline's own ``_set_state``, so what the
    socket receives is what a real microphone would put on the bus.
    """

    def __init__(
        self, *, availability: VoiceAvailability, runtime: TurnRuntime, bus: EventBus
    ) -> None:
        super().__init__(
            config=VoiceConfig(), availability=availability, runtime=runtime, bus=bus
        )
        self.opened: list[str | None] = []
        self.closed = 0
        self.interrupted = 0

    async def enable(self, device: str | None = None) -> bool:
        self.opened.append(device)
        # The device is part of the pipeline's own state and `_set_state` reads it from
        # there — which is the point: a frame must name the device that is actually open.
        self._device = device or DEVICE
        self._set_state("idle")
        return True

    async def disable(self) -> None:
        self.closed += 1
        self._device = None
        self._set_state("off")

    def start_a_sentence(self) -> None:
        """Put the pipeline where a spoken answer puts it, so there is something to cut.

        The state frame is what the chip draws, and the cut answers with a state frame — so a
        test that skipped this step would be asking a pipeline that was never speaking.
        """
        self._set_state("speaking")

    async def interrupt(self) -> bool:
        """The real guard and the real answer, without the sentence behind it.

        Overridden rather than left to the real method because the real one needs a live speak
        task, which needs a microphone; the question this file asks is which method the socket
        calls and what the room hears afterwards.
        """
        if self._state != "speaking":
            return False
        self.interrupted += 1
        self._set_state("idle")
        return True


def build_voice_client(
    provider: FakeProvider,
) -> tuple[TestClient, EventBus, _SpyVoice]:
    """An app wired to a pipeline over the machine this build was measured on."""
    bus = EventBus(replay_size=256)
    runtime = TurnRuntime(provider, bus, health_interval_s=0.05)
    voice = _SpyVoice(availability=MEASURED_MACHINE, runtime=runtime, bus=bus)
    app = create_app(
        runtime=runtime,
        bus=bus,
        provider=provider,
        token=TOKEN,
        capabilities=("chat.stream",),
        voice=voice,
    )
    return TestClient(app), bus, voice


def test_hello_carries_the_voice_surface_the_probe_found():
    """The UI decides whether to draw a microphone from this, before it asks for anything.

    The device names and the language are the ones this machine reports, so a mismatch here
    means the probe stopped describing the machine it runs on.
    """
    client, _, _ = build_voice_client(FakeProvider([]))

    with client, open_socket(client) as ws:
        hello = ws.receive_json()

    voice = hello["payload"]["voice"]
    assert set(voice["available"]) == {"voice.tts", "voice.asr", "voice.capture"}
    assert voice["state"] == "off", "nothing is listening until the user opens the microphone"
    assert voice["devices"] == [DEVICE, OTHER]
    assert voice["language"] == "fr-FR"
    assert voice["problems"] == []


def test_a_build_with_no_pipeline_has_no_voice_field_at_all():
    """Absent and off are different claims, and the protocol has to be able to say so."""
    client, _ = build_client(FakeProvider([]))
    with client, open_socket(client) as ws:
        hello = ws.receive_json()
    assert "voice" not in hello["payload"]


def test_the_microphone_is_opened_and_closed_by_a_command_over_the_socket():
    """A settings patch cannot open a device; this can, and the answer is a broadcast frame."""
    client, _, voice = build_voice_client(FakeProvider([]))

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "voice.start", "device": OTHER})
        opened = read_until(ws, "voice.state")

        assert voice.opened == [OTHER], "the named device is the one handed to the pipeline"
        assert opened["payload"]["state"] == "idle"
        assert opened["payload"]["device"] == OTHER

        ws.send_json({"type": "voice.stop"})
        closed = read_until(ws, "voice.state")
        assert voice.closed == 1, "one command, one close — the socket is not polled"

    assert closed["payload"]["state"] == "off"
    # The app's own teardown is the second close. A capture device left open when the
    # sidecar exits is a microphone the next launch cannot take.
    assert voice.closed == 2, "shutting the process down closes the microphone too"


def test_being_quiet_mid_sentence_stops_the_voice_and_leaves_the_microphone_open():
    """The microphone chip's third meaning, and the reason it is not ``voice.stop``.

    Someone who has heard enough of an answer is about to speak into that same microphone, so the
    command that cuts the sentence must not close it. The answer to the click is the
    ``voice.state`` frame rather than a reply, which is why the frame is what gets asserted on:
    a chip that stays reading "speaking" over a silent room is the bug this command exists to fix.
    """
    client, _, voice = build_voice_client(FakeProvider([]))

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "voice.start"})
        read_until(ws, "voice.state")

        voice.start_a_sentence()
        reading = read_until(ws, "voice.state")
        assert reading["payload"]["state"] == "speaking", "the state the chip is clickable in"

        ws.send_json({"type": "voice.interrupt"})
        quiet = read_until(ws, "voice.state", forbid="command.failed")

        assert voice.interrupted == 1, "one command, one cut — the socket is not polled"
        assert voice.closed == 0, "the microphone they are about to speak into stayed open"

    assert quiet["payload"]["state"] == "idle", "back to the state from before the sentence"


def test_a_microphone_request_on_a_build_without_one_answers_instead_of_going_silent():
    """Silence after a click is the failure mode users report as "the button does nothing"."""
    client, _ = build_client(FakeProvider([]))

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "voice.start"})
        answer = read_until(ws, "voice.state")

    assert answer["payload"]["state"] == "error"
    assert "no voice pipeline" in str(answer["payload"]["detail"])


def test_voice_state_frames_are_not_replayed_but_a_transcript_is(
    tmp_path: Path,
) -> None:
    """ADR-016 at the socket: state is where the assistant is now, history is history.

    The transcript is published after the state frames so that the reconnect has something
    to reach for — reading until it arrives is what proves the earlier state frames were
    *not* in the replay buffer, rather than that the socket simply stopped early.
    """
    client, bus, voice = build_voice_client(FakeProvider([]))

    with client:
        with open_socket(client) as ws:
            ws.receive_json()
            ws.send_json({"type": "voice.start"})
            read_until(ws, "voice.state")
            assert voice.state == "idle"

        bus.publish(
            "voice.transcript",
            VoiceTranscript(text="bonjour", confidence=0.61, language="fr-FR"),
        )

        seen: list[str] = []
        with client.websocket_connect(f"/ws?ticket={ticket_for(client)}&resume_from=0") as ws:
            ws.receive_json()  # hello, whose seq is the cursor and not a replayed event
            for _ in range(20):
                event: dict[str, Any] = ws.receive_json()
                if event["type"] == "voice.transcript":
                    seen.append(event["type"])
                    break
                seen.append(event["type"])

    assert "voice.transcript" in seen
    assert "voice.state" not in seen, (
        f"a reconnect replayed microphone state: {seen}"
    )


# --------------------------------------------------------------------- tools surface


def build_tools_client(
    provider: FakeProvider,
    *,
    approval_timeout_s: float = 5.0,
    store: ConversationStore | None = None,
) -> tuple[TestClient, ToolStack]:
    """A client whose app owns a real tool stack over a hub with no servers on it.

    ``store`` is off by default for the same reason ``build_client`` keeps ``on_turn_record`` off:
    most of these tests assert on frames. It is load-bearing for the ones that ask where a turn's
    *activity* went, which is the whole of ADR-111 and cannot be claimed from a mock.

    The hub is real and empty rather than a mock: a stack that resolved no servers is the
    state a user on a machine without Playwright is actually in, and the surface the UI is
    shown has to come from that state. The registry is populated by hand because the point
    here is what the socket reports about it, not how it was filled.
    """
    bus = EventBus(replay_size=256)
    hub = McpHub([])
    registry = ToolRegistry()
    registry.replace_server(
        "playwright",
        [
            {
                "name": "browser_handle_dialog",
                "description": "answer a browser dialog",
                "inputSchema": {
                    "type": "object",
                    "properties": {"accept": {"type": "boolean"}},
                    "required": ["accept"],
                    "additionalProperties": False,
                },
            }
        ],
    )
    ledger = ApprovalLedger()
    policy = Policy()
    runner = ToolRunner(
        registry, hub, policy, ledger, approval_timeout_s=approval_timeout_s
    )
    runtime = TurnRuntime(
        provider,
        bus,
        health_interval_s=0.05,
        tools=runner,
        on_turn_record=store.record_turn if store is not None else None,
    )
    stack = ToolStack(hub, registry, policy, ledger, runner)
    app = create_app(
        runtime=runtime,
        bus=bus,
        provider=provider,
        token=TOKEN,
        capabilities=("chat.stream",),
        tools=stack,
        load_transcript=store.transcript_payload if store is not None else None,
        conversations=store,
    )
    return TestClient(app), stack


def wants_dialog() -> ToolCallReady:
    return ToolCallReady(
        call=ToolCall(id="c1", name="playwright_browser_handle_dialog", arguments={"accept": True})
    )


def decide(asked: dict[str, Any], decision: Decision) -> dict[str, Any]:
    """The command that answers the card the backend just asked about."""
    return {
        "type": "approval.decide",
        "approval_id": asked["payload"]["approval_id"],
        "decision": decision,
    }


def test_hello_names_the_tools_on_offer_and_the_ones_that_were_refused():
    """A tool that quietly disappeared is a mystery; the hello frame is where it is answered."""
    provider = FakeProvider([ContentDelta(text="hi")])
    client, stack = build_tools_client(provider)
    stack.registry.replace_server("puppeteer", [{"name": "browser_teleport", "inputSchema": {}}])

    with client, open_socket(client) as ws:
        hello = ws.receive_json()

    assert hello["type"] == "session.hello"
    surface = hello["payload"]["tools"]
    assert surface is not None
    assert [t["name"] for t in surface["tools"]] == ["playwright_browser_handle_dialog"]
    assert surface["tools"][0]["effect"] == "destructive"
    assert surface["tools"][0]["confirm_first"] is False
    assert any("browser_teleport" in p for p in surface["problems"])
    assert "tools" in hello["payload"]["capabilities"]


def test_hello_omits_the_tool_surface_when_the_build_has_none():
    """No stack is a different answer from an empty one, and the UI draws them differently."""
    client, _ = build_client(FakeProvider([ContentDelta(text="hi")]))
    with client, open_socket(client) as ws:
        hello = ws.receive_json()
    assert "tools" not in hello["payload"], "an empty surface would read as 'no tools today'"
    assert "tools" not in hello["payload"]["capabilities"]


def test_an_approval_answered_on_the_socket_runs_the_call():
    """The whole loop over one socket: asked, answered, executed, reported."""
    provider = FakeProvider(rounds=[[wants_dialog()], [ContentDelta(text="done")]])
    client, _ = build_tools_client(provider)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "turn.submit", "text": "accept it"})
        asked = read_until(ws, "approval.requested")
        ws.send_json(decide(asked, "allow"))
        decided = read_until(ws, "approval.decided")
        read_until(ws, "turn.completed")

    assert decided["payload"] == {
        "approval_id": asked["payload"]["approval_id"],
        "decision": "allow",
        "resolved": True,
    }
    assert asked["payload"]["effect"] == "destructive"
    assert asked["payload"]["expires_in_s"] == 5.0


def test_an_approval_denied_on_the_socket_is_reported_and_nothing_runs():
    provider = FakeProvider(rounds=[[wants_dialog()], [ContentDelta(text="understood")]])
    client, _ = build_tools_client(provider)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "turn.submit", "text": "accept it"})
        asked = read_until(ws, "approval.requested")
        ws.send_json(decide(asked, "deny"))
        decided = read_until(ws, "approval.decided")
        finished = None
        while True:
            event = ws.receive_json()
            if event["type"] == "tool.finished":
                finished = event
                break
        read_until(ws, "turn.completed")

    assert decided["payload"]["decision"] == "deny" and decided["payload"]["resolved"] is True
    assert finished is not None
    assert finished["payload"]["error"] == "not_approved"
    assert finished["payload"]["approval"] == "denied"


def test_an_approval_nobody_answers_expires_on_its_own_deadline():
    """The card stops working by itself, and the socket says why rather than going quiet."""
    provider = FakeProvider(rounds=[[wants_dialog()], [ContentDelta(text="no matter")]])
    client, _ = build_tools_client(provider, approval_timeout_s=0.2)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "turn.submit", "text": "accept it"})
        asked = read_until(ws, "approval.requested")
        decided = read_until(ws, "approval.decided")
        read_until(ws, "turn.completed")

    assert decided["payload"] == {
        "approval_id": asked["payload"]["approval_id"],
        "decision": "expired",
        "resolved": False,
    }


def test_a_decision_for_an_id_that_resolves_nothing_says_so():
    """A second window clicking a dead card must learn it was dead, not watch nothing happen."""
    provider = FakeProvider(rounds=[[wants_dialog()], [ContentDelta(text="no matter")]])
    client, _ = build_tools_client(provider, approval_timeout_s=0.2)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "turn.submit", "text": "accept it"})
        asked = read_until(ws, "approval.requested")
        decided = read_until(ws, "approval.decided")
        assert decided["payload"]["decision"] == "expired"
        ws.send_json(decide(asked, "allow"))
        late = read_until(ws, "approval.decided")

    # The turn has already finished by now — the expiry ended the wait — so the late frame
    # is the last thing this socket is told. What matters is that it says "nothing resolved",
    # which is the difference between a dead card and a click that was ignored.
    assert late["payload"] == {
        "approval_id": asked["payload"]["approval_id"],
        "decision": "allow",
        "resolved": False,
    }


def test_an_approval_command_on_a_build_with_no_tools_is_answered_not_dropped():
    provider = FakeProvider([ContentDelta(text="hi")])
    client, _ = build_client(provider)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "approval.decide", "approval_id": "ap-nope", "decision": "allow"})
        decided = read_until(ws, "approval.decided")
    assert decided["type"] == "approval.decided"
    assert decided["payload"] == {"approval_id": "ap-nope", "decision": "deny", "resolved": False}


def test_a_reconnect_is_handed_the_decision_that_closed_the_card_it_replays() -> None:
    """A window that comes back inside the deadline must not be handed an answered question.

    The frame that opened the card is buffered, so a reconnect replays the question. The frame
    that closed it has to travel with it, or the window paints live buttons over a call the backend
    already stopped waiting for and leaves them there until the deadline runs out — the one drawing
    ``ApprovalCard`` promises never to make, and the reason a decision is buffered like the history
    of one call that it is while the gate's standing answer, ``approvals.state``, is not.

    The order is asserted as well as the presence. A decision replayed *before* its request is a
    frame about a card this page does not have, and the reducer drops it — which would put the live
    card back on screen.
    """
    provider = FakeProvider(rounds=[[wants_dialog()], [ContentDelta(text="done")]])
    client, _ = build_tools_client(provider, approval_timeout_s=30.0)

    with client:
        with open_socket_at(client, "/ws") as ws:
            cursor = ws.receive_json()["seq"]
            ws.send_json({"type": "turn.submit", "text": "accept it"})
            asked = read_until(ws, "approval.requested")
            ws.send_json(decide(asked, "allow"))
            read_until(ws, "approval.decided")
            read_until(ws, "turn.completed")

        seen: list[str] = []
        with open_socket_at(client, f"/ws?resume_from={cursor}") as ws:
            ws.receive_json()  # hello, whose seq is the cursor and not a replayed event
            for _ in range(40):
                event: dict[str, Any] = ws.receive_json()
                seen.append(event["type"])
                if event["type"] == "approval.decided":
                    break

    assert "approval.requested" in seen, f"the card itself was not replayed: {seen}"
    assert "approval.decided" in seen, f"the replay stopped at an unanswered question: {seen}"
    assert seen.index("approval.requested") < seen.index("approval.decided"), (
        f"a decision replayed before its request closes nothing: {seen}"
    )


def test_a_turn_that_used_tools_leaves_its_activity_for_the_next_process(tmp_path: Path) -> None:
    """ADR-111 end to end: the calls outlive the process that made them.

    One run of the whole chain — the model asks, the gate asks, the person answers, the runner
    reports, the runtime files the record, the store writes the rows — and then a **second** socket
    asks for the conversation it never watched and gets the activity with it. The frames went out
    live before this step and then went away with the bus; the last clause is the one that was
    missing, and it is the one the ROADMAP row was about.
    """
    store = store_at(tmp_path)
    provider = FakeProvider(rounds=[[wants_dialog()], [ContentDelta(text="done")]])
    client, _ = build_tools_client(provider, store=store)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "turn.submit", "text": "accept it"})
        asked = read_until(ws, "approval.requested")
        ws.send_json(decide(asked, "allow"))
        read_until(ws, "approval.decided")
        completed = read_until(ws, "turn.completed")

    turn_id = completed["turn_id"]
    stored = store.transcript_calls((turn_id,))
    assert [entry.tool for entry in stored] == ["playwright_browser_handle_dialog"], (
        "the call the model asked for is on the record of the turn that asked for it"
    )
    assert (stored[0].effect, stored[0].server) == ("destructive", "playwright")
    assert stored[0].approval == "allowed"
    assert stored[0].args_summary == "accept=true", "the scrubbed rendering, not the raw arguments"

    with client, open_socket(client) as ws:
        ws.receive_json()  # hello
        frame = read_until(ws, "conversation.transcript")["payload"]

    assert [entry["tool"] for entry in frame["tool_calls"]] == ["playwright_browser_handle_dialog"]
    assert frame["tool_calls"][0]["turn_id"] == turn_id
    assert frame["tool_calls"][0]["ok"] is stored[0].ok


def test_a_call_the_gate_refused_is_on_the_record_too(tmp_path: Path) -> None:
    """The refusal half, which is the half a quiet log would lose.

    The model asks for a call the schema rejects: nothing runs, no card is drawn, and the only
    trace it ever made is two frames on a bus that dies with the process. A record that kept only
    what was allowed would be indistinguishable from a session where nothing was refused — the same
    argument `ToolActivity` is built on, now applied to the table behind it.
    """
    store = store_at(tmp_path)
    bad = ToolCallReady(
        call=ToolCall(
            id="c1", name="playwright_browser_handle_dialog", arguments={"accept": "yes please"}
        )
    )
    provider = FakeProvider(rounds=[[bad], [ContentDelta(text="no")]])
    client, _ = build_tools_client(provider, store=store)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "turn.submit", "text": "do it"})
        read_until(ws, "tool.started")
        read_until(ws, "tool.finished")
        completed = read_until(ws, "turn.completed")

    stored = store.transcript_calls((completed["turn_id"],))
    assert len(stored) == 1
    assert (stored[0].ok, stored[0].error) == (False, "invalid_arguments")
    assert stored[0].server == "playwright", "a refused call still names the server it resolved on"


# ------------------------------------------------------------------ session grants


def test_a_session_answer_on_the_socket_publishes_the_grant_it_created():
    """The card resolves as "allow", and the grant it left behind is a separate frame.

    Two frames rather than one odd decision value, because the card's outcome and the standing
    permission are two different facts, and the second one is the one a second window has to
    paint.
    """
    provider = FakeProvider(rounds=[[wants_dialog()], [ContentDelta(text="done")]])
    client, _ = build_tools_client(provider)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "turn.submit", "text": "accept it"})
        asked = read_until(ws, "approval.requested")
        ws.send_json(decide(asked, "allow_session"))
        decided = read_until(ws, "approval.decided")
        state = read_until(ws, "approvals.state")

    assert decided["payload"]["decision"] == "allow"
    assert state["payload"]["grants"] == [
        {"tool": "playwright_browser_handle_dialog", "effect": "destructive", "uses": 0}
    ]


def test_hello_carries_the_grants_a_late_window_is_inheriting():
    """A page that opens mid-session has to see, and be able to revoke, what it inherits.

    The grant is made on one socket and read on another: what is being tested is that the list
    comes from the ledger the gate consults, not from whatever the window that clicked saw.
    """
    provider = FakeProvider(rounds=[[wants_dialog()], [ContentDelta(text="done")]])
    client, _ = build_tools_client(provider)

    # Both sockets inside one ``with client``, which is one process. Two of those would be a
    # restart, and a restart is exactly when the grants are supposed to be gone — which
    # ``test_grants_end_with_the_process`` in test_permissions.py pins from the other side.
    with client:
        with open_socket(client) as first:
            first.receive_json()
            first.send_json({"type": "turn.submit", "text": "accept it"})
            asked = read_until(first, "approval.requested")
            first.send_json(decide(asked, "allow_session"))
            read_until(first, "approvals.state")
        with open_socket(client) as later:
            hello = later.receive_json()

    assert hello["type"] == "session.hello"
    assert [g["tool"] for g in hello["payload"]["approvals"]["grants"]] == [
        "playwright_browser_handle_dialog"
    ]


def test_a_grant_revoked_on_the_socket_is_answered_with_what_is_left():
    """The answer is the whole surface, so a second window's panel goes empty too."""
    provider = FakeProvider(rounds=[[wants_dialog()], [ContentDelta(text="done")]])
    client, stack = build_tools_client(provider)
    stack.approvals.grant("playwright_browser_handle_dialog", "destructive")

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "approvals.revoke", "tool": "playwright_browser_handle_dialog"})
        state = read_until(ws, "approvals.state")

    assert state["payload"] == {"grants": []}
    assert stack.approvals.grants() == ()


def test_revoking_a_grant_that_is_not_there_leaves_the_surface_unchanged():
    """Two windows, one click each: the second is not an error, it is the current list."""
    provider = FakeProvider([ContentDelta(text="hi")])
    client, stack = build_tools_client(provider)
    stack.approvals.grant("playwright_browser_handle_dialog", "destructive")

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "approvals.revoke", "tool": "playwright_browser_navigate"})
        state = read_until(ws, "approvals.state")

    assert [g["tool"] for g in state["payload"]["grants"]] == [
        "playwright_browser_handle_dialog"
    ]


def test_hello_omits_the_grant_surface_when_the_build_has_no_tool_stack():
    """No approval layer at all is a different sentence from a session with no grants."""
    client, _ = build_client(FakeProvider([ContentDelta(text="hi")]))
    with client, open_socket(client) as ws:
        hello = ws.receive_json()
    assert "approvals" not in hello["payload"]


# --------------------------------------------------------------- tool servers over the wire


class StubOwner:
    """An MCP owner that records what it was asked to do instead of starting a process.

    The socket layer only ever asks the owner to start, stop or restart one server and reports
    what came back, so recording the calls tests the panel completely. The real owner — one task
    holding every session — is what ``tests/test_mcp.py`` and the live probe cover.
    """

    def __init__(
        self,
        *,
        problem: str = "",
        stop_raises: bool = False,
        registry: ToolRegistry | None = None,
        holding: tuple[ServerSpec, ...] = (),
    ) -> None:
        self.problem = problem
        #: Stands for an owner task that is no longer there to answer.
        self.stop_raises = stop_raises
        #: Stands for a server this process started earlier and still holds the command line for.
        #: That is what ``spec_for`` answers from, so it is what decides whether a server brought
        #: back after a dismissal can start in this session or has to wait for the next start.
        self._specs = {spec.name: spec for spec in holding}
        #: A server this process has a live session for, kept apart from ``_specs`` on purpose.
        #: The real hub forgets the session when a server closes and *keeps* the command line it
        #: was started from (``McpHub._specs_by_name`` is never popped), and that difference is the
        #: whole reason a server switched off — or removed — can come back in the same session.
        self._sessions: set[str] = set()
        #: The real registry, when the test wants the per-tool switch to actually move a tool.
        #: The real owner applies that change to the registry on its own task, and the panel's
        #: rows are read back from the registry, so a stub that only recorded the call could not
        #: show what the person sees after the click.
        self.registry = registry
        self.started: list[ServerSpec] = []
        self.stopped: list[tuple[str, str]] = []
        self.tools_changed: list[tuple[str, str, bool]] = []
        self.limited: list[tuple[str, ServerLimits]] = []
        #: The head gate's two moves (ADR-092): one row's grant, and the chip moving under all
        #: of them. Recorded like every other call, because the panel's claim is that it asked.
        self.heads_changed: list[tuple[str, bool]] = []
        self.modes_changed: list[tuple[bool, tuple[str, ...], tuple[str, ...]]] = []

    async def start(self) -> tuple[str, ...]:
        return ()

    async def shutdown(self) -> None:
        return None

    def spec_for(self, name: str) -> ServerSpec | None:
        return self._specs.get(name)

    async def start_one(self, spec: ServerSpec) -> str:
        self.started.append(spec)
        self._specs[spec.name] = spec
        self._sessions.add(spec.name)
        return self.problem

    async def stop(self, name: str, *, reason: str = "") -> bool:
        if self.stop_raises:
            raise RuntimeError(
                "the tool-server owner task is not running — servers can only be changed while "
                "the app is running"
            )
        self.stopped.append((name, reason))
        closed = name in self._sessions
        self._sessions.discard(name)
        return closed

    async def restart(self, spec: ServerSpec) -> str:
        self._specs[spec.name] = spec
        self._sessions.add(spec.name)
        return self.problem

    async def set_tool_enabled(self, server: str, tool: str, enabled: bool) -> str:
        self.tools_changed.append((server, tool, enabled))
        if self.registry is None:
            return self.problem
        return self.registry.set_tool_enabled(server, tool, enabled)

    def set_limits(self, server: str, limits: ServerLimits) -> None:
        self.limited.append((server, limits))

    def set_head_allowed(self, server: str, allowed: bool) -> None:
        self.heads_changed.append((server, allowed))
        if self.registry is not None:
            self.registry.set_head_allowed(server, allowed)

    def set_head_mode(
        self, *, headed: bool, allowed: Iterable[str], refused: Iterable[str]
    ) -> None:
        self.modes_changed.append((headed, tuple(allowed), tuple(refused)))
        if self.registry is not None:
            self.registry.set_head_mode(headed=headed, allowed=allowed, refused=refused)

    def is_head_exempt(self, server: str) -> bool:
        """The registry's answer, which is the only honest one at this level (ADR-110)."""
        return self.registry.is_head_exempt(server) if self.registry is not None else False


def build_mcp_client(
    tmp_path: Path,
    *,
    owner: StubOwner | None = None,
    discovered: tuple[ServerSpec, ...] = (),
    seed: tuple[OwnServer, ...] = (),
    advertised: dict[str, list[dict[str, Any]]] | None = None,
    catalog: RegistryCatalog | None = None,
    headed: bool = False,
    head_exempt: tuple[str, ...] = (),
    with_settings: bool = False,
    config_toml: str = "",
    bundles_dir: Path | None = None,
) -> tuple[TestClient, McpServerStore, StubOwner]:
    """A client over a real definitions file and a recording owner.

    The store is real because the file on disk is what the panel claims to have changed: a list
    that repaints a server it never wrote is a claim, not a result. The discovery report is real
    too, so a server found in someone else's configuration shows up read-only next to the ones
    this build owns. ``advertised`` hands the registry a tool list, which is the only way a tool
    row exists to be switched: rows come from what a server told this process, never from a file.

    ``headed`` and ``head_exempt`` seed the head gate (ADR-092) the same way the entry point seeds
    the real one, and ``with_settings`` wires a real settings service over the same runtime, which
    is what lets a test move the head chip over the socket rather than only the row switch.
    ``config_toml`` is what that service starts from: the only way to check that a staged grant
    joins a list this build was already running with instead of replacing it.
    """
    bus = EventBus(replay_size=256)
    store = McpServerStore(tmp_path / "mcp_servers.json")
    store.load()
    for server in seed:
        store.add(server)
    hub = McpHub([])
    # ``config_toml`` is handed to the two objects that read it at startup — the registry and the
    # policy — the way ``__main__`` hands them, not only to the settings service. A test that claims
    # a hand-written pair took effect at this launch has to prove it against the gate that decides
    # whether a tool is offered, or the claim is about a file and not about the process.
    startup: AppConfig | None = None
    if config_toml:
        config_path = tmp_path / "config.toml"
        config_path.write_text(config_toml, encoding="utf-8")
        startup = load_config(config_path, env={})
    registry = ToolRegistry(
        headed=headed,
        head_exempt=head_exempt,
        register=startup.mcp.register_tools if startup is not None else (),
    )
    ledger = ApprovalLedger()
    policy = Policy(allow=startup.permissions.allow) if startup is not None else Policy()
    runner = ToolRunner(registry, hub, policy, ledger)
    provider = FakeProvider([])
    runtime = TurnRuntime(provider, bus, health_interval_s=0.05, tools=runner)
    stack = ToolStack(hub, registry, policy, ledger, runner)
    report = DiscoveryReport(servers=discovered, problems=(), read_from=())
    for name, tools in (advertised or {}).items():
        registry.replace_server(name, tools)
    recorder = owner if owner is not None else StubOwner(registry=registry)

    def surface(applied: str = "") -> McpSurface:
        return _mcp_surface(store, report, stack, applied=applied)

    settings: SettingsService | None = None
    capabilities = ["chat.stream"]
    if with_settings:
        config = startup if startup is not None else load_config(tmp_path / "absent.toml", env={})
        settings = SettingsService(config, runtime, overlay_path=tmp_path / "settings.json")
        capabilities.append("settings")

    app = create_app(
        runtime=runtime,
        bus=bus,
        provider=provider,
        token=TOKEN,
        capabilities=tuple(capabilities),
        settings=settings,
        tools=stack,
        mcp=recorder,
        mcp_store=store,
        mcp_surface=surface,
        mcp_catalog=catalog,
        mcp_bundles_dir=bundles_dir,
    )
    return TestClient(app), store, recorder


def test_hello_paints_the_server_panel_this_build_owns(tmp_path: Path):
    """The panel opens showing both kinds of server, and which of the two may be edited.

    A server found in ``~/.claude.json`` is listed read-only: its presence is a fact about the
    machine, and "why is there no browser" is only answerable if the entry that was refused is on
    screen with the reason next to it.
    """
    client, store, _ = build_mcp_client(
        tmp_path,
        seed=(
            OwnServer(
                name="filesystem", command="npx", args=("mcp-server-filesystem==1.4.2",)
            ),
            OwnServer(name="local", command=r"D:\tools\mcp-server.exe", args=("--stdio",)),
        ),
        discovered=(
            ServerSpec(
                name="playwright",
                command="node",
                args=("cli.js", "--headless"),
                source="browser",
            ),
            ServerSpec(name="github", command="docker", args=("mcp/github",), source="claude-user"),
        ),
    )

    with client, open_socket(client) as ws:
        hello = ws.receive_json()

    panel = hello["payload"]["mcp"]
    assert panel is not None
    assert panel["path"] == str(store.path)
    by_name = {entry["name"]: entry for entry in panel["servers"]}
    assert by_name["filesystem"]["editable"] is True
    assert by_name["filesystem"]["source"] == "maximus"
    assert by_name["filesystem"]["package"] == "mcp-server-filesystem==1.4.2"
    assert by_name["playwright"]["editable"] is False
    assert by_name["playwright"]["source"] == "browser"
    assert by_name["playwright"]["problem"] == "not started by this process"
    # ``updatable`` is computed by the backend rather than inferred by the page, and these four rows
    # are the three cases a guess gets wrong: a row whose command is a path has no release to name,
    # a row defined in another tool's file is not this build's to write, and the browser row has no
    # definition at all yet may still be updated (ADR-088).
    assert by_name["filesystem"]["updatable"] is True
    assert by_name["local"]["package"] == ""
    assert by_name["local"]["updatable"] is False
    assert by_name["github"]["updatable"] is False
    assert by_name["playwright"]["updatable"] is True


def test_the_add_a_server_form_only_appears_on_a_build_that_owns_its_definitions(tmp_path: Path):
    """``mcp`` is a capability of its own, not a side effect of having tools.

    A build that only inherited another tool's servers can offer the model those tools and still
    have nowhere to write a new one. An "add a server" form over that build would be a control
    that answers nothing, which is the failure mode every capability in this protocol exists to
    prevent.
    """
    with_owner, _store, _ = build_mcp_client(tmp_path)
    bus = EventBus(replay_size=64)
    provider = FakeProvider([])
    without = create_app(
        runtime=TurnRuntime(provider, bus, health_interval_s=0.05),
        bus=bus,
        provider=provider,
        token=TOKEN,
        capabilities=("chat.stream",),
    )

    with with_owner, open_socket(with_owner) as ws:
        assert "mcp" in ws.receive_json()["payload"]["capabilities"]
    with TestClient(without) as client, open_socket(client) as ws:
        assert "mcp" not in ws.receive_json()["payload"]["capabilities"]


def test_adding_a_server_from_the_panel_writes_the_file_and_starts_it(tmp_path: Path):
    """The whole claim, checked end to end: on disk, in the process, and on the wire.

    ``applied`` is the part that cannot be faked. A definition that was saved but not started has
    to say so, because "I added the server" and "I added the server and it will start next time"
    are different promises.
    """
    client, store, owner = build_mcp_client(tmp_path)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {
                "type": "mcp.add",
                "name": "filesystem",
                "command": "npx",
                "args": ["mcp-server-filesystem==1.4.2"],
                "env": {"API_TOKEN": "not-shown-on-the-wire"},
                "note": "the project folder",
            }
        )
        answer = read_until(ws, "mcp.servers")

    assert answer["payload"]["applied"] == "live"
    entry = {server["name"]: server for server in answer["payload"]["servers"]}["filesystem"]
    assert entry["connected"] is False, (
        "started is not the same as connected, and only one of them is claimed"
    )
    assert entry["env_keys"] == ["API_TOKEN"], "the name of the variable, never its value"
    assert entry["note"] == "the project folder"
    assert [spec.name for spec in owner.started] == ["filesystem"]
    assert owner.started[0].env == {"API_TOKEN": "not-shown-on-the-wire"}

    reloaded = McpServerStore(store.path)
    reloaded.load()
    assert [server.name for server in reloaded.entries()] == ["filesystem"]
    written = reloaded.get("filesystem")
    assert written is not None, "the definition the panel wrote has to be in the file"
    assert written.args == ("mcp-server-filesystem==1.4.2",)


def test_a_refused_definition_answers_with_the_reason_and_still_repaints(tmp_path: Path):
    """A refusal is an event, and the panel still moves.

    A list that only refreshes on success is a list that hides the reason something did not work
    — which is the difference between a form and a mystery.
    """
    client, store, owner = build_mcp_client(tmp_path)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {"type": "mcp.add", "name": "browser", "command": "npx", "args": ["mcp@latest"]}
        )
        refused = read_until(ws, "mcp.rejected")
        painted = read_until(ws, "mcp.servers")

    assert refused["payload"]["fields"] == ["args"]
    assert "floats on" in refused["payload"]["reason"]
    assert painted["payload"]["servers"] == []
    assert store.entries() == ()
    assert owner.started == []


def test_a_server_that_failed_to_start_is_listed_with_the_failure(tmp_path: Path):
    """The panel says "it did not come up", not "it is there".

    The definition is on disk — that is true and worth showing — and the start failure rides on
    the log and the tool surface, because a server that exited is not a server.
    """
    client, store, _owner = build_mcp_client(
        tmp_path, owner=StubOwner(problem="exited before it answered")
    )

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.add", "name": "broken", "command": "npx", "args": ["x==1.0.0"]})
        painted = read_until(ws, "mcp.servers")

    entry = {server["name"]: server for server in painted["payload"]["servers"]}["broken"]
    assert entry["connected"] is False
    assert entry["problem"] == "", (
        "the definition is fine; the failure is the tool surface's to tell"
    )
    assert [server.name for server in store.entries()] == ["broken"]


def test_switching_a_server_off_closes_it_and_says_so_on_the_entry(tmp_path: Path):
    """Off is a state the panel shows, not an entry that disappears."""
    client, store, owner = build_mcp_client(
        tmp_path,
        seed=(OwnServer(name="one", command="npx", args=("a-mcp==1.0.0",)),),
    )

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.set_enabled", "name": "one", "enabled": False})
        painted = read_until(ws, "mcp.servers")

    entry = {server["name"]: server for server in painted["payload"]["servers"]}["one"]
    assert entry["enabled"] is False
    assert entry["problem"] == "disabled — this build does not start it"
    assert [name for name, _reason in owner.stopped] == ["one"]
    switched = store.get("one")
    assert switched is not None, "the definition is still there, only switched off"
    assert switched.enabled is False, "and it is off after a restart too"


def test_switching_off_a_server_this_build_only_read_writes_a_name_here(tmp_path: Path):
    """The request was a switch on *every* declared row, and the read-only rows are the hard half.

    A server found in another tool's configuration cannot be switched by editing that file
    (ADR-022), so the decision has to land in Maximus's own file as a name it refuses to start —
    and the row has to *say* it is off the moment it is clicked, not after a restart. The second
    half is what this check exists for: the discovery report is a snapshot from startup, and a
    surface built only from that snapshot repaints the row as enabled while the veto sits in the
    file and the process is already closed. A switch that looks like it did nothing is a switch
    that gets clicked twice and then worked around.
    """
    client, store, owner = build_mcp_client(
        tmp_path,
        discovered=(
            ServerSpec(name="playwright", command="node", args=("cli.js",), source="browser"),
        ),
    )

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.set_enabled", "name": "playwright", "enabled": False})
        painted = read_until(ws, "mcp.servers")
        # Read the file's state here, between the two commands: the second one takes the name back
        # out, so checking it afterwards would only prove the round trip ends empty.
        vetoed = store.disabled_names
        entries = store.entries()
        ws.send_json({"type": "mcp.set_enabled", "name": "playwright", "enabled": True})
        back_on = read_until(ws, "mcp.servers")
        restored = store.disabled_names

    entry = {server["name"]: server for server in painted["payload"]["servers"]}["playwright"]
    assert entry["editable"] is False, "the switch works on a row the panel cannot edit"
    assert entry["enabled"] is False
    assert entry["problem"] == "disabled — this build does not start it"
    assert entry["command"] == "node", "and the row keeps the command line it was read from"
    assert [name for name, _reason in owner.stopped] == ["playwright"]
    assert entries == (), "nothing was written as a definition of our own"
    assert vetoed == frozenset({"playwright"}), "the decision is a name in this app's own file"

    again = {server["name"]: server for server in back_on["payload"]["servers"]}["playwright"]
    assert again["enabled"] is True, "and switching it back on takes the name out again"
    assert restored == frozenset()


def test_a_switch_still_repaints_when_the_process_control_raises(tmp_path: Path):
    """The veto is the decision; a failed close is a sentence about one process.

    Measured on this machine on 2026-10-20: the owner task had been killed by an earlier restart,
    the stop raised, the command handler raised with it, and the panel went on painting the row
    as enabled with the name already written into the file — a switch that reads as broken
    precisely because the process behind it stopped being reachable. The row shows the decision
    and the hub's own answer about the process; an unreachable owner is a log line, not a lost
    paint.
    """
    owner = StubOwner(stop_raises=True)
    inherited = (ServerSpec(name="playwright", command="node", args=("cli.js",), source="browser"),)
    client, store, _owner = build_mcp_client(tmp_path, discovered=inherited, owner=owner)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.set_enabled", "name": "playwright", "enabled": False})
        painted = read_until(ws, "mcp.servers")
        vetoed = store.disabled_names

    entry = {server["name"]: server for server in painted["payload"]["servers"]}["playwright"]
    assert entry["enabled"] is False, "the decision reaches the row even when the close failed"
    assert entry["problem"] == "disabled — this build does not start it"
    assert vetoed == frozenset({"playwright"})


def advertised_tool(name: str) -> dict[str, Any]:
    """An advertised tool, in the shape the SDK sends it (measured: ``inputSchema``)."""
    return {"name": name, "description": f"the {name} tool", "inputSchema": {}}


def test_the_two_rate_boxes_reach_the_row_the_file_and_the_running_hub(
    tmp_path: Path,
):
    """A row's numbers, read back over the three places they have to agree.

    The panel is the only place a person can set this, and the claim it makes is about all three at
    once: the row repaints, the file holds it across a restart, and the running process is bound by
    it from the next call. ``applied == "live"`` is the part that cannot be faked — nothing here
    closes or reopens a session, and a paint that said ``restart`` would tell the person their call
    is still unthrottled until they relaunch.

    The second half is the row going back to unlimited: both boxes at zero write *neither* key, so
    the file ends in the shape it had before these boxes existed rather than carrying a decision
    nobody made.
    """
    client, store, owner = build_mcp_client(
        tmp_path,
        seed=(
            OwnServer(
                name="metered",
                command="uvx",
                args=("--with=mcp==1.30.0", "metered-mcp==0.3.2"),
                max_concurrent=2,
                min_gap_ms=1500,
            ),
        ),
    )

    with client, open_socket(client) as ws:
        hello = ws.receive_json()
        shown = {server["name"]: server for server in hello["payload"]["mcp"]["servers"]}
        assert shown["metered"]["max_concurrent"] == 2
        assert shown["metered"]["min_gap_ms"] == 1500, (
            "a row that was limited says so the moment the panel opens"
        )

        ws.send_json(
            {
                "type": "mcp.set_limits",
                "name": "metered",
                "max_concurrent": 1,
                "min_gap_ms": 0,
            }
        )
        painted = read_until(ws, "mcp.servers")

    entry = {server["name"]: server for server in painted["payload"]["servers"]}["metered"]
    assert (entry["max_concurrent"], entry["min_gap_ms"]) == (1, 0)
    assert painted["payload"]["applied"] == "live", "the next call is already bound by them"
    assert owner.limited == [("metered", ServerLimits(1, 0))], (
        "and the running hub was told, not only the file"
    )
    written = json.loads(store.path.read_text(encoding="utf-8"))["servers"]["metered"]
    assert written["max_concurrent"] == 1
    assert "min_gap_ms" not in written, "a box put back to zero takes its key out of the file"


def test_limiting_a_server_this_build_only_found_is_refused(tmp_path: Path):
    """The row is visible; the number is not this build's to write (ADR-022).

    A server read out of ``~/.claude.json`` has no definition in this app's file, so there is no
    place to put a rate for it that is not a write to someone else's grant of reach. The row still
    shows — that is the point of listing it — and the boxes are not rendered on it, which is what
    the panel does with the refusal rather than the reason for it.
    """
    client, store, owner = build_mcp_client(
        tmp_path,
        discovered=(
            ServerSpec(name="playwright", command="node", args=("cli.js",), source="browser"),
        ),
    )

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {
                "type": "mcp.set_limits",
                "name": "playwright",
                "max_concurrent": 1,
                "min_gap_ms": 2000,
            }
        )
        refused = read_until(ws, "mcp.rejected")

    assert refused["payload"]["fields"] == ["name"]
    assert "the file that declares it" in refused["payload"]["reason"]
    assert owner.limited == [], "no number reached a gate this build has no standing to set"
    assert store.entries() == (), "and nothing was written as a definition of our own"


def test_a_rate_number_the_wire_will_not_take_names_its_own_box(tmp_path: Path):
    """A number past the bound is refused by the envelope, and says which box it came from.

    The panel caps its inputs too, so this is the path a hand-typed frame takes — and the reason the
    bound lives on the command as well as in the store is that a value which never parses cannot be
    checked by the code that would have written it.
    """
    client, store, owner = build_mcp_client(
        tmp_path, seed=(OwnServer(name="one", command="npx", args=("a-mcp==1.0.0",)),)
    )

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {"type": "mcp.set_limits", "name": "one", "max_concurrent": 999, "min_gap_ms": 0}
        )
        failed = read_until(ws, "command.failed")

    assert failed["payload"]["command"] == "mcp.set_limits"
    assert failed["payload"]["reason"].startswith("max_concurrent was not accepted")
    assert owner.limited == []
    saved = store.get("one")
    assert saved is not None and saved.limits() == ServerLimits(), "nothing was written"


def test_switching_a_tool_off_takes_it_out_of_the_offer_and_writes_the_veto(tmp_path: Path):
    """One click: the file, the process and the row all move, and all say the same thing.

    The row carries three fields because they answer three questions. ``enabled`` is what the
    person asked for, ``offered`` is what the model is being shown, and ``reason`` is which gate
    stopped it when those two disagree. A panel that showed only one of them would have to hide
    the switches that do nothing — and a hidden switch is a feature the person cannot find.
    """
    client, store, owner = build_mcp_client(
        tmp_path,
        seed=(OwnServer(name="playwright", command="npx", args=("mcp@0.0.83",)),),
        advertised={
            "playwright": [advertised_tool("browser_navigate"), advertised_tool("browser_snapshot")]
        },
    )

    with client, open_socket(client) as ws:
        hello = ws.receive_json()
        before = {(r["server"], r["tool"]): r for r in hello["payload"]["mcp"]["tools"]}
        assert before[("playwright", "browser_navigate")]["offered"] is True
        assert before[("playwright", "browser_navigate")]["reason"] == ""

        ws.send_json(
            {
                "type": "mcp.set_tool_enabled",
                "server": "playwright",
                "tool": "browser_navigate",
                "enabled": False,
            }
        )
        painted = read_until(ws, "mcp.servers")
        # Read the file between the two commands: the second one takes the name back out, so
        # checking afterwards would only prove the round trip ends empty.
        vetoed = store.disabled_tools
        ws.send_json(
            {
                "type": "mcp.set_tool_enabled",
                "server": "playwright",
                "tool": "browser_navigate",
                "enabled": True,
            }
        )
        back_on = read_until(ws, "mcp.servers")
        restored = store.disabled_tools

    assert painted["payload"]["applied"] == "live", "the model loses the tool now, not at a restart"
    painted_rows = {(row["server"], row["tool"]): row for row in painted["payload"]["tools"]}
    switched = painted_rows["playwright", "browser_navigate"]
    assert (switched["enabled"], switched["offered"], switched["reason"]) == (
        False,
        False,
        "off",
    )
    assert painted_rows["playwright", "browser_snapshot"]["offered"] is True, (
        "and the tool that was not clicked is untouched"
    )
    assert vetoed == {"playwright": ("browser_navigate",)}, "the decision is in this app's own file"

    again = {(row["server"], row["tool"]): row for row in back_on["payload"]["tools"]}
    back = again["playwright", "browser_navigate"]
    assert (back["enabled"], back["offered"], back["reason"]) == (True, True, "")
    assert restored == {}, "and switching it back on takes the name out of the file"
    assert owner.tools_changed == [
        ("playwright", "browser_navigate", False),
        ("playwright", "browser_navigate", True),
    ]


def test_a_tool_switch_for_a_name_that_was_never_advertised_is_refused(tmp_path: Path):
    """A typo is answered, not filed away.

    A veto list is read on every start for as long as the file exists. A name in it that never
    matched anything reads, for years, like a decision somebody made on purpose — which is why
    the check runs against the rows the panel is showing rather than against nothing.
    """
    client, store, owner = build_mcp_client(
        tmp_path,
        advertised={"playwright": [advertised_tool("browser_navigate")]},
    )

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {
                "type": "mcp.set_tool_enabled",
                "server": "playwright",
                "tool": "browser_navigat",
                "enabled": False,
            }
        )
        refused = read_until(ws, "mcp.rejected")

    assert refused["payload"]["fields"] == ["tool"]
    assert "has advertised no tool named" in refused["payload"]["reason"]
    assert store.disabled_tools == {}
    assert owner.tools_changed == []


def test_a_server_that_never_answered_has_no_tool_rows_to_switch(tmp_path: Path):
    """The switches come from what a server advertised, not from what a file claims about it.

    A definition on disk says nothing about the tools it would offer, and a panel that drew a
    switch per guess would offer controls that answer "no such tool" when clicked. The server is
    still listed — with its own start switch — because that much the file does know.
    """
    client, _store, _owner = build_mcp_client(
        tmp_path,
        seed=(OwnServer(name="playwright", command="npx", args=("mcp@0.0.83",)),),
    )

    with client, open_socket(client) as ws:
        hello = ws.receive_json()

    panel = hello["payload"]["mcp"]
    assert panel["tools"] == []
    assert [entry["name"] for entry in panel["servers"]] == ["playwright"]


def _grant_frames(
    ws: Any, server: str, tool: str, granted: bool
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Send one grant and return its two answers: the settings frame, then the repaint."""

    ws.send_json({"type": "mcp.grant_tool", "server": server, "tool": tool, "granted": granted})
    staged = read_until(ws, "settings.updated")
    return staged, read_until(ws, "mcp.servers")


def test_the_allow_button_stages_both_entries_and_offers_nothing_yet(tmp_path: Path):
    """The click writes two names to this app's own file, and changes nothing in this session.

    That split is the whole design (ADR-108). The panel had been printing a sentence that named two
    configuration keys beside a button that wrote no file; now it writes them — and the tool is
    still refused, because both keys are restart-required and ``SettingsService`` keeps a staged
    value out of the running configuration on purpose. A page's script still cannot widen the
    permission table of the process serving it; a person can queue a widening for the next process
    and see it waiting.
    """
    client, _store, _owner = build_mcp_client(
        tmp_path,
        with_settings=True,
        advertised={
            "playwright": [advertised_tool("browser_evaluate"), advertised_tool("browser_navigate")]
        },
    )

    with client, open_socket(client) as ws:
        hello = ws.receive_json()
        before = {(r["server"], r["tool"]): r for r in hello["payload"]["mcp"]["tools"]}
        assert (before["playwright", "browser_evaluate"]["offered"],
                before["playwright", "browser_evaluate"]["reason"]) == (False, "code-execution")

        staged, painted = _grant_frames(ws, "playwright", "browser_evaluate", True)

    assert staged["payload"]["changed"] == {}, "nothing is applied to this process"
    assert sorted(staged["payload"]["staged"]) == ["mcp.register_tools", "permissions.allow"]
    assert staged["payload"]["staged"]["mcp.register_tools"] == ["playwright:browser_evaluate"]
    assert staged["payload"]["staged"]["permissions.allow"] == ["playwright_browser_evaluate"]
    assert painted["payload"]["applied"] == "grant", (
        "not `restart`: that word means the tool servers pick a definition up when they next "
        "start, and these two lists are read once, when this process builds its registry"
    )
    rows = {(r["server"], r["tool"]): r for r in painted["payload"]["tools"]}
    assert (rows["playwright", "browser_evaluate"]["offered"],
            rows["playwright", "browser_evaluate"]["reason"]) == (
        False,
        "code-execution",
    ), "the row keeps saying it is refused, because in this process it still is"

    written = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert written == {
        "mcp": {"register_tools": ["playwright:browser_evaluate"]},
        "permissions": {"allow": ["playwright_browser_evaluate"]},
    }, "the file is nested, so a person opening it sees two tables and not two dotted keys"


def test_the_next_launch_reads_the_staged_pair_and_the_tool_is_offered_and_allowed(
    tmp_path: Path,
):
    """The staged pair has to survive the fold and then satisfy both gates, or the button lies.

    A grant that lands in a file no launch reads is a control that does nothing, and one that lands
    in a spelling the registry or the policy will not match is the same defect wearing a checkmark.
    So this reads the file the click wrote the way ``__main__`` reads it at startup, hands the
    folded values to the two objects that decide, and asks whether the tool is offered and whether
    a call against it is allowed.
    """
    client, _store, _owner = build_mcp_client(
        tmp_path,
        with_settings=True,
        advertised={"playwright": [advertised_tool("browser_evaluate")]},
    )
    with client, open_socket(client) as ws:
        ws.receive_json()
        _grant_frames(ws, "playwright", "browser_evaluate", True)

    startup = load_config(tmp_path / "absent.toml", env={})
    folded = fold_overlay(startup, overlay_patch(tmp_path / "settings.json", startup))
    assert folded.mcp.register_tools == ("playwright:browser_evaluate",)
    assert folded.permissions.allow == ("playwright_browser_evaluate",)

    registry = ToolRegistry(register=folded.mcp.register_tools)
    registry.replace_server("playwright", [advertised_tool("browser_evaluate")])
    spec = registry.resolve("playwright_browser_evaluate")
    assert spec is not None, "the registered name is the one the next launch will offer"
    assert Policy(allow=folded.permissions.allow).decide(spec) == (
        "allow",
        "[permissions].allow names 'playwright_browser_evaluate'",
    )


def test_a_second_grant_joins_the_list_the_first_one_staged(tmp_path: Path):
    """Two clicks stack, because a settings patch replaces a list rather than appending to it.

    The second grant has to read the *staged* list, not the running one: the first name sits in
    ``pending_restart()`` and nowhere in this process's configuration. Reading the running config
    would write a list holding only the second name, and the first click would silently undo itself.
    """
    client, _store, _owner = build_mcp_client(
        tmp_path,
        with_settings=True,
        advertised={
            "playwright": [
                advertised_tool("browser_evaluate"),
                advertised_tool("browser_run_code_unsafe"),
            ]
        },
    )
    with client, open_socket(client) as ws:
        ws.receive_json()
        _grant_frames(ws, "playwright", "browser_evaluate", True)
        _grant_frames(ws, "playwright", "browser_run_code_unsafe", True)

    written = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert written["mcp"]["register_tools"] == [
        "playwright:browser_evaluate",
        "playwright:browser_run_code_unsafe",
    ]
    assert written["permissions"]["allow"] == [
        "playwright_browser_evaluate",
        "playwright_browser_run_code_unsafe",
    ]


def test_a_grant_keeps_every_name_the_build_was_already_running_with(tmp_path: Path):
    """A name already in the file from a hand-written config survives a click on a different row.

    "Allow this tool" must not mean "and forget the three you allowed last month". The running lists
    are the base the new entry joins, and the file is written back whole.
    """
    client, _store, _owner = build_mcp_client(
        tmp_path,
        with_settings=True,
        config_toml=(
            "[mcp]\nregister_tools = [\"playwright:browser_run_code_unsafe\"]\n"
            "\n[permissions]\nallow = [\"playwright_browser_run_code_unsafe\"]\n"
        ),
        advertised={
            "playwright": [
                advertised_tool("browser_evaluate"),
                advertised_tool("browser_run_code_unsafe"),
            ]
        },
    )
    with client, open_socket(client) as ws:
        hello = ws.receive_json()
        before = {(r["server"], r["tool"]): r for r in hello["payload"]["mcp"]["tools"]}
        assert (before["playwright", "browser_run_code_unsafe"]["offered"],
                before["playwright", "browser_run_code_unsafe"]["reason"]) == (True, ""), (
            "the hand-written pair really did take effect at this launch"
        )
        _grant_frames(ws, "playwright", "browser_evaluate", True)

    written = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert written["mcp"]["register_tools"] == [
        "playwright:browser_run_code_unsafe",
        "playwright:browser_evaluate",
    ]
    assert written["permissions"]["allow"] == [
        "playwright_browser_run_code_unsafe",
        "playwright_browser_evaluate",
    ]


def test_revoking_a_grant_takes_both_names_back_out(tmp_path: Path):
    """The same button, pressed on a row that is waiting, withdraws the decision from both lists.

    Withdrawal is the case ``settings.py`` already calls out: it stages nothing new and changes
    nothing live, so the whole pending set travels on the frame rather than a delta — otherwise a
    second window would keep showing a row as allowed.
    """
    client, _store, _owner = build_mcp_client(
        tmp_path,
        with_settings=True,
        advertised={"playwright": [advertised_tool("browser_evaluate")]},
    )
    with client, open_socket(client) as ws:
        ws.receive_json()
        _grant_frames(ws, "playwright", "browser_evaluate", True)
        withdrawn, _paint = _grant_frames(ws, "playwright", "browser_evaluate", False)

    assert withdrawn["payload"]["pending"] == {}, "the restart offer goes away with the last name"
    # The overlay comes back empty rather than holding two empty lists. A staged value equal to what
    # this process already runs with is not a change, and ``settings.py`` withdraws it — which is
    # also how a withdrawal undoes a restart offer with no "discard" control to explain.
    written = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert written == {}


def test_a_grant_for_a_name_no_server_advertised_is_refused(tmp_path: Path):
    """A typo is answered to the person's face, not filed into a permission list.

    A name in ``[permissions].allow`` is read on every launch for as long as the file exists. One
    that never matched anything reads, for years, like a decision somebody made on purpose.
    """
    client, _store, _owner = build_mcp_client(
        tmp_path,
        with_settings=True,
        advertised={"playwright": [advertised_tool("browser_evaluate")]},
    )
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {
                "type": "mcp.grant_tool",
                "server": "playwright",
                "tool": "browser_evaluat",
                "granted": True,
            }
        )
        refused = read_until(ws, "mcp.rejected")

    assert refused["payload"]["fields"] == ["tool"]
    assert "has advertised no tool named" in refused["payload"]["reason"]
    assert not (tmp_path / "settings.json").exists()


def test_a_grant_for_a_row_held_back_for_another_reason_is_refused(tmp_path: Path):
    """Two lists written and nothing offered is the worst outcome a permission button can have.

    The panel prints several refusals, and only one of them is answered by ``register_tools`` plus
    an allow rule. An unclassified tool is stopped by ``[mcp].classify``, and since ADR-157 the
    panel has its own control that writes that table — the tier picker — so this pair would change
    two lists and leave the verdict exactly where it is. The refusal names both controls that do
    apply instead of staging a pair the next launch would ignore.
    """
    client, _store, _owner = build_mcp_client(
        tmp_path,
        with_settings=True,
        advertised={"playwright": [advertised_tool("mystery_tool")]},
    )
    with client, open_socket(client) as ws:
        hello = ws.receive_json()
        rows = {(r["server"], r["tool"]): r for r in hello["payload"]["mcp"]["tools"]}
        assert rows["playwright", "mystery_tool"]["reason"] == "unclassified"
        ws.send_json(
            {
                "type": "mcp.grant_tool",
                "server": "playwright",
                "tool": "mystery_tool",
                "granted": True,
            }
        )
        refused = read_until(ws, "mcp.rejected")

    assert refused["payload"]["fields"] == ["tool"]
    assert "'unclassified'" in refused["payload"]["reason"]
    assert "[mcp].classify" in refused["payload"]["reason"]
    assert not (tmp_path / "settings.json").exists()


def test_a_name_the_deny_list_already_speaks_for_is_refused(tmp_path: Path):
    """``deny`` beats ``allow``, so staging an allow entry under a deny rule buys nothing.

    The refusal names the rule that outranks it, because the alternative is a button that writes two
    lists, repaints the row as allowed and leaves the tool refused — and the person finds that out
    from a model call, not from the panel.
    """
    client, _store, _owner = build_mcp_client(
        tmp_path,
        with_settings=True,
        config_toml='[permissions]\ndeny = ["playwright_browser_evaluate"]\n',
        advertised={"playwright": [advertised_tool("browser_evaluate")]},
    )
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {
                "type": "mcp.grant_tool",
                "server": "playwright",
                "tool": "browser_evaluate",
                "granted": True,
            }
        )
        refused = read_until(ws, "mcp.rejected")

    assert refused["payload"]["fields"] == ["tool"]
    assert "[permissions].deny already names" in refused["payload"]["reason"]
    assert not (tmp_path / "settings.json").exists()


def test_a_build_with_no_settings_service_refuses_a_grant(tmp_path: Path):
    """A build with nowhere to stage a permission says so, rather than painting a success.

    The definitions file and the settings file are different files, and this command writes the
    second one — so the guard that stops every other ``mcp.*`` command on a build with no
    definitions of its own must not be the one that answers here, and the one that does is named.
    """
    client, _store, _owner = build_mcp_client(
        tmp_path,
        advertised={"playwright": [advertised_tool("browser_evaluate")]},
    )
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {
                "type": "mcp.grant_tool",
                "server": "playwright",
                "tool": "browser_evaluate",
                "granted": True,
            }
        )
        refused = read_until(ws, "mcp.rejected")

    assert "no settings service" in refused["payload"]["reason"]


def _classify_frames(
    ws: Any, server: str, tool: str, effect: str | None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Send one tier write and return its two answers: the settings frame, then the repaint."""

    ws.send_json({"type": "mcp.set_classify", "server": server, "tool": tool, "effect": effect})
    staged = read_until(ws, "settings.updated")
    return staged, read_until(ws, "mcp.servers")


def test_the_tier_picker_stages_one_line_and_this_session_still_refuses_the_tool(
    tmp_path: Path,
):
    """The click finally writes the verdict the refusal has been asking for since ADR-069.

    Every classifier sentence ends in *"add it to [mcp].classify"* and the only writer of that
    table was a text file (ADR-157). Now the panel writes it — and, exactly as for a grant, this
    process goes on refusing the tool: ``mcp.classify`` is restart-required, the patch is staged,
    and a page's script must not widen the table that decides what its own process may do. The
    key is qualified, because a bare ``mystery_tool`` line would classify every server that ever
    advertises that word — the redundancy the picker exists to end, spread instead of ended.
    """
    client, _store, _owner = build_mcp_client(
        tmp_path,
        with_settings=True,
        advertised={"playwright": [advertised_tool("mystery_tool")]},
    )
    with client, open_socket(client) as ws:
        hello = ws.receive_json()
        before = {(r["server"], r["tool"]): r for r in hello["payload"]["mcp"]["tools"]}
        assert (before["playwright", "mystery_tool"]["offered"],
                before["playwright", "mystery_tool"]["reason"]) == (False, "unclassified")

        staged, painted = _classify_frames(ws, "playwright", "mystery_tool", "read-only")

    assert staged["payload"]["changed"] == {}, "nothing is applied to this process"
    # Since ADR-198 the running table is the shipped 96-verdict map, and a dict-valued settings
    # patch stages the WHOLE new table (a saved map replaces the default wholesale) — so the
    # staged entry is that map with the picker's line added, not the line alone.
    assert staged["payload"]["staged"] == {
        "mcp.classify": {**DEFAULT_CLASSIFICATION, "playwright:mystery_tool": "read-only"}
    }
    assert painted["payload"]["applied"] == "grant", (
        "the same fourth value as a grant: saved in the settings file, waiting for this process "
        "to restart — restarting a tool server would not read this table"
    )
    rows = {(r["server"], r["tool"]): r for r in painted["payload"]["tools"]}
    assert (rows["playwright", "mystery_tool"]["offered"],
            rows["playwright", "mystery_tool"]["reason"]) == (
        False,
        "unclassified",
    ), "the row keeps saying it is refused, because in this process it still is"

    written = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert written == {
        "mcp": {"classify": {**DEFAULT_CLASSIFICATION, "playwright:mystery_tool": "read-only"}}
    }, "nested, and the key spelled the way mcp/registry.py reads overrides"


def test_a_staged_tier_survives_the_fold_and_the_next_launch_offers_and_asks(
    tmp_path: Path,
):
    """The staged line has to survive the startup fold and then satisfy the gate that reads it.

    A verdict that lands in a file no launch reads is a control that does nothing. So this reads
    the file the click wrote the way ``__main__`` reads it at startup, hands the folded table to
    the registry and the policy, and asks both what they now do with the tool — offering it with
    the tier written, and asking, not allowing, because the tier written was ``destructive``.
    """
    client, _store, _owner = build_mcp_client(
        tmp_path,
        with_settings=True,
        advertised={"playwright": [advertised_tool("mystery_tool")]},
    )
    with client, open_socket(client) as ws:
        ws.receive_json()
        _classify_frames(ws, "playwright", "mystery_tool", "destructive")

    startup = load_config(tmp_path / "absent.toml", env={})
    folded = fold_overlay(startup, overlay_patch(tmp_path / "settings.json", startup))
    # The file's map replaces the shipped default wholesale (ADR-198), so what arrives whole at
    # the next launch is the shipped verdicts with this one line added on top.
    assert folded.mcp.classify == {
        **DEFAULT_CLASSIFICATION,
        "playwright:mystery_tool": "destructive",
    }

    registry = ToolRegistry(classify_overrides=folded.mcp.classify)
    registry.replace_server("playwright", [advertised_tool("mystery_tool")])
    spec = registry.resolve("playwright_mystery_tool")
    assert spec is not None, "the next launch offers the tool the picker classified"
    assert spec.effect == "destructive"
    decision, reason = Policy().decide(spec)
    assert decision == "confirm", "the tier is not a colour on a chip; it is the call's gate"
    assert reason


def test_a_second_classification_joins_the_dict_the_first_one_staged(tmp_path: Path):
    """Two picks stack, because a settings patch replaces a dict rather than appending a key.

    The second write reads the *staged* table, not the running one — the same lesson ADR-108
    learned for the grant lists: a click that read only this process's configuration would write
    a table holding only its own key and silently undo the first.
    """
    client, _store, _owner = build_mcp_client(
        tmp_path,
        with_settings=True,
        advertised={
            "playwright": [advertised_tool("mystery_tool"), advertised_tool("mystery_tool_two")]
        },
    )
    with client, open_socket(client) as ws:
        ws.receive_json()
        _classify_frames(ws, "playwright", "mystery_tool", "read-only")
        _second_staged, _second_paint = _classify_frames(
            ws, "playwright", "mystery_tool_two", "destructive"
        )

    written = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert written == {
        "mcp": {
            "classify": {
                **DEFAULT_CLASSIFICATION,
                "playwright:mystery_tool": "read-only",
                "playwright:mystery_tool_two": "destructive",
            }
        }
    }


def test_unset_takes_the_staged_line_back_out(tmp_path: Path):
    """Disallow is *unset*: the line goes, and the floor it falls back to is the shipped one.

    The picker never writes a worse verdict than refusal into the file — taking the line back out
    leaves the tool to the shipped table, or to refused when nothing else names it. This checks
    the staged answer and the file; the *falling back* belongs to the next launch and to the
    registry's own unread-name test.
    """
    client, _store, _owner = build_mcp_client(
        tmp_path,
        with_settings=True,
        advertised={"playwright": [advertised_tool("mystery_tool")]},
    )
    with client, open_socket(client) as ws:
        ws.receive_json()
        _classify_frames(ws, "playwright", "mystery_tool", "read-only")
        unset_staged, _paint = _classify_frames(ws, "playwright", "mystery_tool", None)

    # The withdrawal rides the settings service's own undo rule, not a new one: staging the value
    # this process already runs with — since ADR-198 the shipped 96-verdict map itself, which the
    # unset's new table equals once its only added line is taken back out — stages nothing and
    # drops any entry that was waiting. So the honest answer is an
    # empty staged delta, an empty pending surface (what the second window needs to clear its row),
    # and a settings file with no classify key at all — not a key mapped to an empty dict, which
    # would be this app's opinion about a tool it never named.
    assert unset_staged["payload"]["staged"] == {}
    assert unset_staged["payload"]["pending"] == {}
    written = json.loads((tmp_path / "settings.json").read_text(encoding="utf-8"))
    assert written == {}


def test_unsetting_a_line_this_app_never_wrote_is_refused(tmp_path: Path):
    """No silent success for a take-back of nothing — and the shipped table is not this control's.

    The honest no names what still refuses the tool: the built-in verdict or the missing one. A
    button that reported success here would imply this app's file had spoken first, and it did not.
    """
    client, _store, _owner = build_mcp_client(
        tmp_path,
        with_settings=True,
        advertised={"playwright": [advertised_tool("mystery_tool")]},
    )
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {
                "type": "mcp.set_classify",
                "server": "playwright",
                "tool": "mystery_tool",
                "effect": None,
            }
        )
        refused = read_until(ws, "mcp.rejected")

    assert refused["payload"]["fields"] == ["tool"]
    assert "no line to take back" in refused["payload"]["reason"]
    assert not (tmp_path / "settings.json").exists()


def test_setting_the_tier_that_is_already_staged_is_refused(tmp_path: Path):
    """A no-op write refused by name, so a double click reads as a double click."""
    client, _store, _owner = build_mcp_client(
        tmp_path,
        with_settings=True,
        advertised={"playwright": [advertised_tool("mystery_tool")]},
    )
    with client, open_socket(client) as ws:
        ws.receive_json()
        _classify_frames(ws, "playwright", "mystery_tool", "read-only")
        ws.send_json(
            {
                "type": "mcp.set_classify",
                "server": "playwright",
                "tool": "mystery_tool",
                "effect": "read-only",
            }
        )
        refused = read_until(ws, "mcp.rejected")

    assert "already maps 'playwright:mystery_tool' to 'read-only'" in refused["payload"]["reason"]


def test_a_classification_for_a_tool_that_was_never_advertised_is_refused(tmp_path: Path):
    """The same face-to-face typo guard the grant pair has: rows come from what answered."""
    client, _store, _owner = build_mcp_client(
        tmp_path,
        with_settings=True,
        advertised={"playwright": [advertised_tool("mystery_tool")]},
    )
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {
                "type": "mcp.set_classify",
                "server": "playwright",
                "tool": "mystery_took",
                "effect": "read-only",
            }
        )
        refused = read_until(ws, "mcp.rejected")

    assert "has advertised no tool named" in refused["payload"]["reason"]
    assert not (tmp_path / "settings.json").exists()


def test_a_tier_outside_the_five_never_reaches_the_handler(tmp_path: Path):
    """The effect is a Literal at the frame boundary, so a wrong word fails on the wire.

    The five tiers are what ``permissions/policy.py`` decides from; a sixth spelling would be a
    decision no gate reads. The answer names the five, because the person pressing something
    deserves to learn what the box takes, not only that it took nothing.
    """
    client, _store, _owner = build_mcp_client(
        tmp_path,
        with_settings=True,
        advertised={"playwright": [advertised_tool("mystery_tool")]},
    )
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {
                "type": "mcp.set_classify",
                "server": "playwright",
                "tool": "mystery_tool",
                "effect": "banana",
            }
        )
        failed = read_until(ws, "command.failed")

    assert failed["payload"]["command"] == "mcp.set_classify"
    assert "'read-only'" in failed["payload"]["reason"]
    # The sentence names the five accepted tiers and does not quote the page's word back: the
    # frame goes to every window, and the offending input came from one of them — the same reason
    # ``command_rejection`` truncates pydantic messages that echo their input.
    assert "banana" not in failed["payload"]["reason"]
    assert not (tmp_path / "settings.json").exists()


def test_the_picker_can_overrule_a_shipped_classification(tmp_path: Path):
    """The person's written verdict outranks the table this build shipped — by doctrine, since 069.

    ``browser_navigate`` ships as ``reversible-write``; this classifies it ``destructive``. The
    fold, the registry and the policy are then read back: the next launch offers the tool and
    *asks* about every call. What the picker can tighten it can also loosen — which is exactly why
    the log line carries the tier's consequence rather than only its name.
    """
    client, _store, _owner = build_mcp_client(
        tmp_path,
        with_settings=True,
        advertised={"playwright": [advertised_tool("browser_navigate")]},
    )
    with client, open_socket(client) as ws:
        hello = ws.receive_json()
        rows = {(r["server"], r["tool"]): r for r in hello["payload"]["mcp"]["tools"]}
        assert rows["playwright", "browser_navigate"]["effect"] == "reversible-write"
        _classify_frames(ws, "playwright", "browser_navigate", "destructive")

    startup = load_config(tmp_path / "absent.toml", env={})
    folded = fold_overlay(startup, overlay_patch(tmp_path / "settings.json", startup))
    # Replaced wholesale again (ADR-198): the shipped map rides the file, and this row is what
    # the next launch reads for browser_navigate — the overrule IS the added line.
    assert folded.mcp.classify == {
        **DEFAULT_CLASSIFICATION,
        "playwright:browser_navigate": "destructive",
    }

    registry = ToolRegistry(classify_overrides=folded.mcp.classify)
    registry.replace_server("playwright", [advertised_tool("browser_navigate")])
    spec = registry.resolve("playwright_browser_navigate")
    assert spec is not None and spec.effect == "destructive"
    assert Policy().decide(spec)[0] == "confirm"


def test_the_classify_capability_tracks_the_settings_file_a_tier_would_stage_into(
    tmp_path: Path,
):
    """The picker draws only where a settings file exists to stage into (ADR-157).

    The command's first guard is the settings service and its second is the advertised-tool
    surface; the capability carries exactly that pair, so a window never draws a control whose
    answer is "this build has nowhere to write that".
    """
    with_file, _store, _owner = build_mcp_client(
        tmp_path,
        with_settings=True,
        advertised={"playwright": [advertised_tool("mystery_tool")]},
    )
    with with_file, open_socket(with_file) as ws:
        hello = ws.receive_json()["payload"]
    assert "mcp.classify" in hello["capabilities"]

    without, _store, _owner = build_mcp_client(
        tmp_path / "no-settings",
        advertised={"playwright": [advertised_tool("mystery_tool")]},
    )
    with without, open_socket(without) as ws:
        bare = ws.receive_json()["payload"]
    assert "mcp.classify" not in bare["capabilities"]


def test_a_head_grant_moves_the_file_the_registry_and_the_painted_row_together(tmp_path: Path):
    """One click on the "Head" switch, read back from all three places it has to agree (ADR-092).

    The chip is on ``head`` here, which is the only state where the switch means anything: the
    panel opens with the row held back — ``offered`` false, ``reason`` "head mode" — and granting
    puts the tool back in the model's offer without touching the connection. The file is read
    between the two commands for the same reason the tool-switch test reads it there: checking
    only at the end would prove the round trip ends empty, not that the decision was written.
    """
    client, store, owner = build_mcp_client(
        tmp_path,
        seed=(OwnServer(name="search", command="npx", args=("mcp@0.0.83",)),),
        advertised={
            "search": [advertised_tool("browser_navigate"), advertised_tool("browser_snapshot")]
        },
        headed=True,
    )

    with client, open_socket(client) as ws:
        hello = ws.receive_json()
        panel = hello["payload"]["mcp"]
        by_name = {entry["name"]: entry for entry in panel["servers"]}
        assert (by_name["search"]["head_allowed"], by_name["search"]["head_exempt"]) == (
            False,
            False,
        )
        before = {(r["server"], r["tool"]): r for r in panel["tools"]}
        assert (before["search", "browser_navigate"]["offered"],
                before["search", "browser_navigate"]["reason"]) == (False, "head mode")

        ws.send_json({"type": "mcp.set_head", "name": "search", "allowed": True})
        painted = read_until(ws, "mcp.servers")
        granted = store.head_allowed_names
        ws.send_json({"type": "mcp.set_head", "name": "search", "allowed": False})
        back = read_until(ws, "mcp.servers")
        withdrawn = store.head_allowed_names

    assert painted["payload"]["applied"] == "live", "the model gets the tool now, not at a restart"
    rows = {(r["server"], r["tool"]): r for r in painted["payload"]["tools"]}
    assert (rows["search", "browser_navigate"]["offered"],
            rows["search", "browser_navigate"]["reason"]) == (True, "")
    assert granted == frozenset({"search"}), "the decision is in this app's own file"

    again = {(r["server"], r["tool"]): r for r in back["payload"]["tools"]}
    assert (again["search", "browser_navigate"]["offered"],
            again["search", "browser_navigate"]["reason"]) == (False, "head mode")
    assert withdrawn == frozenset(), "and taking it back removes the name from the file"
    assert owner.heads_changed == [("search", True), ("search", False)]


def test_a_watched_surface_answered_on_the_wire_writes_the_mirror_key_and_not_the_grant(
    tmp_path: Path,
):
    """ADR-110 on the wire: the exempt rows take the click, and the key they write is the other one.

    Both rows here start allowed with nothing written anywhere — the browser row exempt by name,
    the desktop row exempt off its advertisement — so the hello paints both switches **on**. The
    click on the desktop row writes ``head_refused``, its tools come out of the offer while the
    chip is on ``head``, and switching it back removes the name instead of emptying the list.
    ``head_allowed`` stays empty the whole way: a watched surface never enters the grant list, and
    that is the drift this test exists to catch, because the two lists mean opposite things.
    """
    client, store, owner = build_mcp_client(
        tmp_path,
        seed=(OwnServer(name="windows", command="uvx", args=("windows-mcp==0.8.8",)),),
        discovered=(
            ServerSpec(name="playwright", command="node", args=("cli.js",), source="browser"),
        ),
        advertised={"windows": [advertised_tool("ControlStatus"), advertised_tool("Click")]},
        head_exempt=("playwright",),
        headed=True,
    )

    with client, open_socket(client) as ws:
        hello = ws.receive_json()
        panel = hello["payload"]["mcp"]
        by_name = {entry["name"]: entry for entry in panel["servers"]}
        assert (by_name["playwright"]["head_exempt"], by_name["playwright"]["head_allowed"]) == (
            True,
            True,
        ), "the browser row ships with its switch on"
        assert (by_name["windows"]["head_exempt"], by_name["windows"]["head_allowed"]) == (
            True,
            True,
        ), "and so does a desktop row nobody has touched"
        before = {(r["server"], r["tool"]): r for r in panel["tools"]}
        assert (before["windows", "Click"]["offered"],
                before["windows", "Click"]["reason"]) == (True, "")

        ws.send_json({"type": "mcp.set_head", "name": "windows", "allowed": False})
        refused = read_until(ws, "mcp.servers")
        written = store.head_refused_names
        grants = store.head_allowed_names

        ws.send_json({"type": "mcp.set_head", "name": "windows", "allowed": True})
        restored = read_until(ws, "mcp.servers")
        cleared = store.head_refused_names

    rows = {(r["server"], r["tool"]): r for r in refused["payload"]["tools"]}
    assert refused["payload"]["applied"] == "live", "the model loses the tool now, not at a restart"
    assert (rows["windows", "Click"]["offered"],
            rows["windows", "Click"]["reason"]) == (False, "head mode")
    assert written == frozenset({"windows"}), "the mirror key, not the grant"
    assert grants == frozenset(), "a watched surface never enters the grant list"

    back = {(r["server"], r["tool"]): r for r in restored["payload"]["tools"]}
    assert (back["windows", "Click"]["offered"],
            back["windows", "Click"]["reason"]) == (True, "")
    assert cleared == frozenset(), "switching it back removes the name instead of emptying the list"
    assert owner.heads_changed == [("windows", False), ("windows", True)]


def test_a_refusal_written_while_headless_bites_when_the_chip_moves_to_head(tmp_path: Path):
    """The chip re-gates from the file, so both halves travel with it (ADR-110).

    A switch on a watched surface means nothing in headless mode — every server works there — and
    the decision is still kept. Moving the chip to ``head`` is what makes it bite, and it bites
    because the call that moves the gate was handed the refusal list as well as the grant list.
    """
    client, store, owner = build_mcp_client(
        tmp_path,
        seed=(OwnServer(name="windows", command="uvx", args=("windows-mcp==0.8.8",)),),
        advertised={"windows": [advertised_tool("ControlStatus"), advertised_tool("Click")]},
        with_settings=True,
    )

    with client, open_socket(client) as ws:
        hello = ws.receive_json()
        first = {(r["server"], r["tool"]): r for r in hello["payload"]["mcp"]["tools"]}
        assert first["windows", "Click"]["offered"] is True, "headless: the gate holds nothing back"

        ws.send_json({"type": "mcp.set_head", "name": "windows", "allowed": False})
        read_until(ws, "mcp.servers")
        assert store.head_refused_names == frozenset({"windows"})

        ws.send_json({"type": "settings.update", "patch": {"session": {"headed": True}}})
        read_until(ws, "settings.updated")
        gated = read_until(ws, "mcp.servers")

    rows = {(r["server"], r["tool"]): r for r in gated["payload"]["tools"]}
    assert (rows["windows", "Click"]["offered"],
            rows["windows", "Click"]["reason"]) == (False, "head mode"), (
        "the surface the person is watching is the one they refused, and the chip carried that"
    )
    assert owner.modes_changed[-1] == (True, (), ("windows",)), (
        "both lists travelled with the chip"
    )


def test_a_head_grant_for_a_name_the_panel_is_not_showing_is_refused(tmp_path: Path):
    """A typo is answered, not filed away — the same rule the tool switch carries (ADR-092).

    ``head_allowed`` is read on every start for as long as the file exists; a name in it that
    matched nothing would read, for years, like a decision somebody made on purpose.
    """
    client, store, owner = build_mcp_client(tmp_path, headed=True)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.set_head", "name": "no-such-row", "allowed": True})
        refused = read_until(ws, "mcp.rejected")

    assert refused["payload"]["fields"] == ["name"]
    assert "not a server this build is listing" in refused["payload"]["reason"]
    assert store.head_allowed_names == frozenset()
    assert owner.heads_changed == []


def test_moving_the_head_chip_over_the_socket_regates_every_row_and_repaints(
    tmp_path: Path,
):
    """The chip is one control; the gate is the other half of it (ADR-092).

    ``session.headed`` was already live for the shell and the browser window. This is the part
    that reaches the *other* servers: the patch moves the gate under all of them at once, the
    panel repaints in the same breath, and a row granted while the chip is on ``head`` stays
    offered when the chip moves back — the grant and the chip are two questions with one answer
    each.
    """
    client, store, owner = build_mcp_client(
        tmp_path,
        seed=(OwnServer(name="search", command="npx", args=("mcp@0.0.83",)),),
        advertised={"search": [advertised_tool("browser_navigate")]},
        with_settings=True,
    )

    with client, open_socket(client) as ws:
        hello = ws.receive_json()
        first = {(r["server"], r["tool"]): r for r in hello["payload"]["mcp"]["tools"]}
        assert first["search", "browser_navigate"]["offered"] is True, "headless to start"

        ws.send_json({"type": "settings.update", "patch": {"session": {"headed": True}}})
        updated = read_until(ws, "settings.updated")
        gated = read_until(ws, "mcp.servers")
        assert updated["payload"]["changed"] == {"session.headed": True}

        ws.send_json({"type": "mcp.set_head", "name": "search", "allowed": True})
        granted = read_until(ws, "mcp.servers")

        ws.send_json({"type": "settings.update", "patch": {"session": {"headed": False}}})
        read_until(ws, "settings.updated")
        headless = read_until(ws, "mcp.servers")

    rows = {(r["server"], r["tool"]): r for r in gated["payload"]["tools"]}
    assert (rows["search", "browser_navigate"]["offered"],
            rows["search", "browser_navigate"]["reason"]) == (False, "head mode")
    assert gated["payload"]["applied"] == "live"

    back = {(r["server"], r["tool"]): r for r in granted["payload"]["tools"]}
    assert back["search", "browser_navigate"]["offered"] is True

    out = {(r["server"], r["tool"]): r for r in headless["payload"]["tools"]}
    assert (out["search", "browser_navigate"]["offered"],
            out["search", "browser_navigate"]["reason"]) == (True, "")
    assert owner.modes_changed == [(True, (), ()), (False, ("search",), ())], (
        "the chip moved twice, and the second move carried the grant the file holds"
    )
    assert store.head_allowed_names == frozenset({"search"}), (
        "and the chip moving wrote nothing to the definitions file — the grant the person "
        "pressed is still the only one there, and the chip's own state lives in the settings"
    )


def test_removing_a_server_closes_it_and_deletes_the_definition(tmp_path: Path):
    client, store, owner = build_mcp_client(
        tmp_path,
        seed=(OwnServer(name="gone", command="npx", args=("a-mcp==1.0.0",)),),
    )

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.remove", "name": "gone"})
        painted = read_until(ws, "mcp.servers")

    assert painted["payload"]["servers"] == []
    assert [name for name, _reason in owner.stopped] == ["gone"]
    reloaded = McpServerStore(store.path)
    reloaded.load()
    assert reloaded.entries() == ()


def test_removing_a_server_someone_else_defined_is_refused_not_faked(tmp_path: Path):
    """The panel lists read-only servers, so the delete control has to answer, not vanish."""
    client, _store, _owner = build_mcp_client(
        tmp_path,
        discovered=(
            ServerSpec(name="playwright", command="node", args=("cli.js",), source="browser"),
        ),
    )

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.remove", "name": "playwright"})
        refused = read_until(ws, "mcp.rejected")

    assert "another tool's configuration" in refused["payload"]["reason"]


def test_removing_the_row_this_build_assembled_takes_it_out_of_the_list_and_names_it(
    tmp_path: Path,
):
    """One row has no definition to delete, so removing it is a decision about a name (ADR-081).

    ``mcp.remove`` refuses this row, and the panel used to offer only a copy of its command line,
    which is not a way to get rid of a server. What the removal does instead is close the process,
    write the name as one this build neither starts nor lists, and go on naming it below the list —
    because a row the person cannot bring back is a row they can only bring back by editing a file.
    """
    client, store, owner = build_mcp_client(
        tmp_path,
        discovered=(
            ServerSpec(name="playwright", command="node", args=("cli.js",), source="browser"),
        ),
    )

    with client, open_socket(client) as ws:
        hello = ws.receive_json()
        assert [entry["name"] for entry in hello["payload"]["mcp"]["servers"]] == ["playwright"]
        ws.send_json({"type": "mcp.set_dismissed", "name": "playwright", "dismissed": True})
        painted = read_until(ws, "mcp.servers")
        vetoed = store.dismissed_names

    assert painted["payload"]["applied"] == "live", "the row goes now, and the process with it"
    assert painted["payload"]["servers"] == [], "not listed, which is what the removal asked for"
    assert painted["payload"]["dismissed"] == [
        "playwright"
    ], "and the panel still says what it removed"
    assert owner.stopped == [("playwright", "removed from the server panel")], (
        "a log line about a vanished row must not say it was only switched off"
    )
    assert vetoed == frozenset({"playwright"})
    assert store.entries() == (), "no definition was invented to hold the decision"


def test_bringing_the_removed_row_back_lists_it_and_starts_it_again(tmp_path: Path):
    """The second half of the round trip is the reason the first half is allowed.

    This process still holds the command line it last started that server from, so the row comes
    back *and* starts, in the same session, and the file ends with nothing written: a decision that
    was reversed should not leave a name behind matching nothing.
    """
    spec = ServerSpec(name="playwright", command="node", args=("cli.js",), source="browser")
    owner = StubOwner(holding=(spec,))
    client, store, _ = build_mcp_client(tmp_path, discovered=(spec,), owner=owner)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.set_dismissed", "name": "playwright", "dismissed": True})
        gone = read_until(ws, "mcp.servers")
        ws.send_json({"type": "mcp.set_dismissed", "name": "playwright", "dismissed": False})
        back = read_until(ws, "mcp.servers")

    assert gone["payload"]["servers"] == []
    assert [entry["name"] for entry in back["payload"]["servers"]] == ["playwright"]
    assert back["payload"]["dismissed"] == []
    assert back["payload"]["applied"] == "live", "it is running again, not waiting for a restart"
    assert [started.name for started in owner.started] == ["playwright"]
    assert store.dismissed_names == frozenset()


def test_a_brought_back_row_this_process_never_started_says_restart(tmp_path: Path):
    """The row comes back either way; only the start waits, and the panel says which happened.

    A dismissal that was already in the file when this process started means this process never
    held a command line for that name, so there is nothing it can start now. Painting ``live``
    would be the same lie the enable path was fixed for: a saved decision shown as a server.
    """
    client, store, owner = build_mcp_client(
        tmp_path,
        discovered=(
            ServerSpec(name="playwright", command="node", args=("cli.js",), source="browser"),
        ),
    )

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.set_dismissed", "name": "playwright", "dismissed": True})
        read_until(ws, "mcp.servers")
        ws.send_json({"type": "mcp.set_dismissed", "name": "playwright", "dismissed": False})
        back = read_until(ws, "mcp.servers")

    assert [entry["name"] for entry in back["payload"]["servers"]] == ["playwright"]
    assert back["payload"]["applied"] == "restart"
    assert owner.started == [], "nothing was started, and nothing is claimed to have been"
    assert store.dismissed_names == frozenset()


def test_a_row_removed_in_an_earlier_session_is_still_gone_after_a_restart(tmp_path: Path):
    """A dismissal is a decision, so it lives in the file and not in the process.

    Written by a first store rather than by a first client, because what is being checked is the
    read: a name in ``dismissed`` has to be absent from ``servers`` and present in ``dismissed``,
    which is what lets a window opened for the first time offer to bring back a row removed before
    that window existed.
    """
    first = McpServerStore(tmp_path / "mcp_servers.json")
    first.load()
    first.dismiss("playwright", True)

    client, _store, _owner = build_mcp_client(
        tmp_path,
        discovered=(
            ServerSpec(name="playwright", command="node", args=("cli.js",), source="browser"),
        ),
    )
    with client, open_socket(client) as ws:
        hello = ws.receive_json()

    panel = hello["payload"]["mcp"]
    assert panel["servers"] == [], "the row is not redrawn at startup"
    assert panel["dismissed"] == ["playwright"], "and the removal is still named"


def test_removing_a_row_that_has_a_definition_of_its_own_is_refused_toward_its_own_remove(
    tmp_path: Path,
):
    """Two ways to make one row disappear is two ways to disagree about whether it is there.

    A definition this app wrote is deleted by ``mcp.remove``, and that is the control the row
    shows. Dismissing it instead would leave the file holding a definition and a decision that it
    is not to be listed, and a row that returns with the definition the person believed they had
    deleted.
    """
    client, store, _owner = build_mcp_client(
        tmp_path,
        seed=(OwnServer(name="one", command="npx", args=("a-mcp==1.0.0",)),),
    )

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.set_dismissed", "name": "one", "dismissed": True})
        refused = read_until(ws, "mcp.rejected")

    assert refused["payload"]["fields"] == ["name"]
    assert "that row's own remove" in refused["payload"]["reason"]
    assert store.dismissed_names == frozenset()


def test_removing_a_row_found_in_another_tools_configuration_is_refused(tmp_path: Path):
    """The row is a fact about that other tool's file, and this list is the only place it shows.

    A dismissal would be safe in the reach sense — it only ever narrows what starts — and that is
    not the reason for refusing it. The reason is that the panel is where a server declared in
    ``~/.claude.json`` is visible at all, and a person who cannot see it cannot work out why the
    tools it offers are missing. The switch on such a row is the control, and the row stays.
    """
    client, store, _owner = build_mcp_client(
        tmp_path,
        discovered=(
            ServerSpec(name="github", command="docker", args=("run",), source="claude-user"),
        ),
    )

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.set_dismissed", "name": "github", "dismissed": True})
        refused = read_until(ws, "mcp.rejected")

    assert refused["payload"]["fields"] == ["name"]
    assert "reads and never writes" in refused["payload"]["reason"]
    assert store.dismissed_names == frozenset()


def test_dismissing_a_name_the_panel_is_not_showing_is_refused(tmp_path: Path):
    """A name that matches nothing sits in the file for years, reading like a decision."""
    client, store, _owner = build_mcp_client(tmp_path)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.set_dismissed", "name": "playwright", "dismissed": True})
        refused = read_until(ws, "mcp.rejected")

    assert refused["payload"]["fields"] == ["name"]
    assert "is listed by this build" in refused["payload"]["reason"]
    assert store.dismissed_names == frozenset()


def test_bringing_back_a_name_that_was_never_removed_is_refused(tmp_path: Path):
    """The other direction is checked too, so a stale panel answers rather than writing."""
    client, store, owner = build_mcp_client(
        tmp_path,
        discovered=(
            ServerSpec(name="playwright", command="node", args=("cli.js",), source="browser"),
        ),
    )

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.set_dismissed", "name": "playwright", "dismissed": False})
        refused = read_until(ws, "mcp.rejected")

    assert refused["payload"]["fields"] == ["name"]
    assert "is not dismissed" in refused["payload"]["reason"]
    assert store.dismissed_names == frozenset()
    assert owner.started == []


def test_a_mcp_command_on_a_build_with_no_store_answers_instead_of_going_silent(tmp_path: Path):
    """A click that does nothing is the failure mode the protocol exists to avoid."""
    bus = EventBus(replay_size=64)
    provider = FakeProvider([])
    runtime = TurnRuntime(provider, bus, health_interval_s=0.05)
    app = create_app(
        runtime=runtime,
        bus=bus,
        provider=provider,
        token=TOKEN,
        capabilities=("chat.stream",),
    )

    with TestClient(app) as client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.list"})
        answer = read_until(ws, "mcp.rejected")

    assert "no tool-server definitions" in answer["payload"]["reason"]


def test_a_malformed_mcp_frame_is_refused_and_the_socket_survives(tmp_path: Path):
    """An uppercase name never reaches the store, and the next command still works."""
    client, store, owner = build_mcp_client(tmp_path)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {"type": "mcp.add", "name": "Bad Name", "command": "npx", "args": ["x==1.0.0"]}
        )
        ws.send_json({"type": "mcp.list"})
        answer = read_until(ws, "mcp.servers")

    assert answer["payload"]["servers"] == []
    assert store.entries() == ()
    assert owner.started == []


def test_the_server_panel_is_replayed_to_a_window_that_opens_late(tmp_path: Path):
    """Two windows, one change: the second has to show what the first did.

    The panel is a surface, not a reply, so it is replayed like the transcript and the memory —
    otherwise a window opened after the change shows an empty list and the user adds the server
    twice.
    """
    client, _store, _owner = build_mcp_client(tmp_path)

    with client, open_socket(client) as first:
        first.receive_json()
        first.send_json({"type": "mcp.add", "name": "one", "command": "npx", "args": ["a==1.0.0"]})
        read_until(first, "mcp.servers")
        with open_socket(client) as second:
            hello = second.receive_json()

    assert [entry["name"] for entry in hello["payload"]["mcp"]["servers"]] == ["one"]


# ------------------------------------------------------- the public registry, over the wire


def registry_answering(entries: list[dict[str, Any]]) -> RegistryCatalog:
    """The product's own lookup code, over a transport that answers from a fixed page.

    Not a stub of the lookup: the filter, the argument order and the pin check are the parts worth
    breaking, and a fake catalog would test the wiring and nothing else. The fixtures are the ones
    copied out of live answers in ``tests/test_mcp_catalog.py``.
    """
    def answer(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"servers": entries, "metadata": {"count": len(entries)}})

    return RegistryCatalog(client=httpx.AsyncClient(transport=httpx.MockTransport(answer)))


def test_a_registry_search_answers_with_a_frame_of_its_own_and_writes_nothing(tmp_path: Path):
    """The whole claim of ADR-082 in one frame: a search is a suggestion, not an install.

    Nothing is written, nothing is started, and the panel is not even repainted — the only thing
    that arrives is the answer, with the command line the add form would be filled from.
    """
    from tests.test_mcp_catalog import NPM_WITH_ARGUMENTS

    client, store, owner = build_mcp_client(
        tmp_path, catalog=registry_answering([NPM_WITH_ARGUMENTS])
    )

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.search", "query": "stage1"})
        answer = read_until(ws, "mcp.catalog")

    payload = answer["payload"]
    assert payload["query"] == "stage1"
    assert payload["error"] == ""
    hit = payload["hits"][0]
    assert hit["registry_name"] == "ai.aquex/stage1"
    assert hit["command"] == "npx"
    assert hit["args"] == ["-y", "--package", "@aquex/stage1@0.5.1", "stage1-mcp", "--out"]
    assert any(line.startswith("--out is required") for line in hit["needs"])
    assert hit["problem"] == "", "the store's own pin rule accepts this line"
    assert store.entries() == ()
    assert not store.path.exists(), "a search wrote a definitions file"
    assert owner.started == []


def test_the_frame_carries_the_count_of_what_the_cap_cut(tmp_path: Path):
    """The fifth number has to travel on the frame, or the panel cannot print it (ADR-134).

    Measured on 2026-11-01 in a real window: the browser probe searched ``playwright`` and the panel
    painted "70 entries · 14 servers · 0 this build can neither start nor dial · 12 shown" and
    stopped there — 14 is not 0 + 12. The lookup had computed the cap's share and the frame had not
    carried it, so the sentence drawn from the frame could not say what the lookup knew, and the
    page printed counts that did not add up while looking exactly like counts that did.

    No component test can catch this one: the panel's tests hand it a fixture, and a fixture that
    includes the field proves only that the panel reads it. This is the seam where the number is
    either sent or not sent.
    """
    from maximus.mcp.catalog import MAX_HITS
    from tests.test_mcp_catalog import entry, package

    page = [
        entry(f"io.example/server-{index}", packages=[package("npm", f"server-{index}", "1.0.0")])
        for index in range(MAX_HITS + 3)
    ]
    client, store, owner = build_mcp_client(tmp_path, catalog=registry_answering(page))

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.search", "query": "server"})
        answer = read_until(ws, "mcp.catalog")

    payload = answer["payload"]
    assert payload["shown"] == MAX_HITS, "the list the page is given is still a screenful"
    assert payload["capped"] == 3, "and the servers the cap cut are named rather than left out"
    assert payload["dropped"] + payload["shown"] + payload["capped"] == payload["distinct"], (
        "the counts the page prints have to add up, which is what the fifth one exists for"
    )
    assert store.entries() == () and owner.started == [], "a search still writes and starts nothing"


def test_the_registry_capability_is_offered_only_where_a_result_could_be_added(tmp_path: Path):
    """Three capabilities, three questions: tools, own definitions, and asking the registry.

    A search box on a build with no lookup wired in is a control that answers nothing, so the
    capability is what the panel draws the box from.
    """
    from tests.test_mcp_catalog import PYPI_PLAIN

    with_lookup, _store, _owner = build_mcp_client(
        tmp_path, catalog=registry_answering([PYPI_PLAIN])
    )
    without, _store2, _owner2 = build_mcp_client(tmp_path)

    with with_lookup, open_socket(with_lookup) as ws:
        assert "mcp.registry" in ws.receive_json()["payload"]["capabilities"]
    with without, open_socket(without) as ws:
        assert "mcp.registry" not in ws.receive_json()["payload"]["capabilities"]


def test_a_search_on_a_build_with_no_lookup_answers_that_fact_rather_than_going_quiet(
    tmp_path: Path,
):
    """A click that produces no frame at all is indistinguishable from a dropped connection."""
    client, _store, _owner = build_mcp_client(tmp_path)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.search", "query": "filesystem"})
        answer = read_until(ws, "mcp.catalog")

    assert answer["payload"]["error"] == "unavailable"
    assert answer["payload"]["hits"] == []


def test_a_search_crosses_with_both_kinds_of_hit_and_the_count_of_what_is_left_out(
    tmp_path: Path,
):
    """The filter and its number both travel, because "1 of these is not a server this build can
    run" is the sentence that makes a short list trustworthy.

    Which servers that sentence covers moved on 2026-11-01 (ADR-133): the remote row that used to
    be counted as left out is now a hit carrying a transport and a url, so the entry still dropped
    here is the one offering only ``sse``, and the hit still carrying a problem line is the oci
    package this build has no runner for.
    """
    from tests.test_mcp_catalog import OCI_IMAGE, REMOTE_ONLY, entry

    client, _store, _owner = build_mcp_client(
        tmp_path,
        catalog=registry_answering(
            [
                REMOTE_ONLY,
                OCI_IMAGE,
                entry(
                    "io.example/sse-only",
                    remotes=[{"type": "sse", "url": "https://example.invalid"}],
                ),
            ]
        ),
    )

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.search", "query": "db"})
        answer = read_until(ws, "mcp.catalog")

    payload = answer["payload"]
    counts = (payload["seen"], payload["distinct"], payload["dropped"], payload["shown"])
    assert counts == (3, 3, 1, 2)
    hits = payload["hits"]
    assert len(hits) == 2

    remote = next(hit for hit in hits if hit["transport"] == "streamable-http")
    assert remote["url"] == "https://sh.inference.ac", "the panel needs the address to fill"
    assert remote["command"] == "", "a remote row has no command line to fill a local form with"
    local = next(hit for hit in hits if hit["transport"] == "stdio")
    assert "no runner for a package of type oci" in local["problem"]


def test_a_streamable_http_add_crosses_writes_and_is_handed_an_address(tmp_path: Path):
    """The second half of the same command, end to end (ADR-133).

    The panel's streamable-http form sends this frame, so this is the test that says what the
    author asked for — *"I want to be able to install streamable-http MCP tools"* — actually
    happens: the row is written to this app's own file with its address, the process is handed a
    spec whose transport is the endpoint and whose command is empty, and the repaint carries the
    address back. What it deliberately does **not** do is connect: the owner is a stub, so no
    outbound request leaves this machine. The real dialling is measured against a real loopback
    server in ``tests/test_mcp.py``.
    """
    client, store, owner = build_mcp_client(tmp_path)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {
                "type": "mcp.add",
                "transport": "streamable-http",
                "name": "inference",
                "url": "https://sh.inference.ac/mcp",
                "headers": {"Authorization": "Bearer not-shown-on-the-wire"},
                "note": "someone else's server",
            }
        )
        answer = read_until(ws, "mcp.servers")

    entry = {server["name"]: server for server in answer["payload"]["servers"]}["inference"]
    assert entry["transport"] == "streamable-http"
    assert entry["url"] == "https://sh.inference.ac/mcp"
    assert entry["command"] == ""
    assert entry["header_keys"] == ["Authorization"], "the name of the header, never its value"
    assert "not-shown-on-the-wire" not in json.dumps(answer["payload"])

    assert [spec.name for spec in owner.started] == ["inference"]
    handed = owner.started[0]
    assert handed.transport == "streamable-http"
    assert handed.url == "https://sh.inference.ac/mcp"
    assert handed.command == "", "an endpoint is connected to, not started"
    assert handed.headers == {"Authorization": "Bearer not-shown-on-the-wire"}

    reloaded = McpServerStore(store.path)
    reloaded.load()
    written = reloaded.get("inference")
    assert written is not None, "the definition the panel wrote has to be in the file"
    assert written.url == "https://sh.inference.ac/mcp"
    assert written.transport == "streamable-http"


def test_a_cleartext_address_is_refused_on_the_wire_before_anything_is_dialled(
    tmp_path: Path,
):
    """The store's door and the hub's door are the same rule, and the socket sees the refusal.

    ``http://example.invalid`` is refused for being cleartext to a host that is not this machine,
    not for being unreachable: ``example.invalid`` is reserved by RFC 2606 and the sentence names
    the encryption, not the network. Nothing was written and nothing was asked of the owner, which
    is the part worth pinning — a refusal that arrives after a request was sent is a different
    security story from one that arrives before it.
    """
    client, store, owner = build_mcp_client(tmp_path)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {
                "type": "mcp.add",
                "transport": "streamable-http",
                "name": "cleartext",
                "url": "http://example.invalid/mcp",
            }
        )
        refused = read_until(ws, "mcp.rejected")
        painted = read_until(ws, "mcp.servers")

    assert refused["payload"]["fields"] == ["url"]
    assert "unencrypted" in refused["payload"]["reason"]
    assert painted["payload"]["servers"] == []
    assert store.entries() == ()
    assert owner.started == []


def test_an_add_that_claims_both_transports_is_dropped_and_the_next_one_lands(
    tmp_path: Path,
):
    """One command, two shapes, and the frame that claims both is not interpreted at all.

    ``McpAddCommand``'s own validator refuses a remote add that carries a command, which means the
    frame fails to *parse* — so it is dropped, the same answer a typo in any other command gets,
    rather than answered with ``mcp.rejected``. That is the contract this pins, because it is the
    one a reader would not guess from the refusal sentences elsewhere in this file: the panel cannot
    produce such a frame (each form sends its own half), and a hand-written one leaves the panel
    holding its last honest paint instead of half a definition. The good add after it is what proves
    the socket is still answering.
    """
    client, store, owner = build_mcp_client(tmp_path)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {
                "type": "mcp.add",
                "transport": "streamable-http",
                "name": "both",
                "command": "npx",
                "args": ["some-server==1.0.0"],
                "url": "https://sh.inference.ac/mcp",
            }
        )
        ws.send_json(
            {
                "type": "mcp.add",
                "transport": "streamable-http",
                "name": "inference",
                "url": "https://sh.inference.ac/mcp",
            }
        )
        answer = read_until(ws, "mcp.servers")

    assert [server["name"] for server in answer["payload"]["servers"]] == ["inference"]
    assert [s.name for s in store.entries()] == ["inference"], "a dropped frame must not half-apply"
    assert [spec.name for spec in owner.started] == ["inference"]


def test_a_name_this_machine_already_uses_is_marked_on_the_hit(tmp_path: Path):
    """The derived name is read from the definitions file at search time, not cached with it.

    Measured: registry name tails recur across namespaces, so two hits can want one row name — and
    one of them may already be on this machine.
    """
    from tests.test_mcp_catalog import NPM_WITH_ARGUMENTS

    client, _store, _owner = build_mcp_client(
        tmp_path,
        seed=(OwnServer(name="stage1", command="npx", args=("@aquex/stage1@0.5.1",)),),
        catalog=registry_answering([NPM_WITH_ARGUMENTS]),
    )

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.search", "query": "stage1"})
        answer = read_until(ws, "mcp.catalog")

    assert answer["payload"]["hits"][0]["server_name"] == "stage1"
    assert answer["payload"]["hits"][0]["name_taken"] is True


def test_an_environment_variable_crosses_as_a_name_and_never_as_a_value(tmp_path: Path):
    """The one field on this frame that could reach a process with power is withheld by shape.

    ``env`` on ``mcp.add`` is a mapping of values; ``env`` on ``mcp.catalog`` is a list of names
    with marks. A publisher's own default travels for display and is never what gets written.
    """
    from tests.test_mcp_catalog import NPM_WITH_ENV

    client, _store, _owner = build_mcp_client(tmp_path, catalog=registry_answering([NPM_WITH_ENV]))

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.search", "query": "2kw"})
        answer = read_until(ws, "mcp.catalog")

    env = answer["payload"]["hits"][0]["env"]
    assert env[0] == {
        "name": "AI_2KW_API_KEY",
        "required": True,
        "secret": True,
        "description": "API key for the 2kw.ai platform",
        "default": "",
    }
    assert env[1]["default"] == ""


def test_a_search_is_not_replayed_to_a_window_that_opens_later(tmp_path: Path):
    """``replay=False``: a lookup is an answer to one click, not a condition this process holds.

    A window that opens afterwards would be shown a search someone else ran, with a prefill button
    on each row, for a term nobody in that window typed.
    """
    from tests.test_mcp_catalog import PYPI_PLAIN

    client, _store, _owner = build_mcp_client(tmp_path, catalog=registry_answering([PYPI_PLAIN]))

    with client, open_socket(client) as first:
        first.receive_json()
        first.send_json({"type": "mcp.search", "query": "adeu"})
        answered = read_until(first, "mcp.catalog")

        with client.websocket_connect(f"/ws?ticket={ticket_for(client)}&resume_from=0") as second:
            assert second.receive_json()["type"] == "session.hello"
            seen = drain_replay(second, answered["seq"])
            assert "mcp.catalog" not in seen, seen


def test_a_search_term_longer_than_the_command_allows_is_dropped_and_the_socket_survives(
    tmp_path: Path,
):
    """The 200-character ceiling is on the command, and a command that fails it is dropped.

    ``parse_command`` returns ``None`` for a malformed shape rather than raising — a typo in one
    field must not take the backend down, and neither should a paste — so nothing reaches the
    registry and no frame comes back. The page is the half that stops a long query before it is
    sent (the search box is capped at the same 200); this is the half that proves the drop is not
    fatal.
    """
    client, _store, _owner = build_mcp_client(tmp_path, catalog=registry_answering([]))

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.search", "query": "x" * 400})
        ws.send_json({"type": "mcp.list"})
        answer = read_until(ws, "mcp.servers")

    assert answer["payload"]["servers"] == []


# ------------------------------------------------------------------- the update control (ADR-088)


def index_answering(monkeypatch: pytest.MonkeyPatch, version: str) -> None:
    """Replace the package-index lookup with one answer.

    The socket tests are about the frame and the file, and the lookup is covered against measured
    index documents in ``tests/test_releases.py``. Left alone here it would be a real request to
    pypi.org from a test that is not marked live.
    """

    async def newest(package: Any, **kwargs: Any) -> Any:
        from maximus.mcp.releases import Newest

        return Newest(package=package.name, ecosystem=package.ecosystem, version=version)

    monkeypatch.setattr("maximus.mcp.update.newest", newest)


def test_an_update_answer_arrives_as_its_own_frame_and_the_row_repaints_on_the_new_version(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Two things reach the window, and they say different things.

    The ``mcp.update`` frame is the *why* — the only place the version the index named is ever
    written down. The ``mcp.servers`` repaint is the *what is true now*: the row has to show the
    command line the file holds after the write, not the one it held when the panel opened.
    """
    client, store, _owner = build_mcp_client(
        tmp_path,
        seed=(
            OwnServer(
                name="updatable", command="uvx", args=("updatable-mcp==0.3.2",)
            ),
        ),
    )
    index_answering(monkeypatch, "0.4.0")

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.update", "name": "updatable"})
        frame = read_until(ws, "mcp.update")
        repaint = read_until(ws, "mcp.servers")

    payload = frame["payload"]
    assert payload["name"] == "updatable"
    assert payload["outcome"] == "updated"
    # The argument as the file wrote it before the click, and the index that owns it: a uvx row is a
    # PyPI row. The panel shows this same string on the row itself, so the two are checkable
    # against each other rather than two spellings of one pin.
    assert payload["package"] == "updatable-mcp==0.3.2"
    assert payload["latest"] == "0.4.0"
    assert payload["index"] == "pypi"
    assert payload["applied"] == "live"
    assert "updatable-mcp 0.3.2 → 0.4.0" in payload["detail"]
    assert b"updatable-mcp==0.4.0" in store.path.read_bytes()
    row = {entry["name"]: entry for entry in repaint["payload"]["servers"]}["updatable"]
    assert row["package"] == "updatable-mcp==0.4.0"


def test_an_update_answer_is_not_replayed_to_a_window_that_opens_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """One lookup at one moment: a second window should not be told another one pressed a button.

    The definitions file is replayed by the surface in ``session.hello``, so the *result* of the
    write is still visible to a late window — what is not replayed is the sentence about the click
    that made it, which would otherwise sit on a row for twenty minutes.
    """
    client, _store, _owner = build_mcp_client(
        tmp_path,
        seed=(
            OwnServer(
                name="updatable", command="uvx", args=("updatable-mcp==0.3.2",)
            ),
        ),
    )
    index_answering(monkeypatch, "0.4.0")

    with client, open_socket(client) as first:
        first.receive_json()
        first.send_json({"type": "mcp.update", "name": "updatable"})
        answered = read_until(first, "mcp.update")

        with client.websocket_connect(f"/ws?ticket={ticket_for(client)}&resume_from=0") as second:
            hello = second.receive_json()
            assert hello["type"] == "session.hello"
            panel = {entry["name"]: entry for entry in hello["payload"]["mcp"]["servers"]}
            assert panel["updatable"]["package"] == "updatable-mcp==0.4.0"
            # The definitions file is replayed by the surface in ``session.hello``, so the *result*
            # of the write is asserted above; what must not be in the replay is the sentence about
            # the click that made it.
            seen = drain_replay(second, answered["seq"])
            assert "mcp.update" not in seen, seen


def test_pressing_update_on_the_browser_row_of_a_build_with_no_browser_answers_rather_than_crashing(
    tmp_path: Path,
):
    """The row is offered because the command line says a browser runs; the files may say otherwise.

    ``build_mcp_client`` wires no browser session, so the row's entry point is empty here. The
    answer is a refusal naming that fact, on the same frame the success would have used — not a
    dropped command and not a ``command.failed``.
    """
    client, _store, _owner = build_mcp_client(
        tmp_path,
        discovered=(
            ServerSpec(name="playwright", command="node", args=("cli.js",), source="browser"),
        ),
    )

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.update", "name": "playwright"})
        frame = read_until(ws, "mcp.update")

    assert frame["payload"]["outcome"] == "refused"
    assert "no browser runtime installed" in frame["payload"]["detail"]


def test_an_update_naming_a_row_that_does_not_exist_is_answered_and_the_socket_survives(
    tmp_path: Path,
):
    """A stale panel is the ordinary way to reach this: two windows, one removed a row.

    The refusal names the file it looked in and says where a server defined elsewhere is updated,
    and the socket is still usable afterwards — a click on a row that went away is not a fault in
    the connection.
    """
    client, _store, _owner = build_mcp_client(tmp_path)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.update", "name": "gone"})
        frame = read_until(ws, "mcp.update")
        ws.send_json({"type": "mcp.list"})
        still_there = read_until(ws, "mcp.servers")

    assert frame["payload"]["outcome"] == "refused"
    assert "another tool's configuration" in frame["payload"]["detail"]
    assert still_there["payload"]["servers"] == []


# ---------------------------------------------------------------------- memory over the wire


def build_memory_client(
    tmp_path: Path, provider: FakeProvider | None = None
) -> tuple[TestClient, MemoryStore]:
    """An app holding a real memory store on a real file.

    These tests are about the path from a click to a row and back, so the store is not a mock:
    a fake that echoes what it was handed would prove only that the handler calls something.
    """
    conn = connect(tmp_path / "maximus.db")
    migrate(conn)
    memory = MemoryStore(conn)
    bus = EventBus(replay_size=256)
    answer_with = provider or FakeProvider([])
    runtime = TurnRuntime(answer_with, bus, health_interval_s=0.05)
    app = create_app(
        runtime=runtime,
        bus=bus,
        provider=answer_with,
        token=TOKEN,
        capabilities=("chat.stream", "memory"),
        memory=memory,
    )
    return TestClient(app), memory


def test_hello_paints_the_memory_this_build_holds(tmp_path: Path):
    """A window that opens late shows the memories it never asked for.

    ``counts`` travels with the list because the explorer's header line — "12 memories, 2 in
    conflict" — has to be true about the whole store and not about the page on screen.
    """
    client, memory = build_memory_client(tmp_path)
    memory.remember(value="Prefers terse answers", kind="preference", origin="user")
    memory.remember(value="Lives in Delft", subject="user", predicate="lives_in", origin="model")

    with client, open_socket(client) as ws:
        hello = ws.receive_json()

    surface = hello["payload"]["memory"]
    assert {fact["value"] for fact in surface["facts"]} == {
        "Prefers terse answers",
        "Lives in Delft",
    }
    assert {fact["origin"] for fact in surface["facts"]} == {"user", "model"}
    assert surface["counts"]["status:active"] == 2
    assert "problem" not in surface


def test_a_build_with_no_memory_layer_has_no_memory_field_at_all():
    """Absent and empty are different claims: one is a build, the other is a blank slate."""
    client, _ = build_client(FakeProvider([]))
    with client, open_socket(client) as ws:
        hello = ws.receive_json()
    assert "memory" not in hello["payload"]


def test_a_memory_command_over_the_socket_stores_it_as_the_users_word(tmp_path: Path):
    client, memory = build_memory_client(tmp_path)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {
                "type": "memory.remember",
                "value": "I take the train, not the car",
                "kind": "preference",
            }
        )
        answer = read_until(ws, "memory.state")

    assert answer["payload"]["facts"][0]["origin"] == "user"
    assert answer["payload"]["facts"][0]["kind"] == "preference"
    assert memory.list_facts()[0].origin == "user"


def test_a_client_cannot_label_its_own_input_as_the_models_inference(tmp_path: Path):
    """Provenance is decided by the process, not by whoever sent the frame.

    The command model forbids extra fields, so an ``origin`` on the wire makes the message
    malformed. It is then ignored rather than half-applied — and the socket stays open,
    because a malformed frame is a bug in a client and not a reason to drop a connection.
    """
    client, memory = build_memory_client(tmp_path)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {"type": "memory.remember", "value": "The user hates email", "origin": "model"}
        )
        ws.send_json({"type": "memory.list"})
        answer = read_until(ws, "memory.state")

    assert answer["payload"]["facts"] == []
    assert memory.list_facts() == [], "a malformed frame must not half-apply"


def test_correcting_and_forgetting_a_memory_over_the_socket(tmp_path: Path):
    """The explorer's two destructive-looking actions, and what each one leaves behind."""
    client, memory = build_memory_client(tmp_path)
    fact = memory.remember(
        value="Lives in Delft", subject="user", predicate="lives_in", origin="user"
    )

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "memory.correct", "fact_id": fact.id, "value": "Lives in Leiden"})
        corrected = read_until(ws, "memory.state")
        assert corrected["payload"]["facts"][0]["value"] == "Lives in Leiden"

        ws.send_json({"type": "memory.forget", "fact_id": fact.id})
        after = read_until(ws, "memory.state")

    assert after["payload"]["facts"] == []
    assert memory.get(fact.id) is None
    # SECURITY.md §6: a deletion leaves a trace. The value is gone; the fact that something
    # was deleted, by whom and when, is not.
    tombstones = memory.tombstones()
    assert [row.fact_id for row in tombstones] == [None]
    assert tombstones[0].old_value == "Lives in Leiden"
    assert tombstones[0].actor == "user"


def test_a_contradiction_is_resolved_by_naming_the_fact_that_wins(tmp_path: Path):
    """The explorer points at a memory, not at "a" or "b".

    An interface whose options are letters is one misread click away from superseding the
    wrong thing. And the winner has to come back to ``active``: a resolved memory that stays
    excluded from recall is a decision that silently un-makes itself the next time it matters.
    """
    client, memory = build_memory_client(tmp_path)
    first = memory.remember(
        value="Lives in Delft", subject="user", predicate="lives_in", origin="user"
    )
    second = memory.remember(
        value="Lives in Leiden", subject="user", predicate="lives_in", origin="user"
    )
    conflict = memory.conflicts()[0]

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {
                "type": "memory.resolve",
                "conflict_id": conflict.id,
                "keep_fact_id": second.id,
                "resolution": "moved in 2025",
            }
        )
        answer = read_until(ws, "memory.state")

    assert answer["payload"]["conflicts"] == [], "a resolved conflict leaves the open list"
    kept, dropped = memory.get(second.id), memory.get(first.id)
    assert kept is not None and dropped is not None
    assert (kept.status, dropped.status) == ("active", "superseded")
    assert dropped.superseded_by == second.id
    assert [match.fact.value for match in memory.related("where do I live")] == [
        "Lives in Leiden"
    ]


def test_a_memory_command_on_a_build_without_memory_answers_instead_of_going_silent():
    """Same rule as the microphone: a click gets an answer, and the answer says why."""
    client, _ = build_client(FakeProvider([]))
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "memory.list"})
        answer = read_until(ws, "memory.state")
    assert answer["payload"]["problem"] == "this build has no memory layer"


def test_a_search_is_answered_with_the_query_it_answers(tmp_path: Path):
    """"Here are all your memories" and "here are the ones matching *hiking*" must not look
    identical on screen, so the query travels back with the list."""
    client, memory = build_memory_client(tmp_path)
    memory.remember(value="Enjoys hiking in the Ardennes", origin="user")
    memory.remember(value="Prefers terse answers", origin="user")

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "memory.list", "query": "hiking"})
        answer = read_until(ws, "memory.state")

    assert answer["payload"]["query"] == "hiking"
    assert [fact["value"] for fact in answer["payload"]["facts"]] == [
        "Enjoys hiking in the Ardennes"
    ]


def test_memory_state_is_not_replayed_but_a_reconnect_still_sees_it(tmp_path: Path):
    """ADR-016 again: state is repainted from fact, not replayed out of a buffer.

    A replayed mutation would show a client a list as of some moment in the past, next to a
    hello that says what is held now, and the two would disagree with no way to tell which one
    is stale.
    """
    client, memory = build_memory_client(tmp_path, FakeProvider([ContentDelta(text="noted")]))
    with client:
        with open_socket(client) as ws:
            ws.receive_json()
            ws.send_json({"type": "memory.remember", "value": "Prefers terse answers"})
            read_until(ws, "memory.state")
            # A turn is the terminator, exactly as in the voice test: reading until a
            # replayable frame arrives is what proves the memory frame was *not* in the
            # buffer, rather than that the socket simply stopped reading early.
            ws.send_json({"type": "turn.submit", "text": "understood"})
            read_until(ws, "turn.completed")

        seen: list[str] = []
        with client.websocket_connect(f"/ws?ticket={ticket_for(client)}&resume_from=0") as ws:
            hello = ws.receive_json()
            assert hello["type"] == "session.hello"
            for _ in range(20):
                event: dict[str, Any] = ws.receive_json()
                seen.append(event["type"])
                if event["type"] == "turn.completed":
                    break

    assert memory.counts()["status:active"] == 1, "the write reached the database, not just the bus"
    assert "turn.completed" in seen, "what is history still replays"
    assert "memory.state" not in seen, f"a reconnect replayed memory state: {seen}"
    assert {fact["value"] for fact in hello["payload"]["memory"]["facts"]} == {
        "Prefers terse answers"
    }


def test_a_state_frame_is_never_buffered_however_the_caller_marks_it():
    """The *type* decides replayability, because a call site is the thing that forgets.

    ``memory.state`` is published from the socket handler, which passes ``replay=False``, and
    from the model-facing memory tool, which publishes through the turn runtime and has no way
    to say anything about buffering. Left to the call sites, the second one would put an old
    surface in the buffer, and a reconnect would replay it on top of the fresh one its own
    ``session.hello`` had just painted.
    """
    bus = EventBus(replay_size=64)
    bus.publish("token.delta", TokenDelta(text="kept"))
    bus.publish("memory.state", MemorySurface(facts=()))
    assert [event.type for event in bus.subscribe(replay_from=0).replay] == ["token.delta"]


def test_a_claim_pair_from_the_explorer_makes_two_statements_meet(tmp_path: Path):
    """The subject/predicate pair on the wire is what makes a contradiction reachable by click.

    Without it the store has nothing to match on, and "Lives in Delft" next to "Lives in
    Rotterdam" is two unrelated rows. With it the pair opens a conflict — and the conflict
    *stays open*, because choosing between two things the user said is not this build's
    decision to make, whatever the automatic user-over-model rule does for an inference.
    """
    client, _memory = build_memory_client(tmp_path)
    with client, open_socket(client) as ws:
        ws.receive_json()
        for value in ("Lives in Delft", "Lives in Rotterdam"):
            ws.send_json(
                {
                    "type": "memory.remember",
                    "value": value,
                    "kind": "fact",
                    "subject": "user",
                    "predicate": "lives_in",
                }
            )
            answer = read_until(ws, "memory.state")

    surface = answer["payload"]
    held = {fact["value"]: fact["status"] for fact in surface["facts"]}
    assert held == {"Lives in Delft": "contradicted", "Lives in Rotterdam": "active"}
    assert surface["counts"]["conflicts:unresolved"] == 1
    conflict = surface["conflicts"][0]
    assert conflict["resolution"] == ""
    # The envelope drops null fields, so an absent `resolved_at` is the wire's way of saying
    # "nobody has decided" — and two user statements are never decided automatically.
    assert "resolved_at" not in conflict, conflict


def test_a_note_without_a_claim_pair_is_kept_and_never_compared(tmp_path: Path):
    """The honest default, asserted rather than assumed.

    A sentence like "I prefer terse answers" has no obvious predicate, and inventing one to
    make the contradiction rule fire would open a conflict for every paraphrase. So the note
    is stored faithfully and left uncomparable — which is also why the explorer says so.
    """
    client, memory = build_memory_client(tmp_path)
    with client, open_socket(client) as ws:
        ws.receive_json()
        for value in ("Lives in Delft", "Lives in Rotterdam"):
            ws.send_json({"type": "memory.remember", "value": value})
            answer = read_until(ws, "memory.state")

    surface = answer["payload"]
    assert surface["conflicts"] == []
    assert {fact["status"] for fact in surface["facts"]} == {"active"}
    assert memory.counts()["conflicts:unresolved"] == 0


# ------------------------------------------------------------------------ dream over the wire


def build_dream_client(
    tmp_path: Path, provider: FakeProvider | None = None
) -> tuple[TestClient, MemoryStore, DreamStore, DreamScheduler, ConversationStore]:
    """An app holding a real journal, a real memory store and a real scheduler.

    ``schedule=""`` so no clock fires mid-assertion: these tests are about the path from a
    click in the journal to a row and back, and a scheduled job arriving in the middle of one
    would make the result a statement about timing rather than about the wire.
    """
    conn = connect(tmp_path / "maximus.db")
    migrate(conn)
    memory, journal = MemoryStore(conn), DreamStore(conn)
    transcript = ConversationStore(conn)
    bus = EventBus(replay_size=256)
    answer_with = provider or FakeProvider([])
    runtime = TurnRuntime(answer_with, bus, health_interval_s=0.05)
    config = DreamConfig(enabled=True, schedule="", idle_only=True)
    scheduler = DreamScheduler(
        pipeline=DreamPipeline(
            provider=answer_with,
            params=GenerationParams(model="fake-model", max_tokens=512),
            memory=memory,
            dreams=journal,
            config=config,
            bus=bus,
        ),
        dreams=journal,
        config=config,
        bus=bus,
    )
    app = create_app(
        runtime=runtime,
        bus=bus,
        provider=answer_with,
        token=TOKEN,
        capabilities=("chat.stream", "memory", "dream"),
        memory=memory,
        dream=scheduler,
    )
    return TestClient(app), memory, journal, scheduler, transcript


def completion(text: str) -> list[StreamEvent]:
    """One scripted completion, as the provider would deliver it."""
    return [
        ContentDelta(text=text),
        StreamEnd(finish_reason="stop", usage=Usage(completion_tokens=40)),
    ]


def stage_answers() -> list[list[StreamEvent]]:
    """One answer per stage that may make a call, in stage order.

    This replaces replaying a single answer for every stage of the run, which only worked while
    a stage that could not parse its answer reported "found nothing". An object answer handed to
    the array stage now fails that stage — as it should — so a scripted run has to answer each
    stage in the shape that stage asked for.
    """
    return [
        completion(
            '[{"kind": "preference", "value": "Prefers terse answers", "subject": "user",'
            ' "predicate": "prefers", "confidence": 0.8, "rationale": "asked for brevity",'
            ' "evidence": [1]}]'
        ),
        completion('{"summaries": [], "questions": ["which keyboard"]}'),
        completion('{"summary": "One conversation about being brief.", "actions": []}'),
    ]


def stage_a_proposal(journal: DreamStore, **fields: Any) -> str:
    """A proposal already waiting in the journal, as an earlier run would have left it."""
    job_id = journal.new_job(dry_run=True)
    proposal = journal.add_proposal(job_id=job_id, **fields)
    assert proposal is not None
    return proposal.id


def test_hello_paints_the_journal_and_the_rules_around_it(tmp_path: Path):
    client, _memory, journal, _scheduler, _transcript = build_dream_client(tmp_path)
    stage_a_proposal(journal, kind="preference", value="Prefers terse answers")

    with client, open_socket(client) as ws:
        hello = ws.receive_json()

    dream = hello["payload"]["dream"]
    assert dream["enabled"] is True
    assert dream["schedule"] == ""
    assert dream["dry_run"] is False
    assert dream["auto_commit"] is False
    assert dream.get("next_run_at") is None, "an empty schedule arms no clock"
    assert [p["value"] for p in dream["proposals"]] == ["Prefers terse answers"]
    assert dream["counts"]["proposal_pending"] == 1


def test_the_journal_frame_says_which_stage_wrote_each_row(tmp_path: Path):
    """ADR-126 on the wire: provenance travels, so the window never infers it from ``kind``.

    The live run labelled two preference-shaped statements ``project``, and the harness check that
    asked "is this a summary?" by reading that label passed them both. The two rows below differ in
    exactly the one field that answers "may this cite nothing?" and in nothing else the panel draws,
    which is the whole reason the answer is a column and not a guess.
    """
    client, _memory, journal, _scheduler, _transcript = build_dream_client(tmp_path)
    stage_a_proposal(journal, kind="fact", value="Lives in Delft", evidence=[1])
    stage_a_proposal(
        journal,
        kind="project",
        value="The portable package work is still going",
        evidence=[],
        stage="summarise",
        note="restated from the memories already held — a summary cites no single message",
    )

    with client, open_socket(client) as ws:
        hello = ws.receive_json()

    rows = {p["value"]: p for p in hello["payload"]["dream"]["proposals"]}
    assert rows["Lives in Delft"]["stage"] == "extract"
    assert rows["Lives in Delft"]["evidence"] == [1]
    summary = rows["The portable package work is still going"]
    assert summary["stage"] == "summarise"
    assert summary["evidence"] == [], "an empty citation is sent, not dropped by ``exclude_none``"
    assert "restated from the memories already held" in summary["note"]


def test_a_build_with_no_dream_layer_answers_the_click_instead_of_ignoring_it():
    """The brief's rule about optional components, asserted on the wire.

    A window that presses "run" and hears nothing cannot tell "not installed" from "still
    thinking", and the second is the one that keeps a person waiting.
    """
    client, _ = build_client(FakeProvider([]))
    with client, open_socket(client) as ws:
        hello = ws.receive_json()
        assert hello["payload"].get("dream") is None
        ws.send_json({"type": "dream.list"})
        answer = read_until(ws, "dream.state")
    assert answer["payload"]["problem"] == "this build has no dream layer"


def test_accepting_a_proposal_writes_a_memory_the_user_never_stated(tmp_path: Path):
    """Provenance across the wire: accepting an inference does not make it the user's word.

    ``origin`` is fixed on the server, so no frame can claim otherwise, and the revision names
    the user as the actor because the user is who caused the write.
    """
    client, memory, journal, _scheduler, transcript = build_dream_client(tmp_path)
    message_id = transcript.append(role="user", content="be brief from now on")
    proposal_id = stage_a_proposal(
        journal,
        kind="preference",
        value="Prefers terse answers",
        subject="user",
        predicate="prefers",
        rationale="asked for brevity twice",
        evidence=(message_id,),
    )

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "dream.decide", "proposal_id": proposal_id, "decision": "accept"})
        journal_frame = read_until(ws, "dream.state")
        memory_frame = read_until(ws, "memory.state")

    facts = memory.list_facts()
    assert [f.value for f in facts] == ["Prefers terse answers"]
    assert facts[0].origin == "dream"
    assert facts[0].source_message_id == message_id
    revisions = memory.revisions(facts[0].id)
    assert {r.actor for r in revisions} == {"user"}
    assert any("accepted dream proposal" in r.reason for r in revisions)

    decided = journal.get_proposal(proposal_id)
    assert decided is not None and decided.status == "accepted"
    assert decided.fact_id == facts[0].id
    # Both windows repaint: the journal loses a row and the explorer gains a memory.
    assert journal_frame["payload"]["proposals"] == []
    assert [f["value"] for f in memory_frame["payload"]["facts"]] == ["Prefers terse answers"]


def test_rejecting_a_proposal_leaves_no_memory_and_a_record_of_the_refusal(tmp_path: Path):
    client, memory, journal, _scheduler, _transcript = build_dream_client(tmp_path)
    proposal_id = stage_a_proposal(journal, kind="fact", value="Drives a Volvo")

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "dream.decide", "proposal_id": proposal_id, "decision": "reject"})
        answer = read_until(ws, "dream.state")

    assert memory.list_facts() == []
    decided = journal.get_proposal(proposal_id)
    assert decided is not None and decided.status == "rejected"
    assert decided.decided_by == "user"
    assert answer["payload"]["proposals"] == []
    assert answer["payload"]["counts"]["proposal_rejected"] == 1


def test_a_parked_proposal_can_be_closed_from_the_journal_and_writes_nothing(
    tmp_path: Path,
) -> None:
    """The row the pipeline set aside is decidable from the wire now — one way only.

    A ``conflict`` row used to be refused twice over: the panel drew no button for it, and both
    ``_decide_proposal`` and the store's ``UPDATE`` required ``status = 'pending'``. So the notice
    counted as open forever, in every frame, with nothing to press. Closing it is a refusal: it
    writes no memory, and it leaves the held fact exactly where it was.
    """
    client, memory, journal, _scheduler, _transcript = build_dream_client(tmp_path)
    held = memory.remember(
        value="Lives in Delft", kind="fact", origin="user", subject="user", predicate="lives in"
    )
    parked_id = stage_a_proposal(
        journal,
        kind="fact",
        value="Lives in Rotterdam",
        subject="user",
        predicate="lives in",
        status="conflict",
        note=f"contradicts you memory {held.id}: 'Lives in Delft' — decide, do not assume",
    )

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "dream.decide", "proposal_id": parked_id, "decision": "reject"})
        answer = read_until(ws, "dream.state")

    decided = journal.get_proposal(parked_id)
    assert decided is not None and decided.status == "rejected"
    assert decided.decided_by == "user"
    assert "kept what is held" in decided.note
    assert answer["payload"]["proposals"] == []
    assert answer["payload"]["counts"]["proposal_rejected"] == 1
    assert answer["payload"]["counts"].get("proposal_conflict", 0) == 0
    # The memory layer never saw this: the held fact is still the only one, still active, and no
    # conflict row was opened against it.
    assert [f.id for f in memory.list_facts()] == [held.id]
    assert memory.conflicts() == []


def test_a_parked_proposal_cannot_be_accepted_over_the_memory_it_collides_with(
    tmp_path: Path,
) -> None:
    """The refusal the panel already makes, on the side that cannot be trusted to the panel.

    Accepting this row would write an ``origin=dream`` fact against a fact the user stated, and
    ``MemoryStore._open_conflict`` resolves that pair automatically *against the new fact*: the
    insert lands, the new row comes back ``superseded``, the conflict closes itself, and the
    journal reads ``accepted`` over a memory that is not active. So the frame is refused with a
    sentence the drawer paints, the row stays parked, and the store is untouched.
    """
    client, memory, journal, _scheduler, _transcript = build_dream_client(tmp_path)
    held = memory.remember(
        value="Lives in Delft", kind="fact", origin="user", subject="user", predicate="lives in"
    )
    parked_id = stage_a_proposal(
        journal,
        kind="fact",
        value="Lives in Rotterdam",
        subject="user",
        predicate="lives in",
        status="conflict",
        note=f"contradicts you memory {held.id}: 'Lives in Delft' — decide, do not assume",
    )

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "dream.decide", "proposal_id": parked_id, "decision": "accept"})
        answer = read_until(ws, "dream.state")

    problem = answer["payload"]["problem"]
    assert parked_id in problem
    assert "contradicts a memory you stated" in problem
    assert "memory explorer" in problem
    # The row is still open, still undecided, and still the only thing in the journal.
    kept = journal.get_proposal(parked_id)
    assert kept is not None and kept.status == "conflict"
    assert (kept.decided_at, kept.decided_by) == (None, None)
    assert [p["id"] for p in answer["payload"]["proposals"]] == [parked_id]
    # And nothing reached the memory layer: no second fact, no conflict row, no revision.
    assert [f.id for f in memory.list_facts()] == [held.id]
    assert memory.conflicts() == []
    assert [r.fact_id for r in memory.revisions(held.id)] == [held.id]


def test_a_decision_about_a_proposal_that_does_not_exist_says_so(tmp_path: Path):
    client, memory, _journal, _scheduler, _transcript = build_dream_client(tmp_path)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "dream.decide", "proposal_id": "prop_absent", "decision": "accept"})
        answer = read_until(ws, "dream.state")
    assert answer["payload"]["problem"] == "no proposal prop_absent"
    assert memory.list_facts() == []


def test_a_second_click_on_the_same_proposal_does_not_write_a_second_memory(tmp_path: Path):
    """A double-click is one decision, and the second click says so by repainting only itself.

    The second click gets a ``dream.state`` frame — the journal has to stop showing the row as
    pending either way — but no ``memory.state``, because no memory was written. A test that
    waited for the same frame twice would be asserting a second write, which is the bug.
    """
    client, memory, journal, _scheduler, _transcript = build_dream_client(tmp_path)
    proposal_id = stage_a_proposal(journal, kind="fact", value="Lives in Delft")

    with client, open_socket(client) as ws:
        ws.receive_json()
        for _ in range(2):
            ws.send_json(
                {"type": "dream.decide", "proposal_id": proposal_id, "decision": "accept"}
            )
            read_until(ws, "dream.state")

    assert [f.value for f in memory.list_facts()] == ["Lives in Delft"]
    decided = journal.get_proposal(proposal_id)
    assert decided is not None and decided.status == "accepted"


def test_accepting_a_proposal_whose_cited_record_is_not_there_still_writes_the_memory(
    tmp_path: Path,
):
    """The citation is dropped; the decision is not.

    ``facts.source_message_id`` carries a foreign key, and a proposal can sit in the journal for
    days before anyone clicks it. Nothing in this build deletes a conversation yet, so the
    reachable case today is a journal row whose evidence no longer resolves — a proposal staged
    by a run that has since been partially rolled back, or a journal restored from an export. The
    guard matters anyway: letting the key raise would turn one journal click into a dead socket,
    which is a worse answer than a memory written without a citation it cannot point at.
    """
    client, memory, journal, _scheduler, _transcript = build_dream_client(tmp_path)
    proposal_id = stage_a_proposal(
        journal,
        kind="fact",
        value="Lives in Delft",
        subject="user",
        predicate="lives in",
        evidence=(999_999,),
    )

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "dream.decide", "proposal_id": proposal_id, "decision": "accept"})
        read_until(ws, "dream.state")
        memory_frame = read_until(ws, "memory.state")
        # The socket is still a socket: the next command is answered.
        ws.send_json({"type": "dream.list"})
        listed = read_until(ws, "dream.state")

    facts = memory.list_facts()
    assert [f.value for f in facts] == ["Lives in Delft"]
    assert facts[0].origin == "dream"
    assert facts[0].source_message_id is None
    # ``exclude_none`` on the frame, so an absent key is the paint for "no citation".
    assert memory_frame["payload"]["facts"][0].get("source_message_id") is None
    assert listed["payload"].get("problem") is None


def test_a_run_started_from_the_window_is_watchable_and_reported(tmp_path: Path):
    """``dream.run`` is spawned rather than awaited.

    A run can take minutes of model calls, and a socket that stopped streaming the transcript
    while one was running would be a UI that froze because someone pressed "run now". The
    window follows it through ``dream.progress`` and the closing ``dream.report``.
    """
    provider = FakeProvider(rounds=stage_answers())
    client, _memory, journal, scheduler, transcript = build_dream_client(tmp_path, provider)
    transcript.append(role="user", content="be brief from now on")
    transcript.append(role="assistant", content="understood")

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "dream.run", "dry_run": True})
        first_stage = read_until(ws, "dream.progress")["payload"]["stage"]
        report = read_until(ws, "dream.report")["payload"]

    assert first_stage == "sweep"
    assert report["status"] == "completed"
    assert report["dry_run"] is True
    assert report["episodes"] == 1
    job = journal.get_job(report["job_id"])
    assert job is not None and job.dry_run is True and job.requested_by == "user"
    assert scheduler.running_job_id is None, "the job is over, and the surface says so"


def test_cancelling_a_job_that_is_not_running_repaints_rather_than_failing(tmp_path: Path):
    client, _memory, _journal, _scheduler, _transcript = build_dream_client(tmp_path)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "dream.cancel", "job_id": "dream_absent"})
        answer = read_until(ws, "dream.state")
    # ``exclude_none`` on the frame, so an absent key is the paint for "nothing is running".
    assert answer["payload"].get("running_job_id") is None
    assert answer["payload"].get("problem") is None


def test_a_malformed_dream_frame_is_refused_and_the_socket_survives(tmp_path: Path):
    client, _memory, journal, _scheduler, _transcript = build_dream_client(tmp_path)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "dream.decide", "proposal_id": "", "decision": "maybe"})
        ws.send_json({"type": "dream.list"})
        answer = read_until(ws, "dream.state")
    assert journal.counts()["jobs"] == 0, "a malformed frame must not half-apply"
    assert answer["payload"]["proposals"] == []


# ----------------------------------------------------------------------- jobs over the wire


def build_jobs_client(
    tmp_path: Path, provider: FakeProvider | None = None
) -> tuple[TestClient, JobStore, JobScheduler]:
    """An app holding a real job table, a real run log and a real clock.

    ``poll_s`` is an hour rather than the production thirty seconds, for the same reason dream
    mode sets ``schedule=""``: these tests are about the path from a click in the Jobs panel to a
    run row and back, and an occurrence arriving in the middle of one would make the result a
    statement about timing rather than about the wire. Whether an occurrence is *owed* is
    ``tests/test_jobs_scheduler.py``'s question, asked there against a clock a test can move.
    """
    conn = connect(tmp_path / "maximus.db")
    migrate(conn)
    store = JobStore(conn)
    bus = EventBus(replay_size=256)
    answer_with = provider or FakeProvider([])
    runtime = TurnRuntime(answer_with, bus, health_interval_s=0.05)
    scheduler = JobScheduler(
        jobs=store, runtime=runtime, config=JobsConfig(), bus=bus, poll_s=3_600.0
    )
    app = create_app(
        runtime=runtime,
        bus=bus,
        provider=answer_with,
        token=TOKEN,
        capabilities=("chat.stream", "jobs"),
        jobs=scheduler,
    )
    return TestClient(app), store, scheduler


def tomorrow_at_nine() -> str:
    """A start time a day out, in the shape a date control writes.

    Relative to the machine's own clock rather than a fixed date, so the suite does not start
    firing catch-up runs the day a hard-coded fixture date passes.
    """
    return (
        (datetime.now() + timedelta(days=1))
        .replace(hour=9, minute=0, second=0, microsecond=0)
        .strftime("%Y-%m-%dT%H:%M")
    )


def create_over_the_wire(ws: Any, **overrides: object) -> dict[str, Any]:
    """Send a plain ``job.create`` and hand back the frame that answers it."""
    ws.send_json(
        {
            "type": "job.create",
            "name": "morning briefing",
            "base_prompt": "what changed since yesterday?",
            "frequency": "day",
            "start_at": tomorrow_at_nine(),
            **overrides,
        }
    )
    answer: dict[str, Any] = read_until(ws, "jobs.state")["payload"]
    return answer


def read_job_state_until(
    ws: Any, settled: Callable[[dict[str, Any]], bool], attempts: int = 40
) -> dict[str, Any]:
    """Read ``jobs.state`` frames until one satisfies ``settled``.

    One run publishes at least two frames — the row opening and the row closing — and health
    frames land in between, so "which of these is the last one" is a question the panel keeps
    asking rather than a frame it can count on receiving.
    """
    for _ in range(attempts):
        frame = read_until(ws, "jobs.state")
        payload: dict[str, Any] = frame["payload"]
        if settled(payload):
            return payload
    raise AssertionError(f"no jobs.state frame settled in {attempts} reads")


def test_a_job_written_in_the_panel_reaches_every_socket_with_its_next_run(tmp_path: Path):
    client, store, _scheduler = build_jobs_client(tmp_path)
    start_at = tomorrow_at_nine()

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {
                "type": "job.create",
                "name": "morning briefing",
                "base_prompt": "what changed since yesterday?",
                "recurring_prompt": "the usual, please",
                "frequency": "day",
                "start_at": start_at,
            }
        )
        paint = read_until(ws, "jobs.state")["payload"]

    assert paint["counts"] == {"jobs": 1, "enabled": 1, "runs": 0, "failed": 0}
    assert paint["enabled"] is True, (
        "the machine-wide switch travels, or the panel cannot say why nothing ran"
    )
    definition = paint["jobs"][0]
    assert (definition["name"], definition["frequency"], definition["start_at"]) == (
        "morning briefing",
        "day",
        start_at,
    )  # fmt: skip
    assert definition["base_prompt"] == "what changed since yesterday?"
    assert definition["recurring_prompt"] == "the usual, please"
    assert definition["runs_so_far"] == 0
    assert definition["enabled"] is True

    # `start_at` is local and `next_run_at` is UTC, and the frame carries both spellings on
    # purpose. What has to survive the trip is the instant, so the test reads it back as a local
    # wall clock and asks for the minute the person typed.
    upcoming = datetime.fromisoformat(definition["next_run_at"]).astimezone()
    assert upcoming.strftime("%Y-%m-%dT%H:%M") == start_at
    assert [job.name for job in store.jobs()] == ["morning briefing"]


def test_a_page_that_opens_at_noon_answers_did_it_run_without_being_asked(tmp_path: Path):
    client, store, scheduler = build_jobs_client(tmp_path)
    job = scheduler.create(
        name="morning briefing",
        base_prompt="what changed since yesterday?",
        recurring_prompt="",
        start_at=tomorrow_at_nine(),
        frequency="day",
    )
    run_id = store.start_run(job, prompt="what changed since yesterday?", scheduled_for="09:00")
    store.finish_run(run_id, status="failed", error="the provider did not answer")

    with client, open_socket(client) as ws:
        hello = ws.receive_json()

    assert hello["type"] == "session.hello"
    paint = hello["payload"]["jobs"]
    assert paint["counts"] == {"jobs": 1, "enabled": 1, "runs": 1, "failed": 1}
    run = paint["runs"][0]
    # The two questions the feature exists to answer, answered by the frame a fresh window gets
    # before it has sent a single command.
    assert run["job_name"] == "morning briefing"
    assert (run["status"], run["error"]) == ("failed", "the provider did not answer")


def test_a_start_time_that_is_not_a_time_never_reaches_the_table(tmp_path: Path):
    client, store, _scheduler = build_jobs_client(tmp_path)
    with client, open_socket(client) as ws:
        ws.receive_json()
        # `2026-02-30T09:00` matches the shape a date control writes and is not a time, which is
        # why the command model parses the value rather than pattern-matching it. A frame that
        # fails to parse is dropped — the same answer a typo in any other command gets — so what
        # the panel keeps is its last honest paint, not a job that never fires.
        ws.send_json(
            {
                "type": "job.create",
                "name": "impossible",
                "base_prompt": "hello",
                "frequency": "day",
                "start_at": "2026-02-30T09:00",
            }
        )
        ws.send_json(
            {
                "type": "job.create",
                "name": "real",
                "base_prompt": "hello",
                "frequency": "day",
                "start_at": tomorrow_at_nine(),
            }
        )
        paint = read_until(ws, "jobs.state")["payload"]

    assert [job.name for job in store.jobs()] == ["real"], "a refused frame must not half-apply"
    assert [job["name"] for job in paint["jobs"]] == ["real"]


def test_an_update_changes_only_the_field_the_panel_named(tmp_path: Path):
    client, _store, _scheduler = build_jobs_client(tmp_path)
    with client, open_socket(client) as ws:
        ws.receive_json()
        created = create_over_the_wire(ws, recurring_prompt="the usual, please")
        job_id = created["jobs"][0]["id"]

        # A mutation arrives as two snapshots — the scheduler publishes one as it writes, and the
        # dispatcher publishes one for the command — so "the frame that answers the update" is
        # found by what it says, not by counting. Both carry the same rows; neither can go stale.
        ws.send_json({"type": "job.update", "job_id": job_id, "recurring_prompt": ""})
        cleared = read_job_state_until(
            ws, lambda state: state["jobs"][0]["recurring_prompt"] == ""
        )

        ws.send_json({"type": "job.update", "job_id": job_id, "enabled": False})
        off = read_job_state_until(ws, lambda state: state["jobs"][0]["enabled"] is False)

    definition = off["jobs"][0]
    # An empty `recurring_prompt` is not an absent one: it is the panel saying "go back to the
    # base prompt every time", and a patch model that dropped empty strings would silently
    # un-do that edit.
    assert cleared["jobs"][0]["recurring_prompt"] == ""
    assert definition["recurring_prompt"] == ""
    assert definition["base_prompt"] == "what changed since yesterday?"
    assert definition["enabled"] is False
    # `exclude_none` on the frame, so "no next run" arrives as no key at all.
    assert definition.get("next_run_at") is None, "a switched-off job has no next run to promise"


def test_a_count_travels_with_its_unit_and_is_patched_on_its_own(tmp_path: Path):
    client, store, _scheduler = build_jobs_client(tmp_path)
    with client, open_socket(client) as ws:
        ws.receive_json()
        created = create_over_the_wire(ws, frequency="minute", every=15)
        definition = created["jobs"][0]
        job_id = definition["id"]
        assert (definition["frequency"], definition["every"]) == ("minute", 15)

        ws.send_json({"type": "job.update", "job_id": job_id, "every": 30})
        patched = read_job_state_until(ws, lambda state: state["jobs"][0]["every"] == 30)

    row = store.get_job(job_id)
    assert row is not None
    # The unit survived a patch that named only the count — which is the half a panel that sent
    # the whole definition each time could never get wrong, and the half a patch model can.
    assert (row.every, row.frequency) == (30, "minute")
    assert patched["jobs"][0]["every"] == 30


def test_a_job_written_without_a_count_is_a_job_that_means_one(tmp_path: Path):
    client, store, _scheduler = build_jobs_client(tmp_path)
    with client, open_socket(client) as ws:
        ws.receive_json()
        created = create_over_the_wire(ws)
        definition = created["jobs"][0]
        job_id = definition["id"]

    # The field is optional on the frame, so a panel that has not been updated yet — or a script
    # that never heard of it — writes the schedule every job had before the column existed.
    assert definition["every"] == 1
    row = store.get_job(job_id)
    assert row is not None and row.every == 1


def test_a_count_outside_its_bounds_never_reaches_the_table(tmp_path: Path):
    client, store, _scheduler = build_jobs_client(tmp_path)
    with client, open_socket(client) as ws:
        ws.receive_json()
        # A frame that fails to parse is dropped, like a typo in any other command: the panel keeps
        # its last honest paint rather than a schedule that is quietly something else. `every` is
        # bounded at both ends — 0 would mean an occurrence every instant, and a count in the
        # thousands is a schedule whose next run is not a date the arithmetic can name.
        for count in (0, -5, EVERY_MAX + 1):
            ws.send_json(
                {
                    "type": "job.create",
                    "name": f"count {count}",
                    "base_prompt": "hello",
                    "frequency": "minute",
                    "start_at": tomorrow_at_nine(),
                    "every": count,
                }
            )
        ws.send_json(
            {
                "type": "job.create",
                "name": "quarter past the hour",
                "base_prompt": "hello",
                "frequency": "minute",
                "start_at": tomorrow_at_nine(),
                "every": 15,
            }
        )
        paint = read_until(ws, "jobs.state")["payload"]

    assert [job.name for job in store.jobs()] == ["quarter past the hour"]
    assert [job["every"] for job in paint["jobs"]] == [15]


def test_running_a_job_from_the_panel_streams_an_answer_and_files_its_row(tmp_path: Path):
    answer = "three commits, one reverted"
    client, _store, scheduler = build_jobs_client(tmp_path, FakeProvider(completion(answer)))
    with client, open_socket(client) as ws:
        ws.receive_json()
        created = create_over_the_wire(ws)
        job_id = created["jobs"][0]["id"]
        ws.send_json({"type": "job.run", "job_id": job_id})
        paint = read_job_state_until(
            ws, lambda state: state["runs"] and state["runs"][0]["status"] != "running"
        )

    run = paint["runs"][0]
    assert run["status"] == "completed"
    assert run["output"] == answer
    assert run["requested_by"] == "user", "a hand-asked run says who asked for it"
    assert run["scheduled_for"] == "", "and it belongs to no scheduled occurrence"
    assert run["prompt"] == "what changed since yesterday?"
    assert run["model"] == FAKE_MODEL
    assert run["finished_at"] is not None
    assert paint["counts"] == {"jobs": 1, "enabled": 1, "runs": 1, "failed": 0}
    assert paint.get("running_run_id") is None, (
        "an absent key is the paint for 'nothing is running'"
    )
    assert scheduler.running_run_id is None, "the run is over, and the clock knows it"


def test_cancelling_a_run_that_is_not_in_flight_repaints_rather_than_failing(tmp_path: Path):
    client, _store, _scheduler = build_jobs_client(tmp_path)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "job.cancel", "run_id": "run_absent"})
        paint = read_until(ws, "jobs.state")["payload"]

    assert paint.get("running_run_id") is None
    assert paint.get("problem") is None, "a cancel that matched nothing is not a fault to report"


def test_a_build_with_no_job_layer_says_so_rather_than_showing_an_empty_panel(tmp_path: Path):
    client, _bus = build_client(FakeProvider([]))
    with client, open_socket(client) as ws:
        hello = ws.receive_json()
        ws.send_json({"type": "job.list"})
        paint = read_until(ws, "jobs.state")["payload"]

    assert "jobs" not in hello["payload"], (
        "no job layer at all is a different sentence from no jobs yet"
    )
    assert paint["problem"] == "this build has no job scheduler"
    assert paint["jobs"] == []


# ------------------------------------------------- the conversation queue over the wire (ADR-202)


def build_queue_client(
    tmp_path: Path,
    provider: FakeProvider | None = None,
    *,
    workers: int = 1,
) -> tuple[TestClient, QueueStore, QueueEngine]:
    """An app holding a real queue table, real transcripts and a real, started pump.

    The seat ceiling is pinned to one rather than to the shipped two: almost every question
    here is about a row that is WAITING, and a ceiling of one makes that the default state
    rather than an accident of timing. The shipped number is the config's to own (and
    ``test_settings.py`` pins the live patch); this section asks only about the wire.
    """
    conn = connect(tmp_path / "maximus.db")
    migrate(conn)
    store = QueueStore(conn)
    transcripts = ConversationStore(conn)
    bus = EventBus(replay_size=256)
    answer_with = provider or FakeProvider([])
    runtime = TurnRuntime(answer_with, bus, health_interval_s=0.05)
    engine = QueueEngine(
        queue=store,
        conversations=transcripts,
        runtime=runtime,
        config=JobsConfig(queue_workers=workers),
        bus=bus,
    )
    app = create_app(
        runtime=runtime,
        bus=bus,
        provider=answer_with,
        token=TOKEN,
        capabilities=("chat.stream", "queue"),
        queue=engine,
    )
    return TestClient(app), store, engine


def slow_answerer() -> FakeProvider:
    """A worker that keeps streaming for about a second.

    The waiting-row tests ask what a SECOND row says while the first holds its seat; a
    provider that answers instantly turns "paused, waiting" into a state no socket read can
    catch. It is pacing, not policy — every asserted fact is a status, an id or a sentence.
    """
    return FakeProvider([ContentDelta(text="still going")] * 12, delay_s=0.05)


def read_queue_until(
    ws: Any, settled: Callable[[dict[str, Any]], bool], attempts: int = 40
) -> dict[str, Any]:
    """Read ``queue.state`` frames until one satisfies ``settled``.

    A mutation publishes at least two frames — the press and whatever the pump decides a beat
    later — and health frames land in between, so which one is "the answer" is the panel's
    question to keep asking, exactly like ``read_job_state_until`` above it.
    """
    for _ in range(attempts):
        frame = read_until(ws, "queue.state")
        payload: dict[str, Any] = frame["payload"]
        if settled(payload):
            return payload
    raise AssertionError(f"no queue.state frame settled in {attempts} reads")


def test_hello_carries_the_queue_surface_like_the_other_surfaces(tmp_path: Path):
    client, _store, _engine = build_queue_client(tmp_path)
    with client, open_socket(client) as ws:
        hello = ws.receive_json()

    assert hello["type"] == "session.hello"
    surface = hello["payload"]["queue"]
    assert surface["rows"] == []
    assert surface["max_workers"] == 1  # the ceiling THIS engine applies, not the shipped one
    assert surface["running"] == 0 and surface["waiting"] == 0
    assert "queue" in hello["payload"]["capabilities"]


def test_a_press_opens_a_row_names_its_worker_and_announces_its_ending(tmp_path: Path):
    answerer = FakeProvider([ContentDelta(text="the receipts are filed")])
    client, store, _engine = build_queue_client(tmp_path, answerer)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "queue.add", "prompt": "file the receipts"})
        # The started frame is the reducer's whole discard law in one field: every later
        # frame of this turn carries the turn id, and this one says the turn belongs to a
        # queue row — so the tokens can be kept out of the human transcript at the fold.
        started = read_until(ws, "turn.started")["payload"]
        assert started["queue_id"].startswith("q_")
        assert started["text"] == "file the receipts"
        row_id = started["queue_id"]
        notice = read_until(ws, "queue.notice")["payload"]

    assert notice["kind"] == "done"
    assert notice["queue_id"] == row_id
    assert "file the receipts" in notice["sentence"]
    closed = store.get(row_id)
    assert closed is not None and closed.status == "done"
    assert closed.output == "the receipts are filed"
    assert closed.conversation_id is not None  # the load path the panel's click will use


def test_a_row_over_the_seat_ceiling_is_painted_paused_and_cancellable(tmp_path: Path):
    client, store, _engine = build_queue_client(tmp_path, slow_answerer(), workers=1)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "queue.add", "prompt": "first job"})
        first = read_until(ws, "turn.started")["payload"]["queue_id"]
        ws.send_json({"type": "queue.add", "prompt": "second job"})
        paint = read_queue_until(
            ws, lambda payload: any(row["status"] == "paused" for row in payload["rows"])
        )
        second = next(row for row in paint["rows"] if row["status"] == "paused")
        assert second["prompt"] == "second job"
        assert second["turn_id"] == ""  # the pause is honest: no worker was ever started
        assert paint["running"] == 1 and paint["waiting"] == 1  # the chip's numbers, painted
        assert paint["max_workers"] == 1

        ws.send_json({"type": "queue.cancel", "queue_id": second["id"]})
        read_queue_until(
            ws, lambda payload: any(row["status"] == "cancelled" for row in payload["rows"])
        )

    second_row = store.get(second["id"])
    assert second_row is not None
    assert second_row.status == "cancelled"
    assert second_row.turn_id == ""
    assert store.get(first) is not None  # the running row was never touched by this cancel


def test_removing_a_running_row_is_refused_with_a_sentence_the_panel_can_paint(
    tmp_path: Path,
):
    client, store, _engine = build_queue_client(tmp_path, slow_answerer(), workers=1)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "queue.add", "prompt": "still working"})
        running = read_queue_until(
            ws, lambda payload: any(row["status"] == "running" for row in payload["rows"])
        )
        row_id = running["rows"][0]["id"]

        ws.send_json({"type": "queue.remove", "queue_id": row_id})
        paint = read_queue_until(ws, lambda payload: payload.get("problem") is not None)

    assert "still running" in paint["problem"]
    assert any(row["id"] == row_id for row in paint["rows"]), "the refusal changed nothing"
    assert store.get(row_id) is not None


def test_a_malformed_queue_frame_changes_nothing_and_the_socket_survives(tmp_path: Path):
    client, store, _engine = build_queue_client(tmp_path)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "queue.add", "prompt": ""})  # the command model's floor is 1
        ws.send_json({"type": "queue.list"})
        paint = read_queue_until(ws, lambda payload: True)

    assert paint["rows"] == []
    assert store.rows() == [], "a malformed frame must not half-apply"


def test_a_build_with_no_queue_layer_says_so_rather_than_showing_an_empty_panel(tmp_path: Path):
    client, _bus = build_client(FakeProvider([]))
    with client, open_socket(client) as ws:
        hello = ws.receive_json()
        ws.send_json({"type": "queue.list"})
        paint = read_until(ws, "queue.state")["payload"]

    assert "queue" not in hello["payload"], (
        "no queue layer at all is a different sentence from an empty queue"
    )
    assert paint["problem"] == "this build has no conversation queue"
    assert paint["rows"] == []


def test_queue_state_is_not_replayed_after_a_reconnect(tmp_path: Path):
    # ``queue.state`` joins ``STATE_TYPES``: the surface rides the hello, and a reconnect
    # that replayed stale snapshots under the fresh one would repaint a running row as
    # waiting — the same argument history and the security journal make for their lists.
    client, _store, _engine = build_queue_client(tmp_path, slow_answerer(), workers=1)
    with client:
        with open_socket(client) as ws:
            hello = ws.receive_json()
            mark = hello["seq"]
            ws.send_json({"type": "queue.add", "prompt": "before the drop"})
            read_until(ws, "turn.started")

        with open_socket(client) as ws:
            hello = ws.receive_json()
            types = drain_replay(ws, mark)
            assert "queue.state" not in types
            assert "queue.notice" not in types
            assert hello["payload"]["queue"]["rows"], "the hello carries it instead"


# --------------------------------------------------------------------- skills over the wire


def build_skills_client(
    tmp_path: Path,
    provider: FakeProvider | None = None,
    fetcher: SkillFetcher | None = None,
) -> tuple[TestClient, SkillsService, ConversationStore]:
    """An app holding a real skills directory and a real conversation log.

    Both are real because the two questions this feature answers are about them: "is this skill
    switched on, and is it reaching the model" is a question about files on disk, and "what skill
    could come out of this conversation" is a question about the rows the person actually wrote.

    The fetcher is the exception and is a stub: it stands in for a third-party program that clones
    repositories, and a socket test that cloned one would be a test that depends on the network.
    ``None`` is the real case of a machine with no fetcher installed.
    """
    conn = connect(tmp_path / "maximus.db")
    migrate(conn)
    conversations = ConversationStore(conn)
    bus = EventBus(replay_size=256)
    answer_with = provider or FakeProvider([])
    config = load_config(tmp_path / "absent.toml", env={})
    skill_store = SkillStore(tmp_path / "skills")
    skill_store.load()
    # The same order the launcher uses: the service first, because the runtime is handed the
    # service's hook when it is built. ``runtime`` is named after the lambda that reads it, which is
    # fine — the lambda only runs once a turn is submitted.
    skills = SkillsService(
        store=skill_store,
        config=config.skills,
        provider=answer_with,
        params=generation_params(config.llm),
        conversations=conversations,
        slot_busy=lambda: runtime.active_turn_id is not None,
        bus=bus,
        fetcher=fetcher,
    )
    runtime = TurnRuntime(
        answer_with,
        bus,
        params=generation_params(config.llm),
        system_prompt=config.system_prompt,
        health_interval_s=0.05,
        skills_provider=skills.context_hook(),
    )
    app = create_app(
        runtime=runtime,
        bus=bus,
        provider=answer_with,
        token=TOKEN,
        capabilities=("chat.stream", "skills"),
        skills=skills,
        conversations=conversations,
    )
    return TestClient(app), skills, conversations


def create_skill_over_the_wire(ws: Any, **overrides: object) -> dict[str, Any]:
    """Send a plain ``skill.create`` and hand back the frame that answers it."""
    ws.send_json(
        {
            "type": "skill.create",
            "name": "Tidy diffs",
            "prompt": "Show the diff before the summary.",
            **overrides,
        }
    )
    answer: dict[str, Any] = read_until(ws, "skills.state")["payload"]
    return answer


def test_a_skill_written_in_the_panel_reaches_every_socket_and_the_disk(tmp_path: Path):
    client, skills, _conversations = build_skills_client(tmp_path)

    with client, open_socket(client) as ws:
        ws.receive_json()
        paint = create_skill_over_the_wire(ws, summary="from the chat about diffs")

    assert paint["counts"] == {
        "skills": 1,
        "enabled": 1,
        "from_conversation": 0,
        "downloaded": 0,
        "broken": 0,
    }
    assert paint["enabled"] is True, (
        "the machine-wide switch travels, or the panel cannot say why nothing is injected"
    )
    assert paint["dir"] == str(tmp_path / "skills")
    assert (paint["injected"], paint["omitted"]) == (1, 0)
    row = paint["skills"][0]
    assert (row["name"], row["prompt"], row["summary"]) == (
        "Tidy diffs",
        "Show the diff before the summary.",
        "from the chat about diffs",
    )
    assert (tmp_path / "skills" / f"{row['id']}.json").is_file(), (
        "the file is the record, so the panel is not the only way to have a skill"
    )
    assert skills.store.skills()[0].id == row["id"]


def test_a_window_that_opens_at_noon_answers_the_budget_without_being_asked(tmp_path: Path):
    """``session.hello`` carries the surface, including what the character budget did.

    A person with three activated skills and a small budget should see "two of the three are
    reaching the model" before they send a single command — and a directory with an unreadable file
    in it must not be painted as "you have no skills".
    """
    client, skills, _conversations = build_skills_client(tmp_path)
    skills.create(name="fits", prompt="short one")
    skills.create(name="does not fit", prompt="y" * 4_500)
    (tmp_path / "skills" / "typo.json").write_text("{ nope", encoding="utf-8")
    skills.list_skills()

    with client, open_socket(client) as ws:
        hello = ws.receive_json()

    paint = hello["payload"]["skills"]
    assert paint["counts"] == {
        "skills": 2,
        "enabled": 2,
        "from_conversation": 0,
        "downloaded": 0,
        "broken": 1,
    }
    assert len(paint["problems"]) == 1 and "typo.json" in paint["problems"][0]
    assert paint["max_context_chars"] == 4_000
    assert (paint["injected"], paint["omitted"]) == (1, 1)


def test_a_skill_update_changes_only_the_field_the_panel_named(tmp_path: Path):
    client, _skills, _conversations = build_skills_client(tmp_path)
    with client, open_socket(client) as ws:
        ws.receive_json()
        created = create_skill_over_the_wire(ws)
        skill_id = created["skills"][0]["id"]

        ws.send_json({"type": "skill.update", "skill_id": skill_id, "prompt": "Show it after."})
        edited = read_until(ws, "skills.state")["payload"]
        assert edited["skills"][0]["prompt"] == "Show it after."
        assert edited["skills"][0]["name"] == "Tidy diffs", "a stale window cannot rewrite the name"

        ws.send_json({"type": "skill.update", "skill_id": skill_id, "enabled": False})
        off = read_until(ws, "skills.state")["payload"]
        assert off["skills"][0]["enabled"] is False
        assert (off["injected"], off["omitted"]) == (0, 0), (
            "switching a skill off takes it out of the next turn, and the paint says so"
        )


def test_a_delete_removes_the_row_and_the_file(tmp_path: Path):
    client, _skills, _conversations = build_skills_client(tmp_path)
    with client, open_socket(client) as ws:
        ws.receive_json()
        created = create_skill_over_the_wire(ws)
        skill_id = created["skills"][0]["id"]

        ws.send_json({"type": "skill.delete", "skill_id": skill_id})
        paint = read_until(ws, "skills.state")["payload"]

    assert paint["counts"]["skills"] == 0
    assert not (tmp_path / "skills" / f"{skill_id}.json").exists()


def test_a_skill_that_is_not_there_is_answered_with_what_it_might_have_been(tmp_path: Path):
    client, _skills, _conversations = build_skills_client(tmp_path)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "skill.update", "skill_id": "skill_0000000000000009", "name": "x"})
        refused = read_until(ws, "skills.rejected")["payload"]

    assert "skill_0000000000000009" in refused["reason"]
    assert refused["fields"] == ["skill_id"]


def test_a_skill_without_a_prompt_is_refused_in_words(tmp_path: Path):
    client, skills, _conversations = build_skills_client(tmp_path)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "skill.create", "name": "empty", "prompt": "   "})
        refused = read_until(ws, "skills.rejected")["payload"]

    assert "needs a prompt" in refused["reason"]
    assert refused["fields"] == ["prompt"]
    assert skills.store.skills() == []


def test_a_skill_frame_the_command_model_refuses_never_reaches_the_directory(tmp_path: Path):
    client, skills, _conversations = build_skills_client(tmp_path)
    with client, open_socket(client) as ws:
        ws.receive_json()
        # A name over ``SKILL_NAME_MAX`` fails to parse, so the frame is dropped — the same answer a
        # typo in any other command gets. The panel keeps its last honest paint.
        ws.send_json({"type": "skill.create", "name": "n" * 81, "prompt": "one line"})
        ws.send_json({"type": "skill.create", "name": "real", "prompt": "one line"})
        paint = read_until(ws, "skills.state")["payload"]

    assert [row["name"] for row in paint["skills"]] == ["real"], (
        "a refused frame must not half-apply"
    )
    assert [skill.name for skill in skills.store.skills()] == ["real"]


def test_a_skill_prompt_longer_than_the_old_cap_is_written_and_then_counted_out(tmp_path: Path):
    """ADR-094: the wire has no bound on the prompt, and the block budget is what bounds a turn.

    The 9 000-character prompt used to make this frame fail to parse, which meant the only way to
    learn that a published skill was long was that it could not be installed. Now it is written
    whole, and the shipped 4 000-character budget is what leaves it out of the block — counted, in
    the same frame, rather than cut mid-sentence.
    """
    client, skills, _conversations = build_skills_client(tmp_path)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "skill.create", "name": "long", "prompt": "x" * 9_000})
        paint = read_until(ws, "skills.state")["payload"]

    assert len(skills.store.skills()[0].prompt) == 9_000, "saved as it was sent"
    assert paint["omitted"] == 1 and paint["injected"] == 0, (
        "and the frame says plainly that it is not reaching a turn at this budget"
    )
    assert paint["max_context_chars"] == 4_000, "the budget it was measured against is in the frame"


def test_a_skill_added_in_an_editor_while_the_app_runs_shows_up_on_skill_list(tmp_path: Path):
    client, skills, _conversations = build_skills_client(tmp_path)
    hand_written = {
        "id": "skill_0000000000000abc",
        "name": "typed in an editor",
        "prompt": "answer in one paragraph",
        "enabled": True,
        "created_at": "2026-01-01T00:00:00Z",
        "updated_at": "2026-01-01T00:00:00Z",
        "source": "manual",
        "conversation_id": "",
        "summary": "",
    }
    (tmp_path / "skills").mkdir(parents=True, exist_ok=True)
    (tmp_path / "skills" / "skill_0000000000000abc.json").write_text(
        json.dumps(hand_written), encoding="utf-8"
    )

    with client, open_socket(client) as ws:
        hello = ws.receive_json()
        assert hello["payload"]["skills"]["counts"]["skills"] == 0, (
            "this process read the directory at launch, and the file arrived after"
        )
        ws.send_json({"type": "skill.list"})
        paint = read_until(ws, "skills.state")["payload"]

    assert [row["name"] for row in paint["skills"]] == ["typed in an editor"]
    assert skills.store.get("skill_0000000000000abc") is not None


def test_reading_a_skill_out_of_the_conversation_proposes_it_without_saving_it(tmp_path: Path):
    """The confirmation step the brief asks for, end to end over the socket.

    The conversation is sent to the model, the model's reading of it comes back as a proposal, and
    nothing is written until the person answers. A proposal is also not replayed: a window that
    connects later never saw the conversation, so it cannot be asked to confirm a skill out of it.
    """
    provider = FakeProvider(
        [
            ContentDelta(
                text=json.dumps(
                    {
                        "name": "Check migrations first",
                        "summary": "The conversation was about a slow migration.",
                        "prompt": "Before optimising a migration, read the schema it touches.",
                    }
                )
            )
        ]
    )
    client, _skills, conversations = build_skills_client(tmp_path, provider)
    conversations.append(role="user", content="why is the migration slow?")
    conversations.append(role="assistant", content="because it re-opens the connection per row")

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "skill.distil", "note": "one about migrations"})
        proposal = read_until(ws, "skills.proposal")["payload"]

        assert proposal["name"] == "Check migrations first"
        assert proposal["prompt"] == "Before optimising a migration, read the schema it touches."
        assert proposal["conversation_id"] == conversations.active_conversation_id()
        assert proposal["model"] == FAKE_MODEL
        assert "read 2 message(s)" in proposal["note"]
        assert proposal["proposal_id"].startswith("proposal_")

        # Confirming is an ordinary create carrying the text that was just shown.
        ws.send_json(
            {
                "type": "skill.create",
                "name": proposal["name"],
                "prompt": proposal["prompt"],
                "summary": proposal["summary"],
                "source": "conversation",
                "conversation_id": proposal["conversation_id"],
            }
        )
        paint = read_until(ws, "skills.state")["payload"]

    assert provider.calls == 1, "one conversation, one model call"
    assert provider.last_params is not None and provider.last_params.tools == []
    assert paint["counts"] == {
        "skills": 1,
        "enabled": 1,
        "from_conversation": 1,
        "downloaded": 0,
        "broken": 0,
    }
    assert paint["skills"][0]["conversation_id"] == proposal["conversation_id"]

    # A second window gets the saved skill and not the question it never saw.
    with client, open_socket(client) as ws:
        hello = ws.receive_json()
    assert hello["payload"]["skills"]["counts"]["skills"] == 1


def test_a_distil_of_an_empty_conversation_says_so_rather_than_proposing_nothing(tmp_path: Path):
    client, skills, _conversations = build_skills_client(tmp_path)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "skill.distil"})
        refused = read_until(ws, "skills.rejected")["payload"]

    assert "nothing in it to read" in refused["reason"]
    assert skills.store.skills() == []


def test_an_activated_skill_reaches_the_next_turn_and_adds_no_tool(tmp_path: Path):
    """The feature in one frame each way, and the security claim checked in the request body.

    A skill switched on in the panel has to reach the model as its own system message — and it must
    not widen what the model may ask for. ``tools == []`` in the request is the checkable version of
    "a skill is an instruction about how to answer, never an authorisation".
    """
    provider = FakeProvider([ContentDelta(text="noted")])
    client, _skills, _conversations = build_skills_client(tmp_path, provider)

    with client, open_socket(client) as ws:
        ws.receive_json()
        create_skill_over_the_wire(ws)
        ws.send_json({"type": "turn.submit", "text": "hello"})
        for _ in range(40):
            if ws.receive_json()["type"] == "turn.completed":
                break

    request = provider.last_messages or []
    system_blocks = [message.content or "" for message in request if message.role == "system"]
    assert any("Show the diff before the summary." in block for block in system_blocks), (
        "the skill is in the turn, or switching it on did nothing"
    )
    skills_block = next(
        block for block in system_blocks if "Show the diff before the summary." in block
    )
    assert skills_block.startswith("Skills this person activated"), (
        "the block says what it is, rather than arriving as anonymous instructions"
    )
    assert "never approves a tool call" in skills_block
    assert request[0].content != skills_block, "the base instructions stay byte-identical"
    assert provider.last_params is not None and provider.last_params.tools == []


def test_a_build_with_no_skills_layer_says_so_rather_than_showing_an_empty_panel(tmp_path: Path):
    client, _bus = build_client(FakeProvider([]))
    with client, open_socket(client) as ws:
        hello = ws.receive_json()
        ws.send_json({"type": "skill.list"})
        refused = read_until(ws, "skills.rejected")["payload"]

    assert "skills" not in hello["payload"], (
        "no skills layer at all is a different sentence from no skills yet"
    )
    assert refused["reason"] == "this build has no skills layer"


# ------------------------------------------------------------------ downloading over the wire


def test_a_search_over_the_socket_answers_with_the_index_and_installs_nothing(tmp_path: Path):
    fetcher = StubFetcher(tmp_path)
    fetcher.results = (
        SkillSearchResult(
            name="azure-prepare",
            source="microsoft/azure-skills",
            installs=567_000,
            page="https://skills.sh/microsoft/azure-skills/azure-prepare",
        ),
    )
    client, skills, _conversations = build_skills_client(tmp_path, fetcher=fetcher)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "skill.search", "query": "prepare"})
        frame = read_until(ws, "skills.search")["payload"]
        ws.send_json({"type": "skill.search", "query": "prepare", "owner": "microsoft"})
        narrowed = read_until(ws, "skills.search")["payload"]

    assert frame["query"] == "prepare"
    assert frame["owner"] == "", "nobody narrowed this page, and the frame says so"
    assert [(row["source"], row["name"]) for row in frame["results"]] == [
        ("microsoft/azure-skills", "azure-prepare")
    ], "whose repository, and which skill inside it — the two things to read before installing"
    assert frame["results"][0]["installs"] == 567_000
    assert frame["results"][0]["page"] == "https://skills.sh/microsoft/azure-skills/azure-prepare"

    assert narrowed["owner"] == "microsoft", (
        "the panel labels the page with this, so a page narrowed to one publisher has to arrive "
        "saying it was — otherwise it reads like the whole index"
    )
    assert fetcher.searches[-1] == ("prepare", "microsoft")

    assert skills.store.skills() == [], "a search writes nothing, whatever it found"


def test_a_search_frame_is_not_handed_to_a_window_that_opened_afterwards(tmp_path: Path):
    """``skills.search`` answers one window's question; it is not a surface.

    Replaying it would show a second window a list of things to install that nobody in that window
    asked for, and the panel cannot tell the two apart because the frame carries no addressee.
    """
    fetcher = StubFetcher(tmp_path)
    fetcher.results = (SkillSearchResult(name="one", source="someone/skills"),)
    client, _skills, _conversations = build_skills_client(tmp_path, fetcher=fetcher)

    with client, open_socket(client) as first:
        first.receive_json()
        first.send_json({"type": "skill.search", "query": "one"})
        read_until(first, "skills.search")

        with open_socket(client) as second:
            assert second.receive_json()["type"] == "session.hello"
            second.send_json({"type": "skill.list"})
            seen: list[str] = []
            for _ in range(8):
                frame = second.receive_json()
                seen.append(frame["type"])
                if frame["type"] == "skills.state":
                    break

    assert "skills.search" not in seen, seen


def test_a_search_result_can_be_installed_and_arrives_switched_off(tmp_path: Path):
    """The three presses the person makes, seen from the wire: search, install, activate.

    Install alone does not put a stranger's instructions in front of the model, and the frame that
    answers it is the proof: the row is there, and it is off.
    """
    fetcher = StubFetcher(tmp_path)
    fetcher.fetched = fetched_from()
    client, skills, _conversations = build_skills_client(tmp_path, fetcher=fetcher)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {"type": "skill.install", "source": "microsoft/azure-skills", "skill": "review-diff"}
        )
        paint = read_until(ws, "skills.state")["payload"]

    row = paint["skills"][0]
    assert (row["source"], row["enabled"]) == ("downloaded", False)
    assert (row["origin"], row["upstream"]) == ("microsoft/azure-skills", "review-diff")
    assert (row["hash"], row["extra_files"]) == ("a" * 64, 1)
    assert paint["counts"] == {
        "skills": 1,
        "enabled": 0,
        "from_conversation": 0,
        "downloaded": 1,
        "broken": 0,
    }
    assert (paint["injected"], paint["omitted"]) == (0, 0)
    on_disk = json.loads((tmp_path / "skills" / f"{row['id']}.json").read_text(encoding="utf-8"))
    assert on_disk["origin"] == "microsoft/azure-skills", (
        "the provenance is in the file, so it survives a restart and a hand-edit alike"
    )
    assert skills.store.skills()[0].id == row["id"]


def test_a_downloaded_row_can_be_updated_and_new_words_stop_it_being_in_effect(tmp_path: Path):
    fetcher = StubFetcher(tmp_path)
    fetcher.fetched = fetched_from()
    client, _skills, _conversations = build_skills_client(tmp_path, fetcher=fetcher)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {"type": "skill.install", "source": "microsoft/azure-skills", "skill": "review-diff"}
        )
        installed = read_until(ws, "skills.state")["payload"]
        skill_id = installed["skills"][0]["id"]

        ws.send_json({"type": "skill.update", "skill_id": skill_id, "enabled": True})
        on = read_until(ws, "skills.state")["payload"]
        assert (on["injected"], on["omitted"]) == (1, 0), "the person activated it by name"

        fetcher.fetched = fetched_from(hash_="b" * 64, prompt="read the diff and the tests")
        ws.send_json({"type": "skill.update_source", "skill_id": skill_id})
        updated = read_until(ws, "skills.state")["payload"]

    assert updated["skills"][0]["prompt"] == "read the diff and the tests"
    assert updated["skills"][0]["hash"] == "b" * 64
    assert updated["skills"][0]["enabled"] is False, (
        "the text in effect is no longer the text that was last read, so it is not in effect"
    )
    assert (updated["injected"], updated["omitted"]) == (0, 0)


def test_an_update_that_found_the_same_version_says_so_in_the_notice_the_panel_already_shows(
    tmp_path: Path
):
    fetcher = StubFetcher(tmp_path)
    fetcher.fetched = fetched_from()
    client, _skills, _conversations = build_skills_client(tmp_path, fetcher=fetcher)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {"type": "skill.install", "source": "microsoft/azure-skills", "skill": "review-diff"}
        )
        installed = read_until(ws, "skills.state")["payload"]
        ws.send_json({"type": "skill.update_source", "skill_id": installed["skills"][0]["id"]})
        refused = read_until(ws, "skills.rejected")["payload"]

    assert "nothing was changed" in refused["reason"]


def test_a_download_command_on_a_machine_with_no_fetcher_says_what_is_missing(tmp_path: Path):
    """The same sentence the startup log printed, because it is the same resolution."""
    client, _skills, _conversations = build_skills_client(tmp_path)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "skill.search", "query": "anything"})
        refused = read_until(ws, "skills.rejected")["payload"]

    assert "no skill fetcher" in refused["reason"]


def test_the_hello_says_whether_this_machine_can_download(tmp_path: Path):
    """The panel decides whether to draw a search box from this, so it has to be in the first
    frame it is sent."""
    with_fetcher, _skills, _conversations = build_skills_client(
        tmp_path, fetcher=StubFetcher(tmp_path)
    )
    with with_fetcher, open_socket(with_fetcher) as ws:
        paint = ws.receive_json()["payload"]["skills"]
    assert paint["can_download"] is True
    assert paint["fetcher"] == "skills@1.7.4 (stub)"

    without, _skills, _conversations = build_skills_client(tmp_path / "other")
    with without, open_socket(without) as ws:
        bare = ws.receive_json()["payload"]["skills"]
    assert bare["can_download"] is False
    assert bare["fetcher"] == ""


def test_a_search_with_nothing_to_search_for_is_refused_before_the_fetcher_runs(tmp_path: Path):
    fetcher = StubFetcher(tmp_path)
    client, _skills, _conversations = build_skills_client(tmp_path, fetcher=fetcher)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "skill.search", "query": ""})
        failed = read_until(ws, "command.failed")["payload"]

    assert failed["command"] == "skill.search"
    assert fetcher.calls == [], "the contract refuses the frame; the fetcher is never asked"


# ------------------------------------------------------- MCP Bundles, over the wire (ADR-154)


def test_the_bundle_capability_tracks_the_directory_a_bundle_would_land_in(tmp_path: Path):
    """"Install a bundle" is only a control where a bundle can actually land.

    The directory is the capability's whole condition beside the definitions file: a build that
    can unpack code with nowhere to record the row is a build that should not be asked to.
    """
    with_dir, _store, _owner = build_mcp_client(tmp_path, bundles_dir=tmp_path / "bundles")
    with with_dir, open_socket(with_dir) as ws:
        hello = ws.receive_json()["payload"]
    assert "mcp.bundles" in hello["capabilities"]
    assert "mcp" in hello["capabilities"]

    without, _store, _owner = build_mcp_client(tmp_path / "no-bundles")
    with without, open_socket(without) as ws:
        bare = ws.receive_json()["payload"]
    assert "mcp.bundles" not in bare["capabilities"]


def test_a_bundle_file_from_the_picker_lands_a_pinned_row_and_starts_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The whole ask in one frame: a person's ``.mcpb`` file becomes an ordinary row."""
    from maximus.mcp import bundles
    from tests.test_mcpb import node_bundle

    monkeypatch.setattr(bundles, "find_node", lambda: "node")
    mcpb = tmp_path / "hello.mcpb"
    mcpb.write_bytes(node_bundle())
    bundles_dir = tmp_path / "bundles"
    client, store, owner = build_mcp_client(tmp_path, bundles_dir=bundles_dir)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.install_bundle", "path": str(mcpb)})
        paint = read_until(ws, "mcp.servers")

    rows = store.entries()
    assert [row.name for row in rows] == ["hello-bundle"]
    assert rows[0].command == "node"
    assert "Installed from MCP Bundle Hello Bundle@1.2.3 (node)" in rows[0].note
    assert rows[0].note.endswith(", unsigned")
    assert (bundles_dir / "hello-bundle@1.2.3" / "manifest.json").is_file()
    assert [spec.name for spec in owner.started] == ["hello-bundle"]
    assert paint["payload"]["applied"] == "live"


def test_an_install_frame_naming_two_sources_is_answered_not_dropped(tmp_path: Path):
    """A known command with a field shape this build will not take is a pressed button."""
    client, _store, _owner = build_mcp_client(tmp_path, bundles_dir=tmp_path / "bundles")

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {"type": "mcp.install_bundle", "path": "x.mcpb", "url": "https://x.example/x.mcpb"}
        )
        failed = read_until(ws, "command.failed")["payload"]

    assert failed["command"] == "mcp.install_bundle"
    assert "one source" in failed["reason"]


def test_a_bundle_file_that_is_not_there_answers_instead_of_going_quiet(tmp_path: Path):
    client, _store, _owner = build_mcp_client(tmp_path, bundles_dir=tmp_path / "bundles")

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.install_bundle", "path": str(tmp_path / "gone.mcpb")})
        refused = read_until(ws, "mcp.rejected")["payload"]

    assert "could not be read" in refused["reason"]


def test_a_bundle_the_unpacker_refuses_reaches_the_panel_as_a_sentence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The refusal sentence is the panel's; it does not stay in the log."""
    from maximus.mcp import bundles
    from tests.test_mcpb import bundle_zip

    monkeypatch.setattr(bundles, "find_node", lambda: "node")
    broken = tmp_path / "broken.mcpb"
    broken.write_bytes(bundle_zip({"server/index.js": "x"}))  # a ZIP with no manifest at all
    bundles_dir = tmp_path / "bundles"
    client, store, _owner = build_mcp_client(tmp_path, bundles_dir=bundles_dir)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.install_bundle", "path": str(broken)})
        refused = read_until(ws, "mcp.rejected")["payload"]

    assert "manifest.json" in refused["reason"]
    assert store.entries() == ()
    # Refused at the manifest, before the directory was ever made.
    assert not bundles_dir.exists()


def test_a_store_refusal_takes_the_unpacked_tree_back_with_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The half-installed state is the one this handler promises not to leave.

    ``add`` does not refuse a taken name — a definition is *replaced*, as its docstring says — so
    the store refusal the handler reacts to is simulated here rather than coaxed out of the real
    store. That is stated because the alternative is a check that quietly asserts nothing: what
    this drives is the handler's reaction — the tree deleted before the sentence is published —
    and it is the handler, not the store, that is under test.
    """
    from maximus.mcp import bundles
    from maximus.mcp.own import McpStoreError
    from tests.test_mcpb import node_bundle

    monkeypatch.setattr(bundles, "find_node", lambda: "node")

    def refusing_add(self: McpServerStore, server: OwnServer) -> None:
        raise McpStoreError("the definitions file could not be written", ())

    monkeypatch.setattr(McpServerStore, "add", refusing_add)
    mcpb = tmp_path / "hello.mcpb"
    mcpb.write_bytes(node_bundle())
    bundles_dir = tmp_path / "bundles"
    client, store, owner = build_mcp_client(tmp_path, bundles_dir=bundles_dir)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.install_bundle", "path": str(mcpb)})
        refused = read_until(ws, "mcp.rejected")["payload"]

    assert "could not be written" in refused["reason"]
    assert list(bundles_dir.iterdir()) == []
    assert store.entries() == ()
    assert owner.started == []


def test_removing_an_installed_row_retires_the_tree_it_unpacked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The control that installs is the control that uninstalls (ADR-154).

    A hand-written row has always been fully deleted by ``mcp.remove``, because a definition is
    the whole definition. A row an install wrote *also* left an unpacked tree, and leaving it
    behind would leave third-party code on disk with no row to run it and no control left that
    reaches it. This drives the symmetric pair over one socket against the real store: install,
    then remove, then the tree is gone.
    """
    from maximus.mcp import bundles
    from tests.test_mcpb import node_bundle

    monkeypatch.setattr(bundles, "find_node", lambda: "node")
    mcpb = tmp_path / "hello.mcpb"
    mcpb.write_bytes(node_bundle())
    bundles_dir = tmp_path / "bundles"
    tree = bundles_dir / "hello-bundle@1.2.3"
    client, store, _owner = build_mcp_client(tmp_path, bundles_dir=bundles_dir)

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.install_bundle", "path": str(mcpb)})
        read_until(ws, "mcp.servers")
        assert tree.is_dir()
        ws.send_json({"type": "mcp.remove", "name": "hello-bundle"})
        read_until(ws, "mcp.servers")

    assert store.entries() == ()
    assert not tree.exists()


def test_the_catalog_frame_carries_the_bundle_fields_end_to_end(tmp_path: Path):
    """A search hit the panel can act on must survive the frame, not just the lookup.

    The unit test in ``test_mcpb.py`` proves ``hit_from_entry`` fills the fields; this proves
    ``_catalog_frame`` does not drop them — the miss ADR-154's own plan names for the old
    ``capped`` count, which arrived as a silent zero for the same reason.
    """
    entry = {
        "server": {
            "name": "io.github.ac/hello",
            "title": "Hello Bundle",
            "description": "one bundle",
            "version": "1.0.0",
            "packages": [
                {
                    "registryType": "mcpb",
                    "identifier": "https://github.com/ac/hello/releases/download/v1/hello.mcpb",
                    "fileSha256": "ab" * 32,
                    "version": "1.0.0",
                    "transport": {"type": "stdio"},
                }
            ],
        }
    }
    client, _store, _owner = build_mcp_client(
        tmp_path, catalog=registry_answering([entry]), bundles_dir=tmp_path / "bundles"
    )

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "mcp.search", "query": "hello"})
        answer = read_until(ws, "mcp.catalog")["payload"]

    hit = answer["hits"][0]
    assert hit["registry_type"] == "mcpb"
    assert hit["bundle_url"] == "https://github.com/ac/hello/releases/download/v1/hello.mcpb"
    assert hit["bundle_sha256"] == "ab" * 32
    assert "press install bundle" in hit["problem"]


# ------------------------------------------------------------------ documents over the wire
#
# ADR-162's acceptance lives here rather than in ``tests/test_rag_service.py`` because the
# question is the ROUTE's: the handler spawns a walk instead of awaiting it, so the socket
# that started a minutes-to-tens-of-minutes job (ADR-161's measured 547 s + 16.5 min) keeps
# answering turns, keeps refusing second walks, and still hears the ``documents.stop`` frame
# that ends the walk. The service's own decisions — refusal sentences, stop at boundaries,
# frames — are pinned where they are made; what these tests refuse to fake is the wiring.


class QuietQdrant:
    """A collection that records deletes and never dials a socket (ADR-162 route tests).

    The fake walks finish before their client makes any request, so this one exists to be
    entered and exited — which the real service does around every walk. A fake that raised
    on entry would silently turn every route test into a fatal-line test, and the failure
    would look like the route's.
    """

    def __init__(self, *, scrolled: list[dict[str, Any]] | None = None) -> None:
        self.deleted: list[tuple[str, str, str]] = []
        # ADR-170: the map's enumerate door. A route test that scrolls answers with what
        # the caller planted; the default stays the empty collection every walk test had.
        self.scrolled: list[dict[str, Any]] = scrolled if scrolled is not None else []
        self.scrolls: list[tuple[str, Any, int]] = []

    def __enter__(self) -> QuietQdrant:
        return self

    def __exit__(self, *exc: object) -> Literal[False]:
        return False

    def delete_points_by_payload(self, name: str, key: str, value: str) -> None:
        self.deleted.append((name, key, value))

    def scroll_points(
        self, name: str, *, with_payload: Any = True, limit: int = 64
    ) -> list[dict[str, Any]]:
        self.scrolls.append((name, with_payload, limit))
        return list(self.scrolled)


def gated_walk(entered: threading.Event, gate: threading.Event) -> Callable[..., IndexReport]:
    """A walk that starts, holds until told, and lands as stopped if Stop reached it.

    The hold *is* the test: every assertion these tests make is about a window during a
    real walk, and the measured duration of a real walk is minutes — a test cannot afford
    one, so the walk holds open instead. The flag check is ``index_root``'s own rule: a
    walk looks at the stop flag at its own boundary and nowhere else.
    """

    def walk(**kwargs: Any) -> IndexReport:
        report = IndexReport(root=kwargs["root"])
        entered.set()
        deadline = time.monotonic() + 10.0
        while not gate.is_set() and not kwargs["stop_requested"]():
            if time.monotonic() > deadline:
                raise AssertionError("the walk was never released")
            time.sleep(0.01)
        report.seen = 1
        report.indexed = 1
        report.chunks = 3
        report.stopped = bool(kwargs["stop_requested"]())
        return report

    return walk


def build_documents_client(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    walk: Callable[..., IndexReport] | None = None,
    scrolled: list[dict[str, Any]] | None = None,
    embedder: Any = None,
) -> tuple[TestClient, DocumentsService, DocumentsStore]:
    """The socket over a real :class:`DocumentsService` and a real store.

    The service under test is the real one — these tests are about the path from a click
    to a frame and back, so faking the service would fake the thing under test. Only the
    two dial-outs that leave this process are faked at the service's own seams:
    ``index_root`` (the walk, minutes of real work) and ``availability`` (the person's
    container — every test in this file stays off their database, as ADR-160/161 decided).
    """
    conn = connect(tmp_path / "maximus.db")
    migrate(conn)
    store = DocumentsStore(conn)
    bus = EventBus(replay_size=256)
    provider = FakeProvider([ContentDelta(text="still answering")])
    runtime = TurnRuntime(provider, bus, health_interval_s=0.05)
    rag = RagConfig(enabled=True)
    service = DocumentsService(
        rag_source=lambda: rag,
        store=store,
        data_dir=tmp_path,
        bus=bus,
        client_factory=lambda _rag: QuietQdrant(scrolled=scrolled),  # type: ignore[arg-type,return-value]
        # ADR-174 opened the seam for searched map asks; the default stays the shipped
        # "nothing behind an empty box" — a plain map ask must never dial it. (The old
        # line's `type: ignore[arg-type]` went unused the moment the seam became a typed
        # `Any` parameter: mypy now sees the lambda return an Any, which fits.)
        embedder_factory=lambda **_kw: embedder,
    )
    monkeypatch.setattr(
        rag_service,
        "availability",
        lambda _rag: RagAvailability(
            True, "collection maximus_documents has 0 points", points=0
        ),
    )
    if walk is not None:
        monkeypatch.setattr(rag_service, "index_root", walk)
    app = create_app(
        runtime=runtime,
        bus=bus,
        provider=provider,
        token=TOKEN,
        capabilities=("chat.stream", "documents"),
        documents=service,
    )
    return TestClient(app), service, store


def test_the_documents_panel_arrives_on_the_hello_and_the_capability(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Before the drawer can open, the window has to know this build has one.

    The chip word and the surface ride the same frame — ``documents`` in ``capabilities``
    draws the chip, and the surface is what the drawer paints on its first open. A window
    that had to round-trip before it could say "retrieval is switched off" would paint an
    empty panel first and the sentence after, which is the dead end this row refuses.
    """
    client, service, _store = build_documents_client(tmp_path, monkeypatch)
    with client, open_socket(client) as ws:
        hello = ws.receive_json()

    assert hello["type"] == "session.hello"
    assert "documents" in hello["payload"]["capabilities"]
    surface = hello["payload"]["documents"]
    assert surface["sources"] == []
    assert surface["running_root"] == "" and surface["stopping"] is False
    assert surface["enabled"] is True
    # This venv carries the [rag] extra (measured, not assumed); the `-NoRag` build that
    # does not gets the whole capability — chip included — from ``documents_capability()``,
    # pinned in ``tests/test_rag_service.py``.
    assert surface["extra_present"] is True
    assert surface["collection"] == "maximus_documents"
    # ``exclude_none`` on the hello: an uncounted collection is an absent key, never a 0.
    assert "points_count" not in surface and "last_run" not in surface
    assert service.surface().problem is None
    # ADR-165's six night-clock fields travel even where no clock is built: the drawer's
    # schedule block paints from these defaults rather than guessing. The two ``None``s are
    # absent keys for the same reason ``points_count`` is — no planned fire is not a time,
    # and an empty ledger is not last night's failure.
    assert surface["schedule"] == "" and surface["schedule_enabled"] is False
    assert surface["idle_only"] is True and surface["catch_up"] is True
    assert "next_run_at" not in surface and "last_run_at" not in surface


def test_a_walk_in_flight_leaves_the_socket_answering_turns_and_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The acceptance sentence, acted out: the handler returns before the walk finishes.

    While one walk holds the worker, the same socket streams a full turn, paints a state
    frame that shows the walk running, and carries a stop that the walk honours at its
    own file boundary. That last part is not free: the stop has to *arrive* at a flag a
    worker thread is polling, which is why the fake checks it the way ``index_root`` does
    rather than taking a cancel the production code would never send.
    """
    entered, gate = threading.Event(), threading.Event()
    client, service, _store = build_documents_client(
        tmp_path, monkeypatch, walk=gated_walk(entered, gate)
    )
    # A real directory on disk: the route's own preflight refuses a path this process
    # cannot open, and a fake root here would test that gate instead of the walk.
    root = str(tmp_path / "corpus")
    (tmp_path / "corpus").mkdir()

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "documents.index", "root": root})
        assert entered.wait(10.0), "the walk never started"
        opened = read_until(ws, "documents.progress")["payload"]
        assert opened["status"] == "started" and opened["root"] == root

        ws.send_json({"type": "turn.submit", "text": "while the walk runs"})
        read_until(ws, "turn.completed")

        ws.send_json({"type": "documents.list", "root": ""})
        painted = read_until(ws, "documents.state")["payload"]
        assert painted["running_root"] == root
        assert painted["stopping"] is False

        ws.send_json({"type": "documents.stop", "root": root})
        stopping = read_until(ws, "documents.progress")["payload"]
        assert stopping["status"] == "stopping"
        closed = read_until(ws, "documents.progress")["payload"]
        assert closed["status"] == "stopped" and closed["seen"] == 1

    run = service.surface().last_run
    assert run is not None and run.stopped is True and run.indexed == 1
    assert service.surface().running_root == "" and service.surface().stopping is False


def test_a_second_walk_while_one_runs_is_refused_naming_the_first(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The single-flight rule over the wire: a refusal frame, not a second walk.

    The sentence names the root that is *walking* — the one the panel can already see —
    and the surface keeps it after the frame passes, so a window that missed the frame
    still reads the same refusal on its next repaint.
    """
    entered, gate = threading.Event(), threading.Event()
    client, service, _store = build_documents_client(
        tmp_path, monkeypatch, walk=gated_walk(entered, gate)
    )
    first = str(tmp_path / "first")
    (tmp_path / "first").mkdir()

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "documents.index", "root": first})
        assert entered.wait(10.0), "the first walk never started"
        started = read_until(ws, "documents.progress")["payload"]
        assert started["status"] == "started" and started["root"] == first

        # The second root stays a path that does not exist: the single-flight check must
        # answer *before* the root check, and a refusal naming the walking root is what
        # proves that order over the wire.
        second = str(tmp_path / "second")
        ws.send_json({"type": "documents.index", "root": second})
        refused = read_until(ws, "documents.progress")["payload"]
        assert refused["status"] == "failed" and refused["root"] == second
        # ``repr`` spelling: the sentence names the root with ``{root!r}``, and on Windows
        # that doubles the path separators — matching the raw path would miss every time.
        assert repr(first) in refused["detail"] and "already running" in refused["detail"]

        gate.set()  # land the first walk; teardown must not leave a worker holding a corpus
        closed = read_until(ws, "documents.progress")["payload"]
        assert closed["status"] == "finished"

    assert service.surface().problem == refused["detail"]
    assert service.surface().running_root == ""


def test_a_build_with_no_documents_layer_answers_the_click(tmp_path: Path):
    """Silence is the one answer this socket's refusal doctrine refuses.

    ``build_client`` passes no service — the dev-checkout / ``-NoRag`` shape — and the
    hello carries no ``documents`` field at all (``exclude_none``: no fact, not an empty
    panel). A ``documents.*`` frame still gets a state frame naming why nothing happened.
    """
    client, _bus = build_client(FakeProvider([]))
    with client, open_socket(client) as ws:
        hello = ws.receive_json()
        assert "documents" not in hello["payload"]
        assert "documents" not in hello["payload"]["capabilities"]
        ws.send_json({"type": "documents.list", "root": ""})
        painted = read_until(ws, "documents.state")["payload"]

    assert painted["problem"] == "this build has no documents layer"


def test_a_stop_with_nothing_walking_names_the_silence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """A press that signalled nothing answers with the reason, not with a shrug.

    ``command.failed`` is the family's answer for the unprompted "no"; the sentence says
    what the panel would otherwise have to guess — whether the press missed, or whether
    the walk simply beat the click to the finish line.
    """
    client, _service, _store = build_documents_client(tmp_path, monkeypatch)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "documents.stop", "root": "D:/nothing"})
        failed = read_until(ws, "command.failed")["payload"]

    assert failed["command"] == "documents.stop"
    assert failed["reason"] == "nothing is walking right now — there is no run to stop"


def test_a_walk_all_press_sequences_the_folders_and_a_stop_ends_the_sequence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """ADR-166's route acted out: one frame, several folders, socket still answering.

    The press walks the *declared* roots — none of them named on the wire — and the
    sequence must survive the same pressures a per-root walk does: a turn streaming
    through it, and a Stop landing mid-walk. The pin that earns this test its length is
    the second folder's ABSENT ``started`` frame: a Stop press ends the whole sequence,
    and a test that only waits for the frames it wants would pass just as well on a
    sequence that kept walking. So the frames after the first folder lands are pumped
    and looked at, not skipped.
    """
    entered, gate = threading.Event(), threading.Event()
    client, service, store = build_documents_client(
        tmp_path, monkeypatch, walk=gated_walk(entered, gate)
    )
    first, second = tmp_path / "first", tmp_path / "second"
    first.mkdir()
    second.mkdir()
    store.add_source(str(first))
    store.add_source(str(second))

    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "documents.walk_all"})
        assert entered.wait(10.0), "the press never started walking"
        opened = read_until(ws, "documents.progress")["payload"]
        assert opened["status"] == "started" and opened["root"] == str(first)

        ws.send_json({"type": "turn.submit", "text": "while the sequence runs"})
        read_until(ws, "turn.completed")

        ws.send_json({"type": "documents.stop"})
        stopping = read_until(ws, "documents.progress")["payload"]
        assert stopping["status"] == "stopping" and stopping["root"] == str(first)
        closed = read_until(ws, "documents.progress")["payload"]
        assert closed["status"] == "stopped" and closed["root"] == str(first)

        # Between the folder that stopped and the repaint that closes it, the only frames
        # this route may publish are state and health: a second walk would announce itself
        # with a ``started`` frame here.
        after: list[dict[str, Any]] = []
        painted: dict[str, Any] | None = None
        for _ in range(40):
            event = ws.receive_json()
            if event["type"] == "documents.progress":
                after.append(event["payload"])
            elif event["type"] == "documents.state":
                painted = event["payload"]
                break
        assert painted is not None, "the sequence never repainted the panel"
        assert all(f["root"] != str(second) for f in after), [
            (f["status"], f["root"]) for f in after
        ]
        assert painted["running_root"] == ""

    run = service.surface().last_run
    assert run is not None and run.stopped is True and run.root == str(first)
    # The press is a person, not the clock: ADR-165's deviation still holds at wire depth —
    # the ``doc_runs`` ledger is the night's receipt, and no hand press signs it.
    assert store.last_run() is None


def test_a_build_with_no_layer_answers_a_walk_all_press_like_the_other_commands(
    tmp_path: Path,
):
    """The new verb rides the layerless refusal the other five verbs already answer with —
    and this is also where the typed union is proven to PARSE the frame: a ``documents.
    walk_all`` this build's models did not declare would die before the handler, and the
    person would get silence, the one answer this doctrine refuses."""
    client, _bus = build_client(FakeProvider([]))
    with client, open_socket(client) as ws:
        hello = ws.receive_json()
        assert "documents" not in hello["payload"]["capabilities"]
        ws.send_json({"type": "documents.walk_all"})
        painted = read_until(ws, "documents.state")["payload"]

    assert painted["problem"] == "this build has no documents layer"


# ------------------------------------------------- the per-file presses over the wire (ADR-167)


def test_an_update_press_rewalks_one_file_and_paints_the_page_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The press of the person's item 3 over the real socket: the frame names a FILE, the
    walk machinery (faked at the same seam ``index_root`` is faked here) runs on the worker,
    the panel gets started/finished frames naming the path, and the file page rides back
    unprompted — the row repaints without a second click. No ``doc_runs`` row at wire depth
    either: 165's one-writer law survives every press shape."""
    client, service, store = build_documents_client(tmp_path, monkeypatch)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    path = str(corpus / "note.txt")
    (corpus / "note.txt").write_text("Un texte, edite.", encoding="utf-8")
    store.add_source(str(corpus))
    store.record_file(
        path=path,
        root=str(corpus),
        sha256="aa" * 32,
        size=14,
        mtime=0,
        status="indexed",
        chunks=2,
    )
    called: list[str] = []

    def fake_index_file(*, path: str, **_kw: Any) -> IndexReport:
        called.append(path)
        return IndexReport(root=str(corpus), seen=1, indexed=1, chunks=3)

    monkeypatch.setattr(rag_service, "index_file", fake_index_file)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "documents.update_file", "path": path, "query": "note"})
        opened = read_until(ws, "documents.progress")["payload"]
        assert opened["status"] == "started" and opened["root"] == str(corpus)
        assert opened["path"] == path
        closed = read_until(ws, "documents.progress")["payload"]
        assert closed["status"] == "finished" and closed["path"] == path
        assert (closed["seen"], closed["indexed"], closed["chunks"]) == (1, 1, 3)
        page = read_until(ws, "documents.files")["payload"]

    assert called == [path]
    assert page["query"] == "note" and page["root"] == "", "the search page repaints"
    assert [row["path"] for row in page["files"]] == [path]
    assert service.surface().running_root == ""
    assert store.last_run() is None, "no hand press signs the clock's ledger"


def test_a_remove_press_forgets_one_row_and_the_file_stays_on_disk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Item 3's second verb, with item 4's display law in the same frame: the row goes, the
    page repaints WITHOUT it (the person's "I still see the file list" complaint, answered
    from the press itself), and the corpus law is asserted where a wire reader will look —
    the file outlives its index entry. The vector delete itself is pinned at service depth;
    the wire fake records and discards."""
    client, _service, store = build_documents_client(tmp_path, monkeypatch)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    path = str(corpus / "note.txt")
    (corpus / "note.txt").write_text("Un texte, jamais touche.", encoding="utf-8")
    store.add_source(str(corpus))
    store.record_file(
        path=path,
        root=str(corpus),
        sha256="aa" * 32,
        size=24,
        mtime=0,
        status="indexed",
        chunks=2,
    )
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "documents.remove_file", "path": path})
        page = read_until(ws, "documents.files")["payload"]

    assert page["root"] == str(corpus) and page["files"] == []
    assert store.get_file(path) is None
    assert (corpus / "note.txt").is_file(), "removed from the index, never from the disk"
    assert store.last_run() is None


def test_a_list_with_a_query_answers_a_cross_folder_page(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Item 5 over the wire: one frame with a needle and no folder, and the answer is every
    matching row across BOTH declared roots — with the needle echoed so the window can say
    which page it is drawing."""
    client, _service, store = build_documents_client(tmp_path, monkeypatch)
    store.add_source("C:/docs-a")
    store.add_source("D:/docs-b")
    rows = [("C:/docs-a/rapport2024.txt", "C:/docs-a"), ("D:/docs-b/rapport2023.pdf", "D:/docs-b")]
    for path, root in rows:
        store.record_file(
            path=path, root=root, sha256="aa", size=1, mtime=0, status="indexed", chunks=1
        )
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "documents.list", "root": "", "query": "rapport"})
        page = read_until(ws, "documents.files")["payload"]

    assert page["query"] == "rapport" and page["root"] == ""
    assert {row["path"] for row in page["files"]} == {
        "C:/docs-a/rapport2024.txt",
        "D:/docs-b/rapport2023.pdf",
    }
    assert page["counts"] == {"indexed": 2, "failed": 0, "skipped": 0, "chunks": 2}


def test_a_layerless_build_answers_both_per_file_presses(tmp_path: Path):
    """The two newest verbs close out the layerless doctrine: the typed union PARSES the
    frames (a frame the models did not declare would die before the handler — silence, the
    refused answer) and the handler says what has no layer."""
    client, _bus = build_client(FakeProvider([]))
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "documents.update_file", "path": "C:/x/y.txt"})
        painted = read_until(ws, "documents.state")["payload"]
        assert painted["problem"] == "this build has no documents layer"
        ws.send_json({"type": "documents.remove_file", "path": "C:/x/y.txt"})
        painted = read_until(ws, "documents.state")["payload"]

    assert painted["problem"] == "this build has no documents layer"


# ------------------------------------------------- the map and the open press on the wire (ADR-170)


def test_a_map_press_over_the_wire_answers_a_frame_of_balls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The tenth drawer's ask, acted out as the panel sends it: a BARE ask — no root, no
    path, ``walk_all``'s corpus law again, the folders are whatever this index declares —
    and one page-shaped answer frame back: nodes with coordinates and links, the scroll's
    own receipt beside the claim, the cap flag. Geometry is pinned in ``test_rag_map.py``
    and the wiring in ``test_rag_service.py``; what THIS test earns is the route: the typed
    union parses the ask, the handler awaits ``get_map``, the answer is a ``documents.map``
    frame (never a progress frame), and the socket keeps answering turns around it."""
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    a, b = str(corpus / "a.md"), str(corpus / "b.md")
    client, service, store = build_documents_client(
        tmp_path,
        monkeypatch,
        scrolled=[
            {"payload": {"path": a, "root": str(corpus)}, "vector": [1.0, 0.0, 0.0]},
            {"payload": {"path": b, "root": str(corpus)}, "vector": [0.9, 0.435889894354067, 0.0]},
            {
                "payload": {"path": str(corpus / "ghost.md"), "root": str(corpus)},
                "vector": [0.0, 0.0, 1.0],
            },
        ],
    )
    store.add_source(str(corpus))
    for name, chunks in [("a.md", 2), ("b.md", 1)]:
        store.record_file(
            path=str(corpus / name),
            root=str(corpus),
            sha256="aa",
            size=30,
            mtime=0,
            status="indexed",
            chunks=chunks,
        )
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "documents.map"})
        body = read_until(ws, "documents.map")["payload"]

        # The very next thing the same socket does is carry a full turn: the handler
        # returned and the read loop resumed — the map never parks the socket.
        ws.send_json({"type": "turn.submit", "text": "right behind the map"})
        read_until(ws, "turn.completed")

    assert body["points"] == 3, "the receipt counts the scroll, ghost included"
    assert {n["path"] for n in body["nodes"]} == {a, b}
    assert body["truncated"] is False
    assert all(
        set(n)
        == {
            "path",
            "root",
            "x",
            "y",
            "z",
            "chunks",
            "size",
            "status",
            "distance",  # ADR-176: the colour grade's number rides every ball
            "community",  # ADR-180: so does the community id — required, never defaulted
            "neighbours",
        }
        for n in body["nodes"]
    )
    assert all(0.0 <= n["distance"] <= 2.0 for n in body["nodes"])
    # ADR-180's posture over the wire on a two-file cloud: below the partition's gate
    # every star is a field star (-1) and the galaxy receipts stay ABSENT — the whole
    # absence-not-null law, end to end through the real socket:
    assert all(n["community"] == -1 for n in body["nodes"])
    assert "community_count" not in body and "noise_count" not in body
    # a and b clear the cosine floor; the link survived the whole wire:
    assert {n["path"] for n in body["nodes"][0]["neighbours"]} == {body["nodes"][1]["path"]}
    assert service.surface().points_count == 3, "the fresh receipt reaches the chip's line"


def test_a_map_ask_beyond_the_cap_is_refused_before_the_handler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The bound is a typed rule (``ge=1, le=2000``): a wild ask must be refused by NAME on
    the socket — the parse-time refusal frame — and must never reach the service. The scroll
    fake never being dialled is the proof the handler was never entered."""
    client, _service, _store = build_documents_client(tmp_path, monkeypatch)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "documents.map", "max_nodes": 99_999})
        failed = read_until(ws, "command.failed")["payload"]

    assert failed["command"] == "documents.map"


def test_a_searched_map_ask_over_the_wire_routes_keywords_and_layout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-174's route, end to end over the real socket: the typed union carries the
    widened ask, the handler hands BOTH new fields to ``get_map``, and the frame answers
    with the receipts.

    The fixture separates the orders on purpose: the store's page is b,a (b recorded last,
    newest), while the fake embedder's query makes a the closest file — so nodes in
    ``[a, b]`` order can only come from the RANKING, i.e. the query reached the service.
    ``layout: "tsne"`` is asked over a TWO-file cloud, and the answer's ``layout == "pca"``
    is the tiny-cloud echo law proven over the wire: the field travelled, the math chose
    honestly, and the frame reports what drew — not what was typed."""
    class WireEmbedder:
        def __init__(self) -> None:
            self.queries: list[str] = []

        def embed_query(self, query: str) -> list[float]:
            self.queries.append(query)
            return [1.0, 0.0, 0.0]

    corpus = tmp_path / "corpus"
    corpus.mkdir()
    a, b = str(corpus / "a.md"), str(corpus / "b.md")
    embedder = WireEmbedder()
    client, _service, store = build_documents_client(
        tmp_path,
        monkeypatch,
        scrolled=[
            {"payload": {"path": a, "root": str(corpus)}, "vector": [1.0, 0.0, 0.0]},
            {"payload": {"path": b, "root": str(corpus)}, "vector": [0.9, 0.435889894354067, 0.0]},
        ],
        embedder=embedder,
    )
    store.add_source(str(corpus))
    for name in ("b.md", "a.md"):  # b recorded LAST: store page order is b, a
        store.record_file(
            path=str(corpus / name),
            root=str(corpus),
            sha256="aa",
            size=30,
            mtime=0,
            status="indexed",
            chunks=1,
        )
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {"type": "documents.map", "query": "lane keeping assist", "layout": "tsne"}
        )
        body = read_until(ws, "documents.map")["payload"]

    assert embedder.queries == ["lane keeping assist"], "the keywords reached the service"
    assert [n["path"] for n in body["nodes"]] == [a, b], (
        "relevance order, not the store's recency page — the query rode the WHOLE route"
    )
    assert body["searched"] == "lane keeping assist"
    assert body["search_files"] == 2
    assert body["search_best"] == pytest.approx(1.0)
    assert body["layout"] == "pca", (
        "two files, and the frame names the layout THAT DREW — the echo law over the socket"
    )


def test_a_map_ask_with_a_paste_long_query_or_an_unknown_layout_is_refused_before_the_handler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """ADR-174's two new bounds, refused by NAME at the parse — same posture as the cap
    bound above. A 401-character "query" is a pasted document (``search.py``'s 400-char
    law: documents go through the indexer, not a search box) and ``"kde"`` is a projection
    nothing computes; neither may reach the scroll."""
    client, _service, _store = build_documents_client(tmp_path, monkeypatch)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "documents.map", "query": "x" * 401})
        first = read_until(ws, "command.failed")["payload"]
        ws.send_json({"type": "documents.map", "layout": "kde"})
        second = read_until(ws, "command.failed")["payload"]

    assert first["command"] == "documents.map"
    assert second["command"] == "documents.map"


def test_an_open_press_over_the_wire_hands_the_path_over_with_its_own_sentence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Ball-click to frame, over the real socket — with ``os.startfile`` faked, because
    ADR-170's law at EVERY scripted depth is that no test launches the person's real
    program. A rowed file answers the hand-off sentence; the same socket then refuses an
    unrowed path with the corpus-law sentence, proving the keying travels the whole wire
    and not just the service call."""
    handed: list[str] = []

    def startfile(target: str) -> None:
        handed.append(target)

    if sys.platform == "win32":
        monkeypatch.setattr(os, "startfile", startfile)
    else:  # pragma: no cover - the shipped build is Windows; mirror the other branch
        import webbrowser

        monkeypatch.setattr(webbrowser, "open", lambda _uri: True)

    client, _service, store = build_documents_client(tmp_path, monkeypatch)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    path = str(corpus / "note.txt")
    (corpus / "note.txt").write_text("Un texte, ouvre-toi.", encoding="utf-8")
    store.add_source(str(corpus))
    store.record_file(
        path=path,
        root=str(corpus),
        sha256="aa" * 32,
        size=19,
        mtime=0,
        status="indexed",
        chunks=2,
    )
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "documents.open_file", "path": path})
        done = read_until(ws, "documents.progress")["payload"]
        assert done["status"] == "finished" and done["path"] == path
        assert done["detail"].startswith("handed to the operating system, which accepted it: ")
        assert (corpus / "note.txt").is_file(), "the hand-off touched no byte"

        ws.send_json({"type": "documents.open_file", "path": str(corpus / "jamais.txt")})
        refused = read_until(ws, "documents.progress")["payload"]
        assert refused["status"] == "failed"
        assert "is not in the index here — press index on its folder first" in refused["detail"]

    if sys.platform == "win32":
        assert handed == [os.fspath(Path(path).resolve())]


def test_a_browse_press_over_the_wire_answers_one_inert_frame(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The browse button over the real socket — with the folder dialog faked at
    ``ospick``'s door, because ADR-172's fake-tier law restates 170's ``os.startfile`` one
    up: the thing being faked is a **native window**, and no test may open one on the
    machine running the gate. What THIS test earns is the route and the inertness: the
    typed union parses the bare ask, the answer is one ``documents.pick_folder`` frame (no
    progress frame, no refusal — the pick is not a run and not a write), the sentence names
    the path AND what the pick does not do, and the store still holds no source. The turn
    straight behind the pick proves the handler did what its comment says: the blocking
    ``askdirectory`` was spawned onto a worker thread and the read loop kept reading."""
    from maximus import ospick

    chosen = "D:/test/Perrin"
    monkeypatch.setattr(ospick, "pick_directory", lambda: chosen)
    client, service, store = build_documents_client(tmp_path, monkeypatch)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "documents.pick_folder"})
        body = read_until(ws, "documents.pick_folder", forbid="documents.progress")["payload"]

        ws.send_json({"type": "turn.submit", "text": "right behind the dialog"})
        read_until(ws, "turn.completed")

    assert body["root"] == chosen
    assert chosen in body["sentence"], "the sentence names the folder it is speaking of"
    assert "adds nothing" in body["sentence"], "the inertness rides the frame, not just the tooltip"
    assert store.list_sources() == [], (
        "the pick wrote nothing — the add press stays the only writer"
    )
    assert service.surface().sources == (), "and the panel would paint exactly that"


def test_a_cancelled_browse_over_the_wire_answers_a_sentence_not_a_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Closing the dialog without choosing is the person answering a question, not a fault,
    so the wire posture is the pick frame with ``root: ""`` and a plain-language sentence —
    and the ``forbid`` says the refusal route stayed shut on the way. The panel that gets
    this frame must be able to tell cancel from failure without counting frames itself."""
    from maximus import ospick

    monkeypatch.setattr(ospick, "pick_directory", lambda: "")
    client, service, store = build_documents_client(tmp_path, monkeypatch)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "documents.pick_folder"})
        body = read_until(ws, "documents.pick_folder", forbid="documents.progress")["payload"]

    assert body["root"] == ""
    assert "without choosing" in body["sentence"]
    assert service.surface().problem is None, "a cancel is not this process's problem to carry"
    assert store.list_sources() == []


def test_a_build_without_a_folder_dialog_answers_a_sentence_over_the_wire(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The packaged-build posture ADR-172 discloses rather than promises: a build whose
    interpreter carries no Tk owes the press a SENTENCE — the house refusal route, a
    ``documents.progress`` ``failed`` with the next-wrap sentence in its detail — and never
    a traceback on the log nor a dead button. ``forbid`` is the pick frame: a refusal that
    still published a pick would be the card that lies about a dialog it could not open."""
    from maximus import ospick

    def no_dialog() -> str:
        raise ospick.PickerUnavailable("this build has no folder dialog — tkinter is absent")

    monkeypatch.setattr(ospick, "pick_directory", no_dialog)
    client, service, _store = build_documents_client(tmp_path, monkeypatch)
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "documents.pick_folder"})
        failed = read_until(ws, "documents.progress", forbid="documents.pick_folder")["payload"]

    assert failed["status"] == "failed"
    assert "cannot open a folder dialog" in failed["detail"]
    assert "cannot open a folder dialog" in str(service.surface().problem)


def test_a_layerless_build_answers_the_map_open_and_pick_presses(tmp_path: Path):
    """The typed union parses these frames — same doctrine as 166/167, and the failure mode
    is identical: an undeclared frame would die before the handler and the person would get
    silence — and the layerless handler answers each with the one sentence. The pick is the
    one that earns it most: a dialog-less build could have been wired to open a Tk window
    before noticing it has no documents layer at all, and it does not."""
    client, _bus = build_client(FakeProvider([]))
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "documents.map"})
        painted = read_until(ws, "documents.state")["payload"]
        assert painted["problem"] == "this build has no documents layer"
        ws.send_json({"type": "documents.open_file", "path": "C:/x/y.txt"})
        painted = read_until(ws, "documents.state")["payload"]
        assert painted["problem"] == "this build has no documents layer"
        ws.send_json({"type": "documents.pick_folder"})
        painted = read_until(ws, "documents.state")["payload"]

    assert painted["problem"] == "this build has no documents layer"


# ---------------------------------------------------------------------------
# ADR-196: the settings panel's second `test connection` button, at the vector database.
# The seam is ADR-160's own — every test here stays off the person's container, `respx`
# answers the socket — and the client is `build_settings_client`, because a probe reads
# the settings of the process that answers turns and the pair must share one config.

#: The identity body Qdrant answers at ``GET /`` — the same shape ``tests/test_rag_qdrant.py``
#: stages, kept local so the two files stay independent.
_QDRANT_ID = {"title": "qdrant Vector Database", "version": "1.12.4", "time": 0.001}


@respx.mock
def test_the_settings_probe_names_the_vector_database_it_reached(tmp_path: Path):
    """The whole round trip: ``rag.test`` in, a named ``rag.tested`` back.

    The switch is written OFF in this config (ADR-198 moved the shipped default to ON, so the
    off side is a named state here, not an inherited one) and the frame still reports the
    database that answered: the lift is the row's design decision, pinned over the wire and
    not only at the door — and it is only a lift while the switch is off. ``enabled: false``
    rides the frame for the same reason: the panel says what the switch was while the dial
    read what it read.
    """
    client, _service = build_settings_client(
        FakeProvider([]), tmp_path, config_body="[rag]\nenabled = false\n"
    )
    respx.get("http://127.0.0.1:6333/").mock(return_value=httpx.Response(200, json=_QDRANT_ID))
    respx.get("http://127.0.0.1:6333/collections/maximus_documents").mock(
        return_value=httpx.Response(
            200, json={"result": {"status": "green", "points_count": 137}, "status": "ok"}
        )
    )
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "rag.test"})
        payload = read_until(ws, "rag.tested", forbid="command.failed")["payload"]

    assert payload["reachable"] is True
    assert payload["address"] == "127.0.0.1:6333"
    assert payload["version"] == "1.12.4"
    assert payload["collection"] == "maximus_documents"
    assert payload["points"] == 137
    assert payload["collection_missing"] is False
    assert payload["enabled"] is False, "the probe dials the address, not the switch"
    assert isinstance(payload["latency_ms"], float), "no time on a reading is half a reading"
    assert "137 points" in payload["detail"], "the sentence is the ladder's, not the panel's"


@respx.mock
def test_a_dead_container_answers_the_settings_probe_in_the_ladders_own_words(tmp_path: Path):
    """Three states a person can each fix differently, reaching the button as sentences.

    The settings tier does not get its own dialect: the same ``nothing is listening`` line
    the startup log and the documents panel print is what the probe frame carries.
    """
    client, _service = build_settings_client(FakeProvider([]), tmp_path)
    respx.get("http://127.0.0.1:6333/").mock(side_effect=httpx.ConnectError("connection refused"))
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "rag.test"})
        payload = read_until(ws, "rag.tested", forbid="command.failed")["payload"]

    assert payload["reachable"] is False
    assert payload.get("version") is None, "a port with nothing behind it has no identity to name"
    assert "nothing is listening on 127.0.0.1:6333" in payload["detail"]


@respx.mock
def test_a_database_that_answers_with_no_collection_yet_is_a_green_connection(tmp_path: Path):
    """``reachable`` answers the question this button asked: did the database speak as Qdrant.

    The fresh setup's state — container up, indexing never run — reads green because the
    connection is the reading; the collection's absence travels as ``collection_missing``
    and inside the ladder's own half-problem sentence, not as a dead red line.
    """
    client, _service = build_settings_client(FakeProvider([]), tmp_path)
    respx.get("http://127.0.0.1:6333/").mock(return_value=httpx.Response(200, json=_QDRANT_ID))
    respx.get("http://127.0.0.1:6333/collections/maximus_documents").mock(
        return_value=httpx.Response(404, json={"status": {"error": "Not found"}})
    )
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "rag.test"})
        payload = read_until(ws, "rag.tested", forbid="command.failed")["payload"]

    assert payload["reachable"] is True and payload["collection_missing"] is True
    assert payload["version"] == "1.12.4"
    assert "no collection named" in payload["detail"]


@respx.mock
def test_the_probe_answer_is_not_handed_to_a_window_that_never_asked(tmp_path: Path):
    """The ADR-076 law, restated at the second probe's door: ``replay=False``.

    A reachability reading is a measurement of one moment; a window that connects later
    is not handed a connection it never made — and for a database this person can stop
    at any time, the stale green is the failure mode, not a cosmetic staleness.
    """
    client, _service = build_settings_client(FakeProvider([]), tmp_path)
    respx.get("http://127.0.0.1:6333/").mock(return_value=httpx.Response(200, json=_QDRANT_ID))
    respx.get("http://127.0.0.1:6333/collections/maximus_documents").mock(
        return_value=httpx.Response(
            200, json={"result": {"status": "green", "points_count": 3}, "status": "ok"}
        )
    )
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json({"type": "rag.test"})
        probed = read_until(ws, "rag.tested")
    mark = probed["seq"]
    with client, open_socket(client) as late:
        assert late.receive_json()["type"] == "session.hello"
        replayed = drain_replay(late, mark)
    assert "rag.tested" not in replayed, "a reachability reading is not a state the process holds"


# ---------------------------------------------------------------------------
# ADR-191: the save press over a picture the page is already showing. The fake-tier law
# is 172's verbatim — what stands behind ``ospick.save_picture`` is a NATIVE window, and
# no test may raise one on the machine running the gate; every tier below patches the
# dialog the way the tiers above patch ``pick_directory``.


def _png_fixture() -> bytes:
    """Magic bytes of a png and a body that is not one: the sniffer reads the head, and
    no tier here decodes pixels."""
    return b"\x89PNG\r\n\x1a\n" + b"fake-idat-not-a-real-picture"


def test_a_save_press_over_the_wire_writes_the_bytes_where_the_dialog_chose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """The route the save button asks for, over the real socket (ADR-191). What THIS
    test earns is the whole chain in one frame: the base64 the page was already holding
    is re-sniffed by the backend — the page claims nothing about type — the suggestion
    the person's page offered arrives at the dialog's door, and the bytes land at the
    path the dialog's own hand returned, byte for byte, with the sentence naming the
    path and the frame counting what was actually written. The recorder is what proves
    the type is the sniff: no frame here names ``image/png``, and ``image/png`` is what
    arrives. (The taming of a suggestion that smuggles a place is pinned at
    ``ospick._safe_filename`` — that law lives INSIDE the door this tier fakes away, so
    no recorder over the wire could ever see it; that is a fake-tier limit stated, not a
    route skipped.)"""
    import base64

    from maximus import ospick

    raw = _png_fixture()
    target = tmp_path / "chart.png"
    asked: list[tuple[str, str]] = []

    def fake_save(suggested: str, mime: str) -> str:
        asked.append((suggested, mime))
        return str(target)

    monkeypatch.setattr(ospick, "save_picture", fake_save)
    client, _bus = build_client(FakeProvider([]))
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {
                "type": "pictures.save",
                "data": base64.b64encode(raw).decode(),
                "suggested": "chart.png",
            }
        )
        body = read_until(ws, "pictures.save", forbid="command.failed")["payload"]

    assert asked == [("chart.png", "image/png")], (
        "the type at the dialog's door is the sniff of the bytes, not anything the "
        "frame claimed — because the frame carries no type at all"
    )
    assert body["path"] == str(target)
    assert body["size_bytes"] == len(raw)
    assert target.read_bytes() == raw
    assert str(target) in body["sentence"], "the sentence names the file it wrote"


def test_a_cancelled_save_over_the_wire_answers_a_sentence_not_a_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    """Closing the dialog without choosing is the person answering, not a fault — so the
    wire posture is the save frame with ``path: ""`` and a plain sentence, and the
    ``forbid`` says the refusal route stayed shut on the way. Nothing was written: the
    dialog is the only writer on this chain, and it wrote nothing."""
    import base64

    from maximus import ospick

    monkeypatch.setattr(ospick, "save_picture", lambda suggested, mime: "")
    client, _bus = build_client(FakeProvider([]))
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {
                "type": "pictures.save",
                "data": base64.b64encode(_png_fixture()).decode(),
                "suggested": "chart.png",
            }
        )
        body = read_until(ws, "pictures.save", forbid="command.failed")["payload"]

    assert body["path"] == ""
    assert body["size_bytes"] == 0
    assert "without choosing" in body["sentence"]
    assert list(tmp_path.iterdir()) == [], "a cancel wrote no file"


def test_a_build_without_a_save_dialog_answers_a_sentence_over_the_wire(
    monkeypatch: pytest.MonkeyPatch,
):
    """The packaged-build posture ADR-172 discloses rather than promises, at the second
    dialog: a build whose interpreter carries no Tk owes the press a SENTENCE — the
    ``command.failed`` reason — and never a traceback nor a dead button. ``forbid`` is
    the save frame: a refusal that still published a save would be the frame that lies
    about a dialog it could not open."""
    import base64

    from maximus import ospick

    def no_dialog(suggested: str, mime: str) -> str:
        raise ospick.PickerUnavailable("this build has no save dialog — tkinter is absent")

    monkeypatch.setattr(ospick, "save_picture", no_dialog)
    client, _bus = build_client(FakeProvider([]))
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {
                "type": "pictures.save",
                "data": base64.b64encode(_png_fixture()).decode(),
                "suggested": "chart.png",
            }
        )
        failed = read_until(ws, "command.failed", forbid="pictures.save")["payload"]

    assert failed["command"] == "pictures.save"
    assert "save dialog" in failed["reason"]


def test_bytes_that_are_not_a_picture_are_refused_before_any_dialog_opens(
    monkeypatch: pytest.MonkeyPatch,
):
    """The bytes are not trusted because they came from the page, and the page got them
    from somewhere further away: the one sniffer ADR-152 shares with the attachment side
    (``answer_pictures.mime_of``) decides what the bytes are before a window is raised.
    The recorder is the whole point of the test — a dialog that opened BEFORE the check
    would mean a person typing a name for a file that was never going to be written."""
    import base64

    from maximus import ospick

    opened: list[str] = []

    def fake_save(suggested: str, mime: str) -> str:
        opened.append(suggested)
        return ""

    monkeypatch.setattr(ospick, "save_picture", fake_save)
    client, _bus = build_client(FakeProvider([]))
    with client, open_socket(client) as ws:
        ws.receive_json()
        ws.send_json(
            {
                "type": "pictures.save",
                "data": base64.b64encode(b"just some text, not a picture").decode(),
                "suggested": "notes.png",
            }
        )
        failed = read_until(ws, "command.failed", forbid="pictures.save")["payload"]

    assert opened == [], "the sniffer refused before a window was raised on the desktop"
    assert "not a picture" in failed["reason"]


def test_the_save_command_carries_bytes_and_a_suggestion_and_never_a_path():
    """The shape pins of the new frame (ADR-191): the parse accepts the minimal press —
    a name suggestion is allowed to be absent — and refuses the three things that must
    never ride it: no bytes at all, bytes past one picture's ceiling, and above all a
    ``path``. The last is 172's law restated for the second dialog: this frame can
    suggest a NAME and cannot name a PLACE; the place is born in the person's dialog.
    The ceiling equality is the tie the events module asks its tests to keep — the frame
    limit is the picture limit base64ed (four chars per three bytes, rounded up), so a
    frame too big to hold a legal picture dies at the parse instead of at a handler. The
    field's own ``max_length`` IS that constant (``events.py`` writes the constant into
    the ``Field``), so pinning the constant pins the field; both boundary parses ride
    along because a ceiling pinned only from above is half a ceiling."""
    import base64
    from math import ceil

    from maximus.events import (
        MAX_PICTURE_SAVE_BASE64_CHARS,
        PictureSaveCommand,
        parse_command,
    )
    from maximus.mcp.client import MAX_RESULT_IMAGE_BYTES

    ok = parse_command(
        {"type": "pictures.save", "data": base64.b64encode(_png_fixture()).decode()}
    )
    assert isinstance(ok, PictureSaveCommand) and ok.suggested == ""
    assert parse_command({"type": "pictures.save"}) is None
    limit = MAX_PICTURE_SAVE_BASE64_CHARS
    assert limit == 4 * ceil(MAX_RESULT_IMAGE_BYTES / 3), (
        "the frame ceiling is the one-picture ceiling base64ed, tied by this test"
    )
    assert parse_command({"type": "pictures.save", "data": "A" * (limit + 1)}) is None
    assert parse_command({"type": "pictures.save", "data": "A" * limit}) is not None
    assert (
        parse_command(
            {"type": "pictures.save", "data": "AAAA", "path": "C:/Windows/x.png"}
        )
        is None
    )


def test_a_name_suggestion_that_smuggles_a_place_arrives_as_a_bare_name():
    """The security law of the save frame, pinned at the dialog's own door rather than
    over the wire — because the taming lives INSIDE ``ospick.save_picture``, and every
    wire tier patches that module away (it opens a native window). A suggestion may
    prefill a NAME and can never name a PLACE: last path segment only, in either
    separator; characters Windows refuses and characters no terminal should echo are
    gone; a name of only dots — which would hide the prefill — arrives empty; and the
    box has a length, because ``initialfile`` goes to a Tcl interpreter."""
    from maximus.ospick import _safe_filename

    assert _safe_filename("C:/Windows\\evil.png") == "evil.png"
    assert _safe_filename("..\\..\\secret.png") == "secret.png"
    assert _safe_filename("a\x00b<>:\"|?*c.png") == "abc.png"
    assert _safe_filename("...hidden") == "hidden"
    assert _safe_filename("x" * 300) == "x" * 100
    assert _safe_filename("C:/") == ""
